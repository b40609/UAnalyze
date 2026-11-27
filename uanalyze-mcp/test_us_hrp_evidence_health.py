"""UAnalyze 5.7 離線回歸測試（100% 離線、:memory:、零外網、不動 private/）：
覆蓋四大推薦升級＋FinLab 風格資料健康監控卡：
1. 候選 1：美股 10 檔供應鏈契約（含 VRT/ANET/MU）＋ edgartools Presentation Linkbase 部門級營收解析
2. 候選 2：Ledoit-Wolf 協方差收縮 × 階層風險平價 HRP-CVaR95 數學與共振壓制不變量
3. 候選 3：紅藍軍 EvidenceStore [e#] 強綁定防幽靈 ID ＋ 因子／論點 Spearman Rank IC 計分卡
4. 資料健康監控卡（build_data_health_card）＋ sanitize_research_for_share 隱私與計數隔離
5. 候選 4：TWSE 電子書實際財報公告日（t57sb01）解析、fin_filing_dates 聯動與 10 年月營收分段續傳
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

from holdings import analytics as an_mod
from holdings import data_integrity as di_mod
from holdings import debate as db_mod
from holdings import factor_lab as fl_mod
from holdings import fundamentals as fn_mod
from holdings import peers as pr_mod
from holdings import portfolio_hrp as hrp_mod
from holdings import research_lab as rl_mod
from holdings import share as sh_mod
from holdings import us_supply_chain as us_mod
from holdings import workbench as wb_mod
from holdings.source_tier import TIER_PUBLIC, TIER_UA_DATA
from holdings.store import Store
import public_data as pd_mod


def test_1_us_supply_chain_and_linkbase_segments() -> None:
    # 1a. 全部 10 家美股客戶之 tw_chains 嚴格對齊 peers.SUPPLY_CHAINS
    valid_chains = set(pr_mod.SUPPLY_CHAINS.keys())
    assert {"MSFT", "GOOGL", "AMZN", "META", "NVDA", "AMD", "AVGO", "VRT", "ANET", "MU"}.issubset(
        set(us_mod.US_CUSTOMERS.keys())
    )
    for tk, info in us_mod.US_CUSTOMERS.items():
        bad = [c for c in info["tw_chains"] if c not in valid_chains]
        assert not bad, f"{tk} 含非法供應鏈 ID：{bad}"

    # 1b. edgartools Presentation Linkbase 部門級營收解析（排除地理、總計、YTD 與營業利益同名列）
    fake_records = [
        {"label": "Revenue", "standard_concept": "Revenue", "dimension": False, "2026-07-26 (Q2)": 96e9, "2025-07-27 (Q2)": 46e9, "2026-07-26 (YTD)": 180e9},
        {"label": "Operating Segments", "dimension": True, "dimension_axis": "srt:ConsolidationItemsAxis", "2026-07-26 (Q2)": 96e9, "2025-07-27 (Q2)": 46e9},
        {"label": "Taiwan", "dimension": True, "dimension_axis": "srt:StatementGeographicalAxis", "2026-07-26 (Q2)": 26e9, "2025-07-27 (Q2)": 9e9},
        {"label": "Data Center", "dimension": True, "dimension_axis": "srt:ProductOrServiceAxis", "2026-07-26 (Q2)": 89e9, "2025-07-27 (Q2)": 41e9},
        {"label": "Gaming", "dimension": True, "dimension_axis": "srt:ProductOrServiceAxis", "2026-07-26 (Q2)": 5e9, "2025-07-27 (Q2)": 4e9},
        {"label": "Cost of revenue", "standard_concept": "CostOfGoodsAndServicesSold", "dimension": False, "2026-07-26 (Q2)": 24e9, "2025-07-27 (Q2)": 13e9},
        # 位於成本列下方之營業利益部門列（絕不可被誤當營收部門！）
        {"label": "Data Center", "dimension": True, "dimension_axis": "srt:ProductOrServiceAxis", "2026-07-26 (Q2)": 60e9, "2025-07-27 (Q2)": 25e9},
    ]
    pcols = ["2026-07-26 (Q2)", "2025-07-27 (Q2)", "2026-07-26 (YTD)"]
    segs = us_mod.parse_edgartools_income_segments(fake_records, pcols, "NVDA", filed="2026-08-26")
    assert len(segs) == 2, f"應只抽到 2 個產品線部門，實得：{segs}"
    assert segs[0]["segment"] == "Data Center"
    assert abs(segs[0]["rev_q"] - 89000.0) < 0.1
    assert abs(segs[0]["rev_yoy_pct"] - 117.1) < 0.2
    assert abs(segs[0]["rev_share_pct"] - 92.7) < 0.2

    # 1c. 寫入記憶體庫並檢驗 compute_us_customer_snapshot 與 Markdown 合規
    st = Store(":memory:")
    st.upsert("us_sec_facts", [
        {"ticker": "NVDA", "end_date": "2026-07-26", "fiscal_label": "2026Q3 (FY27Q2)", "form": "10-Q",
         "rev_q": 96000.0, "capex_q": 1200.0, "cogs_q": 24000.0, "inv_end": 31000.0, "inv_fg": 10000.0,
         "capex_intensity_pct": 1.25, "inv_to_sales_ratio": 0.323, "filed": "2026-08-26", "src": "mock"},
        {"ticker": "VRT", "end_date": "2026-09-30", "fiscal_label": "2026Q3 (FY26Q3)", "form": "10-Q",
         "rev_q": 4313.0, "capex_q": 139.0, "cogs_q": 2670.0, "inv_end": 3290.0, "inv_fg": 900.0,
         "capex_intensity_pct": 3.22, "inv_to_sales_ratio": 0.763, "filed": "2026-10-28", "src": "mock"},
    ])
    st.upsert("us_sec_segments", segs)
    snap = us_mod.compute_us_customer_snapshot(st)
    assert snap["ready"] is True and snap["has_segments"] is True
    assert len(snap["infra_companies"]) == 1 and snap["infra_companies"][0]["ticker"] == "VRT"
    assert snap["companies"]["NVDA"]["top_segment"]["segment"] == "Data Center"
    md = us_mod.format_us_supply_chain_markdown(snap)
    assert "VRT" in md and "Data Center" in md and "$" not in md
    db_mod.assert_clean_debate(md)
    print("PASS test_1_us_supply_chain_and_linkbase_segments")


def test_2_hrp_cvar_and_ledoit_wolf_invariants() -> None:
    rng = np.random.default_rng(20261127)
    T = 260
    # 構造 5 檔等波動標的：前 4 檔為高度共振 AI 族群（corr ~ 0.92），第 5 檔為獨立低相關分散股
    common_ai = rng.normal(0.0005, 0.018, size=T)
    R = np.column_stack([
        common_ai + rng.normal(0.0, 0.005, size=T),
        common_ai + rng.normal(0.0, 0.005, size=T),
        common_ai + rng.normal(0.0, 0.005, size=T),
        common_ai + rng.normal(0.0, 0.005, size=T),
        rng.normal(0.0004, 0.0185, size=T),
    ])
    cov_s, delta, corr_s = hrp_mod.ledoit_wolf_shrinkage(R)
    assert 0.0 <= delta <= 1.0
    assert np.allclose(cov_s, cov_s.T, atol=1e-10)
    assert np.min(np.linalg.eigvalsh(cov_s)) > 0
    assert np.allclose(np.diag(corr_s), 1.0, atol=1e-8)

    w_eq = np.full(5, 0.2)
    cv = hrp_mod.portfolio_cvar(R, w_eq, alpha=0.05)
    assert cv["daily_cvar_pct"] >= cv["daily_var_pct"] > 0
    assert abs(sum(cv["component_cvar_pct"]) - 100.0) <= 0.6

    w_hrp, sort_ix, _ = hrp_mod.compute_hrp_weights(cov_s, corr_s, returns=R, risk_measure="cvar")
    assert len(sort_ix) == 5 and set(sort_ix) == {0, 1, 2, 3, 4}
    assert abs(float(np.sum(w_hrp)) - 1.0) < 1e-8 and np.all(w_hrp >= 0)
    # 核心經濟學驗證：4 檔高度共振群合計應被顯著壓低，獨立股（index 4）權重必明顯高於等權 20%（> 35%）
    assert float(w_hrp[4]) > 0.35, f"HRP 應提高獨立低相關股權重，實得 {w_hrp}"
    assert float(np.sum(w_hrp[:4])) < 0.65, f"HRP 應壓低高度共振 4 股總權重，實得 {w_hrp}"

    # 測試 analytics.compute_portfolio_analytics 無縫掛載 hrp_cvar 與向後相容 extra_preset
    st = Store(":memory:")
    codes = ["3017", "3324", "3653", "2383", "1216"]
    names = ["奇鋐", "雙鴻", "健策", "台光電", "統一"]
    base_d = dt.date(2025, 1, 2)
    px_rows = []
    for j, c in enumerate(codes):
        px = 100.0
        for t in range(T):
            d = (base_d + dt.timedelta(days=t)).isoformat()
            px = max(1.0, px * (1.0 + float(R[t, j])))
            px_rows.append({"code": c, "date": d, "open": px, "high": px, "low": px, "close": px, "volume": 1000, "src": "mock"})
    st.upsert("prices", px_rows)
    an_rows = [{"code": c, "name": nm, "market": "sii", "weight": 20.0} for c, nm in zip(codes, names)]
    an = an_mod.compute_portfolio_analytics(an_rows, st)
    assert an["hrp_cvar"]["ready"] is True
    assert an["replay_meta"]["extra_preset"]["id"] == "de_correlate"
    ids = [p["id"] for p in an["replay_meta"]["extra_presets"]]
    assert ids == ["de_correlate", "hrp_cvar"]
    hrp_w = an["replay_meta"]["extra_presets"][1]["weights"]
    assert abs(sum(v for k, v in hrp_w.items() if k != "CASH") - 100.0) <= 0.1
    assert hrp_w["1216"] > 35.0
    print("PASS test_2_hrp_cvar_and_ledoit_wolf_invariants")


def test_3_evidence_store_and_spearman_ic_scorecard() -> None:
    # 3a. EvidenceStore 建立與私有欄位 source_tier 隔離
    card = {
        "code": "3017", "name": "奇鋐", "market": "sii", "industry": "電腦及週邊設備業", "close": 720.0,
        "revenue": {"cum_yoy": 42.5, "yoy": 38.0, "date": "2026-10"},
        "fin_market": {"gross_margin_q": 24.5, "gm_yoy_pp": 2.1, "roic_approx_pct": 22.8, "core_purity_pct": 96.2, "f_score": 7},
        "fin": {"quarter": "2026Q3", "fcf": {"fcf": 850000.0, "conversion": 78.0}},
        "dcf": {"implied": 18.5, "consensus_cagr": 30.0},
    }
    dossier = db_mod.build_debate_dossier(card)
    ev = dossier.get("_evidence_store") or []
    assert len(ev) >= 8 and ev[0]["id"] == "e1"
    ua_evs = [x for x in ev if x["field"] == "consensus_cagr"]
    assert len(ua_evs) == 1 and ua_evs[0]["source_tier"] == TIER_UA_DATA
    pub_ev = db_mod.build_evidence_store(card, public_only=True)
    assert all(x["source_tier"] == TIER_PUBLIC for x in pub_ev)

    # 3b. 引用稽核：放行合法 [e#]、精準攔截幽靈 [e99]
    good_deb = {
        "stance": "成長與高估值拉鋸 [e1]",
        "bull": [{"point": "累計營收年增 42.5% [e2]", "cite": "月營收 [e2]"}],
        "bear": [{"point": "反推隱含成長 18.5% 門檻偏高", "cite": "反推 DCF"}],
    }
    res_good = db_mod.audit_evidence_citations(good_deb, dossier)
    assert res_good["ok"] is True and "e1" in res_good["cited_ids"] and res_good["missing_citation_items"] == 1

    ghost_deb = {
        "stance": "假引用測試 [e99]",
        "bull": [{"point": "毛利率 24.5% [e88]", "cite": "財報"}],
        "bear": [],
    }
    res_ghost = db_mod.audit_evidence_citations(ghost_deb, dossier)
    assert res_ghost["ok"] is False and set(res_ghost["unknown_ids"]) == {"e99", "e88"}

    # 3c. Spearman Rank IC 數學精度與平手處理
    assert abs(rl_mod.spearman_rank_ic([1, 2, 3, 4, 5], [10, 20, 30, 40, 50]) - 1.0) < 1e-9
    assert abs(rl_mod.spearman_rank_ic([1, 2, 3, 4, 5], [50, 40, 30, 20, 10]) + 1.0) < 1e-9
    ic_ties = rl_mod.spearman_rank_ic([1, 1, 2, 3, 4, 5], [1, 2, 2, 4, 5, 6])
    assert ic_ties is not None and 0.9 < ic_ties < 1.0

    # 3d. 合成 PIT 資料庫執行 compute_ic_scorecard（6 因子、零報錯、期數不足鎖定 1.0x）
    st = Store(":memory:")
    qs = ["2024Q1", "2024Q2", "2024Q3", "2024Q4", "2025Q1", "2025Q2", "2025Q3"]
    entry_dates = ["2024-05-16", "2024-08-15", "2024-11-15", "2025-04-01", "2025-05-16", "2025-08-15", "2025-11-17"]
    fm_rows, fp_rows = [], []
    for k in range(35):
        c = f"{3000 + k}"
        for qi, q in enumerate(qs):
            rev = 10000.0 + k * 200.0 + qi * 300.0
            gm = 0.20 + (k / 100.0) + (0.02 if qi >= 4 else 0.0)
            fm_rows.append({
                "code": c, "date": q, "market": "sii", "sector_type": "general",
                "revenue_q": rev, "cogs_q": rev * (1 - gm), "gross_q": rev * gm,
                "opex_q": rev * 0.1, "op_inc_q": rev * (gm - 0.1), "non_op_q": 0.0,
                "pretax_q": rev * (gm - 0.1), "net_parent_q": rev * (gm - 0.1) * 0.8, "eps_q": 1.0 + k * 0.05,
                "total_assets": 50000.0, "equity_parent": 30000.0, "equity_total": 30000.0, "current_assets": 20000.0, "current_liab": 10000.0,
                "total_liab": 20000.0, "src": "mock",
            })
            # 讓高 k 的股票下一期報酬較高，驗證正向 Rank IC
            fp_rows.append({"code": c, "date": entry_dates[qi], "close": 50.0 * ((1.0 + 0.004 * k) ** qi), "src": "mock"})
    st.upsert("fin_market", fm_rows)
    st.upsert("factor_prices", fp_rows)
    sc = rl_mod.compute_ic_scorecard(st, min_cross_section=20, min_market_coverage=20)
    assert sc["ok"] is True and len(sc["factors"]) == 6
    by_f = {r["factor"]: r for r in sc["factors"]}
    assert by_f["roic_approx_pct"]["periods"] >= 2
    assert by_f["roic_approx_pct"]["mean_ic"] > 0.5
    assert by_f["roic_approx_pct"]["weight_multiplier"] == 1.0  # 期數 < 8 強制保守鎖 1.0x
    md_sc = rl_mod.format_scorecard_markdown(sc)
    assert "$" not in md_sc
    db_mod.assert_clean_debate(md_sc)
    print("PASS test_3_evidence_store_and_spearman_ic_scorecard")


def test_4_data_health_card_and_share_isolation() -> None:
    st = Store(":memory:")
    st.upsert("market_quotes", [{"code": "2330", "date": "2026-11-27", "market": "sii", "close": 1000.0, "volume": 10000, "src": "mock"}])
    st.upsert("prices", [{"code": "2330", "date": "2026-11-27", "open": 995.0, "high": 1005.0, "low": 990.0, "close": 1000.0, "volume": 10000, "src": "mock"}])
    st.upsert("taiex", [{"date": "2026-11-27", "open": 22000, "high": 22100, "low": 21900, "close": 22050, "src": "mock"}])

    dh_pub = di_mod.build_data_health_card(st, public_only=True)
    tbl_names = {t["table"] for t in dh_pub["tables"]}
    assert "prices" not in tbl_names and "ua_data" not in tbl_names
    assert "fin_filing_dates" in tbl_names and dh_pub["failed_count"] >= 1
    assert any(fc["table"] == "fin_filing_dates" for fc in dh_pub["failed_checks"])

    # 驗證 sanitize_research_for_share 清除 ua_data 並重算計數與清空 ledger_scorecard
    fake_payload = {
        "generated_at": "2026-11-27T18:00:00",
        "disclaimer": "免責聲明",
        "optional_links": {"has_holdings": True, "holdings_href": "index.html"},
        "ledger": {"ok": True, "total": 3, "entries": [{"code": "2330"}]},
        "ic_scorecard": {
            "ok": True, "factors": [],
            "ledger_scorecard": {"total_entries": 3, "scored_entries": 2, "direction_hit_rate_pct": 100.0},
        },
        "data_health": {
            "status": "warn",
            "total_tables": 2,
            "passed_tables": 1,
            "failed_count": 1,
            "tables": [
                {"table": "market_quotes", "status": "pass", "source_tier": TIER_PUBLIC},
                {"table": "ua_data", "status": "warn", "source_tier": TIER_UA_DATA},
            ],
            "failed_checks": [
                {"table": "ua_data", "status": "warn", "detail": "私有", "source_tier": TIER_UA_DATA},
            ],
        },
        "chart_packs": {},
    }
    clean = sh_mod.sanitize_research_for_share(fake_payload, include_ledger=False)
    assert clean["data_health"]["total_tables"] == 1
    assert clean["data_health"]["passed_tables"] == 1
    assert clean["data_health"]["failed_count"] == 0
    assert clean["data_health"]["status"] == "pass"
    assert clean["ic_scorecard"]["ledger_scorecard"]["total_entries"] == 0
    print("PASS test_4_data_health_card_and_share_isolation")


def test_5_filing_dates_and_revenue_chunked_sync() -> None:
    sample_html = """
    <table>
      <tr><th>證券代號</th><th>資料年度</th><th>資料類型</th><th>結案</th><th>性質</th><th>資料細節說明</th><th>備註</th><th>電子檔案</th><th>大小</th><th>上傳日期</th><th>更補正</th></tr>
      <tr><td>2330</td><td>115 年 第一季</td><td>財務報告書</td><td></td><td></td><td>IFRSs合併財報</td><td></td><td>202601_2330_AI1.pdf</td><td>5M</td><td>115/05/15 14:43:02</td><td>無</td></tr>
      <tr><td>2330</td><td>115 年 第一季</td><td>財務報告書</td><td></td><td></td><td>IFRSs英文版-合併財報</td><td></td><td>202601_2330_AIA.pdf</td><td>1M</td><td>115/05/14 10:00:00</td><td>無</td></tr>
      <tr><td>2330</td><td>115 年 第三季</td><td>財務報告書</td><td></td><td></td><td>IFRSs合併財報</td><td></td><td>202603_2330_AI1.pdf</td><td>6M</td><td>115/11/13 13:47:09</td><td>無</td></tr>
      <tr><td>2330</td><td>115 年 第三季</td><td>財務報告書</td><td></td><td></td><td>IFRSs個體財報</td><td></td><td>202603_2330_AI2.pdf</td><td>4M</td><td>115/11/14 16:00:00</td><td>無</td></tr>
      <tr><td>2330</td><td>114 年 第四季</td><td>財務報告書</td><td></td><td></td><td>IFRSs合併財報</td><td></td><td>202504_2330_AI1.pdf</td><td>9M</td><td>115/03/02 15:10:00</td><td>無</td></tr>
    </table>
    """
    rows = pd_mod.parse_twse_ebook_filing_dates(sample_html, "2330")
    by_q = {r["date"]: r["filed_date"] for r in rows}
    assert by_q == {"2025Q4": "2026-03-02", "2026Q1": "2026-05-15", "2026Q3": "2026-11-13"}, f"解析不符：{by_q}"

    # 測試寫入 fin_filing_dates 與 factor_lab 聯動 + max_requests 分段續傳
    st = Store(":memory:")

    class _FakePd:
        def __init__(self):
            self.rev_calls = 0
            self.fd_calls = 0

        def stock_ebook_filing_dates(self, code, ry):
            self.fd_calls += 1
            return [{"code": code, "date": f"{ry + 1911}Q3", "filed_date": f"{ry + 1911}-11-12", "src": "mock"}], {}

        def market_monthly_revenue(self, mkt, ry, m):
            self.rev_calls += 1
            return {"2330": {"revenue": 250000000.0, "yoy_pct": 25.0, "mom_pct": 5.0, "cum_yoy_pct": 30.0}}, {}

    fpd = _FakePd()
    fd_res = fn_mod.sync_fin_filing_dates(st, codes=["2330", "3017"], years=2, today=dt.date(2026, 11, 27), pd=fpd, max_requests=3, log=lambda *_: None)
    assert fd_res["fetched_requests"] == 3 and fd_res["stopped_early"] is True
    fmap = fl_mod.load_filing_dates_map(st)
    assert fmap[("2330", "2026Q3")] == "2026-11-12"
    eff_d, mode = fl_mod.resolve_effective_filing_date("2330", "2026Q3", fmap)
    assert eff_d == dt.date(2026, 11, 12) and mode == "actual"

    # 預先放一筆帶 industry 的月營收，驗證分段補歷史不覆寫 industry 且嚴守 max_requests=2
    st.upsert("revenue", [{"code": "2330", "date": "2026-10", "revenue": 300000000.0, "yoy": 20.0, "mom": 3.0, "cum_yoy": 28.0, "industry": "半導體業", "src": "openapi"}])
    rv_res = fn_mod.sync_market_revenue_history(st, months=120, today=dt.date(2026, 11, 27), pd=fpd, max_requests=2, log=lambda *_: None)
    assert rv_res["fetched_pairs"] == 2 and rv_res["stopped_early"] is True
    inds = {r[0] for r in st.db.execute("SELECT industry FROM revenue WHERE code='2330'")}
    assert inds == {"半導體業"}, f"歷史補抓不應遺失產業別：{inds}"
    print("PASS test_5_filing_dates_and_revenue_chunked_sync")


def test_6_review_p1_p2_regressions() -> None:
    # P1-1：crash_adj 50% 除權息／分割係數絕不可被誤算為 -50% 尾部暴跌灌水 CVaR95 與壓低 HRP 權重
    rng = np.random.default_rng(20261128)
    T = 120
    base_d = dt.date(2025, 1, 2)
    r_a = rng.normal(0.0004, 0.015, size=T)
    r_b = rng.normal(0.0004, 0.015, size=T)
    st_adj = Store(":memory:")
    px_rows = []
    pa, pb = 100.0, 100.0
    split_day = (base_d + dt.timedelta(days=60)).isoformat()
    for t in range(T):
        d = (base_d + dt.timedelta(days=t)).isoformat()
        pa = pa * (1.0 + float(r_a[t]))
        pb = pb * (1.0 + float(r_b[t]))
        if d == split_day:
            pa *= 0.5  # 模擬 1 拆 2 或 50% 除權（官方 crash_adj factor=0.5 還原）
        px_rows.append({"code": "2330", "date": d, "open": pa, "high": pa, "low": pa, "close": pa, "volume": 1000, "src": "mock"})
        px_rows.append({"code": "1216", "date": d, "open": pb, "high": pb, "low": pb, "close": pb, "volume": 1000, "src": "mock"})
    st_adj.upsert("prices", px_rows)
    # crash_adj 口徑：factor = 前收 ÷ 除權息參考價；1 拆 2（股價砍半）時 factor = 2.0
    st_adj.upsert("crash_adj", [{"code": "2330", "date": split_day, "factor": 2.0, "kind": "split", "src": "mock"}])
    an_adj = an_mod.compute_portfolio_analytics(
        [{"code": "2330", "name": "台積電", "market": "sii", "weight": 50.0},
         {"code": "1216", "name": "統一", "market": "sii", "weight": 50.0}],
        st_adj,
    )
    assert an_adj["hrp_cvar"]["ready"] is True
    # 還原後兩檔波動相當，CVaR95 與權重應接近均衡，絕不可被 -50% 假暴跌灌到 > 10%
    assert an_adj["hrp_cvar"]["orig_metrics"]["daily_cvar95_pct"] < 6.0, f"除權日疑似未還原：{an_adj['hrp_cvar']}"
    w_2330 = an_adj["hrp_cvar"]["weights_hrp_cvar"]["2330"]
    assert 35.0 <= w_2330 <= 65.0, f"除權股權重不應被假暴跌壓扁：{w_2330}"

    # P1-3：hrp_cvar preset 必須附白話標籤 plain_label / plain_desc 且零專業術語
    hrp_preset = [p for p in an_adj["replay_meta"]["extra_presets"] if p["id"] == "hrp_cvar"][0]
    for bad_term in ("HRP", "CVaR", "Ledoit-Wolf", "δ="):
        assert bad_term not in hrp_preset["plain_label"]
        assert bad_term not in hrp_preset["plain_desc"]

    # P1-2：sync_us_sec_customers 預設不開 edgartools，且無聯絡識別時 _set_edgar_identity 回 None 並不汙染 os.environ
    class _DummyEdgar:
        called = False
        @classmethod
        def set_identity(cls, ident):
            cls.called = True

    old_c = os.environ.pop("UANALYZE_SEC_CONTACT", None)
    old_e = os.environ.pop("EDGAR_IDENTITY", None)
    try:
        assert us_mod._set_edgar_identity(_DummyEdgar) is None
        assert _DummyEdgar.called is False
        assert "EDGAR_IDENTITY" not in os.environ
    finally:
        if old_c is not None:
            os.environ["UANALYZE_SEC_CONTACT"] = old_c
        if old_e is not None:
            os.environ["EDGAR_IDENTITY"] = old_e

    class _FakeHttp:
        def fetch(self, url, ttl=None):
            return b'{"facts":{"us-gaap":{}}}', {"url": url}

    st_us = Store(":memory:")
    orig_seg = us_mod.sync_us_segments_edgartools
    seg_called = {"n": 0}
    def _boom_seg(*a, **kw):
        seg_called["n"] += 1
        raise AssertionError("預設 include_segments=False 不應呼叫 edgartools")
    us_mod.sync_us_segments_edgartools = _boom_seg
    try:
        res_us = us_mod.sync_us_sec_customers(st_us, tickers=["NVDA"], http=_FakeHttp(), log=lambda *_: None)
        assert seg_called["n"] == 0 and res_us["segments"]["enabled"] is False
    finally:
        us_mod.sync_us_segments_edgartools = orig_seg

    # P2-1 / P2-3：全 0 報酬停牌股不應吃掉 > 50% 權重（舊版會拿 99.92%），單檔群組 intra_corr 必須為 None
    R_zero = np.column_stack([
        rng.normal(0.0, 0.02, size=100),
        rng.normal(0.0, 0.02, size=100),
        np.zeros(100, dtype=float),
    ])
    cov_z, _, corr_z = hrp_mod.ledoit_wolf_shrinkage(R_zero)
    w_z, _, _ = hrp_mod.compute_hrp_weights(cov_z, corr_z, returns=R_zero, risk_measure="cvar")
    assert float(w_z[2]) < 0.55, f"全 0 報酬標的權重過高（疑似零風險吞權重）：{w_z}"
    res_z = hrp_mod.compute_hrp_cvar_analysis(R_zero, ["A", "B", "ZERO"], ["甲", "乙", "停牌"], np.array([0.4, 0.4, 0.2]))
    for cl in res_z["clusters"]:
        if cl["count"] == 1:
            assert cl["intra_corr"] is None, f"單檔群組 intra_corr 應為 None：{cl}"

    # P2-10 / P2-11 / P2-12：表頭調換欄位解析、缺表頭清快取並拋錯、max_requests 含失敗請求計次
    swapped_html = """
    <table>
      <tr><th>上傳日期</th><th>電子檔案</th><th>資料細節說明</th><th>資料年度</th><th>證券代號</th></tr>
      <tr><td>115/11/13 13:47:09</td><td>202603_2330_AI1.pdf</td><td>IFRSs合併財報</td><td>115 年 第三季</td><td>2330</td></tr>
    </table>
    """
    sw_rows = pd_mod.parse_twse_ebook_filing_dates(swapped_html, "2330")
    assert len(sw_rows) == 1 and sw_rows[0]["date"] == "2026Q3" and sw_rows[0]["filed_date"] == "2026-11-13"

    class _BadEbookHttp:
        def __init__(self):
            self.invalidated = []
        def fetch(self, url, ttl=None):
            return "<html><body>系統忙碌中請稍後</body></html>".encode("utf-8"), {"url": url}
        def invalidate(self, url):
            self.invalidated.append(url)

    bad_http = _BadEbookHttp()
    pd_bad = pd_mod.PublicData(http=bad_http)
    raised = False
    try:
        pd_bad.stock_ebook_filing_dates("2330", 115)
    except pd_mod.PublicDataError:
        raised = True
    assert raised is True and len(bad_http.invalidated) == 1

    class _FailPd:
        def __init__(self):
            self.calls = 0
        def market_monthly_revenue(self, mkt, ry, m):
            self.calls += 1
            raise pd_mod.PublicDataError("單月暫時缺漏")
        def stock_ebook_filing_dates(self, code, ry):
            self.calls += 1
            raise pd_mod.PublicDataError("單年暫時缺漏")

    fpd_fail = _FailPd()
    st_fail = Store(":memory:")
    r_fail = fn_mod.sync_market_revenue_history(st_fail, months=12, today=dt.date(2026, 11, 27), pd=fpd_fail, max_requests=2, log=lambda *_: None)
    assert fpd_fail.calls == 2 and r_fail["stopped_early"] is True
    fpd_fail2 = _FailPd()
    f_fail = fn_mod.sync_fin_filing_dates(st_fail, codes=["2330", "3017"], years=3, today=dt.date(2026, 11, 27), pd=fpd_fail2, max_requests=2, log=lambda *_: None)
    assert fpd_fail2.calls == 2 and f_fail["stopped_early"] is True

    # P2-15：public_only=True 健康卡完全不觸碰 prices 表（以 SQLite authorizer 強制驗證）
    st_auth = Store(":memory:")
    st_auth.upsert("market_quotes", [{"code": "2330", "date": "2026-11-27", "market": "sii", "close": 1000.0, "volume": 1000, "src": "mock"}])
    st_auth.upsert("taiex", [{"date": "2026-11-27", "open": 22000, "high": 22100, "low": 21900, "close": 22050, "src": "mock"}])
    def _deny_prices(action, arg1, arg2, dbname, source):
        if arg1 == "prices":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    st_auth.db.set_authorizer(_deny_prices)
    try:
        dh_strict = di_mod.build_data_health_card(st_auth, public_only=True)
        assert all(t["table"] != "prices" for t in dh_strict["tables"])
    finally:
        st_auth.db.set_authorizer(None)

    # P2-16：幽靈 ID 逗號合併、全形括號、圓括號、巢狀結構皆被攔截，且 dossier 含 _evidence_store 嚴守 max_chars
    card_big = {
        "code": "3017", "name": "奇鋐", "market": "sii", "industry": "電腦及週邊設備業", "close": 720.0,
        "revenue": {"cum_yoy": 42.5, "yoy": 38.0, "date": "2026-10"},
        "fin_market": {"gross_margin_q": 24.5, "roic_approx_pct": 22.8, "f_score": 7},
        "ua_extras": {"guides": ["長文測試" * 600]},
    }
    dos_tight = db_mod.build_debate_dossier(card_big, max_chars=1400)
    dos_len = len(json.dumps(dos_tight, ensure_ascii=False, separators=(",", ":")))
    assert dos_len <= 1400, f"dossier 超過 max_chars 上限：{dos_len} > 1400"
    dos_full = db_mod.build_debate_dossier(card_big, max_chars=12000)
    tricky_deb = {
        "stance": "同時引用 [e1, e99]",
        "bull": [{"point": "全形引用【e88】", "cite": "(e77)"}],
        "bear": [],
        "plain": {"nested": ["深層列表幽靈引用 [e66]"]},
    }
    aud = db_mod.audit_evidence_citations(tricky_deb, dos_full)
    assert aud["ok"] is False and {"e99", "e88", "e77", "e66"}.issubset(set(aud["unknown_ids"])), f"漏抓幽靈 ID：{aud}"
    print("PASS test_6_review_p1_p2_regressions")


if __name__ == "__main__":
    test_1_us_supply_chain_and_linkbase_segments()
    test_2_hrp_cvar_and_ledoit_wolf_invariants()
    test_3_evidence_store_and_spearman_ic_scorecard()
    test_4_data_health_card_and_share_isolation()
    test_5_filing_dates_and_revenue_chunked_sync()
    test_6_review_p1_p2_regressions()
    print("\nALL 6/6 UANALYZE 5.7 UPGRADE & REVIEW REGRESSION TESTS PASSED!")
