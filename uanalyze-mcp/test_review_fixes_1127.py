"""2026-11-27 二次修補回歸測試：1A 推播憑證來源＋跨家審查 P0／P1（F-01 到 F-07）。

100% 離線：資料庫用 :memory:、檔案一律寫暫存目錄，不碰 private/ 的正式資料庫與帳本。
每一項都是「修正前會紅」的樣本，對應審查報告 `2026-11-27-套用建議-審查.md` 的編號。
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

import app_config
from holdings import build as build_mod
from holdings import data_integrity, notify, share
from holdings.sources import MarketSource
from holdings.store import Store
from public_data import PublicHttp

FAKE_TOKEN = "123456:FAKE-TOKEN-DO-NOT-PRINT"
FAKE_UID = "987654321"


class TestTelegramCredentialSource(unittest.TestCase):
    """1A：Telegram 設定可以指到另一個專案的 .env，不用把 token 抄過來。"""

    def _files(self, td: str, main_extra: str = "", src_text: str | None = None) -> Path:
        src = Path(td) / "other_project.env"
        if src_text is None:
            src_text = (f"TELEGRAM_BOT_TOKEN={FAKE_TOKEN}\nTELEGRAM_ALLOWED_USER_IDS={FAKE_UID}, 222\n"
                        "OTHER_SECRET=must-not-leak\n")
        src.write_text(src_text, encoding="utf-8")
        main = Path(td) / "dotenv"
        main.write_text(f"TELEGRAM_CREDENTIAL_SOURCE={src}\n{main_extra}", encoding="utf-8")
        return main

    def _clean_env(self, extra: dict | None = None):
        env = {"UANALYZE_DOTENV": "1"}
        env.update(extra or {})
        cm = mock.patch.dict(os.environ, env, clear=False)
        cm.start()
        self.addCleanup(cm.stop)
        for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_CREDENTIAL_SOURCE",
                  "TELEGRAM_ALLOWED_USER_IDS", "OTHER_SECRET"):
            if k not in (extra or {}):
                os.environ.pop(k, None)

    def test_token_and_first_allowed_user_are_borrowed(self):
        with tempfile.TemporaryDirectory() as td:
            main = self._files(td)
            self._clean_env()
            app_config.load_env(main, force=True)
            self.assertEqual(os.environ.get("TELEGRAM_BOT_TOKEN"), FAKE_TOKEN)
            self.assertEqual(os.environ.get("TELEGRAM_CHAT_ID"), FAKE_UID, "取逗號分隔的第一筆")
            self.assertNotIn("OTHER_SECRET", os.environ, "來源檔只借兩個鍵，其他鍵不得灌進環境")
            self.assertNotIn("TELEGRAM_ALLOWED_USER_IDS", os.environ)
            self.assertEqual(app_config.status(["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]),
                             {"TELEGRAM_BOT_TOKEN": True, "TELEGRAM_CHAT_ID": True})

    def test_process_env_is_never_overridden(self):
        with tempfile.TemporaryDirectory() as td:
            main = self._files(td)
            self._clean_env({"TELEGRAM_BOT_TOKEN": "from-process"})
            app_config.load_env(main, force=True)
            self.assertEqual(os.environ["TELEGRAM_BOT_TOKEN"], "from-process")
            self.assertEqual(os.environ.get("TELEGRAM_CHAT_ID"), FAKE_UID, "沒設定的那一個照樣從來源補")

    def test_empty_placeholder_in_own_dotenv_counts_as_unset(self):
        """照 .env.example 留了空的 `TELEGRAM_BOT_TOKEN=`，不能因此擋掉來源檔。"""
        with tempfile.TemporaryDirectory() as td:
            main = self._files(td, main_extra="TELEGRAM_BOT_TOKEN=\nTELEGRAM_CHAT_ID=\n")
            self._clean_env()
            app_config.load_env(main, force=True)
            self.assertEqual(os.environ.get("TELEGRAM_BOT_TOKEN"), FAKE_TOKEN)
            self.assertEqual(os.environ.get("TELEGRAM_CHAT_ID"), FAKE_UID)

    def test_own_dotenv_value_wins_over_source(self):
        with tempfile.TemporaryDirectory() as td:
            main = self._files(td, main_extra="TELEGRAM_CHAT_ID=555\n")
            self._clean_env()
            app_config.load_env(main, force=True)
            self.assertEqual(os.environ.get("TELEGRAM_CHAT_ID"), "555")
            self.assertEqual(os.environ.get("TELEGRAM_BOT_TOKEN"), FAKE_TOKEN)

    def test_missing_or_malformed_source_is_harmless(self):
        with tempfile.TemporaryDirectory() as td:
            main = Path(td) / "dotenv"
            main.write_text(f"TELEGRAM_CREDENTIAL_SOURCE={Path(td) / 'nope.env'}\n", encoding="utf-8")
            self._clean_env()
            app_config.load_env(main, force=True)
            self.assertNotIn("TELEGRAM_BOT_TOKEN", os.environ)
        with tempfile.TemporaryDirectory() as td:
            main = self._files(td, src_text=f"TELEGRAM_BOT_TOKEN={FAKE_TOKEN}\nTELEGRAM_ALLOWED_USER_IDS=not-a-number\n")
            self._clean_env()
            app_config.load_env(main, force=True)
            self.assertNotIn("TELEGRAM_CHAT_ID", os.environ, "不是數字的對象不得當成 chat id")

    def test_test_process_does_not_read_source_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            main = self._files(td)
            self._clean_env()
            os.environ.pop("UANALYZE_DOTENV", None)
            self.assertEqual(app_config.load_env(main), [])
            self.assertNotIn("TELEGRAM_BOT_TOKEN", os.environ)

    def test_status_output_never_prints_values(self):
        with tempfile.TemporaryDirectory() as td:
            main = self._files(td)
            self._clean_env()
            buf = io.StringIO()
            with mock.patch.object(app_config, "ENV_PATH", main), contextlib.redirect_stdout(buf):
                app_config._loaded_from = None
                app_config.main([])
            out = buf.getvalue()
            self.assertIn("TELEGRAM_BOT_TOKEN：已設定", out)
            self.assertIn("TELEGRAM_CHAT_ID：已設定", out)
            self.assertIn("TELEGRAM_CREDENTIAL_SOURCE", out)
            for secret in (FAKE_TOKEN, FAKE_UID, "must-not-leak"):
                self.assertNotIn(secret, out)

    def test_known_keys_and_example_cover_new_keys(self):
        example = (HERE.parent / ".env.example").read_text(encoding="utf-8")
        for key in ("TELEGRAM_CREDENTIAL_SOURCE", "UANALYZE_PROXY", "NOTIFY_QUIET_HOURS", "UANALYZE_MIN_INTERVAL"):
            self.assertIn(key, app_config.KNOWN_KEYS)
            self.assertIn(key, example)


TDAYS = ("2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27")


def _market_store(prices_last: str, *, n_prices: int = 0) -> Store:
    """大盤與全市場收盤都推進到 2026-11-27，個股日 K（prices）只到 prices_last。"""
    st = Store(":memory:")
    for d in TDAYS:
        st.upsert("taiex", [{"date": d, "open": 1, "high": 1, "low": 1, "close": 1, "src": "t"}])
        st.upsert("tpex_index", [{"date": d, "open": 1, "high": 1, "low": 1, "close": 1, "src": "t"}])
        st.upsert("market_quotes", [{"code": "2330", "date": d, "market": "sii", "close": 1000 + int(d[-2:]),
                                     "volume": 9, "src": "mq"}])
        st.upsert("insti", [{"code": "2330", "date": d, "foreign_net": 1, "trust": 1, "dealer": 1, "total": 3, "src": "t"}])
        st.upsert("per", [{"code": "2330", "date": d, "pe": 20, "pb": 5, "yield": 2, "src": "t"}])
        st.upsert("market_stats", [{"date": d, "taiex_turnover": 1, "sii_margin_amt": 1, "src": "t"}])
        st.upsert("margin", [{"code": "2330", "date": d, "margin": 1, "short": 1, "src": "t"}])
        st.upsert("sbl", [{"code": "2330", "date": d, "sbl_sell": 1, "sbl_bal": 1, "src": "t"}])
    rows = [{"code": "2330", "date": d, "open": 1, "high": 1, "low": 1, "close": 500, "volume": 1, "src": "px"}
            for d in TDAYS if d <= prices_last]
    if n_prices:
        base = dt.date(2025, 1, 1)
        rows += [{"code": "2330", "date": (base + dt.timedelta(days=i)).isoformat(), "open": 1, "high": 1, "low": 1,
                  "close": 400, "volume": 1, "src": "px"} for i in range(n_prices)]
    st.upsert("prices", rows)
    return st


class TestF02PricesFreshness(unittest.TestCase):
    """F-02：個股日 K 停更數日，發佈閘門要擋，統一價格查詢要補上全市場收盤的最新價。"""

    def test_stale_prices_blocks_freshness_and_share_gate(self):
        st = _market_store("2026-11-20")
        fr = data_integrity.check_table_freshness(st)
        self.assertEqual(fr["ref_date"], "2026-11-27")
        self.assertIn("prices", fr["blocked_tables"], "prices 落後 5 個交易日卻沒被檢查")
        self.assertEqual(fr["status"], "block")
        gate = share.freshness_gate(st)
        self.assertFalse(gate["ok"])
        self.assertIn("prices", gate["reason"])

    def test_prices_one_day_behind_is_warn_and_empty_prices_is_not_checked(self):
        self.assertIn("prices", data_integrity.check_table_freshness(_market_store("2026-11-26"))["warned_tables"])
        fr = data_integrity.check_table_freshness(_market_store("2000-01-01"))
        self.assertNotIn("prices", fr["blocked_tables"] + fr["warned_tables"],
                         "沒有持股日 K（全市場研究模式）時不該因為空表擋發佈")

    def test_unified_prices_appends_newer_market_quotes_even_with_long_history(self):
        st = _market_store("2026-11-20", n_prices=300)
        px = st.unified_prices("2330", 500)
        self.assertEqual(px[-1]["date"], "2026-11-27", "滿 240 筆就早退，沒補上 market_quotes 較新的收盤")
        self.assertEqual(px[-1]["close"], 1027.0)
        self.assertEqual([p["date"] for p in px][-6:], sorted(p["date"] for p in px)[-6:])
        self.assertEqual(len({p["date"] for p in px}), len(px), "不得出現重複日期")
        self.assertEqual(st.adjusted_prices("2330", 500)[-1]["date"], "2026-11-27")
        # 個股日 K 沒落後時維持原樣（不混入只有收盤價的列）
        fresh = _market_store("2026-11-27", n_prices=300)
        self.assertEqual(fresh.unified_prices("2330", 500)[-1]["src"], "px")


class TestF03UaConsensusStaleness(unittest.TestCase):
    """F-03：優分析個股共識沒人更新時不能每晚靜默通過。"""

    def _ua_dir(self, td: str, *dates: str) -> Path:
        d = Path(td) / "ua_data"
        d.mkdir()
        for x in dates:
            (d / f"{x}.json").write_text(json.dumps({"asof": x, "stocks": {}}), encoding="utf-8")
        return d

    def test_stale_ua_data_raises_alert_without_blocking(self):
        with tempfile.TemporaryDirectory() as td:
            fr = data_integrity.check_table_freshness(
                _market_store("2026-11-27"), ua_dir=self._ua_dir(td, "2026-11-20", "2026-11-23"))
            self.assertIn("ua_data", fr.get("alert_tables", []), "優分析個股共識落後 4 個交易日沒有任何告警")
            self.assertNotIn("ua_data", fr["blocked_tables"], "這一項只告警、不擋朋友頁發佈")
            self.assertEqual(fr["key_dates"].get("ua_data"), "2026-11-23")
            entry = next(e for e in fr["tables"] if e["table"] == "ua_data")
            self.assertEqual((entry["status"], entry["lag_trading_days"]), ("warn", 4))

    def test_fresh_or_absent_ua_data_is_quiet(self):
        with tempfile.TemporaryDirectory() as td:
            fr = data_integrity.check_table_freshness(_market_store("2026-11-27"), ua_dir=self._ua_dir(td, "2026-11-26"))
            self.assertEqual(fr.get("alert_tables"), [])
        with tempfile.TemporaryDirectory() as td:
            fr = data_integrity.check_table_freshness(_market_store("2026-11-27"), ua_dir=self._ua_dir(td))
            self.assertEqual(fr.get("alert_tables"), [], "沒用優分析共識的環境不告警")
            self.assertNotIn("ua_data", [e["table"] for e in fr["tables"]])

    def test_notify_pushes_the_alert_once(self):
        fresh = {"ref_date": "2026-11-27", "blocked_tables": [], "alert_tables": ["ua_data"],
                 "tables": [{"table": "ua_data", "latest_date": "2026-11-23", "lag_trading_days": 4, "status": "warn",
                             "detail": "優分析個股共識停在 2026-11-23，已落後 4 個交易日"}]}
        lines, state = notify.extract_research_signals(None, {}, freshness_state=fresh)
        self.assertTrue(any("優分析個股共識" in x and "2026-11-23" in x for x in lines), lines)
        again, _ = notify.extract_research_signals(None, state, freshness_state=fresh)
        self.assertFalse(any("優分析個股共識" in x for x in again), "同一個狀態不重複洗版")

    def test_ua_schedule_script_defaults_to_full_sync(self):
        """獨立排程腳本不帶參數時要跑完整同步（含個股共識）；排程不該固定帶 -TablesOnly。"""
        ps1 = (HERE / "holdings" / "run_ua_sync.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("holdings.ua_sync --phase1a", ps1)
        doc = (HERE / "holdings" / "run_ua_sync.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("排程不要帶 -TablesOnly", doc)


class TestF04BuildFailuresAreVisible(unittest.TestCase):
    """F-04：建置子步驟失敗不能再回 0。"""

    def _patches(self, *, holdings: bool):
        fake_build = {"rows": [], "changes": [], "watch": []}
        return [
            mock.patch.object(build_mod, "Store", lambda *a, **k: Store(":memory:")),
            mock.patch.object(build_mod, "has_holdings_csv", return_value=holdings),
            mock.patch.object(build_mod, "other_portfolios", return_value=[]),
            mock.patch.object(build_mod, "build", return_value=fake_build),
            mock.patch("holdings.update.run", return_value=None),
        ]

    def _main(self, argv, extra):
        with contextlib.ExitStack() as es, contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            for p in extra:
                es.enter_context(p)
            rc = build_mod.main(argv)
        return rc, out.getvalue() + err.getvalue()

    def test_research_workbench_failure_returns_hard_failure(self):
        ps = self._patches(holdings=False) + [
            mock.patch("holdings.workbench.build_research_workbench", side_effect=RuntimeError("模板壞了"))]
        rc, text = self._main([], ps)
        self.assertEqual(rc, build_mod.EXIT_HARD_FAILURE, "research.html 建不出來卻回 0")
        self.assertIn("模板壞了", text)

    def test_branch_update_failure_returns_soft_failure_code(self):
        ps = self._patches(holdings=True) + [
            mock.patch("holdings.workbench.build_research_workbench", return_value=Path("research.html")),
            mock.patch("holdings.branch_update.run", side_effect=RuntimeError("分點來源 503"))]
        rc, text = self._main(["--update"], ps)
        self.assertEqual(rc, build_mod.EXIT_SOFT_FAILURE, "分點更新失敗沒有任何訊號")
        self.assertIn("分點來源 503", text)

    def test_all_good_returns_zero(self):
        ps = self._patches(holdings=False) + [
            mock.patch("holdings.workbench.build_research_workbench", return_value=Path("research.html"))]
        rc, _ = self._main([], ps)
        self.assertEqual(rc, 0)

    def test_share_reports_research_export_failure(self):
        """研究工作檯匯出失敗時，朋友頁照發，但結果要帶 error，自動發佈要回非 0。"""
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "share_config.json"
            cfg.write_text(json.dumps({"auto_publish": True, "repo": "x/y"}), encoding="utf-8")
            failed = [{"name": "research", "kind": "research", "error": "模板壞了"}]
            with mock.patch.object(share, "CONFIG_PATH", cfg), \
                    mock.patch.object(share, "publish_site", return_value=failed), \
                    mock.patch.object(share, "freshness_gate", return_value={"ok": True, "status": "pass", "reason": "ok"}), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = share.main(["--publish-if-auto"])
            self.assertEqual(rc, share.EXIT_PARTIAL_PUBLISH)
            self.assertNotEqual(rc, 0)


def _tpex_margin_table(roc_date: str) -> bytes:
    fields = ["代號", "名稱", "前資餘額(張)", "資買", "資賣", "現償", "資餘額", "資屬證金", "資使用率(%)", "資限額",
              "前券餘額(張)", "券賣", "券買", "券償", "券餘額", "券屬證金", "券使用率(%)", "券限額", "資券相抵(張)", "備註"]
    row = ["6488", "環球晶", "1", "1", "1", "0", "1,234", "0", "1", "9", "1", "0", "0", "0", "56", "0", "0", "9", "0", ""]
    summary = [["合計", "", "1", "1", "1", "0", "99,999", "", "", "", "", "", "", "", "1", "", "", "", "", ""],
               ["融資金(仟元)", "", "1", "1", "1", "0", "88,888", "", "", "", "", "", "", "", "", "", "", "", "", ""]]
    return json.dumps({"tables": [{"date": roc_date, "fields": fields, "data": [row], "summary": summary}],
                       "stat": "ok"}).encode("utf-8")


TWSE_SBL_EMPTY = json.dumps({"stat": "OK", "date": "20261125", "fields": ["代號"], "data": []}).encode("utf-8")
TWSE_SBL_FULL = json.dumps({"stat": "OK", "date": "20261125", "fields": ["代號"], "data": [
    ["2330", "測試", "0", "0", "0", "0", "0", "0", "0", "5,000", "0", "0", "50,000", "0", ""]]}).encode("utf-8")


class _Resp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestF05EmptyCacheNeverLocksForever(unittest.TestCase):
    """F-05：過去日期的「空表」或「日期對不上的表」不得成為永久快取，除非已經過了定案期。"""

    def _http(self, td: str, payload: dict, calls: list) -> PublicHttp:
        def fake_open(req, context=None, timeout=30):
            calls.append(req.full_url)
            return _Resp(payload["cur"])

        http = PublicHttp(cache_dir=Path(td), opener=fake_open)
        http.retry_delays = ()
        return http

    def _seed(self, http: PublicHttp, url: str, body: bytes, fetched_at: str) -> None:
        cf = http._cache_file(url, None)
        cf.parent.mkdir(parents=True, exist_ok=True)
        cf.write_bytes(body)
        cf.with_suffix(".json").write_text(json.dumps({"url": url, "post": None, "fetched_at": fetched_at}),
                                           encoding="utf-8")

    def test_tpex_wrong_date_table_cached_after_midnight_is_refetched(self):
        """2A：00:30 抓前一日，上櫃回的是更前一天的完整表；之後的執行要重抓，不能永遠回 0 列。"""
        with tempfile.TemporaryDirectory() as td:
            payload, calls = {"cur": _tpex_margin_table("115/11/25")}, []
            http = self._http(td, payload, calls)
            target = dt.date(2026, 11, 25)
            url = "https://www.tpex.org.tw/www/zh-tw/margin/balance?date=2026/11/25&response=json"
            self._seed(http, url, _tpex_margin_table("115/11/24"), "2026-11-26T00:30:00")
            src = MarketSource(http=http, today=dt.date(2026, 11, 26))
            rows = src.day("margin", "otc", target)
            self.assertEqual([r["code"] for r in rows], ["6488"], "日期對不上的舊表被當成永久快取")
            self.assertEqual(len(calls), 1)

    def test_tpex_margin_summary_wrong_date_is_refetched(self):
        with tempfile.TemporaryDirectory() as td:
            payload, calls = {"cur": _tpex_margin_table("115/11/25")}, []
            http = self._http(td, payload, calls)
            url = "https://www.tpex.org.tw/www/zh-tw/margin/balance?date=2026/11/25&response=json"
            self._seed(http, url, _tpex_margin_table("115/11/24"), "2026-11-26T00:30:00")
            src = MarketSource(http=http, today=dt.date(2026, 11, 26))
            res = src.tpex_margin_summary(dt.date(2026, 11, 25))
            self.assertIsNotNone(res, "上櫃融資合計同一個漏洞")
            self.assertEqual(res["otc_margin_amt"], 88888.0)

    def test_empty_refetched_after_0800_is_still_rechecked_in_the_evening(self):
        """2B：隔天 08:30 補抓時交易所還沒公布，空表又被寫回快取；傍晚公布後要抓得到。"""
        with tempfile.TemporaryDirectory() as td:
            payload, calls = {"cur": TWSE_SBL_FULL}, []
            http = self._http(td, payload, calls)
            url = "https://www.twse.com.tw/rwd/zh/marginTrading/TWT93U?date=20261125&response=json"
            self._seed(http, url, TWSE_SBL_EMPTY, "2026-11-26T08:30:00")
            src = MarketSource(http=http, today=dt.date(2026, 11, 26))
            rows = src.day("sbl", "sii", dt.date(2026, 11, 25))
            self.assertEqual([r["code"] for r in rows], ["2330"], "08:00 之後寫回的空表被當成定案")

    def test_settled_empty_is_not_refetched(self):
        """真的沒資料的日子：過了定案期（目標日後第 3 天 08:00）抓到的空表可信，不再重打來源。"""
        with tempfile.TemporaryDirectory() as td:
            payload, calls = {"cur": TWSE_SBL_EMPTY}, []
            http = self._http(td, payload, calls)
            url = "https://www.twse.com.tw/rwd/zh/marginTrading/TWT93U?date=20261125&response=json"
            self._seed(http, url, TWSE_SBL_EMPTY, "2026-11-28T18:31:00")
            src = MarketSource(http=http, today=dt.date(2026, 11, 30))
            self.assertEqual(src.day("sbl", "sii", dt.date(2026, 11, 25)), [])
            self.assertEqual(calls, [])

    def test_unsettled_empty_is_not_hammered_within_the_same_hour(self):
        with tempfile.TemporaryDirectory() as td:
            payload, calls = {"cur": TWSE_SBL_EMPTY}, []
            http = self._http(td, payload, calls)
            url = "https://www.twse.com.tw/rwd/zh/marginTrading/TWT93U?date=20261125&response=json"
            now = dt.datetime.now()
            self._seed(http, url, TWSE_SBL_EMPTY, (now - dt.timedelta(minutes=5)).isoformat(timespec="seconds"))
            src = MarketSource(http=http, today=now.date() + dt.timedelta(days=1))
            target = now.date() - dt.timedelta(days=1)
            url2 = f"https://www.twse.com.tw/rwd/zh/marginTrading/TWT93U?date={target:%Y%m%d}&response=json"
            self._seed(http, url2, TWSE_SBL_EMPTY, (now - dt.timedelta(minutes=5)).isoformat(timespec="seconds"))
            self.assertEqual(src.day("sbl", "sii", target), [])
            self.assertEqual(calls, [], "五分鐘前才確認過是空的，同一輪不重打")


class TestF08GitNeverHangs(unittest.TestCase):
    """F-08（P2）：背景排程裡的 git 不得卡在帳密視窗或無限等待。"""

    def test_git_calls_have_timeout_and_no_prompt_env(self):
        done = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(share.subprocess, "run", return_value=done) as run:
            share._run(["git", "status"])
        kw = run.call_args.kwargs
        self.assertTrue(kw.get("timeout") and kw["timeout"] <= 300, "git 指令沒有設逾時")
        self.assertEqual(kw["env"].get("GIT_TERMINAL_PROMPT"), "0")
        self.assertEqual(kw["env"].get("GCM_INTERACTIVE"), "never")


class TestF07FrozenSnapshotGate(unittest.TestCase):
    """F-07：凍結快照要能直接執行；實際程式與快照不一致時不得先跑再說，排程也不能回 0。"""

    def test_frozen_snapshot_tests_run_in_place(self):
        """缺陷 1：frozen/route_b1/ 的測試原本 ModuleNotFoundError（根目錄算到 repo 外面）。"""
        import subprocess

        test_file = HERE.parent / "frozen" / "route_b1" / "test_paper_tracker.py"
        r = subprocess.run([sys.executable, "-X", "utf8", str(test_file)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", check=False, timeout=300)
        self.assertEqual(r.returncode, 0, (r.stdout + r.stderr)[-1500:])
        self.assertIn("10/10", r.stdout)

    def _run_daily(self, check_result: dict):
        from holdings import paper_runner

        plan = {"action": "signal", "rev_ym": "2026-11", "sig_date": "2026-12-10", "reason": "t"}
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "paper_tracker.py"
            script.write_text("raise SystemExit(0)\n", encoding="utf-8")
            done = mock.Mock(returncode=0, stdout="", stderr="")
            with mock.patch.object(paper_runner, "sync_route_a_etf_prices", return_value={}), \
                    mock.patch.object(paper_runner, "compute_route_a_signals", return_value={"ok": False, "reason": "t"}), \
                    mock.patch.object(paper_runner, "load_ev_factors", return_value=[]), \
                    mock.patch.object(paper_runner, "plan_b1_action", return_value=plan), \
                    mock.patch.object(paper_runner, "ROUTE_B1_SCRIPT", script), \
                    mock.patch.object(paper_runner.subprocess, "run", return_value=done) as run, \
                    mock.patch("frozen_snapshot.check", return_value=check_result):
                res = paper_runner.run_daily(
                    store=mock.MagicMock(), src=mock.MagicMock(), today=dt.date(2026, 12, 10),
                    route_a_ledger_path=Path(td) / "a.json", route_b1_ledger_path=Path(td) / "b.json",
                    log=lambda *_a, **_k: None,
                )
        return res, run

    def test_mismatch_blocks_b1_before_it_runs(self):
        bad = {"ok": False, "problems": ["實際在跑的 paper_tracker.py 與凍結快照不同"], "live_present": True, "code_sha256": "x"}
        res, run = self._run_daily(bad)
        self.assertEqual(run.call_count, 0, "程式與快照不一致，仍然執行了 B1 子腳本")
        self.assertFalse(res["route_b1"]["executed"])
        self.assertFalse(res["route_b1"]["code_check"]["ok"])

    def test_match_still_runs_b1(self):
        good = {"ok": True, "problems": [], "live_present": True, "code_sha256": "x"}
        res, run = self._run_daily(good)
        self.assertEqual(run.call_count, 2, "一致時要照常跑 sync-month 與 signal")
        self.assertTrue(res["route_b1"]["executed"])

    def test_mismatch_makes_runner_exit_nonzero_even_on_idle_days(self):
        from holdings import paper_runner

        res = {"sync": None, "route_a": {"ok": True},
               "route_b1": {"plan": {"action": "idle", "reason": "t"}, "executed": False,
                            "code_check": {"ok": False, "code_sha256": "x", "problems": ["不一致"]}},
               "disclaimer": ""}
        err = io.StringIO()
        with mock.patch.object(paper_runner, "run_daily", return_value=res), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = paper_runner.main(["--no-sync"])
        self.assertNotEqual(rc, 0, "快照不一致，排程卻回 0")
        self.assertIn("凍結快照", err.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
