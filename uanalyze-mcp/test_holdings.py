"""持股總表與提醒的離線測試：解析、指標、提醒規則、組表。不連網。

用法：python -X utf8 test_holdings.py
"""
import datetime as dt
import json
import tempfile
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

raw = j([{"Date": "1151120", "SecuritiesCompanyCode": "4573", "CompanyName": "高明鐵", "Highest": "339", "Lowest": "258.5",
          "LatestPrice": "288", "TransactionVolume": "2909501"}])
r = sources.parse_esb(raw, U)[0]
check("興櫃當日行情", r["date"] == "2026-11-20" and r["close"] == 288 and r["code"] == "4573")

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
        "B,擎亞二,可轉債,90,100,15000,-150000,-10\n", encoding="utf-8")
    (tmp / "ua").mkdir()
    (tmp / "ua" / "2026-11-21.json").write_text(json.dumps({"asof": "2026-11-21", "stocks": {"2330": dict(ua_now, code="2330")}}), encoding="utf-8")
    st = Store(":memory:")
    st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}, {"code": "8096", "market": "otc", "name": "擎亞"}])
    st.upsert("prices", [dict(p, code="2330") for p in prices])
    st.upsert("revenue", [{"code": "2330", "date": "2026-10", "revenue": 1, "yoy": 10, "mom": 1, "cum_yoy": 5, "industry": "半導體業", "src": U}])
    d = B.build(store=st, today=dt.date(2026, 11, 21), out=tmp / "out", ua_dir=tmp / "ua", holdings_csv=tmp / "holdings-2026-11-21.csv")
    tsmc = next(r for r in d["rows"] if r["code"] == "2330")
    check("組表：同名多帳戶合併、可轉債對到標的股", len(d["rows"]) == 2 and tsmc["shares"] == 2000
          and any(r["underlying_of"] == "擎亞二" and r["code"] == "8096" for r in d["rows"]))
    check("組表：市值用最新收盤（90 元 × 2000 股 + 可轉債清單市值）", d["portfolio"]["total_mv"] == 90 * 2000 + 90 * 15000)
    check("組表：融資部位比重", tsmc["margin_mv"] == 90000)
    html = (tmp / "out" / "index.html").read_text(encoding="utf-8")
    check("儀表板 HTML 已塞入資料", "/*__DATA__*/null" not in html and '"holdings_asof": "2026-11-21"' in html)
    st.upsert("revenue", [{"code": "2330", "date": "2026-11", "revenue": 1, "yoy": 12, "mom": 1, "cum_yoy": 6, "industry": "半導體業", "src": U}])
    d2 = B.build(store=st, today=dt.date(2026, 11, 22), out=tmp / "out", ua_dir=tmp / "ua", holdings_csv=tmp / "holdings-2026-11-21.csv")
    check("組表：新月營收公布會進今天有變化", any(a["rule"] == "revenue_new" for a in d2["changes"]))

ok = sum(1 for _, c in results if c)
print(f"\n{ok}/{len(results)} PASS")
raise SystemExit(0 if ok == len(results) else 1)
