"""效能閘門（perf_gate.py）自己的測試：閘門在快取有效時要過、快取失效時要紅、每一條預算都真的會擋。

全離線：合成資料庫造在暫存資料夾，不碰 private/。
"""
from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

MCP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MCP_DIR))

import perf_gate as G
from holdings import fundamentals as F

GOOD = {"cold_s": 6.0, "warm_s": 0.07, "bridge_s": 0.5, "universe": 2000.0}


class TestBudgets(unittest.TestCase):
    def test_measured_numbers_pass(self):
        self.assertEqual(G.evaluate(GOOD), [])

    def test_each_budget_blocks_on_its_own(self):
        cases = {
            "暖": {**GOOD, "warm_s": G.WARM_BUDGET_S + 0.01, "cold_s": G.COLD_BUDGET_S},
            "快": {**GOOD, "cold_s": 2.0, "warm_s": 2.0 / G.MIN_SPEEDUP + 0.01},
            "端到端": {**GOOD, "bridge_s": G.BRIDGE_BUDGET_S + 0.01},
            "冷": {**GOOD, "cold_s": G.COLD_BUDGET_S + 0.01},
        }
        for word, m in cases.items():
            over = G.evaluate(m)
            self.assertEqual(len(over), 1, f"{word}：{over}")
            self.assertIn(word, over[0])

    def test_pre_cache_numbers_would_fail(self):
        """加快取之前的實測值（每次都重算約 6.9 秒、bridge 約 8 秒）必須被擋下來。"""
        over = G.evaluate({"cold_s": 6.9, "warm_s": 6.9, "bridge_s": 8.1, "universe": 2261.0})
        self.assertEqual(len(over), 3, over)

    def test_exactly_on_budget_passes(self):
        self.assertEqual(G.evaluate({"cold_s": G.WARM_BUDGET_S * G.MIN_SPEEDUP, "warm_s": G.WARM_BUDGET_S,
                                     "bridge_s": G.BRIDGE_BUDGET_S, "universe": 1.0}), [])


class TestGateOnSyntheticDb(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._td = tempfile.TemporaryDirectory()
        cls.db = G.build_synthetic_db(Path(cls._td.name) / "market.db", codes=500)

    @classmethod
    def tearDownClass(cls):
        cls._td.cleanup()

    def test_synthetic_db_has_market_scale_shape(self):
        import sqlite3
        con = sqlite3.connect(str(self.db))
        try:
            n = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("revenue", "fin_market", "per", "insti", "market_quotes")}
        finally:
            con.close()
        self.assertEqual(n, {"revenue": 500 * G.SYNTH_MONTHS, "fin_market": 500 * G.SYNTH_QUARTERS, "per": 500,
                             "insti": 500 * 60, "market_quotes": 500 * G.SYNTH_DAYS})

    def test_gate_passes_and_exits_zero(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = G.main(["--db", str(self.db)])
        out = buf.getvalue()
        self.assertEqual(code, 0, out)
        self.assertIn("效能閘門：通過", out)
        self.assertIn("500 檔", out)
        self.assertTrue((self.db.parent / F.FUND_CACHE_DIRNAME).exists(), "閘門量的是真的有存快取的那條路")

    def test_gate_goes_red_and_exits_nonzero_when_cache_never_hits(self):
        """把「讀快取」弄壞（永遠沒命中）＝回到每次重算：閘門必須變紅、結束碼非 0。"""
        buf = io.StringIO()
        with mock.patch.object(F, "_load_fund_cache", return_value=None), redirect_stdout(buf):
            code = G.main(["--db", str(self.db)])
        out = buf.getvalue()
        self.assertEqual(code, 1, out)
        self.assertIn("超標：", out)
        self.assertIn("效能閘門：未過", out)

    def test_gate_fails_loudly_when_bridge_output_is_not_the_screen(self):
        """端到端那一段若拿到的不是同一份寬表（例如工具報錯只印錯誤訊息），不能當成「很快」。"""
        real_run = G.subprocess.run

        def fake_run(cmd, **kw):
            proc = real_run(cmd, **kw)
            proc.stdout = '{"error": "boom"}'
            return proc

        with mock.patch.object(G.subprocess, "run", fake_run), self.assertRaises(RuntimeError):
            G.measure(self.db)


if __name__ == "__main__":
    unittest.main(verbosity=2)
