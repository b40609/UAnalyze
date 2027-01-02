"""Offline checks for the actual inline scripts. No network or personal ledger."""
import json
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path


ROOT = Path(__file__).parent / "holdings"


def run_js(script):
    subprocess.run(["node", "-"], input="const assert = require('node:assert/strict');\n" + script,
                   encoding="utf-8", check=True)


class TestWorkbenchStartup(unittest.TestCase):
    def test_legacy_title_keeps_existing_workbench(self):
        from holdings import local_server

        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "research.html"
            original = b'<title>UAnalyze 5.0</title><script>const meta = {"version":"6.0.0"}</script>'
            page.write_bytes(original)
            with (
                mock.patch.object(local_server, "OUT_DIR", Path(tmp)),
                mock.patch.object(local_server, "_find_free_port", return_value=8765),
                mock.patch.object(local_server.http.server, "ThreadingHTTPServer") as server,
                mock.patch.object(local_server, "Store") as store,
                mock.patch.object(local_server, "build_research_workbench") as rebuild,
            ):
                self.assertEqual(local_server.main(["--no-browser"]), 0)
                server.return_value.serve_forever.assert_called_once()
                store.assert_not_called()
                rebuild.assert_not_called()
            self.assertEqual(page.read_bytes(), original)


class TestSimulationSelection(unittest.TestCase):
    def test_no_substitution_or_late_result(self):
        html = (ROOT / "research_workbench.html").read_text(encoding="utf-8")

        def function(name):
            start = html.index("function " + name + "(")
            return html[start:html.index("\n}", start) + 2] + "\n"

        run_js(function("renderSimLabPanel") + function("selectSimPreset")
               + function("jumpSimFromScreen") + "async " + function("runLiveSim") + """
const state = {simRequest: 0, localLive: true};
const D = {sim_lab: {presets: {monthly_rev_quality: {spec: {preset:'monthly_rev_quality'}, metrics:{sharpe:1}}}}};
const STRATEGY_PRESETS = {opex_flywheel:{label:'費用飛輪'},all_market:{label:'全市場'}};
const render=()=>{}, window={scrollTo(){}}, esc=String, buildLiveSimPayload=()=>({});
for (const key of ['opex_flywheel','all_market']) {
    jumpSimFromScreen(key);
    assert.match(renderSimLabPanel(), /沒有對應的回測範本/);
    assert.doesNotMatch(renderSimLabPanel(), /runLiveSim/);
}
for (const key of ['revenue_breakout','forensic_turnaround','three_margins_up','roic_moat']) {
    jumpSimFromScreen(key);
    assert.equal(state.simPreset,key);
    assert.match(renderSimLabPanel(), /沒有可顯示的回測資料/);
    assert.match(renderSimLabPanel(), /selectSimPreset/);
}
D.sim_lab.presets.roic_moat = D.sim_lab.presets.monthly_rev_quality;
assert.match(renderSimLabPanel(), /沒有可顯示/);
let finish;
const fetch = () => new Promise(resolve => { finish = resolve; });
const running = runLiveSim(false);
jumpSimFromScreen('opex_flywheel');
finish({json: async()=>({ok:true,result:{spec:{preset:'roic_moat'}}})});
running.then(()=>{
    assert.equal(state.simCustomResult,null);
    assert.equal(state.simRunning,false);
    assert.equal(state.simPreset,'');
});
""")


class TestComparison(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = (ROOT / "recheck.html").read_text(encoding="utf-8")
        script = html.split("<script>")[1].split("</script>")[0]
        cls.script = script[:script.rindex("sync();")]

    def check(self, test):
        run_js("""
const matchMedia = () => ({matches:true,addEventListener(){}});
const document = {getElementById:()=>({addEventListener(){}}),addEventListener(){}};
const localStorage = {getItem(){throw Error('storage disabled')}};
""" + self.script + "\n" + test)

    def test_event_version_and_missing(self):
        self.check("""
const card = {id:'c', version:2, event_id:'e', has_new_evidence:true, verdict_code:'falsified',
              reviews:[{version:1,event_id:'e',decision:'keep'}]};
assert.ok(pending(card));
card.reviews.push({version:2,event_id:'e',decision:'supplement'});
assert.ok(!pending(card));
assert.ok(pending({...card,event_id:'changed'}));
assert.ok(!pending({...card,event_id:null,has_new_evidence:false}));
const check = {metric:'gm_lt',missing:true,current:23,threshold:25,new:true,issue:'<b>missing</b>'};
const incomplete = {...card,verdict_code:'insufficient',ks_checks:[check]};
assert.equal(statusOf(incomplete),'insufficient');
assert.match(badge(incomplete),/證據不足/);
assert.doesNotMatch(evidence(incomplete),/23%|<b>missing/);
assert.doesNotMatch(original({thesis:'<img onerror=1>',source_quote:'<script>'}),/<img|<script>/);
assert.equal(statusOf({...incomplete,has_new_evidence:false,ks_checks:[{missing:false}]}),'wait');
assert.equal(percent(0),'0%');
assert.equal(percent(28.000000000000004),'28%');
assert.equal(percent(null),'待補');
""")

    def test_percent_rounds_only_for_display(self):
        self.check("""
assert.equal(percent(30.99991234),'約 31.0%');
assert.equal(percent(-2.3456),'約 -2.3%');
assert.equal(percent(-0.001),'約 0.0%');
assert.equal(percent(30.5),'30.5%');
""")

    def test_saved_check_uses_its_original_version(self):
        self.check("""
const first = {version:1,entry_snapshot:{gross_margin_q:28},
  entry_sources:{gm_lt:{source_detail:'<svg onload=1>'}},
  kill_switches:[{metric:'gm_lt',threshold:25}]};
const check = {verdict_code:'falsified',verdict:'要重看',has_new_evidence:true,
  ks_checks:[{metric:'gm_lt',threshold:25,triggered:true,period:'2026Q3',
    previous_period:'2026Q2',new:true,current:23,source_detail:'<b>source</b>'}]};
const html = recordList({version:2,entry_snapshot:{gross_margin_q:23},history:[first],
    reviews:[{version:1,check,note:'<i>note</i>',decision:'keep'}]});
assert.match(html,/28%/);
assert.match(html,/低於門檻 2 個百分點/);
assert.match(html,/當時的核對結果 · 要重看/);
assert.doesNotMatch(html,/<svg onload|<b>source|<i>note/);
""")

    def test_old_margin_breach_with_new_revenue(self):
        from holdings import judgement

        entry = {"entry_snapshot": {"fin_quarter": "2026Q3", "gross_margin_q": 23, "rev_month": "202610"},
                 "kill_switches": [{"metric": "gm_lt", "threshold": 25}, {"metric": "yoy_lt", "threshold": 10}]}
        result = judgement.recheck(entry, {"fm": {"fin_quarter": "2026Q3", "gross_margin_q": 23},
                                            "rv": {"rev_month": "202611", "yoy": 15}})
        self.assertEqual(result["verdict_code"], "intact")
        self.check("const card = " + json.dumps({**entry, **result}) + ";\n" + """
assert.match(badge(card),/仍成立/);
assert.match(evidence(card),/尚無新期別/);
assert.doesNotMatch(evidence(card),/要重看|實際 23%/);
""")

    def test_only_new_hits_and_formatted_history(self):
        self.check("""
const old = {metric:'gm_lt',threshold:60,triggered:true,new:false,current:57.99999999999999,period:'OLD'};
const fresh = {...old,metric:'yoy_lt',new:true,period:'NEW'};
const card = {version:1,verdict_code:'falsified',has_new_evidence:true,
              reason:'實際 57.99999999999999%',ks_checks:[old,fresh]};
assert.doesNotMatch(evidence(card),/OLD 單季/);
assert.match(evidence(card),/NEW 單月.*實際 58%/);
""")

    def test_history_precision(self):
        self.check("""
const last_check = {verdict_code:'falsified',has_new_evidence:true,reason:'實際 57.99999999999999%',
  ks_checks:[{metric:'gm_lt',threshold:60,triggered:true,new:true,current:57.99999999999999,period:'Q3'}]};
const html = recordList({version:2,history:[{version:1,last_check}]});
assert.doesNotMatch(html,/57[.]999/);
assert.match(html,/實際 58%/);
""")

    def test_refresh_keeps_selection(self):
        self.check("""
selected = {id:'second'};
let target;
render = (_,id) => {target = id};
const fetch = async()=>({ok:true,json:async()=>({schema_version:'judgement.v1',entries:[],entry_id:null})});
sync().then(()=>assert.equal(target,'second'));
""")

    def test_actions(self):
        self.check("""
const card = {id:'a', version:2, event_id:'ev', kill_switches:[{metric:'gm_lt',threshold:25}]};
const form = new Map(Object.entries({code:'9998',thesis:'原判',source_quote:'合成',
    'use-gm_lt':'on',gm_lt:'25',note:' 補資料 '}));
assert.deepEqual(payload(form,'add').kill_switches,card.kill_switches);
assert.throws(()=>payload(form,'revise',card),/未變更/);
form.set('gm_lt','0');
assert.equal(payload(form,'revise',card).kill_switches[0].threshold,0);
for (const decision of ['keep','supplement']) {
    assert.deepEqual(payload(form,decision,card),{action:'review',decision,entry_id:'a',
        expected_version:2,event_id:'ev',note:'補資料'});
}
form.delete('use-gm_lt');
assert.throws(()=>payload(form,'add'),/勾選/);
form.set('note','   ');
assert.throws(()=>payload(form,'keep',card),/必填/);
""")

    def test_layout(self):
        self.check("""
assert.equal(layout,null);
assert.ok(validLayout(defaults));
assert.ok(!validLayout([[0,0,6,7],[0,0,6,7],[0,7,6,5],[6,7,6,5]]));
assert.ok(!validLayout([...defaults.slice(1),[0,0,200,7]]));
const moved=adjust(defaults,0,false,6,0);
assert.deepEqual(moved[0],[6,0,6,8]);
assert.deepEqual(moved[1],[0,0,6,8]);
const resized=adjust(moved,1,true,3,1);
assert.deepEqual(resized[1],[0,0,9,9]);
assert.ok(validLayout(resized));
assert.deepEqual(defaults[0],[0,0,6,8]);
""")


if __name__ == "__main__":
    unittest.main()
