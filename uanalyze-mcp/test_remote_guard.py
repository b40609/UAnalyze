"""離線驗證：優分析遠端存取總開關與「不繞過封鎖」的保證（不連網）。

1. 總開關預設關閉：對 *.uanalyze.com.tw 一律不呼叫 urlopen。
2. 本機快取仍可讀：開關關閉時，已存在的快取照常回傳。
3. 請求標頭照實標示：不冒充瀏覽器、不帶 Origin/Referer/X-Requested-With/Cookie。
4. 沒有 proxy 與 GIDP 容災路由：_get_cronjob 只會打 cronjob.uanalyze.com.tw。
5. SSL 驗證開啟。
"""
import os
import ssl
import sys
import json
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
os.environ.pop("UANALYZE_REMOTE_ENABLED", None)
import uanalyze_client as uc  # noqa: E402


def _no_network(*args, **kwargs):
    raise AssertionError("不應該送出任何網路請求")


def main():
    tmp = Path(tempfile.mkdtemp())
    cache_path = staticmethod(lambda u, h: tmp / (str(abs(hash(u))) + ".json"))
    client = uc.UAnalyzeClient(token="dummy")

    # 1. 預設關閉，不連網
    with mock.patch.object(uc.UAnalyzeClient, "_http_cache_path", cache_path), \
         mock.patch.object(uc.urllib.request, "urlopen", _no_network):
        res = client._get("https://cronjob.uanalyze.com.tw/data_fetch/api/RevenueAndMargin/2330")
        assert res.get("remote_disabled") is True, res
        res = client._get("https://gidp.uanalyze.com.tw/api/us-transcripts?stock_code=TSM")
        assert res.get("remote_disabled") is True, res
    print("PASS 1: 總開關預設關閉，優分析主機一律不送出請求")

    # 2. 快取仍可讀
    url = "https://cronjob.uanalyze.com.tw/data_fetch/api/PE_Band/2330"
    cache_file = tmp / (str(abs(hash(url))) + ".json")
    cache_file.write_text(json.dumps({"data": {"ok": 1}}), encoding="utf-8")
    with mock.patch.object(uc.UAnalyzeClient, "_http_cache_path", cache_path), \
         mock.patch.object(uc.urllib.request, "urlopen", _no_network):
        assert client._get(url) == {"data": {"ok": 1}}
    print("PASS 2: 開關關閉時仍可讀本機快取")

    # 3. 標頭照實標示
    h = {k.lower(): v for k, v in client.base_headers.items()}
    for banned in ("origin", "referer", "x-requested-with", "cookie"):
        assert banned not in h, banned
    assert "mozilla" not in h["user-agent"].lower(), h["user-agent"]
    print("PASS 3: 不冒充瀏覽器，不帶 Origin/Referer/X-Requested-With/Cookie")

    # 4. 只打 cronjob，不容災到其他主機；也沒有 proxy
    assert not hasattr(client, "proxy") and not hasattr(client, "opener")
    called = []
    with mock.patch.object(uc.UAnalyzeClient, "_get", lambda self, u, **kw: called.append(u) or {"error": "x"}):
        client._get_cronjob("RevenueAndMargin", "2330")
    hosts = {uc.UAnalyzeClient._host_of(u) for u in called}
    assert hosts == {"cronjob.uanalyze.com.tw"}, hosts
    print("PASS 4: 沒有 proxy，_get_cronjob 只打 cronjob.uanalyze.com.tw（無 GIDP 容災）")

    # 5. SSL 驗證開啟
    assert client.ctx.verify_mode == ssl.CERT_REQUIRED and client.ctx.check_hostname
    print("PASS 5: SSL 憑證驗證開啟")


def test_remote_guard():
    main()


if __name__ == "__main__":
    main()
    print("全部通過")
