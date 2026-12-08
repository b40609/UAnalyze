"""美股雙引擎三軌獨立本地紙上模擬追蹤調度器（純 Mock PAPER_MOCK_ONLY，完全隔離台股 market.db 與台股排程）。

同步記帳三軌獨立紙上模擬帳本（落盤於 private/data/paper_ledgers/us_dual_engine_ledger.json），同期對照 SPY 與 QQQ 含息買進持有基準：
1. 防守腿（日頻，SPY OHLC）：Rob Carver 四速連續 EWMAC × 16% 波動目標 ＋ Quantitativo IBS < 0.15 正交合體（1.0x 無槓桿，
   嚴格 T 日收盤條件 → T+1 還原開盤模擬成交 ＋ 單邊 5 bps 摩擦成本 ＋ 閒置現金短債年化息 2.5%）。
2. 進攻腿 A（月頻 21 交易日，NDX 與 SOX 現行 PIT 成分池）：Alpha Architect 兩階段 FIP × Stage 2 Top-10
   （單檔權重上限 15% 內生降倉，嚴格 T 日收盤條件 → T+1 還原開盤模擬成交 ＋ 單邊 10 bps 摩擦成本 ＋ 非調倉日真實權重漂移）。
3. 進攻腿 B（月頻 21 交易日，NDX 與 SOX 現行 PIT 成分池）：加權 RS（3/6/9/12M）× Stage 2 Top-10
   （單檔權重上限 15% 內生降倉，嚴格 T 日收盤條件 → T+1 還原開盤模擬成交 ＋ 單邊 10 bps 摩擦成本 ＋ 非調倉日真實權重漂移）。

日常更新僅透過免金鑰 Yahoo Finance（經 PublicHttp 白名單與節流）增量抓取 SPY、QQQ 與現行在榜 NDX / SOX 成分股，
零費用且零消耗 Tiingo 免費月配額；同日重跑完全冪等，跨日補跑依 SPY 交易日曆逐日確定性推進。

資料就緒閘門（只在有同步的排程路徑生效，不改任何策略規則）：同步後若某個待記帳交易日有代號「前一交易日有報價、當日卻缺報價」
（Yahoo 限流、連線中斷或個別代號資料晚到），帳本只推進到資料齊全的最後一天，其餘留給下一次排程補跑；
同一個交易日最多等 MAX_DATA_WAIT_RUNS 個排程日，超過就視為來源本身沒有資料（停牌、下市），照原規則記帳並留下偏離紀錄。

用法（於 uanalyze-mcp/ 執行）：
  python -X utf8 -m holdings.us_paper_runner              # 增量同步現行美股與 ETF 日 K 並推進三軌紙上帳本
  python -X utf8 -m holdings.us_paper_runner --no-sync    # 零網路，僅以本機 us_market.db 現有資料推進或檢視
  python -X utf8 -m holdings.us_paper_runner --status     # 零網路唯讀顯示三軌最新紙上帳本與期望值檢核摘要
  python -X utf8 -m holdings.us_paper_runner --status --json
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import sqlite3
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from public_data import PublicDataError, PublicHttp

from . import us_strategies as _us
from . import us_universe as _uu
from .stat_guard import build_negative_expectancy_alert, evaluate_return_series
from .trial_ledger import GENESIS_HASH, params_hash

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
DEFAULT_US_LEDGER = REPO / "private" / "data" / "paper_ledgers" / "us_dual_engine_ledger.json"

INITIAL_CASH_USD = 100_000.0
CASH_RF_ANNUAL = 0.025
REBAL_EVERY_DAYS = 21
TOP_N = 10
MAX_SINGLE_WEIGHT = 0.15
MAX_STALE_TRADING_DAYS = 10
TERMINAL_HAIRCUT = 0.10
# 資料就緒閘門：同一個待記帳交易日最多等幾個排程日（同一天重跑只算一次）；等待期間帳本一個位元都不動，
# 之後補跑與逐日跑結果相同，所以等待不影響帳本內容，只影響多晚看到。超過就視為來源本身沒有資料，照原規則記帳。
MAX_DATA_WAIT_RUNS = 3
_PRICE_ROW_OK = "source IN ('tiingo','yahoo') AND close > 0 AND adj_close > 0"

TRACK_DEFENSIVE = "defensive_spy_carver_ibs"
TRACK_OFFENSIVE_FIP = "offensive_ndx_sox_fip_stage2"
TRACK_OFFENSIVE_RS = "offensive_ndx_sox_rs_stage2"

SPEC_US_DUAL_ENGINE: dict[str, Any] = {
    "spec_id": "US_DUAL_ENGINE_V1",
    "frozen_at": "2026-12-08",
    "mode": "PAPER_MOCK_ONLY",
    "initial_cash_usd": INITIAL_CASH_USD,
    "cash_rf_annual": CASH_RF_ANNUAL,
    "expectancy_discount": 0.70,
    "min_oos_months": 6,
    "benchmarks": ["SPY", "QQQ"],
    "universe_indexes": ["NDX", "SOX"],
    "tracks": {
        TRACK_DEFENSIVE: {
            "label": "防守腿（日頻 SPY：Carver 四速 EWMAC × 16% 波動目標 ＋ Quantitativo IBS < 0.15，上限 1.0x）",
            "cadence": "daily",
            "execution": "t1_open",
            "cost_bps_one_way": 5.0,
            "target_vol": 0.16,
            "max_leverage": 1.0,
            "inertia_band": 0.10,
            "ibs_sma_len": 200,
            "ibs_entry_max": 0.15,
            "ibs_max_hold_days": 5,
        },
        TRACK_OFFENSIVE_FIP: {
            "label": "進攻腿 A（月頻 21D NDX∪SOX：Alpha Architect 兩階段 FIP × Stage 2 Top-10，單檔權重上限 15%）",
            "cadence": "monthly_21d",
            "execution": "t1_open",
            "cost_bps_one_way": 10.0,
            "rebal_every_days": REBAL_EVERY_DAYS,
            "top_n": TOP_N,
            "max_single_weight": MAX_SINGLE_WEIGHT,
            "use_fip_quality": True,
            "require_stage2": True,
        },
        TRACK_OFFENSIVE_RS: {
            "label": "進攻腿 B（月頻 21D NDX∪SOX：加權 RS × Stage 2 Top-10，單檔權重上限 15%）",
            "cadence": "monthly_21d",
            "execution": "t1_open",
            "cost_bps_one_way": 10.0,
            "rebal_every_days": REBAL_EVERY_DAYS,
            "top_n": TOP_N,
            "max_single_weight": MAX_SINGLE_WEIGHT,
            "use_fip_quality": False,
            "require_stage2": True,
        },
    },
}
SPEC_US_DUAL_ENGINE["rules_hash"] = params_hash(SPEC_US_DUAL_ENGINE)

DISCLAIMER = (
    "※ 客觀免責聲明：本系統輸出僅屬公開資料之量化模型紀錄與本地紙上模擬帳本（PAPER_MOCK_ONLY），"
    "絕不觸發任何實盤委託，亦不構成對任何有價證券或 ETF 之投資建議。"
)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _file_lf_sha256(path: Path) -> str:
    raw = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(raw).hexdigest()


def compute_us_freeze_manifest(conn: sqlite3.Connection) -> dict[str, Any]:
    """計算美股雙引擎帳本之規格雜湊、核心模組程式碼 SHA-256 與 us_prices 資料指紋。"""
    code_targets = (
        HERE / "us_paper_runner.py",
        HERE / "us_strategies.py",
        HERE / "us_universe.py",
    )
    file_hashes = {p.name: _file_lf_sha256(p) for p in code_targets if p.exists()}
    pr_row = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(d), MAX(d) FROM us_prices"
    ).fetchone()
    data_fp = f"us_prices:{pr_row[0]}:{pr_row[1]}:{pr_row[2]}:{pr_row[3]}"
    spec_sha = _sha256_text(_canonical_json(SPEC_US_DUAL_ENGINE))
    code_sha = _sha256_text(_canonical_json(file_hashes))
    return {
        "spec_id": SPEC_US_DUAL_ENGINE["spec_id"],
        "rules_hash": SPEC_US_DUAL_ENGINE["rules_hash"],
        "spec_sha256": spec_sha,
        "code_sha256": code_sha,
        "code_files": file_hashes,
        "data_fingerprint": data_fp,
    }


def _append_deviation(ledger: dict[str, Any], date_str: str, kind: str, detail: str) -> None:
    log_list = ledger.setdefault("deviation_log", [])
    for existing in log_list:
        if existing.get("date") == date_str and existing.get("kind") == kind and existing.get("detail") == detail:
            return
    prev_h = log_list[-1]["entry_hash"] if log_list else GENESIS_HASH
    payload = {"date": date_str, "kind": kind, "detail": detail, "prev_hash": prev_h}
    payload["entry_hash"] = _sha256_text(_canonical_json(payload))
    log_list.append(payload)


def verify_deviation_chain(ledger: dict[str, Any]) -> bool:
    """驗證只增不改偏離日誌之 SHA-256 雜湊鏈完整性。

    抓得到：改寫任一筆、刪除或調換中間任一筆。抓不到：從尾端刪掉最後幾筆或整個清空（雜湊鏈沒有外部錨點）。
    """
    prev_h = GENESIS_HASH
    for entry in ledger.get("deviation_log") or []:
        if not isinstance(entry, dict) or entry.get("prev_hash") != prev_h:
            return False
        check_obj = {k: v for k, v in entry.items() if k != "entry_hash"}
        if _sha256_text(_canonical_json(check_obj)) != entry.get("entry_hash"):
            return False
        prev_h = str(entry["entry_hash"])
    return True


def _build_bar_lookup(bars: _us.PriceBars) -> dict[str, tuple[float, float]]:
    """回傳 date -> (adj_open, adj_close) 快速索引。"""
    opens = bars.opens if bars.opens is not None else bars.closes
    return {
        d: (float(op), float(cl))
        for d, op, cl in zip(bars.dates, opens, bars.closes, strict=True)
    }


def _new_track_state(
    track_id: str,
    spec_track: dict[str, Any],
    start_date: str,
    initial_cash: float,
    first_targets: dict[str, float],
    first_reason: str,
) -> dict[str, Any]:
    """於建帳首日收盤以 100% 現金建帳並掛出次一交易日開盤待執行模擬單（零 T+0 收盤偷價）。"""
    clean_targets = {k: round(float(v), 6) for k, v in sorted(first_targets.items()) if float(v) > 1e-6}
    return {
        "track_id": track_id,
        "label": spec_track["label"],
        "cadence": spec_track["cadence"],
        "cost_bps_one_way": float(spec_track["cost_bps_one_way"]),
        "initial_cash_usd": round(initial_cash, 2),
        "start_date": start_date,
        "last_date": start_date,
        "trading_days_since_rebal": 0,
        "cash_usd": round(initial_cash, 6),
        "positions": {},
        "last_priced_dates": {},
        "missing_streaks": {},
        "nav_usd": round(initial_cash, 2),
        "ret_pct": 0.0,
        "exposure_pct": 0.0,
        "total_fees_usd": 0.0,
        "total_interest_usd": 0.0,
        "last_targets": clean_targets,
        "pending_order": {
            "signal_date": start_date,
            "targets": clean_targets,
            "reason": first_reason,
        },
        "trades": [],
        "history": [
            {
                "date": start_date,
                "nav_usd": round(initial_cash, 2),
                "ret_pct": 0.0,
                "exposure_pct": 0.0,
                "holding_count": 0,
                "bm_spy_ret_pct": 0.0,
                "bm_qqq_ret_pct": 0.0,
            }
        ],
    }


def _step_track_one_day(
    track: dict[str, Any],
    date_str: str,
    price_lookups: dict[str, dict[str, tuple[float, float]]],
    *,
    bm_spy_ret_pct: float,
    bm_qqq_ret_pct: float,
    eod_new_targets: dict[str, float] | None,
    eod_reason: str | None,
    cash_rf_annual: float = CASH_RF_ANNUAL,
) -> list[tuple[str, str]]:
    """推進單一軌道一個美股交易日（尺度不變市值比值帳：對拆股與除息整段重刷 100% 免疫）。

    positions 儲存各持倉於前次結算收盤之美元市值（USD），last_priced_dates 記錄對應之最後有效報價日期 d_ref；
    每次推進皆以當次同一批 DB 快照內之價格比值（p_open(d)/p_close(d_ref)、p_close(d)/p_open(d) 或 p_close(d)/p_close(d_ref)）更新市值。
    """
    deviations: list[tuple[str, str]] = []
    d_cash = cash_rf_annual / 252.0
    cost_rate = float(track["cost_bps_one_way"]) / 10000.0
    cash = float(track["cash_usd"])
    prev_track_date = str(track.get("last_date") or date_str)
    positions: dict[str, float] = {
        k: float(v) for k, v in (track.get("positions") or {}).items() if float(v) > 1e-9
    }
    last_dates: dict[str, str] = {
        k: str(v) for k, v in (track.get("last_priced_dates") or {}).items() if k in positions and v
    }
    for sym in positions:
        last_dates.setdefault(sym, prev_track_date)
    streaks: dict[str, int] = {k: int(v) for k, v in (track.get("missing_streaks") or {}).items() if k in positions}
    total_fees = float(track.get("total_fees_usd") or 0.0)
    total_interest = float(track.get("total_interest_usd") or 0.0)

    def _bar_on(sym: str, d_key: str) -> tuple[float, float] | None:
        lk = price_lookups.get(sym)
        bar = lk.get(d_key) if lk is not None else None
        if bar is not None and bar[0] > 0 and bar[1] > 0:
            return bar[0], bar[1]
        return None

    def _ref_close(sym: str) -> float | None:
        d_ref = last_dates.get(sym)
        if not d_ref:
            return None
        b_ref = _bar_on(sym, d_ref)
        if b_ref is not None:
            return b_ref[1]
        lk = price_lookups.get(sym)
        if not lk:
            return None
        earlier = [dk for dk in lk if dk <= d_ref and lk[dk][1] > 0]
        return lk[max(earlier)][1] if earlier else None

    def _handle_missing_day(sym: str, held_val: float) -> float | None:
        nonlocal cash, total_fees
        st_cnt = streaks.get(sym, 0) + 1
        streaks[sym] = st_cnt
        if st_cnt > MAX_STALE_TRADING_DAYS:
            liq_val = held_val * max(0.0, 1.0 - TERMINAL_HAIRCUT - cost_rate)
            fee_liq = held_val * cost_rate
            cash += liq_val
            total_fees += fee_liq
            streaks.pop(sym, None)
            last_dates.pop(sym, None)
            deviations.append(
                (
                    "stale_delist_liquidation",
                    f"{track['track_id']} 標的 {sym} 連續缺價逾 {MAX_STALE_TRADING_DAYS} 交易日，按終端折價模擬結清",
                )
            )
            return None
        return held_val

    new_positions: dict[str, float] = {}
    pending = track.get("pending_order")
    if isinstance(pending, dict):
        # 1) 隔夜半日現金利息
        ov_int = cash * (d_cash * 0.5)
        cash += ov_int

        # 2) 既有持倉由 d_ref 收盤按同一批 DB 還原價比值推進至今日開盤
        open_vals: dict[str, float] = {}
        tradable_held: set[str] = set()
        today_bars: dict[str, tuple[float, float]] = {}
        for sym, v_prev in positions.items():
            b_now = _bar_on(sym, date_str)
            p_ref = _ref_close(sym)
            if b_now is not None and p_ref is not None and p_ref > 0:
                today_bars[sym] = b_now
                tradable_held.add(sym)
                open_vals[sym] = v_prev * (b_now[0] / p_ref)
            else:
                open_vals[sym] = v_prev
        nav_open = cash + sum(open_vals.values())

        raw_targets: dict[str, float] = {
            str(k).upper(): float(v)
            for k, v in (pending.get("targets") or {}).items()
            if float(v) > 1e-6
        }
        valid_targets: dict[str, float] = {}
        for sym, tw in sorted(raw_targets.items()):
            b_now = today_bars.get(sym) or _bar_on(sym, date_str)
            if b_now is not None:
                today_bars[sym] = b_now
                valid_targets[sym] = tw
            else:
                deviations.append(
                    ("missing_entry_price", f"{track['track_id']} 標的 {sym} 於 {date_str} 缺開盤報價，該筆保留為現金")
                )

        deltas: dict[str, float] = {}
        for sym in sorted(set(positions) | set(valid_targets)):
            if sym in positions and sym not in tradable_held:
                # 當日無報價之既有部位暫不成交，待恢復報價或超過停牌上限處理
                continue
            tgt_val = nav_open * valid_targets.get(sym, 0.0)
            cur_val = open_vals.get(sym, 0.0)
            deltas[sym] = tgt_val - cur_val

        post_open_vals: dict[str, float] = dict(open_vals)

        # 先執行縮減部位釋放現金
        sell_fee_sum = 0.0
        traded_notional = 0.0
        for sym, dv in deltas.items():
            if dv >= -1e-6:
                continue
            sell_amt = min(post_open_vals.get(sym, 0.0), -dv)
            fee = sell_amt * cost_rate
            cash += sell_amt - fee
            sell_fee_sum += fee
            traded_notional += sell_amt
            rem_val = post_open_vals.get(sym, 0.0) - sell_amt
            if valid_targets.get(sym, 0.0) <= 1e-9 or rem_val <= 1e-9:
                post_open_vals.pop(sym, None)
                streaks.pop(sym, None)
                last_dates.pop(sym, None)
            else:
                post_open_vals[sym] = rem_val

        # 再執行建立／擴增部位（嚴格防透支：cash >= 0）
        want_buy = sum(dv for dv in deltas.values() if dv > 1e-6)
        buy_scale = 1.0
        if want_buy * (1.0 + cost_rate) > cash and want_buy > 1e-6:
            buy_scale = max(0.0, cash / (want_buy * (1.0 + cost_rate)))

        buy_fee_sum = 0.0
        for sym, dv in deltas.items():
            if dv <= 1e-6 or buy_scale <= 0.0:
                continue
            buy_amt = dv * buy_scale
            fee = buy_amt * cost_rate
            cash -= buy_amt + fee
            buy_fee_sum += fee
            traded_notional += buy_amt
            post_open_vals[sym] = post_open_vals.get(sym, 0.0) + buy_amt

        if abs(cash) < 1e-6:
            cash = 0.0
        if cash < -1e-3:
            raise AssertionError(f"{track['track_id']} 紙上帳本現金異常為負：{cash}")

        # 3) 盤中半日現金利息與開盤至收盤市值推進
        in_int = cash * (d_cash * 0.5)
        cash += in_int
        total_interest += ov_int + in_int
        day_fee = sell_fee_sum + buy_fee_sum
        total_fees += day_fee

        for sym in sorted(post_open_vals):
            v_post = post_open_vals[sym]
            b_now = today_bars.get(sym)
            if b_now is not None and b_now[0] > 0 and b_now[1] > 0:
                new_positions[sym] = round(v_post * (b_now[1] / b_now[0]), 6)
                last_dates[sym] = date_str
                streaks[sym] = 0
            else:
                kept = _handle_missing_day(sym, v_post)
                if kept is not None:
                    new_positions[sym] = round(kept, 6)

        if traded_notional > 1e-2 or not raw_targets:
            trades = list(track.get("trades") or [])
            trades.append(
                {
                    "exec_date": date_str,
                    "signal_date": pending.get("signal_date"),
                    "reason": pending.get("reason"),
                    "traded_notional_usd": round(traded_notional, 2),
                    "fee_usd": round(day_fee, 2),
                    "targets_count": len(valid_targets),
                    "targets": valid_targets,
                }
            )
            track["trades"] = trades[-200:]
        track["pending_order"] = None
    else:
        day_int = cash * d_cash
        cash += day_int
        total_interest += day_int

        for sym in sorted(positions):
            v_prev = positions[sym]
            b_now = _bar_on(sym, date_str)
            p_ref = _ref_close(sym)
            if b_now is not None and p_ref is not None and p_ref > 0:
                new_positions[sym] = round(v_prev * (b_now[1] / p_ref), 6)
                last_dates[sym] = date_str
                streaks[sym] = 0
            else:
                kept = _handle_missing_day(sym, v_prev)
                if kept is not None:
                    new_positions[sym] = round(kept, 6)

    pos_val_close = sum(new_positions.values())

    nav_close = cash + pos_val_close
    init_c = float(track["initial_cash_usd"])
    ret_pct = (nav_close / init_c - 1.0) * 100.0 if init_c > 0 else 0.0
    exp_pct = (pos_val_close / nav_close) * 100.0 if nav_close > 1e-9 else 0.0

    if track["cadence"] == "monthly_21d":
        track["trading_days_since_rebal"] = int(track.get("trading_days_since_rebal") or 0) + 1

    if eod_new_targets is not None:
        clean_new = {k: round(float(v), 6) for k, v in sorted(eod_new_targets.items()) if float(v) > 1e-6}
        if track["cadence"] == "daily":
            prev_t = track.get("last_targets") or {}
            prev_w = sum(float(v) for v in prev_t.values())
            new_w = sum(clean_new.values())
            if abs(new_w - prev_w) > 1e-6 or set(clean_new) != set(prev_t):
                track["pending_order"] = {
                    "signal_date": date_str,
                    "targets": clean_new,
                    "reason": eod_reason or "日頻目標曝險調整條件觸發",
                }
                track["last_targets"] = clean_new
        else:
            track["pending_order"] = {
                "signal_date": date_str,
                "targets": clean_new,
                "reason": eod_reason or "滿 21 交易日月頻輪動條件觸發",
            }
            track["last_targets"] = clean_new
            track["trading_days_since_rebal"] = 0

    track.update(
        {
            "last_date": date_str,
            "cash_usd": round(cash, 6),
            "positions": new_positions,
            "last_priced_dates": {k: v for k, v in last_dates.items() if k in new_positions},
            "missing_streaks": {k: v for k, v in streaks.items() if k in new_positions and v > 0},
            "nav_usd": round(nav_close, 2),
            "ret_pct": round(ret_pct, 2),
            "exposure_pct": round(exp_pct, 2),
            "total_fees_usd": round(total_fees, 2),
            "total_interest_usd": round(total_interest, 2),
        }
    )
    hist = list(track.get("history") or [])
    hist.append(
        {
            "date": date_str,
            "nav_usd": round(nav_close, 2),
            "ret_pct": round(ret_pct, 2),
            "exposure_pct": round(exp_pct, 2),
            "holding_count": len(new_positions),
            "bm_spy_ret_pct": round(bm_spy_ret_pct, 2),
            "bm_qqq_ret_pct": round(bm_qqq_ret_pct, 2),
        }
    )
    track["history"] = hist[-2520:]
    return deviations


def evaluate_us_paper_expectancy(ledger: dict[str, Any] | None) -> dict[str, Any]:
    """零粉飾檢核美股三軌紙上帳本之非重疊月度（21 交易日）樣本數與統計顯著性（唯讀不寫帳本）。"""
    out: dict[str, Any] = {"tracks": {}, "alerts": []}
    if not isinstance(ledger, dict):
        return out
    tracks = ledger.get("tracks") or {}
    for tid, tr in tracks.items():
        if not isinstance(tr, dict):
            continue
        hist = tr.get("history") or []
        navs: list[float] = []
        spy_mults: list[float] = []
        for h in hist:
            if not isinstance(h, dict):
                continue
            nv = h.get("nav_usd")
            sr = h.get("bm_spy_ret_pct")
            if isinstance(nv, (int, float)) and math.isfinite(float(nv)) and float(nv) > 0:
                navs.append(float(nv))
                spy_r = float(sr) if isinstance(sr, (int, float)) and math.isfinite(float(sr)) else 0.0
                spy_mults.append(1.0 + spy_r / 100.0)
        m_rets = [round((navs[i] / navs[i - 21] - 1.0) * 100.0, 2) for i in range(21, len(navs), 21)]
        ex_rets = [
            round(((navs[i] / navs[i - 21]) - (spy_mults[i] / max(1e-9, spy_mults[i - 21]))) * 100.0, 2)
            for i in range(21, min(len(navs), len(spy_mults)), 21)
        ]
        sg = evaluate_return_series(m_rets, annualize_per_year=12.0, k_strategies=3)
        alert = build_negative_expectancy_alert(
            m_rets,
            excess_vs_0050_pct=ex_rets if ex_rets else None,
            label=f"美股紙上追蹤 {tid}",
            min_periods=4,
            is_net=True,
            benchmark_label="含息 SPY",
        )
        out["tracks"][tid] = {
            "trading_days": len(navs),
            "monthly_21d_periods": len(m_rets),
            "stat_guard": sg,
            "alert": alert,
        }
        if alert:
            out["alerts"].append(alert)
    return out


def summarize_us_ledger(ledger: dict[str, Any] | None) -> dict[str, Any]:
    """回傳無副作用之三軌紙上帳本狀態摘要與期望值稽核資訊。"""
    if not isinstance(ledger, dict):
        return {
            "initialized": False,
            "mode": "PAPER_MOCK_ONLY",
            "spec_id": SPEC_US_DUAL_ENGINE["spec_id"],
            "tracks": None,
            "expectancy_audit": evaluate_us_paper_expectancy(None),
            "disclaimer": DISCLAIMER,
        }
    tracks_summary: dict[str, Any] = {}
    for tid, tr in (ledger.get("tracks") or {}).items():
        hist = tr.get("history") or []
        latest_h = hist[-1] if hist else {}
        tracks_summary[tid] = {
            "label": tr.get("label"),
            "cadence": tr.get("cadence"),
            "start_date": tr.get("start_date"),
            "last_date": tr.get("last_date"),
            "nav_usd": tr.get("nav_usd"),
            "ret_pct": tr.get("ret_pct"),
            "bm_spy_ret_pct": latest_h.get("bm_spy_ret_pct", 0.0),
            "bm_qqq_ret_pct": latest_h.get("bm_qqq_ret_pct", 0.0),
            "exposure_pct": tr.get("exposure_pct"),
            "holding_count": len(tr.get("positions") or {}),
            "holdings": sorted((tr.get("positions") or {}).keys()),
            "trading_days_since_rebal": tr.get("trading_days_since_rebal"),
            "last_targets": tr.get("last_targets"),
            "pending_order": tr.get("pending_order"),
            "total_fees_usd": tr.get("total_fees_usd"),
            "total_interest_usd": tr.get("total_interest_usd"),
            "history_days": len(hist),
        }
    return {
        "initialized": True,
        "mode": ledger.get("mode", "PAPER_MOCK_ONLY"),
        "spec_id": (ledger.get("spec") or {}).get("spec_id"),
        "rules_hash": (ledger.get("spec") or {}).get("rules_hash"),
        "start_date": ledger.get("start_date"),
        "last_date": ledger.get("last_date"),
        "deviation_count": len(ledger.get("deviation_log") or []),
        "deviation_chain_valid": verify_deviation_chain(ledger),
        "tracks": tracks_summary,
        "expectancy_audit": evaluate_us_paper_expectancy(ledger),
        "disclaimer": DISCLAIMER,
    }


def step_us_dual_engine_ledger(
    conn: sqlite3.Connection,
    ledger: dict[str, Any] | None,
    *,
    as_of_date: str | None = None,
    initial_cash_usd: float = INITIAL_CASH_USD,
) -> dict[str, Any]:
    """純離線依 us_market.db 現有價格推進美股三軌紙上帳本（支援首次建帳、跨多日逐日補跑與同日重跑完全冪等）。"""
    spy_bars = _us.load_us_price_bars(conn, "SPY")
    qqq_bars = _us.load_us_price_bars(conn, "QQQ")
    if spy_bars is None or len(spy_bars.dates) < 260:
        n_spy = len(spy_bars.dates) if spy_bars is not None else 0
        return {
            "ok": False,
            "reason": f"us_prices 中 SPY 歷史日 K 不足 260 日（目前 {n_spy} 日），請先執行 us_universe --sync-yahoo",
            "ledger": ledger,
        }
    if qqq_bars is None or len(qqq_bars.dates) < 60:
        n_qqq = len(qqq_bars.dates) if qqq_bars is not None else 0
        return {
            "ok": False,
            "reason": f"us_prices 中 QQQ 歷史日 K 不足 60 日（目前 {n_qqq} 日），請先執行 us_universe --sync-yahoo",
            "ledger": ledger,
        }

    avail_dates = [d for d in spy_bars.dates if as_of_date is None or d <= as_of_date]
    if len(avail_dates) < 260:
        return {
            "ok": False,
            "reason": f"截至 {as_of_date} 之 SPY 可用交易日不足 260 日（目前 {len(avail_dates)} 日）",
            "ledger": ledger,
        }
    latest_d = avail_dates[-1]

    if ledger is not None:
        if not verify_deviation_chain(ledger):
            raise ValueError("美股紙上帳本 deviation_log 雜湊鏈校驗失敗，拒絕覆寫")
        prev_last = str(ledger.get("last_date") or "")
        if latest_d <= prev_last:
            return {
                "ok": True,
                "idempotent_noop": True,
                "as_of_date": prev_last,
                "days_advanced": 0,
                "ledger": ledger,
            }

    intervals, stock_bars = _us.load_pit_stock_data(conn, ("NDX", "SOX"))
    spy_combo_w = _us.weights_carver_ibs_combo(spy_bars, target_vol=0.16, max_leverage=1.0)
    spy_w_by_date = dict(zip(spy_bars.dates, spy_combo_w, strict=True))
    spy_lk = _build_bar_lookup(spy_bars)
    qqq_lk = _build_bar_lookup(qqq_bars)

    price_lookups: dict[str, dict[str, tuple[float, float]]] = {
        sym: _build_bar_lookup(b) for sym, b in stock_bars.items()
    }
    price_lookups["SPY"] = spy_lk
    price_lookups["QQQ"] = qqq_lk

    date_maps = {sym: {d: idx for idx, d in enumerate(b.dates)} for sym, b in stock_bars.items()}
    sma50_m = {sym: _us.calc_sma(b.closes, 50) for sym, b in stock_bars.items()}
    sma150_m = {sym: _us.calc_sma(b.closes, 150) for sym, b in stock_bars.items()}
    sma200_m = {sym: _us.calc_sma(b.closes, 200) for sym, b in stock_bars.items()}

    manifest_now = compute_us_freeze_manifest(conn)

    if ledger is None:
        w_def = round(float(spy_w_by_date.get(latest_d, 0.0)), 6)
        t_def = {"SPY": w_def} if w_def > 1e-6 else {}
        t_fip = _us.select_pit_rotation_targets(
            latest_d,
            intervals,
            stock_bars,
            top_n=TOP_N,
            use_fip_quality=True,
            require_stage2=True,
            max_single_weight=MAX_SINGLE_WEIGHT,
            date_maps=date_maps,
            sma50_m=sma50_m,
            sma150_m=sma150_m,
            sma200_m=sma200_m,
        )
        t_rs = _us.select_pit_rotation_targets(
            latest_d,
            intervals,
            stock_bars,
            top_n=TOP_N,
            use_fip_quality=False,
            require_stage2=True,
            max_single_weight=MAX_SINGLE_WEIGHT,
            date_maps=date_maps,
            sma50_m=sma50_m,
            sma150_m=sma150_m,
            sma200_m=sma200_m,
        )
        tracks_spec = SPEC_US_DUAL_ENGINE["tracks"]
        new_ledger: dict[str, Any] = {
            "mode": "PAPER_MOCK_ONLY",
            "spec": SPEC_US_DUAL_ENGINE,
            "freeze_manifest": manifest_now,
            "start_date": latest_d,
            "last_date": latest_d,
            "benchmark_multipliers": {
                "SPY": 1.0,
                "QQQ": 1.0,
            },
            "benchmark_last_dates": {
                "SPY": latest_d,
                "QQQ": latest_d if latest_d in qqq_lk else "",
            },
            "tracks": {
                TRACK_DEFENSIVE: _new_track_state(
                    TRACK_DEFENSIVE,
                    tracks_spec[TRACK_DEFENSIVE],
                    latest_d,
                    initial_cash_usd,
                    t_def,
                    f"初始建帳日頻目標曝險 {w_def * 100:.1f}%（待次一交易日開盤模擬成交）",
                ),
                TRACK_OFFENSIVE_FIP: _new_track_state(
                    TRACK_OFFENSIVE_FIP,
                    tracks_spec[TRACK_OFFENSIVE_FIP],
                    latest_d,
                    initial_cash_usd,
                    t_fip,
                    f"初始建帳 FIP×Stage2 Top-10（入選 {len(t_fip)} 檔，待次一交易日開盤模擬成交）",
                ),
                TRACK_OFFENSIVE_RS: _new_track_state(
                    TRACK_OFFENSIVE_RS,
                    tracks_spec[TRACK_OFFENSIVE_RS],
                    latest_d,
                    initial_cash_usd,
                    t_rs,
                    f"初始建帳 RS×Stage2 Top-10（入選 {len(t_rs)} 檔，待次一交易日開盤模擬成交）",
                ),
            },
            "deviation_log": [],
            "disclaimer": DISCLAIMER,
        }
        return {
            "ok": True,
            "initialized": True,
            "idempotent_noop": False,
            "as_of_date": latest_d,
            "days_advanced": 1,
            "ledger": new_ledger,
        }

    out = json.loads(json.dumps(ledger))
    base_code_sha = (out.get("freeze_manifest") or {}).get("code_sha256")
    if base_code_sha and base_code_sha != manifest_now["code_sha256"]:
        _append_deviation(
            out,
            latest_d,
            "code_hash_changed",
            f"核心程式雜湊由 {str(base_code_sha)[:12]} 變更為 {manifest_now['code_sha256'][:12]}",
        )

    start_d = str(out.get("start_date") or out["last_date"])
    prev_last = str(out["last_date"])
    new_dates = [d for d in avail_dates if d > prev_last]
    bm_mults: dict[str, float] = {
        "SPY": float((out.get("benchmark_multipliers") or {}).get("SPY", 1.0)),
        "QQQ": float((out.get("benchmark_multipliers") or {}).get("QQQ", 1.0)),
    }
    bm_last_d: dict[str, str] = {
        "SPY": str((out.get("benchmark_last_dates") or {}).get("SPY") or prev_last),
        "QQQ": str((out.get("benchmark_last_dates") or {}).get("QQQ") or prev_last),
    }

    def _advance_bm_mult(sym_bm: str, lk_bm: dict[str, tuple[float, float]], d_now: str) -> float:
        # 同一批 DB 快照內優先以 adj_close(d_now) / adj_close(start_d) 直接計算，對拆股與除息整段重刷 100% 尺度不變
        if start_d in lk_bm and d_now in lk_bm and lk_bm[start_d][1] > 0 and lk_bm[d_now][1] > 0:
            mult = lk_bm[d_now][1] / lk_bm[start_d][1]
            bm_mults[sym_bm] = mult
            bm_last_d[sym_bm] = d_now
            return mult
        d_prev_bm = bm_last_d.get(sym_bm) or ""
        if d_prev_bm in lk_bm and d_now in lk_bm and lk_bm[d_prev_bm][1] > 0 and lk_bm[d_now][1] > 0:
            bm_mults[sym_bm] *= lk_bm[d_now][1] / lk_bm[d_prev_bm][1]
            bm_last_d[sym_bm] = d_now
        return bm_mults[sym_bm]

    for d in new_dates:
        spy_mult = _advance_bm_mult("SPY", spy_lk, d)
        qqq_mult = _advance_bm_mult("QQQ", qqq_lk, d)
        bm_spy_ret = (spy_mult - 1.0) * 100.0
        bm_qqq_ret = (qqq_mult - 1.0) * 100.0

        # 防守腿（日頻）
        tr_def = out["tracks"][TRACK_DEFENSIVE]
        w_def_d = round(float(spy_w_by_date.get(d, 0.0)), 6)
        tgt_def_d = {"SPY": w_def_d} if w_def_d > 1e-6 else {}
        devs_def = _step_track_one_day(
            tr_def,
            d,
            price_lookups,
            bm_spy_ret_pct=bm_spy_ret,
            bm_qqq_ret_pct=bm_qqq_ret,
            eod_new_targets=tgt_def_d,
            eod_reason=f"日頻 Carver+IBS 目標曝險更新為 {w_def_d * 100:.1f}%",
        )
        for k_dev, d_dev in devs_def:
            _append_deviation(out, d, k_dev, d_dev)

        # 進攻腿 A（FIP × Stage 2，每滿 21 交易日收盤重新評估）
        tr_fip = out["tracks"][TRACK_OFFENSIVE_FIP]
        due_fip = (int(tr_fip.get("trading_days_since_rebal") or 0) + 1) >= REBAL_EVERY_DAYS
        tgt_fip_d = (
            _us.select_pit_rotation_targets(
                d,
                intervals,
                stock_bars,
                top_n=TOP_N,
                use_fip_quality=True,
                require_stage2=True,
                max_single_weight=MAX_SINGLE_WEIGHT,
                date_maps=date_maps,
                sma50_m=sma50_m,
                sma150_m=sma150_m,
                sma200_m=sma200_m,
            )
            if due_fip
            else None
        )
        devs_fip = _step_track_one_day(
            tr_fip,
            d,
            price_lookups,
            bm_spy_ret_pct=bm_spy_ret,
            bm_qqq_ret_pct=bm_qqq_ret,
            eod_new_targets=tgt_fip_d,
            eod_reason=(f"滿 21 交易日 FIP×Stage2 輪動（入選 {len(tgt_fip_d)} 檔）" if tgt_fip_d is not None else None),
        )
        for k_dev, d_dev in devs_fip:
            _append_deviation(out, d, k_dev, d_dev)

        # 進攻腿 B（RS × Stage 2，每滿 21 交易日收盤重新評估）
        tr_rs = out["tracks"][TRACK_OFFENSIVE_RS]
        due_rs = (int(tr_rs.get("trading_days_since_rebal") or 0) + 1) >= REBAL_EVERY_DAYS
        tgt_rs_d = (
            _us.select_pit_rotation_targets(
                d,
                intervals,
                stock_bars,
                top_n=TOP_N,
                use_fip_quality=False,
                require_stage2=True,
                max_single_weight=MAX_SINGLE_WEIGHT,
                date_maps=date_maps,
                sma50_m=sma50_m,
                sma150_m=sma150_m,
                sma200_m=sma200_m,
            )
            if due_rs
            else None
        )
        devs_rs = _step_track_one_day(
            tr_rs,
            d,
            price_lookups,
            bm_spy_ret_pct=bm_spy_ret,
            bm_qqq_ret_pct=bm_qqq_ret,
            eod_new_targets=tgt_rs_d,
            eod_reason=(f"滿 21 交易日 RS×Stage2 輪動（入選 {len(tgt_rs_d)} 檔）" if tgt_rs_d is not None else None),
        )
        for k_dev, d_dev in devs_rs:
            _append_deviation(out, d, k_dev, d_dev)

    out["benchmark_multipliers"] = {k: round(v, 8) for k, v in bm_mults.items()}
    out["benchmark_last_dates"] = bm_last_d
    out["last_date"] = latest_d
    return {
        "ok": True,
        "initialized": False,
        "idempotent_noop": False,
        "as_of_date": latest_d,
        "days_advanced": len(new_dates),
        "ledger": out,
    }


def _write_text_atomic(path: Path, text: str) -> None:
    """先寫同目錄暫存檔再換名：寫到一半被中止時，原檔保持完整，不會留下截斷的 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def data_wait_path(ledger_path: Path) -> Path:
    """資料就緒閘門的等待紀錄檔（帳本旁、只在等待期間存在；不是帳本的一部分）。"""
    return ledger_path.with_name(ledger_path.stem + ".datawait.json")


def find_data_gap(
    conn: sqlite3.Connection,
    ledger: dict[str, Any] | None,
    *,
    as_of_date: str | None = None,
    skip_dates: frozenset[str] = frozenset(),
) -> dict[str, Any] | None:
    """唯讀檢查待記帳交易日的資料是否到齊；回傳第一個有缺的交易日，齊全回 None。

    「有缺」= 某代號前一個交易日有報價、當日卻沒有。檢查對象：當日在榜的 NDX∪SOX 成分股、QQQ、
    帳本現有持倉與待執行模擬單的標的（SPY 本身就是交易日曆）。前一交易日就沒有報價的代號不算缺，
    所以停牌或下市的代號只會擋在它第一個缺價日。skip_dates 是已等滿上限、放行的交易日。
    回傳 blocked_date（第一個有缺的交易日）、symbols（缺價代號）、safe_as_of（在它之前資料齊全的最後一個待記帳日，沒有則 None）。
    """
    spy_dates = [
        str(r[0])
        for r in conn.execute(f"SELECT d FROM us_prices WHERE symbol = 'SPY' AND {_PRICE_ROW_OK} ORDER BY d")
        if as_of_date is None or str(r[0]) <= as_of_date
    ]
    if ledger is None:
        if len(spy_dates) < 2:
            return None
        prev, new_dates = spy_dates[-2], spy_dates[-1:]
    else:
        prev = str(ledger.get("last_date") or "")
        new_dates = [d for d in spy_dates if d > prev]
    if not prev or not new_dates:
        return None

    have: dict[str, set[str]] = {}
    for sym, d in conn.execute(
        f"SELECT symbol, d FROM us_prices WHERE d >= ? AND d <= ? AND {_PRICE_ROW_OK}",
        (prev, new_dates[-1]),
    ):
        have.setdefault(str(d), set()).add(str(sym).upper())
    members = [
        (str(sym).upper(), str(s_d), str(e_d))
        for sym, s_d, e_d in conn.execute(
            "SELECT symbol, start_date, COALESCE(end_date, '9999-12-31') FROM us_index_members "
            "WHERE index_code IN ('NDX', 'SOX')"
        )
    ]
    watched: set[str] = {"QQQ"}
    for tr in ((ledger or {}).get("tracks") or {}).values():
        watched.update(str(k).upper() for k in (tr.get("positions") or {}))
        watched.update(str(k).upper() for k in ((tr.get("pending_order") or {}).get("targets") or {}))

    safe: str | None = None
    day_before = prev
    for d in new_dates:
        need = {sym for sym, s_d, e_d in members if s_d <= d < e_d} | watched
        missing = sorted((need & have.get(day_before, set())) - have.get(d, set()))
        if missing and d not in skip_dates:
            return {"blocked_date": d, "symbols": missing, "safe_as_of": safe}
        safe, day_before = d, d
    return None


def resolve_data_wait(
    conn: sqlite3.Connection,
    ledger: dict[str, Any] | None,
    ledger_path: Path,
    *,
    as_of_date: str | None,
    today: dt.date,
    log=print,
) -> dict[str, Any] | None:
    """資料就緒閘門：資料有缺且還沒等滿上限時回傳等待資訊（含本次可以安全推進到哪一天），否則回 None。

    等待次數以排程日計（同一天重跑不多算），記在帳本旁的等待紀錄檔；資料到齊或放行後該檔即刪除。
    """
    wait_p = data_wait_path(ledger_path)
    state: dict[str, Any] = {}
    if wait_p.exists():
        try:
            loaded = json.loads(wait_p.read_text(encoding="utf-8"))
            state = loaded if isinstance(loaded, dict) else {}
        except ValueError:
            state = {}
    today_s = today.isoformat()
    released: set[str] = set()
    gap = find_data_gap(conn, ledger, as_of_date=as_of_date)
    while gap is not None:
        same = state.get("blocked_date") == gap["blocked_date"]
        run_days = sorted({*(state.get("run_days") or []), today_s}) if same else [today_s]
        if len(run_days) <= MAX_DATA_WAIT_RUNS:
            new_state = {
                "blocked_date": gap["blocked_date"],
                "symbols": gap["symbols"],
                "run_days": run_days,
                "max_wait_runs": MAX_DATA_WAIT_RUNS,
            }
            if new_state != state:
                _write_text_atomic(wait_p, json.dumps(new_state, ensure_ascii=False, indent=2))
            return {**new_state, "safe_as_of": gap["safe_as_of"]}
        log(
            f"[美股雙引擎紙上追蹤] {gap['blocked_date']} 已等 {MAX_DATA_WAIT_RUNS} 個排程日仍缺 {len(gap['symbols'])} 檔報價"
            f"（{'、'.join(gap['symbols'][:8])}），視為來源沒有資料，照原規則記帳"
        )
        released.add(gap["blocked_date"])
        state = {}
        gap = find_data_gap(conn, ledger, as_of_date=as_of_date, skip_dates=frozenset(released))
    wait_p.unlink(missing_ok=True)
    return None


def run_us_daily(
    *,
    db_path: Path = _uu.DEFAULT_DB,
    ledger_path: Path = DEFAULT_US_LEDGER,
    http: PublicHttp | None = None,
    do_sync: bool = True,
    as_of_date: str | None = None,
    today: dt.date | None = None,
    log=print,
) -> dict[str, Any]:
    """日常美股收盤後執行入口：1) 選配免金鑰 Yahoo 增量同步現行在榜成分股與 SPY/QQQ；2) 推進並落盤三軌紙上帳本。

    有同步時多一道資料就緒閘門（見 resolve_data_wait）：資料沒到齊的交易日先不記，留給下一次排程補跑。
    today 只用來數等待了幾個排程日（測試可傳入）。
    """
    conn = _uu.connect(db_path)
    try:
        sync_info = None
        sync_error: str | None = None
        if do_sync:
            http_client = http or PublicHttp()
            try:
                sync_info = _uu.sync_yahoo_prices(
                    conn,
                    http_client,
                    index_codes=("NDX", "SOX"),
                    etfs=("SPY", "QQQ"),
                    active_only=True,
                )
            except (OSError, PublicDataError) as e:  # 連線中斷、逾時等；已寫入的代號保留，缺的由閘門擋住
                conn.rollback()
                sync_error = f"{type(e).__name__}: {e}"[:200]
                log(f"[美股雙引擎紙上追蹤] Yahoo 同步中斷（{sync_error}），改以本機現有資料檢查是否到齊")

        existing = (
            json.loads(ledger_path.read_text(encoding="utf-8"))
            if ledger_path.exists()
            else None
        )
        wait_info = None
        step_as_of = as_of_date
        if do_sync:
            wait_info = resolve_data_wait(
                conn, existing, ledger_path, as_of_date=as_of_date, today=today or dt.date.today(), log=log
            )
        if wait_info is not None:
            syms = wait_info["symbols"]
            log(
                f"[美股雙引擎紙上追蹤] 資料未到齊，{wait_info['blocked_date']} 起先不記帳：{len(syms)} 檔前一交易日有報價、當日缺報價"
                f"（{'、'.join(syms[:8])}{'…' if len(syms) > 8 else ''}）；第 {len(wait_info['run_days'])}/{MAX_DATA_WAIT_RUNS} 個排程日等待"
                + ("，本次 Yahoo 同步遇到限流" if (sync_info or {}).get("rate_limited") else "")
                + "，下一次排程補跑"
            )
            if existing is None:
                return {
                    "ok": True,
                    "initialized": False,
                    "idempotent_noop": True,
                    "days_advanced": 0,
                    "sync": {k: v for k, v in (sync_info or {}).items() if k != "synced"} if sync_info else None,
                    "sync_error": sync_error,
                    "data_wait": wait_info,
                    "summary": summarize_us_ledger(None),
                    "disclaimer": DISCLAIMER,
                }
            step_as_of = wait_info["safe_as_of"] or str(existing.get("last_date") or "")
        step_res = step_us_dual_engine_ledger(conn, existing, as_of_date=step_as_of)
        if not step_res.get("ok"):
            log(f"[美股雙引擎紙上追蹤] 暫停：{step_res.get('reason')}")
            return {
                "ok": False,
                "reason": step_res.get("reason"),
                "sync": sync_info,
                "sync_error": sync_error,
                "data_wait": wait_info,
                "disclaimer": DISCLAIMER,
            }

        updated = step_res["ledger"]
        if not step_res.get("idempotent_noop"):
            _write_text_atomic(ledger_path, json.dumps(updated, ensure_ascii=False, indent=2))

        summary = summarize_us_ledger(updated)
        tr_map = summary["tracks"] or {}
        log(
            f"[美股雙引擎紙上追蹤] 基準日 {summary['last_date']}（推進 {step_res.get('days_advanced', 0)} 日）| "
            f"防守腿 SPY 淨值 {tr_map[TRACK_DEFENSIVE]['nav_usd']:,.2f} USD（{tr_map[TRACK_DEFENSIVE]['ret_pct']:+.2f}%）| "
            f"進攻腿 FIP 淨值 {tr_map[TRACK_OFFENSIVE_FIP]['nav_usd']:,.2f} USD（{tr_map[TRACK_OFFENSIVE_FIP]['ret_pct']:+.2f}%）| "
            f"進攻腿 RS 淨值 {tr_map[TRACK_OFFENSIVE_RS]['nav_usd']:,.2f} USD（{tr_map[TRACK_OFFENSIVE_RS]['ret_pct']:+.2f}%）"
        )
        return {
            "ok": True,
            "initialized": bool(step_res.get("initialized")),
            "idempotent_noop": bool(step_res.get("idempotent_noop")),
            "days_advanced": step_res.get("days_advanced", 0),
            "sync": {k: v for k, v in (sync_info or {}).items() if k != "synced"} if sync_info else None,
            "sync_error": sync_error,
            "data_wait": wait_info,
            "summary": summary,
            "disclaimer": DISCLAIMER,
        }
    finally:
        conn.close()


def _print_text_summary(summary: dict[str, Any]) -> None:
    print("=== 美股雙引擎三軌本地紙上模擬追蹤狀態（PAPER_MOCK_ONLY）===")
    if not summary.get("initialized"):
        print("狀態：尚未初始化紙上帳本")
        print(DISCLAIMER)
        return
    print(
        f"規格：{summary['spec_id']}（雜湊 {str(summary.get('rules_hash'))[:12]}）｜"
        f"起算日 {summary['start_date']} ～ 最新結算日 {summary['last_date']}｜"
        f"偏離紀錄 {summary['deviation_count']} 筆（雜湊鏈有效={summary['deviation_chain_valid']}）"
    )
    audit = summary.get("expectancy_audit") or {}
    for al in audit.get("alerts") or []:
        print(f"!!! {al['title']}：{al['detail']}")
    for tid, tr in (summary.get("tracks") or {}).items():
        pend = tr.get("pending_order")
        pend_txt = (
            f"待次日開盤模擬單（{pend['signal_date']}，{len(pend.get('targets') or {})} 檔）"
            if isinstance(pend, dict)
            else "無待執行單"
        )
        print(
            f"- {tid}：{tr['label']}\n"
            f"    淨值 {tr['nav_usd']:,.2f} USD（累計 {tr['ret_pct']:+.2f}%｜同期 SPY {tr['bm_spy_ret_pct']:+.2f}% / QQQ {tr['bm_qqq_ret_pct']:+.2f}%）｜"
            f"目前曝險 {tr['exposure_pct']:.1f}%（持有 {tr['holding_count']} 檔）｜{pend_txt}"
        )
    print(DISCLAIMER)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="美股雙引擎三軌本地紙上模擬追蹤調度器（純 Mock PAPER_MOCK_ONLY，完全隔離台股 market.db）"
    )
    ap.add_argument("--status", action="store_true", help="零網路唯讀顯示美股三軌紙上追蹤帳本狀態與期望值稽核")
    ap.add_argument("--no-sync", action="store_true", help="零網路，僅以本機 us_market.db 現有價格計算或推進帳本")
    ap.add_argument("--json", action="store_true", help="以 JSON 格式輸出結果")
    ap.add_argument("--format", choices=["text", "json"], default="text", help="輸出格式（預設 text）")
    ap.add_argument("--as-of", default=None, help="指定結算截止交易日 YYYY-MM-DD（供離線驗證與回放）")
    ap.add_argument("--db", default=None, help="指定 us_market.db 路徑（預設 private/data/us_market.db）")
    ap.add_argument("--ledger", default=None, help="指定紙上帳本 JSON 路徑（預設 private/data/paper_ledgers/us_dual_engine_ledger.json）")
    args = ap.parse_args(argv)

    want_json = bool(args.json or args.format == "json")
    db_p = Path(args.db) if args.db else _uu.DEFAULT_DB
    ledger_p = Path(args.ledger) if args.ledger else DEFAULT_US_LEDGER

    if args.status:
        existing = json.loads(ledger_p.read_text(encoding="utf-8")) if ledger_p.exists() else None
        summary = summarize_us_ledger(existing)
        wait_p = data_wait_path(ledger_p)
        if wait_p.exists():
            try:
                summary["data_wait"] = json.loads(wait_p.read_text(encoding="utf-8"))
            except ValueError:
                summary["data_wait"] = {"error": "等待紀錄檔無法解析"}
        if want_json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            _print_text_summary(summary)
        return 0

    res = run_us_daily(
        db_path=db_p,
        ledger_path=ledger_p,
        do_sync=not args.no_sync,
        as_of_date=args.as_of,
        log=(lambda *_a, **_k: None) if want_json else print,
    )
    if want_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif res.get("ok"):
        _print_text_summary(res["summary"])
    else:
        print(DISCLAIMER)
    return 0 if res.get("ok") and not res.get("sync_error") else 1


if __name__ == "__main__":
    sys.exit(main())
