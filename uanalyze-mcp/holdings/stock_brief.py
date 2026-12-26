"""個股四問決策總覽＋垂直關鍵價位梯（純函式算數值，前端只畫）。

四問各自用「條件成立數／總數＋狀態描述＋證偽條件」表達，只描述目前的資料狀態，不給操作指示：
1. 多空趨勢與均線結構：還原收盤對 MA20／60／120／240、均線排列、52 週區間位置。
2. 籌碼與法人動向：外資／投信／自營 5 日與 20 日淨額、融資 20 日變化、千張大戶持股比例變化。
3. 估值與財報位置：重用 `card._card()` 的本益比 5 年河流圖分位（`pe_position`）、反推 DCF 隱含成長率、月營收年增。
4. 支撐／壓力與風險距離：價位梯（52 週高低、前波高低點、各均線）＋ ATR14 波動幅度。

資料缺就標「無資料」或「資料不足」，條件值為 None，不補數字。
所有計算函式只吃純 Python 資料（list／dict），`build_stock_brief()` 才碰 `Store`。
"""
from __future__ import annotations

import datetime as dt
import math
import sqlite3
from typing import Any

MA_WINDOWS: tuple[int, ...] = (20, 60, 120, 240)
WEEKS52_DAYS = 365
SWING_LOOKBACK = 60   # 前波高低點：近 60 個交易日（排除最近 5 日）內的最高／最低
SWING_EXCLUDE_RECENT = 5
ATR_WINDOW = 14

BRIEF_NOTE = (
    "四問只描述目前資料呈現的狀態：條件成立數不是評分，也不是操作指示。"
    "每一問附證偽條件，條件被打破時，該段描述就不再成立。"
)


def _f(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _r(v: float | None, nd: int = 2) -> float | None:
    return None if v is None else round(v, nd)


def _pct(a: float | None, b: float | None) -> float | None:
    """a 相對 b 的百分比距離。"""
    if a is None or b is None or b == 0:
        return None
    return (a / b - 1.0) * 100.0


def _cond(cid: str, label: str, ok: bool | None, detail: str) -> dict[str, Any]:
    return {"id": cid, "label": label, "ok": ok, "detail": detail}


def _fmt_num(v: float | None, nd: int = 2, sign: bool = False) -> str:
    if v is None:
        return "無資料"
    s = f"{v:,.{nd}f}"
    return f"+{s}" if sign and v > 0 else s


def _fmt_lots(v: float | None) -> str:
    if v is None:
        return "無資料"
    return f"{'+' if v > 0 else ''}{round(v):,} 張"


def normalize_bars(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 `Store.adjusted_prices()` 的列整理成 {date, close, high, low}（還原價、日期遞增、去重）。"""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in rows or []:
        d = str(r.get("date") or "")[:10]
        try:
            dt.date.fromisoformat(d)
        except ValueError:
            continue
        c = _f(r.get("adj_close", r.get("close")))
        if not d or d in seen or c is None or c <= 0:
            continue
        h = _f(r.get("adj_high", r.get("high")))
        lo = _f(r.get("adj_low", r.get("low")))
        h = max(h, c) if h is not None and h > 0 else c
        lo = min(lo, c) if lo is not None and lo > 0 else c
        seen.add(d)
        out.append({"date": d, "close": c, "high": h, "low": lo})
    out.sort(key=lambda b: b["date"])
    return out


def moving_average(closes: list[float], window: int) -> float | None:
    if window <= 0 or len(closes) < window:
        return None
    return sum(closes[-window:]) / window


def compute_atr(bars: list[dict[str, Any]], window: int = ATR_WINDOW) -> dict[str, Any]:
    """ATR = 近 window 日真實波幅（max(高-低, |高-昨收|, |低-昨收|)）的簡單平均。

    沒有真實高低價（公開版只有收盤）時，真實波幅退化成 |收盤 - 昨收|，並在 method 標明。
    """
    if len(bars) < window + 1:
        return {"value": None, "pct": None, "window": window, "method": f"資料不足 {window + 1} 日"}
    has_hl = any(b["high"] != b["low"] for b in bars[-(window + 1):])
    trs: list[float] = []
    for i in range(len(bars) - window, len(bars)):
        b, pc = bars[i], bars[i - 1]["close"]
        trs.append(max(b["high"] - b["low"], abs(b["high"] - pc), abs(b["low"] - pc)))
    atr = sum(trs) / len(trs)
    close = bars[-1]["close"]
    return {
        "value": _r(atr, 2),
        "pct": _r(atr / close * 100.0, 2) if close > 0 else None,
        "window": window,
        "method": "真實波幅（含高低價）簡單平均" if has_hl else "只有收盤價：以收盤價差近似真實波幅",
    }


def compute_trend(bars: list[dict[str, Any]]) -> dict[str, Any]:
    """第 1 問：多空趨勢與均線結構。"""
    q: dict[str, Any] = {"key": "trend", "title": "多空趨勢與均線結構"}
    if not bars:
        q.update({"ready": False, "passed": 0, "total": 0, "status": "無還原價資料", "falsify": "—",
                  "conditions": [], "metrics": {}})
        return q
    closes = [b["close"] for b in bars]
    close, as_of = closes[-1], bars[-1]["date"]
    mas = {w: moving_average(closes, w) for w in MA_WINDOWS}
    last_d = dt.date.fromisoformat(as_of)
    win = [b for b in bars if (last_d - dt.date.fromisoformat(b["date"])).days <= WEEKS52_DAYS]
    hi52 = max(b["high"] for b in win)
    lo52 = min(b["low"] for b in win)
    pos52 = (close - lo52) / (hi52 - lo52) * 100.0 if hi52 > lo52 else None
    span_days = (last_d - dt.date.fromisoformat(win[0]["date"])).days

    conds: list[dict[str, Any]] = []
    for w in MA_WINDOWS:
        m = mas[w]
        conds.append(_cond(
            f"above_ma{w}", f"收盤在 MA{w} 之上",
            None if m is None else close > m,
            f"收盤 {_fmt_num(close)}，MA{w} {_fmt_num(m)}" + (f"（資料不足 {w} 日）" if m is None else ""),
        ))
    if all(mas[w] is not None for w in MA_WINDOWS):
        bull = mas[20] > mas[60] > mas[120] > mas[240]
        bear = mas[20] < mas[60] < mas[120] < mas[240]
        align_txt = "多頭排列" if bull else ("空頭排列" if bear else "均線交錯")
        conds.append(_cond("ma_bull_stack", "均線多頭排列（MA20 > MA60 > MA120 > MA240）", bull, align_txt))
    else:
        bull = bear = False
        align_txt = "均線資料不足"
        conds.append(_cond("ma_bull_stack", "均線多頭排列（MA20 > MA60 > MA120 > MA240）", None, "需要 240 日還原價"))
    conds.append(_cond(
        "pos52_upper", "收盤位於 52 週區間上半部（>= 50%）",
        None if pos52 is None else pos52 >= 50.0,
        f"52 週高 {_fmt_num(hi52)}／低 {_fmt_num(lo52)}，目前位置 {_fmt_num(pos52, 1)}%"
        + ("" if span_days >= 330 else f"（實際只有 {span_days} 天資料）"),
    ))

    known = [c for c in conds if c["ok"] is not None]
    passed = sum(1 for c in known if c["ok"])
    above = [w for w in MA_WINDOWS if mas[w] is not None and close > mas[w]]
    below = [w for w in MA_WINDOWS if mas[w] is not None and close <= mas[w]]
    status = f"{align_txt}；收盤站上 {'／'.join(f'MA{w}' for w in above) or '無'}"
    if below:
        status += f"，位於 {'／'.join(f'MA{w}' for w in below)} 之下"
    if pos52 is not None:
        status += f"；52 週區間位置 {pos52:.0f}%"
    if bull:
        falsify = f"收盤跌回 MA60（{_fmt_num(mas[60])}）之下，或 MA20 跌破 MA60，多頭排列的描述即不成立"
    elif bear:
        falsify = f"收盤站回 MA60（{_fmt_num(mas[60])}）之上，且 MA20 上穿 MA60，空頭排列的描述即不成立"
    elif mas[60] is not None:
        falsify = f"收盤與 MA60（{_fmt_num(mas[60])}）的相對位置改變，目前的趨勢描述就要重寫"
    else:
        falsify = "均線資料不足，暫無可檢驗的證偽條件"
    q.update({
        "ready": True, "as_of": as_of, "passed": passed, "total": len(known), "status": status, "falsify": falsify,
        "conditions": conds,
        "metrics": {"close": _r(close), **{f"ma{w}": _r(mas[w]) for w in MA_WINDOWS},
                    "high_52w": _r(hi52), "low_52w": _r(lo52), "pos_52w_pct": _r(pos52, 1), "span_days": span_days},
    })
    return q


def _window_sum(rows: list[dict[str, Any]], field: str, n: int) -> tuple[float | None, int]:
    vals = [_f(r.get(field)) for r in rows[-n:]]
    vals = [v for v in vals if v is not None]
    if len(rows) < n or len(vals) < n:
        return None, len(vals)
    return sum(vals), len(vals)


def compute_chips(
    insti: list[dict[str, Any]],
    margin: list[dict[str, Any]],
    tdcc: list[dict[str, Any]],
) -> dict[str, Any]:
    """第 2 問：籌碼與法人動向（單位：張；資料不足的視窗回 None）。"""
    q: dict[str, Any] = {"key": "chips", "title": "籌碼與法人動向"}
    insti = sorted(insti or [], key=lambda r: str(r.get("date") or ""))
    margin = sorted(margin or [], key=lambda r: str(r.get("date") or ""))
    tdcc = sorted(tdcc or [], key=lambda r: str(r.get("date") or ""))
    m: dict[str, Any] = {"insti_days": len(insti)}
    for fld, nm in (("foreign_net", "foreign"), ("trust", "trust"), ("dealer", "dealer"), ("total", "total")):
        for n in (5, 20):
            v, _ = _window_sum(insti, fld, n)
            m[f"{nm}_{n}d"] = _r(v, 0)
    m["insti_as_of"] = str(insti[-1].get("date")) if insti else None
    # 融資：20 個交易日前到最新的餘額變化（需要 21 筆）
    if len(margin) >= 21 and _f(margin[-1].get("margin")) is not None and _f(margin[-21].get("margin")) is not None:
        m["margin_20d_change"] = _r(_f(margin[-1]["margin"]) - _f(margin[-21]["margin"]), 0)
        m["margin_balance"] = _r(_f(margin[-1]["margin"]), 0)
    else:
        m["margin_20d_change"] = None
        m["margin_balance"] = _r(_f(margin[-1].get("margin")), 0) if margin else None
    m["margin_days"] = len(margin)
    m["margin_as_of"] = str(margin[-1].get("date")) if margin else None
    # 千張大戶：最新一週對上一筆（集保每週公布）
    if len(tdcc) >= 2 and _f(tdcc[-1].get("big1000_pct")) is not None and _f(tdcc[-2].get("big1000_pct")) is not None:
        m["big1000_pct"] = _r(_f(tdcc[-1]["big1000_pct"]), 2)
        m["big1000_change_pp"] = _r(_f(tdcc[-1]["big1000_pct"]) - _f(tdcc[-2]["big1000_pct"]), 2)
        m["big1000_from"] = str(tdcc[-2].get("date"))
    else:
        m["big1000_pct"] = _r(_f(tdcc[-1].get("big1000_pct")), 2) if tdcc else None
        m["big1000_change_pp"] = None
        m["big1000_from"] = None
    m["tdcc_as_of"] = str(tdcc[-1].get("date")) if tdcc else None

    def _need(n: int) -> str:
        return f"（資料不足 {n} 日，現有 {len(insti)} 日）" if len(insti) < n else ""

    conds = [
        _cond("foreign_20d", "外資 20 日淨買超 > 0",
              None if m["foreign_20d"] is None else m["foreign_20d"] > 0,
              f"外資 20 日 {_fmt_lots(m['foreign_20d'])}、5 日 {_fmt_lots(m['foreign_5d'])}{_need(20)}"),
        _cond("trust_20d", "投信 20 日淨買超 > 0",
              None if m["trust_20d"] is None else m["trust_20d"] > 0,
              f"投信 20 日 {_fmt_lots(m['trust_20d'])}、5 日 {_fmt_lots(m['trust_5d'])}{_need(20)}"),
        _cond("insti_5d", "三大法人合計 5 日淨買超 > 0",
              None if m["total_5d"] is None else m["total_5d"] > 0,
              f"合計 5 日 {_fmt_lots(m['total_5d'])}（自營 5 日 {_fmt_lots(m['dealer_5d'])}）{_need(5)}"),
        _cond("margin_20d", "融資餘額 20 日減少",
              None if m["margin_20d_change"] is None else m["margin_20d_change"] < 0,
              f"融資 20 日變化 {_fmt_lots(m['margin_20d_change'])}，餘額 {_fmt_lots(m['margin_balance']).lstrip('+')}"
              + ("" if m["margin_20d_change"] is not None else f"（需要 21 日，現有 {len(margin)} 日）")),
        _cond("big1000", "千張大戶持股比例較前一週上升",
              None if m["big1000_change_pp"] is None else m["big1000_change_pp"] > 0,
              (f"千張大戶 {m['big1000_pct']}%（較 {m['big1000_from']} {m['big1000_change_pp']:+.2f} 個百分點）"
               if m["big1000_change_pp"] is not None else "集保資料不足兩週")),
    ]
    known = [c for c in conds if c["ok"] is not None]
    passed = sum(1 for c in known if c["ok"])
    if not known:
        status, falsify = "無法人、融資或集保資料", "—"
    else:
        parts = []
        if m["foreign_20d"] is not None:
            parts.append(f"外資 20 日{'淨買' if m['foreign_20d'] > 0 else '淨賣'} {abs(round(m['foreign_20d'])):,} 張")
        if m["trust_20d"] is not None:
            parts.append(f"投信 20 日{'淨買' if m['trust_20d'] > 0 else '淨賣'} {abs(round(m['trust_20d'])):,} 張")
        if m["margin_20d_change"] is not None:
            parts.append(f"融資 20 日{'增加' if m['margin_20d_change'] > 0 else '減少'} {abs(round(m['margin_20d_change'])):,} 張")
        if m["big1000_change_pp"] is not None:
            parts.append(f"千張大戶比例 {m['big1000_change_pp']:+.2f} 個百分點")
        status = "；".join(parts) or "法人資料不足 20 日"
        if m["foreign_20d"] is not None and m["foreign_20d"] > 0:
            falsify = "外資 20 日淨額轉為淨賣，或融資 20 日轉為增加，法人偏買的描述即不成立"
        elif m["foreign_20d"] is not None:
            falsify = "外資 20 日淨額轉為淨買，且投信同步淨買，法人偏賣的描述即不成立"
        else:
            falsify = "法人日資料累積滿 20 日後，才有可檢驗的證偽條件"
    q.update({"ready": bool(known), "as_of": m["insti_as_of"] or m["tdcc_as_of"], "passed": passed,
              "total": len(known), "status": status, "falsify": falsify, "conditions": conds, "metrics": m})
    return q


def compute_valuation(card: dict[str, Any] | None) -> dict[str, Any]:
    """第 3 問：估值與財報位置（吃 `card._card()` 已算好的欄位，不另寫查詢）。"""
    q: dict[str, Any] = {"key": "valuation", "title": "估值與財報位置"}
    card = card or {}
    pe = card.get("pe_pos") or {}
    dcf = card.get("dcf") or {}
    rev = card.get("revenue") or {}
    span = pe.get("span_label") or "可用歷史期間"
    pe_pct = _f(pe.get("pct")) if pe.get("zone") and not pe.get("insufficient_history") else None
    implied = _f(dcf.get("implied"))
    past = _f(dcf.get("past_cagr"))
    yoy, cum = _f(rev.get("yoy")), _f(rev.get("cum_yoy"))
    conds = [
        _cond("pe_lower_half", f"本益比位於{span}分位下半部（<= 50%）",
              None if pe_pct is None else pe_pct <= 50.0,
              (f"本益比 {pe.get('pe')} 倍，{span}第 {pe_pct:.0f} 百分位（{pe.get('zone')}；P25 {pe.get('p25')}／中位 {pe.get('median')}／P75 {pe.get('p75')}）"
               if pe_pct is not None else (f"{span}，不判斷高低" if pe.get("insufficient_history") else pe.get("note") or "無本益比歷史資料"))),
        _cond("implied_le_past", "反推 DCF 隱含成長率 <= 近年實績年化成長",
              None if (implied is None or past is None) else implied <= past,
              (f"市價隱含未來 5 年成長 {implied}%／近年實績 {past if past is not None else '無資料'}%"
               if implied is not None else (dcf.get("note") or "無法反推（虧損或缺 EPS 基期）"))),
        _cond("rev_yoy", "最新月營收年增 > 0",
              None if yoy is None else yoy > 0,
              f"{rev.get('month') or '—'} 單月營收年增 {_fmt_num(yoy, 1, True)}%" if yoy is not None else "無月營收資料"),
        _cond("rev_cum_yoy", "今年累計營收年增 > 0",
              None if cum is None else cum > 0,
              f"累計年增 {_fmt_num(cum, 1, True)}%" if cum is not None else "無月營收資料"),
    ]
    known = [c for c in conds if c["ok"] is not None]
    passed = sum(1 for c in known if c["ok"])
    parts = []
    if pe_pct is not None:
        parts.append(f"本益比 {pe.get('pe')} 倍（{span} {pe_pct:.0f}% 分位，{pe.get('zone')}）")
    if implied is not None:
        parts.append(f"反推 DCF 隱含成長 {implied}%")
    if yoy is not None:
        parts.append(f"{rev.get('month')} 營收年增 {yoy:+.1f}%")
    status = "；".join(parts) or "無估值與營收資料（ETF 或資料未收錄）"
    if implied is not None and past is not None and implied <= past:
        falsify = f"實績成長放緩到隱含成長 {implied}% 以下，或月營收年增轉負，『市價隱含成長低於實績』的描述即不成立"
    elif implied is not None:
        falsify = f"後續實績年化成長達到隱含成長 {implied}% 以上，『市價隱含成長高於實績』的描述即不成立"
    elif yoy is not None:
        falsify = "月營收年增正負號翻轉，營收動能描述即不成立"
    else:
        falsify = "資料不足，暫無可檢驗的證偽條件"
    q.update({
        "ready": bool(known), "as_of": pe.get("to") or rev.get("month"), "passed": passed, "total": len(known),
        "status": status, "falsify": falsify, "conditions": conds,
        "metrics": {"pe": _f(pe.get("pe")), "pe_pct": pe_pct, "pe_zone": pe.get("zone") if pe_pct is not None else None,
                    "pe_p25": _f(pe.get("p25")), "pe_median": _f(pe.get("median")), "pe_p75": _f(pe.get("p75")),
                    "pe_from": pe.get("from"), "pe_to": pe.get("to"), "pe_src": pe.get("src"),
                    "implied_g_pct": implied, "past_cagr_pct": past, "dcf_base": dcf.get("base_how"),
                    "rev_month": rev.get("month"), "rev_yoy_pct": yoy, "rev_cum_yoy_pct": cum},
    })
    return q


def build_price_ladder(bars: list[dict[str, Any]]) -> dict[str, Any]:
    """垂直關鍵價位梯：以現價為中心由高到低，每階附距現價百分比、ATR 倍數與來源日期。"""
    if not bars:
        return {"ready": False, "levels": [], "atr": compute_atr([]), "as_of": None}
    closes = [b["close"] for b in bars]
    close, as_of = closes[-1], bars[-1]["date"]
    atr = compute_atr(bars)
    atr_v = atr["value"]
    last_d = dt.date.fromisoformat(as_of)
    win = [b for b in bars if (last_d - dt.date.fromisoformat(b["date"])).days <= WEEKS52_DAYS]
    levels: list[dict[str, Any]] = []

    def add(lid: str, label: str, price: float | None, date: str | None, kind: str, detail: str) -> None:
        if price is None or price <= 0:
            return
        dist = _pct(price, close)
        levels.append({
            "id": lid, "label": label, "price": _r(price), "date": date, "kind": kind, "detail": detail,
            "distance_pct": _r(dist, 2) if lid != "close" else 0.0,
            "distance_atr": _r((price - close) / atr_v, 1) if (atr_v and lid != "close") else None,
        })

    add("close", "現價（還原收盤）", close, as_of, "current", "最新一個交易日收盤")
    hi_b = max(win, key=lambda b: b["high"])
    lo_b = min(win, key=lambda b: b["low"])
    add("high_52w", "52 週最高", hi_b["high"], hi_b["date"], "range", f"{win[0]['date']} 起 52 週區間")
    add("low_52w", "52 週最低", lo_b["low"], lo_b["date"], "range", f"{win[0]['date']} 起 52 週區間")
    swing = bars[-SWING_LOOKBACK:-SWING_EXCLUDE_RECENT] if len(bars) > SWING_LOOKBACK else bars[:-SWING_EXCLUDE_RECENT]
    if swing:
        sh = max(swing, key=lambda b: b["high"])
        sl = min(swing, key=lambda b: b["low"])
        if sh["date"] != hi_b["date"]:
            add("swing_high", "前波高點", sh["high"], sh["date"], "swing", f"近 {SWING_LOOKBACK} 個交易日內（不含最近 {SWING_EXCLUDE_RECENT} 日）最高")
        if sl["date"] != lo_b["date"]:
            add("swing_low", "前波低點", sl["low"], sl["date"], "swing", f"近 {SWING_LOOKBACK} 個交易日內（不含最近 {SWING_EXCLUDE_RECENT} 日）最低")
    names = {20: "月線", 60: "季線", 120: "半年線", 240: "年線"}
    for w in MA_WINDOWS:
        m = moving_average(closes, w)
        add(f"ma{w}", f"MA{w}（{names[w]}）", m, as_of, "ma", f"近 {w} 日還原收盤簡單平均")
    levels.sort(key=lambda lv: (-lv["price"], 0 if lv["kind"] == "current" else 1))
    above = [lv for lv in levels if lv["kind"] != "current" and lv["price"] > close]
    below = [lv for lv in levels if lv["kind"] != "current" and lv["price"] < close]
    nearest_above = min(above, key=lambda lv: lv["price"]) if above else None
    nearest_below = max(below, key=lambda lv: lv["price"]) if below else None
    return {"ready": True, "as_of": as_of, "close": _r(close), "levels": levels, "atr": atr,
            "nearest_above": nearest_above["id"] if nearest_above else None,
            "nearest_below": nearest_below["id"] if nearest_below else None}


def compute_risk_distance(ladder: dict[str, Any]) -> dict[str, Any]:
    """第 4 問：支撐／壓力與風險距離（只用價位梯已算好的數字）。"""
    q: dict[str, Any] = {"key": "levels", "title": "支撐／壓力與風險距離"}
    if not ladder.get("ready"):
        q.update({"ready": False, "passed": 0, "total": 0, "status": "無還原價資料", "falsify": "—",
                  "conditions": [], "metrics": {}})
        return q
    lv = {x["id"]: x for x in ladder["levels"]}
    up = lv.get(ladder.get("nearest_above") or "")
    dn = lv.get(ladder.get("nearest_below") or "")
    atr = ladder["atr"]
    hi = lv.get("high_52w")
    up_d = abs(up["distance_pct"]) if up else None
    dn_d = abs(dn["distance_pct"]) if dn else None
    conds = [
        _cond("below_within_2atr", "下方最近參考價位在 2 倍 ATR 之內",
              None if (dn is None or dn.get("distance_atr") is None) else abs(dn["distance_atr"]) <= 2.0,
              (f"下方最近：{dn['label']} {_fmt_num(dn['price'])}（{dn['distance_pct']:+.2f}%，{dn['distance_atr']:+.1f} 倍 ATR）"
               if dn and dn.get("distance_atr") is not None else ("下方無參考價位（現價低於所有參考價位）" if dn is None else "ATR 資料不足"))),
        _cond("room_up_gt_down", "上方最近參考價位距離 > 下方最近參考價位距離",
              None if (up_d is None or dn_d is None) else up_d > dn_d,
              f"上方 {_fmt_num(up_d, 2)}%／下方 {_fmt_num(dn_d, 2)}%"
              + ("（上方無參考價位：現價為 52 週新高附近）" if up is None else "")),
        _cond("atr_calm", "ATR14 佔價格 <= 3%（波動相對溫和）",
              None if atr.get("pct") is None else atr["pct"] <= 3.0,
              f"ATR14 {_fmt_num(atr.get('value'))}（{_fmt_num(atr.get('pct'))}%，{atr.get('method')}）"),
        _cond("near_52w_high", "現價距 52 週高點 10% 以內",
              None if hi is None else abs(hi["distance_pct"]) <= 10.0,
              f"52 週高 {_fmt_num(hi['price'])}（{hi['date']}，距現價 {hi['distance_pct']:+.2f}%）" if hi else "無 52 週資料"),
    ]
    known = [c for c in conds if c["ok"] is not None]
    passed = sum(1 for c in known if c["ok"])
    parts = []
    if up:
        parts.append(f"上方最近 {up['label']} {_fmt_num(up['price'])}（{up['distance_pct']:+.2f}%）")
    if dn:
        parts.append(f"下方最近 {dn['label']} {_fmt_num(dn['price'])}（{dn['distance_pct']:+.2f}%）")
    if atr.get("value") is not None:
        parts.append(f"ATR14 {_fmt_num(atr['value'])}（{atr['pct']}%）")
    status = "；".join(parts) or "價位梯資料不足"
    if dn:
        falsify = f"收盤跌破下方最近參考價位 {dn['label']}（{_fmt_num(dn['price'])}），目前的下方參考描述即不成立，價位梯要往下重算"
    else:
        falsify = "現價已低於所有參考價位，等出現新的波段低點後才有可檢驗的下方參考"
    q.update({"ready": True, "as_of": ladder["as_of"], "passed": passed, "total": len(known), "status": status,
              "falsify": falsify, "conditions": conds,
              "metrics": {"nearest_above": up, "nearest_below": dn, "atr": atr}})
    return q


def assemble_brief(
    code: str,
    name: str,
    bars: list[dict[str, Any]],
    insti: list[dict[str, Any]],
    margin: list[dict[str, Any]],
    tdcc: list[dict[str, Any]],
    card: dict[str, Any] | None,
    *,
    price_basis: str,
) -> dict[str, Any]:
    """純函式總裝：四問＋價位梯（不碰資料庫，單元測試直接餵假資料）。"""
    ladder = build_price_ladder(bars)
    questions = [compute_trend(bars), compute_chips(insti, margin, tdcc), compute_valuation(card),
                 compute_risk_distance(ladder)]
    return {
        "ready": any(q.get("ready") for q in questions),
        "code": code,
        "name": name,
        "as_of": bars[-1]["date"] if bars else None,
        "price_basis": price_basis,
        "questions": questions,
        "ladder": ladder,
        "note": BRIEF_NOTE,
    }


class _PublicStoreView:
    """對外分享版用的 Store 唯讀視圖：所有取價一律只走公開全市場表，`prices`（個人持股日 K）一列都不讀。

    `card._card()` 內部用 `unified_prices()` 取現價；直接傳原 Store 會讀 `prices` 表，
    分享頁就能從「哪些代號有盤中高低價」反推持股（F-01 側通道）。
    """

    public_only = True

    def __init__(self, store: Any):
        self._store = store

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def unified_prices(self, code: str, limit: int = 500, **kw: Any) -> list[dict]:
        kw["public_quotes_only"] = True
        return self._store.unified_prices(code, limit, **kw)

    def adjusted_prices(self, code: str, limit: int = 500, **kw: Any) -> list[dict]:
        kw["public_quotes_only"] = True
        return self._store.adjusted_prices(code, limit, **kw)

    def series(self, table: str, code: str, limit: int = 400) -> list[dict]:
        if table == "prices":
            return []
        return self._store.series(table, code, limit)


def build_stock_brief(store: Any, code: str, *, public_only: bool = False, name: str | None = None) -> dict[str, Any]:
    """從 `Store` 取資料後總裝。`public_only=True` 時只用公開全市場表（不讀個人持股日 K）。"""
    from .card import _card  # 延遲載入：card 很大，純函式測試不必付這個成本

    if public_only:
        store = _PublicStoreView(store)
    code = str(code).strip()
    rows = store.adjusted_prices(code, 420, include_crash_prices=False, public_quotes_only=public_only)
    bars = normalize_bars(rows)
    try:
        insti = store.series("insti", code, 40)
    except sqlite3.Error:
        insti = []
    try:
        margin = store.series("margin", code, 40)
    except sqlite3.Error:
        margin = []
    try:
        tdcc = store.series("tdcc", code, 8)
    except sqlite3.Error:
        tdcc = []
    try:
        card = None if code.startswith("00") else _card(code, store, allow_ua=False)
    except (sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError):
        card = None
    nm = name or (card or {}).get("name") or code
    basis = ("公開收盤價，除權息／減資還原（無盤中高低價）" if public_only
             else "日 K 收盤價，除權息／減資還原")
    return assemble_brief(code, nm, bars, insti, margin, tdcc, card, price_basis=basis)
