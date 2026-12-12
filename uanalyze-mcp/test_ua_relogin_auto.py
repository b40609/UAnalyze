"""優分析自動代填登入（KAI 2026-12-12 拍板）全離線單元測試。

涵蓋範圍：
1. Windows Credential Manager 帳密對（win_cred_write_pair / win_cred_read_pair / win_cred_delete_pair）輸入防呆與隔離。
2. --set-credential 互動流程（getpass 不回顯、密碼二次確認、絕不印出密碼明文）。
3. --relogin-auto 無憑證時安全失敗（不崩潰、不啟動瀏覽器、不消耗當日配額、寫入 [ALERT] 與非零 exit code）。
4. 過期導向登入頁自動代填成功（含登入頁載入 recaptcha script 不誤觸封鎖、--phase1a --relogin-auto 銜接完成同步）。
5. 遇 captcha、密碼錯誤、兩步驟／非預期頁面、找不到表單、外站跳轉立即停止不重試，並記下告警與非零 exit code。
6. 每日最多 1 次配額防線（同日第二次立停、跨日重置）。
7. 例外訊息、log、狀態檔絕不外洩密碼或完整帳號，且 build.ua_notice / notify 皆符合合規零禁語。
8. run_ua_sync.ps1 預設帶 --relogin-auto 與 ua_sync.py 第 10 行紅線註解核對。
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import build as build_mod
from holdings import debate, notify, ua_sync, win_security


class _MockLocator:
    def __init__(self, *, visible: bool = True, on_fill=None, on_click=None):
        self._visible = visible
        self._on_fill = on_fill
        self._on_click = on_click
        self.filled: list[str] = []
        self.clicks = 0
        self.first = self

    def count(self) -> int:
        return 1 if self._visible else 0

    def is_visible(self) -> bool:
        return self._visible

    def fill(self, value: str) -> None:
        self.filled.append(value)
        if self._on_fill is not None:
            self._on_fill(value)

    def click(self, timeout: int = 10000) -> None:
        self.clicks += 1
        if self._on_click is not None:
            self._on_click()

    def type(self, text: str, delay: int = 0) -> None:
        pass

    def wait_for(self, timeout: int = 8000) -> None:
        pass

    def press(self, key: str) -> None:
        pass


class _MockLoginPage:
    def __init__(
        self,
        *,
        initial_url: str = "https://store.uanalyze.com.tw/login?redirect_uri=https://pro.uanalyze.com.tw/",
        initial_html: str = "<html><body><form><input type='email'><input type='password'><button type='submit'>登入</button></form></body></html>",
        after_submit_url: str = "https://pro.uanalyze.com.tw/lab/dashboard/lynch-tengrower",
        after_submit_html: str = "<html><body>會員主頁</body></html>",
        has_user: bool = True,
        has_pass: bool = True,
        has_submit: bool = True,
        captcha_widget_before: bool = False,
        captcha_widget_after: bool = False,
        fail_pass_fill_with: Exception | None = None,
        on_goto=None,
    ):
        self.url = initial_url
        self._html = initial_html
        self._after_url = after_submit_url
        self._after_html = after_submit_html
        self._captcha_before = captcha_widget_before
        self._captcha_after = captcha_widget_after
        self._submitted = False
        self._on_goto = on_goto
        self.goto_calls: list[str] = []

        def _do_submit():
            self._submitted = True
            self.url = self._after_url
            self._html = self._after_html

        def _do_pass_fill(val: str):
            if fail_pass_fill_with is not None:
                raise fail_pass_fill_with

        self.user_loc = _MockLocator(visible=has_user)
        self.pass_loc = _MockLocator(visible=has_pass, on_fill=_do_pass_fill)
        self.submit_loc = _MockLocator(visible=has_submit, on_click=_do_submit)
        self._empty_loc = _MockLocator(visible=False)
        self._captcha_loc = _MockLocator(visible=True)

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 60000) -> None:
        self.goto_calls.append(url)
        if self._on_goto is not None:
            new_url, new_html = self._on_goto(url, self._submitted)
            self.url = new_url
            self._html = new_html
        else:
            self.url = url

    def wait_for_load_state(self, state: str, timeout: int = 10000) -> None:
        pass

    def wait_for_timeout(self, ms: int) -> None:
        pass

    def content(self) -> str:
        return self._html

    def locator(self, sel: str, **kwargs):
        if sel in ua_sync.LOGIN_CAPTCHA_SELECTORS:
            active = self._captcha_after if self._submitted else self._captcha_before
            return self._captcha_loc if active else self._empty_loc
        if sel == ua_sync.LOGIN_USER_SELECTORS[0]:
            return self.user_loc
        if sel == ua_sync.LOGIN_PASS_SELECTORS[0]:
            return self.pass_loc
        if sel == ua_sync.LOGIN_SUBMIT_SELECTORS[0]:
            return self.submit_loc
        return self._empty_loc


class TestUaReloginAuto(unittest.TestCase):
    def test_01_redline_comment_and_schedule_script_contract(self) -> None:
        """核對 ua_sync.py 第 10 行紅線註解與 run_ua_sync.ps1 啟用 --relogin-auto。"""
        ua_lines = (HERE / "holdings" / "ua_sync.py").read_text(encoding="utf-8").splitlines()
        head_block = "\n".join(ua_lines[:20])
        self.assertIn("KAI 2026-12-12", head_block)
        self.assertIn("無兩步驟", head_block)
        self.assertIn("captcha", head_block)
        self.assertIn("--relogin-auto", head_block)
        self.assertIn("--set-credential", head_block)

        ps1 = (HERE / "holdings" / "run_ua_sync.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("holdings.ua_sync --phase1a --relogin-auto", ps1)
        self.assertIn("holdings.ua_sync --tables-only --relogin-auto", ps1)

    def test_02_win_cred_pair_validation_and_non_windows_safety(self) -> None:
        """win_cred_write_pair 拒絕空帳密與控制字元；非 Windows 安全回傳 False/None。"""
        with mock.patch.object(win_security, "is_windows", return_value=True):
            with self.assertRaises(ValueError):
                win_security.win_cred_write_pair("uanalyze", "", "Secret#123")
            with self.assertRaises(ValueError):
                win_security.win_cred_write_pair("uanalyze", "user\nname", "Secret#123")
            with self.assertRaises(ValueError):
                win_security.win_cred_write_pair("uanalyze", "user@example.com", "")
            with self.assertRaises(ValueError):
                win_security.win_cred_write_pair("uanalyze", "user@example.com", "abc\x00def")
        with mock.patch.object(win_security, "is_windows", return_value=False):
            self.assertFalse(win_security.win_cred_write_pair("uanalyze", "u@example.com", "Secret#123"))
            self.assertIsNone(win_security.win_cred_read_pair("uanalyze"))

    def test_03_set_credential_interactive_no_password_leak(self) -> None:
        """--set-credential 寫入憑證、讀回核對、且全程輸出絕不含密碼明文。"""
        stored: dict[str, tuple[str, str]] = {}
        secret_pw = "MyS3cret!Pass#2026"

        def _fake_save(username: str, password: str, service: str = ua_sync.UA_CRED_SERVICE) -> bool:
            stored[service] = (username, password)
            return True

        def _fake_load(service: str = ua_sync.UA_CRED_SERVICE):
            return stored.get(service)

        logs: list[str] = []
        pw_inputs = iter([secret_pw, secret_pw])
        buf_err = io.StringIO()
        with mock.patch.object(ua_sync, "is_windows", return_value=True), \
             mock.patch.object(ua_sync, "save_ua_credentials", side_effect=_fake_save), \
             mock.patch.object(ua_sync, "load_ua_credentials", side_effect=_fake_load), \
             mock.patch.dict(os.environ, {"UANALYZE_WINCRED": "1"}, clear=False), \
             contextlib.redirect_stderr(buf_err):
            ok = ua_sync.set_credential(
                input_fn=lambda _p: "kai.demo@example.com",
                getpass_fn=lambda _p: next(pw_inputs),
                log=logs.append,
            )
        self.assertTrue(ok)
        self.assertEqual(stored[ua_sync.UA_CRED_SERVICE], ("kai.demo@example.com", secret_pw))
        combined = "\n".join(logs) + "\n" + buf_err.getvalue()
        self.assertNotIn(secret_pw, combined)
        self.assertNotIn("kai.demo@example.com", combined)
        self.assertIn("ka***@example.com", combined)

        # 密碼不一致時取消且不寫入
        stored.clear()
        mismatch = iter(["PassA123", "PassB123"])
        buf_err2 = io.StringIO()
        with mock.patch.object(ua_sync, "is_windows", return_value=True), \
             mock.patch.object(ua_sync, "save_ua_credentials", side_effect=_fake_save), \
             contextlib.redirect_stderr(buf_err2):
            ok2 = ua_sync.set_credential(
                input_fn=lambda _p: "kai.demo@example.com",
                getpass_fn=lambda _p: next(mismatch),
                log=lambda _m: None,
            )
        self.assertFalse(ok2)
        self.assertEqual(stored, {})
        self.assertIn("不一致", buf_err2.getvalue())
        self.assertNotIn("PassA123", buf_err2.getvalue())
        self.assertNotIn("PassB123", buf_err2.getvalue())

    def test_04_relogin_auto_without_credential_fails_cleanly_no_browser(self) -> None:
        """無憑證執行 --relogin-auto：明確報錯告警、非零 exit code、不啟動瀏覽器、不消耗當日配額。"""
        with tempfile.TemporaryDirectory() as td:
            state_f = Path(td) / "ua_state.json"
            state_f.write_text(json.dumps({"login_ok": False}), encoding="utf-8")
            buf_out = io.StringIO()
            buf_err = io.StringIO()
            with mock.patch.object(ua_sync, "STATE_F", state_f), \
                 mock.patch.object(ua_sync, "load_ua_credentials", return_value=None), \
                 mock.patch.object(ua_sync, "UABrowser", side_effect=AssertionError("無憑證不得啟動瀏覽器")), \
                 contextlib.redirect_stdout(buf_out), \
                 contextlib.redirect_stderr(buf_err):
                rc = ua_sync.main(["--relogin-auto"])
            self.assertEqual(rc, 1)
            self.assertIn(ua_sync.RELOGIN_ALERT_TAG, buf_err.getvalue())
            self.assertIn("reason=no_credential", buf_err.getvalue())
            self.assertIn("--set-credential", buf_err.getvalue())

            saved = json.loads(state_f.read_text(encoding="utf-8"))
            self.assertEqual(saved["last_auto_relogin"]["ok"], False)
            self.assertEqual(saved["last_auto_relogin"]["reason"], "no_credential")
            self.assertNotIn("auto_relogin_count", saved)

    def test_05_detectors_avoid_false_positives_and_catch_real_signals(self) -> None:
        """驗證 captcha／2FA／密碼錯誤偵測不因腳本、色碼或常見英文字誤報，但真實訊號必中。"""
        benign_html = (
            "<html><head><script src='https://www.google.com/recaptcha/api.js'></script>"
            "<style>.btn{color:#2fa4e7;}</style></head>"
            "<body><div class='footprint'>會員登入</div><form><input type='email'><input type='password'></form></body></html>"
        )
        self.assertFalse(ua_sync.looks_login_captcha(benign_html))
        self.assertFalse(ua_sync.looks_two_factor(benign_html))
        self.assertFalse(ua_sync.looks_password_error(benign_html))

        self.assertTrue(ua_sync.looks_login_captcha("<div class='g-recaptcha' data-sitekey='abc'></div>"))
        self.assertTrue(ua_sync.looks_login_captcha("<p>請輸入驗證碼以繼續</p>"))
        self.assertTrue(ua_sync.looks_two_factor("<p>請輸入兩步驟驗證碼</p>"))
        self.assertTrue(ua_sync.looks_two_factor("<label>Enter your 2FA OTP code</label>"))
        self.assertTrue(ua_sync.looks_password_error("<div class='err'>帳號或密碼錯誤</div>"))
        self.assertTrue(ua_sync.looks_password_error("<p>Invalid email or password</p>"))

    def test_06_attempt_auto_relogin_success_and_daily_limit(self) -> None:
        """自動代填成功後更新狀態與當日計數，同日第二次立即以 daily_limit 停止；跨日重置。"""
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            state_f = tdp / "ua_state.json"
            log_f = tdp / "ua_access_log.csv"
            state_f.write_text(json.dumps({"login_ok": False}), encoding="utf-8")

            day1 = dt.datetime(2026, 12, 15, 2, 30, 5)
            day2 = dt.datetime(2026, 12, 16, 2, 30, 5)
            login_html_with_sdk = (
                "<html><head><script src='https://www.google.com/recaptcha/api.js'></script></head>"
                "<body><form><input type='email'><input type='password'><button type='submit'>登入</button></form></body></html>"
            )
            page = _MockLoginPage(initial_html=login_html_with_sdk)
            with mock.patch.object(ua_sync, "STATE_F", state_f), \
                 mock.patch.object(ua_sync, "LOG_F", log_f):
                b = ua_sync.UABrowser(headless=True)
                b.page = page
                # 先驗證 _after() 在登入頁即使含 recaptcha script 也不會誤封鎖，而是正確回報過期
                with self.assertRaises(ua_sync.Blocked):
                    b._after(ua_sync.HOME)
                self.assertTrue(b.auth_failed)
                self.assertNotIn("blocked_until", b.st)

                ok, reason, msg = b.attempt_auto_relogin(
                    "kai@example.com", "TopSecret#99", now=day1, log=lambda _m: None, timeout_s=2.0, poll_ms=10, settle_ms=0
                )
                self.assertTrue(ok, msg)
                self.assertEqual(reason, "ok")
                self.assertTrue(b.st["login_ok"])
                self.assertEqual(b.st["auto_relogin_date"], "2026-12-15")
                self.assertEqual(b.st["auto_relogin_count"], 1)
                self.assertEqual(page.user_loc.filled, ["kai@example.com"])
                self.assertEqual(page.pass_loc.filled, ["TopSecret#99"])

                # 同日第二次立即以 daily_limit 拒絕，不再填表
                buf_err = io.StringIO()
                with contextlib.redirect_stderr(buf_err):
                    ok2, reason2, _ = b.attempt_auto_relogin(
                        "kai@example.com", "TopSecret#99", now=day1 + dt.timedelta(hours=1), log=lambda _m: None
                    )
                self.assertFalse(ok2)
                self.assertEqual(reason2, "daily_limit")
                self.assertIn("reason=daily_limit", buf_err.getvalue())
                self.assertEqual(page.submit_loc.clicks, 1)

                # 跨日後可重新允許
                self.assertIsNone(ua_sync.auto_relogin_guard(b.st, now=day2))

    def test_07_stop_immediately_on_captcha_wrong_password_unexpected_and_exception_no_leak(self) -> None:
        """遇 captcha、密碼錯誤、2FA／缺表單、外站跳轉或例外時立停不重試，且絕不洩漏密碼。"""
        secret_pw = "UltraS3cret!Pwd"
        secret_user = "kai.private@example.com"
        now_dt = dt.datetime(2026, 12, 15, 2, 31, 0)

        cases = [
            (
                "captcha_before",
                _MockLoginPage(initial_html="<html><body><div class='g-recaptcha' data-sitekey='k'></div></body></html>"),
                "captcha",
                True,
                0,
            ),
            (
                "captcha_widget",
                _MockLoginPage(captcha_widget_before=True),
                "captcha",
                True,
                0,
            ),
            (
                "wrong_password",
                _MockLoginPage(
                    after_submit_url="https://store.uanalyze.com.tw/login",
                    after_submit_html="<html><body><div class='alert'>帳號或密碼錯誤</div></body></html>",
                ),
                "invalid_credentials",
                False,
                1,
            ),
            (
                "two_factor_page",
                _MockLoginPage(
                    after_submit_url="https://store.uanalyze.com.tw/verify",
                    after_submit_html="<html><body><p>請輸入兩步驟驗證碼</p></body></html>",
                ),
                "unexpected_page",
                False,
                1,
            ),
            (
                "missing_form",
                _MockLoginPage(has_pass=False),
                "unexpected_page",
                False,
                0,
            ),
            (
                "external_redirect",
                _MockLoginPage(
                    after_submit_url="https://evil.example.net/phish",
                    after_submit_html="<html><body>other</body></html>",
                ),
                "unexpected_page",
                False,
                1,
            ),
            (
                "fill_exception_redacts_secret",
                _MockLoginPage(fail_pass_fill_with=RuntimeError(f"fill failed for {secret_pw} / {secret_user}")),
                "error",
                False,
                0,
            ),
        ]

        for name, page, exp_reason, exp_blocked, exp_clicks in cases:
            with self.subTest(case=name), tempfile.TemporaryDirectory() as td:
                tdp = Path(td)
                state_f = tdp / "ua_state.json"
                log_f = tdp / "ua_access_log.csv"
                state_f.write_text(json.dumps({"login_ok": False}), encoding="utf-8")
                buf_err = io.StringIO()
                with mock.patch.object(ua_sync, "STATE_F", state_f), \
                     mock.patch.object(ua_sync, "LOG_F", log_f), \
                     contextlib.redirect_stderr(buf_err):
                    b = ua_sync.UABrowser(headless=True)
                    b.page = page
                    ok, reason, msg = b.attempt_auto_relogin(
                        secret_user, secret_pw, now=now_dt, log=lambda _m: None, timeout_s=1.0, poll_ms=10, settle_ms=0
                    )
                self.assertFalse(ok, name)
                self.assertEqual(reason, exp_reason, name)
                self.assertEqual(page.submit_loc.clicks, exp_clicks, name)
                self.assertIn(ua_sync.RELOGIN_ALERT_TAG, buf_err.getvalue(), name)
                self.assertIn(f"reason={exp_reason}", buf_err.getvalue(), name)

                raw_state = state_f.read_text(encoding="utf-8")
                all_text = raw_state + "\n" + buf_err.getvalue() + "\n" + msg
                self.assertNotIn(secret_pw, all_text, name)
                self.assertNotIn(secret_user, all_text, name)

                st_obj = json.loads(raw_state)
                if exp_blocked:
                    self.assertIn("blocked_until", st_obj, name)
                else:
                    self.assertNotIn("blocked_until", st_obj, name)

                # 驗證 build.ua_notice 與 notify.format_message 帶出告警且符合零買賣禁語
                notice = build_mod.ua_notice(now=now_dt, state_path=state_f)
                self.assertIsNotNone(notice, name)
                self.assertNotIn(secret_pw, notice, name)
                tg = notify.format_message({"last_trading_day": "2026-12-15", "ua_notice": notice})
                self.assertIsNotNone(tg, name)
                debate.assert_clean_debate(tg)

    def test_08_phase1a_sync_with_relogin_auto_recovers_expired_session(self) -> None:
        """--phase1a --relogin-auto 在首頁遇登入過期時自動代填 1 次並完成整表與共識同步。"""
        eps_payload = {
            "status": "OK",
            "data": {
                "column_title": [{"stock_title": "名稱"}, {"ua80444_cp": "細產業分類"}, {"uae100205_cp": "2026EPS增長率(估)"}],
                "data": [{"stock_code": "2330", "stock_name": "台積電", "ua80444_cp": "半導體", "uae100205_cp": 25.0}],
            },
        }
        ov_payload = {
            "status": "OK",
            "data": {
                "column_title": [
                    {"stock_title": "名稱"},
                    {"ua80444_cp": "細產業分類"},
                    {"ua60261_cp": "季報公佈日"},
                    {"uae100105_cp": "近12月營收合計年增率"},
                    {"uae100106_cp": "存貨季增率"},
                    {"uae100108_cp": "短期存銷比趨勢"},
                    {"uae100109_cp": "合約負債佔營收幾%"},
                    {"uae100107_cp": "季合約負債季增率"},
                ],
                "data": [{
                    "stock_code": "2330",
                    "stock_name": "台積電",
                    "ua80444_cp": "半導體",
                    "ua60261_cp": "2026/11/14",
                    "uae100105_cp": 31.2,
                    "uae100106_cp": 4.5,
                    "uae100108_cp": "下降",
                    "uae100109_cp": 3.8,
                    "uae100107_cp": 12.0,
                }],
            },
        }

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            state_f = tdp / "ua_state.json"
            log_f = tdp / "ua_access_log.csv"
            ua_dir = tdp / "ua_data"
            ext_dir = tdp / "extras"
            tab_dir = tdp / "tables"
            state_f.write_text(json.dumps({"login_ok": False}), encoding="utf-8")

            relogin_calls: list[tuple[str, str]] = []

            class _RecoveringBrowser(ua_sync.UABrowser):
                def __init__(self, headless: bool = True):
                    super().__init__(headless=headless)
                    self._logged_in = False
                    self.page = _MockLoginPage()

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    ua_sync.save_state(self.st)

                def open(self, url: str, purpose: str, wait_ms: int = 4000):
                    if not self._logged_in:
                        self.auth_failed = True
                        self.st["login_ok"] = False
                        self.page.url = "https://store.uanalyze.com.tw/login"
                        raise ua_sync.Blocked("登入已過期，請執行 --login 重新登入")
                    self.page.url = url
                    self.st["login_ok"] = True
                    if url == ua_sync.QUICK_SCREEN_PAGE:
                        return [{"url": "https://api.uanalyze.com.tw/EPSGrowthRankings", "status": 200, "body": eps_payload}]
                    if url == ua_sync.ORDER_VISIBILITY_PAGE:
                        return [{"url": "https://api.uanalyze.com.tw/OrderVisibilitySingleRankings", "status": 200, "body": ov_payload}]
                    return []

                def attempt_auto_relogin(self, username: str, password: str, **kw):
                    relogin_calls.append((username, password))
                    self._logged_in = True
                    self.auth_failed = False
                    self.st["login_ok"] = True
                    ua_sync._record_auto_relogin_attempt(self.st, now=kw.get("now"))
                    return True, "ok", "自動代填登入成功"

                def touch_store_sso(self, purpose: str, wait_ms: int = 2500) -> bool:
                    return True

                def pick_stock(self, code: str, want, **kw):
                    return {ua_sync.ANNUAL: {"data": {"stock_code": code, "stock_name": "台積電", "data": {}, "display": {}}}}

            with mock.patch.object(ua_sync, "STATE_F", state_f), \
                 mock.patch.object(ua_sync, "LOG_F", log_f), \
                 mock.patch.object(ua_sync, "UA_DIR", ua_dir), \
                 mock.patch.object(ua_sync, "load_ua_credentials", return_value=("kai@example.com", "Pwd#2026")), \
                 mock.patch.object(ua_sync, "UABrowser", _RecoveringBrowser):
                res = ua_sync.sync(
                    ["2330"],
                    log=lambda _m: None,
                    include_tables=True,
                    extras_dir=ext_dir,
                    tables_dir=tab_dir,
                    relogin_auto=True,
                )
            self.assertIsNone(res["error"])
            self.assertEqual(res["ok"], 1)
            self.assertEqual(res["tables"]["total_codes"], 1)
            self.assertEqual(len(relogin_calls), 1)


if __name__ == "__main__":
    unittest.main()
