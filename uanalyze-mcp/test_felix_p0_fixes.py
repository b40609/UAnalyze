"""2026-12-07 Felix 四維度嚴格深度審視 P0-1～P0-5、P1-2、P2-1 修補回歸測試。

100% 離線執行（:memory: 與 TemporaryDirectory，零網路、零觸碰 private/ 正式資料）。
"""
from __future__ import annotations

import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import analytics as an_mod
from holdings import backtest as bt_mod
from holdings import sim_engine as sim_mod
from holdings import strategy_spec as ss_mod
from holdings.store import Store


class TestFelixP0Fixes(unittest.TestCase):
    def test_p0_1_store_upsert_preserves_ohl_and_analytics_adjusted_series(self):
        st = Store(":memory:")
        try:
            st.upsert(
                "market_quotes",
                [
                    {
                        "code": "2330",
                        "date": "2026-12-04",
                        "market": "sii",
                        "open": 1000.0,
                        "high": 1020.0,
                        "low": 995.0,
                        "close": 1015.0,
                        "volume": 35000.0,
                        "src": "twse",
                    }
                ],
            )
            # 模擬 regime.py 等呼叫端僅傳 close/volume（缺 open/high/low），既有 OHLC 絕不可被抹空
            st.upsert(
                "market_quotes",
                [
                    {
                        "code": "2330",
                        "date": "2026-12-04",
                        "market": "sii",
                        "close": 1015.0,
                        "volume": 35000.0,
                        "src": "regime",
                    }
                ],
            )
            row = st.db.execute(
                "SELECT open, high, low, close FROM market_quotes WHERE code='2330' AND date='2026-12-04'"
            ).fetchone()
            self.assertEqual(row["open"], 1000.0)
            self.assertEqual(row["high"], 1020.0)
            self.assertEqual(row["low"], 995.0)
            self.assertEqual(row["close"], 1015.0)

            # analytics.py 反事實調倉沙盒：1 拆 2 分割日不可出現 -50% 假斷崖
            d = dt.date(2025, 1, 2)
            tdays: list[str] = []
            while len(tdays) < 60:
                if d.weekday() < 5:
                    tdays.append(d.isoformat())
                d += dt.timedelta(days=1)
            px_rows = []
            for i, iso in enumerate(tdays):
                p_a = 100.0 if i < 30 else 50.0  # 第 30 日 1 拆 2
                p_b = 80.0 + i * 0.1
                px_rows.append({"code": "2330", "date": iso, "open": p_a, "high": p_a, "low": p_a, "close": p_a, "volume": 1000.0, "src": "m"})
                px_rows.append({"code": "2317", "date": iso, "open": p_b, "high": p_b, "low": p_b, "close": p_b, "volume": 1000.0, "src": "m"})
            st.upsert("prices", px_rows)
            st.upsert("crash_adj", [{"code": "2330", "date": tdays[30], "kind": "split", "pre_close": 100.0, "ref_price": 50.0, "factor": 2.0, "src": "m"}])
            res = an_mod.compute_portfolio_analytics(
                [
                    {"code": "2330", "name": "台積電", "market": "sii", "weight": 50.0},
                    {"code": "2317", "name": "鴻海", "market": "sii", "weight": 50.0},
                ],
                st,
            )
            # 還原分割後 2330 實質無跌、2317 微漲：調倉重播沙盒最大回撤應接近 0%，絕不可出現 -25% 假斷崖
            self.assertGreater(res["replay_meta"]["crash_dd_pct"], -1.0)
        finally:
            st.db.close()

    def test_p0_2_pre_2015_seven_pct_limit_and_exright_not_false_locked_down(self):
        st = Store(":memory:")
        try:
            d = dt.date(2014, 1, 2)
            tdays: list[str] = []
            while len(tdays) < 40:
                if d.weekday() < 5:
                    tdays.append(d.isoformat())
                d += dt.timedelta(days=1)
            st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}, {"code": "0050", "market": "sii", "name": "台灣50"}])
            mq_rows = []
            p = 100.0
            for i, iso in enumerate(tdays):
                mq_rows.append({"code": "0050", "date": iso, "market": "sii", "open": 60.0, "high": 60.5, "low": 59.5, "close": 60.0, "volume": 5000.0, "src": "m"})
                if i == 15:
                    # 2014 舊制 ±7%：當日開盤一字漲停 +6.9%（遠小於 9.6%）
                    p = round(p * 1.069, 2)
                    mq_rows.append({"code": "2330", "date": iso, "market": "sii", "open": p, "high": p, "low": p, "close": p, "volume": 500.0, "src": "m"})
                elif i == 25:
                    # 模擬除息 12%（factor = 1 / 0.88）後開平盤走低收黑 K（open == high > close > low）
                    ref_p = round(p * 0.88, 2)
                    op, hi, lo, cl = ref_p, ref_p, round(ref_p * 0.97, 2), round(ref_p * 0.98, 2)
                    p = cl
                    mq_rows.append({"code": "2330", "date": iso, "market": "sii", "open": op, "high": hi, "low": lo, "close": cl, "volume": 5000.0, "src": "m"})
                else:
                    mq_rows.append({"code": "2330", "date": iso, "market": "sii", "open": p, "high": p * 1.01, "low": p * 0.99, "close": p, "volume": 5000.0, "src": "m"})
            st.upsert("market_quotes", mq_rows)
            st.upsert(
                "crash_adj",
                [{"code": "2330", "date": tdays[25], "kind": "exright", "pre_close": 106.9, "ref_price": 94.07, "factor": 1.0 / 0.88, "src": "m"}],
            )
            panel = sim_mod.load_market_panel(st, start_date=tdays[0], use_cache=False, include_ohlc=True, include_fundamentals=False)
            self.assertAlmostEqual(float(panel.close_limit_pct[15]), 0.066, places=4)
            self.assertTrue(bool(panel.open_locked_up[15, 0]), "2014 舊制 ±7% 一字漲停應被偵測")
            self.assertFalse(bool(panel.open_locked_down[25, 0]), "除息 12% 開平走低黑 K 不得被誤判為一字跌停")
        finally:
            st.db.close()

    def test_p0_3_delisted_liquidation_and_no_ghost_busy_lock(self):
        st = Store(":memory:")
        try:
            d = dt.date(2024, 1, 2)
            tdays: list[str] = []
            while len(tdays) < 80:
                if d.weekday() < 5:
                    tdays.append(d.isoformat())
                d += dt.timedelta(days=1)
            st.upsert(
                "names",
                [
                    {"code": "1101", "market": "sii", "name": "強勢A"},
                    {"code": "1102", "market": "sii", "name": "候補B"},
                    {"code": "9999", "market": "sii", "name": "下市C"},
                    {"code": "0050", "market": "sii", "name": "台灣50"},
                ],
            )
            mq_rows = []
            for i, iso in enumerate(tdays):
                mq_rows.append({"code": "0050", "date": iso, "market": "sii", "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 5000.0, "src": "m"})
                mq_rows.append({"code": "1101", "date": iso, "market": "sii", "open": 50.0, "high": 51.0, "low": 49.0, "close": 50.0, "volume": 5000.0, "src": "m"})
                mq_rows.append({"code": "1102", "date": iso, "market": "sii", "open": 40.0, "high": 41.0, "low": 39.0, "close": 40.0, "volume": 1000.0, "src": "m"})
                # 9999 只交易到第 15 天，之後永久消失下市（缺 64 個交易日 >= 30）
                if i <= 15:
                    mq_rows.append({"code": "9999", "date": iso, "market": "sii", "open": 30.0, "high": 31.0, "low": 29.0, "close": 30.0, "volume": 1000.0, "src": "m"})
            st.upsert("market_quotes", mq_rows)
            panel = sim_mod.load_market_panel(st, start_date=tdays[0], use_cache=False, include_ohlc=True, include_fundamentals=False)
            T, N = panel.close.shape
            ci_a, ci_b, ci_c = panel.code_to_idx["1101"], panel.code_to_idx["1102"], panel.code_to_idx["9999"]

            # 1) 下市折價清算：買在 9999 最後一日（entry_t=15）後永久消失，不可刪單且必計入 <= -50% 損失
            sig_delist = np.zeros((T, N), dtype=bool)
            sig_delist[14, ci_c] = True
            spec_d = ss_mod.CustomStrategySpec(
                name="下市清算檢定",
                start_date=tdays[0],
                exec_timing="next_open",
                exit_mode="rule_triggered_next_open",
                max_slots=2,
                compare_slots=(2,),
            )
            self.assertEqual(spec_d.slippage_bps, 10.0)
            res_d = ss_mod.run_custom_signals(panel, sig_delist, spec_d, include_cost_stress=False, n_boot=100)
            self.assertEqual(res_d["trade_stats"]["n"], 1, "買在下市最後一日的交易絕不可被刪除")
            self.assertEqual(res_d["trade_stats"]["delisted_liquidations"], 1)
            self.assertLessEqual(res_d["trade_stats"]["mean_net_ret_pct"], -50.0)

            # 2) 消除幽靈佔倉鎖死：max_slots=1，Day 10 兩股同發訊號（A 成交量高佔槽持有 5 日、B 滿槽被拒），Day 20 槽位空出 B 重發訊號必可進場
            sig_g = np.zeros((T, N), dtype=bool)
            sig_g[10, ci_a] = True
            sig_g[10, ci_b] = True
            sig_g[20, ci_b] = True
            exit_g = np.zeros((T, N), dtype=bool)
            exit_g[15, ci_a] = True
            exit_g[35, ci_b] = True
            spec_g = ss_mod.CustomStrategySpec(
                name="反幽靈佔倉檢定",
                start_date=tdays[0],
                exec_timing="next_open",
                exit_mode="rule_triggered_next_open",
                allow_overlap=False,
                max_slots=1,
                compare_slots=(1,),
            )
            res_g = ss_mod.run_custom_signals(panel, sig_g, spec_g, exit_mask=exit_g, include_cost_stress=False, n_boot=100)
            self.assertEqual(
                res_g["portfolios"]["slots_1"]["accepted_trades"],
                2,
                "Day 10 遭滿槽拒絕的 B 股不可產生幽靈佔倉，Day 20 槽位空出後重發訊號應獲准進場",
            )
        finally:
            st.db.close()

    def test_p0_4_backtest_historical_industry_union_and_0050_benchmark(self):
        st = Store(":memory:")
        try:
            evs = [
                {"id": "e1", "short": "e1", "name": "E1", "peak": "2018-01-02", "trough": "2018-10-26", "m3": "2019-01-26", "m6": "2019-04-26", "y1": "2019-10-26", "taiex_dd": -15.0, "taiex_1y": 15.0},
                {"id": "e2", "short": "e2", "name": "E2", "peak": "2020-01-20", "trough": "2020-03-19", "m3": "2020-06-19", "m6": "2020-09-19", "y1": "2021-03-19", "taiex_dd": -28.0, "taiex_1y": 80.0},
                {"id": "e3", "short": "e3", "name": "E3", "peak": "2022-01-05", "trough": "2022-10-25", "m3": "2023-01-25", "m6": "2023-04-25", "y1": "2023-10-25", "taiex_dd": -31.0, "taiex_1y": 25.0},
            ]
            # 2330 存活至今；8888 曾在 2022-10 有半導體產業，2026-10 已下市消失
            cp_rows = []
            for ev in evs:
                cp_rows.extend([
                    {"code": "2330", "date": ev["peak"], "close": 100.0, "src": "m"},
                    {"code": "2330", "date": ev["trough"], "close": 60.0, "src": "m"},
                    {"code": "2330", "date": ev["m3"], "close": 75.0, "src": "m"},
                    {"code": "2330", "date": ev["m6"], "close": 90.0, "src": "m"},
                    {"code": "2330", "date": ev["y1"], "close": 110.0, "src": "m"},
                    {"code": "0050", "date": ev["peak"], "close": 100.0, "src": "m"},
                    {"code": "0050", "date": ev["trough"], "close": 75.0, "src": "m"},
                    {"code": "0050", "date": ev["y1"], "close": 97.5, "src": "m"},
                ])
            # 8888 在 e3 谷底掛牌但 1 年後下市（應計入科技組且 -100%）
            cp_rows.extend([
                {"code": "8888", "date": evs[2]["peak"], "close": 100.0, "src": "m"},
                {"code": "8888", "date": evs[2]["trough"], "close": 50.0, "src": "m"},
            ])
            st.upsert("crash_prices", cp_rows)
            st.upsert(
                "revenue",
                [
                    {"code": "2330", "date": "2026-10", "revenue": 1000.0, "industry": "半導體業", "src": "m"},
                    {"code": "8888", "date": "2022-09", "revenue": 100.0, "industry": "半導體業", "src": "m"},
                ],
            )
            rep = bt_mod.run_crash_parameter_backtest(st, events=evs)
            self.assertTrue(rep["ready"])
            self.assertEqual(rep["survivorship_audit"]["historical_industry_filled_count"], 1)
            self.assertIn("trough_timing_caveat", rep["survivorship_audit"])
            # C 組（科技上游）應納入已下市的 8888（共 2 檔：2330 與 8888）
            strat_c = next(s for s in rep["strategies"] if s["id"] == "C_tech_deep")
            self.assertEqual(strat_c["overall"]["count"], 2)
            self.assertAlmostEqual(strat_c["by_event"][0]["bm_0050_tri_1y"], 30.0, places=1)
        finally:
            st.db.close()

    def test_p0_5_fscore_dilution_and_gp_to_assets_and_roic_floor(self):
        st = Store(":memory:")
        try:
            d = dt.date(2024, 1, 2)
            tdays: list[str] = []
            while len(tdays) < 400:
                if d.weekday() < 5:
                    tdays.append(d.isoformat())
                d += dt.timedelta(days=1)
            st.upsert("names", [{"code": "2330", "market": "sii", "name": "穩健A"}, {"code": "2331", "market": "sii", "name": "增資B"}, {"code": "0050", "market": "sii", "name": "台灣50"}])
            mq_rows = []
            for iso in tdays:
                for c in ("0050", "2330", "2331"):
                    mq_rows.append({"code": c, "date": iso, "market": "sii", "close": 100.0, "volume": 2000.0, "src": "m"})
            st.upsert("market_quotes", mq_rows)

            qs = ["2023Q1", "2023Q2", "2023Q3", "2023Q4", "2024Q1", "2024Q2", "2024Q3", "2024Q4"]
            fm_rows = []
            for q in qs:
                is_24 = q.startswith("2024")
                # 2330：股本固定 1000、負債比由 50% 降至 40%、4 季毛利合計 400 / 總資產 1000 = 40%
                fm_rows.append({
                    "code": "2330", "date": q, "market": "sii", "sector_type": "general",
                    "revenue_q": 250.0, "gross_q": 100.0, "op_inc_q": 60.0, "net_parent_q": 50.0,
                    "total_assets": 1000.0, "current_liab": 200.0, "non_current_liab": 200.0 if is_24 else 300.0,
                    "total_liab": 400.0 if is_24 else 500.0, "share_capital": 1000.0, "equity_total": 600.0 if is_24 else 500.0, "src": "m",
                })
                # 2331：其他相同但 2024 現金增資印股翻倍（share_capital 1000 -> 2000）且負債比上升；同時故意設極高短債 current_liab=950 測試 ROIC 下界防呆
                fm_rows.append({
                    "code": "2331", "date": q, "market": "sii", "sector_type": "general",
                    "revenue_q": 250.0, "gross_q": 100.0, "op_inc_q": 60.0, "net_parent_q": 50.0,
                    "total_assets": 1000.0, "current_liab": 950.0, "non_current_liab": 20.0,
                    "total_liab": 970.0 if is_24 else 500.0, "share_capital": 2000.0 if is_24 else 1000.0, "equity_total": 600.0 if is_24 else 500.0, "src": "m",
                })
            st.upsert("fin_market", fm_rows)
            panel = sim_mod.load_market_panel(st, start_date="2025-01-01", use_cache=False)
            ci_a, ci_b = panel.code_to_idx["2330"], panel.code_to_idx["2331"]
            t_last = len(panel.dates) - 1
            self.assertAlmostEqual(float(panel.gp_to_assets_q[t_last, ci_a]), 40.0, places=2)
            # 2331 因現增稀釋與負債比上升，F-Score 必嚴格低於 2330 至少 2 分
            self.assertGreaterEqual(float(panel.f_score_q[t_last, ci_a]) - float(panel.f_score_q[t_last, ci_b]), 2.0)
            # 2331 短債極高，但投入資本受權益＋長債／總資產 35% 保護，ROIC 絕不可暴衝至 384%
            self.assertLess(float(panel.roic_q[t_last, ci_b]), 80.0)
        finally:
            st.db.close()

    def test_p1_2_waterfall_reallocation_eliminates_cash_drag(self):
        T, N = 30, 6
        dates = [f"2025-01-{d:02d}" for d in range(1, T + 1)]
        codes = ["2330", "2454", "3034", "3711", "2603", "2609"]
        inds = {"2330": "半導體業", "2454": "半導體業", "3034": "半導體業", "3711": "半導體業", "2603": "航運業", "2609": "航運業"}
        close = np.full((T, N), 100.0)
        mp = sim_mod.MarketPanel(
            dates=dates, codes=codes, names={}, industries=inds,
            close=close, volume_lots=np.full((T, N), 5000.0), tri=close / 100.0, daily_ret=np.zeros((T, N)),
            bm_0050_tri=np.ones(T), bm_name="flat",
            rev_yoy=np.tile(np.array([60.0, 55.0, 50.0, 45.0, 40.0, 35.0]), (T, 1)),
            rev_mom=np.full((T, N), np.nan), rev_cum_yoy=np.full((T, N), np.nan),
            rev_accel=np.zeros((T, N), dtype=bool), rev_rec12=np.zeros((T, N), dtype=bool),
            gm_q=np.full((T, N), np.nan), opm_q=np.full((T, N), np.nan),
            gm_up=np.zeros((T, N), dtype=bool), opm_up=np.zeros((T, N), dtype=bool),
            roic_q=np.full((T, N), np.nan), f_score_q=np.full((T, N), np.nan),
        )
        spec = sim_mod.resolve_spec({
            "preset": "custom", "rebalance": "monthly", "weight_scheme": "equal",
            "max_industry_weight": 0.40, "exclude_construction": False,
            "min_avg_turnover_m": 0.0, "max_vol_participation": 1.0,
            "rank_by": "rev_yoy", "max_positions": 4, "start_date": dates[1],
        })
        tw = sim_mod._select_and_weight_at_signal(mp, 25, spec)
        semi_sum = sum(w for ci, w in tw.items() if inds[codes[ci]] == "半導體業")
        ship_sum = sum(w for ci, w in tw.items() if inds[codes[ci]] == "航運業")
        self.assertLessEqual(semi_sum, 0.40 + 1e-6)
        self.assertLessEqual(ship_sum, 0.40 + 1e-6)
        # 半導體 40% ＋ 候補遞補航運 40% = 80%（原本無遞補只有 40%）
        self.assertAlmostEqual(sum(tw.values()), 0.80, places=4)

    def test_p2_1_disk_mmap_cache_bit_identical(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "test_market.db"
            st = Store(db_path)
            try:
                d = dt.date(2024, 1, 2)
                tdays: list[str] = []
                while len(tdays) < 30:
                    if d.weekday() < 5:
                        tdays.append(d.isoformat())
                    d += dt.timedelta(days=1)
                st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}, {"code": "0050", "market": "sii", "name": "台灣50"}])
                mq_rows = []
                for i, iso in enumerate(tdays):
                    p = 100.0 + i
                    mq_rows.append({"code": "0050", "date": iso, "market": "sii", "open": p, "high": p + 1, "low": p - 1, "close": p, "volume": 2000.0, "src": "m"})
                    mq_rows.append({"code": "2330", "date": iso, "market": "sii", "open": p * 2, "high": p * 2 + 2, "low": p * 2 - 2, "close": p * 2, "volume": 3000.0, "src": "m"})
                st.upsert("market_quotes", mq_rows)
                st.upsert("market_stats", [{"date": tdays[-1], "twvix": 22.5, "sii_dealer_prop_bn": 12.3, "src": "m"}])

                p_raw = sim_mod.load_market_panel(st, start_date=tdays[0], use_cache=False, include_ohlc=True)
                sim_mod.clear_panel_cache(Path(td) / ".panel_cache")
                # 寫入磁碟快取
                p_first = sim_mod.load_market_panel(st, start_date=tdays[0], use_cache=True, include_ohlc=True, disk_cache=True)
                # 清空記憶體快取，強制走磁碟 mmap 載入
                with sim_mod._PANEL_LOCK:
                    sim_mod._PANEL_CACHE.clear()
                p_mmap = sim_mod.load_market_panel(st, start_date=tdays[0], use_cache=True, include_ohlc=True, disk_cache=True)

                self.assertEqual(p_raw.dates, p_mmap.dates)
                self.assertEqual(p_raw.codes, p_mmap.codes)
                self.assertIn("twvix", p_mmap.market_stats)
                self.assertIn("sii_dealer_prop_bn", p_mmap.market_stats)
                for attr in ("close", "tri", "daily_ret", "adj_open", "open_locked_up", "avg_turnover_20d_m", "above_ma60", "gp_to_assets_q"):
                    np.testing.assert_array_equal(getattr(p_raw, attr), getattr(p_mmap, attr))
                self.assertEqual(p_first.dates, p_mmap.dates)
            finally:
                st.db.close()
                sim_mod.clear_panel_cache(Path(td) / ".panel_cache")

    def test_r1_review_lazy_slot_simulation_bit_identical_and_no_full_expansion(self):
        """Opus R1 阻擋項防回歸：按需槽位模擬與全展開 dedup_overlap=False 100% 逐位相等，且不展開全體狀態型候選。"""
        rng = np.random.default_rng(17)
        T, N = 160, 25
        d0 = dt.date(2023, 1, 3)
        dates = [(d0 + dt.timedelta(days=i)).isoformat() for i in range(T)]
        codes = [f"{2100 + j:04d}" for j in range(N)]
        rets = rng.normal(0.0004, 0.016, size=(T, N))
        close = 60.0 * np.cumprod(1.0 + rets, axis=0)
        open_px = close * (1.0 + rng.normal(0.0, 0.003, size=(T, N)))
        high_px = np.maximum(open_px, close) * 1.01
        low_px = np.minimum(open_px, close) * 0.99
        daily_ret = np.vstack([np.zeros((1, N)), close[1:] / close[:-1] - 1.0])
        # 中途永久消失（觸發 DELISTED_LIQ）與期末停牌邊界
        close[95:, 2] = np.nan
        open_px[95:, 2] = np.nan
        close[150:, 3] = np.nan
        open_px[150:, 3] = np.nan
        tri = close.copy()
        state_mask = np.zeros((T, N), dtype=bool)
        state_mask[20:, :] = rng.random((T - 20, N)) < 0.55  # 密集狀態型訊號
        score_mat = rng.normal(0.0, 1.0, size=(T, N))

        mp = sim_mod.MarketPanel(
            dates=dates,
            codes=codes,
            names={c: c for c in codes},
            industries={c: "電子" for c in codes},
            close=close,
            volume_lots=np.full((T, N), 2000.0),
            tri=tri,
            daily_ret=daily_ret,
            bm_0050_tri=np.cumprod(1.0 + np.full(T, 0.0002)),
            bm_name="0050",
            rev_yoy=np.full((T, N), np.nan),
            rev_mom=np.full((T, N), np.nan),
            rev_cum_yoy=np.full((T, N), np.nan),
            rev_accel=np.full((T, N), np.nan),
            rev_rec12=np.zeros((T, N), dtype=bool),
            gm_q=np.full((T, N), np.nan),
            opm_q=np.full((T, N), np.nan),
            gm_up=np.zeros((T, N), dtype=bool),
            opm_up=np.zeros((T, N), dtype=bool),
            roic_q=np.full((T, N), np.nan),
            f_score_q=np.full((T, N), np.nan),
            open_px=open_px,
            high_px=high_px,
            low_px=low_px,
            adj_open=open_px.copy(),
            adj_high=high_px.copy(),
            adj_low=low_px.copy(),
            mkt_is_sii=np.ones((T, N), dtype=bool),
            open_locked_up=np.zeros((T, N), dtype=bool),
            open_locked_down=np.zeros((T, N), dtype=bool),
        )
        mp.avg_turnover_20d_m = rng.uniform(20.0, 300.0, size=(T, N))
        mp.above_ma60 = state_mask.copy()
        mp.above_ma240 = state_mask.copy()

        for timing, exit_m, p_basis, rank_by in (
            ("next_open", "intraday_stop_plus_close_rule", "tri_adjusted", "turnover_20d"),
            ("next_open", "fixed_holding_days", "raw_close", "score_desc"),
            ("next_close", "rule_triggered_next_close", "tri_adjusted", "code_asc"),
        ):
            spec = ss_mod.CustomStrategySpec(
                name=f"lazy_eq_{timing}_{exit_m}",
                start_date=dates[20],
                end_date=dates[-1],
                exec_timing=timing,
                exit_mode=exit_m,
                holding_days=10 if exit_m == "fixed_holding_days" else None,
                max_hold_days=25 if exit_m != "fixed_holding_days" else None,
                stop_loss_pct=6.0 if exit_m != "fixed_holding_days" else None,
                price_basis=p_basis,
                slot_rank_by=rank_by,
                max_slots=4,
                compare_slots=(4,),
                allow_overlap=False,
            )
            ctx = ss_mod._build_signal_exec_ctx(mp, state_mask, spec)
            full_cands, _ = ss_mod._run_signal_trades_core(
                mp, state_mask, spec, score_matrix=score_mat, cost_mult=1.0, dedup_overlap=False
            )
            ec: dict[tuple[int, int], tuple[int, float] | None] = {}
            buckets = ss_mod._build_lazy_slot_buckets(ctx, ec)
            for mult in (1.0, 2.0):
                ref = ss_mod._simulate_slot_portfolio(
                    mp, full_cands, spec, max_slots=4, t_start=ctx["t_start"], t_end=ctx["t_end"], cost_mult=mult
                )
                got = ss_mod._simulate_slot_portfolio_lazy(
                    ctx, buckets, ec, max_slots=4, cost_mult=mult, score_matrix=score_mat
                )
                self.assertEqual(ref, got)
            # 確保按需計算只求值極少數真實成交與邊界列，絕不再展開全體狀態型候選
            self.assertLess(len(ec), len(full_cands) * 0.25)

        # R2 防回歸：start_date 晚於資料最後一天、start > end、end 早於資料首日皆不得拋 IndexError
        for label, s_d, e_d in (
            ("start_after_last_date", "2029-01-01", "2029-12-31"),
            ("start_gt_end_mid", dates[80], dates[40]),
            ("end_before_first", "2020-01-01", "2020-12-31"),
        ):
            sp_deg = ss_mod.CustomStrategySpec(
                name=f"deg_{label}",
                start_date=s_d,
                end_date=e_d,
                exec_timing="next_open",
                exit_mode="fixed_holding_days",
                holding_days=5,
                max_slots=3,
                compare_slots=(3,),
                allow_overlap=False,
            )
            out_deg = ss_mod.run_custom_signals(mp, state_mask, sp_deg, include_cost_stress=True, n_boot=50)
            self.assertEqual(out_deg["portfolios"]["slots_3"]["accepted_trades"], 0)
            self.assertIsNone(out_deg["portfolios"]["slots_3"].get("cagr_pct"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
