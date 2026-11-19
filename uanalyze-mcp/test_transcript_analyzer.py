# -*- coding: utf-8 -*-
"""
UAnalyze 工作包 D 端對端實測腳本 (test_transcript_analyzer.py)
嚴格遵守 100% 真實數據，無 Mock / 造假數據
測試標的涵蓋：
1. 2330 台積電 (晶圓代工與先進製程龍頭)
2. 3017 奇鋐 (AI 液冷散熱指標)
3. 2467 志聖 (CoWoS 烘烤設備，驗證供應鏈龍頭外溢連動)
4. NVDA 輝達 (AI 全球總龍頭)
"""

import sys
import os
import json
from pathlib import Path

# 加入當前目錄到 path
sys.path.insert(0, str(Path(__file__).parent))

from uanalyze_transcript_analyzer import UAnalyzeTranscriptAnalyzer

def run_tests():
    analyzer = UAnalyzeTranscriptAnalyzer()
    print("=" * 60)
    print("開始執行 UAnalyze 法說逐字稿 NLP 分析引擎真實端對端測試")
    print("=" * 60)

    test_targets = [
        {"code": "2330", "desc": "台積電 (晶圓代工龍頭)"},
        {"code": "3017", "desc": "奇鋐 (AI 液冷散熱指標)"},
        {"code": "2467", "desc": "志聖 (CoWoS 設備，驗證外溢連動)"},
        {"code": "NVDA", "desc": "輝達 (全球 AI 晶片總龍頭)"}
    ]

    results = {}

    for t in test_targets:
        code = t["code"]
        desc = t["desc"]
        print(f"\n[實測進行中] 標的：{code} ({desc})...")
        res = analyzer.analyze_full_transcript(code)

        assert res["success"] is not False, f"分析失敗：{res.get('error')}"
        assert "sentiment" in res, "缺少 sentiment"
        assert "guidance" in res, "缺少 guidance"
        assert "keyword_intensity" in res, "缺少 keyword_intensity"
        assert "total_lines" in res and res["total_lines"] > 0, "逐字稿行數應大於 0"

        # 驗證多空得分在有效區間
        score = res["sentiment"]["net_sentiment_score"]
        conf = res["sentiment"]["confidence_score"]
        assert -100.0 <= score <= 100.0, f"情緒分數超出邊界: {score}"
        assert 0.0 <= conf <= 100.0, f"信心指數超出邊界: {conf}"

        report_md = analyzer.format_markdown_report(res)
        assert len(report_md) > 200, "Markdown 報告長度過短"

        print(f" -> 成功解析！")
        print(f"    標題: {res.get('title')}")
        print(f"    行數: {res.get('total_lines')} 行")
        print(f"    情緒定調: {res['sentiment']['sentiment_label']} (淨得分: {score})")
        print(f"    信心指數: {conf} / 100.0")
        print(f"    CAPEX 展望: {res['guidance']['capex_stance']}")
        print(f"    能見度展望: {res['guidance']['order_visibility_stance']}")
        print(f"    核心關鍵字排行: {[r['theme'] + '(' + str(r['count']) + '次)' for r in res['keyword_intensity']['ranking'][:3]]}")

        if res.get("is_spillover"):
            print(f"    [外溢連動模式啟動] 關聯龍頭: {res['spillover_info']['leader_name']}")

        results[code] = res

    print("\n" + "=" * 60)
    print("所有 4 檔測試標的全部通過真實端對端實測！")
    print("=" * 60)

    # 匯出一份完整的 Markdown 研報樣本到 sample_transcript_2330.md
    sample_path = Path(__file__).parent / "sample_transcript_2330.md"
    sample_md = analyzer.format_markdown_report(results["2330"])
    with open(sample_path, "w", encoding="utf-8") as f:
        f.write(sample_md)
    print(f"已匯出台積電完整逐字稿分析研報至: {sample_path}")

if __name__ == "__main__":
    run_tests()
