"""UAnalyze 5.0 Stage 1：全市場基本面資料湖 × 兩段式選股與會計品質排雷引擎（免持股 CSV）。

核心設計（依 2026-11-24 一手實測 MOPS 公開端點）：
1. Stage A（全市場毫秒底座）：
   - 批次同步 MOPS 全市場單季彙總表（ajax_t163sb04 綜合損益＋ajax_t163sb05 資產負債），
     涵蓋上市／上櫃一般業與金融、證券、金控、保險、異業逾 1,940 檔。
   - 自動執行同年度累計 → 真實單季差分還原（Q1=YTD，Q2=Q2-Q1，Q3=Q3-Q2，Q4=Q4-Q3），
     並回補全市場近 36 個月月營收（MOPS t21sc03，保留原產業分類不覆寫）。
   - 零外網、毫秒級計算全市場 1,989 檔：三率與 YoY/QoQ、營業費用飛輪（DOL）、本業獲利純度排雷、
     杜邦三因子（淨利率 × 資產週轉率 × 權益乘數）、ROE / ROA / 投入資本近似 ROIC、
     流動比率／負債比、公開版 Piotroski F-Score（7 項核心；若有本機 fin OCF 自動升級 9 項）
     與多月營收新高／連增／3M vs 12M 交叉／同月季節性常模比。
2. Stage B（候選池精細補齊）：
   - 全市場彙總表 t163sb05 不含單股「存貨」與「合約負債」細項與現金流量表；
     針對通過 Stage A 的候選股或指定清單，可按需呼叫 enrich_candidates() 補抓並永久快取
     MOPS 個股三表（t164sb03/04/05），解鎖精準存銷比、合約負債季增、FCF 與完整 9/9 F-Score。

嚴格遵守：只連官方公開白名單、零買賣推介禁語、零 LaTeX 數學語法、100% 確定性計算。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.fundamentals --sync --quarters 6 --months 13
  python -X utf8 -m holdings.fundamentals --screen three_margins_up --limit 20
  python -X utf8 -m holdings.fundamentals --stock 2330
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import sqlite3
import statistics
import sys
import threading
import uuid
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from public_data import PublicData, PublicDataError  # noqa: E402

from .ontology import build_funnel_trace, classify_business_model, screen_with_perturbation  # noqa: E402
from .store import Store, db_change_key  # noqa: E402

DISCLAIMER = (
    "免責聲明：本全市場基本面篩選與財務體質拆解完全由官方公開財報與月營收數據確定性計算，"
    "僅供客觀研究與條件檢核，不構成任何買進、賣出或個人化投資建議。"
)

MOPS_SUMMARY_SRC = "公開資訊觀測站 t163sb04／t163sb05 全市場彙總"
YTD_FLOW_FIELDS = (
    "revenue", "cogs", "gross", "opex", "op_inc", "non_op", "pretax", "net_parent", "eps",
)

# ── 一、季度與月份推算工具 ──────────────────────────────────────────────────

def latest_available_quarter(today: dt.date | None = None) -> tuple[int, int]:
    """依台股法定財報公告截止日（附 2 日緩衝）推算最新已完整公告之 (西元年, 季別)。"""
    d = today or dt.date.today()
    md = (d.month, d.day)
    if md >= (11, 16):
        return d.year, 3
    if md >= (8, 16):
        return d.year, 2
    if md >= (5, 17):
        return d.year, 1
    if md >= (4, 2):
        return d.year - 1, 4
    return d.year - 1, 3


def prev_quarter(year: int, season: int) -> tuple[int, int]:
    return (year, season - 1) if season > 1 else (year - 1, 4)


def recent_quarters(today: dt.date | None = None, n: int = 12, include_diff_anchor: bool = True) -> list[tuple[int, int]]:
    """回傳最近 n 個已公告季度（舊 → 新）。

    若 include_diff_anchor=True 且最舊一季非 Q1，會自動往前多帶 1 季，
    以利同年度累計損益精準差分還原為真實單季。
    """
    y, s = latest_available_quarter(today)
    seq: list[tuple[int, int]] = []
    for _ in range(max(1, n)):
        seq.append((y, s))
        y, s = prev_quarter(y, s)
    if include_diff_anchor and seq and seq[-1][1] > 1:
        seq.append(prev_quarter(*seq[-1]))
    seq.reverse()
    return seq


def latest_closed_revenue_month(today: dt.date | None = None) -> tuple[int, int]:
    """依月營收 10 號公告截止日推算最新完整已公告之 (西元年, 月份)。"""
    d = today or dt.date.today()
    y, m = d.year, d.month
    steps = 1 if d.day >= 11 else 2
    for _ in range(steps):
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return y, m


def recent_revenue_months(today: dt.date | None = None, n: int = 36) -> list[tuple[int, int]]:
    """回傳最近 n 個完整公告月營收之 (西元年, 月份) 清單（舊 → 新）。"""
    y, m = latest_closed_revenue_month(today)
    seq: list[tuple[int, int]] = []
    for _ in range(max(1, n)):
        seq.append((y, m))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    seq.reverse()
    return seq


def quarter_label(year: int, season: int) -> str:
    return f"{year}Q{season}"


def parse_quarter_label(label: str) -> tuple[int, int] | None:
    if not label or len(label) != 6 or label[4] != "Q":
        return None
    try:
        return int(label[:4]), int(label[5])
    except ValueError:
        return None


# ── 二、同年度累計 → 真實單季差分還原 ────────────────────────────────────────

def recompute_standalone_quarters(store: Store) -> int:
    """依本機 fin_market 內所有 *_ytd 欄位，同年度精準差分還原 *_q 真實單季值。

    規則：
    - Q1：單季 = YTD
    - Q2/Q3/Q4：僅當同公司同年度前一季（Q-1）存在時，單季 = 本季 YTD - 前季 YTD；
      若缺前季則單季維持 None（絕不以累計值冒充單季）。
    """
    rows = [dict(r) for r in store.db.execute("SELECT * FROM fin_market ORDER BY code, date")]
    by_key: dict[tuple[str, int, int], dict[str, Any]] = {}
    for r in rows:
        parsed = parse_quarter_label(r["date"])
        if parsed:
            by_key[(r["code"], parsed[0], parsed[1])] = r

    updates: list[tuple[Any, ...]] = []
    q_cols = [f"{f}_q" for f in YTD_FLOW_FIELDS]
    for (code, year, season), cur in by_key.items():
        if season == 1:
            vals = [cur.get(f"{f}_ytd") for f in YTD_FLOW_FIELDS]
        else:
            prev = by_key.get((code, year, season - 1))
            if prev is None:
                vals = [None] * len(YTD_FLOW_FIELDS)
            else:
                vals = []
                for f in YTD_FLOW_FIELDS:
                    a, b = cur.get(f"{f}_ytd"), prev.get(f"{f}_ytd")
                    vals.append(round(a - b, 2) if (a is not None and b is not None) else None)
        changed = any(cur.get(col) != v for col, v in zip(q_cols, vals))
        if changed:
            updates.append((*vals, code, cur["date"]))

    if updates:
        set_clause = ", ".join(f"{col}=?" for col in q_cols)
        store.db.executemany(
            f"UPDATE fin_market SET {set_clause} WHERE code=? AND date=?",
            updates,
        )
        store.db.commit()
    return len(updates)


# ── 三、全市場批次同步（斷點續抓＋永久快取） ─────────────────────────────────

def sync_market_financials(
    store: Store | None = None,
    *,
    quarters: int = 12,
    markets: tuple[str, ...] = ("sii", "otc"),
    today: dt.date | None = None,
    pd: PublicData | None = None,
    force: bool = False,
    log=print,
) -> dict[str, Any]:
    """從 MOPS 全市場單季彙總表（t163sb04 + t163sb05）同步全市場損益與資產負債至 fin_market。"""
    store = store or Store()
    pd = pd or PublicData()
    qlist = recent_quarters(today, n=quarters, include_diff_anchor=True)
    fetched_pairs = 0
    skipped_pairs = 0
    total_rows = 0
    errors: list[str] = []

    for year, season in qlist:
        q_lbl = quarter_label(year, season)
        roc_year = year - 1911
        for mkt in markets:
            if not force and store.fetched("fin_market", mkt, q_lbl):
                skipped_pairs += 1
                continue
            try:
                inc_map, _ = pd.market_income_summary(mkt, roc_year, season)
                bs_map, _ = pd.market_balance_summary(mkt, roc_year, season)
            except (PublicDataError, Exception) as e:
                errors.append(f"{q_lbl} {mkt}: {e}")
                log(f"[fin_market] {q_lbl} {mkt} 抓取失敗：{e}")
                continue

            all_codes = sorted(set(inc_map) | set(bs_map))
            if not all_codes:
                log(f"[fin_market] {q_lbl} {mkt} 尚無公告資料，略過")
                continue

            batch: list[dict[str, Any]] = []
            name_batch: list[dict[str, Any]] = []
            for code in all_codes:
                inc = inc_map.get(code) or {}
                bs = bs_map.get(code) or {}
                nm = inc.get("name") or bs.get("name")
                if nm and len(code) == 4 and code.isdigit():
                    name_batch.append({"code": code, "market": mkt, "name": nm})
                batch.append({
                    "code": code,
                    "date": q_lbl,
                    "market": mkt,
                    "sector_type": inc.get("sector_type") or "general",
                    "revenue_q": None, "cogs_q": None, "gross_q": None, "opex_q": None,
                    "op_inc_q": None, "non_op_q": None, "pretax_q": None, "net_parent_q": None, "eps_q": None,
                    "revenue_ytd": inc.get("revenue_ytd"),
                    "cogs_ytd": inc.get("cogs_ytd"),
                    "gross_ytd": inc.get("gross_ytd"),
                    "opex_ytd": inc.get("opex_ytd"),
                    "op_inc_ytd": inc.get("op_inc_ytd"),
                    "non_op_ytd": inc.get("non_op_ytd"),
                    "pretax_ytd": inc.get("pretax_ytd"),
                    "net_parent_ytd": inc.get("net_parent_ytd"),
                    "eps_ytd": inc.get("eps_ytd"),
                    "current_assets": bs.get("current_assets"),
                    "non_current_assets": bs.get("non_current_assets"),
                    "total_assets": bs.get("total_assets"),
                    "current_liab": bs.get("current_liab"),
                    "non_current_liab": bs.get("non_current_liab"),
                    "total_liab": bs.get("total_liab"),
                    "share_capital": bs.get("share_capital"),
                    "equity_parent": bs.get("equity_parent"),
                    "equity_total": bs.get("equity_total"),
                    "nav_per_share": bs.get("nav_per_share"),
                    "src": MOPS_SUMMARY_SRC,
                })
            n = store.upsert("fin_market", batch)
            if name_batch:
                # 只補寫 names 表中缺席的代號，避免蓋掉主表格式
                existing = set(store.names().keys())
                missing_names = [x for x in name_batch if x["code"] not in existing]
                if missing_names:
                    store.upsert("names", missing_names)
            store.mark("fin_market", mkt, q_lbl, n)
            fetched_pairs += 1
            total_rows += n
            log(f"[fin_market] {q_lbl} {mkt}：同步 {n} 檔")

    diff_updated = recompute_standalone_quarters(store)
    log(f"[fin_market] 完成：新抓 {fetched_pairs} 組（略過已同步 {skipped_pairs} 組），單季差分更新 {diff_updated} 列")
    return {
        "quarters_requested": [quarter_label(y, s) for y, s in qlist],
        "fetched_pairs": fetched_pairs,
        "skipped_pairs": skipped_pairs,
        "total_rows_written": total_rows,
        "standalone_diff_updated": diff_updated,
        "errors": errors,
    }


def sync_market_revenue_history(
    store: Store | None = None,
    *,
    months: int = 36,
    markets: tuple[str, ...] = ("sii", "otc"),
    today: dt.date | None = None,
    pd: PublicData | None = None,
    force: bool = False,
    max_requests: int | None = None,
    log=print,
) -> dict[str, Any]:
    """回補全市場近 N 個月月營收（MOPS t21sc03，支援 120 個月／10 年分段續傳），保留既有產業分類欄位不覆寫遺失。"""
    store = store or Store()
    pd = pd or PublicData()

    # 先從既有 revenue 表建立 code -> industry 查表（避免 MOPS t21sc03 缺產業別覆蓋為空）
    ind_map: dict[str, str] = {}
    for r in store.db.execute("SELECT code, industry FROM revenue WHERE industry IS NOT NULL AND industry != '' ORDER BY date"):
        ind_map[r["code"]] = r["industry"]

    mlist = recent_revenue_months(today, n=months)
    # 由新到舊分段補抓（中斷續傳時優先確保近幾年完整，再逐段往 10 年前推進）
    mlist_desc = list(reversed(mlist))
    requests_sent = 0
    fetched = 0
    skipped = 0
    total_rows = 0
    errors: list[str] = []
    stop_early = False

    for year, month in mlist_desc:
        if stop_early:
            break
        ym = f"{year:04d}-{month:02d}"
        roc_year = year - 1911
        for mkt in markets:
            if max_requests is not None and requests_sent >= int(max_requests):
                stop_early = True
                break
            if not force and store.fetched("rev_hist", mkt, ym):
                skipped += 1
                continue
            # 若該月已有 OpenAPI 全市場完整資料（>= 700 檔含產業別），標記並跳過，保留 OpenAPI 產業別
            existing_cnt = store.db.execute(
                "SELECT COUNT(*) FROM revenue r JOIN names n ON r.code=n.code WHERE r.date=? AND n.market=? AND r.industry != ''",
                (ym, mkt),
            ).fetchone()[0]
            if not force and existing_cnt >= 700:
                store.mark("rev_hist", mkt, ym, existing_cnt)
                skipped += 1
                continue

            requests_sent += 1
            try:
                table, _ = pd.market_monthly_revenue(mkt, roc_year, month)
            except (PublicDataError, Exception) as e:
                err_s = str(e)
                errors.append(f"{ym} {mkt}: {err_s}")
                log(f"[rev_hist] {ym} {mkt} 抓取失敗：{err_s}")
                if "過於頻繁" in err_s or "10054" in err_s or "429" in err_s:
                    log("[rev_hist] 偵測到 MOPS 限流／斷線訊號，安全保留進度並中止本輪")
                    stop_early = True
                    break
                continue

            if not table:
                continue

            rows: list[dict[str, Any]] = []
            for code, rec in table.items():
                if not (len(code) == 4 and code.isdigit()):
                    continue
                rows.append({
                    "code": code,
                    "date": ym,
                    "revenue": rec.get("revenue"),
                    "yoy": rec.get("yoy_pct"),
                    "mom": rec.get("mom_pct"),
                    "cum_yoy": rec.get("cum_yoy_pct"),
                    "industry": ind_map.get(code, ""),
                    "src": rec.get("_src") or f"MOPS t21sc03 ({ym})",
                })
            if rows:
                n = store.upsert("revenue", rows)
                store.mark("rev_hist", mkt, ym, n)
                fetched += 1
                total_rows += n
                log(f"[rev_hist] {ym} {mkt}：回補 {n} 檔")

    log(f"[rev_hist] 完成：新補 {fetched} 組（略過 {skipped} 組），寫入 {total_rows} 列")
    return {
        "months_requested": [f"{y:04d}-{m:02d}" for y, m in mlist],
        "fetched_pairs": fetched,
        "skipped_pairs": skipped,
        "total_rows_written": total_rows,
        "stopped_early": stop_early,
        "errors": errors,
    }


def sync_fin_filing_dates(
    store: Store | None = None,
    *,
    codes: list[str] | None = None,
    years: int = 3,
    today: dt.date | None = None,
    pd: PublicData | None = None,
    force: bool = False,
    max_requests: int | None = None,
    recent_refresh_days: int = 7,
    throttle_backoff_s: float = 65.0,
    sleep=None,
    log=print,
) -> dict[str, Any]:
    """從證交所公開電子書系統（doc.twse.com.tw/server-java/t57sb01）批次同步各股實際財報上傳日期至 fin_filing_dates。

    - 若未指定 codes，預設優先同步 16 條細分供應鏈成員（可改傳完整代號清單分批補齊全市場）。
    - 已結束超過 1 年之歷史民國年以 fetch_log('filing_y', code, roc_year) 永久快取跳過，支援斷點續跑；
      頁面正常但該年沒有財報（例如當年尚未上市）也記為已抓（0 筆），不再每晚重抓。
    - 近兩年（還會新增季報）以 fetch_log('filing_recent', ...) 記錄抓取日，recent_refresh_days 天內不重抓，
      避免全市場批次每晚把請求額度花在重抓近兩年、永遠推不到後面的代號。
    - 遇「查詢過量」限流頁先暫停 throttle_backoff_s 秒重試一次，仍被擋就停止本批（下次續跑）。
    """
    if sleep is None:
        import time as _time
        sleep = _time.sleep

    def _recent_fetch_date(code_: str, ry_key_: str) -> str | None:
        row = store.db.execute(
            "SELECT fetched_at FROM fetch_log WHERE kind='filing_recent' AND market=? AND date=?", (code_, ry_key_)
        ).fetchone()
        if not row or not row[0]:
            return None
        return str(row[0])[:10]

    store = store or Store()
    pd = pd or PublicData()
    today = today or dt.date.today()
    if codes is None:
        from .peers import load_supply_chains
        chains = load_supply_chains()
        codes = sorted({str(m.get("code") or "").strip() for ch in chains.values() for m in ch.get("members", []) if m.get("code")})
    else:
        codes = [str(c).strip() for c in codes if str(c).strip()]

    cur_roc = today.year - 1911
    roc_years = [cur_roc - k for k in range(max(1, int(years)))]
    fetched = 0
    skipped = 0
    total_rows = 0
    errors: list[str] = []
    stop_early = False

    # 預先過濾已快取項目並依「未抓過優先 -> 最久未更新優先 -> 原順序」排序，防止低額度下前段代號每滿 7 天搶走配額導致後段飢餓
    pending_tasks: list[tuple[int, str, int, int, str, int, bool]] = []
    for c_idx, code in enumerate(codes):
        for r_idx, ry in enumerate(roc_years):
            ry_key = str(ry)
            is_settled_year = ry <= cur_roc - 2
            prev_day: str | None = None
            if not force:
                if is_settled_year and store.fetched("filing_y", code, ry_key):
                    skipped += 1
                    continue
                if not is_settled_year:
                    prev_day = _recent_fetch_date(code, ry_key)
                    if prev_day:
                        try:
                            if (today - dt.date.fromisoformat(prev_day)).days < int(recent_refresh_days):
                                skipped += 1
                                continue
                        except ValueError:
                            prev_day = None
            pending_tasks.append((0 if prev_day is None else 1, prev_day or "", c_idx, r_idx, code, ry, is_settled_year))

    pending_tasks.sort(key=lambda x: (x[0], x[1], x[2], x[3]))

    for _, _, _, _, code, ry, is_settled_year in pending_tasks:
        if max_requests is not None and fetched >= int(max_requests):
            stop_early = True
            break
        ry_key = str(ry)
        fetched += 1
        rows = None
        for attempt in (0, 1):
            try:
                rows, _ = pd.stock_ebook_filing_dates(code, ry)
                break
            except (PublicDataError, Exception) as e:
                err_s = str(e)
                if attempt == 0 and "查詢過量" in err_s:
                    log(f"[filing_dates] {code} 民國 {ry} 遇查詢過量限流，暫停 {throttle_backoff_s:.0f} 秒後重試一次")
                    sleep(throttle_backoff_s)
                    continue
                errors.append(f"{code} {ry}: {err_s}")
                log(f"[filing_dates] {code} 民國 {ry} 抓取失敗：{err_s}")
                if any(k in err_s for k in ("過於頻繁", "查詢過量", "429", "10054")):
                    stop_early = True
                break
        if rows is None:
            if stop_early:
                break
            continue
        n = store.upsert("fin_filing_dates", rows) if rows else 0
        total_rows += n
        # 抓取日用注入的 today 記錄，與 recent_refresh_days 比較基準一致（不混用真實時鐘）
        store.mark("filing_y" if is_settled_year else "filing_recent", code, ry_key, n,
                   fetched_at=dt.datetime.combine(today, dt.datetime.now().time()).isoformat(timespec="seconds"))
        if rows:
            log(f"[filing_dates] {code} 民國 {ry}：寫入 {n} 季實際上傳日（最新 {rows[-1]['date']} -> {rows[-1]['filed_date']}）")

    log(f"[filing_dates] 完成：實抓 {fetched} 次（略過 {skipped} 次），寫入 {total_rows} 筆實際財報公告日")
    return {
        "codes_count": len(codes),
        "roc_years": roc_years,
        "fetched_requests": fetched,
        "skipped_requests": skipped,
        "total_rows_written": total_rows,
        "stopped_early": stop_early,
        "errors": errors,
    }


def enrich_candidates(
    codes: list[str],
    store: Store | None = None,
    *,
    n_quarters: int = 5,
    pd: PublicData | None = None,
    log=print,
) -> dict[str, str]:
    """Stage B：針對通過 Stage A 粗篩的候選池按需補抓 MOPS 個股三表（存貨、合約負債、OCF/CAPEX/FCF）。"""
    from . import fin_update
    store = store or Store()
    pd = pd or PublicData()
    names = store.names()
    status: dict[str, str] = {}
    for code in codes:
        mkt = (names.get(code) or {}).get("market")
        if mkt not in ("sii", "otc"):
            status[code] = "非上市櫃或查無市場別，略過"
            continue
        try:
            msg = fin_update.update_code(store, pd, code, mkt, n=n_quarters)
            status[code] = msg
            log(f"[Stage B 精煉] {code}：{msg}")
        except PublicDataError as e:
            status[code] = f"失敗：{e}"
            log(f"[Stage B 精煉] {code} 失敗：{e}")
    return status


# ── 四、全市場基本面指標計算（零外網、毫秒級） ──────────────────────────────

def _safe_pct(num: float | None, den: float | None, nd: int = 1) -> float | None:
    if num is None or den is None or den == 0:
        return None
    return round(num / den * 100.0, nd)


def _safe_ratio(num: float | None, den: float | None, nd: int = 2) -> float | None:
    if num is None or den is None or den <= 0:
        return None
    return round(num / den, nd)


def _avg_pos(a: float | None, b: float | None) -> float | None:
    vals = [x for x in (a, b) if x is not None and x > 0]
    return (sum(vals) / len(vals)) if vals else None


def _shift_quarter_label(label: str, delta: int) -> str | None:
    parsed = parse_quarter_label(label)
    if not parsed:
        return None
    idx = parsed[0] * 4 + (parsed[1] - 1) + delta
    return quarter_label(idx // 4, (idx % 4) + 1)


def _consecutive_4_rows(by_q: dict[str, dict[str, Any]], end_label: str, offset: int = 0) -> list[dict[str, Any]]:
    """依季別標籤嚴格取出連續 4 季資料（舊→新）；缺任一季即回空清單，防止跨期拼湊假 TTM。"""
    labels = [_shift_quarter_label(end_label, offset - k) for k in (3, 2, 1, 0)]
    if any(lb is None or lb not in by_q for lb in labels):
        return []
    return [by_q[lb] for lb in labels]  # type: ignore[index]


def _sum4(rows: list[dict[str, Any]], key: str) -> float | None:
    if len(rows) != 4:
        return None
    # 雙重保險：確認 4 列之季別標籤嚴格連續相鄰
    for i in range(3):
        nxt = _shift_quarter_label(rows[i].get("date") or "", 1)
        if nxt != rows[i + 1].get("date"):
            return None
    vals = [r.get(key) for r in rows]
    if any(v is None for v in vals):
        return None
    return round(sum(vals), 2)


def _compute_revenue_series_metrics(rev_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """從單一標的之多月營收序列（舊→新）計算創高、連增、3M vs 12M 交叉與同月季節性常模。"""
    if not rev_rows:
        return {}
    last = rev_rows[-1]
    revs = [(r["date"], r["revenue"]) for r in rev_rows if r.get("revenue") is not None and r["revenue"] > 0]
    n_months = len(revs)
    out: dict[str, Any] = {
        "rev_month": last["date"],
        "rev_latest": last.get("revenue"),
        "yoy": round(last["yoy"], 1) if last.get("yoy") is not None else None,
        "mom": round(last["mom"], 1) if last.get("mom") is not None else None,
        "cum_yoy": round(last["cum_yoy"], 1) if last.get("cum_yoy") is not None else None,
        "rev_accel": (
            round(last["yoy"] - last["cum_yoy"], 1)
            if (last.get("yoy") is not None and last.get("cum_yoy") is not None)
            else None
        ),
        "rev_months_count": n_months,
        "rev_is_new_high": False,
        "rev_yoy_streak": 0,
        "rev_3m_vs_12m_pct": None,
        "rev_seasonal_ratio": None,
        "rev_seasonal_z": None,
    }
    # 連續單月年增為正之月數
    streak = 0
    for r in reversed(rev_rows):
        if r.get("yoy") is not None and r["yoy"] > 0:
            streak += 1
        else:
            break
    out["rev_yoy_streak"] = streak

    if n_months >= 6:
        cur_val = revs[-1][1]
        prev_max = max(v for _, v in revs[:-1])
        out["rev_is_new_high"] = bool(cur_val > prev_max)

    if n_months >= 12:
        ma3 = sum(v for _, v in revs[-3:]) / 3.0
        ma12 = sum(v for _, v in revs[-12:]) / 12.0
        if ma12 > 0:
            out["rev_3m_vs_12m_pct"] = round((ma3 / ma12 - 1.0) * 100.0, 1)

    # 歷年同月季節性常模比（需至少 2 年同月歷史比較）
    cur_ym, cur_v = revs[-1] if revs else (None, None)
    if cur_ym and cur_v is not None and len(cur_ym) >= 7:
        mm = cur_ym[5:7]
        same_m = [v for ym, v in revs[:-1] if len(ym) >= 7 and ym[5:7] == mm]
        if same_m:
            mean_m = statistics.mean(same_m)
            if mean_m > 0:
                out["rev_seasonal_ratio"] = round(cur_v / mean_m, 2)
            if len(same_m) >= 2:
                sd = statistics.stdev(same_m)
                if sd > 0:
                    out["rev_seasonal_z"] = round((cur_v - mean_m) / sd, 2)
    return out


def _compute_single_fin_metrics(
    fm_rows: list[dict[str, Any]],
    fin_rows: list[dict[str, Any]],
    *,
    is_financial_model: bool = False,
) -> dict[str, Any]:
    """由單股之 fin_market（舊→新）與選用精細 fin（舊→新）計算全套基本面與會計品質指標。"""
    out: dict[str, Any] = {}
    if fm_rows:
        last = fm_rows[-1]
        # 嚴格依季別標籤查找前一季與去年同季，避免缺季時用位置索引錯配 QoQ 或 TTM
        by_q = {r["date"]: r for r in fm_rows}
        prev_lbl = _shift_quarter_label(last["date"], -1)
        yago_lbl = _shift_quarter_label(last["date"], -4)
        prev = by_q.get(prev_lbl) if prev_lbl else None
        yago = by_q.get(yago_lbl) if yago_lbl else None

        sector_type = last.get("sector_type") or "general"
        out["fin_quarter"] = last["date"]
        out["fin_quarters_count"] = len(fm_rows)
        out["sector_type"] = sector_type

        # 單季三率與費用率
        gm_q = _safe_pct(last.get("gross_q"), last.get("revenue_q")) if (last.get("revenue_q") or 0) > 0 else None
        om_q = _safe_pct(last.get("op_inc_q"), last.get("revenue_q")) if (last.get("revenue_q") or 0) > 0 else None
        nm_q = _safe_pct(last.get("net_parent_q"), last.get("revenue_q")) if (last.get("revenue_q") or 0) > 0 else None
        opex_r_q = _safe_pct(last.get("opex_q"), last.get("revenue_q")) if (last.get("revenue_q") or 0) > 0 else None

        gm_prev = _safe_pct(prev.get("gross_q"), prev.get("revenue_q")) if (prev and (prev.get("revenue_q") or 0) > 0) else None
        om_prev = _safe_pct(prev.get("op_inc_q"), prev.get("revenue_q")) if (prev and (prev.get("revenue_q") or 0) > 0) else None
        nm_prev = _safe_pct(prev.get("net_parent_q"), prev.get("revenue_q")) if (prev and (prev.get("revenue_q") or 0) > 0) else None

        gm_yago = _safe_pct(yago.get("gross_q"), yago.get("revenue_q")) if (yago and (yago.get("revenue_q") or 0) > 0) else None
        om_yago = _safe_pct(yago.get("op_inc_q"), yago.get("revenue_q")) if (yago and (yago.get("revenue_q") or 0) > 0) else None
        nm_yago = _safe_pct(yago.get("net_parent_q"), yago.get("revenue_q")) if (yago and (yago.get("revenue_q") or 0) > 0) else None
        opex_r_yago = _safe_pct(yago.get("opex_q"), yago.get("revenue_q")) if (yago and (yago.get("revenue_q") or 0) > 0) else None

        gm_yoy_pp = round(gm_q - gm_yago, 2) if (gm_q is not None and gm_yago is not None) else None
        om_yoy_pp = round(om_q - om_yago, 2) if (om_q is not None and om_yago is not None) else None
        nm_yoy_pp = round(nm_q - nm_yago, 2) if (nm_q is not None and nm_yago is not None) else None
        opex_dilution_pp = round(opex_r_yago - opex_r_q, 2) if (opex_r_yago is not None and opex_r_q is not None) else None

        gm_qoq_pp = round(gm_q - gm_prev, 2) if (gm_q is not None and gm_prev is not None) else None
        om_qoq_pp = round(om_q - om_prev, 2) if (om_q is not None and om_prev is not None) else None
        nm_qoq_pp = round(nm_q - nm_prev, 2) if (nm_q is not None and nm_prev is not None) else None

        rev_q_yoy = (
            round((last["revenue_q"] / yago["revenue_q"] - 1.0) * 100.0, 1)
            if (yago and last.get("revenue_q") is not None and (yago.get("revenue_q") or 0) > 0)
            else None
        )
        op_inc_q_yoy = (
            round((last["op_inc_q"] / yago["op_inc_q"] - 1.0) * 100.0, 1)
            if (yago and last.get("op_inc_q") is not None and (yago.get("op_inc_q") or 0) > 0)
            else None
        )
        dol = (
            round(op_inc_q_yoy / rev_q_yoy, 2)
            if (rev_q_yoy is not None and rev_q_yoy >= 5.0 and op_inc_q_yoy is not None and op_inc_q_yoy > 0)
            else None
        )

        # 近四季滾動（TTM）——嚴格依季別標籤驗證最新 4 季連續且皆有真實單季值
        last4 = _consecutive_4_rows(by_q, last["date"], offset=0)
        ttm_rev = _sum4(last4, "revenue_q")
        ttm_gross = _sum4(last4, "gross_q")
        ttm_opex = _sum4(last4, "opex_q")
        ttm_op_inc = _sum4(last4, "op_inc_q")
        ttm_non_op = _sum4(last4, "non_op_q")
        ttm_pretax = _sum4(last4, "pretax_q")
        ttm_net_parent = _sum4(last4, "net_parent_q")
        ttm_eps = _sum4(last4, "eps_q")
        op_margin_ttm = _safe_pct(ttm_op_inc, ttm_rev) if (ttm_rev and ttm_rev > 0) else None

        # 資產負債表與杜邦三因子
        ta_now, ta_yago = last.get("total_assets"), (yago.get("total_assets") if yago else None)
        eq_now, eq_yago = last.get("equity_parent"), (yago.get("equity_parent") if yago else None)
        eqt_now, eqt_yago = last.get("equity_total"), (yago.get("equity_total") if yago else None)
        ncl_now, ncl_yago = last.get("non_current_liab"), (yago.get("non_current_liab") if yago else None)

        avg_ta = _avg_pos(ta_now, ta_yago)
        avg_eq = _avg_pos(eq_now, eq_yago)

        roe_ttm = _safe_pct(ttm_net_parent, avg_eq) if (avg_eq and avg_eq > 0 and (eq_now or 0) > 0) else None
        roa_ttm = _safe_pct(ttm_net_parent, avg_ta) if (avg_ta and avg_ta > 0) else None
        asset_turnover = _safe_ratio(ttm_rev, avg_ta, 2) if (ttm_rev is not None and avg_ta) else None
        equity_multiplier = _safe_ratio(avg_ta, avg_eq, 2) if (avg_ta and avg_eq and (eq_now or 0) > 0) else None
        net_margin_ttm = _safe_pct(ttm_net_parent, ttm_rev) if (ttm_rev and ttm_rev > 0) else None

        # 投入資本近似 ROIC（總權益＋非流動負債；有效稅率採 TTM 實際稅率夾在 0%～35%，無法算則預設 20%）
        ic_now = ((eqt_now or 0.0) + (ncl_now or 0.0)) if (eqt_now is not None and eqt_now > 0) else None
        ic_yago = ((eqt_yago or 0.0) + (ncl_yago or 0.0)) if (eqt_yago is not None and eqt_yago > 0) else None
        avg_ic = _avg_pos(ic_now, ic_yago)
        if ttm_pretax and ttm_pretax > 0 and ttm_net_parent is not None:
            eff_tax = max(0.0, min(0.35, 1.0 - (ttm_net_parent / ttm_pretax)))
        else:
            eff_tax = 0.20
        roic_approx = (
            round(ttm_op_inc * (1.0 - eff_tax) / avg_ic * 100.0, 1)
            if (sector_type == "general" and ttm_op_inc is not None and avg_ic and avg_ic > 0)
            else None
        )

        # 償債與流動性
        current_ratio = _safe_ratio(last.get("current_assets"), last.get("current_liab"), 2)
        current_ratio_yago = _safe_ratio(yago.get("current_assets"), yago.get("current_liab"), 2) if yago else None
        debt_ratio = _safe_pct(last.get("total_liab"), ta_now) if (ta_now and ta_now > 0) else None
        lt_debt_ratio = _safe_pct(ncl_now, ta_now) if (ta_now and ta_now > 0 and ncl_now is not None) else None
        lt_debt_ratio_yago = (
            _safe_pct(ncl_yago, ta_yago)
            if (yago and ta_yago and ta_yago > 0 and ncl_yago is not None)
            else None
        )

        # 本業獲利純度與業外灌水排雷（嚴格覆蓋負稅前、本業虧損與高現金生息好公司區辨）
        core_purity = None
        core_purity_raw = None
        non_op_share = None
        non_op_trap = False
        op_loss_flag = False
        non_op_loss_flag = False
        non_op_inflated_flag = False
        non_op_trap_reason = None
        non_op_benign_note = None
        if sector_type == "general":
            if ttm_op_inc is not None and ttm_op_inc <= 0:
                core_purity_raw = round(ttm_op_inc / abs(ttm_pretax) * 100.0, 1) if (ttm_pretax and ttm_pretax != 0) else 0.0
                core_purity = core_purity_raw
                if ttm_non_op is not None and ttm_pretax and ttm_pretax > 0:
                    non_op_share = round(ttm_non_op / ttm_pretax * 100.0, 1)
                non_op_trap = True
                op_loss_flag = True
                non_op_trap_reason = "op_loss"
            elif ttm_pretax is not None and ttm_pretax <= 0:
                core_purity_raw = 0.0
                core_purity = 0.0
                if ttm_non_op is not None and ttm_pretax != 0:
                    non_op_share = round(ttm_non_op / abs(ttm_pretax) * 100.0, 1)
                non_op_trap = True
                non_op_loss_flag = True
                non_op_trap_reason = "non_op_loss"
            elif ttm_pretax is not None and ttm_pretax > 0 and ttm_op_inc is not None:
                core_purity_raw = round(ttm_op_inc / ttm_pretax * 100.0, 1)
                core_purity = min(100.0, max(0.0, core_purity_raw))
                if ttm_non_op is not None:
                    non_op_share = round(ttm_non_op / ttm_pretax * 100.0, 1)
                q_nop_ok = True
                if last.get("non_op_q") is not None and last.get("op_inc_q") is not None and last["op_inc_q"] > 0:
                    q_nop_ok = (last["non_op_q"] <= last["op_inc_q"] * 0.60)
                is_cash_rich_interest = bool(
                    non_op_share is not None and 20.0 < non_op_share <= 35.0
                    and op_margin_ttm is not None and op_margin_ttm >= 15.0
                    and debt_ratio is not None and debt_ratio <= 40.0
                    and q_nop_ok
                )
                if is_cash_rich_interest:
                    non_op_trap = False
                    non_op_benign_note = "高營益低負債常態利息／匯兌收益"
                else:
                    non_op_trap = bool(non_op_share is not None and non_op_share > 20.0)
                    if non_op_trap:
                        non_op_inflated_flag = True
                        non_op_trap_reason = "non_op_inflated"

        # Piotroski F-Score（嚴格限縮於一般產業 sector_type == "general"，避免證券／金融／保險誤用製造業流動比率與毛利率評分）
        f_items: dict[str, bool | None] = {}
        ocf_ttm = None
        f_score = None
        f_score_max = None
        if sector_type == "general" and not is_financial_model:
            # 1. ROA > 0
            f_items["roa_pos"] = (roa_ttm > 0) if roa_ttm is not None else None
            # 2. ΔROA > 0（去年同期 4 季嚴格連續存在則比 TTM ROA；否則比單季 ROA）
            prev4 = _consecutive_4_rows(by_q, last["date"], offset=-4)
            if prev4:
                prev_ni4 = _sum4(prev4, "net_parent_q")
                prev_roa = _safe_pct(prev_ni4, ta_yago) if (prev_ni4 is not None and ta_yago and ta_yago > 0) else None
                f_items["roa_up"] = (roa_ttm > prev_roa) if (roa_ttm is not None and prev_roa is not None) else None
            elif yago and last.get("net_parent_q") is not None and yago.get("net_parent_q") is not None and ta_now and ta_yago:
                r1 = last["net_parent_q"] / ta_now
                r0 = yago["net_parent_q"] / ta_yago
                f_items["roa_up"] = r1 > r0
            else:
                f_items["roa_up"] = None
            # 3. 長期負債比未惡化
            if lt_debt_ratio is not None and lt_debt_ratio_yago is not None:
                f_items["leverage_down"] = lt_debt_ratio <= lt_debt_ratio_yago + 0.01
            else:
                f_items["leverage_down"] = None
            # 4. 流動比率改善
            if current_ratio is not None and current_ratio_yago is not None:
                f_items["liquidity_up"] = current_ratio > current_ratio_yago
            else:
                f_items["liquidity_up"] = None
            # 5. 無股本顯著稀釋（<= +1%）
            sc_now, sc_yago = last.get("share_capital"), (yago.get("share_capital") if yago else None)
            if sc_now is not None and sc_yago is not None and sc_yago > 0:
                f_items["no_dilution"] = sc_now <= sc_yago * 1.01
            else:
                f_items["no_dilution"] = None
            # 6. 毛利率 YoY 改善
            f_items["gm_up"] = (gm_yoy_pp > 0) if gm_yoy_pp is not None else None
            # 7. 總資產週轉率改善
            if prev4:
                prev_rev4 = _sum4(prev4, "revenue_q")
                prev_at = _safe_ratio(prev_rev4, ta_yago, 4) if (prev_rev4 is not None and ta_yago) else None
                cur_at = _safe_ratio(ttm_rev, ta_now, 4) if (ttm_rev is not None and ta_now) else None
                f_items["turnover_up"] = (cur_at > prev_at) if (cur_at is not None and prev_at is not None) else None
            elif yago and last.get("revenue_q") is not None and yago.get("revenue_q") is not None and ta_now and ta_yago:
                f_items["turnover_up"] = (last["revenue_q"] / ta_now) > (yago["revenue_q"] / ta_yago)
            else:
                f_items["turnover_up"] = None

            # 8 & 9. 若本機 fin 表已有該股最新同季 OCF，自動納入完整 9 項 Piotroski F-Score
            if fin_rows:
                last_fin = fin_rows[-1]
                fin_d = last_fin.get("date")
                if last_fin.get("ocf_ttm") is not None and (not fin_d or fin_d == last["date"]):
                    ocf_ttm = last_fin["ocf_ttm"]
                    f_items["ocf_pos"] = ocf_ttm > 0
                    f_items["accrual_ok"] = (ocf_ttm > ttm_net_parent) if ttm_net_parent is not None else None

            valid_f = [v for v in f_items.values() if v is not None]
            f_score = sum(1 for v in valid_f if v) if len(valid_f) >= 5 else None
            f_score_max = len(valid_f) if len(valid_f) >= 5 else None

        out.update({
            "gross_margin_q": gm_q,
            "op_margin_q": om_q,
            "net_margin_q": nm_q,
            "opex_ratio_q": opex_r_q,
            "gm_yoy_pp": gm_yoy_pp,
            "om_yoy_pp": om_yoy_pp,
            "nm_yoy_pp": nm_yoy_pp,
            "gm_qoq_pp": gm_qoq_pp,
            "om_qoq_pp": om_qoq_pp,
            "nm_qoq_pp": nm_qoq_pp,
            "opex_dilution_pp": opex_dilution_pp,
            "rev_q_yoy_pct": rev_q_yoy,
            "op_inc_q_yoy_pct": op_inc_q_yoy,
            "dol": dol,
            "two_margins_up_yoy": bool(gm_yoy_pp is not None and gm_yoy_pp > 0 and om_yoy_pp is not None and om_yoy_pp > 0),
            "three_margins_up_yoy": bool(
                gm_yoy_pp is not None and gm_yoy_pp > 0
                and om_yoy_pp is not None and om_yoy_pp > 0
                and nm_yoy_pp is not None and nm_yoy_pp > 0
            ),
            "opex_flywheel_hit": bool(
                rev_q_yoy is not None and rev_q_yoy >= 10.0
                and opex_dilution_pp is not None and opex_dilution_pp >= 1.0
                and om_yoy_pp is not None and om_yoy_pp > 0
            ),
            "ttm_rev": ttm_rev,
            "ttm_op_inc": ttm_op_inc,
            "ttm_non_op": ttm_non_op,
            "ttm_pretax": ttm_pretax,
            "ttm_net_parent": ttm_net_parent,
            "ttm_eps": ttm_eps,
            "op_margin_ttm": op_margin_ttm,
            "net_margin_ttm": net_margin_ttm,
            "roe_ttm_pct": roe_ttm,
            "roa_ttm_pct": roa_ttm,
            "asset_turnover": asset_turnover,
            "equity_multiplier": equity_multiplier,
            "roic_approx_pct": roic_approx,
            "core_purity_pct": core_purity,
            "core_purity_raw_pct": core_purity_raw,
            "non_op_share_pct": non_op_share,
            "non_op_trap": non_op_trap,
            "op_loss_flag": op_loss_flag,
            "non_op_loss_flag": non_op_loss_flag,
            "non_op_inflated_flag": non_op_inflated_flag,
            "non_op_trap_reason": non_op_trap_reason,
            "non_op_benign_note": non_op_benign_note,
            "current_ratio": current_ratio,
            "debt_ratio_pct": debt_ratio,
            "nav_per_share": last.get("nav_per_share"),
            "f_score": f_score,
            "f_score_max": f_score_max,
            "f_score_pct": round(f_score / f_score_max * 100.0, 1) if (f_score is not None and f_score_max) else None,
            "f_score_items": f_items,
        })

    # 若本機 fin 表已有 Stage B 精細科目（存貨、合約負債、FCF），合併附加
    if fin_rows:
        lf = fin_rows[-1]
        pf = fin_rows[-2] if len(fin_rows) >= 2 else None
        yf = fin_rows[-5] if len(fin_rows) >= 5 else None
        inv_r_now = _safe_ratio(lf.get("inventory"), lf.get("revenue"), 2)
        inv_r_prev = _safe_ratio(pf.get("inventory"), pf.get("revenue"), 2) if pf else None
        inv_r_yago = _safe_ratio(yf.get("inventory"), yf.get("revenue"), 2) if yf else None
        cl_pct = _safe_pct(lf.get("contract_liab"), lf.get("revenue")) if (lf.get("revenue") or 0) > 0 else None
        cl_qoq = (
            round((lf["contract_liab"] - pf["contract_liab"]) / pf["contract_liab"] * 100.0, 1)
            if (pf and lf.get("contract_liab") is not None and (pf.get("contract_liab") or 0) > 0)
            else None
        )
        inv_peaked_reversing = False
        if len(fin_rows) >= 3 and inv_r_now is not None and inv_r_prev is not None and inv_r_prev > 0:
            p2 = fin_rows[-3]
            inv_r_p2 = _safe_ratio(p2.get("inventory"), p2.get("revenue"), 2)
            pct_drop = (inv_r_prev - inv_r_now) / inv_r_prev
            yoy_ok = (inv_r_yago is None) or (inv_r_now < inv_r_yago)
            if (inv_r_p2 is None or inv_r_prev >= inv_r_p2) and pct_drop >= 0.05 and yoy_ok:
                inv_peaked_reversing = True
        out.update({
            "has_detailed_fin": True,
            "detailed_quarter": lf["date"],
            "inv_sales": inv_r_now,
            "inv_sales_qoq": round(inv_r_now - inv_r_prev, 2) if (inv_r_now is not None and inv_r_prev is not None) else None,
            "inv_sales_yoy": round(inv_r_now - inv_r_yago, 2) if (inv_r_now is not None and inv_r_yago is not None) else None,
            "inv_peaked_reversing": inv_peaked_reversing,
            "cl_pct": cl_pct,
            "cl_qoq": cl_qoq,
            "ocf_ttm": lf.get("ocf_ttm"),
            "capex_ttm": lf.get("capex_ttm"),
            "fcf_ttm": lf.get("fcf_ttm"),
        })
    else:
        out["has_detailed_fin"] = False
    return out


# ── 全市場寬表磁碟快取（2026-12-09 夜間衝刺階段 D）────────────────────────────
# 為什麼：每個 MCP 工具呼叫都是一個新的 python 行程（server.js → bridge.py），同一份資料庫每次都要把
# 月營收 42 萬列、季報 9 萬列重讀重算一遍，正式資料庫實測約 7 秒。資料庫一天只在排程時段變動，
# 所以把「純公開層」的結果存在資料庫旁邊，資料庫指紋沒變就直接讀回。
# 只存純公開層：優分析私有欄位每次呼叫才疊上去，快取檔裡永遠不會有私有資料。
FUND_CACHE_VER = "v1_20261209"
FUND_CACHE_DIRNAME = ".fund_cache"
# 最近幾個報價交易日就夠算「近 60 日最新收盤」與「20 日報酬」
RECENT_QUOTE_DAYS = 60
# 為了存快取另開的唯讀連線只等這麼久的鎖：拿不到就改用呼叫端自己的連線算（和加快取之前一樣），不拖住任何人。
FUND_FRESH_BUSY_TIMEOUT_S = 0.25
_PKG_DIR = Path(__file__).resolve().parent


def _scan_code_fingerprint(pkg_dir: Path) -> str:
    """程式指紋：資料夾底下每一支 .py 的檔名、大小與修改時間。任何一支變了，舊快取就作廢。

    寬表內容除了本檔，還取決於 ontology.py（商業模式分類、反推成長率）與 peers.py（供應鏈成員表決定分類）。
    與其列一份「目前知道的相依檔」清單、哪天漏列就回傳舊算法的結果，不如整個套件都看：
    多作廢幾次只是多重算一次，漏作廢才是錯。只查檔案資訊不讀內容，68 個檔約 2 毫秒。"""
    h = hashlib.sha256()
    for p in sorted(pkg_dir.glob("*.py")):
        st = p.stat()
        h.update(f"{p.name}|{st.st_size}|{st.st_mtime_ns}\n".encode("utf-8"))
    return h.hexdigest()[:20]


# 模組一載入就算，不等到第一次用：指紋要對應「這個行程記憶體裡的程式」。
# 若延到第一次呼叫才算，行程啟動後、第一次呼叫前磁碟上的 .py 被更新，就會把舊程式算出的結果存到新程式的指紋底下。
# 掃不了（某支檔被鎖、剛好被刪、壞掉的連結）就記成 None，這個行程整個不用快取；絕不能因此讓 import 失敗。
try:
    _FUND_CODE_FP: str | None = _scan_code_fingerprint(_PKG_DIR)
except OSError:
    _FUND_CODE_FP = None


def _fund_code_fingerprint() -> str | None:
    return _FUND_CODE_FP


def _fund_db_path(store: Store) -> Path | None:
    """這條連線實際開著的資料庫檔（直接問 SQLite，不看 store.path）；`:memory:` 或問不到回 None。

    store.path 可能是相對路徑：開檔之後行程換了工作目錄，它就會指到別的檔，
    拿它去找快取、算指紋或另開連線，都會對到另一個資料庫。"""
    try:
        for _seq, name, file in store.db.execute("PRAGMA database_list"):
            if name == "main":
                # SQLite 回的是絕對路徑但照開檔時的寫法（大小寫、捷徑）；整理成同一種寫法，同一個檔才會對到同一個快取檔
                return Path(file).resolve() if file else None
    except (sqlite3.Error, OSError):
        pass
    return None


def _fund_cache_db(store: Store) -> Path | None:
    """可以用快取時回傳資料庫檔路徑，否則回 None。

    和日頻寬表快取同一個開關：`:memory:` 不快取；離線測試設 UANALYZE_DISABLE_DISK_CACHE=1 關閉。
    這條連線有還沒提交的寫入時也不用快取：快取對應的是磁碟上已提交的內容，和這條連線看到的不一樣。"""
    if os.environ.get("UANALYZE_DISABLE_DISK_CACHE") == "1" or _fund_code_fingerprint() is None:
        return None
    try:
        if store.db.in_transaction:
            return None
    except sqlite3.Error:  # 連線已經關掉：不用快取，讓後面的查詢照原樣報錯
        return None
    db_path = _fund_db_path(store)
    return db_path if db_path is not None and db_path.exists() else None


def _fund_cache_enabled(store: Store) -> bool:
    return _fund_cache_db(store) is not None


def _fund_cache_file(db_path: Path) -> Path:
    db_id = hashlib.sha256(str(db_path).encode("utf-8")).hexdigest()[:12]
    return db_path.parent / FUND_CACHE_DIRNAME / f"fund_{db_id}.json"


def _fund_cache_key(db_path: Path) -> list[Any]:
    """快取鍵：資料庫指紋（主檔＋-wal）、程式指紋、快取格式版本、Python 版本。

    `-wal` 的狀態查不到時丟 OSError（strict）：呼叫端會改走重算，不拿「當它沒有 -wal」的鍵去命中舊快取。"""
    return [FUND_CACHE_VER, _fund_code_fingerprint(), f"{sys.version_info[0]}.{sys.version_info[1]}",
            *db_change_key(db_path, strict=True)]


def _compute_on_fresh_connection(db_path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
    """用新開的唯讀連線算一次寬表；連線開不起來、拿不到鎖、查詢失敗都回 None（呼叫端改用自己的連線算）。

    只等很短的鎖：舊式日誌模式下，呼叫端連線若握著讀鎖、另一邊又有寫入在等，新連線永遠排不進去，
    等下去只會三方一起卡到逾時。連線是「用到才真的讀檔」，開檔成功不代表讀得到，
    所以查詢階段的資料庫錯誤也一樣回 None（寬表只用到 names／latest_date 與直接查詢，不受開檔時的欄位偵測影響）。"""
    try:
        fresh = Store(db_path, readonly=True, busy_timeout_s=FUND_FRESH_BUSY_TIMEOUT_S)
    except (sqlite3.Error, OSError):
        return None
    try:
        return _compute_public_market_fundamentals(fresh)
    except sqlite3.Error:
        return None
    finally:
        fresh.db.close()


def _load_fund_cache(path: Path, key: list[Any]) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
    """讀快取；檔案不在、壞掉、鍵不符都回 None（改走重算），絕不因為快取丟例外。"""
    try:
        j = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(j, dict) or j.get("key") != key:
        return None
    universe, meta = j.get("universe"), j.get("meta")
    if not isinstance(universe, list) or not isinstance(meta, dict):
        return None
    if meta.get("universe_size") != len(universe) or not all(isinstance(x, dict) for x in universe):
        return None
    return universe, meta


def _save_fund_cache(path: Path, key: list[Any], universe: list[dict[str, Any]], meta: dict[str, Any]) -> bool:
    """先寫同目錄暫存檔再換名；任何失敗（唯讀媒體、被鎖住）都只是不快取，不影響回傳。

    存之前先確認「寫出去再讀回來」和原物件完全相等：JSON 存不了的東西（NaN、tuple、非字串鍵）
    讀回來會變樣，遇到就乾脆不存，寧可每次重算也不回傳走樣的資料。

    暫存檔名每次都不同（行程、執行緒、隨機碼）：本機工作檯是多執行緒伺服器，兩條執行緒共用同一個暫存檔
    會交錯寫出壞掉的 JSON，再被換名成正式快取檔。"""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        text = json.dumps({"key": key, "universe": universe, "meta": meta}, ensure_ascii=False)
        back = json.loads(text)
        if back["universe"] != universe or back["meta"] != meta:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        return True
    except (OSError, ValueError, TypeError):
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def _recent_quote_dates(db, n: int = RECENT_QUOTE_DAYS) -> list[str]:
    """market_quotes 最近 n 個報價日（舊→新）。只走日期索引的尾端，不掃整張表（正式庫 868 萬列）。"""
    rows = db.execute("SELECT DISTINCT date FROM market_quotes ORDER BY date DESC LIMIT ?", (int(n),)).fetchall()
    return [r[0] for r in reversed(rows)]


def compute_market_fundamentals(
    store: Store | None = None,
    *,
    include_ua_tables: bool = False,
    ua_tables_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """一次讀取本機 market.db，組裝全市場 4 碼上市櫃基本面＋月營收＋估值＋籌碼寬表。
    include_ua_tables=False（預設）：100% 純官方公開層，確保外部分享零外洩；
    include_ua_tables=True：額外掛載本機 Phase 1a 優分析 2 張整表欄位（每筆標註 source_tier='ua_private_data'）。

    純公開層有磁碟快取（資料庫與程式都沒變就直接讀回）；每次回傳的都是全新的物件，呼叫端可以放心修改。
    """
    store = store or Store()
    ua_mkt_stocks: dict[str, dict[str, Any]] = {}
    ua_mkt_asof = None
    if include_ua_tables:
        from .ua_tables import MARKET_TABLES_DIR, load_market_tables
        t_data = load_market_tables(ua_tables_dir if ua_tables_dir is not None else MARKET_TABLES_DIR)
        ua_mkt_stocks = t_data.get("stocks") or {}
        ua_mkt_asof = t_data.get("asof")

    cached = None
    cache_path: Path | None = None
    key: list[Any] | None = None
    db_path = _fund_cache_db(store)
    if db_path is not None:
        try:
            cache_path = _fund_cache_file(db_path)
            key = _fund_cache_key(db_path)  # 先取指紋再讀資料：讀到一半資料庫變了，存下的鍵只會是舊的、之後不會再命中
            cached = _load_fund_cache(cache_path, key)
        except OSError:
            cache_path = key = None
    if cached is not None:
        universe, meta = cached
    else:
        # 要存成快取的結果一律用新開的唯讀連線算：呼叫端的連線可能還停在較早的讀取快照
        # （例如有沒讀完的游標），拿它算出來的舊資料會被存到「現在」的指紋底下。
        # 新連線這條路任何一步不通，都不能弄壞原本算得出來的呼叫：退回用呼叫端的連線算，這次不存快取。
        fresh_result = None
        if db_path is not None and cache_path is not None and key is not None:
            fresh_result = _compute_on_fresh_connection(db_path)
        if fresh_result is None:
            universe, meta = _compute_public_market_fundamentals(store)
        else:
            universe, meta = fresh_result
            try:
                unchanged = _fund_cache_key(db_path) == key  # 計算期間資料庫有寫入就不存（多條查詢不在同一個快照）
            except OSError:
                unchanged = False
            if unchanged:
                _save_fund_cache(cache_path, key, universe, meta)

    if include_ua_tables:
        for rec in universe:
            if rec["code"] not in ua_mkt_stocks:
                continue
            um = ua_mkt_stocks[rec["code"]]
            ov = um.get("order_visibility") or {}
            rec["ua_market"] = um
            rec["ua_sub_industry"] = um.get("sub_industry")
            rec["ua_eps_cagr_est"] = um.get("eps_growth_cagr_est")
            rec["ua_inv_sales_trend"] = ov.get("inv_sales_trend")
            rec["ua_rev_trend"] = ov.get("rev_trend")
            rec["ua_cl_to_rev_pct"] = ov.get("cl_to_rev_pct")
        meta["ua_tables_enabled"] = True
        meta["ua_tables_asof"] = ua_mkt_asof
        meta["ua_tables_matched"] = sum(1 for x in universe if "ua_market" in x)
    return universe, meta


def _compute_public_market_fundamentals(store: Store) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """純官方公開層的全市場寬表（不含任何優分析私有欄位）；`compute_market_fundamentals` 的重算路徑。"""
    names = store.names()

    # 1. 全市場 fin_market 分組（按季度舊→新）
    fm_by_code: dict[str, list[dict[str, Any]]] = {}
    fm_quarters: set[str] = set()
    for r in store.db.execute("SELECT * FROM fin_market ORDER BY code, date"):
        c = r["code"]
        if len(c) == 4 and c.isdigit():
            d = dict(r)
            fm_by_code.setdefault(c, []).append(d)
            fm_quarters.add(d["date"])

    # 2. 既有 fin 精細表分組
    fin_by_code: dict[str, list[dict[str, Any]]] = {}
    for r in store.db.execute("SELECT * FROM fin ORDER BY code, date"):
        fin_by_code.setdefault(r["code"], []).append(dict(r))

    # 3. 全市場月營收多月序列分組
    rev_by_code: dict[str, list[dict[str, Any]]] = {}
    ind_by_code: dict[str, str] = {}
    rev_months: set[str] = set()
    for r in store.db.execute("SELECT code, date, revenue, yoy, mom, cum_yoy, industry FROM revenue ORDER BY code, date"):
        c = r["code"]
        if len(c) == 4 and c.isdigit():
            d = dict(r)
            rev_by_code.setdefault(c, []).append(d)
            rev_months.add(d["date"])
            if d.get("industry"):
                ind_by_code[c] = d["industry"]

    # 4. 最新估值（per）
    per_date = store.latest_date("per")
    per_map: dict[str, dict[str, Any]] = {}
    if per_date:
        for r in store.db.execute("SELECT code, pe, pb, yield FROM per WHERE date=?", (per_date,)):
            per_map[r["code"]] = dict(r)

    # 5. 近 20 交易日三大法人
    insti_dates = [r[0] for r in store.db.execute("SELECT DISTINCT date FROM insti ORDER BY date DESC LIMIT 20")]
    f20_map: dict[str, float] = {}
    t20_map: dict[str, float] = {}
    if insti_dates:
        for r in store.db.execute(
            "SELECT code, SUM(foreign_net) AS fn, SUM(trust) AS tn FROM insti WHERE date>=? GROUP BY code",
            (insti_dates[-1],),
        ):
            f20_map[r["code"]] = round(float(r["fn"] or 0.0), 1)
            t20_map[r["code"]] = round(float(r["tn"] or 0.0), 1)

    # 6. 最新收盤價、個股自身最新報價日與 20 日報酬
    q_dates = _recent_quote_dates(store.db)  # 下面只用到最後 60 個、最後 20 個與最後一個報價日
    px_now: dict[str, float] = {}
    px_date_map: dict[str, str] = {}
    ret20_map: dict[str, float] = {}
    if q_dates:
        # 允許停牌或當日零成交個股保留自身近期最新有效收盤與真實報價日（F-03）
        recent_floor = q_dates[-60] if len(q_dates) >= 60 else q_dates[0]
        for r in store.db.execute(
            "SELECT code, date, close FROM market_quotes WHERE date>=? AND close>0 ORDER BY date ASC",
            (recent_floor,),
        ):
            px_now[r["code"]] = float(r["close"])
            px_date_map[r["code"]] = str(r["date"])
        if len(q_dates) >= 5:
            ref_q = q_dates[-20] if len(q_dates) >= 20 else q_dates[0]
            for r in store.db.execute("SELECT code, close FROM market_quotes WHERE date=? AND close>0", (ref_q,)):
                c = r["code"]
                if c in px_now and r["close"] > 0:
                    ret20_map[c] = round((px_now[c] / float(r["close"]) - 1.0) * 100.0, 2)
    else:
        cp_last = store.latest_date("crash_prices")
        if cp_last:
            for r in store.db.execute("SELECT code, date, close FROM crash_prices WHERE close>0 ORDER BY date ASC"):
                px_now[r["code"]] = float(r["close"])
                px_date_map[r["code"]] = str(r["date"])

    all_codes = sorted(
        c for c in (set(rev_by_code) | set(per_map) | set(fm_by_code))
        if len(c) == 4 and c.isdigit()
    )

    universe: list[dict[str, Any]] = []
    for c in all_codes:
        nm = names.get(c) or {}
        pm = per_map.get(c) or {}
        ind = ind_by_code.get(c) or "未分類"
        bm = classify_business_model(c, ind)
        rv_m = _compute_revenue_series_metrics(rev_by_code.get(c) or [])
        fn_m = _compute_single_fin_metrics(fm_by_code.get(c) or [], fin_by_code.get(c) or [], is_financial_model=(bm.get("id") == "financial_capital"))

        # 若無交易所 PE 但有收盤價與正 TTM EPS，註記推算 PE（僅做輔助，主欄位仍採交易所 pe）
        pe_val = round(pm["pe"], 1) if pm.get("pe") is not None else None
        if pe_val is None and px_now.get(c) and (fn_m.get("ttm_eps") or 0) > 0:
            pe_val = round(px_now[c] / fn_m["ttm_eps"], 1)

        # 反推 DCF 隱含 5 年複合成長率（標準 WACC=10%、永續=2%；護城河／規格升級／設備採 g2=5%，其餘 g2=2%）
        implied_g_val = None
        eps_for_dcf = fn_m.get("ttm_eps")
        if (eps_for_dcf is None or eps_for_dcf <= 0) and px_now.get(c) and pe_val and pe_val > 0:
            eps_for_dcf = round(px_now[c] / pe_val, 4)
        is_financial = fn_m.get("sector_type") in ("fh", "bank", "ins", "sec") or bm.get("id") == "financial_capital"
        if (not is_financial) and px_now.get(c) and eps_for_dcf and eps_for_dcf > 0:
            from .ontology import _implied_growth_for_r
            g2_def = 0.05 if bm["id"] in ("moat_heavy_capex", "spec_upgrade_mfg", "custom_equipment", "asset_light_design_retail") else 0.02
            implied_g_val = _implied_growth_for_r(px_now[c], eps_for_dcf, g2_def, 0.10, 0.02)

        # 景氣循環／電子通路高峰低 PE 高 ROE 警訊（方法庫第 17 節：循環股獲利高點時 PE 最低、ROE 最高）
        roe_v = fn_m.get("roe_ttm_pct")
        is_construction = bool(ind == "建材營造" or bm["id"] == "construction_project")
        cyclical_peak_warning = bool(
            bm["id"] in ("commodity_cyclical", "tech_distributor")
            and pe_val is not None and 0 < pe_val <= 10.0
            and roe_v is not None and roe_v >= 20.0
        )

        rec: dict[str, Any] = {
            "code": c,
            "name": (nm.get("name") or c).rstrip("*"),
            "market": nm.get("market") or ((fm_by_code.get(c) or [{}])[-1].get("market") or ""),
            "industry": ind,
            "business_model": bm["label"],
            "business_model_id": bm["id"],
            "is_construction": is_construction,
            "cyclical_peak_warning": cyclical_peak_warning,
            "price": px_now.get(c),
            "price_date": px_date_map.get(c),
            "ret_20d": ret20_map.get(c),
            "pe": pe_val,
            "implied_g_pct": implied_g_val,
            "pb": round(pm["pb"], 2) if pm.get("pb") is not None else None,
            "yield": round(pm["yield"], 2) if pm.get("yield") is not None else None,
            "foreign_20d": f20_map.get(c),
            "trust_20d": t20_map.get(c),
        }
        rec.update(rv_m)
        rec.update(fn_m)
        universe.append(rec)

    meta = {
        "universe_size": len(universe),
        "fin_market_codes": len(fm_by_code),
        "fin_market_quarters": sorted(fm_quarters),
        "fin_market_latest": max(fm_quarters) if fm_quarters else None,
        "fin_detailed_codes": len(fin_by_code),
        "rev_codes": len(rev_by_code),
        "rev_months_count": len(rev_months),
        "rev_latest": max(rev_months) if rev_months else None,
        "per_date": per_date,
        "quote_date": q_dates[-1] if q_dates else None,
        "insti_days": len(insti_dates),
        "ua_tables_enabled": False,
        "ua_tables_asof": None,
        "ua_tables_matched": 0,
    }
    return universe, meta


def compute_stock_fundamental_profile(store: Store, code: str) -> dict[str, Any]:
    """單股深度基本面體質檔（含近 N 季單季三率與費用率序列、杜邦拆解、本業純度、F-Score 與近 12 月營收軌跡）。"""
    code = str(code).strip()
    nm = store.names().get(code) or {}
    fm_rows = store.series("fin_market", code, 16)
    fin_rows = store.series("fin", code, 8)
    rev_rows = store.series("revenue", code, 36)
    per_rows = store.series("per", code, 1)

    rv_m = _compute_revenue_series_metrics(rev_rows)
    ind = next((r["industry"] for r in reversed(rev_rows) if r.get("industry")), "未分類")
    bm = classify_business_model(code, ind)
    fn_m = _compute_single_fin_metrics(fm_rows, fin_rows, is_financial_model=(bm.get("id") == "financial_capital"))

    quarterly_trend = []
    for r in fm_rows[-8:]:
        rev_q = r.get("revenue_q")
        quarterly_trend.append({
            "quarter": r["date"],
            "revenue_q": rev_q,
            "gross_margin_q": _safe_pct(r.get("gross_q"), rev_q) if (rev_q or 0) > 0 else None,
            "op_margin_q": _safe_pct(r.get("op_inc_q"), rev_q) if (rev_q or 0) > 0 else None,
            "net_margin_q": _safe_pct(r.get("net_parent_q"), rev_q) if (rev_q or 0) > 0 else None,
            "opex_ratio_q": _safe_pct(r.get("opex_q"), rev_q) if (rev_q or 0) > 0 else None,
            "eps_q": r.get("eps_q"),
            "nav_per_share": r.get("nav_per_share"),
        })

    return {
        "code": code,
        "name": (nm.get("name") or code).rstrip("*"),
        "market": nm.get("market") or (fm_rows[-1]["market"] if fm_rows else ""),
        "industry": ind,
        "business_model": bm,
        "valuation": per_rows[-1] if per_rows else {},
        "revenue_metrics": rv_m,
        "fundamental_metrics": fn_m,
        "quarterly_trend": quarterly_trend,
        "recent_revenues": rev_rows[-12:],
        "disclaimer": DISCLAIMER,
    }


# ── 五、全市場基本面策略選股引擎（±20% 梯度 ＋ 差一項遺珠 Near-Misses） ─────

STRATEGIES: dict[str, dict[str, Any]] = {
    "three_margins_up": {
        "name": "三率雙升／三升＋本業純度排雷（全市場）",
        "desc": "毛利率與營益率較去年同季同步擴張、本業獲利純度 >= 80%（排除業外灌水假低 PE）、累計營收雙位數成長（不設靜態 PE 硬上限，並陳反推 DCF 隱含成長對照）。",
        "default_sort": "om_yoy_pp",
        "rules": [
            {"key": "gm_yoy_pp", "label": "毛利率年增(點)", "op": ">=", "threshold": 1.0, "unit": "點"},
            {"key": "om_yoy_pp", "label": "營益率年增(點)", "op": ">=", "threshold": 1.0, "unit": "點"},
            {"key": "core_purity_pct", "label": "本業獲利純度", "op": ">=", "threshold": 80.0, "unit": "%"},
            {"key": "cum_yoy", "label": "累計月營收年增", "op": ">=", "threshold": 10.0, "unit": "%"},
        ],
    },
    "opex_flywheel": {
        "name": "營業費用飛輪／高營運槓桿（方法庫第 37 節）",
        "desc": "單季營收年增 >= 15%、營業費用率較去年同季稀釋 >= 1.0 個百分點、營益率同步放大且本業純度達標。",
        "default_sort": "opex_dilution_pp",
        "rules": [
            {"key": "rev_q_yoy_pct", "label": "單季營收年增", "op": ">=", "threshold": 15.0, "unit": "%"},
            {"key": "opex_dilution_pp", "label": "費用率稀釋(點)", "op": ">=", "threshold": 1.0, "unit": "點"},
            {"key": "om_yoy_pp", "label": "營益率年增(點)", "op": ">=", "threshold": 1.0, "unit": "點"},
            {"key": "core_purity_pct", "label": "本業獲利純度", "op": ">=", "threshold": 80.0, "unit": "%"},
        ],
    },
    "roic_moat": {
        "name": "高 ROIC／ROE 護城河選股（全市場版 ALT+5）",
        "desc": "投入資本近似 ROIC >= 12%、ROE >= 15%、毛利率 >= 25%、本業純度 >= 80%（不設靜態 PE 硬上限，並陳反推 DCF 隱含成長對照）。",
        "default_sort": "roic_approx_pct",
        "rules": [
            {"key": "roic_approx_pct", "label": "ROIC(投入資本近似)", "op": ">=", "threshold": 12.0, "unit": "%"},
            {"key": "roe_ttm_pct", "label": "TTM ROE", "op": ">=", "threshold": 15.0, "unit": "%"},
            {"key": "gross_margin_q", "label": "最新單季毛利率", "op": ">=", "threshold": 25.0, "unit": "%"},
            {"key": "core_purity_pct", "label": "本業獲利純度", "op": ">=", "threshold": 80.0, "unit": "%"},
        ],
    },
    "revenue_breakout": {
        "name": "月營收爆發＋族群共振（事件驅動）",
        "desc": "單月年增 >= 25%、累計年增 >= 15%、單月高於累計 >= 5 個百分點（營收加速），不設靜態 PE 硬上限並附反推 DCF 隱含成長對照。",
        "default_sort": "yoy",
        "rules": [
            {"key": "yoy", "label": "單月營收年增", "op": ">=", "threshold": 25.0, "unit": "%"},
            {"key": "cum_yoy", "label": "累計營收年增", "op": ">=", "threshold": 15.0, "unit": "%"},
            {"key": "rev_accel", "label": "營收加速差(單月-累計)", "op": ">=", "threshold": 5.0, "unit": "%"},
        ],
    },
    "forensic_turnaround": {
        "name": "Piotroski F-Score 高體質防禦／轉機排雷",
        "desc": "公開版 F-Score >= 5/7（體質顯著改善）、流動比率 >= 1.5、負債比 <= 55%、低淨值比 <= 2.0 且營收止跌回溫。",
        "default_sort": "f_score",
        "rules": [
            {"key": "f_score", "label": "Piotroski F-Score", "op": ">=", "threshold": 5.0, "unit": "分"},
            {"key": "current_ratio", "label": "流動比率", "op": ">=", "threshold": 1.5, "unit": "倍"},
            {"key": "debt_ratio_pct", "label": "負債比率上限", "op": "<=", "threshold": 55.0, "unit": "%"},
            {"key": "pb", "label": "股價淨值比上限", "op": "<=", "threshold": 2.0, "unit": "倍", "positive_only": True},
            {"key": "cum_yoy", "label": "累計營收抗衰退", "op": ">=", "threshold": 0.0, "unit": "%"},
        ],
    },
    "cheat_tool": {
        "name": "作弊工具全市場兩段式（存銷比反轉／無細項時自動採 Stage A 成長＋營益擴張）",
        "desc": "對已有精細存貨與合約負債之標的檢驗存銷比見頂反轉與合約負債成長；全市場其餘標的先以 Stage A 條件篩出候選池供按需補抓（不設靜態 PE 硬上限）。",
        "default_sort": "cum_yoy",
        "rules": [
            {"key": "cum_yoy", "label": "累計月營收年增", "op": ">=", "threshold": 15.0, "unit": "%"},
            {"key": "om_yoy_pp", "label": "營益率年增(點)", "op": ">=", "threshold": 0.5, "unit": "點"},
            {"key": "core_purity_pct", "label": "本業獲利純度", "op": ">=", "threshold": 80.0, "unit": "%"},
        ],
    },
    "order_visibility": {
        "name": "訂單能見度全市場兩段式（合約負債＋高成長設備／專案）",
        "desc": "優先呈現本機已有精細季報且合約負債季增 >= 15% 之標的，並同步從全市場篩選高營收＋高本業成長候選供 Stage B 補抓合約負債。",
        "default_sort": "cl_qoq",
        "rules": [
            {"key": "cum_yoy", "label": "累計月營收年增", "op": ">=", "threshold": 20.0, "unit": "%"},
            {"key": "gm_yoy_pp", "label": "毛利率年增(點)", "op": ">=", "threshold": 0.5, "unit": "點"},
            {"key": "core_purity_pct", "label": "本業獲利純度", "op": ">=", "threshold": 80.0, "unit": "%"},
        ],
    },
}


def screen_market_fundamentals(
    store: Store | None = None,
    *,
    strategy: str = "custom",
    industry: str | None = None,
    theme: str | None = None,
    min_cum_yoy: float | None = None,
    min_yoy: float | None = None,
    min_gross_margin: float | None = None,
    min_op_margin: float | None = None,
    min_roe: float | None = None,
    min_roic: float | None = None,
    min_fscore: int | None = None,
    min_core_purity: float | None = None,
    max_debt_ratio: float | None = None,
    max_pe: float | None = None,
    max_pb: float | None = None,
    min_yield: float | None = None,
    min_foreign_20d: float | None = None,
    exclude_non_op_trap: bool = False,
    exclude_cyclical_peak: bool | None = None,
    exclude_construction: bool = True,
    revenue_new_high: bool = False,
    only_detailed_fin: bool = False,
    min_cl_qoq: float | None = None,
    require_inv_reversal: bool = False,
    include_ua_tables: bool = False,
    ua_tables_dir: Path | None = None,
    min_ua_eps_cagr: float | None = None,
    ua_inv_sales_trend: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """零外網、毫秒級全市場基本面多策略選股器（自動附 ±20% 梯度＋差一項遺珠 Near-Misses＋族群共振＋選股漏斗透明帳本）。"""
    store = store or Store()
    eff_inc_ua = bool(include_ua_tables or min_ua_eps_cagr is not None or ua_inv_sales_trend)
    universe, meta = compute_market_fundamentals(
        store, include_ua_tables=eff_inc_ua, ua_tables_dir=ua_tables_dir
    )

    pool = universe
    pre_steps: list[tuple[str, int]] = []
    matched_theme = None
    if theme:
        from .peers import resolve_supply_chain
        ch = resolve_supply_chain(theme)
        if ch:
            matched_theme = ch["name"]
            theme_codes = {m["code"] for m in ch["members"]}
            pool = [x for x in pool if x["code"] in theme_codes]
        else:
            kw_t = theme.strip()
            pool = [x for x in pool if kw_t in (x.get("industry") or "") or kw_t in (x.get("name") or "")]
        pre_steps.append((f"主題「{matched_theme or theme}」", len(pool)))
    if industry:
        kw = industry.strip()
        pool = [x for x in pool if kw in (x.get("industry") or "")]
        pre_steps.append((f"產業「{kw}」", len(pool)))
    # 預設隔離營建一次性交屋暴衝（除非使用者明確指定查詢建材營造產業或關閉 exclude_construction）
    eff_exc_const = bool(
        exclude_construction
        and not (industry and ("營造" in industry or "營建" in industry))
    )
    if eff_exc_const:
        before_c = len(pool)
        pool = [x for x in pool if not x.get("is_construction")]
        if len(pool) != before_c:
            pre_steps.append(("排除營建交屋脈衝股", len(pool)))
    if exclude_non_op_trap:
        pool = [x for x in pool if not x.get("non_op_trap")]
        pre_steps.append(("排除本業虧損／業外灌水", len(pool)))
    # 預設隔離循環／電子通路低 PE 高峰股（除非使用者明確傳 exclude_cyclical_peak=False 或直接查循環／通路產業或主題）
    _cyc_ind_kw = ("鋼鐵", "塑膠", "塑化", "航運", "水泥", "造紙", "橡膠", "玻璃", "油電", "電子通路", "記憶體", "通路")
    if exclude_cyclical_peak is None:
        targeted_cyc = bool(
            (industry and any(k in industry for k in _cyc_ind_kw))
            or (theme and any(k in theme for k in _cyc_ind_kw))
        )
        eff_exc_cyc = not targeted_cyc
    else:
        eff_exc_cyc = bool(exclude_cyclical_peak)
    if eff_exc_cyc:
        before_cyc = len(pool)
        pool = [x for x in pool if not x.get("cyclical_peak_warning")]
        if len(pool) != before_cyc:
            pre_steps.append(("排除循環／通路低PE高峰", len(pool)))
    if revenue_new_high:
        pool = [x for x in pool if x.get("rev_is_new_high")]
        pre_steps.append(("月營收創庫內新高", len(pool)))
    if only_detailed_fin:
        pool = [x for x in pool if x.get("has_detailed_fin")]
        pre_steps.append(("限已有 Stage B 精細財報", len(pool)))
    if require_inv_reversal:
        pool = [x for x in pool if x.get("inv_peaked_reversing")]
        pre_steps.append(("存銷比見頂反轉確立", len(pool)))
    if ua_inv_sales_trend:
        kw_tr = ua_inv_sales_trend.strip()
        pool = [x for x in pool if x.get("ua_inv_sales_trend") == kw_tr]
        pre_steps.append((f"優分析存銷比趨勢為「{kw_tr}」", len(pool)))

    st_key = (strategy or "custom").strip().lower()
    st_def = STRATEGIES.get(st_key)
    rules: list[dict[str, Any]] = list(st_def["rules"]) if st_def else []
    sort_key = st_def["default_sort"] if st_def else "cum_yoy"
    title = st_def["name"] if st_def else "全市場自訂多因子基本面篩選"
    desc = st_def["desc"] if st_def else "依使用者指定之全市場財報、月營收、評價與籌碼門檻執行確定性交集篩選。"

    # 若指定 custom 或覆蓋／附加自訂門檻，合併進 rules
    extra_specs = [
        ("cum_yoy", "累計月營收年增", ">=", min_cum_yoy, "%", False),
        ("yoy", "單月月營收年增", ">=", min_yoy, "%", False),
        ("gross_margin_q", "單季毛利率", ">=", min_gross_margin, "%", False),
        ("op_margin_q", "單季營益率", ">=", min_op_margin, "%", False),
        ("roe_ttm_pct", "TTM ROE", ">=", min_roe, "%", False),
        ("roic_approx_pct", "ROIC(投入資本近似)", ">=", min_roic, "%", False),
        ("f_score", "Piotroski F-Score", ">=", float(min_fscore) if min_fscore is not None else None, "分", False),
        ("core_purity_pct", "本業獲利純度", ">=", min_core_purity, "%", False),
        ("debt_ratio_pct", "負債比率上限", "<=", max_debt_ratio, "%", False),
        ("pe", "本益比上限", "<=", max_pe, "倍", True),
        ("pb", "股價淨值比上限", "<=", max_pb, "倍", True),
        ("yield", "現金殖利率下限", ">=", min_yield, "%", False),
        ("foreign_20d", "外資近 20 日買超", ">=", min_foreign_20d, "張", False),
        ("cl_qoq", "合約負債季增率", ">=", min_cl_qoq, "%", False),
        ("ua_eps_cagr_est", "優分析跨年EPS預估成長", ">=", min_ua_eps_cagr, "%", False),
    ]
    by_rule_key = {r["key"]: i for i, r in enumerate(rules)}
    for k, lbl, op, val, unit, pos_only in extra_specs:
        if val is None:
            continue
        r_obj: dict[str, Any] = {"key": k, "label": lbl, "op": op, "threshold": float(val), "unit": unit}
        if pos_only:
            r_obj["positive_only"] = True
        if k in by_rule_key:
            rules[by_rule_key[k]] = r_obj
        else:
            rules.append(r_obj)

    # 若無任何門檻（純看排行榜），預設取累計營收年增 > 0
    if not rules:
        rules = [{"key": "cum_yoy", "label": "累計月營收年增", "op": ">=", "threshold": 0.0, "unit": "%"}]

    pert = screen_with_perturbation(pool, rules, tighten_pct=0.20, relax_pct=0.20, max_near_misses=8)
    passed = list(pert["passed"])
    passed.sort(
        key=lambda x: (
            x.get(sort_key) if x.get(sort_key) is not None else -999999.0,
            x.get("cum_yoy") if x.get("cum_yoy") is not None else -999999.0,
            x.get("foreign_20d") or 0.0,
        ),
        reverse=True,
    )

    # 同產業共振統計（找出 >= 3 家集體過關之細產業）
    ind_cnt: dict[str, int] = {}
    for x in passed:
        ind_name = x.get("industry") or "未分類"
        ind_cnt[ind_name] = ind_cnt.get(ind_name, 0) + 1
    top_sectors = sorted(
        ({"industry": k, "count": v, "cluster_resonance": v >= 3} for k, v in ind_cnt.items()),
        key=lambda x: -x["count"],
    )[:8]

    # 針對 cheat_tool / order_visibility，另外附本機已有 Stage B 精細科目之命中清單，並在低覆蓋率時強制標示「Stage A 待補抓」
    detailed_hits = []
    stage_a_pending = False
    coverage_warning = None
    if st_key in ("cheat_tool", "order_visibility"):
        for x in universe:
            if not x.get("has_detailed_fin"):
                continue
            if st_key == "cheat_tool" and x.get("inv_peaked_reversing"):
                detailed_hits.append(x)
            elif st_key == "order_visibility" and (x.get("cl_qoq") or -999) >= (min_cl_qoq if min_cl_qoq is not None else 15.0):
                detailed_hits.append(x)
        detailed_hits.sort(key=lambda x: (x.get("cl_qoq") or -999, x.get("cum_yoy") or -999), reverse=True)
        cov_ratio = meta["fin_detailed_codes"] / max(1, meta["universe_size"])
        if (not only_detailed_fin) and (not require_inv_reversal) and cov_ratio < 0.20:
            stage_a_pending = True
            coverage_warning = (
                f"注意：本機精細財報（fin 表存貨與合約負債）目前僅涵蓋 {meta['fin_detailed_codes']}/{meta['universe_size']} 檔（{cov_ratio * 100:.1f}%）。"
                "下方全市場名單屬於「Stage A 待補抓候選池」（尚未檢驗存銷比反轉與合約負債），請優先參考「已驗證 Stage B 命中清單」或對前段候選執行 --enrich 補抓。"
            )

    funnel_trace, funnel_summary = build_funnel_trace(
        len(universe),
        pre_steps,
        pool,
        rules,
        near_miss_count=len(pert["near_misses"]),
    )

    return {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "strategy": st_key,
        "title": title,
        "description": desc,
        "filters_applied": {
            "industry": industry,
            "theme": matched_theme or theme,
            "exclude_construction": eff_exc_const,
            "exclude_non_op_trap": exclude_non_op_trap,
            "exclude_cyclical_peak": exclude_cyclical_peak,
            "revenue_new_high": revenue_new_high,
            "only_detailed_fin": only_detailed_fin,
            "require_inv_reversal": require_inv_reversal,
        },
        "universe_meta": meta,
        "pool_size_after_pre_filters": len(pool),
        "passed_count": pert["passed_count"],
        "funnel_trace": funnel_trace,
        "funnel_summary": funnel_summary,
        "stage_a_pending_enrichment": stage_a_pending,
        "coverage_warning": coverage_warning,
        "rows": passed[:limit],
        "top_sectors": top_sectors,
        "ladder": pert["ladder"],
        "near_misses": pert["near_misses"],
        "pool_distribution": pert["pool_distribution"],
        "detailed_stage_b_hits": detailed_hits[:limit],
        "disclaimer": DISCLAIMER,
    }


# ── 六、Markdown 報告格式化（嚴格零 LaTeX、零買賣禁語） ─────────────────────

def format_fundamental_screen_markdown(res: dict[str, Any]) -> str:
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    meta = res["universe_meta"]
    lad = res["ladder"]

    L = [
        f"# UAnalyze 5.0 全市場基本面選股報告｜{res['title']}",
        "",
        f"> **策略說明**：{res['description']}",
        f"> **選股漏斗透明帳本**：{res.get('funnel_summary', '—')}",
        f"> **全市場資料底座**：共 {meta['universe_size']} 檔上市櫃 ｜ 全市場季報彙總（`fin_market`）**{meta['fin_market_codes']} 檔**（最新 {meta['fin_market_latest'] or '尚未同步'}） ｜ "
        f"月營收 **{meta['rev_codes']} 檔 × {meta['rev_months_count']} 個月**（最新 {meta['rev_latest'] or '—'}） ｜ 評價日 {meta['per_date'] or '—'} ｜ 精細存貨／合約負債（`fin`）{meta['fin_detailed_codes']} 檔",
        f"> **門檻鬆緊彈性梯度**：{lad['tight']['label']} **{lad['tight']['count']} 檔** ｜ 標準門檻 **{lad['standard']['count']} 檔** ｜ {lad['relax']['label']} **{lad['relax']['count']} 檔**",
        "",
    ]

    if res.get("coverage_warning"):
        L += [f"> **[資料覆蓋率防呆提醒]** {res['coverage_warning']}", ""]

    if meta["fin_market_codes"] == 0 and res["strategy"] in ("three_margins_up", "opex_flywheel", "roic_moat", "forensic_turnaround"):
        L += [
            "> **提示**：本機 `fin_market` 尚未同步全市場季報彙總表。請先執行：",
            "> `python -X utf8 -m holdings.fundamentals --sync --quarters 6 --months 13`",
            "",
        ]

    if res["top_sectors"]:
        sec_txt = "、".join(
            f"{s['industry']}({s['count']}家{'★共振' if s['cluster_resonance'] else ''})"
            for s in res["top_sectors"][:6]
        )
        L.append(f"- **過關產業分布**：{sec_txt}")

    if res.get("pool_distribution"):
        L += [
            "",
            "## 一、全市場因子分位數對照",
            "| 因子 | 有效家數 | P25 | 中位數 P50 | P75 | P90 | 本次標準門檻 |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for d in res["pool_distribution"].values():
            u = d["unit"]
            L.append(f"| {d['label']} | {d['count']} | {d['p25']}{u} | {d['p50']}{u} | {d['p75']}{u} | {d['p90']}{u} | **{d['threshold']}{u}** |")

    rows = res.get("rows") or []
    if res.get("stage_a_pending_enrichment"):
        if res.get("detailed_stage_b_hits"):
            L += [
                "",
                f"## 二、已驗證 Stage B 精細季報命中清單（本機已快取存貨／合約負債，共 {meta['fin_detailed_codes']} 檔中命中 {len(res['detailed_stage_b_hits'])} 檔）",
                "| 代號 | 名稱 | 產業 | 存銷比(季變動) | 合約負債季增 | 合約負債佔營收 | 累計營收年增 | PE |",
                "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
            ]
            for x in res["detailed_stage_b_hits"][:15]:
                inv_s = f"{na(x.get('inv_sales'))}({x['inv_sales_qoq']:+.2f})" if x.get("inv_sales_qoq") is not None else na(x.get("inv_sales"))
                L.append(
                    f"| {x['code']} | {x['name']} | {x['industry']} | {inv_s} | {na(x.get('cl_qoq'), '%')} | "
                    f"{na(x.get('cl_pct'), '%')} | {na(x.get('cum_yoy'), '%')} | {na(x.get('pe'))} |"
                )
        else:
            L += [
                "",
                f"## 二、已驗證 Stage B 精細季報命中清單（本機已快取 {meta['fin_detailed_codes']} 檔中目前 0 檔命中）",
                "- 請對下方 Stage A 待補抓候選池前段標的執行 `python -X utf8 -m holdings.fundamentals --enrich <代號1,代號2>` 補抓 MOPS 資產負債表細項。",
            ]
        L += ["", f"## 二之二、Stage A 待補抓候選池（僅通過營收與營益初篩、尚未驗證存銷比／合約負債，顯示前 {len(rows)} 檔／共 {res['passed_count']} 檔）"]
    else:
        L += ["", f"## 二、通過標準門檻之全市場名單（顯示前 {len(rows)} 檔／共 {res['passed_count']} 檔）"]
    if rows:
        L += [
            "| 代號 | 名稱 | 產業 | 累計營收年增 | 毛利率(YoY) | 營益率(YoY) | 費用稀釋 | ROE / ROIC近似 | 本業純度 | F-Score | PE(隱含5Y成長) | 外資20日(張) |",
            "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: |",
        ]
        for x in rows:
            gm_s = f"{na(x.get('gross_margin_q'), '%')}({x['gm_yoy_pp']:+.1f})" if x.get("gm_yoy_pp") is not None else na(x.get("gross_margin_q"), "%")
            om_s = f"{na(x.get('op_margin_q'), '%')}({x['om_yoy_pp']:+.1f})" if x.get("om_yoy_pp") is not None else na(x.get("op_margin_q"), "%")
            opx_s = f"{x['opex_dilution_pp']:+.1f}點" if x.get("opex_dilution_pp") is not None else "—"
            rr_s = f"{na(x.get('roe_ttm_pct'), '%')} / {na(x.get('roic_approx_pct'), '%')}"
            pur_s = f"{x['core_purity_pct']}%{'▲業外' if x.get('non_op_trap') else ''}" if x.get("core_purity_pct") is not None else "—"
            fs_s = f"{x['f_score']}/{x['f_score_max']}" if x.get("f_score") is not None else "—"
            ig_s = f"({x['implied_g_pct']}%)" if x.get("implied_g_pct") is not None else ""
            pe_s = f"{na(x.get('pe'))}{ig_s}{'▲循環低PE' if x.get('cyclical_peak_warning') else ''}"
            L.append(
                f"| {x['code']} | {x['name']} | {x['industry']} | {na(x.get('cum_yoy'), '%')} | "
                f"{gm_s} | {om_s} | {opx_s} | {rr_s} | {pur_s} | {fs_s} | {pe_s} | {na(x.get('foreign_20d'))} |"
            )
        if any(x.get("cyclical_peak_warning") for x in rows):
            L.append("")
            L.append("> **商業模式警訊（▲循環低PE）**：標註標的屬標準品景氣循環族群且目前呈現「低 PE（<= 10 倍）× 高 ROE（>= 20%）」，依方法庫第 17 節常對應景氣高峰而非長線低估；可加開 `exclude_cyclical_peak=True` 過濾或改看 PB 歷史分位與報價週期。")
    else:
        L.append("- 標準門檻下目前 0 檔全數通過，請參考下方放寬梯度與「差一項遺珠（Near-Misses）」進行產業研究。")

    if res.get("detailed_stage_b_hits") and not res.get("stage_a_pending_enrichment"):
        L += [
            "",
            f"## 附錄：本機已有 Stage B 精細季報（存貨／合約負債，共 {meta['fin_detailed_codes']} 檔）直接命中清單",
            "| 代號 | 名稱 | 產業 | 存銷比(季變動) | 合約負債季增 | 合約負債佔營收 | 累計營收年增 | PE |",
            "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
        for x in res["detailed_stage_b_hits"][:10]:
            inv_s = f"{na(x.get('inv_sales'))}({x['inv_sales_qoq']:+.2f})" if x.get("inv_sales_qoq") is not None else na(x.get("inv_sales"))
            L.append(
                f"| {x['code']} | {x['name']} | {x['industry']} | {inv_s} | {na(x.get('cl_qoq'), '%')} | "
                f"{na(x.get('cl_pct'), '%')} | {na(x.get('cum_yoy'), '%')} | {na(x.get('pe'))} |"
            )

    if res.get("near_misses"):
        L += ["", "## 三、差一項過關之遺珠診斷（Near-Misses）"]
        for nm in res["near_misses"][:6]:
            note = f" ｜ *商業模式提醒：{nm['ontology_note']}*" if nm.get("ontology_note") else ""
            L.append(
                f"- **{nm['code']} {nm['name']}**（{nm['industry']}｜{nm['business_model']}）："
                f"已過 {nm['passed_count']}/{nm['total_rules']} 項（{nm['passed_summary']}），僅差 **{nm['failed_rule']}**{note}"
            )

    L += [
        "",
        "### 資料口徑說明",
        "- `ROIC(投入資本近似)` = `TTM 營業利益 × (1 - 有效稅率) ÷ 平均(總權益 + 非流動負債)`；欲看精準存貨、合約負債與自由現金流，請對入選標的執行 Stage B 補抓（`--enrich <代號>` 或 `uanalyze_stock_card(fetch=True)`）。",
        f"- ※ {DISCLAIMER}",
    ]
    return "\n".join(L)


def format_stock_profile_markdown(prof: dict[str, Any]) -> str:
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    fm = prof.get("fundamental_metrics") or {}
    rv = prof.get("revenue_metrics") or {}
    val = prof.get("valuation") or {}
    bm = prof.get("business_model") or {}

    L = [
        f"# {prof['code']} {prof['name']} 全市場基本面體質檔（{prof['industry']}）",
        "",
        f"- **商業模式原型**：{bm.get('label', '—')}（{bm.get('match_reason', '')}）",
        f"- **最新評價**（{val.get('date', '—')}）：本益比 {na(val.get('pe'), ' 倍')} ｜ 淨值比 {na(val.get('pb'), ' 倍')} ｜ 現金殖利率 {na(val.get('yield'), '%')} ｜ 每股參考淨值 {na(fm.get('nav_per_share'), ' 元')}",
        f"- **最新季報**（{fm.get('fin_quarter', '尚未同步')}，庫內 {fm.get('fin_quarters_count', 0)} 季）：TTM EPS **{na(fm.get('ttm_eps'), ' 元')}** ｜ "
        f"TTM ROE **{na(fm.get('roe_ttm_pct'), '%')}** ｜ ROIC 近似 **{na(fm.get('roic_approx_pct'), '%')}** ｜ ROA {na(fm.get('roa_ttm_pct'), '%')}",
        f"- **杜邦三因子**：TTM 淨利率 {na(fm.get('net_margin_ttm'), '%')} × 總資產週轉率 {na(fm.get('asset_turnover'), ' 次')} × 權益乘數 {na(fm.get('equity_multiplier'), ' 倍')}",
        (
            f"- **會計品質與排雷**：本業獲利純度 **{na(fm.get('core_purity_pct'), '%')}**"
            f"（業外佔稅前 {na(fm.get('non_op_share_pct'), '%')}{'｜【業外偏高警戒】' if fm.get('non_op_trap') else ''}） ｜ "
            f"流動比率 {na(fm.get('current_ratio'), ' 倍')} ｜ 負債比率 {na(fm.get('debt_ratio_pct'), '%')}"
            + (f" ｜ Piotroski F-Score **{fm.get('f_score')}/{fm.get('f_score_max')}**" if fm.get("f_score") is not None else "")
        ),
        f"- **營業費用飛輪**：單季營收年增 {na(fm.get('rev_q_yoy_pct'), '%')} ｜ 營業利益年增 {na(fm.get('op_inc_q_yoy_pct'), '%')} ｜ "
        f"費用率稀釋 {na(fm.get('opex_dilution_pp'), ' 點')} ｜ 營運槓桿 DOL {na(fm.get('dol'), ' 倍')}",
        f"- **月營收動能**（{rv.get('rev_month', '—')}，庫內 {rv.get('rev_months_count', 0)} 個月）：單月年增 {na(rv.get('yoy'), '%')} ｜ 累計年增 {na(rv.get('cum_yoy'), '%')} ｜ "
        f"連續年增 {rv.get('rev_yoy_streak', 0)} 個月 ｜ 3M vs 12M 均線 {na(rv.get('rev_3m_vs_12m_pct'), '%')} ｜ "
        f"同月季節常模比 {na(rv.get('rev_seasonal_ratio'), ' 倍')}{' ｜ 【創庫內新高】' if rv.get('rev_is_new_high') else ''}",
    ]

    qt = prof.get("quarterly_trend") or []
    if qt:
        L += [
            "",
            "## 近 8 季單季三率與費用率軌跡",
            "| 季度 | 單季營收(仟元) | 毛利率 | 營業費用率 | 營益率 | 淨利率 | 單季 EPS | 每股淨值 |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for q in qt:
            rev_s = f"{q['revenue_q']:,.0f}" if q.get("revenue_q") is not None else "—"
            L.append(
                f"| {q['quarter']} | {rev_s} | {na(q.get('gross_margin_q'), '%')} | {na(q.get('opex_ratio_q'), '%')} | "
                f"{na(q.get('op_margin_q'), '%')} | {na(q.get('net_margin_q'), '%')} | {na(q.get('eps_q'))} | {na(q.get('nav_per_share'))} |"
            )

    L += ["", f"※ {DISCLAIMER}"]
    return "\n".join(L)


# ── 七、CLI 入口 ─────────────────────────────────────────────────────────────

def main(argv=None):
    ap = argparse.ArgumentParser(description="UAnalyze 5.0 全市場基本面資料湖與策略選股引擎")
    ap.add_argument("--sync", action="store_true", help="同步全市場季報彙總表（fin_market）與多月月營收（revenue）")
    ap.add_argument("--quarters", type=int, default=6, help="同步最近幾季全市場季報（預設 6，最大建議 12；設 0 跳過）")
    ap.add_argument("--months", type=int, default=13, help="同步最近幾個月全市場月營收（預設 13，支援 120 個月／10 年分段回補；設 0 跳過）")
    ap.add_argument("--max-requests", type=int, default=None, help="單次分段回補最多發送幾次網路請求（安全低頻斷點續傳）")
    ap.add_argument("--sync-filing-dates", action="store_true", help="從證交所公開電子書系統同步實際財報公告上傳日（fin_filing_dates）")
    ap.add_argument("--filing-codes", type=str, default=None, help="指定同步實際公告日的逗號分隔代號（預設 16 條供應鏈核心成員）")
    ap.add_argument("--filing-years", type=int, default=3, help="同步最近幾個民國年之實際財報上傳日（預設 3 年）")
    ap.add_argument("--screen", type=str, default=None, help=f"執行全市場策略選股：{', '.join(STRATEGIES.keys())}, custom")
    ap.add_argument("--industry", type=str, default=None, help="產業別關鍵字過濾")
    ap.add_argument("--with-ua-tables", action="store_true", help="選股時掛載本機 Phase 1a 優分析 2 張整表（私人本機研究用）")
    ap.add_argument("--stock", type=str, default=None, help="查詢單股全市場基本面體質檔")
    ap.add_argument("--enrich", type=str, default=None, help="Stage B：逗號分隔代號補抓 MOPS 存貨、合約負債與自由現金流")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    a = ap.parse_args(argv)

    store = Store()
    if a.sync:
        if a.quarters > 0:
            sync_market_financials(store, quarters=a.quarters)
        if a.months > 0:
            sync_market_revenue_history(store, months=a.months, max_requests=a.max_requests)
    if a.sync_filing_dates:
        fcodes = [c.strip() for c in a.filing_codes.replace("，", ",").split(",") if c.strip()] if a.filing_codes else None
        sync_fin_filing_dates(store, codes=fcodes, years=a.filing_years, max_requests=a.max_requests)
    if a.enrich:
        codes = [c.strip() for c in a.enrich.replace("，", ",").split(",") if c.strip()]
        print(json.dumps(enrich_candidates(codes, store), ensure_ascii=False, indent=2))
    if a.stock:
        prof = compute_stock_fundamental_profile(store, a.stock)
        print(json.dumps(prof, ensure_ascii=False, indent=2) if a.format == "json" else format_stock_profile_markdown(prof))
    if a.screen:
        res = screen_market_fundamentals(
            store, strategy=a.screen, industry=a.industry,
            include_ua_tables=a.with_ua_tables, limit=a.limit,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_fundamental_screen_markdown(res))


if __name__ == "__main__":
    sys.exit(main())
