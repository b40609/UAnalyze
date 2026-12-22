"""UAnalyze 5.6 價格序列資料完整性防呆（對應 2026-11-24 紅隊稽核 V1／V8）。

紅隊在 `private/research/quant_20261124/RED_TEAM_AUDIT.md` 抓到兩類「壞序列被靜默採用」：
- V1：外部來源的槓桿 ETF（00631L）在 2014-10～2015-08 是錯的序列，日報酬與 0050 的相關係數只有 -0.06，
  接回真序列那天出現假的 -33.6% 跳空，回測績效因此被灌水。
- V8：個股某季資料整段壞掉（ADV20 = 0、季報酬與官方差 +70pp）。

本模組提供 100% 確定性、零網路的檢查函式，讓回測與體制燈號在採用序列前先過濾：
1. `scan_price_series`：單一序列的漲跌停幅度外跳空（未被還原係數解釋）、非正價格、長段平盤停滯、ADV20 為 0 的槽位。
2. `leveraged_pair_check`：槓桿 ETF 對原型 ETF 的「槓桿倍數 × 原型日報酬」殘差、相關係數與殘差標準差。
3. `cross_source_conflicts`：同一代號同一日、不同來源收盤價互相矛盾的槽位。

每個檢查都回傳 `status`：`pass`（可採用）、`warn`（可採用但要揭露）、`block`（不可靜默採用）。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.data_integrity                  # 掃描本機 prices 表全部代號
  python -X utf8 -m holdings.data_integrity --pair 0050 00631L --leverage 2
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import statistics
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .portfolio import PRIVATE
from .source_tier import TIER_PUBLIC, TIER_UA_DATA, tag_record

FRESHNESS_STATE = PRIVATE / "data" / "freshness_state.json"

# 每日盤後應持續推進的核心資料表（依最後交易日比對）
DAILY_FRESHNESS_TABLES: tuple[str, ...] = (
    "market_quotes",
    "taiex",
    "tpex_index",
    "insti",
    "margin",
    "sbl",
    "per",
    "market_stats",
)

# 美股 SEC 財報最新申報日超過這個天數沒動就警示（季報節奏約 90 天，留緩衝）
SEC_FILED_MAX_AGE_DAYS = 100

# 優分析個股共識（private/ua_data/YYYY-MM-DD.json）落後超過這個交易日數就告警（F-03）。
# 獨立排程在週二到週六 02:30 跑，正常情況最多落後 1 個交易日；只告警、不擋朋友頁發佈。
UA_MAX_LAG_TRADING_DAYS = 2
UA_DATA_DIR = PRIVATE / "ua_data"

# 台股漲跌幅限制：2015-06-01 起 10%，之前 7%
LIMIT_CHANGE_DATE = "2015-06-01"
LIMIT_PCT_POST = 10.0
LIMIT_PCT_PRE = 7.0

STATUS_ORDER = {"pass": 0, "warn": 1, "block": 2}


def daily_limit_pct(date_iso: str) -> float:
    """回傳該交易日一般股票與一倍 ETF 的漲跌幅限制（%）。"""
    return LIMIT_PCT_POST if date_iso >= LIMIT_CHANGE_DATE else LIMIT_PCT_PRE


def _worst(*statuses: str) -> str:
    return max(statuses, key=lambda s: STATUS_ORDER.get(s, 0)) if statuses else "pass"


def _is_finite_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def adjusted_daily_returns(
    rows: list[dict[str, Any]],
    ev_factor: dict[str, float] | None = None,
) -> list[tuple[str, float | None]]:
    """以 crash_adj 同口徑的還原係數（事件日 factor = 前收 ÷ 參考價）計算日報酬（小數）。

    rows 需依日期升冪排序且含 `date`、`close`。回傳 [(date, ret)]，第一筆與價格無效者為 None。
    若事件日當日因停牌或零成交未出現於價格列中，會自動將區間 `(prev_d, d]` 內之所有還原係數連乘，
    避免恢復成交次日誤報未還原跳空（例如 3085 於 2026-10-12 減資恢復首日零成交、10-13 才成交）。
    """
    ev_items = sorted(
        (k, float(v))
        for k, v in (ev_factor or {}).items()
        if _is_finite_num(v) and float(v) > 0.0
    )
    out: list[tuple[str, float | None]] = []
    prev_c: float | None = None
    prev_d: str | None = None
    for r in rows:
        d = r["date"]
        c = r.get("close")
        c_ok = _is_finite_num(c) and c > 0
        if not c_ok or prev_c is None or prev_c <= 0 or prev_d is None:
            out.append((d, None))
        else:
            f = 1.0
            for ed, fv in ev_items:
                if prev_d < ed <= d:
                    f *= fv
            ret_v = c * f / prev_c - 1.0
            out.append((d, ret_v if math.isfinite(ret_v) else None))
        if c_ok:
            prev_c = c
            prev_d = d
    return out


def scan_price_series(
    rows: list[dict[str, Any]],
    *,
    code: str = "",
    ev_factor: dict[str, float] | None = None,
    limit_multiplier: float = 1.0,
    tolerance_pp: float = 0.6,
    stale_run_days: int = 5,
    adv_window: int = 20,
    limit_free: bool = False,
) -> dict[str, Any]:
    """單一日頻序列完整性掃描。

    - limit_breach（block）：還原後日報酬絕對值超過「漲跌幅限制 × limit_multiplier + tolerance_pp」，
      代表未還原的分割／減資、錯誤報價或錯接的序列。槓桿 ETF 傳 limit_multiplier = 槓桿倍數。
    - nonpositive_price（block）：收盤 <= 0。
    - stale_flat_run（warn）：連續 >= stale_run_days 日收盤完全不變且無成交量（停牌或來源補值）。
    - adv20_zero（warn）：有成交量欄位時，近 adv_window 日平均成交量為 0 的槽位（紅隊 V8 的 4551 案例）。
    - limit_free=True：無漲跌幅限制的序列（例如興櫃股）不做漲跌停幅度檢查。
    """
    rows = sorted(rows, key=lambda r: r["date"])
    issues: list[dict[str, Any]] = []
    status = "pass"

    for r in rows:
        c = r.get("close")
        if c is not None and (not _is_finite_num(c) or c <= 0):
            issues.append({"type": "nonpositive_price", "date": r["date"], "detail": f"收盤 {c}"})
            status = _worst(status, "block")

    for d, ret in adjusted_daily_returns(rows, ev_factor):
        if ret is None or limit_free:
            continue
        lim = daily_limit_pct(d) * limit_multiplier + tolerance_pp
        if not math.isfinite(ret) or abs(ret) * 100.0 > lim:
            issues.append({
                "type": "limit_breach",
                "date": d,
                "detail": f"還原後日報酬 {ret * 100.0:+.2f}%，超過漲跌幅限制 {lim:.1f}%（疑似未還原分割／減資或錯接序列）",
            })
            status = _worst(status, "block")

    # 長段平盤停滯（收盤不變且成交量為 0 或缺）
    run_start = 0
    for i in range(1, len(rows) + 1):
        same = (
            i < len(rows)
            and rows[i].get("close") is not None
            and rows[i].get("close") == rows[i - 1].get("close")
            and not (rows[i].get("volume") or 0)
        )
        if not same:
            run_len = i - run_start
            if run_len >= stale_run_days:
                issues.append({
                    "type": "stale_flat_run",
                    "date": rows[run_start]["date"],
                    "detail": f"{rows[run_start]['date']}～{rows[i - 1]['date']} 連續 {run_len} 日收盤不變且無成交量",
                })
                status = _worst(status, "warn")
            run_start = i

    has_vol = any("volume" in r and r["volume"] is not None for r in rows)
    adv_zero_dates: list[str] = []
    if has_vol and len(rows) >= adv_window:
        vols = [float(r.get("volume") or 0.0) for r in rows]
        for i in range(adv_window - 1, len(rows)):
            if sum(vols[i - adv_window + 1 : i + 1]) <= 0:
                adv_zero_dates.append(rows[i]["date"])
        if adv_zero_dates:
            issues.append({
                "type": "adv20_zero",
                "date": adv_zero_dates[0],
                "detail": f"{len(adv_zero_dates)} 個交易日的近 {adv_window} 日平均成交量為 0（{adv_zero_dates[0]}～{adv_zero_dates[-1]}），該段價格不可視為可成交",
            })
            status = _worst(status, "warn")

    return {
        "code": code,
        "rows": len(rows),
        "limit_free": limit_free,
        "status": status,
        "issues": issues,
        "suspect_dates": sorted({x["date"] for x in issues if x["type"] in ("limit_breach", "nonpositive_price")}),
        "adv20_zero_dates": adv_zero_dates,
    }


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / math.sqrt(sxx * syy)


def leveraged_pair_check(
    base_rows: list[dict[str, Any]],
    lev_rows: list[dict[str, Any]],
    *,
    leverage: float = 2.0,
    base_code: str = "0050",
    lev_code: str = "00631L",
    base_ev_factor: dict[str, float] | None = None,
    lev_ev_factor: dict[str, float] | None = None,
    resid_daily_pp: float = 3.0,
    max_resid_std_pp: float = 1.0,
    min_corr: float = 0.90,
    min_overlap: int = 20,
) -> dict[str, Any]:
    """槓桿 ETF 對原型 ETF 的日報酬一致性檢查（紅隊 V1）。

    殘差 = 槓桿 ETF 還原日報酬 - leverage × 原型還原日報酬（單位：百分點）。
    - block：重疊日數足夠且（相關係數 < min_corr 或殘差標準差 > max_resid_std_pp）。
    - warn：個別日殘差絕對值 > resid_daily_pp（常見於一價鎖漲跌停、停牌補值），或重疊樣本不足。
    """
    rb = {d: r for d, r in adjusted_daily_returns(sorted(base_rows, key=lambda x: x["date"]), base_ev_factor) if r is not None}
    rl = {d: r for d, r in adjusted_daily_returns(sorted(lev_rows, key=lambda x: x["date"]), lev_ev_factor) if r is not None}
    common = sorted(set(rb) & set(rl))
    xs = [rb[d] for d in common]
    ys = [rl[d] for d in common]
    resid = [(d, (rl[d] - leverage * rb[d]) * 100.0) for d in common]
    flagged = [{"date": d, "resid_pp": round(v, 2)} for d, v in resid if abs(v) > resid_daily_pp]
    corr = _pearson(xs, ys)
    resid_vals = [v for _, v in resid if math.isfinite(v)]
    resid_std = statistics.pstdev(resid_vals) if len(resid_vals) >= 2 else None

    reasons: list[str] = []
    if len(common) < min_overlap:
        status = "warn"
        reasons.append(f"重疊交易日只有 {len(common)} 日（< {min_overlap}），無法判定序列一致性")
    else:
        status = "pass"
        if corr is None or corr < min_corr:
            status = "block"
            reasons.append(f"{lev_code} 與 {base_code} 日報酬相關係數 {('無法計算' if corr is None else f'{corr:.3f}')}（< {min_corr}），疑似錯接或錯誤序列")
        if resid_std is not None and resid_std > max_resid_std_pp:
            status = "block"
            reasons.append(f"殘差標準差 {resid_std:.2f} 個百分點（> {max_resid_std_pp}），{lev_code} 不像 {base_code} 的 {leverage:g} 倍日報酬")
        if status == "pass" and flagged:
            status = "warn"
            reasons.append(f"{len(flagged)} 個交易日殘差超過 ±{resid_daily_pp} 個百分點（常見於一價鎖漲跌停或停牌補值，需人工確認）")

    return {
        "base_code": base_code,
        "lev_code": lev_code,
        "leverage": leverage,
        "overlap_days": len(common),
        "corr": None if corr is None else round(corr, 4),
        "resid_std_pp": None if resid_std is None else round(resid_std, 3),
        "flagged_days": flagged,
        "status": status,
        "reasons": reasons,
    }


def cross_source_conflicts(
    sources: Iterable[tuple[str, Iterable[dict[str, Any]]]],
    *,
    tol_pct: float = 1.5,
) -> list[dict[str, Any]]:
    """同一 (代號, 日期) 在不同來源的收盤價相差超過 tol_pct% 的槽位（紅隊 V8：外部價與官方價不一致）。

    sources：[(來源名稱, rows)]，rows 含 code、date、close。
    """
    seen: dict[tuple[str, str], tuple[str, float]] = {}
    out: list[dict[str, Any]] = []
    for name, rows in sources:
        for r in rows:
            c = r.get("close")
            if c is None or not _is_finite_num(c) or c <= 0:
                continue
            key = (r["code"], r["date"])
            if key in seen:
                src0, c0 = seen[key]
                diff = abs(c / c0 - 1.0) * 100.0
                if diff > tol_pct:
                    out.append({
                        "code": key[0], "date": key[1],
                        "sources": [src0, name], "closes": [c0, float(c)],
                        "diff_pct": round(diff, 2),
                    })
            else:
                seen[key] = (name, float(c))
    return out


def load_ev_factors(store: Any, code: str) -> dict[str, float]:
    """讀取 crash_adj 的官方還原係數（date → factor）。

    同一天可能同時有除權息與分割（kind 不同、主鍵不同），係數要相乘，不能互相覆蓋。
    """
    out: dict[str, float] = {}
    for r in store.db.execute("SELECT date, factor FROM crash_adj WHERE code=?", (code,)):
        if r["factor"] is not None:
            out[r["date"]] = out.get(r["date"], 1.0) * float(r["factor"])
    return out


def scan_store_prices(store: Any, codes: list[str] | None = None) -> dict[str, Any]:
    """掃描本機 prices 表（每日 OHLCV）全部或指定代號。"""
    if codes is None:
        codes = [r[0] for r in store.db.execute("SELECT DISTINCT code FROM prices ORDER BY code")]
    reports = []
    for c in codes:
        rows = [dict(r) for r in store.db.execute(
            "SELECT date, close, volume, src FROM prices WHERE code=? ORDER BY date", (c,)
        )]
        if not rows:
            continue
        # 興櫃（tpex_esb）無漲跌幅限制，不做漲跌停幅度檢查
        limit_free = any("esb" in (r.get("src") or "") for r in rows)
        rep = scan_price_series(rows, code=c, ev_factor=load_ev_factors(store, c), limit_free=limit_free)
        reports.append(rep)
    overall = _worst(*[r["status"] for r in reports]) if reports else "pass"
    return {
        "status": overall,
        "codes_scanned": len(reports),
        "blocked": [r["code"] for r in reports if r["status"] == "block"],
        "warned": [r["code"] for r in reports if r["status"] == "warn"],
        "reports": reports,
    }


def check_table_freshness(
    store: Any,
    *,
    daily_tables: Iterable[str] = DAILY_FRESHNESS_TABLES,
    max_lag_trading_days: int = 1,
    strict: bool = False,
    ua_dir: Path | None = None,
    include_prices: bool = True,
) -> dict[str, Any]:
    """日更表新鮮度守衛（零網路、純查 SQLite）：比對各日更表最新日期與本機最近交易日，防靜默斷檔。

    - `prices`（個股日 K）僅在 `include_prices=True` 且有資料時檢核（F-02）；公開分享模式傳 `include_prices=False` 絕不掃描 `prices`。
    - 給了 `ua_dir` 就多看優分析個股共識最新檔的日期（F-03）：落後超過 `UA_MAX_LAG_TRADING_DAYS`
      列進 `alert_tables`（盤後推播會提醒），不列進 `blocked_tables`、不擋發佈。

    - 容忍設計：平日 18:30 排程時融資融券／借券可能尚未公布（20:00 後公布），預設 `max_lag_trading_days=1`
      代表落後 1 個交易日為 `warn`，連續落後 >= 2 個交易日直接升級 `block`（`strict=True` 時落後 >= 1 日即 `block`）。
    - 額外檢核 `market_stats` 之 `sii_margin_amt` 非空最新日，避免大盤成交更新了但大盤融資餘額靜默斷檔。
    """
    ref_tables = ("prices", "market_quotes", "taiex") if include_prices else ("market_quotes", "taiex")
    ref_candidates: list[str] = []
    for rt in ref_tables:
        try:
            d = store.latest_date(rt)
            if d:
                ref_candidates.append(str(d))
        except Exception:
            continue
    if not ref_candidates:
        return {
            "status": "warn",
            "ref_date": None,
            "tables": [],
            "blocked_tables": [],
            "warned_tables": [],
            "checked_at": dt.datetime.now().isoformat(timespec="seconds"),
            "note": "本機尚無任何基準日 K 資料，無法計算新鮮度落後",
        }
    ref_date = max(ref_candidates)

    # 建置本機交易日曆（降冪）以精準計算落後幾個交易日（不受週末／連假干擾）
    cal_tables = ("taiex", "prices", "market_quotes") if include_prices else ("taiex", "market_quotes")
    cal_dates: set[str] = set()
    for cal_tbl in cal_tables:
        try:
            for (d,) in store.db.execute(f"SELECT DISTINCT date FROM {cal_tbl} WHERE date <= ? ORDER BY date DESC LIMIT 40", (ref_date,)):
                if d:
                    cal_dates.add(str(d))
        except Exception:
            continue
    cal_desc = sorted(cal_dates, reverse=True)

    def _lag_tdays(tbl_date: str | None) -> int | None:
        if not tbl_date:
            return None
        if tbl_date >= ref_date:
            return 0
        # 計算在 cal_desc 中嚴格大於 tbl_date 的交易日數
        return sum(1 for d in cal_desc if d > tbl_date)

    eff_max_lag = 0 if strict else max(0, int(max_lag_trading_days))
    entries: list[dict[str, Any]] = []
    blocked: list[str] = []
    warned: list[str] = []

    def _eval_one(name: str, latest: str | None, note: str = "") -> None:
        lag = _lag_tdays(latest)
        if latest is None:
            st = "warn"
            detail = "表為空（尚未初始化）"
        elif lag == 0:
            st = "pass"
            detail = f"已同步至 {latest}"
        elif lag is not None and lag > eff_max_lag:
            st = "block"
            detail = f"停在 {latest}，已落後基準日 {ref_date} 達 {lag} 個交易日（超過容許 {eff_max_lag} 日）"
        else:
            st = "warn"
            detail = f"停在 {latest}，落後基準日 {ref_date} {lag} 個交易日（待晚間公布補齊）"
        if note:
            detail = f"{detail}；{note}"
        entries.append({"table": name, "latest_date": latest, "lag_trading_days": lag, "status": st, "detail": detail})
        if st == "block":
            blocked.append(name)
        elif st == "warn":
            warned.append(name)

    for tbl in daily_tables:
        try:
            latest = store.latest_date(tbl)
        except Exception:
            latest = None
        _eval_one(tbl, latest)

    # 個股日 K（持股用）：僅在 include_prices=True 且有資料時檢核。公開分享模式不碰 prices 表。
    if include_prices and "prices" not in tuple(daily_tables):
        try:
            px_latest = store.latest_date("prices")
        except Exception:
            px_latest = None
        if px_latest:
            _eval_one("prices", str(px_latest), "個股日 K（總表與朋友頁的現價來源）")

    # 額外細部檢核：market_stats 裡的上市融資金額（sii_margin_amt）與上櫃融資金額（otc_margin_amt）
    try:
        r_ms = store.db.execute("SELECT MAX(date) FROM market_stats WHERE sii_margin_amt IS NOT NULL").fetchone()
        ms_margin_latest = r_ms[0] if r_ms else None
        if ms_margin_latest is not None:
            _eval_one("market_stats.sii_margin_amt", ms_margin_latest, "大盤上市融資餘額非空最新日")
    except Exception:
        pass

    # 慢更表：美股 SEC 財報不是日更，只看最新申報日有沒有超過一季還沒動（只警示、不擋發佈）
    sec_latest = None
    try:
        r_sec = store.db.execute("SELECT MAX(filed) FROM us_sec_facts").fetchone()
        sec_latest = r_sec[0] if r_sec else None
    except Exception:
        sec_latest = None
    if sec_latest:
        try:
            age = (dt.date.fromisoformat(ref_date) - dt.date.fromisoformat(str(sec_latest)[:10])).days
        except ValueError:
            age = None
        stale = age is not None and age > SEC_FILED_MAX_AGE_DAYS
        entries.append({
            "table": "us_sec_facts.filed", "latest_date": str(sec_latest)[:10], "lag_trading_days": None,
            "status": "warn" if stale else "pass",
            "detail": (f"最新申報日 {str(sec_latest)[:10]}，距基準日 {age} 天"
                       + (f"（超過 {SEC_FILED_MAX_AGE_DAYS} 天沒有新申報，請查 SEC 同步是否被擋）" if stale else "")),
        })
        if stale:
            warned.append("us_sec_facts.filed")

    # 最小版新鮮度表：固定列出四張關鍵表的最新日期，每晚寫進 log 與狀態檔（A-04＋B-S3）
    key_dates: dict[str, str | None] = {}
    kd_tables = ("prices", "margin", "sbl") if include_prices else ("margin", "sbl")
    for tbl in kd_tables:
        try:
            key_dates[tbl] = store.latest_date(tbl)
        except Exception:  # noqa: BLE001 — 表不存在或傳進來的是測試替身，都當沒資料
            key_dates[tbl] = None
    key_dates["us_sec_facts.filed"] = str(sec_latest)[:10] if sec_latest else None

    # 優分析個股共識：不是資料庫的表，看 ua_dir 裡最新一份 YYYY-MM-DD.json 的日期（只告警、不擋發佈）
    alert_tables: list[str] = []
    if ua_dir is not None:
        ua_dates: list[str] = []
        try:
            for f in Path(ua_dir).glob("*.json"):
                try:
                    ua_dates.append(dt.date.fromisoformat(f.stem).isoformat())
                except ValueError:
                    continue
        except OSError:
            ua_dates = []
        if ua_dates:
            ua_latest = max(ua_dates)
            ua_lag = _lag_tdays(ua_latest) or 0
            ua_stale = ua_lag > UA_MAX_LAG_TRADING_DAYS
            entries.append({
                "table": "ua_data", "latest_date": ua_latest, "lag_trading_days": ua_lag,
                "status": "warn" if ua_stale else "pass",
                "detail": (f"優分析個股共識停在 {ua_latest}，已落後基準日 {ref_date} {ua_lag} 個交易日"
                           f"（超過 {UA_MAX_LAG_TRADING_DAYS} 日；請查「UAnalyze 優分析低頻同步」排程與 private/data/ua_sync.log）"
                           if ua_stale else f"優分析個股共識最新 {ua_latest}"),
            })
            key_dates["ua_data"] = ua_latest
            if ua_stale:
                warned.append("ua_data")
                alert_tables.append("ua_data")

    overall = _worst(*[e["status"] for e in entries]) if entries else "pass"
    return {
        "status": overall,
        "ref_date": ref_date,
        "key_dates": key_dates,
        "max_lag_trading_days": eff_max_lag,
        "tables": entries,
        "blocked_tables": blocked,
        "warned_tables": warned,
        "alert_tables": alert_tables,
        "checked_at": dt.datetime.now().isoformat(timespec="seconds"),
    }


# 核心公開表健康度監控規格：(表名, 顯示名稱, 日期欄, 代號欄, 關鍵非空檢核欄, 最低建議期數)
_HEALTH_TABLE_SPECS: tuple[tuple[str, str, str, str | None, str | None, int], ...] = (
    ("market_quotes", "全市場日收盤", "date", "code", "close", 20),
    ("revenue", "全市場月營收", "date", "code", "revenue", 36),
    ("fin_market", "全市場季財報彙總", "date", "code", "revenue_q", 12),
    ("factor_prices", "PIT 公告日股價", "date", "code", "close", 12),
    ("crash_adj", "官方除權息減資係數", "date", "code", "factor", 10),
    ("fin_filing_dates", "MOPS 實際財報公告日", "date", "code", "filed_date", 1),
    ("us_sec_facts", "美股 SEC 季報", "end_date", "ticker", "rev_q", 4),
    ("us_sec_segments", "美股部門級營收", "end_date", "ticker", "rev_q", 1),
    ("insider_pledge", "董監持股質押", "ym", "code", "avg_pledge_pct", 1),
    ("corporate_events", "法說與公司行事曆", "event_date", "code", "title", 1),
    ("taiex", "加權指數日 K", "date", None, "close", 200),
    ("market_stats", "大盤融資與總經指標", "date", None, "sii_margin_amt", 20),
    ("macro_ndc", "國發會景氣燈號", "ym", None, "score", 12),
)


def build_data_health_card(
    store: Any,
    *,
    ua_dir: Path | None = None,
    public_only: bool = False,
) -> dict[str, Any]:
    """FinLab 風格本機 market.db 資料健康監控卡片（100% 離線零網路、誠實揭露未通過檢核項目）。

    嚴格遵守 source_tier：public_only=True 時絕不掃描亦不揭露個人持股表（prices）與優分析私有目錄（ua_data）。
    """
    existing = {
        r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    fr = check_table_freshness(
        store,
        ua_dir=(ua_dir if (not public_only and ua_dir is not None and Path(ua_dir).exists()) else None),
        include_prices=not public_only,
    )
    fr_map = {e["table"]: e for e in (fr.get("tables") or [])}

    table_cards: list[dict[str, Any]] = []
    failed_checks: list[dict[str, Any]] = []
    total_rows = 0

    for tbl, label, dcol, ccol, key_col, min_periods in _HEALTH_TABLE_SPECS:
        if tbl not in existing:
            rec = tag_record({
                "table": tbl,
                "label": label,
                "rows": 0,
                "distinct_codes": 0,
                "distinct_periods": 0,
                "date_min": None,
                "date_max": None,
                "null_rate_pct": None,
                "status": "warn",
                "note": "資料表尚未建立",
            }, TIER_PUBLIC)
            table_cards.append(rec)
            failed_checks.append(tag_record({"table": tbl, "label": label, "status": "warn", "detail": "資料表尚未建立"}, TIER_PUBLIC))
            continue

        row_cnt = int(store.db.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
        total_rows += row_cnt
        d_min, d_max, p_cnt = store.db.execute(
            f"SELECT MIN({dcol}), MAX({dcol}), COUNT(DISTINCT {dcol}) FROM {tbl}"
        ).fetchone()
        c_cnt = (
            int(store.db.execute(f"SELECT COUNT(DISTINCT {ccol}) FROM {tbl}").fetchone()[0])
            if ccol
            else 1 if row_cnt > 0 else 0
        )
        null_rate: float | None = None
        if key_col and row_cnt > 0:
            n_null = int(store.db.execute(f"SELECT COUNT(*) FROM {tbl} WHERE {key_col} IS NULL").fetchone()[0])
            null_rate = round(n_null / row_cnt * 100.0, 2)

        st = "pass"
        notes: list[str] = []
        if row_cnt == 0:
            st = "warn"
            notes.append("目前查無資料列（待補抓或尚未同步）")
        elif int(p_cnt or 0) < min_periods:
            st = "warn"
            notes.append(f"期數僅 {p_cnt} 期（低於建議基準 {min_periods} 期）")
        if null_rate is not None and null_rate >= 15.0:
            st = _worst(st, "warn")
            notes.append(f"關鍵欄 {key_col} 空值率 {null_rate}%")

        # 結合既有新鮮度守衛結果（例如 market_quotes / taiex / market_stats / us_sec_facts）
        fr_key = "us_sec_facts.filed" if tbl == "us_sec_facts" else tbl
        fr_entry = fr_map.get(fr_key)
        if fr_entry and fr_entry.get("status") != "pass":
            st = _worst(st, str(fr_entry["status"]))
            notes.append(str(fr_entry.get("detail") or ""))

        note_txt = "；".join(x for x in notes if x) if notes else f"覆蓋 {d_min} ～ {d_max}，檢核通過"
        rec = tag_record({
            "table": tbl,
            "label": label,
            "rows": row_cnt,
            "distinct_codes": c_cnt,
            "distinct_periods": int(p_cnt or 0),
            "date_min": d_min,
            "date_max": d_max,
            "null_rate_pct": null_rate,
            "status": st,
            "note": note_txt,
        }, TIER_PUBLIC)
        table_cards.append(rec)
        if st != "pass":
            failed_checks.append(tag_record({
                "table": tbl,
                "label": label,
                "status": st,
                "detail": note_txt,
            }, TIER_PUBLIC))

    # 本機限定（非分享版）才顯示優分析私有目錄狀態，並打 TIER_UA_DATA 供分享版自動剝除
    if (not public_only) and "ua_data" in fr_map:
        ue = fr_map["ua_data"]
        st_u = str(ue.get("status") or "pass")
        table_cards.append(tag_record({
            "table": "ua_data",
            "label": "優分析共識（本機）",
            "rows": None,
            "distinct_codes": None,
            "distinct_periods": None,
            "date_min": None,
            "date_max": ue.get("latest_date"),
            "null_rate_pct": None,
            "status": st_u,
            "note": str(ue.get("detail") or ""),
        }, TIER_UA_DATA))
        if st_u != "pass":
            failed_checks.append(tag_record({
                "table": "ua_data",
                "label": "優分析共識（本機）",
                "status": st_u,
                "detail": str(ue.get("detail") or ""),
            }, TIER_UA_DATA))

    overall = _worst(*[t["status"] for t in table_cards]) if table_cards else "pass"
    pass_cnt = sum(1 for t in table_cards if t["status"] == "pass")
    return {
        "status": overall,
        "checked_at": dt.datetime.now().isoformat(timespec="seconds"),
        "ref_date": fr.get("ref_date"),
        "total_tables": len(table_cards),
        "passed_tables": pass_cnt,
        "failed_count": len(failed_checks),
        "total_rows": total_rows,
        "failed_checks": failed_checks,
        "tables": table_cards,
    }


def main(argv=None):
    from .store import Store

    ap = argparse.ArgumentParser(description="UAnalyze 價格序列資料完整性與日更表新鮮度防呆掃描（零網路）")
    ap.add_argument("--codes", nargs="*", help="只掃描指定代號（預設 prices 表全部）")
    ap.add_argument("--pair", nargs=2, metavar=("BASE", "LEV"), help="槓桿 ETF 對原型 ETF 殘差檢查，例如 0050 00631L")
    ap.add_argument("--leverage", type=float, default=2.0)
    ap.add_argument("--check-freshness", action="store_true", help="同時執行日更表新鮮度守衛（落後超過容許交易日即回傳非零退出碼 2）")
    ap.add_argument("--strict-freshness", action="store_true", help="嚴格新鮮度模式：任何日更表落後 >= 1 交易日即 block")
    ap.add_argument("--max-lag", type=int, default=1, help="新鮮度容許落後交易日數（預設 1，配合 18:30 排程）")
    ap.add_argument("--write-state", action="store_true", help="將新鮮度檢查結果寫入 private/data/freshness_state.json 供盤後推播告警")
    ap.add_argument("--state-path", default=str(FRESHNESS_STATE), help="自訂新鮮度狀態檔路徑")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    a = ap.parse_args(argv)

    store = Store()
    out: dict[str, Any] = {}
    if not a.check_freshness or a.codes or a.pair:
        out["series"] = scan_store_prices(store, a.codes)
    if a.pair:
        b, lv = a.pair
        rows_b = [dict(r) for r in store.db.execute("SELECT date, close FROM prices WHERE code=? ORDER BY date", (b,))]
        rows_l = [dict(r) for r in store.db.execute("SELECT date, close FROM prices WHERE code=? ORDER BY date", (lv,))]
        out["pair"] = leveraged_pair_check(
            rows_b, rows_l, leverage=a.leverage, base_code=b, lev_code=lv,
            base_ev_factor=load_ev_factors(store, b), lev_ev_factor=load_ev_factors(store, lv),
        )
    if a.check_freshness or a.strict_freshness:
        fr = check_table_freshness(store, max_lag_trading_days=a.max_lag, strict=a.strict_freshness,
                                   ua_dir=UA_DATA_DIR)
        out["freshness"] = fr
        if a.write_state:
            sp = Path(a.state_path)
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(json.dumps(fr, ensure_ascii=False, indent=2), encoding="utf-8")

    if a.format == "json":
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        if "series" in out:
            s = out["series"]
            print(f"# 價格序列完整性掃描：{s['codes_scanned']} 檔，整體狀態 {s['status']}")
            print(f"- 擋下（block）：{'、'.join(s['blocked']) or '無'}")
            print(f"- 警示（warn）：{'、'.join(s['warned']) or '無'}")
            for r in s["reports"]:
                for it in r["issues"][:5]:
                    print(f"  - {r['code']} {it['type']} {it['date']}：{it['detail']}")
        if "pair" in out:
            p = out["pair"]
            print(f"\n## {p['lev_code']} 對 {p['base_code']} × {p['leverage']:g} 殘差：{p['status']}（重疊 {p['overlap_days']} 日，相關 {p['corr']}，殘差標準差 {p['resid_std_pp']} 點）")
            for x in p["reasons"]:
                print(f"- {x}")
        if "freshness" in out:
            fr = out["freshness"]
            print(f"\n## 日更表新鮮度守衛（基準日 {fr['ref_date']}，容許落後 {fr.get('max_lag_trading_days', 1)} 交易日）：{fr['status']}")
            print(f"- 斷檔告警（block）：{'、'.join(fr['blocked_tables']) or '無'}")
            print(f"- 延遲觀察（warn）：{'、'.join(fr['warned_tables']) or '無'}")
            print(f"- 會推播提醒但不擋發佈（alert）：{'、'.join(fr.get('alert_tables') or []) or '無'}")
            kd = fr.get("key_dates") or {}
            if kd:
                print("- 關鍵表最新日期：" + "、".join(f"{k} {v or '無資料'}" for k, v in kd.items()))
            for e in fr["tables"]:
                if e["status"] != "pass":
                    print(f"  - [{e['status'].upper()}] {e['table']}：{e['detail']}")

    if out.get("freshness", {}).get("status") == "block":
        return 2
    if out.get("series", {}).get("status") == "block" or out.get("pair", {}).get("status") == "block":
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
