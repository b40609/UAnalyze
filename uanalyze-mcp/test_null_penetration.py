import os
import sys
import json
import traceback
from pathlib import Path

# 加入模組路徑
sys.path.insert(0, str(Path(__file__).parent))

from uanalyze_client import UAnalyzeClient
from uanalyze_peer_analyzer import UAnalyzePeerAnalyzer
from uanalyze_screener import UAnalyzeScreener
from uanalyze_reporter import UAnalyzeReporter

def test_null_penetration():
    print("=" * 80)
    print("【數據真實性與空值穿透破壞深度排查 (Null Penetration & Graceful Degradation)】")
    print("=" * 80)
    
    client = UAnalyzeClient()
    peer_analyzer = UAnalyzePeerAnalyzer(client)
    screener = UAnalyzeScreener(client)
    reporter = UAnalyzeReporter(client)
    
    findings = []
    
    # --- 測試 1: DCF 估值引擎面對 None / 0 / 負數 ---
    print("\n[測試 1] DCF 估值引擎面對極端輸入與 None 值...")
    try:
        # base_param is None
        try:
            res = client.calculate_advanced_dcf(base_param=None, growth_1_5=15.0, current_price=100.0)
            print("  [ALERT] base_param=None 未拋錯，回傳:", res.get("fair_value"))
        except TypeError as e:
            print("  [CRITICAL BUG] base_param=None 直接拋出 TypeError 崩潰:", e)
            findings.append({"module": "DCF", "bug": "base_param=None 引發 TypeError", "detail": str(e)})
            
        # current_price is None
        try:
            res = client.calculate_advanced_dcf(base_param=5.0, growth_1_5=15.0, current_price=None)
            print("  [OK/PASS] current_price=None 優雅降級: fair_value=", res.get("fair_value"), "rating=", res.get("rating"))
        except Exception as e:
            print("  [CRITICAL BUG] current_price=None 崩潰:", e)
            findings.append({"module": "DCF", "bug": "current_price=None 引發崩潰", "detail": str(e)})
            
        # base_param <= 0
        try:
            res = client.calculate_advanced_dcf(base_param=-2.0, growth_1_5=15.0, current_price=100.0)
            print("  [INFO] base_param=-2.0: fair_value=", res.get("fair_value"), "status=", res.get("implied_market_g1_status"))
        except Exception as e:
            print("  [BUG] base_param <= 0 崩潰:", e)
            findings.append({"module": "DCF", "bug": "base_param <= 0 崩潰", "detail": str(e)})
            
    except Exception as e:
        print("  DCF 測試異常:", e)

    # --- 測試 2: Reporter 面對 API 回傳 error/空值標的 (例如 2327 國巨，快取中無資料) ---
    print("\n[測試 2] Reporter 評分卡與投審會備忘錄 (以 2327 國巨 進行無快取空值穿透測試)...")
    for test_code in ["2327", "6187", "2330"]:
        print(f"\n  >>> 測試標的: {test_code}")
        try:
            scorecard = reporter.generate_scorecard(test_code)
            # 檢查字串格式化破壞
            bad_patterns = ["None%", "None 倍", "None 天", "無顯著調整%", "無數據%", "None 元"]
            detected = [p for p in bad_patterns if p in scorecard]
            if detected:
                print(f"    [STRING FORMAT BUG] 發現破壞性字串格式化: {detected}")
                findings.append({"module": "Reporter.scorecard", "stock": test_code, "bug": "字串格式化污染", "patterns": detected})
            else:
                print(f"    [PASS] 評分卡格式化正常 (未發現 None% 污染)")
                
            # 檢查評分卡首行
            print("    評分卡第一行:", scorecard.splitlines()[0] if scorecard else "EMPTY")
        except Exception as e:
            print(f"    [CRITICAL CRASH] generate_scorecard({test_code}) 發生未捕捉異常崩潰:")
            traceback.print_exc()
            findings.append({"module": "Reporter.scorecard", "stock": test_code, "bug": "未捕捉異常崩潰", "detail": str(e)})

        try:
            inst_memo = reporter.generate_institutional_report(test_code)
            bad_patterns = ["None%", "None 倍", "None 天", "無顯著調整%", "無數據%"]
            detected = [p for p in bad_patterns if p in inst_memo]
            if detected:
                print(f"    [STRING FORMAT BUG] 投審會備忘錄發現字串格式化污染: {detected}")
                findings.append({"module": "Reporter.institutional", "stock": test_code, "bug": "字串格式化污染", "patterns": detected})
            else:
                print(f"    [PASS] 投審會備忘錄格式化正常")
        except Exception as e:
            print(f"    [CRITICAL CRASH] generate_institutional_report({test_code}) 崩潰:")
            traceback.print_exc()
            findings.append({"module": "Reporter.institutional", "stock": test_code, "bug": "未捕捉異常崩潰", "detail": str(e)})

    # --- 測試 3: PeerAnalyzer 面對非 CoWoS/散熱集群標的 (例如 2327 國巨) ---
    print("\n[測試 3] PeerAnalyzer 同業矩陣與 Markdown 熱圖 (以 2327 國巨 測試)...")
    try:
        matrix = peer_analyzer.generate_peer_matrix("2327", use_cache=False)
        report_md = peer_analyzer.format_markdown_report(matrix)
        
        bad_patterns = ["None%", "None 倍", "None 天", "None 億", "**None%**", "**None 天**", "**None 倍**"]
        detected = [p for p in bad_patterns if p in report_md]
        if detected:
            print(f"  [STRING FORMAT BUG] 同業矩陣發現 None% 污染: {detected}")
            findings.append({"module": "PeerAnalyzer", "stock": "2327", "bug": "字串格式化 None% 污染", "patterns": detected})
        else:
            print("  [PASS] 同業矩陣格式化正常")
            
        # 檢查 2327 是否在 fallback_map 或 cluster 中
        print("  2327 所屬同儕群總數:", matrix.get("total_peers_count"), "同儕代碼:", matrix.get("peer_codes"))
        if matrix.get("total_peers_count") == 1 and matrix.get("peer_codes") == ["2327"]:
            print("  [WARNING] 2327 缺乏同儕池 fallback，導致同儕矩陣僅剩自己一人！")
            findings.append({"module": "PeerAnalyzer", "stock": "2327", "bug": "同儕池孤立 (Single Peer Isolation)", "detail": "無 fallback 同儕池且 API 斷線時僅剩單一標的"})
    except Exception as e:
        print("  [CRITICAL CRASH] PeerAnalyzer 崩潰:")
        traceback.print_exc()
        findings.append({"module": "PeerAnalyzer", "stock": "2327", "bug": "未捕捉異常崩潰", "detail": str(e)})

    # --- 測試 4: Screener 選股掃描器面對空值與排序 ---
    print("\n[測試 4] Screener 策略選股掃描 (排序與 None 值比較)...")
    try:
        # 建立模擬含有 None 值的掃描數據
        test_factors = [
            {"stock_code": "1111", "stock_name": "測試A", "contract_qoq_growth_pct": None, "revision_slope_pct": None, "roe_pct": None, "roic_pct": None, "is_peaked_and_reversing": False},
            {"stock_code": "2222", "stock_name": "測試B", "contract_qoq_growth_pct": 20.5, "revision_slope_pct": -5.0, "roe_pct": 15.0, "roic_pct": 12.0, "is_peaked_and_reversing": True},
            {"stock_code": "3333", "stock_name": "測試C", "contract_qoq_growth_pct": -10.0, "revision_slope_pct": 8.0, "roe_pct": None, "roic_pct": 18.0, "is_peaked_and_reversing": False}
        ]
        # 測試排序
        test_factors.sort(
            key=lambda x: (
                x.get("is_peaked_and_reversing", False),
                x.get("contract_qoq_growth_pct") or -999,
                x.get("revision_slope_pct") or -999
            ),
            reverse=True
        )
        print("  [PASS] 排序邏輯具備 `or -999` 保護，未發生 TypeError 排序崩潰！")
        
        # 測試 Markdown 表格生成
        mock_result = {
            "strategy": "cheat_tool",
            "strategy_desc": "作弊工具測試",
            "total_scanned": 3,
            "matched_count": 3,
            "matched_stocks": test_factors
        }
        screener_md = screener.generate_markdown_report(mock_result)
        bad_patterns = ["None%", "None 倍", "None 天", "無顯著調整%"]
        detected = [p for p in bad_patterns if p in screener_md]
        if detected:
            print(f"  [STRING FORMAT BUG] 選股矩陣發現 None% 污染: {detected}")
            findings.append({"module": "Screener", "bug": "字串格式化污染", "patterns": detected})
        else:
            print("  [PASS] Screener 格式化正常")
    except Exception as e:
        print("  [CRITICAL CRASH] Screener 測試崩潰:")
        traceback.print_exc()
        findings.append({"module": "Screener", "bug": "未捕捉異常崩潰", "detail": str(e)})

    # --- 彙整輸出報告 ---
    print("\n" + "=" * 80)
    print(f"【排查結果總結】共發現 {len(findings)} 個潛在重大隱患 / Bug：")
    for idx, f in enumerate(findings, 1):
        print(f"  {idx}. [{f['module']}] {f['bug']}: {f.get('detail') or f.get('patterns')}")
    print("=" * 80)

if __name__ == "__main__":
    test_null_penetration()
