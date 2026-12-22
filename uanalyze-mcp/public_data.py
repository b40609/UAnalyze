"""公開資料層：只讀 TWSE、TPEx OpenAPI 與公開資訊觀測站（MOPS）的公開資料。

原則
- 只連白名單主機；任何 *.uanalyze.com.tw 一律拒絕。
- 照實標示 User-Agent，不冒充瀏覽器；SSL 驗證開啟；不走 proxy。
- 同一主機請求間隔：MOPS 6 秒、其他 2 秒（可用 UANALYZE_PUBLIC_MIN_INTERVAL 覆蓋為更長）。
- 回應快取在 cache/public：已結束的月份與季度永久保存，最新快照 12 小時。
- 每個數字都附來源網址、資料期別與取得時間；拿不到就回 None 並寫原因，不補數字。

用法
    python -X utf8 public_data.py 2330 6187 3037
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import http.client
import html as _html
import json
import math
import zlib
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import app_config  # noqa: E402  單一設定載入點（讀 repo 根目錄 .env，不覆寫既有環境變數）

app_config.load_env()
_SEC_CONTACT = os.getenv("UANALYZE_SEC_CONTACT", "").strip()
USER_AGENT = (
    f"UAnalyze-Research/5.5 ({_SEC_CONTACT})"
    if _SEC_CONTACT
    else "UAnalyze-Research/5.5 (personal open-source research; github.com/b40609/UAnalyze)"
)
ALLOWED_HOSTS = {"openapi.twse.com.tw", "www.tpex.org.tw", "mopsov.twse.com.tw",
                 "www.twse.com.tw", "doc.twse.com.tw", "opendata.tdcc.com.tw", "fubon-ebrokerdj.fbs.com.tw",
                 "data.gov.tw", "ws.ndc.gov.tw", "openapi.taifex.com.tw", "www.taifex.com.tw",
                 "home.treasury.gov", "cdn.cboe.com", "data.sec.gov",
                 # 美股回測資料轉接層（holdings/us_universe.py）：免金鑰公開資料＋Tiingo 免費 Starter EOD
                 "indexes.nasdaqomx.com", "query1.finance.yahoo.com", "en.wikipedia.org",
                 "raw.githubusercontent.com", "api.github.com", "www.sec.gov",
                 "api.tiingo.com", "apimedia.tiingo.com"}
# www.twse.com.tw 常見說法是每 5 秒不超過 3 次【待驗證】，這裡取更保守的 3 秒一次。
# doc.twse.com.tw：證交所電子書申報查詢。2026-11-28 實測 2.5 秒一次時第 13 次起回「查詢過量，請稍後再查詢!」，
# 夜間批次呈「成功 12 次、被擋 12 次」交替（約每分鐘 12 次上限），改 6 秒一次（每分鐘 10 次）留餘裕。
# 富邦 e01（MoneyDJ）分點頁：個人低頻讀取，3 秒一次。
# data.sec.gov：SEC Fair Access Policy 上限 10 req/s，這裡取保守 0.25 秒一次。
HOST_MIN_INTERVAL = {"mopsov.twse.com.tw": 6.0, "www.twse.com.tw": 3.0, "doc.twse.com.tw": 6.0,
                     "fubon-ebrokerdj.fbs.com.tw": 3.0,
                     "data.gov.tw": 1.0, "ws.ndc.gov.tw": 1.0,
                     "openapi.taifex.com.tw": 1.5, "www.taifex.com.tw": 1.5,
                     "home.treasury.gov": 1.5, "cdn.cboe.com": 1.5, "data.sec.gov": 0.25,
                     # www.sec.gov 與 data.sec.gov 同屬 SEC Fair Access（上限 10 req/s）；Nasdaq 指數站個人低頻 1.5 秒一次
                     "www.sec.gov": 0.25, "indexes.nasdaqomx.com": 1.5, "en.wikipedia.org": 1.0,
                     "query1.finance.yahoo.com": 0.15,
                     "raw.githubusercontent.com": 1.0, "api.github.com": 1.0,
                     "api.tiingo.com": 1.0, "apimedia.tiingo.com": 1.0}
DEFAULT_MIN_INTERVAL = 2.0
SNAPSHOT_TTL = 12 * 3600
# 單次讀取逾時、伺服器中途斷線與上游／Cloudflare 暫時性 5xx（如 525 SSL 握手失敗、502/503/504）的有限次退避重試。
# 4xx（含 403、429）一律不重試；MOPS 連線被重設（WinError 10054）視為限流訊號，不重試，照紅線停手。
RETRY_DELAYS = (2.0, 5.0)
RETRYABLE_ERRORS = (TimeoutError, socket.gaierror, http.client.IncompleteRead, http.client.RemoteDisconnected,
                    ConnectionResetError, ConnectionAbortedError)
RETRYABLE_HTTP_CODES = frozenset({500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 526})
NO_RESET_RETRY_HOSTS = {"mopsov.twse.com.tw"}
CACHE_DIR = Path(__file__).parent / "cache" / "public"

TWSE_OPENAPI = "https://openapi.twse.com.tw/v1/opendata"
TPEX_OPENAPI = "https://www.tpex.org.tw/openapi/v1"
MOPS_BALANCE_SHEET = "https://mopsov.twse.com.tw/mops/web/ajax_t164sb03"
MOPS_INCOME_STATEMENT = "https://mopsov.twse.com.tw/mops/web/ajax_t164sb04"
MOPS_CASH_FLOW = "https://mopsov.twse.com.tw/mops/web/ajax_t164sb05"
MOPS_INCOME_SUMMARY = "https://mopsov.twse.com.tw/mops/web/ajax_t163sb04"
MOPS_BALANCE_SUMMARY = "https://mopsov.twse.com.tw/mops/web/ajax_t163sb05"
MOPS_CONFERENCE_CALENDAR = "https://mopsov.twse.com.tw/mops/web/ajax_t100sb02_1"
MOPS_MONTHLY_REVENUE = "https://mopsov.twse.com.tw/nas/t21/{mkt}/t21sc03_{roc_year}_{month}_{kind}.html"
MOPS_MONTHLY_REVENUE_PRE_IFRS = "https://mopsov.twse.com.tw/nas/t21/{mkt}/t21sc03_{roc_year}_{month}.html"
TWSE_EBOOK_FILING_URL = "https://doc.twse.com.tw/server-java/t57sb01"


class PublicDataError(Exception):
    pass


# ── HTTP：白名單、節流、快取 ──────────────────────────────────────────

def relaxed_ssl_ctx(*, legacy_server_connect: bool = False) -> ssl.SSLContext:
    """建立統一的台灣官方公開端點相容 TLS Context（憑證鏈與主機名驗證 100% 維持開啟）。

    TWSE/TPEx/TAIFEX 憑證常缺 Subject Key Identifier，Python 3.13+ 預設 X509 嚴格模式會拒絕；
    OpenSSL 3.5+ 預設 SECLEVEL=2 拒絕 mopsov.twse.com.tw 的 TLSv1.2 靜態 RSA，
    且舊式 HTTP/1.1 Connection: close 未送 TLS close_notify 會觸發 UNEXPECTED_EOF。
    OP_LEGACY_SERVER_CONNECT 僅在 legacy_server_connect=True（如 MOPS／電子書）啟用。
    """
    ctx = ssl.create_default_context()
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    ctx.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0)
    if legacy_server_connect:
        ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0)
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
    except ssl.SSLError:
        pass
    return ctx


class PublicHttp:
    _last_request: dict[str, float] = {}
    _lock = threading.Lock()

    def __init__(self, cache_dir: Path = CACHE_DIR, opener=None):
        self.cache_dir = Path(cache_dir)
        self.ctx = relaxed_ssl_ctx(legacy_server_connect=False)
        # OP_LEGACY_SERVER_CONNECT 僅套用於 MOPS／電子書專屬 TLS context，其餘公開主機（TWSE/TPEx/SEC/Nasdaq）維持完整 RFC 5746 保護
        self._mops_ctx = relaxed_ssl_ctx(legacy_server_connect=True)
        self._custom_opener = opener is not None
        self._mops_via_curl = False
        self._urlopen = opener or urllib.request.urlopen
        self.retry_delays = RETRY_DELAYS

    @staticmethod
    def check_host(url: str) -> str:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme.lower() != "https":
            raise PublicDataError(f"公開資料層僅允許 HTTPS 協定：{parts.scheme or '(空)'}")
        if parts.username or parts.password:
            raise PublicDataError("公開資料層禁止 URL 內嵌帳號密碼")
        host = (parts.hostname or "").lower()
        if host.endswith("uanalyze.com.tw"):
            raise PublicDataError(f"公開資料層不連優分析：{host}")
        if host not in ALLOWED_HOSTS:
            raise PublicDataError(f"主機不在公開資料白名單：{host}")
        return host

    def _cache_file(self, url: str, data: bytes | None) -> Path:
        key = url + "|" + (data.decode("ascii", "ignore") if data else "")
        return self.cache_dir / (hashlib.sha256(key.encode("utf-8")).hexdigest() + ".bin")

    def _throttle(self, host: str):
        interval = max(HOST_MIN_INTERVAL.get(host, DEFAULT_MIN_INTERVAL),
                       float(os.getenv("UANALYZE_PUBLIC_MIN_INTERVAL", "0") or 0))
        with self._lock:
            now = time.time()
            ready = self._last_request.get(host, 0) + interval
            wait = max(0.0, ready - now)
            self._last_request[host] = now + wait
        if wait > 0:
            time.sleep(wait)

    @staticmethod
    def _retryable(err: BaseException, host: str) -> bool:
        if isinstance(err, urllib.error.HTTPError):
            return err.code in RETRYABLE_HTTP_CODES
        if isinstance(err, urllib.error.URLError):
            err = err.reason if isinstance(err.reason, BaseException) else err
        if not isinstance(err, RETRYABLE_ERRORS):
            return False
        if host in NO_RESET_RETRY_HOSTS and isinstance(err, (ConnectionResetError, ConnectionAbortedError)):
            return False
        return True

    @staticmethod
    def _is_mops_tls_eof_glitch(err: BaseException, host: str) -> bool:
        """Python 3.14 + OpenSSL 3.5 on Windows 讀取 mopsov.twse.com.tw 無 close_notify 之 TCP FIN 時，
        底層 _sslobj.read() 會拋出 FileNotFoundError(Errno 2) 或 SSLError(UNEXPECTED_EOF)。
        注意：HANDSHAKE_FAILURE 與連線重設視為伺服器限流或網路阻擋，依停手紅線直接 raise，不觸發回退。"""
        if host != "mopsov.twse.com.tw" or os.name != "nt":
            return False
        raw = err.reason if isinstance(err, urllib.error.URLError) and isinstance(err.reason, BaseException) else err
        if isinstance(raw, FileNotFoundError) and getattr(raw, "errno", None) == 2:
            return True
        if isinstance(raw, ssl.SSLError):
            msg = str(raw).upper()
            if "UNEXPECTED_EOF" in msg:
                return True
        return False

    @staticmethod
    def _schannel_curl_read(url: str, body: bytes | None, timeout: int = 30, max_bytes: int = 64 * 1024 * 1024) -> bytes:
        """以 Windows 內建 curl.exe（原生 Schannel TLS，強制驗證系統憑證鏈與主機名，絕不加 --insecure 且禁止跨站轉址）單次安全讀取。"""
        curl_bin = shutil.which("curl.exe")
        if not curl_bin:
            raise PublicDataError("找不到 Windows curl.exe 執行 MOPS Schannel TLS 相容讀取")
        marker = b"\n__UA_HTTP_STATUS__:"
        cmd = [
            curl_bin, "--silent", "--show-error",
            "--proto", "=https", "--max-redirs", "0",
            "--max-filesize", str(int(max_bytes)),
            "--max-time", str(int(timeout)), "-A", USER_AGENT,
            "-w", "\n__UA_HTTP_STATUS__:%{http_code}",
        ]
        if body is not None:
            cmd += ["-X", "POST", "--data-raw", body.decode("ascii")]
        cmd.append(url)
        r = subprocess.run(cmd, capture_output=True, timeout=timeout + 5, check=False)
        out = r.stdout
        http_code = 0
        if marker in out:
            payload, tail = out.rsplit(marker, 1)
            out = payload
            try:
                http_code = int(tail.strip().decode("ascii", errors="ignore") or "0")
            except ValueError:
                http_code = 0
        if len(out) > int(max_bytes):
            raise PublicDataError(f"curl.exe 回應超過上限 ({max_bytes} bytes)：{url}")
        if http_code >= 400:
            raise urllib.error.HTTPError(url, http_code, f"HTTP Error {http_code}", hdrs=None, fp=None)
        if r.returncode != 0:
            detail = r.stderr.decode("utf-8", errors="replace").strip()
            if r.returncode == 63:
                raise PublicDataError(f"curl.exe 回應超過上限 ({max_bytes} bytes, exit 63)：{detail}")
            if r.returncode == 28:
                raise TimeoutError(f"curl.exe 讀取逾時 (exit 28): {detail}")
            if r.returncode in (52, 56):
                # 對應連線被遠端重設或無回應中斷（MOPS 停手紅線：NO_RESET_RETRY_HOSTS 不重試）
                raise ConnectionResetError(f"curl.exe 連線重設/中斷 (exit {r.returncode}): {detail}")
            raise urllib.error.URLError(f"curl.exe Schannel 讀取失敗 (exit {r.returncode}): {detail}")
        return out

    def _request(self, url: str, host: str, body: bytes | None,
                 extra_headers: dict[str, str] | None = None) -> bytes:
        """送出一次請求；暫時性網路與 5xx 錯誤依 retry_delays 退避重試，每次重試仍經過同主機節流。"""
        use_curl = (not self._custom_opener) and self._mops_via_curl and host == "mopsov.twse.com.tw"
        req_headers = {"User-Agent": USER_AGENT, "Accept": "*/*", "Accept-Encoding": "gzip"}
        if extra_headers:
            req_headers.update(extra_headers)
        attempt = 0
        while True:
            self._throttle(host)
            try:
                if use_curl:
                    return self._schannel_curl_read(url, body, timeout=30)
                req = urllib.request.Request(url, data=body, headers=req_headers,
                                             method="POST" if body else "GET")
                tls_ctx = self._mops_ctx if host in ("mopsov.twse.com.tw", "doc.twse.com.tw") else self.ctx
                max_raw = 64 * 1024 * 1024
                max_decomp = 128 * 1024 * 1024
                if self._custom_opener or (self._urlopen is not urllib.request.urlopen):
                    ctx_mgr = self._urlopen(req, context=tls_ctx, timeout=30)
                else:
                    class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
                        def redirect_request(self, req_obj, fp, code, msg, headers, newurl):
                            PublicHttp.check_host(newurl)
                            return super().redirect_request(req_obj, fp, code, msg, headers, newurl)
                    opener = urllib.request.build_opener(
                        urllib.request.HTTPSHandler(context=tls_ctx),
                        _SafeRedirectHandler(),
                    )
                    ctx_mgr = opener.open(req, timeout=30)
                with ctx_mgr as resp:
                    try:
                        raw_bytes = resp.read(max_raw + 1)
                    except TypeError:
                        raw_bytes = resp.read()
                    if len(raw_bytes) > max_raw:
                        raise PublicDataError(f"回應資料超過上限（>{max_raw // (1024 * 1024)}MB）：{host}")
                    enc = (resp.headers.get("Content-Encoding") or "").lower() if getattr(resp, "headers", None) else ""
                    if "gzip" in enc or raw_bytes[:2] == b"\x1f\x8b":
                        try:
                            dobj = zlib.decompressobj(16 + zlib.MAX_WBITS)
                            out = dobj.decompress(raw_bytes, max_decomp + 1)
                            if len(out) > max_decomp or dobj.unconsumed_tail:
                                raise PublicDataError(f"Gzip 解壓超過上限（>{max_decomp // (1024 * 1024)}MB）：{host}")
                            out += dobj.flush()
                            if len(out) > max_decomp:
                                raise PublicDataError(f"Gzip 解壓超過上限（>{max_decomp // (1024 * 1024)}MB）：{host}")
                            return out
                        except (OSError, zlib.error):
                            return raw_bytes
                    return raw_bytes
            except (urllib.error.URLError, FileNotFoundError, ssl.SSLError, *RETRYABLE_ERRORS) as e:
                if (not use_curl) and (not self._custom_opener) and self._is_mops_tls_eof_glitch(e, host):
                    self._mops_via_curl = True
                    self._throttle(host)
                    return self._schannel_curl_read(url, body, timeout=30)
                if attempt >= len(self.retry_delays) or not self._retryable(e, host):
                    raise
                if isinstance(e, urllib.error.HTTPError):
                    e.close()
                detail = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__
                print(f"[public_data] {host} 暫時性錯誤（{detail}），{self.retry_delays[attempt]:g} 秒後重試 "
                      f"{attempt + 1}/{len(self.retry_delays)}", file=sys.stderr)
                time.sleep(self.retry_delays[attempt])
                attempt += 1

    def invalidate(self, url: str, data: dict | None = None) -> bool:
        """刪除指定請求的本機快取（例如當日尚未公布之空資料表，避免隔日被永久快取鎖死）。

        刪不掉（檔案正被防毒或另一支排程開著）不算錯：清快取只是善後，不能讓它把整趟每日更新中斷。
        內容檔與 meta 檔只要刪掉其中一個，這筆快取就不會再命中；兩個都刪不掉就留到下一輪再清。"""
        body = urllib.parse.urlencode(data).encode("ascii") if data else None
        cf = self._cache_file(url, body)
        meta_f = cf.with_suffix(".json")
        removed = False
        for p in (cf, meta_f):
            try:
                p.unlink()
                removed = True
            except OSError:  # 含檔案本來就不在
                pass
        return removed

    def fetch(
        self,
        url: str,
        data: dict | None = None,
        ttl: float | None = SNAPSHOT_TTL,
        *,
        force_refresh: bool = False,
        store_cache: bool = True,
        headers: dict[str, str] | None = None,
    ) -> tuple[bytes, dict]:
        """回傳 (原始位元組, meta)。ttl=None 代表永久快取（已結束的期別）；force_refresh=True 強制重抓並覆寫快取。

        store_cache=False：不讀也不寫本機快取（大檔一次性下載用，例如 SEC 季度索引，避免快取目錄堆到數百 MB）。
        headers 僅供本次 HTTP 請求使用（例如 Authorization），絕不寫入快取鍵值、meta 檔或日誌。"""
        host = self.check_host(url)
        body = urllib.parse.urlencode(data).encode("ascii") if data else None
        cf = self._cache_file(url, body)
        meta_f = cf.with_suffix(".json")
        if store_cache and not force_refresh and cf.exists() and meta_f.exists():
            try:
                age = time.time() - cf.stat().st_mtime
                if ttl is None or age < ttl:
                    meta = json.loads(meta_f.read_text(encoding="utf-8"))
                    if isinstance(meta, dict):
                        meta["from_cache"] = True
                        return cf.read_bytes(), meta
            except (OSError, json.JSONDecodeError, ValueError):
                pass

        raw = self._request(url, host, body, extra_headers=headers)
        if not raw.strip():
            raise PublicDataError(f"來源回傳空白內容，不寫入快取：{url}")
        meta = {"url": url, "post": data or None, "fetched_at": _dt.datetime.now().isoformat(timespec="seconds")}
        if any("查詢過於頻繁".encode(enc) in raw for enc in ("utf-8", "cp950")):
            raise PublicDataError(f"MOPS 回應查詢過於頻繁，停止並稍後再試：{url}")
        if not store_cache:
            meta["from_cache"] = False
            return raw, meta
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        meta_b = json.dumps(meta, ensure_ascii=False, allow_nan=False).encode("utf-8")
        tmp_cf = tmp_meta = None
        try:
            with tempfile.NamedTemporaryFile(dir=str(self.cache_dir), prefix=".ua_cache_", suffix=".tmp", delete=False) as tf_cf:
                tmp_cf = tf_cf.name
                tf_cf.write(raw)
                tf_cf.flush()
                os.fsync(tf_cf.fileno())
            with tempfile.NamedTemporaryFile(dir=str(self.cache_dir), prefix=".ua_meta_", suffix=".tmp", delete=False) as tf_m:
                tmp_meta = tf_m.name
                tf_m.write(meta_b)
                tf_m.flush()
                os.fsync(tf_m.fileno())
            os.replace(tmp_cf, cf)
            tmp_cf = None
            os.replace(tmp_meta, meta_f)
            tmp_meta = None
        finally:
            for leftover in (tmp_cf, tmp_meta):
                if leftover and os.path.exists(leftover):
                    try:
                        os.unlink(leftover)
                    except OSError:
                        pass
        meta["from_cache"] = False
        return raw, meta


# ── 解析（純函式，離線可測） ───────────────────────────────────────────

def decode_html(raw: bytes) -> str:
    for enc in ("utf-8", "cp950", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def to_number(s: str | None):
    if s is None:
        return None
    s = str(s).strip().replace(",", "")
    if s in ("", "-", "--", "N/A"):
        return None
    neg = s.startswith("(") and s.endswith(")")
    if neg:
        s = s[1:-1].strip()
        if s.startswith("-"):
            return None
    try:
        v = float(s)
    except ValueError:
        return None
    if not math.isfinite(v):
        return None
    return -v if neg else v


def _rows(html_text: str) -> list[list[str]]:
    out = []
    for r in re.findall(r"<tr[^>]*>(.*?)</tr>", html_text, re.S | re.I):
        cells = [_html.unescape(re.sub(r"<[^>]+>", "", c)).replace("\xa0", " ").strip()
                 for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", r, re.S | re.I)]
        if cells:
            out.append(cells)
    return out


def parse_balance_sheet(html_text: str) -> dict:
    """MOPS t164sb03：回傳 {'unit','columns',[期別], 'items': {科目: [本期, 上年底, 去年同期]}}。金額單位：仟元。"""
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html_text))
    if "合併資產負債表" not in text and "資產負債表" not in text:
        raise PublicDataError("不是資產負債表頁面（可能查無資料或被限流）")
    cols = re.findall(r"(\d{3})年(\d{2})月(\d{2})日", text)[:3]
    items: dict[str, list] = {}
    for cells in _rows(html_text):
        name = cells[0]
        if not name or name in items:
            continue
        vals = [to_number(c) for c in cells[1::2]][:3]  # 金額欄（跳過百分比欄）；年報只有 2 期
        if len(vals) >= 2 and any(v is not None for v in vals):
            items[name] = vals + [None] * (3 - len(vals))
    unit = "仟元" if "仟元" in text else None
    return {"unit": unit, "columns": ["{}-{}-{}".format(int(y) + 1911, m, d) for y, m, d in cols], "items": items}


def parse_income_statement(html_text: str, season: int | None = None) -> dict:
    """MOPS t164sb04：回傳 {'layout': 'quarter'|'annual', 'items': {科目: [...]}}。

    quarter（Q2、Q3）：[本季, 去年同季, 本年累計, 去年累計]
    q1：[本季, 去年同季]（本季即累計）
    annual（Q4 申報的是全年）：[本年度, 去年度]
    金額單位：仟元；每股盈餘單位：元。
    """
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html_text))
    if "損益表" not in text:
        raise PublicDataError("不是綜合損益表頁面（可能查無資料或被限流）")
    items: dict[str, list] = {}
    layout = None
    for cells in _rows(html_text):
        name = cells[0]
        amounts = [to_number(c) for c in cells[1::2]]
        if not name or not any(v is not None for v in amounts):
            continue
        if layout is None and len(amounts) in (2, 4):
            if len(amounts) == 4:
                layout = "quarter"
            else:  # 2 欄：Q1 是 [本季, 去年同季]（本季即累計），Q4 是 [本年度, 去年度]
                layout = "q1" if season == 1 else "annual"
        if name not in items:
            items[name] = amounts
    return {"layout": layout, "items": items}


def parse_cash_flow(html_text: str) -> dict:
    """MOPS t164sb05：回傳 {'unit','columns', 'items': {科目: [本年累計, 去年同期累計]}}。
    現金流量表是年初至今累計（Q4 即全年），只有金額欄、沒有百分比欄。金額單位：仟元。"""
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html_text))
    if "現金流量表" not in text:
        raise PublicDataError("不是現金流量表頁面（可能查無資料或被限流）")
    cols = ["{}-{}～{}-{}".format(int(a) + 1911, b, int(d) + 1911, e)
            for a, b, _, d, e, _ in re.findall(r"(\d{3})年(\d{2})月(\d{2})日至(\d{3})年(\d{2})月(\d{2})日", text)[:2]]
    if not cols:  # Q4 申報的表頭是「114年度」
        cols = [f"{int(y) + 1911} 全年" for y in re.findall(r"(\d{3})年度", text)[:2]]
    items: dict[str, list] = {}
    for cells in _rows(html_text):
        name = cells[0]
        if not name or name in items:
            continue
        vals = [to_number(c) for c in cells[1:3]]
        if any(v is not None for v in vals):
            items[name] = vals + [None] * (2 - len(vals))
    return {"unit": "仟元" if "仟元" in text else None, "columns": cols, "items": items}


def parse_monthly_revenue(html_text: str) -> dict:
    """MOPS t21sc03 月營收彙總檔：回傳 {公司代號: {...}}。金額單位：仟元。"""
    out = {}
    for cells in _rows(html_text):
        if len(cells) >= 10 and re.fullmatch(r"\d{4,6}", cells[0] or ""):
            out[cells[0]] = {
                "name": cells[1],
                "revenue": to_number(cells[2]),
                "prev_month": to_number(cells[3]),
                "last_year_month": to_number(cells[4]),
                "mom_pct": to_number(cells[5]),
                "yoy_pct": to_number(cells[6]),
                "cum_revenue": to_number(cells[7]),
                "cum_last_year": to_number(cells[8]),
                "cum_yoy_pct": to_number(cells[9]),
                "note": cells[10] if len(cells) > 10 else "",
            }
    return out


def _detect_income_sector(headers: list[str]) -> str:
    hset = set(headers)
    if "營業毛利（毛損）" in hset or "營業毛利（毛損）淨額" in hset:
        return "general"
    if "保險服務結果" in hset:
        return "ins"
    if "淨收益" in hset and "利息淨收益" in hset:
        return "fh"
    if "利息淨收益" in hset:
        return "bank"
    if "收益" in hset and "支出及費用" in hset:
        return "sec"
    return "other"


def _col_pick(row: list[str], col_idx: dict[str, int], names: tuple[str, ...]):
    for n in names:
        i = col_idx.get(n)
        if i is not None and i < len(row):
            v = to_number(row[i])
            if v is not None:
                return v
    return None


_QUARTER_ZH_MAP = {"第一季": 1, "第二季": 2, "第三季": 3, "第四季": 4, "全年度": 4, "年報": 4}
_ROC_UPLOAD_RE = re.compile(r"(\d{2,3})/(\d{1,2})/(\d{1,2})")
_YEAR_QUARTER_RE = re.compile(r"(\d{2,3})\s*年\s*(第一季|第二季|第三季|第四季|全年度|年報)")


def parse_twse_ebook_filing_dates(html_text: str, code: str, *, src: str = TWSE_EBOOK_FILING_URL) -> list[dict]:
    """純函式（100% 離線可測）：解析證交所電子書系統（doc.twse.com.tw/server-java/t57sb01）之 IFRSs 財報實際上傳日期。

    以表頭列動態定位欄位（證券代號／資料年度／資料類型／資料細節說明／上傳日期），防止官方調整欄序時靜默壞掉；
    僅採用中文正式 IFRSs 財務報告書（合併／個別／個體財報，排除英文版與非財報文件）；
    若同年度同季存在多筆（如合併與個體分別上傳），取最早實際公開上傳日期以防前視偏差。
    回傳 [{'code': '2330', 'date': '2026Q3', 'filed_date': '2026-11-13', 'src': ...}]。
    """
    code_clean = str(code).strip()
    by_q: dict[str, str] = {}
    col_idx: dict[str, int] = {}
    for cells in _rows(html_text):
        if "證券代號" in cells and "上傳日期" in cells:
            col_idx = {c.strip(): i for i, c in enumerate(cells) if c.strip()}
            continue
        if not col_idx:
            continue
        i_code = col_idx.get("證券代號", 0)
        i_yq = col_idx.get("資料年度", 1)
        i_type = col_idx.get("資料類型")
        i_det = col_idx.get("資料細節說明", 5)
        i_up = col_idx.get("上傳日期", 9)
        req_idx = [i_code, i_yq, i_det, i_up] + ([i_type] if i_type is not None else [])
        if max(req_idx) >= len(cells):
            continue
        if cells[i_code].strip() != code_clean:
            continue
        detail = cells[i_det].strip()
        if i_type is not None:
            doc_type = cells[i_type].strip()
            if "財務報告" not in doc_type:
                continue
        if "英文" in detail:
            continue
        if not any(k in detail for k in ("合併財報", "個別財報", "個體財報", "IFRSs")):
            continue
        m_q = _YEAR_QUARTER_RE.search(cells[i_yq])
        m_d = _ROC_UPLOAD_RE.search(cells[i_up])
        if not m_q or not m_d:
            continue
        ad_year = int(m_q.group(1)) + 1911
        season = _QUARTER_ZH_MAP.get(m_q.group(2))
        if not season:
            continue
        try:
            filed_iso = _dt.date(int(m_d.group(1)) + 1911, int(m_d.group(2)), int(m_d.group(3))).isoformat()
        except ValueError:
            continue
        q_lbl = f"{ad_year}Q{season}"
        old = by_q.get(q_lbl)
        if old is None or filed_iso < old:
            by_q[q_lbl] = filed_iso

    return [
        {"code": code_clean, "date": q_lbl, "filed_date": f_iso, "src": src}
        for q_lbl, f_iso in sorted(by_q.items())
    ]


def parse_mops_income_summary(html_text: str) -> dict[str, dict]:
    """MOPS ajax_t163sb04 全市場綜合損益表彙總（年初至今累計 YTD）。

    通吃頁面內全部業別子表（一般業、銀行、證券、金控、保險、異業）。
    回傳 {公司代號: {name, sector_type, revenue_ytd, cogs_ytd, gross_ytd, opex_ytd,
                      op_inc_ytd, non_op_ytd, pretax_ytd, net_parent_ytd, eps_ytd}}。
    金額單位：仟元；EPS 單位：元。
    """
    if "查無符合條件" in html_text or "資料庫中查無需求資料" in html_text:
        return {}
    out: dict[str, dict] = {}
    col_idx: dict[str, int] = {}
    sector_type = "general"
    for cells in _rows(html_text):
        if len(cells) >= 6 and "公司代號" in cells[:2]:
            col_idx = {c.strip(): i for i, c in enumerate(cells) if c.strip()}
            sector_type = _detect_income_sector(cells)
            continue
        if not col_idx:
            continue
        i_code = col_idx.get("公司代號", 0)
        i_name = col_idx.get("公司名稱", 1)
        if i_code >= len(cells):
            continue
        code = (cells[i_code] or "").strip()
        if not re.fullmatch(r"\d{4,6}", code):
            continue
        rev = _col_pick(cells, col_idx, ("營業收入", "淨收益", "收益", "收入"))
        if rev is None and sector_type == "bank":
            a = _col_pick(cells, col_idx, ("利息淨收益",))
            b = _col_pick(cells, col_idx, ("利息以外淨損益", "利息以外淨收益"))
            if a is not None or b is not None:
                rev = round((a or 0.0) + (b or 0.0), 2)
        cogs = _col_pick(cells, col_idx, ("營業成本",))
        gross = _col_pick(cells, col_idx, ("營業毛利（毛損）淨額", "營業毛利（毛損）"))
        opex = _col_pick(cells, col_idx, ("營業費用", "支出及費用", "支出"))
        op_inc = _col_pick(cells, col_idx, ("營業利益（損失）", "營業利益"))
        non_op = _col_pick(cells, col_idx, ("營業外收入及支出", "營業外損益"))
        pretax = _col_pick(cells, col_idx, (
            "稅前淨利（淨損）", "繼續營業單位稅前淨利（淨損）",
            "繼續營業單位稅前損益", "繼續營業單位稅前純益（純損）",
        ))
        net_parent = _col_pick(cells, col_idx, (
            "淨利（淨損）歸屬於母公司業主", "淨利（損）歸屬於母公司業主",
            "本期淨利（淨損）", "本期稅後淨利（淨損）",
        ))
        eps = _col_pick(cells, col_idx, ("基本每股盈餘（元）", "基本每股盈餘"))
        out[code] = {
            "name": (cells[i_name] if i_name < len(cells) else "").strip(),
            "sector_type": sector_type,
            "revenue_ytd": rev,
            "cogs_ytd": cogs,
            "gross_ytd": gross,
            "opex_ytd": opex,
            "op_inc_ytd": op_inc,
            "non_op_ytd": non_op,
            "pretax_ytd": pretax,
            "net_parent_ytd": net_parent,
            "eps_ytd": eps,
        }
    return out


def parse_mops_balance_summary(html_text: str) -> dict[str, dict]:
    """MOPS ajax_t163sb05 全市場資產負債表彙總（期末存量）。

    注意：全市場彙總表僅列大分類（流動／非流動資產與負債、總資產、總負債、股本、權益、每股淨值），
    不含單股存貨與合約負債細項（需另由個股 ajax_t164sb03 取得）。金額單位：仟元；每股淨值：元。
    """
    if "查無符合條件" in html_text or "資料庫中查無需求資料" in html_text:
        return {}
    out: dict[str, dict] = {}
    col_idx: dict[str, int] = {}
    for cells in _rows(html_text):
        if len(cells) >= 6 and "公司代號" in cells[:2]:
            col_idx = {c.strip(): i for i, c in enumerate(cells) if c.strip()}
            continue
        if not col_idx:
            continue
        i_code = col_idx.get("公司代號", 0)
        i_name = col_idx.get("公司名稱", 1)
        if i_code >= len(cells):
            continue
        code = (cells[i_code] or "").strip()
        if not re.fullmatch(r"\d{4,6}", code):
            continue
        eq_parent = _col_pick(cells, col_idx, (
            "歸屬於母公司業主之權益合計", "歸屬於母公司業主權益合計", "歸屬於母公司業主之權益",
        ))
        eq_total = _col_pick(cells, col_idx, ("權益總計", "權益總額"))
        if eq_parent is None:
            eq_parent = eq_total
        out[code] = {
            "name": (cells[i_name] if i_name < len(cells) else "").strip(),
            "current_assets": _col_pick(cells, col_idx, ("流動資產",)),
            "non_current_assets": _col_pick(cells, col_idx, ("非流動資產",)),
            "total_assets": _col_pick(cells, col_idx, ("資產總計", "資產總額")),
            "current_liab": _col_pick(cells, col_idx, ("流動負債",)),
            "non_current_liab": _col_pick(cells, col_idx, ("非流動負債",)),
            "total_liab": _col_pick(cells, col_idx, ("負債總計", "負債總額")),
            "share_capital": _col_pick(cells, col_idx, ("股本",)),
            "equity_parent": eq_parent,
            "equity_total": eq_total,
            "nav_per_share": _col_pick(cells, col_idx, ("每股參考淨值",)),
        }
    return out


def find_item(items: dict, *keywords: str, exclude: tuple = ()) -> list[tuple[str, list]]:
    return [(k, v) for k, v in items.items() if any(kw in k for kw in keywords) and not any(x in k for x in exclude)]


# TPEx 部分表格用英文欄位名，統一成 TWSE 的中文欄位
_KEY_ALIASES = {"SecuritiesCompanyCode": "公司代號", "CompanyName": "公司名稱", "Year": "年度", "Season": "季別", "Date": "出表日期"}


def _normalize_row(row: dict) -> dict:
    return {_KEY_ALIASES.get(k, k): v for k, v in row.items()}


# ── 高階查詢 ─────────────────────────────────────────────────────────

def _sourced(value, unit, period, meta, note=None):
    return {"value": value, "unit": unit, "period": period, "source": meta.get("url") if meta else None,
            "fetched_at": meta.get("fetched_at") if meta else None, "note": note}


class PublicData:
    def __init__(self, http: PublicHttp | None = None):
        self.http = http or PublicHttp()

    def _openapi(self, market: str, table: str):
        """table 例：t187ap05（月營收）、t187ap06_ci（一般業損益表）、t187ap07_ci（一般業資產負債表）。"""
        base, _, sub = table.partition("_")
        suffix = f"_{sub}" if sub else ""
        url = f"{TWSE_OPENAPI}/{base}_L{suffix}" if market == "sii" else f"{TPEX_OPENAPI}/mopsfin_{base}_O{suffix}"
        raw, meta = self.http.fetch(url)
        return [_normalize_row(r) for r in json.loads(raw.decode("utf-8"))], meta

    def market_of(self, code: str) -> str:
        for mkt, table in (("sii", "t187ap05"), ("otc", "t187ap05")):
            rows, _ = self._openapi(mkt, table)
            if any(r.get("公司代號") == code for r in rows):
                return mkt
        raise PublicDataError(f"{code} 不在上市或上櫃月營收清單（可能是興櫃、ETF 或代號錯誤）")

    def income_snapshot(self, code: str, market: str) -> dict:
        rows, meta = self._openapi(market, "t187ap06_ci")
        r = next((x for x in rows if x.get("公司代號") == code), None)
        if not r:
            return {"error": "一般業綜合損益表查無此公司（金融、保險等產業用不同表格，尚未支援）"}
        period = f"{int(r['年度']) + 1911}Q{r['季別']} 累計"
        return {
            "name": r.get("公司名稱"),
            "roc_year": int(r["年度"]), "season": int(r["季別"]),
            "revenue": _sourced(to_number(r.get("營業收入")), "仟元", period, meta),
            "operating_income": _sourced(to_number(r.get("營業利益（損失）")), "仟元", period, meta),
            "net_income_parent": _sourced(to_number(r.get("淨利（淨損）歸屬於母公司業主")), "仟元", period, meta),
            "eps": _sourced(to_number(r.get("基本每股盈餘（元）")), "元", period, meta),
        }

    def balance_items(self, code: str, roc_year: int, season: int) -> dict:
        raw, meta = self.http.fetch(MOPS_BALANCE_SHEET, data={
            "encodeURIComponent": 1, "step": 1, "firstin": 1, "off": 1, "queryName": "co_id",
            "inpuType": "co_id", "TYPEK": "all", "isnew": "false", "co_id": code,
            "year": roc_year, "season": f"{season:02d}"}, ttl=None)
        bs = parse_balance_sheet(decode_html(raw))
        period = f"{roc_year + 1911}Q{season} 期末"
        inv = find_item(bs["items"], "存貨", exclude=("備抵", "跌價"))
        inv_val = inv[0][1][0] if inv else None
        cl = find_item(bs["items"], "合約負債")
        cl_val = sum(v[0] for _, v in cl if v[0] is not None) if cl else None
        return {
            "inventory": _sourced(inv_val, bs["unit"], period, meta,
                                  None if inv else "資產負債表未單獨列示存貨"),
            "contract_liabilities": _sourced(cl_val, bs["unit"], period, meta,
                                             "、".join(k for k, _ in cl) if cl else "資產負債表未單獨列示合約負債（可能併入其他負債，需看附註）"),
        }

    def monthly_revenue(self, code: str, market: str, roc_year: int, month: int) -> dict:
        today = _dt.date.today()
        closed = (roc_year + 1911, month) < (today.year, today.month)
        for kind in (0, 1):  # 0 國內公司、1 國外（KY）公司
            url = MOPS_MONTHLY_REVENUE.format(mkt=market, roc_year=roc_year, month=month, kind=kind)
            raw, meta = self.http.fetch(url, ttl=None if closed else SNAPSHOT_TTL)
            table = parse_monthly_revenue(decode_html(raw))
            if code in table:
                row = table[code]
                return {k: (_sourced(v, "仟元" if "revenue" in k or k in ("prev_month", "last_year_month", "cum_last_year") else "%",
                                     f"{roc_year + 1911}-{month:02d}", meta) if isinstance(v, float) else v)
                        for k, v in row.items()}
        return {"error": f"{roc_year + 1911}-{month:02d} 月營收檔查無 {code}"}

    # ── 全市場單季彙總表與全市場單月營收（批次抓取、已結束期別永久快取） ──

    def market_income_summary(self, market: str, roc_year: int, season: int) -> tuple[dict[str, dict], dict]:
        """全市場單季綜合損益表彙總（ajax_t163sb04），market 為 'sii' 或 'otc'。"""
        data = {"encodeURIComponent": 1, "step": 1, "firstin": 1, "off": 1, "isQuery": "Y",
                "TYPEK": market, "year": str(roc_year), "season": f"{season:02d}"}
        raw, meta = self.http.fetch(MOPS_INCOME_SUMMARY, data=data, ttl=None)
        return parse_mops_income_summary(decode_html(raw)), meta

    def market_balance_summary(self, market: str, roc_year: int, season: int) -> tuple[dict[str, dict], dict]:
        """全市場單季資產負債表彙總（ajax_t163sb05），market 為 'sii' 或 'otc'。"""
        data = {"encodeURIComponent": 1, "step": 1, "firstin": 1, "off": 1, "isQuery": "Y",
                "TYPEK": market, "year": str(roc_year), "season": f"{season:02d}"}
        raw, meta = self.http.fetch(MOPS_BALANCE_SUMMARY, data=data, ttl=None)
        return parse_mops_balance_summary(decode_html(raw)), meta

    def market_monthly_revenue(self, market: str, roc_year: int, month: int) -> tuple[dict[str, dict], list[dict]]:
        """全市場單月營收（民國 102 年起合併國內 kind=0 與國外 KY kind=1；民國 101 年以前自動切換 ROC GAAP 單檔網址）。"""
        today = _dt.date.today()
        closed = (roc_year + 1911, month) < (today.year, today.month)
        merged: dict[str, dict] = {}
        metas: list[dict] = []
        urls = (
            [MOPS_MONTHLY_REVENUE_PRE_IFRS.format(mkt=market, roc_year=roc_year, month=month)]
            if int(roc_year) <= 101
            else [MOPS_MONTHLY_REVENUE.format(mkt=market, roc_year=roc_year, month=month, kind=kind) for kind in (0, 1)]
        )
        last_err: Exception | None = None
        for url in urls:
            try:
                raw, meta = self.http.fetch(url, ttl=None if closed else SNAPSHOT_TTL)
            except PublicDataError:
                raise
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    raise PublicDataError(f"HTTP 429 頻率受限，停止並稍後再試：{url}") from exc
                last_err = exc
                continue
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
                last_err = exc
                continue
            metas.append(meta)
            for code, row in parse_monthly_revenue(decode_html(raw)).items():
                row_copy = dict(row, _src=meta.get("url") or url)
                merged[code] = row_copy
        if not metas and last_err is not None:
            raise PublicDataError(f"月營收取得失敗 ({market} {roc_year}-{month:02d}): {last_err}") from last_err
        return merged, metas

    # ── 逐季財報（每季 2 個 MOPS 請求；已結束的季度永久快取） ──

    def _mops_post(self, url, code, roc_year, season):
        raw, meta = self.http.fetch(url, data={
            "encodeURIComponent": 1, "step": 1, "firstin": 1, "off": 1, "queryName": "co_id",
            "inpuType": "co_id", "TYPEK": "all", "isnew": "false", "co_id": code,
            "year": roc_year, "season": f"{season:02d}"}, ttl=None)
        return decode_html(raw), meta

    @staticmethod
    def _pick(items: dict, names: tuple, idx: int = 0):
        for n in names:
            if n in items and len(items[n]) > idx and items[n][idx] is not None:
                return items[n][idx]
        return None

    def quarter_raw(self, code: str, roc_year: int, season: int) -> dict:
        """單一季度的原始數字（單季損益在 Q4 先放全年，由 quarters() 換算）。"""
        is_html, is_meta = self._mops_post(MOPS_INCOME_STATEMENT, code, roc_year, season)
        bs_html, bs_meta = self._mops_post(MOPS_BALANCE_SHEET, code, roc_year, season)
        inc = parse_income_statement(is_html, season)
        bs = parse_balance_sheet(bs_html)
        it, bi = inc["items"], bs["items"]
        names = {
            "revenue": ("營業收入合計", "營業收入淨額", "收入合計"),
            "cogs": ("營業成本合計", "營業成本"),
            "gross": ("營業毛利（毛損）淨額", "營業毛利（毛損）"),
            "op_income": ("營業利益（損失）",),
            "net_income": ("本期淨利（淨損）",),
            "net_parent": ("母公司業主（淨利／損）", "淨利（淨損）歸屬於母公司業主", "母公司業主"),
            "eps": ("基本每股盈餘", "基本每股盈餘（元）"),
        }
        q = {"code": code, "roc_year": roc_year, "season": season, "label": f"{roc_year + 1911}Q{season}",
             "layout": inc["layout"],
             "sources": {"income_statement": is_meta.get("url"), "balance_sheet": bs_meta.get("url"),
                         "fetched_at": is_meta.get("fetched_at")}}
        for key, ns in names.items():
            if inc["layout"] == "quarter":
                q[key] = self._pick(it, ns, 0)
                q[key + "_ly"] = self._pick(it, ns, 1)
                q[key + "_cum"] = self._pick(it, ns, 2)
                q[key + "_cum_ly"] = self._pick(it, ns, 3)
            elif inc["layout"] == "q1":
                q[key] = q[key + "_cum"] = self._pick(it, ns, 0)
                q[key + "_ly"] = q[key + "_cum_ly"] = self._pick(it, ns, 1)
            else:  # annual：Q4 申報只有全年
                q[key] = None
                q[key + "_ly"] = None
                q[key + "_cum"] = self._pick(it, ns, 0)
                q[key + "_cum_ly"] = self._pick(it, ns, 1)
        if q["net_parent_cum"] is None:
            for k in ("", "_ly", "_cum", "_cum_ly"):
                q["net_parent" + k] = q["net_income" + k]
        inv = find_item(bi, "存貨", exclude=("備抵", "跌價"))
        q["inventory"] = inv[0][1][0] if inv else None
        cl = find_item(bi, "合約負債")
        q["contract_liabilities"] = sum(v[0] for _, v in cl if v[0] is not None) if cl else None
        q["contract_liabilities_items"] = [k for k, _ in cl]
        q["equity_parent"] = self._pick(bi, ("歸屬於母公司業主之權益合計", "歸屬於母公司業主之權益"), 0)
        q["equity_total"] = self._pick(bi, ("權益總計", "權益總額"), 0)
        q["total_assets"] = self._pick(bi, ("資產總計", "資產總額"), 0)
        # 5.5 Stage B 補抓應收帳款（含關係人與票據）與不動產廠房設備（零額外請求）
        ar_items = find_item(bi, "應收帳款淨額", "應收帳款－關係人淨額", "應收票據淨額", exclude=("其他應收款", "備抵"))
        q["receivables"] = round(sum(v[0] for _, v in ar_items if v[0] is not None), 2) if ar_items else None
        q["ppe"] = self._pick(bi, ("不動產、廠房及設備", "不動產、廠房及設備淨額"), 0)
        return q

    # ── 自由現金流與折舊攤銷（現金流量表，年初至今累計） ──

    CF_NAMES = {
        "ocf": ("營業活動之淨現金流入（流出）",),
        "capex": ("取得不動產、廠房及設備",),
        "depreciation": ("折舊費用", "折舊"),
        "amortization": ("攤銷費用", "攤銷"),
        "inv_cash_chg": ("存貨（增加）減少",),
    }

    def cash_flow_ytd(self, code: str, roc_year: int, season: int) -> dict:
        html_text, meta = self._mops_post(MOPS_CASH_FLOW, code, roc_year, season)
        cf = parse_cash_flow(html_text)
        out = {"label": f"{roc_year + 1911} 年 1～Q{season} 累計", "source": meta.get("url"),
               "fetched_at": meta.get("fetched_at"), "columns": cf["columns"]}
        for key, ns in self.CF_NAMES.items():
            out[key] = self._pick(cf["items"], ns, 0)
            out[key + "_ly"] = self._pick(cf["items"], ns, 1)
        if out["ocf"] is not None and out["capex"] is None:
            out["capex"] = 0.0  # 當期沒有購置不動產、廠房及設備
            out["capex_note"] = "現金流量表沒有「取得不動產、廠房及設備」，當作 0"
        return out

    def fcf_ttm(self, code: str, market: str | None = None) -> dict:
        """近四季自由現金流與折舊攤銷（OCF + CAPEX，單位仟元）。
        近四季 = 今年累計 + 去年全年 − 去年同期累計；最新是 Q4 時直接用全年。"""
        market = market or self.market_of(code)
        y, s = self.latest_season(code, market)
        cur = self.cash_flow_ytd(code, y, s)
        parts = [cur]
        dep_ttm = None
        amort_ttm = None
        if s == 4:
            ocf, capex = cur["ocf"], cur["capex"]
            dep_ttm, amort_ttm = cur.get("depreciation"), cur.get("amortization")
            period = f"{y + 1911} 全年"
        else:
            full = self.cash_flow_ytd(code, y - 1, 4)
            parts.append(full)
            vals = (cur["ocf"], full["ocf"], cur["ocf_ly"], cur["capex"], full["capex"], cur["capex_ly"])
            if any(v is None for v in vals):
                return {"value": None, "unit": "仟元", "note": "現金流量表缺營業活動或資本支出科目", "parts": parts}
            ocf = cur["ocf"] + full["ocf"] - cur["ocf_ly"]
            capex = cur["capex"] + full["capex"] - cur["capex_ly"]
            if all(v is not None for v in (cur.get("depreciation"), full.get("depreciation"), cur.get("depreciation_ly"))):
                dep_ttm = cur["depreciation"] + full["depreciation"] - cur["depreciation_ly"]
            if all(v is not None for v in (cur.get("amortization"), full.get("amortization"), cur.get("amortization_ly"))):
                amort_ttm = cur["amortization"] + full["amortization"] - cur["amortization_ly"]
            period = f"{y + 1911 - 1}Q{s + 1}～{y + 1911}Q{s}"
        if ocf is None or capex is None:
            return {"value": None, "unit": "仟元", "note": "現金流量表缺營業活動或資本支出科目", "parts": parts}
        dep_amort_ttm = (
            round((dep_ttm or 0.0) + (amort_ttm or 0.0), 2)
            if (dep_ttm is not None or amort_ttm is not None)
            else None
        )
        return {"value": ocf + capex, "ocf": ocf, "capex": capex,
                "depreciation_ttm": dep_ttm, "amortization_ttm": amort_ttm, "dep_amort_ttm": dep_amort_ttm,
                "unit": "仟元", "period": period,
                "note": "自由現金流 = 營業活動淨現金流 + 取得不動產、廠房及設備（未扣無形資產、租賃本金）",
                "sources": [p["source"] for p in parts], "parts": parts}

    def stock_ebook_filing_dates(self, code: str, roc_year: int) -> tuple[list[dict], dict]:
        """從證交所公開電子書系統（doc.twse.com.tw/server-java/t57sb01）取得單股指定民國年度各季實際財報上傳日期。

        金控／金融股（28xx）或含子母公司選單（check2858）之代號需帶 check2858=Y 才會直接回傳財報清單；
        一般代號維持原參數以 100% 命中既有本機快取，若回應頁出現 check2858 選單則自動補帶 check2858=Y。
        """
        code_s = str(code).strip()
        cur_roc = _dt.date.today().year - 1911
        ttl = None if roc_year <= cur_roc - 2 else SNAPSHOT_TTL

        def _build_ebook_url(with_check2858: bool) -> str:
            params = {
                "step": "1", "colorchg": "1", "co_id": code_s,
                "year": str(int(roc_year)), "seamon": "", "mtype": "A",
            }
            if with_check2858:
                params["check2858"] = "Y"
            return f"{TWSE_EBOOK_FILING_URL}?{urllib.parse.urlencode(params)}"

        use_2858 = len(code_s) == 4 and code_s.startswith(("28", "58", "60"))
        url = _build_ebook_url(use_2858)
        raw, meta = self.http.fetch(url, ttl=ttl)
        html_text = decode_html(raw)
        if (not use_2858) and ("check2858" in html_text) and ("證券代號" not in html_text):
            self.http.invalidate(url)
            url = _build_ebook_url(True)
            raw, meta = self.http.fetch(url, ttl=ttl)
            html_text = decode_html(raw)

        # 限流頁（HTTP 200、約 469 bytes，內文「查詢過量，請稍後再查詢!」）：清快取並拋出可辨識的錯誤，讓批次端暫停後重試
        if "查詢過量" in html_text:
            self.http.invalidate(url)
            raise PublicDataError(f"證交所電子書查詢過量（限流），已清除快取：{url}")
        # P2-11：若回應頁既無「證券代號」表頭亦非正式「查無」頁面（疑似限流／錯誤頁），立即清快取並拋錯
        if ("證券代號" not in html_text) and ("查無" not in html_text) and ("沒有符合" not in html_text):
            self.http.invalidate(url)
            raise PublicDataError(f"證交所電子書頁缺少表頭（疑似暫時異常或限流），已清除快取：{url}")
        rows = parse_twse_ebook_filing_dates(html_text, code_s, src=meta.get("url") or url)
        return rows, meta

    def latest_season(self, code: str, market: str) -> tuple[int, int]:
        inc = self.income_snapshot(code, market)
        if "roc_year" not in inc:
            raise PublicDataError(inc.get("error", "查無最新財報季度"))
        return inc["roc_year"], inc["season"]

    @staticmethod
    def _prev(y, s):
        return (y, s - 1) if s > 1 else (y - 1, 4)

    def quarters(self, code: str, n: int = 5, market: str | None = None) -> list[dict]:
        """最近 n 季（舊→新），Q4 單季值以全年減前三季累計換算。"""
        market = market or self.market_of(code)
        y, s = self.latest_season(code, market)
        seq = []
        for _ in range(n):
            seq.append((y, s))
            y, s = self._prev(y, s)
        seq.reverse()
        rows = {}
        for (yy, ss) in seq:
            rows[(yy, ss)] = self.quarter_raw(code, yy, ss)
        for (yy, ss), q in rows.items():
            if q["layout"] == "annual":
                q3 = rows.get((yy, 3)) or self.quarter_raw(code, yy, 3)
                for key in ("revenue", "cogs", "gross", "op_income", "net_income", "net_parent", "eps"):
                    a, b = q.get(key + "_cum"), q3.get(key + "_cum")
                    q[key] = round(a - b, 2) if a is not None and b is not None else None
                    a, b = q.get(key + "_cum_ly"), q3.get(key + "_cum_ly")
                    q[key + "_ly"] = round(a - b, 2) if a is not None and b is not None else None
                q["q4_derived"] = "單季值 = 全年 − 前三季累計"
        return [rows[k] for k in seq]

    def summary(self, code: str) -> dict:
        market = self.market_of(code)
        inc = self.income_snapshot(code, market)
        out = {"code": code, "market": "上市" if market == "sii" else "上櫃", "income": inc}
        if "roc_year" in inc:
            y, s = inc["roc_year"], inc["season"]
            out["balance"] = self.balance_items(code, y, s)
            py, ps = (y, s - 1) if s > 1 else (y - 1, 4)
            prev = self.balance_items(code, py, ps)
            out["balance_prev_quarter"] = prev
            cur_cl, prev_cl = out["balance"]["contract_liabilities"]["value"], prev["contract_liabilities"]["value"]
            out["contract_liabilities_qoq_pct"] = (round((cur_cl - prev_cl) / prev_cl * 100, 2)
                                                   if cur_cl is not None and prev_cl else None)
        rev_rows, _ = self._openapi(market, "t187ap05")
        r = next((x for x in rev_rows if x.get("公司代號") == code), {})
        ym = r.get("資料年月")
        if ym:
            out["latest_revenue_month"] = self.monthly_revenue(code, market, int(ym[:-2]), int(ym[-2:]))
        return out


def _fmt(d):
    if not isinstance(d, dict) or "value" not in d:
        return str(d)
    v = d["value"]
    if v is None:
        return f"無資料（{d.get('note') or '來源未提供'}）"
    s = f"{v:,.2f}" if isinstance(v, float) and not v.is_integer() else f"{v:,.0f}"
    return f"{s} {d['unit'] or ''}（{d['period']}）"


def main(codes):
    pd = PublicData()
    for code in codes:
        s = pd.summary(code)
        inc, bal = s["income"], s.get("balance", {})
        print(f"\n## {code} {inc.get('name', '')}（{s['market']}）")
        rev = s.get("latest_revenue_month", {})
        print(f"- 最新月營收：{_fmt(rev.get('revenue'))}，年增 {_fmt(rev.get('yoy_pct'))}")
        print(f"- 累計營收：{_fmt(inc.get('revenue'))}")
        print(f"- 累計營業利益：{_fmt(inc.get('operating_income'))}")
        print(f"- 累計 EPS：{_fmt(inc.get('eps'))}")
        print(f"- 存貨：{_fmt(bal.get('inventory'))}")
        print(f"- 合約負債：{_fmt(bal.get('contract_liabilities'))}，季增 {s.get('contract_liabilities_qoq_pct')}%")
        print(f"- 來源：{inc.get('eps', {}).get('source')}；{bal.get('inventory', {}).get('source')}；{rev.get('revenue', {}).get('source') if isinstance(rev.get('revenue'), dict) else ''}")


if __name__ == "__main__":
    main(sys.argv[1:] or ["2330"])
