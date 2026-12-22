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

    def test_bridge_output_paths_no_double_folder_and_allow_absolute_inside_root(self):
        import bridge

        with tempfile.TemporaryDirectory() as td:
            for folder, arg, suffix in (("dashboard", "html_out", ".html"), ("reports", "pdf_out", ".pdf")):
                root = (Path(td) / "private" / folder).resolve()
                flat = root / f"a{suffix}"
                for raw in (f"a{suffix}", f"private/{folder}/a{suffix}", f"private\\{folder}\\a{suffix}"):
                    self.assertEqual(bridge._resolve_safe_output(raw, root, arg, suffix), flat, raw)
                for inside in (flat, root / "sub" / f"a{suffix}"):
                    self.assertEqual(bridge._resolve_safe_output(str(inside), root, arg, suffix), inside)
                for bad in (
                    str(Path(td).resolve() / f"evil{suffix}"),
                    f"../evil{suffix}",
                    f"C:evil{suffix}",
                    f"\\\\server\\share\\evil{suffix}",
                    f"//server/share/evil{suffix}",
                    "a.exe",
                ):
                    with self.assertRaisesRegex(ValueError, arg):
                        bridge._resolve_safe_output(bad, root, arg, suffix)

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

    def test_08_review_regressions_end_date_slots_weights_missing_open_units_and_pdf_isolation(self) -> None:
        """跨家審查第 1 輪 8 項 Phase 1 缺陷防回歸測試（#1～#8 全覆蓋）。"""
        import inspect
        from dataclasses import replace

        st = _build_synthetic_crash_store()
        p = sim_mod.load_market_panel(st, start_date="2024-01-02", include_ohlc=True, use_cache=False)
        base_spec = ss_mod.CustomStrategySpec(
            name="reg_check",
            start_date=p.dates[70],
            end_date=p.dates[85],
            max_slots=1,
            compare_slots=(1,),
            roundtrip_cost_override_pct=0.0,
        )
        m = np.zeros_like(p.close, dtype=bool)
        m[80, 0] = True

        # #1：傳入長於 end_date 的 panel，出場與事件研究皆嚴禁越過 end_date
        h1 = replace(base_spec, end_date=p.dates[81], exit_mode="fixed_holding_days", holding_days=3)
        tr1 = ss_mod._run_signal_trades_core(p, m, h1)[0]
        self.assertEqual(len(tr1), 1)
        self.assertLessEqual(tr1[0]["exit_date"], h1.end_date)
        ev1 = ss_mod.run_custom_event_study(p, m, h1, horizons=(3,))
        self.assertEqual(ev1["horizons"]["T+3"]["samples"], 0)

        # #2：同日進出場（當日盤中停損）須於當日釋放資金槽，不阻擋後續非重疊交易
        h2 = replace(base_spec, exit_mode="intraday_stop_plus_close_rule", stop_loss_pct=1.0)
        m2 = m.copy()
        m2[83, 1] = True
        ts2 = ss_mod._run_signal_trades_core(p, m2, h2)[0]
        self.assertEqual([(t["entry_t"], t["exit_t"]) for t in ts2], [(81, 81), (84, 84)])
        slot_res = ss_mod._simulate_slot_portfolio(p, ts2, h2, max_slots=1, t_start=70, t_end=86)
        self.assertEqual(slot_res["accepted_trades"], 2)
        self.assertEqual(slot_res["rejected_no_slot"], 0)

        # #3：rebalance_weights + next_open 成交日須正確計入開盤至收盤損益
        w3 = np.full(p.close.shape, np.nan)
        w3[80] = 0.0
        w3[80, 0] = 1.0
        h3 = replace(base_spec, exit_mode="rebalance_weights")
        sim3 = ss_mod._simulate_weights_core(p, w3, h3)
        expected_eq = float(p.tri[81, 0] / p.adj_open[81, 0])
        self.assertAlmostEqual(float(sim3["eq_curve"][11]), expected_eq, places=6)

        # #5：run_declarative_spec 收到 rebalance_weights 須真正路由至 custom_weights 引擎
        h5 = replace(h3, conditions=(ss_mod.ConditionSpec("m_all", "market", "month", ">=", 1, "count"),))
        res5 = ss_mod.run_declarative_spec(None, h5, panel=p, n_boot=30)
        self.assertEqual(res5["mode"], "custom_weights")
        self.assertNotIn("sample_trades", res5)

        # #4：開盤缺值時 adj_open 須保持 NaN，嚴禁偷用收盤價讓 next_open 成交
        st.db.execute("UPDATE market_quotes SET open=NULL WHERE date=? AND code=?", (p.dates[81], p.codes[0]))
        q4 = sim_mod.load_market_panel(st, start_date="2024-01-02", include_ohlc=True, use_cache=False)
        self.assertTrue(np.isnan(q4.open_px[81, 0]))
        self.assertTrue(np.isnan(q4.adj_open[81, 0]))
        h4 = replace(base_spec, exit_mode="fixed_holding_days", holding_days=3)
        self.assertEqual(len(ss_mod._run_signal_trades_core(q4, m, h4)[0]), 0)

        # #6：avg_turnover_20d_m（百萬元）配合 twd / thousand_twd / million_twd，及融券張數／融資仟元原生口徑換算
        c6_twd = ss_mod.ConditionSpec("liq_twd", "stock", "avg_turnover_20d_m", ">=", 1_000_000, "twd")
        c6_k = ss_mod.ConditionSpec("liq_k", "stock", "avg_turnover_20d_m", ">=", 1_000, "thousand_twd")
        c6_m = ss_mod.ConditionSpec("liq_m", "stock", "avg_turnover_20d_m", ">=", 1.0, "million_twd")
        for c6 in (c6_twd, c6_k, c6_m):
            self.assertEqual(ss_mod._apply_condition(np.array([2.0, 0.5]), c6).tolist(), [True, False])
        c6_sh_lots = ss_mod.ConditionSpec("short_lots", "market", "market_short_chg_5d", ">=", 5, "lots")
        self.assertEqual(ss_mod._apply_condition(np.array([6.0, 4.0]), c6_sh_lots).tolist(), [True, False])
        c6_sh_shares = ss_mod.ConditionSpec("short_shares", "market", "sii_short_shares", ">=", 5000, "shares")
        self.assertEqual(ss_mod._apply_condition(np.array([5.0, 4.0]), c6_sh_shares).tolist(), [True, False])
        c6_mamt = ss_mod.ConditionSpec("margin_twd", "market", "sii_margin_amt", ">=", 1_000_000, "twd")
        self.assertEqual(ss_mod._apply_condition(np.array([1000.0, 900.0]), c6_mamt).tolist(), [True, False])
        c6_bad = ss_mod.ConditionSpec("bad_u", "stock", "avg_turnover_20d_m", ">=", 10, "pct")
        with self.assertRaises(ValueError):
            ss_mod._apply_condition(np.array([2.0]), c6_bad)

        # #8：PDF 安全守衛須阻擋 <link stylesheet> / <script src> / CSS url()，且兩條建頁路徑皆採 offline=True + route 攔截
        for bad_html in (
            '<link rel="stylesheet" href="report-theme.css">',
            '<link rel=stylesheet href=theme.css>',
            '<script src="https://cdn.example.com/a.js"></script>',
            '<style>body { background: url(https://evil.example/a.png); }</style>',
        ):
            with self.assertRaises(ValueError):
                pdf_mod.assert_pdf_content_safe(bad_html)
        src_pdf = inspect.getsource(pdf_mod.render_html_to_pdf)
        self.assertGreaterEqual(src_pdf.count("offline=True"), 2)
        self.assertGreaterEqual(src_pdf.count(".route("), 2)

        # #7：唯讀舊版無 open/high/low 之 market_quotes 表在 include_ohlc=True 下須安全降級不拋 OperationalError
        st.db.execute("CREATE TEMP VIEW market_quotes AS SELECT code,date,market,close,volume FROM main.market_quotes")
        st.db.execute("PRAGMA query_only=1")
        q7 = sim_mod.load_market_panel(st, start_date="2024-01-02", include_ohlc=True, use_cache=False)
        self.assertEqual(q7.close.shape, p.close.shape)
        self.assertTrue(bool(np.all(np.isnan(q7.open_px))))
        st.db.close()

    def test_09_r2_regressions_single_day_end_raw_close_gap_missing_ohlc_and_weights_funnel(self) -> None:
        """跨家審查第 2 輪 Phase 1 缺陷防回歸測試（R2-1～R2-6）。"""
        from dataclasses import replace

        from holdings import sources as src_mod

        st = _build_synthetic_crash_store()
        p = sim_mod.load_market_panel(st, start_date="2024-01-02", include_ohlc=True, use_cache=False)
        q_no_ohlc = sim_mod.load_market_panel(st, start_date="2024-01-02", include_ohlc=False, use_cache=False)
        d = p.dates
        base = ss_mod.CustomStrategySpec(
            name="r2_audit", start_date=d[70], end_date=d[85],
            max_slots=1, compare_slots=(1,), roundtrip_cost_override_pct=0.0,
        )
        hw = replace(base, exit_mode="rebalance_weights", respect_limit_locks=False)
        m = np.zeros_like(p.close, dtype=bool)
        m[80, 0] = True
        w = np.full_like(p.close, np.nan)
        w[80, 0] = 1.0

        # R2-1：單日區間 start_date == end_date 嚴禁越過截止日或執行次日調倉
        one = ss_mod._simulate_weights_core(p, w, replace(hw, start_date=d[80], end_date=d[80]))
        self.assertEqual(one["dates"], [d[80]])
        self.assertEqual(one["rebalance_count"], 0)

        # R2-4：整個開盤價矩陣缺失（include_ohlc=False）時，next_open 嚴禁退回收盤價成交
        self.assertIsNone(q_no_ohlc.adj_open)
        self.assertEqual(len(ss_mod._run_signal_trades_core(q_no_ohlc, m, base)[0]), 0)
        ev_no = ss_mod.run_custom_event_study(q_no_ohlc, m, base, horizons=(3,))
        self.assertEqual(ev_no["horizons"]["T+3"]["samples"], 0)

        # R2-5：宣告式權重模式須保留完整 funnel_trace
        cond = ss_mod.ConditionSpec("month", "market", "month", ">=", 1, "month")
        decl = ss_mod.run_declarative_spec(spec_in=replace(hw, conditions=(cond,)), panel=p)
        self.assertEqual(decl["mode"], "custom_weights")
        self.assertIn("funnel_trace", decl)
        self.assertGreaterEqual(len(decl["funnel_trace"]), 2)

        # R2-2：raw_close 口徑下維持持倉與重送相同目標權重淨值須完全一致
        raw_spec = replace(hw, price_basis="raw_close", end_date=d[82])
        p.open_px[81:83, 0] = p.close[81:83, 0] = [100.0, 90.0]
        p.daily_ret[81:83, 0] = 0.0
        repeat = w.copy()
        repeat[81, 0] = 1.0
        eq_hold = float(ss_mod._simulate_weights_core(p, w, raw_spec)["eq_curve"][-1])
        eq_rep = float(ss_mod._simulate_weights_core(p, repeat, raw_spec)["eq_curve"][-1])
        self.assertAlmostEqual(eq_hold, 0.9, places=6)
        self.assertAlmostEqual(eq_rep, 0.9, places=6)

        # R2-3：缺收盤價日不得於隔日重複計入同一段隔夜漲幅
        p.open_px[81:84, 0] = [100.0, 110.0, 110.0]
        p.close[81:84, 0] = [100.0, np.nan, 110.0]
        p.daily_ret[81:84, 0] = [0.0, 0.0, 0.1]
        repeat[82, 0] = 1.0
        gap_curve = ss_mod._simulate_weights_core(p, repeat, replace(raw_spec, end_date=d[83]))["eq_curve"][-3:]
        self.assertAlmostEqual(float(gap_curve[0]), 1.0, places=6)
        self.assertAlmostEqual(float(gap_curve[1]), 1.1, places=6)
        self.assertAlmostEqual(float(gap_curve[2]), 1.1, places=6)

        # R2-6：透過專案真實 TWSE 解析器輸入融券 5 張與融資 1,000 仟元，條件比對皆應為 True
        raw_m = {"stat": "OK", "tables": [{"fields": ["項目", "今日餘額"], "data": [["融券(交易單位)", "5"], ["融資金額(仟元)", "1000"]]}]}
        parsed_m = src_mod.parse_twse_margin_summary(json.dumps(raw_m).encode(), d[80], "test")
        assert parsed_m is not None
        self.assertEqual(
            ss_mod._apply_condition(np.array([parsed_m["sii_short_shares"]]), ss_mod.ConditionSpec("s", "market", "sii_short_shares", ">=", 5, "lots")).tolist(),
            [True],
        )
        self.assertEqual(
            ss_mod._apply_condition(np.array([parsed_m["sii_margin_amt"]]), ss_mod.ConditionSpec("m", "market", "sii_margin_amt", ">=", 1_000_000, "twd")).tolist(),
            [True],
        )

        # R3-1：raw_close 事件研究出場價須使用原始收盤價而非 tri_obs，尺度一致不翻號
        p_raw = sim_mod.load_market_panel(st, start_date="2024-01-02", include_ohlc=True, use_cache=False)
        sp_raw_ev = ss_mod.CustomStrategySpec(
            name="raw_ev", start_date=p_raw.dates[70], end_date=p_raw.dates[85],
            exec_timing="next_open", price_basis="raw_close", respect_limit_locks=False,
            max_slots=1, compare_slots=(1,),
        )
        h_ev = ss_mod.run_custom_event_study(p_raw, m, sp_raw_ev, horizons=(1,))["horizons"]["T+1"]
        expected_r = round(100.0 * (float(p_raw.close[82, 0]) / float(p_raw.open_px[81, 0]) - 1.0), 2)
        self.assertAlmostEqual(float(h_ev["mean_ret_pct"]), expected_r, places=2)
        st.db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
