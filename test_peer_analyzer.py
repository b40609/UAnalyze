import sys
import os
import json
import subprocess
from pathlib import Path

# 設置路徑
sys.path.append(str(Path(__file__).parent / "uanalyze-mcp"))
from uanalyze_peer_analyzer import UAnalyzePeerAnalyzer

def test_targets():
    targets = ["2467", "6187", "3017"]
    analyzer = UAnalyzePeerAnalyzer()

    print("================================================================================")
    print("【UAnalyze 工作包 B：同業橫斷面比價與財報熱圖 (Peer Comparison & Heatmap) 驗證】")
    print("================================================================================\n")

    for code in targets:
        print(f"\n==================== [測試標的：{code}] ====================")
        res = analyzer.generate_peer_matrix(code, max_peers=5)
        
        # 檢驗回傳結構
        print(f"標的名稱: {res.get('target_name')} | 所屬產業: {res.get('main_industry')}")
        print(f"同儕清單: {list(res.get('peers_data', {}).keys())}")
        print(f"族群中位數: 毛利率 {res.get('peer_medians', {}).get('gross_margin_median')}% | DOIH {res.get('peer_medians', {}).get('doih_median')}天 | 本益比 {res.get('peer_medians', {}).get('pe_median')}倍")
        
        # 四象限分類
        t_quad = res.get('quadrant_matrix', {}).get('details', {}).get(code, {})
        print(f"四象限分類: {t_quad.get('quadrant_label')} (毛利率 {t_quad.get('latest_gross_margin')}%, 週轉率 {t_quad.get('inventory_turnover_rate')}次)")
        
        # 存貨一階與二階斜率
        inv = res.get('inventory_slopes', {})
        print(f"存貨最新季度: {inv.get('latest_quarter')} | 存貨總額: {inv.get('latest_inventory_total_kntd')} 千元")
        print(f"一階斜率 QoQ: {inv.get('latest_slope_1st_qoq_pct')}% | 二階斜率: {inv.get('latest_slope_2nd_acceleration_pct')}%")
        print(f"動力學狀態: {inv.get('latest_dynamic_state')}")
        print(f"作弊工具信號: {inv.get('cheat_tool_signal')}")
        
        # 輸出完整 Markdown 報告片段
        md = analyzer.format_markdown_report(res)
        report_file = Path(__file__).parent / f"peer_report_{code}.md"
        with open(report_file, "w", encoding="utf-8") as f:
            f.write(md)
        print(f"已產出專業報告至: {report_file.name} (大小: {len(md)} bytes)")

def test_mcp_json_rpc():
    print("\n==================== [測試 MCP JSON-RPC 工具調用] ====================")
    server_path = Path(__file__).parent / "uanalyze-mcp" / "server.js"
    
    # 構造 JSON-RPC 請求
    init_msg = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "test-client", "version": "1.0.0"}
        }
    })
    
    call_msg = json.dumps({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {
            "name": "uanalyze_peer_matrix",
            "arguments": {
                "stock_code": "2467",
                "max_peers": 3,
                "format": "markdown"
            }
        }
    })
    
    proc = subprocess.Popen(
        ["node", str(server_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8"
    )
    
    out, err = proc.communicate(input=f"{init_msg}\n{call_msg}\n", timeout=60)
    lines = [l.strip() for l in out.strip().split("\n") if l.strip()]
    print(f"MCP 伺服器響應行數: {len(lines)}")
    if len(lines) >= 2:
        call_resp = json.loads(lines[1])
        print("JSON-RPC 響應 ID:", call_resp.get("id"))
        content = call_resp.get("result", {}).get("content", [])
        if content:
            snippet = content[0].get("text", "")[:300]
            print("MCP 工具輸出預覽:\n", snippet)
            print("✅ MCP 工具 uanalyze_peer_matrix JSON-RPC 驗證成功！")
    else:
        print("MCP 回應不如預期:", out, err)

if __name__ == "__main__":
    test_targets()
    test_mcp_json_rpc()
