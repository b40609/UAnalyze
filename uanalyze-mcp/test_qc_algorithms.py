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
        self.assertIn("待驗證", readme_txt)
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
