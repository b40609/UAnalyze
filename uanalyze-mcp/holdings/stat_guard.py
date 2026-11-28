"""純 Python 標準庫統計防自欺套件（零外部依賴、100% 離線確定性）。

Adapted from:
- mars-tw/anti-gambling-trader-tw (core/verdict/statistics.py, core/backtest/validate.py,
  core/montecarlo/simulate.py, core/survivorship.py; commit fc6d6f4) under MIT License.
- mars-tw/jev-trading-command-center (unvarnished negative-expectancy disclosure; commit 2c00294)
  under MIT License.
See repo root THIRD_PARTY_NOTICES.md for full license texts.

重要數理原則（台股橫斷面防呆）：
- 切勿將「同一個財報季度同時持有的 20 檔個股」當成 20 個獨立樣本進行 t 檢定或 Bootstrap，
  同季持股高度受市場系統風險連動，會嚴重低估標準誤並製造假陽性。
- 本模組設計為針對「非重疊期間之等權組合報酬序列」（或相對含息 0050 之期間超額報酬序列）檢定；
  當獨立期數不足時，明確標示檢定力不足，絕不虛造顯著綠燈。
"""
from __future__ import annotations

import math
import random
from typing import Any, Sequence

DEFAULT_SEED = 20261127
_TINY = 1e-30
_EPS = 1e-12


def _clean_finite(values: Sequence[float | int | None]) -> list[float]:
    out: list[float] = []
    for v in values:
        if v is None:
            continue
        fv = float(v)
        if math.isfinite(fv):
            out.append(fv)
    return out


# ── 一、精確 Student-t 存活函數（Lentz 連分式，純標準庫） ───────────────────

def _betacf(a: float, b: float, x: float, max_iter: int = 200) -> float:
    """Lentz 修正連分式計算不完全 Beta 函數連分項。"""
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < _TINY:
        d = _TINY
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < _TINY:
            d = _TINY
        c = 1.0 + aa / c
        if abs(c) < _TINY:
            c = _TINY
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < _TINY:
            d = _TINY
        c = 1.0 + aa / c
        if abs(c) < _TINY:
            c = _TINY
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < _EPS:
            break
    return h


def regularized_incomplete_beta(a: float, b: float, x: float) -> float:
    """正則化不完全 Beta 函數 I_x(a, b)，0 <= x <= 1。"""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_bt = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1.0 - x)
    )
    bt = math.exp(ln_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return max(0.0, min(1.0, bt * _betacf(a, b, x) / a))
    return max(0.0, min(1.0, 1.0 - bt * _betacf(b, a, 1.0 - x) / b))


def student_t_two_sided_p(t_stat: float, df: int) -> float:
    """雙尾 Student-t 檢定 p 值（純標準庫精確解）。"""
    if df <= 0 or not math.isfinite(t_stat):
        return 1.0
    if t_stat == 0.0:
        return 1.0
    x = df / (df + t_stat * t_stat)
    return max(0.0, min(1.0, regularized_incomplete_beta(0.5 * df, 0.5, x)))


def student_t_one_sided_p(t_stat: float, df: int) -> float:
    """右尾 Student-t 檢定 p 值（H0: mean <= 0, H1: mean > 0）。"""
    if df <= 0 or not math.isfinite(t_stat):
        return 1.0
    p2 = student_t_two_sided_p(abs(t_stat), df)
    if t_stat >= 0.0:
        return max(0.0, min(1.0, 0.5 * p2))
    return max(0.0, min(1.0, 1.0 - 0.5 * p2))


# ── 二、R7 線性分位數（對齊 NumPy / R 預設 type=7） ─────────────────────────

def quantile_r7(values: Sequence[float], q: float) -> float | None:
    """R7 連續線性分位數（q 介於 0.0～1.0）。"""
    clean = sorted(_clean_finite(values))
    if not clean:
        return None
    if len(clean) == 1:
        return clean[0]
    q = max(0.0, min(1.0, float(q)))
    pos = (len(clean) - 1) * q
    lo = int(math.floor(pos))
    hi = min(len(clean) - 1, lo + 1)
    frac = pos - lo
    return clean[lo] * (1.0 - frac) + clean[hi] * frac


# ── 三、置中 Bootstrap 檢定＋80% 檢定力估算 ──────────────────────────────────

def centered_bootstrap_test(
    values: Sequence[float | int | None],
    *,
    n_boot: int = 2000,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """固定 seed 置中 Bootstrap 檢定（H0: mean <= 0）與非參數 95% 信賴區間。

    作法：將原始樣本減去樣本均值使其符合虛無假設中心為 0，放回重抽 n_boot 次，
    以 (count(boot_mean >= obs_mean) + 1) / (n_boot + 1) 計算右尾經驗 p 值（防零偏誤）。
    """
    xs = _clean_finite(values)
    n = len(xs)
    if n < 2:
        return {
            "n": n,
            "p_one_sided": None,
            "ci95_low_pct": None,
            "ci95_high_pct": None,
            "n_boot": 0,
        }
    obs_mean = sum(xs) / n
    rng = random.Random(seed)

    # 控管單次運算量，避免超大樣本拖慢建置（最多 2000 次；最小經驗 p 值下界為 1/(iters+1)）
    iters = max(200, min(int(n_boot), 2000))
    ge_cnt = 0
    boot_means: list[float] = []
    for _ in range(iters):
        # 單輪重抽同時取得 95% CI 與置中均值檢定：置中後重抽均值 = bm - obs_mean
        s = 0.0
        for _j in range(n):
            s += xs[rng.randrange(n)]
        bm = s / n
        boot_means.append(bm)
        if (bm - obs_mean) >= obs_mean:
            ge_cnt += 1

    p_boot = (ge_cnt + 1.0) / (iters + 1.0)
    ci_lo = quantile_r7(boot_means, 0.025)
    ci_hi = quantile_r7(boot_means, 0.975)
    return {
        "n": n,
        "p_one_sided": round(p_boot, 4),
        "ci95_low_pct": round(ci_lo, 2) if ci_lo is not None else None,
        "ci95_high_pct": round(ci_hi, 2) if ci_hi is not None else None,
        "n_boot": iters,
    }


def required_n_for_power_80(mean_val: float, std_val: float, alpha: float = 0.05) -> int | None:
    """以正態近似估算單尾檢定力 80%（alpha=0.05，z_alpha=1.6449、z_beta=0.8416）所需獨立期數。"""
    if not (math.isfinite(mean_val) and math.isfinite(std_val)) or std_val <= 0 or mean_val <= 0:
        return None
    z_a = 1.6448536 if alpha == 0.05 else 1.959964
    z_b = 0.8416212
    effect = mean_val / std_val
    if effect <= 1e-6:
        return None
    req = math.ceil(((z_a + z_b) / effect) ** 2)
    return int(min(req, 9999))


# ── 四、單一時序 Holdout 前後段衰減檢驗（5 道 fail-closed） ──────────────────

def temporal_holdout_check(
    period_returns: Sequence[float | int | None],
    *,
    min_train: int = 4,
    min_test: int = 4,
    split_ratio: float = 0.5,
) -> dict[str, Any]:
    """嚴格單一時序前後切分檢驗（禁止隨機打散、禁止拆開同一季度）。

    5 道 fail-closed 檢查：
    1. 總獨立期數 >= min_train + min_test；
    2. 前半段（樣本內 IS）與後半段（樣本外 OOS）各 >= 最小期數；
    3. 前半段平均報酬 > 0（否則原本就無正優勢可驗證）；
    4. 後半段平均報酬 > 0（方向一致，未在後段反轉虧損）；
    5. 樣本外留存率（OOS_mean / IS_mean）>= 0.50（衰減不超過 50%）。
    """
    xs = _clean_finite(period_returns)
    n = len(xs)
    min_total = max(2, int(min_train)) + max(2, int(min_test))
    if n < min_total:
        return {
            "status": "insufficient_data",
            "passed": False,
            "total_periods": n,
            "min_required_periods": min_total,
            "train_periods": 0,
            "test_periods": 0,
            "train_mean_pct": None,
            "test_mean_pct": None,
            "retention_ratio": None,
            "summary": f"獨立期數僅 {n} 期（至少需 {min_total} 期才做前後時序切分），暫不判定通過。",
        }

    split_idx = int(round(n * max(0.3, min(0.7, split_ratio))))
    split_idx = max(min_train, min(n - min_test, split_idx))
    train = xs[:split_idx]
    test = xs[split_idx:]
    tr_mean = sum(train) / len(train)
    te_mean = sum(test) / len(test)
    retention = (te_mean / tr_mean) if tr_mean > 0 else None

    if tr_mean <= 0:
        status = "fail"
        passed = False
        summary = f"前段 {len(train)} 期均報酬 {tr_mean:+.2f}% 已非正值，後段 {len(test)} 期 {te_mean:+.2f}%。"
    elif te_mean <= 0:
        status = "fail"
        passed = False
        summary = f"前段 {len(train)} 期均報酬 {tr_mean:+.2f}%，但後段 {len(test)} 期反轉為 {te_mean:+.2f}%（樣本外失效）。"
    elif retention is not None and retention < 0.5:
        status = "warn"
        passed = False
        summary = (
            f"後段 {len(test)} 期仍為正（{te_mean:+.2f}%），但較前段（{tr_mean:+.2f}%）"
            f"衰減逾半（留存率 {retention * 100:.0f}%）。"
        )
    else:
        status = "pass"
        passed = True
        summary = (
            f"前後時序皆為正（前段 {len(train)} 期 {tr_mean:+.2f}% → 後段 {len(test)} 期 {te_mean:+.2f}%，"
            f"留存率 {(retention or 0.0) * 100:.0f}%）。"
        )

    return {
        "status": status,
        "passed": passed,
        "total_periods": n,
        "min_required_periods": min_total,
        "train_periods": len(train),
        "test_periods": len(test),
        "train_mean_pct": round(tr_mean, 2),
        "test_mean_pct": round(te_mean, 2),
        "retention_ratio": round(retention, 3) if retention is not None else None,
        "summary": summary,
    }


# ── 五、精確 DP 連虧機率＋多重比較假陽性＋R7 蒙地卡羅路徑風險 ─────────────────

def exact_losing_streak_prob(loss_prob: float, n_periods: int, streak_len: int) -> float:
    """精確動態規劃計算在 n_periods 獨立期內，至少出現一次連續 streak_len 期虧損的機率。"""
    p = max(0.0, min(1.0, float(loss_prob)))
    n = int(n_periods)
    k = int(streak_len)
    if k <= 0:
        return 1.0
    if n < k or p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    # state[s] = 尚未觸發長度 k 連虧，且目前尾端連續虧損長度為 s（0 <= s < k）的機率
    state = [0.0] * k
    state[0] = 1.0
    q = 1.0 - p
    for _ in range(n):
        nxt = [0.0] * k
        # 本期未虧損 → 連虧歸零
        nxt[0] = sum(state) * q
        # 本期虧損 → 連虧 +1（達到 k 者離開未觸發集合）
        for s in range(k - 1):
            nxt[s + 1] = state[s] * p
        state = nxt
    never_hit = sum(state)
    return round(max(0.0, min(1.0, 1.0 - never_hit)), 4)


def multiple_testing_risk(k_strategies: int, alpha: float = 0.05) -> dict[str, Any]:
    """計算同時比較 K 組策略時，即使全無真實超額仍有至少 1 組呈現偽顯著的機率（FWER）。"""
    k = max(1, int(k_strategies))
    a = max(1e-6, min(0.5, float(alpha)))
    fwer = 1.0 - ((1.0 - a) ** k)
    bonf_exact = a / k
    return {
        "strategies_compared": k,
        "nominal_alpha": a,
        "family_wise_false_positive_pct": round(fwer * 100.0, 1),
        "bonferroni_alpha": round(bonf_exact, 4),
        "bonferroni_alpha_exact": bonf_exact,
        "note": (
            f"同時檢驗 {k} 組策略，於單次顯著水準 {a * 100:.0f}% 下，"
            f"全憑運氣至少出現 1 組假陽性的機率為 {fwer * 100:.1f}%（Bonferroni 校準門檻 p <= {bonf_exact:.4f}；"
            "注意 Bootstrap 最小解析下界為 1/(n_boot+1)）。"
        ),
    }


def monte_carlo_path_risk(
    period_returns_pct: Sequence[float | int | None],
    *,
    n_paths: int = 800,
    horizon_periods: int | None = None,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """固定 seed 放回抽樣蒙地卡羅路徑模擬，以 R7 分位數回傳期末報酬與最大回撤扇形。"""
    xs = _clean_finite(period_returns_pct)
    n = len(xs)
    if n < 2:
        return {
            "ready": False,
            "periods_simulated": 0,
            "n_paths": 0,
            "max_dd_p50_pct": None,
            "max_dd_p95_pct": None,
            "terminal_ret_p05_pct": None,
            "terminal_ret_p50_pct": None,
            "terminal_ret_p95_pct": None,
            "prob_3_loss_streak_pct": None,
        }
    steps = max(2, int(horizon_periods or n))
    iters = max(200, min(int(n_paths), 1500))
    rng = random.Random(seed)

    term_rets: list[float] = []
    max_dds: list[float] = []
    for _ in range(iters):
        eq = 1.0
        peak = 1.0
        worst_dd = 0.0
        for _s in range(steps):
            r = xs[rng.randrange(n)] / 100.0
            eq *= max(0.0, 1.0 + r)
            if eq > peak:
                peak = eq
            dd = (eq / peak - 1.0) * 100.0 if peak > 0 else -100.0
            if dd < worst_dd:
                worst_dd = dd
        term_rets.append((eq - 1.0) * 100.0)
        max_dds.append(worst_dd)

    loss_prob = sum(1 for x in xs if x < 0.0) / n
    streak3 = exact_losing_streak_prob(loss_prob, steps, 3)

    # max_dds 為負值（例如 -35.2%），P05 為最極端 5% 尾巴（95% 信心最差回撤）
    dd_p50 = quantile_r7(max_dds, 0.50)
    dd_worst95 = quantile_r7(max_dds, 0.05)
    tr_p05 = quantile_r7(term_rets, 0.05)
    tr_p50 = quantile_r7(term_rets, 0.50)
    tr_p95 = quantile_r7(term_rets, 0.95)
    return {
        "ready": True,
        "periods_simulated": steps,
        "n_paths": iters,
        "loss_period_rate_pct": round(loss_prob * 100.0, 1),
        "prob_3_loss_streak_pct": round(streak3 * 100.0, 1),
        "max_dd_p50_pct": round(dd_p50, 2) if dd_p50 is not None else None,
        "max_dd_p95_pct": round(dd_worst95, 2) if dd_worst95 is not None else None,
        "terminal_ret_p05_pct": round(tr_p05, 2) if tr_p05 is not None else None,
        "terminal_ret_p50_pct": round(tr_p50, 2) if tr_p50 is not None else None,
        "terminal_ret_p95_pct": round(tr_p95, 2) if tr_p95 is not None else None,
    }


# ── 六、整合檢定與負期望零粉飾警示（Repo 1 + Repo 2 合體） ───────────────────

def evaluate_return_series(
    period_returns_pct: Sequence[float | int | None],
    *,
    annualize_per_year: float = 4.0,
    n_boot: int = 1500,
    n_paths: int = 800,
    seed: int = DEFAULT_SEED,
    k_strategies: int = 1,
) -> dict[str, Any]:
    """對非重疊期間報酬序列（百分比，例如 +5.2 代表 +5.2%）執行完整防自欺統計檢驗。"""
    xs = _clean_finite(period_returns_pct)
    n = len(xs)
    if n < 2:
        return {
            "n_periods": n,
            "mean_pct": round(xs[0], 2) if n == 1 else None,
            "std_pct": None,
            "t_stat": None,
            "p_t_one_sided": None,
            "p_t_two_sided": None,
            "p_boot_one_sided": None,
            "ci95_low_pct": None,
            "ci95_high_pct": None,
            "sharpe_annualized": None,
            "required_n_power80": None,
            "power_sufficient": False,
            "significant_05": False,
            "significant_bonferroni": False,
            "holdout": temporal_holdout_check(xs),
            "monte_carlo": monte_carlo_path_risk(xs, n_paths=n_paths, seed=seed),
            "multiple_testing": multiple_testing_risk(k_strategies),
            "verdict_level": "insufficient_data",
            "verdict_note": f"獨立期數僅 {n} 期，無法進行有效統計檢定。",
        }

    mean_v = sum(xs) / n
    var_v = sum((x - mean_v) ** 2 for x in xs) / (n - 1)
    std_v = math.sqrt(max(0.0, var_v))
    mt = multiple_testing_risk(k_strategies)
    holdout = temporal_holdout_check(xs)
    mc = monte_carlo_path_risk(xs, n_paths=n_paths, seed=seed)

    # 退化樣本保護（P2 修補）：所有期報酬完全相同導致標準差為 0 時，不得輸出 t=99 偽顯著
    if std_v <= 1e-12:
        return {
            "n_periods": n,
            "mean_pct": round(mean_v, 2),
            "std_pct": 0.0,
            "t_stat": None,
            "p_t_one_sided": None,
            "p_t_two_sided": None,
            "p_boot_one_sided": None,
            "ci95_low_pct": round(mean_v, 2),
            "ci95_high_pct": round(mean_v, 2),
            "sharpe_annualized": None,
            "required_n_power80": None,
            "power_sufficient": False,
            "significant_05": False,
            "significant_bonferroni": False,
            "holdout": holdout,
            "monte_carlo": mc,
            "multiple_testing": mt,
            "verdict_level": "degenerate_zero_variance",
            "verdict_note": f"全部 {n} 期報酬皆完全相同（{mean_v:+.2f}%，標準差為 0），屬退化常數樣本，無法進行 t 檢定顯著性判讀。",
        }

    se = std_v / math.sqrt(n)
    t_stat = mean_v / se
    df = n - 1
    p_t1 = student_t_one_sided_p(t_stat, df)
    p_t2 = student_t_two_sided_p(t_stat, df)
    boot = centered_bootstrap_test(xs, n_boot=n_boot, seed=seed)
    p_b1 = boot["p_one_sided"]
    sharpe = (mean_v / std_v) * math.sqrt(max(0.1, float(annualize_per_year)))
    req_n = required_n_for_power_80(mean_v, std_v)
    power_ok = bool(req_n is not None and n >= req_n)

    bonf_a = float(mt.get("bonferroni_alpha_exact") or mt["bonferroni_alpha"])
    p_eff = max(p_t1, p_b1) if p_b1 is not None else p_t1
    sig_05 = bool(mean_v > 0 and p_eff < 0.05)
    sig_bonf = bool(mean_v > 0 and p_eff < bonf_a)

    if mean_v <= 0:
        level = "negative_or_zero"
        note = f"非重疊期間均值為 {mean_v:+.2f}%（<= 0%），無統計正向優勢。"
    elif sig_bonf and holdout["status"] == "pass":
        level = "robust"
        note = f"通過多重比較校準顯著（p={p_eff:.4f} < {bonf_a:.4f}）且前後時序留存一致。"
    elif sig_05:
        level = "marginal"
        note = (
            f"單次檢定達 5% 顯著（p={p_eff:.4f}），但尚未同時通過多重比較校準（<{bonf_a:.4f}）"
            f"或前後時序切分（{holdout['status']}），請謹慎視為觀察訊號。"
        )
    else:
        level = "not_significant"
        req_txt = f"（達 80% 檢定力約需 {req_n} 獨立期，現有 {n} 期）" if req_n else ""
        note = f"均值 {mean_v:+.2f}% 未達 5% 統計顯著（t檢定 p={p_t1:.3f}、Bootstrap p={p_b1}）{req_txt}，尚不足以排除運氣。"

    return {
        "n_periods": n,
        "mean_pct": round(mean_v, 2),
        "std_pct": round(std_v, 2),
        "t_stat": round(t_stat, 3),
        "p_t_one_sided": round(p_t1, 4),
        "p_t_two_sided": round(p_t2, 4),
        "p_boot_one_sided": p_b1,
        "ci95_low_pct": boot["ci95_low_pct"],
        "ci95_high_pct": boot["ci95_high_pct"],
        "sharpe_annualized": round(sharpe, 2) if sharpe is not None else None,
        "required_n_power80": req_n,
        "power_sufficient": power_ok,
        "significant_05": sig_05,
        "significant_bonferroni": sig_bonf,
        "holdout": holdout,
        "monte_carlo": mc,
        "multiple_testing": mt,
        "verdict_level": level,
        "verdict_note": note,
    }


def build_negative_expectancy_alert(
    net_returns_pct: Sequence[float | int | None],
    *,
    excess_vs_0050_pct: Sequence[float | int | None] | None = None,
    label: str = "本策略",
    min_periods: int = 4,
    is_net: bool = True,
    benchmark_label: str = "含息 0050",
) -> dict[str, Any] | None:
    """零粉飾負期望／弱於基準客觀警示（借鏡 jev-trading-command-center 反討好原則）。

    - 報酬均值 <= 0%（且樣本 >= min_periods）→ severity = "danger"
    - 相對指定基準超額均值 <= 0%（且樣本 >= min_periods）→ severity = "warn"
    - 皆為正且樣本充足 → 回傳 None
    """
    net = _clean_finite(net_returns_pct)
    ex = _clean_finite(excess_vs_0050_pct or [])
    if len(net) < min_periods and len(ex) < min_periods:
        return None
    net_mean = (sum(net) / len(net)) if net else None
    ex_mean = (sum(ex) / len(ex)) if ex else None
    win_rate = (sum(1 for x in net if x > 0) / len(net) * 100.0) if net else None
    cost_tag = "扣費後" if is_net else "未扣費（毛報酬）"

    if net_mean is not None and len(net) >= min_periods and net_mean <= 0.0:
        return {
            "severity": "danger",
            "code": "negative_net_expectancy",
            "title": f"【實測負期望警示】{label} {cost_tag}非重疊均報酬為 {net_mean:+.2f}%",
            "detail": (
                f"統計 {len(net)} 個非重疊期之{cost_tag}均值為 {net_mean:+.2f}%（勝率 {win_rate:.1f}%），"
                "歷史實測期望值未大於零；請客觀檢視交易成本耗損與規則失效風險，切勿因單期表現忽略整體負期望。"
            ),
            "periods": len(net),
            "net_mean_pct": round(net_mean, 2),
            "excess_0050_mean_pct": round(ex_mean, 2) if ex_mean is not None else None,
        }
    if ex_mean is not None and len(ex) >= min_periods and ex_mean <= 0.0:
        mean_seg = f"{cost_tag}均值 {net_mean:+.2f}%，" if net_mean is not None else ""
        return {
            "severity": "warn",
            "code": "lagging_benchmark",
            "title": f"【跑輸{benchmark_label}警示】{label} {cost_tag}相對{benchmark_label}均超額為 {ex_mean:+.2f} 點",
            "detail": (
                f"統計 {len(ex)} 個非重疊期，{mean_seg}同期相對{benchmark_label}平均超額為 {ex_mean:+.2f} 個百分點；"
                "策略承擔選股波動後並未超越大盤基準，僅供研究對照。"
            ),
            "periods": len(ex),
            "net_mean_pct": round(net_mean, 2) if net_mean is not None else None,
            "excess_0050_mean_pct": round(ex_mean, 2),
        }
    return None


# ── 七、固定部位前向報酬置換檢定（MCPT）與 2D 參數高原邊界檢查 ──────────────────
# Clean-room 純標準庫實作（概念參考 Blave-TW/blave-agent Apache-2.0，零外部套件依賴）。

def _lag1_autocorrelation(xs: Sequence[float]) -> float | None:
    """純標準庫計算序列一階自相關係數 r_1（偵測波動叢聚與時間序列相依性）。"""
    n = len(xs)
    if n < 4:
        return None
    x0 = xs[:-1]
    x1 = xs[1:]
    m0 = sum(x0) / len(x0)
    m1 = sum(x1) / len(x1)
    cov = sum((a - m0) * (b - m1) for a, b in zip(x0, x1))
    v0 = sum((a - m0) ** 2 for a in x0)
    v1 = sum((b - m1) ** 2 for b in x1)
    denom = math.sqrt(v0 * v1)
    if denom <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, cov / denom))


def mcpt_return_permutation(
    forward_returns_pct: Sequence[float | int],
    positions: Sequence[float | int],
    *,
    one_way_fee_pct: float | None = None,
    initial_position: float = 0.0,
    allow_zero_fee: bool = False,
    annualize_per_year: float = 252.0,
    metric: str = "sharpe",
    block_size: int = 1,
    n_perm: int = 1000,
    alpha: float = 0.05,
    min_periods: int = 10,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """固定部位、打亂前向報酬之蒙地卡羅置換檢定（Monte Carlo Permutation Test）。

    核心數理防呆：
    1. 固定部位序列 positions、僅置換前向報酬序列 forward_returns_pct：
       若直接打亂部位序列，會人為製造大量假換手，導致隨機組手續費拖累暴增數十倍並產生假陽性；
       固定部位可確保每次隨機置換皆承受與原策略完全相同的真實換手率與費率耗損。
    2. 強制真實費率：one_way_fee_pct 預設不得為 None 或 0（除非顯式指定 allow_zero_fee=True）。
    3. 嚴格限縮於「單一策略淨值／大盤擇時／單一標的事件時間序列」，嚴禁傳入跨股橫斷面二維矩陣獨立打亂。
    4. 支援 block_size > 1 區塊置換（保留短期自相關與波動叢聚），並自動偵測一階自相關提出警訊。
    """
    if (
        one_way_fee_pct is None
        or isinstance(one_way_fee_pct, bool)
        or not math.isfinite(float(one_way_fee_pct))
        or float(one_way_fee_pct) < 0.0
    ):
        raise ValueError("MCPT 必須傳入非負之真實單邊費率百分比 one_way_fee_pct（禁止 None 或負值）。")
    fee = float(one_way_fee_pct)
    if fee == 0.0 and not allow_zero_fee:
        raise ValueError(
            "MCPT 預設禁止以 0 費率檢驗以免虛增顯著性；請傳入真實單邊費率百分比（如 0.15 代表 0.15%），"
            "或顯式設定 allow_zero_fee=True。"
        )
    if isinstance(initial_position, bool) or not math.isfinite(float(initial_position)):
        raise ValueError("initial_position 必須為有限數值。")
    init_pos = float(initial_position)

    if isinstance(forward_returns_pct, (str, bytes)) or isinstance(positions, (str, bytes)):
        raise ValueError("forward_returns_pct 與 positions 必須為一維數值序列。")

    raw_r = list(forward_returns_pct)
    raw_p = list(positions)
    for seq_name, seq in (("forward_returns_pct", raw_r), ("positions", raw_p)):
        for item in seq:
            if isinstance(item, (list, tuple, dict, set)):
                raise ValueError(
                    f"{seq_name} 含多維結構：mcpt_return_permutation 僅限單一策略或擇時時間序列，"
                    "嚴禁將跨股橫斷面報酬獨立打亂。"
                )
    if len(raw_r) != len(raw_p):
        raise ValueError(f"forward_returns_pct（{len(raw_r)}）與 positions（{len(raw_p)}）長度不一致。")

    rets: list[float] = []
    pos: list[float] = []
    for idx, (rv, pv) in enumerate(zip(raw_r, raw_p)):
        if rv is None or pv is None or isinstance(rv, bool) or isinstance(pv, bool):
            raise ValueError(f"索引 {idx} 出現空值或布林值；為防部位與前向報酬錯位，請先對齊有效序列。")
        fr = float(rv)
        fp = float(pv)
        if not (math.isfinite(fr) and math.isfinite(fp)):
            raise ValueError(f"索引 {idx} 出現非有限數值（NaN/Inf）。")
        rets.append(fr)
        pos.append(fp)

    n = len(rets)
    min_req = max(4, int(min_periods))
    metric_key = str(metric or "sharpe").lower()
    if metric_key not in ("sharpe", "mean", "cum_log"):
        raise ValueError(f"不支援的 metric：{metric!r}（僅支援 'sharpe'、'mean'、'cum_log'）。")

    if n < min_req:
        return {
            "status": "insufficient_data",
            "passed": False,
            "n_periods": n,
            "min_required_periods": min_req,
            "n_perm": 0,
            "block_size": max(1, int(block_size)),
            "metric": metric_key,
            "p_value": None,
            "actual_metric": None,
            "actual_sharpe": None,
            "actual_mean_pct": None,
            "perm_sharpe_p50": None,
            "perm_sharpe_p95": None,
            "one_way_fee_pct": round(fee, 4),
            "total_turnover": None,
            "total_fee_drag_pct": None,
            "lag1_autocorr": None,
            "warnings": [],
            "scope_guard": "single_series_only_no_cross_sectional_shuffle",
            "summary": f"時間序列僅 {n} 期（至少需 {min_req} 期才執行置換檢定），暫不判定通過。",
        }

    # 預先計算固定部位之每期換手與成本拖累（所有隨機置換完全共用此真實成本）
    cost_drags: list[float] = []
    turnovers: list[float] = []
    prev_p = init_pos
    for p in pos:
        turn = abs(p - prev_p)
        turnovers.append(turn)
        cost_drags.append(turn * fee)
        prev_p = p
    total_turn = sum(turnovers)
    total_fee_drag = sum(cost_drags)

    ann_sqrt = math.sqrt(max(0.1, float(annualize_per_year)))

    def _sharpe_of(net_seq: list[float]) -> float:
        m = sum(net_seq) / n
        var = sum((x - m) ** 2 for x in net_seq) / (n - 1)
        sd = math.sqrt(max(0.0, var))
        if sd <= 1e-12:
            return 0.0
        return (m / sd) * ann_sqrt

    def _metric_of(net_seq: list[float]) -> float:
        if metric_key == "mean":
            return sum(net_seq) / n
        if metric_key == "cum_log":
            return sum(math.log(max(1e-9, 1.0 + x / 100.0)) for x in net_seq)
        return _sharpe_of(net_seq)

    actual_net = [pos[i] * rets[i] - cost_drags[i] for i in range(n)]
    actual_mean = sum(actual_net) / n
    actual_sharpe = _sharpe_of(actual_net)
    actual_stat = _metric_of(actual_net)
    lag1_ac = _lag1_autocorrelation(rets)

    # 常數部位退化防呆：若部位全程無變化（如全 0 空手或全程 1.0 固定長抱），
    # 排列報酬序列不會改變總和與標準差，無「擇時配置能力」可檢定，必須直接回傳 p=1.0 防浮點誤差假顯著。
    pos_mean = sum(pos) / n
    pos_std = math.sqrt(max(0.0, sum((p - pos_mean) ** 2 for p in pos) / (n - 1)))
    if all(abs(p) <= 1e-12 for p in pos) or pos_std <= 1e-12:
        return {
            "status": "degenerate_constant_position",
            "passed": False,
            "n_periods": n,
            "min_required_periods": min_req,
            "n_perm": 0,
            "block_size": max(1, int(block_size)),
            "metric": metric_key,
            "p_value": 1.0,
            "actual_metric": round(actual_stat, 4),
            "actual_sharpe": round(actual_sharpe, 3),
            "actual_mean_pct": round(actual_mean, 4),
            "perm_sharpe_p50": round(actual_sharpe, 3),
            "perm_sharpe_p95": round(actual_sharpe, 3),
            "one_way_fee_pct": round(fee, 4),
            "total_turnover": round(total_turn, 4),
            "total_fee_drag_pct": round(total_fee_drag, 4),
            "lag1_autocorr": round(lag1_ac, 3) if lag1_ac is not None else None,
            "warnings": ["部位序列全程無變化（常數持倉或全程空倉），置換報酬不改變均值與標準差，請改用 evaluate_return_series 檢定。"],
            "scope_guard": "single_series_only_no_cross_sectional_shuffle",
            "summary": "部位序列為常數（無擇時切換訊號），MCPT 退化為 p=1.0 不判定擇時顯著。",
        }

    warnings: list[str] = []
    req_bsize = max(1, int(block_size))
    eff_bsize = min(req_bsize, max(1, n // 3)) if req_bsize > 1 else 1
    if req_bsize > 1 and eff_bsize != req_bsize:
        warnings.append(f"樣本僅 {n} 期，block_size 由 {req_bsize} 自動調降為 {eff_bsize} 以確保至少 3 個可置換區塊。")
    if lag1_ac is not None and abs(lag1_ac) >= 0.20 and eff_bsize == 1:
        warnings.append(
            f"前向報酬一階自相關達 {lag1_ac:+.2f}（>= 0.20），逐點獨立置換可能低估波動叢聚影響；建議搭配 block_size >= 3 複驗。"
        )

    iters = max(200, min(int(n_perm), 5000))
    a_thr = max(1e-4, min(0.5, float(alpha)))
    rng = random.Random(seed)
    blocks = [rets[i : i + eff_bsize] for i in range(0, n, eff_bsize)] if eff_bsize > 1 else []

    ge_cnt = 0
    perm_sharpes: list[float] = []
    for _ in range(iters):
        if eff_bsize == 1:
            perm_r = list(rets)
            rng.shuffle(perm_r)
        else:
            b_order = list(range(len(blocks)))
            rng.shuffle(b_order)
            perm_r = [x for bi in b_order for x in blocks[bi]]
        perm_net = [pos[i] * perm_r[i] - cost_drags[i] for i in range(n)]
        p_stat = _metric_of(perm_net)
        p_sh = _sharpe_of(perm_net) if metric_key != "sharpe" else p_stat
        perm_sharpes.append(p_sh)
        if p_stat >= actual_stat - 1e-12:
            ge_cnt += 1

    p_val = (ge_cnt + 1.0) / (iters + 1.0)
    sh_p50 = quantile_r7(perm_sharpes, 0.50)
    sh_p95 = quantile_r7(perm_sharpes, 0.95)

    if actual_mean <= 0.0:
        status = "negative_or_zero"
        passed = False
        summary = (
            f"扣費後每期均報酬 {actual_mean:+.3f}%（總費率拖累 {total_fee_drag:.2f}%）未大於零，"
            f"MCPT p={p_val:.4f}，無正向擇時優勢。"
        )
    elif p_val < a_thr:
        status = "pass"
        passed = True
        summary = (
            f"固定部位置換 {iters} 次檢定通過（實際年化夏普 {actual_sharpe:.2f} vs 隨機 P95 {sh_p95:.2f}，"
            f"p={p_val:.4f} < {a_thr:.2f}，已扣總費率 {total_fee_drag:.2f}%）。"
        )
    else:
        status = "not_significant"
        passed = False
        summary = (
            f"固定部位置換 {iters} 次未達顯著（實際年化夏普 {actual_sharpe:.2f} vs 隨機中位 {sh_p50:.2f}／P95 {sh_p95:.2f}，"
            f"p={p_val:.4f} >= {a_thr:.2f}），尚無法排除隨機巧合。"
        )

    return {
        "status": status,
        "passed": passed,
        "n_periods": n,
        "min_required_periods": min_req,
        "n_perm": iters,
        "block_size": eff_bsize,
        "metric": metric_key,
        "p_value": round(p_val, 4),
        "actual_metric": round(actual_stat, 4),
        "actual_sharpe": round(actual_sharpe, 3),
        "actual_mean_pct": round(actual_mean, 4),
        "perm_sharpe_p50": round(sh_p50, 3) if sh_p50 is not None else None,
        "perm_sharpe_p95": round(sh_p95, 3) if sh_p95 is not None else None,
        "one_way_fee_pct": round(fee, 4),
        "total_turnover": round(total_turn, 4),
        "total_fee_drag_pct": round(total_fee_drag, 4),
        "lag1_autocorr": round(lag1_ac, 3) if lag1_ac is not None else None,
        "warnings": warnings,
        "scope_guard": "single_series_only_no_cross_sectional_shuffle",
        "summary": summary,
    }


def evaluate_param_plateau_2d(
    grid_scores: Sequence[Sequence[float | int | None]],
    *,
    row_values: Sequence[float | int | str],
    col_values: Sequence[float | int | str],
    row_name: str = "param_row",
    col_name: str = "param_col",
    min_valid_neighbors: int = 5,
    spike_drop_ratio: float = 0.50,
) -> dict[str, Any]:
    """2D 參數高原（3x3 鄰域均值）選參與網格邊界觸邊警告檢驗（防單點尖峰過擬合與截斷邊界）。

    判定規則（fail-closed）：
    1. 網格長寬皆須 >= 3（否則不存在內部格點，無法區分穩健高原與截斷邊界）。
    2. 不以單格最高分選參，改取「3x3 視窗鄰域均值」最高之有效格點為高原中心（plateau_center）。
    3. 若高原中心落在四邊或四角（on_edge=True），回傳 status='on_edge_warning'（passed=False）並列出外擴方向。
    4. 若高原中心周圍鄰居均值較中心原始分數驟降（低於 spike_drop_ratio），回傳 status='isolated_spike_warning'（passed=False）。
    """
    r_vals = list(row_values)
    c_vals = list(col_values)
    n_rows = len(grid_scores)
    n_cols = len(c_vals)
    if n_rows != len(r_vals):
        raise ValueError(f"grid_scores 列數（{n_rows}）與 row_values 長度（{len(r_vals)}）不一致。")
    for r_idx, row in enumerate(grid_scores):
        if len(row) != n_cols:
            raise ValueError(f"grid_scores 第 {r_idx} 列長度（{len(row)}）與 col_values 長度（{n_cols}）不一致。")

    if n_rows < 3 or n_cols < 3:
        return {
            "status": "grid_too_small",
            "passed": False,
            "on_edge": True,
            "shape": [n_rows, n_cols],
            "plateau_center": None,
            "raw_peak": None,
            "isolated_spike_detected": False,
            "boundary_axes": [],
            "expand_directions": [],
            "summary": f"參數網格尺寸僅 {n_rows}x{n_cols}（每軸至少需 3 格才具備內部高原格點），無法驗證高原穩健度。",
        }

    clean_grid: list[list[float | None]] = []
    raw_best: tuple[float, int, int] | None = None
    for r in range(n_rows):
        crow: list[float | None] = []
        for c in range(n_cols):
            v = grid_scores[r][c]
            if v is None or isinstance(v, bool):
                crow.append(None)
                continue
            fv = float(v)
            if not math.isfinite(fv):
                crow.append(None)
                continue
            crow.append(fv)
            if raw_best is None or fv > raw_best[0]:
                raw_best = (fv, r, c)
        clean_grid.append(crow)

    if raw_best is None:
        return {
            "status": "no_valid_cells",
            "passed": False,
            "on_edge": False,
            "shape": [n_rows, n_cols],
            "plateau_center": None,
            "raw_peak": None,
            "isolated_spike_detected": False,
            "boundary_axes": [],
            "expand_directions": [],
            "summary": "參數網格內無任何有效數值格點。",
        }

    def _window_stats(cr: int, cc: int) -> tuple[int, list[float], list[float]]:
        possible = 0
        nb: list[float] = []
        ring: list[float] = []
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                nr, nc = cr + dr, cc + dc
                if 0 <= nr < n_rows and 0 <= nc < n_cols:
                    possible += 1
                    val = clean_grid[nr][nc]
                    if val is not None:
                        nb.append(val)
                        if not (dr == 0 and dc == 0):
                            ring.append(val)
        return possible, nb, ring

    mid_r = (n_rows - 1) / 2.0
    mid_c = (n_cols - 1) / 2.0
    min_nb_cfg = max(2, int(min_valid_neighbors))
    drop_ratio = max(0.0, min(0.95, float(spike_drop_ratio)))

    best_key: tuple[float, float, float] | None = None
    best_coord: tuple[int, int] | None = None
    best_nb_mean: float = 0.0
    best_ring_mean: float | None = None
    best_valid_cnt: int = 0
    nb_grid: list[list[float | None]] = [[None] * n_cols for _ in range(n_rows)]

    for r in range(n_rows):
        for c in range(n_cols):
            center_v = clean_grid[r][c]
            if center_v is None:
                continue
            possible_cnt, nb_vals, ring_vals = _window_stats(r, c)
            # 角落理論最多 4 格、邊緣最多 6 格、內部最多 9 格：以 min(possible_cnt, min_nb_cfg) 避免漏檢角落高原觸邊警告
            req_cnt = min(possible_cnt, min_nb_cfg)
            if len(nb_vals) < req_cnt or not ring_vals:
                continue
            nb_m = sum(nb_vals) / len(nb_vals)
            nb_grid[r][c] = round(nb_m, 4)
            # 防止邊角小視窗（2x2 或 2x3）憑藉鄰近單一尖峰拉高均值而誤選低分山腳格：
            # 正值高原中心自身分數至少須達其鄰域均值之 70%（全域最大正數格恆滿足 M >= nb_m >= 0.7*nb_m，保證非空）
            if nb_m > 0.0 and center_v < nb_m * 0.70:
                continue
            dist_center = abs(r - mid_r) + abs(c - mid_c)
            cand_key = (round(nb_m, 9), round(center_v, 9), -dist_center)
            if best_key is None or cand_key > best_key:
                best_key = cand_key
                best_coord = (r, c)
                best_nb_mean = nb_m
                best_ring_mean = sum(ring_vals) / len(ring_vals)
                best_valid_cnt = len(nb_vals)

    raw_score, raw_r, raw_c = raw_best
    _, _, raw_ring = _window_stats(raw_r, raw_c)
    raw_ring_mean = (sum(raw_ring) / len(raw_ring)) if raw_ring else None
    raw_peak_info = {
        "row_index": raw_r,
        "col_index": raw_c,
        "row_value": r_vals[raw_r],
        "col_value": c_vals[raw_c],
        "raw_score": round(raw_score, 4),
        "ring_mean": round(raw_ring_mean, 4) if raw_ring_mean is not None else None,
    }

    if best_coord is None:
        return {
            "status": "insufficient_neighbors",
            "passed": False,
            "on_edge": False,
            "shape": [n_rows, n_cols],
            "plateau_center": None,
            "raw_peak": raw_peak_info,
            "isolated_spike_detected": True,
            "boundary_axes": [],
            "expand_directions": [],
            "neighborhood_grid": nb_grid,
            "summary": "有效格點過於稀疏，無任何格點滿足 3x3 鄰域最小有效格數門檻。",
        }

    pr, pc = best_coord
    p_raw = float(clean_grid[pr][pc] or 0.0)
    boundary_axes: list[str] = []
    expand_dirs: list[str] = []
    if pr == 0:
        boundary_axes.append(f"{row_name}_min")
        expand_dirs.append(f"{row_name} 往小於 {r_vals[0]} 方向外擴")
    if pr == n_rows - 1:
        boundary_axes.append(f"{row_name}_max")
        expand_dirs.append(f"{row_name} 往大於 {r_vals[-1]} 方向外擴")
    if pc == 0:
        boundary_axes.append(f"{col_name}_min")
        expand_dirs.append(f"{col_name} 往小於 {c_vals[0]} 方向外擴")
    if pc == n_cols - 1:
        boundary_axes.append(f"{col_name}_max")
        expand_dirs.append(f"{col_name} 往大於 {c_vals[-1]} 方向外擴")
    on_edge = len(boundary_axes) > 0

    raw_is_spike = bool(
        raw_score > 0.0
        and raw_ring_mean is not None
        and raw_ring_mean < raw_score * drop_ratio
    )
    center_is_spike = bool(
        p_raw > 0.0
        and (best_ring_mean is None or best_ring_mean <= 0.0 or best_ring_mean < p_raw * drop_ratio)
    )
    spike_detected = raw_is_spike or center_is_spike

    center_info = {
        "row_index": pr,
        "col_index": pc,
        "row_value": r_vals[pr],
        "col_value": c_vals[pc],
        "raw_score": round(p_raw, 4),
        "neighborhood_mean": round(best_nb_mean, 4),
        "ring_mean": round(best_ring_mean, 4) if best_ring_mean is not None else None,
        "valid_window_cells": best_valid_cnt,
    }

    if best_nb_mean <= 0.0 or p_raw <= 0.0:
        status = "non_positive_plateau"
        passed = False
        summary = (
            f"最佳 3x3 鄰域均值為 {best_nb_mean:+.3f}（中心格 {row_name}={r_vals[pr]}, {col_name}={c_vals[pc]} "
            f"原始值 {p_raw:+.3f}），未形成正報酬高原。"
        )
    elif on_edge:
        status = "on_edge_warning"
        passed = False
        summary = (
            f"【參數觸邊警告】最佳 3x3 高原中心（{row_name}={r_vals[pr]}, {col_name}={c_vals[pc]}，"
            f"鄰域均值 {best_nb_mean:.3f}）落在掃描網格邊界（{'、'.join(boundary_axes)}），"
            f"尚未看到完整高原全貌；建議{'、'.join(expand_dirs)}後重掃，勿直接採用截斷邊界值。"
        )
    elif center_is_spike:
        status = "isolated_spike_warning"
        passed = False
        summary = (
            f"【孤立尖峰警告】中心格（{row_name}={r_vals[pr]}, {col_name}={c_vals[pc]}）原始值 {p_raw:.3f}，"
            f"但周圍鄰格均值驟降至 {(best_ring_mean or 0.0):.3f}（低於 {drop_ratio * 100:.0f}% 門檻），具過擬合風險。"
        )
    else:
        status = "interior_plateau"
        passed = True
        relocated = ""
        if (pr, pc) != (raw_r, raw_c):
            relocated = (
                f"（已避開單點最高分 {row_name}={r_vals[raw_r]}/{col_name}={c_vals[raw_c]} 之 {raw_score:.3f}，"
                "改取鄰域更穩健之高原中心）"
            )
        summary = (
            f"通過 2D 參數高原檢驗：高原中心（{row_name}={r_vals[pr]}, {col_name}={c_vals[pc]}）"
            f"位於網格內部，3x3 鄰域均值 {best_nb_mean:.3f}（中心 {p_raw:.3f}、周圍鄰格 {best_ring_mean:.3f}）{relocated}。"
        )

    return {
        "status": status,
        "passed": passed,
        "on_edge": on_edge,
        "shape": [n_rows, n_cols],
        "plateau_center": center_info,
        "raw_peak": raw_peak_info,
        "isolated_spike_detected": spike_detected,
        "boundary_axes": boundary_axes,
        "expand_directions": expand_dirs,
        "neighborhood_grid": nb_grid,
        "summary": summary,
    }


# ── 滾動重選參數之樣本外效率（Walk-Forward Efficiency） ───────────────────────
#
# 借鏡 Blave-TW/blave-agent（Apache-2.0）lib/walk_forward.py 之三個設計思路（純標準庫自行重寫，未複製程式碼）：
# 1. 每個訓練窗以「3x3 鄰域平均」挑參數，但效率分母報告「該格本身」的樣本內 Sharpe，避免效率被算得過於樂觀；
# 2. 換參數的接縫不強制歸零部位，換手成本由計價自然計入（部位模式）；
# 3. 樣本內 Sharpe 低於門檻即不計算效率，避免弱分母把診斷反轉。
# 另補上 Blave 缺少的兩道關卡：樣本外交易筆數下限（Blave 實跑 8 筆仍報效率 0.59），
# 以及把研究者的累計試驗次數接上 multiple_testing_risk（Bonferroni）判定樣本外顯著性。


def _annualized_sharpe(xs: Sequence[float], ann_sqrt: float) -> float | None:
    n = len(xs)
    if n < 2:
        return None
    m = sum(xs) / n
    var = sum((x - m) ** 2 for x in xs) / (n - 1)
    sd = math.sqrt(max(0.0, var))
    if sd <= 1e-12:
        # 全程零報酬（如從不進場的參數格）視為 Sharpe 0 參與選參；非零常數報酬則無法定義
        return 0.0 if abs(m) <= 1e-12 else None
    return (m / sd) * ann_sqrt


def _select_by_neighborhood(
    scores: list[list[float | None]],
    min_valid_neighbors: int,
) -> tuple[int, int, float, bool] | None:
    """以截斷 3x3 視窗鄰域均值挑選格點；回傳 (row, col, 鄰域均值, 是否觸邊)。

    規則與 evaluate_param_plateau_2d 一致：正值鄰域時中心格自身至少須達鄰域均值 70%，
    同分依序比中心分數、離網格中心距離。1 列或 1 欄網格自然退化為 1x3 視窗。
    """
    n_rows = len(scores)
    n_cols = len(scores[0]) if n_rows else 0
    mid_r = (n_rows - 1) / 2.0
    mid_c = (n_cols - 1) / 2.0
    best_key: tuple[float, float, float] | None = None
    best: tuple[int, int, float, bool] | None = None
    for r in range(n_rows):
        for c in range(n_cols):
            center_v = scores[r][c]
            if center_v is None:
                continue
            possible = 0
            nb: list[float] = []
            for dr in (-1, 0, 1):
                for dc in (-1, 0, 1):
                    nr, nc = r + dr, c + dc
                    if 0 <= nr < n_rows and 0 <= nc < n_cols:
                        possible += 1
                        v = scores[nr][nc]
                        if v is not None:
                            nb.append(v)
            if len(nb) < min(possible, max(1, min_valid_neighbors)):
                continue
            nb_m = sum(nb) / len(nb)
            if nb_m > 0.0 and center_v < nb_m * 0.70:
                continue
            key = (round(nb_m, 9), round(center_v, 9), -(abs(r - mid_r) + abs(c - mid_c)))
            if best_key is None or key > best_key:
                best_key = key
                on_edge = (n_rows >= 3 and r in (0, n_rows - 1)) or (n_cols >= 3 and c in (0, n_cols - 1))
                best = (r, c, nb_m, on_edge)
    return best


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _as_cell_grid(grid: Any, name: str) -> list[list[list[float]]]:
    """把 1D（格點序列清單）或 2D（列 x 欄）參數網格正規化成 2D，並驗證每格為有限數值序列。"""
    if isinstance(grid, (str, bytes)) or not isinstance(grid, Sequence) or len(grid) == 0:
        raise ValueError(f"{name} 必須為非空的參數網格（1D 格點清單或 2D 列 x 欄）。")
    first = grid[0]
    if isinstance(first, Sequence) and len(first) > 0 and not _is_number(first[0]):
        rows = [list(row) for row in grid]  # 2D：grid[r][c] 為一條序列
    else:
        rows = [list(grid)]  # 1D：grid[i] 為一條序列
    n_cols = len(rows[0])
    out: list[list[list[float]]] = []
    for r_idx, row in enumerate(rows):
        if len(row) != n_cols or n_cols == 0:
            raise ValueError(f"{name} 第 {r_idx} 列格數與第 0 列（{n_cols}）不一致或為空。")
        orow: list[list[float]] = []
        for c_idx, cell in enumerate(row):
            if isinstance(cell, (str, bytes)) or not isinstance(cell, Sequence):
                raise TypeError(f"{name}[{r_idx}][{c_idx}] 必須為數值序列。")
            seq: list[float] = []
            for t, v in enumerate(cell):
                if not _is_number(v):
                    raise ValueError(f"{name}[{r_idx}][{c_idx}] 索引 {t} 為空值或非數值；請先對齊有效序列。")
                fv = float(v)
                if not math.isfinite(fv):
                    raise ValueError(f"{name}[{r_idx}][{c_idx}] 索引 {t} 為非有限數值（NaN/Inf）。")
                seq.append(fv)
            orow.append(seq)
        out.append(orow)
    return out


def walk_forward_efficiency(
    *,
    n_trials: int,
    train_periods: int,
    test_periods: int,
    forward_returns_pct: Sequence[float | int] | None = None,
    param_positions: Any = None,
    one_way_fee_pct: float | None = None,
    initial_position: float = 0.0,
    param_net_returns_pct: Any = None,
    param_trade_counts: Any = None,
    seam_switch_cost_pct: float = 0.0,
    seam_cost_included: bool = False,
    row_values: Sequence[Any] | None = None,
    col_values: Sequence[Any] | None = None,
    row_name: str = "param_row",
    col_name: str = "param_col",
    anchored: bool = False,
    annualize_per_year: float = 252.0,
    min_is_sharpe: float = 0.25,
    min_oos_trades: int = 30,
    min_folds: int = 3,
    min_efficiency: float = 0.5,
    min_valid_neighbors: int = 5,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """滾動重選參數之樣本外效率（Walk-Forward Efficiency，WFE）檢驗（fail-closed）。

    兩種輸入模式（擇一）：
    A. 部位模式（單一標的擇時）：forward_returns_pct（長度 T）＋ param_positions（網格，每格為長度 T 部位序列）
       ＋ one_way_fee_pct（必填真實單邊費率%）。換參數的接縫沿用前一折實際持有部位，換手成本自然計入；
       樣本外交易筆數 = 樣本外部位有變動的期數。
    B. 淨報酬模式（組合策略）：param_net_returns_pct（網格，每格為長度 T、已扣該格自身成本之每期淨報酬%）
       ＋ param_trade_counts（同形網格，每期成交筆數；缺漏則無法驗證交易筆數下限，fail-closed 不判通過）
       ＋ seam_switch_cost_pct（換參數當期額外扣除之接縫成本%）。若每格每期淨報酬已扣完整進出成本
       （例如每期全部換股的等權季報策略），換參數不會多出換手，可設 seam_cost_included=True 免除接縫警示。

    網格可為 1D（格點序列清單）或 2D（列 x 欄，每格一條序列）。

    流程：每折以訓練窗（rolling 或 anchored 擴張）計算每格年化 Sharpe，以 3x3 鄰域均值挑參數，
    將該格套用於緊接之測試窗，把各測試窗接成單一樣本外序列。
    效率 = 樣本外年化 Sharpe ÷ 各折「所選格本身」樣本內 Sharpe 平均（不是鄰域均值）。

    判定順序（任一未過即 passed=False）：
    insufficient_folds → weak_is_denominator（樣本內 Sharpe < min_is_sharpe，不算效率）
    → negative_oos → low_oos_trades（交易筆數不足，效率只列為不可靠原始值）→ trade_count_unknown
    → low_efficiency → oos_not_significant（單尾 t 檢定須過 Bonferroni 門檻 alpha / n_trials）→ pass。

    n_trials 為必填：研究者至今嘗試過的策略／設定組合總數（含本次；應取自試驗帳本），
    禁止以預設 1 掩蓋多重比較。
    """
    if isinstance(n_trials, bool) or not isinstance(n_trials, int) or n_trials < 1:
        raise ValueError("n_trials 必須為 >= 1 的整數（取自試驗帳本之累計嘗試次數，含本次）。")
    tr = int(train_periods)
    te = int(test_periods)
    if tr < 4 or te < 1:
        raise ValueError("train_periods 至少 4 期、test_periods 至少 1 期。")

    pos_mode = param_positions is not None
    net_mode = param_net_returns_pct is not None
    if pos_mode == net_mode:
        raise ValueError("請擇一提供部位模式（forward_returns_pct＋param_positions）或淨報酬模式（param_net_returns_pct）。")

    rets: list[float] = []
    fee = 0.0
    trades_grid: list[list[list[float]]] | None = None
    if pos_mode:
        if forward_returns_pct is None or isinstance(forward_returns_pct, (str, bytes)):
            raise ValueError("部位模式必須提供 forward_returns_pct。")
        if (
            one_way_fee_pct is None
            or isinstance(one_way_fee_pct, bool)
            or not math.isfinite(float(one_way_fee_pct))
            or float(one_way_fee_pct) < 0.0
        ):
            raise ValueError("部位模式必須傳入非負之真實單邊費率百分比 one_way_fee_pct。")
        fee = float(one_way_fee_pct)
        rets = _as_cell_grid([list(forward_returns_pct)], "forward_returns_pct")[0][0]
        cells = _as_cell_grid(param_positions, "param_positions")
    else:
        cells = _as_cell_grid(param_net_returns_pct, "param_net_returns_pct")
        if param_trade_counts is not None:
            trades_grid = _as_cell_grid(param_trade_counts, "param_trade_counts")
            if len(trades_grid) != len(cells) or len(trades_grid[0]) != len(cells[0]):
                raise ValueError("param_trade_counts 網格形狀須與 param_net_returns_pct 一致。")
        if (
            isinstance(seam_switch_cost_pct, bool)
            or not math.isfinite(float(seam_switch_cost_pct))
            or float(seam_switch_cost_pct) < 0.0
        ):
            raise ValueError("seam_switch_cost_pct 必須為非負有限數值。")

    n_rows = len(cells)
    n_cols = len(cells[0])
    T = len(cells[0][0])
    for r in range(n_rows):
        for c in range(n_cols):
            if len(cells[r][c]) != T or (trades_grid is not None and len(trades_grid[r][c]) != T):
                raise ValueError("網格內每格序列長度必須一致。")
    if pos_mode and len(rets) != T:
        raise ValueError(f"forward_returns_pct（{len(rets)}）與部位序列（{T}）長度不一致。")

    r_vals = list(row_values) if row_values is not None else list(range(n_rows))
    c_vals = list(col_values) if col_values is not None else list(range(n_cols))
    if len(r_vals) != n_rows or len(c_vals) != n_cols:
        raise ValueError(f"row_values／col_values 長度須與網格形狀 {n_rows}x{n_cols} 一致。")

    ann_sqrt = math.sqrt(max(0.1, float(annualize_per_year)))
    init_pos = float(initial_position)

    def _cell_net(r: int, c: int, start: int, end: int, prev_pos: float | None) -> tuple[list[float], int]:
        """回傳 [start, end) 之每期淨報酬與交易筆數；prev_pos=None 代表沿用該格自身前一期部位。"""
        if pos_mode:
            seq = cells[r][c]
            prev = prev_pos if prev_pos is not None else (seq[start - 1] if start > 0 else init_pos)
            out: list[float] = []
            n_tr = 0
            for t in range(start, end):
                turn = abs(seq[t] - prev)
                if turn > 1e-12:
                    n_tr += 1
                out.append(seq[t] * rets[t] - turn * fee)
                prev = seq[t]
            return out, n_tr
        out = list(cells[r][c][start:end])
        n_tr = round(sum(trades_grid[r][c][start:end])) if trades_grid is not None else 0
        return out, n_tr

    folds: list[dict[str, Any]] = []
    oos_series: list[float] = []
    oos_trades = 0
    is_sharpes: list[float] = []
    prev_choice: tuple[int, int] | None = None
    held_pos: float | None = None
    switches = 0
    edge_picks = 0
    start = tr
    while start < T:
        end = min(start + te, T)
        is_start = 0 if anchored else start - tr
        grid_scores: list[list[float | None]] = []
        for r in range(n_rows):
            row_s: list[float | None] = []
            for c in range(n_cols):
                is_net, _ = _cell_net(r, c, is_start, start, None)
                row_s.append(_annualized_sharpe(is_net, ann_sqrt))
            grid_scores.append(row_s)
        pick = _select_by_neighborhood(grid_scores, min_valid_neighbors)
        if pick is None:
            # 本折無法選參：不產生樣本外紀錄（不湊數），接縫部位沿用前一折
            folds.append({
                "fold": len(folds) + 1,
                "is_range": [is_start, start],
                "oos_range": [start, end],
                "chosen": None,
                "skipped": "樣本內無有效格點可選（Sharpe 無法計算）",
            })
            start = end
            continue
        pr, pc, nb_mean, on_edge = pick
        chosen_is = float(grid_scores[pr][pc] or 0.0)
        switched = prev_choice is not None and prev_choice != (pr, pc)
        seam_prev = held_pos if (pos_mode and held_pos is not None) else None
        oos_net, n_tr = _cell_net(pr, pc, start, end, seam_prev)
        if not pos_mode and switched and oos_net:
            oos_net[0] -= float(seam_switch_cost_pct)
        if pos_mode:
            held_pos = cells[pr][pc][end - 1]
        switches += 1 if switched else 0
        edge_picks += 1 if on_edge else 0
        oos_series.extend(oos_net)
        oos_trades += n_tr
        is_sharpes.append(chosen_is)
        fold_oos_sh = _annualized_sharpe(oos_net, ann_sqrt)
        folds.append({
            "fold": len(folds) + 1,
            "is_range": [is_start, start],
            "oos_range": [start, end],
            "chosen": {row_name: r_vals[pr], col_name: c_vals[pc]},
            "chosen_is_sharpe": round(chosen_is, 4),
            "neighborhood_mean_is_sharpe": round(nb_mean, 4),
            "on_edge": on_edge,
            "param_switched": switched,
            "oos_sharpe": round(fold_oos_sh, 4) if fold_oos_sh is not None else None,
            "oos_return_pct": round(sum(oos_net), 4),
            "oos_trades": n_tr if (pos_mode or trades_grid is not None) else None,
        })
        prev_choice = (pr, pc)
        start = end

    valid_folds = len(is_sharpes)
    n_oos = len(oos_series)
    is_mean = (sum(is_sharpes) / valid_folds) if valid_folds else None
    oos_sharpe = _annualized_sharpe(oos_series, ann_sqrt)
    oos_mean = (sum(oos_series) / n_oos) if n_oos else None
    mt = multiple_testing_risk(n_trials, alpha)
    bonf_alpha = float(mt["bonferroni_alpha_exact"])

    p_value: float | None = None
    if n_oos >= 3 and oos_mean is not None:
        sd = math.sqrt(max(0.0, sum((x - oos_mean) ** 2 for x in oos_series) / (n_oos - 1)))
        if sd > 1e-12:
            p_value = student_t_one_sided_p(oos_mean / (sd / math.sqrt(n_oos)), n_oos - 1)
        else:
            p_value = 0.0 if oos_mean > 0.0 else 1.0

    efficiency_raw: float | None = None
    if is_mean is not None and is_mean >= float(min_is_sharpe) and is_mean > 0.0 and oos_sharpe is not None:
        efficiency_raw = oos_sharpe / is_mean
    trade_floor = max(1, int(min_oos_trades))
    trades_known = pos_mode or trades_grid is not None
    fold_floor = max(1, int(min_folds))

    warnings: list[str] = []
    skipped = sum(1 for f in folds if f.get("chosen") is None)
    if skipped:
        warnings.append(f"{skipped} 折樣本內無有效格點可選，已略過（不產生樣本外紀錄）。")
    if valid_folds and edge_picks:
        warnings.append(f"{edge_picks}/{valid_folds} 折所選參數落在網格邊界，建議外擴掃描範圍後重跑。")
    if not pos_mode and switches and float(seam_switch_cost_pct) == 0.0 and not seam_cost_included:
        warnings.append(f"共換參數 {switches} 次但 seam_switch_cost_pct=0，接縫換手成本未計入，樣本外結果可能偏樂觀。")
    if valid_folds >= 3 and switches >= valid_folds - 1:
        warnings.append(f"{valid_folds} 折中換參數 {switches} 次，最佳參數極不穩定。")
    if not trades_known:
        warnings.append("未提供 param_trade_counts，無法驗證樣本外交易筆數下限。")
    lag1 = _lag1_autocorrelation(oos_series) if n_oos >= 4 else None
    if lag1 is not None and abs(lag1) >= 0.20:
        warnings.append(f"樣本外每期報酬一階自相關 {lag1:+.2f}，t 檢定標準誤可能被低估。")

    efficiency: float | None = None
    if valid_folds < fold_floor:
        status = "insufficient_folds"
        summary = f"有效滾動折數僅 {valid_folds}（至少需 {fold_floor} 折），樣本外效率不具判讀價值。"
    elif efficiency_raw is None:
        status = "weak_is_denominator"
        is_txt = f"{is_mean:.2f}" if is_mean is not None else "無法計算"
        summary = (
            f"各折所選格本身之樣本內 Sharpe 平均 {is_txt} 低於門檻 {float(min_is_sharpe):.2f}"
            "（或樣本外 Sharpe 無法計算），弱分母下不計算效率。"
        )
    elif oos_mean is None or oos_mean <= 0.0:
        status = "negative_oos"
        efficiency = efficiency_raw
        summary = (
            f"樣本外每期平均淨報酬 {(oos_mean or 0.0):+.3f}% 未大於零（樣本外 Sharpe {oos_sharpe:.2f}），"
            "滾動重選參數後沒有正向優勢。"
        )
    elif trades_known and oos_trades < trade_floor:
        status = "low_oos_trades"
        summary = f"樣本外僅 {oos_trades} 筆交易（下限 {trade_floor} 筆），原始效率 {efficiency_raw:.2f} 不可靠，不列為判讀結果。"
    elif not trades_known:
        status = "trade_count_unknown"
        efficiency = efficiency_raw
        summary = f"樣本外效率 {efficiency_raw:.2f}，但未提供交易筆數無法驗證下限 {trade_floor} 筆，暫不判定通過。"
    elif efficiency_raw < float(min_efficiency):
        status = "low_efficiency"
        efficiency = efficiency_raw
        summary = (
            f"樣本外效率 {efficiency_raw:.2f}（樣本外 Sharpe {oos_sharpe:.2f} ÷ 樣本內 {is_mean:.2f}）"
            f"低於門檻 {float(min_efficiency):.2f}，樣本內績效大幅衰退。"
        )
    elif p_value is None or p_value > bonf_alpha:
        status = "oos_not_significant"
        efficiency = efficiency_raw
        p_txt = f"{p_value:.4g}" if p_value is not None else "無法計算"
        summary = (
            f"樣本外效率 {efficiency_raw:.2f} 達標，但樣本外單尾 p={p_txt}"
            f" 未過 Bonferroni 門檻 {bonf_alpha:.4g}（累計試驗 {n_trials} 次）。"
        )
    else:
        status = "pass"
        efficiency = efficiency_raw
        summary = (
            f"通過滾動樣本外檢驗：{valid_folds} 折、樣本外 {n_oos} 期 {oos_trades} 筆交易，"
            f"效率 {efficiency_raw:.2f}（樣本外 Sharpe {oos_sharpe:.2f} ÷ 樣本內 {is_mean:.2f}），"
            f"單尾 p={p_value:.4g} <= Bonferroni {bonf_alpha:.4g}（累計試驗 {n_trials} 次）。"
        )

    return {
        "status": status,
        "passed": status == "pass",
        "mode": "positions" if pos_mode else "net_returns",
        "seam_cost_included": bool(seam_cost_included),
        "anchored": bool(anchored),
        "grid_shape": [n_rows, n_cols],
        "n_folds": valid_folds,
        "min_folds": fold_floor,
        "n_oos_periods": n_oos,
        "oos_trades": oos_trades if trades_known else None,
        "min_oos_trades": trade_floor,
        "is_sharpe_mean": round(is_mean, 4) if is_mean is not None else None,
        "oos_sharpe": round(oos_sharpe, 4) if oos_sharpe is not None else None,
        "oos_mean_pct": round(oos_mean, 4) if oos_mean is not None else None,
        "efficiency": round(efficiency, 4) if efficiency is not None else None,
        "efficiency_raw_unreliable": (
            round(efficiency_raw, 4) if status == "low_oos_trades" and efficiency_raw is not None else None
        ),
        "min_is_sharpe": float(min_is_sharpe),
        "min_efficiency": float(min_efficiency),
        # 保留 4 位有效數字（不用固定小數位），避免極小 p 值被捨入成 0 而失去與 Bonferroni 門檻比較的意義
        "p_value_one_sided": float(f"{p_value:.4g}") if p_value is not None else None,
        "n_trials": n_trials,
        "multiple_testing": mt,
        "param_switches": switches,
        "edge_picks": edge_picks,
        "oos_lag1_autocorr": round(lag1, 3) if lag1 is not None else None,
        "folds": folds,
        "warnings": warnings,
        "summary": summary,
    }
