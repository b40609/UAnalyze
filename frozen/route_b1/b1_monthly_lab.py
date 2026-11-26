"""路線 B1：全市場點對點月頻因子工程、策略馬拉松、參數高原與 Walk-Forward 實驗室（V2 完整嚴格版）。

嚴格防呆規則（全面免疫 V1–V10）：
- V1/V8：100% TWSE/TPEx 官方原始收盤價＋官方 crash_adj＋官方 TWSE TWTB8U 面額變更＋13 筆核實上櫃面額變更。
- V2：2020-01～2026-11 82/82 檔真實下市／併購普通股 100% 補齊月營收（排除 91xx TDR），並附「含下市股 vs 僅存活股」精確偏差量化。
- V3：訊號日 T_sig（每月 10 日遇假日順延），僅用 <= T_sig 月營收、前一個完整曆月之法人籌碼、<= T_sig 價格與流動性；成交日為 T_exec = T_sig + 1 交易日收盤。
- 嚴格漲停買進防呆（StrictLU）：T_exec 當日若收盤漲停（>= +9.4% 且收最高價）則視為收盤無法買進，嚴格跳過不買；跌停鎖死則強制續抱。
- V9：明確同時輸出單邊（One-way）與雙邊（Two-way）年化換手率；30 bps / 40 bps 均扣在真實漂移後的雙邊變動 sum(|Δw|)。
- V10：點對點 MOPS 歷史產業別（向前填充，絕不回填未來分類），並使用正規匹配排除營建與金融保險（含括號註記）。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

from b1_audit_and_engine import (
    DB_PATH,
    OUT_DIR,
    build_adj_lookup,
    load_official_0050_daily,
    period_adj_factor,
)

EXTRA_SPLITS_FILE = OUT_DIR / "extra_splits.json"


def load_extra_splits() -> list[tuple[str, str, float]]:
    if not EXTRA_SPLITS_FILE.exists():
        return []
    arr = json.loads(EXTRA_SPLITS_FILE.read_text(encoding="utf-8"))
    return [(x["code"], x["date"], float(x["factor"])) for x in arr]


def build_monthly_panel(exclude_delisted: bool = False, strict_close_limit: bool = True) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    cal = pd.read_sql("SELECT * FROM rebal_calendar ORDER BY rev_ym", con)
    dq = pd.read_sql("SELECT code, date, market, name, open, high, low, close, volume_lots, money FROM daily_quotes", con)
    rev = pd.read_sql("SELECT code, ym, revenue, mom_pct, yoy_pct, cum_revenue, cum_yoy_pct, industry, market FROM monthly_rev", con)
    mi = pd.read_sql("SELECT code, ym, foreign_lots, trust_lots, dealer_lots, total_lots FROM monthly_insti", con)
    da = pd.read_sql("SELECT code, last_seen, status FROM delisted_audit", con)
    extra_splits = load_extra_splits()
    adj_lkp = build_adj_lookup(con, extra_splits=extra_splits)
    con.close()

    delisted_codes = set(da[(da["last_seen"] < "2026-11-01") & (~da["code"].str.startswith("91"))]["code"])
    # 排除 91xx TDR 臺灣存託憑證（非上市櫃普通股）
    dq = dq[~dq["code"].str.startswith("91")].copy()
    if exclude_delisted:
        dq = dq[~dq["code"].isin(delisted_codes)].copy()

    # ── 1. 月營收時間序列特徵（僅用 <= ym 歷史，零前視） ──────────────────
    rev = rev[~rev["code"].str.startswith("91")].sort_values(["code", "ym"]).drop_duplicates(["code", "ym"], keep="first").copy()
    all_ym = sorted(rev["ym"].unique())
    rev_piv = rev.pivot(index="ym", columns="code", values="revenue").reindex(all_ym)
    cum_yoy_piv = rev.pivot(index="ym", columns="code", values="cum_yoy_pct").reindex(all_ym)
    raw_yoy_piv = rev.pivot(index="ym", columns="code", values="yoy_pct").reindex(all_ym)

    rev_3m = rev_piv.rolling(3, min_periods=3).sum()
    rev_3m_ly = rev_3m.shift(12)
    yoy_3m = (rev_3m / rev_3m_ly.replace(0, np.nan) - 1.0) * 100.0
    yoy_3m_accel = yoy_3m - yoy_3m.shift(3)

    rev_ly = rev_piv.shift(12)
    calc_yoy_1m = (rev_piv / rev_ly.replace(0, np.nan) - 1.0) * 100.0
    yoy_1m = calc_yoy_1m.where(calc_yoy_1m.notna(), raw_yoy_piv)
    is_feb = pd.Series([int(x[5:7]) == 2 for x in all_ym], index=all_ym)
    is_jan = pd.Series([int(x[5:7]) == 1 for x in all_ym], index=all_ym)
    yoy_1m_clean = yoy_1m.copy()
    yoy_1m_clean.loc[is_feb] = cum_yoy_piv.loc[is_feb].where(cum_yoy_piv.loc[is_feb].notna(), yoy_3m.loc[is_feb])
    yoy_1m_clean.loc[is_jan] = yoy_3m.loc[is_jan].where(yoy_3m.loc[is_jan].notna(), yoy_1m.loc[is_jan])
    yoy_1m_accel = yoy_1m_clean - yoy_1m_clean.shift(1).rolling(3, min_periods=2).mean()

    high_12m_prev = rev_piv.shift(1).rolling(12, min_periods=10).max()
    high_24m_prev = rev_piv.shift(1).rolling(24, min_periods=18).max()
    rev_ratio_12m = rev_piv / high_12m_prev.replace(0, np.nan)
    rev_ratio_24m = rev_piv / high_24m_prev.replace(0, np.nan)

    g_ratio = 1.0 + yoy_1m_clean.clip(lower=-95.0, upper=500.0) / 100.0
    log_yoy = np.log(g_ratio)
    ly_mean = log_yoy.shift(1).rolling(12, min_periods=8).mean()
    ly_std = log_yoy.shift(1).rolling(12, min_periods=8).std().clip(lower=0.05)
    rev_sue = (log_yoy - ly_mean) / ly_std

    rev_pos_3m = (yoy_3m > 0).astype(float).rolling(3, min_periods=3).sum()
    ind_piv = rev.pivot(index="ym", columns="code", values="industry").reindex(all_ym).replace("", np.nan).ffill()

    # ── 2. 官方三大法人月度籌碼（嚴格用前一個完整曆月 ym = rev_ym） ────────
    all_iym = sorted(mi["ym"].unique())
    tot_piv = mi.pivot(index="ym", columns="code", values="total_lots").reindex(all_iym).fillna(0.0)
    for_piv = mi.pivot(index="ym", columns="code", values="foreign_lots").reindex(all_iym).fillna(0.0)
    tru_piv = mi.pivot(index="ym", columns="code", values="trust_lots").reindex(all_iym).fillna(0.0)

    tot_3m = tot_piv.rolling(3, min_periods=2).sum()
    tru_3m = tru_piv.rolling(3, min_periods=2).sum()
    insti_streak_3m = (tot_piv > 0).astype(float).rolling(3, min_periods=2).sum()
    trust_streak_3m = (tru_piv > 0).astype(float).rolling(3, min_periods=2).sum()

    # ── 3. 價格與 0050 基準 ────────────────────────────────────────────────
    dq_by_date: dict[str, pd.DataFrame] = {d: g.set_index("code") for d, g in dq.groupby("date")}
    all_q_dates = sorted(dq_by_date.keys())

    df50 = load_official_0050_daily().set_index("date")
    cal = cal.copy()
    latest_q_date = all_q_dates[-1] if all_q_dates else "2026-11-24"
    cal["t_next_exec"] = cal["t_exec"].shift(-1).fillna(latest_q_date)

    def _safe_0050_ret(d0: str, d1: str, col: str) -> float:
        if d0 in df50.index and d1 in df50.index:
            v0 = float(df50.loc[d0, col])
            v1 = float(df50.loc[d1, col])
            if v0 > 0:
                return float(v1 / v0 - 1.0)
        return float("nan")

    cal["ret_0050_c"] = [_safe_0050_ret(r.t_exec, r.t_next_exec, "tr_c") for r in cal.itertuples(index=False)]
    cal["ret_0050_o"] = [_safe_0050_ret(r.t_exec, r.t_next_exec, "tr_o") for r in cal.itertuples(index=False)]

    sig_list = cal["t_sig"].tolist()
    pre_sig_dates = sorted([d for d in all_q_dates if d < sig_list[0]])
    full_sig_chain = pre_sig_dates + sig_list

    # ── 4. 逐期組裝點對點面板 ─────────────────────────────────────────────
    records = []
    delist_exits = 0
    fallback_exits = 0

    for idx_p, r in enumerate(cal.itertuples(index=False)):
        ym = r.rev_ym
        t_sig = r.t_sig
        t_exec = r.t_exec
        t_mid = r.t_mid
        t_next = r.t_next_exec
        t_prev_ex = cal["t_exec"].iloc[idx_p - 1] if idx_p > 0 else None

        q_sig = dq_by_date.get(t_sig)
        q_exec = dq_by_date.get(t_exec)
        q_mid = dq_by_date.get(t_mid)
        q_prev_ex = dq_by_date.get(t_prev_ex) if t_prev_ex else None
        q_next = dq_by_date.get(t_next)
        mid_next_dates = [d for d in all_q_dates if t_exec < d < t_next]

        if q_sig is None or q_exec is None:
            continue

        pos_chain = full_sig_chain.index(t_sig) if t_sig in full_sig_chain else -1
        d_m1 = full_sig_chain[pos_chain - 1] if pos_chain >= 1 else None
        d_m3 = full_sig_chain[pos_chain - 3] if pos_chain >= 3 else None
        d_m6 = full_sig_chain[pos_chain - 6] if pos_chain >= 6 else None
        q_m1 = dq_by_date.get(d_m1) if d_m1 else None
        q_m3 = dq_by_date.get(d_m3) if d_m3 else None
        q_m6 = dq_by_date.get(d_m6) if d_m6 else None

        has_rev_ym = ym in rev_piv.index
        has_i_ym = ym in tot_piv.index
        s_rev = rev_piv.loc[ym] if has_rev_ym else pd.Series(dtype=float)
        s_y1 = yoy_1m_clean.loc[ym] if has_rev_ym else pd.Series(dtype=float)
        s_y3 = yoy_3m.loc[ym] if has_rev_ym else pd.Series(dtype=float)
        s_y3a = yoy_3m_accel.loc[ym] if has_rev_ym else pd.Series(dtype=float)
        s_y1a = yoy_1m_accel.loc[ym] if has_rev_ym else pd.Series(dtype=float)
        s_r12 = rev_ratio_12m.loc[ym] if has_rev_ym else pd.Series(dtype=float)
        s_r24 = rev_ratio_24m.loc[ym] if has_rev_ym else pd.Series(dtype=float)
        s_sue = rev_sue.loc[ym] if has_rev_ym else pd.Series(dtype=float)
        s_pos3 = rev_pos_3m.loc[ym] if has_rev_ym else pd.Series(dtype=float)
        s_cy = cum_yoy_piv.loc[ym] if has_rev_ym else pd.Series(dtype=float)
        s_ind = ind_piv.loc[ym] if has_rev_ym else pd.Series(dtype=object)

        s_tot1 = tot_piv.loc[ym] if has_i_ym else pd.Series(dtype=float)
        s_tru1 = tru_piv.loc[ym] if has_i_ym else pd.Series(dtype=float)
        s_for1 = for_piv.loc[ym] if has_i_ym else pd.Series(dtype=float)
        s_tot3 = tot_3m.loc[ym] if has_i_ym else pd.Series(dtype=float)
        s_tru3 = tru_3m.loc[ym] if has_i_ym else pd.Series(dtype=float)
        s_istr = insti_streak_3m.loc[ym] if has_i_ym else pd.Series(dtype=float)
        s_tstr = trust_streak_3m.loc[ym] if has_i_ym else pd.Series(dtype=float)

        for code, row_s in q_sig.iterrows():
            c_sig = float(row_s["close"])
            m_sig = float(row_s["money"] or 0.0)
            if c_sig <= 0:
                continue

            m_vals = [m_sig]
            if q_mid is not None and code in q_mid.index:
                m_vals.append(float(q_mid.at[code, "money"] or 0.0))
            if q_prev_ex is not None and code in q_prev_ex.index:
                m_vals.append(float(q_prev_ex.at[code, "money"] or 0.0))
            adv_est = float(np.mean(m_vals))

            adj_c = adj_lkp.get(code, [])
            def _mom(q_past, d_past):
                if q_past is None or d_past is None or code not in q_past.index:
                    return np.nan
                p0 = float(q_past.at[code, "close"])
                if p0 <= 0:
                    return np.nan
                return float(c_sig * period_adj_factor(adj_c, d_past, t_sig) / p0 - 1.0)

            mom_1m, mom_3m, mom_6m = _mom(q_m1, d_m1), _mom(q_m3, d_m3), _mom(q_m6, d_m6)

            denom_1m = max(adv_est * 20.0, 1e8)
            t1 = float(s_tot1.get(code, 0.0)) if not pd.isna(s_tot1.get(code, np.nan)) else 0.0
            tr1 = float(s_tru1.get(code, 0.0)) if not pd.isna(s_tru1.get(code, np.nan)) else 0.0
            f1 = float(s_for1.get(code, 0.0)) if not pd.isna(s_for1.get(code, np.nan)) else 0.0
            t3 = float(s_tot3.get(code, 0.0)) if not pd.isna(s_tot3.get(code, np.nan)) else 0.0
            tr3 = float(s_tru3.get(code, 0.0)) if not pd.isna(s_tru3.get(code, np.nan)) else 0.0

            insti_flow_1m = (t1 * 1000.0 * c_sig) / denom_1m
            trust_flow_1m = (tr1 * 1000.0 * c_sig) / denom_1m
            foreign_flow_1m = (f1 * 1000.0 * c_sig) / denom_1m
            insti_flow_3m = (t3 * 1000.0 * c_sig) / (denom_1m * 3.0)
            trust_flow_3m = (tr3 * 1000.0 * c_sig) / (denom_1m * 3.0)

            if code in q_exec.index:
                re_row = q_exec.loc[code]
                p_ex_c = float(re_row["close"])
                p_ex_o = float(re_row["open"]) if pd.notna(re_row["open"]) and re_row["open"] > 0 else p_ex_c
                p_ex_h = float(re_row["high"]) if pd.notna(re_row["high"]) else p_ex_c
                p_ex_l = float(re_row["low"]) if pd.notna(re_row["low"]) else p_ex_c
                fac_sig_ex = period_adj_factor(adj_c, t_sig, t_exec)
                day_ret_ex = p_ex_c * fac_sig_ex / c_sig - 1.0
                if strict_close_limit:
                    # 嚴格實盤防呆：凡收盤鎖在漲停板（>=+9.4% 且收在當日最高價），MOC 收盤買進無法成交
                    lock_up_ex = bool(day_ret_ex >= 0.094 and p_ex_c >= p_ex_h * 0.999)
                    lock_dn_ex = bool(day_ret_ex <= -0.094 and p_ex_c <= p_ex_l * 1.001)
                else:
                    locked = (p_ex_o == p_ex_h == p_ex_l == p_ex_c)
                    lock_up_ex = bool(locked and day_ret_ex >= 0.095)
                    lock_dn_ex = bool(locked and day_ret_ex <= -0.095)
            else:
                p_ex_c, p_ex_o = np.nan, np.nan
                lock_up_ex, lock_dn_ex = True, True

            ret_next_c, ret_next_o, exit_type = np.nan, np.nan, "normal"
            if pd.notna(p_ex_c) and p_ex_c > 0:
                if q_next is not None and code in q_next.index:
                    p_nx_c = float(q_next.at[code, "close"])
                    p_nx_o = float(q_next.at[code, "open"]) if pd.notna(q_next.at[code, "open"]) and q_next.at[code, "open"] > 0 else p_nx_c
                    fac_hold = period_adj_factor(adj_c, t_exec, t_next)
                    ret_next_c = p_nx_c * fac_hold / p_ex_c - 1.0
                    ret_next_o = p_nx_o * fac_hold / p_ex_o - 1.0
                else:
                    found_last = False
                    for md in reversed(mid_next_dates):
                        qm = dq_by_date.get(md)
                        if qm is not None and code in qm.index:
                            p_last = float(qm.at[code, "close"])
                            fac_hold = period_adj_factor(adj_c, t_exec, md)
                            ret_next_c = p_last * fac_hold / p_ex_c - 1.0
                            ret_next_o = p_last * fac_hold / p_ex_o - 1.0
                            exit_type = f"last_obs_{md}"
                            delist_exits += 1
                            found_last = True
                            break
                    if not found_last:
                        ret_next_c, ret_next_o = -0.50, -0.50
                        exit_type = "fallback_-50"
                        fallback_exits += 1

            records.append({
                "rev_ym": ym, "t_sig": t_sig, "t_exec": t_exec, "t_next": t_next,
                "code": code, "market": row_s["market"], "name": row_s["name"],
                "industry": "" if pd.isna(s_ind.get(code, np.nan)) else str(s_ind.get(code, "")),
                "is_delisted": code in delisted_codes,
                "close_sig": c_sig, "money_sig": m_sig, "adv_est": adv_est,
                "rev": s_rev.get(code, np.nan),
                "yoy_1m": s_y1.get(code, np.nan), "yoy_3m": s_y3.get(code, np.nan), "cum_yoy": s_cy.get(code, np.nan),
                "yoy_1m_accel": s_y1a.get(code, np.nan), "yoy_3m_accel": s_y3a.get(code, np.nan),
                "rev_ratio_12m": s_r12.get(code, np.nan), "rev_ratio_24m": s_r24.get(code, np.nan),
                "rev_sue": s_sue.get(code, np.nan), "rev_pos_3m": s_pos3.get(code, np.nan),
                "insti_lots_1m": t1, "trust_lots_1m": tr1, "foreign_lots_1m": f1,
                "insti_flow_1m": insti_flow_1m, "trust_flow_1m": trust_flow_1m, "foreign_flow_1m": foreign_flow_1m,
                "insti_flow_3m": insti_flow_3m, "trust_flow_3m": trust_flow_3m,
                "insti_streak_3m": float(s_istr.get(code, 0.0)) if not pd.isna(s_istr.get(code, np.nan)) else 0.0,
                "trust_streak_3m": float(s_tstr.get(code, 0.0)) if not pd.isna(s_tstr.get(code, np.nan)) else 0.0,
                "mom_1m": mom_1m, "mom_3m": mom_3m, "mom_6m": mom_6m,
                "lock_up_ex": lock_up_ex, "lock_dn_ex": lock_dn_ex,
                "ret_next_c": ret_next_c, "ret_next_o": ret_next_o, "exit_type": exit_type,
            })

    panel = pd.DataFrame(records)
    meta = {
        "rows": len(panel),
        "periods": len(cal),
        "strict_close_limit": strict_close_limit,
        "delisted_codes_in_panel": int(panel.loc[panel["is_delisted"], "code"].nunique()),
        "delist_exits_last_obs": delist_exits,
        "fallback_exits_50": fallback_exits,
        "extra_splits_applied": len(extra_splits),
    }
    return panel, cal, meta


def _pct_rank(s: pd.Series) -> pd.Series:
    return s.rank(pct=True, method="average")


def compute_scores(
    panel: pd.DataFrame,
    adv_min: float = 3e7,
    price_min: float = 15.0,
    min_rev_k: float = 0.0,
    exclude_sector_regex: str = "",
) -> dict[str, pd.DataFrame]:
    by_ym: dict[str, pd.DataFrame] = {}
    for ym, g in panel.groupby("rev_ym"):
        g = g.copy()
        liq_ok = (g["adv_est"] >= adv_min) & (g["money_sig"] >= 5e6) & (g["close_sig"] >= price_min) & g["ret_next_c"].notna()
        if min_rev_k > 0:
            liq_ok &= g["rev"].fillna(0.0) >= min_rev_k
        if exclude_sector_regex:
            liq_ok &= ~g["industry"].str.contains(exclude_sector_regex, na=False, regex=True)
        g["elig"] = liq_ok

        sub = g[g["elig"]].copy()
        if len(sub) < 30:
            by_ym[ym] = g
            continue

        r_y3 = _pct_rank(sub["yoy_3m"])
        r_y3a = _pct_rank(sub["yoy_3m_accel"])
        r_y1a = _pct_rank(sub["yoy_1m_accel"])
        r_h12 = _pct_rank(sub["rev_ratio_12m"])
        r_h24 = _pct_rank(sub["rev_ratio_24m"])
        r_sue = _pct_rank(sub["rev_sue"])

        r_if1 = _pct_rank(sub["insti_flow_1m"])
        r_if3 = _pct_rank(sub["insti_flow_3m"])
        r_tf1 = _pct_rank(sub["trust_flow_1m"])
        r_tf3 = _pct_rank(sub["trust_flow_3m"])
        r_ff1 = _pct_rank(sub["foreign_flow_1m"])
        r_istr = _pct_rank(sub["insti_streak_3m"])
        r_tstr = _pct_rank(sub["trust_streak_3m"])

        r_m3 = _pct_rank(sub["mom_3m"])
        r_m6 = _pct_rank(sub["mom_6m"])

        sub["sc_S1_rev_accel"] = (0.35 * r_y3 + 0.35 * r_y3a + 0.30 * r_y1a).where((sub["yoy_3m"] > 0) & (sub["yoy_1m"] > 0))
        sub["sc_S2_rev_high"] = (0.40 * r_h12 + 0.30 * r_h24 + 0.30 * r_y3).where((sub["rev_ratio_12m"] >= 0.98) & (sub["yoy_3m"] >= 10.0))
        sub["sc_S3_rev_sue"] = (0.55 * r_sue + 0.25 * r_y3 + 0.20 * r_y3a).where((sub["yoy_3m"] > 0) & sub["rev_sue"].notna())

        rev_comp = 0.30 * r_y3 + 0.25 * r_y3a + 0.25 * r_sue + 0.20 * r_h12
        sub["sc_REV_comp"] = rev_comp.where((sub["yoy_3m"] > 0) & (sub["yoy_1m"] > 0))

        insti_comp = 0.35 * r_if1 + 0.25 * r_if3 + 0.25 * r_tf1 + 0.15 * r_istr
        sub["sc_S4a_insti_all"] = insti_comp.where(sub["insti_lots_1m"] > 0)

        trust_comp = 0.45 * r_tf1 + 0.35 * r_tf3 + 0.20 * r_tstr
        sub["sc_S4b_trust_only"] = trust_comp.where(sub["trust_lots_1m"] > 0)
        sub["sc_S4c_foreign_only"] = (0.60 * r_ff1 + 0.40 * r_if3).where(sub["foreign_lots_1m"] > 0)

        sub["sc_S5a_rev_insti"] = (0.50 * rev_comp + 0.50 * insti_comp).where(
            (sub["yoy_3m"] > 0) & (sub["yoy_1m"] > 0) & ((sub["insti_lots_1m"] > 0) | (sub["trust_lots_1m"] > 0))
        )
        sub["sc_S5b_rev_trust"] = (0.50 * rev_comp + 0.50 * trust_comp).where(
            (sub["yoy_3m"] > 0) & (sub["yoy_1m"] > 0) & (sub["trust_lots_1m"] > 0)
        )
        sub["sc_S5c_rev_insti_mom"] = (0.40 * rev_comp + 0.40 * insti_comp + 0.20 * (0.5 * r_m3 + 0.5 * r_m6)).where(
            (sub["yoy_3m"] > 0) & (sub["yoy_1m"] > 0) & ((sub["insti_lots_1m"] > 0) | (sub["trust_lots_1m"] > 0)) & (sub["mom_3m"] > 0)
        )
        sub["sc_S5d_high_insti"] = (0.35 * r_h12 + 0.25 * r_sue + 0.40 * insti_comp).where(
            (sub["rev_ratio_12m"] >= 0.95) & (sub["yoy_3m"] >= 10.0) & (sub["insti_lots_1m"] > 0)
        )
        non_cyc = ~sub["industry"].str.contains("建材營造|金融保險", na=False, regex=True)
        sub["sc_S5e_rev_insti_qual"] = (0.50 * rev_comp + 0.50 * insti_comp).where(
            non_cyc & (sub["rev_pos_3m"] >= 3) & (sub["yoy_1m"] > 0) & ((sub["insti_lots_1m"] > 0) | (sub["trust_lots_1m"] > 0))
        )
        sub["sc_BM_price_mom"] = (0.50 * r_m3 + 0.50 * r_m6).where(sub["mom_3m"].notna() & sub["mom_6m"].notna())

        sub["comp_rev"] = rev_comp
        sub["comp_insti"] = insti_comp
        sub["comp_trust"] = trust_comp
        sub["comp_mom"] = 0.5 * r_m3 + 0.5 * r_m6

        sc_cols = [c for c in sub.columns if c.startswith("sc_") or c.startswith("comp_")]
        for c in sc_cols:
            g[c] = np.nan
            g.loc[sub.index, c] = sub[c]
        by_ym[ym] = g
    return by_ym


def run_monthly_strategy(
    by_ym: dict[str, pd.DataFrame],
    cal: pd.DataFrame,
    score_col: str,
    k_in: int = 15,
    k_out: int = 35,
    cost_bps: float = 30.0,
    exec_price: str = "close",
    respect_lock: bool = True,
    custom_score_fn=None,
) -> dict:
    ret_col = "ret_next_c" if exec_price == "close" else "ret_next_o"
    yms = cal["rev_ym"].tolist()

    held_w: dict[str, float] = {}
    period_rets, two_way_turns, holdings_log, n_holdings = [], [], [], []
    lock_skips = 0
    delisted_held_slots = 0

    for ym in yms:
        g = by_ym.get(ym)
        if g is None or len(g) == 0:
            period_rets.append(0.0); two_way_turns.append(0.0); n_holdings.append(0); holdings_log.append((ym, []))
            continue

        sc_series = custom_score_fn(g) if custom_score_fn is not None else g[score_col]
        g_idx = g.set_index("code")
        valid_sc = pd.Series(sc_series.values, index=g["code"].values).dropna().sort_values(ascending=False)
        ranks = {code: rank_i + 1 for rank_i, code in enumerate(valid_sc.index)}

        target_codes: list[str] = []
        locked_keep: set[str] = set()
        for c in list(held_w.keys()):
            if held_w[c] <= 1e-9 or c not in g_idx.index or pd.isna(g_idx.at[c, ret_col]):
                continue
            if respect_lock and bool(g_idx.at[c, "lock_dn_ex"]):
                target_codes.append(c); locked_keep.add(c); lock_skips += 1
                continue
            rk = ranks.get(c)
            if rk is not None and rk <= k_out and bool(g_idx.at[c, "elig"]):
                target_codes.append(c)

        if len(target_codes) > k_in:
            unlocked = sorted([c for c in target_codes if c not in locked_keep], key=lambda c: ranks.get(c, 999999))
            target_codes = list(locked_keep) + unlocked[: max(0, k_in - len(locked_keep))]

        target_set = set(target_codes)
        for c in valid_sc.index:
            if len(target_codes) >= k_in:
                break
            if c in target_set:
                continue
            if respect_lock and bool(g_idx.at[c, "lock_up_ex"]):
                lock_skips += 1
                continue
            if pd.isna(g_idx.at[c, ret_col]):
                continue
            target_codes.append(c); target_set.add(c)

        w_per = 1.0 / k_in if len(target_codes) <= k_in else 1.0 / len(target_codes)
        target_w = {c: w_per for c in target_codes}

        all_codes = set(held_w.keys()) | set(target_w.keys())
        tw_turn = sum(abs(target_w.get(c, 0.0) - held_w.get(c, 0.0)) for c in all_codes)
        cost = tw_turn * (cost_bps / 1e4)

        gross_ret = 0.0
        end_vals: dict[str, float] = {}
        cash_w = max(0.0, 1.0 - sum(target_w.values()))
        for c, w in target_w.items():
            r_c = float(g_idx.at[c, ret_col])
            gross_ret += w * r_c
            end_vals[c] = w * (1.0 + r_c)
            if bool(g_idx.at[c, "is_delisted"]):
                delisted_held_slots += 1

        net_ret = gross_ret - cost
        tot_end = sum(end_vals.values()) + cash_w
        held_w = {c: v / tot_end for c, v in end_vals.items() if g_idx.at[c, "exit_type"] == "normal" and v > 0} if tot_end > 0 else {}

        period_rets.append(net_ret); two_way_turns.append(tw_turn); n_holdings.append(len(target_codes)); holdings_log.append((ym, target_codes))

    rets = np.array(period_rets, dtype=float)
    eq = np.cumprod(1.0 + rets)
    dd = (eq / np.maximum.accumulate(np.concatenate(([1.0], eq)))[1:] - 1.0) * 100.0
    d0 = pd.to_datetime(cal["t_exec"].iloc[0])
    d1 = pd.to_datetime(cal["t_next_exec"].iloc[-1])
    yrs = (d1 - d0).days / 365.25
    ann_scale = len(rets) / yrs
    cagr = (eq[-1] ** (1.0 / yrs) - 1.0) * 100.0
    sd = float(np.std(rets, ddof=1)) if len(rets) > 1 else 0.0
    tw_ann = float(np.sum(two_way_turns) / yrs * 100.0)

    return {
        "tot": round(float((eq[-1] - 1.0) * 100.0), 2),
        "cagr": round(float(cagr), 2),
        "vol": round(sd * np.sqrt(ann_scale) * 100.0, 2),
        "sharpe": round(float(np.mean(rets) / sd * np.sqrt(ann_scale)), 3) if sd > 0 else 0.0,
        "mdd_m": round(float(dd.min()), 2),
        "two_way_turn": round(tw_ann, 1),
        "one_way_turn": round(tw_ann / 2.0, 1),
        "avg_n": round(float(np.mean(n_holdings)), 1),
        "lock_skips": lock_skips,
        "delisted_slots": delisted_held_slots,
        "rets": rets,
        "eq": eq,
        "holdings_log": holdings_log,
        "yrs": round(yrs, 4),
    }


def benchmark_stats(rets: np.ndarray, cal: pd.DataFrame) -> dict:
    rets = np.asarray(rets, dtype=float)
    eq = np.cumprod(1.0 + rets)
    dd = (eq / np.maximum.accumulate(np.concatenate(([1.0], eq)))[1:] - 1.0) * 100.0
    d0 = pd.to_datetime(cal["t_exec"].iloc[0])
    d1 = pd.to_datetime(cal["t_next_exec"].iloc[-1])
    yrs = (d1 - d0).days / 365.25
    ann_scale = len(rets) / yrs
    sd = float(np.std(rets, ddof=1))
    return {
        "tot": round(float((eq[-1] - 1.0) * 100.0), 2),
        "cagr": round(float((eq[-1] ** (1.0 / yrs) - 1.0) * 100.0), 2),
        "vol": round(sd * np.sqrt(ann_scale) * 100.0, 2),
        "sharpe": round(float(np.mean(rets) / sd * np.sqrt(ann_scale)), 3) if sd > 0 else 0.0,
        "mdd_m": round(float(dd.min()), 2),
        "two_way_turn": 0.0,
        "one_way_turn": 0.0,
    }


def main():
    print("Building Strict-Limit-Up PIT monthly panel (2020-01..2026-11, excl 91xx TDR)...", flush=True)
    panel, cal, meta = build_monthly_panel(exclude_delisted=False, strict_close_limit=True)
    print("Panel meta:", json.dumps(meta, ensure_ascii=False), flush=True)

    by_ym = compute_scores(panel, adv_min=3e7, price_min=15.0)
    by_ym_inst = compute_scores(panel, adv_min=1e8, price_min=15.0, min_rev_k=1e5, exclude_sector_regex="建材營造|生技醫療|金融保險")

    bm0050 = benchmark_stats(cal["ret_0050_c"].values, cal)
    ew_rets = [float(by_ym[ym][by_ym[ym]["elig"]]["ret_next_c"].mean()) for ym in cal["rev_ym"]]
    bm_ew = benchmark_stats(np.array(ew_rets), cal)

    pre_mask = (cal["t_exec"] < "2024-01-01").values
    ai_mask = ~pre_mask
    pre_yrs = (pd.to_datetime("2024-01-11") - pd.to_datetime(cal["t_exec"].iloc[0])).days / 365.25
    ai_yrs = (pd.to_datetime(cal["t_next_exec"].iloc[-1]) - pd.to_datetime("2024-01-11")).days / 365.25
    b_pre = (np.prod(1.0 + cal["ret_0050_c"].values[pre_mask]) ** (1.0 / pre_yrs) - 1.0) * 100.0
    b_ai = (np.prod(1.0 + cal["ret_0050_c"].values[ai_mask]) ** (1.0 / ai_yrs) - 1.0) * 100.0

    print(f"[0050 Official TR] Full CAGR={bm0050['cagr']:+.2f}% Sh={bm0050['sharpe']:.3f} | Pre24={b_pre:+.2f}% | AI24+={b_ai:+.2f}%")
    print(f"[EW Liquid Univ  ] Full CAGR={bm_ew['cagr']:+.2f}% Sh={bm_ew['sharpe']:.3f}\n")

    strategies = [
        ("S1_營收年增加速", "sc_S1_rev_accel", by_ym),
        ("S2_營收創12M新高", "sc_S2_rev_high", by_ym),
        ("S3_去季節性驚喜SUE", "sc_S3_rev_sue", by_ym),
        ("S_REV_綜合月營收", "sc_REV_comp", by_ym),
        ("S4a_三大法人月度籌碼", "sc_S4a_insti_all", by_ym),
        ("S4b_投信主導月度籌碼", "sc_S4b_trust_only", by_ym),
        ("S4c_外資月度籌碼", "sc_S4c_foreign_only", by_ym),
        ("S5a_營收x法人共振(無價動)", "sc_S5a_rev_insti", by_ym),
        ("S5b_營收x投信共振(無價動)", "sc_S5b_rev_trust", by_ym),
        ("S5c_營收x法人x趨勢確認", "sc_S5c_rev_insti_mom", by_ym),
        ("S5d_營收創高x法人共振", "sc_S5d_high_insti", by_ym),
        ("S5e_營收x法人x穩定品質", "sc_S5e_rev_insti_qual", by_ym),
        ("S5f_機構級營收x法人(ADV1億)", "sc_S5a_rev_insti", by_ym_inst),
        ("S5g_機構級創高x法人(ADV1億)", "sc_S5d_high_insti", by_ym_inst),
        ("S5h_機構級共振x趨勢(ADV1億)", "sc_S5c_rev_insti_mom", by_ym_inst),
        ("BM_純價格動能3M6M", "sc_BM_price_mom", by_ym),
    ]

    summary_rows = []
    all_holdings_for_daily: dict[str, list] = {}
    wf_base_pool: dict[str, dict] = {}

    for name, col, ym_dict in strategies:
        for buf_lbl, k_in, k_out in [("15/35", 15, 35), ("15/15", 15, 15)]:
            r30 = run_monthly_strategy(ym_dict, cal, col, k_in=k_in, k_out=k_out, cost_bps=30.0)
            r40 = run_monthly_strategy(ym_dict, cal, col, k_in=k_in, k_out=k_out, cost_bps=40.0)
            pre_cagr = (np.prod(1.0 + r30["rets"][pre_mask]) ** (1.0 / pre_yrs) - 1.0) * 100.0
            ai_cagr = (np.prod(1.0 + r30["rets"][ai_mask]) ** (1.0 / ai_yrs) - 1.0) * 100.0
            summary_rows.append({
                "key": f"{name}|{buf_lbl}", "name": name, "score_col": col, "buf": buf_lbl,
                "k_in": k_in, "k_out": k_out,
                "cagr_30": r30["cagr"], "sharpe_30": r30["sharpe"], "vol_30": r30["vol"],
                "mdd_m_30": r30["mdd_m"], "tot_30": r30["tot"],
                "cagr_40": r40["cagr"], "sharpe_40": r40["sharpe"],
                "one_way_turn": r30["one_way_turn"], "two_way_turn": r30["two_way_turn"],
                "pre24_cagr_30": round(float(pre_cagr), 2), "ai24_cagr_30": round(float(ai_cagr), 2),
                "avg_n": r30["avg_n"], "lock_skips": r30["lock_skips"], "delisted_slots": r30["delisted_slots"],
            })
            if buf_lbl == "15/35":
                all_holdings_for_daily[name] = r30["holdings_log"]
                if name in ("S1_營收年增加速", "S2_營收創12M新高", "S3_去季節性驚喜SUE", "S_REV_綜合月營收", "S4a_三大法人月度籌碼", "S5a_營收x法人共振(無價動)", "S5c_營收x法人x趨勢確認", "S5d_營收創高x法人共振", "S5e_營收x法人x穩定品質"):
                    wf_base_pool[name] = r30
                print(
                    f"  {name:28s} | 30bp={r30['cagr']:+6.2f}% (Sh {r30['sharpe']:.3f}, MDDm {r30['mdd_m']:+6.2f}%) | "
                    f"40bp={r40['cagr']:+6.2f}% | 1W/2W={r30['one_way_turn']:4.0f}/{r30['two_way_turn']:4.0f}% | Pre24={pre_cagr:+6.2f}% AI24={ai_cagr:+6.2f}%"
                )

    # ── 倖存者偏差對照（StrictLU 下含下市股 vs 剔除下市股）──────────────────
    panel_surv, cal_surv, _ = build_monthly_panel(exclude_delisted=True, strict_close_limit=True)
    by_ym_surv = compute_scores(panel_surv, adv_min=3e7, price_min=15.0)
    surv_diffs = []
    for name, col in [
        ("S_REV_綜合月營收", "sc_REV_comp"),
        ("S4a_三大法人月度籌碼", "sc_S4a_insti_all"),
        ("S5a_營收x法人共振(無價動)", "sc_S5a_rev_insti"),
        ("S5c_營收x法人x趨勢確認", "sc_S5c_rev_insti_mom"),
        ("S5d_營收創高x法人共振", "sc_S5d_high_insti"),
    ]:
        rf = run_monthly_strategy(by_ym, cal, col, 15, 35, 30.0)
        rs = run_monthly_strategy(by_ym_surv, cal_surv, col, 15, 35, 30.0)
        surv_diffs.append({"name": name, "full_cagr": rf["cagr"], "surv_cagr": rs["cagr"], "bias_pp": round(rs["cagr"] - rf["cagr"], 2), "delisted_slots": rf["delisted_slots"]})

    # ── 參數鄰域高原網格（StrictLU + 30 bps）─────────────────────────────────
    plateau_rows = []
    for base_mode in ["pure_rev_insti", "with_mom_confirm"]:
        for k_in in [10, 15, 20, 25]:
            for k_out in [25, 35, 50, 70]:
                if k_out < k_in:
                    continue
                for w_rev in [0.0, 0.25, 0.50, 0.75, 1.0]:
                    w_insti = 1.0 - w_rev
                    if base_mode == "pure_rev_insti":
                        def _fn(g, wr=w_rev, wi=w_insti):
                            b_ok = (g["yoy_3m"] > 0) & (g["yoy_1m"] > 0) if wr > 0 else pd.Series(True, index=g.index)
                            f_ok = ((g["insti_lots_1m"] > 0) | (g["trust_lots_1m"] > 0)) if wi > 0 else pd.Series(True, index=g.index)
                            return (wr * g["comp_rev"] + wi * g["comp_insti"]).where(g["elig"] & b_ok & f_ok)
                    else:
                        def _fn(g, wr=w_rev, wi=w_insti):
                            b_ok = (g["yoy_3m"] > 0) & (g["yoy_1m"] > 0) if wr > 0 else pd.Series(True, index=g.index)
                            f_ok = ((g["insti_lots_1m"] > 0) | (g["trust_lots_1m"] > 0)) if wi > 0 else pd.Series(True, index=g.index)
                            return (0.8 * (wr * g["comp_rev"] + wi * g["comp_insti"]) + 0.2 * g["comp_mom"]).where(
                                g["elig"] & b_ok & f_ok & (g["mom_3m"] > 0)
                            )
                    r = run_monthly_strategy(by_ym, cal, "", k_in=k_in, k_out=k_out, cost_bps=30.0, custom_score_fn=_fn)
                    plateau_rows.append({
                        "mode": base_mode, "k_in": k_in, "k_out": k_out, "w_rev": w_rev,
                        "cagr": r["cagr"], "sharpe": r["sharpe"], "mdd_m": r["mdd_m"], "one_way_turn": r["one_way_turn"],
                    })

    # ── 嚴格 Walk-Forward 樣本外測試（9 個預設核心策略池，24M 滾動訓練 → 12M 純 OOS）──
    n_tot = len(cal)
    oos_rets, oos_0050, oos_picks, oos_holdings = [], [], [], []
    train_len, step_len = 24, 12
    for start_oos in range(train_len, n_tot, step_len):
        end_oos = min(n_tot, start_oos + step_len)
        tr_slice = slice(start_oos - train_len, start_oos)
        best_name, best_sh = None, -999.0
        for cname, cdict in wf_base_pool.items():
            tr_r = cdict["rets"][tr_slice]
            sd = np.std(tr_r, ddof=1)
            sh = float(np.mean(tr_r) / sd) if sd > 0 else -999.0
            if sh > best_sh:
                best_sh, best_name = sh, cname
        oos_r = wf_base_pool[best_name]["rets"][start_oos:end_oos]
        b_r = cal["ret_0050_c"].values[start_oos:end_oos]
        oos_rets.extend(oos_r.tolist())
        oos_0050.extend(b_r.tolist())
        oos_holdings.extend(wf_base_pool[best_name]["holdings_log"][start_oos:end_oos])
        oos_picks.append({
            "oos_window": f"{cal['t_exec'].iloc[start_oos]}..{cal['t_next_exec'].iloc[end_oos-1]}",
            "chosen": best_name,
            "train_sh_ann": round(best_sh * np.sqrt(12), 3),
            "oos_tot_pct": round(float((np.prod(1.0 + oos_r) - 1.0) * 100.0), 2),
            "bm0050_tot_pct": round(float((np.prod(1.0 + b_r) - 1.0) * 100.0), 2),
        })

    oos_cal = cal.iloc[train_len:].reset_index(drop=True)
    wf_stat = benchmark_stats(np.array(oos_rets), oos_cal)
    wf_bm = benchmark_stats(np.array(oos_0050), oos_cal)
    all_holdings_for_daily["WF_OOS"] = oos_holdings

    print(f"\n[WF-OOS StrictLU 24M->12M ({oos_cal['t_exec'].iloc[0]}..{oos_cal['t_next_exec'].iloc[-1]})]")
    print(f"  WF-OOS: CAGR={wf_stat['cagr']:+.2f}% Sh={wf_stat['sharpe']:.3f} MDDm={wf_stat['mdd_m']:.2f}% vs 0050 CAGR={wf_bm['cagr']:+.2f}% Sh={wf_bm['sharpe']:.3f}")
    for p_rec in oos_picks:
        print(f"    {p_rec['oos_window']} -> {p_rec['chosen']:24s} | OOS {p_rec['oos_tot_pct']:+6.1f}% vs 0050 {p_rec['bm0050_tot_pct']:+6.1f}%")

    # 流動性敏感度與 Jackknife 結果一併存檔
    liq_stress = []
    for desc, adv_m, min_rv, ex_rx in [
        ("ADV>=30M (基準)", 3e7, 0.0, ""),
        ("ADV>=50M", 5e7, 0.0, ""),
        ("ADV>=100M", 1e8, 0.0, ""),
        ("ADV>=200M", 2e8, 0.0, ""),
        ("ADV>=50M+月營收>=1億+排營建金融生技", 5e7, 1e5, "建材營造|生技醫療|金融保險"),
        ("ADV>=100M+月營收>=1億+排營建金融生技", 1e8, 1e5, "建材營造|生技醫療|金融保險"),
    ]:
        by_s = compute_scores(panel, adv_min=adv_m, price_min=15.0, min_rev_k=min_rv, exclude_sector_regex=ex_rx)
        row_l = {"tier": desc}
        for k_s, col in [("S_REV", "sc_REV_comp"), ("S5a", "sc_S5a_rev_insti"), ("S5c", "sc_S5c_rev_insti_mom"), ("S5d", "sc_S5d_high_insti")]:
            r = run_monthly_strategy(by_s, cal, col, 15, 35, 30.0)
            row_l[f"{k_s}_cagr"] = r["cagr"]
            row_l[f"{k_s}_sh"] = r["sharpe"]
        liq_stress.append(row_l)

    out_payload = {
        "meta": meta,
        "bm0050": bm0050,
        "bm0050_pre24_cagr": round(float(b_pre), 2),
        "bm0050_ai24_cagr": round(float(b_ai), 2),
        "bm_ew": bm_ew,
        "summary": summary_rows,
        "survivorship": surv_diffs,
        "plateau": plateau_rows,
        "liquidity_stress": liq_stress,
        "walk_forward": {
            "oos_start": oos_cal["t_exec"].iloc[0],
            "oos_end": oos_cal["t_next_exec"].iloc[-1],
            "wf_stat": wf_stat,
            "bm_stat": wf_bm,
            "folds": oos_picks,
        },
        "holdings_logs": all_holdings_for_daily,
    }
    (OUT_DIR / "monthly_lab_results.json").write_text(json.dumps(out_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved -> {OUT_DIR / 'monthly_lab_results.json'}", flush=True)


if __name__ == "__main__":
    main()
