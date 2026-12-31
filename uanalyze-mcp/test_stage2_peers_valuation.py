"""UAnalyze 5.0 Stage 2 離線單元測試：台股 16 條細分供應鏈同業 PK × 循環高峰警訊 × 互動反推 DCF 沙盒 × 兩業務分段估值。

100% 離線假資料、零外網請求、驗證核心運算與合規紅線（零買賣禁語、零 LaTeX）。
用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 test_stage2_peers_valuation.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from holdings import debate as db_mod  # noqa: E402
from holdings import fundamentals as fnd  # noqa: E402
from holdings import peers as pr  # noqa: E402
from holdings import valuation as val  # noqa: E402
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


# ── 1. 建置離線測試資料庫（水冷三雄 + 記憶體循環高峰股 + 兩檔圖譜外冷門股） ──

st = Store(":memory:")
st.upsert("names", [
    {"code": "3017", "market": "sii", "name": "奇鋐"},
    {"code": "3324", "market": "otc", "name": "雙鴻"},
    {"code": "3653", "market": "sii", "name": "健策"},
    {"code": "3006", "market": "sii", "name": "晶豪科"},
    {"code": "9801", "market": "sii", "name": "冷門機電甲"},
    {"code": "9802", "market": "sii", "name": "冷門機電乙"},
    {"code": "9803", "market": "sii", "name": "冷門機電丙"},
])


def seed_fin(code: str, mkt: str, q2_rev: float, q3_25_rev: float, q3_26_rev: float, gm26: float, om26: float, ta: float, eq: float, eps_q: float):
    """快速寫入 6 季資料並自動差分。"""
    g25, o25 = q3_25_rev * (gm26 - 0.02), q3_25_rev * (om26 - 0.02)
    g26, o26 = q3_26_rev * gm26, q3_26_rev * om26
    ni26 = o26 * 0.8
    rows = [
        ("2025Q2", q2_rev, q2_rev * 0.25, q2_rev * 0.12, q2_rev * 0.13, 0, q2_rev * 0.13, q2_rev * 0.10, eps_q * 1.6),
        ("2025Q3", q2_rev + q3_25_rev, q2_rev * 0.25 + g25, q2_rev * 0.12 + (g25 - o25), q2_rev * 0.13 + o25, 0, q2_rev * 0.13 + o25, q2_rev * 0.10 + o25 * 0.8, eps_q * 2.4),
        ("2025Q4", q2_rev + q3_25_rev * 2, q2_rev * 0.25 + g25 * 2, q2_rev * 0.12 + (g25 - o25) * 2, q2_rev * 0.13 + o25 * 2, 0, q2_rev * 0.13 + o25 * 2, q2_rev * 0.10 + o25 * 1.6, eps_q * 3.2),
        ("2026Q1", q3_26_rev * 0.9, g26 * 0.9, (g26 - o26) * 0.9, o26 * 0.9, 0, o26 * 0.9, ni26 * 0.9, eps_q * 0.9),
        ("2026Q2", q3_26_rev * 1.85, g26 * 1.85, (g26 - o26) * 1.85, o26 * 1.85, 0, o26 * 1.85, ni26 * 1.85, eps_q * 1.85),
        ("2026Q3", q3_26_rev * 2.85, g26 * 2.85, (g26 - o26) * 2.85, o26 * 2.85, 0, o26 * 2.85, ni26 * 2.85, eps_q * 2.85),
    ]
    batch = []
    for q, rev, gross, opex, opi, nop, pre, ni, eps in rows:
        batch.append({
            "code": code, "date": q, "market": mkt, "sector_type": "general",
            "revenue_ytd": rev, "cogs_ytd": rev - gross, "gross_ytd": gross, "opex_ytd": opex,
            "op_inc_ytd": opi, "non_op_ytd": nop, "pretax_ytd": pre, "net_parent_ytd": ni, "eps_ytd": eps,
            "current_assets": ta * 0.6, "non_current_assets": ta * 0.4, "total_assets": ta,
            "current_liab": ta * 0.3, "non_current_liab": ta * 0.15, "total_liab": ta * 0.45,
            "share_capital": eq * 0.2, "equity_parent": eq, "equity_total": eq, "nav_per_share": 100.0, "src": "test",
        })
    st.upsert("fin_market", batch)


# 3017 奇鋐：規模龍頭，份額從 55% 擴張
seed_fin("3017", "sii", 30000, 18000, 28000, 0.28, 0.17, 90000, 45000, 12.0)
# 3324 雙鴻：二線高彈性，快速擴張但毛利略低於 3653
seed_fin("3324", "otc", 12000, 6000, 12000, 0.26, 0.14, 38000, 16000, 11.0)
# 3653 健策：上游均熱片高毛利霸主（毛利 42%、資產週轉高）
seed_fin("3653", "sii", 8000, 4000, 6000, 0.42, 0.30, 22000, 15000, 10.0)
# 3006 晶豪科：記憶體循環高峰（ROE 極高、PE 僅 3.2 倍 → 必須觸發 cyclical_peak_warning！）
seed_fin("3006", "sii", 6000, 3000, 8000, 0.55, 0.45, 25000, 14000, 15.0)
# 冷門機電三家（圖譜外，驗證自動規模配對同業）
seed_fin("9801", "sii", 2000, 1000, 1200, 0.22, 0.10, 6000, 3500, 2.0)
seed_fin("9802", "sii", 2100, 1050, 1250, 0.24, 0.12, 6200, 3600, 2.2)
seed_fin("9803", "sii", 1900, 950, 1100, 0.20, 0.08, 5800, 3400, 1.8)
fnd.recompute_standalone_quarters(st)

st.upsert("revenue", [
    {"code": "3017", "date": "2026-10", "revenue": 10000, "yoy": 55.0, "mom": 5.0, "cum_yoy": 52.0, "industry": "電腦及週邊設備業", "src": "test"},
    {"code": "3324", "date": "2026-10", "revenue": 4200, "yoy": 85.0, "mom": 8.0, "cum_yoy": 70.0, "industry": "其他電子業", "src": "test"},
    {"code": "3653", "date": "2026-10", "revenue": 2200, "yoy": 48.0, "mom": 3.0, "cum_yoy": 45.0, "industry": "電子零組件業", "src": "test"},
    {"code": "3006", "date": "2026-10", "revenue": 2800, "yoy": 180.0, "mom": 12.0, "cum_yoy": 150.0, "industry": "半導體業", "src": "test"},
    {"code": "9801", "date": "2026-10", "revenue": 410, "yoy": 18.0, "mom": 2.0, "cum_yoy": 15.0, "industry": "電機機械", "src": "test"},
    {"code": "9802", "date": "2026-10", "revenue": 430, "yoy": 22.0, "mom": 3.0, "cum_yoy": 19.0, "industry": "電機機械", "src": "test"},
    {"code": "9803", "date": "2026-10", "revenue": 380, "yoy": 10.0, "mom": 1.0, "cum_yoy": 8.0, "industry": "電機機械", "src": "test"},
    # 補 4 家電機機械讓 Base-Rate 樣本 >= 5
    {"code": "9804", "date": "2026-10", "revenue": 300, "yoy": 5.0, "mom": 0.0, "cum_yoy": 4.0, "industry": "電機機械", "src": "test"},
    {"code": "9805", "date": "2026-10", "revenue": 300, "yoy": 12.0, "mom": 0.0, "cum_yoy": 10.0, "industry": "電機機械", "src": "test"},
])
st.upsert("per", [
    {"code": "3017", "date": "2026-11-23", "pe": 20.0, "pb": 7.5, "yield": 1.5, "src": "test"},
    {"code": "3324", "date": "2026-11-23", "pe": 17.5, "pb": 4.9, "yield": 1.5, "src": "test"},
    {"code": "3653", "date": "2026-11-23", "pe": 28.0, "pb": 9.0, "yield": 1.0, "src": "test"},
    {"code": "3006", "date": "2026-11-23", "pe": 3.2, "pb": 2.1, "yield": 4.0, "src": "test"},
    {"code": "9801", "date": "2026-11-23", "pe": 15.0, "pb": 1.8, "yield": 3.5, "src": "test"},
    {"code": "9802", "date": "2026-11-23", "pe": 16.0, "pb": 2.0, "yield": 3.2, "src": "test"},
    {"code": "9803", "date": "2026-11-23", "pe": 14.0, "pb": 1.5, "yield": 4.0, "src": "test"},
])
st.upsert("market_quotes", [
    {"code": "3017", "date": "2026-11-23", "market": "sii", "close": 860.0, "volume": 8000, "src": "test"},
    {"code": "3324", "date": "2026-11-23", "market": "otc", "close": 700.0, "volume": 4000, "src": "test"},
    {"code": "3653", "date": "2026-11-23", "market": "sii", "close": 1000.0, "volume": 1500, "src": "test"},
    {"code": "3006", "date": "2026-11-23", "market": "sii", "close": 170.0, "volume": 5000, "src": "test"},
    {"code": "9801", "date": "2026-11-23", "market": "sii", "close": 110.0, "volume": 500, "src": "test"},
])


# ── 2. 細分供應鏈圖譜與同業並排 PK 測試 ─────────────────────────────────────

chains = pr.list_supply_chains()
check("細分供應鏈圖譜涵蓋 16 條核心台股產業鏈", len(chains) == 16, f"count={len(chains)}")

ch_cool = pr.resolve_supply_chain("水冷")
ch_3324 = pr.resolve_supply_chain("3324")
check("題材關鍵字「水冷」與代號 3324 皆精準命中 liquid_cooling 供應鏈",
      ch_cool is not None and ch_3324 is not None and ch_cool["id"] == "liquid_cooling" and ch_3324["id"] == "liquid_cooling")

pk_cool = pr.compare_peers(st, query="水冷")
pk_codes = [r["code"] for r in pk_cool["rows"]]
check("水冷同業 PK 跨官方產業自動抓齊 3017/3324/3653（解決證交所粗分類割裂）",
      pk_cool["ok"] is True and set(pk_codes) == {"3017", "3324", "3653"}, str(pk_codes))

r_3324 = next(r for r in pk_cool["rows"] if r["code"] == "3324")
r_3653 = next(r for r in pk_cool["rows"] if r["code"] == "3653")
check("池內相對營收市占率消長（Share Shift）：高成長 3324 份額擴張、3653 份額收斂",
      r_3324["share_delta_pp"] is not None and r_3324["share_delta_pp"] > 0
      and r_3653["share_delta_pp"] is not None and r_3653["share_delta_pp"] < 0,
      f"3324={r_3324['share_delta_pp']}, 3653={r_3653['share_delta_pp']}")

check("水冷供應鏈自動帶出銅價 +20% 毛利率壓力測試且毛利越高衝擊越小",
      r_3653["commodity_stress_20pct"] is not None
      and r_3324["commodity_stress_20pct"] is not None
      and abs(r_3653["commodity_stress_20pct"]["gm_impact_pp"]) < abs(r_3324["commodity_stress_20pct"]["gm_impact_pp"]),
      f"3653={r_3653['commodity_stress_20pct']['gm_impact_pp']}, 3324={r_3324['commodity_stress_20pct']['gm_impact_pp']}")

# 圖譜外冷門股：自動從同官方產業取相近營收規模對手
pk_cold = pr.compare_peers(st, query="9801", max_peers=3)
check("圖譜外冷門股 9801 自動以同官方產業相近規模配對 9802/9803",
      pk_cold["ok"] is True and pk_cold["match_mode"] == "industry_size_matched"
      and pk_cold["rows"][0]["code"] == "9801" and len(pk_cold["rows"]) == 3)

# 自訂代號 PK
pk_custom = pr.compare_peers(st, codes=["3017", "3006"])
check("自訂跨賽道 PK 同時呈現水冷龍頭與記憶體循環低 PE 高峰警訊",
      pk_custom["ok"] is True and any(r["code"] == "3006" and r["cyclical_peak_warning"] for r in pk_custom["rows"]))


# ── 3. 景氣循環高峰低 PE 警訊與選股過濾測試 ──────────────────────────────────

sc_all = fnd.screen_market_fundamentals(st, strategy="roic_moat", exclude_cyclical_peak=False)
sc_no_cyc = fnd.screen_market_fundamentals(st, strategy="roic_moat")
check("roic_moat 在關閉循環排除時偵測 3006 循環高峰低 PE 警訊，預設即精準排除",
      any(r["code"] == "3006" and r["cyclical_peak_warning"] for r in sc_all["rows"])
      and not any(r["code"] == "3006" for r in sc_no_cyc["rows"]))

sc_theme = fnd.screen_market_fundamentals(st, strategy="custom", theme="水冷", min_cum_yoy=40.0)
check("screen_market_fundamentals(theme='水冷') 精準鎖定水冷細分供應鏈成員",
      set(r["code"] for r in sc_theme["rows"]) == {"3017", "3324", "3653"})


# ── 4. 互動式驅動因子反推 DCF 沙盒與兩業務分段估值測試 ────────────────────────

sb_base = val.what_if_dcf(st, code="3324", rev_cagr_pct=15.0, delta_gm_pp=0.0, wacc_pct=10.0)
sb_up = val.what_if_dcf(st, code="3324", rev_cagr_pct=15.0, delta_gm_pp=3.0, delta_opex_pp=-1.0, wacc_pct=10.0)
check("DCF 驅動因子沙盒：毛利率 +3 點＋費用率 -1 點顯著推升基準 EPS 與估值、壓低隱含成長門檻",
      sb_base["ok"] and sb_up["ok"]
      and sb_up["inputs"]["adjusted_eps"] > sb_base["inputs"]["base_eps"]
      and sb_up["simulation"]["simulated_value"] > sb_base["simulation"]["simulated_value"]
      and sb_up["reverse_dcf"]["implied_g1_after_margin_pct"] < sb_up["reverse_dcf"]["implied_g1_base_pct"],
      f"base_val={sb_base['simulation']['simulated_value']}, up_val={sb_up['simulation']['simulated_value']}")

sb_center = val.what_if_dcf(st, code="3324", rev_cagr_pct=13.7, wacc_pct=2.1, gt_pct=2.0)
matrix = sb_center["sensitivity_matrix"]
check("非整數成長率與窄折現差仍以基準情境為中心",
      matrix["growth_axis_pct"][2] == 13.7 and matrix["rows"][2]["wacc_pct"] == 2.1
      and matrix["rows"][2]["cells"][2]["val"] == sb_center["simulation"]["simulated_value"]
      and all(row["wacc_pct"] > 2 for row in matrix["rows"]))
sb_cold = val.what_if_dcf(st, code="9801", rev_cagr_pct=15.0, wacc_pct=10.0)
check("DCF 沙盒對電機機械（5 家樣本）產出同業歷史基準率（Base-Rate）與 5×5 敏感度矩陣",
      sb_cold["ok"] and sb_cold["reverse_dcf"]["industry_base_rate"]["available"] is True
      and len(sb_cold["sensitivity_matrix"]["rows"]) == 5)

sb_cyc = val.what_if_dcf(st, code="3006", rev_cagr_pct=10.0, wacc_pct=10.0)
check("DCF 沙盒對循環股 3006 自動觸發循環高點 EPS 警示",
      sb_cyc["ok"] and any("景氣循環股警訊" in w for w in sb_cyc["warnings"]))

seg = val.two_segment_valuation(
    name="雙業務水冷重估測試", current_price=700.0,
    legacy_eps=15.0, legacy_pe=12.0,
    new_biz_eps=20.0, new_biz_growth_5y_pct=25.0, wacc_pct=10.0, g2_pct=5.0,
    current_market_share_pct=12.0, tam_ceiling_share_pct=40.0, historical_blended_pe=14.0,
)
check("兩業務分段估值（SOTP）正確算出重估幅度並判讀早期滲透期（12%/40%=30%）",
      seg["ok"] and seg["sotp_total_value"] > seg["historical_pe_comparison"]["historical_value"]
      and seg["tam_saturation"]["saturation_pct"] == 30.0
      and "早期滲透" in seg["tam_saturation"]["stage"],
      f"sotp={seg['sotp_total_value']}, hist={seg['historical_pe_comparison']['historical_value']}")

seg_sat = val.two_segment_valuation(
    name="飽和連鎖店測試", legacy_eps=8.0, legacy_pe=15.0, new_biz_eps=2.0, new_biz_pe=20.0,
    current_market_share_pct=80.0, tam_ceiling_share_pct=100.0,
)
check("TAM 飽和度 >= 75% 正確亮起高度飽和警訊",
      seg_sat["ok"] and "高度飽和警訊" in seg_sat["tam_saturation"]["stage"])


# ── 5. 合規與純文字紅線檢查（零買賣禁語、零 LaTeX） ───────────────────────────

all_md = "\n".join([
    pr.format_peer_pk_markdown(pk_cool),
    val.format_sandbox_markdown(sb_up),
    val.format_segment_markdown(seg),
    fnd.format_fundamental_screen_markdown(sc_all),
])
bad_hits = [w for w in db_mod.BANNED_PHRASES if w in all_md]
check("Stage 2 全部報告合規紅線：零買賣推介禁語、零 LaTeX 語法、含免責聲明",
      not bad_hits and "$" not in all_md and "\\frac" not in all_md and "免責聲明" in all_md,
      f"bad={bad_hits}")

# CLI --help 防呆（驗證 Python 3.14 argparse 無未跳脫 % 錯誤）
for mod_name, mod in [("peers", pr), ("valuation", val), ("fundamentals", fnd)]:
    try:
        mod.main(["--help"])
        ok_help = False
    except SystemExit as ex:
        ok_help = (ex.code == 0)
    check(f"CLI {mod_name} --help 解析正常", ok_help)

print(f"\nStage 2 離線測試完成：{passed} passed, {fails} failed")
sys.exit(1 if fails else 0)
