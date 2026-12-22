"""UAnalyze 6.0 前瞻情報引擎、全球驅動傳導與買方備忘錄（mode="memo"）自動化測試。"""
from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path

from holdings.card import build_card, to_markdown
from holdings.catalyst_engine import (
    GLOBAL_DRIVERS,
    add_catalyst,
    build_buy_side_memo,
    extract_industry_kpis,
    get_management_credibility,
    get_upcoming_catalysts,
    map_stock_to_drivers,
    record_guidance_check,
    render_buy_side_memo_markdown,
    simulate_driver_shock,
)
from holdings.store import Store


class TestCatalystAndBuySideMemo(unittest.TestCase):
    def test_global_driver_mapping_and_shock_simulation(self):
        m_tsmc = map_stock_to_drivers("2330", business_model_id="moat_heavy_capex", industry="半導體業")
        tw_ids = {d["driver_id"] for d in m_tsmc["tailwinds"]}
        self.assertIn("tsmc_cowos_capex", tw_ids)

        m_ip = map_stock_to_drivers("3529", business_model_id="asset_light_design_retail", industry="半導體業")
        hw_ids = {d["driver_id"] for d in m_ip["headwinds"]}
        self.assertIn("fed_rates_higher_for_longer", hw_ids)

        shock_pos = simulate_driver_shock("megawatt_wall_power", direction="positive")
        self.assertIn("1519", shock_pos["primary_beneficiary_codes"])
        self.assertIn("2404", shock_pos["primary_beneficiary_codes"])

        shock_neg = simulate_driver_shock("tsmc_cowos_capex", direction="negative")
        self.assertIn("2330", shock_neg["primary_pressured_codes"])

        bad = simulate_driver_shock("nonexistent_driver")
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

    def test_live_card_memo_mode_and_compliance(self):
        st = Store(readonly=True)
        try:
            c = build_card("2330", st, allow_ua=False)
        finally:
            st.db.close()

        self.assertIn("buy_side_memo", c)
        md = to_markdown(c, mode="memo")
        self.assertIn("買方投資備忘錄（Buy-Side Memo）", md)
        self.assertIn("核心預期差與市場定價盲點", md)
        self.assertIn("產業專屬先行 KPI", md)
        self.assertIn("全球總經與美股供應鏈因果傳導", md)
        self.assertIn("台積電先進製程", md)
        self.assertIn("<details>", md)
        # 嚴格檢查零投顧禁語
        for banned in ("強力買進", "建議買進", "建議賣出", "停損價", "目標價", "逢低加碼", "逢高出脫"):
            self.assertNotIn(banned, md, f"買方備忘錄不得包含投顧禁語：{banned}")


    def test_p1_4_externalized_global_drivers_override(self):
        from holdings.catalyst_engine import load_global_drivers, upsert_global_driver

        with tempfile.TemporaryDirectory() as td:
            drv_p = Path(td) / "global_drivers.json"
            base = load_global_drivers(path=drv_p)
            self.assertIn("tsmc_cowos_capex", base)
            upsert_global_driver(
                "tsmc_cowos_capex",
                {"current_state": "2027 CoWoS 產能上修至 230 萬片（動態覆寫測試）"},
                path=drv_p,
            )
            reloaded = load_global_drivers(path=drv_p)
            self.assertIn("230 萬片", reloaded["tsmc_cowos_capex"]["current_state"])

    def test_p2_5_portfolio_driver_exposure_xray(self):
        from holdings.catalyst_engine import analyze_portfolio_driver_exposure

        xray = analyze_portfolio_driver_exposure({"2330": 35.0, "2404": 25.0, "3711": 20.0, "2383": 20.0})
        self.assertGreaterEqual(len(xray["exposures"]), 1)
        top = xray["exposures"][0]
        self.assertGreaterEqual(top["tailwind_weight_pct"], 50.0)
        self.assertTrue(len(xray["concentration_warnings"]) >= 1)

    def test_p0_1_dossier_buy_side_memo_integration(self):
        from holdings.dossier import (
            _extract_stock_dossier_from_card,
            render_stock_brief_markdown,
            render_stock_dossier_markdown,
        )

        st = Store(readonly=True)
        try:
            c = build_card("2330", st, allow_ua=False)
            d = _extract_stock_dossier_from_card("2330", st, card=c, m={})
        finally:
            st.db.close()

        md_full = render_stock_dossier_markdown(d)
        md_brief = render_stock_brief_markdown(d)
        self.assertIn("## 〇、買方核心速讀", md_full)
        self.assertIn("預期差診斷", md_full)
        self.assertIn("全球因果驅動映射", md_full)
        self.assertIn("全球驅動與催化劑", md_brief)
        for banned in ("強力買進", "建議買進", "建議賣出", "停損價", "目標價", "逢低加碼", "逢高出脫"):
            self.assertNotIn(banned, md_full)
            self.assertNotIn(banned, md_brief)

    def test_p0_1_local_server_new_endpoints(self):
        import json
        from holdings.local_server import dispatch_api_request

        with tempfile.TemporaryDirectory() as td:
            cat_p = Path(td) / "catalysts.json"
            s1, r1 = dispatch_api_request("GET", "/api/macro_shock", catalyst_path=cat_p)
            self.assertEqual(s1, 200)
            self.assertTrue(r1["ok"])
            self.assertIn("tsmc_cowos_capex", r1["drivers"])

            s2, r2 = dispatch_api_request(
                "GET",
                "/api/macro_shock?driver_id=tsmc_cowos_capex&direction=negative",
                catalyst_path=cat_p,
            )
            self.assertEqual(s2, 200)
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["shock"]["driver_id"], "tsmc_cowos_capex")

            post_cat = json.dumps({
                "codes": ["2330"],
                "title": "API 測試法說催化劑",
                "date": "2027-01-20",
                "verify_metric": "2027 CapEx 指引",
            }).encode("utf-8")
            s3, r3 = dispatch_api_request("POST", "/api/catalysts", post_cat, catalyst_path=cat_p)
            self.assertEqual(s3, 200)
            self.assertTrue(r3["ok"])

            s4, r4 = dispatch_api_request("GET", "/api/catalysts?code=2330&horizon_days=365", catalyst_path=cat_p)
            self.assertEqual(s4, 200)
            self.assertTrue(any(x["title"] == "API 測試法說催化劑" for x in r4["catalysts"]))

            post_gc = json.dumps({
                "code": "2330",
                "period": "2026Q3",
                "metric": "毛利率",
                "guided": "53-55%",
                "actual": "66.4%",
                "verdict": "beat",
            }).encode("utf-8")
            s5, r5 = dispatch_api_request("POST", "/api/guidance_check", post_gc, catalyst_path=cat_p)
            self.assertEqual(s5, 200)
            self.assertEqual(r5["credibility"]["sample_count"], 1)

            post_xray = json.dumps({
                "holdings": [
                    {"code": "2330", "weight_pct": 50},
                    {"code": "2404", "weight_pct": 30},
                    {"code": "2383", "weight_pct": 20},
                ]
            }).encode("utf-8")
            s6, r6 = dispatch_api_request("POST", "/api/portfolio_xray", post_xray, catalyst_path=cat_p)
            self.assertEqual(s6, 200)
            self.assertTrue(r6["ok"])
            self.assertTrue(len(r6["xray"]["concentration_warnings"]) >= 1)

    def test_p0_2_transcript_qoq_diff_and_auto_verify(self):
        from uanalyze_transcript_analyzer import auto_verify_guidance_against_db, diff_transcripts

        prev_a = {
            "sentiment": {"net_sentiment_score": 10.0, "confidence_score": 60.0},
            "keyword_intensity": {
                "AI伺服器": {"count": 2},
                "庫存調整": {"count": 6},
                "先進封裝": {"count": 0},
            },
        }
        curr_a = {
            "sentiment": {"net_sentiment_score": 28.5, "confidence_score": 78.0},
            "keyword_intensity": {
                "AI伺服器": {"count": 9},
                "庫存調整": {"count": 1},
                "先進封裝": {"count": 5},
            },
        }
        diff = diff_transcripts(prev_a, curr_a)
        self.assertEqual(diff["stance_shift"], "明顯轉樂觀")
        self.assertGreater(diff["sentiment_delta"], 15.0)
        em_names = [x["topic"] for x in diff["emerging_topics"]]
        fd_names = [x["topic"] for x in diff["fading_topics"]]
        self.assertIn("先進封裝", em_names)
        self.assertIn("AI伺服器", em_names)
        self.assertIn("庫存調整", fd_names)

        with tempfile.TemporaryDirectory() as td:
            cat_p = Path(td) / "catalysts.json"
            st = Store(readonly=True)
            try:
                res = auto_verify_guidance_against_db("2330", "gm", 53.0, 55.0, "2026Q3", st, path=cat_p)
            finally:
                st.db.close()
            self.assertTrue(res["ok"])
            self.assertEqual(res["verdict"], "beat")
            self.assertGreater(res["actual"], 60.0)
            self.assertEqual(res["credibility"]["sample_count"], 1)

    def test_p1_3_notify_catalyst_countdown_and_run_rate(self):
        from holdings.notify import build_pre_event_catalyst_alerts, compute_monthly_revenue_run_rate

        with tempfile.TemporaryDirectory() as td:
            cat_p = Path(td) / "catalysts.json"
            add_catalyst(
                date="2027-01-14",
                title="台積電法說倒數測試",
                codes=["2330"],
                verify_metric="2027 CapEx 指引",
                path=cat_p,
            )
            alerts_d1 = build_pre_event_catalyst_alerts(
                ["2330"], today=dt.date(2027, 1, 13), window_days=7, path=cat_p
            )
            self.assertTrue(any("D-1 臨界倒數" in a["urgency"] for a in alerts_d1))

        st = Store(readonly=True)
        try:
            rr = compute_monthly_revenue_run_rate(st, ["2330", "3661"])
        finally:
            st.db.close()
        self.assertGreaterEqual(len(rr), 2)
        row_2330 = next(x for x in rr if x["code"] == "2330")
        self.assertGreater(row_2330["run_rate_yoy_pct"], 20.0)
        self.assertEqual(row_2330["signal"], "rev_momentum_strong")
        row_3661 = next(x for x in rr if x["code"] == "3661")
        self.assertEqual(row_3661["signal"], "rev_up_margin_warn")
        self.assertTrue(row_3661["margin_warning"])


    def test_adversarial_poison_stocks_real_db(self):
        """紅隊毒藥股不變量：循環股、業外失真股、虧損股絕不可出現正向預期差或高證據分級。"""
        st = Store(readonly=True)
        try:
            c_cyc = build_card("2408", st, allow_ua=False)
            c_nonop = build_card("3481", st, allow_ua=False)
            c_loss = build_card("2905", st, allow_ua=False)
        finally:
            st.db.close()

        for c in (c_cyc, c_nonop, c_loss):
            eg = c["buy_side_memo"]["expectation_gap"]
            self.assertNotIn("正向預期差", eg["stance"])
            self.assertIsNone(eg["expectation_gap_pp"])

        self.assertIn("景氣循環", c_cyc["buy_side_memo"]["expectation_gap"]["stance"])
        self.assertIn("業外干擾", c_nonop["buy_side_memo"]["expectation_gap"]["stance"])
        self.assertTrue(c_nonop["buy_side_memo"]["evidence_grade"].startswith("D"))
        self.assertIn("獲利為負", c_loss["buy_side_memo"]["expectation_gap"]["stance"])
        self.assertTrue(c_loss["buy_side_memo"]["evidence_grade"].startswith("D"))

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

    def test_adversarial_transcript_negation_and_diversion_guard(self):
        """法說會否定句不可加分；語氣暴衝但風險議題歸零時必須觸發話術轉移警示。"""
        from uanalyze_transcript_analyzer import UAnalyzeTranscriptAnalyzer, diff_transcripts

        az = UAnalyzeTranscriptAnalyzer()
        neg_res = az.analyze_sentiment_and_confidence([
            "We are no longer seeing strong demand and do not expect robust growth next quarter.",
            "管理層不認為明年產能能維持滿載，且無法保證毛利率創高。",
        ])
        self.assertLess(neg_res["net_sentiment_score"], 0.0)

        prev_a = {
            "sentiment": {"net_sentiment_score": 0.0, "confidence_score": 55.0},
            "keyword_intensity": {"庫存調整": {"count": 5}, "AI伺服器": {"count": 1}},
        }
        curr_a = {
            "sentiment": {"net_sentiment_score": 25.0, "confidence_score": 80.0},
            "keyword_intensity": {"庫存調整": {"count": 0}, "AI伺服器": {"count": 12}},
        }
        diff = diff_transcripts(prev_a, curr_a)
        self.assertIsNotNone(diff["diversion_warning"])
        self.assertIn("庫存調整", diff["diversion_warning"])

    def test_adversarial_notify_closed_loop_format_message(self):
        """確認催化劑倒數與月營收毛利雷達已正式接進 notify.format_message 日常推播閉環。"""
        from holdings.notify import format_message

        msg = format_message(
            {"last_trading_day": "2026-12-21"},
            catalyst_alerts=[{"date": "2027-01-14", "title": "台積電法說", "line": "• [D-1 臨界倒數] 2027-01-14 台積電法說"}],
            revenue_run_rate=[{"signal": "rev_up_margin_warn", "summary": "世芯-KY(3661) 營收高增但毛利承壓警示"}],
        )
        self.assertIsNotNone(msg)
        self.assertIn("重大催化劑倒數預警", msg)
        self.assertIn("月營收季報動能與毛利交叉雷達", msg)


    def test_adversarial_equity_dilution_guard_real_db(self):
        """真實股本大幅膨脹標的（如 5314、6669）必須觸發高度股本稀釋警示並降級證據等級。"""
        from holdings.catalyst_engine import detect_equity_dilution

        st = Store(readonly=True)
        try:
            d_5314 = detect_equity_dilution(st, "5314")
            d_2330 = detect_equity_dilution(st, "2330")
            c_5314 = build_card("5314", st, allow_ua=False)
        finally:
            st.db.close()

        self.assertTrue(d_5314["dilution_warning"])
        self.assertEqual(d_5314["severity"], "high")
        self.assertGreater(d_5314["share_capital_yoy_pct"], 100.0)
        self.assertFalse(d_2330["dilution_warning"])
        self.assertTrue(any("股本稀釋" in w for w in c_5314["buy_side_memo"]["evidence_warnings"]))
        self.assertFalse(c_5314["buy_side_memo"]["evidence_grade"].startswith("A"))

    def test_workbench_u6_drawer_present_and_xss_safe(self):
        """確認 research_workbench.html 掛載 U6 買方情報面板且遵守零行內 onclick 與 API 路由對齊。"""
        html = (Path(__file__).resolve().parent / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
        self.assertIn("initU6IntelDrawer", html)
        self.assertIn("/api/portfolio_xray", html)
        self.assertIn("/api/macro_shock", html)
        self.assertIn("/api/catalysts", html)
        self.assertIn("/api/credibility/", html)
        snippet = html[html.index("initU6IntelDrawer"):]
        self.assertNotIn("onclick=", snippet.lower())
        self.assertNotIn("innerHTML", snippet)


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

    def test_v4_four_layer_overhang_radar_real_db(self):
        """v4：實庫驗證四層前置稀釋與籌碼壓力（CB 負債指紋、高董監設質、內部人實質賣壓過濾贈與信託）。"""
        import datetime as _dt
        from holdings.catalyst_engine import detect_equity_dilution

        st = Store(readonly=True)
        try:
            d_3625 = detect_equity_dilution(st, "3625", today=_dt.date(2026, 12, 21))
            d_2535 = detect_equity_dilution(st, "2535", today=_dt.date(2026, 12, 21))
            d_1711 = detect_equity_dilution(st, "1711", today=_dt.date(2026, 12, 21))
        finally:
            st.db.close()

        self.assertEqual(d_3625["severity"], "high")
        self.assertIn("cb_debt_surge_suspect", d_3625["overhang_flags"])
        self.assertIn("high_insider_pledge", d_3625["overhang_flags"])

        self.assertIn("insider_transfer_sell", d_2535["overhang_flags"])
        self.assertGreater(d_2535["insider_transfer_sell"]["total_lots"], 10000.0)
        self.assertIsNotNone(d_2535["insider_transfer_sell"]["pct_of_shares"])

        # 1711 永光僅為董事贈與，不得誤報為內部人實質賣壓
        self.assertNotIn("insider_transfer_sell", d_1711["overhang_flags"])

    def test_v4_backtest_management_credibility_with_qtd_fallback(self):
        """v4：跨季法說承諾回測（季報已出用季報、季報空窗自動抓月營收 QTD 暫評並算過度樂觀偏誤率）。"""
        import tempfile
        from uanalyze_transcript_analyzer import backtest_management_credibility

        st = Store(readonly=True)
        try:
            with tempfile.TemporaryDirectory() as td:
                empty_cat = Path(td) / "catalysts.json"
                claims = [
                    {"code": "2330", "base_quarter": "2026Q1", "rev_direction": "up", "gm_direction": "up", "summary": "先進製程滿載"},
                    {"code": "2330", "base_quarter": "2026Q3", "rev_direction": "up", "gm_direction": "flat", "summary": "Q4 續強"},
                ]
                res = backtest_management_credibility(st, "2330", claims=claims, catalyst_path=empty_cat)
        finally:
            st.db.close()

        self.assertTrue(res["ok"])
        self.assertEqual(res["verified_count"], 1)
        self.assertEqual(res["qtd_provisional_count"], 1)
        self.assertIsNotNone(res["composite_score"])
        self.assertIsNotNone(res["optimism_bias_pct"])
        statuses = {r["base_quarter"]: r["status"] for r in res["results"]}
        self.assertEqual(statuses["2026Q3"], "provisional_qtd")

    def test_v4_local_server_credibility_and_fundraising_endpoints(self):
        """v4：驗證 /api/credibility/<CODE> 與 /api/fundraising_parse 本機 HTTP 契約。"""
        import json as _json
        from holdings.local_server import dispatch_api_request

        code1, body1 = dispatch_api_request("GET", "/api/credibility/2330", b"")
        self.assertEqual(code1, 200)
        self.assertTrue(body1["ok"])
        self.assertIn("credibility_backtest", body1)
        self.assertIn("dilution_risk", body1)

        payload = _json.dumps({
            "code": "2330",
            "text": "董事會決議發行國內無擔保可轉債，發行總額新台幣200億元，轉換價格1000元",
        }).encode("utf-8")
        code2, body2 = dispatch_api_request("POST", "/api/fundraising_parse", payload)
        self.assertEqual(code2, 200)
        self.assertTrue(body2["ok"])
        self.assertTrue(body2["parsed"]["matched"])
        self.assertIsNotNone(body2["parsed"]["estimated_dilution_pct"])

    def test_v4_notify_overhang_alerts_integration(self):
        """v4：確認前置稀釋與籌碼風險雷達已接進 notify.format_message 且通過合規禁語檢查。"""
        import datetime as _dt
        from holdings.notify import build_overhang_alerts, format_message

        st = Store(readonly=True)
        try:
            ov = build_overhang_alerts(st, ["3625", "2535", "2330"], today=_dt.date(2026, 12, 21))
        finally:
            st.db.close()

        codes = [x["code"] for x in ov]
        self.assertIn("3625", codes)
        self.assertIn("2535", codes)
        self.assertNotIn("2330", codes)
        self.assertEqual(ov[0]["code"], "3625")  # high severity ranked first

        msg = format_message({"last_trading_day": "2026-12-21"}, overhang_alerts=ov)
        self.assertIsNotNone(msg)
        self.assertIn("前置稀釋與內部人籌碼風險雷達", msg)

    def test_v5_parse_material_fundraising_events_twse_tpex(self):
        """v5：TWSE t187ap04_L / TPEx mopsfin_t187ap04_O 重訊解析器只收籌資稀釋公告，嚴格過濾雜訊。"""
        import json as _json
        from holdings.deep_events import TWSE_MATERIAL_INFO, parse_material_fundraising_events

        payload = _json.dumps([
            {
                "公司代號": "2383",
                "公司名稱": "台光電",
                "發言日期": "1151220",
                "主旨": "董事會決議發行國內第三次無擔保轉換公司債",
                "說明": "發行總額新台幣30億元，暫定轉換價格500元，預計用於擴充高階產能。",
            },
            {
                "公司代號": "2330",
                "公司名稱": "台積電",
                "發言日期": "1151220",
                "主旨": "公告本公司受邀參加法人說明會",
                "說明": "說明第四季營運概況。",
            },
            {
                "SecuritiesCompanyCode": "6683",
                "CompanyName": "雍智科技",
                "Date": "115/12/19",
                "Subject": "辦理現金增資發行新股 5,000 張",
                "Description": "暫定認購價格 280 元。",
            },
        ], ensure_ascii=False).encode("utf-8")

        rows = parse_material_fundraising_events(payload, "sii", TWSE_MATERIAL_INFO)
        self.assertEqual(len(rows), 2)
        codes = {r["code"]: r for r in rows}
        self.assertIn("2383", codes)
        self.assertIn("6683", codes)
        self.assertNotIn("2330", codes)
        self.assertEqual(codes["2383"]["event_type"], "fundraising")
        self.assertEqual(codes["2383"]["event_date"], "2026-12-20")
        self.assertEqual(codes["6683"]["event_date"], "2026-12-19")
        extra_2383 = _json.loads(codes["2383"]["extra"])
        self.assertEqual(extra_2383["fundraising_type"], "cb_issue")
        self.assertEqual(extra_2383["conversion_or_issue_price"], 500.0)

    def test_v5_end_to_end_mops_cb_to_dilution_alert(self):
        """v5：端到端實測 t187ap04_L 重訊入庫 corporate_events → detect_equity_dilution 自動算出潛在稀釋率。"""
        import datetime as _dt
        import json as _json
        import tempfile
        from holdings.catalyst_engine import detect_equity_dilution
        from holdings.deep_events import TWSE_MATERIAL_INFO, parse_material_fundraising_events

        payload = _json.dumps([{
            "公司代號": "9999",
            "公司名稱": "測試科技",
            "發言日期": "1151220",
            "主旨": "董事會決議發行國內無擔保可轉債",
            "說明": "發行總額新台幣15億元，轉換價格150元。",
        }], ensure_ascii=False).encode("utf-8")
        ev_rows = parse_material_fundraising_events(payload, "sii", TWSE_MATERIAL_INFO)

        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "test_e2e.db"
            st = Store(dbp)
            try:
                # 建立基準流通股數 1 億股（share_capital=1,000,000 千元）
                st.upsert("fin_market", [{
                    "code": "9999", "date": "2026Q3", "market": "sii", "sector_type": "mfg",
                    "share_capital": 1_000_000.0, "equity_parent": 2_000_000.0, "nav_per_share": 20.0,
                }])
                st.upsert("corporate_events", ev_rows)
                res = detect_equity_dilution(st, "9999", catalyst_path=Path(td) / "cat.json", today=_dt.date(2026, 12, 21))
            finally:
                st.db.close()

        self.assertTrue(res["dilution_warning"])
        self.assertIn("fundraising_announcement", res["overhang_flags"])
        self.assertEqual(len(res["pre_dilution_events"]), 1)
        self.assertEqual(res["pre_dilution_events"][0]["estimated_dilution_pct"], 9.09)

    def test_v5_u6_daily_audit_closed_loop(self):
        """v5：盤後自動 U6 四合一稽核（前置稀釋、月營收毛利、催化劑倒數、誠信回測）寫入快照且零汙染 private/。"""
        import datetime as _dt
        import json as _json
        import tempfile
        from holdings.update import run_u6_daily_audit

        st = Store(readonly=True)
        try:
            with tempfile.TemporaryDirectory() as td:
                tdp = Path(td)
                gp = tdp / "guidance.json"
                gp.write_text(_json.dumps([
                    {"code": "2330", "base_quarter": "2026Q3", "rev_direction": "up", "gm_direction": "flat", "summary": "Q4 續強"}
                ], ensure_ascii=False), encoding="utf-8")
                out_p = tdp / "u6_daily_audit.json"
                snap = run_u6_daily_audit(
                    st, ["2330", "3625", "2535", "3661"],
                    today=_dt.date(2026, 12, 21),
                    guidance_path=gp,
                    catalyst_path=tdp / "cat.json",
                    out_path=out_p,
                )
                self.assertTrue(out_p.exists())
                loaded = _json.loads(out_p.read_text(encoding="utf-8"))
        finally:
            st.db.close()

        self.assertEqual(snap["scanned_codes_count"], 4)
        ov_codes = [x["code"] for x in loaded["overhang_alerts"]]
        self.assertIn("3625", ov_codes)
        self.assertIn("2535", ov_codes)
        self.assertEqual(len(loaded["credibility_backtests"]), 1)
        self.assertEqual(loaded["credibility_backtests"][0]["code"], "2330")
        self.assertEqual(loaded["credibility_backtests"][0]["qtd_provisional_count"], 1)

    def test_v6_local_server_u6_daily_audit_endpoint(self):
        """v6：驗證 GET /api/u6_daily_audit 支援自訂代號即時掃描且不汙染 private/。"""
        from holdings.local_server import dispatch_api_request

        status, body = dispatch_api_request("GET", "/api/u6_daily_audit?codes=3625,2535,2330", b"")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["source"], "live_custom_codes")
        snap = body["snapshot"]
        self.assertEqual(snap["scanned_codes_count"], 3)
        ov_codes = [x["code"] for x in snap["overhang_alerts"]]
        self.assertIn("3625", ov_codes)
        self.assertIn("2535", ov_codes)
        self.assertNotIn("2330", ov_codes)

    def test_v6_workbench_alert_banner_and_audit_tab_safe(self):
        """v6：驗證研究工作檯首屏 U6 紅燈條與當日紅燈分頁零 onclick、零 innerHTML、零 100vh。"""
        html = (Path(__file__).resolve().parent / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
        self.assertIn("initU6AlertBanner", html)
        self.assertIn("/api/u6_daily_audit", html)
        self.assertIn("當日紅燈", html)
        snippet = html[html.index("initU6IntelDrawer"):]
        self.assertNotIn("onclick=", snippet.lower())
        self.assertNotIn("innerHTML", snippet)
        self.assertNotIn("100vh", snippet)

    def test_v7_global_drivers_expanded_eu_jp_kr_coverage(self):
        """v7：驗證 12 大全球驅動因子涵蓋美歐日韓（ASML、村田 MLCC、Apple 2nm、Maersk 航運）並正確映射台股。"""
        from holdings.catalyst_engine import GLOBAL_DRIVERS, map_stock_to_drivers

        self.assertGreaterEqual(len(GLOBAL_DRIVERS), 12)
        for key in ("asml_wfe_semicap_cycle", "jp_kr_mlcc_capacity_wall", "apple_edge_ai_vs_bom_squeeze", "global_shipping_overcapacity"):
            self.assertIn(key, GLOBAL_DRIVERS)

        m_3680 = map_stock_to_drivers("3680")
        self.assertIn("asml_wfe_semicap_cycle", m_3680["matched_driver_ids"])
        m_2327 = map_stock_to_drivers("2327")
        self.assertIn("jp_kr_mlcc_capacity_wall", m_2327["matched_driver_ids"])
        m_3008 = map_stock_to_drivers("3008")
        self.assertIn("apple_edge_ai_vs_bom_squeeze", m_3008["matched_driver_ids"])
        m_2603 = map_stock_to_drivers("2603")
        self.assertTrue(any(h["driver_id"] == "global_shipping_overcapacity" for h in m_2603["headwinds"]))
        m_2618 = map_stock_to_drivers("2618")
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

    def test_v7_local_server_global_bellwether_endpoints(self):
        """v7：驗證 GET /api/global_bellwethers 與 POST /api/bellwether_spillover HTTP 契約。"""
        import json as _json
        from holdings.local_server import dispatch_api_request

        s1, b1 = dispatch_api_request("GET", "/api/global_bellwethers?region=EU", b"")
        self.assertEqual(s1, 200)
        self.assertTrue(b1["ok"])
        self.assertGreaterEqual(b1["count"], 3)
        self.assertTrue(all(x["region"] == "EU" for x in b1["bellwethers"]))

        payload = _json.dumps({
            "ticker": "6981.T",
            "text": "Murata AI server MLCC BB ratio reached 1.31 with full utilization and shortage.",
        }).encode("utf-8")
        s2, b2 = dispatch_api_request("POST", "/api/bellwether_spillover", payload)
        self.assertEqual(s2, 200)
        self.assertTrue(b2["ok"])
        self.assertEqual(b2["direction"], "tailwind_boost")
        self.assertIn("2327", b2["taiwan_beneficiaries"])

    def test_v7_workbench_bellwether_ui_safe(self):
        """v7：驗證工作檯全球龍頭法說外溢解析器 UI 零 onclick、零 innerHTML、零 100vh。"""
        html = (Path(__file__).resolve().parent / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
        self.assertIn("/api/bellwether_spillover", html)
        self.assertIn("MAERSK-B.CO", html)
        self.assertIn("000660.KS", html)
        snippet = html[html.index("initU6IntelDrawer"):]
        self.assertNotIn("onclick=", snippet.lower())
        self.assertNotIn("innerHTML", snippet)
        self.assertNotIn("100vh", snippet)

    def test_v8_fred_csv_parser_and_offline_fallback(self):
        """v8：驗證免金鑰 FRED CSV 解析（含 '.' 缺值過濾）與部分斷網容錯退回。"""
        import tempfile
        from holdings.global_forecast import parse_fred_csv, sync_global_macro_fred

        sample = b"DATE,DGS10\n2026-12-17,4.91\n2026-12-18,.\n2026-12-19,4.98\n"
        pts = parse_fred_csv(sample)
        self.assertEqual(pts, [("2026-12-17", 4.91), ("2026-12-19", 4.98)])

        def mock_fetch(url, sid):
            if sid == "DGS10":
                return b"observation_date,DGS10\n2026-12-20,5.05\n"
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

    def test_v8_bayesian_six_pillar_forecast_real_db_and_compliance(self):
        """v8：實庫驗證六柱貝氏情境預測（機率總和 100%、高風險稀釋/設質股低於權值龍頭、Grade D 收斂阻尼、零禁語）。"""
        import datetime as _dt
        import json as _json
        from holdings.global_forecast import synthesize_global_forecast

        st = Store(readonly=True)
        try:
            c_2330 = build_card("2330", st, allow_ua=False)
            c_3625 = build_card("3625", st, allow_ua=False)
            c_3481 = build_card("3481", st, allow_ua=False)
            fc_2330 = synthesize_global_forecast(c_2330, store=st, today=_dt.date(2026, 12, 21))
            fc_3625 = synthesize_global_forecast(c_3625, store=st, today=_dt.date(2026, 12, 21))
            fc_3481 = synthesize_global_forecast(c_3481, store=st, today=_dt.date(2026, 12, 21))
        finally:
            st.db.close()

        for fc in (fc_2330, fc_3625, fc_3481):
            sp = fc["scenario_probabilities"]
            self.assertAlmostEqual(sp["bull_pct"] + sp["base_pct"] + sp["bear_pct"], 100.0, places=1)
            self.assertGreaterEqual(len(fc["factor_attribution"]), 6)
            blob = _json.dumps(fc, ensure_ascii=False)
            for banned in ("強力買進", "建議買進", "建議賣出", "停損價", "目標價", "逢低加碼", "逢高出脫"):
                self.assertNotIn(banned, blob)

        # 3625 高設質＋負債暴增，多頭機率必須顯著低於 2330
        self.assertLess(fc_3625["scenario_probabilities"]["bull_pct"], fc_2330["scenario_probabilities"]["bull_pct"])
        # 3481 本業純度失真（Grade D），必須啟動收斂阻尼（shrinkage_factor == 0.55）
        self.assertEqual(fc_3481["shrinkage_factor"], 0.55)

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

    def test_v8_local_server_forecast_and_brier_endpoints_and_ui_safe(self):
        """v8：驗證 /api/global_forecast/<CODE>、/api/brier_scorecard 與研究工作檯全球預測 UI 安全性。"""
        from holdings.local_server import dispatch_api_request

        s1, b1 = dispatch_api_request("GET", "/api/global_forecast/2330", b"")
        self.assertEqual(s1, 200)
        self.assertTrue(b1["ok"])
        self.assertIn("scenario_probabilities", b1)
        self.assertIn("global_macro_regime", b1)

        s2, b2 = dispatch_api_request("GET", "/api/brier_scorecard", b"")
        self.assertEqual(s2, 200)
        self.assertTrue(b2["ok"])
        self.assertIn("brier", b2)
        self.assertIn("macro_regime", b2)

        html = (Path(__file__).resolve().parent / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
        self.assertIn("/api/global_forecast/", html)
        self.assertIn("/api/brier_scorecard", html)
        snippet = html[html.index("initU6IntelDrawer"):]
        self.assertNotIn("onclick=", snippet.lower())
        self.assertNotIn("innerHTML", snippet)
        self.assertNotIn("100vh", snippet)

    def test_v9_pillar4_rev_momentum_strong_and_weak_wired(self):
        """v9：驗證第四柱正確對接 notify.compute_monthly_revenue_run_rate 的 rev_momentum_strong / weak 鍵值。"""
        from holdings.global_forecast import synthesize_global_forecast
        from holdings.store import Store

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
            fc = synthesize_global_forecast(card, store=st)
            p4 = fc["factor_attribution"][3]
            self.assertEqual(p4["delta"], 0.30)
            self.assertIn("超前", p4["signal"])
        finally:
            st.db.close()

    def test_v9_macro_regime_transition_and_notify_alert(self):
        """v9：驗證全球總經體制切換偵測與 notify.build_macro_regime_alert / format_message 串接零禁語。"""
        from holdings.global_forecast import detect_macro_regime_transition
        from holdings.notify import build_macro_regime_alert, format_message

        prev_m = {"us10y": 4.2, "curve_10y2y": 0.4, "hy_oas": 2.8, "vix": 15.0, "dxy_broad": 102.0, "usdjpy": 150.0, "brent": 72.0, "copper": 9200.0}
        cur_m = {"us10y": 5.1, "curve_10y2y": -0.2, "hy_oas": 5.4, "vix": 31.0, "dxy_broad": 108.0, "usdjpy": 162.0, "brent": 94.0, "copper": 8400.0}

        tr = detect_macro_regime_transition(prev_m, cur_m)
        self.assertTrue(tr["changed"])
        self.assertTrue(tr["regime_changed"])
        self.assertEqual(tr["cur_regime_id"], "risk_off_crisis")
        self.assertTrue(len(tr["new_stress_flags"]) >= 2)

        al = build_macro_regime_alert(cur_m, prev_regime_id="reflation_capex_boom")
        self.assertTrue(al["changed"])
        msg = format_message(None, macro_regime_alert=al)
        self.assertIsNotNone(msg)
        self.assertIn("全球總經體制切換", msg)
        for banned in ("強力買進", "建議買進", "建議賣出", "停損價", "目標價"):
            self.assertNotIn(banned, msg)

        # 未切換體制時不應洗版
        al_same = build_macro_regime_alert(cur_m, prev_regime_id="risk_off_crisis")
        self.assertFalse(al_same["changed"])
        self.assertIsNone(format_message(None, macro_regime_alert=al_same))

    def test_v9_walkforward_backtest_point_in_time_and_ablation(self):
        """v9：驗證歷史季度 Point-in-Time Walk-Forward 回測、逐柱消融與樣本外 Platt 校準數學。"""
        from holdings.global_forecast import backtest_global_forecast_walkforward
        from holdings.store import Store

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

    def test_v9_local_server_forecast_backtest_and_ui_button(self):
        """v9：驗證 /api/forecast_backtest 端點與前端歷史校準回測按鈕（無 inline onclick/innerHTML）。"""
        from holdings.local_server import dispatch_api_request

        status, body = dispatch_api_request("GET", "/api/forecast_backtest?limit=30", b"")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertIn("mean_brier_score", body)
        self.assertIn("pillar_ablation", body)
        self.assertIn("oos_temperature_calibration", body)

        html = (Path(__file__).resolve().parent / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
        self.assertIn("/api/forecast_backtest", html)
        snippet = html[html.index("initU6IntelDrawer"):]
        self.assertNotIn("onclick=", snippet.lower())
        self.assertNotIn("innerHTML", snippet)
        self.assertNotIn("100vh", snippet)

    def test_v10_yoy_walkforward_positive_oos_bss_real_db(self):
        """v10：實庫驗證 YoY 去季節性 Walk-Forward 回測三柱全正貢獻且留出季 Platt 校準後 BSS > 0。"""
        from holdings.global_forecast import backtest_global_forecast_walkforward
        from holdings.store import DEFAULT_DB, Store

        if not DEFAULT_DB.exists():
            self.skipTest("no local market.db")
        st = Store(DEFAULT_DB, readonly=True)
        try:
            res_op = backtest_global_forecast_walkforward(st, limit=200, mode="yoy", target="op_inc")
            self.assertTrue(res_op["ok"])
            self.assertEqual(res_op["mode_used"], "yoy")
            self.assertEqual(res_op["target_used"], "op_inc")
            self.assertGreaterEqual(res_op["sample_count"], 200)
            # 三大基本面支柱在 YoY 去季節性後皆為正向貢獻
            for ab in res_op["pillar_ablation"]:
                self.assertGreater(ab["brier_improvement"], 0.0, f"{ab['pillar']} should improve Brier in YoY mode")
            oos = res_op["oos_temperature_calibration"]
            self.assertTrue(oos["available"])
            self.assertLess(oos["holdout_calibrated_brier"], oos["holdout_baseline_brier"])
            self.assertGreater(oos["holdout_calibrated_bss"], 0.0)
            self.assertIsNotNone(res_op["recommended_calibration"])

            # 同步驗證 EPS 雙目標分離（納入柱 5 檢定）
            res_eps = backtest_global_forecast_walkforward(st, limit=120, mode="yoy", target="eps")
            self.assertTrue(res_eps["ok"])
            self.assertEqual(res_eps["target_used"], "eps")
            self.assertEqual(len(res_eps["pillar_ablation"]), 4)
        finally:
            st.db.close()

    def test_v10_platt_calibration_and_overhang_separation(self):
        """v10：驗證 synthesize_global_forecast 支援 Platt 校準參數並明確分離基本面與稀釋護欄對數勝算。"""
        import json as _json
        from holdings.global_forecast import synthesize_global_forecast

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
        cal_fc = synthesize_global_forecast(card, calibration={"temperature": 1.25, "intercept": 0.9, "source": "oos_platt_yoy_op_inc"})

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

    def test_v10_local_server_calibrated_forecast_and_yoy_backtest(self):
        """v10：驗證 /api/global_forecast/2330?calibrated=1 與 /api/forecast_backtest?mode=yoy&target=op_inc。"""
        from holdings.local_server import dispatch_api_request

        s1, b1 = dispatch_api_request("GET", "/api/global_forecast/2330?calibrated=1", b"")
        self.assertEqual(s1, 200)
        self.assertTrue(b1["ok"])
        self.assertTrue(b1["calibration_applied"]["active"])
        self.assertIn("log_odds_breakdown", b1)

        s2, b2 = dispatch_api_request("GET", "/api/forecast_backtest?mode=yoy&target=op_inc&limit=120", b"")
        self.assertEqual(s2, 200)
        self.assertTrue(b2["ok"])
        self.assertEqual(b2["mode_used"], "yoy")
        self.assertEqual(b2["target_used"], "op_inc")
        self.assertIn("recommended_calibration", b2)

        html = (Path(__file__).resolve().parent / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
        self.assertIn("?calibrated=1", html)
        snippet = html[html.index("initU6IntelDrawer"):]
        self.assertNotIn("onclick=", snippet.lower())
        self.assertNotIn("innerHTML", snippet)
        self.assertNotIn("100vh", snippet)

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

    def test_v11_portfolio_global_forecast_and_concentration_real_db(self):
        """v11：實庫驗證投資組合層級加權機率、驅動集中度、稀釋曝險與五態總經壓力矩陣。"""
        import json as _json
        from holdings.global_forecast import synthesize_portfolio_global_forecast
        from holdings.store import DEFAULT_DB, Store

        if not DEFAULT_DB.exists():
            self.skipTest("no local market.db")
        st = Store(DEFAULT_DB, readonly=True)
        try:
            res = synthesize_portfolio_global_forecast(
                [
                    {"code": "2330", "weight": 0.45},
                    {"code": "3711", "weight": 0.25},
                    {"code": "3625", "weight": 0.30},
                ],
                store=st,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["holdings_count"], 3)
            wp = res["weighted_probabilities"]
            self.assertAlmostEqual(wp["bull_pct"] + wp["base_pct"] + wp["bear_pct"], 100.0, places=1)
            self.assertEqual(len(res["macro_stress_matrix"]), 5)
            # 3625 具高設質/長債風險（30% 權重），稀釋籌碼曝險必須 >= 20% 且觸發集中度警示
            self.assertGreaterEqual(res["overhang_exposure_pct"], 25.0)
            self.assertTrue(len(res["concentration_alerts"]) >= 1)
            blob = _json.dumps(res, ensure_ascii=False)
            for banned in ("強力買進", "建議買進", "建議賣出", "停損價", "目標價"):
                self.assertNotIn(banned, blob)
        finally:
            st.db.close()

    def test_v11_auto_resolve_forecast_ledger_deterministic(self):
        """v11：驗證預測帳本到期自動對照 market.db 結算（op_inc_yoy / rev_yoy）與精確 Brier 計算。"""
        import datetime as _dt
        import tempfile
        from holdings.global_forecast import auto_resolve_forecast_ledger, record_forecast_prediction
        from holdings.store import Store

        st = Store(":memory:")
        try:
            st.db.execute("INSERT INTO fin_market(code, date, market, op_inc_q) VALUES(?,?,?,?)", ("2330", "2025Q3", "sii", 100.0))
            st.db.execute("INSERT INTO fin_market(code, date, market, op_inc_q) VALUES(?,?,?,?)", ("2330", "2026Q3", "sii", 130.0))
            st.upsert("revenue", [{"code": "2603", "date": "2026-11", "revenue": 1000.0, "yoy": -18.5, "mom": -2.0, "cum_yoy": -10.0}])
            st.db.commit()

            with tempfile.TemporaryDirectory() as td:
                fp = Path(td) / "ledger.json"
                record_forecast_prediction(code="2330", question="2330 op_inc YoY > 20%", prob_yes=0.80, resolve_by="2026-12-01", metric="op_inc_yoy", threshold=20.0, path=fp)
                record_forecast_prediction(code="2603", question="2603 rev YoY > 0%", prob_yes=0.20, resolve_by="2026-12-01", metric="rev_yoy", threshold=0.0, path=fp)
                res = auto_resolve_forecast_ledger(st, path=fp, today=_dt.date(2026, 12, 21))
                self.assertTrue(res["ok"])
                self.assertEqual(res["newly_resolved_count"], 2)
                # (0.8-1)^2 = 0.04, (0.2-0)^2 = 0.04 -> mean Brier = 0.04
                self.assertAlmostEqual(res["brier_report"]["mean_brier_score"], 0.04, places=4)
        finally:
            st.db.close()

    def test_v11_local_server_portfolio_stress_scanner_and_ui_safe(self):
        """v11：驗證 /api/macro_stress/<CODE>、/api/portfolio_global_forecast、/api/global_scanner 與 UI 安全。"""
        import json as _json
        from holdings.local_server import dispatch_api_request

        s1, b1 = dispatch_api_request("GET", "/api/macro_stress/2330", b"")
        self.assertEqual(s1, 200)
        self.assertTrue(b1["ok"])
        self.assertEqual(len(b1["scenarios"]), 5)

        body_p = _json.dumps({"holdings": [{"code": "2330", "weight": 0.6}, {"code": "3625", "weight": 0.4}]}).encode("utf-8")
        s2, b2 = dispatch_api_request("POST", "/api/portfolio_global_forecast", body_p)
        self.assertEqual(s2, 200)
        self.assertTrue(b2["ok"])
        self.assertEqual(len(b2["macro_stress_matrix"]), 5)

        s3, b3 = dispatch_api_request("GET", "/api/global_scanner?limit=15&calibrated=1", b"")
        self.assertEqual(s3, 200)
        self.assertTrue(b3["ok"])
        self.assertGreaterEqual(b3["scanned_count"], 10)

        html = (Path(__file__).resolve().parent / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
        self.assertIn("/api/macro_stress/", html)
        self.assertIn("/api/global_scanner", html)
        snippet = html[html.index("initU6IntelDrawer"):]
        self.assertNotIn("onclick=", snippet.lower())
        self.assertNotIn("innerHTML", snippet)
        self.assertNotIn("100vh", snippet)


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
                "title": "Fed Rate Cut Q1 2027",
                "markets": [
                    {
                        "question": "Will FOMC cut rates in Q1?",
                        "outcomes": '["Yes", "No"]',
                        "outcomePrices": '["0.65", "0.35"]',
                        "volumeNum": 800000,
                    }
                ],
            },
        ]).encode("utf-8")
        pm = parse_polymarket_events(pm_raw)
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
        self.assertLess(ci["p_low_pct"], ci["p_high_pct"])
        blob = _json.dumps(fc, ensure_ascii=False)
        for banned in ("強力買進", "建議買進", "建議賣出", "停損價", "目標價"):
            self.assertNotIn(banned, blob)

    def test_v12_aci_online_conformal_and_cpcv_pbo(self):
        """v12：驗證 ACI 線上共形覆蓋率與 CPCV 組合淨化交叉驗證 / PBO 過擬合審計。"""
        from holdings.global_forecast import apply_aci_interval, compute_aci_calibration, run_cpcv_validation
        from holdings.store import Store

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
            qs = ["2024Q1", "2024Q2", "2024Q3", "2024Q4", "2025Q1", "2025Q2", "2025Q3"]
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

    def test_v12_local_server_signals_cpcv_and_ui_safe(self):
        """v12：驗證 /api/global_signals、/api/forecast_cpcv 與 research_workbench.html UI 安全。"""
        from holdings.local_server import dispatch_api_request

        s1, b1 = dispatch_api_request("GET", "/api/global_signals", b"")
        self.assertEqual(s1, 200)
        self.assertTrue(b1["ok"])
        self.assertIn("pillar_7", b1)

        s2, b2 = dispatch_api_request("GET", "/api/forecast_cpcv?limit=120&n_groups=6&k_test=2", b"")
        self.assertEqual(s2, 200)
        self.assertTrue(b2["ok"])
        self.assertEqual(b2["combinatorial_paths"], 15)  # C(6, 2) = 15

        html = (Path(__file__).resolve().parent / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
        self.assertIn("/api/global_signals", html)
        self.assertIn("/api/forecast_cpcv", html)
        snippet = html[html.index("initU6IntelDrawer"):]
        self.assertNotIn("onclick=", snippet.lower())
        self.assertNotIn("innerHTML", snippet)
        self.assertNotIn("100vh", snippet)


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
        p8_tech = score_supply_chain_hard_data(business_model_id="moat_heavy_capex", is_tech_supply_chain=True)
        p8_fin = score_supply_chain_hard_data(business_model_id="financial_capital", is_tech_supply_chain=False)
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

    def test_v13_local_server_hard_data_openfigi_and_ui_safe(self):
        """v13：驗證 /api/supply_chain_hard_data、/api/openfigi_map 與 research_workbench.html UI 安全。"""
        import json as _json
        from holdings.local_server import dispatch_api_request

        s1, b1 = dispatch_api_request("GET", "/api/supply_chain_hard_data", b"")
        self.assertEqual(s1, 200)
        self.assertTrue(b1["ok"])
        self.assertIn("pillar_8_tech_benchmark", b1)

        s2, b2 = dispatch_api_request(
            "POST",
            "/api/openfigi_map",
            _json.dumps({"jobs": [{"idType": "TICKER", "idValue": "2330"}]}).encode("utf-8"),
        )
        self.assertEqual(s2, 200)
        self.assertTrue(b2["ok"])
        self.assertGreaterEqual(b2["count"], 1)

        html = (Path(__file__).resolve().parent / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
        self.assertIn("/api/supply_chain_hard_data", html)
        snippet = html[html.index("initU6IntelDrawer"):]
        self.assertNotIn("onclick=", snippet.lower())
        self.assertNotIn("innerHTML", snippet)
        self.assertNotIn("100vh", snippet)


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

    def test_v14_local_server_liquidity_tsfm_real_db_and_ui_safe(self):
        """v14：驗證 /api/global_liquidity_energy、/api/tsfm_baseline/2330 實庫與 UI 安全性。"""
        import json as _json
        from holdings.local_server import dispatch_api_request

        s1, b1 = dispatch_api_request("GET", "/api/global_liquidity_energy", b"")
        self.assertEqual(s1, 200)
        self.assertTrue(b1["ok"])
        self.assertIn("assessment", b1)

        s2, b2 = dispatch_api_request("GET", "/api/tsfm_baseline/2330", b"")
        self.assertEqual(s2, 200)
        self.assertTrue(b2["ok"])
        self.assertTrue(b2["direction_prediction_prohibited"])
        self.assertTrue(b2["realized_volatility"]["ok"])
        self.assertTrue(b2["revenue_seasonality"]["ok"])
        blob = _json.dumps(b2, ensure_ascii=False)
        for banned in ("強力買進", "建議買進", "建議賣出", "停損價", "目標價"):
            self.assertNotIn(banned, blob)

        html = (Path(__file__).resolve().parent / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
        self.assertIn("/api/global_liquidity_energy", html)
        self.assertIn("/api/tsfm_baseline/", html)
        snippet = html[html.index("initU6IntelDrawer"):]
        self.assertNotIn("onclick=", snippet.lower())
        self.assertNotIn("innerHTML", snippet)
        self.assertNotIn("100vh", snippet)

if __name__ == "__main__":
    unittest.main()
