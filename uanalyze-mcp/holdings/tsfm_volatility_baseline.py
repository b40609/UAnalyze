"""UAnalyze 6.0 v14 時間序列波動率與月營收季節性基準引擎（TSFM 實證護欄架構）。

設計原則（基於 2025–2026 TSFM 金融實證邊界）：
1. 嚴格禁止將時間序列基礎模型用於「零樣本預測股價方向」（2026 實證顯示通用 TSFM 預測報酬方向 R² 為負、近乎隨機）。
2. 僅將時間序列模型限定於兩個已證實具超額價值的任務：
   (A) 已實現波動率區間預測（多期間已實現波動率固定權重基準，並保留 Chronos-2 / Moirai 2.0 選配外掛介面），用於動態量化部位風險與區間寬度。
   (B) 強季節性月度營收基準分位數（乘性季節性分解＋阻尼趨勢＋無母數殘差覆蓋區間），消除農曆年與旺季錯覺，輸出當月去季節性意外 Z-Score。
"""
from __future__ import annotations

import math
import statistics
from typing import Any, Callable


def _quantile(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    q_c = max(0.0, min(1.0, float(q)))
    pos = q_c * (len(s) - 1)
    lo = int(math.floor(pos))
    hi = min(len(s) - 1, lo + 1)
    frac = pos - lo
    return float(s[lo] * (1.0 - frac) + s[hi] * frac)


def forecast_realized_volatility_baseline(
    closes: list[float],
    *,
    horizon_days: int = 20,
    tsfm_backend: Callable[[list[float], int], dict[str, float]] | None = None,
) -> dict[str, Any]:
    """預測未來 N 日年化已實現波動率分位數（p10/p50/p90），嚴格不預測股價方向。"""
    clean = [float(c) for c in closes if c is not None and math.isfinite(float(c)) and float(c) > 0]
    if len(clean) < 25:
        return {
            "ok": False,
            "error": f"收盤價樣本僅 {len(clean)} 日，不足 25 日無法估計 HAR-RV 波動率基準",
            "direction_prediction_prohibited": True,
        }

    log_rets = [math.log(clean[i] / clean[i - 1]) for i in range(1, len(clean))]
    ann = math.sqrt(252.0)

    def _rv(window: int) -> float:
        sub = log_rets[-min(window, len(log_rets)):]
        if len(sub) < 2:
            return 0.25
        return statistics.pstdev(sub) * ann

    rv_5d = _rv(5)
    rv_20d = _rv(20)
    rv_60d = _rv(60)

    # 滾動 20 日已實現波動率序列（供殘差分位數與選配 TSFM 外掛使用）
    rolling_rv20: list[float] = []
    if len(log_rets) >= 20:
        for i in range(20, len(log_rets) + 1):
            w = log_rets[i - 20 : i]
            rolling_rv20.append(statistics.pstdev(w) * ann)

    # 固定啟發式權重（0.35 / 0.40 / 0.25）。Corsi (2009) HAR-RV 的係數是對日／週／月已實現波動率做迴歸估出來的，
    # 沒有「經典固定權重」；這裡沒有估計係數，也沒有驗證過覆蓋率，只能當粗略基準。
    engine_used = "har_rv_conformal_baseline"
    p50 = 0.35 * rv_5d + 0.40 * rv_20d + 0.25 * rv_60d

    # 若有選配本地 TSFM（例如 Chronos-2 / Moirai 2.0）外掛，僅注入波動率序列
    if tsfm_backend is not None and len(rolling_rv20) >= 10:
        try:
            ext = tsfm_backend(rolling_rv20, horizon_days)
            if isinstance(ext, dict) and ext.get("p50") is not None:
                cand_p50 = float(ext["p50"])
                cand_p10 = float(ext.get("p10", cand_p50 * 0.72)) if ext.get("p10") is not None else cand_p50 * 0.72
                cand_p90 = float(ext.get("p90", cand_p50 * 1.35)) if ext.get("p90") is not None else cand_p50 * 1.35
                if all(math.isfinite(x) for x in (cand_p10, cand_p50, cand_p90)) and 0 < cand_p10 <= cand_p50 <= cand_p90:
                    p50 = max(0.03, cand_p50)
                    p10 = min(p50, max(0.02, cand_p10))
                    p90 = max(p50, cand_p90)
                    engine_used = str(ext.get("engine") or "tsfm_volatility_plugin")
                else:
                    p10 = p90 = None
            else:
                p10 = p90 = None
        except Exception:
            p10 = p90 = None
    else:
        p10 = p90 = None

    if p10 is None or p90 is None:
        # 以歷史滾動波動率殘差建立無母數分位數上下界
        if len(rolling_rv20) >= 15:
            diffs = [rolling_rv20[i] - rolling_rv20[i - 1] for i in range(1, len(rolling_rv20))]
            scale = math.sqrt(max(1.0, horizon_days / 5.0))
            p10 = min(p50, max(0.04 if p50 >= 0.04 else 0.0, p50 + _quantile(diffs, 0.10) * scale))
            p90 = max(p50 + 0.03, p50 + _quantile(diffs, 0.90) * scale)
        else:
            p10 = min(p50, max(0.04 if p50 >= 0.04 else 0.0, p50 * 0.75))
            p90 = max(p50 + 0.03, p50 * 1.30)

    # 波動率體制分級
    if p50 >= 0.50:
        vol_regime = "crisis_vol_spike"
        vol_label = "極端高波動警戒（年化 > 50%）"
    elif p50 >= 0.35:
        vol_regime = "elevated_vol"
        vol_label = "偏高波動態（年化 35%–50%）"
    elif p50 <= 0.18:
        vol_regime = "low_vol_calm"
        vol_label = "低波動平穩態（年化 <= 18%）"
    else:
        vol_regime = "normal_vol"
        vol_label = "常態波動區間（年化 18%–35%）"

    return {
        "ok": True,
        "engine": engine_used,
        "direction_prediction_prohibited": True,
        "horizon_days": int(horizon_days),
        "sample_days": len(clean),
        "rv_5d_pct": round(rv_5d * 100.0, 2),
        "rv_20d_pct": round(rv_20d * 100.0, 2),
        "rv_60d_pct": round(rv_60d * 100.0, 2),
        "forecast_vol_p10_pct": round(p10 * 100.0, 2),
        "forecast_vol_p50_pct": round(p50 * 100.0, 2),
        "forecast_vol_p90_pct": round(p90 * 100.0, 2),
        "vol_regime": vol_regime,
        "vol_label": vol_label,
        "method_note": "固定權重多期間已實現波動率基準；權重非迴歸估計，P10/P90 未經覆蓋率驗證",
    }


def _next_ym(ym: str, step: int) -> str:
    y, m = int(ym[:4]), int(ym[5:7])
    total = (y * 12 + (m - 1)) + step
    return f"{total // 12:04d}-{(total % 12) + 1:02d}"


def forecast_revenue_seasonality_baseline(
    monthly_revenues: list[tuple[str, float]],
    *,
    horizon_months: int = 3,
    tsfm_backend: Callable[[list[float], int], list[dict[str, float]]] | None = None,
) -> dict[str, Any]:
    """乘性季節性分解＋阻尼趨勢預測未來 1–3 個月營收基線區間與當月去季節性意外 Z-Score。"""
    pts: list[tuple[str, float]] = []
    for ym, val in monthly_revenues:
        if val is None or not math.isfinite(float(val)) or float(val) <= 0:
            continue
        s_ym = str(ym or "").strip()[:7]
        if len(s_ym) == 7 and s_ym[4] == "-" and s_ym[:4].isdigit() and s_ym[5:7].isdigit():
            m_chk = int(s_ym[5:7])
            if 1 <= m_chk <= 12:
                pts.append((s_ym, float(val)))
    pts.sort(key=lambda x: x[0])

    if len(pts) < 12:
        return {
            "ok": False,
            "error": f"月營收樣本僅 {len(pts)} 個月，不足 12 個月無法估計完整季節性因子",
            "direction_prediction_prohibited": True,
        }

    # 計算各日曆月（01..12）相對移動平均之乘性季節性因子
    all_vals = [v for _, v in pts]
    overall_mean = statistics.mean(all_vals)
    month_ratios: dict[int, list[float]] = {m: [] for m in range(1, 13)}
    for idx, (ym, val) in enumerate(pts):
        m_num = int(ym[5:7])
        lo = max(0, idx - 5)
        hi = min(len(pts), idx + 7)
        local_avg = statistics.mean(all_vals[lo:hi]) if (hi > lo) else overall_mean
        if local_avg > 0:
            month_ratios[m_num].append(val / local_avg)

    raw_factors = {m: (statistics.mean(rs) if rs else 1.0) for m, rs in month_ratios.items()}
    norm_f = statistics.mean(raw_factors.values()) or 1.0
    seasonal_factors_exact = {m: max(1e-6, v / norm_f) for m, v in raw_factors.items()}
    seasonal_factors = {m: round(v, 4) for m, v in seasonal_factors_exact.items()}

    # 去季節性序列（Deseasonalized level）與阻尼月趨勢
    deseas = [val / seasonal_factors_exact[int(ym[5:7])] for ym, val in pts]
    recent_level = statistics.mean(deseas[-3:])
    if len(deseas) >= 12:
        # 兩個 3 個月視窗的中心相距幾個月，就開幾次方：[-12:-9] 對 [-3:] 連續無缺月時是 9 個月，不是 12
        month_idx = [int(ym[:4]) * 12 + int(ym[5:7]) for ym, _ in pts]
        gap_months = statistics.mean(month_idx[-3:]) - statistics.mean(month_idx[-12:-9])
        window_growth = (statistics.mean(deseas[-3:]) / max(1e-6, statistics.mean(deseas[-12:-9]))) - 1.0
        # 阻尼月成長（避免極端爆發外推失真，限幅每月 -3% ~ +3%）
        monthly_drift = max(-0.03, min(0.03, ((1.0 + max(-0.5, min(1.5, window_growth))) ** (1.0 / gap_months)) - 1.0))
    else:
        monthly_drift = 0.0

    # 計算去季節性相對殘差（供 p10/p90 覆蓋帶與最新月意外 Z-Score）
    rel_errors: list[float] = []
    for i in range(3, len(deseas)):
        # 前 3 個月平均的中心在 i-2，推到第 i 月是 2 個月
        pred_i = statistics.mean(deseas[i - 3 : i]) * (1.0 + monthly_drift) ** 2
        if pred_i > 0:
            rel_errors.append((deseas[i] - pred_i) / pred_i)

    err_std = statistics.pstdev(rel_errors) if len(rel_errors) >= 6 else 0.12
    latest_err = rel_errors[-1] if rel_errors else 0.0
    surprise_z = (latest_err / err_std) if err_std > 1e-6 else 0.0
    q10_err = _quantile(rel_errors, 0.10) if rel_errors else -0.15
    q90_err = _quantile(rel_errors, 0.90) if rel_errors else 0.15
    q10_err, q90_err = min(0.0, q10_err), max(0.0, q90_err)  # 區間必須包住 p50

    last_ym = pts[-1][0]
    engine_used = "multiplicative_seasonal_damped_baseline"
    forecasts: list[dict[str, Any]] = []

    if tsfm_backend is not None:
        try:
            ext_fc = tsfm_backend(all_vals, horizon_months)
            if isinstance(ext_fc, list) and len(ext_fc) >= horizon_months:
                engine_used = "tsfm_revenue_seasonality_plugin"
                for h in range(1, horizon_months + 1):
                    item = ext_fc[h - 1]
                    tgt_ym = _next_ym(last_ym, h)
                    forecasts.append({
                        "ym": tgt_ym,
                        "seasonal_factor": seasonal_factors[int(tgt_ym[5:7])],
                        "p10": round(float(item["p10"]), 2),
                        "p50": round(float(item["p50"]), 2),
                        "p90": round(float(item["p90"]), 2),
                    })
        except Exception:
            forecasts = []

    if not forecasts:
        for h in range(1, horizon_months + 1):
            tgt_ym = _next_ym(last_ym, h)
            sf = seasonal_factors[int(tgt_ym[5:7])]
            # recent_level 是最近 3 個月平均，中心在最新月的前 1 個月，所以第 h 個月要推 h+1 步
            base_h = recent_level * ((1.0 + monthly_drift) ** (h + 1)) * sf
            forecasts.append({
                "ym": tgt_ym,
                "seasonal_factor": sf,
                "p10": round(max(0.0, base_h * (1.0 + q10_err)), 2),
                "p50": round(base_h, 2),
                "p90": round(base_h * (1.0 + q90_err), 2),
            })

    return {
        "ok": True,
        "engine": engine_used,
        "direction_prediction_prohibited": True,
        "latest_ym": last_ym,
        "sample_months": len(pts),
        "latest_deseasonalized_surprise_z": round(surprise_z, 3),
        "monthly_damped_drift_pct": round(monthly_drift * 100.0, 2),
        "forecasts": forecasts,
    }
