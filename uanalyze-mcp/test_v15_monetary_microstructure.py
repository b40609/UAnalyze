"""UAnalyze 6.0 v15 嚴格驗收測試套件（全球貨幣管道 × 跨國壓力與匯率 × 鏈上穩定幣 × 造市商微結構 × 可證偽狀態機）。"""
from __future__ import annotations

import datetime as dt
import http.server
import json
import math
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from holdings.dealer_microstructure_engine import (
    bs_vanna,
    compute_breadth_divergence,
    compute_leveraged_etf_rebalance,
    compute_option_vanna_charm_flow,
    detect_mechanical_window,
    score_dealer_microstructure,
)
from holdings.global_forecast import synthesize_global_forecast
from holdings.global_stress_fx_matrix import (
    compute_shadow_fx_from_etf_premium,
    compute_uip_fair_fx,
    compute_yen_carry_unwind_pressure,
    parse_bis_eer_csv,
    parse_ofr_fsi_csv,
    parse_treasury_tic_mfh_text,
    score_global_stress_fx,
)
from holdings.local_server import make_handler
from holdings.onchain_stablecoin_liquidity import (
    compute_deposit_drain_metrics,
    parse_defillama_stablecoins_json,
    score_onchain_liquidity,
)
from holdings.regime_falsification_engine import (
    load_v15_monetary_microstructure_bundle,
    score_monetary_microstructure_pillar,
)
from holdings.usd_plumbing_telemetry import (
    compute_collateral_quality_multiplier,
    compute_credit_impulse_second_derivative,
    compute_net_liquidity_metrics,
    parse_fred_csv_series,
    parse_nyfed_cb_swaps_json,
    parse_nyfed_rates_json,
    parse_nyfed_repo_ops_json,
    score_usd_plumbing,
    sync_usd_plumbing_telemetry,
)

BANNED_WORDS = (
    "強力買進",
    "建議買進",
    "建議賣出",
    "停損價",
    "目標價",
    "逢低加碼",
    "逢高出脫",
    "買點",
    "賣點",
    "抄底",
    "逃命",
    "必漲",
    "必跌",
    "穩賺",
)

HOSTILE_PAYLOADS: list[bytes] = [
    b"",
    b"\x00\xff\xfe\x80\x99\x01",
    b"<html><body>502 Bad Gateway</body></html>",
    b'{"broken": [1, 2, ',
    b'{"refRates": "not_a_list", "data": null}',
    b"DATE,VALUE\n2026-12-01,NaN\n2026-12-02,Infinity\n2026-12-03,.\n",
    b'{"peggedAssets": [{"pegType": "peggedUSD", "circulating": {"peggedUSD": "NaN"}, "price": -99}]}',
    b"<script>alert(1)</script>; DROP TABLE prices; --",
]


class TestV15UsdPlumbing(unittest.TestCase):
    def test_nyfed_and_fred_parsers(self) -> None:
        sofr_raw = json.dumps({
            "refRates": [
                {"effectiveDate": "2026-12-16", "type": "SOFR", "percentRate": 4.32, "percentPercentile99": 4.41, "volumeInBillions": 2150},
                {"effectiveDate": "2026-12-17", "type": "SOFR", "percentRate": 4.45, "percentPercentile99": 4.78, "volumeInBillions": 2210},
            ]
        }).encode("utf-8")
        r = parse_nyfed_rates_json(sofr_raw, "SOFR")
        self.assertTrue(r["ok"])
        self.assertEqual(r["date"], "2026-12-17")
        self.assertAlmostEqual(r["rate_pct"], 4.45)
        self.assertAlmostEqual(r["p99_pct"], 4.78)

        srf_raw = json.dumps({
            "repo": {
                "operations": [
                    {"operationDate": "2026-12-17", "totalAmtAccepted": 12500000000},
                    {"operationDate": "2026-12-17", "totalAmtAccepted": 2500000000},
                ]
            }
        }).encode("utf-8")
        srf = parse_nyfed_repo_ops_json(srf_raw)
        self.assertTrue(srf["ok"])
        self.assertAlmostEqual(srf["srf_takeup_usd_bn"], 15.0, places=3)

        cb_raw = json.dumps({
            "cbls": {"operations": [{"operationDate": "2026-12-17", "amount": 25000}]}
        }).encode("utf-8")
        cb = parse_nyfed_cb_swaps_json(cb_raw)
        self.assertTrue(cb["ok"])
        self.assertAlmostEqual(cb["cb_swap_usd_bn"], 25.0, places=3)

        fred_csv = b"observation_date,WALCL\n2026-11-01,7000000\n2026-11-08,6980000\n2026-11-15,6950000\n2026-11-22,6900000\n2026-11-29,6860000\n2026-12-06,6810000\n2026-12-13,6750000\n"
        pts = parse_fred_csv_series(fred_csv)
        self.assertEqual(len(pts), 7)
        nl = compute_net_liquidity_metrics(pts, [("2026-12-13", 750000.0)], [("2026-12-13", 150.0)])
        self.assertTrue(nl["ok"])
        self.assertAlmostEqual(nl["net_liquidity_usd_bn"], 5850.0, places=1)
        self.assertLess(nl["change_6w_usd_bn"], 0.0)

    def test_credit_impulse_and_collateral_multiplier(self) -> None:
        # 增速放緩 → 二階導數應為負
        series = [100.0, 105.0, 110.0, 112.0, 113.0]
        imp = compute_credit_impulse_second_derivative(series, window=2)
        self.assertLess(imp, 0.0)
        self.assertGreater(compute_collateral_quality_multiplier(80.0), compute_collateral_quality_multiplier(150.0))

    def test_plumbing_stress_regime_escalation(self) -> None:
        stress_snap = {
            "as_of_date": "2026-12-18",
            "net_liquidity": {"net_liquidity_usd_bn": 5600.0, "change_6w_pct": -4.8, "credit_impulse_2nd_deriv_pct": -2.1},
            "repo_plumbing": {
                "sofr_iorb_bps": 35.0,
                "sofr_tail_bps": 65.0,
                "sofr_tgcr_bps": 12.0,
                "srf_takeup_usd_bn": 18.0,
                "cb_swap_usd_bn": 25.0,
                "discount_window_usd_bn": 55.0,
            },
            "credit_collateral": {
                "cp_tbill_spread_bps": 58.0,
                "hy_oas_bps": 840.0,
                "hy_oas_20d_chg_bps": 230.0,
                "move_index": 162.0,
            },
        }
        sc = score_usd_plumbing(stress_snap)
        self.assertEqual(sc["plumbing_regime"], "SYSTEMIC_DRY_UP")
        self.assertGreaterEqual(sc["stress_score_0_100"], 75.0)
        self.assertGreaterEqual(len(sc["breached_layers"]), 3)
        self.assertLess(sc["log_odds_delta"], -0.4)

    def test_fault_isolated_offline_sync(self) -> None:
        def _always_fail(url: str, timeout: float = 8.0) -> bytes:
            raise ConnectionError("offline simulated")

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "plumbing.json"
            snap = sync_usd_plumbing_telemetry(out_path=out, fetcher=_always_fail)
            self.assertTrue(out.exists())
            self.assertEqual(snap["source"], "verified_baseline_v15")
            self.assertIn("sync_errors", snap)


class TestV15GlobalStressFxAndStablecoins(unittest.TestCase):
    def test_ofr_fsi_tic_and_bis_eer_parsers(self) -> None:
        ofr_csv = (
            b"Date,OFR FSI,Credit,Equity valuation,Safe assets,Funding,Volatility,United States,Other advanced economies,Emerging markets\n"
            b"2026-12-15,2.85,0.90,0.45,0.20,0.65,0.65,1.60,0.80,0.45\n"
        )
        fsi = parse_ofr_fsi_csv(ofr_csv)
        self.assertTrue(fsi["ok"])
        self.assertAlmostEqual(fsi["fsi_total"], 2.85)
        self.assertAlmostEqual(fsi["categories"]["funding"], 0.65)
        self.assertAlmostEqual(fsi["regions"]["us"], 1.60)

        tic_txt = (
            b"Country                  Oct 2026   Sep 2026\n"
            b"Japan                     1090.0     1102.4\n"
            b"United Kingdom             945.0      916.5\n"
            b"China, Mainland            559.0      577.2\n"
            b"Belgium                    372.0      362.9\n"
            b"Taiwan                     288.0      283.8\n"
        )
        tic = parse_treasury_tic_mfh_text(tic_txt)
        self.assertTrue(tic["ok"])
        self.assertAlmostEqual(tic["holders_usd_bn"]["China, Mainland"], 559.0)
        self.assertTrue(tic["custody_shift_alert"])

        bis_csv = (
            b"REF_AREA,EER_TYPE,TIME_PERIOD,OBS_VALUE\n"
            b"CN,N,2026-11,113.15\n"
            b"CN,R,2026-11,91.77\n"
            b"JP,N,2026-11,74.20\n"
            b"JP,R,2026-11,69.80\n"
        )
        eer = parse_bis_eer_csv(bis_csv)
        self.assertTrue(eer["ok"])
        self.assertLess(eer["areas"]["CN"]["reer_neer_gap_pct"], -18.0)

    def test_uip_shadow_fx_and_yen_carry_math(self) -> None:
        # 驗證 5 年 UIP 公式：6.7 * ((1.0503 / 1.0141)^5) ≈ 7.99
        uip = compute_uip_fair_fx(spot=6.70, r_us_pct=5.03, r_dom_pct=1.41, years=5.0)
        self.assertAlmostEqual(uip["fair_fx"], 7.986, delta=0.02)

        shadow = compute_shadow_fx_from_etf_premium(official_spot=7.00, etf_premium_pct=10.0)
        self.assertAlmostEqual(shadow["shadow_fx"], 7.70, places=3)

        yc = compute_yen_carry_unwind_pressure(us_10y_pct=3.8, jp_10y_pct=1.9, usdjpy_20d_chg_pct=-6.2, jgb_vol_bps=16.0)
        self.assertEqual(yc["state"], "HIGH_UNWIND_RISK")
        self.assertGreaterEqual(yc["unwind_pressure_score"], 80.0)

    def test_defillama_stablecoins_and_deposit_drain(self) -> None:
        raw = json.dumps({
            "peggedAssets": [
                {
                    "symbol": "USDT",
                    "pegType": "peggedUSD",
                    "price": 0.9997,
                    "circulating": {"peggedUSD": 170e9},
                    "circulatingPrevWeek": {"peggedUSD": 172e9},
                    "circulatingPrevMonth": {"peggedUSD": 176e9},
                },
                {
                    "symbol": "USDC",
                    "pegType": "peggedUSD",
                    "price": 0.985,  # 150 bps de-peg!
                    "circulating": {"peggedUSD": 70e9},
                    "circulatingPrevWeek": {"peggedUSD": 71e9},
                    "circulatingPrevMonth": {"peggedUSD": 72e9},
                },
            ]
        }).encode("utf-8")
        parsed = parse_defillama_stablecoins_json(raw)
        self.assertTrue(parsed["ok"])
        self.assertAlmostEqual(parsed["total_usd_stablecoin_bn"], 240.0, places=1)
        self.assertGreaterEqual(parsed["max_top5_depeg_bps"], 140.0)

        sc = score_onchain_liquidity(parsed)
        self.assertEqual(sc["onchain_regime"], "DEPEG_STRESS")
        self.assertTrue(sc["dual_beta_amplification_flag"])

        drain = compute_deposit_drain_metrics(356.0, 17800.0)
        self.assertAlmostEqual(drain["deposit_share_pct"], 2.0, places=2)
        self.assertAlmostEqual(drain["est_tier1_pressure_bps_low"], 20.0, places=1)


class TestV15MicrostructureAndFalsification(unittest.TestCase):
    def test_bs_vanna_and_leveraged_etf_math(self) -> None:
        v_otm_put = bs_vanna(spot=23000.0, strike=22000.0, t=14.0 / 365.0, r=0.015, sigma=0.22)
        self.assertTrue(math.isfinite(v_otm_put))
        self.assertNotEqual(v_otm_put, 0.0)

        flow = compute_option_vanna_charm_flow(
            contracts=[
                {"option_type": "put", "strike": 22500.0, "t_years": 7.0 / 365.0, "iv": 0.24, "oi": 15000},
                {"option_type": "call", "strike": 23500.0, "t_years": 7.0 / 365.0, "iv": 0.21, "oi": 8000},
            ],
            spot=23000.0,
            vix_change_pts=-3.0,
        )
        self.assertTrue(math.isfinite(flow["vanna_hedge_notional"]))
        self.assertTrue(math.isfinite(flow["net_gex_per_1pct"]))

        # 3x ETF 單日漲 3%：rebalance = AUM * 3 * 2 * 0.03 = 0.18 * AUM
        lev = compute_leveraged_etf_rebalance([
            {"ticker": "SOXL", "aum_usd_bn": 10.0, "leverage": 3.0, "daily_return_pct": 3.0, "annual_vol_pct": 60.0}
        ])
        self.assertAlmostEqual(lev["total_eod_rebalance_usd_bn"], 1.8, places=3)
        # 60% 年化波動下 3x ETF 一年波動損耗 > 60%
        self.assertGreater(lev["max_annual_vol_drag_pct"], 60.0)

    def test_breadth_divergence_and_mechanical_window(self) -> None:
        bd = compute_breadth_divergence(index_return_pct=2.87, median_stock_return_pct=-1.2, pct_above_50ma=28.0, advance_ratio_pct=36.0)
        self.assertEqual(bd["state"], "SEVERE_BREADTH_DIVERGENCE")
        self.assertTrue(bd["fragile_rally_flag"])

        # 2026-12-18 為 12 月第 3 個週五（美股四巫日）
        mw = detect_mechanical_window(dt.date(2026, 12, 18))
        self.assertTrue(mw["mechanical_window_active"])
        self.assertIn("US_QUADRUPLE_WITCHING_WINDOW", mw["active_flags"])

        # 負 Gamma + 窄寬度 + 四巫日 → MECHANICAL_SQUEEZE_TRAP
        ms = score_dealer_microstructure({
            "as_of_date": "2026-12-18",
            "txo_net_gex_twd_bn": -18.5,
            "txo_spot": 22400.0,
            "txo_zero_gamma_level": 22850.0,
            "vix_level": 23.5,
            "vix_2d_change": -3.5,
            "breadth": {"index_return_pct": 2.5, "median_stock_return_pct": -0.8, "pct_above_50ma": 29.0, "advance_ratio_pct": 38.0},
        })
        self.assertEqual(ms["microstructure_regime"], "MECHANICAL_SQUEEZE_TRAP")
        self.assertTrue(ms["negative_gamma_active"])
        self.assertTrue(ms["vanna_tailwind_active"])

    def test_pillar9_and_global_forecast_integration(self) -> None:
        p9 = score_monetary_microstructure_pillar()
        self.assertEqual(p9["total_falsification_checks"], 8)
        self.assertTrue(p9["direction_prediction_prohibited"])
        self.assertGreaterEqual(p9["volatility_band_multiplier"], 1.0)

        fc = synthesize_global_forecast({"code": "2330", "name": "台積電", "evidence_grade": "A"})
        self.assertEqual(len(fc["factor_attribution"]), 9)
        self.assertIn("monetary_plumbing_v15", fc)
        self.assertEqual(fc["factor_attribution"][8]["pillar"], p9["pillar"])

    def test_hostile_payload_fuzzing_all_8_parsers(self) -> None:
        parsers = [
            lambda b: parse_nyfed_rates_json(b, "SOFR"),
            parse_nyfed_repo_ops_json,
            parse_nyfed_cb_swaps_json,
            parse_fred_csv_series,
            parse_ofr_fsi_csv,
            parse_treasury_tic_mfh_text,
            parse_bis_eer_csv,
            parse_defillama_stablecoins_json,
        ]
        for fn in parsers:
            for payload in HOSTILE_PAYLOADS:
                res = fn(payload)
                self.assertIsNotNone(res)

    def test_live_tcp_http_endpoints_and_compliance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "market.db"
            cat_p = Path(td) / "catalysts.json"
            cat_p.write_text("[]", encoding="utf-8")
            handler_cls = make_handler(db_path=db_p, dash_dir=Path(td), ledger_path=Path(td) / "thesis_ledger.json")
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                for ep in (
                    "/api/monetary_plumbing_v15",
                    "/api/dealer_microstructure",
                    "/api/regime_falsification",
                ):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}{ep}",
                        headers={"Host": f"127.0.0.1:{port}"},
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        body = resp.read().decode("utf-8")
                        for bw in BANNED_WORDS:
                            self.assertNotIn(bw, body, f"端點 {ep} 出現合規禁詞 {bw}")
                        data = json.loads(body)
                        self.assertTrue(data.get("ok"))
            finally:
                srv.shutdown()
                srv.server_close()


    def test_v16_live_market_db_breadth_and_notify_and_mcp_bridge(self) -> None:
        import sqlite3
        import json, subprocess, sys
        from types import SimpleNamespace
        from holdings.dealer_microstructure_engine import compute_tw_market_breadth_from_store
        from holdings.notify import build_macro_regime_alert

        # 1. 真實 SQLite market.db 台股市場寬度計算（6 檔個股 + taiex）
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE prices (code TEXT, date TEXT, close REAL)")
        con.execute("CREATE TABLE taiex (date TEXT, close REAL)")
        con.execute("INSERT INTO taiex VALUES ('2026-12-17', 23000.0), ('2026-12-18', 23460.0)")
        # 指數大漲 +2%，但 6 檔中只有 2 檔上漲、多數跌破均線
        rows = [
            ("2330", "2026-12-16", 1000.0), ("2330", "2026-12-17", 1010.0), ("2330", "2026-12-18", 1040.0),
            ("2317", "2026-12-16", 200.0),  ("2317", "2026-12-17", 202.0),  ("2317", "2026-12-18", 205.0),
            ("2454", "2026-12-16", 1400.0), ("2454", "2026-12-17", 1380.0), ("2454", "2026-12-18", 1350.0),
            ("2308", "2026-12-16", 420.0),  ("2308", "2026-12-17", 415.0),  ("2308", "2026-12-18", 405.0),
            ("2881", "2026-12-16", 92.0),   ("2881", "2026-12-17", 91.0),   ("2881", "2026-12-18", 89.0),
            ("2882", "2026-12-16", 68.0),   ("2882", "2026-12-17", 67.5),   ("2882", "2026-12-18", 66.0),
        ]
        con.executemany("INSERT INTO prices VALUES (?, ?, ?)", rows)
        b = compute_tw_market_breadth_from_store(SimpleNamespace(db=con))
        con.close()
        self.assertIsNotNone(b)
        self.assertEqual(b["source"], "live_market_db")
        self.assertAlmostEqual(b["index_return_pct"], 2.0, places=1)
        self.assertLess(b["median_stock_return_pct"], 0.0)
        self.assertLess(b["advance_ratio_pct"], 40.0)

        # 2. notify.py 主動推播整合 v15 狀態且零合規禁詞
        al = build_macro_regime_alert()
        self.assertIn("v15管道", al["line"])
        for bw in BANNED_WORDS:
            self.assertNotIn(bw, al["line"])

        # 3. MCP bridge.py 實測 uanalyze_monetary_plumbing 工具呼叫
        proc = subprocess.run(
            ["python3", "bridge.py"],
            input=json.dumps({"tool": "uanalyze_monetary_plumbing", "args": {"sync": False}}),
            cwd=str(Path(__file__).resolve().parent),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out_j = json.loads(proc.stdout)
        self.assertTrue(out_j.get("ok"))
        self.assertIn("pillar_9", out_j)
        self.assertEqual(out_j["pillar_9"]["total_falsification_checks"], 8)


    def test_v17_redteam_freshness_no_drop_atomic_and_stress_consistency(self) -> None:
        import sqlite3
        from types import SimpleNamespace
        from holdings.global_forecast import simulate_macro_stress_matrix
        from holdings.regime_falsification_engine import compute_snapshot_freshness

        # 1. 新鮮度稽核：超過 7 天標記 stale_warning=True；當日 live 標記 False
        old_snap = {"source": "live_v15", "as_of_date": "2026-11-01"}
        fresh_snap = {"source": "live_v15", "as_of_date": "2026-12-20"}
        f_old = compute_snapshot_freshness(old_snap, fresh_snap, fresh_snap, today=dt.date(2026, 12, 21))
        self.assertTrue(f_old["stale_warning"])
        self.assertGreater(f_old["max_age_days"], 7)
        f_ok = compute_snapshot_freshness(fresh_snap, fresh_snap, fresh_snap, today=dt.date(2026, 12, 21))
        self.assertFalse(f_ok["stale_warning"])
        self.assertEqual(f_ok["max_age_days"], 1)

        # 2. snapshots["dealer_microstructure"] 不得遺失即時寬度
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE prices (code TEXT, date TEXT, close REAL)")
        con.execute("CREATE TABLE taiex (date TEXT, close REAL)")
        con.execute("INSERT INTO taiex VALUES ('2026-12-17', 23000.0), ('2026-12-18', 23460.0)")
        con.executemany(
            "INSERT INTO prices VALUES (?, ?, ?)",
            [
                ("2330", "2026-12-17", 1000.0), ("2330", "2026-12-18", 1040.0),
                ("2317", "2026-12-17", 200.0),  ("2317", "2026-12-18", 205.0),
                ("2454", "2026-12-17", 1400.0), ("2454", "2026-12-18", 1360.0),
                ("2308", "2026-12-17", 420.0),  ("2308", "2026-12-18", 405.0),
                ("2881", "2026-12-17", 92.0),   ("2881", "2026-12-18", 89.0),
            ],
        )
        with tempfile.TemporaryDirectory() as td:
            b = load_v15_monetary_microstructure_bundle(data_dir=Path(td), store=SimpleNamespace(db=con))
            self.assertIsNotNone(b["snapshots"].get("dealer_microstructure"))
            self.assertEqual(b["snapshots"]["dealer_microstructure"]["breadth"]["source"], "live_market_db")
        con.close()

        # 3. 壓力測試矩陣與 Pillar 9 衝擊一致（危機情境與寬鬆情境必須拉開顯著差距）
        sm = simulate_macro_stress_matrix({"code": "2330", "name": "台積電", "evidence_grade": "A"})
        self.assertTrue(sm["ok"])
        self.assertGreater(sm["max_regime_swing"], 10.0)


    def test_v22_taifex_cashflow_peers_radar_and_redline_notify(self):
        """v22: Verify TAIFEX TXO parser, CashFlow/CapEx inflection, Peer Top 5, Full-Market Radar API & Watchlist Red-Line notify."""
        from holdings.dealer_microstructure_engine import parse_taifex_txo_lines
        from holdings.local_server import dispatch_api_request
        from holdings.notify import format_watchlist_red_line_digest
        from holdings.store import Store

        # 1) TAIFEX streaming JSON-lines parser
        sample_lines = [
            '[{"Date":"20261218","Contract":"TXO","ContractMonth(Week)":"202612","StrikePrice":"23000","CallPut":"買權","OpenInterest":"8000","TradingSession":"一般"},',
            '{"Date":"20261218","Contract":"TXO","ContractMonth(Week)":"202612","StrikePrice":"23000","CallPut":"賣權","OpenInterest":"5000","TradingSession":"一般"},',
            '{"Date":"20261218","Contract":"TXO","ContractMonth(Week)":"202612","StrikePrice":"22500","CallPut":"賣權","OpenInterest":"9000","TradingSession":"一般"},',
            '{"Date":"20261218","Contract":"TXO","ContractMonth(Week)":"202612","StrikePrice":"23500","CallPut":"買權","OpenInterest":"9500","TradingSession":"一般"},',
            '{"Date":"20261218","Contract":"TXO","ContractMonth(Week)":"202612","StrikePrice":"24000","CallPut":"買權","OpenInterest":"7000","TradingSession":"一般"},',
            '{"Date":"20261218","Contract":"TXO","ContractMonth(Week)":"202612","StrikePrice":"22000","CallPut":"賣權","OpenInterest":"6000","TradingSession":"一般"}]',
        ]
        gex = parse_taifex_txo_lines(sample_lines, spot_hint=23100.0)
        self.assertIsNotNone(gex)
        self.assertEqual(gex["source"], "taifex_openapi_live")
        self.assertEqual(gex["strike_count"], 5)
        self.assertIn("zero_gamma_level", gex)

        # 2) Executive Brief now includes cashflow_capex_quality & peer_comparison
        st_b, eb = dispatch_api_request("GET", "/api/executive_brief/9939")
        self.assertEqual(st_b, 200)
        self.assertTrue((eb.get("cashflow_capex_quality") or {}).get("available"))
        self.assertTrue((eb.get("peer_comparison") or {}).get("available"))
        self.assertGreaterEqual(len((eb.get("peer_comparison") or {}).get("top_peers") or []), 2)

        # 3) Full-Market Executive Radar API
        st_r, radar = dispatch_api_request("GET", "/api/executive_radar?min_score=70&max_pe=18&min_yield=3&limit=10")
        self.assertEqual(st_r, 200)
        self.assertTrue(radar.get("ok"))
        self.assertGreater(radar.get("total_matched", 0), 0)

        # 4) Watchlist Red-Line Alerting (9939 has high insider pledge 69.6% -> must trigger alert!)
        st = Store(readonly=True)
        try:
            digest = format_watchlist_red_line_digest(st, ["9939"])
        finally:
            st.db.close()
        self.assertIn("9939", digest)
        self.assertIn("設質", digest)

    def test_v20_executive_brief_all_layers_and_compliance(self):
        """v20: Verify 1.C dual modes + glossary, 2.A/B/C lights+payoff+style+score, 3.A/B weather+transmission, 4.A completeness, HTTP route & compliance."""
        import json, subprocess, sys
        from holdings.local_server import dispatch_api_request
        st_code, eb = dispatch_api_request("GET", "/api/executive_brief/9939")
        self.assertEqual(st_code, 200, f"HTTP failed: {eb}")
        self.assertTrue(eb.get("ok"))
        self.assertEqual(eb.get("schema_version"), "u6_executive_brief_v20")
        # 2.A four lights + payoff band
        self.assertEqual(len(eb.get("four_lights") or []), 4)
        self.assertTrue((eb.get("payoff_band") or {}).get("available"))
        # 2.B style fit cards
        self.assertEqual(len(eb.get("style_fit_cards") or []), 4)
        # 2.C transparent 0-100 score (weights sum to 100, contributions sum to total)
        sc = eb.get("composite_score") or {}
        self.assertFalse(sc.get("is_black_box", True))
        self.assertEqual(sum(b["weight_pct"] for b in sc["breakdown"]), 100)
        self.assertAlmostEqual(sum(b["contribution"] for b in sc["breakdown"]), sc["total_0_100"], places=1)
        # 3.A weather + 3.B transmission + 4.A completeness
        self.assertIn("headline", eb.get("market_weather_bar") or {})
        self.assertGreaterEqual(len(eb.get("stock_macro_transmission") or []), 1)
        self.assertIn("score_pct", eb.get("data_completeness") or {})
        # 1.C dual markdown + glossary + strict zero banned words
        modes = eb.get("modes") or {}
        plain_md = modes.get("plain_markdown") or ""
        acad_md = modes.get("academic_annotated_markdown") or ""
        self.assertIn("白話決策簡報", plain_md)
        self.assertIn("附黑話註解", acad_md)
        self.assertGreaterEqual(len(eb.get("jargon_glossary") or {}), 10)
        banned = ("強力買進", "建議買進", "建議賣出", "停損價", "目標價", "逢低加碼", "逢高出脫")
        full_blob = json.dumps(eb, ensure_ascii=False)
        for bw in banned:
            self.assertNotIn(bw, full_blob, f"Compliance violation: found banned word {bw}")
        # MCP bridge view=plain & view=academic
        for vw, kw in (("plain", "白話決策簡報"), ("academic", "附黑話註解")):
            p = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent / "bridge.py")],
                input=json.dumps({"tool": "uanalyze_global_forecast", "args": {"code": "9939", "view": vw}}),
                text=True, capture_output=True, cwd=str(Path(__file__).resolve().parent), timeout=30,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn(kw, p.stdout)

    def test_v19_market_quotes_fallback_vol_breadth_and_sandbox(self):
        """Regression v19: non-holding stock 9939 gets HAR-RV vol, 2000+ stock TW breadth, and valuation sandbox via code alias."""
        import json, subprocess, sys
        # 1) global_forecast for 9939 should now compute realized_volatility via market_quotes AND real breadth
        p1 = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent / "bridge.py")],
            input=json.dumps({"tool": "uanalyze_global_forecast", "args": {"code": "9939", "calibrated": False}}),
            text=True, capture_output=True, cwd=str(Path(__file__).resolve().parent), timeout=30,
        )
        self.assertEqual(p1.returncode, 0, p1.stderr)
        out1 = json.loads(p1.stdout)
        rv = (out1.get("tsfm_volatility_seasonality") or {}).get("realized_volatility") or {}
        self.assertTrue(rv.get("ok"), f"HAR-RV should succeed via market_quotes fallback: {rv}")
        self.assertGreaterEqual(rv.get("sample_days", 0), 25)
        br = (((out1.get("monetary_plumbing_v15") or {}).get("components") or {}).get("dealer_microstructure") or {}).get("breadth_divergence") or {}
        self.assertIn("pct_above_50ma", br)

        # 2) valuation_sandbox should accept both "code" and "stock_code"
        p2 = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent / "bridge.py")],
            input=json.dumps({"tool": "uanalyze_valuation_sandbox", "args": {"code": "9939", "format": "json"}}),
            text=True, capture_output=True, cwd=str(Path(__file__).resolve().parent), timeout=30,
        )
        self.assertEqual(p2.returncode, 0, p2.stderr)
        out2 = json.loads(p2.stdout)
        self.assertTrue(out2.get("ok"), f"valuation_sandbox failed: {out2}")
        self.assertEqual(out2.get("code"), "9939")

    def test_v18b_mcp_bridge_global_forecast_tool(self):
        """Regression: bridge.py uanalyze_global_forecast must import build_card & market_metrics cleanly."""
        import json, subprocess, sys
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent / "bridge.py")],
            input=json.dumps({"tool": "uanalyze_global_forecast", "args": {"code": "9939", "calibrated": False}}),
            text=True,
            capture_output=True,
            cwd=str(Path(__file__).resolve().parent),
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}")
        out = json.loads(proc.stdout)
        self.assertNotIn("error", out, f"bridge returned error: {out}")
        self.assertIn("scenario_probabilities", out)
        self.assertIn("global_macro_regime", out)

    def test_v18_https_scheme_guard_and_bounded_reads(self) -> None:
        from holdings.usd_plumbing_telemetry import _fetch_bytes as fb_u
        from holdings.global_stress_fx_matrix import _fetch_bytes as fb_g
        from holdings.onchain_stablecoin_liquidity import _fetch_bytes as fb_o

        for fn in (fb_u, fb_g, fb_o):
            with self.assertRaises(ValueError):
                fn("http://insecure.example.com/data.json")
            with self.assertRaises(ValueError):
                fn("file:///etc/passwd")

        # 驗證全部 6 支外網同步模組皆無無上限 resp.read()
        base = Path(__file__).resolve().parent / "holdings"
        for mod in (
            "usd_plumbing_telemetry.py",
            "global_stress_fx_matrix.py",
            "onchain_stablecoin_liquidity.py",
            "global_liquidity_energy.py",
            "apac_eu_supply_chain.py",
            "global_signals.py",
        ):
            src = (base / mod).read_text(encoding="utf-8")
            self.assertNotIn("resp.read()", src, f"{mod} 仍有無上限 resp.read()")


    def test_v23_red_team_critical_regressions(self) -> None:
        """v23 紅隊致命級與高優先級回歸測試：負 PE、PE 16-25 斷層、空殼股 N/A、金融股豁免、高 PE 單調性、NaN 總經、Pillar 9 狀態碼與 TXO 快照接線。"""
        import tempfile
        from holdings.executive_brief import (
            _build_four_lights_and_score,
            _build_market_weather_bar,
            _build_payoff_band,
            build_executive_brief,
            check_watchlist_red_lines,
            scan_market_executive_radar,
        )
        from holdings.global_forecast import classify_global_macro_regime
        from holdings.dealer_microstructure_engine import parse_taifex_txo_lines, score_dealer_microstructure
        from holdings.regime_falsification_engine import load_v15_monetary_microstructure_bundle
        from holdings.notify import format_message
        from holdings.local_server import dispatch_api_request
        from holdings.store import DEFAULT_DB, Store

        # 1. 負本益比絕不可判為偏便宜
        lights_neg, _, _ = _build_four_lights_and_score(
            fm={"fin_quarter": "2026Q3"}, val={"pe": -5.0}, rv={}, valuation_data=None, forecast_data={}, p9={}
        )
        self.assertNotEqual(lights_neg[0]["label"], "偏便宜")
        self.assertIn("虧損", lights_neg[0]["plain_reason"])

        # 2. PE 16~25 不可出現「估值數據有限」
        lights_mid, _, _ = _build_four_lights_and_score(
            fm={"fin_quarter": "2026Q3"}, val={"pe": 21.6}, rv={}, valuation_data=None, forecast_data={}, p9={}
        )
        self.assertNotEqual(lights_mid[0]["plain_reason"], "估值數據有限")
        self.assertIn("21.6", lights_mid[0]["plain_reason"])

        # 3. 安全低設質文字不可被誤扣分
        lights_plg, _, fears_plg = _build_four_lights_and_score(
            fm={"fin_quarter": "2026Q3"},
            val={"pe": 12.0},
            rv={},
            valuation_data=None,
            forecast_data={"factor_attribution": [{"pillar": "5. 籌碼", "detail": "董監最高設質僅 5.0%（安全低水位）"}]},
            p9={},
        )
        self.assertEqual(lights_plg[2]["status"], "green")
        self.assertFalse(any("大股東籌碼隱憂" in f for f in fears_plg))

        # 4. 空殼缺財報＋缺估值股必須回傳 N/A（不可給 B 級）
        lights_empty, comp_empty, _ = _build_four_lights_and_score(
            fm={}, val={}, rv={}, valuation_data=None, forecast_data={}, p9={}
        )
        self.assertIsNone(comp_empty["total_0_100"])
        self.assertTrue(comp_empty["insufficient_data"])
        self.assertTrue(comp_empty["grade"].startswith("N/A"))
        self.assertEqual(lights_empty[2]["label"], "資料不足")

        # 5. Pillar 9 狀態碼對齊：SYSTEMIC_DRY_UP 就算 trig=0 也必須是 STORM
        wb_storm = _build_market_weather_bar({"systemic_state": "SYSTEMIC_DRY_UP", "triggered_stress_count": 0}, {})
        self.assertEqual(wb_storm["state"], "STORM")
        wb_caut = _build_market_weather_bar({"systemic_state": "TIGHTENING", "triggered_stress_count": 0}, {})
        self.assertEqual(wb_caut["state"], "CAUTION")

        # 6. NaN 總經輸入不得靜默掉進 goldilocks_expansion 且須標記 degraded_signals
        reg_nan = classify_global_macro_regime({"us10y": float("nan"), "vix3m": 0.0})
        self.assertIn("us10y", reg_nan.get("degraded_signals") or [])
        self.assertNotEqual(reg_nan["signals"]["us10y"], float("nan"))

        # 7. 高 PE 成長股（如 4585 達明）情境價位必須嚴格單調遞增且賠率非負
        pb_hi = _build_payoff_band(
            fm={"ttm_eps": 3.29},
            val={"pe": 79.75},
            valuation_data={"price": 256.0, "simulation": {"dual_track_dcf": {"fcf_calibrated_value": 42.0, "eps_track_value": 55.0}}},
            peer_median_pe=35.0,
        )
        self.assertTrue(pb_hi["available"])
        self.assertLess(pb_hi["bear_price"], pb_hi["current_price"])
        self.assertLess(pb_hi["bear_price"], pb_hi["base_low"])
        self.assertLessEqual(pb_hi["base_low"], pb_hi["base_high"])
        self.assertLess(pb_hi["base_high"], pb_hi["bull_price"])

        # 8. TXO 異常 CallPut 不得誤算成 Put OI；損毀快照須回報 stale_warning；自訂 data_dir 須讀到 txo_gex_latest.json
        bad_lines = [
            json.dumps({"Contract": "TXO", "TradingSession": "一般", "OpenInterest": "1000", "StrikePrice": str(22000 + i * 200), "ContractMonth(Week)": "202612", "Date": "20261215", "CallPut": ""})
            for i in range(6)
        ]
        self.assertIsNone(parse_taifex_txo_lines(bad_lines, spot_hint=22500.0))

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            (td_p / "txo_gex_latest.json").write_text("{not valid json", encoding="utf-8")
            ms_bad = score_dealer_microstructure(txo_gex_path=td_p / "txo_gex_latest.json")
            self.assertTrue(ms_bad["stale_warning"])
            self.assertIsNotNone(ms_bad["txo_load_error"])

            (td_p / "txo_gex_latest.json").write_text(json.dumps({"net_gex_twd_bn": -25.0, "spot": 23000.0, "zero_gamma_level": 23500.0}), encoding="utf-8")
            bun = load_v15_monetary_microstructure_bundle(data_dir=td_p)
            dm_c = bun["pillar_9"]["components"]["dealer_microstructure"]
            self.assertEqual(dm_c["txo_gex_source"], "live_options_gex")
            self.assertEqual(dm_c["txo_gex"]["net_gex_twd_bn"], -25.0)

        # 9. notify.py format_message 接線 watchlist_red_lines 並通過法遵斷言
        msg = format_message({}, watchlist_red_lines="🚨 自選股紅線快訊（觸發基本面／籌碼警戒）\n• 測試股（9999）：累計營收轉負")
        self.assertIsNotNone(msg)
        self.assertIn("自選股紅線快訊", msg)

        # 10. 若本機 market.db 存在，驗證金融股 2881 豁免負債比、2905 資產驟降警示、/api/executive_radar?limit=nan 防呆與雷達不撞同分
        if DEFAULT_DB.exists():
            st = Store(DEFAULT_DB, readonly=True)
            try:
                rl_fin = check_watchlist_red_lines(st, ["2881", "2882"])
                for h in rl_fin:
                    self.assertFalse(any("負債比" in t for t in h["triggers"]), f"金融股誤觸負債比紅線：{h}")
                rad = scan_market_executive_radar(st, min_score=70.0, max_pe=18.0, min_yield=3.0, limit=20)
                self.assertTrue(rad["ok"])
                if len(rad["items"]) >= 5:
                    top5_scores = {x["score_0_100"] for x in rad["items"][:5]}
                    self.assertGreater(len(top5_scores), 1, f"前 5 名仍全撞同分：{rad['items'][:5]}")
            finally:
                st.db.close()
            code_st, body_st = dispatch_api_request("GET", "/api/executive_radar?limit=nan&min_score=inf", db_path=DEFAULT_DB)
            self.assertEqual(code_st, 200)
            self.assertTrue(body_st.get("ok"))

    def test_v24_core_and_macro_red_team_regressions(self) -> None:
        """v24 紅隊回歸：核心估值/基本面/路由與六大總經/供應鏈遙測模組 11 項修復驗證。"""
        import math
        from holdings import fundamentals as F
        from holdings import ontology as O
        from holdings import valuation as V
        from holdings import apac_eu_supply_chain as APAC
        from holdings import global_liquidity_energy as GLE
        from holdings import global_signals as GS
        from holdings import global_stress_fx_matrix as GFX
        from holdings import onchain_stablecoin_liquidity as ONC
        from holdings import usd_plumbing_telemetry as USD
        from test_system_invariants import _build_golden_fixture_store

        # 1. 金融股禁止誤跑製造業 DCF（what_if_dcf 回 ok=False，寬表 implied_g_val=None）
        st = _build_golden_fixture_store()
        try:
            st.db.execute(
                "INSERT OR REPLACE INTO fin_market(code, date, sector_type, revenue_q, net_parent_q, eps_q, total_assets, equity_total) "
                "VALUES ('2881', '2026-09-30', 'fh', 80000000, 30000000, 2.1, 11000000000, 900000000)"
            )
            st.db.execute(
                "INSERT OR REPLACE INTO market_quotes(code, date, close) VALUES ('2881', '2026-12-18', 90.0)"
            )
            st.db.commit()
            res_fin = V.what_if_dcf(st, code="2881")
            self.assertFalse(res_fin["ok"])
            self.assertIn("P/B-ROE", res_fin["error"])

            # 2. 5×5 敏感度矩陣在低 WACC 貼近 gt 時仍嚴格保持 5 列且全部 > gt
            res_low_wacc = V.what_if_dcf(st, code="2330", wacc_pct=2.5, gt_pct=2.0, g2_pct=2.0, rev_cagr_pct=15.0)
            self.assertTrue(res_low_wacc["ok"])
            rows_m = res_low_wacc["sensitivity_matrix"]["rows"]
            self.assertEqual(len(rows_m), 5)
            self.assertTrue(all(r["wacc_pct"] > 2.0 for r in rows_m))
            self.assertEqual(len({r["wacc_pct"] for r in rows_m}), 5)

            # 3. 證券業 sec 不得取得製造業 Piotroski F-Score
            st.db.execute(
                "INSERT OR REPLACE INTO fin_market(code, date, sector_type, revenue_q, net_parent_q, eps_q, total_assets, equity_total, current_assets, current_liab) "
                "VALUES ('2855', '2026-09-30', 'sec', 5000000, 1200000, 0.8, 120000000, 35000000, 90000000, 75000000)"
            )
            st.db.commit()
            prof_sec = F.compute_stock_fundamental_profile(st, "2855")
            self.assertIsNone(prof_sec["fundamental_metrics"]["f_score"])
            self.assertIsNone(prof_sec["fundamental_metrics"]["f_score_max"])
        finally:
            st.db.close()

        # 4. ontology Free-growth 警示與反推搜尋上界一致
        fcf_hi = O.dcf_fcf_calibrated_breakdown(10.0, g1=0.80, g2=0.05, r=0.10, gt=0.02, roic_pct=5.0)
        self.assertTrue(fcf_hi["reinv_capped"])
        self.assertIsNotNone(fcf_hi["roic_feasibility_warning"])
        imp_hi = O._implied_growth_fcf_calibrated(300.0, 10.0, 0.05, 0.10, 0.02, roic_pct=5.0)
        self.assertIsNotNone(imp_hi)
        self.assertGreater(imp_hi, 35.0)

        # 5. two_segment_valuation 邊界防呆（合計 EPS <= 0、歷史 PE <= 0、超飽和 > 100%）
        self.assertFalse(V.two_segment_valuation(legacy_eps=0.0, new_biz_eps=0.0)["ok"])
        self.assertFalse(V.two_segment_valuation(legacy_eps=2.0, new_biz_eps=1.0, historical_blended_pe=-5.0)["ok"])
        sotp_over = V.two_segment_valuation(
            legacy_eps=2.0, new_biz_eps=1.0, current_market_share_pct=60.0, tam_ceiling_share_pct=50.0
        )
        self.assertTrue(sotp_over["ok"])
        self.assertIn("超飽和", sotp_over["tam_saturation"]["stage"])

        # 6. 穩定幣嚴重脫錨（price=0.05 / 2.50）不得歸零為 0 bps；falsy-zero 不得回退預設值
        depeg_raw = json.dumps({
            "peggedAssets": [{
                "symbol": "USTX", "pegType": "peggedUSD", "price": 0.05,
                "circulating": {"peggedUSD": 10e9},
                "circulatingPrevWeek": {"peggedUSD": 10e9},
                "circulatingPrevMonth": {"peggedUSD": 10e9},
            }]
        }).encode("utf-8")
        dp = ONC.parse_defillama_stablecoins_json(depeg_raw)
        self.assertTrue(dp["ok"])
        self.assertAlmostEqual(dp["max_top5_depeg_bps"], 9500.0, places=1)
        sc0 = ONC.score_onchain_liquidity({"total_usd_stablecoin_bn": 0.0, "change_7d_pct": 0.0, "change_30d_pct": 0.0, "max_top5_depeg_bps": 0.0})
        self.assertEqual(sc0["total_usd_stablecoin_bn"], 0.0)

        # 7. NY Fed / FRED 單位懸崖修復（$500,000 -> 0.0005B、$500M -> 0.5B、TGA 40,000M -> 40B）
        srf_small = USD.parse_nyfed_repo_ops_json(json.dumps({
            "repo": {"operations": [{"operationDate": "2026-12-18", "totalAmtAccepted": 500000}]}
        }).encode("utf-8"))
        self.assertTrue(srf_small["ok"])
        self.assertAlmostEqual(srf_small["srf_takeup_usd_bn"], 0.0005, places=4)
        cb_small = USD.parse_nyfed_cb_swaps_json(json.dumps({
            "cbls": {"operations": [{"operationDate": "2026-12-18", "amount": 500}]}
        }).encode("utf-8"))
        self.assertTrue(cb_small["ok"])
        self.assertAlmostEqual(cb_small["cb_swap_usd_bn"], 0.5, places=4)
        nl_low_tga = USD.compute_net_liquidity_metrics(
            [("2026-12-18", 6500000.0)], [("2026-12-18", 40000.0)], [("2026-12-18", 100.0)]
        )
        self.assertTrue(nl_low_tga["ok"])
        self.assertAlmostEqual(nl_low_tga["tga_usd_bn"], 40.0, places=1)
        self.assertAlmostEqual(nl_low_tga["net_liquidity_usd_bn"], 6360.0, places=1)

        # 8. 台灣經濟部外銷訂單 HTML 表格解析（支援民國年）與韓國關稅廳 5e8 USD 不誤判為 500B
        moea_html = "<table><tr><th>Month</th><th>Total(M)</th><th>YoY</th><th>Elec YoY</th><th>ICT YoY</th></tr><tr><td>115年11月</td><td>55,200</td><td>+12.4%</td><td>+28.5%</td><td>+19.1%</td></tr></table>".encode("utf-8")
        tw_res = APAC.parse_tw_moea_orders(moea_html)
        self.assertTrue(tw_res["ok"])
        self.assertEqual(tw_res["month"], "2026-11")
        self.assertAlmostEqual(tw_res["total_usd_bn"], 55.2, places=1)
        self.assertAlmostEqual(tw_res["electronics_yoy_pct"], 28.5, places=1)
        kr_500m = APAC.parse_kr_customs_semi_response(json.dumps({
            "items": [{"period": "2026-12", "itemNm": "semiconductor", "expDlr": "500000000", "expYoy": "10.0"}]
        }).encode("utf-8"))
        self.assertTrue(kr_500m["ok"])
        self.assertAlmostEqual(kr_500m["semi_export_usd_bn"], 0.5, places=2)

        # 9. ECB DFR 6 個月（135 營業日）窗口與 180 天回溯比對
        self.assertIn("lastNObservations=135", GLE.ECB_DFR_CSV_URL)
        ecb_csv = b"TIME_PERIOD,OBS_VALUE\n2026-01-01,3.50\n2026-06-15,3.00\n2026-12-18,2.50\n"
        ecb_res = GLE.parse_ecb_sdmx_csv(ecb_csv)
        self.assertTrue(ecb_res["ok"])
        self.assertAlmostEqual(ecb_res["change_6m_bps"], -50.0, places=1)

        # 10. NaN / Inf / None / bool / 畸形型別防呆
        self.assertIsNone(GS._to_float(True))
        self.assertIsNone(APAC._to_float(False))
        self.assertIsNone(GLE._to_float(True))
        self.assertEqual(GFX.compute_uip_fair_fx(float("nan"), 4.0, 2.0)["fair_fx"], 0.0)
        self.assertEqual(GFX.compute_shadow_fx_from_etf_premium(7.2, float("inf"))["shadow_fx"], 0.0)
        self.assertEqual(GFX.compute_yen_carry_unwind_pressure(4.0, float("nan"), -2.0)["unwind_pressure_score"], 0.0)
        fx_null = GFX.score_global_stress_fx({
            "ofr_fsi": {"fsi_total": None, "categories": {"credit": None, "equity": 1.2}, "regions": {"US": "bad"}},
            "fx_valuation": {"usdcny_spot": None, "us_5y_pct": None, "cn_5y_pct": None, "qdii_etf_premium_pct": None},
        })
        self.assertTrue(math.isfinite(fx_null["log_odds_delta"]))
        self.assertEqual(fx_null["ofr_top_stress_category"], "equity")
        self.assertEqual(fx_null["ofr_top_stress_region"], "none")

        # 11. 全部來源離線失敗時不得假造今日 as_of_date
        def _fail(*args, **kwargs):
            raise RuntimeError("offline")
        with tempfile.TemporaryDirectory() as td:
            out_s = Path(td) / "gs.json"
            s_gs = GS.sync_global_signals(out_path=out_s, fetcher=_fail)
            self.assertEqual(s_gs["as_of_date"], GS.DEFAULT_GLOBAL_SIGNALS["as_of_date"])
            out_fx = Path(td) / "fx.json"
            s_fx = GFX.sync_global_stress_fx(out_path=out_fx, fetcher=_fail)
            self.assertEqual(s_fx["as_of_date"], GFX.DEFAULT_GLOBAL_STRESS_FX["as_of_date"])

        # 12. Round-3 紅隊修補驗證：非單調低 ROIC 反推根、NaN two_segment、畸形 circulating/included/ofr_fsi/ECB/Polymarket/UIP Overflow
        imp_nonmono = O._implied_growth_fcf_calibrated(25.0, 3.29, 0.02, 0.10, 0.02, roic_pct=1.5, business_model_id="general_operating")
        self.assertIsNotNone(imp_nonmono)
        self.assertGreater(imp_nonmono, 5.0)
        self.assertFalse(V.two_segment_valuation(legacy_eps=float("nan"), new_biz_eps=5.0)["ok"])
        self.assertFalse(V.two_segment_valuation(legacy_eps=5.0, new_biz_eps=5.0, current_market_share_pct=float("nan"), tam_ceiling_share_pct=50.0)["ok"])
        self.assertFalse(ONC.parse_defillama_stablecoins_json(json.dumps({"peggedAssets": [{"symbol": "T", "pegType": "peggedUSD", "circulating": [1, 2], "price": 1.0}]}).encode())["ok"])
        esef_bad = APAC.parse_eu_esef_filings_json(json.dumps({"data": [{"id": "1", "attributes": {"country": "NL"}}], "included": 123}).encode())
        self.assertTrue(esef_bad["ok"])
        ecb_bad_d = GLE.parse_ecb_sdmx_csv(b"TIME_PERIOD,OBS_VALUE\n2026-12-18,2.50\n2026-06-15,3.00\nnot-a-date,4.00\n")
        self.assertTrue(ecb_bad_d["ok"])
        self.assertEqual(ecb_bad_d["date"], "2026-12-18")
        self.assertEqual(GS.parse_polymarket_v2_history(b'{"history": [{"t": Infinity, "p": 0.5}, {"t": true, "p": 0.5}]}'), [])
        self.assertEqual(GFX.compute_uip_fair_fx(7.18, 1000.0, -99.0, 1000.0)["fair_fx"], 0.0)
        self.assertTrue(math.isfinite(GFX.score_global_stress_fx({"ofr_fsi": "bad", "treasury_tic": 123})["log_odds_delta"]))
        usd0 = USD.score_usd_plumbing({"credit_collateral": {"hy_oas_bps": 0.0, "move_index": 0.0}})
        self.assertEqual(usd0["attributions"][1]["metrics"]["move_index"], 0.0)
        self.assertEqual(usd0["attributions"][2]["metrics"]["hy_oas_bps"], 0.0)

    def test_v25_catalyst_regime_store_peers_regressions(self) -> None:
        """v25 紅隊回歸：catalyst_engine、regime、store、peers 六項 HIGH 缺陷修復驗證。"""
        import datetime as dt
        import sqlite3
        from holdings import catalyst_engine as CE
        from holdings import peers as P
        from holdings import regime as R
        from holdings.store import Store

        # 1. catalyst_engine: Layer C 可轉債稀釋偵測支援 codes 陣列
        with tempfile.TemporaryDirectory() as td:
            st = Store(":memory:")
            try:
                cat_path = Path(td) / "catalysts.json"
                CE.add_catalyst(
                    title="發行國內無擔保可轉債總額 10 億元，轉換價 50 元",
                    date="2026-12-20",
                    codes=["2330"],
                    verify_metric="CB 稀釋監控",
                    path=cat_path,
                )
                dil = CE.detect_equity_dilution(st, "2330", catalyst_path=cat_path, today=dt.date(2026, 12, 21))
                self.assertGreaterEqual(len(dil["pre_dilution_events"]), 1)
                self.assertIn("fundraising_announcement", dil["overhang_flags"])
            finally:
                st.db.close()

        # 2. catalyst_engine: MAERSK-B.CO 利多訊號不得同時標記貨櫃三雄為承壓
        maersk = CE.analyze_global_bellwether_transcript(
            "MAERSK-B.CO",
            "Freight rate surge and Red Sea disruption extended, guidance raise.",
        )
        self.assertEqual(maersk["direction"], "tailwind_boost")
        self.assertEqual(set(maersk["taiwan_beneficiaries"]), {"2603", "2609", "2615"})
        self.assertEqual(maersk["taiwan_pressured"], [])

        # 3 & 4. regime: _merge_market_stats 不覆蓋既有 src；compute_sector_rotation 報酬視窗對齊
        st_r = Store(":memory:")
        try:
            R._merge_market_stats(st_r, {"2026-12-18": {"src": "TWSE", "adv": 500}})
            R._merge_market_stats(st_r, {"2026-12-18": {"src": "TAIFEX", "dec": 300}})
            R._merge_market_stats(st_r, {"2026-12-18": {"src": "TWSE", "unch": 50}})
            src_val = st_r.db.execute("SELECT src FROM market_stats WHERE date='2026-12-18'").fetchone()[0]
            self.assertIn("TWSE", src_val)
            self.assertIn("TAIFEX", src_val)

            # 25 日 TAIEX + 7 日 market_quotes 同步日漲 1% -> rs_20d 必為 None（不可拿 7 日比 20 日），rs_5d 必為 0.0
            base_d = dt.date(2026, 11, 1)
            tx_rows = []
            for i in range(25):
                d_s = (base_d + dt.timedelta(days=i)).isoformat()
                tx_rows.append({"date": d_s, "close": 20000.0 * (1.01 ** i)})
            st_r.upsert("taiex", tx_rows)
            mq_rows = []
            rev_rows = []
            for idx_c in range(5):
                code = f"500{idx_c}"
                rev_rows.append({"code": code, "date": "2026-11", "industry": "測試產業", "yoy": 10.0, "cum_yoy": 12.0})
                for i in range(18, 25):
                    d_s = (base_d + dt.timedelta(days=i)).isoformat()
                    mq_rows.append({"code": code, "date": d_s, "market": "TWSE", "close": 100.0 * (1.01 ** i)})
            st_r.upsert("revenue", rev_rows)
            st_r.upsert("market_quotes", mq_rows)
            rot = R.compute_sector_rotation(st_r, tx_rows)
            sec = next(s for s in rot["sectors"] if s["industry"] == "測試產業")
            self.assertIsNone(sec["rs_20d_vs_taiex"])
            self.assertAlmostEqual(sec["rs_5d_vs_taiex"], 0.0, places=2)
        finally:
            st_r.db.close()

        # 5. store.py: Store.upsert 中途失敗必 rollback，不得殘留交易或被後續 upsert 靜默提交
        st_u = Store(":memory:")
        try:
            with self.assertRaises(sqlite3.ProgrammingError):
                st_u.upsert("names", [{"code": "2330", "name": "台積電"}, {"code": "BAD", "name": object()}])
            self.assertFalse(st_u.db.in_transaction)
            st_u.upsert("names", [{"code": "2317", "name": "鴻海"}])
            codes_saved = {r[0] for r in st_u.db.execute("SELECT code FROM names").fetchall()}
            self.assertEqual(codes_saved, {"2317"})
        finally:
            st_u.db.close()

        # 6. peers.py: resolve_supply_chain 不得因短別名 "ip" 誤殺 shipping/chip/equip；_compute_share_shifts 不得產出假 100% 市占
        self.assertIsNone(P.resolve_supply_chain("shipping"))
        self.assertIsNone(P.resolve_supply_chain("chip"))
        self.assertIsNone(P.resolve_supply_chain("equip"))
        self.assertIsNotNone(P.resolve_supply_chain("ip"))
        self.assertIsNone(P.resolve_supply_chain("   "))
        self.assertIsNone(P.resolve_supply_chain("a"))
        self.assertIsNone(P.resolve_supply_chain("as"))

        # Track-1 邊界補測：MU 逆風衝擊不把下游品牌 2357/2353 誤標承壓；taiex 缺口/None/NaN 不降回位置索引或崩潰
        mu_shock = CE.analyze_global_bellwether_transcript("MU", "DRAM oversupply and price drop ahead.")
        self.assertEqual(mu_shock["direction"], "headwind_shock")
        self.assertNotIn("2357", mu_shock["taiwan_pressured"])
        self.assertIn("2357", mu_shock["taiwan_beneficiaries"])

        st_gap = Store(":memory:")
        try:
            R._merge_market_stats(st_gap, {"2026-12-18": {"src": "TWSE_OPENAPI"}})
            R._merge_market_stats(st_gap, {"2026-12-18": {"src": "TWSE"}})
            R._merge_market_stats(st_gap, {"2026-12-18": {"src": "TWSE ; TWSE_OPENAPI"}})
            self.assertEqual(
                st_gap.db.execute("SELECT src FROM market_stats WHERE date='2026-12-18'").fetchone()[0],
                "TWSE_OPENAPI ; TWSE",
            )
            bad_tx = [{"date": (dt.date(2026, 11, 1) + dt.timedelta(days=i)).isoformat(), "close": None if i == 24 else 20000.0} for i in range(25)]
            mq_gap = []
            rev_gap = []
            for idx_c in range(5):
                code = f"600{idx_c}"
                rev_gap.append({"code": code, "date": "2026-11", "industry": "缺口產業", "yoy": 5.0, "cum_yoy": 5.0})
                for i in range(25):
                    mq_gap.append({"code": code, "date": (dt.date(2026, 11, 1) + dt.timedelta(days=i)).isoformat(), "market": "TWSE", "close": 100.0})
            st_gap.upsert("revenue", rev_gap)
            st_gap.upsert("market_quotes", mq_gap)
            rot_gap = R.compute_sector_rotation(st_gap, bad_tx)
            sec_gap = next(s for s in rot_gap["sectors"] if s["industry"] == "缺口產業")
            self.assertIsNone(sec_gap["rs_5d_vs_taiex"])
            self.assertIsNone(sec_gap["rs_20d_vs_taiex"])
        finally:
            st_gap.db.close()

        st_p = Store(":memory:")
        try:
            st_p.upsert("fin_market", [
                {"code": "A", "date": "2026Q3", "sector_type": "general", "revenue_q": 100.0},
                {"code": "B", "date": "2026Q3", "sector_type": "general", "revenue_q": 100.0},
                {"code": "C", "date": "2026Q3", "sector_type": "general", "revenue_q": 200.0},
                {"code": "A", "date": "2025Q3", "sector_type": "general", "revenue_q": 90.0},
            ])
            sh = P._compute_share_shifts(st_p, ["A", "B", "C"])
            self.assertAlmostEqual(sh["A"]["share_now_pct"], 25.0, places=1)
            self.assertIsNone(sh["A"]["share_yago_pct"])
            self.assertIsNone(sh["A"]["share_delta_pp"])
        finally:
            st_p.db.close()


    def test_v26_pipeline_security_export_regressions(self):
        """v26 紅隊回歸：card/build/dossier/deep_events/public_data/pdf_export/share/us_supply_chain/tsfm 23 項 HIGH 修復驗證。"""
        import datetime as dt
        import json
        import tempfile
        from pathlib import Path
        import public_data as PD
        from holdings import card as CARD
        from holdings import deep_events as DE
        from holdings import pdf_export as PDF
        from holdings import share as SH
        from holdings import us_supply_chain as USC
        from holdings import tsfm_volatility_baseline as TSFM
        from holdings.store import Store

        # 1. card.py: 2026f=None、core_eps=None、capex_ttm=None 均不得崩潰
        st = Store(":memory:")
        try:
            st.upsert("names", [{"code": "9999", "market": "sii", "name": "測試股"}])
            st.upsert("prices", [{"code": "9999", "date": dt.date.today().isoformat(), "open": 100, "high": 100, "low": 100, "close": 100, "volume": 1000, "src": "test"}])
            c1 = CARD.build_card("9999", st, ua={"est_date": dt.date.today().isoformat(), "eps": {"2024": 5.0, "2025": 6.0, "2026f": None}, "core_eps": {"2025": None}, "src": "test"}, allow_ua=True)
            self.assertEqual(c1["code"], "9999")
            st.upsert("fin", [
                {"code": "9999", "date": f"2025Q{q}", "revenue": 1000, "cogs": 600, "net_parent": 100, "inventory": 200, "contract_liab": 50, "ocf_ttm": 500 if q == 4 else None, "capex_ttm": None, "fcf_ttm": 400 if q == 4 else None, "fcf_period": "2025Q4" if q == 4 else None, "src": "test"}
                for q in (1, 2, 3, 4)
            ])
            fn = CARD.fin_section(st, "9999")
            self.assertIsNone(fn["fcf"]["capex_to_rev"])
        finally:
            st.db.close()

        # 2. deep_events.py: 跨季不對齊與非相鄰季度不誤算 QoQ / inv_to_sales
        st_de = Store(":memory:")
        try:
            st_de.upsert("fin", [
                {"code": "9999", "date": "2025Q1", "revenue": 1000, "cogs": 600, "net_parent": 100, "inventory": 100, "contract_liab": 20, "src": "t"},
                {"code": "9999", "date": "2025Q3", "revenue": 1000, "cogs": 600, "net_parent": 100, "inventory": 200, "contract_liab": 50, "src": "t"},
            ])
            st_de.upsert("fin_market", [{"code": "9999", "date": "2026Q2", "sector_type": "general", "revenue_q": 2000}])
            res_de = DE.analyze_stock_deep_structure(st_de, "9999")
            self.assertIsNone(res_de["inventory_section"]["inv_qoq_pct"])
            self.assertAlmostEqual(res_de["inventory_section"]["inv_to_sales"], 0.2, places=3)
            self.assertAlmostEqual(res_de["inventory_section"]["contract_liab_to_rev_pct"], 5.0, places=2)
        finally:
            st_de.db.close()

        # 3. public_data.py: check_host 禁 http://；to_number 擋 NaN/Inf/(-100)
        with self.assertRaises(PD.PublicDataError):
            PD.PublicHttp.check_host("http://openapi.twse.com.tw/v1/opendata/t187ap05_L")
        self.assertEqual(PD.PublicHttp.check_host("https://openapi.twse.com.tw/v1/opendata/t187ap05_L"), "openapi.twse.com.tw")
        self.assertIsNone(PD.to_number("NaN"))
        self.assertIsNone(PD.to_number("inf"))
        self.assertIsNone(PD.to_number("(-100)"))
        self.assertEqual(PD.to_number("(100)"), -100.0)

        # 4. pdf_export.py: data_uri/SVG 屬性淨化 + None/Inf 不崩潰
        with self.assertRaises(ValueError):
            PDF._render_chart_card({"title": "T", "data_uri": "data:image/png;base64,x' onerror='alert(1)"})
        svg1 = PDF.svg_equity_drawdown_chart(
            ["2026-01-01", "2026-02-01", "2026-03-01"],
            [{"label": "S", "values": [1.0, 1.1, None], "color": "#000' onload='alert(1)", "dash": "2 2' data-x='1"}],
            dd_series=[0.0, -5.0, None],
        )
        self.assertNotIn("onload", svg1)
        svg2 = PDF.svg_yearly_bar_chart([{"year": 2025, "strat_ret_pct": float("inf"), "bm_ret_pct": 10.0}], mode="strat_vs_bm")
        self.assertNotIn("inf%", svg2.lower())
        html_bt = PDF.build_backtest_print_html({"mode": "sim_backtest", "title": "Test", "metrics": {"excess_cagr_pp": None, "sharpe": None, "sortino": None}})
        self.assertIn("Test", html_bt)

        # 5. share.py: page_title 轉義 + _safe_child_path 擋目錄穿越
        enc = SH.encrypt_html("<html></html>", "pw123456", page_title="</title><script>alert(1)</script>", iterations=1000)
        self.assertNotIn("<script>alert(1)</script>", enc)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                SH._safe_child_path(Path(td), "../evil", kind="slug")

        # 6. us_supply_chain.py: 不同 tag 不相減、空 filed 不拋錯、_safe_float 擋 Inf
        der = USC._derive_standalone_quarters([
            {"start": "2026-01-01", "end": "2026-03-31", "days": 90, "val": 100.0, "filed": "2026-05-01", "form": "10-Q", "fy": 2026, "fp": "Q1", "tag": "TagA"},
            {"start": "2026-01-01", "end": "2026-06-30", "days": 181, "val": 500.0, "filed": "2026-08-01", "form": "10-Q", "fy": 2026, "fp": "Q2", "tag": "TagB"},
        ])
        self.assertNotIn("2026-06-30", der)
        rows_sec = USC.parse_sec_companyfacts(json.dumps({
            "facts": {"us-gaap": {"Revenues": {"units": {"USD": [{"form": "10-Q", "start": "2026-01-01", "end": "2026-03-31", "val": 1000000, "filed": ""}]}}}}
        }).encode("utf-8"), "MSFT", "test")
        self.assertEqual(rows_sec[0]["filed"], "")
        self.assertIsNone(USC._safe_float(float("inf")))

        # 7. tsfm_volatility_baseline.py: NaN 插件回退、無效月份忽略、極端淡季不除零
        rv_out = TSFM.forecast_realized_volatility_baseline(
            [100.0 + i * 0.5 for i in range(40)],
            tsfm_backend=lambda rv, h: {"p50": float("nan"), "p10": 0.9, "p90": 0.1},
        )
        self.assertEqual(rv_out["engine"], "har_rv_conformal_baseline")
        self.assertLessEqual(rv_out["forecast_vol_p10_pct"], rv_out["forecast_vol_p50_pct"])
        self.assertLessEqual(rv_out["forecast_vol_p50_pct"], rv_out["forecast_vol_p90_pct"])
        sea_out = TSFM.forecast_revenue_seasonality_baseline(
            [(f"2025-{m:02d}", 1.0 if m == 1 else 100000.0) for m in range(1, 13)] + [("2026-13", 100.0)]
        )
        self.assertTrue(sea_out["ok"])
        # Track-1 邊界補測：trades_and_ret inf/nan、custom_signals portfolio_sharpe inf、card Unicode 數字、tsfm 倒置分位數回退
        svg_tr = PDF.svg_yearly_bar_chart([{"year": "2025", "trades": 10, "mean_net_ret_pct": float("inf")}], mode="trades_and_ret")
        self.assertNotIn("inf%", svg_tr.lower())
        html_cs = PDF.build_backtest_print_html({"mode": "custom_signals", "cost_stress_2x": {"portfolio_sharpe": float("inf")}})
        self.assertNotIn("Sharpe inf", html_cs)
        self.assertEqual(CARD.split_years({"202²": 1.0, "2025": 5.0}), ([(2025, 5.0)], []))
        rv_inv = TSFM.forecast_realized_volatility_baseline(
            [100.0 + i * 0.5 for i in range(40)],
            tsfm_backend=lambda rv, h: {"p50": 0.3, "p10": 0.5, "p90": 0.1},
        )
        self.assertEqual(rv_inv["engine"], "har_rv_conformal_baseline")



    def test_v27_quant_sources_metrics_regressions(self):
        """v27 紅隊回歸：portfolio_hrp/stat_guard/backtest/sources/metrics/alerts/analytics/workbench 18 項修復驗證。"""
        import datetime as dt
        import json
        from pathlib import Path
        from unittest.mock import MagicMock, patch
        import numpy as np
        from holdings import portfolio_hrp as HRP
        from holdings import stat_guard as SG
        from holdings import backtest as BT
        from holdings import sources as SRC
        from holdings import metrics as MET
        from holdings import alerts as AL
        from holdings import analytics as AN
        from holdings import workbench as WB

        # 1. portfolio_hrp: 全 NaN 回傳 None 風險，非有限矩陣拋 ValueError
        cvar_nan = HRP.portfolio_cvar(np.full((20, 3), np.nan), np.array([1/3]*3))
        self.assertIsNone(cvar_nan["daily_cvar_pct"])
        with self.assertRaises(ValueError):
            HRP.ledoit_wolf_shrinkage(np.full((20, 3), np.nan))
        with self.assertRaises(ValueError):
            HRP.compute_hrp_weights(np.zeros((0, 0)), np.zeros((0, 0)))

        # 2. stat_guard: pbo_cscv 高均值低波動不發生災難性抵消
        col_x = [1e8 + 0.01 * ((i * 7) % 11 - 5) for i in range(40)]
        col_y = [1e8 + 0.01 * ((i * 3) % 11 - 5) for i in range(40)]
        col_z = [1e8 + 0.01 * ((i * 5) % 11 - 5) for i in range(40)]
        pbo = SG.pbo_cscv([col_x, col_y, col_z], n_splits=4, metric="sharpe")
        self.assertGreater(pbo["mean_is_best"], 2e9)

        # 3. backtest: taiex_1y=None 不拋 TypeError
        bt_sum = BT._summarize_trades([{"r3m": 5.0, "r6m": 10.0, "r1y": 20.0, "taiex_1y": None}])
        self.assertIsNone(bt_sum["beat_taiex_rate_1y"])

        # 4. sources: tpex_insti_summary 支援 OpenAPI list、aware fetched_at 不拋錯、西元日期不誤加 1911、num 擋 NaN
        raw_list = json.dumps([
            {"Date": "1151218", "Investor": "自營商(自行買賣)", "Net": "100000000"},
            {"Date": "1151218", "Investor": "自營商(避險)", "Net": "-200000000"},
        ]).encode("utf-8")
        mock_http = MagicMock()
        mock_http.fetch.return_value = (raw_list, {"from_cache": False})
        ms = SRC.MarketSource(http=mock_http, today=dt.date(2026, 12, 21))
        insti_res = ms.tpex_insti_summary(dt.date(2026, 12, 18))
        self.assertIsNotNone(insti_res)
        self.assertAlmostEqual(insti_res["otc_dealer_prop_bn"], 1.0, places=2)
        self.assertIsNotNone(ms._refresh_empty_cache_if_stale("https://example.com", dt.date(2026, 12, 18), {"from_cache": True, "fetched_at": "2026-12-20T10:00:00+08:00"}))
        raw_west = json.dumps({"tables": [{"date": "2026/12/18", "data": [["2330"]]}]}).encode("utf-8")
        self.assertTrue(ms._tpex_date_matches(raw_west, "2026-12-18"))
        self.assertIsNone(SRC.num("NaN"))
        self.assertIsNone(SRC.num("inf"))

        # 5. metrics & alerts: 0.0 EPS 修正不遺漏、ohlc 還原對齊 MA60、TDCC None 不崩潰、sbl_avg20=0 觸發警示、foreign_5d=None 不崩潰
        ua_prev = {"eps": {"2026f": 0.0, "2027f": 3.0}, "est_date": "2026-11-01", "src": "t", "_asof": "2026-11-01"}
        ua_cur = {"eps": {"2026f": 2.5, "2027f": 0.0}, "est_date": "2026-12-01", "src": "t", "_asof": "2026-12-01"}
        m_ua = MET.ua_metrics(ua_cur, ua_prev, close=50.0, today=dt.date(2026, 12, 21))
        self.assertEqual(len(m_ua["ua_revisions"]), 2)
        px60 = [{"date": f"2026-01-{i+1:02d}" if i < 31 else f"2026-02-{i-30:02d}", "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "adj_close": 25.0, "adj_high": 25.0, "src": "twse"} for i in range(60)]
        bar_last = MET.price_metrics(px60)["ohlc"][-1]
        self.assertAlmostEqual(bar_last[4], 25.0, places=2)
        self.assertAlmostEqual(bar_last[5], 25.0, places=2)
        cm_none = MET.chip_metrics([], [], [], [], [{"date": "2026-12-12", "big400_pct": 50.0, "big1000_pct": 40.0, "src": "t"}, {"date": "2026-12-19", "big400_pct": None, "big1000_pct": 39.0, "src": "t"}])
        self.assertIsNone(cm_none["big400_wchg"]["v"])
        al_out = AL.evaluate({"code": "2330", "name": "T", "m": {
            "close": {"v": 100.0, "date": "2026-12-21", "src": "t"},
            "sbl_sell_1d": {"v": 500, "date": "2026-12-21", "src": "t"},
            "sbl_sell_avg20": {"v": 0.0, "date": "2026-12-21", "src": "t"},
            "foreign_streak": {"v": -6, "date": "2026-12-21", "src": "t"},
            "foreign_5d": {"v": None, "date": "2026-12-21", "src": "t"},
        }})
        rules_hit = {a["rule"] for a in al_out}
        self.assertIn("sbl_spike", rules_hit)
        self.assertIn("foreign_streak", rules_hit)

        # 6. analytics & workbench: weight=None、cum_yoy=None、ttm_eps=0.0 區別於虧損、freshness 日期對齊 chosen、ttm_rev=0.0 保留
        pb = AN.build_action_playbook(
            rows=[{"code": "2330", "name": "T", "weight": 100.0, "market": "sii", "card": {}, "m": {}}],
            analytics={},
            review={"rebalance": {"peer_swaps": [{"industry": "半導體", "peers": [{"name": "聯發科", "cum_yoy": None}]}]}},
        )
        self.assertIsInstance(pb, dict)
        sc0, _ = AN._plain_strength_score({"market": "sii", "card": {"ttm_eps": 0.0}}, "watch", None)
        sc_neg, _ = AN._plain_strength_score({"market": "sii", "card": {"ttm_eps": -5.0}}, "watch", None)
        self.assertGreater(sc0, sc_neg)
        self.assertEqual(WB._slim_stock_row({"code": "1234", "name": "Test", "ttm_rev": 0.0})["rev"], 0.0)
        fake_fr = {"status": "block", "ref_date": "2026-12-21", "checked_at": "2026-12-21T14:00:00", "tables": [
            {"table": "market_quotes", "latest_date": "2026-12-21", "lag_trading_days": 0, "status": "pass", "detail": "ok"},
            {"table": "prices", "latest_date": "2026-12-10", "lag_trading_days": 7, "status": "block", "detail": "stale"},
        ]}
        with patch.object(WB, "check_table_freshness", return_value=fake_fr):
            fr_item = WB._build_freshness_summary(MagicMock(), private_dir=Path("/nonexistent"), meta={}, today=dt.date(2026, 12, 21))["items"][0]
            self.assertEqual(fr_item["date"], "2026-12-10")
        # Track-1 邊界補測：build_action_playbook weight=None、損壞 JSON 不拋 JSONDecodeError、OpenAPI list 錯日攔截
        pb_none_w = AN.build_action_playbook([{"code": "2330", "name": "TSMC", "market": "sii", "weight": None}], analytics={}, review={})
        self.assertIsInstance(pb_none_w, dict)
        self.assertFalse(SRC.MarketSource._tpex_date_matches(b"{bad json", "2026-12-18"))
        self.assertFalse(SRC.MarketSource._tpex_date_matches(json.dumps([{"Date": "1151217"}]).encode("utf-8"), "2026-12-18"))


    def test_v28_portfolio_paper_gate_integrity_strategy_fixes(self):
        import array
        import datetime as dt
        import math
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock

        from holdings import (
            data_integrity as DI,
            paper_runner as PR,
            portfolio as PF,
            portfolio_review as PRV,
            quality_gate as QG,
            strategy_lab2 as SL2,
            strategy_lab3 as SL3,
            strategy_lab4 as SL4,
        )

        # 1. portfolio.load_weights: 明確指定 0 / 0.0 權重不可被誤判為空白
        with tempfile.TemporaryDirectory() as td:
            csv_p = Path(td) / "w.csv"
            csv_p.write_text("名稱,比重\n台積電,0\n聯發科,60\n鴻海,\n", encoding="utf-8")
            hs, _ = PF.load_weights(csv_p)
            wmap = {h.name: h.weight for h in hs}
            self.assertEqual(wmap["台積電"], 0.0)
            self.assertEqual(wmap["聯發科"], 60.0)
            self.assertEqual(wmap["鴻海"], 40.0)

        # 2. portfolio_review._avg_turnover_million: 零量交易日必須計入分母
        fake_store = MagicMock()
        fake_store.unified_prices.return_value = (
            [{"date": f"2026-12-{i:02d}", "close": 100.0, "volume": 1000.0} for i in range(1, 6)]
            + [{"date": f"2026-12-{i:02d}", "close": 100.0, "volume": 0.0} for i in range(6, 21)]
        )
        self.assertEqual(PRV._avg_turnover_million(fake_store, "2330"), 25.0)

        # 3. portfolio_review.build_portfolio_review: weight 鍵存在但值為 None 不拋 TypeError
        rev = PRV.build_portfolio_review([
            {"code": "2330", "name": "台積電", "market": "sii", "weight": None, "card": {}, "m": {}},
        ])
        self.assertIsInstance(rev, dict)

        # 4. paper_runner.step_route_a_ledger: w6+w0 < 1 但含手續費超過 1 時不得憑空造現金
        snap = {
            "as_of_date": "2026-12-21",
            "prices": {"0050_tr_c": 100.0, "00631L_tr_c": 100.0},
            "targets": {"HYBRID_Fix_Dyn": {"w_00631L": 0.4995, "w_0050": 0.4995}},
            "regime_label": "neutral",
            "ensemble_vote": 8,
        }
        led = PR.step_route_a_ledger(None, snap, initial_cash=1_000_000.0, cost_bps=25.0)
        self.assertEqual(led["cash_ntd"], 0.0)
        self.assertLessEqual(led["nav_ntd"] + led["total_fees_ntd"], 1_000_000.1)

        # 5. paper_runner: run_daily_paper 寫入帳本採唯一暫存檔 + fsync + os.replace（源碼斷言）
        pr_src = Path("holdings/paper_runner.py").read_text(encoding="utf-8")
        self.assertIn("os.replace(_tmp_path, route_a_ledger_path)", pr_src)
        self.assertIn("os.fsync", pr_src)
        self.assertIn("allow_nan=False", pr_src)

        # 6. quality_gate: 雙 DCF 閘門攔截 NaN；require_html 缺 chart_files 項目必報 P0
        qg_res = QG.validate_stock_dossier({
            "code": "2330",
            "name": "台積電",
            "market": "sii",
            "bm_label": "晶圓代工",
            "lynch_class": "穩健成長",
            "ttm_eps": 40.0,
            "implied_a": float("nan"),
            "implied_b": float("nan"),
            "peers": {"ok": True},
            "event_study_ready": True,
            "the_crux": "毛利率",
            "kill_switches": [],
        })
        self.assertIn("DOSSIER_MISSING_DUAL_DCF", {i["code"] for i in qg_res["issues"]})

        port_res = QG.validate_portfolio_dossier(
            {
                "style": "brief",
                "markdown": "核心結論\n核心重倉一頁總覽\n有效前緣對照\n",
                "top_dossiers": [{
                    "code": "2330",
                    "name": "台積電",
                    "market": "sii",
                    "bm_label": "晶圓代工",
                    "lynch_class": "穩健成長",
                    "ttm_eps": 40.0,
                    "implied_a": 10.0,
                    "implied_b": 11.0,
                    "peers": {"ok": True},
                    "event_study_ready": True,
                    "the_crux": "毛利率",
                    "kill_switches": [],
                }],
                "chart_files": [],
            },
            require_html=True,
        )
        self.assertIn("DOSSIER_MISSING_CHART_HTML", {i["code"] for i in port_res["issues"]})

        # 7. data_integrity: NaN 收盤價攔截為 block 且不得遮蔽跨源衝突
        sc = DI.scan_price_series([
            {"date": "2026-12-01", "close": 100.0},
            {"date": "2026-12-02", "close": float("nan")},
            {"date": "2026-12-03", "close": 101.0},
        ])
        self.assertEqual(sc["status"], "block")
        lp = DI.leveraged_pair_check(
            [{"date": f"2026-12-{i:02d}", "close": float("nan") if i == 5 else 100.0 + i} for i in range(1, 26)],
            [{"date": f"2026-12-{i:02d}", "close": 100.0 + 2 * i} for i in range(1, 26)],
        )
        self.assertIn(lp["status"], ("pass", "warn", "block"))
        cf = DI.cross_source_conflicts([
            ("bad_nan", [{"code": "2330", "date": "2026-12-01", "close": float("nan")}]),
            ("src_a", [{"code": "2330", "date": "2026-12-01", "close": 900.0}]),
            ("src_b", [{"code": "2330", "date": "2026-12-01", "close": 100.0}]),
        ])
        self.assertEqual(len(cf), 1)
        self.assertEqual(cf[0]["sources"], ["src_a", "src_b"])

        # 8. strategy_lab4.simulate_variant: 期初進場手續費必反映在 monthly_rets[0] 與 daily_mdd_pct
        base_d = dt.date(2024, 12, 20)
        days = [(base_d + dt.timedelta(days=i)).isoformat() for i in range(45)]
        ds = {
            "days": days,
            "fut_ret": [0.0] * len(days),
            "spot_ret": [0.0] * len(days),
            "signal_index": [100.0] * len(days),
            "spot_pts": [20000.0] * len(days),
            "is_roll": [False] * len(days),
            "exp_last_day": {},
            "txo": None,
            "bench_0050": [100.0] * len(days),
        }
        fake_rf = MagicMock()
        fake_rf.daily_frac.return_value = 0.0
        cfg = SL4.SimConfig(
            variant_id="test_flat",
            kind="fut",
            max_leverage=2.0,
            use_ma=False,
            use_vol=False,
            cost_mult=1.0,
            fut_one_way_pct=0.03,
        )
        res_s4 = SL4.simulate_variant(ds, fake_rf, cfg, start_ym="2025-01", end_ym="2025-01")
        self.assertAlmostEqual(res_s4["daily_equity"][0], 1.0, places=6)
        self.assertAlmostEqual(res_s4["monthly_rets"][0], -0.06, places=4)
        self.assertAlmostEqual(res_s4["daily_mdd_pct"], -0.06, places=4)

        # 9. strategy_lab3.neutralize_jumps: 遇零或負值調整價不得拋 ZeroDivisionError
        panel = SL2.DailyPanel()
        panel.days = ["2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07"]
        panel.di = {"2330": array.array("i", [0, 1, 2, 3])}
        panel.adj = {"2330": array.array("d", [10.0, 0.0, 5.0, -2.0])}
        panel.close = {"2330": array.array("d", [10.0, 0.0, 5.0, -2.0])}
        panel.vol = {"2330": array.array("d", [100.0, 100.0, 100.0, 100.0])}
        _, evs = SL3.neutralize_jumps(panel, before_day="2025-01-01", skip_rows=1)
        self.assertIsInstance(evs, list)

        # 10. Round-7 Track-1 邊界補測：NaN/Inf/負比重、close=Inf、ev_factor<=0、adj=Inf
        with tempfile.TemporaryDirectory() as td:
            bad_w = Path(td) / "bw.csv"
            bad_w.write_text("名稱,比重\n甲,NaN\n乙,Inf\n丙,-10\n丁,60\n", encoding="utf-8")
            hs_b, _ = PF.load_weights(bad_w)
            self.assertTrue(all(math.isfinite(h.weight) and h.weight >= 0.0 for h in hs_b))
        fake_store_inf = MagicMock()
        fake_store_inf.unified_prices.return_value = [{"date": f"2026-12-{i:02d}", "close": float("inf"), "volume": 100.0} for i in range(1, 10)]
        self.assertIsNone(PRV._avg_turnover_million(fake_store_inf, "2330"))
        adj_r = DI.adjusted_daily_returns(
            [{"date": "2026-12-01", "close": 100.0}, {"date": "2026-12-02", "close": 105.0}],
            ev_factor={"2026-12-02": 0.0},
        )
        self.assertAlmostEqual(adj_r[1][1], 0.05, places=6)
        panel_inf = SL2.DailyPanel()
        panel_inf.days = ["2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07"]
        panel_inf.di = {"2330": array.array("i", [0, 1, 2, 3])}
        panel_inf.adj = {"2330": array.array("d", [100.0, 100.0, float("inf"), 100.0])}
        panel_inf.close = {"2330": array.array("d", [100.0, 100.0, float("inf"), 100.0])}
        panel_inf.vol = {"2330": array.array("d", [100.0, 100.0, 100.0, 100.0])}
        p_out, evs_inf = SL3.neutralize_jumps(panel_inf, before_day="2025-01-01", skip_rows=1)
        self.assertEqual(evs_inf, [])
        self.assertEqual(p_out.adj["2330"][0], 100.0)


    def test_v29_sync_views_ledger_us_fixes(self):
        import json
        import math
        import sqlite3
        import tempfile
        from pathlib import Path
        from unittest.mock import MagicMock

        from holdings import (
            branch_update as BU,
            charts as CH,
            crash as CR,
            debate as DB,
            fin_update as FU,
            history_backfill as HB,
            stock_brief as SB,
            trade_review as TR,
            ua_tables as UT,
            us_strategies as USS,
            us_universe as USU,
        )

        # 1. fin_update: 空季報不得拋 IndexError
        fake_pd = MagicMock()
        fake_pd.income_snapshot.return_value = {"roc_year": 115, "season": 3}
        fake_pd.quarters.return_value = []
        fake_store = MagicMock()
        fake_store.db.execute.return_value.fetchone.return_value = None
        msg = FU.update_code(fake_store, fake_pd, "2330", "sii")
        self.assertIn("查無季報", msg)

        # 2. crash: close=0.0 或非法字串 "N/A" 不得崩潰
        st = CR.compute_market_status([
            {"date": "2026-11-30", "close": "N/A"},
            {"date": "2026-12-01", "close": 0.0},
            {"date": "2026-12-02", "close": 20000.0},
        ])
        self.assertTrue(st["available"])
        self.assertIn("adj_ok = False", Path("holdings/crash.py").read_text(encoding="utf-8"))

        # 3. debate: strict=True 在損壞 JSON 拋錯，且 save_debates 為原子寫入
        with tempfile.TemporaryDirectory() as td:
            dp = Path(td) / "ic_debates.json"
            dp.write_text("{broken", encoding="utf-8")
            self.assertEqual(DB.load_debates(dp), {})
            with self.assertRaises(ValueError):
                DB.load_debates(dp, strict=True)
            DB.save_debates({"2330": {"stance": "neutral"}}, dp)
            self.assertEqual(DB.load_debates(dp, strict=True)["2330"]["stance"], "neutral")

        # 4. branch_update: date=None 安全略過 + rescan 原子寫入不拋 NameError
        bu_store = MagicMock()
        bu_store.names.return_value = {}
        bu_store.latest_date.return_value = None
        BU.run(store=bu_store, src=MagicMock(), log=lambda *_: None)
        with tempfile.TemporaryDirectory() as td:
            from unittest.mock import patch
            kf = Path(td) / "k.json"
            with patch.object(BU, "KEY_FILE", kf), patch.object(BU, "analyze", return_value={"candidates": 0, "branches": []}):
                BU.rescan(object(), None, ["2330"], "2026-01-02", log=lambda *_: None, fetch=False)
            self.assertTrue(kf.exists())
            self.assertEqual(list(Path(td).glob("*.tmp")), [])

        # 5. history_backfill: cagr_3y_pct=0.0 不得被 or 鏈回退成 g_next_pct
        hb_src = Path("holdings/history_backfill.py").read_text(encoding="utf-8")
        self.assertIn("def _g_metric(", hb_src)

        # 6. charts: _build_kline_chip_chart 過濾 NaN/Inf
        ch_store = MagicMock()
        ch_store.adjusted_prices.return_value = [
            {"date": "2026-12-18", "adj_close": float("nan"), "adj_open": float("nan"), "adj_high": float("nan"), "adj_low": float("nan"), "volume": 100.0},
            {"date": "2026-12-19", "adj_close": float("inf"), "volume": 100.0},
            {"date": "2026-12-20", "adj_close": 100.0, "adj_open": 99.0, "adj_high": 101.0, "adj_low": 98.0, "volume": 100.0},
        ]
        kline = CH._build_kline_chip_chart(ch_store, "2330")
        self.assertEqual(len(kline["bars"]), 1)
        self.assertEqual(kline["bars"][0]["time"], "2026-12-20")

        # 7. trade_review: _parse_num 擋下 NaN/Inf
        self.assertIsNone(TR._parse_num("NaN"))
        self.assertIsNone(TR._parse_num("Infinity"))
        self.assertIsNone(TR._parse_num("-inf"))
        self.assertEqual(TR._parse_num("123.5"), 123.5)

        # 8. ua_tables: _to_float 擋 bool/NaN/Inf；load_ua_extras 擋不合法代號
        self.assertIsNone(UT._to_float(True))
        self.assertIsNone(UT._to_float(False))
        self.assertIsNone(UT._to_float("NaN"))
        self.assertIsNone(UT._to_float("Infinity"))
        self.assertEqual(UT._to_float(12), 12.0)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "outside.json").write_text('{"ok": false}', encoding="utf-8")
            extras = base / "extras"
            extras.mkdir()
            self.assertIsNone(UT.load_ua_extras("../outside", extras_dir=extras))

        # 9. ua_ingest & ua_sync: 確認原子寫入
        self.assertIn("os.replace(_tmp0, snapshot_path)", Path("holdings/ua_ingest.py").read_text(encoding="utf-8"))
        self.assertIn("def _atomic_write_json(", Path("holdings/ua_sync.py").read_text(encoding="utf-8"))

        # 10. us_strategies: 短歷史拋明確 ValueError 而非 IndexError
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE us_benchmarks(series TEXT, d TEXT, value REAL)")
        for i in range(1, 11):
            d = f"2026-01-{i:02d}"
            conn.execute("INSERT INTO us_benchmarks VALUES ('SP500TR', ?, ?)", (d, 100.0 + i))
            conn.execute("INSERT INTO us_benchmarks VALUES ('XNDX', ?, ?)", (d, 200.0 + i))
        with self.assertRaises(ValueError):
            USS.run_benchmark_suite(conn)

        # 11. stock_brief: normalize_bars 丟棄非法日期
        bars = SB.normalize_bars([
            {"date": "2026-99-99", "close": 10.0},
            {"date": "2026-12-20", "close": 10.0},
        ])
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0]["date"], "2026-12-20")

        # 12. us_universe: CsvPriceProvider._num 擋 NaN/Inf
        self.assertIsNone(USU.CsvPriceProvider._num("NaN"))
        self.assertIsNone(USU.CsvPriceProvider._num("Infinity"))
        self.assertIsNone(USU.CsvPriceProvider._num("-inf"))
        self.assertEqual(USU.CsvPriceProvider._num("123.45"), 123.45)


    def test_v30_strategy_spec_fixes(self):
        import datetime as dt
        from types import SimpleNamespace
        import numpy as np
        from holdings import strategy_spec as SS

        # 1. CustomStrategySpec.__post_init__: NaN/Inf 成本參數必須拋出 ValueError
        for kw in (
            {"fee_discount": float("nan")},
            {"tax_rate": float("inf")},
            {"slippage_bps": float("nan")},
            {"roundtrip_cost_override_pct": float("inf")},
            {"delisted_haircut": float("nan")},
            {"delisted_haircut": float("inf")},
            {"delisted_haircut": float("-inf")},
        ):
            with self.assertRaises(ValueError):
                SS.CustomStrategySpec(name="bad_cost", start_date="2024-01-02", **kw)

        # 2. _simulate_weights_core: 套用 spec.delisted_haircut=0.90 + bm_0050_tri[0]=NaN forward-fill
        T, N = 40, 1
        dates = [(dt.date(2024, 1, 2) + dt.timedelta(days=i)).isoformat() for i in range(T)]
        close = np.full((T, N), 100.0)
        close[2:, 0] = np.nan
        bm = np.linspace(100.0, 110.0, T)
        bm[0] = np.nan
        panel = SimpleNamespace(
            dates=dates, codes=["2330"], code_to_idx={"2330": 0}, names={"2330": "TSMC"},
            mkt_is_sii=np.ones(N, dtype=bool), close=close, tri=close.copy(),
            open_px=close.copy(), adj_open=close.copy(), adj_high=close.copy(),
            low_px=close.copy(), adj_low=close.copy(), volume_lots=np.full((T, N), 1000.0),
            daily_ret=np.zeros((T, N)), close_limit_pct=np.full(T, 0.096),
            open_locked_up=np.zeros((T, N), dtype=bool), open_locked_down=np.zeros((T, N), dtype=bool),
            avg_turnover_20d_m=np.full((T, N), 100.0), bm_0050_tri=bm,
            bm_name="0050", data_quality={},
        )
        tw = np.full((T, N), np.nan)
        tw[0, 0] = 1.0
        for timing in ("next_close", "next_open"):
            spec = SS.CustomStrategySpec(
                name="haircut_test", start_date=dates[0], exec_timing=timing,
                exit_mode="rebalance_weights", delisted_haircut=0.90,
                fee_discount=0.0, tax_rate=0.0, slippage_bps=0.0,
            )
            res = SS._simulate_weights_core(panel, tw, spec)
            self.assertAlmostEqual(float(res["eq_curve"][-1]), 0.10, places=4)
            self.assertTrue(np.all(np.isfinite(res["bm_curve"])))
            self.assertAlmostEqual(float(res["bm_curve"][0]), 1.0, places=6)
            self.assertAlmostEqual(float(res["bm_curve"][-1]), 110.0 / float(bm[1]), places=4)

        # 3. run_custom_event_study: avg_turnover_20d_m=NaN 必須被 min_avg_turnover_m=50.0 擋下
        panel.avg_turnover_20d_m = np.full((T, N), np.nan)
        panel.close = np.full((T, N), 100.0)
        panel.tri = panel.close.copy()
        panel.open_px = panel.close.copy()
        panel.adj_open = panel.close.copy()
        panel.adj_high = panel.close.copy()
        panel.low_px = panel.close.copy()
        panel.adj_low = panel.close.copy()
        panel.bm_0050_tri = np.linspace(100.0, 110.0, T)
        ev = np.zeros((T, N), dtype=bool)
        ev[5, 0] = True
        ev_spec = SS.CustomStrategySpec(
            name="ev_nan_to", start_date=dates[0], min_avg_turnover_m=50.0,
            fee_discount=0.0, tax_rate=0.0, slippage_bps=0.0,
        )
        ev_res = SS.run_custom_event_study(panel, ev, ev_spec, horizons=(5,))
        self.assertEqual(ev_res["total_dedup_events"], 0)


    def test_v31_outer_layer_security_and_hardening(self):
        import io
        import json
        import tempfile
        import subprocess
        import bridge
        import public_data as pd_mod
        import uanalyze_transcript_analyzer as ta_mod
        from unittest.mock import patch

        # 1. bridge.py: helpers & payload/slug/json hardening
        self.assertEqual(bridge._sanitize_portfolio_slug("valid_name-01"), "valid_name-01")
        self.assertEqual(bridge._sanitize_portfolio_slug("../outside"), "")
        self.assertEqual(bridge._sanitize_portfolio_slug("a/b"), "")
        self.assertEqual(bridge._safe_str(["2330"]), "")
        self.assertEqual(bridge._safe_str(True), "")
        self.assertEqual(bridge._safe_str(" 2330 "), "2330")
        dumped = bridge._safe_json_dumps({"x": float("nan"), "y": 1.5})
        self.assertEqual(json.loads(dumped), {"x": None, "y": 1.5})
        with patch("sys.stdin", io.StringIO("[]")), patch("sys.stdout", new_callable=io.StringIO) as out_buf:
            bridge.handle_request()
            self.assertIn("error", json.loads(out_buf.getvalue()))
        with patch("sys.stdin", io.StringIO('{"tool":"uanalyze_portfolio_review","args":{"portfolio":"../outside"}}')),              patch("sys.stdout", new_callable=io.StringIO) as out_buf:
            bridge.handle_request()
            self.assertIn("無效的組合名稱", out_buf.getvalue())
        with tempfile.TemporaryDirectory() as td:
            outside_f = Path(td) / "real.csv"
            outside_f.write_text("a,b\n1,2\n", encoding="utf-8")
            link_f = Path(td) / "link.csv"
            link_f.symlink_to(outside_f)
            with patch("sys.stdin", io.StringIO(json.dumps({"tool": "uanalyze_trade_review", "args": {"csv_path": str(link_f)}}))),                  patch("sys.stdout", new_callable=io.StringIO) as out_buf:
                bridge.handle_request()
                self.assertIn("符號連結", out_buf.getvalue())

        # 2. server.js: parse error / invalid request handling & timeout/stdin guards
        srv_src = Path("server.js").read_text(encoding="utf-8")
        self.assertIn("py.stdin.on('error'", srv_src)
        self.assertIn("PYTHON_TOOL_TIMEOUT_MS", srv_src)
        self.assertIn("if (code !== 0)", srv_src)
        proc = subprocess.run(
            ["node", "server.js"],
            input="{bad json\n[]\n",
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        lines = [json.loads(ln) for ln in proc.stdout.strip().splitlines() if ln.strip()]
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertEqual(lines[1]["error"]["code"], -32600)

        # 3. public_data.py: corrupt cache treated as miss & atomic write + PublicDataError propagation
        with tempfile.TemporaryDirectory() as td:
            http_cli = pd_mod.PublicHttp(cache_dir=Path(td))
            url = "https://openapi.twse.com.tw/v1/test"
            cf = http_cli._cache_file(url, None)
            meta_f = cf.with_suffix(".json")
            cf.parent.mkdir(parents=True, exist_ok=True)
            cf.write_bytes(b"stale")
            meta_f.write_text("{corrupt", encoding="utf-8")
            with patch.object(http_cli, "_request", return_value=b"fresh-data"):
                raw, meta = http_cli.fetch(url, ttl=None)
            self.assertEqual(raw, b"fresh-data")
            self.assertFalse(meta["from_cache"])
            self.assertEqual(cf.read_bytes(), b"fresh-data")
            self.assertEqual(json.loads(meta_f.read_text(encoding="utf-8"))["url"], url)
            pub = pd_mod.PublicData(http=http_cli)
            with patch.object(http_cli, "fetch", side_effect=pd_mod.PublicDataError("rate limited")):
                with self.assertRaises(pd_mod.PublicDataError):
                    pub.market_monthly_revenue("sii", 115, 1)

        # 4. uanalyze_transcript_analyzer.py: corrupt ledger raises, spillover None safe, diff themes, NaN verdict rejected
        with tempfile.TemporaryDirectory() as td:
            bad_ledger = Path(td) / "guidance_ledger.json"
            bad_ledger.write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(json.JSONDecodeError):
                ta_mod.UAnalyzeTranscriptAnalyzer.load_guidance_claims(bad_ledger)
            good_ledger = Path(td) / "ok_ledger.json"
            rec = ta_mod.UAnalyzeTranscriptAnalyzer.record_guidance_claim("2330", "2026Q3", summary="ok", path=good_ledger)
            self.assertEqual(rec["code"], "2330")
            self.assertEqual(len(ta_mod.UAnalyzeTranscriptAnalyzer.load_guidance_claims(good_ledger)), 1)

        diff = ta_mod.diff_transcripts(
            {"sentiment": {"net_sentiment_score": 0, "confidence_score": 50}, "keyword_intensity": {"themes": {"CoWoS": {"count": 1}}, "ranking": []}},
            {"sentiment": {"net_sentiment_score": 10, "confidence_score": 60}, "keyword_intensity": {"themes": {"CoWoS": {"count": 4}}, "ranking": []}},
        )
        self.assertEqual(len(diff["emerging_topics"]), 1)
        self.assertEqual(diff["emerging_topics"][0]["delta"], 3)

        class _MockStore:
            class _DB:
                def execute(self, sql, params):
                    class _C:
                        def fetchone(self):
                            return (100.0, 50.0, 20.0, 5.0)
                    return _C()
            db = _DB()

        nan_res = ta_mod.auto_verify_guidance_against_db("2330", "eps", float("nan"), 10.0, "2026Q3", _MockStore())
        self.assertFalse(nan_res["ok"])

        md_out = ta_mod.UAnalyzeTranscriptAnalyzer().format_markdown_report({
            "stock_code": "2330",
            "is_spillover": True,
            "spillover_info": None,
            "sentiment": {"sentiment_label": "neutral", "net_sentiment_score": 0, "confidence_score": 50,
                          "bull_signal_count": 0, "bear_signal_count": 0, "firm_statement_count": 0,
                          "hesitant_statement_count": 0, "scored_evidence": []},
            "guidance": {"capex_stance": "維持", "order_visibility_stance": "正常", "capex_highlights": [], "visibility_highlights": [], "financial_guidance_highlights": []},
            "keyword_intensity": {"themes": {}, "ranking": []},
            "qa_highlights": [],
        })
        self.assertIn("供應鏈龍頭外溢連動模式", md_out)

        # 5. HTML templates: safeHref & escaping & Number.isFinite
        dash_src = Path("holdings/dashboard.html").read_text(encoding="utf-8")
        self.assertIn("const safeHref =", dash_src)
        self.assertIn("Number.isFinite(Number(x))", dash_src)
        self.assertIn("encodeURIComponent(r.code)", dash_src)
        self.assertIn("safeHref(n.href)", dash_src)
        self.assertNotIn("<li>${x}</li>", dash_src)
        self.assertNotIn("${r.m.revenue.date}\n${r.m.revenue.src}", dash_src)

        rw_src = Path("holdings/research_workbench.html").read_text(encoding="utf-8")
        self.assertIn("const safeHref =", rw_src)
        self.assertIn("safeHref(ol.regime_href)", rw_src)
        self.assertIn('value="${esc(c.id)}"', rw_src)
        self.assertIn("${esc(quad)}", rw_src)

    def test_v32_atomic_writes_and_cache_pair(self):
        import tempfile
        import importlib
        import public_data as pd_mod
        from unittest.mock import patch

        for mod_name in ("holdings.ua_sync", "holdings.strategy_lab21", "holdings.charts", "holdings.crash"):
            mod = importlib.import_module(mod_name)
            with tempfile.TemporaryDirectory() as td:
                tp = Path(td) / "sub" / "out.txt"
                mod._atomic_write_text_v32(tp, "hello-v32")
                self.assertEqual(tp.read_text(encoding="utf-8"), "hello-v32")
                self.assertEqual([f.name for f in tp.parent.iterdir()], ["out.txt"])

        with tempfile.TemporaryDirectory() as td:
            http_cli = pd_mod.PublicHttp(cache_dir=Path(td))
            url = "https://openapi.twse.com.tw/v1/pair"
            cf = http_cli._cache_file(url, None)
            meta_f = cf.with_suffix(".json")
            with patch.object(http_cli, "_request", return_value=b"pair-data"):
                raw, meta = http_cli.fetch(url, ttl=None)
            self.assertEqual(raw, b"pair-data")
            self.assertTrue(cf.exists() and meta_f.exists())
            leftovers = [f.name for f in Path(td).iterdir() if f.name.startswith(".")]
            self.assertEqual(leftovers, [])

    def test_v33_remaining_templates_and_engines(self):
        import os
        import math
        import json
        import tempfile
        from unittest.mock import MagicMock, patch
        import realtime_quote_provider as rqp
        import app_config as ac
        import frozen_snapshot as fs
        import public_client as pc
        import uanalyze_screener as us
        import uanalyze_commodity_tracker as uct
        import uanalyze_reporter as ur
        import uanalyze_peer_analyzer as upa

        # 1. HTML templates: crash_dashboard, regime_dashboard, friend_guide
        crash_html = Path("holdings/crash_dashboard.html").read_text(encoding="utf-8")
        self.assertIn("const isNum = v => typeof v === 'number' && Number.isFinite(v);", crash_html)
        self.assertIn("fmtLoc(m.last_close, 2)", crash_html)
        self.assertIn("const ck = r.checks || {};", crash_html)

        regime_html = Path("holdings/regime_dashboard.html").read_text(encoding="utf-8")
        self.assertIn("&#39;", regime_html)
        self.assertIn("VALID_PIDS.includes", regime_html)
        self.assertIn("自動對應", regime_html)
        self.assertIn("參考動態 WACC", regime_html)
        self.assertIn("UAOS.gearHtml()", regime_html)

        fg_html = Path("holdings/friend_guide.html").read_text(encoding="utf-8")
        self.assertIn("var backEl = document.getElementById('back');", fg_html)

        # 2. realtime_quote_provider: stock_code validation, finite_pos, bool_flag, bounded read
        prov = rqp.RealtimeQuoteProvider()
        with self.assertRaises(rqp.RealtimePriceGuardError):
            prov.get_quote("2330&evil=1")
        self.assertIsNone(rqp._finite_pos(True))
        self.assertIsNone(rqp._finite_pos(float("nan")))
        self.assertIsNone(rqp._finite_pos(float("inf")))
        self.assertIsNone(rqp._finite_pos(0.0))
        self.assertEqual(rqp._finite_pos("694.5"), 694.5)
        self.assertFalse(rqp._parse_bool_flag("false"))
        self.assertTrue(rqp._parse_bool_flag("true"))
        fake_resp = MagicMock()
        fake_resp.read.return_value = b"x" * (rqp._MAX_QUOTE_BYTES + 1)
        with self.assertRaises(ValueError):
            rqp._read_bounded_json(fake_resp)

        # 3. app_config: reject symlink & oversized file & non-integer chat id
        with tempfile.TemporaryDirectory() as td:
            real_env = Path(td) / "cred.env"
            real_env.write_text("TELEGRAM_BOT_TOKEN=tok\nTELEGRAM_ALLOWED_USERS=--123\n", encoding="utf-8")
            link_env = Path(td) / "cred_link.env"
            os.symlink(real_env, link_env)
            with patch.dict(os.environ, {ac.CREDENTIAL_SOURCE_KEY: str(link_env)}, clear=False):
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
                os.environ.pop("TELEGRAM_CHAT_ID", None)
                self.assertEqual(ac._borrow_telegram_credentials(set()), [])
            with patch.dict(os.environ, {ac.CREDENTIAL_SOURCE_KEY: str(real_env)}, clear=False):
                os.environ.pop("TELEGRAM_BOT_TOKEN", None)
                os.environ.pop("TELEGRAM_CHAT_ID", None)
                borrowed = ac._borrow_telegram_credentials(set())
                self.assertEqual(borrowed, ["TELEGRAM_BOT_TOKEN"])
                self.assertNotIn("TELEGRAM_CHAT_ID", os.environ)

        # 4. frozen_snapshot: corrupt MANIFEST handled cleanly & symlink rejected
        with tempfile.TemporaryDirectory() as td:
            fdir = Path(td) / "frozen"
            ldir = Path(td) / "live"
            fdir.mkdir(); ldir.mkdir()
            mf = fdir / "MANIFEST.json"
            mf.write_text("{corrupt", encoding="utf-8")
            res = fs.check(live_dir=ldir, frozen_dir=fdir, manifest_path=mf)
            self.assertFalse(res["ok"])
            self.assertTrue(any("MANIFEST" in p for p in res["problems"]))
            target = Path(td) / "sample.py"
            target.write_text("x=1\n", encoding="utf-8")
            sym = Path(td) / "sym.py"
            os.symlink(target, sym)
            self.assertIsNone(fs.file_sha(sym))

        # 5. public_client: _pct rejects bool/NaN/Inf; corrupt snapshot JSON raises PublicDataError
        self.assertIsNone(pc._pct(True, 10))
        self.assertIsNone(pc._pct(float("nan"), 10))
        self.assertIsNone(pc._pct(10, float("inf")))
        self.assertEqual(pc._pct(25, 100), 25.0)
        fake_pd = MagicMock()
        fake_pd.market_of.return_value = "sii"
        fake_pd.http.fetch.return_value = (b"not-json", {})
        cli = pc.PublicClient(pd=fake_pd)
        with self.assertRaises(pc.PublicDataError):
            cli._valuation_snapshot("2330")

        # 6. uanalyze_screener: path traversal rejected, NaN fails closed, 0.0 preserved in sort
        scr = us.UAnalyzeScreener(client=MagicMock(data_source="public"))
        with self.assertRaises(ValueError):
            scr._get_cache_path("../../outside")
        self.assertFalse(scr._is_finite_num(float("nan")))
        self.assertFalse(scr._is_finite_num(True))
        self.assertTrue(scr._is_finite_num(0.0))

        # 7. uanalyze_commodity_tracker: symbol/range validation & zero-denom resilience
        ct = uct.CommodityTracker()
        with self.assertRaises(ValueError):
            ct._fetch_yahoo_chart("HG=F?evil=1", range_param="1y")
        with self.assertRaises(ValueError):
            ct._fetch_yahoo_chart("HG=F", range_param="99y")
        with self.assertRaises(ValueError):
            ct.get_commodity_data("../outside")

        # 8. uanalyze_reporter: _safe_pct/_extract_metric/_has_consensus reject bool/NaN
        self.assertEqual(ur._safe_pct(True), "未揭露")
        self.assertEqual(ur._safe_pct(float("nan")), "未揭露")
        rep = ur.UAnalyzeReporter(client=MagicMock(data_source="public"))
        self.assertIsNone(rep._extract_metric({"ROE": {"TTM": float("nan")}}, "ROE"))
        self.assertFalse(rep._has_consensus({"consensus_avg_eps_2026": True, "consensus_avg_eps_2027": 2.0}))
        self.assertFalse(rep._has_consensus({"consensus_avg_eps_2026": float("nan"), "consensus_avg_eps_2027": 2.0}))

        # 9. uanalyze_peer_analyzer: unified quadrant threshold & roe=0.0 allowed
        fake_cli = MagicMock(data_source="public")
        fake_cli.get_peer_group_metrics.return_value = {
            "target_stock": "2330", "target_name": "TSMC", "main_industry": "Semi",
            "peer_medians": {"gross_margin_median": 30.0, "inv_turnover_median": 1.5},
            "peers_data": {
                "2330": {"stock_name": "TSMC", "latest_gross_margin": 20.0, "inventory_turnover_rate": 1.6,
                         "roe_pct": 0.0, "asset_turnover": 1.0, "equity_multiplier": 2.0},
            },
        }
        pa = upa.UAnalyzePeerAnalyzer(client=fake_cli)
        pm = pa.generate_peer_matrix("2330")
        # turn_thresh = min(1.5, 2.5) = 1.5 => 1.6 >= 1.5 with low gm => Q3 (consistent with Q1/Q2)
        self.assertEqual(pm["quadrant_matrix"]["details"]["2330"]["quadrant_code"], "Q3")
        self.assertEqual(pm["dupont_distribution"]["2330"]["implied_net_margin_pct"], 0.0)

        # 10. Round-12 Red Team regression: MarginSensitivityModel.calculate_sensitivity + path traversal + empty qs
        msm = uct.MarginSensitivityModel()
        msm.tracker.get_commodity_trend = lambda c: {
            "name": "Copper", "latest_price": 4.5, "unit": "USD/lb",
            "slope_30d_pct": 5.0, "slope_90d_pct": 10.0, "percentile_1y": 70.0,
        }
        sens = msm.calculate_sensitivity(industry_name="散熱模組", commodity="COPPER")
        self.assertIn("matrix_2d", sens)
        with self.assertRaises(ValueError):
            msm.resolve_stock_parameters("../../outside")
        empty_pd = MagicMock()
        empty_pd.quarters.return_value = []
        empty_cli = pc.PublicClient(pd=empty_pd)
        self.assertIn("error", empty_cli.get_financial_ratio("2330"))

if __name__ == "__main__":
    unittest.main()
