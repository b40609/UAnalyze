"""Offline checks for the actual inline scripts. No network or personal ledger."""
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).parent / "holdings"


def run_js(script):
    subprocess.run(["node", "-"], input="const assert = require('node:assert/strict');\n" + script,
                   encoding="utf-8", check=True)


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
