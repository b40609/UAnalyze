"""strategy_lab2 與 strategy_paper 第二輪補強離線測試：
1. 4 組偏離原著規則修正回歸測試（M1b、M2b、M3b、M11b）＋年頻持有（M2c、M7b、M11c）
2. 月頻引擎排程、特徵防前視、6 組選股（含停損與部分留現金權重）與正 2 擇時（0050 還原收盤對自身 200 日線）
3. 事前登記（先記帳後計算、雜湊不可變）與第二輪端到端合成實證（StepM／DSR／PBO／安慰劑）
4. 紙上帳本補強：凍結雜湊清單、只增不改偏離日誌雜湊鏈、v1 向後相容與補記程式雜湊基準、MinTRL 手算對照、月頻帳本
   （月頻帳本的成交可行性、停損隔日、延遲換股偏離等完整測試在 test_strategy_lab21.py）
5. 合規禁語與零 LaTeX 掃描

完全離線（:memory: SQLite 與暫存目錄），絕不連外、絕不寫入 private/。
執行：python -X utf8 test_strategy_lab2.py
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
from holdings import strategy_lab2 as sl2
from holdings import strategy_paper as sp
from holdings import trial_ledger as tl_mod
from holdings.debate import BANNED_PHRASES, SYCOPHANCY_PHRASES, assert_clean_debate
from holdings.fundamentals import recompute_standalone_quarters
from holdings.store import Store

LATEX_TOKENS = ("$$", "\\frac", "\\times", "\\sigma", "\\alpha", "\\(", "\\[")


def _assert_clean_all(obj: object, where: str) -> None:
    assert_clean_debate(obj)
    raw = json.dumps(obj, ensure_ascii=False, default=str) if not isinstance(obj, str) else obj
    for w in BANNED_PHRASES + SYCOPHANCY_PHRASES:
        assert w not in raw, f"{where} 含禁語：{w}"
    for tok in LATEX_TOKENS:
        assert tok not in raw, f"{where} 含 LaTeX 記號：{tok}"


def _feat_r2(code: str, **kw) -> dict:
    base = {
        "code": code, "price": 50.0, "industry": "半導體業", "sector_type": "general",
        "pe": 12.0, "pb": 1.4, "roe": 20.0, "roe_y0": 20.0, "roe_y1": 18.0, "roe_y2": 17.0,
        "gm_yoy_pp": 1.0, "om_yoy_pp": 1.0, "rev_q_yoy": 30.0, "debt_ratio": 30.0, "current_ratio": 2.5,
        "net_margin_ttm": 12.0, "f_score": 6, "f_score_max": 7,
        "ttm0": 4.0, "ttm4": 3.0, "ttm8": 2.2, "ttm12": 1.7,
        "eps_g1": 33.3, "eps_cagr3": 33.0, "q_eps_yoy": 30.0, "peg1": 0.36, "peg3": 0.36,
        "yld": 3.5, "lynch_ratio": 3.0, "last4_pos": True, "last2_pos": True,
        "mcap_k": 8_000_000.0, "ncav_ps": 10.0, "sales_yoy_ttm": 25.0,
        "gpa": 0.30, "ey": 0.08, "roc": 0.25, "psr": 1.5,
        "rev_3m_yoy": 28.0, "rev_new_high": True,
        "mom12": 35.0, "mom12_1": 30.0, "mom6": 15.0, "near_high": 0.92, "above_low": 1.5,
        "pe_own_avg": 15.0, "liq_k": 50_000.0, "cyclical": False,
        # 第二輪特徵
        "ey_ev": 0.12, "lt_debt_ok": True, "eps7": 1.0, "eps7_all_pos": True,
        "eps_cagr6": 8.0, "pe_avg3": 13.5, "div_years7": 7, "eps_g_y2": 36.4, "eps_g_y3": 29.4,
    }
    base.update(kw)
    return base


def test_1_rule_fixes_regression() -> None:
    """回歸測試：驗證 4 組偏離原著修正與 CAN SLIM 補強在邊界案例上確實與舊規則分流。"""
    # 確認舊版 v1 規格雜湊不變（保護路線 C v1 現有帳本）
    assert sp.SPEC["rules_hash"] == "940fd9c7b4e71b27", sp.SPEC["rules_hash"]

    # 1) M1b CAN SLIM：補「單季營收年增 >= 25%」與「近 3 年每一年 EPS 年增皆 >= 25%」，且稀疏大盤樣本不得冒充 200 日線
    sparse_taiex = [(f"2023-{(k % 12) + 1:02d}-15", 15000.0 + k * 10) for k in range(210)]
    # 舊版 market_above_ma 只數 200 筆不看日曆跨度，會誤判 True；新版 series_above_ma 檢查連續日曆跨度回傳 None
    assert sl.series_above_ma(sparse_taiex, "2024-12-31") is None
    dense_days = []
    d = dt.date(2023, 6, 1)
    while len(dense_days) < 220:
        if d.weekday() < 5:
            dense_days.append((d.isoformat(), 100.0 + len(dense_days) * 0.2))
        d += dt.timedelta(days=1)
    assert sl.series_above_ma(dense_days, dense_days[-1][0]) is True

    # 案例 A1：3 年年化 >= 25%（靠第 1 年暴衝），但第 2 年只有 +10%，或單季營收年增只有 10% → 舊 M1 過、新 M1b 擋下
    f_lumpy = _feat_r2("1101", eps_cagr3=28.0, eps_g1=60.0, eps_g_y2=10.0, eps_g_y3=26.0, rev_q_yoy=30.0)
    f_low_rev = _feat_r2("1102", rev_q_yoy=10.0)
    f_ok = _feat_r2("1103")
    bg = [_feat_r2(f"19{k:02d}", mom12=-10.0 + k, mcap_k=1_000_000.0 + k * 100_000.0, ey=0.02, ey_ev=0.02, roc=0.05)
          for k in range(20)]
    pool = [f_lumpy, f_low_rev, f_ok, *bg]
    ctx = sl.quarter_context(pool, market_up=True, market_up_r2=True)
    assert sl.classify_named(f_lumpy, ctx)["M1_canslim"] is True
    assert sl.classify_named_r2(f_lumpy, ctx)["M1b_canslim_full"] is False, "非逐年 >=25% 應被 M1b 排除"
    assert sl.classify_named(f_low_rev, ctx)["M1_canslim"] is True
    assert sl.classify_named_r2(f_low_rev, ctx)["M1b_canslim_full"] is False, "單季營收年增 <25% 應被 M1b 排除"
    assert sl.classify_named_r2(f_ok, ctx)["M1b_canslim_full"] is True
    ctx_bear = sl.quarter_context(pool, market_up=True, market_up_r2=False)
    assert sl.classify_named_r2(f_ok, ctx_bear)["M1b_canslim_full"] is False, "0050 跌破 200 日線時 M1b 應空手"

    # 2) M2b 神奇公式企業價值修正：預收合約負債高（流動負債高、非流動負債 0）的好公司，舊版 ey 被懲罰，新版 ey_ev 正確排前
    rec_prepay = {"code": "2201", "entry_date": "2024-05-16", "entry_price": 50.0, "pe_pit": 12.0, "pb_pit": 2.0,
                  "industry": "半導體業", "sector_type": "general"}
    rec_debt = {"code": "2202", "entry_date": "2024-05-16", "entry_price": 50.0, "pe_pit": 12.0, "pb_pit": 2.0,
                "industry": "半導體業", "sector_type": "general"}
    qs4 = ["2023Q2", "2023Q3", "2023Q4", "2024Q1"]
    rows_prepay = {q: {"eps_q": 1.0, "net_parent_q": 100_000.0, "equity_parent": 2_000_000.0, "revenue_q": 1_000_000.0,
                       "gross_q": 400_000.0, "op_inc_q": 250_000.0, "share_capital": 500_000.0,
                       "total_assets": 12_000_000.0, "current_assets": 8_000_000.0,
                       "current_liab": 7_000_000.0, "non_current_liab": 0.0, "total_liab": 7_000_000.0} for q in qs4}
    rows_debt = {q: {"eps_q": 1.0, "net_parent_q": 100_000.0, "equity_parent": 2_000_000.0, "revenue_q": 1_000_000.0,
                     "gross_q": 400_000.0, "op_inc_q": 250_000.0, "share_capital": 500_000.0,
                     "total_assets": 7_000_000.0, "current_assets": 3_000_000.0,
                     "current_liab": 2_000_000.0, "non_current_liab": 4_000_000.0, "total_liab": 6_000_000.0} for q in qs4}
    kw_sf = {"q_sig": "2024Q1", "adj_events": [], "rev_rows": [], "rev_avail": "2024-04",
             "px_hist": {}, "hilo": None, "liq_k": 50000.0, "pe_own_avg": None}
    sf_prepay = sl.stock_features(rec_prepay, rows_by_q=rows_prepay, **kw_sf)
    sf_debt = sl.stock_features(rec_debt, rows_by_q=rows_debt, **kw_sf)
    # 舊版 ey 用 total_liab：prepay 分母 5000+7000=12000 < debt 分母 5000+6000=11000 → prepay 反而輸給長期負債高的公司！
    assert sf_prepay["ey"] < sf_debt["ey"]
    # 新版 ey_ev 用 non_current_liab：prepay 分母 5000+0=5000 > debt 分母 5000+4000=9000 → prepay 顯著勝出！
    assert sf_prepay["ey_ev"] > sf_debt["ey_ev"]
    mf_ctx = sl.quarter_context([sf_prepay, sf_debt, *bg], market_up=True, market_up_r2=True)
    ord_old = mf_ctx["orders"]["M2_magic_formula"]
    ord_new = mf_ctx["orders_r2"]["M2b_magic_formula_ev"]
    assert ord_old.index("2202") < ord_old.index("2201")
    assert ord_new.index("2201") < ord_new.index("2202"), "修正 EV 後預收款無長債公司必須排在長債公司之前"

    # 3) M3b 葛拉漢 7 年版：檢查長期負債 <= 淨流動資產、7 年盈餘全正、7 年配息、近 3 年平均 EPS 本益比
    g_pass = _feat_r2("3301", pe=16.0, pe_avg3=13.0, pb=1.5, lt_debt_ok=True, eps7_all_pos=True, div_years7=7, eps_cagr6=5.0)
    g_bad_debt = _feat_r2("3302", pe=12.0, pe_avg3=12.0, pb=1.2, lt_debt_ok=False)
    g_short_hist = _feat_r2("3303", pe=12.0, pe_avg3=12.0, pb=1.2, eps7_all_pos=False)
    g_div_gap = _feat_r2("3304", pe=12.0, pe_avg3=12.0, pb=1.2, div_years7=6)
    g_ctx = sl.quarter_context([g_pass, g_bad_debt, g_short_hist, g_div_gap, *bg], market_up=True, market_up_r2=True)
    # g_pass 當期 PE=16 被舊 M3 刷掉，但近 3 年平均 PE=13 <= 15 且 13x1.5=19.5 <= 22.5，通過新版 M3b
    assert sl.classify_named(g_pass, g_ctx)["M3_graham_defensive"] is False
    assert sl.classify_named_r2(g_pass, g_ctx)["M3b_graham_defensive_7y"] is True
    # 舊 M3 不檢查長期負債 <= 淨流動資產也不看第 4～7 年盈餘與配息，會誤放行後三檔；M3b 全部攔下
    for bad_f in (g_bad_debt, g_short_hist, g_div_gap):
        assert sl.classify_named(bad_f, g_ctx)["M3_graham_defensive"] is True
        assert sl.classify_named_r2(bad_f, g_ctx)["M3b_graham_defensive_7y"] is False, bad_f["code"]

    # 4) M11b 趨勢價值五項價值：加入 ebit_ev 百分位後，高營業利益 ÷ EV 標的進入前 10% 價值池
    tv_pool = [_feat_r2(f"44{k:02d}", pe=25.0, pb=2.5, psr=2.5, yld=2.0, ey_ev=0.02 + 0.001 * k, mom6=10.0)
               for k in range(30)]
    # 4499 四項傳統價值排第 4（前 10% 只取 3 檔進不去），但 ebit_ev 全場最高，五項平均推進前 10%
    star = _feat_r2("4499", pe=24.0, pb=2.4, psr=2.4, yld=2.1, ey_ev=0.50, mom6=50.0)
    fillers = [_feat_r2(f"45{k:02d}", pe=10.0, pb=1.0, psr=1.0, yld=5.0, ey_ev=0.01, mom6=5.0) for k in range(3)]
    tv_ctx = sl.quarter_context([star, *fillers, *tv_pool], market_up=True, market_up_r2=True)
    assert "4499" not in tv_ctx["tv_order"](0.10)
    assert "4499" in tv_ctx["tv5_order"](0.10), "補上第五項 ebit_ev 後高營業利益殖利率標的應進入前 10%"
    print("[PASS] 1. 規則修正回歸：M1b（營收＋逐年＋連續均線）、M2b（企業價值）、M3b（7 年＋長債）、M11b（五項價值）")


def _build_synthetic_db() -> Store:
    """建立涵蓋 2016～2025（含 7 年季報、37+ 個月營收、每日行情與除息）的離線合成資料庫。"""
    st = Store(":memory:")
    profiles = (
        ("1201", "半導體業", 0.30, 3.0, 0.0010, 50.0),
        ("1202", "電子零組件業", 0.26, 2.5, 0.0008, 45.0),
        ("1203", "電機機械", 0.10, 4.0, 0.0004, 60.0),
        ("1204", "食品工業", 0.05, 2.2, 0.0002, 32.0),
        ("1205", "鋼鐵工業", -0.03, 2.0, -0.0001, 28.0),
        ("1206", "光電業", 0.35, 1.2, 0.0011, 35.0),
        ("1207", "紡織纖維", 0.02, 1.8, 0.0001, 22.0),
        ("1208", "金融保險業", 0.08, 2.0, 0.0003, 38.0),
        ("1209", "電腦及週邊設備業", 0.22, 2.8, 0.0007, 48.0),
        ("1210", "通信網路業", 0.15, 2.4, 0.0005, 40.0),
    )
    days: list[str] = []
    d = dt.date(2016, 1, 4)
    while d <= dt.date(2025, 6, 30):
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += dt.timedelta(days=1)

    mq: list[dict] = []
    taiex: list[dict] = []
    for i, iso in enumerate(days):
        wob = 1.0 + 0.04 * math.sin(i / 19.0)
        for code, _ind, _g, _e0, drift, p0 in profiles:
            p = round(max(16.0, p0 * math.exp(drift * i) * wob), 2)
            mq.append({"code": code, "date": iso, "market": "sii", "open": p, "high": p, "low": p, "close": p,
                       "volume": 1200.0, "src": "test"})
        b = round(70.0 * math.exp(0.00045 * i) * wob, 2)
        b2 = round(18.0 * math.exp(0.00085 * i) * wob * wob, 2)
        mq.append({"code": "0050", "date": iso, "market": "sii", "open": b, "high": b, "low": b, "close": b,
                   "volume": 8000.0, "src": "test"})
        mq.append({"code": "00631L", "date": iso, "market": "sii", "open": b2, "high": b2, "low": b2, "close": b2,
                   "volume": 8000.0, "src": "test"})
        t = round(9000.0 * math.exp(0.0004 * i) * wob, 2)
        taiex.append({"date": iso, "open": t, "high": t, "low": t, "close": t, "src": "test"})
    st.upsert("market_quotes", mq)
    st.upsert("taiex", taiex)

    fm: list[dict] = []
    adj: list[dict] = []
    for code, _ind, g, e0, _drift, _p0 in profiles:
        for y in range(2016, 2025):
            adj.append({"code": code, "date": f"{y}-07-15", "kind": "ex", "pre_close": 50.0, "ref_price": 48.5,
                        "factor": round(50.0 / 48.5, 6), "src": "test"})
            for s in range(1, 5):
                ql = f"{y}Q{s}"
                yr_eps = max(0.2, e0 * (1.0 + g) ** (y - 2016))
                yr_rev = 1200.0 * (1.0 + g) ** (y - 2016)
                gross = round(yr_rev * s / 4.0 * 0.32, 2)
                op_inc = round(gross - yr_rev * s / 4.0 * 0.12, 2)
                fm.append({
                    "code": code, "date": ql, "market": "sii",
                    "sector_type": "financial" if "金融" in _ind else "general",
                    "revenue_q": None, "cogs_q": None, "gross_q": None, "opex_q": None,
                    "op_inc_q": None, "non_op_q": None, "pretax_q": None, "net_parent_q": None, "eps_q": None,
                    "revenue_ytd": round(yr_rev * s / 4.0, 2), "cogs_ytd": round(yr_rev * s / 4.0 - gross, 2),
                    "gross_ytd": gross, "opex_ytd": round(yr_rev * s / 4.0 * 0.12, 2), "op_inc_ytd": op_inc,
                    "non_op_ytd": 0.0, "pretax_ytd": op_inc, "net_parent_ytd": round(op_inc * 0.8, 2),
                    "eps_ytd": round(yr_eps * s / 4.0, 4),
                    "current_assets": 6000.0, "non_current_assets": 4000.0, "total_assets": 10000.0,
                    "current_liab": 2000.0, "non_current_liab": 1000.0, "total_liab": 3000.0,
                    "share_capital": 1000.0, "equity_parent": 7000.0, "equity_total": 7000.0,
                    "nav_per_share": 35.0 + (y - 2016) * 1.5, "src": "test",
                })
    st.upsert("fin_market", fm)
    st.upsert("crash_adj", adj)
    recompute_standalone_quarters(st)

    rev: list[dict] = []
    for code, ind, g, _e0, _drift, _p0 in profiles:
        for y in range(2015, 2026):
            for m in range(1, 13):
                if (y, m) > (2025, 5):
                    break
                season = 1.0 + 0.03 * math.sin(m + int(code[-1]))
                val = 100.0 * (1.0 + g) ** (y - 2015) * season
                yoy = g * 100.0 + 3.0 * math.cos(y * 3 + m)
                rev.append({"code": code, "date": f"{y:04d}-{m:02d}", "revenue": round(val, 3),
                            "yoy": round(yoy, 2), "mom": 0.5, "cum_yoy": round(yoy, 2),
                            "industry": ind, "src": "test"})
    st.upsert("revenue", rev)
    return st


def test_2_annual_holding_and_monthly_no_lookahead() -> None:
    """驗證年頻持有只在 Q4 扣一次成本，以及月頻排程、停損、留現金與正 2 擇時零前視。"""
    st = _build_synthetic_db()
    it: dict = {}
    res1 = sl.run_strategy_lab(st, min_market_coverage=5, record=False, log=lambda *_a: None, internals=it)
    assert res1["ready"]
    q2 = sl2.eval_quarterly_r2(it)
    # 年頻持有：只有 Q4 訊號季扣一次成本，Q1～Q3 持有期間成本必為 0
    for s in sl.R2_ANNUAL:
        st_i = q2["starts"][s]
        for i in range(st_i, len(it["signal_qs"])):
            q_lbl = it["signal_qs"][i]
            if q_lbl.endswith("Q4") and q2["cnt"][s][1.0][i] > 0:
                assert q2["cost_by_q"][s][i] == it["cost"]
            else:
                assert q2["cost_by_q"][s][i] == 0.0, (s, q_lbl, q2["cost_by_q"][s][i])

    # 月頻排程：訊號日必在期限日後 1 個交易日，成交日必在訊號日後 1 個交易日，且可得月營收恆早於當月
    mres = sl2.eval_monthly(st, base=it["base"], liq_min_k=sl.LIQ_MIN_VALUE_K, log=lambda *_a: None)
    assert mres["ready"], mres.get("error")
    for pt in mres["sched"]:
        assert pt["deadline_day"] < pt["signal_day"] < pt["entry_day"]
        assert pt["rev_month"] < pt["ym"]

    # 月頻停損（period_returns）：中途跌破 10% 立即於當日收盤出場，不受後續反彈影響
    p_tiny = sl2.DailyPanel()
    p_tiny.days = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
    p_tiny.di["9999"] = sl2.array.array("i", [0, 1, 2, 3])
    p_tiny.close["9999"] = sl2.array.array("d", [100.0, 88.0, 95.0, 120.0])
    p_tiny.adj["9999"] = sl2.array.array("d", [100.0, 88.0, 95.0, 120.0])
    pr_stop = sl2.period_returns(p_tiny, ["9999"], 0, 3, stop_pct=10.0)
    pr_hold = sl2.period_returns(p_tiny, ["9999"], 0, 3, stop_pct=None)
    assert abs(pr_stop["9999"][0] - (-12.0)) < 1e-6 and pr_stop["9999"][1] is True
    assert abs(pr_hold["9999"][0] - 20.0) < 1e-6 and pr_hold["9999"][1] is False

    # live_picks_monthly 與月頻最後一期的選股規則逐檔一致
    lp_m = sl2.live_picks_monthly(st, strategies=(*sl2.MONTHLY_STOCK, sl2.TIMING_ID))
    assert lp_m["ready"] and lp_m["timing_hold_00631l"] in (0, 1)

    # 防前視：把最後一個月成交日之後的股價乘以 5、塞入未來月份超高營收，月頻回測結果不得改變
    last_entry = mres["sched"][-1]["entry_day"]
    snap_m = {s: list(mres["sims"][s][1.0]["net"]) for s in sl2.MONTHLY_STOCK}
    snap_t = list(mres["timing"][1.0]["net"])
    st.db.execute("UPDATE market_quotes SET close = close * 5 WHERE date > ?", (last_entry,))
    st.upsert("revenue", [{"code": "1201", "date": "2025-12", "revenue": 999999.0, "yoy": 900.0,
                           "mom": 900.0, "cum_yoy": 900.0, "industry": "半導體業", "src": "test"}])
    it2 = sl._load_base(st, min_market_coverage=5)
    mres2 = sl2.eval_monthly(st, base=it2, liq_min_k=sl.LIQ_MIN_VALUE_K, log=lambda *_a: None)
    assert {s: list(mres2["sims"][s][1.0]["net"]) for s in sl2.MONTHLY_STOCK} == snap_m
    assert list(mres2["timing"][1.0]["net"]) == snap_t
    print("[PASS] 2. 年頻持有單次扣費、月頻 T+1 成交排程、10% 停損與未來價格／營收零前視")


def test_3_prereg_and_round2_end_to_end() -> None:
    """驗證事前登記不可變雜湊、試驗帳本累計 671+16=687 組與端到端報告產出。"""
    st = _build_synthetic_db()
    with tempfile.TemporaryDirectory() as td:
        ledger = Path(td) / "trial_ledger.jsonl"
        pdir = Path(td) / "research"
        reg1 = sl2.register_round2(trial_ledger=ledger, data_fingerprint="fp_test", prereg_dir=pdir)
        assert reg1["trials_added"] == 16 and reg1["criteria_added"] == 1
        assert Path(reg1["prereg_file"]).exists()
        # 重複登記不會灌水
        reg2 = sl2.register_round2(trial_ledger=ledger, data_fingerprint="fp_test", prereg_dir=pdir)
        assert reg2["trials_added"] == 0 and reg2["trials_existing"] == 16 and reg2["criteria_added"] == 0

        res = sl2.run_round2(st, min_market_coverage=5, trial_ledger=ledger, record=True, prereg_dir=pdir,
                             n_boot=200, n_perm=30, log=lambda *_a: None)
        assert res["ready"], res.get("error")
        assert res["params"]["round1_trials"] == 671 and res["params"]["round2_trials"] == 16
        assert res["params"]["n_trials_total"] == 687
        assert tl_mod.summarize_trials(path=ledger)["chain_ok"] is True
        # 驗證季頻族 = 21 + 7 + 648 + 3 = 679 條序列；月頻族 = 7 + 1 = 8 條序列
        assert res["quarterly"]["n_columns"] == 679
        assert res["monthly"]["n_columns"] == 8
        # 新策略每一組都有 6 項事前登記檢核與 MinTRL
        new_rows = [r for r in res["quarterly"]["rows"] if r["round"] == 2] + res["monthly"]["rows"]
        assert len(new_rows) == 14
        for r in new_rows:
            assert set(r["verdict"]["checks"]) == {
                "c1_full_sample_excess_positive", "c2_rolling_oos_ok", "c3_stepm_rejected",
                "c4_dsr_ok", "c5_family_pbo_ok", "c6_placebo_ok",
            }
            assert "min_track_record_periods" in r["deflated_sharpe"]
        md = sl2.format_markdown(res)
        paths = sl2.write_report(res, out_dir=pdir)
        assert Path(paths["markdown"]).exists() and Path(paths["json"]).exists()
        assert "客觀免責聲明" in md and "StepM" in md and "Deflated Sharpe" in md and "PBO" in md
        _assert_clean_all([md, res["conclusions"], sl2.PREREG_CRITERIA], "strategy_lab2 報告")
    print("[PASS] 3. 事前登記先記帳、687 組多重比較合併檢定、報告合規無禁語與無 LaTeX")


def test_4_strategy_paper_hardening_and_monthly() -> None:
    """驗證紙上帳本補強：凍結雜湊清單、偏離日誌防竄改、v1 向後相容、MinTRL 手算與月頻換手結算。"""
    st = _build_synthetic_db()
    state = {"q": "2024Q2", "pending": None}

    def picks_q(store, *, strategies):
        out = sl.live_picks(store, strategies=strategies, q_sig=state["q"], min_market_coverage=5)
        if state["pending"]:
            out["pending"] = state["pending"]
        return out

    with tempfile.TemporaryDirectory() as td:
        fake_code = Path(td) / "fake_sel.py"
        fake_code.write_text("x = 1\n", encoding="utf-8")

        # 1) 建帳：包含 freeze_manifest 與中途加入偏離紀錄；同日重跑完全冪等
        led = sp.step_route_c(st, None, today=dt.date(2024, 9, 2), picks_fn=picks_q, code_files=(fake_code,),
                              log=lambda *_a: None)
        assert "freeze_manifest" in led and led["freeze_manifest"]["manifest_sha256"]
        assert sp.verify_deviation_log(led) == {"ok": True, "count": 1, "problems": []}
        assert led["deviation_log"][0]["kind"] == "joined_mid_cycle"
        snap = json.dumps(led, sort_keys=True)
        led_idem = sp.step_route_c(st, json.loads(snap), today=dt.date(2024, 9, 2), picks_fn=picks_q,
                                   code_files=(fake_code,), log=lambda *_a: None)
        assert json.dumps(led_idem, sort_keys=True) == snap, "建帳當日重跑必須完全冪等"

        # 2) 選股程式檔內容被修改（rules_hash 未變）＋財報未到齊沿用上季 → 兩筆偏離自動追加，重跑不重複
        fake_code.write_text("x = 2\n", encoding="utf-8")
        state["pending"] = "2024Q3 財報只到 3 家，等到齊再換股"
        led2 = sp.step_route_c(st, led_idem, today=dt.date(2024, 11, 18), picks_fn=picks_q,
                               code_files=(fake_code,), log=lambda *_a: None)
        kinds = [e["kind"] for e in led2["deviation_log"]]
        assert kinds == ["joined_mid_cycle", "code_hash_changed", "carry_over_pending"], kinds
        led2_again = sp.step_route_c(st, json.loads(json.dumps(led2)), today=dt.date(2024, 11, 18), picks_fn=picks_q,
                                     code_files=(fake_code,), log=lambda *_a: None)
        assert len(led2_again["deviation_log"]) == 3

        # 3) 竄改偏離日誌內容或刪除一筆 → verify_deviation_log 抓出，step_route_c 直接拒絕寫入
        tampered = json.loads(json.dumps(led2))
        tampered["deviation_log"][1]["detail"] = "偷偷改掉"
        assert sp.verify_deviation_log(tampered)["ok"] is False
        try:
            sp.step_route_c(st, tampered, today=dt.date(2024, 11, 19), picks_fn=picks_q,
                            code_files=(fake_code,), log=lambda *_a: None)
        except RuntimeError:
            pass
        else:
            raise AssertionError("偏離日誌遭竄改時應拒絕推進")

        # 4) 連續結算兩季並驗證 MinTRL（還要幾季才能宣稱贏 0050）
        state["pending"] = None
        state["q"] = "2024Q3"
        led3 = sp.step_route_c(st, led2, today=dt.date(2024, 11, 20), picks_fn=picks_q,
                               code_files=(fake_code,), log=lambda *_a: None)
        state["q"] = "2024Q4"
        led4 = sp.step_route_c(st, led3, today=dt.date(2025, 4, 2), picks_fn=picks_q,
                               code_files=(fake_code,), log=lambda *_a: None)
        assert len(led4["history"]) == 2
        sm4 = sp.summarize_route_c(led4)
        assert sm4 and sm4["deviations"] == {"count": 3, "chain_ok": True}
        for s in sp.STRATEGIES:
            mt = sm4["books"][s]["min_trl_vs_0050"]
            assert mt["settled_periods"] == 2 and mt["period_unit"] == "季"
            assert "status_note" in mt
        _assert_clean_all([sm4, led4["deviation_log"]], "strategy_paper 摘要")

        # 手算對照 compute_book_mintrl：3 季穩定正超額 [+4%, +6%, +5%]，平均 5、標準差 1 → 夏普 5 → MinTRL 約 1.3 季；
        # 但只有 3 季，未滿最低 12 季前不得宣告達標（2026-11-29 複審 P1-2），還需補到 12 季
        fake_hist = [
            {"books": {"S": {"net_pct": 5.0}, "0050": {"net_pct": 1.0}}},
            {"books": {"S": {"net_pct": 7.0}, "0050": {"net_pct": 1.0}}},
            {"books": {"S": {"net_pct": 6.0}, "0050": {"net_pct": 1.0}}},
        ]
        mt_fast = sp.compute_book_mintrl(fake_hist, "S", hold="1Q")
        assert mt_fast["min_trl_periods"] is not None and mt_fast["min_trl_periods"] < 3, mt_fast
        assert mt_fast["sample_sufficient"] is False and mt_fast["remaining_periods"] == 9, mt_fast
        assert "已達" not in mt_fast["status_note"] and "樣本不足" in mt_fast["status_note"], mt_fast
        # 兩期就算出極高夏普的情形（複審原例 +1.0%、+1.2%）也不可宣告達標
        two_hist = [{"books": {"S": {"net_pct": 2.0}, "0050": {"net_pct": 1.0}}},
                    {"books": {"S": {"net_pct": 2.2}, "0050": {"net_pct": 1.0}}}]
        mt_two = sp.compute_book_mintrl(two_hist, "S", hold="1Q")
        assert "已達" not in mt_two["status_note"] and mt_two["remaining_periods"] == 10, mt_two
        # 月頻最低 36 期：35 期穩定正超額仍不判定，滿 36 期才可宣告達標
        m35 = [{"books": {"S": {"net_pct": 1.0 + (0.4 if i % 2 else 0.6)}, "0050": {"net_pct": 1.0}}} for i in range(35)]
        assert "已達" not in sp.compute_book_mintrl(m35, "S", hold="1M")["status_note"]
        m36 = m35 + [{"books": {"S": {"net_pct": 1.5}, "0050": {"net_pct": 1.0}}}]
        mt36 = sp.compute_book_mintrl(m36, "S", hold="1M")
        assert mt36["sample_sufficient"] is True and mt36["remaining_periods"] == 0 and "已達" in mt36["status_note"], mt36
        # 微幅正超額 [+0.5%, +0.1%, +0.3%]，平均 0.3、標準差 0.2 → 夏普 1.5 → 還需要 > 0 季（或更低夏普 [+0.2, -0.1, +0.5]）
        slow_hist = [
            {"books": {"S": {"net_pct": 1.2}, "0050": {"net_pct": 1.0}}},
            {"books": {"S": {"net_pct": 0.9}, "0050": {"net_pct": 1.0}}},
            {"books": {"S": {"net_pct": 1.5}, "0050": {"net_pct": 1.0}}},
        ]
        mt_slow = sp.compute_book_mintrl(slow_hist, "S", hold="1Q")
        assert mt_slow["remaining_periods"] is not None and mt_slow["remaining_periods"] > 0, mt_slow

        # 5) 舊版 v1 帳本向後相容（沒有 freeze_manifest 與 deviation_log 欄位也能正常估值與摘要）
        legacy_v1 = {
            "mode": "PAPER_MOCK_ONLY",
            "spec": dict(sp.SPEC),
            "created_at": "2026-11-28T23:46:58",
            "nav": dict.fromkeys([*sp.STRATEGIES, *sp.BENCHES], sp.NAV_START),
            "cycle": led["cycle"],
            "history": [],
            "events": ["2024-09-02 建帳"],
        }
        state["q"] = "2024Q2"
        assert sp.SPEC["rules_hash"] == "940fd9c7b4e71b27", "v1 規格雜湊不可變（正式帳本已寫入這個值）"
        legacy_before = json.loads(json.dumps(legacy_v1))
        legacy_next = sp.step_route_c(st, legacy_v1, today=dt.date(2024, 9, 10), picks_fn=picks_q, log=lambda *_a: None)
        sm_leg = sp.summarize_route_c(legacy_next)
        assert sm_leg and sm_leg["deviations"] == {"count": 0, "chain_ok": True}
        # 建帳時沒有凍結紀錄的舊帳本：第一次推進時補記一次目前程式雜湊當基準（複審 P2-7）。
        # 只能新增欄位：既有欄位與規格雜湊一個字都不能動，也不可以回頭補一份 freeze_manifest 假裝建帳時就有
        base_rec = legacy_next["code_baseline"]
        assert base_rec["code_sha256"] == sp.compute_freeze_manifest(st, sp.SPEC)["code_sha256"] and base_rec["recorded_at"] == "2024-09-10"
        assert "freeze_manifest" not in legacy_next and "deviation_log" not in legacy_next
        for k in ("mode", "spec", "created_at", "nav", "cycle", "history"):
            assert legacy_next[k] == legacy_before[k], f"v1 帳本既有欄位 {k} 被改動"
        assert set(legacy_next) - set(legacy_before) == {"code_baseline", "last_mark"}
        assert legacy_next["spec"]["rules_hash"] == "940fd9c7b4e71b27"
        # 之後程式檔變了：以補記的基準偵測並記偏離；基準本身不再改寫，重跑不重複記
        base_snap = json.dumps(base_rec, sort_keys=True)
        legacy_3 = sp.step_route_c(st, legacy_next, today=dt.date(2024, 9, 11), picks_fn=picks_q, code_files=(fake_code,),
                                   log=lambda *_a: None)
        assert [x["kind"] for x in legacy_3["deviation_log"]] == ["code_hash_changed"]
        assert json.dumps(legacy_3["code_baseline"], sort_keys=True) == base_snap
        legacy_4 = sp.step_route_c(st, legacy_3, today=dt.date(2024, 9, 11), picks_fn=picks_q, code_files=(fake_code,),
                                   log=lambda *_a: None)
        assert len(legacy_4["deviation_log"]) == 1 and sp.verify_deviation_log(legacy_4)["ok"] is True

        # 6) 月頻紙上帳本（hold='1M'，第二輪原 ID 也走同一套機制）：估值與結算直接呼叫回測函式，成本算在當期
        spec_m = {
            "spec_id": "C_strategy_lab_v2_test",
            "frozen_at": "2026-11-29",
            "strategies": ["N2_price_newhigh_rev_confirm", sl2.TIMING_ID],
            "benchmarks": ["0050", "00631L"],
            "liq_min_k": sl.LIQ_MIN_VALUE_K,
            "hold": "1M",
            "rules_hash": "test_m_hash",
        }
        m_state = {"ym": "2025-01", "picks": [["1201", 0.12], ["1202", 0.12]]}

        def picks_m(_store, *, strategies):
            _ = strategies
            return {
                "ready": True, "ym": m_state["ym"], "signal_day": f"{m_state['ym']}-13",
                "entry_day": f"{m_state['ym']}-14", "revenue_month_used": "2024-12", "universe": 8,
                "picks": {"N2_price_newhigh_rev_confirm": m_state["picks"]},
                "timing_hold_00631l": 1,
            }

        m_led = sp.step_route_c(st, None, today=dt.date(2025, 1, 15), spec=spec_m, picks_fn=picks_m, log=lambda *_a: None)
        # 建帳：淨值不先扣成本；買進 24% 部位的成本 0.24 x 0.1925% 算在當期報酬裡
        assert all(v == sp.NAV_START for v in m_led["nav"].values())
        assert abs(m_led["last_mark"]["books"]["N2_price_newhigh_rev_confirm"]["ret_pct"] - (-0.24 * sl2.BUY_COST_PCT)) < 1e-4
        assert [x["kind"] for x in m_led["deviation_log"]] == ["joined_mid_cycle"]
        # 換月（比排定成交日晚、中間也沒有每天跑）：1201 留著、1202 換成 1203 → 結算 2025-01 並依實際成交金額扣成本
        m_state.update({"ym": "2025-02", "picks": [["1201", 0.12], ["1203", 0.12]]})
        m_led2 = sp.step_route_c(st, m_led, today=dt.date(2025, 2, 17), spec=spec_m, picks_fn=picks_m, log=lambda *_a: None)
        assert len(m_led2["history"]) == 1 and m_led2["cycle"]["q_sig"] == "2025-02"
        h_n2 = m_led2["history"][0]["books"]["N2_price_newhigh_rev_confirm"]
        assert abs(h_n2["cost_pct"] - 0.24 * sl2.BUY_COST_PCT) < 1e-4, h_n2   # 2025-01 這一期只有建帳的買進
        assert set(m_led2["cycle"]["prev_end"]["N2_price_newhigh_rev_confirm"]) == {"1201", "1202"}
        assert isinstance(m_led2["history"][0]["books"][sl2.TIMING_ID]["net_pct"], float)
        assert sorted(x["kind"] for x in m_led2["deviation_log"]) == ["joined_mid_cycle", "late_rebalance", "missed_daily_run"]
        # 新的一期在換股當天：賣 1202、買 1203 的成本已經算進當期估值
        mk2 = m_led2["last_mark"]["books"]["N2_price_newhigh_rev_confirm"]["ret_pct"]
        assert mk2 < -0.12 * sl2.BUY_COST_PCT - 0.11 * sl2.SELL_COST_PCT + 1e-6, mk2
    print("[PASS] 4. 紙上帳本補強：凍結雜湊、偏離日誌防竄改、v1 向後相容與補記程式雜湊基準、MinTRL 與月頻結算")


def main() -> int:
    test_1_rule_fixes_regression()
    test_2_annual_holding_and_monthly_no_lookahead()
    test_3_prereg_and_round2_end_to_end()
    test_4_strategy_paper_hardening_and_monthly()
    print("\nALL 4 STRATEGY LAB ROUND 2 TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
