"""strategy_lab3（策略實證第 3 輪）離線測試：
1. 保證金追繳：跌破維持保證金隔一個交易日賣選股補回原始保證金、選股不夠就砍期貨、淨值歸零；沒有追繳時與手算相同
2. 成本：建倉與每月再平衡的期貨轉倉與選股調整成本、對照構造的成本；選股每日路徑的期末值 = 第 2.1 輪的當期淨報酬
3. 合成正 2 公式（含週末的日曆天數）、追蹤差異、無風險利率資料檔
4. Newey-West 與 Holm
5. 保留期資料規則：還原係數缺漏的單日跳價改成 0、不動原面板
6. 事前登記只寫一次：同內容不重複記、內容不同就拒絕；沒登記或登記後改過就拒絕執行
7. 資料閘門：覆蓋不足就拒跑並列出缺什麼；--holdout 結束碼非 0；2014 年以後的流程不准算到保留期
8. 端到端（合成資料）：A＋B 的報告與試驗帳本、保留期執行器（測試用覆寫參數，標成非正式）、判定規則、文字合規

完全離線（:memory: SQLite 與暫存目錄），絕不連外、絕不寫入 private/。
執行：python -X utf8 test_strategy_lab3.py
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import test_strategy_lab2 as t2
import test_strategy_lab21 as t21
from holdings import strategy_lab2 as sl2
from holdings import strategy_lab3 as s3
from holdings import trial_ledger as tl_mod

QUIET = lambda *_a: None
SPEC = s3.overlay_spec()
FC = SPEC["fut_one_way_cost_pct"] / 100.0
SELL = SPEC["stock_sell_cost_pct"] / 100.0
BUY = SPEC["stock_buy_cost_pct"] / 100.0
IM, MM = SPEC["im_pct"] / 100.0, SPEC["mm_pct"] / 100.0
W, K = SPEC["sleeve_w"], SPEC["fut_notional"]


def _close(a: float, b: float, tol: float = 1e-10) -> bool:
    return abs(a - b) <= tol


def test_1_margin_call() -> None:
    """追繳邏輯：隔一個交易日賣選股補回原始保證金；選股不夠砍期貨；淨值歸零；沒有追繳時與手算相同。"""
    assert _close(W + K, 2.0) and MM < IM and _close(MM / IM, 1.035 / 1.35, 2e-3)
    # (1) 期貨一天跌 12%：當天收盤現金跌破維持保證金 → 記一次追繳；隔天收盤賣選股補回原始保證金
    r = s3.overlay_period([1.0, 1.0, 1.0, 1.0], [100.0, 88.0, 88.0, 88.0], [0.0] * 4, SPEC, None)
    e0 = 1.0 - FC * K
    c1 = (1.0 - W) * e0 - K * e0 * 0.12
    f1 = K * e0 * 0.88
    assert c1 < MM * f1, "這個例子應該觸發追繳"
    need = IM * f1 - c1
    sold = need / (1.0 - SELL)
    assert r["calls"] == [1] and r["forced_cuts"] == 0 and not r["bust"], r
    assert _close(r["margin_sold"], sold) and _close(r["margin_sale_cost"], sold * SELL)
    # 追繳當天淨值還沒有賣出成本；隔天賣出後少掉賣出成本，之後不再追繳
    assert _close(r["equity"][1], W * e0 + c1) and _close(r["equity"][2], W * e0 + c1 - sold * SELL)
    assert _close(r["equity"][3], r["equity"][2]) and _close(r["net_pct"], (r["equity"][3] - 1.0) * 100.0)
    # 期末的選股與期貨比重（下一期再平衡用）
    assert _close(r["end"]["s_frac"], (W * e0 - sold) / r["equity"][3]) and _close(r["end"]["f_frac"], f1 / r["equity"][3])
    # (2) 跌幅不到門檻：不追繳。維持保證金正好等於現金不算跌破（嚴格小於才追繳）
    x_edge = ((1.0 - W) - MM * K) / (K * (1.0 - MM))     # 現金 = 維持保證金 x 名目本金 的跌幅
    r_ok = s3.overlay_period([1.0, 1.0], [100.0, 100.0 * (1.0 - x_edge + 1e-6)], [0.0, 0.0], SPEC, None)
    r_hit = s3.overlay_period([1.0, 1.0], [100.0, 100.0 * (1.0 - x_edge - 1e-6)], [0.0, 0.0], SPEC, None)
    assert r_ok["calls"] == [] and r_hit["calls"] == [1], (x_edge, r_ok["calls"], r_hit["calls"])
    assert 0.09 < x_edge < 0.10, x_edge              # 期貨單日約跌 9.7% 就會跌破維持保證金
    # (3) 期末最後一天才被追繳：只記次數，不在這一期賣（由下一期再平衡處理）
    assert r_hit["margin_sold"] == 0.0 and r_hit["end"]["s_frac"] > W
    # (4) 選股賣光還不夠：砍期貨，砍完之後現金 = 新名目本金 x 原始保證金
    r2 = s3.overlay_period([1.0, 0.01, 0.01, 0.01], [100.0, 88.0, 88.0, 88.0], [0.0] * 4, SPEC, None)
    assert r2["calls"] == [1] and r2["forced_cuts"] == 1 and not r2["bust"], r2
    s_all = W * e0 * 0.01
    c_after_sale = c1 + s_all * (1.0 - SELL)
    f_new = (c_after_sale - FC * f1) / (IM - FC)
    assert _close(r2["margin_sold"], s_all) and _close(r2["equity"][2], c_after_sale - FC * (f1 - f_new))
    assert _close(r2["end"]["f_frac"] * r2["equity"][3], f_new) and _close(r2["equity"][3], IM * f_new)
    # (5) 淨值歸零
    r3 = s3.overlay_period([1.0, 0.0, 0.0], [100.0, 78.0, 78.0], [0.0] * 3, SPEC, None)
    assert r3["bust"] and _close(r3["net_pct"], -100.0) and r3["end"] is None
    # (6) 沒有追繳時與手算相同：選股 +1%、0050 +2%、當天利率 0.01%
    r4 = s3.overlay_period([1.0, 1.01], [100.0, 102.0], [0.0, 0.0001], SPEC, None)
    want = e0 * (W * 1.01 + (1.0 - W) + K * (0.02 - 0.0001))
    assert r4["calls"] == [] and _close(r4["equity"][1], want), (r4["equity"], want)
    # 利率越高，期貨多單的報酬越低
    r5 = s3.overlay_period([1.0, 1.01], [100.0, 102.0], [0.0, 0.0005], SPEC, None)
    assert r5["net_pct"] < r4["net_pct"]
    print("[PASS] 1. 追繳：隔日賣選股補回原始保證金、不夠就砍期貨、歸零、門檻等號與手算一致")


def test_2_costs_and_paths() -> None:
    """成本模型與選股每日路徑。"""
    # (1) 建倉只有期貨單邊；再平衡 = 選股調整金額 x 買或賣成本 + 期貨平舊倉與建新倉
    flat = ([1.0, 1.0], [100.0, 100.0], [0.0, 0.0])
    assert _close(s3.overlay_period(*flat, SPEC, None)["rebalance_cost"], FC * K)
    up = s3.overlay_period(*flat, SPEC, {"s_frac": 0.7, "f_frac": 1.3})
    assert _close(up["rebalance_cost"], BUY * (W - 0.7) + FC * (1.3 + K)) and _close(up["net_pct"], -up["rebalance_cost"] * 100.0)
    dn = s3.overlay_period(*flat, SPEC, {"s_frac": 0.9, "f_frac": 1.1})
    assert _close(dn["rebalance_cost"], SELL * (0.9 - W) + FC * (1.1 + K))
    assert s3.FUT_ONE_WAY_COST_PCT == 0.02 and s3.CASH_INTEREST_SHARE == 0.0
    # (2) 對照構造：建倉扣正 2 那一邊的 ETF 單邊成本；之後把漂移的比重調回來
    mix = s3.simulate_mix([10.0, 0.0, None, 5.0], [20.0, 0.0, 3.0, None], i0=0, i1=3)
    etf = sl2.ETF_ONE_WAY_COST_PCT
    assert _close(mix[0], 15.0 - etf * 0.5, 1e-4), mix
    d = 0.5 - 0.55 / 1.15
    assert _close(mix[1], -(sl2.BUY_COST_PCT * d + etf * d), 1e-4) and mix[2] is None and mix[3] is None, mix
    # (3) 選股每日路徑：期末值 = 1 + 當期扣費淨報酬；與第 2.1 輪的月頻模擬逐期相同（含停損隔日成交）
    days = t21._weekdays("2024-03-01", 60)
    px_a = [50.0 + 0.2 * i for i in range(60)]
    px_b = [40.0 if i < 25 else 34.0 for i in range(60)]          # 第 25 天起跌 15%：觸發 10% 停損
    px_c = [30.0 * (1.0 + 0.01 * math.sin(i / 3.0)) for i in range(60)]
    panel = t21._panel(days, {"2001": px_a, "2002": px_b, "2003": px_c, "0050": [100.0 + i for i in range(60)],
                              "00631L": [20.0 + 0.5 * i for i in range(60)]})
    sched = [{"ei": 5, "ym": "2024-03"}, {"ei": 22, "ym": "2024-04"}, {"ei": 41, "ym": "2024-05"}, {"ei": 58, "ym": "2024-06"}]
    weights = [[("2001", 0.5), ("2002", 0.5)], [("2002", 0.4), ("2003", 0.6)], [("2001", 1.0)]]
    for stop in (None, 10.0):
        mine = s3.stock_sleeve(panel, sched, weights, stop_pct=stop, i0=0, i1=2)
        ref = sl2.simulate_monthly_feasible(panel, sched, weights, stop_pct=stop)
        for i in range(3):
            assert mine["net"][i] == ref["net"][i], (stop, i, mine["net"][i], ref["net"][i])
            path = mine["paths"][i]
            assert len(path) == sched[i + 1]["ei"] - sched[i]["ei"] + 1 and path[0] == 1.0
            assert _close(path[-1], 1.0 + mine["net"][i] / 100.0, 1e-6), (stop, i)
        if stop:
            assert ref["stop_exits"] >= 1, "這組資料應該有停損"
    # 起算點以前沒有部位
    late = s3.stock_sleeve(panel, sched, weights, stop_pct=None, i0=1, i1=2)
    assert late["net"][0] is None and late["paths"][0] is None and late["net"][1] is not None
    # (4) 0050 自己當選股部位：路徑就是還原收盤的比值
    bs = s3.bench_sleeve(panel, sched, i0=0, i1=2)
    assert _close(bs["paths"][0][-1], (100.0 + 22) / (100.0 + 5)) and _close(bs["net"][0], ((122.0 / 105.0) - 1.0) * 100.0, 1e-4)
    print("[PASS] 2. 成本模型（期貨轉倉、選股調整、對照構造）與選股每日路徑（期末值與第 2.1 輪逐期相同）")


def test_3_synthetic_lev2_and_rf() -> None:
    """合成正 2 公式、追蹤差異、利率資料檔。"""
    days = ["2024-01-02", "2024-01-03", "2024-01-08"]              # 週二、週三、下週一（隔 5 個日曆天）
    panel = t21._panel(days, {"0050": [100.0, 101.0, 99.99]})
    rf = s3.RiskFree.constant(3.65)                                  # 每個日曆天 0.01%
    di, lv = s3.synthetic_lev2(panel, rf)
    fee = s3.SYN_FEE_PCT / 100.0 / 365.0
    r1 = 2.0 * 0.01 - 0.0001 - fee
    r2 = 2.0 * (99.99 / 101.0 - 1.0) - 0.0005 - 5.0 * fee
    assert list(di) == [0, 1, 2] and lv[0] == 1.0 and _close(lv[1], 1.0 + r1) and _close(lv[2], (1.0 + r1) * (1.0 + r2))
    assert s3.SYN_LEVERAGE == 2.0 and s3.SYN_FEE_PCT == 1.04
    # 利率 0、費用 0 時就是單純的 2 倍日報酬
    _d, lv0 = s3.synthetic_lev2(panel, s3.RiskFree.constant(0.0), fee_pct=0.0)
    assert _close(lv0[2], 1.02 * (1.0 + 2.0 * (99.99 / 101.0 - 1.0)))
    # 追蹤差異：實際 = 合成時差距為 0、相關係數 1
    wd = t21._weekdays("2020-01-01", 90)
    b = [100.0 * math.exp(0.0006 * i + 0.02 * math.sin(i / 4.0)) for i in range(90)]
    p0 = t21._panel(wd, {"0050": b})
    _di, syn = s3.synthetic_lev2(p0, rf)
    p1 = t21._panel(wd, {"0050": b, "00631L": [7.0 * v for v in syn]})
    tr = s3.tracking_report(p1, rf)
    assert tr["ready"] and abs(tr["ann_diff_pct"]) < 1e-6 and tr["daily_corr"] > 0.9999 and tr["tracking_error_ann_pct"] < 1e-6, tr
    tr2 = s3.tracking_report(p1, s3.RiskFree.constant(0.0))
    assert tr2["ann_diff_pct"] > 0, "利率假設比較低時，合成值比較高"
    # 換成合成正 2 的面板：原面板不動
    p2 = s3.panel_with_synthetic_lev2(p1, rf)
    assert list(p1.adj["00631L"]) == [7.0 * v for v in syn] and _close(p2.adj["00631L"][5], syn[5])
    # 利率資料檔：央行月資料、範圍以外沿用最近一筆、雜湊鎖在登記裡
    cbc = s3.RiskFree.load()
    assert cbc.months[0] == "2003-01" and cbc.months[-1] >= "2026-09"
    assert cbc.annual_pct("2014-04-15") == 0.88 and cbc.annual_pct("2009-06-01") == 0.35
    assert cbc.annual_pct("2001-01-01") == cbc.table["2003-01"] and cbc.annual_pct("2031-05-05") == cbc.table[cbc.months[-1]]
    assert _close(cbc.daily_frac("2014-04-11", "2014-04-14"), 0.0088 * 3 / 365.0)
    assert "rf_tw_1m_deposit.csv" in s3.CODE_FILES and "cbc.gov.tw" in s3.RF_SOURCE
    # 12-06 審查回歸：正 2 缺一天造成跨日配對，不得計入單日樣本（62 天缺 1 天 → 僅 59 組真正相鄰單日，未滿 60 天拒報）
    days_62 = t21._weekdays("2026-01-01", 62)
    b62 = [100.0 * (1.0 + 0.002 * i + 0.001 * (i % 2)) for i in range(62)]
    a62 = [None if i == 20 else 100.0 * (1.0 + 0.004 * i + 0.001 * (i % 2)) for i in range(62)]
    tr_gap = s3.tracking_report(t21._panel(days_62, {"0050": b62, "00631L": a62}), s3.RiskFree.constant(0.0))
    assert tr_gap["ready"] is False and tr_gap["n_days"] == 59 and tr_gap["skipped_gap_pairs"] == 1, tr_gap
    # 12-07 R3 回歸：130 天缺 1 天時，日頻統計排除跨日缺口（n_days=127, skipped=1），但年度表 by_year 須與全期報酬口徑一致
    days_130 = t21._weekdays("2026-01-02", 130)
    b130 = [100.0 * (1.001 ** i) for i in range(130)]
    a130 = [None if i == 40 else (100.0 * (1.002 ** i) * (1.03 if i > 40 else 1.0)) for i in range(130)]
    tr_130 = s3.tracking_report(t21._panel(days_130, {"0050": b130, "00631L": a130}), s3.RiskFree.constant(0.0))
    full_ret_pct = round((a130[-1] / a130[0] - 1.0) * 100.0, 1)  # type: ignore[operator]
    assert tr_130["ready"] is True and tr_130["n_days"] == 127 and tr_130["skipped_gap_pairs"] == 1, tr_130
    assert abs(tr_130["by_year"][0]["actual_pct"] - full_ret_pct) <= 0.1, (tr_130["by_year"], full_ret_pct)
    print("[PASS] 3. 合成正 2 公式（含日曆天數）、追蹤差異（嚴格排除跨日缺口）、無風險利率資料檔")


def test_4_newey_west_and_holm() -> None:
    xs = [0.5, -0.2, 0.9, 0.1, -0.4, 0.7, 0.3, -0.1, 0.6, 0.2, -0.3, 0.8]
    n = len(xs)
    m = sum(xs) / n
    var_pop = sum((x - m) ** 2 for x in xs) / n
    nw0 = s3.newey_west_t(xs, lag=0)
    assert abs(nw0["t"] - m / math.sqrt(var_pop / n)) < 1e-3 and nw0["lag"] == 0
    assert s3.nw_lag(151) == 4 and s3.nw_lag(109) == 4 and s3.nw_lag(51) == 3 and s3.nw_lag(36) == 3
    # 正自相關的序列：Newey-West 的 t 值比不校正的小
    trend = [1.0] * 10 + [-0.6] * 10 + [1.2] * 10 + [-0.5] * 10
    assert s3.newey_west_t(trend)["t"] < s3.newey_west_t(trend, lag=0)["t"]
    assert s3.newey_west_t([0.1, 0.2])["t"] is None
    neg = s3.newey_west_t([-x for x in xs])
    assert neg["t"] < 0 and neg["p_one_sided"] > 0.5
    # Holm：整族固定 7 個名額，沒進檢定的也佔名額；校正後 p 不遞減、上限 1
    adj = s3.holm_adjust({"a": 0.004, "b": 0.02, "c": 0.5}, m_total=7)
    assert _close(adj["a"], 0.028) and _close(adj["b"], 0.12) and adj["c"] == 1.0, adj
    adj2 = s3.holm_adjust({"a": 0.01, "b": 0.0101}, m_total=7)
    assert _close(adj2["a"], 0.07) and adj2["b"] >= adj2["a"]
    assert s3.HOLM_M == 7 and s3.holm_adjust({}, m_total=7) == {}
    print("[PASS] 4. Newey-West 單尾檢定與 Holm 校正（整族固定 7 個名額）")


def test_5_neutralize_jumps() -> None:
    days = t21._weekdays("2013-01-01", 12)
    jump = [10.0] * 7 + [15.0] * 5                 # 第 7 筆 +50%
    early = [10.0, 10.0, 15.0] + [15.0] * 9       # 第 2 筆 +50%（最前面 5 筆不檢查）
    small = [10.0] * 7 + [10.8] * 5               # +8%：沒超過 9%
    drop = [20.0] * 8 + [14.0, 14.7, 14.7, 14.7]  # 第 8 筆 −30%，之後 +5%
    panel = t21._panel(days, {"2001": jump, "2002": early, "2003": small, "2004": drop, "0050": jump, "00631L": jump})
    p2, ev = s3.neutralize_jumps(panel, before_day="2014-04-01")
    assert [(e["code"], e["day"]) for e in ev] == [("2001", days[7]), ("2004", days[8])], ev
    assert all(_close(p2.adj["2001"][t], 15.0) for t in range(12)), list(p2.adj["2001"])
    a4 = p2.adj["2004"]
    assert _close(a4[8] / a4[7], 1.0) and _close(a4[9] / a4[8], 1.05) and _close(a4[11], 14.7)
    assert list(p2.adj["2002"]) == early and list(p2.adj["2003"]) == small and list(p2.adj["0050"]) == jump
    assert list(panel.adj["2001"]) == jump and list(panel.close["2001"]) == jump, "原面板不能被改到"
    assert list(p2.close["2001"]) == jump, "未還原收盤不動（價格門檻與成交金額照原值）"
    assert all(e["span"] == 1 for e in ev)
    # 隔了幾個交易日沒有成交：上漲一樣照 9% 擋；下跌的門檻每多隔一天多放寬一個跌停（寧可少算選股的報酬）
    N = None                                                           # 第 6、7、10 個交易日沒有成交
    up_gap = [10.0] * 6 + [N, N, 11.2, 11.2, N, 11.2]                  # 隔 3 個交易日 +12%：改成 0
    dn_keep = [10.0] * 6 + [N, N, 8.0, 8.0, N, 8.0]                    # 隔 3 個交易日 −20%：門檻 −21.3%，留著
    dn_zero = [10.0] * 6 + [N, N, 7.8, 7.8, N, 6.5]                    # 隔 3 個交易日 −22% 與隔 2 個交易日 −16.7%（門檻 −15.4%）：都改成 0
    dn_keep2 = [10.0] * 6 + [N, N, 10.0, 10.0, N, 8.6]                 # 隔 2 個交易日 −14%：留著
    gp = t21._panel(days, {"0050": jump, "3001": up_gap, "3002": dn_keep, "3003": dn_zero, "3004": dn_keep2})
    g2, gev = s3.neutralize_jumps(gp, before_day="2014-04-01")
    assert [(e["code"], e["day"], e["span"]) for e in gev] == [("3001", days[8], 3), ("3003", days[8], 3), ("3003", days[11], 2)], gev
    assert list(g2.adj["3002"]) == [v for v in dn_keep if v is not None] and list(g2.adj["3004"]) == [v for v in dn_keep2 if v is not None]
    assert _close(g2.adj["3001"][5], 11.2) and _close(g2.adj["3003"][0], 6.5)
    # 分界日以後的不處理
    _p3, ev3 = s3.neutralize_jumps(panel, before_day=days[7])
    assert ev3 == []
    # 處理後當天不再被當成漲停
    assert panel.limit_state("2001", 7) == "up" and p2.limit_state("2001", 7) == "ok"
    print("[PASS] 5. 保留期資料規則：還原係數缺漏的單日跳價改成 0，原面板不動")


def _lf_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def test_6_prereg_write_once() -> None:
    """保留期事前登記只寫一次。"""
    with tempfile.TemporaryDirectory() as td:
        ledger = Path(td) / "trial_ledger.jsonl"
        pdir = Path(td) / "research"
        st0 = s3.holdout_registration_state(ledger, prereg_dir=pdir)
        assert st0["registered"] is False and st0["matches_current_code"] is False
        reg = s3.register_holdout(trial_ledger=ledger, data_fingerprint="fp", data_state={"market_quotes_first": "2011-10-27"},
                                  prereg_dir=pdir, now=dt.datetime(2026, 11, 29, 4, 0, 0))
        n_items = len(s3.ledger_items_holdout())
        assert reg["registered"] and not reg["already"] and reg["trials_added"] == n_items == 19 and reg["criteria_added"] == 1, reg
        f = Path(reg["prereg_file"])
        doc = json.loads(f.read_text(encoding="utf-8"))
        assert doc["prereg_hash"] == reg["prereg_hash"] and doc["data_state_at_registration"]["market_quotes_first"] == "2011-10-27"
        assert set(doc["code_files"]) == set(s3.CODE_FILES)
        for name, h in doc["code_files"].items():
            assert h == _lf_sha(HERE / "holdings" / name), name
        assert doc["plan"]["M10m_tw_revenue_high_monthly_fx"]["status"] == "untestable"
        assert doc["plan"]["N5_rev_pool_four_factor_fx"]["status"] == "degraded"
        assert doc["plan"]["N4_near_52w_high_fx"]["start"] == "2005-03" and doc["plan"]["N2_price_newhigh_rev_confirm_fx"]["start"] == "2010-01"
        assert doc["criteria"]["h2_newey_west_holm"] and doc["gate"] == s3.GATE_SPEC and doc["known_before_registration"]
        assert doc["overlay"] == s3.overlay_spec() and doc["post_window"] == ["2014-04", "2026-10"]
        # 雜湊由內容決定：拿掉雜湊欄與登記當下的附註後重算要相同
        body = {k: v for k, v in doc.items() if k not in ("prereg_hash", "registered_at", "data_fingerprint",
                                                          "data_state_at_registration", "disclaimer")}
        assert hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                                         default=str).encode("utf-8")).hexdigest() == doc["prereg_hash"]
        n_lines = len(ledger.read_text(encoding="utf-8").splitlines())
        mtime = f.stat().st_mtime_ns
        # 同樣內容再登記：不重複記、不覆寫登記檔
        reg2 = s3.register_holdout(trial_ledger=ledger, data_fingerprint="fp2", prereg_dir=pdir)
        assert reg2["registered"] and reg2["already"] and reg2["trials_added"] == 0 and reg2["criteria_added"] == 0
        assert len(ledger.read_text(encoding="utf-8").splitlines()) == n_lines and f.stat().st_mtime_ns == mtime
        st1 = s3.holdout_registration_state(ledger, prereg_dir=pdir)
        assert st1["registered"] and st1["matches_current_code"] and st1["runs"] == 0 and st1["prereg_file"] == str(f)
        # 規格改了（雜湊不同）：拒絕重新登記，帳本與登記檔都不動；執行也被擋
        old = s3.MIX_SLEEVE_W
        s3.MIX_SLEEVE_W = 0.6
        try:
            reg3 = s3.register_holdout(trial_ledger=ledger, data_fingerprint="fp3", prereg_dir=pdir)
            assert reg3["registered"] is False and "只寫一次" in reg3["error"], reg3
            assert len(ledger.read_text(encoding="utf-8").splitlines()) == n_lines
            assert sorted(p.name for p in pdir.iterdir()) == [f.name]
            st2 = s3.holdout_registration_state(ledger, prereg_dir=pdir)
            assert st2["registered"] and not st2["matches_current_code"]
            res = s3.run_holdout(t2._build_synthetic_db(), trial_ledger=ledger, prereg_dir=pdir, log=QUIET)
            assert res["ready"] is False and res["stage"] == "registration", res
        finally:
            s3.MIX_SLEEVE_W = old
        assert tl_mod.summarize_trials(path=ledger)["chain_ok"] is True
        # 12-06 審查回歸：帳本含壞 JSON 或偽造雜湊鏈時，holdout_registration_state 與 register_holdout 一律拒絕
        bad_ledger = Path(td) / "bad_ledger.jsonl"
        doc_now = s3.holdout_prereg_document()
        forged_entry = {
            "kind": sl2.PREREG_KIND,
            "strategy_id": s3._prereg_sid(),
            "param_hash": tl_mod.params_hash({"prereg_hash": doc_now["prereg_hash"]}),
            "prev_hash": "broken",
            "hash": "broken",
        }
        bad_ledger.write_text(json.dumps(forged_entry) + "\n{bad_json\n", encoding="utf-8")
        st_bad = s3.holdout_registration_state(bad_ledger, prereg_dir=pdir)
        assert st_bad["chain_ok"] is False and st_bad["matches_current_code"] is False and st_bad["ledger_errors"], st_bad
        reg_bad = s3.register_holdout(trial_ledger=bad_ledger, data_fingerprint="fp", prereg_dir=pdir)
        assert reg_bad["registered"] is False and reg_bad["chain_ok"] is False, reg_bad
    print("[PASS] 6. 事前登記只寫一次（同內容不重複、內容不同拒絕、斷鏈壞檔拒絕、雜湊不符拒絕執行）")


RELAXED_GATE = {
    "quotes_from_max": "2016-12-31", "window_first_month": "2016-02", "window_last_month": "2021-12",
    "full_years": [2017, 2021], "min_trading_days_per_year": 235, "max_gap_calendar_days": 16,
    "min_sii_codes_per_month": 5, "otc_first_month": "2099-01", "min_otc_codes_per_month": 0, "bench_coverage_min": 0.99,
    "sii_ex_years": [2017, 2021], "min_sii_ex_per_year": 5, "otc_ex_years": [2099, 2098], "min_otc_ex_per_year": 0,
    "bench_ex_years": [2099, 2098], "revenue_from_max": "2016-01", "revenue_to": "2021-11",
    "min_revenue_codes_per_month": 5, "revenue_yoy_share_min": 0.8, "min_delisted_codes": 0,
    "max_neutralized_jumps_per_year": 150,
}


def test_7_gate_refuses() -> None:
    """資料閘門：覆蓋不足就拒跑並列出缺什麼；CLI 結束碼非 0；2014 年以後的流程不准算到保留期。"""
    st = t2._build_synthetic_db()                      # 2016～2025 的合成資料：保留期（2004～2014）完全沒有
    gate = s3.data_gate(st, deep=False)
    failed = {c["id"] for c in gate["checks"] if not c["ok"]}
    assert gate["ok"] is False and {"g1_quotes_first_day", "g2_trading_days_per_year", "g4_sii_codes_per_month",
                                    "g5_otc_codes_per_month", "g7_sii_exright", "g8_otc_exright", "g9_bench_exright",
                                    "g10_revenue_months", "g12_delisted_included"} <= failed, failed
    assert all(c["need"] for c in gate["checks"] if not c["ok"]) and len(gate["missing"]) == len(failed)
    assert any("2004-02-27" in x for x in gate["missing"]) and any("月營收" in x for x in gate["missing"])
    # 放寬到合成資料的範圍就會過；deep=True 沒有傳跳價清單不算過
    ok = s3.data_gate(st, spec=RELAXED_GATE, deep=False)
    assert ok["ok"], ok["missing"]
    assert s3.data_gate(st, spec=RELAXED_GATE, deep=True)["ok"] is False
    assert s3.data_gate(st, spec=RELAXED_GATE, deep=True, jumps=[])["ok"] is True
    many = [{"code": "2001", "day": f"2012-01-{1 + i % 28:02d}", "ret_pct": 50.0} for i in range(151)]
    g13 = s3.data_gate(st, spec=RELAXED_GATE, deep=True, jumps=many)
    assert g13["ok"] is False and any("g13" in x for x in g13["missing"]) and not any("g14" in x for x in g13["missing"])
    # 同一天有 10 檔以上、與前一筆相鄰的跳價：代表前面缺了一個交易日（例如週六補行交易日），拒跑並列出日期
    same = [{"code": f"{2001 + i}", "day": "2012-02-06", "ret_pct": 14.0, "span": 1} for i in range(10)]
    g14 = s3.data_gate(st, spec=RELAXED_GATE, deep=True, jumps=same)
    assert g14["ok"] is False and any("g14_no_missing_trading_day" in x and "2012-02-06（10 檔）" in x for x in g14["missing"]), g14["missing"]
    assert s3.data_gate(st, spec=RELAXED_GATE, deep=True, jumps=same[:9])["ok"] is True
    assert s3.data_gate(st, spec=RELAXED_GATE, deep=True, jumps=[{**e, "span": 2} for e in same])["ok"] is True
    assert s3.GATE_SPEC["max_same_day_jumps"] == s3.JUMP_CLUSTER_MIN - 1 == 9
    # 缺一段上市行情：要抓得到
    st.db.execute("DELETE FROM market_quotes WHERE date >= '2019-03-01' AND date <= '2019-05-31' AND code != '0050'")
    st.db.commit()
    part = s3.data_gate(st, spec=RELAXED_GATE, deep=False)
    assert not part["ok"] and any("g4_sii_codes_per_month" in x and "2019-03" in x for x in part["missing"]), part["missing"]

    with tempfile.TemporaryDirectory() as td:
        ledger = Path(td) / "trial_ledger.jsonl"
        pdir = Path(td) / "research"
        st = t2._build_synthetic_db()
        # 登記過、但資料閘門沒過：不計算，回報 gate
        s3.register_holdout(trial_ledger=ledger, data_fingerprint="fp", prereg_dir=pdir)
        res = s3.run_holdout(st, trial_ledger=ledger, prereg_dir=pdir, log=QUIET)
        assert res["ready"] is False and res["stage"] == "gate" and "還缺" in res["error"] and "g1_quotes_first_day" in res["error"], res
        assert s3.holdout_run_entries(ledger) == [], "沒有計算就不能記執行紀錄"
        # CLI：沒登記結束碼 3、登記過但閘門沒過結束碼 2；--gate 沒過也是 2（全程用暫存帳本與合成資料庫）
        old_store, old_env = s3.Store, os.environ.get("UANALYZE_TRIAL_LEDGER")
        s3.Store = lambda *a, **k: st  # type: ignore[assignment,misc]
        try:
            os.environ["UANALYZE_TRIAL_LEDGER"] = str(Path(td) / "empty_ledger.jsonl")
            assert s3.main(["--holdout"]) == 3
            os.environ["UANALYZE_TRIAL_LEDGER"] = str(ledger)
            assert s3.main(["--holdout"]) == 2
            assert s3.main(["--gate"]) == 2
        finally:
            s3.Store = old_store  # type: ignore[misc]
            if old_env is None:
                os.environ.pop("UANALYZE_TRIAL_LEDGER", None)
            else:
                os.environ["UANALYZE_TRIAL_LEDGER"] = old_env
        assert not (pdir / f"strategy_lab_{s3.HOLDOUT_ROUND_ID}_run1.md").exists()
    # 2014 年以後的流程（holdout=False）不准把起算月份設在保留期
    try:
        s3.build_core(st, starts={s3.FX_ORDER[4]: "2013-12"}, end_label="2014-03", holdout=False, rf=s3.RiskFree.constant(1.0), log=QUIET)
    except ValueError as e:
        assert "保留期" in str(e)
    else:
        raise AssertionError("holdout=False 不可以算到 2014-04 以前")
    # 12-06 審查回歸：未經 run_holdout 授權直接呼叫 build_core(..., holdout=True) 必須拒絕
    try:
        s3.build_core(st, starts={s3.FX_ORDER[4]: "2018-06"}, end_label="2021-12", holdout=True, rf=s3.RiskFree.constant(1.0), log=QUIET)
    except PermissionError as e:
        assert "run_holdout" in str(e)
    else:
        raise AssertionError("未經授權不可直接呼叫 build_core(..., holdout=True)")
    # 12-06／12-07 審查回歸：資料閘門不可將係數 0 計入除權息覆蓋，亦必須比對正式庫 trading_calendar 攔截短空窗漏日
    import sqlite3
    from types import SimpleNamespace
    mem_db = sqlite3.connect(":memory:")
    mem_db.executescript(
        "CREATE TABLE market_quotes(date TEXT, market TEXT, code TEXT, close REAL);"
        "CREATE TABLE crash_adj(date TEXT, code TEXT, src TEXT, kind TEXT, factor REAL);"
        "CREATE TABLE revenue(date TEXT, yoy REAL);"
        "CREATE TABLE trading_calendar(date TEXT PRIMARY KEY, weekday INTEGER, src TEXT, fetched_at TEXT);"
        "INSERT INTO trading_calendar VALUES "
        "('2013-01-02', 2, 'twse', '2026-11-29'), ('2013-01-03', 3, 'twse', '2026-11-29'), ('2013-01-04', 4, 'twse', '2026-11-29');"
        "INSERT INTO market_quotes SELECT date, 'sii', '0050', 100 FROM trading_calendar WHERE date != '2013-01-03';"
        "INSERT INTO market_quotes SELECT date, 'otc', '1234', 100 FROM trading_calendar WHERE date != '2013-01-03';"
        "INSERT INTO crash_adj VALUES ('2013-01-04', '0050', 'twse', 'ex', 0), ('2013-01-04', '1234', 'tpex', 'ex', 0);"
        "INSERT INTO revenue VALUES ('2013-01', 12);"
    )
    tiny_spec = dict(
        s3.GATE_SPEC,
        quotes_from_max="2013-01-02", window_first_month="2013-01", window_last_month="2013-01",
        full_years=(2013, 2013), min_trading_days_per_year=2, max_gap_calendar_days=16,
        min_sii_codes_per_month=1, min_otc_codes_per_month=1, otc_first_month="2013-01",
        sii_ex_years=(2013, 2013), otc_ex_years=(2013, 2013), min_sii_ex_per_year=1, min_otc_ex_per_year=1,
        bench_ex_years=(2013, 2013), revenue_from_max="2013-01", revenue_to="2013-01",
        min_revenue_codes_per_month=1, revenue_yoy_share_min=1.0, min_delisted_codes=0,
    )
    g_bad = s3.data_gate(SimpleNamespace(db=mem_db), spec=tiny_spec, deep=True, jumps=[])  # type: ignore[arg-type]
    bad_ids = {c["id"] for c in g_bad["checks"] if not c["ok"]}
    assert g_bad["ok"] is False and {"g3b_calendar_days_complete", "g6_bench_coverage", "g7_sii_exright", "g8_otc_exright", "g9_bench_exright"} <= bad_ids, bad_ids
    mem_db.close()
    # 估計補齊日：只看最早日期與排程上限
    eta = s3.backfill_eta(st, today=dt.date(2026, 11, 29))
    assert eta["market_quotes_first"] == "2016-01-04" and eta["nights_needed"] == math.ceil(eta["weekdays_remaining"] / eta["nightly_weekday_cap"])
    assert eta["nightly_weekday_cap"] == 250 and eta["eta"] > "2026-11-29"
    print("[PASS] 7. 資料閘門拒跑並列出缺口、CLI 結束碼非 0、2014 年以後的流程不會算到保留期")


def test_8_end_to_end_synthetic() -> None:
    """合成資料端到端：A＋B 報告與帳本、保留期執行器（覆寫參數，非正式）、判定規則、文字合規。"""
    st = t2._build_synthetic_db()
    old = (s3.POST_START, s3.POST_END)
    with tempfile.TemporaryDirectory() as td:
        ledger = Path(td) / "trial_ledger.jsonl"
        pdir = Path(td) / "research"
        try:
            # (1) A＋B：把 2014 年以後的視窗換成合成資料涵蓋的期間
            s3.POST_START, s3.POST_END = "2022-01", "2025-03"
            res = s3.run_alignment(st, trial_ledger=ledger, record=True, prereg_dir=pdir, old_report_json=Path(td) / "none.json",
                                   today=dt.date(2026, 11, 29), log=QUIET)
            assert res["ready"], res.get("error")
            n_items = len(s3.ledger_items_alignment())
            assert res["ledger"]["trials_added"] == n_items == 6 * 7 + 7 + 5 * 2, (res["ledger"], n_items)
            assert [r["id"] for r in res["rows"]] == list(s3.FX_ORDER) and res["window"]["n_months"] == 39
            for r in res["rows"]:
                a = r["aligned"]
                if r["id"] == s3.FX_TIMING:
                    assert r["aligned_is_self"] and a["ann_pct"] == r["sleeve"]["ann_pct"] and not r["rf_sensitivity"]
                    continue
                assert not r["aligned_is_self"] and a["n"] == 39 and a["bust_at"] is None
                assert len(r["rf_sensitivity"]) == 5 and len(r["margin_sensitivity"]) == 2
                anns = [x["ann_pct"] for x in r["rf_sensitivity"][1:]]
                assert anns == sorted(anns, reverse=True), "利率越高，主要構造的年化越低"
                assert a["vs_aligned_0050"]["n"] == 39 and r["mix"]["n"] == 39
            b = res["benchmarks"]
            assert b["ALIGNED_0050"]["ann_pct"] > b["0050"]["ann_pct"] and b["SYN_LEV2"]["n"] == 39
            assert res["tracking"]["rf_cbc"]["ready"] and res["reproduction_check"]["checked"] is False
            assert res["holdout"]["gate_now"]["ok"] is False and res["holdout"]["registration"]["registered"] is False
            md = s3.format_markdown(res)
            for must in ("白話結論", "0050 對齊版", "追繳紀錄", "無風險利率敏感度", "合成正 2 對實際正 2", "資料閘門", "描述性比較",
                         "通過標準", "資料預計何時補齊", "客觀免責聲明"):
                assert must in md, must
            t2._assert_clean_all([md, res["conclusions"], res["limitations"], s3.HOLDOUT_CRITERIA, s3.HOLDOUT_PLAN,
                                  list(s3.KNOWN_BEFORE_HOLDOUT_REGISTRATION), s3.plain_summary(res)], "第 3 輪報告")
            assert "$" not in md and "\\" not in md
            for banned in ("法規", "法律", "合規", "投顧"):
                assert banned not in md, banned
            paths = s3.write_report(res, pdir)
            assert Path(paths["markdown"]).exists() and json.loads(Path(paths["json"]).read_text(encoding="utf-8"))["round"] == s3.ROUND_ID
            # 重跑不重複記帳
            res_b = s3.run_alignment(st, trial_ledger=ledger, record=True, prereg_dir=pdir, log=QUIET)
            assert res_b["ledger"]["trials_added"] == 0 and res_b["ledger"]["trials_existing"] == n_items
            # 不記帳本的離線檢查：報告要寫明
            res_c = s3.run_alignment(st, record=False, prereg_dir=pdir, log=QUIET)
            assert res_c["ledger"]["recorded"] is False and "沒有記帳本" in s3.format_markdown(res_c)

            # (2) 保留期執行器：登記後用覆寫的計畫與閘門在合成資料上走完整流程（非正式，不記執行紀錄）
            reg = s3.register_holdout(trial_ledger=ledger, data_fingerprint="fp", prereg_dir=pdir)
            assert reg["registered"]
            plan = {s: dict(v) for s, v in s3.HOLDOUT_PLAN.items()}
            for s, v in plan.items():
                if v["status"] != "untestable":
                    v["start"] = "2018-06"
            out = s3.run_holdout(st, trial_ledger=ledger, prereg_dir=pdir, plan=plan, gate_spec=RELAXED_GATE,
                                 end_label="2021-12", post_window=("2022-01", "2025-03"), log=QUIET)
            assert out["ready"], out.get("error")
            assert out["official"] is False and s3.holdout_run_entries(ledger) == [] and out["run_no"] == 1
            by = {r["id"]: r for r in out["rows"]}
            assert by["M10m_tw_revenue_high_monthly_fx"]["verdict"]["tier"] == "na" and "vs_0050" not in by["M10m_tw_revenue_high_monthly_fx"]
            for s in s3.FX_ORDER:
                r = by[s]
                if s3.HOLDOUT_PLAN[s]["status"] == "untestable":
                    continue
                assert r["n_months"] == 43 and r["verdict"]["tier"] in ("A", "B", "C"), (s, r["verdict"])
                assert r["vs_0050"]["nw"]["lag"] == s3.nw_lag(43) and r.get("holm_p") is not None
                assert r["post_ann_excess_pct"] is not None and r["combined_nw"]["n"] > 43
                assert set(r["verdict"]["checks"]) == {"h1_excess_positive", "h2_newey_west_holm",
                                                       "h3_aligned_beats_synthetic_lev2", "h4_eligible"}
                if s3.HOLDOUT_PLAN[s]["status"] == "degraded":
                    assert r["verdict"]["tier"] != "A" and r["verdict"]["checks"]["h4_eligible"] is False
            assert by[s3.FX_TIMING]["aligned"]["is_self"] and by[s3.FX_TIMING]["aligned"]["n_calls"] == 0
            assert sum(len(v) for v in out["tiers"].values()) == 7
            hmd = s3.format_holdout_markdown(out)
            assert "非正式執行" in hmd and "對 0050 對齊版" in hmd
            t2._assert_clean_all([hmd], "保留期報告")
            hp = s3.write_holdout_report(out, pdir)
            hp2 = s3.write_holdout_report(out, pdir)
            assert hp["markdown"] != hp2["markdown"] and Path(hp["markdown"]).exists() and Path(hp2["markdown"]).exists(), "保留期報告不覆寫"
        finally:
            s3.POST_START, s3.POST_END = old
    # (3) 判定規則（用假的統計值）
    full, deg = {"status": "full"}, {"status": "degraded"}

    def _st(n=60, ex=1.0, holm=0.01, syn=1.0, base=1.0, post=1.0, is_self=False, bust=False):
        return {"n_months": n, "vs_0050": {"ann_excess_pct": ex}, "holm_p": holm, "aligned_vs_syn": {"ann_excess_pct": syn},
                "aligned_vs_base": {"ann_excess_pct": base}, "aligned": {"is_self": is_self}, "aligned_bust": bust,
                "post_ann_excess_pct": post}

    assert s3._verdict(full, _st())["tier"] == "A"
    assert s3._verdict(full, _st(holm=0.05))["tier"] == "A", "校正後 p 正好等於 0.05 算過"
    assert s3._verdict(full, _st(holm=0.0501))["tier"] == "B"
    assert s3._verdict(full, _st(ex=0.0))["tier"] == "C", "超額正好等於 0 不算過"
    assert s3._verdict(full, _st(ex=-1.0))["tier"] == "C"
    assert s3._verdict(full, _st(syn=0.0))["tier"] == "B" and s3._verdict(full, _st(base=0.0))["tier"] == "B"
    assert s3._verdict(full, _st(base=-5.0, is_self=True))["tier"] == "A", "正 2 擇時不比 0050 對齊版"
    assert s3._verdict(full, _st(bust=True))["tier"] == "B"
    assert s3._verdict(full, _st(post=-1.0))["tier"] == "B" and s3._verdict(full, _st(post=-1.0))["holdout_pass"] is True
    assert s3._verdict(deg, _st())["tier"] == "B" and s3._verdict(deg, _st())["holdout_pass"] is False
    assert s3._verdict(full, _st(n=35))["tier"] == "na" and s3._verdict({"status": "untestable"}, {})["tier"] == "na"
    assert s3.MIN_HOLDOUT_MONTHS == 36 and s3.HOLDOUT_ALPHA == 0.05
    # 登記的起訖與狀態
    assert [s for s, v in s3.HOLDOUT_PLAN.items() if v["status"] == "untestable"] == ["M10m_tw_revenue_high_monthly_fx"]
    assert {v["start"] for v in s3.HOLDOUT_PLAN.values() if v["start"]} == {"2005-03", "2010-01"} and s3.HOLDOUT_END == "2014-03"
    assert set(s3.HOLDOUT_PLAN) == set(s3.FX_ORDER)
    print("[PASS] 8. 端到端（合成資料）：A＋B 報告與帳本、保留期執行器、判定規則、文字合規")


def main() -> int:
    tests = (test_1_margin_call, test_2_costs_and_paths, test_3_synthetic_lev2_and_rf, test_4_newey_west_and_holm,
             test_5_neutralize_jumps, test_6_prereg_write_once, test_7_gate_refuses, test_8_end_to_end_synthetic)
    for fn in tests:
        fn()
    print(f"\n全部 {len(tests)} 組測試通過。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
