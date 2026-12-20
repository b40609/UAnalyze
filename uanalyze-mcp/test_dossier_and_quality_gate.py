"""UAnalyze 6.0 複合編譯器（dossier.py）、正面專業度閘門（quality_gate.py）與資料平面修復離線單元測試。"""
from __future__ import annotations

import datetime as dt
import io
import json
import math
import ssl
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import bridge
import public_data
from holdings import os_ui, share
from holdings.analytics import compute_portfolio_analytics
from holdings.debate import assert_clean_debate
from holdings.dossier import (
    assert_event_study_schema,
    assert_peers_schema,
    compile_portfolio_dossier,
    compile_stock_dossier,
    compute_conditional_frontier,
    parse_holdings_csv_text,
    render_dossier_print_html,
)
from holdings.ontology import classify_business_model
from holdings.portfolio import (
    local_portfolios,
    resolve_codes,
)
from holdings.quality_gate import (
    ShallowReportError,
    assert_dossier_quality,
    validate_portfolio_dossier,
    validate_stock_dossier,
)
from holdings.store import Store


def _seed_rich_store(db_path: str | Path = ":memory:") -> Store:
    """建立含多檔標的、market_quotes、財報、月營收與 Stage B 細項之純離線測試資料庫。"""
    st = Store(db_path)
    st.upsert(
        "names",
        [
            {"code": "3017", "market": "sii", "name": "奇鋐"},
            {"code": "3324", "market": "otc", "name": "雙鴻"},
            {"code": "2891", "market": "sii", "name": "中信金"},
            {"code": "2002", "market": "sii", "name": "中鋼"},
            {"code": "0050", "market": "sii", "name": "元大台灣50"},
            {"code": "2887I", "market": "sii", "name": "台新辛特"},
            {"code": "6739", "market": "rotc", "name": "竹陞科技"},
        ],
    )

    d0 = dt.date(2025, 1, 2)
    mq_rows = []
    per_rows = []
    insti_rows = []
    specs = [
        ("3017", 600.0, 1.3, 24.0, 5.2, "電腦及週邊設備業", "general", 8.0),
        ("3324", 550.0, -0.9, 21.0, 4.5, "電腦及週邊設備業", "general", 7.2),
        ("2891", 38.0, 0.08, 11.5, 1.6, "金融保險業", "financial", 0.95),
        ("2002", 21.0, -0.04, 35.0, 1.05, "鋼鐵工業", "general", 0.12),
    ]
    for s_idx, (code, base_px, slope, base_pe, base_pb, ind, sec_type, eps_q) in enumerate(specs):
        for k in range(120):
            dd = (d0 + dt.timedelta(days=k)).isoformat()
            # 不同個股採正交頻率與相位，確保多檔組合具備真實低相關分散性（ENB > 1.0）
            amp = 18.0 if code in ("3017", "3324") else 1.8
            wave = (
                math.sin(k * (0.37 + s_idx * 0.29) + s_idx * 1.9) * amp
                + math.cos(k * (0.19 + s_idx * 0.41)) * (amp * 0.6)
            )
            close = round(max(5.0, base_px + k * slope * 0.25 + wave), 2)
            # 刻意只寫入 market_quotes（不寫 prices），一併驗證價格平面統一無孤島
            mq_rows.append(
                {
                    "code": code,
                    "date": dd,
                    "market": "otc" if code == "3324" else "sii",
                    "name": code,
                    "open": round(close - 1.0, 2),
                    "high": round(close + 2.0, 2),
                    "low": round(close - 2.0, 2),
                    "close": close,
                    "change": 0.5,
                    "volume": 2000 + k * 10,
                    "pe": round(base_pe + (k % 5) * 0.3, 2),
                    "pb": base_pb,
                    "yield": 2.5,
                }
            )
            if k % 20 == 0 or k == 119:
                per_rows.append(
                    {
                        "code": code,
                        "date": dd,
                        "pe": round(base_pe + (k // 20) * 0.8, 2),
                        "pb": round(base_pb + (k // 40) * 0.1, 2),
                        "yield": 2.5,
                        "src": "test",
                    }
                )
            insti_rows.append(
                {
                    "code": code,
                    "date": dd,
                    "foreign_net": float((k % 5 - 2) * 100),
                    "trust": float((k % 3 - 1) * 30),
                    "dealer": 5.0,
                    "total": 50.0,
                    "src": "test",
                }
            )

        rev_rows = []
        for m_idx in range(14):
            yr = 2025 + (m_idx // 12)
            mo = (m_idx % 12) + 1
            rev_rows.append(
                {
                    "code": code,
                    "date": f"{yr}-{mo:02d}",
                    "revenue": (50 + m_idx * 2) * 1e5,
                    "yoy": 28.0 if code in ("3017", "3324") else (8.0 if code == "2891" else -6.0),
                    "mom": 1.5,
                    "cum_yoy": 25.0 if code in ("3017", "3324") else 5.0,
                    "industry": ind,
                    "src": "test",
                }
            )
        st.upsert("revenue", rev_rows)

        fm_rows = []
        for yr in (2024, 2025):
            for q in (1, 2, 3, 4):
                fm_rows.append(
                    {
                        "code": code,
                        "date": f"{yr}Q{q}",
                        "market": "otc" if code == "3324" else "sii",
                        "sector_type": sec_type,
                        "revenue_q": 200e5,
                        "cogs_q": 140e5,
                        "gross_q": 60e5,
                        "opex_q": 20e5,
                        "op_inc_q": 40e5 if code != "2002" else 3e5,
                        "non_op_q": 1e5,
                        "pretax_q": 41e5 if code != "2002" else 4e5,
                        "net_parent_q": 32e5 if code != "2002" else 2e5,
                        "eps_q": eps_q if yr == 2025 else round(eps_q * 0.8, 2),
                        "equity_parent": 400e5,
                        "nav_per_share": 80.0 if code in ("3017", "3324") else 22.0,
                        "src": "test",
                    }
                )
        st.upsert("fin_market", fm_rows)

        if sec_type != "financial":
            st.upsert(
                "fin",
                [
                    {
                        "code": code,
                        "date": "2025Q3",
                        "revenue": 190e5,
                        "cogs": 135e5,
                        "net_parent": 28e5,
                        "inventory": 70e5,
                        "contract_liab": 12e5,
                        "ocf_ttm": 110e5,
                        "capex_ttm": -35e5,
                        "fcf_ttm": 75e5,
                        "fcf_period": "2025Q3",
                        "src": "test",
                    },
                    {
                        "code": code,
                        "date": "2025Q4",
                        "revenue": 210e5,
                        "cogs": 145e5,
                        "net_parent": 32e5,
                        "inventory": 74e5,
                        "contract_liab": 16e5,
                        "ocf_ttm": 125e5,
                        "capex_ttm": -40e5,
                        "fcf_ttm": 85e5,
                        "fcf_period": "2025Q4",
                        "src": "test",
                    },
                ],
            )
            st.upsert(
                "fin_detail",
                [
                    {
                        "code": code,
                        "date": "2025Q4",
                        "receivables": 48e5,
                        "ppe": 180e5,
                        "depreciation_ytd": 18e5,
                        "amortization_ytd": 2e5,
                        "dep_amort_ttm": 20e5,
                        "capex_ttm_abs": 40e5,
                        "inv_raw": 24e5,
                        "inv_wip": 30e5,
                        "inv_fg": 20e5,
                        "inv_note": "測試附註",
                        "src": "test",
                    }
                ],
            )

    st.upsert("market_quotes", mq_rows)
    st.upsert("per", per_rows)
    st.upsert("insti", insti_rows)
    return st


class TestPublicDataMopsTlsFallback(unittest.TestCase):
    def test_ssl_context_verifies_cert_and_handles_mops_eof(self):
        with tempfile.TemporaryDirectory() as td:
            http = public_data.PublicHttp(cache_dir=Path(td))
            self.assertEqual(http.ctx.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(http.ctx.check_hostname)
            if hasattr(ssl, "OP_IGNORE_UNEXPECTED_EOF"):
                self.assertTrue(bool(http.ctx.options & ssl.OP_IGNORE_UNEXPECTED_EOF))

            mops_url = "https://mopsov.twse.com.tw/mops/web/ajax_t164sb04"
            with patch.object(public_data.os, "name", "nt"):
                self.assertTrue(public_data.PublicHttp._is_mops_tls_eof_glitch(FileNotFoundError(2, "No such file or directory"), "mopsov.twse.com.tw"))
            self.assertFalse(public_data.PublicHttp._is_mops_tls_eof_glitch(FileNotFoundError(2, "No such file"), "www.twse.com.tw"))
            # P1-1：HANDSHAKE_FAILURE 視為可能限流或連線阻擋，不得觸發 curl 回退
            self.assertFalse(
                public_data.PublicHttp._is_mops_tls_eof_glitch(
                    ssl.SSLError("SSLV3_ALERT_HANDSHAKE_FAILURE"), "mopsov.twse.com.tw"
                )
            )

            # 預設 opener 遇到 MOPS Winsock TLS EOF 時，安全回退至 _schannel_curl_read，
            # 且設黏著旗標後第二次 MOPS 請求直接單次走 curl，不重複呼叫 _urlopen（避免雙倍請求）
            with (
                patch.dict(public_data.HOST_MIN_INTERVAL, {"mopsov.twse.com.tw": 0.0}),
                patch.object(http, "_urlopen", side_effect=FileNotFoundError(2, "No such file or directory")) as mock_open,
                patch.object(http, "_schannel_curl_read", return_value=b"<html>MOPS_OK</html>") as mock_curl,
            ):
                with patch.object(public_data.os, "name", "nt"):
                    raw, _meta = http.fetch(mops_url, store_cache=False)
                self.assertEqual(raw, b"<html>MOPS_OK</html>")
                raw2, _meta2 = http.fetch(mops_url + "?q=2", store_cache=False)
                self.assertEqual(raw2, b"<html>MOPS_OK</html>")
                self.assertEqual(mock_open.call_count, 1)
                self.assertEqual(mock_curl.call_count, 2)

            # 自訂 opener（測試環境 mock）遇到異常時，不應觸發系統 curl.exe 回退
            def _bad_opener(req, context=None, timeout=25):
                raise FileNotFoundError(2, "Simulated error")

            http_custom = public_data.PublicHttp(cache_dir=Path(td) / "c2", opener=_bad_opener)
            with (
                patch.dict(public_data.HOST_MIN_INTERVAL, {"mopsov.twse.com.tw": 0.0}),
                self.assertRaises(FileNotFoundError),
            ):
                http_custom.fetch(mops_url, store_cache=False)


class TestAnalyticsUnifiedPricesNoIsland(unittest.TestCase):
    def test_analytics_computes_enb_from_market_quotes_when_prices_empty(self):
        st = _seed_rich_store()
        try:
            # 確認 prices 表完全為空，資料僅在 market_quotes
            c_prices = st.db.execute("SELECT COUNT(*) FROM prices").fetchone()[0]
            self.assertEqual(c_prices, 0)

            rows = [
                {"code": "3017", "name": "奇鋐", "market": "sii", "mv": 600_000, "weight": 50.0, "shares": 1000, "avg_cost": 500.0},
                {"code": "3324", "name": "雙鴻", "market": "otc", "mv": 400_000, "weight": 33.3, "shares": 800, "avg_cost": 480.0},
                {"code": "2891", "name": "中信金", "market": "sii", "mv": 200_000, "weight": 16.7, "shares": 5000, "avg_cost": 35.0},
            ]
            an = compute_portfolio_analytics(rows, st)
            self.assertIsNotNone(an.get("effective_bets"), "market_quotes 有充足收盤價時，effective_bets 不得為 None")
            self.assertGreater(float(an["effective_bets"]), 1.0)
            self.assertEqual(len(an.get("risk_contrib") or []), 3)
            self.assertGreater(float(an.get("port_vol_pct") or 0.0), 0.0)
        finally:
            st.db.close()


class TestPortfolioResolveAndShareFailClosed(unittest.TestCase):
    def test_resolve_etf_preferred_rotc_and_local_portfolios_isolation(self):
        st = _seed_rich_store()
        try:
            hs = parse_holdings_csv_text(
                "帳戶,名稱,類別,市價,均價,股數,損益,報酬率%\n"
                "a,元大台灣50,現股,190,150,1000,40000,26.6\n"
                "a,台新辛特,現股,9.2,10.0,2000,-1600,-8.0\n"
                "a,竹陞科技,現股,210,180,500,15000,16.7\n"
            )
            resolve_codes(hs, st.names())
            self.assertEqual([h.code for h in hs], ["0050", "2887I", "6739"])
            self.assertEqual([h.market for h in hs], ["sii", "sii", "rotc"])

            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                lp_dir = tmp / "portfolios_local"
                lp_dir.mkdir()
                (lp_dir / "aunt_holdings_2026-12-01.csv").write_text(
                    "帳戶,名稱,類別,市價,均價,股數,損益,報酬率%\n阿姨,奇鋐,現股,620,500,1000,120000,24.0\n",
                    encoding="utf-8",
                )
                found = local_portfolios(lp_dir)
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0][0], "aunt_holdings_2026-12-01")

                # share.load_or_init_config 對新發現組合必須預設 Fail-Closed（enabled=False, public_only=True）
                cfg_p = tmp / "share_config.json"
                with patch("holdings.share.other_portfolios", return_value=[("新朋友測試", [])]):
                    cfg = share.load_or_init_config(cfg_p)
                    self.assertFalse(cfg["portfolios"]["新朋友測試"]["enabled"])
                    self.assertTrue(cfg["portfolios"]["新朋友測試"]["public_only"])
        finally:
            st.db.close()


class TestQualityGatePositiveAndNegative(unittest.TestCase):
    def test_quality_gate_rejects_shallow_and_banned_phrases(self):
        # Gate 1：負面合規紅線（含 LaTeX 或買賣喊單禁語直接拋 ValueError）
        with self.assertRaises(ValueError):
            validate_stock_dossier({"code": "3017", "name": "奇鋐"}, md_text="淺層報告 $$x^2$$")
        with self.assertRaises(ValueError):
            validate_stock_dossier({"code": "3017", "name": "奇鋐"}, md_text="公式為 $x^2 + y^2$")
        with self.assertRaises(ValueError):
            validate_stock_dossier({"code": "3017", "name": "奇鋐"}, md_text=r"斜率 \frac{a}{b}")
        with self.assertRaises(ValueError):
            validate_stock_dossier({"code": "3017", "name": "奇鋐"}, md_text="建議目標價 800 元")
        # Windows 路徑含 \int / \end / \left 等片段不可誤報為 LaTeX
        rep_path = validate_stock_dossier(
            {"code": "3017", "name": "奇鋐"},
            md_text=r"報表路徑：C:\Users\int\end\left\report.md 與 [連結](file:///C:/int/end/left/hub.html)",
        )
        self.assertIsInstance(rep_path, dict)

        # Gate 2：正面機構專業度底線（無禁語但漏核心模組時，拋 ShallowReportError）
        shallow = {
            "code": "3017",
            "name": "奇鋐",
            "market": "sii",
            "bm_id": "tech_component",
            "bm_label": "電子零組件",
            "lynch_class": "快速成長",
            "ttm_eps": 25.0,
            "implied_a": None,
            "implied_b": None,
            "deep_ok": False,
            "peers": {"ok": False, "peer_count": 0},
            "event_study_ready": False,
            "the_crux": "",
            "kill_switches": [],
        }
        rep = validate_stock_dossier(shallow, require_stage_b=True, md_text="客觀純文字但漏模組。")
        self.assertFalse(rep["ok"])
        codes_hit = " ".join(it["code"] for it in rep["issues"])
        self.assertIn("DOSSIER_MISSING_DUAL_DCF", codes_hit)
        self.assertIn("DOSSIER_STAGE_B_UNHYDRATED", codes_hit)
        self.assertIn("DOSSIER_MISSING_PEERS", codes_hit)
        self.assertIn("DOSSIER_MISSING_CRUX", codes_hit)
        with self.assertRaises(ShallowReportError):
            assert_dossier_quality(rep)

        # 5871 中租-KY 為金融租賃業，require_stage_b=True 時不應誤報缺製造業存貨，改驗 ROE / PB
        leasing_ok = {
            "code": "5871",
            "name": "中租-KY",
            "market": "sii",
            "bm_id": "financial_leasing",
            "bm_label": "金融租賃",
            "lynch_class": "穩健成長",
            "industry": "其他業",
            "ttm_eps": 12.0,
            "implied_a": 8.0,
            "implied_b": 6.5,
            "roe": 14.5,
            "pb": 1.35,
            "deep_ok": False,
            "peers": {"ok": True, "peer_count": 4},
            "event_study_ready": True,
            "the_crux": "延滯率與資金成本利差是否見頂收斂",
            "kill_switches": [{"name": "ROE 跌破 10%", "hit": False}],
        }
        rep_leasing = validate_stock_dossier(leasing_ok, require_stage_b=True, md_text="客觀分析無禁語。")
        self.assertTrue(rep_leasing["ok"], f"5871 不應誤判失敗：{rep_leasing}")


class TestDossierCompilerAndFrontier(unittest.TestCase):
    def test_stock_and_portfolio_full_dossier_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            st = _seed_rich_store(tmp / "test_market.db")
            try:
                out_stock = tmp / "stock_out"
                res_s = compile_stock_dossier("3017", store=st, include_ua=False, render_html=True, out_dir=out_stock)
                self.assertTrue(res_s["ok"])
                self.assertEqual(res_s["quality_gate"]["p0_count"], 0)
                self.assertTrue((out_stock / "chart_3017.html").exists())
                assert_clean_debate(res_s["markdown"])

                csv_text = (
                    "帳戶,名稱,類別,市價,均價,股數,損益,報酬率%\n"
                    "測試,奇鋐,現股,630,500,2000,260000,26.0\n"
                    "測試,雙鴻,現股,525,560,1000,-35000,-6.25\n"
                    "測試,中信金,現股,40,32,15000,120000,25.0\n"
                    "測試,中鋼,現股,20,24,1000,-4000,-16.7\n"
                    "測試,竹陞科技,現股,210,180,200,6000,16.7\n"
                )
                out_port = tmp / "port_out"
                rep_md_path = tmp / "report.md"
                # 1. 預設模式為 style='brief'（1 頁精簡決策版）
                res_brief = compile_portfolio_dossier(
                    csv_text=csv_text,
                    portfolio_name="unit_port_brief",
                    cash_target_pct=20.0,
                    top_n=3,
                    store=st,
                    include_ua=False,
                    render_html=False,
                )
                self.assertEqual(res_brief["style"], "brief")
                self.assertEqual(res_brief["quality_gate"]["p0_count"], 0)
                self.assertIn("核心結論", res_brief["markdown"])
                self.assertIn("核心重倉一頁總覽", res_brief["markdown"])
                assert_clean_debate(res_brief["markdown"])

                # 硬頁數閘門突變自證：塞入 2 頁假 PDF 到 brief 閘門，必觸發 P0 DOSSIER_BRIEF_EXCEEDS_ONE_PAGE
                fake_2p_pdf = tmp / "two_pages.pdf"
                fake_2p_pdf.write_bytes(b"%PDF-1.4\n" + (b"/Type /Page\n" * 2) + (b"0" * 12000))
                rep_2p = validate_portfolio_dossier(res_brief, style="brief", require_html=False, require_pdf_path=fake_2p_pdf)
                self.assertIn("DOSSIER_BRIEF_EXCEEDS_ONE_PAGE", [i["code"] for i in rep_2p["issues"]])
                with self.assertRaises(ShallowReportError):
                    assert_dossier_quality(rep_2p)

                # 上游鍵契約突變自證：拔掉 events 或 quadrant_label 直接 KeyError，不靜默吐破折號
                with self.assertRaises(KeyError):
                    assert_event_study_schema({"ready": True, "studies": []})
                with self.assertRaises(KeyError):
                    assert_peers_schema({"ok": True, "title": "x", "peer_count": 1, "rows": [{"code": "3017"}], "medians": {}, "highlights": []})

                # 2. 完整投委會附錄模式 style='full'
                res_p = compile_portfolio_dossier(
                    csv_text=csv_text,
                    portfolio_name="unit_port",
                    cash_target_pct=20.0,
                    top_n=3,
                    store=st,
                    include_ua=False,
                    render_html=True,
                    style="full",
                    out_dir=out_port,
                    report_out=rep_md_path,
                )
                self.assertTrue(res_p["ok"])
                self.assertEqual(res_p["quality_gate"]["p0_count"], 0)
                self.assertEqual(len(res_p["frontier"]), 5)
                # 驗證條件式有效前緣確實釋放現金並壓低組合波動率
                base_fp = res_p["frontier"][0]
                obj_a_fp = res_p["frontier"][2]
                self.assertAlmostEqual(base_fp["cash_pct"], 0.0, places=1)
                self.assertGreater(obj_a_fp["cash_pct"], 10.0)
                self.assertLessEqual(obj_a_fp["ann_vol_pct"], base_fp["ann_vol_pct"])

                # 驗證 include_ua=False 純公開隔離
                for td_item in res_p["top_dossiers"]:
                    self.assertIsNone(td_item["ua_market"])

                # 驗證離線工作檯檔案與 OS UI / 行動端防溢位底線
                hub_html = (out_port / "hub.html").read_text(encoding="utf-8")
                self.assertIn(os_ui.MARKER, hub_html)
                self.assertIn("data-ua-os-slot", hub_html)
                self.assertIn("overflow-x: clip", hub_html)
                self.assertTrue((out_port / "index.html").exists())
                self.assertTrue((out_port / "chart_3017.html").exists())
                self.assertTrue(rep_md_path.exists())
                assert_clean_debate(res_p["markdown"])

                # 邊界檢查：空 CSV 必拋 ValueError；cash_target_pct > 95 標籤與計算一致夾成 95%
                with self.assertRaises(ValueError):
                    compile_portfolio_dossier(csv_text="帳戶,名稱,類別,市價,均價,股數,損益,報酬率%\n", store=st, render_html=False)
                fr_clamped = compute_conditional_frontier(res_p["rows"], st, cash_target_pct=120.0)
                self.assertIn("95%", fr_clamped[1]["label"])
                self.assertNotIn("120%", fr_clamped[1]["label"])
                with self.assertRaises(ValueError):
                    compute_conditional_frontier(res_p["rows"], st, cash_target_pct=float("nan"))

                # 反假綠燈驗證：列印 HTML 必含跨頁表頭與刊頭；金融業本體論正確歸類且不誤報缺存貨
                print_html = render_dossier_print_html(res_p["markdown"], title="測試投委會報告", subtitle="基準日 2025-12-01")
                self.assertIn("table-header-group", print_html)
                self.assertIn("doc-banner", print_html)
                self.assertEqual(classify_business_model("2891", "金融保險業")["id"], "financial_capital")
                self.assertEqual(classify_business_model("5871", "其他業")["id"], "financial_capital")
                self.assertNotIn("尚未補抓該股 Stage B 個股存貨細項", res_p["markdown"].split("### 2891")[1].split("## 七、")[0])

                # 負向突變自證：故意注入 None 髒字面量、空事件表、空同業四象限、金融股存貨錯位，品質閘門必全數 P0 阻斷！
                bad_dirty = dict(res_p, markdown=res_p["markdown"] + "\n- 營業費用飛輪（營運槓桿 DOL None 倍）")
                rep_dirty = validate_portfolio_dossier(bad_dirty, require_html=False)
                self.assertIn("RENDER_DIRTY_LITERAL", [i["code"] for i in rep_dirty["issues"]])
                with self.assertRaises(ShallowReportError):
                    assert_dossier_quality(rep_dirty)

                bad_ev_md = res_p["markdown"].split("## 五、")[0] + (
                    "## 五、13 年無前視歷史事件勝率與四宮格\n\n"
                    "| 代號 名稱 | 當前觸發 | 象限 | 勝率 | 報酬 | 歷史 |\n"
                    "| :--- | :--- | :--- | ---: | ---: | :--- |\n"
                    "| **3017 奇鋐** | 無 | — (n=0) | `—` | `—` | — |\n\n"
                ) + "## 六、" + res_p["markdown"].split("## 六、", 1)[1]
                bad_ev = dict(res_p, markdown=bad_ev_md)
                bad_ev["top_dossiers"] = [dict(res_p["top_dossiers"][0], event_study_ready=True)]
                rep_ev = validate_portfolio_dossier(bad_ev, require_html=False)
                self.assertIn("PORT_RENDER_EMPTY_EVENT_TABLE", [i["code"] for i in rep_ev["issues"]])

                bad_pk_md = res_p["markdown"].split("## 四、")[0] + (
                    "## 四、細分供應鏈橫向市占 PK 與美股 SEC EDGAR 客戶錨點\n\n"
                    "| 重倉標的 | 同業池 | 份額 | 毛利 | 四象限定位 | 訊號 |\n"
                    "| :--- | :--- | ---: | ---: | :--- | :--- |\n"
                    "| **3017 奇鋐** | 測試 (4家) | `25%` | `30%` | — | 訊號 |\n\n"
                ) + "## 五、" + res_p["markdown"].split("## 五、", 1)[1]
                rep_pk = validate_portfolio_dossier(dict(res_p, markdown=bad_pk_md), require_html=False)
                self.assertIn("PORT_RENDER_EMPTY_PEER_QUADRANT", [i["code"] for i in rep_pk["issues"]])

                bad_fin_md = res_p["markdown"].replace(
                    "### 2891 中信金",
                    "### 2891 中信金\n- 本機尚未補抓該股 Stage B 個股存貨細項",
                    1,
                )
                rep_fin = validate_portfolio_dossier(dict(res_p, markdown=bad_fin_md), require_html=False)
                self.assertIn("PORT_FIN_ONTOLOGY_MISMATCH", [i["code"] for i in rep_fin["issues"]])
            finally:
                st.db.close()


class TestMcpBridgeFullDossierGuard(unittest.TestCase):
    def test_bridge_blocks_non_csv_or_dotenv_paths(self):
        req_json = json.dumps(
            {
                "tool": "uanalyze_full_dossier",
                "args": {"mode": "portfolio", "csv_path": ".env"},
            },
            ensure_ascii=False,
        )
        buf = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(req_json)), redirect_stdout(buf):
            bridge.handle_request()
        payload = json.loads(buf.getvalue().strip())
        self.assertIn("error", payload)
        self.assertIn("csv_path", payload["error"])

        # 防路徑遍歷：portfolio_name 含 .. 或斜線必須被拒絕
        req_trav = json.dumps(
            {
                "tool": "uanalyze_full_dossier",
                "args": {"mode": "portfolio", "portfolio_name": "../evil", "csv_text": "帳戶,名稱,類別,市價,均價,股數,損益,報酬率%\na,奇鋐,現股,600,500,1000,100000,20\n"},
            },
            ensure_ascii=False,
        )
        buf2 = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(req_trav)), redirect_stdout(buf2):
            bridge.handle_request()
        payload2 = json.loads(buf2.getvalue().strip())
        self.assertIn("error", payload2)
        self.assertIn("portfolio_name", payload2["error"])

        # 防任意寫檔：pdf_out 不得指向 private/reports/ 目錄以外
        req_pdf = json.dumps(
            {
                "tool": "uanalyze_full_dossier",
                "args": {"mode": "stock", "stock_code": "3017", "pdf_out": "C:/Windows/Temp/evil.pdf"},
            },
            ensure_ascii=False,
        )
        buf3 = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(req_pdf)), redirect_stdout(buf3):
            bridge.handle_request()
        payload3 = json.loads(buf3.getvalue().strip())
        self.assertIn("error", payload3)
        self.assertIn("pdf_out", payload3["error"])


if __name__ == "__main__":
    unittest.main()
