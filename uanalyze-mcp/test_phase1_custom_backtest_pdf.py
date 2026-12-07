"""Phase 1 離線單元與回歸測試：開放式防誤讀回測原語（strategy_spec.py）＋ 原生向量 PDF 引擎（pdf_export.py）。

100% 離線執行（:memory: 與 TemporaryDirectory，零網路、零觸碰 private/ 正式資料）。
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import debate as db_mod
from holdings import pdf_export as pdf_mod
from holdings import sim_engine as sim_mod
from holdings import strategy_spec as ss_mod
from holdings.store import Store


def _build_synthetic_crash_store() -> Store:
    """建構含 6 檔台股 × 360 交易日、2 次模擬 V 轉急殺與 1 次漲停一字鎖死之純離線測試庫。"""
    st = Store(":memory:")
    codes = [("2330", "sii", "台積電"), ("3017", "sii", "奇鋐"), ("3324", "otc", "雙鴻"),
             ("2382", "sii", "廣達"), ("2454", "sii", "聯發科"), ("2603", "sii", "長榮")]
    st.upsert("names", [{"code": c, "market": m, "name": n} for c, m, n in codes] + [{"code": "0050", "market": "sii", "name": "元大台灣50"}])

    d = dt.date(2024, 1, 2)
    tdays: list[str] = []
    while len(tdays) < 360:
        if d.weekday() < 5:
            tdays.append(d.isoformat())
        d += dt.timedelta(days=1)

    mq_rows: list[dict] = []
    ms_rows: list[dict] = []
    # 在第 90~96 日與第 240~246 日安排兩次全市場急殺 V 轉，第 97 日讓 3017 一字漲停鎖死驗證鎖死防呆
    base_px = {"2330": 600.0, "3017": 400.0, "3324": 350.0, "2382": 220.0, "2454": 900.0, "2603": 150.0}
    p0050 = 140.0
    cur_px = dict(base_px)
    short_bal = 350000.0

    for i, iso in enumerate(tdays):
        in_crash = (90 <= i <= 95) or (240 <= i <= 245)
        in_rebound = (96 <= i <= 110) or (246 <= i <= 260)
        if in_crash:
            short_bal -= 30000.0
        elif in_rebound:
            short_bal += 5000.0
        else:
            short_bal = max(250000.0, short_bal + (1500.0 if i % 2 == 0 else -1000.0))
        ms_rows.append({"date": iso, "sii_short_shares": short_bal, "sii_margin_amt": 250000.0, "src": "mock"})

        r0050 = -0.045 if in_crash else (0.022 if in_rebound else 0.0012)
        p0050 *= (1.0 + r0050)
        mq_rows.append({
            "code": "0050", "date": iso, "market": "sii",
            "open": round(p0050 * 0.998, 2), "high": round(p0050 * 1.005, 2),
            "low": round(p0050 * 0.995, 2), "close": round(p0050, 2), "volume": 12000.0, "src": "mock",
        })

        for idx_c, (code, mkt, _nm) in enumerate(codes):
            prev = cur_px[code]
            if in_crash:
                ret = -0.058 - (idx_c % 2) * 0.006
            elif in_rebound:
                ret = 0.038 + (idx_c % 3) * 0.005
            else:
                ret = 0.0015 if (i + idx_c) % 3 != 0 else -0.0018
            cl = round(max(10.0, prev * (1.0 + ret)), 2)
            # 第 96 日（第 95 日首次訊號次日開盤）讓 3017 一字漲停鎖死（open == low >= prev * 1.095），驗證鎖死禁買
            if i == 96 and code == "3017":
                cl = round(prev * 1.099, 2)
                op, hi, lo = cl, cl, cl
                vol = 300.0
            else:
                op = round(prev * (1.0 + ret * 0.35), 2)
                hi = round(max(op, cl) * 1.012, 2)
                lo = round(min(op, cl) * 0.988, 2)
                # 急殺尾段縮量（符合 vol_ratio < 0.95）
                vol = 600.0 if (i in (95, 96, 245, 246)) else (1800.0 + idx_c * 200.0)
            cur_px[code] = cl
            mq_rows.append({
                "code": code, "date": iso, "market": mkt,
                "open": op, "high": hi, "low": lo, "close": cl, "volume": vol, "src": "mock",
            })

    st.upsert("market_quotes", mq_rows)
    st.upsert("market_stats", ms_rows)
    return st


class TestTypedSpecAndEcho(unittest.TestCase):
    def test_unit_conflict_and_execution_semantics_fail_closed(self):
        # 1. 融券張數誤宣告為千元（thousand_twd）必被 fail-closed 攔截
        with self.assertRaises(ValueError) as ctx1:
            ss_mod.ConditionSpec(
                name="大盤融券餘額60日增減",
                scope="market",
                metric="market_short_chg_60d",
                operator="<",
                threshold=-114333.0,
                unit="thousand_twd",
            )
        self.assertIn("lots", str(ctx1.exception))

        # 2. 成交金額誤宣告為張（lots）必被攔截
        with self.assertRaises(ValueError):
            ss_mod.ConditionSpec(
                name="20日均成交金額",
                scope="stock",
                metric="avg_turnover_20d_m",
                operator=">=",
                threshold=15.0,
                unit="lots",
            )

        # 3. 未授權之同日收盤偷看（same_close）必被攔截
        with self.assertRaises(ValueError):
            ss_mod.CustomStrategySpec(name="前視測試", exec_timing="same_close")

        # 4. 固定持有天數模式缺 holding_days 必被攔截；條件觸發出場卻誤填 holding_days=1 必被攔截
        with self.assertRaises(ValueError):
            ss_mod.CustomStrategySpec(name="缺持有天數", exit_mode="fixed_holding_days")
        with self.assertRaises(ValueError):
            ss_mod.CustomStrategySpec(name="語意衝突", exit_mode="rule_triggered_next_open", holding_days=1)

    def test_spec_echo_deterministic_and_float32_overfit_warning(self):
        spec = ss_mod.CustomStrategySpec(
            name="超跌縮量四條件檢驗",
            start_date="2024-03-01",
            exec_timing="next_open",
            exit_mode="rule_triggered_next_open",
            exit_rule_description="BIAS10 > 8%（收盤觸發次日開盤出）",
            stop_loss_pct=15.0,
            conditions=(
                ss_mod.ConditionSpec("成交量比", "stock", "vol_ratio_3d", "<", 0.9500000476837158, "ratio", 3),
                ss_mod.ConditionSpec("距10日高點", "stock", "dist_from_high_10d", "<", -22.23499870300293, "pct", 10),
                ss_mod.ConditionSpec("大盤融券60日增減", "market", "market_short_chg_60d", "<", -114333.0, "lots", 60),
            ),
        )
        echo = ss_mod.format_spec_echo(spec)
        md = echo["markdown"]
        self.assertIn("非隔日強制平倉", md)
        self.assertIn("張", md)
        self.assertIn("FLOAT32_TREE_SPLIT", md)
        self.assertIn("NO_TIME_STOP", md)
        self.assertIn("LOW_TRIALS_COMPLEX_SPEC", md)
        db_mod.assert_clean_debate(md)


class TestPanelOpsAndBacktestPrimitives(unittest.TestCase):
    def test_panel_ops_no_lookahead_and_accuracy(self):
        arr = np.array([[10.0, 20.0], [12.0, 18.0], [15.0, 16.0], [14.0, 22.0], [18.0, 20.0]])
        with self.assertRaises(ValueError):
            ss_mod.shift(arr, -1)
        rm = ss_mod.rolling_mean(arr, 3)
        self.assertTrue(math.isnan(rm[1, 0]))
        self.assertAlmostEqual(rm[2, 0], (10.0 + 12.0 + 15.0) / 3.0, places=6)
        rmx = ss_mod.rolling_max(arr, 3, shift_days=1, min_valid=3)
        self.assertTrue(math.isnan(rmx[2, 0]))
        # index 3 往前 3 日（0,1,2）最大為 15.0（絕不偷看 index 3 之值）
        self.assertAlmostEqual(rmx[3, 0], 15.0, places=6)
        rp = ss_mod.rolling_range_pos(np.array([100.0, 90.0, 80.0, 95.0, 90.0]), 5)
        self.assertAlmostEqual(rp[4], 50.0, places=6)

    def test_custom_signals_weights_event_study_and_declarative(self):
        st = _build_synthetic_crash_store()
        try:
            panel = sim_mod.load_market_panel(st, start_date="2024-02-01", use_cache=False, include_ohlc=True)
            self.assertTrue(panel.has_ohlc)
            self.assertIsNotNone(panel.open_locked_up)

            tri_obs = ss_mod.observed_tri(panel)
            c1 = ss_mod.vol_ratio(ss_mod.observed_volume(panel), 3) < 0.95
            c2 = ss_mod.dist_from_high_pct(tri_obs, panel.adj_high, 10, shift_days=1) < -15.0
            exit_b = ss_mod.bias_pct(tri_obs, 10) > 6.0

            spec = ss_mod.CustomStrategySpec(
                name="合成急殺縮量反彈策略",
                start_date="2024-03-01",
                exec_timing="next_open",
                exit_mode="rule_triggered_next_open",
                exit_rule_description="BIAS10 > 6%",
                stop_loss_pct=15.0,
                max_slots=4,
                compare_slots=(4, 6),
                n_trials_assumed=10,
                conditions=(
                    ss_mod.ConditionSpec("縮量比", "stock", "vol_ratio_3d", "<", 0.95, "ratio", 3),
                    ss_mod.ConditionSpec("距10日高點", "stock", "dist_from_high_10d", "<", -15.0, "pct", 10),
                ),
            )
            res = ss_mod.run_custom_signals(
                panel,
                c1 & c2,
                spec,
                exit_mask=exit_b,
                funnel_steps=[("C1 縮量", c1), ("C2 距10日高 < -15%", c2)],
                n_boot=500,
            )
            self.assertGreater(res["trade_stats"]["n"], 0)
            self.assertGreaterEqual(res["trade_stats"]["skipped_limit_up"], 1, "第 96 日 3017 一字漲停鎖死應被跳過")
            self.assertEqual(len(res["funnel_trace"]), 3)
            self.assertGreaterEqual(res["cluster_bootstrap"]["n_clusters"], 2)
            self.assertIn("slots_4", res["portfolios"])
            self.assertIn("slots_6", res["portfolios"])
            self.assertIn("deflated_sharpe", res["stat_guard"])
            self.assertIn("min_trl_months", res["stat_guard"])
            db_mod.assert_clean_debate(res["verdict_summary"])

            # 測試原語 2：run_custom_weights
            rebal_m = np.zeros(len(panel.dates), dtype=bool)
            rebal_m[40::20] = True
            w_mat = ss_mod.signal_to_weights(np.isfinite(panel.close), top_n=3, rebalance_mask=rebal_m)
            spec_w = ss_mod.CustomStrategySpec(
                name="等權前3檔月換倉",
                start_date="2024-03-01",
                exec_timing="next_close",
                exit_mode="rebalance_weights",
            )
            res_w = ss_mod.run_custom_weights(panel, w_mat, spec_w)
            self.assertGreater(res_w["metrics"]["rebalance_count"], 5)
            self.assertIn("deflated_sharpe", res_w["stat_guard"])
            self.assertIsNotNone(res_w["cost_stress_2x"])

            # 測試原語 3：run_custom_event_study
            ev = ss_mod.run_custom_event_study(panel, c1 & c2, spec, horizons=(1, 5, 20), cooldown_days=5)
            self.assertGreater(ev["total_dedup_events"], 0)
            self.assertIn("T+20", ev["horizons"])

            # 測試宣告式 JSON 規格執行器
            decl_dict = {
                "name": "宣告式縮量急殺",
                "start_date": "2024-03-01",
                "exec_timing": "next_open",
                "exit_mode": "rule_triggered_next_open",
                "stop_loss_pct": 15.0,
                "max_slots": 4,
                "compare_slots": [4],
                "conditions": [
                    {"name": "縮量", "scope": "stock", "metric": "vol_ratio_3d", "operator": "<", "threshold": 0.95, "unit": "ratio"},
                    {"name": "急殺", "scope": "stock", "metric": "dist_from_high_10d", "operator": "<", "threshold": -15.0, "unit": "pct"},
                ],
                "exit_conditions": [
                    {"name": "正乖離出場", "scope": "stock", "metric": "bias_10d", "operator": ">", "threshold": 6.0, "unit": "pct"},
                ],
            }
            res_d = ss_mod.run_declarative_spec(st, decl_dict, panel=panel, n_boot=300)
            self.assertEqual(res_d["trade_stats"]["n"], res["trade_stats"]["n"])

            # 驗證 pdf_export 為 custom_signals 與 custom_weights 產出合規 HTML 與向量 SVG
            html_tg = pdf_mod.build_backtest_print_html(res, mode="telegram_2page")
            self.assertIn("<svg", html_tg)
            self.assertIn("page-break", html_tg)
            self.assertIn("Spec Echo", html_tg)
            pdf_mod.assert_pdf_content_safe(html_tg)

            html_w = pdf_mod.build_backtest_print_html(res_w, mode="committee_full")
            self.assertIn("<svg", html_w)
            pdf_mod.assert_pdf_content_safe(html_w)
        finally:
            st.db.close()


class TestPdfExportGuardsAndBridge(unittest.TestCase):
    def test_pdf_safety_guards_reject_broken_assets_latex_and_banned_phrases(self):
        with self.assertRaises(ValueError):
            pdf_mod.assert_pdf_content_safe('<html><body><img src="file:///C:/secret.png"/></body></html>')
        with self.assertRaises(ValueError):
            pdf_mod.assert_pdf_content_safe('<html><body><img src="https://example.com/a.png"/></body></html>')
        with self.assertRaises(ValueError):
            pdf_mod.assert_pdf_content_safe("<html><body>公式 $$a^2 + b^2 = c^2$$</body></html>")
        with self.assertRaises(ValueError):
            pdf_mod.assert_pdf_content_safe("<html><body>本策略建議買進目標價 999 元</body></html>")
        # 合法 inline SVG 與 data:image/png base64 應通過
        pdf_mod.assert_pdf_content_safe(
            '<html><body><svg viewBox="0 0 10 10"></svg><img src="data:image/png;base64,iVBORw0KGgo="/></body></html>'
        )

    def test_bridge_blocks_out_of_bounds_pdf_out_and_bad_custom_spec_before_store(self):
        with tempfile.TemporaryDirectory() as td:
            env_b = {**os.environ, "UANALYZE_DB_PATH": str(Path(td) / "should_not_exist.db")}
            p1 = subprocess.run(
                [sys.executable, "-X", "utf8", str(HERE / "bridge.py")],
                input=json.dumps({"tool": "uanalyze_sim_backtest", "args": {"pdf_out": "C:/Windows/Temp/evil.pdf"}}),
                capture_output=True, text=True, encoding="utf-8", env=env_b, check=False,
            )
            self.assertIn("private/reports", p1.stdout)
            self.assertFalse((Path(td) / "should_not_exist.db").exists())

            bad_spec = {
                "name": "錯誤單位",
                "conditions": [
                    {"name": "融券", "scope": "market", "metric": "market_short_chg_60d", "operator": "<", "threshold": -114333, "unit": "thousand_twd"}
                ],
            }
            p2 = subprocess.run(
                [sys.executable, "-X", "utf8", str(HERE / "bridge.py")],
                input=json.dumps({"tool": "uanalyze_sim_backtest", "args": {"custom_spec": bad_spec}}),
                capture_output=True, text=True, encoding="utf-8", env=env_b, check=False,
            )
            self.assertIn("lots", p2.stdout)
            self.assertFalse((Path(td) / "should_not_exist.db").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
