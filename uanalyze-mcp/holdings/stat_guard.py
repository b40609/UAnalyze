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
