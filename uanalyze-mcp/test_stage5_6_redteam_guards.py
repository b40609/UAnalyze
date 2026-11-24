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


if __name__ == "__main__":
    test_scan_price_series_detects_bad_slots()
    test_leveraged_pair_residual_guard()
    test_cross_source_conflict_removed_from_factor_lab_prices()
    test_turnover_definition_one_way_vs_two_way()
    test_survivorship_detection_and_forced_warning()
    test_factor_lab_signal_and_fill_same_close_no_future_price()
    test_trend_hysteresis_regime()
    test_trend_dimension_source_and_integrity_fallback()
    print("\nALL 8/8 STAGE 5.6 RED-TEAM GUARD TESTS PASSED")
