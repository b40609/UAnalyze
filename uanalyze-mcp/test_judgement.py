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
from holdings import global_forecast as gf, judgement, notify, research_lab as lab, trade_review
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

    def test_same_conditions_cannot_reset_baseline(self):
        rules = [dict(metric="gm_lt", threshold=25), dict(metric="yoy_lt", threshold=10)]
        card = lab.add_thesis_entry(self.db, path=self.path, code="9998", thesis="產品組合穩定",
                                    source_quote="合成季報", kill_switches=rules)["entry"]
        self.quarter("2026Q2", 23)
        original = self.path.read_bytes()
        for proposed in (rules, [rules[1], dict(metric="gm_lt", threshold=25.0)]):
            with self.subTest(proposed=proposed):
                result = lab.revise_thesis_entry(self.db, path=self.path, entry_id=card["id"],
                                                  expected_version=1, kill_switches=proposed)
                self.assertFalse(result["ok"])
                self.assertIn("條件與現有版本相同", result["error"])
                self.assertEqual(self.path.read_bytes(), original)

    def test_revise_duplicate_template(self):
        self.quarter("2026Q2", None)
        card = lab.add_thesis_entry(self.db, path=self.path, code="9998",
                                    thesis="沒有數字的假設", kill_switches=None)["entry"]
        rules = card["kill_switches"]
        self.assertEqual([r["metric"] for r in rules].count("core_purity_lt"), 2)
        args = dict(path=self.path, entry_id=card["id"], expected_version=1)
        same = lab.revise_thesis_entry(self.db, **args, kill_switches=rules[:2])
        with self.subTest("移除重複列仍是同條件"):
            self.assertIn("條件與現有版本相同", same["error"])
        result = lab.revise_thesis_entry(self.db, **args, kill_switches=[dict(metric="yoy_lt", threshold=5)])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["entry"]["version"], 2)
        self.assertEqual(result["entry"]["history"][0]["kill_switches"], rules)

    def test_revise_label_only_legacy_card(self):
        old = dict(id="older", code="9998", thesis="收益改善",
                   kill_switches=[{"label": "毛利率低於 22%"}])
        self.path.write_text(json.dumps([old]), encoding="utf8")
        args = dict(path=self.path, entry_id=old["id"], expected_version=1)
        rule = dict(metric="gm_lt", threshold=22)
        self.assertFalse(lab.revise_thesis_entry(self.db, **args, kill_switches=[rule, rule])["ok"])
        result = lab.revise_thesis_entry(self.db, **args, kill_switches=[rule])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["entry"]["version"], 2)
        self.assertEqual(result["entry"]["history"][0]["kill_switches"], old["kill_switches"])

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

    def test_blank_filing_uses_proxy_without_scoring_late_predictions(self):
        self.db.upsert("fin_market", [dict(code="9998", date=q, market="sii", eps_q=v)
                                      for q, v in [("2025Q3", 1), ("2026Q3", 2)]])
        for filed in (None, "", "  "):
            with self.subTest(filed=filed):
                self.db.upsert("fin_filing_dates", [dict(code="9998", date="2026Q3", filed_date=filed)])
                rows = [dict(id=d, code="9998", metric="eps_yoy", target_period="2026Q3",
                             issued_at=d, resolve_by="2026-12-01", threshold=0, prob_yes=0.6)
                        for d in ("2026-11-13", "2026-11-14")]
                self.path.write_text(json.dumps(rows), encoding="utf8")
                report = gf.auto_resolve_forecast_ledger(self.db, path=self.path, today=dt.date(2026, 12, 2))
                self.assertEqual([r["id"] for r in report["newly_resolved"]], ["2026-11-13"])
                self.assertIn("推定可得日 2026-11-14", report["newly_resolved"][0]["resolution_note"])

    def test_trial_reopens_and_revises_offline(self):
        for answers in ("1\nA\n產品組合穩定\n25\n\n", "2\nA\n2026Q2\n23\n3\n1\n22\n\n"):
            with patch("sys.stdin", io.StringIO(answers)), patch("sys.stdout", new_callable=io.StringIO) as out:
                trial(self.path.parent)
        self.assertIn("原版 v1｜單季毛利率 < 25.0%｜改版時 要重看", out.getvalue())
        self.assertIn("A v2｜產品組合穩定", out.getvalue())
        self.assertIn("合成季報 2026Q1", out.getvalue())

    def public(self, payload=None, today="2026-05-18"):
        from holdings.public_recheck import recheck
        return recheck(self.db, self.path, payload, today=dt.date.fromisoformat(today))

    def public_card(self):
        return dict(action="add", code="9998", thesis="產品組合穩定", source_quote="測試季報",
                    kill_switches=[dict(metric="gm_lt", threshold=25), dict(metric="yoy_lt", threshold=5)])

    def test_public_card_and_evidence(self):
        self.month("2026-04", 10)
        card = self.public(self.public_card())["entries"][0]
        self.assertFalse(card["has_new_evidence"])
        self.quarter("2026Q2", 22)
        self.db.upsert("fin_filing_dates", [dict(code="9998", date="2026Q2", filed_date="2026-08-07")])
        self.month("2026-07", 9)
        row = self.public(today="2026-08-16")["entries"][0]
        self.assertEqual((row["verdict"], row["id"]), ("要重看", card["id"]))
        self.assertEqual(row["ks_checks"][0]["filed_date"], "2026-08-07")
        self.assertEqual(row["entry_snapshot"]["gross_margin_q"], 30)
        self.assertEqual(row["ks_checks"][1]["current"], 9)
        self.assertEqual(row["ks_checks"][0]["source_detail"], "fixture")
        self.assertEqual(row["thesis"], "產品組合穩定")
        self.assertEqual(self.public(today="2026-09-15")["entries"][0]["verdict"], "證據不足")

    def test_unavailable_quarter_becomes_new_on_release_or_completion(self):
        for margin, filed in [(20, "2026-11-15"), (None, "2026-11-13")]:
            with self.subTest(margin=margin):
                self.quarter("2026Q3", margin)
                self.db.upsert("fin_filing_dates", [dict(code="9998", date="2026Q3", filed_date=filed)])
                req = self.public_card()
                req["kill_switches"] = [dict(metric="gm_lt", threshold=25)]
                card = self.public(req, "2026-11-14")["entries"][0]
                self.quarter("2026Q3", 20)
                row = self.public(today="2026-11-16")["entries"][0]
                self.assertEqual(row["verdict"], "要重看", row["reason"])
                self.assertTrue(row["ks_checks"][0]["new"])
                self.assertIsNone(card["entry_snapshot"]["fin_quarter"])
                self.assertFalse(card["has_new_evidence"])
                self.assertEqual(card["verdict"], "證據不足")

    def test_old_card_with_unavailable_baseline_recovers_without_rewrite(self):
        req = self.public_card()
        req["kill_switches"] = [dict(metric="gm_lt", threshold=25)]
        self.quarter("2026Q3", None)
        self.public(req, "2026-11-14")
        card, = lab.load_thesis_ledger(self.path)
        card["entry_snapshot"]["fin_quarter"] = "2026Q3"  # 舊版會記下缺值的期別
        card["fingerprint"] = judgement.fingerprint(card)
        lab.save_thesis_ledger([card], self.path)
        original = self.path.read_bytes()
        self.quarter("2026Q3", 20)
        row = self.public(today="2026-11-16")["entries"][0]
        self.assertEqual(row["verdict"], "要重看")
        self.assertIsNone(row["ks_checks"][0]["previous_period"])
        self.assertEqual(self.path.read_bytes(), original)

    def test_future_quarter_is_not_an_event_or_revision_baseline(self):
        req = self.public_card()
        req["kill_switches"] = [dict(metric="gm_lt", threshold=25)]
        card = self.public(req)["entries"][0]
        self.quarter("2026Q4", 20)
        early = self.public(today="2026-08-16")["entries"][0]
        self.assertFalse(early["has_new_evidence"])
        self.assertFalse(early["ks_checks"][0]["new"])
        self.assertIsNone(early["event_id"])
        revised = self.public(dict(action="revise", expected_version=1, entry_id=card["id"],
                                   kill_switches=[dict(metric="gm_lt", threshold=23)]), "2026-08-16")
        self.assertIsNone(revised["entries"][0]["entry_snapshot"]["fin_quarter"])
        self.assertEqual(self.public(today="2027-04-02")["entries"][0]["verdict"], "要重看")

    def test_monthly_baselines_are_per_metric(self):
        self.db.upsert("revenue", [dict(code="9998", date="2026-04", yoy=None, cum_yoy=2, src="fixture")])
        req = self.public_card()
        req["kill_switches"] = [dict(metric=m, threshold=5) for m in ("yoy_lt", "cum_yoy_lt")]
        self.public(req)
        self.month("2026-04", 2)
        row = self.public()["entries"][0]
        self.assertEqual([c["new"] for c in row["ks_checks"]], [True, False])
        self.assertEqual(row["triggered_count"], 1)

    def test_new_month_does_not_retrigger_baseline_quarter(self):
        self.quarter("2026Q1", 24)
        self.month("2026-04", 10)
        self.public(self.public_card())
        for growth, expected, count in [(30, "仍成立", 0), (2, "要重看", 1)]:
            with self.subTest(growth=growth):
                self.month("2026-05", growth)
                report = self.public(today="2026-06-12")
                row = report["entries"][0]
                self.assertEqual(row["verdict"], expected, row["reason"])
                self.assertEqual(row["triggered_count"], count)
                self.assertNotIn("2026Q1", row["reason"])
                self.assertNotIn("gm_lt", notify._falsified_key(row))
                self.assertEqual(lab.format_ledger_markdown(report).count("【已觸發】"), count)

    def test_unchanged_revision_cannot_reset_baseline(self):
        self.month("2026-04", 10)
        card = self.public(self.public_card())["entries"][0]
        self.month("2026-05", 2)
        original = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "相同"):
            self.public(dict(action="revise", expected_version=1, entry_id=card["id"],
                             kill_switches=[dict(metric="yoy_lt", threshold=5.0),
                                            dict(metric="gm_lt", threshold=25)]), "2026-06-12")
        self.assertEqual(self.path.read_bytes(), original)

    def test_public_review_and_revision(self):
        self.month("2026-04", 10)
        c = self.public(self.public_card())["entries"][0]
        self.month("2026-05", 4)
        row = self.public(today="2026-06-12")["entries"][0]
        action = dict(action="review", entry_id=c["id"], expected_version=1, event_id=row["event_id"],
                      decision="supplement", note="等新季報")
        self.public(action, today="2026-06-12")
        self.assertEqual(self.public(today="2026-06-12")["entries"][0]["reviews"][0]["note"], "等新季報")
        self.month("2026-06", 7)
        with self.assertRaises(ValueError):
            self.public(action, today="2026-07-12")
        change = dict(action="revise", entry_id=c["id"], expected_version=1,
                      kill_switches=[dict(metric="yoy_lt", threshold=2)])
        v2 = self.public(change, today="2026-07-12")["entries"][0]
        self.assertEqual(v2["version"], 2)
        self.assertFalse(v2["has_new_evidence"])
        self.assertEqual(v2["history"][0]["kill_switches"][1]["threshold"], 5)
        with self.assertRaises(ValueError):
            self.public(change, today="2026-07-12")

    def test_public_taipei_trade_order(self):
        from holdings import public_recheck
        for hour, minute in ((7, 59), (8, 1)):
            timestamp = dt.datetime(2026, 10, 13, hour, minute, tzinfo=dt.timezone(dt.timedelta(hours=8)))
            with patch.object(public_recheck.dt, "datetime", wraps=dt.datetime) as clock:
                clock.now.return_value = timestamp
                row = self.public(self.public_card())["entries"][0]
            self.assertEqual(row["recorded_at"], timestamp.isoformat())
            self.assertEqual(trade_review._match_thesis([row], "2026-10-12")[1], "none")
            self.assertEqual(trade_review._match_thesis([row], "2026-10-13")[1], "unknown")

    def test_public_future_and_missing_source(self):
        self.public(self.public_card())
        self.quarter("2026Q4", 35)
        self.month("2026-07", 20)
        row = self.public(today="2026-08-16")["entries"][0]
        self.assertEqual(row["verdict"], "證據不足")
        self.assertIn("尚未結束", row["reason"])
        self.db.upsert("revenue", [dict(code="9998", date="2026-11", yoy=20)])
        row = self.public(today="2027-01-01")["entries"][0]
        self.assertIn("缺少來源", row["reason"])

    def test_public_missing_is_not_support(self):
        self.public(self.public_card())
        self.month("2026-04", 20)
        self.quarter("2026Q2", None)
        row = self.public(today="2026-07-15")["entries"][0]
        self.assertEqual(row["verdict"], "證據不足")
        self.assertIn("毛利率", row["reason"])
        self.assertTrue(row["ks_checks"][0]["issue"])

    def test_isolated_web_ledger(self):
        from holdings.local_server import dispatch_api_request
        legacy = self.path.with_name("legacy.json")
        legacy.write_bytes(b"[]")
        db = self.path.with_name("public.db")
        other = Store(db)
        self.db.db.backup(other.db)
        other.db.close()
        def call(method, data=None):
            return dispatch_api_request(method, "/api/recheck", json.dumps(data).encode(),
                                        db_path=db, ledger_path=legacy, recheck_path=self.path)
        self.assertEqual(call("GET")[1]["entries"], [])
        self.assertEqual(call("POST", self.public_card())[0], 200)
        self.assertEqual(len(call("GET")[1]["entries"]), 1)
        self.assertEqual(legacy.read_bytes(), b"[]")
        before = self.path.read_bytes()
        status, payload = dispatch_api_request("GET", "/api/recheck", db_path=db.with_name("missing.db"),
                                               recheck_path=self.path)
        self.assertEqual(status, 200)
        self.assertTrue(payload["data_warning"])
        self.assertEqual(payload["entries"][0]["verdict"], "證據不足")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(db.with_name("missing.db").exists())

    def browser(self, expr):
        html = Path(lab.__file__).with_name("research_workbench.html").read_text(encoding="utf8")
        script = html[html.index("function _splitCsvRow"):html.index("async function submitTradeCsvText")]
        script += html[html.index("async function loadWebLedger"):html.index("function copyLedgerMarkdown")]
        script += """
const state={localLive:true,localLedger:[]}, D={ledger:{entries:[]}};
let now;
const fetch=async (url,opt)=>{
  if(url!=='/api/recheck'||opt.method!=='POST') throw Error('unexpected endpoint');
  const payload=JSON.parse(opt.body);
  return {ok:true,json:async()=>({ok:true,entries:[{...payload,recorded_at:now,created_at:now.slice(0,10)}]})};
};
const STOCK_MAP=new Map([['9998',{c:'9998',gm:30,cy:10,q:'2026Q1',rm:'2026-03'}]]);
const document={getElementById:id=>({value:({ledCode:'9998',ledThesis:'毛利率低於 25% 重查',ledKsCy:'0'})[id]})};
const render=()=>{}, confirm=()=>true, prompt=()=> '25', alert=console.error;
(async()=>{
for(const time of ['07:59','08:01']){
  now='2026-10-13T'+time+':00.000+08:00';
  await addLocalThesis();
  const card=D.ledger.entries[0];
  const lot=parseTradeCsvOfflineFallback('date,code,side,shares,price\\n2026-10-12,9998,BUY,1,10\\n2026-10-13,9998,SELL,1,10').closed_lots[0];
  console.log(JSON.stringify(""" + expr + """));
}
})();
"""
        return [json.loads(line) for line in subprocess.check_output(
            ["node", "-"], input=script, text=True, encoding="utf8").splitlines()]

    def test_browser_threshold(self):
        self.assertEqual(self.browser("card.kill_switches.find(r=>r.metric==='gm_lt').threshold"), [25, 25])

    def test_browser_missing_and_boundary(self):
        expr = """[null, 23, 25, 26].map(gm => {
          STOCK_MAP.set('9998',{c:'9998',gm,cy:16,q:'2026Q2',rm:'2026-04'});
          return auditLocalThesis({code:card.code,ks_gm:25,ks_cy:0,entry_q:"2026Q1",entry_rm:"2026-03"}).verdict;
        })"""
        self.assertEqual(self.browser(expr)[0], ["證據不足", "要重看", "仍成立", "仍成立"])

    def test_browser_taipei_date(self):
        self.assertEqual(self.browser("lot.has_thesis"), [False, False])
        self.assertEqual(self.browser("card.recorded_at"), ["2026-10-13T07:59:00.000+08:00",
                                                           "2026-10-13T08:01:00.000+08:00"])

    def test_browser_mixed_offsets_match_python(self):
        cases = [
            ["2026-10-11T23:59:00Z"],
            ["2026-10-11T11:00:00Z", "2026-10-11T18:00:00+08:00"],
            ["2026-10-11T19:00:00+08:00", "2026-10-11T11:00:00Z"],
            ["2026-10-11", "2026-10-11T11:00:00Z", "2026-10-11T18:00:00+08:00"],
            ["2026-10-11T23:59:00", "2026-10-11T15:30:00Z"],
            ["invalid"],
        ]
        groups = [[dict(id=str(i), code="9998", recorded_at=t) for i, t in enumerate(times)] for times in cases]
        expr = json.dumps(groups) + """.map(entries => {
            D.ledger.entries = entries;
            const result = priorThesis('9998', '2026-10-12');
            return [result.thesis_match, result.thesis_id ?? null];
        })"""
        actual = self.browser(expr)[0]
        for entries, result in zip(groups, actual, strict=True):
            with self.subTest(entries=entries):
                card, status = trade_review._match_thesis(entries, "2026-10-12")
                self.assertEqual(result, [status, card and card["id"]])

    def test_browser_only_new_checks_can_trigger(self):
        expr = """(() => {
          STOCK_MAP.set('9998',{gm:24,cy:30,q:'2026Q1',rm:'2026-05'});
          return auditLocalThesis({code:'9998',ks_gm:25,ks_cy:5,entry_q:'2026Q1',entry_rm:'2026-04'}).verdict;
        })()"""
        self.assertEqual(self.browser(expr)[0], "仍成立")


if __name__ == "__main__":
    unittest.main()
