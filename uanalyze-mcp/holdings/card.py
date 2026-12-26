"""M1 個股體檢卡：任何代號，照方法庫列出林區分類、反推 DCF、本益比位置與方法判定。

方法出處（docs/方法庫-2026-11-21.md）：
- 第 17 節 林區六類分類；成長率低於 10% 不算成長股、低於 5% 放棄成長股觀點（林區公所影片 02）。
- 第 19 節 反推 DCF：折現率 10%、永續成長 2%、第 6～10 年成長 5%（產業長期成長強）或 2%（成熟）；
  每股參數有法人預估用法人，沒有用近四季 EPS；隱含成長率要跟法人預估、過去實際、營收成長並列；
  沒有法人預估不給判定。判定邏輯照第 19 節第 7 步（隱含 3～5% 而法人 20% 以上 → 低估；隱含 20% 以上而營收轉弱 → 高估或下修風險）。
- 第 21 節 本益比河流圖：比對近 5 年本益比區間；景氣循環股反過來看。
- 第 22 節 PEG：<= 0.8 低估、約 1 合理、> 1.2 高估；只用在快速成長股。
- 矛盾分析第 2 節：景氣循環股的每股參數用近 3～5 年平均。

判定只寫「依方法」的結果與依據，不寫買進、賣出（2026-11-21 Ryan 暫定，等競品調研 r12 再定呈現方式）。
用法：python -X utf8 -m holdings.card 6187 2330 [--md]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import statistics
import sys
from pathlib import Path

from .ontology import (
    CYCLICAL_CODES_MAP as CYCLICAL_CODES,
    _implied_growth_fcf_calibrated,
    classify_business_model,
    dcf_causal_probe,
    dcf_fcf_calibrated_breakdown,
)
from .portfolio import PRIVATE
from .source_tier import TIER_UA_DATA, UNVERIFIED_AI_NOTICE
from .store import DEFAULT_DB, Store
from .ua_tables import EXTRAS_DIR, MARKET_TABLES_DIR, load_ua_extras, load_ua_market_row

R, GT = 0.10, 0.02            # 折現率、永續成長率（方法庫第 19 節）
G2_HIGH, G2_LOW = 0.05, 0.02  # 第 6～10 年成長率
CYCLICAL_INDUSTRIES = {"鋼鐵工業", "塑膠工業", "航運業", "水泥工業", "造紙工業", "化學工業", "橡膠工業",
                       "玻璃陶瓷", "油電燃氣業"}
# 人工指定分類（Ryan 或導航員分類讀到的），格式 {"代號": {"class": "轉機", "why": "..."}}，只在本機
OVERRIDE_F = PRIVATE / "data" / "lynch_override.json"
CARD_DIR = PRIVATE / "cards"
UA_DIR = PRIVATE / "ua_data"


# ── 計算 ───────────────────────────────────────────────────────────────

def dcf_value(eps: float, g1: float, g2: float = G2_LOW, r: float = R, gt: float = GT) -> float:
    """兩段成長＋永續：第 t 年 EPS = eps×(1+g)^t，第 1～5 年 g1、第 6～10 年 g2，第 10 年後永續 gt。"""
    v, e = 0.0, eps
    for t in range(1, 11):
        e *= 1 + (g1 if t <= 5 else g2)
        v += e / (1 + r) ** t
    return v + e * (1 + gt) / (r - gt) / (1 + r) ** 10


def implied_growth(price: float, eps: float, g2: float = G2_LOW) -> float | None:
    """倒算第 1～5 年的成長率，讓 DCF 價值等於股價（二分法，-50% 到 +150%）。"""
    if not price or not eps or eps <= 0:
        return None
    lo, hi = -0.5, 1.5
    if dcf_value(eps, lo, g2) > price or dcf_value(eps, hi, g2) < price:
        return None
    for _ in range(80):
        mid = (lo + hi) / 2
        if dcf_value(eps, mid, g2) < price:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2 * 100, 1)


def cagr(a: float | None, b: float | None, years: int) -> float | None:
    if not a or not b or a <= 0 or b <= 0 or years <= 0:
        return None
    return round(((b / a) ** (1 / years) - 1) * 100, 1)


def split_years(d: dict) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    act = sorted((int(k), v) for k, v in d.items() if k.isdigit() and v is not None)
    fc = sorted((int(k[:-1]), v) for k, v in d.items() if k.endswith("f") and v is not None)
    return act, fc


def classify(eps: dict, industry: str | None, pb: float | None, code: str | None = None, *, allow_override: bool = True) -> dict:
    """林區六類（自動判斷，附依據；private/data/lynch_override.json 可以人工覆寫）。"""
    act, fc = split_years(eps)
    why, tags = [], []
    vals = [v for _, v in act]
    past = cagr(act[-4][1], act[-1][1], act[-1][0] - act[-4][0]) if len(act) >= 4 else None
    fwd = None
    if len(fc) >= 2:  # 法人預估成長：第一個預估年 → 往後最多 3 年（跟反推 DCF 的每股參數同一個起點）
        tgt = [x for x in fc if x[0] - fc[0][0] <= 3][-1]
        fwd = cagr(fc[0][1], tgt[1], tgt[0] - fc[0][0])
    elif act and fc and act[-1][1] > 0 and fc[0][1] / act[-1][1] <= 3:  # 只有一年預估：基期太低（跳 3 倍以上）不算
        fwd = cagr(act[-1][1], fc[0][1], fc[0][0] - act[-1][0])
    swings = [(b / a - 1) for a, b in zip(vals, vals[1:]) if a and a > 0]
    volatile = any(s <= -0.3 for s in swings) and any(s >= 0.3 for s in swings)
    loss_recent = any(v <= 0 for v in vals[-2:])
    growth = fwd if fwd is not None else past

    # 先檢查細分供應鏈與商業模式覆寫（避免如 4772 台特化雖掛化學工業實為高毛利半導體特化材料被誤打成大宗循環股）
    bm_pre = classify_business_model(code, industry) if code else None
    is_non_cyc_override = bool(bm_pre and bm_pre["id"] not in ("commodity_cyclical", "general_operating"))

    if loss_recent and (fc and fc[0][1] > 0 or (vals and vals[-1] > 0)):
        cls = "轉機"
        why.append(f"近兩年有虧損（{', '.join(f'{y}：{v}' for y, v in act[-2:])}），" +
                   (f"法人預估 {fc[0][0]} 年 EPS {fc[0][1]}" if fc else "最近一年已轉正"))
    elif (code in CYCLICAL_CODES) or (industry in CYCLICAL_INDUSTRIES and not is_non_cyc_override):
        cls = "景氣循環"
        why.append(f"產業是{industry if industry in CYCLICAL_INDUSTRIES else CYCLICAL_CODES[code]}"
                   "（方法庫第 17 節的景氣循環例子；法人預估在循環上行期常偏樂觀）")
    elif volatile and not (fwd is not None and fwd >= 20 and len(fc) >= 3
                           and all(b[1] > a[1] for a, b in zip(fc, fc[1:]))):
        cls = "景氣循環"
        why.append("近幾年 EPS 一下大增、一下大減（單年增減都超過 30%）；循環股在谷底回升時法人預估成長會很高，不能當成長股看")
    elif growth is None:
        cls = "無法判斷"
        why.append("EPS 歷史不足或為負，算不出成長率")
    else:
        basis = (f"法人預估 {fc[0][0]} 年起年化 {fwd}%" if fwd is not None else f"過去 3 年實際年化 {past}%")
        if growth >= 20:
            cls = "快速成長"
        elif growth >= 10:
            cls = "穩健成長"
        else:
            cls = "緩慢成長"
        why.append(f"EPS 成長率：{basis}（20% 以上快速成長、10～20% 穩健、低於 10% 不算成長股）")
        if growth < 5:
            tags.append("成長率低於 5%：林區公所建議放棄用成長股的角度看")
        if volatile:
            tags.append("過去 EPS 大起大落、法人預估連續成長：成長股帶景氣循環特性，在循環低谷或平均水位進場（方法庫第 17 節注意事項 2）")
    ov = (json.loads(OVERRIDE_F.read_text(encoding="utf-8")) if allow_override and OVERRIDE_F.exists() else {}).get(code or "")
    if ov:
        tags.insert(0, f"自動判斷是{cls}，人工指定改為{ov['class']}")
        cls, why = ov["class"], [ov.get("why", "人工指定")]
    if pb is not None and 0 < pb < 1:
        tags.append(f"股價淨值比 {pb} 低於 1：可能是資產股，要人工看有沒有隱藏資產與催化劑")
    return {"class": cls, "why": why, "tags": tags, "past_cagr": past, "fwd_cagr": fwd}


def trailing_eps(ua: dict) -> tuple[float | None, str]:
    q = ua.get("q_eps") or {}
    act = [v for k, v in q.items() if not k.endswith("f") and v is not None]
    if len(act) >= 4:
        return round(sum(act[-4:]), 2), "近四季實際 EPS 合計"
    return None, ""


def forward_eps(ua: dict) -> tuple[float | None, str]:
    q = ua.get("q_eps") or {}
    fc = [v for k, v in q.items() if k.endswith("f") and v is not None]
    if len(fc) >= 4:
        return round(sum(fc[:4]), 2), "法人預估未來四季 EPS 合計"
    _, fy = split_years(ua.get("eps") or {})
    if fy:
        return fy[0][1], f"法人預估 {fy[0][0]} 年 EPS"
    return None, ""


def _resolve_per_samples(rows: list, field: str) -> tuple[list[float], str, str, str] | None:
    """從 per 歷史列解析可用於河流圖百分位之樣本序列。

    支援兩種合格口徑：
    1) 日頻歷史：有效正值樣本 >= 120 筆，且非「少數月份日資料 + 長期月底抽樣」混合；
    2) 月底抽樣歷史：涵蓋時間跨度 >= 36 個月且至少 36 個不重複月份各具月底正值（將每個月收斂為 1 筆，避免近月日資料稀釋 5 年分布）。
    回傳 (samples, from_date, to_date, sampling_mode) 或 None。
    """
    if not rows or not rows[-1][field] or rows[-1][field] <= 0:
        return None
    valid = [(r["date"], float(r[field])) for r in rows if r[field] is not None and r[field] > 0]
    if not valid:
        return None

    by_ym: dict[str, tuple[str, float, int]] = {}
    for d_iso, val in valid:
        ym = d_iso[:7]
        prev = by_ym.get(ym)
        cnt = (prev[2] + 1) if prev else 1
        by_ym[ym] = (d_iso, val, cnt)

    d_first = dt.date.fromisoformat(valid[0][0])
    d_last = dt.date.fromisoformat(valid[-1][0])
    span_months = (d_last.year - d_first.year) * 12 + (d_last.month - d_first.month)
    counts_per_m = [cnt for _, _, cnt in by_ym.values()]
    med_per_m = statistics.median(counts_per_m) if counts_per_m else 0

    if len(valid) >= 120 and (med_per_m >= 5 or len(by_ym) < 30):
        return [v for _, v in valid], valid[0][0], valid[-1][0], "daily"

    if span_months >= 36 and len(by_ym) >= 36:
        monthly_vals = [by_ym[ym][1] for ym in sorted(by_ym.keys())]
        return monthly_vals, valid[0][0], valid[-1][0], "monthly"

    return None


def _format_per_span(d_from: str, d_to: str) -> tuple[int, str, bool]:
    """依起迄日期計算實際歷史月數、白話期間標籤，以及是否不足 36 個月（不足 3 年不得稱 5 年或下貴賤結論）。"""
    d1 = dt.date.fromisoformat(d_from)
    d2 = dt.date.fromisoformat(d_to)
    span_months = max(0, (d2.year - d1.year) * 12 + d2.month - d1.month)
    short = span_months < 36
    note = "，不足 3 年" if short else ""
    return span_months, f"{d_from[:7]}～{d_to[:7]}（跨度 {span_months} 個月{note}）", short


def pe_position(store: Store, code: str, years: int = 5) -> dict | None:
    rows = store.db.execute("SELECT date, pe, src FROM per WHERE code=? AND date>=? ORDER BY date",
                            (code, (dt.date.today() - dt.timedelta(days=365 * years)).isoformat())).fetchall()
    resolved = _resolve_per_samples(rows, "pe")
    if resolved is None:
        if not rows:
            return None
        pes_cnt = sum(1 for r in rows if r["pe"] and r["pe"] > 0)
        return {"note": f"本益比歷史不足（{pes_cnt} 筆）或目前虧損，沒有河流圖位置"}
    pes, d_from, d_to, sampling = resolved
    span_months, span_label, insufficient_history = _format_per_span(d_from, d_to)
    cur = float(rows[-1]["pe"])
    pct = round(sum(1 for p in pes if p <= cur) / len(pes) * 100)
    qs = statistics.quantiles(pes, n=10)
    q4 = statistics.quantiles(pes, n=4)
    zone = "歷史下緣" if pct <= 20 else "歷史上緣" if pct >= 80 else "中間區間"
    src_label = (
        f"TWSE BWIBBU_d／TPEx peQryDate 全市場月底抽樣（{len(pes)} 個月）"
        if sampling == "monthly"
        else "TWSE BWIBBU／TPEx peQryStock 個股每日本益比（近四季 EPS 計算）"
    )
    return {"pe": cur, "pct": pct, "zone": zone, "p10": round(qs[0], 1), "p25": round(q4[0], 1),
            "median": round(statistics.median(pes), 1), "p75": round(q4[2], 1), "p90": round(qs[-1], 1),
            "from": d_from, "to": d_to, "days": len(pes), "sampling": sampling,
            "span_months": span_months, "span_label": span_label,
            "insufficient_history": insufficient_history, "src": src_label}


def pb_position(store: Store, code: str, years: int = 5) -> dict | None:
    """近 N 年股價淨值比歷史位置（景氣循環、資產、轉機股特別有參考價值）。"""
    rows = store.db.execute("SELECT date, pb, src FROM per WHERE code=? AND date>=? ORDER BY date",
                            (code, (dt.date.today() - dt.timedelta(days=365 * years)).isoformat())).fetchall()
    resolved = _resolve_per_samples(rows, "pb")
    if resolved is None:
        return None
    pbs, d_from, d_to, sampling = resolved
    span_months, span_label, insufficient_history = _format_per_span(d_from, d_to)
    cur = float(rows[-1]["pb"])
    pct = round(sum(1 for p in pbs if p <= cur) / len(pbs) * 100)
    qs = statistics.quantiles(pbs, n=10)
    q4 = statistics.quantiles(pbs, n=4)
    zone = "歷史下緣" if pct <= 20 else "歷史上緣" if pct >= 80 else "中間區間"
    src_label = (
        f"TWSE BWIBBU_d／TPEx peQryDate 全市場月底抽樣（{len(pbs)} 個月）"
        if sampling == "monthly"
        else "TWSE BWIBBU／TPEx peQryStock 個股每日股價淨值比"
    )
    return {"pb": cur, "pct": pct, "zone": zone, "p10": round(qs[0], 2), "p25": round(q4[0], 2),
            "median": round(statistics.median(pbs), 2), "p75": round(q4[2], 2), "p90": round(qs[-1], 2),
            "from": d_from, "to": d_to, "days": len(pbs), "sampling": sampling,
            "span_months": span_months, "span_label": span_label,
            "insufficient_history": insufficient_history, "src": src_label}


def industry_benchmark(store: Store, industry: str | None) -> dict | None:
    """用本機全市場 revenue 與 per 表算同產業中位數（累計營收年增、單月年增、本益比、淨值比）。"""
    if not industry:
        return None
    rev_date = store.latest_date("revenue")
    if not rev_date:
        return None
    rev_rows = store.db.execute(
        "SELECT code, yoy, cum_yoy FROM revenue WHERE date=? AND industry=?",
        (rev_date, industry)).fetchall()
    if len(rev_rows) < 3:
        return None
    codes = [r["code"] for r in rev_rows]
    yoys = [r["yoy"] for r in rev_rows if r["yoy"] is not None]
    cyoys = [r["cum_yoy"] for r in rev_rows if r["cum_yoy"] is not None]
    per_date = store.latest_date("per")
    pes, pbs = [], []
    if per_date and codes:
        ph = ",".join("?" * len(codes))
        for r in store.db.execute(f"SELECT pe, pb FROM per WHERE date=? AND code IN ({ph})", [per_date, *codes]):
            if r["pe"] is not None and 0 < r["pe"] < 200:
                pes.append(r["pe"])
            if r["pb"] is not None and 0 < r["pb"] < 50:
                pbs.append(r["pb"])
    return {
        "industry": industry, "count": len(codes), "rev_date": rev_date, "per_date": per_date,
        "yoy_median": round(statistics.median(yoys), 1) if yoys else None,
        "cum_yoy_median": round(statistics.median(cyoys), 1) if cyoys else None,
        "pe_median": round(statistics.median(pes), 1) if len(pes) >= 3 else None,
        "pb_median": round(statistics.median(pbs), 2) if len(pbs) >= 3 else None,
        "pe_count": len(pes),
        "src": f"本機全市場月營收（{rev_date}）與交易所本益比（{per_date or '—'}）同產業中位數（{len(codes)} 家）",
    }


def inventory_cycle(rows: list[dict]) -> dict | None:
    """依方法庫第 16 節（存貨與存銷比變化方向）判讀短期存貨循環位置（以近 5 季計算）。"""
    if len(rows) < 5:
        return None
    last, yago, prev = rows[-1], rows[-5], rows[-2]
    if not (last.get("inventory") and last.get("revenue") and yago.get("inventory") and yago.get("revenue")):
        return None
    r_now = round(last["inventory"] / last["revenue"], 2)
    r_yago = round(yago["inventory"] / yago["revenue"], 2)
    r_yoy = round(r_now - r_yago, 2)
    inv_yoy = round((last["inventory"] / yago["inventory"] - 1) * 100, 1)
    inv_qoq = round((last["inventory"] / prev["inventory"] - 1) * 100, 1) if prev.get("inventory") else None
    rev_yoy = round((last["revenue"] / yago["revenue"] - 1) * 100, 1)
    ratios = [r["inventory"] / r["revenue"] for r in rows[-5:] if r.get("inventory") and r.get("revenue")]
    r_min, r_max = (min(ratios), max(ratios)) if ratios else (r_now, r_now)
    near_low = (r_max - r_min > 0.05) and (r_now <= r_min + (r_max - r_min) * 0.25)

    if inv_yoy > 5 and r_yoy <= 0.02:
        stage = "主動補貨／擴張期"
        desc = "存貨增加但存銷比持平或下降，出貨與需求跑得比備貨快（方法庫第 16 節階段 1～2）"
    elif inv_yoy > 5 and r_yoy > 0.02:
        stage = "庫存堆積警戒"
        desc = "存貨增加且存銷比同步走升，備貨快於銷售，需留意需求放緩或庫存過剩（階段 3 警訊）"
    elif inv_yoy <= -5 and r_yoy < -0.02:
        fast = "（去化加速）" if inv_qoq is not None and inv_qoq <= -5 else ""
        stage = f"庫存去化期{fast}"
        desc = "存貨減少且存銷比下降，公司正在清庫存（階段 4～5，接近尾聲時觀察營收是否止穩）"
    elif near_low or (inv_yoy <= 5 and rev_yoy > 0):
        stage = "庫存低檔／見底修復"
        desc = "存貨水位偏低或止跌，存銷比處近 5 季低緣（階段 6，觀察是否啟動補庫）"
    else:
        stage = "常態震盪"
        desc = "存貨與存銷比變動幅度不大，未出現明顯堆積或大幅去化"
    return {
        "stage": stage, "desc": desc, "inv_yoy": inv_yoy, "inv_qoq": inv_qoq,
        "rev_yoy": rev_yoy, "ratio_now": r_now, "ratio_yoy": r_yoy,
        "basis": f"{last['date']} 存貨年增 {inv_yoy:+}%、單季營收年增 {rev_yoy:+}%、存銷比 {r_now}（比去年同季 {r_yoy:+}）",
    }


def judge(cls: str, implied: float | None, cons: float | None, past: float | None, rev_yoy: float | None,
          has_consensus: bool, pe: dict | None, peg: float | None) -> list[str]:
    """依方法判定：每一條都是「方法 → 結果」，不寫買賣。"""
    out = []
    if cls == "轉機":
        out.append("轉機股：反推 DCF 與本益比不適用（基期虧損），看營業利益轉正、自由現金流轉正、償債危機解除這幾個里程碑")
    elif cls == "景氣循環":
        out.append("景氣循環股：不看低本益比買；循環高峰時本益比最低、谷底時本益比最高或虧損，要搭配存銷比與報價判斷位置")
        if pe and pe.get("zone"):
            rev = {"歷史下緣": "本益比在歷史低檔，對循環股可能是獲利高峰附近", "歷史上緣": "本益比在歷史高檔，對循環股可能是獲利谷底附近"}
            out.append(rev.get(pe["zone"], "本益比在歷史中間區間"))
    if cls == "景氣循環" and implied is not None:
        out.append(f"以近幾年平均 EPS 反推，市場隱含第 1～5 年成長 {implied}%（循環股的法人預估從當年起算，起點不同不直接比）")
    elif cls != "轉機" and implied is not None:
        if not has_consensus:
            out.append(f"沒有法人預估：不給估值判定，只列市場隱含成長 {implied}%、過去 3 年實際 {past if past is not None else '—'}%")
        elif cons is not None:
            gap = round(cons - implied, 1)
            if implied <= 5 and cons >= 20:
                v = "低估區（隱含成長接近零，法人預估 20% 以上）"
            elif implied >= 20 and rev_yoy is not None and rev_yoy < 0:
                v = "高估或下修風險（隱含成長 20% 以上，但累計營收年減）"
            elif gap >= 10:
                v = "偏低估（法人預估比市場隱含高 10 個百分點以上）"
            elif gap <= -10:
                v = "偏高估（市場隱含比法人預估高 10 個百分點以上）"
            else:
                v = "大致反映法人預估（差距 10 個百分點以內）"
            out.append(f"反推 DCF：市場隱含 {implied}%，法人預估 {cons}% → {v}")
    if cls == "快速成長" and peg is not None:
        v = "低估" if peg <= 0.8 else "高估" if peg > 1.2 else "合理"
        out.append(f"PEG {peg}（<= 0.8 低估、約 1 合理、> 1.2 高估）→ {v}")
    if pe and pe.get("zone") and cls not in ("景氣循環", "轉機"):
        sp = pe.get("span_label") or f"{pe.get('from', '')}～{pe.get('to', '')}"
        if pe.get("insufficient_history"):
            out.append(f"本益比 {pe['pe']} 倍；現有歷史僅 {sp}，資料跨度不足 3 年，不做 5 年貴賤判定（期間中位數 {pe['median']} 倍）")
        else:
            out.append(f"本益比 {pe['pe']} 倍，在{sp}第 {pe['pct']} 百分位（{pe['zone']}；中位數 {pe['median']} 倍）")
    return out


# ── 10 項檢查與正反論點（方法檢驗＋一句判讀＋打勾＋正反論點；不做總分）──

def _mv(m: dict | None, k: str):
    x = (m or {}).get(k)
    return x.get("v") if isinstance(x, dict) else None


def market_metrics(store: Store, code: str) -> dict:
    """單獨跑體檢卡時補行情與籌碼指標（優先用官方除權息還原＋全市場統一價格底座，禁止混入歷史稀疏 crash_prices 汙染均線與 52 週高點）。"""
    from .metrics import PRICE_DAYS, price_metrics, chip_metrics, branch_metrics
    px = store.adjusted_prices(code, PRICE_DAYS, include_crash_prices=False)
    m = dict(price_metrics(px))
    try:
        m.update(branch_metrics(code, store, None, px))
    except Exception:
        pass
    m.update(chip_metrics(store.series("insti", code, 30), store.series("margin", code, 30), store.series("sbl", code, 30),
                          store.series("per", code, 5), store.series("tdcc", code, 8)))
    return m


def checklist(c: dict, m: dict | None) -> list[dict]:
    """10 項檢查：ok = True 通過、False 未通過、None 資料不足或不適用。每項附數值。"""
    cls = (c.get("lynch") or {}).get("class")
    d, p, cc = c.get("dcf") or {}, c.get("pe_pos") or {}, c.get("core_check")
    rev = c.get("revenue") or {}
    out = []

    def add(name, ok, val, rule):
        out.append({"name": name, "ok": ok, "value": val, "rule": rule})

    ttm = c.get("ttm_eps")
    pe_now = _mv(m, "pe")
    if ttm is not None:
        add("近四季獲利為正", ttm > 0, f"近四季 EPS {ttm}", "近四季 EPS > 0")
    elif not c.get("public_only") and (pe_now is not None or (m and "pe" in m)):
        add("近四季獲利為正", bool(pe_now and pe_now > 0), f"本益比 {pe_now if pe_now else '虧損無本益比'}", "近四季 EPS > 0")
    else:
        add("近四季獲利為正", None, "沒有資料", "近四季 EPS > 0")
    if cc:
        yr_lbl = f"{cc['year']} 年業外佔 EPS {cc['non_op_pct']}%" if str(cc["year"]).isdigit() else f"{cc['year']} 業外佔稅前 {cc['non_op_pct']}%"
    else:
        yr_lbl = "沒有本業 EPS"
    add("本業為主", None if not cc else not cc["flag"], yr_lbl, "業外佔獲利 20% 以內（方法庫第 28 節）")
    cons = d.get("consensus_cagr")
    add("法人預估成長 10% 以上", None if cons is None else cons >= 10,
        f"法人預估年化 {cons}%" if cons is not None else "沒有法人預估或超過半年沒更新", "法人預估年化成長 >= 10%")
    cy = rev.get("cum_yoy")
    add("累計營收年增", None if cy is None else cy > 0, f"{rev.get('month')} 累計年增 {cy}%" if cy is not None else "沒有月營收",
        "最新累計營收年增 > 0")
    imp = d.get("implied")
    if cls in ("景氣循環", "轉機") or imp is None or cons is None:
        why = "循環股與轉機股不用" if cls in ("景氣循環", "轉機") else "缺市場隱含或法人預估"
        add("估值沒有超過法人預估", None, why, "反推 DCF 市場隱含成長 <= 法人預估（方法庫第 19 節）")
    else:
        add("估值沒有超過法人預估", imp <= cons, f"市場隱含 {imp}%、法人預估 {cons}%", "反推 DCF 市場隱含成長 <= 法人預估（方法庫第 19 節）")
    span = p.get("span_label") or "可用期間"
    if p.get("insufficient_history"):
        add("本益比位置", None, span, "歷史不足 3 年，不判定高低")
    elif p.get("zone"):
        if cls == "景氣循環":
            add("本益比位置", p["pct"] > 20, f"第 {p['pct']} 百分位（{p['zone']}，循環股本益比高常在獲利谷底）", f"循環股反過來看：不在{span}下緣（下緣常是獲利高峰）")
        else:
            add("本益比位置", p["pct"] < 80, f"第 {p['pct']} 百分位（{p['zone']}）", f"不在{span}上緣（第 80 百分位以上）")
    else:
        add("本益比位置", None, p.get("note") or "沒有本益比歷史", f"不在{span}上緣")
    vs = _mv(m, "vs_ma240")
    add("股價在年線之上", None if vs is None else vs > 0, f"距年線 {vs}%" if vs is not None else "日 K 不足", "收盤 > 240 日均線")
    f20 = _mv(m, "foreign_20d")
    add("外資近 20 日買超", None if f20 is None else f20 > 0, f"{f20} 張" if f20 is not None else "沒有法人資料", "外資 20 日合計 > 0")
    c20 = _mv(m, "conc_20d")
    add("主力近 20 日集中", None if c20 is None else c20 > 0, f"集中度 {c20}%" if c20 is not None else "沒有分點資料",
        "前 15 大分點買超 > 賣超（20 日）")
    mg5 = _mv(m, "margin_5d_pct")
    add("融資沒有暴增", None if mg5 is None else mg5 < 20, f"融資 5 日 {mg5}%" if mg5 is not None else "沒有融資資料",
        "融資餘額 5 日增幅 < 20%（同提醒門檻）")
    return out


def one_line(c: dict, checks: list[dict]) -> str:
    ok = [x for x in checks if x["ok"] is True]
    bad = [x for x in checks if x["ok"] is False]
    na = len(checks) - len(ok) - len(bad)
    s = f"{(c.get('lynch') or {}).get('class', '無法判斷')}；10 項通過 {len(ok)} 項"
    if na:
        s += f"、{na} 項資料不足或不適用"
    if bad:
        s += "；未通過：" + "、".join(x["name"] for x in bad)
    return s


def pros_cons(c: dict, checks: list[dict]) -> dict:
    """正反論點：只把檢查與方法判定分兩邊放，不加權、不給結論。"""
    pros = [f"{x['name']}（{x['value']}）" for x in checks if x["ok"] is True]
    cons = [f"{x['name']}未通過（{x['value']}）" for x in checks if x["ok"] is False]
    for v in c.get("verdict") or []:  # 10 項沒涵蓋的才補：PEG、法人預估過期
        if v.startswith("PEG"):
            (pros if v.endswith("低估") else cons if v.endswith("高估") else []).append(v)
        elif v.startswith("法人預估已"):
            cons.append(v)
    return {"pros": pros, "cons": cons}


def add_checks(c: dict, m: dict | None) -> dict:
    if c.get("error"):
        return c
    ch = checklist(c, m)
    c["checks"], c["summary"] = ch, one_line(c, ch)
    c.update(pros_cons(c, ch))
    return c


# ── 組卡 ───────────────────────────────────────────────────────────────

# 優分析導航員分類名稱 → 本系統林區六類（只用來標示兩邊是否一致，不改本系統判定）
NAV_TO_LYNCH = {"長期成長": ("快速成長", "穩健成長"), "景氣循環": ("景氣循環",), "轉機": ("轉機",),
                "穩定成長": ("穩健成長",), "緩慢成長": ("緩慢成長",), "資產": ("資產",)}


def nav_tag(ua: dict, own_class: str | None) -> str:
    """體檢卡標籤：優分析導航員分類＋循環位置，並註明與本系統林區分類是否一致。"""
    parts = [f"優分析導航員分類：{ua['nav_class']}" if ua.get("nav_class") else "優分析導航員"]
    if ua.get("cycle_stage"):
        parts.append(f"循環位置：{ua['cycle_stage']}")
    prim = ua.get("nav_primary")
    if prim and own_class and prim in NAV_TO_LYNCH:
        same = own_class in NAV_TO_LYNCH[prim]
        parts.append("與本系統林區分類一致" if same else f"與本系統林區分類（{own_class}）不同，兩邊依據並陳")
    return "；".join(parts)


def latest_ua(code: str, ua_dir: Path = UA_DIR) -> dict | None:
    for f in sorted(ua_dir.glob("*.json"), reverse=True):
        v = json.loads(f.read_text(encoding="utf-8"))["stocks"].get(code)
        if v:
            return dict(v, _asof=json.loads(f.read_text(encoding="utf-8"))["asof"])
    return None


def _r(a, b, nd=1, mul=100):
    return round(a / b * mul, nd) if a is not None and b else None


def fin_section(store: Store, code: str) -> dict | None:
    """季財報補充（不進 10 項檢查）：存銷比、合約負債、資本支出、自由現金流。只列數字與方向，不下結論。"""
    rows = store.series("fin", code, 8)
    if not rows:
        return None
    last = rows[-1]
    yago = rows[-5] if len(rows) >= 5 else None
    prev = rows[-2] if len(rows) >= 2 else None
    last4 = rows[-4:]
    rev4 = sum(r["revenue"] for r in last4) if len(last4) == 4 and all(r["revenue"] for r in last4) else None
    ni4 = sum(r["net_parent"] for r in last4) if len(last4) == 4 and all(r["net_parent"] is not None for r in last4) else None
    out = {"quarter": last["date"], "src": last["src"],
           "inv_sales": [(r["date"], _r(r["inventory"], r["revenue"], 2, 1)) for r in rows[-5:]],
           "cl_pct": [(r["date"], _r(r["contract_liab"], r["revenue"])) for r in rows[-5:]],
           "cl_qoq": _r((last["contract_liab"] or 0) - (prev["contract_liab"] or 0), prev["contract_liab"])
           if prev and last["contract_liab"] is not None and prev["contract_liab"] else None,
           "inv_sales_yoy": None, "fcf": None}
    if yago and last["inventory"] and last["revenue"] and yago["inventory"] and yago["revenue"]:
        out["inv_sales_yoy"] = round(last["inventory"] / last["revenue"] - yago["inventory"] / yago["revenue"], 2)
    if last["fcf_ttm"] is not None:
        out["fcf"] = {"period": last["fcf_period"], "fcf": last["fcf_ttm"], "ocf": last["ocf_ttm"], "capex": last["capex_ttm"],
                      "conversion": _r(last["fcf_ttm"], ni4) if ni4 and ni4 > 0 else None,
                      "capex_to_rev": _r(-last["capex_ttm"], rev4) if rev4 else None}
    else:
        out["fcf_note"] = last["fcf_period"]
    out["cycle"] = inventory_cycle(rows)
    return out


# ── 專家級擴充：不確定性、估值足球場、敏感度矩陣、證偽條件、白話重點 ────────

def uncertainty_rating(c: dict, m: dict | None = None) -> dict:
    """借鏡 Morningstar Uncertainty Rating：依客觀因子評定「低／中／高／極高」，提醒安全邊際寬窄。"""
    cls = (c.get("lynch") or {}).get("class", "無法判斷")
    d = c.get("dcf") or {}
    has_cons = d.get("consensus_cagr") is not None
    score, reasons = 0, []
    if not has_cons:
        score += 2
        reasons.append("沒有近期法人預估（或超過半年未更新），成長假設只能對照歷史與同業基準線")
    if cls == "景氣循環":
        score += 2
        reasons.append("屬景氣循環股，獲利隨週期大幅波動")
    elif cls in ("轉機", "無法判斷"):
        score += 3
        reasons.append(f"屬{cls}股，獲利基期不穩或資料不足")
    if (c.get("core_check") or {}).get("flag"):
        score += 1
        reasons.append(f"業外佔 EPS 超過 20%（{c['core_check']['non_op_pct']}%），本業獲利純度需扣掉一次性項目")
    fcf = (c.get("fin") or {}).get("fcf")
    if fcf:
        if fcf["fcf"] <= 0:
            score += 1
            reasons.append("近四季自由現金流為負（可能正值擴產或營運現金流偏弱）")
        elif fcf.get("conversion") is not None and fcf["conversion"] < 50:
            score += 1
            reasons.append(f"自由現金流佔淨利僅 {fcf['conversion']}%（低於 50%）")
    if c.get("market") == "esb":
        score += 2
        reasons.append("屬興櫃股票，缺乏完整日 K、籌碼與歷史本益比資料")

    if score == 0:
        level, note = "低", "獲利與共識資料較完整、波動較小，模型區間參考度較高"
    elif score <= 2:
        level, note = "中", "存在部分不確定因子，估值請以區間看待，不要盯死單一數字"
    elif score <= 4:
        level, note = "高", "不確定因子較多，按專業機構原則需拉寬安全邊際，並重視季報與營收追蹤"
    else:
        level, note = "極高", "缺乏共識或屬高波動類型，DCF 僅供情境試算，改以營收、現金流與關鍵里程碑為主"
    return {"level": level, "score": score, "reasons": reasons or ["近期法人共識、本業純度與基本面資料齊全"], "note": note}


def valuation_football_field(c: dict, store: Store, m: dict | None = None) -> dict | None:
    """估值足球場（Football Field）：並排多組客觀估值區間與目前股價，取代單一目標價。"""
    close = c.get("close")
    if not close or close <= 0:
        return None
    cls = (c.get("lynch") or {}).get("class")
    d = c.get("dcf") or {}
    p = c.get("pe_pos") or {}
    pb = c.get("pb_pos") or {}
    ind = c.get("industry_bench") or {}
    fwd = c.get("forward") or {}
    bars = []

    def add_bar(bid, label, lo, mid, hi, note, kind):
        vals = sorted([x for x in (lo, mid, hi) if x is not None and x > 0])
        if len(vals) < 2:
            return
        lo_v, hi_v = round(vals[0], 1), round(vals[-1], 1)
        mid_v = round(mid, 1) if (mid is not None and lo_v <= mid <= hi_v) else round((lo_v + hi_v) / 2, 1)
        bars.append({"id": bid, "label": label, "low": lo_v, "mid": mid_v, "high": hi_v, "note": note, "kind": kind})

    # 1. 近 52 週實際股價區間（嚴格限最新日起 366 日曆日內之 prices/market_quotes，禁止混入舊年 crash_prices）
    px_recent = store.unified_prices(c["code"], 260, include_crash_prices=False)
    if px_recent:
        latest_d_str = px_recent[-1].get("date")
        if latest_d_str:
            cutoff_52w = (dt.date.fromisoformat(latest_d_str) - dt.timedelta(days=366)).isoformat()
            px = [r for r in px_recent if (r.get("date") or "") >= cutoff_52w]
        else:
            px = px_recent
    else:
        px = []
    if len(px) >= 20:
        lows = [r["low"] if r.get("low") else r["close"] for r in px if r.get("close")]
        highs = [r["high"] if r.get("high") else r["close"] for r in px if r.get("close")]
        if lows and highs:
            add_bar("w52", "近 52 週股價", min(lows), (min(lows) + max(highs)) / 2, max(highs),
                    f"近 52 週內 {len(px)} 交易日（{px[0]['date']}～{px[-1]['date']}）高低點（{round(min(lows), 1)}～{round(max(highs), 1)} 元）", "price")

    # 推算與交易所本益比一致的現時 EPS
    eps_cur = (close / p["pe"]) if (p.get("pe") and p["pe"] > 0) else (c.get("ttm_eps") if (c.get("ttm_eps") or 0) > 0 else None)

    # 2. 歷史本益比區間換算價（依實際跨度標示，不將不足 3～5 年硬寫為 5 年）
    if p.get("zone") and eps_cur and eps_cur > 0:
        sp = p.get("span_label") or f"{p.get('from', '')}～{p.get('to', '')}"
        bar_lbl = f"歷史本益比區間（{sp}）"
        note = (f"景氣循環股反看（下緣常在獲利高峰）；{sp} PE 10～90 分位 {p['p10']}～{p['p90']} 倍"
                if cls == "景氣循環" else f"{sp} PE 10～90 分位（{p['p10']}～{p['p90']} 倍，中位 {p['median']} 倍）× 現時 EPS {eps_cur:.2f}")
        add_bar("pe5y", bar_lbl, p["p10"] * eps_cur, p["median"] * eps_cur, p["p90"] * eps_cur, note, "hist")

    # 3. 歷史股價淨值比區間換算價
    if pb.get("zone") and pb.get("pb") and pb["pb"] > 0:
        bvps = close / pb["pb"]
        sp_pb = pb.get("span_label") or f"{pb.get('from', '')}～{pb.get('to', '')}"
        pb_lbl = f"歷史淨值比區間（{sp_pb}）"
        add_bar("pb5y", pb_lbl, pb["p10"] * bvps, pb["median"] * bvps, pb["p90"] * bvps,
                f"{sp_pb} PB 10～90 分位（{pb['p10']}～{pb['p90']} 倍，中位 {pb['median']} 倍）× 淨值 {bvps:.1f} 元", "hist")

    # 4. 同產業本益比中位數對照
    if ind.get("pe_median") and eps_cur and eps_cur > 0:
        pm = ind["pe_median"]
        add_bar("ind_pe", f"同業本益比（{ind['industry']}）", pm * 0.8 * eps_cur, pm * eps_cur, pm * 1.2 * eps_cur,
                f"產業中位數 {pm} 倍 ±20%（共 {ind['pe_count']} 家正獲利同業）", "peer")

    # 5. 預估本益比區間（有近期法人預估時）
    if d.get("consensus_cagr") is not None and fwd.get("eps") and fwd["eps"] > 0:
        fe = fwd["eps"]
        if not p.get("insufficient_history") and p.get("p25") and p.get("p75"):
            add_bar("fpe", "法人預估本益比區間", p["p25"] * fe, p["median"] * fe, p["p75"] * fe,
                    f"{fwd['how']} {fe} × {p.get('span_label') or '可用期間'} PE 25～75 分位（{p['p25']}～{p['p75']} 倍）", "cons")
        elif ind.get("pe_median"):
            pm = ind["pe_median"]
            add_bar("fpe", "法人預估本益比區間", pm * 0.85 * fe, pm * fe, pm * 1.15 * fe,
                    f"{fwd['how']} {fe} × 同業中位數 {pm} 倍 ±15%", "cons")

    # 6. 情境 DCF（保守／基準／樂觀）
    base = d.get("base_eps")
    if cls != "轉機" and base and base > 0:
        g2 = (d.get("g6_10") or 2.0) / 100.0
        if d.get("consensus_cagr") is not None:
            gm = max(-10.0, min(35.0, d["consensus_cagr"]))
            glo, ghi = max(-15.0, gm - 8.0), min(40.0, gm + 8.0)
            note = f"法人共識 {d['consensus_cagr']}% 為基準（保守 g={glo:.0f}%/WACC 11% ～ 樂觀 g={ghi:.0f}%/WACC 9%）"
            kind = "dcf_cons"
        else:
            cands = [x for x in (d.get("past_cagr"), (c.get("revenue") or {}).get("cum_yoy"), ind.get("cum_yoy_median")) if x is not None]
            gm = max(-10.0, min(35.0, statistics.median(cands))) if cands else 8.0
            glo, ghi = max(-15.0, gm - 7.0), min(40.0, gm + 7.0)
            note = f"無法人預估：以公開實績／營收與同業基準中位 {gm:.1f}% 試算（保守 WACC 11% ～ 樂觀 9%，100% EPS 折現口徑）"
            kind = "dcf_base"
        add_bar("dcf", "情境 DCF 區間（EPS 口徑）",
                dcf_value(base, glo / 100.0, g2, 0.11, GT),
                dcf_value(base, gm / 100.0, g2, 0.10, GT),
                dcf_value(base, ghi / 100.0, g2, 0.09, GT), note, kind)
        # 雙軌並陳：ROIC 再投資率校準版 FCF 折現區間
        roic_v = (c.get("fin_market") or {}).get("roic_approx_pct")
        bm_id = (c.get("business_model") or {}).get("id") or classify_business_model(c.get("code"), c.get("industry"), cls)["id"]
        fcf_lo = dcf_fcf_calibrated_breakdown(base, glo / 100.0, g2, 0.11, GT, roic_pct=roic_v, business_model_id=bm_id)["total"]
        fcf_mid = dcf_fcf_calibrated_breakdown(base, gm / 100.0, g2, 0.10, GT, roic_pct=roic_v, business_model_id=bm_id)["total"]
        fcf_hi = dcf_fcf_calibrated_breakdown(base, ghi / 100.0, g2, 0.09, GT, roic_pct=roic_v, business_model_id=bm_id)["total"]
        add_bar("dcf_fcf", "情境 DCF 區間（ROIC 校準 FCF 口徑）", fcf_lo, fcf_mid, fcf_hi,
                f"扣除維持成長所需再投資（1 - g÷ROIC）之自由現金流折現（ROIC 基準 {roic_v if roic_v else '常模'}%）", "dcf_fcf")

    if not bars:
        return None
    all_lo = min([close] + [b["low"] for b in bars])
    all_hi = max([close] + [b["high"] for b in bars])
    # 避免單一極端高估條壓扁整張圖，繪圖上限夾在現價 3 倍內（原值照常印在文字裡）
    axis_hi = min(all_hi, max(close * 3.0, min(b["high"] for b in bars) * 1.4))
    axis_lo = max(0.0, all_lo * 0.9)
    axis_hi = max(axis_hi * 1.05, close * 1.15)
    return {"current": round(close, 2), "min": round(axis_lo, 1), "max": round(axis_hi, 1), "bars": bars}


def dcf_sensitivity(c: dict) -> dict | None:
    """專業操盤版：WACC（8%～12%）× 第 1～5 年成長率（5 檔）二維敏感度矩陣。"""
    cls = (c.get("lynch") or {}).get("class")
    d = c.get("dcf") or {}
    base, close = d.get("base_eps"), c.get("close")
    if cls == "轉機" or not base or base <= 0 or not close or close <= 0:
        return None
    g2 = (d.get("g6_10") or 2.0) / 100.0
    anchor = d.get("consensus_cagr") if d.get("consensus_cagr") is not None else (
        d.get("implied") if d.get("implied") is not None else (d.get("past_cagr") if d.get("past_cagr") is not None else 10.0))
    center = int(round(max(-5.0, min(35.0, anchor)) / 5.0) * 5)
    growths = [center - 10, center - 5, center, center + 5, center + 10]
    waccs = [8, 9, 10, 11, 12]
    rows = []
    for w in waccs:
        r_row = []
        for g in growths:
            val = round(dcf_value(base, g / 100.0, g2, w / 100.0, GT), 1)
            diff = round((val / close - 1) * 100, 1)
            r_row.append({"val": val, "diff_pct": diff})
        rows.append(r_row)
    has_cons = d.get("consensus_cagr") is not None
    return {
        "waccs": waccs, "growths": growths, "rows": rows, "base_eps": base, "g6_10": d.get("g6_10") or 2.0,
        "has_consensus": has_cons,
        "note": (f"以每股參數 {base}、第 6～10 年 {d.get('g6_10') or 2:.0f}%、永續 2% 試算；"
                 + ("成長軸以法人預估為中心" if has_cons else "無法人預估，成長軸僅以市場隱含／歷史成長展開試算，供區間參照")),
    }


def kill_switches(c: dict, m: dict | None = None) -> list[dict]:
    """買方機構證偽條件（Kill Switch）：列出原假設失效的具體觀察線與目前數值，不寫買賣字眼。"""
    cls = (c.get("lynch") or {}).get("class", "無法判斷")
    rev = c.get("revenue") or {}
    fn = c.get("fin") or {}
    d = c.get("dcf") or {}
    p = c.get("pe_pos") or {}
    vs_ma240 = _mv(m, "vs_ma240")
    f20 = _mv(m, "foreign_20d")
    mg5 = _mv(m, "margin_5d_pct")
    out = []

    def add(name, rule, current, hit):
        out.append({"name": name, "rule": rule, "current": current, "hit": hit})

    cy = rev.get("cum_yoy")
    if cls in ("快速成長", "穩健成長"):
        add("營收動能失速", "累計月營收年增轉負（< 0%）",
            f"{rev.get('month', '')} 累計年增 {cy:+}%" if cy is not None else "無月營收",
            bool(cy is not None and cy < 0))
        cl_qoq = fn.get("cl_qoq")
        add("在手訂單／預收轉弱", "合約負債季減超過 15% 且未見營收同步放大",
            f"最新季增 {cl_qoq:+}%" if cl_qoq is not None else "未揭露或無資料",
            bool(cl_qoq is not None and cl_qoq <= -15))
        if d.get("consensus_cagr") is not None:
            add("成長預期高於法人共識", "反推 DCF 市場隱含成長高於法人預估 10 個百分點以上",
                f"隱含 {d.get('implied')}% vs 法人 {d['consensus_cagr']}%" if d.get("implied") is not None else "無",
                bool(d.get("implied") is not None and d["implied"] - d["consensus_cagr"] >= 10))
        else:
            add("缺乏近期法人追蹤", "超過半年無法人預估更新，改盯單月營收與季財報",
                f"最近預估日 {(c.get('ua') or {}).get('est_date') or '無'}", True)
    elif cls == "景氣循環":
        cyc = fn.get("cycle")
        add("庫存堆積警戒", "存貨年增 > 5% 且存銷比同步走升（階段 3 高峰警訊）",
            f"{cyc['stage']}（{cyc['basis']}）" if cyc else "季財報不足 5 季",
            bool(cyc and "警戒" in cyc["stage"]))
        add("低本益比高峰陷阱", f"本益比落至{p.get('span_label') or '可用期間'}第 20 百分位以下（常對應獲利高峰而非便宜）",
            f"第 {p['pct']} 百分位（{p['pe']} 倍）" if p.get("zone") else "無本益比歷史",
            bool(not p.get("insufficient_history") and p.get("zone") and p["pct"] <= 20))
        add("營收年增反轉", "累計月營收年增轉負（< 0%）",
            f"{rev.get('month', '')} 累計年增 {cy:+}%" if cy is not None else "無月營收",
            bool(cy is not None and cy < 0))
    elif cls == "轉機":
        ttm = c.get("ttm_eps")
        add("轉盈進度落後", "近四季 EPS 仍未轉正（<= 0）",
            f"近四季 EPS {ttm}" if ttm is not None else "無資料",
            bool(ttm is not None and ttm <= 0))
        fcf = fn.get("fcf")
        add("現金流未改善", "近四季自由現金流仍為負值",
            f"{fcf['fcf']:,.0f} 仟元（{fcf['period']}）" if fcf else "無資料",
            bool(fcf and fcf["fcf"] <= 0))
        add("散戶融資過熱", "融資餘額 5 日暴增 >= 20%",
            f"融資 5 日 {mg5:+}%" if mg5 is not None else "無融資資料",
            bool(mg5 is not None and mg5 >= 20))
    else:
        ttm = c.get("ttm_eps")
        add("獲利轉虧", "近四季 EPS 轉為負數", f"近四季 EPS {ttm}" if ttm is not None else "無資料",
            bool(ttm is not None and ttm <= 0))
        add("營收衰退", "累計月營收年增轉負", f"累計年增 {cy:+}%" if cy is not None else "無月營收",
            bool(cy is not None and cy < 0))

    # 共通技術與籌碼破位線
    add("長線趨勢與外資同步轉弱", "股價跌破年線（240 日均線）且外資近 20 日賣超",
        f"距年線 {vs_ma240:+}%、外資 20 日 {f20:+,} 張" if (vs_ma240 is not None and f20 is not None) else "日 K 或法人資料不足",
        bool(vs_ma240 is not None and vs_ma240 < 0 and f20 is not None and f20 < 0))
    return out


def plain_view(c: dict, m: dict | None = None) -> dict:
    """完全小白版：30 秒白話摘要＋5 大面向狀態燈號＋好消息／要注意（嚴格不含買賣字眼）。"""
    cls = (c.get("lynch") or {}).get("class", "無法判斷")
    d = c.get("dcf") or {}
    p = c.get("pe_pos") or {}
    rev = c.get("revenue") or {}
    unc = c.get("uncertainty") or {"level": "高"}
    fn = c.get("fin") or {}
    checks = {x["name"]: x for x in (c.get("checks") or [])}

    cls_plain = {
        "快速成長": "高速成長型公司", "穩健成長": "穩健成長型公司", "緩慢成長": "成熟慢速型公司",
        "景氣循環": "景氣循環型公司（獲利大起大落）", "轉機": "虧轉盈觀察中的轉機公司",
        "無法判斷": "資料還不夠齊全的公司",
    }.get(cls, cls)

    # 價位溫度
    imp, cons = d.get("implied"), d.get("consensus_cagr")
    if cls == "轉機":
        temp, temp_why = "難以用本益比估", "公司近兩年曾虧損，要看能不能穩定轉賺錢"
    elif cls == "景氣循環":
        if p.get("insufficient_history"):
            sp = p.get("span_label") or f"{p.get('from', '')}～{p.get('to', '')}"
            temp, temp_why = "歷史資料不足（不評貴賤）", f"循環股本益比歷史僅 {sp}，不足 3 年，無法判斷高低循環位階"
        elif p.get("zone") == "歷史下緣":
            temp, temp_why = "循環高檔警戒", "循環股本益比很低時，常代表景氣在高峰附近"
        elif p.get("zone") == "歷史上緣":
            temp, temp_why = "循環谷底區", "循環股本益比偏高時，常在獲利低谷附近，需搭配庫存與報價看"
        else:
            sp = p.get("span_label") or "歷史區間"
            temp, temp_why = "循環中間區", f"本益比在{sp}中間，配合存貨循環與報價觀察"
    elif imp is not None and cons is not None:
        gap = cons - imp
        if gap >= 10:
            temp, temp_why = "相對偏低區", f"股價隱含成長 {imp}%，低於分析師預期 {cons}%"
        elif gap <= -10:
            temp, temp_why = "相對偏貴區", f"股價已反映 {imp}% 成長，高於分析師預期 {cons}%"
        else:
            temp, temp_why = "合理中間區", f"股價隱含成長 {imp}%，和分析師預期 {cons}% 接近"
    elif p.get("zone"):
        sp = p.get("span_label") or f"{p.get('from', '')}～{p.get('to', '')}"
        if p.get("insufficient_history"):
            temp = "歷史資料不足（不評貴賤）"
            temp_why = f"本益比歷史資料只有 {sp}，不足 3 年，無法據此判斷目前偏便宜或偏貴"
        else:
            mp = {"歷史下緣": ("歷史偏低區", f"本益比在{sp}相對偏低（第 {p['pct']} 百分位），但缺分析師預估"),
                  "歷史上緣": ("歷史偏貴區", f"本益比在{sp}相對偏高（第 {p['pct']} 百分位），且缺分析師預估"),
                  "中間區間": ("歷史中間區", f"本益比落在{sp}中間（第 {p['pct']} 百分位），缺分析師預估")}
            temp, temp_why = mp[p["zone"]]
    else:
        temp, temp_why = "較難估算", "缺少近期分析師預估與足夠的歷史本益比"

    # 5 大面向狀態（good / neutral / warn / na）
    def st(ok):
        return "good" if ok is True else "warn" if ok is False else "na"

    # 1. 賺錢能力
    c_prof, c_core = checks.get("近四季獲利為正", {}), checks.get("本業為主", {})
    if c_prof.get("ok") is False:
        p1 = ("warn", "最近四季還在虧錢")
    elif c_prof.get("ok") is True and c_core.get("ok") is False:
        p1 = ("neutral", "有賺錢，但有超過兩成來自業外，本業純度要再確認")
    elif c_prof.get("ok") is True:
        p1 = ("good", f"最近四季有賺錢（{c_prof.get('value', '')}）")
    else:
        p1 = ("na", "缺獲利資料")

    # 2. 成長動能
    cy = rev.get("cum_yoy")
    c_gr = checks.get("法人預估成長 10% 以上", {})
    if cy is not None and cy > 0 and c_gr.get("ok") is True:
        p2 = ("good", f"今年累計營收成長 {cy:+}%，分析師也預估能成長 {cons}%")
    elif cy is not None and cy > 0:
        p2 = ("neutral", f"今年累計營收比去年增加 {cy:+}%" + ("，但沒有近期分析師預估" if cons is None else ""))
    elif cy == 0:
        p2 = ("neutral", "今年累計營收與去年持平")
    elif cy is not None and cy < 0:
        p2 = ("warn", f"今年累計營收比去年減少 {abs(cy):.1f}%")
    else:
        p2 = ("na", "累計營收年增資料不足")

    # 3. 價位高低
    if temp in ("相對偏低區", "歷史偏低區"):
        p3 = ("good", temp_why)
    elif temp in ("相對偏貴區", "歷史偏貴區", "循環高檔警戒"):
        p3 = ("warn", temp_why)
    elif temp in ("合理中間區", "歷史中間區", "循環中間區", "循環谷底區"):
        p3 = ("neutral", temp_why)
    else:
        p3 = ("na", temp_why)

    # 4. 大戶態度
    c_f, c_m = checks.get("外資近 20 日買超", {}), checks.get("主力近 20 日集中", {})
    if c_f.get("ok") is True and c_m.get("ok") is True:
        p4 = ("good", "近一個月外資與主要大戶偏向買進")
    elif c_f.get("ok") is False and c_m.get("ok") is False:
        p4 = ("warn", "近一個月外資與主要大戶偏向賣出")
    elif c_f.get("ok") is None or c_m.get("ok") is None:
        p4 = ("na", "法人或分點資料不齊，沒檢查外資和大戶方向是否一致")
    else:
        p4 = ("neutral", "外資與大戶動向分歧，沒有明顯一致方向")

    # 5. 財務與風險安全
    c_mg, c_ma = checks.get("融資沒有暴增", {}), checks.get("股價在年線之上", {})
    fcf = fn.get("fcf")
    warns = []
    if c_mg.get("ok") is False:
        warns.append("近期借錢買股（融資）暴增")
    if fcf and fcf["fcf"] <= 0:
        warns.append("近四季自由現金流為零或負數")
    if c_ma.get("ok") is False:
        warns.append("股價目前在近一年平均價（年線）下方")
    if unc["level"] in ("高", "極高"):
        warns.append(f"估值不確定性{unc['level']}")
    missing = [label for label, check in (("融資", c_mg), ("年線（需 240 日股價）", c_ma))
               if check.get("ok") is None]
    if not fcf:
        missing.append("自由現金流")
    if p4[0] == "na":
        missing.append("外資與大戶方向")
    if missing:
        p5 = ("warn" if warns else "na", "；".join(warns + ["缺資料，沒檢查" + "、".join(missing)]))
    elif not warns:
        p5 = ("good", "融資近 5 日增幅未達 20%，股價在年線上。這兩項不能代表整體安全。")
    elif len(warns) >= 2:
        p5 = ("warn", "；".join(warns[:2]))
    else:
        p5 = ("neutral", warns[0])

    pillars = [
        {"name": "賺錢能力", "status": p1[0], "text": p1[1]},
        {"name": "成長動能", "status": p2[0], "text": p2[1]},
        {"name": "價位高低", "status": p3[0], "text": p3[1]},
        {"name": "大戶態度", "status": p4[0], "text": p4[1]},
        {"name": "安全與風險", "status": p5[0], "text": p5[1]},
    ]

    good, watch = [], []
    ttm_v = c.get("ttm_eps")
    if c_prof.get("ok") is True and (ttm_v is None or ttm_v >= 1.0):
        good.append(f"近四季有穩定獲利（{c_prof['value']}）")
    if cy is not None and cy > 0:
        good.append(f"今年累計營收年增 {cy:+}%")
    if cons is not None and cons >= 10:
        good.append(f"分析師預估未來獲利年化成長 {cons}%")
    if p3[0] == "good":
        good.append(f"價位落在{temp}（{temp_why}）")
    if c_f.get("ok") is True:
        good.append("外資近 20 日站在買方")
    if fn.get("cl_qoq") is not None and fn["cl_qoq"] >= 10:
        good.append(f"客戶先付的訂金單季增加 {fn['cl_qoq']:+}%")

    if unc["level"] in ("高", "極高"):
        watch.append(f"這檔不確定性{unc['level']}：{unc['reasons'][0]}")
    if c_prof.get("ok") is False:
        watch.append("最近四季處於虧損狀態")
    if cy is not None and cy < 0:
        watch.append(f"今年累計營收比去年少 {abs(cy):.1f}%")
    if p3[0] == "warn":
        watch.append(f"價位偏緊：{temp_why}")
    if c_ma.get("ok") is False:
        watch.append("股價跌破年線，長線趨勢偏弱")
    if c_f.get("ok") is False:
        watch.append("外資近 20 日站在賣方")
    if c_mg.get("ok") is False:
        watch.append("短線融資增加太快，籌碼較凌亂")
    if fn.get("cycle") and "警戒" in fn["cycle"]["stage"]:
        watch.append(f"庫存偏高訊號：{fn['cycle']['stage']}")

    headline = f"屬於{cls_plain}，目前價位在「{temp}」，資料不確定性「{unc['level']}」。"
    if good:
        headline += f"亮點是{good[0]}。"
    if watch:
        headline += f"主要需留意{watch[0]}。"
    return {
        "headline": headline, "valuation_temp": temp, "valuation_why": temp_why,
        "pillars": pillars, "good": good[:3], "watch": watch[:3],
    }


def _peer_growth_samples(store: Store, industry: str | None) -> list[float]:
    if not industry:
        return []
    rev_date = store.latest_date("revenue")
    if not rev_date:
        return []
    return [
        float(r["cum_yoy"])
        for r in store.db.execute("SELECT cum_yoy FROM revenue WHERE date=? AND industry=?", (rev_date, industry))
        if r["cum_yoy"] is not None
    ]


def _load_regime_context() -> dict | None:
    snap_f = PRIVATE / "data" / "regime_snapshot.json"
    if not snap_f.exists():
        return None
    try:
        j = json.loads(snap_f.read_text(encoding="utf-8"))
        return j.get("synthesis")
    except Exception:
        return None


def evaluate_card_completeness(c: dict, m: dict | None) -> dict:
    """必填欄位契約檢查：明確列出體檢卡缺失項（gaps[]）與 complete/incomplete 狀態，絕不偽裝完整。"""
    code = c.get("code") or ""
    d = c.get("dcf") or {}
    p = c.get("pe_pos") or {}
    rev = c.get("revenue") or {}
    required_checks = [
        ("close", "最新收盤價", c.get("close") is not None, "執行 holdings.update 同步行情"),
        ("ma240", "240 日還原年線", _mv(m, "vs_ma240") is not None, f"執行 python -X utf8 -m holdings.card {code} --ensure-k 補齊 13 個月公開日 K"),
        ("earnings", "近四季獲利（EPS／季報）", (c.get("ttm_eps") is not None) or bool(c.get("fin_market")), "執行 holdings.fundamentals --sync 同步全市場季報"),
        ("revenue", "最新月營收與年增率", rev.get("cum_yoy") is not None, "執行 holdings.update 更新月營收"),
        ("pe_pos", "本益比歷史河流圖位置", bool(p.get("zone")), f"執行 card {code} --fetch --no-ua 補 5 年本益比歷史"),
        ("insti", "三大法人近 20 日籌碼", _mv(m, "foreign_20d") is not None, "執行 holdings.update 補齊法人籌碼"),
        ("margin", "融資餘額 5 日變動", _mv(m, "margin_5d_pct") is not None, "執行 holdings.update 補齊融資融券"),
        ("forward_growth", "法人前瞻成長基準", (d.get("consensus_cagr") is not None) or bool((c.get("ua_market") or {}).get("eps_growth_est")), "執行 ua_sync --tables-only 或 --phase1a 同步優分析全市場快速選股整表"),
        ("football", "估值足球場區間", bool(c.get("football")), "需收盤價搭配本益比／DCF 基準"),
        ("industry_bench", "同產業中位數對照", bool(c.get("industry_bench")), "需本機全市場月營收與產業分類"),
    ]
    gaps = [
        {"field": fld, "label": lbl, "hint": hint}
        for fld, lbl, ok, hint in required_checks
        if not ok
    ]
    covered = len(required_checks) - len(gaps)
    pct_val = round(covered / len(required_checks) * 100.0, 1)
    # 覆蓋 >= 8/10（80%）且核心收盤＋獲利＋營收皆在即為 complete，否則誠實標示 incomplete
    core_missing = {g["field"] for g in gaps} & {"close", "earnings", "revenue"}
    status = "complete" if (covered >= 8 and not core_missing) else "incomplete"
    return {
        "status": status,
        "covered": covered,
        "total": len(required_checks),
        "completeness_pct": pct_val,
        "gaps": gaps,
    }


def ensure_stock_daily_k(
    store: Store,
    code: str,
    *,
    months: int = 13,
    src=None,
    log=print,
) -> int:
    """按需為非持股補抓近 N 個月官方日 K（補滿 240 日還原年線）與近兩年上市櫃除權息／分割係數。"""
    from .sources import MarketSource, PublicDataError
    from .update import month_starts

    code = str(code).strip()
    today_d = dt.date.today()
    src = src or MarketSource(today=today_d)
    nm = store.names().get(code) or {}
    mkt = nm.get("market")
    if mkt not in ("sii", "otc"):
        return 0
    have = {r["date"][:7] for r in store.series("prices", code, months * 24 + 40)}
    cur_ym = today_d.strftime("%Y-%m")
    added = 0
    for m0 in month_starts(today_d, months):
        ym = m0.strftime("%Y-%m")
        if ym in have and ym != cur_ym:
            continue
        rows = src.stock_month(code, mkt, m0)
        if rows:
            added += store.upsert("prices", rows)
    # 順帶補近兩年除權息／分割係數（防新補非持股日 K 缺還原係數）
    y_start = dt.date(today_d.year - 1, 1, 1)
    try:
        ex_rows = [r for r in src.exright_range(mkt, y_start, today_d) if r["code"] == code]
        sp_rows = [r for r in src.split_range(mkt, y_start, today_d) if r["code"] == code]
        if ex_rows:
            store.upsert("crash_adj", ex_rows)
        if sp_rows:
            store.upsert("crash_adj", sp_rows)
    except PublicDataError:
        pass
    if added:
        log(f"[ensure-k] {code} ({mkt}) 已補齊 {added} 筆官方日 K")
    return added


def build_card(
    code: str,
    store: Store | None = None,
    ua: dict | None = None,
    m: dict | None = None,
    ind_cache: dict | None = None,
    *,
    allow_ua: bool = True,
    ua_tables_dir: Path | None = None,
    ua_extras_dir: Path | None = None,
) -> dict:
    store = store or Store()
    c = _card(code, store, ua, allow_ua=allow_ua)
    if getattr(store, "public_only", False):
        c["public_only"] = True
    ind = c.get("industry")
    if ind:
        if ind_cache is not None:
            if ind not in ind_cache:
                ind_cache[ind] = industry_benchmark(store, ind)
            c["industry_bench"] = ind_cache[ind]
        else:
            c["industry_bench"] = industry_benchmark(store, ind)
    else:
        c["industry_bench"] = None
    c["pb_pos"] = pb_position(store, code)
    c["fin"] = fin_section(store, code)
    # 5.0 全市場基本面補充（即使無優分析共識與個股 fin，也能由 fin_market 補齊 TTM EPS、本業純度、三率、杜邦與 F-Score）
    fm_rows = store.series("fin_market", code, 12)
    if fm_rows:
        from .fundamentals import _compute_single_fin_metrics
        fm = _compute_single_fin_metrics(fm_rows, store.series("fin", code, 8))
        c["fin_market"] = fm
        if c.get("ttm_eps") is None and fm.get("ttm_eps") is not None:
            c["ttm_eps"] = fm["ttm_eps"]
        if c.get("core_check") is None and fm.get("non_op_share_pct") is not None and fm.get("fin_quarter"):
            c["core_check"] = {
                "year": f"{fm['fin_quarter']} TTM",
                "eps": fm.get("ttm_eps"),
                "core": fm.get("core_purity_pct"),
                "non_op_pct": fm["non_op_share_pct"],
                "flag": bool(fm.get("non_op_trap")),
                "src": "MOPS 全市場彙總表（營業利益／稅前淨利口徑）",
            }
    # Phase 1a：若允許優分析層（非公開分享模式），於正式資料庫或顯式指定目錄時自動接入全市場 2 張整表與免費隨頁 3 件套
    # （隔離測試用的 :memory: 或暫存 tmp/*.db 預設不偷讀磁碟 private/ua_data/，確保離線測試 100% 確定性）
    is_default_db = (str(store.path) != ":memory:") and (Path(store.path).resolve() == DEFAULT_DB.resolve())
    if allow_ua and (ua_tables_dir is not None or is_default_db):
        t_dir = ua_tables_dir if ua_tables_dir is not None else MARKET_TABLES_DIR
        ua_mkt = load_ua_market_row(code, tables_dir=t_dir)
        if ua_mkt:
            c["ua_market"] = ua_mkt
            # 僅當查無單股詳細共識（ua is None 且 c["ua"] is None）時，以快速選股整表跨年預估成長率補位；
            # 若單股共識已存在但過期或明確無預估，尊重單股檢查不強行覆寫 consensus_cagr。
            d_cur = c.get("dcf")
            if (
                ua is None
                and c.get("ua") is None
                and isinstance(d_cur, dict)
                and d_cur.get("consensus_cagr") is None
                and ua_mkt.get("eps_growth_cagr_est") is not None
            ):
                d_cur["consensus_cagr"] = ua_mkt["eps_growth_cagr_est"]
                yrs_s = "～".join([ua_mkt["eps_growth_cagr_years"][0], ua_mkt["eps_growth_cagr_years"][-1]]) if ua_mkt.get("eps_growth_cagr_years") else ""
                d_cur["consensus_source"] = f"優分析快速選股整表（{yrs_s} EPS 預估成長率幾何平均，粗篩參考）"
                cls_now = (c.get("lynch") or {}).get("class")
                c["verdict"] = judge(
                    cls_now, d_cur.get("implied"), d_cur["consensus_cagr"],
                    (c.get("lynch") or {}).get("past_cagr"), (c.get("revenue") or {}).get("cum_yoy"),
                    True, c.get("pe_pos"), (c.get("forward") or {}).get("peg"),
                )
    if allow_ua and (ua_extras_dir is not None or is_default_db):
        e_dir = ua_extras_dir if ua_extras_dir is not None else EXTRAS_DIR
        ua_ext = load_ua_extras(code, extras_dir=e_dir)
        if ua_ext:
            c["ua_extras"] = ua_ext
    add_checks(c, m)
    c["uncertainty"] = uncertainty_rating(c, m)
    c["football"] = valuation_football_field(c, store, m)
    c["sensitivity"] = dcf_sensitivity(c)
    c["kill_switches"] = kill_switches(c, m)
    # 台股免費微結構摘要（分點交易性格預警 ＋ 處置／注意累計狀態，純讀本機 DB 零連網）
    micro: dict = {}
    if isinstance(m, dict) and m.get("branch_style"):
        bs = m["branch_style"]
        micro["branch_style"] = {
            "date": bs.get("date"),
            "overnight_buy_pct": bs.get("overnight_buy_pct"),
            "overnight_vol_ratio_pct": bs.get("overnight_vol_ratio_pct"),
            "position_buy_pct": bs.get("position_buy_pct"),
            "retail_buy_pct": bs.get("retail_buy_pct"),
            "hedging_buy_pct": bs.get("hedging_buy_pct"),
            "overnight_brokers": bs.get("overnight_brokers") or [],
            "alerts": bs.get("alerts") or [],
        }
    try:
        from .deep_events import query_governance_and_events
        gov_c = query_governance_and_events(store, code=code)
        if gov_c.get("disposition_flag_code") and gov_c.get("disposition_flag_code") != "normal":
            micro["disposition_flag_code"] = gov_c["disposition_flag_code"]
            micro["disposition_status"] = gov_c.get("disposition_status")
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as err:
        _ = err
    if micro:
        c["microstructure"] = micro
    c["plain"] = plain_view(c, m)
    comp = evaluate_card_completeness(c, m)
    c["completeness"] = comp
    c["completeness_status"] = comp["status"]
    c["completeness_pct"] = comp["completeness_pct"]
    c["gaps"] = comp["gaps"]

    # 4.0 因果認知升級：商業模式本體論適配 × DCF 參數定錨、終值比重、邊際彈性與 Base-Rate 檢驗
    cls = (c.get("lynch") or {}).get("class", "無法判斷")
    bm = classify_business_model(code, ind, cls, c.get("fin"))
    c["business_model"] = bm

    d = c.get("dcf") or {}
    base_eps = d.get("base_eps")
    base_how = d.get("base_how") or ""
    g2_pct = d.get("g6_10") or (5.0 if cls == "快速成長" else 2.0)
    # 若無優分析共識但有交易所正本益比，以現時隱含近四季 EPS 進行公開透明試算
    if base_eps is None and c.get("close") and not c.get("public_only"):
        p_now = (c.get("pe_pos") or {}).get("pe") or _mv(m, "pe")
        if p_now and p_now > 0:
            base_eps = round(c["close"] / p_now, 2)
            base_how = f"無法人預估，由最新收盤÷交易所本益比（{p_now} 倍）推算近四季 EPS"

    if d.get("consensus_cagr") is not None:
        g1_anchor, g1_src = d["consensus_cagr"], "近期法人共識年化預估"
    elif d.get("implied") is not None:
        g1_anchor, g1_src = d["implied"], "市場反推隱含成長率（無法人共識基準）"
    elif d.get("past_cagr") is not None:
        g1_anchor, g1_src = d["past_cagr"], "過去 3 年實際 EPS 複合成長"
    elif (c.get("revenue") or {}).get("cum_yoy") is not None:
        g1_anchor, g1_src = max(-10.0, min(30.0, c["revenue"]["cum_yoy"])), "最新累計月營收年增（夾在 -10%～30% 試算）"
    else:
        g1_anchor, g1_src = 8.0, "缺少成長基準，預設 8% 僅供邊際彈性示範"

    c["dcf_causal"] = dcf_causal_probe(
        code=code,
        close=c.get("close"),
        base_eps=base_eps,
        base_how=base_how,
        lynch_class=cls,
        industry=ind,
        g1_anchor_pct=g1_anchor,
        g1_anchor_source=g1_src,
        g2_pct=g2_pct,
        r_pct=R * 100.0,
        gt_pct=GT * 100.0,
        implied_pct=d.get("implied"),
        business_model=bm,
        peer_growth_samples=_peer_growth_samples(store, ind),
        regime_context=None if getattr(store, "public_only", False) else _load_regime_context(),
        roic_pct=(c.get("fin_market") or {}).get("roic_approx_pct"),
    )
    return c


def _derive_public_eps_and_lynch(
    code: str,
    store: Store,
    close: float | None,
    pe_now: float | None,
    pb: float | None,
    industry: str | None,
    cum_yoy: float | None,
) -> tuple[dict, float | None, str, float | None]:
    """無優分析私人快取（ua=None）時，由本機公開 MOPS 財報（fin_market）與月營收推導林區分類與公開實績基期 EPS。"""
    from .fundamentals import _compute_single_fin_metrics, _consecutive_4_rows

    fm_rows = store.series("fin_market", code, 16)
    fm = _compute_single_fin_metrics(fm_rows, store.series("fin", code, 8)) if fm_rows else {}
    ttm_eps = fm.get("ttm_eps")
    base_how = f"公開財報近四季 TTM EPS（{fm.get('fin_quarter')}，MOPS 全市場彙總）" if ttm_eps is not None else ""

    # 嘗試組裝年度／跨年滾動實際 EPS 供林區分類與循環股多期平均使用
    synth_eps: dict[str, float] = {}
    if fm_rows:
        by_q = {r["date"]: r for r in fm_rows}
        last_q = fm_rows[-1]["date"]
        # 往回取最多 4 組連續四季（T, T-4, T-8, T-12）近似近 4 年滾動實績
        yr_num = int(last_q[:4])
        for k_idx, off in enumerate((-12, -8, -4, 0)):
            r4 = _consecutive_4_rows(by_q, last_q, offset=off)
            if len(r4) == 4 and all(x.get("eps_q") is not None for x in r4):
                synth_eps[str(yr_num - 3 + k_idx)] = round(sum(x["eps_q"] for x in r4), 2)
        if not synth_eps:
            # 退而取已有 Q4 全年累計 eps_ytd
            for r in fm_rows:
                if r["date"].endswith("Q4") and r.get("eps_ytd") is not None:
                    synth_eps[r["date"][:4]] = round(float(r["eps_ytd"]), 2)

    if ttm_eps is None and close and pe_now and pe_now > 0 and not getattr(store, "public_only", False):
        ttm_eps = round(close / pe_now, 2)
        base_how = f"最新收盤÷交易所本益比（{pe_now} 倍）推算近四季 EPS"

    bm = classify_business_model(code, industry)
    # 若有足夠多年實績，直接走標準 classify
    if len(synth_eps) >= 2:
        lyn = classify(synth_eps, industry, pb, code, allow_override=not getattr(store, "public_only", False))
        if lyn["class"] == "無法判斷" and ttm_eps is not None and ttm_eps > 0 and cum_yoy is not None:
            cls_fb = "快速成長" if cum_yoy >= 20 else ("穩健成長" if cum_yoy >= 10 else "緩慢成長")
            lyn = {
                "class": cls_fb,
                "why": [f"公開實績近四季 EPS {ttm_eps} 元為正，無法人預估，依累計營收年增 {cum_yoy:+.1f}% 歸入公開版{cls_fb}"],
                "tags": ["公開資料模式：無優分析法人預估快取，估值區間以公開實績與反推 DCF 呈現"],
                "past_cagr": lyn.get("past_cagr"),
                "fwd_cagr": None,
            }
        else:
            lyn["tags"].append("公開資料模式：依 MOPS 公開歷史財報推導（無法人共識快取）")
    else:
        # 季數不足 8 季時，依商業模式、正負獲利與累計營收客觀歸類
        why, tags = [], ["公開資料模式：無優分析法人預估快取，採 MOPS 公開實績與月營收歸類"]
        if bm["id"] == "commodity_cyclical":
            cls_fb = "景氣循環"
            why.append(f"商業模式屬標準品景氣循環（{bm['match_reason']}）")
        elif ttm_eps is not None and ttm_eps <= 0:
            cls_fb = "轉機" if (cum_yoy is not None and cum_yoy > 0) else "無法判斷"
            why.append(f"近四季 TTM EPS {ttm_eps} 元為負" + (f"，惟累計營收年增 {cum_yoy:+.1f}% 列轉機觀察" if cls_fb == "轉機" else ""))
        elif ttm_eps is not None and ttm_eps > 0 and cum_yoy is not None:
            cls_fb = "快速成長" if cum_yoy >= 20 else ("穩健成長" if cum_yoy >= 10 else "緩慢成長")
            why.append(f"公開實績近四季 EPS {ttm_eps} 元，累計營收年增 {cum_yoy:+.1f}%（無法人預估，依公開實績歸類）")
        else:
            cls_fb = "無法判斷"
            why.append("公開財報與本益比資料不足，尚無法判定林區分類")
        if pb is not None and 0 < pb < 1:
            tags.append(f"股價淨值比 {pb} 低於 1：可能是資產股，要人工看有沒有隱藏資產與催化劑")
        ov = (json.loads(OVERRIDE_F.read_text(encoding="utf-8")) if not getattr(store, "public_only", False) and OVERRIDE_F.exists() else {}).get(code or "")
        if ov:
            tags.insert(0, f"自動判斷是{cls_fb}，人工指定改為{ov['class']}")
            cls_fb, why = ov["class"], [ov.get("why", "人工指定")]
        lyn = {"class": cls_fb, "why": why, "tags": tags, "past_cagr": None, "fwd_cagr": None}

    # 景氣循環股若有 >=3 期實績則取平均基期，否則用 ttm_eps 並附循環提醒
    act_vals = [v for _, v in sorted((int(k), v) for k, v in synth_eps.items() if k.isdigit())]
    if lyn["class"] == "景氣循環" and len(act_vals) >= 3:
        pos_avg = round(sum(act_vals[-5:]) / len(act_vals[-5:]), 2)
        base_eps = pos_avg if pos_avg > 0 else ttm_eps
        base_how = f"公開財報近 {len(act_vals[-5:])} 期平均 EPS（循環股平滑基期）"
    else:
        base_eps = ttm_eps

    return lyn, base_eps, base_how, ttm_eps


def _card(code: str, store: Store | None = None, ua: dict | None = None, *, allow_ua: bool = True) -> dict:
    store = store or Store()
    nm = store.names().get(code, {})
    px = store.unified_prices(code, 1)
    close = px[-1]["close"] if px else None
    per = store.series("per", code, 1)
    pb = per[-1]["pb"] if per else None
    pe_latest = per[-1]["pe"] if per else None
    rv = store.series("revenue", code, 1)
    rev = rv[-1] if rv else None
    if allow_ua:
        ua = ua if ua is not None else latest_ua(code)
    else:
        ua = None
    card = {"code": code, "name": nm.get("name", "").rstrip("*"), "market": nm.get("market"),
            "close": close, "close_date": px[-1]["date"] if px else None, "close_src": px[-1]["src"] if px else None,
            "industry": rev["industry"] if rev else None, "generated": dt.date.today().isoformat(),
            "params": {"discount": R * 100, "terminal": GT * 100}}
    if rev:
        card["revenue"] = {"month": rev["date"], "yoy": round(rev["yoy"], 1) if rev["yoy"] is not None else None,
                           "cum_yoy": round(rev["cum_yoy"], 1) if rev["cum_yoy"] is not None else None,
                           "src": rev["src"]}
    if not ua:
        card["ua"] = None
        card["pe_pos"] = pe_position(store, code)
        pe_ref = (card["pe_pos"] or {}).get("pe") or pe_latest
        cum_yoy_v = (card.get("revenue") or {}).get("cum_yoy")
        lyn, base, base_how, ttm_pub = _derive_public_eps_and_lynch(
            code, store, close, pe_ref, pb, card["industry"], cum_yoy_v
        )
        card["lynch"] = lyn
        card["ttm_eps"] = ttm_pub
        cls = lyn["class"]
        if cls == "轉機":
            card["dcf"] = {"note": "轉機股基期虧損，反推 DCF 不適用"}
            implied = None
        elif base and base > 0:
            g2 = G2_HIGH if cls == "快速成長" else G2_LOW
            implied = implied_growth(close, base, g2) if close else None
            stress = implied_growth(close, base, G2_LOW) if (close and g2 != G2_LOW) else None
            bm_tmp = classify_business_model(code, card["industry"], cls)
            fcf_imp = _implied_growth_fcf_calibrated(close, base, g2, R, GT, business_model_id=bm_tmp["id"]) if close else None
            card["dcf"] = {
                "base_eps": base,
                "base_how": base_how or "公開實績基期",
                "g6_10": g2 * 100,
                "implied": implied,
                "implied_if_g6_10_2pct": stress,
                "implied_fcf_calibrated": fcf_imp,
                "consensus_cagr": None,
                "past_cagr": lyn.get("past_cagr"),
                "note": "公開實績基期（無優分析法人預估）：快速成長 g2=5%，其他 2%",
            }
        else:
            card["dcf"] = None
            implied = None
        card["forward"] = {"eps": None, "how": "", "fpe": None, "peg": None}
        card["verdict"] = judge(cls, implied, None, lyn.get("past_cagr"), cum_yoy_v, False, card["pe_pos"], None)
        return card
    eps = ua.get("eps") or {}
    has_cons = bool(ua.get("est_date")) and any(k.endswith("f") for k in eps)
    stale = None
    if has_cons:
        age = (dt.date.today() - dt.date.fromisoformat(ua["est_date"])).days
        if age > 183:  # 超過半年沒更新的法人預估不拿來判定（跟提醒的 ua_stale 同一條線）
            stale, has_cons = age, False
    card["ua"] = {"asof": ua.get("_asof"), "est_date": ua.get("est_date"), "src": ua.get("src"), "eps": eps,
                  "core_eps": ua.get("core_eps"), "nav_class": ua.get("nav_class"),
                  "nav_primary": ua.get("nav_primary"), "cycle_stage": ua.get("cycle_stage"),
                  "nav_src": ua.get("nav_src"), "source_tier": TIER_UA_DATA}
    lyn = classify(eps, card["industry"], pb, code)
    if ua.get("nav_class") or ua.get("cycle_stage"):
        lyn["tags"].insert(0, nav_tag(ua, lyn.get("class")))
    card["lynch"] = lyn
    cls = lyn["class"]

    # 每股參數：有法人用未來四季法人預估，沒有用近四季實際；景氣循環股用近 3～5 年平均（矛盾分析第 2 節）
    act, _ = split_years(eps)
    if cls == "景氣循環" and len(act) >= 3:
        base = round(sum(v for _, v in act[-5:]) / len(act[-5:]), 2)
        base_how = f"近 {len(act[-5:])} 年平均 EPS（循環股不抓高峰或谷底）"
    elif has_cons:
        _, fy = split_years(eps)
        base, base_how = fy[0][1], f"法人預估 {fy[0][0]} 年 EPS"
    else:
        base, base_how = trailing_eps(ua)
    g2 = G2_HIGH if cls == "快速成長" else G2_LOW
    implied = implied_growth(close, base, g2) if (close and base) else None
    stress = implied_growth(close, base, G2_LOW) if (close and base and g2 != G2_LOW) else None
    cons = lyn["fwd_cagr"] if has_cons else None
    card["dcf"] = {"base_eps": base, "base_how": base_how, "g6_10": g2 * 100, "implied": implied,
                   "implied_if_g6_10_2pct": stress, "consensus_cagr": cons, "past_cagr": lyn["past_cagr"],
                   "note": "第 6～10 年成長率：快速成長用 5%，其他 2%（方法庫第 19 節與矛盾分析第 1 節）"}
    if cls == "轉機":
        card["dcf"] = {"note": "轉機股基期虧損，反推 DCF 不適用"}
    fe, fe_how = forward_eps(ua) if has_cons else (None, "")
    fpe = round(close / fe, 1) if (close and fe and fe > 0) else None
    peg = round(fpe / cons, 2) if (fpe and cons and cons > 0) else None
    card["forward"] = {"eps": fe, "how": fe_how, "fpe": fpe, "peg": peg}
    card["ttm_eps"] = trailing_eps(ua)[0]
    card["pe_pos"] = pe_position(store, code)
    ce = ua.get("core_eps") or {}
    last = act[-1][0] if act else None
    if last and str(last) in ce and act[-1][1]:
        diff = round((act[-1][1] - ce[str(last)]) / abs(act[-1][1]) * 100, 1)
        card["core_check"] = {"year": last, "eps": act[-1][1], "core": ce[str(last)], "non_op_pct": diff,
                              "flag": abs(diff) > 20}
    card["verdict"] = judge(cls, implied, cons, lyn["past_cagr"], (card.get("revenue") or {}).get("cum_yoy"),
                            has_cons, card["pe_pos"], peg)
    if stale:
        card["verdict"].insert(0, f"法人預估已 {stale} 天沒更新（最近 {ua['est_date']}），不拿來判定，也不算法人成長率")
    if card.get("core_check", {}).get("flag"):
        cc = card["core_check"]
        card["verdict"].append(f"{cc['year']} 年業外佔 EPS {cc['non_op_pct']}%（超過 20%），估值要用本業 EPS {cc['core']} 再看一次")
    return card


def to_markdown(c: dict, mode: str = "standard") -> str:
    """產出三種讀者版本體檢卡：plain（完全小白）、standard（一般散戶）、pro（專業操盤手）。皆不含買賣字眼。"""
    na = lambda x: "—" if x is None else x
    disclaimer = "※ 免責聲明：本卡片純屬公開歷史資料與量化公式之客觀呈現，不含任何個人化買賣推介或單一價位預估，投資決策請自行獨立判斷。"

    if mode == "plain":
        pl = c.get("plain") or {}
        unc = c.get("uncertainty") or {}
        L = [f"## {c['code']} {c['name']} 白話重點卡（{c['generated']}）", ""]
        if c.get("close"):
            L.append(f"- 最新收盤：{c['close']} 元（{c['close_date']}）｜價位溫度：**{pl.get('valuation_temp', '—')}**｜不確定性：**{unc.get('level', '—')}**")
        L += ["", f"**30 秒重點**：{pl.get('headline', c.get('summary') or '資料不足')}", "", "**五大面向燈號**"]
        icon = {"good": "● 佳", "neutral": "◐ 中", "warn": "▲ 留意", "na": "－ 缺資料"}
        for p in pl.get("pillars") or []:
            L.append(f"- [{icon.get(p['status'], '－')}] **{p['name']}**：{p['text']}")
        L += ["", "**好消息（最多 3 點）**"] + [f"- {x}" for x in (pl.get("good") or ["目前沒有明顯亮點項目"])]
        L += ["", "**要注意的事（最多 3 點）**"] + [f"- {x}" for x in (pl.get("watch") or ["目前無明顯警訊"])]
        ff = c.get("football")
        if ff:
            L += ["", f"**價位對照（目前股價 {ff['current']} 元）**"]
            for b in ff["bars"][:3]:
                L.append(f"- {b['label']}：{b['low']} ～ {b['high']} 元（中位 {b['mid']} 元）")
        L += ["", disclaimer]
        return "\n".join(L)

    L = [f"## {c['code']} {c['name']} 體檢卡（{c['generated']}｜{'專業操盤版' if mode == 'pro' else '標準散戶版'}）", ""]
    comp = c.get("completeness")
    if comp and comp.get("status") == "incomplete":
        miss_lbls = "、".join(g["label"] for g in comp.get("gaps") or [])
        L.append(
            f"- 【資料完整度警示：`incomplete`（{comp['covered']}/{comp['total']} 項，{comp['completeness_pct']}%）】"
            f"缺項：{miss_lbls}"
        )
    elif comp:
        L.append(f"- 資料完整度：`complete`（{comp['covered']}/{comp['total']} 項，{comp['completeness_pct']}%）")
    if c.get("close"):
        L.append(f"- 收盤 {c['close']}（{c['close_date']}，{c['close_src']}）")
    if c.get("industry"):
        ib = c.get("industry_bench")
        ib_txt = f"（同產業 {ib['count']} 家：累計營收年增中位 {na(ib['cum_yoy_median'])}%、本益比中位 {na(ib['pe_median'])} 倍）" if ib else ""
        L.append(f"- 產業：{c['industry']}{ib_txt}")
    ly = c["lynch"]
    unc = c.get("uncertainty") or {}
    L.append(f"- 林區分類：**{ly['class']}**；依據：{'；'.join(ly['why'])}")
    if unc:
        L.append(f"- 不確定性等級：**{unc['level']}**（{unc['note']}；因子：{'；'.join(unc.get('reasons') or [])}）")
    for t in ly.get("tags", []):
        L.append(f"  - {t}")
    if c.get("summary"):
        L += ["", f"**一句判讀**：{c['summary']}", "", "**10 項檢查**"]
        mark = {True: "✓", False: "✗", None: "－"}
        L += [f"- {mark[x['ok']]} {x['name']}：{x['value']}（{x['rule']}）" for x in c["checks"]]
        if c.get("pros") or c.get("cons"):
            L += ["", "**正方論點**"] + [f"- {x}" for x in c["pros"] or ["（無）"]]
            L += ["", "**反方論點**"] + [f"- {x}" for x in c["cons"] or ["（無）"]]
    L += ["", "**依方法判定**（只列方法的結果，買賣由你決定）"] + [f"- {v}" for v in c.get("verdict") or ["資料不足"]]
    d = c.get("dcf")
    ib = c.get("industry_bench") or {}
    if d and d.get("base_eps") is not None:
        L += ["", "**反推 DCF × 四基準線對照**（折現率 10%、永續 2%）",
              f"- 每股參數 {d['base_eps']}（{d['base_how']}），第 6～10 年 {d['g6_10']:.0f}%",
              f"- 市場隱含第 1～5 年成長 {na(d['implied'])}%" + (f"（第 6～10 年改 2% 時 {d['implied_if_g6_10_2pct']}%）" if d.get('implied_if_g6_10_2pct') is not None else ""),
              f"- 四基準線：法人預估年化 {na(d['consensus_cagr'])}%｜過去 3 年實際 {na(d['past_cagr'])}%｜"
              f"最新累計營收年增 {na((c.get('revenue') or {}).get('cum_yoy'))}%｜同產業中位數 {na(ib.get('cum_yoy_median'))}%"]
    ff = c.get("football")
    if ff:
        L += ["", f"**估值足球場區間對照**（目前股價 {ff['current']} 元，客觀區間參照）"]
        for b in ff["bars"]:
            L.append(f"- {b['label']}：{b['low']} ～ {b['high']} 元（中位 {b['mid']} 元；{b['note']}）")
    f = c.get("forward") or {}
    if f.get("fpe"):
        L.append(f"- 預估本益比 {f['fpe']} 倍（{f['how']} {f['eps']}）" + (f"，PEG {f['peg']}" if f.get("peg") else ""))
    p = c.get("pe_pos")
    if p and p.get("zone"):
        sp_pe = p.get("span_label") or f"{p.get('from', '')}～{p.get('to', '')}"
        L.append(f"- 本益比河流圖：{p['pe']} 倍，{sp_pe}第 {p['pct']} 百分位（10 百分位 {p['p10']}、中位數 {p['median']}、"
                 f"90 百分位 {p['p90']}；{p['from']}～{p['to']}，{p['src']}）")
    elif p:
        L.append(f"- 本益比河流圖：{p['note']}")
    pb = c.get("pb_pos")
    if pb and pb.get("zone"):
        sp_pb = pb.get("span_label") or f"{pb.get('from', '')}～{pb.get('to', '')}"
        L.append(f"- 股價淨值比位置：{pb['pb']} 倍，{sp_pb}第 {pb['pct']} 百分位（10 百分位 {pb['p10']}、中位數 {pb['median']}、90 百分位 {pb['p90']}）")
    u = c.get("ua")
    if u:
        L.append(f"- 法人共識：{u['src']}；最近法人預估日 {u.get('est_date') or '無'}")
    um = c.get("ua_market")
    if um:
        g_est = um.get("eps_growth_est") or {}
        g_txt = "、".join(f"{yr}: {val:+.1f}%" for yr, val in sorted(g_est.items())) if g_est else "無"
        ov = um.get("order_visibility") or {}
        L += [
            "",
            f"**優分析全市場整表補充**（{um.get('asof') or '—'}｜私人訂閱資料，嚴禁外流）",
            f"- 細產業分類：{um.get('sub_industry') or '—'}｜年度 EPS 增長率(估)：{g_txt}"
            + (f"（幾何平均 {um['eps_growth_cagr_est']:+.1f}%）" if um.get("eps_growth_cagr_est") is not None else ""),
        ]
        if ov:
            L.append(
                f"- 訂單能見度粗篩標籤（季報日 {ov.get('report_date') or '—'}）："
                f"月營收趨勢 {ov.get('rev_trend') or '—'}｜存貨季增 {na(ov.get('inv_qoq_pct'))}%｜"
                f"存銷比趨勢 {ov.get('inv_sales_trend') or '—'}｜合約負債佔營收 {na(ov.get('cl_to_rev_pct'))}%（季增 {na(ov.get('cl_qoq_pct'))}%）"
            )
    ue = c.get("ua_extras")
    if ue:
        L += ["", f"**優分析隨頁免費附帶補充**（{ue.get('asof') or '—'}｜私人訂閱資料）"]
        pp = ue.get("peer_pool") or {}
        if pp.get("peers") or pp.get("main_industry_peers"):
            L.append(f"- 細分同業池（{pp.get('main_industry') or '—'}）：直接同業 {', '.join(pp.get('peers') or [])}｜主產業同業 {', '.join(pp.get('main_industry_peers') or [])}")
        qs = (ue.get("questions") or {}).get("questions") or []
        gd = ue.get("guides") or {}
        if qs or gd:
            L.append(f"- ⚠️ {UNVERIFIED_AI_NOTICE}")
        if qs:
            L.append("- 關鍵查證提問（未核實）：" + "；".join(qs[:3]))
        if gd and gd.get("stages"):
            s1_names = [st.get("name") for st in (gd["stages"][0].get("steps") or [])[:5] if st.get("name")]
            if s1_names:
                L.append(f"- 結構研究步驟引導（共 {gd.get('total_steps', 0)} 步，前 5 步）：" + " → ".join(s1_names))
    fn = c.get("fin")
    if fn:
        L += ["", f"**季財報補充**（{fn['quarter']}，{fn['src']}；不進 10 項檢查）"]
        if fn.get("cycle"):
            L.append(f"- 存貨循環位置：**{fn['cycle']['stage']}**（{fn['cycle']['basis']}；{fn['cycle']['desc']}）")
        L.append("- 存銷比（期末存貨 ÷ 單季營收）：" + "、".join(f"{q} {na(v)}" for q, v in fn["inv_sales"])
                 + (f"；比去年同季 {fn['inv_sales_yoy']:+}" if fn.get("inv_sales_yoy") is not None else ""))
        L.append("- 合約負債佔單季營收：" + "、".join(f"{q} {na(v)}%" for q, v in fn["cl_pct"])
                 + (f"；合約負債季增 {fn['cl_qoq']:+}%" if fn.get("cl_qoq") is not None else ""))
        fc = fn.get("fcf")
        if fc:
            L.append(f"- 自由現金流（{fc['period']}）：{fc['fcf']:,.0f} 仟元 = 營業現金流 {fc['ocf']:,.0f} + 資本支出 {fc['capex']:,.0f}；"
                     "佔近四季淨利 " + (f"{fc['conversion']}%" if fc['conversion'] is not None else "不適用（近四季淨利 <= 0）")
                     + "，資本支出佔營收 " + (f"{fc['capex_to_rev']}%" if fc['capex_to_rev'] is not None else "—"))
        else:
            L.append(f"- 自由現金流：{fn.get('fcf_note') or '無'}")

    fm = c.get("fin_market")
    if fm and fm.get("fin_quarter"):
        L += ["", f"**全市場財報體質摘要**（{fm['fin_quarter']}，MOPS t163sb04／05 全市場彙總）"]
        L.append(
            f"- 單季三率：毛利率 {na(fm.get('gross_margin_q'))}%（YoY {na(fm.get('gm_yoy_pp'))} 點）｜"
            f"營益率 {na(fm.get('op_margin_q'))}%（YoY {na(fm.get('om_yoy_pp'))} 點）｜"
            f"淨利率 {na(fm.get('net_margin_q'))}% ｜ 費用率稀釋 {na(fm.get('opex_dilution_pp'))} 點"
        )
        L.append(
            f"- 資本回報與杜邦：TTM ROE {na(fm.get('roe_ttm_pct'))}% ｜ ROIC 近似 {na(fm.get('roic_approx_pct'))}% ｜"
            f"總資產週轉 {na(fm.get('asset_turnover'))} 次 ｜ 權益乘數 {na(fm.get('equity_multiplier'))} 倍"
        )
        fs_txt = f"{fm['f_score']}/{fm['f_score_max']}" if fm.get("f_score") is not None else "—"
        L.append(
            f"- 會計品質排雷：本業獲利純度 {na(fm.get('core_purity_pct'))}%（業外佔稅前 {na(fm.get('non_op_share_pct'))}%）｜"
            f"流動比率 {na(fm.get('current_ratio'))} 倍 ｜ 負債比 {na(fm.get('debt_ratio_pct'))}% ｜ Piotroski F-Score {fs_txt}"
        )

    bm = c.get("business_model")
    if bm:
        L += [
            "",
            f"**商業模式本體論與指標適配**：{bm['label']}",
            f"- 歸類依據：{bm['match_reason']}",
            "- 本業最核心先行指標：" + "；".join(bm["core_metrics"]),
        ]
        for inv in bm.get("invalid_or_inverse_metrics") or []:
            L.append(f"- 【此行失效／反向指標警訊】**{inv['metric']}**：{inv['why']}")

    if mode == "pro":
        dc = c.get("dcf_causal")
        if dc and dc.get("applicable"):
            bd = dc.get("tv_breakdown") or {}
            pr = dc.get("parameter_rationale") or {}
            dt_dcf = dc.get("dual_track_dcf") or {}
            fcf_tr = dt_dcf.get("fcf_roic_track") or {}
            L += [
                "",
                "**DCF 參數因果定錨與邊際彈性探針（雙軌評價對照：EPS 口徑 vs ROIC 再投資校準 FCF 口徑）**",
                f"- 軌道 A（優分析教學版 100% EPS 折現）：總值 **{na(bd.get('total'))} 元** ＝ 前 5 年現值 {na(bd.get('pv_1_5'))} ＋ 第 6～10 年 {na(bd.get('pv_6_10'))} ＋ 終值現值 {na(bd.get('pv_tv'))}（**終值佔比 {na(bd.get('tv_share_pct'))}%**）｜隱含 5Y 成長 {na(dc.get('implied_growth_pct'))}%",
                f"- 軌道 B（機構版 ROIC 再投資扣減 FCF 折現）：總值 **{na(fcf_tr.get('value'))} 元**"
                + (f"（較 EPS 口徑 {dt_dcf['value_gap_pct']:+.1f}%）" if dt_dcf.get("value_gap_pct") is not None else "")
                + f"｜前 5 年再投資率 {na(fcf_tr.get('reinv_rate_1_5_pct'))}%（{fcf_tr.get('roic_source', '')}）｜隱含 5Y 成長 {na(fcf_tr.get('implied_g1_pct'))}%",
                f"- 基期 EPS 定錨：{pr.get('base_eps', '')}",
                f"- 前 5 年成長基準：{pr.get('g1_anchor', '')}",
                f"- 第 6～10 年設定：{pr.get('g2_transition', '')}",
                f"- 折現率 WACC 定錨：{pr.get('wacc_discount', '')}",
            ]
            if dc.get("elasticity"):
                L += [
                    "",
                    "| 參數微調情境 | 變動內容 | 試算估值(元) | 估值變動% | 相對現價 | 因果意涵 |",
                    "| :--- | :--- | ---: | ---: | ---: | :--- |",
                ]
                for el in dc["elasticity"]:
                    L.append(
                        f"| {el['label']} | {el['param_change']} | {na(el['new_value'])} | "
                        f"{na(el['delta_pct'])}% | {na(el['vs_close_pct'])}% | {el['interpretation']} |"
                    )
            br = dc.get("base_rate") or {}
            if br.get("available"):
                L.append(f"- **同產業歷史基準率檢驗（樣本 {br['sample_size']} 家）**：{br['assessment']}")
            if dc.get("critic_flags"):
                L += ["- **Critic 反詰關卡（結構性風險檢驗）**："] + [f"  - {cf}" for cf in dc["critic_flags"]]
        elif dc and dc.get("reason"):
            L += ["", f"**DCF 因果檢驗**：{dc['reason']}"]
        sens = c.get("sensitivity")
        if sens:
            L += ["", "**二維 DCF 敏感度矩陣（WACC × 第 1～5 年成長率）**", f"- {sens['note']}",
                  "| WACC \\ 成長率 | " + " | ".join(f"{g}%" for g in sens["growths"]) + " |",
                  "| :--- | " + " | ".join(":---:" for _ in sens["growths"]) + " |"]
            for w, row in zip(sens["waccs"], sens["rows"]):
                L.append(f"| **{w}%** | " + " | ".join(f"{cell['val']} ({cell['diff_pct']:+}%)" for cell in row) + " |")
        ks = c.get("kill_switches") or []
        if ks:
            L += ["", "**證偽條件（原假設失效檢查線）**"]
            for k in ks:
                tag = "【已觸發】" if k["hit"] else "【未觸發】"
                L.append(f"- {tag} **{k['name']}**：{k['rule']}（現況：{k['current']}）")
    micro = c.get("microstructure") or {}
    if micro:
        m_lines: list[str] = []
        if micro.get("disposition_status"):
            m_lines.append(f"- **處置／注意狀態**：**{micro['disposition_status']}**")
        bs = micro.get("branch_style") or {}
        if bs.get("alerts"):
            m_lines.append(
                f"- **分點性格佔比（{bs.get('date') or '—'} 買超前 15 大）**：隔日沖 `{bs.get('overnight_buy_pct', 0)}%`｜"
                f"波段 `{bs.get('position_buy_pct', 0)}%`｜散戶 `{bs.get('retail_buy_pct', 0)}%`｜避險造市 `{bs.get('hedging_buy_pct', 0)}%`"
            )
            for al_txt in bs["alerts"][:3]:
                m_lines.append(f"  - {al_txt}")
        if m_lines:
            L += ["", "**台股微結構風險提醒（分點性格／處置注意）**"] + m_lines
    L += ["", disclaimer]
    return "\n".join(L)


def fetch_for(codes: list[str], store: Store, log=print, ua: bool = True):
    """不在每日清單裡的股票：補 24 個月日 K、5 年本益比、季財報與優分析共識（循序、受每日上限保護）。"""
    from types import SimpleNamespace
    from .sources import MarketSource
    from .update import month_starts, per_history, refresh_names
    today_d = dt.date.today()
    src = MarketSource(today=today_d)
    names = store.names()
    if not names:
        log("首次執行：正在初始化上市櫃代號表、最新月營收與全市場集保…")
        refresh_names(src, store, today_d, log)
        store.upsert("names", [{"code": r["code"], "market": "esb", "name": r["name"]} for r in src.esb()])
        store.upsert("revenue", src.revenue())
        store.upsert("tdcc", src.tdcc(None))
        names = store.names()
    hs = [SimpleNamespace(code=c, market=names.get(c, {}).get("market")) for c in codes]
    for h in hs:
        if h.market in ("sii", "otc"):
            for m0 in month_starts(today_d, 25):  # 24 個月：圖上每天都有年線
                store.upsert("prices", src.stock_month(h.code, h.market, m0))
    per_history(store, src, hs, today_d, log=log)
    from . import fin_update
    fin_update.run(store, hs, log=log)
    if ua:
        from .ua_sync import PROFILE, load_state
        st = load_state()
        if not PROFILE.exists() and not st.get("login_ok"):
            log("提示：尚未執行 python -X utf8 -m holdings.ua_sync --login，略過優分析共識同步（僅使用公開資料）。")
            return
        today = UA_DIR / f"{today_d.isoformat()}.json"
        have = json.loads(today.read_text(encoding="utf-8"))["stocks"] if today.exists() else {}
        need = [h.code for h in hs if h.code not in have and h.market in ("sii", "otc")]
        if need:
            from .ua_sync import sync
            sync(need, log=log)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("codes", nargs="+")
    ap.add_argument("--fetch", action="store_true", help="先補這幾檔的日 K、本益比歷史、季財報與優分析共識")
    ap.add_argument("--ensure-k", action="store_true", help="僅按需補齊這幾檔近 13 個月官方還原日 K（補滿 240 日年線，零優分析請求）")
    ap.add_argument("--no-ua", action="store_true", help="搭配 --fetch 或單獨執行時略過／停用優分析資料層，只用公開資料")
    ap.add_argument("--mode", choices=["plain", "standard", "pro", "all"], default="standard",
                    help="輸出版本：plain（白話重點）、standard（標準散戶）、pro（專業操盤）、all（三版都存檔）")
    a = ap.parse_args(argv)
    store = Store()
    if a.fetch:
        fetch_for(a.codes, store, ua=not a.no_ua)
    elif a.ensure_k:
        for code in a.codes:
            ensure_stock_daily_k(store, code)
    CARD_DIR.mkdir(parents=True, exist_ok=True)
    ind_cache: dict = {}
    for code in a.codes:
        c = build_card(code, store, m=market_metrics(store, code), ind_cache=ind_cache, allow_ua=not a.no_ua)
        (CARD_DIR / f"{code}.json").write_text(json.dumps(c, ensure_ascii=False, indent=1), encoding="utf-8")
        if a.mode == "all":
            for m_name in ("plain", "standard", "pro"):
                md = to_markdown(c, mode=m_name)
                suffix = "" if m_name == "standard" else f".{m_name}"
                (CARD_DIR / f"{code}{suffix}.md").write_text(md, encoding="utf-8")
                print(md, "\n")
        else:
            md = to_markdown(c, mode=a.mode)
            suffix = "" if a.mode == "standard" else f".{a.mode}"
            (CARD_DIR / f"{code}{suffix}.md").write_text(md, encoding="utf-8")
            print(md, "\n")


if __name__ == "__main__":
    sys.exit(main())
