"""UAnalyze 5.0 Stage 3 離線單元測試：反討好紅藍軍思辨室 × 雙股 PK × 論點時光機 × 免持股統一工作檯。

100% 離線假資料、零外網請求，並涵蓋行動端 WebKit CSS 工程底線靜態檢查與合規禁語守門。
用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 test_stage3_research_workbench.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from holdings import debate as db_mod  # noqa: E402
from holdings import fundamentals as fnd  # noqa: E402
from holdings import research_lab as rl  # noqa: E402
from holdings import workbench as wb  # noqa: E402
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


# ── 1. 建置離線測試資料庫（3017 強勢龍頭、3324 營收增毛利減、3006 循環高峰、9901 業外灌水） ──

st = Store(":memory:")
st.upsert("names", [
    {"code": "3017", "market": "sii", "name": "奇鋐"},
    {"code": "3324", "market": "otc", "name": "雙鴻"},
    {"code": "3006", "market": "sii", "name": "晶豪科"},
    {"code": "9901", "market": "sii", "name": "業外灌水股"},
])


def seed(code: str, mkt: str, r25: float, r26: float, gm25: float, gm26: float, om25: float, om26: float, nop_ratio: float, ta: float, eq: float, eps_q: float):
    rows = [
        ("2025Q2", r25 * 2, r25 * 2 * gm25, r25 * 2 * (gm25 - om25), r25 * 2 * om25, 0, r25 * 2 * om25, r25 * 2 * om25 * 0.8, eps_q * 1.6),
        ("2025Q3", r25 * 3, r25 * 3 * gm25, r25 * 3 * (gm25 - om25), r25 * 3 * om25, 0, r25 * 3 * om25, r25 * 3 * om25 * 0.8, eps_q * 2.4),
        ("2025Q4", r25 * 4, r25 * 4 * gm25, r25 * 4 * (gm25 - om25), r25 * 4 * om25, 0, r25 * 4 * om25, r25 * 4 * om25 * 0.8, eps_q * 3.2),
        ("2026Q1", r26, r26 * gm26, r26 * (gm26 - om26), r26 * om26, r26 * om26 * nop_ratio, r26 * om26 * (1 + nop_ratio), r26 * om26 * (1 + nop_ratio) * 0.8, eps_q),
        ("2026Q2", r26 * 2, r26 * 2 * gm26, r26 * 2 * (gm26 - om26), r26 * 2 * om26, r26 * 2 * om26 * nop_ratio, r26 * 2 * om26 * (1 + nop_ratio), r26 * 2 * om26 * (1 + nop_ratio) * 0.8, eps_q * 2),
        ("2026Q3", r26 * 3, r26 * 3 * gm26, r26 * 3 * (gm26 - om26), r26 * 3 * om26, r26 * 3 * om26 * nop_ratio, r26 * 3 * om26 * (1 + nop_ratio), r26 * 3 * om26 * (1 + nop_ratio) * 0.8, eps_q * 3),
    ]
    st.upsert("fin_market", [{
        "code": code, "date": q, "market": mkt, "sector_type": "general",
        "revenue_ytd": rev, "cogs_ytd": rev - g, "gross_ytd": g, "opex_ytd": opx, "op_inc_ytd": opi,
        "non_op_ytd": nop, "pretax_ytd": pre, "net_parent_ytd": ni, "eps_ytd": eps,
        "current_assets": ta * 0.6, "non_current_assets": ta * 0.4, "total_assets": ta,
        "current_liab": ta * 0.25, "non_current_liab": ta * 0.15, "total_liab": ta * 0.40,
        "share_capital": eq * 0.2, "equity_parent": eq, "equity_total": eq, "nav_per_share": 100.0, "src": "test",
    } for (q, rev, g, opx, opi, nop, pre, ni, eps) in rows])


seed("3017", "sii", 18000, 28000, 0.26, 0.34, 0.20, 0.28, 0.0, 90000, 45000, 15.0)
seed("3324", "otc", 6000, 10000, 0.30, 0.255, 0.17, 0.135, 0.0, 38000, 16000, 11.0)
seed("3006", "sii", 3000, 8000, 0.15, 0.60, 0.05, 0.48, 0.0, 22000, 12000, 14.0)
seed("9901", "sii", 1000, 1100, 0.20, 0.20, 0.03, 0.03, 4.0, 10000, 5000, 4.0)
fnd.recompute_standalone_quarters(st)

st.upsert("revenue", [
    {"code": "3017", "date": "2026-10", "revenue": 10000, "yoy": 60.0, "mom": 5.0, "cum_yoy": 65.0, "industry": "電腦及週邊設備業", "src": "test"},
    {"code": "3324", "date": "2026-10", "revenue": 3600, "yoy": 45.0, "mom": 4.0, "cum_yoy": 68.0, "industry": "其他電子業", "src": "test"},
    {"code": "3006", "date": "2026-10", "revenue": 3000, "yoy": 200.0, "mom": 10.0, "cum_yoy": 180.0, "industry": "半導體業", "src": "test"},
    {"code": "9901", "date": "2026-10", "revenue": 400, "yoy": 5.0, "mom": 1.0, "cum_yoy": 4.0, "industry": "建材營造", "src": "test"},
])
st.upsert("per", [
    {"code": "3017", "date": "2026-11-23", "pe": 25.0, "pb": 7.0, "yield": 1.5, "src": "test"},
    {"code": "3324", "date": "2026-11-23", "pe": 17.5, "pb": 4.8, "yield": 1.5, "src": "test"},
    {"code": "3006", "date": "2026-11-23", "pe": 3.0, "pb": 2.1, "yield": 3.5, "src": "test"},
    {"code": "9901", "date": "2026-11-23", "pe": 8.0, "pb": 1.2, "yield": 4.0, "src": "test"},
])
st.upsert("market_quotes", [
    {"code": "3017", "date": "2026-11-23", "market": "sii", "close": 1400.0, "volume": 9000, "src": "test"},
    {"code": "3324", "date": "2026-11-23", "market": "otc", "close": 770.0, "volume": 4000, "src": "test"},
    {"code": "3006", "date": "2026-11-23", "market": "sii", "close": 165.0, "volume": 5000, "src": "test"},
    {"code": "9901", "date": "2026-11-23", "market": "sii", "close": 120.0, "volume": 1000, "src": "test"},
])
st.upsert("insti", [
    {"code": "3017", "date": "2026-11-23", "foreign_net": 2500, "trust": 600, "dealer": 100, "total": 3200, "src": "test"},
    {"code": "3324", "date": "2026-11-23", "foreign_net": -1500, "trust": 200, "dealer": 0, "total": -1300, "src": "test"},
])


# ── 2. 單股紅藍軍思辨（The Crux、證據三級標註、Pre-Mortem、證偽線） ──────────

d_3324 = rl.stock_debate(st, "3324")
check("單股思辨 3324：精準抓出「量增利縮之爭」為 The Crux，附 3 條事前驗屍與 3 條證偽線",
      d_3324["ok"] and "量增利縮" in d_3324["the_crux"]
      and len(d_3324["pre_mortem"]) == 3 and len(d_3324["suggested_kill_switches"]) == 3
      and all(x["level"] in ("Fact", "Inference", "Assumption") for x in d_3324["bull_case"] + d_3324["bear_case"]))

d_3006 = rl.stock_debate(st, "3006")
check("單股思辨 3006：景氣循環高峰低 PE 正確收斂為「週期位置之爭」",
      d_3006["ok"] and "週期位置之爭" in d_3006["the_crux"])

d_9901 = rl.stock_debate(st, "9901")
check("單股思辨 9901：業外灌水股正確收斂為「獲利真偽之爭」",
      d_9901["ok"] and "獲利真偽之爭" in d_9901["the_crux"])


# ── 3. 雙股二選一 PK 辯論（Head-to-Head） ───────────────────────────────────

h2h = rl.head_to_head_debate(st, "3017", "3324")
check("雙股二選一 PK（3017 vs 3324）：8 維計分板完整、3017 毛利/營益/ROIC 領先、3324 估值門檻較保守",
      h2h["ok"] and len(h2h["scoreboard"]) == 8
      and "單季毛利率（定價權）" in h2h["a_lead_dims"]
      and "市場定價門檻（反推隱含成長，越低越保守）" in h2h["b_lead_dims"],
      f"a={len(h2h['a_lead_dims'])}, b={len(h2h['b_lead_dims'])}")


# ── 4. 反討好蘇格拉底反詰（Devil's Advocate） ────────────────────────────────

ch_bull = rl.devils_advocate(st, "3324", "雙鴻本益比才 17 倍很便宜，水冷擴產翻倍送分題", stance="bull")
check("蘇格拉底反詰（偏多立場）：優先輸出空方硬數據反證（毛利下滑／外資賣超）與 3 條針對性反問",
      ch_bull["ok"] and len(ch_bull["counter_evidence_first"]) >= 2
      and any("毛利率" in x["point"] for x in ch_bull["counter_evidence_first"])
      and len(ch_bull["socratic_questions"]) == 3)

ch_bear = rl.devils_advocate(st, "3017", "奇鋐漲太多應該見頂了", stance="bear")
check("蘇格拉底反詰（偏空立場）：優先輸出多方硬數據反證（三率擴張／ROIC）",
      ch_bear["ok"] and any("三率" in x["point"] or "毛利率" in x["point"] for x in ch_bear["counter_evidence_first"]))


# ── 5. 免綁持股研究論點時光機（Thesis Ledger：新增 → 自動驗收 → 觸發證偽 → 刪除）

with tempfile.TemporaryDirectory() as tmp:
    led_f = Path(tmp) / "thesis_ledger.json"
    add_r = rl.add_thesis_entry(st, code="3324", thesis="觀察水冷毛利率是否止穩回升", stance="bull", path=led_f)
    check("Thesis Ledger 新增免持股論點卡成功並自動帶入 3 條證偽線",
          add_r["ok"] and len(add_r["entry"]["kill_switches"]) == 3)

    # 先對帳：沒有新的相關期別時不算支持
    aud1 = rl.audit_thesis_ledger(st, path=led_f)
    check("Thesis Ledger 首次對帳：未到新期別，明列證據不足",
          aud1["ok"] and aud1["total"] == 1 and aud1["falsified_count"] == 0 and aud1["entries"][0]["verdict_code"] == "insufficient"
          and not aud1["entries"][0]["has_new_evidence"])

    # 模擬下一期營收轉負 → 自動觸發證偽！
    st.upsert("revenue", [{"code": "3324", "date": "2026-11", "revenue": 1800, "yoy": -20.0, "mom": -50.0, "cum_yoy": -5.0, "industry": "其他電子業", "src": "test"}])
    aud2 = rl.audit_thesis_ledger(st, path=led_f)
    check("Thesis Ledger 營收轉負後自動亮燈「已觸發證偽」",
          aud2["falsified_count"] == 1 and aud2["entries"][0]["verdict_code"] == "falsified",
          aud2["entries"][0]["verdict"])

    # 恢復營收並測試刪除
    st.db.execute("DELETE FROM revenue WHERE code='3324' AND date='2026-11'")
    st.db.commit()
    del_r = rl.delete_thesis_entry(add_r["entry"]["id"], path=led_f)
    check("Thesis Ledger 刪除單筆論點卡成功", del_r["ok"] and del_r["remaining"] == 0)

    # ── 6. 免持股統一工作檯 research.html 建置（無持股檔隱藏持股分頁 vs 有持股檔自動掛載）
    priv_no_hold = Path(tmp) / "priv_empty"
    out1 = wb.build_research_workbench(st, out_dir=priv_no_hold / "dashboard", private_dir=priv_no_hold, ledger_path=led_f)
    html1 = out1.read_text(encoding="utf-8")
    check("無 holdings-*.csv 建置 research.html 成功且自動隱藏個人持股外掛",
          out1.exists() and '"has_holdings":false' in html1 and "3017" in html1 and "3324" in html1)

    # 驗證 _slim_stock_row 含 ig / con / roic / bm / eps，highlights 含 funnel_summary，且美股 SEC 錨點可正常掛載
    slim_sample = wb._slim_stock_row({
        "code": "3017", "name": "奇鋐", "industry": "電腦及週邊設備業", "business_model_id": "spec_upgrade_mfg",
        "business_model": "規格升級製造", "price": 1400.0, "pe": 25.0, "implied_g_pct": 18.5,
        "is_construction": False, "roic_approx_pct": 24.0, "ttm_eps": 56.0,
    })
    st.upsert("us_sec_facts", [
        {"ticker": "NVDA", "end_date": "2026-07-26", "fiscal_label": "2026Q2 (FY27Q2)", "form": "10-Q",
         "rev_q": 30000.0, "capex_q": 1000.0, "cogs_q": 7500.0, "inv_end": 6500.0, "inv_fg": 2500.0,
         "capex_intensity_pct": 3.3, "inv_to_sales_ratio": 0.217, "filed": "2026-08-28", "src": "test"},
    ])
    payload_check = wb.build_research_payload(st, private_dir=priv_no_hold, ledger_path=led_f, factor_lab_min_coverage=10)
    check("workbench payload 補齊雙軌 DCF 與漏斗欄位（ig/con/roic/bm/eps/funnel_summary/us_customers）",
          "ig" in slim_sample and slim_sample["ig"] == 18.5 and slim_sample["con"] == 0
          and all(k in slim_sample for k in ("roic", "bm", "eps"))
          and "funnel_summary" in (payload_check["highlights"].get("three_margins_up") or {})
          and payload_check["us_customers"]["ready"] is True
          and "liquid_cooling" in payload_check["us_customers"]["companies"]["NVDA"]["tw_chains"])

    priv_with_hold = Path(tmp) / "priv_hold"
    (priv_with_hold / "dashboard").mkdir(parents=True)
    (priv_with_hold / "holdings-2026-11-24.csv").write_text("帳戶,名稱,類別,市價,均價,股數,損益,報酬率%\nA,奇鋐,現股,1400,1000,1000,400000,40\n", encoding="utf-8")
    (priv_with_hold / "dashboard" / "index.html").write_text("<html></html>", encoding="utf-8")
    out2 = wb.build_research_workbench(st, out_dir=priv_with_hold / "dashboard", private_dir=priv_with_hold, ledger_path=led_f)
    html2 = out2.read_text(encoding="utf-8")
    check("存在 holdings-*.csv 與 index.html 時，research.html 自動開啟我的持股外掛連結",
          '"has_holdings":true' in html2)


# ── 7. 合規紅線、反討好守門與行動端 WebKit CSS 底線靜態檢查 ───────────────────

tpl_html = (Path(__file__).resolve().parent / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
all_outputs = "\n".join([
    rl.format_debate_markdown(d_3324),
    rl.format_h2h_markdown(h2h),
    rl.format_devils_advocate_markdown(ch_bull),
    rl.format_ledger_markdown(aud2),
    tpl_html,
])
bad_hits = [w for w in db_mod.BANNED_PHRASES if w in all_outputs]
syc_hits = [w for w in db_mod.SYCOPHANCY_PHRASES if w in all_outputs]
check("Stage 3 全部報告與 HTML 模板嚴格零合規禁語、零討好詞、零 LaTeX",
      not bad_hits and not syc_hits and "\\frac" not in all_outputs,
      f"bad={bad_hits}, syc={syc_hits}")

check("research_workbench.html 符合 OmniKit 行動端 WebKit 工程底線（禁 100vh/bg-fixed/content-visibility，含 100dvh 與 16px 防放大）",
      "100vh" not in tpl_html
      and "background-attachment:fixed" not in tpl_html.replace(" ", "")
      and "content-visibility:auto" not in tpl_html.replace(" ", "")
      and "100dvh" in tpl_html
      and "font-size:16px" in tpl_html
      and "overscroll-behavior:contain" in tpl_html
      and "touch-action:pan-y" in tpl_html)

presets_block = tpl_html.split("const STRATEGY_PRESETS = {")[1].split("};")[0]
check("research_workbench.html 具備漏斗透明帳本、營建隔離、雙軌 DCF 函式且已移除預設 PE 硬上限",
      "exclConst" in tpl_html
      and "選股漏斗透明帳本" in tpl_html
      and "Near-Misses" in tpl_html
      and "dcfFcfCalibratedBreakdown" in tpl_html
      and "impliedGrowthFcfCalibrated" in tpl_html
      and "排除營建交屋脈衝" in tpl_html
      and "k: 'pe'" not in presets_block)

# CLI --help 防呆
for mod_name, mod in [("research_lab", rl), ("workbench", wb)]:
    try:
        mod.main(["--help"])
        ok_h = False
    except SystemExit as ex:
        ok_h = (ex.code == 0)
    check(f"CLI {mod_name} --help 解析正常", ok_h)

print(f"\nStage 3 離線測試完成：{passed} passed, {fails} failed")
sys.exit(1 if fails else 0)
