"""全球快照的逐欄來源與新鮮度（各同步模組共用）。

規則（修正「舊資料被標成即時」）：
1. 每個區塊各自記 `status` 與觀測日，不用「整包更新」代表每一塊都是新的。
   - live：這次同步真的抓到；partial：區塊內只有部分欄位這次抓到；cached：這次沒抓到，沿用上次抓到的；baseline：程式內建範例值；override：呼叫端明確指定。
2. 內建值（baseline）、日期不明或超過該來源更新頻率的區塊，一律不計分。
3. 頂層 `as_of_date` 只取實際觀測日中最舊的一個；不拿今天的日期代替。
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Iterable

LIVE = "live"
PARTIAL = "partial"
CACHED = "cached"
BASELINE = "baseline"
OVERRIDE = "override"

_DATE_KEYS = ("date", "as_of_date", "month", "as_of_month", "period")


def finite(val: Any) -> float | None:
    """嚴格轉有限浮點數；None、布林、NaN、Inf 與非數字都回 None。"""
    if val is None or isinstance(val, bool):
        return None
    try:
        v = float(val)
    except (TypeError, ValueError, OverflowError):
        return None
    return v if math.isfinite(v) else None


def parse_obs_date(raw: Any) -> dt.date | None:
    """YYYY-MM-DD 取當日；只有 YYYY-MM 的月資料取該月最後一天。"""
    s = str(raw or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    try:
        if m:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        m = re.match(r"^(\d{4})-(\d{2})$", s)
        if m:
            y, mo = int(m.group(1)), int(m.group(2))
            return dt.date(y, mo, calendar.monthrange(y, mo)[1])
    except ValueError:
        return None
    return None


def observation_date(block: Any) -> dt.date | None:
    if not isinstance(block, dict):
        return None
    for k in _DATE_KEYS:
        d = parse_obs_date(block.get(k))
        if d is not None:
            return d
    return None


def block_state(block: Any, *, max_age_days: int, today: dt.date | None = None) -> str:
    """回傳 ok／missing／baseline／undated／stale／future。只有 ok 可以計分。"""
    if not isinstance(block, dict) or not block:
        return "missing"
    status = str(block.get("status") or "").lower()
    if status.startswith(BASELINE):
        return "baseline"
    ref = today or dt.date.today()
    obs = observation_date(block)
    if obs is None:
        # 沒有 status 的區塊是呼叫端直接傳入的輸入（例如情境試算），由呼叫端負責；快照區塊則一定要有日期。
        return "ok" if status in ("", OVERRIDE) else "undated"
    age = (ref - obs).days
    # 月資料以月底計，當月資料的月底可能還沒到
    if age < -31:
        return "future"
    return "stale" if age > max_age_days else "ok"


def usable(block: Any, *, max_age_days: int, today: dt.date | None = None) -> dict[str, Any]:
    """可計分才回傳區塊本身，否則回空 dict（呼叫端取值自然得到 None，不會拿內建值計分）。"""
    return block if block_state(block, max_age_days=max_age_days, today=today) == "ok" else {}


def merge_override(base: Any, override: dict[str, Any]) -> dict[str, Any]:
    """呼叫端覆寫一個區塊。底層若是內建值就整塊換掉，不把內建欄位混進覆寫結果。"""
    if isinstance(base, dict) and not str(base.get("status") or "").startswith(BASELINE):
        return {**base, **override, "status": override.get("status", OVERRIDE)}
    return {**override, "status": override.get("status", OVERRIDE)}


def demote_live_to_cached(snap: dict[str, Any], keys: Iterable[str]) -> None:
    """同步開始前，把上次留下的 live 改標 cached；這次真的抓到的才會再被標成 live。"""
    for k in keys:
        blk = snap.get(k)
        if isinstance(blk, dict) and blk.get("status") in (LIVE, PARTIAL):
            snap[k] = {**blk, "status": CACHED}


def summarize_sources(
    snap: dict[str, Any],
    max_age: dict[str, int],
    *,
    version: str,
    baseline_as_of: str,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """依各區塊實況寫入頂層 source／as_of_date／block_states（就地修改並回傳）。"""
    ref = today or dt.date.today()
    states = {k: block_state(snap.get(k), max_age_days=age, today=ref) for k, age in max_age.items()}
    statuses = {k: str((snap.get(k) or {}).get("status") or "") if isinstance(snap.get(k), dict) else "" for k in max_age}
    dates = {k: observation_date(snap.get(k)) for k in max_age if not statuses[k].startswith(BASELINE)}
    known = [d for d in dates.values() if d is not None]
    n_live = sum(1 for s in statuses.values() if s == LIVE)
    n_partial = sum(1 for s in statuses.values() if s == PARTIAL)
    if n_live == len(max_age):
        source = f"{version}_live"
    elif n_live or n_partial:
        source = f"{version}_partial_live"
    elif known:
        source = f"{version}_cached"
    else:
        source = f"{version}_baseline_only"
    snap["source"] = source
    snap["as_of_date"] = min(known).isoformat() if known else baseline_as_of
    snap["newest_observation_date"] = max(known).isoformat() if known else None
    snap["block_states"] = {k: {"status": statuses[k] or "missing", "state": states[k],
                                "date": (dates.get(k).isoformat() if dates.get(k) else None)} for k in max_age}
    snap["coverage"] = {"usable": sum(1 for s in states.values() if s == "ok"), "total": len(max_age)}
    return snap


def coverage_of(snap: Any, max_age: dict[str, int], today: dt.date | None = None) -> dict[str, Any]:
    """重新計算覆蓋率（讀取舊快照時，不信任檔案裡寫的狀態）。"""
    s = snap if isinstance(snap, dict) else {}
    states = {k: block_state(s.get(k), max_age_days=age, today=today) for k, age in max_age.items()}
    return {
        "usable": sum(1 for v in states.values() if v == "ok"),
        "total": len(max_age),
        "states": states,
        "unusable": [f"{k}（{v}）" for k, v in states.items() if v != "ok"],
    }


# ── 區塊內逐欄來源（同一區塊的欄位來自不同端點時用）─────────────────────────

def begin_fields(block: Any) -> dict[str, Any]:
    """同步開始時的區塊工作底稿：內建值與沒有逐欄日期的舊格式一律不沿用，其餘欄位先標 cached。"""
    if not isinstance(block, dict) or str(block.get("status") or "").startswith(BASELINE):
        return {"field_dates": {}, "field_status": {}}
    dates = block.get("field_dates")
    if not isinstance(dates, dict):
        return {"field_dates": {}, "field_status": {}}
    keep = {k: block[k] for k in dates if k in block and block[k] is not None and parse_obs_date(dates[k])}
    return {**keep, "field_dates": {k: str(dates[k]) for k in keep}, "field_status": {k: CACHED for k in keep}}


def set_field(block: dict[str, Any], name: str, value: float | None, obs_date: str | None, status: str = LIVE) -> None:
    """寫入一個欄位與它自己的觀測日；沒有值或沒有日期就不寫（舊值維持 cached）。"""
    if value is None or parse_obs_date(obs_date) is None:
        return
    block[name] = value
    block["field_dates"][name] = str(obs_date)[:10]
    block["field_status"][name] = status


def clear_field(block: dict[str, Any], name: str) -> None:
    block.pop(name, None)
    block["field_dates"].pop(name, None)
    block["field_status"].pop(name, None)


def finish_fields(block: dict[str, Any], expected: Iterable[str], fallback: dict[str, Any]) -> dict[str, Any]:
    """結算區塊狀態；一個欄位都沒有時退回內建範例區塊（status=baseline，不計分）。"""
    want = list(expected)
    st = block.get("field_status") or {}
    if not st:
        return json.loads(json.dumps(fallback))
    n_live = sum(1 for k in want if st.get(k) == LIVE)
    block["status"] = LIVE if n_live == len(want) else (PARTIAL if any(v == LIVE for v in st.values()) else CACHED)
    block["date"] = min(block["field_dates"].values())
    block["missing_fields"] = [k for k in want if k not in st]
    return block


def field_value(block: Any, name: str, *, max_age_days: int, today: dt.date | None = None) -> float | None:
    """取一個可計分的欄位值；內建值、沒有逐欄日期的快照欄位、過舊的欄位都回 None。"""
    if not isinstance(block, dict):
        return None
    status = str(block.get("status") or "").lower()
    if status.startswith(BASELINE):
        return None
    if status in ("", OVERRIDE):
        return finite(block.get(name))
    dates = block.get("field_dates")
    obs = parse_obs_date(dates.get(name)) if isinstance(dates, dict) else None
    if obs is None:
        return None
    age = ((today or dt.date.today()) - obs).days
    return finite(block.get(name)) if -31 <= age <= max_age_days else None


def value_on_or_before(pts: list[tuple[str, float]], ref: str | dt.date, max_gap_days: int = 10) -> tuple[str, float] | None:
    """依日期（不是依列數）取 ref 當天或之前最近的一筆；相隔超過 max_gap_days 視為沒有資料。"""
    ref_day = ref if isinstance(ref, dt.date) else parse_obs_date(ref)
    if ref_day is None:
        return None
    best: tuple[dt.date, str, float] | None = None
    for d_raw, v in pts:
        d = parse_obs_date(d_raw)
        if d is not None and d <= ref_day and (best is None or d >= best[0]):
            best = (d, d_raw, v)
    if best is None or (ref_day - best[0]).days > max_gap_days:
        return None
    return best[1], best[2]


def atomic_write_json(path: Path, payload: Any) -> None:
    """同目錄暫存檔＋os.replace，避免寫到一半留下半截檔。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
