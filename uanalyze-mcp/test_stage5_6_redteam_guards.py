"""UAnalyze 5.6 紅隊防呆離線測試（對應 private/research/quant_20261124/RED_TEAM_AUDIT.md V1／V2／V3／V8／V9／V10 與 T1b 體制燈號）。

完全離線（記憶體 SQLite :memory: 與合成序列），不發任何網路請求。
執行：python -X utf8 test_stage5_6_redteam_guards.py
"""
from __future__ import annotations

import math
import random
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from holdings.data_integrity import (
    cross_source_conflicts,
    leveraged_pair_check,
    scan_price_series,
)
from holdings.debate import BANNED_PHRASES
from holdings.factor_lab import (
    _load_price_table_checked,
    detect_survivorship_universe,
    equal_weight_turnover,
    format_factor_lab_markdown,
    run_factor_lab,
)
from holdings.regime import (
    compute_trend_dimension,
    compute_trend_hysteresis,
)
from holdings.store import Store
from test_stage4_factor_lab import _seed_pit_store

LATEX_RE = re.compile(r"\$\$|\\frac\{|\\times\b|\\approx\b|\\geq\b|\\leq\b")
SURVIVOR_CLAIM_RE = re.compile(r"(?<!宣稱)(零|無)(倖存|存活)者偏差")


def _dates(n: int, start_ord: int = 735000) -> list[str]:
    import datetime as dt

    out, d = [], dt.date.fromordinal(start_ord)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def _walk(n: int, seed: int, vol: float = 0.01, drift: float = 0.0003, start: float = 100.0) -> list[float]:
    rng = random.Random(seed)
    px, out = start, []
    for _ in range(n):
        px *= 1.0 + max(-0.09, min(0.09, rng.gauss(drift, vol)))
        out.append(px)
    return out


def _assert_clean(text: str, ctx: str) -> None:
    for w in BANNED_PHRASES:
        assert w not in text, f"[{ctx}] 出現禁語：{w}"
    assert LATEX_RE.search(text) is None, f"[{ctx}] 出現 LaTeX 語法"
    assert SURVIVOR_CLAIM_RE.search(text) is None, f"[{ctx}] 出現「零倖存者偏差」類宣稱"


def test_scan_price_series_detects_bad_slots():
    ds = _dates(40, start_ord=736200)  # 2016 年後，漲跌幅 10%
    closes = _walk(40, 1)
    rows = [{"date": d, "close": c, "volume": 1000.0} for d, c in zip(ds, closes)]
    assert scan_price_series(rows, code="T")["status"] == "pass"

    # 未還原 4:1 分割 → 單日 -75% → block；補上官方還原係數後 → pass
    split = [dict(r) for r in rows]
    for r in split[20:]:
        r["close"] /= 4.0
    rep = scan_price_series(split, code="T")
    assert rep["status"] == "block" and rep["suspect_dates"] == [ds[20]]
    assert scan_price_series(split, code="T", ev_factor={ds[20]: 4.0})["status"] == "pass"

    # 槓桿 ETF 漲跌幅 = 槓桿 × 10%：+15% 對 1 倍是 block、對 2 倍是 pass
    lev = [dict(r) for r in rows]
    for r in lev[30:]:
        r["close"] *= 1.15
    assert scan_price_series(lev, code="L")["status"] == "block"
    assert scan_price_series(lev, code="L", limit_multiplier=2.0)["status"] == "pass"
    assert scan_price_series(lev, code="L", limit_free=True)["status"] == "pass"

    # 2015-06-01 前漲跌幅 7%：+8.5% 要擋
    old = [{"date": "2015-03-02", "close": 100.0}, {"date": "2015-03-03", "close": 108.5}]
    assert scan_price_series(old)["status"] == "block"
    assert scan_price_series([{"date": "2016-03-02", "close": 100.0}, {"date": "2016-03-03", "close": 108.5}])["status"] == "pass"

    # 紅隊 V8：整段無成交（ADV20 = 0）且收盤平盤補值 → warn，並列出槽位
    dead = [dict(r) for r in rows]
    for r in dead[10:35]:
        r["close"] = dead[9]["close"]
        r["volume"] = 0.0
    rep = scan_price_series(dead, code="4551")
    kinds = {x["type"] for x in rep["issues"]}
    assert rep["status"] == "warn" and {"stale_flat_run", "adv20_zero"} <= kinds and rep["adv20_zero_dates"]
    print("[PASS] 1. 價格序列完整性：未還原分割、漲跌幅（含 7%／10%／槓桿倍數）、平盤停滯與 ADV20 = 0 皆被標記")


def test_leveraged_pair_residual_guard():
    n = 120
    ds = _dates(n, start_ord=736200)
    base = _walk(n, 7)
    rb = [0.0] + [base[i] / base[i - 1] - 1.0 for i in range(1, n)]
    lev, px = [], 20.0
    for r in rb:
        px *= 1.0 + 2.0 * r
        lev.append(px)
    base_rows = [{"date": d, "close": c} for d, c in zip(ds, base)]
    good = [{"date": d, "close": c} for d, c in zip(ds, lev)]
    rep = leveraged_pair_check(base_rows, good, leverage=2.0)
    assert rep["status"] == "pass" and rep["corr"] > 0.999 and rep["resid_std_pp"] < 0.01

    # 紅隊 V1：錯接成走勢相反的序列（相關係數為負）→ block
    inv, px = [], 20.0
    for r in rb:
        px *= 1.0 - 2.0 * r
        inv.append(px)
    bad = leveraged_pair_check(base_rows, [{"date": d, "close": c} for d, c in zip(ds, inv)], leverage=2.0)
    assert bad["status"] == "block" and bad["corr"] < 0

    # 單日一價鎖漲停造成的殘差 → 只 warn，不 block
    locked = [dict(r) for r in good]
    for r in locked[60:]:
        r["close"] *= 0.96
    for r in locked[61:]:
        r["close"] /= 0.96
    w = leveraged_pair_check(base_rows, locked, leverage=2.0)
    assert w["status"] == "warn" and len(w["flagged_days"]) == 2

    # 重疊樣本不足 → warn（無法判定，不可當作通過）
    assert leveraged_pair_check(base_rows[:5], good[:5])["status"] == "warn"
    print("[PASS] 2. 槓桿 ETF 對原型 2 倍殘差：正常 pass、錯接反向序列 block、鎖漲停單日 warn、樣本不足 warn")


def test_cross_source_conflict_removed_from_factor_lab_prices():
    cf = cross_source_conflicts([
        ("a", [{"code": "1111", "date": "2025-01-02", "close": 100.0}, {"code": "2222", "date": "2025-01-02", "close": 50.0}]),
        ("b", [{"code": "1111", "date": "2025-01-02", "close": 166.7}, {"code": "2222", "date": "2025-01-02", "close": 50.2}]),
    ])
    assert [(x["code"], x["diff_pct"] > 60) for x in cf] == [("1111", True)]

    st = _seed_pit_store()
    # 在另一張來源表塞一筆與官方 factor_prices 矛盾的出場價（模擬外部壞資料）
    st.upsert("crash_prices", [{"code": "2330", "date": "2025-08-15", "close": 400.0, "src": "bad"}])
    px, conflicts = _load_price_table_checked(st)
    assert len(conflicts) == 1 and conflicts[0]["code"] == "2330"
    assert "2330" not in px["2025-08-15"], "矛盾槽位應被剔除，不得靜默採用任一來源"
    res = run_factor_lab(st, horizons=(1,), min_market_coverage=3)
    assert res["data_integrity"]["price_source_conflicts"] == 1
    assert any("跨來源收盤價矛盾" in x for x in res["methodology"]["limitations"])
    print("[PASS] 3. 跨來源收盤矛盾槽位被剔除並於 data_integrity 與研究限制揭露")


def test_turnover_definition_one_way_vs_two_way():
    t = equal_weight_turnover(["A", "B"], ["B", "C"])
    assert t == {"one_way_pct": 50.0, "two_way_pct": 100.0}
    assert equal_weight_turnover(["A", "B"], ["A", "B"]) == {"one_way_pct": 0.0, "two_way_pct": 0.0}
    assert equal_weight_turnover(["A"], ["B"]) == {"one_way_pct": 100.0, "two_way_pct": 200.0}
    assert equal_weight_turnover([], ["A"]) is None
    rng = random.Random(3)
    pool = [f"{i:04d}" for i in range(40)]
    for _ in range(200):
        a = rng.sample(pool, rng.randint(1, 20))
        b = rng.sample(pool, rng.randint(1, 20))
        x = equal_weight_turnover(a, b)
        assert math.isclose(x["two_way_pct"], 2.0 * x["one_way_pct"], abs_tol=0.02)
        assert 0.0 <= x["one_way_pct"] <= 100.0

    st = _seed_pit_store()
    res = run_factor_lab(st, horizons=(1,), min_market_coverage=3)
    to = res["turnover"]["by_strategy"]
    for v in to.values():
        if v["avg_one_way_pct_per_rebalance"] is not None:
            assert v["avg_two_way_pct_per_rebalance"] == round(v["avg_one_way_pct_per_rebalance"] * 2.0, 2)
            assert v["annual_two_way_pct"] == round(v["avg_one_way_pct_per_rebalance"] * 8.0, 1)
    assert "單邊" in res["methodology"]["turnover_definition"] and "雙邊" in res["methodology"]["turnover_definition"]
    md = format_factor_lab_markdown(res)
    assert "年化單邊" in md and "年化雙邊" in md
    print("[PASS] 4. 換手率單邊／雙邊定義一致（雙邊 = 2 × 單邊），報告與 JSON 明確分欄")


def test_survivorship_detection_and_forced_warning():
    def _fm(code: str, qs: list[str]) -> list[dict]:
        return [{"code": code, "date": q} for q in qs]

    qs = [f"{y}Q{s}" for y in range(2022, 2025) for s in range(1, 5)]  # 12 季
    surv = detect_survivorship_universe({c: _fm(c, qs) for c in ("1101", "2330", "2454")})
    assert surv["survivor_only"] is True and surv["codes_stopped_reporting"] == 0
    assert "不得宣稱零倖存者偏差" in surv["warning"]

    mixed = {c: _fm(c, qs) for c in ("1101", "2330", "2454")}
    mixed["2311"] = _fm("2311", qs[:6])  # 2023Q2 後停止申報（下市／併購）
    surv2 = detect_survivorship_universe(mixed)
    assert surv2["survivor_only"] is False and surv2["codes_stopped_reporting"] == 1 and surv2["warning"] is None

    # 跨度太短（6 季）不判定
    assert detect_survivorship_universe({c: _fm(c, qs[:6]) for c in ("1101", "2330")})["survivor_only"] is False

    # 端到端：種子資料只有 6 季，不觸發；把跨度補到 >= 8 季後，報告與 JSON 必須強制警語
    st = _seed_pit_store()
    res = run_factor_lab(st, horizons=(1,), min_market_coverage=3)
    assert res["survivorship_audit"]["survivor_only"] is False
    for code in ("2330", "9901", "2408", "9902", "9903"):
        st.upsert("fin_market", [{"code": code, "date": q, "revenue": 1.0} for q in ("2023Q2", "2023Q3", "2023Q4")])
    res2 = run_factor_lab(st, horizons=(1,), min_market_coverage=3)
    assert res2["survivorship_audit"]["survivor_only"] is True
    assert res2["methodology"]["limitations"][0].startswith("倖存者偏差警示")
    md = format_factor_lab_markdown(res2)
    assert "【倖存者偏差警示】" in md.splitlines()[2]
    _assert_clean(md, "factor_lab_md_survivor")
    print("[PASS] 5. 倖存者母體偵測：全數期末仍申報即判定並強制警語；含停止申報公司則不誤判")


def test_factor_lab_signal_and_fill_same_close_no_future_price():
    """紅隊 V3 回歸：選股只能用進場日收盤；進場日之後的任何價格（例如隔日暴漲）不得改變選股結果。"""
    st = _seed_pit_store()
    base = run_factor_lab(st, horizons=(1,), min_market_coverage=3)

    def _sel(r):
        return {
            (s["id"], p["signal_quarter"]): (p["selected_count"], p["valid_picks"])
            for s in r["horizons"]["1Q"]["strategies"] for p in s["periods"]
        }

    # 進場日（2025-05-16）之後、出場日之前的暴漲價格；放在法定截止日順延窗口（12 日）之外，不影響交易日曆解析
    st.upsert("market_quotes", [
        {"code": c, "date": d, "market": "sii", "close": 999.0, "volume": 1.0, "src": "future"}
        for c in ("2330", "9901", "2408", "9902", "9903")
        for d in ("2025-06-20", "2025-07-15")
    ])
    after = run_factor_lab(st, horizons=(1,), min_market_coverage=3)
    assert _sel(base) == _sel(after), "進場日之後的價格影響了選股，存在前視"
    assert "T 日收盤成交" in after["methodology"]["execution_assumption"]
    print("[PASS] 6. 訊號與成交同為進場日收盤，隔日價格不影響選股（同日前視回歸）")


def test_trend_hysteresis_regime():
    n = 300
    ds = _dates(n, start_ord=738000)
    # 先上升、再急跌、最後在均線附近震盪
    closes = [100.0 + i * 0.3 for i in range(200)] + [160.0 - i * 1.2 for i in range(50)] + [100.0 + (3 if i % 10 < 5 else -3) for i in range(50)]
    rows = [{"date": d, "close": c} for d, c in zip(ds, closes)]

    up = compute_trend_hysteresis(rows[:200])
    assert up["available"] and up["state"] == "UP" and up["risk_level"] == "低"
    down = compute_trend_hysteresis(rows[:250])
    assert down["state"] == "DOWN" and down["risk_level"] == "高" and down["distance_pct"] < -2.0

    # 遲滯帶內維持前一狀態：多方趨勢中收盤回到帶內 → 仍是多方、風險升為中
    flat = [{"date": d, "close": 100.0 + i * 0.3} for i, d in enumerate(ds[:200])]
    ma_last = sum(r["close"] for r in flat[-120:]) / 120.0
    flat.append({"date": ds[200], "close": ma_last * 1.005})
    mid = compute_trend_hysteresis(flat)
    assert mid["state"] == "UP" and mid["in_band"] and mid["risk_level"] == "中"

    # 零前視：完整序列記錄的切換點，必須與「只看到當日為止的前綴」逐日判定的狀態完全一致
    full = compute_trend_hysteresis(rows)
    sw = full["recent_switches"]
    assert 1 <= len(sw) < 6, "測試序列切換次數應少於 recent_switches 上限"
    first_state = compute_trend_hysteresis(rows[:121])["state"]
    for k in range(121, n + 1, 3):
        asof = rows[k - 1]["date"]
        st_full = first_state
        for x in sw:
            if x["date"] <= asof:
                st_full = x["to"]
        prefix_state = compute_trend_hysteresis(rows[:k])["state"]
        assert prefix_state == st_full, f"{asof} 前綴判定 {prefix_state} 與完整序列 {st_full} 不一致（疑似前視）"

    assert compute_trend_hysteresis(rows[:50])["available"] is False

    # 來回切換警示
    zig = [{"date": d, "close": 100.0 * (1.06 if (i // 15) % 2 else 0.94)} for i, d in enumerate(ds)]
    z = compute_trend_hysteresis(zig)
    assert z["switches_1y"] >= 4 and z["whipsaw_warning"] is True
    print("[PASS] 7. 半年線 ±2% 遲滯體制：多空切換、帶內維持、風險等級、零前視與來回切換警示")


def test_trend_dimension_source_and_integrity_fallback():
    n = 160
    ds = _dates(n, start_ord=739500)
    st = Store(":memory:")
    st.upsert("taiex", [{"date": d, "open": c, "high": c, "low": c, "close": c, "src": "t"} for d, c in zip(ds, _walk(n, 11, start=20000.0))])
    # 0050 含未還原 4:1 分割 → 不可採用，改用加權指數代理
    px = _walk(n, 12, start=200.0)
    st.upsert("prices", [
        {"code": "0050", "date": d, "open": c, "high": c, "low": c, "close": c / (4.0 if i >= 100 else 1.0), "volume": 1e4, "src": "t"}
        for i, (d, c) in enumerate(zip(ds, px))
    ])
    dim = compute_trend_dimension(st)
    assert dim["available"] and dim["source"].startswith("加權指數") and "完整性" in dim["fallback_reason"]

    # 補上官方分割係數 → 0050 通過檢查並以還原收盤計算
    st.upsert("crash_adj", [{"code": "0050", "date": ds[100], "kind": "split", "pre_close": 4.0, "ref_price": 1.0, "factor": 4.0, "src": "t"}])
    dim2 = compute_trend_dimension(st)
    assert dim2["available"] and dim2["source"].startswith("0050") and dim2["integrity"]["status"] == "pass"
    assert math.isclose(dim2["close"], round(px[-1] / 4.0, 2), rel_tol=1e-6)

    text = "\n".join([dim2["state_label"], dim2["risk_level"], *dim2["notes"]])
    _assert_clean(text, "trend_dim")
    print("[PASS] 8. 趨勢體制資料源：0050 未還原分割自動退回加權指數代理；補還原係數後改用 0050")


class _FakeHttp:
    """依網址關鍵字回傳預錄 JSON 的假 HTTP（零網路）。"""

    def __init__(self, routes: dict[str, bytes]):
        self.routes, self.urls = routes, []

    def fetch(self, url, data=None, ttl=None):
        self.urls.append(url)
        for key, raw in self.routes.items():
            if key in url:
                return raw, {"url": url}
        return b'{"stat":"OK","fields":[],"data":[]}', {"url": url}


def test_official_split_tables_parse_and_factor_bounds():
    import datetime as dt
    import json

    from holdings.sources import MarketSource, parse_twse_etf_split, parse_twse_par_change

    tb8u = json.dumps({"stat": "OK", "fields": ["恢復買賣日期", "股票代號", "名稱", "停止買賣前收盤價格", "恢復買賣參考價"],
                       "data": [["114/08/25", "2327", "國巨", "546.00", "136.50"]]}).encode()
    tcau = json.dumps({"stat": "OK", "fields": ["恢復買賣日期", "ETF代號", "名稱", "分割(反分割)", "停止買賣前收盤價格", "恢復買賣參考價"],
                       "data": [["115/03/31", "00631L", "元大台灣50正2", "", "443.15", "20.14"],
                                ["113/12/11", "00632R", "元大台灣50反1", "反分割", "3.28", "22.96"],
                                ["114/06/18", "0050", "元大台灣50", "分割", "1,000.00", "1.00"]]}).encode()
    par = parse_twse_par_change(tb8u, "u")
    assert par == [{"code": "2327", "date": "2025-08-25", "kind": "par_split", "pre_close": 546.0, "ref_price": 136.5, "factor": 4.0, "src": "u"}]
    etf = parse_twse_etf_split(tcau, "u")
    # 22 拆 1 必須保留（舊的 20 倍上限會丟掉）；反分割係數 < 1；1000 倍的離譜資料仍被擋下
    assert [(r["code"], round(r["factor"], 2)) for r in etf] == [("00631L", 22.0), ("00632R", 0.14)]

    src = MarketSource(http=_FakeHttp({"change/TWTB8U": tb8u, "split/TWTCAU": tcau}), today=dt.date(2026, 11, 25))
    rows = src.split_range("sii", dt.date(2014, 1, 1), dt.date(2026, 11, 25))
    assert {r["kind"] for r in rows} == {"par_split", "etf_split"} and len(rows) == 3
    print("[PASS] 9. 官方分割表：TWTB8U 面額變更與 TWTCAU ETF 分割／反分割解析，22 拆 1 保留、離譜倍數擋下")


def test_tpex_par_change_derived_from_official_quotes():
    import datetime as dt
    import json

    import holdings.sources as S

    def month(rows):
        return json.dumps({"tables": [{"fields": ["日期", "成交張數", "成交仟元", "開盤", "最高", "最低", "收盤", "漲跌", "筆數"],
                                       "data": rows}]}).encode()

    # 合騏* 2026-04-13 面額 10 元改 2.5 元：停止買賣前最後收盤 145.5（3/31），首日收 38.0
    routes = {
        "code=8937&date=2026/04/01": month([["115/04/13", "500", "1", "37", "39", "36", "38.00", "", "1"]]),
        "code=8937&date=2026/03/01": month([["115/03/30", "900", "1", "140", "146", "139", "144.00", "", "1"],
                                            ["115/03/31", "800", "1", "144", "147", "143", "145.50", "", "1"]]),
    }
    old = S.TPEX_PAR_CHANGES
    try:
        S.TPEX_PAR_CHANGES = [("8937", "2026-04-13", 10.0, 2.5), ("9999", "2026-05-04", 10.0, 1.0)]
        src = S.MarketSource(http=_FakeHttp(routes), today=dt.date(2026, 11, 25))
        checks: list[dict] = []
        rows = src.split_range("otc", dt.date(2026, 1, 1), dt.date(2026, 11, 25), checks=checks)
    finally:
        S.TPEX_PAR_CHANGES = old
    assert len(rows) == 1 and rows[0]["code"] == "8937" and rows[0]["pre_close"] == 145.5
    assert math.isclose(rows[0]["ref_price"], 36.375) and math.isclose(rows[0]["factor"], 4.0)
    c_ok = next(c for c in checks if c["code"] == "8937")
    assert c_ok["ok"] and c_ok["pre_date"] == "2026-03-31" and c_ok["first_ret_pct"] == 4.47
    c_bad = next(c for c in checks if c["code"] == "9999")
    assert not c_bad["ok"] and "讀不到" in c_bad["reason"]  # 讀不到官方收盤就不寫入，不手填
    print("[PASS] 10. 上櫃面額變更：前收由官方個股日成交讀出、首日落在漲跌幅內才寫入，讀不到就不寫")


def test_same_day_factors_multiply_and_split_clears_breach():
    from holdings.data_integrity import load_ev_factors, scan_store_prices
    from holdings.store import plausible_adj_factor

    ds = _dates(30, start_ord=739400)
    st = Store(":memory:")
    px = _walk(30, 21, start=500.0)
    # 第 20 天同時除息（係數 1.02）與一拆四：未補分割前是單日約 -75% 的假跳空
    closes = [c / (4.0 * 1.02) if i >= 20 else c for i, c in enumerate(px)]
    st.upsert("prices", [{"code": "2327", "date": d, "open": c, "high": c, "low": c, "close": c, "volume": 1e3, "src": "t"}
                         for d, c in zip(ds, closes)])
    st.upsert("crash_adj", [{"code": "2327", "date": ds[20], "kind": "ex", "pre_close": 1.02, "ref_price": 1.0, "factor": 1.02, "src": "t"}])
    assert scan_store_prices(st)["blocked"] == ["2327"]
    st.upsert("crash_adj", [{"code": "2327", "date": ds[20], "kind": "par_split", "pre_close": 4.0, "ref_price": 1.0, "factor": 4.0, "src": "t"}])
    assert math.isclose(load_ev_factors(st, "2327")[ds[20]], 4.08)  # 相乘，不互相覆蓋
    assert scan_store_prices(st)["status"] == "pass"
    adj = st.adjusted_prices("2327")
    assert math.isclose(adj[0]["adj_close"], round(px[0] / 4.08, 4), rel_tol=1e-6)
    assert plausible_adj_factor(22.0) and plausible_adj_factor(0.14) and not plausible_adj_factor(1000.0)
    print("[PASS] 11. 同日除息＋分割係數相乘、補分割後完整性掃描由 block 轉 pass、還原價用到 22 倍級係數")


def test_exright_prefers_dividend_only_ref_price():
    """現金增資除權回歸（2026-11-25 抓漏：6225、3691、6834、2464）：優先採用減除股利參考價，排除有償現增灌水。"""
    import json
    from holdings.sources import parse_tpex_exright, parse_twse_exright

    # 6225 天瀚：純現金增資，除權息參考價 30.04 但減除股利參考價 44.40（= 前收）→ factor 應為 1.0，不得灌水 1.478
    twse_raw = json.dumps({
        "stat": "OK",
        "fields": ["資料日期", "股票代號", "股票名稱", "除權息前收盤價", "除權息參考價", "權值+息值", "權/息", "漲停價格", "跌停價格", "開盤競價基準", "減除股利參考價"],
        "data": [
            ["115年08月18日", "6225", "天瀚", "44.40", "30.04", "14.355834", "權", "48.80", "27.05", "44.40", "44.40"],
            ["115年09月02日", "2464", "盟立", "184.50", "182.30", "2.192145", "權息", "202.00", "164.50", "184.00", "184.02"],
        ],
    }).encode("utf-8")
    res_sii = parse_twse_exright(twse_raw, "u")
    assert len(res_sii) == 2
    assert math.isclose(res_sii[0]["factor"], 1.0, rel_tol=1e-6) and res_sii[0]["ref_price"] == 44.4
    assert math.isclose(res_sii[1]["factor"], 184.5 / 184.02, rel_tol=1e-6)

    # 5314 世紀*（純無償配股 3157 股）兩參考價相同 = 14.75，完整保留 4.1559；3691 碩禾純現增 = 1.0
    tpex_raw = json.dumps({
        "tables": [{
            "fields": ["除權息日期", "代號", "名稱", "除權息前收盤價", "除權息參考價", "權值", "息值", "權值+息值", "權/息", "漲停價", "跌停價", "開始交易基準價", "減除股利參考價"],
            "data": [
                ["115/08/14", "5314", "世紀*", "61.30", "14.75", "46.55", "0", "46.55", "除權", "16.20", "13.30", "14.75", "14.75"],
                ["115/10/27", "3691", "碩禾", "109.00", "106.15", "2.85", "0", "2.85", "除權", "119.50", "95.60", "109.00", "109.00"],
            ],
        }]
    }).encode("utf-8")
    res_otc = parse_tpex_exright(tpex_raw, "u")
    assert math.isclose(res_otc[0]["factor"], 61.3 / 14.75, rel_tol=1e-6)
    assert math.isclose(res_otc[1]["factor"], 1.0, rel_tol=1e-6)

    # 向下相容：舊精簡格式沒有「減除股利參考價」欄時，退回「除權息參考價」
    legacy = json.dumps({"stat": "OK", "fields": ["資料日期", "股票代號", "名稱", "除權息前收盤價", "除權息參考價"],
                         "data": [["114/07/01", "2330", "台積電", "1000.00", "995.00"]]}).encode("utf-8")
    assert math.isclose(parse_twse_exright(legacy, "u")[0]["factor"], 1000.0 / 995.0, rel_tol=1e-6)
    print("[PASS] 12. 官方除權息優先取「減除股利參考價」排除有償現增灌水，無償配股與舊格式完全相容")


def test_data_integrity_applies_factor_across_zero_volume_gap():
    """3085 新零售回歸：減資恢復買賣首日零成交未入表，次日成交須累乘區間 (prev_d, d] 內所有還原係數。"""
    rows = [
        {"date": "2026-09-30", "close": 12.10, "volume": 4.5},
        # 2026-10-12 減資恢復首日零成交缺漏；2026-10-13 才成交收 16.20（相對參考價 15.59 為 +3.91%）
        {"date": "2026-10-13", "close": 16.20, "volume": 3.4},
    ]
    assert scan_price_series(rows, code="3085")["status"] == "block"
    rep = scan_price_series(rows, code="3085", ev_factor={"2026-10-12": 12.10 / 15.59})
    assert rep["status"] == "pass", f"應套用區間內 2026-10-12 減資係數轉 pass，實際：{rep}"
    print("[PASS] 13. 價格完整性掃描跨零成交缺口自動連乘 (prev_d, d] 還原係數，不再誤報")


def test_suspended_capred_and_tdcc_weekly_archive():
    """停牌併辦減資驗證（8101/3073）與 TDCC 每週壓縮歸檔離線測試。"""
    import datetime as dt
    import gzip
    import json
    import tempfile

    import holdings.sources as S
    from holdings.tdcc_archive import archive_tdcc_snapshot, list_archived_snapshots

    # 8101 華冠停牌 90 天併辦減資 80%（換股率 0.20）：停牌前收 1.90 → 參考價 9.50 → 恢復首日收 10.45 (+10.00%)
    twse_aug = json.dumps({"stat": "OK", "data": [["113/08/21", "652,867", "0", "1.9", "1.9", "1.9", "1.90", "0", "1"]]}).encode()
    twse_nov = json.dumps({"stat": "OK", "data": [["113/11/19", "64,874", "0", "10.45", "10.45", "10.45", "10.45", "0", "1"]]}).encode()
    old_ev = S.SUSPENDED_CAPRED_EVENTS
    try:
        S.SUSPENDED_CAPRED_EVENTS = [("8101", "sii", "2024-11-19", 0.20, "測試減資80%")]
        src = S.MarketSource(
            http=_FakeHttp({
                "reducation/TWTAUU": b'{"stat":"OK","fields":[],"data":[]}',
                "date=20240801&stockNo=8101": twse_aug,
                "date=20241101&stockNo=8101": twse_nov,
            }),
            today=dt.date(2026, 11, 25),
        )
        checks: list[dict] = []
        rows = src.capred_range("sii", dt.date(2024, 1, 1), dt.date(2024, 12, 31), checks=checks)
    finally:
        S.SUSPENDED_CAPRED_EVENTS = old_ev
    assert len(rows) == 1 and rows[0]["code"] == "8101" and math.isclose(rows[0]["factor"], 0.20, rel_tol=1e-6)
    assert checks and checks[0]["ok"] is True and checks[0]["first_ret_pct"] == 10.0

    # TDCC 每週壓縮歸檔：首次 archived、重複 unchanged、更正 updated、manifest 與 DB 同步
    csv_v1 = (
        "\ufeff資料日期,證券代號,持股分級,人數,股數,占集保庫存數比例%\n"
        "20261120,2330,12,10,1000000,3.00\n"
        "20261120,2330,15,50,10000000,72.50\n"
        "20261120,2330,17,1200000,25000000,100.00\n"
    ).encode("utf-8")
    csv_v2 = csv_v1.replace(b"72.50", b"73.00")
    with tempfile.TemporaryDirectory() as td:
        adir = Path(td)
        st = Store(":memory:")
        r1 = archive_tdcc_snapshot(csv_v1, archive_dir=adir, store=st)
        assert r1["status"] == "archived" and r1["date"] == "2026-11-20" and r1["db_rows"] == 1
        assert gzip.decompress(Path(r1["file"]).read_bytes()) == csv_v1
        r2 = archive_tdcc_snapshot(csv_v1, archive_dir=adir, store=st)
        assert r2["status"] == "unchanged"
        r3 = archive_tdcc_snapshot(csv_v2, archive_dir=adir, store=st)
        assert r3["status"] == "updated"
        info = list_archived_snapshots(adir)
        assert info["weeks"] == 1 and info["last_date"] == "2026-11-20"
        row_db = st.series("tdcc", "2330", 5)[0]
        assert row_db["big1000_pct"] == 73.0 and row_db["big400_pct"] == 76.0
    print("[PASS] 14. 停牌併辦減資驗證（8101 口徑）與 TDCC 全分級每週壓縮歸檔（冪等／更正／同步 DB）通過")


def test_paper_runner_route_a_and_b1_schedule_state_machine():
    """路線 A 15 均線三階遲滯＋雙核混搭帳本守恆＋防呆攔截，以及路線 B1 每月 10 日調度狀態機（零網路）。"""
    from holdings.paper_runner import compute_route_a_signals, plan_b1_action, step_route_a_ledger

    n = 210
    ds = _dates(n, start_ord=739200)
    # 先漲 165 天（強多 1.75x），後跌 45 天（轉空頭防禦 1.00x）
    c50 = [100.0 + i * 0.4 for i in range(165)] + [166.0 - i * 1.4 for i in range(45)]
    c63, px = [], 20.0
    for i, c in enumerate(c50):
        if i > 0:
            r = c / c50[i - 1] - 1.0
            px *= 1.0 + 2.0 * r
        c63.append(px)
    r50 = [{"date": d, "open": c, "high": c * 1.01, "low": c * 0.99, "close": c, "volume": 1e4} for d, c in zip(ds, c50)]
    r63 = [{"date": d, "open": c, "high": c * 1.02, "low": c * 0.98, "close": c, "volume": 1e4} for d, c in zip(ds, c63)]

    # 1. 強多階段（第 165 天）應為多頭擴張 1.75x（75% 00631L + 25% 0050）
    s_bull = compute_route_a_signals(r50[:165], r63[:165])
    assert s_bull["ok"] is True and s_bull["ensemble_votes_of_15"] == 15
    assert s_bull["targets"]["HYBRID_Fix_Dyn"]["w_00631L"] == 0.75 and s_bull["targets"]["HYBRID_Fix_Dyn"]["w_0050"] == 0.25

    # 2. 空頭階段（第 210 天）應轉為空頭防禦 1.00x（25% 00631L + 50% 0050 + 25% 現金）
    s_bear = compute_route_a_signals(r50, r63)
    assert s_bear["ok"] is True and s_bear["ensemble_votes_of_15"] == 0
    assert s_bear["targets"]["HYBRID_Fix_Dyn"]["w_00631L"] == 0.25 and s_bear["targets"]["HYBRID_Fix_Dyn"]["w_cash"] == 0.25

    # 3. 紙上帳本推進：初始建倉 → 同日重跑冪等 → 切換日掛單 → 次日收盤結算（現金 >= 0）
    led1 = step_route_a_ledger(None, s_bull)
    assert step_route_a_ledger(led1, s_bull) == led1, "同日重複執行必須完全冪等"
    s_bear_prev = compute_route_a_signals(r50[:-1], r63[:-1])
    led2 = step_route_a_ledger(led1, s_bear_prev)
    assert led2["pending_order"] is not None and led2["pending_order"]["w_00631L"] == 0.25
    led3 = step_route_a_ledger(led2, s_bear)
    assert led3["pending_order"] is None and led3["cash_ntd"] > 0 and len(led3["trades"]) == 2

    # 4. 週頻防提早切換驗證：週三單日急跌破所有均線（vote=0）時，週三不提前切檔，等到週五收盤才切至空頭防禦
    # 找一個上週五維持強多（idx >= 164 且 weekday == 4）的切點，往後接週一～週五急跌
    import datetime as dt
    fri_idx = next(i for i in range(160, 166) if dt.date.fromisoformat(ds[i]).weekday() == 4)
    w_r50 = list(r50[: fri_idx + 1])
    w_r63 = list(r63[: fri_idx + 1])
    last_d = dt.date.fromisoformat(ds[fri_idx])
    p50_cur, p63_cur = w_r50[-1]["close"], w_r63[-1]["close"]
    for add_days in (3, 4, 5, 6, 7):  # 週一、二、三、四、五
        nd = (last_d + dt.timedelta(days=add_days)).isoformat()
        p50_cur *= 0.92
        p63_cur *= 0.84
        w_r50.append({"date": nd, "open": p50_cur, "high": p50_cur * 1.01, "low": p50_cur * 0.99, "close": p50_cur, "volume": 1e4})
        w_r63.append({"date": nd, "open": p63_cur, "high": p63_cur * 1.02, "low": p63_cur * 0.98, "close": p63_cur, "volume": 1e4})
    s_wed = compute_route_a_signals(w_r50[:-2], w_r63[:-2])  # 週三（跌破均線但尚未週五）
    assert s_wed["ok"] and s_wed["ensemble_votes_of_15"] == 0
    assert s_wed["targets"]["HYBRID_Fix_Dyn"]["w_00631L"] == 0.75, f"週三不應提前降階，實際：{s_wed['targets']['HYBRID_Fix_Dyn']}"
    s_fri = compute_route_a_signals(w_r50, w_r63)  # 週五收盤正式確認切換
    assert s_fri["ok"] and s_fri["targets"]["HYBRID_Fix_Dyn"]["w_00631L"] == 0.25

    # 5. 反向錯接 00631L 必須被殘差防呆閘門攔截
    bad63 = [{"date": d, "close": 100.0 / (c / 20.0), "volume": 1e4} for d, c in zip(ds, c63)]
    assert compute_route_a_signals(r50, bad63)["ok"] is False

    # 6. 路線 B1 自動排程狀態機：12/09 idle → 12/10 signal → 12/11 settle → 12/12 idle
    b1_empty = {"pending_signal": None, "history": []}
    assert plan_b1_action("2026-12-09", b1_empty)["action"] == "idle"
    p_sig = plan_b1_action("2026-12-10", b1_empty)
    assert p_sig["action"] == "signal" and p_sig["rev_ym"] == "2026-11"
    b1_pend = {"pending_signal": {"rev_ym": "2026-11", "sig_date": "2026-12-10"}, "history": []}
    assert plan_b1_action("2026-12-10", b1_pend)["action"] == "idle"
    p_set = plan_b1_action("2026-12-11", b1_pend)
    assert p_set["action"] == "settle" and p_set["exec_date"] == "2026-12-11"
    b1_done = {"pending_signal": None, "history": [{"rev_ym": "2026-11"}]}
    assert plan_b1_action("2026-12-14", b1_done)["action"] == "idle"

    # 6. 文案合規檢查（零禁語、零 LaTeX）
    _assert_clean(s_bull["disclaimer"] + "\n" + s_bull["regime_label"], "paper_runner")
    print("[PASS] 15. 路線 A 雙核混搭紙上帳本（防呆／冪等／守恆）與 B1 每月 10 日調度狀態機通過")


if __name__ == "__main__":
    test_scan_price_series_detects_bad_slots()
    test_leveraged_pair_residual_guard()
    test_cross_source_conflict_removed_from_factor_lab_prices()
    test_turnover_definition_one_way_vs_two_way()
    test_survivorship_detection_and_forced_warning()
    test_factor_lab_signal_and_fill_same_close_no_future_price()
    test_trend_hysteresis_regime()
    test_trend_dimension_source_and_integrity_fallback()
    test_official_split_tables_parse_and_factor_bounds()
    test_tpex_par_change_derived_from_official_quotes()
    test_same_day_factors_multiply_and_split_clears_breach()
    test_exright_prefers_dividend_only_ref_price()
    test_data_integrity_applies_factor_across_zero_volume_gap()
    test_suspended_capred_and_tdcc_weekly_archive()
    test_paper_runner_route_a_and_b1_schedule_state_machine()
    print("\nALL 15/15 STAGE 5.6 RED-TEAM GUARD TESTS PASSED")
