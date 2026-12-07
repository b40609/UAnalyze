"""美股一線實戰派策略模組（holdings.us_strategies）離線不變量與防前視回歸測試（100% 離線 :memory:）。"""

from __future__ import annotations

import ast
import datetime as dt
import io
import json
import math
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import us_strategies as us
from holdings import us_universe as uu


def _make_calendar_dates(start_iso: str, count: int) -> list[str]:
    cur = dt.date.fromisoformat(start_iso)
    out: list[str] = []
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += dt.timedelta(days=1)
    return out


class TestUsStrategiesInvariants(unittest.TestCase):
    def test_01_no_lookahead_and_t1_open_two_leg_split_and_tom_full_month(self) -> None:
        """驗證：1) 竄改未來價格零影響歷史權重；2) t1_open 精確拆分隔夜與盤中兩段；3) TOM 涵蓋完整月底與月初。"""
        dates = _make_calendar_dates("2021-01-04", 360)
        closes = [100.0 * (1.0 + 0.0008 * i + 0.03 * math.sin(i / 7.0)) for i in range(360)]
        opens = [c * 0.996 for c in closes]
        highs = [c * 1.015 for c in closes]
        lows = [c * 0.985 for c in closes]
        lows[280] = closes[280] * 0.999
        highs[280] = closes[280] * 1.03

        bars_a = us.PriceBars("SYN", dates, closes, opens=opens, highs=highs, lows=lows)
        closes_b = closes[:300] + [c * 0.25 for c in closes[300:]]
        opens_b = opens[:300] + [o * 0.25 for o in opens[300:]]
        highs_b = highs[:300] + [h * 0.25 for h in highs[300:]]
        lows_b = lows[:300] + [lo * 0.25 for lo in lows[300:]]
        bars_b = us.PriceBars("SYN", dates, closes_b, opens=opens_b, highs=highs_b, lows=lows_b)

        self.assertEqual(
            us.weights_carver_ewmac_vol(bars_a.closes)[:300],
            us.weights_carver_ewmac_vol(bars_b.closes)[:300],
        )
        self.assertEqual(
            us.weights_quantitativo_ibs(bars_a)[:300],
            us.weights_quantitativo_ibs(bars_b)[:300],
        )

        # Verify TOM hits both month-end (>= 23rd) and month-start (first 2 trading days)
        w_tom = us.weights_turn_of_month(dates[:60])
        late_hits = [d for d, w in zip(dates[:60], w_tom, strict=False) if int(d[8:10]) >= 23 and w == 1.0]
        early_hits = [d for d, w in zip(dates[:60], w_tom, strict=False) if int(d[8:10]) <= 4 and w == 1.0]
        self.assertGreater(len(late_hits), 3)
        self.assertGreater(len(early_hits), 2)

        # Verify t1_open exact 2-leg arithmetic (overnight uses prev_w, intraday uses target_weights[i-1])
        mini_bars = us.PriceBars(
            "MINI",
            ["2024-01-02", "2024-01-03", "2024-01-04"],
            closes=[100.0, 100.0, 110.0],
            opens=[100.0, 100.0, 105.0],
        )
        # Signal jumps from 0.0 on day 0 to 1.0 on day 1 close -> executed at day 2 open (105.0 -> 110.0)
        # Overnight (100 -> 105, +5%) has prev_w=0.0; Intraday (105 -> 110, +4.7619%) has held_w=1.0
        res_open = us.evaluate_weight_series(
            mini_bars, [0.0, 1.0, 1.0], execution="t1_open", cost_one_way=0.0, cash_rf_annual=0.0, start_idx=2
        )
        self.assertAlmostEqual(res_open["final_mult"], 110.0 / 105.0, places=5)

    def test_02_alpha_architect_fip_id_is_more_negative_for_smooth_trend(self) -> None:
        """相同 12-1M 漲幅下，溫水煮青蛙（每日小漲）之資訊離散度 ID 必須顯著小於（更負）單日暴漲股。"""
        smooth = [100.0]
        for i in range(1, 260):
            smooth.append(smooth[-1] * (1.0 + (0.0015 if i <= 238 else 0.0)))
        target_ratio = smooth[259 - 21] / smooth[259 - 252]

        jumpy = [100.0]
        for i in range(1, 260):
            r = (-0.0005 if i not in (100, 150) else 0.25) if i <= 238 else 0.0
            jumpy.append(jumpy[-1] * (1.0 + r))
        fix = target_ratio / (jumpy[238] / jumpy[7])
        for i in range(238, 260):
            jumpy[i] *= fix

        m_smooth = us.calc_fip_metrics(smooth, 259)
        m_jumpy = us.calc_fip_metrics(jumpy, 259)
        assert m_smooth is not None and m_jumpy is not None
        self.assertAlmostEqual(m_smooth[0], m_jumpy[0], places=5)
        self.assertLess(m_smooth[1], m_jumpy[1] - 0.5)

    def test_03_spring_3day_rule_and_merton_leaps_dividend_adjustment(self) -> None:
        """SPRING 3 日規則過濾單日假跌破；Merton 股息率 q > 0 時買權價格低於 q = 0，且崩盤時 LEAPS 封頂損失。"""
        self.assertLess(
            us.bs_call_price(100.0, 80.0, 1.0, 0.03, 0.20, div_yield=0.02),
            us.bs_call_price(100.0, 80.0, 1.0, 0.03, 0.20, div_yield=0.0),
        )
        dates = _make_calendar_dates("2020-01-02", 420)
        vals: list[float] = []
        px = 100.0
        for i in range(420):
            if i in (280, 320, 360):
                vals.append(px * 0.85)
            else:
                px *= 1.0006
                vals.append(px)
        r_1d = us.simulate_dual_momentum_taa(dates, {"SP": vals}, spring_confirm_days=1, sma_len=100, mom_lookback=100, start_idx=120)
        r_3d = us.simulate_dual_momentum_taa(dates, {"SP": vals}, spring_confirm_days=3, sma_len=100, mom_lookback=100, start_idx=120)
        self.assertLessEqual(r_3d["rebalances"], r_1d["rebalances"])

        crash_closes = [100.0 * (1.001 ** i) for i in range(270)]
        for _ in range(180):
            crash_closes.append(crash_closes[-1] * 0.993)
        crash_bars = us.PriceBars("CRASH", _make_calendar_dates("2018-01-02", len(crash_closes)), crash_closes)
        bh_res = us.evaluate_weight_series(crash_bars, [1.0] * len(crash_closes), execution="t1_close", start_idx=260)
        leaps_res = us.simulate_deep_itm_leaps_replacement(crash_closes, div_yield_annual=0.018, start_idx=260)
        self.assertGreater(leaps_res["mdd_pct"], bh_res["mdd_pct"] + 15.0)

    def test_04_pit_end_date_exclusive_and_true_weight_drift_without_free_rebalance(self) -> None:
        """B1 & B2 回歸測試：1) d == end_date 嚴格排除不買入；2) 非調倉日權重隨漲跌真實漂移（無免費再平衡）。"""
        dates = _make_calendar_dates("2022-01-03", 340)
        rebal_day = dates[260]
        # B1: OUT has higher daily return (+0.4%) than IN (+0.1%), but OUT's end_date == rebal_day (first absent day)
        out_closes = [100.0 * (1.004 ** i) for i in range(340)]
        in_closes = [100.0 * (1.001 ** i) for i in range(340)]
        bars_b1 = {
            "OUT": us.PriceBars("OUT", dates, out_closes),
            "IN": us.PriceBars("IN", dates, in_closes),
        }
        pit_b1 = {
            "OUT": [(dates[0], rebal_day)],
            "IN": [(dates[0], "9999-12-31")],
        }
        res_b1 = us.simulate_pit_fip_momentum_rotation(
            dates,
            pit_b1,
            bars_b1,
            top_n=1,
            rebal_every_days=100,
            use_fip_quality=False,
            require_stage2=False,
            max_single_weight=1.0,
            cost_one_way=0.0,
            cash_rf_annual=0.0,
            start_date=rebal_day,
            end_date=dates[270],
        )
        # Rebalance signal on index 260 close -> opens=None safely falls back to index 261 close (zero T+0 lookahead),
        # holding IN (+0.1%/day) across indices 262..270 (9 days), never OUT (+0.4%/day)
        expected_in_mult = 1.001 ** 9
        wrong_out_mult = 1.004 ** 9
        self.assertAlmostEqual(res_b1["final_mult"], expected_in_mult, places=4)
        self.assertGreater(abs(res_b1["final_mult"] - wrong_out_mult), 0.02)

        # B2: UP (+1%/day) and FLAT (0%/day) equally weighted (50%/50%) held for 60 days without rebalance
        up_closes = [100.0 * (1.002 ** i) if i <= 260 else 100.0 * (1.002 ** 260) * (1.01 ** (i - 260)) for i in range(325)]
        flat_closes = [100.0 * (1.001 ** i) if i <= 260 else 100.0 * (1.001 ** 260) for i in range(325)]
        bars_b2 = {
            "UP": us.PriceBars("UP", dates[:325], up_closes),
            "FLAT": us.PriceBars("FLAT", dates[:325], flat_closes),
        }
        pit_b2 = {
            "UP": [(dates[0], "9999-12-31")],
            "FLAT": [(dates[0], "9999-12-31")],
        }
        res_b2 = us.simulate_pit_fip_momentum_rotation(
            dates[:325],
            pit_b2,
            bars_b2,
            top_n=2,
            rebal_every_days=200,
            use_fip_quality=False,
            require_stage2=False,
            max_single_weight=0.5,
            cost_one_way=0.0,
            cash_rf_annual=0.0,
            start_date=dates[260],
            end_date=dates[320],
        )
        # Day 260 is cash (1.0); entered at day 261 open (= day 260 close when opens=None? Wait: opens=None uses closes[261],
        # so overnight 260->261 is earned on entry if opens is None? No: o_px = closes[261], so entry is at close[261], holds 59 days 261->320!
        # Let's supply explicit opens = prev_close so entry at day 261 open captures full 60 days (261..320)!
        bars_b2_open = {
            "UP": us.PriceBars("UP", dates[:325], up_closes, opens=[up_closes[0], *up_closes[:-1]]),
            "FLAT": us.PriceBars("FLAT", dates[:325], flat_closes, opens=[flat_closes[0], *flat_closes[:-1]]),
        }
        res_b2_open = us.simulate_pit_fip_momentum_rotation(
            dates[:325],
            pit_b2,
            bars_b2_open,
            top_n=2,
            rebal_every_days=200,
            use_fip_quality=False,
            require_stage2=False,
            max_single_weight=0.5,
            cost_one_way=0.0,
            cash_rf_annual=0.0,
            start_date=dates[260],
            end_date=dates[320],
        )
        true_buy_hold_60d = 0.5 * (1.01 ** 60) + 0.5 * 1.0
        daily_rebal_wrong_60d = (1.005) ** 60
        self.assertAlmostEqual(res_b2_open["final_mult"], true_buy_hold_60d, places=4)
        self.assertGreater(abs(res_b2_open["final_mult"] - daily_rebal_wrong_60d), 0.04)
        self.assertIsNotNone(res_b2)

    def test_05_cli_and_qc_ast_offline(self) -> None:
        """CLI --run-benchmarks / --run-pit / --emit-qc 離線執行與 AST 檢查。"""
        tree = ast.parse(us.emit_quantconnect_web_algorithm())
        self.assertTrue(any(isinstance(n, ast.ClassDef) for n in tree.body))

        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "test_us.db"
            conn = uu.connect(db_p)
            try:
                ds = _make_calendar_dates("2020-01-02", 320)
                for i, d in enumerate(ds):
                    conn.execute(
                        "INSERT OR REPLACE INTO us_benchmarks (series, d, value, source_url, fetched_at) VALUES (?,?,?,?,?)",
                        ("SP500TR", d, 100.0 * (1.0005 ** i), "test", "2026-12-07"),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO us_benchmarks (series, d, value, source_url, fetched_at) VALUES (?,?,?,?,?)",
                        ("XNDX", d, 100.0 * (1.0008 ** i), "test", "2026-12-07"),
                    )
                conn.commit()
            finally:
                conn.close()

            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(us.main(["--run-benchmarks", "--db", str(db_p)]), 0)
            self.assertIn("ROB_CARVER_EWMAC_VOL18_SP500", json.loads(buf.getvalue()))

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                self.assertEqual(us.main(["--run-pit", "--db", str(db_p)]), 0)
            self.assertEqual(json.loads(buf2.getvalue())["status"], "insufficient_local_us_prices")

    def test_06_dual_source_tiingo_priority_carver_ibs_combo_and_pit_suite(self) -> None:
        """驗證：1) Carver+IBS 正交合體零前視且嚴格 <= 1.0x；2) 雙源同日 tiingo 優先；3) --run-pit 輸出 FIP/RS、-30% 壓測與 survivorship_check。"""
        dates = _make_calendar_dates("2021-01-04", 340)
        closes = [100.0 * (1.0007 ** i) for i in range(340)]
        opens = [c * 0.998 for c in closes]
        highs = [c * 1.012 for c in closes]
        lows = [c * 0.988 for c in closes]
        # 製造一個多頭回檔超賣日觸發 IBS < 0.15
        closes[290] = closes[289] * 0.985
        lows[290] = closes[290] * 0.999
        highs[290] = closes[289] * 1.01

        bars_full = us.PriceBars("SPY", dates, closes, opens=opens, highs=highs, lows=lows)
        bars_shock = us.PriceBars(
            "SPY",
            dates,
            closes[:310] + [c * 0.4 for c in closes[310:]],
            opens=opens[:310] + [o * 0.4 for o in opens[310:]],
            highs=highs[:310] + [h * 0.4 for h in highs[310:]],
            lows=lows[:310] + [lo * 0.4 for lo in lows[310:]],
        )
        w_combo_a = us.weights_carver_ibs_combo(bars_full, target_vol=0.16, max_leverage=1.0)
        w_combo_b = us.weights_carver_ibs_combo(bars_shock, target_vol=0.16, max_leverage=1.0)
        self.assertEqual(w_combo_a[:310], w_combo_b[:310])
        self.assertTrue(all(0.0 <= w <= 1.0 for w in w_combo_a))
        self.assertAlmostEqual(w_combo_a[290], 1.0)

        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "dual_us.db"
            conn = uu.connect(db_p)
            try:
                for i, d in enumerate(dates):
                    conn.execute(
                        "INSERT INTO us_benchmarks VALUES (?,?,?,?,?)",
                        ("SP500TR", d, closes[i], "test", "2026-12-08"),
                    )
                    conn.execute(
                        "INSERT INTO us_benchmarks VALUES (?,?,?,?,?)",
                        ("XNDX", d, closes[i] * 1.05, "test", "2026-12-08"),
                    )
                    conn.execute(
                        "INSERT INTO us_prices VALUES (?,?,?,?,?,?,?,?,?,?,'yahoo','SPY','2026-12-08')",
                        ("SPY", d, opens[i], highs[i], lows[i], closes[i], closes[i], 1000.0, 0.0, 1.0),
                    )
                    conn.execute(
                        "INSERT INTO us_prices VALUES (?,?,?,?,?,?,?,?,?,?,'yahoo','QQQ','2026-12-08')",
                        ("QQQ", d, opens[i], highs[i], lows[i], closes[i], closes[i], 1000.0, 0.0, 1.0),
                    )

                syms = [f"S{k:02d}" for k in range(12)]
                uu.store_index(
                    conn,
                    "NDX",
                    [
                        (dates[0], syms, None, "src1", "2026-12-08"),
                        (dates[300], syms[:-1], None, "src2", "2026-12-08"),  # S11 於 dates[300] 被剔除
                    ],
                )
                for k, sym in enumerate(syms):
                    src = "tiingo" if sym == "S11" else "yahoo"
                    max_i = 305 if sym == "S11" else len(dates)
                    for i in range(max_i):
                        px = 50.0 * ((1.0008 + k * 0.00005) ** i)
                        conn.execute(
                            "INSERT INTO us_prices VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (sym, dates[i], px * 0.999, px * 1.01, px * 0.99, px, px, 500.0, 0.0, 1.0, src, sym, "2026-12-08"),
                        )
                conn.commit()
            finally:
                conn.close()

            # 驗證單表內若透過自訂查詢存在同日雙源，load_us_price_bars 嚴格以 tiingo 優先
            mem = sqlite3.connect(":memory:")
            mem.execute(
                "CREATE TABLE us_prices (symbol TEXT, d TEXT, open REAL, high REAL, low REAL, close REAL, adj_close REAL, source TEXT)"
            )
            mem.execute("INSERT INTO us_prices VALUES ('DUP','2024-01-02',10,11,9,10,10,'yahoo')")
            mem.execute("INSERT INTO us_prices VALUES ('DUP','2024-01-02',50,55,45,50,50,'tiingo')")
            dup_bars = us.load_us_price_bars(mem, "DUP")
            assert dup_bars is not None
            self.assertEqual(dup_bars.closes, [50.0])
            mem.close()

            buf_bm = io.StringIO()
            with redirect_stdout(buf_bm):
                self.assertEqual(us.main(["--run-benchmarks", "--db", str(db_p)]), 0)
            bm_out = json.loads(buf_bm.getvalue())
            self.assertIn("SPY_QUANTITATIVO_IBS", bm_out)
            self.assertIn("SPY_CARVER_IBS_COMBO_1X", bm_out)
            self.assertIn("QQQ_CARVER_IBS_COMBO_1X", bm_out)

            buf_pit = io.StringIO()
            with redirect_stdout(buf_pit):
                self.assertEqual(us.main(["--run-pit", "--index", "NDX", "--start", dates[260], "--db", str(db_p)]), 0)
            pit_out = json.loads(buf_pit.getvalue())
            self.assertEqual(pit_out["status"], "ok")
            self.assertIn("fip_rotation", pit_out)
            self.assertIn("fip_rotation_haircut_30pct", pit_out)
            self.assertIn("rs_rotation", pit_out)
            self.assertIn("rs_rotation_haircut_30pct", pit_out)
            self.assertIn("NDX", pit_out["survivorship_check"])
            self.assertEqual(pit_out["survivorship_check"]["NDX"]["removed"], 1)
            self.assertEqual(pit_out["survivorship_check"]["NDX"]["found"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
