"""路線 B1：資料審計（V2 倖存者偏差 + V8 異常跳價/分割）與無前視偏差月頻回測核心引擎。

嚴格規則：
1. 僅讀取 private/research/route_b1_monthly/b1_data.db 與 official_0050.csv。
2. 訊號日 T_sig（每月 10 日遇假日順延），嚴格僅使用 <= T_sig 之月營收、前一個完整曆月之法人籌碼、<= T_sig 之價格與流動性。
3. 成交日 T_exec = T_sig + 1 交易日（預設 T+1 收盤成交，可切換 T+1 開盤對照）。
4. 雙邊換手率（Two-way）= sum(|Δw|) / yrs * 100%；單邊換手率（One-way）= 雙邊 / 2。
   單邊成本 c bps 對每一次變動 |Δw| 扣除 |Δw| * c / 10000（買賣一輪 100% 換手即扣 2*c bps）。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd


# 2026-11-27：根目錄改由檔案位置推得（預設值與原本寫死的路徑相同），整個資料夾複製到別處時會讀副本，供演練使用。
def _find_root(start: Path) -> Path:
    """repo 根目錄：往上找含 uanalyze-mcp/holdings 的那一層（審查 F-07：從 frozen/route_b1/ 執行也要對）；找不到退回原本算法。"""
    for p in (start, *start.parents):
        if (p / "uanalyze-mcp" / "holdings").is_dir():
            return p
    return start.parents[2]


ROOT = _find_root(Path(__file__).resolve().parent)
WORK =ROOT / "private" / "research" / "route_b1_monthly"
DB_PATH = WORK / "b1_data.db"
OUT_DIR = WORK / "outputs"
OUT_DIR.mkdir(parents=True, exist_ok=True)
OFFICIAL_0050 = ROOT / "private" / "research" / "quant_20261124" / "red_team" / "raw" / "official_0050.csv"
MARKET_DB = ROOT / "private" / "data" / "market.db"


def load_official_0050_daily() -> pd.DataFrame:
    """與前輪紅隊 rt_common.official_tr('0050') 完全一致的官方 0050 含息還原序列。
    2026-11-27 修補（UA-A-02）：保留靜態 CSV 歷史區段完全不變，並自動接續 market.db 中更新之 0050 官方日 K，
    確保 2026-12-10 起前向紙上追蹤不再因靜態 CSV 停在 2026-11-24 而 KeyError。
    """
    d = pd.read_csv(OFFICIAL_0050)[["date", "open", "close"]].copy()
    con = sqlite3.connect(f"file:{MARKET_DB}?mode=ro", uri=True)
    adj = pd.read_sql("SELECT date, kind, factor FROM crash_adj WHERE code='0050'", con)
    csv_max = str(d["date"].max()) if len(d) else ""
    db_px = pd.read_sql(
        "SELECT date, open, close FROM prices WHERE code='0050' AND close > 0 AND date > ? ORDER BY date",
        con,
        params=(csv_max,),
    )
    con.close()
    if len(db_px):
        db_px["open"] = db_px["open"].fillna(db_px["close"])
        d = pd.concat([d, db_px], ignore_index=True)
    d = d.drop_duplicates("date", keep="first").sort_values("date").reset_index(drop=True)
    f_ev: dict[str, float] = {}
    has_split_dates: set[str] = set()
    for r in adj.itertuples(index=False):
        f_ev[r.date] = f_ev.get(r.date, 1.0) * float(r.factor)
        if r.kind in ("etf_split", "par_split"):
            has_split_dates.add(r.date)
    if "2025-06-18" not in has_split_dates:
        f_ev["2025-06-18"] = f_ev.get("2025-06-18", 1.0) * 4.0
    fac = d["date"].map(f_ev).fillna(1.0).values
    c = d["close"].values.astype(float)
    o = d["open"].values.astype(float)
    tr_c = np.ones(len(d))
    tr_o = np.ones(len(d))
    for i in range(1, len(d)):
        tr_c[i] = tr_c[i - 1] * (c[i] * fac[i] / c[i - 1])
        tr_o[i] = tr_c[i - 1] * (o[i] * fac[i] / c[i - 1])
    return pd.DataFrame({
        "date": d["date"],
        "raw_o": o,
        "raw_c": c,
        "tr_o": tr_o,
        "tr_c": tr_c,
        "ret_c": np.concatenate(([0.0], tr_c[1:] / tr_c[:-1] - 1.0)),
    })


def build_adj_lookup(con: sqlite3.Connection, extra_splits: list[tuple[str, str, float]] | None = None) -> dict[str, list[tuple[str, float]]]:
    """回傳 {code: sorted [(date, factor), ...]}。"""
    df = pd.read_sql("SELECT code, date, factor FROM adj_factors", con)
    # 若同一 code + date 同時有 ex 與 par_split，因子相乘
    grp = df.groupby(["code", "date"], as_index=False)["factor"].prod()
    lookup: dict[str, dict[str, float]] = {}
    for r in grp.itertuples(index=False):
        lookup.setdefault(r.code, {})[r.date] = float(r.factor)
    if extra_splits:
        for code, dt_s, fac in extra_splits:
            d = lookup.setdefault(code, {})
            d[dt_s] = d.get(dt_s, 1.0) * float(fac)
    return {c: sorted(m.items()) for c, m in lookup.items()}


def period_adj_factor(adj_list: list[tuple[str, float]], d0: str, d1: str) -> float:
    """區間 (d0, d1] 內所有官方除權息／減資／變更面額因子連乘。"""
    if not adj_list:
        return 1.0
    f = 1.0
    for d, v in adj_list:
        if d0 < d <= d1:
            f *= v
    return f


def audit_data_and_anomalies(extra_splits: list[tuple[str, str, float]] | None = None) -> dict:
    """全面審計資料完整度、V2 倖存者偏差補齊率與 V8 異常跳價（含上櫃未登錄之面額分割）。"""
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    cal = pd.read_sql("SELECT * FROM rebal_calendar ORDER BY rev_ym", con)
    dq = pd.read_sql("SELECT code, date, market, name, open, high, low, close, volume_lots, money FROM daily_quotes", con)
    rev = pd.read_sql("SELECT * FROM monthly_rev", con)
    mi = pd.read_sql("SELECT * FROM monthly_insti", con)
    da = pd.read_sql("SELECT * FROM delisted_audit", con)
    adj_lkp = build_adj_lookup(con, extra_splits=extra_splits)
    con.close()

    print("=== 1. DATA COVERAGE AUDIT ===")
    print(f"Rebal periods: {len(cal)} ({cal['rev_ym'].iloc[0]} -> {cal['rev_ym'].iloc[-1]}, exec {cal['t_exec'].iloc[0]} -> {cal['t_exec'].iloc[-1]})")
    q_by_d = dq.groupby("date")["code"].nunique()
    print(f"daily_quotes: {len(dq):,} rows, {dq['date'].nunique()} dates, stocks/day min={q_by_d.min()} median={int(q_by_d.median())} max={q_by_d.max()}")
    low_q = q_by_d[q_by_d < 1500]
    if len(low_q):
        print(f"  WARNING low-count quote dates ({len(low_q)}): {low_q.head(10).to_dict()}")

    r_by_ym = rev.groupby("ym")["code"].nunique()
    print(f"monthly_rev: {len(rev):,} rows, {rev['ym'].nunique()} months ({rev['ym'].min()}..{rev['ym'].max()}), stocks/mo min={r_by_ym.min()} median={int(r_by_ym.median())} max={r_by_ym.max()}")

    i_by_ym = mi.groupby("ym")["code"].nunique()
    print(f"monthly_insti: {len(mi):,} rows, {mi['ym'].nunique()} months ({mi['ym'].min()}..{mi['ym'].max()}), stocks/mo min={i_by_ym.min()} median={int(i_by_ym.median())} max={i_by_ym.max()}")

    print("\n=== 2. DELISTED / SURVIVORSHIP BIAS (V2) AUDIT ===")
    total_del = len(da)
    ok_del = int((da["status"] == "backfilled").sum())
    miss_del = da[da["status"] != "backfilled"]
    print(f"Delisted/revenue-gap stocks since 2020-01-01: {total_del} | FinMind backfilled: {ok_del} ({ok_del/max(1,total_del)*100:.1f}%) | Missing: {len(miss_del)}")
    if len(miss_del):
        print("  Missing sample:", miss_del[["code", "first_seen", "last_seen", "in_mops_rev", "status"]].head(20).to_dict("records"))

    # Check on each rebal t_sig what % of liquid stocks (money>=10M) have revenue data
    dq_sig = dq[dq["date"].isin(set(cal["t_sig"]))].copy()
    sig_to_revym = dict(zip(cal["t_sig"], cal["rev_ym"]))
    dq_sig["rev_ym"] = dq_sig["date"].map(sig_to_revym)
    rev_keys = set(zip(rev["code"], rev["ym"]))
    dq_sig["has_rev"] = [((c, ym) in rev_keys) for c, ym in zip(dq_sig["code"], dq_sig["rev_ym"])]
    cov_all = dq_sig.groupby("rev_ym")["has_rev"].mean()
    cov_liq = dq_sig[dq_sig["money"] >= 2e7].groupby("rev_ym")["has_rev"].mean()
    print(f"PIT revenue match rate on t_sig (all stocks): min={cov_all.min()*100:.1f}%, median={cov_all.median()*100:.1f}%")
    print(f"PIT revenue match rate on t_sig (money>=20M): min={cov_liq.min()*100:.1f}%, median={cov_liq.median()*100:.1f}%")

    print("\n=== 3. V8 ANOMALY / UNRECORDED SPLIT SCAN (adjacent t_exec returns) ===")
    exec_dates = cal["t_exec"].tolist() + ["2026-11-24"]
    dq_ex = dq[dq["date"].isin(set(exec_dates))].copy()
    px_piv = dq_ex.pivot(index="date", columns="code", values="close").reindex(exec_dates)
    mkt_map = dq.drop_duplicates("code", keep="last").set_index("code")["market"].to_dict()
    name_map = dq.drop_duplicates("code", keep="last").set_index("code")["name"].to_dict()

    anomalies = []
    for i in range(len(exec_dates) - 1):
        d0, d1 = exec_dates[i], exec_dates[i + 1]
        s0 = px_piv.loc[d0]
        s1 = px_piv.loc[d1]
        valid = s0.notna() & s1.notna() & (s0 > 0) & (s1 > 0)
        for code in valid[valid].index:
            p0, p1 = float(s0[code]), float(s1[code])
            fac = period_adj_factor(adj_lkp.get(code, []), d0, d1)
            ret = p1 * fac / p0 - 1.0
            if ret <= -0.45 or ret >= 2.00:
                anomalies.append({
                    "code": code,
                    "name": name_map.get(code, ""),
                    "market": mkt_map.get(code, ""),
                    "d0": d0,
                    "d1": d1,
                    "p0": p0,
                    "p1": p1,
                    "adj_fac": round(fac, 4),
                    "raw_ratio": round(p0 / p1, 3),
                    "adj_ret_pct": round(ret * 100.0, 2),
                })

    anom_df = pd.DataFrame(anomalies)
    print(f"Flagged extreme monthly moves (<= -45% or >= +200%): {len(anom_df)}")
    if len(anom_df):
        # Print sharp drops first (most likely unrecorded par-value splits or capital reductions)
        drops = anom_df[anom_df["adj_ret_pct"] <= -45.0].sort_values("adj_ret_pct")
        print(f"  Sharp drops (<= -45%): {len(drops)}")
        for r in drops.head(30).itertuples(index=False):
            print(f"    {r.code} {r.name:8s} ({r.market}) {r.d0}->{r.d1}: {r.p0:.2f}->{r.p1:.2f} (p0/p1={r.raw_ratio:.2f}, fac={r.adj_fac:.3f}, ret={r.adj_ret_pct:+.1f}%)")
        jumps = anom_df[anom_df["adj_ret_pct"] >= 200.0].sort_values("adj_ret_pct", ascending=False)
        print(f"  Sharp jumps (>= +200%): {len(jumps)}")
        for r in jumps.head(15).itertuples(index=False):
            print(f"    {r.code} {r.name:8s} ({r.market}) {r.d0}->{r.d1}: {r.p0:.2f}->{r.p1:.2f} (p0/p1={r.raw_ratio:.2f}, fac={r.adj_fac:.3f}, ret={r.adj_ret_pct:+.1f}%)")

    return {
        "periods": len(cal),
        "delisted_total": total_del,
        "delisted_backfilled": ok_del,
        "anomalies_count": len(anom_df),
        "anomalies": anomalies,
    }


if __name__ == "__main__":
    res = audit_data_and_anomalies()
    (OUT_DIR / "data_audit.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
