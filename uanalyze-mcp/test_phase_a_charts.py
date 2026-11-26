"""Phase A 優分析同款 6 大離線圖表引擎（charts.py）離線單元測試。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from holdings.charts import build_stock_chart_pack, build_workbench_chart_packs, render_standalone_chart_html
from holdings.debate import assert_clean_debate
from holdings.source_tier import TIER_UA_DATA, assert_no_private_leak, strip_non_public
from holdings.store import Store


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
    st.upsert("prices", px_rows)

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

            # 驗證對外分享白名單自動剝除法人預估虛線，不留任何私有節點
            cleaned = strip_non_public(pack)
            assert_no_private_leak(cleaned)
            self.assertNotIn("ua_forecast", cleaned["eps_bridge"])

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
            self.assertNotIn("100vh", txt)
            assert_clean_debate(txt)


if __name__ == "__main__":
    unittest.main(verbosity=2)
