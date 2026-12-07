"""us_universe（美股回測資料轉接層第一步）離線測試：
1. PIT 成分股：某日名單含當時在、後來被剔除的；多段進出的區間；早於第一份名單回 None
2. 道瓊：Wikipedia wikitext 解析（連結、† ↑ ↓ 標記、Dropped 列）、名稱對代號、代號變更日（HWP→HPQ）切名單、每月 30 檔檢查
3. Nasdaq 成分股抓取（假 HTTP）：每月第一個交易日、早期 0 筆記進抓取紀錄
4. 基準序列：Nasdaq 與 Yahoo 回應解析、起訖與交易日曆、共同起點
5. SEC：master.idx 解析與表單過濾、可用日取申報日的下一個交易日（遇週末與假日順延、超出日曆退回平日並在日曆延長後修正）
6. 價格提供者：CSV 讀取（日期區間、代號過濾、下市資訊）與存活偏誤檢查
7. public_data 白名單含新網域、store_cache=False 不寫快取

完全離線（:memory: SQLite、假 HTTP、暫存目錄），不連外、不寫 private/。
執行：python -X utf8 test_us_universe.py
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import public_data as pd_mod
from holdings import us_universe as u

FIXTURE = HERE / "tests" / "fixtures" / "us_prices_sample"
FAT = "2026-11-29T10:00:00"

DJIA_NAMES_A = [
    "[[3M|3M Company]]", "Alcoa Inc.", "[[Altria Group|Altria Group, Incorporated]] †<br />{{small|(formerly X)}}",
    "American Express Company", "AT&T Corporation", "The Boeing Company", "Caterpillar Inc.", "Citigroup Inc.",
    "The Coca-Cola Company", "E.I. du Pont de Nemours & Company", "Eastman Kodak Company", "Exxon Mobil Corporation",
    "General Electric Company", "General Motors Corporation", "Hewlett-Packard Company", "The Home Depot, Inc.",
    "Honeywell International", "Intel Corporation", "International Business Machines Corporation",
    "International Paper Company", "Johnson & Johnson", "JPMorgan Chase & Co.", "McDonald's Corporation",
    "Merck & Co., Inc.", "Microsoft|Microsoft Corporation", "The Procter & Gamble Company", "SBC Communications Inc.",
    "United Technologies Corporation", "Wal-Mart Stores, Inc.", "The Walt Disney Company",
]


def wikitable(names: list[str], dropped: list[str] = ()) -> str:
    rows = ["{| class=\"wikitable\" border=\"1\""]
    for i in range(0, len(names), 3):
        rows.append("|-")
        rows.extend("| " + n for n in names[i:i + 3])
    if dropped:
        rows += ["|-", "|colspan=\"3\" align=\"center\" | '''''Dropped from Average'''''", "|-"]
        rows += ["| " + d + " ↓" for d in dropped] + ["|", "|"]
    rows.append("|}")
    return "\n".join(rows)


def fake_wikitext() -> str:
    b = list(DJIA_NAMES_A)
    # 2004-04-08：AIG、Pfizer、Verizon 換掉 AT&T Corporation、Kodak、International Paper
    b[b.index("AT&T Corporation")] = "[[American International Group|American International Group, Inc.]] ↑"
    b[b.index("Eastman Kodak Company")] = "[[Pfizer|Pfizer Inc.]] ↑"
    b[b.index("International Paper Company")] = "[[Verizon Communications]] ↑"
    return ("{{Short description|none}}\n==Summary of changes since 1991==\n* text\n\n"
            "== April 8, 2004 ==\n" + wikitable(b, ["AT&T Corporation", "Eastman Kodak Company", "International Paper"])
            + "\nnote\n\n== November 1, 1999 ==\n\n" + wikitable(DJIA_NAMES_A, ["Chevron Corporation"]) + "\n")


def weekdays(start: str, end: str, holidays: set[str] = frozenset()) -> list[str]:
    d, e, out = dt.date.fromisoformat(start), dt.date.fromisoformat(end), []
    while d <= e:
        if d.weekday() < 5 and d.isoformat() not in holidays:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def put_days(conn, days):
    conn.executemany("INSERT INTO us_trading_days VALUES (?,?,?)", [(d, "test", FAT) for d in days])
    conn.commit()


class FakeHttp:
    """依 (網址, POST 參數) 回固定內容；記錄每次呼叫。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict | None, dict]] = []

    def fetch(self, url, data=None, ttl=None, *, force_refresh=False, store_cache=True, headers=None):
        self.calls.append((url, data, {"ttl": ttl, "store_cache": store_cache, "headers": headers}))
        return self.handler(url, data), {"url": url, "fetched_at": FAT, "from_cache": False}


class TestPitMembership(unittest.TestCase):
    def setUp(self):
        self.conn = u.connect(":memory:")
        u.store_index(self.conn, "SP500", [
            ("2005-01-03", ["AAA", "BBB", "CCC"], None, "src1", FAT),
            ("2006-06-01", ["AAA", "CCC", "DDD"], None, "src2", FAT),   # BBB 被剔除、DDD 加入
            ("2008-03-03", ["AAA", "BBB", "DDD"], None, "src3", FAT),   # CCC 剔除、BBB 回來
        ])

    def test_members_on_includes_later_removed(self):
        m = u.members_on(self.conn, "SP500", "2006-01-15")
        self.assertEqual(m, ["AAA", "BBB", "CCC"])      # BBB 後來被剔除，但當天在
        self.assertNotIn("DDD", m)                       # 之後才加入的不能出現（防前視）
        self.assertEqual(u.members_on(self.conn, "SP500", "2006-06-01"), ["AAA", "CCC", "DDD"])
        self.assertIsNone(u.members_on(self.conn, "SP500", "2004-12-31"))

    def test_intervals_and_removed(self):
        rows = self.conn.execute("SELECT symbol, start_date, end_date, source_url FROM us_index_members "
                                 "WHERE index_code='SP500' ORDER BY symbol, start_date").fetchall()
        self.assertIn(("BBB", "2005-01-03", "2006-06-01", "src1"), rows)
        self.assertIn(("BBB", "2008-03-03", None, "src3"), rows)
        self.assertIn(("CCC", "2005-01-03", "2008-03-03", "src1"), rows)
        rem = u.removed_members(self.conn, "SP500", "2006-01-01", "2008-12-31")
        self.assertEqual([(r["symbol"], r["end_date"]) for r in rem], [("BBB", "2006-06-01"), ("CCC", "2008-03-03")])

    def test_store_index_rewrites(self):
        u.store_index(self.conn, "SP500", [("2010-01-04", ["ZZZ"], None, "s", FAT)])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM us_index_snapshots WHERE index_code='SP500'"
                                           ).fetchone()[0], 1)

    def test_parse_sp500_csv(self):
        rows = u.parse_sp500_csv('date,tickers\n1996-01-02,"B,A,BF.B"\n1996-01-05,"A,B"\n')
        self.assertEqual(rows, [("1996-01-02", ["A", "B", "BF.B"]), ("1996-01-05", ["A", "B"])])


class TestDjia(unittest.TestCase):
    def test_parse_wikitext_sections(self):
        secs = u.parse_djia_wikitext(fake_wikitext())
        self.assertEqual([d for d, _ in secs], ["1999-11-01", "2004-04-08"])
        for _d, names in secs:
            self.assertEqual(len(names), 30)
        names99 = secs[0][1]
        self.assertIn("3M Company", names99)
        self.assertIn("Altria Group, Incorporated", names99)
        self.assertIn("Microsoft Corporation", names99)
        self.assertNotIn("Chevron Corporation", names99)          # Dropped 列不算成分
        self.assertIn("American International Group, Inc.", secs[1][1])

    def test_ticker_mapping_and_change_day(self):
        snaps, unmapped = u.djia_snapshots(u.parse_djia_wikitext(fake_wikitext()))
        self.assertEqual(unmapped, [])
        by_date = {d: s for d, s, _n in snaps}
        self.assertEqual(sorted(by_date), ["1999-11-01", "2002-05-06", "2004-04-08"])
        self.assertIn("HWP", by_date["1999-11-01"])
        self.assertIn("HPQ", by_date["2002-05-06"])
        self.assertNotIn("HWP", by_date["2002-05-06"])
        self.assertTrue({"AIG", "PFE", "VZ"} <= set(by_date["2004-04-08"]))
        self.assertFalse({"T", "EK", "IP"} & set(by_date["2004-04-08"]))
        self.assertTrue(all(len(s) == 30 for s in by_date.values()))

    def test_month_check(self):
        conn = u.connect(":memory:")
        put_days(conn, weekdays("2000-01-03", "2004-12-31", {"2001-01-01", "2002-01-01", "2004-01-01"}))
        snaps, _ = u.djia_snapshots(u.parse_djia_wikitext(fake_wikitext()))
        u.store_index(conn, "DJIA", [(d, s, n, "wiki", FAT) for d, s, n in snaps])
        chk = u.djia_month_check(conn, today="2004-12-31")
        self.assertEqual(chk["months"], 60)
        self.assertEqual(chk["bad"], [])
        # 故意弄壞一份（29 檔＋一個對不到的名稱）→ 要被列出來
        bad = list(snaps[-1][1])[:28] + ["UNMAPPED:Foo Corp"]
        u.store_index(conn, "DJIA", [(d, s, n, "wiki", FAT) for d, s, n in snaps[:-1]] +
                      [(snaps[-1][0], bad, None, "wiki", FAT)])
        chk = u.djia_month_check(conn, today="2004-12-31")
        self.assertEqual(chk["bad"][0]["month"], "2004-05")       # 2004-04-08 生效，第一個受影響的月初是 5 月
        self.assertEqual(chk["bad"][0]["n"], 29)
        self.assertEqual(chk["bad"][0]["unmapped"], ["UNMAPPED:Foo Corp"])

    def test_unmapped_name_flagged(self):
        secs = [("2001-01-02", ["Totally Unknown Widgets Inc."] + DJIA_NAMES_A[1:])]
        _snaps, unmapped = u.djia_snapshots(secs, from_date="2001-01-02")
        # 每份名單都要列出（2002-05-06 是 HWP→HPQ 代號變更日切出的那份）
        self.assertEqual(unmapped, [("2001-01-02", "Totally Unknown Widgets Inc."),
                                    ("2002-05-06", "Totally Unknown Widgets Inc.")])


class TestNasdaqConstituents(unittest.TestCase):
    def test_monthly_first_trading_day_and_empty_log(self):
        conn = u.connect(":memory:")
        put_days(conn, weekdays("2004-05-03", "2004-12-31", {"2004-07-05"}))

        def handler(url, data):
            self.assertEqual(url, u.NASDAQ_WEIGHTING_URL)
            d = data["tradeDate"][:10]
            if d < "2004-10-01":
                return b'{"aaData":[]}'
            syms = [{"Name": "INTEL CP  ##  ", "Symbol": "INTC"}, {"Name": "ALTERA CP ##", "Symbol": "ALTR"}]
            if d >= "2004-12-01":
                syms = syms[:1] + [{"Name": "NEW CO", "Symbol": "NEWC"}]
            return json.dumps({"aaData": syms}).encode()

        http = FakeHttp(handler)
        rep = u.sync_nasdaq_index(conn, http, "SOX", today="2004-12-31")
        dates = [c[1]["tradeDate"][:10] for c in http.calls]
        self.assertEqual(dates, ["2004-06-01", "2004-07-01", "2004-08-02", "2004-09-01", "2004-10-01",
                                 "2004-11-01", "2004-12-01"])
        self.assertTrue(all(c[1]["timeOfDay"] == "SOD" for c in http.calls))
        self.assertEqual(rep["first"], "2004-10-01")
        st = u.status(conn, today="2004-12-31")
        self.assertEqual(st["indexes"]["SOX"]["empty_before_first"], ["2004-06-01", "2004-07-01", "2004-08-02", "2004-09-01"])
        self.assertEqual(st["indexes"]["SOX"]["gaps_after_first"], [])
        self.assertEqual(u.members_on(conn, "SOX", "2004-11-15"), ["ALTR", "INTC"])
        self.assertEqual(u.removed_members(conn, "SOX", "2004-01-01", "2004-12-31")[0]["symbol"], "ALTR")
        names = json.loads(conn.execute("SELECT names FROM us_index_snapshots WHERE snap_date='2004-10-01'").fetchone()[0])
        self.assertEqual(names["INTC"], "INTEL CP")

    def test_requires_calendar(self):
        conn = u.connect(":memory:")
        with self.assertRaises(pd_mod.PublicDataError):
            u.sync_nasdaq_index(conn, FakeHttp(lambda *_: b""), "NDX", today="2004-01-31")


def yahoo_payload(rows, field="close"):
    ts = [int(dt.datetime.fromisoformat(d + "T14:30:00+00:00").timestamp()) for d, _ in rows]
    vals = [v for _, v in rows]
    ind = {"quote": [{"close": vals}]}
    if field == "adjclose":
        ind = {"quote": [{"close": [v * 2 if v else v for v in vals]}], "adjclose": [{"adjclose": vals}]}
    return json.dumps({"chart": {"result": [{"meta": {"gmtoffset": -18000}, "timestamp": ts, "indicators": ind}]}}).encode()


def nasdaq_payload(rows):
    return json.dumps({"aaData": [{"TimeStamp": d + "T00:00:00", "Value": v} for d, v in reversed(rows)]}).encode()


class TestBenchmarks(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(u.parse_nasdaq_history(nasdaq_payload([("2009-12-22", 100.0), ("2009-12-23", 101.5)])),
                         [("2009-12-22", 100.0), ("2009-12-23", 101.5)])
        self.assertEqual(u.parse_yahoo_chart(yahoo_payload([("1988-01-04", 256.0), ("1988-01-05", None),
                                                            ("1988-01-06", 258.0)])),
                         [("1988-01-04", 256.0), ("1988-01-06", 258.0)])
        self.assertEqual(u.parse_yahoo_chart(yahoo_payload([("1998-01-20", 50.0)], "adjclose"), "adjclose"),
                         [("1998-01-20", 50.0)])

    def test_parse_filters_non_positive_and_non_finite(self):
        raw_nq = json.dumps({
            "aaData": [
                {"TimeStamp": "2012-10-26T00:00:00", "Value": 2980.5},
                {"TimeStamp": "2012-10-29T00:00:00", "Value": 0.0},
                {"TimeStamp": "2012-10-30T00:00:00", "Value": -5.0},
                {"TimeStamp": "2012-10-31T00:00:00", "Value": "NaN"},
                {"TimeStamp": "2012-11-01T00:00:00", "Value": "Infinity"},
                {"TimeStamp": "2012-11-02T00:00:00", "Value": 3010.2},
            ],
        }).encode()
        self.assertEqual(
            u.parse_nasdaq_history(raw_nq),
            [("2012-10-26", 2980.5), ("2012-11-02", 3010.2)],
        )
        raw_yh = yahoo_payload([
            ("2020-01-02", 100.0),
            ("2020-01-03", 0.0),
            ("2020-01-06", -12.3),
            ("2020-01-07", 102.5),
        ])
        self.assertEqual(
            u.parse_yahoo_chart(raw_yh),
            [("2020-01-02", 100.0), ("2020-01-07", 102.5)],
        )

    def test_clean_invalid_benchmarks_updates_meta_and_status(self):
        conn = u.connect(":memory:")
        conn.executemany(
            "INSERT INTO us_benchmarks VALUES (?,?,?,?,?)",
            [
                ("XNDX", "2012-10-26", 2980.5, "src", FAT),
                ("XNDX", "2012-10-29", 0.0, "src", FAT),
                ("XNDX", "2012-10-31", 2995.0, "src", FAT),
                ("SOX_PR", "2004-10-14", 0.0, "src", FAT),
                ("SOX_PR", "2004-10-15", 412.3, "src", FAT),
                ("SP500TR", "2012-10-26", 2500.0, "src", FAT),
                ("SP500TR", "2012-10-29", 0.0, "src", FAT),
            ],
        )
        conn.executemany(
            "INSERT INTO us_benchmark_meta VALUES (?,?,?,?,?,?,?,?,?)",
            [
                ("XNDX", "XNDX", "total_return", "2012-10-26", "2012-10-31", 3, "src", FAT, None),
                ("SOX_PR", "SOX", "price_return", "2004-10-14", "2004-10-15", 2, "src", FAT, None),
                ("SP500TR", "SP500TR", "total_return", "2012-10-26", "2012-10-29", 2, "src", FAT, None),
            ],
        )
        put_days(conn, ["2012-10-26", "2012-10-29"])
        st_before = u.status(conn, today="2026-12-07")
        self.assertEqual(len(st_before["invalid_benchmarks"]), 3)

        res = u.clean_invalid_benchmarks(conn)
        self.assertEqual(res["removed_count"], 3)
        self.assertEqual(res["updated_series"], ["SOX_PR", "SP500TR", "XNDX"])

        st_after = u.status(conn, today="2026-12-07")
        self.assertEqual(st_after["invalid_benchmarks"], [])
        meta = {b["series"]: b for b in st_after["benchmarks"]}
        self.assertEqual((meta["XNDX"]["first"], meta["XNDX"]["last"], meta["XNDX"]["n"]), ("2012-10-26", "2012-10-31", 2))
        self.assertEqual((meta["SOX_PR"]["first"], meta["SOX_PR"]["last"], meta["SOX_PR"]["n"]), ("2004-10-15", "2004-10-15", 1))
        self.assertEqual(u.trading_days(conn), ["2012-10-26"])

    def test_sync_series_ranges_and_calendar(self):
        starts = {"^SP500TR": "1988-01-04", "DIA": "1998-01-20", "XNDX": "1999-03-04", "XCMP": "2003-09-25",
                  "XSOX": "2009-12-22", "SOX": "2004-09-02"}

        def series(start):
            return [(d, 100.0 + i) for i, d in enumerate(weekdays(start, "2026-11-27")[:5])] + [("2026-11-27", 999.0)]

        def handler(url, data):
            if data:
                return nasdaq_payload(series(starts[data["id"]]))
            sym = "^SP500TR" if "SP500TR" in url else "DIA"
            return yahoo_payload(series(starts[sym]), "adjclose" if sym == "DIA" else "close")

        conn = u.connect(":memory:")
        rep = u.sync_benchmarks(conn, FakeHttp(handler), today="2026-11-29")
        self.assertEqual(rep["SP500TR"]["first"], "1988-01-04")
        self.assertEqual(rep["XSOX"]["first"], "2009-12-22")
        self.assertEqual(rep["DIA_ADJ"]["first"], "1998-01-20")
        self.assertTrue(all(v["last"] == "2026-11-27" for v in rep.values()))
        meta = {r[0]: r for r in conn.execute("SELECT series, kind, source_url, fetched_at FROM us_benchmark_meta")}
        self.assertEqual(set(meta), set(u.BENCHMARKS))
        self.assertEqual(meta["SOX_PR"][1], "price_return")
        self.assertTrue(all(r[2] and r[3] == FAT for r in meta.values()))
        self.assertEqual(u.trading_days(conn)[0], "1988-01-04")
        st = u.status(conn, today="2026-11-29")
        self.assertEqual(st["common_start"], "2009-12-22")      # 受限於 XSOX
        self.assertFalse(any("SOXX" in (b["source_url"] or "") for b in st["benchmarks"]))


SEC_MASTER = """Description:           Master Index of EDGAR Dissemination Feed
Last Data Received:    March 31, 2015

CIK|Company Name|Form Type|Date Filed|Filename
--------------------------------------------------------------------------------
320193|APPLE INC|10-Q|2015-01-28|edgar/data/320193/0001193125-15-023697.txt
320193|APPLE INC|4|2015-01-28|edgar/data/320193/0001181431-15-000001.txt
789019|MICROSOFT CORP|10-K/A|20150130|edgar/data/789019/0000789019-15-000001.txt
1000001|FOREIGN CO|20-F|2015-04-03|edgar/data/1000001/0001000001-15-000009.txt
1000002|SMALL CO|10-KSB|2015-02-02|edgar/data/1000002/0001000002-15-000001.txt
"""


class TestSec(unittest.TestCase):
    def test_parse_master_filters_forms(self):
        rows = u.parse_sec_master(SEC_MASTER)
        self.assertEqual([(r["cik"], r["form"]) for r in rows], [(320193, "10-Q"), (789019, "10-K/A"), (1000001, "20-F")])
        self.assertEqual(rows[0]["accession"], "0001193125-15-023697")
        self.assertEqual(rows[1]["filed"], "2015-01-30")

    def test_next_trading_day(self):
        days = weekdays("2015-01-02", "2015-04-02", {"2015-02-16", "2015-04-03"})
        self.assertEqual(u.next_trading_day(days, "2015-01-28"), ("2015-01-29", "next_trading_day"))
        self.assertEqual(u.next_trading_day(days, "2015-01-30"), ("2015-02-02", "next_trading_day"))   # 週五 → 週一
        self.assertEqual(u.next_trading_day(days, "2015-02-13"), ("2015-02-17", "next_trading_day"))   # 跳過假日
        self.assertEqual(u.next_trading_day(days, "2015-01-31"), ("2015-02-02", "next_trading_day"))   # 週末申報
        self.assertEqual(u.next_trading_day(days, "2015-04-03"), ("2015-04-06", "next_weekday_fallback"))

    def test_store_and_fallback_refresh(self):
        conn = u.connect(":memory:")
        put_days(conn, weekdays("2015-01-02", "2015-04-02"))
        u.store_sec_quarter(conn, "2015Q1", u.parse_sec_master(SEC_MASTER), u.trading_days(conn), n_lines=9,
                            complete=True, source_url=u.SEC_INDEX_URL.format(year=2015, q=1), fetched_at=FAT)
        got = {r[0]: r[1:] for r in conn.execute("SELECT form, filed, avail_date, avail_basis, source_url FROM us_sec_filings")}
        self.assertEqual(got["10-Q"][:3], ("2015-01-28", "2015-01-29", "next_trading_day"))
        self.assertEqual(got["10-K/A"][:3], ("2015-01-30", "2015-02-02", "next_trading_day"))
        self.assertEqual(got["20-F"][2], "next_weekday_fallback")
        self.assertTrue(got["10-Q"][3].endswith("/2015/QTR1/master.gz"))
        self.assertEqual(conn.execute("SELECT name FROM us_sec_companies WHERE cik=320193").fetchone()[0], "APPLE INC")
        # 日曆延長（4/3 假日）後，退回平日的那筆要改成真正的下一個交易日
        put_days(conn, weekdays("2015-04-06", "2015-04-30"))
        self.assertEqual(u.refresh_avail_fallbacks(conn, u.trading_days(conn)), 1)
        self.assertEqual(conn.execute("SELECT avail_date, avail_basis FROM us_sec_filings WHERE form='20-F'").fetchone(),
                         ("2015-04-06", "next_trading_day"))

    def test_sync_skips_complete_quarters_and_no_cache(self):
        import gzip
        conn = u.connect(":memory:")
        put_days(conn, weekdays("2014-12-01", "2015-06-30"))
        conn.execute("INSERT INTO us_sec_index_files VALUES ('2015Q1', 1, 1, 1, 'x', ?)", (FAT,))
        http = FakeHttp(lambda url, data: gzip.compress(SEC_MASTER.encode("latin-1")))
        rep = u.sync_sec(conn, http, from_year=2015, today="2015-05-15")
        self.assertEqual(rep["quarters_skipped"], 1)
        self.assertEqual([c[0].split("full-index/")[1] for c in http.calls], ["2015/QTR2/master.gz"])
        self.assertTrue(all(c[2]["store_cache"] is False for c in http.calls))
        self.assertEqual(conn.execute("SELECT complete FROM us_sec_index_files WHERE quarter='2015Q2'").fetchone()[0], 0)


class TestPriceProvider(unittest.TestCase):
    def test_csv_provider(self):
        p = u.CsvPriceProvider(FIXTURE)
        panel = p.get_prices(["AAA", "BBB"], "2010-01-01", "2010-03-31")
        self.assertEqual(sorted(panel.prices), ["AAA", "BBB"])
        self.assertEqual(panel.prices["AAA"][-1], ("2010-03-01", 12.0, 10.8))   # 日期區間外的 4/1 不收
        self.assertEqual(panel.delistings["BBB"]["delist_date"], "2010-02-26")
        self.assertAlmostEqual(panel.delistings["BBB"]["delist_return"], -0.55)
        self.assertEqual(p.name, "csv")

    def test_survivorship_check(self):
        conn = u.connect(":memory:")
        u.store_index(conn, "SP500", [
            ("2009-12-01", ["AAA", "BBB", "CCC", "DDD"], None, "s", FAT),
            ("2010-03-01", ["AAA", "CCC", "EEE"], None, "s", FAT),       # BBB（面板有）與 DDD（面板沒有）被剔除
        ])
        panel = u.CsvPriceProvider(FIXTURE).get_prices(None, "2010-01-01", "2010-12-31")
        rep = u.survivorship_check(conn, "SP500", panel, "2010-01-01", "2010-12-31")
        self.assertEqual(rep["removed"], 2)
        self.assertEqual(rep["found"], 1)
        self.assertAlmostEqual(rep["ratio"], 0.5)
        self.assertEqual(rep["missing"], ["DDD@2010-03-01"])
        self.assertEqual(rep["by_year"]["2010"]["removed"], 2)
        self.assertEqual(rep["panel_dead"], 1)                          # BBB 中途消失
        self.assertTrue(any("存活偏誤" in w for w in rep["warnings"]))

    def test_survivor_only_panel_warns(self):
        conn = u.connect(":memory:")
        u.store_index(conn, "SP500", [("2010-01-04", ["AAA", "CCC"], None, "s", FAT)])
        with tempfile.TemporaryDirectory() as td:
            rows = ["symbol,date,close,adj_close"] + [f"{s},{d},1,1" for s in ("AAA", "CCC")
                                                     for d in ("2010-01-04", "2011-06-01")]
            (Path(td) / "prices.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
            panel = u.CsvPriceProvider(td).get_prices(None, "2010-01-01", "2011-12-31")
        rep = u.survivorship_check(conn, "SP500", panel, "2010-01-01", "2011-12-31")
        self.assertIsNone(rep["ratio"])
        self.assertEqual(rep["panel_dead"], 0)
        self.assertTrue(any("只有存活者" in w for w in rep["warnings"]))


class TestPublicDataHosts(unittest.TestCase):
    def test_whitelist(self):
        for h in ("indexes.nasdaqomx.com", "query1.finance.yahoo.com", "en.wikipedia.org",
                  "raw.githubusercontent.com", "api.github.com", "www.sec.gov",
                  "api.tiingo.com", "apimedia.tiingo.com"):
            self.assertIn(h, pd_mod.ALLOWED_HOSTS)
            self.assertEqual(pd_mod.PublicHttp.check_host(f"https://{h}/x"), h)
        self.assertLessEqual(pd_mod.HOST_MIN_INTERVAL["www.sec.gov"], 0.25)
        self.assertGreaterEqual(pd_mod.HOST_MIN_INTERVAL["www.sec.gov"], 0.1)    # SEC 上限 10 req/s
        with self.assertRaises(pd_mod.PublicDataError):
            pd_mod.PublicHttp.check_host("https://www.uanalyze.com.tw/x")

    def test_headers_sent_never_written_to_cache(self):
        seen_headers = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'[{"date":"2023-10-13T00:00:00.000Z","close":94.42,"adjClose":94.42}]'

        def fake_open(req, context=None, timeout=None):
            seen_headers.update(dict(req.header_items()))
            return Resp()

        with tempfile.TemporaryDirectory() as td:
            http = pd_mod.PublicHttp(cache_dir=Path(td), opener=fake_open)
            bak = dict(pd_mod.HOST_MIN_INTERVAL)
            pd_mod.HOST_MIN_INTERVAL["api.tiingo.com"] = 0.0
            try:
                raw, _meta = http.fetch(
                    "https://api.tiingo.com/tiingo/daily/ATVI/prices",
                    headers={"Authorization": "Token TOP_SECRET_TOKEN_999"},
                )
                self.assertIn(b"94.42", raw)
                self.assertEqual(seen_headers.get("Authorization"), "Token TOP_SECRET_TOKEN_999")
                for f in Path(td).iterdir():
                    self.assertNotIn("TOP_SECRET_TOKEN_999", f.read_text(encoding="utf-8", errors="ignore"))
            finally:
                pd_mod.HOST_MIN_INTERVAL.update(bak)

    def test_store_cache_false_writes_nothing(self):
        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"payload"

        with tempfile.TemporaryDirectory() as td:
            http = pd_mod.PublicHttp(cache_dir=Path(td), opener=lambda req, context=None, timeout=None: Resp())
            bak = dict(pd_mod.HOST_MIN_INTERVAL)
            pd_mod.HOST_MIN_INTERVAL["www.sec.gov"] = 0.0
            try:
                raw, meta = http.fetch("https://www.sec.gov/Archives/x.gz", store_cache=False)
                self.assertEqual(raw, b"payload")
                self.assertFalse(meta["from_cache"])
                self.assertEqual(list(Path(td).iterdir()), [])
                http.fetch("https://www.sec.gov/Archives/y.gz")
                self.assertEqual(len(list(Path(td).iterdir())), 2)
            finally:
                pd_mod.HOST_MIN_INTERVAL.update(bak)


class TestTiingoAdapter(unittest.TestCase):
    @staticmethod
    def _make_catalog_zip() -> bytes:
        import io
        import zipfile
        csv_text = (
            "ticker,exchange,assetType,priceCurrency,startDate,endDate\n"
            "ATVI,NASDAQ,Stock,USD,1993-10-25,2023-10-13\n"
            "ALTR,NASDAQ,Stock,USD,1988-04-04,2017-10-31\n"
            "ALTR,NASDAQ,Stock,USD,2017-11-01,2025-03-26\n"
            "META,NASDAQ,Stock,USD,2012-05-18,2026-12-04\n"
            "FB,BATS,ETF,USD,2025-06-26,2026-12-04\n"
            "NVDA,NASDAQ,Stock,USD,1999-01-22,2026-12-04\n"
            "0700,HKEX,Stock,HKD,2004-06-16,2026-12-04\n"
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("supported_tickers.csv", csv_text)
        return buf.getvalue()

    def test_parse_catalog_and_prices_filters_bad_values(self):
        cat = u.parse_tiingo_supported_tickers(self._make_catalog_zip())
        self.assertNotIn("0700", cat)
        self.assertEqual([r["endDate"] for r in cat["ALTR"]], ["2017-10-31", "2025-03-26"])

        raw = json.dumps([
            {"date": "2023-10-12T00:00:00.000Z", "open": 94.0, "high": 94.5, "low": 93.8,
             "close": 94.2, "adjClose": 94.2, "volume": 1000, "divCash": 0.0, "splitFactor": 1.0},
            {"date": "2023-10-13T00:00:00.000Z", "close": 0.0, "adjClose": 94.42},
            {"date": "2023-10-14T00:00:00.000Z", "close": 94.42, "adjClose": -1.0},
            {"date": "2023-10-15T00:00:00.000Z", "close": "NaN", "adjClose": 94.42},
            # 模擬下市後連續 0 成交量平盤殭屍尾段（應自動裁切至最後真實交易日）
            {"date": "2023-10-16T00:00:00.000Z", "close": 94.2, "adjClose": 94.2, "volume": 0},
            {"date": "2023-10-17T00:00:00.000Z", "close": 94.2, "adjClose": 94.2, "volume": 0},
        ]).encode("utf-8")
        rows = u.parse_tiingo_prices(raw)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["d"], "2023-10-12")
        self.assertAlmostEqual(rows[0]["adj_close"], 94.2)

    def test_plan_sync_perma_alias_cache_and_provider(self):
        conn = u.connect(":memory:")
        u.store_index(conn, "NDX", [
            ("2013-01-02", ["ALTR", "ATVI", "CEPH", "FB", "NVDA"],
             {"ALTR": "Altera Corp.", "ATVI": "Activision Blizzard", "CEPH": "Cephalon",
              "FB": "FACEBOOK INC", "NVDA": "NVIDIA CORP"}, "s1", FAT),
            ("2015-11-02", ["ATVI", "FB", "NVDA"],
             {"ATVI": "Activision Blizzard", "FB": "FACEBOOK INC", "NVDA": "NVIDIA CORP"}, "s2", FAT),
            ("2022-07-01", ["ATVI", "META", "NVDA"],
             {"ATVI": "Activision Blizzard", "META": "META PLATFORMS", "NVDA": "NVIDIA CORP"}, "s3", FAT),
            ("2023-11-01", ["META", "NVDA"], {"META": "META PLATFORMS", "NVDA": "NVIDIA CORP"}, "s4", FAT),
        ])
        cat = u.parse_tiingo_supported_tickers(self._make_catalog_zip())
        plan = u.plan_tiingo_sync(conn, cat, ("NDX",), start="2010-01-01", end="2026-12-07", delisted_only=True)
        self.assertEqual(plan["pending_recycled_perma"], ["ALTR"])
        self.assertEqual(plan["pending_aliases"], ["FB->META"])
        self.assertEqual(plan["unmatched_sample"], ["CEPH"])
        self.assertEqual(plan["pending_tasks"], 3)        # ALTR (perma) + ATVI (delisted) + FB (alias)
        self.assertEqual(plan["estimated_requests"], 4)   # ALTR 需要 search+prices 共 2 次

        def handler(url, data):
            self.assertNotIn("FAKE_TOK", url)             # token 絕不進 URL query string
            if "/utilities/search" in url:
                return json.dumps([
                    {"name": "Altair Engineering Inc", "ticker": "ALTR", "permaTicker": "US000000083180",
                     "assetType": "Stock", "isActive": False, "countryCode": "US"},
                    {"name": "Altera Corp", "ticker": "ALTR", "permaTicker": "US000000000363",
                     "assetType": "Stock", "isActive": False, "countryCode": "US"},
                ]).encode("utf-8")
            if "/daily/US000000000363/prices" in url:
                return json.dumps([
                    {"date": "2015-10-28T00:00:00.000Z", "close": 52.0, "adjClose": 52.0},
                    {"date": "2017-10-31T00:00:00.000Z", "close": 53.96, "adjClose": 53.96},
                ]).encode("utf-8")
            if "/daily/ATVI/prices" in url:
                return json.dumps([
                    {"date": "2023-10-13T00:00:00.000Z", "close": 94.42, "adjClose": 94.42},
                ]).encode("utf-8")
            if "/daily/META/prices" in url:
                return json.dumps([
                    {"date": "2022-06-28T00:00:00.000Z", "close": 160.0, "adjClose": 160.0},
                    {"date": "2022-07-15T00:00:00.000Z", "close": 164.7, "adjClose": 164.7},
                    {"date": "2025-01-02T00:00:00.000Z", "close": 600.0, "adjClose": 600.0},
                ]).encode("utf-8")
            raise AssertionError(f"unexpected url: {url}")

        http = FakeHttp(handler)
        rep = u.sync_tiingo_prices(
            conn, http, index_codes=("NDX",), start="2010-01-01", end="2026-12-07",
            delisted_only=True, max_requests=10, api_key="FAKE_TOK", catalog=cat,
        )
        self.assertEqual(rep["synced_count"], 3)
        self.assertEqual(rep["requests_used"], 4)
        self.assertFalse(rep["rate_limited"])
        self.assertTrue(all(c[2]["headers"]["Authorization"] == "Token FAKE_TOK" for c in http.calls))
        self.assertTrue(all(c[2]["store_cache"] is False for c in http.calls))

        # 第二次重跑：3 檔都已快取，應 0 請求全數跳過
        http2 = FakeHttp(handler)
        rep2 = u.sync_tiingo_prices(
            conn, http2, index_codes=("NDX",), start="2010-01-01", end="2026-12-07",
            delisted_only=True, max_requests=10, api_key="FAKE_TOK", catalog=cat,
        )
        self.assertEqual(rep2["requests_used"], 0)
        self.assertEqual(rep2["skipped_cached"], 3)

        # TiingoPriceProvider 離線讀取 + 改名不超區間 + survivorship_check
        prov = u.TiingoPriceProvider(conn)
        self.assertEqual(prov.name, "tiingo")
        panel = prov.get_prices(None, "2010-01-01", "2026-12-07")
        self.assertEqual(panel.prices["ALTR"][0], ("2015-10-28", 52.0, 52.0))
        self.assertEqual(panel.delistings["ALTR"]["perma_ticker"], "US000000000363")
        self.assertNotIn("FB", panel.delistings)          # 純改名不標成下市
        self.assertTrue(all(d <= "2022-07-15" for d, _, _ in panel.prices["FB"]))
        # 日期視窗只查 2024-2026 時，2017/2023 下市股不應出現在 delistings
        panel_late = prov.get_prices(None, "2024-01-01", "2026-12-07")
        self.assertEqual(panel_late.delistings, {})

        chk = u.survivorship_check(conn, "NDX", panel, "2015-01-01", "2024-01-01", tolerance_days=25)
        self.assertEqual(chk["removed"], 4)               # ALTR, ATVI, CEPH, FB
        self.assertEqual(chk["found"], 3)                 # 除 CEPH 外全數命中

    def test_hidden_etf_shadow_falls_back_to_perma_ticker(self):
        """重現 CA / ARMH 真實案例：CSV 只有單一 Stock 列但 API 代號被新 ETF 蓋掉時，自動切 permaTicker 救回。"""
        import io
        import zipfile
        csv_text = (
            "ticker,exchange,assetType,priceCurrency,startDate,endDate\n"
            "CA,NASDAQ,Stock,USD,1984-09-07,2018-11-06\n"
            "ARMH,NYSE ARCA,Stock,USD,1998-04-17,2026-05-28\n"
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("supported_tickers.csv", csv_text)
        cat = u.parse_tiingo_supported_tickers(buf.getvalue())

        conn = u.connect(":memory:")
        u.store_index(conn, "NDX", [
            ("2013-01-02", ["CA", "ARMH"], {"CA": "CA INC", "ARMH": "ARM HOLDINGS"}, "s1", FAT),
            ("2016-10-01", ["CA"], {"CA": "CA INC"}, "s2", FAT),
            ("2018-12-03", ["NVDA"], {"NVDA": "NVIDIA"}, "s3", FAT),
        ])

        def handler(url, data):
            if "/daily/CA/prices" in url:
                return b"[]"  # 被同名債券 ETF 蓋台回 0 筆
            if "/daily/ARMH/prices" in url:
                # 假設回傳 2025 年新 ETF 價格（遠晚於 2016-10-01 成員結束日）
                return json.dumps([{"date": "2025-04-01T00:00:00.000Z", "close": 100.0, "adjClose": 100.0}]).encode()
            if "/utilities/search" in url and "query=CA" in url:
                return json.dumps([
                    {"name": "XTRACKERS CA MUNI ETF", "ticker": "CA", "permaTicker": "US000000112853",
                     "assetType": "ETF", "isActive": False, "countryCode": "US"},
                    {"name": "CA Inc", "ticker": "CA", "permaTicker": "US000000000517",
                     "assetType": "Stock", "isActive": False, "countryCode": "US"},
                ]).encode()
            if "/utilities/search" in url and "query=ARMH" in url:
                return json.dumps([
                    {"name": "ARM HOLDINGS PLC", "ticker": "ARMH", "permaTicker": "US000000004916",
                     "assetType": "Stock", "isActive": False, "countryCode": "US"},
                ]).encode()
            if "/daily/US000000000517/prices" in url:
                return json.dumps([
                    {"date": "2018-11-05T00:00:00.000Z", "close": 44.45, "adjClose": 44.45},
                ]).encode()
            if "/daily/US000000004916/prices" in url:
                return json.dumps([
                    {"date": "2016-09-02T00:00:00.000Z", "close": 67.1, "adjClose": 67.1},
                ]).encode()
            raise AssertionError(f"unexpected url: {url}")

        rep = u.sync_tiingo_prices(
            conn, FakeHttp(handler), index_codes=("NDX",), start="2013-01-01", end="2026-12-07",
            delisted_only=True, max_requests=10, api_key="FAKE_TOK", catalog=cat,
        )
        self.assertEqual(rep["synced_count"], 2)
        by_sym = {x["symbol"]: x for x in rep["synced"]}
        self.assertEqual(by_sym["CA"]["query_id"], "US000000000517")
        self.assertEqual(by_sym["ARMH"]["query_id"], "US000000004916")
        panel = u.TiingoPriceProvider(conn).get_prices(["CA", "ARMH"], "2013-01-01", "2026-12-07")
        self.assertEqual(panel.prices["CA"], [("2018-11-05", 44.45, 44.45)])
        self.assertEqual(panel.prices["ARMH"], [("2016-09-02", 67.1, 67.1)])

    def test_sync_stops_cleanly_on_429(self):
        import urllib.error
        conn = u.connect(":memory:")
        u.store_index(conn, "NDX", [
            ("2015-01-02", ["ATVI", "ALTR"], {"ALTR": "Altera Corp."}, "s1", FAT),
            ("2024-01-02", ["NVDA"], None, "s2", FAT),
        ])
        cat = u.parse_tiingo_supported_tickers(self._make_catalog_zip())
        calls = {"n": 0}

        def handler(url, data):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", hdrs=None, fp=None)
            return b"[]"

        rep = u.sync_tiingo_prices(
            conn, FakeHttp(handler), index_codes=("NDX",), start="2015-01-01", end="2026-12-07",
            delisted_only=True, max_requests=10, api_key="FAKE_TOK", catalog=cat,
        )
        self.assertTrue(rep["rate_limited"])
        self.assertEqual(rep["requests_used"], 1)


class TestYahooSyncAndCombinedProvider(unittest.TestCase):
    @staticmethod
    def _yahoo_ohlc_json(
        rows: list[tuple[str, float | None, float | None, float | None, float | None, float | None, float | None]],
        *,
        divs: list[tuple[str, float]] = (),
        splits: list[tuple[str, float, float]] = (),
    ) -> bytes:
        ts, ops, his, los, cls, adjs, vols = [], [], [], [], [], [], []
        for d, op, hi, lo, cl, ad, vol in rows:
            ts.append(int(dt.datetime.fromisoformat(d + "T14:30:00+00:00").timestamp()))
            ops.append(op)
            his.append(hi)
            los.append(lo)
            cls.append(cl)
            adjs.append(ad)
            vols.append(vol)
        events: dict = {}
        if divs:
            events["dividends"] = {
                str(i): {
                    "date": int(dt.datetime.fromisoformat(d + "T14:30:00+00:00").timestamp()),
                    "amount": amt,
                }
                for i, (d, amt) in enumerate(divs)
            }
        if splits:
            events["splits"] = {
                str(i): {
                    "date": int(dt.datetime.fromisoformat(d + "T14:30:00+00:00").timestamp()),
                    "numerator": num,
                    "denominator": den,
                }
                for i, (d, num, den) in enumerate(splits)
            }
        payload = {
            "chart": {
                "result": [
                    {
                        "meta": {"gmtoffset": -18000},
                        "timestamp": ts,
                        "events": events,
                        "indicators": {
                            "quote": [{"open": ops, "high": his, "low": los, "close": cls, "volume": vols}],
                            "adjclose": [{"adjclose": adjs}],
                        },
                    }
                ]
            }
        }
        return json.dumps(payload).encode("utf-8")

    def test_parse_yahoo_ohlc_clamps_bounds_and_events(self):
        raw = self._yahoo_ohlc_json(
            [
                # 故意讓 high 低於 close、low 高於 open，驗證自動夾緊 low <= open,close <= high
                ("2025-03-03", 100.0, 99.0, 101.0, 105.0, 104.0, 5000.0),
                # 非正 close 或 adj_close 必須過濾
                ("2025-03-04", 100.0, 102.0, 99.0, 0.0, 100.0, 100.0),
                ("2025-03-05", 100.0, 102.0, 99.0, 101.0, -5.0, 100.0),
            ],
            divs=[("2025-03-03", 0.75)],
            splits=[("2025-03-03", 2.0, 1.0)],
        )
        rows = u.parse_yahoo_ohlc(raw)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["d"], "2025-03-03")
        self.assertEqual((r["open"], r["high"], r["low"], r["close"], r["adj_close"]), (100.0, 105.0, 99.0, 105.0, 104.0))
        self.assertAlmostEqual(r["div_cash"], 0.75)
        self.assertAlmostEqual(r["split_factor"], 2.0)

    def test_sync_yahoo_never_overwrites_tiingo_and_blocks_recycled_shells(self):
        conn = u.connect(":memory:")
        # SNDK: 2010-2016 舊實體退出後於 2025 重新入榜；OLDT: 已下市且 Tiingo 已覆蓋；SHELL: 2015 退出但 Yahoo 只有 2025 新 ETF
        u.store_index(
            conn,
            "SOX",
            [
                ("2010-01-04", ["SNDK", "OLDT", "SHELL", "NVDA"], None, "s1", FAT),
                ("2016-06-01", ["NVDA"], None, "s2", FAT),
                ("2025-03-03", ["NVDA", "SNDK"], None, "s3", FAT),
            ],
        )
        # 預先寫入 Tiingo 權威舊段（含重疊日 2016-05-10 close=75.5）與 OLDT 下市紀錄
        conn.executemany(
            "INSERT INTO us_prices VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("SNDK", "2016-05-10", 75.0, 76.0, 74.8, 75.5, 75.5, 1000.0, 0.0, 1.0, "tiingo", "US0001", FAT),
                ("OLDT", "2015-12-01", 20.0, 21.0, 19.5, 20.5, 20.5, 500.0, 0.0, 1.0, "tiingo", "OLDT", FAT),
            ],
        )
        conn.executemany(
            "INSERT INTO us_price_meta VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("SNDK", "US0001", "tiingo", "SanDisk Old", "US0001", "2016-05-10", "2016-05-10", 1, 1, "2016-05-10", FAT),
                ("OLDT", "OLDT", "tiingo", "Old Tech", None, "2015-12-01", "2015-12-01", 1, 1, "2015-12-01", FAT),
            ],
        )
        conn.commit()

        def handler(url, data):
            self.assertNotIn("/OLDT?", url, "Tiingo 已覆蓋之舊剔除股不得再向 Yahoo 發送請求")
            if "/SNDK?" in url:
                # 故意包含 2016-05-10 假價格 999.0，驗證絕不覆蓋 source='tiingo'
                return self._yahoo_ohlc_json(
                    [
                        ("2016-05-10", 999.0, 999.0, 999.0, 999.0, 999.0, 10.0),
                        ("2025-03-04", 48.0, 51.0, 47.5, 50.0, 50.0, 8000.0),
                    ]
                )
            if "/SHELL?" in url:
                # 2016-06 早已退出指數，Yahoo 首筆卻在 2025-08（借殼重用新 ETF），必須拒收
                return self._yahoo_ohlc_json([("2025-08-01", 25.0, 25.5, 24.8, 25.2, 25.2, 200.0)])
            if "/NVDA?" in url or "/SPY?" in url:
                return self._yahoo_ohlc_json([("2025-03-04", 120.0, 122.0, 119.0, 121.0, 121.0, 9999.0)])
            raise AssertionError(f"unexpected url: {url}")

        rep = u.sync_yahoo_prices(
            conn,
            FakeHttp(handler),
            index_codes=("SOX",),
            etfs=("SPY",),
            start="2010-01-01",
            end="2026-12-07",
            fresh_ttl_seconds=0,
        )
        self.assertEqual(rep["skipped_tiingo_covered"], 1)  # OLDT
        self.assertEqual(len(rep["rejected_recycled"]), 1)  # SHELL
        self.assertTrue(rep["rejected_recycled"][0].startswith("SHELL@"))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM us_prices WHERE symbol='SHELL'").fetchone()[0], 0)

        # 驗證 SNDK 2016-05-10 維持 tiingo 75.5 未被 Yahoo 999.0 覆蓋，且 2025-03-04 Yahoo 50.0 分區共存
        sndk_rows = conn.execute(
            "SELECT d, close, source FROM us_prices WHERE symbol='SNDK' ORDER BY d"
        ).fetchall()
        self.assertEqual(sndk_rows, [("2016-05-10", 75.5, "tiingo"), ("2025-03-04", 50.0, "yahoo")])

        comb = u.CombinedUsPriceProvider(conn).get_prices(None, "2010-01-01", "2026-12-07")
        self.assertEqual(comb.prices["SNDK"], [("2016-05-10", 75.5, 75.5), ("2025-03-04", 50.0, 50.0)])
        self.assertIn("OLDT", comb.delistings)

    def test_incremental_dividend_drift_triggers_full_yahoo_refresh_preserving_tiingo(self):
        conn = u.connect(":memory:")
        u.store_index(conn, "NDX", [("2020-01-02", ["AAPL"], None, "s1", FAT)])
        # 先塞入 1 筆早期 tiingo + 265 筆舊版 yahoo（未除息前 adj_close = 100.0）
        conn.execute(
            "INSERT INTO us_prices VALUES ('AAPL','2019-12-31',70,71,69,70,70,100,0,1,'tiingo','AAPL',?)",
            (FAT,),
        )
        base_days = weekdays("2024-01-02", "2025-03-05")[:265]
        conn.executemany(
            "INSERT INTO us_prices VALUES (?,?,?,?,?,?,?,?,?,?,'yahoo','AAPL',?)",
            [("AAPL", d, 100.0, 101.0, 99.0, 100.0, 100.0, 1000.0, 0.0, 1.0, "2025-03-05T00:00:00") for d in base_days],
        )
        conn.execute(
            "INSERT INTO us_price_meta VALUES ('AAPL','AAPL','yahoo','Apple',NULL,?,?,265,0,NULL,'2025-03-05T00:00:00')",
            (base_days[0], base_days[-1]),
        )
        conn.commit()

        calls: list[str] = []

        def handler(url, data):
            calls.append(url)
            # 模擬新配息後 Yahoo 回溯把全部歷史 adj_close 下修 2%（98.0），外加新一天 2025-03-06
            all_d = [*base_days, "2025-03-06"]
            return self._yahoo_ohlc_json(
                [(d, 100.0, 101.0, 99.0, 100.0, 98.0, 1000.0) for d in all_d]
            )

        rep = u.sync_yahoo_prices(
            conn,
            FakeHttp(handler),
            index_codes=("NDX",),
            etfs=(),
            start="2020-01-01",
            end="2025-03-10",
            active_only=True,
            fresh_ttl_seconds=0,
        )
        # 第一次增量請求偵測到重疊日 adj_close 偏移 2% > 1e-4，自動發第二次全段請求重刷
        self.assertEqual(len(calls), 2)
        self.assertEqual(rep["synced_count"], 1)
        self.assertFalse(rep["synced"][0]["incremental"])
        # 早期第一天 Yahoo adj_close 已同步更新為 98.0，無斷層；且 2019-12-31 tiingo 列毫髮無傷
        first_y = conn.execute("SELECT adj_close FROM us_prices WHERE symbol='AAPL' AND d=?", (base_days[0],)).fetchone()[0]
        self.assertAlmostEqual(first_y, 98.0)
        tiingo_row = conn.execute("SELECT adj_close, source FROM us_prices WHERE symbol='AAPL' AND d='2019-12-31'").fetchone()
        self.assertEqual(tiingo_row, (70.0, "tiingo"))


class TestCli(unittest.TestCase):
    def test_status_on_empty_db(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as td:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = u.main(["--status", "--db", str(Path(td) / "t.db")])
            self.assertEqual(rc, 0)
            self.assertIn("道瓊每月 30 檔檢查", buf.getvalue())
            self.assertIn("SOX", buf.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
