"""公開單檔簡報與共用行情防呆。所有資料均為合成，沒有連網。"""
import datetime as dt
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import bridge
import realtime_quote_provider as quotes
from holdings import build as build_mod
from holdings import sources, update
from holdings.debate import assert_clean_debate
from holdings.executive_brief import build_executive_brief, read_brief
from holdings.local_server import dispatch_api_request
from holdings.store import Store
from holdings.trading_calendar import TradingCalendar

DAY = dt.date(2026, 12, 24)
ISO = DAY.isoformat()
TW = dt.timezone(dt.timedelta(hours=8))


class TestBrief(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.addCleanup(self.s.db.close)
        for code, name in (("2330", "測試公司"), ("0050", "測試基金"), ("00679B", "測試債券")):
            self.s.upsert("names", [{"code": code, "name": name, "market": "sii"}])
            row = {"code": code, "date": ISO}
            self.s.upsert("market_quotes", [dict(row, close=100.25)])
            self.s.upsert("insti", [dict(row, total=-1.234)])
            self.s.upsert("per", [dict(row, pe=15)])
            self.s.upsert("revenue", [{"code": code, "date": "2026-11", "yoy": 0}])
            self.s.upsert("fin_market", [{"code": code, "date": "2026Q3", "eps_ytd": -0.05}])

    def brief(self, query="2330", today=DAY, *, now=None, calendar=None):
        kwargs = {}
        if now is not None:
            kwargs["now"] = now
        elif today is not None:
            kwargs["today"] = today
        if calendar is not None:
            kwargs["calendar"] = calendar
        result = build_executive_brief(self.s, query, **kwargs)
        assert_clean_debate(result)
        self.assertNotIn("None", result["text"])
        self.assertTrue(result["text"].endswith("不構成投資建議。"))
        return result

    def test_public_tables_only_and_units(self):
        statements = []
        self.s.db.set_trace_callback(statements.append)
        b = self.brief("測試公司")
        self.assertEqual(b["status"], "ok")
        for label in ("100.25 元", "同月持平", "每股虧 0.05 元", "15.00 倍", "多賣 1,234 股", ISO):
            self.assertIn(label, b["text"])
        self.assertNotRegex(" ".join(statements).lower(), r"\bprices\b|ua_|portfolio")

    def test_etf_skips_financials_and_split(self):
        self.s.upsert("crash_adj", [{"code": "0050", "date": ISO, "kind": "split", "pre_close": 200, "ref_price": 50}])
        for code in ("0050", "00679b"):
            statements = []
            self.s.db.set_trace_callback(statements.append)
            b = self.brief(code)
            self.assertEqual(b["kind"], "ETF" if code == "0050" else "債券 ETF")
            self.assertNotRegex(b["text"], "本益比|營收|每股|股利|配息|毛利率")
            self.assertNotRegex(" ".join(statements), r"\b(per|revenue|fin_market|crash_adj)\b")

    def test_lagging_stock_has_own_date(self):
        self.s.upsert("market_quotes", [{"code": "0050", "date": "2026-12-25", "close": 2}])
        b = self.brief(today=dt.date(2026, 12, 25))
        self.assertEqual((b["status"], b["as_of"]), ("stale", ISO))
        self.assertNotIn("本益比", b["text"])

    def test_financial_loss_and_otc_boundaries(self):
        for code, sector, market, eps in [("2884", "fh", "sii", 2), ("2498", "general", "sii", -1),
                                          ("8069", "general", "otc", 3)]:
            row = {"code": code, "date": ISO}
            self.s.upsert("names", [{"code": code, "name": "測試" + code, "market": market}])
            self.s.upsert("market_quotes", [dict(row, close=25)])
            self.s.upsert("insti", [dict(row, total=0)])
            self.s.upsert("revenue", [{"code": code, "date": "2026-11", "yoy": -1}])
            self.s.upsert("fin_market", [{"code": code, "date": "2026Q3", "eps_ytd": eps, "sector_type": sector}])
            self.s.upsert("per", [dict(row, pe=None if eps < 0 else 10)])
        bank = self.brief("2884")["text"]
        self.assertIn("營收變動不等於獲利變動", bank)
        self.assertNotRegex(bank, "毛利率|還沒扣成本")
        loss = self.brief("2498")
        self.assertEqual(loss["status"], "partial")
        self.assertIn("每股虧 1.00 元", loss["text"])
        self.assertIn("沒有可用的本益比", loss["text"])
        self.assertNotRegex(loss["text"], "本業佔比|本業占比| 倍")
        otc = self.brief("8069")["text"]
        self.assertIn("櫃買中心", otc)
        self.assertNotRegex(otc, "配息|股利|查不到")

    def test_stale_market_and_future(self):
        self.assertEqual(self.brief(today=DAY + dt.timedelta(days=10))["status"], "stale")
        self.assertEqual(self.brief(today=DAY - dt.timedelta(days=1))["status"], "missing")

    def test_missing_or_stale_components(self):
        self.s.upsert("revenue", [{"code": "2330", "date": "2026-11", "yoy": None}])
        self.s.upsert("insti", [{"code": "2330", "date": ISO, "total": None}])
        self.s.upsert("per", [{"code": "2330", "date": ISO, "pe": 0}])
        b = self.brief()
        self.assertEqual(b["status"], "partial")
        self.assertIn("不作判斷", b["text"])
        self.assertNotRegex(b["text"], "持平|相抵|0.00 倍")
        self.s.upsert("market_quotes", [{"code": "2330", "date": "2027-05-20", "close": 123}])
        b = self.brief(today=dt.date(2027, 5, 20))
        self.assertIn("累計每股盈餘（2026Q3）", b["text"])
        self.assertNotIn("每股虧", b["text"])

    def test_typo_empty_ambiguous(self):
        self.assertEqual(self.brief("23399")["status"], "unknown")
        self.assertEqual(self.brief("")["status"], "invalid")
        self.s.upsert("names", [{"code": "2317", "market": "sii", "name": "測試公司"}])
        self.assertEqual(self.brief("測試公司")["status"], "ambiguous")
        self.assertEqual(self.brief("2317")["status"], "missing")

    def test_schedule_freshness_time_matrix(self):
        # 2026-12-24（四）收盤；12/25（五）休市
        cal_confirmed = TradingCalendar({"2026-12-24"}, {"2026-12": "2026-12-26T00:01:00"})
        cal_unconfirmed = TradingCalendar({"2026-12-24"}, {"2026-12": "2026-12-25T18:30:33"})

        # 週六、週日、連假後週一 10:00：已確認 12/25 休市時全為最新 ok
        for label, when in [
            ("週六", dt.datetime(2026, 12, 26, 14, 0, tzinfo=TW)),
            ("週日", dt.datetime(2026, 12, 27, 20, 0, tzinfo=TW)),
            ("連假後週一 10:00", dt.datetime(2026, 12, 28, 10, 0, tzinfo=TW)),
        ]:
            with self.subTest("confirmed-" + label):
                b = self.brief("2330", now=when, calendar=cal_confirmed)
                self.assertEqual(b["status"], "ok")
                self.assertIn("15.00 倍", b["text"])
                self.assertNotIn("可能不是最新", b["text"])
            with self.subTest("unconfirmed-" + label):
                # 12/25 尚未確認是否開市：照樣顯示數字與資料日期，加「可能不是最新」，不整份不顯示
                b = self.brief("2330", now=when, calendar=cal_unconfirmed)
                self.assertNotEqual(b["status"], "stale")
                self.assertNotEqual(b["status"], "ok")
                for expected_text in ("100.25 元", "15.00 倍", "多賣 1,234 股", ISO, "可能不是最新"):
                    self.assertIn(expected_text, b["text"])

        # 交易日 08:00、10:00、14:30（18:30 排程前）：即使日曆已含當日，前一個交易日仍是最新
        cal_with_mon = TradingCalendar({"2026-12-24", "2026-12-28"}, {"2026-12": "2026-12-28T15:00:00"})
        for hh, mm in ((8, 0), (10, 0), (14, 30)):
            with self.subTest(f"trading-day-{hh:02d}:{mm:02d}"):
                b = self.brief("2330", now=dt.datetime(2026, 12, 28, hh, mm, tzinfo=TW), calendar=cal_with_mon)
                self.assertEqual(b["status"], "ok")
                self.assertIn("15.00 倍", b["text"])

        # 交易日 18:45（排程當天失敗，資料仍停在 12/24）：
        # (a) 日曆已確認 12/28 開市 -> 明確過期 stale
        b_fail_known = self.brief("2330", now=dt.datetime(2026, 12, 28, 18, 45, tzinfo=TW), calendar=cal_with_mon)
        self.assertEqual(b_fail_known["status"], "stale")
        self.assertNotIn("15.00 倍", b_fail_known["text"])
        # (b) 日曆尚未確認 12/28 是否開市 -> 照樣顯示數字與日期，加「可能不是最新」
        b_fail_unknown = self.brief("2330", now=dt.datetime(2026, 12, 28, 18, 45, tzinfo=TW), calendar=cal_confirmed)
        self.assertNotEqual(b_fail_unknown["status"], "ok")
        self.assertNotEqual(b_fail_unknown["status"], "stale")
        self.assertIn("15.00 倍", b_fail_unknown["text"])
        self.assertIn("可能不是最新", b_fail_unknown["text"])
        self.assertIn("2026-12-28", b_fail_unknown["text"])

        # 交易日 18:45（排程成功，資料已更新到 12/28）：最新 ok
        self.s.upsert("market_quotes", [{"code": "2330", "date": "2026-12-28", "close": 105.0}])
        self.s.upsert("insti", [{"code": "2330", "date": "2026-12-28", "total": 2.0}])
        self.s.upsert("per", [{"code": "2330", "date": "2026-12-28", "pe": 16.0}])
        b_ok = self.brief("2330", now=dt.datetime(2026, 12, 28, 18, 45, tzinfo=TW), calendar=cal_with_mon)
        self.assertEqual((b_ok["status"], b_ok["as_of"]), ("ok", "2026-12-28"))
        self.assertIn("105.00 元", b_ok["text"])
        self.assertNotIn("可能不是最新", b_ok["text"])

        # 停牌股（全市場已有 2026-12-28，該股停在 2026-12-24）：必須攔下為 stale
        self.s.upsert("names", [{"code": "9901", "name": "停牌測試", "market": "sii"}])
        self.s.upsert("market_quotes", [{"code": "9901", "date": ISO, "close": 20.0}])
        self.s.upsert("per", [{"code": "9901", "date": ISO, "pe": 12.0}])
        b_halted = self.brief("9901", now=dt.datetime(2026, 12, 28, 18, 45, tzinfo=TW), calendar=cal_with_mon)
        self.assertEqual((b_halted["status"], b_halted["as_of"]), ("stale", ISO))
        self.assertNotIn("12.00 倍", b_halted["text"])

        # 下市股（有 delisted 公告，即使全市場未前進也必須攔下為 stale）
        self.s.upsert("names", [{"code": "2867", "name": "下市測試", "market": "sii"}])
        self.s.upsert("market_quotes", [{"code": "2867", "date": "2026-12-28", "close": 9.7}])
        self.s.upsert("per", [{"code": "2867", "date": "2026-12-28", "pe": 10.0}])
        self.s.db.execute(
            "INSERT INTO corporate_events (code, event_date, event_type, title, src) VALUES (?,?,?,?,?)",
            ("2867", "2026-12-28", "delisted", "終止上市", "test"),
        )
        b_delisted = self.brief("2867", now=dt.datetime(2026, 12, 28, 18, 45, tzinfo=TW), calendar=cal_with_mon)
        self.assertEqual(b_delisted["status"], "stale")
        self.assertIn("終止上市", b_delisted["text"])
        self.assertNotIn("10.00 倍", b_delisted["text"])

    def test_read_only_route_and_mcp(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "test.sqlite"
            result = read_brief("2330", db)
            self.assertFalse(db.exists())
            self.assertNotIn(tmp, result["text"])
            s = Store(db)
            self.assertEqual(read_brief("2330", db)["status"], "missing")
            self.s.db.backup(s.db)
            s.db.close()
            code, reply = dispatch_api_request("GET", "/api/executive_brief/2330", db_path=db)
            self.assertEqual(code, 200)
            self.assertEqual(dispatch_api_request("GET", "/api/executive_brief/23399", db_path=db)[0], 404)
            for fmt in ("markdown", "json"):
                args = {"stock_code": "2330", "mode": "brief", "fetch": True, "format": fmt}
                with patch("holdings.executive_brief.read_brief", lambda q: read_brief(q, db)), \
                     patch("holdings.card.fetch_for") as fetch:
                    output = self.call_card(args)
                fetch.assert_not_called()
                self.assertEqual(json.loads(output)["text"] if fmt == "json" else output, reply["text"])

    @staticmethod
    def call_card(args):
        req = json.dumps({"tool": "uanalyze_stock_card", "args": args})
        with patch("sys.stdin", io.StringIO(req)), redirect_stdout(io.StringIO()) as out:
            bridge.handle_request()
        return out.getvalue().strip()

    def test_original_card_modes_and_fetch(self):
        fake = {"code": "2330", "name": "測試公司", "plain": {"headline": "原體檢卡"}}
        for mode in (None, "plain", "standard", "pro"):
            for fmt in ("markdown", "json"):
                for hydrate in (False, True):
                    args = {"stock_code": "2330", "format": fmt, "fetch": hydrate}
                    if mode:
                        args["mode"] = mode
                    with self.subTest(**args), patch("holdings.store.Store", return_value=self.s), \
                         patch("holdings.card.market_metrics", return_value={}), \
                         patch("holdings.card.build_card", return_value=fake) as build, \
                         patch("holdings.card.to_markdown", return_value="原體檢卡") as md, \
                         patch("holdings.card.fetch_for") as fetch, \
                         patch("holdings.executive_brief.read_brief") as brief:
                        output = self.call_card(args)
                        brief.assert_not_called()
                        if hydrate:
                            fetch.assert_called_once_with(["2330"], self.s, ua=False)
                        else:
                            fetch.assert_not_called()
                        build.assert_called_once_with("2330", self.s, m={})
                        if fmt == "markdown":
                            md.assert_called_once_with(fake, mode=mode or "standard")
                            self.assertEqual(output, "原體檢卡")
                        else:
                            md.assert_not_called()
                            self.assertEqual(json.loads(output), fake)

    def test_no_invented_trade_or_time(self):
        provider = quotes.RealtimeQuoteProvider()
        for z, t in [("-", "13:30:00"), ("98", ""), ("98", "25:00:00"), ("98", "13:30:00")]:
            item = {"c": "2330", "z": z, "t": t, "d": "20261224", "w": "90", "y": "100", "b": "92", "a": "93"}
            with patch("urllib.request.urlopen") as request:
                request.return_value.__enter__.return_value.read.return_value = json.dumps({"msgArray":[item]}).encode()
                result = provider._fetch_twse_tpex_mis("2330", trade_only=True)
            if z == "98" and t == "13:30:00":
                self.assertEqual(result["current_price"], 98)
            else:
                self.assertIsNone(result)
        self.assertIsNone(quotes._trade_time(None))
        self.assertEqual(quotes._trade_time("2026-12-24T02:00:00Z"), "2026-12-24 10:00:00")

    def test_stale_trade_does_not_become_live(self):
        provider = quotes.RealtimeQuoteProvider()
        quote = {"trade_time": "2001-01-01 13:30:00", "current_price": 17.5}
        with (
            patch.object(provider, "_fetch_twse_tpex_mis", return_value=quote),
            patch.object(provider, "_fetch_yahoo_tw_stocklist", return_value=None),
            patch.object(provider, "_fetch_yahoo_chart", return_value=quote),
            self.assertRaisesRegex(quotes.RealtimePriceGuardError, "目前沒有成交資料"),
        ):
            provider.get_quote("2330")

    def test_backup_trade_requires_time_and_preserves_source(self):
        provider = quotes.RealtimeQuoteProvider()
        with patch("urllib.request.urlopen") as request:
            item = {"symbol": "2330.TW", "price": 98, "previousClose": 100}
            response = request.return_value.__enter__.return_value.read
            response.return_value = json.dumps([item]).encode()
            self.assertIsNone(provider._fetch_yahoo_tw_stocklist("2330"))
            item["regularMarketTime"] = "2026-12-24T02:00:00Z"
            response.return_value = json.dumps([item]).encode()
            trade = provider._fetch_yahoo_tw_stocklist("2330")
            self.assertEqual(trade["trade_time"], "2026-12-24 10:00:00")
            self.assertEqual(trade["source"], "YAHOO_FINANCE_REALTIME")

    def test_corrected_t86_once_per_window(self):
        http = MagicMock()
        src = sources.MarketSource(http=http)
        doc = {"date": "20261224", "stat": "OK",
                   "fields": ["證券代號", "外資買賣超股數", "投信買賣超股數", "自營商買賣超股數", "三大法人買賣超股數"],
                   "data": [["2330", "100", "250", "-50", "300"]]}
        http.fetch.return_value = json.dumps(doc).encode(), {}
        self.assertEqual(update.reconcile_t86(self.s, src, DAY, DAY+dt.timedelta(days=1)), 1)
        self.assertEqual(self.s.series("insti", "2330")[-1]["total"], 0.3)
        for delta in (2, 3, 4):
            self.assertEqual(update.reconcile_t86(self.s, src, DAY, DAY+dt.timedelta(days=delta)), 0)
        self.assertEqual(http.fetch.call_count, 2)
        self.assertFalse(http.fetch.call_args.kwargs["store_cache"])

    def test_otc_blank_is_not_zero(self):
        row = ["8069", "測試"] + ["0"] * 22
        def parse():
            raw = json.dumps({"tables": [{"data": [row]}]}).encode()
            return sources.parse_tpex_insti(raw, ISO, "test")
        self.assertEqual(parse()[0]["total"], 0)
        row[-1] = ""
        self.assertEqual(parse(), [])

    def test_bad_t86_keeps_old_values(self):
        http = MagicMock()
        src = sources.MarketSource(http=http)
        for day, amount in [("20261223", "1"), ("20261224", "")]:
            doc = {"date": day, "stat": "OK",
                       "fields": ["證券代號", "外資買賣超股數", "投信買賣超股數", "自營商買賣超股數", "三大法人買賣超股數"],
                       "data": [["2330", "1", "0", "0", amount]]}
            http.fetch.return_value = json.dumps(doc).encode(), {}
            with self.assertRaises(ValueError):
                update.reconcile_t86(self.s, src, DAY, DAY+dt.timedelta(days=4))
            self.assertEqual(self.s.series("insti", "2330")[-1]["total"], -1.234)
            self.assertFalse(self.s.fetched("t86_final", "sii", ISO))

    def test_update_run_t86_partial_error_isolated_and_reported(self):
        d_ok, d_bad = "2026-12-22", "2026-12-23"
        src_url = sources.TWSE + "/fund/T86?test=1"
        self.s.upsert("insti", [
            {"code": "2330", "date": d_ok, "foreign": 1.0, "trust": 0.0, "dealer": 0.0, "total": 1.0, "src": src_url},
            {"code": "2330", "date": d_bad, "foreign": 5.0, "trust": 0.0, "dealer": 0.0, "total": 5.0, "src": src_url},
        ])
        self.s.mark("insti*", "sii", d_ok, 1)
        self.s.mark("insti*", "sii", d_bad, 1)

        class _FakeSrc:
            def esb(self):
                return []
            def revenue(self):
                return []
            def tdcc(self, _):
                return []
            def day(self, kind, mkt, d, revised=False):
                iso = d.isoformat()
                if kind == "insti" and mkt == "sii" and revised:
                    if iso == d_bad:
                        raise ValueError("證交所欄位異常")
                    return [{"code": "2330", "date": iso, "foreign": 2.0, "trust": 0.0, "dealer": 0.0, "total": 2.0, "src": src_url}]
                return []

        logs = []
        with patch.object(update, "refresh_names", return_value=DAY), \
             patch.object(update, "_recent_trading_days", return_value=[d_bad, d_ok]):
            res = update.run(days=5, months=1, today=DAY, store=self.s, src=_FakeSrc(),
                             log=logs.append, market_only=True, include_research=False)

        # 不中斷排程、其他日子照做、出錯日保留舊資料且明確記錄在 t86_errors
        self.assertEqual(res["t86_changes"].get(d_ok), 1)
        self.assertNotIn(d_bad, res["t86_changes"])
        self.assertEqual(len(res["t86_errors"]), 1)
        self.assertIn(d_bad, res["t86_errors"][0])
        insti_by_day = {r["date"]: r["total"] for r in self.s.series("insti", "2330", 10)}
        self.assertEqual(insti_by_day[d_ok], 2.0)
        self.assertEqual(insti_by_day[d_bad], 5.0)
        self.assertFalse(self.s.fetched("t86_next", "sii", d_bad))

        # build.main(--update) 收到 t86_errors 要回 EXIT_SOFT_FAILURE 並印出缺漏，不能默默吞掉
        with patch.object(build_mod, "Store", lambda *a, **k: Store(":memory:")), \
             patch.object(build_mod, "has_holdings_csv", return_value=False), \
             patch.object(build_mod, "other_portfolios", return_value=[]), \
             patch.object(build_mod, "local_portfolios", return_value=[]), \
             patch("holdings.update.run", return_value={"t86_errors": res["t86_errors"]}), \
             patch("holdings.workbench.build_research_workbench", return_value=Path("research.html")), \
             redirect_stdout(io.StringIO()), patch("sys.stderr", new=io.StringIO()) as err:
            rc = build_mod.main(["--update"])
        self.assertEqual(rc, build_mod.EXIT_SOFT_FAILURE)
        self.assertIn("BUILD PARTIAL", err.getvalue())
        self.assertIn(d_bad, err.getvalue())

    def test_market_only_exit_and_state(self):
        # 經過正式 CLI → run → 對帳 → 研究同步 → 狀態檔，隔離外網與檔案。
        self.s.mark("insti*", "sii", ISO, 1)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()), \
             patch.object(update, "RESEARCH_SYNC_STATE", Path(tmp) / "state.json"), \
             patch.object(update, "Store", return_value=self.s), \
             patch.object(update, "MarketSource"), \
             patch.object(update, "refresh_names", return_value=DAY), \
             patch.object(update, "_recent_trading_days", return_value=[ISO]), \
             patch.object(update, "reconcile_t86", side_effect=[TimeoutError("T86"), 0]), \
             patch("holdings.fundamentals.sync_market_financials", return_value={"errors": ["季報未完成"]}), \
             patch("holdings.fundamentals.sync_market_revenue_history"), \
             patch("holdings.regime.sync_regime_data"), \
             patch("holdings.us_supply_chain.sync_us_sec_customers"), \
             patch("holdings.deep_events.sync_governance_and_events") as events:
            for rc in (3, 0):
                self.assertEqual(update.main(["--market-only"]), rc)
                state = json.loads(update.RESEARCH_SYNC_STATE.read_text(encoding="utf-8"))
                self.assertIn("季報未完成", str(state["errors"]))
                self.assertEqual(f"{ISO}：TimeoutError" in str(state["errors"]), rc == 3)
            self.assertEqual(events.call_count, 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
