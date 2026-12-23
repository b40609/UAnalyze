"""UAnalyze 6.0 v15 嚴格驗收測試套件（全球貨幣管道 × 跨國壓力與匯率 × 鏈上穩定幣 × 造市商微結構 × 可證偽狀態機）。"""
from __future__ import annotations

import datetime as dt
import json
import math
import tempfile
import unittest
from pathlib import Path

from holdings.dealer_microstructure_engine import (
    bs_vanna,
    compute_breadth_divergence,
    compute_leveraged_etf_rebalance,
    compute_option_vanna_charm_flow,
    detect_mechanical_window,
    score_dealer_microstructure,
)
from holdings.fred_api import parse_observations
from holdings.global_forecast import synthesize_global_forecast
from holdings.global_stress_fx_matrix import (
    compute_shadow_fx_from_etf_premium,
    compute_uip_fair_fx,
    compute_yen_carry_unwind_pressure,
    parse_bis_eer_csv,
    parse_ofr_fsi_csv,
    parse_treasury_tic_mfh_text,
)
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
            "cbls": {"operations": [{"operationDate": "2026-12-17", "amount": 25000000000}]}
        }).encode("utf-8")
        cb = parse_nyfed_cb_swaps_json(cb_raw)
        self.assertTrue(cb["ok"])
        self.assertAlmostEqual(cb["cb_swap_usd_bn"], 25.0, places=3)

        fred_raw = json.dumps({"observations": [{"date": d, "value": v} for d, v in (
            ("2026-11-01", "7000000"),
            ("2026-11-08", "6980000"),
            ("2026-11-15", "6950000"),
            ("2026-11-22", "6900000"),
            ("2026-11-29", "6860000"),
            ("2026-12-06", "6810000"),
            ("2026-12-13", "6750000"),
        )]}).encode("utf-8")
        pts = parse_observations(fred_raw)
        self.assertEqual(len(pts), 7)
        nl = compute_net_liquidity_metrics(pts, [("2026-12-13", 750000.0)], [("2026-12-13", 150.0)])
        self.assertTrue(nl["ok"])
        self.assertAlmostEqual(nl["net_liquidity_usd_bn"], 5850.0, places=1)
        # TGA／RRP 只有一期時不得把缺的舊值當 0 算出六週變化
        self.assertIsNone(nl["change_6w_usd_bn"])
        past = "2026-11-01"
        nl2 = compute_net_liquidity_metrics(pts, [(past, 700000.0), ("2026-12-13", 750000.0)], [(past, 200.0), ("2026-12-13", 150.0)])
        self.assertAlmostEqual(nl2["change_6w_usd_bn"], -250.0, places=1)  # 5,850 - 6,100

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
            self.assertEqual(snap["source"], "v15_baseline_only")  # 全部來源失敗時不得自稱已查證
            self.assertIn("sync_errors", snap)


class TestPlumbingUnitsAgainstOfficialData(unittest.TestCase):
    """單位回歸：輸入照官方 API 原始量級（2026-12-23 實抓），期望值用獨立官方序列或手算。

    換匯 amount 曾被當成百萬美元（實為美元），放大 100 萬倍，美元管道因此誤判趨緊。
    """

    TODAY = dt.date(2026, 12, 22)
    SWAPS_1209 = [  # 2026-12-16（週三）當天在外的全部換匯，對應 FRED SWPT 同日值
        {"tradeDate": "2026-12-09", "settlementDate": "2026-12-10", "maturityDate": "2026-12-17", "counterparty": "European Central Bank", "amount": 113000000},
        {"tradeDate": "2026-12-08", "settlementDate": "2026-12-10", "maturityDate": "2026-12-17", "counterparty": "Bank of Japan", "amount": 1000000.0},
    ]
    SWAPS_1216 = [  # 2026-12-22 當天在外的全部換匯
        {"tradeDate": "2026-12-16", "settlementDate": "2026-12-17", "maturityDate": "2027-01-07", "counterparty": "European Central Bank", "amount": 346500000},
        {"tradeDate": "2026-12-15", "settlementDate": "2026-12-17", "maturityDate": "2026-12-24", "counterparty": "Bank of Japan", "amount": 2000000.0},
    ]
    WALCL = (6747704, 6743031, 6747560, 6755639, 6753604, 6745635, 6748145, 6758867, 6741452, 6732044, 6737773, 6743107, 6749679)

    def _fetcher(self, swaps: list[dict]):
        def rate(kind: str, pct: float, p99: float) -> dict:
            return {"refRates": [{"effectiveDate": "2026-12-21", "type": kind, "percentRate": pct, "percentPercentile99": p99}]}

        last = dt.date(2026, 12, 16)
        hy_days = [(dt.date(2026, 12, 21) - dt.timedelta(days=i)).isoformat() for i in range(20, -1, -1)]
        fred = {
            "WALCL": [((last - dt.timedelta(weeks=12 - i)).isoformat(), v) for i, v in enumerate(self.WALCL)],  # 百萬美元
            "WTREGEN": [("2026-11-04", 957175), ("2026-12-16", 849676)],  # 百萬美元
            "RRPONTSYD": [("2026-11-04", 0.225), ("2026-12-16", 9.871)],  # 十億美元
            "WLCFLPCL": [("2026-12-16", 8921)],  # 百萬美元
            "IORB": [("2026-12-21", 4.15)],  # 以下皆為百分比
            "DCPF3M": [("2026-12-17", 4.32)],
            "DTB3": [("2026-12-17", 4.29)],
            "BAMLH0A0HYM2": [(d, 3.63 if i == 0 else 3.57) for i, d in enumerate(hy_days)],
            "BAMLC0A0CM": [("2026-12-21", 0.96)],
        }

        def fetch(url: str, timeout: float = 8.0) -> bytes:
            if "series_id=" in url:
                sid = url.split("series_id=")[1].split("&")[0]
                body: dict = {"observations": [{"date": d, "value": str(v)} for d, v in fred[sid]]}
            elif "/sofr/" in url:
                body = rate("SOFR", 4.17, 4.24)
            elif "/tgcr/" in url:
                body = rate("TGCR", 4.14, 4.2)
            elif "/rp/" in url:
                body = {"repo": {"operations": [{"operationDate": "2026-12-22", "totalAmtAccepted": 2000000}]}}  # 美元
            elif "/fxs/" in url:
                body = {"fxSwaps": {"operations": swaps}}  # 美元
            else:
                raise AssertionError(f"未預期的端點：{url}")
            return json.dumps(body).encode("utf-8")
        return fetch

    def test_cb_swaps_match_fred_swpt(self) -> None:
        raw = json.dumps({"fxSwaps": {"operations": self.SWAPS_1209}}).encode("utf-8")
        swpt_musd = 114.0  # FRED SWPT 2026-12-16，官方單位為百萬美元
        self.assertAlmostEqual(parse_nyfed_cb_swaps_json(raw)["cb_swap_usd_bn"], swpt_musd / 1000.0, places=4)

    def test_every_scored_series_lands_in_declared_unit(self) -> None:
        snap = sync_usd_plumbing_telemetry(out_path=None, fetcher=self._fetcher(self.SWAPS_1216))
        self.assertEqual(snap["sync_errors"], {})
        expected = {
            "net_liquidity": {"walcl_usd_bn": 6749.68, "tga_usd_bn": 849.68, "rrp_usd_bn": 9.87, "net_liquidity_usd_bn": 5890.13,
                              "change_6w_usd_bn": 99.39, "change_6w_pct": 1.716, "credit_impulse_2nd_deriv_pct": 0.016},
            "repo_plumbing": {"sofr_iorb_bps": 2.0, "sofr_tail_bps": 7.0, "sofr_tgcr_bps": 3.0, "srf_takeup_usd_bn": 0.002,
                              "cb_swap_usd_bn": 0.3485, "discount_window_usd_bn": 8.921},
            "credit_collateral": {"cp_tbill_spread_bps": 3.0, "hy_oas_bps": 357.0, "hy_oas_20d_chg_bps": -6.0, "ig_oas_bps": 96.0},
        }
        for block, fields in expected.items():
            for name, want in fields.items():
                self.assertAlmostEqual(snap[block][name], want, places=4, msg=f"{block}.{name}")
        sc = score_usd_plumbing(snap, today=self.TODAY)
        self.assertEqual(sc["stress_score_0_100"], 0.0)
        self.assertEqual(sc["breached_layers"], [])
        self.assertEqual(sc["plumbing_regime"], "NORMAL")

    def test_large_swap_usage_still_scores(self) -> None:
        """修正單位後門檻仍有作用：50 億與 200 億美元（>= 5／>= 20 十億）分別加 7 與 15 分。"""
        for usd, points in ((4_900_000_000, 0.0), (5_000_000_000, 7.0), (20_000_000_000, 15.0)):
            snap = sync_usd_plumbing_telemetry(out_path=None, fetcher=self._fetcher([{**self.SWAPS_1216[0], "amount": usd}]))
            self.assertEqual(score_usd_plumbing(snap, today=self.TODAY)["stress_score_0_100"], points, usd)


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
            parse_observations,
            parse_ofr_fsi_csv,
            parse_treasury_tic_mfh_text,
            parse_bis_eer_csv,
            parse_defillama_stablecoins_json,
        ]
        for fn in parsers:
            for payload in HOSTILE_PAYLOADS:
                res = fn(payload)
                self.assertIsNotNone(res)

    def test_v17_redteam_freshness_no_drop_atomic_and_stress_consistency(self) -> None:
        import sqlite3
        from types import SimpleNamespace
        from holdings.global_forecast import simulate_macro_stress_matrix
        from holdings.regime_falsification_engine import FX_MAX_AGE, PLUMBING_MAX_AGE, compute_snapshot_freshness

        # 1. 新鮮度稽核：超過 7 天標記 stale_warning=True；當日 live 標記 False
        def _snap(max_age: dict, day: str) -> dict:
            return {k: {"date": day, "status": "live"} for k in max_age}

        fx, chain = _snap(FX_MAX_AGE, "2026-12-20"), {"date": "2026-12-20", "status": "live"}
        fresh_snap = _snap(PLUMBING_MAX_AGE, "2026-12-20")
        # 只有一個區塊過期也要警示，不能被其他新區塊蓋掉
        old_snap = {**fresh_snap, next(iter(PLUMBING_MAX_AGE)): {"date": "2026-08-01", "status": "live"}}
        f_old = compute_snapshot_freshness(old_snap, fx, chain, today=dt.date(2026, 12, 21))
        self.assertTrue(f_old["stale_warning"])
        self.assertGreater(f_old["max_age_days"], 7)
        f_ok = compute_snapshot_freshness(fresh_snap, fx, chain, today=dt.date(2026, 12, 21))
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
        """v23 紅隊回歸：NaN 總經輸入與 TXO 快照接線（executive_brief 相關段落未併，不在此測）。"""
        import tempfile
        from holdings.global_forecast import classify_global_macro_regime
        from holdings.dealer_microstructure_engine import parse_taifex_txo_lines, score_dealer_microstructure
        from holdings.regime_falsification_engine import load_v15_monetary_microstructure_bundle

        # 6. NaN 總經輸入不得靜默掉進 goldilocks_expansion 且須標記 degraded_signals
        reg_nan = classify_global_macro_regime({"us10y": float("nan"), "vix3m": 0.0})
        self.assertIn("us10y", reg_nan.get("degraded_signals") or [])
        self.assertNotEqual(reg_nan["signals"]["us10y"], float("nan"))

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

            (td_p / "txo_gex_latest.json").write_text(json.dumps({"date": "2026-12-18", "net_gex_twd_bn": -25.0, "spot": 23000.0, "zero_gamma_level": 23500.0}), encoding="utf-8")
            bun = load_v15_monetary_microstructure_bundle(data_dir=td_p, today=dt.date(2026, 12, 21))
            dm_c = bun["pillar_9"]["components"]["dealer_microstructure"]
            self.assertEqual(dm_c["txo_gex_source"], "live_options_gex")
            self.assertEqual(dm_c["txo_gex"]["net_gex_twd_bn"], -25.0)


    def test_v24_core_and_macro_red_team_regressions(self) -> None:
        """v24 紅隊回歸：核心估值/基本面/路由與六大總經/供應鏈遙測模組 11 項修復驗證。"""
        import math
        from holdings import fundamentals as F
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
            "cbls": {"operations": [{"operationDate": "2026-12-18", "amount": 500000000}]}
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

        # 12. Round-3 紅隊修補驗證：NaN two_segment、畸形 circulating/included/ofr_fsi/ECB/Polymarket/UIP Overflow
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





if __name__ == "__main__":
    unittest.main()
