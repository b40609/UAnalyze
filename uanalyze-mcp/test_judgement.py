"""論點卡的離線回歸，含實際工作檯函式與橋接入口。"""
import datetime as dt
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bridge
from holdings import global_forecast as gf, research_lab as lab, trade_review
from holdings.recheck_trial import trial
from holdings.store import Store


class Judgement(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "cards.json"
        self.db = Store(":memory:")
        self.addCleanup(self.db.db.close)
        self.quarter("2026Q1", 30)
        self.month("2026-03", 10)

    def quarter(self, period, margin, code="9998"):
        self.db.upsert("fin_market", [dict(code=code, date=period, market="sii",
                                           revenue_q=100, gross_q=margin, src="fixture")])

    def month(self, period, growth):
        self.db.upsert("revenue", [dict(code="9998", date=period, revenue=100,
                                        cum_yoy=growth, yoy=growth, src="fixture")])

    def add(self, limit=25, **kwargs):
        return lab.add_thesis_entry(
            self.db, path=self.path, code="9998", thesis="產品組合穩定",
            source_quote="合成季報 2026Q1", horizon_days=30,
            kill_switches=[dict(metric="gm_lt", threshold=limit)], **kwargs)["entry"]

    def audit(self):
        return lab.audit_thesis_ledger(self.db, path=self.path)["entries"]

    def test_bridge_preserves_conditions_and_horizon(self):
        payload = {"tool": "uanalyze_thesis_ledger", "args": {
            "action": "add", "stock_code": "9998", "thesis": "毛利率低於 25% 重查",
            "kill_switches": [{"metric": "gm_lt", "threshold": 25}], "horizon_days": 30}}
        add = lab.add_thesis_entry
        with (patch("sys.stdin", io.StringIO(json.dumps(payload))),
              patch("sys.stdout", new_callable=io.StringIO) as out,
              patch("holdings.store.Store", return_value=self.db),
              patch.object(lab, "add_thesis_entry", lambda *a, **kw: add(*a, path=self.path, **kw))):
            bridge.handle_request()
        entry = json.loads(out.getvalue())["entry"]
        self.assertEqual([k["threshold"] for k in entry["kill_switches"]], [25])
        self.assertEqual(entry["horizon_days"], 30)
        self.assertEqual(lab.load_thesis_ledger(self.path), [entry])

    def test_no_silent_default(self):
        for rules in (None, [], [{"metric": "gm_lt", "threshold": True}],
                      [{"metric": "bad", "threshold": 0}]):
            with self.subTest(rules=rules):
                res = lab.add_thesis_entry(self.db, path=self.path, code="9998",
                                           thesis="毛利率低於 25% 重查", kill_switches=rules)
                self.assertFalse(res["ok"])
        self.assertFalse(self.path.exists())

    def test_missing_never_strengthens(self):
        self.add()
        self.quarter("2026Q2", None)
        self.month("2026-04", 16)
        row = self.audit()[0]
        self.assertEqual(row["verdict"], "證據不足")
        self.assertIn("毛利率", row["reason"])
        self.assertIsNone(row["ks_checks"][0]["current"])

    def test_same_issuer_multiple_cards_and_periods(self):
        a, b = self.add(), self.add(27)
        original = self.path.read_bytes()
        self.quarter("2026Q2", 18, code="9997")
        self.assertFalse(any(e["has_new_evidence"] for e in self.audit()))
        for value, expected in [(26, "仍成立"), (25, "仍成立"), (23, "要重看")]:
            self.quarter("2026Q2", value)
            rows = {e["id"]: e for e in self.audit()}
            self.assertEqual(rows[a["id"]]["verdict"], expected)
            self.assertEqual(rows[b["id"]]["verdict"], "要重看")
            self.assertEqual(rows[a["id"]]["ks_checks"][0]["period"], "2026Q2")
            self.assertEqual(rows[a["id"]]["source_quote"], a["source_quote"])
            self.assertTrue(rows[a["id"]]["has_new_evidence"])
            self.assertEqual(self.audit()[0], rows[b["id"]])
        self.assertEqual(self.path.read_bytes(), original)

    def test_revision_freezes_prior_version(self):
        a = self.add()
        self.quarter("2026Q2", 23)
        args = dict(entry_id=a["id"], expected_version=1, path=self.path,
                    kill_switches=[{"metric": "gm_lt", "threshold": 22}])
        b = lab.revise_thesis_entry(self.db, **args)["entry"]
        self.assertEqual(b["version"], 2)
        self.assertEqual(b["history"][0]["kill_switches"], a["kill_switches"])
        self.assertEqual(b["history"][0]["entry_snapshot"]["gross_margin_q"], 30)
        self.assertFalse(lab.revise_thesis_entry(self.db, **args)["ok"])
        self.assertFalse(self.audit()[0]["has_new_evidence"])
        self.quarter("2026Q3", 24)
        self.assertEqual(self.audit()[0]["verdict"], "仍成立")
        data = json.loads(self.path.read_text(encoding="utf8"))
        data["entries"][0]["kill_switches"][0]["threshold"] = 29
        self.path.write_text(json.dumps(data), encoding="utf8")
        self.assertEqual(self.audit()[0]["verdict"], "證據不足")

    def test_explicit_forecast_dates(self):
        self.month("2026-09", 14)
        for issued, due, count in [("10-15", "10-20", 0), ("10-10", "10-20", 0),
                                   ("08-20", "09-15", 0), ("09-28", "10-20", 1)]:
            for target in ("2026-09", None):
                with self.subTest(issued=issued, target=target):
                    row = dict(id="x", code="9998", metric="rev_yoy", prob_yes=.6, threshold=10,
                               target_period=target, issued_at="2026-"+issued, resolve_by="2026-"+due)
                    self.path.write_text(json.dumps([row]), encoding="utf8")
                    report = gf.auto_resolve_forecast_ledger(self.db, path=self.path, today=dt.date(2026, 11, 1))
                    self.assertEqual(report["newly_resolved_count"], count)

    def test_trade_order_not_guessed(self):
        records = [dict(date="2026-10-"+d, code="9998", side=s, shares=1, price=10, fee=0, tax=0)
                   for d, s in [("12", "BUY"), ("13", "SELL")]]
        for dates, status in [(["2026-10-12"], "unknown"), (["2026-10-11"]*2, "unknown"),
                              (["2026-10-12T23:59:00Z"], "none"), (["2026-10-11"], "matched")]:
            cards = [dict(code="9998", id=str(i), created_at=d) for i, d in enumerate(dates)]
            self.path.write_text(json.dumps(cards), encoding="utf8")
            result = trade_review.analyze_trade_records(records, store=self.db, ledger_path=self.path)
            self.assertEqual(result["closed_lots"][0]["thesis_match"], status)

    def test_mixed_missing_wins_and_replay_gets_same_key(self):
        lab.add_thesis_entry(self.db, path=self.path, code="9998", thesis="新產品放量",
                             kill_switches=[dict(metric="gm_lt", threshold=25),
                                            dict(metric="cum_yoy_lt", threshold=0)])
        self.month("2026-04", -2)
        self.quarter("2026Q2", None)
        r = self.audit()[0]
        self.assertTrue(r["event_id"])
        self.assertEqual(r["verdict"], "證據不足")
        self.assertEqual(r["triggered_count"], 0)
        self.assertEqual(self.audit()[0]["event_id"], r["event_id"])
        self.quarter("2026Q2", 28)
        updated = self.audit()[0]
        self.assertEqual(updated["verdict"], "要重看")
        self.assertNotEqual(updated["event_id"], r["event_id"])

    def test_legacy_roundtrip_and_backup(self):
        old = [dict(id="older", code="9998", thesis="收益改善",
                    kill_switches=[dict(metric="gm_lt", threshold=22)])]
        raw = json.dumps(old).encode()
        self.path.write_bytes(raw)
        audit = lab.audit_thesis_ledger(self.db, path=self.path)
        self.assertIn("收益改善", lab.format_ledger_markdown(audit))
        self.assertEqual(self.path.read_bytes(), raw)
        self.add()
        self.add(20)
        self.assertEqual(self.path.with_name("cards.json.pre-recheck.bak").read_bytes(), raw)
        self.assertEqual(lab.load_thesis_ledger(self.path)[-1], old[0])

    def test_actual_filing_precedes_proxy(self):
        self.db.upsert("fin_market", [dict(code="9998", date=q, market="sii", eps_q=v)
                                      for q, v in [("2025Q3", 1), ("2026Q3", 2)]])
        self.db.upsert("fin_filing_dates", [dict(code="9998", date="2026Q3", filed_date="2026-11-04")])
        row = dict(id="old", code="9998", metric="eps_yoy", target_period="2026Q3",
                   issued_at="2026-11-03T17:00:00Z", resolve_by="2026-12-01", threshold=0)
        self.path.write_text(json.dumps([row]), encoding="utf8")
        report = gf.auto_resolve_forecast_ledger(self.db, path=self.path, today=dt.date(2026, 12, 2))
        self.assertEqual(report["newly_resolved_count"], 0)
        self.assertFalse(gf.resolve_forecast_prediction("old", True, path=self.path)["ok"])
        self.assertEqual(gf.load_forecast_ledger(self.path), [row])

    def test_trial_reopens_and_revises_offline(self):
        for answers in ("1\nA\n產品組合穩定\n25\n\n", "2\nA\n2026Q2\n23\n3\n1\n22\n\n"):
            with patch("sys.stdin", io.StringIO(answers)), patch("sys.stdout", new_callable=io.StringIO) as out:
                trial(self.path.parent)
        self.assertIn("原版 v1｜單季毛利率 < 25.0%｜改版時 要重看", out.getvalue())
        self.assertIn("A v2｜產品組合穩定", out.getvalue())
        self.assertIn("合成季報 2026Q1", out.getvalue())

    def browser(self, expr):
        html = Path(lab.__file__).with_name("research_workbench.html").read_text(encoding="utf8")
        script = html[html.index("function _splitCsvRow"):html.index("async function submitTradeCsvText")]
        script += html[html.index("function saveLocalLedger"):html.index("function delLocalLedger")]
        script += """
const state={localLedger:[]}, D={ledger:{entries:[]}}, localStorage={getItem(){return null},setItem(){}};
const STOCK_MAP=new Map([['9998',{c:'9998',gm:30,cy:10,q:'2026Q1',rm:'2026-03'}]]);
const document={getElementById:id=>({value:({ledCode:'9998',ledThesis:'毛利率低於 25% 重查',ledKsCy:'0'})[id]})};
const render=()=>{}, confirm=()=>true, prompt=()=> '25', alert=console.error;
const Clock=Date;
let now;
global.Date=class extends Clock {constructor(...a){super(...(a.length?a:[now]))}};
for(const time of ['07:59','08:01']){
  now='2026-10-13T'+time+':00+08:00';
  state.localLedger=[];
  addLocalThesis();
  const card=state.localLedger[0];
  const lot=parseTradeCsvOfflineFallback('date,code,side,shares,price\\n2026-10-12,9998,BUY,1,10\\n2026-10-13,9998,SELL,1,10').closed_lots[0];
  console.log(JSON.stringify(""" + expr + """));
}
"""
        return [json.loads(line) for line in subprocess.check_output(
            ["node", "-"], input=script, text=True, encoding="utf8").splitlines()]

    def test_browser_threshold(self):
        self.assertEqual(self.browser("card.ks_gm"), [25, 25])

    def test_browser_missing_and_boundary(self):
        expr = """[null, 23, 25, 26].map(gm => {
          STOCK_MAP.set('9998',{c:'9998',gm,cy:16,q:'2026Q2',rm:'2026-04'});
          return auditLocalThesis(card).verdict;
        })"""
        self.assertEqual(self.browser(expr)[0], ["證據不足", "要重看", "仍成立", "仍成立"])

    def test_browser_taipei_date(self):
        self.assertEqual(self.browser("lot.has_thesis"), [False, False])
        self.assertEqual(self.browser("card.recorded_at"), ["2026-10-13T07:59:00.000+08:00",
                                                           "2026-10-13T08:01:00.000+08:00"])


if __name__ == "__main__":
    unittest.main()
