"""美股系統化實戰派策略引擎與 PIT 歷史點（Point-in-Time，含被剔除成分）回測模組（us_strategies.py）。

整合五大英文一線機構實戰派與 FutureMan 可量化白盒結構（100% 純計算＋唯讀 us_market.db，零外網請求）：
1. Rob Carver（pysystemtrade）：多速度波動標準化連續趨勢預測 EWMAC(8/32, 16/64, 32/128, 64/256) × 波動目標倉位縮放＋10% 惰性緩衝帶。
2. Allocate Smartly（Antonacci / Faber）：跨指數雙動能 × SMA200 絕對趨勢保護 × 波動目標控管。
3. Quantitativo（Connors）：上升體制（Close > SMA200）下極短期日內強度 IBS < 0.15 超賣均值回歸（需個股或 ETF OHLC 資料）。
4. Robot Wealth / Quantpedia：機構月末月初再平衡現金流視窗（Turn-of-the-Month, TOM，已對齊 T+1 執行時序）。
5. Alpha Architect（Wes Gray）：Point-in-Time 歷史成分股（嚴守 start_date <= d < end_date 契約與非調倉日真實權重漂移）兩階段「溫水煮青蛙（Frog-in-the-Pan, FIP）」資訊離散度動能 × Stage 2 月頻輪動。
6. FutureMan 白盒可移植結構：SPRING 連續三日確認防洗盤規則 ＋ 深度價內 1 年期 LEAPS Call（Merton 含股息率 q 除息價格路徑校準）＋ 短債生息模擬。
7. QuantConnect 免費網頁版 Cloud IDE 即貼即跑 `QCAlgorithm` 對照程式碼輸出（`--emit-qc`），供雲端全市場高流動性含下市股交叉參照。

用法（於 uanalyze-mcp/ 執行）：
  python -X utf8 -m holdings.us_strategies --run-benchmarks
  python -X utf8 -m holdings.us_strategies --run-pit --index NDX,SOX
  python -X utf8 -m holdings.us_strategies --emit-qc
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import us_universe as _uu

REPO = Path(__file__).resolve().parents[2]
DEFAULT_US_DB = (
    Path(os.environ["UANALYZE_US_DB_PATH"])
    if os.environ.get("UANALYZE_US_DB_PATH")
    else REPO / "private" / "data" / "us_market.db"
)


@dataclass(frozen=True)
class PriceBars:
    name: str
    dates: list[str]
    closes: list[float]
    opens: list[float] | None = None
    highs: list[float] | None = None
    lows: list[float] | None = None


def calc_sma(values: list[float], length: int) -> list[float | None]:
    n = len(values)
    out: list[float | None] = [None] * n
    if length <= 0 or n < length:
        return out
    running = sum(values[:length])
    out[length - 1] = running / length
    for i in range(length, n):
        running += values[i] - values[i - length]
        out[i] = running / length
    return out


def calc_ewma(values: list[float], span: int) -> list[float | None]:
    n = len(values)
    out: list[float | None] = [None] * n
    if span <= 0 or n < span:
        return out
    alpha = 2.0 / (span + 1.0)
    prev = sum(values[:span]) / span
    out[span - 1] = prev
    for i in range(span, n):
        prev = alpha * values[i] + (1.0 - alpha) * prev
        out[i] = prev
    return out


def summarize_daily_returns(
    daily_rets: list[float],
    exposures: list[float],
    rebalance_count: int,
) -> dict[str, Any]:
    n = len(daily_rets)
    if n == 0:
        return {
            "days": 0,
            "years": 0.0,
            "cagr_pct": 0.0,
            "vol_pct": 0.0,
            "sharpe": 0.0,
            "mdd_pct": 0.0,
            "calmar": 0.0,
            "avg_exposure_pct": 0.0,
            "rebalances": 0,
            "rebalances_per_yr": 0.0,
            "final_mult": 1.0,
        }
    years = n / 252.0
    eq = 1.0
    peak = 1.0
    mdd = 0.0
    for r in daily_rets:
        eq *= 1.0 + r
        peak = max(peak, eq)
        mdd = min(mdd, eq / peak - 1.0)
    cagr = (eq ** (1.0 / years) - 1.0) if (eq > 0.0 and years > 0.0) else -1.0
    mean_r = sum(daily_rets) / n
    var_r = sum((x - mean_r) ** 2 for x in daily_rets) / max(1, n - 1)
    vol = math.sqrt(var_r) * math.sqrt(252.0)
    sharpe = (mean_r * 252.0) / vol if vol > 1e-12 else 0.0
    calmar = (cagr / abs(mdd)) if mdd < -1e-9 else 0.0
    avg_exp = sum(exposures) / max(1, len(exposures))
    return {
        "days": n,
        "years": round(years, 2),
        "cagr_pct": round(cagr * 100.0, 2),
        "vol_pct": round(vol * 100.0, 2),
        "sharpe": round(sharpe, 2),
        "mdd_pct": round(mdd * 100.0, 2),
        "calmar": round(calmar, 2),
        "avg_exposure_pct": round(avg_exp * 100.0, 1),
        "rebalances": rebalance_count,
        "rebalances_per_yr": round(rebalance_count / max(0.1, years), 2),
        "final_mult": round(eq, 6),
    }


def evaluate_weight_series(
    bars: PriceBars,
    target_weights: list[float],
    *,
    execution: str = "t1_open",
    cost_one_way: float = 0.0005,
    cash_rf_annual: float = 0.025,
    borrow_spread: float = 0.010,
    start_idx: int = 260,
) -> dict[str, Any]:
    """無前視評估連續目標權重序列（訊號於第 t 日收盤產生）。

    execution:
      - "t1_open": 若具備真實開盤價，於第 i 日開盤將部位由前一日持有權重調整為 target_weights[i-1]；
        隔夜段（close[i-1] -> open[i]）歸屬舊權重，盤中段（open[i] -> close[i]）歸屬新權重。
      - "t1_close": 於 t+1 收盤調整部位，第 i 日（close[i-1] -> close[i]）歸屬 target_weights[i-2]。
    """
    n = len(bars.closes)
    if len(target_weights) != n:
        raise ValueError("target_weights 長度須與價格序列一致")
    use_open = (execution == "t1_open") and (bars.opens is not None)
    d_cash = cash_rf_annual / 252.0
    d_borrow = (cash_rf_annual + borrow_spread) / 252.0

    rets: list[float] = []
    exps: list[float] = []
    rebals = 0
    s0 = max(2, start_idx)
    prev_w = target_weights[s0 - 2]

    for i in range(s0, n):
        if use_open:
            assert bars.opens is not None
            held_w = target_weights[i - 1]
            ov_r = bars.opens[i] / bars.closes[i - 1] - 1.0
            in_r = bars.closes[i] / bars.opens[i] - 1.0
            ov_leg = (
                prev_w * ov_r + (1.0 - prev_w) * (d_cash * 0.5)
                if prev_w <= 1.0
                else prev_w * ov_r - (prev_w - 1.0) * (d_borrow * 0.5)
            )
            in_leg = (
                held_w * in_r + (1.0 - held_w) * (d_cash * 0.5)
                if held_w <= 1.0
                else held_w * in_r - (held_w - 1.0) * (d_borrow * 0.5)
            )
            gross = (1.0 + ov_leg) * (1.0 + in_leg) - 1.0
        else:
            held_w = target_weights[i - 2]
            ar = bars.closes[i] / bars.closes[i - 1] - 1.0
            gross = (
                held_w * ar + (1.0 - held_w) * d_cash
                if held_w <= 1.0
                else held_w * ar - (held_w - 1.0) * d_borrow
            )

        turn = abs(held_w - prev_w)
        if turn > 1e-6:
            rebals += 1
        net = (1.0 + gross) * (1.0 - turn * cost_one_way) - 1.0
        rets.append(net)
        exps.append(held_w)
        prev_w = held_w

    return summarize_daily_returns(rets, exps, rebals)


# ---------------------------------------------------------------------------
# 1. Rob Carver (pysystemtrade): Multi-Speed Continuous EWMAC x Vol-Targeting
# ---------------------------------------------------------------------------

CARVER_EWMAC_PAIRS: tuple[tuple[int, int, float], ...] = (
    (8, 32, 5.30),
    (16, 64, 3.75),
    (32, 128, 2.65),
    (64, 256, 1.87),
)


def weights_carver_ewmac_vol(
    closes: list[float],
    *,
    target_vol: float = 0.18,
    max_leverage: float = 1.0,
    inertia_band: float = 0.10,
) -> list[float]:
    """Rob Carver 四速度連續 EWMAC 趨勢預測（截斷於 [0, 20]）× 波動率目標縮放＋10% 惰性緩衝。"""
    n = len(closes)
    weights = [0.0] * n
    if n < 260:
        return weights

    ewmas: dict[int, list[float | None]] = {}
    for fast, slow, _sc in CARVER_EWMAC_PAIRS:
        if fast not in ewmas:
            ewmas[fast] = calc_ewma(closes, fast)
        if slow not in ewmas:
            ewmas[slow] = calc_ewma(closes, slow)

    daily_diff_sq = [0.0] * n
    daily_rets = [0.0] * n
    for i in range(1, n):
        diff = closes[i] - closes[i - 1]
        daily_diff_sq[i] = diff * diff
        daily_rets[i] = closes[i] / closes[i - 1] - 1.0

    cur_w = 0.0
    fdm = 1.08
    for t in range(256, n):
        px_sigma = math.sqrt(sum(daily_diff_sq[t - 24 : t + 1]) / 25.0)
        if px_sigma <= 1e-12:
            weights[t] = cur_w
            continue

        forecasts: list[float] = []
        for fast, slow, scalar in CARVER_EWMAC_PAIRS:
            ef = ewmas[fast][t]
            es = ewmas[slow][t]
            if ef is None or es is None:
                continue
            raw_fc = ((ef - es) / px_sigma) * scalar
            forecasts.append(max(-20.0, min(20.0, raw_fc)))

        if not forecasts:
            weights[t] = cur_w
            continue

        combined_fc = (sum(forecasts) / len(forecasts)) * fdm
        long_only_fc = max(0.0, min(20.0, combined_fc))

        win25 = daily_rets[t - 24 : t + 1]
        m25 = sum(win25) / 25.0
        rv25 = math.sqrt(sum((x - m25) ** 2 for x in win25) / 24.0) * math.sqrt(252.0)
        vol_scalar = target_vol / max(0.06, rv25)

        raw_w = min(max_leverage, (long_only_fc / 10.0) * vol_scalar)
        if (raw_w == 0.0 and cur_w > 0.0) or abs(raw_w - cur_w) >= inertia_band:
            cur_w = raw_w
        weights[t] = cur_w
    return weights


# ---------------------------------------------------------------------------
# 2. Allocate Smartly (Antonacci / Faber): Dual Momentum x Vol-Targeting
# ---------------------------------------------------------------------------


def simulate_dual_momentum_taa(
    dates: list[str],
    aligned_assets: dict[str, list[float]],
    *,
    mom_lookback: int = 220,
    sma_len: int = 200,
    target_vol: float = 0.18,
    max_leverage: float = 1.0,
    spring_confirm_days: int = 1,
    rebal_band: float = 0.10,
    cash_rf_annual: float = 0.025,
    borrow_spread: float = 0.010,
    cost_one_way: float = 0.0005,
    start_idx: int = 260,
) -> dict[str, Any]:
    """跨指數雙動能 × 波動目標控管（支援 FutureMan SPRING 連續 N 日確認防洗盤開關）。"""
    if not aligned_assets:
        raise ValueError("aligned_assets 不得為空")
    n = len(dates)
    names = list(aligned_assets.keys())
    smas = {k: calc_sma(v, sma_len) for k, v in aligned_assets.items()}
    rets_map: dict[str, list[float]] = {}
    for k, v in aligned_assets.items():
        rl = [0.0] * n
        for i in range(1, n):
            rl[i] = v[i] / v[i - 1] - 1.0
        rets_map[k] = rl

    decisions: list[tuple[str | None, float]] = [(None, 0.0)] * n
    cur_asset: str | None = None
    cur_w = 0.0
    trend_state: dict[str, bool] = dict.fromkeys(names, False)
    half_lb = max(20, mom_lookback // 2)
    hurdle = cash_rf_annual * (mom_lookback / 252.0) * 0.5

    for t in range(max(mom_lookback, sma_len, 25), n):
        for k in names:
            v = aligned_assets[k]
            sm = smas[k]
            if all(sm[t - j] is not None and v[t - j] > sm[t - j] for j in range(spring_confirm_days)):  # type: ignore[operator]
                trend_state[k] = True
            elif all(sm[t - j] is not None and v[t - j] < sm[t - j] for j in range(spring_confirm_days)):  # type: ignore[operator]
                trend_state[k] = False

        is_month_end = (t == n - 1) or (dates[t][:7] != dates[t + 1][:7])
        best_k = names[0]
        best_sc = -1e9
        for k in names:
            v = aligned_assets[k]
            sc = 0.5 * (v[t] / v[t - mom_lookback] - 1.0) + 0.5 * (v[t] / v[t - half_lb] - 1.0)
            if sc > best_sc:
                best_sc = sc
                best_k = k

        cand_k = best_k if (is_month_end or cur_asset is None) else cur_asset
        r_full = aligned_assets[cand_k][t] / aligned_assets[cand_k][t - mom_lookback] - 1.0
        ok = trend_state[cand_k] and (r_full > hurdle)
        if not ok and best_k != cand_k:
            r_alt = aligned_assets[best_k][t] / aligned_assets[best_k][t - mom_lookback] - 1.0
            if trend_state[best_k] and r_alt > hurdle:
                cand_k = best_k
                ok = True

        if not ok:
            cur_asset = None
            cur_w = 0.0
        else:
            w20 = rets_map[cand_k][t - 19 : t + 1]
            m20 = sum(w20) / 20.0
            rv20 = math.sqrt(sum((x - m20) ** 2 for x in w20) / 19.0) * math.sqrt(252.0)
            raw_w = min(max_leverage, target_vol / max(0.08, rv20))
            if cand_k != cur_asset or cur_w == 0.0 or abs(raw_w - cur_w) >= rebal_band:
                cur_asset = cand_k
                cur_w = raw_w
        decisions[t] = (cur_asset, cur_w)

    d_cash = cash_rf_annual / 252.0
    d_borrow = (cash_rf_annual + borrow_spread) / 252.0
    port_rets: list[float] = []
    exps: list[float] = []
    rebals = 0
    s0 = max(2, start_idx)
    prev_a, prev_w = decisions[s0 - 2]

    for i in range(s0, n):
        held_a, held_w = decisions[i - 2]
        turn = (prev_w + held_w) if (held_a != prev_a) else abs(held_w - prev_w)
        if turn > 1e-6:
            rebals += 1
        if held_a is None or held_w <= 0.0:
            gross = d_cash
        else:
            ar = rets_map[held_a][i]
            gross = held_w * ar + (1.0 - held_w) * d_cash if held_w <= 1.0 else held_w * ar - (held_w - 1.0) * d_borrow
        port_rets.append((1.0 + gross) * (1.0 - turn * cost_one_way) - 1.0)
        exps.append(held_w)
        prev_a, prev_w = held_a, held_w

    return summarize_daily_returns(port_rets, exps, rebals)


# ---------------------------------------------------------------------------
# 3. Quantitativo (Connors): Uptrend IBS Mean-Reversion
# ---------------------------------------------------------------------------


def weights_quantitativo_ibs(
    bars: PriceBars,
    *,
    sma_len: int = 200,
    ibs_entry_max: float = 0.15,
    max_hold_days: int = 5,
) -> list[float]:
    """Quantitativo 日內強度超賣均值回歸：Close > SMA200 且 IBS < 0.15 進場，收盤越過前高或滿 5 日離場。"""
    if bars.highs is None or bars.lows is None:
        raise ValueError("weights_quantitativo_ibs 需要含高低價之 OHLC 資料")
    n = len(bars.closes)
    sma = calc_sma(bars.closes, sma_len)
    pos = [0.0] * n
    in_trade = False
    held_days = 0
    for t in range(1, n):
        sm_v = sma[t]
        rng = bars.highs[t] - bars.lows[t]
        ibs = ((bars.closes[t] - bars.lows[t]) / rng) if rng > 1e-12 else 0.5
        if not in_trade:
            if sm_v is not None and bars.closes[t] > sm_v and ibs < ibs_entry_max and bars.closes[t] < bars.closes[t - 1]:
                in_trade = True
                held_days = 0
        else:
            held_days += 1
            if bars.closes[t] > bars.highs[t - 1] or held_days >= max_hold_days:
                in_trade = False
                held_days = 0
        pos[t] = 1.0 if in_trade else 0.0
    return pos


def weights_carver_ibs_combo(
    bars: PriceBars,
    *,
    target_vol: float = 0.16,
    max_leverage: float = 1.0,
    inertia_band: float = 0.10,
    sma_len: int = 200,
    ibs_entry_max: float = 0.15,
    max_hold_days: int = 5,
) -> list[float]:
    """Rob Carver 四速連續 EWMAC × 波動目標 ＋ Quantitativo IBS < 0.15 正交合體（上限 max_leverage 無槓桿）。

    長波段順勢趨勢倉位與上升體制極短線超賣均值回歸正交疊加，總曝險嚴格封頂於 max_leverage（預設 1.0x）。
    """
    w_carver = weights_carver_ewmac_vol(
        bars.closes,
        target_vol=target_vol,
        max_leverage=max_leverage,
        inertia_band=inertia_band,
    )
    w_ibs = weights_quantitativo_ibs(
        bars,
        sma_len=sma_len,
        ibs_entry_max=ibs_entry_max,
        max_hold_days=max_hold_days,
    )
    return [min(max_leverage, wc + wi) for wc, wi in zip(w_carver, w_ibs, strict=True)]


# ---------------------------------------------------------------------------
# 4. Robot Wealth / Quantpedia: Turn-of-the-Month (TOM) Institutional Flow
# ---------------------------------------------------------------------------


def weights_turn_of_month(dates: list[str], *, tail_cal_day: int = 23, head_td_days: int = 2) -> list[float]:
    """零前視月末月初機構再平衡流訊號（考慮 evaluate_weight_series 延後 1~2 日執行對齊）。

    - 日曆日 >= `tail_cal_day`（預設 23 號收盤發出訊號 -> T+1 執行後涵蓋月末最後 ~4 個交易日）
    - 新月份前 `head_td_days` 個已發生交易日收盤維持訊號 -> T+1 執行後涵蓋月初前 ~3 個交易日。
    全程僅使用當日已知日曆日與當月已發生交易日計數，不偷看未來休市日。
    """
    n = len(dates)
    pos = [0.0] * n
    td_in_month = 0
    cur_ym = ""
    for i, d in enumerate(dates):
        ym = d[:7]
        day_num = int(d[8:10])
        if ym != cur_ym:
            cur_ym = ym
            td_in_month = 1
        else:
            td_in_month += 1
        if day_num >= tail_cal_day or td_in_month <= head_td_days:
            pos[i] = 1.0
    return pos


# ---------------------------------------------------------------------------
# 5. Alpha Architect (Wes Gray): Two-Stage Frog-in-the-Pan (FIP) on PIT
# ---------------------------------------------------------------------------


def calc_fip_metrics(closes: list[float], idx: int) -> tuple[float, float] | None:
    """回傳 Wes Gray《Quantitative Momentum》原始二元指標 `(pret_12_1m, info_discreteness_id)`。

    - `pret_12_1m = closes[idx - 21] / closes[idx - 252] - 1.0`（過去 12 個月跳過最近 1 個月，共 231 個日報酬）
    - `ID = sign(pret_12_1m) * (%neg - %pos)`。當 `pret_12_1m > 0` 時，`ID` 越負（越小）代表上漲天數佔比越高、
      軌跡越平滑（溫水煮青蛙），機構連續吸籌品質最佳。
    """
    if idx < 252 or closes[idx - 252] <= 0 or closes[idx - 21] <= 0:
        return None
    pret = closes[idx - 21] / closes[idx - 252] - 1.0
    pos_days = 0
    neg_days = 0
    total = 0
    for k in range(idx - 251, idx - 20):
        r = closes[k] / closes[k - 1] - 1.0
        total += 1
        if r > 0:
            pos_days += 1
        elif r < 0:
            neg_days += 1
    if total == 0:
        return None
    sgn = 1.0 if pret >= 0.0 else -1.0
    id_val = sgn * ((neg_days - pos_days) / total)
    return pret, id_val


def select_pit_rotation_targets(
    as_of_date: str,
    pit_intervals: dict[str, list[tuple[str, str]]],
    stock_bars: dict[str, PriceBars],
    *,
    top_n: int = 10,
    use_fip_quality: bool = True,
    require_stage2: bool = True,
    max_single_weight: float = 0.15,
    date_maps: dict[str, dict[str, int]] | None = None,
    sma50_m: dict[str, list[float | None]] | None = None,
    sma150_m: dict[str, list[float | None]] | None = None,
    sma200_m: dict[str, list[float | None]] | None = None,
) -> dict[str, float]:
    """計算指定交易日收盤之 PIT 成分股截面目標權重（回測與紙上帳本共用單一實作，零前視偏差）。"""
    dmaps = date_maps if date_maps is not None else {
        sym: {d: idx for idx, d in enumerate(b.dates)} for sym, b in stock_bars.items()
    }
    pit_today = [
        sym
        for sym, spans in pit_intervals.items()
        if any(s_d <= as_of_date < e_d for s_d, e_d in spans)
    ]
    fip_pool: list[tuple[float, float, str]] = []
    rs_pool: list[tuple[float, str]] = []

    for sym in pit_today:
        sb = stock_bars.get(sym)
        if sb is None:
            continue
        dm = dmaps.get(sym)
        idx = dm.get(as_of_date) if dm is not None else None
        if idx is None or idx < 252:
            continue
        if require_stage2:
            c_v = sb.closes[idx]
            if sma50_m is not None and sma150_m is not None and sma200_m is not None:
                s50 = sma50_m[sym][idx]
                s150 = sma150_m[sym][idx]
                s200 = sma200_m[sym][idx]
                s200_p = sma200_m[sym][idx - 20]
            else:
                s50 = sum(sb.closes[idx - 49 : idx + 1]) / 50.0
                s150 = sum(sb.closes[idx - 149 : idx + 1]) / 150.0
                s200 = sum(sb.closes[idx - 199 : idx + 1]) / 200.0
                s200_p = sum(sb.closes[idx - 219 : idx - 19]) / 200.0
            if s50 is None or s150 is None or s200 is None or s200_p is None:
                continue
            h_seq = sb.highs if sb.highs is not None else sb.closes
            l_seq = sb.lows if sb.lows is not None else sb.closes
            hi252 = max(h_seq[idx - 251 : idx + 1])
            lo252 = min(l_seq[idx - 251 : idx + 1])
            if not (c_v > s50 > s150 > s200 > s200_p and c_v >= 1.25 * lo252 and c_v >= 0.75 * hi252):
                continue

        if use_fip_quality:
            fm = calc_fip_metrics(sb.closes, idx)
            if fm is not None and fm[0] > 0.0:
                fip_pool.append((fm[0], fm[1], sym))
        else:
            sc = (
                0.4 * (sb.closes[idx] / sb.closes[idx - 63] - 1.0)
                + 0.2 * (sb.closes[idx] / sb.closes[idx - 126] - 1.0)
                + 0.2 * (sb.closes[idx] / sb.closes[idx - 189] - 1.0)
                + 0.2 * (sb.closes[idx] / sb.closes[idx - 252] - 1.0)
            )
            if sc > 0.0:
                rs_pool.append((sc, sym))

    if use_fip_quality:
        # 第一階段依 12-1M 動能取前段班，第二階段依 ID 由小到大（最平滑優先）取 top_n
        fip_pool.sort(key=lambda x: (-x[0], x[2]))
        pre_k = max(top_n * 2, int(len(fip_pool) * 0.50))
        shortlist = fip_pool[:pre_k]
        shortlist.sort(key=lambda x: (x[1], -x[0], x[2]))
        chosen = [sym for _p, _id, sym in shortlist[:top_n]]
    else:
        rs_pool.sort(key=lambda x: (-x[0], x[1]))
        chosen = [sym for _sc, sym in rs_pool[:top_n]]

    if not chosen:
        return {}
    w_each = min(max_single_weight, 1.0 / len(chosen))
    return dict.fromkeys(chosen, w_each)


def simulate_pit_fip_momentum_rotation(
    cal_dates: list[str],
    pit_intervals: dict[str, list[tuple[str, str]]],
    stock_bars: dict[str, PriceBars],
    *,
    top_n: int = 10,
    rebal_every_days: int = 21,
    use_fip_quality: bool = True,
    require_stage2: bool = True,
    max_single_weight: float = 0.15,
    cost_one_way: float = 0.0010,
    cash_rf_annual: float = 0.025,
    terminal_haircut: float = 0.10,
    start_date: str = "2005-01-03",
    end_date: str = "2026-11-27",
) -> dict[str, Any]:
    """Point-in-Time 歷史成分股（嚴守 `start_date <= d < end_date` 與非調倉日真實權重漂移）月頻輪動。

    選股兩階段法（對齊 Wes Gray 原書）：
    1. 僅由當日 PIT 在榜成分股（`end_date` 當天已剔除，不納入）篩選通過 Stage 2 且 `12-1M 動能 > 0` 者；
    2. `use_fip_quality=True` 時，先取 `12-1M 動能` 前段候選池（前 `max(top_n * 2, 40%)` 檔），
       再依資訊離散度 `ID` 由小到大（最負／最平滑優先）選出 `top_n` 檔；
       `use_fip_quality=False` 時，直接取 3/6/9/12M 加權 RS 前 `top_n` 檔。
    3. 非調倉日持股權重隨各股漲跌真實漂移（絕不進行每日免費再平衡），調倉日以漂移至開盤之實際權重計算換手成本。
    """
    d_cash = cash_rf_annual / 252.0
    date_maps: dict[str, dict[str, int]] = {
        sym: {d: idx for idx, d in enumerate(b.dates)} for sym, b in stock_bars.items()
    }
    sma50_m = {sym: calc_sma(b.closes, 50) for sym, b in stock_bars.items()}
    sma150_m = {sym: calc_sma(b.closes, 150) for sym, b in stock_bars.items()}
    sma200_m = {sym: calc_sma(b.closes, 200) for sym, b in stock_bars.items()}

    weights: dict[str, float] = {}
    pending_target: dict[str, float] | None = None
    last_rebal_t = -999
    daily_rets: list[float] = []
    exps: list[float] = []
    rebals = 0

    for t, d in enumerate(cal_dates):
        if t == 0 or d < start_date or d > end_date:
            continue
        d_prev = cal_dates[t - 1]

        if pending_target is not None:
            # 1) 舊部位由昨日收盤漂移至今日開盤
            cash_w_old = max(0.0, 1.0 - sum(weights.values()))
            nav_open = cash_w_old * (1.0 + d_cash * 0.5)
            open_vals: dict[str, float] = {}
            for sym, w in list(weights.items()):
                sb = stock_bars[sym]
                dm = date_maps[sym]
                i1, i0 = dm.get(d), dm.get(d_prev)
                if i1 is None or i0 is None:
                    nav_open += w * (1.0 - terminal_haircut)
                else:
                    o_px = sb.opens[i1] if sb.opens is not None else sb.closes[i1]
                    v_open = w * (o_px / sb.closes[i0])
                    nav_open += v_open
                    open_vals[sym] = v_open

            drifted_open_w = (
                {sym: v / nav_open for sym, v in open_vals.items()} if nav_open > 1e-12 else {}
            )

            # 2) 以漂移至今日開盤的真實權重對照目標權重計算換手率與交易成本
            valid_target = {
                k: v for k, v in pending_target.items() if k in stock_bars and d in date_maps[k]
            }
            all_k = set(drifted_open_w.keys()) | set(valid_target.keys())
            turn = sum(abs(valid_target.get(k, 0.0) - drifted_open_w.get(k, 0.0)) for k in all_k)
            nav_after_cost = nav_open * (1.0 - turn * cost_one_way)
            pending_target = None
            rebals += 1

            # 3) 新部位由今日開盤漂移至今日收盤，並更新收盤後真實漂移權重
            cash_w_new = max(0.0, 1.0 - sum(valid_target.values()))
            eod_mult = cash_w_new * (1.0 + d_cash * 0.5)
            close_vals: dict[str, float] = {}
            for sym, w in valid_target.items():
                sb = stock_bars[sym]
                i1 = date_maps[sym][d]
                o_px = sb.opens[i1] if sb.opens is not None else sb.closes[i1]
                v_c = w * (sb.closes[i1] / o_px)
                eod_mult += v_c
                close_vals[sym] = v_c

            nav_close = nav_after_cost * eod_mult
            daily_rets.append(nav_close - 1.0)
            weights = {sym: v / eod_mult for sym, v in close_vals.items()} if eod_mult > 1e-12 else {}
            exps.append(sum(weights.values()))
        else:
            # 非調倉日：各持股與現金餘額各自隨當日報酬成長，收盤權重自然漂移（零免費再平衡）
            cash_w = max(0.0, 1.0 - sum(weights.values()))
            nav_close = cash_w * (1.0 + d_cash)
            next_vals: dict[str, float] = {}
            for sym, w in list(weights.items()):
                sb = stock_bars[sym]
                dm = date_maps[sym]
                i1, i0 = dm.get(d), dm.get(d_prev)
                if i1 is None or i0 is None:
                    nav_close += w * (1.0 - terminal_haircut - cost_one_way)
                else:
                    v_next = w * (sb.closes[i1] / sb.closes[i0])
                    nav_close += v_next
                    next_vals[sym] = v_next
            daily_rets.append(nav_close - 1.0)
            weights = {sym: v / nav_close for sym, v in next_vals.items()} if nav_close > 1e-12 else {}
            exps.append(sum(weights.values()))

        if (t - last_rebal_t) >= rebal_every_days:
            last_rebal_t = t
            pending_target = select_pit_rotation_targets(
                d,
                pit_intervals,
                stock_bars,
                top_n=top_n,
                use_fip_quality=use_fip_quality,
                require_stage2=require_stage2,
                max_single_weight=max_single_weight,
                date_maps=date_maps,
                sma50_m=sma50_m,
                sma150_m=sma150_m,
                sma200_m=sma200_m,
            )

    return summarize_daily_returns(daily_rets, exps, rebals)


# ---------------------------------------------------------------------------
# 6. FutureMan White-Box Weapon: Deep-ITM 1Y LEAPS Call + T-Bill (Merton q>0)
# ---------------------------------------------------------------------------


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_call_price(
    spot: float,
    strike: float,
    t_years: float,
    rf: float,
    sigma: float,
    div_yield: float = 0.0,
) -> float:
    """Merton 含連續股息率 `div_yield` 之歐式買權定價（確保買權持有人不虛領標的股息）。"""
    if t_years <= 1e-6:
        return max(0.0, spot - strike)
    vol_sqrt = max(1e-6, sigma * math.sqrt(t_years))
    d1 = (math.log(spot / strike) + (rf - div_yield + 0.5 * sigma * sigma) * t_years) / vol_sqrt
    d2 = d1 - vol_sqrt
    return spot * math.exp(-div_yield * t_years) * _norm_cdf(d1) - strike * math.exp(-rf * t_years) * _norm_cdf(d2)


def simulate_deep_itm_leaps_replacement(
    total_return_closes: list[float],
    *,
    div_yield_annual: float = 0.015,
    strike_moneyness: float = 0.78,
    roll_every_days: int = 126,
    initial_dte_days: int = 252,
    vrp_mult: float = 1.15,
    option_spread_cost: float = 0.015,
    cash_rf_annual: float = 0.025,
    start_idx: int = 260,
) -> dict[str, Any]:
    """模擬 FutureMan「深度價內 1 年期 LEAPS Call 替代正股＋剩餘資金停泊短債」結構。

    為消除拿總報酬指數定價買權的股息高估偏誤：
    - 先由 `total_return_closes` 每日扣除 `div_yield_annual / 252` 還原出不含息現貨路徑 `price_closes`；
    - 買權定價亦帶入 `div_yield = div_yield_annual`（買權持有人不領股息）；
    - 回傳字典中 `avg_exposure_pct` 同時記錄期權權利金佔淨值比重（`avg_premium_alloc_pct`）。
    """
    n = len(total_return_closes)
    s0 = max(65, start_idx)
    if n <= s0 + 5:
        return summarize_daily_returns([], [], 0)

    d_div = div_yield_annual / 252.0
    price_closes = [total_return_closes[0]]
    daily_rets_px = [0.0] * n
    for i in range(1, n):
        tr_r = total_return_closes[i] / total_return_closes[i - 1] - 1.0
        px_r = max(-0.95, tr_r - d_div)
        daily_rets_px[i] = px_r
        price_closes.append(price_closes[-1] * (1.0 + px_r))

    def est_iv(idx: int) -> float:
        w = daily_rets_px[idx - 59 : idx + 1]
        m = sum(w) / len(w)
        rv = math.sqrt(sum((x - m) ** 2 for x in w) / max(1, len(w) - 1)) * math.sqrt(252.0)
        return max(0.14, min(0.85, rv * vrp_mult))

    d_cash = cash_rf_annual / 252.0
    port_rets: list[float] = []
    prem_shares: list[float] = []
    rolls = 0

    nav = 1.0
    spot0 = price_closes[s0]
    strike = spot0 * strike_moneyness
    rem_days = initial_dte_days
    opt_val = bs_call_price(spot0, strike, rem_days / 252.0, cash_rf_annual, est_iv(s0), div_yield_annual)
    units = nav / spot0
    opt_cost = units * opt_val * (1.0 + option_spread_cost * 0.5)
    cash_bal = max(0.0, nav - opt_cost)
    prev_nav = units * opt_val + cash_bal

    for i in range(s0 + 1, n):
        rem_days -= 1
        iv_now = est_iv(i)
        cur_opt = bs_call_price(price_closes[i], strike, max(1, rem_days) / 252.0, cash_rf_annual, iv_now, div_yield_annual)
        cash_bal *= 1.0 + d_cash
        cur_nav = units * cur_opt + cash_bal

        if (initial_dte_days - rem_days) >= roll_every_days:
            proceeds = units * cur_opt * (1.0 - option_spread_cost * 0.5)
            cur_nav = cash_bal + proceeds
            strike = price_closes[i] * strike_moneyness
            rem_days = initial_dte_days
            new_opt = bs_call_price(price_closes[i], strike, rem_days / 252.0, cash_rf_annual, iv_now, div_yield_annual)
            units = cur_nav / price_closes[i]
            cost_new = units * new_opt * (1.0 + option_spread_cost * 0.5)
            if cost_new > cur_nav * 0.60:
                scale = (cur_nav * 0.60) / cost_new
                units *= scale
                cost_new *= scale
            cash_bal = max(0.0, cur_nav - cost_new)
            cur_nav = units * new_opt + cash_bal
            rolls += 1

        port_rets.append(cur_nav / prev_nav - 1.0)
        prem_shares.append(min(1.0, (units * cur_opt) / max(1e-9, cur_nav)))
        prev_nav = cur_nav

    res = summarize_daily_returns(port_rets, prem_shares, rolls)
    res["avg_premium_alloc_pct"] = res["avg_exposure_pct"]
    return res


# ---------------------------------------------------------------------------
# Database loaders & QuantConnect Free Web IDE Algorithm Emitter
# ---------------------------------------------------------------------------


def load_benchmark_bars(conn: sqlite3.Connection, series: str) -> PriceBars:
    rows = conn.execute(
        "SELECT d, value FROM us_benchmarks WHERE series = ? AND value > 0 ORDER BY d",
        (series,),
    ).fetchall()
    return PriceBars(name=series, dates=[str(r[0]) for r in rows], closes=[float(r[1]) for r in rows])


def _scaled_ohlc(
    o_r: float | None,
    h_r: float | None,
    l_r: float | None,
    c_r: float,
    a_r: float,
) -> tuple[float, float, float, float]:
    """以 adj_close / close 等比例縮放日內開高低收，保留日內相對位置（如 IBS）並對齊總報酬路徑。"""
    scale = float(a_r) / float(c_r)
    c_v = float(a_r)
    o_v = float(o_r) * scale if o_r is not None and o_r > 0 else c_v
    h_raw = float(h_r) * scale if h_r is not None and h_r > 0 else max(o_v, c_v)
    l_raw = float(l_r) * scale if l_r is not None and l_r > 0 else min(o_v, c_v)
    return o_v, max(h_raw, o_v, c_v), min(l_raw, o_v, c_v), c_v


def load_us_price_bars(
    conn: sqlite3.Connection,
    symbol: str,
    *,
    sources: tuple[str, ...] = ("tiingo", "yahoo"),
) -> PriceBars | None:
    """自 us_prices 載入單一標的（如 SPY / QQQ）之雙源合併還原 OHLC（同日 tiingo 優先）。"""
    if not sources:
        return None
    ph = ",".join("?" for _ in sources)
    rows = conn.execute(
        f"SELECT d, open, high, low, close, adj_close FROM us_prices "
        f"WHERE symbol = ? AND source IN ({ph}) AND close > 0 AND adj_close > 0 "
        f"ORDER BY d, CASE WHEN source='tiingo' THEN 0 ELSE 1 END",
        (symbol.strip().upper(), *sources),
    ).fetchall()
    seen: set[str] = set()
    pts: list[tuple[str, float, float, float, float]] = []
    for d, o_r, h_r, l_r, c_r, a_r in rows:
        ds = str(d)
        if ds in seen:
            continue
        seen.add(ds)
        o_v, h_v, l_v, c_v = _scaled_ohlc(o_r, h_r, l_r, float(c_r), float(a_r))
        pts.append((ds, o_v, h_v, l_v, c_v))
    if not pts:
        return None
    return PriceBars(
        name=symbol.strip().upper(),
        dates=[x[0] for x in pts],
        opens=[x[1] for x in pts],
        highs=[x[2] for x in pts],
        lows=[x[3] for x in pts],
        closes=[x[4] for x in pts],
    )


def load_pit_stock_data(
    conn: sqlite3.Connection,
    index_codes: tuple[str, ...] = ("NDX", "SOX"),
    *,
    sources: tuple[str, ...] = ("tiingo", "yahoo"),
) -> tuple[dict[str, list[tuple[str, str]]], dict[str, PriceBars]]:
    """載入指定指數 PIT 成員區間與 us_prices（tiingo + yahoo 雙源合併，同日 tiingo 優先）還原 OHLC。"""
    ph = ",".join("?" for _ in index_codes)
    m_rows = conn.execute(
        f"SELECT symbol, start_date, COALESCE(end_date, '9999-12-31') "
        f"FROM us_index_members WHERE index_code IN ({ph}) ORDER BY symbol, start_date",
        index_codes,
    ).fetchall()
    intervals: dict[str, list[tuple[str, str]]] = {}
    for sym, s_d, e_d in m_rows:
        intervals.setdefault(str(sym).upper(), []).append((str(s_d), str(e_d)))

    if not sources:
        return intervals, {}
    src_ph = ",".join("?" for _ in sources)
    p_rows = conn.execute(
        f"SELECT symbol, d, open, high, low, close, adj_close FROM us_prices "
        f"WHERE source IN ({src_ph}) AND close > 0 AND adj_close > 0 "
        f"ORDER BY symbol, d, CASE WHEN source='tiingo' THEN 0 ELSE 1 END",
        sources,
    ).fetchall()
    grouped: dict[str, list[tuple[str, float, float, float, float]]] = {}
    seen_day: set[tuple[str, str]] = set()
    for sym, d, o_r, h_r, l_r, c_r, a_r in p_rows:
        key = (str(sym).upper(), str(d))
        if key in seen_day:
            continue
        seen_day.add(key)
        o_v, h_v, l_v, c_v = _scaled_ohlc(o_r, h_r, l_r, float(c_r), float(a_r))
        grouped.setdefault(key[0], []).append((key[1], o_v, h_v, l_v, c_v))

    bars: dict[str, PriceBars] = {}
    for sym, pts in grouped.items():
        if len(pts) < 60:
            continue
        bars[sym] = PriceBars(
            name=sym,
            dates=[x[0] for x in pts],
            opens=[x[1] for x in pts],
            highs=[x[2] for x in pts],
            lows=[x[3] for x in pts],
            closes=[x[4] for x in pts],
        )
    return intervals, bars


def emit_quantconnect_web_algorithm() -> str:
    """回傳即貼即跑之 QuantConnect 免費網頁版 QCAlgorithm（全美股高流動性含已併購／下市股之兩階段 FIP 動能對照版）。"""
    return '''# QuantConnect Free Cloud IDE Ready-to-Run Script (Zero API Token Required)
# Cross-validates Alpha Architect Two-Stage Frog-in-the-Pan (FIP) Quality Momentum x Stage 2
# on Survivorship-Bias-Free US Liquid Equities (top 120 by dollar volume, incl. M&A & delisted tickers;
# note: uses QC dynamic liquid universe as a survivorship-free proxy rather than exact NDX membership).
from AlgorithmImports import *


class UAnalyzeSurvivorshipFreeFipMomentum(QCAlgorithm):
    def initialize(self) -> None:
        self.set_start_date(2007, 1, 1)
        self.set_end_date(2026, 11, 1)
        self.set_cash(100000)
        self.universe_settings.resolution = Resolution.DAILY
        self.universe_settings.data_normalization_mode = DataNormalizationMode.TOTAL_RETURN
        self.top_n = 10
        self.max_single_weight = 0.15
        self._rebalance_due = True
        self.add_universe(self._select_liquid_universe)
        self.qqq = self.add_equity("QQQ", Resolution.DAILY).symbol
        self.set_benchmark(self.qqq)
        self.schedule.on(
            self.date_rules.month_start(self.qqq),
            self.time_rules.after_market_open(self.qqq, 5),
            self._flag_rebalance,
        )

    def _flag_rebalance(self) -> None:
        self._rebalance_due = True

    def _select_liquid_universe(self, coarse: list[CoarseFundamental]) -> list[Symbol]:
        if not self._rebalance_due:
            return Universe.UNCHANGED
        filtered = [x for x in coarse if x.has_fundamental_data and x.price > 10 and x.dollar_volume > 25_000_000]
        filtered.sort(key=lambda x: x.dollar_volume, reverse=True)
        return [x.symbol for x in filtered[:120]]

    def on_data(self, data: Slice) -> None:
        for kvp in data.delistings:
            if kvp.value.type == DelistingType.DELISTED and self.portfolio[kvp.key].invested:
                self.liquidate(kvp.key, "Delisted")

        if not self._rebalance_due:
            return
        self._rebalance_due = False

        active_syms = [s for s in self.active_securities.keys if s != self.qqq]
        if not active_syms:
            return
        hist = self.history(active_syms, 255, Resolution.DAILY)
        if hist.empty:
            return

        pool: list[tuple[float, float, Symbol]] = []
        for sym in active_syms:
            if sym not in hist.index.get_level_values(0):
                continue
            closes = hist.loc[sym]["close"].dropna().tolist()
            if len(closes) < 253:
                continue
            c_now = closes[-1]
            sma50 = sum(closes[-50:]) / 50.0
            sma150 = sum(closes[-150:]) / 150.0
            sma200 = sum(closes[-200:]) / 200.0
            sma200_prev = sum(closes[-220:-20]) / 200.0
            hi252 = max(closes[-252:])
            lo252 = min(closes[-252:])
            if not (c_now > sma50 > sma150 > sma200 > sma200_prev and c_now >= 1.25 * lo252 and c_now >= 0.75 * hi252):
                continue
            pret = closes[-22] / closes[-253] - 1.0
            if pret <= 0:
                continue
            pos_d = sum(1 for k in range(len(closes) - 252, len(closes) - 21) if closes[k] > closes[k - 1])
            neg_d = sum(1 for k in range(len(closes) - 252, len(closes) - 21) if closes[k] < closes[k - 1])
            id_val = (neg_d - pos_d) / 231.0
            pool.append((pret, id_val, sym))

        pool.sort(key=lambda x: x[0], reverse=True)
        shortlist = pool[: max(self.top_n * 2, len(pool) // 2)]
        shortlist.sort(key=lambda x: x[1])
        chosen = [sym for _p, _id, sym in shortlist[: self.top_n]]
        chosen_set = set(chosen)

        for kvp in self.portfolio:
            if kvp.value.invested and kvp.key not in chosen_set:
                self.liquidate(kvp.key)

        if chosen:
            w = min(self.max_single_weight, 0.98 / len(chosen))
            for sym in chosen:
                self.set_holdings(sym, w)
'''


def run_benchmark_suite(conn: sqlite3.Connection) -> dict[str, Any]:
    sp = load_benchmark_bars(conn, "SP500TR")
    nd = load_benchmark_bars(conn, "XNDX")
    common_dates = sorted(set(sp.dates) & set(nd.dates))
    if len(common_dates) <= 260:
        raise ValueError(f"共同交易日不足 261 日（實得 {len(common_dates)} 日），無法執行基準回測組")
    sp_lk = dict(zip(sp.dates, sp.closes, strict=False))
    nd_lk = dict(zip(nd.dates, nd.closes, strict=False))
    aligned = {
        "SP500TR": [sp_lk[d] for d in common_dates],
        "XNDX": [nd_lk[d] for d in common_dates],
    }
    sp_aligned = PriceBars("SP500TR", common_dates, aligned["SP500TR"])
    nd_aligned = PriceBars("XNDX", common_dates, aligned["XNDX"])

    out: dict[str, Any] = {
        "span": f"{common_dates[260]} ~ {common_dates[-1]} ({len(common_dates) - 260} trading days)",
        "note_ibs": "Quantitativo IBS 需高低價 OHLC，請先執行 us_universe --sync-yahoo 載入 SPY/QQQ OHLC",
        "BH_SP500TR": evaluate_weight_series(sp_aligned, [1.0] * len(common_dates), execution="t1_close", cost_one_way=0.0),
        "BH_XNDX": evaluate_weight_series(nd_aligned, [1.0] * len(common_dates), execution="t1_close", cost_one_way=0.0),
        "ROB_CARVER_EWMAC_VOL18_SP500": evaluate_weight_series(
            sp_aligned, weights_carver_ewmac_vol(sp_aligned.closes, target_vol=0.18, max_leverage=1.0), execution="t1_close"
        ),
        "ROB_CARVER_EWMAC_VOL22_XNDX": evaluate_weight_series(
            nd_aligned, weights_carver_ewmac_vol(nd_aligned.closes, target_vol=0.22, max_leverage=1.0), execution="t1_close"
        ),
        "ALLOCATE_DUAL_MOM_VOL18_1X": simulate_dual_momentum_taa(
            common_dates, aligned, target_vol=0.18, max_leverage=1.0, spring_confirm_days=1
        ),
        "ALLOCATE_DUAL_MOM_SPRING3D_1X": simulate_dual_momentum_taa(
            common_dates, aligned, target_vol=0.18, max_leverage=1.0, spring_confirm_days=3
        ),
        "ROBOTWEALTH_TURN_OF_MONTH_SP500": evaluate_weight_series(
            sp_aligned, weights_turn_of_month(common_dates), execution="t1_close"
        ),
        "FUTUREMAN_LEAPS_30PCT_70TBILL_SP500": simulate_deep_itm_leaps_replacement(
            sp_aligned.closes, div_yield_annual=0.018
        ),
        "FUTUREMAN_LEAPS_30PCT_70TBILL_XNDX": simulate_deep_itm_leaps_replacement(
            nd_aligned.closes, div_yield_annual=0.008
        ),
    }

    etf_ohlc_results: dict[str, Any] = {}
    for etf_sym, t_vol in (("SPY", 0.16), ("QQQ", 0.22)):
        eb = load_us_price_bars(conn, etf_sym)
        if eb is None or len(eb.dates) <= 265:
            continue
        etf_ohlc_results[etf_sym] = {
            "span": f"{eb.dates[260]} ~ {eb.dates[-1]} ({len(eb.dates) - 260} trading days)",
            "BUY_AND_HOLD": evaluate_weight_series(
                eb, [1.0] * len(eb.dates), execution="t1_open", cost_one_way=0.0
            ),
            "QUANTITATIVO_IBS_LT_015": evaluate_weight_series(
                eb, weights_quantitativo_ibs(eb), execution="t1_open", cost_one_way=0.0005
            ),
            "ROB_CARVER_EWMAC_VOL": evaluate_weight_series(
                eb,
                weights_carver_ewmac_vol(eb.closes, target_vol=t_vol, max_leverage=1.0),
                execution="t1_open",
                cost_one_way=0.0005,
            ),
            "CARVER_EWMAC_PLUS_IBS_1X": evaluate_weight_series(
                eb,
                weights_carver_ibs_combo(eb, target_vol=t_vol, max_leverage=1.0),
                execution="t1_open",
                cost_one_way=0.0005,
            ),
        }
    if etf_ohlc_results:
        out["note_ibs"] = f"已自 us_prices 載入真實 OHLC 實算 Quantitativo IBS 與 Carver+IBS 合體版：{sorted(etf_ohlc_results)}"
        out["etf_ohlc_strategies"] = etf_ohlc_results
        if "SPY" in etf_ohlc_results:
            out["SPY_QUANTITATIVO_IBS"] = etf_ohlc_results["SPY"]["QUANTITATIVO_IBS_LT_015"]
            out["SPY_CARVER_IBS_COMBO_1X"] = etf_ohlc_results["SPY"]["CARVER_EWMAC_PLUS_IBS_1X"]
        if "QQQ" in etf_ohlc_results:
            out["QQQ_QUANTITATIVO_IBS"] = etf_ohlc_results["QQQ"]["QUANTITATIVO_IBS_LT_015"]
            out["QQQ_CARVER_IBS_COMBO_1X"] = etf_ohlc_results["QQQ"]["CARVER_EWMAC_PLUS_IBS_1X"]
    return out


def run_pit_suite(
    conn: sqlite3.Connection,
    index_codes: tuple[str, ...] = ("NDX", "SOX"),
    *,
    start_date: str = "2005-01-03",
    end_date: str | None = None,
) -> dict[str, Any]:
    """於 us_market.db 雙源合併（Tiingo 下市股優先 ＋ Yahoo 存活股）執行 FIP 與 RS 兩套 PIT 輪動、-30% 壓力測試與無倖存者覆蓋檢核。"""
    intervals, bars = load_pit_stock_data(conn, index_codes)
    pit_syms = set(intervals.keys())
    covered_pit = len(pit_syms & set(bars.keys()))
    if covered_pit < 10:
        return {
            "status": "insufficient_local_us_prices",
            "total_pit_symbols": len(pit_syms),
            "priced_pit_symbols": covered_pit,
            "coverage_pct": round((covered_pit / max(1, len(pit_syms))) * 100.0, 1),
            "hint": "請先執行 us_universe --sync-yahoo 與 --sync-tiingo 補入個股日 K，或使用 --emit-qc 於 QuantConnect 免費網頁版驗證",
        }

    spy_bars = load_us_price_bars(conn, "SPY")
    nd = load_benchmark_bars(conn, "XNDX")
    cal_dates = sorted(set(nd.dates) | (set(spy_bars.dates) if spy_bars is not None else set()))
    if not cal_dates:
        cal_dates = sorted({d for b in bars.values() for d in b.dates})
    eff_end = end_date or cal_dates[-1]

    # 統計真實 PIT 股日覆蓋率與雙源來源組成
    bar_date_sets = {sym: set(b.dates) for sym, b in bars.items()}
    pit_total_sd = 0
    pit_cov_sd = 0
    eval_dates = [d for d in cal_dates if start_date <= d <= eff_end]
    for d in eval_dates:
        for sym, spans in intervals.items():
            if any(s_d <= d < e_d for s_d, e_d in spans):
                pit_total_sd += 1
                if sym in bar_date_sets and d in bar_date_sets[sym]:
                    pit_cov_sd += 1

    source_counts = {
        str(src): int(cnt)
        for src, cnt in conn.execute(
            "SELECT source, COUNT(DISTINCT symbol) FROM us_prices GROUP BY source ORDER BY source"
        ).fetchall()
    }

    import datetime as _dt

    panel_start = (_dt.date.fromisoformat(start_date) - _dt.timedelta(days=60)).isoformat()
    provider = _uu.CombinedUsPriceProvider(conn)
    panel = provider.get_prices(sorted(pit_syms), panel_start, eff_end)
    surv_reports: dict[str, Any] = {}
    for idx_code in index_codes:
        chk = _uu.survivorship_check(conn, idx_code, panel, start_date, eff_end, tolerance_days=45)
        surv_reports[idx_code] = {
            "removed": chk["removed"],
            "found": chk["found"],
            "ratio": round(chk["ratio"], 4) if chk["ratio"] is not None else None,
            "missing_count": len(chk["missing"]),
            "missing_sample": chk["missing"][:15],
            "panel_dead": chk["panel_dead"],
            "panel_delistings": chk["panel_delistings"],
            "warnings": chk["warnings"],
        }

    fip_base = simulate_pit_fip_momentum_rotation(
        cal_dates, intervals, bars, use_fip_quality=True, terminal_haircut=0.10,
        start_date=start_date, end_date=eff_end,
    )
    fip_m30 = simulate_pit_fip_momentum_rotation(
        cal_dates, intervals, bars, use_fip_quality=True, terminal_haircut=0.30,
        start_date=start_date, end_date=eff_end,
    )
    rs_base = simulate_pit_fip_momentum_rotation(
        cal_dates, intervals, bars, use_fip_quality=False, terminal_haircut=0.10,
        start_date=start_date, end_date=eff_end,
    )
    rs_m30 = simulate_pit_fip_momentum_rotation(
        cal_dates, intervals, bars, use_fip_quality=False, terminal_haircut=0.30,
        start_date=start_date, end_date=eff_end,
    )

    bm_xndx = None
    if nd.dates:
        nd_sub_idx = [i for i, d in enumerate(nd.dates) if start_date <= d <= eff_end]
        if len(nd_sub_idx) > 10:
            nd_sub = PriceBars(
                "XNDX",
                [nd.dates[i] for i in nd_sub_idx],
                [nd.closes[i] for i in nd_sub_idx],
            )
            bm_xndx = evaluate_weight_series(
                nd_sub, [1.0] * len(nd_sub.dates), execution="t1_close", cost_one_way=0.0, start_idx=2
            )

    return {
        "status": "ok",
        "indexes": list(index_codes),
        "span": f"{eval_dates[0]} ~ {eval_dates[-1]}" if eval_dates else f"{start_date} ~ {eff_end}",
        "total_pit_symbols": len(pit_syms),
        "priced_pit_symbols": covered_pit,
        "coverage_pct": round((covered_pit / max(1, len(pit_syms))) * 100.0, 1),
        "pit_stock_day_coverage_pct": round((pit_cov_sd / max(1, pit_total_sd)) * 100.0, 2),
        "source_symbol_counts": source_counts,
        "survivorship_check": surv_reports,
        "benchmark_xndx": bm_xndx,
        "fip_rotation": fip_base,
        "fip_rotation_haircut_30pct": fip_m30,
        "rs_rotation": rs_base,
        "rs_rotation_haircut_30pct": rs_m30,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="UAnalyze 美股一線實戰派策略實證與 QC 對照引擎")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run-benchmarks", action="store_true", help="於本機 us_market.db 執行美股宏觀實戰派策略對決（含 SPY/QQQ IBS 與 Carver 合體版）")
    g.add_argument("--run-pit", action="store_true", help="於本機 us_market.db us_prices（Tiingo+Yahoo 雙源）執行 PIT 個股 FIP 與 RS 輪動")
    g.add_argument("--emit-qc", action="store_true", help="輸出 QuantConnect 免費網頁版即貼即跑含下市股驗證腳本")
    ap.add_argument("--index", default="NDX,SOX", help="搭配 --run-pit 指定指數宇宙（預設 NDX,SOX）")
    ap.add_argument("--start", default="2005-01-03", help="搭配 --run-pit 指定回測起始日（預設 2005-01-03）")
    ap.add_argument("--end", default=None, help="搭配 --run-pit 指定回測結束日（預設最新可用交易日）")
    ap.add_argument("--db", default=None, help="指定 us_market.db 路徑")
    args = ap.parse_args(argv)

    if args.emit_qc:
        print(emit_quantconnect_web_algorithm())
        return 0

    db_path = Path(args.db) if args.db else DEFAULT_US_DB
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        if args.run_benchmarks:
            out = run_benchmark_suite(conn)
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        idx_tuple = tuple(x.strip().upper() for x in str(args.index).split(",") if x.strip())
        out = run_pit_suite(conn, idx_tuple, start_date=args.start, end_date=args.end)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
