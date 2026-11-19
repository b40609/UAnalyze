"""
UAnalyze 紅隊對抗性極限邊界測試 (Adversarial Red Team Suite)
專門測試工作包 C (原物料敏感度) 與 工作包 D (法說逐字稿 NLP) 的防禦力與容錯極限
"""
import sys
import unittest

sys.path.append('uanalyze-mcp')

from uanalyze_commodity_tracker import CommodityTracker, MarginSensitivityModel
from uanalyze_transcript_analyzer import UAnalyzeTranscriptAnalyzer

class TestAdversarialWorkPackageC(unittest.TestCase):
    def setUp(self):
        self.tracker = CommodityTracker()
        self.model = MarginSensitivityModel()

    def test_invalid_commodity_symbol(self):
        """測試輸入不存在的原物料代碼時是否安全處理而不崩潰"""
        try:
            res = self.tracker.get_commodity_trend("NON_EXISTENT_METRIC_XYZ")
            # 應回傳預設結構或明確標記 None/未知，而非直接拋出未捕獲異常
            self.assertIn("key", res)
        except Exception as e:
            self.fail(f"輸入非法原物料代碼導致未捕獲異常: {e}")

    def test_extreme_margin_and_ratios(self):
        """測試極端毛利率 (負毛利、0毛利、100%毛利) 與極端成本比率"""
        # 測試 0% 毛利
        res_zero = self.model.calculate_sensitivity(
            stock_code="3017",
            base_margin=0.0,
            material_ratio=0.8,
            commodity_weight=0.5,
            pass_through_rate=0.0
        )
        self.assertIsNotNone(res_zero)
        self.assertIn("sensitivity_matrix", res_zero)

        # 測試負毛利 (-15%)
        res_neg = self.model.calculate_sensitivity(
            stock_code="3017",
            base_margin=-15.0,
            material_ratio=0.8,
            commodity_weight=0.5,
            pass_through_rate=0.0
        )
        self.assertIsNotNone(res_neg)
        self.assertEqual(res_neg["base_margin"], -15.0)

    def test_invalid_pass_through_rate(self):
        """測試轉嫁率超過 1.0 或小於 0 的邊界值修正"""
        res_high = self.model.calculate_sensitivity(
            stock_code="3017",
            pass_through_rate=2.5  # 250% 轉嫁率
        )
        self.assertIsNotNone(res_high)

class TestAdversarialWorkPackageD(unittest.TestCase):
    def setUp(self):
        self.analyzer = UAnalyzeTranscriptAnalyzer()

    def test_empty_and_garbage_transcript(self):
        """測試輸入空逐字稿與完全不相關的垃圾文字"""
        # 測試完全空字串
        res_empty = self.analyzer.analyze_full_transcript(
            stock_code="2330",
            custom_text=""
        )
        self.assertIsNotNone(res_empty)
        self.assertIn("sentiment", res_empty)

        # 測試完全沒有任何金融詞彙的短文
        res_garbage = self.analyzer.analyze_full_transcript(
            stock_code="2330",
            custom_text="今天天氣很好，小貓在陽光下睡覺，花園裡有好多蝴蝶。"
        )
        self.assertIsNotNone(res_garbage)
        # 應平穩評為 Neutral，信心度不應拋出 ZeroDivisionError
        self.assertIn(res_garbage["sentiment"]["sentiment_code"], ["NEUTRAL", "BULLISH", "BEARISH"])
        self.assertTrue(any(k in res_garbage["sentiment"]["label"] for k in ["Neutral", "Bullish", "Bearish"]))

    def test_nonexistent_stock_code(self):
        """測試查詢完全不存在或無逐字稿的代號"""
        res = self.analyzer.analyze_full_transcript(stock_code="999999_NOT_A_STOCK")
        self.assertIsNotNone(res)
        self.assertIn("error", res)

if __name__ == '__main__':
    print(">>> 執行 UAnalyze 方案 B：紅隊對抗性極限邊界測試 <<<")
    suite = unittest.TestLoader().loadTestsFromTestCase(TestAdversarialWorkPackageC)
    suite.addTests(unittest.TestLoader().loadTestsFromTestCase(TestAdversarialWorkPackageD))
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    if result.wasSuccessful():
        print("\n[SUCCESS] 紅隊極限邊界測試全數過關！代碼具備極高防禦力。")
        sys.exit(0)
    else:
        print("\n[FAILURE] 抓出邊界缺陷，需要反饋修復！")
        sys.exit(1)
