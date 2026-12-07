"""策略實證第 4 輪支線 A：台指期動態槓桿逐組件正交消融（100% 離線確定性）。

獨立於 R1～R3 既有 7 鎖檔之外新建，不修改任何舊輪次程式碼、登記或報告。

核心設計（對齊事前設計規格書 2026-12-07）：
1. 固定 6 組正交消融（零事後挑參數）：
   - R4A_0_syn2x      ：基準合成正 2（固定 2.0x 日再平衡、含央行利率與 1.07% 內扣費）
   - R4A_1_fut3x      ：裸台指期 3.0x（含月轉倉成本與逐日保證金追繳）
   - R4A_2_ma200      ：3.0x + 200 日線擇時（±1% 遲滯帶，t 日收盤確認、t+1 日收盤成交）
   - R4A_3_volcap     ：3.0x + 波動上限控槓桿（min(3.0, 30% / rv20)，無 200 日線對照）
   - R4A_4_ma_vol     ：3.0x + 200 日線 + 波動上限（線上波動控管、線下 0x）
   - R4A_5_ma_vol_put ：完整組（R4A_4 + 每月第三週三買入次月 10% OTM 真實 TXO 月選 Put）
2. 雙視窗：
   - 主實證窗（2014-11～2026-11）：100% 真實期交所 TXF 一般盤連續月與 TXO 月選 Put 實盤報價
     （2014-01～2014-10 作為 200 日均線暖機），嚴格採用實盤 best_ask 與買賣價差滑點下限（5%/8%/12%）。
   - 歷史跨體制壓力窗（2006-03～2014-10，涵蓋 2008 金融海嘯與 2011 歐債危機）：
     以含息 0050 持有成本代理模型（r_0050 - rf）檢驗 R4A_0～R4A_4；R4A_5 因無歷史 TXO 報價
     依誠實退路標註不適用，絕不以無摩擦理論價冒充。
3. 統計防自欺：
   - 非重疊自然月報酬、Newey-West（Bartlett 權重）單尾檢定 + 家族 Holm 校正、
     Romano-Wolf StepM（預設 20,000 次平穩區塊自助）、81 格點 ±20% 參數高原、
     CSCV PBO、有效試驗數與 Deflated Sharpe、扣最大 3 個月檢核、2x/3x 成本壓力與前後半期對照。
4. 事前登記鎖：
   - 必須先執行 `--register` 將規格與程式碼 SHA-256 寫入試驗帳本，再執行 `--run`；
     若程式被改動未重新登記則拒絕執行。
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import hashlib
import json
import math
import sqlite3
import statistics
import sys
from pathlib import Path
from typing import Any

from .debate import assert_clean_debate
from .portfolio import PRIVATE
from .stat_guard import (
    deflated_sharpe_ratio,
    effective_number_of_trials,
    pbo_cscv,
    romano_wolf_stepm,
    sample_moments,
)
from .strategy_lab import BENCHMARK_ETF_CODE, DISCLAIMER, _max_drawdown_pct
from .strategy_lab2 import _ann_pct, _sharpe_ann, plausible_adj_factor
from .strategy_lab3 import (
    IM_PCT,
    LEV2,
    MARGIN_SENSITIVITY,
    MM_PCT,
    RF_FIXED_SCENARIOS,
    SYN_FEE_PCT,
    SYN_LEVERAGE,
    RiskFree,
    daily_mdd_pct,
    holm_adjust,
    newey_west_t,
)
from .trial_ledger import (
    default_ledger_path,
    params_hash,
    record_trial,
    record_trials_once,
    summarize_trials,
)

HERE = Path(__file__).resolve().parent
REPORT_DIR = PRIVATE / "research"
DEFAULT_MARKET_DB = PRIVATE / "data" / "market.db"
DEFAULT_TAIFEX_DB = PRIVATE / "data" / "taifex_hist.db"

ROUND_ID = "r4a_txf_ablation_v4"
LEDGER_KIND_PREREG = "strategy_lab_r4a_prereg"
LEDGER_KIND_RUN = "strategy_lab_r4a_run"
LEDGER_KIND_TRIAL = "strategy_lab_r4a_trial"

# 預設常數（事前凍結，不事後調整）
MAIN_START_YM = "2014-11"
MAIN_END_YM = "2026-11"
STRESS_START_YM = "2006-03"
STRESS_END_YM = "2014-10"
HALF1_END_YM = "2020-10"
HALF2_START_YM = "2020-11"

BASE_LEVERAGE = 3.0
DEFAULT_SMA_WIN = 200
DEFAULT_HYST_PCT = 1.0
DEFAULT_VOL_CAP_PCT = 30.0
DEFAULT_RV_WIN = 20
DEFAULT_RV_FLOOR_PCT = 5.0
DEFAULT_VOL_REBAL_BAND = 0.20  # 波動目標調倉緩衝帶（實際槓桿偏離目標 >= 0.20x 時才於 t+1 調倉，貼合期貨口數實務）
DEFAULT_FUT_ONE_WAY_PCT = 0.02
DEFAULT_PUT_OTM_RATIO = 0.90
DEFAULT_PUT_HEDGE_RATIO = 0.50
DEFAULT_PUT_SLIP_PCT = 5.0
DEFAULT_PUT_MIN_VOL = 50
DEFAULT_PUT_MIN_OI = 200
PUT_TX_TAX_RATE = 0.001        # 選擇權交易稅 0.1%（權利金）
PUT_SETTLE_TAX_RATE = 0.00002  # 到期價內履約期交稅 0.002%（契約價值）
PUT_FIXED_FEE_NTD = 30.0       # 每口選擇權手續費保守估 30 元
TXO_MULTIPLIER = 50.0          # 台指選每點 50 元
LIMIT_CHANGE_DATE = "2015-06-01"
LIMIT_PRE_PCT = 6.5            # 2015-06 前漲跌幅 7%，6.5% 視為接近鎖死
LIMIT_POST_PCT = 9.5           # 2015-06 起漲跌幅 10%，9.5% 視為接近鎖死

DEFAULT_RW_BOOT = 20000
DEFAULT_PBO_SPLITS = 8

# ±20% 參數高原格點（3 × 3 × 3 × 3 = 81 格點）
PLATEAU_SMA_GRID = (160, 200, 240)
PLATEAU_HYST_GRID = (0.0, 1.0, 2.0)
PLATEAU_VOL_GRID = (24.0, 30.0, 36.0)
PLATEAU_RV_GRID = (15, 20, 25)

PUT_HEDGE_SENSITIVITY = (0.25, 0.50, 1.00)
PUT_SLIP_SENSITIVITY = (5.0, 8.0, 12.0)
COST_MULT_SCENARIOS = (1.0, 2.0, 3.0)

CODE_FILES = ("strategy_lab4.py", "rf_tw_1m_deposit.csv")

VARIANT_META: tuple[dict[str, Any], ...] = (
    {
        "id": "R4A_0_syn2x",
        "name": "基準：合成正 2（固定 2.0x）",
        "kind": "syn2x",
        "leverage": SYN_LEVERAGE,
        "use_ma": False,
        "use_vol": False,
        "use_put": False,
    },
    {
        "id": "R4A_1_fut3x",
        "name": "裸台指期 3x（含月轉倉與追繳）",
        "kind": "fut",
        "leverage": BASE_LEVERAGE,
        "use_ma": False,
        "use_vol": False,
        "use_put": False,
    },
    {
        "id": "R4A_2_ma200",
        "name": "3x ＋ 200 日線擇時（±1% 遲滯帶）",
        "kind": "fut",
        "leverage": BASE_LEVERAGE,
        "use_ma": True,
        "use_vol": False,
        "use_put": False,
    },
    {
        "id": "R4A_3_volcap",
        "name": "3x ＋ 波動上限控槓桿（30% 年化目標）",
        "kind": "fut",
        "leverage": BASE_LEVERAGE,
        "use_ma": False,
        "use_vol": True,
        "use_put": False,
    },
    {
        "id": "R4A_4_ma_vol",
        "name": "3x ＋ 200 日線 ＋ 波動上限",
        "kind": "fut",
        "leverage": BASE_LEVERAGE,
        "use_ma": True,
        "use_vol": True,
        "use_put": False,
    },
    {
        "id": "R4A_5_ma_vol_put",
        "name": "完整組：R4A_4 ＋ 真實 10% OTM 月選 Put",
        "kind": "fut",
        "leverage": BASE_LEVERAGE,
        "use_ma": True,
        "use_vol": True,
        "use_put": True,
    },
)

MARGINAL_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("R4A_2_ma200", "R4A_1_fut3x", "200 日線擇時之獨立邊際貢獻"),
    ("R4A_3_volcap", "R4A_1_fut3x", "波動上限控槓桿之獨立邊際貢獻"),
    ("R4A_4_ma_vol", "R4A_2_ma200", "波動上限疊加於 200 日線之邊際貢獻"),
    ("R4A_5_ma_vol_put", "R4A_4_ma_vol", "真實 10% OTM Put 尾部保險之獨立邊際貢獻"),
)


@dataclasses.dataclass(frozen=True)
class SimConfig:
    """單一 R4A 回測變體的確定性參數規格。"""

    variant_id: str
    kind: str = "fut"  # "syn2x" | "fut"
    max_leverage: float = BASE_LEVERAGE
    use_ma: bool = False
    use_vol: bool = False
    use_put: bool = False
    sma_win: int = DEFAULT_SMA_WIN
    hyst_pct: float = DEFAULT_HYST_PCT
    vol_cap_pct: float = DEFAULT_VOL_CAP_PCT
    rv_win: int = DEFAULT_RV_WIN
    fut_one_way_pct: float = DEFAULT_FUT_ONE_WAY_PCT
    im_pct: float = IM_PCT
    mm_pct: float = MM_PCT
    put_otm_ratio: float = DEFAULT_PUT_OTM_RATIO
    put_hedge_ratio: float = DEFAULT_PUT_HEDGE_RATIO
    put_slip_pct: float = DEFAULT_PUT_SLIP_PCT
    cost_mult: float = 1.0
    free_cash_interest_share: float = 1.0  # 未鎖定為原始保證金之超額自由現金依無風險利率計息；鎖定保證金維持 0%


# ── 一、雜湊與事前登記鎖 ──────────────────────────────────────────────────────

def _code_hashes() -> dict[str, str]:
    out: dict[str, str] = {}
    for name in CODE_FILES:
        data = (HERE / name).read_bytes().replace(b"\r\n", b"\n")
        out[name] = hashlib.sha256(data).hexdigest()
    return out


def frozen_spec() -> dict[str, Any]:
    """事前凍結之 R4 支線 A 實驗規格與判準（雜湊包含程式碼指紋）。"""
    return {
        "round": ROUND_ID,
        "code_hashes": _code_hashes(),
        "windows": {
            "main_txf_txo": [MAIN_START_YM, MAIN_END_YM],
            "stress_0050_proxy": [STRESS_START_YM, STRESS_END_YM],
            "half1": [MAIN_START_YM, HALF1_END_YM],
            "half2": [HALF2_START_YM, MAIN_END_YM],
        },
        "variants": [v["id"] for v in VARIANT_META],
        "defaults": {
            "base_leverage": BASE_LEVERAGE,
            "sma_win": DEFAULT_SMA_WIN,
            "hyst_pct": DEFAULT_HYST_PCT,
            "vol_cap_pct": DEFAULT_VOL_CAP_PCT,
            "rv_win": DEFAULT_RV_WIN,
            "vol_rebal_band": DEFAULT_VOL_REBAL_BAND,
            "fut_one_way_pct": DEFAULT_FUT_ONE_WAY_PCT,
            "im_pct": IM_PCT,
            "mm_pct": MM_PCT,
            "put_otm_ratio": DEFAULT_PUT_OTM_RATIO,
            "put_hedge_ratio": DEFAULT_PUT_HEDGE_RATIO,
            "put_slip_pct": DEFAULT_PUT_SLIP_PCT,
            "put_min_vol": DEFAULT_PUT_MIN_VOL,
            "put_min_oi": DEFAULT_PUT_MIN_OI,
            "rw_boot": DEFAULT_RW_BOOT,
            "pbo_splits": DEFAULT_PBO_SPLITS,
        },
        "plateau_grid": {
            "sma": list(PLATEAU_SMA_GRID),
            "hyst_pct": list(PLATEAU_HYST_GRID),
            "vol_cap_pct": list(PLATEAU_VOL_GRID),
            "rv_win": list(PLATEAU_RV_GRID),
        },
        "gates": {
            "honest_cost": "主口徑與 2 倍費稅／滑點壓力下對含息 0050 年化超額均 > 0",
            "stat_guard": "Newey-West Holm p <= 0.05、Romano-Wolf StepM p <= 0.05、CSCV PBO < 0.40、扣最大 3 月後超額 > 0",
            "robustness": "±20% 參數高原 >= 75% 正超額且夏普衰減 < 25%、前後半期方向一致、壓力窗歸零次數 == 0 且壓力窗日頻 MDD 劣於 0050 不超過 5 個百分點",
        },
    }


def spec_hash(spec: dict[str, Any] | None = None) -> str:
    payload = json.dumps(spec or frozen_spec(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def family_audit_summary(trial_ledger: Path | str | None = None) -> dict[str, Any]:
    """掃描試驗帳本中整個 R4A 家族歷次事前登記、執行次數與累計試驗數（不可隱藏前輪紀錄）。"""
    lp = Path(trial_ledger) if trial_ledger is not None else default_ledger_path()
    preregs: list[dict[str, Any]] = []
    runs_by_round: dict[str, int] = {}
    total_runs = 0
    trial_keys: set[tuple[str, str]] = set()
    if lp.is_file():
        with lp.open("r", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if not s:
                    continue
                try:
                    entry = json.loads(s)
                except ValueError:
                    continue
                k = entry.get("kind")
                sid = str(entry.get("strategy_id") or "")
                ph = str(entry.get("param_hash") or "")
                if k == LEDGER_KIND_PREREG and sid.startswith("PREREG_r4a"):
                    preregs.append(
                        {
                            "strategy_id": sid,
                            "ts": str(entry.get("ts") or ""),
                            "param_hash": ph,
                            "data_fingerprint": str(entry.get("data_fingerprint") or ""),
                        }
                    )
                elif k == LEDGER_KIND_RUN:
                    runs_by_round[sid] = runs_by_round.get(sid, 0) + 1
                    total_runs += 1
                elif k == LEDGER_KIND_TRIAL:
                    trial_keys.add((sid, ph))
    return {
        "preregs": preregs,
        "n_prereg_rounds": len(preregs),
        "runs_by_round": runs_by_round,
        "current_round_runs": runs_by_round.get(ROUND_ID, 0),
        "total_logged_runs": total_runs,
        "cumulative_distinct_trials": len(trial_keys),
    }


def register_r4a(
    *,
    trial_ledger: Path | str | None = None,
    prereg_dir: Path | None = None,
    data_fingerprint: str = "",
) -> dict[str, Any]:
    """凍結 R4 支線 A 規格與程式碼雜湊，寫入試驗帳本與 JSON 存證。

    對齊規格書第四節：同一個 ROUND_ID 若帳本中已存在不同雜湊之登記，一律拒絕覆寫，
    強制更換新 ROUND_ID 才可重新登記，保留完整不可抹滅之稽核軌跡。
    """
    spec = frozen_spec()
    sh = spec_hash(spec)
    lp = Path(trial_ledger) if trial_ledger is not None else default_ledger_path()
    want_sid = f"PREREG_{ROUND_ID}"
    want_ph = params_hash({"spec_hash": sh, "round": ROUND_ID})

    audit = family_audit_summary(lp)
    for prev in audit["preregs"]:
        if prev["strategy_id"] == want_sid and prev["param_hash"] != want_ph:
            raise PermissionError(
                f"輪次 {ROUND_ID} 已於 {prev['ts']} 登記不同規格雜湊（param_hash={prev['param_hash']}）；"
                "嚴禁以相同 ROUND_ID 覆寫或重登記，請更換新 ROUND_ID 再執行 --register。"
            )

    out_dir = prereg_dir if prereg_dir is not None else REPORT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    prereg_path = out_dir / f"strategy_lab_r4a_prereg_{ROUND_ID}_{sh[:12]}.json"
    record = {
        "round": ROUND_ID,
        "spec_hash": sh,
        "registered_at": dt.datetime.now().isoformat(timespec="seconds"),
        "data_fingerprint": data_fingerprint,
        "spec": spec,
    }
    if not prereg_path.is_file():
        prereg_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    led = record_trials_once(
        [(want_sid, {"spec_hash": sh, "round": ROUND_ID})],
        kind=LEDGER_KIND_PREREG,
        data_fingerprint=data_fingerprint,
        path=lp,
    )
    return {
        "registered": True,
        "round": ROUND_ID,
        "spec_hash": sh,
        "prereg_file": str(prereg_path),
        "ledger_added": led["added"],
        "ledger_existing": led["skipped_existing"],
    }


def registration_state(
    *,
    trial_ledger: Path | str | None = None,
    prereg_dir: Path | None = None,
) -> dict[str, Any]:
    """核對現行程式碼是否已完成事前登記且未經竄改，並回傳同家族歷次登記與累計執行稽核。"""
    spec = frozen_spec()
    cur_hash = spec_hash(spec)
    lp = Path(trial_ledger) if trial_ledger is not None else default_ledger_path()
    out_dir = prereg_dir if prereg_dir is not None else REPORT_DIR
    prereg_path = out_dir / f"strategy_lab_r4a_prereg_{ROUND_ID}_{cur_hash[:12]}.json"
    legacy_path = out_dir / f"strategy_lab_r4a_prereg_{cur_hash[:12]}.json"
    target_path = prereg_path if prereg_path.is_file() else legacy_path

    file_ok = False
    registered_at: str | None = None
    if target_path.is_file():
        try:
            doc = json.loads(target_path.read_text(encoding="utf-8"))
            if doc.get("spec_hash") == cur_hash and doc.get("round") == ROUND_ID:
                file_ok = True
                registered_at = doc.get("registered_at")
        except (OSError, ValueError):
            file_ok = False

    ledger_ok = False
    conflict_detected = False
    chain_ok: bool | None = None
    audit = family_audit_summary(lp)
    if lp.is_file():
        summ = summarize_trials(kind=LEDGER_KIND_PREREG, path=lp)
        chain_ok = summ.get("chain_ok")
        want_sid = f"PREREG_{ROUND_ID}"
        want_param_hash = params_hash({"round": ROUND_ID, "spec_hash": cur_hash})
        for prev in audit["preregs"]:
            if prev["strategy_id"] == want_sid:
                if prev["param_hash"] == want_param_hash:
                    ledger_ok = True
                else:
                    conflict_detected = True

    return {
        "round": ROUND_ID,
        "current_hash": cur_hash,
        "prereg_file": str(target_path),
        "file_ok": file_ok,
        "ledger_ok": ledger_ok,
        "conflict_detected": conflict_detected,
        "chain_ok": chain_ok,
        "registered_at": registered_at,
        "runs": audit["current_round_runs"],
        "family_audit": audit,
        "ready": bool(file_ok and ledger_ok and not conflict_detected and chain_ok is True),
    }


# ── 二、唯讀資料庫載入層（市場 ETF + 期交所 TXF / TXO） ──────────────────────

@contextlib.contextmanager
def _open_ro_sqlite(path: Path):
    """以唯讀模式開啟 SQLite 並在離開區塊時確實關閉連線，避免 Windows 檔案鎖與搶鎖。"""
    if not path.is_file():
        raise FileNotFoundError(f"找不到資料庫檔案：{path}")
    uri = f"file:{path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=60.0)
    try:
        yield conn
    finally:
        conn.close()


def load_etf_adjusted_series(conn: sqlite3.Connection, code: str) -> dict[str, float]:
    """載入單一 ETF（0050 / 00631L）之向後除權息與分割還原收盤價（與 DailyPanel 口徑一致）。"""
    rows = conn.execute(
        "SELECT date, close FROM market_quotes WHERE code = ? AND close > 0 ORDER BY date",
        (code,),
    ).fetchall()
    if not rows:
        return {}
    adj_rows = conn.execute(
        "SELECT date, factor FROM crash_adj WHERE code = ? ORDER BY date DESC",
        (code,),
    ).fetchall()
    evs = [(str(d), float(f)) for d, f in adj_rows if plausible_adj_factor(f)]
    evs.sort(key=lambda x: x[0], reverse=True)

    days = [str(r[0]) for r in rows]
    closes = [float(r[1]) for r in rows]
    out: dict[str, float] = {}
    cum_f = 1.0
    j = 0
    for i in range(len(days) - 1, -1, -1):
        d = days[i]
        while j < len(evs) and evs[j][0] > d:
            cum_f *= evs[j][1]
            j += 1
        out[d] = closes[i] / cum_f
    return out


def _valid_px(close_val: Any, settle_val: Any) -> float | None:
    c = float(close_val) if close_val is not None else 0.0
    if c > 0.0:
        return c
    s = float(settle_val) if settle_val is not None else 0.0
    return s if s > 0.0 else None


def load_txf_continuous(taifex_conn: sqlite3.Connection) -> dict[str, Any]:
    """建立台指期一般盤 6 碼月合約之無縫真實連續日報酬、連續總報酬指數與月轉倉日。

    防前視與實盤真實性：
    - 每個合約的最後交易日（每月第三個週三，遇休市順延）由契約公開到期日決定。
    - 轉倉日 t 收盤時平舊近月、建次近月；隔日 t+1 的期貨報酬改用次近月合約計算，
      因此月間跳空價差絕不誤灌入日報酬，且除權息逆價差收斂完全忠實反映。
    - 結算日近月 settle 欄位為 0.0 時，以真實收盤價 close 計算結算報酬。
    """
    rows = taifex_conn.execute(
        """
        SELECT date, expiry, close, settle, volume, oi, best_bid, best_ask
        FROM txf_daily
        WHERE session = '一般' AND length(expiry) = 6
        ORDER BY date, expiry
        """
    ).fetchall()
    if not rows:
        raise ValueError("taifex_hist.db 之 txf_daily（session='一般'）無資料。")

    by_day: dict[str, list[dict[str, Any]]] = {}
    exp_last_day: dict[str, str] = {}
    for d, exp, cl, st, vol, oi, bid, ask in rows:
        d_s = str(d)
        exp_s = str(exp)
        px = _valid_px(cl, st)
        if px is None:
            continue
        by_day.setdefault(d_s, []).append(
            {
                "expiry": exp_s,
                "price": px,
                "close": float(cl or 0.0),
                "settle": float(st or 0.0),
                "volume": int(vol or 0),
                "oi": int(oi or 0),
                "best_bid": float(bid or 0.0),
                "best_ask": float(ask or 0.0),
            }
        )
        exp_last_day[exp_s] = d_s

    days = sorted(by_day)
    if len(days) < 2:
        raise ValueError("TXF 有效交易日不足 2 日。")

    txf_ret: list[float] = [0.0] * len(days)
    txf_index: list[float] = [1.0] * len(days)
    spot_pts: list[float] = [0.0] * len(days)
    front_exp: list[str] = [""] * len(days)
    next_exp: list[str | None] = [None] * len(days)
    is_roll: list[bool] = [False] * len(days)
    roll_events: list[dict[str, Any]] = []

    first_contracts = by_day[days[0]]
    held_exp = first_contracts[0]["expiry"]
    held_px = first_contracts[0]["price"]
    spot_pts[0] = held_px
    front_exp[0] = held_exp
    next_exp[0] = first_contracts[1]["expiry"] if len(first_contracts) >= 2 else None

    # 若首日即結算日，首日收盤轉至次近月
    if len(days) > 1 and exp_last_day.get(held_exp) == days[0] and len(first_contracts) >= 2:
        is_roll[0] = True
        roll_events.append(
            {
                "day_idx": 0,
                "date": days[0],
                "old_expiry": held_exp,
                "old_close": held_px,
                "new_expiry": first_contracts[1]["expiry"],
                "new_close": first_contracts[1]["price"],
            }
        )
        held_exp = first_contracts[1]["expiry"]
        held_px = first_contracts[1]["price"]

    for i in range(1, len(days)):
        d = days[i]
        contracts = by_day[d]
        by_exp = {c["expiry"]: c for c in contracts}
        front = contracts[0]
        front_exp[i] = front["expiry"]
        next_exp[i] = contracts[1]["expiry"] if len(contracts) >= 2 else None
        spot_pts[i] = front["price"]

        cur = by_exp.get(held_exp)
        if cur is not None and held_px > 0.0:
            r = cur["price"] / held_px - 1.0
            cur_px = cur["price"]
        else:
            # 極少見合約缺漏時安全回退至當日最近月
            r = 0.0
            held_exp = front["expiry"]
            cur_px = front["price"]
        txf_ret[i] = r
        txf_index[i] = txf_index[i - 1] * (1.0 + r)

        # 結算日收盤轉倉至次近月（資料庫最後一天不判定為結算）
        if i < len(days) - 1 and exp_last_day.get(held_exp) == d:
            nxt = next((c for c in contracts if c["expiry"] > held_exp), None)
            if nxt is not None:
                is_roll[i] = True
                roll_events.append(
                    {
                        "day_idx": i,
                        "date": d,
                        "old_expiry": held_exp,
                        "old_close": cur_px,
                        "new_expiry": nxt["expiry"],
                        "new_close": nxt["price"],
                    }
                )
                held_exp = nxt["expiry"]
                held_px = nxt["price"]
            else:
                held_px = cur_px
        else:
            held_px = cur_px

    return {
        "days": days,
        "txf_ret": txf_ret,
        "txf_index": txf_index,
        "spot_pts": spot_pts,
        "front_exp": front_exp,
        "next_exp": next_exp,
        "is_roll": is_roll,
        "roll_events": roll_events,
        "exp_last_day": exp_last_day,
    }


def select_monthly_txo_puts(
    taifex_conn: sqlite3.Connection,
    roll_events: list[dict[str, Any]],
    *,
    otm_ratio: float = DEFAULT_PUT_OTM_RATIO,
    min_vol: int = DEFAULT_PUT_MIN_VOL,
    min_oi: int = DEFAULT_PUT_MIN_OI,
) -> dict[str, Any]:
    """為每個轉倉日挑選次月 10% OTM 真實 TXO 賣權並載入該契約整個生命週期的每日實盤報價。

    規則（嚴守事前設計規格書）：
    1. 目標履約價 = otm_ratio × 當日近月現貨/期貨收盤點數（預設 0.90 = 10% OTM）。
    2. 優先從最接近目標之履約價往價平（履約價較高方向）尋找首個符合 volume >= min_vol 且 oi >= min_oi 之契約；
       若仍找不到，再於全鏈符合流動性條件者中取最接近目標者；仍無則誠實記錄 missing。
    3. 同時把被選中之 (expiry, strike) 契約自買入日至到期日之每日實盤報價（close/settle/best_bid/best_ask）
       一次載入記憶體供每日 mark-to-market 評價使用。
    """
    selected_by_roll: dict[str, dict[str, Any]] = {}
    selected_keys: set[tuple[str, float]] = set()
    exact_cnt = 0
    shifted_cnt = 0
    missing_cnt = 0
    spread_samples: list[float] = []

    for ev in roll_events:
        d = ev["date"]
        exp = ev["new_expiry"]
        spot = float(ev["old_close"] or ev["new_close"])
        target_strike = spot * otm_ratio
        rows = taifex_conn.execute(
            """
            SELECT strike, close, settle, volume, oi, best_bid, best_ask
            FROM txo_daily
            WHERE date = ? AND session = '一般' AND cp = 'P' AND expiry = ?
            ORDER BY strike
            """,
            (d, exp),
        ).fetchall()
        if not rows:
            missing_cnt += 1
            continue

        cands = [
            {
                "strike": float(r[0]),
                "close": float(r[1] or 0.0),
                "settle": float(r[2] or 0.0),
                "volume": int(r[3] or 0),
                "oi": int(r[4] or 0),
                "best_bid": float(r[5] or 0.0),
                "best_ask": float(r[6] or 0.0),
            }
            for r in rows
        ]
        closest = min(cands, key=lambda x: (abs(x["strike"] - target_strike), -x["strike"]))
        closest_k = closest["strike"]

        def _is_liquid(c: dict[str, Any]) -> bool:
            px = _valid_px(c["close"], c["settle"])
            return px is not None and c["volume"] >= min_vol and c["oi"] >= min_oi

        chosen = next((c for c in cands if c["strike"] >= closest_k and _is_liquid(c)), None)
        if chosen is None:
            liq = [c for c in cands if _is_liquid(c)]
            if liq:
                chosen = min(liq, key=lambda x: abs(x["strike"] - target_strike))
        if chosen is None:
            missing_cnt += 1
            continue

        shifted = chosen["strike"] != closest_k
        if shifted:
            shifted_cnt += 1
        else:
            exact_cnt += 1

        ref_px = _valid_px(chosen["close"], chosen["settle"]) or 0.0
        if chosen["best_ask"] > 0.0 and ref_px > 0.0:
            spread_samples.append(chosen["best_ask"] / ref_px - 1.0)

        selected_by_roll[d] = {
            "roll_date": d,
            "expiry": exp,
            "spot_entry": spot,
            "target_strike": round(target_strike, 2),
            "strike": chosen["strike"],
            "shifted": shifted,
            "ref_price": ref_px,
            "best_bid": chosen["best_bid"],
            "best_ask": chosen["best_ask"],
            "volume": chosen["volume"],
            "oi": chosen["oi"],
        }
        selected_keys.add((exp, chosen["strike"]))

    daily_quotes: dict[tuple[str, str, float], dict[str, float]] = {}
    for exp, strike in sorted(selected_keys):
        qrows = taifex_conn.execute(
            """
            SELECT date, close, settle, best_bid, best_ask, volume, oi
            FROM txo_daily
            WHERE session = '一般' AND cp = 'P' AND expiry = ? AND strike = ?
            ORDER BY date
            """,
            (exp, strike),
        ).fetchall()
        for qd, qcl, qst, qbid, qask, qvol, qoi in qrows:
            daily_quotes[(str(qd), exp, strike)] = {
                "close": float(qcl or 0.0),
                "settle": float(qst or 0.0),
                "best_bid": float(qbid or 0.0),
                "best_ask": float(qask or 0.0),
                "volume": float(qvol or 0),
                "oi": float(qoi or 0),
            }

    n_rolls = len(roll_events)
    cov_pct = round(len(selected_by_roll) / n_rolls * 100.0, 2) if n_rolls > 0 else 0.0
    spread_samples.sort()
    n_sp = len(spread_samples)
    return {
        "selected_by_roll": selected_by_roll,
        "daily_quotes": daily_quotes,
        "audit": {
            "total_rolls": n_rolls,
            "covered": len(selected_by_roll),
            "exact_ok": exact_cnt,
            "shifted_liquidity": shifted_cnt,
            "missing": missing_cnt,
            "coverage_pct": cov_pct,
            "ask_vs_ref_median_pct": round(spread_samples[n_sp // 2] * 100.0, 2) if n_sp else None,
            "ask_vs_ref_p95_pct": round(spread_samples[min(n_sp - 1, int(n_sp * 0.95))] * 100.0, 2) if n_sp else None,
        },
    }


def _third_wednesday_rolls(days: list[str]) -> list[bool]:
    """在不含真實期貨資料的歷史壓力窗中，標記每月第三個週三（遇休市順延）轉倉日。"""
    by_ym: dict[str, list[int]] = {}
    for idx, d in enumerate(days):
        by_ym.setdefault(d[:7], []).append(idx)
    flags = [False] * len(days)
    for ym, indices in by_ym.items():
        y, m = int(ym[:4]), int(ym[5:7])
        first_day = dt.date(y, m, 1)
        # 找出當月第三個週三（weekday == 2）
        offset = (2 - first_day.weekday()) % 7
        third_wed = first_day + dt.timedelta(days=offset + 14)
        tw_iso = third_wed.isoformat()
        chosen = next((i for i in indices if days[i] >= tw_iso), indices[-1])
        if chosen < len(days) - 1:
            flags[chosen] = True
    return flags


def build_proxy_dataset(
    market_conn: sqlite3.Connection,
    rf: RiskFree,
    *,
    code: str = BENCHMARK_ETF_CODE,
) -> dict[str, Any]:
    """以含息 0050 建立 2005～2026 持有成本期貨代理資料集（供 2006–2014 壓力窗與追蹤誤差對照）。"""
    adj = load_etf_adjusted_series(market_conn, code)
    if len(adj) < 250:
        raise ValueError(f"{code} 歷史資料不足 250 日（實得 {len(adj)} 日）。")
    days = sorted(adj)
    spot_idx = [adj[d] for d in days]
    spot_ret = [0.0] + [spot_idx[i] / spot_idx[i - 1] - 1.0 for i in range(1, len(days))]
    fut_ret = [0.0] + [
        spot_ret[i] - rf.daily_frac(days[i - 1], days[i])
        for i in range(1, len(days))
    ]
    is_roll = _third_wednesday_rolls(days)
    return {
        "mode": "proxy_0050",
        "days": days,
        "fut_ret": fut_ret,
        "signal_index": spot_idx,
        "spot_pts": spot_idx,
        "spot_ret": spot_ret,
        "is_roll": is_roll,
        "exp_last_day": {},
        "txo": None,
        "bench_0050": adj,
        "bench_00631l": load_etf_adjusted_series(market_conn, LEV2),
    }


def build_txf_dataset(
    market_conn: sqlite3.Connection,
    taifex_conn: sqlite3.Connection,
    *,
    otm_ratio: float = DEFAULT_PUT_OTM_RATIO,
    min_vol: int = DEFAULT_PUT_MIN_VOL,
    min_oi: int = DEFAULT_PUT_MIN_OI,
) -> dict[str, Any]:
    """組裝 2014-01～2026-12 真實 TXF 連續月 ＋ 真實 TXO Put ＋ 含息 0050 / 00631L 對照資料集。"""
    txf = load_txf_continuous(taifex_conn)
    txo = select_monthly_txo_puts(
        taifex_conn,
        txf["roll_events"],
        otm_ratio=otm_ratio,
        min_vol=min_vol,
        min_oi=min_oi,
    )
    adj_0050 = load_etf_adjusted_series(market_conn, BENCHMARK_ETF_CODE)
    adj_631l = load_etf_adjusted_series(market_conn, LEV2)
    return {
        "mode": "real_txf_txo",
        "days": txf["days"],
        "fut_ret": txf["txf_ret"],
        "signal_index": txf["txf_index"],
        "spot_pts": txf["spot_pts"],
        "spot_ret": txf["txf_ret"],
        "is_roll": txf["is_roll"],
        "exp_last_day": txf["exp_last_day"],
        "txo": txo,
        "bench_0050": adj_0050,
        "bench_00631l": adj_631l,
    }


# ── 三、嚴格防前視之每日回測與保證金／選擇權模擬引擎 ──────────────────────────

def _limit_pct_for_day(day_iso: str) -> float:
    return LIMIT_PRE_PCT if day_iso < LIMIT_CHANGE_DATE else LIMIT_POST_PCT


def _compute_signals(
    signal_index: list[float],
    daily_ret: list[float],
    *,
    sma_win: int,
    hyst_pct: float,
    rv_win: int,
) -> tuple[list[bool | None], list[float | None]]:
    """純截至 t 日收盤資訊計算：200 日線狀態（含遲滯帶）與年化實現波動率 rv20。"""
    n = len(signal_index)
    ma_on: list[bool | None] = [None] * n
    rv_ann: list[float | None] = [None] * n

    h = hyst_pct / 100.0
    state: bool | None = None
    run_sum = 0.0
    for t in range(n):
        run_sum += signal_index[t]
        if t >= sma_win:
            run_sum -= signal_index[t - sma_win]
        if t >= sma_win - 1:
            sma = run_sum / sma_win
            px = signal_index[t]
            if state is None:
                state = px >= sma
            elif state:
                if px < sma * (1.0 - h):
                    state = False
            else:
                if px > sma * (1.0 + h):
                    state = True
            ma_on[t] = state

        if t >= rv_win:
            seg = daily_ret[t - rv_win + 1 : t + 1]
            m = sum(seg) / rv_win
            var = sum((x - m) ** 2 for x in seg) / (rv_win - 1) if rv_win > 1 else 0.0
            rv_ann[t] = math.sqrt(max(0.0, var)) * math.sqrt(252.0)

    return ma_on, rv_ann


def _effective_put_ask(info: dict[str, Any], slip_pct: float) -> float:
    """實盤買進價格：取實盤 best_ask（若合理有效）與 ref × (1 + slip_pct) 之較貴者。

    絕不撿便宜使用無價差結算價；同時避免冷門尾盤單筆異常掛單（> ref × 3.0）扭曲，
    若 best_ask 異常超過 ref × 3.0 時，先與 ref × (1 + max(slip_pct, 25%)) 比對保護。
    """
    ref = float(info.get("ref_price") or 0.0)
    if ref <= 0.0:
        ref = _valid_px(info.get("close"), info.get("settle")) or 0.0
    if ref <= 0.0:
        return 0.0
    floor_px = ref * (1.0 + slip_pct / 100.0)
    ask = float(info.get("best_ask") or 0.0)
    bid = float(info.get("best_bid") or 0.0)
    if ask > 0.0 and (bid <= 0.0 or ask >= bid):
        capped_ask = min(ask, ref * 3.0)
        return max(floor_px, capped_ask)
    return floor_px


def _put_mark_price(
    q: dict[str, float] | None,
    *,
    strike: float,
    spot_pts: float,
    prev_px: float,
) -> float:
    """持有期間每日 mark-to-market 評價（優先實盤 best_bid，其次 close/settle，下限為內含價值）。"""
    intrinsic = max(0.0, strike - spot_pts)
    if q is None:
        return max(intrinsic, prev_px)
    bid = q.get("best_bid", 0.0)
    if bid > 0.0:
        return max(intrinsic, bid)
    px = _valid_px(q.get("close"), q.get("settle"))
    if px is not None:
        return max(intrinsic, px)
    return max(intrinsic, prev_px)


def _ffill_series(days: list[str], mapping: dict[str, float]) -> list[float | None]:
    """將對照 ETF（如 0050、00631L）對齊至目標交易日序列；遇 ETF 暫停交易（如 0050 分割）沿用前值。"""
    out: list[float | None] = []
    last: float | None = None
    for d in days:
        v = mapping.get(d)
        if v is not None:
            last = v
        out.append(last)
    return out


def _daily_to_monthly_returns(days: list[str], equity: list[float], start_idx: int, end_idx: int) -> tuple[list[str], list[float]]:
    """將連續日淨值轉為非重疊自然月（YYYY-MM）報酬百分比序列（%）。"""
    ym_last: dict[str, float] = {}
    ym_order: list[str] = []
    for i in range(start_idx, end_idx + 1):
        ym = days[i][:7]
        if ym not in ym_last:
            ym_order.append(ym)
        ym_last[ym] = equity[i]

    # 首月基準取 start_idx 前一日收盤淨值（即進場前初始淨值 1.0）
    prev_eq = equity[start_idx - 1] if start_idx > 0 else equity[start_idx]
    labels: list[str] = []
    rets: list[float] = []
    for ym in ym_order:
        cur_eq = ym_last[ym]
        r_pct = (cur_eq / prev_eq - 1.0) * 100.0 if prev_eq > 0.0 else 0.0
        labels.append(ym)
        rets.append(round(r_pct, 6))
        prev_eq = cur_eq
    return labels, rets


def simulate_variant(
    dataset: dict[str, Any],
    rf: RiskFree,
    cfg: SimConfig,
    *,
    start_ym: str,
    end_ym: str,
) -> dict[str, Any]:
    """執行單一 R4A 組別之逐日無前視模擬，回傳日淨值、自然月報酬、追繳與成本審計。"""
    days: list[str] = dataset["days"]
    fut_ret: list[float] = dataset["fut_ret"]
    sig_idx: list[float] = dataset["signal_index"]
    spot_pts: list[float] = dataset["spot_pts"]
    is_roll: list[bool] = dataset["is_roll"]
    exp_last_day: dict[str, str] = dataset["exp_last_day"]
    txo: dict[str, Any] | None = dataset["txo"]

    win_indices = [i for i, d in enumerate(days) if start_ym <= d[:7] <= end_ym]
    if len(win_indices) < 20:
        raise ValueError(f"視窗 {start_ym}～{end_ym} 有效交易日不足 20 日（實得 {len(win_indices)} 日）。")
    s_idx, e_idx = win_indices[0], win_indices[-1]
    if s_idx == 0:
        raise ValueError(f"視窗起始日 {days[s_idx]} 之前無任何前置交易日，無法確保防前視。")

    # 基準 R4A_0_syn2x：固定 2.0x 日再平衡合成正 2（沿用 strategy_lab3 公式）
    if cfg.kind == "syn2x":
        b0050 = _ffill_series(days, dataset["bench_0050"])
        eq = [1.0] * len(days)
        for t in range(s_idx, e_idx + 1):
            p0, p1 = b0050[t - 1], b0050[t]
            r_spot = (p1 / p0 - 1.0) if (p0 and p1 and p0 > 0.0) else dataset["spot_ret"][t]
            gap = (dt.date.fromisoformat(days[t]) - dt.date.fromisoformat(days[t - 1])).days
            rf_d = rf.daily_frac(days[t - 1], days[t])
            fee_d = (SYN_FEE_PCT * cfg.cost_mult) / 100.0 * gap / 365.0
            r_syn = cfg.max_leverage * r_spot - (cfg.max_leverage - 1.0) * rf_d - fee_d
            eq[t] = max(eq[t - 1] * (1.0 + r_syn), 0.0)
        m_labels, m_rets = _daily_to_monthly_returns(days, eq, s_idx, e_idx)
        return {
            "id": cfg.variant_id,
            "config": dataclasses.asdict(cfg),
            "start_day": days[s_idx],
            "end_day": days[e_idx],
            "n_days": e_idx - s_idx + 1,
            "month_labels": m_labels,
            "monthly_rets": m_rets,
            "daily_equity": eq[s_idx - 1 : e_idx + 1],
            "daily_mdd_pct": daily_mdd_pct(eq[s_idx - 1 : e_idx + 1]),
            "n_calls": 0,
            "forced_cuts": 0,
            "bust": eq[e_idx] <= 1e-12,
            "bust_at": None,
            "avg_leverage": cfg.max_leverage,
            "roll_count": 0,
            "trade_cost_sum_pct": 0.0,
            "put_cost_sum_pct": 0.0,
            "put_payoff_sum_pct": 0.0,
            "put_trades": 0,
            "put_itm_count": 0,
            "put_missing_rolls": 0,
            "limit_deferrals": 0,
        }

    # 預計算截至 t 日收盤之趨勢與波動訊號（t 日算出的目標僅能於 t+1 日收盤執行！）
    ma_on, rv_ann = _compute_signals(
        sig_idx,
        dataset["spot_ret"],
        sma_win=cfg.sma_win,
        hyst_pct=cfg.hyst_pct,
        rv_win=cfg.rv_win,
    )

    def _target_lev_from_day(sig_t: int) -> float:
        lev = cfg.max_leverage
        if cfg.use_ma:
            st = ma_on[sig_t]
            if st is False:
                return 0.0
        if cfg.use_vol:
            rv = rv_ann[sig_t]
            if rv is not None:
                floor = DEFAULT_RV_FLOOR_PCT / 100.0
                lev = min(lev, (cfg.vol_cap_pct / 100.0) / max(rv, floor))
        return max(0.0, lev)

    fc = (cfg.fut_one_way_pct * cfg.cost_mult) / 100.0
    im = cfg.im_pct / 100.0
    mm = cfg.mm_pct / 100.0
    eff_put_slip = cfg.put_slip_pct * cfg.cost_mult
    eff_put_tx_tax = PUT_TX_TAX_RATE * cfg.cost_mult
    eff_put_settle_tax = PUT_SETTLE_TAX_RATE * cfg.cost_mult
    eff_put_fixed_fee = PUT_FIXED_FEE_NTD * cfg.cost_mult

    # 期初狀態（嚴格防同棒：依 s_idx - 2 訊號於 s_idx - 1 收盤建倉，使 s_idx 當日即有真實曝險）
    cash = 1.0
    init_sig_idx = s_idx - 2 if s_idx >= 2 else s_idx - 1
    init_lev = _target_lev_from_day(init_sig_idx)
    fut_notional = init_lev * cash
    init_cost = fc * fut_notional
    cash -= init_cost
    trade_cost_nav_sum = init_cost
    prev_ma_state = ma_on[init_sig_idx] if cfg.use_ma else True

    # 活躍 Put 持倉：None 或 dict(expiry, strike, units, last_px)
    active_put: dict[str, Any] | None = None
    put_cost_nav_sum = 0.0
    put_payoff_nav_sum = 0.0
    put_trades = 0
    put_itm_count = 0
    put_missing_rolls = 0

    eq = [1.0] * len(days)
    eq[s_idx - 1] = cash

    n_calls = 0
    forced_cuts = 0
    limit_deferrals = 0
    margin_call_pending = False
    bust = False
    bust_at: str | None = None
    lev_samples: list[float] = []
    roll_count = 0

    sel_by_roll = (txo or {}).get("selected_by_roll", {})
    put_quotes = (txo or {}).get("daily_quotes", {})

    for t in range(s_idx, e_idx + 1):
        d = days[t]
        if bust:
            eq[t] = 0.0
            lev_samples.append(0.0)
            continue

        # 1. 未鎖定為原始保證金之超額自由現金依央行無風險利率生息（鎖定保證金維持 0% 活存）+ 期貨當日盯市損益
        rf_d = rf.daily_frac(days[t - 1], d)
        free_cash = max(0.0, cash - im * fut_notional)
        cash += free_cash * rf_d * cfg.free_cash_interest_share
        r_f = fut_ret[t]
        cash += fut_notional * r_f
        fut_notional *= max(0.0, 1.0 + r_f)

        # 2. 更新活躍 Put 當日市值或到期交割
        put_mtm = 0.0
        if active_put is not None:
            p_exp = active_put["expiry"]
            p_strike = active_put["strike"]
            p_units = active_put["units"]
            exp_day = exp_last_day.get(p_exp, "")
            if d == exp_day:
                # 到期日現金結算：以當日到期月近月收盤價結算
                payoff_pts = max(0.0, p_strike - spot_pts[t])
                gross_payoff = p_units * payoff_pts
                if payoff_pts > 0.0:
                    put_itm_count += 1
                    settle_tax = p_units * spot_pts[t] * eff_put_settle_tax
                    fixed_fee = p_units * (eff_put_fixed_fee / TXO_MULTIPLIER)
                    net_payoff = max(0.0, gross_payoff - settle_tax - fixed_fee)
                else:
                    net_payoff = 0.0
                nav_ref = max(cash + gross_payoff, 1e-12)
                cash += net_payoff
                put_payoff_nav_sum += net_payoff / nav_ref
                active_put = None
                put_mtm = 0.0
            else:
                q = put_quotes.get((d, p_exp, p_strike))
                mk = _put_mark_price(q, strike=p_strike, spot_pts=spot_pts[t], prev_px=active_put["last_px"])
                active_put["last_px"] = mk
                put_mtm = p_units * mk

        # 3. 判斷當日是否漲跌停鎖死（鎖漲停不得買入加倉、鎖跌停不得賣出減倉）
        lim = _limit_pct_for_day(d) / 100.0
        locked_up = r_f >= lim
        locked_down = r_f <= -lim

        # 4. 處理前一日收盤觸發的保證金追繳（t 日收盤補保證金或強平）
        if margin_call_pending:
            if cash < im * fut_notional:
                # 若持有 Put，可先依實盤 best_bid 賣出變現救保證金（扣交易稅與賣出滑點）
                if active_put is not None and put_mtm > 0.0:
                    sell_slip = min(0.50, eff_put_slip / 100.0)
                    proceeds = put_mtm * max(0.0, 1.0 - sell_slip - eff_put_tx_tax)
                    nav_ref = max(cash + put_mtm, 1e-12)
                    cash += proceeds
                    put_payoff_nav_sum += proceeds / nav_ref
                    active_put = None
                    put_mtm = 0.0
                if cash < im * fut_notional and fut_notional > 0.0:
                    if locked_down:
                        limit_deferrals += 1
                    else:
                        nav_ref = max(cash + put_mtm, 1e-12)
                        f_new = max(0.0, (cash - fc * fut_notional) / max(im - fc, 1e-6))
                        cut_amt = max(0.0, fut_notional - f_new)
                        c_cut = fc * cut_amt
                        cash -= c_cut
                        trade_cost_nav_sum += c_cut / nav_ref
                        fut_notional = f_new
                        forced_cuts += 1
                        margin_call_pending = False
                else:
                    margin_call_pending = False
            else:
                margin_call_pending = False

        # 5. 檢查是否淨值歸零（斷頭）
        total_eq = cash + put_mtm
        if total_eq <= 0.0:
            bust = True
            bust_at = d
            cash = 0.0
            fut_notional = 0.0
            active_put = None
            eq[t] = 0.0
            lev_samples.append(0.0)
            continue

        # 6. 嚴格防前視部位調整：依據「前一日 t-1 收盤訊號」在「今日 t 收盤」決定是否調倉
        #    - 裸 3x（R4A_1）：僅於月轉倉日重設為 3.0x，月內隨損益自然浮動（真實反映單月急殺追繳風險）
        #    - 200 日線（R4A_2）：月轉倉日重設，月內僅於 200 日線狀態切換時隔日全進／全出
        #    - 波動上限（R4A_3/4/5）：月轉倉日、200 日線切換、目標歸零，或實際槓桿偏離目標 >= 0.20x 時隔日調整
        target_lev = _target_lev_from_day(t - 1)
        cur_ma_state = ma_on[t - 1] if cfg.use_ma else True
        ma_switched = cfg.use_ma and (cur_ma_state != prev_ma_state)
        prev_ma_state = cur_ma_state

        max_safe_notional = max(0.0, (cash / im) * 0.99) if im > 0.0 else total_eq * target_lev
        desired_notional = min(total_eq * target_lev, max_safe_notional)
        cur_lev = fut_notional / total_eq if total_eq > 0.0 else 0.0

        if is_roll[t]:
            # 月轉倉日：平掉舊月期貨、依目標建立次月期貨（兩邊各收一次單邊成本）
            if (locked_down and desired_notional < fut_notional) or (
                locked_up and desired_notional > fut_notional
            ):
                limit_deferrals += 1
            else:
                c_roll = fc * (fut_notional + desired_notional)
                cash -= c_roll
                trade_cost_nav_sum += c_roll / total_eq
                fut_notional = desired_notional
                roll_count += 1
        else:
            need_rebal = (
                ma_switched
                or (target_lev == 0.0 and fut_notional > 1e-9)
                or (cfg.use_ma and target_lev > 0.0 and fut_notional <= 1e-9)
                or (cfg.use_vol and abs(target_lev - cur_lev) >= DEFAULT_VOL_REBAL_BAND)
            )
            if need_rebal:
                delta = desired_notional - fut_notional
                if abs(delta) > 1e-9:
                    if (delta > 0.0 and locked_up) or (delta < 0.0 and locked_down):
                        limit_deferrals += 1
                    else:
                        c_adj = fc * abs(delta)
                        cash -= c_adj
                        trade_cost_nav_sum += c_adj / total_eq
                        fut_notional = desired_notional

        # 7. 若啟用 Put 尾部保險且今日為月轉倉日：與期貨統一嚴格採前一日 t-1 收盤訊號於 t 日收盤買入次月 Put
        if cfg.use_put and txo is not None and is_roll[t] and active_put is None and t < e_idx:
            next_day_lev = _target_lev_from_day(t - 1)
            if next_day_lev > 0.0 and cash > 0.0:
                info = sel_by_roll.get(d)
                if info is None:
                    put_missing_rolls += 1
                else:
                    entry_px = _effective_put_ask(info, eff_put_slip)
                    spot_e = float(info["spot_entry"] or spot_pts[t])
                    if entry_px > 0.0 and spot_e > 0.0:
                        hedge_notional = (cash + put_mtm) * next_day_lev * cfg.put_hedge_ratio
                        units = hedge_notional / spot_e
                        gross_prem = units * entry_px
                        fee = units * (eff_put_fixed_fee / TXO_MULTIPLIER)
                        total_prem = gross_prem * (1.0 + eff_put_tx_tax) + fee
                        # 僅在剩餘現金不破原始保證金的前提下支付權利金
                        avail_cash = max(0.0, cash - im * fut_notional)
                        if 0.0 < avail_cash < total_prem:
                            scale = avail_cash / total_prem
                            units *= scale
                            total_prem = avail_cash
                        if units > 0.0 and total_prem > 0.0 and total_prem <= cash:
                            nav_ref = max(cash + put_mtm, 1e-12)
                            cash -= total_prem
                            put_cost_nav_sum += total_prem / nav_ref
                            put_trades += 1
                            # 買入當晚 mark-to-market 用保守 best_bid（立刻反映買賣價差損耗！）
                            init_mk = float(info["best_bid"] or info["ref_price"])
                            active_put = {
                                "expiry": info["expiry"],
                                "strike": info["strike"],
                                "units": units,
                                "last_px": init_mk,
                            }
                            put_mtm = units * init_mk

        # 8. 收盤再次確認淨值與維持保證金追繳判定
        total_eq = cash + put_mtm
        if total_eq <= 0.0:
            bust = True
            bust_at = d
            cash = 0.0
            fut_notional = 0.0
            active_put = None
            eq[t] = 0.0
            lev_samples.append(0.0)
            continue

        if fut_notional > 0.0 and cash < mm * fut_notional:
            n_calls += 1
            margin_call_pending = True

        eq[t] = total_eq
        lev_samples.append(fut_notional / total_eq if total_eq > 0.0 else 0.0)

    m_labels, m_rets = _daily_to_monthly_returns(days, eq, s_idx, e_idx)
    if bust and bust_at is not None:
        # 歸零當月強制記錄 -100%
        b_ym = bust_at[:7]
        for idx_m, ym in enumerate(m_labels):
            if ym == b_ym:
                m_rets[idx_m] = -100.0
                break

    return {
        "id": cfg.variant_id,
        "config": dataclasses.asdict(cfg),
        "start_day": days[s_idx],
        "end_day": days[e_idx],
        "n_days": e_idx - s_idx + 1,
        "month_labels": m_labels,
        "monthly_rets": m_rets,
        "daily_equity": eq[s_idx - 1 : e_idx + 1],
        "daily_mdd_pct": daily_mdd_pct(eq[s_idx - 1 : e_idx + 1]),
        "n_calls": n_calls,
        "forced_cuts": forced_cuts,
        "bust": bust,
        "bust_at": bust_at,
        "avg_leverage": round(statistics.fmean(lev_samples), 3) if lev_samples else 0.0,
        "roll_count": roll_count,
        "trade_cost_sum_pct": round(trade_cost_nav_sum * 100.0, 3),
        "put_cost_sum_pct": round(put_cost_nav_sum * 100.0, 3),
        "put_payoff_sum_pct": round(put_payoff_nav_sum * 100.0, 3),
        "put_trades": put_trades,
        "put_itm_count": put_itm_count,
        "put_missing_rolls": put_missing_rolls,
        "limit_deferrals": limit_deferrals,
    }


# ── 四、統計評估、邊際增量與參數高原引擎 ──────────────────────────────────────

def _monthly_bench_returns(
    days: list[str],
    etf_map: dict[str, float],
    start_ym: str,
    end_ym: str,
) -> tuple[list[str], list[float], float | None]:
    """將對照 ETF（含息 0050 或實際 00631L）對齊至視窗自然月報酬與日頻 MDD。"""
    ff = _ffill_series(days, etf_map)
    win = [i for i, d in enumerate(days) if start_ym <= d[:7] <= end_ym]
    if not win or win[0] == 0:
        return [], [], None
    s_idx, e_idx = win[0], win[-1]
    base = ff[s_idx - 1]
    if base is None or base <= 0.0:
        # 若該 ETF 較晚掛牌，以視窗首日可得值補齊
        first_valid = next((v for v in ff[s_idx : e_idx + 1] if v is not None and v > 0.0), None)
        if first_valid is None:
            return [], [], None
        base = first_valid
    eq = [1.0] * len(days)
    for i in range(s_idx - 1, e_idx + 1):
        v = ff[i]
        eq[i] = (v / base) if (v is not None and base > 0.0) else eq[max(0, i - 1)]
    labels, rets = _daily_to_monthly_returns(days, eq, s_idx, e_idx)
    return labels, rets, daily_mdd_pct(eq[s_idx - 1 : e_idx + 1])


def _sortino_ann(rets_pct: list[float], per_year: float = 12.0) -> float | None:
    if len(rets_pct) < 3:
        return None
    m = statistics.fmean(rets_pct)
    down = [min(0.0, r) ** 2 for r in rets_pct]
    dd = math.sqrt(sum(down) / len(down))
    if dd <= 1e-12:
        return None
    return round((m / dd) * math.sqrt(per_year), 3)


def _vol_ann(rets_pct: list[float], per_year: float = 12.0) -> float | None:
    if len(rets_pct) < 2:
        return None
    return round(statistics.stdev(rets_pct) * math.sqrt(per_year), 2)


def _trim_top_k_excess(strat: list[float], bench: list[float], k: int = 3) -> dict[str, Any]:
    """扣除超額報酬最高的 k 個月份後，重新檢核年化超額與 Newey-West t 值。"""
    n = min(len(strat), len(bench))
    if n <= k + 3:
        return {"n": 0, "ann_excess_pct": None, "nw_t": None}
    diffs = [(strat[i] - bench[i], i) for i in range(n)]
    drop_idx = {idx for _val, idx in sorted(diffs, key=lambda x: -x[0])[:k]}
    s_keep = [strat[i] for i in range(n) if i not in drop_idx]
    b_keep = [bench[i] for i in range(n) if i not in drop_idx]
    ex_keep = [a - b for a, b in zip(s_keep, b_keep, strict=True)]
    ann_s = _ann_pct(s_keep, 12.0)
    ann_b = _ann_pct(b_keep, 12.0)
    nw = newey_west_t(ex_keep)
    return {
        "n": len(s_keep),
        "ann_excess_pct": round(ann_s - ann_b, 2) if (ann_s is not None and ann_b is not None) else None,
        "nw_t": nw.get("t"),
    }


def _series_metrics(
    rets: list[float],
    bench: list[float],
    syn2: list[float] | None,
    *,
    daily_mdd: float | None,
) -> dict[str, Any]:
    ann = _ann_pct(rets, 12.0)
    b_ann = _ann_pct(bench, 12.0)
    mdd_m = _max_drawdown_pct(rets)
    mdd_use = daily_mdd if daily_mdd is not None else mdd_m
    calmar = round(ann / abs(mdd_use), 3) if (ann is not None and mdd_use is not None and mdd_use < -1e-6) else None
    ex_0050 = [a - b for a, b in zip(rets, bench, strict=True)]
    nw_0050 = newey_west_t(ex_0050)
    trim3 = _trim_top_k_excess(rets, bench, k=3)

    vs_syn2: dict[str, Any] | None = None
    if syn2 is not None and len(syn2) == len(rets):
        s2_ann = _ann_pct(syn2, 12.0)
        ex_s2 = [a - b for a, b in zip(rets, syn2, strict=True)]
        nw_s2 = newey_west_t(ex_s2)
        vs_syn2 = {
            "ann_excess_pct": round(ann - s2_ann, 2) if (ann is not None and s2_ann is not None) else None,
            "nw": nw_s2,
        }

    return {
        "n_months": len(rets),
        "ann_pct": ann,
        "vol_ann_pct": _vol_ann(rets, 12.0),
        "sharpe": _sharpe_ann(rets, 12.0),
        "sortino": _sortino_ann(rets, 12.0),
        "daily_mdd_pct": daily_mdd,
        "monthly_mdd_pct": mdd_m,
        "calmar": calmar,
        "vs_0050": {
            "ann_bench_pct": b_ann,
            "ann_excess_pct": round(ann - b_ann, 2) if (ann is not None and b_ann is not None) else None,
            "nw": nw_0050,
            "trim_top3": trim3,
        },
        "vs_syn2x": vs_syn2,
    }


def _half_period_check(
    labels: list[str],
    rets: list[float],
    bench: list[float],
) -> dict[str, Any]:
    """前後半切分（2014-11～2020-10 vs 2020-11～2026-11）年化超額方向一致性檢核。"""
    h1_s, h1_b, h2_s, h2_b = [], [], [], []
    for ym, r, b in zip(labels, rets, bench, strict=True):
        if ym <= HALF1_END_YM:
            h1_s.append(r)
            h1_b.append(b)
        else:
            h2_s.append(r)
            h2_b.append(b)

    def _ex(a: list[float], b: list[float]) -> float | None:
        if len(a) < 6:
            return None
        aa, ab = _ann_pct(a, 12.0), _ann_pct(b, 12.0)
        return round(aa - ab, 2) if (aa is not None and ab is not None) else None

    e1, e2 = _ex(h1_s, h1_b), _ex(h2_s, h2_b)
    return {
        "half1_months": len(h1_s),
        "half1_ann_excess_pct": e1,
        "half2_months": len(h2_s),
        "half2_ann_excess_pct": e2,
        "both_positive": bool(e1 is not None and e2 is not None and e1 > 0.0 and e2 > 0.0),
    }


def _make_cfg(meta: dict[str, Any], **overrides: Any) -> SimConfig:
    base = {
        "variant_id": meta["id"],
        "kind": meta["kind"],
        "max_leverage": meta["leverage"],
        "use_ma": meta["use_ma"],
        "use_vol": meta["use_vol"],
        "use_put": meta["use_put"],
    }
    base.update(overrides)
    return SimConfig(**base)


def run_plateau_scan(
    dataset: dict[str, Any],
    rf: RiskFree,
    bench_rets: list[float],
    *,
    start_ym: str = MAIN_START_YM,
    end_ym: str = MAIN_END_YM,
    pbo_splits: int = DEFAULT_PBO_SPLITS,
) -> dict[str, Any]:
    """對 R4A_4_ma_vol 核心參數執行 ±20%（81 格點）參數高原掃描，並計算 CSCV PBO、有效試驗數與 DSR。"""
    grid_rows: list[dict[str, Any]] = []
    excess_cols: list[list[float]] = []
    labels: list[str] = []
    ledger_items: list[tuple[str, dict[str, Any]]] = []
    center_sharpe: float | None = None
    center_ann_ex: float | None = None

    for sma in PLATEAU_SMA_GRID:
        for hyst in PLATEAU_HYST_GRID:
            for vcap in PLATEAU_VOL_GRID:
                for rv in PLATEAU_RV_GRID:
                    gid = f"R4A_4_grid_sma{sma}_h{hyst:g}_v{vcap:g}_rv{rv}"
                    cfg = SimConfig(
                        variant_id=gid,
                        kind="fut",
                        max_leverage=BASE_LEVERAGE,
                        use_ma=True,
                        use_vol=True,
                        use_put=False,
                        sma_win=sma,
                        hyst_pct=hyst,
                        vol_cap_pct=vcap,
                        rv_win=rv,
                    )
                    sim = simulate_variant(dataset, rf, cfg, start_ym=start_ym, end_ym=end_ym)
                    rets = sim["monthly_rets"]
                    ex = [a - b for a, b in zip(rets, bench_rets, strict=True)]
                    ann = _ann_pct(rets, 12.0)
                    b_ann = _ann_pct(bench_rets, 12.0)
                    ann_ex = round(ann - b_ann, 2) if (ann is not None and b_ann is not None) else None
                    sh = _sharpe_ann(rets, 12.0)
                    is_center = (
                        sma == DEFAULT_SMA_WIN
                        and hyst == DEFAULT_HYST_PCT
                        and vcap == DEFAULT_VOL_CAP_PCT
                        and rv == DEFAULT_RV_WIN
                    )
                    if is_center:
                        center_sharpe = sh
                        center_ann_ex = ann_ex
                    grid_rows.append(
                        {
                            "id": gid,
                            "sma": sma,
                            "hyst_pct": hyst,
                            "vol_cap_pct": vcap,
                            "rv_win": rv,
                            "is_center": is_center,
                            "ann_pct": ann,
                            "ann_excess_pct": ann_ex,
                            "sharpe": sh,
                            "daily_mdd_pct": sim["daily_mdd_pct"],
                            "n_calls": sim["n_calls"],
                            "bust": sim["bust"],
                        }
                    )
                    excess_cols.append(ex)
                    labels.append(gid)
                    ledger_items.append(
                        (
                            gid,
                            {
                                "round": ROUND_ID,
                                "window": f"{start_ym}~{end_ym}",
                                "sma": sma,
                                "hyst_pct": hyst,
                                "vol_cap_pct": vcap,
                                "rv_win": rv,
                            },
                        )
                    )

    n_grid = len(grid_rows)
    pos_excess = sum(1 for r in grid_rows if (r["ann_excess_pct"] or 0.0) > 0.0)
    within_sharpe_band = 0
    if center_sharpe is not None and center_sharpe > 0.0:
        floor_sh = center_sharpe * 0.75
        within_sharpe_band = sum(
            1
            for r in grid_rows
            if r["sharpe"] is not None and r["sharpe"] >= floor_sh and (r["ann_excess_pct"] or 0.0) > 0.0
        )

    eff = effective_number_of_trials(excess_cols)
    pbo_res = (
        pbo_cscv(excess_cols, n_splits=pbo_splits, metric="sharpe", labels=labels, tie="half")
        if len(excess_cols) >= 2 and len(excess_cols[0]) >= pbo_splits * 2
        else {"pbo": None, "summary": "期數不足以切分 CSCV"}
    )

    per_period_sharpes = [sample_moments(c)["sharpe"] for c in excess_cols]
    valid_sh = [s for s in per_period_sharpes if s is not None]
    sh_std = statistics.stdev(valid_sh) if len(valid_sh) >= 2 else 0.0
    center_idx = next((i for i, r in enumerate(grid_rows) if r["is_center"]), 0)
    dsr_center = deflated_sharpe_ratio(
        excess_cols[center_idx],
        n_trials=eff["conservative"],
        sharpe_std=sh_std,
    )

    ann_ex_vals = [r["ann_excess_pct"] for r in grid_rows if r["ann_excess_pct"] is not None]
    sh_vals = [r["sharpe"] for r in grid_rows if r["sharpe"] is not None]
    pass_rate = round(within_sharpe_band / n_grid * 100.0, 1) if n_grid else 0.0
    pos_rate = round(pos_excess / n_grid * 100.0, 1) if n_grid else 0.0

    return {
        "n_grid": n_grid,
        "center_ann_excess_pct": center_ann_ex,
        "center_sharpe": center_sharpe,
        "positive_excess_count": pos_excess,
        "positive_excess_pct": pos_rate,
        "within_25pct_sharpe_count": within_sharpe_band,
        "within_25pct_sharpe_pct": pass_rate,
        "plateau_passed": bool(pass_rate >= 75.0),
        "ann_excess_min_pct": min(ann_ex_vals) if ann_ex_vals else None,
        "ann_excess_max_pct": max(ann_ex_vals) if ann_ex_vals else None,
        "sharpe_min": min(sh_vals) if sh_vals else None,
        "sharpe_max": max(sh_vals) if sh_vals else None,
        "effective_trials": eff,
        "pbo_cscv": pbo_res,
        "center_dsr": dsr_center,
        "ledger_items": ledger_items,
    }


def _tracking_error_real_vs_proxy(
    txf_ds: dict[str, Any],
    proxy_ds: dict[str, Any],
    rf: RiskFree,
    *,
    start_ym: str,
    end_ym: str,
) -> dict[str, Any]:
    """並排比較「真實 TXF 連續月 3x」與「含息 0050 持有成本代理 3x」於主實證窗之追蹤差異。"""
    cfg = SimConfig(variant_id="R4A_1_fut3x", kind="fut", max_leverage=BASE_LEVERAGE)
    real_sim = simulate_variant(txf_ds, rf, cfg, start_ym=start_ym, end_ym=end_ym)
    prox_sim = simulate_variant(proxy_ds, rf, cfg, start_ym=start_ym, end_ym=end_ym)
    r_map = dict(zip(real_sim["month_labels"], real_sim["monthly_rets"], strict=True))
    p_map = dict(zip(prox_sim["month_labels"], prox_sim["monthly_rets"], strict=True))
    common = [ym for ym in real_sim["month_labels"] if ym in p_map]
    rr = [r_map[ym] for ym in common]
    pp = [p_map[ym] for ym in common]
    diff = [a - b for a, b in zip(rr, pp, strict=True)]
    ann_r = _ann_pct(rr, 12.0)
    ann_p = _ann_pct(pp, 12.0)
    te = round(statistics.stdev(diff) * math.sqrt(12.0), 2) if len(diff) >= 2 else None
    corr = None
    if len(rr) >= 3:
        mr, mp = statistics.fmean(rr), statistics.fmean(pp)
        vr = sum((x - mr) ** 2 for x in rr)
        vp = sum((x - mp) ** 2 for x in pp)
        if vr > 1e-12 and vp > 1e-12:
            corr = round(sum((x - mr) * (y - mp) for x, y in zip(rr, pp, strict=True)) / math.sqrt(vr * vp), 4)
    return {
        "n_months": len(common),
        "real_txf_3x_ann_pct": ann_r,
        "proxy_0050_3x_ann_pct": ann_p,
        "ann_diff_real_minus_proxy_pp": round(ann_r - ann_p, 2) if (ann_r is not None and ann_p is not None) else None,
        "monthly_corr": corr,
        "tracking_error_ann_pct": te,
        "real_txf_3x_mdd_pct": real_sim["daily_mdd_pct"],
        "proxy_0050_3x_mdd_pct": prox_sim["daily_mdd_pct"],
    }


def _evaluate_verdict(
    row: dict[str, Any],
    *,
    stress_row: dict[str, Any] | None,
    stress_bench_mdd_pct: float | None,
    pbo_val: float | None,
    plateau_passed: bool,
) -> dict[str, Any]:
    """依事前設計規格書第四節統一判準自動裁決，零事後微調。"""
    m = row["metrics"]
    ex1 = m["vs_0050"]["ann_excess_pct"]
    ex2 = row["cost_stress"].get("2x", {}).get("ann_excess_vs_0050_pct")
    trim3_ex = m["vs_0050"]["trim_top3"].get("ann_excess_pct")
    holm_p = row.get("holm_p_vs_0050")
    rw_p = row.get("rw_stepm_p_vs_0050")
    half_ok = row["half_split"]["both_positive"]
    stress_bust = bool(stress_row["bust"]) if stress_row is not None else False
    main_bust = bool(row["bust"])

    # 壓力窗 MDD 閘門（fail-closed）：2006–2014 日頻 MDD 劣於含息 0050 不超過 5 個百分點；
    # 若未執行壓力窗或該組無歷史 TXO 報價，一律標為 False，不得宣稱通過 A 級。
    stress_mdd_ok = False
    if stress_row is not None and stress_bench_mdd_pct is not None and stress_row.get("status") == "ok":
        smdd = (stress_row.get("metrics") or {}).get("daily_mdd_pct")
        stress_mdd_ok = bool(smdd is not None and smdd >= stress_bench_mdd_pct - 5.0)

    checks = {
        "g1_excess_pos_1x": bool(ex1 is not None and ex1 > 0.0),
        "g2_excess_pos_2x": bool(ex2 is not None and ex2 > 0.0),
        "g3_holm_p_le_005": bool(holm_p is not None and holm_p <= 0.05),
        "g4_rw_stepm_p_le_005": bool(rw_p is not None and rw_p <= 0.05),
        "g5_pbo_lt_040": bool(pbo_val is not None and pbo_val < 0.40),
        "g6_trim_top3_pos": bool(trim3_ex is not None and trim3_ex > 0.0),
        "g7_half_split_consistent": half_ok,
        "g8a_zero_bust": not main_bust and not stress_bust,
        "g8b_stress_mdd_gate": stress_mdd_ok,
        "g9_plateau_robust": plateau_passed if row["id"] in ("R4A_4_ma_vol", "R4A_5_ma_vol_put") else True,
    }

    if main_bust or stress_bust or not checks["g1_excess_pos_1x"] or not checks["g2_excess_pos_2x"]:
        tier = "C"
        label = "C：未獲支持（觸發成本或斷頭證偽條件）"
    elif all(checks.values()):
        tier = "A"
        label = "A：全閘門通過（可依 7 折預期折價評估轉入 6 個月紙上樣本外追蹤）"
    elif not checks["g3_holm_p_le_005"] or not checks["g4_rw_stepm_p_le_005"]:
        tier = "C"
        label = "C：未獲支持（多重檢定 p > 0.05）"
    elif not checks["g8b_stress_mdd_gate"]:
        tier = "B"
        label = "B：主窗過關但 2006–2014 壓力窗回撤超標（劣於 0050 逾 5 pp），不列通過"
    else:
        tier = "B"
        label = "B：部分穩健閘門未過，維持研究觀察"

    return {"tier": tier, "label": label, "checks": checks}


# ── 五、主流程與報告生成 ──────────────────────────────────────────────────────

def _data_fingerprint(market_conn: sqlite3.Connection, taifex_conn: sqlite3.Connection) -> str:
    m_max = market_conn.execute("SELECT MAX(date) FROM market_quotes WHERE code='0050'").fetchone()[0] or ""
    t_max = taifex_conn.execute("SELECT MAX(date) FROM txf_daily WHERE session='一般'").fetchone()[0] or ""
    o_cnt = taifex_conn.execute("SELECT COUNT(*) FROM txo_daily WHERE session='一般' AND cp='P'").fetchone()[0] or 0
    return f"0050:{m_max}|txf:{t_max}|txo_p:{o_cnt}"


def run_r4a_ablation(
    *,
    market_db: Path | None = None,
    taifex_db: Path | None = None,
    trial_ledger: Path | str | None = None,
    prereg_dir: Path | None = None,
    report_dir: Path | None = None,
    record_ledger: bool = True,
    require_prereg: bool = True,
    rw_boot: int = DEFAULT_RW_BOOT,
    pbo_splits: int = DEFAULT_PBO_SPLITS,
    main_start_ym: str = MAIN_START_YM,
    main_end_ym: str = MAIN_END_YM,
    stress_start_ym: str = STRESS_START_YM,
    stress_end_ym: str = STRESS_END_YM,
    run_stress_window: bool = True,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """執行 R4 支線 A 完整 6 組消融、雙視窗、參數高原與統計防自欺驗證。"""
    lp = Path(trial_ledger) if trial_ledger is not None else default_ledger_path()
    reg = registration_state(trial_ledger=lp, prereg_dir=prereg_dir)
    if require_prereg and not reg["ready"]:
        raise PermissionError(
            "R4 支線 A 尚未完成事前登記，或程式碼雜湊已與登記不符；"
            "請先執行 `python -X utf8 -m holdings.strategy_lab4 --register` 後再跑 `--run`。"
        )

    m_path = market_db if market_db is not None else DEFAULT_MARKET_DB
    t_path = taifex_db if taifex_db is not None else DEFAULT_TAIFEX_DB
    rf_cbc = RiskFree.load()

    with _open_ro_sqlite(m_path) as m_conn, _open_ro_sqlite(t_path) as t_conn:
        fp = _data_fingerprint(m_conn, t_conn)
        txf_ds = build_txf_dataset(m_conn, t_conn)
        proxy_ds = build_proxy_dataset(m_conn, rf_cbc) if run_stress_window else None

    # 主實證窗基準（含息 0050 與實際 00631L）
    b0050_labels, b0050_rets, b0050_mdd = _monthly_bench_returns(
        txf_ds["days"], txf_ds["bench_0050"], main_start_ym, main_end_ym
    )
    _b631l_labels, b631l_rets, b631l_mdd = _monthly_bench_returns(
        txf_ds["days"], txf_ds["bench_00631l"], main_start_ym, main_end_ym
    )

    # 執行 6 組主實證窗（含 1x / 2x / 3x 成本壓力）
    main_sims: dict[str, dict[str, Any]] = {}
    cost_stress_map: dict[str, dict[str, dict[str, Any]]] = {}
    for meta in VARIANT_META:
        vid = meta["id"]
        sim1 = simulate_variant(txf_ds, rf_cbc, _make_cfg(meta, cost_mult=1.0), start_ym=main_start_ym, end_ym=main_end_ym)
        main_sims[vid] = sim1
        cs: dict[str, dict[str, Any]] = {}
        for cm in COST_MULT_SCENARIOS:
            tag = f"{int(cm)}x"
            s_cm = sim1 if cm == 1.0 else simulate_variant(
                txf_ds, rf_cbc, _make_cfg(meta, cost_mult=cm), start_ym=main_start_ym, end_ym=main_end_ym
            )
            ann_cm = _ann_pct(s_cm["monthly_rets"], 12.0)
            b_ann = _ann_pct(b0050_rets, 12.0)
            cs[tag] = {
                "ann_pct": ann_cm,
                "ann_excess_vs_0050_pct": round(ann_cm - b_ann, 2) if (ann_cm is not None and b_ann is not None) else None,
                "daily_mdd_pct": s_cm["daily_mdd_pct"],
                "n_calls": s_cm["n_calls"],
                "bust": s_cm["bust"],
            }
        cost_stress_map[vid] = cs

    syn2_rets = main_sims["R4A_0_syn2x"]["monthly_rets"]

    # 歷史壓力窗（2006-03～2014-10，R4A_0～R4A_4）
    stress_rows: dict[str, dict[str, Any]] = {}
    stress_bench: dict[str, Any] = {}
    if run_stress_window and proxy_ds is not None:
        _sb_labels, sb_rets, sb_mdd = _monthly_bench_returns(
            proxy_ds["days"], proxy_ds["bench_0050"], stress_start_ym, stress_end_ym
        )
        stress_bench = {
            "window": [stress_start_ym, stress_end_ym],
            "n_months": len(sb_rets),
            "ann_0050_pct": _ann_pct(sb_rets, 12.0),
            "daily_mdd_0050_pct": sb_mdd,
        }
        s_syn2 = simulate_variant(
            proxy_ds, rf_cbc, _make_cfg(VARIANT_META[0]), start_ym=stress_start_ym, end_ym=stress_end_ym
        )
        for meta in VARIANT_META:
            vid = meta["id"]
            if meta["use_put"]:
                stress_rows[vid] = {
                    "id": vid,
                    "status": "unavailable_no_txo_history",
                    "note": "2014 年前本機無真實 TXO 選擇權實盤報價，依誠實退路不以理論價冒充。",
                    "bust": False,
                }
                continue
            s_sim = s_syn2 if vid == "R4A_0_syn2x" else simulate_variant(
                proxy_ds, rf_cbc, _make_cfg(meta), start_ym=stress_start_ym, end_ym=stress_end_ym
            )
            s_met = _series_metrics(
                s_sim["monthly_rets"], sb_rets, s_syn2["monthly_rets"], daily_mdd=s_sim["daily_mdd_pct"]
            )
            stress_rows[vid] = {
                "id": vid,
                "status": "ok",
                "metrics": s_met,
                "n_calls": s_sim["n_calls"],
                "forced_cuts": s_sim["forced_cuts"],
                "bust": s_sim["bust"],
                "bust_at": s_sim["bust_at"],
                "avg_leverage": s_sim["avg_leverage"],
            }

    # 多重檢定：Holm 逐步校正 + Romano-Wolf StepM（對含息 0050 與對合成正 2）
    nw_p_0050: dict[str, float] = {}
    nw_p_syn2: dict[str, float] = {}
    ex_cols_0050: list[list[float]] = []
    ex_cols_syn2: list[list[float]] = []
    vids_order = [m["id"] for m in VARIANT_META]
    metrics_by_id: dict[str, dict[str, Any]] = {}

    for vid in vids_order:
        rets = main_sims[vid]["monthly_rets"]
        met = _series_metrics(rets, b0050_rets, syn2_rets, daily_mdd=main_sims[vid]["daily_mdd_pct"])
        metrics_by_id[vid] = met
        p0 = met["vs_0050"]["nw"].get("p_one_sided")
        nw_p_0050[vid] = float(p0) if p0 is not None else 1.0
        if vid != "R4A_0_syn2x":
            ps = (met["vs_syn2x"] or {}).get("nw", {}).get("p_one_sided")
            nw_p_syn2[vid] = float(ps) if ps is not None else 1.0
        ex_cols_0050.append([a - b for a, b in zip(rets, b0050_rets, strict=True)])
        ex_cols_syn2.append([a - b for a, b in zip(rets, syn2_rets, strict=True)])

    holm_0050 = holm_adjust(nw_p_0050, m_total=len(vids_order))
    holm_syn2 = holm_adjust(nw_p_syn2, m_total=len(vids_order) - 1)
    rw_0050 = romano_wolf_stepm(ex_cols_0050, labels=vids_order, alpha=0.05, n_boot=rw_boot)
    rw_0050_map = {r["label"]: r["p_adjusted"] for r in rw_0050["results"]}
    rw_syn2 = romano_wolf_stepm(ex_cols_syn2[1:], labels=vids_order[1:], alpha=0.05, n_boot=rw_boot)
    rw_syn2_map = {r["label"]: r["p_adjusted"] for r in rw_syn2["results"]}

    # ±20% 參數高原掃描（81 格點）與 CSCV PBO
    plateau = run_plateau_scan(txf_ds, rf_cbc, b0050_rets, start_ym=main_start_ym, end_ym=main_end_ym, pbo_splits=pbo_splits)
    pbo_val = plateau["pbo_cscv"].get("pbo")

    # 正交邊際增量表（R4A_2-1、R4A_3-1、R4A_4-2、R4A_5-4）
    marginal_rows: list[dict[str, Any]] = []
    for hi_id, lo_id, desc in MARGINAL_PAIRS:
        hi_r = main_sims[hi_id]["monthly_rets"]
        lo_r = main_sims[lo_id]["monthly_rets"]
        diff = [a - b for a, b in zip(hi_r, lo_r, strict=True)]
        nw = newey_west_t(diff)
        hi_m, lo_m = metrics_by_id[hi_id], metrics_by_id[lo_id]
        d_ann = round((hi_m["ann_pct"] or 0.0) - (lo_m["ann_pct"] or 0.0), 2)
        d_sh = round((hi_m["sharpe"] or 0.0) - (lo_m["sharpe"] or 0.0), 3)
        d_mdd = round((hi_m["daily_mdd_pct"] or 0.0) - (lo_m["daily_mdd_pct"] or 0.0), 2)
        marginal_rows.append(
            {
                "pair": f"{hi_id} − {lo_id}",
                "meaning": desc,
                "delta_ann_pp": d_ann,
                "delta_sharpe": d_sh,
                "delta_mdd_pp": d_mdd,
                "monthly_mean_diff_pct": nw.get("mean"),
                "nw_t": nw.get("t"),
                "nw_p_one_sided": nw.get("p_one_sided"),
            }
        )

    # Put 避險比例 × 滑點敏感度矩陣（R4A_5）
    put_meta = VARIANT_META[-1]
    put_sensitivity: list[dict[str, Any]] = []
    for hr in PUT_HEDGE_SENSITIVITY:
        for slp in PUT_SLIP_SENSITIVITY:
            s_p = simulate_variant(
                txf_ds,
                rf_cbc,
                _make_cfg(put_meta, put_hedge_ratio=hr, put_slip_pct=slp),
                start_ym=main_start_ym,
                end_ym=main_end_ym,
            )
            m_p = _series_metrics(s_p["monthly_rets"], b0050_rets, syn2_rets, daily_mdd=s_p["daily_mdd_pct"])
            put_sensitivity.append(
                {
                    "hedge_ratio_pct": round(hr * 100),
                    "slip_pct": slp,
                    "ann_pct": m_p["ann_pct"],
                    "sharpe": m_p["sharpe"],
                    "daily_mdd_pct": m_p["daily_mdd_pct"],
                    "put_cost_sum_pct": s_p["put_cost_sum_pct"],
                    "put_payoff_sum_pct": s_p["put_payoff_sum_pct"],
                    "delta_ann_vs_r4a4_pp": round(
                        (m_p["ann_pct"] or 0.0) - (metrics_by_id["R4A_4_ma_vol"]["ann_pct"] or 0.0), 2
                    ),
                }
            )

    # 保證金門檻敏感度（針對 R4A_1 與 R4A_4）
    margin_sensitivity: list[dict[str, Any]] = []
    for target_vid in ("R4A_1_fut3x", "R4A_4_ma_vol"):
        meta = next(m for m in VARIANT_META if m["id"] == target_vid)
        for im_v, mm_v in ((IM_PCT, MM_PCT), *MARGIN_SENSITIVITY):
            s_m = simulate_variant(
                txf_ds,
                rf_cbc,
                _make_cfg(meta, im_pct=im_v, mm_pct=mm_v),
                start_ym=main_start_ym,
                end_ym=main_end_ym,
            )
            margin_sensitivity.append(
                {
                    "id": target_vid,
                    "im_pct": im_v,
                    "mm_pct": mm_v,
                    "ann_pct": _ann_pct(s_m["monthly_rets"], 12.0),
                    "daily_mdd_pct": s_m["daily_mdd_pct"],
                    "n_calls": s_m["n_calls"],
                    "forced_cuts": s_m["forced_cuts"],
                    "bust": s_m["bust"],
                }
            )

    # 無風險利率敏感度（對 R4A_4_ma_vol）
    rf_sensitivity: list[dict[str, Any]] = []
    m_r4a4 = next(m for m in VARIANT_META if m["id"] == "R4A_4_ma_vol")
    for rf_tag, rf_obj in [("rf_cbc", rf_cbc), *((f"rf_{v:g}%", RiskFree.constant(v)) for v in RF_FIXED_SCENARIOS)]:
        s_rf = simulate_variant(txf_ds, rf_obj, _make_cfg(m_r4a4), start_ym=main_start_ym, end_ym=main_end_ym)
        rf_sensitivity.append(
            {
                "rf": rf_tag,
                "ann_pct": _ann_pct(s_rf["monthly_rets"], 12.0),
                "sharpe": _sharpe_ann(s_rf["monthly_rets"], 12.0),
                "daily_mdd_pct": s_rf["daily_mdd_pct"],
            }
        )

    # 真實 TXF vs 0050 代理模型追蹤誤差
    tracking = (
        _tracking_error_real_vs_proxy(txf_ds, proxy_ds, rf_cbc, start_ym=main_start_ym, end_ym=main_end_ym)
        if proxy_ds is not None
        else None
    )

    # 彙整主表並進行統一判準裁決
    rows: list[dict[str, Any]] = []
    for meta in VARIANT_META:
        vid = meta["id"]
        sim = main_sims[vid]
        row: dict[str, Any] = {
            "id": vid,
            "name": meta["name"],
            "metrics": metrics_by_id[vid],
            "holm_p_vs_0050": holm_0050.get(vid),
            "rw_stepm_p_vs_0050": rw_0050_map.get(vid),
            "holm_p_vs_syn2x": holm_syn2.get(vid) if vid != "R4A_0_syn2x" else None,
            "rw_stepm_p_vs_syn2x": rw_syn2_map.get(vid) if vid != "R4A_0_syn2x" else None,
            "half_split": _half_period_check(sim["month_labels"], sim["monthly_rets"], b0050_rets),
            "cost_stress": cost_stress_map[vid],
            "n_calls": sim["n_calls"],
            "forced_cuts": sim["forced_cuts"],
            "bust": sim["bust"],
            "bust_at": sim["bust_at"],
            "avg_leverage": sim["avg_leverage"],
            "roll_count": sim["roll_count"],
            "trade_cost_sum_pct": sim["trade_cost_sum_pct"],
            "put_cost_sum_pct": sim["put_cost_sum_pct"],
            "put_payoff_sum_pct": sim["put_payoff_sum_pct"],
            "put_trades": sim["put_trades"],
            "put_itm_count": sim["put_itm_count"],
            "put_missing_rolls": sim["put_missing_rolls"],
            "limit_deferrals": sim["limit_deferrals"],
        }
        row["verdict"] = _evaluate_verdict(
            row,
            stress_row=stress_rows.get(vid),
            stress_bench_mdd_pct=stress_bench.get("daily_mdd_0050_pct"),
            pbo_val=pbo_val,
            plateau_passed=plateau["plateau_passed"],
        )
        rows.append(row)

    # 全部主變體與 81 格點參數高原一律寫入 trial_ledger，並記錄本次不可抹滅的執行編號（run_no）
    ledger_info: dict[str, Any] = {"recorded": False}
    run_no = int(reg.get("runs") or 0) + 1
    if record_ledger:
        items = [
            (r["id"], {"round": ROUND_ID, "window": f"{main_start_ym}~{main_end_ym}", "variant": r["id"]})
            for r in rows
        ] + plateau["ledger_items"]
        rec = record_trials_once(items, kind=LEDGER_KIND_TRIAL, data_fingerprint=fp, path=lp)
        record_trial(
            kind=LEDGER_KIND_RUN,
            strategy_id=ROUND_ID,
            params={"round": ROUND_ID, "spec_hash": reg["current_hash"], "run_no": run_no},
            data_fingerprint=fp,
            path=lp,
        )
        ledger_info = {
            "recorded": True,
            "run_no": run_no,
            "added": rec["added"],
            "skipped_existing": rec["skipped_existing"],
            "summary": summarize_trials(kind=LEDGER_KIND_TRIAL, path=lp),
        }

    family_audit = family_audit_summary(lp)
    plateau_pub = {k: v for k, v in plateau.items() if k != "ledger_items"}
    result: dict[str, Any] = {
        "ready": True,
        "round": ROUND_ID,
        "run_no": run_no,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "data_fingerprint": fp,
        "registration": reg,
        "family_audit": family_audit,
        "ledger": ledger_info,
        "txo_audit": (txf_ds["txo"] or {}).get("audit"),
        "window_main": {
            "first": b0050_labels[0] if b0050_labels else main_start_ym,
            "last": b0050_labels[-1] if b0050_labels else main_end_ym,
            "n_months": len(b0050_rets),
        },
        "benchmarks": {
            "0050": {
                "ann_pct": _ann_pct(b0050_rets, 12.0),
                "vol_ann_pct": _vol_ann(b0050_rets, 12.0),
                "sharpe": _sharpe_ann(b0050_rets, 12.0),
                "daily_mdd_pct": b0050_mdd,
            },
            "00631L": {
                "n_months": len(b631l_rets),
                "ann_pct": _ann_pct(b631l_rets, 12.0),
                "vol_ann_pct": _vol_ann(b631l_rets, 12.0),
                "sharpe": _sharpe_ann(b631l_rets, 12.0),
                "daily_mdd_pct": b631l_mdd,
            },
        },
        "rows": rows,
        "marginal": marginal_rows,
        "stress_window": {"benchmark": stress_bench, "rows": stress_rows},
        "rw_stepm_vs_0050": {k: v for k, v in rw_0050.items() if k != "results"},
        "rw_stepm_vs_syn2x": {k: v for k, v in rw_syn2.items() if k != "results"},
        "plateau": plateau_pub,
        "put_sensitivity": put_sensitivity,
        "margin_sensitivity": margin_sensitivity,
        "rf_sensitivity": rf_sensitivity,
        "tracking_real_vs_proxy": tracking,
        "disclaimer": DISCLAIMER,
    }

    md_text = render_markdown(result)
    assert_clean_debate(md_text)

    if report_dir is not None or record_ledger:
        out_dir = report_dir if report_dir is not None else REPORT_DIR
        out_dir.mkdir(parents=True, exist_ok=True)
        day_tag = (today or dt.date.today()).strftime("%Y%m%d")
        hash_tag = reg["current_hash"][:12]
        stem = f"strategy_lab_r4a_{ROUND_ID}_{hash_tag}_run{run_no}_{day_tag}"
        md_path = out_dir / f"{stem}.md"
        json_path = out_dir / f"{stem}.json"
        md_path.write_text(md_text, encoding="utf-8")
        json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        result["markdown_path"] = str(md_path)
        result["json_path"] = str(json_path)

    return result


def _fmt(v: Any, suffix: str = "", sign: bool = False) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:+.2f}{suffix}" if sign else f"{v:.2f}{suffix}"
    return f"{v}{suffix}"


def render_markdown(res: dict[str, Any]) -> str:
    """產出零買賣禁語、零 LaTeX 之 R4 支線 A 實證報告。"""
    w = res["window_main"]
    b0 = res["benchmarks"]["0050"]
    b2 = res["benchmarks"]["00631L"]
    txo = res.get("txo_audit") or {}
    pl = res["plateau"]
    pbo = pl["pbo_cscv"]
    eff = pl["effective_trials"]
    dsr = pl["center_dsr"]
    reg = res["registration"]
    fam = res.get("family_audit") or {}
    run_no = res.get("run_no", 1)
    preregs_txt = "；".join(
        f"{p['strategy_id']}（{p['ts']}，{p['param_hash']}）" for p in fam.get("preregs", [])
    ) or "（測試無帳本）"

    lines: list[str] = [
        "# 策略實證第 4 輪支線 A：台指期動態槓桿逐組件正交消融報告",
        "",
        f"- 產生時間：{res['generated_at']}；資料指紋：`{res['data_fingerprint']}`",
        f"- 事前登記輪次：`{res['round']}`（第 `{run_no}` 次執行）；規格雜湊：`{reg['current_hash'][:16]}`（登記時間：{reg.get('registered_at') or '測試模式'}）",
        (
            f"- R4A 家族稽核軌跡（全帳本公開揭露）：共 `{fam.get('n_prereg_rounds', 0)}` 輪事前登記、"
            f"累計不重複試驗 `{fam.get('cumulative_distinct_trials', 0)}` 筆；歷次登記：{preregs_txt}"
        ),
        f"- 主實證窗：`{w['first']} ～ {w['last']}`（{w['n_months']} 個自然月，100% 真實期交所 TXF 一般盤連續月 ＋ 真實 TXO 10% OTM 月選 Put 實盤報價；2014-01～2014-10 為 200 日均線暖機）",
        (
            f"- 真實 TXO 選權資料稽核：全資料共 `{txo.get('total_rolls')}` 次月轉倉覆蓋 `{txo.get('covered')}/{txo.get('total_rolls')}`"
            f"（`{txo.get('coverage_pct')}%`；主實證窗涵蓋 `{w['n_months']}` 個月；精準命中 {txo.get('exact_ok')} 次、流動性順移 {txo.get('shifted_liquidity')} 次、缺漏 {txo.get('missing')} 次；"
            f"實盤 best_ask 相對收盤價中位加價 `{txo.get('ask_vs_ref_median_pct')}%`、95 分位 `{txo.get('ask_vs_ref_p95_pct')}%`）"
        ),
        (
            "- 口徑與規格書對齊註記：壓力窗採 `2006-03` 起算（0050 自 `2005-05-09` 起留足 200 交易日暖機）；"
            "主窗收於最新完整月 `2026-11`，前後半期等長切 `2014-11～2020-10`（72 月）vs `2020-11～2026-11`（73 月）；"
            "參數高原門檻依規格書第四節採 `>= 75%`；SMA240 格點於主窗前 36 日尚在暖機期採多頭基準。"
        ),
        (
            f"- 同期基準參考：含息 `0050` 年化 `{_fmt(b0['ann_pct'], '%')}`（Sharpe `{b0['sharpe']}`、日頻 MDD `{_fmt(b0['daily_mdd_pct'], '%')}`）；"
            f"實際 `00631L` 年化 `{_fmt(b2['ann_pct'], '%')}`（Sharpe `{b2['sharpe']}`、日頻 MDD `{_fmt(b2['daily_mdd_pct'], '%')}`）"
        ),
        "",
        "## 一、主實證窗 6 組正交消融總表（2014-11～2026-11，嚴格 t+1 收盤成交）",
        "",
        "| 組別 | 年化報酬 | 年化波動 | Sharpe | Sortino | 日頻 MDD | Calmar | 平均槓桿 | 對 0050 超額 | NW t | Holm p | RW StepM p | 2x 費稅超額 | 3x 費稅超額 | 扣前 3 月超額 | 追繳／強平 | 最終判定 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for r in res["rows"]:
        m = r["metrics"]
        v0 = m["vs_0050"]
        cs2 = r["cost_stress"].get("2x", {})
        cs3 = r["cost_stress"].get("3x", {})
        lines.append(
            "| {id} | {ann} | {vol} | {sh} | {so} | {mdd} | {cal} | {lev}x | {ex0} | {nwt} | {hp} | {rwp} | {e2} | {e3} | {t3} | {cf} | {vd} |".format(
                id=r["id"],
                ann=_fmt(m["ann_pct"], "%"),
                vol=_fmt(m["vol_ann_pct"], "%"),
                sh=m["sharpe"] if m["sharpe"] is not None else "—",
                so=m["sortino"] if m["sortino"] is not None else "—",
                mdd=_fmt(m["daily_mdd_pct"], "%"),
                cal=m["calmar"] if m["calmar"] is not None else "—",
                lev=r["avg_leverage"],
                ex0=_fmt(v0["ann_excess_pct"], "%", sign=True),
                nwt=v0["nw"].get("t") if v0["nw"].get("t") is not None else "—",
                hp=r["holm_p_vs_0050"] if r["holm_p_vs_0050"] is not None else "—",
                rwp=r["rw_stepm_p_vs_0050"] if r["rw_stepm_p_vs_0050"] is not None else "—",
                e2=_fmt(cs2.get("ann_excess_vs_0050_pct"), "%", sign=True),
                e3=_fmt(cs3.get("ann_excess_vs_0050_pct"), "%", sign=True),
                t3=_fmt(v0["trim_top3"].get("ann_excess_pct"), "%", sign=True),
                cf=f"{r['n_calls']}／{r['forced_cuts']}",
                vd=r["verdict"]["label"],
            )
        )

    lines += [
        "",
        "## 二、逐組件正交邊際貢獻拆解（破除多組件混包）",
        "",
        "| 對比組 | 經濟意涵 | 年化報酬差 | Sharpe 差 | 日頻 MDD 改善 | 月均差額 | NW t 值 | 單尾 p 值 |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for mg in res["marginal"]:
        lines.append(
            f"| `{mg['pair']}` | {mg['meaning']} | {mg['delta_ann_pp']:+.2f} pp | {mg['delta_sharpe']:+.3f} | "
            f"{mg['delta_mdd_pp']:+.2f} pp | {_fmt(mg['monthly_mean_diff_pct'], '%', sign=True)} | "
            f"{mg['nw_t'] if mg['nw_t'] is not None else '—'} | "
            f"{mg['nw_p_one_sided'] if mg['nw_p_one_sided'] is not None else '—'} |"
        )

    # 歷史壓力窗
    sw = res.get("stress_window") or {}
    sb = sw.get("benchmark") or {}
    if sb:
        lines += [
            "",
            f"## 三、歷史跨體制壓力窗（{sb['window'][0]}～{sb['window'][1]}，涵蓋 2008 金融海嘯與 2011 歐債危機）",
            "",
            f"- 採用含息 `0050` 持有成本代理模型（`r_0050 - rf`）；同期含息 `0050` 年化 `{_fmt(sb.get('ann_0050_pct'), '%')}`、日頻 MDD `{_fmt(sb.get('daily_mdd_0050_pct'), '%')}`。",
            "",
            "| 組別 | 狀態 | 壓力窗年化 | 對 0050 超額 | Sharpe | 日頻 MDD | 平均槓桿 | 追繳／強平 | 歸零（斷頭） |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
        for meta in VARIANT_META:
            sr = (sw.get("rows") or {}).get(meta["id"]) or {}
            if sr.get("status") != "ok":
                lines.append(f"| {meta['id']} | 誠實退路 | — | — | — | — | — | — | {sr.get('note', '無資料')} |")
                continue
            sm = sr["metrics"]
            bust_txt = f"是（{sr['bust_at']}）" if sr["bust"] else "否（0 次）"
            lines.append(
                f"| {meta['id']} | 代理實證 | {_fmt(sm['ann_pct'], '%')} | {_fmt(sm['vs_0050']['ann_excess_pct'], '%', sign=True)} | "
                f"{sm['sharpe'] if sm['sharpe'] is not None else '—'} | {_fmt(sm['daily_mdd_pct'], '%')} | "
                f"{sr['avg_leverage']}x | {sr['n_calls']}／{sr['forced_cuts']} | {bust_txt} |"
            )

    # 前後半期切分與 Put 敏感度
    lines += [
        "",
        "## 四、前後半期穩定度（2014-11～2020-10 vs 2020-11～2026-11）",
        "",
        "| 組別 | 前半期月數 | 前半期對 0050 超額 | 後半期月數 | 後半期對 0050 超額 | 兩段同正 |",
        "| :--- | ---: | ---: | ---: | ---: | :--- |",
    ]
    for r in res["rows"]:
        hs = r["half_split"]
        lines.append(
            f"| {r['id']} | {hs['half1_months']} | {_fmt(hs['half1_ann_excess_pct'], '%', sign=True)} | "
            f"{hs['half2_months']} | {_fmt(hs['half2_ann_excess_pct'], '%', sign=True)} | "
            f"{'是' if hs['both_positive'] else '否'} |"
        )

    lines += [
        "",
        "## 五、±20% 參數高原（81 格點）與過擬合防線（CSCV PBO ／ DSR）",
        "",
        f"- 掃描範圍：`R4A_4_ma_vol` 為中心，`SMA {list(PLATEAU_SMA_GRID)}` × `遲滯 {list(PLATEAU_HYST_GRID)}%` × `波動上限 {list(PLATEAU_VOL_GRID)}%` × `回看 {list(PLATEAU_RV_GRID)} 日`（共 `{pl['n_grid']}` 組，全數記入試驗帳本）。",
        f"- 正超額比例：`{pl['positive_excess_count']}/{pl['n_grid']}`（`{pl['positive_excess_pct']}%`）；維持中心夏普 75% 以上且正超額：`{pl['within_25pct_sharpe_count']}/{pl['n_grid']}`（`{pl['within_25pct_sharpe_pct']}%`，閘門 `>= 75%` → `{'通過' if pl['plateau_passed'] else '未通過'}`）。",
        f"- 鄰域區間：年化超額 `{_fmt(pl['ann_excess_min_pct'], '%', sign=True)} ～ {_fmt(pl['ann_excess_max_pct'], '%', sign=True)}`；Sharpe `{pl['sharpe_min']} ～ {pl['sharpe_max']}`。",
        f"- CSCV 過擬合機率（PBO）：`{pbo.get('pbo')}`（樣本外落後半比例，門檻 `< 0.40`；切分 `{pbo.get('n_splits')}` 段共 `{pbo.get('n_combinations')}` 種組合）。",
        f"- 有效獨立試驗數（本輪 81 格點保守值）：`{eff['conservative']}`（平均相關 `{eff['avg_corr']}`；中心組本輪 DSR：`{dsr.get('dsr')}`；全家族帳本跨輪累計 `{fam.get('cumulative_distinct_trials', 0)}` 筆試驗供多重比較稽核對照）。",
        "",
        "## 六、Put 尾部保險參數敏感度（避險比例 × 實盤買賣滑點下限）",
        "",
        "| 避險比例 | 滑點下限 | 年化報酬 | Sharpe | 日頻 MDD | 累計權利金成本 | 累計賠付回收 | 相對 R4A_4 年化差 |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for ps in res["put_sensitivity"]:
        lines.append(
            f"| {ps['hedge_ratio_pct']}% | {ps['slip_pct']:.0f}% | {_fmt(ps['ann_pct'], '%')} | {ps['sharpe']} | "
            f"{_fmt(ps['daily_mdd_pct'], '%')} | {ps['put_cost_sum_pct']:.2f}% | {ps['put_payoff_sum_pct']:.2f}% | "
            f"{ps['delta_ann_vs_r4a4_pp']:+.2f} pp |"
        )

    tr = res.get("tracking_real_vs_proxy")
    if tr:
        lines += [
            "",
            "## 七、真實 TXF 連續月 vs 0050 持有成本代理模型追蹤誤差（3x 裸倉對照）",
            "",
            f"- 共同月份：`{tr['n_months']}` 個月；月報酬相關係數：`{tr['monthly_corr']}`；年化追蹤誤差：`{tr['tracking_error_ann_pct']}%`。",
            f"- 真實 TXF 3x 年化 `{_fmt(tr['real_txf_3x_ann_pct'], '%')}`（日頻 MDD `{_fmt(tr['real_txf_3x_mdd_pct'], '%')}`）vs 0050 代理 3x 年化 `{_fmt(tr['proxy_0050_3x_ann_pct'], '%')}`（日頻 MDD `{_fmt(tr['proxy_0050_3x_mdd_pct'], '%')}`）；真實期貨減代理模型差額：`{_fmt(tr['ann_diff_real_minus_proxy_pp'], ' pp', sign=True)}`（反映真實除權息正逆價差與實盤貼水結構）。",
        ]

    lines += [
        "",
        "## 八、保證金門檻與無風險利率敏感度",
        "",
        "| 項目 | 條件 | 年化報酬 | 日頻 MDD | 追繳次數 | 強平次數 | 是否歸零 |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | :--- |",
    ]
    for ms in res["margin_sensitivity"]:
        lines.append(
            f"| {ms['id']} | 原始 {ms['im_pct']}%／維持 {ms['mm_pct']}% | {_fmt(ms['ann_pct'], '%')} | "
            f"{_fmt(ms['daily_mdd_pct'], '%')} | {ms['n_calls']} | {ms['forced_cuts']} | {'是' if ms['bust'] else '否'} |"
        )
    for rfs in res["rf_sensitivity"]:
        lines.append(
            f"| R4A_4_ma_vol | 無風險利率 {rfs['rf']} | {_fmt(rfs['ann_pct'], '%')} | "
            f"{_fmt(rfs['daily_mdd_pct'], '%')} | — | — | — |"
        )

    lines += ["", res["disclaimer"]]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="UAnalyze 策略實證第 4 輪支線 A：台指期動態槓桿逐組件消融")
    ap.add_argument("--register", action="store_true", help="凍結規格與程式雜湊寫入事前登記帳本")
    ap.add_argument("--status", action="store_true", help="查看事前登記與雜湊鎖狀態")
    ap.add_argument("--run", action="store_true", help="驗明事前登記鎖後執行完整 12.93 年消融實證")
    ap.add_argument("--no-ledger", action="store_true", help="除錯模式：不寫入正式試驗帳本與報告檔")
    ap.add_argument("--rw-boot", type=int, default=DEFAULT_RW_BOOT, help="Romano-Wolf StepM 自助次數（預設 20000）")
    args = ap.parse_args(argv)

    if args.status:
        print(json.dumps(registration_state(), ensure_ascii=False, indent=2))
        return 0
    if args.register:
        with _open_ro_sqlite(DEFAULT_MARKET_DB) as mc, _open_ro_sqlite(DEFAULT_TAIFEX_DB) as tc:
            fp = _data_fingerprint(mc, tc)
        print(json.dumps(register_r4a(data_fingerprint=fp), ensure_ascii=False, indent=2))
        return 0
    if args.run:
        res = run_r4a_ablation(
            record_ledger=not args.no_ledger,
            require_prereg=True,
            rw_boot=args.rw_boot,
        )
        summary = {
            "round": res["round"],
            "window_main": res["window_main"],
            "txo_audit": res["txo_audit"],
            "markdown_path": res.get("markdown_path"),
            "json_path": res.get("json_path"),
            "verdicts": {r["id"]: r["verdict"]["label"] for r in res["rows"]},
            "marginal": res["marginal"],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
