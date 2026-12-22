"""持股提醒規則。只列事實與依據，不給買賣建議。

每條提醒：{code, name, rule, level, text, basis, date, src}
- level：change（今天有變化，會進「今天有變化的持股」）、watch（持續狀態，列在總表旁）。
- 門檻集中在 THRESHOLDS，之後可依 Ryan 的偏好調整。
"""
from __future__ import annotations

THRESHOLDS = {
    "est_stale_days": 183,        # 法人預估超過 6 個月（作弊工具條件「預估日期 6 個月以內」）
    "revision_pct": 3.0,          # 2026f／2027f EPS 變動超過 3% 視為上修或下修
    "margin_5d_pct": 20.0,        # 融資餘額 5 日增加超過 20%
    "margin_min_lots": 300,       # 融資餘額至少 300 張才看暴增（避免小基數誤報）
    "sbl_spike_x": 3.0,           # 借券賣出超過 20 日均量 3 倍
    "sbl_min_lots": 100,
    "big_drop_pct": -7.0,         # 單日跌幅
    "big400_wchg": -1.0,          # 集保 400 張以上大戶比例單週減少 1 個百分點
    "foreign_sell_streak": -5,    # 外資連賣 5 天
    "key_branch_pct": 5.0,        # 關鍵分點當天淨買賣佔成交量 5% 以上
    "key_branch_x": 2.0,          # 而且是該分點平常每日成交的 2 倍以上（關鍵分點幾乎天天進前 15 大，不設門檻會洗版）
    "conc_big": 20.0,             # 權證小哥：一日籌碼集中度 20% 以上大買、-20% 以下大賣
    "big1000_wchg": -3.0,         # 千張大戶比例單週減 3 個百分點（權證小哥：一週掉 3% 算大）
    "overnight_buy_pct": 30.0,    # 122 家分點性格庫：隔日沖佔前 15 大買超達 30% 以上預警
    "overnight_vol_pct": 8.0,     # 隔日沖買超佔當日總成交量達 8% 以上預警
}


def _a(h, rule, level, text, basis, date=None, src=None):
    return {"code": h["code"], "name": h["name"], "rule": rule, "level": level, "text": text, "basis": basis,
            "date": date, "src": src}


def _val(m, k):
    x = m.get(k)
    return x.get("v") if isinstance(x, dict) else None


def evaluate(h: dict, t: dict = THRESHOLDS) -> list[dict]:
    """h：build 組好的一列（含 metrics）。"""
    m = h["m"]
    out = []
    close = m.get("close", {})
    d, src = close.get("date"), close.get("src")

    # 1. 法人預估上修、下修（跟前一次讀優分析比）
    for c in m.get("ua_revisions") or []:
        if c["pct"] is None or abs(c["pct"]) >= t["revision_pct"]:
            word = "上修" if c["to"] > c["from"] else "下修"
            out.append(_a(h, "ua_revision", "change", f"法人預估 {c['year']} EPS {word}：{c['from']} → {c['to']}",
                          f"優分析法人共識，與 {m.get('ua_prev_read')} 讀取的值比較", m.get("ua_read"), m.get("ua_src")))

    # 2. 法人預估過舊或沒有
    est = m.get("est_date", {})
    age = _val(m, "est_age")
    has_fc = any(isinstance(k, str) and k.endswith("f") and v is not None for k, v in (m.get("ua_eps") or {}).items())
    if est and est.get("v") is None and "ua_status" not in m and has_fc:
        out.append(_a(h, "ua_date_missing", "watch", "有法人預估但日期沒讀到", "下次讀優分析時補預估日期",
                      m.get("ua_read"), m.get("ua_src")))
    elif est and est.get("v") is None and "ua_status" not in m:
        out.append(_a(h, "ua_none", "watch", "沒有法人預估", "估值數字參考價值低，改看月營收與季報實際值",
                      m.get("ua_read"), m.get("ua_src")))
    elif age is not None and age > t["est_stale_days"]:
        out.append(_a(h, "ua_stale", "watch", f"法人預估已 {age} 天（{est['v']}）",
                      f"超過 {t['est_stale_days']} 天；方法庫：作弊工具要求預估日期 6 個月以內", est["v"], m.get("ua_src")))

    # 3. 年線
    vs = _val(m, "vs_ma240")
    if vs is not None and vs < 0:
        if m.get("prev_above_ma240"):
            out.append(_a(h, "ma240_break", "change", f"今天跌破年線（收盤低於 240 日均線 {abs(vs)}%）",
                          f"收盤 {close.get('v')}，年線 {_val(m, 'ma240')}", d, src))
        else:
            out.append(_a(h, "below_ma240", "watch", f"在年線下 {abs(vs)}%", f"年線 {_val(m, 'ma240')}", d, src))

    # 4. 單日大跌
    chg = _val(m, "chg1d")
    if chg is not None and chg <= t["big_drop_pct"]:
        out.append(_a(h, "big_drop", "change", f"單日跌 {chg}%", f"收盤 {close.get('v')}", d, src))

    # 5. 融資暴增
    mg, mg5 = _val(m, "margin"), _val(m, "margin_5d_pct")
    if mg and mg5 is not None and mg >= t["margin_min_lots"] and mg5 >= t["margin_5d_pct"]:
        x = m["margin"]
        out.append(_a(h, "margin_surge", "change", f"融資 5 日增 {mg5}%（餘額 {int(mg):,} 張）",
                      f"門檻 {t['margin_5d_pct']}%、餘額至少 {t['margin_min_lots']} 張", x["date"], x["src"]))

    # 6. 借券賣出放量
    s1, s20 = _val(m, "sbl_sell_1d"), _val(m, "sbl_sell_avg20")
    if s1 is not None and s1 >= t["sbl_min_lots"] and s20 is not None:
        if s20 > 0 and s1 >= s20 * t["sbl_spike_x"]:
            x = m["sbl_sell_1d"]
            out.append(_a(h, "sbl_spike", "change", f"借券賣出 {int(s1):,} 張，是 20 日均量 {s20} 張的 {round(s1 / s20, 1)} 倍",
                          f"門檻 {t['sbl_spike_x']} 倍", x["date"], x["src"]))
        elif s20 == 0:
            x = m["sbl_sell_1d"]
            out.append(_a(h, "sbl_spike", "change", f"借券賣出突增 {int(s1):,} 張（前 20 日均量為 0 張）",
                          f"門檻 {t['sbl_min_lots']} 張以上", x["date"], x["src"]))

    # 7. 外資連賣
    st = _val(m, "foreign_streak")
    if st is not None and st <= t["foreign_sell_streak"]:
        x = m["foreign_streak"]
        f5 = _val(m, "foreign_5d")
        f5_txt = f"（5 日合計 {f5:,} 張）" if f5 is not None else ""
        out.append(_a(h, "foreign_streak", "watch", f"外資連賣 {abs(st)} 天{f5_txt}",
                      "三大法人買賣超日報", x["date"], x["src"]))

    # 8. 集保大戶週變化
    bw = _val(m, "big400_wchg")
    if bw is not None and bw <= t["big400_wchg"]:
        x = m["big400_wchg"]
        out.append(_a(h, "big400_drop", "change", f"400 張以上大戶比例單週減 {abs(bw)} 個百分點",
                      "集保股權分散表", x["date"], x["src"]))

    # 8b. 千張大戶週變化（權證小哥 OmB3hJSxQyk 01:30「一週掉 3 趴就算大」）
    b1 = _val(m, "big1000_wchg")
    if b1 is not None and b1 <= t["big1000_wchg"]:
        x = m["big1000_wchg"]
        out.append(_a(h, "big1000_drop", "change", f"千張大戶比例單週減 {abs(b1)} 個百分點",
                      "集保股權分散表；門檻來自權證小哥影片「一週掉 3% 就算大」", x["date"], x["src"]))

    # 8c. 跌破月線且月線走平或下彎（權證小哥 wwiIwD6hdzY 33:51 的出場條件之一；主力轉賣部分要分點資料，未納入）
    if m.get("ma20_break") and m.get("ma20_slope_down"):
        out.append(_a(h, "ma20_break", "change", f"今天跌破月線，且月線走平或下彎（月線 {_val(m, 'ma20')}）",
                      "權證小哥的波段出場條件之一（另一半「主力、投信轉賣」未檢查）", d, src))

    # 10. 分點：籌碼集中度（權證小哥 VoABEedhmgs 03:04 的分級）
    c1 = _val(m, "conc_1d")
    if c1 is not None and abs(c1) >= t["conc_big"]:
        x = m["conc_1d"]
        out.append(_a(h, "conc_big", "change", f"一日籌碼集中度 {c1:+}%（主力{'大買' if c1 > 0 else '大賣'}）",
                      "前 15 大分點買超減賣超 ÷ 成交量；±20% 分級來自權證小哥影片", x["date"], x["src"]))

    # 11. 分點：關鍵分點今天進出、隔日沖型分點大買
    acts = m.get("branch_today") or []
    big = [a for a in acts if a["role"] == "關鍵" and (a.get("pct") or 0) >= t["key_branch_pct"]
           and (a.get("x") or 0) >= t["key_branch_x"]]
    if big:
        txt = "、".join(f"{a['name']}{'買' if a['net'] > 0 else '賣'} {abs(int(a['net'])):,} 張（佔量 {a['pct']}%，平常的 {a['x']} 倍）"
                       for a in big)
        out.append(_a(h, "key_branch", "change", f"關鍵分點大動作：{txt}",
                      f"前 15 大買賣超；淨買賣佔成交量 {t['key_branch_pct']:g}% 以上且為該分點平常每日成交 {t['key_branch_x']:g} 倍以上；"
                      f"關鍵分點由一年逐日進出算出（{m.get('key_asof')}）", big[0]["date"], big[0]["src"]))
    flips = [a for a in acts if a["role"] == "隔日沖" and a["net"] > 0 and (a.get("pct") or 0) >= t["key_branch_pct"]]
    keysell = [a for a in big if a["net"] < 0]
    if flips and keysell:
        out.append(_a(h, "flip_key_sell", "change",
                      f"隔日沖型分點買（{'、'.join(a['name'] for a in flips)}）＋關鍵分點賣（{'、'.join(a['name'] for a in keysell)}）",
                      "權證小哥：隔日沖買、關鍵賣，隔天容易收黑", flips[0]["date"], flips[0]["src"]))

    # 11b. 122 家分點性格標籤庫：隔日沖倒貨預警（無須一年逐日分點即可觸發）
    bstyle = m.get("branch_style") or {}
    ov_pct = bstyle.get("overnight_buy_pct") or 0.0
    ov_vol = bstyle.get("overnight_vol_ratio_pct")
    ov_brokers = bstyle.get("overnight_brokers") or []
    if ov_brokers and (
        ov_pct >= t.get("overnight_buy_pct", 30.0)
        or (ov_vol is not None and ov_vol >= t.get("overnight_vol_pct", 8.0))
    ):
        v_note = f"（佔當日成交量約 {ov_vol}%）" if ov_vol is not None else ""
        out.append(_a(
            h, "branch_overnight_warn", "change",
            f"隔日沖分點集中買超：{'、'.join(ov_brokers[:3])} 佔前 15 大買超 {ov_pct}%{v_note}",
            "122 家券商分點性格資料庫（隔日沖分點次日開盤具短線了結賣壓特徵）",
            bstyle.get("date"), bstyle.get("src"),
        ))

    # 12. 處置股（分盤交易）與注意累計警戒
    disp = m.get("disposition") or {}
    d_code = disp.get("flag_code")
    if d_code in ("active", "upcoming", "expiring_today", "attention_accum"):
        out.append(_a(
            h, "disposition_status", "change",
            f"處置／注意狀態：{disp.get('status')}",
            "TWSE／TPEx 官方處置有價證券與注意股累計 OpenAPI",
            disp.get("date"), disp.get("src"),
        ))

    # 9. 新月營收公布
    rv = m.get("revenue")
    if rv and rv.get("new"):
        out.append(_a(h, "revenue_new", "change",
                      f"{rv['date']} 月營收公布：年增 {rv['yoy']}%，累計年增 {rv['cum_yoy']}%",
                      "法人預估的月營收還沒讀，暫時不比超預期", rv["date"], rv["src"]))
    return out
