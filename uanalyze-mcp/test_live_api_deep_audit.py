import os
import sys
import time
import json
import ssl
import urllib.request
import urllib.error
from pathlib import Path

# 加入模組路徑
sys.path.insert(0, str(Path(__file__).parent))

from uanalyze_client import UAnalyzeClient

def audit_live_apis():
    client = UAnalyzeClient()
    test_stocks = ["6187", "2327", "2330", "3037"]
    
    endpoints = [
        ("PerShareValueForValuationModel", "每股評價指標 (FCF/本業EPS)"),
        ("Consensus_EPS_Estimatetable_R0001", "法人盈餘預估修正 (Consensus)"),
        ("CurrentContractLiabilitiesVSRevenue", "合約負債 vs 營收"),
        ("RevenueAndMargin", "營收與三率趨勢"),
        ("DuPontAnalysis", "杜邦分析"),
        ("PE_Band", "本益比河流圖"),
        ("PB_Band", "淨值比河流圖"),
        ("StockComparisonStockPool", "同業比較股票池"),
        ("TWSECrashStatistics", "崩盤跌幅統計"),
        ("FinancialRatio", "財務比率 (存銷比/DOIH)"),
        ("StockComparison", "同業比較全套指標"),
        ("StatementOfFinancialPosition", "資產負債表 (存貨/合約負債歷史)")
    ]
    
    report_data = {
        "summary": {},
        "stock_endpoint_results": {},
        "gidp_results": {},
        "data_anomalies": []
    }
    
    print("=" * 80)
    print("【UAnalyze 實盤 API 深度連線與風控排查】")
    print(f"測試時間: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"測試標的: {test_stocks}")
    print("=" * 80)

    # 1. 測試 cronjob 官方端點
    for code in test_stocks:
        print(f"\n>>> 正在排查標的: {code} ...")
        report_data["stock_endpoint_results"][code] = {}
        
        for ep, ep_name in endpoints:
            url = f"https://cronjob.uanalyze.com.tw/data_fetch/api/{ep}/{code}"
            req = urllib.request.Request(url, headers=client.base_headers, method="GET")
            
            start_t = time.time()
            status_code = None
            latency_ms = None
            error_msg = None
            data_keys = []
            has_data = False
            raw_data = None
            
            try:
                with urllib.request.urlopen(req, context=client.ctx, timeout=15) as resp:
                    status_code = resp.status
                    latency_ms = round((time.time() - start_t) * 1000, 1)
                    raw_bytes = resp.read()
                    raw_data = json.loads(raw_bytes.decode("utf-8"))
                    
                    if "data" in raw_data:
                        has_data = True
                        if isinstance(raw_data["data"], dict):
                            data_keys = list(raw_data["data"].keys())
                        elif isinstance(raw_data["data"], list):
                            data_keys = [f"list_len_{len(raw_data['data'])}"]
            except urllib.error.HTTPError as e:
                status_code = e.code
                latency_ms = round((time.time() - start_t) * 1000, 1)
                error_msg = f"HTTP {e.code}: {e.reason}"
            except urllib.error.URLError as e:
                status_code = "TIMEOUT/DNS_ERROR"
                latency_ms = round((time.time() - start_t) * 1000, 1)
                error_msg = str(e.reason)
            except Exception as e:
                status_code = "EXCEPTION"
                latency_ms = round((time.time() - start_t) * 1000, 1)
                error_msg = str(e)
                
            res_entry = {
                "endpoint": ep,
                "name": ep_name,
                "status_code": status_code,
                "latency_ms": latency_ms,
                "has_data": has_data,
                "data_keys": data_keys[:8],
                "error": error_msg
            }
            report_data["stock_endpoint_results"][code][ep] = res_entry
            
            status_str = f"[{status_code}]" if status_code == 200 else f"[ALERT {status_code}]"
            print(f"  {status_str} {ep:35s} | 耗時: {latency_ms:6.1f}ms | 資料: {has_data} | 欄位: {data_keys[:5]}")
            if error_msg:
                print(f"      -> 異常: {error_msg}")
            
            # 頻率緩衝 100ms 防止觸發風控
            time.sleep(0.1)

    # 2. 測試全市場清單 (StockPool)
    print("\n>>> 正在排查全市場清單 StockPool ...")
    url_pool = "https://cronjob.uanalyze.com.tw/data_fetch/api/StockPool"
    req_pool = urllib.request.Request(url_pool, headers=client.base_headers, method="GET")
    start_t = time.time()
    try:
        with urllib.request.urlopen(req_pool, context=client.ctx, timeout=15) as resp:
            latency_ms = round((time.time() - start_t) * 1000, 1)
            raw_data = json.loads(resp.read().decode("utf-8"))
            pool_count = len(raw_data.get("data", []))
            print(f"  [{resp.status}] StockPool | 耗時: {latency_ms}ms | 股票檔數: {pool_count}")
            report_data["summary"]["stock_pool_count"] = pool_count
            report_data["summary"]["stock_pool_status"] = resp.status
    except Exception as e:
        print(f"  [ERROR] StockPool 失敗: {e}")
        report_data["summary"]["stock_pool_error"] = str(e)

    # 3. 測試法說會端點 (GIDP us-transcripts)
    print("\n>>> 正在排查法說會逐字稿端點 (GIDP) ...")
    gidp_stocks = ["TSM", "2330", "6187", "2327"]
    for g_code in gidp_stocks:
        res = client.get_transcripts_list(g_code, limit=3)
        print(f"  法說會逐字稿 [{g_code}]: error={res.get('error')}, total={res.get('total')}, data_len={len(res.get('data', [])) if isinstance(res.get('data'), list) else 0}")
        report_data["gidp_results"][g_code] = {
            "error": res.get("error"),
            "total": res.get("total"),
            "items_count": len(res.get("data", [])) if isinstance(res.get("data"), list) else 0
        }

    # 4. 儲存排查結果
    out_file = Path(__file__).parent / "api_audit_results.json"
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(report_data, f, ensure_ascii=False, indent=2)
    print(f"\n[OK] 排查數據已存檔至: {out_file}")

if __name__ == "__main__":
    audit_live_apis()
