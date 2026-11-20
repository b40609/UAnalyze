import os
import sys
from pathlib import Path

# Add uanalyze-mcp to path
sys.path.insert(0, str(Path(__file__).parent))
from uanalyze_client import UAnalyzeClient

def test_proxy_initialization():
    # 測試 1: 未設定 proxy 時 opener 為 None
    c1 = UAnalyzeClient(proxy="")
    assert c1.opener is None, "未設定 proxy 時 opener 應為 None"
    print("PASS 1: 未設定 proxy 正常 (直連模式)")

    # 測試 2: 設定 HTTP Proxy 時正常建立 opener
    test_http_proxy = "http://127.0.0.1:8080"
    c2 = UAnalyzeClient(proxy=test_http_proxy)
    assert c2.opener is not None, "設定 HTTP Proxy 時應建立 opener"
    assert c2.proxy == test_http_proxy
    print("PASS 2: HTTP Proxy opener 建立成功")

    # 測試 3: 設定 SOCKS5 Proxy 時正常建立 opener
    test_socks_proxy = "socks5://127.0.0.1:1080"
    c3 = UAnalyzeClient(proxy=test_socks_proxy)
    assert c3.opener is not None, "設定 SOCKS5 Proxy 時應建立 opener"
    assert c3.proxy == test_socks_proxy
    print("PASS 3: SOCKS5 Proxy opener 建立成功")

    # 測試 4: 支援環境變數 UANALYZE_PROXY
    os.environ["UANALYZE_PROXY"] = "http://10.0.0.1:3128"
    c4 = UAnalyzeClient()
    assert c4.proxy == "http://10.0.0.1:3128"
    assert c4.opener is not None
    del os.environ["UANALYZE_PROXY"]
    print("PASS 4: 環境變數 UANALYZE_PROXY 讀取成功")

    print("\n所有 Proxy 單元測試全數 PASS！")

if __name__ == "__main__":
    test_proxy_initialization()
