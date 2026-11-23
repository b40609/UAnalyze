"""離線驗證：優分析主機節流、403/429 冷卻、逾時熔斷與回應快取（不連網，以假 urlopen 取代）。"""
import io
import json
import os
import sys
import time
import tempfile
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import uanalyze_client as uc


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def reset():
    uc.UAnalyzeClient._host_last_request.clear()
    uc.UAnalyzeClient._host_blocked_until.clear()


def main():
    tmp = Path(tempfile.mkdtemp())
    calls = []

    def ok(req, context=None, timeout=None):
        calls.append((req.full_url, time.time()))
        return FakeResp(json.dumps({"data": [1]}).encode())

    c = uc.UAnalyzeClient(token="t")
    with mock.patch.dict(os.environ, {"UANALYZE_MIN_INTERVAL": "0.3", "UANALYZE_REMOTE_ENABLED": "1"}), \
         mock.patch.object(uc.UAnalyzeClient, "_http_cache_path", staticmethod(lambda u, h: tmp / (str(abs(hash(u))) + ".json"))):
        # 1. 節流：同主機 3 次請求至少間隔 0.3 秒
        reset(); os.environ["UANALYZE_HTTP_CACHE_TTL"] = "0"
        with mock.patch.object(uc.urllib.request, "urlopen", ok):
            for i in range(3):
                c._get(f"https://cronjob.uanalyze.com.tw/x/{i}")
        gaps = [b[1] - a[1] for a, b in zip(calls, calls[1:])]
        assert all(g >= 0.29 for g in gaps), gaps
        print(f"PASS 節流：間隔 {[round(g, 2) for g in gaps]} 秒")

        # 2. 快取：同網址第二次不送出
        reset(); calls.clear(); os.environ["UANALYZE_HTTP_CACHE_TTL"] = "3600"
        with mock.patch.object(uc.urllib.request, "urlopen", ok):
            r1 = c._get("https://cronjob.uanalyze.com.tw/cached")
            r2 = c._get("https://cronjob.uanalyze.com.tw/cached")
        assert r1 == r2 == {"data": [1]} and len(calls) == 1, calls
        print("PASS 快取：重複請求只送出 1 次")

        # 3. 429 → 冷卻，後續請求不送出
        reset(); calls.clear(); os.environ["UANALYZE_HTTP_CACHE_TTL"] = "0"

        def too_many(req, context=None, timeout=None):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)

        with mock.patch.object(uc.urllib.request, "urlopen", too_many):
            r1 = c._get("https://api.uanalyze.com.tw/a")
            r2 = c._get("https://api.uanalyze.com.tw/b")
        assert r1["status_code"] == 429 and "冷卻中" in r2["error"] and len(calls) == 1
        print("PASS 429 冷卻：第二次請求被擋下未送出")

        # 4. 逾時 → 熔斷 60 秒；其他主機不受影響
        reset(); calls.clear()

        def timeout_then_ok(req, context=None, timeout=None):
            calls.append(req.full_url)
            if "cronjob" in req.full_url:
                raise TimeoutError("timed out")
            return FakeResp(b'{"data": []}')

        with mock.patch.object(uc.urllib.request, "urlopen", timeout_then_ok):
            c._get("https://cronjob.uanalyze.com.tw/a")
            r2 = c._get("https://cronjob.uanalyze.com.tw/b")
            r3 = c._get("https://gidp.uanalyze.com.tw/c")
        assert "冷卻中" in r2["error"] and r3 == {"data": []} and len(calls) == 2
        print("PASS 逾時熔斷：同主機擋下、其他主機照常")
    print("全部通過")


def test_request_throttle():
    main()


if __name__ == "__main__":
    main()
