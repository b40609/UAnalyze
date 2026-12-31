"""三表與直接下載的離線驗證。"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from holdings import statement_inputs as data, statements as model, us_supply_chain as sec
from holdings.store import Store
from holdings import tifrs, sec_segments as segments, statement_scenarios as scenarios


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


class BulkReports(unittest.TestCase):
    def test_period_identity_and_scale(self):
        raw = b"""<html><unit id="t"><measure>iso4217:TWD</measure></unit>
        <context id="a"><identifier>1234</identifier><startDate>2026-01-01</startDate><endDate>2026-09-30</endDate></context>
        <context id="q"><identifier>1234</identifier><startDate>2026-07-01</startDate><endDate>2026-09-30</endDate></context>
        <tr><td>4000</td><td><nonFraction contextRef="a" unitRef="t" scale="3">1,500</nonFraction>
        <nonFraction contextRef="q" unitRef="t" scale="3">10</nonFraction></td></tr>
        <tr><td>B02700</td><td><nonFraction contextRef="a" unitRef="t" scale="0" sign="-">2,000</nonFraction></td></tr></html>"""
        parsed = tifrs.parse(raw, "1234", "2026Q3")
        self.assertEqual(parsed["current"], {"4000":1500, "B02700":-2})
        for bad in (raw.replace(b"1234",b"1235"), raw.replace(b"TWD",b"USD"),
                    raw.replace(b"2026-09-30",b"2026-06-30"), b"<!DOCTYPE x>"+raw):
            with self.assertRaises(data.Missing):
                tifrs.parse(bad, "1234", "2026Q3")

    def test_verified_totals(self):
        quarter = {"1XXX":10, "2XXX":4, "3XXX":6, "8200":2, "AAAA":3, "E00100":5, "E00200":8, "EEEE":3}
        total = dict(date="2026Q3", total_assets=10)
        original = dict(current=quarter, prior=quarter)
        tifrs.verify_company(total, original, original)
        for change in ({"2XXX":5},{"E00200":10},{"AAAA":1}):
            with self.assertRaises(data.Missing):
                tifrs.verify_company(total, dict(original, current={**quarter, **change}), original)
        with self.assertRaises(data.Missing):
            tifrs.verify_company(dict(total, total_assets=11), original, original)

    def test_optional_balances_and_cash_reconciliation(self):
        b = dict(parse(annual()), unit="新台幣仟元", ar=None, ap=None, cash_components=2,
                 cash_details={"E00210":20, "E00240":2})
        result = model.forecast(b)
        self.assertIsNone(result["years"][0]["balance"]["ar"])
        model.check_year(b, result["years"][0])
        with self.assertRaises(data.Missing):
            model.forecast(dict(b, cash_details={"E00210":20, "E00240":1}))

    def test_business_axis_only(self):
        raw = b"""<xbrl><EntityCentralIndexKey>001</EntityCentralIndexKey><DocumentType>10-Q</DocumentType>
        <DocumentPeriodEndDate>2026-09-30</DocumentPeriodEndDate><unit id="usd"><measure>iso4217:USD</measure></unit>
        <context id="a"><identifier>001</identifier><explicitMember dimension="s:StatementBusinessSegmentsAxis">g:GoogleCloudMember</explicitMember>
        <startDate>2026-07-01</startDate><endDate>2026-09-30</endDate></context>
        <RevenueFromContractWithCustomerExcludingAssessedTax unitRef="usd" contextRef="a">12000000</RevenueFromContractWithCustomerExcludingAssessedTax></xbrl>"""
        def extract(xml):
            return segments.extract(xml, "001", "10-Q", "2026-09-30")
        self.assertEqual(extract(raw)[("2026-07-01","2026-09-30")]["GoogleCloudMember"], 12)
        self.assertEqual(extract(raw.replace(b"<startDate>", b'<explicitMember dimension="p:Products">p:A</explicitMember><startDate>')), {})
        with self.assertRaises(ValueError):
            extract(raw.replace(b"10-Q",b"10-K"))

    def test_q4_and_prior_year(self):
        def split(a,b):
            return dict(SemiconductorSolutionsMember=a, InfrastructureSoftwareMember=b)
        fy = {("2025-11-03","2026-11-01"):split(90,40), ("2024-11-04","2025-11-02"):split(50,35)}
        q3 = {("2025-11-03","2026-08-02"):split(60,30), ("2024-11-04","2025-08-03"):split(30,25)}
        main = dict(latest_end_date="2026-11-01",rev_q_usd_m=40)
        filing = dict(form="10-K",filed="2026-12-15",src="mock")
        rows = segments.rows("AVGO",main,filing,fy,q3)
        self.assertEqual([r["rev_q"] for r in rows], [30,10])
        self.assertEqual(rows[0]["rev_yoy_pct"],50)
        for bad in (None,{}, {("2025-11-02","2026-08-02"):split(60,30)}):
            with self.assertRaises(ValueError):
                segments.rows("AVGO",main,filing,fy,bad)

    def test_reconciling_item_is_not_a_segment(self):
        one = dict(GoogleCloudMember=5, GoogleServicesMember=90, AllOtherSegmentsMember=4)
        periods = {("2026-07-01","2026-09-30"):one, ("2025-07-01","2025-09-30"):one}
        main = dict(latest_end_date="2026-09-30",rev_q_usd_m=100)
        filing = dict(form="10-Q",filed="2026-10-20",src="https://www.sec.gov/Archives/mock")
        with self.assertRaises(ValueError):
            segments.rows("GOOGL",main,filing,periods)
        one[segments.OTHER] = 1
        st = Store(":memory:")
        self.addCleanup(st.db.close)
        st.upsert("us_sec_facts",[dict(ticker="GOOGL",end_date="2026-09-30",rev_q=100)])
        st.upsert("us_sec_segments",segments.rows("GOOGL",main,filing,periods))
        company = sec.compute_us_customer_snapshot(st)["companies"]["GOOGL"]
        self.assertEqual(len(company["comparable_segments"]),3)
        self.assertEqual(company["noncontract_revenue_usd_m"],1)


class SupplementalTests(unittest.TestCase):
    def setUp(self):
        self.row = {"1XXX":100, "2XXX":60, "3XXX":40, "8200":6, "7900":8, "4000":55,
                    "5000":25, "1100":18, "E00210":18, "E00100":10, "E00200":18,
                    "AAAA":11, "BBBB":-2, "CCCC":-1, "EEEE":8, "A20100":2,
                    "1170":10, "2170":5, "1600":7, "C04500":-1}
        self.summary = dict(code="1234",date="2026Q3",sector_type="general",pretax_ytd=8)
        self.here = dict(current=self.row, prior=self.row.copy(), file="test.html", kind="ci", group="cr")
        self.fy = dict(current=dict(self.row,E00100=10,E00200=10,AAAA=3,EEEE=0),kind="ci",group="cr",file="fy.html")
        self.source = dict(url="mock",sha256="mock",fetched_at="test")

    def run_model(self, **params):
        def lookup(period):
            record = self.here if period=="2026Q3" else self.fy
            return dict(companies={"1234":record}, source=self.source)
        with patch.object(tifrs,"index",side_effect=lookup):
            return scenarios.special(self.summary,params)

    def test_current_basis_and_missing_disclosure(self):
        r = self.run_model(growth=10)
        self.assertEqual(r["model"],"current_ci")
        self.assertIsNone(r["base"]["capex"])
        self.assertEqual(r["assumptions"]["investment_policy"],"maintenance")
        first = r["years"][0]
        self.assertAlmostEqual(first["income"]["core"],55*4/3*1.1)
        self.assertAlmostEqual(first["balance"]["core_asset"],11)
        self.assertIn("當期年化",model.render(r))
        first["cash_flow"]["capex"] += 1
        with self.assertRaises(data.Missing):
            scenarios.check_links(r["base"],first)
        for kw in (dict(years=0),dict(tax_pct=101),dict(capex_pct=10),dict(growth=float("nan"))):
            with self.assertRaises(data.Missing):
                self.run_model(**kw)

    def test_bad_totals_never_rerouted(self):
        self.row["E00200"] += 1
        with self.assertRaises(data.Missing):
            self.run_model()
        self.row["E00200"] -= 1
        self.row["E00210"] -= 1
        with self.assertRaises(data.Missing):
            self.run_model()

    def test_scope_change_no_splicing(self):
        self.fy["group"]="ir"
        self.fy["current"]["4000"]=50000
        r=self.run_model()
        self.assertEqual(r["base"]["core"],55)
        self.assertIn("合併範圍",r["notes"][0])

    def test_bank_links(self):
        self.summary["sector_type"]="bank"
        self.here["kind"]="basi"
        self.row.update({"49010":11, "61001":8, "13500":55, "23500":40})
        r = self.run_model(growth=10)
        self.assertEqual(r["model"],"current_basi")
        y = r["years"][0]
        self.assertAlmostEqual(y["balance"]["liabilities"],64)
        self.assertAlmostEqual(y["cash_flow"]["cfo"],y["income"]["net"]+2*4/3-5.5+4)
        self.assertNotIn("gross",y["income"])
        self.row["49010"]=None
        with self.assertRaises(data.Missing):
            self.run_model()

    def test_depreciation_denominator(self):
        b=dict(parse(annual()), ppe=3)
        with self.assertRaises(data.Missing):
            model.forecast(b)
        r=scenarios._broader(b,{"1600":3,"1755":4,"1760":1},{})
        self.assertEqual(r["assumptions"]["depreciation_pct"],50)
        self.assertEqual(r["base"]["asset_components"]["1600"],3)
        self.assertIn("廣義長期資產",model.render(r))
        self.assertIsNone(scenarios._broader(b,{"1600":3},{}))


if __name__ == "__main__":
    unittest.main()
