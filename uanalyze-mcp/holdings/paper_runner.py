"""路線 A（每日收盤）＋ 路線 B1（每月 10～11 日）＋ 路線 C（季頻）自動化本地紙上模擬追蹤調度器（純 Mock，嚴禁實盤下單）。

用途：
1. 路線 A（`0050` / `00631L` 雙核混搭 `HYBRID_Fix_Dyn`＋極簡固定 `BM1_50_50_Band5`）：
   - 透過 `MarketSource` 增量同步近 12 個月官方 `0050`、`00631L` 日 K（過去月份永久快取，平日僅抓當月 2 次請求）與當年除權息／分割表至 `market.db`。
   - 強制通過 `data_integrity.scan_price_series` 與 `leveraged_pair_check(0050, 00631L, leverage=2.0)` 殘差防呆閘門。
   - 計算 15 條均線（MA 60/80/100/120/150 × 帶寬 0%/1%/2%）施密特遲滯多頭投票、每週最後交易日三階遲滯切換，
     並以「T 日收盤訊號 → T+1 收盤成交、25 bps 摩擦、漲跌停順延、現金恆 >= 0」滾動更新本地紙上帳本
     `private/data/paper_ledgers/route_a_ledger.json`（同日重跑冪等）。
2. 路線 B1（`B1_S5c_Frozen_v1` 凍結規格＋官方處置股禁新買濾網）：
   - 依官方交易日曆自動判斷當日是否為次月 10 日（遇假日順延）之訊號日 `T_sig` 或次交易日 `T_exec`；
   - 命中 `T_sig` 自動執行 `sync-month` → `signal`；命中 `T_exec` 自動執行 `sync-month` → `settle`（並自動傳入同期官方 `0050` 含息報酬）；
   - 其餘交易日保持靜默觀察，避免誤觸提前調倉。
3. 路線 C（`C_strategy_lab_v1` 凍結規格，2026-11-28 起）：strategy_lab 實證中扣費後年化高於含息 0050 的
   「台股月營收創新高動能」與「歐夏尼西趨勢價值（近似）」季頻等權紙上帳本，對照含息 0050 與正 2
   （`holdings/strategy_paper.py`，帳本 `private/data/paper_ledgers/route_c_strategy_lab.json`）。
4. 路線 C v2（`C_strategy_lab_v2_n2_monthly` 凍結規格，2026-12-08 起）：第三輪 2014 年前保留期唯一 A 級策略
   `N2_price_newhigh_rev_confirm_fx`（股價創新高加營收確認・成交可行性口徑）之純本機月頻紙上帳本，
   採「收盤漲停買不到留現金、跌停賣不掉順延」與歷史預期 7 折紀律追蹤至少 6 個月
   （帳本 `private/data/paper_ledgers/route_c_v2_strategy_lab.json`）。

用法（於 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.paper_runner              # 每日收盤自動跑路線 A ＋ 檢查路線 B1 是否到換股日
  python -X utf8 -m holdings.paper_runner --status     # 零網路顯示路線 A 與 B1 最新紙上追蹤摘要
  python -X utf8 -m holdings.paper_runner --no-sync    # 不連網，僅以本機現有資料計算最新燈號
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import tempfile
import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any

from .data_integrity import leveraged_pair_check, load_ev_factors, scan_price_series
from .portfolio import PRIVATE
from .sources import MarketSource, PublicDataError
from .stat_guard import build_negative_expectancy_alert, evaluate_return_series
from .store import Store
from .strategy_lab21 import EXEC_RULE as _R21_EXEC_RULE
from .strategy_lab21 import META_FX as _R21_META_FX
from .strategy_paper import (
    ROUTE_C_LEDGER,
    ROUTE_C_V2_LEDGER,
    run_route_c,
    summarize_route_c,
)
from .trial_ledger import params_hash

LEDGER_DIR = PRIVATE / "data" / "paper_ledgers"
ROUTE_A_LEDGER = LEDGER_DIR / "route_a_ledger.json"
ROUTE_B1_SCRIPT = PRIVATE / "research" / "route_b1_monthly" / "paper_tracker.py"
ROUTE_B1_LEDGER = PRIVATE / "research" / "route_b1_monthly" / "paper_ledger" / "b1_s5c_ledger.json"

ROUTE_C_V2_STRATEGY = "N2_price_newhigh_rev_confirm_fx"
# 路線 C v2 凍結規格（嚴禁事後修改；調整規則必須換 spec_id 另開帳本）
SPEC_ROUTE_C_V2: dict[str, Any] = {
    "spec_id": "C_strategy_lab_v2_n2_monthly",
    "frozen_at": "2026-12-08",
    "strategies": [ROUTE_C_V2_STRATEGY],
    "benchmarks": ["0050", "00631L"],
    "hold": "1M",
    "picks_module": "holdings.strategy_lab21:live_picks_fx",
    "stop_pct": {},
    "exec_rule": list(_R21_EXEC_RULE),
    "expectancy_discount": 0.70,
    "min_oos_months": 6,
    "source_report": "private/research/strategy_lab_r3_holdout_v2_20261207_run1.md",
}
SPEC_ROUTE_C_V2["rules_hash"] = params_hash({
    **{k: v for k, v in SPEC_ROUTE_C_V2.items() if k != "source_report"},
    ROUTE_C_V2_STRATEGY: _R21_META_FX[ROUTE_C_V2_STRATEGY]["desc"],
})

ENSEMBLE_MAS = (60, 80, 100, 120, 150)
ENSEMBLE_BANDS = (0.00, 0.01, 0.02)

DISCLAIMER = (
    "※ 客觀免責聲明：本系統輸出僅屬公開資料之量化模型紀錄與本地紙上模擬帳本（PAPER_MOCK_ONLY），"
    "絕不觸發任何實盤委託，亦不構成對任何有價證券或 ETF 之投資建議。"
)


def _month_starts(today: dt.date, n: int) -> list[dt.date]:
    out, y, m = [], today.year, today.month
    for _ in range(n):
        out.append(dt.date(y, m, 1))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out[::-1]


def sync_route_a_etf_prices(
    store: Store,
    src: MarketSource,
    today: dt.date,
    *,
    months: int = 12,
    log=print,
) -> dict[str, Any]:
    """增量同步 0050 與 00631L 最近 N 個月官方日 K 及當年除權息／ETF 分割係數至 market.db。"""
    counts: dict[str, int] = {}
    cur_ym = today.strftime("%Y-%m")
    prev_m_ym = (today.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
    for code in ("0050", "00631L"):
        have = {r["date"][:7] for r in store.series("prices", code, months * 24 + 40)}
        n_added = 0
        for m0 in _month_starts(today, months):
            ym = m0.strftime("%Y-%m")
            if ym in have and ym not in (cur_ym, prev_m_ym):
                continue
            rows = src.stock_month(code, "sii", m0)
            if rows:
                n_added += store.upsert("prices", rows)
        counts[code] = n_added

    # 同步當年與前一年上市除權息與 ETF 分割（防 0050 除息或 00631L 分割漏係數）
    adj_added = 0
    y_start = dt.date(today.year - 1, 1, 1)
    try:
        ex_rows = [r for r in src.exright_range("sii", y_start, today) if r["code"] in ("0050", "00631L")]
        sp_rows = [r for r in src.split_range("sii", y_start, today) if r["code"] in ("0050", "00631L")]
        if ex_rows:
            adj_added += store.upsert("crash_adj", ex_rows)
        if sp_rows:
            adj_added += store.upsert("crash_adj", sp_rows)
    except PublicDataError as e:
        log(f"[paper_runner] 0050/00631L 還原表同步略過：{e}")

    log(f"[paper_runner] 路線 A ETF 官方價同步完成：0050={counts['0050']} 筆、00631L={counts['00631L']} 筆、還原事件={adj_added} 筆")
    return {"prices_upserted": counts, "adj_upserted": adj_added}


def schmitt_trend_list(prices: list[float], ma: list[float | None], band: float) -> list[float]:
    """施密特雙門檻遲滯帶：> MA*(1+band) 轉 1.0，< MA*(1-band) 轉 0.0，其餘維持狀態。"""
    out: list[float] = []
    state = 1.0
    for p, m in zip(prices, ma):
        if m is not None and m > 0:
            if p > m * (1.0 + band):
                state = 1.0
            elif p < m * (1.0 - band):
                state = 0.0
        out.append(state)
    return out


def compute_route_a_signals(
    rows_0050: list[dict[str, Any]],
    rows_631l: list[dict[str, Any]],
    *,
    ev_0050: dict[str, float] | None = None,
    ev_631l: dict[str, float] | None = None,
) -> dict[str, Any]:
    """離線純計算：先跑殘差與跳空防呆閘門，再計算 15 均線多頭投票與三階遲滯目標權重。"""
    ev_0050 = ev_0050 or {}
    ev_631l = ev_631l or {}
    r50 = sorted((r for r in rows_0050 if r.get("close") and r["close"] > 0), key=lambda x: x["date"])
    r63 = sorted((r for r in rows_631l if r.get("close") and r["close"] > 0), key=lambda x: x["date"])
    if len(r50) < 160 or len(r63) < 60:
        return {"ok": False, "reason": f"樣本不足以計算 MA150（0050={len(r50)} 日、00631L={len(r63)} 日）"}

    g50 = scan_price_series(r50, code="0050", ev_factor=ev_0050, limit_multiplier=1.0)
    g63 = scan_price_series(r63, code="00631L", ev_factor=ev_631l, limit_multiplier=2.0)
    pair = leveraged_pair_check(
        r50, r63, leverage=2.0, base_code="0050", lev_code="00631L",
        base_ev_factor=ev_0050, lev_ev_factor=ev_631l,
    )
    if g50["status"] == "block" or g63["status"] == "block" or pair["status"] == "block":
        return {
            "ok": False,
            "reason": "資料完整性或 00631L vs 2x 0050 殘差防呆閘門未通過，禁止產生紙上訊號",
            "gates": {"0050": g50["status"], "00631L": g63["status"], "pair": pair},
        }

    def _tr_map(rows: list[dict[str, Any]], ev: dict[str, float]) -> dict[str, dict[str, Any]]:
        ev_items = sorted((k, float(v)) for k, v in ev.items() if v is not None)
        out: dict[str, dict[str, Any]] = {}
        tr = 1.0
        prev_c: float | None = None
        prev_d: str | None = None
        for r in rows:
            d = r["date"]
            c = float(r["close"])
            hi = float(r["high"]) if r.get("high") else c
            lo = float(r["low"]) if r.get("low") else c
            day_ret = 0.0
            if prev_c is not None and prev_d is not None:
                f = 1.0
                for ed, fv in ev_items:
                    if prev_d < ed <= d:
                        f *= fv
                day_ret = c * f / prev_c - 1.0
                tr *= 1.0 + day_ret
            out[d] = {"date": d, "raw_c": c, "raw_h": hi, "raw_l": lo, "tr_c": tr, "day_ret": day_ret}
            prev_c, prev_d = c, d
        return out

    m50 = _tr_map(r50, ev_0050)
    m63 = _tr_map(r63, ev_631l)
    common = sorted(set(m50) & set(m63))
    if len(common) < 160:
        return {"ok": False, "reason": f"0050 與 00631L 重疊交易日僅 {len(common)} 日（< 160）"}

    c50 = [m50[d]["tr_c"] for d in common]
    n = len(common)

    # 計算 15 條均線投票
    votes_sum = [0.0] * n
    ma_breakdown: list[dict[str, Any]] = []
    for win in ENSEMBLE_MAS:
        ma_vals: list[float | None] = [None] * n
        run_s = 0.0
        for i, v in enumerate(c50):
            run_s += v
            if i >= win:
                run_s -= c50[i - win]
            if i >= win - 1:
                ma_vals[i] = run_s / win
        b_votes = []
        for b in ENSEMBLE_BANDS:
            st_arr = schmitt_trend_list(c50, ma_vals, b)
            for i in range(n):
                votes_sum[i] += st_arr[i]
            b_votes.append(int(st_arr[-1]))
        ma_last = ma_vals[-1]
        dist_pct = round((c50[-1] / ma_last - 1.0) * 100.0, 2) if ma_last else None
        ma_breakdown.append({"ma": win, "dist_pct": dist_pct, "votes_0_1_2pct": b_votes})

    vote = [v / (len(ENSEMBLE_MAS) * len(ENSEMBLE_BANDS)) for v in votes_sum]

    # 週頻三階施密特遲滯（僅於每週最後一個交易日評估狀態切換）
    iso_weeks = [dt.date.fromisoformat(d).isocalendar()[:2] for d in common]
    is_week_end = [False] * n
    for i in range(n - 1):
        if iso_weeks[i] != iso_weeks[i + 1]:
            is_week_end[i] = True
    # 僅當最新一日正好為週五（weekday == 4）才於當日收盤評估週頻切換，
    # 避免週一～週四執行每日追蹤時把今日誤當週最後一日而提前觸發切換。
    if dt.date.fromisoformat(common[-1]).weekday() == 4:
        is_week_end[-1] = True

    levels = (0.5, 1.5, 2.0)
    tier = 2
    exp_weekly: list[float] = []
    for i in range(n):
        if is_week_end[i]:
            v = vote[i]
            if tier == 2:
                if v <= 0.25:
                    tier = 0
                elif v <= 0.55:
                    tier = 1
            elif tier == 1:
                if v >= 0.75:
                    tier = 2
                elif v <= 0.25:
                    tier = 0
            else:
                if v >= 0.75:
                    tier = 2
                elif v >= 0.45:
                    tier = 1
        exp_weekly.append(levels[tier])

    def _exp_to_w(e: float) -> tuple[float, float]:
        return (round(e - 1.0, 4), round(2.0 - e, 4)) if e > 1.0 else (0.0, round(e, 4))

    w63_dyn, w50_dyn = _exp_to_w(exp_weekly[-1])
    w63_dyn_prev, w50_dyn_prev = _exp_to_w(exp_weekly[-2])

    # HYBRID_Fix_Dyn：50% 固定 1.5x（25% 00631L + 25% 0050）＋ 50% 週頻三階遲滯
    w63_hyb = round(0.25 + 0.50 * w63_dyn, 4)
    w50_hyb = round(0.25 + 0.50 * w50_dyn, 4)
    w63_hyb_prev = round(0.25 + 0.50 * w63_dyn_prev, 4)
    w50_hyb_prev = round(0.25 + 0.50 * w50_dyn_prev, 4)

    last_d = common[-1]
    q50, q63 = m50[last_d], m63[last_d]
    lock_up_50 = bool(q50["day_ret"] >= 0.094 and q50["raw_c"] >= q50["raw_h"] * 0.999)
    lock_dn_50 = bool(q50["day_ret"] <= -0.094 and q50["raw_c"] <= q50["raw_l"] * 1.001)
    lock_up_63 = bool(q63["day_ret"] >= 0.190 and q63["raw_c"] >= q63["raw_h"] * 0.999)
    lock_dn_63 = bool(q63["day_ret"] <= -0.190 and q63["raw_c"] <= q63["raw_l"] * 1.001)

    v_now = vote[-1]
    regime = "多頭擴張體制" if v_now >= 0.75 else ("空頭防禦體制" if v_now <= 0.25 else "震盪緩衝體制")
    return {
        "ok": True,
        "as_of_date": last_d,
        "gates": {"0050": g50["status"], "00631L": g63["status"], "pair": pair["status"], "pair_corr": pair["corr"]},
        "prices": {
            "0050_raw_c": q50["raw_c"],
            "0050_tr_c": round(q50["tr_c"], 6),
            "0050_day_ret_pct": round(q50["day_ret"] * 100.0, 2),
            "00631L_raw_c": q63["raw_c"],
            "00631L_tr_c": round(q63["tr_c"], 6),
            "00631L_day_ret_pct": round(q63["day_ret"] * 100.0, 2),
        },
        "locks": {
            "0050_up": lock_up_50, "0050_dn": lock_dn_50,
            "00631L_up": lock_up_63, "00631L_dn": lock_dn_63,
        },
        "ensemble_vote": round(v_now, 4),
        "ensemble_votes_of_15": round(v_now * 15),
        "regime_label": regime,
        "ma_breakdown": ma_breakdown,
        "targets": {
            "HYBRID_Fix_Dyn": {
                "w_00631L": w63_hyb,
                "w_0050": w50_hyb,
                "w_cash": round(max(0.0, 1.0 - w63_hyb - w50_hyb), 4),
                "exposure": round(2.0 * w63_hyb + w50_hyb, 3),
                "changed_today": abs(w63_hyb - w63_hyb_prev) > 1e-6 or abs(w50_hyb - w50_hyb_prev) > 1e-6,
            },
            "ENS_Weekly_Hyst": {
                "w_00631L": w63_dyn,
                "w_0050": w50_dyn,
                "w_cash": round(max(0.0, 1.0 - w63_dyn - w50_dyn), 4),
                "exposure": round(2.0 * w63_dyn + w50_dyn, 3),
                "changed_today": abs(w63_dyn - w63_dyn_prev) > 1e-6 or abs(w50_dyn - w50_dyn_prev) > 1e-6,
            },
            "BM1_50_50_Band5": {
                "w_00631L": 0.50,
                "w_0050": 0.50,
                "w_cash": 0.0,
                "exposure": 1.50,
                "rebal_band": 0.05,
            },
        },
        "disclaimer": DISCLAIMER,
    }


def step_route_a_ledger(
    ledger: dict[str, Any] | None,
    snap: dict[str, Any],
    *,
    strategy: str = "HYBRID_Fix_Dyn",
    initial_cash: float = 1_000_000.0,
    cost_bps: float = 25.0,
) -> dict[str, Any]:
    """推進一日路線 A 本地紙上帳本（嚴格 T 訊號 → T+1 收盤結算，同日重跑完全冪等，現金 >= 0）。"""
    d = snap["as_of_date"]
    p50 = float(snap["prices"]["0050_tr_c"])
    p63 = float(snap["prices"]["00631L_tr_c"])
    tgt = snap["targets"][strategy]
    cost_rate = cost_bps / 10000.0

    if ledger is None:
        w6, w0 = float(tgt["w_00631L"]), float(tgt["w_0050"])
        tot_w = w6 + w0
        scale = 1.0 / (tot_w * (1.0 + cost_rate)) if tot_w > 0 and tot_w * (1.0 + cost_rate) > 1.0 - 1e-12 else 1.0
        b6, b0 = initial_cash * w6 * scale, initial_cash * w0 * scale
        fee = (b6 + b0) * cost_rate
        cash = max(0.0, initial_cash - b6 - b0 - fee)
        u6, u0 = b6 / p63, b0 / p50
        nav = u6 * p63 + u0 * p50 + cash
        return {
            "mode": "PAPER_MOCK_ONLY",
            "strategy": strategy,
            "initial_cash_ntd": initial_cash,
            "start_date": d,
            "start_0050_tr": p50,
            "last_date": d,
            "units_00631L": u6,
            "units_0050": u0,
            "cash_ntd": round(cash, 2),
            "nav_ntd": round(nav, 2),
            "total_fees_ntd": round(fee, 1),
            "last_target": {"w_00631L": w6, "w_0050": w0},
            "pending_order": None,
            "trades": [{"exec_date": d, "reason": "初始紙上模擬建倉", "fee_ntd": round(fee, 1), "w_00631L": w6, "w_0050": w0}],
            "history": [{"date": d, "nav_ntd": round(nav, 2), "ret_pct": round((nav / initial_cash - 1.0) * 100.0, 2), "bm_0050_ret_pct": 0.0, "regime": snap["regime_label"], "vote": snap["ensemble_vote"]}],
            "disclaimer": DISCLAIMER,
        }

    # 同日或舊日期重複執行：完全冪等不變動
    if d <= str(ledger.get("last_date") or ""):
        return ledger

    out = json.loads(json.dumps(ledger))
    u6 = float(out["units_00631L"])
    u0 = float(out["units_0050"])
    cash = float(out["cash_ntd"])
    nav_before = u6 * p63 + u0 * p50 + cash

    # Step 1：執行前一日收盤掛出的待執行模擬單
    pending = out.get("pending_order")
    locks = snap.get("locks") or {}
    if pending:
        d0 = nav_before * float(pending["w_0050"]) - u0 * p50
        d6 = nav_before * float(pending["w_00631L"]) - u6 * p63
        blocked = False
        if (d0 > 1.0 and locks.get("0050_up")) or (d0 < -1.0 and locks.get("0050_dn")):
            d0, blocked = 0.0, True
        if (d6 > 1.0 and locks.get("00631L_up")) or (d6 < -1.0 and locks.get("00631L_dn")):
            d6, blocked = 0.0, True

        sell_amt = max(0.0, -d0) + max(0.0, -d6)
        buy_amt = max(0.0, d0) + max(0.0, d6)
        avail = max(0.0, cash + sell_amt * (1.0 - cost_rate))
        if buy_amt * (1.0 + cost_rate) > avail and buy_amt > 1e-6:
            sc = avail / (buy_amt * (1.0 + cost_rate))
            if d0 > 0:
                d0 *= sc
            if d6 > 0:
                d6 *= sc
        fee = (abs(d0) + abs(d6)) * cost_rate
        u0 += d0 / p50
        u6 += d6 / p63
        cash -= d0 + d6 + fee
        if abs(cash) < 1e-3:
            cash = 0.0
        assert cash >= -1e-2, f"路線 A 紙上帳本現金為負：{cash}"
        out["total_fees_ntd"] = round(float(out["total_fees_ntd"]) + fee, 1)
        if abs(d0) + abs(d6) > 1.0:
            out["trades"].append({
                "exec_date": d,
                "signal_date": pending["signal_date"],
                "reason": pending["reason"],
                "d_00631L_ntd": round(d6, 0),
                "d_0050_ntd": round(d0, 0),
                "fee_ntd": round(fee, 1),
                "deferred_by_limit": blocked,
            })
        out["pending_order"] = pending if blocked else None

    # Step 2：收盤結算當日市值，檢查是否掛出「明日收盤」模擬單
    nav_after = u6 * p63 + u0 * p50 + cash
    w6_new, w0_new = float(tgt["w_00631L"]), float(tgt["w_0050"])
    last_t = out.get("last_target") or {}
    if abs(w6_new - float(last_t.get("w_00631L", -1))) > 1e-6 or abs(w0_new - float(last_t.get("w_0050", -1))) > 1e-6:
        out["pending_order"] = {
            "signal_date": d,
            "w_00631L": w6_new,
            "w_0050": w0_new,
            "reason": f"體制切換 ({snap['regime_label']}，多頭票 {snap['ensemble_votes_of_15']}/15)",
        }
        out["last_target"] = {"w_00631L": w6_new, "w_0050": w0_new}

    bm_ret = (p50 / float(out["start_0050_tr"]) - 1.0) * 100.0
    st_ret = (nav_after / float(out["initial_cash_ntd"]) - 1.0) * 100.0
    out.update({
        "last_date": d,
        "units_00631L": u6,
        "units_0050": u0,
        "cash_ntd": round(cash, 2),
        "nav_ntd": round(nav_after, 2),
    })
    out["history"].append({
        "date": d,
        "nav_ntd": round(nav_after, 2),
        "ret_pct": round(st_ret, 2),
        "bm_0050_ret_pct": round(bm_ret, 2),
        "regime": snap["regime_label"],
        "vote": snap["ensemble_vote"],
    })
    out["history"] = out["history"][-400:]
    return out


def plan_b1_action(
    as_of_date: str,
    b1_ledger: dict[str, Any] | None,
    *,
    forward_start_rev_ym: str = "2026-11",
) -> dict[str, Any]:
    """確定性狀態機：判斷指定交易日收盤後，路線 B1 應執行 signal、settle 或 idle（零網路、離線可測）。"""
    if not b1_ledger:
        return {"action": "idle", "reason": "尚未初始化路線 B1 紙上帳本"}

    d = dt.date.fromisoformat(as_of_date)
    pending = b1_ledger.get("pending_signal")
    if pending:
        sig_d = str(pending.get("sig_date") or "")
        if sig_d and as_of_date > sig_d:
            return {
                "action": "settle",
                "rev_ym": pending.get("rev_ym"),
                "sig_date": sig_d,
                "exec_date": as_of_date,
                "reason": f"前一日（{sig_d}）已產出 {pending.get('rev_ym')} 訊號，今日為 T+1 結算日",
            }
        return {"action": "idle", "reason": f"訊號日 {sig_d} 已產出待結算單，等待次一交易日收盤結算"}

    # 計算當月 10 日對應的上一個曆月（月營收期別）
    prev_y, prev_m = (d.year - 1, 12) if d.month == 1 else (d.year, d.month - 1)
    prev_ym = f"{prev_y:04d}-{prev_m:02d}"
    if prev_ym < forward_start_rev_ym:
        return {"action": "idle", "reason": f"目前為 {as_of_date}，前向首期 {forward_start_rev_ym} 營收（次月 10 日截止）尚未到期"}

    deadline = dt.date(d.year, d.month, 10)
    done_yms = {str(h.get("rev_ym")) for h in (b1_ledger.get("history") or [])}
    if d >= deadline and prev_ym not in done_yms:
        return {
            "action": "signal",
            "rev_ym": prev_ym,
            "sig_date": as_of_date,
            "reason": f"已達 {prev_ym} 月營收法定截止日（{deadline.isoformat()}）後首個交易日，執行同步與訊號計算",
        }
    return {"action": "idle", "reason": f"非 B1 換股日（{prev_ym} 已處理或尚未至 {deadline.isoformat()}）"}


def _bm_0050_period_ret_pct(store: Store, d0: str | None, d1: str) -> float | None:
    if not d0 or d0 >= d1:
        return None
    adj_rows = store.adjusted_prices("0050", limit=500)
    by_d = {r["date"]: r["adj_close"] for r in adj_rows if r.get("adj_close")}
    p0, p1 = by_d.get(d0), by_d.get(d1)
    if p0 and p1 and p0 > 0:
        return round((p1 / p0 - 1.0) * 100.0, 4)
    return None


def run_route_c_v2(
    store: Store,
    *,
    today: dt.date,
    ledger_path: Path = ROUTE_C_V2_LEDGER,
    log=print,
) -> dict[str, Any]:
    """純本機月頻推進路線 C v2 紙上模擬帳本（N2_price_newhigh_rev_confirm_fx，絕不發送實盤委託）。"""
    return run_route_c(store, today=today, ledger_path=ledger_path, spec=SPEC_ROUTE_C_V2, log=log)


def run_daily(
    *,
    store: Store | None = None,
    src: MarketSource | None = None,
    today: dt.date | None = None,
    do_sync: bool = True,
    route_a_ledger_path: Path = ROUTE_A_LEDGER,
    route_b1_ledger_path: Path = ROUTE_B1_LEDGER,
    route_c_ledger_path: Path | None = None,
    route_c_v2_ledger_path: Path | None = None,
    log=print,
) -> dict[str, Any]:
    today = today or dt.date.today()
    store = store or Store()
    src = src or MarketSource(today=today)

    sync_info = None
    if do_sync:
        sync_info = sync_route_a_etf_prices(store, src, today, log=log)

    r50 = store.series("prices", "0050", limit=400)
    r63 = store.series("prices", "00631L", limit=400)
    snap = compute_route_a_signals(
        r50, r63,
        ev_0050=load_ev_factors(store, "0050"),
        ev_631l=load_ev_factors(store, "00631L"),
    )
    route_a_result: dict[str, Any] = {"ok": snap["ok"]}
    if snap["ok"]:
        existing = json.loads(route_a_ledger_path.read_text(encoding="utf-8")) if route_a_ledger_path.exists() else None
        updated = step_route_a_ledger(existing, snap)
        route_a_ledger_path.parent.mkdir(parents=True, exist_ok=True)
        _tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=route_a_ledger_path.parent, suffix=".tmp", delete=False
            ) as _tf:
                _tmp_path = Path(_tf.name)
                json.dump(updated, _tf, ensure_ascii=False, indent=2, allow_nan=False)
                _tf.flush()
                os.fsync(_tf.fileno())
            os.replace(_tmp_path, route_a_ledger_path)
            _tmp_path = None
        finally:
            if _tmp_path is not None:
                _tmp_path.unlink(missing_ok=True)
        route_a_result.update({
            "as_of_date": snap["as_of_date"],
            "regime": snap["regime_label"],
            "votes": f"{snap['ensemble_votes_of_15']}/15",
            "nav_ntd": updated["nav_ntd"],
            "target_HYBRID": snap["targets"]["HYBRID_Fix_Dyn"],
            "pending_order": updated.get("pending_order"),
        })
        log(
            f"[路線 A 紙上追蹤] 基準日 {snap['as_of_date']} | {snap['regime_label']}（{snap['ensemble_votes_of_15']}/15）| "
            f"HYBRID 淨值 {updated['nav_ntd']:,.0f} 元 | 目標 00631L {snap['targets']['HYBRID_Fix_Dyn']['w_00631L']*100:.0f}% / "
            f"0050 {snap['targets']['HYBRID_Fix_Dyn']['w_0050']*100:.0f}% / 現金 {snap['targets']['HYBRID_Fix_Dyn']['w_cash']*100:.0f}%"
        )
    else:
        route_a_result["reason"] = snap.get("reason")
        log(f"[路線 A 紙上追蹤] 暫停：{snap.get('reason')}")

    # 路線 B1 自動狀態機調度
    as_of = snap.get("as_of_date") or today.isoformat()
    b1_ledger = json.loads(route_b1_ledger_path.read_text(encoding="utf-8")) if route_b1_ledger_path.exists() else None
    b1_plan = plan_b1_action(as_of, b1_ledger)
    b1_result: dict[str, Any] = {"plan": b1_plan, "executed": False}
    # 實際在跑的 B1 程式（private/，不進版控）與 repo 內凍結快照每天對照一次（A-06）。
    # 2026-11-27（審查 F-07）：對照移到執行之前；不一致就不跑 signal／settle，免得用沒紀錄的程式寫進帳本。
    try:
        import frozen_snapshot

        fz = frozen_snapshot.check()
        b1_result["code_check"] = {"ok": fz["ok"], "code_sha256": fz["code_sha256"], "problems": fz["problems"]}
        if not fz["ok"]:
            log("[路線 B1 紙上追蹤] 【注意】程式與凍結快照不一致：" + "；".join(fz["problems"]))
    except Exception as e:  # noqa: BLE001  對照本身失敗一律當成不一致處理
        b1_result["code_check"] = {"ok": False, "code_sha256": None, "problems": [f"對照失敗：{e}"]}
        log(f"[路線 B1 紙上追蹤] 【注意】凍結快照對照失敗：{e}")
    code_ok = bool(b1_result["code_check"]["ok"])
    if b1_plan["action"] in ("signal", "settle") and not code_ok:
        b1_result["blocked_by_code_check"] = True
        b1_result["stderr"] = "程式與凍結快照不一致，這次不執行 " + b1_plan["action"] + "：" + "；".join(b1_result["code_check"]["problems"])
        log(f"[路線 B1 紙上追蹤] 已停止 {b1_plan['action']}：先把程式與 frozen/route_b1/ 對齊（frozen_snapshot.py --check）")
    elif b1_plan["action"] in ("signal", "settle") and ROUTE_B1_SCRIPT.exists() and do_sync:
        cwd = str(ROUTE_B1_SCRIPT.parent)
        if b1_plan["action"] == "signal":
            p1 = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROUTE_B1_SCRIPT), "sync-month", "--rev-ym", b1_plan["rev_ym"], "--sig-date", b1_plan["sig_date"]],
                cwd=cwd, capture_output=True, text=True,
            )
            p2 = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROUTE_B1_SCRIPT), "signal", "--rev-ym", b1_plan["rev_ym"]],
                cwd=cwd, capture_output=True, text=True,
            ) if p1.returncode == 0 else None
            b1_result["executed"] = bool(p2 and p2.returncode == 0)
            b1_result["stdout"] = (p2.stdout if p2 else p1.stdout)[-1200:]
            b1_result["stderr"] = (p2.stderr if p2 else p1.stderr)[-500:]
        elif b1_plan["action"] == "settle":
            p1 = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROUTE_B1_SCRIPT), "sync-month", "--rev-ym", b1_plan["rev_ym"], "--sig-date", b1_plan["sig_date"], "--exec-date", b1_plan["exec_date"]],
                cwd=cwd, capture_output=True, text=True,
            )
            bm_ret = _bm_0050_period_ret_pct(store, b1_ledger.get("last_exec_date") if b1_ledger else None, b1_plan["exec_date"])
            cmd = [sys.executable, "-X", "utf8", str(ROUTE_B1_SCRIPT), "settle", "--exec-date", b1_plan["exec_date"]]
            if bm_ret is not None:
                cmd += ["--bm-ret-pct", str(bm_ret)]
            p2 = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True) if p1.returncode == 0 else None
            b1_result["executed"] = bool(p2 and p2.returncode == 0)
            b1_result["stdout"] = (p2.stdout if p2 else p1.stdout)[-1200:]
            b1_result["stderr"] = (p2.stderr if p2 else p1.stderr)[-500:]
    log(f"[路線 B1 紙上追蹤] 動作={b1_plan['action']}｜{b1_plan['reason']}")

    # 路線 C：strategy_lab 實證勝出候選的季頻紙上帳本（只在呼叫端給帳本路徑時跑；失敗不影響 A／B1）
    route_c_result: dict[str, Any] | None = None
    if route_c_ledger_path is not None:
        try:
            route_c_result = run_route_c(store, today=today, ledger_path=route_c_ledger_path, log=log)
        except Exception as e:  # noqa: BLE001  路線 C 任何錯誤都要寫進結果並讓排程回非 0
            route_c_result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            log(f"[路線 C 紙上追蹤] 失敗：{e}")

    # 路線 C v2：R3 保留期唯一 A 級策略（N2_price_newhigh_rev_confirm_fx）月頻紙上帳本
    route_c_v2_result: dict[str, Any] | None = None
    if route_c_v2_ledger_path is not None:
        try:
            route_c_v2_result = run_route_c_v2(store, today=today, ledger_path=route_c_v2_ledger_path, log=log)
        except Exception as e:  # noqa: BLE001  路線 C v2 任何錯誤都要寫進結果並讓排程回非 0
            route_c_v2_result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            log(f"[路線 C v2 月頻紙上追蹤] 失敗：{e}")

    return {
        "sync": sync_info,
        "route_a": route_a_result,
        "route_b1": b1_result,
        "route_c": route_c_result,
        "route_c_v2": route_c_v2_result,
        "disclaimer": DISCLAIMER,
    }


def _safe_finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None


def evaluate_paper_expectancy(
    route_a_ledger: dict[str, Any] | None,
    route_b1_ledger: dict[str, Any] | None,
) -> dict[str, Any]:
    """零粉飾紙上模擬實測期望值檢核（借鏡 mars-tw/jev-trading-command-center 反討好原則，唯讀不寫帳本）。"""
    out: dict[str, Any] = {"route_a": None, "route_b1": None, "alerts": []}

    if isinstance(route_b1_ledger, dict):
        hist = route_b1_ledger.get("history") or []
        net_rets: list[float] = []
        ex_rets: list[float] = []
        for h in hist:
            if not isinstance(h, dict):
                continue
            # 對齊 paper_tracker.py:741-742 真實帳本欄位（period_ret_pct / bm_0050_ret_pct）
            rp = _safe_finite_float(h.get("period_ret_pct"))
            if rp is None:
                continue
            net_rets.append(rp)
            rb = _safe_finite_float(h.get("bm_0050_ret_pct"))
            if rb is not None:
                ex_rets.append(round(rp - rb, 2))
        sg = evaluate_return_series(net_rets, annualize_per_year=12.0, k_strategies=1)
        alert = build_negative_expectancy_alert(
            net_rets,
            excess_vs_0050_pct=ex_rets if ex_rets else None,
            label="路線 B1（紙上實測）",
            min_periods=4,
            is_net=True,
            benchmark_label="含息 0050",
        )
        out["route_b1"] = {"periods": len(net_rets), "stat_guard": sg, "alert": alert}
        if alert:
            out["alerts"].append(alert)

    if isinstance(route_a_ledger, dict):
        hist_a = route_a_ledger.get("history") or []
        navs: list[float] = []
        for h in hist_a:
            if not isinstance(h, dict):
                continue
            nv = _safe_finite_float(h.get("nav_ntd"))
            if nv is not None and nv > 0:
                navs.append(nv)
        # 以每 20 交易日（約月頻）近似非重疊報酬避免日頻自相關誇大
        m_rets = [round((navs[i] / navs[i - 20] - 1.0) * 100.0, 2) for i in range(20, len(navs), 20)]
        sg_a = evaluate_return_series(m_rets, annualize_per_year=12.0, k_strategies=1)
        alert_a = build_negative_expectancy_alert(
            m_rets, label="路線 A（紙上實測）", min_periods=4, is_net=True
        )
        out["route_a"] = {"monthly_periods": len(m_rets), "stat_guard": sg_a, "alert": alert_a}
        if alert_a:
            out["alerts"].append(alert_a)

    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="路線 A（每日）＋ 路線 B1（每月 10～11 日）＋ 路線 C／C v2 本地紙上模擬追蹤調度器（純 Mock）")
    ap.add_argument("--status", action="store_true", help="零網路顯示路線 A、B1、C 與 C v2 最新紙上追蹤帳本狀態")
    ap.add_argument("--no-sync", action="store_true", help="不連網同步最新 ETF 行情，只用本機現有資料計算")
    ap.add_argument("--route-c-v2-only", action="store_true", help="零網路僅推進路線 C v2（N2 月頻）紙上帳本")
    ap.add_argument("--format", choices=["text", "json"], default="text")
    a = ap.parse_args(argv)

    if a.status:
        ra = json.loads(ROUTE_A_LEDGER.read_text(encoding="utf-8")) if ROUTE_A_LEDGER.exists() else None
        rb = json.loads(ROUTE_B1_LEDGER.read_text(encoding="utf-8")) if ROUTE_B1_LEDGER.exists() else None
        rc = json.loads(ROUTE_C_LEDGER.read_text(encoding="utf-8")) if ROUTE_C_LEDGER.exists() else None
        rc2 = json.loads(ROUTE_C_V2_LEDGER.read_text(encoding="utf-8")) if ROUTE_C_V2_LEDGER.exists() else None
        expectancy = evaluate_paper_expectancy(ra, rb)
        out = {
            "route_a": {"last_date": ra.get("last_date"), "nav_ntd": ra.get("nav_ntd"), "last_target": ra.get("last_target"), "pending_order": ra.get("pending_order")} if ra else None,
            "route_b1": {"spec_id": rb.get("spec_id"), "last_nav_ntd": rb.get("last_nav_ntd"), "positions": sorted((rb.get("positions") or {}).keys()), "history_count": len(rb.get("history") or [])} if rb else None,
            "route_c": summarize_route_c(rc),
            "route_c_v2": summarize_route_c(rc2),
            "expectancy_audit": expectancy,
            "disclaimer": DISCLAIMER,
        }
        if a.format == "json":
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print("=== 本地紙上模擬追蹤狀態總覽（PAPER_MOCK_ONLY）===")
            for al in expectancy.get("alerts") or []:
                print(f"!!! {al['title']}：{al['detail']}")
            print("路線 A：", out["route_a"] or "尚未初始化")
            print("路線 B1：", out["route_b1"] or "尚未初始化")
            print("路線 C：", out["route_c"] or "尚未初始化")
            print("路線 C v2：", out["route_c_v2"] or "尚未初始化")
            print(DISCLAIMER)
        return 0

    if a.route_c_v2_only:
        st_v2 = Store(readonly=True)
        try:
            res_v2 = run_route_c_v2(st_v2, today=dt.date.today(), ledger_path=ROUTE_C_V2_LEDGER)
        except Exception as e:  # noqa: BLE001  單獨執行失敗回傳退出碼 1 並印清楚錯誤
            err_payload = {"ok": False, "error": f"{type(e).__name__}: {e}", "disclaimer": DISCLAIMER}
            if a.format == "json":
                print(json.dumps(err_payload, ensure_ascii=False, indent=2))
            else:
                print(f"[路線 C v2 月頻紙上追蹤] 執行失敗：{e}", file=sys.stderr)
            return 1
        finally:
            st_v2.db.close()
        if a.format == "json":
            print(json.dumps({**res_v2, "disclaimer": DISCLAIMER}, ensure_ascii=False, indent=2))
        else:
            print(DISCLAIMER)
        return 0 if res_v2.get("ok") else 1

    res = run_daily(
        do_sync=not a.no_sync,
        route_c_ledger_path=ROUTE_C_LEDGER,
        route_c_v2_ledger_path=ROUTE_C_V2_LEDGER,
    )
    if a.format == "json":
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(DISCLAIMER)
    ra_ok = bool(res["route_a"].get("ok"))
    b1_plan_act = (res.get("route_b1") or {}).get("plan", {}).get("action")
    b1_expected = (not a.no_sync) and b1_plan_act in ("signal", "settle") and ROUTE_B1_SCRIPT.exists()
    b1_ok = (not b1_expected) or bool((res.get("route_b1") or {}).get("executed"))
    if b1_expected and not b1_ok:
        err_msg = (res.get("route_b1") or {}).get("stderr") or "B1 子腳本回傳非零退出碼"
        print(f"[路線 B1 紙上追蹤] 執行失敗（{b1_plan_act}）：{err_msg}", file=sys.stderr)
    # 審查 F-07：程式與凍結快照不一致時，不管今天有沒有 B1 動作都回非 0，排程的「上次執行結果」才看得出來
    code_check = (res.get("route_b1") or {}).get("code_check") or {}
    code_ok = bool(code_check.get("ok", True))
    if not code_ok:
        print("[路線 B1 紙上追蹤] 實際程式與凍結快照不一致：" + "；".join(code_check.get("problems") or []), file=sys.stderr)
    rc_ok = bool((res.get("route_c") or {"ok": True}).get("ok"))
    if not rc_ok:
        print(f"[路線 C 紙上追蹤] 執行失敗：{(res.get('route_c') or {}).get('error')}", file=sys.stderr)
    rc2_ok = bool((res.get("route_c_v2") or {"ok": True}).get("ok"))
    if not rc2_ok:
        print(f"[路線 C v2 月頻紙上追蹤] 執行失敗：{(res.get('route_c_v2') or {}).get('error')}", file=sys.stderr)
    return 0 if (ra_ok and b1_ok and code_ok and rc_ok and rc2_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
