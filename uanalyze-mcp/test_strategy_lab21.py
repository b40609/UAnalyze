"""strategy_lab21（策略實證第 2.1 輪）離線測試：
1. 漲跌停判斷：用還原價，除權息與減資日不誤判；2015-06-01 前後門檻；正 2 的 2 倍門檻；當天沒有成交
2. 成交可行性：漲停買不到留現金（不分給其他持股）、已持有不需成交、跌停賣不掉順延、現金不足等比例縮小、
   停損隔一個交易日成交、整期沒有行情的過期結清；沒有漲跌停與停損時與第二輪原口徑逐期相同
3. 基準缺價回補與正 2 擇時的成交可行性、延後一天
4. 事前登記：程式檔雜湊寫進登記檔、±20% 擾動記入試驗帳本、沒登記或登記後改過程式就拒絕執行
5. 端到端（合成資料）：月頻族 58 條、PBO 21 組算半次、ETF 排除、報告的分年表／前後半／拿掉最佳 3 個月、合規
6. 月頻紙上帳本：估值與結算和回測同一組函式、停損隔日、漲停擋買、漏跑與每次延遲換股都記偏離

完全離線（:memory: SQLite 與暫存目錄），絕不連外、絕不寫入 private/。
執行：python -X utf8 test_strategy_lab21.py
"""
from __future__ import annotations

import array
import datetime as dt
import hashlib
import itertools
import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import test_strategy_lab2 as t2
from holdings import strategy_lab as sl
from holdings import strategy_lab2 as sl2
from holdings import strategy_lab21 as s21
from holdings import strategy_paper as sp
from holdings import trial_ledger as tl_mod
from holdings.debate import BANNED_PHRASES, SYCOPHANCY_PHRASES
from holdings.store import Store

BUY, SELL = sl2.BUY_COST_PCT, sl2.SELL_COST_PCT
QUIET = lambda *_a: None


def _weekdays(start: str, n: int) -> list[str]:
    out: list[str] = []
    d = dt.date.fromisoformat(start)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def _panel(days: list[str], series: dict[str, list[float | None]]) -> sl2.DailyPanel:
    """手刻的小面板：None 代表當天沒有成交。還原價 = 原始價（沒有除權息）。"""
    p = sl2.DailyPanel()
    p.days = list(days)
    for c, px in series.items():
        idx = [i for i, v in enumerate(px) if v is not None]
        p.di[c] = array.array("i", idx)
        p.close[c] = array.array("d", [float(px[i]) for i in idx])  # type: ignore[arg-type]
        p.vol[c] = array.array("d", [1000.0] * len(idx))
        p.adj[c] = p.close[c]
    return p


def _quotes(code: str, days: list[str], closes: list[float | None]) -> list[dict]:
    return [{"code": code, "date": d, "market": "sii", "open": c, "high": c, "low": c, "close": c, "volume": 1000.0, "src": "test"}
            for d, c in zip(days, closes, strict=True) if c is not None]


def test_1_limit_state() -> None:
    """漲跌停判斷用還原價：除權息、減資日不誤判；門檻依日期；沒有成交回 none。"""
    # (1) 門檻與日期：2015-06-01 以前 6.5%，之後 9.5%
    old_days = _weekdays("2015-05-25", 5)        # 5/25～5/29
    new_days = _weekdays("2015-06-01", 6)        # 6/1～6/8
    days = old_days + new_days
    #          5/25  5/26(+6.5%) 5/27(-6.6%)  5/28   5/29   6/1(+6.6%) 6/2(+9.4%) 6/3(+9.5%) 6/4(-9.5%) 6/5 無成交 6/8
    px = [100.0, 106.5, 99.47, 99.47, 99.47, 106.04, 116.01, 127.04, 114.96, None, 114.96]
    p = _panel(days, {"2001": px, "00631L": [20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 23.0, 23.0, 27.4, 27.4, 27.4]})
    got = [p.limit_state("2001", i) for i in range(len(days))]
    assert got == ["ok", "up", "down", "ok", "ok", "ok", "ok", "up", "down", "none", "ok"], got
    # 正好等於門檻（100 → 109.5）也算漲停：浮點誤差不可讓它漏掉
    p_edge = _panel(_weekdays("2024-03-04", 3), {"2002": [100.0, 109.5, 99.0975]})
    assert [p_edge.limit_state("2002", i) for i in range(3)] == ["ok", "up", "down"]
    # 正 2 的門檻是 2 倍：+15% 不算漲停、+19.1% 才算
    assert p.limit_state("00631L", 6) == "up" and p.limit_state("00631L", 6, mult=sl2.LEV2_LIMIT_MULT) == "ok"
    assert p.limit_state("00631L", 8, mult=sl2.LEV2_LIMIT_MULT) == "up"
    assert p.limit_state("9999", 3) == "none"

    # (2) 除息與減資：經由 DailyPanel.load 的還原價判斷。原始價在除息日 −10%、在減資日 +100%，都不是漲跌停
    st = Store(":memory:")
    d4 = _weekdays("2024-07-08", 6)
    #      7/8    7/9    7/10 除息(前收 100、參考價 90)  7/11 +10%（真的漲停）  7/12 減資(前收 99、參考價 198)  7/15 −10%（真的跌停）
    raw = [100.0, 100.0, 90.0, 99.0, 198.0, 178.2]
    st.upsert("market_quotes", _quotes("2003", d4, raw))
    adj_ev = {"2003": [{"date": d4[2], "factor": 100.0 / 90.0}, {"date": d4[4], "factor": 99.0 / 198.0}]}
    pl = sl2.DailyPanel.load(st, adj_ev, extra_codes=())
    states = [pl.limit_state("2003", i) for i in range(6)]
    assert states == ["ok", "ok", "ok", "up", "ok", "down"], states
    # 對照：同一段價格如果不還原（沒有除權息事件），除息日會被誤判成跌停、減資日誤判成漲停
    raw_only = sl2.DailyPanel.load(st, {}, extra_codes=())
    assert [raw_only.limit_state("2003", i) for i in (2, 4)] == ["down", "up"]
    print("[PASS] 1. 漲跌停判斷：6.5%／9.5% 門檻依日期、正好等於門檻、正 2 兩倍門檻、除息與減資日不誤判、沒有成交")


def test_2_feasible_period() -> None:
    """成交可行性口徑的單期規則（手算對照）。"""
    days = _weekdays("2024-03-04", 6)
    ei, xi = 1, 5
    px: dict[str, list[float | None]] = {
        "A": [100.0, 110.0, 110.0, 110.0, 110.0, 121.0],     # 成交日收盤漲停，之後到期末 +10%
        "B": [50.0, 50.0, 51.0, 52.0, 53.0, 55.0],            # 正常，期間 +10%
        "G": [30.0, 30.0, 30.0, 30.0, 30.0, 33.0],            # 正常，期間 +10%
        "C": [100.0, 90.0, 90.0, 90.0, 90.0, 99.0],           # 成交日收盤跌停（買得到），期間 +10%
        "N": [100.0, None, 100.0, 100.0, 100.0, 110.0],       # 成交日當天沒有成交
        "D": [100.0, 90.0, 81.0, 80.0, 85.0, 90.0],           # 成交日與隔天都跌停，第 3 天才賣得掉（80）
        "E": [100.0, 90.0, 81.0, 72.9, 65.61, 59.049],        # 一路跌停到期末，整期賣不掉
        "S": [100.0, 100.0, 88.0, 95.0, 120.0, 120.0],        # 第 2 天收盤觸發停損，第 3 天收盤 95 賣出
        "S2": [100.0, 100.0, 88.0, 79.0, 78.0, 90.0],         # 觸發後隔天又跌停，再順延一天（78）
        "S3": [100.0, 100.0, 100.0, 100.0, 88.0, 79.0],       # 期末前一天觸發、期末當天跌停：賣不掉，併入下一期
        "S4": [100.0, 100.0, 100.0, 100.0, 100.0, 88.0],      # 期末當天才跌破：不觸發，由換股處理
        "H": [100.0, None, None, None, None, None],           # 之後整期沒有行情
    }
    p = _panel(days, px)

    # (1) 漲停買不到：那部分權重留現金，不分給其他持股；當天沒有成交同樣買不到；跌停買得到
    r = sl2.feasible_period(p, ei, xi, {}, {"A": 0.3, "B": 0.3, "N": 0.2, "C": 0.2})
    assert sorted((c, round(w, 6), stt) for c, w, stt in r["blocked"]) == [("A", 0.3, "up"), ("N", 0.2, "none")], r["blocked"]
    assert r["start_weights"] == {"B": 0.3, "C": 0.2} and r["n_buy_orders"] == 4
    assert abs(r["gross_pct"] - 5.0) < 1e-9 and abs(r["cost_pct"] - BUY * 0.5) < 1e-12
    assert abs(r["net_pct"] - (5.0 - BUY * 0.5)) < 1e-9
    # 對照：第二輪原口徑把漲停那檔照樣買進，毛報酬會是 0.3*10 + 0.3*10 + 0.2*10（N 買不到、權重分給其他三檔）= 10%
    old = sl2.simulate_monthly(p, [{"ei": ei}, {"ei": xi}], [[("A", 0.3), ("B", 0.3), ("N", 0.2), ("C", 0.2)]])
    assert abs(old["gross"][0] - 10.0) < 1e-6

    # (2) 已經持有的部位不需要成交：成交日漲停也照樣持有，沒有買賣成本；只有高於現有權重的差額算買進、買不到
    r = sl2.feasible_period(p, ei, xi, {"A": 0.5}, {"A": 0.5})
    assert r["buys"] == 0.0 and r["cost_pct"] == 0.0 and abs(r["gross_pct"] - 5.0) < 1e-9 and not r["blocked"]
    r = sl2.feasible_period(p, ei, xi, {"A": 0.3}, {"A": 0.5})
    assert [(c, round(w, 6), stt) for c, w, stt in r["blocked"]] == [("A", 0.2, "up")] and r["start_weights"] == {"A": 0.3}
    # 收盤漲停賣得掉
    r = sl2.feasible_period(p, ei, xi, {"A": 0.5}, {})
    assert abs(r["sells_now"] - 0.5) < 1e-12 and abs(r["cost_pct"] - SELL * 0.5) < 1e-12 and r["gross_pct"] == 0.0 and not r["deferred"]

    # (3) 跌停賣不掉：順延到第一個可賣日（第 3 天收盤 80），賣出後留現金
    r = sl2.feasible_period(p, ei, xi, {"D": 0.4}, {})
    lot = r["lots"][0]
    assert [(c, round(w, 6), stt) for c, w, stt in r["deferred"]] == [("D", 0.4, "down")]
    assert lot["sold"] and lot["why"] == "deferred" and lot["sold_day"] == 3
    assert abs(r["gross_pct"] - 0.4 * (80.0 / 90.0 - 1.0) * 100.0) < 1e-9
    assert abs(r["cost_pct"] - SELL * 0.4 * 80.0 / 90.0) < 1e-9 and r["end_weights"] == {} and r["n_deferred_sold"] == 1
    # 整期都跌停：賣不掉，期末仍在持股裡（下一期再判斷）
    r = sl2.feasible_period(p, ei, xi, {"E": 0.4}, {})
    assert not r["lots"][0]["sold"] and r["cost_pct"] == 0.0 and set(r["end_weights"]) == {"E"}
    nav_end = 1.0 + 0.4 * (59.049 / 90.0 - 1.0)
    assert abs(r["end_weights"]["E"] - 0.4 * (59.049 / 90.0) / nav_end) < 1e-9

    # (4) 賣不掉佔住資金：現金只有 0.4，要買 1.0 → 預扣買入手續費後各檔等比例縮小，絕不超買透支現金
    r = sl2.feasible_period(p, ei, xi, {"D": 0.6}, {"B": 0.5, "G": 0.5})
    max_buy_04 = 0.4 / (1.0 + BUY / 100.0)
    assert r["scaled"] and abs(r["buys"] - max_buy_04) < 1e-12
    assert abs(r["start_weights"]["B"] - max_buy_04 / 2.0) < 1e-12 and abs(r["start_weights"]["G"] - max_buy_04 / 2.0) < 1e-12
    assert abs(sum(r["start_weights"].values()) + r["buys"] * (BUY / 100.0) - 1.0) < 1e-12
    assert abs(r["cash_after_entry"]) < 1e-12

    # (5) 停損：收盤觸發、下一個交易日收盤成交（滿倉進場同樣預扣買入手續費縮放）
    r = sl2.feasible_period(p, ei, xi, {}, {"S": 1.0}, stop_pct=10.0)
    max_full = 1.0 / (1.0 + BUY / 100.0)
    lot = r["lots"][0]
    assert lot["why"] == "stop" and lot["trig_day"] == 2 and lot["sold_day"] == 3 and abs(lot["ret"] - (-0.05)) < 1e-12
    assert abs(r["net_pct"] - max_full * (-5.0 - BUY - SELL * 0.95)) < 1e-9 and r["n_stop"] == 1
    # 對照：原口徑是觸發當天同一個收盤價成交（−12%）；不設停損是 +20% x 滿倉可買本金
    assert abs(sl2.period_returns(p, ["S"], ei, xi, stop_pct=10.0)["S"][0] - (-12.0)) < 1e-9
    assert abs(sl2.feasible_period(p, ei, xi, {}, {"S": 1.0})["gross_pct"] - max_full * 20.0) < 1e-9
    # 觸發後隔天跌停：再順延一天
    lot = sl2.feasible_period(p, ei, xi, {}, {"S2": 1.0}, stop_pct=10.0)["lots"][0]
    assert lot["why"] == "stop" and lot["sold_day"] == 4 and abs(lot["ret"] - (-0.22)) < 1e-12
    # 期末前一天觸發、期末當天跌停：這一期賣不掉，併入下一期
    r = sl2.feasible_period(p, ei, xi, {}, {"S3": 1.0}, stop_pct=10.0)
    assert r["n_stop"] == 0 and r["n_stop_unsold"] == 1 and set(r["end_weights"]) == {"S3"}
    # 期末當天才跌破：不觸發
    r = sl2.feasible_period(p, ei, xi, {}, {"S4": 1.0}, stop_pct=10.0)
    assert r["n_stop"] == 0 and r["n_stop_unsold"] == 0 and r["lots"][0]["trig_day"] is None

    # (6) 要賣但之後整期沒有行情：期末以最後一筆收盤結清並標記過期；期中估值（final=False）先不結清
    r = sl2.feasible_period(p, ei, xi, {"H": 0.3}, {})
    assert r["lots"][0]["why"] == "stale" and r["n_stale"] == 1 and abs(r["cost_pct"] - SELL * 0.3) < 1e-12 and r["end_weights"] == {}
    r = sl2.feasible_period(p, ei, xi, {"H": 0.3}, {}, final=False)
    assert not r["lots"][0]["sold"] and set(r["end_weights"]) == {"H"}

    # (7) 逐期接續：第一期賣不掉的 E 在第二期繼續算在持股裡，沒有憑空消失
    days2 = _weekdays("2024-03-04", 9)
    p2 = _panel(days2, {"E": [100.0, 90.0, 81.0, 72.9, 72.0, 72.0, 72.0, 72.0, 72.0], "B": [50.0] * 9})
    sim = sl2.simulate_monthly_feasible(p2, [{"ei": 0}, {"ei": 1}, {"ei": 3}, {"ei": 8}], [[("E", 0.5)], [], []])
    fz = sim["feasibility"]
    assert fz["deferred_sells"] == 2 and fz["deferred_sold"] == 1, fz   # 第 2 期整期賣不掉、第 3 期第一天賣掉
    assert sim["n_held"][1] == 1 and sim["n_held"][2] == 1 and sim["cost_pct"][1] == 0.0 and sim["cost_pct"][2] > 0.0

    # (8) 新買進報酬（安慰劑的母體報酬）：漲停買不到 = 0、沒有成交的不列、其餘照同一套停損規則
    fr = sl2.fresh_entry_returns(p, ["A", "B", "N", "S"], ei, xi, stop_pct=10.0)
    assert fr["A"] == 0.0 and "N" not in fr and abs(fr["B"] - 10.0) < 1e-9 and abs(fr["S"] - (-5.0)) < 1e-9

    # (9) 12-06 跨家審查回歸：9 檔平盤滿倉自融資零透支，以及對等口徑安慰劑單標籤恆等性（p == 1.0）
    flat_codes = {str(k): [100.0, 100.0] for k in range(9)}
    pf_flat = _panel(["2026-01-02", "2026-01-05"], flat_codes)
    ex_flat = sl2.feasible_period(pf_flat, 0, 1, {}, dict.fromkeys(flat_codes, 1.0 / 9.0))
    implied_cash = 1.0 - ex_flat["buys"] - ex_flat["cost_pct"] / 100.0
    assert ex_flat["fee_scaled"] is True and ex_flat["scaled"] is False
    assert abs(implied_cash) < 1e-12 and ex_flat["cash_after_entry"] >= 0.0
    assert abs(ex_flat["buys"] - 1.0 / (1.0 + BUY / 100.0)) < 1e-12

    p_id = _panel(
        ["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09", "2026-01-12", "2026-01-13"],
        {"A": [100.0, 100.0, 110.0, 121.0, 133.1, 146.41, 161.051, 177.1561]},
    )
    sch_id = [{"ei": i} for i in (0, 2, 4, 6, 7)]
    pl_id = sl2.feasible_shuffled_label_placebo(p_id, sch_id, [{"A": 0.12}] * 4, [["A"]] * 4, n_perm=200)
    assert pl_id["p_value"] == 1.0, pl_id
    # 舊版無狀態 shuffled_label_placebo 若遭誤傳口徑不匹配的 real_net_by_period 應直接拒絕，不得吐出假顯著 p 值
    from holdings.stat_guard import shuffled_label_placebo

    r_id = sl2.simulate_monthly_feasible(p_id, sch_id, [[("A", 0.12)]] * 4)
    uni_id = [sl2.fresh_entry_returns(p_id, ["A"], a["ei"], b["ei"]) for a, b in itertools.pairwise(sch_id)]
    try:
        shuffled_label_placebo(
            [["A"]] * 4, uni_id, weights_by_period=[{"A": 0.12}] * 4,
            cost_pct_by_period=r_id["cost_pct"], real_net_by_period=r_id["net"], n_perm=50,
        )
    except ValueError as e:
        assert "口徑不一致" in str(e)
    else:
        raise AssertionError("單標籤口徑不一致的 real_net_by_period 必須被拒絕")
    print("[PASS] 2. 成交可行性：漲停買不到留現金、已持有不需成交、跌停順延、自融資縮小、停損隔日成交、對等置換恆等性")


def test_3_bench_fallback_and_timing() -> None:
    """基準缺價回補（複審 P2-3）與正 2 擇時的成交可行性、延後一天。"""
    days = _weekdays("2024-03-04", 12)
    sched = [{"ei": 2}, {"ei": 5}, {"ei": 8}]
    p = _panel(days, {"0050": [10.0, 10.0, None, 11.0, 11.0, 12.0, 12.0, 12.0, 13.0, 13.0, 13.0, 13.0],
                      "LATE": [None, None, None, None, 5.0, 5.0, 5.0, 5.0, 6.0, 6.0, 6.0, 6.0]})
    old, stale_old = sl2.bench_series(p, sched, "0050")
    assert old[0] is None and abs(old[1] - round((13.0 / 12.0 - 1.0) * 100.0, 4)) < 1e-9 and stale_old == []
    new, stale_new = sl2.bench_series(p, sched, "0050", fallback=True)
    assert abs(new[0] - 20.0) < 1e-9 and stale_new == [0] and new[1] == old[1]   # 成交日沒有成交 → 用前一筆收盤 10、並標記
    late, _st = sl2.bench_series(p, sched, "LATE", fallback=True)
    assert late[0] is None and abs(late[1] - 20.0) < 1e-9                         # 掛牌前仍然沒有

    # 正 2 擇時：0050 第 5 天收盤站上 3 日均線 → 第 6 天收盤要買；那天正 2 收盤 +20%（兩倍門檻的漲停）買不到 → 第 7 天才買
    tp = _panel(days, {"0050": [10.0, 10.0, 10.0, 10.0, 10.0, 12.0, 13.0, 14.0, 15.0, 16.0, 17.0, 18.0],
                       "00631L": [20.0, 20.0, 20.0, 20.0, 20.0, 20.0, 24.0, 24.0, 26.0, 26.0, 26.0, 26.0]})
    ts = [{"ei": 1}, {"ei": 11}]
    plain = sl2.timing_series(tp, ts, ma_days=3)
    fx = sl2.timing_series(tp, ts, ma_days=3, feasible=True)
    assert plain["pos_by_day"][7] == 1 and plain.get("blocked_switches") == 0
    assert fx["pos_by_day"][7] == 0 and fx["pos_by_day"][8] == 1 and fx["sw_by_day"][8] == 1 and fx["blocked_switches"] == 1
    # 延後一天（lag=3）：第 5 天的訊號在第 7 天收盤成交 → 第 8 天才有部位
    d1 = sl2.timing_series(tp, ts, ma_days=3, lag=3)
    assert d1["pos_by_day"][7] == 0 and d1["pos_by_day"][8] == 1
    # 紙上帳本用的區間報酬：第 7 天收盤到第 10 天收盤 = 第 8 天的 +8.33% 扣一次切換 0.25%
    r = sl2.timing_window_pct(fx, 7, 10)
    assert abs(r - ((26.0 / 24.0 - 1.0) * 100.0 - sl2.ETF_ONE_WAY_COST_PCT)) < 1e-9
    # 建帳日（第 8 天收盤）才從空手進場：隔天雖然沒有切換，仍要扣一次進場成本
    assert abs(sl2.timing_window_pct(fx, 8, 10) - 0.0) < 1e-12
    assert abs(sl2.timing_window_pct(fx, 8, 10, enter_flat_at=8) - (-sl2.ETF_ONE_WAY_COST_PCT)) < 1e-9
    # 0050 某天沒有收盤：成交可行性口徑沿用前一天的訊號，原口徑那天資料不足
    gap = _panel(days, {"0050": [10.0, 10.0, 10.0, 10.0, 10.0, 12.0, 13.0, 14.0, None, 16.0, 17.0, 18.0],
                        "00631L": [20.0] * 12})
    assert sl2.timing_series(gap, ts, ma_days=3)["pos_by_day"][10] is None
    assert sl2.timing_series(gap, ts, ma_days=3, feasible=True)["pos_by_day"][10] == 1
    print("[PASS] 3. 基準缺價用前一筆收盤並標記；正 2 擇時漲停延後一天買、延後一天成交、建帳進場成本、0050 缺價沿用訊號")


def _lf_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _mutated_db() -> tuple[Store, dict[str, str]]:
    """合成資料庫加上三個情境：某個成交日全部個股收盤 +10%（漲停）、某個成交日 0050 沒有成交、母體裡有 0050（ETF）。"""
    st = t2._build_synthetic_db()
    all_days = [r[0] for r in st.db.execute("SELECT DISTINCT date FROM market_quotes ORDER BY date")]
    by_ym = {pt["ym"]: pt for pt in sl2.monthly_schedule(all_days)}
    limit_day = by_ym["2022-03"]["entry_day"]
    gap_day = by_ym["2023-05"]["entry_day"]
    st.db.execute("UPDATE market_quotes SET close = close * 1.10 WHERE code LIKE '12%' AND date >= ?", (limit_day,))
    st.db.execute("DELETE FROM market_quotes WHERE code = '0050' AND date = ?", (gap_day,))
    return st, {"limit_day": limit_day, "gap_day": gap_day}


def test_4_prereg_and_end_to_end() -> None:
    """事前登記（含程式檔雜湊與擾動入帳）、未登記拒絕執行、端到端報告。"""
    st, info = _mutated_db()
    assert s21.STEPM_BOOT >= 10000 and str(s21.STEPM_BOOT) in s21.PREREG_CRITERIA["c3_stepm"]
    assert s21.PBO_TIE == "half" and s21.PBO_METRIC == "sharpe"
    for word in ("夏普", "算半次", "原論文"):
        assert any(word in x for x in s21.PREREG_CRITERIA["changes_vs_round2"]), word
    with tempfile.TemporaryDirectory() as td:
        ledger = Path(td) / "trial_ledger.jsonl"
        pdir = Path(td) / "research"

        # (1) 還沒登記：record=True 不計算
        res0 = s21.run_round21(st, min_market_coverage=5, trial_ledger=ledger, record=True, n_boot=200, n_perm=20, log=QUIET)
        assert res0["ready"] is False and "事前登記" in res0["error"]

        # (2) 登記：首輪 671 + 第二輪 16 補記、本輪 106 筆（含 ±20% 擾動）、登記檔帶程式檔雜湊
        reg = s21.register_round21(trial_ledger=ledger, data_fingerprint="fp_test", prereg_dir=pdir)
        assert reg["prior_rounds_added"] == 687 and reg["trials_added"] == 106 and reg["criteria_added"] == 1, reg
        assert reg["summary"]["n_trials_for_correction"] == 793 and reg["summary"]["chain_ok"] is True
        doc = json.loads(Path(reg["prereg_file"]).read_text(encoding="utf-8"))
        assert set(doc["code_files"]) == set(s21.CODE_FILES) >= {"strategy_lab2.py", "strategy_lab.py", "stat_guard.py"}
        for name, h in doc["code_files"].items():
            assert h == _lf_sha(HERE / "holdings" / name), name
        roles = list(doc["roles"].values())
        assert roles.count("main") == 7 and roles.count("perturbation") == 14 and roles.count("retro_monthly") == 14
        assert roles.count("retro_quarterly") == 56 and roles.count("delay_fx") == 7 and roles.count("delay_orig") == 7
        ledger_ids = {json.loads(line)["strategy_id"] for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()}
        for sid in ("N2_price_newhigh_rev_confirm_fx", "N2_price_newhigh_rev_confirm_fx@x0.8", "N2_price_newhigh_rev_confirm_fx@x1.2",
                    "N2_price_newhigh_rev_confirm@x0.8", "M10_tw_revenue_high@x1.2", "T7_00631l_ma200_timing_fx@d1",
                    "N2_price_newhigh_rev_confirm@d1", s21.WF_FLOW_FX):
            assert sid in ledger_ids, f"試驗帳本缺 {sid}"
        assert "N2_price_newhigh_rev_confirm" in ledger_ids, "第二輪的舊 ID 要保留"
        assert doc["known_before_registration"] and doc["exec_rule"] == list(s21.EXEC_RULE)
        # 重複登記不灌水
        reg2 = s21.register_round21(trial_ledger=ledger, data_fingerprint="fp_test", prereg_dir=pdir)
        assert reg2["trials_added"] == 0 and reg2["criteria_added"] == 0 and reg2["registrations_in_ledger"] == 1

        # (3) 第二輪原口徑的報告（同一份資料、同一支程式）當重現檢查的對照
        r2 = sl2.run_round2(st, min_market_coverage=5, record=False, n_boot=200, n_perm=20, log=QUIET)
        assert r2["ready"], r2.get("error")
        old_json = Path(td) / "old_r2.json"
        old_json.write_text(json.dumps(r2, ensure_ascii=False, default=str), encoding="utf-8")

        # (4) 登記後執行
        res = s21.run_round21(st, min_market_coverage=5, trial_ledger=ledger, record=True, n_boot=300, n_perm=20,
                              old_report_json=old_json, prereg_dir=pdir, log=QUIET)
        assert res["ready"], res.get("error")
        assert res["prereg"]["recorded"] is True and res["prereg"]["prereg_hash"] == reg["prereg_hash"]
        assert Path(res["prereg"]["prereg_file"]).name == Path(reg["prereg_file"]).name
        assert res["params"]["n_trials_total"] == 793 and res["params"]["n_boot"] == 300
        m, mt = res["monthly"], res["multiple_testing"]
        assert m["n_columns"] == 58 and mt["quarterly_columns"] == 735
        sm = mt["stepm_monthly"]
        assert sm["n_boot"] == 300 and sm["n_hypotheses"] + len(sm["excluded"]) == 58
        role_n: dict[str, int] = {}
        for x in sm["results"]:
            role_n[x["role"]] = role_n.get(x["role"], 0) + 1
        assert role_n.get("main", 0) + sum(1 for e in sm["excluded"] if e["label"] in s21.FX_ORDER) == 7, role_n
        assert set(role_n) <= {"main", "flow", "perturbation", "delay_fx", "delay_orig", "round2_original",
                               "round2_original_flow", "retro_monthly"}, role_n
        pbo = mt["pbo_monthly"]
        assert pbo["tie_rule"] == "half" and pbo["metric"] == "sharpe" and pbo["n_strategies"] + len(pbo["excluded"]) == 21
        assert pbo["n_splits"] == s21.PBO_SPLITS and {"pbo_le", "pbo_lt", "pbo_half", "n_ties_at_median"} <= set(pbo)
        rows = m["rows"]
        assert [r["id"] for r in rows] == list(s21.FX_ORDER)
        for r in rows:
            assert set(r["verdict"]["checks"]) == {"c1_full_sample_excess_positive", "c2_rolling_oos_ok", "c3_stepm_rejected",
                                                   "c4_dsr_ok", "c5_family_pbo_ok", "c6_placebo_ok"}
            assert r["extra"]["by_year"] and "t_stat_ex_top3" in r["extra"] and len(r["extra"]["top3_excess_months"]) == 3
            assert "first_half_ann_excess_pct" in r and "second_half_ann_excess_pct" in r
            assert set(r["compare"]) == {"original_round2_basis", "original_on_new_bench", "delay1_fx", "delay1_original",
                                         "delay1_original_review_basis"}
            assert "min_track_record_periods" in r["deflated_sharpe"]
        assert res["passed_ids"] == [r["id"] for r in rows if r["verdict"]["passed"]]
        # 基準缺價（複審 P2-3）：0050 在一個成交日沒有成交，第二輪口徑整期剔除前後兩個月，新口徑用前一筆收盤並標記
        assert m["n_months"] - m["round2_months"] == 2 and m["bench_stale_months"] == ["2023-04", "2023-05"], m["bench_stale_months"]
        # 成交可行性（複審 P1-1）：2022-03 成交日全部個股收盤漲停，那天的買單都買不到
        blocked = {r["id"]: r["feasibility"]["blocked_up"] for r in rows if r["id"] != s21.FX_TIMING}
        assert sum(blocked.values()) > 0, blocked
        # 重現檢查：原口徑用同一支程式重算，和第二輪報告逐項相同
        rc = res["reproduction_check"]
        assert rc["checked"] and rc["all_same"] and rc["same_fingerprint"], rc
        # ETF 排除（複審 P2-8）
        for r in rows:
            assert all(not c.startswith("00") for c in r.get("latest_picks") or []), r["id"]

        md = s21.format_markdown(res)
        for must in ("主表：成交可行性口徑 7 組", "三種口徑對照", "分年報酬", "前後半與集中度", "拿掉超額最大 3 個月後的 t 值",
                     "0050 還原收盤對自身 200 日線", "候選策略來自已公開的回測", "同一個訊號家族", "不算獨立假設",
                     "登記鎖住的程式檔雜湊", "客觀免責聲明", "StepM", "Deflated Sharpe", "PBO", "原口徑延後一天", "新口徑延後一天"):
            assert must in md, f"報告缺少：{must}"
        paths = s21.write_report(res, out_dir=pdir)
        assert Path(paths["markdown"]).name.startswith("strategy_lab_r21_") and Path(paths["json"]).exists()
        assert not list(pdir.glob("strategy_lab_r2_*")), "第 2.1 輪不可寫出或覆蓋第二輪檔名的報告"
        t2._assert_clean_all([md, res["conclusions"], res["limitations"], s21.PREREG_CRITERIA, list(s21.EXEC_RULE),
                              s21.META_FX, list(s21.KNOWN_BEFORE_REGISTRATION)], "strategy_lab21 報告")

        # (5) 登記後改了被鎖住的程式檔：雜湊不符 → 拒絕執行；重新登記會在帳本多留一筆、登記檔是另一個檔
        fake_here = Path(td) / "code"
        fake_here.mkdir()
        for name in s21.CODE_FILES:
            shutil.copyfile(HERE / "holdings" / name, fake_here / name)
        real_here = s21.HERE
        try:
            s21.HERE = fake_here
            assert s21.is_registered(ledger, s21.prereg_document()["prereg_hash"]) is True   # 內容相同，雜湊相同
            with (fake_here / "strategy_lab2.py").open("a", encoding="utf-8") as fh:
                fh.write("\n# 登記之後偷改一行\n")
            assert s21.prereg_document()["prereg_hash"] != reg["prereg_hash"]
            res_bad = s21.run_round21(st, min_market_coverage=5, trial_ledger=ledger, record=True, n_boot=200, n_perm=20, log=QUIET)
            assert res_bad["ready"] is False and "雜湊不符" in res_bad["error"]
            reg3 = s21.register_round21(trial_ledger=ledger, data_fingerprint="fp_test", prereg_dir=pdir)
            assert reg3["criteria_added"] == 1 and reg3["registrations_in_ledger"] == 2 and reg3["trials_added"] == 0
            assert reg3["prereg_file"] != reg["prereg_file"] and Path(reg["prereg_file"]).exists()
        finally:
            s21.HERE = real_here
        assert tl_mod.summarize_trials(path=ledger)["chain_ok"] is True
    _ = info
    print("[PASS] 4. 事前登記帶程式檔雜湊與擾動入帳（793 組）、未登記或改過程式拒絕執行、月頻族 58 條、PBO 21 組算半次、報告與合規")


def test_5_engine_equivalence_and_etf() -> None:
    """沒有漲跌停、沒有停損、同一組目標權重時，成交可行性模擬與第二輪原口徑逐期相同；月頻新母體沒有 00 開頭的 ETF。"""
    st = t2._build_synthetic_db()
    base = sl._load_base(st, min_market_coverage=5)
    prep = sl2.monthly_prepare(st, base, liq_min_k=sl.LIQ_MIN_VALUE_K, log=QUIET)
    assert prep["ready"], prep.get("error")
    panel, sched, m0 = prep["panel"], prep["sched"], prep["start"]
    n_m = len(prep["labels"])
    # 合成資料的價格是平滑的：全期間沒有任何一檔在任何一天漲跌停
    for c in panel.di:
        assert all(panel.limit_state(c, int(d)) == "ok" for d in panel.di[c]), c
    for s in sl2.MONTHLY_STOCK:
        if sl2.MONTHLY_META[s]["stop_pct"]:
            continue
        w = prep["weights"]["all"][s][1.0]
        a = sl2.simulate_monthly(panel, sched, w)
        b = sl2.simulate_monthly_feasible(panel, sched, w)
        for i in range(m0, n_m):
            assert (a["net"][i] is None) == (b["net"][i] is None)
            if a["net"][i] is not None:
                # 滿倉換股時 feasible 口徑會預扣買賣費用再縮放買單（不超買手續費），與舊口徑僅存在極小自融資縮放差
                assert abs(a["net"][i] - b["net"][i]) < 0.06 and abs(a["cost_pct"][i] - b["cost_pct"][i]) < 0.002, (s, i)
        assert b["feasibility"]["blocked_up"] == 0 and b["feasibility"]["deferred_sells"] == 0
    # 零費率時沒有自融資費用縮放差，兩套模擬在無漲跌停下逐期逐位完全等價
    old_buy, old_sell = sl2.BUY_COST_PCT, sl2.SELL_COST_PCT
    sl2.BUY_COST_PCT, sl2.SELL_COST_PCT = 0.0, 0.0
    try:
        w0 = prep["weights"]["all"]["M10m_tw_revenue_high_monthly"][1.0]
        a0 = sl2.simulate_monthly(panel, sched, w0)
        b0 = sl2.simulate_monthly_feasible(panel, sched, w0)
        for i in range(m0, n_m):
            if a0["net"][i] is not None:
                assert abs(a0["net"][i] - b0["net"][i]) < 2e-4 and b0["cost_pct"][i] == 0.0, i
    finally:
        sl2.BUY_COST_PCT, sl2.SELL_COST_PCT = old_buy, old_sell
    # ETF：原母體含 0050，新母體沒有任何 00 開頭的代號；目標權重也沒有
    assert any("0050" in prep["codes"]["all"][i] for i in range(m0, n_m))
    for i in range(m0, n_m):
        assert not [c for c in prep["codes"]["no_etf"][i] if c.startswith("00")]
        assert set(prep["codes"]["no_etf"][i]) == {c for c in prep["codes"]["all"][i] if not c.startswith("00")}
        for s in sl2.MONTHLY_STOCK:
            for sc in prep["weights"]["no_etf"][s]:
                assert not [c for c, _w in prep["weights"]["no_etf"][s][sc][i] or [] if c.startswith("00")]
    assert sl2.is_etf_code("0050") and sl2.is_etf_code("0056") and not sl2.is_etf_code("2330")
    # 紙上帳本用的即時選股（_fx 版）也排除 ETF，並帶面板給帳本估值
    lp = s21.live_picks_fx(st, strategies=("N4_near_52w_high_fx", s21.FX_TIMING))
    assert lp["ready"] and "context" in lp and set(lp["picks"]) == {"N4_near_52w_high_fx"}
    assert not [c for c, _w in lp["picks"]["N4_near_52w_high_fx"] if c.startswith("00")]
    lp_old = sl2.live_picks_monthly(st, strategies=("N4_near_52w_high",))
    assert "context" not in lp_old and "0050" in [c for c, _w in lp_old["picks"]["N4_near_52w_high"]]
    try:
        s21.live_picks_fx(st, strategies=("N4_near_52w_high",))
    except ValueError:
        pass
    else:
        raise AssertionError("live_picks_fx 只收 _fx 版的策略 ID")
    print("[PASS] 5. 沒有漲跌停與停損時新舊模擬逐期相同；月頻新母體與即時選股排除 00 開頭的 ETF")


def test_6_paper_ledger_monthly() -> None:
    """月頻紙上帳本（複審 P2-7）：估值與結算直接用回測的函式；停損隔日、漲停擋買、漏跑與每次延遲換股都記偏離。"""
    st = t2._build_synthetic_db()
    n1, t7 = "N1_rev_momentum_newhigh_first_fx", s21.FX_TIMING
    ctx0 = sl2.live_context_monthly(st)
    by_ym = {pt["ym"]: pt for pt in ctx0["sched"]}
    days = ctx0["panel"].days
    e = {ym: by_ym[ym]["entry_day"] for ym in ("2025-02", "2025-03", "2025-04", "2025-05")}
    i1 = days.index(e["2025-02"])
    drop_day, sell_day = days[i1 + 5], days[i1 + 6]
    # 1203 在期中某天起永久 −12%（觸發 10% 停損）；1204 在第一個成交日起永久 +10%（成交日收盤漲停）
    st.db.execute("UPDATE market_quotes SET close = close * 0.88 WHERE code = '1203' AND date >= ?", (drop_day,))
    st.db.execute("UPDATE market_quotes SET close = close * 1.10 WHERE code = '1204' AND date >= ?", (e["2025-02"],))
    ctx = sl2.live_context_monthly(st)
    panel = ctx["panel"]
    di = {d: i for i, d in enumerate(panel.days)}
    assert panel.limit_state("1204", di[e["2025-02"]]) == "up" and panel.limit_state("1203", di[drop_day]) == "down"

    spec = s21.route_c_v2_spec([n1, t7], source_report="test", frozen_at="2026-11-29")
    assert spec["hold"] == "1M" and spec["stop_pct"] == {n1: 10.0} and spec["timing_ids"] == [t7]
    assert spec["rules_hash"] == s21.route_c_v2_spec([n1, t7], source_report="other", frozen_at="2026-11-29")["rules_hash"]
    assert spec["rules_hash"] != sp.SPEC["rules_hash"] and spec["spec_id"] != sp.SPEC["spec_id"]
    try:
        s21.route_c_v2_spec(["N1_rev_momentum_newhigh_first"], source_report="x")
    except ValueError:
        pass
    else:
        raise AssertionError("v2 帳本只收 _fx 版的策略 ID")
    assert {f.name for f in sp._default_code_files(spec)} >= {"strategy_lab2.py", "strategy_lab21.py", "strategy_paper.py"}

    targets = {"2025-02": [["1201", 0.1], ["1203", 0.1], ["1204", 0.1]], "2025-03": [["1201", 0.1], ["1202", 0.1]],
               "2025-04": [["1202", 0.2]], "2025-05": [["1205", 0.1]]}
    state = {"ym": "2025-02"}

    def picks(_store, *, strategies):
        _ = strategies
        ym = state["ym"]
        return {"ready": True, "ym": ym, "signal_day": by_ym[ym]["signal_day"], "entry_day": e[ym],
                "revenue_month_used": by_ym[ym]["rev_month"], "universe": 10, "picks": {n1: targets[ym]},
                "timing_hold_00631l": 1, "context": ctx}

    with tempfile.TemporaryDirectory() as td:
        code = Path(td) / "fake_sel.py"
        code.write_text("x = 1\n", encoding="utf-8")

        def step(led, day: str):
            return sp.step_route_c(st, led, today=dt.date.fromisoformat(day), spec=spec, picks_fn=picks, code_files=(code,),
                                   log=QUIET)

        # (1) 在排定成交日建帳：不算偏離；成本算在當期（建帳淨值不先扣），漲停那檔買不到
        led = step(None, e["2025-02"])
        assert led["deviation_log"] == [] and led["cycle"]["late_rebalance"] is False
        assert all(v == sp.NAV_START for v in led["nav"].values())
        assert led["cycle"]["targets"][n1] == {"1201": 0.1, "1203": 0.1, "1204": 0.1} and led["cycle"]["prev_end"][n1] == {}
        mk = led["last_mark"]
        assert mk["exec"][n1]["blocked_buys"] == [["1204", 0.1, "收盤漲停"]]
        assert abs(mk["books"][n1]["ret_pct"] - (-BUY * 0.2)) < 1e-4 and mk["books"][n1]["n"] == 2
        assert mk["books"][t7]["ret_pct"] == 0.0
        # 同一天重跑完全冪等
        snap = json.dumps(led, sort_keys=True)
        assert json.dumps(step(json.loads(snap), e["2025-02"]), sort_keys=True) == snap

        # (2) 每天推進：停損在觸發日收盤還沒賣，隔一個交易日收盤才賣
        for d in days[i1 + 1:i1 + 6]:
            led = step(led, d)
        assert led["last_mark"]["date"] == drop_day
        # 觸發當天收盤：部位還在（照當天收盤估值，已經反映 −12%），還沒有任何賣出
        assert led["last_mark"]["exec"][n1]["mid_period_sales"] == [] and led["last_mark"]["books"][n1]["n"] == 2
        on_trigger = sl2.feasible_period(panel, i1, di[drop_day], {}, {"1201": 0.1, "1203": 0.1, "1204": 0.1}, stop_pct=10.0, final=False)
        assert on_trigger["n_stop"] == 0 and abs(led["last_mark"]["books"][n1]["ret_pct"] - round(on_trigger["net_pct"], 4)) < 1e-9
        led = step(led, sell_day)
        assert led["last_mark"]["exec"][n1]["mid_period_sales"] == [["1203", sell_day, "停損"]]
        assert led["last_mark"]["exec"][n1]["stop_triggered_unsold"] == []
        assert led["deviation_log"] == []

        # (3) 漏跑 3 個交易日：記一筆偏離，同一天重跑不重複
        led = step(led, days[i1 + 10])
        assert [x["kind"] for x in led["deviation_log"]] == ["missed_daily_run"]
        assert "3 個交易日" in led["deviation_log"][0]["detail"]
        led = step(json.loads(json.dumps(led)), days[i1 + 10])
        assert len(led["deviation_log"]) == 1

        # (4) 在排定成交日換月：結算數字 = 回測函式在同一段期間的結果
        i2 = di[e["2025-03"]]
        for d in days[i1 + 11:i2]:
            led = step(led, d)
        state["ym"] = "2025-03"
        led = step(led, e["2025-03"])
        assert len(led["history"]) == 1 and led["cycle"]["q_sig"] == "2025-03" and led["cycle"]["late_rebalance"] is False
        assert [x["kind"] for x in led["deviation_log"]] == ["missed_daily_run"], "準時換股不可記延遲"
        h0 = led["history"][0]["books"]
        tg1 = {c: w for c, w in targets["2025-02"]}
        fr1 = sl2.feasible_period(panel, i1, i2, {}, tg1, stop_pct=10.0)
        assert abs(h0[n1]["net_pct"] - round(fr1["net_pct"], 4)) < 1e-9 and abs(h0[n1]["cost_pct"] - round(fr1["cost_pct"], 5)) < 1e-9
        assert set(fr1["end_weights"]) == {"1201"} and set(led["cycle"]["prev_end"][n1]) == {"1201"}   # 1203 停損賣掉、1204 沒買到
        assert h0[n1]["exec"]["mid_period_sales"] == [["1203", sell_day, "停損"]]
        assert abs(led["nav"][n1] - round(sp.NAV_START * (1.0 + h0[n1]["net_pct"] / 100.0), 2)) < 0.011
        tm = sl2.timing_series(panel, ctx["sched"], feasible=True)
        r_t = sl2.timing_window_pct(tm, i1, i2, enter_flat_at=i1)
        r_t0 = sl2.timing_window_pct(tm, i1, i2)
        assert abs(h0[t7]["net_pct"] - round(r_t, 4)) < 1e-9
        # 建帳時由空手進場：比「本來就持有」少一次單邊成本（約 0.25%，依第一天的報酬略有出入）
        assert tm["pos_by_day"][i1 + 1] == 1 and 0.24 < (1.0 - (1.0 + r_t / 100.0) / (1.0 + r_t0 / 100.0)) * 100.0 < 0.26

        # (5) 比排定成交日晚 2 個交易日才換股：記延遲換股（也記漏跑）；之後每晚一次都再記一次
        i3 = di[e["2025-04"]]
        for d in days[i2 + 1:i3]:
            led = step(led, d)
        state["ym"] = "2025-04"
        led = step(led, days[i3 + 2])
        kinds = [x["kind"] for x in led["deviation_log"]]
        assert kinds.count("late_rebalance") == 1 and kinds.count("missed_daily_run") == 2, kinds
        assert led["cycle"]["late_rebalance"] is True and led["cycle"]["entry_date"] == days[i3 + 2]
        i4 = di[e["2025-05"]]
        for d in days[i3 + 3:i4 + 1]:
            led = step(led, d)                                    # 2025-05 的成交日當天，選股還停在 2025-04（還沒換）
        state["ym"] = "2025-05"
        led = step(led, days[i4 + 1])                            # 晚 1 天才換
        kinds = [x["kind"] for x in led["deviation_log"]]
        assert kinds.count("late_rebalance") == 2 and kinds.count("missed_daily_run") == 2, kinds
        assert len(led["history"]) == 3

        # (6) 三期的結算與回測的月頻模擬（同一組成交日、同一組目標權重）逐期相同
        sim = sl2.simulate_monthly_feasible(
            panel, [{"ei": i1}, {"ei": i2}, {"ei": i3 + 2}, {"ei": i4 + 1}],
            [[(c, w) for c, w in targets[ym]] for ym in ("2025-02", "2025-03", "2025-04")], stop_pct=10.0)
        for k in range(3):
            assert abs(led["history"][k]["books"][n1]["net_pct"] - sim["net"][k]) < 1e-3, (k, led["history"][k]["books"][n1], sim["net"][k])
        # 正 2 擇時跨期連續：三期複利 = 整段一次算（只有建帳那一次進場成本）
        g = 1.0
        for k in range(3):
            g *= 1.0 + led["history"][k]["books"][t7]["net_pct"] / 100.0
        whole = sl2.timing_window_pct(tm, i1, i4 + 1, enter_flat_at=i1)
        assert abs((g - 1.0) * 100.0 - whole) < 0.01

        # (7) 程式檔被改：記偏離；偏離日誌雜湊鏈完整；摘要與文字合規
        code.write_text("x = 2\n", encoding="utf-8")
        led = step(led, days[i4 + 2])
        assert [x["kind"] for x in led["deviation_log"]].count("code_hash_changed") == 1
        assert sp.verify_deviation_log(led)["ok"] is True
        smry = sp.summarize_route_c(led)
        assert smry and smry["hold"] == "1M" and smry["settled_cycles"] == 3 and smry["deviations"]["chain_ok"] is True
        assert smry["books"][n1]["min_trl_vs_0050"]["period_unit"] == "月"
        assert "成交可行性口徑" in smry["books"][n1]["name"] and "0050 還原收盤對自身 200 日線" in smry["books"][t7]["name"]
        t2._assert_clean_all([smry, led["deviation_log"], led["last_mark"], led["events"], led["history"]], "月頻紙上帳本")
        json.dumps(led)  # 帳本可以序列化（面板等物件沒有混進去）
    print("[PASS] 6. 月頻紙上帳本：建帳不先扣成本、漲停擋買、停損隔日、漏跑與每次延遲換股記偏離、結算與回測逐期相同")


def test_7_source_text_compliance() -> None:
    """新增與修改的程式檔原始碼（含註解與說明文字）不可有買賣推介禁語與 LaTeX 記號。"""
    for name in ("strategy_lab21.py", "strategy_lab2.py", "strategy_paper.py"):
        src = (HERE / "holdings" / name).read_text(encoding="utf-8")
        for w in (*BANNED_PHRASES, *SYCOPHANCY_PHRASES):
            assert w not in src, f"{name} 含禁語：{w}"
        for tok in ("$$", "\\frac", "\\times", "\\sigma", "\\alpha"):
            assert tok not in src, f"{name} 含 LaTeX 記號：{tok}"
    # 正 2 擇時的說明統一寫「0050 還原收盤對自身 200 日線」（複審 P2-11）
    for meta in (sl2.MONTHLY_META[sl2.TIMING_ID], s21.META_FX[s21.FX_TIMING]):
        assert "0050 還原收盤" in meta["name"] and "自身 200" in meta["name"], meta["name"]
        assert "0050 還原收盤" in meta["desc"], meta["desc"]
    print("[PASS] 7. 原始碼文字無禁語、無 LaTeX；正 2 擇時說明寫明是 0050 還原收盤對自身 200 日線")


def main() -> int:
    test_1_limit_state()
    test_2_feasible_period()
    test_3_bench_fallback_and_timing()
    test_4_prereg_and_end_to_end()
    test_5_engine_equivalence_and_etf()
    test_6_paper_ledger_monthly()
    test_7_source_text_compliance()
    print("\nALL 7 STRATEGY LAB ROUND 2.1 TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
