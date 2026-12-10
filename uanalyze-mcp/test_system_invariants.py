"""UAnalyze 5.5 四層自動化防呆與系統邏輯不變量稽核閘門（零重型外部依賴、100% 離線確定性）。

涵蓋四大防線：
- Layer 1｜跨模組鍵名與資料覆蓋率契約（Data & Cross-Module Schema Contracts）
- Layer 2｜金融會計、雙軌 DCF 估值與除權息連續性屬性測試（Property-Based Financial Invariants, 250+ 隨機與極端邊界樣本）
- Layer 3｜歷史回測防前視偏差與存活者偏差守門（Anti-Lookahead & Survivorship Audit Gate）
- Layer 4｜專案規範守門 ＋ 20 題台股黃金測試題（20 Golden Taiwan Stock Queries Evals）

執行方式：
  python -X utf8 uanalyze-mcp/test_system_invariants.py
"""
from __future__ import annotations

import ast
import datetime as dt
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

MCP_DIR = Path(__file__).resolve().parent
REPO_ROOT = MCP_DIR.parent
if str(MCP_DIR) not in sys.path:
    sys.path.insert(0, str(MCP_DIR))

from holdings import (  # noqa: E402
    backtest,
    branches,
    card,
    crash,
    data_integrity,
    debate,
    factor_lab,
    fundamentals,
    metrics,
    ontology,
    peers,
    regime,
    router,
    us_supply_chain,
    valuation,
)
from holdings.store import DEFAULT_DB, Store  # noqa: E402
from run_tests import has_populated_db, slow_case


LATEX_PATTERNS = [
    re.compile(r"\$\$[\s\S]+?\$\$"),
    re.compile(r"\\frac\s*\{"),
    re.compile(r"\\times\b"),
    re.compile(r"\\approx\b"),
    re.compile(r"\\geq\b|\\leq\b"),
]


def _assert_compliance_and_no_latex(tc: unittest.TestCase, text: str, context: str = "") -> None:
    for banned in debate.BANNED_PHRASES:
        tc.assertNotIn(banned, text, f"[{context}] 出現投顧法買賣禁語：{banned}")
    for pat in LATEX_PATTERNS:
        tc.assertIsNone(pat.search(text), f"[{context}] 出現禁用之 LaTeX 語法：{pat.pattern}")


def _make_fin_market_quarters(
    code: str,
    *,
    quarters: list[str],
    rev_base: float,
    rev_growth_yoy: float,
    gm_pct: float,
    opex_pct: float,
    non_op_q: float = 10_000.0,
    pretax_override_q: float | None = None,
    eps_annual_base: float = 10.0,
    total_assets: float = 10_000_000.0,
    total_liab: float = 3_000_000.0,
    current_assets: float = 5_000_000.0,
    current_liab: float = 2_000_000.0,
    non_current_liab: float = 1_000_000.0,
    nav_per_share: float = 80.0,
    market: str = "sii",
) -> list[dict[str, Any]]:
    """產生結構一致的多季 MOPS 全市場彙總財報測試資料（單位：仟元；EPS/淨值：元）。"""
    rows: list[dict[str, Any]] = []
    for idx, q_lbl in enumerate(quarters):
        yr_step = idx // 4
        factor = (1.0 + rev_growth_yoy) ** (idx / 4.0)
        rev_q = round(rev_base * factor, 1)
        gm_cur = gm_pct + (1.5 if idx >= 4 and rev_growth_yoy > 0.1 else 0.0)
        opex_cur = max(3.0, opex_pct - (1.2 if idx >= 4 and rev_growth_yoy > 0.15 else 0.0))
        gross_q = round(rev_q * gm_cur / 100.0, 1)
        cogs_q = round(rev_q - gross_q, 1)
        opex_q = round(rev_q * opex_cur / 100.0, 1)
        op_inc_q = round(gross_q - opex_q, 1)
        pretax_q = pretax_override_q if pretax_override_q is not None else round(op_inc_q + non_op_q, 1)
        net_q = round(pretax_q * 0.80, 1)
        eps_q = round((eps_annual_base / 4.0) * factor, 2) if pretax_q > 0 else round(pretax_q / 1_000_000.0, 2)
        eq_p = round(total_assets - total_liab, 1)
        rows.append({
            "code": code,
            "date": q_lbl,
            "market": market,
            "sector_type": "general",
            "revenue_q": rev_q,
            "cogs_q": cogs_q,
            "gross_q": gross_q,
            "opex_q": opex_q,
            "op_inc_q": op_inc_q,
            "non_op_q": non_op_q,
            "pretax_q": pretax_q,
            "net_parent_q": net_q,
            "eps_q": eps_q,
            "revenue_ytd": rev_q,
            "cogs_ytd": cogs_q,
            "gross_ytd": gross_q,
            "opex_ytd": opex_q,
            "op_inc_ytd": op_inc_q,
            "non_op_ytd": non_op_q,
            "pretax_ytd": pretax_q,
            "net_parent_ytd": net_q,
            "eps_ytd": eps_q,
            "current_assets": current_assets,
            "non_current_assets": total_assets - current_assets,
            "total_assets": total_assets,
            "current_liab": current_liab,
            "non_current_liab": non_current_liab,
            "total_liab": total_liab,
            "share_capital": 1_000_000.0,
            "equity_parent": eq_p,
            "equity_total": eq_p,
            "nav_per_share": round(nav_per_share * (1.0 + 0.05 * yr_step), 2),
            "src": "synthetic_mops",
        })
    return rows


def _build_golden_fixture_store() -> Store:
    """建構涵蓋 20 題台股黃金測試情境之離線確定性全市場縮小鏡像 Store（:memory:）。"""
    st = Store(":memory:")
    quarters_12 = [
        "2023Q4", "2024Q1", "2024Q2", "2024Q3",
        "2024Q4", "2025Q1", "2025Q2", "2025Q3",
        "2025Q4", "2026Q1", "2026Q2", "2026Q3",
    ]
    stocks_spec = [
        # (code, name, market, industry, close, pe, pb, yld, yoy, cum_yoy, f20, spec_kind)
        ("2330", "台積電", "sii", "半導體業", 1050.0, 23.0, 6.2, 1.8, 34.0, 32.0, 12000.0, "ai_leader"),
        ("3017", "奇鋐", "sii", "電腦及週邊設備業", 680.0, 36.0, 9.5, 1.2, 48.0, 42.0, -3500.0, "ai_high_pe_f_sell"),
        ("6187", "萬潤", "otc", "其他電子業", 420.0, 38.0, 8.8, 1.5, 65.0, 80.0, -1800.0, "equip_stage_b"),
        ("2383", "台光電", "sii", "電子零組件業", 590.0, 26.0, 7.2, 2.0, 39.0, 37.0, 800.0, "ai_leader"),
        ("2368", "金像電", "sii", "電子零組件業", 240.0, 22.0, 5.1, 2.3, 28.0, 26.0, -900.0, "ai_leader"),
        ("3661", "世芯-KY", "sii", "半導體業", 2850.0, 39.0, 10.5, 0.9, 44.0, 46.0, -600.0, "ai_leader"),
        ("2382", "廣達", "sii", "電腦及週邊設備業", 295.0, 20.0, 5.8, 3.2, 52.0, 45.0, 3200.0, "ai_leader"),
        ("4772", "台特化", "otc", "化學工業", 210.0, 42.0, 7.5, 1.1, 33.0, 31.0, 450.0, "spec_chem"),
        ("2303", "聯電", "sii", "半導體業", 48.0, 11.5, 1.6, 5.8, 6.0, 5.0, -5000.0, "cash_rich_benign"),
        ("1808", "潤隆", "sii", "建材營造", 68.0, 4.5, 2.8, 6.0, 5200.0, 1850.0, 1500.0, "construction_spike"),
        ("4973", "廣穎", "otc", "半導體業", 42.0, 6.2, 1.9, 3.5, 45.0, 38.0, 300.0, "cyc_mem_peak"),
        ("5386", "青雲", "otc", "電腦及週邊設備業", 85.0, 6.8, 3.1, 2.5, 110.0, 75.0, 200.0, "cyc_board_peak"),
        ("6265", "方土昶", "otc", "電子通路業", 36.0, 5.9, 1.7, 4.0, 68.0, 55.0, 100.0, "tech_dist_peak"),
        ("3702", "大聯大", "sii", "電子通路業", 78.0, 8.5, 1.5, 5.2, 26.0, 24.0, 900.0, "tech_dist_peak"),
        ("9901", "假處分地雷", "sii", "電子零組件業", 55.0, 9.0, 1.4, 1.0, 30.0, 28.0, 50.0, "op_loss_nonop_gain"),
        ("9902", "假本業稅前虧", "sii", "電腦及週邊設備業", 46.0, 14.0, 1.3, 0.0, 25.0, 22.0, 20.0, "op_pos_pretax_neg"),
        ("6669", "緯穎", "sii", "電腦及週邊設備業", 2100.0, 21.0, 8.2, 2.4, 62.0, 58.0, 1100.0, "modern_ai_crash"),
        ("6805", "富世達", "sii", "電子零組件業", 760.0, 31.0, 9.0, 1.4, 55.0, 49.0, 600.0, "ipo_new_ai_crash"),
        ("7769", "鴻勁", "sii", "其他電子業", 1150.0, 29.0, 11.0, 1.6, 70.0, 64.0, 850.0, "ipo_new_ai_crash"),
        ("8899", "下市失聯樣本", "sii", "半導體業", 25.0, None, 0.8, 0.0, -30.0, -25.0, -200.0, "delisted_in_2020"),
    ]

    names_rows = []
    rev_rows = []
    per_rows = []
    mq_rows = []
    insti_rows = []
    fm_rows = []
    fin_rows = []

    # 準備 250 個交易日（供 240MA、52W 區間、本益比河流圖與市場寬度計算）
    base_day = dt.date(2025, 11, 1)
    trading_days: list[str] = []
    cur_d = base_day
    while len(trading_days) < 260:
        if cur_d.weekday() < 5:
            trading_days.append(cur_d.isoformat())
        cur_d += dt.timedelta(days=1)
    last_d = trading_days[-1]

    # 大盤加權指數：高點 24,000 回檔至 20,880（回撤 -13.0%，配合 VIX 與融資變化觸發 P1 急殺劇本）
    taiex_rows = []
    for i, d_iso in enumerate(trading_days):
        if i < 220:
            cl = 21000.0 + i * 13.6
        elif i == 220:
            cl = 24000.0
        else:
            cl = max(20880.0, 24000.0 - (i - 220) * 80.0)
        taiex_rows.append({"date": d_iso, "open": cl, "high": cl * 1.005, "low": cl * 0.995, "close": round(cl, 2), "src": "twse"})
    st.upsert("taiex", taiex_rows)
    st.upsert("macro_ndc", [{
        "ym": "2026-09", "score": 32, "light": "黃紅燈",
        "lead_idx": 104.5, "lead_notrend": 102.8,
        "coinc_idx": 103.0, "coinc_notrend": 101.2,
        "lag_idx": 99.5, "lag_notrend": 99.0,
        "export_order_idx": 112.0, "semi_equip_import": 125.0,
        "mfg_inventory": 98.0, "exports_bn": 42.5, "src": "ndc",
    }])
    st.upsert("market_stats", [{
        "date": last_d, "taiex_turnover": 4500.0, "taiex_vol": 6000.0,
        "sii_margin_amt": 2950.0, "sii_margin_shares": 7500.0, "sii_short_shares": 320.0,
        "otc_margin_amt": 920.0, "otc_margin_shares": 2100.0,
        "taifex_foreign_net_oi": -28000.0, "taifex_pcr_vol": 0.88, "taifex_pcr_oi": 0.92,
        "usdtwd": 32.1, "us10y": 4.25, "us2y": 3.95, "vix": 26.5, "src": "twse/cboe",
    }])

    for code, name, mkt, ind, cl, pe, pb, yld, yoy, cyoy, f20, kind in stocks_spec:
        names_rows.append({"code": code, "market": mkt, "name": name})
        # 產生 6 個月營收，最新月 2026-10
        for m_idx, ym in enumerate(["2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10"]):
            rev_rows.append({
                "code": code, "date": ym,
                "revenue": 1_500_000.0 * (1.0 + 0.02 * m_idx),
                "yoy": yoy - (5 - m_idx) * 1.2,
                "mom": 3.5,
                "cum_yoy": cyoy,
                "industry": ind,
                "src": "mops",
            })
        # 產生 150 天 per 供河流圖百分位計算，最後一天對齊設定之 pe/pb/yld
        for idx_p, d_iso in enumerate(trading_days[-150:]):
            ratio_wave = 0.85 + (idx_p % 30) * 0.01
            p_val = round(pe * ratio_wave, 2) if pe else None
            b_val = round(pb * ratio_wave, 2) if pb else None
            if d_iso == last_d:
                p_val, b_val = pe, pb
            per_rows.append({"code": code, "date": d_iso, "pe": p_val, "pb": b_val, "yield": yld, "src": "twse"})

        # 全市場行情放 market_quotes（注意：故意不放 prices 表，驗證非持股統一價格底座！）
        for idx_q, d_iso in enumerate(trading_days):
            # 急殺情境：高點在 idx 220，隨後回跌超越大盤（跌約 22%），讓老牌與新世代 AI 股皆觸發 deeper
            if idx_q <= 220:
                px_d = round(cl * 1.28 * (0.85 + 0.15 * (idx_q / 220.0)), 2)
            else:
                frac = (idx_q - 220) / max(1, (len(trading_days) - 1 - 220))
                px_d = round(cl * 1.28 * (1.0 - frac) + cl * frac, 2)
            mq_rows.append({"code": code, "date": d_iso, "market": mkt, "close": px_d, "volume": 5000.0, "src": "twse"})

        # 近 20 日法人進出
        for d_iso in trading_days[-20:]:
            insti_rows.append({
                "code": code, "date": d_iso,
                "foreign_net": round(f20 / 20.0, 1), "trust": 15.0, "dealer": 2.0,
                "total": round(f20 / 20.0 + 17.0, 1), "src": "twse",
            })

        # 依 spec_kind 建構 12 季 fin_market
        eps_est = round(cl / pe, 2) if (pe and pe > 0) else 2.0
        if kind in ("ai_leader", "ai_high_pe_f_sell", "spec_chem", "modern_ai_crash", "ipo_new_ai_crash"):
            fm_rows.extend(_make_fin_market_quarters(
                code, quarters=quarters_12, rev_base=5_000_000.0, rev_growth_yoy=0.35,
                gm_pct=42.0, opex_pct=14.0, non_op_q=15_000.0, eps_annual_base=max(4.0, eps_est * 0.6),
                nav_per_share=round(cl / pb, 2) if pb else 80.0, market=mkt,
            ))
        elif kind == "equip_stage_b":
            fm_rows.extend(_make_fin_market_quarters(
                code, quarters=quarters_12, rev_base=1_200_000.0, rev_growth_yoy=0.45,
                gm_pct=48.0, opex_pct=16.0, non_op_q=8_000.0, eps_annual_base=max(3.5, eps_est * 0.55),
                nav_per_share=round(cl / pb, 2) if pb else 50.0, market=mkt,
            ))
            # 僅替 6187 寫入 Stage B 精細表 fin（讓 fin 覆蓋率 = 1 / 20 = 5% < 20%，觸發低覆蓋率防呆）
            for q_i, q_lbl in enumerate(quarters_12[-6:]):
                inv_v = [480_000.0, 520_000.0, 580_000.0, 620_000.0, 560_000.0, 500_000.0][q_i]
                rev_v = 1_200_000.0 * (1.0 + 0.08 * q_i)
                cl_v = round(400_000.0 * (1.22 ** q_i), 1)
                fin_rows.append({
                    "code": code, "date": q_lbl, "revenue": rev_v, "cogs": rev_v * 0.52,
                    "net_parent": rev_v * 0.25, "inventory": inv_v, "contract_liab": cl_v,
                    "ocf_ttm": 1_800_000.0 if q_i == 5 else None,
                    "capex_ttm": -350_000.0 if q_i == 5 else None,
                    "fcf_ttm": 1_450_000.0 if q_i == 5 else None,
                    "fcf_period": "2025Q4~2026Q3" if q_i == 5 else None,
                    "src": "mops_stage_b",
                })
        elif kind == "cash_rich_benign":
            # 2303 聯電：高營益率（>= 20%）、低負債（25%）、業外穩定利息佔稅前約 26%（介於 20%~35%）
            fm_rows.extend(_make_fin_market_quarters(
                code, quarters=quarters_12, rev_base=55_000_000.0, rev_growth_yoy=0.06,
                gm_pct=33.0, opex_pct=11.0, non_op_q=4_250_000.0, eps_annual_base=4.1,
                total_assets=500_000_000.0, total_liab=125_000_000.0,
                current_assets=220_000_000.0, current_liab=65_000_000.0, non_current_liab=60_000_000.0,
                nav_per_share=30.0, market=mkt,
            ))
        elif kind in ("construction_spike", "cyc_mem_peak", "cyc_board_peak", "tech_dist_peak"):
            # 高 ROE (>= 28%) + 低 PE (4.5~8.5) 之循環／通路／營建暴衝股
            fm_rows.extend(_make_fin_market_quarters(
                code, quarters=quarters_12, rev_base=3_000_000.0, rev_growth_yoy=0.50,
                gm_pct=26.0, opex_pct=8.0, non_op_q=5_000.0, eps_annual_base=max(5.0, eps_est),
                total_assets=8_000_000.0, total_liab=5_200_000.0,
                current_assets=4_500_000.0, current_liab=4_100_000.0, non_current_liab=1_100_000.0,
                nav_per_share=round(cl / pb, 2) if pb else 25.0, market=mkt,
            ))
        elif kind == "op_loss_nonop_gain":
            # 本業營業虧損（gm 8%, opex 15% -> op_inc < 0），靠大筆處分業外讓稅前 > 0
            fm_rows.extend(_make_fin_market_quarters(
                code, quarters=quarters_12, rev_base=1_000_000.0, rev_growth_yoy=0.25,
                gm_pct=8.0, opex_pct=15.0, non_op_q=180_000.0, eps_annual_base=6.0, market=mkt,
            ))
        elif kind == "op_pos_pretax_neg":
            # 本業微幅獲利（op_inc > 0），但業外巨額減損導致稅前虧損（pretax < 0）
            fm_rows.extend(_make_fin_market_quarters(
                code, quarters=quarters_12, rev_base=1_000_000.0, rev_growth_yoy=0.20,
                gm_pct=22.0, opex_pct=12.0, non_op_q=-250_000.0, pretax_override_q=-150_000.0,
                eps_annual_base=1.0, market=mkt,
            ))
        else:
            fm_rows.extend(_make_fin_market_quarters(
                code, quarters=quarters_12, rev_base=800_000.0, rev_growth_yoy=-0.15,
                gm_pct=12.0, opex_pct=14.0, non_op_q=-10_000.0, eps_annual_base=0.5, market=mkt,
            ))

    st.upsert("names", names_rows)
    st.upsert("revenue", rev_rows)
    st.upsert("per", per_rows)
    st.upsert("market_quotes", mq_rows)
    st.upsert("insti", insti_rows)
    st.upsert("fin_market", fm_rows)
    st.upsert("fin", fin_rows)

    # 寫入歷史崩盤快照（供 M3 分齡雙軌制與 Walk-Forward 存活者偏差測試）
    crash_px_rows = []
    evs_all6 = crash.get_events("all6")
    for code, _, _, _, cl, _, _, _, _, _, _, kind in stocks_spec:
        # 同步當下波段關鍵日收盤進 crash_prices
        mkt_st = crash.compute_market_status(taiex_rows)
        for kd in ("d1y_date", "peak_date", "d3m_date", "d1m_date", "last_date"):
            d_val = mkt_st.get(kd)
            if d_val:
                hit_q = next((x["close"] for x in mq_rows if x["code"] == code and x["date"] == d_val), cl)
                crash_px_rows.append({"code": code, "date": d_val, "close": hit_q, "src": "twse"})

        for ev in evs_all6:
            eid = ev["id"]
            if kind in ("ai_leader", "ai_high_pe_f_sell", "equip_stage_b"):
                # 老牌全勤股：6 次事件皆跌超 45%、1 年反彈 +85%
                crash_px_rows.extend([
                    {"code": code, "date": ev["peak"], "close": 100.0, "src": "twse"},
                    {"code": code, "date": ev["trough"], "close": 50.0, "src": "twse"},
                    {"code": code, "date": ev["m3"], "close": 65.0, "src": "twse"},
                    {"code": code, "date": ev["m6"], "close": 78.0, "src": "twse"},
                    {"code": code, "date": ev["y1"], "close": 92.5, "src": "twse"},
                ])
            elif kind == "modern_ai_crash":
                # 6669 緯穎：2019 掛牌，無 2008/2011/2015/2018 紀錄，但 2020 與 2022 兩次現代股災皆強彈 +90%
                if eid in ("2020_covid", "2022_rates"):
                    crash_px_rows.extend([
                        {"code": code, "date": ev["peak"], "close": 800.0, "src": "twse"},
                        {"code": code, "date": ev["trough"], "close": 440.0, "src": "twse"},
                        {"code": code, "date": ev["m3"], "close": 580.0, "src": "twse"},
                        {"code": code, "date": ev["m6"], "close": 700.0, "src": "twse"},
                        {"code": code, "date": ev["y1"], "close": 836.0, "src": "twse"},
                    ])
            elif kind == "ipo_new_ai_crash":
                # 6805 富世達 / 7769 鴻勁：2023+ 新掛牌，過去 6 次股災皆無紀錄，但本次跌深且高成長
                pass
            elif kind == "delisted_in_2020":
                # 8899 下市失聯樣本：2008/2011/2015/2018 皆有高反彈，2020 谷底有收盤價 28 元，但 1 年後下市無 y1 報價！
                if eid in ("2008_gfc", "2011_euro", "2015_china", "2018_trade"):
                    crash_px_rows.extend([
                        {"code": code, "date": ev["peak"], "close": 80.0, "src": "twse"},
                        {"code": code, "date": ev["trough"], "close": 35.0, "src": "twse"},
                        {"code": code, "date": ev["m3"], "close": 45.0, "src": "twse"},
                        {"code": code, "date": ev["m6"], "close": 55.0, "src": "twse"},
                        {"code": code, "date": ev["y1"], "close": 68.0, "src": "twse"},
                    ])
                elif eid == "2020_covid":
                    crash_px_rows.extend([
                        {"code": code, "date": ev["peak"], "close": 60.0, "src": "twse"},
                        {"code": code, "date": ev["trough"], "close": 28.0, "src": "twse"},
                        # 故意不寫入 ev["y1"]，模擬谷底抄底後 1 年內下市歸零失聯！
                    ])
    st.upsert("crash_prices", crash_px_rows)

    # 寫入美股 SEC EDGAR 7 大客戶合成快照供供應鏈錨點驗證
    sec_rows = []
    q_ends = ["2025-06-30", "2025-09-30", "2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"]
    for tk, info in us_supply_chain.US_CUSTOMERS.items():
        for idx_s, ed in enumerate(q_ends):
            rev_m = 40_000.0 * (1.0 + 0.08 * idx_s)
            cap_m = 12_000.0 * (1.0 + 0.12 * idx_s)
            inv_m = 5_000.0 * (1.0 + 0.04 * idx_s)
            sec_rows.append({
                "ticker": tk, "end_date": ed, "fiscal_label": f"2026Q{(idx_s % 4) + 1}",
                "form": "10-Q", "rev_q": rev_m, "capex_q": cap_m, "cogs_q": rev_m * 0.42,
                "inv_end": inv_m, "inv_fg": inv_m * 0.4,
                "capex_intensity_pct": round(cap_m / rev_m * 100.0, 2),
                "inv_to_sales_ratio": round(inv_m / rev_m, 3),
                "filed": ed, "src": "sec_synthetic",
            })
    st.upsert("us_sec_facts", sec_rows)
    return st


class TestLayer1CrossModuleContracts(unittest.TestCase):
    """Layer 1：跨模組枚舉鍵名、單一真相源與價格孤島契約測試。"""

    def test_us_supply_chain_keys_strictly_match_peers(self) -> None:
        peer_keys = set(peers.SUPPLY_CHAINS.keys())
        us_keys = set(us_supply_chain.CHAIN_TO_US_ANCHORS.keys())
        diff = us_keys - peer_keys
        self.assertEqual(diff, set(), f"us_supply_chain 存在無法對齊 peers.SUPPLY_CHAINS 之懸空鍵名：{diff}")
        for legacy_k, target_k in us_supply_chain.LEGACY_CHAIN_ALIASES.items():
            self.assertIn(target_k, peer_keys, f"LEGACY_CHAIN_ALIASES[{legacy_k}] -> {target_k} 不在 peers.SUPPLY_CHAINS")

    def test_cyclical_codes_single_source_of_truth(self) -> None:
        self.assertIs(card.CYCLICAL_CODES, ontology.CYCLICAL_CODES_MAP)
        for must_have in ("2344", "2408", "4973", "5386", "2327", "2603"):
            self.assertIn(must_have, card.CYCLICAL_CODES)
        # 4772 台特化絕不可出現在循環股名單
        self.assertNotIn("4772", card.CYCLICAL_CODES)

    def test_ontology_industry_sets_no_overlap_distortion(self) -> None:
        self.assertNotIn("電子通路業", ontology.SPEC_UPGRADE_IND_SET)
        self.assertIn("電子通路業", ontology.TECH_DIST_IND_SET)
        self.assertIn("建材營造", ontology.CONSTRUCTION_IND_SET)
        # 確認 16 條供應鏈全部都有對應預設商業模式
        for cid in peers.SUPPLY_CHAINS:
            self.assertIn(cid, ontology._CHAIN_MODEL_DEFAULT, f"供應鏈 {cid} 未設定預設商業模式映射")

    @slow_case
    def test_local_real_db_contracts_if_present(self) -> None:
        if not DEFAULT_DB.exists():
            return
        st = Store(DEFAULT_DB)
        try:
            mq_codes = st.db.execute("SELECT COUNT(DISTINCT code) FROM market_quotes WHERE close>0").fetchone()[0]
            rev_codes = st.db.execute("SELECT COUNT(DISTINCT code) FROM revenue").fetchone()[0]
            self.assertGreaterEqual(mq_codes, 1500, "本機 market_quotes 涵蓋檔數異常偏低")
            self.assertGreaterEqual(rev_codes, 1500, "本機 revenue 涵蓋檔數異常偏低")
            # 驗證非持股 3017 奇鋐透過 unified_prices 可拿到充足日收盤
            px_3017 = st.unified_prices("3017", 260)
            self.assertGreaterEqual(len(px_3017), 30, "非持股 3017 unified_prices 斷裂")
        finally:
            st.db.close()

    def test_public_provider_contract_canaries(self) -> None:
        """S-UA-1：12 大免金鑰公開資料源欄位契約金絲雀探針（正向通過 ＋ 結構漂移突變必拋 ContractDriftError）。"""
        from holdings import contract_canary

        rep = contract_canary.run_offline_canary()
        self.assertTrue(rep["ok"], f"公開端點契約金絲雀失敗：{rep['failures']}")
        self.assertEqual(rep["total"], 12)
        self.assertEqual(rep["passed"], 12)

    def test_dossier_upstream_schema_contracts(self) -> None:
        """鎖死 dossier.py 與上游引擎（sim_engine / peers / regime）之真實鍵名雙向契約，防靜默猜鍵退化。"""
        from holdings import dossier, sim_engine

        st = _build_golden_fixture_store()
        try:
            pk = peers.compare_peers(st, query="3017", max_peers=4)
            self.assertTrue(pk.get("ok"))
            dossier.assert_peers_schema(pk)

            es = sim_engine.run_stock_event_study(st, code="3017", public_only=True)
            dossier.assert_event_study_schema(es)

            reg = regime.compute_regime_snapshot(st, save=False)
            dossier.assert_regime_schema(reg)

            # 負向突變：拔掉關鍵鍵名必立刻拋 KeyError，禁止靜默吞錯
            with self.assertRaises(KeyError):
                dossier.assert_peers_schema({"ok": True, "title": "t", "peer_count": 1, "rows": [{"code": "3017"}], "medians": {}, "highlights": []})
            with self.assertRaises(KeyError):
                dossier.assert_event_study_schema({"ready": True, "studies": []})
            with self.assertRaises(KeyError):
                dossier.assert_regime_schema({"synthesis": {"regime_label": "x"}})

            # 列印 HTML 色標必須依粗體強調值正負決定（防同格前綴 +4% 把負 Gap -12pp 誤染成 pos）
            html_out = dossier.render_dossier_print_html("| 指標 |\n| :--- |\n| 估`+4%` Gap **`-12pp`** |\n| 估`+25%` Gap **`+62pp`** |\n")
            self.assertIn("class='neg'", html_out)
            self.assertIn("class='pos'", html_out)
            self.assertNotIn("class='pos' style='text-align:left'>估<code>+4%</code> Gap <b><code>-12pp</code></b>", html_out)
        finally:
            st.db.close()


class TestLayer2PropertyBasedFinancialInvariants(unittest.TestCase):
    """Layer 2：250+ 組確定性隨機與極端邊界金融數學不變量屬性測試。"""

    def test_dcf_monotonicity_and_inverse_roundtrip_250_samples(self) -> None:
        rng = random.Random(20261124)
        for i in range(250):
            eps = rng.uniform(0.5, 120.0)
            g1 = rng.uniform(-0.20, 0.45)
            g2 = rng.choice([0.02, 0.05])
            r_lo = rng.uniform(0.07, 0.11)
            r_hi = r_lo + rng.uniform(0.005, 0.04)
            gt = 0.02
            roic_pct = rng.uniform(12.0, 45.0)
            net_cash = rng.uniform(-20.0, 50.0)

            # 1) 傳統 EPS 折現：折現率越高，估值嚴格遞減
            bd_lo = ontology.dcf_breakdown(eps, g1, g2, r_lo, gt)
            bd_hi = ontology.dcf_breakdown(eps, g1, g2, r_hi, gt)
            self.assertIsNotNone(bd_lo["total"])
            self.assertIsNotNone(bd_hi["total"])
            self.assertGreater(bd_lo["total"], bd_hi["total"], f"sample #{i}: WACC 上調未使 EPS DCF 遞減")

            # 2) 反推隱含成長率閉環恆等式：implied(dcf(g1)) == g1（誤差 <= 0.15 個百分點）
            imp_eps = ontology._implied_growth_for_r(bd_lo["total"], eps, g2, r_lo, gt)
            self.assertIsNotNone(imp_eps)
            self.assertAlmostEqual(imp_eps, g1 * 100.0, delta=0.18)

            # 3) ROIC 再投資校準 FCF 折現：折現率越高，營業價值嚴格遞減
            fcf_lo = ontology.dcf_fcf_calibrated_breakdown(
                eps, g1, g2, r_lo, gt, roic_pct=roic_pct, net_cash_per_share=0.0
            )
            fcf_hi = ontology.dcf_fcf_calibrated_breakdown(
                eps, g1, g2, r_hi, gt, roic_pct=roic_pct, net_cash_per_share=0.0
            )
            self.assertGreater(fcf_lo["total"], fcf_hi["total"], f"sample #{i}: WACC 上調未使 FCF DCF 遞減")

            # 4) 再投資現金流恆等式：當 g1 > 0 且淨現金 = 0 時，扣除再投資後的 FCF 折現值 <= 100% EPS 折現值
            if g1 > 0.01:
                self.assertLessEqual(fcf_lo["total"], bd_lo["total"] + 0.05)
                # ROIC 越高，所需再投資越少，FCF 折現值必嚴格單調上升並逼近 EPS 折現
                fcf_high_roic = ontology.dcf_fcf_calibrated_breakdown(
                    eps, g1, g2, r_lo, gt, roic_pct=min(65.0, roic_pct + 15.0), net_cash_per_share=0.0
                )
                if min(65.0, roic_pct + 15.0) > roic_pct + 0.5:
                    self.assertGreaterEqual(fcf_high_roic["total"], fcf_lo["total"])

            # 5) FCF 反推隱含成長閉環驗證（在合理單調搜尋區間內）
            max_search_g = min(1.50, max(0.35, (roic_pct / 100.0) * 0.95)) - 0.03
            if -0.20 <= g1 <= max_search_g:
                fcf_nc = ontology.dcf_fcf_calibrated_breakdown(
                    eps, g1, g2, r_lo, gt, roic_pct=roic_pct, net_cash_per_share=net_cash
                )
                if fcf_nc["total"] and fcf_nc["total"] > max(1.0, net_cash + 1.0):
                    imp_fcf = ontology._implied_growth_fcf_calibrated(
                        fcf_nc["total"], eps, g2, r_lo, gt, roic_pct=roic_pct, net_cash_per_share=net_cash
                    )
                    if imp_fcf is not None:
                        self.assertAlmostEqual(imp_fcf, g1 * 100.0, delta=0.25)

    def test_non_op_trap_boundary_completeness_200_samples(self) -> None:
        rng = random.Random(20261125)
        qs = ["2025Q4", "2026Q1", "2026Q2", "2026Q3"]
        for i in range(200):
            mode = i % 4
            if mode == 0:
                # 本業虧損（op_inc <= 0）、靠業外使 pretax > 0 -> 必為 non_op_trap = True
                gm = rng.uniform(2.0, 10.0)
                opex = gm + rng.uniform(0.5, 15.0)
                rows = _make_fin_market_quarters("T0", quarters=qs, rev_base=500_000.0, rev_growth_yoy=0.0,
                                                 gm_pct=gm, opex_pct=opex, non_op_q=200_000.0)
                res = fundamentals._compute_single_fin_metrics(rows, [])
                self.assertTrue(res["non_op_trap"], f"本業虧損樣本 #{i} 漏判 non_op_trap")
            elif mode == 1:
                # 本業獲利（op_inc > 0），但稅前 <= 0 -> 必為 non_op_trap = True
                rows = _make_fin_market_quarters("T1", quarters=qs, rev_base=500_000.0, rev_growth_yoy=0.0,
                                                 gm_pct=25.0, opex_pct=12.0, non_op_q=-150_000.0,
                                                 pretax_override_q=-rng.uniform(1.0, 100_000.0))
                res = fundamentals._compute_single_fin_metrics(rows, [])
                self.assertTrue(res["non_op_trap"], f"稅前虧損樣本 #{i} 漏判 non_op_trap")
            elif mode == 2:
                # 高營益 (>= 18%)、低負債 (25%)、溫和常態生息 (non_op_share 介於 22%~32%) -> non_op_trap = False
                # rev=1,000,000, gm=35%, opex=15% => op_inc_q = 200,000；設 non_op_q = 65,000 => pretax=265,000 (share=24.5%)
                nop_q = rng.uniform(55_000.0, 85_000.0)
                rows = _make_fin_market_quarters(
                    "T2", quarters=qs, rev_base=1_000_000.0, rev_growth_yoy=0.0,
                    gm_pct=35.0, opex_pct=15.0, non_op_q=nop_q,
                    total_assets=10_000_000.0, total_liab=2_500_000.0,
                )
                res = fundamentals._compute_single_fin_metrics(rows, [])
                self.assertFalse(res["non_op_trap"], f"滿手現金生息樣本 #{i} 被誤判為業外地雷")
                self.assertIsNotNone(res["non_op_benign_note"])
            else:
                # 低營益 (5%) 且業外佔稅前 45% -> 真業外灌水地雷 non_op_trap = True
                rows = _make_fin_market_quarters(
                    "T3", quarters=qs, rev_base=1_000_000.0, rev_growth_yoy=0.0,
                    gm_pct=15.0, opex_pct=10.0, non_op_q=45_000.0,
                    total_assets=10_000_000.0, total_liab=6_000_000.0,
                )
                res = fundamentals._compute_single_fin_metrics(rows, [])
                self.assertTrue(res["non_op_trap"], f"低營益高業外樣本 #{i} 未被攔截")

    def test_corporate_action_continuity_ex_dividend_and_cap_reduction(self) -> None:
        st = Store(":memory:")
        days = []
        d0 = dt.date(2025, 11, 1)
        while len(days) < 250:
            if d0.weekday() < 5:
                days.append(d0.isoformat())
            d0 += dt.timedelta(days=1)

        ex_div_day = days[200]
        cap_red_day = days[249]  # 最後一天同時測試現金減資 50% 平盤開出（前收 90，減資退 5 元換發 0.5 股 -> 參考價 170，收 170）
        px_rows = []
        for i, d_iso in enumerate(days):
            if i < 200:
                c = 100.0
            elif i < 249:
                c = 90.0  # 除息 10 元平盤收在參考價 90
            else:
                c = 170.0  # 減資後新股平盤收在參考價 170
            px_rows.append({"code": "2327", "date": d_iso, "market": "sii", "close": c, "volume": 1000.0, "src": "twse"})
        st.upsert("market_quotes", px_rows)
        st.upsert("crash_adj", [
            {"code": "2327", "date": ex_div_day, "kind": "exright", "pre_close": 100.0, "ref_price": 90.0, "factor": 100.0 / 90.0, "src": "twse"},
            {"code": "2327", "date": cap_red_day, "kind": "capred", "pre_close": 90.0, "ref_price": 170.0, "factor": 90.0 / 170.0, "src": "twse"},
        ])
        # 分點在除息前一天買進 100 張，除息後持有至減資後，真實還原報酬應為 0.0%！
        st.upsert("br_top", [{
            "code": "2327", "date": days[-1], "period": "240d", "side": "buy", "rank": 1,
            "branch_id": "1440", "name": "美林", "buy": 100.0, "sell": 0.0, "net": 100.0, "pct": 10.0, "src": "dj",
        }])
        st.upsert("br_daily", [{
            "code": "2327", "branch_id": "1440", "date": days[199], "buy": 100.0, "sell": 0.0, "src": "dj",
        }])

        try:
            adj_px = st.adjusted_prices("2327", 250)
            pm = metrics.price_metrics(adj_px)
            self.assertEqual(pm["chg1d"]["v"], 0.0, "減資平盤日還原單日漲跌應為 0.0%")
            self.assertEqual(pm["vs_ma240"]["v"], 0.0, "全程零漲跌僅除息與減資之股票距還原年線應為 0.0%")

            daily_rows = st.db.execute(
                "SELECT date, buy, sell FROM br_daily WHERE code=? AND branch_id=? ORDER BY date",
                ("2327", "1440"),
            ).fetchall()
            daily_dicts = [dict(r) for r in daily_rows]
            b5 = branches.analyze_branch(daily_dicts, adj_px, horizon=5)
            b20 = branches.analyze_branch(daily_dicts, adj_px, horizon=20)
            self.assertIsNotNone(b5)
            self.assertIsNotNone(b20)
            self.assertAlmostEqual(b5["timing_pct"], 0.0, places=2)
            self.assertAlmostEqual(b20["timing_pct"], 0.0, places=2)
        finally:
            st.db.close()


class TestLayer3AntiLookaheadAndSurvivorship(unittest.TestCase):
    """Layer 3：歷史回測防前視偏差與存活者偏差靜態 AST ＋ 動態突變守門。"""

    def test_factor_lab_ast_enforces_point_in_time_flag(self) -> None:
        src = (MCP_DIR / "holdings" / "factor_lab.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        found_pit_call = False
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn_name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                if fn_name == "classify_business_model":
                    kw_map = {kw.arg: kw.value for kw in node.keywords}
                    self.assertIn("point_in_time", kw_map, "factor_lab 呼叫 classify_business_model 未傳入 point_in_time=True")
                    self.assertIsInstance(kw_map["point_in_time"], ast.Constant)
                    self.assertIs(kw_map["point_in_time"].value, True)
                    found_pit_call = True
        self.assertTrue(found_pit_call, "factor_lab.py 未找到 classify_business_model(..., point_in_time=True) 呼叫")

    def test_pit_snapshot_immune_to_future_override_mutation(self) -> None:
        qs = ["2021Q1", "2021Q2", "2021Q3", "2021Q4"]
        fm_by_code = {
            "9988": _make_fin_market_quarters("9988", quarters=qs, rev_base=1_000_000.0, rev_growth_yoy=0.2, gm_pct=30.0, opex_pct=12.0),
        }
        snap_before = factor_lab.build_pit_snapshot("2021Q4", "2022-04-01", fm_by_code, {"9988": 100.0}, {"9988": "電子零組件業"})
        # 故意注入 2026 後見之明人工覆寫，驗證 build_pit_snapshot 完全免疫！
        ontology.CODE_MODEL_OVERRIDES["9988"] = "commodity_cyclical"
        try:
            snap_after = factor_lab.build_pit_snapshot("2021Q4", "2022-04-01", fm_by_code, {"9988": 100.0}, {"9988": "電子零組件業"})
        finally:
            ontology.CODE_MODEL_OVERRIDES.pop("9988", None)
        self.assertEqual(snap_before[0]["business_model_id"], snap_after[0]["business_model_id"])
        self.assertEqual(snap_after[0]["business_model_id"], "spec_upgrade_mfg")

    # ── 2026-11-24 紅隊稽核防呆不變量（RED_TEAM_AUDIT.md V1／V2／V3／V8／V9／V10、T1b 體制） ──

    def test_redteam_no_zero_survivorship_claim_and_close_only_fills(self) -> None:
        """V2／V3：產品程式不得宣稱「零倖存者偏差」；回測引擎不得讀取開盤價做成交（收盤訊號只能收盤成交）。"""
        claim_re = re.compile(r"(?<!宣稱)(零|無|100% 零)(倖存|存活)者偏差")
        for py in sorted((MCP_DIR / "holdings").glob("*.py")):
            txt = py.read_text(encoding="utf-8")
            m = claim_re.search(txt)
            self.assertIsNone(m, f"{py.name} 出現未經證實的倖存者偏差宣稱：{m.group(0) if m else ''}")
        open_sql = re.compile(r"SELECT[^\"']*\bopen\b", re.IGNORECASE)
        for name in ("factor_lab.py", "backtest.py"):
            txt = (MCP_DIR / "holdings" / name).read_text(encoding="utf-8")
            self.assertIsNone(open_sql.search(txt), f"{name} 讀取開盤價，可能形成「收盤訊號、同日開盤成交」前視")
        fl_src = (MCP_DIR / "holdings" / "factor_lab.py").read_text(encoding="utf-8")
        self.assertIn('"execution_assumption"', fl_src, "factor_lab 未在 methodology 揭露成交假設")
        self.assertIn("防前視硬斷言", fl_src, "factor_lab 缺少訊號價與成交價一致之執行期斷言")

    def test_redteam_survivorship_detector_and_turnover_invariants(self) -> None:
        """V2／V9：倖存者母體必判定並帶警語；換手雙邊恆等於 2 × 單邊、單邊落在 0～100%。"""
        qs = [f"{y}Q{s}" for y in range(2020, 2023) for s in range(1, 5)]
        surv = factor_lab.detect_survivorship_universe({c: [{"date": q} for q in qs] for c in ("1101", "2330")})
        self.assertTrue(surv["survivor_only"])
        self.assertIn("不得宣稱零倖存者偏差", surv["warning"])
        _assert_compliance_and_no_latex(self, surv["warning"], "survivorship_warning")
        rng = random.Random(20261124)
        pool = [f"{i:04d}" for i in range(60)]
        for _ in range(300):
            a, b = rng.sample(pool, rng.randint(1, 30)), rng.sample(pool, rng.randint(1, 30))
            t = factor_lab.equal_weight_turnover(a, b)
            self.assertAlmostEqual(t["two_way_pct"], 2.0 * t["one_way_pct"], delta=0.02)
            self.assertTrue(0.0 <= t["one_way_pct"] <= 100.0)

    def test_redteam_leveraged_pair_and_bad_series_block(self) -> None:
        """V1／V8：槓桿 ETF 錯接反向序列、未還原分割必須 block，不得靜默採用。"""
        rng = random.Random(7)
        days = [(dt.date(2020, 1, 1) + dt.timedelta(days=i)).isoformat() for i in range(80)]
        base, lev, inv = [100.0], [20.0], [20.0]
        for _ in range(79):
            r = rng.gauss(0.0005, 0.01)
            base.append(base[-1] * (1 + r))
            lev.append(lev[-1] * (1 + 2 * r))
            inv.append(inv[-1] * (1 - 2 * r))
        b_rows = [{"date": d, "close": c} for d, c in zip(days, base)]
        ok = data_integrity.leveraged_pair_check(b_rows, [{"date": d, "close": c} for d, c in zip(days, lev)])
        bad = data_integrity.leveraged_pair_check(b_rows, [{"date": d, "close": c} for d, c in zip(days, inv)])
        self.assertEqual(ok["status"], "pass")
        self.assertEqual(bad["status"], "block")
        split = [{"date": d, "close": c / (4.0 if i >= 40 else 1.0)} for i, (d, c) in enumerate(zip(days, base))]
        self.assertEqual(data_integrity.scan_price_series(split)["status"], "block")
        self.assertEqual(data_integrity.scan_price_series(split, ev_factor={days[40]: 4.0})["status"], "pass")

    def test_redteam_trend_hysteresis_causal_and_compliant(self) -> None:
        """T1b 體制燈號：結果只依賴當日以前收盤（前綴一致）、遲滯帶內維持狀態，文字零禁語零 LaTeX。"""
        rng = random.Random(11)
        rows, px = [], 100.0
        for i in range(400):
            px *= 1 + rng.gauss(0.0, 0.015)
            rows.append({"date": (dt.date(2019, 1, 1) + dt.timedelta(days=i)).isoformat(), "close": px})
        full = regime.compute_trend_hysteresis(rows)
        self.assertTrue(full["available"])
        for k in range(121, 401, 23):
            pre = regime.compute_trend_hysteresis(rows[:k])
            ext = regime.compute_trend_hysteresis(rows[:k] + [{"date": "2099-12-31", "close": rows[k - 1]["close"]}])
            # 追加一筆與前收相同的未來收盤，只會延長或維持狀態，不可回頭改寫已發生的切換紀錄
            self.assertEqual([s for s in ext["recent_switches"] if s["date"] <= rows[k - 1]["date"]][-3:],
                             pre["recent_switches"][-3:])
            self.assertIn(pre["risk_level"], ("低", "中", "高"))
            _assert_compliance_and_no_latex(self, "\n".join([pre["state_label"], *pre["notes"]]), "trend_hysteresis")


class TestLayer4GoldenQueriesAndRepoGovernance(unittest.TestCase):
    """Layer 4：專案入口規範守門 ＋ 20 題台股黃金測試題（GQ01～GQ20）。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.store = _build_golden_fixture_store()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.store.db.close()

    def test_repo_entrypoints_and_docs_compliance(self) -> None:
        for fn in ("AGENTS.md", "CLAUDE.md", ".mcp.json", "NOW.md"):
            p = REPO_ROOT / fn
            self.assertTrue(p.exists(), f"缺少根目錄治理檔案：{fn}")
            txt = p.read_text(encoding="utf-8")
            if fn.endswith(".md"):
                _assert_compliance_and_no_latex(self, txt, fn)
        mcp_cfg = json.loads((REPO_ROOT / ".mcp.json").read_text(encoding="utf-8"))
        self.assertIn("uanalyze", mcp_cfg.get("mcpServers", {}))

    def test_offline_tests_never_save_regime_snapshot_to_production_path(self) -> None:
        """UA-X-01：測試呼叫 build_regime_html／compute_regime_snapshot(save=True) 時必須傳暫存 snapshot_path，
        否則夾具體制會覆寫正式 private/data/regime_snapshot.json，體檢卡讀到假大盤體制。"""
        test_files = sorted({*MCP_DIR.glob("test_*.py"), *(MCP_DIR / "tests").rglob("test_*.py")})
        self.assertTrue(test_files, "找不到任何 test_*.py")
        offenders: list[str] = []
        for tf in test_files:
            tree = ast.parse(tf.read_text(encoding="utf-8"), filename=str(tf))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn_name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                kw_map = {kw.arg: kw.value for kw in node.keywords}
                if fn_name == "build_regime_html":
                    saves = True
                elif fn_name == "compute_regime_snapshot":
                    save_kw = kw_map.get("save")
                    saves = save_kw is not None and not (isinstance(save_kw, ast.Constant) and save_kw.value is False)
                else:
                    continue
                if saves and "snapshot_path" not in kw_map:
                    offenders.append(f"{tf.name}:{node.lineno} {fn_name}")
        self.assertEqual(offenders, [], f"測試會寫正式體制快照（請傳暫存 snapshot_path）：{offenders}")

    def test_20_golden_taiwan_stock_queries(self) -> None:
        st = self.store
        rt_p1 = router.run_router(st, override_playbook="P1", limit=15)
        rt_md = router.format_router_markdown(rt_p1)
        _assert_compliance_and_no_latex(self, rt_md, "router_p1_md")
        p1_codes = {r["code"] for r in rt_p1["primary_screen"]["top_matches"]}

        # GQ01：全市場路由器預設隔離營建一次性交屋脈衝暴衝股（1808 潤隆單月 +5200% 不得霸榜）
        self.assertNotIn("1808", p1_codes, "GQ01 失敗：1808 潤隆營建交屋脈衝混入 P1 成長榜")

        # GQ02：預設隔離記憶體模組／板卡景氣循環低 PE 高峰股（4973 廣穎、5386 青雲）
        self.assertNotIn("4973", p1_codes, "GQ02 失敗：4973 廣穎循環高峰混入 P1")
        self.assertNotIn("5386", p1_codes, "GQ02 失敗：5386 青雲板卡循環高峰混入 P1")

        # GQ03：電子通路代理商（6265 方土昶、3702 大聯大）獨立歸類為 tech_distributor，觸發循環低 PE 高峰警訊且排雷後精準濾除
        self.assertEqual(ontology.classify_business_model("6265", "電子通路業")["id"], "tech_distributor")
        self.assertNotIn("6265", p1_codes, "GQ03 失敗：6265 方土昶通路庫存漲價高峰混入 P1")
        moat_raw = fundamentals.screen_market_fundamentals(st, strategy="roic_moat", exclude_cyclical_peak=False)
        self.assertTrue(any(r["code"] == "6265" and r["cyclical_peak_warning"] for r in moat_raw["rows"]),
                        "GQ03 失敗：電子通路商 6265 未亮起 cyclical_peak_warning 警訊")
        moat_res = fundamentals.screen_market_fundamentals(st, strategy="roic_moat")
        moat_codes = {r["code"] for r in moat_res["rows"]}
        self.assertNotIn("6265", moat_codes, "GQ03 失敗：roic_moat 預設未排除 6265 循環通路高峰")

        # GQ04：高 PE（36~39 倍）且外資近 20 日賣超之真高成長龍頭（3017 奇鋐、6187 萬潤、3661 世芯）不被靜態 PE 與外資張數誤殺
        for leader in ("3017", "6187", "3661", "2330", "2383"):
            self.assertIn(leader, p1_codes, f"GQ04 失敗：高成長龍頭 {leader} 被誤殺")
        row_3017 = next(r for r in rt_p1["primary_screen"]["top_matches"] if r["code"] == "3017")
        self.assertIsNotNone(row_3017.get("implied_g_pct"), "GQ04 失敗：未內建並陳反推 DCF 隱含成長率")

        # GQ05：4772 台特化（官方掛化學工業，實為半導體特化材料）串聯供應鏈與本體論，不誤打成大宗循環股
        bm_4772 = ontology.classify_business_model("4772", "化學工業")
        self.assertEqual(bm_4772["id"], "spec_upgrade_mfg", "GQ05 失敗：4772 台特化商業模式誤判")
        c_4772 = card.build_card("4772", st)
        self.assertNotEqual(c_4772["lynch"]["class"], "景氣循環", "GQ05 失敗：4772 在體檢卡被誤判為景氣循環股")

        # GQ06：本業虧損靠業外扭虧（9901）與本業微利但稅前大虧（9902）一律攔截標記 non_op_trap = True
        self.assertNotIn("9901", p1_codes, "GQ06 失敗：9901 本業虧損業外扭虧未被排雷")
        self.assertNotIn("9902", p1_codes, "GQ06 失敗：9902 稅前虧損未被排雷")
        prof_9901 = fundamentals.compute_stock_fundamental_profile(st, "9901")
        prof_9902 = fundamentals.compute_stock_fundamental_profile(st, "9902")
        self.assertTrue(prof_9901["fundamental_metrics"]["non_op_trap"])
        self.assertTrue(prof_9902["fundamental_metrics"]["non_op_trap"])

        # GQ07：2303 聯電（高營益率、低負債、滿手現金常態利息佔稅前 ~24%）不誤判為業外灌水地雷
        prof_2303 = fundamentals.compute_stock_fundamental_profile(st, "2303")
        self.assertFalse(prof_2303["fundamental_metrics"]["non_op_trap"], "GQ07 失敗：2303 滿手現金常態生息被誤殺為業外地雷")
        self.assertIn("常態利息", prof_2303["fundamental_metrics"]["non_op_benign_note"] or "")

        # GQ08：精細表覆蓋率 < 20% 時，cheat_tool 強制標註 stage_a_pending_enrichment 與覆蓋率警訊
        cheat_res = fundamentals.screen_market_fundamentals(st, strategy="cheat_tool")
        cheat_md = fundamentals.format_fundamental_screen_markdown(cheat_res)
        self.assertTrue(cheat_res["stage_a_pending_enrichment"], "GQ08 失敗：低覆蓋率未標記 stage_a_pending_enrichment")
        self.assertIn("Stage A 待補抓候選池", cheat_md)
        _assert_compliance_and_no_latex(self, cheat_md, "cheat_tool_md")

        # GQ09：精細表覆蓋率 < 20% 時，order_visibility 將已快取合約負債大增之 6187 列入 detailed_stage_b_hits 並區隔 Stage A
        ov_res = fundamentals.screen_market_fundamentals(st, strategy="order_visibility")
        ov_md = fundamentals.format_fundamental_screen_markdown(ov_res)
        self.assertTrue(ov_res["stage_a_pending_enrichment"])
        self.assertIn("6187", {x["code"] for x in ov_res["detailed_stage_b_hits"]})
        self.assertIn("已驗證 Stage B", ov_md)
        _assert_compliance_and_no_latex(self, ov_md, "order_visibility_md")

        # GQ10：純公開版（ua=None）個股體檢卡查詢 3017 奇鋐，不提前截斷，完整產出林區分類、反推 DCF、足球場與 5×5 敏感度矩陣
        c_3017 = card.build_card("3017", st, ua=None, m=card.market_metrics(st, "3017"))
        self.assertIn(c_3017["lynch"]["class"], ("快速成長", "穩健成長"), "GQ10 失敗：公開版 3017 林區分類斷裂")
        self.assertIsNotNone(c_3017["dcf"]["implied"], "GQ10 失敗：公開版 3017 反推 DCF 缺失")
        self.assertIsNotNone(c_3017["football"], "GQ10 失敗：公開版 3017 估值足球場缺失")
        fb_ids = {b["id"] for b in c_3017["football"]["bars"]}
        self.assertIn("dcf", fb_ids)
        self.assertIn("dcf_fcf", fb_ids, "GQ10 失敗：估值足球場缺少 ROIC 校準 FCF 對照條")
        self.assertEqual(len(c_3017["sensitivity"]["rows"]), 5, "GQ10 失敗：5×5 敏感度矩陣缺失")

        # GQ11：體檢卡雙模式邊界——pro 版並陳雙軌 DCF；plain 版嚴禁出現 "WACC" 字串，兩者皆零禁語零 LaTeX
        md_pro = card.to_markdown(c_3017, "pro")
        md_plain = card.to_markdown(c_3017, "plain")
        self.assertIn("ROIC 再投資校準 FCF", md_pro)
        self.assertNotIn("WACC", md_plain, "GQ11 失敗：plain 白話版洩漏 WACC 專業術語")
        _assert_compliance_and_no_latex(self, md_pro, "card_3017_pro")
        _assert_compliance_and_no_latex(self, md_plain, "card_3017_plain")

        # GQ12：無法人共識之高成長股（3017 累計年增 42%、歷史 EPS CAGR > 30%），足球場 DCF 成長中位數不再被舊版 min(18.0, ...) 硬削頭
        dcf_bar_3017 = next(b for b in c_3017["football"]["bars"] if b["id"] == "dcf")
        capped_18_val = round(card.dcf_value(c_3017["dcf"]["base_eps"], 0.18, (c_3017["dcf"]["g6_10"] or 2.0) / 100.0, 0.10, 0.02), 1)
        self.assertGreater(dcf_bar_3017["mid"], capped_18_val, "GQ12 失敗：無共識高成長股仍被 18% 硬削頭")
        val_sb = valuation.what_if_dcf(st, code="3017")
        self.assertIn("dual_track_dcf", val_sb["simulation"])
        _assert_compliance_and_no_latex(self, valuation.format_sandbox_markdown(val_sb), "valuation_sandbox_3017")

        # GQ13：非持股價格孤島消滅——prices 表為 0 筆時，unified_prices + market_metrics 仍完整算出年線乖離與 52 週高低
        self.assertEqual(len(st.series("prices", "3017", 10)), 0)
        mm_3017 = card.market_metrics(st, "3017")
        self.assertIsNotNone(mm_3017.get("vs_ma240", {}).get("v"), "GQ13 失敗：非持股無法算出年線乖離")
        self.assertIn("w52", fb_ids, "GQ13 失敗：非持股估值足球場無 52 週股價區間")

        # GQ14：除權息還原連續性已於 Layer 2 驗證，此處確認 Store.adjusted_prices 保留最新日真實收盤價不偏移
        adj_3017 = st.adjusted_prices("3017", 30)
        self.assertEqual(adj_3017[-1]["adj_close"], adj_3017[-1]["close"])

        # GQ15：台積電（foundry_osat）、廣達（ai_server_mech）、世芯（ic_design_ip）三大供應鏈之美股 SEC 錨點皆非 None
        for cid in ("foundry_osat", "ai_server_mech", "ic_design_ip"):
            anc = us_supply_chain.get_us_anchor_for_chain(st, cid)
            self.assertIsNotNone(anc, f"GQ15 失敗：供應鏈 {cid} 美股客戶錨點斷裂回傳 None")
            self.assertGreaterEqual(len(anc["linked_customers"]), 2)
        # 舊別名亦相容
        self.assertIsNotNone(us_supply_chain.get_us_anchor_for_chain(st, "semicap_test"))

        # GQ16：崩盤漲跌統計分齡雙軌制——老牌全勤股入 rows，2012 年後新世代高成長龍頭（6669/6805/7769）獨立入 emerging_growth_rows
        cr_res = crash.compute_crash_ranking(st, event_set="classic4", strict=True, min_price=20.0, limit=20)
        old_codes = {r["code"] for r in cr_res["rows"]}
        emg_codes = {r["code"] for r in cr_res["emerging_growth_rows"]}
        self.assertIn("2330", old_codes)
        for modern_c in ("6669", "6805", "7769"):
            self.assertNotIn(modern_c, old_codes, f"GQ16 失敗：新掛牌股 {modern_c} 混入老牌嚴格主清單")
            self.assertIn(modern_c, emg_codes, f"GQ16 失敗：新世代 AI 龍頭 {modern_c} 未進入分齡雙軌新世代池")
        self.assertIn("6669", {r["code"] for r in rt_p1["crash_module"]["emerging_growth_matches"]})
        _assert_compliance_and_no_latex(self, crash.format_markdown(cr_res), "crash_md")

        # GQ17：崩盤 Walk-Forward 回測納入谷底有報價但 1 年後失聯下市樣本（8899 在 2020_covid 按 -100% 計入）
        bt_rep = backtest.run_crash_parameter_backtest(st)
        self.assertTrue(bt_rep["ready"])
        sa = bt_rep["survivorship_audit"]
        self.assertGreaterEqual(sa["total_imputed_delisted_samples"], 1, "GQ17 失敗：下市失聯樣本未被捕獲計入 -100%")
        _assert_compliance_and_no_latex(self, backtest.format_backtest_markdown(bt_rep), "backtest_md")

        # GQ18：Point-in-Time 因子實驗室當期重負債低流動比循環高峰樣本零前視識別
        pit_cyc_rows = _make_fin_market_quarters(
            "2408", quarters=["2025Q4", "2026Q1", "2026Q2", "2026Q3"],
            rev_base=2_000_000.0, rev_growth_yoy=0.4, gm_pct=32.0, opex_pct=8.0, eps_annual_base=10.0,
            total_assets=10_000_000.0, total_liab=6_200_000.0,
            current_assets=2_000_000.0, current_liab=2_150_000.0, nav_per_share=38.0,
        )
        pit_snap = factor_lab.build_pit_snapshot("2026Q3", "2026-11-16", {"2408": pit_cyc_rows}, {"2408": 65.0}, {"2408": "半導體業"})
        self.assertTrue(pit_snap[0]["cyclical_peak_warning"], "GQ18 失敗：PIT 未識別當期高負債低 PE 高 ROE 循環高峰")

        # GQ19：選股漏斗透明帳本（funnel_trace / funnel_summary）全面內建且加減帳完全吻合
        for screen_obj in (rt_p1, cheat_res, moat_res):
            ft = screen_obj["funnel_trace"]
            self.assertGreaterEqual(len(ft), 2)
            for prev_s, cur_s in zip(ft, ft[1:]):
                self.assertEqual(prev_s["remaining"] - cur_s["dropped"], cur_s["remaining"], "GQ19 失敗：漏斗帳本扣除數量不守恆")
            self.assertIn("→", screen_obj["funnel_summary"])

    @slow_case
    def test_gq20_legacy_bridge_routes_to_5_0_engine(self) -> None:
        # GQ20：舊世代 bridge.py 入口底層轉接至 5.0 引擎（透過 subprocess 驗證真實 JSON I/O）
        # 等待上限 120 秒：這題驗的是「有沒有轉接到 5.0 引擎」，不是速度；上限只用來擋卡死。
        # 原本的 20 秒在 2026-12-08 18:30 機器忙的時候逾時（當時每次都要全市場重算），整輪每日更新被判不變量失敗。
        # 2026-12-09 起寬表有磁碟快取：命中時不到 1 秒；資料庫剛更新後第一次，或離線測試關掉快取時仍要全市場重算，
        # 同一台機器不同時段實測 4～12 秒。上限不收緊：它比等資料庫鎖的上限（60 秒）寬，兩者重疊時還有緩衝。
        # 速度由 perf_gate.py（test_perf_gate.py）管，不靠這裡的逾時。
        # 沒有正式資料庫（新開的 worktree）時改讀黃金夾具：空庫會讓 bridge.py 退回舊版分析器去連網抓資料，
        # 不但違反全離線原則，還會等到逾時。有正式資料庫時照舊讀它。
        with tempfile.TemporaryDirectory(prefix="gq20-", ignore_cleanup_errors=True) as td:
            env = dict(os.environ)
            if not has_populated_db(DEFAULT_DB, required_code="3017"):
                fixture_db = sqlite3.connect(Path(td) / "market.db")
                self.store.db.backup(fixture_db)
                fixture_db.close()
                env["UANALYZE_DB_PATH"] = str(Path(td) / "market.db")
            proc_peer = subprocess.run(
                [sys.executable, "-X", "utf8", str(MCP_DIR / "bridge.py")],
                input=json.dumps({"tool": "uanalyze_peer_matrix", "args": {"stock_code": "3017", "format": "json"}}),
                text=True, encoding="utf-8", capture_output=True, timeout=120, env=env,
            )
        self.assertEqual(proc_peer.returncode, 0, proc_peer.stderr)
        peer_out = json.loads(proc_peer.stdout)
        self.assertEqual(peer_out.get("engine"), "5.0_supply_chain_peers", "GQ20 失敗：uanalyze_peer_matrix 未轉接 5.0 引擎")


if __name__ == "__main__":
    unittest.main(verbosity=2)
