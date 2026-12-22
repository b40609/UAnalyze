"""優分析每日同步：用專用瀏覽器設定檔收頁面本身載入的資料（不讀畫面、不另外打 API）。

為什麼不用並發（asyncio.Semaphore）
- 持股規模不大，瓶頸不是速度，而是人工介入成本以及「請求越多、越密集，越容易觸發風控」。
- 所以反過來做：
  1. 少抓：只針對需要追蹤的清單依序讀取。
  2. 像人：真的瀏覽器（Edge）、只開頁面，資料取自頁面自己發出的請求回應，
     與手動操作一致；不改 User-Agent、不隱藏自動化標記，被擋就停，不繞過。
  3. 無人值守：盤後排程跑，沒人在等，所以慢慢來（頁面之間隨機等 15～45 秒）。
- 帳密邊界（KAI 2026-12-12 拍板）：同意程式代填登入（確認無兩步驟驗證）；帳密僅存 Windows Credential Manager（DPAPI，service=uanalyze），程式與任何 log／報告不得印出密碼、不讀出 cookie；遇 captcha、密碼錯誤或非預期頁面立即停止不重試，每日最多自動代填 1 次。

用法（在 uanalyze-mcp 資料夾）
  python -X utf8 -m holdings.ua_sync --login            跳出 Edge 視窗，手動登入一次
  python -X utf8 -m holdings.ua_sync --set-credential   互動輸入帳密存入 Windows Credential Manager（不回顯）
  python -X utf8 -m holdings.ua_sync --relogin-auto     偵測過期時自動代填登入（每日最多 1 次，可搭配 --phase1a / --sync / --tables-only）
  python -X utf8 -m holdings.ua_sync --check            無頭確認登入還有效
  python -X utf8 -m holdings.ua_sync --explore URL      開一頁，記下頁面載入的 JSON（找資料來源用）
  python -X utf8 -m holdings.ua_sync --sync [代號…]      每日同步法人共識（不給代號＝全部持股）
"""
from __future__ import annotations

import tempfile

import argparse
import csv
import datetime as dt
import getpass
import json
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .portfolio import PRIVATE
from .source_tier import TIER_UA_DATA
from .win_security import is_windows, win_cred_read_pair, win_cred_write_pair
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

# 自動代填登入設定（KAI 2026-12-12 拍板）
UA_CRED_SERVICE = "uanalyze"
MAX_AUTO_RELOGIN_PER_DAY = 1
RELOGIN_ALERT_TAG = "[ALERT][UA_RELOGIN_AUTO]"
LOGIN_CAPTCHA_WORDS = CAPTCHA_WORDS + ("hcaptcha", "turnstile", "我不是機器人")
LOGIN_CAPTCHA_SELECTORS = (
    "iframe[src*='recaptcha' i]",
    "iframe[src*='hcaptcha' i]",
    "iframe[src*='turnstile' i]",
    ".g-recaptcha",
    ".h-captcha",
    ".cf-turnstile",
    "input[name*='captcha' i]",
    "input[id*='captcha' i]",
)
LOGIN_PASSWORD_ERROR_WORDS = (
    "密碼錯誤",
    "帳號或密碼錯誤",
    "帳號或密碼不正確",
    "帳密錯誤",
    "密碼不正確",
    "查無此帳號",
    "帳號不存在",
    "登入失敗",
    "invalid credentials",
    "invalid email or password",
    "wrong password",
    "incorrect password",
    "authentication failed",
)
LOGIN_TWO_FACTOR_ZH_WORDS = (
    "兩步驟",
    "二步驟",
    "簡訊驗證",
)
_LOGIN_TWO_FACTOR_EN_RE = re.compile(r"\b(?:two-factor|2fa|one-time-code|authenticator|otp)\b", re.IGNORECASE)
LOGIN_USER_SELECTORS = (
    "input[type='email']",
    "input[autocomplete='username']",
    "input[name*='email' i]",
    "input[name*='account' i]",
    "input[name*='user' i]",
    "input[id*='email' i]",
    "input[id*='account' i]",
    "input[id*='user' i]",
    "input[placeholder*='信箱']",
    "input[placeholder*='Email' i]",
    "input[placeholder*='帳號']",
    "input[placeholder*='手機']",
    "form input[type='text']",
)
LOGIN_PASS_SELECTORS = (
    "input[type='password']",
    "input[autocomplete='current-password']",
)
LOGIN_SUBMIT_SELECTORS = (
    "button[type='submit']",
    "input[type='submit']",
    "button:has-text('登入')",
    "button:has-text('Login')",
    "button:has-text('Sign in')",
)


class Blocked(Exception):
    pass


# ── 狀態與紀錄 ─────────────────────────────────────────────────────────

def load_state() -> dict:
    try:
        return json.loads(STATE_F.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False
        ) as tf:
            tmp_path = Path(tf.name)
            json.dump(data, tf, ensure_ascii=False, indent=1)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def save_state(st: dict):
    _atomic_write_json(STATE_F, st)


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
    return u.netloc.startswith("store.") and "/login" in u.path.lower()


def looks_captcha(html: str) -> bool:
    low = html.lower()
    return any(w in low for w in CAPTCHA_WORDS)


_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_CAPTCHA_MARKUP_RE = re.compile(r"cf-challenge|g-recaptcha|h-captcha|cf-turnstile|data-sitekey", re.IGNORECASE)


def _strip_scripts_styles(html: str) -> str:
    return _HTML_COMMENT_RE.sub(" ", _SCRIPT_STYLE_RE.sub(" ", html or ""))


def _visible_text(html: str) -> str:
    return _HTML_TAG_RE.sub(" ", _strip_scripts_styles(html))


def looks_login_captcha(html: str) -> bool:
    cleaned = _strip_scripts_styles(html or "")
    if _CAPTCHA_MARKUP_RE.search(cleaned):
        return True
    low = _HTML_TAG_RE.sub(" ", cleaned).lower()
    return any(w in low for w in LOGIN_CAPTCHA_WORDS)


def looks_password_error(html: str) -> bool:
    low = _visible_text(html or "").lower()
    return any(w in low for w in LOGIN_PASSWORD_ERROR_WORDS)


def looks_two_factor(html: str) -> bool:
    text = _visible_text(html or "")
    if any(w in text for w in LOGIN_TWO_FACTOR_ZH_WORDS):
        return True
    return bool(_LOGIN_TWO_FACTOR_EN_RE.search(text))


def _sanitize_secret_text(text: str, secrets: tuple[str, ...] = ()) -> str:
    """確保錯誤與告警文字絕不夾帶密碼或完整帳號。"""
    out = str(text or "")
    for sec in secrets:
        s = str(sec or "")
        if len(s) >= 2 and s in out:
            out = out.replace(s, "[REDACTED]")
    return out


def mask_username(username: str) -> str:
    """遮罩帳號供互動確認顯示（不暴露完整帳號）。"""
    u = str(username or "").strip()
    if "@" in u:
        local, dom = u.split("@", 1)
        head = local[:2] if len(local) >= 2 else local[:1]
        return f"{head}***@{dom}"
    if len(u) <= 2:
        return "*" * len(u)
    return f"{u[:2]}***{u[-1]}"


def load_ua_credentials(service: str = UA_CRED_SERVICE) -> tuple[str, str] | None:
    """從 Windows Credential Manager 讀取優分析 (username, password)；測試隔離（UANALYZE_WINCRED=0）或無憑證時回傳 None。"""
    if os.getenv("UANALYZE_WINCRED", "").strip() == "0":
        return None
    if not is_windows():
        return None
    return win_cred_read_pair(service)


def save_ua_credentials(username: str, password: str, service: str = UA_CRED_SERVICE) -> bool:
    """寫入優分析 (username, password) 至 Windows Credential Manager（DPAPI 加密，絕不印出密碼）。"""
    if not is_windows():
        return False
    return win_cred_write_pair(service, username, password)


def auto_relogin_guard(st: dict, now: dt.datetime | None = None) -> tuple[str, str] | None:
    """檢查是否允許執行自動代填登入；禁止時回傳 (reason, message)，允許回傳 None。"""
    now = now or dt.datetime.now()
    bu = st.get("blocked_until")
    if bu:
        try:
            if now < dt.datetime.fromisoformat(str(bu)):
                return ("blocked", f"風控暫停中，直到 {bu}（原因：{st.get('blocked_reason', '')}），不執行自動代填")
        except ValueError:
            pass
    today = now.date().isoformat()
    if st.get("auto_relogin_date") == today and int(st.get("auto_relogin_count", 0) or 0) >= MAX_AUTO_RELOGIN_PER_DAY:
        return (
            "daily_limit",
            f"今日（{today}）已達自動代填登入上限（{MAX_AUTO_RELOGIN_PER_DAY} 次），立即停止不重試",
        )
    return None


def _record_auto_relogin_attempt(st: dict, now: dt.datetime | None = None) -> None:
    """在開始填寫／送出登入表單前先落盤當日配額，防止崩潰或逾時導致同日重試。"""
    today = (now or dt.datetime.now()).date().isoformat()
    if st.get("auto_relogin_date") != today:
        st["auto_relogin_date"] = today
        st["auto_relogin_count"] = 0
    st["auto_relogin_count"] = int(st.get("auto_relogin_count", 0) or 0) + 1
    save_state(st)


def _emit_relogin_alert(reason: str, message: str, *, log=None) -> str:
    line = f"{RELOGIN_ALERT_TAG} reason={reason}: {message}"
    print(line, file=sys.stderr)
    if log is not None and log is not print:
        log(line)
    return line


def _record_auto_relogin_result(
    st: dict,
    *,
    ok: bool,
    reason: str,
    message: str,
    now: dt.datetime | None = None,
    emit_alert: bool = True,
    log=None,
) -> dict[str, Any]:
    now_dt = now or dt.datetime.now()
    rec = {
        "date": now_dt.date().isoformat(),
        "at": now_dt.isoformat(timespec="seconds"),
        "ok": bool(ok),
        "reason": reason,
        "message": message,
    }
    st["last_auto_relogin"] = rec
    save_state(st)
    if not ok and emit_alert:
        _emit_relogin_alert(reason, message, log=log)
    return rec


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
        self.auto_relogin_tried = False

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
        cur_url = self.page.url or ""
        if is_login_url(cur_url):
            self.auth_failed = True
            self.st["login_ok"] = False
            raise Blocked("登入已過期，請執行 --login 重新登入")
        if looks_captcha(self.page.content()):
            block(self.st, f"驗證碼（{what}）")
            raise Blocked(f"出現驗證碼，暫停 {BLOCK_HOURS} 小時（不繞過）")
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

    def _has_captcha_widget(self) -> bool:
        for sel in LOGIN_CAPTCHA_SELECTORS:
            try:
                loc = self.page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _find_first_visible(self, selectors: tuple[str, ...]):
        for sel in selectors:
            try:
                loc = self.page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    return loc
            except Exception:  # noqa: BLE001
                continue
        return None

    def attempt_auto_relogin(
        self,
        username: str,
        password: str,
        *,
        now: dt.datetime | None = None,
        log=print,
        timeout_s: float = 20.0,
        poll_ms: int = 1000,
        settle_ms: int = 3000,
    ) -> tuple[bool, str, str]:
        """在目前登入頁自動代填帳密登入（KAI 2026-12-12 拍板）。

        - 每日最多嘗試 1 次（開始填表前先落盤當日計數，防崩潰重試）。
        - 遇 captcha、密碼錯誤、非預期頁面（含疑似兩步驟驗證或找不到表單）立即停止不重試。
        - 絕不在 log／狀態檔／例外訊息中印出密碼或完整帳號。
        """
        now_dt = now or dt.datetime.now()
        secrets = (password, username)
        blocked_why = auto_relogin_guard(self.st, now=now_dt)
        if blocked_why is not None:
            reason, msg = blocked_why
            _record_auto_relogin_result(self.st, ok=False, reason=reason, message=msg, now=now_dt, log=log)
            return False, reason, msg

        if self.bad:
            block(self.st, self.bad[0], now=now_dt)
            msg = f"自動代填前已遇封鎖訊號（{self.bad[0]}），暫停 {BLOCK_HOURS} 小時"
            _record_auto_relogin_result(self.st, ok=False, reason="blocked", message=msg, now=now_dt, log=log)
            return False, "blocked", msg

        cur_url = self.page.url or ""
        if not is_login_url(cur_url):
            msg = f"非預期頁面（未位於優分析登入頁：{urlparse(cur_url).netloc or cur_url[:80]}），立即停止不重試"
            _record_auto_relogin_result(self.st, ok=False, reason="unexpected_page", message=msg, now=now_dt, log=log)
            return False, "unexpected_page", msg

        try:
            pre_html = self.page.content() or ""
        except Exception as e:  # noqa: BLE001
            msg = f"無法讀取登入頁內容（{_sanitize_secret_text(type(e).__name__, secrets)}），立即停止不重試"
            _record_auto_relogin_result(self.st, ok=False, reason="unexpected_page", message=msg, now=now_dt, log=log)
            return False, "unexpected_page", msg

        if looks_login_captcha(pre_html) or self._has_captcha_widget():
            block(self.st, "自動代填登入前遇驗證碼", now=now_dt)
            msg = f"登入頁出現驗證碼（captcha），暫停 {BLOCK_HOURS} 小時，立即停止不重試"
            _record_auto_relogin_result(self.st, ok=False, reason="captcha", message=msg, now=now_dt, log=log)
            return False, "captcha", msg

        user_box = self._find_first_visible(LOGIN_USER_SELECTORS)
        pass_box = self._find_first_visible(LOGIN_PASS_SELECTORS)
        submit_btn = self._find_first_visible(LOGIN_SUBMIT_SELECTORS)
        if user_box is None or pass_box is None or submit_btn is None:
            missing_parts = [
                lbl for lbl, el in (("帳號欄", user_box), ("密碼欄", pass_box), ("登入鈕", submit_btn)) if el is None
            ]
            msg = f"非預期登入頁面（找不到可見的{'、'.join(missing_parts)}），立即停止不重試"
            _record_auto_relogin_result(self.st, ok=False, reason="unexpected_page", message=msg, now=now_dt, log=log)
            return False, "unexpected_page", msg

        # 在填表送出前先記下當日配額，確保任何異常或逾時都不會於同日重試第二次
        _record_auto_relogin_attempt(self.st, now=now_dt)
        try:
            user_box.fill(username)
            pass_box.fill(password)
            submit_btn.click(timeout=10000)
            count_page(self.st, now=now_dt)
            log_access(cur_url, "自動代填登入（KAI 2026-12-12 拍板）")
            self._last = time.time()
            try:
                self.page.wait_for_load_state("domcontentloaded", timeout=15000)
            except Exception:  # noqa: BLE001
                pass
            try:
                self.page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:  # noqa: BLE001
                pass

            deadline = time.time() + max(1.0, float(timeout_s))
            verified_pro_once = False
            while True:
                if self.bad:
                    block(self.st, self.bad[0], now=now_dt)
                    msg = f"自動代填送出後遇封鎖訊號（{self.bad[0]}），暫停 {BLOCK_HOURS} 小時"
                    _record_auto_relogin_result(self.st, ok=False, reason="blocked", message=msg, now=now_dt, log=log)
                    return False, "blocked", msg

                after_url = self.page.url or ""
                after_html = self.page.content() or ""
                if looks_two_factor(after_html):
                    msg = "登入送出後偵測到非預期頁面（疑似兩步驟／驗證碼頁），立即停止不重試"
                    _record_auto_relogin_result(
                        self.st, ok=False, reason="unexpected_page", message=msg, now=now_dt, log=log
                    )
                    return False, "unexpected_page", msg

                if looks_login_captcha(after_html) or self._has_captcha_widget():
                    block(self.st, "自動代填登入送出後遇驗證碼", now=now_dt)
                    msg = f"登入送出後出現驗證碼（captcha），暫停 {BLOCK_HOURS} 小時，立即停止不重試"
                    _record_auto_relogin_result(self.st, ok=False, reason="captcha", message=msg, now=now_dt, log=log)
                    return False, "captcha", msg

                if looks_password_error(after_html):
                    msg = "登入失敗（帳號或密碼錯誤），立即停止不重試；請確認後重跑 --set-credential"
                    _record_auto_relogin_result(
                        self.st, ok=False, reason="invalid_credentials", message=msg, now=now_dt, log=log
                    )
                    return False, "invalid_credentials", msg

                netloc = urlparse(after_url).netloc
                if netloc.startswith("pro.") and not is_login_url(after_url):
                    self.page.wait_for_timeout(settle_ms)
                    u2 = self.page.url or ""
                    h2 = self.page.content() or ""
                    if self.bad:
                        block(self.st, self.bad[0], now=now_dt)
                        msg = f"登入後確認時遇封鎖訊號（{self.bad[0]}），暫停 {BLOCK_HOURS} 小時"
                        _record_auto_relogin_result(self.st, ok=False, reason="blocked", message=msg, now=now_dt, log=log)
                        return False, "blocked", msg
                    if looks_login_captcha(h2) or self._has_captcha_widget():
                        block(self.st, "自動代填登入確認時遇驗證碼", now=now_dt)
                        msg = f"登入確認時出現驗證碼（captcha），暫停 {BLOCK_HOURS} 小時，立即停止不重試"
                        _record_auto_relogin_result(self.st, ok=False, reason="captcha", message=msg, now=now_dt, log=log)
                        return False, "captcha", msg
                    if urlparse(u2).netloc.startswith("pro.") and not is_login_url(u2):
                        done_dt = now or dt.datetime.now()
                        done_iso = done_dt.isoformat(timespec="seconds")
                        self.auth_failed = False
                        self.st["login_ok"] = True
                        self.st["login_at"] = done_iso
                        self.st["last_ok"] = done_iso
                        msg = "自動代填登入成功，已更新專用設定檔登入狀態"
                        _record_auto_relogin_result(
                            self.st, ok=True, reason="ok", message=msg, now=done_dt, emit_alert=False, log=log
                        )
                        return True, "ok", msg
                    # 二次確認被 SPA 踢回登入頁
                    msg = "自動代填後未維持在會員頁（被導回登入頁），立即停止不重試"
                    _record_auto_relogin_result(
                        self.st, ok=False, reason="unexpected_page", message=msg, now=now_dt, log=log
                    )
                    return False, "unexpected_page", msg

                if netloc.startswith("store.") and not is_login_url(after_url) and not verified_pro_once:
                    # 登入後停在商城首頁時，單次導向會員頁確認 SSO 是否生效（絕不重填表單）
                    verified_pro_once = True
                    self.page.goto(HOME, wait_until="domcontentloaded", timeout=60000)
                    try:
                        self.page.wait_for_load_state("networkidle", timeout=10000)
                    except Exception:  # noqa: BLE001
                        pass
                    count_page(self.st, now=now_dt)
                    log_access(HOME, "自動代填登入：確認會員頁狀態")
                    continue

                if netloc and not netloc.endswith("uanalyze.com.tw"):
                    msg = f"登入送出後被導向非預期網域（{netloc}），立即停止不重試"
                    _record_auto_relogin_result(
                        self.st, ok=False, reason="unexpected_page", message=msg, now=now_dt, log=log
                    )
                    return False, "unexpected_page", msg

                if time.time() >= deadline:
                    msg = "送出登入後仍停留在登入頁或逾時未跳轉，立即停止不重試"
                    _record_auto_relogin_result(
                        self.st, ok=False, reason="unexpected_page", message=msg, now=now_dt, log=log
                    )
                    return False, "unexpected_page", msg
                self.page.wait_for_timeout(poll_ms)
        except Exception as e:  # noqa: BLE001
            err_s = _sanitize_secret_text(f"{type(e).__name__}: {str(e).splitlines()[0][:140]}", secrets)
            msg = f"自動代填登入發生異常（{err_s}），立即停止不重試"
            _record_auto_relogin_result(self.st, ok=False, reason="error", message=msg, now=now_dt, log=log)
            return False, "error", msg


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


def _try_auto_relogin_once(
    b: UABrowser,
    *,
    log=print,
    now: dt.datetime | None = None,
) -> tuple[bool, str]:
    """在同一瀏覽器工作內最多嘗試 1 次自動代填登入；失敗時輸出告警並回傳 (False, 原因)。"""
    now_dt = now or dt.datetime.now()
    if getattr(b, "auto_relogin_tried", False):
        msg = "本輪同步已嘗試過自動代填登入，立即停止不重試"
        _record_auto_relogin_result(b.st, ok=False, reason="daily_limit", message=msg, now=now_dt, log=log)
        return False, msg
    b.auto_relogin_tried = True

    blocked_why = auto_relogin_guard(b.st, now=now_dt)
    if blocked_why is not None:
        reason, msg = blocked_why
        _record_auto_relogin_result(b.st, ok=False, reason=reason, message=msg, now=now_dt, log=log)
        return False, msg

    creds = load_ua_credentials()
    if creds is None:
        msg = (
            f"找不到優分析自動登入憑證（Windows Credential Manager service={UA_CRED_SERVICE}），"
            "請先執行 python -X utf8 -m holdings.ua_sync --set-credential"
        )
        _record_auto_relogin_result(b.st, ok=False, reason="no_credential", message=msg, now=now_dt, log=log)
        return False, msg

    username, password = creds
    ok, _reason, msg = b.attempt_auto_relogin(username, password, now=now_dt, log=log)
    if ok:
        log(f"  [自動代填登入] {msg}")
    return ok, msg


def sync_market_tables(
    browser: UABrowser | None = None,
    *,
    log=print,
    tables_dir: Path = MARKET_TABLES_DIR,
    touch_store: bool | None = None,
    relogin_auto: bool = False,
) -> dict[str, Any]:
    """Phase 1a 全市場 2 張整表同步：
    1. 開快速選股表（/42769）→ 收 EPSGrowthRankings ＋ 同頁 120/240 日新高名單（若已過期，未開 --relogin-auto 時首頁即跳 /login 結束，僅 1 動作）；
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

    def _run_with_relogin(b: UABrowser):
        nonlocal eps_body, ov_body, hi120_body, hi240_body
        try:
            _run_with(b)
        except Blocked:
            if not (relogin_auto and b.auth_failed and not getattr(b, "auto_relogin_tried", False)):
                raise
            ok, msg = _try_auto_relogin_once(b, log=log)
            if not ok:
                raise Blocked(msg) from None
            eps_body = ov_body = hi120_body = hi240_body = None
            _run_with(b)

    store_warn = None
    try:
        if browser is not None:
            _run_with_relogin(browser)
        else:
            with UABrowser() as b:
                _run_with_relogin(b)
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
    _atomic_write_json(path, j)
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
    relogin_auto: bool = False,
) -> dict:
    """每日同步：開法人預估頁一次，搜尋框依序切換持股收年度與季度共識，並零額外動作順收免費隨頁 3 件套。
    include_tables=True 時為 Phase 1a 完整同步（同次瀏覽器工作加跑 2 張全市場整表，僅多 +2 動作）。
    relogin_auto=True 時，遇登入過期最多觸發 1 次自動代填登入，失敗即告警並中止整輪不重試。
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
                tables_res = sync_market_tables(
                    browser=b, log=log, tables_dir=tables_dir, touch_store=True, relogin_auto=relogin_auto
                )
                t_err = str((tables_res or {}).get("error") or "")
                # 走法 1：整表步驟若已判定登入過期、自動代填失敗、封鎖或暫停，立即中止整輪，不再開法人預估頁
                if b.auth_failed or t_err.startswith(("登入已過期", "暫停中", "遇到封鎖", "出現驗證碼", "找不到優分析", "今日（", "風控暫停中", "登入失敗", "非預期", "自動代填")):
                    raise Blocked(t_err or "登入已過期，請執行 --login 重新登入")
            try:
                b.open(CONSENSUS_PAGE, "每日同步：開法人預估頁")
            except Blocked:
                if not (relogin_auto and b.auth_failed and not getattr(b, "auto_relogin_tried", False)):
                    raise
                ok, msg = _try_auto_relogin_once(b, log=log)
                if not ok:
                    raise Blocked(msg) from None
                b.open(CONSENSUS_PAGE, "每日同步：開法人預估頁（自動代填後）")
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


def _atomic_write_text_v32(path: Path, text: str) -> None:
    import os as _os
    import tempfile as _tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = None
    try:
        with _tempfile.NamedTemporaryFile(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp", delete=False) as tf:
            tmp_name = tf.name
            tf.write(text.encode("utf-8"))
            tf.flush()
            _os.fsync(tf.fileno())
        _os.replace(tmp_name, path)
    finally:
        if tmp_name and _os.path.exists(tmp_name):
            try:
                _os.unlink(tmp_name)
            except OSError:
                pass

def explore(url: str, purpose: str = "探勘：記下頁面載入的 JSON") -> Path:
    out = RAW / ("explore-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
    out.mkdir(parents=True, exist_ok=True)
    with UABrowser() as b:
        got = b.open(url, purpose)
        _atomic_write_text_v32(out / "page.html", b.page.content())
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
            _atomic_write_text_v32(out / f"{i:02d}.json", json.dumps(body, ensure_ascii=False))
    _atomic_write_text_v32(out / "index.json", json.dumps(index, ensure_ascii=False, indent=1))
    print(f"{len(got)} 個 JSON 回應，存在 {out}")
    return out


def set_credential(
    *,
    service: str = UA_CRED_SERVICE,
    input_fn=input,
    getpass_fn=getpass.getpass,
    log=print,
) -> bool:
    """互動輸入優分析帳密並存入 Windows Credential Manager（DPAPI 加密，密碼以 getpass 隱藏不回顯）。"""
    if not is_windows():
        print("錯誤：--set-credential 僅支援 Windows（使用 Windows Credential Manager／DPAPI）。", file=sys.stderr)
        return False
    log(f"即將把優分析登入帳密存入本機 Windows Credential Manager（service={service}，DPAPI 加密，不寫入任何文字檔）。")
    try:
        username = str(input_fn("請輸入優分析帳號（Email／手機）：") or "").strip()
        if not username:
            print("錯誤：帳號不可為空，已取消設定。", file=sys.stderr)
            return False
        password = str(getpass_fn("請輸入優分析密碼（輸入時不回顯）：") or "")
        if not password:
            print("錯誤：密碼不可為空，已取消設定。", file=sys.stderr)
            return False
        password_confirm = str(getpass_fn("請再次輸入優分析密碼以確認（輸入時不回顯）：") or "")
        if password != password_confirm:
            print("錯誤：兩次輸入的密碼不一致，已取消設定（未寫入憑證庫）。", file=sys.stderr)
            return False
    except (EOFError, KeyboardInterrupt):
        print("\n已取消憑證設定。", file=sys.stderr)
        return False

    try:
        ok = save_ua_credentials(username, password, service=service)
    except ValueError as e:
        print(f"錯誤：憑證格式不合法（{e}）。", file=sys.stderr)
        return False
    if not ok:
        print(f"錯誤：寫入 Windows Credential Manager 失敗（service={service}）。", file=sys.stderr)
        return False

    # 寫入後立即讀回核對存在與一致（絕不印出密碼）
    if os.getenv("UANALYZE_WINCRED", "").strip() != "0":
        readback = load_ua_credentials(service=service)
        if readback is None or readback[0] != username or readback[1] != password:
            print(f"錯誤：憑證寫入後讀回驗證失敗（service={service}）。", file=sys.stderr)
            return False
    log(f"已安全存入 Windows Credential Manager（service={service}，帳號={mask_username(username)}，密碼已由 DPAPI 加密且不記錄）。")
    return True


def relogin_auto(*, log=print, now: dt.datetime | None = None) -> bool:
    """獨立執行自動代填登入：先檢查封鎖／每日上限與憑證存在（無憑證不啟動瀏覽器），過期時自動代填。"""
    now_dt = now or dt.datetime.now()
    st = load_state()
    blocked_why = auto_relogin_guard(st, now=now_dt)
    if blocked_why is not None:
        reason, msg = blocked_why
        _record_auto_relogin_result(st, ok=False, reason=reason, message=msg, now=now_dt, log=log)
        return False

    creds = load_ua_credentials()
    if creds is None:
        msg = (
            f"找不到優分析自動登入憑證（Windows Credential Manager service={UA_CRED_SERVICE}），"
            "請先執行 python -X utf8 -m holdings.ua_sync --set-credential"
        )
        _record_auto_relogin_result(st, ok=False, reason="no_credential", message=msg, now=now_dt, log=log)
        return False

    username, password = creds
    try:
        with UABrowser(headless=True) as b:
            try:
                b.open(HOME, "自動代填登入：檢查登入狀態")
                log("優分析登入仍有效，無需自動代填。")
                return True
            except Blocked as e:
                if not (b.auth_failed and is_login_url(b.page.url or "")):
                    msg = f"檢查登入狀態時受阻（{e}），立即停止不重試"
                    _record_auto_relogin_result(b.st, ok=False, reason="blocked", message=msg, now=now_dt, log=log)
                    return False
                ok, _reason, msg = b.attempt_auto_relogin(username, password, now=now_dt, log=log)
                if ok:
                    log(msg)
                return ok
    except Exception as e:  # noqa: BLE001
        err_s = _sanitize_secret_text(f"{type(e).__name__}: {str(e).splitlines()[0][:140]}", (password, username))
        msg = f"自動代填登入啟動失敗（{err_s}），立即停止不重試"
        _record_auto_relogin_result(load_state(), ok=False, reason="error", message=msg, now=now_dt, log=log)
        return False


def main(argv=None):
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=False)
    g.add_argument("--login", action="store_true")
    g.add_argument("--set-credential", action="store_true", help="互動輸入優分析帳密存入 Windows Credential Manager（密碼不回顯）")
    g.add_argument("--check", action="store_true")
    g.add_argument("--explore", metavar="URL")
    g.add_argument("--sync", nargs="*", metavar="CODE", help="每日同步持股共識（零額外動作順收免費3件套）；不給代號就跑全部持股")
    g.add_argument("--phase1a", nargs="*", metavar="CODE", help="Phase 1a 完整低頻同步：2 張全市場整表＋持股共識與免費3件套")
    g.add_argument("--tables-only", action="store_true", help="僅同步 Phase 1a 之 2 張全市場整表（2 個頁面動作）")
    ap.add_argument(
        "--relogin-auto",
        action="store_true",
        help="偵測 session 過期時自 Windows Credential Manager 自動代填登入（每日最多 1 次；可單獨執行或搭配 --phase1a / --sync / --tables-only）",
    )
    ap.add_argument("--purpose", default="探勘：記下頁面載入的 JSON")
    a = ap.parse_args(argv)
    has_primary = any((a.login, a.set_credential, a.check, a.explore is not None, a.tables_only, a.phase1a is not None, a.sync is not None))
    if not has_primary and not a.relogin_auto:
        ap.error("必須指定一個操作指令（--login / --set-credential / --relogin-auto / --check / --sync / --phase1a / --tables-only / --explore）")
    if a.relogin_auto and (a.login or a.set_credential or a.check or a.explore is not None):
        ap.error("--relogin-auto 僅可單獨執行，或搭配 --phase1a / --sync / --tables-only")
    if a.set_credential:
        return 0 if set_credential() else 1
    if a.login:
        return 0 if login() else 1
    if a.check:
        return 0 if check() else 1
    if a.tables_only:
        r = sync_market_tables(relogin_auto=a.relogin_auto)
        return 0 if not r.get("error") else 1
    if a.phase1a is not None:
        r = sync(a.phase1a or None, include_tables=True, relogin_auto=a.relogin_auto)
        t_err = (r.get("tables") or {}).get("error")
        return 0 if (not r["error"] and not t_err) else 1
    if a.sync is not None:
        r = sync(a.sync or None, relogin_auto=a.relogin_auto)
        return 0 if not r["error"] else 1
    if a.relogin_auto:
        return 0 if relogin_auto() else 1
    explore(a.explore, a.purpose)
    return 0


if __name__ == "__main__":
    sys.exit(main())
