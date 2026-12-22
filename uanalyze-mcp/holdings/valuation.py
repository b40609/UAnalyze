"""UAnalyze 5.0 Stage 2：互動式反推 DCF 驅動因子沙盒 × 兩業務分段估值與 TAM 飽和度引擎。

解決「靜態 DCF 給死數字、同事不信假設就吵不完」以及「舊業務＋新規格業務該不該 Re-rating」兩大核心痛點：
1. what_if_dcf：自動載入本機全市場財報與評價，允許使用者直接調整
   「營收年成長率、目標毛利率變動、營業費用率變動、WACC 折現率、第 6～10 年成長 g2、永續成長 gt」，
   即時重算新基準 EPS、DCF 估值、終值佔比、現價反推隱含成長率、同業歷史基準率（Base-Rate）與 5×5 敏感度矩陣。
2. two_segment_valuation（對齊方法庫第 39、40 節）：
   將「成熟既有業務（給予保守倍數）」與「新成長業務（滲透率／ASP／TAM 天花板＋飽和度檢驗）」分拆加總（SOTP），
   並列對比「單一歷史平均 PE 估值 vs 兩段式重估估值」。

嚴格遵守：零買賣推介禁語、零 LaTeX 數學語法、100% 確定性純 Python 計算。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.valuation --code 3324 --rev-cagr 20 --delta-gm 2.0 --wacc 10
  python -X utf8 -m holdings.valuation --segment --legacy-eps 15 --legacy-pe 12 --new-eps 10 --new-growth 30 --tam-share 25
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
import json
import statistics
import sys
from typing import Any

from .fundamentals import compute_stock_fundamental_profile
from .ontology import (
    _implied_growth_fcf_calibrated,
    classify_business_model,
    dcf_breakdown,
    dcf_fcf_calibrated_breakdown,
)
from .store import Store

DISCLAIMER = (
    "免責聲明：本估值驅動因子沙盒與分段試算完全為數學敏感度推演，結果高度取決於輸入假設，"
    "僅供檢驗股價隱含預期與同業基準率之用，不構成任何單一價位預估、買進或賣出建議。"
)


def _implied_growth_custom(price: float, eps: float, g2: float, r: float, gt: float) -> float | None:
    if not price or price <= 0 or not eps or eps <= 0 or r <= gt:
        return None
    lo, hi = -0.50, 1.50
    v_lo = dcf_breakdown(eps, lo, g2, r, gt)["total"]
    v_hi = dcf_breakdown(eps, hi, g2, r, gt)["total"]
    if v_lo is None or v_hi is None or v_lo > price or v_hi < price:
        return None
    for _ in range(70):
        mid = (lo + hi) / 2.0
        vm = dcf_breakdown(eps, mid, g2, r, gt)["total"]
        if vm is None:
            return None
        if vm < price:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2.0 * 100.0, 1)


def _industry_base_rate(store: Store, industry: str | None, target_growth_pct: float | None) -> dict[str, Any]:
    """用本機全市場最新累計營收年增分布計算同產業歷史基準率（有多少比例同業達到此增速）。"""
    if not industry or target_growth_pct is None:
        return {"available": False}
    rev_date = store.latest_date("revenue")
    if not rev_date:
        return {"available": False}
    samples = sorted(
        float(r["cum_yoy"])
        for r in store.db.execute("SELECT cum_yoy FROM revenue WHERE date=? AND industry=?", (rev_date, industry))
        if r["cum_yoy"] is not None and -80.0 <= float(r["cum_yoy"]) <= 300.0
    )
    if len(samples) < 5:
        return {"available": False}
    hit = sum(1 for x in samples if x >= target_growth_pct)
    pct = round(hit / len(samples) * 100.0, 1)
    p50 = round(statistics.median(samples), 1)
    q10 = statistics.quantiles(samples, n=10) if len(samples) >= 10 else None
    p90 = round(q10[-1], 1) if q10 else round(max(samples), 1)
    if pct <= 15.0:
        note = f"極端前段門檻：同產業（{industry}，{len(samples)} 家）僅 {pct}% 公司達到 >= {target_growth_pct}% 增速（中位 {p50}%、P90 {p90}%）。"
    elif pct <= 35.0:
        note = f"高標區間：同產業約 {pct}% 公司達到 >= {target_growth_pct}% 增速（中位 {p50}%），需確認市占或新規格壁壘。"
    else:
        note = f"常態可達成區：同產業有 {pct}% 公司達到 >= {target_growth_pct}% 增速（中位 {p50}%）。"
    return {
        "available": True,
        "industry": industry,
        "sample_size": len(samples),
        "target_growth_pct": target_growth_pct,
        "peers_reaching_pct": pct,
        "peer_median_pct": p50,
        "peer_p90_pct": p90,
        "assessment": note,
    }


def what_if_dcf(
    store: Store | None = None,
    *,
    code: str,
    rev_cagr_pct: float | None = None,
    delta_gm_pp: float = 0.0,
    delta_opex_pp: float = 0.0,
    wacc_pct: float = 10.0,
    g2_pct: float = 2.0,
    gt_pct: float = 2.0,
    custom_price: float | None = None,
    custom_base_eps: float | None = None,
) -> dict[str, Any]:
    """互動式反推 DCF 與業務驅動因子推演沙盒（毛利率／費用率／營收增速／WACC／g2 滑桿）。"""
    store = store or Store()
    code = str(code).strip()
    prof = compute_stock_fundamental_profile(store, code)
    fm = prof.get("fundamental_metrics") or {}
    rv = prof.get("revenue_metrics") or {}
    val = prof.get("valuation") or {}
    bm = prof.get("business_model") or classify_business_model(code, prof.get("industry"))
    if fm.get("sector_type") in ("fh", "bank", "ins", "sec") or bm.get("id") == "financial_capital":
        return {
            "ok": False,
            "code": code,
            "name": prof["name"],
            "industry": prof.get("industry"),
            "business_model": bm.get("label"),
            "error": (
                f"{code} {prof['name']} 屬於金融／保險／證券業（sector_type={fm.get('sector_type') or bm.get('id')}），"
                "不適用製造業 EPS／ROIC 現金流折現（DCF）沙盒，請改用股價淨值比－ROE（P/B-ROE）或股利折現模型（DDM）。"
            ),
        }

    # 1. 取得最新收盤價
    px_rows = store.series("market_quotes", code, 1) or store.series("prices", code, 1) or store.series("crash_prices", code, 1)
    price = float(custom_price) if custom_price is not None else (float(px_rows[-1]["close"]) if px_rows else None)

    # 2. 取得基準 EPS 與三率參數
    base_eps = float(custom_base_eps) if custom_base_eps is not None else fm.get("ttm_eps")
    eps_source = "使用者自訂基期 EPS" if custom_base_eps is not None else f"本機 MOPS 近四季 TTM EPS（{fm.get('fin_quarter') or '—'}）"
    if base_eps is None and price and val.get("pe") and val["pe"] > 0:
        base_eps = round(price / float(val["pe"]), 2)
        eps_source = f"最新收盤÷交易所本益比（{val['pe']} 倍）推算 TTM EPS"

    if base_eps is None or base_eps <= 0:
        return {
            "ok": False,
            "code": code,
            "name": prof["name"],
            "error": f"{code} {prof['name']} 目前無正值 TTM EPS（{base_eps}），DCF 沙盒不適用於虧損基期，請改用 PB 淨值比與轉盈里程碑評估。",
        }
    if wacc_pct <= gt_pct:
        return {"ok": False, "code": code, "error": f"折現率 WACC（{wacc_pct}%）必須大於永續成長率（{gt_pct}%）。"}

    # 3. 業務驅動因子調整：優先採用近四季 TTM 營益率（避免單季季節性扭曲）對本業 EPS 貢獻做槓桿縮放
    # 淨營益率變化 = delta_gm_pp - delta_opex_pp（費用率下降為負值 → 營益率上升）
    op_margin_base = fm.get("op_margin_ttm")
    op_margin_basis = "TTM 近四季營益率"
    if op_margin_base is None and fm.get("ttm_rev") and fm.get("ttm_op_inc") and fm["ttm_rev"] > 0:
        op_margin_base = round(fm["ttm_op_inc"] / fm["ttm_rev"] * 100.0, 2)
    if op_margin_base is None:
        op_margin_base = fm.get("op_margin_q")
        op_margin_basis = "最新單季營益率（缺完整 TTM 退路）"

    margin_shift_pp = round(delta_gm_pp - delta_opex_pp, 2)
    adjusted_eps = base_eps
    margin_note = "維持現行毛利率與營業費用率結構"
    margin_collapse_warning: str | None = None
    if margin_shift_pp != 0.0:
        if op_margin_base is not None and op_margin_base > 0:
            raw_new_om = op_margin_base + margin_shift_pp
            if raw_new_om <= 0:
                margin_collapse_warning = (
                    f"營益率壓力警訊：毛利與費用率調整後推估營益率為 {raw_new_om:.1f}%（<= 0%），"
                    "模型暫以 0.5% 下限試算，實務上恐面臨本業虧損。"
                )
            new_om = max(0.5, raw_new_om)
            ratio = new_om / op_margin_base
            purity_pct = fm.get("core_purity_pct")
            # 業外佔比偏高時，僅針對本業佔比部分套用營益率縮放，業外不跟毛利倍增
            if purity_pct is not None and (purity_pct < 80.0 or fm.get("non_op_trap")):
                core_share = max(0.0, min(1.0, purity_pct / 100.0))
                eff_mult = core_share * ratio + (1.0 - core_share)
                adjusted_eps = round(base_eps * eff_mult, 2)
                margin_note = (
                    f"以{op_margin_basis}由 {op_margin_base:.1f}% 推演至 {new_om:.1f}%（毛利 {delta_gm_pp:+.1f} 點、費用率 {delta_opex_pp:+.1f} 點）；"
                    f"因本業純度僅 {purity_pct:.1f}%，僅對本業部分套用槓桿（隔離業外），基期 EPS 由 {base_eps:.2f} → {adjusted_eps:.2f} 元（×{eff_mult:.2f}）"
                )
            else:
                adjusted_eps = round(base_eps * ratio, 2)
                margin_note = (
                    f"以{op_margin_basis}由 {op_margin_base:.1f}% 推演至 {new_om:.1f}%（毛利 {delta_gm_pp:+.1f} 點、費用率 {delta_opex_pp:+.1f} 點），"
                    f"基期每股獲利能力由 {base_eps:.2f} → {adjusted_eps:.2f} 元（×{ratio:.2f}）"
                )
        else:
            # 若為金融業或無營益率資料，保守註記無法換算毛利槓桿
            margin_note = "缺少一般業營益率基準，毛利率／費用率微調未套用至基期 EPS"

    # 4. 反推現價隱含未來 5 年成長率（同時算原始基期與調完毛利率後的隱含成長）
    r, g2, gt = wacc_pct / 100.0, g2_pct / 100.0, gt_pct / 100.0
    implied_base = _implied_growth_custom(price, base_eps, g2, r, gt) if price else None
    implied_after_margin = _implied_growth_custom(price, adjusted_eps, g2, r, gt) if price else None

    # 若未指定 rev_cagr_pct，預設採最新累計營收年增（夾在 -10%～30%）或 10%
    if rev_cagr_pct is not None:
        g1_pct = float(rev_cagr_pct)
        g1_src = "使用者指定拉桿增速"
    elif rv.get("cum_yoy") is not None:
        g1_pct = round(max(-10.0, min(30.0, float(rv["cum_yoy"]))), 1)
        g1_src = "預設帶入最新累計營收年增（夾在 -10%～30%）"
    else:
        g1_pct = 10.0
        g1_src = "無月營收基準，預設 10% 示範"

    # 5. 基準 vs 沙盒試算拆解 ＋ 雙軌評價對照（100% EPS 折現 vs ROIC 再投資校準 FCF 折現）
    bd_base = dcf_breakdown(base_eps, g1_pct / 100.0, g2, r, gt)
    bd_sim = dcf_breakdown(adjusted_eps, g1_pct / 100.0, g2, r, gt)
    sim_val = bd_sim["total"]
    vs_price_pct = round((sim_val / price - 1.0) * 100.0, 1) if (sim_val and price) else None

    roic_v = fm.get("roic_approx_pct")
    fcf_bd = dcf_fcf_calibrated_breakdown(
        adjusted_eps, g1_pct / 100.0, g2, r, gt, roic_pct=roic_v, business_model_id=bm["id"]
    )
    fcf_implied = (
        _implied_growth_fcf_calibrated(price, adjusted_eps, g2, r, gt, roic_pct=roic_v, business_model_id=bm["id"])
        if price else None
    )
    dual_track = {
        "eps_track_value": sim_val,
        "fcf_calibrated_value": fcf_bd["total"],
        "value_gap_pct": round((fcf_bd["total"] / sim_val - 1.0) * 100.0, 1) if (fcf_bd["total"] is not None and sim_val) else None,
        "fcf_implied_g1_pct": fcf_implied,
        "roic_used_pct": fcf_bd["roic_used_pct"],
        "roic_source": fcf_bd["roic_source"],
        "reinv_rate_1_5_pct": fcf_bd["reinv_rate_1_5_pct"],
        "reinv_capped": fcf_bd.get("reinv_capped", False),
        "roic_feasibility_warning": fcf_bd.get("roic_feasibility_warning"),
    }

    # 6. 5×5 敏感度矩陣（WACC × 前 5 年成長率；確保永遠產生 5 個嚴格大於 gt_pct 的相異 WACC 軸點）
    center_g = int(round(max(-5.0, min(35.0, g1_pct)) / 5.0) * 5)
    g_axis = [center_g - 10, center_g - 5, center_g, center_g + 5, center_g + 10]
    step_w = 1.0 if (wacc_pct - 2.0 >= gt_pct + 0.5) else round(max(0.2, (wacc_pct - gt_pct) / 3.0), 2)
    w_axis = [round(wacc_pct + k * step_w, 2) for k in (-2, -1, 0, 1, 2)]
    if w_axis[0] <= gt_pct:
        base_w = round(gt_pct + step_w, 2)
        w_axis = [round(base_w + k * step_w, 2) for k in range(5)]
    matrix = []
    for w in w_axis:
        row_cells = []
        for g in g_axis:
            v = dcf_breakdown(adjusted_eps, g / 100.0, g2, w / 100.0, gt)["total"]
            diff = round((v / price - 1.0) * 100.0, 1) if (v and price) else None
            row_cells.append({"val": v, "vs_price_pct": diff})
        matrix.append({"wacc_pct": w, "cells": row_cells})

    # 7. 同產業 Base-Rate 現實檢驗（若有調動毛利／費用率滑桿，以調整後隱含成長率做現實檢驗）
    implied_for_br = implied_after_margin if (margin_shift_pp != 0.0 and implied_after_margin is not None) else implied_base
    br_implied = _industry_base_rate(store, prof.get("industry"), implied_for_br)
    br_sim = _industry_base_rate(store, prof.get("industry"), g1_pct)

    # 8. 警示與本體論反詰
    warnings: list[str] = []
    if margin_collapse_warning:
        warnings.append(margin_collapse_warning)
    if fcf_bd.get("roic_feasibility_warning"):
        warnings.append(fcf_bd["roic_feasibility_warning"])
    if bm["id"] == "commodity_cyclical":
        warnings.append("景氣循環股警訊：單年或近四季高點 EPS 代入 DCF 易嚴重高估，請手動改傳近 5 年平均 EPS（custom_base_eps）再測。")
    if fm.get("non_op_trap"):
        warnings.append(f"業外灌水警訊：近四季業外佔稅前達 {fm.get('non_op_share_pct')}%（本業純度 {fm.get('core_purity_pct')}%），建議先扣除一次性業外 EPS。")
    if bd_sim.get("tv_share_pct") and bd_sim["tv_share_pct"] >= 65.0:
        warnings.append(f"長久期警訊：終值現值佔比達 {bd_sim['tv_share_pct']}%，WACC 上調 1% 將大幅壓縮估值區間。")

    return {
        "ok": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "code": code,
        "name": prof["name"],
        "industry": prof["industry"],
        "business_model": bm["label"],
        "price": price,
        "inputs": {
            "base_eps": base_eps,
            "eps_source": eps_source,
            "adjusted_eps": adjusted_eps,
            "margin_note": margin_note,
            "rev_cagr_pct": g1_pct,
            "rev_cagr_source": g1_src,
            "delta_gm_pp": delta_gm_pp,
            "delta_opex_pp": delta_opex_pp,
            "wacc_pct": wacc_pct,
            "g2_pct": g2_pct,
            "gt_pct": gt_pct,
        },
        "reverse_dcf": {
            "implied_g1_base_pct": implied_base,
            "implied_g1_after_margin_pct": implied_after_margin,
            "industry_base_rate": br_implied,
        },
        "simulation": {
            "base_margin_value": bd_base["total"],
            "simulated_value": sim_val,
            "vs_price_pct": vs_price_pct,
            "breakdown": bd_sim,
            "dual_track_dcf": dual_track,
            "sim_growth_base_rate": br_sim,
        },
        "sensitivity_matrix": {
            "growth_axis_pct": g_axis,
            "rows": matrix,
        },
        "warnings": warnings,
        "disclaimer": DISCLAIMER,
    }


def two_segment_valuation(
    *,
    name: str = "雙業務分段標的",
    current_price: float | None = None,
    legacy_eps: float,
    legacy_pe: float = 12.0,
    new_biz_eps: float,
    new_biz_growth_5y_pct: float = 25.0,
    new_biz_pe: float | None = None,
    wacc_pct: float = 10.0,
    g2_pct: float = 5.0,
    gt_pct: float = 2.0,
    current_market_share_pct: float | None = None,
    tam_ceiling_share_pct: float | None = None,
    historical_blended_pe: float | None = None,
) -> dict[str, Any]:
    """兩業務分段估值（SOTP）與 TAM 飽和度檢驗（對齊方法庫第 39、40 節）。

    - 成熟既有業務：採保守本益比（legacy_pe）估值。
    - 新成長／規格升級業務：若給 new_biz_pe 用倍數法，否則用兩階段 DCF 折現估值。
    - 飽和度檢驗：比對目前滲透率／市占 vs 天花板，判斷是否逼近成長撞牆區（>= 75% 高度飽和）。
    """
    for _v in (
        legacy_eps, legacy_pe, new_biz_eps, new_biz_growth_5y_pct, wacc_pct, g2_pct, gt_pct,
        current_price, new_biz_pe, historical_blended_pe, current_market_share_pct, tam_ceiling_share_pct,
    ):
        if _v is not None and (isinstance(_v, bool) or not math.isfinite(float(_v))):
            return {"ok": False, "error": "估值輸入參數必須為有限數值（不可為 NaN 或無窮大）。"}
    if legacy_eps < 0 or new_biz_eps < 0:
        return {"ok": False, "error": "成熟業務與新業務每股盈餘不可為負數。"}
    if (legacy_eps + new_biz_eps) <= 0:
        return {"ok": False, "error": "成熟業務與新業務合計每股盈餘必須大於 0。"}
    if legacy_pe < 0 or (new_biz_pe is not None and new_biz_pe < 0):
        return {"ok": False, "error": "本益比倍數不可為負數。"}
    if historical_blended_pe is not None and historical_blended_pe <= 0:
        return {"ok": False, "error": "歷史綜合本益比必須大於 0。"}
    if wacc_pct <= gt_pct:
        return {"ok": False, "error": "WACC 必須大於永續成長率 gt。"}
    if current_market_share_pct is not None and current_market_share_pct < 0:
        return {"ok": False, "error": "目前市占率／滲透率不可為負數。"}
    if tam_ceiling_share_pct is not None and tam_ceiling_share_pct <= 0:
        return {"ok": False, "error": "TAM 天花板市占率／滲透率必須大於 0。"}

    legacy_val = round(legacy_eps * legacy_pe, 2)
    if new_biz_pe is not None:
        new_val = round(new_biz_eps * new_biz_pe, 2)
        new_method = f"新業務本益比倍數法（{new_biz_eps} 元 × {new_biz_pe} 倍）"
        new_implied_pe = new_biz_pe
    else:
        bd = dcf_breakdown(new_biz_eps, new_biz_growth_5y_pct / 100.0, g2_pct / 100.0, wacc_pct / 100.0, gt_pct / 100.0) if new_biz_eps > 0 else {"total": 0.0}
        new_val = round(bd["total"] or 0.0, 2)
        new_method = f"新業務兩段 DCF（前 5 年 {new_biz_growth_5y_pct}%、6～10 年 {g2_pct}%、WACC {wacc_pct}%）"
        new_implied_pe = round(new_val / new_biz_eps, 1) if new_biz_eps > 0 else None

    sotp_total = round(legacy_val + new_val, 2)
    total_eps = round(legacy_eps + new_biz_eps, 2)
    blended_pe = round(sotp_total / total_eps, 1) if total_eps > 0 else None

    hist_val = round(total_eps * historical_blended_pe, 2) if (historical_blended_pe and total_eps > 0) else None
    rerating_diff_pct = round((sotp_total / hist_val - 1.0) * 100.0, 1) if (hist_val and hist_val > 0) else None
    vs_price_pct = round((sotp_total / current_price - 1.0) * 100.0, 1) if (current_price and current_price > 0) else None

    # TAM 滲透率／展店飽和度檢驗（方法庫第 40 節）
    tam_check: dict[str, Any] = {"available": False}
    if current_market_share_pct is not None and tam_ceiling_share_pct is not None and tam_ceiling_share_pct > 0:
        sat_ratio = round(current_market_share_pct / tam_ceiling_share_pct * 100.0, 1)
        headroom_x = round(tam_ceiling_share_pct / current_market_share_pct, 2) if current_market_share_pct > 0 else None
        hr_txt = f"{headroom_x}x" if headroom_x is not None else "從零起跳"
        if sat_ratio > 100.0:
            stage = "超飽和異常警訊（高於預設天花板）"
            note = f"目前市占／滲透率達天花板 {sat_ratio}%（超過 100%），請重新檢核 TAM 天花板假設與成長天花板風險。"
        elif sat_ratio >= 75.0:
            stage = "高度飽和警訊（逼近天花板）"
            note = f"目前已佔天花板 {sat_ratio}%（剩餘擴張倍數僅 {hr_txt}），高成長倍數易面臨降速重評風險。"
        elif sat_ratio >= 45.0:
            stage = "中段擴張期（留意邊際增速）"
            note = f"目前已佔天花板 {sat_ratio}%（尚有 {hr_txt} 空間），須緊盯競爭對手切入與毛利變化。"
        else:
            stage = "早期滲透期（長坡厚雪）"
            note = f"僅佔天花板 {sat_ratio}%（潛在空間達 {hr_txt}），新規格／展店曲線具長期複利條件。"
        tam_check = {
            "available": True,
            "current_share_pct": current_market_share_pct,
            "ceiling_share_pct": tam_ceiling_share_pct,
            "saturation_pct": sat_ratio,
            "headroom_multiple": headroom_x,
            "stage": stage,
            "note": note,
        }

    return {
        "ok": True,
        "name": name,
        "current_price": current_price,
        "legacy_segment": {"eps": legacy_eps, "pe": legacy_pe, "value": legacy_val},
        "new_segment": {
            "eps": new_biz_eps,
            "growth_5y_pct": new_biz_growth_5y_pct,
            "method": new_method,
            "implied_pe": new_implied_pe,
            "value": new_val,
        },
        "sotp_total_value": sotp_total,
        "total_eps": total_eps,
        "sotp_blended_pe": blended_pe,
        "new_value_share_pct": round(new_val / sotp_total * 100.0, 1) if sotp_total > 0 else None,
        "historical_pe_comparison": {
            "historical_pe": historical_blended_pe,
            "historical_value": hist_val,
            "rerating_gap_pct": rerating_diff_pct,
        } if hist_val is not None else None,
        "vs_current_price_pct": vs_price_pct,
        "tam_saturation": tam_check,
        "disclaimer": DISCLAIMER,
    }


def format_sandbox_markdown(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"估值沙盒無法計算：{res.get('error', '未知錯誤')}"
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    inp = res["inputs"]
    rd = res["reverse_dcf"]
    sim = res["simulation"]
    bd = sim["breakdown"]

    L = [
        f"# UAnalyze 5.0 互動式反推 DCF 驅動因子沙盒｜{res['code']} {res['name']}（{res['industry']}）",
        "",
        f"- **商業模式**：{res['business_model']} ｜ **參考現價**：{na(res['price'], ' 元')}",
        f"- **基期獲利**：{inp['base_eps']} 元（{inp['eps_source']}）",
        f"- **毛利／費用拉桿效應**：{inp['margin_note']}",
        "",
        "## 一、市場隱含預期反推（Reverse DCF：股價現在在賭什麼？）",
        f"- 在 `WACC = {inp['wacc_pct']}%`、`g2 = {inp['g2_pct']}%`、`gt = {inp['gt_pct']}%` 下：",
        f"  - 按現行獲利結構，現價隱含未來 5 年 EPS 年複合成長率：**{na(rd['implied_g1_base_pct'], '%')}**",
    ]
    if inp["adjusted_eps"] != inp["base_eps"]:
        L.append(f"  - 若達成拉桿設定之毛利／費用率變化，現價隱含成長門檻變為：**{na(rd['implied_g1_after_margin_pct'], '%')}**")
    br_imp = rd.get("industry_base_rate") or {}
    if br_imp.get("available"):
        L.append(f"  - **同產業歷史基準率（Base-Rate）**：{br_imp['assessment']}")

    L += [
        "",
        "## 二、本次驅動因子推演結果（What-If Simulation）",
        f"- **假設參數**：前 5 年年複合成長 `{inp['rev_cagr_pct']}%`（{inp['rev_cagr_source']}）｜ 第 6～10 年 `{inp['g2_pct']}%` ｜ WACC `{inp['wacc_pct']}%` ｜ 永續 `{inp['gt_pct']}%`",
        f"- **試算區間中樞**：**{na(sim['simulated_value'], ' 元')}**"
        + (f"（相對參考現價 {sim['vs_price_pct']:+}%）" if sim.get("vs_price_pct") is not None else "")
        + (f"；未調毛利前原值 {sim['base_margin_value']} 元" if inp["adjusted_eps"] != inp["base_eps"] else ""),
        f"- **現值拆解（軌道 A・100% EPS 折現口徑）**：前 5 年 `{bd['pv_1_5']}` 元 ＋ 第 6～10 年 `{bd['pv_6_10']}` 元 ＋ 終值現值 `{bd['pv_tv']}` 元（**終值佔比 {bd['tv_share_pct']}%**；第 5 年預估 EPS `{bd['eps_y5']}` 元）",
    ]
    dt_tr = sim.get("dual_track_dcf") or {}
    if dt_tr.get("fcf_calibrated_value") is not None:
        gap_s = f"（較 EPS 口徑 {dt_tr['value_gap_pct']:+.1f}%）" if dt_tr.get("value_gap_pct") is not None else ""
        L.append(
            f"- **雙軌對照（軌道 B・ROIC 再投資率校準 FCF 折現口徑）**：**{dt_tr['fcf_calibrated_value']} 元**{gap_s} ｜ "
            f"前 5 年再投資率 `{dt_tr['reinv_rate_1_5_pct']}%`（{dt_tr['roic_source']}）｜ 現價隱含 5Y 成長 `{na(dt_tr.get('fcf_implied_g1_pct'), '%')}`"
        )
    br_s = sim.get("sim_growth_base_rate") or {}
    if br_s.get("available"):
        L.append(f"- **推演增速同業對照**：{br_s['assessment']}")

    mat = res["sensitivity_matrix"]
    L += [
        "",
        "## 三、5×5 參數敏感度矩陣（WACC × 前 5 年成長率，括號為相對現價%）",
        "| WACC \\ 成長率 | " + " | ".join(f"{g}%" for g in mat["growth_axis_pct"]) + " |",
        "| :--- | " + " | ".join(":---:" for _ in mat["growth_axis_pct"]) + " |",
    ]
    for row in mat["rows"]:
        cells = []
        for c in row["cells"]:
            pct_s = f" ({c['vs_price_pct']:+}%)" if c.get("vs_price_pct") is not None else ""
            cells.append(f"{na(c['val'])}{pct_s}")
        L.append(f"| **{row['wacc_pct']}%** | " + " | ".join(cells) + " |")

    if res.get("warnings"):
        L += ["", "## 四、結構性風險與模型警訊"] + [f"- {w}" for w in res["warnings"]]

    L += ["", f"※ {DISCLAIMER}"]
    return "\n".join(L)


def format_segment_markdown(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"兩業務分段估值無法計算：{res.get('error', '未知錯誤')}"
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    leg, nw = res["legacy_segment"], res["new_segment"]
    L = [
        f"# UAnalyze 5.0 兩業務分段估值（SOTP）與 TAM 飽和度檢驗｜{res['name']}",
        "",
        "| 業務分段 | 每股獲利貢獻 | 評價方法 | 分段估算價值(元) | 佔總估值比重 |",
        "| :--- | ---: | :--- | ---: | ---: |",
        f"| 既有成熟業務 | {leg['eps']} 元 | 保守本益比 {leg['pe']} 倍 | {leg['value']} | {round(leg['value'] / res['sotp_total_value'] * 100, 1) if res['sotp_total_value'] else '—'}% |",
        f"| 新成長／規格升級業務 | {nw['eps']} 元 | {nw['method']}（等效 {na(nw['implied_pe'], ' 倍')}） | {nw['value']} | {na(res['new_value_share_pct'], '%')} |",
        f"| **SOTP 加總試算** | **{res['total_eps']} 元** | **混合等效本益比 {na(res['sotp_blended_pe'], ' 倍')}** | **{res['sotp_total_value']}** | **100%** |",
        "",
    ]
    if res.get("current_price"):
        L.append(f"- **相對參考現價（{res['current_price']} 元）**：SOTP 試算落差 **{res['vs_current_price_pct']:+}%**")
    hc = res.get("historical_pe_comparison")
    if hc:
        L.append(
            f"- **對比單一歷史平均本益比（{hc['historical_pe']} 倍 → {hc['historical_value']} 元）**："
            f"分段結構重估（Re-rating）幅度為 **{hc['rerating_gap_pct']:+}%**"
        )
    tc = res.get("tam_saturation") or {}
    if tc.get("available"):
        L.append(f"- **TAM 飽和度檢驗（{tc['stage']}）**：{tc['note']}")
    L += ["", f"※ {DISCLAIMER}"]
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description="UAnalyze 5.0 互動估值沙盒與兩業務分段估值")
    ap.add_argument("--code", type=str, default=None, help="股票代號（跑驅動因子反推 DCF 沙盒）")
    ap.add_argument("--rev-cagr", type=float, default=None, help="前 5 年複合成長率 (百分比)")
    ap.add_argument("--delta-gm", type=float, default=0.0, help="目標毛利率變動（百分點）")
    ap.add_argument("--delta-opex", type=float, default=0.0, help="目標營業費用率變動（百分點，負數代表稀釋）")
    ap.add_argument("--wacc", type=float, default=10.0)
    ap.add_argument("--g2", type=float, default=2.0)
    ap.add_argument("--gt", type=float, default=2.0)
    ap.add_argument("--segment", action="store_true", help="執行兩業務分段估值（SOTP）")
    ap.add_argument("--name", type=str, default="雙業務分段標的")
    ap.add_argument("--price", type=float, default=None)
    ap.add_argument("--legacy-eps", type=float, default=10.0)
    ap.add_argument("--legacy-pe", type=float, default=12.0)
    ap.add_argument("--new-eps", type=float, default=5.0)
    ap.add_argument("--new-growth", type=float, default=25.0)
    ap.add_argument("--tam-share", type=float, default=None)
    ap.add_argument("--tam-ceiling", type=float, default=None)
    ap.add_argument("--hist-pe", type=float, default=None)
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    a = ap.parse_args(argv)

    if a.segment:
        res = two_segment_valuation(
            name=a.name, current_price=a.price, legacy_eps=a.legacy_eps, legacy_pe=a.legacy_pe,
            new_biz_eps=a.new_eps, new_biz_growth_5y_pct=a.new_growth, wacc_pct=a.wacc, g2_pct=a.g2, gt_pct=a.gt,
            current_market_share_pct=a.tam_share, tam_ceiling_share_pct=a.tam_ceiling, historical_blended_pe=a.hist_pe,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_segment_markdown(res))
    elif a.code:
        res = what_if_dcf(
            Store(), code=a.code, rev_cagr_pct=a.rev_cagr, delta_gm_pp=a.delta_gm, delta_opex_pp=a.delta_opex,
            wacc_pct=a.wacc, g2_pct=a.g2, gt_pct=a.gt, custom_price=a.price,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_sandbox_markdown(res))
    else:
        ap.print_help()


if __name__ == "__main__":
    sys.exit(main())
