"""由本機資料庫算每檔持股的指標。純計算，不連網。每個值都附 date 與 src。"""
from __future__ import annotations

import datetime as dt

CHART_DAYS = 260  # 圖上顯示約一年的日 K
PRICE_DAYS = CHART_DAYS + 239 + 5  # 從資料庫讀的日 K 天數：圖上每天都要有年線


def sma(xs: list[float], n: int) -> float | None:
    return sum(xs[-n:]) / n if len(xs) >= n else None


def rsi(closes: list[float], n: int = 14) -> float | None:
    """Wilder RSI。"""
    if len(closes) < n + 1:
        return None
    gains = losses = 0.0
    for a, b in zip(closes[:n], closes[1:n + 1]):
        d = b - a
        gains += max(d, 0)
        losses += max(-d, 0)
    ag, al = gains / n, losses / n
    for a, b in zip(closes[n:], closes[n + 1:]):
        d = b - a
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
    if al == 0:
        return 100.0
    return round(100 - 100 / (1 + ag / al), 1)


def pct(a, b):
    return None if a is None or not b else round((a / b - 1) * 100, 2)


def _v(value, date=None, src=None, note=None):
    return {"v": value, "date": date, "src": src, "note": note}


def price_metrics(prices: list[dict]) -> dict:
    px = [p for p in prices if p.get("close") is not None]
    if not px:
        return {"close": _v(None, note="沒有行情")}
    last = px[-1]
    # 若傳入序列已由 Store.adjusted_prices 附上向前對齊最新市價之除權息／減資還原欄位，優先用於報酬、均線與回撤計算
    closes = [p["adj_close"] if p.get("adj_close") is not None else p["close"] for p in px]
    cur_c = closes[-1]
    d, src = last["date"], last["src"]
    out = {"close": _v(last["close"], d, src)}
    out["chg1d"] = _v(pct(closes[-1], closes[-2]) if len(closes) >= 2 else None, d, src)
    ma60, ma240 = sma(closes, 60), sma(closes, 240)
    note = None if len(closes) >= 240 else f"日 K 只有 {len(closes)} 天，年線需 240 天"
    ma20 = sma(closes, 20)
    out["ma20"] = _v(round(ma20, 2) if ma20 else None, d, src)
    if len(closes) >= 26:
        prev_ma20 = sum(closes[-21:-1]) / 20
        out["ma20_slope_down"] = ma20 <= sum(closes[-25:-5]) / 20  # 月線比 5 天前持平或下彎
        out["ma20_break"] = closes[-1] < ma20 and closes[-2] >= prev_ma20
    out["ma60"] = _v(round(ma60, 2) if ma60 else None, d, src, None if ma60 else f"日 K 只有 {len(closes)} 天")
    out["ma240"] = _v(round(ma240, 2) if ma240 else None, d, src, note)
    out["vs_ma60"] = _v(pct(cur_c, ma60), d, src)
    out["vs_ma240"] = _v(pct(cur_c, ma240), d, src, note)
    # 前一日相對年線（判斷「今天跌破」）
    if len(closes) >= 241:
        prev_ma240 = sum(closes[-241:-1]) / 240
        out["prev_above_ma240"] = closes[-2] >= prev_ma240
    win = px[-250:]
    highs = [
        p["adj_high"] if p.get("adj_high") is not None else (p["high"] if p.get("high") is not None else p["close"])
        for p in win
    ]
    hi = round(max(highs), 2)
    hi_date = win[highs.index(max(highs))]["date"]
    out["high52"] = _v(hi, hi_date, src, None if len(px) >= 240 else f"只有 {len(px)} 天資料")
    out["from_high52"] = _v(pct(cur_c, hi), d, src)
    out["rsi14"] = _v(rsi(closes[-120:]), d, src)
    out["days"] = len(px)
    # 預先計算近 CHART_DAYS 每日的 60 日與 240 日還原均線，減少傳給前端的冗餘日 K 體積
    start = max(0, len(px) - CHART_DAYS)
    ohlc = []
    for i in range(start, len(px)):
        p = px[i]
        m60 = round(sum(closes[i - 59:i + 1]) / 60, 2) if i >= 59 else None
        m240 = round(sum(closes[i - 239:i + 1]) / 240, 2) if i >= 239 else None
        raw_c = p["close"]
        adj_c = p.get("adj_close")
        if adj_c is not None and raw_c and raw_c > 0:
            ratio = adj_c / raw_c
            o_v = p.get("adj_open") if p.get("adj_open") is not None else round((p.get("open") or raw_c) * ratio, 2)
            h_v = p.get("adj_high") if p.get("adj_high") is not None else round((p.get("high") or raw_c) * ratio, 2)
            l_v = p.get("adj_low") if p.get("adj_low") is not None else round((p.get("low") or raw_c) * ratio, 2)
            c_v = round(adj_c, 2)
        else:
            o_v = p.get("open") or raw_c
            h_v = p.get("high") or raw_c
            l_v = p.get("low") or raw_c
            c_v = raw_c
        ohlc.append([p["date"], o_v, h_v, l_v, c_v, m60, m240])
    out["ohlc"] = ohlc
    return out


def chip_metrics(insti: list[dict], margin: list[dict], sbl: list[dict], per: list[dict], tdcc: list[dict]) -> dict:
    out = {}
    if insti:
        last = insti[-1]
        f = [r["foreign_net"] or 0 for r in insti]
        t = [r["trust"] or 0 for r in insti]
        out["foreign_1d"] = _v(round(f[-1]), last["date"], last["src"])
        out["foreign_5d"] = _v(round(sum(f[-5:])), last["date"], last["src"], None if len(f) >= 5 else f"只有 {len(f)} 天")
        out["foreign_20d"] = _v(round(sum(f[-20:])), last["date"], last["src"], None if len(f) >= 20 else f"只有 {len(f)} 天")
        out["trust_5d"] = _v(round(sum(t[-5:])), last["date"], last["src"])
        streak = 0
        for x in reversed(f):
            if x < 0 and streak <= 0:
                streak -= 1
            elif x > 0 and streak >= 0:
                streak += 1
            else:
                break
        out["foreign_streak"] = _v(streak, last["date"], last["src"], "正數連買天數、負數連賣天數")
    if margin:
        last = margin[-1]
        m = [r["margin"] for r in margin if r["margin"] is not None]
        out["margin"] = _v(last["margin"], last["date"], last["src"])
        out["margin_5d_pct"] = _v(pct(m[-1], m[-6]) if len(m) >= 6 else None, last["date"], last["src"])
        out["short"] = _v(last["short"], last["date"], last["src"])
    if sbl:
        last = sbl[-1]
        sells = [r["sbl_sell"] or 0 for r in sbl]
        avg20 = sum(sells[-21:-1]) / max(1, len(sells[-21:-1]))
        out["sbl_bal"] = _v(round(last["sbl_bal"] or 0), last["date"], last["src"])
        out["sbl_sell_1d"] = _v(round(sells[-1]), last["date"], last["src"])
        out["sbl_sell_avg20"] = _v(round(avg20, 1), last["date"], last["src"])
        b = [r["sbl_bal"] or 0 for r in sbl]
        out["sbl_bal_5d_pct"] = _v(pct(b[-1], b[-6]) if len(b) >= 6 else None, last["date"], last["src"])
    if per:
        last = per[-1]
        out["pe"] = _v(last["pe"], last["date"], last["src"])
        out["pb"] = _v(last["pb"], last["date"], last["src"])
        out["yield"] = _v(last["yield"], last["date"], last["src"])
    if tdcc:
        last = tdcc[-1]
        out["big400"] = _v(last["big400_pct"], last["date"], last["src"], "集保 400 張以上持股比例（%）")
        if len(tdcc) >= 2:
            b400_cur, b400_prev = last.get("big400_pct"), tdcc[-2].get("big400_pct")
            b1000_cur, b1000_prev = last.get("big1000_pct"), tdcc[-2].get("big1000_pct")
            out["big400_wchg"] = _v(
                round(b400_cur - b400_prev, 2) if (b400_cur is not None and b400_prev is not None) else None,
                last["date"], last["src"],
            )
            out["big1000_wchg"] = _v(
                round(b1000_cur - b1000_prev, 2) if (b1000_cur is not None and b1000_prev is not None) else None,
                last["date"], last["src"],
            )
    return out


def ua_metrics(ua: dict | None, prev: dict | None, close: float | None, today: dt.date) -> dict:
    if not ua:
        return {"ua_status": _v("未讀", note="這檔還沒讀優分析")}
    src = ua.get("src")
    eps = ua.get("eps", {})
    out = {"ua_eps": eps, "ua_note": ua.get("note"), "ua_class": ua.get("nav_class"), "ua_cycle": ua.get("cycle_stage"),
           "ua_src": src, "ua_read": ua.get("_asof")}
    d = ua.get("est_date")
    if d:
        age = (today - dt.date.fromisoformat(d)).days
        out["est_date"] = _v(d, d, src)
        out["est_age"] = _v(age, d, src)
    else:
        out["est_date"] = _v(None, None, src, ua.get("note") or "沒有法人預估")
    e26, e27 = eps.get("2026f"), eps.get("2027f")
    if e26 is not None and e27 is not None and 0 < e26 < 1:
        out["g27"] = _v(None, d, src, f"2026f EPS {e26} 基期過低，不算成長率")
    elif e26 and e27 and e26 > 0:
        out["g27"] = _v(round((e27 / e26 - 1) * 100, 1), d, src, "2027f EPS ÷ 2026f EPS − 1")
    if close and e27 and e27 > 0:
        out["fpe27"] = _v(round(close / e27, 1), d, src, "收盤價 ÷ 2027f EPS")
    elif close and e26 and e26 > 0:
        out["fpe26"] = _v(round(close / e26, 1), d, src, "收盤價 ÷ 2026f EPS")
    if prev:
        changes = []
        for k in ("2026f", "2027f"):
            a, b = (prev.get("eps") or {}).get(k), eps.get(k)
            if a is not None and b is not None and a != b:
                changes.append({"year": k, "from": a, "to": b, "pct": round((b / a - 1) * 100, 1) if a > 0 else None})
        out["ua_revisions"] = changes
        out["ua_prev_read"] = prev.get("_asof")
    return out


def branch_metrics(code: str, store, keyinfo: dict | None, prices: list[dict]) -> dict:
    """分點：籌碼集中度（1 日、20 日）、122 家分點交易性格預警，以及關鍵／隔日沖分點今日動作。"""
    from .branches import analyze_top_branch_styles, concentration, get_broker_profile
    out = {}
    vols = [p.get("volume") or 0 for p in prices]
    for period, n in (("1d", 1), ("20d", 20)):
        r = store.db.execute("SELECT * FROM br_sum WHERE code=? AND period=? ORDER BY date DESC LIMIT 1",
                             (code, period)).fetchone()
        if r and len(vols) >= n:
            r = dict(r)
            out[f"conc_{period}"] = _v(concentration(r, sum(vols[-n:])), r["date"], r["src"],
                                       "(前 15 大買超合計 − 前 15 大賣超合計) ÷ 期間成交量")

    # 最新一日前 15 大買賣超分點性格剖析（免依賴一年逐日 br_daily，有 br_top 即可啟用隔日沖倒貨預警）
    r_d = store.db.execute("SELECT MAX(date) FROM br_top WHERE code=? AND period='1d'", (code,)).fetchone()
    today_top = r_d[0] if r_d else None
    top_rows_today: list[dict] = []
    if today_top:
        top_rows_today = [
            dict(x) for x in store.db.execute(
                "SELECT * FROM br_top WHERE code=? AND period='1d' AND date=? ORDER BY side, rank",
                (code, today_top),
            )
        ]
        buy_top = [x for x in top_rows_today if x["side"] == "buy"]
        sell_top = [x for x in top_rows_today if x["side"] == "sell"]
        vol_day = next(
            (p.get("volume") for p in reversed(prices) if p.get("date") == today_top and (p.get("volume") or 0) > 0),
            None,
        )
        style = analyze_top_branch_styles(buy_top, sell_top, volume_lots=vol_day)
        style["date"] = today_top
        style["src"] = top_rows_today[0].get("src") if top_rows_today else None
        out["branch_style"] = style

    if not keyinfo:
        return out
    kbs = []
    for k in keyinfo.get("branches", []):
        kd = dict(k)
        if "known_patterns" not in kd:
            prof = get_broker_profile(kd.get("name") or "")
            kd["known_patterns"] = list(prof.get("patterns") or []) if prof else []
            kd["known_tier"] = prof.get("tier") if prof else None
        kbs.append(kd)
    out["key_branches"] = kbs
    out["key_asof"] = keyinfo.get("asof")
    acts = []
    if today_top and top_rows_today:
        top = {x["branch_id"]: x for x in top_rows_today}
        for k in out["key_branches"]:
            t = top.get(k["branch_id"])
            if t:
                net = t["net"] if t["side"] == "buy" else -t["net"]
                avg = (k.get("buy", 0) + k.get("sell", 0)) / max(1, k.get("days", 1))  # 這個分點平常每日成交（張）
                acts.append({"branch_id": k["branch_id"], "name": k["name"], "role": k["role"], "type": k["type"],
                             "known_patterns": k.get("known_patterns") or [],
                             "net": net, "pct": t["pct"], "x": round(abs(net) / avg, 1) if avg else None,
                             "date": today_top, "src": t["src"]})
    out["branch_today"] = acts
    return out
