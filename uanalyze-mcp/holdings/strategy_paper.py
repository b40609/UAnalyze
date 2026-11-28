"""路線 C：strategy_lab 實證勝出候選的本機紙上模擬帳本（純 Mock，絕不發送任何真實委託）。

為什麼有這支（2026-11-28 首輪建立；2026-11-29 第二輪補強）
- 使用者的目標是「找到很多跑贏 0050 與正 2 的策略並執行」；執行一律只做本機紙上模擬。
- strategy_lab 首輪實證（private/research/strategy_lab_20261128.md）21 組具名策略裡，扣費後年化高於同期含息 0050
  的只有「台股月營收創新高動能」與「歐夏尼西趨勢價值（近似）」兩組；兩組經多重比較校正後都不顯著、也都沒贏正 2。
  回測再好也可能是運氣，所以從 2026-11-28 起照凍結規則往前記帳，用「事前寫死、事後才看到」的成績驗證。
- 第二輪補強（借鏡 arXiv 2603.09219 與 Bailey & López de Prado MinTRL，且對既有 v1 帳本 100% 向後相容）：
  1. 凍結封存紀錄（freeze_manifest）：新建帳本時把規格雜湊、選股與帳本程式檔雜湊（LF 正規化 SHA-256）及資料指紋一起寫進紀錄；
     之後推進時程式雜湊變了就記入偏離日誌。既有 v1 帳本建帳時沒有這份紀錄，所以第一次用新版程式推進時補記一次
     code_baseline（只新增這個欄位，既有欄位與 rules_hash 都不動），之後的程式變動以它為基準記偏離；
     建帳到補記之間的程式變動沒有紀錄（2026-11-29 複審 P2-7）。
  2. 只增不改的偏離日誌（deviation_log）：以 SHA-256 雜湊鏈永久記錄中途加入、缺價略過、沿用上期持股、停牌過期與程式雜湊變動；
     同日重跑冪等不重複，若歷史偏離紀錄被竄改或刪除則立即阻擋寫入。
  3. 最短績效紀錄長度（MinTRL）：每次結算與狀態摘要時，依已結算期數對 0050 的超額報酬序列計算 MinTRL，
     客觀標示「還要幾季（或幾個月）才能以 95% 信心宣稱贏 0050」。
  4. 支援月頻結算（hold='1M'）：若有月頻新策略通過事前登記標準，可另開路線 C v2 帳本按月結算，v1 照常運作。
     月頻帳本的估值與結算直接呼叫回測的同一組函式（strategy_lab2.feasible_period 與 timing_window_pct），所以成交日收盤漲停買不到、
     跌停賣不掉順延、停損隔日成交、正 2 擇時每日判斷隔日成交都和回測一致；每天由當期成交日重新算到估值日，
     只用到估值日以前的收盤，同一天重跑結果不變。排程漏跑的日子、比排定成交日晚換股，每次都記進偏離日誌（2026-11-29 複審 P2-7）。

規則（凍結，改任何一項都要換 spec_id 重新起算）
- 季頻（v1）：holdings.strategy_lab.live_picks，法定財報截止日後首個交易日換股，等權買進持有一季，每次換股扣完整進出成本 0.685%。
- 月頻（v2 選用）：holdings.strategy_lab21.live_picks_fx（成交可行性口徑），每月營收截止日後訊號日隔一個交易日換股，
  依實際成交金額計買賣成本；執行規則見 strategy_lab21.EXEC_RULE。
- 對照：含息 0050 與正 2（00631L）在同一段期間買進持有，不扣成本（與回測口徑相同）。
- 第一次建帳是在換股日之後（中途加入），進場價用建帳當天收盤，帳上標 joined_mid_cycle。

用法（在 uanalyze-mcp 資料夾）
  由 paper_runner 每個交易日 19:00 自動呼叫；手動看狀態：python -X utf8 -m holdings.paper_runner --status
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .crash import adjusted_return
from .factor_lab import DEFAULT_ROUNDTRIP_COST_PCT
from .portfolio import PRIVATE
from .stat_guard import min_track_record_length, sample_moments
from .store import Store
from .strategy_lab import (
    LIQ_MIN_VALUE_K,
    NAMED_META,
    NAMED_META_R2,
    _fingerprint,
    live_picks,
)
from .trial_ledger import GENESIS_HASH, params_hash

HERE = Path(__file__).resolve().parent
ROUTE_C_LEDGER = PRIVATE / "data" / "paper_ledgers" / "route_c_strategy_lab.json"
ROUTE_C_V2_LEDGER = PRIVATE / "data" / "paper_ledgers" / "route_c_v2_strategy_lab.json"
STRATEGIES: tuple[str, ...] = ("M10_tw_revenue_high", "M11_trending_value")
BENCHES: tuple[str, ...] = ("0050", "00631L")
NAV_START = 1_000_000.0
MAX_STALE_DAYS = 10  # 進場價最多往前找幾天（停牌等）；出場價缺太久的標記 stale
# 月頻買賣成本與正 2 切換成本不在這裡另存一份：月頻帳本直接呼叫 strategy_lab2 的模擬函式，成本常數用它的
# （BUY_COST_PCT、SELL_COST_PCT、ETF_ONE_WAY_COST_PCT），帳本與回測不會各寫一套。
# MinTRL 判定前的最低結算期數（季頻 3 年、月頻 3 年）；未滿只給估計、不宣告「已達門檻」（2026-11-29 複審 P1-2）
MINTRL_MIN_SAMPLE: dict[str, int] = {"1Q": 12, "1M": 36}
TIMING_STRATEGY_ID = "T7_00631l_ma200_timing"
TIMING_STRATEGY_IDS: tuple[str, ...] = (TIMING_STRATEGY_ID, TIMING_STRATEGY_ID + "_fx")

# 注意：v1 規格與 rules_hash 嚴禁改動（現有 route_c_strategy_lab.json 已寫入此雜湊）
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


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _file_lf_sha256(path: Path) -> str:
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()


def _default_code_files(spec: dict[str, Any]) -> tuple[Path, ...]:
    files = [HERE / "strategy_lab.py", HERE / "strategy_paper.py"]
    if spec.get("hold") == "1M" or any(s not in NAMED_META and s not in NAMED_META_R2 for s in spec.get("strategies", ())):
        for name in ("strategy_lab2.py", "strategy_lab21.py"):
            if (HERE / name).exists():
                files.append(HERE / name)
    return tuple(files)


def _paper_data_fingerprint(store: Store) -> str:
    base_fp = _fingerprint(store)
    try:
        rev = store.db.execute("SELECT MAX(date), COUNT(*) FROM revenue").fetchone()
        return f"{base_fp}|revenue:{rev[0]}:{rev[1]}"
    except sqlite3.OperationalError:
        return base_fp


def compute_freeze_manifest(
    store: Store,
    spec: dict[str, Any] = SPEC,
    *,
    code_files: Sequence[Path] | None = None,
) -> dict[str, Any]:
    """計算凍結封存清單：規格雜湊＋選股與帳本程式檔雜湊＋資料指紋＋總封存雜湊。"""
    targets = tuple(code_files) if code_files is not None else _default_code_files(spec)
    file_hashes: dict[str, str] = {}
    for p in targets:
        key = p.name if p.parent == HERE else str(p)
        file_hashes[key] = _file_lf_sha256(p)
    spec_sha = _sha256_text(_canonical_json(spec))
    code_sha = _sha256_text(_canonical_json(file_hashes))
    data_fp = _paper_data_fingerprint(store)
    manifest_sha = _sha256_text(_canonical_json({
        "spec_sha256": spec_sha,
        "code_sha256": code_sha,
        "data_fingerprint": data_fp,
    }))
    return {
        "spec_sha256": spec_sha,
        "code_files": dict(sorted(file_hashes.items())),
        "code_sha256": code_sha,
        "data_fingerprint": data_fp,
        "manifest_sha256": manifest_sha,
    }


def verify_deviation_log(ledger: dict[str, Any]) -> dict[str, Any]:
    """檢查只增不改偏離日誌（deviation_log）的雜湊鏈與序號完整性；舊帳本無此欄位時視為空鏈有效。"""
    entries = ledger.get("deviation_log")
    if entries is None:
        return {"ok": True, "count": 0, "problems": []}
    if not isinstance(entries, list):
        return {"ok": False, "count": 0, "problems": ["deviation_log 不是列表"]}
    problems: list[str] = []
    prev = GENESIS_HASH
    for idx, item in enumerate(entries, start=1):
        if not isinstance(item, dict):
            problems.append(f"第 {idx} 筆不是字典")
            continue
        if item.get("seq") != idx:
            problems.append(f"第 {idx} 筆 seq={item.get('seq')} 不連續")
        if item.get("prev_hash") != prev:
            problems.append(f"第 {idx} 筆 prev_hash 與前一筆不連續")
        body = {k: v for k, v in item.items() if k != "hash"}
        if _sha256_text(_canonical_json(body)) != item.get("hash"):
            problems.append(f"第 {idx} 筆內容與雜湊不符（偏離日誌不可刪改）")
        prev = str(item.get("hash") or "")
    return {"ok": not problems, "count": len(entries), "problems": problems}


def append_deviation(
    ledger: dict[str, Any],
    *,
    date: str,
    kind: str,
    detail: str,
    dedupe_key: str | None = None,
) -> bool:
    """追加一筆只增不改的偏離紀錄（雜湊鏈保護；同一 dedupe_key 不重複寫入以維持每日重跑冪等）。"""
    log_list = ledger.get("deviation_log")
    if log_list is None:
        log_list = []
        ledger["deviation_log"] = log_list
    dkey = dedupe_key or f"{date}|{kind}|{detail}"
    if any(isinstance(e, dict) and e.get("dedupe_key") == dkey for e in log_list):
        return False
    prev = str(log_list[-1]["hash"]) if log_list else GENESIS_HASH
    body = {
        "seq": len(log_list) + 1,
        "date": str(date),
        "kind": str(kind),
        "detail": str(detail),
        "dedupe_key": dkey,
        "prev_hash": prev,
    }
    log_list.append({**body, "hash": _sha256_text(_canonical_json(body))})
    return True


def compute_book_mintrl(
    history: list[dict[str, Any]],
    strategy_id: str,
    *,
    benchmark_id: str = "0050",
    hold: str = "1Q",
    prob: float = 0.95,
) -> dict[str, Any]:
    """依已結算歷史計算單一策略對 0050 超額報酬之 MinTRL（還要幾季／幾期才能宣稱贏 0050）。"""
    unit = "月" if hold == "1M" else "季"
    ex: list[float] = []
    for h in history or []:
        books = h.get("books") or {}
        sb, bb = books.get(strategy_id), books.get(benchmark_id)
        if sb and bb and sb.get("net_pct") is not None and bb.get("net_pct") is not None:
            ex.append(float(sb["net_pct"]) - float(bb["net_pct"]))
    n = len(ex)
    base: dict[str, Any] = {
        "settled_periods": n,
        "period_unit": unit,
        "mean_excess_pct": round(sum(ex) / n, 4) if n else None,
        "sharpe_per_period": None,
        "min_trl_periods": None,
        "remaining_periods": None,
        "remaining_quarters": None,
    }
    if n < 2:
        base["status_note"] = f"目前已結算 {n} {unit}，至少需累積 2 {unit}結算紀錄才能估算 MinTRL"
        return base
    mo = sample_moments(ex)
    sr = mo.get("sharpe")
    if sr is not None:
        base["sharpe_per_period"] = round(float(sr), 4)
    if sr is None or sr <= 0:
        base["status_note"] = f"已結算 {n} {unit}之對 {benchmark_id} 平均超額未大於 0（或無變異），尚無法宣稱勝出"
        return base
    mt = min_track_record_length(float(sr), sharpe_benchmark=0.0, skew=float(mo["skew"]), kurt=float(mo["kurt"]), prob=prob)
    if mt is None:
        base["status_note"] = f"已結算 {n} {unit}之偏態與峰度調整項異常，無法計算 MinTRL"
        return base
    # 2026-11-29 複審 P1-2：期數太少時樣本夏普、偏態、峰度都不可信（兩期就可能算出 MinTRL 約 1 期），
    # 未滿最低期數前只給估計，不宣告達標；還需期數至少補到最低期數。
    min_n = MINTRL_MIN_SAMPLE.get(hold, MINTRL_MIN_SAMPLE["1Q"])
    need_total = max(math.ceil(mt), min_n)
    rem = max(0, need_total - n)
    rem_q = math.ceil(rem / 3.0) if hold == "1M" else rem
    if n < min_n:
        note = (f"樣本不足：已結算 {n} {unit}，未滿 {min_n} {unit}前不判定是否贏 {benchmark_id}；"
                f"依目前超額夏普粗估門檻 {round(mt, 1)} {unit}（僅供參考），至少還需 {rem} {unit}")
    elif rem == 0:
        note = f"已達 95% 信心最短紀錄門檻（已結算 {n} {unit} >= 門檻 {round(mt, 1)} {unit}）"
    else:
        note = f"依目前超額夏普估算，至少還需 {rem} {unit}（總計 {need_total} {unit}）才能以 95% 信心宣稱贏 {benchmark_id}"
    base.update({
        "min_trl_periods": round(mt, 1),
        "min_sample_periods": min_n,
        "sample_sufficient": n >= min_n,
        "remaining_periods": rem,
        "remaining_quarters": rem_q,
        "status_note": note,
    })
    return base


def _strategy_name(sid: str) -> str:
    if sid in NAMED_META:
        return str(NAMED_META[sid]["name"])
    if sid in NAMED_META_R2:
        return str(NAMED_META_R2[sid]["name"])
    try:
        from .strategy_lab2 import MONTHLY_META
        from .strategy_lab21 import META_FX

        if sid in MONTHLY_META:
            return str(MONTHLY_META[sid]["name"])
        if sid in META_FX:
            return str(META_FX[sid]["name"])
    except ImportError:
        pass
    return sid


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


def _open_positions(
    store: Store,
    raw_picks: Sequence[str | Sequence[Any]],
    as_of: str,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """支援純代號列表（等權，v1 格式無 'w' 鍵）或 [[code, weight], ...] 加權列表（含部分現金）。"""
    pos: dict[str, dict[str, Any]] = {}
    skipped: list[str] = []
    weighted: list[tuple[str, float]] = []
    has_weights = False
    for item in raw_picks:
        if isinstance(item, str):
            c, w = item, None
        else:
            c, w = str(item[0]), float(item[1])
            has_weights = True
        lc = _latest_close(store, c, as_of)
        if lc is None or _days_between(lc[0], as_of) > MAX_STALE_DAYS:
            skipped.append(c)
            continue
        pos[c] = {"d": lc[0], "p": lc[1]}
        if w is not None:
            weighted.append((c, w))
    if has_weights and weighted:
        tot_in = sum(float(it[1]) for it in raw_picks if not isinstance(it, str))
        tot_ok = sum(w for _c, w in weighted)
        if tot_ok > 0:
            for c, w in weighted:
                pos[c]["w"] = round(w * tot_in / tot_ok, 6)
    return pos, skipped


def mark_book(store: Store, positions: dict[str, dict[str, Any]], as_of: str) -> dict[str, Any]:
    """計算部位持有到 as_of 的還原報酬（%）；支援 v1 等權與加權（總權重 < 1 時剩餘為現金 0）。"""
    if not positions:
        return {"ret_pct": 0.0, "n": 0, "n_stale": 0, "stale": [], "end_weights": {}}
    has_w = any("w" in p for p in positions.values())
    n_pos = len(positions)
    stale: list[str] = []
    item_rets: dict[str, float] = {}
    weights: dict[str, float] = {}
    for c, p in positions.items():
        w = float(p["w"]) if has_w and "w" in p else (1.0 / n_pos)
        weights[c] = w
        lc = _latest_close(store, c, as_of)
        if lc is None:
            stale.append(c)
            item_rets[c] = 0.0
            continue
        if _days_between(lc[0], as_of) > MAX_STALE_DAYS:
            stale.append(c)
        r, _m = adjusted_return(p["p"], lc[1], _adj_events(store, c), p["d"], lc[0])
        item_rets[c] = float(r) if r is not None else 0.0
    gross = sum(weights[c] * item_rets[c] for c in positions)
    nav_end = 1.0 + gross / 100.0
    end_w = (
        {c: weights[c] * (1.0 + item_rets[c] / 100.0) / nav_end for c in positions}
        if nav_end > 0 else {}
    )
    return {
        "ret_pct": round(gross, 4),
        "n": n_pos,
        "n_stale": len(stale),
        "stale": sorted(stale)[:20],
        "end_weights": end_w,
    }


def _cycle_key(live: dict[str, Any], hold: str) -> str:
    return str(live["ym"] if hold == "1M" else live["q_sig"])


def _rebalance_date_of(live: dict[str, Any], hold: str) -> str:
    return str(live["entry_day"] if hold == "1M" else live["rebalance_date"])


def _new_cycle(
    store: Store,
    live: dict[str, Any],
    as_of: str,
    *,
    joined_mid_cycle: bool,
    spec: dict[str, Any] = SPEC,
) -> dict[str, Any]:
    hold = str(spec.get("hold") or "1Q")
    strats = tuple(spec.get("strategies") or STRATEGIES)
    benches = tuple(spec.get("benchmarks") or BENCHES)
    positions: dict[str, dict[str, dict[str, Any]]] = {}
    skipped: dict[str, list[str]] = {}
    for s in strats:
        positions[s], skipped[s] = _open_positions(store, live["picks"].get(s, []), as_of)
    for b in benches:
        positions[b], skipped[b] = _open_positions(store, [b], as_of)
    ck = _cycle_key(live, hold)
    reb = _rebalance_date_of(live, hold)
    return {
        "q_sig": ck,
        "rebalance_date": reb,
        "revenue_month_used": live.get("revenue_month_used"),
        "universe": live.get("universe"),
        "entry_date": as_of,
        "joined_mid_cycle": joined_mid_cycle,
        "positions": positions,
        "skipped_no_price": {k: v for k, v in skipped.items() if v},
    }


def _books_for(spec: dict[str, Any]) -> list[str]:
    return list(spec.get("strategies") or STRATEGIES) + list(spec.get("benchmarks") or BENCHES)


def _picks_fn_for(spec: dict[str, Any]) -> Callable[..., dict[str, Any]]:
    """月頻規格的選股函式：規格裡的 picks_module（模組:函式）優先，沒寫就用第二輪原口徑的 live_picks_monthly。"""
    ref = str(spec.get("picks_module") or "")
    if ":" in ref:
        import importlib

        mod, fn = ref.split(":", 1)
        return getattr(importlib.import_module(mod), fn)
    from .strategy_lab2 import live_picks_monthly

    return live_picks_monthly


def _monthly_cycle(store: Store, live: dict[str, Any], as_of: str, *, spec: dict[str, Any],
                   prev_end: dict[str, dict[str, float]], joined_mid_cycle: bool, timing_enter_flat_at: str | None
                   ) -> dict[str, Any]:
    """月頻的一期：只存目標權重與上一期留下來的持股；實際買到多少、哪些賣不掉，估值時由回測的同一組函式算出。"""
    strats = tuple(spec.get("strategies") or ())
    benches = tuple(spec.get("benchmarks") or BENCHES)
    timing_ids = set(spec.get("timing_ids") or [s for s in strats if s in TIMING_STRATEGY_IDS])
    positions: dict[str, dict[str, dict[str, Any]]] = {}
    skipped: dict[str, list[str]] = {}
    for b in benches:
        positions[b], skipped[b] = _open_positions(store, [b], as_of)
    reb = str(live["entry_day"])
    return {
        "q_sig": str(live["ym"]), "ym": str(live["ym"]), "rebalance_date": reb, "signal_day": live.get("signal_day"),
        "revenue_month_used": live.get("revenue_month_used"), "universe": live.get("universe"),
        "entry_date": as_of, "joined_mid_cycle": joined_mid_cycle, "late_rebalance": as_of > reb,
        "targets": {s: {str(c): round(float(w), 8) for c, w in (live.get("picks") or {}).get(s, [])}
                    for s in strats if s not in timing_ids},
        "prev_end": {s: {c: round(float(w), 8) for c, w in (prev_end.get(s) or {}).items()}
                     for s in strats if s not in timing_ids},
        "timing_enter_flat_at": timing_enter_flat_at,
        "positions": positions,
        "skipped_no_price": {k: v for k, v in skipped.items() if v},
    }


def _step_monthly(
    store: Store,
    ledger: dict[str, Any] | None,
    *,
    as_of: str,
    spec: dict[str, Any],
    picks_fn: Callable[..., dict[str, Any]] | None,
    code_files: Sequence[Path] | None,
    log=print,
) -> dict[str, Any]:
    """月頻帳本的每日一步（成交可行性口徑）。估值與結算都呼叫 strategy_lab2 的回測函式，帳本不另寫一套成交規則。"""
    from . import strategy_lab2 as sl2

    strats = tuple(spec.get("strategies") or ())
    benches = tuple(spec.get("benchmarks") or BENCHES)
    books = [*strats, *benches]
    timing_ids = set(spec.get("timing_ids") or [s for s in strats if s in TIMING_STRATEGY_IDS])
    stop_map = {str(k): float(v) for k, v in (spec.get("stop_pct") or {}).items()}
    picks_fn = picks_fn or _picks_fn_for(spec)
    cur_manifest = compute_freeze_manifest(store, spec, code_files=code_files)
    live = picks_fn(store, strategies=strats)
    ctx = live.get("context") or sl2.live_context_monthly(store)
    if not ctx.get("ready"):
        raise RuntimeError(f"路線 C 月頻帳本無法載入行情面板：{ctx.get('error')}")
    panel, sched = ctx["panel"], ctx["sched"]
    day_i = {d: i for i, d in enumerate(panel.days)}
    if as_of not in day_i:
        raise RuntimeError(f"路線 C 月頻帳本：估值日 {as_of} 不在行情面板裡")
    xi = day_i[as_of]
    tm = sl2.timing_series(panel, sched, feasible=True) if timing_ids else None

    def _book(cyc: dict[str, Any], s: str, *, final: bool) -> dict[str, Any]:
        ei = day_i.get(cyc["entry_date"])
        if ei is None:
            raise RuntimeError(f"路線 C 月頻帳本：當期成交日 {cyc['entry_date']} 已超出行情面板範圍")
        if s in timing_ids:
            enter = cyc.get("timing_enter_flat_at")
            r = sl2.timing_window_pct(tm, ei, xi, enter_flat_at=day_i.get(enter) if enter else None)  # type: ignore[arg-type]
            if r is None:
                raise RuntimeError(f"路線 C 月頻帳本：{s} 在 {cyc['entry_date']}～{as_of} 的每日部位資料不足")
            pos = tm["pos_by_day"][xi] if tm else None  # type: ignore[index]
            return {"net_pct": round(r, 4), "gross_pct": None, "cost_pct": None, "n": int(pos or 0), "n_stale": 0,
                    "end_weights": {}, "exec": {"note": "正 2 擇時：每日訊號隔一個交易日收盤成交，切換成本已含在淨報酬內"}}
        fr = sl2.feasible_period(panel, ei, xi, cyc["prev_end"].get(s) or {}, cyc["targets"].get(s) or {},
                                 stop_pct=stop_map.get(s), final=final)
        days = panel.days
        return {
            "net_pct": round(fr["net_pct"], 4), "gross_pct": round(fr["gross_pct"], 4), "cost_pct": round(fr["cost_pct"], 5),
            "n": len(fr["start_weights"]), "n_stale": fr["n_stale"], "end_weights": fr["end_weights"],
            "exec": {
                "blocked_buys": [[c, round(w, 6), "收盤漲停" if st == "up" else "當天沒有成交"] for c, w, st in fr["blocked"]],
                "deferred_sells": [[c, round(w, 6), "收盤跌停" if st == "down" else "當天沒有成交"] for c, w, st in fr["deferred"]],
                "mid_period_sales": [[lt["code"], days[lt["sold_day"]], {"stop": "停損", "deferred": "順延賣出",
                                                                        "stale": "過期價結清"}[lt["why"]]]
                                     for lt in fr["lots"] if lt["sold"]],
                "stop_triggered_unsold": [lt["code"] for lt in fr["lots"] if lt["trig_day"] is not None and not lt["sold"]],
                "buys_scaled_down": fr["scaled"],
            },
        }

    if ledger is None:
        if not live.get("ready"):
            raise RuntimeError(f"路線 C 尚無可用訊號期：{live.get('error')}")
        ck, reb = str(live["ym"]), str(live["entry_day"])
        mid = as_of > reb
        cyc = _monthly_cycle(store, live, as_of, spec=spec, prev_end={}, joined_mid_cycle=mid, timing_enter_flat_at=as_of)
        ledger = {
            "mode": "PAPER_MOCK_ONLY",
            "spec": spec,
            "freeze_manifest": cur_manifest,
            "created_at": dt.datetime.now().isoformat(timespec="seconds"),
            "nav": dict.fromkeys(books, NAV_START),
            "cycle": cyc,
            "history": [],
            "deviation_log": [],
            "events": [f"{as_of} 建帳：{ck} 排定成交日 {reb}，" + ("中途加入，以建帳日收盤判斷能不能成交" if mid else "於排定成交日進場")],
        }
        if mid:
            append_deviation(ledger, date=as_of, kind="joined_mid_cycle",
                             detail=f"{ck} 排定成交日為 {reb}，於 {as_of} 中途建帳並以當日收盤進場", dedupe_key=f"mid|{ck}")
        log(f"[路線 C 紙上追蹤] 建帳 {as_of}｜{ck}｜" + "、".join(
            f"{_strategy_name(s)} 目標 {len(cyc['targets'].get(s) or {})} 檔" for s in strats if s not in timing_ids))
    else:
        fz = ledger.get("freeze_manifest")
        if isinstance(fz, dict) and fz.get("code_sha256") and fz["code_sha256"] != cur_manifest["code_sha256"]:
            append_deviation(
                ledger, date=as_of, kind="code_hash_changed",
                detail=f"程式檔雜湊由 {fz['code_sha256'][:12]} 變為 {cur_manifest['code_sha256'][:12]}（rules_hash 未變）",
                dedupe_key=f"code|{fz['code_sha256'][:16]}->{cur_manifest['code_sha256'][:16]}")
        cyc = ledger["cycle"]
        last = (ledger.get("last_mark") or {}).get("date")
        if last in day_i and xi - day_i[last] > 1:
            append_deviation(
                ledger, date=as_of, kind="missed_daily_run",
                detail=(f"{last} 之後到 {as_of} 之間有 {xi - day_i[last] - 1} 個交易日沒有執行；"
                        "這幾天的停損與擇時切換是事後依當天收盤補算的"),
                dedupe_key=f"missed|{last}|{as_of}")
        cur_ck = str(live["ym"]) if live.get("ready") else None
        if cur_ck and cur_ck > cyc["q_sig"] and as_of > cyc["entry_date"]:
            reb = str(live["entry_day"])
            rec: dict[str, Any] = {"q_sig": cyc["q_sig"], "entry_date": cyc["entry_date"], "exit_date": as_of,
                                   "joined_mid_cycle": cyc.get("joined_mid_cycle", False),
                                   "late_rebalance": cyc.get("late_rebalance", False), "books": {}}
            new_prev: dict[str, dict[str, float]] = {}
            for s in strats:
                r = _book(cyc, s, final=True)
                new_prev[s] = r["end_weights"]
                ledger["nav"][s] = round(ledger["nav"][s] * (1.0 + r["net_pct"] / 100.0), 2)
                rec["books"][s] = {"gross_pct": r["gross_pct"], "cost_pct": r["cost_pct"], "net_pct": r["net_pct"],
                                   "n": r["n"], "n_stale": r["n_stale"], "nav": ledger["nav"][s], "exec": r["exec"]}
            for b in benches:
                m = mark_book(store, cyc["positions"].get(b, {}), as_of)
                ledger["nav"][b] = round(ledger["nav"][b] * (1.0 + m["ret_pct"] / 100.0), 2)
                rec["books"][b] = {"gross_pct": m["ret_pct"], "cost_pct": 0.0, "net_pct": m["ret_pct"], "n": m["n"],
                                   "n_stale": m["n_stale"], "nav": ledger["nav"][b]}
                if m["stale"]:
                    append_deviation(ledger, date=as_of, kind="stale_price",
                                     detail=f"結算 {cyc['q_sig']} 時 {b} 的收盤價過期",
                                     dedupe_key=f"stale_settle|{cyc['q_sig']}|{b}")
            rec["min_trl_vs_0050"] = {s: compute_book_mintrl([*ledger["history"], rec], s, hold="1M") for s in strats}
            ledger["history"].append(rec)
            ledger["cycle"] = _monthly_cycle(store, live, as_of, spec=spec, prev_end=new_prev, joined_mid_cycle=False,
                                             timing_enter_flat_at=None)
            if as_of > reb:  # 每一次比排定成交日晚換股都記（不只建帳那一次）
                append_deviation(ledger, date=as_of, kind="late_rebalance",
                                 detail=f"{cur_ck} 排定成交日為 {reb}，實際在 {as_of} 收盤才換股", dedupe_key=f"late|{cur_ck}")
            ledger["events"].append(f"{as_of} 結算 {cyc['q_sig']} 並換成 {cur_ck}（排定成交日 {reb}）")
            log(f"[路線 C 紙上追蹤] 結算 {cyc['q_sig']}：" + "；".join(f"{b} {rec['books'][b]['net_pct']}%" for b in books))
        elif not live.get("ready") or live.get("pending"):
            note = live.get("pending") or live.get("error")
            if note:
                if not ledger["events"] or note not in ledger["events"][-1]:
                    ledger["events"].append(f"{as_of} 沿用上一期持股：{note}")
                append_deviation(ledger, date=as_of, kind="carry_over_pending", detail=f"沿用 {cyc['q_sig']} 持股：{note}",
                                 dedupe_key=f"pending|{cyc['q_sig']}|{note}")

    cyc = ledger["cycle"]
    marks: dict[str, Any] = {}
    exec_now: dict[str, Any] = {}
    for s in strats:
        r = _book(cyc, s, final=False)
        marks[s] = {"ret_pct": r["net_pct"], "n": r["n"], "n_stale": r["n_stale"],
                    "nav_est": round(ledger["nav"][s] * (1.0 + r["net_pct"] / 100.0), 2)}
        exec_now[s] = r["exec"]
    for b in benches:
        m = mark_book(store, cyc["positions"].get(b, {}), as_of)
        marks[b] = {"ret_pct": m["ret_pct"], "n": m["n"], "n_stale": m["n_stale"],
                    "nav_est": round(ledger["nav"][b] * (1.0 + m["ret_pct"] / 100.0), 2)}
    ledger["last_mark"] = {"date": as_of, "books": marks, "exec": exec_now}
    ledger["events"] = ledger["events"][-50:]
    return ledger


def step_route_c(
    store: Store,
    ledger: dict[str, Any] | None,
    *,
    today: dt.date,
    spec: dict[str, Any] = SPEC,
    picks_fn: Callable[..., dict[str, Any]] | None = None,
    code_files: Sequence[Path] | None = None,
    log=print,
) -> dict[str, Any]:
    """每日一步：建帳、換季（或換月）結算＋換股，或只做每日市值估算。同一天重跑結果不變（冪等）。"""
    as_of = _last_market_date(store, today.isoformat())
    if as_of is None:
        raise RuntimeError("market_quotes 沒有任何收盤價，路線 C 無法估值")
    if ledger is not None and ledger.get("spec", {}).get("rules_hash") != spec["rules_hash"]:
        raise RuntimeError("路線 C 帳本的規則雜湊與程式不同：規則改了要換 spec_id 另開帳本，不能接著記")
    if ledger is not None:
        dev_chk = verify_deviation_log(ledger)
        if not dev_chk["ok"]:
            raise RuntimeError("路線 C 帳本的偏離日誌雜湊鏈損毀（只增不改）：" + "；".join(dev_chk["problems"]))

    hold = str(spec.get("hold") or "1Q")
    if hold == "1M":
        return _step_monthly(store, ledger, as_of=as_of, spec=spec, picks_fn=picks_fn, code_files=code_files, log=log)
    strats = tuple(spec.get("strategies") or STRATEGIES)
    books = _books_for(spec)
    if picks_fn is None:
        picks_fn = live_picks

    cur_manifest = compute_freeze_manifest(store, spec, code_files=code_files)
    live = picks_fn(store, strategies=strats)

    if ledger is None:
        if not live.get("ready"):
            raise RuntimeError(f"路線 C 尚無可用訊號期：{live.get('error')}")
        reb = _rebalance_date_of(live, hold)
        ck = _cycle_key(live, hold)
        mid = as_of > reb
        cyc = _new_cycle(store, live, as_of, joined_mid_cycle=mid, spec=spec)
        init_nav = dict.fromkeys(books, NAV_START)
        ledger = {
            "mode": "PAPER_MOCK_ONLY",
            "spec": spec,
            "freeze_manifest": cur_manifest,
            "created_at": dt.datetime.now().isoformat(timespec="seconds"),
            "nav": init_nav,
            "cycle": cyc,
            "history": [],
            "deviation_log": [],
            "events": [f"{as_of} 建帳：{ck} 換股日 {reb}，"
                       + ("中途加入，進場價用建帳日收盤" if mid else "於換股日進場")],
        }
        if mid:
            append_deviation(
                ledger, date=as_of, kind="joined_mid_cycle",
                detail=f"{ck} 法定換股日為 {reb}，於 {as_of} 中途建帳並以當日收盤價進場",
                dedupe_key=f"mid|{ck}",
            )
        for s, sk in (cyc.get("skipped_no_price") or {}).items():
            append_deviation(
                ledger, date=as_of, kind="skipped_no_price",
                detail=f"{ck} 建倉時 {s} 缺近期收盤價略過：{','.join(sk)}",
                dedupe_key=f"skip|{ck}|{s}",
            )
        log(f"[路線 C 紙上追蹤] 建帳 {as_of}｜{ck}｜"
            + "、".join(f"{_strategy_name(s)} {len(ledger['cycle']['positions'][s])} 檔" for s in strats))
    else:
        fz = ledger.get("freeze_manifest")
        if not isinstance(fz, dict):
            # 建帳時沒有凍結紀錄的舊帳本（v1）：第一次用新版程式推進時補記一次程式雜湊當基準。
            # 只新增 code_baseline 這個欄位，既有欄位與 rules_hash 都不動；之後以它為基準偵測程式變動。
            if not isinstance(ledger.get("code_baseline"), dict):
                ledger["code_baseline"] = {
                    "recorded_at": today.isoformat(),
                    "as_of": as_of,
                    "code_files": cur_manifest["code_files"],
                    "code_sha256": cur_manifest["code_sha256"],
                    "note": "建帳時沒有記錄程式雜湊，這是事後補記的基準；建帳到補記之間的程式變動沒有紀錄",
                }
            fz = ledger["code_baseline"]
        if isinstance(fz, dict) and fz.get("code_sha256") and fz["code_sha256"] != cur_manifest["code_sha256"]:
            append_deviation(
                ledger, date=as_of, kind="code_hash_changed",
                detail=f"程式檔雜湊由 {fz['code_sha256'][:12]} 變為 {cur_manifest['code_sha256'][:12]}（rules_hash 未變）",
                dedupe_key=f"code|{fz['code_sha256'][:16]}->{cur_manifest['code_sha256'][:16]}",
            )
        cyc = ledger["cycle"]
        cur_ck = _cycle_key(live, hold) if live.get("ready") else None
        reb = _rebalance_date_of(live, hold) if live.get("ready") else ""
        # 年頻持有（1Y）只在 Q4 訊號季換股；季頻與月頻每當新訊號期 > 目前持有期即結算換股
        rebalance_due = bool(
            cur_ck and cur_ck != cyc["q_sig"] and cur_ck > cyc["q_sig"] and as_of > cyc["entry_date"]
            and (hold != "1Y" or cur_ck.endswith("Q4"))
        )
        if rebalance_due and cur_ck is not None:
            next_cyc = _new_cycle(store, live, as_of, joined_mid_cycle=False, spec=spec)
            rec: dict[str, Any] = {
                "q_sig": cyc["q_sig"],
                "entry_date": cyc["entry_date"],
                "exit_date": as_of,
                "joined_mid_cycle": cyc.get("joined_mid_cycle", False),
                "books": {},
            }
            for b in books:
                m = mark_book(store, cyc["positions"].get(b, {}), as_of)
                if b not in strats:
                    cost = 0.0
                else:
                    cost = float(spec.get("roundtrip_cost_pct", DEFAULT_ROUNDTRIP_COST_PCT)) if m["n"] > 0 else 0.0
                net = round(m["ret_pct"] - cost, 4)
                ledger["nav"][b] = round(ledger["nav"][b] * (1.0 + net / 100.0), 2)
                rec["books"][b] = {
                    "gross_pct": m["ret_pct"],
                    "cost_pct": round(cost, 4),
                    "net_pct": net,
                    "n": m["n"],
                    "n_stale": m["n_stale"],
                    "nav": ledger["nav"][b],
                }
                if m["stale"]:
                    append_deviation(
                        ledger, date=as_of, kind="stale_price",
                        detail=f"結算 {cyc['q_sig']} 時 {b} 有 {m['n_stale']} 檔收盤價過期：{','.join(m['stale'])}",
                        dedupe_key=f"stale_settle|{cyc['q_sig']}|{b}|{','.join(m['stale'])}",
                    )
            next_hist = [*ledger["history"], rec]
            rec["min_trl_vs_0050"] = {
                s: compute_book_mintrl(next_hist, s, hold=hold) for s in strats
            }
            ledger["history"].append(rec)
            ledger["cycle"] = next_cyc
            for s, sk in (next_cyc.get("skipped_no_price") or {}).items():
                append_deviation(
                    ledger, date=as_of, kind="skipped_no_price",
                    detail=f"{cur_ck} 換股時 {s} 缺近期收盤價略過：{','.join(sk)}",
                    dedupe_key=f"skip|{cur_ck}|{s}",
                )
            ledger["events"].append(f"{as_of} 結算 {cyc['q_sig']} 並換成 {cur_ck}（換股日 {reb}）")
            log(f"[路線 C 紙上追蹤] 結算 {cyc['q_sig']}：" + "；".join(
                f"{b} {rec['books'][b]['net_pct']}%" for b in books))
        elif not live.get("ready") or live.get("pending"):
            note = live.get("pending") or live.get("error")
            if note:
                if not ledger["events"] or note not in ledger["events"][-1]:
                    ledger["events"].append(f"{as_of} 沿用上一期持股：{note}")
                append_deviation(
                    ledger, date=as_of, kind="carry_over_pending",
                    detail=f"沿用 {cyc['q_sig']} 持股：{note}",
                    dedupe_key=f"pending|{cyc['q_sig']}|{note}",
                )

    # 每日市值估算（不寫進結算歷史）
    cyc = ledger["cycle"]
    marks = {}
    for b in books:
        m = mark_book(store, cyc["positions"].get(b, {}), as_of)
        marks[b] = {
            "ret_pct": m["ret_pct"],
            "n": m["n"],
            "n_stale": m["n_stale"],
            "nav_est": round(ledger["nav"][b] * (1.0 + m["ret_pct"] / 100.0), 2),
        }
        if m["stale"] and "deviation_log" in ledger:
            append_deviation(
                ledger, date=as_of, kind="stale_price",
                detail=f"持有 {cyc['q_sig']} 期間 {b} 有 {m['n_stale']} 檔收盤價過期：{','.join(m['stale'])}",
                dedupe_key=f"stale_mark|{cyc['q_sig']}|{b}|{','.join(m['stale'])}",
            )
    ledger["last_mark"] = {"date": as_of, "books": marks}
    ledger["events"] = ledger["events"][-50:]
    return ledger


def summarize_route_c(ledger: dict[str, Any] | None) -> dict[str, Any] | None:
    """狀態摘要：每本帳的估計淨值、自建帳以來報酬、對 0050／正 2 差距、MinTRL 與偏離日誌狀態。"""
    if not ledger:
        return None
    spec = ledger.get("spec") or SPEC
    hold = str(spec.get("hold") or "1Q")
    strats = tuple(spec.get("strategies") or STRATEGIES)
    benches = tuple(spec.get("benchmarks") or BENCHES)
    lm = ledger.get("last_mark") or {}
    books = lm.get("books") or {}
    hist = ledger.get("history") or []
    dev_chk = verify_deviation_log(ledger)
    fz = ledger.get("freeze_manifest")
    out: dict[str, Any] = {
        "spec_id": spec["spec_id"],
        "hold": hold,
        "as_of": lm.get("date"),
        "cycle_q_sig": ledger["cycle"]["q_sig"],
        "cycle_entry_date": ledger["cycle"]["entry_date"],
        "settled_cycles": len(hist),
        "manifest_sha256": fz.get("manifest_sha256") if isinstance(fz, dict) else None,
        "deviations": {"count": dev_chk["count"], "chain_ok": dev_chk["ok"]},
        "books": {},
    }
    for b, m in books.items():
        since = round((m["nav_est"] / NAV_START - 1.0) * 100.0, 2)
        out["books"][b] = {
            "name": _strategy_name(b) if b in strats else b,
            "nav_est": m["nav_est"],
            "since_start_pct": since,
            "positions": m["n"],
        }
    for s in strats:
        if s in out["books"]:
            for b in benches:
                if b in out["books"]:
                    out["books"][s][f"vs_{b}_pp"] = round(
                        out["books"][s]["since_start_pct"] - out["books"][b]["since_start_pct"], 2
                    )
            out["books"][s]["min_trl_vs_0050"] = compute_book_mintrl(hist, s, hold=hold)
    return out


def run_route_c(
    store: Store,
    *,
    today: dt.date,
    ledger_path: Path = ROUTE_C_LEDGER,
    spec: dict[str, Any] = SPEC,
    picks_fn: Callable[..., dict[str, Any]] | None = None,
    log=print,
) -> dict[str, Any]:
    existing = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else None
    updated = step_route_c(store, existing, today=today, spec=spec, picks_fn=picks_fn, log=log)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = ledger_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(updated, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(ledger_path)
    sm = summarize_route_c(updated) or {}
    log(f"[路線 C 紙上追蹤 {sm.get('spec_id')}] " + f"{sm.get('as_of')}｜持有 {sm.get('cycle_q_sig')} 選股｜" + "；".join(
        f"{v['name']} {v['since_start_pct']}%" for v in (sm.get("books") or {}).values()))
    return {"ok": True, "summary": sm}
