"""Phase 2 離線測試：試驗帳本、成交延遲掃描、滾動重選參數驗證、報告卡三燈與 factor_lab 1Q 滾動驗證。

完全離線（:memory: SQLite 與暫存目錄），絕不連外、絕不寫入 private/。
執行：python -X utf8 test_phase2_wfe_report_card.py
"""
from __future__ import annotations

import json
import random
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import factor_lab as fl_mod
from holdings import local_server as ls_mod
from holdings import sim_engine as sim_mod
from holdings import trial_ledger as tl_mod
from holdings.debate import BANNED_PHRASES, SYCOPHANCY_PHRASES
from test_u6_sim_review_server import _build_synthetic_market_store

LATEX_TOKENS = ("$$", "\\frac", "\\times", "\\sigma", "\\alpha")


def _assert_clean(texts: list[str], where: str) -> None:
    for txt in texts:
        for w in BANNED_PHRASES + SYCOPHANCY_PHRASES:
            assert w not in txt, f"{where} 含禁語：{w}"
        for tok in LATEX_TOKENS:
            assert tok not in txt, f"{where} 含 LaTeX：{tok}"


def test_1_trial_ledger_dedupe_and_tamper() -> None:
    with tempfile.TemporaryDirectory() as td:
        lp = Path(td) / "sub" / "trial_ledger.jsonl"
        miss = tl_mod.summarize_trials(path=lp)
        assert miss["exists"] is False and miss["n_trials_for_correction"] is None

        tl_mod.record_trial(kind="sim_backtest", strategy_id="roic_moat", params={"a": 1, "b": None}, path=lp)
        # 同一組設定重跑不灌水（None 與空字串視同未設定）
        tl_mod.record_trial(kind="sim_backtest", strategy_id="roic_moat", params={"b": "", "a": 1}, path=lp)
        tl_mod.record_trial(kind="sim_backtest", strategy_id="roic_moat", params={"a": 2}, path=lp)
        tl_mod.record_trial(kind="other", strategy_id="x", params={"a": 1}, path=lp)
        s_all = tl_mod.summarize_trials(path=lp)
        s_sim = tl_mod.summarize_trials(kind="sim_backtest", path=lp)
        assert s_all["chain_ok"] is True and s_all["entries"] == 4 and s_all["distinct_configs"] == 3
        assert s_sim["entries"] == 3 and s_sim["distinct_configs"] == 2 and s_sim["n_trials_for_correction"] == 2
        assert s_sim["corrected"] is True

        # 竄改任一筆：雜湊鏈斷裂，次數改用 10 倍保守值且不宣稱已校正
        lines = lp.read_text(encoding="utf-8").splitlines()
        obj = json.loads(lines[1])
        obj["param_hash"] = "deadbeefdeadbeef"
        lines[1] = json.dumps(obj, ensure_ascii=False)
        lp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        s_bad = tl_mod.summarize_trials(kind="sim_backtest", path=lp)
        assert s_bad["chain_ok"] is False and s_bad["corrected"] is False
        assert s_bad["n_trials_for_correction"] == s_bad["distinct_configs"] * tl_mod.TAMPERED_TRIAL_MULTIPLIER

        # 刪除一筆同樣會被抓到
        lp.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")
        assert tl_mod.summarize_trials(path=lp)["chain_ok"] is False
    print("[PASS] 1. 試驗帳本：不重複設定計數、竄改與刪除偵測")


def test_2_report_card_lights() -> None:
    spec = sim_mod.resolve_spec({"preset": "roic_moat"})
    perf = {"cagr_pct": 12.0, "excess_monthly_pvalue": 0.004, "holdout_check": {"status": "pass", "passed": True}}
    ds_pass = {"status": "pass", "summary": "延遲穩健"}
    wf_pass = {"status": "oos_not_significant", "summary": "效率達標"}
    trials = {"n_trials_for_correction": 4, "corrected": True}

    rc = sim_mod.build_report_card(spec=spec, perf=perf, stress_2x_cagr=5.0, delay_scan=ds_pass, walk_forward=wf_pass, trials=trials)
    assert {k: v["status"] for k, v in rc["lights"].items()} == {"honest_cost": "pass", "significance": "pass", "robustness": "pass"}
    assert rc["overall"] == "pass" and rc["blockers"] == []
    assert abs(rc["lights"]["significance"]["threshold"] - 0.05 / 4) < 1e-12

    # Bonferroni：同一 p 值在累計 20 組設定下不過
    rc_many = sim_mod.build_report_card(
        spec=spec, perf=perf, stress_2x_cagr=5.0, delay_scan=ds_pass, walk_forward=wf_pass,
        trials={"n_trials_for_correction": 20, "corrected": True},
    )
    assert rc_many["lights"]["significance"]["status"] == "fail" and rc_many["overall"] == "not_pass"

    # 沒接試驗帳本：顯著性不適用，總結不得通過
    rc_nol = sim_mod.build_report_card(spec=spec, perf=perf, stress_2x_cagr=5.0, delay_scan=ds_pass, walk_forward=wf_pass, trials=None)
    assert rc_nol["lights"]["significance"]["status"] == "not_applicable" and rc_nol["overall"] == "not_pass"

    # 成本假設低於台股現股實際：誠實成本未通過
    cheap = sim_mod.resolve_spec({"preset": "roic_moat", "tax_rate": 0.001})
    rc_cheap = sim_mod.build_report_card(spec=cheap, perf=perf, stress_2x_cagr=5.0, delay_scan=ds_pass, walk_forward=wf_pass, trials=trials)
    assert rc_cheap["lights"]["honest_cost"]["status"] == "fail"
    rc_2x = sim_mod.build_report_card(spec=spec, perf=perf, stress_2x_cagr=-0.5, delay_scan=ds_pass, walk_forward=wf_pass, trials=trials)
    assert rc_2x["lights"]["honest_cost"]["status"] == "fail"
    rc_nostress = sim_mod.build_report_card(spec=spec, perf=perf, stress_2x_cagr=None, delay_scan=ds_pass, walk_forward=wf_pass, trials=trials)
    assert rc_nostress["lights"]["honest_cost"]["status"] == "not_applicable"

    # 穩健度：任一子項未通過即未通過；有不適用且無未通過即不適用
    rc_rob_fail = sim_mod.build_report_card(
        spec=spec, perf=perf, stress_2x_cagr=5.0, delay_scan={"status": "fail", "summary": "依賴成交時點"},
        walk_forward={"status": "insufficient_folds", "summary": "折數不足"}, trials=trials,
    )
    assert rc_rob_fail["lights"]["robustness"]["status"] == "fail"
    rc_rob_na = sim_mod.build_report_card(
        spec=spec, perf=perf, stress_2x_cagr=5.0, delay_scan=ds_pass,
        walk_forward={"status": "low_oos_trades", "summary": "交易太少"}, trials=trials,
    )
    assert rc_rob_na["lights"]["robustness"]["status"] == "not_applicable"
    assert rc_rob_na["lights"]["robustness"]["checks"]["walk_forward"]["status"] == "not_applicable"
    perf_warn = dict(perf, holdout_check={"status": "warn", "passed": False, "summary": "後段衰退"})
    rc_hold = sim_mod.build_report_card(spec=spec, perf=perf_warn, stress_2x_cagr=5.0, delay_scan=ds_pass, walk_forward=wf_pass, trials=trials)
    assert rc_hold["lights"]["robustness"]["status"] == "fail"
    for bad_wf in ("negative_oos", "low_efficiency"):
        rc_wf = sim_mod.build_report_card(
            spec=spec, perf=perf, stress_2x_cagr=5.0, delay_scan=ds_pass, walk_forward={"status": bad_wf, "summary": "x"}, trials=trials,
        )
        assert rc_wf["lights"]["robustness"]["status"] == "fail"

    for card in (rc, rc_many, rc_nol, rc_cheap, rc_rob_fail, rc_rob_na):
        _assert_clean([card["overall_label"], *[v["summary"] for v in card["lights"].values()]], "報告卡")
    print("[PASS] 2. 報告卡三燈：通過／未通過／不適用與總結規則")


def test_3_run_backtest_integration_and_server_ledger() -> None:
    st = _build_synthetic_market_store()
    panel = sim_mod.load_market_panel(st, start_date="2025-02-01", use_cache=False)
    spec_in = {"preset": "monthly_rev_quality", "start_date": "2025-03-01"}

    # 延遲掃描：延遲值會被夾在 1 到 5 日，0 日不得出現（同盤偷看）
    ds = sim_mod.run_exec_delay_scan(panel, sim_mod.resolve_spec(spec_in), delays=(0, 2, 9))
    assert [r["delay_days"] for r in ds["rows"]] == [1, 2, 5]
    assert ds["status"] in ("pass", "fail", "not_applicable")

    with tempfile.TemporaryDirectory() as td:
        lp = Path(td) / "trial_ledger.jsonl"
        res = sim_mod.run_backtest(st, spec_in, panel=panel, trial_ledger=lp)
        rc = res["report_card"]
        assert set(rc["lights"]) == {"honest_cost", "significance", "robustness"}
        assert res["exec_delay_scan"] is not None and res["walk_forward"] is not None
        # 合成資料只有一年多，滾動驗證必須誠實標不適用，而不是硬算
        assert res["walk_forward"]["status"] == "not_applicable"
        assert rc["lights"]["robustness"]["status"] in ("not_applicable", "fail")
        assert rc["overall"] == "not_pass"
        assert rc["trial_ledger"]["entries"] == 1
        sim_mod.run_backtest(st, spec_in, panel=panel, trial_ledger=lp)  # 同設定重跑不增加不重複組數
        sim_mod.run_backtest(st, dict(spec_in, max_positions=9), panel=panel, trial_ledger=lp)
        s = tl_mod.summarize_trials(kind="sim_backtest", path=lp)
        assert s["entries"] == 3 and s["distinct_configs"] == 2

        # 只讀不記：夜間固定預設不新增紀錄
        sim_mod.run_backtest(st, spec_in, panel=panel, trial_ledger=lp, record_trial_entry=False)
        assert tl_mod.summarize_trials(kind="sim_backtest", path=lp)["entries"] == 3

        html = sim_mod.render_backtest_html(res)
        assert "報告卡三燈" in html and "誠實成本" in html and "參數與時點穩健" in html

        # 不跑穩健度掃描時，穩健度燈號誠實標不適用
        res_lite = sim_mod.run_backtest(st, spec_in, panel=panel, include_robustness_scan=False)
        assert res_lite["exec_delay_scan"] is None and res_lite["walk_forward"] is None
        assert res_lite["report_card"]["lights"]["significance"]["status"] == "not_applicable"

        # 本機伺服器：純函式預設不記錄；傳入帳本路徑才記錄
        db_p = Path(td) / "market.db"
        st_disk = _build_synthetic_market_store(db_p)
        st_disk.db.close()
        lp2 = Path(td) / "server_trials.jsonl"
        body = json.dumps({"preset": "roic_moat", "start_date": "2025-03-01"}).encode("utf-8")
        code0, p0 = ls_mod.dispatch_api_request("POST", "/api/backtest", body, db_path=db_p)
        assert code0 == 200 and "report_card" in p0["result"] and not lp2.exists()
        code1, p1 = ls_mod.dispatch_api_request("POST", "/api/backtest", body, db_path=db_p, trial_ledger_path=lp2)
        assert code1 == 200 and p1["result"]["report_card"]["trial_ledger"]["entries"] == 1
        assert tl_mod.summarize_trials(path=lp2)["chain_ok"] is True
    _assert_clean([ds["summary"]], "延遲掃描")
    print("[PASS] 3. run_backtest 報告卡整合、延遲掃描夾值與本機伺服器試驗帳本")


def test_4_walk_forward_sim_axes() -> None:
    # 主門檻軸：預設策略用對應欄位 ±20%；F-Score 前後各 1 分；沒有門檻時不適用
    f1, v1, _ = sim_mod._wf_axis_values(sim_mod.resolve_spec({"preset": "roic_moat"}))
    assert f1 == "min_roic" and v1 == [12.0, 15.0, 18.0]
    f2, v2, _ = sim_mod._wf_axis_values(sim_mod.resolve_spec({"preset": "forensic_turnaround"}))
    assert f2 == "min_f_score" and v2 == [6, 7, 8]
    f3, v3, why = sim_mod._wf_axis_values(sim_mod.resolve_spec({"preset": "custom"}))
    assert f3 is None and v3 is None and why
    f4, _, _ = sim_mod._wf_axis_values(sim_mod.resolve_spec({"preset": "custom", "min_op_margin": 6.0}))
    assert f4 == "min_op_margin"
    # 完整進出成本：預設 0.6 折手續費雙邊 0.171% + 證交稅 0.3% + 雙邊滑價 0.2%
    rt = sim_mod._roundtrip_cost_pct(sim_mod.resolve_spec({}))
    assert abs(rt - (0.1425 * 0.6 * 2 + 0.3 + 0.2)) < 1e-9
    print("[PASS] 4. 滾動驗證參數軸與接縫成本")


def test_5_factor_lab_walk_forward_vs_0050() -> None:
    rng = random.Random(7)
    n = 40
    # 三格都穩定贏絕對 0%，但對 0050 的超額為負：絕對口徑與對 0050 口徑必須給出不同結論
    bench = [3.0 + rng.gauss(0.0, 0.5) for _ in range(n)]
    cells = {sc: [2.0 + rng.gauss(0.0, 1.0) for _ in range(n)] for sc in fl_mod.WF_PARAM_SCALES}
    trades = {sc: [20.0] * n for sc in fl_mod.WF_PARAM_SCALES}
    wf_abs = fl_mod._walk_forward_for_strategy(cells, trades, k_strategies=7)
    wf_ex = fl_mod._walk_forward_for_strategy(cells, trades, k_strategies=7, bench=bench)
    assert wf_abs["basis"] == "absolute_net" and wf_ex["basis"] == "excess_vs_0050_net"
    assert wf_abs["n_folds"] == 7 and wf_abs["oos_mean_pct"] > 0
    assert wf_ex["passed"] is False and wf_ex["oos_mean_pct"] < 0
    assert not any("seam_switch_cost_pct=0" in w for w in wf_abs["warnings"]), "每期已扣完整成本，不應出現接縫警示"

    # 缺 0050 的期數整期剔除並警示
    bench_gap = list(bench)
    bench_gap[5] = None
    wf_gap = fl_mod._walk_forward_for_strategy(cells, trades, k_strategies=7, bench=bench_gap)
    assert wf_gap["n_oos_periods"] == wf_ex["n_oos_periods"] - 1
    assert any("缺同期 0050" in w for w in wf_gap["warnings"])

    # 決策鏈 5 改判條件：核心策略折數全部少於 3 才觸發
    tbl_low = [{"id": "S2", "group": "core", "walk_forward_vs_0050": {"n_folds": 2}},
               {"id": "S3", "group": "core", "walk_forward_vs_0050": {"n_folds": 1}}]
    tbl_ok = [{"id": "S2", "group": "core", "walk_forward_vs_0050": {"n_folds": 10}},
              {"id": "S1", "group": "control", "walk_forward_vs_0050": {"n_folds": 0}}]
    assert fl_mod._walk_forward_feasibility(tbl_low)["falsifier_triggered"] is True
    feas_ok = fl_mod._walk_forward_feasibility(tbl_ok)
    assert feas_ok["falsifier_triggered"] is False and feas_ok["core_folds"] == {"S2": 10}

    # 實際 run_factor_lab 小樣本：1Q 結果帶滾動驗證欄位，期數不足時誠實標折數不足
    from test_stage4_factor_lab import _seed_pit_store

    st = _seed_pit_store()
    res = fl_mod.run_factor_lab(st, horizons=(1,), min_market_coverage=3)
    h = res["horizons"]["1Q"]
    assert "walk_forward_summary" in h
    core = [s for s in h["strategies"] if s["group"] == "core"]
    assert core and all("walk_forward" in s and "walk_forward_vs_0050" in s for s in core)
    assert all(s["walk_forward_vs_0050"]["passed"] is False for s in core)
    base = next(s for s in h["strategies"] if s["group"] == "baseline")
    assert "walk_forward" not in base
    md = fl_mod.format_factor_lab_markdown(res, horizon="1Q")
    assert "滾動重選參數樣本外效率" in md and "對0050淨超額" in md
    _assert_clean([wf_ex["summary"], wf_abs["summary"], h["walk_forward_summary"]["summary"], md], "factor_lab 滾動驗證")
    print("[PASS] 5. factor_lab 1Q 滾動驗證（絕對與對 0050 兩種口徑、改判條件、markdown）")


def test_6_workbench_frontend_contract() -> None:
    src = (HERE / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
    assert "curRes.report_card" in src and "報告卡三燈" in src
    assert "overflow-wrap:anywhere" in src  # 長摘要在手機寬度自動換行，不造成橫向溢位
    print("[PASS] 6. 研究工作檯報告卡三燈前端契約")


def main() -> int:
    test_1_trial_ledger_dedupe_and_tamper()
    test_2_report_card_lights()
    test_3_run_backtest_integration_and_server_ledger()
    test_4_walk_forward_sim_axes()
    test_5_factor_lab_walk_forward_vs_0050()
    test_6_workbench_frontend_contract()
    print("\nALL 6 PHASE-2 WFE / REPORT CARD TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
