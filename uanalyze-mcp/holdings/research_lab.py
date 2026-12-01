"""UAnalyze 5.0 Stage 3：反討好紅藍軍思辨室 × 雙股二選一 PK × 蘇格拉底反詰 × 免綁持股研究論點時光機（Thesis Ledger）。

三大認知鐵律（對齊 UAnalyze 5.0 設計稿與反討好協議）：
1. 先反詰再總結（Anti-Sycophancy）：面對使用者強烈多頭或空頭預設，強制先站對立面調出本機硬數據反證。
2. 證據三級標註：每條論點明確標示 [硬數據 Fact]（附期別來源）、[跨鏈推論 Inference] 或 [待驗證假設 Assumption]。
3. 提煉唯一關鍵勝負手（The Crux）與事前驗屍（Pre-Mortem），並產出可量化的證偽線（Kill Switches）寫入論點時光機。

嚴格遵守：零買賣推介禁語（debate.BANNED_PHRASES）、零討好緩頰詞（SYCOPHANCY_PHRASES）、零 LaTeX、100% 確定性計算。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.research_lab debate 3324
  python -X utf8 -m holdings.research_lab h2h 3017 3324
  python -X utf8 -m holdings.research_lab challenge 3324 --stance bull --thesis "水冷滲透率翻倍且PE僅17倍"
  python -X utf8 -m holdings.research_lab ledger list
  python -X utf8 -m holdings.research_lab ledger audit
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import statistics
import sys
import uuid
from pathlib import Path
from typing import Any

from .card import G2_LOW, implied_growth
from .debate import assert_clean_debate
from .fundamentals import compute_market_fundamentals, compute_stock_fundamental_profile
from .ontology import classify_business_model
from .peers import compare_peers, resolve_supply_chain
from .portfolio import PRIVATE
from .stat_guard import multiple_testing_risk, student_t_two_sided_p
from .store import Store, plausible_adj_factor
from .valuation import what_if_dcf

DISCLAIMER = (
    "免責聲明：本多空思辨、反詰問題與論點追蹤完全基於官方公開財報與行情之客觀事實對照，"
    "旨在輔助獨立思考與檢驗假設盲點，不構成任何買進、賣出或個人化投資建議。"
)

THESIS_LEDGER_PATH = PRIVATE / "data" / "thesis_ledger.json"


def _ev(level: str, point: str, cite: str) -> dict[str, str]:
    """統一結構化證據格式：level 限 Fact / Inference / Assumption。"""
    tag_map = {
        "Fact": "硬數據 Fact",
        "Inference": "跨鏈推論 Inference",
        "Assumption": "待驗證假設 Assumption",
    }
    return {"level": level, "tag": tag_map.get(level, level), "point": point, "cite": cite}


def _build_stock_context(store: Store, code: str) -> dict[str, Any] | None:
    """組裝單股思辨所需的全維度本機數據快照（零外網）。"""
    code = str(code).strip()
    prof = compute_stock_fundamental_profile(store, code)
    fm = prof.get("fundamental_metrics") or {}
    rv = prof.get("revenue_metrics") or {}
    val = prof.get("valuation") or {}
    px_rows = store.series("market_quotes", code, 25) or store.series("prices", code, 25)
    close = float(px_rows[-1]["close"]) if px_rows else None
    price_date = str(px_rows[-1]["date"]) if px_rows else None
    ret20 = None
    if len(px_rows) >= 5 and px_rows[0].get("close") and px_rows[-1].get("close"):
        ref_i = -20 if len(px_rows) >= 20 else 0
        if px_rows[ref_i]["close"] > 0:
            ret20 = round((px_rows[-1]["close"] / px_rows[ref_i]["close"] - 1.0) * 100.0, 1)

    insti_rows = store.series("insti", code, 20)
    f20 = round(sum(float(r.get("foreign_net") or 0) for r in insti_rows), 1) if insti_rows else None
    t20 = round(sum(float(r.get("trust") or 0) for r in insti_rows), 1) if insti_rows else None

    if not fm and not rv and not val and close is None:
        return None

    pe = round(float(val["pe"]), 1) if val.get("pe") is not None else None
    pb = round(float(val["pb"]), 2) if val.get("pb") is not None else None
    yld = round(float(val["yield"]), 2) if val.get("yield") is not None else None
    if pe is None and close and (fm.get("ttm_eps") or 0) > 0:
        pe = round(close / fm["ttm_eps"], 1)

    bm = prof.get("business_model") or classify_business_model(code, prof.get("industry"))
    cyclical_peak = bool(
        bm["id"] == "commodity_cyclical"
        and pe is not None and 0 < pe <= 10.0
        and fm.get("roe_ttm_pct") is not None and fm["roe_ttm_pct"] >= 20.0
    )

    # 反推現價隱含 5 年成長率與同業基準率
    sb = what_if_dcf(store, code=code, wacc_pct=10.0, g2_pct=2.0) if (close and (fm.get("ttm_eps") or pe)) else {"ok": False}
    implied_g = sb["reverse_dcf"]["implied_g1_base_pct"] if sb.get("ok") else None
    base_rate = sb["reverse_dcf"]["industry_base_rate"] if sb.get("ok") else {"available": False}

    # 所屬細分供應鏈與池內相對份額
    chain = resolve_supply_chain(code)
    peer_rank = None
    if chain:
        pk = compare_peers(store, query=code, max_peers=8)
        if pk.get("ok"):
            peer_rank = next((r for r in pk["rows"] if r["code"] == code), None)

    return {
        "code": code,
        "name": prof["name"],
        "industry": prof["industry"],
        "business_model": bm,
        "chain": chain,
        "peer_rank": peer_rank,
        "price": close,
        "price_date": price_date,
        "ret_20d": ret20,
        "pe": pe,
        "pb": pb,
        "yield": yld,
        "foreign_20d": f20,
        "trust_20d": t20,
        "cyclical_peak_warning": cyclical_peak,
        "implied_g_5y_pct": implied_g,
        "base_rate": base_rate,
        "fm": fm,
        "rv": rv,
        "quarterly_trend": prof.get("quarterly_trend") or [],
    }


def _default_kill_switches(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """依標的商業模式與目前硬數據自動產生 3 條可量化證偽線（寫入 Thesis Ledger 可自動亮燈核對）。"""
    fm, rv = ctx["fm"], ctx["rv"]
    bm_id = ctx["business_model"]["id"]
    ks: list[dict[str, Any]] = []

    # 1. 營收動能破位線
    cy = rv.get("cum_yoy")
    thr_cy = 5.0 if (cy is not None and cy >= 25.0) else 0.0
    ks.append({
        "metric": "cum_yoy_lt",
        "label": f"累計月營收年增跌破 {thr_cy:+.0f}%",
        "threshold": thr_cy,
        "current": cy,
        "unit": "%",
    })

    # 2. 獲利結構（毛利率或營益率）破位線
    gm = fm.get("gross_margin_q")
    if gm is not None and gm > 5.0:
        gm_floor = round(gm - 3.0, 1)
        ks.append({
            "metric": "gm_lt",
            "label": f"單季毛利率跌破 {gm_floor}%（較現況下滑 3 個百分點以上）",
            "threshold": gm_floor,
            "current": gm,
            "unit": "%",
        })
    else:
        ks.append({
            "metric": "core_purity_lt",
            "label": "本業獲利純度跌破 80%（業外灌水占比過高）",
            "threshold": 80.0,
            "current": fm.get("core_purity_pct"),
            "unit": "%",
        })

    # 3. 依商業模式配適第三條核心防線
    if bm_id == "commodity_cyclical":
        pb_lim = round((ctx["pb"] or 1.5) * 1.4, 2)
        ks.append({
            "metric": "pb_gt",
            "label": f"循環股淨值比衝破 {pb_lim} 倍（過熱風險區）",
            "threshold": pb_lim,
            "current": ctx["pb"],
            "unit": "倍",
        })
    elif fm.get("f_score") is not None:
        ks.append({
            "metric": "f_score_lt",
            "label": "Piotroski F-Score 跌破 3 分（財務體質全面轉弱）",
            "threshold": 3.0,
            "current": fm.get("f_score"),
            "unit": "分",
        })
    else:
        ks.append({
            "metric": "core_purity_lt",
            "label": "本業獲利純度跌破 80%",
            "threshold": 80.0,
            "current": fm.get("core_purity_pct"),
            "unit": "%",
        })
    return ks[:3]


# ── 一、單股紅藍軍買方圓桌對決 ──────────────────────────────────────────────

def stock_debate(store: Store | None, code: str) -> dict[str, Any]:
    """對任意台股執行結構化三方思辨（成長護城河派 × 空頭排雷派 × 裁判提煉 The Crux 與 Pre-Mortem）。"""
    store = store or Store()
    ctx = _build_stock_context(store, code)
    if not ctx:
        return {"ok": False, "error": f"本機 market.db 查無 {code} 之公開行情或財報資料。"}

    fm, rv = ctx["fm"], ctx["rv"]
    q_lbl = fm.get("fin_quarter") or "最新季報"
    rm_lbl = rv.get("rev_month") or "最新月營收"
    bm = ctx["business_model"]

    bull: list[dict[str, str]] = []
    bear: list[dict[str, str]] = []

    # ── 成長與動能證據 ──
    if rv.get("cum_yoy") is not None:
        yoy_s = f"（最新單月年增 {rv['yoy']:+.1f}%）" if rv.get("yoy") is not None else ""
        if rv["cum_yoy"] >= 15.0:
            bull.append(_ev("Fact", f"今年累計月營收年增 {rv['cum_yoy']:+.1f}%{yoy_s}，主業營收維持強勁擴張", f"公開月營收 {rm_lbl}"))
        elif rv["cum_yoy"] < 0:
            bear.append(_ev("Fact", f"今年累計月營收年減 {rv['cum_yoy']:+.1f}%{yoy_s}，終端需求仍處衰退區間", f"公開月營收 {rm_lbl}"))
    if rv.get("rev_is_new_high"):
        bull.append(_ev("Fact", f"最新單月營收創庫內近 {rv['rev_months_count']} 個月新高（連續 {rv.get('rev_yoy_streak', 0)} 個月年增為正）", f"MOPS 月營收 {rm_lbl}"))

    # ── 三率與營運槓桿飛輪 ──
    if fm.get("three_margins_up_yoy"):
        nm_s = f"、淨利率 {fm['net_margin_q']}%" if fm.get("net_margin_q") is not None else ""
        bull.append(_ev("Fact", f"單季三率較去年同季全面擴張：毛利率 {fm['gross_margin_q']}%({fm['gm_yoy_pp']:+.1f}點)、營益率 {fm['op_margin_q']}%({fm['om_yoy_pp']:+.1f}點){nm_s}", f"MOPS {q_lbl}"))
    elif fm.get("gm_yoy_pp") is not None and fm["gm_yoy_pp"] <= -2.0 and fm.get("gross_margin_q") is not None:
        bear.append(_ev("Fact", f"最新單季毛利率 {fm['gross_margin_q']}% 較去年同季下滑 {abs(fm['gm_yoy_pp']):.1f} 個百分點，須查證屬「擴產折舊／產品轉換期」或「價格競爭失血」", f"MOPS {q_lbl}"))
    if fm.get("opex_flywheel_hit"):
        dol_s = f"（營運槓桿 DOL {fm['dol']:.2f} 倍）" if fm.get("dol") is not None else ""
        bull.append(_ev("Fact", f"營業費用飛輪啟動：營收年增 {fm['rev_q_yoy_pct']:+.1f}% 且費用率稀釋 {fm['opex_dilution_pp']:+.1f} 點{dol_s}", f"MOPS {q_lbl}"))
    elif fm.get("om_yoy_pp") is not None and fm["om_yoy_pp"] <= -2.0 and fm.get("op_margin_q") is not None:
        bear.append(_ev("Fact", f"最新單季營益率 {fm['op_margin_q']}% 較去年同季縮減 {abs(fm['om_yoy_pp']):.1f} 點，獲利轉換效率轉弱", f"MOPS {q_lbl}"))

    # ── 資本效率與會計品質排雷 ──
    if fm.get("roic_approx_pct") is not None and fm["roic_approx_pct"] >= 15.0 and not ctx["cyclical_peak_warning"]:
        dup_parts = []
        if fm.get("net_margin_ttm") is not None:
            dup_parts.append(f"淨利率 {fm['net_margin_ttm']}%")
        if fm.get("asset_turnover") is not None:
            dup_parts.append(f"週轉 {fm['asset_turnover']}x")
        dup_s = f"（{' × '.join(dup_parts)}）" if dup_parts else ""
        roe_s = f"TTM ROE {fm['roe_ttm_pct']}%、" if fm.get("roe_ttm_pct") is not None else ""
        bull.append(_ev("Fact", f"資本回報優異：{roe_s}ROIC 近似 {fm['roic_approx_pct']}%{dup_s}", f"MOPS {q_lbl}"))
    if fm.get("non_op_trap"):
        non_op_s = f"（業外佔稅前 {fm['non_op_share_pct']}%）" if fm.get("non_op_share_pct") is not None else ""
        cp_s = f"{fm['core_purity_pct']}%" if fm.get("core_purity_pct") is not None else "偏低"
        bear.append(_ev("Fact", f"會計排雷紅燈：近四季本業獲利純度僅 {cp_s}{non_op_s}，表面本益比含大量非本業一次性損益", f"MOPS {q_lbl}"))
    elif fm.get("core_purity_pct") is not None and fm["core_purity_pct"] >= 90.0:
        bull.append(_ev("Fact", f"獲利含金結構紮實：本業獲利純度達 {fm['core_purity_pct']}%（非靠業外撐場）", f"MOPS {q_lbl}"))

    if fm.get("f_score") is not None:
        if fm["f_score"] >= fm["f_score_max"] - 1:
            bull.append(_ev("Fact", f"Piotroski F-Score 達 {fm['f_score']}/{fm['f_score_max']} 高標，獲利力、流動性與營運效率同步改善", f"MOPS {q_lbl}"))
        elif fm["f_score"] <= 3:
            bear.append(_ev("Fact", f"Piotroski F-Score 僅 {fm['f_score']}/{fm['f_score_max']} 偏低，部分財務效率或毛利／槓桿因子較去年同期退步", f"MOPS {q_lbl}"))

    is_fin_model = (bm["id"] == "financial_capital") or (fm.get("sector_type") == "financial")
    if (not is_fin_model) and fm.get("debt_ratio_pct") is not None and fm["debt_ratio_pct"] >= 60.0 and fm.get("sector_type") == "general":
        em_s = f"（權益乘數 {fm['equity_multiplier']} 倍）" if fm.get("equity_multiplier") is not None else ""
        bear.append(_ev("Fact", f"負債比率達 {fm['debt_ratio_pct']}%{em_s}，高槓桿在景氣反轉期放大盈餘波動", f"MOPS {q_lbl}"))

    # ── 估值隱含預期與商業模式陷阱 ──
    if ctx["cyclical_peak_warning"]:
        roe_txt = f" × ROE {fm['roe_ttm_pct']}%" if fm.get("roe_ttm_pct") is not None else ""
        bear.append(_ev("Inference", f"景氣循環高峰低 PE 警示：屬「{bm['label']}」卻呈現 PE {ctx['pe']} 倍{roe_txt}，依歷史循環規律低 PE 常對應獲利峰值而非長線低估", "商業模式本體論＋MOPS 財報"))

    imp_g = ctx["implied_g_5y_pct"]
    br = ctx["base_rate"]
    if imp_g is not None:
        if imp_g >= 25.0:
            br_txt = f"（同產業僅 {br['peers_reaching_pct']}% 公司達標）" if br.get("available") else ""
            bear.append(_ev("Inference", f"估值容錯率偏低：現價 {ctx['price']} 元反推隱含未來 5 年 EPS 年化成長達 {imp_g}%{br_txt}，任何單季失速皆易觸發倍數修正", "反推 DCF 模型（WACC 10%）"))
        elif imp_g <= 10.0 and (rv.get("cum_yoy") or 0) >= 15.0 and not ctx["cyclical_peak_warning"]:
            bull.append(_ev("Inference", f"市場定價相對保守：現價 {ctx['price']} 元僅隱含未來 5 年年化成長 {imp_g}%，對比累計營收年增 {rv['cum_yoy']:+.1f}% 存在預期差", "反推 DCF 模型（WACC 10%）"))

    # ── 細分供應鏈地位與籌碼 ──
    pr_r = ctx.get("peer_rank")
    if pr_r and pr_r.get("share_delta_pp") is not None:
        if pr_r["share_delta_pp"] >= 0.5:
            bull.append(_ev("Fact", f"在「{ctx['chain']['name']}」中具競爭優勢：池內營收份額達 {pr_r['share_now_pct']}%（年增 {pr_r['share_delta_pp']:+.2f} 點，定位：{pr_r['positioning']}）", "細分供應鏈同業 PK"))
        elif pr_r["share_delta_pp"] <= -1.0:
            bear.append(_ev("Fact", f"在「{ctx['chain']['name']}」中相對份額流失：池內營收份額年變動 {pr_r['share_delta_pp']:+.2f} 點，成長落後同賽道領先者", "細分供應鏈同業 PK"))

    if ctx["foreign_20d"] is not None:
        if ctx["foreign_20d"] >= 1000:
            bull.append(_ev("Fact", f"外資近 20 日累計買超 {ctx['foreign_20d']:+,.0f} 張，機構資金呈正向配置", "證交所／櫃買三大法人"))
        elif ctx["foreign_20d"] <= -1000:
            bear.append(_ev("Fact", f"外資近 20 日累計賣超 {ctx['foreign_20d']:+,.0f} 張，法人籌碼短線承壓", "證交所／櫃買三大法人"))

    # ── Stage B 存貨與現金流補充（金融／租賃業依本體論改看 PB／ROE 與資本結構，不誤報缺製造業存貨） ──
    if is_fin_model:
        if ctx.get("pb") is not None and ctx["pb"] >= 1.6:
            bear.append(_ev("Fact", f"目前股價淨值比 PB {ctx['pb']} 倍處歷史相對高檔，須留意利差回落或配息預期修正時之淨值倍數收斂風險", "金融資本估值錨點"))
        elif ctx.get("pb") is not None and ctx["pb"] <= 1.1:
            bull.append(_ev("Fact", f"股價淨值比 PB {ctx['pb']} 倍接近淨值防禦帶，具備資本面下檔緩衝參考", "金融資本估值錨點"))
        if fm.get("roe_ttm_pct") is not None and fm["roe_ttm_pct"] >= 12.0:
            bull.append(_ev("Fact", f"近四季資本報酬率 TTM ROE 達 {fm['roe_ttm_pct']}%，資本複利效率穩健", f"MOPS {q_lbl}"))
    elif fm.get("has_detailed_fin"):
        if fm.get("fcf_ttm") is not None and fm["fcf_ttm"] < 0:
            bear.append(_ev("Fact", f"近四季自由現金流為負（{fm['fcf_ttm'] / 1e5:.1f} 億元），處於高資本支出擴張或現金回收偏慢階段", f"MOPS 現金流量表 {fm.get('detailed_quarter')}"))
        if fm.get("cl_qoq") is not None and fm["cl_qoq"] >= 15.0:
            cl_s = f"（佔季營收 {fm['cl_pct']}%）" if fm.get("cl_pct") is not None else ""
            bull.append(_ev("Fact", f"合約負債單季跳增 {fm['cl_qoq']:+.1f}%{cl_s}，在手訂單能見度升溫", f"MOPS 資產負債表 {fm.get('detailed_quarter')}"))
    else:
        bear.append(_ev("Assumption", "本機尚未補抓該股 Stage B 個股存貨細項、合約負債與現金流量表，自由現金流與存銷比方向仍待補抓驗證", "資料覆蓋聲明"))

    if not bull:
        bull.append(_ev("Assumption", "目前公開量化數據尚未顯現突出多頭催化劑，多方論述高度依賴尚未反映於財報之未來新訂單或轉型預期", "本機公開資料庫"))
    if not bear:
        bear.append(_ev("Assumption", "目前財報與估值未亮顯著紅燈，主要風險來自大盤系統性回撤、大客戶資本支出下修與同業擴產搶單", "跨市場風險檢核"))

    # ── 裁判提煉：唯一關鍵勝負手（The Crux）與事前驗屍（Pre-Mortem） ──
    if ctx["cyclical_peak_warning"]:
        roe_crux = f"（{fm['roe_ttm_pct']}%）" if fm.get("roe_ttm_pct") is not None else ""
        the_crux = f"【週期位置之爭】{ctx['name']} 的高 ROE{roe_crux}與低 PE（{ctx['pe']} 倍）究竟是新結構需求剛起步，還是大宗報價週期頂部？關鍵驗證在未來 2 季現貨報價與存銷比是否反轉抬頭。"
    elif fm.get("non_op_trap"):
        cp_crux = f"{fm['core_purity_pct']}%" if fm.get("core_purity_pct") is not None else "偏低"
        the_crux = f"【獲利真偽之爭】{ctx['name']} 扣除業外（純度僅 {cp_crux}）後，本業營益率與營收是否足以支撐當前市值？"
    elif is_fin_model:
        pb_txt = f"PB {ctx['pb']} 倍" if ctx.get("pb") is not None else "淨值倍數"
        roe_txt = f"ROE {fm['roe_ttm_pct']}%" if fm.get("roe_ttm_pct") is not None else "資本回報"
        the_crux = f"【利差與資產品質之爭】{ctx['name']} 在目前 {pb_txt} 與 {roe_txt} 下，未來 2 季淨利差、延滯率／備抵呆帳提存與配息能力能否維持穩定，決定淨值倍數擴張或收斂。"
    elif (rv.get("cum_yoy") or 0) >= 20.0 and (fm.get("gm_yoy_pp") or 0) <= -2.0:
        the_crux = f"【量增利縮之爭】{ctx['name']} 營收高增（{rv['cum_yoy']:+.1f}%）但單季毛利率年減 {abs(fm['gm_yoy_pp']):.1f} 點——毛利下滑究竟是「擴產初期折舊與產品換代陣痛」，還是「同業價格戰侵蝕定價權」？未來 2 季毛利率能否止穩回升即為勝負手。"
    elif imp_g is not None and imp_g >= 25.0:
        the_crux = f"【高預期兌現之爭】現價已提前定價未來 5 年年化成長 {imp_g}%；未來 2 季月營收與營益率能否持續超越高基期、守住溢價倍數？"
    else:
        the_crux = f"【成長延續 vs 邊際風險】核心拉鋸在於「{bull[0]['point'][:42]}…」能否持續壓過「{bear[0]['point'][:42]}…」。"

    if is_fin_model:
        pm_b = "情境 B（信用成本／資產減損升溫）：景氣放緩推升逾放率、延滯率或海外曝險提存，導致 ROE 明顯滑落並引發 PB 估值倍數下修。"
    else:
        gm_now_s = f"（{fm['gross_margin_q']}%）" if fm.get("gross_margin_q") is not None else ""
        pm_b = f"情境 B（毛利／成本失守）：原物料上漲、新廠折舊過重或二線同業殺價，導致單季毛利率較目前{gm_now_s}再跌逾 3 個百分點且無法靠費用稀釋彌補。"
    pre_mortem = [
        f"情境 A（需求／訂單證偽）：大客戶資本支出遞延或下單放緩，導致累計月營收年增滑落至 {max(0.0, (rv.get('cum_yoy') or 0) * 0.2):.0f}% 以下，市場同步下修獲利與本益比倍數。",
        pm_b,
        "情境 C（系統性估值重定價）：無風險利率走高或市場進入去槓桿體制（WACC +1%～+1.5%），高久期估值中樞被全面壓縮。",
    ]

    # 回灌同代號既有論點時光機紀錄（記憶體資料庫測試不讀正式檔；僅查同代號，不吞除錯外之磁碟錯誤）
    prior_theses: list[dict[str, Any]] = []
    is_mem_db = str(store.path) == ":memory:"
    if (not is_mem_db) and THESIS_LEDGER_PATH.exists():
        prev_audit = audit_thesis_ledger(store, path=THESIS_LEDGER_PATH, filter_code=ctx["code"])
        for pe in (prev_audit.get("entries") or []):
            prior_theses.append({
                "id": pe.get("id"),
                "created_at": pe.get("created_at"),
                "stance": pe.get("stance"),
                "thesis": pe.get("thesis"),
                "verdict": pe.get("verdict"),
                "price_change_pct": pe.get("price_change_pct"),
                "excess_return_pct": pe.get("excess_return_pct"),
                "excess_band": pe.get("excess_band"),
            })

    # ── 為每條多空證據配發穩定 EvidenceStore [e#] 編號（TradingAgents 1.0 強綁定溯源） ──
    bull_top = bull[:5]
    bear_top = bear[:5]
    evidence_store: list[dict[str, str]] = []
    for side_lbl, lst in (("bull", bull_top), ("bear", bear_top)):
        for it in lst:
            eid = f"e{len(evidence_store) + 1}"
            it["id"] = eid
            evidence_store.append({
                "id": eid,
                "side": side_lbl,
                "level": it["level"],
                "cite": it["cite"],
                "point": it["point"],
            })

    result = {
        "ok": True,
        "engine_role": "deterministic_fact_sheet",
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "code": ctx["code"],
        "name": ctx["name"],
        "industry": ctx["industry"],
        "business_model": bm["label"],
        "snapshot": {
            "price": ctx["price"], "pe": ctx["pe"], "pb": ctx["pb"], "yield": ctx["yield"],
            "implied_g_5y_pct": imp_g, "cum_yoy": rv.get("cum_yoy"),
            "gross_margin_q": fm.get("gross_margin_q"), "op_margin_q": fm.get("op_margin_q"),
            "roe_ttm_pct": fm.get("roe_ttm_pct"), "roic_approx_pct": fm.get("roic_approx_pct"),
            "core_purity_pct": fm.get("core_purity_pct"), "f_score": fm.get("f_score"), "f_score_max": fm.get("f_score_max"),
        },
        "bull_case": bull_top,
        "bear_case": bear_top,
        "evidence_store": evidence_store,
        "the_crux": the_crux,
        "pre_mortem": pre_mortem,
        "suggested_kill_switches": _default_kill_switches(ctx),
        "prior_theses": prior_theses[:5],
        "disclaimer": DISCLAIMER,
    }
    assert_clean_debate(result)
    return result


# ── 二、雙股二選一 PK 辯論（Head-to-Head） ────────────────────────────────────

def head_to_head_debate(store: Store | None, code_a: str, code_b: str) -> dict[str, Any]:
    """兩檔個股 8 維硬數據正面對決，提煉各自領先維度與情境取捨（不給買賣指令）。"""
    store = store or Store()
    a = _build_stock_context(store, code_a)
    b = _build_stock_context(store, code_b)
    if not a or not b:
        miss = [c for c, x in ((code_a, a), (code_b, b)) if not x]
        return {"ok": False, "error": f"本機 market.db 查無以下代號資料：{', '.join(miss)}"}

    dims_spec = [
        ("營收成長動能（累計年增）", a["rv"].get("cum_yoy"), b["rv"].get("cum_yoy"), "%", True),
        ("單季毛利率（定價權）", a["fm"].get("gross_margin_q"), b["fm"].get("gross_margin_q"), "%", True),
        ("單季營益率（本業賺錢力）", a["fm"].get("op_margin_q"), b["fm"].get("op_margin_q"), "%", True),
        ("資本回報（ROIC 近似）", a["fm"].get("roic_approx_pct"), b["fm"].get("roic_approx_pct"), "%", True),
        ("本業獲利純度（排雷）", a["fm"].get("core_purity_pct"), b["fm"].get("core_purity_pct"), "%", True),
        ("財務體質（F-Score）", a["fm"].get("f_score"), b["fm"].get("f_score"), "分", True),
        ("市場定價門檻（反推隱含成長，越低越保守）", a["implied_g_5y_pct"], b["implied_g_5y_pct"], "%", False),
        ("外資近 20 日籌碼（張）", a["foreign_20d"], b["foreign_20d"], "張", True),
    ]

    scoreboard = []
    a_wins, b_wins = [], []
    for label, va, vb, unit, higher_better in dims_spec:
        winner = "平手／缺資料"
        if va is not None and vb is not None:
            if abs(va - vb) < 1e-6:
                winner = "平手"
            elif (va > vb) if higher_better else (va < vb):
                winner = f"{a['code']} {a['name']}"
                a_wins.append(label)
            else:
                winner = f"{b['code']} {b['name']}"
                b_wins.append(label)
        scoreboard.append({
            "dimension": label, "a_val": va, "b_val": vb, "unit": unit, "winner": winner,
        })

    # 各自紅藍軍精華
    deb_a = stock_debate(store, a["code"])
    deb_b = stock_debate(store, b["code"])

    tradeoff = (
        f"量化 8 維對決結果：**{a['code']} {a['name']}** 領先 {len(a_wins)} 項（{'、'.join(a_wins[:3]) or '無'}），"
        f"**{b['code']} {b['name']}** 領先 {len(b_wins)} 項（{'、'.join(b_wins[:3]) or '無'}）。"
        f"核心取捨在於：偏重「{a['name']} 的 {a_wins[0] if a_wins else '現行結構'}」vs「{b['name']} 的 {b_wins[0] if b_wins else '現行結構'}」。"
    )
    res = {
        "ok": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "stock_a": {"code": a["code"], "name": a["name"], "industry": a["industry"], "business_model": a["business_model"]["label"],
                    "price": a["price"], "pe": a["pe"], "implied_g_5y_pct": a["implied_g_5y_pct"], "the_crux": deb_a["the_crux"]},
        "stock_b": {"code": b["code"], "name": b["name"], "industry": b["industry"], "business_model": b["business_model"]["label"],
                    "price": b["price"], "pe": b["pe"], "implied_g_5y_pct": b["implied_g_5y_pct"], "the_crux": deb_b["the_crux"]},
        "scoreboard": scoreboard,
        "a_lead_dims": a_wins,
        "b_lead_dims": b_wins,
        "tradeoff_summary": tradeoff,
        "disclaimer": DISCLAIMER,
    }
    assert_clean_debate(res)
    return res


# ── 三、反討好蘇格拉底反詰（Devil's Advocate） ───────────────────────────────

def devils_advocate(
    store: Store | None,
    code: str,
    user_thesis: str,
    stance: str = "bull",
) -> dict[str, Any]:
    """反討好思辨協議：先站在使用者立場的對立面，強制調出本機硬數據挑刺與反詰，再客觀並列正反條件。"""
    store = store or Store()
    deb = stock_debate(store, code)
    if not deb.get("ok"):
        return deb

    st_norm = "bear" if str(stance).strip().lower() in ("bear", "short", "空", "看空") else "bull"
    # 嚴守反討好原則：用戶看多 → 先亮出最強空方反證；用戶看空 → 先亮出最強多方反證
    counter_evidence = deb["bear_case"] if st_norm == "bull" else deb["bull_case"]
    supporting_evidence = deb["bull_case"] if st_norm == "bull" else deb["bear_case"]
    snap = deb["snapshot"]
    thesis_clean = (user_thesis or "").strip() or ("看好基本面成長與評價具吸引力" if st_norm == "bull" else "看壞獲利動能與估值下修風險")

    # 針對使用者論點文字中的關鍵詞產生量身打造的蘇格拉底反問句
    questions: list[str] = []
    if st_norm == "bull":
        if any(k in thesis_clean for k in ("便宜", "低估", "本益比", "pe", "PE")):
            questions.append(
                f"你提到估值便宜（目前 PE {snap['pe']} 倍、反推 5 年隱含成長 {snap['implied_g_5y_pct']}%）："
                f"這組低倍數是市場錯誤定價，還是市場正在提前反映未來 2 季毛利率／景氣循環見頂？你的證偽線設在哪裡？"
            )
        if any(k in thesis_clean for k in ("擴產", "翻倍", "滲透", "水冷", "AI", "訂單")):
            questions.append(
                f"若新產品／擴產如期放量，毛利率（最新 {snap['gross_margin_q']}%）與營業利益率（{snap['op_margin_q']}%）能否同步擴張？"
                "抑或折舊與二線殺價會吃掉營收成長的獲利彈性？"
            )
        questions.append(f"如果 1 年後回頭看，{deb['name']} 的股價表現大幅落後大盤，事後最可能發現你今天忽略了哪一個反方硬數據？")
        questions.append(f"面對目前最強反證「{counter_evidence[0]['point'][:50]}」，你需要看到下季財報出現哪個具體數字，才算化解這項風險？")
    else:
        questions.append(f"你持偏空觀點，但面對目前最強多方硬數據「{counter_evidence[0]['point'][:50]}」，這股動能若再延續 2 季，你的看空假設何時會被證偽？")
        questions.append(f"目前現價隱含 5 年成長為 {snap['implied_g_5y_pct']}%、PE {snap['pe']} 倍，市場是否早已把你擔心的利空定價進去大半？")
        questions.append(f"若未來 2 季同業整體出現估值修復，{deb['name']} 是否有獨立於族群之外的結構性衰退證據？")

    res = {
        "ok": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "code": deb["code"],
        "name": deb["name"],
        "industry": deb["industry"],
        "user_stance": "看多假設" if st_norm == "bull" else "看空假設",
        "user_thesis": thesis_clean,
        "protocol_note": "【反討好協議啟動】以下優先呈現與你觀點相反之本機硬數據反證與蘇格拉底詰問，避免確認偏誤。",
        "counter_evidence_first": counter_evidence,
        "socratic_questions": questions[:3],
        "supporting_evidence": supporting_evidence,
        "the_crux": deb["the_crux"],
        "suggested_kill_switches": deb["suggested_kill_switches"],
        "disclaimer": DISCLAIMER,
    }
    assert_clean_debate(res)
    return res


# ── 四、免綁持股「研究論點時光機（Thesis Ledger）」 ───────────────────────────

def load_thesis_ledger(path: Path = THESIS_LEDGER_PATH) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw.get("entries", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    except Exception:
        return []


def save_thesis_ledger(entries: list[dict[str, Any]], path: Path = THESIS_LEDGER_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"updated_at": dt.datetime.now().isoformat(timespec="seconds"), "entries": entries}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


EXCESS_NEUTRAL_BAND_PCT = 2.0
BENCHMARK_MAX_LAG_DAYS = 5  # 約 3 個交易日，超過即視為基準停更


def _lookup_specific_benchmark(store: Store, bm_code: str) -> list[tuple[str, float]]:
    """嚴格查詢指定基準代碼序列（絕不跨商品退回，避免 0050 元與 TAIEX 點數混除）。"""
    c = str(bm_code or "").strip().upper()
    if c == "TAIEX":
        rows = store.db.execute("SELECT date, close FROM taiex WHERE close>0 ORDER BY date ASC").fetchall()
        return [(str(r["date"]), float(r["close"])) for r in rows]
    px = store.unified_prices(c, limit=1000, include_crash_prices=False)
    pts = [(str(p["date"]), float(p["close"])) for p in px if p.get("close") and float(p["close"]) > 0]
    return sorted(pts, key=lambda x: x[0])


def _lookup_benchmark_series(store: Store) -> tuple[str, list[tuple[str, float]]]:
    """建卡預設基準：優先查詢本機官方 0050 收盤價序列；若無則改採加權指數 TAIEX。"""
    pts_0050 = _lookup_specific_benchmark(store, "0050")
    if pts_0050:
        return "0050", pts_0050
    pts_taiex = _lookup_specific_benchmark(store, "TAIEX")
    if pts_taiex:
        return "TAIEX", pts_taiex
    return "0050", []


def _price_on_or_before(series: list[tuple[str, float]], iso_date: str) -> tuple[str | None, float | None]:
    if not series or not iso_date:
        return None, None
    best_d: str | None = None
    best_px: float | None = None
    for d, px in series:
        if d <= iso_date:
            best_d, best_px = d, px
        else:
            break
    return best_d, best_px


def _adj_factor_between(store: Store, code: str, start_date: str, end_date: str) -> tuple[float, int, bool]:
    """回傳 (還原倍數連乘積, crash_adj 事件數, 是否有無係數之除權息事件)。
    若期間內有官方 crash_adj 還原係數，實際含息報酬 = (end_px * factor / start_px) - 1。
    """
    if not code or not start_date or not end_date or end_date <= start_date:
        return 1.0, 0, False
    adjs = [
        float(r["factor"])
        for r in store.db.execute(
            "SELECT factor FROM crash_adj WHERE code=? AND date>? AND date<=? ORDER BY date ASC",
            (str(code).strip(), start_date, end_date),
        )
        if plausible_adj_factor(r["factor"])
    ]
    mult = 1.0
    for f in adjs:
        mult *= f
    has_unadj_ex = False
    if not adjs:
        ev = store.db.execute(
            "SELECT 1 FROM corporate_events WHERE code=? AND event_type='ex_dividend' AND event_date>? AND event_date<=? LIMIT 1",
            (str(code).strip(), start_date, end_date),
        ).fetchone()
        has_unadj_ex = ev is not None
    return mult, len(adjs), has_unadj_ex


def _date_gap_days(d1: str | None, d2: str | None) -> int | None:
    if not d1 or not d2:
        return None
    try:
        return abs((dt.date.fromisoformat(d1[:10]) - dt.date.fromisoformat(d2[:10])).days)
    except ValueError:
        return None


def _classify_excess_band(
    excess_pct: float | None,
    *,
    band: float = EXCESS_NEUTRAL_BAND_PCT,
    stance: str = "看多研究",
) -> str:
    if excess_pct is None:
        return "無基準資料"
    is_bear = ("偏空" in str(stance)) or (str(stance).lower() in ("bear", "short"))
    if is_bear:
        if excess_pct <= -band:
            return "論點方向吻合（相對落後）"
        if excess_pct >= band:
            return "論點方向背離（相對領先）"
        return f"中性帶內(±{int(band)}%)"
    if excess_pct >= band:
        return "領先基準"
    if excess_pct <= -band:
        return "落後基準"
    return f"中性帶內(±{int(band)}%)"


def add_thesis_entry(
    store: Store | None,
    *,
    code: str,
    thesis: str,
    stance: str = "bull",
    kill_switches: list[dict[str, Any]] | None = None,
    tags: list[str] | None = None,
    notes: str = "",
    horizon_days: int = 90,
    path: Path = THESIS_LEDGER_PATH,
) -> dict[str, Any]:
    """新增一筆免綁持股之研究論點卡：鎖定建卡日股價、基準（0050/TAIEX）價格與日期、基本面快照與 3 條量化證偽線。"""
    store = store or Store()
    ctx = _build_stock_context(store, code)
    if not ctx:
        return {"ok": False, "error": f"本機 market.db 查無 {code} 資料，無法建立論點卡。"}

    today_iso = dt.date.today().isoformat()
    bm_code, bm_series = _lookup_benchmark_series(store)
    bm_date = bm_series[-1][0] if bm_series else None
    bm_px = bm_series[-1][1] if bm_series else None

    ks = kill_switches if kill_switches else _default_kill_switches(ctx)
    entry = {
        "id": uuid.uuid4().hex[:8],
        "created_at": today_iso,
        "horizon_days": int(horizon_days),
        "code": ctx["code"],
        "name": ctx["name"],
        "industry": ctx["industry"],
        "stance": "看多研究" if str(stance).lower() not in ("bear", "short", "空", "看空") else "偏空警戒",
        "thesis": thesis.strip(),
        "notes": notes.strip(),
        "tags": tags or ([ctx["chain"]["name"]] if ctx.get("chain") else [ctx["industry"]]),
        "status": "active",
        "entry_snapshot": {
            "price": ctx["price"],
            "price_date": ctx.get("price_date") or today_iso,
            "benchmark_code": bm_code,
            "benchmark_price": bm_px,
            "benchmark_date": bm_date,
            "pe": ctx["pe"],
            "pb": ctx["pb"],
            "cum_yoy": ctx["rv"].get("cum_yoy"),
            "gross_margin_q": ctx["fm"].get("gross_margin_q"),
            "op_margin_q": ctx["fm"].get("op_margin_q"),
            "core_purity_pct": ctx["fm"].get("core_purity_pct"),
            "f_score": ctx["fm"].get("f_score"),
            "fin_quarter": ctx["fm"].get("fin_quarter"),
            "rev_month": ctx["rv"].get("rev_month"),
        },
        "kill_switches": ks,
    }
    assert_clean_debate(entry)
    entries = load_thesis_ledger(path)
    entries.insert(0, entry)
    save_thesis_ledger(entries, path)
    return {"ok": True, "entry": entry, "total_entries": len(entries)}


def _eval_kill_switch(ks: dict[str, Any], ctx: dict[str, Any], entry_price: float | None) -> dict[str, Any]:
    """用最新本機硬數據檢驗單條證偽線是否觸發。"""
    metric = ks.get("metric")
    thr = ks.get("threshold")
    fm, rv = ctx["fm"], ctx["rv"]
    cur = None
    triggered = False

    if metric == "cum_yoy_lt":
        cur = rv.get("cum_yoy")
        triggered = cur is not None and thr is not None and cur < float(thr)
    elif metric == "yoy_lt":
        cur = rv.get("yoy")
        triggered = cur is not None and thr is not None and cur < float(thr)
    elif metric == "gm_lt":
        cur = fm.get("gross_margin_q")
        triggered = cur is not None and thr is not None and cur < float(thr)
    elif metric == "om_lt":
        cur = fm.get("op_margin_q")
        triggered = cur is not None and thr is not None and cur < float(thr)
    elif metric == "core_purity_lt":
        cur = fm.get("core_purity_pct")
        triggered = cur is not None and thr is not None and cur < float(thr)
    elif metric == "f_score_lt":
        cur = fm.get("f_score")
        triggered = cur is not None and thr is not None and cur < float(thr)
    elif metric == "pe_gt":
        cur = ctx.get("pe")
        triggered = cur is not None and thr is not None and cur > float(thr)
    elif metric == "pb_gt":
        cur = ctx.get("pb")
        triggered = cur is not None and thr is not None and cur > float(thr)
    elif metric == "price_drawdown_gt":
        if ctx.get("price") and entry_price and entry_price > 0:
            dd = round((ctx["price"] / entry_price - 1.0) * 100.0, 1)
            cur = dd
            triggered = thr is not None and dd <= -abs(float(thr))

    return {
        "metric": metric,
        "label": ks.get("label") or metric,
        "threshold": thr,
        "current": cur,
        "unit": ks.get("unit", ""),
        "triggered": bool(triggered),
    }


def audit_thesis_ledger(
    store: Store | None = None,
    *,
    path: Path = THESIS_LEDGER_PATH,
    filter_code: str | None = None,
) -> dict[str, Any]:
    """拿本機最新 market.db 數據自動對已存論點卡對答案：判定「假設強化 / 持平觀察 / 已觸發證偽」，
    並以建卡同一基準商品、日期對齊檢核、除權息還原（或未還原標記）計算超額報酬與 ±2% 中性帶。
    """
    store = store or Store()
    entries = load_thesis_ledger(path)
    if filter_code:
        fc = str(filter_code).strip()
        entries = [e for e in entries if str(e.get("code") or "").strip() == fc]
    audited: list[dict[str, Any]] = []
    ctx_cache: dict[str, dict[str, Any] | None] = {}
    default_bm_code, _ = _lookup_benchmark_series(store)
    bm_cache: dict[str, list[tuple[str, float]]] = {}

    def _get_bm(bm_c: str) -> list[tuple[str, float]]:
        k = str(bm_c or "").strip().upper()
        if k not in bm_cache:
            bm_cache[k] = _lookup_specific_benchmark(store, k)
        return bm_cache[k]

    for e in entries:
        code = e["code"]
        if code not in ctx_cache:
            ctx_cache[code] = _build_stock_context(store, code)
        ctx = ctx_cache[code]
        es = e.get("entry_snapshot") or {}
        target_bm = str(es.get("benchmark_code") or default_bm_code)
        bm_series = _get_bm(target_bm)
        bm_latest_date = bm_series[-1][0] if bm_series else None
        bm_latest = bm_series[-1][1] if bm_series else None

        if not ctx:
            audited.append({
                **e,
                "verdict": "資料缺席",
                "price_change_pct": None,
                "benchmark_code": target_bm,
                "benchmark_change_pct": None,
                "excess_return_pct": None,
                "excess_band": "無基準資料",
                "return_basis": "unavailable",
                "ks_checks": [],
            })
            continue

        entry_date = str(es.get("price_date") or e.get("created_at") or "")
        stock_date = ctx.get("price_date")
        # 除權息還原係數：有 crash_adj 則算含息還原報酬；無還原係數但有除權息日則顯式標記未還原
        stk_mult, stk_adj_n, stk_unadj_ex = _adj_factor_between(store, code, entry_date, stock_date or "")
        px_chg_raw: float | None = None
        if ctx.get("price") and es.get("price") and es["price"] > 0:
            px_chg_raw = ((float(ctx["price"]) * stk_mult) / float(es["price"]) - 1.0) * 100.0
        px_chg = round(px_chg_raw, 1) if px_chg_raw is not None else None

        # 基準比對：僅限同一商品（target_bm），並檢核基準最新日期是否落後個股超過 5 個日曆日
        gap_days = _date_gap_days(stock_date, bm_latest_date)
        bm_stale = (gap_days is not None and gap_days > BENCHMARK_MAX_LAG_DAYS)
        bm_entry = es.get("benchmark_price")
        bm_entry_date = es.get("benchmark_date") or str(e.get("created_at") or "")
        if bm_entry is None:
            bm_entry_date_found, bm_entry = _price_on_or_before(bm_series, str(e.get("created_at") or ""))
            if bm_entry_date_found:
                bm_entry_date = bm_entry_date_found

        bm_mult, bm_adj_n, bm_unadj_ex = (
            _adj_factor_between(store, target_bm, str(bm_entry_date or ""), bm_latest_date or "")
            if target_bm != "TAIEX"
            else (1.0, 0, False)
        )
        bm_chg_raw: float | None = None
        if (not bm_stale) and bm_latest is not None and bm_entry and float(bm_entry) > 0:
            bm_chg_raw = ((bm_latest * bm_mult) / float(bm_entry) - 1.0) * 100.0
        bm_chg = round(bm_chg_raw, 1) if bm_chg_raw is not None else None

        # 用未四捨五入原始值相減再取位（消除雙重四捨五入邊界漂移）
        excess_pct = round(px_chg_raw - bm_chg_raw, 1) if (px_chg_raw is not None and bm_chg_raw is not None) else None
        if stk_unadj_ex or bm_unadj_ex:
            return_basis = "price_return_unadjusted_ex_div"
            excess_band = "期間含除權息(未還原)"
        else:
            return_basis = "total_return_adjusted" if (stk_adj_n > 0 or bm_adj_n > 0) else "price_return"
            if bm_stale:
                excess_band = "無基準資料（基準停更）"
            else:
                excess_band = _classify_excess_band(excess_pct, stance=str(e.get("stance") or "看多研究"))

        # 檢核追蹤期間（horizon_days）是否已屆滿
        horizon_days = int(e.get("horizon_days") or 90)
        elapsed_days = _date_gap_days(str(e.get("created_at") or ""), stock_date or dt.date.today().isoformat())
        horizon_status = (
            f"已屆滿（{elapsed_days}/{horizon_days}天）"
            if (elapsed_days is not None and elapsed_days >= horizon_days)
            else f"觀察中（{elapsed_days or 0}/{horizon_days}天）"
        )

        checks = [_eval_kill_switch(ks, ctx, es.get("price")) for ks in (e.get("kill_switches") or [])]
        hit_cnt = sum(1 for c in checks if c["triggered"])

        # 判定假設強化 vs 持平 vs 觸發證偽
        cur_cy = ctx["rv"].get("cum_yoy")
        old_cy = es.get("cum_yoy")
        cur_gm = ctx["fm"].get("gross_margin_q")
        old_gm = es.get("gross_margin_q")
        strengthened = (
            hit_cnt == 0
            and (
                (cur_cy is not None and old_cy is not None and cur_cy >= old_cy + 5.0)
                or (cur_gm is not None and old_gm is not None and cur_gm >= old_gm + 1.0)
            )
        )
        if hit_cnt > 0:
            verdict = f"已觸發證偽（{hit_cnt}/{len(checks)} 條）"
            verdict_code = "falsified"
        elif strengthened:
            verdict = "假設強化"
            verdict_code = "strengthened"
        else:
            verdict = "持平觀察"
            verdict_code = "intact"

        audited.append({
            **e,
            "current_snapshot": {
                "price": ctx["price"], "price_date": stock_date,
                "pe": ctx["pe"], "pb": ctx["pb"],
                "benchmark_code": target_bm,
                "benchmark_price": bm_latest,
                "benchmark_date": bm_latest_date,
                "cum_yoy": cur_cy, "gross_margin_q": cur_gm,
                "op_margin_q": ctx["fm"].get("op_margin_q"),
                "core_purity_pct": ctx["fm"].get("core_purity_pct"),
                "f_score": ctx["fm"].get("f_score"),
                "fin_quarter": ctx["fm"].get("fin_quarter"),
                "rev_month": ctx["rv"].get("rev_month"),
            },
            "price_change_pct": px_chg,
            "benchmark_code": target_bm,
            "benchmark_change_pct": bm_chg,
            "excess_return_pct": excess_pct,
            "excess_band": excess_band,
            "return_basis": return_basis,
            "horizon_status": horizon_status,
            "ks_checks": checks,
            "triggered_count": hit_cnt,
            "verdict": verdict,
            "verdict_code": verdict_code,
        })

    return {
        "ok": True,
        "audited_at": dt.datetime.now().isoformat(timespec="seconds"),
        "benchmark_code": default_bm_code,
        "neutral_band_pct": EXCESS_NEUTRAL_BAND_PCT,
        "total": len(audited),
        "falsified_count": sum(1 for x in audited if x.get("verdict_code") == "falsified"),
        "strengthened_count": sum(1 for x in audited if x.get("verdict_code") == "strengthened"),
        "entries": audited,
        "disclaimer": DISCLAIMER,
    }


def delete_thesis_entry(entry_id: str, path: Path = THESIS_LEDGER_PATH) -> dict[str, Any]:
    entries = load_thesis_ledger(path)
    kept = [e for e in entries if e.get("id") != entry_id]
    if len(kept) == len(entries):
        return {"ok": False, "error": f"找不到論點編號 {entry_id}"}
    save_thesis_ledger(kept, path)
    return {"ok": True, "deleted_id": entry_id, "remaining": len(kept)}


# ── 四之二、ai-hedge-fund 風格「因子與分析師 Spearman Rank IC 計分卡」 ──────────

def _average_ranks(vals: list[float]) -> list[float]:
    """純標準庫平手平均秩次（Tie-aware Average Ranking），供精準計算 Spearman Rank IC。"""
    n = len(vals)
    indexed = sorted(enumerate(vals), key=lambda x: x[1])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_r = 0.5 * (i + j) + 1.0
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = avg_r
        i = j + 1
    return ranks


def spearman_rank_ic(xs: list[float], ys: list[float]) -> float | None:
    """計算橫截面 Spearman 秩相關係數（Information Coefficient, IC）。"""
    n = len(xs)
    if n < 5 or n != len(ys):
        return None
    rx = _average_ranks(xs)
    ry = _average_ranks(ys)
    mx = sum(rx) / n
    my = sum(ry) / n
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    if sxx <= 1e-12 or syy <= 1e-12:
        return None
    sxy = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    return sxy / math.sqrt(sxx * syy)


_IC_FACTORS: tuple[tuple[str, str], ...] = (
    ("gm_yoy_pp", "毛利率年增（定價權改善）"),
    ("om_yoy_pp", "營益率年增（本業營運槓桿）"),
    ("rev_q_yoy_pct", "單季營收年增（成長動能）"),
    ("roic_approx_pct", "TTM ROIC 近似（資本效率）"),
    ("opex_dilution_pp", "費用率稀釋（營業費用飛輪）"),
    ("f_score", "Piotroski F-Score（財務排雷）"),
)


def compute_ic_scorecard(
    store: Store | None = None,
    *,
    ledger_audit: dict[str, Any] | None = None,
    ledger_path: Path = THESIS_LEDGER_PATH,
    min_cross_section: int = 30,
    min_market_coverage: int = 1200,
) -> dict[str, Any]:
    """計算 PIT 季報因子橫截面 Spearman IC / ICIR 計分卡 ＋ 研究論點時光機命中率計分卡。

    方法論與限制（誠實揭露）：
    - 已同步至 fin_filing_dates 的個股採用實際上傳公告日（強制 filed_date < entry_date），其餘退回法定截止日。
    - 單期橫截面僅涵蓋進出場皆有收盤價之個股（下市缺出場價標的未計入，存在輕微存活者偏誤）。
    - 權重乘數須同時通過期數 >= 8 與 6 因子 Bonferroni 多重檢定門檻（alpha = 0.05 / 6）才啟用非 1.0x 乘數。
    """
    store = store or Store()
    from .factor_lab import (
        _clean_code,
        _load_price_table,
        build_pit_snapshot,
        load_filing_dates_map,
        quarter_statutory_deadline,
        resolve_post_deadline_trading_day,
    )

    filed_map = load_filing_dates_map(store)
    use_actual = bool(filed_map)

    # 載入 fin_market 依個股整理（舊→新）與官方產業別
    fm_by_code: dict[str, list[dict[str, Any]]] = {}
    all_q_set: set[str] = set()
    for r in store.db.execute("SELECT * FROM fin_market ORDER BY code, date ASC"):
        d_row = dict(r)
        if not _clean_code(d_row.get("code") or ""):
            continue
        fm_by_code.setdefault(d_row["code"], []).append(d_row)
        all_q_set.add(d_row["date"])
    all_qs = sorted(all_q_set)

    ind_by_code: dict[str, str] = {}
    for r in store.db.execute("SELECT code, industry FROM revenue WHERE industry IS NOT NULL AND industry != '' ORDER BY date"):
        ind_by_code[r["code"]] = r["industry"]

    fprices = _load_price_table(store)
    adj_events: dict[str, list[tuple[str, float]]] = {}
    for r in store.db.execute("SELECT code, date, factor FROM crash_adj WHERE factor IS NOT NULL ORDER BY code, date ASC"):
        if plausible_adj_factor(r["factor"]):
            adj_events.setdefault(r["code"], []).append((str(r["date"]), float(r["factor"])))
    tdays = sorted(fprices.keys())

    # 對應各季法定公告後首交易日
    q_entry: dict[str, str] = {}
    for ql in all_qs:
        dl = quarter_statutory_deadline(ql)
        if not dl:
            continue
        td = resolve_post_deadline_trading_day(dl, tdays)
        if td and len(fprices.get(td) or {}) >= min_market_coverage:
            q_entry[ql] = td

    valid_qs = [q for q in all_qs if q in q_entry]
    ic_series: dict[str, list[dict[str, Any]]] = {fk: [] for fk, _ in _IC_FACTORS}

    def _adj_ret(code: str, d0: str, d1: str) -> float | None:
        p0 = (fprices.get(d0) or {}).get(code)
        p1 = (fprices.get(d1) or {}).get(code)
        if not p0 or not p1 or p0 <= 0 or p1 <= 0:
            return None
        mult = 1.0
        for ev_d, f in adj_events.get(code, ()):
            if d0 < ev_d <= d1:
                mult *= f
        return (p1 * mult / p0) - 1.0

    for idx in range(len(valid_qs) - 1):
        q0 = valid_qs[idx]
        q1 = valid_qs[idx + 1]
        d0, d1 = q_entry[q0], q_entry[q1]
        if d1 <= d0 or idx < 4:
            continue
        snap_rows = build_pit_snapshot(
            q0,
            d0,
            fm_by_code,
            fprices.get(d0) or {},
            ind_by_code,
            filed_map=filed_map,
            use_actual_filing_dates=use_actual,
        )
        if not snap_rows:
            continue
        for fk, _ in _IC_FACTORS:
            xs: list[float] = []
            ys: list[float] = []
            for ft in snap_rows:
                if ft.get("sector_type") != "general":
                    continue
                val = ft.get(fk)
                if val is None or not math.isfinite(float(val)):
                    continue
                ret = _adj_ret(ft["code"], d0, d1)
                if ret is None or not math.isfinite(ret):
                    continue
                xs.append(float(val))
                ys.append(float(ret))
            if len(xs) >= min_cross_section:
                ic = spearman_rank_ic(xs, ys)
                if ic is not None:
                    ic_series[fk].append({"quarter": q0, "n": len(xs), "ic": round(ic, 4)})

    mt_info = multiple_testing_risk(len(_IC_FACTORS), alpha=0.05)
    alpha_bonf = float(mt_info["bonferroni_alpha"])
    factor_rows: list[dict[str, Any]] = []
    for fk, flabel in _IC_FACTORS:
        pts = ic_series[fk]
        ics = [p["ic"] for p in pts]
        m = len(ics)
        if m == 0:
            factor_rows.append({
                "factor": fk,
                "label": flabel,
                "periods": 0,
                "mean_ic": None,
                "ic_std": None,
                "icir": None,
                "t_stat": None,
                "p_value": None,
                "pos_ic_rate_pct": None,
                "weight_multiplier": 1.0,
                "verdict": "樣本不足（尚未同步足夠 PIT 季別）",
            })
            continue
        mean_ic = sum(ics) / m
        ic_std = statistics.stdev(ics) if m >= 2 else 0.0
        icir = (mean_ic / ic_std) if ic_std > 1e-9 else None
        t_stat = (mean_ic / (ic_std / math.sqrt(m))) if (m >= 2 and ic_std > 1e-9) else None
        p_val = student_t_two_sided_p(t_stat, m - 1) if (t_stat is not None and m >= 2) else None
        pos_rate = round(sum(1 for x in ics if x > 0) / m * 100.0, 1)

        # 保守權重乘數（ai-hedge-fund 精神＋Bonferroni 多重比較防過擬合）
        if m >= 8 and p_val is not None and p_val < alpha_bonf and icir is not None:
            mult = round(max(0.5, min(1.5, 1.0 + 0.5 * icir)), 2)
            verdict = "通過多重檢定顯著正向（可適度加權觀察）" if mean_ic > 0 else "通過多重檢定顯著反向（須警覺反轉效應）"
        elif m < 8:
            mult = 1.0
            verdict = f"期數偏少（{m} 期 < 8），維持基準 1.0x"
        elif p_val is not None and p_val < 0.05:
            mult = 1.0
            verdict = f"未過 6 因子 Bonferroni 門檻（p={p_val:.4f} >= {alpha_bonf:.4f}），維持 1.0x"
        else:
            mult = 1.0
            verdict = "未達 5% 統計顯著（與隨機難分，維持 1.0x）"

        factor_rows.append({
            "factor": fk,
            "label": flabel,
            "periods": m,
            "mean_ic": round(mean_ic, 4),
            "ic_std": round(ic_std, 4),
            "icir": round(icir, 3) if icir is not None else None,
            "t_stat": round(t_stat, 2) if t_stat is not None else None,
            "p_value": round(p_val, 4) if p_val is not None else None,
            "pos_ic_rate_pct": pos_rate,
            "weight_multiplier": mult,
            "verdict": verdict,
        })

    factor_rows.sort(key=lambda r: -(r["icir"] if r["icir"] is not None else -999.0))

    # 論點時光機歷史命中率計分卡（排除未還原除權息與基準停更條目，並區分已屆滿期 vs 觀察中）
    la = ledger_audit if ledger_audit is not None else audit_thesis_ledger(store, path=ledger_path)
    entries = la.get("entries") or []
    scored_entries = [
        e for e in entries
        if e.get("excess_return_pct") is not None
        and e.get("return_basis") != "price_return_unadjusted_ex_div"
        and "無基準" not in str(e.get("excess_band") or "")
        and "停更" not in str(e.get("excess_band") or "")
    ]
    matured_entries = [e for e in scored_entries if str(e.get("horizon_status") or "").startswith("已屆滿")]
    eval_pool = matured_entries if len(matured_entries) >= 5 else scored_entries
    hits = 0
    signed_excess: list[float] = []
    for e in eval_pool:
        ex = float(e["excess_return_pct"])
        is_bear = "偏空" in str(e.get("stance") or "")
        s_ex = -ex if is_bear else ex
        signed_excess.append(s_ex)
        if s_ex >= EXCESS_NEUTRAL_BAND_PCT:
            hits += 1
    n_sc = len(eval_pool)
    ledger_card = {
        "total_entries": len(entries),
        "scored_entries": len(scored_entries),
        "matured_entries": len(matured_entries),
        "direction_hit_rate_pct": round(hits / n_sc * 100.0, 1) if n_sc > 0 else None,
        "mean_signed_excess_pct": round(sum(signed_excess) / n_sc, 2) if n_sc > 0 else None,
        "falsified_count": int(la.get("falsified_count") or 0),
        "status": (
            f"樣本累積中（已屆滿 {len(matured_entries)} 筆／有效對帳 {len(scored_entries)} 筆 < 5，暫不自動調權）"
            if len(matured_entries) < 5
            else f"已屆滿對帳 {len(matured_entries)} 筆，方向勝率 {round(hits / n_sc * 100.0, 1)}%"
        ),
    }

    return {
        "ok": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "horizon": "1Q (PIT 公告後首交易日至下季公告後首交易日，含除權息還原；進出場缺價標的未計入，含輕微存活者偏誤)",
        "actual_filing_dates_used": len(filed_map),
        "multiple_testing": mt_info,
        "factors": factor_rows,
        "ledger_scorecard": ledger_card,
        "disclaimer": DISCLAIMER,
    }


def format_scorecard_markdown(sc: dict[str, Any]) -> str:
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    lc = sc.get("ledger_scorecard") or {}
    L = [
        f"# UAnalyze 因子與研究論點 Spearman IC 計分卡（{sc.get('generated_at', '')}）",
        "",
        f"> **檢驗口徑**：{sc.get('horizon', '')}",
        f"> **論點時光機計分**：總筆數 {lc.get('total_entries', 0)} ｜ 有效對帳 {lc.get('scored_entries', 0)} ｜ {lc.get('status', '')}",
        "",
        "| 基本面因子（派別） | 有效期數 | 平均 Rank IC | IC 標準差 | ICIR | t 值 | p 值 | 正 IC 占比 | 建議乘數 | 客觀判讀 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for r in sc.get("factors") or []:
        L.append(
            f"| **{r['label']}** | {r['periods']} | {na(r['mean_ic'])} | {na(r['ic_std'])} "
            f"| {na(r['icir'])} | {na(r['t_stat'])} | {na(r['p_value'])} | {na(r['pos_ic_rate_pct'], '%')} "
            f"| {r['weight_multiplier']:.2f}x | {r['verdict']} |"
        )
    L += ["", f"※ {sc.get('disclaimer', DISCLAIMER)}"]
    return "\n".join(L)


# ── 五、Markdown 格式化（嚴格零 LaTeX、零買賣禁語） ───────────────────────────

def format_debate_markdown(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"無法產生思辨報告：{res.get('error', '未知錯誤')}"
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    s = res["snapshot"]
    fs = f"{s['f_score']}/{s['f_score_max']}" if s.get("f_score") is not None else "—"
    L = [
        f"# UAnalyze 5.0 買方紅藍軍思辨報告｜{res['code']} {res['name']}（{res['industry']}）",
        "",
        f"> **商業模式**：{res['business_model']} ｜ 現價 {na(s['price'], ' 元')} ｜ PE {na(s['pe'])} ｜ 反推 5 年隱含成長 {na(s['implied_g_5y_pct'], '%')} ｜ 累計營收年增 {na(s['cum_yoy'], '%')} ｜ 毛利 {na(s['gross_margin_q'], '%')} ｜ ROE {na(s['roe_ttm_pct'], '%')} ｜ 本業純度 {na(s['core_purity_pct'], '%')} ｜ F-Score {fs}",
        "",
        "## 一、唯一關鍵勝負手（The Crux）",
        f"- {res['the_crux']}",
        "",
        "## 二、正方論證（成長與護城河派）",
    ]
    for it in res["bull_case"]:
        eid = f"[{it['id']}] " if it.get("id") else ""
        L.append(f"- {eid}`[{it['tag']}]` {it['point']} *（來源：{it['cite']}）*")
    L += ["", "## 三、反方論證（空頭排雷與價值懷疑派）"]
    for it in res["bear_case"]:
        eid = f"[{it['id']}] " if it.get("id") else ""
        L.append(f"- {eid}`[{it['tag']}]` {it['point']} *（來源：{it['cite']}）*")
    L += ["", "## 四、事前驗屍（Pre-Mortem：1 年後若不如預期，最可能怎麼發生？）"]
    for pm in res["pre_mortem"]:
        L.append(f"- {pm}")
    L += ["", "## 五、建議寫入論點時光機之 3 條量化證偽線（Kill Switches）"]
    for ks in res["suggested_kill_switches"]:
        L.append(f"- **{ks['label']}**（現況：{na(ks.get('current'), ks.get('unit', ''))}）")
    L += ["", f"※ {DISCLAIMER}"]
    return "\n".join(L)


def format_h2h_markdown(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"無法產生雙股對決：{res.get('error', '未知錯誤')}"
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    a, b = res["stock_a"], res["stock_b"]
    L = [
        f"# UAnalyze 5.0 雙股二選一 PK 辯論｜{a['code']} {a['name']} vs {b['code']} {b['name']}",
        "",
        f"> **核心取捨總結**：{res['tradeoff_summary']}",
        "",
        f"| 比較維度 | {a['code']} {a['name']} | {b['code']} {b['name']} | 領先方 |",
        "| :--- | ---: | ---: | :--- |",
    ]
    for row in res["scoreboard"]:
        u = row["unit"]
        L.append(f"| {row['dimension']} | {na(row['a_val'], u)} | {na(row['b_val'], u)} | **{row['winner']}** |")
    L += [
        "",
        "## 雙方各自的唯一關鍵勝負手（The Crux）",
        f"- **{a['code']} {a['name']}**（{a['business_model']}，現價 {na(a['price'])} / PE {na(a['pe'])}）：{a['the_crux']}",
        f"- **{b['code']} {b['name']}**（{b['business_model']}，現價 {na(b['price'])} / PE {na(b['pe'])}）：{b['the_crux']}",
        "",
        f"※ {DISCLAIMER}",
    ]
    return "\n".join(L)


def format_devils_advocate_markdown(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"無法執行反詰：{res.get('error', '未知錯誤')}"
    L = [
        f"# UAnalyze 5.0 蘇格拉底反詰（Devil's Advocate）｜{res['code']} {res['name']}",
        "",
        f"> **你的初始立場（{res['user_stance']}）**：{res['user_thesis']}",
        f"> {res['protocol_note']}",
        "",
        "## 一、先看對立面硬數據反證（挑戰你的核心假設）",
    ]
    for it in res["counter_evidence_first"]:
        L.append(f"- `[{it['tag']}]` {it['point']} *（來源：{it['cite']}）*")
    L += ["", "## 二、直擊盲點的 3 個蘇格拉底反問"]
    for i, q in enumerate(res["socratic_questions"], 1):
        L.append(f"{i}. {q}")
    L += ["", "## 三、客觀並列：支持你觀點的硬數據證據"]
    for it in res["supporting_evidence"]:
        L.append(f"- `[{it['tag']}]` {it['point']} *（來源：{it['cite']}）*")
    L += ["", "## 四、收斂為唯一關鍵勝負手（The Crux）", f"- {res['the_crux']}", "", f"※ {DISCLAIMER}"]
    return "\n".join(L)


def format_ledger_markdown(audit_res: dict[str, Any]) -> str:
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    L = [
        f"# UAnalyze 5.0 研究論點時光機（Thesis Ledger｜更新於 {audit_res['audited_at']}）",
        "",
        f"- 總論點數：**{audit_res['total']}** ｜ 假設強化：**{audit_res['strengthened_count']}** ｜ 已觸發證偽：**{audit_res['falsified_count']}**",
        "",
    ]
    if not audit_res["entries"]:
        L.append("> 目前尚未儲存任何研究論點卡；可在討論完個股後執行 `ledger add <代號> --thesis \"...\"` 或透過 MCP `uanalyze_thesis_ledger` 寫入。")
    for e in audit_res["entries"]:
        es = e.get("entry_snapshot") or {}
        cs = e.get("current_snapshot") or {}
        px_s = f"{e['price_change_pct']:+}%" if e.get("price_change_pct") is not None else "—"
        bm_code = e.get("benchmark_code") or "0050"
        ex_s = (
            f"｜相對 {bm_code} 超額 {e['excess_return_pct']:+}%（{e.get('excess_band', '')}）"
            if e.get("excess_return_pct") is not None
            else ""
        )
        L += [
            f"## [{e['verdict']}] {e['code']} {e['name']}（`#{e['id']}`｜建卡 {e['created_at']}｜{e['stance']}）",
            f"- **核心假設**：{e['thesis']}",
            f"- **建卡 vs 現況**：股價 {na(es.get('price'))} → {na(cs.get('price'))}（{px_s}{ex_s}）｜累計營收年增 {na(es.get('cum_yoy'), '%')} → {na(cs.get('cum_yoy'), '%')}｜毛利率 {na(es.get('gross_margin_q'), '%')} → {na(cs.get('gross_margin_q'), '%')}",
            "- **證偽線對帳**：",
        ]
        for ck in e.get("ks_checks") or []:
            tag = "【已觸發】" if ck["triggered"] else "【未觸發】"
            L.append(f"  - {tag} {ck['label']}（最新：{na(ck.get('current'), ck.get('unit', ''))}）")
        L.append("")
    L.append(f"※ {DISCLAIMER}")
    return "\n".join(L)


# ── 六、CLI 入口 ─────────────────────────────────────────────────────────────

def main(argv=None):
    ap = argparse.ArgumentParser(description="UAnalyze 5.0 反討好紅藍軍思辨室與研究論點時光機")
    sub = ap.add_subparsers(dest="cmd")

    p_deb = sub.add_parser("debate", help="單股買方紅藍軍對決")
    p_deb.add_argument("code")
    p_deb.add_argument("--format", choices=["markdown", "json"], default="markdown")

    p_h2h = sub.add_parser("h2h", help="雙股二選一 PK 辯論")
    p_h2h.add_argument("code_a")
    p_h2h.add_argument("code_b")
    p_h2h.add_argument("--format", choices=["markdown", "json"], default="markdown")

    p_ch = sub.add_parser("challenge", help="反討好蘇格拉底反詰（Devil's Advocate）")
    p_ch.add_argument("code")
    p_ch.add_argument("--thesis", required=True)
    p_ch.add_argument("--stance", choices=["bull", "bear"], default="bull")
    p_ch.add_argument("--format", choices=["markdown", "json"], default="markdown")

    p_led = sub.add_parser("ledger", help="免綁持股研究論點時光機（add / list / audit / delete）")
    p_led.add_argument("action", choices=["add", "list", "audit", "delete"])
    p_led.add_argument("target", nargs="?", default=None, help="add 時填代號、delete 時填論點 id")
    p_led.add_argument("--thesis", type=str, default="")
    p_led.add_argument("--stance", choices=["bull", "bear"], default="bull")
    p_led.add_argument("--notes", type=str, default="")
    p_led.add_argument("--format", choices=["markdown", "json"], default="markdown")

    p_sc = sub.add_parser("scorecard", help="因子與論點 Spearman Rank IC 計分卡")
    p_sc.add_argument("--format", choices=["markdown", "json"], default="markdown")

    a = ap.parse_args(argv)
    store = Store()
    if a.cmd == "debate":
        res = stock_debate(store, a.code)
        print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_debate_markdown(res))
    elif a.cmd == "scorecard":
        res = compute_ic_scorecard(store)
        print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_scorecard_markdown(res))
    elif a.cmd == "h2h":
        res = head_to_head_debate(store, a.code_a, a.code_b)
        print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_h2h_markdown(res))
    elif a.cmd == "challenge":
        res = devils_advocate(store, a.code, a.thesis, stance=a.stance)
        print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_devils_advocate_markdown(res))
    elif a.cmd == "ledger":
        if a.action == "add":
            res = add_thesis_entry(store, code=a.target or "", thesis=a.thesis, stance=a.stance, notes=a.notes)
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif a.action == "delete":
            res = delete_thesis_entry(a.target or "")
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            res = audit_thesis_ledger(store)
            print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_ledger_markdown(res))
    else:
        ap.print_help()


if __name__ == "__main__":
    sys.exit(main())
