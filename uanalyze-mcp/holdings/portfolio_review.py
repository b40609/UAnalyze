"""組合層級 6 構面診斷、四桶行動分診、換股決策框架與 30 天紀律追蹤卡。

設計原則：
1. 不只看本益比與資料完整性：每檔以 6 大獨立構面評核——
   (1) 獲利品質與現金流（EPS、本業純度、季毛利率趨勢、自由現金流轉化率）
   (2) 成長動能與領先指標（月營收年增、跑贏同業、合約負債季增、存貨循環、法人預估成長）
   (3) 估值與安全邊際（反推 DCF、PEG、5 年 PE/PB 百分位、同業 PE、殖利率下檔保護）
   (4) 趨勢與波動風險（年線/季線/月線、52 週回撤、RSI、60 日年化波動、日均成交額流動性）
   (5) 籌碼結構與主力（外資 5/20 日與連買賣、投信 5 日、400 張大戶、分點 20 日集中度、融資/借券異常）
   (6) 資訊透明度（市場別、財報與預估鮮度，單獨控管盲區倉位，不跟基本面好壞混談）
2. 所有分桶與同業公開標竿對照皆採 100% 本機 market.db 公開數據與透明規則，嚴禁買賣推介禁語。
"""
from __future__ import annotations

import json
import math
import statistics
from pathlib import Path
from typing import Any

from .portfolio import PRIVATE
from .store import Store

THESIS_PATH = PRIVATE / "thesis.json"

PILLAR_META = [
    ("quality", "獲利品質"),
    ("growth", "成長領先"),
    ("valuation", "估值安全"),
    ("trend", "趨勢波動"),
    ("chips", "籌碼主力"),
    ("visibility", "資訊透明"),
]

BUCKET_META = [
    ("review", "第一優先：基本面與風險檢視", "high",
     "基本面品質或領先指標亮警訊、或多構面同步轉弱，建議優先核對原買進假設是否仍成立"),
    ("watch", "第二優先：設條件緊盯觀察", "warn",
     "基本面尚未破局，但趨勢、籌碼或存貨出現警戒，可依下方轉強與警戒線持續追蹤"),
    ("core", "核心穩健：定期財報追蹤", "good",
     "多構面體質穩健且無基本面證偽觸發，按季檢視財報與營收即可"),
    ("blind", "資訊盲區：公開資料不足", "neutral",
     "興櫃或公開籌碼財報嚴重不足，量化模型看不到全貌，需獨立追蹤公司一手營運進度"),
]


def _mv(m: dict | None, k: str):
    x = (m or {}).get(k)
    return x.get("v") if isinstance(x, dict) else None


def _price_risk_stats(m: dict | None) -> tuple[float | None, float | None]:
    """從 m['ohlc']（[date, o, h, l, c] 或從 prices 表）算 60 日年化波動率(%)。"""
    ohlc = (m or {}).get("ohlc") or []
    closes = [x[4] for x in ohlc[-61:] if len(x) >= 5 and x[4] and x[4] > 0]
    if len(closes) < 20:
        return None, None
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    if len(rets) < 10:
        return None, None
    vol60 = round(statistics.stdev(rets) * math.sqrt(252) * 100, 1)
    peak = max(closes)
    dd60 = round((closes[-1] / peak - 1) * 100, 1) if peak > 0 else None
    return vol60, dd60


def _avg_turnover_million(store: Store | None, code: str | None) -> float | None:
    """近 20 日日均成交金額（百萬元），優先讀統一價格底座供非持股標竿亦能評估流動性。"""
    if not store or not code:
        return None
    px = store.unified_prices(code, 20)
    def _ok_num(x: Any) -> bool:
        return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)

    vals = [
        r["close"] * r["volume"] / 1e3
        for r in px
        if _ok_num(r.get("close")) and r["close"] > 0 and _ok_num(r.get("volume")) and r["volume"] >= 0
    ]
    # volume 單位為張（1000 股），close * volume * 1000 / 1e6 = close * volume / 1e3 百萬元
    return round(sum(vals) / len(vals), 1) if len(vals) >= 5 else None


def _gross_margin_delta(store: Store | None, code: str | None) -> tuple[float | None, float | None]:
    """從 fin 季財報算最新單季毛利率(%)與同比變化(百分點)。"""
    if not store or not code:
        return None, None
    rows = store.series("fin", code, 8)
    if not rows:
        return None, None
    gms = []
    for r in rows:
        rev, cogs = r.get("revenue"), r.get("cogs")
        if rev and rev > 0 and cogs is not None:
            gms.append((r["date"], round((rev - cogs) / rev * 100, 1)))
    if not gms:
        return None, None
    latest_gm = gms[-1][1]
    yoy_delta = round(latest_gm - gms[-5][1], 1) if len(gms) >= 5 else None
    return latest_gm, yoy_delta


def _status_from_score(pos: int, neg: int, has_data: bool) -> str:
    if not has_data:
        return "na"
    if neg >= 2 or (neg >= 1 and pos == 0):
        return "warn"
    if pos >= 2 and neg == 0:
        return "good"
    if pos >= 1 and neg == 0:
        return "good"
    if neg > pos:
        return "warn"
    return "neutral"


def score_six_pillars(row: dict, store: Store | None = None) -> dict[str, Any]:
    """對單檔持股計算 6 大獨立構面評核與波動／流動性數據。"""
    m = row.get("m") or {}
    c = row.get("card") or {}
    code = row.get("code")
    market = row.get("market")
    ly = c.get("lynch") or {}
    cls = ly.get("class") or "無法判斷"
    fin = c.get("fin") or {}
    fcf = fin.get("fcf") or {}
    cyc = fin.get("cycle") or {}
    dcf = c.get("dcf") or {}
    pe_pos = c.get("pe_pos") or {}
    pb_pos = c.get("pb_pos") or {}
    fwd = c.get("forward") or {}
    ib = c.get("industry_bench") or {}
    rev = c.get("revenue") or m.get("revenue") or {}
    unc = c.get("uncertainty") or {}

    vol60, dd60 = _price_risk_stats(m)
    avg_val20_m = _avg_turnover_million(store, code)
    gm_now, gm_yoy = _gross_margin_delta(store, code)

    # ── 1. 獲利品質與現金流（Quality） ──
    q_pos, q_neg, q_notes = 0, 0, []
    ttm = c.get("ttm_eps")
    if ttm is not None:
        if ttm > 0:
            q_pos += 1
            q_notes.append(f"近四季 EPS {ttm:.2f} 元")
        else:
            q_neg += 2
            q_notes.append(f"近四季虧損（EPS {ttm:.2f}）")
    cc = c.get("core_check") or {}
    if cc.get("flag") or cc.get("warn"):
        q_neg += 1
        pct_s = f"（業外佔 {cc['non_op_pct']}%）" if cc.get("non_op_pct") is not None else ""
        q_notes.append(f"業外佔比較高{pct_s}")
    elif cc.get("eps") is not None:
        q_pos += 1
    if fcf.get("fcf") is not None:
        conv = fcf.get("conversion")
        if fcf["fcf"] > 0:
            q_pos += 1
            q_notes.append(f"近四季 FCF 轉化率 {conv}%" if conv is not None else "自由現金流為正")
        else:
            q_neg += 1
            q_notes.append(f"近四季 FCF 為負（{fcf['fcf'] / 1e5:.1f} 億）")
    if gm_now is not None:
        if gm_yoy is not None and gm_yoy <= -3.0:
            q_neg += 1
            q_notes.append(f"毛利率 {gm_now}%（年減 {abs(gm_yoy):.1f} 點）")
        elif gm_yoy is not None and gm_yoy >= 2.0:
            q_pos += 1
            q_notes.append(f"毛利率 {gm_now}%（年增 +{gm_yoy:.1f} 點）")
        else:
            q_notes.append(f"單季毛利率 {gm_now}%")
    q_st = _status_from_score(q_pos, q_neg, bool(q_notes))

    # ── 2. 成長動能與領先指標（Growth & Leading） ──
    g_pos, g_neg, g_notes = 0, 0, []
    cum_yoy = rev.get("cum_yoy")
    ind_med = ib.get("cum_yoy_median")
    if cum_yoy is not None:
        if cum_yoy > 0:
            g_pos += 1
            if ind_med is not None and cum_yoy >= ind_med:
                g_pos += 1
                g_notes.append(f"累計營收 {cum_yoy:+.1f}%（勝同業中位 {ind_med:+.1f}%）")
            else:
                g_notes.append(f"累計營收 {cum_yoy:+.1f}%")
        else:
            g_neg += 1
            g_notes.append(f"累計營收衰退 {cum_yoy:+.1f}%")
    cl_qoq = fin.get("cl_qoq")
    if cl_qoq is not None:
        if cl_qoq >= 10:
            g_pos += 1
            g_notes.append(f"合約負債季增 +{cl_qoq:.1f}%")
        elif cl_qoq <= -15:
            # 累計營收仍大幅成長（>= 15%）時，預收款下降常屬訂單順利出貨認列，改記中性觀察而非一刀切紅燈
            if cum_yoy is not None and cum_yoy >= 15:
                g_notes.append(f"合約負債季減 {cl_qoq:.1f}%（營收高增，留意是否為出貨認列）")
            else:
                g_neg += 2
                g_notes.append(f"合約負債季減 {cl_qoq:.1f}%（預收轉弱）")
    cyc_stage = cyc.get("stage") or ""
    if "警戒" in cyc_stage:
        g_neg += 1
        g_notes.append("存貨堆積警戒")
    elif "主動補貨" in cyc_stage or "見底" in cyc_stage:
        g_pos += 1
        g_notes.append(cyc_stage)
    cons_cagr = dcf.get("consensus_cagr")
    if cons_cagr is not None:
        if cons_cagr >= 15:
            g_pos += 1
            g_notes.append(f"法人預估年化 +{cons_cagr:.1f}%")
        elif cons_cagr < 0:
            g_neg += 1
            g_notes.append(f"法人預估衰退 {cons_cagr:.1f}%")
    g_st = _status_from_score(g_pos, g_neg, bool(g_notes))

    # ── 3. 估值與安全邊際（Valuation） ──
    v_pos, v_neg, v_notes = 0, 0, []
    implied, cons = dcf.get("implied"), dcf.get("consensus_cagr")
    if cls not in ("轉機", "景氣循環") and implied is not None and cons is not None:
        gap = cons - implied
        if gap >= 10:
            v_pos += 2
            v_notes.append(f"反推 DCF 隱含 {implied:.1f}% < 法人 {cons:.1f}%（偏低估）")
        elif gap <= -10:
            v_neg += 2
            v_notes.append(f"反推 DCF 隱含 {implied:.1f}% > 法人 {cons:.1f}%（偏高估）")
        else:
            v_notes.append(f"反推 DCF 隱含 {implied:.1f}% 約反映預估")
    peg = fwd.get("peg")
    if peg is not None:
        if peg <= 0.8:
            v_pos += 1
            v_notes.append(f"PEG {peg:.2f} 偏低")
        elif peg > 1.5:
            v_neg += 1
            v_notes.append(f"PEG {peg:.2f} 偏高")
    pe_zone = None if pe_pos.get("insufficient_history") else pe_pos.get("zone")
    span = pe_pos.get("span_label") or "可用期間"
    if pe_zone:
        if cls == "景氣循環":
            if pe_zone == "歷史下緣":
                v_neg += 1
                v_notes.append(f"循環股 PE 在歷史下緣（第 {pe_pos['pct']} 百分位，提防高峰）")
            elif pe_zone == "歷史上緣":
                v_pos += 1
                v_notes.append("循環股 PE 在歷史上緣（谷底區）")
            else:
                v_notes.append(f"PE {span}第 {pe_pos['pct']} 百分位")
        elif cls != "轉機":
            if pe_zone == "歷史下緣":
                v_pos += 1
                v_notes.append(f"PE 在{span}低檔（第 {pe_pos['pct']} 百分位）")
            elif pe_zone == "歷史上緣":
                v_neg += 1
                v_notes.append(f"PE 在{span}高檔（第 {pe_pos['pct']} 百分位）")
            else:
                v_notes.append(f"PE {span}第 {pe_pos['pct']} 百分位")
    if not pb_pos.get("insufficient_history") and pb_pos.get("zone") == "歷史下緣" and cls != "轉機":
        v_pos += 1
        v_notes.append(f"PB {pb_pos['pb']:.2f} 倍處{pb_pos.get('span_label') or '可用期間'}低檔")
    yld = _mv(m, "yield")
    if yld is not None and yld >= 4.0:
        v_pos += 1
        v_notes.append(f"殖利率 {yld:.1f}% 具下檔保護")
    v_st = _status_from_score(v_pos, v_neg, bool(v_notes))
    # 獲利品質偏弱（如虧損或負 FCF）且為景氣循環／轉機股時，不因「高 PE 代表谷底」而把估值安全標為強
    if q_st == "warn" and cls in ("景氣循環", "轉機") and v_st == "good":
        v_st = "neutral"

    # ── 4. 趨勢與風險波動（Trend & Risk） ──
    t_pos, t_neg, t_notes = 0, 0, []
    vs240 = _mv(m, "vs_ma240")
    vs60 = _mv(m, "vs_ma60")
    from_hi = _mv(m, "from_high52")
    if vs240 is not None:
        if vs240 >= 0:
            t_pos += 2
            t_notes.append(f"站上年線（+{vs240:.1f}%）")
        else:
            t_neg += 2
            t_notes.append(f"年線之下（{vs240:.1f}%）")
    elif vs60 is not None:
        if vs60 >= 0:
            t_pos += 1
            t_notes.append(f"站上季線（+{vs60:.1f}%）")
        else:
            t_neg += 1
            t_notes.append(f"季線之下（{vs60:.1f}%）")
    if m.get("ma20_break") and m.get("ma20_slope_down"):
        t_neg += 1
        t_notes.append("剛破下彎月線")
    if from_hi is not None and from_hi <= -30:
        t_neg += 1
        t_notes.append(f"距 52 週高點回撤 {from_hi:.1f}%")
    if vol60 is not None and vol60 >= 55:
        t_neg += 1
        t_notes.append(f"60 日年化波動 {vol60:.0f}% 偏高")
    if avg_val20_m is not None and avg_val20_m < 30:
        t_neg += 1
        t_notes.append(f"日均成交 {avg_val20_m:.1f} 百萬偏低")
    t_st = _status_from_score(t_pos, t_neg, bool(t_notes))

    # ── 5. 籌碼結構與主力（Chips & Smart Money） ──
    ch_pos, ch_neg, ch_notes = 0, 0, []
    f20 = _mv(m, "foreign_20d")
    t5 = _mv(m, "trust_5d")
    c20 = _mv(m, "conc_20d")
    m5 = _mv(m, "margin_5d_pct")
    big_chg = _mv(m, "big400_wchg")
    if f20 is not None:
        if f20 > 0:
            ch_pos += 1
            ch_notes.append(f"外資 20 日買超 {f20:+,.0f} 張")
        elif f20 < 0:
            ch_neg += 1
            ch_notes.append(f"外資 20 日賣超 {f20:+,.0f} 張")
    if t5 is not None and abs(t5) >= 100:
        if t5 > 0:
            ch_pos += 1
            ch_notes.append(f"投信 5 日買超 {t5:+,.0f} 張")
        else:
            ch_neg += 1
            ch_notes.append(f"投信 5 日賣超 {t5:+,.0f} 張")
    if c20 is not None:
        if c20 > 1.0:
            ch_pos += 1
            ch_notes.append(f"主力 20 日集中 +{c20:.1f}%")
        elif c20 < -1.0:
            ch_neg += 1
            ch_notes.append(f"主力 20 日發散 {c20:.1f}%")
    if m5 is not None and m5 >= 20:
        ch_neg += 2
        ch_notes.append(f"融資 5 日暴增 +{m5:.1f}%")
    if big_chg is not None and big_chg <= -1.0:
        ch_neg += 1
        ch_notes.append(f"400 張大戶單週減 {abs(big_chg):.2f} 點")
    ch_st = _status_from_score(ch_pos, ch_neg, bool(ch_notes))

    # ── 6. 資訊透明度（Visibility，單獨控管盲區，不混淆基本面） ──
    vis_level = unc.get("level") or ("極高" if market == "esb" else "中")
    vis_notes = []
    if market == "esb":
        vis_st = "warn"
        vis_notes.append("興櫃無公開法人籌碼、融資與完整日 K")
    else:
        est_age = _mv(m, "est_age")
        has_fin = bool(fin)
        if vis_level == "低":
            vis_st = "good"
            vis_notes.append("財報、籌碼與法人預估齊全")
        elif vis_level == "中":
            vis_st = "good" if has_fin else "neutral"
            vis_notes.append("主要公開資料齊全" + ("" if est_age is None else f"（預估 {est_age} 天前）"))
        elif vis_level == "高":
            vis_st = "neutral"
            vis_notes.append("部分預估過舊或分類波動較高")
        else:
            vis_st = "warn"
            vis_notes.append("、".join((unc.get("reasons") or ["資料完整度偏低"])[:2]))

    pillars = {
        "quality": {"status": q_st, "note": "；".join(q_notes[:2]) or "無季財報資料"},
        "growth": {"status": g_st, "note": "；".join(g_notes[:2]) or "無營收或成長資料"},
        "valuation": {"status": v_st, "note": "；".join(v_notes[:2]) or "無法以估值模型衡量"},
        "trend": {"status": t_st, "note": "；".join(t_notes[:2]) or "無完整日 K 趨勢資料"},
        "chips": {"status": ch_st, "note": "；".join(ch_notes[:2]) or "無公開法人籌碼資料"},
        "visibility": {"status": vis_st, "note": "；".join(vis_notes[:2]) or "一般"},
    }
    return {
        "pillars": pillars,
        "vol60": vol60,
        "dd60": dd60,
        "avg_val20_m": avg_val20_m,
        "gm_now": gm_now,
        "gm_yoy": gm_yoy,
    }


def triage_row(row: dict, scored: dict) -> tuple[str, str, list[str]]:
    """綜合 6 構面＋證偽條件，透明分流為 review / watch / core / blind。"""
    p = scored["pillars"]
    market = row.get("market")
    c = row.get("card") or {}
    ks_hits = [k for k in (c.get("kill_switches") or []) if k.get("hit")]
    ks_names = [k["name"] for k in ks_hits]
    # 區分「基本面證偽」與「技術／籌碼／庫存警戒」；若合約負債季減但累計營收仍 >= 15% 不列入強制紅燈
    cum_yoy_val = (c.get("revenue") or (row.get("m") or {}).get("revenue") or {}).get("cum_yoy")
    fundamental_ks = []
    for k in ks_names:
        if "在手訂單" in k and cum_yoy_val is not None and cum_yoy_val >= 15:
            continue
        if any(w in k for w in ("轉盈", "現金流", "營收", "在手訂單", "獲利")):
            fundamental_ks.append(k)

    core_five = [p[k]["status"] for k in ("quality", "growth", "valuation", "trend", "chips")]
    known_cnt = sum(1 for s in core_five if s != "na")
    warn_cnt = sum(1 for s in core_five if s == "warn")
    good_cnt = sum(1 for s in core_five if s == "good")
    warn_labels = [lbl for key, lbl in PILLAR_META if p[key]["status"] == "warn"]

    # ⚪ 資訊盲區：興櫃或有效核心構面 <= 2（模型資訊過少，不硬判好壞）
    if market == "esb" or known_cnt <= 2:
        reason = "興櫃股缺乏公開法人、籌碼與完整日 K，無法量化檢驗" if market == "esb" else "公開財報與行情資料不足，模型無法完整覆蓋"
        return "blind", reason, warn_labels

    # 🔴 第一優先（減碼／汰弱評估）：基本面品質轉弱、基本面證偽觸發、或至少 3 個核心構面同步轉弱且沒有成長/品質雙支撐
    if p["quality"]["status"] == "warn" or fundamental_ks or (warn_cnt >= 3 and p["growth"]["status"] == "warn") or (
        warn_cnt >= 3 and p["visibility"]["status"] == "warn"
    ):
        parts = []
        if fundamental_ks:
            parts.append("觸發「" + "、".join(fundamental_ks) + "」")
        if p["quality"]["status"] == "warn":
            parts.append(f"獲利品質偏弱（{p['quality']['note']}）")
        if p["growth"]["status"] == "warn":
            parts.append(f"成長領先轉弱（{p['growth']['note']}）")
        if not parts:
            parts.append(f"{warn_cnt} 個構面同步偏弱（{'、'.join(warn_labels[:3])}）")
        return "review", "；".join(parts[:2]), warn_labels

    # 🟢 核心穩健：獲利／成長／估值皆未偏弱、無任何證偽觸發、至少 2 構面良好，且（趨勢與籌碼皆非弱，或僅無年線新股波動偏高但籌碼未偏弱）
    vs240 = _mv(row.get("m"), "vs_ma240")
    only_new_vol = (warn_cnt == 1 and p["trend"]["status"] == "warn" and vs240 is None and p["chips"]["status"] != "warn")
    if (warn_cnt == 0 or only_new_vol) and not ks_names and good_cnt >= 2 and p["quality"]["status"] != "warn" and p["growth"]["status"] != "warn":
        good_labels = [lbl for key, lbl in PILLAR_META[:5] if p[key]["status"] == "good"]
        extra = "（上市未滿一年無年線，波動較大）" if only_new_vol else ""
        return "core", f"{'、'.join(good_labels[:3])}表現穩健且無證偽觸發{extra}", warn_labels

    # 🟡 第二優先（設條件緊盯觀察）：基本面未破局，但趨勢／籌碼／庫存／估值有警戒
    parts = []
    if p["quality"]["status"] == "good" or p["growth"]["status"] == "good" or p["valuation"]["status"] == "good":
        strong = [lbl for k, lbl in (("quality", "獲利"), ("growth", "成長"), ("valuation", "估值")) if p[k]["status"] == "good"]
        parts.append(f"{'與'.join(strong)}尚穩")
    if ks_names:
        parts.append("觸發「" + "、".join(ks_names[:2]) + "」")
    elif warn_labels:
        parts.append("留意" + "、".join(warn_labels[:2]) + "偏弱")
    else:
        parts.append("各構面中性，持續追蹤關鍵財報與均線")
    return "watch", "，但".join(parts) if len(parts) == 2 else "；".join(parts), warn_labels


def build_if_then(row: dict, scored: dict, bucket: str) -> tuple[str, str]:
    """依各構面現況產出未來 30 天具體「續抱／轉強線（If）」與「警戒／減碼線（If）」。"""
    p = scored["pillars"]
    m = row.get("m") or {}
    c = row.get("card") or {}
    cls = (c.get("lynch") or {}).get("class") or ""
    fin = c.get("fin") or {}
    cyc_stage = (fin.get("cycle") or {}).get("stage") or ""

    if bucket == "blind":
        return (
            "若公司月營收與產業進度符合預期，原本看好的理由仍成立",
            "若月營收連續轉負或基本面進度明顯落後，原本看好的理由轉弱",
        )

    keep_conds, warn_conds = [], []
    if p["trend"]["status"] == "warn" and _mv(m, "ma240") is not None:
        ma240 = _mv(m, "ma240")
        keep_conds.append(f"股價站回年線（約 {ma240:.1f} 元）或外資轉連買")
    elif p["trend"]["status"] == "good" and _mv(m, "ma240") is not None:
        warn_conds.append(f"跌破年線（{ _mv(m, 'ma240'):.1f} 元）且伴隨法人連賣")

    if p["quality"]["status"] == "warn":
        keep_conds.append("下季單季 EPS 轉正且自由現金流由負轉正")
        warn_conds.append("下季財報獲利或自由現金流仍未見起色")
    if fin.get("cl_qoq") is not None and fin["cl_qoq"] <= -15:
        keep_conds.append("下季合約負債止跌回升、確認在手訂單未流失")
        warn_conds.append("下季合約負債續減且月營收年增轉弱")
    if "警戒" in cyc_stage:
        keep_conds.append("下季存銷比回落且月營收維持年增")
        warn_conds.append("下季存銷比持續墊高且毛利率下滑")
    if p["chips"]["status"] == "warn":
        if _mv(m, "margin_5d_pct") is not None and _mv(m, "margin_5d_pct") >= 20:
            warn_conds.append("融資續增而股價跌破月線")
        else:
            warn_conds.append("外資與主力持續撤出、股價再創波段新低")
    pe = c.get("pe_pos") or {}
    if cls == "景氣循環" and not pe.get("insufficient_history") and pe.get("zone") == "歷史下緣":
        warn_conds.append("營收年增由正轉負（循環高峰反轉訊號）")

    if not keep_conds:
        keep_conds.append("累計營收維持年增且守穩關鍵均線")
    if not warn_conds:
        warn_conds.append("累計月營收年增轉負，或觸發任一基本面證偽條件")
    return "；".join(keep_conds[:2]), "；".join(warn_conds[:2])


def find_peer_benchmarks(store: Store | None, industry: str | None, exclude_codes: set[str],
                         limit: int = 3) -> list[dict]:
    """用本機 market.db 全市場 4 張公開表（revenue/per/insti/margin）篩同產業多維度公開標竿。"""
    if not store or not industry:
        return []
    rev_date = store.latest_date("revenue")
    per_date = store.latest_date("per")
    if not rev_date or not per_date:
        return []

    rev_rows = [
        dict(r) for r in store.db.execute(
            "SELECT code, yoy, cum_yoy FROM revenue WHERE date=? AND industry=?",
            (rev_date, industry),
        )
    ]
    if len(rev_rows) < 4:
        return []
    cyoys = [r["cum_yoy"] for r in rev_rows if r["cum_yoy"] is not None]
    ind_cyoy_med = statistics.median(cyoys) if cyoys else 0.0

    codes = [r["code"] for r in rev_rows]
    ph = ",".join("?" * len(codes))
    per_map = {
        r["code"]: dict(r) for r in store.db.execute(
            f"SELECT code, pe, pb, yield FROM per WHERE date=? AND code IN ({ph})",
            [per_date, *codes],
        )
    }
    pes = [x["pe"] for x in per_map.values() if x["pe"] is not None and 0 < x["pe"] < 200]
    ind_pe_med = statistics.median(pes) if len(pes) >= 3 else 25.0

    # 全市場近 20 日外資／近 5 日投信累計
    insti_dates = [r[0] for r in store.db.execute("SELECT DISTINCT date FROM insti ORDER BY date DESC LIMIT 20")]
    f20_map: dict[str, float] = {}
    t5_map: dict[str, float] = {}
    if insti_dates:
        d20 = insti_dates[-1]
        d5 = insti_dates[min(4, len(insti_dates) - 1)]
        for r in store.db.execute(
            f"SELECT code, SUM(foreign_net) f20 FROM insti WHERE date>=? AND code IN ({ph}) GROUP BY code",
            [d20, *codes],
        ):
            f20_map[r["code"]] = r["f20"] or 0.0
        for r in store.db.execute(
            f"SELECT code, SUM(trust) t5 FROM insti WHERE date>=? AND code IN ({ph}) GROUP BY code",
            [d5, *codes],
        ):
            t5_map[r["code"]] = r["t5"] or 0.0

    # 全市場融資 5 日變化
    m_dates = [r[0] for r in store.db.execute("SELECT DISTINCT date FROM margin ORDER BY date DESC LIMIT 6")]
    m5_map: dict[str, float] = {}
    if len(m_dates) >= 2:
        d_new, d_old = m_dates[0], m_dates[-1]
        m_new = {r["code"]: r["margin"] for r in store.db.execute(
            f"SELECT code, margin FROM margin WHERE date=? AND code IN ({ph})", [d_new, *codes])}
        m_old = {r["code"]: r["margin"] for r in store.db.execute(
            f"SELECT code, margin FROM margin WHERE date=? AND code IN ({ph})", [d_old, *codes])}
        for c, v_new in m_new.items():
            v_old = m_old.get(c)
            if v_new is not None and v_old and v_old >= 100:
                m5_map[c] = round((v_new - v_old) / v_old * 100, 1)

    name_map = {
        r["code"]: r["name"] for r in store.db.execute(
            f"SELECT code, name FROM names WHERE code IN ({ph})", codes
        )
    }

    cands = []
    pe_cap = max(25.0, ind_pe_med * 1.25)
    for r in rev_rows:
        code = r["code"]
        if code in exclude_codes or len(code) != 4 or not code.isdigit():
            continue
        pm = per_map.get(code)
        if not pm:
            continue
        pe, pb, yld = pm.get("pe"), pm.get("pb"), pm.get("yield")
        cyoy = r.get("cum_yoy")
        if cyoy is None or cyoy <= 0 or pe is None or not (6 <= pe <= pe_cap):
            continue
        f20 = f20_map.get(code)
        t5 = t5_map.get(code)
        m5 = m5_map.get(code)
        if m5 is not None and m5 >= 20:  # 排除融資暴增
            continue
        # 多維度亮點計數（成長 + 估值 + 防禦 + 籌碼，不靠單一 PE）
        pts = 0
        tags = []
        if cyoy >= max(10.0, ind_cyoy_med):
            pts += 2
            tags.append(f"營收 {cyoy:+.1f}% 勝同業")
        else:
            pts += 1
        if pe <= ind_pe_med:
            pts += 1
            tags.append(f"PE {pe:.1f} 低於同業中位")
        if yld is not None and yld >= 3.0:
            pts += 1
            tags.append(f"殖利率 {yld:.1f}%")
        if f20 is not None and f20 > 100:
            pts += 2
            tags.append(f"外資 20 日買超 {f20:+,.0f} 張")
        if t5 is not None and t5 > 50:
            pts += 1
            tags.append(f"投信 5 日買超 {t5:+,.0f} 張")
        if pts < 3:
            continue
        cands.append({
            "code": code,
            "name": name_map.get(code, code),
            "industry": industry,
            "cum_yoy": round(cyoy, 1),
            "yoy": round(r["yoy"], 1) if r.get("yoy") is not None else None,
            "pe": round(pe, 1),
            "pb": round(pb, 2) if pb is not None else None,
            "yield": round(yld, 2) if yld is not None else None,
            "foreign_20d": round(f20) if f20 is not None else None,
            "trust_5d": round(t5) if t5 is not None else None,
            "margin_5d_pct": m5,
            "tags": tags[:3],
            "_score": (pts, 1 if (f20 or 0) > 0 else 0, min(cyoy, 100.0), (yld or 0.0)),
        })

    cands.sort(key=lambda x: x["_score"], reverse=True)
    out = []
    for x in cands[:limit]:
        x.pop("_score", None)
        out.append(x)
    return out


def load_thesis(path: Path = THESIS_PATH) -> dict[str, dict]:
    """讀取本機選填的原始買進理由活備忘錄（private/thesis.json，gitignore）。"""
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 20:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 1e-12 or syy <= 1e-12:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return max(-1.0, min(1.0, sxy / math.sqrt(sxx * syy)))


def compute_correlation_xray(rows: list[dict], store: Store | None, max_days: int = 500) -> dict:
    """2026 新一代組合 X 光：用本機真實日 K 算跨持股相關矩陣、下跌日共同回撤與有效獨立押注數（ENB）。"""
    if not store:
        return {}
    # 收集每個有足夠日 K 的上市櫃持股
    px_map: dict[str, dict[str, float]] = {}
    meta: list[dict] = []
    for r in rows:
        code = r.get("code")
        if not code or r.get("market") == "esb":
            continue
        series = store.adjusted_prices(code, max_days)
        dmap = {p["date"]: (p["adj_close"] if p.get("adj_close") is not None else p["close"]) for p in series if p.get("close") and p["close"] > 0}
        if len(dmap) >= 45:
            px_map[code] = dmap
            meta.append({"code": code, "name": r["name"], "weight": float(r.get("weight") or 0.0)})
    n = len(meta)
    if n < 2:
        return {}

    # 計算每日報酬字典 {code: {date: ret}}
    ret_map: dict[str, dict[str, float]] = {}
    all_dates_set: set[str] = set()
    for m in meta:
        code = m["code"]
        ds = sorted(px_map[code].keys())
        rm: dict[str, float] = {}
        for i in range(1, len(ds)):
            p0, p1 = px_map[code][ds[i - 1]], px_map[code][ds[i]]
            if p0 > 0:
                rm[ds[i]] = (p1 / p0) - 1.0
        ret_map[code] = rm
        all_dates_set.update(rm.keys())

    # 找出組合共同最差 20% 下跌日（至少半數持股有交易的日子）
    all_dates = sorted(all_dates_set)
    mkt_rets: list[tuple[str, float]] = []
    min_cov = max(2, n // 2)
    for d in all_dates:
        rs = [ret_map[m["code"]][d] for m in meta if d in ret_map[m["code"]]]
        if len(rs) >= min_cov:
            mkt_rets.append((d, sum(rs) / len(rs)))
    mkt_rets.sort(key=lambda x: x[1])
    tail_n = max(20, int(len(mkt_rets) * 0.2)) if mkt_rets else 0
    tail_dates = {d for d, _ in mkt_rets[:tail_n]}

    # 建立對稱相關矩陣與配對分析
    matrix = [[1.0 if i == j else None for j in range(n)] for i in range(n)]
    pair_corrs: list[float] = []
    pairs_detail: list[dict] = []
    for i in range(n):
        ci, ni = meta[i]["code"], meta[i]["name"]
        ri = ret_map[ci]
        for j in range(i + 1, n):
            cj, nj = meta[j]["code"], meta[j]["name"]
            rj = ret_map[cj]
            common = sorted(ri.keys() & rj.keys())
            if len(common) < 40:
                continue
            xs = [ri[d] for d in common]
            ys = [rj[d] for d in common]
            rho = _pearson(xs, ys)
            if rho is None:
                continue
            rho_r = round(rho, 2)
            matrix[i][j] = matrix[j][i] = rho_r
            pair_corrs.append(rho)
            # 下跌日共同回撤（Tail Co-Movement）
            t_common = [d for d in common if d in tail_dates]
            tail_rho = None
            codrop_pct = None
            if len(t_common) >= 15:
                tx = [ri[d] for d in t_common]
                ty = [rj[d] for d in t_common]
                tr = _pearson(tx, ty)
                tail_rho = round(tr, 2) if tr is not None else None
                both_down = sum(1 for a, b in zip(tx, ty) if a < 0 and b < 0)
                codrop_pct = round(both_down / len(t_common) * 100, 0)
            pairs_detail.append({
                "a_code": ci, "a_name": ni, "b_code": cj, "b_name": nj,
                "corr": rho_r, "tail_corr": tail_rho, "codrop_pct": codrop_pct,
                "days": len(common),
            })

    if not pair_corrs:
        return {}

    avg_corr = round(sum(pair_corrs) / len(pair_corrs), 2)
    # 有效獨立押注數（ENB）：等權近似 + 實際權重版 1 / (w^T Corr w)
    enb_eq = round(n / max(1.0, 1.0 + (n - 1) * max(0.0, avg_corr)), 2)
    w_sum = sum(m["weight"] for m in meta)
    ws = [m["weight"] / w_sum if w_sum > 0 else 1.0 / n for m in meta]
    quad = 0.0
    for i in range(n):
        for j in range(n):
            c_ij = matrix[i][j] if matrix[i][j] is not None else avg_corr
            quad += ws[i] * ws[j] * max(0.0, c_ij)
    enb_weighted = round(1.0 / max(1e-6, quad), 2)

    pairs_detail.sort(key=lambda x: -x["corr"])
    top_pairs = pairs_detail[:6]
    diversifiers = sorted(pairs_detail, key=lambda x: x["corr"])[:4]
    high_corr_cnt = sum(1 for x in pairs_detail if x["corr"] >= 0.5)

    # 組合 X 光結論（避免同數字重複括號，亦避免 0 組高相關卻寫「高達」的語氣矛盾）
    pair_note = f"（其中 {high_corr_cnt} 組配對相關 >= 0.50）" if high_corr_cnt > 0 else ""
    corr_adj = "偏高" if avg_corr < 0.45 else "高達"
    if enb_weighted <= 2.5 and n >= 4:
        summary = (f"表面持有 {n} 檔上市櫃股，平均相關係數{corr_adj} {avg_corr:.2f}{pair_note}，"
                   f"加權有效獨立押注僅約 {enb_weighted:.1f} 檔——大盤急跌時容易同漲同跌。")
    elif avg_corr >= 0.30:
        summary = (f"{n} 檔上市櫃持股平均相關性 {avg_corr:.2f}{pair_note}，加權有效獨立押注約 {enb_weighted:.1f} 檔，"
                   f"仍存在明顯族群共振，分散度有提升空間。")
    else:
        summary = f"{n} 檔上市櫃持股平均相關性 {avg_corr:.2f}，加權有效獨立押注約 {enb_weighted:.1f} 檔，分散度相對健康。"

    return {
        "n_stocks": n,
        "avg_corr": avg_corr,
        "enb_weighted": enb_weighted,
        "enb_equal": enb_eq,
        "high_corr_pairs": high_corr_cnt,
        "summary": summary,
        "labels": [{"code": m["code"], "name": m["name"], "weight": round(m["weight"], 1)} for m in meta],
        "matrix": matrix,
        "top_pairs": top_pairs,
        "diversifiers": diversifiers,
    }


def build_sandbox_payload(rows: list[dict], store: Store | None, items: list[dict],
                          max_days: int = 480) -> dict:
    """產出給瀏覽器「純前端即時反事實調倉沙盒（What-If Replay）」的精簡對齊收盤價序列。"""
    if not store:
        return {}
    item_by_code = {x["code"]: x for x in items if x.get("code")}
    px_map: dict[str, dict[str, float]] = {}
    chosen: list[dict] = []
    for r in rows:
        code = r.get("code")
        if not code or r.get("market") == "esb":
            continue
        series = store.adjusted_prices(code, max_days)
        dmap = {p["date"]: round(p["adj_close"] if p.get("adj_close") is not None else p["close"], 2) for p in series if p.get("close") and p["close"] > 0}
        if len(dmap) >= 40:
            px_map[code] = dmap
            it = item_by_code.get(code, {})
            chosen.append({
                "code": code,
                "name": r["name"],
                "bucket": it.get("bucket", "watch"),
                "weight": round(float(r.get("weight") or 0.0), 2),
            })
    if len(chosen) < 2:
        return {}

    # 取至少一半持股有交易的共同時間軸，保留近 480 交易日
    date_counts: dict[str, int] = {}
    for dmap in px_map.values():
        for d in dmap:
            date_counts[d] = date_counts.get(d, 0) + 1
    min_cov = max(2, (len(chosen) + 1) // 2)
    dates = sorted(d for d, cnt in date_counts.items() if cnt >= min_cov)[-max_days:]
    if len(dates) < 30:
        return {}

    # 建立前向填補後的精簡價格陣列（上市較晚者在上市前填 None，前端動態以有價持股正規化權重）
    series_out = []
    for ch in chosen:
        dmap = px_map[ch["code"]]
        arr = []
        last_p = None
        for d in dates:
            p = dmap.get(d)
            if p is not None:
                last_p = p
            arr.append(last_p)
        series_out.append({
            "code": ch["code"],
            "name": ch["name"],
            "bucket": ch["bucket"],
            "weight": ch["weight"],
            "prices": arr,
        })

    # 一鍵預設情境（不含任何買賣推介，純反事實歷史試算）
    orig = {s["code"]: s["weight"] for s in series_out}
    orig_sum = sum(orig.values()) or 100.0
    # 情境 1：把紅燈區（review）清空轉現金
    cut_review = {s["code"]: (0.0 if s["bucket"] == "review" else s["weight"]) for s in series_out}
    # 情境 2：將紅燈區權重平均轉往核心／體質最佳前 3 檔（或留半數現金）
    best_codes = [x["code"] for x in sorted(items, key=lambda x: (-x["_rank"][0], -x["_rank"][1], -x["weight"]))
                  if x.get("code") in orig and x["bucket"] != "review"][:3]
    review_w = sum(s["weight"] for s in series_out if s["bucket"] == "review")
    shift_core = dict(cut_review)
    if best_codes and review_w > 0:
        add_each = round((review_w * 0.5) / len(best_codes), 2)
        for bc in best_codes:
            shift_core[bc] = round(shift_core.get(bc, 0.0) + add_each, 2)
    # 情境 3：等權再平衡（測試去集中化效果）
    eq_w = round(orig_sum / len(series_out), 2)
    equal_wt = {s["code"]: eq_w for s in series_out}

    return {
        "dates": [d[2:] for d in dates],  # 精簡 YY-MM-DD 節省靜態頁體積
        "from": dates[0],
        "to": dates[-1],
        "covered_weight": round(orig_sum, 1),
        "series": series_out,
        "presets": [
            {"id": "orig", "label": "目前配置", "desc": "還原目前持股比重", "weights": orig},
            {"id": "cut_review", "label": "移除高波動與警示股（留現金）", "desc": "將基本面警示較多標的歸零改留現金（純歷史波動對照）", "weights": cut_review},
            {"id": "shift_core", "label": "高波動減半並分散其餘", "desc": "將警示標的減半分散至其餘持股、一半留現金（純歷史試算）", "weights": shift_core},
            {"id": "equal", "label": "全部平均分配", "desc": "所有上市櫃持股等權配置（對照集中度影響）", "weights": equal_wt},
        ],
    }


def build_portfolio_review(rows: list[dict], store: Store | None = None, *,
                           mode: str = "holdings", portfolio_meta: dict | None = None) -> dict:
    """產出整包持股的 6 構面診斷、四桶分流、共振 X 光、反事實調倉沙盒、換股框架與 30 天追蹤卡。"""
    if not rows:
        return {}

    # 僅擁有人主表（mode='holdings'）載入本機私有買進筆記，避免混入他人組合頁
    thesis_map = load_thesis() if mode == "holdings" else {}
    items = []
    for r in rows:
        scored = score_six_pillars(r, store)
        bucket, reason, warn_labels = triage_row(r, scored)
        if_keep, if_warn = build_if_then(r, scored, bucket)
        p = scored["pillars"]
        # 透明排序鍵：用於組合內強弱梯度與桶內急迫度排序（不用作黑箱分數呈現）
        b_rank = {"core": 3, "watch": 2, "blind": 1, "review": 0}[bucket]
        g_cnt = sum(1 for k, _ in PILLAR_META[:5] if p[k]["status"] == "good")
        w_cnt = sum(1 for k, _ in PILLAR_META[:5] if p[k]["status"] == "warn")
        # 解決 watch 桶擁擠：細分高急迫觀察 / 純技術籌碼逆風 / 中性追蹤
        sub_tag = None
        if bucket == "watch":
            if w_cnt >= 2 or p["growth"]["status"] == "warn" or p["valuation"]["status"] == "warn":
                sub_tag = "高急迫觀察"
            elif p["trend"]["status"] == "warn" or p["chips"]["status"] == "warn":
                sub_tag = "基本面穩·技術逆風"
            else:
                sub_tag = "中性追蹤"
        rev = (r.get("m") or {}).get("revenue") or {}
        th = thesis_map.get(r.get("code") or "") or thesis_map.get(r["name"])
        items.append({
            "code": r.get("code"),
            "name": r["name"],
            "market": r.get("market"),
            "industry": rev.get("industry") or ("興櫃" if r.get("market") == "esb" else "未分類"),
            "weight": 0.0 if r.get("weight") is None else r["weight"],
            "bucket": bucket,
            "sub_tag": sub_tag,
            "reason": reason,
            "warn_labels": warn_labels,
            "pillars": p,
            "if_keep": if_keep,
            "if_warn": if_warn,
            "thesis": th,
            "vol60": scored["vol60"],
            "dd60": scored["dd60"],
            "avg_val20_m": scored["avg_val20_m"],
            "gm_now": scored["gm_now"],
            "gm_yoy": scored["gm_yoy"],
            "pe": _mv(r.get("m"), "pe"),
            "yield": _mv(r.get("m"), "yield"),
            "cum_yoy": rev.get("cum_yoy"),
            "foreign_20d": _mv(r.get("m"), "foreign_20d"),
            "_rank": (b_rank, g_cnt - w_cnt, g_cnt, -w_cnt),
        })

    # ── 1. 六構面組合加權健康條 ──
    six_summary = []
    for key, label in PILLAR_META:
        w_good = round(sum(x["weight"] for x in items if x["pillars"][key]["status"] == "good"), 1)
        w_warn = round(sum(x["weight"] for x in items if x["pillars"][key]["status"] == "warn"), 1)
        w_neu = round(sum(x["weight"] for x in items if x["pillars"][key]["status"] == "neutral"), 1)
        w_na = round(max(0.0, 100.0 - w_good - w_warn - w_neu), 1)
        st = "warn" if w_warn >= 40 else "good" if w_good >= 50 and w_warn <= 20 else "neutral"
        six_summary.append({
            "key": key, "label": label, "status": st,
            "good_pct": w_good, "warn_pct": w_warn, "neutral_pct": w_neu, "na_pct": w_na,
        })

    # ── 2. 四桶分組與權重（桶內依急迫度與權重排序） ──
    sub_order = {"高急迫觀察": 0, "基本面穩·技術逆風": 1, "中性追蹤": 2, None: 3}
    buckets = []
    bucket_weights: dict[str, float] = {}
    for bkey, blabel, btone, bdesc in BUCKET_META:
        members = [x for x in items if x["bucket"] == bkey]
        if bkey == "watch":
            members.sort(key=lambda x: (sub_order.get(x.get("sub_tag"), 3), x["_rank"][1], -x["weight"]))
        elif bkey == "review":
            members.sort(key=lambda x: (x["_rank"][1], -x["weight"]))
        else:
            members.sort(key=lambda x: (-x["_rank"][1], -x["weight"]))
        bw = round(sum(x["weight"] for x in members), 1)
        bucket_weights[bkey] = bw
        buckets.append({
            "key": bkey, "label": blabel, "tone": btone, "desc": bdesc,
            "weight": bw, "count": len(members),
            "items": [{k: v for k, v in m.items() if k != "_rank"} for m in members],
        })

    # ── 3. 四大生命徵象與一句總評 ──
    fund_ok_pct = round(sum(
        x["weight"] for x in items
        if x["pillars"]["quality"]["status"] != "warn" and x["pillars"]["growth"]["status"] != "warn" and x["bucket"] != "blind"
    ), 1)
    mom_ok_pct = round(sum(
        x["weight"] for x in items
        if x["pillars"]["trend"]["status"] == "good" and x["pillars"]["chips"]["status"] != "warn"
    ), 1)
    blind_pct = bucket_weights["blind"]
    high_risk_pct = round(bucket_weights["review"] + bucket_weights["blind"], 1)
    ks_hit_pct = round(sum(
        (0.0 if r.get("weight") is None else r["weight"]) for r in rows
        if any(k.get("hit") for k in ((r.get("card") or {}).get("kill_switches") or []))
    ), 1)

    vital_signs = [
        {"name": "基本面穩健佔比", "value": f"{fund_ok_pct:.1f}%",
         "status": "good" if fund_ok_pct >= 60 else "warn" if fund_ok_pct < 40 else "neutral",
         "note": "獲利品質與成長領先皆未亮紅燈（不含盲區）"},
        {"name": "趨勢與籌碼順風佔比", "value": f"{mom_ok_pct:.1f}%",
         "status": "good" if mom_ok_pct >= 50 else "warn" if mom_ok_pct < 25 else "neutral",
         "note": "站穩年線且籌碼未發散的持股比重"},
        {"name": "需優先處理＋盲區佔比", "value": f"{high_risk_pct:.1f}%",
         "status": "warn" if high_risk_pct > 30 else "good" if high_risk_pct <= 20 else "neutral",
         "note": f"優先檢視 {bucket_weights['review']:.1f}% ＋ 資訊盲區 {blind_pct:.1f}%（參考上限 25%～30%）"},
        {"name": "已觸發證偽線佔比", "value": f"{ks_hit_pct:.1f}%",
         "status": "warn" if ks_hit_pct >= 50 else "neutral" if ks_hit_pct > 0 else "good",
         "note": "至少觸發 1 條原假設／警戒檢查線的倉位"},
    ]

    weakest_pillars = sorted(six_summary, key=lambda x: (-x["warn_pct"], x["good_pct"]))[:2]
    strongest_pillars = sorted(six_summary, key=lambda x: (-x["good_pct"], x["warn_pct"]))[:2]
    review_names = [x["name"] for x in items if x["bucket"] == "review"]
    core_names = [x["name"] for x in items if x["bucket"] == "core"]

    hl_parts = []
    if high_risk_pct >= 45:
        hl_parts.append(f"整體組合防禦底盤偏薄：優先檢視＋資訊盲區合計佔 {high_risk_pct:.1f}%")
    elif bucket_weights["core"] >= 50:
        hl_parts.append(f"整體組合核心穩健（{bucket_weights['core']:.1f}%），結構相對平衡")
    else:
        hl_parts.append(f"整體組合處於「觀察調整期」：核心穩健 {bucket_weights['core']:.1f}%、緊盯觀察 {bucket_weights['watch']:.1f}%")
    hl_parts.append(f"全組合最弱在「{weakest_pillars[0]['label']}」與「{weakest_pillars[1]['label']}」")
    if review_names:
        hl_parts.append(f"建議最先檢視 {'、'.join(review_names[:3])}")
    elif bucket_weights["watch"] >= 40:
        hl_parts.append("多數持股基本面尚穩但卡在趨勢／籌碼，重點盯轉強與防守線")
    headline = "；".join(hl_parts) + "。"

    # ── 4. 三層換股與調倉決策框架 ──
    # 層 1：風險預算偏離與調倉前後體質改善模擬
    target_high_cap = 25.0
    excess_high = round(max(0.0, high_risk_pct - target_high_cap), 1)
    drift_rows = [
        {"group": "🟢 核心穩健區", "now": bucket_weights["core"], "ref": ">= 50%",
         "gap": round(bucket_weights["core"] - 50.0, 1),
         "note": "多構面健康、當組合壓艙石"},
        {"group": "🟡 設條件緊盯區", "now": bucket_weights["watch"], "ref": "<= 25%",
         "gap": round(bucket_weights["watch"] - 25.0, 1),
         "note": "基本面尚穩但等趨勢／籌碼／存貨轉佳"},
        {"group": "🔴 優先檢視區", "now": bucket_weights["review"], "ref": "0%～10%",
         "gap": round(bucket_weights["review"] - 10.0, 1),
         "note": "基本面亮紅燈或三構面轉弱，列為優先檢視對象"},
        {"group": "⚪ 資訊盲區（興櫃等）", "now": bucket_weights["blind"], "ref": "<= 15%",
         "gap": round(bucket_weights["blind"] - 15.0, 1),
         "note": "缺公開籌碼與財報，資訊透明度偏低"},
    ]
    what_if = (
        f"若將超標的優先檢視＋資訊盲區從 {high_risk_pct:.1f}% 收斂至參考上限 {target_high_cap:.0f}% 以內（約釋出 {excess_high:.1f}% 倉位），"
        f"並補回基本面與趨勢兼備的核心標的，整體高風險曝險可下降 {excess_high:.1f} 個百分點。"
        if excess_high > 0 else
        f"目前優先檢視＋資訊盲區合計 {high_risk_pct:.1f}%，尚在參考風險上限（{target_high_cap:.0f}%）之內，重點放在既有持股的條件追蹤。"
    )

    # 層 2：組合角色缺口與 4 條換股濾網（依最弱構面動態客製，不再千篇一律）
    role_gaps = []
    if bucket_weights["core"] < 35:
        role_gaps.append("缺少「多構面同時過關的壓艙石核心」（目前核心穩健僅佔 %.1f%%）" % bucket_weights["core"])
    if six_summary[0]["warn_pct"] >= 25:  # quality
        role_gaps.append("獲利與自由現金流品質偏弱，新替換標的應優先要求近四季正 EPS 且 FCF 為正")
    if six_summary[3]["warn_pct"] >= 40 or six_summary[4]["warn_pct"] >= 40:  # trend / chips
        role_gaps.append("趨勢與法人籌碼普遍逆風，換股宜避開跌破年線與外資連賣標的，避免過早接刀")
    if blind_pct >= 20:
        role_gaps.append(f"資訊盲區（興櫃等）佔 {blind_pct:.1f}% 偏高，新增資金宜優先配置資訊透明的上市櫃標的")
    if not role_gaps:
        role_gaps.append("整體結構均衡，替換或新增資金以維持高獲利品質與順風籌碼為原則")

    swap_filters = [
        "【獲利與現金流】近四季 EPS > 0、本業為主，且近四季自由現金流為正（避開帳面賺錢但燒錢公司）",
        "【成長與領先】累計月營收年增 > 0 且不落後同產業中位數，未出現存貨堆積或合約負債大減",
        "【估值與下檔】本益比不高於同業中位數 1.25 倍或反推 DCF 未高估，最好具 3% 以上殖利率緩衝",
        "【趨勢與籌碼】股價站穩年線（或季線轉強）、近 20 日外資／投信偏多且融資 5 日未暴增",
    ]

    # 層 3：多維度同業公開標竿 3 檔對照（針對 🔴 優先檢視區每檔，依產業去重）
    held_codes = {r["code"] for r in rows if r.get("code")}
    peer_swaps = []
    seen_ind: set[str] = set()
    for it in [x for x in items if x["bucket"] == "review"]:
        ind = it["industry"]
        if not ind or ind in ("興櫃", "未分類") or ind in seen_ind:
            continue
        seen_ind.add(ind)
        peers = find_peer_benchmarks(store, ind, held_codes, limit=3)
        peer_swaps.append({
            "source_code": it["code"],
            "source_name": it["name"],
            "source_reason": it["reason"],
            "source_metrics": {
                "cum_yoy": it["cum_yoy"], "pe": it["pe"],
                "yield": it["yield"], "foreign_20d": it["foreign_20d"],
            },
            "industry": ind,
            "peers": peers,
        })

    # 3 步行動摘要（給白話版快速掌握）
    next_steps = []
    if review_names:
        next_steps.append(f"第 1 步｜先檢視高警示區（{'、'.join(review_names[:3])}）：對照財報與營收數字，確認當初看好的理由是否仍成立。")
    if blind_pct >= 20:
        blind_names = [x["name"] for x in items if x["bucket"] == "blind"]
        next_steps.append(f"第 2 步｜控管盲區倉位（{'、'.join(blind_names[:3])}，共 {blind_pct:.1f}%）：模型看不到興櫃籌碼財報，設定你能承受的總比例上限。")
    watch_names = [x["name"] for x in items if x["bucket"] == "watch"]
    if watch_names:
        next_steps.append(f"第 {len(next_steps) + 1} 步｜緊盯黃燈觀察股（{'、'.join(watch_names[:3])}）：基本面未壞但趨勢／籌碼轉弱，照下方 30 天條件表等站穩再動作。")
    if core_names:
        next_steps.append(f"第 {len(next_steps) + 1} 步｜穩健核心留著滾（{'、'.join(core_names[:3])}）：體質最佳，不隨短線震盪亂賣，定期看季報即可。")
    if not next_steps:
        next_steps.append("目前沒有立即紅燈項目，按月追蹤月營收與 30 天條件表即可。")

    # ── 5. 壓力脆弱點分組（模擬大盤急跌 20%） ──
    liq_vuln, earn_vuln, cushion = [], [], []
    for x in items:
        if x["market"] == "esb" or (x["avg_val20_m"] is not None and x["avg_val20_m"] < 30):
            why = "興櫃流動性較低" if x["market"] == "esb" else f"日均成交僅 {x['avg_val20_m']} 百萬"
            liq_vuln.append({"code": x["code"], "name": x["name"], "weight": x["weight"], "why": why})
        if x["pillars"]["quality"]["status"] == "warn" or (x["vol60"] is not None and x["vol60"] >= 55):
            whys = []
            if x["pillars"]["quality"]["status"] == "warn":
                whys.append("獲利／現金流偏弱")
            if x["vol60"] is not None and x["vol60"] >= 55:
                whys.append(f"60 日年化波動 {x['vol60']:.0f}%")
            earn_vuln.append({"code": x["code"], "name": x["name"], "weight": x["weight"], "why": "、".join(whys)})
        if (x["yield"] is not None and x["yield"] >= 3.5 and x["pillars"]["quality"]["status"] != "warn") or (
            x["pillars"]["valuation"]["status"] == "good" and x["pillars"]["quality"]["status"] == "good"
        ):
            whys = []
            if x["yield"] is not None and x["yield"] >= 3.5:
                whys.append(f"殖利率 {x['yield']:.1f}%")
            if x["pillars"]["valuation"]["status"] == "good":
                whys.append("估值具安全邊際")
            if x["pillars"]["quality"]["status"] == "good":
                whys.append("獲利與現金流穩健")
            cushion.append({"code": x["code"], "name": x["name"], "weight": x["weight"], "why": "、".join(whys)})

    # ── 6. 強弱橫向矩陣排序（全持股 6 構面一覽） ──
    matrix = [{k: v for k, v in x.items() if k != "_rank"} for x in sorted(items, key=lambda x: (-x["_rank"][0], -x["_rank"][1], -x["weight"]))]

    # ── 7. 2026 新一代組合 X 光（跨持股共振＋ENB）與純前端反事實調倉沙盒 ──
    xray = compute_correlation_xray(rows, store)
    sandbox = build_sandbox_payload(rows, store, items)

    return {
        "headline": headline,
        "next_steps": next_steps[:4],
        "six_pillars": six_summary,
        "vital_signs": vital_signs,
        "buckets": buckets,
        "matrix": matrix,
        "xray": xray,
        "sandbox": sandbox,
        "rebalance": {
            "drift": drift_rows,
            "what_if": what_if,
            "role_gaps": role_gaps,
            "swap_filters": swap_filters,
            "peer_swaps": peer_swaps,
        },
        "stress": {
            "liquidity_blind": liq_vuln,
            "earnings_vol": earn_vuln,
            "cushion": cushion,
        },
        "pillar_labels": [{"key": k, "label": l} for k, l in PILLAR_META],
        "disclaimer": "※ 以上分流、共振 X 光、反事實試算與同產業公開標竿皆依公開市場多維度數據客觀運算，不含買進、賣出或個股推薦，調倉與換股決策請自行獨立判斷。",
    }
