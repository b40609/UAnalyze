"""離線驗證：公開資料層（解析、白名單、快取、來源標註）。不連網，樣本錄自 2026-11-20 的實際回應。"""
import json
import ssl
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import public_data as p  # noqa: E402

FX = Path(__file__).parent / "tests" / "fixtures" / "public"


def _html(name):
    return p.decode_html((FX / name).read_bytes())


class FixtureHttp:
    """以樣本檔回應，記錄所有請求；任何沒有樣本的網址都視為測試失敗。"""

    def __init__(self):
        self.calls = []

    def fetch(self, url, data=None, ttl=None):
        p.PublicHttp.check_host(url)
        self.calls.append((url, data))
        meta = {"url": url, "fetched_at": "2026-11-20T16:00:00"}
        if url.endswith("mopsfin_t187ap05_O") or url.endswith("mopsfin_t187ap06_O_ci"):
            return (FX / (url.rsplit("/", 1)[1] + ".json")).read_bytes(), meta
        if url.endswith("t187ap05_L"):
            return b"[]", meta
        if "ajax_t164sb03" in url:
            return (FX / f"bs_{data['co_id']}_{data['year']}Q{int(data['season'])}.html").read_bytes(), meta
        if "ajax_t164sb05" in url:
            return (FX / f"cf_{data['co_id']}_{data['year']}Q{int(data['season'])}.html").read_bytes(), meta
        if "t21sc03_115_10_0" in url and "/otc/" in url:
            return (FX / "rev_otc_115_10_0.html").read_bytes(), meta
        raise AssertionError(f"沒有樣本：{url}")


def test_parse_balance_sheet():
    bs = p.parse_balance_sheet(_html("bs_6187_115Q3.html"))
    assert bs["unit"] == "仟元"
    assert bs["columns"][0] == "2026-09-30", bs["columns"]
    assert bs["items"]["存貨"][0] == 2293163
    assert bs["items"]["合約負債－流動"][0] == 174487
    tsmc = p.parse_balance_sheet(_html("bs_2330_115Q3.html"))
    assert tsmc["items"]["存貨"][0] == 427753380
    assert not p.find_item(tsmc["items"], "合約負債")
    print("PASS 1: 資產負債表解析（6187 存貨、合約負債；2330 無單列合約負債）")


def test_parse_monthly_revenue():
    rev = p.parse_monthly_revenue(_html("rev_otc_115_10_0.html"))
    r = rev["6187"]
    assert r["name"] == "萬潤"
    assert r["revenue"] == 978004
    assert r["cum_revenue"] is not None and r["yoy_pct"] is not None
    assert len(rev) > 500
    print(f"PASS 2: 月營收彙總檔解析（{len(rev)} 家，6187 當月 978,004 仟元）")


def test_host_whitelist():
    for bad in ("https://cronjob.uanalyze.com.tw/x", "https://gidp.uanalyze.com.tw/x", "https://example.com/x"):
        try:
            p.PublicHttp.check_host(bad)
        except p.PublicDataError:
            continue
        raise AssertionError(f"應拒絕：{bad}")
    print("PASS 3: 白名單拒絕優分析與其他主機")


def test_http_cache_and_empty():
    tmp = Path(tempfile.mkdtemp())
    calls = []

    class Resp:
        def __init__(self, b):
            self.b = b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.b

    bodies = [b"", b"[1]"]

    def fake_urlopen(req, context=None, timeout=None):
        calls.append(req.full_url)
        assert "Mozilla" not in req.get_header("User-agent")
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        return Resp(bodies.pop(0))

    http = p.PublicHttp(cache_dir=tmp, opener=fake_urlopen)
    p.HOST_MIN_INTERVAL["openapi.twse.com.tw"] = 0.0
    url = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
    try:
        http.fetch(url)
        raise AssertionError("空白回應應該丟出錯誤")
    except p.PublicDataError:
        pass
    raw, meta = http.fetch(url)
    raw2, meta2 = http.fetch(url)
    assert raw == raw2 == b"[1]" and meta2["from_cache"] and len(calls) == 2
    print("PASS 4: 空白回應不快取、第二次讀快取、照實 User-Agent、SSL 驗證開啟")


def test_summary_with_sources():
    http = FixtureHttp()
    s = p.PublicData(http).summary("6187")
    inc, bal = s["income"], s["balance"]
    assert s["market"] == "上櫃" and inc["name"] == "萬潤"
    assert inc["eps"]["value"] == 20.38 and inc["eps"]["period"] == "2026Q3 累計"
    assert inc["revenue"]["value"] == 7089735
    assert bal["inventory"]["value"] == 2293163
    assert bal["contract_liabilities"]["value"] == 174487
    assert s["contract_liabilities_qoq_pct"] == round((174487 - 298503) / 298503 * 100, 2)
    for item in (inc["eps"], bal["inventory"], s["latest_revenue_month"]["revenue"]):
        assert item["source"] and item["fetched_at"] and item["period"], item
    assert all("uanalyze" not in u for u, _ in http.calls)
    print(f"PASS 5: 6187 彙總數字與來源齊全（合約負債季增 {s['contract_liabilities_qoq_pct']}%），共 {len(http.calls)} 個請求、皆為公開主機")


def test_fcf_ttm():
    cf = p.parse_cash_flow(_html("cf_6187_115Q3.html"))
    assert cf["unit"] == "仟元" and cf["columns"][0] == "2026-01～2026-09", cf["columns"]
    assert cf["items"]["營業活動之淨現金流入（流出）"] == [796542, 1798311]
    assert p.parse_cash_flow(_html("cf_6187_114Q4.html"))["columns"] == ["2025 全年", "2024 全年"]
    http = FixtureHttp()
    r = p.PublicData(http).fcf_ttm("6187", "otc")
    # 近四季 = 今年 1～Q3 + 去年全年 − 去年 1～Q3
    assert r["ocf"] == 796542 + 1958047 - 1798311 == 956278, r
    assert r["capex"] == -1108942 - 467192 + 371849 == -1204285, r
    assert r["value"] == -248007 and r["period"] == "2025Q4～2026Q3", r
    assert all("ajax_t164sb05" in u for u in r["sources"])
    print("PASS 6: 現金流量表解析與近四季自由現金流（6187：-248,007 仟元，2025Q4～2026Q3）")


def test_transient_retry_policy():
    import http.client
    import io
    import urllib.error

    class Resp:
        def __init__(self, b):
            self.b = b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.b

    def make(script):
        calls = []

        def opener(req, context=None, timeout=None):
            calls.append(req.full_url)
            step = script.pop(0)
            if isinstance(step, BaseException):
                raise step
            return Resp(step)

        http = p.PublicHttp(cache_dir=Path(tempfile.mkdtemp()), opener=opener)
        http.retry_delays = (0.0, 0.0)
        return http, calls

    for h in ("openapi.twse.com.tw", "mopsov.twse.com.tw"):
        p.HOST_MIN_INTERVAL[h] = 0.0
    twse = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
    mops = "https://mopsov.twse.com.tw/mops/web/ajax_t164sb03"

    # 1. 讀取逾時兩次後成功：重試 2 次拿到資料（2026-11-24 18:30 排程的失敗情境）
    http, calls = make([TimeoutError("The read operation timed out"), http.client.IncompleteRead(b""), b"[1]"])
    raw, _ = http.fetch(twse)
    assert raw == b"[1]" and len(calls) == 3
    # 2. 連續 3 次逾時：用完 2 次重試後照實丟出，不無限重試
    http, calls = make([TimeoutError(), TimeoutError(), TimeoutError()])
    try:
        http.fetch(twse)
        raise AssertionError("重試用完應該丟出")
    except TimeoutError:
        pass
    assert len(calls) == 3
    # 3. HTTP 429 與 403 不重試（不對限流或拒絕存取硬撞）
    for code, msg in ((429, "Too Many Requests"), (403, "Forbidden")):
        http, calls = make([urllib.error.HTTPError(twse, code, msg, {}, io.BytesIO(b"")), b"[1]"])
        try:
            http.fetch(twse)
            raise AssertionError(f"{code} 應該直接丟出")
        except urllib.error.HTTPError:
            pass
        assert len(calls) == 1
    # 3b. 暫時性 HTTP 5xx（含 Cloudflare 525 SSL 握手失敗、502/503/504）有限次退避重試，連 3 次才丟出
    tpex = "https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock?code=6187&date=2026/11/01&response=json"
    p.HOST_MIN_INTERVAL["www.tpex.org.tw"] = 0.0
    http, calls = make([
        urllib.error.HTTPError(tpex, 525, "SSL Handshake Failed", {}, io.BytesIO(b"")),
        urllib.error.HTTPError(tpex, 503, "Service Unavailable", {}, io.BytesIO(b"")),
        b'{"tables":[]}',
    ])
    raw, _ = http.fetch(tpex)
    assert raw == b'{"tables":[]}' and len(calls) == 3
    http, calls = make([
        urllib.error.HTTPError(tpex, 525, "SSL Handshake Failed", {}, io.BytesIO(b"")),
        urllib.error.HTTPError(tpex, 525, "SSL Handshake Failed", {}, io.BytesIO(b"")),
        urllib.error.HTTPError(tpex, 525, "SSL Handshake Failed", {}, io.BytesIO(b"")),
    ])
    try:
        http.fetch(tpex)
        raise AssertionError("連 3 次 525 用完重試應該丟出")
    except urllib.error.HTTPError as e:
        assert e.code == 525
    assert len(calls) == 3
    # 4. MOPS 連線被重設（WinError 10054）視為限流，不重試；但 MOPS 讀取逾時仍可重試
    http, calls = make([ConnectionResetError(10054, "reset"), b"x"])
    try:
        http.fetch(mops)
        raise AssertionError("MOPS 連線重設應該直接丟出")
    except ConnectionResetError:
        pass
    assert len(calls) == 1
    http, calls = make([urllib.error.URLError(TimeoutError("timed out")), b"<html>ok</html>"])
    raw, _ = http.fetch(mops)
    assert raw == b"<html>ok</html>" and len(calls) == 2
    print("PASS 7: 暫時性逾時與 5xx（含 525）有限次重試（最多 2 次）、403/429 與 MOPS 連線重設不重試")


if __name__ == "__main__":
    test_parse_balance_sheet()
    test_parse_monthly_revenue()
    test_host_whitelist()
    test_http_cache_and_empty()
    test_summary_with_sources()
    test_fcf_ttm()
    test_transient_retry_policy()
    print("全部通過")
