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
from holdings import card, sources, update
from holdings.debate import assert_clean_debate
from holdings.executive_brief import build_executive_brief, read_brief
from holdings.local_server import dispatch_api_request
from holdings.stock_brief import compute_valuation
from holdings.store import Store

DAY = dt.date(2026, 12, 24)
ISO = DAY.isoformat()


class TestBrief(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.addCleanup(self.s.db.close)
        for code, name in (("2330", "測試公司"), ("0050", "測試基金"), ("00679B", "測試債券")):
            self.s.upsert("names", [dict(code=code, name=name, market="sii")])
            row = dict(code=code, date=ISO)
            self.s.upsert("market_quotes", [dict(row, close=100.25)])
            self.s.upsert("insti", [dict(row, total=-1.234)])
            self.s.upsert("per", [dict(row, pe=15)])
            self.s.upsert("revenue", [dict(code=code, date="2026-11", yoy=0)])
            self.s.upsert("fin_market", [dict(code=code, date="2026Q3", eps_ytd=-0.05)])

    def brief(self, query="2330", today=DAY):
        result = build_executive_brief(self.s, query, today=today)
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
        self.s.upsert("crash_adj", [dict(code="0050", date=ISO, kind="split", pre_close=200, ref_price=50)])
        for code in ("0050", "00679b"):
            statements = []
            self.s.db.set_trace_callback(statements.append)
            b = self.brief(code)
            self.assertEqual(b["kind"], "ETF" if code == "0050" else "債券 ETF")
            self.assertNotRegex(b["text"], "本益比|營收|每股|股利|配息|毛利率")
            self.assertNotRegex(" ".join(statements), r"\b(per|revenue|fin_market|crash_adj)\b")

    def test_lagging_stock_has_own_date(self):
        self.s.upsert("market_quotes", [dict(code="0050", date="2026-12-25", close=2)])
        b = self.brief(today=dt.date(2026, 12, 25))
        self.assertEqual((b["status"], b["as_of"]), ("stale", ISO))
        self.assertNotIn("本益比", b["text"])

    def test_financial_loss_and_otc_boundaries(self):
        for code, sector, market, eps in [("2884", "fh", "sii", 2), ("2498", "general", "sii", -1),
                                          ("8069", "general", "otc", 3)]:
            row = dict(code=code, date=ISO)
            self.s.upsert("names", [dict(code=code, name="測試" + code, market=market)])
            self.s.upsert("market_quotes", [dict(row, close=25)])
            self.s.upsert("insti", [dict(row, total=0)])
            self.s.upsert("revenue", [dict(code=code, date="2026-11", yoy=-1)])
            self.s.upsert("fin_market", [dict(code=code, date="2026Q3", eps_ytd=eps, sector_type=sector)])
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
        self.s.upsert("revenue", [dict(code="2330", date="2026-11", yoy=None)])
        self.s.upsert("insti", [dict(code="2330", date=ISO, total=None)])
        self.s.upsert("per", [dict(code="2330", date=ISO, pe=0)])
        b = self.brief()
        self.assertEqual(b["status"], "partial")
        self.assertIn("不作判斷", b["text"])
        self.assertNotRegex(b["text"], "持平|相抵|0.00 倍")
        self.s.upsert("market_quotes", [dict(code="2330", date="2027-05-20", close=123)])
        b = self.brief(today=dt.date(2027, 5, 20))
        self.assertIn("累計每股盈餘（2026Q3）", b["text"])
        self.assertNotIn("每股虧", b["text"])

    def test_typo_empty_ambiguous(self):
        self.assertEqual(self.brief("23399")["status"], "unknown")
        self.assertEqual(self.brief("")["status"], "invalid")
        self.s.upsert("names", [dict(code="2317", market="sii", name="測試公司")])
        self.assertEqual(self.brief("測試公司")["status"], "ambiguous")
        self.assertEqual(self.brief("2317")["status"], "missing")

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
            for options in ({}, {"mode": "brief", "fetch": True}, {"mode": "plain"}):
                req = json.dumps(dict(tool="uanalyze_stock_card", args=dict(stock_code="2330", **options)))
                with patch("sys.stdin", io.StringIO(req)), redirect_stdout(io.StringIO()) as out, \
                     patch("holdings.executive_brief.read_brief", lambda q: read_brief(q, db)):
                    bridge.handle_request()
                self.assertEqual(out.getvalue().strip(), reply["text"])

    def test_short_history_not_five_years(self):
        end = dt.date.today()
        self.s.upsert("per", [dict(code="2317", date=(end-dt.timedelta(days=i)).isoformat(),
                                   pe=i+1, pb=i+1) for i in range(150)])
        pe = card.pe_position(self.s, "2317")
        for pos in (pe, card.pb_position(self.s, "2317")):
            self.assertTrue(pos["insufficient_history"])
            self.assertIn("不足 3 年", pos["span_label"])
        for cls in ("景氣循環", "快速成長"):
            c = {"pe_pos": pe, "lynch": {"class": cls}}
            self.assertIn("不評貴賤", card.plain_view(c)["valuation_temp"])
            self.assertIsNone(compute_valuation(c)["conditions"][0]["ok"])
        self.assertEqual(card._format_per_span("2023-01-01", "2026-01-01")[::2], (36, False))
        self.assertIn("48 個月", card._format_per_span("2022-01-01", "2026-01-01")[1])

    def test_no_invented_trade_or_time(self):
        provider = quotes.RealtimeQuoteProvider()
        for z, t in [("-", "13:30:00"), ("98", ""), ("98", "25:00:00"), ("98", "13:30:00")]:
            item = dict(c="2330", z=z, t=t, d="20261224", w="90", y="100", b="92", a="93")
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
        with patch.object(provider, "_fetch_twse_tpex_mis", return_value=quote), \
             patch.object(provider, "_fetch_yahoo_tw_stocklist", return_value=None), \
             patch.object(provider, "_fetch_yahoo_chart", return_value=quote):
            with self.assertRaisesRegex(quotes.RealtimePriceGuardError, "目前沒有成交資料"):
                provider.get_quote("2330")

    def test_backup_trade_requires_time_and_preserves_source(self):
        provider = quotes.RealtimeQuoteProvider()
        with patch("urllib.request.urlopen") as request:
            item = dict(symbol="2330.TW", price=98, previousClose=100)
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
        doc = dict(date="20261224", stat="OK",
                   fields=["證券代號", "外資買賣超股數", "投信買賣超股數", "自營商買賣超股數", "三大法人買賣超股數"],
                   data=[["2330", "100", "250", "-50", "300"]])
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
        with self.assertRaises(ValueError):
            parse()

    def test_bad_t86_keeps_old_values(self):
        http = MagicMock()
        src = sources.MarketSource(http=http)
        for day, amount in [("20261223", "1"), ("20261224", "")]:
            doc = dict(date=day, stat="OK",
                       fields=["證券代號", "外資買賣超股數", "投信買賣超股數", "自營商買賣超股數", "三大法人買賣超股數"],
                       data=[["2330", "1", "0", "0", amount]])
            http.fetch.return_value = json.dumps(doc).encode(), {}
            with self.assertRaises(ValueError):
                update.reconcile_t86(self.s, src, DAY, DAY+dt.timedelta(days=4))
            self.assertEqual(self.s.series("insti", "2330")[-1]["total"], -1.234)
            self.assertFalse(self.s.fetched("t86_final", "sii", ISO))


if __name__ == "__main__":
    unittest.main(verbosity=2)
