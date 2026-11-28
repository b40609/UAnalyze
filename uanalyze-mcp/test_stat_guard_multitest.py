"""stat_guard 多重比較與回測過擬合控制的離線測試：平穩區塊自助、Romano-Wolf StepM、CSCV PBO、
有效試驗數、PSR／Deflated Sharpe／MinTRL、打亂代號安慰劑。

純標準函式庫、完全離線，不讀寫 private/。選配對拍：有裝 arch 才跑 StepM 對拍，沒裝就跳過（不算失敗）；
要實跑對拍：uv run --no-project --python 3.12 --with arch --with numpy python -X utf8 test_stat_guard_multitest.py
執行：python -X utf8 test_stat_guard_multitest.py
"""
from __future__ import annotations

import itertools
import math
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import stat_guard as sg


def _noise(rng: random.Random, k: int, t: int, sd: float = 5.0, mean: float = 0.0) -> list[list[float]]:
    return [[rng.gauss(mean, sd) for _ in range(t)] for _ in range(k)]


def test_1_stationary_bootstrap_indices() -> None:
    rng = random.Random(7)
    idx = sg.stationary_bootstrap_indices(500, 5.0, rng)
    assert len(idx) == 500 and all(0 <= i < 500 for i in idx)
    # 區塊內是連續的下一期（尾端環狀接回 0）；平均區塊長度應接近 5
    breaks = sum(1 for a, b in itertools.pairwise(idx) if b != (a + 1) % 500)
    avg_block = 500 / (breaks + 1)
    assert 3.5 < avg_block < 7.0, avg_block
    assert sg.stationary_bootstrap_indices(500, 5.0, random.Random(7)) == idx, "同一亂數種子必須重現"
    assert sg.stationary_bootstrap_indices(0, 5.0, rng) == []
    # 平均區塊 1：每一期都重新抽，幾乎不會連續
    one = sg.stationary_bootstrap_indices(400, 1.0, random.Random(3))
    assert sum(1 for a, b in itertools.pairwise(one) if b == (a + 1) % 400) < 20
    print("[PASS] 1. 平穩區塊自助索引：範圍、平均區塊長度、可重現")


def test_2_stepm_power_null_and_missing() -> None:
    rng = random.Random(11)
    cols = _noise(rng, 30, 60)
    cols.append([rng.gauss(4.0, 5.0) for _ in range(60)])            # 真有超額：平均 4、標準差 5
    late = [None] * 20 + [rng.gauss(5.0, 5.0) for _ in range(40)]    # 較晚才有資料但真有超額
    cols.append(late)
    cols.append([None] * 55 + [1.0, 2.0, 3.0, 2.0, 1.0])             # 只有 5 期：不納入檢定
    labels = [f"null{i}" for i in range(30)] + ["real", "late_real", "too_short"]
    r = sg.romano_wolf_stepm(cols, labels=labels, n_boot=600)
    assert r["n_hypotheses"] == 32 and [e["label"] for e in r["excluded"]] == ["too_short"], r["excluded"]
    assert set(r["rejected"]) == {"real", "late_real"}, r["rejected"]
    by = {x["label"]: x for x in r["results"]}
    assert by["late_real"]["n_obs"] == 40 and by["real"]["n_obs"] == 60
    # t 值就是 平均 ÷（標準差 ÷ √期數）
    x = cols[30]
    m = sum(x) / 60
    sd = math.sqrt(sum((v - m) ** 2 for v in x) / 59)
    assert abs(by["real"]["t_stat"] - m / (sd / math.sqrt(60))) < 1e-3
    # 調整後 p 值依 t 由大到小排列時不會變小（逐步檢定的單調性）
    ps = [x["p_adjusted"] for x in r["results"]]
    ts = [x["t_stat"] for x in r["results"]]
    assert ts == sorted(ts, reverse=True) and ps == sorted(ps)
    # 同一亂數種子可重現；換種子結論相同
    assert sg.romano_wolf_stepm(cols, labels=labels, n_boot=600)["results"] == r["results"]
    assert set(sg.romano_wolf_stepm(cols, labels=labels, n_boot=600, seed=5)["rejected"]) == {"real", "late_real"}

    # 全部沒有超額：不該拒絕任何一個
    null_only = sg.romano_wolf_stepm(_noise(random.Random(21), 200, 48), n_boot=500)
    assert null_only["n_rejected"] == 0, null_only["rejected"]
    # 中段缺值不允許（只允許開頭缺）
    bad = [[1.0, None, 2.0, 3.0, 1.0, 2.0, 3.0, 1.0, 2.0], [1.0] * 9]
    try:
        sg.romano_wolf_stepm(bad, n_boot=100)
    except ValueError:
        pass
    else:
        raise AssertionError("中段缺值應報錯")
    print("[PASS] 2. StepM：真有超額的被拒絕（含較晚開始者）、純雜訊不拒絕、期數不足者排除、p 值單調")


def test_3_stepm_fwer_and_correlation_gain() -> None:
    # 全虛無下的整族錯誤率：名目 5%，模擬 120 次應在抽樣誤差內（上限放寬到 12%）
    k, t, sims = 25, 48, 120
    for rho in (0.0, 0.6):
        fw = 0
        for s in range(sims):
            g = random.Random(5000 + s)
            common = [g.gauss(0, 1) for _ in range(t)]
            mat = [[math.sqrt(rho) * common[i] * 8 + math.sqrt(1 - rho) * g.gauss(0, 8) for i in range(t)]
                   for _ in range(k)]
            if sg.romano_wolf_stepm(mat, n_boot=200, seed=s)["n_rejected"] > 0:
                fw += 1
        assert fw / sims <= 0.12, (rho, fw / sims)
    # 策略高度相關時，StepM 的臨界 t 值應低於策略獨立時（這是它比 Bonferroni 不保守的原因）
    g = random.Random(77)
    common = [g.gauss(0, 1) for _ in range(60)]
    corr = [[0.95 * common[i] * 5 + math.sqrt(1 - 0.95 ** 2) * g.gauss(0, 5) for i in range(60)] for _ in range(100)]
    indep = _noise(random.Random(78), 100, 60)
    c_corr = sg.romano_wolf_stepm(corr, n_boot=500)["single_step_critical_t"]
    c_ind = sg.romano_wolf_stepm(indep, n_boot=500)["single_step_critical_t"]
    assert c_corr < c_ind - 0.3, (c_corr, c_ind)
    print(f"[PASS] 3. StepM：全虛無整族錯誤率受控；相關策略的臨界 t（{c_corr}）低於獨立策略（{c_ind}）")


def test_4_pbo_cscv() -> None:
    # 手算小例：2 個策略、4 期切 2 段。A 兩段都贏 → PBO 0；A 前段贏後段輸 → 樣本內最佳在樣本外墊底 → PBO 1
    a_always = [[3.0, 5.0, 3.0, 5.0], [1.0, 2.0, 1.0, 2.0]]
    r0 = sg.pbo_cscv(a_always, n_splits=2, metric="mean")
    assert r0["pbo"] == 0.0 and r0["n_combinations"] == 2 and r0["most_selected_in_sample"][0] == {"label": "0", "times": 2}
    flip = [[5.0, 6.0, 1.0, 2.0], [1.0, 2.0, 5.0, 6.0]]
    r1 = sg.pbo_cscv(flip, n_splits=2, metric="mean")
    assert r1["pbo"] == 1.0, r1
    # 純雜訊：樣本內最佳在樣本外的名次接近隨機，PBO 應在 0.5 附近
    noise = sg.pbo_cscv(_noise(random.Random(31), 60, 96), n_splits=8)
    assert 0.25 <= noise["pbo"] <= 0.75 and noise["n_combinations"] == 70, noise["pbo"]
    # 有一個策略真的比較好：PBO 接近 0
    rng = random.Random(32)
    good = _noise(rng, 30, 96)
    good.append([rng.gauss(4.0, 5.0) for _ in range(96)])
    strong = sg.pbo_cscv(good, n_splits=8, labels=[f"s{i}" for i in range(30)] + ["winner"])
    assert strong["pbo"] <= 0.1 and strong["most_selected_in_sample"][0]["label"] == "winner", strong
    # 除不盡時捨去最早的零頭
    odd = sg.pbo_cscv(_noise(random.Random(33), 5, 50), n_splits=8)
    assert odd["n_periods_used"] == 48 and odd["n_periods_dropped"] == 2
    for bad_kw in ({"n_splits": 3}, {"n_splits": 0}, {"metric": "median"}):
        try:
            sg.pbo_cscv(a_always, **{"n_splits": 2, **bad_kw})
        except ValueError:
            continue
        raise AssertionError(f"應報錯：{bad_kw}")
    for bad_cols in ([[1.0, 2.0, 3.0, 4.0]], [[None, 2.0, 3.0, 4.0], [1.0, 2.0, 3.0, 4.0]], [[1.0, 2.0], [1.0, 2.0]]):
        try:
            sg.pbo_cscv(bad_cols, n_splits=2)
        except ValueError:
            continue
        raise AssertionError("單一策略、有缺值或每段不足 2 期都應報錯")
    print(f"[PASS] 4. PBO：手算例 0 與 1、純雜訊 {noise['pbo']}、有真贏家 {strong['pbo']}、輸入檢查")


def test_5_effective_trials() -> None:
    rng = random.Random(41)
    base = [rng.gauss(0, 1) for _ in range(80)]
    same = [list(base) for _ in range(12)]
    e_same = sg.effective_number_of_trials(same)
    assert e_same["n_eff_avg_corr"] == 1.0 and e_same["n_eff_participation"] == 1.0 and e_same["avg_corr"] == 1.0
    indep = _noise(random.Random(42), 12, 400)
    e_ind = sg.effective_number_of_trials(indep)
    assert e_ind["n_eff_avg_corr"] > 11.0 and e_ind["n_eff_participation"] > 9.0, e_ind
    # 兩群各自完全相同、群間獨立：參與比應接近 2
    other = [rng.gauss(0, 1) for _ in range(80)]
    two = [list(base) for _ in range(6)] + [list(other) for _ in range(6)]
    e_two = sg.effective_number_of_trials(two)
    assert 1.7 < e_two["n_eff_participation"] < 2.4, e_two
    assert e_two["conservative"] == max(e_two["n_eff_avg_corr"], e_two["n_eff_participation"])
    # 重疊期數不足的配對當成獨立（偏保守）
    late = [[None] * 75 + [1.0, 2.0, 3.0, 2.0, 1.0], list(base)]
    e_late = sg.effective_number_of_trials(late)
    assert e_late["pairs_low_overlap"] == 1 and e_late["n_eff_avg_corr"] == 2.0
    assert sg.effective_number_of_trials([base])["conservative"] == 1.0
    print("[PASS] 5. 有效試驗數：完全相同 = 1、獨立接近 N、兩群接近 2、重疊不足當獨立")


def test_6_psr_dsr_mintrl() -> None:
    # PSR 手算：每期夏普 0.1、101 期、常態 → z = 0.1 x 10 ÷ √(1 + 0.5 x 0.01) = 0.99751 → 0.84072
    psr = sg.probabilistic_sharpe_ratio(0.1, 101)
    assert abs(psr - 0.84072) < 2e-4, psr
    assert abs(sg.probabilistic_sharpe_ratio(0.0, 50) - 0.5) < 1e-12
    assert sg.probabilistic_sharpe_ratio(0.1, 1) is None
    # 負偏、厚尾會讓同一個夏普的可信度下降
    assert sg.probabilistic_sharpe_ratio(0.1, 101, skew=-2.0, kurt=9.0) < psr
    # Bailey & López de Prado（2014）〈The Deflated Sharpe Ratio〉的數值例：年化夏普 2.5、1250 個日報酬、偏態 -3、峰度 10、
    # 試了 100 組、各組年化夏普的變異數 0.5 → 門檻（每日）約 0.1132、DSR 約 0.9004
    sr0 = sg.expected_max_sharpe(100, math.sqrt(0.5 / 250.0))
    assert abs(sr0 - 0.1132) < 5e-4, sr0
    dsr = sg.probabilistic_sharpe_ratio(2.5 / math.sqrt(250.0), 1250, sharpe_benchmark=sr0, skew=-3.0, kurt=10.0)
    assert abs(dsr - 0.9004) < 2e-3, dsr
    assert sg.expected_max_sharpe(1, 0.3) == 0.0 and sg.expected_max_sharpe(50, 0.0) == 0.0
    assert sg.expected_max_sharpe(1000, 0.3) > sg.expected_max_sharpe(10, 0.3) > 0

    rng = random.Random(51)
    xs = [rng.gauss(1.0, 5.0) for _ in range(120)]
    d1 = sg.deflated_sharpe_ratio(xs, n_trials=1, sharpe_std=0.1)
    d100 = sg.deflated_sharpe_ratio(xs, n_trials=100, sharpe_std=0.1)
    assert abs(d1["dsr"] - d1["psr_vs_zero"]) < 1e-9, "只試 1 組時 DSR 等於對 0 的 PSR"
    assert d100["dsr"] < d1["dsr"] and d100["sharpe_threshold"] > 0, (d1, d100)
    mo = sg.sample_moments(xs)
    assert d1["n_obs"] == 120 and abs(d1["sharpe"] - mo["sharpe"]) < 1e-4
    assert sg.deflated_sharpe_ratio([1.0, 1.0, 1.0], n_trials=5, sharpe_std=0.1)["dsr"] is None

    # MinTRL 手算：1 + 1.005 x (1.644854 ÷ 0.1)² = 272.9；剛好用這麼多期時 PSR 就是 0.95
    mt = sg.min_track_record_length(0.1)
    assert abs(mt - (1.0 + 1.005 * (1.6448536 / 0.1) ** 2)) < 0.05, mt
    assert abs(sg.probabilistic_sharpe_ratio(0.1, round(mt)) - 0.95) < 2e-3
    assert sg.min_track_record_length(0.05) > mt, "夏普越低需要越長的紀錄"
    assert sg.min_track_record_length(0.1, sharpe_benchmark=0.05) > mt
    assert sg.min_track_record_length(0.0) is None and sg.min_track_record_length(-0.2) is None
    try:
        sg.min_track_record_length(0.1, prob=0.4)
    except ValueError:
        pass
    else:
        raise AssertionError("prob 不在 0.5～1 應報錯")
    print(f"[PASS] 6. PSR／Deflated Sharpe／MinTRL：手算值與論文數值例相符（門檻 {sr0:.4f}、DSR {dsr:.4f}）")


def test_7_shuffled_label_placebo() -> None:
    rng = random.Random(61)
    codes = [f"{1000 + i}" for i in range(40)]
    rets = [{c: rng.gauss(1.0, 8.0) for c in codes} for _ in range(36)]
    best = [sorted(codes, key=lambda c: -r[c])[:5] for r in rets]        # 每期都選到最好的 5 檔：有「選股能力」
    rand = [random.Random(100 + i).sample(codes, 5) for i in range(36)]  # 隨機選
    p_best = sg.shuffled_label_placebo(best, rets, n_perm=200)
    p_rand = sg.shuffled_label_placebo(rand, rets, n_perm=200)
    assert p_best["p_value"] <= 0.01 and p_best["real_mean_pct"] > p_best["placebo_p95_pct"], p_best["p_value"]
    assert p_rand["p_value"] > 0.05, p_rand["p_value"]
    assert len(p_best["placebo_series"]) == 200 and len(p_best["placebo_series"][0]) == 36
    # 真實平均的手算：權重、成本、基準
    picks = [["A", "B"], ["A", "C"], [], ["B", "Z"]]
    rr = [{"A": 10.0, "B": 0.0, "C": 5.0}, {"A": -4.0, "B": 1.0, "C": 2.0}, {"A": 1.0, "B": 1.0, "C": 1.0},
          {"A": 3.0, "B": 6.0, "C": None}]
    w = [{"A": 0.75, "B": 0.25}, None, None, None]
    out = sg.shuffled_label_placebo(picks, rr, weights_by_period=w, bench_by_period=[1.0, 1.0, 1.0, 1.0],
                                    cost_pct_by_period=[0.5, 0.5, 0.5, 0.5], n_perm=20)
    # 第 1 期 0.75x10 + 0.25x0 − 0.5 − 1 = 6；第 2 期 (−4 + 2) ÷ 2 − 0.5 − 1 = −2.5；第 3 期沒選股 0 − 1 = −1；
    # 第 4 期只有 B 有報酬（Z 不在母體）6 − 0.5 − 1 = 4.5
    assert abs(out["real_mean_pct"] - (6.0 - 2.5 - 1.0 + 4.5) / 4.0) < 1e-4, out["real_mean_pct"]
    assert out["basis"] == "excess_vs_bench" and out["n_periods"] == 4
    # 部分留現金的組合權重（總和 < 1）：不得放大成滿倉
    part = sg.shuffled_label_placebo(
        [["A", "B"], ["A"], ["B"]],
        [{"A": 10.0, "B": 20.0, "C": 0.0}, {"A": 10.0, "B": 0.0, "C": 0.0}, {"A": 0.0, "B": 20.0, "C": 0.0}],
        weights_by_period=[{"A": 0.12, "B": 0.12}, {"A": 0.12}, {"B": 0.12}],
        n_perm=20,
    )
    # 第 1 期 0.12x10 + 0.12x20 = 3.6；第 2 期 0.12x10 = 1.2；第 3 期 0.12x20 = 2.4 → 平均 2.4
    assert abs(part["real_mean_pct"] - 2.4) < 1e-4, part["real_mean_pct"]
    # 基準缺值的期別整期不計
    out2 = sg.shuffled_label_placebo(picks, rr, bench_by_period=[1.0, None, 1.0, 1.0], n_perm=20)
    assert out2["n_periods"] == 3
    assert sg.shuffled_label_placebo(picks[:2], rr[:2], n_perm=20)["p_value"] is None, "期數不足不檢定"
    # 可重現
    assert sg.shuffled_label_placebo(best, rets, n_perm=50)["p_value"] == sg.shuffled_label_placebo(best, rets, n_perm=50)["p_value"]
    for kw in ({"n_perm": 5}, {"cost_pct_by_period": [0.1]}):
        try:
            sg.shuffled_label_placebo(picks, rr, **kw)
        except ValueError:
            continue
        raise AssertionError(f"應報錯：{kw}")
    try:
        sg.shuffled_label_placebo(picks, rr[:2])
    except ValueError:
        pass
    else:
        raise AssertionError("期數不一致應報錯")
    print(f"[PASS] 7. 打亂代號安慰劑：有選股能力 p={p_best['p_value']}、隨機選 p={p_rand['p_value']}、部分現金權重與手算值相符")


def _edge_case(seed: int, t: int = 120, k_noise: int = 20) -> tuple[list[list[float]], list[float], float]:
    """邊界案例用的資料：k_noise 條純雜訊，加一條平均為 0 的序列與它的樣本標準差（之後平移成指定的 t 值）。"""
    rng = random.Random(seed)
    cols = _noise(rng, k_noise, t, sd=5.0)
    x = [rng.gauss(0.0, 5.0) for _ in range(t)]
    m = sum(x) / t
    sd = math.sqrt(sum((v - m) ** 2 for v in x) / (t - 1))
    return cols, [v - m for v in x], sd


def _shift_to_t(base: list[float], sd: float, target_t: float) -> list[float]:
    return [v + target_t * sd / math.sqrt(len(base)) for v in base]


def test_8_optional_arch_crosscheck() -> None:
    """選配：與 arch 套件的 StepM 對拍（只在有裝 arch 與 numpy 時執行；沒裝就跳過，不算失敗）。

    兩套的標準化方式不同：本檔的 t 值用樣本標準差、並在每次重抽內重算標準差；arch 用區塊自助估的變異數、重抽時固定不變。
    所以兩邊的臨界值單位不同、不能直接比。這裡把兩邊都換成同一個單位：「邊界序列的樣本 t 值要多高才會被拒絕」。
    2026-11-29 實測（8 組資料、各 21 條序列、120 期）：單組資料的門檻差距在 −0.44 到 +0.83 之間（arch 的變異數估計逐組波動大），
    8 組平均差 +0.15。所以只斷言平均差距，不斷言單組相等；明顯有訊號的拒絕集合則要求完全相同。
    """
    try:
        import numpy as np  # type: ignore[import-not-found]
        from arch.bootstrap import StepM  # type: ignore[import-not-found]
    except ImportError:
        print("[SKIP] 8. 沒有安裝 arch（選配相依），跳過 StepM 對拍")
        return
    t = 120

    def _arch_superior(cols: list[list[float]], reps: int) -> set[int]:
        # arch 的 StepM 以「損失」表示：基準損失 0、模型損失 = −超額，損失顯著低於基準者即為較優
        sm = StepM(np.zeros(t), -np.array(cols).T, size=0.05, block_size=round(t ** (1 / 3)), reps=reps,
                   bootstrap="stationary", studentize=True, seed=20261129)
        sm.compute()
        return {int(i) for i in sm.superior_models}

    # (1) 明顯有訊號：兩邊拒絕的策略相同
    rng = random.Random(81)
    cols = _noise(rng, 20, t, sd=5.0)
    cols += [[rng.gauss(3.0, 5.0) for _ in range(t)], [rng.gauss(2.5, 5.0) for _ in range(t)]]
    labels = [f"n{i}" for i in range(20)] + ["a", "b"]
    mine = sg.romano_wolf_stepm(cols, labels=labels, alpha=0.05, n_boot=1000)
    theirs = {labels[i] for i in _arch_superior(cols, 1000)}
    assert set(mine["rejected"]) == theirs == {"a", "b"}, (mine["rejected"], theirs)

    # (2) 邊界案例：兩邊的拒絕門檻（同一個樣本 t 值單位）
    diffs: list[float] = []
    detail: list[str] = []
    for seed in range(81, 89):
        noise, base, sd = _edge_case(seed, t)
        crit_mine = sg.romano_wolf_stepm([*noise, _shift_to_t(base, sd, 3.0)], alpha=0.05, n_boot=2000)["single_step_critical_t"]
        lo, hi = 1.5, 5.0
        k_edge = len(noise)
        assert k_edge not in _arch_superior([*noise, _shift_to_t(base, sd, lo)], 2000)
        assert k_edge in _arch_superior([*noise, _shift_to_t(base, sd, hi)], 2000)
        for _ in range(9):
            mid = (lo + hi) / 2.0
            if k_edge in _arch_superior([*noise, _shift_to_t(base, sd, mid)], 2000):
                hi = mid
            else:
                lo = mid
        thr_arch = (lo + hi) / 2.0
        diffs.append(thr_arch - crit_mine)
        detail.append(f"{crit_mine:.2f}/{thr_arch:.2f}")
    mean_diff = sum(diffs) / len(diffs)
    assert abs(mean_diff) <= 0.35, (mean_diff, detail)
    assert max(abs(d) for d in diffs) <= 1.2, detail
    print(f"[PASS] 8. 與 arch.bootstrap.StepM 對拍：明顯訊號的拒絕集合相同；邊界門檻（本檔/arch，樣本 t 值）"
          f"{'、'.join(detail)}，平均差 {mean_diff:+.3f}、單組最大差 {max(abs(d) for d in diffs):.3f}")


def test_9_compliance() -> None:
    """合規與無 LaTeX 檢查。（沒有和 ml4t-diagnostic 比對數值：2026-11-29 複審 P2-4 指出舊版只匯入就印出對拍字樣，已拿掉。）"""
    from holdings.debate import assert_clean_debate

    rng = random.Random(91)
    cols = _noise(rng, 6, 40)
    r_sm = sg.romano_wolf_stepm(cols, n_boot=100)
    r_pbo = sg.pbo_cscv(cols, n_splits=4)
    r_dsr = sg.deflated_sharpe_ratio(cols[0], n_trials=6, sharpe_std=0.2)
    assert_clean_debate([r_sm, r_pbo, r_dsr])
    src = (HERE / "holdings" / "stat_guard.py").read_text(encoding="utf-8")
    for tok in ("$$", "\\frac", "\\times", "\\sigma"):
        assert tok not in src, f"stat_guard.py 含 LaTeX 記號：{tok}"
    print("[PASS] 9. 合規與無 LaTeX 通過")


def test_10_stepm_boundary_values() -> None:
    """不靠外部套件的邊界數值檢查（複審 P2-4）：調整後 p 值與臨界值對得上理論值，拒絕與否正好在回報的臨界值翻轉。"""
    t = 120
    # (1) 只有一個策略時，StepM 的調整後 p 值應接近 Student t 的單尾 p 值。
    #     區塊自助會把每組資料碰巧出現的自相關算進去，單組資料的 p 值會上下跳（實測 t 值 1.7 時 0.017 到 0.088），
    #     所以比 12 組資料的平均：實測平均比 Student t 高 0.005 到 0.009（略偏保守）。
    singles = [_edge_case(seed, t, k_noise=0) for seed in range(101, 113)]
    mean_p: dict[float, float] = {}
    for target in (1.7, 2.0, 2.4):
        ps = []
        for _n, base_s, sd_s in singles:
            r = sg.romano_wolf_stepm([_shift_to_t(base_s, sd_s, target)], alpha=0.05, n_boot=2000)
            assert abs(r["results"][0]["t_stat"] - target) < 1e-3
            ps.append(r["results"][0]["p_adjusted"])
        mean_p[target] = sum(ps) / len(ps)
        p_t = sg.student_t_one_sided_p(target, t - 1)
        assert -0.005 <= mean_p[target] - p_t <= 0.015, (target, mean_p[target], p_t)
    # 單一策略、單尾 5% 的臨界 t 值（自由度 119）是 1.658
    crit1 = [sg.romano_wolf_stepm([_shift_to_t(b, s, 2.0)], alpha=0.05, n_boot=2000)["single_step_critical_t"]
             for _n, b, s in singles]
    assert abs(sum(crit1) / len(crit1) - 1.658) <= 0.15, crit1
    _n0, base, sd = singles[0]
    one = sg.romano_wolf_stepm([_shift_to_t(base, sd, 2.0)], alpha=0.05, n_boot=4000)
    # (2) 完全相同的兩條序列不該被多重比較加罰：調整後 p 值與單一策略相同
    dup = sg.romano_wolf_stepm([_shift_to_t(base, sd, 2.0), _shift_to_t(base, sd, 2.0)], alpha=0.05, n_boot=4000)
    assert abs(dup["results"][0]["p_adjusted"] - one["results"][0]["p_adjusted"]) < 1e-9
    assert dup["results"][1]["p_adjusted"] == dup["results"][0]["p_adjusted"]
    # (3) 21 條互相獨立的序列：單步臨界值應接近「21 個獨立常態取最大值」的 95% 分位數 2.815；
    #     拒絕與否要正好在回報的臨界值翻轉（重抽的統計量對平移不變，所以門檻不隨邊界序列的 t 值改變）
    crits: list[float] = []
    for seed in (81, 82, 83, 84):
        noise, base2, sd2 = _edge_case(seed, t)
        r_mid = sg.romano_wolf_stepm([*noise, _shift_to_t(base2, sd2, 3.0)], alpha=0.05, n_boot=2000)
        crit = r_mid["single_step_critical_t"]
        crits.append(crit)
        assert abs(crit - 2.815) <= 0.2, (seed, crit)
        labels = [f"n{i}" for i in range(len(noise))] + ["edge"]
        above = sg.romano_wolf_stepm([*noise, _shift_to_t(base2, sd2, crit + 0.08)], labels=labels, alpha=0.05, n_boot=2000)
        below = sg.romano_wolf_stepm([*noise, _shift_to_t(base2, sd2, crit - 0.08)], labels=labels, alpha=0.05, n_boot=2000)
        assert above["single_step_critical_t"] == crit == below["single_step_critical_t"]
        assert "edge" in above["rejected"] and "edge" not in below["rejected"], (seed, crit)
        p_hi = next(x["p_adjusted"] for x in above["results"] if x["label"] == "edge")
        p_lo = next(x["p_adjusted"] for x in below["results"] if x["label"] == "edge")
        assert p_hi <= 0.05 < p_lo and p_lo - p_hi < 0.04, (p_hi, p_lo)
    print(f"[PASS] 10. StepM 邊界數值：單一策略 12 組平均 p 值 "
          f"{'、'.join(f'{mean_p[x]:.4f}（t {x:g}，Student t {sg.student_t_one_sided_p(x, t - 1):.4f}）' for x in mean_p)}、"
          f"重複序列不加罰、21 條獨立序列臨界值 "
          f"{'、'.join(f'{c:.2f}' for c in crits)}（理論 2.815）且拒絕正好在臨界值翻轉")


def test_11_pbo_tie_rules() -> None:
    """PBO 等號處理（複審 P2-2）：策略數為奇數、樣本外名次正好在正中間時三種算法的手算值，與純雜訊下的期望值。"""
    # 手算：3 個策略、4 期切 2 段、績效用平均。組合一樣本內最佳是 A（樣本外 A 排第 2）；組合二最佳是 B（樣本外 B 排第 2）。
    # 兩個組合的相對名次都是 2 ÷ 4 = 0.5 → logit 0 → 算進後半 1.0、不算 0.0、算半次 0.5
    cols = [[4.0, 6.0, 2.0, 4.0], [2.0, 4.0, 4.0, 6.0], [0.0, 2.0, 0.0, 2.0]]
    by = {tie: sg.pbo_cscv(cols, n_splits=2, metric="mean", tie=tie) for tie in ("le", "lt", "half")}
    assert by["le"]["pbo"] == 1.0 and by["lt"]["pbo"] == 0.0 and by["half"]["pbo"] == 0.5, by
    for r in by.values():
        assert (r["pbo_le"], r["pbo_lt"], r["pbo_half"], r["n_ties_at_median"]) == (1.0, 0.0, 0.5, 2), r
    assert by["half"]["tie_rule"] == "half"
    # 預設維持第二輪的寫法（算進後半），舊報告的數字可以重現
    assert sg.pbo_cscv(cols, n_splits=2, metric="mean")["pbo"] == 1.0
    try:
        sg.pbo_cscv(cols, n_splits=2, metric="mean", tie="round")
    except ValueError:
        pass
    else:
        raise AssertionError("不支援的 tie 應報錯")
    # 純雜訊、7 個策略：算半次的平均應在 0.5 附近；算進後半與不算的差 = 正中間的比例，期望值 1 ÷ 7
    rng = random.Random(111)
    acc = {"le": 0.0, "lt": 0.0, "half": 0.0}
    n_rep = 60
    for _ in range(n_rep):
        r = sg.pbo_cscv(_noise(rng, 7, 120), n_splits=10, metric="sharpe", tie="half")
        for k in acc:
            acc[k] += r[f"pbo_{k}"] / n_rep
    assert abs(acc["half"] - 0.5) <= 0.06, acc
    assert abs((acc["le"] - acc["lt"]) - 1.0 / 7.0) <= 0.04, acc
    assert acc["le"] > 0.5 > acc["lt"], acc
    print(f"[PASS] 11. PBO 等號處理：手算例 1.0／0.0／0.5；7 組純雜訊平均 算進後半 {acc['le']:.3f}、"
          f"不算 {acc['lt']:.3f}、算半次 {acc['half']:.3f}（期望值 0.571／0.429／0.5）")


def main() -> int:
    test_1_stationary_bootstrap_indices()
    test_2_stepm_power_null_and_missing()
    test_3_stepm_fwer_and_correlation_gain()
    test_4_pbo_cscv()
    test_5_effective_trials()
    test_6_psr_dsr_mintrl()
    test_7_shuffled_label_placebo()
    test_8_optional_arch_crosscheck()
    test_9_compliance()
    test_10_stepm_boundary_values()
    test_11_pbo_tie_rules()
    print("ALL 11 STAT GUARD MULTITEST TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
