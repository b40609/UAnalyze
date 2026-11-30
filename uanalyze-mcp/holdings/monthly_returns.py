"""月／年報酬熱力矩陣（純函式，移植 CatOS `computeMonthlyReturns` 的語意）。

- 輸入：依日期排序的淨值或還原價序列 [(YYYY-MM-DD, 數值), ...]（還原價等同含息總報酬指數）。
- 每月報酬 = 本月最後一筆 ÷ 上月最後一筆 - 1；序列第一個月沒有上月，改用該月第一筆當起點。
- 不完整月份（畫面用虛線）：
  1. 首月第一筆晚於該月 `first_day_max` 號（預設 3 號）；
  2. 末月最後一筆早於該月 `last_day_min` 號（預設 26 號）；
  3. 末月與 `as_of`（例如今天）同一個月：月份還沒走完，一律視為不完整；
  4. 中間有整月沒資料（例如回補缺口）：缺口後第一個月的報酬其實跨越多個月，也標為不完整。
- 不完整月份照樣顯示數字，但不計入底部「平均／中位數／上漲比例」列與整體統計。
- 全年欄 = 該年第一個有資料月份的起點 → 該年最後一個有資料月份的終點。

這支只做算術，不讀資料庫；資料取用在 `benchmark_monthly_matrix()`（讀 `Store.adjusted_prices`）。
"""
from __future__ import annotations

import datetime as dt
import math
import statistics
from collections.abc import Iterable
from typing import Any

METHOD_NOTE = (
    "每月報酬 = 本月最後一個交易日數值 ÷ 上月最後一個交易日數值 - 1；序列第一個月改用該月第一筆當起點。"
    "全年 = 當年最後一個有資料月份的終點 ÷ 當年第一個有資料月份的起點 - 1。"
    "首月起點晚於 3 號、末月終點早於 26 號、末月就是資料截止當月（月份還沒走完），"
    "或前面有整月沒資料（這格報酬跨越多月），標為不完整月份（虛線框），"
    "照樣顯示數字但不計入底部平均、中位數與上漲比例。"
)


def _to_date(v: Any) -> dt.date | None:
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    s = str(v or "").strip()[:10]
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        return None


def _r(v: float | None, nd: int = 2) -> float | None:
    return None if v is None else round(float(v), nd)


def _empty_summary() -> list[dict[str, Any]]:
    return [
        {"month": m, "avg_pct": None, "median_pct": None, "win_rate_pct": None, "sample_count": 0}
        for m in range(1, 13)
    ]


def compute_monthly_returns(
    points: Iterable[tuple[Any, Any]] | None,
    *,
    first_day_max: int = 3,
    last_day_min: int = 26,
    as_of: dt.date | str | None = None,
) -> dict[str, Any]:
    """把 [(日期, 數值)] 轉成年 × 月報酬矩陣；回傳結構可直接 JSON 化給前端共用熱力元件畫。"""
    parsed: list[tuple[dt.date, float]] = []
    for d_raw, v_raw in points or []:
        d = _to_date(d_raw)
        try:
            v = float(v_raw)
        except (TypeError, ValueError):
            continue
        if d is None or not math.isfinite(v):
            continue
        parsed.append((d, v))
    parsed.sort(key=lambda x: x[0])

    if not parsed:
        return {
            "ready": False,
            "rows": [],
            "summary": _empty_summary(),
            "overall_avg_pct": None,
            "overall_median_pct": None,
            "overall_win_rate_pct": None,
            "total_complete_months": 0,
            "total_incomplete_months": 0,
            "from": None,
            "to": None,
            "method": METHOD_NOTE,
        }

    # 依年月分桶（保持時間順序）
    buckets: dict[tuple[int, int], dict[str, Any]] = {}
    order: list[tuple[int, int]] = []
    for d, v in parsed:
        key = (d.year, d.month)
        b = buckets.get(key)
        if b is None:
            buckets[key] = {"first_date": d, "last_date": d, "first_val": v, "last_val": v, "points": 1}
            order.append(key)
        else:
            b["last_date"] = d
            b["last_val"] = v
            b["points"] += 1

    as_of_d = _to_date(as_of) if as_of is not None else None
    first_key, last_key = order[0], order[-1]
    cells: dict[tuple[int, int], dict[str, Any]] = {}
    prev_end: float | None = None
    prev_key: tuple[int, int] | None = None
    n_complete = n_incomplete = 0
    for key in order:
        b = buckets[key]
        start = prev_end if prev_end is not None else b["first_val"]
        end = b["last_val"]
        ret = (end / start - 1.0) * 100.0 if start > 0 else None
        reasons: list[str] = []
        if prev_key is not None:
            gap = (key[0] - prev_key[0]) * 12 + (key[1] - prev_key[1]) - 1
            if gap > 0:
                reasons.append(f"前 {gap} 個月沒有資料，這格報酬跨越 {gap + 1} 個月")
        if key == first_key and b["first_date"].day > first_day_max:
            reasons.append(f"起點 {b['first_date'].isoformat()} 晚於 {first_day_max} 號")
        if key == last_key and b["last_date"].day < last_day_min:
            reasons.append(f"終點 {b['last_date'].isoformat()} 早於 {last_day_min} 號")
        if key == last_key and as_of_d is not None and (as_of_d.year, as_of_d.month) == key:
            reasons.append(f"資料截止 {b['last_date'].isoformat()}，當月還沒走完")
        incomplete = bool(reasons)
        if incomplete:
            n_incomplete += 1
        else:
            n_complete += 1
        cells[key] = {
            "month": key[1],
            "return_pct": _r(ret),
            "start_value": start,
            "end_value": end,
            "start_date": b["first_date"].isoformat(),
            "end_date": b["last_date"].isoformat(),
            "points": b["points"],
            "incomplete": incomplete,
            "incomplete_reason": "；".join(reasons) or None,
        }
        prev_end = end
        prev_key = key

    years = sorted({k[0] for k in order}, reverse=True)
    rows: list[dict[str, Any]] = []
    for y in years:
        months: list[dict[str, Any]] = []
        for m in range(1, 13):
            c = cells.get((y, m))
            months.append(
                {k: v for k, v in c.items() if k not in ("start_value", "end_value")}
                if c is not None
                else {"month": m, "return_pct": None, "start_date": None, "end_date": None,
                      "points": 0, "incomplete": False, "incomplete_reason": None}
            )
        present = [cells[(y, m)] for m in range(1, 13) if (y, m) in cells]
        ytd = None
        ytd_incomplete = False
        if present:
            y_start, y_end = present[0]["start_value"], present[-1]["end_value"]
            ytd = (y_end / y_start - 1.0) * 100.0 if y_start > 0 else None
            ytd_incomplete = any(c["incomplete"] for c in present) or len(present) < 12
        rows.append({"year": y, "months": months, "ytd_pct": _r(ytd), "ytd_partial": ytd_incomplete})

    summary: list[dict[str, Any]] = []
    complete_all: list[float] = []
    for m in range(1, 13):
        vals = [
            c["return_pct"]
            for (y, mm), c in cells.items()
            if mm == m and c["return_pct"] is not None and not c["incomplete"]
        ]
        complete_all.extend(vals)
        if not vals:
            summary.append({"month": m, "avg_pct": None, "median_pct": None, "win_rate_pct": None, "sample_count": 0})
            continue
        summary.append({
            "month": m,
            "avg_pct": _r(sum(vals) / len(vals)),
            "median_pct": _r(statistics.median(vals)),
            "win_rate_pct": _r(sum(1 for v in vals if v > 0) / len(vals) * 100.0, 1),
            "sample_count": len(vals),
        })

    return {
        "ready": True,
        "rows": rows,
        "summary": summary,
        "overall_avg_pct": _r(sum(complete_all) / len(complete_all)) if complete_all else None,
        "overall_median_pct": _r(statistics.median(complete_all)) if complete_all else None,
        "overall_win_rate_pct": _r(sum(1 for v in complete_all if v > 0) / len(complete_all) * 100.0, 1)
        if complete_all else None,
        "total_complete_months": n_complete,
        "total_incomplete_months": n_incomplete,
        "from": parsed[0][0].isoformat(),
        "to": parsed[-1][0].isoformat(),
        "method": METHOD_NOTE,
    }


BENCHMARK_LABELS: dict[str, str] = {
    "0050": "元大台灣50（0050）含息還原",
    "00631L": "元大台灣50正2（00631L）還原",
}


def benchmark_monthly_matrix(
    store: Any,
    code: str,
    *,
    limit: int = 6000,
    as_of: dt.date | str | None = None,
) -> dict[str, Any]:
    """讀公開全市場收盤（market_quotes）＋官方除權息／減資還原係數（crash_adj），算含息月報酬矩陣。

    一律 `public_quotes_only=True`：只用公開表，不讀個人持股日 K（`prices`），分享版也能放。
    `include_crash_prices=False`：崩盤事件關鍵日是稀疏點，混進來會讓早年月份只有一兩筆。
    """
    rows = store.adjusted_prices(code, limit, include_crash_prices=False, public_quotes_only=True)
    pts = [(r.get("date"), r.get("adj_close")) for r in rows if r.get("adj_close") not in (None, 0)]
    out = compute_monthly_returns(pts, as_of=as_of if as_of is not None else dt.date.today())
    out["code"] = code
    out["label"] = BENCHMARK_LABELS.get(code, code)
    out["basis"] = "market_quotes 公開日收盤 ＋ crash_adj 官方除權息／減資還原（股利再投入）"
    return out
