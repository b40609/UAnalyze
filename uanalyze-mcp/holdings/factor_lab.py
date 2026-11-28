"""UAnalyze 5.0 Stage 4：Point-in-Time（無前視偏差）全市場因子與策略歷史勝率實驗室。

核心研究方法論：
1. 嚴格對齊台灣《證券交易法》第 36 條財報法定公告截止日，取截止日隔天起首個實際交易日為進場再平衡日：
   - Q4 年報（法定截止 3/31）→ 隔年 4/1 起首個交易日
   - Q1 季報（法定截止 5/15）→ 當年 5/16 起首個交易日
   - Q2 季報（法定截止 8/14）→ 當年 8/15 起首個交易日
   - Q3 季報（法定截止 11/14）→ 當年 11/15 起首個交易日
2. 零前視偏差（Zero Look-Ahead Bias）硬性隔離：
   - 在每個再平衡日 T_0 進行策略篩選時，系統僅能讀取 date <= Q_sig 的 fin_market 歷史財報列，
     完全切斷未來季報與最新一期才產出的 per／fin 表格。
   - 當時估值（PE／PB）以進場日 T_0 實際收盤價除以截止 Q_sig 之 TTM EPS 與每股淨值即時推算。
   - 持有 1 季（~3M）、2 季（~6M）與 4 季（~1Y）報酬全面採用官方除權息／減資還原係數（crash_adj）計算。
3. 參數消融與排雷實證（7 組對照）：
   - B0_market_eq：全市場等權基準（收盤 >= 15 元普通股）
   - S1_naive_high_roe：未排雷對照組（高 ROE >= 15%、表面低 PE <= 25 倍）
   - S2_pure_roic_moat：排雷實驗組（高 ROIC/ROE ＋ 本業純度 >= 80% ＋ 排除業外與循環低 PE 高峰）
   - S3_three_margins_up：三率雙升 ＋ 本業純度排雷
   - S4_opex_flywheel：營業費用飛輪（營收年增 >= 15% ＋ 費用率稀釋 ＋ 營益擴張 ＋ 本業純度）
   - S5_fscore_quality：Piotroski F-Score（>= 5/7）＋ 低負債 ＋ 流動比防禦
   - S6_trap_cohort：反面教材對照（高 ROE/低 PE 但觸發業外灌水或景氣循環高峰警訊）

嚴格遵守：只連官方公開白名單、零買賣推介禁語、零 LaTeX 數學語法、100% 確定性計算、誠實揭露交易成本與缺失出場樣本。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.factor_lab --sync --quarters 16
  python -X utf8 -m holdings.factor_lab --run --horizon all
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
from itertools import pairwise
import json
import statistics
import sys
from pathlib import Path
from typing import Any

from .crash import adjusted_return
from .data_integrity import cross_source_conflicts
from .fundamentals import (
    _compute_single_fin_metrics,
    parse_quarter_label,
    quarter_label,
    sync_market_financials,
)
from .ontology import classify_business_model
from .sources import MarketSource, PublicDataError
from .stat_guard import (
    build_negative_expectancy_alert,
    evaluate_return_series,
    multiple_testing_risk,
    walk_forward_efficiency,
)
from .store import Store

DISCLAIMER = (
    "免責聲明：本歷史因子與策略勝率實驗室完全依公開資訊觀測站歷史季報、證交所／櫃買中心歷史收盤價與官方除權息／減資還原係數計算，"
    "同時揭露毛報酬與計入台股手續費（0.1425%×2）、賣出證交稅（0.30%）及雙邊滑價（0.10%）之扣費淨報酬與 2 倍成本壓力測試，"
    "歷史統計不代表未來表現，僅供客觀研究與方法論檢驗，不構成任何投資推介。"
)

MIN_ENTRY_PRICE = 15.0
BLOWUP_THRESHOLD_PCT = -20.0
# 台股預設保守完整進出成本（%）：買進手續費 0.1425% + 賣出手續費 0.1425% + 賣出證交稅 0.30% + 雙邊滑價 0.10% = 0.685%
DEFAULT_ROUNDTRIP_COST_PCT = 0.685
DEFAULT_STRESS2X_COST_PCT = round(DEFAULT_ROUNDTRIP_COST_PCT * 2.0, 4)
BENCHMARK_ETF_CODE = "0050"
# 1Q 持有期滾動重選參數驗證：訓練 12 季、測試 4 季，網格為既有 ±20% 對稱擾動三格（0.8／1.0／1.2）
WF_TRAIN_QUARTERS = 12
WF_TEST_QUARTERS = 4
WF_PARAM_SCALES: tuple[float, ...] = (0.8, 1.0, 1.2)
WF_MIN_FOLDS = 3

STRATEGY_ORDER = (
    "B0_market_eq",
    "S1_naive_high_roe",
    "S2_pure_roic_moat",
    "S3_three_margins_up",
    "S4_opex_flywheel",
    "S5_fscore_quality",
    "S6_trap_cohort",
)

STRATEGY_META: dict[str, dict[str, str]] = {
    "B0_market_eq": {
        "name": "全市場等權基準",
        "short": "全市場基準",
        "group": "baseline",
        "desc": "進場日收盤 >= 15 元且已申報當季財報之全市場 4 碼普通股等權基準。",
    },
    "S1_naive_high_roe": {
        "name": "未排雷高 ROE × 低 PE（對照組）",
        "short": "未排雷高ROE",
        "group": "control",
        "desc": "TTM ROE >= 15%、進場日推算 PE 介於 0～25 倍；不檢查本業純度、不排除景氣循環低 PE 高峰。",
    },
    "S2_pure_roic_moat": {
        "name": "排雷 ROIC 護城河（消融組）",
        "short": "排雷護城河",
        "group": "core",
        "desc": "ROIC 近似 >= 12%、ROE >= 15%、毛利率 >= 25%、本業純度 >= 80%、排除業外灌水與循環低 PE 高峰、PE <= 25 倍。",
    },
    "S3_three_margins_up": {
        "name": "三率雙升 × 本業純度排雷",
        "short": "三率雙升排雷",
        "group": "core",
        "desc": "單季毛利率與營益率 YoY 均 >= +1.0 點、單季營收 YoY >= 10%、本業純度 >= 80%、排除業外灌水、PE <= 28 倍。",
    },
    "S4_opex_flywheel": {
        "name": "營業費用飛輪（營運槓桿）",
        "short": "費用飛輪",
        "group": "core",
        "desc": "單季營收 YoY >= 15%、營業費用率稀釋 >= +1.0 點、營益率 YoY >= +1.0 點、本業純度 >= 80%、PE <= 35 倍。",
    },
    "S5_fscore_quality": {
        "name": "Piotroski F-Score 高體質防禦",
        "short": "F-Score防禦",
        "group": "core",
        "desc": "公開版 F-Score >= 5/7、流動比率 >= 1.5 倍、負債比率 <= 55%、進場日 PB <= 2.0 倍、單季營收 YoY >= 0%。",
    },
    "S6_trap_cohort": {
        "name": "反面對照：業外灌水／循環低 PE 警戒池",
        "short": "業外/循環警戒",
        "group": "trap",
        "desc": "表面高 ROE（>= 15%）且低 PE（<= 25 倍），但觸發「業外佔稅前 > 20%／本業虧損」或「循環股 PE <= 10 × ROE >= 20%」警訊。",
    },
}


# ── 一、法定財報公告日曆與季度算術（嚴格 Point-in-Time） ─────────────────────

def shift_quarter(year: int, season: int, delta: int) -> tuple[int, int]:
    idx = year * 4 + (season - 1) + delta
    return idx // 4, (idx % 4) + 1


def quarter_statutory_deadline(q_label: str) -> dt.date | None:
    """回傳台灣《證交法》第 36 條一般上市櫃公司之法定財報公告截止日。"""
    parsed = parse_quarter_label(q_label)
    if not parsed:
        return None
    y, s = parsed
    if s == 4:
        return dt.date(y + 1, 3, 31)
    if s == 1:
        return dt.date(y, 5, 15)
    if s == 2:
        return dt.date(y, 8, 14)
    if s == 3:
        return dt.date(y, 11, 14)
    return None


def quarter_effective_start(q_label: str) -> dt.date | None:
    """回傳該季財報法定公告截止日「隔天」之最早合法交易起算日（保證市場已消化完整財報）。"""
    dl = quarter_statutory_deadline(q_label)
    return (dl + dt.timedelta(days=1)) if dl else None


def resolve_first_trading_day(start_date: dt.date, trading_days: list[str], max_gap_days: int = 12) -> str | None:
    """由已排序之交易日清單（YYYY-MM-DD）找第一個 >= start_date 且間隔不超過 max_gap_days 的開盤日。"""
    s_iso = start_date.isoformat()
    limit_iso = (start_date + dt.timedelta(days=max_gap_days)).isoformat()
    for d in trading_days:
        if d >= s_iso:
            return d if d <= limit_iso else None
    return None


def resolve_post_deadline_trading_day(
    deadline_date: dt.date,
    trading_days: list[str],
    max_gap_days: int = 12,
) -> str | None:
    """考量台灣《證交法》法定截止日遇例假日順延至次一營業日之規則，回傳「實際截止日之後」首個交易日。

    - 若 deadline_date 當天本身就是交易日（trading_days 含該日），則進場日為緊接的下一個交易日（> deadline_date）。
    - 若 deadline_date 落於例假日（不在 trading_days 中），且交易日清單完整包含前後月份開盤日，
      法定公告截止順延至第一個交易日 d_dl > deadline_date，因此進場日再順延至 d_dl 的下一個交易日，
      確保絕不早於實際順延截止日進場。
    - 若為精簡離線測試日曆（只給單一稀疏公告日且之後無近鄰交易日），回退至第一個 >= deadline+1 的交易日。
    """
    dl_iso = deadline_date.isoformat()
    next_iso = (deadline_date + dt.timedelta(days=1)).isoformat()
    limit_iso = (deadline_date + dt.timedelta(days=max_gap_days)).isoformat()
    cands = [d for d in trading_days if dl_iso <= d <= limit_iso]
    if not cands:
        return None
    if cands[0] == dl_iso:
        # 截止日當日即正常交易日 → 取隔日之後首交易日
        return cands[1] if len(cands) >= 2 else None
    # 截止日遇例假日：若緊接有多個連續交易日（代表完整月曆），cands[0] 為法定順延截止營業日 → 取 cands[1]
    if len(cands) >= 2:
        d0 = dt.date.fromisoformat(cands[0])
        d1 = dt.date.fromisoformat(cands[1])
        if (d1 - d0).days <= 5:
            return cands[1]
    return cands[0] if cands[0] >= next_iso else None


def _clean_code(code: str) -> bool:
    return len(code) == 4 and code.isdigit()


def _percentile(sorted_vals: list[float], p: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    pos = (len(sorted_vals) - 1) * p
    lo = int(pos)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 2)


# ── 二、歷史資料同步（財報＋交易日曆＋公告日收盤＋官方除權息減資還原） ────────

def _copy_local_quotes_if_available(store: Store, d_iso: str) -> int:
    """若該交易日已存在於 market_quotes 或 crash_prices（>= 1,400 檔），直接複製進 factor_prices 省去外網請求。"""
    for tbl in ("market_quotes", "crash_prices"):
        cnt = store.db.execute(f"SELECT COUNT(*) FROM {tbl} WHERE date=? AND close>0", (d_iso,)).fetchone()[0]
        if cnt >= 1400:
            rows = [
                {"code": r["code"], "date": d_iso, "close": float(r["close"]), "src": r["src"] or f"local:{tbl}"}
                for r in store.db.execute(f"SELECT code, close, src FROM {tbl} WHERE date=? AND close>0", (d_iso,))
                if _clean_code(r["code"])
            ]
            if rows:
                return store.upsert("factor_prices", rows)
    return 0


def sync_factor_lab_data(
    store: Store | None = None,
    *,
    quarters: int = 16,
    today: dt.date | None = None,
    src: MarketSource | None = None,
    log=print,
) -> dict[str, Any]:
    """斷點續抓補齊 Point-in-Time 因子實驗室所需之多季財報、歷史公告日收盤與除權息／減資還原表。"""
    store = store or Store()
    today = today or dt.date.today()
    src = src or MarketSource(today=today)

    # 1. 補齊全市場多季 fin_market（預設 16 季，涵蓋完整 4 季滾動與 YoY 多期實證）
    log(f"[FactorLab 1/4] 同步全市場季報彙總表（目標 {quarters} 季＋差分錨點）...")
    fin_res = sync_market_financials(store, quarters=quarters, today=today, log=log)

    all_q = [r[0] for r in store.db.execute("SELECT DISTINCT date FROM fin_market ORDER BY date")]
    # 找出需要開盤日曆的目標月份（含截止日月與隔月，避免 3/31 遇假日順延跨月）
    target_months: set[tuple[int, int]] = {(today.year, today.month)}
    deadlines: dict[str, dt.date] = {}
    for ql in all_q:
        dl = quarter_statutory_deadline(ql)
        if dl and dl < today:
            deadlines[ql] = dl
            target_months.add((dl.year, dl.month))
            nxt = dl + dt.timedelta(days=1)
            target_months.add((nxt.year, nxt.month))

    # 2. 補齊對應公告月份之 TWSE 加權指數交易日曆
    log(f"[FactorLab 2/4] 檢查並同步 {len(target_months)} 個財報公告月份之官方交易日曆（taiex）...")
    taiex_new = 0
    for y, m in sorted(target_months):
        ym = f"{y:04d}-{m:02d}"
        is_cur = (y == today.year and m == today.month)
        existing_m = store.db.execute("SELECT COUNT(*) FROM taiex WHERE substr(date,1,7)=?", (ym,)).fetchone()[0]
        if not is_cur and (existing_m >= 10 or store.fetched("taiex_m", "sii", ym)):
            continue
        try:
            rows = src.taiex_month(dt.date(y, m, 1))
            if rows:
                taiex_new += store.upsert("taiex", rows)
                if not is_cur:
                    store.mark("taiex_m", "sii", ym, len(rows))
        except Exception as e:
            log(f"  [taiex] {ym} 抓取失敗：{e}")

    trading_days = [r[0] for r in store.db.execute("SELECT date FROM taiex ORDER BY date")]
    rebalance_dates: dict[str, str] = {}
    for ql, dl_d in sorted(deadlines.items()):
        td = resolve_post_deadline_trading_day(dl_d, trading_days)
        if td:
            rebalance_dates[ql] = td

    # 3. 補齊所有再平衡交易日之全市場收盤價（factor_prices），本機已有則零請求複製
    needed_dates = sorted(set(rebalance_dates.values()))
    pending_quotes: dict[str, list[str]] = {"sii": [], "otc": []}
    copied_local = 0
    for d_iso in needed_dates:
        existing_fp = store.db.execute("SELECT COUNT(*) FROM factor_prices WHERE date=?", (d_iso,)).fetchone()[0]
        if existing_fp >= 1400:
            continue
        copied = _copy_local_quotes_if_available(store, d_iso)
        if copied >= 1400:
            copied_local += 1
            for mkt in ("sii", "otc"):
                if d_iso != today.isoformat():
                    store.mark("factor_q", mkt, d_iso, copied)
            continue
        for mkt in ("sii", "otc"):
            if d_iso != today.isoformat() and store.fetched("factor_q", mkt, d_iso):
                continue
            pending_quotes[mkt].append(d_iso)

    # 4. 檢查涵蓋年份之除權息／減資還原表（crash_adj）缺口並補齊
    adj_years: list[int] = []
    if needed_dates:
        min_y = int(needed_dates[0][:4])
        max_y = int(needed_dates[-1][:4])
        for y in range(min_y, max_y + 1):
            # 若該年未標記完整年度同步，或為當年（最新除權息仍會新增）就補抓
            is_cur_y = (y == today.year)
            if is_cur_y:
                adj_years.append(y)
            else:
                cnt_y = store.db.execute("SELECT COUNT(*) FROM crash_adj WHERE substr(date,1,4)=?", (str(y),)).fetchone()[0]
                if cnt_y < 500 or not (store.fetched("factor_adj", "sii", str(y)) and store.fetched("factor_adj", "otc", str(y))):
                    adj_years.append(y)

    log(
        f"[FactorLab 3/4] 再平衡日共 {len(needed_dates)} 天（本機直接複用 {copied_local} 天；"
        f"需抓收盤 sii={len(pending_quotes['sii'])} / otc={len(pending_quotes['otc'])} 天；"
        f"補齊還原表年份={adj_years}）..."
    )

    def _worker(mkt: str) -> dict[str, Any]:
        q_out: list[tuple[str, list[dict[str, Any]]]] = []
        a_out: list[tuple[int, list[dict[str, Any]]]] = []
        errs: list[str] = []
        for idx, d_iso in enumerate(pending_quotes[mkt], start=1):
            try:
                rows = src.day("quotes", mkt, dt.date.fromisoformat(d_iso))
                q_out.append((d_iso, rows))
                log(f"  [{mkt.upper()}] 公告日收盤 {idx}/{len(pending_quotes[mkt])}（{d_iso}：{len(rows)} 檔）")
            except Exception as e:
                errs.append(f"{mkt} quotes {d_iso}: {e}")
        for y in adj_years:
            s_d = dt.date(y, 1, 1)
            e_d = min(today, dt.date(y, 12, 31))
            comb: list[dict[str, Any]] = []
            try:
                comb.extend(src.exright_range(mkt, s_d, e_d))
            except Exception as e:
                errs.append(f"{mkt} exright {y}: {e}")
            try:
                comb.extend(src.capred_range(mkt, s_d, e_d))
            except Exception as e:
                errs.append(f"{mkt} capred {y}: {e}")
            try:
                comb.extend(src.split_range(mkt, s_d, e_d))
            except Exception as e:
                errs.append(f"{mkt} split {y}: {e}")
            a_out.append((y, comb))
            log(f"  [{mkt.upper()}] 官方除權息＋減資還原表 {y} 年：{len(comb)} 筆")
        return {"mkt": mkt, "quotes": q_out, "adj": a_out, "errors": errs}

    inserted_px = 0
    inserted_adj = 0
    errors: list[str] = list(fin_res.get("errors") or [])
    if any(pending_quotes.values()) or adj_years:
        with ThreadPoolExecutor(max_workers=2) as ex:
            outs = [f.result() for f in [ex.submit(_worker, m) for m in ("sii", "otc")]]
        outs.sort(key=lambda x: 0 if x["mkt"] == "otc" else 1)
        for res in outs:
            mkt = res["mkt"]
            errors.extend(res["errors"])
            for d_iso, rows in res["quotes"]:
                clean = [
                    {"code": r["code"], "date": d_iso, "close": r["close"], "src": r["src"]}
                    for r in rows
                    if _clean_code(r.get("code") or "") and r.get("close") is not None and r["close"] > 0
                ]
                if clean:
                    inserted_px += store.upsert("factor_prices", clean)
                    if d_iso != today.isoformat():
                        store.mark("factor_q", mkt, d_iso, len(clean))
            for y, arows in res["adj"]:
                clean_a = [r for r in arows if _clean_code(r.get("code") or "")]
                if clean_a:
                    inserted_adj += store.upsert("crash_adj", clean_a)
                if y < today.year:
                    store.mark("factor_adj", mkt, str(y), len(clean_a))

    log(f"[FactorLab 4/4] 同步完成：新增公告日收盤 {inserted_px} 筆、還原事件 {inserted_adj} 筆、涵蓋 {len(rebalance_dates)} 個財報再平衡期。")
    return {
        "fin_sync": fin_res,
        "taiex_new": taiex_new,
        "rebalance_dates": rebalance_dates,
        "inserted_prices": inserted_px,
        "inserted_adj": inserted_adj,
        "errors": errors,
    }


# ── 三、Point-in-Time 橫斷面快照建構與 7 組策略篩選（純本機、無前視偏差） ────

def resolve_effective_filing_date(
    code: str,
    q_label: str,
    filed_map: dict[tuple[str, str], str] | None = None,
) -> tuple[dt.date | None, str]:
    """回傳單檔單季之有效公告截止／揭露日：(日期, 來源模式 'actual' | 'statutory')。

    若 fin_filing_dates 已同步該股該季實際 MOPS 公告日且格式合法則採用之；
    若缺漏則退回《證交法》第 36 條一般業法定截止日（未涵蓋之逾期申報或金融保險業寬限期仍須參考研究限制揭露）。
    """
    if filed_map:
        raw = filed_map.get((str(code).strip(), str(q_label).strip()))
        if raw:
            try:
                return dt.date.fromisoformat(str(raw).strip()[:10]), "actual"
            except ValueError:
                pass
    return quarter_statutory_deadline(q_label), "statutory"


def load_filing_dates_map(store: Store) -> dict[tuple[str, str], str]:
    """從 fin_filing_dates 讀取 (code, quarter) -> filed_date（YYYY-MM-DD）；若表尚未建立安全回空字典。"""
    try:
        rows = store.db.execute("SELECT code, date, filed_date FROM fin_filing_dates WHERE filed_date IS NOT NULL AND filed_date != ''")
        return {(str(r["code"]).strip(), str(r["date"]).strip()): str(r["filed_date"]).strip()[:10] for r in rows}
    except Exception:
        return {}


def build_pit_snapshot(
    q_sig: str,
    entry_date: str,
    fm_by_code: dict[str, list[dict[str, Any]]],
    entry_prices: dict[str, float],
    ind_by_code: dict[str, str],
    *,
    filed_map: dict[tuple[str, str], str] | None = None,
    use_actual_filing_dates: bool = False,
) -> list[dict[str, Any]]:
    """建構單一財報再平衡日之嚴格 Point-in-Time 全市場基本面寬表。

    硬性隔離保證：
    - 嚴格截斷 fm_rows：僅保留 r["date"] <= q_sig 的歷史季報，且要求最新一筆即為 q_sig（已申報當季財報）。
    - 若 use_actual_filing_dates=True 且 filed_map 記錄了該股該季實際 MOPS 公告日，強制要求 filed_date < entry_date，
      杜絕逾期補申報或尚未公告卻提前被選入的前視偏誤。
    - 絕不傳入 fin 精細表或最新 per 表，PE／PB 完全由 entry_date 收盤價與當下截止 q_sig 之 TTM EPS／淨值即時計算。
    """
    snapshot: list[dict[str, Any]] = []
    for code, all_rows in fm_by_code.items():
        px = entry_prices.get(code)
        if px is None or px < MIN_ENTRY_PRICE:
            continue
        if use_actual_filing_dates and filed_map:
            eff_d, _mode = resolve_effective_filing_date(code, q_sig, filed_map)
            if eff_d is not None and eff_d.isoformat() >= entry_date:
                continue
        # Point-in-Time 硬截斷：嚴禁存取任何大於 q_sig 的未來季報
        hist_rows = [r for r in all_rows if r["date"] <= q_sig]
        if not hist_rows or hist_rows[-1]["date"] != q_sig:
            continue

        fm = _compute_single_fin_metrics(hist_rows, [])
        ind = ind_by_code.get(code) or "未分類"
        # Point-in-Time 硬性隔離：傳入 point_in_time=True，禁止使用 2026 年後見之明人工覆寫名單與供應鏈圖譜
        bm = classify_business_model(code, ind, point_in_time=True)

        ttm_eps = fm.get("ttm_eps")
        nav = fm.get("nav_per_share")
        pe_pit = round(px / ttm_eps, 2) if (ttm_eps is not None and ttm_eps > 0) else None
        pb_pit = round(px / nav, 2) if (nav is not None and nav > 0) else None

        roe_v = fm.get("roe_ttm_pct")
        dr_v = fm.get("debt_ratio_pct")
        cr_v = fm.get("current_ratio")
        # 純當期產業或財務結構判定景氣循環低 PE 高峰（含重資本高負債低流動比且極低 PE 高 ROE 特徵，零前視偏差）
        is_pit_cyclical_profile = (
            bm["id"] in ("commodity_cyclical", "tech_distributor")
            or (dr_v is not None and dr_v >= 55.0 and cr_v is not None and cr_v <= 1.2)
        )
        cyclical_peak_warning = bool(
            is_pit_cyclical_profile
            and pe_pit is not None and 0 < pe_pit <= 10.0
            and roe_v is not None and roe_v >= 20.0
        )

        snapshot.append({
            "code": code,
            "entry_date": entry_date,
            "entry_price": px,
            "industry": ind,
            "business_model_id": bm["id"],
            "pe_pit": pe_pit,
            "pb_pit": pb_pit,
            "cyclical_peak_warning": cyclical_peak_warning,
            **fm,
        })
    return snapshot


def classify_pit_strategies(
    rec: dict[str, Any],
    *,
    param_scale: float = 1.0,
) -> dict[str, bool]:
    """對單一標的於進場日 T_0 之 PIT 快照判定各對照／消融策略是否命中。

    param_scale 供 ±20% 對稱參數擾動穩健度檢驗使用（預設 1.0 與原規則完全等價）：
    - 0.8（放寬 20%）：下限門檻 ×0.8、估值與負債上限門檻 ×1.2（對稱 2 - sc）
    - 1.2（收緊 20%）：下限門檻 ×1.2、估值與負債上限門檻 ×0.8（對稱 2 - sc）
    """
    sc = max(0.5, min(1.5, float(param_scale)))
    upper_sc = max(0.5, 2.0 - sc)
    pe = rec.get("pe_pit")
    pb = rec.get("pb_pit")
    roe = rec.get("roe_ttm_pct")
    roic = rec.get("roic_approx_pct")
    gm = rec.get("gross_margin_q")
    gm_yoy = rec.get("gm_yoy_pp")
    om_yoy = rec.get("om_yoy_pp")
    rev_yoy = rec.get("rev_q_yoy_pct")
    opex_dil = rec.get("opex_dilution_pp")
    purity = rec.get("core_purity_pct")
    non_op_trap = bool(rec.get("non_op_trap"))
    cyc_warn = bool(rec.get("cyclical_peak_warning"))
    f_score = rec.get("f_score")
    cr = rec.get("current_ratio")
    dr = rec.get("debt_ratio_pct")

    pe_ok_25 = pe is not None and 0 < pe <= (25.0 * upper_sc)
    pe_ok_28 = pe is not None and 0 < pe <= (28.0 * upper_sc)
    pe_ok_35 = pe is not None and 0 < pe <= (35.0 * upper_sc)
    pb_ok_20 = pb is not None and 0 < pb <= (2.0 * upper_sc)
    pure_thr = min(95.0, 80.0 * sc) if sc > 1.0 else (80.0 * sc)
    pure_ok = (purity is not None and purity >= pure_thr) and (not non_op_trap)

    s1_naive = (roe is not None and roe >= (15.0 * sc)) and pe_ok_25
    s2_pure_moat = (
        (roic is not None and roic >= (12.0 * sc))
        and (roe is not None and roe >= (15.0 * sc))
        and (gm is not None and gm >= (25.0 * sc))
        and pure_ok
        and (not cyc_warn)
        and pe_ok_25
    )
    s3_margins = (
        (gm_yoy is not None and gm_yoy >= (1.0 * sc))
        and (om_yoy is not None and om_yoy >= (1.0 * sc))
        and (rev_yoy is not None and rev_yoy >= (10.0 * sc))
        and pure_ok
        and pe_ok_28
    )
    s4_flywheel = (
        (rev_yoy is not None and rev_yoy >= (15.0 * sc))
        and (opex_dil is not None and opex_dil >= (1.0 * sc))
        and (om_yoy is not None and om_yoy >= (1.0 * sc))
        and pure_ok
        and pe_ok_35
    )
    f_thr = 5 if abs(sc - 1.0) < 1e-9 else (4 if sc < 1.0 else 6)
    s5_fscore = (
        (f_score is not None and f_score >= f_thr)
        and (cr is not None and cr >= (1.5 * sc))
        and (dr is not None and dr <= (55.0 * upper_sc))
        and pb_ok_20
        and (rev_yoy is not None and rev_yoy >= 0.0)
    )
    s6_trap = s1_naive and (non_op_trap or cyc_warn)

    return {
        "B0_market_eq": True,
        "S1_naive_high_roe": s1_naive,
        "S2_pure_roic_moat": s2_pure_moat,
        "S3_three_margins_up": s3_margins,
        "S4_opex_flywheel": s4_flywheel,
        "S5_fscore_quality": s5_fscore,
        "S6_trap_cohort": s6_trap,
    }


PRICE_SOURCE_TABLES = ("crash_prices", "market_quotes", "factor_prices")


def _load_price_table_checked(
    store: Store,
    *,
    conflict_tol_pct: float = 1.5,
) -> tuple[dict[str, dict[str, float]], list[dict[str, Any]]]:
    """載入歷史日收盤價並做跨來源一致性防呆（紅隊 V8）。

    同一 (代號, 日期) 在不同來源表的收盤價相差超過 conflict_tol_pct% 時，視為壞槽位：
    從價格表移除（進場日缺價不入母體、出場日缺價計入 missing_exit），並回傳衝突清單供報告揭露，不再靜默採用。
    """
    src_rows: list[tuple[str, list[dict[str, Any]]]] = []
    for tbl in PRICE_SOURCE_TABLES:
        rows = [
            {"code": r["code"], "date": r["date"], "close": float(r["close"])}
            for r in store.db.execute(f"SELECT code, date, close FROM {tbl} WHERE close > 0")
            if _clean_code(r["code"])
        ]
        src_rows.append((tbl, rows))
    px_by_date: dict[str, dict[str, float]] = {}
    for _tbl, rows in src_rows:  # 後者覆蓋前者：factor_prices 優先
        for r in rows:
            px_by_date.setdefault(r["date"], {})[r["code"]] = r["close"]
    conflicts = cross_source_conflicts(src_rows, tol_pct=conflict_tol_pct)
    for cf in conflicts:
        px_by_date.get(cf["date"], {}).pop(cf["code"], None)
    return px_by_date, conflicts


def _load_price_table(store: Store) -> dict[str, dict[str, float]]:
    """載入所有可用歷史日收盤價（優先 factor_prices，次取 market_quotes 與 crash_prices 補位；跨來源矛盾槽位已剔除）。"""
    return _load_price_table_checked(store)[0]


def equal_weight_turnover(prev_codes: list[str] | set[str], cur_codes: list[str] | set[str]) -> dict[str, float] | None:
    """等權組合再平衡換手率，單邊與雙邊明確分開（紅隊 V9：避免 ×50 與 ×100 混用）。

    - 單邊（one-way）= 0.5 × Σ|w_new - w_old|，等於「賣出（或買進）佔組合的比例」。
    - 雙邊（two-way）= Σ|w_new - w_old| = 2 × 單邊，等於「買進加賣出合計佔組合的比例」。
    任一期為空組合時回傳 None（從現金建倉或全數清空不計入換手）。
    """
    prev_s, cur_s = set(prev_codes), set(cur_codes)
    if not prev_s or not cur_s:
        return None
    w0 = 1.0 / len(prev_s)
    w1 = 1.0 / len(cur_s)
    two_way = sum(abs((w1 if c in cur_s else 0.0) - (w0 if c in prev_s else 0.0)) for c in prev_s | cur_s)
    return {"one_way_pct": round(two_way * 50.0, 2), "two_way_pct": round(two_way * 100.0, 2)}


def detect_survivorship_universe(
    fm_by_code: dict[str, list[dict[str, Any]]],
    *,
    recent_quarters: int = 2,
    min_span_quarters: int = 8,
    max_stopped_ratio_pct: float = 0.5,
) -> dict[str, Any]:
    """偵測財報母體是否只剩「期末仍掛牌」的倖存者（紅隊 V2／V10）。

    判定：資料跨度 >= min_span_quarters 季，且最後一期財報早於「最新 recent_quarters 季」的公司（停止申報＝下市／併購）
    佔比 < max_stopped_ratio_pct%，即判為倖存者母體，報告必須強制揭露倖存者偏差，不得宣稱零倖存者偏差。
    """
    last_q: dict[str, str] = {c: rows[-1]["date"] for c, rows in fm_by_code.items() if rows}
    all_q = sorted({r["date"] for rows in fm_by_code.values() for r in rows})
    if not last_q or not all_q:
        return {"survivor_only": False, "codes_total": 0, "warning": None}
    latest = all_q[-1]
    parsed = parse_quarter_label(latest)
    recent: set[str] = {latest}
    if parsed:
        recent = {quarter_label(*shift_quarter(parsed[0], parsed[1], -k)) for k in range(recent_quarters)}
    stopped = sorted(c for c, q in last_q.items() if q not in recent)
    total = len(last_q)
    ratio = round(len(stopped) / total * 100.0, 2) if total else 0.0
    survivor_only = len(all_q) >= min_span_quarters and ratio < max_stopped_ratio_pct
    warning = None
    if survivor_only:
        warning = (
            f"倖存者偏差警示：財報母體 {total} 家公司中，最後一期財報早於最新 {recent_quarters} 季（{'、'.join(sorted(recent))}）"
            f"者僅 {len(stopped)} 家（{ratio}%），{all_q[0]}～{latest} 期間已下市或被併購的公司幾乎未納入選股母體；"
            "回測報酬與勝率可能高估，本報告不得宣稱零倖存者偏差。產業別亦以最新分類回推，同受此限。"
        )
    return {
        "survivor_only": survivor_only,
        "codes_total": total,
        "codes_stopped_reporting": len(stopped),
        "stopped_ratio_pct": ratio,
        "span_quarters": len(all_q),
        "latest_quarter": latest,
        "recent_window": sorted(recent),
        "warning": warning,
    }


def _compound_returns_pct(returns_pct: list[float]) -> float | None:
    """對非重疊期報酬序列（百分比）連乘計算累積複利報酬（%）。"""
    if not returns_pct:
        return None
    eq = 1.0
    for r in returns_pct:
        eq *= max(0.0, 1.0 + float(r) / 100.0)
    return round((eq - 1.0) * 100.0, 2)


def _evaluate_param_perturbation_gate(
    loose_net: float | None,
    base_net: float | None,
    tight_net: float | None,
    n_non_ov: int,
    *,
    is_baseline: bool = False,
) -> dict[str, Any]:
    """三關穩健度之 Gate 1：參數 ±20% 對稱擾動檢驗（防止單點調參過度擬合）。"""
    if is_baseline:
        return {
            "status": "not_applicable",
            "passed": False,
            "loose_0_8_net_pct": loose_net,
            "base_1_0_net_pct": base_net,
            "tight_1_2_net_pct": tight_net,
            "summary": "全市場基準組無策略篩選門檻，不適用參數擾動檢驗。",
        }
    if n_non_ov < 2 or base_net is None:
        return {
            "status": "insufficient_data",
            "passed": False,
            "loose_0_8_net_pct": loose_net,
            "base_1_0_net_pct": base_net,
            "tight_1_2_net_pct": tight_net,
            "summary": "非重疊期數不足，暫不判定參數穩健度。",
        }
    if base_net <= 0:
        return {
            "status": "fail",
            "passed": False,
            "loose_0_8_net_pct": loose_net,
            "base_1_0_net_pct": base_net,
            "tight_1_2_net_pct": tight_net,
            "summary": f"標準門檻扣費淨報酬 {base_net:+.2f}% <= 0%，無正優勢可驗。",
        }
    # 必須寬鬆與收緊兩側皆有有效選股樣本，不可單側有樣本即過關
    if loose_net is None or tight_net is None:
        return {
            "status": "insufficient_data",
            "passed": False,
            "loose_0_8_net_pct": loose_net,
            "base_1_0_net_pct": base_net,
            "tight_1_2_net_pct": tight_net,
            "summary": f"±20% 擾動有單側無有效選股（寬鬆 {loose_net if loose_net is not None else '無'}% / 收緊 {tight_net if tight_net is not None else '無'}%），暫不判定通過。",
        }
    neighbors = [loose_net, tight_net]
    if all(v > 0 for v in neighbors) and min(neighbors) >= base_net * 0.5:
        return {
            "status": "pass",
            "passed": True,
            "loose_0_8_net_pct": loose_net,
            "base_1_0_net_pct": base_net,
            "tight_1_2_net_pct": tight_net,
            "summary": f"±20% 對稱門檻皆維持正向（寬鬆 {loose_net:+.2f}% / 標準 {base_net:+.2f}% / 收緊 {tight_net:+.2f}%）。",
        }
    if all(v > 0 for v in neighbors):
        return {
            "status": "warn",
            "passed": False,
            "loose_0_8_net_pct": loose_net,
            "base_1_0_net_pct": base_net,
            "tight_1_2_net_pct": tight_net,
            "summary": f"±20% 仍為正但落差逾半（寬鬆 {loose_net:+.2f}% / 標準 {base_net:+.2f}% / 收緊 {tight_net:+.2f}%），對門檻敏感。",
        }
    return {
        "status": "fail",
        "passed": False,
        "loose_0_8_net_pct": loose_net,
        "base_1_0_net_pct": base_net,
        "tight_1_2_net_pct": tight_net,
        "summary": f"調整門檻 ±20% 後轉負（寬鬆 {loose_net:+.2f}% / 標準 {base_net:+.2f}% / 收緊 {tight_net:+.2f}%），具單點過擬合風險。",
    }


def _evaluate_cost_and_benchmark_gate(
    non_ov_net_mean: float | None,
    non_ov_stress2x_mean: float | None,
    non_ov_alpha_0050_net: float | None,
    n_non_ov: int,
) -> dict[str, Any]:
    """三關穩健度之 Gate 3：台股費稅＋2× 成本壓力＋對照含息 0050 淨報酬檢驗。"""
    if n_non_ov < 2 or non_ov_net_mean is None:
        return {
            "status": "insufficient_data",
            "passed": False,
            "summary": "非重疊期數不足，暫不判定成本與基準門檻。",
        }
    s2_txt = f"{non_ov_stress2x_mean:+.2f}%" if non_ov_stress2x_mean is not None else "—"
    if non_ov_net_mean <= 0 or (non_ov_stress2x_mean is not None and non_ov_stress2x_mean <= 0):
        return {
            "status": "fail",
            "passed": False,
            "summary": f"扣費後淨報酬 {non_ov_net_mean:+.2f}%（2× 壓力 {s2_txt}）未能維持正值，易遭交易成本吞噬。",
        }
    if non_ov_alpha_0050_net is not None and non_ov_alpha_0050_net <= 0:
        return {
            "status": "warn",
            "passed": False,
            "summary": (
                f"2× 成本壓力後仍正（{s2_txt}），但 1× 扣費相對含息 0050 超額為 "
                f"{non_ov_alpha_0050_net:+.2f} 點（跑輸大盤權值基準）。"
            ),
        }
    ex_txt = f"，且相對含息 0050 淨超額 {non_ov_alpha_0050_net:+.2f} 點" if non_ov_alpha_0050_net is not None else "（本樣本無 0050 價格對照）"
    return {
        "status": "pass",
        "passed": True,
        "summary": f"通過 1×/2× 台股費稅壓力測試（2× 淨均報酬 {s2_txt}）{ex_txt}。",
    }


def _summarize_horizon(
    period_records: list[dict[str, Any]],
    horizon_q: int = 1,
    *,
    strat_label: str = "",
    is_baseline: bool = False,
    param_perturbation_means: tuple[float | None, float | None] = (None, None),
    k_strategies: int = len(STRATEGY_ORDER),
) -> dict[str, Any]:
    """彙總某一策略於指定持有期（1Q / 2Q / 4Q）之跨期統計指標（含費稅、含息 0050、非重疊防自欺檢定與三關穩健度）。"""
    all_rets: list[float] = []
    beat_hits = 0
    blowups = 0
    missing_exit = 0
    total_selected = 0
    port_means: list[float] = []
    net_means: list[float] = []
    stress2x_means: list[float] = []
    cons50_means: list[float] = []
    worst100_means: list[float] = []
    port_alphas: list[float] = []
    med_alphas: list[float] = []
    alpha_0050_nets: list[float] = []
    period_wins_vs_mkt = 0
    valid_periods = 0
    empty_periods = 0

    for pr in period_records:
        missing_exit += pr["missing_exit"]
        total_selected += pr["selected_count"]
        if pr["valid_picks"] == 0:
            empty_periods += 1
            continue
        valid_periods += 1
        all_rets.extend(pr["_rets"])
        beat_hits += pr["_beat_hits"]
        blowups += pr["_blowups"]
        port_means.append(pr["portfolio_mean_pct"])
        if pr.get("net_portfolio_mean_pct") is not None:
            net_means.append(pr["net_portfolio_mean_pct"])
        if pr.get("stress2x_net_mean_pct") is not None:
            stress2x_means.append(pr["stress2x_net_mean_pct"])
        if pr.get("conservative_mean_minus50_pct") is not None:
            cons50_means.append(pr["conservative_mean_minus50_pct"])
        if pr.get("worst_case_mean_minus100_pct") is not None:
            worst100_means.append(pr["worst_case_mean_minus100_pct"])
        if pr["alpha_portfolio_pp"] is not None:
            port_alphas.append(pr["alpha_portfolio_pp"])
            if pr["alpha_portfolio_pp"] > 0:
                period_wins_vs_mkt += 1
        if pr["alpha_median_pp"] is not None:
            med_alphas.append(pr["alpha_median_pp"])
        if pr.get("alpha_vs_0050_net_pp") is not None:
            alpha_0050_nets.append(pr["alpha_vs_0050_net_pp"])

    # 非重疊子樣本（每隔 horizon_q 期取 1 期，作為防橫斷面相關假陽性之唯一合法統計檢定序列）
    non_ov_vals: list[float] = []
    non_ov_net: list[float] = []
    non_ov_stress2x: list[float] = []
    non_ov_0050: list[float] = []
    non_ov_excess_0050: list[float] = []
    for idx in range(0, len(period_records), max(1, horizon_q)):
        pr = period_records[idx]
        if pr["valid_picks"] > 0 and pr["portfolio_mean_pct"] is not None:
            non_ov_vals.append(pr["portfolio_mean_pct"])
            if pr.get("net_portfolio_mean_pct") is not None:
                non_ov_net.append(pr["net_portfolio_mean_pct"])
            if pr.get("stress2x_net_mean_pct") is not None:
                non_ov_stress2x.append(pr["stress2x_net_mean_pct"])
            if pr.get("bench_0050_adj_pct") is not None:
                non_ov_0050.append(pr["bench_0050_adj_pct"])
            if pr.get("alpha_vs_0050_net_pp") is not None:
                non_ov_excess_0050.append(pr["alpha_vs_0050_net_pp"])

    non_ov_net_mean = round(sum(non_ov_net) / len(non_ov_net), 2) if non_ov_net else None
    non_ov_s2_mean = round(sum(non_ov_stress2x) / len(non_ov_stress2x), 2) if non_ov_stress2x else None
    non_ov_0050_mean = round(sum(non_ov_0050) / len(non_ov_0050), 2) if non_ov_0050 else None
    non_ov_ex0050_mean = round(sum(non_ov_excess_0050) / len(non_ov_excess_0050), 2) if non_ov_excess_0050 else None

    ann_per_yr = 4.0 / max(1, horizon_q)
    sg_net = evaluate_return_series(non_ov_net, annualize_per_year=ann_per_yr, k_strategies=k_strategies)
    sg_ex0050 = evaluate_return_series(non_ov_excess_0050, annualize_per_year=ann_per_yr, k_strategies=k_strategies)

    # 三項穩健度檢驗卡（對標 FinLab Minimum Bar）
    gate1 = _evaluate_param_perturbation_gate(
        param_perturbation_means[0], non_ov_net_mean, param_perturbation_means[1], len(non_ov_net),
        is_baseline=is_baseline,
    )
    gate2 = sg_net["holdout"]
    gate3 = _evaluate_cost_and_benchmark_gate(
        non_ov_net_mean, non_ov_s2_mean, non_ov_ex0050_mean, len(non_ov_net)
    )
    gates_passed = int(bool(gate1["passed"])) + int(bool(gate2["passed"])) + int(bool(gate3["passed"]))
    if gates_passed == 3:
        gate_badge = "3/3 通過"
    elif any(g["status"] == "fail" for g in (gate1, gate2, gate3)):
        gate_badge = f"{gates_passed}/3 警示"
    else:
        gate_badge = f"{gates_passed}/3 觀察"

    neg_alert = build_negative_expectancy_alert(
        non_ov_net,
        excess_vs_0050_pct=non_ov_excess_0050 if non_ov_excess_0050 else None,
        label=strat_label or "本策略",
        min_periods=4,
    )

    n = len(all_rets)
    sorted_r = sorted(all_rets)
    clean_periods = [
        {k: v for k, v in pr.items() if not k.startswith("_")}
        for pr in period_records
    ]

    return {
        "periods_tested": valid_periods,
        "effective_independent_periods": round(valid_periods / max(1, horizon_q), 1),
        "empty_periods": empty_periods,
        "total_picks": n,
        "avg_picks_per_period": round(n / valid_periods, 1) if valid_periods else 0.0,
        "missing_exit_count": missing_exit,
        "missing_exit_pct": round(missing_exit / total_selected * 100.0, 2) if total_selected else 0.0,
        "median_return_pct": round(statistics.median(sorted_r), 2) if n else None,
        "mean_return_pct": round(sum(sorted_r) / n, 2) if n else None,
        "portfolio_mean_pct": round(sum(port_means) / len(port_means), 2) if port_means else None,
        "net_portfolio_mean_pct": round(sum(net_means) / len(net_means), 2) if net_means else None,
        "stress2x_net_mean_pct": round(sum(stress2x_means) / len(stress2x_means), 2) if stress2x_means else None,
        "conservative_mean_minus50_pct": round(sum(cons50_means) / len(cons50_means), 2) if cons50_means else None,
        "worst_case_mean_minus100_pct": round(sum(worst100_means) / len(worst100_means), 2) if worst100_means else None,
        "non_overlap_periods": len(non_ov_vals),
        "non_overlap_portfolio_mean_pct": round(sum(non_ov_vals) / len(non_ov_vals), 2) if non_ov_vals else None,
        "non_overlap_net_mean_pct": non_ov_net_mean,
        "non_overlap_stress2x_mean_pct": non_ov_s2_mean,
        "non_overlap_0050_mean_pct": non_ov_0050_mean,
        "non_overlap_alpha_vs_0050_net_pp": non_ov_ex0050_mean,
        "cumulative_net_return_pct": _compound_returns_pct(non_ov_net),
        "cumulative_0050_return_pct": _compound_returns_pct(non_ov_0050),
        "p25_return_pct": _percentile(sorted_r, 0.25),
        "p75_return_pct": _percentile(sorted_r, 0.75),
        "win_rate_pct": round(sum(1 for x in sorted_r if x > 0) / n * 100.0, 1) if n else None,
        "beat_market_rate_pct": round(beat_hits / n * 100.0, 1) if n else None,
        "period_beat_market_rate_pct": round(period_wins_vs_mkt / len(port_alphas) * 100.0, 1) if port_alphas else None,
        "alpha_median_pp": round(sum(med_alphas) / len(med_alphas), 2) if med_alphas else None,
        "alpha_portfolio_pp": round(sum(port_alphas) / len(port_alphas), 2) if port_alphas else None,
        "alpha_vs_0050_net_pp": round(sum(alpha_0050_nets) / len(alpha_0050_nets), 2) if alpha_0050_nets else None,
        "blowup_rate_pct": round(blowups / n * 100.0, 1) if n else None,
        "stat_guard": {
            "unit": "non_overlapping_period_portfolios",
            "net": sg_net,
            "excess_vs_0050": sg_ex0050,
        },
        "robustness_gates": {
            "passed_count": gates_passed,
            "total_gates": 3,
            "badge": gate_badge,
            "param_perturbation": gate1,
            "temporal_holdout": gate2,
            "cost_and_0050_benchmark": gate3,
        },
        "negative_expectancy_alert": neg_alert,
        "periods": clean_periods,
    }


def run_factor_lab(
    store: Store | None = None,
    *,
    horizons: tuple[int, ...] = (1, 2, 4),
    min_market_coverage: int = 1400,
    roundtrip_cost_pct: float = DEFAULT_ROUNDTRIP_COST_PCT,
    use_actual_filing_dates: bool = False,
) -> dict[str, Any]:
    """純本機執行全市場 Point-in-Time 因子與策略歷史勝率實證（零外網、無前視偏差）。

    - min_market_coverage：單一再平衡日至少需涵蓋多少檔收盤價才納入統計（預設 1400；離線小樣本測試可顯式覆寫）。
    - roundtrip_cost_pct：完整進出雙邊台股交易成本（%，預設 0.685% = 雙邊手續費 0.285% + 賣出證交稅 0.30% + 滑價 0.10%）。
    - use_actual_filing_dates：若為 True 且 fin_filing_dates 有實際 MOPS 公告日，強制過濾 filed_date >= entry_date 之逾期／未公告標的。
    """
    store = store or Store()
    cost_1x = max(0.0, float(roundtrip_cost_pct))
    cost_2x = round(cost_1x * 2.0, 4)
    filed_map = load_filing_dates_map(store) if use_actual_filing_dates else {}

    # 1. 載入全市場 fin_market（按 code, date 升冪排序）
    fm_by_code: dict[str, list[dict[str, Any]]] = {}
    all_quarters_set: set[str] = set()
    for r in store.db.execute("SELECT * FROM fin_market ORDER BY code, date"):
        c = r["code"]
        if _clean_code(c):
            d = dict(r)
            fm_by_code.setdefault(c, []).append(d)
            all_quarters_set.add(d["date"])

    all_quarters = sorted(all_quarters_set)
    survivorship = detect_survivorship_universe(fm_by_code)
    if len(all_quarters) < 5:
        return {
            "ready": False,
            "error": (
                f"本機 fin_market 目前僅有 {len(all_quarters)} 季（至少需 5 季以上才能進行無前視偏差多期回測），"
                "請先執行：python -X utf8 -m holdings.factor_lab --sync --quarters 16"
            ),
            "quarters_in_db": all_quarters,
            "disclaimer": DISCLAIMER,
        }

    # 2. 載入交易日曆、歷史收盤與官方除權息減資還原表
    trading_days = [r[0] for r in store.db.execute("SELECT date FROM taiex ORDER BY date")]
    px_by_date, price_conflicts = _load_price_table_checked(store)

    # 若 taiex 涵蓋不足，但 price 表本身有完整交易日（例如離線單元測試），以 price 表的日期補齊交易日清單
    all_avail_days = sorted(set(trading_days) | set(px_by_date.keys()))

    adj_by_code: dict[str, list[dict[str, Any]]] = {}
    for r in store.db.execute("SELECT code, date, kind, factor FROM crash_adj ORDER BY date"):
        adj_by_code.setdefault(r["code"], []).append(dict(r))

    ind_by_code: dict[str, str] = {}
    for r in store.db.execute("SELECT code, industry FROM revenue WHERE industry IS NOT NULL AND industry != '' ORDER BY date"):
        ind_by_code[r["code"]] = r["industry"]

    # 3. 對齊每一季之「法定公告截止日（含例假日順延）後首個達覆蓋門檻之交易日」
    q_to_date: dict[str, str] = {}
    skipped_low_cov: list[dict[str, Any]] = []
    for ql in all_quarters:
        dl = quarter_statutory_deadline(ql)
        if not dl:
            continue
        td = resolve_post_deadline_trading_day(dl, all_avail_days)
        if not td:
            continue
        cnt = len(px_by_date.get(td) or {})
        if cnt >= min_market_coverage:
            q_to_date[ql] = td
        elif cnt > 0:
            skipped_low_cov.append({"quarter": ql, "date": td, "price_count": cnt, "required": min_market_coverage})

    # 確認至少能配對出 1 個有效進場→出場持有期
    # 必須從已有 4 季完整單季差分（可算 TTM）的季度才開始作為訊號進場季
    valid_signal_quarters: list[str] = []
    for ql in all_quarters:
        if ql not in q_to_date:
            continue
        parsed = parse_quarter_label(ql)
        if not parsed:
            continue
        # 檢查該季往前 3 季（共 4 季）是否都在庫內
        req4 = [quarter_label(*shift_quarter(parsed[0], parsed[1], -k)) for k in range(4)]
        if all(rq in all_quarters_set for rq in req4):
            valid_signal_quarters.append(ql)

    # 預先計算每一個訊號季的嚴格 PIT 快照與策略歸屬（含 ±20% 參數擾動快取）
    pit_cache: dict[str, tuple[list[dict[str, Any]], dict[str, list[str]]]] = {}
    pit_perturb_cache: dict[str, dict[float, dict[str, list[str]]]] = {}
    for ql in valid_signal_quarters:
        d0 = q_to_date[ql]
        snap = build_pit_snapshot(
            ql, d0, fm_by_code, px_by_date[d0], ind_by_code,
            filed_map=filed_map,
            use_actual_filing_dates=use_actual_filing_dates,
        )
        picks_by_strat: dict[str, list[str]] = {s: [] for s in STRATEGY_ORDER}
        p_08: dict[str, list[str]] = {s: [] for s in STRATEGY_ORDER}
        p_12: dict[str, list[str]] = {s: [] for s in STRATEGY_ORDER}
        for rec in snap:
            for s, hit in classify_pit_strategies(rec, param_scale=1.0).items():
                if hit:
                    picks_by_strat[s].append(rec["code"])
            for s, hit in classify_pit_strategies(rec, param_scale=0.8).items():
                if hit:
                    p_08[s].append(rec["code"])
            for s, hit in classify_pit_strategies(rec, param_scale=1.2).items():
                if hit:
                    p_12[s].append(rec["code"])
        pit_cache[ql] = (snap, picks_by_strat)
        pit_perturb_cache[ql] = {0.8: p_08, 1.2: p_12}

    # 3b. 每季再平衡換手率（單邊／雙邊分開列示；只計相鄰兩個訊號季都有選股的期數）
    turnover_by_strat: dict[str, dict[str, Any]] = {}
    for s in STRATEGY_ORDER:
        tos: list[dict[str, float]] = []
        for q_prev, q_cur in pairwise(valid_signal_quarters):
            pp = parse_quarter_label(q_prev)
            if not pp or quarter_label(*shift_quarter(pp[0], pp[1], 1)) != q_cur:
                continue
            t = equal_weight_turnover(pit_cache[q_prev][1][s], pit_cache[q_cur][1][s])
            if t is not None:
                tos.append(t)
        avg_one = round(sum(t["one_way_pct"] for t in tos) / len(tos), 2) if tos else None
        turnover_by_strat[s] = {
            "rebalances_counted": len(tos),
            "avg_one_way_pct_per_rebalance": avg_one,
            "avg_two_way_pct_per_rebalance": None if avg_one is None else round(avg_one * 2.0, 2),
            "annual_one_way_pct": None if avg_one is None else round(avg_one * 4.0, 1),
            "annual_two_way_pct": None if avg_one is None else round(avg_one * 8.0, 1),
        }

    # 4. 針對每個持有期（1Q, 2Q, 4Q）計算所有策略之除權息還原報酬、費稅淨報酬、含息 0050 對照與消融統計
    horizon_results: dict[str, Any] = {}
    any_period = False
    for h_q in horizons:
        h_key = f"{h_q}Q"
        per_strat_periods: dict[str, list[dict[str, Any]]] = {s: [] for s in STRATEGY_ORDER}
        perturb_non_ov_net: dict[str, dict[float, list[float]]] = {
            s: {0.8: [], 1.2: []} for s in STRATEGY_ORDER
        }
        pairs_used: list[dict[str, str]] = []
        pair_idx = 0
        # 1Q 滾動驗證用：每期每個擾動尺度的扣費淨報酬（無選股＝持有現金記 0）與有效成交檔數，逐期對齊
        wf_cells: dict[str, dict[float, list[float]]] = {s: {sc: [] for sc in WF_PARAM_SCALES} for s in STRATEGY_ORDER}
        wf_trades: dict[str, dict[float, list[float]]] = {s: {sc: [] for sc in WF_PARAM_SCALES} for s in STRATEGY_ORDER}
        wf_bench: list[float | None] = []  # 同期含息 0050 報酬，供滾動驗證改看「對 0050 扣費淨超額」

        for ql in valid_signal_quarters:
            parsed = parse_quarter_label(ql)
            if not parsed:
                continue
            exit_q = quarter_label(*shift_quarter(parsed[0], parsed[1], h_q))
            if exit_q not in q_to_date:
                continue
            d0 = q_to_date[ql]
            d1 = q_to_date[exit_q]
            if d1 <= d0:
                continue
            any_period = True
            is_non_ov_slot = (pair_idx % max(1, h_q) == 0)
            pair_idx += 1
            pairs_used.append({"signal_quarter": ql, "entry_date": d0, "exit_quarter": exit_q, "exit_date": d1})

            snap, picks_by_strat = pit_cache[ql]
            px0_map = px_by_date[d0]
            px1_map = px_by_date[d1]
            # 防前視硬斷言：訊號（PE／PB、股價門檻）與成交使用同一個進場日收盤價，不得改用之後任何價格
            for rec in snap:
                if rec["entry_date"] != d0 or px0_map.get(rec["code"]) != rec["entry_price"]:
                    raise RuntimeError(
                        f"factor_lab 防前視斷言失敗：{rec['code']} 訊號價日 {rec['entry_date']} 與成交日 {d0} 或價格不一致"
                    )

            # 同步計算含息還原 0050 大盤權值基準（FinLab 最低門檻公平對照）
            bench_0050_pct: float | None = None
            p0_0050 = px0_map.get(BENCHMARK_ETF_CODE)
            p1_0050 = px1_map.get(BENCHMARK_ETF_CODE)
            if p0_0050 is not None and p1_0050 is not None:
                bench_0050_pct, _ = adjusted_return(
                    p0_0050, p1_0050, adj_by_code.get(BENCHMARK_ETF_CODE) or [], d0, d1
                )

            # 先計算當期全市場基準報酬，供同期間 Alpha 與擊敗率計算
            code_ret: dict[str, float | None] = {}
            for rec in snap:
                c = rec["code"]
                p0 = px0_map.get(c)
                p1 = px1_map.get(c)
                if p1 is None:
                    code_ret[c] = None
                else:
                    r_pct, _ = adjusted_return(p0, p1, adj_by_code.get(c) or [], d0, d1)
                    code_ret[c] = r_pct

            b0_codes = picks_by_strat["B0_market_eq"]
            b0_rets = [code_ret[c] for c in b0_codes if code_ret.get(c) is not None]
            b0_med = round(statistics.median(b0_rets), 2) if b0_rets else None
            b0_mean = round(sum(b0_rets) / len(b0_rets), 2) if b0_rets else None

            if h_q == 1:
                wf_bench.append(bench_0050_pct)
                for p_sc in (0.8, 1.2):
                    p_map = pit_perturb_cache[ql][p_sc]
                    for s in STRATEGY_ORDER:
                        r_p = [code_ret[c] for c in p_map[s] if code_ret.get(c) is not None]
                        wf_cells[s][p_sc].append(round(sum(r_p) / len(r_p) - cost_1x, 4) if r_p else 0.0)
                        wf_trades[s][p_sc].append(float(len(r_p)))

            # 計算 ±20% 參數擾動於非重疊期之扣費淨報酬
            if is_non_ov_slot:
                for p_sc in (0.8, 1.2):
                    p_map = pit_perturb_cache[ql][p_sc]
                    for s in STRATEGY_ORDER:
                        r_p = [code_ret[c] for c in p_map[s] if code_ret.get(c) is not None]
                        if r_p:
                            perturb_non_ov_net[s][p_sc].append(round(sum(r_p) / len(r_p) - cost_1x, 2))

            for s in STRATEGY_ORDER:
                sel_codes = picks_by_strat[s]
                valid_rets: list[float] = []
                miss = 0
                for c in sel_codes:
                    rv = code_ret.get(c)
                    if rv is None:
                        miss += 1
                    else:
                        valid_rets.append(rv)

                if valid_rets:
                    p_med = round(statistics.median(valid_rets), 2)
                    p_mean = round(sum(valid_rets) / len(valid_rets), 2)
                    p_net = round(p_mean - cost_1x, 2)
                    p_s2 = round(p_mean - cost_2x, 2)
                    tot_cnt = len(valid_rets) + miss
                    c50_mean = round((sum(valid_rets) + miss * -50.0) / tot_cnt, 2)
                    w100_mean = round((sum(valid_rets) + miss * -100.0) / tot_cnt, 2)
                    b_hits = sum(1 for x in valid_rets if (b0_med is not None and x > b0_med))
                    bl_hits = sum(1 for x in valid_rets if x <= BLOWUP_THRESHOLD_PCT)
                    a_med = round(p_med - b0_med, 2) if b0_med is not None else None
                    a_port = round(p_mean - b0_mean, 2) if b0_mean is not None else None
                    a_0050_gross = round(p_mean - bench_0050_pct, 2) if bench_0050_pct is not None else None
                    a_0050_net = round(p_net - bench_0050_pct, 2) if bench_0050_pct is not None else None
                else:
                    p_med = None
                    p_mean = None
                    p_net = None
                    p_s2 = None
                    c50_mean = None
                    w100_mean = None
                    b_hits = 0
                    bl_hits = 0
                    a_med = None
                    a_port = None
                    a_0050_gross = None
                    a_0050_net = None

                if h_q == 1:
                    wf_cells[s][1.0].append(float(p_net) if p_net is not None else 0.0)
                    wf_trades[s][1.0].append(float(len(valid_rets)))

                per_strat_periods[s].append({
                    "signal_quarter": ql,
                    "entry_date": d0,
                    "exit_quarter": exit_q,
                    "exit_date": d1,
                    "selected_count": len(sel_codes),
                    "valid_picks": len(valid_rets),
                    "missing_exit": miss,
                    "median_return_pct": p_med,
                    "portfolio_mean_pct": p_mean,
                    "cost_1x_pct": cost_1x,
                    "net_portfolio_mean_pct": p_net,
                    "stress2x_net_mean_pct": p_s2,
                    "conservative_mean_minus50_pct": c50_mean,
                    "worst_case_mean_minus100_pct": w100_mean,
                    "benchmark_median_pct": b0_med,
                    "benchmark_mean_pct": b0_mean,
                    "bench_0050_adj_pct": bench_0050_pct,
                    "alpha_median_pp": a_med,
                    "alpha_portfolio_pp": a_port,
                    "alpha_vs_0050_gross_pp": a_0050_gross,
                    "alpha_vs_0050_net_pp": a_0050_net,
                    "blowup_rate_pct": round(bl_hits / len(valid_rets) * 100.0, 1) if valid_rets else None,
                    "_rets": valid_rets,
                    "_beat_hits": b_hits,
                    "_blowups": bl_hits,
                })

        strat_table = []
        horizon_alerts: list[dict[str, Any]] = []
        for s in STRATEGY_ORDER:
            meta_s = STRATEGY_META[s]
            p08_vals = perturb_non_ov_net[s][0.8]
            p12_vals = perturb_non_ov_net[s][1.2]
            p08_mean = round(sum(p08_vals) / len(p08_vals), 2) if p08_vals else None
            p12_mean = round(sum(p12_vals) / len(p12_vals), 2) if p12_vals else None
            stats_s = _summarize_horizon(
                per_strat_periods[s],
                horizon_q=h_q,
                strat_label=meta_s["short"],
                is_baseline=(meta_s["group"] == "baseline"),
                param_perturbation_means=(p08_mean, p12_mean),
                k_strategies=len(STRATEGY_ORDER),
            )
            if h_q == 1 and meta_s["group"] != "baseline":
                stats_s["walk_forward"] = _walk_forward_for_strategy(
                    wf_cells[s], wf_trades[s], k_strategies=len(STRATEGY_ORDER),
                )
                stats_s["walk_forward_vs_0050"] = _walk_forward_for_strategy(
                    wf_cells[s], wf_trades[s], k_strategies=len(STRATEGY_ORDER), bench=wf_bench,
                )
            if stats_s.get("negative_expectancy_alert") and meta_s["group"] == "core":
                horizon_alerts.append({"strategy_id": s, **stats_s["negative_expectancy_alert"]})
            strat_table.append({
                "id": s,
                "name": meta_s["name"],
                "short": meta_s["short"],
                "group": meta_s["group"],
                "desc": meta_s["desc"],
                **stats_s,
            })

        # 自動提煉「排雷消融」核心對照摘要（S2 排雷護城河 vs S1 未排雷 vs S6 業外／循環警戒）
        by_id = {x["id"]: x for x in strat_table}
        ablation = _build_ablation_takeaways(by_id)
        overlap_tag = "非重疊" if h_q == 1 else f"滾動重疊，約當獨立期數約 {round(len(pairs_used) / h_q, 1)} 期"

        horizon_results[h_key] = {
            "horizon_quarters": h_q,
            "overlapping": h_q > 1,
            "label": f"{h_q} 季持有（約 {h_q * 3} 個月，{overlap_tag}）",
            "periods_available": len(pairs_used),
            "effective_independent_periods": round(len(pairs_used) / h_q, 1),
            "date_pairs": pairs_used,
            "strategies": strat_table,
            "ablation": ablation,
            "multiple_testing": multiple_testing_risk(len(STRATEGY_ORDER)),
            "negative_expectancy_alerts": horizon_alerts,
            **({"walk_forward_summary": _walk_forward_feasibility(strat_table)} if h_q == 1 else {}),
        }

    if not any_period:
        return {
            "ready": False,
            "error": (
                "本機尚無可配對且達覆蓋門檻之歷史財報公告日收盤價（factor_prices），無法進行多期還原報酬實證。"
                "請先執行：python -X utf8 -m holdings.factor_lab --sync --quarters 16"
            ),
            "quarters_in_db": all_quarters,
            "rebalance_dates_matched": q_to_date,
            "skipped_low_coverage_dates": skipped_low_cov,
            "disclaimer": DISCLAIMER,
        }

    adj_years_cov = sorted({
        r[0] for r in store.db.execute("SELECT DISTINCT substr(date,1,4) FROM crash_adj")
        if r[0]
    })

    return {
        "ready": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "methodology": {
            "point_in_time": "嚴格截斷 fin_market（僅用 date <= 訊號季，且逐檔驗證連續 4 季無跳季），於法定公告截止日（遇例假日自動順延）後首個交易日進場，即時以進場日收盤推算 PE／PB，絕不使用未來財報或最新評價表。",
            "return_basis": "全數採證交所／櫃買中心歷史收盤價並連乘官方除權息與減資還原係數（crash_adj）。",
            "universe_filter": f"進場日收盤 >= {MIN_ENTRY_PRICE:.0f} 元且已申報當季財報之 4 碼上市櫃普通股（單日全市場覆蓋門檻 >= {min_market_coverage} 檔）。",
            "blowup_def": f"持有期還原報酬 <= {BLOWUP_THRESHOLD_PCT:.0f}% 定義為踩雷樣本。",
            "execution_assumption": "訊號與成交同為進場日收盤（T 日收盤計算 PE／PB 與股價門檻，T 日收盤成交）；不使用 T 日之後任何價格決定選股，也不以收盤後才知道的資訊在同日開盤成交。",
            "turnover_definition": "單邊換手 = 0.5 × Σ|新權重 - 舊權重|（等權每季再平衡）；雙邊換手 = 單邊 × 2。年化以每年 4 次再平衡計。",
            "survivorship": survivorship.get("warning") or "財報母體含期間內停止申報（下市／併購）之公司，倖存者偏差相對有限（仍未含從未進入本機資料庫者）。",
            "cost_model": f"單次完整進出扣費 {cost_1x:.3f}%（手續費 0.1425%×2 + 證交稅 0.30% + 滑價 0.10%），並加計 2× 壓力（{cost_2x:.3f}%）與同期含息還原 0050 對照。",
            "stat_guard": "所有顯著性檢定（Lentz Student-t、置中 Bootstrap 95% CI、單一時序 Holdout、R7 蒙地卡羅路徑與 DP 連虧）嚴格以「非重疊期間投組報酬序列」計算，避免同季多股橫斷面相關製造假陽性。",
            "limitations": [
                *([survivorship["warning"]] if survivorship.get("survivor_only") else []),
                *([f"跨來源收盤價矛盾（相差 > 1.5%）之 {len(price_conflicts)} 個槽位已剔除，不參與進場與出場報酬計算。"] if price_conflicts else []),
                f"扣費淨報酬（net_portfolio_mean_pct）採保守全進出 {cost_1x:.3f}% 估算，實際小市值標的成交量衝擊仍可能高於固定滑價假設。",
                "進場後若因下市、併購或暫停交易致到期日無收盤價，於 missing_exit_count／missing_exit_pct 揭露並另算「缺出場一律以 -100% 歸零」之最嚴保守下界（worst_case_mean_minus100_pct）。",
                (
                    f"已啟用實際財報公告日表（fin_filing_dates 共 {len(filed_map)} 筆）防逾期前視，未登錄個股退回一般業法定截止日（金融保險業公告期限較寬裕與未登錄逾期申報仍具微幅時間差風險）。"
                    if use_actual_filing_dates and filed_map
                    else "預設採《證交法》第 36 條一般業法定截止日（未逐家同步 MOPS 實際申報時間戳，fin_filing_dates 目前為選配架構接口）：極少數逾期未於法定期限申報公司及適用較寬裕期限之金融保險業具微幅時間差風險（核心基本面策略 S2/S3/S4 聚焦一般業已自然隔絕金融業）。"
                ),
                "2Q 與 4Q 持有期屬滾動重疊樣本，所有統計檢定、複利累積與三關穩健度一律以非重疊子樣本計算。",
                "產業別標籤以最新彙總檔對照回溯，少數曾變更產業分類之個股可能略有差異。",
            ],
        },
        "coverage": {
            "fin_market_quarters": all_quarters,
            "signal_quarters_ready": valid_signal_quarters,
            "rebalance_dates": q_to_date,
            "skipped_low_coverage_dates": skipped_low_cov,
            "min_market_coverage": min_market_coverage,
            "adj_years_covered": adj_years_cov,
        },
        "horizons": horizon_results,
        "turnover": {
            "definition": "單邊 = 0.5 × Σ|Δw|；雙邊 = Σ|Δw| = 2 × 單邊",
            "by_strategy": turnover_by_strat,
        },
        "survivorship_audit": survivorship,
        "data_integrity": {
            "price_source_conflicts": len(price_conflicts),
            "conflict_samples": price_conflicts[:20],
        },
        "disclaimer": DISCLAIMER,
    }


def _walk_forward_for_strategy(
    cells: dict[float, list[float]],
    trades: dict[float, list[float]],
    *,
    k_strategies: int,
    bench: list[float | None] | None = None,
) -> dict[str, Any]:
    """以 ±20% 擾動三格（1D 網格）做 1Q 滾動重選參數樣本外效率。

    每期淨報酬已扣完整進出成本（等權每季全部換股），換參數不多出換手，故 seam_cost_included=True。
    多重比較次數沿用本實驗室同時比較的策略組數。
    bench 有值時改檢驗「對同期含息 0050 的扣費淨超額」；該期 0050 報酬缺漏則整期剔除（各格同步剔除，維持對齊）。
    """
    grid = [list(cells[sc]) for sc in WF_PARAM_SCALES]
    tgrid = [list(trades[sc]) for sc in WF_PARAM_SCALES]
    basis = "absolute_net"
    dropped = 0
    if bench is not None:
        keep = [i for i, b in enumerate(bench) if b is not None]
        dropped = len(bench) - len(keep)
        grid = [[row[i] - float(bench[i]) for i in keep] for row in grid]  # type: ignore[arg-type]
        tgrid = [[row[i] for i in keep] for row in tgrid]
        basis = "excess_vs_0050_net"
    if not grid[0]:
        return {"status": "insufficient_folds", "passed": False, "n_folds": 0, "basis": basis, "summary": "1Q 持有期沒有任何有效期數。"}
    res = walk_forward_efficiency(
        n_trials=max(1, int(k_strategies)),
        train_periods=WF_TRAIN_QUARTERS,
        test_periods=WF_TEST_QUARTERS,
        param_net_returns_pct=grid,
        param_trade_counts=tgrid,
        seam_cost_included=True,
        col_values=list(WF_PARAM_SCALES),
        row_name="unused",
        col_name="param_scale",
        annualize_per_year=4.0,
        min_folds=WF_MIN_FOLDS,
    )
    res["basis"] = basis
    if dropped:
        res["warnings"].append(f"{dropped} 期缺同期 0050 報酬，已從對 0050 超額序列剔除。")
    return res


def _walk_forward_feasibility(strat_table: list[dict[str, Any]]) -> dict[str, Any]:
    """Blave 深拆報告決策鏈 5 改判條件：核心策略的有效滾動折數若全部少於 3，季頻不提供滾動驗證。"""
    core = [s for s in strat_table if s.get("group") == "core" and s.get("walk_forward_vs_0050")]
    folds = {s["id"]: int(s["walk_forward_vs_0050"].get("n_folds") or 0) for s in core}
    if not folds:
        return {"core_folds": {}, "falsifier_triggered": None, "summary": "沒有核心策略的滾動驗證結果。"}
    triggered = all(v < WF_MIN_FOLDS for v in folds.values())
    if triggered:
        summary = (
            f"核心策略有效滾動折數全部少於 {WF_MIN_FOLDS}（{min(folds.values())}～{max(folds.values())} 折），"
            "依決策鏈 5 改判條件，季頻不採用滾動驗證，維持既有前後期切分檢查。"
        )
    else:
        summary = (
            f"核心策略有效滾動折數 {min(folds.values())}～{max(folds.values())} 折（訓練 {WF_TRAIN_QUARTERS} 季、"
            f"測試 {WF_TEST_QUARTERS} 季），未觸發決策鏈 5 改判條件，季頻可提供滾動驗證。"
        )
    return {"core_folds": folds, "falsifier_triggered": triggered, "summary": summary}


def _build_ablation_takeaways(by_id: dict[str, dict[str, Any]]) -> list[str]:
    """依真實實證結果自動產出純客觀消融對照結論（零硬編、零禁語）。"""
    out: list[str] = []
    s1 = by_id.get("S1_naive_high_roe") or {}
    s2 = by_id.get("S2_pure_roic_moat") or {}
    s6 = by_id.get("S6_trap_cohort") or {}
    b0 = by_id.get("B0_market_eq") or {}

    if s1.get("total_picks") and s2.get("total_picks"):
        bl1, bl2 = s1.get("blowup_rate_pct"), s2.get("blowup_rate_pct")
        al1, al2 = s1.get("alpha_portfolio_pp"), s2.get("alpha_portfolio_pp")
        if bl1 is not None and bl2 is not None and al1 is not None and al2 is not None:
            d_bl = round(bl2 - bl1, 1)
            d_al = round(al2 - al1, 2)
            out.append(
                f"排雷消融（S2 排雷護城河 vs S1 未排雷高 ROE）：加入本業純度 >= 80% 與排除循環低 PE 後，"
                f"踩雷率由 {bl1}% 變為 {bl2}%（變化 {d_bl:+.1f} 個百分點），"
                f"組合超額 Alpha 由 {al1:+.2f} 點變為 {al2:+.2f} 點（差距 {d_al:+.2f} 點）。"
            )
    if s6.get("total_picks") and s2.get("total_picks"):
        bl6, bl2 = s6.get("blowup_rate_pct"), s2.get("blowup_rate_pct")
        m6, m2 = s6.get("median_return_pct"), s2.get("median_return_pct")
        if bl6 is not None and bl2 is not None and m6 is not None and m2 is not None:
            out.append(
                f"反面警戒組實測（S6 業外灌水／循環低 PE 警戒，共 {s6['total_picks']} 筆樣本）："
                f"中位數報酬 {m6:+.2f}%、踩雷率 {bl6}%；對照乾淨排雷組 S2 中位數 {m2:+.2f}%、踩雷率 {bl2}%。"
            )
    if b0.get("total_picks"):
        core = [
            by_id[k] for k in ("S2_pure_roic_moat", "S3_three_margins_up", "S4_opex_flywheel", "S5_fscore_quality")
            if (by_id.get(k) or {}).get("alpha_portfolio_pp") is not None
        ]
        if core:
            best = max(core, key=lambda x: x["alpha_portfolio_pp"])
            out.append(
                f"四大核心基本面策略中，跨期組合超額報酬居前者為「{best['short']}」"
                f"（平均組合報酬 {best['portfolio_mean_pct']:+.2f}%、超額基準 {best['alpha_portfolio_pp']:+.2f} 點、踩雷率 {best['blowup_rate_pct']}%）。"
            )
    return out


# ── 四、Markdown 報告格式化（嚴格零 LaTeX、零禁語） ─────────────────────────

def format_factor_lab_markdown(res: dict[str, Any], horizon: str = "all") -> str:
    if not res.get("ready"):
        return f"# UAnalyze 5.0 因子與策略歷史勝率實驗室\n\n> {res.get('error', '尚無資料')}\n\n※ {res.get('disclaimer', DISCLAIMER)}"

    na = lambda x, suf="", sign=False: "—" if x is None else (f"{x:+.2f}{suf}" if sign else f"{x}{suf}")
    cov = res["coverage"]
    meth = res["methodology"]
    qs = cov["fin_market_quarters"]
    q_span = f"{qs[0]}～{qs[-1]}（共 {len(qs)} 季）" if qs else "—"

    surv = res.get("survivorship_audit") or {}
    L = [
        "# UAnalyze 5.0 Point-in-Time 全市場基本面因子與策略勝率實驗室",
        "",
        *([f"> **【{surv['warning'].split('：', 1)[0]}】**{surv['warning'].split('：', 1)[-1]}", ""] if surv.get("survivor_only") else []),
        f"> **財報資料覆蓋**：{q_span} ｜ 有效進場訊號季 **{len(cov['signal_quarters_ready'])} 期** ｜ 除權息／減資還原涵蓋年份：{', '.join(cov['adj_years_covered'][-5:])}",
        f"> **防前視隔離**：{meth['point_in_time']}",
        f"> **還原口徑與樣本母體**：{meth['return_basis']} {meth['universe_filter']}",
        f"> **成交假設**：{meth.get('execution_assumption', '—')}",
        "",
    ]
    to = (res.get("turnover") or {}).get("by_strategy") or {}
    if to:
        L += [
            f"## 每季再平衡換手率（{meth.get('turnover_definition', '')}）",
            "",
            "| 策略實驗組 | 計入再平衡次數 | 每次單邊 | 每次雙邊 | 年化單邊 | 年化雙邊 |",
            "| :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
        for sid in STRATEGY_ORDER:
            t = to.get(sid) or {}
            L.append(
                f"| {STRATEGY_META[sid]['short']} | {t.get('rebalances_counted', 0)} | {na(t.get('avg_one_way_pct_per_rebalance'), '%')} | "
                f"{na(t.get('avg_two_way_pct_per_rebalance'), '%')} | {na(t.get('annual_one_way_pct'), '%')} | {na(t.get('annual_two_way_pct'), '%')} |"
            )
        L.append("")

    h_keys = list(res["horizons"].keys()) if horizon == "all" else [horizon.upper()]
    for hk in h_keys:
        h = res["horizons"].get(hk)
        if not h:
            continue
        L.append(f"## 持有期：{h['label']}（總檢驗期數：{h['periods_available']} 期）")
        if h["periods_available"] == 0:
            L += ["- 目前庫內歷史季數尚不足以形成完整此持有期樣本。", ""]
            continue

        pairs_txt = "、".join(f"{p['signal_quarter']}({p['entry_date']}→{p['exit_date']})" for p in h["date_pairs"])
        L.append(f"- **實測區間對照**：{pairs_txt}")
        for al in h.get("negative_expectancy_alerts") or []:
            L.append(f"> **{al['title']}**：{al['detail']}")
        mt_info = h.get("multiple_testing") or {}
        if mt_info.get("note"):
            L.append(f"- **多重比較防自欺提醒**：{mt_info['note']}")
        for note in h.get("ablation") or []:
            L.append(f"- **消融觀察**：{note}")
        L += [
            "",
            "| 策略實驗組 | 有效期數 | 期均檔數 | 總樣本(缺出場%) | 毛均報酬 | 扣費淨報酬 | 2×壓力淨報酬 | 同期0050(非重疊) | 對0050淨超額 | 三關穩健度 | 絕對報酬(對0%) p值 | 對0050超額 p值 | 歸零下界(-100%) | 踩雷率(<=-20%) |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: | :---: | ---: | ---: |",
        ]
        for s in h["strategies"]:
            miss_s = f"{s['total_picks']}({s['missing_exit_count']}/{s['missing_exit_pct']}%)"
            rg = s.get("robustness_gates") or {}
            sg_n = ((s.get("stat_guard") or {}).get("net")) or {}
            sg_ex = ((s.get("stat_guard") or {}).get("excess_vs_0050")) or {}
            p_abs = (
                f"{sg_n.get('p_t_one_sided'):.3f}/{sg_n.get('p_boot_one_sided'):.3f}"
                if sg_n.get("p_t_one_sided") is not None and sg_n.get("p_boot_one_sided") is not None
                else "期數不足"
            )
            p_ex = (
                f"{sg_ex.get('p_t_one_sided'):.3f}/{sg_ex.get('p_boot_one_sided'):.3f}"
                if sg_ex.get("p_t_one_sided") is not None and sg_ex.get("p_boot_one_sided") is not None
                else "—"
            )
            L.append(
                f"| **{s['name']}** | {s['periods_tested']} | {s['avg_picks_per_period']} | {miss_s} | "
                f"{na(s['portfolio_mean_pct'], '%', True)} | {na(s.get('net_portfolio_mean_pct'), '%', True)} | "
                f"{na(s.get('stress2x_net_mean_pct'), '%', True)} | {na(s.get('non_overlap_0050_mean_pct'), '%', True)} | "
                f"{na(s.get('non_overlap_alpha_vs_0050_net_pp'), ' 點', True)} | {rg.get('badge', '—')} | "
                f"{p_abs} | {p_ex} | {na(s['worst_case_mean_minus100_pct'], '%', True)} | {na(s['blowup_rate_pct'], '%')} |"
            )
        L.append("")

        wf_sum = h.get("walk_forward_summary")
        if wf_sum:
            L += [
                f"### 滾動重選參數樣本外效率（{hk}，±20% 三格，訓練 {WF_TRAIN_QUARTERS} 季／測試 {WF_TEST_QUARTERS} 季）",
                f"- {wf_sum.get('summary')}",
                "",
                "- 主要判讀看「對 0050 扣費淨超額」；「絕對淨報酬」只回答扣費後是否大於 0，不代表贏過大盤。",
                "",
                "| 策略實驗組 | 口徑 | 判定 | 折數 | 樣本內 Sharpe | 樣本外 Sharpe | 效率 | 樣本外成交檔數 | 說明 |",
                "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |",
            ]
            wf_rows = [
                (s, basis_label, s.get(key))
                for s in h["strategies"]
                for key, basis_label in (("walk_forward_vs_0050", "對0050淨超額"), ("walk_forward", "絕對淨報酬"))
            ]
            for s, basis_label, wf in wf_rows:
                if not wf:
                    continue
                eff = wf.get("efficiency")
                eff_txt = na(eff) if eff is not None else (
                    f"不可靠 {wf['efficiency_raw_unreliable']}" if wf.get("efficiency_raw_unreliable") is not None else "—"
                )
                L.append(
                    f"| {s['short']} | {basis_label} | {wf.get('status')} | {wf.get('n_folds', 0)} | {na(wf.get('is_sharpe_mean'))} | "
                    f"{na(wf.get('oos_sharpe'))} | {eff_txt} | {na(wf.get('oos_trades'))} | {wf.get('summary', '')} |"
                )
            L.append("")

        # 附上 S2 排雷護城河逐季 Out-of-Sample 明細，讓研究員直觀檢查多空年景表現
        s2 = next((x for x in h["strategies"] if x["id"] == "S2_pure_roic_moat"), None)
        if s2 and s2.get("periods"):
            L += [
                f"### 排雷護城河（S2）逐期 Out-of-Sample 明細（{hk}）",
                "| 進場季 | 進場日 | 出場日 | 有效檔數 | 策略組合報酬 | 全市場等權 | 超額Alpha | 踩雷率 |",
                "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
            ]
            for pr in s2["periods"]:
                L.append(
                    f"| {pr['signal_quarter']} | {pr['entry_date']} | {pr['exit_date']} | {pr['valid_picks']} | "
                    f"{na(pr['portfolio_mean_pct'], '%', True)} | {na(pr['benchmark_mean_pct'], '%', True)} | "
                    f"{na(pr['alpha_portfolio_pp'], ' 點', True)} | {na(pr['blowup_rate_pct'], '%')} |"
                )
            L.append("")

    L += [
        "### 方法論與研究限制揭露",
        *[f"- {lim}" for lim in meth["limitations"]],
        f"- ※ {res.get('disclaimer', DISCLAIMER)}",
    ]
    return "\n".join(L)


# ── 五、CLI 入口 ─────────────────────────────────────────────────────────────

def main(argv=None):
    ap = argparse.ArgumentParser(description="UAnalyze 5.0 Point-in-Time 全市場基本面因子與策略勝率實驗室")
    ap.add_argument("--sync", action="store_true", help="補齊多季全市場財報、公告日後首交易日收盤與除權息還原表（永久快取）")
    ap.add_argument("--quarters", type=int, default=16, help="同步最近幾季全市場財報（預設 16，可含多期 1 年持有實證）")
    ap.add_argument("--run", action="store_true", help="執行本機 Point-in-Time 全策略回測與參數消融")
    ap.add_argument("--horizon", choices=["all", "1Q", "2Q", "4Q"], default="all", help="輸出持有期（all / 1Q / 2Q / 4Q）")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown", help="輸出格式")
    a = ap.parse_args(argv)

    store = Store()
    if a.sync:
        sync_factor_lab_data(store, quarters=a.quarters)
    if a.run or not a.sync:
        res = run_factor_lab(store)
        if a.format == "json":
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(format_factor_lab_markdown(res, horizon=a.horizon))


if __name__ == "__main__":
    sys.exit(main())
