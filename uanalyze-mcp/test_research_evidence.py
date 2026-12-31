"""申報版本、跨市場事件、財報與滾動研究的離線回歸。"""
import datetime as dt
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import numpy as np

from holdings import filing_events as events, filing_review as review, rolling_lab as lab
from holdings import us_supply_chain as sec
from holdings.source_tier import assert_no_private_leak
from holdings.store import Store


def facts(values):
    return json.dumps({"facts": {"us-gaap": {sec._CAPEX_TAGS[0]: {"units": {"USD": values}}}}}).encode()


def panel(n=500):
    dates = [(dt.date(2015, 1, 1)+dt.timedelta(days=i)).isoformat() for i in range(n)]
    rng = np.random.default_rng(1)
    x = rng.normal(size=(n, 8))
    tri = np.cumprod(1 + x / 100, axis=0)
    codes = [str(1000 + j) for j in range(8)]
    return SimpleNamespace(dates=dates, tri=tri, close=tri*10, daily_ret=x/100,
                           rev_yoy=x*10, rev_mom=x*2, avg_turnover_20d_m=np.full_like(x, 100),
                           codes=codes, code_to_idx={c:i for i,c in enumerate(codes)},
                           bm_0050_tri=np.ones(n), bm_name="含息 0050")


class FilingTests(unittest.TestCase):
    def test_version_before_subtraction(self):
        a = dict(start="2025-01-01", end="2025-03-31", val=100e6, filed="2025-05-05", form="10-Q", accn="a")
        b = dict(a, end="2025-06-30", val=250e6, filed="2025-08-05", accn="b")
        c = dict(a, val=80e6, filed="2025-09-05", form="10-Q/A", accn="c")
        for seq in ([a,b,c], [c,b,a]):
            raw = facts(seq)
            first = sec.parse_sec_companyfacts(raw, "MOCK", "local", as_of="2025-08-31")
            self.assertEqual(first[-1]["capex_q"], 150)
            self.assertEqual(first[-1]["filed"], "2025-08-05")
            latest = sec.parse_sec_companyfacts(raw, "MOCK", "local")
            self.assertEqual(latest[-1]["filed"], "2025-09-05")
            self.assertIsNone(latest[-1]["capex_q"])
            self.assertEqual(latest[-1]["conflicts"], ["capex"])
            self.assertEqual(len(latest[-1]["provenance"]["capex"]["base_versions"]), 2)
            self.assertEqual(len(events.first_filings(raw, "MOCK")), 2)
        # 未改值的重列不得延後原公告
        same = sec.parse_sec_companyfacts(facts([a,b,dict(c,val=100e6)]), "MOCK", "local")
        self.assertEqual(same[-1]["capex_q"], 150)
        self.assertEqual(same[-1]["filed"], "2025-08-05")

    def test_annual_segment_is_not_q4(self):
        col = "2025-12-31 (FY)"
        records = [{"concept": "us-gaap:Revenues", "label": "Revenue", col: 100e6},
                   {"dimension": True, "dimension_axis": "ProductOrServiceAxis",
                    "label": "Cloud", col: 75e6}]
        self.assertEqual(sec.parse_edgartools_income_segments(records, [col], "MSFT", form="10-K"), [])

    def test_segment_states(self):
        st = Store(":memory:")
        self.addCleanup(st.db.close)
        st.upsert("us_sec_facts", [dict(ticker="MSFT", end_date="2025-06-30", rev_q=40)])
        def row():
            return sec.compute_us_customer_snapshot(st)["companies"]["MSFT"]
        self.assertEqual(row()["segment_state"], "missing")
        st.upsert("us_sec_segments", [dict(ticker="MSFT", end_date="2025-03-31", segment="A", rev_q=3)])
        self.assertEqual(row()["segment_state"], "prior")
        self.assertEqual(row()["comparable_segments"], [])
        st.upsert("us_sec_segments", [dict(ticker="MSFT", end_date="2025-06-30", segment="A", rev_q=3)])
        self.assertEqual(row()["segment_state"], "aligned")
        self.assertEqual(len(row()["comparable_segments"]), 1)

    def test_reconcile(self):
        bs = dict(date="2026Q3", code="1000", total_assets=100, total_liab=60, equity_total=40)
        cf = dict(date="2026Q3", code="1000", ocf_ttm=20, capex_ttm=-5, fcf_ttm=15,
                  fcf_period="2025Q4～2026Q3")
        self.assertEqual(review.reconcile(bs, cf, {})["cash_flow"]["state"], "相符")
        self.assertEqual(review.reconcile(dict(bs, equity_total=39), cf, {})["balance"]["gap"], 1)
        for bad in (dict(currency="USD"), dict(unit="million"), dict(date="2026Q2"),
                    dict(ocf_ttm=None), dict(fcf_ttm=12), dict(fcf_period="2026Q3"),
                    dict(fcf_period="2025Q4～2026Q3｜資本支出含推定零")):
            self.assertNotEqual(review.reconcile(bs, cf | bad, {})["cash_flow"]["state"], "相符")
        with self.assertRaises(ValueError):
            review.reconcile(dict(bs, source_tier="ua_private_data"), cf, {})

    def test_prediction_cutoff_and_privacy(self):
        months = [dict(date=f"{2023+i//12}-{i%12+1:02d}", revenue=100+i) for i in range(30)]
        before = review.revenue_delta(months)
        months[-1]["revenue"] = 900
        after = review.revenue_delta(months)
        self.assertEqual(before["baseline"], after["baseline"])
        self.assertNotEqual(before["delta_pct"], after["delta_pct"])
        self.assertIsNone(review.revenue_delta(months[:-2]+months[-1:]))
        st = Store(":memory:")
        self.addCleanup(st.db.close)
        st.upsert("ua_consensus_history", [
            dict(code="1000", asof="2025-12-01", source_kind="single_consensus", next_year="2026", eps_next_y=10),
            dict(code="1000", asof="2026-01-02", source_kind="single_consensus", curr_year="2026", eps_curr_y=11)])
        queries = []
        st.db.set_trace_callback(queries.append)
        public = review.review(st, "1000")
        assert_no_private_leak(public)
        self.assertFalse(any("ua_consensus" in q for q in queries))
        personal = review.review(st, "1000", include_ua=True)
        self.assertEqual(personal["revision"]["delta"], 1)
        self.assertNotIn("本機共識", review.render(public, brief=False))
        self.assertIn("本機共識", review.render(personal, brief=False))
        with self.assertRaises(ValueError):
            assert_no_private_leak(personal)


class ResearchTests(unittest.TestCase):
    def test_holiday_and_cluster(self):
        self.assertEqual(events.reaction_day(["2026-01-02", "2026-01-05"], {"filed":"2026-01-02"}), 1)
        self.assertEqual(events.reaction_day(["2026-01-02", "2026-01-05"], {
            "filed":"2026-01-01", "accepted_at":"2026-01-01T21:00:00-05:00"}), 1)
        p = panel()
        filings = [dict(ticker="X", filed=p.dates[i]) for i in (10,10,12,50,90,130,170)]
        m = dict(ticker="X", members=["1000"], peers=["1001"], source="fixture", known_on="2014-12-01")
        out = events.study(p, filings, [m])
        self.assertEqual(out["independent_windows"], 5)
        self.assertEqual(out["excluded"]["overlap"], 1)
        self.assertIn("post20", out["means"])
        self.assertNotIn("means", events.study(p, filings, [dict(m, known_on="2016-01-01")]))
        self.assertNotIn("means", events.study(p, filings, [dict(m, peers=["1000"])]))

    def test_purge_and_future_changes(self):
        p = panel()
        scores, records = lab.walk(p, 3)
        self.assertGreater(len(records), 5)
        self.assertTrue(all(r["last_label"] < r["signal"] for r in records))
        p.tri[300:] *= 20
        p.rev_yoy[300:] += 100
        altered, _ = lab.walk(p, 3)
        for t, values in scores["ridge"].items():
            if t < 300:
                np.testing.assert_array_equal(values, altered["ridge"][t])

    def test_registration(self):
        p = panel()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                lab.execute(p, False, root)
            self.assertEqual(lab.execute(p, True, root)["added"], 2)
            self.assertEqual(lab.execute(p, True, root)["added"], 0)
            self.assertEqual(lab.execute(p, False, root)["status"], "insufficient")
            p.close[10, 1] *= 2
            with self.assertRaises(ValueError):
                lab.execute(p, False, root)


if __name__ == "__main__":
    unittest.main()
