"""UAnalyze 6.0 Phase 2 差異化進階分析視圖離線測試套件。

涵蓋：
1. KLineChart v10.1.1（Apache-2.0）離線 bundle 與工作檯／分享版／獨立圖表頁內嵌驗證；
2. 雙圖層（價位上還在的 vs 已經發生的）正確性與 F-01 `public_only=True` 零側通道驗證；
3. 台美股 16 條多層供應鏈拓撲與美股 SEC 錨點映射完整性；
4. 公開事件影響歸因（無前視口徑、樣本不足降級、絕不讀 prices 表）；
5. 跨資產滾動相關性矩陣（對稱性、對角線=1、共同交易日交集、樣本不足誠實留空）；
6. 前端純 JS `plan_audit.js` 確定性 8 因子交易計畫審計（由 Node 實跑數學與盲點邊界）；
7. 全檔合規禁語、反討好詞、LaTeX 與行動端 WebKit 底線掃描。

用法（在 uanalyze-mcp 資料夾）：
  python -B -X utf8 test_phase2_views.py
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from holdings.charts import (
    VENDOR_KLINECHARTS,
    build_stock_chart_pack,
    build_workbench_chart_packs,
    load_klinecharts_vendor_js,
    render_standalone_chart_html,
)
from holdings.debate import BANNED_PHRASES, SYCOPHANCY_PHRASES, assert_clean_debate
from holdings.peers import load_supply_chains
from holdings.phase2_views import (
    build_cross_asset_corr,
    build_event_attribution,
    build_supply_chain_topology,
)
from holdings.share import render_research_html, sanitize_research_for_share
from holdings.source_tier import assert_no_private_leak
from holdings.store import Store
from holdings.workbench import build_research_payload, build_research_workbench


def _seed_phase2_store() -> Store:
    """建立 100% 離線假資料庫：含行情、跳空缺口、爆量日、財報上傳日、除權息、法說、內部人轉讓、跨資產日序列。"""
    st = Store(":memory:")
    st.upsert("names", [
        {"code": "2330", "market": "sii", "name": "台積電"},
        {"code": "3017", "market": "sii", "name": "奇鋐"},
        {"code": "3324", "market": "otc", "name": "雙鴻"},
        {"code": "0050", "market": "sii", "name": "元大台灣50"},
        {"code": "2454", "market": "sii", "name": "聯發科"},
        {"code": "2881", "market": "sii", "name": "富邦金"},
    ])

    # 產生 140 個交易日
    days: list[str] = []
    d = dt.date(2026, 5, 1)
    while len(days) < 140:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += dt.timedelta(days=1)

    mq_rows = []
    px_3017 = []
    taiex_rows = []
    tpex_rows = []
    stat_rows = []

    for i, d_iso in enumerate(days):
        # 設計週期波動：讓 TAIEX / 0050 / 2330 高度正相關，VIX 負相關
        wave = ((i % 7) - 3) * 0.008 + (0.002 if i % 2 == 0 else -0.001)
        base_t = 22000.0 * (1.0 + i * 0.0012 + wave)
        taiex_rows.append({"date": d_iso, "open": base_t, "high": base_t * 1.005, "low": base_t * 0.995, "close": round(base_t, 2), "src": "test"})
        tpex_rows.append({"date": d_iso, "open": base_t / 80, "high": base_t / 79.5, "low": base_t / 80.5, "close": round(base_t / 80.0, 2), "src": "test"})

        vix_v = round(20.0 * (1.0 - wave * 4.0 + (0.01 if i % 3 == 0 else -0.005)), 2)
        us10y_v = round(4.30 + ((i % 11) - 5) * 0.02, 3)
        # usdtwd 只種最後 15 日，刻意測試共同交易日不足 20 日誠實標空！
        usdtwd_v = round(32.5 + (i % 5) * 0.05, 3) if i >= len(days) - 15 else None
        stat_rows.append({
            "date": d_iso, "vix": vix_v, "us10y": us10y_v, "us2y": round(us10y_v - 0.25, 3),
            "usdtwd": usdtwd_v, "src": "test",
        })

        for code, p0 in (("0050", 180.0), ("2330", 1000.0), ("2454", 1250.0), ("2881", 85.0), ("3324", 700.0)):
            cl = round(p0 * (1.0 + i * 0.001 + wave * (1.2 if code != "2881" else 0.5)), 2)
            mq_rows.append({"code": code, "date": d_iso, "market": "sii", "close": cl, "volume": 5000.0, "src": "test"})

        # 3017：第 100 天製造一個未回補向上跳空缺口（+5%）與第 120 天 4 倍爆量日
        step_jump = 45.0 if i >= 100 else 0.0
        cl3 = round(600.0 + i * 0.8 + step_jump + wave * 300.0, 2)
        vol3 = 20000.0 if i == 120 else 4000.0
        mq_rows.append({"code": "3017", "date": d_iso, "market": "sii", "close": cl3, "volume": vol3, "src": "test"})
        px_3017.append({
            "code": "3017", "date": d_iso,
            "open": round(cl3 - 3.0, 2), "high": round(cl3 + 6.0, 2),
            "low": round(cl3 - 5.0, 2), "close": cl3, "volume": vol3, "src": "test",
        })

    st.upsert("market_quotes", mq_rows)
    st.upsert("prices", px_3017)
    st.upsert("taiex", taiex_rows)
    st.upsert("tpex_index", tpex_rows)
    st.upsert("market_stats", stat_rows)

    # 種入財報（兩年同季以便拆三率擴張 vs 毛利下滑）與實際上傳日、除權息、法說、內部人轉讓
    fin_rows = []
    filing_rows = []
    conf_rows = []
    ex_rows = []
    for code, gm_prev, gm_cur, om_prev, om_cur in (
        ("3017", 0.25, 0.33, 0.18, 0.25),
        ("2330", 0.52, 0.56, 0.42, 0.46),
        ("2454", 0.46, 0.49, 0.20, 0.23),
        ("2881", 0.30, 0.33, 0.22, 0.25),
        ("0050", 0.20, 0.24, 0.15, 0.19),
        ("3324", 0.30, 0.24, 0.18, 0.12),
    ):
        for yr, gm, om in ((2025, gm_prev, om_prev), (2026, gm_cur, om_cur)):
            for q in (1, 2, 3):
                rev = 10000.0
                fin_rows.append({
                    "code": code, "date": f"{yr}Q{q}", "market": "sii", "sector_type": "general",
                    "revenue_q": rev, "cogs_q": rev * (1 - gm), "gross_q": rev * gm,
                    "opex_q": rev * (gm - om), "op_inc_q": rev * om, "non_op_q": 0.0,
                    "pretax_q": rev * om, "net_parent_q": rev * om * 0.8, "eps_q": 5.0,
                    "revenue_ytd": rev * q, "cogs_ytd": rev * (1 - gm) * q, "gross_ytd": rev * gm * q,
                    "opex_ytd": rev * (gm - om) * q, "op_inc_ytd": rev * om * q, "non_op_ytd": 0.0,
                    "pretax_ytd": rev * om * q, "net_parent_ytd": rev * om * 0.8 * q, "eps_ytd": 5.0 * q,
                    "current_assets": 20000.0, "non_current_assets": 10000.0, "total_assets": 30000.0,
                    "current_liab": 8000.0, "non_current_liab": 4000.0, "total_liab": 12000.0,
                    "share_capital": 3000.0, "equity_parent": 18000.0, "equity_total": 18000.0,
                    "nav_per_share": 80.0, "src": "test",
                })
        filing_rows.append({"code": code, "date": "2026Q2", "filed_date": days[70], "src": "test"})
        filing_rows.append({"code": code, "date": "2026Q3", "filed_date": days[105], "src": "test"})
        conf_rows.append({
            "code": code, "event_date": days[90], "event_type": "conference",
            "name": code, "title": "法人說明會 14:00", "detail": "線上法說", "extra": "{}", "src": "test",
        })
        ex_rows.append({
            "code": code, "date": days[80], "kind": "ex",
            "pre_close": 500.0, "ref_price": 490.0, "factor": 1.0204, "src": "test",
        })

    conf_rows.append({
        "code": "3017", "event_date": days[110], "event_type": "insider_transfer",
        "name": "奇鋐", "title": "一般交易申報轉讓", "detail": "申報 100 張", "extra": "{}", "src": "test",
    })
    st.upsert("fin_market", fin_rows)
    st.upsert("fin_filing_dates", filing_rows)
    st.upsert("corporate_events", conf_rows)
    st.upsert("crash_adj", ex_rows)
    st.upsert("revenue", [
        {"code": c, "date": "2026-10", "revenue": 10000.0, "yoy": 30.0, "mom": 3.0, "cum_yoy": 35.0, "industry": "半導體業", "src": "test"}
        for c in ("2330", "3017", "3324", "2454", "2881")
    ])
    st.upsert("per", [
        {"code": c, "date": days[-1], "pe": 22.0, "pb": 4.5, "yield": 2.0, "src": "test"}
        for c in ("2330", "3017", "3324", "2454", "2881")
    ])
    st.upsert("us_sec_facts", [
        {"ticker": "NVDA", "end_date": "2026-07-26", "fiscal_label": "2026Q2 (FY27Q2)", "form": "10-Q",
         "rev_q": 35000.0, "capex_q": 1200.0, "cogs_q": 8500.0, "inv_end": 6800.0, "inv_fg": 2200.0,
         "capex_intensity_pct": 3.4, "inv_to_sales_ratio": 0.194, "filed": "2026-08-28", "src": "test"},
    ])
    return st


class TestPhase2Views(unittest.TestCase):
    def test_klinecharts_vendor_bundle_and_license(self):
        self.assertTrue(VENDOR_KLINECHARTS.exists(), "缺少 holdings/vendor/klinecharts.min.js")
        js = load_klinecharts_vendor_js()
        self.assertIn("Apache License 2.0", js[:300])
        self.assertIn("10.1.1", js[:300])
        self.assertIn("klinecharts", js[:600])

    def test_kline_layers_and_public_only_isolation(self):
        st = _seed_phase2_store()
        # 1. 本機版（含真實 OHLC）：應抓到支撐壓力、2xATR、未回補向上缺口、與 5 類公開事件
        pack = build_stock_chart_pack(st, "3017", include_ua=False, public_only=False, kline_days=120)
        kl = pack["kline_layers"]
        self.assertTrue(kl["ready"])
        al = kl["active_levels"]
        self.assertEqual(al["atr_basis"], "true_range_14d")
        self.assertGreater(al["atr14"], 0)
        self.assertTrue(any(lv["id"] == "range_high" for lv in al["levels"]))
        self.assertTrue(any(lv["id"] == "atr_lower" for lv in al["levels"]))
        self.assertGreaterEqual(len(al["gaps"]), 1, "第 100 天未回補向上跳空應被偵測")
        self.assertEqual(al["gaps"][-1]["direction"], "up")

        he = kl["historical_events"]
        for expected_kind in ("filing", "ex_div", "conference", "insider", "vol_spike"):
            self.assertGreaterEqual(he["counts"].get(expected_kind, 0), 1, f"缺少事件類別 {expected_kind}")

        # 2. public_only=True 掛 SQLite authorizer 強制拒讀 prices：絕不讀 prices 且無缺口側通道
        def _deny_prices(action, arg1, arg2, dbname, source):
            if action == sqlite3.SQLITE_READ and arg1 == "prices":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        st.db.set_authorizer(_deny_prices)
        try:
            pub_packs = build_workbench_chart_packs(st, ["3017", "2330"], public_only=True, kline_days=120)
        finally:
            st.db.set_authorizer(None)

        pub_kl = pub_packs["3017"]["kline_layers"]
        self.assertTrue(pub_kl["ready"])
        self.assertEqual(pub_kl["active_levels"]["gaps"], [], "公開版不得利用真實 OHLC 揭露未回補缺口")
        self.assertEqual(pub_kl["active_levels"]["atr_basis"], "close_abs_change_14d")
        self.assertEqual(pub_kl["provenance"]["ohlc_mode"], "close_only")
        self.assertNotIn("prices", pub_kl["provenance"]["source_tables"])

        # 3. sanitize_research_for_share 路徑：0 處殘留 prices_ohlc 或 "prices"，HTML 內嵌 KLineChart v10
        with tempfile.TemporaryDirectory() as td:
            raw_pl = build_research_payload(
                st,
                today=dt.date(2026, 11, 20),
                private_dir=Path(td) / "priv",
                ledger_path=Path(td) / "ledger.json",
                factor_lab_min_coverage=9999,
            )
            clean_pl = sanitize_research_for_share(raw_pl)
            assert_no_private_leak(clean_pl)
            blob = json.dumps(clean_pl, ensure_ascii=False)
            self.assertNotIn("prices_ohlc", blob)
            self.assertNotIn('"prices"', blob)
            self.assertEqual(clean_pl["chart_packs"]["3017"]["kline_layers"]["active_levels"]["gaps"], [])

            html_share = render_research_html(clean_pl)
            self.assertNotIn("/*__KLINECHARTS_VENDOR__*/", html_share)
            self.assertIn("KLineChart v10.1.1", html_share)
            self.assertIn('id="supplyTopologyPanel"', html_share)
            self.assertIn('id="planAuditPanel"', html_share)
            self.assertIn('id="eventAttrPanel"', html_share)
            self.assertIn('id="crossCorrPanel"', html_share)
            self.assertIn("UAPlanAudit", html_share)
        st.db.close()

    def test_f01_share_store_none_after_stripping_public_cache(self):
        """P1 回歸：先刪 _public_* 再以 store=None 清理分享載荷，kline_layers 必以純收盤重算、0 殘留私有 OHLC。"""
        st = _seed_phase2_store()
        with tempfile.TemporaryDirectory() as td:
            raw_pl = build_research_payload(
                st,
                today=dt.date(2026, 11, 20),
                private_dir=Path(td) / "priv",
                ledger_path=Path(td) / "ledger.json",
                factor_lab_min_coverage=9999,
            )
            # 驗證本機真實 OHLC 版誠實列出 prices 來源表
            raw_kl = raw_pl["chart_packs"]["3017"]["kline_layers"]
            self.assertIn("prices", raw_kl["provenance"]["source_tables"])
            # 刻意模擬 build_research_workbench 移除所有 _public_* 快取
            for pk in raw_pl["chart_packs"].values():
                for k in ("_public_kline_chip", "_public_kline_layers", "_public_river", "_public_brief"):
                    pk.pop(k, None)

            clean_pl = sanitize_research_for_share(raw_pl, store=None)
            assert_no_private_leak(clean_pl)
            kc = clean_pl["chart_packs"]["3017"]["kline_chip"]
            kl = clean_pl["chart_packs"]["3017"]["kline_layers"]
            closes = [float(b["close"]) for b in kc["bars"]]
            lv_by_id = {lv["id"]: lv for lv in kl["active_levels"]["levels"]}

            self.assertEqual(lv_by_id["range_high"]["price"], round(max(closes), 2))
            self.assertEqual(lv_by_id["range_low"]["price"], round(min(closes), 2))
            expected_atr = round(sum(abs(closes[i] - closes[i - 1]) for i in range(1, len(closes))[-14:]) / 14.0, 2)
            self.assertEqual(kl["active_levels"]["atr_basis"], "close_abs_change_14d")
            self.assertAlmostEqual(kl["active_levels"]["atr14"], expected_atr, places=2)
            self.assertEqual(kl["active_levels"]["gaps"], [])
            self.assertEqual(kl["provenance"]["ohlc_mode"], "close_only")
            self.assertNotIn("prices", kl["provenance"]["source_tables"])
            for ev in kl["historical_events"]["events"]:
                self.assertEqual(ev["high"], ev["price"])
                self.assertEqual(ev["low"], ev["price"])

            blob = json.dumps(clean_pl, ensure_ascii=False)
            self.assertNotIn("prices_ohlc", blob)
            self.assertNotIn('"prices"', blob)
        st.db.close()

    def test_supply_chain_topology_covers_all_16_chains(self):
        chains = load_supply_chains()
        chains_slim = [
            {
                "id": cid,
                "name": ch["name"],
                "summary": ch.get("summary", ""),
                "cyclical_risk": ch.get("cyclical_risk", ""),
                "members": ch["members"],
            }
            for cid, ch in chains.items()
        ]
        slim_stocks = [
            {"c": "3017", "n": "奇鋐", "p": 650.0, "cy": 42.0, "gm": 33.0, "gmy": 4.0, "om": 25.0, "roic": 26.0, "pe": 22.0, "ig": 15.0, "f20": 1200.0, "cyc": 0},
        ]
        us_stub = {
            "ready": True,
            "companies": {
                "NVDA": {"ticker": "NVDA", "name": "NVIDIA", "group": "chip", "latest_fiscal_label": "2026Q2", "rev_yoy_pct": 85.0, "gross_margin_pct": 75.0, "inv_to_sales_ratio": 0.19},
            },
        }
        topo = build_supply_chain_topology(chains_slim, slim_stocks, us_stub)
        self.assertTrue(topo["ready"])
        self.assertEqual(topo["chain_count"], len(chains))
        lc = topo["chains"]["liquid_cooling"]
        total_mapped = sum(len(lc["layers"][k]) for k in ("upstream", "midstream", "downstream"))
        self.assertEqual(total_mapped, len(chains["liquid_cooling"]["members"]))
        self.assertTrue(any(a["ticker"] == "NVDA" for a in lc["us_anchors"]))
        # 驗證 3017 指標有正確帶入節點
        all_nodes = [n for k in ("upstream", "midstream", "downstream") for n in lc["layers"][k]]
        n3017 = next(n for n in all_nodes if n["code"] == "3017")
        self.assertEqual(n3017["cum_yoy"], 42.0)

    def test_event_attribution_and_cross_asset_corr(self):
        st = _seed_phase2_store()

        def _deny_prices(action, arg1, arg2, dbname, source):
            if action == sqlite3.SQLITE_READ and arg1 == "prices":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        st.db.set_authorizer(_deny_prices)
        try:
            ea = build_event_attribution(st, today=dt.date(2026, 12, 1), min_samples=5)
            cc = build_cross_asset_corr(st, windows=(60, 120), min_overlap=20)
        finally:
            st.db.set_authorizer(None)

        self.assertTrue(ea["ready"])
        by_id = {g["id"]: g for g in ea["groups"]}
        # 5 檔三率雙升 × 2 季 = 10 筆，>= 5 必為 ready
        self.assertTrue(by_id["filing_margin_up"]["post_1d"]["ready"])
        self.assertEqual(by_id["filing_margin_up"]["post_1d"]["n"], 10)
        # 僅 3324 1 檔毛利下滑（2 筆 < 5），必誠實標記 ready=False 且 median=None
        self.assertFalse(by_id["filing_margin_dn"]["post_1d"]["ready"])
        self.assertIsNone(by_id["filing_margin_dn"]["post_1d"]["median"])
        self.assertTrue(by_id["conference"]["post_5d"]["ready"])
        self.assertTrue(by_id["ex_dividend"]["post_20d"]["ready"])

        # 跨資產相關矩陣：對稱性、對角線=1、USDTWD 僅 14 筆變動（<20）不混入假數值
        self.assertTrue(cc["ready"])
        ids = [a["id"] for a in cc["assets"]]
        self.assertIn("TAIEX", ids)
        self.assertIn("VIX", ids)
        self.assertIn("US10Y", ids)
        self.assertNotIn("USDTWD", ids, "USDTWD 僅 14 筆日變動 < 20，不應硬算")
        w60 = cc["windows"]["60"]
        mat = w60["matrix"]
        n = len(ids)
        for i in range(n):
            self.assertEqual(mat[i][i], 1.0)
            for j in range(n):
                self.assertEqual(mat[i][j], mat[j][i], "相關矩陣必須嚴格對稱")
        i_tx, i_50, i_vx = ids.index("TAIEX"), ids.index("0050"), ids.index("VIX")
        self.assertGreater(mat[i_tx][i_50], 0.9, "TAIEX 與 0050 應呈現高度正相關")
        self.assertLess(mat[i_tx][i_vx], -0.5, "TAIEX 與 VIX 應呈現顯著負相關")
        self.assertIn("跨時區收盤落差", cc["provenance"]["formula"])

        # P2-2 回歸：模擬一方休市抽掉偶數日，兩完全同向序列先取共同日再算相鄰期變動，r 必仍為 1.0
        st_gap = Store(":memory:")
        d_cur = dt.date(2026, 6, 1)
        t_rows, m_rows = [], []
        val = 100.0
        for idx in range(70):
            while d_cur.weekday() >= 5:
                d_cur += dt.timedelta(days=1)
            d_iso = d_cur.isoformat()
            val *= 1.0 + (0.02 if idx % 3 == 0 else -0.01)
            t_rows.append({"date": d_iso, "open": val, "high": val, "low": val, "close": round(val, 4), "src": "test"})
            # 刻意跳過若干「休市日」，驗證不會拿 2D 變動錯配 1D 變動
            if idx % 5 != 2:
                m_rows.append({"code": "0050", "date": d_iso, "market": "sii", "close": round(val * 2.0, 4), "volume": 1000.0, "src": "test"})
            d_cur += dt.timedelta(days=1)
        st_gap.upsert("taiex", t_rows)
        st_gap.upsert("market_quotes", m_rows)
        cc_gap = build_cross_asset_corr(st_gap, windows=(60,), min_overlap=20)
        self.assertTrue(cc_gap["ready"])
        g_ids = [a["id"] for a in cc_gap["assets"]]
        self.assertEqual(cc_gap["windows"]["60"]["matrix"][g_ids.index("TAIEX")][g_ids.index("0050")], 1.0)
        st_gap.db.close()
        st.db.close()

    def test_plan_audit_js_deterministic_rules_via_node(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("系統未安裝 node")
        js_path = Path(__file__).resolve().parent / "holdings" / "os_ui" / "plan_audit.js"
        script = f"""
const assert = require('node:assert/strict');
const PA = require({json.dumps(str(js_path))});

// 1. 無效價位（風險出場 >= 進場）必須拒絕
const bad = PA.auditTradePlan({{ capital: 1000000, entry: 100, riskExit: 105, profitExit: 120, winRatePct: 50, feeDiscount: 0.6, minFee: 20, tradeType: 'stock', riskPerTradePct: 1 }}, null);
assert.equal(bad.ok, false);

// 2. 優良結構＋強基本面：滿分區間 A 級
const goodStock = {{ c: '3017', n: '奇鋐', p: 650, cy: 42, my: 38, nh: 1, gm: 34, gmy: 3.5, om: 26, omy: 4.1, roic: 25, pur: 97, nop: 0, cyc: 0, fs: 6, fsm: 7, pe: 22, ig: 15, f20: 1800, pledgePct: 0 }};
const goodRes = PA.auditTradePlan({{
  capital: 1000000, entry: 650, riskExit: 598, profitExit: 790, winRatePct: 52,
  feeDiscount: 0.6, minFee: 20, tradeType: 'stock', riskPerTradePct: 1.5,
  thesis: '水冷滲透率持續擴張且三率雙升，若單季毛利率低於 30% 即證偽'
}}, goodStock);
assert.equal(goodRes.ok, true);
assert.equal(goodRes.scoredCount, 8);
assert.ok(goodRes.score >= 80, 'Expected A grade >=80, got ' + goodRes.score);
assert.equal(goodRes.grade, 'A');

// 3. 多重地雷計畫（負期望＋過高風險＋業外灌水＋循環高峰＋毛利下滑＋高質押）
const trapStock = {{ c: '9999', n: '地雷股', p: 100, cy: -15, my: -20, nh: 0, gm: 15, gmy: -4.2, om: 3, omy: -3.0, roic: 4, pur: 35, nop: 1, cyc: 1, fs: 2, fsm: 7, pe: 6, ig: 35, f20: -2500, pledgePct: 68 }};
const trapRes = PA.auditTradePlan({{
  capital: 1000000, entry: 100, riskExit: 98, profitExit: 105, winRatePct: 25,
  feeDiscount: 1, minFee: 20, tradeType: 'stock', riskPerTradePct: 4.5, thesis: '聽說會漲'
}}, trapStock);
assert.equal(trapRes.ok, true);
assert.ok(trapRes.score < 50, 'Expected D grade <50, got ' + trapRes.score);
const cats = trapRes.blindSpots.map(x => x.category);
for (const need of ['算術期望值', '單筆風險集中', '風險出場過緊', '業外灌水風險', '循環高峰低 PE 陷阱', '董監高質押警戒']) {{
  assert.ok(cats.includes(need), 'Missing blindSpot: ' + need + ' in ' + JSON.stringify(cats));
}}

// 4. 不指定個股時前 4 因子獨立歸一化
const arithOnly = PA.auditTradePlan({{
  capital: 1000000, entry: 100, riskExit: 92, profitExit: 120, winRatePct: 50,
  feeDiscount: 0.6, minFee: 20, tradeType: 'stock', riskPerTradePct: 1,
  thesis: '純算術結構與含費稅損平門檻試算紀錄'
}}, null);
assert.equal(arithOnly.ok, true);
assert.equal(arithOnly.scoredCount, 4);
assert.ok(arithOnly.score >= 80);
console.log('NODE_PLAN_AUDIT_OK', goodRes.score, trapRes.score, arithOnly.score);
"""
        cp = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(cp.returncode, 0, f"Node 驗證失敗：\nSTDOUT={cp.stdout}\nSTDERR={cp.stderr}")
        self.assertIn("NODE_PLAN_AUDIT_OK", cp.stdout)

    def test_compliance_no_latex_no_banned_and_standalone_build(self):
        root = Path(__file__).resolve().parent / "holdings"
        for rel in ("phase2_views.py", "os_ui/plan_audit.js", "research_workbench.html"):
            txt = (root / rel).read_text(encoding="utf-8")
            bad = [w for w in BANNED_PHRASES if w in txt]
            syc = [w for w in SYCOPHANCY_PHRASES if w in txt]
            self.assertEqual(bad, [], f"{rel} 含合規禁語：{bad}")
            self.assertEqual(syc, [], f"{rel} 含討好詞：{syc}")
            self.assertNotIn("\\frac", txt, f"{rel} 不得含 LaTeX")
            if rel.endswith(".html"):
                self.assertNotIn("100vh", txt)

        # 驗證離線建置工作檯與獨立 7 圖 HTML 皆正常完成且零禁語
        st = _seed_phase2_store()
        with tempfile.TemporaryDirectory() as td:
            out_wb = build_research_workbench(
                st,
                out_dir=Path(td) / "dash",
                today=dt.date(2026, 11, 20),
                private_dir=Path(td) / "priv",
                ledger_path=Path(td) / "ledger.json",
                factor_lab_min_coverage=9999,
            )
            wb_txt = out_wb.read_text(encoding="utf-8")
            self.assertIn("KLineChart v10.1.1", wb_txt)
            self.assertNotIn("/*__KLINECHARTS_VENDOR__*/", wb_txt)
            assert_clean_debate(wb_txt)

            out_ch = render_standalone_chart_html(st, "3017", out_dir=Path(td) / "dash", include_ua=False)
            ch_txt = out_ch.read_text(encoding="utf-8")
            self.assertIn("KLineChart v10.1.1", ch_txt)
            self.assertIn("LightweightCharts", ch_txt)
            self.assertIn("btnKlineEngine", ch_txt)
            self.assertNotIn("/*__KLINECHARTS_VENDOR__*/", ch_txt)
            assert_clean_debate(ch_txt)
        st.db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
