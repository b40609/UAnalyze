"""離線驗證：PublicClient 與改接後的選股、評分卡（不連網，樣本錄自 2026-11-20 公開資料）。"""
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
os.environ.pop("UANALYZE_REMOTE_ENABLED", None)
import public_data as p  # noqa: E402
import public_client as pcm  # noqa: E402
import uanalyze_reporter as ur  # noqa: E402
import uanalyze_screener as us  # noqa: E402

FX = Path(__file__).parent / "tests" / "fixtures" / "public"


class FixtureHttp:
    def __init__(self):
        self.calls = []

    def fetch(self, url, data=None, ttl=None):
        p.PublicHttp.check_host(url)
        self.calls.append(url)
        meta = {"url": url, "fetched_at": "2026-11-20T16:00:00"}
        name = url.rsplit("/", 1)[1]
        if (FX / f"{name}.json").exists():
            return (FX / f"{name}.json").read_bytes(), meta
        if name in ("t187ap05_L", "BWIBBU_ALL"):
            return b"[]", meta
        if "ajax_t164sb0" in url:
            kind = "bs" if url.endswith("t164sb03") else "is"
            return (FX / f"{kind}_{data['co_id']}_{data['year']}Q{int(data['season'])}.html").read_bytes(), meta
        raise AssertionError(f"沒有樣本：{url}")


def client():
    return pcm.PublicClient(p.PublicData(FixtureHttp()))


def test_quarters():
    qs = client().pd.quarters("6187", 5)
    assert [q["label"] for q in qs] == ["2025Q3", "2025Q4", "2026Q1", "2026Q2", "2026Q3"]
    assert sum(q["revenue"] for q in qs[2:]) == 7089735  # Q1+Q2+Q3 = 前三季累計
    q4 = qs[1]
    assert q4["q4_derived"] and q4["revenue"] == 887826 and q4["eps"] == 3.36
    assert qs[2]["layout"] == "q1" and qs[2]["eps"] == 3.37
    print("PASS 1: 逐季財報（Q1 兩欄、Q4 由全年減前三季換算，單季加總等於累計）")


def test_compatible_methods():
    c = client()
    val = c.get_per_share_valuation("6187")
    eps = val["metrics"]["每股EPS（近四季）"]["TTM"]
    assert round(eps, 2) == round(3.36 + 3.37 + 8.5 + 8.47, 2), eps
    assert val["eps_ttm_growth_pct"] is not None and val["sources"]["income_statement"]
    cl = c.get_contract_liabilities("6187")["latest_4_quarters"]
    assert cl["合約負債"][-1] == ("2026Q3", 174487.0)
    assert cl["合約負債佔季營收比重%"][-1] == ("2026Q3", round(174487 / 3323654 * 100, 2))
    fr = c.get_financial_ratio("6187")
    assert fr["inventory_to_sales_ratio"][-1] == ("2026Q3", round(2293163 / 3323654, 2))
    assert fr["definitions"]["存銷比"]
    con = c.get_consensus_revisions("6187")
    assert con["consensus_avg_eps_2026"] is None and "法人預估" in con["error"]
    bands = c.get_pe_pb_bands("6187")
    assert bands["current_valuation"]["pe"] is not None
    print(f"PASS 2: 相容方法（近四季 EPS {eps:.2f} 元、合約負債佔季營收、存銷比、本益比 {bands['current_valuation']['pe']}）")


def test_reporter_no_fabricated_defaults():
    c = client()
    rep = ur.UAnalyzeReporter(client=c)
    con = c.get_consensus_revisions("6187")
    val = c.get_per_share_valuation("6187")
    g, src = rep._resolve_growth(None, con, val, 23.7)
    assert src.startswith("歷史近四季 EPS") and -20 <= g <= 32
    g2, src2 = rep._resolve_growth(None, con, {"eps_ttm_growth_pct": None}, 23.7)
    assert g2 is None, "沒有依據時不能給預設成長率"
    quote = {"current_price": 700.0, "stock_name": "萬潤", "is_limit_down": False}
    with mock.patch.object(ur, "get_realtime_quote", lambda code: quote), \
         mock.patch.object(c, "get_per_share_valuation", lambda code: {"stock_name": "萬潤", "metrics": {}}):
        out = rep.generate_scorecard("6187")
    assert "資料不足" in out, out[:200]
    # 無法人預估時，不給買賣評級，顯示「無法人預估，看體檢卡」
    # DCF 在另一個模組獨立查價，兩層都要隔離，才不會真的向報價站發請求。
    with mock.patch.object(ur, "get_realtime_quote", lambda code: quote), \
         mock.patch("uanalyze_client.get_realtime_quote", return_value=quote):
        card_no_cons = rep.generate_scorecard("6187")
        memo_no_cons = rep.generate_institutional_report("6187")
        card_custom = rep.generate_scorecard("6187", custom_growth_1_5=15.0)
    for doc in (card_no_cons, memo_no_cons):
        assert "無法人預估，看體檢卡" in doc, doc[:300]
        for banned in ("強力買進", "分批布局", "中立觀望", "逢高調節"):
            assert banned not in doc, f"無法人預估不應出現評級 {banned}"
    assert "無法人預估，看體檢卡" not in card_custom, "使用者指定成長率時應保留 DCF 評級"
    src_text = Path(ur.__file__).read_text(encoding="utf-8")
    assert "18.0" not in src_text and "else 1.0" not in src_text
    print("PASS 3: 評分卡不再用 18% 與 EPS 1.0 頂替；缺 EPS 回「資料不足」；無法人預估不給買賣評級，改寫「無法人預估，看體檢卡」")


def test_screener_and_factory():
    assert isinstance(pcm.make_client(), pcm.PublicClient)
    s = us.UAnalyzeScreener(client=client())
    try:
        s.get_stock_pool("all")
        raise AssertionError("公開資料版應拒絕全市場深度掃描")
    except ValueError:
        pass
    assert "factors_public" in str(s._get_cache_path("6187"))
    print("PASS 4: 預設用 PublicClient；選股拒絕全市場模式；因子快取與優分析舊快取分開")


if __name__ == "__main__":
    test_quarters()
    test_compatible_methods()
    test_reporter_no_fabricated_defaults()
    test_screener_and_factory()
    print("全部通過")
