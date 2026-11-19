# -*- coding: utf-8 -*-
"""
端對端測試腳本：test_commodity_tracker.py (工作包 C)
驗證優分析原物料行情監控引擎、毛利率敏感度連動模型與 MCP Server 整合
嚴禁 Mock/造假數據，確保真實端對端測試通過
"""

import os
import sys
import json
import time
import subprocess
from pathlib import Path

# 將 uanalyze-mcp 加入路徑
MCP_DIR = Path(__file__).parent / "uanalyze-mcp"
if not MCP_DIR.exists():
    MCP_DIR = Path(__file__).parent
sys.path.insert(0, str(MCP_DIR))

from uanalyze_commodity_tracker import CommodityTracker, MarginSensitivityModel, COMMODITY_CONFIG

def test_commodity_tracker_live():
    print("\n" + "="*70)
    print("【測試 1】 原物料行情抓取與指標計算實測 (Live Real Data)")
    print("="*70)

    tracker = CommodityTracker(cache_ttl_seconds=3600)
    test_keys = ["COPPER", "GOLD", "SILVER", "ALUMINUM", "OIL_WTI"]
    
    trends = tracker.get_all_commodity_trends(keys=test_keys)
    assert len(trends) == len(test_keys), f"預期抓取 {len(test_keys)} 項原物料，實際獲取 {len(trends)}"

    for k in test_keys:
        item = trends.get(k)
        assert item is not None, f"原物料 {k} 不存在於回傳字典中"
        assert "error" not in item, f"原物料 {k} 抓取發生錯誤: {item.get('error')}"
        
        p = item["latest_price"]
        unit = item["unit"]
        s30 = item["slope_30d_pct"]
        s90 = item["slope_90d_pct"]
        pctile = item["percentile_1y"]
        status = item["trend_status"]

        assert p > 0, f"價格必須大於 0, 實際: {p}"
        assert -100.0 <= s30 <= 300.0, f"30天斜率異常: {s30}%"
        assert -100.0 <= s90 <= 300.0, f"90天斜率異常: {s90}%"
        assert 0.0 <= pctile <= 100.0, f"1年分位點異常: {pctile}%"
        assert len(status) > 0, "趨勢狀態文字不得為空"

        print(f"  [PASS] {item['name']} ({k}): 現價={p} {unit} | 30d={s30}% | 90d={s90}% | 分位點={pctile}% | 狀態: {status}")

    # 驗證 Markdown 格式化
    md = tracker.format_trends_markdown(trends)
    assert "# 優分析全球關鍵原物料行情監控週報" in md
    assert "| **紐約期銅 (Copper)** |" in md
    print("  [PASS] Markdown 行情總表格式化成功 (長度: %d 字元)" % len(md))


def test_margin_sensitivity_model():
    print("\n" + "="*70)
    print("【測試 2】 個股與產業毛利率成本敏感度連動模型計算")
    print("="*70)

    model = MarginSensitivityModel()

    # 1. 測試奇鋐 (3017) 散熱模組與銅價連動
    res_3017 = model.calculate_sensitivity(stock_code="3017")
    assert res_3017["stock_code"] == "3017"
    assert res_3017["stock_name"] == "奇鋐"
    assert res_3017["industry"] == "散熱模組"
    assert res_3017["commodity_tracked"] == "COPPER"
    assert res_3017["base_gross_margin_pct"] == 24.2
    assert res_3017["elasticity_per_10pct_bps"] > 0
    assert len(res_3017["matrix_2d"]) == 5  # 5 種轉嫁率
    
    # 檢查二維矩陣點位
    sample_pt = res_3017["matrix_2d"]["轉嫁率 50%"]
    assert len(sample_pt) == 7  # 7 種價格情境
    print(f"  [PASS] 奇鋐 (3017) 敏感度計算成功: 基準毛利={res_3017['base_gross_margin_pct']}% | 防禦評級={res_3017['resilience_rating']}")

    # 2. 測試順德 (2351) 導線架與銅價連動
    res_2351 = model.calculate_sensitivity(stock_code="2351")
    assert res_2351["stock_name"] in ["順德", "2351"]
    assert res_2351["industry"] == "導線架"
    assert res_2351["base_gross_margin_pct"] in [17.5, 18.5]
    print(f"  [PASS] 順德 (2351) 敏感度計算成功: 基準毛利={res_2351['base_gross_margin_pct']}% | 防禦評級={res_2351['resilience_rating']}")

    # 3. 測試嘉澤 (3533) 連接器與線束連動
    res_3533 = model.calculate_sensitivity(stock_code="3533")
    assert res_3533["stock_name"] in ["嘉澤", "3533"]
    assert res_3533["industry"] == "連接器與線束"
    assert res_3533["base_gross_margin_pct"] in [48.5, 38.0]
    print(f"  [PASS] 嘉澤 (3533) 敏感度計算成功: 基準毛利={res_3533['base_gross_margin_pct']}% | 防禦評級={res_3533['resilience_rating']}")

    # 4. 驗證 Markdown 決策報告
    md_report = model.format_sensitivity_markdown(res_3017)
    assert "# 原物料價格波動對 奇鋐 (3017) 毛利率敏感度連動模型報告" in md_report
    assert "二維敏感度矩陣" in md_report
    print("  [PASS] 毛利敏感度 Markdown 報告產生成功 (長度: %d 字元)" % len(md_report))


def test_mcp_server_integration():
    print("\n" + "="*70)
    print("【測試 3】 MCP Server (server.js) JSON-RPC 協議端對端實測")
    print("="*70)

    server_js = MCP_DIR / "server.js"
    assert server_js.exists(), f"server.js 不存在: {server_js}"

    # 啟動 server.js 進程
    proc = subprocess.Popen(
        ["node", str(server_js)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        cwd=str(MCP_DIR)
    )

    try:
        # 1. 握手 initialize
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}}
        }
        proc.stdin.write(json.dumps(init_req) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        init_resp = json.loads(line)
        assert init_resp.get("id") == 1
        print("  [PASS] MCP initialize 握手成功")

        # 2. tools/list 檢查工具註冊
        list_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        proc.stdin.write(json.dumps(list_req) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        list_resp = json.loads(line)
        tool_names = [t["name"] for t in list_resp.get("result", {}).get("tools", [])]
        assert "uanalyze_get_commodity_trends" in tool_names, "未找到 uanalyze_get_commodity_trends 工具"
        assert "uanalyze_calculate_margin_sensitivity" in tool_names, "未找到 uanalyze_calculate_margin_sensitivity 工具"
        print(f"  [PASS] tools/list 工具註冊成功 (總計包含 {len(tool_names)} 個工具，含新增的 2 個原物料工具)")

        # 3. tools/call uanalyze_get_commodity_trends
        call_req_1 = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "uanalyze_get_commodity_trends",
                "arguments": {"commodities": "COPPER,GOLD", "format": "json"}
            }
        }
        proc.stdin.write(json.dumps(call_req_1) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        call_resp_1 = json.loads(line)
        assert call_resp_1.get("id") == 3
        text_content = call_resp_1["result"]["content"][0]["text"]
        trends_json = json.loads(text_content)
        assert "COPPER" in trends_json and "GOLD" in trends_json
        print("  [PASS] tools/call uanalyze_get_commodity_trends 呼叫成功，正確獲取 COPPER & GOLD 行情")

        # 4. tools/call uanalyze_calculate_margin_sensitivity
        call_req_2 = {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "uanalyze_calculate_margin_sensitivity",
                "arguments": {"stock_code": "3017", "format": "markdown"}
            }
        }
        proc.stdin.write(json.dumps(call_req_2) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        call_resp_2 = json.loads(line)
        assert call_resp_2.get("id") == 4
        md_content = call_resp_2["result"]["content"][0]["text"]
        assert "奇鋐 (3017)" in md_content
        assert "二維敏感度矩陣" in md_content
        print("  [PASS] tools/call uanalyze_calculate_margin_sensitivity 呼叫成功，正確輸出 3017 敏感度矩陣")

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    print("\n" + "="*80)
    print(">>> 開始執行 UAnalyze 工作包 C 端對端整合實測 (無 Mock / 100% 真實數據) <<<")
    print("="*80)
    start_t = time.time()
    
    test_commodity_tracker_live()
    test_margin_sensitivity_model()
    test_mcp_server_integration()

    elapsed = round(time.time() - start_t, 2)
    print("\n" + "="*80)
    print(f">>> [SUCCESS] 全數測試通過！總耗時: {elapsed} 秒 <<<")
    print("="*80 + "\n")
