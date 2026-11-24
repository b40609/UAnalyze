"""M3 崩盤選股引擎（holdings/crash.py）離線單元測試：純假資料，零外網請求。"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from holdings import crash as cr  # noqa: E402
from holdings import debate as db_mod  # noqa: E402
from holdings import sources  # noqa: E402
from holdings.store import Store  # noqa: E402

U = "https://www.twse.com.tw/test"
fails = 0
passed = 0


def check(name: str, cond: bool, msg: str = ""):
    global fails, passed
    if cond:
        passed += 1
        print(f"PASS {name}", msg)
    else:
        fails += 1
        print(f"FAIL {name}", msg)


def j(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


# ── 1. 官方解析器（加權指數、TWSE/TPEx 除權息與減資、多格式民國日期） ─────────

taiex_raw = j({
    "stat": "OK",
    "fields": ["日期", "開盤指數", "最高指數", "最低指數", "收盤指數"],
    "data": [
        ["115/11/02", "45,034.53", "45,156.17", "44,399.10", "44,920.14"],
        ["115/11/23", "35,899.48", "37,108.20", "35,442.41", "36,811.89"],
    ],
})
t_rows = sources.parse_twse_taiex(taiex_raw, U)
check("TWSE 加權指數解析：日期轉西元、去除千分位",
      len(t_rows) == 2 and t_rows[0]["date"] == "2026-11-02" and t_rows[1]["close"] == 36811.89)

tw_ex_raw = j({
    "stat": "OK",
    "fields": ["資料日期", "股票代號", "股票名稱", "除權息前收盤價", "除權息參考價"],
    "data": [["98年07月15日", "2330", "台積電", "55.80", "52.53"]],
})
ex1 = sources.parse_twse_exright(tw_ex_raw, U)
check("TWSE 除權息解析（TWT49U）：98年07月15日 → 2009-07-15 與還原係數",
      len(ex1) == 1 and ex1[0]["date"] == "2009-07-15" and abs(ex1[0]["factor"] - 55.80 / 52.53) < 1e-5)

tp_ex_raw = j({
    "stat": "ok",
    "tables": [{"fields": ["除權息日期", "代號", "名稱", "除權息前收盤價", "除權息參考價"],
                "data": [["98/07/24", "6187", "萬潤", "22.30", "20.57"]]}],
})
ex2 = sources.parse_tpex_exright(tp_ex_raw, U)
check("TPEx 除權息解析（exDailyQ）：98/07/24 → 2009-07-24 與還原係數",
      len(ex2) == 1 and ex2[0]["date"] == "2009-07-24" and abs(ex2[0]["factor"] - 22.30 / 20.57) < 1e-5)

tw_cr_raw = j({
    "stat": "OK",
    "fields": ["恢復買賣日期", "股票代號", "名稱", "停止買賣前收盤價格", "恢復買賣參考價"],
    "data": [["107/01/22", "1471", "首利", "5.73", "7.93"]],
})
cr1 = sources.parse_twse_capred(tw_cr_raw, U)
check("TWSE 減資解析（TWTAUU）：彌補虧損減資係數 < 1",
      len(cr1) == 1 and cr1[0]["date"] == "2018-01-22" and cr1[0]["kind"] == "capred"
      and abs(cr1[0]["factor"] - 5.73 / 7.93) < 1e-5)

tp_cr_raw = j({
    "stat": "ok",
    "tables": [{"fields": ["恢復買賣日期", "股票代號", "名稱", "最後交易日之收盤價格", "減資恢復買賣開始日參考價格"],
                "data": [["1070102", "5383", "金利", "10.50", "14.97"]]}],
})
cr2 = sources.parse_tpex_capred(tp_cr_raw, U)
check("TPEx 減資解析（revivt）：7 碼無斜線民國日期 1070102 → 2018-01-02",
      len(cr2) == 1 and cr2[0]["date"] == "2018-01-02" and abs(cr2[0]["factor"] - 10.50 / 14.97) < 1e-5)

# TWSE 2011 年前減資自動回空（不發無效請求）
class _NoCallHttp:
    def fetch(self, *a, **kw):
        raise AssertionError("2011 年前不應送出減資請求")

ms_guard = sources.MarketSource(http=_NoCallHttp(), today=dt.date(2026, 11, 24))
check("TWSE/TPEx 減資防呆：end < 2011-01-01 直接回空陣列",
      ms_guard.capred_range("sii", dt.date(2007, 10, 29), dt.date(2009, 11, 20)) == [])


# ── 2. 官方除權息＋減資連乘還原公式 ──────────────────────────────────────────

adjs = [
    {"date": "2008-11-20", "factor": 1.10},  # 恰好在起日當天（不含，因起日收盤已除過）
    {"date": "2009-07-15", "factor": 1.06225},
    {"date": "2009-09-01", "factor": 0.80},  # 減資
    {"date": "2009-11-21", "factor": 1.20},  # 超過迄日（不含）
]
ret_adj, mult = cr.adjusted_return(100.0, 150.0, adjs, "2008-11-20", "2009-11-20")
expected_ret = round((150.0 / 100.0 * 1.06225 * 0.80 - 1.0) * 100.0, 2)
check("還原報酬公式：只計 (d0, d1] 內除權息與減資連乘",
      ret_adj == expected_ret and abs(mult - round(1.06225 * 0.80, 4)) < 1e-4, f"{ret_adj}% vs {expected_ret}%")


# ── 3. 單次極端扭曲偵測（林區條件 2） ────────────────────────────────────────

check("單次極端扭曲：4 次裡僅 1 次 +300%、其餘平庸 → 標記排除",
      cr.detect_single_spike_skew([5.0, 10.0, -5.0, 300.0]) is True)
check("一致強反彈不誤殺：4 次分別 +40%/+50%/+60%/+250% → 不誤判為單次扭曲",
      cr.detect_single_spike_skew([40.0, 50.0, 60.0, 250.0]) is False)
check("全部負報酬：不誤觸正報酬扭曲",
      cr.detect_single_spike_skew([-10.0, -20.0, -5.0, -15.0]) is False)


# ── 4. 大盤位階與三分門檻進度（-9% / -18% / -27%） ──────────────────────────

base_d = dt.date(2026, 1, 2)
taiex_seq = []
for i in range(100):
    d = (base_d + dt.timedelta(days=i)).isoformat()
    cl = 20000.0 + i * 250.0 if i < 80 else 40000.0 - (i - 79) * 380.0
    taiex_seq.append({"date": d, "open": cl, "high": cl, "low": cl, "close": cl, "src": U})
# peak = 20000 + 79*250 = 39750? 修正使最高明確在 40000，最後在 32400 (-19%)
taiex_seq[79]["close"] = 40000.0
taiex_seq[-1]["close"] = 32400.0
ms_out = cr.compute_market_status(taiex_seq)
check("大盤三分門檻：-19% 精準觸及第 1 (-9%) 與第 2 (-18%) 段，未觸及第 3 (-27%) 段",
      ms_out["available"] is True and ms_out["drawdown_pct"] == -19.0 and ms_out["tranches_hit"] == 2
      and [t["hit"] for t in ms_out["tranches"]] == [True, True, False],
      f"dd={ms_out['drawdown_pct']}%, hit={ms_out['tranches_hit']}")


# ── 5. 端到端全市場崩盤排序、林區三條件、單股查詢、HTML 與合規檢驗 ─────────

st = Store(":memory:")
st.upsert("taiex", taiex_seq)
st.upsert("names", [
    {"code": "2001", "market": "sii", "name": "上游龍頭甲"},
    {"code": "2002", "market": "otc", "name": "單次暴衝乙"},
    {"code": "2003", "market": "sii", "name": "低價地雷丙"},
    {"code": "2004", "market": "sii", "name": "抗跌防禦丁"},
    {"code": "2005", "market": "otc", "name": "新掛牌戊"},
    {"code": "2006", "market": "sii", "name": "現代科技己"},
])
st.upsert("revenue", [
    {"code": "2001", "date": "2026-10", "revenue": 1000, "yoy": 35.0, "mom": 5.0, "cum_yoy": 42.0, "industry": "半導體業", "src": U},
    {"code": "2002", "date": "2026-10", "revenue": 800, "yoy": 10.0, "mom": 1.0, "cum_yoy": 12.0, "industry": "電子零組件業", "src": U},
    {"code": "2003", "date": "2026-10", "revenue": 100, "yoy": -40.0, "mom": -5.0, "cum_yoy": -35.0, "industry": "通信網路業", "src": U},
    {"code": "2004", "date": "2026-10", "revenue": 900, "yoy": 3.0, "mom": 0.0, "cum_yoy": 4.0, "industry": "金融保險業", "src": U},
    {"code": "2005", "date": "2026-10", "revenue": 500, "yoy": 50.0, "mom": 8.0, "cum_yoy": 60.0, "industry": "半導體業", "src": U},
    {"code": "2006", "date": "2026-10", "revenue": 700, "yoy": 45.0, "mom": 6.0, "cum_yoy": 52.0, "industry": "半導體業", "src": U},
])
st.upsert("per", [
    {"code": "2001", "date": taiex_seq[-1]["date"], "pe": 16.5, "pb": 2.8, "yield": 3.5, "src": U},
    {"code": "2002", "date": taiex_seq[-1]["date"], "pe": 18.0, "pb": 2.0, "yield": 2.5, "src": U},
    {"code": "2003", "date": taiex_seq[-1]["date"], "pe": None, "pb": 0.6, "yield": 0.0, "src": U},
    {"code": "2004", "date": taiex_seq[-1]["date"], "pe": 12.0, "pb": 1.2, "yield": 5.0, "src": U},
    {"code": "2005", "date": taiex_seq[-1]["date"], "pe": 22.0, "pb": 3.0, "yield": 2.0, "src": U},
    {"code": "2006", "date": taiex_seq[-1]["date"], "pe": 24.0, "pb": 4.0, "yield": 1.5, "src": U},
])

px_rows = []
adj_rows = []
# 填入 4 次經典股災歷史價格
for idx, ev in enumerate(cr.CLASSIC_EVENTS):
    # 2001 上游龍頭甲：4 次全部大漲（含第 1 次靠除權息還原拉高到 +98%）
    px_rows += [
        {"code": "2001", "date": ev["peak"], "close": 100.0, "src": U},
        {"code": "2001", "date": ev["trough"], "close": 50.0, "src": U},
        {"code": "2001", "date": ev["m3"], "close": 65.0, "src": U},
        {"code": "2001", "date": ev["m6"], "close": 80.0, "src": U},
        {"code": "2001", "date": ev["y1"], "close": 90.0 if idx == 0 else (85.0 + idx * 5.0), "src": U},
    ]
    if idx == 0:
        adj_rows.append({"code": "2001", "date": "2009-07-15", "kind": "ex", "pre_close": 55.0, "ref_price": 50.0, "factor": 1.10, "src": U})

    # 2002 單次暴衝乙：只有第 1 次 +400%，其他 3 次只有 +5%
    px_rows += [
        {"code": "2002", "date": ev["peak"], "close": 100.0, "src": U},
        {"code": "2002", "date": ev["trough"], "close": 50.0, "src": U},
        {"code": "2002", "date": ev["y1"], "close": 250.0 if idx == 0 else 52.5, "src": U},
    ]

    # 2003 低價地雷丙：歷史也大漲，但本次是 8 元低價股且近一年大跌
    px_rows += [
        {"code": "2003", "date": ev["peak"], "close": 40.0, "src": U},
        {"code": "2003", "date": ev["trough"], "close": 20.0, "src": U},
        {"code": "2003", "date": ev["y1"], "close": 35.0, "src": U},
    ]

    # 2004 抗跌防禦丁：每次崩盤 1 年後只漲 +10%
    px_rows += [
        {"code": "2004", "date": ev["peak"], "close": 30.0, "src": U},
        {"code": "2004", "date": ev["trough"], "close": 25.0, "src": U},
        {"code": "2004", "date": ev["y1"], "close": 27.5, "src": U},
    ]

# 填入本次波段收盤（d1y, peak, d3m, d1m, last）
peak_d = ms_out["peak_date"]
last_d = ms_out["last_date"]
d1m_d = ms_out["d1m_date"]
d3m_d = ms_out["d3m_date"]
d1y_d = ms_out["d1y_date"]
recent_map = {
    "2001": (100.0, 200.0, 180.0, 170.0, 130.0),  # 自高點 -35%（深於大盤 -19%），近 1 年 +30%
    "2002": (100.0, 150.0, 140.0, 130.0, 100.0),  # 自高點 -33.3%
    "2003": (20.0, 15.0, 12.0, 10.0, 8.0),        # 低價 8 元且近 1 年 -60%（真殺地雷）
    "2004": (30.0, 32.0, 31.5, 31.0, 30.5),       # 抗跌僅 -4.7%
    "2005": (80.0, 140.0, 130.0, 120.0, 95.0),    # 新股無 2008~2018 歷史
    "2006": (90.0, 150.0, 135.0, 125.0, 100.0),   # 2012 後新掛牌（含 2020/2022 現代股災）
}
for code, (p_1y, p_pk, p_3m, p_1m, p_last) in recent_map.items():
    for d_iso, val in ((d1y_d, p_1y), (peak_d, p_pk), (d3m_d, p_3m), (d1m_d, p_1m), (last_d, p_last)):
        px_rows.append({"code": code, "date": d_iso, "close": val, "src": U})

# 填入 2006 現代股災（2020/2022）歷史價格
for ev in cr.ALL_EVENTS:
    if ev["id"] in ("2020_covid", "2022_rates"):
        px_rows += [
            {"code": "2006", "date": ev["peak"], "close": 100.0, "src": U},
            {"code": "2006", "date": ev["trough"], "close": 50.0, "src": U},
            {"code": "2006", "date": ev["m3"], "close": 70.0, "src": U},
            {"code": "2006", "date": ev["m6"], "close": 85.0, "src": U},
            {"code": "2006", "date": ev["y1"], "close": 95.0, "src": U},
        ]

st.upsert("crash_prices", px_rows)
st.upsert("crash_adj", adj_rows)

rep_all = cr.compute_crash_ranking(st, event_set="classic4")
by_c = {r["code"]: r for r in rep_all["rows"]}
check("全市場排序：2002 平均最高（103.75%）排第一，但被標記 single_spike_skew=True",
      rep_all["rows"][0]["code"] == "2002" and by_c["2002"]["single_spike_skew"] is True
      and by_c["2002"]["checks"]["cond2_hist"] is False)
check("除權息還原驗證：2001 在 2008 年含 ×1.10 除權息後為 +98.0%",
      by_c["2001"]["events"][0]["r1y"] == 98.0 and by_c["2001"]["big_hits"] == 4)
check("林區三條件嚴格過濾（--strict）：只選出 2001 上游龍頭甲，排除單次扭曲(2002)、低價地雷(2003)、防禦股(2004)、樣本不足(2005)",
      [r["code"] for r in cr.compute_crash_ranking(st, event_set="classic4", strict=True)["rows"]] == ["2001"])
check("低價真殺地雷防護：2003 標記為『留意基本面惡化』且附原因",
      by_c["2003"]["zombie_warning"] is True and by_c["2003"]["status"] == "留意基本面惡化")
check("新掛牌樣本不足標記：2005 標記為『歷史樣本不足』",
      by_c["2005"]["valid_events"] == 0 and by_c["2005"]["status"] == "歷史樣本不足")

# 單股報告與 Markdown / HTML 輸出＋合規掃描
single = cr.stock_crash_report("2001", st)
check("單股崩盤統計報告（PublicClient 介面）：含 classic4/all6 摘要與逐次明細",
      single["stock_code"] == "2001" and single["classic4_summary"]["big_hits"] == 4
      and len(single["events"]) == 6)

md = cr.format_markdown(rep_all)
with tempfile.TemporaryDirectory() as tmp:
    hp = cr.build_crash_html(st, out_path=Path(tmp) / "crash.html")
    html_txt = hp.read_text(encoding="utf-8")
    check("互動 HTML 產出：已內嵌 classic4/all6 完整資料包與分齡雙軌 emerging_growth_rows",
          "/*__DATA__*/null" not in html_txt and '"classic4"' in html_txt and '"all6"' in html_txt
          and "上游龍頭甲" in html_txt and '"emerging_growth_rows"' in html_txt and "2006" in html_txt)

    # 行動端 WebKit CSS 底線靜態檢查（crash / dashboard / regime）
    for tpl_name in ("crash_dashboard.html", "dashboard.html", "regime_dashboard.html"):
        tpl_s = (Path(__file__).resolve().parent / "holdings" / tpl_name).read_text(encoding="utf-8")
        no_vh = ("100vh" not in tpl_s and "72vh" not in tpl_s)
        no_bg_fix = ("background-attachment:fixed" not in tpl_s.replace(" ", ""))
        has_dvh = ("100dvh" in tpl_s)
        has_touch = ("overscroll-behavior:contain" in tpl_s.replace(" ", "") and "touch-action:pan-y" in tpl_s.replace(" ", ""))
        has_16px = ("font-size:16px" in tpl_s.replace(" ", ""))
        check(f"{tpl_name} 行動端 WebKit CSS 底線（禁 100vh/72vh/bg-fixed，含 100dvh/捲動屬性/16px）",
              no_vh and no_bg_fix and has_dvh and has_touch and has_16px,
              f"vh={no_vh}, dvh={has_dvh}, touch={has_touch}, 16px={has_16px}")

    # 合規與純文字紅線檢查（零買賣禁語、零 LaTeX）
    combined_txt = md + "\n" + json.dumps(single, ensure_ascii=False)
    hit_ban = [w for w in db_mod.BANNED_PHRASES if w in combined_txt]
    check("合規紅線：崩盤報告零買賣推介禁語、零 LaTeX 語法",
          not hit_ban and "$$" not in combined_txt and "\\frac" not in combined_txt,
          f"hit_ban={hit_ban}")

# CLI argparse 語法檢查（防 Python 3.14 help 字串 % 未跳脫）
help_ok = False
try:
    cr.main(["--help"])
except SystemExit as e:
    help_ok = (e.code == 0)
check("CLI --help 解析正常（無未跳脫 % 格式錯誤）", help_ok)

print(f"\n{passed}/{passed + fails} PASS")
if fails:
    sys.exit(1)
