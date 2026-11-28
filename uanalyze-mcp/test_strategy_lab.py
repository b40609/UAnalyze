"""strategy_lab 離線測試：防前視、月營收可得月份、滾動挑選、試驗帳本去重、規則判定與端到端合成實證。

完全離線（:memory: SQLite 與暫存目錄），絕不連外、絕不寫入 private/。
執行：python -X utf8 test_strategy_lab.py
"""
from __future__ import annotations

import datetime as dt
import json
import math
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import strategy_lab as sl
from holdings import trial_ledger as tl_mod
from holdings.debate import BANNED_PHRASES, SYCOPHANCY_PHRASES
from holdings.fundamentals import recompute_standalone_quarters
from holdings.store import Store

LATEX_TOKENS = ("$$", "\\frac", "\\times", "\\sigma", "\\alpha", "\\(", "\\[")


def _assert_clean(texts: list[str], where: str) -> None:
    for txt in texts:
        for w in BANNED_PHRASES + SYCOPHANCY_PHRASES:
            assert w not in txt, f"{where} 含禁語：{w}"
        for t in LATEX_TOKENS:
            assert t not in txt, f"{where} 含 LaTeX 記號：{t}"


# ── 合成資料 ────────────────────────────────────────────────────────────────

def _ytd_row(code: str, q: str, *, rev_ytd: float, gm: float, opex: float, eps_ytd: float,
             ta: float = 10000.0, ca: float = 5000.0, cl: float = 2000.0, ncl: float = 1000.0,
             eq: float = 7000.0, sc: float = 1000.0, nav: float = 40.0) -> dict:
    gross = round(rev_ytd * gm, 2)
    op_inc = round(gross - rev_ytd * opex, 2)
    return {
        "code": code, "date": q, "market": "sii", "sector_type": "general",
        "revenue_q": None, "cogs_q": None, "gross_q": None, "opex_q": None,
        "op_inc_q": None, "non_op_q": None, "pretax_q": None, "net_parent_q": None, "eps_q": None,
        "revenue_ytd": rev_ytd, "cogs_ytd": round(rev_ytd - gross, 2), "gross_ytd": gross,
        "opex_ytd": round(rev_ytd * opex, 2), "op_inc_ytd": op_inc, "non_op_ytd": 0.0, "pretax_ytd": op_inc,
        "net_parent_ytd": round(op_inc * 0.8, 2), "eps_ytd": eps_ytd,
        "current_assets": ca, "non_current_assets": ta - ca, "total_assets": ta,
        "current_liab": cl, "non_current_liab": ncl, "total_liab": cl + ncl,
        "share_capital": sc, "equity_parent": eq, "equity_total": eq, "nav_per_share": nav, "src": "test",
    }


# 8 檔合成標的：(代號, 產業, 年 EPS 成長率, 起始年 EPS, 日報酬漂移, 起始價)
PROFILES = (
    ("1201", "半導體業", 0.30, 4.0, 0.0011, 60.0),     # 快速成長
    ("1202", "電子零組件業", 0.25, 3.0, 0.0009, 45.0),
    ("1203", "電機機械", 0.12, 5.0, 0.0004, 70.0),    # 穩健成長
    ("1204", "食品工業", 0.05, 2.0, 0.0001, 30.0),    # 緩慢成長
    ("1205", "鋼鐵工業", -0.05, 2.5, -0.0001, 25.0),  # 景氣循環、衰退
    ("1206", "光電業", 0.40, 1.0, 0.0013, 35.0),
    ("1207", "紡織纖維", 0.00, 1.5, 0.0002, 20.0),
    ("1208", "金融保險業", 0.08, 2.0, 0.0003, 40.0),  # 金融業，多數規則應排除
)
QUARTERS = [f"{y}Q{s}" for y in range(2018, 2025) for s in range(1, 5)]  # 2018Q1～2024Q4


def _trading_days() -> list[str]:
    d, end, out = dt.date(2017, 1, 2), dt.date(2025, 6, 30), []
    while d <= end:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def _build_store() -> Store:
    st = Store(":memory:")
    days = _trading_days()
    mq: list[dict] = []
    taiex: list[dict] = []
    for i, iso in enumerate(days):
        wob = 1.0 + 0.03 * math.sin(i / 23.0)
        for code, _ind, _g, _e0, drift, p0 in PROFILES:
            p = round(p0 * math.exp(drift * i) * wob, 2)
            mq.append({"code": code, "date": iso, "market": "sii", "open": p, "high": p, "low": p, "close": p,
                       "volume": 1000.0, "src": "test"})
        b = round(80.0 * math.exp(0.0006 * i) * wob, 2)
        mq.append({"code": "0050", "date": iso, "market": "sii", "open": b, "high": b, "low": b, "close": b,
                   "volume": 5000.0, "src": "test"})
        b2 = round(20.0 * math.exp(0.0012 * i) * wob * wob, 2)
        mq.append({"code": "00631L", "date": iso, "market": "sii", "open": b2, "high": b2, "low": b2, "close": b2,
                   "volume": 5000.0, "src": "test"})
        t = round(10000.0 * math.exp(0.0005 * i) * wob, 2)
        taiex.append({"date": iso, "open": t, "high": t, "low": t, "close": t, "src": "test"})
    st.upsert("market_quotes", mq)
    st.upsert("taiex", taiex)

    fm: list[dict] = []
    for code, _ind, g, e0, _drift, _p0 in PROFILES:
        for ql in QUARTERS:
            y, s = int(ql[:4]), int(ql[-1])
            yr_eps = e0 * (1.0 + g) ** (y - 2018)
            yr_rev = 1000.0 * (1.0 + g) ** (y - 2018)
            fm.append(_ytd_row(code, ql, rev_ytd=round(yr_rev * s / 4.0, 2), gm=0.30 + 0.01 * (y - 2018) * (g > 0),
                               opex=0.12, eps_ytd=round(yr_eps * s / 4.0, 4), nav=30.0 + (y - 2018) * 2.0))
    st.upsert("fin_market", fm)
    recompute_standalone_quarters(st)

    rev: list[dict] = []
    for code, ind, g, _e0, _drift, _p0 in PROFILES:
        for y in range(2016, 2026):
            for m in range(1, 13):
                if (y, m) > (2025, 5):
                    break
                val = 100.0 * (1.0 + g) ** (y - 2016) * (1.0 + 0.002 * m)
                rev.append({"code": code, "date": f"{y:04d}-{m:02d}", "revenue": round(val, 3),
                            "yoy": round(g * 100.0, 2), "mom": 0.2, "cum_yoy": round(g * 100.0, 2),
                            "industry": ind, "src": "test"})
    st.upsert("revenue", rev)
    return st


# ── 測試 ─────────────────────────────────────────────────────────────────────

def test_1_revenue_month_and_pit_features() -> None:
    # 次月 10 日是申報期限：10 日當天還不能用，11 日起才可用
    assert sl.revenue_available_month("2025-05-16") == "2025-04"
    assert sl.revenue_available_month("2025-05-10") == "2025-03"
    assert sl.revenue_available_month("2025-05-11") == "2025-04"
    assert sl.revenue_available_month("2025-01-05") == "2024-11"
    assert sl.revenue_available_month("2025-01-11") == "2024-12"
    assert sl.revenue_available_month("2025-02-03") == "2024-12"

    rows = [(f"2024-{m:02d}", 100.0 + m, 20.0) for m in range(1, 13)] + [(f"2025-{m:02d}", 120.0 + m, 30.0) for m in range(1, 5)]
    future = rows + [("2025-05", 9999.0, 900.0), ("2025-06", 9999.0, 900.0)]
    for rr in (rows, future):
        assert sl.rev_3m_yoy(rr, "2025-04") == 30.0, "未來月份不得影響 3 個月年增平均"
        assert sl.rev_new_high_12m(rr, "2025-04") is True
    # 最新可得月份缺資料、只有更早月份：不得拿舊資料充當最新
    assert sl.rev_3m_yoy(rows[:-3], "2025-04") is None
    assert sl.rev_new_high_12m(rows[:-3], "2025-04") is False
    # 中間缺一個月：不連續就不算
    gap = [r for r in rows if r[0] != "2025-02"]
    assert sl.rev_3m_yoy(gap, "2025-04") is None

    # stock_features：多塞一季未來財報與一筆未來除息，結果必須完全相同
    rows_by_q = {}
    for k, ql in enumerate(QUARTERS[:21]):  # 2018Q1～2023Q1
        rows_by_q[ql] = {"eps_q": 1.0 + 0.05 * k, "net_parent_q": 100.0 + 5 * k, "equity_parent": 2000.0,
                         "revenue_q": 1000.0 + 20 * k, "gross_q": 300.0 + 6 * k, "op_inc_q": 150.0 + 3 * k,
                         "share_capital": 1000.0, "current_assets": 5000.0, "total_liab": 3000.0,
                         "total_assets": 10000.0, "current_liab": 2000.0}
    q_sig = "2023Q1"
    rec = {"code": "1201", "entry_date": "2023-05-16", "entry_price": 50.0, "pe_pit": 12.0, "pb_pit": 1.5,
           "industry": "半導體業", "sector_type": "general"}
    adj = [{"code": "1201", "date": "2022-08-01", "kind": "ex", "pre_close": 50.0, "ref_price": 48.0, "factor": 1.04}]
    kw = {"q_sig": q_sig, "rev_rows": rows, "rev_avail": "2023-04", "hilo": (60.0, 40.0), "liq_k": 50000.0,
          "pe_own_avg": 14.0,
          "px_hist": {"1y": ("2022-05-16", 40.0), "6m": ("2022-11-15", 45.0), "1m": ("2023-04-14", 48.0)}}
    base = sl.stock_features(rec, rows_by_q=rows_by_q, adj_events=adj, **kw)
    fut_rows = dict(rows_by_q, **{"2023Q2": {"eps_q": 99.0, "net_parent_q": 9999.0, "equity_parent": 1.0,
                                             "revenue_q": 1e9, "gross_q": 1e9, "op_inc_q": 1e9}})
    fut_adj = adj + [{"code": "1201", "date": "2023-07-01", "kind": "ex", "pre_close": 50.0, "ref_price": 30.0, "factor": 1.6}]
    again = sl.stock_features(rec, rows_by_q=fut_rows, adj_events=fut_adj, **kw)
    assert base == again, "未來季報或未來除息不得改變進場日特徵"
    assert base["yld"] == 4.0, base["yld"]  # 只算進場日前一年內的除息
    assert base["ttm0"] is not None and base["ttm12"] is not None and base["eps_cagr3"] is not None
    assert base["mcap_k"] == 50.0 * 100.0  # 股本 1000 千元 ÷ 10 ＝ 100 千股
    print("[PASS] 1. 月營收可得月份、資料連續性與 stock_features 防前視")


def test_2_walk_forward_no_lookahead() -> None:
    n = 20
    entry = [f"2020-{(i % 12) + 1:02d}-15" if i < 12 else f"2021-{(i - 12) + 1:02d}-15" for i in range(n)]
    exit_ = entry[1:] + ["2021-12-31"]
    bench = [1.0] * n
    # 設定 0：過去穩定 +2；設定 1：過去 -1，但每一季的「當季」都 +50（只有看答案才會選它）
    cfg0 = [3.0] * n
    cfg1 = [0.0] * n
    picks = [[10] * n, [10] * n]
    wf = sl.walk_forward_select([cfg0, cfg1], picks, bench, entry, exit_, start=0, train=8)
    assert wf["chosen"] and all(c["cfg_index"] == 0 for c in wf["chosen"])
    # 讓設定 1 在測試季大勝：選擇不得改變（只用過去）
    cfg1_future = list(cfg1)
    for i in range(8, n):
        cfg1_future[i] = 50.0
    wf2 = sl.walk_forward_select([cfg0, cfg1_future], picks, bench, entry, exit_, start=0, train=8)
    first = wf2["chosen"][0]
    assert first["cfg_index"] == 0 and first["test_index"] == 8, first
    # 出場日晚於本季進場日的訓練季（持有期重疊）必須丟掉，即使它就在索引前一格
    exit_overlap = list(exit_)
    exit_overlap[11] = "2099-01-01"
    cfg1_overlap = list(cfg1)
    cfg1_overlap[11] = 500.0
    wf3 = sl.walk_forward_select([cfg0, cfg1_overlap], picks, bench, entry, exit_overlap, start=0, train=8)
    at12 = next(c for c in wf3["chosen"] if c["test_index"] == 12)
    assert at12["cfg_index"] == 0 and at12["train_quarters"] == 7, at12
    # 平均持股太少的設定不能被選
    wf4 = sl.walk_forward_select([cfg1, [9.0] * n], [[10] * n, [1] * n], bench, entry, exit_, start=0, train=8)
    assert all(c["cfg_index"] == 0 for c in wf4["chosen"])
    print("[PASS] 2. 滾動挑選只用出場日 <= 本季進場日的過去季，且排除檔數過少的設定")


def test_3_ledger_items_and_dedupe() -> None:
    items = sl.ledger_items()
    ids = [s for s, _p in items]
    assert len(items) == 21 + 648 + 2 == 671 and len(set(ids)) == 671
    assert len({sl.config_id(c) for c in sl.grid_configs()}) == 648
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "ledger.jsonl"
        r1 = tl_mod.record_trials_once(items, kind=sl.LEDGER_KIND, data_fingerprint="fp", path=p)
        assert r1 == {"added": 671, "skipped_existing": 0}, r1
        r2 = tl_mod.record_trials_once(items, kind=sl.LEDGER_KIND, data_fingerprint="fp2", path=p)
        assert r2 == {"added": 0, "skipped_existing": 671}, r2
        changed = [(items[0][0], {**items[0][1], "scale": 0.8})]
        r3 = tl_mod.record_trials_once(changed, kind=sl.LEDGER_KIND, path=p)
        assert r3["added"] == 1
        sm = tl_mod.summarize_trials(kind=sl.LEDGER_KIND, path=p)
        assert sm["chain_ok"] is True and sm["distinct_configs"] == 672 and sm["n_trials_for_correction"] == 672
        # 與單筆 record_trial 混用，雜湊鏈仍連續
        tl_mod.record_trial(kind="other", strategy_id="x", params={"a": 1}, path=p)
        assert tl_mod.summarize_trials(path=p)["chain_ok"] is True
        # 竄改一筆 → 鏈損毀
        lines = p.read_text(encoding="utf-8").splitlines()
        obj = json.loads(lines[5])
        obj["strategy_id"] = "tampered"
        lines[5] = json.dumps(obj, ensure_ascii=False)
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        assert tl_mod.summarize_trials(path=p)["chain_ok"] is False
    print("[PASS] 3. 試驗帳本：671 組先記帳、重跑不灌水、換參數照記、竄改可偵測")


def _feat(code: str, **kw) -> dict:
    base = {"code": code, "price": 50.0, "industry": "半導體業", "sector_type": "general", "pe": 12.0, "pb": 1.5,
            "roe": 18.0, "roe_y0": 18.0, "roe_y1": 17.0, "roe_y2": 16.0, "gm_yoy_pp": 1.0, "om_yoy_pp": 1.0,
            "rev_q_yoy": 25.0, "debt_ratio": 30.0, "current_ratio": 2.5, "net_margin_ttm": 12.0,
            "f_score": 5, "f_score_max": 7, "ttm0": 4.0, "ttm4": 3.0, "ttm8": 2.4, "ttm12": 2.0,
            "eps_g1": 33.3, "eps_cagr3": 26.0, "q_eps_yoy": 30.0, "peg1": 0.36, "peg3": 0.46, "yld": 3.0,
            "lynch_ratio": 2.42, "last4_pos": True, "last2_pos": True, "mcap_k": 5_000_000.0, "ncav_ps": 5.0,
            "sales_yoy_ttm": 20.0, "gpa": 0.3, "ey": 0.08, "roc": 0.2, "psr": 2.0, "rev_3m_yoy": 25.0,
            "rev_new_high": True, "mom12": 30.0, "mom12_1": 25.0, "mom6": 10.0, "near_high": 0.95,
            "above_low": 1.4, "pe_own_avg": 15.0, "liq_k": 50000.0, "cyclical": False}
    base.update(kw)
    return base


def test_4_named_rules_and_grid() -> None:
    feats = [_feat("1201")]
    # 補一群普通標的當母體（市值、殖利率、淨值比分位才有意義）
    for k in range(20):
        feats.append(_feat(f"13{k:02d}", pe=20.0 + k, pb=2.0 + k * 0.1, eps_g1=2.0, eps_cagr3=3.0, peg1=None, peg3=None,
                           rev_3m_yoy=1.0, rev_new_high=False, mcap_k=1_000_000.0 + k * 100_000.0, mom12=-5.0 + k,
                           q_eps_yoy=1.0, near_high=0.7, lynch_ratio=0.3, yld=1.0, ncav_ps=-10.0))
    feats.append(_feat("2801", industry="金融保險業", sector_type="financial"))
    feats.append(_feat("1501", pe=6.0, pb=0.4, price=12.0, ncav_ps=30.0, eps_g1=2.0, eps_cagr3=1.0, peg1=None,
                       peg3=None, rev_3m_yoy=0.0, rev_new_high=False, mcap_k=300_000.0))
    ctx_up = sl.quarter_context(feats, market_up=True)
    ctx_dn = sl.quarter_context(feats, market_up=False)
    hit = sl.classify_named(feats[0], ctx_up)
    assert set(hit) == set(sl.NAMED_ORDER)
    assert hit["L1_peg"] and hit["L3_fast_grower"] and hit["M10_tw_revenue_high"], hit
    assert not hit["L5_asset_play"] and not hit["M4_graham_netnet"]
    assert hit["M1_canslim"] is True
    assert sl.classify_named(feats[0], ctx_dn)["M1_canslim"] is False, "大盤在 200 日均線下 CAN SLIM 應持有現金"
    fin = sl.classify_named(feats[-2], ctx_up)
    assert not fin["L1_peg"] and not fin["M10_tw_revenue_high"], "金融業應排除"
    netnet = sl.classify_named(feats[-1], ctx_up)
    assert netnet["M4_graham_netnet"] and netnet["L5_asset_play"], netnet
    # ±20% 擾動：收緊後條件只會更嚴
    loose = sum(sum(sl.classify_named(f, ctx_up, sc=0.8).values()) for f in feats)
    tight = sum(sum(sl.classify_named(f, ctx_up, sc=1.2).values()) for f in feats)
    assert tight <= loose

    sets = sl.grid_level_sets(feats)
    by_code = {f["code"]: f for f in feats}
    cfg = {"eps_min": 25, "rev_min": 15, "val": "peg10", "quality": "roe10", "mom": "pos12m", "rank": "all"}
    assert sl.grid_picks(cfg, sets, by_code) == ["1201", "2801"]
    top = sl.grid_picks({**cfg, "eps_min": 0, "rev_min": 0, "val": "none", "quality": "none", "mom": "none",
                         "rank": "top20_rev"}, sets, by_code)
    assert len(top) == sl.TOP_N and top[0] in ("1201", "2801")
    print("[PASS] 4. 具名規則（金融排除、CAN SLIM 大盤濾網、淨流動資產）與網格集合交集")


def test_5_end_to_end_synthetic() -> None:
    st = _build_store()
    with tempfile.TemporaryDirectory() as td:
        ledger = Path(td) / "ledger.jsonl"
        res = sl.run_strategy_lab(st, min_market_coverage=5, trial_ledger=ledger, record=True, log=lambda *_a: None)
        assert res["ready"], res.get("error")
        assert len(res["named"]) == 21 and res["grid"]["n_configs"] == 648
        assert res["trial_ledger"]["added"] == 671 and res["trial_ledger"]["summary"]["chain_ok"] is True
        qs = res["quarters"]
        assert qs[0]["signal_quarter"] == "2018Q4" and qs[-1]["signal_quarter"] == "2024Q3", (qs[0], qs[-1])
        for q in qs:
            # 進場日在法定截止日之後、出場日是下一季進場日；月營收只用當時已過申報期限的月份
            assert q["entry_date"] < q["exit_date"]
            assert q["revenue_month_used"] == sl.revenue_available_month(q["entry_date"])
            assert q["revenue_month_used"] < q["entry_date"][:7]
            assert q["bench_0050_pct"] is not None and q["bench_00631l_pct"] is not None
        for x in res["named"]:
            assert x["n_trials"] == 21 and abs(x["bonferroni_alpha"] - 0.05 / 21) < 1e-6
            assert "vs_00631l" in x and isinstance(x["beats_00631l"], bool)
        for w in (res["grid"]["walk_forward"], res["rotation"]):
            assert w["chosen_by_quarter"], "合成資料應有樣本外挑選季"
            for c in w["chosen_by_quarter"]:
                assert c["quarter"] >= "2021Q4", "滾動挑選必須先累積 12 季訓練資料"
        md = sl.format_markdown(res)
        assert "客觀免責聲明" in md and "正 2" in md and "滾動前推" in md
        _assert_clean([md, *res["conclusions"]], "strategy_lab 報告")

        # 重跑：帳本不重複記，結果完全相同（確定性）
        res2 = sl.run_strategy_lab(st, min_market_coverage=5, trial_ledger=ledger, record=True, log=lambda *_a: None)
        assert res2["trial_ledger"]["added"] == 0 and res2["trial_ledger"]["skipped_existing"] == 671
        assert res2["conclusions"] == res["conclusions"]

        # 防前視：改動最後出場日之後的價格，任何結果都不得改變
        last_exit = qs[-1]["exit_date"]
        st.db.execute("UPDATE market_quotes SET close = close * 3 WHERE date > ?", (last_exit,))
        st.db.execute("UPDATE taiex SET close = close * 3 WHERE date > ?", (last_exit,))
        res3 = sl.run_strategy_lab(st, min_market_coverage=5, record=False, log=lambda *_a: None)
        assert res3["conclusions"] == res["conclusions"]
        assert [x["ann_net_pct"] for x in res3["named"]] == [x["ann_net_pct"] for x in res["named"]]
        assert res3["trial_ledger"] == {"recorded": False}

    # 資料不足：回 ready=False，報告仍附免責聲明
    empty = sl.run_strategy_lab(Store(":memory:"), min_market_coverage=5, record=False, log=lambda *_a: None)
    assert empty["ready"] is False and "免責" in sl.format_markdown(empty)
    print("[PASS] 5. 端到端合成實證：21＋648＋2、帳本去重、重跑確定、未來價格不影響結果")


def test_6_live_picks_match_backtest() -> None:
    st = _build_store()
    res = sl.run_strategy_lab(st, min_market_coverage=5, record=False, log=lambda *_a: None)
    last_q = res["quarters"][-1]["signal_quarter"]
    strategies = tuple(s for s in sl.NAMED_ORDER if s not in sl.LIVE_UNSUPPORTED)
    lp = sl.live_picks(st, strategies=strategies, q_sig=last_q, min_market_coverage=5)
    assert lp["ready"] and lp["rebalance_date"] == res["quarters"][-1]["entry_date"]
    for x in res["named"]:
        if x["id"] in strategies:
            assert lp["picks"][x["id"]] == x["latest_picks"], f"{x['id']} 即時選股與回測最後一季不一致"
    # 不指定季：取最新一個換股日已到、資料到齊的季（合成資料是 2024Q4，沒有下一季出場價也能選）
    cur = sl.live_picks(st, strategies=("M10_tw_revenue_high",), min_market_coverage=5)
    assert cur["ready"] and cur["q_sig"] == "2024Q4" and cur["pending"] is None, cur
    # 最新一季財報只到少數幾家：退回前一季並寫明等待原因
    st.db.execute("DELETE FROM fin_market WHERE date = '2024Q4' AND code NOT IN ('1201')")
    wait = sl.live_picks(st, strategies=("M10_tw_revenue_high",), min_market_coverage=5)
    assert wait["q_sig"] == "2024Q3" and "等到齊再換股" in (wait["pending"] or ""), wait
    try:
        sl.live_picks(st, strategies=("L9_aaii_lynch",), min_market_coverage=5)
    except ValueError:
        pass
    else:
        raise AssertionError("L9 需要自身本益比歷史，即時選股應拒絕")
    print("[PASS] 6. 即時選股與回測同季逐檔相同、財報未到齊就沿用上一季")


def test_7_route_c_paper_ledger() -> None:
    from unittest import mock

    from holdings import paper_runner
    from holdings import strategy_paper as sp
    from holdings.crash import adjusted_return

    st = _build_store()
    state = {"q": "2024Q3"}

    def picks_fn(store, *, strategies):
        return sl.live_picks(store, strategies=strategies, q_sig=state["q"], min_market_coverage=5)

    led = sp.step_route_c(st, None, today=dt.date(2024, 12, 1), picks_fn=picks_fn, log=lambda *_a: None)
    assert led["mode"] == "PAPER_MOCK_ONLY" and led["spec"]["rules_hash"] == sp.SPEC["rules_hash"]
    cyc = led["cycle"]
    assert cyc["q_sig"] == "2024Q3" and cyc["entry_date"] == "2024-11-29" and cyc["joined_mid_cycle"] is True
    assert set(cyc["positions"]) == {*sp.STRATEGIES, *sp.BENCHES}
    snap = json.dumps(led, sort_keys=True)
    again = sp.step_route_c(st, json.loads(snap), today=dt.date(2024, 12, 1), picks_fn=picks_fn, log=lambda *_a: None)
    assert json.dumps({k: v for k, v in again.items()}, sort_keys=True) == snap, "同一天重跑必須冪等"
    mid = sp.step_route_c(st, again, today=dt.date(2025, 2, 14), picks_fn=picks_fn, log=lambda *_a: None)
    assert not mid["history"] and mid["last_mark"]["date"] == "2025-02-14"

    state["q"] = "2024Q4"
    done = sp.step_route_c(st, mid, today=dt.date(2025, 4, 1), picks_fn=picks_fn, log=lambda *_a: None)
    assert len(done["history"]) == 1 and done["cycle"]["q_sig"] == "2024Q4"
    assert done["cycle"]["entry_date"] == "2025-04-01" and done["cycle"]["joined_mid_cycle"] is False
    h = done["history"][0]
    assert h["entry_date"] == "2024-11-29" and h["exit_date"] == "2025-04-01"
    # 0050 對照：不扣成本，與獨立計算的還原報酬一致
    p0 = st.db.execute("SELECT close FROM market_quotes WHERE code='0050' AND date='2024-11-29'").fetchone()[0]
    p1 = st.db.execute("SELECT close FROM market_quotes WHERE code='0050' AND date='2025-04-01'").fetchone()[0]
    expect = adjusted_return(p0, p1, [], "2024-11-29", "2025-04-01")[0]
    assert abs(h["books"]["0050"]["net_pct"] - expect) < 1e-6, (h["books"]["0050"], expect)
    for s in sp.STRATEGIES:
        b = h["books"][s]
        if b["n"]:
            assert abs(b["gross_pct"] - b["net_pct"] - sp.SPEC["roundtrip_cost_pct"]) < 1e-6
        assert abs(done["nav"][s] - sp.NAV_START * (1 + b["net_pct"] / 100.0)) < 0.02
    # 換季後同一天重跑不得重複結算
    twice = sp.step_route_c(st, json.loads(json.dumps(done)), today=dt.date(2025, 4, 1), picks_fn=picks_fn,
                            log=lambda *_a: None)
    assert len(twice["history"]) == 1
    # 規則被改：拒絕接著記
    tampered = json.loads(json.dumps(done))
    tampered["spec"]["rules_hash"] = "x"
    try:
        sp.step_route_c(st, tampered, today=dt.date(2025, 4, 2), picks_fn=picks_fn, log=lambda *_a: None)
    except RuntimeError:
        pass
    else:
        raise AssertionError("規則雜湊不同時應拒絕")
    sm = sp.summarize_route_c(done)
    assert sm and all(f"vs_{b}_pp" in sm["books"][s] for s in sp.STRATEGIES for b in sp.BENCHES)
    _assert_clean([sp.DISCLAIMER, json.dumps(sm, ensure_ascii=False)], "路線 C")

    # paper_runner：沒給路線 C 帳本路徑就不跑；給了但出錯時寫進結果、不影響 A／B1
    with tempfile.TemporaryDirectory() as td:
        plan = {"action": "idle", "reason": "t"}
        with mock.patch.object(paper_runner, "sync_route_a_etf_prices", return_value={}), \
                mock.patch.object(paper_runner, "compute_route_a_signals", return_value={"ok": False, "reason": "t"}), \
                mock.patch.object(paper_runner, "load_ev_factors", return_value=[]), \
                mock.patch.object(paper_runner, "plan_b1_action", return_value=plan), \
                mock.patch("frozen_snapshot.check", return_value={"ok": True, "problems": [], "code_sha256": "x"}):
            kw = {"store": mock.MagicMock(), "src": mock.MagicMock(), "today": dt.date(2025, 4, 1),
                  "route_a_ledger_path": Path(td) / "a.json", "route_b1_ledger_path": Path(td) / "b.json",
                  "log": lambda *_a, **_k: None}
            assert paper_runner.run_daily(**kw)["route_c"] is None
            bad = paper_runner.run_daily(**kw, route_c_ledger_path=Path(td) / "c.json")
            assert bad["route_c"]["ok"] is False and not (Path(td) / "c.json").exists()
        ok = sp.run_route_c(st, today=dt.date(2025, 4, 1), ledger_path=Path(td) / "c2.json", picks_fn=picks_fn,
                            log=lambda *_a: None)
        assert ok["ok"] and (Path(td) / "c2.json").exists()
    print("[PASS] 7. 路線 C 紙上帳本：建帳、冪等、換季結算扣成本、0050 不扣、規則改動拒記、調度器隔離")


def main() -> int:
    test_1_revenue_month_and_pit_features()
    test_2_walk_forward_no_lookahead()
    test_3_ledger_items_and_dedupe()
    test_4_named_rules_and_grid()
    test_5_end_to_end_synthetic()
    test_6_live_picks_match_backtest()
    test_7_route_c_paper_ledger()
    print("\nALL 7 STRATEGY LAB TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
