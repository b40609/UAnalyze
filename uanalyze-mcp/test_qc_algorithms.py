"""QuantConnect 免費網頁版交叉驗證腳本（holdings/qc_algorithms/us_dual_engine_pit.py）全離線驗證測試。

100% 離線執行（不依賴 QuantConnect Lean 套件、不連網）：
1. 檔案與免費方案合規：檔案大小 < 32,768 bytes、AST 語法合法、零本機絕對路徑、零合規禁語、零 LaTeX。
2. Stage 2 趨勢模板與 RS 排序：驗證多頭排列／SMA200 上揚／52 週高低點區間／空頭排除與 RS 排名確定性。
3. 內生降倉機制（無大盤 SMA200 一刀切）：驗證僅 3 檔符合時，股票權重自動收斂為 3×15%=45%、剩餘 55% 泊 SHY；
   滿 10 檔時等權各 10% 滿倉。
4. 宏觀腿規則：驗證 SPY 線上波動控管（18% Vol 目標）、線下全轉 SHY，以及雙動能 1.5x 上限與絕對動能防守。
"""
from __future__ import annotations

import ast
import re
import sys
import unittest
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings.debate import assert_clean_debate
from holdings.qc_algorithms import us_dual_engine_pit as qc

QC_FILE = HERE / "holdings" / "qc_algorithms" / "us_dual_engine_pit.py"
QC_README = HERE / "holdings" / "qc_algorithms" / "README.md"
ABS_PATH_RE = re.compile(r"([A-Za-z]:[/\\]Users[/\\][A-Za-z0-9_.-]+|/Users/[A-Za-z0-9_.-]+|/home/[A-Za-z0-9_.-]+)")


class TestQCAlgorithms(unittest.TestCase):
    def test_01_free_plan_size_ast_and_compliance(self) -> None:
        """驗證 QC 單檔 < 32 KB、AST 合法、零絕對路徑、零禁語零 LaTeX。"""
        raw = QC_FILE.read_bytes()
        self.assertLess(len(raw), 32_768, f"QC 腳本超出免費上限 32 KB：{len(raw)} bytes")
        text = raw.decode("utf-8")
        ast.parse(text, filename=str(QC_FILE))
        self.assertIsNone(ABS_PATH_RE.search(text), "QC 腳本不可夾帶本機絕對路徑")
        assert_clean_debate(text)
        self.assertNotIn("$$", text)
        self.assertIn("DataNormalizationMode.ADJUSTED", text)
        self.assertNotIn("DataNormalizationMode.TOTAL_RETURN", text)
        self.assertIn("_prepare_and_sell_exits", text)
        self.assertIn("_execute_target_buys", text)

        readme_txt = QC_README.read_text(encoding="utf-8")
        self.assertIsNone(ABS_PATH_RE.search(readme_txt))
        assert_clean_debate(readme_txt)
        self.assertNotIn("$$", readme_txt)
        self.assertIn("32 KB", readme_txt)
        self.assertIn("10,000", readme_txt)
        self.assertIn("3.5%", readme_txt)

    def test_02_stage2_template_and_rs_ranking(self) -> None:
        """強勢上行曲線應通過 Stage 2 且 RS 為正；下行跌破均線者應被排除。"""
        # 260 日穩定多頭上升曲線：從 100 穩定漲到 ~190（滿足 Close>SMA50>SMA150>SMA200、距低>=25%、距高<=25%）
        bull = [100.0 * (1.0025 ** i) for i in range(260)]
        ok_b, rs_b = qc.evaluate_stage2_and_rs(bull)
        self.assertTrue(ok_b)
        self.assertIsNotNone(rs_b)
        self.assertGreater(rs_b, 0.0)

        # 下行空頭曲線應不通過
        bear = [200.0 * (0.9975 ** i) for i in range(260)]
        ok_d, rs_d = qc.evaluate_stage2_and_rs(bear)
        self.assertFalse(ok_d)
        self.assertIsNone(rs_d)

        # 高點腰斬（距 52 週高點 > 25%）即使短彈也不應通過
        crash_rebound = [100.0] * 100 + [200.0] * 10 + [130.0 + i * 0.1 for i in range(150)]
        ok_c, _ = qc.evaluate_stage2_and_rs(crash_rebound)
        self.assertFalse(ok_c)

    def test_03_endogenous_deleveraging_and_top10_cap(self) -> None:
        """僅 3 檔合格時自動內生降倉至 45%（餘 55% 轉 SHY）；12 檔合格時只取 RS 前 10 強各 10%。"""
        cands_3 = {
            f"BULL_{k}": [100.0 * ((1.0022 + k * 0.0003) ** i) for i in range(260)]
            for k in range(3)
        }
        cands_3["BEAR_0"] = [200.0 * (0.998 ** i) for i in range(260)]
        w3, cash3 = qc.select_stage2_top_weights(cands_3, top_n=10, max_single_weight=0.15, budget=1.0)
        self.assertEqual(len(w3), 3)
        for v in w3.values():
            self.assertAlmostEqual(v, 0.15, places=6)
        self.assertAlmostEqual(cash3, 0.55, places=6)

        cands_12 = {
            f"S{k:02d}": [100.0 * ((1.0020 + k * 0.0001) ** i) for i in range(260)]
            for k in range(12)
        }
        w10, cash10 = qc.select_stage2_top_weights(cands_12, top_n=10, max_single_weight=0.15, budget=1.0)
        self.assertEqual(len(w10), 10)
        self.assertNotIn("S00", w10)
        self.assertNotIn("S01", w10)
        self.assertIn("S11", w10)
        self.assertAlmostEqual(cash10, 0.0, places=6)

    def test_04_macro_defense_and_dual_momentum_weights(self) -> None:
        """驗證 2A-1 波動控管、空頭全轉 SHY，以及 2A-2 雙動能選強與 1.5x 上限。"""
        # 低波動多頭 SPY（日漲 +0.1%，rv20 ~ 0 -> 鎖 1.0x）
        spy_bull = [100.0 * (1.001 ** i) for i in range(240)]
        qqq_stronger = [100.0 * (1.0018 ** i) for i in range(240)]
        shy_flat = [100.0 * (1.0001 ** i) for i in range(240)]
        w_def = qc.compute_macro_weights("macro_spy_vol18", spy_bull, qqq_stronger, shy_flat, budget=1.0)
        self.assertAlmostEqual(w_def.get("SPY", 0.0), 1.0, places=6)
        self.assertAlmostEqual(w_def.get("SHY", 0.0), 0.0, places=6)

        # 高波動多頭 SPY（近 20 日上下 ±2.5% 震盪，年化波動 ~40%，應依 18%/rv20 自動降倉）
        spy_hi_vol = [100.0 * (1.002 ** i) for i in range(220)]
        for j in range(20):
            spy_hi_vol.append(spy_hi_vol[-1] * (1.025 if j % 2 == 0 else 0.977))
        w_hi = qc.compute_macro_weights("macro_spy_vol18", spy_hi_vol, qqq_stronger, shy_flat, budget=1.0)
        self.assertLess(w_hi.get("SPY", 1.0), 0.70)
        self.assertGreater(w_hi.get("SHY", 0.0), 0.30)

        # 跌破 SMA200 必全轉 SHY
        spy_bear = [200.0 * (0.998 ** i) for i in range(240)]
        w_bear = qc.compute_macro_weights("macro_spy_vol18", spy_bear, spy_bear, shy_flat, budget=1.0)
        self.assertEqual(w_bear, {"SHY": 1.0})

        # 雙動能選中較強之 QQQ 且槓桿上限 1.5x
        w_dual = qc.compute_macro_weights("macro_dual_vol25", spy_bull, qqq_stronger, shy_flat, budget=1.0)
        self.assertIn("QQQ", w_dual)
        self.assertAlmostEqual(w_dual["QQQ"], 1.5, places=6)

    def test_05_full_qcalgorithm_lifecycle_mock_execution(self) -> None:
        """高保真 Lean QCAlgorithm 替身驗證完整生命週期：初始化、宇宙篩選、開盤先賣後買與零執行期例外。"""
        import datetime as dt
        from types import SimpleNamespace
        from unittest import mock

        class _FakeSeries:
            def __init__(self, vals: list[float]) -> None:
                self._vals = vals

            def dropna(self) -> _FakeSeries:
                return self

            def tolist(self) -> list[float]:
                return list(self._vals)

        class _FakeMultiIndex:
            def __init__(self, syms: list[str]) -> None:
                self._syms = syms

            def get_level_values(self, level: int) -> list[str]:
                return list(self._syms) if level == 0 else []

        class _FakeHistoryDF:
            def __init__(self, mapping: dict[str, list[float]]) -> None:
                self._m = mapping
                self.empty = not bool(mapping)
                self.index = _FakeMultiIndex(list(mapping.keys()))

            @property
            def loc(self) -> Any:
                m = self._m

                class _Loc:
                    def __getitem__(self, sym: str) -> dict[str, _FakeSeries]:
                        return {"close": _FakeSeries(m[sym])}

                return _Loc()

        class _FakePortfolio(dict):
            def __init__(self, total_val: float, holdings: dict[str, SimpleNamespace]) -> None:
                super().__init__(holdings)
                self.total_portfolio_value = total_val

        class _FakeQCBase:
            def __init__(self) -> None:
                self.time = dt.datetime(2025, 1, 2, 9, 15)
                self.is_warming_up = False
                self.universe_settings = SimpleNamespace(resolution=None, data_normalization_mode=None)
                self.settings = SimpleNamespace(free_portfolio_value_percentage=0.0)
                self.scheduled: list[tuple[Any, Any, Any]] = []
                self.moo_orders: list[tuple[str, int]] = []
                self.mkt_orders: list[tuple[str, int]] = []
                self.debug_logs: list[str] = []
                self.sec_init = None
                self.universe_fns = None
                self.securities: dict[str, SimpleNamespace] = {}
                self.portfolio = _FakePortfolio(100_000.0, {})
                self.schedule = SimpleNamespace(on=lambda d, t, fn: self.scheduled.append((d, t, fn)))
                self.date_rules = SimpleNamespace(month_start=lambda s: ("month_start", s))
                self.time_rules = SimpleNamespace(
                    before_market_open=lambda s, m: ("before_open", s, m),
                    after_market_open=lambda s, m: ("after_open", s, m),
                )
                self._hist_map: dict[str, list[float]] = {}

            def set_start_date(self, y: int, m: int, d: int) -> None:
                self.start = (y, m, d)

            def set_end_date(self, y: int, m: int, d: int) -> None:
                self.end = (y, m, d)

            def set_cash(self, cash: float) -> None:
                self.init_cash = cash

            def set_security_initializer(self, fn: Any) -> None:
                self.sec_init = fn

            def add_equity(self, ticker: str, _res: Any) -> SimpleNamespace:
                self.securities[ticker] = SimpleNamespace(price=100.0)
                return SimpleNamespace(symbol=ticker)

            def set_benchmark(self, sym: str) -> None:
                self.bench = sym

            def add_universe(self, coarse_fn: Any, fine_fn: Any) -> None:
                self.universe_fns = (coarse_fn, fine_fn)

            def history(self, syms: list[str], _n: int, _res: Any) -> _FakeHistoryDF:
                return _FakeHistoryDF({s: self._hist_map[s] for s in syms if s in self._hist_map})

            def market_on_open_order(self, sym: str, qty: int) -> None:
                self.moo_orders.append((sym, qty))

            def market_order(self, sym: str, qty: int) -> None:
                self.mkt_orders.append((sym, qty))

            def debug(self, msg: str) -> None:
                self.debug_logs.append(msg)

        # 建立繼承 _FakeQCBase 的演算法替身類別，執行真實 UAnalyzeDualEnginePITAlgorithm 方法
        class _TestableAlgo(qc.UAnalyzeDualEnginePITAlgorithm, _FakeQCBase):
            pass

        fake_res = SimpleNamespace(DAILY="DAILY")
        fake_norm = SimpleNamespace(ADJUSTED="ADJUSTED")

        def _fake_slip(v: float) -> tuple[str, float]:
            return ("slip", v)

        with (
            mock.patch.object(qc, "Resolution", fake_res),
            mock.patch.object(qc, "DataNormalizationMode", fake_norm),
            mock.patch.object(qc, "ConstantSlippageModel", _fake_slip),
            mock.patch.object(qc, "MODE", "rot_stage2_top10"),
        ):
            algo = _TestableAlgo()
            algo.initialize()
            self.assertEqual(algo.universe_settings.data_normalization_mode, "ADJUSTED")
            self.assertAlmostEqual(algo.settings.free_portfolio_value_percentage, 0.01)
            self.assertEqual(len(algo.scheduled), 2)
            self.assertEqual(algo.scheduled[0][1][0], "before_open")
            self.assertEqual(algo.scheduled[1][1][0], "after_open")

            # 驗證 _init_security 套用 ADJUSTED 與 10 bps 滑價
            rec_sec: dict[str, Any] = {}
            fake_sec = SimpleNamespace(
                set_data_normalization_mode=lambda m: rec_sec.__setitem__("norm", m),
                set_slippage_model=lambda m: rec_sec.__setitem__("slip", m),
            )
            algo._init_security(fake_sec)
            self.assertEqual(rec_sec["norm"], "ADJUSTED")
            self.assertEqual(rec_sec["slip"], ("slip", 0.001))

            # 驗證 Coarse + Fine PIT 宇宙篩選（過濾非科技／低價股）
            coarse_items = [
                SimpleNamespace(symbol="NVDA", has_fundamental_data=True, price=120.0, dollar_volume=5e9),
                SimpleNamespace(symbol="MSFT", has_fundamental_data=True, price=400.0, dollar_volume=4e9),
                SimpleNamespace(symbol="PENNY", has_fundamental_data=True, price=2.0, dollar_volume=5e8),
                SimpleNamespace(symbol="OLD_LOSER", has_fundamental_data=True, price=50.0, dollar_volume=1e8),
            ]
            c_syms = algo._coarse_filter(coarse_items)
            self.assertNotIn("PENNY", c_syms)

            fine_items = [
                SimpleNamespace(
                    symbol="NVDA", market_cap=3e12,
                    security_reference=SimpleNamespace(exchange_id="NAS"),
                    asset_classification=SimpleNamespace(morningstar_sector_code=311),
                ),
                SimpleNamespace(
                    symbol="MSFT", market_cap=2.8e12,
                    security_reference=SimpleNamespace(exchange_id="NAS"),
                    asset_classification=SimpleNamespace(morningstar_sector_code=311),
                ),
                SimpleNamespace(
                    symbol="UTIL", market_cap=5e10,
                    security_reference=SimpleNamespace(exchange_id="NYS"),
                    asset_classification=SimpleNamespace(morningstar_sector_code=207),
                ),
            ]
            f_syms = algo._fine_filter(fine_items)
            self.assertEqual(f_syms, ["NVDA", "MSFT"])

            # 假設前期持有已被淘汰之 OLD_LOSER，且 NVDA/MSFT 均為 Stage 2 強勢股（2 檔 → 各 15%，餘 70% 泊 SHY）
            algo.securities["NVDA"] = SimpleNamespace(price=120.0)
            algo.securities["MSFT"] = SimpleNamespace(price=400.0)
            algo.securities["OLD_LOSER"] = SimpleNamespace(price=50.0)
            algo.portfolio = _FakePortfolio(
                100_000.0,
                {
                    "OLD_LOSER": SimpleNamespace(invested=True, quantity=400, holdings_value=20_000.0),
                    "NVDA": SimpleNamespace(invested=False, quantity=0, holdings_value=0.0),
                    "MSFT": SimpleNamespace(invested=False, quantity=0, holdings_value=0.0),
                    "SHY": SimpleNamespace(invested=False, quantity=0, holdings_value=0.0),
                },
            )
            algo._hist_map = {
                "NVDA": [100.0 * (1.003 ** i) for i in range(260)],
                "MSFT": [100.0 * (1.0025 ** i) for i in range(260)],
            }

            # 階段一：開盤前只送清倉賣單（負股數），不得夾雜任何買單
            algo._prepare_and_sell_exits()
            self.assertEqual(algo.moo_orders, [("OLD_LOSER", -400)])
            self.assertEqual(algo.mkt_orders, [])

            # 階段二：開盤後 1 分鐘只送買單（正股數），涵蓋 NVDA、MSFT 與內生降倉轉泊之 SHY，且確實預留 1% 購買力緩衝
            algo._execute_target_buys()
            buy_map = {s: q for s, q in algo.mkt_orders if q > 0}
            self.assertEqual(set(buy_map), {"NVDA", "MSFT", "SHY"})
            # 100,000 × (1 - 0.01) × 0.15 / 120 = 123 股（無緩衝為 125 股），驗證緩衝真正在手動算股數生效
            self.assertEqual(buy_map["NVDA"], int(100_000.0 * (1.0 - qc.FREE_CASH_BUFFER) * 0.15 / 120.0))
            self.assertEqual(algo._order_count, 4)

            algo.on_end_of_algorithm()
            self.assertTrue(any("總委託筆數=4" in msg for msg in algo.debug_logs))


if __name__ == "__main__":
    unittest.main(verbosity=2)
