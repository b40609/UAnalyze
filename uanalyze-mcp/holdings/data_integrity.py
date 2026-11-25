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
import json
import math
import statistics
import sys
from collections.abc import Iterable
from typing import Any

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


def adjusted_daily_returns(
    rows: list[dict[str, Any]],
    ev_factor: dict[str, float] | None = None,
) -> list[tuple[str, float | None]]:
    """以 crash_adj 同口徑的還原係數（事件日 factor = 前收 ÷ 參考價）計算日報酬（小數）。

    rows 需依日期升冪排序且含 `date`、`close`。回傳 [(date, ret)]，第一筆與價格無效者為 None。
    若事件日當日因停牌或零成交未出現於價格列中，會自動將區間 `(prev_d, d]` 內之所有還原係數連乘，
    避免恢復成交次日誤報未還原跳空（例如 3085 於 2026-10-12 減資恢復首日零成交、10-13 才成交）。
    """
    ev_items = sorted((k, float(v)) for k, v in (ev_factor or {}).items() if v is not None)
    out: list[tuple[str, float | None]] = []
    prev_c: float | None = None
    prev_d: str | None = None
    for r in rows:
        d = r["date"]
        c = r.get("close")
        if c is None or c <= 0 or prev_c is None or prev_c <= 0 or prev_d is None:
            out.append((d, None))
        else:
            f = 1.0
            for ed, fv in ev_items:
                if prev_d < ed <= d:
                    f *= fv
            out.append((d, c * f / prev_c - 1.0))
        if c is not None and c > 0:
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
        if c is not None and c <= 0:
            issues.append({"type": "nonpositive_price", "date": r["date"], "detail": f"收盤 {c}"})
            status = _worst(status, "block")

    for d, ret in adjusted_daily_returns(rows, ev_factor):
        if ret is None or limit_free:
            continue
        lim = daily_limit_pct(d) * limit_multiplier + tolerance_pp
        if abs(ret) * 100.0 > lim:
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
    resid_std = statistics.pstdev([v for _, v in resid]) if len(resid) >= 2 else None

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
            if c is None or c <= 0:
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


def main(argv=None):
    from .store import Store

    ap = argparse.ArgumentParser(description="UAnalyze 價格序列資料完整性防呆掃描（零網路）")
    ap.add_argument("--codes", nargs="*", help="只掃描指定代號（預設 prices 表全部）")
    ap.add_argument("--pair", nargs=2, metavar=("BASE", "LEV"), help="槓桿 ETF 對原型 ETF 殘差檢查，例如 0050 00631L")
    ap.add_argument("--leverage", type=float, default=2.0)
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    a = ap.parse_args(argv)

    store = Store()
    out: dict[str, Any] = {"series": scan_store_prices(store, a.codes)}
    if a.pair:
        b, lv = a.pair
        rows_b = [dict(r) for r in store.db.execute("SELECT date, close FROM prices WHERE code=? ORDER BY date", (b,))]
        rows_l = [dict(r) for r in store.db.execute("SELECT date, close FROM prices WHERE code=? ORDER BY date", (lv,))]
        out["pair"] = leveraged_pair_check(
            rows_b, rows_l, leverage=a.leverage, base_code=b, lev_code=lv,
            base_ev_factor=load_ev_factors(store, b), lev_ev_factor=load_ev_factors(store, lv),
        )
    if a.format == "json":
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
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


if __name__ == "__main__":
    sys.exit(main())
