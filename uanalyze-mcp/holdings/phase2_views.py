"""UAnalyze 6.0 Phase 2 差異化進階分析視圖確定性資料引擎。

100% 離線基於本機 `market.db` 官方公開資料表計算，嚴守四條紅線：
1. 嚴禁修改量化保留期 7 鎖檔（本模組獨立於回測鎖檔，唯讀查詢公開行情與事件表）。
2. 嚴格遵守 `public_only` 隔離防線：公開分享與全市場統計一律只讀 `market_quotes`、`crash_adj`、
   `taiex`、`tpex_index`、`market_stats`、`fin_filing_dates`、`corporate_events`、`revenue`、
   `fin_market`、`us_sec_facts`，絕不讀取個人持股 `prices` 表或優分析私有資料。
3. 零買賣推介禁語、零 LaTeX 數學語法，所有統計皆附完整 Provenance 與樣本數防呆。
4. 嚴禁造假缺失序列：跨資產相關矩陣嚴格以共同交易日交集計算，樣本數不足誠實標示為空值。
"""
from __future__ import annotations

import bisect
import datetime as dt
import math
import statistics
from typing import Any

from .source_tier import TIER_PUBLIC, tag_record
from .store import Store, plausible_adj_factor
from .us_supply_chain import CHAIN_TO_US_ANCHORS

DISCLAIMER = (
    "免責聲明：本頁雙圖層標記、台美股供應鏈拓撲、事件影響歸因與跨資產滾動相關係數，"
    "完全由證交所、櫃買中心、公開資訊觀測站、期交所、美國財政部、CBOE 與 SEC EDGAR 官方公開資料確定性計算，"
    "僅供客觀研究輔助，不構成任何投資推介或操作指示。"
)


def _r(v: Any, digits: int = 2) -> float | None:
    if v is None:
        return None
    try:
        fv = float(v)
        if not math.isfinite(fv):
            return None
        return round(fv, digits)
    except (TypeError, ValueError):
        return None


# ── 一、KLineChart v10 雙圖層資料組裝（價位上還在的 vs 已經發生的） ──────────────

def _compute_active_levels(
    bars: list[dict[str, Any]],
    ma20: list[dict[str, Any]],
    ma60: list[dict[str, Any]],
    ma240: list[dict[str, Any]],
    *,
    has_real_ohlc: bool,
) -> dict[str, Any]:
    """純函式計算層 1「價位上還在的」：區間高低、近 20 日高低、MA、14 日 ATR ±2 倍與未補缺口。"""
    if not bars:
        return {"levels": [], "gaps": [], "atr14": None, "atr_pct": None, "atr_basis": None, "last_close": None}

    bar_dates = [str(b["time"]) for b in bars]
    d_to = bar_dates[-1]
    last_close = float(bars[-1]["close"])
    closes = [float(b["close"]) for b in bars]
    if has_real_ohlc:
        highs = [float(b.get("high") if b.get("high") is not None else b["close"]) for b in bars]
        lows = [float(b.get("low") if b.get("low") is not None else b["close"]) for b in bars]
    else:
        highs = list(closes)
        lows = list(closes)

    range_high = max(highs)
    range_low = min(lows)
    hi_idx = highs.index(range_high)
    lo_idx = lows.index(range_low)

    recent_n = min(20, len(bars))
    high_20 = max(highs[-recent_n:])
    low_20 = min(lows[-recent_n:])

    tr_vals: list[float] = []
    for i in range(1, len(bars)):
        prev_c = closes[i - 1]
        if has_real_ohlc:
            tr = max(highs[i] - lows[i], abs(highs[i] - prev_c), abs(lows[i] - prev_c))
        else:
            tr = abs(closes[i] - prev_c)
        tr_vals.append(tr)
    atr14 = round(sum(tr_vals[-14:]) / len(tr_vals[-14:]), 2) if len(tr_vals) >= 5 else None
    atr_basis = "true_range_14d" if has_real_ohlc else "close_abs_change_14d"

    def _dist_pct(px: float) -> float | None:
        if last_close <= 0:
            return None
        return round((px / last_close - 1.0) * 100.0, 2)

    levels: list[dict[str, Any]] = [
        {
            "id": "range_high",
            "kind": "resistance",
            "label": f"區間高點（{len(bars)}日）",
            "price": round(range_high, 2),
            "date": bar_dates[hi_idx],
            "distance_pct": _dist_pct(range_high),
            "style": "dashed",
        },
        {
            "id": "range_low",
            "kind": "support",
            "label": f"區間低點（{len(bars)}日）",
            "price": round(range_low, 2),
            "date": bar_dates[lo_idx],
            "distance_pct": _dist_pct(range_low),
            "style": "dashed",
        },
    ]
    if abs(high_20 - range_high) / max(last_close, 1e-6) >= 0.008:
        levels.append({
            "id": "high_20d",
            "kind": "resistance",
            "label": "近20日高點",
            "price": round(high_20, 2),
            "date": bar_dates[-recent_n + highs[-recent_n:].index(high_20)],
            "distance_pct": _dist_pct(high_20),
            "style": "dotted",
        })
    if abs(low_20 - range_low) / max(last_close, 1e-6) >= 0.008:
        levels.append({
            "id": "low_20d",
            "kind": "support",
            "label": "近20日低點",
            "price": round(low_20, 2),
            "date": bar_dates[-recent_n + lows[-recent_n:].index(low_20)],
            "distance_pct": _dist_pct(low_20),
            "style": "dotted",
        })

    for key, arr, lbl in (("ma20", ma20, "MA20 月線"), ("ma60", ma60, "MA60 季線"), ("ma240", ma240, "MA240 年線")):
        if arr:
            v = _r(arr[-1].get("value"), 2)
            if v is not None:
                levels.append({
                    "id": key,
                    "kind": "ma",
                    "label": lbl,
                    "price": v,
                    "date": str(arr[-1].get("time") or d_to),
                    "distance_pct": _dist_pct(v),
                    "style": "solid",
                })

    if atr14 is not None and atr14 > 0:
        atr_dn = round(max(0.01, last_close - 2.0 * atr14), 2)
        atr_up = round(last_close + 2.0 * atr14, 2)
        levels.append({
            "id": "atr_lower",
            "kind": "atr_ref",
            "label": "現價 - 2倍ATR 波動下緣",
            "price": atr_dn,
            "date": d_to,
            "distance_pct": _dist_pct(atr_dn),
            "style": "dashed",
        })
        levels.append({
            "id": "atr_upper",
            "kind": "atr_ref",
            "label": "現價 + 2倍ATR 波動上緣",
            "price": atr_up,
            "date": d_to,
            "distance_pct": _dist_pct(atr_up),
            "style": "dashed",
        })

    gaps: list[dict[str, Any]] = []
    if has_real_ohlc and len(bars) >= 5:
        for i in range(1, len(bars)):
            prev_h, prev_l = highs[i - 1], lows[i - 1]
            cur_h, cur_l = highs[i], lows[i]
            if prev_h > 0 and cur_l > prev_h * 1.015:
                future_min = min(lows[i:])
                if future_min > prev_h:
                    gaps.append({
                        "direction": "up",
                        "date": bar_dates[i],
                        "bottom": round(prev_h, 2),
                        "top": round(min(cur_l, future_min), 2),
                        "gap_pct": round((cur_l / prev_h - 1.0) * 100.0, 2),
                        "label": f"未補向上缺口 {round(prev_h, 1)}～{round(min(cur_l, future_min), 1)}",
                    })
            elif prev_l > 0 and cur_h < prev_l * 0.985:
                future_max = max(highs[i:])
                if future_max < prev_l:
                    gaps.append({
                        "direction": "down",
                        "date": bar_dates[i],
                        "bottom": round(max(cur_h, future_max), 2),
                        "top": round(prev_l, 2),
                        "gap_pct": round((cur_h / prev_l - 1.0) * 100.0, 2),
                        "label": f"未補向下缺口 {round(max(cur_h, future_max), 1)}～{round(prev_l, 1)}",
                    })
        gaps = gaps[-3:]

    levels.sort(key=lambda x: x["price"], reverse=True)
    return {
        "levels": levels,
        "gaps": gaps,
        "atr14": atr14,
        "atr_pct": round(atr14 / last_close * 100.0, 2) if (atr14 is not None and last_close > 0) else None,
        "atr_basis": atr_basis,
        "last_close": round(last_close, 2),
    }


def sanitize_kline_layers_close_only(
    kline_layers: dict[str, Any] | None,
    kc_bars: list[dict[str, Any]],
    ma20: list[dict[str, Any]],
    ma60: list[dict[str, Any]],
    ma240: list[dict[str, Any]],
) -> dict[str, Any]:
    """無 store 時將既有 kline_layers 徹底壓平為純收盤公開口徑（F-01 防持股 OHLC 側通道）。

    以已壓平之收盤價 bars 重算全部 active_levels（含區間高低與 close_abs_change_14d ATR），
    將所有歷史事件的 high/low 壓為收盤價 price，並確保 provenance 不含 prices 來源表。
    """
    if not isinstance(kline_layers, dict) or not kline_layers.get("ready") or not kc_bars:
        return tag_record({
            "ready": False,
            "active_levels": {"levels": [], "gaps": [], "atr14": None, "atr_pct": None, "atr_basis": None, "last_close": None},
            "historical_events": {"events": [], "counts": {}, "total": 0},
            "provenance": {
                "formula": "雙圖層拆分為「價位上還在的（支撐壓力／均線／ATR 參考區）」與「已經發生的（財報／除權息／法說／內部人轉讓／爆量）」",
                "source_tables": ["market_quotes", "crash_adj", "fin_filing_dates", "corporate_events"],
                "ohlc_mode": "close_only",
            },
        }, TIER_PUBLIC)

    flat_bars = [
        {
            "time": str(b["time"]),
            "open": float(b["close"]),
            "high": float(b["close"]),
            "low": float(b["close"]),
            "close": float(b["close"]),
            "volume": float(b.get("volume") or 0.0),
        }
        for b in kc_bars
        if isinstance(b, dict) and b.get("close") is not None
    ]
    bar_close_by_date = {b["time"]: round(b["close"], 2) for b in flat_bars}
    active_levels = _compute_active_levels(flat_bars, ma20 or [], ma60 or [], ma240 or [], has_real_ohlc=False)

    he_in = kline_layers.get("historical_events") or {}
    clean_events: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for ev in he_in.get("events") or []:
        if not isinstance(ev, dict):
            continue
        ed = str(ev.get("date") or "")
        if ed not in bar_close_by_date:
            continue
        cl = bar_close_by_date[ed]
        ev_c = dict(ev)
        ev_c["price"] = cl
        ev_c["high"] = cl
        ev_c["low"] = cl
        clean_events.append(ev_c)
        kd = str(ev_c.get("kind") or "")
        counts[kd] = counts.get(kd, 0) + 1

    pv_in = kline_layers.get("provenance") if isinstance(kline_layers.get("provenance"), dict) else {}
    return tag_record({
        "ready": True,
        "active_levels": active_levels,
        "historical_events": {
            "events": clean_events,
            "counts": counts,
            "total": len(clean_events),
        },
        "provenance": {
            "formula": pv_in.get("formula") or "層 1 由還原收盤計算區間高低、MA20/60/240 與 14 日收盤絕對變動 ATR ±2 倍；層 2 對齊公開事件",
            "source_tables": ["market_quotes", "crash_adj", "fin_filing_dates", "corporate_events"],
            "ohlc_mode": "close_only",
            "date_from": flat_bars[0]["time"] if flat_bars else None,
            "date_to": flat_bars[-1]["time"] if flat_bars else None,
        },
    }, TIER_PUBLIC)


def build_kline_layers(
    store: Store,
    code: str,
    bars: list[dict[str, Any]],
    ma20: list[dict[str, Any]],
    ma60: list[dict[str, Any]],
    ma240: list[dict[str, Any]],
    *,
    ohlc_source: str = "market_quotes_close_only",
    public_only: bool = False,
) -> dict[str, Any]:
    """組裝單股 KLineChart v10 雙圖層覆盤資料。

    - 層 1「價位上還在的（active_levels）」：區間高／低、近 20 日高低、MA20/60/240、
      14 日 ATR ±2 倍參考上下緣、未回補跳空缺口（僅於本機真實 OHLC 可得時計算）。
    - 層 2「已經發生的（historical_events）」：財報實際申報日、除權息／分割日、法說會、
      內部人事前轉讓申報、爆量異常日（成交量 >= 20 日均量 2.5 倍）。
    """
    if not bars:
        return tag_record({
            "ready": False,
            "active_levels": {"levels": [], "gaps": [], "atr14": None, "atr_pct": None, "atr_basis": None, "last_close": None},
            "historical_events": {"events": [], "counts": {}, "total": 0},
            "provenance": {
                "formula": "雙圖層拆分為「價位上還在的（支撐壓力／均線／ATR 參考區／缺口）」與「已經發生的（財報／除權息／法說／內部人轉讓／爆量）」",
                "source_tables": ["market_quotes", "crash_adj", "fin_filing_dates", "corporate_events"],
                "ohlc_mode": "close_only",
            },
        }, TIER_PUBLIC)

    bar_dates = [str(b["time"]) for b in bars]
    bar_by_date = {str(b["time"]): b for b in bars}
    d_from, d_to = bar_dates[0], bar_dates[-1]
    closes = [float(b["close"]) for b in bars]
    has_real_ohlc = (not public_only) and (ohlc_source != "market_quotes_close_only") and any(
        b.get("high") is not None and b.get("low") is not None and float(b["high"]) > float(b["low"])
        for b in bars[-30:]
    )

    # ── 層 1：價位上還在的（Active Levels）──
    active_levels = _compute_active_levels(bars, ma20, ma60, ma240, has_real_ohlc=has_real_ohlc)

    # ── 層 2：已經發生的（Historical Events）──
    def _align_bar_date(ev_date: str) -> str | None:
        if ev_date in bar_by_date:
            return ev_date
        idx = bisect.bisect_left(bar_dates, ev_date)
        if 0 <= idx < len(bar_dates):
            # 僅對齊 5 個日曆日內的次一交易日（例如週末公告對齊週一）
            try:
                gap_d = (dt.date.fromisoformat(bar_dates[idx]) - dt.date.fromisoformat(ev_date)).days
                if 0 <= gap_d <= 5:
                    return bar_dates[idx]
            except ValueError:
                return None
        return None

    events: list[dict[str, Any]] = []
    seen_ev: set[tuple[str, str, str]] = set()

    def _add_ev(ev_date: str, kind: str, short_tag: str, label: str, detail: str) -> None:
        aligned = _align_bar_date(ev_date)
        if not aligned:
            return
        dedup_k = (aligned, kind, short_tag)
        if dedup_k in seen_ev:
            return
        seen_ev.add(dedup_k)
        b = bar_by_date[aligned]
        events.append({
            "date": aligned,
            "raw_date": ev_date,
            "kind": kind,
            "short_tag": short_tag,
            "label": label,
            "detail": detail,
            "price": _r(b.get("close"), 2),
            "high": _r(b.get("high") if b.get("high") is not None else b.get("close"), 2),
            "low": _r(b.get("low") if b.get("low") is not None else b.get("close"), 2),
        })

    # 2a. 財報實際申報日（fin_filing_dates）
    for r in store.db.execute(
        "SELECT date, filed_date FROM fin_filing_dates WHERE code=? AND filed_date BETWEEN ? AND ? ORDER BY filed_date",
        (code, d_from, d_to),
    ):
        q_lbl = str(r["date"] or "")
        fd = str(r["filed_date"] or "")
        if fd:
            _add_ev(fd, "filing", f"報{q_lbl[-2:]}" if len(q_lbl) >= 2 else "財報", f"{q_lbl} 財報申報", f"MOPS 實際上傳日 {fd}")

    # 2b. 除權息／分割／減資日（crash_adj）
    kind_zh = {"ex": "除權息", "cap_red": "減資", "etf_split": "分割", "split": "分割"}
    for r in store.db.execute(
        "SELECT date, kind, factor, pre_close, ref_price FROM crash_adj WHERE code=? AND date BETWEEN ? AND ? ORDER BY date",
        (code, d_from, d_to),
    ):
        ed = str(r["date"] or "")
        kd = str(r["kind"] or "ex")
        kz = kind_zh.get(kd, "公司行動")
        fac = _r(r["factor"], 4)
        det = f"{kz}（還原係數 {fac}）" if fac else kz
        _add_ev(ed, "ex_div", kz[:2], det, f"前收 {_r(r['pre_close'])} → 參考價 {_r(r['ref_price'])}")

    # 2c. 法說會與內部人事前轉讓申報（corporate_events）
    for r in store.db.execute(
        "SELECT event_date, event_type, title, detail FROM corporate_events WHERE code=? AND event_date BETWEEN ? AND ? ORDER BY event_date",
        (code, d_from, d_to),
    ):
        ed = str(r["event_date"] or "")
        et = str(r["event_type"] or "")
        title = str(r["title"] or "")
        det = str(r["detail"] or "")
        if et == "conference":
            _add_ev(ed, "conference", "法說", title or "法人說明會", det[:90])
        elif et == "insider_transfer":
            _add_ev(ed, "insider", "轉讓", title or "內部人申報轉讓", det[:90])

    # 2d. 爆量異常日（成交量 >= 近 20 日均量 2.5 倍，純由 bars 公開成交量計算，完全對稱無側通道）
    vols = [float(b.get("volume") or 0.0) for b in bars]
    vol_spikes: list[tuple[str, float, float]] = []
    for i in range(20, len(bars)):
        prev_v = [v for v in vols[i - 20:i] if v > 0]
        if len(prev_v) < 10 or vols[i] <= 0:
            continue
        avg20 = sum(prev_v) / len(prev_v)
        ratio = vols[i] / avg20
        if ratio >= 2.5:
            chg = ((closes[i] / closes[i - 1] - 1.0) * 100.0) if closes[i - 1] > 0 else 0.0
            vol_spikes.append((bar_dates[i], round(ratio, 1), round(chg, 2)))
    for d_sp, ratio, chg in vol_spikes[-8:]:
        sgn = "+" if chg > 0 else ""
        _add_ev(d_sp, "vol_spike", f"量{ratio}x", f"爆量 {ratio} 倍（日變動 {sgn}{chg}%）", f"當日成交量達前 20 日均量 {ratio} 倍")

    events.sort(key=lambda e: (e["date"], e["kind"]))
    counts: dict[str, int] = {}
    for e in events:
        counts[e["kind"]] = counts.get(e["kind"], 0) + 1

    px_tbl = "prices" if has_real_ohlc else "market_quotes"
    return tag_record({
        "ready": True,
        "active_levels": active_levels,
        "historical_events": {
            "events": events,
            "counts": counts,
            "total": len(events),
        },
        "provenance": {
            "formula": "層 1 由還原 K 棒計算區間高低、MA20/60/240、14 日 ATR ±2 倍參考緣與未補缺口；層 2 對齊 MOPS 財報申報日、除權息、法說會、內部人轉讓與 2.5 倍爆量日",
            "source_tables": [px_tbl, "crash_adj", "fin_filing_dates", "corporate_events"],
            "ohlc_mode": "ohlc" if has_real_ohlc else "close_only",
            "date_from": d_from,
            "date_to": d_to,
        },
    }, TIER_PUBLIC)


# ── 二、台美股多層供應鏈拓撲視圖 ───────────────────────────────────────────────

_UPSTREAM_KEYS = ("上游", "材料", "設備", "IP", "磊晶", "特氣", "耗材", "晶圓代工", "綜合龍頭", "廠務耗材")
_DOWNSTREAM_KEYS = ("下游", "系統", "整機", "模組", "整合", "通路", "餐飲", "廠務工程", "貨櫃", "散裝")


def _classify_layer_bucket(raw_layer: str) -> str:
    s = str(raw_layer or "")
    if any(k in s for k in _DOWNSTREAM_KEYS):
        return "downstream"
    if any(k in s for k in _UPSTREAM_KEYS):
        return "upstream"
    return "midstream"


def build_supply_chain_topology(
    chains_slim: list[dict[str, Any]],
    slim_stocks: list[dict[str, Any]],
    us_customers: dict[str, Any] | None,
) -> dict[str, Any]:
    """將 16 條台股細分供應鏈與 10 家美股領先客戶組裝為結構化 4 層拓撲（美股錨點 ↔ 上／中／下游）。"""
    by_code = {str(s["c"]): s for s in (slim_stocks or [])}
    us_companies = (us_customers or {}).get("companies") or {}

    chain_nodes: dict[str, dict[str, Any]] = {}
    for ch in chains_slim or []:
        cid = str(ch.get("id") or "")
        if not cid:
            continue
        buckets: dict[str, list[dict[str, Any]]] = {"upstream": [], "midstream": [], "downstream": []}
        for m in ch.get("members") or []:
            code = str(m.get("code") or "")
            st = by_code.get(code)
            raw_layer = str(m.get("layer") or "")
            bkey = _classify_layer_bucket(raw_layer)
            buckets[bkey].append({
                "code": code,
                "name": (st.get("n") if st else None) or m.get("name") or code,
                "role": str(m.get("role") or ""),
                "layer_raw": raw_layer,
                "tier": str(m.get("tier") or ""),
                "price": st.get("p") if st else None,
                "cum_yoy": st.get("cy") if st else None,
                "gm": st.get("gm") if st else None,
                "gmy": st.get("gmy") if st else None,
                "om": st.get("om") if st else None,
                "roic": st.get("roic") if st else None,
                "pe": st.get("pe") if st else None,
                "ig": st.get("ig") if st else None,
                "f20": st.get("f20") if st else None,
                "cyc": st.get("cyc") if st else 0,
            })

        # 每層內按龍頭 → 一線核心 → 二線高彈性、累計年增排序
        tier_ord = {"龍頭": 0, "一線核心": 1, "二線高彈性": 2}
        layer_stats: dict[str, dict[str, Any]] = {}
        for lk, items in buckets.items():
            items.sort(key=lambda x: (tier_ord.get(x["tier"], 9), -(x["cum_yoy"] if x["cum_yoy"] is not None else -999)))
            cys = [x["cum_yoy"] for x in items if x["cum_yoy"] is not None]
            gms = [x["gm"] for x in items if x["gm"] is not None]
            strong = sum(1 for x in items if (x["cum_yoy"] or 0) >= 15 and (x["gmy"] or 0) >= 0)
            layer_stats[lk] = {
                "count": len(items),
                "avg_cum_yoy": round(sum(cys) / len(cys), 1) if cys else None,
                "avg_gm": round(sum(gms) / len(gms), 1) if gms else None,
                "strong_count": strong,
            }

        # 關聯美股領先客戶錨點
        us_anchors: list[dict[str, Any]] = []
        for tk in CHAIN_TO_US_ANCHORS.get(cid, ()):
            u = us_companies.get(tk)
            if isinstance(u, dict):
                us_anchors.append({
                    "ticker": tk,
                    "name": u.get("name") or tk,
                    "group": u.get("group") or "chip",
                    "fiscal_label": u.get("latest_fiscal_label") or "",
                    "rev_yoy_pct": u.get("rev_yoy_pct"),
                    "capex_q_usd_bn": _r((u.get("capex_q_usd_m") or 0) / 1000.0, 2) if u.get("capex_q_usd_m") is not None else None,
                    "capex_yoy_pct": u.get("capex_yoy_pct"),
                    "gross_margin_pct": u.get("gross_margin_pct"),
                    "inv_to_sales_ratio": u.get("inv_to_sales_ratio"),
                    "inv_signal": u.get("inv_signal") or "",
                })
            else:
                us_anchors.append({
                    "ticker": tk,
                    "name": tk,
                    "group": "anchor",
                    "fiscal_label": "未同步 SEC",
                    "rev_yoy_pct": None,
                    "capex_q_usd_bn": None,
                    "capex_yoy_pct": None,
                    "gross_margin_pct": None,
                    "inv_to_sales_ratio": None,
                    "inv_signal": "待執行 holdings.us_supply_chain --sync",
                })

        chain_nodes[cid] = {
            "id": cid,
            "name": ch.get("name") or cid,
            "summary": ch.get("summary") or "",
            "cyclical_risk": ch.get("cyclical_risk") or "",
            "us_anchors": us_anchors,
            "layers": buckets,
            "layer_stats": layer_stats,
        }

    return tag_record({
        "ready": bool(chain_nodes),
        "chain_count": len(chain_nodes),
        "chains": chain_nodes,
        "provenance": {
            "formula": "依 peers 16 條細分供應鏈之 layer 與 tier 歸類為上／中／下游三層，並透過 CHAIN_TO_US_ANCHORS 對應美股 SEC EDGAR 領先客戶指標",
            "source_tables": ["fin_market", "revenue", "per", "us_sec_facts"],
        },
    }, TIER_PUBLIC)


# ── 三、事件影響歸因引擎（Event Attribution：法說會／季報申報／除權息） ─────────

def _load_public_adj_series(
    store: Store,
    codes: set[str],
    date_from: str,
) -> dict[str, tuple[list[str], list[float]]]:
    """批次讀取公開 market_quotes + crash_adj 還原收盤序列（絕不讀 prices 表）。"""
    if not codes:
        return {}
    out: dict[str, tuple[list[str], list[float]]] = {}
    code_list = sorted(codes)
    # 分批查詢避免 SQLite 參數上限
    adj_map: dict[str, list[tuple[str, float]]] = {}
    for i in range(0, len(code_list), 400):
        chunk = code_list[i:i + 400]
        ph = ",".join("?" for _ in chunk)
        for r in store.db.execute(
            f"SELECT code, date, factor FROM crash_adj WHERE code IN ({ph}) AND factor IS NOT NULL ORDER BY code, date",
            chunk,
        ):
            if plausible_adj_factor(r["factor"]):
                adj_map.setdefault(str(r["code"]), []).append((str(r["date"]), float(r["factor"])))

        raw_px: dict[str, list[tuple[str, float]]] = {}
        for r in store.db.execute(
            f"SELECT code, date, close FROM market_quotes WHERE code IN ({ph}) AND date >= ? AND close IS NOT NULL AND close > 0 ORDER BY code, date",
            [*chunk, date_from],
        ):
            raw_px.setdefault(str(r["code"]), []).append((str(r["date"]), float(r["close"])))

        for c, rows in raw_px.items():
            adjs = adj_map.get(c, [])
            adj_dates = [x[0] for x in adjs]
            suffix = [1.0] * (len(adjs) + 1)
            for j in range(len(adjs) - 1, -1, -1):
                suffix[j] = suffix[j + 1] * adjs[j][1]
            ds: list[str] = []
            ps: list[float] = []
            for d_iso, cl in rows:
                idx = bisect.bisect_right(adj_dates, d_iso)
                fac = suffix[idx]
                ds.append(d_iso)
                ps.append(cl / fac if fac > 0 else cl)
            out[c] = (ds, ps)
    return out


def _summarize_event_group(
    group_id: str,
    label: str,
    desc: str,
    event_pairs: list[tuple[str, str]],
    px_map: dict[str, tuple[list[str], list[float]]],
    *,
    min_samples: int = 5,
    post_market_event: bool = True,
) -> dict[str, Any]:
    """對 (code, event_date) 事件群組計算 -5D、+1D、+5D、+20D 還原報酬統計。

    - post_market_event=True（財報申報、法說會多於盤後揭露）：基準價取事件日 t 收盤，
      +1D／+5D／+20D 為 t+1／t+5／t+20 收盤相對 t 收盤之可交易反應，防前視偏誤。
    - post_market_event=False（除權息於 t 日開盤前生效）：基準價取 t-1 還原收盤，
      +1D／+5D／+20D 為 t／t+4／t+19 還原收盤相對 t-1 之含息表現。
    """
    pre5: list[float] = []
    r1: list[float] = []
    r5: list[float] = []
    r20: list[float] = []
    dates_used: list[str] = []

    for code, ev_date in event_pairs:
        ser = px_map.get(code)
        if not ser:
            continue
        ds, ps = ser
        idx = bisect.bisect_left(ds, ev_date)
        if idx >= len(ds):
            continue
        # 僅納入事件日或 5 個日曆日內首個交易日
        try:
            gap = (dt.date.fromisoformat(ds[idx]) - dt.date.fromisoformat(ev_date)).days
        except ValueError:
            continue
        if gap < 0 or gap > 5:
            continue
        base_idx = idx if post_market_event else (idx - 1)
        if base_idx < 0 or ps[base_idx] <= 0:
            continue
        p0 = ps[base_idx]
        dates_used.append(ds[idx])

        if base_idx - 5 >= 0 and ps[base_idx - 5] > 0:
            v = (p0 / ps[base_idx - 5] - 1.0) * 100.0
            if -70.0 <= v <= 150.0:
                pre5.append(v)
        offsets = ((1, r1), (5, r5), (20, r20)) if post_market_event else ((0, r1), (4, r5), (19, r20))
        for offset, bucket in offsets:
            t_idx = idx + offset
            if t_idx < len(ps) and ps[t_idx] > 0:
                v = (ps[t_idx] / p0 - 1.0) * 100.0
                if -70.0 <= v <= 150.0:
                    bucket.append(v)

    def _agg(arr: list[float]) -> dict[str, Any]:
        if len(arr) < min_samples:
            return {"n": len(arr), "median": None, "mean": None, "win_rate": None, "ready": False}
        return {
            "n": len(arr),
            "median": round(statistics.median(arr), 2),
            "mean": round(sum(arr) / len(arr), 2),
            "win_rate": round(sum(1 for x in arr if x > 0) / len(arr) * 100.0, 1),
            "ready": True,
        }

    return {
        "id": group_id,
        "label": label,
        "desc": desc,
        "raw_events": len(event_pairs),
        "matched_events": len(dates_used),
        "date_from": min(dates_used) if dates_used else None,
        "date_to": max(dates_used) if dates_used else None,
        "pre_5d": _agg(pre5),
        "post_1d": _agg(r1),
        "post_5d": _agg(r5),
        "post_20d": _agg(r20),
    }


def build_event_attribution(
    store: Store,
    *,
    today: dt.date | None = None,
    min_samples: int = 5,
) -> dict[str, Any]:
    """建立全市場公開事件影響歸因統計（法說會／季報實際申報日／除權息日，100% 公開表）。"""
    ref_day = today or dt.date.today()
    # 參考交易日上限以 market_quotes 最新日期為準，避免納入尚未開盤之未來事件
    latest_mq_row = store.db.execute("SELECT MAX(date) AS d FROM market_quotes").fetchone()
    latest_mq = str(latest_mq_row["d"]) if (latest_mq_row and latest_mq_row["d"]) else ref_day.isoformat()
    try:
        cap_day = min(ref_day, dt.date.fromisoformat(latest_mq))
    except ValueError:
        cap_day = ref_day
    cap_iso = cap_day.isoformat()
    d_180 = (cap_day - dt.timedelta(days=200)).isoformat()
    d_365 = (cap_day - dt.timedelta(days=365)).isoformat()
    px_start = (cap_day - dt.timedelta(days=430)).isoformat()

    # 1. 法說會（歷史已發生）
    conf_pairs = [
        (str(r["code"]), str(r["event_date"]))
        for r in store.db.execute(
            "SELECT DISTINCT code, event_date FROM corporate_events WHERE event_type='conference' AND event_date BETWEEN ? AND ? ORDER BY event_date DESC LIMIT 900",
            (d_180, cap_iso),
        )
    ]

    # 2. 季報實際上傳日（並依該季毛利／營益年增拆出三率擴張 vs 毛利承壓對照組）
    filing_all: list[tuple[str, str]] = []
    filing_up: list[tuple[str, str]] = []
    filing_dn: list[tuple[str, str]] = []
    fin_margin: dict[tuple[str, str], tuple[float | None, float | None]] = {}
    for r in store.db.execute(
        "SELECT code, date, revenue_q, gross_q, op_inc_q FROM fin_market WHERE revenue_q IS NOT NULL AND revenue_q > 0"
    ):
        rev = float(r["revenue_q"])
        gm = (float(r["gross_q"]) / rev * 100.0) if r["gross_q"] is not None else None
        om = (float(r["op_inc_q"]) / rev * 100.0) if r["op_inc_q"] is not None else None
        fin_margin[(str(r["code"]), str(r["date"]))] = (gm, om)

    for r in store.db.execute(
        "SELECT DISTINCT code, date, filed_date FROM fin_filing_dates WHERE filed_date BETWEEN ? AND ? ORDER BY filed_date DESC LIMIT 1800",
        (d_180, cap_iso),
    ):
        c, q, fd = str(r["code"]), str(r["date"]), str(r["filed_date"])
        filing_all.append((c, fd))
        if len(q) == 6 and q[4] == "Q" and q[:4].isdigit():
            prev_q = f"{int(q[:4]) - 1}Q{q[5]}"
            cur_m = fin_margin.get((c, q))
            prv_m = fin_margin.get((c, prev_q))
            if cur_m and prv_m and cur_m[0] is not None and prv_m[0] is not None and cur_m[1] is not None and prv_m[1] is not None:
                if cur_m[0] > prv_m[0] + 0.5 and cur_m[1] > prv_m[1] + 0.5:
                    filing_up.append((c, fd))
                elif cur_m[0] < prv_m[0] - 1.0:
                    filing_dn.append((c, fd))

    # 3. 除權息日（還原後填權息表現）
    ex_pairs = [
        (str(r["code"]), str(r["date"]))
        for r in store.db.execute(
            "SELECT DISTINCT code, date FROM crash_adj WHERE kind='ex' AND date BETWEEN ? AND ? ORDER BY date DESC LIMIT 1200",
            (d_365, cap_iso),
        )
    ]

    all_codes = {c for pairs in (conf_pairs, filing_all, ex_pairs) for (c, _) in pairs}
    px_map = _load_public_adj_series(store, all_codes, px_start)

    groups = [
        _summarize_event_group(
            "filing_margin_up",
            "季報申報日｜毛利＋營益雙升組",
            "實際財報上傳日：當季毛利率與營益率皆年增 > 0.5 點",
            filing_up, px_map, min_samples=min_samples,
        ),
        _summarize_event_group(
            "filing_margin_dn",
            "季報申報日｜毛利下滑組",
            "實際財報上傳日：當季毛利率較去年同期下滑 > 1.0 點",
            filing_dn, px_map, min_samples=min_samples,
        ),
        _summarize_event_group(
            "filing_all",
            "季報申報日｜全市場基準",
            "近 200 天 MOPS 實際上傳財報日（含所有產業）",
            filing_all, px_map, min_samples=min_samples,
        ),
        _summarize_event_group(
            "conference",
            "法人說明會事件日",
            "近 200 天已舉辦之上市櫃法說會（不含未來排程）",
            conf_pairs, px_map, min_samples=min_samples,
        ),
        _summarize_event_group(
            "ex_dividend",
            "除權息還原表現",
            "近 1 年除權息日以還原價計算填權息節奏（含息真實報酬）",
            ex_pairs, px_map, min_samples=min_samples, post_market_event=False,
        ),
    ]

    ready = any(
        g["post_1d"]["ready"] or g["post_5d"]["ready"] or g["post_20d"]["ready"]
        for g in groups
    )
    return tag_record({
        "ready": ready,
        "as_of": cap_iso,
        "min_samples": min_samples,
        "groups": groups,
        "provenance": {
            "formula": "財報申報與法說會多屬盤後揭露，基準價取事件日 t 收盤並計算 t+1／t+5／t+20 可交易還原報酬（防前視）；除權息於 t 開盤前生效，取 t-1 還原價為基準計算 t／t+4／t+19；單筆極端值限於 [-70%, +150%]，有效樣本 < 5 標示樣本不足",
            "source_tables": ["market_quotes", "crash_adj", "fin_filing_dates", "fin_market", "corporate_events"],
            "as_of": cap_iso,
        },
    }, TIER_PUBLIC)


# ── 四、跨資產滾動相關性矩陣（60D / 120D，嚴格共同交易日交集） ──────────────────

CROSS_ASSET_SPECS: tuple[dict[str, str], ...] = (
    {"id": "TAIEX", "label": "加權指數", "group": "指數", "kind": "taiex", "unit": "日報酬%"},
    {"id": "TPEx", "label": "櫃買指數", "group": "指數", "kind": "tpex", "unit": "日報酬%"},
    {"id": "0050", "label": "0050 含息", "group": "ETF", "kind": "quote", "code": "0050", "unit": "日報酬%"},
    {"id": "2330", "label": "台積電", "group": "半導體", "kind": "quote", "code": "2330", "unit": "日報酬%"},
    {"id": "2454", "label": "聯發科", "group": "IC設計", "kind": "quote", "code": "2454", "unit": "日報酬%"},
    {"id": "3017", "label": "奇鋐", "group": "AI散熱", "kind": "quote", "code": "3017", "unit": "日報酬%"},
    {"id": "2881", "label": "富邦金", "group": "金融", "kind": "quote", "code": "2881", "unit": "日報酬%"},
    {"id": "VIX", "label": "CBOE VIX", "group": "恐慌", "kind": "stat_pct", "col": "vix", "unit": "日變動%"},
    {"id": "US10Y", "label": "美債10Y", "group": "利率", "kind": "stat_diff", "col": "us10y", "unit": "日變動差"},
    {"id": "USDTWD", "label": "美元台幣", "group": "匯率", "kind": "stat_pct", "col": "usdtwd", "unit": "日變動%"},
)


def _pair_changes_on_common_dates(
    map_a: dict[str, float],
    diff_a: bool,
    map_b: dict[str, float],
    diff_b: bool,
    window: int,
) -> tuple[list[float], list[float], list[str]]:
    """先取兩資產原始收盤／指標的嚴格共同日期交集，再依相鄰共同交易日計算同區間變動，避免跨休市日 2D 配 1D。"""
    common_dates = sorted(map_a.keys() & map_b.keys())
    if len(common_dates) < 2:
        return [], [], []
    # 需要 window 個變動點，故取最近 window + 1 個共同日期
    sub = common_dates[-(window + 1):]
    xs: list[float] = []
    ys: list[float] = []
    used_dates: list[str] = []
    for idx in range(1, len(sub)):
        d_prev, d_cur = sub[idx - 1], sub[idx]
        va0, va1 = map_a[d_prev], map_a[d_cur]
        vb0, vb1 = map_b[d_prev], map_b[d_cur]
        if (not diff_a and va0 <= 0) or (not diff_b and vb0 <= 0):
            continue
        ca = (va1 - va0) if diff_a else (va1 / va0 - 1.0)
        cb = (vb1 - vb0) if diff_b else (vb1 / vb0 - 1.0)
        xs.append(ca)
        ys.append(cb)
        used_dates.append(d_cur)
    return xs, ys, used_dates


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 1e-18 or syy <= 1e-18:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    val = sxy / math.sqrt(sxx * syy)
    return round(max(-1.0, min(1.0, val)), 2)


def build_cross_asset_corr(
    store: Store,
    *,
    windows: tuple[int, ...] = (60, 120),
    min_overlap: int = 20,
) -> dict[str, Any]:
    """建立跨資產滾動相關性矩陣（100% 本機公開日頻序列，嚴格先取共同交易日再算相鄰變動，零造假）。"""
    # 批次載入股價／ETF 還原序列（取近 450 天確保足夠涵蓋 120D 視窗）
    latest_row = store.db.execute("SELECT MAX(date) AS d FROM market_quotes").fetchone()
    latest_d = str(latest_row["d"]) if (latest_row and latest_row["d"]) else dt.date.today().isoformat()
    try:
        date_from = (dt.date.fromisoformat(latest_d) - dt.timedelta(days=460)).isoformat()
    except ValueError:
        date_from = "2024-01-01"

    quote_codes = {sp["code"] for sp in CROSS_ASSET_SPECS if sp["kind"] == "quote"}
    px_map = _load_public_adj_series(store, quote_codes, date_from)

    taiex_rows = [
        (str(r["date"]), float(r["close"]))
        for r in store.db.execute("SELECT date, close FROM taiex WHERE date >= ? AND close > 0 ORDER BY date", (date_from,))
    ]
    tpex_rows = [
        (str(r["date"]), float(r["close"]))
        for r in store.db.execute("SELECT date, close FROM tpex_index WHERE date >= ? AND close > 0 ORDER BY date", (date_from,))
    ]
    stat_cols = ("vix", "us10y", "usdtwd")
    stat_series: dict[str, list[tuple[str, float]]] = {c: [] for c in stat_cols}
    for r in store.db.execute(
        "SELECT date, vix, us10y, usdtwd FROM market_stats WHERE date >= ? ORDER BY date",
        (date_from,),
    ):
        d_iso = str(r["date"])
        for col in stat_cols:
            if r[col] is not None:
                stat_series[col].append((d_iso, float(r[col])))

    levels_by_id: dict[str, dict[str, float]] = {}
    diff_mode_by_id: dict[str, bool] = {}
    active_assets: list[dict[str, Any]] = []
    for sp in CROSS_ASSET_SPECS:
        aid = sp["id"]
        kind = sp["kind"]
        diff_mode = (kind == "stat_diff")
        if kind == "taiex":
            rows = taiex_rows
        elif kind == "tpex":
            rows = tpex_rows
        elif kind == "quote":
            ser = px_map.get(sp["code"])
            rows = list(zip(ser[0], ser[1])) if ser else []
        else:
            rows = stat_series.get(sp["col"], [])
        lvl_map = {d_iso: val for d_iso, val in rows if diff_mode or val > 0}
        # 至少需 min_overlap + 1 個原始點才能產生 min_overlap 筆日變動
        if len(lvl_map) >= min_overlap + 1:
            ds_sorted = sorted(lvl_map.keys())
            levels_by_id[aid] = lvl_map
            diff_mode_by_id[aid] = diff_mode
            active_assets.append({
                "id": aid,
                "label": sp["label"],
                "group": sp["group"],
                "unit": sp["unit"],
                "obs": len(lvl_map) - 1,
                "date_from": ds_sorted[0],
                "date_to": ds_sorted[-1],
            })

    if len(active_assets) < 2:
        return tag_record({
            "ready": False,
            "assets": active_assets,
            "windows": {},
            "provenance": {
                "formula": "各資產對嚴格先取共同交易日交集再算相鄰期變動並求皮爾森相關係數，共同樣本 < 20 標示樣本不足（台股與美股 VIX／美債 10Y 存在跨時區收盤落差，以同曆日對齊）",
                "source_tables": ["taiex", "tpex_index", "market_quotes", "crash_adj", "market_stats"],
            },
        }, TIER_PUBLIC)

    win_out: dict[str, dict[str, Any]] = {}
    for w in windows:
        n_assets = len(active_assets)
        matrix: list[list[float | None]] = [[None] * n_assets for _ in range(n_assets)]
        overlaps: list[list[int]] = [[0] * n_assets for _ in range(n_assets)]
        pairs_pos: list[dict[str, Any]] = []
        pairs_neg: list[dict[str, Any]] = []

        for i in range(n_assets):
            ai = active_assets[i]
            li = levels_by_id[ai["id"]]
            di = diff_mode_by_id[ai["id"]]
            matrix[i][i] = 1.0
            overlaps[i][i] = min(w, max(0, len(li) - 1))
            for j in range(i + 1, n_assets):
                aj = active_assets[j]
                lj = levels_by_id[aj["id"]]
                dj = diff_mode_by_id[aj["id"]]
                xs, ys, used_dates = _pair_changes_on_common_dates(li, di, lj, dj, w)
                ov = len(xs)
                overlaps[i][j] = ov
                overlaps[j][i] = ov
                if ov >= min_overlap:
                    r_val = _pearson(xs, ys)
                    matrix[i][j] = r_val
                    matrix[j][i] = r_val
                    if r_val is not None:
                        item = {
                            "a": ai["id"], "a_label": ai["label"],
                            "b": aj["id"], "b_label": aj["label"],
                            "r": r_val, "n": ov,
                            "date_from": used_dates[0], "date_to": used_dates[-1],
                        }
                        if r_val >= 0:
                            pairs_pos.append(item)
                        else:
                            pairs_neg.append(item)

        pairs_pos.sort(key=lambda x: x["r"], reverse=True)
        pairs_neg.sort(key=lambda x: x["r"])
        win_out[str(w)] = {
            "window": w,
            "matrix": matrix,
            "overlaps": overlaps,
            "top_positive": pairs_pos[:4],
            "top_negative": pairs_neg[:4],
        }

    return tag_record({
        "ready": True,
        "min_overlap": min_overlap,
        "assets": active_assets,
        "windows": win_out,
        "provenance": {
            "formula": "每組資產對先取原始數值之共同交易日交集，再依相鄰共同日計算變動率（指數／個股／VIX／匯率）或變動差（美債 10Y 殖利率），最後取最近 W 期計算皮爾森相關係數，不內插補值、樣本 < 20 標示不足；註：台股收盤與美股 VIX／美債 10Y 存在跨時區收盤落差，採同曆日對齊不代表盤中同步性",
            "source_tables": ["taiex", "tpex_index", "market_quotes", "crash_adj", "market_stats"],
            "as_of": latest_d,
        },
    }, TIER_PUBLIC)


__all__ = [
    "CROSS_ASSET_SPECS",
    "DISCLAIMER",
    "build_cross_asset_corr",
    "build_event_attribution",
    "build_kline_layers",
    "build_supply_chain_topology",
    "sanitize_kline_layers_close_only",
]
