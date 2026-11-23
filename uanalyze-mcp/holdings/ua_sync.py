"""優分析每日同步：用 Ryan 自己登入的專用瀏覽器設定檔，收頁面本身載入的資料（不讀畫面、不另外打 API）。

為什麼不用並發（asyncio.Semaphore）
- 持股只有 28 檔，瓶頸不是速度，而是「Ryan 每天要登入、agent 每天要逐頁讀、圖表數字要滑鼠一點一點移」
  以及「請求越多、越密集，越容易觸發風控」（2026-11-20 曾被封 IP）。
- 所以反過來做：
  1. 少抓：先看當日法人預估上下修清單，只重讀有變化的持股；其他的輪流每週複查一次。
  2. 像人：真的瀏覽器（Edge）、Ryan 自己的登入、只開頁面，資料取自頁面自己發出的請求的回應，
     跟 Ryan 親手點開送出的請求完全一樣；不改 User-Agent、不隱藏自動化標記，被擋就停，不繞過。
  3. 無人值守：盤後排程跑，沒人在等，所以慢慢來（頁面之間隨機等 15～45 秒）。
- agent 不碰帳密與 token：登入狀態只存在專用設定檔 private/ua_browser/（gitignore），程式不讀出 cookie。

用法（在 uanalyze-mcp 資料夾）
  python -X utf8 -m holdings.ua_sync --login          跳出 Edge 視窗，Ryan 自己登入一次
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
from urllib.parse import urlparse

from .portfolio import PRIVATE

UA_DIR = PRIVATE / "ua_data"

PROFILE = PRIVATE / "ua_browser"
STATE_F = PRIVATE / "data" / "ua_state.json"
LOG_F = PRIVATE / "ua_access_log.csv"
RAW = PRIVATE / "ua_raw"
HOME = "https://pro.uanalyze.com.tw/lab/dashboard/lynch-tengrower"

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
        if is_login_url(self.page.url):
            self.st["login_ok"] = False
            raise Blocked("登入已過期，請 Ryan 執行 --login 重新登入")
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

    def pick_stock(self, code: str, want: tuple[str, ...], timeout_s: int = 25) -> dict[str, dict]:
        """在頁面上方的股票搜尋框輸入代號並選取，等頁面自己要回 want 裡的資料。回傳 {名稱: body}。"""
        self._pace()
        n0 = len(self.got)
        self.dismiss_overlays()
        box = self.page.locator("#stock-container-input")
        try:
            box.click(timeout=10000)
        except Exception:
            self.dismiss_overlays()
            box.click(timeout=15000)
        box.fill("")
        box.type(code, delay=120)
        opt = self.page.locator("[role=option]", has_text=code).first
        try:
            opt.wait_for(timeout=8000)
            opt.click()
        except Exception:  # noqa: BLE001  沒有下拉選單就按 Enter
            box.press("Enter")
        found: dict[str, dict] = {}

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
        count_page(self.st)
        log_access(self.page.url, f"切換股票 {code}（頁面自己載入法人共識）")
        self._after(f"切換股票 {code}")
        return found


# ── 法人共識解析（格式照 2026-11-21 實測） ─────────────────────────────

ANNUAL = "EPSRevenueConsensusEstimate"
QUARTER = "QEPSRevenueConsensusEstimateRoute"
CONSENSUS_PAGE = HOME + "/32845"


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
    return out


def merge_snapshot(path: Path, asof: str, stocks: dict[str, dict]) -> dict:
    """寫進 private/ua_data/當天.json；同一天已有的人工欄位（導航員分類、備註）保留。"""
    j = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"asof": asof, "stocks": {}}
    j["read_by"] = "ua_sync（瀏覽器內收頁面自己載入的資料）"
    for code, v in stocks.items():
        old = j["stocks"].get(code, {})
        keep = {k: old[k] for k in ("nav_class", "cycle_stage") if k in old}
        if old.get("note") and not v.get("note"):
            keep["note"] = old["note"]
        j["stocks"][code] = {**v, **keep}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(j, ensure_ascii=False, indent=1), encoding="utf-8")
    return j


def holding_codes() -> list[str]:
    """Ryan 的持股＋其他人的持股（VIP、王董）＋觀察清單。"""
    from .portfolio import universe
    from .store import Store
    return sorted(h.code for h in universe(Store().names()) if h.market in ("sii", "otc"))


def sync(codes: list[str] | None = None, log=print) -> dict:
    """每日：開法人預估頁一次，搜尋框依序切換持股，收頁面載入的年度與季度共識。"""
    codes = codes or holding_codes()
    today = dt.date.today().isoformat()
    src = f"優分析 法人共識（{today} ua_sync 在瀏覽器內收頁面載入的 {ANNUAL}、{QUARTER}）"
    res: dict[str, dict] = {}
    missing: list[str] = []
    err = None
    try:
        with UABrowser() as b:
            b.open(CONSENSUS_PAGE, "每日同步：開法人預估頁")
            for c in codes:
                found = b.pick_stock(c, (ANNUAL, QUARTER))
                if ANNUAL in found:
                    res[c] = parse_consensus(found.get(ANNUAL), found.get(QUARTER), src)
                else:
                    missing.append(c)
                log(f"  {c}：{'完成' if c in res else '沒拿到'}")
    except Blocked as e:
        err = str(e)
    except Exception as e:  # noqa: BLE001  UI 改版／彈窗逾時等例外同樣記進 ua_state.json，避免靜默殘留舊狀態
        err = f"{type(e).__name__}: {str(e).splitlines()[0][:180]}"
    if res:
        merge_snapshot(UA_DIR / f"{today}.json", today, res)
    st = load_state()
    st["last_sync"] = {"at": dt.datetime.now().isoformat(timespec="seconds"), "ok": len(res), "missing": missing,
                       "error": err}
    save_state(st)
    log(f"優分析同步：{len(res)} 檔完成，{len(missing)} 檔沒拿到{('：' + '、'.join(missing)) if missing else ''}"
        f"{('；' + err) if err else ''}")
    return st["last_sync"]


# ── 指令 ───────────────────────────────────────────────────────────────

def login(timeout_min: int = 30) -> bool:
    """跳出 Edge 視窗讓 Ryan 自己登入；偵測到回到會員頁就關閉。"""
    from playwright.sync_api import sync_playwright
    PROFILE.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(str(PROFILE), channel="msedge", headless=False, locale="zh-TW",
                                                    no_viewport=True)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(HOME, wait_until="domcontentloaded")
        log_access(HOME, "登入（Ryan 自己輸入帳密）")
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
    g.add_argument("--sync", nargs="*", metavar="CODE", help="每日同步；不給代號就跑全部持股")
    ap.add_argument("--purpose", default="探勘：記下頁面載入的 JSON")
    a = ap.parse_args(argv)
    if a.login:
        return 0 if login() else 1
    if a.check:
        return 0 if check() else 1
    if a.sync is not None:
        r = sync(a.sync or None)
        return 0 if not r["error"] else 1
    explore(a.explore, a.purpose)
    return 0


if __name__ == "__main__":
    sys.exit(main())
