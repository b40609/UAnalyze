"""路線 C：strategy_lab 實證勝出候選的季頻本機紙上模擬（純 Mock，絕不發送任何真實委託）。

為什麼有這支（2026-11-28）
- 使用者的目標是「找到很多跑贏 0050 與正 2 的策略並執行」；執行一律只做本機紙上模擬。
- strategy_lab 首輪實證（private/research/strategy_lab_20261128.md）21 組具名策略裡，扣費後年化高於同期含息 0050
  的只有「台股月營收創新高動能」與「歐夏尼西趨勢價值（近似）」兩組；兩組經多重比較校正後都不顯著、也都沒贏正 2。
  回測再好也可能是運氣，所以從 2026-11-28 起照凍結規則往前記帳，用「事前寫死、事後才看到」的成績驗證。

規則（凍結，改任何一項都要換 spec_id 重新起算）
- 選股：holdings.strategy_lab.live_picks，與回測同一段程式（同一季的選股逐檔相同，見 test_strategy_paper.py）。
- 換股日：法定財報截止日後首個交易日（行情與財報都到齊才換；沒到齊就沿用上一季持股並寫明原因）。
- 等權買進持有一季；每次換股扣完整進出成本 0.685%（與回測相同）。報酬含官方除權息與減資還原。
- 對照：含息 0050 與正 2（00631L）在同一段期間買進持有，不扣成本（與回測口徑相同）。
- 第一次建帳是在換股日之後（中途加入），進場價用建帳當天收盤，帳上標 joined_mid_cycle。

用法（在 uanalyze-mcp 資料夾）
  由 paper_runner 每個交易日 19:00 自動呼叫；手動看狀態：python -X utf8 -m holdings.paper_runner --status
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .crash import adjusted_return
from .factor_lab import DEFAULT_ROUNDTRIP_COST_PCT
from .portfolio import PRIVATE
from .store import Store
from .strategy_lab import LIQ_MIN_VALUE_K, NAMED_META, live_picks
from .trial_ledger import params_hash

ROUTE_C_LEDGER = PRIVATE / "data" / "paper_ledgers" / "route_c_strategy_lab.json"
STRATEGIES: tuple[str, ...] = ("M10_tw_revenue_high", "M11_trending_value")
BENCHES: tuple[str, ...] = ("0050", "00631L")
NAV_START = 1_000_000.0
MAX_STALE_DAYS = 10  # 進場價最多往前找幾天（停牌等）；出場價缺太久的標記 stale
SPEC: dict[str, Any] = {
    "spec_id": "C_strategy_lab_v1",
    "frozen_at": "2026-11-28",
    "strategies": list(STRATEGIES),
    "benchmarks": list(BENCHES),
    "roundtrip_cost_pct": DEFAULT_ROUNDTRIP_COST_PCT,
    "liq_min_k": LIQ_MIN_VALUE_K,
    "hold": "1Q",
    "weighting": "equal",
    "source_report": "private/research/strategy_lab_20261128.md",
}
SPEC["rules_hash"] = params_hash({
    **{k: v for k, v in SPEC.items() if k != "source_report"},
    **{s: NAMED_META[s]["desc"] for s in STRATEGIES},
})
DISCLAIMER = (
    "客觀免責聲明：路線 C 是本機紙上模擬帳本（PAPER_MOCK_ONLY），只用已公告資料與收盤價計算，"
    "絕不觸發任何實盤委託，也不構成任何有價證券或 ETF 的投資建議。"
)


def _latest_close(store: Store, code: str, as_of: str) -> tuple[str, float] | None:
    """as_of（含）以前最近一筆收盤價；全市場行情表與 ETF 價格表取日期較新者。"""
    best: tuple[str, float] | None = None
    for tbl in ("market_quotes", "prices"):
        try:
            r = store.db.execute(
                f"SELECT date, close FROM {tbl} WHERE code = ? AND date <= ? AND close > 0 ORDER BY date DESC LIMIT 1",
                (code, as_of),
            ).fetchone()
        except sqlite3.OperationalError:  # 離線測試庫可能沒有 prices 表
            r = None
        if r and (best is None or r[0] > best[0]):
            best = (r[0], float(r[1]))
    return best


def _last_market_date(store: Store, as_of: str) -> str | None:
    r = store.db.execute("SELECT MAX(date) FROM market_quotes WHERE date <= ? AND close > 0", (as_of,)).fetchone()
    return r[0] if r and r[0] else None


def _days_between(a: str, b: str) -> int:
    return (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days


def _adj_events(store: Store, code: str) -> list[dict[str, Any]]:
    return [dict(r) for r in store.db.execute(
        "SELECT code, date, kind, pre_close, ref_price, factor FROM crash_adj WHERE code = ? ORDER BY date", (code,))]


def _open_positions(store: Store, codes: list[str], as_of: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    pos: dict[str, dict[str, Any]] = {}
    skipped: list[str] = []
    for c in codes:
        lc = _latest_close(store, c, as_of)
        if lc is None or _days_between(lc[0], as_of) > MAX_STALE_DAYS:
            skipped.append(c)
            continue
        pos[c] = {"d": lc[0], "p": lc[1]}
    return pos, skipped


def mark_book(store: Store, positions: dict[str, dict[str, Any]], as_of: str) -> dict[str, Any]:
    """等權買進持有到 as_of 的還原報酬（%）；沒有部位＝現金 0。"""
    if not positions:
        return {"ret_pct": 0.0, "n": 0, "n_stale": 0, "stale": []}
    rets: list[float] = []
    stale: list[str] = []
    for c, p in positions.items():
        lc = _latest_close(store, c, as_of)
        if lc is None:
            stale.append(c)
            rets.append(0.0)
            continue
        if _days_between(lc[0], as_of) > MAX_STALE_DAYS:
            stale.append(c)
        r, _m = adjusted_return(p["p"], lc[1], _adj_events(store, c), p["d"], lc[0])
        rets.append(float(r) if r is not None else 0.0)
    return {"ret_pct": round(sum(rets) / len(rets), 4), "n": len(rets), "n_stale": len(stale), "stale": sorted(stale)[:20]}


def _new_cycle(store: Store, live: dict[str, Any], as_of: str, *, joined_mid_cycle: bool) -> dict[str, Any]:
    positions: dict[str, dict[str, dict[str, Any]]] = {}
    skipped: dict[str, list[str]] = {}
    for s in STRATEGIES:
        positions[s], skipped[s] = _open_positions(store, live["picks"].get(s, []), as_of)
    for b in BENCHES:
        positions[b], skipped[b] = _open_positions(store, [b], as_of)
    return {
        "q_sig": live["q_sig"],
        "rebalance_date": live["rebalance_date"],
        "revenue_month_used": live.get("revenue_month_used"),
        "universe": live.get("universe"),
        "entry_date": as_of,
        "joined_mid_cycle": joined_mid_cycle,
        "positions": positions,
        "skipped_no_price": {k: v for k, v in skipped.items() if v},
    }


def _books() -> list[str]:
    return list(STRATEGIES) + list(BENCHES)


def step_route_c(
    store: Store,
    ledger: dict[str, Any] | None,
    *,
    today: dt.date,
    picks_fn: Callable[..., dict[str, Any]] = live_picks,
    log=print,
) -> dict[str, Any]:
    """每日一步：建帳、換季結算＋換股，或只做每日市值估算。同一天重跑結果不變（冪等）。"""
    as_of = _last_market_date(store, today.isoformat())
    if as_of is None:
        raise RuntimeError("market_quotes 沒有任何收盤價，路線 C 無法估值")
    if ledger is not None and ledger.get("spec", {}).get("rules_hash") != SPEC["rules_hash"]:
        raise RuntimeError("路線 C 帳本的規則雜湊與程式不同：規則改了要換 spec_id 另開帳本，不能接著記")
    live = picks_fn(store, strategies=STRATEGIES)
    if ledger is None:
        if not live.get("ready"):
            raise RuntimeError(f"路線 C 尚無可用訊號季：{live.get('error')}")
        ledger = {
            "mode": "PAPER_MOCK_ONLY",
            "spec": SPEC,
            "created_at": dt.datetime.now().isoformat(timespec="seconds"),
            "nav": dict.fromkeys(_books(), NAV_START),
            "cycle": _new_cycle(store, live, as_of, joined_mid_cycle=as_of > live["rebalance_date"]),
            "history": [],
            "events": [f"{as_of} 建帳：{live['q_sig']} 換股日 {live['rebalance_date']}，"
                       + ("中途加入，進場價用建帳日收盤" if as_of > live["rebalance_date"] else "於換股日進場")],
        }
        log(f"[路線 C 紙上追蹤] 建帳 {as_of}｜{live['q_sig']}｜"
            + "、".join(f"{NAMED_META[s]['name']} {len(ledger['cycle']['positions'][s])} 檔" for s in STRATEGIES))
    else:
        cyc = ledger["cycle"]
        if live.get("ready") and live["q_sig"] != cyc["q_sig"] and live["q_sig"] > cyc["q_sig"] and as_of > cyc["entry_date"]:
            rec: dict[str, Any] = {"q_sig": cyc["q_sig"], "entry_date": cyc["entry_date"], "exit_date": as_of,
                                   "joined_mid_cycle": cyc.get("joined_mid_cycle", False), "books": {}}
            for b in _books():
                m = mark_book(store, cyc["positions"].get(b, {}), as_of)
                cost = SPEC["roundtrip_cost_pct"] if (b in STRATEGIES and m["n"] > 0) else 0.0
                net = round(m["ret_pct"] - cost, 4)
                ledger["nav"][b] = round(ledger["nav"][b] * (1.0 + net / 100.0), 2)
                rec["books"][b] = {"gross_pct": m["ret_pct"], "net_pct": net, "n": m["n"], "n_stale": m["n_stale"],
                                   "nav": ledger["nav"][b]}
            ledger["history"].append(rec)
            ledger["cycle"] = _new_cycle(store, live, as_of, joined_mid_cycle=False)
            ledger["events"].append(f"{as_of} 結算 {cyc['q_sig']} 並換成 {live['q_sig']}（換股日 {live['rebalance_date']}）")
            log(f"[路線 C 紙上追蹤] 結算 {cyc['q_sig']}：" + "；".join(
                f"{b} {rec['books'][b]['net_pct']}%" for b in _books()))
        elif not live.get("ready") or live.get("pending"):
            note = live.get("pending") or live.get("error")
            if note and (not ledger["events"] or note not in ledger["events"][-1]):
                ledger["events"].append(f"{as_of} 沿用上一季持股：{note}")
    # 每日市值估算（不寫進結算歷史）
    cyc = ledger["cycle"]
    marks = {}
    for b in _books():
        m = mark_book(store, cyc["positions"].get(b, {}), as_of)
        marks[b] = {"ret_pct": m["ret_pct"], "n": m["n"], "n_stale": m["n_stale"],
                    "nav_est": round(ledger["nav"][b] * (1.0 + m["ret_pct"] / 100.0), 2)}
    ledger["last_mark"] = {"date": as_of, "books": marks}
    ledger["events"] = ledger["events"][-50:]
    return ledger


def summarize_route_c(ledger: dict[str, Any] | None) -> dict[str, Any] | None:
    """狀態摘要：每本帳的估計淨值、自建帳以來報酬，以及策略對 0050、正 2 的差距。"""
    if not ledger:
        return None
    lm = ledger.get("last_mark") or {}
    books = lm.get("books") or {}
    out: dict[str, Any] = {
        "spec_id": ledger["spec"]["spec_id"],
        "as_of": lm.get("date"),
        "cycle_q_sig": ledger["cycle"]["q_sig"],
        "cycle_entry_date": ledger["cycle"]["entry_date"],
        "settled_cycles": len(ledger.get("history") or []),
        "books": {},
    }
    for b, m in books.items():
        since = round((m["nav_est"] / NAV_START - 1.0) * 100.0, 2)
        out["books"][b] = {"name": NAMED_META[b]["name"] if b in NAMED_META else b, "nav_est": m["nav_est"],
                           "since_start_pct": since, "positions": m["n"]}
    for s in STRATEGIES:
        if s in out["books"]:
            for b in BENCHES:
                if b in out["books"]:
                    out["books"][s][f"vs_{b}_pp"] = round(out["books"][s]["since_start_pct"] - out["books"][b]["since_start_pct"], 2)
    return out


def run_route_c(
    store: Store,
    *,
    today: dt.date,
    ledger_path: Path = ROUTE_C_LEDGER,
    picks_fn: Callable[..., dict[str, Any]] = live_picks,
    log=print,
) -> dict[str, Any]:
    existing = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else None
    updated = step_route_c(store, existing, today=today, picks_fn=picks_fn, log=log)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = ledger_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(updated, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(ledger_path)
    sm = summarize_route_c(updated) or {}
    log("[路線 C 紙上追蹤] " + f"{sm.get('as_of')}｜持有 {sm.get('cycle_q_sig')} 選股｜" + "；".join(
        f"{v['name']} {v['since_start_pct']}%" for v in (sm.get("books") or {}).values()))
    return {"ok": True, "summary": sm}
