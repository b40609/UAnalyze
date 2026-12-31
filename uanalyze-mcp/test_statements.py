"""三表與直接下載的離線驗證。"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from holdings import statement_inputs as data, statements as model, us_supply_chain as sec
from holdings.store import Store


def annual():
    facts = {}
    def add(tag, value, start=None, end="2025-12-31", accn="a"):
        row = dict(accn=accn, filed="2026-02-01", form="10-K", fp="FY", end=end, val=value*1e6)
        if start:
            row["start"] = start
        facts.setdefault(tag, {"units":{"USD":[]}})["units"]["USD"].append(row)
    cash = "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"
    add(cash, 12, end="2024-12-31")
    for tag, val in {"Assets":100, "Liabilities":40, "StockholdersEquity":60, cash:22,
                     "CashAndCashEquivalentsAtCarryingValue":20, "AccountsReceivableNetCurrent":10,
                     "PropertyPlantAndEquipmentNet":40, "InventoryNet":10,
                     "AccountsPayableCurrent":10, "LongTermDebt":20}.items():
        add(tag, val)
    for tag,val in {sec._REV_TAGS[0]:100, sec._COGS_TAGS[0]:60, "ProfitLoss":16,
                    "IncomeTaxExpenseBenefit":4, "OperatingIncomeLoss":20,
                    "NetCashProvidedByUsedInOperatingActivities":24,
                    "NetCashProvidedByUsedInInvestingActivities":-10,
                    "NetCashProvidedByUsedInFinancingActivities":-4, "Depreciation":4,
                    sec._CAPEX_TAGS[0]:10, "PaymentsOfDividends":4}.items():
        add(tag, val, "2025-01-01")
    add(sec._REV_TAGS[0], 77, "2025-10-01")
    add(sec._REV_TAGS[0], 88, "2025-01-01", accn="other")
    return {"cik":789019, "facts":{"us-gaap":facts}}


def parse(doc):
    return data.us_annual("MSFT", json.dumps(doc).encode())


class Forecast(unittest.TestCase):
    def setUp(self):
        self.base = parse(annual())

    def test_annual_scope_and_math(self):
        result = model.forecast(self.base, growth=10, borrowing=2, rate_pct=10)
        first, second, third = result["years"]
        self.assertEqual(result["restricted_cash"], 2)
        self.assertEqual(first["cash_flow"]["opening"], 20)
        self.assertAlmostEqual(first["income"]["revenue"], 110)
        self.assertAlmostEqual(first["income"]["net"], (22.4-.1)*.8)
        self.assertAlmostEqual(first["cash_flow"]["wc_change"], 1)
        self.assertAlmostEqual(first["cash_flow"]["cfo"], (22.4-.1)*.8+3)
        self.assertAlmostEqual(first["balance"]["ppe"], 47)
        self.assertAlmostEqual(second["cash_flow"]["depreciation"], 4.7)
        self.assertAlmostEqual(third["balance"]["debt"], 26)
        self.assertIn("資產負債表", model.render(result))
        for r in result["years"]:
            self.assertLess(max(map(abs, r["checks"].values())), 1e-8)
        second["balance"]["equity"] += 1
        with self.assertRaises(data.Missing):
            model.check_year(first["balance"], second)

    def test_stress_and_gaps(self):
        result = model.forecast(dict(self.base, inventory=None, debt=None, dividends=None), capex_pct=150)
        self.assertGreater(result["years"][0]["funding_gap"], 0)
        self.assertIsNone(result["years"][0]["balance"]["inventory"])
        self.assertIn("缺口", model.render(result))
        for kwargs in (dict(growth=float("nan")), dict(margin_shift=90), dict(years=6),
                       dict(borrowing=-10, rate_pct=5), dict(tax_pct=-1), dict(borrowing=1)):
            with self.assertRaises(data.Missing):
                model.forecast(self.base, **kwargs)
        for change in (dict(assets=101), dict(cfo=25), dict(pretax=-1), dict(cash=23)):
            self.assertFalse(model.report(model.forecast, dict(self.base, **change))["ok"])

    def test_invalid_versions(self):
        for change in ("amend", "currency", "conflict", "cik"):
            doc = annual()
            assets = doc["facts"]["us-gaap"]["Assets"]["units"]
            if change == "amend":
                assets["USD"].append(dict(assets["USD"][0], form="10-K/A", filed="2026-02-10"))
            elif change == "currency":
                assets["EUR"] = assets.pop("USD")
            elif change == "cik":
                doc["cik"] = 0
            else:
                assets["USD"].append(dict(assets["USD"][0], val=5))
            with self.assertRaises(data.Missing):
                parse(doc)

    def test_mops_trailing(self):
        bs = {"資產總額":[100], "負債總額":[40], "權益總額":[60], "現金及約當現金":[20],
              "應收帳款淨額":[10], "應付帳款":[10], "不動產、廠房及設備":[40]}
        inc = {"營業收入合計":100, "營業成本合計":60, "營業利益（損失）":20,
               "稅前淨利（淨損）":20, "本期淨利（淨損）":16}
        cf = {"取得不動產、廠房及設備":-10, "折舊費用":4, "營業活動之淨現金流入（流出）":24,
              "投資活動之淨現金流入（流出）":-10, "籌資活動之淨現金流入（流出）":-4}
        def table(pd, url, code, roc, q, sources):
            if url == data.MOPS_BALANCE_SHEET:
                return bs
            if url == data.MOPS_CASH_FLOW:
                return {**{k:[v*.9] if q==4 else [v*.8,v*.7] for k,v in cf.items()},
                        "期末現金及約當現金餘額":[20,10]}
            return {k:[v*.9] if q==4 else [5,5,v*.8,v*.7] for k,v in inc.items()}
        with patch.object(data, "_tw_table", side_effect=table):
            base = data.taiwan("1234", "2026Q3")
            self.assertAlmostEqual(base["revenue"], 100)
            self.assertAlmostEqual(base["cfo"], 24)
            self.assertTrue(model.forecast(base)["ok"])
            del inc["營業收入合計"]
            with self.assertRaises(data.Missing):
                data.taiwan("1234", "2026Q3")

    def test_first_quarter_layout(self):
        html = ("民國115年第1季單位：新台幣仟元 綜合損益表 "
                "115年01月01日至115年03月31日115年第1季114年01月01日至114年03月31日114年第1季"
                "<table><tr><td>營業收入合計</td>" +
                "".join(f"<td>{v}</td><td>100%</td>" for v in (104, 104, 95, 95)) + "</tr></table>")
        with patch.object(data.PublicData, "_mops_post", return_value=(html, {})):
            rows = data._tw_table(data.PublicData(), data.MOPS_INCOME_STATEMENT, "1234", 115, 1, [])
            self.assertEqual(rows["營業收入合計"], [104, 95])
            with self.assertRaises(data.Missing):
                data._tw_table(data.PublicData(), data.MOPS_INCOME_STATEMENT, "1234", 115, 2, [])

    def test_financial(self):
        st = Store(":memory:")
        self.addCleanup(st.db.close)
        st.upsert("fin_market", [dict(code="1234", date="2025Q4", sector_type="bank")])
        self.assertIn("金融業", model.report(model.for_tw, st, "1234")["reason"])


class Live(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.http = data.CachedHttp(cache_dir=Path(td.name))
        self.st = Store(":memory:")
        self.addCleanup(self.st.db.close)
        self.url = data.SEC_FACTS_URL.format(cik=sec.US_CUSTOMERS["MSFT"]["cik"])
        self.path = self.http._cache_file(self.url, None)
        self.raw = json.dumps(annual()).encode()
        self.meta = dict(url=self.url, from_cache=False, fetched_at="2026-03-01T00:00:00")
        self.targets = ["MSFT"]

    def sync(self):
        return sec.sync_us_sec_customers(self.st, tickers=self.targets, http=self.http, live=True,
                                         log=lambda *_: None)

    def test_verified_and_preserved(self):
        with patch.object(self.http, "fetch", return_value=(self.raw, self.meta)) as fetch:
            result = self.sync()
            self.assertEqual(result["errors"], [])
            self.assertEqual(result["receipts"]["MSFT"]["sha256"], hashlib.sha256(self.raw).hexdigest())
            self.assertTrue(fetch.call_args.kwargs["force_refresh"])
            self.assertFalse(fetch.call_args.kwargs["store_cache"])
        self.assertEqual(self.http.fetch(self.url)[0], self.raw)
        for raw, meta in ((b"{}", self.meta), (self.raw, dict(self.meta, from_cache=True)),
                          (self.raw.replace(b"2025-", b"2024-"), self.meta)):
            with patch.object(self.http, "fetch", return_value=(raw, meta)):
                self.assertTrue(self.sync()["errors"])
                self.assertEqual(self.path.read_bytes(), self.raw)
        self.path.write_bytes(b"invalid")
        with self.assertRaises(data.Missing):
            self.http.fetch(self.url)

    def test_older_than_database(self):
        self.st.upsert("us_sec_facts", [dict(ticker="MSFT", end_date="2026-03-31", filed="2026-04-30")])
        with patch.object(self.http, "fetch", return_value=(self.raw, self.meta)):
            self.assertTrue(self.sync()["errors"])
            self.assertFalse(self.path.exists())

    def test_no_stale_report(self):
        with patch.object(sec, "sync_us_sec_customers", return_value=dict(errors=["429"])):
            snap = sec.customer_report(self.st, live=True, forecasts=True)
            self.assertFalse(snap["ready"])
            self.assertNotIn("statements", snap)
            self.assertIn("未完成", sec.customer_markdown(snap))

    def test_combined_report(self):
        with patch.object(self.http, "fetch", return_value=(self.raw, self.meta)):
            status = self.sync()
        with patch.object(sec, "sync_us_sec_customers", return_value=status), patch.object(
                data.CachedHttp, "fetch", return_value=(self.raw, self.meta)):
            snap = sec.customer_report(self.st, tickers=["MSFT"], live=True, forecasts=True)
            self.assertTrue(snap["statements"]["MSFT"]["ok"])
            self.assertIn("三表預測", sec.customer_markdown(snap))
        with patch.object(data.CachedHttp, "fetch", return_value=(self.raw + b" ", self.meta)):
            result = model.report(model.for_us, "MSFT", receipt=status["receipts"]["MSFT"])
            self.assertFalse(result["ok"])

    def test_rate_limit(self):
        self.targets.append("META")
        with patch.object(self.http, "fetch", side_effect=ValueError("429")) as fetch:
            self.assertTrue(self.sync()["errors"])
            self.assertEqual(fetch.call_count, 1)
            self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
