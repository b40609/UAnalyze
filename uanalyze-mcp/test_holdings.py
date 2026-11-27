"""持股總表與提醒的離線測試：解析、指標、提醒規則、組表。不連網。

用法：python -X utf8 test_holdings.py
"""
import datetime as dt
import json
import tempfile
import types
from pathlib import Path

from holdings import alerts, metrics, sources
from holdings.store import Store

U = "https://example.test/"
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS" if cond else "FAIL"), name, detail)


def j(o):
    return json.dumps(o, ensure_ascii=False).encode("utf-8")


# ── 解析（格式照 2026-11-21 實測回應） ──
raw = j({"stat": "OK", "fields": ["日期", "成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價", "漲跌價差", "成交筆數", "註記"],
         "data": [["115/11/02", "41,165,068", "95,950,896,264", "2,310.00", "2,345.00", "2,310.00", "2,330.00", "-40.00", "298,087", ""]]})
r = sources.parse_twse_stock_day(raw, "2330", U)
check("TWSE 個股月 K：日期轉西元、股數轉張", r[0]["date"] == "2026-11-02" and r[0]["close"] == 2330.0 and abs(r[0]["volume"] - 41165.068) < 1e-6)

f86 = ["證券代號", "證券名稱", "外陸資買進股數(不含外資自營商)", "外陸資賣出股數(不含外資自營商)", "外陸資買賣超股數(不含外資自營商)",
       "外資自營商買進股數", "外資自營商賣出股數", "外資自營商買賣超股數", "投信買進股數", "投信賣出股數", "投信買賣超股數",
       "自營商買賣超股數", "a", "b", "c", "d", "e", "f", "三大法人買賣超股數"]
raw = j({"stat": "OK", "fields": f86, "data": [["2330", "台積電", "0", "0", "-1,500,000", "0", "0", "500", "0", "0", "20,000",
                                                "-3,000", "0", "0", "0", "0", "0", "0", "-1,482,500"]]})
r = sources.parse_twse_t86(raw, "2026-11-20", U)[0]
check("TWSE T86：外資含外資自營商、單位張", r["foreign"] == -1499.5 and r["trust"] == 20 and r["total"] == -1482.5)

row = ["8096", "擎亞"] + ["0"] * 21 + ["9,406,835"]
row[10], row[13], row[22] = "2,770,000", "-1,000", "6,636,835"
raw = j({"tables": [{"date": "115/11/20", "fields": ["代號", "名稱"] + ["x"] * 22, "data": [row]}]})
r = sources.parse_tpex_insti(raw, "2026-11-20", U)[0]
check("TPEx 三大法人：依位置取外資合計、投信、自營商合計", r["foreign"] == 2770 and r["trust"] == -1 and r["dealer"] == 6636.835 and r["total"] == 9406.835)

raw = j({"stat": "OK", "tables": [{"fields": ["項目"]}, {"fields": ["代號", "名稱", "買進", "賣出", "現金償還", "前日餘額", "今日餘額", "限額",
                                                               "買進", "賣出", "現券償還", "前日餘額", "今日餘額", "限額", "資券互抵", "註記"],
                                                    "data": [["2330", "台積電", "1", "2", "0", "100", "1,234", "x", "0", "0", "0", "5", "6", "x", "0", ""]]}]})
r = sources.parse_twse_margin(raw, "2026-11-20", U)[0]
check("TWSE 融資融券：第二張表、兩個今日餘額", r["margin"] == 1234 and r["short"] == 6)

csv_raw = ("﻿資料日期,證券代號,持股分級,人數,股數,占集保庫存數比例%\n"
           "20261120,2330,11,10,1,5.00\n20261120,2330,12,10,1,3.00\n20261120,2330,15,10,1,70.50\n"
           "20261120,2330,17,999,1,100.00\n20261120,1101,15,1,1,9.00\n").encode("utf-8")
r = sources.parse_tdcc(csv_raw, {"2330"}, U)
check("集保：400 張以上＝分級 12～15、只留持股", len(r) == 1 and r[0]["big400_pct"] == 73.5 and r[0]["big1000_pct"] == 70.5 and r[0]["holders"] == 999)

raw = j([{"Date": "1151120", "SecuritiesCompanyCode": "9901", "CompanyName": "測試興櫃", "Highest": "339", "Lowest": "258.5",
          "LatestPrice": "288", "TransactionVolume": "2909501"}])
r = sources.parse_esb(raw, U)[0]
check("興櫃當日行情", r["date"] == "2026-11-20" and r["close"] == 288 and r["code"] == "9901")

# ── 指標 ──
check("RSI 單邊上漲 = 100", metrics.rsi(list(range(1, 30))) == 100.0)
base = dt.date(2025, 1, 1)
prices = [{"date": (base + dt.timedelta(days=i)).isoformat(), "open": 100, "high": 101, "low": 99, "close": 100.0, "src": U}
          for i in range(260)]
prices[-1]["close"] = 90.0
pm = metrics.price_metrics(prices)
check("年線：前一天在年線上、今天跌破", pm["prev_above_ma240"] is True and pm["vs_ma240"]["v"] < 0, f"vs_ma240={pm['vs_ma240']['v']}")
check("距 52 週高點", pm["from_high52"]["v"] == round((90 / 101 - 1) * 100, 2))

insti = [{"date": f"2026-11-{d:02d}", "foreign_net": x, "trust": 0, "src": U} for d, x in zip(range(10, 17), [5, -1, -2, -3, -4, -5, -6])]
cm = metrics.chip_metrics(insti, [], [], [], [])
check("外資連賣天數", cm["foreign_streak"]["v"] == -6)

# ── 提醒 ──
ua_now = {"est_date": "2026-01-01", "eps": {"2026f": 10.0, "2027f": 12.0}, "src": "ua", "_asof": "2026-11-21"}
ua_prev = {"eps": {"2026f": 10.0, "2027f": 11.0}, "_asof": "2026-11-20"}
um = metrics.ua_metrics(ua_now, ua_prev, 120.0, dt.date(2026, 11, 21))
check("法人預估：成長率與預估本益比", um["g27"]["v"] == 20.0 and um["fpe27"]["v"] == 10.0)
m = {}
m.update(pm)
m.update(cm)
m.update(um)
m["margin"] = {"v": 1000, "date": "2026-11-20", "src": U}
m["margin_5d_pct"] = {"v": 25.0, "date": "2026-11-20", "src": U}
row = {"code": "9999", "name": "測試", "m": m}
rules = {a["rule"] for a in alerts.evaluate(row)}
check("提醒：上修、預估過舊、跌破年線、單日大跌、融資暴增、外資連賣",
      {"ua_revision", "ua_stale", "ma240_break", "big_drop", "margin_surge", "foreign_streak"} <= rules, str(sorted(rules)))
row2 = {"code": "9998", "name": "無預估", "m": metrics.ua_metrics({"est_date": None, "eps": {"2025": 1}, "src": "ua"}, None, 10, dt.date(2026, 11, 21))}
check("提醒：沒有法人預估", {a["rule"] for a in alerts.evaluate(row2)} == {"ua_none"})
row3 = {"code": "9997", "name": "日期缺", "m": metrics.ua_metrics({"est_date": None, "eps": {"2026f": 1}, "src": "ua"}, None, 10, dt.date(2026, 11, 21))}
check("提醒：有預估但日期沒讀到，不誤報成沒有預估", {a["rule"] for a in alerts.evaluate(row3)} == {"ua_date_missing"})
check("提醒文字不含買賣建議", not any(w in json.dumps(alerts.evaluate(row), ensure_ascii=False) for w in ("買進", "賣出", "停損", "加碼", "續抱")))

tdcc2 = [{"date": "2026-11-13", "big400_pct": 60, "big1000_pct": 50, "src": U}, {"date": "2026-11-20", "big400_pct": 58, "big1000_pct": 46.5, "src": U}]
m2 = metrics.chip_metrics([], [], [], [], tdcc2)
rules2 = {a["rule"] for a in alerts.evaluate({"code": "1", "name": "x", "m": m2})}
check("提醒：千張大戶單週減 3.5 點（權證小哥門檻 3）、400 張減 2 點", {"big1000_drop", "big400_drop"} <= rules2, str(rules2))
px2 = [{"date": (base + dt.timedelta(days=i)).isoformat(), "high": 101, "close": 100.0 - i * 0.1, "src": U} for i in range(40)]
px2[-2]["close"] = 99.0
px2[-1]["close"] = 95.0
pm2 = metrics.price_metrics(px2)
check("提醒：跌破月線且月線下彎", "ma20_break" in {a["rule"] for a in alerts.evaluate({"code": "1", "name": "x", "m": pm2})}, f"ma20={pm2['ma20']['v']}")

# ── 組表（暫存資料夾、假持股） ──
from holdings import build as B  # noqa: E402

with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    (tmp / "holdings-2026-11-21.csv").write_text(
        "帳戶,名稱,類別,市價,均價,股數,損益,報酬率%\nA,台積電,現股,2000,500,1000,1500000,300\nB,台積電,融資,2000,1000,1000,1000000,100\n"
        "B,測股二,可轉債,90,100,15000,-150000,-10\n", encoding="utf-8")
    (tmp / "ua").mkdir()
    (tmp / "ua" / "2026-11-21.json").write_text(json.dumps({"asof": "2026-11-21", "stocks": {"2330": dict(ua_now, code="2330")}}), encoding="utf-8")
    st = Store(":memory:")
    st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}, {"code": "9902", "market": "otc", "name": "測股"}])
    st.upsert("prices", [dict(p, code="2330") for p in prices])
    st.upsert("revenue", [{"code": "2330", "date": "2026-10", "revenue": 1, "yoy": 10, "mom": 1, "cum_yoy": 5, "industry": "半導體業", "src": U}])
    d = B.build(store=st, today=dt.date(2026, 11, 21), out=tmp / "out", ua_dir=tmp / "ua", holdings_csv=tmp / "holdings-2026-11-21.csv")
    tsmc = next(r for r in d["rows"] if r["code"] == "2330")
    check("組表：同名多帳戶合併、可轉債對到標的股", len(d["rows"]) == 2 and tsmc["shares"] == 2000
          and any(r["underlying_of"] == "測股二" and r["code"] == "9902" for r in d["rows"]))
    check("組表：市值用最新收盤（90 元 × 2000 股 + 可轉債清單市值）", d["portfolio"]["total_mv"] == 90 * 2000 + 90 * 15000)
    check("組表：融資部位比重", tsmc["margin_mv"] == 90000)
    html = (tmp / "out" / "index.html").read_text(encoding="utf-8")
    check("儀表板 HTML 已塞入資料", "/*__DATA__*/null" not in html and '"holdings_asof": "2026-11-21"' in html)
    st.upsert("revenue", [{"code": "2330", "date": "2026-11", "revenue": 1, "yoy": 12, "mom": 1, "cum_yoy": 6, "industry": "半導體業", "src": U}])
    d2 = B.build(store=st, today=dt.date(2026, 11, 22), out=tmp / "out", ua_dir=tmp / "ua", holdings_csv=tmp / "holdings-2026-11-21.csv")
    check("組表：新月營收公布會進今天有變化", any(a["rule"] == "revenue_new" for a in d2["changes"]))

# ── 分點（富邦 e01 頁面結構照 2026-11-21 實測） ──
from holdings import branches as br  # noqa: E402

top_html = ("<table><TR>"
            '<TD class="t4t1" nowrap><a href="/z/zc/zco/zco0/zco0.djhtm?a=9903&b=1470&BHID=1470">台灣摩根士丹利</a></TD>'
            '<TD class="t3n1">149</TD><TD class="t3n1">11</TD><TD class="t3n1">138</TD><TD class="t3n1">9.16%</TD>'
            '<TD class="t4t1" nowrap><a href="/z/zc/zco/zco0/zco0.djhtm?a=9903&b=9300&BHID=9300">華南永昌</a></TD>'
            '<TD class="t3n1">0</TD><TD class="t3n1">1,203</TD><TD class="t3n1">1,203</TD><TD class="t3n1">13.47%</TD></TR>'
            '<TR id="oScrollFoot"><TD class="t4t1" nowrap>合計買超張數</td><td class="t3n1" colspan=4>502</td>'
            '<TD class="t4t1" nowrap>合計賣超張數</td><td class="t3n1" colspan=4>655</td></TR>'
            '<TR id="oScrollFoot"><TD class="t4t1" nowrap>平均買超成本</td><td class="t3n1" colspan=4>66.76</td>'
            '<TD class="t4t1" nowrap>平均賣超成本</td><td class="t3n1" colspan=4>66.66</td></TR></table>').encode("cp950")
rows, summ = br.parse_top(top_html, "9903", "2026-11-20", "1d", U)
check("分點前 15 大：買超、賣超兩邊各一列，分點代號與千分位",
      len(rows) == 2 and rows[0]["side"] == "buy" and rows[0]["branch_id"] == "1470" and rows[0]["name"] == "台灣摩根士丹利"
      and rows[1]["side"] == "sell" and rows[1]["net"] == 1203 and rows[1]["pct"] == 13.47)
check("分點前 15 大：合計張數與平均成本", summ and summ["buy_total"] == 502 and summ["sell_total"] == 655 and summ["buy_cost"] == 66.76)
check("籌碼集中度 = (買超合計 − 賣超合計) ÷ 成交量", br.concentration(summ, 1000) == -15.3 and br.concentration(None, 1000) is None)

daily_html = ('<table><tr><TD class="t4n0">2026/11/20</TD><TD class="t3n1">1,656</TD><TD class="t3n1">1,251</TD>'
              '<TD class="t3n1">2,907</TD><TD class="t3n1">405</TD></tr></table>').encode("cp950")
d = br.parse_daily(daily_html, "2330", "9200", U)
check("分點逐日：日期轉 ISO、買進賣出張數", d == [{"code": "2330", "branch_id": "9200", "date": "2026-11-20", "buy": 1656, "sell": 1251, "src": U}])

# 40 個交易日，股價 50 → 89 一路漲；A 前 5 天買、最後 5 天賣（低買高賣）；B 每次大買隔天就賣（隔日沖）
bp = [{"date": (dt.date(2026, 1, 1) + dt.timedelta(days=i)).isoformat(), "high": 51 + i, "low": 49 + i,
       "close": 50 + i, "volume": 1000} for i in range(40)]
A = [{"date": bp[i]["date"], "buy": 100, "sell": 0} for i in range(5)] + \
    [{"date": bp[i]["date"], "buy": 0, "sell": 100} for i in range(35, 40)]
B_ = []
for i in range(0, 36, 4):
    B_ += [{"date": bp[i]["date"], "buy": 80, "sell": 0}, {"date": bp[i + 1]["date"], "buy": 0, "sell": 80},
           {"date": bp[i + 2]["date"], "buy": 1, "sell": 1}, {"date": bp[i + 3]["date"], "buy": 1, "sell": 1}]
a = br.analyze_branch(A, bp)
check("分點分析：買均價、賣均價、價差、擇時為正", a["buy_avg"] == 52 and a["sell_avg"] == 87 and a["spread_pct"] == 67.3
      and a["timing_pct"] > 0 and a["net"] == 0, json.dumps(a, ensure_ascii=False))
check("分點分類：價差 20% 以上且量夠大 → 低買高賣", br.classify(a) == "低買高賣")
b = br.analyze_branch(B_, bp)
check("分點分類：大買隔天賣掉 → 隔日沖型", br.classify(b) == "隔日沖型" and b["flip_ratio"] == 1.0)
keys = br.find_key_branches({"A": A, "B": B_}, {"A": "甲", "B": "乙"}, bp)
check("關鍵分點：隔日沖型不算關鍵、另外列", [(k["name"], k["role"]) for k in keys] == [("甲", "關鍵"), ("乙", "隔日沖")])

hb = {"code": "9903", "name": "測試", "m": {
    "conc_1d": {"v": 25.0, "date": "2026-11-20", "src": U, "basis": ""},
    "branch_today": [{"name": "乙", "role": "隔日沖", "type": "隔日沖型", "net": 300, "pct": 10, "x": 4.0, "date": "2026-11-20", "src": U},
                     {"name": "甲", "role": "關鍵", "type": "低買高賣", "net": -200, "pct": 8, "x": 3.0, "date": "2026-11-20", "src": U},
                     {"name": "丙", "role": "關鍵", "type": "波段吸籌", "net": 50, "pct": 1, "x": 0.5, "date": "2026-11-20", "src": U}]}}
rules = {x["rule"] for x in alerts.evaluate(hb)}
check("提醒：一日集中度 20% 以上、關鍵分點動作、隔日沖買＋關鍵賣", {"conc_big", "key_branch", "flip_key_sell"} <= rules, str(rules))
kb = [x for x in alerts.evaluate(hb) if x["rule"] == "key_branch"]
check("提醒：關鍵分點平常的小動作不提醒、同檔合併一則", len(kb) == 1 and "甲" in kb[0]["text"] and "丙" not in kb[0]["text"], kb[0]["text"] if kb else "")

# ── 優分析同步的防護（不連網） ──
from holdings import ua_sync as ua  # noqa: E402

now = dt.datetime(2026, 11, 21, 18, 30)
st = {}
check("優分析同步：一開始可以跑", ua.guard(st, now) is None)
for _ in range(ua.MAX_PAGES_PER_DAY):
    ua.count_page(st, now)
check("優分析同步：達每日頁數上限就停", ua.guard(st, now) is not None and ua.guard(st, now + dt.timedelta(days=1)) is None)
with tempfile.TemporaryDirectory() as tmp:
    ua.STATE_F = Path(tmp) / "s.json"
    st = {}
    ua.block(st, "HTTP 429", now)
    check("優分析同步：遇到 429 暫停 24 小時", ua.guard(st, now + dt.timedelta(hours=23)) is not None
          and ua.guard(st, now + dt.timedelta(hours=25)) is None and json.loads(ua.STATE_F.read_text(encoding="utf-8"))["blocked_reason"] == "HTTP 429")
check("優分析同步：認得登入頁與驗證碼",
      ua.is_login_url("https://store.uanalyze.com.tw/login?redirect_uri=x") and not ua.is_login_url(ua.HOME)
      and ua.looks_captcha("<div class='g-recaptcha'>") and not ua.looks_captcha("<div>法人預估</div>"))
check("優分析同步：帳號相關回應不存內容", ua.SKIP_BODY.search("https://api.uanalyze.com.tw/auth/me") and not ua.SKIP_BODY.search("https://cronjob.uanalyze.com.tw/data_fetch/api/PE_Band/2330"))

ann = {"status": "OK", "data": {"stock_code": "1101", "stock_name": "台泥", "data": {
    "ua50187_cp": {"ChineseAccount": "法人平均預估EPS", "EnglishAccount": "EPS_5YearsEstimated",
                   "Data": {"2023": 1.06, "2024": 1.45, "2025": -1.6, "2026(f)": 0.75, "2027(f)": 0.79}}},
    "display": {"ua80468_cp": {"ChineseAccount": "最近法人預估日期", "Data": "2026/11/16"}}}}
qtr = {"status": "OK", "data": {"data": {"ua50224_cp": {"EnglishAccount": "EPS_5QuartersEstimated",
                                                      "Data": {"2026Q2": 0.29, "2026Q3": 0.24, "2026Q4(f)": 0.05}}}}}
c = ua.parse_consensus(ann, qtr, U)
check("優分析共識解析：預估日、年度鍵 2026f、季度鍵 26Q4f",
      c["est_date"] == "2026-11-16" and c["eps"] == {"2023": 1.06, "2024": 1.45, "2025": -1.6, "2026f": 0.75, "2027f": 0.79}
      and c["q_eps"] == {"26Q2": 0.29, "26Q3": 0.24, "26Q4f": 0.05} and "note" not in c)
check("優分析共識解析：沒有預估時標註", ua.parse_consensus({"data": {"data": {}}}, None, U)["note"] == "沒有法人預估")
with tempfile.TemporaryDirectory() as tmp:
    f = Path(tmp) / "2026-11-21.json"
    f.write_text(json.dumps({"asof": "2026-11-21", "stocks": {"1101": {"nav_class": "景氣循環", "note": "人工備註", "eps": {}}}}), encoding="utf-8")
    j2 = ua.merge_snapshot(f, "2026-11-21", {"1101": c})
    check("優分析同步：寫入時保留人工讀的分類與備註", j2["stocks"]["1101"]["nav_class"] == "景氣循環"
          and j2["stocks"]["1101"]["note"] == "人工備註" and j2["stocks"]["1101"]["eps"]["2026f"] == 0.75)

# 優分析同步：彈窗自動關閉與一般例外寫入 ua_state.json（不連網，純 mock）
class _FakeBtn:
    def __init__(self, visible, on_click):
        self._v = visible
        self._on = on_click
    def count(self): return 1 if self._v else 0
    def is_visible(self): return self._v
    def click(self, timeout=None): self._on()

class _FakeOverlayPage:
    def __init__(self):
        self.open = True
    def locator(self, sel):
        class _L:
            def __init__(self, b): self.first = b
        if "button" in sel or "close" in sel:
            return _L(_FakeBtn(self.open, lambda: setattr(self, "open", False)))
        return _L(_FakeBtn(self.open, lambda: None))
    def wait_for_timeout(self, ms): pass

_ub = ua.UABrowser()
_ub.page = _FakeOverlayPage()
check("優分析同步：偵測 daily-news-overlay 彈窗時會自動點關閉解除遮擋",
      _ub.dismiss_overlays(wait_ms=0) is True and _ub.page.open is False)

with tempfile.TemporaryDirectory() as tmp:
    old_sf = ua.STATE_F
    ua.STATE_F = Path(tmp) / "ua_state.json"
    class _FailBrowser:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def open(self, *a): raise RuntimeError("daily-news-overlay blocked click")
    old_cls = ua.UABrowser
    ua.UABrowser = _FailBrowser
    try:
        ls = ua.sync(["2330"], log=lambda *_: None)
        saved_st = json.loads(ua.STATE_F.read_text(encoding="utf-8"))
        check("優分析同步：一般例外會記進 ua_state.json 的 last_sync.error",
              bool(ls.get("error")) and "daily-news-overlay" in (saved_st.get("last_sync") or {}).get("error", ""))
    finally:
        ua.UABrowser = old_cls
        ua.STATE_F = old_sf

# ── M1 個股體檢卡 ─────────────────────────────────────────────────────
from holdings import card as cd
from holdings.portfolio import load_weights
from holdings.sources import parse_stock_per_month, roc_to_iso

v = cd.dcf_value(10, 0.15, 0.05)
check("反推 DCF：倒算的成長率代回去等於股價", abs(cd.implied_growth(v, 10, 0.05) - 15.0) < 0.2)
check("反推 DCF：EPS 為負不算", cd.implied_growth(100, -1) is None)
fast = cd.classify({"2022": 5, "2023": 6, "2024": 7, "2025": 8, "2026f": 10, "2027f": 13, "2028f": 16}, "半導體業", 3)
check("林區分類：法人預估年化 20% 以上是快速成長", fast["class"] == "快速成長" and fast["fwd_cagr"] == 26.5)
cyc = cd.classify({"2021": 8, "2022": 2, "2023": 0.5, "2024": 3, "2025": 1, "2026f": 6, "2027f": 9}, "半導體業", 1.2)
check("林區分類：EPS 大起大落是景氣循環，不因谷底回升的高成長算成長股", cyc["class"] == "景氣循環")
tn = cd.classify({"2023": 1.0, "2024": -2.57, "2025": -5.61, "2026f": 1.4}, "電腦及週邊設備業", 0.8)
check("林區分類：近兩年虧損、預估轉正是轉機；淨值比 < 1 加註資產股", tn["class"] == "轉機" and any("資產股" in t for t in tn["tags"]))
check("林區分類：鋼鐵業直接算景氣循環", cd.classify({"2023": 1, "2024": 1.1, "2025": 1.2}, "鋼鐵工業", 1)["class"] == "景氣循環")
vd = cd.judge("快速成長", 4.0, 25.0, 18.0, 30.0, True, None, 0.6)
check("依方法判定：隱含 5% 以下、法人 20% 以上 → 低估區；PEG 0.6 → 低估", any("低估區" in x for x in vd) and any("→ 低估" in x for x in vd))
nv = cd.judge("穩健成長", 12.0, None, 9.0, 5.0, False, None, None)
check("依方法判定：沒有法人預估不給估值判定", len(nv) == 1 and "不給估值判定" in nv[0])
hi = cd.judge("穩健成長", 25.0, 12.0, 9.0, -3.0, True, None, None)
check("依方法判定：隱含 20% 以上且累計營收年減 → 高估或下修風險", any("高估或下修風險" in x for x in hi))
check("櫃買日期後面的 * 也能解析", roc_to_iso("115/10/28*") == "2026-10-28")
raw = json.dumps({"stat": "OK", "fields": ["日期", "殖利率(%)", "股利年度", "本益比", "股價淨值比", "財報年/季"],
                  "data": [["110年11月01日", "1.69", 109, "27.61", "7.68", "110/2"]]}).encode()
check("個股本益比月表解析（證交所格式）", parse_stock_per_month(raw, "2330", U) == [
    {"code": "2330", "date": "2021-11-01", "pe": 27.61, "pb": 7.68, "yield": 1.69, "src": U}])
with tempfile.TemporaryDirectory() as tmp:
    f = Path(tmp) / "sample.csv"
    f.write_text("名稱,比重\n甲股,40\n乙股,\n丙股,\n甲股,\n", encoding="utf-8")
    hs, _ = load_weights(f)
    check("比重清單：空白平均分配剩下的、重複名稱只算一次",
          [(h.name, h.weight) for h in hs] == [("甲股", 40.0), ("乙股", 30.0), ("丙股", 30.0)])
fake = {"lynch": {"class": "快速成長"}, "ttm_eps": 10.0, "core_check": {"year": 2025, "non_op_pct": 5.0, "flag": False},
        "dcf": {"implied": 8.0, "consensus_cagr": 30.0}, "pe_pos": {"pct": 85, "zone": "歷史上緣"},
        "revenue": {"month": "2026-10", "cum_yoy": -2.0}, "verdict": ["PEG 0.5（<= 0.8 低估、約 1 合理、> 1.2 高估）→ 低估"]}
mm = {"vs_ma240": {"v": 3.0}, "foreign_20d": {"v": -100}, "conc_20d": {"v": None}, "margin_5d_pct": {"v": 1.0}}
cd.add_checks(fake, mm)
marks = [x["ok"] for x in fake["checks"]]
check("10 項檢查：通過、未通過、資料不足分開算（本益比上緣、營收年減、外資賣超未通過；集中度沒資料）",
      len(marks) == 10 and marks == [True, True, True, False, True, False, True, False, None, True])
check("一句判讀列出通過幾項與未通過的項目", fake["summary"].startswith("快速成長；10 項通過 6 項、1 項資料不足") and "累計營收年增" in fake["summary"])
check("正反論點：通過的放正方、未通過的放反方，PEG 低估補進正方", len(fake["pros"]) == 7 and len(fake["cons"]) == 3)
cyc_c = cd.add_checks({"lynch": {"class": "景氣循環"}, "dcf": {"implied": 50.0, "consensus_cagr": 10.0},
                       "pe_pos": {"pct": 10, "zone": "歷史下緣"}}, {})
check("10 項檢查：循環股不比估值、本益比在下緣算未通過", cyc_c["checks"][4]["ok"] is None and cyc_c["checks"][5]["ok"] is False)

# 季財報：只有新一季才抓；體檢卡補充區的算法
from holdings import fin_update  # noqa: E402


class FakePD:
    def __init__(self):
        self.calls = 0

    def income_snapshot(self, code, market):
        return {"roc_year": 115, "season": 3}

    def quarters(self, code, n, market):
        self.calls += 1
        qs = []
        for i, lab in enumerate(["2025Q3", "2025Q4", "2026Q1", "2026Q2", "2026Q3"]):
            qs.append({"label": lab, "revenue": 1000.0 + 100 * i, "cogs": 600.0, "net_parent": 100.0,
                       "inventory": 2000.0 if i == 0 else 1800.0, "contract_liabilities": 100.0 + 20 * i})
        return qs

    def fcf_ttm(self, code, market):
        return {"value": -50.0, "ocf": 300.0, "capex": -350.0, "period": "2025Q4～2026Q3"}


fst = Store(":memory:")
fpd = FakePD()
H = types.SimpleNamespace
fin_update.run(fst, [H(code="6187", market="otc"), H(code="9901", market="esb")], log=lambda *_: None, pd=fpd)
fin_update.run(fst, [H(code="6187", market="otc")], log=lambda *_: None, pd=fpd)
check("季財報：同一季第二次不再抓、興櫃略過", fpd.calls == 1 and len(fst.series("fin", "6187")) == 5)
fs = cd.fin_section(fst, "6187")
check("季財報補充：存銷比與去年同季比較、合約負債季增、FCF 佔淨利與資本支出佔營收",
      fs["inv_sales"][-1] == ("2026Q3", 1.29) and fs["inv_sales_yoy"] == -0.71 and fs["cl_qoq"] == 12.5
      and fs["fcf"]["conversion"] == -12.5 and fs["fcf"]["capex_to_rev"] == 7.0)
check("季財報補充：沒有財報資料時回 None", cd.fin_section(fst, "2330") is None)

# ── 專家模型與三版本呈現（2026-11-23） ────────────────────────────────
est = Store(":memory:")
est.upsert("names", [{"code": "6187", "market": "otc", "name": "萬潤"},
                     {"code": "2330", "market": "sii", "name": "台積電"},
                     {"code": "3037", "market": "sii", "name": "欣興"}])
est.upsert("revenue", [
    {"code": "6187", "date": "2026-10", "revenue": 978004, "yoy": 217.7, "mom": -15.7, "cum_yoy": 68.6, "industry": "其他電子業", "src": U},
    {"code": "9001", "date": "2026-10", "revenue": 100000, "yoy": 10.0, "mom": 1.0, "cum_yoy": 12.0, "industry": "其他電子業", "src": U},
    {"code": "9002", "date": "2026-10", "revenue": 100000, "yoy": 20.0, "mom": 2.0, "cum_yoy": 24.0, "industry": "其他電子業", "src": U},
    {"code": "9003", "date": "2026-10", "revenue": 100000, "yoy": 30.0, "mom": 3.0, "cum_yoy": 36.0, "industry": "其他電子業", "src": U},
])
per_rows = []
base_day = dt.date(2025, 1, 1)
for i in range(150):
    d_iso = (base_day + dt.timedelta(days=i)).isoformat()
    per_rows.append({"code": "6187", "date": d_iso, "pe": 15.0 + i * 0.1, "pb": 2.0 + i * 0.02, "yield": 2.0, "src": U})
latest_per_d = per_rows[-1]["date"]
for code, pe_v, pb_v in [("9001", 12.0, 1.5), ("9002", 18.0, 2.5), ("9003", 24.0, 3.5)]:
    per_rows.append({"code": code, "date": latest_per_d, "pe": pe_v, "pb": pb_v, "yield": 3.0, "src": U})
est.upsert("per", per_rows)
px_rows = [{"code": "6187", "date": (base_day + dt.timedelta(days=i)).isoformat(),
            "open": 500 + i, "high": 520 + i, "low": 480 + i, "close": 500 + i, "volume": 1000, "src": U} for i in range(40)]
est.upsert("prices", px_rows)
est.upsert("fin", [
    {"code": "6187", "date": "2025Q3", "revenue": 1000, "cogs": 500, "net_parent": 200, "inventory": 1000, "contract_liab": 200, "src": U},
    {"code": "6187", "date": "2025Q4", "revenue": 1100, "cogs": 550, "net_parent": 220, "inventory": 1050, "contract_liab": 210, "src": U},
    {"code": "6187", "date": "2026Q1", "revenue": 1300, "cogs": 650, "net_parent": 260, "inventory": 1100, "contract_liab": 250, "src": U},
    {"code": "6187", "date": "2026Q2", "revenue": 1500, "cogs": 750, "net_parent": 300, "inventory": 1150, "contract_liab": 300, "src": U},
    {"code": "6187", "date": "2026Q3", "revenue": 2000, "cogs": 1000, "net_parent": 400, "inventory": 1200, "contract_liab": 180,
     "ocf_ttm": 500, "capex_ttm": -600, "fcf_ttm": -100, "fcf_period": "2025Q4～2026Q3", "src": U},
])

ib = cd.industry_benchmark(est, "其他電子業")
check("同產業中位數：累計營收年增與本益比中位數計算正確",
      ib is not None and ib["count"] == 4 and ib["cum_yoy_median"] == 30.0 and ib["pe_median"] == 21.0)
check("同產業中位數：樣本不足 3 家回 None", cd.industry_benchmark(est, "不存在產業") is None)
pbp = cd.pb_position(est, "6187")
check("淨值比歷史位置：近 5 年百分位與四分位完整", pbp is not None and pbp["zone"] == "歷史上緣" and pbp["p10"] < pbp["median"] < pbp["p90"])

cyc_up = cd.inventory_cycle(est.series("fin", "6187", 8))
check("存貨循環：存貨年增 > 5% 且存銷比下降 → 主動補貨／擴張期", cyc_up is not None and "主動補貨" in cyc_up["stage"])
cyc_warn = cd.inventory_cycle([
    {"date": "2025Q3", "revenue": 1000, "inventory": 1000}, {"date": "2025Q4", "revenue": 1000, "inventory": 1000},
    {"date": "2026Q1", "revenue": 1000, "inventory": 1100}, {"date": "2026Q2", "revenue": 1000, "inventory": 1200},
    {"date": "2026Q3", "revenue": 1000, "inventory": 1500}])
check("存貨循環：存貨大增且存銷比上升 → 庫存堆積警戒", cyc_warn is not None and "警戒" in cyc_warn["stage"])
cyc_dn = cd.inventory_cycle([
    {"date": "2025Q3", "revenue": 1000, "inventory": 2000}, {"date": "2025Q4", "revenue": 1000, "inventory": 1800},
    {"date": "2026Q1", "revenue": 1000, "inventory": 1600}, {"date": "2026Q2", "revenue": 1000, "inventory": 1500},
    {"date": "2026Q3", "revenue": 1000, "inventory": 1300}])
check("存貨循環：存貨與存銷比同步下降 → 庫存去化期", cyc_dn is not None and "去化" in cyc_dn["stage"])

card_nocons = cd.build_card("6187", est, ua={"eps": {"2022": 3, "2023": 5, "2024": 10, "2025": 15}, "q_eps": {"25Q4": 4, "26Q1": 5, "26Q2": 6, "26Q3": 7}, "est_date": None, "src": U},
                            m={"vs_ma240": {"v": -5.0}, "foreign_20d": {"v": -200}, "margin_5d_pct": {"v": 3.0}})
check("不確定性等級：無法人預估＋負 FCF 觸發高不確定性", card_nocons["uncertainty"]["level"] in ("高", "極高") and len(card_nocons["uncertainty"]["reasons"]) >= 2)
ff = card_nocons["football"]
check("估值足球場：無法人預估仍有 52 週／歷史 PE／PB／同業 PE／基準 DCF 區間",
      ff is not None and len(ff["bars"]) >= 4 and any(b["kind"] == "dcf_base" for b in ff["bars"]))
sens = card_nocons["sensitivity"]
check("二維敏感度矩陣：5×5 且 WACC 越高數值越低、成長越高數值越高",
      sens is not None and len(sens["rows"]) == 5 and sens["rows"][0][2]["val"] > sens["rows"][4][2]["val"]
      and sens["rows"][2][0]["val"] < sens["rows"][2][4]["val"])
check("證偽條件：合約負債大減與跌破年線＋外資賣超皆觸發",
      any(k["name"] == "在手訂單／預收轉弱" and k["hit"] for k in card_nocons["kill_switches"])
      and any(k["name"] == "長線趨勢與外資同步轉弱" and k["hit"] for k in card_nocons["kill_switches"]))
check("白話重點版：含 5 大面向與一句白話結論",
      len(card_nocons["plain"]["pillars"]) == 5 and bool(card_nocons["plain"]["headline"]))

banned_words = ("強力買進", "建議買進", "建議賣出", "停損價", "買進訊號", "賣出訊號")
for mode_name in ("plain", "standard", "pro"):
    md_out = cd.to_markdown(card_nocons, mode=mode_name)
    check(f"三版本 Markdown（{mode_name}）：含免責聲明且不含買賣推介禁語",
          "免責聲明" in md_out and not any(w in md_out for w in banned_words))
check("專業版 Markdown 含敏感度矩陣與證偽條件，白話版不含 WACC",
      "敏感度矩陣" in cd.to_markdown(card_nocons, "pro") and "證偽條件" in cd.to_markdown(card_nocons, "pro")
      and "WACC" not in cd.to_markdown(card_nocons, "plain"))

# --- 外部分享與前端加密（holdings/share.py） ---
from holdings import share as sh
raw_share = {
    "title": "觀察組合 持股健檢", "mode": "weights",
    "nav": [{"name": "主組合", "href": "../index.html"}, {"name": "觀察組合", "href": "../sample/index.html"}],
    "ua_notice": "優分析登入已過期：執行 ua_sync --login",
    "ua_asof": "2026-11-21", "last_trading_day": "2026-11-20", "holdings_asof": "2026-11-23",
    "generated_at": "2026-11-23T14:00:00", "missing_codes": [], "portfolio": {"industries": [], "top": []},
    "rows": [{"code": "2308", "name": "台達電", "market": "sii", "weight": 50.0,
              "m": {"close": {"v": 900.0}, "ua_eps": {"2026f": 37.6}, "est_age": {"v": 5}, "fpe27": {"v": 17.0}},
              "alerts": [{"rule": "ua_stale", "level": "watch"}, {"rule": "big_drop", "level": "change"}]}],
    "changes": [{"rule": "big_drop", "level": "change"}],
    "watch": [{"rule": "ua_stale", "level": "watch"}],
    "pending": ["內部備註：興櫃甲、興櫃乙"],
    "review": {"buckets": [{"key": "review", "items": [{"code": "2308", "thesis": {"thesis": "個人私下備忘"}}]}],
               "matrix": [{"code": "2308", "thesis": {"thesis": "個人私下備忘"}}]},
}
clean_full = sh.sanitize_for_share(raw_share, public_only=False)
check("分享清理（完整版）：移除 nav、ua_notice、他人清單內部備註與個人 thesis 筆記",
      clean_full["nav"] == [] and clean_full["ua_notice"] is None and clean_full["shared"] is True
      and not any("興櫃甲" in p for p in clean_full["pending"])
      and "thesis" not in clean_full["review"]["buckets"][0]["items"][0]
      and "thesis" not in clean_full["review"]["matrix"][0])
clean_pub = sh.sanitize_for_share(raw_share, public_only=True)
check("分享清理（純公開版）：剔除優分析欄位與 ua_ 提醒",
      clean_pub["ua_asof"] is None and clean_pub["public_only"] is True
      and "ua_eps" not in clean_pub["rows"][0]["m"] and "fpe27" not in clean_pub["rows"][0]["m"]
      and not any(a["rule"].startswith("ua_") for a in clean_pub["watch"]))

sample_plain = "<!doctype html><html><body>SECRET_台達電_2308_900元</body></html>"
enc_doc = sh.encrypt_html(sample_plain, "test-pass-9876", iterations=5000)
check("前端加密頁：含 noindex 且完全不露出任何明文個股或代號",
      "noindex" in enc_doc and "台達電" not in enc_doc and "2308" not in enc_doc and "AES-GCM" in enc_doc)
import re as _re
m_blob = _re.search(r"const BLOB = (\{.*?\});", enc_doc)
blob_obj = json.loads(m_blob.group(1))
check("前端加密頁：用正確密碼可完整還原明文",
      sh.decrypt_payload(blob_obj, "test-pass-9876").decode("utf-8") == sample_plain)
wrong_ok = False
try:
    sh.decrypt_payload(blob_obj, "wrong-pass")
except Exception:
    wrong_ok = True
check("前端加密頁：錯誤密碼無法解密（GCM 驗證拒絕）", wrong_ok)
check("隨機密碼與 slug 產生格式正確且具隨機性",
      len(sh.generate_slug()) == 12 and len(sh.generate_password().split("-")) == 4
      and sh.generate_password() != sh.generate_password())

lk = sh.generate_link_key()
link_doc = sh.encrypt_link_html(sample_plain, lk)
check("免密碼專屬連結頁：含 noindex 且完全不露出任何明文個股或代號",
      "noindex" in link_doc and "台達電" not in link_doc and "2308" not in link_doc and "AES-GCM" in link_doc)
m_lblob = _re.search(r"const BLOB = (\{.*?\});", link_doc)
lblob_obj = json.loads(m_lblob.group(1))
check("免密碼專屬連結頁：正確 # 金鑰可完整還原明文",
      sh.decrypt_link_payload(lblob_obj, lk).decode("utf-8") == sample_plain)
bad_lk_ok = False
try:
    sh.decrypt_link_payload(lblob_obj, sh.generate_link_key())
except Exception:
    bad_lk_ok = True
check("免密碼專屬連結頁：錯誤金鑰無法解密（GCM 驗證拒絕）", bad_lk_ok)

# --- 組合診斷與行動決策層（holdings/portfolio_review.py） ---
from holdings import portfolio_review as pr

pr_st = Store(Path(tmp) / "pr.db")
# 建立同產業全市場公開資料供多維度同業標竿對照測試
pr_st.upsert("names", [
    {"code": "9001", "market": "sii", "name": "弱勢虧損股"},
    {"code": "9002", "market": "sii", "name": "強勢標竿甲"},
    {"code": "9003", "market": "sii", "name": "強勢標竿乙"},
    {"code": "9004", "market": "sii", "name": "融資爆衝股"},
    {"code": "9005", "market": "sii", "name": "假低PE業外股"},
])
pr_st.upsert("revenue", [
    {"code": "9001", "date": "2026-10", "revenue": 100, "yoy": -10.0, "mom": -5.0, "cum_yoy": -8.0, "industry": "電腦及週邊設備業", "src": U},
    {"code": "9002", "date": "2026-10", "revenue": 500, "yoy": 40.0, "mom": 5.0, "cum_yoy": 35.0, "industry": "電腦及週邊設備業", "src": U},
    {"code": "9003", "date": "2026-10", "revenue": 400, "yoy": 25.0, "mom": 3.0, "cum_yoy": 22.0, "industry": "電腦及週邊設備業", "src": U},
    {"code": "9004", "date": "2026-10", "revenue": 300, "yoy": 30.0, "mom": 2.0, "cum_yoy": 28.0, "industry": "電腦及週邊設備業", "src": U},
    {"code": "9005", "date": "2026-10", "revenue": 200, "yoy": 18.0, "mom": 1.0, "cum_yoy": 15.0, "industry": "電腦及週邊設備業", "src": U},
])
pr_st.upsert("per", [
    {"code": "9001", "date": "2026-11-20", "pe": None, "pb": 1.1, "yield": 0.0, "src": U},
    {"code": "9002", "date": "2026-11-20", "pe": 12.5, "pb": 2.1, "yield": 4.2, "src": U},
    {"code": "9003", "date": "2026-11-20", "pe": 14.0, "pb": 1.9, "yield": 3.5, "src": U},
    {"code": "9004", "date": "2026-11-20", "pe": 11.0, "pb": 1.8, "yield": 3.2, "src": U},
    {"code": "9005", "date": "2026-11-20", "pe": 3.2, "pb": 1.0, "yield": 1.0, "src": U},
])
pr_st.upsert("insti", [
    {"code": "9002", "date": "2026-11-20", "foreign_net": 1500, "trust": 300, "dealer": 0, "total": 1800, "src": U},
    {"code": "9003", "date": "2026-11-20", "foreign_net": 800, "trust": 120, "dealer": 0, "total": 920, "src": U},
    {"code": "9004", "date": "2026-11-20", "foreign_net": 900, "trust": 100, "dealer": 0, "total": 1000, "src": U},
    {"code": "9005", "date": "2026-11-20", "foreign_net": 500, "trust": 0, "dealer": 0, "total": 500, "src": U},
])
pr_st.upsert("margin", [
    {"code": "9002", "date": "2026-11-10", "margin": 1000, "short": 10, "src": U},
    {"code": "9002", "date": "2026-11-20", "margin": 1020, "short": 10, "src": U},
    {"code": "9004", "date": "2026-11-10", "margin": 1000, "short": 10, "src": U},
    {"code": "9004", "date": "2026-11-20", "margin": 1400, "short": 10, "src": U},
])

sample_rows = [
    {"code": "9001", "name": "弱勢虧損股", "market": "sii", "weight": 25.0,
     "m": {"vs_ma240": {"v": -18.0}, "foreign_20d": {"v": -1200}, "margin_5d_pct": {"v": 25.0},
           "revenue": {"cum_yoy": -8.0, "industry": "電腦及週邊設備業"}},
     "card": {"ttm_eps": -2.5, "lynch": {"class": "轉機"}, "uncertainty": {"level": "極高"},
              "fin": {"fcf": {"fcf": -500000}}, "kill_switches": [{"name": "轉盈進度落後", "hit": True}]}},
    {"code": "2308", "name": "好股破年線", "market": "sii", "weight": 25.0,
     "m": {"vs_ma240": {"v": -12.0}, "ma240": {"v": 1000.0}, "foreign_20d": {"v": -3000}, "yield": {"v": 4.2},
           "revenue": {"cum_yoy": 35.0, "industry": "電子零組件業"}},
     "card": {"ttm_eps": 30.0, "lynch": {"class": "快速成長"}, "uncertainty": {"level": "低"},
              "dcf": {"implied": 12.0, "consensus_cagr": 35.0}, "forward": {"peg": 0.4},
              "fin": {"cl_qoq": 20.0, "fcf": {"fcf": 1000000, "conversion": 80.0}},
              "kill_switches": [{"name": "長線趨勢與外資同步轉弱", "hit": True}]}},
    {"code": "9006", "name": "穩健核心股", "market": "otc", "weight": 25.0,
     "m": {"vs_ma240": {"v": 15.0}, "ma240": {"v": 200.0}, "foreign_20d": {"v": 800}, "conc_20d": {"v": 5.0},
           "yield": {"v": 4.5}, "revenue": {"cum_yoy": 28.0, "industry": "電機機械"}},
     "card": {"ttm_eps": 12.0, "lynch": {"class": "快速成長"}, "uncertainty": {"level": "中"},
              "dcf": {"implied": 10.0, "consensus_cagr": 25.0}, "forward": {"peg": 0.6},
              "fin": {"cl_qoq": 15.0, "fcf": {"fcf": 300000, "conversion": 70.0}},
              "kill_switches": []}},
    {"code": "9007", "name": "興櫃黑箱股", "market": "esb", "weight": 25.0,
     "m": {}, "card": {"lynch": {"class": "轉機"}, "uncertainty": {"level": "極高"}, "kill_switches": []}},
]
rv = pr.build_portfolio_review(sample_rows, pr_st, mode="weights")
bmap = {b["key"]: [x["name"] for x in b["items"]] for b in rv["buckets"]}
check("組合四桶分流：虧損→review、好股破年線→watch、全面強→core、興櫃→blind",
      bmap["review"] == ["弱勢虧損股"] and bmap["watch"] == ["好股破年線"]
      and bmap["core"] == ["穩健核心股"] and bmap["blind"] == ["興櫃黑箱股"])
check("六構面組合健康條：固定 6 個獨立構面（含獲利品質／成長領先／趨勢／籌碼）",
      len(rv["six_pillars"]) == 6 and {x["key"] for x in rv["six_pillars"]} == {"quality", "growth", "valuation", "trend", "chips", "visibility"})
peers = rv["rebalance"]["peer_swaps"][0]["peers"]
peer_codes = [p["code"] for p in peers]
check("多維度同業公開標竿：排除原持股、排除融資暴增(9004)與極低假PE(9005)，保留強勢甲乙",
      "9001" not in peer_codes and "9004" not in peer_codes and "9005" not in peer_codes
      and peer_codes[:2] == ["9002", "9003"])
check("30 天 If-Then 追蹤卡與壓力脆弱點完整且不含買賣推介禁語",
      all(x["if_keep"] and x["if_warn"] for x in rv["matrix"])
      and any(x["name"] == "興櫃黑箱股" for x in rv["stress"]["liquidity_blind"])
      and any(x["name"] == "穩健核心股" for x in rv["stress"]["cushion"])
      and not any(w in json.dumps(rv, ensure_ascii=False) for w in banned_words))
# 出貨認列防誤殺：合約負債季減但營收高成長（出貨認列）不誤殺進 review
ship_row = {"code": "9008", "name": "出貨認列股", "market": "sii", "weight": 100.0,
            "m": {"vs_ma240": {"v": -5.0}, "revenue": {"cum_yoy": 38.0, "industry": "電機機械"}},
            "card": {"ttm_eps": 20.0, "lynch": {"class": "快速成長"}, "uncertainty": {"level": "中"},
                     "fin": {"cl_qoq": -19.0, "fcf": {"fcf": 500000, "conversion": 75.0}},
                     "kill_switches": [{"name": "在手訂單／預收轉弱", "hit": True}]}}
ship_sc = pr.score_six_pillars(ship_row, pr_st)
ship_bk, _, _ = pr.triage_row(ship_row, ship_sc)
check("出貨認列防誤殺：合約負債季減但累計營收 +38% 歸入 watch 而非強制紅燈 review", ship_bk == "watch")

# ── P0/P1/P2 迴歸與新功能測試（2026-11-23） ──
# 1. B1：業外佔比 > 20% (core_check.flag=True) 必須在獲利品質扣分並附註，不可反手加分
nonop_row = {"code": "9009", "name": "業外偏高股", "market": "sii", "weight": 20.0,
             "m": {"revenue": {"cum_yoy": 5.0}},
             "card": {"ttm_eps": 1.0, "core_check": {"year": 2025, "eps": 2.0, "core": 0.5, "non_op_pct": 75.0, "flag": True},
                      "fin": {"fcf": {"fcf": -100000}}, "lynch": {"class": "穩健成長"}, "uncertainty": {"level": "高"}}}
nonop_sc = pr.score_six_pillars(nonop_row, pr_st)
check("B1 修正：core_check.flag=True 觸發獲利品質偏弱與業外提示（不再誤加分）",
      nonop_sc["pillars"]["quality"]["status"] == "warn" and "業外" in nonop_sc["pillars"]["quality"]["note"])

# 2. B5：weights_only 模式小比重（0.4%）不被 round(mv) 捨入歸零
from holdings import build as hb_mod, portfolio as pf_mod
with tempfile.TemporaryDirectory() as td_w:
    td_p = Path(td_w)
    st_w = Store(":memory:")
    st_w.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}, {"code": "2308", "market": "sii", "name": "台達電"}])
    hs_w = [pf_mod.Holding(name="台積電", weight=99.6), pf_mod.Holding(name="台達電", weight=0.4)]
    out_w = hb_mod.build(store=st_w, out=td_p, ua_dir=td_p / "empty", holdings=hs_w, title="比重精度測試", with_cards=False)
    w_map = {x["code"]: x["weight"] for x in out_w["rows"]}
    check("B5 修正：weights_only 模式 0.4% 小比重完整保留不歸零", abs(w_map["2308"] - 0.4) < 0.01 and abs(w_map["2330"] - 99.6) < 0.01)

# 3. 2026 共振 X 光（ENB）與純前端反事實調倉沙盒
xr_st = Store(":memory:")
xr_rows_px = []
base_d = dt.date(2025, 1, 2)
for i in range(60):
    d = (base_d + dt.timedelta(days=i)).isoformat()
    # A 與 B 高度同漲同跌（相關接近 +1），C 與其反向（低相關）
    step = (1.03 if i % 2 == 0 else 0.98)
    inv_step = (0.98 if i % 2 == 0 else 1.03)
    pa = 100.0 * (step ** (i // 2)) * (1 + (0.04 if i % 3 == 0 else -0.02))
    pb = 50.0 * (step ** (i // 2)) * (1 + (0.04 if i % 3 == 0 else -0.02))
    pc = 80.0 * (inv_step ** (i // 2)) * (1 + (-0.03 if i % 3 == 0 else 0.025))
    xr_rows_px.append({"code": "1001", "date": d, "open": pa, "high": pa, "low": pa, "close": round(pa, 2), "volume": 1000, "src": U})
    xr_rows_px.append({"code": "1002", "date": d, "open": pb, "high": pb, "low": pb, "close": round(pb, 2), "volume": 1000, "src": U})
    xr_rows_px.append({"code": "1003", "date": d, "open": pc, "high": pc, "low": pc, "close": round(pc, 2), "volume": 1000, "src": U})
xr_st.upsert("prices", xr_rows_px)
xr_in = [
    {"code": "1001", "name": "共振甲", "market": "sii", "weight": 40.0, "m": {}, "card": {}},
    {"code": "1002", "name": "共振乙", "market": "sii", "weight": 40.0, "m": {}, "card": {}},
    {"code": "1003", "name": "分散丙", "market": "sii", "weight": 20.0, "m": {}, "card": {}},
]
xr = pr.compute_correlation_xray(xr_in, xr_st)
check("2026 共振 X 光：抓出高共振配對（甲×乙）與有效獨立押注 ENB",
      xr.get("n_stocks") == 3 and xr["top_pairs"][0]["corr"] > 0.95 and 1.0 < xr["enb_weighted"] < 2.2)
rv_full = pr.build_portfolio_review(xr_in, xr_st, mode="weights")
sb = rv_full.get("sandbox") or {}
check("2026 反事實調倉沙盒：輸出對齊收盤序列與 4 組一鍵預設情境",
      len(sb.get("dates") or []) == 60 and len(sb.get("series") or []) == 3 and len(sb.get("presets") or []) == 4)

# 4. watch 桶急迫度子標籤
w_items = [x for b in rv["buckets"] if b["key"] == "watch" for x in b["items"]]
check("watch 桶細分急迫度子標籤（sub_tag）", all(x.get("sub_tag") is not None for x in w_items))

# 5. metrics.py ohlc 瘦身預算 ma60/ma240
px_270 = [{"date": (dt.date(2025, 1, 1) + dt.timedelta(days=i)).isoformat(), "open": 100.0 + i * 0.1,
           "high": 101.0 + i * 0.1, "low": 99.0 + i * 0.1, "close": 100.0 + i * 0.1, "volume": 500, "src": U} for i in range(270)]
pm_270 = metrics.price_metrics(px_270)
check("日 K ohlc 瘦身至最多 260 筆且預含 ma60 與 ma240",
      len(pm_270["ohlc"]) == 260 and len(pm_270["ohlc"][-1]) == 7 and pm_270["ohlc"][-1][6] is not None)

# 6. Telegram 例外推播格式化（無買賣禁語、無變化回 None）
from holdings import notify as nf_mod
check("Telegram 例外推播：無變化且無系統異常時回傳 None 不打擾",
      nf_mod.format_message({"changes": [], "ua_notice": None}) is None)
nf_msg = nf_mod.format_message({"last_trading_day": "2026-11-23", "ua_notice": None,
                                "changes": [{"code": "2330", "name": "台積電", "text": "今天跌破年線"}],
                                "review": {"buckets": rv["buckets"], "xray": xr}})
check("Telegram 例外推播：包含變化與 ENB 且不含買賣禁語",
      bool(nf_msg) and "台積電" in nf_msg and "有效獨立押注" in nf_msg and not any(w in nf_msg for w in banned_words))

# 7. B3：uanalyze_reporter IC Memo 敏感度矩陣確有輸出資料列
import uanalyze_reporter as urep_mod
from unittest.mock import patch as _patch
class _MockClient:
    data_source = "public"
    def get_per_share_valuation(self, c): return {"stock_name": "測試股", "metrics": {"每股EPS（近四季）": {"TTM": 10.0}}, "eps_ttm_growth_pct": 15.0}
    def get_consensus_revisions(self, c): return {"consensus_avg_eps_2026": 10.0, "consensus_avg_eps_2027": 12.0}
    def get_contract_liabilities(self, c): return {"latest_4_quarters": {}}
    def get_revenue_and_margins(self, c): return {"latest_quarterly_margins": {}}
    def get_dupont_analysis(self, c): return {"latest_dupont_factors": {}}
    def get_pe_pb_bands(self, c): return {}
    def get_comparison_pool(self, c): return {"main_industry": "測試業", "peers": []}
    def get_crash_statistics(self, c): return {}
    def calculate_advanced_dcf(self, **kw):
        return {"fair_value": 150.0, "upside_potential_pct": 15.0, "rating": "觀察", "pv_1_5": 50.0, "pv_6_10": 40.0,
                "pv_terminal": 60.0, "terminal_share_pct": 40.0, "implied_market_g1_pct": 12.0,
                "sensitivity_matrix": {"WACC_10%": {"g1_15%": {"fair_value": 150.0, "upside_pct": 15.0}}}}
with _patch.object(urep_mod, "get_realtime_quote", return_value={"current_price": 130.0, "stock_name": "測試股", "change_pct": 1.0, "source": "MOCK", "trade_time": "13:30"}):
    memo_txt = urep_mod.UAnalyzeReporter(_MockClient()).generate_institutional_report("9999")
check("B3 修正：IC Memo 二維敏感度矩陣實際輸出數據列且不含寫死護城河吹捧",
      "| **10%** | 150.0 元 (15.0%) |" in memo_txt and "具備產業定價權與技術護城河" not in memo_txt)

# 8. 2026 模組 A（PCA 隱性共振 X 光＋風險貢獻＋跨產業主題重疊）與模組 B（急跌段＋降共振劇本）
from holdings import analytics as an_mod, debate as db_mod
an_rows = list(xr_in) + [
    {"code": "7999", "name": "興櫃矽光", "market": "esb", "weight": 15.0, "m": {}, "card": {}},
]
mock_debates = {
    "1001": {
        "mode": "ic_debate", "asof": "2026-11-23", "theme_tags": ["矽光子 / CPO", "AI 資料中心"],
        "stance": "多空高度分歧", "key_debate": "測試核心爭議：高本益比能否靠量產兌現。",
        "bull": [{"point": "月營收年增 40%", "cite": "公開月營收"}],
        "bear": [{"point": "本益比處 5 年上緣", "cite": "BWIBBU"}],
        "risk_officer": {"verdict": "單檔倉位警戒", "note": "波動偏高", "cite": "風險分解"},
        "the_crux": {"metric": "下季毛利率", "timeline": "下季法說", "bull_trigger": "毛利率 > 30%", "bear_trigger": "毛利率 < 25%"},
    },
    "7999": {"mode": "ic_debate", "theme_tags": ["矽光子 / CPO"], "stance": "資料不足", "key_debate": "興櫃早期驗證。", "bull": [], "bear": [], "risk_officer": {}, "the_crux": {}},
}
an = an_mod.compute_portfolio_analytics(an_rows, xr_st, debates=mock_debates, review=rv_full)
rc_sum = sum(x["risk_pct"] for x in an.get("risk_contrib", []))
cpo_cluster = next((t for t in an.get("theme_clusters", []) if t["theme"] == "矽光子 / CPO"), None)
extra_p = (an.get("replay_meta") or {}).get("extra_preset") or {}
extra_w_sum = sum((extra_p.get("weights") or {}).values())

check("2026 模組 A：PCA 有效獨立押注數與第一主成分解釋變異比計算合理",
      an.get("eligible_count") == 3 and 1.0 <= an.get("effective_bets", 0) <= 3.0 and 40.0 <= an.get("pc1_var_pct", 0) <= 100.0)
check("2026 模組 A：邊際風險貢獻比（risk_pct）總和約 100% 且列出波動與均相關",
      99.0 <= rc_sum <= 101.0 and len(an.get("risk_contrib", [])) == 3 and all(x.get("vol60", 0) > 0 for x in an["risk_contrib"]))
check("2026 模組 A：高共振連線（edges）抓出甲×乙（corr > 0.95）與大跌條件傳染",
      bool(an.get("edges")) and an["edges"][0]["corr"] > 0.95 and an["edges"][0]["code_a"] == "1001" and an["edges"][0]["code_b"] == "1002")
check("2026 模組 A：跨產業隱性敘事重疊（theme_clusters）納入興櫃並加總權重",
      cpo_cluster is not None and cpo_cluster["count"] == 2 and abs(cpo_cluster["weight"] - 55.0) < 0.2)
check("2026 模組 B：replay_meta 產出降共振＋20% 現金劇本（總和約 100%）",
      extra_p.get("id") == "de_correlate" and (extra_p.get("weights") or {}).get("CASH") == 20.0 and 99.0 <= extra_w_sum <= 101.0)

# 9. 2026 模組 C（多代理投委會紅藍軍辯論掛載、動態風險注入、初稿退回與合規禁語檢查）
db_rows = [dict(r) for r in an_rows]
db_summary = db_mod.attach_debates(db_rows, mock_debates, analytics=an)
db_1001 = next(x for x in db_rows if x["code"] == "1001")["debate"]
db_1002 = next(x for x in db_rows if x["code"] == "1002")["debate"]
check("2026 模組 C：已收錄個股掛載正式 ic_debate 並動態注入本組合專屬風險占比",
      db_1001["mode"] == "ic_debate" and "總波動風險" in (db_1001.get("risk_officer") or {}).get("portfolio_risk", ""))
check("2026 模組 C：未收錄個股自動生成透明 data_draft 初稿且含單一勝負手",
      db_1002["mode"] == "data_draft" and bool(db_1002.get("bull")) and bool(db_1002.get("bear")) and bool((db_1002.get("the_crux") or {}).get("metric")))
all_db_txt = json.dumps(db_summary, ensure_ascii=False) + json.dumps(rv_full, ensure_ascii=False)
real_debates = db_mod.load_debates()
if real_debates:
    all_db_txt += json.dumps(real_debates, ensure_ascii=False)
check("2026 模組 C：投委會辯論、組合診斷與本機 ic_debates.json 嚴格不含合規禁語及同義詞",
      not any(w in all_db_txt for w in db_mod.BANNED_PHRASES))
if real_debates:
    plain_jargon = ("ENB", "相關係數", "MDD", "Sharpe", "DCF", "FCF", "HRP", "CVaR", "Ledoit-Wolf", "存銷比", "合約負債", "Crux", "Key Debate", "投委會", "風控長", "MRM", "PIC", "CPO", "HVDC", "PLTC", "NTC", "QFN", "WLP", "RDL", "CDU", "BIS", "MLCC")
    plain_all_txt = json.dumps({k: v.get("plain") for k, v in real_debates.items()}, ensure_ascii=False)
    full_deb_txt = json.dumps(real_debates, ensure_ascii=False)
    other_names = [n for n, _ in pf_mod.other_portfolios()]
    all_cross_leak = any(w in full_deb_txt for w in other_names)
    check("2026 模組 C：本機 ic_debates.json 全部個股含純白話 plain 區塊且零黑話零跨人串台",
          all(bool(v.get("plain") and v["plain"].get("why_watch") and v["plain"].get("watch_next")) for v in real_debates.values())
          and not any(j in plain_all_txt for j in plain_jargon)
          and not all_cross_leak)
    check("公正客觀門檻：本機 ic_debates.json 每檔皆備齊一手產業定位與競爭硬傷，且零討好／假設性緩頰詞",
          all(bool(v.get("industry_position") and v.get("competitive_threats")) for v in real_debates.values())
          and not any(w in full_deb_txt for w in db_mod.SYCOPHANCY_PHRASES))

# 10. 1+3 行動導向決策劇本（3 種心態切換、4 組純客觀風險×波動分群、純財報同題材排序、零禁詞與零討好詞）
pb_test = an_mod.build_action_playbook(db_rows, an, rv_full)
pb_txt = json.dumps(pb_test, ensure_ascii=False)
check("1+3 行動劇本：產出 3 種心態劇本且每種皆含 3 步具體做法與 4 組不矛盾分群（高波動不混入低波動緩衝）",
      len(pb_test.get("modes") or []) == 3
      and all(len(m.get("steps") or []) >= 2 for m in pb_test["modes"])
      and set((pb_test.get("groups") or {}).keys()) == {"action_first", "hold_watch", "solid_high_vol", "cushion"}
      and bool(pb_test.get("theme_rankings")))
check("1+3 行動劇本：嚴格不含合規禁詞、同義詞、賭博語「開獎日」與討好／假設性緩頰詞",
      not any(w in pb_txt for w in db_mod.BANNED_PHRASES)
      and not any(w in pb_txt for w in db_mod.SYCOPHANCY_PHRASES)
      and "開獎" not in pb_txt)
# P1-2 / P1-5 / P2-11 回歸測試：純財報排序不受分流桶灌分、興櫃不吃 stance 文字後門、執行期禁詞擋寫入
tr_weak_test = an_mod.build_action_playbook([
    {"code": "A1", "name": "高現金龍頭", "market": "sii", "weight": 25.0, "m": {"revenue": {"cum_yoy": 35.0}},
     "card": {"ttm_eps": 30.0, "fin": {"fcf": {"fcf": 50000, "conversion": 78.0}}}, "debate": {"theme_tags": ["測試題材"], "plain": {}}},
    {"code": "A2", "name": "核心但轉化低", "market": "sii", "weight": 25.0, "m": {"revenue": {"cum_yoy": 35.0}},
     "card": {"ttm_eps": 12.0, "fin": {"fcf": {"fcf": 1000, "conversion": 35.0}}}, "debate": {"theme_tags": ["測試題材"], "plain": {}}},
    {"code": "A3", "name": "虧損轉機股", "market": "sii", "weight": 25.0, "m": {"revenue": {"cum_yoy": -10.0}},
     "card": {"ttm_eps": -2.0, "fin": {"fcf": {"fcf": -500, "conversion": None}}}, "debate": {"theme_tags": ["測試題材"], "plain": {}}},
    {"code": "E1", "name": "興櫃無數字", "market": "esb", "weight": 25.0, "m": {}, "card": {},
     "debate": {"theme_tags": ["測試題材"], "stance": "具獲利潛力", "plain": {}}},
], {"theme_clusters": [{"theme": "測試題材", "count": 4, "weight": 100.0, "members": ["高現金龍頭", "核心但轉化低", "虧損轉機股", "興櫃無數字"]}],
    "risk_contrib": [{"code": "A2", "vol60": 76.0, "avg_corr": 0.42, "risk_diff": 3.0}]},
   {"matrix": [{"code": "A1", "bucket": "watch"}, {"code": "A2", "bucket": "core"}, {"code": "A3", "bucket": "review"}, {"code": "E1", "bucket": "blind"}]})
tr_obj = (tr_weak_test.get("theme_rankings") or [{}])[0]
check("P1-1／P1-2／P1-5 回歸：純財報排序高現金(watch)勝轉化低(core)、高波動core進solid_high_vol不進cushion、興櫃無esb_profit進action_first",
      tr_obj.get("ranking_text", "").startswith("高現金龍頭")
      and "虧損轉機股" in tr_obj.get("tip", "")
      and any(x["code"] == "A2" for x in tr_weak_test["groups"]["solid_high_vol"])
      and not any(x["code"] == "A2" for x in tr_weak_test["groups"]["cushion"])
      and any(x["code"] == "E1" for x in tr_weak_test["groups"]["action_first"]))
ban_blocked = False
try:
    db_mod.assert_clean_debate({"plain": {"why_watch": "虧損很正常，別再買其他股"}})
except ValueError:
    ban_blocked = True
check("P2-11 回歸：debate.assert_clean_debate 執行期確實阻擋合規禁語與討好語", ban_blocked)

# 11. 除權息還原回歸：build.build 與 branch_update.analyze（不觸發假大跌/假破年線，且真實市值用未還原收盤）
from holdings import branch_update as bu_mod, card as card_mod

with tempfile.TemporaryDirectory() as tmp_ex:
    tmp_ex_p = Path(tmp_ex)
    (tmp_ex_p / "holdings-2026-11-24.csv").write_text(
        "帳戶,名稱,類別,市價,均價,股數,損益,報酬率%\nA,還原測試,現股,100,90,1000,10000,11.1\n", encoding="utf-8")
    (tmp_ex_p / "ua").mkdir()
    st_ex = Store(":memory:")
    st_ex.upsert("names", [{"code": "2330", "market": "sii", "name": "還原測試"}])
    # 建 260 個交易日：前 259 天收 110，最後一天除息 10 元平盤收 100（factor = 110/100 = 1.1）
    td_ex = []
    d_cur = dt.date(2025, 11, 1)
    while len(td_ex) < 260:
        if d_cur.weekday() < 5:
            td_ex.append(d_cur.isoformat())
        d_cur += dt.timedelta(days=1)
    px_ex = []
    for i, d_iso in enumerate(td_ex):
        c_val = 110.0 if i < 259 else 100.0
        px_ex.append({"code": "2330", "date": d_iso, "open": c_val, "high": c_val, "low": c_val, "close": c_val, "volume": 1000, "src": U})
    st_ex.upsert("prices", px_ex)
    st_ex.upsert("crash_adj", [{"code": "2330", "date": td_ex[-1], "kind": "ex", "pre_close": 110.0, "ref_price": 100.0, "factor": 1.1, "src": U}])
    d_ex = B.build(store=st_ex, today=dt.date(2026, 11, 24), out=tmp_ex_p / "out", ua_dir=tmp_ex_p / "ua",
                   holdings_csv=tmp_ex_p / "holdings-2026-11-24.csv")
    row_ex = d_ex["rows"][0]
    rules_ex = {a["rule"] for a in row_ex["alerts"]}
    check("除權息還原（build.build）：除息平盤日 chg1d=0%、無假大跌/假破年線，且真實市值維持未還原 100 元×1000 股",
          row_ex["m"]["chg1d"]["v"] == 0.0 and row_ex["m"]["vs_ma240"]["v"] == 0.0
          and "big_drop" not in rules_ex and "ma240_break" not in rules_ex
          and row_ex["mv"] == 100000 and row_ex["m"]["close"]["v"] == 100.0,
          f"chg1d={row_ex['m']['chg1d']['v']}, mv={row_ex['mv']}, rules={rules_ex}")

    # 分點擇時除權息還原回歸（除息日設在 td_ex[245]，買進日 td_ex[235]，20 日後 td_ex[255] 平盤除息應為 timing_pct=0；尾盤填息至 115 使 score > 0 留榜）
    st_br = Store(":memory:")
    px_br = []
    for i, d_iso in enumerate(td_ex):
        if i < 245:
            c_val = 110.0
        elif i <= 255:
            c_val = 100.0
        else:
            c_val = 115.0
        px_br.append({"code": "2330", "date": d_iso, "open": c_val, "high": c_val, "low": c_val, "close": c_val, "volume": 1000, "src": U})
    st_br.upsert("prices", px_br)
    st_br.upsert("crash_adj", [{"code": "2330", "date": td_ex[245], "kind": "ex", "pre_close": 110.0, "ref_price": 100.0, "factor": 1.1, "src": U}])
    st_br.upsert("br_top", [{"code": "2330", "date": td_ex[-1], "period": "240d", "side": "buy", "rank": 1,
                             "branch_id": "1470", "name": "摩根測試", "buy": 200, "sell": 0, "net": 200, "pct": 10.0, "src": U}])
    st_br.upsert("br_daily", [{"code": "2330", "branch_id": "1470", "date": td_ex[235], "buy": 200, "sell": 0, "src": U}])
    br_res = bu_mod.analyze(st_br, "2330", td_ex[-1])
    check("除權息還原（branch_update.analyze）：跨除息平盤 20 日分點擇時 timing_pct=0.0%",
          len(br_res["branches"]) == 1 and abs(br_res["branches"][0]["timing_pct"]) < 0.05,
          str(br_res["branches"]))

# 12. 河流圖月底抽樣回歸：48 個月月底抽樣 + 近期 20 天日資料（< 120 筆）仍可算出近 5 年 PE/PB 河流圖與足球場
st_per = Store(":memory:")
st_per.upsert("names", [{"code": "3017", "market": "sii", "name": "奇鋐"}, {"code": "9911", "market": "sii", "name": "不足樣本"}])
st_per.upsert("revenue", [
    {"code": "3017", "date": "2026-10", "revenue": 10000, "yoy": 40.0, "mom": 5.0, "cum_yoy": 35.0, "industry": "電腦及週邊設備業", "src": U},
    {"code": "9911", "date": "2026-10", "revenue": 500, "yoy": 10.0, "mom": 1.0, "cum_yoy": 8.0, "industry": "其他", "src": U},
])
per_m_rows = []
# 建 48 個月月底抽樣點（2022-11 ~ 2026-10，PE 由 15 遞增至 30）
y0, m0 = 2022, 11
for k in range(48):
    ym_d = dt.date(y0 + (m0 + k - 1) // 12, (m0 + k - 1) % 12 + 1, 25).isoformat()
    pe_v = 15.0 + (k / 47.0) * 15.0
    pb_v = 3.0 + (k / 47.0) * 3.0
    per_m_rows.append({"code": "3017", "date": ym_d, "pe": round(pe_v, 2), "pb": round(pb_v, 2), "yield": 1.5, "src": U})
# 再補近期 2026-11 共 20 天高 PE（40 倍），總筆數 68 < 120 且不應讓最近 20 天稀釋 4 年中位數
for dd in range(1, 21):
    per_m_rows.append({"code": "3017", "date": f"2026-11-{dd:02d}", "pe": 40.0, "pb": 8.0, "yield": 1.2, "src": U})
for dd in range(1, 26):
    per_m_rows.append({"code": "9911", "date": f"2026-11-{dd:02d}", "pe": 12.0 + dd * 0.1, "pb": 1.5, "yield": 3.0, "src": U})
st_per.upsert("per", per_m_rows)
st_per.upsert("market_quotes", [{"code": "3017", "date": "2026-11-20", "market": "sii", "close": 680.0, "volume": 5000, "src": U}])

pe_3017 = card_mod.pe_position(st_per, "3017")
pb_3017 = card_mod.pb_position(st_per, "3017")
card_3017 = card_mod.build_card("3017", st_per, ua=None, m=card_mod.market_metrics(st_per, "3017"))
fb_ids_3017 = {b["id"] for b in (card_3017.get("football") or {}).get("bars", [])}
pe_9911 = card_mod.pe_position(st_per, "9911")
pb_9911 = card_mod.pb_position(st_per, "9911")
check("河流圖月底抽樣回歸（card.py）：3017 48個月+20天日資料(<120)依月抽樣正常計算 PE/PB 河流圖且不被近月稀釋，足球場含 pe5y/pb5y",
      pe_3017 is not None and pe_3017.get("sampling") == "monthly" and pe_3017.get("days") == 49
      and pe_3017["median"] < 25.0 and pb_3017 is not None and pb_3017.get("sampling") == "monthly"
      and {"pe5y", "pb5y"} <= fb_ids_3017,
      f"pe_3017={pe_3017}, fb={fb_ids_3017}")
check("河流圖樣本不足門檻維持：僅 25 筆日資料（< 120 且跨度 < 36 個月）不誤算河流圖",
      pe_9911 is not None and "note" in pe_9911 and pb_9911 is None)


def test_holdings_all_checks():
    failed = [name for name, cond in results if not cond]
    assert not failed, f"Failed checks: {failed}"


if __name__ == "__main__":
    ok = sum(1 for _, c in results if c)
    print(f"\n{ok}/{len(results)} PASS")
    raise SystemExit(0 if ok == len(results) else 1)
