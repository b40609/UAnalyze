import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from uanalyze_reporter import UAnalyzeReporter
from realtime_quote_provider import get_realtime_quote

def test_realtime_sentinel():
    print("=" * 80)
    print("【萬潤 6187 即時現貨市價強制校驗防線實測】")
    print("=" * 80)

    # 1. 直接測試底層即時報價
    quote = get_realtime_quote("6187")
    print(f"\n1. 底層即時報價結果: {quote}")
    assert quote["current_price"] == 694.0, f"預期 694.0，實際: {quote['current_price']}"
    assert quote["is_limit_down"] is True, "預期跌停鎖死"
    print("   [PASS] 成功自 TPEX 官方即時 API 獲取萬潤跌停價 694.0 元！")

    reporter = UAnalyzeReporter()

    # 2. 測試不傳入 current_price 時，系統是否自動鎖定最新 694.0 元
    print("\n2. 測試 generate_scorecard('6187') 自動取即時市價...")
    card = reporter.generate_scorecard("6187")
    print("--- 評分卡前 5 行 ---")
    for l in card.splitlines()[:5]:
        print("  ", l)
    assert "694.0" in card, "評分卡未出現即時市價 694.0！"
    assert "465.0" not in card, "評分卡殘留過期價格 465.0！"
    print("   [PASS] 評分卡成功強制鎖定 694.0 元，過期 465 元已徹底絕跡！")

    # 3. 測試外部惡意或錯誤傳入 465.0 元時，系統是否觸發偏離警報並強制鎖定
    print("\n3. 測試惡意傳入 current_price=465.0 時的偏離防線...")
    card_spoofed = reporter.generate_scorecard("6187", current_price=465.0)
    print("--- 攔截結果 ---")
    for l in card_spoofed.splitlines()[:6]:
        print("  ", l)
    assert "嚴重警報" in card_spoofed, "未觸發嚴重警報！"
    assert "偏離" in card_spoofed, "未標明偏離！"
    assert "694.0" in card_spoofed, "未校準為 694.0！"
    print("   [PASS] 成功攔截外部 465.0 假市價，強制校準為 694.0 元真實市價！")

    # 4. 測試投審會備忘錄
    print("\n4. 測試 generate_institutional_report('6187')...")
    memo = reporter.generate_institutional_report("6187")
    print("--- 備忘錄前 5 行 ---")
    for l in memo.splitlines()[:5]:
        print("  ", l)
    assert "694.0" in memo, "備忘錄未出現即時市價 694.0！"
    print("   [PASS] 投審會備忘錄全面對齊即時行情！")

    print("\n" + "=" * 80)
    print("【全項驗證通過】即時行情報價防線已全面加固，杜絕任何歷史過期股價誤導！")
    print("=" * 80)

if __name__ == "__main__":
    test_realtime_sentinel()
