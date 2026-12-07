"""維運修補（優分析走法 1+3、金控電子書 check2858、MOPS Schannel TLS）＋ S-UA-1 公開端點金絲雀 ＋ S-UA-2 交割單五級統計檢定離線測試。

100% 離線執行（:memory: 與暫存目錄，零網路請求、零觸碰 private/ 正式資料）。
涵蓋首輪跨家唯讀審查全數 P1（全入口拒載列／重複列 fail-closed、FIFO 拆單片段聚合為獨立出場決策）與 P2 回歸測試。
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import public_data as pd_mod  # noqa: E402
from holdings import (  # noqa: E402
    build,
    contract_canary,
    debate,
    local_server,
    notify,
    trade_review,
    ua_sync,
)
from holdings.store import Store  # noqa: E402


class TestMaintCanaryAndTradeVerdict(unittest.TestCase):
    def test_01_ua_notice_day6_warn_and_renewal_suppression(self) -> None:
        """走法 1＋P2-8：login_at 滿 6 天提前預告、第 8 天自動續期抑制，且支援含時區時間戳不拋 TypeError。"""
        with tempfile.TemporaryDirectory() as td:
            st_file = Path(td) / "ua_state.json"
            login_at = dt.datetime(2026, 12, 2, 14, 30, 9)
            st_file.write_text(
                json.dumps({"login_ok": True, "login_at": login_at.isoformat()}, ensure_ascii=False),
                encoding="utf-8",
            )
            # 第 3 天：無預告
            self.assertIsNone(build.ua_notice(now=login_at + dt.timedelta(days=3), state_path=st_file))

            # 第 6 天（剩餘 24 小時 <= 48 小時）：必出預告，且通過 notify 合規檢查
            msg_day6 = build.ua_notice(now=login_at + dt.timedelta(days=6), state_path=st_file)
            self.assertIsNotNone(msg_day6)
            self.assertIn("2026-12-09 14:30", msg_day6)
            self.assertIn("--login", msg_day6)
            tg_text = notify.format_message({"last_trading_day": "2026-12-08", "ua_notice": msg_day6})
            self.assertIsNotNone(tg_text)
            self.assertIn("2026-12-09 14:30", tg_text)
            debate.assert_clean_debate(tg_text)

            # 第 8 天尚未跑新同步（last_ok 仍在到期前）：提示已滿 7 天待續期或重登
            st_file.write_text(
                json.dumps({
                    "login_ok": True,
                    "login_at": login_at.isoformat(),
                    "last_ok": (login_at + dt.timedelta(days=6, hours=12)).isoformat(),
                }),
                encoding="utf-8",
            )
            msg_day8_unrenewed = build.ua_notice(now=login_at + dt.timedelta(days=7, hours=2), state_path=st_file)
            self.assertIsNotNone(msg_day8_unrenewed)
            self.assertIn("已滿 7 天", msg_day8_unrenewed)

            # 第 8 天凌晨走法 3 自動續期成功（last_ok > exp_dt）：回傳 None 不誤報
            st_file.write_text(
                json.dumps({
                    "login_ok": True,
                    "login_at": login_at.isoformat(),
                    "last_ok": (login_at + dt.timedelta(days=7, hours=12)).isoformat(),
                }),
                encoding="utf-8",
            )
            self.assertIsNone(build.ua_notice(now=login_at + dt.timedelta(days=7, hours=18), state_path=st_file))

            # P2-8：含時區（+08:00 與 Z）之 login_at / blocked_until / now 混用時安全轉換不拋 TypeError
            tz_tw = dt.timezone(dt.timedelta(hours=8))
            st_file.write_text(
                json.dumps({
                    "login_ok": True,
                    "login_at": "2026-12-02T14:30:09+08:00",
                    "blocked_until": "2026-12-01T00:00:00Z",
                }),
                encoding="utf-8",
            )
            msg_tz = build.ua_notice(now=dt.datetime(2026, 12, 8, 15, 0, tzinfo=tz_tw), state_path=st_file)
            self.assertIsNotNone(msg_tz)
            self.assertIn("滿 7 天到期", msg_tz)

    def test_02_ua_sync_real_browser_guards_and_store_keepalive_isolation(self) -> None:
        """走法 1+3 ＋ P2-1/P2-2/P2-7：驗證真實 UABrowser._after / touch_store_sso / pick_stock 與保活異常不丟棄整表。"""
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            state_f = tdp / "ua_state.json"
            log_f = tdp / "ua_access_log.csv"
            ua_dir = tdp / "ua_data"
            ext_dir = tdp / "extras"
            tab_dir = tdp / "tables"

            # ── 1. 真實 UABrowser 單元驗證（P2-7 + P2-2）：不覆蓋 UABrowser 方法，以假 page 驅動真實邏輯 ──
            class _FakeLocator:
                def __init__(self, fail_click: bool = False):
                    self.fail_click = fail_click
                    self.first = self

                def count(self) -> int:
                    return 0

                def is_visible(self) -> bool:
                    return False

                def click(self, timeout: int = 10000) -> None:
                    if self.fail_click:
                        raise TimeoutError("click timeout on login redirect")

            class _FakePage:
                def __init__(self, nav_map: dict[str, tuple[str, str]], *, fail_box_click: bool = False):
                    self.nav_map = nav_map
                    self.url = ""
                    self._html = "<html><body>OK</body></html>"
                    self.fail_box_click = fail_box_click

                def goto(self, url: str, **kw) -> None:
                    dest_url, html = self.nav_map.get(url, (url, "<html><body>OK</body></html>"))
                    self.url = dest_url
                    self._html = html

                def wait_for_load_state(self, *a, **kw) -> None:
                    return None

                def wait_for_timeout(self, *a, **kw) -> None:
                    return None

                def content(self) -> str:
                    return self._html

                def locator(self, sel: str, **kw) -> _FakeLocator:
                    return _FakeLocator(fail_click=(self.fail_box_click and sel == "#stock-container-input"))

            with mock.patch.object(ua_sync, "STATE_F", state_f), \
                 mock.patch.object(ua_sync, "LOG_F", log_f), \
                 mock.patch.object(ua_sync, "GAP_SECONDS", (0.0, 0.0)):
                # (a) 真實 UABrowser.open 被重導向至 store.uanalyze.com.tw/login -> 設 auth_failed=True, login_ok=False 並拋 Blocked
                state_f.write_text(json.dumps({"login_ok": True, "login_at": "2026-11-20T10:00:00"}), encoding="utf-8")
                b_real = ua_sync.UABrowser(headless=True)
                b_real.page = _FakePage({
                    ua_sync.QUICK_SCREEN_PAGE: ("https://store.uanalyze.com.tw/login?redirect=pro", "<html>登入</html>"),
                    ua_sync.STORE_HOME: ("https://store.uanalyze.com.tw/", "<html><script src='recaptcha.js'></script></html>"),
                })
                with self.assertRaises(ua_sync.Blocked):
                    b_real.open(ua_sync.QUICK_SCREEN_PAGE, "測試過期導向")
                self.assertTrue(b_real.auth_failed)
                self.assertIs(b_real.st["login_ok"], False)

                # 即使接著呼叫 _after 且停在 store. 公開頁，也絕不可把 login_ok 改回 True
                b_real.page.url = "https://store.uanalyze.com.tw/"
                b_real.page._html = "<html>store home</html>"
                b_real._after("store check")
                self.assertIs(b_real.st["login_ok"], False)

                # (b) P2-2：真實 UABrowser.touch_store_sso 遇商城載入 recaptcha script 絕不誤觸 24 小時封鎖
                b_sso = ua_sync.UABrowser(headless=True)
                b_sso.page = _FakePage({
                    ua_sync.STORE_HOME: (
                        "https://store.uanalyze.com.tw/",
                        "<html><head><script src='https://www.google.com/recaptcha/api.js'></script></head><body>商城</body></html>",
                    ),
                })
                sso_ok = b_sso.touch_store_sso("測試商城 recaptcha SDK 不誤封鎖")
                self.assertTrue(sso_ok)
                self.assertNotIn("blocked_until", b_sso.st)

                # (c) 真實 UABrowser.pick_stock 在搜尋框點擊失敗且已跳轉 /login 時，設 login_ok=False 並拋 Blocked
                b_pick = ua_sync.UABrowser(headless=True)
                b_pick.st["login_ok"] = True
                b_pick.page = _FakePage({}, fail_box_click=True)
                b_pick.page.url = "https://store.uanalyze.com.tw/login"
                with self.assertRaises(ua_sync.Blocked):
                    b_pick.pick_stock("2330", (ua_sync.ANNUAL,))
                self.assertTrue(b_pick.auth_failed)
                self.assertIs(b_pick.st["login_ok"], False)

            # ── 2. 情境 A：sync(include_tables=True) 過期輪嚴格 <= 1 個頁面動作即停 ──
            if log_f.exists():
                log_f.unlink()
            state_f.write_text(json.dumps({"login_ok": True, "login_at": "2026-11-21T13:48:00"}), encoding="utf-8")

            class _ExpiredCtxBrowser(ua_sync.UABrowser):
                def __enter__(self):
                    self.page = _FakePage({
                        ua_sync.QUICK_SCREEN_PAGE: ("https://store.uanalyze.com.tw/login", "<html>login</html>"),
                    })
                    return self

                def __exit__(self, *exc):
                    ua_sync.save_state(self.st)

            with mock.patch.object(ua_sync, "STATE_F", state_f), \
                 mock.patch.object(ua_sync, "LOG_F", log_f), \
                 mock.patch.object(ua_sync, "UA_DIR", ua_dir), \
                 mock.patch.object(ua_sync, "GAP_SECONDS", (0.0, 0.0)), \
                 mock.patch.object(ua_sync, "UABrowser", _ExpiredCtxBrowser):
                res_exp = ua_sync.sync(["2330", "3017"], log=lambda *_: None, include_tables=True, extras_dir=ext_dir, tables_dir=tab_dir)
                saved_exp = json.loads(state_f.read_text(encoding="utf-8"))
                log_rows = [ln for ln in log_f.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(log_rows) - 1, 1)
                self.assertEqual(saved_exp["pages"], 1)
                self.assertIs(saved_exp["login_ok"], False)
                self.assertIn("登入已過期", res_exp["error"])

            # ── 3. 情境 B & C（含 P2-1）：正常輪順序正確，且若 touch_store_sso 失敗絕不丟棄已擷取之 2 張整表 ──
            eps_mock_payload = {
                "status": "OK",
                "data": {
                    "column_title": [{"stock_title": "名稱"}, {"ua80444_cp": "細產業分類"}, {"uae100205_cp": "2026EPS增長率(估)"}],
                    "data": [{"stock_code": "2330", "stock_name": "台積電", "ua80444_cp": "半導體", "uae100205_cp": 25.0}],
                },
            }
            ov_mock_payload = {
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

            for fail_store in (False, True):
                log_f.unlink(missing_ok=True)
                for old_f in tab_dir.glob("*.json"):
                    old_f.unlink()
                state_f.write_text(json.dumps({"login_ok": True, "login_at": "2026-12-02T14:30:09"}), encoding="utf-8")
                pick_page_urls: list[str] = []
                opened_seq: list[str] = []

                class _ValidBrowser:
                    def __init__(self, headless: bool = True):
                        self.st = ua_sync.load_state()
                        self.auth_failed = False
                        self.cur_url = ""

                    def __enter__(self):
                        return self

                    def __exit__(self, *exc):
                        ua_sync.save_state(self.st)

                    def open(self, url: str, purpose: str, wait_ms: int = 4000):
                        opened_seq.append(url)
                        self.cur_url = url
                        ua_sync.count_page(self.st, dt.datetime(2026, 12, 3, 2, 30))
                        if url.startswith("https://pro."):
                            self.st["login_ok"] = True
                            self.st["last_ok"] = "2026-12-03T02:31:00"
                        if url == ua_sync.QUICK_SCREEN_PAGE:
                            return [{"url": "https://api.uanalyze.com.tw/EPSGrowthRankings", "status": 200, "body": eps_mock_payload}]
                        if url == ua_sync.ORDER_VISIBILITY_PAGE:
                            return [{"url": "https://api.uanalyze.com.tw/OrderVisibilitySingleRankings", "status": 200, "body": ov_mock_payload}]
                        return []

                    def touch_store_sso(self, purpose: str, wait_ms: int = 2500) -> bool:
                        opened_seq.append(ua_sync.STORE_HOME)
                        self.cur_url = ua_sync.STORE_HOME
                        ua_sync.count_page(self.st, dt.datetime(2026, 12, 3, 2, 30))
                        if fail_store:
                            raise TimeoutError("simulated store timeout")
                        return True

                    def pick_stock(self, code: str, want, **kw):
                        pick_page_urls.append(self.cur_url)
                        return {
                            ua_sync.ANNUAL: {"data": {"stock_code": code, "stock_name": "台積電", "data": {}, "display": {}}},
                        }

                with mock.patch.object(ua_sync, "STATE_F", state_f), \
                     mock.patch.object(ua_sync, "LOG_F", log_f), \
                     mock.patch.object(ua_sync, "UA_DIR", ua_dir), \
                     mock.patch.object(ua_sync, "UABrowser", _ValidBrowser):
                    res_ok = ua_sync.sync(["2330"], log=lambda *_: None, include_tables=True, extras_dir=ext_dir, tables_dir=tab_dir)
                    self.assertIsNone(res_ok["error"])
                    self.assertEqual(res_ok["tables"]["total_codes"], 1)
                    self.assertIsNone(res_ok["tables"]["error"])
                    self.assertTrue(any(tab_dir.glob("*.json")), "2 張整表必須已成功落盤")
                    if fail_store:
                        self.assertIn("TimeoutError", res_ok["tables"].get("store_touch_warning", ""))
                    self.assertEqual(
                        opened_seq,
                        [ua_sync.QUICK_SCREEN_PAGE, ua_sync.ORDER_VISIBILITY_PAGE, ua_sync.STORE_HOME, ua_sync.CONSENSUS_PAGE],
                    )
                    self.assertEqual(pick_page_urls, [ua_sync.CONSENSUS_PAGE])

                    if fail_store:
                        # 同步驗證單獨 --tables-only 路徑遇 store 保活逾時亦不丟棄 2 張整表
                        for old_f in tab_dir.glob("*.json"):
                            old_f.unlink()
                        t_only = ua_sync.sync_market_tables(browser=None, log=lambda *_: None, tables_dir=tab_dir)
                        self.assertIsNone(t_only["error"])
                        self.assertEqual(t_only["total_codes"], 1)
                        self.assertIn("TimeoutError", t_only.get("store_touch_warning", ""))
                        self.assertTrue(any(tab_dir.glob("*.json")))

    def test_03_financial_holding_ebook_check2858_mops_tls_isolation_and_schannel(self) -> None:
        """維運修補＋P2-5：金控 check2858=Y、MOPS 專屬 TLS context 隔離 OP_LEGACY_SERVER_CONNECT 與 curl 錯誤碼映射。"""
        # P2-5：確認共用 ctx 未開 OP_LEGACY_SERVER_CONNECT，僅 _mops_ctx 開啟且按主機精確分流
        leg_flag = getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0)
        if leg_flag:
            h_tls = pd_mod.PublicHttp()
            self.assertEqual(h_tls.ctx.options & leg_flag, 0)
            self.assertNotEqual(h_tls._mops_ctx.options & leg_flag, 0)

        seen_ctxs: list[tuple[str, object]] = []

        class _DummyResp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self) -> bytes:
                return b"OK"

        def _fake_urlopen(req, context=None, timeout=30):
            seen_ctxs.append((req.host, context))
            return _DummyResp()

        with tempfile.TemporaryDirectory() as td_c:
            h_route = pd_mod.PublicHttp(cache_dir=Path(td_c), opener=_fake_urlopen)
            with mock.patch.object(h_route, "_throttle", lambda *_: None):
                h_route.fetch("https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date=20261101&response=json", store_cache=False)
                h_route.fetch("https://mopsov.twse.com.tw/mops/web/ajax_t100sb02_1", data={"step": 1}, store_cache=False)
            self.assertIs(seen_ctxs[0][1], h_route.ctx)
            self.assertIs(seen_ctxs[1][1], h_route._mops_ctx)

        table_html = (
            "<table><tr><th>證券代號</th><th>資料年度</th><th>資料類型</th><th>資料細節說明</th><th>上傳日期</th></tr>"
            "<tr><td>{code}</td><td>114 年 第三季</td><td>財務報告書</td><td>IFRSs合併財報</td><td>114/11/21 15:00:00</td></tr></table>"
        )
        menu_html = (
            "<form action='/server-java/t57sb01'><input type='hidden' name='check2858' value='Y'>"
            "<table><tr><th>公司代號</th><th>公司名稱</th></tr><tr><td>2905</td><td>三商</td></tr></table></form>"
        )

        class _MockEbookHttp:
            def __init__(self):
                self.urls: list[str] = []
                self.invalidated: list[str] = []

            def fetch(self, url: str, ttl=None):
                self.urls.append(url)
                code_m = re.search(r"co_id=(\d+)", url)
                code = code_m.group(1) if code_m else "2330"
                if code in ("2885", "5880", "2905") and "check2858=Y" not in url:
                    return menu_html.encode("big5"), {"url": url}
                return table_html.format(code=code).encode("big5"), {"url": url}

            def invalidate(self, url: str):
                self.invalidated.append(url)

        mh = _MockEbookHttp()
        pd_inst = pd_mod.PublicData(http=mh)

        r_2885, _ = pd_inst.stock_ebook_filing_dates("2885", 114)
        self.assertEqual(len(r_2885), 1)
        self.assertEqual(r_2885[0]["filed_date"], "2025-11-21")
        self.assertEqual(len(mh.urls), 1)
        self.assertIn("check2858=Y", mh.urls[0])

        mh.urls.clear()
        r_5880, _ = pd_inst.stock_ebook_filing_dates("5880", 114)
        self.assertEqual(len(r_5880), 1)
        self.assertEqual(len(mh.urls), 1)
        self.assertIn("check2858=Y", mh.urls[0])

        mh.urls.clear()
        r_2330, _ = pd_inst.stock_ebook_filing_dates("2330", 114)
        self.assertEqual(len(r_2330), 1)
        self.assertEqual(len(mh.urls), 1)
        self.assertNotIn("check2858", mh.urls[0])

        mh.urls.clear()
        r_2905, _ = pd_inst.stock_ebook_filing_dates("2905", 114)
        self.assertEqual(len(r_2905), 1)
        self.assertEqual(len(mh.urls), 2)
        self.assertEqual(len(mh.invalidated), 1)
        self.assertIn("check2858=Y", mh.urls[1])

        with mock.patch("public_data.shutil.which", return_value="C:/Windows/System32/curl.exe"):
            with mock.patch("public_data.subprocess.run") as m_run:
                m_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=b"<html>OK</html>\n__UA_HTTP_STATUS__:200", stderr=b""
                )
                out = pd_mod.PublicHttp._schannel_curl_read("https://mopsov.twse.com.tw/mops/web/ajax_t100sb02_1", b"step=1")
                self.assertEqual(out, b"<html>OK</html>")

                m_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=b"Service Unavailable\n__UA_HTTP_STATUS__:503", stderr=b""
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_503:
                    pd_mod.PublicHttp._schannel_curl_read("https://mopsov.twse.com.tw/mops/web/ajax_t100sb02_1", None)
                self.assertEqual(ctx_503.exception.code, 503)
                ctx_503.exception.close()

                m_run.return_value = subprocess.CompletedProcess(
                    args=[], returncode=56, stdout=b"\n__UA_HTTP_STATUS__:000", stderr=b"Recv failure: Connection was reset"
                )
                with self.assertRaises(ConnectionResetError):
                    pd_mod.PublicHttp._schannel_curl_read("https://mopsov.twse.com.tw/mops/web/ajax_t100sb02_1", None)

    def test_04_contract_canary_positive_mutation_and_live_spec_alignment(self) -> None:
        """S-UA-1＋P2-6：公開端點金絲雀 12 組離線自檢、防假綠燈，以及 run_live_canary 12 組生產真實網址對齊驗證。"""
        rep = contract_canary.run_offline_canary()
        self.assertTrue(rep["ok"], rep["failures"])
        self.assertEqual(rep["passed"], 12)

        orig = contract_canary.OFFLINE_FIXTURES["twse_fmtqik"]
        with mock.patch.dict(contract_canary.OFFLINE_FIXTURES, {"twse_fmtqik": (orig[0], orig[1], orig[1])}):
            bad_rep = contract_canary.run_offline_canary(only={"twse_fmtqik"})
            self.assertFalse(bad_rep["ok"])
            self.assertTrue(any("未被攔截" in f for f in bad_rep["failures"]))

        # P2-6：以假 PublicHttp 驗證 run_live_canary 涵蓋全部 12 組且網址與生產端點一致（不連外網）
        seen_live_urls: list[str] = []

        class _FakeLiveHttp:
            def fetch(self, url: str, data=None, **kw):
                seen_live_urls.append(url)
                if "FMTQIK" in url:
                    return contract_canary.OFFLINE_FIXTURES["twse_fmtqik"][1], {"url": url}
                if "/afterTrading/dailyQuotes" in url:
                    return contract_canary.OFFLINE_FIXTURES["tpex_quotes"][1], {"url": url}
                if "t57sb01" in url:
                    return contract_canary.OFFLINE_FIXTURES["mops_ebook_filing"][1], {"url": url}
                if "ajax_t100sb02_1" in url:
                    return contract_canary.OFFLINE_FIXTURES["mops_conference"][1], {"url": url}
                if "TDCC" in url or "opendata.tdcc" in url:
                    return contract_canary.OFFLINE_FIXTURES["tdcc_csv"][1], {"url": url}
                if "WeightingData" in url:
                    return contract_canary.OFFLINE_FIXTURES["nasdaq_index"][1], {"url": url}
                if "master.gz" in url:
                    return gzip.compress(contract_canary.OFFLINE_FIXTURES["sec_edgar_master"][1]), {"url": url}
                if "DailyMarketReportOpt" in url:
                    return contract_canary.OFFLINE_FIXTURES["taifex_opt_daily"][1], {"url": url}
                if "log2data" in url:
                    return contract_canary.OFFLINE_FIXTURES["taifex_twvix"][1], {"url": url}
                if "BFI82U" in url:
                    return contract_canary.OFFLINE_FIXTURES["twse_bfi82u"][1], {"url": url}
                if "/announcement/punish" in url:
                    return contract_canary.OFFLINE_FIXTURES["twse_punish"][1], {"url": url}
                if "tpex_disposal_information" in url:
                    return contract_canary.OFFLINE_FIXTURES["tpex_disposal"][1], {"url": url}
                raise AssertionError(f"未知的 live canary URL: {url}")

        live_rep = contract_canary.run_live_canary(http=_FakeLiveHttp(), today=dt.date(2026, 12, 2))
        self.assertTrue(live_rep["ok"], live_rep["failures"])
        self.assertEqual(live_rep["total"], 12)
        self.assertEqual(live_rep["passed"], 12)
        self.assertTrue(any("/afterTrading/dailyQuotes" in u for u in seen_live_urls))
        ebook_urls = [u for u in seen_live_urls if "t57sb01" in u]
        self.assertEqual(len(ebook_urls), 1)
        self.assertNotIn("check2858=Y", ebook_urls[0])

        code_api, payload_api = local_server.dispatch_api_request("GET", "/api/contract_canary")
        self.assertEqual(code_api, 200)
        self.assertTrue(payload_api["canary"]["ok"])

    def test_05_trade_review_five_verdicts_and_end_to_end_fail_closed_gates(self) -> None:
        """S-UA-2＋P1-1/P1-2/P2-3/P2-4/P2-8：五級裁決、全入口壞列／重複列 fail-closed、FIFO 拆單聚合與 KOL 驗算。"""
        self.assertAlmostEqual(trade_review._student_t_sf(2.228139, 10), 0.025, delta=1e-4)

        def _make_lot(idx: int, pnl: float, *, code: str = "2330", exit_date: str | None = None, currency: str | None = None) -> dict:
            d = (dt.date(2025, 1, 2) + dt.timedelta(days=idx * 2)).isoformat() if exit_date is None else exit_date
            lot = {
                "code": code,
                "entry_date": "2025-01-01",
                "exit_date": d,
                "holding_days": 5,
                "shares": 1000.0,
                "entry_price": 100.0,
                "exit_price": 100.0 + pnl / 1000.0,
                "net_pnl_twd": pnl,
            }
            if currency is not None:
                lot["currency"] = currency
            return lot

        # 等級 1：樣本不足（< 30 筆）；負期望時 required_trades 必須為 None
        v_insuff_neg = trade_review.evaluate_trade_edge([_make_lot(i, -500.0) for i in range(12)], n_bootstrap=1000)
        self.assertEqual(v_insuff_neg["level"], "insufficient")
        self.assertIsNone(v_insuff_neg["required_trades"])

        # 等級 2：負期望賭博結構（>= 30 筆且平均損益 < 0）
        v_gamble = trade_review.evaluate_trade_edge(
            [_make_lot(i, 800.0 if i % 4 == 0 else -600.0) for i in range(36)], n_bootstrap=1000
        )
        self.assertEqual(v_gamble["level"], "gambling")

        # 等級 3：疑似運氣（>= 30 筆，微幅正平均但高波動未過雙重 p < 0.05）
        v_luck = trade_review.evaluate_trade_edge(
            [_make_lot(i, 1100.0 if i % 2 == 0 else -1000.0) for i in range(36)], n_bootstrap=1500
        )
        self.assertEqual(v_luck["level"], "luck_suspected")
        self.assertFalse(v_luck["significance"]["is_significant"])

        # 雙重檢定保護：單筆極端離群值讓 t < 0.05，但置中 Bootstrap p >= 0.05 -> luck_suspected
        lots_skew_outlier = [_make_lot(i, 1200.0) for i in range(29)] + [_make_lot(29, 50_000.0)]
        v_skew = trade_review.evaluate_trade_edge(lots_skew_outlier, n_bootstrap=2000)
        self.assertLess(v_skew["significance"]["p_value_t"], 0.05)
        self.assertGreaterEqual(v_skew["significance"]["p_value_bootstrap"], 0.05)
        self.assertEqual(v_skew["level"], "luck_suspected")

        # 等級 4：脆弱優勢（全樣本雙重顯著，但後段樣本外翻負觸發 oos_not_persisted）
        lots_fragile = [_make_lot(i, 3500.0) for i in range(28)] + [_make_lot(28 + j, -400.0) for j in range(12)]
        v_fragile = trade_review.evaluate_trade_edge(lots_fragile, n_bootstrap=2000)
        self.assertTrue(v_fragile["significance"]["is_significant"])
        self.assertEqual(v_fragile["level"], "fragile_edge")
        self.assertTrue(any(f["code"] == "oos_not_persisted" for f in v_fragile["red_flags"]))

        # 等級 5：具統計顯著正期望（40 筆穩定正期望、前後兩段各 >= 10 筆皆顯著且後段衰減 < 50%）
        lots_edge = [_make_lot(i, 2500.0 if i % 5 != 0 else -600.0) for i in range(40)]
        v_edge = trade_review.evaluate_trade_edge(lots_edge, n_bootstrap=2000)
        self.assertEqual(v_edge["level"], "statistical_edge")
        self.assertTrue(v_edge["significance"]["is_significant"])
        self.assertTrue(v_edge["out_of_sample"]["available"])
        self.assertTrue(v_edge["out_of_sample"]["edge_persisted"])
        self.assertLess(v_edge["out_of_sample"]["degradation"], 0.5)

        # Fail-closed 閘門：缺出場時間、混用時區、混幣別
        lots_missing_t = [_make_lot(i, 2000.0, exit_date="" if i == 5 else None) for i in range(32)]
        self.assertFalse(trade_review.evaluate_trade_edge(lots_missing_t, n_bootstrap=1000)["integrity_ok"])

        lots_mixed_tz = [_make_lot(i, 2000.0, exit_date="2025-05-01T13:30:00+08:00" if i == 0 else "2025-05-02T13:30:00") for i in range(32)]
        self.assertFalse(trade_review.evaluate_trade_edge(lots_mixed_tz, n_bootstrap=1000)["integrity_ok"])

        lots_mixed_ccy = [_make_lot(i, 2000.0, currency="USD" if i == 3 else "TWD") for i in range(32)]
        self.assertFalse(trade_review.evaluate_trade_edge(lots_mixed_ccy, n_bootstrap=1000)["integrity_ok"])

        # P2-3：32 檔不同標的於同一日平倉且全樣本雙重顯著 -> OOS 不可用，裁決必須降為 fragile_edge 不可拿 statistical_edge
        lots_same_day_32codes = [_make_lot(i, 2500.0, code=f"{2301 + i}", exit_date="2025-06-01") for i in range(32)]
        v_same_day = trade_review.evaluate_trade_edge(lots_same_day_32codes, n_bootstrap=1500)
        self.assertTrue(v_same_day["significance"]["is_significant"])
        self.assertFalse(v_same_day["out_of_sample"]["available"])
        self.assertEqual(v_same_day["level"], "fragile_edge")
        self.assertTrue(any(f["code"] == "oos_unavailable" for f in v_same_day["red_flags"]))

        spanning = [_make_lot(i, 2000.0, exit_date=f"2025-01-{i + 1:02d}") for i in range(20)]
        self.assertTrue(trade_review.holdout_validate_closed_lots(spanning)["available"])
        spanning[-1]["decision_id"] = "cross-day"
        spanning.append(dict(spanning[-1], exit_date="2025-01-01"))
        self.assertFalse(trade_review.holdout_validate_closed_lots(spanning)["available"])

        # P2-4：純日期與無時區時間混用時，同一日曆日（2025-01-20）絕不可拆跨前後兩段
        lots_mixed_intraday = (
            [_make_lot(i, 2000.0, code=f"{1101 + i}", exit_date=f"2025-01-{i + 1:02d}") for i in range(19)]
            + [_make_lot(19, 2000.0, code="2330", exit_date="2025-01-20")]
            + [_make_lot(20, 2000.0, code="2317", exit_date="2025-01-20T13:30:00")]
            + [_make_lot(21 + j, 2000.0, code=f"{3001 + j}", exit_date=f"2025-02-{j + 1:02d}") for j in range(12)]
        )
        oos_mixed_day = trade_review.holdout_validate_closed_lots(lots_mixed_intraday, n_bootstrap=1000)
        self.assertTrue(oos_mixed_day["available"])
        self.assertNotEqual(str(oos_mixed_day["split_boundary_after"])[:10], str(oos_mixed_day["split_boundary_before"])[:10])

        # ── P1-1 端到端回歸：66 列 CSV 含 1 列損毀賣出（單價 '--'），全部正式入口必攔截 integrity_ok=False ──
        csv_lines = ["成交日期,股票代號,買賣別,成交股數,成交單價,手續費,交易稅,成交序號"]
        base_d = dt.date(2025, 1, 2)
        for i in range(32):
            b_d = (base_d + dt.timedelta(days=i * 3)).isoformat()
            s_d = (base_d + dt.timedelta(days=i * 3 + 1)).isoformat()
            csv_lines.append(f"{b_d},2330,買進,1000,100,85,0,B{i:03d}")
            csv_lines.append(f"{s_d},2330,賣出,1000,104,88,312,S{i:03d}")
        # 第 65、66 列：1 組鴻海買進 + 1 列單價損毀 '--' 的賣出列
        csv_lines.append("2025-11-01,2317,買進,1000,200,170,0,B999")
        csv_lines.append("2025-11-05,2317,賣出,1000,--,170,500,S999")
        corrupt_csv = "\n".join(csv_lines) + "\n"

        with tempfile.TemporaryDirectory() as td_tr:
            tdp_tr = Path(td_tr)
            db_tr = tdp_tr / "isolated_tr.db"
            st_mem = Store(db_tr)
            try:
                # 入口 1：parse_broker_csv_text -> analyze_trade_records
                parsed_corrupt = trade_review.parse_broker_csv_text(corrupt_csv)
                self.assertEqual(parsed_corrupt.rejected_rows, 1)
                rev_direct = trade_review.analyze_trade_records(parsed_corrupt, store=st_mem, ledger_path=None, n_bootstrap=1000)
                self.assertFalse(rev_direct["statistical_verdict"]["integrity_ok"])
                self.assertEqual(rev_direct["summary"]["verdict_level"], "insufficient")
                self.assertEqual(rev_direct["period"]["rejected_rows"], 1)

                # 入口 2：review_csv_files（含單檔精確重複列與跨檔重疊區間去重區分）
                corrupt_f = tdp_tr / "corrupt.csv"
                corrupt_f.write_text(corrupt_csv, encoding="utf-8")
                rev_file = trade_review.review_csv_files([corrupt_f], store=st_mem, ledger_path=None)
                self.assertFalse(rev_file["statistical_verdict"]["integrity_ok"])
                self.assertEqual(rev_file["summary"]["verdict_level"], "insufficient")

                # 同委託分三筆等量成交，原始匯入與多檔匯入都要保留 3,000 股。
                split_csv = "成交日期,股票代號,買賣別,成交股數,成交單價,委託書號\n" + (
                    "2026/01/05,2330,買進,1000,600,A001\n" * 3
                ) + "2026/02/05,2330,賣出,3000,650,B001\n"
                fills, stats = trade_review.parse_broker_csv_with_stats(split_csv)
                self.assertEqual(stats["duplicate_rows"], 0)
                self.assertEqual(sum(r["shares"] for r in fills if r["side"] == "BUY"), 3000)
                split_file = tdp_tr / "split.csv"
                split_file.write_text(split_csv, encoding="utf-8")
                split_review = trade_review.review_csv_files([split_file, split_file], store=st_mem, ledger_path=None)
                self.assertEqual(split_review["period"]["cross_file_deduped_rows"], 4)
                self.assertEqual(sum(r["shares"] for r in split_review["closed_lots"]), 3000)
                mixed_file = tdp_tr / "different_format.csv"
                mixed_file.write_text(split_csv.replace("委託書號", "備註"), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "識別欄位不一致"):
                    trade_review.review_csv_files([split_file, mixed_file], store=st_mem, ledger_path=None)

                # 單檔同成交序號精確重複會阻擋統計裁決。
                clean_lines = csv_lines[:-2]
                dup_same_file = "\n".join(clean_lines + [clean_lines[-1]]) + "\n"
                dup_f = tdp_tr / "dup_in_single.csv"
                dup_f.write_text(dup_same_file, encoding="utf-8")
                rev_dup = trade_review.review_csv_files([dup_f], store=st_mem, ledger_path=None)
                self.assertEqual(rev_dup["period"]["duplicate_rows"], 1)
                self.assertFalse(rev_dup["statistical_verdict"]["integrity_ok"])

                # 跨檔重疊月份匯入（兩個乾淨檔案重疊中間區段）-> cross_file_deduped_rows > 0 且 integrity_ok=True！
                f_part1 = tdp_tr / "h1.csv"
                f_part2 = tdp_tr / "h2.csv"
                f_part1.write_text("\n".join([clean_lines[0]] + clean_lines[1:45]) + "\n", encoding="utf-8")
                f_part2.write_text("\n".join([clean_lines[0]] + clean_lines[25:]) + "\n", encoding="utf-8")
                rev_overlap = trade_review.review_csv_files([f_part1, f_part2], store=st_mem, ledger_path=None)
                self.assertEqual(rev_overlap["period"]["duplicate_rows"], 0)
                self.assertGreater(rev_overlap["period"]["cross_file_deduped_rows"], 0)
                self.assertTrue(rev_overlap["statistical_verdict"]["integrity_ok"])
                self.assertEqual(rev_overlap["summary"]["verdict_level"], "statistical_edge")

                # 入口 3：local_server POST /api/trade_review
                code_ls_c, pay_ls_c = local_server.dispatch_api_request(
                    "POST",
                    "/api/trade_review",
                    json.dumps({"csv_text": corrupt_csv}).encode("utf-8"),
                    db_path=db_tr,
                    ledger_path=tdp_tr / "no_ledger.json",
                )
                self.assertEqual(code_ls_c, 200)
                self.assertFalse(pay_ls_c["review"]["statistical_verdict"]["integrity_ok"])
                self.assertEqual(pay_ls_c["review"]["summary"]["verdict_level"], "insufficient")
            finally:
                st_mem.db.close()

            # 入口 4 & 5：bridge.py（csv_text 與 csv_path）與 trade_review CLI
            env_iso = {**os.environ, "UANALYZE_DB_PATH": str(db_tr)}
            for br_args in ({"csv_text": corrupt_csv}, {"csv_path": str(corrupt_f)}):
                p_b = subprocess.run(
                    [sys.executable, "-X", "utf8", str(HERE / "bridge.py")],
                    input=json.dumps({"tool": "uanalyze_trade_review", "args": br_args}),
                    capture_output=True, text=True, encoding="utf-8", env=env_iso, check=False,
                )
                self.assertEqual(p_b.returncode, 0, p_b.stderr)
                bj = json.loads(p_b.stdout)
                self.assertFalse(bj["statistical_verdict"]["integrity_ok"])
                self.assertEqual(bj["summary"]["verdict_level"], "insufficient")

            p_cli = subprocess.run(
                [sys.executable, "-X", "utf8", "-m", "holdings.trade_review", str(corrupt_f)],
                cwd=str(HERE), capture_output=True, text=True, encoding="utf-8", env=env_iso, check=False,
            )
            self.assertEqual(p_cli.returncode, 0, p_cli.stderr)
            cli_j = json.loads(p_cli.stdout)
            self.assertFalse(cli_j["statistical_verdict"]["integrity_ok"])

            # ── P1-2 端到端回歸：3 次真實賣出出場，每次賣出前分 12 筆買進（共 36 筆 FIFO 片段），絕不可灌水為 statistical_edge ──
            frag_lines = ["成交日期,股票代號,買賣別,成交股數,成交單價,手續費,交易稅"]
            for round_idx in range(3):
                b_day = (dt.date(2025, 2, 1) + dt.timedelta(days=round_idx * 30)).isoformat()
                s_day = (dt.date(2025, 2, 10) + dt.timedelta(days=round_idx * 30)).isoformat()
                for k in range(12):
                    frag_lines.append(f"{b_day},2330,買進,1000,{100.0 + k * 0.5:.1f},85,0")
                frag_lines.append(f"{s_day},2330,賣出,12000,112.0,1000,4032")
            frag_csv = "\n".join(frag_lines) + "\n"
            st_frag = Store(":memory:")
            try:
                rev_frag = trade_review.analyze_trade_records(
                    trade_review.parse_broker_csv_text(frag_csv), store=st_frag, ledger_path=None, n_bootstrap=1000
                )
                sv_frag = rev_frag["statistical_verdict"]
                self.assertEqual(sv_frag["raw_closed_lots_count"], 36)
                self.assertEqual(sv_frag["independent_exits_count"], 3)
                self.assertEqual(sv_frag["aggregated_fragments"], 33)
                self.assertEqual(sv_frag["level"], "insufficient")
            finally:
                st_frag.db.close()

            # KOL 高勝率宣稱驗算（含 P2-8 浮點數 27.0 與字串 "0.9259" 型別相容）
            kol_92 = trade_review.verify_kol_claim(claimed_win_rate="0.9259", claimed_trades=27.0, n_candidates_pool=10000)
            self.assertIsNotNone(kol_92["luck_prob_win_rate"])
            self.assertGreater(kol_92["luck_prob_win_rate"], 0.0)
            kol_big = trade_review.verify_kol_claim(claimed_win_rate=0.90, claimed_trades=10000)
            self.assertEqual(kol_big["luck_prob_win_rate"], 0.0)
            kol_contra = trade_review.verify_kol_claim(claimed_win_rate=0.70, payoff_ratio=0.30, claimed_trades=50)
            self.assertEqual(kol_contra["verdict"], "internally_contradictory")

            code_tr, payload_tr = local_server.dispatch_api_request(
                "POST",
                "/api/trade_review",
                json.dumps({"verify_claim": {"claimed_win_rate": 0.9259, "claimed_trades": 27}}).encode("utf-8"),
                db_path=db_tr,
            )
            self.assertEqual(code_tr, 200)
            self.assertIn("claim_verification", payload_tr)

            p_br = subprocess.run(
                [sys.executable, "-X", "utf8", str(HERE / "bridge.py")],
                input=json.dumps({"tool": "uanalyze_trade_review", "args": {"verify_claim": {"claimed_win_rate": 0.9259, "claimed_trades": 27}}}),
                capture_output=True, text=True, encoding="utf-8", env=env_iso, check=False,
            )
            self.assertEqual(p_br.returncode, 0, p_br.stderr)
            br_json = json.loads(p_br.stdout)
            self.assertIn("luck_prob_win_rate", br_json)

        # 合規與零 LaTeX 稽核
        for mod_name in ("contract_canary.py", "trade_review.py"):
            src = (HERE / "holdings" / mod_name).read_text(encoding="utf-8")
            self.assertEqual([ph for ph in debate.BANNED_PHRASES if ph in src], [], f"{mod_name} 觸犯禁語")
            self.assertEqual([ph for ph in debate.SYCOPHANCY_PHRASES if ph in src], [], f"{mod_name} 觸犯討好禁語")
        dump_s = json.dumps({"edge": v_edge, "kol": kol_92}, ensure_ascii=False)
        debate.assert_clean_debate(dump_s)
        self.assertIsNone(re.search(r"\$[^$\n]+\$|\\frac|\\times|\\geq|\\leq", dump_s))

    def test_07_public_http_retries_transient_dns_gaierror(self) -> None:
        """週排程喚醒瞬間 DNS 暫時性失敗（socket.gaierror / Errno 11001）應依 retry_delays 退避重試後成功。"""
        calls = {"n": 0}

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self) -> bytes:
                return b"col1,col2\n1,2\n"

        def _flaky_opener(req, context=None, timeout=30):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed"))
            return _FakeResp()

        with tempfile.TemporaryDirectory() as td:
            http = pd_mod.PublicHttp(cache_dir=Path(td), opener=_flaky_opener)
            http.retry_delays = (0.01, 0.02)
            with mock.patch.object(http, "_throttle", return_value=None):
                raw, meta = http.fetch("https://opendata.tdcc.com.tw/getOD.ashx?id=1-5", store_cache=False)
            self.assertEqual(calls["n"], 2)
            self.assertIn(b"col1,col2", raw)
            self.assertFalse(meta["from_cache"])

            def _always_fail(req, context=None, timeout=30):
                raise urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed"))

            http2 = pd_mod.PublicHttp(cache_dir=Path(td), opener=_always_fail)
            http2.retry_delays = (0.01,)
            with mock.patch.object(http2, "_throttle", return_value=None), self.assertRaises(urllib.error.URLError):
                http2.fetch("https://opendata.tdcc.com.tw/getOD.ashx?id=1-5", store_cache=False)

    def test_08_cross_review_p1_p2_non_locked_regressions(self) -> None:
        """12-06 跨家唯讀審查非鎖檔修補回歸：試驗帳本跨程序鎖、減資待對帳隔離、Dossier 先檢後發佈、財報申報日無飢餓輪轉。"""
        from holdings import dossier, fundamentals, trial_ledger
        from holdings.quality_gate import ShallowReportError
        from test_dossier_and_quality_gate import _seed_rich_store

        # 1. P1（trial_ledger.py）：8 程序（含 4 個異構 TEMP/TMP/TMPDIR 環境）並行追加與併發 summarize_trials，鎖檔固定於帳本旁確保零斷鏈
        child_code = (
            "import os, sys\n"
            f"sys.path.insert(0, {str(HERE)!r})\n"
            "from holdings import trial_ledger as lg\n"
            "if sys.stdin.readline().strip() != 'go': raise RuntimeError('barrier')\n"
            "items = [(f'{sys.argv[2]}_{k}', {'x': k}) for k in range(10)]\n"
            "res = lg.record_trials_once(items, kind='test', path=sys.argv[1])\n"
            "s = lg.summarize_trials(kind='test', path=sys.argv[1])\n"
            "assert s['chain_ok'] is True, s\n"
            "print(res, flush=True)\n"
        )
        with tempfile.TemporaryDirectory() as td:
            ledger_f = Path(td) / "ledger.jsonl"
            alt_tmp = Path(td) / "alt_temp"
            alt_tmp.mkdir(parents=True, exist_ok=True)
            trial_ledger.record_trial(kind="test", strategy_id="seed", params={}, path=ledger_f)
            procs = []
            for idx, sid in enumerate(("A", "B", "C", "D", "E", "F", "G", "H")):
                env = dict(os.environ)
                if idx >= 4:
                    env["TEMP"] = str(alt_tmp)
                    env["TMP"] = str(alt_tmp)
                    env["TMPDIR"] = str(alt_tmp)
                procs.append(
                    subprocess.Popen(
                        [sys.executable, "-B", "-X", "utf8", "-c", child_code, str(ledger_f), sid],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        env=env,
                    )
                )
            outs = [p.communicate(input="go\n", timeout=20) for p in procs]
            self.assertTrue(all(p.returncode == 0 for p in procs), outs)
            entries, parse_errs = trial_ledger._read_entries(ledger_f)
            chain_errs = trial_ledger._verify_chain(entries)
            self.assertEqual(len(entries), 81)
            self.assertEqual(parse_errs + chain_errs, [])

        # 2. P1（trade_review.py）：彌補虧損減資後賣出，未調整價差與幽靈殘股須標待對帳，絕不灌水可靠損益／勝率／統計優勢
        st_cap = Store(":memory:")
        try:
            st_cap.upsert("crash_adj", [{"code": "9999", "date": "2026-01-05", "kind": "capred", "factor": 0.8}])
            st_cap.upsert("market_quotes", [{"code": "9999", "date": "2026-01-08", "market": "sii", "close": 125.0}])
            rev_cap = trade_review.analyze_trade_records(
                [
                    {"code": "9999", "side": "BUY", "shares": 100, "price": 100.0, "date": "2026-01-02", "fee": 0.0, "tax": 0.0},
                    {"code": "9999", "side": "SELL", "shares": 80, "price": 125.0, "date": "2026-01-07", "fee": 0.0, "tax": 0.0},
                ],
                st_cap,
                ledger_path=None,
                n_bootstrap=100,
            )
            lot0 = rev_cap["closed_lots"][0]
            self.assertTrue(lot0["reconciliation_required"])
            self.assertIsNone(lot0["net_pnl_twd"])
            self.assertEqual(lot0["est_total_ret_pct"], 0.0)
            self.assertEqual(rev_cap["summary"]["closed_lots_count"], 0)
            self.assertEqual(rev_cap["summary"]["unverified_capred_lots_count"], 1)
            self.assertEqual(rev_cap["summary"]["realized_net_pnl_twd"], 0.0)
            self.assertEqual(rev_cap["summary"]["win_rate_pct"], 0.0)
            self.assertEqual(rev_cap["summary"]["unrealized_pnl_twd"], 0.0)
            op0 = rev_cap["open_positions"][0]
            self.assertTrue(op0["reconciliation_required"])
            self.assertIsNone(op0["shares"])
            self.assertIsNone(op0["unrealized_pnl_twd"])
            self.assertEqual(rev_cap["statistical_verdict"]["level"], "insufficient")
            self.assertFalse(rev_cap["statistical_verdict"]["integrity_ok"])
        finally:
            st_cap.db.close()

        # 3. P1（dossier.py）：品質閘門拒絕時，既有正式報告與 HTML 儀表板必須 100% 完好存活不被覆寫
        with tempfile.TemporaryDirectory() as td_dos:
            td_p = Path(td_dos)
            report_f = td_p / "report.md"
            dash_d = td_p / "dash_out"
            dash_d.mkdir(parents=True, exist_ok=True)
            index_f = dash_d / "index.html"
            hub_f = dash_d / "hub.html"
            chart_f = dash_d / "chart_3017.html"
            report_f.write_text("LAST_KNOWN_GOOD_MD", encoding="utf-8")
            index_f.write_text("LAST_KNOWN_GOOD_INDEX", encoding="utf-8")
            hub_f.write_text("LAST_KNOWN_GOOD_HUB", encoding="utf-8")
            chart_f.write_text("LAST_KNOWN_GOOD_CHART", encoding="utf-8")
            src_store = _seed_rich_store()
            bad_gate = {"issues": [{"severity": "P0", "code": "TEST_GATE_FAILURE", "target": "portfolio", "message": "forced failure"}]}
            try:
                with (
                    mock.patch.object(dossier, "validate_portfolio_dossier", return_value=bad_gate),
                    self.assertRaises(ShallowReportError),
                ):
                    dossier.compile_portfolio_dossier(
                        csv_text="帳戶,名稱,類別,市價,均價,股數,損益,報酬率%\n測試,奇鋐,現股,630,500,2000,260000,26.0\n",
                        portfolio_name="review_gate",
                        top_n=1,
                        store=src_store,
                        include_ua=False,
                        render_html=True,
                        out_dir=dash_d,
                        report_out=report_f,
                    )
                self.assertEqual(report_f.read_text(encoding="utf-8"), "LAST_KNOWN_GOOD_MD")
                self.assertEqual(index_f.read_text(encoding="utf-8"), "LAST_KNOWN_GOOD_INDEX")
                self.assertEqual(hub_f.read_text(encoding="utf-8"), "LAST_KNOWN_GOOD_HUB")
                self.assertEqual(chart_f.read_text(encoding="utf-8"), "LAST_KNOWN_GOOD_CHART")

                with (
                    mock.patch.object(dossier, "validate_stock_dossier", return_value=bad_gate),
                    self.assertRaises(ShallowReportError),
                ):
                    dossier.compile_stock_dossier(
                        "3017",
                        store=src_store,
                        include_ua=False,
                        render_html=True,
                        out_dir=dash_d,
                    )
                self.assertEqual(chart_f.read_text(encoding="utf-8"), "LAST_KNOWN_GOOD_CHART")
            finally:
                src_store.db.close()

        # 4. P2（fundamentals.py）：7 天刷新期限低額度下公平輪轉，不讓後段代號永久飢餓
        class _DummyFilingPd:
            def __init__(self):
                self.success: list[tuple[str, int]] = []

            def stock_ebook_filing_dates(self, code: str, ry: int):
                self.success.append((code, ry))
                return [], None

        st_rot = Store(":memory:")
        try:
            src_rot = _DummyFilingPd()
            codes_rot = [str(c) for c in range(1001, 1009)]
            for day_offset in range(21):
                fundamentals.sync_fin_filing_dates(
                    st_rot,
                    codes=codes_rot,
                    years=2,
                    today=dt.date(2026, 11, 1) + dt.timedelta(days=day_offset),
                    pd=src_rot,
                    max_requests=2,
                    recent_refresh_days=7,
                    log=lambda *_: None,
                )
            reached = {c for c, _ in src_rot.success}
            self.assertEqual(reached, set(codes_rot))
        finally:
            st_rot.db.close()

        # 5. R2 P2-1／P2-2（dossier.py）：暫存建構繼承既有 state.json 新營收警示，且整批發佈遇鎖定失敗時全批原子回滾
        with tempfile.TemporaryDirectory() as td_r2:
            r2_p = Path(td_r2)
            dash_r2 = r2_p / "dash_r2"
            dash_r2.mkdir(parents=True, exist_ok=True)
            (dash_r2 / "state.json").write_text(
                json.dumps({"revenue": {"3017": "1999-01", "2330": "2026-01"}}, ensure_ascii=False),
                encoding="utf-8",
            )
            src_r2 = _seed_rich_store()
            try:
                ok_bundle = dossier.compile_portfolio_dossier(
                    csv_text="帳戶,名稱,類別,市價,均價,股數,損益,報酬率%\n測試,奇鋐,現股,630,500,2000,260000,26.0\n",
                    portfolio_name="r2_state",
                    top_n=1,
                    store=src_r2,
                    include_ua=False,
                    render_html=True,
                    out_dir=dash_r2,
                )
                row_3017 = next(r for r in ok_bundle["rows"] if r.get("code") == "3017")
                self.assertTrue((row_3017["m"]["revenue"] or {}).get("new"))
                self.assertTrue(any(a.get("rule") == "revenue_new" for a in (row_3017.get("alerts") or [])))
                saved_state = json.loads((dash_r2 / "state.json").read_text(encoding="utf-8"))
                self.assertEqual(saved_state["revenue"].get("2330"), "2026-01")
                self.assertNotEqual(saved_state["revenue"].get("3017"), "1999-01")

                # P2-2：當 PDF 或中途任一目標檔發佈遇到 PermissionError，整批產物回滾至舊版且零 .tmp 殘留
                rep_r2 = r2_p / "rep.md"
                pdf_r2 = r2_p / "rep.pdf"
                idx_r2 = dash_r2 / "index.html"
                rep_r2.write_text("OLD_MD", encoding="utf-8")
                pdf_r2.write_bytes(b"%PDF-OLD")
                idx_r2.write_text("OLD_INDEX", encoding="utf-8")

                def _mock_pdf(md_s, out_p, **_kw):
                    raw_pdf = b"%PDF-1.4\n1 0 obj << /Type /Page >> endobj\n%" + (b"0" * 10240) + b"\n%%EOF\n"
                    Path(out_p).write_bytes(raw_pdf)
                    return {"path": str(out_p), "bytes": len(raw_pdf), "pages": 1}

                real_replace = os.replace
                for fail_suffix in (".pdf", "index.html"):
                    def _guarded_replace(src_arg, dst_arg, _suffix=fail_suffix):
                        dst_s = str(dst_arg)
                        if dst_s.endswith(_suffix) and not dst_s.endswith(".bak.tmp"):
                            raise PermissionError(f"locked: {dst_s}")
                        return real_replace(src_arg, dst_arg)

                    with (
                        mock.patch.object(dossier, "render_dossier_pdf", side_effect=_mock_pdf),
                        mock.patch.object(os, "replace", side_effect=_guarded_replace),
                        self.assertRaises(PermissionError),
                    ):
                        dossier.compile_portfolio_dossier(
                            csv_text="帳戶,名稱,類別,市價,均價,股數,損益,報酬率%\n測試,奇鋐,現股,630,500,2000,260000,26.0\n",
                            portfolio_name="r2_rollback",
                            top_n=1,
                            store=src_r2,
                            include_ua=False,
                            render_html=True,
                            out_dir=dash_r2,
                            report_out=rep_r2,
                            pdf_out=pdf_r2,
                        )
                    self.assertEqual(rep_r2.read_text(encoding="utf-8"), "OLD_MD")
                    self.assertEqual(pdf_r2.read_bytes(), b"%PDF-OLD")
                    self.assertEqual(idx_r2.read_text(encoding="utf-8"), "OLD_INDEX")
                    leftovers = [p.name for p in list(r2_p.rglob("*.tmp"))]
                    self.assertEqual(leftovers, [])
            finally:
                src_r2.db.close()

        # 6. R2 P2-3（research_workbench.html）：減資待對帳部位不得再把 None 股數／損益渲染成 0
        wb_html = (HERE / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
        self.assertNotIn("Number(o.shares || 0)", wb_html)
        self.assertNotIn("Number(l.net_pnl_twd || 0)", wb_html)
        self.assertIn("o.reconciliation_required", wb_html)
        self.assertIn("l.reconciliation_required", wb_html)
        self.assertIn("待券商對帳", wb_html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
