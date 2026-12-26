"""UAnalyze 阿姨版（Aunt Edition）與 Streamable HTTP 唯讀入口離線單元測試（100% 離線、不碰正式資料庫）。"""
from __future__ import annotations

import datetime as dt
import http.client
import io
import secrets
from unittest.mock import patch
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import aunt_edition as ae
from holdings import aunt_http_mcp as ahttp
from holdings.store import Store


def _seed_sample_db(db_path: Path, *, latest_date: str = "2026-12-24") -> None:
    st = Store(db_path)
    try:
        st.upsert(
            "names",
            [
                {"code": "2330", "market": "sii", "name": "台積電"},
                {"code": "2317", "market": "sii", "name": "鴻海"},
                {"code": "2337", "market": "sii", "name": "旺宏"},
                {"code": "2412", "market": "sii", "name": "中華電"},
                {"code": "2002", "market": "sii", "name": "中鋼"},
                {"code": "0050", "market": "sii", "name": "元大台灣50"},
                {"code": "0056", "market": "sii", "name": "元大高股息"},
                {"code": "030001", "market": "sii", "name": "台積電權證測試"},
            ],
        )
        base = dt.date.fromisoformat(latest_date)
        quotes = []
        insti = []
        per_rows = []
        for back in range(25):
            d = (base - dt.timedelta(days=back)).isoformat()
            quotes.append({"code": "2330", "date": d, "market": "sii", "open": 2100, "high": 2130, "low": 2090, "close": 2120.0 - back, "volume": 30000, "src": "test"})
            quotes.append({"code": "2317", "date": d, "market": "sii", "open": 220, "high": 226, "low": 219, "close": 225.0, "volume": 50000, "src": "test"})
            quotes.append({"code": "2412", "date": d, "market": "sii", "open": 169, "high": 171, "low": 168, "close": 170.0, "volume": 12000, "src": "test"})
            quotes.append({"code": "0050", "date": d, "market": "sii", "open": 89, "high": 90, "low": 88, "close": 89.25, "volume": 80000, "src": "test"})
            quotes.append({"code": "0056", "date": d, "market": "sii", "open": 44.5, "high": 45.0, "low": 44.2, "close": 44.76, "volume": 90000, "src": "test"})
            insti.append({"code": "2317", "date": d, "foreign_net": 1200.0, "trust": 300.0, "dealer": -50.0, "total": 1450.0, "src": "test"})
            insti.append({"code": "0050", "date": d, "foreign_net": -500.0, "trust": 100.0, "dealer": 0.0, "total": -400.0, "src": "test"})
            insti.append({"code": "0056", "date": d, "foreign_net": -200.0, "trust": 50.0, "dealer": 0.0, "total": -150.0, "src": "test"})
        per_rows.append({"code": "2330", "date": latest_date, "pe": 21.5, "pb": 6.2, "yield": 1.8, "src": "test"})
        per_rows.append({"code": "2412", "date": latest_date, "pe": 31.1, "pb": 3.4, "yield": 3.06, "src": "test"})
        per_rows.append({"code": "0056", "date": latest_date, "pe": None, "pb": None, "yield": 6.5, "src": "test"})
        st.upsert("market_quotes", quotes)
        st.upsert("insti", insti)
        st.db.executemany("INSERT OR REPLACE INTO fetch_log VALUES('aunt_insti','sii',?,3,'test')",
                          [(row["date"],) for row in quotes])
        st.db.commit()
        st.upsert("per", per_rows)
        st.upsert(
            "corporate_events",
            [
                {"code": "2330", "event_date": "2026-12-10", "event_type": "ex_dividend", "name": "台積電", "title": "除權息預告（息）", "detail": "現金股利 7.00 元", "extra": "{}", "src": "test"},
            ],
        )
        # 刻意放入私有表列，測試隔離與公開副本重建會徹底排除
        st.upsert("prices", [{"code": "2330", "date": latest_date, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1, "src": "private_holding"}])
        st.upsert(
            "ua_consensus_history",
            [
                {
                    "code": "2330", "asof": latest_date, "source_kind": "test", "name": "台積電",
                    "sub_industry": "晶圓代工", "curr_year": "2026", "next_year": "2027",
                    "eps_curr_y": 100.0, "eps_next_y": 120.0, "g_curr_pct": 20.0, "g_next_pct": 20.0,
                    "cagr_3y_pct": 20.0, "est_date": latest_date, "rev_12m_yoy_pct": 30.0,
                    "inv_qoq_pct": 0.0, "cl_qoq_pct": 0.0, "source_tier": "ua_private_data", "src": "private",
                }
            ],
        )
    finally:
        st.db.close()


class TestAuntCorrections(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.db = Path(td.name) / "aunt_public.db"
        _seed_sample_db(self.db)
        self.s = Store(self.db)
        self.addCleanup(self.s.db.close)
        self.pub = ae._PublicOnlyStore(self.s)

    def test_evidence_gaps(self):
        answer = ae.aunt_stock_check(self.pub, "2317")
        self.assertNotIn("融資平穩", answer)
        self.assertNotIn("明顯紅燈", answer)
        self.assertNotIn("外資與大戶動向分歧", answer)
        self.assertIn("沒檢查融資、年線", answer)
        self.assertIn("共 25 筆", ae.aunt_stock_check(self.pub, "0050"))
        self.assertNotIn("現金殖利率", ae.aunt_dividend_info(self.pub, "2412"))

    def test_separate_rights_do_not_count_as_cash(self):
        from holdings import aunt_reconcile as ar
        doc = dict(stat="OK", tables=[dict(
            fields=["除權息日期", "代號", "名稱", "權/息", "現金股利", "每仟股無償配股"],
            data=[["115/12/10", "2317", "鴻海", "除息", "2", "0"],
                  ["115/12/15", "2317", "鴻海", "除權", "0", "30"]])])
        self.assertEqual(ar._cash_events(self.s.db, json.dumps(doc).encode(), "test", otc=True), 1)
        self.s.mark("aunt_dividends", "sii", "2026-12-24", 1)
        with patch.object(ae.dt, "date", wraps=dt.date) as clock:
            clock.today.return_value = clock.fromisoformat("2026-12-27")
            answer = ae.aunt_dividend_info(self.pub, "2317")
        self.assertIn("查到 1 次除息", answer)
        self.assertIn("2026-12-15 單獨除權，每千股無償配 30 股", answer)
        px = self.pub.series("market_quotes", "2317", 21)
        self.assertEqual(ae._market_returns(self.pub, px, "2317"), (None, None))

    def test_normalize_and_deduplicate(self):
        result = ae.aunt_stock_check_batch(self.pub, ["２３３０", "台積電", "鴻海"])
        self.assertIn("共查 2 檔", result)
        self.assertIn("重複只算一次", result)
        self.assertIn("0050 元大台灣50", ae.aunt_find_stock(self.pub, "50"))
        self.assertIn("跨日", ae._etf_type("00001L", "測試正2"))
        self.assertIn("反向", ae._etf_type("00001R", "測試反1"))

    def test_delisted_name_before_substring(self):
        self.s.upsert("corporate_events", [dict(code="7777", event_type="delisted",
                       event_date="2024-01-01", name="積電", title="終止上市")])
        for term in ("7777", "積電"):
            result = ae.aunt_find_stock(self.pub, term)
            self.assertIn("7777", result)
            self.assertIn("終止上市", result)
            self.assertNotIn("2330", result)

    def test_lag_keeps_audited_cash(self):
        self.s.upsert("market_quotes", [dict(code="2330", date="2026-12-28", close=2125)])
        self.assertIn("歷史配息也未核實", ae.aunt_dividend_info(self.pub, "2317"))
        self.s.mark("aunt_dividends", "sii", "2026-12-28", 1)
        self.s.upsert("corporate_events", [dict(code="2317", event_date="2026-07-01",
                      event_type="ex_dividend", title="證交所除息結果", extra=json.dumps({"cash_dividend": 3.5}))])
        with patch.object(ae.dt, "date", wraps=dt.date) as clock:
            clock.today.return_value = clock.fromisoformat("2026-12-29")
            result = ae.aunt_dividend_info(self.pub, "2317")
        self.assertIn("3.5 元", result)
        self.assertIn("行情落後", result)
        self.assertNotIn("交易所殖利率", result)

    def test_suspension_requires_same_day_and_no_signal_from_missing_rows(self):
        from holdings import aunt_reconcile as ar
        data = json.dumps([dict(Date="1151224", SecuritiesCompanyCode="2002", CompanyName="中鋼",
                                SuspensionOfTrading="Ｙ")]).encode()
        with self.assertRaises(ValueError):
            list(ar._supplement_rows("otc_status", data, "2026-12-23"))
        code, day, name, status, _ = next(ar._supplement_rows("otc_status", data, "2026-12-24"))
        self.s.upsert("corporate_events", [dict(code=code, event_date=day, name=name, detail=status,
                                               event_type="otc_status", title="otc_status")])
        answer = ae.aunt_chips_check(self.pub, code)
        self.assertIn("停止交易", answer)
        self.assertIn("5 天日報未列", answer)
        self.assertNotIn("持平", answer)
        self.s.mark("aunt_insti", "sii", day, 0)
        self.assertIn("沒檢查法人進出", ae.aunt_chips_check(self.pub, code))

    def test_payment_contract(self):
        from holdings import aunt_reconcile as ar
        page = ("<th>證券代號</th><th>證券簡稱</th><th>除息交易日</th><th>收益分配基準日</th>"
                "<th>收益分配發放日</th><th>收益分配金額</th><tr><td>0050</td><td>基金</td><td>115年01月10日</td>"
                "<td>115年01月15日</td><td>115年02月02日</td><td>1.5</td></tr>")
        self.assertEqual(list(ar._payment_rows(page.encode()))[0][3], "2026-02-02")
        blank = next(ar._payment_rows(page.replace(">1.5<", "><").encode()))
        self.assertEqual((blank[3], json.loads(blank[4])["cash"]), ("2026-02-02", None))
        self.assertFalse(list(ar._payment_rows(page.replace("115年02", "114年02").encode())))
        with self.assertRaises(ValueError):
            list(ar._payment_rows(page.replace("發放日", "其他").encode()))

    def test_otc_payments_use_actual_pay_date_and_merge_announcements(self):
        from holdings import aunt_reconcile as ar
        row = dict(stockNo="0050", stockName="測試基金", divDate="115年12月18日",
                   inBaseDate="115年12月24日", inDate="116年01月15日", amount="0.213")
        empty = dict(row, amount="")
        for records in ([row, empty], [empty, row]):
            result = list(ar._payment_rows(json.dumps(records).encode(), otc=True))
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0][:4], ("0050", "2026-12-18", "測試基金", "2027-01-15"))
            self.assertEqual(json.loads(result[0][4]), {"cash": 0.213})
        for change in (dict(amount="0.32"), dict(inDate="116年01月16日")):
            with self.assertRaisesRegex(ValueError, "PAY_CONFLICT"):
                list(ar._payment_rows(json.dumps([row, dict(row, **change)]).encode(), otc=True))
        for change in (dict(inDate="115年12月17日"), dict(amount="0"), dict(amount="NaN"), dict(stockNo="2317")):
            self.assertFalse(list(ar._payment_rows(json.dumps([dict(row, **change)]).encode(), otc=True)))

    def test_otc_supplement_to_answer(self):
        from holdings import aunt_reconcile as ar
        http = ar.PublicHttp(cache_dir=self.db.parent / "cache")
        row = dict(stockNo="0050", stockName="測試基金", divDate="115年12月18日",
                   inDate="116年01月15日", amount="0.213")
        url = ar.SUPPLEMENTS["otc_etf_pay"]
        self.s.db.execute("UPDATE names SET market='otc' WHERE code='0050'")
        self.s.mark("aunt_dividends", "otc", "2026-12-24", 1)
        with patch.object(ae.dt, "date", wraps=dt.date) as clock, patch.object(http, "_request") as request:
            clock.today.return_value = clock.fromisoformat("2026-12-27")
            request.side_effect = lambda u, *a, **kw: json.dumps([row]).encode() if u == url else b"[]"
            self.assertEqual(ar._supplements(self.s.db, http, "2026-12-24")["otc_etf_pay"], 1)
            bodies = [call.args[2] for call in request.call_args_list if call.args[0] == url]
            self.assertEqual(bodies, [b"stkNo=&startDate=20240101&endDate=20261231&lang=zh-tw"])
            self.assertIn(ar.SUPPLEMENTS["etf_pay"] + "?stkNo=&startDate=2024&endDate=2026",
                          [call.args[0] for call in request.call_args_list])
            answer = ae.aunt_dividend_info(self.pub, "0050")
            lead = answer.splitlines()[2]
            for word in ("不同天", "2026-12-18", "每單位配息 0.213 元", "2027-01-15", "實際入帳"):
                self.assertIn(word, lead)
            self.assertNotIn("查不到", answer)
            self.s.upsert("corporate_events", [dict(code="0050", event_type="ex_dividend",
                          title="櫃買中心除息結果", event_date="2026-12-18", extra=json.dumps({"cash_dividend": 0.2}))])
            conflict = ae.aunt_dividend_info(self.pub, "0050")
            self.assertIn("0.2 元", conflict)
            self.assertNotIn("2027-01-15", conflict)

    def test_bad_otc_payment_post_is_not_cached(self):
        from holdings import aunt_reconcile as ar
        http = ar.PublicHttp(cache_dir=self.db.parent / "cache")
        url = ar.SUPPLEMENTS["otc_etf_pay"]
        row = dict(stockNo="00999D", stockName="測試基金", divDate="115年12月18日",
                   inDate="116年01月15日", amount="0.213")
        replies = iter([b"<html>maintenance</html>", json.dumps([row]).encode()])
        with patch.object(http, "_request", side_effect=lambda u, *a, **kw: next(replies) if u == url else b"[]"):
            self.assertIsNone(ar._supplements(self.s.db, http, "2026-12-24")["otc_etf_pay"])
            self.assertEqual(ar._supplements(self.s.db, http, "2026-12-24")["otc_etf_pay"], 1)

    def test_blank_amount_is_not_zero_or_a_historical_distribution(self):
        self.s.mark("aunt_dividends", "sii", "2026-12-24", 1)
        self.s.upsert("corporate_events", [dict(code="0056", event_type="etf_pay", title="etf_pay",
                      event_date=day, detail=paid, extra='{"cash":null}')
                      for day, paid in [("2026-12-10", "2026-12-20"), ("2027-01-04", "2027-01-28")]])
        with patch.object(ae.dt, "date", wraps=dt.date) as clock:
            clock.today.return_value = clock.fromisoformat("2026-12-27")
            answer = ae.aunt_dividend_info(self.pub, "0056")
        for word in ("2027-01-04", "2027-01-28", "金額待確認"):
            self.assertIn(word, answer)
        for word in ("配息 0 元", "2026-12-10", "這個我查不到"):
            self.assertNotIn(word, answer)

    def test_old_etf_announcements_only_for_exact_dividend_lookup(self):
        self.s.mark("aunt_dividends", "otc", "2026-12-24", 1)
        self.s.upsert("corporate_events", [dict(code="00888B", event_type="otc_etf_pay", title="otc_etf_pay",
                      name="", event_date=day, detail=paid, extra='{"cash":0.52}')
                      for day, paid in [("2026-06-10", "2026-07-02"), ("2027-01-04", "2027-01-28")]])
        with patch.object(ae.dt, "date", wraps=dt.date) as clock:
            clock.today.return_value = clock.fromisoformat("2026-12-27")
            answer = ae.aunt_dividend_info(self.pub, "００８８８ｂ")
            for word in ("公告未列簡稱", "現行名冊未列", "2026-06-10", "0.52 元", "2026-07-02", "未核實除息結果"):
                self.assertIn(word, answer)
            self.assertNotIn("2027-01-28", answer)
            self.assertNotIn("2026-07-02", ae.aunt_dividend_info(self.pub, "888B"))
            self.assertIn("查無此股", ae.aunt_find_stock(self.pub, "00888B"))
            self.s.upsert("corporate_events", [dict(code="00888B", event_type="etf_pay", title="etf_pay",
                          name="另一檔", event_date="2026-01-10", detail="2026-02-02", extra='{"cash":0.71}')])
            self.assertIn("查無此股", ae.aunt_dividend_info(self.pub, "00888B"))

    def test_official_delta_and_zero_trade(self):
        from holdings import aunt_reconcile as ar
        fields = ["證券代號", "證券名稱", "成交股數", "漲跌(+/-)", "漲跌價差"]
        data = [["2317", "鴻海", "10", "<p>-</p>", "5.00"], ["2002", "中鋼", "0", "", "--"]]
        ar._quote_facts(self.s.db, json.dumps({"tables": [dict(fields=fields, data=data)]}).encode(),
                        "2026-12-24", "sii")
        with patch.object(ae, "_taipei_now", return_value=dt.datetime(2026, 12, 27)):
            self.assertIn("-2.17%", ae.aunt_realtime_price(self.pub, "2317"))
        self.assertIn("成交 0 股", ae.aunt_find_stock(self.pub, "2002"))
        data = [["2002", "中鋼", "42", "", "0.00", "--"]]
        ar._quote_facts(self.s.db, json.dumps({"tables": [dict(fields=fields + ["收盤價"], data=data)]}).encode(),
                        "2026-12-24", "sii")
        self.assertIn("成交 42 股，日報未列收盤價", ae.aunt_find_stock(self.pub, "2002"))

    def test_windows_and_revenue(self):
        self.s.upsert("revenue", [dict(code="2317", date="2026-11", yoy=10, cum_yoy=-2)])
        result = ae.aunt_stock_check(self.pub, "2317")
        self.assertIn("單月營收年增+10.00%", result)
        self.assertIn("累計營收年增-2.00%", result)
        self.assertIn("最近一天投信買超 300 張、自營商賣超 50 張", ae.aunt_chips_check(self.pub, "2317"))
        self.assertIn("外資近 5 個交易日", ae.aunt_compare_stocks(self.pub, "0050", "0056"))
        px = self.pub.series("market_quotes", "0050", 21)
        self.assertEqual(ae._market_returns(self.pub, px, "0050"), (None, None))
        self.s.mark("aunt_dividends", "sii", "2026-12-24", 1)
        self.assertEqual(ae._market_returns(self.pub, px, "0050"), (0, None))
        self.s.upsert("corporate_events", [dict(code="0050", event_type="ex_dividend",
                      title="證交所除息結果", event_date="2026-12-20", extra=json.dumps({"cash_dividend": 1}))])
        self.assertEqual(ae._market_returns(self.pub, px, "0050"), (1.12, None))
        self.assertEqual(ae._market_returns(self.pub, px[1:], "0050"), (None, None))

    def test_unverified_otc(self):
        self.s.db.execute("UPDATE names SET market='otc' WHERE code='2317'")
        for fn in [ae.aunt_dividend_info, ae.aunt_stock_check, ae.aunt_chips_check]:
            txt = fn(self.pub, "2317")
            self.assertIn("還答不準", txt)
            self.assertNotIn("24,000", txt)
        self.assertNotIn("24,000", ae.aunt_compare_stocks(self.pub, "2317", "2330"))

    def test_unverified_mixed(self):
        self.s.upsert("crash_adj", [dict(code="2317", date="2026-07-02", kind="ex", factor=1.1)])
        self.assertIn("還答不準", ae.aunt_dividend_info(self.pub, "2317"))

    def test_financial_and_loss(self):
        for code, sector, eps in [("2317", "fh", 1), ("2330", "general", -1)]:
            self.s.upsert("fin_market", [dict(code=code, sector_type=sector, date="2026Q2", eps_q=eps)])
            txt = ae.aunt_stock_check(self.pub, code)
            if sector == "fh":
                self.assertIn("毛利率不適合套在金控", txt.splitlines()[1])
                self.assertIn("資本適足性", txt.splitlines()[1])
                self.assertEqual(txt.count("毛利率"), 1)
            else:
                self.assertNotIn("毛利率", txt)
            for x in ["單季毛利率", "高速成長", "本業獲利佔比", "公司負債比例", "同業本益比"]:
                self.assertNotIn(x, txt)
        self.assertNotIn("單季毛利率", ae.aunt_compare_stocks(self.pub, "2317", "2330"))

    def test_financial_and_etf_scope_before_quotes(self):
        self.s.upsert("fin_market", [dict(code="2317", sector_type="ins", date="2026Q3", eps_q=1)])
        lead = ae.aunt_stock_check(self.pub, "2317").splitlines()[1]
        for word in ("毛利率不適合套在保險業", "保險服務損益", "資本適足性"):
            self.assertIn(word, lead)
        for suffix in ("B", "D", "R", "L", "A"):
            code = "00999" + suffix
            self.s.upsert("names", [dict(code=code, market="sii", name="測試基金")])
            self.s.upsert("market_quotes", [dict(code=code, date="2026-12-24", close=20, volume=100)])
            lead = ae.aunt_stock_check(self.pub, code).splitlines()[2]
            self.assertIn("不能用單一公司的月營收評量整檔基金", lead)
            if suffix in ("B", "D"):
                self.assertIn("發債公司的營收和基金配息", lead)
        for result in (ae.aunt_compare_stocks(self.pub, "0050", "2317"),
                       ae.aunt_stock_check_batch(self.pub, ["0050", "2317"])):
            self.assertIn("毛利率不適合套在保險業", result)
            self.assertIn("不能用單一公司的月營收評量整檔基金", result)

    def test_lag_blocks_direction(self):
        self.s.upsert("market_quotes", [dict(code="2330", date="2026-12-28", close=2125)])
        for fn in [ae.aunt_chips_check, ae.aunt_stock_check, ae.aunt_find_stock, ae.aunt_realtime_price,
                   ae.aunt_dividend_info, lambda s, c: ae.aunt_compare_stocks(s, "2330", c)]:
            txt = fn(self.pub, "2317")
            self.assertIn("落後", txt.splitlines()[0])
            for x in ["買方", "賣方", "本益比", "DCF", "一般股票"]:
                self.assertNotIn(x, txt)

    def test_health_idle(self):
        key = secrets.token_hex(20)
        server = ahttp.create_server(port=0, expected_token=key, db_path=self.db, audit_log_path=None)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        connections = [http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4) for _ in range(9)]
        for c in connections:
            self.addCleanup(c.close)
        for c in connections[:8]:
            c.request("GET", "/health")
            r = c.getresponse()
            self.assertEqual(r.status, 200)
            r.read()
        connections[-1].request("POST", "/mcp", json.dumps(dict(id=1, method="tools/list", jsonrpc="2.0")),
                                {"Content-Type": "application/json", "Authorization": "Bearer " + key})
        r = connections[-1].getresponse()
        self.assertEqual(r.status, 200)
        self.assertEqual(len(json.load(r)["result"]["tools"]), 8)

    def test_market_days(self):
        self.s.db.execute("UPDATE insti SET foreign_net=0 WHERE code='2317' AND date>='2026-12-05'")
        self.s.db.execute("DELETE FROM insti WHERE code='2317' AND date>='2026-12-10'")
        summary = ae._compute_chip_summary(self.pub, "2317")
        self.assertEqual(summary["foreign_20d"], 0)
        self.assertEqual(summary["latest_date"], "2026-12-24")
        self.assertEqual(summary["foreign_streak_days"], 0)
        self.assertEqual(ae._market_returns(self.pub, [
            {"date": "2026-12-24", "close": 10}, {"date": "2026-12-01", "close": 9}], "2317"), (None, None))

    def test_rebuild_waits_for_reader(self):
        dest = self.db.with_name("copy.db")
        ae.rebuild_public_db_atomic(self.db, dest, reconcile=False)
        original = ae.os.replace
        attempts = []
        def retry(src, dst):
            if dst == dest.resolve():
                attempts.append(src)
                if len(attempts) < 3:
                    raise PermissionError
            return original(src, dst)
        with patch.object(ae.os, "replace", side_effect=retry):
            ae.rebuild_public_db_atomic(self.db, dest, reconcile=False)
        self.assertEqual(len(attempts), 3)

    def test_otc_and_mixed(self):
        from holdings import aunt_reconcile as ar
        tp = dict(stat="ok", tables=[dict(fields=["除權息日期", "代號", "名稱", "現金股利", "每仟股無償配股", "權/息"],
                data=[["115/12/16", "00687B", "債券", "0.331", "0", "除息"]])])
        tw = dict(stat="OK", fields=["資料日期", "股票代號", "股票名稱", "權值+息值", "權/息"],
                  data=[["114年07月22日", "2884", "玉山金", "1.527222", "權息"]])
        detail = dict(stat="ok", fields=["股票代號", "(每股配發現金股利)除息", "A. 按普通股股東持股比例每千股無償配股"],
                      data=[["2884 ", "1.2 元／股", "10 股"]])
        ar._cash_events(self.s.db, json.dumps(tp).encode(), "test", otc=True)
        ar._cash_events(self.s.db, json.dumps(tw).encode(), "test", detail=lambda *_: detail)
        rows = {c: json.loads(v) for c, v in self.s.db.execute(
            "SELECT code,extra FROM corporate_events WHERE code IN ('2884','00687B')")}
        self.assertEqual(rows["00687B"]["cash_dividend"], 0.331)
        self.assertEqual(rows["2884"]["cash_dividend"], 1.2)
        self.assertEqual(rows["2884"]["stock_per_1000"], 10)

    def test_fh_ytd_only(self):
        from holdings import aunt_reconcile as ar
        row = {"年度": "115", "季別": "3", "公司代號": "2884", "基本每股盈餘（元）": "1.99"}
        ar._financials(self.s.db, [row])
        r = self.s.series("fin_market", "2884", 1)[0]
        self.assertEqual((r["date"], r["eps_ytd"], r["eps_q"]), ("2026Q3", 1.99, None))

    def test_removed_code_and_missing_day(self):
        from holdings import aunt_reconcile as ar
        src = ar._url("2026-12-24")
        self.s.db.execute("UPDATE insti SET src=? WHERE code='2317' AND date='2026-12-24'", (src,))
        fields = ["代號", "外陸資買賣超股數(不含外資自營商)", "外資自營商買賣超股數",
                  "投信買賣超股數", "自營商買賣超股數", "三大法人買賣超股數"]
        j = dict(stat="OK", date="20261224", fields=fields, data=[["2330", "23000", "1000", "-100", "0", "23900"]])
        ar.reconcile_day(self.s.db, "2026-12-24", json.dumps(j).encode())
        with patch.object(ar.PublicHttp, "fetch", side_effect=TimeoutError):
            result = ar.reconcile_public(self.s.db, self.db.parent)
        self.assertTrue(result["pending"])
        self.assertIn("答不準", ae.aunt_chips_check(self.pub, "2317"))
        self.assertNotIn("買方", ae.aunt_stock_check(self.pub, "2317"))

    def test_otc_rollover(self):
        from holdings import aunt_reconcile as ar
        day = "2026-12-01"
        j = dict(stat="ok", date="20261201", tables=[dict(date="115/12/01", fields=["代號", "名稱"] + ["買進股數", "賣出股數",
                 "買賣超股數"] * 7 + ["三大法人買賣超股數合計"], data=[["2317", "測試"] + ["0"] * 11 +
                 ["49,000"] + ["0"] * 9 + ["49,000"]])])
        ar.reconcile_day(self.s.db, day, json.dumps(j).encode(), otc=True)
        self.s.db.commit()
        other = self.db.with_name("next.db")
        _seed_sample_db(other)
        with sqlite3.connect(other) as con:
            self.addCleanup(con.close)
            ar._carry_forward(con, self.db)
            self.assertEqual(con.execute("SELECT trust FROM insti WHERE code='2317' AND date=?", (day,)).fetchone()[0], 49)

    def test_chunked_request(self):
        key = secrets.token_hex(20)
        server = ahttp.create_server(port=0, expected_token=key, db_path=self.db, audit_log_path=None)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        conn = http.client.HTTPConnection(*server.server_address, timeout=3)
        self.addCleanup(conn.close)
        headers = {"Authorization": "Bearer " + key}
        conn.request("POST", "/mcp", iter([b'{"id":1,', b'"method":"ping"}']), headers, encode_chunked=True)
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        response.read()
        for payload, expected in [(b"40001\r\n", 413), (b"bad!\r\n", 400)]:
            conn.putrequest("POST", "/mcp")
            conn.putheader("Authorization", headers["Authorization"])
            conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders(payload)
            response = conn.getresponse()
            self.assertEqual(response.status, expected)
            response.read()

    def test_confirmed_illiquid_and_delisted(self):
        self.s.upsert("corporate_events", [dict(code="2317", event_type="delisted", name="鴻海",
                                               title="終止上市", event_date="2026-12-24")])
        with patch.object(ae.dt, "date", wraps=dt.date) as clock:
            clock.today.return_value = clock.fromisoformat("2026-12-26")
            self.assertIn("終止上市", ae.aunt_find_stock(self.pub, "2317"))

    def test_pending_details_never_become_cash(self):
        from holdings import aunt_reconcile as ar
        tw = dict(stat="OK", fields=["資料日期", "股票代號", "股票名稱", "權值+息值", "權/息"],
                  data=[["115年07月22日", "2317", "鴻海", "1.527222", "權息"]])
        ar._cash_events(self.s.db, json.dumps(tw).encode(), "test", detail=lambda *_: {})
        with patch.object(ae.dt, "date", wraps=dt.date) as clock:
            clock.today.return_value = clock.fromisoformat("2026-12-26")
            txt = ae.aunt_dividend_info(self.pub, "2317")
        self.assertIn("還答不準", txt)
        self.assertNotIn("1.527222", txt)

    def test_only_cash_events_and_announced_value(self):
        self.s.upsert("crash_adj", [dict(code="0050", date="2025-06-18", kind="etf_split",
                                        pre_close=188.65, ref_price=47.16, factor=4)])
        self.assertNotIn("141.49", ae.aunt_dividend_info(self.pub, "0050"))
        self.s.upsert("crash_adj", [dict(code="2317", date="2026-07-02", kind="ex",
                                        pre_close=248, ref_price=240.82, factor=1.03)])
        self.assertNotIn("7.18", ae.aunt_dividend_info(self.pub, "2317"))

    def test_issuer_calendar(self):
        with patch.object(ae.dt, "date", wraps=dt.date) as clock:
            clock.today.return_value = clock.fromisoformat("2026-12-26")
            txt = ae.aunt_dividend_info(self.pub, "2330")
        for expected in ["2027-03-11", "2027-04-08", "9 元"]:
            self.assertIn(expected, txt)

    def test_official_daily_reconciliation(self):
        from holdings.aunt_reconcile import reconcile_day
        fields = ["代號", "外陸資買賣超股數(不含外資自營商)", "外資自營商買賣超股數",
                  "投信買賣超股數", "自營商買賣超股數", "三大法人買賣超股數"]
        j = dict(stat="OK", date="20261224", fields=fields, data=[["2317", "23000", "1000", "-100", "0", "23900"]])
        def run():
            return reconcile_day(self.s.db, "2026-12-24", json.dumps(j).encode())
        self.assertEqual(run(), 1)
        self.assertEqual(run(), 0)
        self.assertEqual(self.s.series("insti", "2317", 1)[0]["foreign_net"], 24)
        j["date"] = "20261223"
        with self.assertRaises(ValueError):
            run()

    def test_keep_shares_until_display(self):
        self.s.upsert("insti", [dict(code="2330", date="2026-12-24", trust=49574.504)])
        summary = ae._compute_chip_summary(self.pub, "2330")
        self.assertIn("49,575", ae._fmt_lots(summary["trust_20d"]))

    def test_lock_and_recovery(self):
        p = self.db.with_name("locked.db")
        con = sqlite3.connect(p)
        self.addCleanup(con.close)
        con.execute("BEGIN EXCLUSIVE")
        try:
            result = ae.dispatch_aunt_tool("aunt_check_data_status", {}, db_path=p)
            self.assertIn("忙線", result["error"])
        finally:
            con.rollback()
        self.assertIn("text", ae.dispatch_aunt_tool("aunt_check_data_status", {}, db_path=p))

    def test_regime_fields(self):
        self.s.upsert("taiex", [dict(date=f"2026-12-{i:02d}", close=38040.02) for i in range(1, 22)])
        snap = {"synthesis": {"stress_score": 60.0}, "dimensions": {
            "2_breadth_regime": {"taiex": {"last_date": "2026-12-21", "last_close": 38040.02}}}}
        with patch("holdings.regime.compute_regime_snapshot", return_value=snap):
            txt = ae.aunt_market_weather(self.pub)
        self.assertIn("38,040.02", txt)
        self.assertIn("60.0", txt)
        self.assertNotIn("None", txt)

    def test_comparison_metrics(self):
        with patch("holdings.fundamentals.compute_stock_fundamental_profile", return_value={
                "fundamental_metrics": {"gross_margin_q": 66.4, "roe_ttm_pct": 42.5}}):
            txt = ae.aunt_compare_stocks(self.pub, "2330", "2317")
        self.assertIn("66.4%", txt)
        self.assertIn("42.5%", txt)
        self.assertNotIn("越低代表越便宜", txt)

    def test_months_in_all_views(self):
        from holdings import card
        sp = card._format_per_span("2022-12-24", "2026-12-24")[1]
        self.assertIn("48 個月", sp)
        pe = dict(zone="歷史下緣", pct=10, pe=10, p10=8, p25=9, median=11, p75=13,
                  p90=15, span_label=sp, span_months=48)
        c = dict(code="2330", close=2120, pe_pos=pe, lynch={"class": "景氣循環"},
                 dcf={"consensus_cagr": 12}, forward={"eps": 50, "how": "測試"})
        for view in (card.checklist(c, {}), card.kill_switches(c), card.valuation_football_field(c, self.pub)):
            self.assertNotIn("近 5 年", str(view))
            self.assertIn("48 個月", str(view))
        pe["insufficient_history"] = True
        self.assertIsNone(next(i for i in card.checklist(c, {}) if i["name"] == "本益比位置")["ok"])

    def test_bond_and_individual_dates(self):
        self.s.upsert("names", [dict(code="00679B", name="元大美債20年", market="sii")])
        txt = ae.aunt_stock_check(self.pub, "00679B")
        self.assertIn("債券 ETF", txt)
        self.assertNotIn("一籃子股票", txt)
        self.s.upsert("market_quotes", [dict(code="2330", date="2026-12-28", close=2125)])
        txt = ae.aunt_compare_stocks(self.pub, "2317", "2330")
        self.assertIn("2317 行情 2026-12-24", txt)
        self.assertIn("落後", txt)
        self.assertNotIn("代表市場信心轉弱", ae.aunt_stock_check(self.pub, "2317"))

    def test_no_local_override_or_snapshot(self):
        with patch("holdings.card.OVERRIDE_F") as path, patch("holdings.card._load_regime_context") as context:
            path.exists.return_value = False
            ae.aunt_stock_check(self.pub, "2317")
            path.exists.assert_not_called()
            context.assert_not_called()

    def test_daily_update_default(self):
        with patch.object(ae, "DEFAULT_PUBLIC_DB", self.db), patch("holdings.update.run", return_value={}) as run:
            self.assertEqual(ae.run_aunt_daily_update(log_path=self.db.with_suffix(".log")), 0)
            self.assertEqual(run.call_args.kwargs["store"].path, self.db)
        self.assertTrue((self.db.parent / "aunt_update_status.json").exists())

    def test_busy_is_not_empty(self):
        with patch.object(ae, "open_public_store", side_effect=sqlite3.OperationalError("database is locked")):
            r = ae.dispatch_aunt_tool("aunt_check_data_status", {}, db_path=self.db)
        self.assertIn("忙線", r["error"])
        raw, _ = ae.open_public_store(self.db)
        self.addCleanup(raw.db.close)
        self.assertLessEqual(raw.db.execute("pragma busy_timeout").fetchone()[0], 2000)

    def test_bounded_server(self):
        server = ahttp.create_server(port=0, expected_token=secrets.token_hex(20), audit_log_path=None)
        self.addCleanup(server.server_close)
        self.assertLessEqual(server.max_workers, 12)
        self.assertTrue(all(server.slots.acquire(False) for _ in range(server.max_workers)))
        self.assertFalse(server.slots.acquire(False))


class TestAuntEditionLogic(unittest.TestCase):
    def test_trade_requires_actual_price_and_time(self):
        with tempfile.TemporaryDirectory() as td, self.subTest(case="MIS"):
            db = Path(td) / "market.db"
            _seed_sample_db(db)
            raw, pub = ae.open_public_store(db)
            for z, t in [("-", "10:15:00"), ("92", ""), ("92", "bad"), ("92", "10:15:00")]:
                item = dict(c="2317", z=z, w="90", y="100", t=t, d="20261224", b="91_")
                with self.subTest(z=z, t=t), patch("urllib.request.urlopen", side_effect=lambda *a, **k:
                        io.BytesIO(json.dumps({"msgArray": [item]}).encode())), patch.object(
                            ae, "_taipei_now", create=True, return_value=dt.datetime(2026, 12, 24, 10, 16)):
                    txt = ae.aunt_realtime_price(pub, "2317")
                    if z == "92" and t == "10:15:00":
                        self.assertIn("92.0", txt)
                        self.assertIn(t, txt)
                    else:
                        self.assertIn("目前沒有成交資料", txt)
                        self.assertIn("225", txt)
                        self.assertIn("2026-12-24", txt)
                        self.assertNotIn("13:30", txt)
            with patch.object(ae, "_taipei_now", create=True, return_value=dt.datetime(2026, 12, 26)), patch(
                    "urllib.request.urlopen", side_effect=TimeoutError) as remote:
                self.assertIn("目前沒有成交資料", ae.aunt_realtime_price(pub, "2317"))
                remote.assert_not_called()
            raw.db.close()

    def test_public_update_error(self):
        s = Store(":memory:")
        self.addCleanup(s.db.close)
        with patch.object(ae, "_load_update_status", return_value={
                "ok": False, "error": "local-private-marker", "finished_at": "2026-12-24T18:31:00"}):
            txt = ae.aunt_check_data_status(s)
            self.assertNotIn("local-private-marker", txt)
            self.assertIn("UPDATE_FAILED", txt)
            self.assertIn("18:31:00", txt)

    def test_refusal_closes_and_reconnects(self):
        key = secrets.token_hex(20)
        for status in (401, 413, 429):
            with self.subTest(status=status):
                server = ahttp.create_server(port=0, expected_token=key, rate_limit_max=1 if status == 429 else 2, audit_log_path=None)
                threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
                conn = http.client.HTTPConnection(*server.server_address, timeout=3)
                def post(headers):
                    conn.request("POST", "/mcp", '{"id":1,"method":"ping"}', headers)
                    response = conn.getresponse()
                    response.read()
                    return response
                valid = {"Authorization": "Bearer " + key}
                try:
                    if status == 429:
                        self.assertEqual(post(valid).status, 200)
                    headers = {} if status == 401 else dict(valid)
                    if status == 413:
                        headers["Content-Length"] = str(ahttp.MAX_POST_BYTES + 1)
                    response = post(headers)
                    self.assertEqual(response.status, status)
                    self.assertTrue(response.will_close)
                    self.assertEqual(post(valid).status, 429 if status == 429 else 200)
                finally:
                    conn.close()
                    server.shutdown()
                    server.server_close()

    def test_resolve_chinese_alias_and_bad_code(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "pub.db"
            _seed_sample_db(db)
            raw, pub = ae.open_public_store(db)
            try:
                self.assertEqual(ae.resolve_stock_query(pub, "台積電")["code"], "2330")
                self.assertEqual(ae.resolve_stock_query(pub, "海公公")["code"], "2317")
                self.assertEqual(ae.resolve_stock_query(pub, "高股息")["code"], "0056")
                miss = ae.resolve_stock_query(pub, "23399")
                self.assertFalse(miss["found"])
                self.assertTrue(any(s["code"] == "2330" for s in miss["suggestions"]))
                # 錯代號查個股體檢絕不可印出「屬於資料還不夠齊全的公司」
                txt = ae.aunt_stock_check(pub, "23399")
                self.assertIn("查無此股", txt)
                self.assertNotIn("屬於資料還不夠齊全的公司", txt)
            finally:
                raw.db.close()

    def test_empty_and_stale_db_protection(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. 空資料庫絕不可誤報「穩健多頭」
            raw_empty, pub_empty = ae.open_public_store(Path(td) / "nonexistent.db")
            try:
                w_txt = ae.aunt_market_weather(pub_empty)
                self.assertIn("資料不足", w_txt)
                self.assertNotIn("穩健多頭", w_txt)
            finally:
                raw_empty.db.close()

            # 2. 過期資料庫與更新失敗狀態必須明確揭露
            stale_db = Path(td) / "stale.db"
            _seed_sample_db(stale_db, latest_date="2026-12-01")
            st_file = Path(td) / "status.json"
            st_file.write_text(json.dumps({"ok": False, "finished_at": "2026-12-25T18:45:00", "error": "timeout"}), encoding="utf-8")
            raw_s, pub_s = ae.open_public_store(stale_db)
            try:
                fresh = ae.check_db_freshness(pub_s, today=dt.date(2026, 12, 26), status_path=st_file)
                self.assertTrue(fresh["stale"])
                self.assertTrue(fresh["last_update_failed"])
                self.assertTrue(any("資料已過期" in w for w in fresh["warnings"]))
                self.assertTrue(any("上次自動更新沒有成功" in w for w in fresh["warnings"]))
            finally:
                raw_s.db.close()

    def test_public_isolation_etf_and_dividend_honesty(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "pub.db"
            _seed_sample_db(db)
            raw, pub = ae.open_public_store(db)
            try:
                # 私有表強制為空
                self.assertEqual(pub.series("prices", "2330"), [])
                self.assertEqual(pub.series("ua_consensus_history", "2330"), [])

                # ETF 專卡與 ETF 比較不比毛利率／ROIC／F-Score
                etf_card = ae.aunt_stock_check(pub, "0056")
                self.assertIn("ETF", etf_card)
                self.assertIn("不適用", etf_card)
                etf_cmp = ae.aunt_compare_stocks(pub, "0050", "0056")
                self.assertIn("不能拿一般公司的毛利率", etf_cmp)
                self.assertNotIn("單季毛利率（賺錢空間）", etf_cmp)

                # 中華電不被歸為 AI 硬體零組件製造
                cht_card = ae.aunt_stock_check(pub, "中華電")
                self.assertIn("電信防禦", cht_card)
                self.assertNotIn("AI 硬體零組件", cht_card)

                # 配息發放日誠實說查不到並附去哪看
                div_txt = ae.aunt_dividend_info(pub, "0056")
                self.assertIn("這個我查不到", div_txt)
                self.assertIn("發行投信官網", div_txt)
            finally:
                raw.db.close()

    def test_short_pe_history_never_claims_5y_or_cheap(self):
        """只有 15 個月日頻 PE（>=120 筆但 < 36 個月）時，不可硬寫「過去 5 年」也不可判「偏便宜／偏貴」。"""
        from holdings import card as cd

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "short_pe.db"
            st = Store(db)
            try:
                st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}])
                start = dt.date(2025, 9, 17)
                per_rows = []
                mq_rows = []
                for i in range(160):
                    d = (start + dt.timedelta(days=i * 2)).isoformat()
                    pe_v = 21.5 if i == 159 else 25.0 + (i % 8)
                    per_rows.append({"code": "2330", "date": d, "pe": pe_v, "pb": 7.5, "yield": 1.2, "src": "test"})
                    mq_rows.append({"code": "2330", "date": d, "market": "sii", "open": 2100, "high": 2130, "low": 2090, "close": 2120, "volume": 20000, "src": "test"})
                st.upsert("per", per_rows)
                st.upsert("market_quotes", mq_rows)
            finally:
                st.db.close()

            raw, pub = ae.open_public_store(db)
            try:
                pe = cd.pe_position(pub, "2330")
                self.assertIsNotNone(pe)
                self.assertTrue(pe["insufficient_history"])
                self.assertIn("不足 3 年", pe["span_label"])
                self.assertNotIn("近 5 年", pe["span_label"])
                txt = ae.aunt_stock_check(pub, "台積電")
                self.assertIn("不足 3 年", txt)
                self.assertIn("歷史資料不足（不評貴賤）", txt)
                self.assertNotIn("比過去 5 年多數時候便宜", txt)
                self.assertNotIn("歷史偏低區", txt)
            finally:
                raw.db.close()

    def test_rebuild_public_db_atomic_strips_private_tables(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src.db"
            dst = Path(td) / "aunt_public.db"
            st_f = Path(td) / "status.json"
            _seed_sample_db(src)
            # 額外寫入一筆 2022 年的 per，確認精簡重建完整保留 5 年 per 不被截斷
            st_src = Store(src)
            try:
                st_src.upsert("per", [{"code": "2330", "date": "2022-10-31", "pe": 13.27, "pb": 4.05, "yield": 2.82, "src": "https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?date=20221031"}])
            finally:
                st_src.db.close()
            res = ae.rebuild_public_db_atomic(src, dst, status_path=st_f, reconcile=False)
            self.assertTrue(res["ok"])
            self.assertTrue(dst.exists())
            con = sqlite3.connect(str(dst))
            try:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 0)
                self.assertEqual(con.execute("SELECT COUNT(*) FROM ua_consensus_history").fetchone()[0], 0)
                self.assertGreater(con.execute("SELECT COUNT(*) FROM market_quotes").fetchone()[0], 0)
                old_per = con.execute("SELECT pe FROM per WHERE code='2330' AND date='2022-10-31'").fetchone()
                self.assertIsNotNone(old_per)
                self.assertAlmostEqual(old_per[0], 13.27, places=2)
            finally:
                con.close()
            st_obj = json.loads(st_f.read_text(encoding="utf-8"))
            self.assertTrue(st_obj["ok"])


class TestAuntHttpMcpSecurity(unittest.TestCase):
    def _post_raw(self, url: str, body: dict, headers: dict[str, str] | None = None) -> tuple[int, dict]:
        req = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", **(headers or {})},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            return e.code, (json.loads(raw) if raw else {})

    def test_auth_whitelist_ratelimit_and_audit_redaction(self):
        token = "test_secret_token_aunt_20261226_xyz"
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "aunt_public.db"
            audit = Path(td) / "audit.log"
            _seed_sample_db(db)
            srv = ahttp.create_server(
                host="127.0.0.1",
                port=0,
                expected_token=token,
                db_path=db,
                rate_limit_max=5,
                rate_limit_window_s=60.0,
                audit_log_path=audit,
            )
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            url = f"http://127.0.0.1:{port}/mcp"
            try:
                # 1. 無權杖 → 401
                code1, _ = self._post_raw(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                self.assertEqual(code1, 401)

                # 2. 錯誤權杖 → 401
                code2, _ = self._post_raw(
                    url,
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    headers={"Authorization": "Bearer wrong_token_0000000000"},
                )
                self.assertEqual(code2, 401)

                auth_hdr = {"Authorization": f"Bearer {token}"}

                # 3. initialize 回傳 instructions 與 MCP-Session-Id
                code3, body3 = self._post_raw(
                    url,
                    {"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                    headers=auth_hdr,
                )
                self.assertEqual(code3, 200)
                self.assertIn("台灣繁體中文白話", body3["result"]["instructions"])

                # 4. tools/list 只含 8 支白名單工具，不含私有工具
                code4, body4 = self._post_raw(url, {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}, headers=auth_hdr)
                self.assertEqual(code4, 200)
                names = {t["name"] for t in body4["result"]["tools"]}
                self.assertEqual(names, set(ahttp.ALLOWED_TOOL_NAMES))
                for priv in ("uanalyze_portfolio_review", "uanalyze_consensus_radar", "uanalyze_trade_review", "uanalyze_full_dossier"):
                    self.assertNotIn(priv, names)

                # 5. 呼叫不在白名單的工具 → -32601 拒絕
                code5, body5 = self._post_raw(
                    url,
                    {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "uanalyze_portfolio_review", "arguments": {}}},
                    headers=auth_hdr,
                )
                self.assertEqual(code5, 200)
                self.assertEqual(body5["error"]["code"], -32601)

                # 6. 呼叫白名單工具成功（中文名）
                code6, body6 = self._post_raw(
                    url,
                    {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "aunt_chips_check", "arguments": {"query": "鴻海"}}},
                    headers=auth_hdr,
                )
                self.assertEqual(code6, 200)
                txt6 = body6["result"]["content"][0]["text"]
                self.assertIn("2317 鴻海", txt6)
                self.assertIn("買超", txt6)

                # 7. 第 5 次呼叫（達上限）與第 6 次（觸發 429 限速並附白話 Retry-After）
                code7, _ = self._post_raw(url, {"jsonrpc": "2.0", "id": 7, "method": "ping"}, headers=auth_hdr)
                self.assertEqual(code7, 200)
                req8 = urllib.request.Request(
                    url,
                    data=json.dumps({"jsonrpc": "2.0", "id": 8, "method": "ping"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", **auth_hdr},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx8:
                    urllib.request.urlopen(req8, timeout=5)
                self.assertEqual(ctx8.exception.code, 429)
                self.assertTrue(int(ctx8.exception.headers.get("Retry-After", "0")) >= 1)
                body8 = json.loads(ctx8.exception.read().decode("utf-8"))
                self.assertIn("請等", body8["error"])
                self.assertIn("秒再查", body8["error"])

                # 8. 稽核紀錄存在且絕不包含權杖原文
                log_txt = audit.read_text(encoding="utf-8")
                self.assertNotIn(token, log_txt)
                self.assertIn("tools/call:DENIED:uanalyze_portfolio_review", log_txt)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_auth_fail_rate_limit_stays_strict_and_separate(self):
        """正常查詢上限放寬到 360/分，但錯誤通行碼防猜限速獨立維持嚴格上限（預設 20/分）。"""
        self.assertGreaterEqual(ahttp.DEFAULT_RATE_LIMIT_MAX, 300)
        self.assertLessEqual(ahttp.DEFAULT_AUTH_FAIL_MAX, 30)
        token = "test_secret_token_aunt_authfail_2026"
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "aunt_public.db"
            _seed_sample_db(db)
            srv = ahttp.create_server(
                host="127.0.0.1",
                port=0,
                expected_token=token,
                db_path=db,
                rate_limit_max=360,
                auth_fail_max=3,
                audit_log_path=None,
            )
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{port}/mcp"
            try:
                bad_hdr = {"Authorization": "Bearer wrong_token_guessing_123"}
                for i in range(3):
                    code, _ = self._post_raw(url, {"jsonrpc": "2.0", "id": i, "method": "ping"}, headers=bad_hdr)
                    self.assertEqual(code, 401)
                # 第 4 次錯誤通行碼應觸發防猜 429
                req4 = urllib.request.Request(
                    url,
                    data=json.dumps({"jsonrpc": "2.0", "id": 4, "method": "ping"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", **bad_hdr},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx4:
                    urllib.request.urlopen(req4, timeout=5)
                self.assertEqual(ctx4.exception.code, 429)
                self.assertTrue(int(ctx4.exception.headers.get("Retry-After", "0")) >= 1)
                # 合法權杖不應被錯誤權杖 bucket 封鎖
                ok_code, _ = self._post_raw(
                    url,
                    {"jsonrpc": "2.0", "id": 5, "method": "ping"},
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(ok_code, 200)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_batch_stock_check_via_query_and_queries_and_cap_30(self):
        """aunt_stock_check 支援一次查最多 30 檔（逗號字串或 queries 陣列），並保持單檔行為不變。"""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "aunt_public.db"
            _seed_sample_db(db)
            st = Store(db)
            try:
                st.upsert("fin_market", [
                    {"code": "2317", "sector_type": "fh", "date": "2026Q3", "eps_q": 1.2, "eps_ytd": 3.5},
                ])
            finally:
                st.db.close()

            # 1. 單檔仍走完整體檢
            status1, body1, _, _ = ahttp.process_mcp_jsonrpc(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "aunt_stock_check", "arguments": {"query": "台積電"}}},
                db_path=db,
            )
            self.assertEqual(status1, 200)
            txt1 = body1["result"]["content"][0]["text"]
            self.assertIn("2330 台積電 白話體檢", txt1)
            self.assertNotIn("批次台股白話體檢", txt1)

            # 2. 多檔（逗號分隔：正常股 + ETF + 金融 + 查不到）
            status2, body2, _, _ = ahttp.process_mcp_jsonrpc(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                    "name": "aunt_stock_check",
                    "arguments": {"query": "台積電、0050, 2317, 99999"},
                }},
                db_path=db,
            )
            self.assertEqual(status2, 200)
            self.assertFalse(body2["result"].get("isError"))
            txt2 = body2["result"]["content"][0]["text"]
            self.assertIn("批次台股白話體檢", txt2)
            self.assertIn("2330 台積電", txt2)
            self.assertIn("0050 元大台灣50", txt2)
            self.assertIn("2317 鴻海", txt2)
            self.assertIn("❌ 99999", txt2)
            self.assertIn("好的一點", txt2)
            self.assertIn("注意風險", txt2)
            self.assertIn("資料日期", txt2)

            # 3. queries 陣列超過 30 檔時，查前 30 檔並明確標明未查清單
            many = [f"23{i:02d}" for i in range(10, 42)]  # 32 個不重複項目
            status3, body3, _, _ = ahttp.process_mcp_jsonrpc(
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                    "name": "aunt_stock_check",
                    "arguments": {"queries": many},
                }},
                db_path=db,
            )
            self.assertEqual(status3, 200)
            txt3 = body3["result"]["content"][0]["text"]
            self.assertIn("超過單次 30 檔上限", txt3)
            self.assertIn("2340", txt3)
            self.assertIn("2341", txt3)


class TestAuntReconcileDateAndBlankIsolation(unittest.TestCase):
    """PR #18：上櫃對帳補驗 table.date、單檔空白隔離不波及全市場、今日尚未更新明白提示。"""

    @staticmethod
    def _otc_fields() -> list[str]:
        return ["代號", "名稱"] + ["買進股數", "賣出股數", "買賣超股數"] * 7 + ["三大法人買賣超股數合計"]

    @staticmethod
    def _otc_row(code: str, name: str, f_net: str, t_net: str, d_net: str, tot_net: str) -> list[str]:
        r = [code, name] + ["0"] * 22
        r[10], r[13], r[22], r[23] = f_net, t_net, d_net, tot_net
        return r

    def test_otc_reconcile_rejects_missing_or_mismatched_table_date(self):
        from holdings import aunt_reconcile as ar
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "a.db"
            _seed_sample_db(db)
            st = Store(db)
            try:
                base_row = self._otc_row("8299", "群聯", "100,000", "0", "0", "100,000")
                # 1. 頂層 date 對但 table 缺 date -> 拒收
                j_missing = {"stat": "ok", "date": "20261224", "tables": [{"fields": self._otc_fields(), "data": [base_row]}]}
                with self.assertRaises(ValueError):
                    ar.reconcile_day(st.db, "2026-12-24", json.dumps(j_missing).encode(), otc=True)
                # 2. 頂層 date 對但 table.date 為前一天 -> 拒收
                j_stale = {"stat": "ok", "date": "20261224", "tables": [{"date": "115/12/23", "fields": self._otc_fields(), "data": [base_row]}]}
                with self.assertRaises(ValueError):
                    ar.reconcile_day(st.db, "2026-12-24", json.dumps(j_stale).encode(), otc=True)
                # 3. 兩者皆對（民國斜線與西元斜線均與主程式 _date_any 一致）-> 通過
                j_ok = {"stat": "ok", "date": "20261224", "tables": [{"date": "115/12/24", "fields": self._otc_fields(), "data": [base_row]}]}
                self.assertGreaterEqual(ar.reconcile_day(st.db, "2026-12-24", json.dumps(j_ok).encode(), otc=True), 1)
                j_ok_ce = {"stat": "ok", "date": "20261224", "tables": [{"date": "2026/12/24", "fields": self._otc_fields(), "data": [base_row]}]}
                self.assertEqual(ar.reconcile_day(st.db, "2026-12-24", json.dumps(j_ok_ce).encode(), otc=True), 0)
            finally:
                st.db.close()

    def test_single_blank_row_isolated_without_blocking_other_stocks(self):
        from holdings import aunt_reconcile as ar
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "b.db"
            _seed_sample_db(db)
            st = Store(db)
            try:
                st.upsert("names", [
                    {"code": "9998", "market": "sii", "name": "測試空白"},
                    {"code": "9995", "market": "sii", "name": "測試短列"},
                ])
                st.upsert("market_quotes", [
                    {"code": "9998", "date": "2026-12-24", "market": "sii", "open": 50, "high": 50, "low": 50, "close": 50.0, "volume": 100, "src": "seed"},
                ])
                fields = [
                    "證券代號", "證券名稱",
                    "外陸資買賣超股數(不含外資自營商)", "外資自營商買賣超股數",
                    "投信買賣超股數", "自營商買賣超股數", "三大法人買賣超股數",
                ]
                j = {
                    "stat": "OK",
                    "date": "20261224",
                    "fields": fields,
                    "data": [
                        ["2330", "台積電", "3,000,000", "0", "100,000", "50,000", "3,150,000"],
                        ["9998", "測試空白", "10,000", "0", "0", "0", ""],
                        ["9995", "測試短列", "10,000", "0", "0", "0"],  # 缺最後一欄
                    ],
                }
                # 不可拋 ValueError 或 IndexError 炸掉全市場
                ar.reconcile_day(st.db, "2026-12-24", json.dumps(j).encode(), otc=False)
                st.db.commit()
                # 正常股 2330 照常更新；空白股 9998 與短列 9995 皆標缺且未寫入 0
                self.assertEqual(st.db.execute("SELECT foreign_net FROM insti WHERE code='2330' AND date='2026-12-24'").fetchone()[0], 3000.0)
                self.assertIsNone(st.db.execute("SELECT 1 FROM insti WHERE code='9998' AND date='2026-12-24'").fetchone())
                self.assertIsNone(st.db.execute("SELECT 1 FROM insti WHERE code='9995' AND date='2026-12-24'").fetchone())
                self.assertIsNotNone(st.db.execute("SELECT 1 FROM fetch_log WHERE kind='aunt_missing_9998' AND date='2026-12-24'").fetchone())
                self.assertIsNotNone(st.db.execute("SELECT 1 FROM fetch_log WHERE kind='aunt_missing_9995' AND date='2026-12-24'").fetchone())

                # 標記近 20 日均已核對（測試 2330 不受 9998/9995 波及）
                for d_row in ar.market_days(st.db):
                    st.db.execute(
                        "INSERT OR REPLACE INTO fetch_log(kind,market,date,rows,fetched_at) VALUES('aunt_insti','sii',?,1,'2026-12-24T19:15:00')",
                        (d_row,),
                    )
                st.db.commit()
                _, pub = ae.open_public_store(db)
                try:
                    txt_2330 = ae.aunt_chips_check(pub, "2330")
                    txt_9998 = ae.aunt_chips_check(pub, "9998")
                finally:
                    pub._store.db.close()
                self.assertIn("買超", txt_2330)
                self.assertNotIn("還答不準", txt_2330)
                self.assertIn("還答不準", txt_9998)

                # 同一資料庫補正後：9998 補回正常數值，缺值標記必須清除且可正常查詢
                j_fixed = dict(j, data=[
                    ["2330", "台積電", "3,000,000", "0", "100,000", "50,000", "3,150,000"],
                    ["9998", "測試空白", "500,000", "0", "0", "0", "500,000"],
                ])
                ar.reconcile_day(st.db, "2026-12-24", json.dumps(j_fixed).encode(), otc=False)
                st.db.commit()
                self.assertIsNone(st.db.execute("SELECT 1 FROM fetch_log WHERE kind='aunt_missing_9998' AND date='2026-12-24'").fetchone())
                _, pub2 = ae.open_public_store(db)
                try:
                    txt_9998_ok = ae.aunt_chips_check(pub2, "9998")
                finally:
                    pub2._store.db.close()
                self.assertIn("買超", txt_9998_ok)
                self.assertNotIn("還答不準", txt_9998_ok)

                # 若全部列都空白則仍視為壞表並拋錯
                j_all_bad = dict(j, data=[["9998", "測試空白", "10,000", "0", "0", "0", ""]])
                with self.assertRaises(ValueError):
                    ar.reconcile_day(st.db, "2026-12-24", json.dumps(j_all_bad).encode(), otc=False)
            finally:
                st.db.close()

    def test_today_not_updated_shows_plain_notice_with_prior_date(self):
        """週一 12/28 今日資料還沒更新時，須白話寫出今天還沒更新、以下是 2026-12-24 資料，不空白不誤標當天。"""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "c.db"
            _seed_sample_db(db, latest_date="2026-12-24")
            raw_s, pub_s = ae.open_public_store(db)
            try:
                with patch.object(ae.dt, "date", wraps=dt.date) as clock:
                    clock.today.return_value = dt.date(2026, 12, 28)
                    fresh = ae.check_db_freshness(pub_s, today=dt.date(2026, 12, 28))
                    self.assertFalse(fresh["stale"])
                    self.assertEqual(fresh["latest_quote_date"], "2026-12-24")
                    txt = ae.aunt_stock_check(pub_s, "2330")
                self.assertIn("今天（2026-12-28）盤後資料還沒更新", txt)
                self.assertIn("2026-12-24", txt)
                self.assertNotIn("收盤 950 元（2026-12-28）", txt)
            finally:
                raw_s.db.close()

            # 平日已確認休市（例如 2026-12-25 行憲紀念日，日曆於 12-26 抓過且未列 12-25）不得誤報今天還沒更新
            from holdings.trading_calendar import save_month
            st_cal = Store(db)
            try:
                save_month(st_cal, dt.date(2026, 12, 1), ["2026-12-24"], "test://cal", "2026-12-26T09:00:00")
            finally:
                st_cal.db.close()
            raw_h, pub_h = ae.open_public_store(db)
            try:
                with patch.object(ae.dt, "date", wraps=dt.date) as clock:
                    clock.today.return_value = dt.date(2026, 12, 25)
                    fresh_h = ae.check_db_freshness(pub_h, today=dt.date(2026, 12, 25))
                    self.assertIsNone(fresh_h["pending_today_notice"])
                    txt_h = ae.aunt_stock_check(pub_h, "2330")
                self.assertNotIn("尚未更新提醒", txt_h)
            finally:
                raw_h.db.close()


class TestCompleteness(unittest.TestCase):
    """共用規則：整份資料不完整就保留舊庫，單檔或單一期間缺值只停用相依數字。"""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.src, self.dst = self.root / "src.db", self.root / "public.db"
        _seed_sample_db(self.src)
        self.s = Store(self.src)
        self.addCleanup(self.s.db.close)
        self.pub = ae._PublicOnlyStore(self.s)
        self.day = "2026-12-24"

    def test_bad_report_retries_without_expiry(self):
        from collections import Counter
        from urllib.parse import parse_qs, urlsplit
        from holdings import aunt_reconcile as ar
        from holdings.sources import MarketSource

        now = dt.datetime(2026, 12, 24, 19, 15)
        (self.root / "last_run.json").write_text(json.dumps(
            dict(finished_at=now.isoformat(), build=0, invariants=0, freshness=0, exit=0)))
        self.s.upsert("market_quotes", [dict(code="6101", date=self.day, market="otc", close=15)])
        for market in ("sii", "otc"):
            self.s.mark("per*", market, self.day, 1)
        self.s.mark("per*", "sii", "2026-06-30", 1)
        real_day = MarketSource.day

        def market_day(source, kind, market, date, **kwargs):
            if kind == "quotes":
                return [dict(code=c, close=p) for c, p in self.s.db.execute(
                    "SELECT code,close FROM market_quotes WHERE market=? AND date=?", (market, self.day))]
            if date.isoformat() == self.day:
                return [dict(code="2317" if market == "sii" else "6101", pe=15, pb=2, **{"yield": 3})]
            return real_day(source, kind, market, date, **kwargs)

        def request(url, *args, **kwargs):
            q = parse_qs(urlsplit(url).query)
            stamp = q.get("date", [""])[0].replace("/", "")
            key = (urlsplit(url).path.split("/")[-1], stamp or q.get("startDate", [""])[0])
            hits[key] += 1
            if key == target and hits[key] == 1:
                return bad
            if key[0] == "BWIBBU_d":
                doc = dict(stat="OK", date=stamp, total=1, fields=["代號", "本益比", "股價淨值比", "殖利率(%)"],
                           data=[["2317", "15", "2", "3"]])
            elif key[0] == "T86":
                fields = ["代號", "外陸資買賣超股數(不含外資自營商)", "外資自營商買賣超股數",
                          "投信買賣超股數", "自營商買賣超股數", "三大法人買賣超股數"]
                doc = dict(stat="OK", date=stamp, fields=fields, data=[["2317", "1000", "0", "0", "0", "1000"]])
            elif key[0] == "dailyTrade":
                helper = TestAuntReconcileDateAndBlankIsolation
                doc = dict(stat="ok", date=stamp, tables=[dict(date=stamp, fields=helper._otc_fields(),
                           data=[helper._otc_row("6101", "測試", "1000", "0", "0", "1000")])])
            elif url.split("?")[0] in ar.SUPPLEMENTS.values():
                # 新增資料源獨立失敗時仍須完整跑完原有核心對帳。
                return b"<html>maintenance</html>"
            elif "startDate" in q:
                start, end = [q[k][0].replace("/", "") for k in ("startDate", "endDate")]
                doc = dict(stat="沒有符合條件", strDate=start, endDate=end, date=start + "~" + end)
            elif url == ar.FH:
                doc = [{"公司代號": "2880", "年度": "115", "季別": "3", "基本每股盈餘（元）": "2"}]
            elif url == ar.DELIST:
                return '民國115年11月18日,測試,1589'.encode("cp950")
            else:
                raise AssertionError(url)
            return json.dumps(doc).encode()

        cases = [(("BWIBBU_d", "20260630"), b"<html>maintenance</html>"),
                 (("TWT49U", "20250101"), b'{"strDate":"20240101","endDate":"20241231"}'),
                 (("dailyTrade", "20261210"), b'{"date":"20261210","stat":"ok","tables":[]}'),
                 (("T86", "20261224"), b'{"date":"20261224","stat":"OK","fields":[]}'),
                 (("BWIBBU_d", "20260630"), b'{"date":"20260630","total":2,"data":[[]]}'),
                 (("BWIBBU_d", "20260630"), b'{"date":"20260629","stat":"OK","data":[[]]}')]
        class ReportDate(dt.date):
            @classmethod
            def today(cls):
                return cls.fromisoformat("2026-12-24")

        with patch.object(dt, "date", ReportDate), patch.object(ae, "_taipei_now", return_value=now), \
                patch.object(ae.gate, "check_markets"), patch.object(MarketSource, "day", market_day), \
                patch.object(ar.PublicHttp, "_request", side_effect=request):
            for i, (target, bad) in enumerate(cases):
                with self.subTest(target=target, bad=bad):
                    hits = Counter()
                    folder = self.root / str(i)
                    folder.mkdir()
                    self.dst = folder / "public.db"
                    _seed_sample_db(self.dst, latest_date="2026-12-23")
                    with self.assertRaises(ValueError):
                        ae.rebuild_public_db_atomic(self.src, self.dst)
                    self.assertEqual(self.latest(), "2026-12-23")
                    self.assertFalse(json.loads((folder / "aunt_update_status.json").read_text())["ok"])
                    ae.rebuild_public_db_atomic(self.src, self.dst)
                    self.assertEqual(self.latest(), self.day)
                    self.assertEqual(hits[target], 2)
                    self.assertEqual(hits["TWT49U", "20240101"], 1)
                    self.assertEqual(hits["dailyTrade", "20261211"], 1)

    def test_release_rejects_legacy_sources(self):
        from holdings.sources import MarketSource
        ahttp.check_runtime()
        with patch.object(MarketSource, "day", lambda self, kind, market, d: []):
            with self.assertRaisesRegex(RuntimeError, "sources.py"):
                ahttp.check_runtime()

    def test_confirmed_holiday_only(self):
        from holdings.trading_calendar import save_month
        path = self.root / "aunt_update_status.json"
        path.write_text(json.dumps(dict(ok=False, error="QUOTE_DATE", last_trading_day=self.day)))
        def banner(day):
            return "\n".join(ae._freshness_banner(ae.check_db_freshness(
                self.pub, today=dt.date(2026, 12, day), status_path=path)))
        self.assertIn("未取得當日行情", banner(26))
        self.assertNotIn("最新", banner(26))
        save_month(self.s, dt.date(2026, 12, 1), [self.day], "test", "2026-12-26T09:00:00")
        self.assertIn("最近交易日（2026-12-24）的最新資料", banner(26))
        self.assertNotIn("上次自動更新沒有成功", banner(26))
        self.assertIn("上次自動更新沒有成功", banner(28))
        path.write_text(json.dumps(dict(ok=False, error="RECONCILE_FAILED")))
        self.assertIn("上次自動更新沒有成功", banner(26))

    def test_split_post_refusal(self):
        # Windows 的 header 和 body 可能分次抵達，拒絕回應必須仍然可讀。
        import time
        server = ahttp.create_server(port=0, expected_token=secrets.token_hex(20), audit_log_path=None)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.shutdown)
        from contextlib import closing
        with closing(http.client.HTTPConnection(*server.server_address, timeout=2)) as conn:
            conn.putrequest("POST", "/mcp")
            conn.putheader("Content-Length", "2")
            conn.endheaders()
            time.sleep(0.003)
            conn.send(b"{}")
            response = conn.getresponse()
            self.assertEqual(response.status, 401)
            self.assertTrue(response.will_close)
            response.read()

    def test_incomplete_eps_not_inferred_from_pe(self):
        self.s.upsert("per", [dict(code="2317", date=self.day, pe=25, src="market_monthly")])
        out = ae.aunt_stock_check(self.pub, "2317")
        self.assertNotIn("近四季 EPS 9", out)
        self.assertNotIn("最近四季有賺錢", out)
        self.assertIn("資料不足", out)

    def test_final_status_failure_rolls_back(self):
        from holdings import aunt_publish as ap
        _seed_sample_db(self.dst, latest_date="2026-12-23")
        original = ap.replace_file
        def fail_success(src, dst):
            if dst.name == "aunt_update_status.json" and json.loads(src.read_text(encoding="utf8"))["ok"]:
                raise OSError("status")
            return original(src, dst)
        with patch.object(ap, "replace_file", side_effect=fail_success), self.assertRaises(OSError):
            ae.rebuild_public_db_atomic(self.src, self.dst, reconcile=False)
        self.assertEqual(self.latest(), "2026-12-23")
        report = json.loads((self.root / "aunt_update_status.json").read_text(encoding="utf8"))
        self.assertFalse(report["ok"])
        self.assertEqual(report["last_trading_day"], self.latest())

    def test_single_missing_does_not_poison_market(self):
        from holdings import aunt_reconcile as ar
        records = [{"公司代號": code, "年度": "115", "季別": "3", "基本每股盈餘（元）": eps}
                   for code, eps in [("2880", ""), ("2881", "2")]]
        self.assertEqual(ar._financials(self.s.db, records), 1)
        self.assertIsNone(self.s.series("fin_market", "2880")[0]["eps_ytd"])
        events = dict(stat="ok", tables=[dict(totalCount=2, fields=[
            "除權息日期", "代號", "名稱", "現金股利", "每仟股無償配股", "權/息"],
            data=[["115/12/16", "2317", "測試", "", "0", "除息"],
                  ["115/12/16", "2412", "測試", "2", "0", "除息"]])])
        ar._cash_events(self.s.db, json.dumps(events).encode(), "test", otc=True)
        self.assertIn("資料不足", ae.aunt_dividend_info(self.pub, "2317"))
        self.assertIn("每股現金股利 2 元", ae.aunt_dividend_info(self.pub, "2412"))

    def test_reconcile_failure_never_published(self):
        from holdings import aunt_reconcile as ar
        _seed_sample_db(self.dst, latest_date="2026-12-23")
        now = dt.datetime(2026, 12, 24, 19, 15)
        (self.root / "last_run.json").write_text(json.dumps(
            dict(finished_at=now.isoformat(), build=0, invariants=0, freshness=0, exit=0)))
        with patch.object(ae, "_taipei_now", return_value=now), patch.object(ae.gate, "check_markets"), \
                patch.object(ar, "reconcile_public") as reconcile:
            reconcile.return_value = {"pending": ["otc:2026-12-24"]}
            with self.assertRaisesRegex(ValueError, "RECONCILE"):
                ae.rebuild_public_db_atomic(self.src, self.dst)
            self.assertEqual(self.latest(), "2026-12-23")
            answer = ae.dispatch_aunt_tool("aunt_stock_check", {"query": "2317"}, db_path=self.dst)["text"]
            self.assertIn("UPDATE_FAILED", answer)
            self.assertIn("2026-12-23", answer)
            reconcile.return_value = {"pending": ["missing:otc:2026-12-24"]}
            ae.rebuild_public_db_atomic(self.src, self.dst)
            self.assertEqual(self.latest(), self.day)
            self.assertEqual(self.latest(self.root / "public.previous.db"), "2026-12-23")

    def test_market_only_sampling(self):
        from holdings import aunt_reconcile as ar
        from holdings.sources import MarketSource
        before = "2026-11-30"
        for market in ("sii", "otc"):
            for day in [before, "2026-12-01", self.day]:
                self.s.mark("per*", market, day, 1)
        self.s.upsert("market_quotes", [dict(code="2063", date=self.day, close=15, market="otc")])
        def official(kind, market, day, **kwargs):
            if kind == "quotes":
                return [dict(code=x[0], close=x[1]) for x in self.s.db.execute(
                    "SELECT code,close FROM market_quotes WHERE market=? AND date=?", (market, self.day))]
            return [dict(code=code, pe=13, pb=1, **{"yield": 3}) for code in
                    (["2317", "2330"] if market == "sii" else ["2063"])]
        with patch.object(MarketSource, "day", side_effect=official):
            ar.verify_market_reports(self.s.db, object(), ar.market_days(self.s.db))
        for code in ("2317", "2330", "2063"):
            self.assertEqual([(x["date"], x["src"]) for x in self.s.series("per", code)],
                             [(before, "market_monthly"), (self.day, "market_monthly")])

    def test_raw_counts_before_filter(self):
        from holdings import aunt_reconcile as ar
        helper = TestAuntReconcileDateAndBlankIsolation
        table = dict(date="115/12/24", fields=helper._otc_fields(), totalCount=2,
                     data=[helper._otc_row("2063", "測試", "18000", "0", "0", "18000")])
        doc = dict(date="20261224", stat="ok", tables=[table])
        with self.assertRaises(ValueError):
            ar.reconcile_day(self.s.db, self.day, json.dumps(doc).encode(), otc=True)
        table["data"].append(helper._otc_row("9999", "測試", "", "0", "0", "0"))
        self.assertEqual(ar.reconcile_day(self.s.db, self.day, json.dumps(doc).encode(), otc=True), 1)
        self.assertEqual(self.s.series("insti", "2063")[0]["foreign_net"], 18)
        table.update(fields=["除權息日期", "代號", "名稱", "現金股利", "每仟股無償配股", "權/息"],
                     data=[["115/12/16", "2063", "測試", "1", "0", "除息"]])
        with self.assertRaises(ValueError):
            ar._cash_events(self.s.db, json.dumps(doc).encode(), "test", otc=True)
        table["totalCount"] = 1
        self.assertEqual(ar._cash_events(self.s.db, json.dumps(doc).encode(), "test", otc=True), 1)

    def test_periods(self):
        self.s.upsert("fin_market", [dict(code="2317", date=q, eps_q=v) for q, v in
                      [("2025Q3", 5), ("2025Q4", 1), ("2026Q1", 2), ("2026Q2", None), ("2026Q3", 3)]])
        result = ae.aunt_stock_check(self.pub, "2317")
        self.assertNotIn("11.00", result)
        self.assertIn("近四季資料不足", result)
        self.s.upsert("fin_market", [dict(code="2317", date="2026Q2", eps_q=4)])
        self.assertIn("10.00", ae.aunt_stock_check(self.pub, "2317"))
        self.s.upsert("fin_market", [dict(code="2317", date="2026Q3", eps_q=1, eps_ytd=-1,
                                          op_inc_q=100, net_parent_q=50)])
        out = ae.aunt_stock_check_batch(self.pub, ["2317", "0050"])
        self.assertNotIn("本業或單季出現虧損", out)
        for phrase in ("單季 EPS 1.00", "累計 EPS -1.00", "近四季 EPS 8.00", "89.25"):
            self.assertIn(phrase, out)

    def test_missing_growth(self):
        for growth, expected in [(None, "營收年增資料不足"), (0, "持平"), (-3, "減少 3.0%")]:
            self.s.upsert("revenue", [dict(code="2317", date="2026-11", cum_yoy=growth)])
            out = ae.aunt_stock_check(self.pub, "2317")
            self.assertNotIn("減少 0.0%", out)
            self.assertIn(expected, out)

    def test_no_tracking(self):
        self.s.upsert("per", [dict(code="2317", date="2026-12-01", pe=12, src="BWIBBU?stockNo=2317"),
                              dict(code="2317", date="2026-12-02", pe=13, src="peQryStock?code=2317")])
        ae.export_public_slim_db(self.src, self.dst)
        raw, pub = ae.open_public_store(self.dst)
        self.addCleanup(raw.db.close)
        self.assertFalse(pub.series("per", "2317"))

    def test_reject_older_and_incomplete(self):
        from holdings import aunt_reconcile as ar
        _seed_sample_db(self.dst, latest_date="2026-12-25")
        with self.assertRaisesRegex(ValueError, "REGRESSION"):
            ae.rebuild_public_db_atomic(self.src, self.dst, reconcile=False)
        self.assertEqual(self.latest(), "2026-12-25")
        with patch.object(ar.PublicHttp, "fetch", side_effect=TimeoutError):
            with self.assertRaisesRegex(ValueError, "UPSTREAM"):
                ae.rebuild_public_db_atomic(self.src, self.dst, reconcile=True)
        self.assertEqual(self.latest(), "2026-12-25")
        self.assertFalse(json.loads((self.root / "aunt_update_status.json").read_text(encoding="utf8"))["ok"])

    def latest(self, path=None):
        from contextlib import closing
        with closing(sqlite3.connect(path or self.dst)) as db:
            return db.execute("SELECT MAX(date) FROM market_quotes").fetchone()[0]

    def test_lock_backup_and_status(self):
        from holdings import aunt_publish as ap
        _seed_sample_db(self.dst, latest_date="2026-12-23")
        with ap.exclusive(self.dst), self.assertRaisesRegex(RuntimeError, "BUSY"):
            ae.rebuild_public_db_atomic(self.src, self.dst, reconcile=False)
        with patch.object(ap, "stage_status", side_effect=OSError), self.assertRaises(OSError):
            ae.rebuild_public_db_atomic(self.src, self.dst, reconcile=False)
        self.assertEqual(self.latest(), "2026-12-23")
        ae.rebuild_public_db_atomic(self.src, self.dst, reconcile=False)
        self.assertEqual(self.latest(), self.day)
        self.assertEqual(self.latest(self.root / "public.previous.db"), "2026-12-23")

    def _market_job(self):
        # 換排程後，舊工作停在 running，舊摘要也不再更新。
        (self.root / "ops_status.json").write_text(json.dumps(
            {"jobs": {"run_daily": {"running": {"started_at": "2026-12-23T18:30:00"}}}}))
        (self.root / "last_run.json").write_text(json.dumps(
            dict(finished_at="2026-12-17T20:36:23", build=0, invariants=0, freshness=0, exit=13)))
        (self.root / "research_sync_state.json").write_text(json.dumps(
            dict(date="2026-12-28", at="2026-12-28T18:31:49", errors=[])))
        log = self.root / "market_update.log"
        log.write_text("=== 2026-12-25 18:30:01\nmarket_update exit 0 18:31:14\n"
                       "=== 2026-12-28 18:30:01\nprogress\nmarket_update exit 0 18:31:50\n",
                       encoding="utf-8-sig")
        return log

    def test_market_job_ready_without_waiting_for_retired_job(self):
        from holdings import aunt_publish as ap
        self._market_job()
        now = dt.datetime(2026, 12, 28, 19, 15)
        elapsed = 0

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        with patch.object(ap.time, "monotonic", side_effect=lambda: elapsed), \
                patch.object(ap.time, "sleep", side_effect=advance):
            first = ap.wait_upstream(self.src, now, 45 * 60)
        self.assertEqual(elapsed, 0)
        self.assertEqual(first, ap.wait_upstream(self.src, now, 0))

    def test_market_job_never_falls_back_to_an_earlier_success(self):
        from holdings import aunt_publish as ap
        log = self._market_job()
        now = dt.datetime(2026, 12, 28, 19, 15)
        (self.root / "ops_status.json").write_text('{"jobs":{"run_daily":{}}}')
        (self.root / "last_run.json").write_text(json.dumps(
            dict(finished_at=now.isoformat(), build=0, invariants=0, freshness=0, exit=0)))
        text = log.read_text(encoding="utf-8-sig")
        for bad in (text.split("=== 2026-12-28")[0], text.replace("18:30:01", "18:29:59"),
                    text.replace("18:31:50", "19:16:00"), text.replace("exit 0", "exit 2"),
                    text.rstrip(), text + "market_update exit 0 18:32:00\n",
                    text + "=== 2026-12-28 19:00:00\n",
                    text + "=== 2026-12-28 19:00:00\nmarket_update exit 3 19:01:00\n"):
            log.write_text(bad, encoding="utf-8")
            with self.subTest(log=bad), self.assertRaisesRegex(ValueError, "UPSTREAM"):
                ap.wait_upstream(self.src, now, 0)

    def test_market_job_rerun_during_reconciliation_keeps_old_database(self):
        from holdings import aunt_reconcile as ar
        log = self._market_job()
        _seed_sample_db(self.dst, latest_date=self.day)
        _seed_sample_db(self.src, latest_date="2026-12-28")
        now = dt.datetime(2026, 12, 28, 19, 15)

        def rerun(*args, **kwargs):
            with log.open("a", encoding="utf-8") as f:
                f.write("=== 2026-12-28 19:16:00\nmarket_update exit 0 19:17:00\n")
            (self.root / "research_sync_state.json").write_text(json.dumps(
                dict(date="2026-12-28", at="2026-12-28T19:16:59", errors=[])))
            return {"pending": []}

        with patch.object(ae, "_taipei_now", side_effect=[now] + [now + dt.timedelta(minutes=3)] * 4), \
                patch.object(ae.gate, "check_markets"), patch.object(ar, "reconcile_public", rerun):
            with self.assertRaisesRegex(ValueError, "UPSTREAM_CHANGED"):
                ae.rebuild_public_db_atomic(self.src, self.dst)
        self.assertEqual(self.latest(), self.day)

    def test_market_job_requires_matching_research_and_no_live_writer(self):
        from holdings import aunt_publish as ap
        self._market_job()
        now = dt.datetime(2026, 12, 28, 19, 15)
        state = self.root / "research_sync_state.json"
        good = json.loads(state.read_text())
        for change in (dict(at="2026-12-28T18:29:59"), dict(date="2026-12-25"),
                       dict(at="2026-12-28T18:32:00"), dict(errors=["failed"]), dict(errors=None)):
            state.write_text(json.dumps({**good, **change}))
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "UPSTREAM"):
                ap.wait_upstream(self.src, now, 0)
        state.write_text(json.dumps(good))
        (self.root / "ops_status.json").write_text(json.dumps(
            {"jobs": {"run_daily": {"running": {"started_at": "2026-12-28T18:30:00"}}}}))
        with self.assertRaisesRegex(ValueError, "UPSTREAM"):
            ap.wait_upstream(self.src, now, 0)

    def test_wait_and_gate(self):
        from holdings import aunt_publish as ap
        now = dt.datetime(2026, 12, 24, 19, 15)
        def finish(_):
            (self.root / "last_run.json").write_text(json.dumps(
                dict(finished_at=now.isoformat(), build=0, invariants=0, freshness=0, exit=0)))
        with patch.object(ap.time, "sleep", side_effect=finish) as sleep:
            ap.wait_upstream(self.src, now, 60)
            sleep.assert_called_once()
        (self.root / "ops_status.json").write_text(json.dumps({"jobs":{"run_daily":{"running":{"started_at":now.isoformat()}}}}))
        with self.assertRaisesRegex(ValueError, "UPSTREAM"):
            ap.wait_upstream(self.src, now, 0)
        with self.assertRaisesRegex(ValueError, "MARKET"):
            ap.check_markets(self.s.db, self.day)
        for m in ("sii", "otc"):
            self.s.upsert("market_quotes", [dict(code=str(i + (4000 if m=="sii" else 6000)),
                           date=self.day, market=m, close=30, volume=10) for i in range(310)])
            n = self.s.db.execute("SELECT count(*) FROM market_quotes WHERE market=? AND date=?", (m,self.day)).fetchone()[0]
            self.s.upsert("names", [dict(code=x[0], name="測試", market=m) for x in self.s.db.execute(
                "SELECT code FROM market_quotes WHERE date=? AND market=?", (self.day,m))])
            self.s.mark("mquotes", m, self.day, n)
        ap.check_markets(self.s.db, self.day)
        self.s.mark("mquotes", "otc", self.day, 311)
        with self.assertRaisesRegex(ValueError, "MARKET"):
            ap.check_markets(self.s.db, self.day)
        ap.check_pending({"pending":["missing:otc:2026-12-24"]})
        with self.assertRaisesRegex(ValueError, "RECONCILE"):
            ap.check_pending({"pending":["otc:2026-12-24"]})


if __name__ == "__main__":
    unittest.main()
