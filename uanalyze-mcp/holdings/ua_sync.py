"""優分析每日同步：用使用者自行登入的專用瀏覽器設定檔，收頁面本身載入的資料（不讀畫面、不另外打 API）。

為什麼不用並發（asyncio.Semaphore）
- 持股規模不大，瓶頸不是速度，而是人工介入成本以及「請求越多、越密集，越容易觸發風控」。
- 所以反過來做：
  1. 少抓：只針對需要追蹤的清單依序讀取。
  2. 像人：真的瀏覽器（Edge）、使用者自行登入、只開頁面，資料取自頁面自己發出的請求回應，
     與手動操作一致；不改 User-Agent、不隱藏自動化標記，被擋就停，不繞過。
  3. 無人值守：盤後排程跑，沒人在等，所以慢慢來（頁面之間隨機等 15～45 秒）。
- agent 不碰帳密與 token：登入狀態只存在專用設定檔 private/ua_browser/（gitignore），程式不讀出 cookie。

用法（在 uanalyze-mcp 資料夾）
  python -X utf8 -m holdings.ua_sync --login          跳出 Edge 視窗，手動登入一次
  python -X utf8 -m holdings.ua_sync --check          無頭確認登入還有效
  python -X utf8 -m holdings.ua_sync --explore URL    開一頁，記下頁面載入的 JSON（找資料來源用）
  python -X utf8 -m holdings.ua_sync --sync [代號…]    每日同步法人共識（不給代號＝全部持股）
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import random
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .portfolio import PRIVATE
from .source_tier import TIER_UA_DATA
from .ua_tables import (
    EXTRAS_DIR,
    MARKET_TABLES_DIR,
    merge_and_save_market_tables,
    parse_eps_growth_rankings,
    parse_guides,
    parse_high_rankings,
    parse_nav_classification,
    parse_order_visibility_rankings,
    parse_stock_pool,
    parse_stock_questions,
    save_stock_extras,
)

UA_DIR = PRIVATE / "ua_data"
_REAL_UA_DIR = UA_DIR.resolve()
# 自動讀的導航員欄位（parse_nav_classification 產出）；同一天有人工讀的分類時不覆蓋
NAV_AUTO_KEYS = ("nav_class", "nav_scores", "nav_primary", "cycle_stage", "nav_generated_at", "nav_src")

PROFILE = PRIVATE / "ua_browser"
STATE_F = PRIVATE / "data" / "ua_state.json"
LOG_F = PRIVATE / "ua_access_log.csv"
RAW = PRIVATE / "ua_raw"
HOME = "https://pro.uanalyze.com.tw/lab/dashboard/lynch-tengrower"
STORE_HOME = "https://store.uanalyze.com.tw/"

MAX_PAGES_PER_DAY = 300         # 只當保險絲：程式出錯無限重跑時才擋；真正的防護是循序、間隔 15～45 秒、遇 403／429／驗證碼停
GAP_SECONDS = (15, 45)          # 頁面之間隨機等待
BLOCK_HOURS = 24                # 遇到封鎖訊號後暫停多久
BLOCK_STATUS = {403, 429}
CAPTCHA_WORDS = ("captcha", "recaptcha", "驗證碼", "cf-challenge", "are you a robot")
# 這些網址的回應可能含帳號資訊，不存內容
SKIP_BODY = re.compile(r"auth|token|login|logout|session|user|member|profile|account|payment", re.I)


class Blocked(Exception):
    pass


# ── 狀態與紀錄 ─────────────────────────────────────────────────────────

def load_state() -> dict:
    try:
        return json.loads(STATE_F.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def save_state(st: dict):
    STATE_F.parent.mkdir(parents=True, exist_ok=True)
    STATE_F.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def log_access(url: str, purpose: str):
    new = not LOG_F.exists()
    with LOG_F.open("a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["時間", "網址", "用途"])
        w.writerow([dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), url, purpose])


def guard(st: dict, now: dt.datetime | None = None) -> str | None:
    """回傳不能跑的原因；可以跑回傳 None。"""
    now = now or dt.datetime.now()
    bu = st.get("blocked_until")
    if bu and now < dt.datetime.fromisoformat(bu):
        return f"暫停中，直到 {bu}（原因：{st.get('blocked_reason', '')}）"
    if st.get("pages_date") == now.date().isoformat() and st.get("pages", 0) >= MAX_PAGES_PER_DAY:
        return f"今天已做 {st['pages']} 個動作，達每日上限 {MAX_PAGES_PER_DAY}"
    return None


def count_page(st: dict, now: dt.datetime | None = None):
    today = (now or dt.datetime.now()).date().isoformat()
    if st.get("pages_date") != today:
        st["pages_date"], st["pages"] = today, 0
    st["pages"] += 1


def block(st: dict, reason: str, now: dt.datetime | None = None):
    now = now or dt.datetime.now()
    st["blocked_until"] = (now + dt.timedelta(hours=BLOCK_HOURS)).isoformat(timespec="seconds")
    st["blocked_reason"] = reason
    save_state(st)


def is_login_url(url: str) -> bool:
    u = urlparse(url)
    return u.netloc.startswith("store.") and "/login" in u.path


def looks_captcha(html: str) -> bool:
    low = html.lower()
    return any(w in low for w in CAPTCHA_WORDS)


# ── 瀏覽器 ─────────────────────────────────────────────────────────────

class UABrowser:
    """專用設定檔的 Edge；一次只做一個動作，動作之間隨機等待。整段工作期間監聽頁面載入的 JSON。"""

    def __init__(self, headless: bool = True):
        self.headless = headless
        self.st = load_state()
        self._pw = self.ctx = self.page = None
        self._last = 0.0
        self.got: list[dict] = []
        self.bad: list[str] = []
        self.auth_failed = False

    def __enter__(self):
        from playwright.sync_api import sync_playwright
        PROFILE.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        self.ctx = self._pw.chromium.launch_persistent_context(
            str(PROFILE), channel="msedge", headless=self.headless, locale="zh-TW",
            viewport={"width": 1366, "height": 860})
        self.page = self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()
        self.page.on("response", self._on_resp)
        return self

    def __exit__(self, *exc):
        save_state(self.st)
        try:
            self.ctx.close()  # 正常關閉，讓設定檔寫回
        finally:
            self._pw.stop()

    def _on_resp(self, r):
        host = urlparse(r.url).netloc
        if not host.endswith("uanalyze.com.tw"):
            return
        if r.status in BLOCK_STATUS:
            self.bad.append(f"HTTP {r.status} {r.url}")
            return
        if "json" not in (r.headers.get("content-type") or ""):
            return
        item = {"url": r.url, "status": r.status}
        if not SKIP_BODY.search(r.url):
            try:
                item["body"] = r.json()
            except Exception:  # noqa: BLE001
                item["body"] = None
        self.got.append(item)

    def _pace(self):
        why = guard(self.st)
        if why:
            raise Blocked(why)
        gap = random.uniform(*GAP_SECONDS)
        if self._last and time.time() - self._last < gap:
            time.sleep(gap - (time.time() - self._last))

    def _after(self, what: str):
        self._last = time.time()
        if self.bad:
            block(self.st, self.bad[0])
            raise Blocked(f"遇到封鎖訊號，暫停 {BLOCK_HOURS} 小時：{self.bad[0]}")
        if looks_captcha(self.page.content()):
            block(self.st, f"驗證碼（{what}）")
            raise Blocked(f"出現驗證碼，暫停 {BLOCK_HOURS} 小時（不繞過）")
        cur_url = self.page.url or ""
        if is_login_url(cur_url):
            self.auth_failed = True
            self.st["login_ok"] = False
            raise Blocked("登入已過期，請執行 --login 重新登入")
        # 同一輪若已判定過登入失效，或目前僅在 store. 公開頁，不覆寫 login_ok 為 True（防 SPA 跳轉時間差誤判）
        if not self.auth_failed and urlparse(cur_url).netloc.startswith("pro."):
            self.st["login_ok"] = True
            self.st["last_ok"] = dt.datetime.now().isoformat(timespec="seconds")

    def dismiss_overlays(self, wait_ms: int = 800) -> bool:
        """關閉站內公告／每日新聞彈窗（如 .daily-news-overlay），避免遮擋搜尋框點擊。不碰驗證碼或登入頁。"""
        overlay_sel = ".portal-modal-overlay, .daily-news-overlay, [role='dialog']"
        try:
            ov = self.page.locator(overlay_sel).first
            if ov.count() == 0 or not ov.is_visible():
                return False
        except Exception:  # noqa: BLE001
            return False

        # 依序嘗試彈窗內常見關閉鈕，最後才按 Escape 或點遮罩角落
        close_sels = (
            ".portal-modal-overlay button[aria-label*='close' i]",
            ".portal-modal-overlay button[aria-label*='關閉']",
            ".portal-modal-overlay [class*='close' i]",
            ".daily-news-overlay button",
            "[role='dialog'] button[aria-label*='close' i]",
            "[role='dialog'] button[aria-label*='關閉']",
            "[role='dialog'] [class*='close' i]",
        )
        for sel in close_sels:
            try:
                btn = self.page.locator(sel).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=2000)
                    self.page.wait_for_timeout(wait_ms)
                    if not self.page.locator(overlay_sel).first.is_visible():
                        return True
            except Exception:  # noqa: BLE001
                continue
        try:
            self.page.keyboard.press("Escape")
            self.page.wait_for_timeout(wait_ms)
            if not self.page.locator(overlay_sel).first.is_visible():
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            # 點擊遮罩左上角（多數 React portal modal 點 backdrop 會關閉）
            self.page.mouse.click(8, 8)
            self.page.wait_for_timeout(wait_ms)
            return not self.page.locator(overlay_sel).first.is_visible()
        except Exception:  # noqa: BLE001
            return False

    def open(self, url: str, purpose: str, wait_ms: int = 4000) -> list[dict]:
        """開一頁，回傳這頁載入的 JSON 回應 [{url, status, body}]。"""
        self._pace()
        n0 = len(self.got)
        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                self.page.wait_for_load_state("networkidle", timeout=20000)
            except Exception:  # noqa: BLE001  有些頁面一直有長連線
                pass
            self.page.wait_for_timeout(wait_ms)
        finally:
            count_page(self.st)
            log_access(url, purpose)
        self._after(url)
        self.dismiss_overlays()
        return self.got[n0:]

    def touch_store_sso(self, purpose: str, wait_ms: int = 2500) -> bool:
        """輕量開啟 store.uanalyze.com.tw 首頁維持單一登入 session cookie。
        - 不在公開商城頁對靜態 <script> 執行 pro. 專用 looks_captcha（避免商城載入 recaptcha SDK 誤觸 24h 封鎖）；
        - 若遇 HTTP 403/429 仍依風控規則暫停；若被導向 /login 或逾時僅回傳 False，不覆蓋已完成之 pro. 同步結果。
        """
        self._pace()
        try:
            self.page.goto(STORE_HOME, wait_until="domcontentloaded", timeout=30000)
            self.page.wait_for_timeout(wait_ms)
        finally:
            count_page(self.st)
            log_access(STORE_HOME, purpose)
        self._last = time.time()
        if self.bad:
            block(self.st, self.bad[0])
            raise Blocked(f"遇到封鎖訊號，暫停 {BLOCK_HOURS} 小時：{self.bad[0]}")
        return not is_login_url(self.page.url or "")

    def pick_stock(
        self,
        code: str,
        want: tuple[str, ...],
        timeout_s: int = 25,
        *,
        purpose: str | None = None,
        capture_extras: bool = True,
    ) -> dict[str, dict]:
        """在頁面上方的股票搜尋框輸入代號並選取，等頁面自己要回 want 裡的資料。回傳 {名稱: body}。

        - purpose：寫入 ua_access_log.csv 之動態用途說明（修補舊版寫死用途字串問題）。
        - capture_extras=True：零額外頁面動作，同次掃描本頁自動載入之 guides／stock-questions／StockComparisonStockPool，
          回傳於 found["_extras"]（不等待、不增請求）。
        """
        self._pace()
        n0 = len(self.got)
        self.dismiss_overlays()
        box = self.page.locator("#stock-container-input")
        try:
            box.click(timeout=10000)
        except Exception:
            if is_login_url(self.page.url or ""):
                self.auth_failed = True
                self.st["login_ok"] = False
                raise Blocked("登入已過期，請執行 --login 重新登入") from None
            self.dismiss_overlays()
            try:
                box.click(timeout=15000)
            except Exception:
                if is_login_url(self.page.url or ""):
                    self.auth_failed = True
                    self.st["login_ok"] = False
                    raise Blocked("登入已過期，請執行 --login 重新登入") from None
                raise
        box.fill("")
        box.type(code, delay=120)
        opt = self.page.locator("[role=option]", has_text=code).first
        try:
            opt.wait_for(timeout=8000)
            opt.click()
        except Exception:  # noqa: BLE001  沒有下拉選單就按 Enter
            box.press("Enter")
        found: dict[str, Any] = {}

        def scan(items):
            for g in items:
                for w in want:
                    if f"/{w}/{code}" in g["url"] and g.get("body") is not None:
                        found[w] = g["body"]

        end = time.time() + timeout_s
        while time.time() < end and len(found) < len(want):
            scan(self.got[n0:])
            self.page.wait_for_timeout(500)
        if len(found) < len(want):
            # 頁面會記住上次看的股票：開頁時已經載入這檔，再選同一檔不會重新要資料，改用這次工作期間的最新一份
            scan(self.got[:n0] + self.got[n0:])

        if capture_extras:
            extras_raw: dict[str, Any] = {}

            def _scan_extras(items):
                for g in items:
                    u = g.get("url") or ""
                    b = g.get("body")
                    if b is None:
                        continue
                    if f"/api/guides/{code}" in u:
                        extras_raw["guides"] = b
                    elif "/api/stock-questions" in u and f"stock_code={code}" in u:
                        extras_raw["questions"] = b
                    elif f"/StockComparisonStockPool/{code}" in u:
                        extras_raw["pool"] = b

            _scan_extras(self.got[n0:])
            if len(extras_raw) < 3:
                # 頁面預設已載入同一檔時不重發請求，改依精確代號 URL 由稍早回應補齊（不跨股票污染）
                earlier: dict[str, Any] = {}
                for g in self.got[:n0]:
                    u = g.get("url") or ""
                    b = g.get("body")
                    if b is None:
                        continue
                    if "guides" not in extras_raw and f"/api/guides/{code}" in u:
                        earlier["guides"] = b
                    elif "questions" not in extras_raw and "/api/stock-questions" in u and f"stock_code={code}" in u:
                        earlier["questions"] = b
                    elif "pool" not in extras_raw and f"/StockComparisonStockPool/{code}" in u:
                        earlier["pool"] = b
                extras_raw.update(earlier)
            if extras_raw:
                found["_extras"] = extras_raw

        count_page(self.st)
        log_access(self.page.url, purpose or f"切換股票 {code}（頁面載入：{', '.join(want)}）")
        self._after(f"切換股票 {code}")
        return found


# ── 法人共識與 Phase 1a 全市場整表（格式照 2026-11-21／11-27 實測） ────────

ANNUAL = "EPSRevenueConsensusEstimate"
QUARTER = "QEPSRevenueConsensusEstimateRoute"
CONSENSUS_PAGE = HOME + "/32845"
QUICK_SCREEN_PAGE = HOME + "/42769"
ORDER_VISIBILITY_PAGE = HOME + "/41648"


def _series(body: dict) -> dict[str, dict]:
    data = ((body.get("data") or {}).get("data") or {})
    return {v.get("EnglishAccount"): (v.get("Data") or {}) for v in data.values() if isinstance(v, dict)}


def _keep(d: dict, actual_n: int, key) -> dict:
    """保留最後 actual_n 個實際值與全部預估值；鍵名 2026(f) → 2026f。"""
    act = [k for k in d if "(f)" not in k]
    fc = [k for k in d if "(f)" in k]
    return {key(k): d[k] for k in act[-actual_n:] + fc if d[k] is not None}


def _yk(k: str) -> str:
    return k.replace("(f)", "f")


def _qk(k: str) -> str:
    return k.replace("(f)", "f")[2:]  # 2026Q4(f) → 26Q4f


def parse_consensus(annual: dict | None, quarterly: dict | None, src: str) -> dict:
    a = (annual or {}).get("data") or {}
    out = {"code": a.get("stock_code"), "name": a.get("stock_name"), "src": src}
    est = None
    for v in (a.get("display") or {}).values():
        if isinstance(v, dict) and v.get("ChineseAccount") == "最近法人預估日期":
            est = v.get("Data")
    out["est_date"] = est.replace("/", "-") if est else None
    s = _series(annual or {})
    out["eps"] = _keep(s.get("EPS_5YearsEstimated", {}), 5, _yk)
    out["core_eps"] = _keep(s.get("CoreEPS_5YearsEstimated", {}), 5, _yk)
    out["revenue_m"] = _keep(s.get("Revenue_5YearsEstimated", {}), 5, _yk)
    q = _series(quarterly or {})
    out["q_eps"] = _keep(q.get("EPS_5QuartersEstimated", {}), 4, _qk)
    out["q_revenue_m"] = _keep(q.get("Revenue_5QuartersEstimated", {}), 1, _qk)
    if not out["est_date"] and not any(k.endswith("f") for k in out["eps"]):
        out["note"] = "沒有法人預估"
    out["source_tier"] = TIER_UA_DATA
    return out


def _persist_captured_extras(code: str, extras_raw: dict[str, Any] | None, asof: str, extras_dir: Path = EXTRAS_DIR) -> bool:
    if not extras_raw:
        return False
    g = parse_guides(extras_raw.get("guides"), code) if extras_raw.get("guides") else None
    q = parse_stock_questions(extras_raw.get("questions"), code) if extras_raw.get("questions") else None
    p = parse_stock_pool(extras_raw.get("pool"), code) if extras_raw.get("pool") else None
    saved = save_stock_extras(code, guides=g, questions=q, pool=p, asof=asof, extras_dir=extras_dir)
    return saved is not None


def sync_market_tables(
    browser: UABrowser | None = None,
    *,
    log=print,
    tables_dir: Path = MARKET_TABLES_DIR,
    touch_store: bool | None = None,
) -> dict[str, Any]:
    """Phase 1a 全市場 2 張整表同步：
    1. 開快速選股表（/42769）→ 收 EPSGrowthRankings ＋ 同頁 120/240 日新高名單（若已過期，首頁即跳 /login 結束，僅 1 動作）；
    2. 開訂單能見度（/41648）→ 收 OrderVisibilitySingleRankings；
    3. 單獨執行時（touch_store=True），確認登入有效後順手開一次 store. 首頁維持 SSO session（走法 3）。
    """
    today = dt.date.today().isoformat()
    eps_body = ov_body = hi120_body = hi240_body = None
    err = None
    do_touch = (browser is None) if touch_store is None else bool(touch_store)

    def _run_with(b: UABrowser):
        nonlocal eps_body, ov_body, hi120_body, hi240_body
        got_qs = b.open(QUICK_SCREEN_PAGE, "Phase1a整表同步：開快速選股表(42769)", wait_ms=5000)
        for g in got_qs:
            u, body = g.get("url") or "", g.get("body")
            if body is None:
                continue
            if "/EPSGrowthRankings" in u:
                eps_body = body
            elif "/DynamicTable2_120HighRankings" in u:
                hi120_body = body
            elif "/DynamicTable2_240HighRankings" in u:
                hi240_body = body
        got_ov = b.open(ORDER_VISIBILITY_PAGE, "Phase1a整表同步：開訂單能見度(41648)", wait_ms=5000)
        for g in got_ov:
            u, body = g.get("url") or "", g.get("body")
            if body is not None and "/OrderVisibilitySingleRankings" in u:
                ov_body = body

    store_warn = None
    active_b: UABrowser | None = None
    try:
        if browser is not None:
            active_b = browser
            _run_with(browser)
        else:
            with UABrowser() as b:
                active_b = b
                _run_with(b)
                # 單獨 --tables-only 時，保活異常（含逾時或 403/429 Blocked）僅記 store_warn，絕不丟棄已取得的 2 張整表；
                # 若觸發 403/429，touch_store_sso 內部已寫入 b.st["blocked_until"] 並由 __exit__ 持久化。
                if do_touch and not b.auth_failed and (eps_body is not None or ov_body is not None):
                    try:
                        b.touch_store_sso("Phase1a整表同步：開啟 store 網域維持單一登入狀態")
                    except Blocked as be:
                        store_warn = str(be)
                    except Exception as se:  # noqa: BLE001
                        store_warn = f"{type(se).__name__}: {str(se).splitlines()[0][:120]}"
    except Blocked as e:
        err = str(e)
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {str(e).splitlines()[0][:180]}"

    eps_parsed = ov_parsed = None
    hi120 = hi240 = None
    if not err:
        try:
            if eps_body is not None:
                eps_parsed = parse_eps_growth_rankings(eps_body, strict=True)
            if ov_body is not None:
                ov_parsed = parse_order_visibility_rankings(ov_body, strict=True)
            if hi120_body is not None:
                hi120 = parse_high_rankings(hi120_body, label="DynamicTable2_120HighRankings", strict=False)
            if hi240_body is not None:
                hi240 = parse_high_rankings(hi240_body, label="DynamicTable2_240HighRankings", strict=False)
        except Exception as e:  # noqa: BLE001  含 UASchemaError：改版時主動回報，不靜默寫壞檔
            err = f"{type(e).__name__}: {str(e)[:220]}"

    summary: dict[str, Any] = {
        "at": dt.datetime.now().isoformat(timespec="seconds"),
        "asof": today,
        "eps_growth_count": (eps_parsed or {}).get("count", 0),
        "order_visibility_count": (ov_parsed or {}).get("count", 0),
        "total_codes": 0,
        "error": err,
    }
    if not err and (eps_parsed or ov_parsed):
        saved = merge_and_save_market_tables(
            today, eps_parsed, ov_parsed, high120=hi120, high240=hi240, tables_dir=tables_dir
        )
        summary["total_codes"] = saved["total_codes"]
    elif not err:
        summary["error"] = "未擷取到 EPSGrowthRankings 或 OrderVisibilitySingleRankings 回應"

    # 當由外層 sync() 傳入長生命週期 browser 時，於 2 張整表完成解析與落盤「之後」才執行 store. 保活；
    # 保活若逾時或一般錯誤只記 store_touch_warning，絕不丟棄已落盤的整表
    if browser is not None and do_touch and not summary["error"] and not browser.auth_failed:
        try:
            browser.touch_store_sso("Phase1a整表同步：開啟 store 網域維持單一登入狀態")
        except Blocked as be:
            store_warn = str(be)
        except Exception as se:  # noqa: BLE001
            store_warn = f"{type(se).__name__}: {str(se).splitlines()[0][:120]}"
    if store_warn:
        summary["store_touch_warning"] = store_warn

    if browser is not None:
        browser.st["last_tables_sync"] = summary
        save_state(browser.st)
    else:
        st = load_state()
        st["last_tables_sync"] = summary
        save_state(st)
    log(
        f"Phase1a 整表同步：成長率 {summary['eps_growth_count']} 檔、訂單能見度 {summary['order_visibility_count']} 檔、"
        f"合併 {summary['total_codes']} 檔{('；錯誤：' + summary['error']) if summary['error'] else ''}"
    )
    return summary


def merge_snapshot(path: Path, asof: str, stocks: dict[str, dict]) -> dict:
    """寫進 private/ua_data/當天.json；同一天已有的人工欄位（導航員分類、備註）保留。"""
    j = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"asof": asof, "stocks": {}}
    j["read_by"] = "ua_sync（瀏覽器內收頁面自己載入的資料）"
    for code, v in stocks.items():
        old = j["stocks"].get(code, {})
        # 同一天人工讀的導航員分類（沒有 nav_src 標記）優先；自動讀的以最新一次為準
        if "nav_class" in old and not old.get("nav_src"):
            v = {k: x for k, x in v.items() if k not in NAV_AUTO_KEYS}
        keep = {k: old[k] for k in ("nav_class", "cycle_stage") if k in old and k not in v}
        if old.get("note") and not v.get("note"):
            keep["note"] = old["note"]
        j["stocks"][code] = {**v, **keep}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(j, ensure_ascii=False, indent=1), encoding="utf-8")
    # 僅在真正寫入正式 _REAL_UA_DIR（非測試 mock 暫存路徑）且正式 market.db 已存在時，自動追加單股共識快照至 ua_consensus_history
    try:
        if Path(path).resolve().parent == _REAL_UA_DIR and stocks:
            from .store import DEFAULT_DB, Store
            if DEFAULT_DB.exists():
                from .history_backfill import append_single_snapshot_to_consensus_history
                fresh_only = {"asof": j.get("asof"), "stocks": {c: j["stocks"][c] for c in stocks if c in j["stocks"]}}
                st_hist = Store(DEFAULT_DB)
                try:
                    append_single_snapshot_to_consensus_history(st_hist, fresh_only)
                finally:
                    st_hist.db.close()
    except Exception as e:  # noqa: BLE001
        # 共識軌跡只是附帶累積，失敗不影響主流程，但要留下紀錄（排程日誌看得到）
        print(f"[ua_hist] 單股共識軌跡寫入 ua_consensus_history 失敗：{type(e).__name__}: {e}", file=sys.stderr)
    return j


def holding_codes() -> list[str]:
    """主持股清單＋其他比重組合＋觀察清單。"""
    from .portfolio import universe
    from .store import Store
    return sorted(h.code for h in universe(Store().names()) if h.market in ("sii", "otc"))


def sync(
    codes: list[str] | None = None,
    log=print,
    *,
    include_tables: bool = False,
    extras_dir: Path = EXTRAS_DIR,
    tables_dir: Path = MARKET_TABLES_DIR,
) -> dict:
    """每日同步：開法人預估頁一次，搜尋框依序切換持股收年度與季度共識，並零額外動作順收免費隨頁 3 件套。
    include_tables=True 時為 Phase 1a 完整同步（同次瀏覽器工作加跑 2 張全市場整表，僅多 +2 動作）。
    """
    codes = codes or holding_codes()
    today = dt.date.today().isoformat()
    src = f"優分析 法人共識（{today} ua_sync 在瀏覽器內收頁面載入的 {ANNUAL}、{QUARTER}）"
    res: dict[str, dict] = {}
    missing: list[str] = []
    extras_saved = 0
    nav_read = 0
    tables_res: dict[str, Any] | None = None
    err = None
    try:
        with UABrowser() as b:
            if include_tables:
                tables_res = sync_market_tables(browser=b, log=log, tables_dir=tables_dir, touch_store=True)
                t_err = str((tables_res or {}).get("error") or "")
                # 走法 1：整表步驟若已判定登入過期、封鎖或暫停，立即中止整輪，不再開法人預估頁（過期輪僅 1 個頁面動作）
                if b.auth_failed or t_err.startswith(("登入已過期", "暫停中", "遇到封鎖", "出現驗證碼")):
                    raise Blocked(t_err or "登入已過期，請執行 --login 重新登入")
            b.open(CONSENSUS_PAGE, "每日同步：開法人預估頁")
            for c in codes:
                found = b.pick_stock(
                    c,
                    (ANNUAL, QUARTER),
                    purpose=f"每日同步：切換股票 {c}（共識＋隨頁免費3件套）",
                    capture_extras=True,
                )
                if ANNUAL in found:
                    res[c] = parse_consensus(found.get(ANNUAL), found.get(QUARTER), src)
                else:
                    missing.append(c)
                # 導航員分類與循環位置：解析同頁已載入的 guides，零額外請求（2026-11-28 起自動讀）
                nav = parse_nav_classification((found.get("_extras") or {}).get("guides"))
                if nav and c in res:
                    res[c].update(nav)
                    nav_read += 1
                if _persist_captured_extras(c, found.get("_extras"), today, extras_dir=extras_dir):
                    extras_saved += 1
                log(f"  {c}：{'完成' if c in res else '沒拿到'}{('（導航員：' + nav['nav_class'] + '）') if nav and nav.get('nav_class') else ''}")
            if not include_tables and not b.auth_failed:
                # 走法 3：未跑整表時，於個股切換全數完成後輕量觸碰 store. 網域維持單一登入狀態；保活異常不覆蓋已完成之共識結果
                try:
                    b.touch_store_sso("每日同步：開啟 store 網域維持單一登入狀態")
                except Exception as se:  # noqa: BLE001
                    log(f"  [store 保活提示] {type(se).__name__}: {str(se).splitlines()[0][:120]}")
    except Blocked as e:
        err = str(e)
    except Exception as e:  # noqa: BLE001  UI 改版／彈窗逾時等例外同樣記進 ua_state.json，避免靜默殘留舊狀態
        err = f"{type(e).__name__}: {str(e).splitlines()[0][:180]}"
    if res:
        merge_snapshot(UA_DIR / f"{today}.json", today, res)
    st = load_state()
    st["last_sync"] = {
        "at": dt.datetime.now().isoformat(timespec="seconds"),
        "ok": len(res),
        "missing": missing,
        "extras_saved": extras_saved,
        "nav_read": nav_read,
        "tables": tables_res,
        "error": err,
    }
    save_state(st)
    log(
        f"優分析同步：{len(res)} 檔完成（順收隨頁3件套 {extras_saved} 檔、導航員分類 {nav_read} 檔），{len(missing)} 檔沒拿到"
        f"{('：' + '、'.join(missing)) if missing else ''}{('；' + err) if err else ''}"
    )
    return st["last_sync"]


# ── 指令 ───────────────────────────────────────────────────────────────

def login(timeout_min: int = 30) -> bool:
    """跳出 Edge 視窗讓使用者手動登入；偵測到回到會員頁就關閉。"""
    from playwright.sync_api import sync_playwright
    PROFILE.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(str(PROFILE), channel="msedge", headless=False, locale="zh-TW",
                                                    no_viewport=True)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(HOME, wait_until="domcontentloaded")
        log_access(HOME, "登入（使用者手動輸入帳密）")
        print("已開啟 Edge 視窗，請在視窗裡登入優分析；登入完成會自動關閉。")
        end = time.time() + timeout_min * 60
        ok = False
        # 會員頁沒登入時會先載入、再由 JS 轉去 store 的登入頁，所以要等頁面安靜下來、網址穩定停在 pro 才算登入
        while time.time() < end:
            try:
                u = page.url
                if urlparse(u).netloc.startswith("pro.") and not is_login_url(u):
                    try:
                        page.wait_for_load_state("networkidle", timeout=15000)
                    except Exception:  # noqa: BLE001
                        pass
                    page.wait_for_timeout(8000)
                    u2 = page.url
                    if urlparse(u2).netloc.startswith("pro.") and not is_login_url(u2):
                        ok = True
                        break
                page.wait_for_timeout(2000)
            except Exception:  # noqa: BLE001  視窗被關掉
                break
        st = load_state()
        st["login_ok"] = ok
        if ok:
            st["login_at"] = dt.datetime.now().isoformat(timespec="seconds")
        save_state(st)
        try:
            ctx.close()
        except Exception:  # noqa: BLE001
            pass
    print("登入完成，登入狀態存在專用設定檔。" if ok else "沒有完成登入（逾時或視窗被關閉）。")
    return ok


def check() -> bool:
    try:
        with UABrowser() as b:
            b.open(HOME, "確認登入狀態")
        print("登入有效")
        return True
    except Blocked as e:
        print(e)
        return False


def explore(url: str, purpose: str = "探勘：記下頁面載入的 JSON") -> Path:
    out = RAW / ("explore-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
    out.mkdir(parents=True, exist_ok=True)
    with UABrowser() as b:
        got = b.open(url, purpose)
        (out / "page.html").write_text(b.page.content(), encoding="utf-8")
    index = []
    for i, g in enumerate(got):
        body = g.get("body")
        shape = None
        if isinstance(body, dict):
            shape = list(body.keys())[:20]
        elif isinstance(body, list):
            shape = [f"list[{len(body)}]"] + (list(body[0].keys())[:20] if body and isinstance(body[0], dict) else [])
        index.append({"i": i, "url": g["url"], "status": g["status"], "saved": "body" in g, "shape": shape})
        if "body" in g:
            (out / f"{i:02d}.json").write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
    (out / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{len(got)} 個 JSON 回應，存在 {out}")
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--login", action="store_true")
    g.add_argument("--check", action="store_true")
    g.add_argument("--explore", metavar="URL")
    g.add_argument("--sync", nargs="*", metavar="CODE", help="每日同步持股共識（零額外動作順收免費3件套）；不給代號就跑全部持股")
    g.add_argument("--phase1a", nargs="*", metavar="CODE", help="Phase 1a 完整低頻同步：2 張全市場整表＋持股共識與免費3件套")
    g.add_argument("--tables-only", action="store_true", help="僅同步 Phase 1a 之 2 張全市場整表（2 個頁面動作）")
    ap.add_argument("--purpose", default="探勘：記下頁面載入的 JSON")
    a = ap.parse_args(argv)
    if a.login:
        return 0 if login() else 1
    if a.check:
        return 0 if check() else 1
    if a.tables_only:
        r = sync_market_tables()
        return 0 if not r.get("error") else 1
    if a.phase1a is not None:
        r = sync(a.phase1a or None, include_tables=True)
        t_err = (r.get("tables") or {}).get("error")
        return 0 if (not r["error"] and not t_err) else 1
    if a.sync is not None:
        r = sync(a.sync or None)
        return 0 if not r["error"] else 1
    explore(a.explore, a.purpose)
    return 0


if __name__ == "__main__":
    sys.exit(main())
