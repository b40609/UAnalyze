"""
=============================================================================
UAnalyze 即時行情源與全台股 API 雙源容災引擎 - 終極實盤驗收測試腳本
=============================================================================
驗收標的：
1. 萬潤 (6187) - TPEX 上櫃股票、CoWoS 設備龍頭 (驗證 694.0 元最新現價與跌停判定)
2. 台積電 (2330) - TWSE 上市股票、全球晶圓代工霸主 (驗證 2100.0 元即時市價)
3. 國巨 (2327) - TWSE 上市股票、被動元件龍頭 (驗證 322.5 元即時市價)
"""

import sys
import os
import json
import time
from pathlib import Path

# 加入模組路徑
sys.path.insert(0, str(Path(__file__).parent))

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from realtime_quote_provider import (
    RealtimeQuoteProvider,
    get_realtime_quote,
    validate_realtime_price,
    RealtimePriceGuardError
)
from uanalyze_client import UAnalyzeClient
from uanalyze_reporter import UAnalyzeReporter

def run_acceptance_tests():
    print("=" * 85)
    print("【UAnalyze 全台股即時現貨雙源容災引擎 & Real-Time Price Guard 實盤驗收】")
    print(f"測試執行時間: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 85)

    test_targets = [
        {"code": "6187", "name": "萬潤", "market": "TPEX 上櫃", "expected_price": 694.0},
        {"code": "2330", "name": "台積電", "market": "TWSE 上市", "expected_price": 2100.0},
        {"code": "2327", "name": "國巨", "market": "TWSE 上市", "expected_price": 322.5}
    ]

    client = UAnalyzeClient()
    reporter = UAnalyzeReporter(client)

    # -------------------------------------------------------------------------
    # 測試項目 1: 實地測試即時市價、漲跌幅、時間戳記、來源
    # -------------------------------------------------------------------------
    print("\n" + "=" * 85)
    print("▶ [測試項目 1] 實地測試萬潤 (6187)、台積電 (2330)、國巨 (2327) 即時現貨行情")
    print("=" * 85)

    quotes_result = {}
    for t in test_targets:
        code = t["code"]
        name = t["name"]
        market = t["market"]
        
        quote = get_realtime_quote(code, force_refresh=True)
        quotes_result[code] = quote
        
        print(f"\n[標的: {code} {name}] ({market})")
        print(f"  ● 最新即時市價: {quote['current_price']} 元")
        print(f"  ● 漲跌 / 幅度: {quote['change']:+.2f} 元 ({quote['change_pct']:+.2f}%)")
        print(f"  ● 跌停鎖死判定: {'🔴 是 (is_limit_down=True)' if quote['is_limit_down'] else '否 (正常撮合)'}")
        print(f"  ● 撮合時間戳記: {quote['trade_time']}")
        print(f"  ● 行情數據來源: {quote['source']}")
        
        # 驗證關鍵數據完整性
        assert quote["stock_code"] == code, f"股票代碼不符: {quote['stock_code']} vs {code}"
        assert quote["current_price"] > 0, f"市價必須大於0: {quote['current_price']}"
        assert quote["trade_time"] is not None, "交易時間不得為空"
        assert quote["source"] in ["TWSE_OFFICIAL_REALTIME", "TPEX_OFFICIAL_REALTIME", "YAHOO_FINANCE_REALTIME"]

    # 特別驗證萬潤 6187 的跌停現價 694.0 元
    q_6187 = quotes_result["6187"]
    print(f"\n★ 萬潤 (6187) 核心現價驗證:")
    print(f"   預期市價: 694.0 元, 實測市價: {q_6187['current_price']} 元 -> 一致: {q_6187['current_price'] == 694.0}")
    print(f"   預期跌幅: -9.99%, 實測跌幅: {q_6187['change_pct']}% -> 跌停確立: {q_6187['is_limit_down']}")
    assert q_6187["current_price"] == 694.0, f"萬潤市價非 694.0: {q_6187['current_price']}"
    assert q_6187["is_limit_down"] is True, "萬潤跌停狀態未成功識別"

    # -------------------------------------------------------------------------
    # 測試項目 2: 驗證 60 秒本地記憶體極短快取與雙源容災 Fallback
    # -------------------------------------------------------------------------
    print("\n" + "=" * 85)
    print("▶ [測試項目 2] 驗證本地 60 秒極短快取與雙源容災 Fallback 機制")
    print("=" * 85)

    t_start = time.time()
    cached_quote = get_realtime_quote("6187")  # 命中快取
    cache_latency = (time.time() - t_start) * 1000.0
    print(f"  ● 快取命中延遲: {cache_latency:.3f} ms (遠小於 10ms)")
    assert cache_latency < 50.0, f"快取讀取過慢: {cache_latency} ms"
    assert cached_quote["current_price"] == 694.0

    # 模擬官方 MIS 故障退守 Yahoo Finance TW 備援
    provider = RealtimeQuoteProvider(cache_ttl_seconds=1)
    provider._fetch_twse_tpex_mis = lambda code: None  # 模擬官方端點故障
    fallback_quote = provider.get_quote("6187", force_refresh=True)
    print(f"  ● 官方故障退守 Yahoo 備援: 現價={fallback_quote['current_price']} 元, 來源={fallback_quote['source']}")
    assert fallback_quote["source"] == "YAHOO_FINANCE_REALTIME", "容災未成功退回 Yahoo Finance"
    assert fallback_quote["current_price"] == 694.0, "Yahoo 備援市價不正確"

    # -------------------------------------------------------------------------
    # 測試項目 3: 驗證 OTC 上櫃股票 (6187 萬潤) API 修復與河流圖/每股評價
    # -------------------------------------------------------------------------
    print("\n" + "=" * 85)
    print("▶ [測試項目 3] 驗證上櫃股票 (OTC 6187 萬潤) 河流圖與每股評價指標防護")
    print("=" * 85)

    # 3.1 測試 PE/PB 河流圖
    pe_pb_res = client.get_pe_pb_bands("6187")
    pe_info = pe_pb_res.get("pe_band", {})
    print(f"  ● 萬潤 (6187) 河流圖當前計算本益比: {pe_info.get('calculated_pe')} 倍")
    print(f"  ● 河流圖吃入之即時現價: {pe_info.get('latest_price')} 元")
    print(f"  ● 河流圖跌停標記: {pe_info.get('is_limit_down')}")
    print(f"  ● 河流圖最新月份價格: {pe_info.get('latest_month_price')}")
    assert pe_info.get("calculated_pe") is not None, "calculated_pe 不得為空"
    assert pe_info.get("latest_price") == 694.0, f"河流圖現價必須為 694.0 元: {pe_info.get('latest_price')}"

    # 3.2 測試 PerShareValue 每股評價指標
    val_res = client.get_per_share_valuation("6187")
    metrics = val_res.get("metrics", {})
    print(f"  ● 萬潤 (6187) 每股指標項目數: {len(metrics)} 項")
    print(f"  ● 包含核心指標: {list(metrics.keys())}")
    print(f"  ● 官方對帳審計軌跡: core_eps={val_res.get('audit_trail', {}).get('core_eps', {}).get('uanalyze_val')} 元")
    assert "error" not in val_res or val_res.get("error") != "No valuation data available", "萬潤評價指標不得回傳空錯誤"
    assert len(metrics) > 0, "萬潤評價指標解析不得為空"

    # -------------------------------------------------------------------------
    # 測試項目 4: 即時市價強制校驗防線 (Real-Time Price Guard) 驗證
    # -------------------------------------------------------------------------
    print("\n" + "=" * 85)
    print("▶ [測試項目 4] 驗證即時市價強制校驗防線 (Real-Time Price Guard)")
    print("=" * 85)

    # 4.1 驗證 DCF 估值模型成功吃入萬潤 6187 之最新市價 694.0 元 (杜絕過期 465 元)
    dcf_res = client.calculate_advanced_dcf(
        base_param=13.74, # 萬潤真實本業 EPS
        growth_1_5=18.0,
        stock_code="6187"
    )
    print(f"  ● DCF 模型吃入之當前市價: {dcf_res['current_price']} 元 (預期 694.0 元)")
    print(f"  ● DCF 合理內在價值: {dcf_res['fair_value']} 元")
    print(f"  ● 潛在漲跌空間 (Upside): {dcf_res['upside_potential_pct']}%")
    print(f"  ● Reverse DCF 市場隱含成長率: {dcf_res['implied_market_g1_pct']}%")
    print(f"  ● 投資評級: {dcf_res['rating']}")
    assert dcf_res["current_price"] == 694.0, f"DCF 吃入之市價非 694.0 元: {dcf_res['current_price']}"

    # 4.2 驗證 Price Guard 防線拒絕無效價格與未授權標的
    guard_triggered = False
    try:
        client.calculate_advanced_dcf(base_param=10.0, growth_1_5=15.0, current_price=-50.0, stock_code=None)
    except RealtimePriceGuardError as e:
        guard_triggered = True
        print(f"  ● [PASS] Real-Time Price Guard 成功阻絕無效價格 (<=0): {e}")
    assert guard_triggered is True, "傳入負數或非法市價時 Price Guard 應強制拋出 RealtimePriceGuardError"

    guard_unknown_triggered = False
    try:
        validate_realtime_price("999999") # 不存在代碼
    except RealtimePriceGuardError as e:
        guard_unknown_triggered = True
        print(f"  ● [PASS] Real-Time Price Guard 成功阻絕無即時行情標的: {e}")
    assert guard_unknown_triggered is True, "無即時行情標的應強制觸發 Price Guard 阻絕"

    # -------------------------------------------------------------------------
    # 測試項目 5: 驗證 Reporter 量化決策評分卡完整吃入最新現價
    # -------------------------------------------------------------------------
    print("\n" + "=" * 85)
    print("▶ [測試項目 5] 實地測試 Reporter 量化評分卡 (6187 萬潤)")
    print("=" * 85)

    card_text = reporter.generate_scorecard("6187", custom_growth_1_5=18.0)
    print(card_text[:1200]) # 印出評分卡核心段落
    assert "694.0 元" in card_text or "694 元" in card_text, "評分卡中未包含萬潤 694.0 元最新現價"
    assert "跌停" in card_text, "評分卡中未標註萬潤跌停狀態"

    print("\n" + "=" * 85)
    print("🎉【全部驗收測試通過！全台股即時現貨雙源行情與 Price Guard 容災引擎已 100% 健全運行！】")
    print("=" * 85)

if __name__ == "__main__":
    run_acceptance_tests()
