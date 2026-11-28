"""UAnalyze 5.0 Stage 1 離線單元測試：去持股解耦 × 全市場 MOPS 季報彙總 × 單季差分 × 會計排雷 × 多策略選股。

100% 離線假資料、零外網請求、驗證全流程與合規紅線（零 LaTeX、零買賣禁語）。
用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 test_fundamentals_stage1.py
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import public_data as pub  # noqa: E402
from holdings import card as cd  # noqa: E402
from holdings import debate as db_mod  # noqa: E402
from holdings import fundamentals as fnd  # noqa: E402
from holdings import portfolio as pf  # noqa: E402
from holdings import router as rtr  # noqa: E402
from holdings import update as upd  # noqa: E402
from holdings.store import Store  # noqa: E402

passed = 0
fails = 0


def check(name: str, cond: bool, detail: str = ""):
    global passed, fails
    if cond:
        passed += 1
        print("PASS", name, detail)
    else:
        fails += 1
        print("FAIL", name, detail)


# ── 1. MOPS 全市場損益表（t163sb04）與資產負債表（t163sb05）多業別解析 ──────

MOCK_IS_HTML = """
<html><body>
<table>
  <tr><th>公司代號</th><th>公司名稱</th><th>利息淨收益</th><th>利息以外淨損益</th><th>營業費用</th><th>繼續營業單位稅前淨利（淨損）</th><th>淨利（損）歸屬於母公司業主</th><th>基本每股盈餘（元）</th></tr>
  <tr><td>2801</td><td>彰銀</td><td>20,000</td><td>15,000</td><td>16,000</td><td>19,000</td><td>16,000</td><td>1.45</td></tr>
</table>
<table>
  <tr><th>公司代號</th><th>公司名稱</th><th>營業收入</th><th>營業成本</th><th>營業毛利（毛損）</th><th>營業毛利（毛損）淨額</th><th>營業費用</th><th>營業利益（損失）</th><th>營業外收入及支出</th><th>稅前淨利（淨損）</th><th>淨利（淨損）歸屬於母公司業主</th><th>基本每股盈餘（元）</th></tr>
  <tr><td>2330</td><td>台積電</td><td>3,000,000</td><td>1,200,000</td><td>1,800,000</td><td>1,800,000</td><td>300,000</td><td>1,500,000</td><td>50,000</td><td>1,550,000</td><td>1,300,000</td><td>50.10</td></tr>
  <tr><td>9901</td><td>假低本益</td><td>100,000</td><td>80,000</td><td>20,000</td><td>20,000</td><td>19,000</td><td>1,000</td><td>9,000</td><td>10,000</td><td>8,000</td><td>4.00</td></tr>
</table>
<table>
  <tr><th>公司代號</th><th>公司名稱</th><th>收入</th><th>支出</th><th>繼續營業單位稅前淨利（淨損）</th><th>淨利（淨損）歸屬於母公司業主</th><th>基本每股盈餘（元）</th></tr>
  <tr><td>1409</td><td>新纖</td><td>50,000</td><td>45,000</td><td>5,000</td><td>4,200</td><td>2.60</td></tr>
</table>
</body></html>
"""

MOCK_BS_HTML = """
<html><body>
<table>
  <tr><th>公司代號</th><th>公司名稱</th><th>流動資產</th><th>非流動資產</th><th>資產總計</th><th>流動負債</th><th>非流動負債</th><th>負債總計</th><th>股本</th><th>歸屬於母公司業主之權益合計</th><th>權益總計</th><th>每股參考淨值</th></tr>
  <tr><td>2330</td><td>台積電</td><td>4,000,000</td><td>6,000,000</td><td>10,000,000</td><td>1,500,000</td><td>1,500,000</td><td>3,000,000</td><td>259,300</td><td>6,900,000</td><td>7,000,000</td><td>266.10</td></tr>
  <tr><td>9901</td><td>假低本益</td><td>50,000</td><td>50,000</td><td>100,000</td><td>40,000</td><td>20,000</td><td>60,000</td><td>20,000</td><td>40,000</td><td>40,000</td><td>20.00</td></tr>
</table>
<table>
  <tr><th>公司代號</th><th>公司名稱</th><th>資產總額</th><th>負債總額</th><th>股本</th><th>歸屬於母公司業主之權益</th><th>權益總額</th><th>每股參考淨值</th></tr>
  <tr><td>2801</td><td>彰銀</td><td>3,000,000</td><td>2,800,000</td><td>110,000</td><td>200,000</td><td>200,000</td><td>18.18</td></tr>
</table>
</body></html>
"""

is_parsed = pub.parse_mops_income_summary(MOCK_IS_HTML)
bs_parsed = pub.parse_mops_balance_summary(MOCK_BS_HTML)

check("MOPS t163sb04 多業別解析：涵蓋銀行/一般業/異業",
      set(is_parsed.keys()) == {"2801", "2330", "9901", "1409"}
      and is_parsed["2801"]["sector_type"] == "bank"
      and is_parsed["2801"]["revenue_ytd"] == 35000.0
      and is_parsed["2330"]["sector_type"] == "general"
      and is_parsed["2330"]["op_inc_ytd"] == 1500000.0
      and is_parsed["1409"]["sector_type"] == "other")

check("MOPS t163sb05 多業別解析：一般業與金融業別名相容",
      bs_parsed["2330"]["current_assets"] == 4000000.0
      and bs_parsed["2330"]["equity_parent"] == 6900000.0
      and bs_parsed["2801"]["total_assets"] == 3000000.0
      and bs_parsed["2801"]["equity_parent"] == 200000.0)


# ── 2. 季度推算與同年度累計 → 真實單季差分還原 ──────────────────────────────

check("最新可用季度推算：11/24 → 2026Q3，5/10 → 2025Q4，5/20 → 2026Q1",
      fnd.latest_available_quarter(dt.date(2026, 11, 24)) == (2026, 3)
      and fnd.latest_available_quarter(dt.date(2026, 5, 10)) == (2025, 4)
      and fnd.latest_available_quarter(dt.date(2026, 5, 20)) == (2026, 1))

qs_6 = fnd.recent_quarters(dt.date(2026, 11, 24), n=5, include_diff_anchor=True)
check("recent_quarters(n=5) 自動前補 2025Q2 當作 2025Q3 差分錨點",
      qs_6[0] == (2025, 2) and qs_6[-1] == (2026, 3) and len(qs_6) == 6, str(qs_6))

# 建立記憶體資料庫並灌入 3 檔對照公司（6 季財報 + 14 個月營收）
st = Store(":memory:")
st.upsert("names", [
    {"code": "2330", "market": "sii", "name": "台積電"},
    {"code": "3324", "market": "otc", "name": "雙鴻"},
    {"code": "9901", "market": "sii", "name": "業外灌水股"},
    {"code": "9902", "market": "sii", "name": "體質轉機股"},
])


def _seed_stock_quarters(code: str, mkt: str, q_data: list[tuple]):
    """q_data: [(date, rev_ytd, gross_ytd, opex_ytd, op_inc_ytd, non_op_ytd, pretax_ytd, ni_ytd, eps_ytd, ca, ta, cl, ncl, tl, cap, eq)]"""
    rows = []
    for (q, rev, gross, opex, opi, nop, pre, ni, eps, ca, ta, cl, ncl, tl, cap, eq) in q_data:
        rows.append({
            "code": code, "date": q, "market": mkt, "sector_type": "general",
            "revenue_ytd": rev, "cogs_ytd": rev - gross, "gross_ytd": gross, "opex_ytd": opex,
            "op_inc_ytd": opi, "non_op_ytd": nop, "pretax_ytd": pre, "net_parent_ytd": ni, "eps_ytd": eps,
            "current_assets": ca, "non_current_assets": ta - ca, "total_assets": ta,
            "current_liab": cl, "non_current_liab": ncl, "total_liab": tl,
            "share_capital": cap, "equity_parent": eq, "equity_total": eq, "nav_per_share": round(eq / cap * 10, 2),
            "src": "test",
        })
    st.upsert("fin_market", rows)


# 2330：三率三升＋費用率稀釋（飛輪）＋高 ROIC＋高純度
_seed_stock_quarters("2330", "sii", [
    ("2025Q2", 2000, 1000, 300, 700, 20, 720, 580, 20.0, 3500, 8000, 1800, 1500, 3300, 250, 4700),
    ("2025Q3", 3000, 1500, 450, 1050, 30, 1080, 870, 30.0, 3600, 8200, 1800, 1500, 3300, 250, 4900),  # 單季 rev=1000, gm=50%, opex=15%, om=35%, nm=29%
    ("2025Q4", 4100, 2080, 600, 1480, 40, 1520, 1220, 42.0, 3800, 8400, 1750, 1450, 3200, 250, 5200), # 單季 rev=1100
    ("2026Q1", 1200, 648, 168, 480, 15, 495, 400, 13.8, 4000, 8600, 1700, 1400, 3100, 250, 5500),
    ("2026Q2", 2500, 1375, 340, 1035, 30, 1065, 860, 29.6, 4200, 8800, 1650, 1350, 3000, 250, 5800),
    ("2026Q3", 4000, 2245, 520, 1725, 45, 1770, 1430, 49.2, 4500, 9000, 1600, 1300, 2900, 250, 6100), # 單季 rev=1500(+50%), gm=58%(+8pt), opex=12%(-3pt稀釋!), om=46%(+11pt), nm=38%
])

# 9901：表面低 PE 但 90% 靠業外賣地灌水（必須被 non_op_trap 抓出！）
_seed_stock_quarters("9901", "sii", [
    ("2025Q2", 200, 40, 36, 4, 0, 4, 3, 0.3, 300, 1000, 250, 300, 550, 100, 450),
    ("2025Q3", 300, 60, 54, 6, 0, 6, 5, 0.5, 300, 1000, 260, 300, 560, 100, 440),
    ("2025Q4", 400, 80, 72, 8, 2, 10, 8, 0.8, 300, 1000, 260, 300, 560, 100, 440),
    ("2026Q1", 100, 22, 19, 3, 50, 53, 45, 4.5, 320, 1050, 270, 300, 570, 100, 480),
    ("2026Q2", 200, 45, 38, 7, 100, 107, 90, 9.0, 340, 1100, 280, 300, 580, 100, 520),
    ("2026Q3", 320, 75, 58, 17, 150, 167, 140, 14.0, 350, 1150, 290, 300, 590, 100, 560),
])

# 9902：低 PB + 體質顯著改善（高 F-Score，低負債高流動比）
_seed_stock_quarters("9902", "sii", [
    ("2025Q2", 400, 80, 70, 10, 0, 10, 8, 0.4, 500, 1200, 350, 250, 600, 200, 600),
    ("2025Q3", 600, 120, 105, 15, 0, 15, 12, 0.6, 500, 1200, 350, 250, 600, 200, 600),
    ("2025Q4", 800, 165, 140, 25, 0, 25, 20, 1.0, 520, 1200, 340, 240, 580, 200, 620),
    ("2026Q1", 220, 52, 36, 16, 1, 17, 14, 0.7, 560, 1200, 300, 220, 520, 200, 680),
    ("2026Q2", 450, 110, 72, 38, 2, 40, 32, 1.6, 590, 1200, 280, 200, 480, 200, 720),
    ("2026Q3", 700, 180, 108, 72, 3, 75, 60, 3.0, 620, 1200, 260, 180, 440, 200, 760),
])

# 測試缺前季時不應將 YTD 誤認成單季（3324 只塞 2026Q3 沒有 2026Q2）
_seed_stock_quarters("3324", "otc", [
    ("2026Q3", 2700, 750, 320, 430, -4, 426, 340, 34.5, 2700, 3800, 1500, 700, 2200, 93, 1600),
])

upd_n = fnd.recompute_standalone_quarters(st)
check("同年度單季差分還原執行成功", upd_n > 0, f"updated={upd_n}")

q_2330 = {r["date"]: dict(r) for r in st.series("fin_market", "2330", 10)}
check("2330 2026Q3 單季精準差分：營收 1500、毛利 870、營業利益 690、EPS 19.6",
      q_2330["2026Q3"]["revenue_q"] == 1500.0
      and q_2330["2026Q3"]["gross_q"] == 870.0
      and q_2330["2026Q3"]["op_inc_q"] == 690.0
      and q_2330["2026Q3"]["eps_q"] == 19.6
      and q_2330["2026Q1"]["revenue_q"] == 1200.0)

q_3324 = st.series("fin_market", "3324", 5)[0]
check("缺同年 Q2 時 Q3 單季嚴格留 None（絕不把 YTD 冒充單季）", q_3324["revenue_q"] is None and q_3324["revenue_ytd"] == 2700.0)

# 灌入 14 個月月營收（驗證新高、連增、3M vs 12M、同月季節常模比）
rev_seed = []
base_months = [
    ("2025-09", 400), ("2025-10", 410), ("2025-11", 420), ("2025-12", 430),
    ("2026-01", 440), ("2026-02", 450), ("2026-03", 460), ("2026-04", 470),
    ("2026-05", 480), ("2026-06", 490), ("2026-07", 500), ("2026-08", 520),
    ("2026-09", 560), ("2026-10", 615),
]
for ym, rv in base_months:
    rev_seed.append({"code": "2330", "date": ym, "revenue": rv, "yoy": 50.0, "mom": 9.8, "cum_yoy": 35.0, "industry": "半導體業", "src": "test"})
    rev_seed.append({"code": "9901", "date": ym, "revenue": 100, "yoy": 30.0, "mom": 2.0, "cum_yoy": 20.0, "industry": "建材營造", "src": "test"})
    rev_seed.append({"code": "9902", "date": ym, "revenue": 250, "yoy": 12.0, "mom": 1.0, "cum_yoy": 8.0, "industry": "電機機械", "src": "test"})
st.upsert("revenue", rev_seed)
st.upsert("per", [
    {"code": "2330", "date": "2026-11-23", "pe": 20.0, "pb": 6.5, "yield": 1.8, "src": "test"},
    {"code": "9901", "date": "2026-11-23", "pe": 8.0, "pb": 1.2, "yield": 5.0, "src": "test"},
    {"code": "9902", "date": "2026-11-23", "pe": 14.0, "pb": 1.3, "yield": 4.2, "src": "test"},
])
st.upsert("market_quotes", [
    {"code": "2330", "date": "2026-11-23", "market": "sii", "close": 1200.0, "volume": 30000, "src": "test"},
    {"code": "9901", "date": "2026-11-23", "market": "sii", "close": 112.0, "volume": 2000, "src": "test"},
    {"code": "9902", "date": "2026-11-23", "market": "sii", "close": 45.0, "volume": 1500, "src": "test"},
])
st.upsert("insti", [
    {"code": "2330", "date": "2026-11-23", "foreign_net": 5000, "trust": 1200, "dealer": 300, "total": 6500, "src": "test"},
])

# ── 3. 全市場基本面指標：三率、費用飛輪、業外排雷、杜邦、F-Score、月營收時序 ─

prof_2330 = fnd.compute_stock_fundamental_profile(st, "2330")
fm_2330 = prof_2330["fundamental_metrics"]
rv_2330 = prof_2330["revenue_metrics"]

check("2330 三率三升＋營業費用飛輪 DOL 正確計算",
      fm_2330["three_margins_up_yoy"] is True
      and fm_2330["opex_flywheel_hit"] is True
      and fm_2330["opex_dilution_pp"] == 3.0
      and fm_2330["dol"] is not None and fm_2330["dol"] > 1.5,
      f"opex_dil={fm_2330['opex_dilution_pp']}, dol={fm_2330['dol']}")

check("2330 杜邦三因子、ROIC 近似、本業純度與公開版 7/7 F-Score 正確",
      fm_2330["roe_ttm_pct"] is not None and fm_2330["roe_ttm_pct"] > 20
      and fm_2330["roic_approx_pct"] is not None and fm_2330["roic_approx_pct"] > 20
      and fm_2330["core_purity_pct"] > 90
      and fm_2330["non_op_trap"] is False
      and fm_2330["f_score"] == 7 and fm_2330["f_score_max"] == 7,
      f"roe={fm_2330['roe_ttm_pct']}, roic={fm_2330['roic_approx_pct']}, F={fm_2330['f_score']}/{fm_2330['f_score_max']}")

check("2330 月營收時序：創 14 月新高、連增 14 月、3M>12M、同月常模比 1.50",
      rv_2330["rev_is_new_high"] is True
      and rv_2330["rev_yoy_streak"] == 14
      and rv_2330["rev_3m_vs_12m_pct"] > 10
      and rv_2330["rev_seasonal_ratio"] == 1.5,
      f"3m12m={rv_2330['rev_3m_vs_12m_pct']}, seas={rv_2330['rev_seasonal_ratio']}")

# 幫 2330 加上 fin 表的 OCF，驗證 F-Score 自動升級為 9/9！
st.upsert("fin", [{
    "code": "2330", "date": "2026Q3", "revenue": 1500, "cogs": 630, "net_parent": 570,
    "inventory": 300, "contract_liab": 450, "ocf_ttm": 2000, "capex_ttm": -600, "fcf_ttm": 1400,
    "fcf_period": "2025Q4～2026Q3", "src": "test",
}])
prof_2330_9 = fnd.compute_stock_fundamental_profile(st, "2330")
check("補齊 Stage B OCF 後 F-Score 自動由 7/7 升級為完整 9/9",
      prof_2330_9["fundamental_metrics"]["f_score"] == 9
      and prof_2330_9["fundamental_metrics"]["f_score_max"] == 9)

# 9901 業外灌水排雷驗證
prof_9901 = fnd.compute_stock_fundamental_profile(st, "9901")
check("9901 業外灌水假低 PE 正確觸發 non_op_trap 且本業純度 < 20%",
      prof_9901["fundamental_metrics"]["non_op_trap"] is True
      and prof_9901["fundamental_metrics"]["core_purity_pct"] < 20,
      f"purity={prof_9901['fundamental_metrics']['core_purity_pct']}%")


# ── 4. 全市場策略選股器＋±20% 梯度＋遺珠＋合規紅線 ──────────────────────────

res_3m = fnd.screen_market_fundamentals(st, strategy="three_margins_up")
codes_3m = [r["code"] for r in res_3m["rows"]]
check("三率雙升策略：2330 過關、業外灌水股 9901 被本業純度擋下",
      "2330" in codes_3m and "9901" not in codes_3m, str(codes_3m))

res_fly = fnd.screen_market_fundamentals(st, strategy="opex_flywheel")
fly_codes = [r["code"] for r in res_fly["rows"]]
check("營業費用飛輪策略：命中 2330 與 9902、排除業外灌水 9901 且輸出三檔門檻梯度",
      {"2330", "9902"} <= set(fly_codes) and "9901" not in fly_codes
      and set(res_fly["ladder"].keys()) == {"tight", "standard", "relax"},
      str(fly_codes))

res_f = fnd.screen_market_fundamentals(st, strategy="forensic_turnaround")
check("F-Score 體質防禦策略：低 PB 轉機 9902 過關",
      "9902" in [r["code"] for r in res_f["rows"]], str([r["code"] for r in res_f["rows"]]))

res_excl = fnd.screen_market_fundamentals(st, strategy="custom", max_pe=15.0, exclude_non_op_trap=True)
check("exclude_non_op_trap=True 精準剔除低 PE 業外灌水 9901",
      "9901" not in [r["code"] for r in res_excl["rows"]] and "9902" in [r["code"] for r in res_excl["rows"]])

# 驗證解除預設靜態 PE 上限與外資 20 日硬門檻：高成長股 PE 31.5 倍且外資賣超仍入選，並附 implied_g_pct
st.upsert("per", [{"code": "2330", "date": "2026-11-23", "pe": 31.5, "pb": 6.5, "yield": 1.8, "src": "test"}])
st.upsert("insti", [{"code": "2330", "date": "2026-11-23", "foreign_net": -5000, "trust": 1200, "dealer": 300, "total": -3500, "src": "test"}])
res_moat_hi_pe = fnd.screen_market_fundamentals(st, strategy="roic_moat")
r2330_hi = next((r for r in res_moat_hi_pe["rows"] if r["code"] == "2330"), None)
check("解除預設靜態 PE 與外資硬門檻：PE 31.5 且外資賣超之高 ROIC 龍頭不被誤殺，且自動產出 implied_g_pct",
      r2330_hi is not None and r2330_hi.get("implied_g_pct") is not None)
st.upsert("per", [{"code": "2330", "date": "2026-11-23", "pe": 20.0, "pb": 6.5, "yield": 1.8, "src": "test"}])
st.upsert("insti", [{"code": "2330", "date": "2026-11-23", "foreign_net": 5000, "trust": 1200, "dealer": 300, "total": 6500, "src": "test"}])

md_screen = fnd.format_fundamental_screen_markdown(res_3m)
md_prof = fnd.format_stock_profile_markdown(prof_2330_9)
all_md = md_screen + "\n" + md_prof
bad_hits = [w for w in db_mod.BANNED_PHRASES if w in all_md]
check("報告合規紅線：零買賣禁語、零 LaTeX、含免責聲明",
      not bad_hits and "$" not in all_md and "\\frac" not in all_md and "免責聲明" in md_screen,
      f"bad={bad_hits}")


# ── 5. 整合測試：card.py 與 router.py 自動吃到 fin_market ─────────────────────

c_9901 = cd.build_card("9901", st, ua=None, m=cd.market_metrics(st, "9901"))
check("card.py 免優分析共識即可由 fin_market 補齊 ttm_eps 與本業純度紅燈",
      c_9901.get("ttm_eps") is not None
      and c_9901.get("core_check") is not None
      and c_9901["core_check"]["flag"] is True)
c_md = cd.to_markdown(c_9901, mode="standard")
check("card.py Markdown 正確印出全市場財報體質摘要且無「年」字誤拼",
      "全市場財報體質摘要" in c_md and "TTM 年業外" not in c_md)

uni_rtr, meta_rtr = rtr._load_full_market_universe(st)
check("router.py 全市場寬表自動整合 fin_market（含 gm_yoy_pp、roic_approx_pct、f_score）",
      meta_rtr["fin_market_codes"] == 4
      and any(x["code"] == "2330" and x.get("f_score") == 9 for x in uni_rtr))


# ── 6. 零持股檔解耦測試（無 holdings-*.csv 不報錯） ──────────────────────────

with tempfile.TemporaryDirectory() as tmp:
    tmp_p = Path(tmp)
    check("無持股資料夾：has_holdings_csv() 為 False、load_optional() 回傳空清單不炸例外",
          pf.has_holdings_csv(tmp_p) is False and pf.load_optional(private=tmp_p) == ([], None))

    # 模擬全市場更新（無持股檔）
    class FakeSrc:
        def day(self, kind, mkt, d):
            if kind == "quotes":
                return [{"code": "2330", "name": "台積電", "close": 1200.0, "volume": 10000, "src": "test"}]
            return []
        def esb(self):
            return []
        def revenue(self):
            return [{"code": "2330", "date": "2026-10", "revenue": 615, "yoy": 50, "mom": 9.8, "cum_yoy": 35, "industry": "半導體業", "src": "test"}]
        def tdcc(self, _):
            return []
        def stock_month(self, code, mkt, m0):
            return [{"code": code, "date": "2026-11-23", "open": 1200, "high": 1210, "low": 1190, "close": 1200, "volume": 10000, "src": "test"}]

    st_empty = Store(":memory:")
    res_upd = upd.run(days=2, today=dt.date(2026, 11, 24), store=st_empty, src=FakeSrc(), log=lambda *_: None, market_only=True)
    check("update.run(market_only=True) 零持股檔順利更新全市場底座且不報錯",
          res_upd["market_only"] is True and res_upd["codes"] == 0 and st_empty.latest_date("revenue") == "2026-10")

print(f"\nStage 1 離線測試完成：{passed} passed, {fails} failed")
if __name__ == "__main__":
    sys.exit(1 if fails else 0)
