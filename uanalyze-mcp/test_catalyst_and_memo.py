"""UAnalyze 6.0 前瞻情報引擎、全球驅動傳導與買方備忘錄（mode="memo"）自動化測試。"""
from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path

from holdings.catalyst_engine import (
    GLOBAL_DRIVERS,
    add_catalyst,
    extract_industry_kpis,
    get_management_credibility,
    get_upcoming_catalysts,
    map_stock_to_drivers,
    record_guidance_check,
    simulate_driver_shock,
)
from holdings.store import Store

AS_OF = dt.date(2026, 12, 22)  # 驅動因子與月營收都有效期，測試一律固定日期，不隨執行當天變紅


class TestCatalystAndBuySideMemo(unittest.TestCase):
    def test_global_driver_mapping_and_shock_simulation(self):
        m_tsmc = map_stock_to_drivers("2330", business_model_id="moat_heavy_capex", industry="半導體業", today=AS_OF)
        tw_ids = {d["driver_id"] for d in m_tsmc["tailwinds"]}
        self.assertIn("tsmc_cowos_capex", tw_ids)

        m_ip = map_stock_to_drivers("3529", business_model_id="asset_light_design_retail", industry="半導體業", today=AS_OF)
        hw_ids = {d["driver_id"] for d in m_ip["headwinds"]}
        self.assertIn("fed_rates_higher_for_longer", hw_ids)

        shock_pos = simulate_driver_shock("megawatt_wall_power", direction="positive", today=AS_OF)
        self.assertIn("1519", shock_pos["primary_beneficiary_codes"])
        self.assertIn("2404", shock_pos["primary_beneficiary_codes"])

        shock_neg = simulate_driver_shock("tsmc_cowos_capex", direction="negative", today=AS_OF)
        self.assertIn("2330", shock_neg["primary_pressured_codes"])

        bad = simulate_driver_shock("nonexistent_driver", today=AS_OF)
        self.assertIn("error", bad)
        self.assertEqual(set(bad["available_drivers"]), set(GLOBAL_DRIVERS.keys()))

    def test_industry_specific_kpis_differ_by_business_model(self):
        card_equip = {
            "code": "2404",
            "name": "漢唐",
            "close": 907.0,
            "close_date": "2026-12-18",
            "business_model": {"id": "custom_equipment", "label": "長交期客製設備／廠務／重電工程型", "cl_to_rev_latest": 85.4},
            "fin_market": {"gross_margin_q": 26.2, "gm_qoq_pp": 2.6, "op_margin_q": 22.1},
            "revenue": {"cum_yoy": 57.9},
        }
        card_cyc = {
            "code": "2603",
            "name": "長榮",
            "close": 200.0,
            "close_date": "2026-12-18",
            "business_model": {"id": "commodity_cyclical", "label": "標準品大宗景氣循環型"},
            "pb_pos": {"pb": 1.1, "pct": 25.0},
            "pe_pos": {"pe": 4.2, "pct": 10.0},
            "fin_market": {"gross_margin_q": 30.0, "gm_qoq_pp": -4.0},
        }
        kpi_equip = extract_industry_kpis(card_equip)
        kpi_cyc = extract_industry_kpis(card_cyc)

        names_equip = [k["name"] for k in kpi_equip["kpis"]]
        names_cyc = [k["name"] for k in kpi_cyc["kpis"]]
        self.assertTrue(any("合約負債" in n for n in names_equip))
        self.assertTrue(any("PB 百分位" in n for n in names_cyc))
        self.assertNotEqual(names_equip, names_cyc)

    def test_catalyst_and_management_credibility_ledger(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "catalysts.json"
            add_catalyst(
                date="2027-02-10",
                title="法說會公布 2027 衛星板擴產進度",
                codes=["2313"],
                verify_metric="V3 層數升級與資本支出金額",
                source="unit_test",
                path=p,
            )
            cats = get_upcoming_catalysts("2313", today=dt.date(2026, 12, 21), horizon_days=90, path=p)
            self.assertTrue(any(c["title"] == "法說會公布 2027 衛星板擴產進度" for c in cats))

            record_guidance_check(code="2330", period="2026Q2", metric="毛利率", guided="53-55%", actual="56.1%", verdict="beat", path=p)
            record_guidance_check(code="2330", period="2026Q3", metric="營收", guided="23B", actual="23.5B", verdict="beat", path=p)
            record_guidance_check(code="2330", period="2026Q4", metric="CapEx", guided="60B", actual="62B", verdict="meet", path=p)
            cred = get_management_credibility("2330", path=p)
            self.assertEqual(cred["sample_count"], 3)
            self.assertEqual(cred["hit_rate_pct"], 100.0)
            self.assertIn("高誠信", cred["label"])

    def test_p1_4_externalized_global_drivers_override(self):
        from holdings.catalyst_engine import load_global_drivers, upsert_global_driver

        with tempfile.TemporaryDirectory() as td:
            drv_p = Path(td) / "global_drivers.json"
            base = load_global_drivers(path=drv_p, today=AS_OF)
            self.assertIn("tsmc_cowos_capex", base)
            upsert_global_driver(
                "tsmc_cowos_capex",
                {"current_state": "2027 CoWoS 產能上修至 230 萬片（動態覆寫測試）"},
                path=drv_p,
            )
            reloaded = load_global_drivers(path=drv_p, today=AS_OF)
            self.assertIn("230 萬片", reloaded["tsmc_cowos_capex"]["current_state"])

    def test_p2_5_portfolio_driver_exposure_xray(self):
        from holdings.catalyst_engine import analyze_portfolio_driver_exposure

        xray = analyze_portfolio_driver_exposure({"2330": 35.0, "2404": 25.0, "3711": 20.0, "2383": 20.0}, today=AS_OF)
        self.assertGreaterEqual(len(xray["exposures"]), 1)
        top = xray["exposures"][0]
        self.assertGreaterEqual(top["tailwind_weight_pct"], 50.0)
        self.assertTrue(len(xray["concentration_warnings"]) >= 1)

    def test_adversarial_no_apples_to_oranges_gap(self):
        """禁止拿 1 年累計營收 YoY 去減 5 年反推 DCF 隱含成長。"""
        from holdings.catalyst_engine import diagnose_expectation_gap

        fake_card = {
            "code": "9999",
            "industry": "其他電子業",
            "ttm_eps": 5.0,
            "dcf": {"implied": 10.0, "consensus_cagr": None},
            "revenue": {"cum_yoy": 85.0},
            "fin_market": {"core_purity_pct": 95.0},
            "business_model": {"id": "general_operating", "label": "一般製造"},
        }
        eg = diagnose_expectation_gap(fake_card, {"tailwinds": [], "headwinds": []})
        self.assertIsNone(eg["expectation_gap_pp"])
        self.assertNotIn("正向預期差", eg["stance"])
        self.assertTrue(any("蘋果比橘子" in w for w in eg["evidence_warnings"]))

    def test_adversarial_driver_ttl_expiry_and_unmapped_blindspot(self):
        """過期全球驅動必須自動停用；組合中未映射權重 >= 30% 必須觸發盲區警示。"""
        from holdings.catalyst_engine import analyze_portfolio_driver_exposure, load_global_drivers

        future_active = load_global_drivers(today=dt.date(2028, 1, 1), include_expired=False)
        self.assertEqual(len(future_active), 0)

        xray_unmapped = analyze_portfolio_driver_exposure(
            {"2330": 30.0, "9991": 35.0, "9992": 35.0},
            today=dt.date(2026, 12, 21),
        )
        self.assertAlmostEqual(xray_unmapped["unmapped_weight_pct"], 70.0, places=1)
        self.assertTrue(any("未映射盲區" in w for w in xray_unmapped["blindspot_warnings"]))

        xray_expired = analyze_portfolio_driver_exposure(
            {"2330": 60.0, "2404": 40.0},
            today=dt.date(2028, 1, 1),
        )
        self.assertGreater(len(xray_expired["expired_drivers_skipped"]), 0)
        self.assertTrue(any("驅動時效警示" in w for w in xray_expired["blindspot_warnings"]))

    def test_v4_parse_fundraising_announcement(self):
        """v4：確定性解析 CB／現金增資／私募公告並計算轉換後稀釋率，缺欄不編造數字。"""
        from holdings.catalyst_engine import parse_fundraising_announcement

        r_cb = parse_fundraising_announcement(
            "董事會決議發行國內第三次無擔保轉換公司債，發行總額新台幣15億元，暫定轉換價格150元",
            outstanding_shares=100_000_000,
        )
        self.assertTrue(r_cb["matched"])
        self.assertEqual(r_cb["fundraising_type"], "cb_issue")
        self.assertEqual(r_cb["estimated_new_shares"], 10_000_000.0)
        self.assertEqual(r_cb["estimated_dilution_pct"], 9.09)
        self.assertEqual(r_cb["missing_fields"], [])

        r_ri = parse_fundraising_announcement(
            "辦理現金增資發行 8,000 張普通股，認購價 65 元",
            outstanding_shares=50_000_000,
        )
        self.assertTrue(r_ri["matched"])
        self.assertEqual(r_ri["fundraising_type"], "rights_issue")
        self.assertEqual(r_ri["estimated_dilution_pct"], 13.79)

        r_miss = parse_fundraising_announcement("董事會通過私募普通股案，定價日另行公告")
        self.assertTrue(r_miss["matched"])
        self.assertIsNone(r_miss["estimated_dilution_pct"])
        self.assertTrue(len(r_miss["missing_fields"]) >= 1)

        r_none = parse_fundraising_announcement("公告本公司召開法人說明會")
        self.assertFalse(r_none["matched"])

    def test_v7_global_drivers_expanded_eu_jp_kr_coverage(self):
        """v7：驗證 12 大全球驅動因子涵蓋美歐日韓（ASML、村田 MLCC、Apple 2nm、Maersk 航運）並正確映射台股。"""
        from holdings.catalyst_engine import GLOBAL_DRIVERS, map_stock_to_drivers

        self.assertGreaterEqual(len(GLOBAL_DRIVERS), 12)
        for key in ("asml_wfe_semicap_cycle", "jp_kr_mlcc_capacity_wall", "apple_edge_ai_vs_bom_squeeze", "global_shipping_overcapacity"):
            self.assertIn(key, GLOBAL_DRIVERS)

        m_3680 = map_stock_to_drivers("3680", today=AS_OF)
        self.assertIn("asml_wfe_semicap_cycle", m_3680["matched_driver_ids"])
        m_2327 = map_stock_to_drivers("2327", today=AS_OF)
        self.assertIn("jp_kr_mlcc_capacity_wall", m_2327["matched_driver_ids"])
        m_3008 = map_stock_to_drivers("3008", today=AS_OF)
        self.assertIn("apple_edge_ai_vs_bom_squeeze", m_3008["matched_driver_ids"])
        m_2603 = map_stock_to_drivers("2603", today=AS_OF)
        self.assertTrue(any(h["driver_id"] == "global_shipping_overcapacity" for h in m_2603["headwinds"]))
        m_2618 = map_stock_to_drivers("2618", today=AS_OF)
        self.assertTrue(any(t["driver_id"] == "global_shipping_overcapacity" for t in m_2618["tailwinds"]))

    def test_v7_global_bellwether_spillover_us_eu_jp_kr_and_negation(self):
        """v7：驗證美歐日韓 18 大龍頭外溢解析器（含否定詞防護：'no slowdown' 不得誤判為負向）。"""
        import datetime as _dt
        import tempfile
        from holdings.catalyst_engine import analyze_global_bellwether_transcript, list_global_bellwethers

        all_bw = list_global_bellwethers()
        self.assertGreaterEqual(len(all_bw), 18)
        regions = {x["region"] for x in all_bw}
        self.assertEqual(regions, {"US", "EU", "JP", "KR"})

        # JP TEL：否定詞「尚未看到需求放緩」＋「WFE 30%」必須判為正向外溢
        r_tel = analyze_global_bellwether_transcript(
            "8035.T",
            "Tokyo Electron CFO stated we see no WFE decline and 尚未看到需求放緩 through 2027-2028, with 2027 WFE growing 30%.",
        )
        self.assertTrue(r_tel["ok"])
        self.assertEqual(r_tel["region"], "JP")
        self.assertEqual(r_tel["direction"], "tailwind_boost")
        self.assertIn("3131", r_tel["taiwan_beneficiaries"])

        # EU Maersk：紅海復航＋運力過剩必須判為 headwind_shock，長榮/陽明/萬海進承壓鏈
        r_msk = analyze_global_bellwether_transcript(
            "MAERSK-B.CO",
            "Maersk expects earnings hit from Red Sea return and overcapacity with new vessels driving falling freight rates.",
        )
        self.assertEqual(r_msk["direction"], "headwind_shock")
        self.assertIn("2603", r_msk["taiwan_pressured"])

        # KR SK Hynix + auto_log_catalyst 寫入暫存帳本
        with tempfile.TemporaryDirectory() as td:
            cp = Path(td) / "cat.json"
            r_sk = analyze_global_bellwether_transcript(
                "000660.KS",
                "SK Hynix HBM4 capacity is sold out through 2027 with TSMC base die collaboration.",
                today=_dt.date(2026, 12, 21),
                catalyst_path=cp,
                auto_log_catalyst=True,
            )
            self.assertEqual(r_sk["direction"], "tailwind_boost")
            self.assertIsNotNone(r_sk["logged_catalyst"])
            self.assertIn("2330", r_sk["taiwan_beneficiaries"])
            self.assertTrue(cp.exists())

    def test_v8_fred_parser_and_offline_fallback(self):
        """v8：驗證 FRED 官方 API JSON 解析（含 '.' 缺值過濾）與部分斷網容錯退回。"""
        import tempfile
        from holdings.fred_api import parse_observations
        from holdings.global_forecast import sync_global_macro_fred

        sample = b'{"observations":[{"date":"2026-12-17","value":"4.91"},{"date":"2026-12-18","value":"."},{"date":"2026-12-19","value":"4.98"}]}'
        pts = parse_observations(sample)
        self.assertEqual(pts, [("2026-12-17", 4.91), ("2026-12-19", 4.98)])

        def mock_fetch(url, sid):
            if sid == "DGS10":
                return b'{"observations":[{"date":"2026-12-20","value":"5.05"}]}'
            raise OSError("offline")

        with tempfile.TemporaryDirectory() as td:
            outp = Path(td) / "macro.json"
            snap = sync_global_macro_fred(out_path=outp, fetcher=mock_fetch)
            self.assertEqual(snap["us10y"], 5.05)
            self.assertEqual(snap["updated_fields"], ["us10y"])
            self.assertEqual(len(snap["errors"]), 8)
            self.assertTrue(outp.exists())

    def test_v8_global_macro_regime_five_states(self):
        """v8：驗證 5 態全球總經體制時鐘確定性分類。"""
        from holdings.global_forecast import classify_global_macro_regime

        r_crisis = classify_global_macro_regime({"hy_oas": 5.6, "vix": 32.0, "us10y": 4.2, "curve_10y2y": 0.4})
        self.assertEqual(r_crisis["regime_id"], "risk_off_crisis")

        r_late = classify_global_macro_regime({"hy_oas": 3.5, "vix": 19.0, "us10y": 4.5, "curve_10y2y": -0.35})
        self.assertEqual(r_late["regime_id"], "late_cycle_credit_watch")

        r_stag = classify_global_macro_regime({"hy_oas": 2.9, "vix": 18.0, "us10y": 4.98, "curve_10y2y": 0.25, "dxy_broad": 106.3})
        self.assertEqual(r_stag["regime_id"], "stagflation_tightening")

        r_ref = classify_global_macro_regime({"hy_oas": 2.8, "vix": 16.0, "us10y": 4.2, "curve_10y2y": 0.5, "dxy_broad": 101.0, "copper": 9500.0})
        self.assertEqual(r_ref["regime_id"], "reflation_capex_boom")

        r_gold = classify_global_macro_regime({"hy_oas": 2.7, "vix": 14.0, "us10y": 3.6, "curve_10y2y": 0.6, "dxy_broad": 100.0, "copper": 8500.0})
        self.assertEqual(r_gold["regime_id"], "goldilocks_expansion")

    def test_v8_brier_score_calibration_ledger_math(self):
        """v8：驗證 Brier Score = (p-y)^2、Brier Skill Score 與分桶校準度精確數學。"""
        import tempfile
        from holdings.global_forecast import (
            compute_brier_calibration_report,
            record_forecast_prediction,
            resolve_forecast_prediction,
        )

        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "fc_ledger.json"
            p1 = record_forecast_prediction(code="2330", question="Q4 rev YoY > 25%", prob_yes=0.70, resolve_by="2027-01-10", path=fp)
            p2 = record_forecast_prediction(code="3625", question="Q4 GM expand", prob_yes=0.20, resolve_by="2027-01-10", path=fp)
            p3 = record_forecast_prediction(code="2383", question="M9 rev record", prob_yes=0.80, resolve_by="2027-01-10", path=fp)
            p4 = record_forecast_prediction(code="2603", question="SCFI rebound", prob_yes=0.40, resolve_by="2027-01-10", path=fp)

            resolve_forecast_prediction(p1["id"], True, path=fp)   # (0.7-1)^2 = 0.09
            resolve_forecast_prediction(p2["id"], False, path=fp)  # (0.2-0)^2 = 0.04
            resolve_forecast_prediction(p3["id"], True, path=fp)   # (0.8-1)^2 = 0.04
            resolve_forecast_prediction(p4["id"], False, path=fp)  # (0.4-0)^2 = 0.16

            rep = compute_brier_calibration_report(path=fp)
            self.assertEqual(rep["resolved_count"], 4)
            self.assertAlmostEqual(rep["mean_brier_score"], 0.0825, places=4)
            self.assertGreater(rep["brier_skill_score"], 0.6)
            self.assertTrue(len(rep["calibration_buckets"]) >= 3)

    def test_v9_pillar4_rev_momentum_strong_and_weak_wired(self):
        """v9：驗證第四柱正確對接 notify.compute_monthly_revenue_run_rate 的 rev_momentum_strong / weak 鍵值。"""
        from holdings.global_forecast import synthesize_global_forecast

        st = Store(":memory:")
        try:
            st.upsert("names", [{"code": "2330", "name": "台積電", "market": "sii"}])
            # 2026-10 / 2026-11 月營收年增 +35% 且毛利無惡化 → 應觸發 rev_momentum_strong (+0.30)
            st.upsert("revenue", [
                {"code": "2330", "date": "2026-10", "revenue": 1350.0, "yoy": 35.0, "mom": 5.0, "cum_yoy": 30.0},
                {"code": "2330", "date": "2026-11", "revenue": 1350.0, "yoy": 35.0, "mom": 0.0, "cum_yoy": 31.0},
            ])
            st.db.execute(
                "INSERT OR REPLACE INTO fin_market(code, date, market, revenue_q, gross_q) VALUES(?,?,?,?,?)",
                ("2330", "2026Q2", "sii", 1000.0, 540.0),
            )
            st.db.execute(
                "INSERT OR REPLACE INTO fin_market(code, date, market, revenue_q, gross_q) VALUES(?,?,?,?,?)",
                ("2330", "2026Q3", "sii", 1100.0, 610.0),
            )
            st.db.commit()
            card = {
                "code": "2330",
                "name": "台積電",
                "business_model": {"id": "moat_heavy_capex"},
                "buy_side_memo": {"evidence_grade": "A", "expectation_gap": {}, "global_drivers": {}},
            }
            fc = synthesize_global_forecast(card, store=st, today=AS_OF)
            p4 = fc["factor_attribution"][3]
            self.assertEqual(p4["delta"], 0.30)
            self.assertIn("超前", p4["signal"])
        finally:
            st.db.close()

    def test_v9_macro_regime_transition(self):
        """v9：驗證全球總經體制切換偵測（notify 警示整合未併，不在此測）。"""
        from holdings.global_forecast import detect_macro_regime_transition

        prev_m = {"us10y": 4.2, "curve_10y2y": 0.4, "hy_oas": 2.8, "vix": 15.0, "dxy_broad": 102.0, "usdjpy": 150.0, "brent": 72.0, "copper": 9200.0}
        cur_m = {"us10y": 5.1, "curve_10y2y": -0.2, "hy_oas": 5.4, "vix": 31.0, "dxy_broad": 108.0, "usdjpy": 162.0, "brent": 94.0, "copper": 8400.0}

        tr = detect_macro_regime_transition(prev_m, cur_m)
        self.assertTrue(tr["changed"])
        self.assertTrue(tr["regime_changed"])
        self.assertEqual(tr["cur_regime_id"], "risk_off_crisis")
        self.assertTrue(len(tr["new_stress_flags"]) >= 2)

    def test_v9_walkforward_backtest_point_in_time_and_ablation(self):
        """v9：驗證歷史季度 Point-in-Time Walk-Forward 回測、逐柱消融與樣本外 Platt 校準數學。"""
        from holdings.global_forecast import backtest_global_forecast_walkforward

        st = Store(":memory:")
        try:
            # 建立 4 個連續季度（2025Q3~2026Q2）與 2 檔測試股，確保可跑 2 組走勢 pair 與 1 組 OOS holdout
            qs = ["2025Q3", "2025Q4", "2026Q1", "2026Q2"]
            for idx, q in enumerate(qs):
                # 2330：穩定成長
                st.db.execute(
                    """INSERT INTO fin_market(code, date, market, revenue_q, gross_q, op_inc_q, eps_q, share_capital, equity_parent, non_current_liab)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    ("2330", q, "sii", 1000 + idx * 200, 550 + idx * 120, 400 + idx * 100, 10.0 + idx * 2.0, 259000, 3000000, 500000),
                )
                # 2603：獲利逐季下滑
                st.db.execute(
                    """INSERT INTO fin_market(code, date, market, revenue_q, gross_q, op_inc_q, eps_q, share_capital, equity_parent, non_current_liab)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    ("2603", q, "sii", 1000 - idx * 180, 300 - idx * 70, 250 - idx * 60, 8.0 - idx * 2.0, 21000, 400000, 100000),
                )
            st.db.commit()

            res = backtest_global_forecast_walkforward(st, codes=["2330", "2603"], target="eps")
            self.assertTrue(res["ok"])
            self.assertEqual(res["sample_count"], 4)
            self.assertEqual(res["quarters_evaluated"], ["2025Q4->2026Q1", "2026Q1->2026Q2"])
            self.assertLess(res["mean_brier_score"], res["baseline_brier_score"])
            self.assertGreater(res["brier_skill_score"], 0.0)
            self.assertEqual(len(res["pillar_ablation"]), 4)
            self.assertTrue(res["oos_temperature_calibration"]["available"])
            self.assertEqual(res["oos_temperature_calibration"]["holdout_pair"], "2026Q1->2026Q2")
        finally:
            st.db.close()

    def test_v10_platt_calibration_and_overhang_separation(self):
        """v10：驗證 synthesize_global_forecast 支援 Platt 校準參數並明確分離基本面與稀釋護欄對數勝算。"""
        import json as _json
        from holdings.global_forecast import LIVE_PILLAR_SCOPE, synthesize_global_forecast

        card = {
            "code": "2330",
            "name": "台積電",
            "business_model": {"id": "moat_heavy_capex"},
            "buy_side_memo": {
                "evidence_grade": "A",
                "expectation_gap": {"expectation_gap_pp": 12.0, "is_cyclical": False, "stance": "正向預期差"},
                "global_drivers": {"tailwinds": [{"id": "tsmc_cowos_capex"}], "headwinds": []},
            },
            "dilution_risk": {"severity": "moderate", "overhang_flags": ["ncl_jump"], "summary": "長債微升"},
        }
        raw_fc = synthesize_global_forecast(card)
        cal = {"temperature": 1.25, "intercept": 0.9, "source": "oos_platt_yoy_op_inc"}
        # 三～四柱回測估出的參數不得套到九柱分數（範圍不符 → 拒用並寫明原因）
        rejected = synthesize_global_forecast(card, calibration=cal)
        self.assertFalse(rejected["calibration_applied"]["active"])
        self.assertTrue(rejected["calibration_applied"]["rejected_reason"])
        cal_fc = synthesize_global_forecast(card, calibration={**cal, "pillar_scope": LIVE_PILLAR_SCOPE})

        self.assertFalse(raw_fc["calibration_applied"]["active"])
        self.assertTrue(cal_fc["calibration_applied"]["active"])
        self.assertEqual(cal_fc["calibration_applied"]["temperature"], 1.25)
        self.assertEqual(cal_fc["log_odds_breakdown"]["overhang_penalty"], -0.2)
        self.assertGreater(cal_fc["log_odds_breakdown"]["fundamental"], 0.0)
        # 加上正基準截距後，多頭機率必須高於未校準版本且三情境加總仍為 100%
        self.assertGreater(cal_fc["scenario_probabilities"]["bull_pct"], raw_fc["scenario_probabilities"]["bull_pct"])
        sp = cal_fc["scenario_probabilities"]
        self.assertAlmostEqual(sp["bull_pct"] + sp["base_pct"] + sp["bear_pct"], 100.0, places=1)
        blob = _json.dumps(cal_fc, ensure_ascii=False)
        for banned in ("強力買進", "建議買進", "建議賣出", "停損價", "目標價"):
            self.assertNotIn(banned, blob)

    def test_v11_macro_stress_matrix_five_historical_shocks(self):
        """v11：驗證單一個股 5 大歷史總經衝擊壓力測試與體制脆弱度擺幅計算。"""
        from holdings.global_forecast import simulate_macro_stress_matrix

        card = {
            "code": "2330",
            "name": "台積電",
            "business_model": {"id": "asset_light_design_retail"},
            "buy_side_memo": {
                "evidence_grade": "A",
                "expectation_gap": {"expectation_gap_pp": 10.0, "is_cyclical": False, "stance": "正向預期差"},
                "global_drivers": {"tailwinds": [{"id": "tsmc_cowos_capex"}], "headwinds": []},
            },
        }
        res = simulate_macro_stress_matrix(card)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["scenarios"]), 5)
        self.assertGreater(res["max_regime_swing"], 0.0)
        self.assertEqual(res["worst_scenario"]["shock_id"], "2020_credit_liquidity_crisis")
        self.assertGreater(res["best_scenario"]["asymmetry_score"], res["worst_scenario"]["asymmetry_score"])

    def test_v11_auto_resolve_forecast_ledger_deterministic(self):
        """v11：驗證預測帳本到期自動對照 market.db 結算（op_inc_yoy / rev_yoy）與精確 Brier 計算。"""
        import datetime as _dt
        import json as _json
        import tempfile
        from holdings.global_forecast import auto_resolve_forecast_ledger, record_forecast_prediction

        st = Store(":memory:")
        try:
            st.db.execute("INSERT INTO fin_market(code, date, market, op_inc_q) VALUES(?,?,?,?)", ("2330", "2025Q3", "sii", 100.0))
            st.db.execute("INSERT INTO fin_market(code, date, market, op_inc_q) VALUES(?,?,?,?)", ("2330", "2026Q3", "sii", 130.0))
            st.upsert("revenue", [{"code": "2603", "date": "2026-10", "revenue": 1000.0, "yoy": -18.5, "mom": -2.0, "cum_yoy": -10.0}])
            st.db.commit()

            with tempfile.TemporaryDirectory() as td:
                fp = Path(td) / "ledger.json"
                record_forecast_prediction(code="2330", question="2330 op_inc YoY > 20%", prob_yes=0.80, resolve_by="2026-12-01", metric="op_inc_yoy", threshold=20.0, path=fp)
                record_forecast_prediction(code="2603", question="2603 rev YoY > 0%", prob_yes=0.20, resolve_by="2026-12-01", metric="rev_yoy", threshold=0.0, path=fp)
                # 發出日固定在 11/01：2026Q3（11/14 可得）與 10 月營收（11/10 可得）都在發出後、到期前才公告
                rows = _json.loads(fp.read_text(encoding="utf-8"))
                for r in rows:
                    r["issued_at"] = "2026-11-01T09:00:00"
                fp.write_text(_json.dumps(rows, ensure_ascii=False), encoding="utf-8")
                res = auto_resolve_forecast_ledger(st, path=fp, today=_dt.date(2026, 12, 21))
                self.assertTrue(res["ok"])
                self.assertEqual(res["newly_resolved_count"], 2)
                # (0.8-1)^2 = 0.04, (0.2-0)^2 = 0.04 -> mean Brier = 0.04
                self.assertAlmostEqual(res["brier_report"]["mean_brier_score"], 0.04, places=4)
        finally:
            st.db.close()

    def test_v12_global_signals_parsers_cboe_taifex_cftc(self):
        """v12：驗證 CBOE SKEW CSV、TAIFEX PutCallRatio JSON 與 CFTC COT Socrata JSON 解析器。"""
        import json as _json
        from holdings.global_signals import (
            parse_cboe_skew_csv,
            parse_cftc_cot_json,
            parse_taifex_put_call_json,
        )

        # 1. CBOE SKEW CSV (MM/DD/YYYY + 60d z-score)
        rows = ["DATE,SKEW"] + [f"11/{d:02d}/2026,{128.0 + (d % 5)}" for d in range(1, 21)] + ["12/18/2026,152.4"]
        skew = parse_cboe_skew_csv("\n".join(rows).encode("utf-8"))
        self.assertTrue(skew["ok"])
        self.assertEqual(skew["date"], "2026-12-18")
        self.assertAlmostEqual(skew["latest"], 152.4, places=1)
        self.assertGreater(skew["zscore_60d"], 2.0)

        # 2. TAIFEX Put/Call Ratio JSON
        tfx_raw = _json.dumps([
            {"Date": "20261217", "PutCallOIRatio": "110.5", "PutCallVolumeRatio": "98.2"},
            {"Date": "20261218", "PutCallOIRatio": "124.8", "PutCallVolumeRatio": "115.0"},
        ]).encode("utf-8")
        tfx = parse_taifex_put_call_json(tfx_raw)
        self.assertTrue(tfx["ok"])
        self.assertEqual(tfx["date"], "2026-12-18")
        self.assertAlmostEqual(tfx["oi_ratio_pct"], 124.8, places=1)

        # 3. CFTC COT TFF Socrata JSON
        cot_rows = [
            {
                "report_date_as_yyyy_mm_dd": f"2026-10-{d:02d}T00:00:00.000",
                "market_and_exchange_names": "E-MINI S&P 500 - CME",
                "open_interest_all": "2000000",
                "asset_mgr_positions_long": str(700000 + d * 1000),
                "asset_mgr_positions_short": "500000",
                "lev_money_positions_long": "250000",
                "lev_money_positions_short": "350000",
            }
            for d in range(1, 10)
        ]
        cot = parse_cftc_cot_json(_json.dumps(cot_rows).encode("utf-8"))
        self.assertTrue(cot["ok"])
        self.assertIn("E-MINI S&P 500", cot["market"])
        self.assertGreater(cot["asset_mgr_net_pct_oi"], 10.0)
        self.assertLess(cot["lev_money_net_pct_oi"], 0.0)

    def test_v12_prediction_markets_polymarket_nested_json_and_kalshi_v2(self):
        """v12：驗證 Polymarket 巢狀 JSON 字串與 Data v2 歷史序列，以及 Kalshi v2 fp 欄位解析。"""
        import json as _json
        from holdings.global_signals import (
            parse_kalshi_markets,
            parse_polymarket_events,
            parse_polymarket_v2_history,
        )

        # Polymarket Gamma: outcomes & outcomePrices 為巢狀 JSON 字串
        pm_raw = _json.dumps([
            {
                "title": "US Recession in 2027?",
                "markets": [
                    {
                        "question": "Will the US enter a recession in 2027?",
                        "outcomes": '["Yes", "No"]',
                        "outcomePrices": '["0.44", "0.56"]',
                        "volumeNum": 1500000,
                    }
                ],
            },
            {
                "title": "Fed decision in January?",
                "endDate": "2027-01-27T00:00:00Z",
                "markets": [
                    {
                        "question": "Will the Fed decrease interest rates by 25 bps after the January 2027 meeting?",
                        "groupItemTitle": "25 bps decrease",
                        "outcomes": '["Yes", "No"]',
                        "outcomePrices": '["0.65", "0.35"]',
                        "volumeNum": 800000,
                    }
                ],
            },
        ]).encode("utf-8")
        pm = parse_polymarket_events(pm_raw, today=dt.date(2026, 12, 22))
        self.assertTrue(pm["ok"])
        self.assertEqual(pm["matched_count"], 2)
        self.assertAlmostEqual(pm["topic_probs"]["us_recession_prob"], 0.44, places=3)
        self.assertAlmostEqual(pm["topic_probs"]["fed_cut_prob"], 0.65, places=3)

        hist = parse_polymarket_v2_history(_json.dumps({"history": [{"t": 1700000000, "p": 0.41}, {"t": 1700086400, "p": 0.44}]}).encode("utf-8"))
        self.assertEqual(len(hist), 2)
        self.assertAlmostEqual(hist[-1][1], 0.44, places=3)

        # Kalshi v2: bids-only (yes_bid + no_bid) & volume_24h_fp / open_interest_fp
        ka_raw = _json.dumps({
            "markets": [
                {
                    "ticker": "KXRECESSION-27",
                    "title": "US Recession declared in 2027",
                    "yes_bid": 40,
                    "no_bid": 56,
                    "volume_24h_fp": "12500.5",
                    "open_interest_fp": "85000.0",
                }
            ]
        }).encode("utf-8")
        ka = parse_kalshi_markets(ka_raw)
        self.assertTrue(ka["ok"])
        self.assertEqual(ka["matched_count"], 1)
        # yes_bid=0.40, yes_ask=1-0.56=0.44 -> midpoint 0.42
        self.assertAlmostEqual(ka["topic_probs"]["us_recession_prob"], 0.42, places=3)

    def test_v12_gdelt_doc_v2_valid_and_http200_plaintext_trap(self):
        """v12：驗證 GDELT DOC 2.0 聲量突波解析，並防範 HTTP 200 純文字錯誤陷阱。"""
        import json as _json
        from holdings.global_signals import parse_gdelt_doc_response

        # HTTP 200 純文字錯誤陷阱
        trap = parse_gdelt_doc_response(
            b"Your query was too short or too long.",
            content_type="text/html; charset=utf-8",
        )
        self.assertFalse(trap["ok"])
        self.assertIn("非 JSON", trap["error"])

        # 正常 TimelineVol JSON（尾端突波）
        pts = [{"date": f"202612{d:02d}T000000Z", "value": 0.5} for d in range(1, 15)]
        pts.append({"date": "20261218T000000Z", "value": 4.2})
        ok_res = parse_gdelt_doc_response(
            _json.dumps({"timeline": [{"series": "Volume Intensity", "data": pts}]}).encode("utf-8"),
            content_type="application/json",
            mode="TimelineVol",
        )
        self.assertTrue(ok_res["ok"])
        self.assertGreater(ok_res["zscore"], 2.5)

    def test_v12_pillar7_tail_risk_and_vix_term_structure(self):
        """v12：驗證 VIX/VIX3M 倒掛、第七柱尾端風險壓抑與 ACI 區間輸出（零違規禁語）。"""
        import json as _json
        import tempfile
        from holdings.global_forecast import classify_global_macro_regime, synthesize_global_forecast
        from holdings.global_signals import score_global_signals_pillar, sync_global_signals

        # VIX 期限結構倒掛觸發 stress flag
        reg = classify_global_macro_regime({"vix": 25.0, "vix3m": 22.0})
        self.assertGreaterEqual(reg["signals"]["vix_term_ratio"], 1.13)
        self.assertTrue(any("期限結構倒掛" in f for f in reg["stress_flags"]))

        # 極端尾端訊號觸發第七柱負向 delta 與多項紅旗
        stress_sig = {
            "source": "test_stress",
            "cboe_skew": {"latest": 155.0},
            "taifex_put_call": {"oi_ratio_pct": 78.0},
            "cftc_cot": {"net_zscore": 2.1},
            "prediction_markets": {"us_recession_prob": 0.48, "fed_cut_prob": 0.30},
            "gdelt_geo_supply": {"vol_zscore": 2.8, "tone_latest": -4.5},
        }
        p7 = score_global_signals_pillar(stress_sig, reg["signals"])
        self.assertLessEqual(p7["delta"], -0.40)
        self.assertGreaterEqual(len(p7["tail_risk_flags"]), 4)

        # sync_global_signals 單一來源故障時容錯隔離
        def _fake_fetcher(name, url):
            if name == "taifex_put_call":
                return b'[{"Date":"20261218","PutCallOIRatio":"125.0"}]', "application/json"
            raise RuntimeError("simulated network offline")

        with tempfile.TemporaryDirectory() as td:
            out_p = Path(td) / "signals.json"
            synced = sync_global_signals(out_path=out_p, fetcher=_fake_fetcher)
            self.assertIn("taifex_put_call", synced["updated_providers"])
            self.assertGreaterEqual(len(synced["errors"]), 1)
            self.assertTrue(out_p.exists())

        # synthesize_global_forecast 包含 7 柱與 conformal_interval
        card = {"code": "2330", "name": "台積電", "business_model": {"id": "moat_heavy_capex"}, "price": 1000.0}
        fc = synthesize_global_forecast(card, macro={"vix": 25.0, "vix3m": 22.0}, global_signals=stress_sig)
        self.assertGreaterEqual(len(fc["factor_attribution"]), 7)
        self.assertIn("conformal_interval", fc)
        ci = fc["conformal_interval"]
        self.assertFalse(ci["available"], "沒有實證半徑時不得用寫死的 0.18 畫區間")
        self.assertIsNone(ci["p_low_pct"])
        blob = _json.dumps(fc, ensure_ascii=False)
        for banned in ("強力買進", "建議買進", "建議賣出", "停損價", "目標價"):
            self.assertNotIn(banned, blob)

    def test_v12_aci_online_conformal_and_cpcv_pbo(self):
        """v12：驗證 ACI 線上共形覆蓋率與 CPCV 組合淨化交叉驗證 / PBO 過擬合審計。"""
        from holdings.global_forecast import apply_aci_interval, compute_aci_calibration, run_cpcv_validation

        # ACI 線上共形校準（含中段體制突變，仍應維持接近目標覆蓋率）
        pairs = [(0.75, 1.0) if i % 5 != 0 else (0.75, 0.0) for i in range(40)]
        pairs += [(0.70, 0.0) if i % 2 == 0 else (0.70, 1.0) for i in range(30)]
        aci = compute_aci_calibration(pairs, alpha=0.15, gamma=0.05)
        self.assertTrue(aci["ok"])
        self.assertGreaterEqual(aci["empirical_coverage"], 0.70)
        iv = apply_aci_interval(0.62, radius_q=aci["current_radius_q"], target_coverage=0.85)
        self.assertLess(iv["p_low_pct"], iv["p_up_pct"])
        self.assertGreater(iv["p_high_pct"], iv["p_up_pct"])

        # CPCV + PBO on synthetic multi-quarter SQLite store
        st = Store(":memory:")
        try:
            qs = [f"{y}Q{q}" for y in range(2022, 2026) for q in range(1, 5)][:15]
            for idx in range(1, 25):
                code = f"{2300 + idx}"
                grow = 1.15 if idx % 3 != 0 else 0.88
                base_rev = 1000.0
                for qi, qd in enumerate(qs):
                    rev = base_rev * (grow ** qi)
                    op = rev * (0.20 if grow > 1.0 else 0.08)
                    st.db.execute(
                        "INSERT INTO fin_market(code, date, market, revenue_q, gross_q, op_inc_q, eps_q, share_capital) VALUES(?,?,?,?,?,?,?,?)",
                        (code, qd, "sii", rev, rev * 0.35, op, op / 100.0, 1000.0),
                    )
            st.db.commit()
            cpcv = run_cpcv_validation(st, codes=[f"{2300 + i}" for i in range(1, 25)], n_groups=5, k_test=2, mode="yoy")
            self.assertTrue(cpcv["ok"], cpcv)
            self.assertEqual(cpcv["combinatorial_paths"], 10)  # C(5, 2) = 10
            self.assertGreaterEqual(cpcv["pbo"], 0.0)
            self.assertLessEqual(cpcv["pbo"], 1.0)
            self.assertTrue(cpcv["aci_oos_calibration"]["ok"])
        finally:
            st.db.close()

    def test_v13_kr_customs_jp_seaj_tw_moea_parsers(self):
        """v13：驗證韓國關稅廳 JSON/XML、日本 SEAJ HTML 表格與台灣經濟部外銷訂單解析器。"""
        import json as _json
        from holdings.apac_eu_supply_chain import (
            parse_jp_seaj_html_or_json,
            parse_kr_customs_semi_response,
            parse_tw_moea_orders,
        )

        # 1. Korea Customs JSON (data.go.kr response.body.items.item)
        kr_json = _json.dumps({
            "response": {
                "body": {
                    "items": {
                        "item": [
                            {"priodTitle": "2026-12-01..10", "itemNm": "반도체", "expDlr": "18120000000", "expYoy": "243.8"}
                        ]
                    }
                }
            }
        }).encode("utf-8")
        kr1 = parse_kr_customs_semi_response(kr_json)
        self.assertTrue(kr1["ok"])
        self.assertAlmostEqual(kr1["semi_export_usd_bn"], 18.12, places=2)
        self.assertAlmostEqual(kr1["semi_yoy_pct"], 243.8, places=1)

        # 1b. Korea Customs XML
        kr_xml = b"<response><body><items><item><statDate>2026-11</statDate><hsCode>8542321010</hsCode><expDlr>62980000</expDlr><incrsRate>264.9</incrsRate></item></items></body></response>"
        kr2 = parse_kr_customs_semi_response(kr_xml)
        self.assertTrue(kr2["ok"])
        self.assertAlmostEqual(kr2["semi_export_usd_bn"], 62.98, places=2)

        # 2. Japan SEAJ HTML Table (million JPY -> billion JPY)
        seaj_html = b"<table><tr><th>Month</th><th>3MA (M JPY)</th><th>YoY</th></tr><tr><td>2026/08</td><td>597,915</td><td>+47.4%</td></tr></table>"
        jp = parse_jp_seaj_html_or_json(seaj_html)
        self.assertTrue(jp["ok"])
        self.assertEqual(jp["month"], "2026-08")
        self.assertAlmostEqual(jp["billings_3ma_jpy_bn"], 597.92, places=1)
        self.assertAlmostEqual(jp["yoy_pct"], 47.4, places=1)

        # 3. Taiwan MOEA Export Orders JSON
        tw_raw = _json.dumps([{"month": "2026-11", "total_usd_bn": 56.8, "total_yoy_pct": 11.4, "electronics_yoy_pct": 18.2, "ict_yoy_pct": 14.5}]).encode("utf-8")
        tw = parse_tw_moea_orders(tw_raw)
        self.assertTrue(tw["ok"])
        self.assertAlmostEqual(tw["electronics_yoy_pct"], 18.2, places=1)

    def test_v13_eu_esef_xbrl_and_openfigi_mapping(self):
        """v13：驗證歐盟 ESEF filings.xbrl.org JSON:API 關聯解析與 Bloomberg OpenFIGI 對齊（含離線退回）。"""
        import json as _json
        from holdings.apac_eu_supply_chain import (
            map_identifiers_openfigi,
            parse_eu_esef_filings_json,
        )

        # 1. EU ESEF JSON:API data + included entity resolution
        esef_raw = _json.dumps({
            "data": [
                {
                    "id": "filing-asml-2025",
                    "type": "filing",
                    "attributes": {
                        "country": "NL",
                        "period_end": "2025-12-31",
                        "processed": "2026-02-20T10:00:00Z",
                        "report_url": "/NL/asml-2025.xhtml",
                        "error_count": 0,
                    },
                    "relationships": {"entity": {"data": {"type": "entity", "id": "ent-asml"}}},
                }
            ],
            "included": [
                {
                    "id": "ent-asml",
                    "type": "entity",
                    "attributes": {"name": "ASML Holding N.V.", "identifier": "724500Y6DUVHQD6OXN27"},
                }
            ],
        }).encode("utf-8")
        esef = parse_eu_esef_filings_json(esef_raw)
        self.assertTrue(esef["ok"])
        self.assertEqual(esef["total_fetched"], 1)
        self.assertEqual(esef["latest_filings"][0]["entity_name"], "ASML Holding N.V.")
        self.assertEqual(esef["latest_filings"][0]["country"], "NL")

        # 2. OpenFIGI live mock
        def _fake_figi(url, body, headers):
            return _json.dumps([{"data": [{"figi": "BBG000F539R2", "compositeFIGI": "BBG000F539R2", "ticker": "ASML", "exchCode": "NA", "name": "ASML HOLDING NV"}]}]).encode("utf-8")

        live = map_identifiers_openfigi([{"idType": "TICKER", "idValue": "ASML"}], fetcher=_fake_figi)
        self.assertTrue(live["ok"])
        self.assertEqual(live["source"], "openfigi_live")
        self.assertEqual(live["results"][0]["figi"], "BBG000F539R2")

        # 3. OpenFIGI offline fallback
        def _offline_figi(url, body, headers):
            raise RuntimeError("offline")

        fb = map_identifiers_openfigi([{"idType": "TICKER", "idValue": "2330"}, {"idType": "ID_ISIN", "idValue": "NL0010273215"}], fetcher=_offline_figi)
        self.assertTrue(fb["ok"])
        self.assertEqual(fb["source"], "offline_bellwether_fallback")
        self.assertEqual(fb["results"][0]["figi"], "BBG000BDTBL9")
        self.assertEqual(fb["results"][1]["ticker"], "ASML")

    def test_v13_pillar8_sector_gating_and_sync_isolation(self):
        """v13：驗證第八柱嚴格產業門檻（科技鏈有偏移、金融/非科技為 0.0）與同步容錯隔離。"""
        import json as _json
        import tempfile
        from holdings.apac_eu_supply_chain import score_supply_chain_hard_data, sync_apac_eu_hard_data
        from holdings.global_forecast import synthesize_global_forecast

        # 科技供應鏈取得正向超週期偏移，金融股必須為 0.0
        up_hd = {
            "kr_customs_semi": {"semi_yoy_pct": 40.0},
            "jp_seaj_equipment": {"yoy_pct": 25.0},
            "tw_moea_orders": {"electronics_yoy_pct": 20.0},
        }
        p8_tech = score_supply_chain_hard_data(up_hd, business_model_id="moat_heavy_capex", is_tech_supply_chain=True)
        p8_fin = score_supply_chain_hard_data(up_hd, business_model_id="financial_capital", is_tech_supply_chain=False)
        # 沒有外部資料時只有內建值 → 不計分，也不得宣稱超週期
        p8_none = score_supply_chain_hard_data(business_model_id="moat_heavy_capex", is_tech_supply_chain=True)
        self.assertEqual(p8_none["cycle_id"], "insufficient_data")
        self.assertEqual(p8_none["delta"], 0.0)
        self.assertEqual(p8_tech["cycle_id"], "supercycle_expansion")
        self.assertGreater(p8_tech["delta"], 0.15)
        self.assertEqual(p8_fin["delta"], 0.0)
        self.assertFalse(p8_fin["applicable"])

        # 下行收縮週期對科技股施加負向偏移
        down_hd = {
            "kr_customs_semi": {"semi_yoy_pct": -22.0},
            "jp_seaj_equipment": {"yoy_pct": -18.0},
            "tw_moea_orders": {"electronics_yoy_pct": -14.0},
        }
        p8_down = score_supply_chain_hard_data(down_hd, business_model_id="backlog_equipment_fab", is_tech_supply_chain=True)
        self.assertEqual(p8_down["cycle_id"], "downcycle_contraction")
        self.assertLessEqual(p8_down["delta"], -0.20)

        # sync_apac_eu_hard_data 單源故障容錯
        def _fake_fetch(name, url):
            if name == "jp_seaj_equipment":
                return b"<table><tr><td>2026/11</td><td>610,000</td><td>+48.0%</td></tr></table>"
            raise RuntimeError("offline")

        with tempfile.TemporaryDirectory() as td:
            out_p = Path(td) / "hd.json"
            synced = sync_apac_eu_hard_data(out_path=out_p, fetcher=_fake_fetch)
            self.assertIn("jp_seaj_equipment", synced["updated_providers"])
            self.assertGreaterEqual(len(synced["errors"]), 1)
            self.assertTrue(out_p.exists())

        # synthesize_global_forecast 輸出 8 柱且零禁語
        card = {"code": "2330", "name": "台積電", "business_model": {"id": "moat_heavy_capex"}, "price": 1000.0}
        fc = synthesize_global_forecast(card)
        self.assertGreaterEqual(len(fc["factor_attribution"]), 9)
        self.assertIn("supply_chain_hard_data_summary", fc)
        blob = _json.dumps(fc, ensure_ascii=False)
        for banned in ("強力買進", "建議買進", "建議賣出", "停損價", "目標價"):
            self.assertNotIn(banned, blob)

    def test_v14_liquidity_energy_five_official_parsers(self):
        """v14：驗證美國財政部 TGA、ECB SDMX、BIS v2、OECD CLI 與 EIA v2 五大官方解析器。"""
        import json as _json
        from holdings.global_liquidity_energy import (
            parse_bis_v2_sdmx_csv,
            parse_ecb_sdmx_csv,
            parse_eia_v2_crude_json,
            parse_oecd_cli_csv,
            parse_us_treasury_tga_json,
        )

        # 1. US Treasury Fiscal Data TGA JSON
        tga_raw = _json.dumps({
            "data": [
                {"record_date": "2026-11-18", "account_type": "Treasury General Account (TGA) Closing Balance", "close_today_bal": "600000"},
                {"record_date": "2026-12-18", "account_type": "Treasury General Account (TGA) Closing Balance", "close_today_bal": "750000"},
            ]
        }).encode("utf-8")
        tga = parse_us_treasury_tga_json(tga_raw)
        self.assertTrue(tga["ok"])
        self.assertAlmostEqual(tga["tga_balance_usd_bn"], 750.0, places=1)
        self.assertAlmostEqual(tga["tga_change_30d_usd_bn"], 150.0, places=1)

        # 2. ECB SDMX CSV
        ecb_csv = b"KEY,TIME_PERIOD,OBS_VALUE\nFM.B.U2,2026-06-15,3.25\nFM.B.U2,2026-12-12,2.75\n"
        ecb = parse_ecb_sdmx_csv(ecb_csv)
        self.assertTrue(ecb["ok"])
        self.assertAlmostEqual(ecb["dfr_pct"], 2.75, places=2)
        self.assertAlmostEqual(ecb["change_6m_bps"], -50.0, places=1)

        # 3. BIS v2 SDMX CSV
        bis_csv = b"REF_AREA,TIME_PERIOD,OBS_VALUE\nUS,2026-11,4.25\nEA,2026-11,2.75\nJP,2026-11,0.50\n"
        bis = parse_bis_v2_sdmx_csv(bis_csv)
        self.assertTrue(bis["ok"])
        self.assertAlmostEqual(bis["avg_g3_policy_rate_pct"], 2.5, places=2)

        # 4. OECD CLI CSV
        oecd_csv = b"REF_AREA,TIME_PERIOD,OBS_VALUE\nG20,2026-08,99.90\nG20,2026-09,100.10\nG20,2026-10,100.30\nG20,2026-11,100.55\n"
        oecd = parse_oecd_cli_csv(oecd_csv)
        self.assertTrue(oecd["ok"])
        self.assertAlmostEqual(oecd["cli_latest"], 100.55, places=2)
        self.assertGreater(oecd["cli_3m_change"], 0.5)

        # 5. US EIA v2 JSON (thousand barrels -> million barrels)
        eia_raw = _json.dumps({
            "response": {
                "data": [
                    {"period": "2026-12-04", "value": "438000"},
                    {"period": "2026-12-11", "value": "429000"},
                ]
            }
        }).encode("utf-8")
        eia = parse_eia_v2_crude_json(eia_raw)
        self.assertTrue(eia["ok"])
        self.assertAlmostEqual(eia["crude_stocks_mbbl"], 429.0, places=1)
        self.assertAlmostEqual(eia["weekly_change_mbbl"], -9.0, places=1)

    def test_v14_liquidity_squeeze_scoring_and_sync_isolation(self):
        """v14：驗證流動性抽水與能源衝擊判定及單源容錯隔離。"""
        import tempfile
        from holdings.global_liquidity_energy import (
            score_liquidity_energy_panel,
            sync_global_liquidity_energy,
        )

        squeeze = score_liquidity_energy_panel({
            "us_treasury_tga": {"tga_change_30d_usd_bn": 160.0},
            "oecd_g20_cli": {"cli_latest": 99.1, "cli_3m_change": -0.4},
            "ecb_policy": {"change_6m_bps": 50.0},
            "eia_energy": {"weekly_change_mbbl": -9.5},
        })
        self.assertEqual(squeeze["liquidity_regime"], "energy_liquidity_squeeze")
        self.assertLessEqual(squeeze["score"], -0.20)
        self.assertGreaterEqual(len(squeeze["stress_flags"]), 3)

        def _fake_fetch(name, url):
            if name == "ecb_policy":
                return b"TIME_PERIOD,OBS_VALUE\n2026-12-12,2.75\n"
            raise RuntimeError("offline")

        with tempfile.TemporaryDirectory() as td:
            out_p = Path(td) / "le.json"
            synced = sync_global_liquidity_energy(out_path=out_p, fetcher=_fake_fetch)
            self.assertIn("ecb_policy", synced["updated_providers"])
            self.assertGreaterEqual(len(synced["errors"]), 1)
            self.assertTrue(out_p.exists())

    def test_v14_tsfm_volatility_and_revenue_seasonality_guardrails(self):
        """v14：驗證波動率區間（HAR-RV＋外掛介面）與月營收季節性分解，強制禁止股價方向預測。"""
        import math
        from holdings.tsfm_volatility_baseline import (
            forecast_realized_volatility_baseline,
            forecast_revenue_seasonality_baseline,
        )

        # 1. HAR-RV volatility baseline
        closes = [100.0 * math.exp(0.001 * i + 0.015 * math.sin(i * 0.7)) for i in range(80)]
        rv = forecast_realized_volatility_baseline(closes, horizon_days=20)
        self.assertTrue(rv["ok"])
        self.assertTrue(rv["direction_prediction_prohibited"])
        self.assertLess(rv["forecast_vol_p10_pct"], rv["forecast_vol_p50_pct"])
        self.assertLess(rv["forecast_vol_p50_pct"], rv["forecast_vol_p90_pct"])

        # 1b. Pluggable TSFM volatility backend hook
        rv_ext = forecast_realized_volatility_baseline(
            closes,
            tsfm_backend=lambda series, h: {"engine": "chronos2_vol_mock", "p10": 0.18, "p50": 0.25, "p90": 0.34},
        )
        self.assertEqual(rv_ext["engine"], "chronos2_vol_mock")
        self.assertAlmostEqual(rv_ext["forecast_vol_p50_pct"], 25.0, places=1)

        # 2. Monthly revenue seasonality baseline (24 months with Q4 peak & Feb trough)
        revs = []
        for idx in range(24):
            y = 2025 + (idx // 12)
            m = (idx % 12) + 1
            sf = 0.80 if m == 2 else (1.20 if m in (10, 11, 12) else 1.0)
            revs.append((f"{y:04d}-{m:02d}", 1000.0 * (1.01 ** idx) * sf))
        rs = forecast_revenue_seasonality_baseline(revs, horizon_months=3)
        self.assertTrue(rs["ok"])
        self.assertTrue(rs["direction_prediction_prohibited"])
        self.assertEqual(len(rs["forecasts"]), 3)
        # Feb seasonal factor must be clearly below 1.0
        feb_fc = next(f for f in rs["forecasts"] if f["ym"].endswith("-02"))
        self.assertLess(feb_fc["seasonal_factor"], 0.90)


if __name__ == "__main__":
    unittest.main()
