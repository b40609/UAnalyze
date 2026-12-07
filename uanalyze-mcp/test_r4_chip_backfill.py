"""R4 支線 B 前置免費歷史籌碼回補器（TWSE MI_MARGN／T86 ＋ TPEx 融資／三大法人）離線測試。

覆蓋重點：
1. TWSE T86 跨年欄位相容：2015～2017-12-15 16 欄舊版 vs 2017-12-18+ 19 欄新版 vs 契約漂移報錯。
2. TPEx 三大法人跨年結構相容：2015～2017 tables[1] 16 欄具名舊版 vs 2018-01-16+ tables[0] 24 欄新版、
   日期核對 `_tpex_date_matches` 跨 tables[1] 正確判別、以及契約漂移報錯。
3. `backfill_chips_online` 端對端斷點續傳：
   - 依官方交易日曆抓週六補行交易日、跳過平日國定假日；
   - 保留已下市股（不按現行存活清單過濾），只排除 6 碼短期權證；
   - 遇錯誤立刻中止且不誤標，第二次續跑只補未完成日、零重抓；
   - 距今 < 3 天之空回應絕不誤標完成；
   - 既有表已達門檻之日期自動標記略過不重複打網。
4. `get_history_coverage_status` 回報 `margin`／`insti` 與 `r4_b_chip_gate` 覆蓋閘門。

完全離線（:memory: SQLite、假來源），不連網、不寫 private/。
執行：python -X utf8 test_r4_chip_backfill.py
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import history_backfill as hb
from holdings import sources as src_mod
from holdings import taifex_hist as th
from holdings.store import Store
from holdings.trading_calendar import TradingCalendar
from public_data import PublicDataError


def _twse_t86_old_2015() -> bytes:
    """2015-01-05 真實 16 欄舊版 T86 結構。"""
    return json.dumps({
        "stat": "OK",
        "date": "20150105",
        "fields": [
            "證券代號", "證券名稱",
            "外資買進股數", "外資賣出股數", "外資買賣超股數",
            "投信買進股數", "投信賣出股數", "投信買賣超股數",
            "自營商買賣超股數",
            "自營商買進股數(自行買賣)", "自營商賣出股數(自行買賣)", "自營商買賣超股數(自行買賣)",
            "自營商買進股數(避險)", "自營商賣出股數(避險)", "自營商買賣超股數(避險)",
            "三大法人買賣超股數",
        ],
        "data": [
            ["2330", "台積電", "10,000,000", "2,000,000", "8,000,000",
             "1,000,000", "500,000", "500,000", "-200,000",
             "0", "100,000", "-100,000", "0", "100,000", "-100,000", "8,300,000"],
            ["2498", "宏達電", "1,000,000", "3,000,000", "-2,000,000",
             "0", "0", "0", "100,000",
             "100,000", "0", "100,000", "0", "0", "0", "-1,900,000"],
        ],
    }).encode("utf-8")


def _twse_t86_new_2024() -> bytes:
    """2017-12-18 起 19 欄新版 T86 結構。"""
    return json.dumps({
        "stat": "OK",
        "date": "20240603",
        "fields": [
            "證券代號", "證券名稱",
            "外陸資買進股數(不含外資自營商)", "外陸資賣出股數(不含外資自營商)", "外陸資買賣超股數(不含外資自營商)",
            "外資自營商買進股數", "外資自營商賣出股數", "外資自營商買賣超股數",
            "投信買進股數", "投信賣出股數", "投信買賣超股數",
            "自營商買賣超股數",
            "自營商買進股數(自行買賣)", "自營商賣出股數(自行買賣)", "自營商買賣超股數(自行買賣)",
            "自營商買進股數(避險)", "自營商賣出股數(避險)", "自營商買賣超股數(避險)",
            "三大法人買賣超股數",
        ],
        "data": [
            ["2330", "台積電",
             "10,000,000", "2,000,000", "8,000,000",
             "500,000", "0", "500,000",
             "1,000,000", "0", "1,000,000",
             "-300,000",
             "0", "300,000", "-300,000", "0", "0", "0", "9,200,000"],
        ],
    }).encode("utf-8")


def _tpex_insti_old_2015(roc_date: str = "104/01/05") -> bytes:
    """2015～2017 TPEx 三大法人結構：tables[0] 為空、資料在 tables[1]（16 欄具名版）。"""
    return json.dumps({
        "stat": "ok",
        "date": "20150105",
        "tables": [
            {},
            {
                "title": "三大法人買賣明細資訊",
                "date": roc_date,
                "fields": [
                    "代號", "名稱",
                    "外資及陸資買股數", "外資及陸資賣股數", "外資及陸資淨買股數",
                    "投信買進股數", "投信賣股數", "投信淨買股數",
                    "自營淨買股數",
                    "自營商(自行買賣)買股數", "自營商(自行買賣)賣股數", "自營商(自行買賣)淨買股數",
                    "自營商(避險)買股數", "自營商(避險)賣股數", "自營商(避險)淨買股數",
                    "三大法人買賣超股數",
                ],
                "data": [
                    ["3105", "穩懋", "500,000", "100,000", "400,000",
                     "200,000", "0", "200,000", "-50,000",
                     "0", "50,000", "-50,000", "0", "0", "0", "550,000"],
                ],
            },
        ],
    }).encode("utf-8")


def _tpex_insti_new_2024(roc_date: str = "113/06/03") -> bytes:
    """2018-01-16 起 TPEx 三大法人結構：tables[0] 24 欄重複欄名版。"""
    row = ["0"] * 24
    row[0] = "3105"
    row[1] = "穩懋"
    row[10] = "1,200,000"   # 外資合計
    row[13] = "-300,000"    # 投信
    row[22] = "100,000"     # 自營商合計
    row[23] = "1,000,000"   # 三大法人合計
    return json.dumps({
        "stat": "ok",
        "date": "20240603",
        "tables": [
            {
                "date": roc_date,
                "fields": ["代號", "名稱"] + ["買進股數", "賣出股數", "買賣超股數"] * 7 + ["三大法人買賣超股數合計"],
                "data": [row],
            },
            {},
        ],
    }).encode("utf-8")


class TestCrossYearChipParsers(unittest.TestCase):
    def test_twse_t86_old_and_new_formats(self):
        old_rows = src_mod.parse_twse_t86(_twse_t86_old_2015(), "2015-01-05", "https://www.twse.com.tw/t86")
        self.assertEqual(len(old_rows), 2)
        self.assertEqual(old_rows[0]["code"], "2330")
        self.assertAlmostEqual(old_rows[0]["foreign"], 8000.0)
        self.assertAlmostEqual(old_rows[0]["trust"], 500.0)
        self.assertAlmostEqual(old_rows[0]["dealer"], -200.0)
        self.assertAlmostEqual(old_rows[0]["total"], 8300.0)

        new_rows = src_mod.parse_twse_t86(_twse_t86_new_2024(), "2024-06-03", "https://www.twse.com.tw/t86")
        self.assertEqual(len(new_rows), 1)
        self.assertAlmostEqual(new_rows[0]["foreign"], 8500.0)
        self.assertAlmostEqual(new_rows[0]["trust"], 1000.0)
        self.assertAlmostEqual(new_rows[0]["dealer"], -300.0)
        self.assertAlmostEqual(new_rows[0]["total"], 9200.0)

        bad_raw = json.dumps({"stat": "OK", "fields": ["證券代號", "未知欄"], "data": [["2330", "1"]]}).encode("utf-8")
        with self.assertRaises(ValueError):
            src_mod.parse_twse_t86(bad_raw, "2024-06-03", "https://www.twse.com.tw/t86")

    def test_tpex_insti_tables1_old_and_tables0_new_and_date_match(self):
        raw_old = _tpex_insti_old_2015("104/01/05")
        self.assertTrue(src_mod.MarketSource._tpex_date_matches(raw_old, "2015-01-05"))
        self.assertFalse(src_mod.MarketSource._tpex_date_matches(raw_old, "2015-01-06"))
        old_rows = src_mod.parse_tpex_insti(raw_old, "2015-01-05", "https://www.tpex.org.tw/insti")
        self.assertEqual(len(old_rows), 1)
        self.assertEqual(old_rows[0]["code"], "3105")
        self.assertAlmostEqual(old_rows[0]["foreign"], 400.0)
        self.assertAlmostEqual(old_rows[0]["trust"], 200.0)
        self.assertAlmostEqual(old_rows[0]["dealer"], -50.0)
        self.assertAlmostEqual(old_rows[0]["total"], 550.0)

        raw_new = _tpex_insti_new_2024("113/06/03")
        self.assertTrue(src_mod.MarketSource._tpex_date_matches(raw_new, "2024-06-03"))
        new_rows = src_mod.parse_tpex_insti(raw_new, "2024-06-03", "https://www.tpex.org.tw/insti")
        self.assertEqual(len(new_rows), 1)
        self.assertAlmostEqual(new_rows[0]["foreign"], 1200.0)
        self.assertAlmostEqual(new_rows[0]["trust"], -300.0)
        self.assertAlmostEqual(new_rows[0]["dealer"], 100.0)
        self.assertAlmostEqual(new_rows[0]["total"], 1000.0)

        bad_tpex = json.dumps({"tables": [{"date": "113/06/03", "fields": ["代號", "名稱"], "data": [["3105", "穩懋"]]}]}).encode("utf-8")
        with self.assertRaises(ValueError):
            src_mod.parse_tpex_insti(bad_tpex, "2024-06-03", "https://www.tpex.org.tw/insti")


class _FakeChipSource:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, str, str]] = []

    def day(self, kind: str, mkt: str, d: dt.date) -> list[dict]:
        iso = d.isoformat()
        self.calls.append((kind, mkt, iso))
        return self.handler(kind, mkt, iso)


class TestBackfillChipsOnline(unittest.TestCase):
    def test_resumable_calendar_delisted_retention_and_error_stop(self):
        st = Store(":memory:")
        # 官方交易日曆：2015-01-01 國定假日（非交易日）、2015-01-05 正常交易日、2015-01-10 週六補行交易日
        cal = TradingCalendar(
            days={"2015-01-05", "2015-01-06", "2015-01-10"},
            month_fetched_at={"2015-01": "2015-02-01T08:00:00"},
        )
        fail_once = {"done": False}

        def handler(kind: str, mkt: str, iso: str) -> list[dict]:
            if iso == "2015-01-05" and kind == "insti" and mkt == "otc" and not fail_once["done"]:
                fail_once["done"] = True
                raise PublicDataError("模擬短暫限流錯誤")
            host = "https://www.twse.com.tw/mock" if mkt == "sii" else "https://www.tpex.org.tw/mock"
            # 包含已下市舊股（2475 華映）與 6 碼短期權證（030001，應排除）
            if kind == "margin":
                codes = [("2330", 1000.0, 50.0), ("2475", 500.0, 10.0), ("030001", 9.0, 0.0)] if mkt == "sii" else [("3105", 200.0, 5.0)]
                return [{"code": c, "date": iso, "margin": m, "short": s, "src": host} for c, m, s in codes]
            codes = [("2330", 100.0, 20.0, -5.0, 115.0), ("2475", -50.0, 0.0, 0.0, -50.0), ("030001", 1.0, 0.0, 0.0, 1.0)] if mkt == "sii" else [("3105", 30.0, 10.0, 0.0, 40.0)]
            return [{"code": c, "date": iso, "foreign": f, "trust": t, "dealer": dl, "total": tot, "src": host} for c, f, t, dl, tot in codes]

        fake_src = _FakeChipSource(handler)
        # 第一輪：2015-01-10（週六補交易）與 2015-01-06 應成功，2015-01-05 在 insti otc 遇錯即停
        r1 = hb.backfill_chips_online(
            st,
            earliest_date="2015-01-01",
            max_days=10,
            today=dt.date(2015, 1, 12),
            src=fake_src,
            calendar=cal,
            log=lambda *_: None,
        )
        self.assertEqual(r1["days_checked"], 2)
        self.assertEqual(len(r1["errors"]), 1)
        self.assertIn("2015-01-05 insti otc", r1["errors"][0])
        # 2015-01-01 假日不可被呼叫
        self.assertFalse(any(iso == "2015-01-01" for _, _, iso in fake_src.calls))
        # 6 碼權證應排除，已下市股 2475 必須完整保留
        stored_codes = {r[0] for r in st.db.execute("SELECT DISTINCT code FROM margin")}
        self.assertIn("2475", stored_codes)
        self.assertNotIn("030001", stored_codes)
        # 失敗的 (insti, otc, 2015-01-05) 絕對不可被誤標已完成
        self.assertFalse(st.fetched("insti*", "otc", "2015-01-05"))
        # 週六補交易日 2015-01-10 應已寫入並標記完成
        self.assertTrue(st.fetched("margin*", "sii", "2015-01-10"))

        # 第二輪續跑：只應補抓尚未完成的 2015-01-05 insti otc，絕不重複抓已完成日
        calls_before = len(fake_src.calls)
        r2 = hb.backfill_chips_online(
            st,
            earliest_date="2015-01-01",
            max_days=10,
            today=dt.date(2015, 1, 12),
            src=fake_src,
            calendar=cal,
            log=lambda *_: None,
        )
        self.assertEqual(r2["errors"], [])
        self.assertEqual(r2["days_checked"], 1)
        new_calls = fake_src.calls[calls_before:]
        self.assertEqual(new_calls, [("insti", "otc", "2015-01-05")])
        self.assertTrue(st.fetched("insti*", "otc", "2015-01-05"))

    def test_recent_empty_day_not_marked_and_coverage_gate_reported(self):
        st = Store(":memory:")
        cal = TradingCalendar(
            days={"2026-12-07"},
            month_fetched_at={"2026-12": "2026-12-07T18:00:00"},
        )
        fake_src = _FakeChipSource(lambda kind, mkt, iso: [])
        res = hb.backfill_chips_online(
            st,
            earliest_date="2026-12-07",
            max_days=5,
            today=dt.date(2026, 12, 7),
            src=fake_src,
            calendar=cal,
            log=lambda *_: None,
        )
        self.assertEqual(res["errors"], [])
        self.assertFalse(st.fetched("margin*", "sii", "2026-12-07"))
        self.assertFalse(st.fetched("insti*", "otc", "2026-12-07"))

        cov = hb.get_history_coverage_status(st)
        self.assertIn("margin", cov)
        self.assertIn("insti", cov)
        self.assertIn("r4_b_chip_gate", cov)
        self.assertFalse(cov["r4_b_chip_gate"]["passed"])

        # 日曆尚未涵蓋該月（official is None）且已過 3 天定案期之空回應（如平日國定假日）應記 0 筆避免重複消耗額度
        empty_cal = TradingCalendar(days=set(), month_fetched_at={})
        hb.backfill_chips_online(
            st,
            earliest_date="2020-01-01",
            max_days=5,
            today=dt.date(2020, 1, 10),
            src=_FakeChipSource(lambda kind, mkt, iso: []),
            calendar=empty_cal,
            log=lambda *_: None,
        )
        self.assertTrue(st.fetched("margin*", "sii", "2020-01-06"))
        # 距今不足 3 天仍不可誤鎖
        self.assertFalse(st.fetched("margin*", "sii", "2020-01-09"))


class _FakeTaifexHttp:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict | None, bool]] = []

    def fetch(self, url, data=None, ttl=None, *, force_refresh=False, store_cache=True):
        self.calls.append((url, data, store_cache))
        return self.handler(url, data), {"url": url, "fetched_at": "2026-12-07T21:50:00", "from_cache": False}


class TestTaifexHistoricalBackfill(unittest.TestCase):
    def test_parse_fut_and_opt_csv_and_contract_drift(self):
        fut_csv = (
            "交易日期,契約,到期月份(週別),開盤價,最高價,最低價,收盤價,漲跌價,漲跌%,成交量,結算價,未沖銷契約數,"
            "最後最佳買價,最後最佳賣價,歷史最高價,歷史最低價,是否因訊息面暫停交易,交易時段,價差對單式委託成交量\n"
            "2024/06/03,TX,202406  ,21469,21698,21424,21654,366,1.72%,116258,21655,86389,21651,21654,21994,16016,,一般,,\n"
            "2024/06/03,TX,202406/202407,10,12,9,11,1,0%,100,-,-,10,12,-,-,,一般,,\n"
            "2024/06/03,MTX,202406  ,21469,21698,21424,21654,366,1.72%,1000,21655,5000,21651,21654,-,-,,一般,,\n"
        ).encode("big5")
        fut_rows = th.parse_taifex_fut_csv(fut_csv, "mock_fut")
        self.assertEqual(len(fut_rows), 1)
        self.assertEqual((fut_rows[0]["date"], fut_rows[0]["expiry"], fut_rows[0]["close"], fut_rows[0]["best_bid"], fut_rows[0]["best_ask"]),
                         ("2024-06-03", "202406", 21654.0, 21651.0, 21654.0))

        opt_csv = (
            "交易日期,契約,到期月份(週別),履約價,買賣權,開盤價,最高價,最低價,收盤價,成交量,結算價,未沖銷契約數,"
            "最後最佳買價,最後最佳賣價,歷史最高價,歷史最低價,是否因訊息面暫停交易,交易時段,漲跌價,漲跌%,\n"
            "2015/01/05,TXO,201501W1,8600.0000,賣權,2.1,2.5,1.9,2.1,150,2.0,320,1.9,2.2,-,-,,一般,-0.5,-19.2%,\n"
        ).encode("big5")
        opt_rows = th.parse_taifex_opt_csv(opt_csv, "mock_opt")
        self.assertEqual(len(opt_rows), 1)
        self.assertEqual((opt_rows[0]["date"], opt_rows[0]["strike"], opt_rows[0]["cp"], opt_rows[0]["oi"], opt_rows[0]["best_bid"], opt_rows[0]["best_ask"]),
                         ("2015-01-05", 8600.0, "P", 320, 1.9, 2.2))

        with self.assertRaises(ValueError):
            th.parse_taifex_fut_csv("日期,亂七八糟欄\n2024/06/03,1\n".encode(), "mock_bad")
        with self.assertRaises(ValueError):
            th.parse_taifex_opt_csv("日期,亂七八糟欄\n2024/06/03,1\n".encode(), "mock_bad")

    def test_sync_taifex_resumable_and_no_http_cache(self):
        conn = th.connect(":memory:")
        fut_hdr = "交易日期,契約,到期月份(週別),開盤價,最高價,最低價,收盤價,漲跌價,漲跌%,成交量,結算價,未沖銷契約數,最後最佳買價,最後最佳賣價,歷史最高價,歷史最低價,是否因訊息面暫停交易,交易時段,價差對單式委託成交量\n"
        opt_hdr = "交易日期,契約,到期月份(週別),履約價,買賣權,開盤價,最高價,最低價,收盤價,成交量,結算價,未沖銷契約數,最後最佳買價,最後最佳賣價,歷史最高價,歷史最低價,是否因訊息面暫停交易,交易時段,漲跌價,漲跌%,\n"

        def handler(url, data):
            d_str = data["queryStartDate"]
            if data["commodity_id"] == "TX":
                return (fut_hdr + f"{d_str},TX,202406,21000,21100,20900,21050,50,0.2%,1000,21050,5000,21049,21051,-,-,,一般,,\n").encode("big5")
            return (opt_hdr + f"{d_str},TXO,202406,19000,賣權,20,22,18,21,300,20.5,800,20,22,-,-,,一般,-1,-4%,\n").encode("big5")

        http = _FakeTaifexHttp(handler)
        r1 = th.sync_taifex_history(conn, http, earliest_ym="2024-05", max_months=2, today=dt.date(2024, 6, 10), log=lambda *_: None)
        self.assertEqual(r1["errors"], [])
        self.assertEqual(r1["months_fetched"], 2)
        # 嚴格不寫 HTTP 磁碟快取（避免大 CSV 爆快取目錄）
        self.assertTrue(all(sc is False for _, _, sc in http.calls))
        # 2024-05 完整月已標 complete=1，2024-06 當月應為 complete=0
        c05 = conn.execute("SELECT complete FROM taifex_fetch_log WHERE kind='txf' AND ym='2024-05'").fetchone()[0]
        c06 = conn.execute("SELECT complete FROM taifex_fetch_log WHERE kind='txf' AND ym='2024-06'").fetchone()[0]
        self.assertEqual((c05, c06), (1, 0))

        # 重跑時只會重抓未結束的 2024-06，絕不重打已完成的 2024-05
        before = len(http.calls)
        r2 = th.sync_taifex_history(conn, http, earliest_ym="2024-05", max_months=2, today=dt.date(2024, 6, 10), log=lambda *_: None)
        self.assertEqual(r2["months_fetched"], 1)
        new_starts = {d["queryStartDate"] for _, d, _ in http.calls[before:]}
        self.assertEqual(new_starts, {"2024/06/01"})

        st = th.status(conn)
        self.assertEqual(st["txf"]["complete_months"], 1)
        self.assertEqual(st["txo"]["complete_months"], 1)
        self.assertFalse(st["r4_a2_gate"]["passed"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
