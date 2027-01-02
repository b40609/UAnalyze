"""OpenCIO 6.0 零終端機本機即時研究工作檯伺服器（`local_server.py`）。

設計鐵律：
1. 嚴格僅綁定本機迴路 `127.0.0.1`（絕不綁 `0.0.0.0`），並強制檢核 `Host` 與 POST `Origin` 標頭，
   徹底防範區網探測、DNS Rebinding 與跨站請求偽造（CSRF）。
2. 全程以唯讀連線開啟 `market.db`（`Store(readonly=True)`），零外部網路請求、零交易執行能力。
3. 解鎖純靜態 HTML 無法做到的三大即時互動能力：
   - `GET /api/stock/<CODE>`：全市場 2,000+ 檔任一冷門股即時計算 7 張互動圖、體檢卡與 13 年歷史事件勝率（Event Study）。
   - `POST /api/backtest`：瀏覽器視覺化調整多因子條件、換倉週期、停損與移動停利，即時執行 13 年全市場向量化回測並匯出單檔報表。
   - `POST /api/trade_review`：本機記憶體唯讀解析券商對帳單 CSV，執行 FIFO 損益、處置效應診斷與 `Thesis Ledger` 論點紀律對帳。

用法（於 uanalyze-mcp/ 執行，或直接雙擊根目錄 start-workbench.cmd）：
  python -X utf8 -m holdings.local_server [--port 8765] [--no-browser]
"""
from __future__ import annotations

import argparse
import http.server
import json
import re
import socket
import sys
import threading
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

from . import public_recheck
from .card import build_card, market_metrics
from .charts import build_stock_chart_pack
from .contract_canary import run_offline_canary
from .history_backfill import compute_consensus_revision_radar, get_history_coverage_status
from .sim_engine import render_backtest_html, run_backtest, run_stock_event_study
from .store import DEFAULT_DB, Store
from .trade_review import DEFAULT_LEDGER_PATH, analyze_trade_records, parse_broker_csv_with_stats, verify_kol_claim
from .trial_ledger import default_ledger_path
from .workbench import OUT_DIR, build_research_workbench

_SAFE_CODE_RE = re.compile(r"^[0-9A-Za-z]{4,6}$")
_SAFE_HTML_PAGES = {"research.html", "index.html", "regime.html", "crash.html"}
_ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
MAX_POST_BYTES = 8 * 1024 * 1024  # 8 MB 上限（足夠數萬筆對帳單 CSV，防記憶體耗盡）
REQUEST_TIMEOUT_S = 30  # 單一連線讀取逾時，防慢速連線卡住執行緒
# 頁面為單檔離線 HTML（ECharts／LWC 內嵌），需允許行內腳本；其餘一律限本機同源，禁止外連、表單送出與被嵌入
HTML_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; object-src 'none'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def _host_port(host_hdr: str | None) -> int | None:
    """Host 標頭的埠號；未帶埠號時視為 80。格式錯誤回傳 None。"""
    if not host_hdr:
        return None
    h = host_hdr.strip()
    if h.startswith("["):
        return None
    if ":" not in h:
        return 80
    try:
        return int(h.rsplit(":", 1)[1])
    except ValueError:
        return None


def _is_trusted_host(host_hdr: str | None) -> bool:
    if not host_hdr:
        return False
    h = host_hdr.strip().lower().split(":")[0]
    return h in _ALLOWED_HOSTS


def _is_trusted_origin(origin_hdr: str | None, host_hdr: str | None = None) -> bool:
    """POST 請求若帶 Origin，必須來自本機 127.0.0.1 或 localhost，且埠號（未寫時依 scheme 取 80／443）與 Host 一致。"""
    if not origin_hdr:
        return True
    try:
        parsed = urllib.parse.urlsplit(origin_hdr.strip())
        origin_port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in _ALLOWED_HOSTS:
        return False
    if origin_port is None:
        origin_port = 443 if parsed.scheme == "https" else 80
    if host_hdr is not None and origin_port != _host_port(host_hdr):
        return False
    return True


def _is_json_content_type(ct_hdr: str | None) -> bool:
    """強制 POST 請求須為 application/json，阻斷無 Origin 之跨站 HTML <form> Simple Request CSRF。"""
    if not ct_hdr:
        return False
    return ct_hdr.split(";", 1)[0].strip().lower() == "application/json"


def dispatch_api_request(
    method: str,
    path: str,
    body_bytes: bytes = b"",
    *,
    db_path: Path | str = DEFAULT_DB,
    ledger_path: Path | None = DEFAULT_LEDGER_PATH,
    trial_ledger_path: Path | None = None,
    recheck_path: Path = public_recheck.CARDS,
) -> tuple[int, dict[str, Any]]:
    """純函式風格之 API 路由核心（可直接於離線單元測試無網路呼叫驗證）。

    trial_ledger_path：回測試驗帳本；正式伺服器由 make_handler 傳入預設路徑，純函式預設 None 不記錄。
    """
    parsed = urllib.parse.urlsplit(path)
    route = parsed.path.rstrip("/") or "/"

    if route == "/api/recheck" and method in ("GET", "POST"):
        try:
            request = None
            if method == "POST":
                request = json.loads(body_bytes)
                if not isinstance(request, dict):
                    raise ValueError("請提供 JSON 物件")
            return 200, public_recheck.run(db_path, recheck_path, request)
        except (ValueError, OSError, RecursionError) as exc:
            msg = str(exc) if isinstance(exc, ValueError) and str(recheck_path) not in str(exc) else "無法存取本機卡片，請核對備份"
            return 400, {"ok": False, "error": msg}

    if method == "GET" and route == "/api/ping":
        st = Store(db_path, readonly=True)
        try:
            cov = get_history_coverage_status(st)
        finally:
            st.db.close()
        return 200, {"ok": True, "mode": "local_live", "version": "6.0.0", "coverage": cov}

    if method == "GET" and route.startswith("/api/executive_brief/"):
        from .executive_brief import read_brief
        query = urllib.parse.unquote(route.split("/api/executive_brief/", 1)[1])
        brief = read_brief(query, db_path)
        status = {"invalid": 400, "unknown": 404, "ambiguous": 409, "unavailable": 503}.get(brief["status"], 200)
        return status, {"ok": status == 200, **brief}

    if method == "GET" and route.startswith("/api/stock/"):
        code = route.split("/api/stock/", 1)[1].strip()
        if not _SAFE_CODE_RE.fullmatch(code):
            return 400, {"ok": False, "error": f"無效股票代號格式：{code!r}"}
        st = Store(db_path, readonly=True)
        try:
            chart_pack = build_stock_chart_pack(st, code, kline_days=260, include_ua=True, public_only=False)
            ev_study = run_stock_event_study(st, code)
            try:
                card_data = build_card(code, st, m=market_metrics(st, code))
            except Exception:
                card_data = None
        except Exception as e:
            return 400, {"ok": False, "error": f"個股計算失敗：{e}"}
        finally:
            st.db.close()
        return 200, {
            "ok": True,
            "code": code,
            "chart_pack": chart_pack,
            "event_study": ev_study,
            "card": card_data,
        }

    if method == "GET" and route == "/api/consensus_radar":
        st = Store(db_path, readonly=True)
        try:
            radar = compute_consensus_revision_radar(st)
        finally:
            st.db.close()
        return 200, {"ok": True, "radar": radar}

    if method == "POST" and route == "/api/backtest":
        try:
            req = json.loads(body_bytes.decode("utf-8") or "{}") if body_bytes else {}
        except ValueError as e:
            return 400, {"ok": False, "error": f"JSON 格式錯誤：{e}"}
        if not isinstance(req, dict):
            return 400, {"ok": False, "error": "請求內容須為 JSON 物件"}
        want_html = bool(req.pop("include_html", False))
        st = Store(db_path, readonly=True)
        try:
            res = run_backtest(st, req, trial_ledger=trial_ledger_path)
            if want_html:
                res["standalone_html"] = render_backtest_html(res)
        except Exception as e:
            return 400, {"ok": False, "error": str(e)}
        finally:
            st.db.close()
        return 200, {"ok": True, "result": res}

    if method == "GET" and route == "/api/contract_canary":
        return 200, {"ok": True, "canary": run_offline_canary()}

    if method == "POST" and route == "/api/trade_review":
        try:
            req = json.loads(body_bytes.decode("utf-8") or "{}") if body_bytes else {}
        except ValueError as e:
            return 400, {"ok": False, "error": f"JSON 格式錯誤：{e}"}
        if not isinstance(req, dict):
            return 400, {"ok": False, "error": "請求內容須為 JSON 物件"}
        if isinstance(req.get("verify_claim"), dict):
            c_req = req["verify_claim"]
            try:
                claim_res = verify_kol_claim(
                    claimed_win_rate=c_req.get("claimed_win_rate"),
                    claimed_trades=c_req.get("claimed_trades"),
                    claimed_winning_months=c_req.get("claimed_winning_months"),
                    total_months=c_req.get("total_months"),
                    claimed_monthly_return=c_req.get("claimed_monthly_return"),
                    payoff_ratio=c_req.get("payoff_ratio"),
                    n_candidates_pool=c_req.get("n_candidates_pool", 1000),
                    null_win_prob=c_req.get("null_win_prob", 0.5),
                )
            except Exception as e:
                return 400, {"ok": False, "error": str(e)}
            return 200, {"ok": True, "claim_verification": claim_res}
        csv_text = str(req.get("csv_text") or "")
        if not csv_text.strip():
            return 400, {"ok": False, "error": "csv_text 不可為空"}
        st = Store(db_path, readonly=True)
        try:
            recs, st_csv = parse_broker_csv_with_stats(csv_text)
            review = analyze_trade_records(
                recs,
                store=st,
                ledger_path=ledger_path,
                rejected_rows=st_csv["rejected_rows"],
                duplicate_rows=st_csv["duplicate_rows"],
            )
        except Exception as e:
            return 400, {"ok": False, "error": str(e)}
        finally:
            st.db.close()
        return 200, {"ok": True, "review": review}

    return 404, {"ok": False, "error": f"未知 API 路徑：{route}"}


def make_handler(
    db_path: Path = DEFAULT_DB,
    dash_dir: Path = OUT_DIR,
    ledger_path: Path = DEFAULT_LEDGER_PATH,
    trial_ledger_path: Path | None = None,
    recheck_path: Path = public_recheck.CARDS,
    recheck_only: bool = False,
):
    trial_path = trial_ledger_path if trial_ledger_path is not None else default_ledger_path()

    class WorkbenchHandler(http.server.BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT_S

        def log_message(self, fmt: str, *args: Any) -> None:
            # 保持終端安靜清晰，僅輸出錯誤或啟動資訊
            return

        def _send_json(self, status: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)

        def _check_security(self, is_post: bool = False) -> bool:
            if not _is_trusted_host(self.headers.get("Host")):
                self._send_json(403, {"ok": False, "error": "Forbidden Host header"})
                return False
            route = urllib.parse.urlsplit(self.path).path.rstrip("/")
            if recheck_only and route not in ("/api/recheck", "/recheck.html", ""):
                self._send_json(404, {"ok": False, "error": "Page not found"})
                return False
            if route == "/api/recheck":
                origin = self.headers.get("Origin")
                if (self.headers.get("Sec-Fetch-Site") == "cross-site"
                        or (origin and origin != "http://" + self.headers["Host"])):
                    self._send_json(403, {"ok": False, "error": "Forbidden Origin"})
                    return False
            if is_post:
                if not _is_trusted_origin(self.headers.get("Origin"), self.headers.get("Host")):
                    self._send_json(403, {"ok": False, "error": "Forbidden Origin header"})
                    return False
                if not _is_json_content_type(self.headers.get("Content-Type")):
                    self._send_json(415, {"ok": False, "error": "Content-Type must be application/json"})
                    return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_security(is_post=False):
                return
            parsed = urllib.parse.urlsplit(self.path)
            p = parsed.path
            if p.startswith("/api/"):
                status, payload = dispatch_api_request(
                    "GET", self.path, db_path=db_path, ledger_path=ledger_path,
                    trial_ledger_path=trial_path, recheck_path=recheck_path,
                )
                self._send_json(status, payload)
                return

            page_name = "research.html" if p in ("/", "", "/research.html") else p.lstrip("/")
            if recheck_only:
                page_name = "recheck.html"
            if page_name == "recheck.html" or page_name in _SAFE_HTML_PAGES or re.fullmatch(r"chart_[0-9A-Za-z]{4,6}\.html", page_name):
                target = Path(__file__).with_name(page_name) if page_name == "recheck.html" else Path(dash_dir) / page_name
                if page_name == "recheck.html" and not target.exists():
                    target = Path(__file__).with_name("recheck_basic.html")
                if target.exists() and target.is_file():
                    raw = target.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("X-Frame-Options", "DENY")
                    self.send_header("Content-Security-Policy", HTML_CSP)
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.end_headers()
                    self.wfile.write(raw)
                    return
            self._send_json(404, {"ok": False, "error": "Page not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_security(is_post=True):
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length < 0 or length > MAX_POST_BYTES:
                self._send_json(413, {"ok": False, "error": "Payload too large"})
                return
            body = self.rfile.read(length) if length > 0 else b""
            status, payload = dispatch_api_request(
                "POST", self.path, body, db_path=db_path, ledger_path=ledger_path,
                trial_ledger_path=trial_path, recheck_path=recheck_path,
            )
            self._send_json(status, payload)

    return WorkbenchHandler


def _find_free_port(preferred: int = 8765) -> int:
    for p in range(preferred, preferred + 25):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    return preferred


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="啟動 OpenCIO 6.0 本機零終端機互動工作檯伺服器（僅綁 127.0.0.1）")
    ap.add_argument("--port", type=int, default=8765, help="本機監聽埠號（預設 8765）")
    ap.add_argument("--no-browser", action="store_true", help="啟動後不自動開啟瀏覽器")
    ap.add_argument("--rebuild", action="store_true", help="啟動前先以最新資料庫離線重建 research.html")
    ap.add_argument("--recheck", action="store_true", help="只開啟本機論點重驗頁")
    args = ap.parse_args(argv)

    target_html = OUT_DIR / "research.html"
    needs_rebuild = args.rebuild or not target_html.exists()
    if not args.recheck and not needs_rebuild:
        try:
            head_chk = target_html.read_text(encoding="utf-8", errors="ignore")
            if "<title>OpenCIO " not in head_chk or (
                '"version":"6.0.0"' not in head_chk and '"version": "6.0.0"' not in head_chk
            ):
                needs_rebuild = True
        except OSError:
            needs_rebuild = True
    if needs_rebuild and not args.recheck:
        st = Store(DEFAULT_DB, readonly=True)
        try:
            build_research_workbench(st, out_dir=OUT_DIR)
        finally:
            st.db.close()

    port = _find_free_port(args.port)
    handler = make_handler(db_path=public_recheck.market_path(), recheck_only=args.recheck)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    page = "recheck.html" if args.recheck else "research.html"
    url = f"http://127.0.0.1:{port}/{page}"
    print("============================================================")
    print(" OpenCIO 本機論點重驗｜公開資料" if args.recheck else " OpenCIO 6.0 本機即時工作檯已啟動")
    print(f" 網址：{url}")
    print(" 按 Ctrl+C 或直接關閉此視窗即可停止服務。")
    print("============================================================")
    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止本機工作檯服務。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
