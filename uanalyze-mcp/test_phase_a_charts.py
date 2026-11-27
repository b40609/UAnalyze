"""Phase A 優分析同款 6 大離線圖表引擎（charts.py）離線單元測試。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from holdings.charts import (
    VENDOR_LWC,
    build_stock_chart_pack,
    build_workbench_chart_packs,
    load_lwc_vendor_js,
    render_standalone_chart_html,
)
from holdings.debate import assert_clean_debate
from holdings.share import render_research_html, sanitize_research_for_share
from holdings.source_tier import TIER_PUBLIC, TIER_UA_DATA, assert_no_private_leak, strip_non_public
from holdings.store import Store
from holdings.workbench import build_research_payload


def _seed_store() -> Store:
    st = Store(":memory:")
    st.upsert("names", [{"code": "3017", "market": "sii", "name": "奇鋐"}])

    # 20 個月底歷史 PER＋近期 10 筆極端日頻（驗證 P1-A1 等權月頻不被日頻拉偏、P1-A3 真實收盤與推估價分線）
    per_rows = []
    px_rows = []
    for i in range(20):
        yr = 2024 + (i // 12)
        mo = (i % 12) + 1
        d = f"{yr}-{mo:02d}-28"
        pe = 15.0 + i * 0.5
        pb = 3.0 + i * 0.1
        per_rows.append({"code": "3017", "date": d, "pe": pe, "pb": pb, "yield": 1.8, "src": "test"})
        # 刻意讓前 5 個月沒有真實收盤價，只留推估價
        if i >= 5:
            close = round(pe * 25.0, 2)
            px_rows.append({"code": "3017", "date": d, "open": close, "high": close, "low": close, "close": close, "volume": 1000, "src": "test"})
    # 最後一個月內再塞 10 筆日頻高 PE（同月只計月底 1 筆進分位數）
    for day in range(10, 20):
        d = f"2025-08-{day:02d}"
        per_rows.append({"code": "3017", "date": d, "pe": 25.0, "pb": 5.0, "yield": 1.2, "src": "test"})
        px_rows.append({"code": "3017", "date": d, "open": 625, "high": 625, "low": 625, "close": 625.0, "volume": 1000, "src": "test"})
    st.upsert("per", per_rows)
    # 額外塞入 260 個交易日完整 OHLC 與外資／投信籌碼，驗證第 7 張日 K＋MA20/60/240＋籌碼副圖聯動
    import datetime as dt
    d0 = dt.date(2025, 1, 2)
    insti_rows = []
    for k in range(260):
        dd = (d0 + dt.timedelta(days=k)).isoformat()
        close = round(450.0 + k * 0.7, 2)
        px_rows.append({
            "code": "3017", "date": dd,
            "open": round(close - 2.0, 2), "high": round(close + 4.0, 2),
            "low": round(close - 5.0, 2), "close": close, "volume": 1500 + k, "src": "test",
        })
        insti_rows.append({
            "code": "3017", "date": dd,
            "foreign_net": float((k % 7 - 3) * 120), "trust": float((k % 5 - 2) * 40),
            "dealer": 10.0, "total": 100.0, "src": "test",
        })
    st.upsert("prices", px_rows)
    st.upsert("insti", insti_rows)

    # 15 個月月營收
    rev_rows = []
    for i in range(15):
        yr = 2025 + (i // 12)
        mo = (i % 12) + 1
        rev_rows.append({
            "code": "3017",
            "date": f"{yr}-{mo:02d}",
            "revenue": (60 + i * 3) * 1e5,
            "yoy": 20.0 + i,
            "mom": 2.0,
            "cum_yoy": 25.0,
            "industry": "電腦及週邊設備業",
            "src": "test",
        })
    st.upsert("revenue", rev_rows)

    # 8 季單季財報（2024Q1～2025Q4）
    fm_rows = []
    for yr in (2024, 2025):
        for q in (1, 2, 3, 4):
            fm_rows.append({
                "code": "3017",
                "date": f"{yr}Q{q}",
                "market": "sii",
                "sector_type": "general",
                "revenue_q": 200e5,
                "cogs_q": 150e5,
                "gross_q": 50e5,
                "opex_q": 20e5,
                "op_inc_q": 30e5,
                "non_op_q": 1e5,
                "pretax_q": 31e5,
                "net_parent_q": 25e5,
                "eps_q": 6.25 if yr == 2024 else 8.0,
                "equity_parent": 400e5,
                "nav_per_share": 100.0,
                "src": "test",
            })
    st.upsert("fin_market", fm_rows)

    st.upsert("fin", [
        {
            "code": "3017", "date": "2025Q3", "revenue": 200e5, "cogs": 150e5, "net_parent": 25e5,
            "inventory": 80e5, "contract_liab": 14e5, "ocf_ttm": 120e5, "capex_ttm": -40e5, "fcf_ttm": 80e5,
            "fcf_period": "2025Q3", "src": "test",
        },
        {
            "code": "3017", "date": "2025Q4", "revenue": 220e5, "cogs": 160e5, "net_parent": 28e5,
            "inventory": 75e5, "contract_liab": 18e5, "ocf_ttm": 135e5, "capex_ttm": -45e5, "fcf_ttm": 90e5,
            "fcf_period": "2025Q4", "src": "test",
        },
    ])
    st.upsert("fin_detail", [
        {
            "code": "3017", "date": "2025Q4", "receivables": 50e5, "ppe": 200e5,
            "depreciation_ytd": 20e5, "amortization_ytd": 2e5, "dep_amort_ttm": 22e5, "capex_ttm_abs": 45e5,
            "inv_raw": 25e5, "inv_wip": 30e5, "inv_fg": 20e5, "inv_note": "財報附註", "src": "test",
        }
    ])
    return st


class TestChartsEngine(unittest.TestCase):
    def test_six_charts_data_and_source_tier_isolation(self):
        st = _seed_store()
        with tempfile.TemporaryDirectory() as td:
            ua_dir = Path(td) / "ua_data"
            ua_dir.mkdir()
            (ua_dir / "2026-11-27.json").write_text(
                json.dumps({
                    "asof": "2026-11-27",
                    "stocks": {
                        "3017": {
                            "code": "3017",
                            "est_date": "2026-11-26",
                            "eps": {"2025": 32.0, "2026f": 44.0, "2027f": 56.0},
                            "source_tier": TIER_UA_DATA,
                        }
                    },
                }),
                encoding="utf-8",
            )
            pack = build_stock_chart_pack(st, "3017", include_ua=True, ua_dir=ua_dir)
            self.assertTrue(pack["river"]["ready"])
            self.assertEqual(len(pack["river"]["pe_mults"]), 5)
            # P1-A1：20 個月等權，不會因為最後月塞了 10 筆日頻而變 30 筆
            self.assertEqual(pack["river"]["sample_months"], 20)
            # P1-A3：早期缺日收盤之真實 price 為 None，不可把反推價偽裝成收盤價
            self.assertIsNone(pack["river"]["price"][0])
            self.assertTrue(pack["river"]["span_label"].startswith("2024-01"))
            self.assertTrue(pack["revenue"]["ready"])
            self.assertEqual(len(pack["revenue"]["months"]), 15)
            self.assertIsNotNone(pack["revenue"]["ma12_b"][-1])
            self.assertTrue(pack["margins"]["ready"])
            self.assertAlmostEqual(pack["margins"]["gm_pct"][-1], 25.0, places=1)
            self.assertAlmostEqual(pack["margins"]["opex_pct"][-1], 10.0, places=1)
            self.assertTrue(pack["inventory"]["ready"])
            self.assertTrue(pack["inventory"]["has_split"])
            self.assertTrue(pack["contract_liab"]["ready"])
            self.assertGreater(pack["contract_liab"]["cl_to_rev_pct"][-1], 5.0)
            self.assertEqual(pack["eps_bridge"]["actual_years"]["2025"], 32.0)
            self.assertEqual(pack["eps_bridge"]["ua_forecast"]["source_tier"], TIER_UA_DATA)
            self.assertEqual(pack["eps_bridge"]["ua_forecast"]["eps"]["2027"], 56.0)
            # 第 7 張圖：還原日 K＋MA20/60/240＋外資／投信副圖聯動與 provenance
            kc = pack["kline_chip"]
            self.assertTrue(kc["ready"])
            self.assertEqual(kc["ohlc_source"], "prices_ohlc")
            self.assertEqual(len(kc["bars"]), 180)
            self.assertTrue(len(kc["ma20"]) == 180 and len(kc["ma60"]) == 180 and len(kc["ma240"]) >= 20)
            self.assertGreater(len(kc["foreign"]), 100)
            self.assertGreater(len(kc["trust"]), 100)
            self.assertIn("provenance", kc)
            self.assertIn("provenance", pack["river"])
            self.assertIn("provenance", pack["eps_bridge"])

            # 驗證對外分享白名單自動剝除法人預估虛線，不留任何私有節點
            cleaned = strip_non_public(pack)
            assert_no_private_leak(cleaned)
            self.assertNotIn("ua_forecast", cleaned["eps_bridge"])

    def test_lwc_vendor_freshness_privacy_and_cmd_palette(self):
        # 1. Apache-2.0 Lightweight Charts v5 離線單檔完整落地
        self.assertTrue(VENDOR_LWC.exists(), "缺少 vendor/lightweight-charts.standalone.min.js")
        lwc_js = load_lwc_vendor_js()
        self.assertIn("Apache-2.0", lwc_js[:400])
        self.assertIn("LightweightCharts", lwc_js)

        # 2. 工作檯頂部資料新鮮度列：本機含優分析共識，對外分享自動剝離只留公開官方表
        st = _seed_store()
        with tempfile.TemporaryDirectory() as td:
            priv = Path(td) / "priv"
            ua_dir = priv / "ua_data"
            ua_dir.mkdir(parents=True)
            (ua_dir / "2025-09-18.json").write_text(json.dumps({"asof": "2025-09-18", "stocks": {}}), encoding="utf-8")
            payload = build_research_payload(
                st,
                private_dir=priv,
                ledger_path=Path(td) / "ledger.json",
                factor_lab_min_coverage=1,
            )
            fr = payload.get("freshness") or {}
            items = fr.get("items") or []
            self.assertTrue(any(it.get("source_tier") == TIER_UA_DATA for it in items), "本機新鮮度列應含優分析共識")
            self.assertTrue(any(it.get("source_tier") == TIER_PUBLIC for it in items), "本機新鮮度列應含公開官方表")

            clean = sanitize_research_for_share(payload)
            assert_no_private_leak(clean)
            clean_items = (clean.get("freshness") or {}).get("items") or []
            self.assertFalse(any(it.get("source_tier") == TIER_UA_DATA for it in clean_items), "分享版不得外流優分析共識新鮮度")
            self.assertTrue(any(it.get("key") == "daily_price" for it in clean_items), "分享版應保留公開官方表新鮮度")

            html_share = render_research_html(clean)
            self.assertIn("LightweightCharts", html_share)
            self.assertIn('id="cmdPalette"', html_share)
            self.assertIn('data-privacy="1"', html_share)
            self.assertNotIn("/*__LWC_VENDOR__*/", html_share)
            self.assertNotIn("/*__ECHARTS_VENDOR__*/", html_share)

        # 3. 持股總表 dashboard.html 同步具備一鍵隱私模式與純 CSS 遮蔽
        dash_tpl = (Path(__file__).resolve().parent / "holdings" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn('id="btnPrivacy"', dash_tpl)
        self.assertIn('html[data-privacy="1"] .priv-mask', dash_tpl)
        self.assertIn("ua_privacy_mode", dash_tpl)
        self.assertNotIn("100vh", dash_tpl)

    def test_standalone_html_and_security_guards(self):
        st = _seed_store()
        # P1-A2：最新一筆 PE 為空（虧損）時，pe_current 必須為 None 絕不拿舊值
        st.upsert("per", [{"code": "3017", "date": "2026-01-15", "pe": None, "pb": 4.2, "yield": 0.0, "src": "test"}])
        pack_loss = build_stock_chart_pack(st, "3017", include_ua=False)
        self.assertIsNone(pack_loss["river"]["pe_current"])
        self.assertIsNone(pack_loss["river"]["pe_percentile"])
        self.assertAlmostEqual(pack_loss["river"]["pb_current"], 4.2, places=2)

        # P1-A4 + P2-A2：以最後實際年度（2025）起逐年連乘整表成長率，且 cagr_pct 不為 tuple
        with tempfile.TemporaryDirectory() as td:
            t_dir = Path(td) / "tables"
            t_dir.mkdir()
            (t_dir / "latest.json").write_text(
                json.dumps({
                    "asof": "2026-02-01",
                    "stocks": {
                        "3017": {
                            "code": "3017",
                            "eps_growth_est": {"2026": 25.0, "2027": 20.0},
                        }
                    },
                }),
                encoding="utf-8",
            )
            p_mt = build_stock_chart_pack(st, "3017", include_ua=True, tables_dir=t_dir)
            fc = p_mt["eps_bridge"]["ua_forecast"]
            self.assertEqual(fc["base_actual_year"], "2025")
            self.assertAlmostEqual(fc["eps"]["2026"], 40.0, places=1)  # 32 * 1.25
            self.assertAlmostEqual(fc["eps"]["2027"], 48.0, places=1)  # 40 * 1.20
            self.assertIsInstance(fc["cagr_pct"], float)
            self.assertEqual(fc["cagr_years"], ["2026", "2027"])

        # P1-A6：惡意路徑穿越代號必被拒絕
        with self.assertRaises(ValueError):
            render_standalone_chart_html(st, "x/../../../probe", include_ua=False)

        packs = build_workbench_chart_packs(st, ["3017", "9999"], include_ua=False)
        self.assertIn("3017", packs)
        self.assertNotIn("9999", packs)
        with tempfile.TemporaryDirectory() as td:
            out_p = render_standalone_chart_html(st, "3017", out_dir=Path(td), include_ua=False)
            self.assertTrue(out_p.exists())
            txt = out_p.read_text(encoding="utf-8")
            self.assertIn("3017 奇鋐", txt)
            self.assertIn("100dvh", txt)
            self.assertIn("btnChart6Mode", txt)
            self.assertIn("btnPrivacy", txt)
            self.assertIn("LightweightCharts", txt)
            self.assertIn("cKline", txt)
            self.assertIn("Provenance", txt)
            self.assertNotIn("100vh", txt)
            assert_clean_debate(txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
