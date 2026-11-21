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
import statistics
import sys
from pathlib import Path

from .portfolio import PRIVATE
from .store import Store

R, GT = 0.10, 0.02            # 折現率、永續成長率（方法庫第 19 節）
G2_HIGH, G2_LOW = 0.05, 0.02  # 第 6～10 年成長率
CYCLICAL_INDUSTRIES = {"鋼鐵工業", "塑膠工業", "航運業", "水泥工業", "造紙工業", "化學工業", "橡膠工業",
                       "玻璃陶瓷", "油電燃氣業"}
# 方法庫第 17 節列的景氣循環例子裡，產業別分不出來的（都歸在半導體業、光電業、電子零組件業）：DRAM、面板、被動元件
CYCLICAL_CODES = {"2344": "DRAM", "2408": "DRAM", "2337": "記憶體", "3260": "記憶體模組", "8271": "記憶體模組",
                  "2409": "面板", "3481": "面板", "6116": "面板", "2327": "被動元件", "2492": "被動元件",
                  "2456": "被動元件", "3026": "被動元件"}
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


def classify(eps: dict, industry: str | None, pb: float | None, code: str | None = None) -> dict:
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

    if loss_recent and (fc and fc[0][1] > 0 or (vals and vals[-1] > 0)):
        cls = "轉機"
        why.append(f"近兩年有虧損（{', '.join(f'{y}：{v}' for y, v in act[-2:])}），" +
                   (f"法人預估 {fc[0][0]} 年 EPS {fc[0][1]}" if fc else "最近一年已轉正"))
    elif industry in CYCLICAL_INDUSTRIES or code in CYCLICAL_CODES:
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
    ov = (json.loads(OVERRIDE_F.read_text(encoding="utf-8")) if OVERRIDE_F.exists() else {}).get(code or "")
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


def pe_position(store: Store, code: str, years: int = 5) -> dict | None:
    rows = store.db.execute("SELECT date, pe, src FROM per WHERE code=? AND date>=? ORDER BY date",
                            (code, (dt.date.today() - dt.timedelta(days=365 * years)).isoformat())).fetchall()
    pes = [r["pe"] for r in rows if r["pe"] and r["pe"] > 0]
    if len(pes) < 120 or not rows[-1]["pe"]:
        return {"note": f"本益比歷史不足（{len(pes)} 天）或目前虧損，沒有河流圖位置"} if rows else None
    cur = rows[-1]["pe"]
    pct = round(sum(1 for p in pes if p <= cur) / len(pes) * 100)
    qs = statistics.quantiles(pes, n=10)
    zone = "歷史下緣" if pct <= 20 else "歷史上緣" if pct >= 80 else "中間區間"
    return {"pe": cur, "pct": pct, "zone": zone, "p10": round(qs[0], 1), "median": round(statistics.median(pes), 1),
            "p90": round(qs[-1], 1), "from": rows[0]["date"], "to": rows[-1]["date"], "days": len(pes),
            "src": "TWSE BWIBBU／TPEx peQryStock 個股每日本益比（近四季 EPS 計算）"}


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
        out.append(f"本益比 {pe['pe']} 倍，在近 5 年第 {pe['pct']} 百分位（{pe['zone']}；中位數 {pe['median']} 倍）")
    return out


# ── 10 項檢查與正反論點（2026-11-21 Ryan 選：方法檢驗＋一句判讀＋打勾；VIP、王董加正反論點；不做總分）──

def _mv(m: dict | None, k: str):
    x = (m or {}).get(k)
    return x.get("v") if isinstance(x, dict) else None


def market_metrics(store: Store, code: str) -> dict:
    """單獨跑體檢卡時補行情與籌碼指標（總表會直接傳進來）。"""
    from .metrics import PRICE_DAYS, price_metrics, chip_metrics, branch_metrics
    px = store.series("prices", code, PRICE_DAYS)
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
    elif pe_now is not None or (m and "pe" in m):
        add("近四季獲利為正", bool(pe_now and pe_now > 0), f"本益比 {pe_now if pe_now else '虧損無本益比'}", "近四季 EPS > 0")
    else:
        add("近四季獲利為正", None, "沒有資料", "近四季 EPS > 0")
    add("本業為主", None if not cc else not cc["flag"],
        f"{cc['year']} 年業外佔 EPS {cc['non_op_pct']}%" if cc else "沒有本業 EPS", "業外佔 EPS 20% 以內（方法庫第 28 節）")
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
    if p.get("zone"):
        if cls == "景氣循環":
            add("本益比位置", p["pct"] > 20, f"第 {p['pct']} 百分位（{p['zone']}，循環股本益比高常在獲利谷底）", "循環股反過來看：不在近 5 年下緣（下緣常是獲利高峰）")
        else:
            add("本益比位置", p["pct"] < 80, f"第 {p['pct']} 百分位（{p['zone']}）", "不在近 5 年上緣（第 80 百分位以上）")
    else:
        add("本益比位置", None, p.get("note") or "沒有本益比歷史", "不在近 5 年上緣")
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
    return out


def build_card(code: str, store: Store | None = None, ua: dict | None = None, m: dict | None = None) -> dict:
    store = store or Store()
    c = _card(code, store, ua)
    c["fin"] = fin_section(store, code)
    return add_checks(c, m)


def _card(code: str, store: Store | None = None, ua: dict | None = None) -> dict:
    store = store or Store()
    nm = store.names().get(code, {})
    px = store.series("prices", code, 1)
    close = px[-1]["close"] if px else None
    per = store.series("per", code, 1)
    pb = per[-1]["pb"] if per else None
    rv = store.series("revenue", code, 1)
    rev = rv[-1] if rv else None
    ua = ua if ua is not None else latest_ua(code)
    card = {"code": code, "name": nm.get("name", "").rstrip("*"), "market": nm.get("market"),
            "close": close, "close_date": px[-1]["date"] if px else None, "close_src": px[-1]["src"] if px else None,
            "industry": rev["industry"] if rev else None, "generated": dt.date.today().isoformat(),
            "params": {"discount": R * 100, "terminal": GT * 100}}
    if rev:
        card["revenue"] = {"month": rev["date"], "yoy": round(rev["yoy"] or 0, 1), "cum_yoy": round(rev["cum_yoy"] or 0, 1),
                           "src": rev["src"]}
    if not ua:
        card["ua"] = None
        card["lynch"] = {"class": "無法判斷", "why": ["還沒有優分析資料（下次每日同步會補，或手動跑 ua_sync --sync 代號）"],
                         "tags": []}
        card["pe_pos"] = pe_position(store, code)
        card["verdict"] = judge("無法判斷", None, None, None, None, False, card["pe_pos"], None)
        return card
    eps = ua.get("eps") or {}
    has_cons = bool(ua.get("est_date")) and any(k.endswith("f") for k in eps)
    stale = None
    if has_cons:
        age = (dt.date.today() - dt.date.fromisoformat(ua["est_date"])).days
        if age > 183:  # 超過半年沒更新的法人預估不拿來判定（跟提醒的 ua_stale 同一條線）
            stale, has_cons = age, False
    card["ua"] = {"asof": ua.get("_asof"), "est_date": ua.get("est_date"), "src": ua.get("src"), "eps": eps,
                  "core_eps": ua.get("core_eps"), "nav_class": ua.get("nav_class")}
    lyn = classify(eps, card["industry"], pb, code)
    if ua.get("nav_class"):
        lyn["tags"].insert(0, f"優分析導航員分類：{ua['nav_class']}")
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


def to_markdown(c: dict) -> str:
    L = [f"## {c['code']} {c['name']} 體檢卡（{c['generated']}）", ""]
    if c.get("close"):
        L.append(f"- 收盤 {c['close']}（{c['close_date']}，{c['close_src']}）")
    if c.get("industry"):
        L.append(f"- 產業：{c['industry']}")
    ly = c["lynch"]
    L.append(f"- 林區分類：**{ly['class']}**；依據：{'；'.join(ly['why'])}")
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
    na = lambda x: "—" if x is None else x
    if d and d.get("base_eps") is not None:
        L += ["", "**反推 DCF**（折現率 10%、永續 2%）",
              f"- 每股參數 {d['base_eps']}（{d['base_how']}），第 6～10 年 {d['g6_10']:.0f}%",
              f"- 市場隱含第 1～5 年成長 {na(d['implied'])}%" + (f"（第 6～10 年改 2% 時 {d['implied_if_g6_10_2pct']}%）" if d.get('implied_if_g6_10_2pct') is not None else ""),
              f"- 對照：法人預估年化 {na(d['consensus_cagr'])}%、過去 3 年實際 {na(d['past_cagr'])}%、"
              f"最新累計營收年增 {(c.get('revenue') or {}).get('cum_yoy', '—')}%、產業中位數（待補）"]
    f = c.get("forward") or {}
    if f.get("fpe"):
        L.append(f"- 預估本益比 {f['fpe']} 倍（{f['how']} {f['eps']}）" + (f"，PEG {f['peg']}" if f.get("peg") else ""))
    p = c.get("pe_pos")
    if p and p.get("zone"):
        L.append(f"- 本益比河流圖：{p['pe']} 倍，近 5 年第 {p['pct']} 百分位（10 百分位 {p['p10']}、中位數 {p['median']}、"
                 f"90 百分位 {p['p90']}；{p['from']}～{p['to']}，{p['src']}）")
    elif p:
        L.append(f"- 本益比河流圖：{p['note']}")
    u = c.get("ua")
    if u:
        L.append(f"- 法人共識：{u['src']}；最近法人預估日 {u.get('est_date') or '無'}")
    fn = c.get("fin")
    if fn:
        L += ["", f"**季財報補充**（{fn['quarter']}，{fn['src']}；不進 10 項檢查）"]
        L.append("- 存銷比（期末存貨 ÷ 單季營收）：" + "、".join(f"{q} {na(v)}" for q, v in fn["inv_sales"])
                 + (f"；比去年同季 {fn['inv_sales_yoy']:+}" if fn.get("inv_sales_yoy") is not None else ""))
        L.append("- 合約負債佔單季營收：" + "、".join(f"{q} {na(v)}%" for q, v in fn["cl_pct"])
                 + (f"；合約負債季增 {fn['cl_qoq']:+}%" if fn.get("cl_qoq") is not None else ""))
        f = fn.get("fcf")
        if f:
            L.append(f"- 自由現金流（{f['period']}）：{f['fcf']:,.0f} 仟元 = 營業現金流 {f['ocf']:,.0f} + 資本支出 {f['capex']:,.0f}；"
                     "佔近四季淨利 " + (f"{f['conversion']}%" if f['conversion'] is not None else "不適用（近四季淨利 <= 0）")
                     + "，資本支出佔營收 " + (f"{f['capex_to_rev']}%" if f['capex_to_rev'] is not None else "—"))
        else:
            L.append(f"- 自由現金流：{fn.get('fcf_note') or '無'}")
    return "\n".join(L)


def fetch_for(codes: list[str], store: Store, log=print, ua: bool = True):
    """不在每日清單裡的股票：補 13 個月日 K、5 年本益比、優分析共識（循序、受每日上限保護）。"""
    from types import SimpleNamespace
    from .sources import MarketSource
    from .update import month_starts, per_history
    src = MarketSource()
    names = store.names()
    hs = [SimpleNamespace(code=c, market=names.get(c, {}).get("market")) for c in codes]
    for h in hs:
        if h.market in ("sii", "otc"):
            for m0 in month_starts(dt.date.today(), 25):  # 24 個月：圖上每天都有年線
                store.upsert("prices", src.stock_month(h.code, h.market, m0))
    per_history(store, src, hs, dt.date.today(), log=log)
    from . import fin_update
    fin_update.run(store, hs, log=log)
    if ua:
        today = UA_DIR / f"{dt.date.today().isoformat()}.json"
        have = json.loads(today.read_text(encoding="utf-8"))["stocks"] if today.exists() else {}
        need = [h.code for h in hs if h.code not in have and h.market in ("sii", "otc")]
        if need:
            from .ua_sync import sync
            sync(need, log=log)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("codes", nargs="+")
    ap.add_argument("--fetch", action="store_true", help="先補這幾檔的日 K、本益比歷史與優分析共識")
    a = ap.parse_args(argv)
    store = Store()
    if a.fetch:
        fetch_for(a.codes, store)
    CARD_DIR.mkdir(parents=True, exist_ok=True)
    for code in a.codes:
        c = build_card(code, store, m=market_metrics(store, code))
        md = to_markdown(c)
        (CARD_DIR / f"{code}.json").write_text(json.dumps(c, ensure_ascii=False, indent=1), encoding="utf-8")
        (CARD_DIR / f"{code}.md").write_text(md, encoding="utf-8")
        print(md, "\n")


if __name__ == "__main__":
    sys.exit(main())
