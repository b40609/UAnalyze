"""UAnalyze 6.0 通用跨頻向量化回測引擎（`sim_engine.py`）與個股歷史事件研究（Event Study）。

設計目標（100% Clean-Room 純原創 NumPy 實作，零 GPL 外部套件依賴）：
1. 全面取代商業量化回測框架之核心日常需求：
   - 支援全市場 2,000+ 檔 × 13+ 年日頻收盤與官方 `crash_adj` 除權息／減資／分割精確總報酬指數（TRI）。
   - 嚴格零前視偏誤（Point-in-Time）跨頻前向對齊：
     * 月營收（`YYYY-MM`）：嚴格對齊次月 10 日起首個交易日收盤後可見（逾 65 日未更新自動過期防下市殭屍股）。
     * 季財報（`YYYYQn`）：優先採用 `fin_filing_dates` 實際上傳日，無紀錄退回法定截止日（5/15、8/14、11/14、3/31），逾 195 日自動過期。
2. 真實台股交易微結構與風控（嚴守收盤訊號次一交易日收盤成交，絕不偷讀開盤價成交）：
   - 台股不對稱交易成本：買進手續費 `0.1425% * 折扣` ＋ 滑價；賣出手續費 ＋ 證交稅 `0.3%` ＋ 滑價（持倉不變的部位僅對權重差額收費）。
   - 漲跌停與停牌鎖死防呆：單日漲幅 `>= +9.6%` 禁新買；單日跌幅 `<= -9.6%` 或零成交停牌禁賣出（強制順延至可交易日）。
   - 支援移動停利啟動門檻（`trail_stop_activation_pct` ＋ `trail_stop_drawdown_pct`）、固定停損／停利、產業集中度上限、日均成交值門檻與成交量參與率裁切、以及等權／反波動／HRP-CVaR 權重配置。
3. 內建三關防自欺檢驗（前後半期樣本切分、2 倍成本壓力、對含息 `0050` 超額顯著性）與自動化截斷防前視自檢 `verify_no_lookahead()`。
4. 內建單一個股 13 年歷史事件勝率研究 `run_stock_event_study()` 與單檔離線互動 HTML 報表 `render_backtest_html()`。

嚴格遵守：零買賣推介禁語、零 LaTeX 數學語法、100% 離線確定性執行。
"""
from __future__ import annotations

import argparse
import bisect
import dataclasses
import datetime as dt
import hashlib
import html as html_lib
import json
import math
import os
import shutil
import sys
import threading
from pathlib import Path
from typing import Any

import numpy as np

from .monthly_returns import compute_monthly_returns
from .ontology import CYCLICAL_CODES_MAP
from .os_ui import inject_os_ui

_CONSTRUCTION_KWS = ("營建", "營造")
from .portfolio import PRIVATE
from .portfolio_hrp import compute_hrp_weights, ledoit_wolf_shrinkage
from .stat_guard import (
    centered_bootstrap_test,
    multiple_testing_risk,
    temporal_holdout_check,
    walk_forward_efficiency,
)
from .store import DEFAULT_DB, Store, db_change_key, plausible_adj_factor
from .trial_ledger import record_trial, summarize_trials

OUT_DIR = PRIVATE / "dashboard"

# 記憶體寬表快取（供本機互動伺服器連續毫秒級重跑不同參數，執行緒安全、上限 1 份超集合、DB mtime 變動自動失效）
_PANEL_LOCK = threading.Lock()
_PANEL_CACHE: dict[tuple, MarketPanel] = {}  # 鍵：路徑、資料庫指紋（db_change_key）、載入參數
_PANEL_DISK_CACHE_VER = "v2_20261207"
_DISK_CACHE_ARRAYS = (
    "close",
    "volume_lots",
    "tri",
    "daily_ret",
    "bm_0050_tri",
    "rev_yoy",
    "rev_mom",
    "rev_cum_yoy",
    "rev_accel",
    "rev_rec12",
    "gm_q",
    "opm_q",
    "gm_up",
    "opm_up",
    "roic_q",
    "gp_to_assets_q",
    "f_score_q",
    "open_px",
    "high_px",
    "low_px",
    "adj_open",
    "adj_high",
    "adj_low",
    "mkt_is_sii",
    "open_locked_up",
    "open_locked_down",
    "avg_turnover_20d_m",
    "above_ma60",
    "above_ma240",
)


def clear_panel_cache(cache_dir: Path | None = None) -> int:
    """清除記憶體與離線 `.npy` 磁碟面板快取（回傳刪除的磁碟快取目錄數）。"""
    with _PANEL_LOCK:
        _PANEL_CACHE.clear()
    removed = 0
    root = Path(cache_dir) if cache_dir is not None else (DEFAULT_DB.parent / ".panel_cache")
    if root.exists():
        for child in list(root.iterdir()):
            if child.is_dir():
                try:
                    shutil.rmtree(child, ignore_errors=True)
                    removed += 1
                except OSError:
                    pass
    return removed


def _disk_cache_enabled(store: Store, *, disk_cache: bool | None) -> bool:
    if disk_cache is False:
        return False
    if str(store.path) == ":memory:" or not store.path.exists():
        return False
    if disk_cache is True:
        return True
    return os.environ.get("UANALYZE_DISABLE_DISK_CACHE") != "1"


def _disk_cache_key(
    store: Store,
    *,
    public_only: bool,
    include_ohlc: bool,
    include_fundamentals: bool,
    load_from: str,
    end_iso: str,
) -> tuple[Path, str]:
    raw = json.dumps(
        [
            str(store.path.resolve()),
            *db_change_key(store.path),  # 主檔＋-wal：WAL 模式下新寫入先進 -wal，只看主檔會命中過期快取
            _PANEL_DISK_CACHE_VER,
            int(public_only),
            int(include_ohlc),
            int(include_fundamentals),
            load_from,
            end_iso,
        ],
        ensure_ascii=True,
    )
    key_hex = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
    cache_root = store.path.parent / ".panel_cache"
    return cache_root / key_hex, key_hex


def _load_panel_from_disk(entry_dir: Path) -> MarketPanel | None:
    meta_path = entry_dir / "meta.json"
    if not meta_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("schema_ver") != _PANEL_DISK_CACHE_VER:
            return None
        present = set(meta.get("arrays") or [])
        arrs: dict[str, np.ndarray | None] = {}
        for name in _DISK_CACHE_ARRAYS:
            if name in present:
                arrs[name] = np.load(entry_dir / f"{name}.npy", allow_pickle=False)
            else:
                arrs[name] = None
        ms: dict[str, np.ndarray] = {}
        for k in meta.get("market_stats_keys") or []:
            p_ms = entry_dir / f"ms__{k}.npy"
            if p_ms.exists():
                ms[k] = np.load(p_ms, allow_pickle=False)
        precomp = {
            "avg_turnover_20d_m": arrs["avg_turnover_20d_m"],
            "above_ma60": arrs["above_ma60"],
            "above_ma240": arrs["above_ma240"],
        }
        if any(v is None for v in precomp.values()):
            precomp = None
        return MarketPanel(
            dates=meta["dates"],
            codes=meta["codes"],
            names=meta["names"],
            industries=meta["industries"],
            close=arrs["close"],
            volume_lots=arrs["volume_lots"],
            tri=arrs["tri"],
            daily_ret=arrs["daily_ret"],
            bm_0050_tri=arrs["bm_0050_tri"],
            bm_name=meta["bm_name"],
            rev_yoy=arrs["rev_yoy"],
            rev_mom=arrs["rev_mom"],
            rev_cum_yoy=arrs["rev_cum_yoy"],
            rev_accel=arrs["rev_accel"],
            rev_rec12=arrs["rev_rec12"],
            gm_q=arrs["gm_q"],
            opm_q=arrs["opm_q"],
            gm_up=arrs["gm_up"],
            opm_up=arrs["opm_up"],
            roic_q=arrs["roic_q"],
            f_score_q=arrs["f_score_q"],
            gp_to_assets_q=arrs["gp_to_assets_q"],
            data_quality=meta.get("data_quality") or {},
            open_px=arrs["open_px"],
            high_px=arrs["high_px"],
            low_px=arrs["low_px"],
            adj_open=arrs["adj_open"],
            adj_high=arrs["adj_high"],
            adj_low=arrs["adj_low"],
            mkt_is_sii=arrs["mkt_is_sii"],
            open_locked_up=arrs["open_locked_up"],
            open_locked_down=arrs["open_locked_down"],
            market_stats=ms,
            _precomputed=precomp,
        )
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


def _save_panel_to_disk(entry_dir: Path, panel: MarketPanel) -> bool:
    cache_root = entry_dir.parent
    tmp_dir = cache_root / f".tmp_{entry_dir.name}_{os.getpid()}_{threading.get_ident()}"
    try:
        cache_root.mkdir(parents=True, exist_ok=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        present: list[str] = []
        for name in _DISK_CACHE_ARRAYS:
            arr = getattr(panel, name, None)
            if arr is not None:
                np.save(tmp_dir / f"{name}.npy", np.asarray(arr), allow_pickle=False)
                present.append(name)
        ms_keys: list[str] = []
        for k, v in (panel.market_stats or {}).items():
            np.save(tmp_dir / f"ms__{k}.npy", np.asarray(v), allow_pickle=False)
            ms_keys.append(k)
        meta = {
            "schema_ver": _PANEL_DISK_CACHE_VER,
            "dates": panel.dates,
            "codes": panel.codes,
            "names": panel.names,
            "industries": panel.industries,
            "bm_name": panel.bm_name,
            "data_quality": panel.data_quality,
            "arrays": present,
            "market_stats_keys": ms_keys,
        }
        (tmp_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        if entry_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        else:
            os.replace(tmp_dir, entry_dir)
        # 清理過期快取目錄，最多保留最近 4 份
        entries = sorted(
            [p for p in cache_root.iterdir() if p.is_dir() and not p.name.startswith(".tmp_")],
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )
        for stale in entries[4:]:
            shutil.rmtree(stale, ignore_errors=True)
        return True
    except (OSError, ValueError, TypeError):
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return False


def _quarter_end_date(q_str: str) -> str:
    s = str(q_str or "").strip()
    if len(s) >= 6 and s[:4].isdigit() and s[4] in ("Q", "q") and s[5] in "1234":
        yr = int(s[:4])
        q = s[5]
        return {"1": f"{yr:04d}-03-31", "2": f"{yr:04d}-06-30", "3": f"{yr:04d}-09-30", "4": f"{yr:04d}-12-31"}[q]
    return "0000-01-01"


def _quarter_statutory_deadline(q_str: str, *, late_q2: bool = False) -> str:
    """台股季財報法定公告截止日：Q1->05-15, Q2->08-14, Q3->11-14, Q4->隔年03-31。

    late_q2=True（金融保險業與 KY 第一上市公司）Q2 為 08-31；依證交所 2025 年第 2 季財報申報期限公告。
    截止日遇假日順延由交易日曆 bisect 自然處理。
    """
    s = str(q_str or "").strip()
    if len(s) >= 6 and s[:4].isdigit() and s[4] in ("Q", "q") and s[5] in "1234":
        yr = int(s[:4])
        q = s[5]
        if q == "1":
            return f"{yr:04d}-05-15"
        if q == "2":
            return f"{yr:04d}-08-31" if late_q2 else f"{yr:04d}-08-14"
        if q == "3":
            return f"{yr:04d}-11-14"
        return f"{yr + 1:04d}-03-31"
    return "9999-12-31"


_LATE_Q2_INDUSTRIES = frozenset({"金融保險業", "金融業"})
# 櫃買中心官方除權息表（exDailyQ）實測自 2007-12 起才有資料；更早的上櫃報價無法還原除權息
OTC_ADJ_AVAILABLE_FROM = "2007-12-01"


def _ym_shift(ym: str, k: int) -> str:
    """'YYYY-MM' 往前（k<0）或往後位移 k 個月。"""
    y, m = int(ym[:4]), int(ym[5:7])
    tot = y * 12 + (m - 1) + int(k)
    return f"{tot // 12:04d}-{tot % 12 + 1:02d}"


def _q_shift(ql: str, k: int) -> str:
    """'YYYYQn' 往前（k<0）或往後位移 k 季。"""
    y, q = int(ql[:4]), int(ql[5])
    tot = y * 4 + (q - 1) + int(k)
    return f"{tot // 4:04d}Q{tot % 4 + 1}"


def _revenue_statutory_deadline(ym: str) -> str:
    """台股月營收法定公告截止日：次月 10 日。"""
    s = str(ym or "").strip()
    if len(s) >= 7 and s[:4].isdigit() and s[5:7].isdigit():
        yr = int(s[:4])
        mo = int(s[5:7])
        ny, nm = (yr + 1, 1) if mo == 12 else (yr, mo + 1)
        return f"{ny:04d}-{nm:02d}-10"
    return "9999-12-31"


@dataclasses.dataclass
class SimSpec:
    """通用回測規格契約（支援預設策略模板與任意自訂條件覆寫）。"""
    preset: str = "monthly_rev_quality"
    start_date: str = "2015-01-01"
    end_date: str | None = None
    rebalance: str = "monthly"               # monthly | quarterly | biweekly | weekly
    max_positions: int = 15
    rank_by: str = "rev_yoy"                 # rev_yoy | rev_cum_yoy | roic | gp_to_assets | op_margin | f_score | composite
    weight_scheme: str = "equal"             # equal | inv_vol | hrp_cvar
    max_industry_weight: float = 0.40        # 單一產業權重上限（1.0 代表不限）
    max_single_weight: float | None = None   # 單檔最大權重上限（None 代表不額外限縮；例如 0.15 或 0.20）
    reallocate_clipped_weight: bool = True   # 瀑布候補遞補＋受約束迭代重正規化，消除產業／容量裁切之零息現金拖累
    exclude_construction: bool = True        # 預設隔離營建一次性交屋脈衝股
    exclude_cyclical_peak: bool = False
    # 自由條件門檻（None 代表不啟用該條件；preset 會先填入預設值再由顯式覆寫）
    min_rev_yoy: float | None = None
    min_rev_mom: float | None = None
    min_rev_cum_yoy: float | None = None
    require_rev_accel: bool = False          # 3M 平均營收 > 12M 平均營收
    min_gross_margin: float | None = None
    min_op_margin: float | None = None
    require_gm_up_yoy: bool = False
    require_opm_up_yoy: bool = False
    min_roic: float | None = None
    min_gp_to_assets: float | None = None    # Novy-Marx 毛利資產報酬率下限（%），不受帳上現金稀釋
    min_f_score: int | None = None
    require_above_ma60: bool = False
    require_above_ma240: bool = False
    # 流動性與交易微結構
    min_avg_turnover_m: float = 15.0         # 近 20 日均成交金額門檻（百萬元）
    capital_twd: float = 10_000_000.0        # 模擬本金（供成交量參與率裁切）
    max_vol_participation: float = 0.05      # 單檔部位不超過近 20 日均成交額之比例（預設 5%）
    fee_discount: float = 0.60               # 台股券商手續費折數（0.1425% * 0.6）
    tax_rate: float = 0.003                  # 台股賣出證交稅 0.3%
    slippage_bps: float = 10.0               # 單邊滑價基點（10 bps = 0.10%）
    exec_delay_days: int = 1                 # 收盤訊號後延遲幾個交易日收盤成交（預設 1 日杜絕同盤偷看）
    # 部位出場風控（百分比，例如 15.0 代表 15%）
    stop_loss_pct: float | None = None
    take_profit_pct: float | None = None
    trail_stop_activation_pct: float | None = None
    trail_stop_drawdown_pct: float | None = None


PRESET_TEMPLATES: dict[str, dict[str, Any]] = {
    "monthly_rev_quality": {
        "title": "月營收動能 × 本業獲利品質（月頻主力）",
        "rebalance": "monthly",
        "rank_by": "rev_yoy",
        "min_rev_yoy": 20.0,
        "min_rev_cum_yoy": 15.0,
        "require_rev_accel": True,
        "min_op_margin": 8.0,
        "require_opm_up_yoy": True,
    },
    "three_margins_up": {
        "title": "三率雙升 × 營收成長（季／月雙確認）",
        "rebalance": "monthly",
        "rank_by": "composite",
        "min_rev_yoy": 10.0,
        "min_op_margin": 8.0,
        "require_gm_up_yoy": True,
        "require_opm_up_yoy": True,
    },
    "roic_moat": {
        "title": "高 ROIC 護城河 × 趨勢順風",
        "rebalance": "monthly",
        "rank_by": "roic",
        "min_roic": 15.0,
        "min_gross_margin": 25.0,
        "min_rev_cum_yoy": 5.0,
        "require_above_ma240": False,
    },
    "revenue_breakout": {
        "title": "月營收強勢突破 × 均線多頭",
        "rebalance": "monthly",
        "rank_by": "rev_yoy",
        "min_rev_yoy": 30.0,
        "min_rev_mom": 5.0,
        "require_rev_accel": True,
        "min_op_margin": 5.0,
        "require_above_ma60": True,
    },
    "forensic_turnaround": {
        "title": "高 F-Score 財務體質轉強",
        "rebalance": "quarterly",
        "rank_by": "f_score",
        "min_f_score": 7,
        "min_op_margin": 5.0,
        "min_rev_yoy": 5.0,
    },
    "custom": {
        "title": "自訂多因子條件組合",
    },
}


def resolve_spec(raw: dict[str, Any] | SimSpec | None = None) -> SimSpec:
    if isinstance(raw, SimSpec):
        return raw
    d = dict(raw or {})
    preset = str(d.get("preset") or "monthly_rev_quality")
    merged: dict[str, Any] = {}
    if preset in PRESET_TEMPLATES and preset != "custom":
        for k, v in PRESET_TEMPLATES[preset].items():
            if k != "title":
                merged[k] = v
    merged["preset"] = preset
    valid_fields = {f.name for f in dataclasses.fields(SimSpec)}
    for k, v in d.items():
        if k in valid_fields and v is not None and v != "":
            merged[k] = v
    spec = SimSpec(**merged)
    spec.max_positions = max(1, min(100, int(spec.max_positions)))
    spec.exec_delay_days = max(1, min(5, int(spec.exec_delay_days)))
    return spec


class MarketPanel:
    """記憶體內對齊之全市場日頻價格／總報酬指數與跨頻 PIT 基本面寬表。"""

    def __init__(
        self,
        dates: list[str],
        codes: list[str],
        names: dict[str, str],
        industries: dict[str, str],
        close: np.ndarray,
        volume_lots: np.ndarray,
        tri: np.ndarray,
        daily_ret: np.ndarray,
        bm_0050_tri: np.ndarray,
        bm_name: str,
        rev_yoy: np.ndarray,
        rev_mom: np.ndarray,
        rev_cum_yoy: np.ndarray,
        rev_accel: np.ndarray,
        rev_rec12: np.ndarray,
        gm_q: np.ndarray,
        opm_q: np.ndarray,
        gm_up: np.ndarray,
        opm_up: np.ndarray,
        roic_q: np.ndarray,
        f_score_q: np.ndarray,
        gp_to_assets_q: np.ndarray | None = None,
        data_quality: dict[str, Any] | None = None,
        open_px: np.ndarray | None = None,
        high_px: np.ndarray | None = None,
        low_px: np.ndarray | None = None,
        adj_open: np.ndarray | None = None,
        adj_high: np.ndarray | None = None,
        adj_low: np.ndarray | None = None,
        mkt_is_sii: np.ndarray | None = None,
        open_locked_up: np.ndarray | None = None,
        open_locked_down: np.ndarray | None = None,
        market_stats: dict[str, np.ndarray] | None = None,
        _precomputed: dict[str, np.ndarray] | None = None,
    ):
        self.data_quality: dict[str, Any] = dict(data_quality or {})
        self.dates = dates
        self.codes = codes
        self.code_to_idx = {c: i for i, c in enumerate(codes)}
        self.date_to_idx = {d: i for i, d in enumerate(dates)}
        self.names = names
        self.industries = industries
        self.close = close
        self.volume_lots = volume_lots
        self.tri = tri
        self.daily_ret = daily_ret
        self.bm_0050_tri = bm_0050_tri
        self.bm_name = bm_name
        self.rev_yoy = rev_yoy
        self.rev_mom = rev_mom
        self.rev_cum_yoy = rev_cum_yoy
        self.rev_accel = rev_accel
        self.rev_rec12 = rev_rec12
        self.gm_q = gm_q
        self.opm_q = opm_q
        self.gm_up = gm_up
        self.opm_up = opm_up
        self.roic_q = roic_q
        self.gp_to_assets_q = gp_to_assets_q if gp_to_assets_q is not None else np.full_like(roic_q, np.nan, dtype=np.float64)
        self.f_score_q = f_score_q
        self.open_px = open_px
        self.high_px = high_px
        self.low_px = low_px
        self.adj_open = adj_open
        self.adj_high = adj_high
        self.adj_low = adj_low
        self.mkt_is_sii = mkt_is_sii
        self.open_locked_up = open_locked_up
        self.open_locked_down = open_locked_down
        self.market_stats: dict[str, np.ndarray] = dict(market_stats or {})
        self.has_ohlc: bool = adj_open is not None and adj_high is not None and adj_low is not None
        # 台股漲跌幅制度分界（2015-06-01 前為 ±7%，之後放寬為 ±10%）
        self.close_limit_pct = np.array([0.066 if d < "2015-06-01" else 0.096 for d in dates], dtype=np.float64)

        if _precomputed is not None:
            self.avg_turnover_20d_m = _precomputed["avg_turnover_20d_m"]
            self.above_ma60 = _precomputed["above_ma60"]
            self.above_ma240 = _precomputed["above_ma240"]
        else:
            # 預先計算日頻滾動均線（基於含息還原總報酬指數 tri，消除除權息假跌破！）與 20 日均成交值（百萬元）
            T, N = close.shape
            turnover_m = np.where(np.isfinite(close), close * volume_lots * 1000.0 / 1e6, 0.0)
            csum_to = np.vstack([np.zeros((1, N)), np.cumsum(turnover_m, axis=0)])
            w20 = 20
            self.avg_turnover_20d_m = np.zeros((T, N), dtype=np.float64)
            if T >= w20:
                self.avg_turnover_20d_m[w20 - 1 :] = (csum_to[w20:] - csum_to[:-w20]) / float(w20)
            for t in range(min(T, w20 - 1)):
                self.avg_turnover_20d_m[t] = csum_to[t + 1] / float(t + 1)

            self.above_ma60 = self._calc_above_ma(tri, 60)
            self.above_ma240 = self._calc_above_ma(tri, 240)

    @staticmethod
    def _calc_above_ma(tri: np.ndarray, window: int) -> np.ndarray:
        T, N = tri.shape
        out = np.zeros((T, N), dtype=bool)
        if T < window:
            return out
        valid = np.isfinite(tri) & (tri > 0)
        filled = np.where(valid, tri, 0.0)
        csum = np.vstack([np.zeros((1, N)), np.cumsum(filled, axis=0)])
        ccnt = np.vstack([np.zeros((1, N), dtype=np.int32), np.cumsum(valid.astype(np.int32), axis=0)])
        w_sum = csum[window:] - csum[:-window]
        w_cnt = ccnt[window:] - ccnt[:-window]
        min_req = max(10, int(window * 0.85))
        ma = np.where(w_cnt >= min_req, w_sum / np.maximum(w_cnt, 1), np.nan)
        cur = tri[window - 1 :]
        out[window - 1 :] = np.isfinite(cur) & np.isfinite(ma) & (cur >= ma)
        return out

    def slice_until(self, cutoff_date: str) -> MarketPanel:
        """供防前視截斷自檢 `verify_no_lookahead` 使用：嚴格切掉 `> cutoff_date` 之所有未來列。"""
        idx = bisect.bisect_right(self.dates, cutoff_date)
        idx = max(2, idx)
        sl = slice(0, idx)
        return MarketPanel(
            dates=self.dates[sl],
            codes=list(self.codes),
            names=dict(self.names),
            industries=dict(self.industries),
            close=self.close[sl].copy(),
            volume_lots=self.volume_lots[sl].copy(),
            tri=self.tri[sl].copy(),
            daily_ret=self.daily_ret[sl].copy(),
            bm_0050_tri=self.bm_0050_tri[sl].copy(),
            bm_name=self.bm_name,
            rev_yoy=self.rev_yoy[sl].copy(),
            rev_mom=self.rev_mom[sl].copy(),
            rev_cum_yoy=self.rev_cum_yoy[sl].copy(),
            rev_accel=self.rev_accel[sl].copy(),
            rev_rec12=self.rev_rec12[sl].copy(),
            gm_q=self.gm_q[sl].copy(),
            opm_q=self.opm_q[sl].copy(),
            gm_up=self.gm_up[sl].copy(),
            opm_up=self.opm_up[sl].copy(),
            roic_q=self.roic_q[sl].copy(),
            f_score_q=self.f_score_q[sl].copy(),
            gp_to_assets_q=self.gp_to_assets_q[sl].copy(),
            data_quality=dict(self.data_quality),
            open_px=self.open_px[sl].copy() if self.open_px is not None else None,
            high_px=self.high_px[sl].copy() if self.high_px is not None else None,
            low_px=self.low_px[sl].copy() if self.low_px is not None else None,
            adj_open=self.adj_open[sl].copy() if self.adj_open is not None else None,
            adj_high=self.adj_high[sl].copy() if self.adj_high is not None else None,
            adj_low=self.adj_low[sl].copy() if self.adj_low is not None else None,
            mkt_is_sii=self.mkt_is_sii.copy() if self.mkt_is_sii is not None else None,
            open_locked_up=self.open_locked_up[sl].copy() if self.open_locked_up is not None else None,
            open_locked_down=self.open_locked_down[sl].copy() if self.open_locked_down is not None else None,
            market_stats={k: v[sl].copy() for k, v in self.market_stats.items()},
        )


def _find_cached_superset_panel(
    store: Store,
    load_from: str,
    end_iso: str,
    public_only: bool,
    include_ohlc: bool = False,
    include_fundamentals: bool = True,
) -> MarketPanel | None:
    if str(store.path) == ":memory:" or not store.path.exists():
        return None
    db_id = str(store.path.resolve())
    mt = db_change_key(store.path)
    pub_i = int(public_only)
    req_ohlc = int(include_ohlc)
    req_fund = int(include_fundamentals)
    with _PANEL_LOCK:
        for (c_db, c_mt, c_pub, c_ohlc, c_fund, c_from, c_end), p in list(_PANEL_CACHE.items()):
            if (
                c_db == db_id
                and c_mt == mt
                and c_pub == pub_i
                and c_ohlc >= req_ohlc
                and c_fund >= req_fund
                and c_from <= load_from
                and c_end >= end_iso
            ):
                return p if c_end == end_iso else p.slice_until(end_iso)
    return None


def load_market_panel(
    store: Store,
    *,
    start_date: str = "2013-10-01",
    end_date: str | None = None,
    use_cache: bool = True,
    public_only: bool = False,
    only_codes: tuple[str, ...] | None = None,
    include_ohlc: bool = False,
    include_fundamentals: bool = True,
    lookback_years: int = 2,
    disk_cache: bool | None = None,
) -> MarketPanel:
    """從 SQLite 載入並建構 PIT 對齊之全市場日頻寬表（支援超集合記憶體快取、離線 `.npy` 磁碟快取、可選 OHLC 還原與單股索引閃電通道；public_only=True 絕不觸碰 prices 表）。"""
    end_iso = end_date or "2099-12-31"
    # 多往前拉 lookback_years 年確保起點日即有完整均線與最新一季財報／月營收前向填補
    lb_y = max(1, min(5, int(lookback_years)))
    y0 = max(2004, int(start_date[:4]) - lb_y)
    load_from = f"{y0:04d}-01-01"

    cache_key = None
    disk_entry_dir: Path | None = None
    if only_codes is None and use_cache:
        sup = _find_cached_superset_panel(
            store,
            load_from,
            end_iso,
            public_only,
            include_ohlc=include_ohlc,
            include_fundamentals=include_fundamentals,
        )
        if sup is not None:
            return sup
        if str(store.path) != ":memory:" and store.path.exists():
            cache_key = (
                str(store.path.resolve()),
                db_change_key(store.path),
                int(public_only),
                int(include_ohlc),
                int(include_fundamentals),
                load_from,
                end_iso,
            )
            if _disk_cache_enabled(store, disk_cache=disk_cache):
                disk_entry_dir, _ = _disk_cache_key(
                    store,
                    public_only=public_only,
                    include_ohlc=include_ohlc,
                    include_fundamentals=include_fundamentals,
                    load_from=load_from,
                    end_iso=end_iso,
                )
                cached_disk = _load_panel_from_disk(disk_entry_dir)
                if cached_disk is not None:
                    with _PANEL_LOCK:
                        _PANEL_CACHE.clear()
                        _PANEL_CACHE[cache_key] = cached_disk
                    return cached_disk

    cur = store.db.cursor()
    if only_codes:
        q_codes = tuple(sorted({str(c).strip() for c in only_codes if c} | {"0050"}))
        ph = ",".join("?" for _ in q_codes)
        dates = [
            r[0]
            for r in cur.execute(
                f"SELECT DISTINCT date FROM market_quotes WHERE code IN ({ph}) AND date >= ? AND date <= ? ORDER BY date",
                (*q_codes, load_from, end_iso),
            )
        ]
        if len(dates) < 20:
            dates = [
                r[0]
                for r in cur.execute(
                    "SELECT DISTINCT date FROM taiex WHERE date >= ? AND date <= ? ORDER BY date",
                    (load_from, end_iso),
                )
            ]
    else:
        dates = [
            r[0]
            for r in cur.execute(
                "SELECT date FROM market_quotes WHERE date >= ? AND date <= ? GROUP BY date HAVING COUNT(*) >= 50 ORDER BY date",
                (load_from, end_iso),
            )
        ]
    if not dates:
        # 測試環境樣本較小時放寬單日檔數門檻
        dates = [
            r[0]
            for r in cur.execute(
                "SELECT DISTINCT date FROM market_quotes WHERE date >= ? AND date <= ? ORDER BY date",
                (load_from, end_iso),
            )
        ]
    if len(dates) < 5:
        raise ValueError("market_quotes 交易日數不足 5 日，請先執行 history_backfill --hydrate-local")

    d_first, d_last = dates[0], dates[-1]
    if only_codes:
        stock_codes = sorted({str(c).strip() for c in only_codes if c and not str(c).startswith("00")})
        q_codes = tuple(sorted(set(stock_codes) | {"0050"}))
        ph = ",".join("?" for _ in q_codes)
    else:
        q_codes = ()
        ph = ""
        all_codes = [
            r[0]
            for r in cur.execute(
                "SELECT DISTINCT code FROM market_quotes WHERE date >= ? AND date <= ? ORDER BY code",
                (d_first, d_last),
            )
        ]
        # 股票宇宙只放 4 碼普通股（0050 單獨抽出作含息基準，避免策略買進 ETF）
        stock_codes = [c for c in all_codes if len(c) == 4 and c.isdigit() and not c.startswith("0")]
        if not stock_codes:
            stock_codes = [c for c in all_codes if not c.startswith("00")]

    T = len(dates)
    N = len(stock_codes)
    d_idx = {d: i for i, d in enumerate(dates)}
    c_idx = {c: i for i, c in enumerate(stock_codes)}

    names_map = {r[0]: (r[1] or r[0]) for r in cur.execute("SELECT code, name FROM names")}
    ind_map: dict[str, str] = {}
    ind_iter = (
        cur.execute(
            f"SELECT code, industry FROM revenue WHERE code IN ({ph}) AND industry IS NOT NULL AND industry != '' GROUP BY code",
            q_codes,
        )
        if only_codes
        else cur.execute("SELECT code, industry FROM revenue WHERE industry IS NOT NULL AND industry != '' GROUP BY code")
    )
    for c, ind in ind_iter:
        ind_map[c] = ind

    close = np.full((T, N), np.nan, dtype=np.float64)
    vol = np.zeros((T, N), dtype=np.float64)
    bm_0050_close = np.full(T, np.nan, dtype=np.float64)
    open_px = np.full((T, N), np.nan, dtype=np.float64) if include_ohlc else None
    high_px = np.full((T, N), np.nan, dtype=np.float64) if include_ohlc else None
    low_px = np.full((T, N), np.nan, dtype=np.float64) if include_ohlc else None
    mkt_is_sii = np.zeros(N, dtype=bool) if include_ohlc else None

    d_get = d_idx.get
    c_get = c_idx.get
    if include_ohlc:
        mq_cols_avail = {str(r[1]).lower() for r in cur.execute("PRAGMA table_info(market_quotes)")}
        sel_mkt = "market" if "market" in mq_cols_avail else "NULL AS market"
        sel_op = "open" if "open" in mq_cols_avail else "NULL AS open"
        sel_hi = "high" if "high" in mq_cols_avail else "NULL AS high"
        sel_lo = "low" if "low" in mq_cols_avail else "NULL AS low"
        mq_cols = f"code, date, {sel_mkt}, {sel_op}, {sel_hi}, {sel_lo}, close, volume"
        mq_iter = (
            cur.execute(
                f"SELECT {mq_cols} FROM market_quotes WHERE code IN ({ph}) AND date >= ? AND date <= ? AND close > 0",
                (*q_codes, d_first, d_last),
            )
            if only_codes
            else cur.execute(
                f"SELECT {mq_cols} FROM market_quotes WHERE date >= ? AND date <= ? AND close > 0",
                (d_first, d_last),
            )
        )
        for code, d, mkt, op_v, hi_v, lo_v, cl, v in mq_iter:
            ti = d_get(d)
            if ti is None:
                continue
            if code == "0050":
                bm_0050_close[ti] = cl
                continue
            ci = c_get(code)
            if ci is not None:
                close[ti, ci] = cl
                if v is not None and v > 0:
                    vol[ti, ci] = v
                if op_v is not None and op_v > 0:
                    open_px[ti, ci] = op_v
                if hi_v is not None and hi_v > 0:
                    high_px[ti, ci] = hi_v
                if lo_v is not None and lo_v > 0:
                    low_px[ti, ci] = lo_v
                if mkt == "sii":
                    mkt_is_sii[ci] = True
    else:
        mq_iter = (
            cur.execute(
                f"SELECT code, date, close, volume FROM market_quotes WHERE code IN ({ph}) AND date >= ? AND date <= ? AND close > 0",
                (*q_codes, d_first, d_last),
            )
            if only_codes
            else cur.execute(
                "SELECT code, date, close, volume FROM market_quotes WHERE date >= ? AND date <= ? AND close > 0",
                (d_first, d_last),
            )
        )
        for code, d, cl, v in mq_iter:
            ti = d_idx.get(d)
            if ti is None:
                continue
            if code == "0050":
                bm_0050_close[ti] = float(cl)
                continue
            ci = c_idx.get(code)
            if ci is not None:
                close[ti, ci] = float(cl)
                if v is not None and v > 0:
                    vol[ti, ci] = float(v)

    # 若非 public_only 且 market_quotes 缺 0050 某些日，才從 prices 表補齊 0050（public_only 嚴禁讀 prices 防側通道）
    if not public_only:
        for d, cl in cur.execute(
            "SELECT date, close FROM prices WHERE code='0050' AND date >= ? AND date <= ? AND close > 0",
            (d_first, d_last),
        ):
            ti = d_idx.get(d)
            if ti is not None and np.isnan(bm_0050_close[ti]):
                bm_0050_close[ti] = float(cl)

    dq_notes: list[str] = []
    otc_masked = 0
    if d_first < OTC_ADJ_AVAILABLE_FROM and N:
        otc_codes = {r[0] for r in cur.execute("SELECT code FROM names WHERE market='otc'")}
        cut_t = bisect.bisect_left(dates, OTC_ADJ_AVAILABLE_FROM)
        for code_o in otc_codes:
            cj = c_idx.get(code_o)
            if cj is not None and cut_t > 0:
                if np.isfinite(close[:cut_t, cj]).any():
                    otc_masked += 1
                close[:cut_t, cj] = np.nan
                vol[:cut_t, cj] = 0.0
                if open_px is not None:
                    open_px[:cut_t, cj] = np.nan
                    high_px[:cut_t, cj] = np.nan
                    low_px[:cut_t, cj] = np.nan
        if otc_masked:
            dq_notes.append(
                f"櫃買中心官方除權息表自 2007-12 起才有資料，{OTC_ADJ_AVAILABLE_FROM} 前的 {otc_masked} 檔上櫃股票報價不納入（無法還原除權息）。"
            )
    dq_notes.append("產業分類以目前分類回套整段歷史（非當時分類），產業上限與產業統計以此為準。")
    if d_first < "2011-01-01":
        dq_notes.append("2011 年前的減資事件沒有官方結構化還原表，該段若有減資，還原報酬可能失真（極端跳價已另行計數揭露）。")

    # 建構除權息／減資／分割還原總報酬指數 TRI 與真實含息日報酬矩陣
    adj_by_code: dict[str, list[tuple[str, float]]] = {}
    adj_iter = (
        cur.execute(
            f"SELECT code, date, factor FROM crash_adj WHERE code IN ({ph}) AND date >= ? AND date <= ? ORDER BY date",
            (*q_codes, d_first, d_last),
        )
        if only_codes
        else cur.execute(
            "SELECT code, date, factor FROM crash_adj WHERE date >= ? AND date <= ? ORDER BY date",
            (d_first, d_last),
        )
    )
    for code, d, fac in adj_iter:
        if plausible_adj_factor(fac):
            adj_by_code.setdefault(code, []).append((d, float(fac)))

    tri = np.full((T, N), np.nan, dtype=np.float64)
    daily_ret = np.zeros((T, N), dtype=np.float64)
    adj_mult_mat = np.ones((T, N), dtype=np.float64)
    jump_up = 0
    jump_down = 0

    for j, code in enumerate(stock_codes):
        col = close[:, j]
        valid_t = np.flatnonzero(np.isfinite(col) & (col > 0))
        if len(valid_t) == 0:
            continue
        evs = adj_by_code.get(code)
        t0 = int(valid_t[0])
        tri[t0, j] = 1.0
        if not evs:
            for k in range(1, len(valid_t)):
                 tp, tc = int(valid_t[k - 1]), int(valid_t[k])
                 r = col[tc] / col[tp] - 1.0
                 # 未登記極端上漲跳價（> 300%）多為缺漏的公司事件，截斷為 0 防灌水；暴跌（< -85%）視為真實損失保留，僅計數揭露
                 if r > 3.0:
                     jump_up += 1
                     r = 0.0
                 elif r < -0.85:
                     jump_down += 1
                 daily_ret[tc, j] = r
                 tri[tc, j] = tri[tp, j] * (1.0 + r)
                 if tc - tp > 1 and tc - tp <= 15:
                     tri[tp + 1 : tc, j] = tri[tp, j]
        else:
            ev_dates = [e[0] for e in evs]
            ev_facs = [e[1] for e in evs]
            for k in range(1, len(valid_t)):
                tp, tc = int(valid_t[k - 1]), int(valid_t[k])
                dp, dc = dates[tp], dates[tc]
                lo_i = bisect.bisect_right(ev_dates, dp)
                hi_i = bisect.bisect_right(ev_dates, dc)
                mult = 1.0
                for fi in range(lo_i, hi_i):
                    mult *= ev_facs[fi]
                if mult != 1.0:
                    adj_mult_mat[tc, j] = mult
                r = (col[tc] * mult) / col[tp] - 1.0
                if r > 3.0:
                    jump_up += 1
                    r = 0.0
                elif r < -0.85:
                    jump_down += 1
                daily_ret[tc, j] = r
                tri[tc, j] = tri[tp, j] * (1.0 + r)
                if tc - tp > 1 and tc - tp <= 15:
                    tri[tp + 1 : tc, j] = tri[tp, j]

    # 建構含息 0050 基準 TRI（若完全無 0050 則退回 taiex）
    bm_name = "含息 0050"
    if int(np.sum(np.isfinite(bm_0050_close))) < max(5, T // 3):
        bm_name = "加權指數 TAIEX"
        for d, cl in cur.execute("SELECT date, close FROM taiex WHERE date >= ? AND date <= ? AND close > 0", (d_first, d_last)):
            ti = d_idx.get(d)
            if ti is not None:
                bm_0050_close[ti] = float(cl)

    bm_tri = np.ones(T, dtype=np.float64)
    bm_valid = np.flatnonzero(np.isfinite(bm_0050_close) & (bm_0050_close > 0))
    if len(bm_valid) >= 2:
        evs_50 = adj_by_code.get("0050", []) if bm_name == "含息 0050" else []
        ev_d50 = [e[0] for e in evs_50]
        ev_f50 = [e[1] for e in evs_50]
        t0 = int(bm_valid[0])
        bm_tri[: t0 + 1] = 1.0
        for k in range(1, len(bm_valid)):
            tp, tc = int(bm_valid[k - 1]), int(bm_valid[k])
            lo_i = bisect.bisect_right(ev_d50, dates[tp])
            hi_i = bisect.bisect_right(ev_d50, dates[tc])
            mult = 1.0
            for fi in range(lo_i, hi_i):
                mult *= ev_f50[fi]
            r = (bm_0050_close[tc] * mult) / bm_0050_close[tp] - 1.0
            bm_tri[tp + 1 : tc] = bm_tri[tp]
            bm_tri[tc] = bm_tri[tp] * (1.0 + r)
        if bm_valid[-1] < T - 1:
            bm_tri[int(bm_valid[-1]) + 1 :] = bm_tri[int(bm_valid[-1])]

    # ── 嚴格 PIT 對齊月營收特徵（次月 10 日起首個交易日收盤才可見，最長有效 45 個交易日防殭屍股） ──
    rev_yoy = np.full((T, N), np.nan, dtype=np.float64)
    rev_mom = np.full((T, N), np.nan, dtype=np.float64)
    rev_cum = np.full((T, N), np.nan, dtype=np.float64)
    rev_accel = np.zeros((T, N), dtype=bool)
    rev_rec12 = np.zeros((T, N), dtype=bool)
    gm_q = np.full((T, N), np.nan, dtype=np.float64)
    opm_q = np.full((T, N), np.nan, dtype=np.float64)
    gm_up = np.zeros((T, N), dtype=bool)
    opm_up = np.zeros((T, N), dtype=bool)
    roic_q = np.full((T, N), np.nan, dtype=np.float64)
    gp_to_assets_q = np.full((T, N), np.nan, dtype=np.float64)
    f_score_q = np.full((T, N), np.nan, dtype=np.float64)
    existing_tbs = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    n_q_filed = 0
    n_q_deadline = 0

    if include_fundamentals:
        min_ym = f"{int(d_first[:4]) - 1:04d}-01"
        max_ym = d_last[:7]
        rev_by_code: dict[int, list[tuple[str, float, float | None, float | None, float | None]]] = {}
        rev_iter = (
            cur.execute(
                f"SELECT code, date, revenue, yoy, mom, cum_yoy FROM revenue WHERE code IN ({ph}) AND date >= ? AND date <= ? AND revenue IS NOT NULL ORDER BY code, date",
                (*q_codes, min_ym, max_ym),
            )
            if only_codes
            else cur.execute(
                "SELECT code, date, revenue, yoy, mom, cum_yoy FROM revenue WHERE date >= ? AND date <= ? AND revenue IS NOT NULL ORDER BY code, date",
                (min_ym, max_ym),
            )
        )
        for code, ym, rv, yoy, mom, cyoy in rev_iter:
            ci = c_idx.get(code)
            if ci is not None:
                rev_by_code.setdefault(ci, []).append((ym, float(rv), yoy, mom, cyoy))

        for ci, seq in rev_by_code.items():
            vis_indices: list[tuple[int, float | None, float | None, float | None, bool, bool]] = []
            rev_by_ym = {x[0]: x[1] for x in seq}
            for ym, rv, yoy, mom, cyoy in seq:
                dl = _revenue_statutory_deadline(ym)
                if dl > end_iso:
                    continue
                ti_vis = bisect.bisect_left(dates, dl)
                if ti_vis >= T:
                    continue
                acc = False
                rec12 = False
                win12 = [rev_by_ym.get(_ym_shift(ym, -k)) for k in range(12)]  # 當月、前 1 月 … 前 11 月，缺月不計算
                if all(v is not None for v in win12):
                    ma3 = sum(win12[:3]) / 3.0
                    ma12 = sum(win12) / 12.0
                    acc = ma3 > ma12 > 0
                    prev_max = max(win12[1:])
                    rec12 = rv > prev_max and prev_max > 0
                vis_indices.append((
                    ti_vis,
                    float(yoy) if yoy is not None else np.nan,
                    float(mom) if mom is not None else np.nan,
                    float(cyoy) if cyoy is not None else np.nan,
                    acc,
                    rec12,
                ))
            for k, (t_start, vy, vm, vc, vacc, vrec) in enumerate(vis_indices):
                nxt_t = vis_indices[k + 1][0] if k + 1 < len(vis_indices) else T
                t_end = min(nxt_t, t_start + 45)
                if t_end <= t_start:
                    continue
                rev_yoy[t_start:t_end, ci] = vy
                rev_mom[t_start:t_end, ci] = vm
                rev_cum[t_start:t_end, ci] = vc
                rev_accel[t_start:t_end, ci] = vacc
                rev_rec12[t_start:t_end, ci] = vrec

        # ── 嚴格 PIT 對齊季財報特徵（優先查 fin_filing_dates 實際上傳日，無則法定截止日，最長有效 135 交易日） ──
        filing_map: dict[tuple[str, str], str] = {}
        if "fin_filing_dates" in existing_tbs:
            for code, ql, fd in cur.execute("SELECT code, date, filed_date FROM fin_filing_dates WHERE filed_date IS NOT NULL"):
                filing_map[(code, ql)] = str(fd)[:10]

        min_q = f"{int(d_first[:4]) - 2:04d}Q1"
        fm_cols_avail = {str(r[1]).lower() for r in cur.execute("PRAGMA table_info(fin_market)")}
        sel_tl = "total_liab" if "total_liab" in fm_cols_avail else "NULL AS total_liab"
        sel_ncl = "non_current_liab" if "non_current_liab" in fm_cols_avail else "NULL AS non_current_liab"
        sel_sc = "share_capital" if "share_capital" in fm_cols_avail else "NULL AS share_capital"
        fm_sel = (
            f"code, date, revenue_q, gross_q, op_inc_q, net_parent_q, total_assets, "
            f"current_liab, equity_total, {sel_tl}, {sel_ncl}, {sel_sc}"
        )
        fm_by_code: dict[int, list[tuple[Any, ...]]] = {}
        fm_iter = (
            cur.execute(
                f"SELECT {fm_sel} FROM fin_market WHERE code IN ({ph}) AND date >= ? ORDER BY code, date",
                (*q_codes, min_q),
            )
            if only_codes
            else cur.execute(
                f"SELECT {fm_sel} FROM fin_market WHERE date >= ? ORDER BY code, date",
                (min_q,),
            )
        )
        for row_fm in fm_iter:
            ci = c_idx.get(row_fm[0])
            if ci is not None:
                fm_by_code.setdefault(ci, []).append(row_fm)

        for ci, qseq in fm_by_code.items():
            op_by_q = {x[1]: x[4] for x in qseq}
            gross_by_q = {x[1]: x[3] for x in qseq}
            eq_by_q = {x[1]: x[8] for x in qseq}
            sc_by_q = {x[1]: x[11] for x in qseq}
            code_ci = stock_codes[ci]
            late_q2 = (ind_map.get(code_ci) in _LATE_Q2_INDUSTRIES) or ("KY" in (names_map.get(code_ci) or "").upper())
            q_metrics: dict[str, tuple[float | None, float | None, float | None, float | None, float | None]] = {}
            q_vis: list[tuple[int, float, float, bool, bool, float, float, float]] = []
            for code, ql, rev_v, gross_v, op_v, net_v, ta_v, cl_v, eq_v, tl_v, ncl_v, sc_v in qseq:
                gm = (float(gross_v) / float(rev_v) * 100.0) if (rev_v and rev_v > 0 and gross_v is not None) else None
                opm = (float(op_v) / float(rev_v) * 100.0) if (rev_v and rev_v > 0 and op_v is not None) else None
                roa = (float(net_v) / float(ta_v)) if (ta_v and ta_v > 0 and net_v is not None) else None
                aturn = (float(rev_v) / float(ta_v)) if (ta_v and ta_v > 0 and rev_v is not None) else None
                liab_r = (float(tl_v) / float(ta_v)) if (ta_v and ta_v > 0 and tl_v is not None) else None
                q_metrics[ql] = (gm, opm, roa, aturn, liab_r)

                roic_val = np.nan
                gp_assets_val = np.nan
                if ta_v and ta_v > 0:
                    op_4 = [op_by_q.get(_q_shift(ql, -k)) for k in range(4)]
                    if all(x is not None for x in op_4):
                        # 避免扣除短期有息負債將分母壓扁獎勵高短債槓桿：以股東權益＋非流動負債與總資產 35% 作為投入資本下界
                        base_cap = float(ta_v) - float(cl_v or 0.0)
                        eq_ncl = (float(eq_v) if eq_v is not None else 0.0) + (float(ncl_v) if ncl_v is not None else 0.0)
                        inv_cap = max(base_cap, eq_ncl, float(ta_v) * 0.35)
                        if inv_cap > 0:
                            roic_val = (sum(float(x) for x in op_4) * 0.80) / inv_cap * 100.0
                    gross_4 = [gross_by_q.get(_q_shift(ql, -k)) for k in range(4)]
                    if all(x is not None for x in gross_4):
                        # Novy-Marx 毛利資產報酬率（Gross Profitability = TTM Gross Profit / Total Assets）
                        gp_assets_val = sum(float(x) for x in gross_4) / float(ta_v) * 100.0

                ly_ql = f"{int(ql[:4]) - 1:04d}{ql[4:]}" if len(ql) == 6 and ql[:4].isdigit() else ""
                ly_m = q_metrics.get(ly_ql)
                g_up = bool(gm is not None and ly_m and ly_m[0] is not None and gm > ly_m[0])
                o_up = bool(opm is not None and ly_m and ly_m[1] is not None and opm > ly_m[1])

                f_pts = 0
                if net_v is not None and float(net_v) > 0:
                    f_pts += 1
                if op_v is not None and float(op_v) > 0:
                    f_pts += 1
                if op_v is not None and net_v is not None and float(op_v) >= float(net_v) * 0.85:
                    f_pts += 1
                if roa is not None and ly_m and ly_m[2] is not None and roa > ly_m[2]:
                    f_pts += 1
                if g_up:
                    f_pts += 1
                if o_up:
                    f_pts += 1
                if aturn is not None and ly_m and ly_m[3] is not None and aturn > ly_m[3]:
                    f_pts += 1
                # 第 8 分：優先比對真實負債比年減（缺去年同期 total_liab 時退回保守權益比 >= 45%）
                if liab_r is not None and ly_m and ly_m[4] is not None:
                    if liab_r <= ly_m[4]:
                        f_pts += 1
                elif eq_v and ta_v and float(ta_v) > 0 and (float(eq_v) / float(ta_v)) >= 0.45:
                    f_pts += 1
                # 第 9 分：真實「未發新股稀釋」（share_capital 未膨脹；絕不拿權益上升冒充而獎勵現金增資）
                ref_sc = sc_by_q.get(ly_ql) or sc_by_q.get(_q_shift(ql, -1))
                if sc_v is not None and float(sc_v) > 0 and ref_sc is not None and float(ref_sc) > 0:
                    if float(sc_v) <= float(ref_sc) * 1.005:
                        f_pts += 1
                else:
                    prev_eq = eq_by_q.get(_q_shift(ql, -1))
                    if prev_eq and eq_v and float(eq_v) >= float(prev_eq):
                        f_pts += 1

                filed_raw = filing_map.get((code, ql))
                q_end = _quarter_end_date(ql)
                if filed_raw and filed_raw >= q_end:
                    eff_d = filed_raw
                    n_q_filed += 1
                else:
                    eff_d = _quarter_statutory_deadline(ql, late_q2=late_q2)
                    n_q_deadline += 1
                if eff_d > end_iso:
                    continue
                ti_vis = bisect.bisect_left(dates, eff_d)
                if ti_vis >= T:
                    continue
                q_vis.append((
                    ti_vis,
                    gm if gm is not None else np.nan,
                    opm if opm is not None else np.nan,
                    g_up,
                    o_up,
                    roic_val,
                    gp_assets_val,
                    float(f_pts),
                ))
            q_vis.sort(key=lambda x: x[0])
            for k, (t_start, vgm, vopm, vgu, vou, vroic, vgpa, vf) in enumerate(q_vis):
                nxt_t = q_vis[k + 1][0] if k + 1 < len(q_vis) else T
                t_end = min(nxt_t, t_start + 135)
                if t_end <= t_start:
                    continue
                gm_q[t_start:t_end, ci] = vgm
                opm_q[t_start:t_end, ci] = vopm
                gm_up[t_start:t_end, ci] = vgu
                opm_up[t_start:t_end, ci] = vou
                roic_q[t_start:t_end, ci] = vroic
                gp_to_assets_q[t_start:t_end, ci] = vgpa
                f_score_q[t_start:t_end, ci] = vf

    # 若啟用 OHLC，依真實有報價日之 TRI/Close 比例建構還原開高低價與台股漲跌停鎖死矩陣（2015-06-01 起由 7% 放寬至 10%）
    adj_open = None
    adj_high = None
    adj_low = None
    open_locked_up = None
    open_locked_down = None
    market_stats_arr: dict[str, np.ndarray] = {}
    if include_ohlc and open_px is not None and high_px is not None and low_px is not None:
        tri_obs = np.where(np.isfinite(close) & (close > 0), tri, np.nan)
        scale = np.where(np.isfinite(close) & (close > 0) & np.isfinite(tri_obs), tri_obs / close, np.nan)
        # 嚴格防前視：開／高／低價缺值時維持 NaN，絕不得以當日收盤價（tri_obs）替代未發生的開盤價
        adj_open = np.where(np.isfinite(open_px) & (open_px > 0), open_px * scale, np.nan)
        adj_high = np.where(np.isfinite(high_px) & (high_px > 0), high_px * scale, np.nan)
        adj_low = np.where(np.isfinite(low_px) & (low_px > 0), low_px * scale, np.nan)
        prev_close = np.vstack([np.full((1, N), np.nan), close[:-1]]) if T > 1 else np.full((T, N), np.nan)
        # 以 crash_adj 還原係數反推除權息／分割當日平盤參考價，避免除息或拆股黑 K 被誤判成一字跌停鎖死
        ref_prev_close = np.where(np.isfinite(prev_close) & (adj_mult_mat > 0), prev_close / adj_mult_mat, prev_close)
        lim_pct = np.array([0.065 if d < "2015-06-01" else 0.095 for d in dates], dtype=np.float64)[:, None]
        is_flat_bar = (
            np.isfinite(open_px)
            & np.isfinite(high_px)
            & np.isfinite(low_px)
            & (np.abs(open_px - low_px) <= 1e-6)
            & (np.abs(open_px - high_px) <= 1e-6)
        )
        open_locked_up = (
            is_flat_bar
            & np.isfinite(ref_prev_close)
            & (open_px >= ref_prev_close * (1.0 + lim_pct))
        )
        open_locked_down = (
            is_flat_bar
            & np.isfinite(ref_prev_close)
            & (open_px <= ref_prev_close * (1.0 - lim_pct))
        )
        # 補齊 mkt_is_sii：若 market_quotes 部分列未填 market，退回 names 表
        if mkt_is_sii is not None and not np.any(mkt_is_sii):
            for c_n, m_n in cur.execute("SELECT code, market FROM names WHERE market='sii'"):
                cj = c_idx.get(c_n)
                if cj is not None:
                    mkt_is_sii[cj] = True
        # 同步載入 market_stats（大盤融資融券、外資期貨、PCR 與 Phase 2 衍生品／自營商雙軌）供開放策略原語直接使用
        if "market_stats" in existing_tbs:
            wanted_ms_cols = (
                "sii_margin_amt", "sii_margin_shares", "sii_short_shares", "otc_margin_amt",
                "taifex_foreign_net_oi", "taifex_pcr_oi", "vix",
                "txo_net_gex_100m", "txo_zero_gamma", "txo_call_wall", "txo_put_wall",
                "txo_max_pain", "txo_charm_txf", "twvix",
                "sii_dealer_prop_bn", "sii_dealer_hedge_bn", "otc_dealer_prop_bn", "otc_dealer_hedge_bn",
            )
            avail_ms = {str(r[1]).lower() for r in cur.execute("PRAGMA table_info(market_stats)")}
            ms_cols = tuple(c for c in wanted_ms_cols if c in avail_ms)
            ms_buf = {k: np.full(T, np.nan, dtype=np.float64) for k in ms_cols}
            if ms_cols:
                for row in cur.execute(
                    f"SELECT date, {', '.join(ms_cols)} FROM market_stats WHERE date >= ? AND date <= ?",
                    (d_first, d_last),
                ):
                    ti = d_idx.get(row[0])
                    if ti is None:
                        continue
                    for k_i, k_name in enumerate(ms_cols, start=1):
                        if row[k_i] is not None:
                            ms_buf[k_name][ti] = float(row[k_i])
            market_stats_arr = ms_buf

    panel = MarketPanel(
        dates=dates,
        codes=stock_codes,
        names=names_map,
        industries=ind_map,
        close=close,
        volume_lots=vol,
        tri=tri,
        daily_ret=daily_ret,
        bm_0050_tri=bm_tri,
        bm_name=bm_name,
        rev_yoy=rev_yoy,
        rev_mom=rev_mom,
        rev_cum_yoy=rev_cum,
        rev_accel=rev_accel,
        rev_rec12=rev_rec12,
        gm_q=gm_q,
        opm_q=opm_q,
        gm_up=gm_up,
        opm_up=opm_up,
        roic_q=roic_q,
        gp_to_assets_q=gp_to_assets_q,
        f_score_q=f_score_q,
        open_px=open_px,
        high_px=high_px,
        low_px=low_px,
        adj_open=adj_open,
        adj_high=adj_high,
        adj_low=adj_low,
        mkt_is_sii=mkt_is_sii,
        open_locked_up=open_locked_up,
        open_locked_down=open_locked_down,
        market_stats=market_stats_arr,
        data_quality={
            "extreme_up_jumps_zeroed": int(jump_up),
            "extreme_down_moves_kept": int(jump_down),
            "quarters_with_actual_filing_date": int(n_q_filed),
            "quarters_using_statutory_deadline": int(n_q_deadline),
            "otc_codes_masked_before_adj": int(otc_masked),
            "notes": dq_notes
            + (
                [
                    f"季財報可見日：{n_q_filed} 季採實際上傳日、{n_q_deadline} 季以法定截止日代替"
                    "（逾期申報公司在截止日即被視為可見，有輕微前視風險；實際上傳日每晚排程持續回補）。"
                ]
                if n_q_deadline
                else []
            )
            + (
                [f"{jump_up} 筆單日上漲逾 300% 的未登記跳價已截為 0；{jump_down} 筆單日下跌逾 85% 視為真實損失保留。"]
                if (jump_up or jump_down)
                else []
            ),
        },
    )
    if cache_key is not None:
        if disk_entry_dir is not None and (disk_cache is True or (T >= 100 and N >= 10)):
            _save_panel_to_disk(disk_entry_dir, panel)
        with _PANEL_LOCK:
            _PANEL_CACHE.clear()
            _PANEL_CACHE[cache_key] = panel
    return panel


def _build_rebalance_schedule(dates: list[str], start_idx: int, end_idx: int, mode: str) -> set[int]:
    """產生無前視偏誤之換倉訊號日索引集合（純依日曆規則決定，不偷看未來交易日）。"""
    sched: set[int] = set()
    mode = (mode or "monthly").lower()
    last_bucket: str | None = None
    for t in range(start_idx, end_idx + 1):
        d = dates[t]
        yr, mo, dy = int(d[:4]), int(d[5:7]), int(d[8:10])
        if mode == "monthly":
            # 每月 10 日（月營收截止日）起首個交易日換倉
            if dy >= 10:
                b = f"{yr:04d}-{mo:02d}"
                if b != last_bucket:
                    sched.add(t)
                    last_bucket = b
        elif mode == "quarterly":
            # 每年 4/1, 5/15, 8/14, 11/14 財報截止日起首個交易日換倉
            q_tag = None
            if (mo == 3 and dy >= 31) or (mo == 4):
                q_tag = f"{yr}-Q4"
            elif (mo == 5 and dy >= 15) or mo == 6:
                q_tag = f"{yr}-Q1"
            elif (mo == 8 and dy >= 14) or mo == 9:
                q_tag = f"{yr}-Q2"
            elif (mo == 11 and dy >= 14) or mo == 12:
                q_tag = f"{yr}-Q3"
            if q_tag and q_tag != last_bucket:
                sched.add(t)
                last_bucket = q_tag
        elif mode == "weekly":
            iso_y, iso_w, _ = dt.date(yr, mo, dy).isocalendar()
            b = f"{iso_y}-W{iso_w:02d}"
            if b != last_bucket:
                sched.add(t)
                last_bucket = b
        elif mode == "biweekly":
            iso_y, iso_w, _ = dt.date(yr, mo, dy).isocalendar()
            b = f"{iso_y}-B{(iso_w - 1) // 2:02d}"
            if b != last_bucket:
                sched.add(t)
                last_bucket = b
    if not sched and start_idx <= end_idx:
        sched.add(start_idx)
    return sched


def _select_and_weight_at_signal(panel: MarketPanel, t_sig: int, spec: SimSpec, *, nav_mult: float = 1.0,
                                 research_scores: np.ndarray | None = None) -> dict[int, float]:
    """在訊號日 `t_sig` 嚴格僅使用 `<= t_sig` 資料選出標的並計算目標權重。"""
    N = len(panel.codes)
    elig = np.isfinite(panel.close[t_sig]) & (panel.close[t_sig] > 0) & np.isfinite(panel.tri[t_sig])
    elig &= panel.avg_turnover_20d_m[t_sig] >= float(spec.min_avg_turnover_m)

    if spec.exclude_construction:
        for j, code in enumerate(panel.codes):
            if not elig[j]:
                continue
            ind = panel.industries.get(code, "")
            if any(kw in ind for kw in _CONSTRUCTION_KWS) or code.startswith("25"):
                elig[j] = False

    if spec.exclude_cyclical_peak:
        for j, code in enumerate(panel.codes):
            if elig[j] and code in CYCLICAL_CODES_MAP:
                elig[j] = False

    if spec.min_rev_yoy is not None:
        elig &= np.isfinite(panel.rev_yoy[t_sig]) & (panel.rev_yoy[t_sig] >= float(spec.min_rev_yoy))
    if spec.min_rev_mom is not None:
        elig &= np.isfinite(panel.rev_mom[t_sig]) & (panel.rev_mom[t_sig] >= float(spec.min_rev_mom))
    if spec.min_rev_cum_yoy is not None:
        elig &= np.isfinite(panel.rev_cum_yoy[t_sig]) & (panel.rev_cum_yoy[t_sig] >= float(spec.min_rev_cum_yoy))
    if spec.require_rev_accel:
        elig &= panel.rev_accel[t_sig]
    if spec.min_gross_margin is not None:
        elig &= np.isfinite(panel.gm_q[t_sig]) & (panel.gm_q[t_sig] >= float(spec.min_gross_margin))
    if spec.min_op_margin is not None:
        elig &= np.isfinite(panel.opm_q[t_sig]) & (panel.opm_q[t_sig] >= float(spec.min_op_margin))
    if spec.require_gm_up_yoy:
        elig &= panel.gm_up[t_sig]
    if spec.require_opm_up_yoy:
        elig &= panel.opm_up[t_sig]
    if spec.min_roic is not None:
        elig &= np.isfinite(panel.roic_q[t_sig]) & (panel.roic_q[t_sig] >= float(spec.min_roic))
    if spec.min_gp_to_assets is not None:
        elig &= np.isfinite(panel.gp_to_assets_q[t_sig]) & (panel.gp_to_assets_q[t_sig] >= float(spec.min_gp_to_assets))
    if spec.min_f_score is not None:
        elig &= np.isfinite(panel.f_score_q[t_sig]) & (panel.f_score_q[t_sig] >= float(spec.min_f_score))
    if spec.require_above_ma60:
        elig &= panel.above_ma60[t_sig]
    if spec.require_above_ma240:
        elig &= panel.above_ma240[t_sig]

    if research_scores is not None:
        elig &= np.isfinite(research_scores)
    cand_idx = np.flatnonzero(elig)
    if len(cand_idx) == 0:
        return {}

    # 排序打分
    rk = (spec.rank_by or "rev_yoy").lower()
    if research_scores is not None:
        scores = research_scores[cand_idx]
    elif rk == "rev_cum_yoy":
        scores = np.nan_to_num(panel.rev_cum_yoy[t_sig, cand_idx], nan=-999.0)
    elif rk == "roic":
        scores = np.nan_to_num(panel.roic_q[t_sig, cand_idx], nan=-999.0)
    elif rk == "gp_to_assets":
        scores = np.nan_to_num(panel.gp_to_assets_q[t_sig, cand_idx], nan=-999.0)
    elif rk == "op_margin":
        scores = np.nan_to_num(panel.opm_q[t_sig, cand_idx], nan=-999.0)
    elif rk == "f_score":
        scores = np.nan_to_num(panel.f_score_q[t_sig, cand_idx], nan=-1.0) * 100.0 + np.nan_to_num(panel.rev_yoy[t_sig, cand_idx], nan=0.0)
    elif rk == "composite":
        # 橫斷面百分位綜合分（營收年增 + 營益率 + ROIC + F-Score）
        def _pct_rank(arr: np.ndarray) -> np.ndarray:
            v = np.nan_to_num(arr, nan=np.nanmedian(arr) if np.any(np.isfinite(arr)) else 0.0)
            if len(v) <= 1:
                return np.ones_like(v)
            order = np.argsort(np.argsort(v))
            return order / float(len(v) - 1)
        scores = (
            _pct_rank(panel.rev_yoy[t_sig, cand_idx])
            + _pct_rank(panel.opm_q[t_sig, cand_idx])
            + _pct_rank(panel.roic_q[t_sig, cand_idx])
            + _pct_rank(panel.f_score_q[t_sig, cand_idx])
        )
    else:
        scores = np.nan_to_num(panel.rev_yoy[t_sig, cand_idx], nan=-999.0)

    # 穩定排序（同分依股票代號升冪）
    order = sorted(range(len(cand_idx)), key=lambda i: (-float(scores[i]), panel.codes[int(cand_idx[i])]))
    ordered_all = [int(cand_idx[i]) for i in order]

    cap_m = float(spec.capital_twd) * max(0.0, float(nav_mult)) / 1e6 if (spec.capital_twd > 0 and spec.max_vol_participation > 0) else 0.0
    single_cap = float(spec.max_single_weight) if (spec.max_single_weight is not None and spec.max_single_weight > 0) else 1.0
    has_ind_cap = 0.05 < spec.max_industry_weight < 0.999

    def _stock_cap(ci: int) -> float:
        c_lim = single_cap
        if cap_m > 0:
            max_alloc_m = float(panel.avg_turnover_20d_m[t_sig, ci]) * float(spec.max_vol_participation)
            c_lim = min(c_lim, max(0.0, max_alloc_m / cap_m))
        return c_lim

    # 瀑布式選股：嚴格維持 len(picked) <= spec.max_positions；當單一產業於組合內已滿載或個股容量為 0 時跳過冗餘同業，由候補遞補
    if spec.reallocate_clipped_weight and len(ordered_all) > spec.max_positions and (has_ind_cap or cap_m > 0):
        picked: list[int] = []
        skipped: list[int] = []
        base_slot_w = 1.0 / float(spec.max_positions)
        ind_est: dict[str, float] = {}
        for ci in ordered_all:
            if len(picked) >= spec.max_positions:
                break
            sc = _stock_cap(ci)
            if sc <= 1e-5:
                continue
            ind = panel.industries.get(panel.codes[ci]) or ""
            if has_ind_cap and ind and ind_est.get(ind, 0.0) >= spec.max_industry_weight - 1e-7:
                skipped.append(ci)
                continue
            picked.append(ci)
            if ind:
                ind_est[ind] = ind_est.get(ind, 0.0) + min(base_slot_w, sc)
        # 若跨產業候補仍不足 max_positions，再依原排名補回被跳過的標的（維持原最高總倉位）
        for ci in skipped:
            if len(picked) >= spec.max_positions:
                break
            picked.append(ci)
        if not picked:
            picked = ordered_all[: spec.max_positions]
    else:
        picked = ordered_all[: spec.max_positions]

    k = len(picked)
    if k == 0:
        return {}

    # 權重配置（equal / inv_vol / hrp_cvar）
    w_scheme = (spec.weight_scheme or "equal").lower()
    win_start = max(1, t_sig - 60)
    if k >= 2 and w_scheme in ("inv_vol", "hrp_cvar") and (t_sig - win_start) >= 20:
        R_sub = panel.daily_ret[win_start : t_sig + 1, :][:, picked]
        if w_scheme == "hrp_cvar" and (t_sig - win_start) >= 35:
            try:
                cov_s, _, corr_s = ledoit_wolf_shrinkage(R_sub)
                w_arr, _, _ = compute_hrp_weights(cov_s, corr_s, returns=R_sub, risk_measure="cvar")
            except Exception:
                sd = np.maximum(np.std(R_sub, axis=0, ddof=1), 0.008)
                w_arr = (1.0 / sd) / np.sum(1.0 / sd)
        else:
            sd = np.maximum(np.std(R_sub, axis=0, ddof=1), 0.008)
            w_arr = (1.0 / sd) / np.sum(1.0 / sd)
    else:
        w_arr = np.full(k, 1.0 / k, dtype=np.float64)

    stock_caps = np.array([_stock_cap(ci) for ci in picked], dtype=np.float64)
    inds_picked = [panel.industries.get(panel.codes[ci]) or "" for ci in picked]

    # 受約束迭代裁切＋剩餘權重重分配（Water-filling）：嚴守個股與產業上限，同時把裁切餘額重分配給未碰頂標的
    max_iters = 8 if spec.reallocate_clipped_weight else 1
    for _ in range(max_iters):
        capped_inds: set[str] = set()
        if has_ind_cap:
            ind_sum: dict[str, float] = {}
            for idx_p, ind in enumerate(inds_picked):
                if ind:
                    ind_sum[ind] = ind_sum.get(ind, 0.0) + float(w_arr[idx_p])
            for idx_p, ind in enumerate(inds_picked):
                if ind and ind_sum[ind] > spec.max_industry_weight + 1e-9:
                    w_arr[idx_p] *= spec.max_industry_weight / ind_sum[ind]
                    capped_inds.add(ind)
                elif ind and ind_sum[ind] >= spec.max_industry_weight - 1e-7:
                    capped_inds.add(ind)

        w_arr = np.minimum(w_arr, stock_caps)
        if not spec.reallocate_clipped_weight:
            break

        rem = 1.0 - float(np.sum(w_arr))
        if rem <= 1e-6:
            break
        free_mask = np.array(
            [
                (w_arr[idx_p] < stock_caps[idx_p] - 1e-7)
                and (not inds_picked[idx_p] or inds_picked[idx_p] not in capped_inds)
                and (w_arr[idx_p] > 1e-9)
                for idx_p in range(k)
            ],
            dtype=bool,
        )
        if not np.any(free_mask):
            break
        free_sum = float(np.sum(w_arr[free_mask]))
        if free_sum <= 1e-9:
            break
        w_arr[free_mask] += rem * (w_arr[free_mask] / free_sum)

    return {picked[i]: float(w_arr[i]) for i in range(k) if w_arr[i] > 1e-5}


def _simulate_core(panel: MarketPanel, spec: SimSpec, *, cost_mult: float = 1.0,
                   research_scores: dict[int, np.ndarray] | None = None) -> dict[str, Any]:
    """核心逐日模擬迴圈（含漲跌停鎖死順延、移動停利與逐筆交易帳本）。"""
    start_i = bisect.bisect_left(panel.dates, spec.start_date)
    end_i = (bisect.bisect_right(panel.dates, spec.end_date) - 1) if spec.end_date else (len(panel.dates) - 1)
    start_i = max(1, min(start_i, len(panel.dates) - 2))
    end_i = max(start_i + 1, min(end_i, len(panel.dates) - 1))

    buy_cost = (0.001425 * float(spec.fee_discount) + float(spec.slippage_bps) / 10000.0) * cost_mult
    sell_cost = (0.001425 * float(spec.fee_discount) + float(spec.tax_rate) + float(spec.slippage_bps) / 10000.0) * cost_mult

    sig_days = _build_rebalance_schedule(panel.dates, start_i, end_i, spec.rebalance)
    pending_target: tuple[int, dict[int, float]] | None = None  # (exec_day_idx, target_weights)
    # 待執行賣出／調降權重佇列：ci -> (target_weight, reason, is_stop_priority)
    pending_sells: dict[int, tuple[float, str, bool]] = {}

    # 目前持倉狀態：ci -> {weight, entry_date, entry_px, entry_tri, peak_tri, min_tri}
    holdings: dict[int, dict[str, Any]] = {}
    cash_w = 1.0
    equity = 1.0
    eq_curve = np.ones(end_i - start_i + 1, dtype=np.float64)
    bm_base = float(panel.bm_0050_tri[start_i]) or 1.0
    bm_curve = panel.bm_0050_tri[start_i : end_i + 1] / bm_base

    trades: list[dict[str, Any]] = []
    turnover_events: list[float] = []
    total_one_way_turn = 0.0
    limit_blocked_buys = 0
    limit_delayed_sells = 0

    for step, t in enumerate(range(start_i, end_i + 1)):
        d_iso = panel.dates[t]

        # 1. 先結算昨日持倉在今日收盤之漲跌（Mark-to-Market at Close）
        if step > 0 and holdings:
            port_gross = cash_w
            delisted_now: list[int] = []
            for ci, pos in holdings.items():
                r_t = float(panel.daily_ret[t, ci])
                # 檢查是否連續無報價超過 30 個交易日（視為下市失聯保護）
                if np.isnan(panel.close[t, ci]):
                    pos["missing_days"] = pos.get("missing_days", 0) + 1
                    if pos["missing_days"] >= 30:
                        r_t = -0.50  # 保守清算折價
                        delisted_now.append(ci)
                else:
                    pos["missing_days"] = 0
                pos["weight"] *= (1.0 + r_t)
                cur_tri = float(panel.tri[t, ci]) if np.isfinite(panel.tri[t, ci]) else pos["cur_tri"] * (1.0 + r_t)
                pos["cur_tri"] = cur_tri
                pos["peak_tri"] = max(pos["peak_tri"], cur_tri)
                pos["min_tri"] = min(pos["min_tri"], cur_tri)
                port_gross += pos["weight"]

            if port_gross > 1e-12:
                equity *= port_gross
                cash_w /= port_gross
                for pos in holdings.values():
                    pos["weight"] /= port_gross
            for ci in delisted_now:
                pos = holdings.pop(ci)
                pending_sells.pop(ci, None)
                delist_fee = pos["weight"] * sell_cost
                cash_w += max(0.0, pos["weight"] - delist_fee)
                equity *= max(0.0, 1.0 - delist_fee)
                norm_d = cash_w + sum(p["weight"] for p in holdings.values())
                if norm_d > 1e-9:
                    cash_w /= norm_d
                    for p in holdings.values():
                        p["weight"] /= norm_d
                ret_pct = (pos["cur_tri"] / pos["entry_tri"] - 1.0) * 100.0
                trades.append({
                    "code": panel.codes[ci],
                    "name": panel.names.get(panel.codes[ci], ""),
                    "entry_date": pos["entry_date"],
                    "exit_date": d_iso,
                    "entry_price": round(pos["entry_px"], 2),
                    "exit_price": None,
                    "ret_pct": round(ret_pct - (buy_cost + sell_cost) * 100.0, 2),
                    "mae_pct": round((pos["min_tri"] / pos["entry_tri"] - 1.0) * 100.0, 2),
                    "mfe_pct": round((pos["peak_tri"] / pos["entry_tri"] - 1.0) * 100.0, 2),
                    "reason": "停牌／下市清算保護",
                })

        # 2. 執行排定於今日收盤成交之停損／移動停利出場或定期換倉（停損風控嚴格優先於換倉名單！）
        is_rebal_exec = pending_target is not None and t >= pending_target[0]
        if pending_sells or is_rebal_exec:
            if is_rebal_exec and pending_target is not None:
                target_w: dict[int, float] = dict(pending_target[1])
                pending_target = None
                # 停損優先：已觸發停損／移動停利之持倉強制目標歸 0，不得因換倉名單續留或補買；非停損之舊換倉順延由新換倉目標接管
                for ci_s, (_tw_s, _rsn_s, is_stop_s) in list(pending_sells.items()):
                    if is_stop_s:
                        target_w[ci_s] = 0.0
                    else:
                        pending_sells.pop(ci_s, None)
            else:
                target_w = {
                    ci: (min(pending_sells[ci][0], pos["weight"]) if ci in pending_sells else pos["weight"])
                    for ci, pos in holdings.items()
                }

            two_way_turn = 0.0
            cost_drag = 0.0

            # 2a. 先處理賣出與調降權重（若當日跌停 <= -9.6% 或停牌無量則無法賣出，強制保留精確目標權重順延！）
            for ci in list(holdings.keys()):
                cur_w = holdings[ci]["weight"]
                tgt_w = target_w.get(ci, 0.0)
                if tgt_w >= cur_w - 1e-5:
                    if ci in pending_sells and not pending_sells[ci][2]:
                        pending_sells.pop(ci, None)
                    continue
                prev_ps = pending_sells.get(ci)
                sell_reason = (
                    prev_ps[1]
                    if prev_ps
                    else (holdings[ci].get("exit_reason") or ("定期換倉" if is_rebal_exec else "風控出場"))
                )
                is_stop_flag = bool(prev_ps[2]) if prev_ps else False

                px_today = panel.close[t, ci]
                vol_today = panel.volume_lots[t, ci]
                ret_today = panel.daily_ret[t, ci]
                close_lim = float(panel.close_limit_pct[t])
                can_sell = np.isfinite(px_today) and px_today > 0 and vol_today > 0 and ret_today > -close_lim
                if not can_sell:
                    limit_delayed_sells += 1
                    delayed_rsn = sell_reason if is_stop_flag else ("換倉調降權重順延" if tgt_w > 1e-5 else "定期換倉順延")
                    pending_sells[ci] = (tgt_w, delayed_rsn, is_stop_flag)
                    continue
                pending_sells.pop(ci, None)
                sell_diff = cur_w - tgt_w
                two_way_turn += sell_diff
                cost_drag += sell_diff * sell_cost
                cash_w += sell_diff
                if tgt_w <= 1e-5:
                    pos = holdings.pop(ci)
                    gross_ret = (pos["cur_tri"] / pos["entry_tri"] - 1.0) * 100.0
                    net_ret = gross_ret - (buy_cost + sell_cost) * 100.0
                    trades.append({
                        "code": panel.codes[ci],
                        "name": panel.names.get(panel.codes[ci], ""),
                        "entry_date": pos["entry_date"],
                        "exit_date": d_iso,
                        "entry_price": round(pos["entry_px"], 2),
                        "exit_price": round(float(px_today), 2),
                        "ret_pct": round(net_ret, 2),
                        "mae_pct": round((pos["min_tri"] / pos["entry_tri"] - 1.0) * 100.0, 2),
                        "mfe_pct": round((pos["peak_tri"] / pos["entry_tri"] - 1.0) * 100.0, 2),
                        "reason": sell_reason,
                    })
                else:
                    holdings[ci]["weight"] = tgt_w

            # 2b. 再處理新進與調升權重（若當日漲停 >= +9.6% 或無量停牌則禁新進，保留為現金；跳過所有待賣出／順延標的）
            buy_requests: list[tuple[int, float]] = []
            for ci, tgt_w in target_w.items():
                if ci in pending_sells:
                    continue
                cur_w = holdings[ci]["weight"] if ci in holdings else 0.0
                if tgt_w > cur_w + 1e-5:
                    px_today = panel.close[t, ci]
                    vol_today = panel.volume_lots[t, ci]
                    ret_today = panel.daily_ret[t, ci]
                    close_lim = float(panel.close_limit_pct[t])
                    can_buy = np.isfinite(px_today) and px_today > 0 and vol_today > 0 and ret_today < close_lim
                    if not can_buy:
                        limit_blocked_buys += 1
                        continue
                    buy_requests.append((ci, tgt_w - cur_w))

            tot_buy_need = sum(x[1] for x in buy_requests)
            avail_cash = max(0.0, cash_w - cost_drag)
            scale = min(1.0, avail_cash / (tot_buy_need * (1.0 + buy_cost))) if tot_buy_need > 1e-9 else 1.0

            for ci, diff_w in buy_requests:
                actual_add = diff_w * scale
                if actual_add <= 1e-5:
                    continue
                two_way_turn += actual_add
                cost_drag += actual_add * buy_cost
                cash_w -= actual_add
                if ci in holdings:
                    holdings[ci]["weight"] += actual_add
                else:
                    cur_tri = float(panel.tri[t, ci])
                    holdings[ci] = {
                        "weight": actual_add,
                        "entry_date": d_iso,
                        "entry_px": float(panel.close[t, ci]),
                        "entry_tri": cur_tri,
                        "cur_tri": cur_tri,
                        "peak_tri": cur_tri,
                        "min_tri": cur_tri,
                        "missing_days": 0,
                    }

            if cost_drag > 0:
                equity *= max(0.0, 1.0 - cost_drag)
                cash_w = max(0.0, cash_w - cost_drag)
                norm = cash_w + sum(p["weight"] for p in holdings.values())
                if norm > 1e-9:
                    cash_w /= norm
                    for p in holdings.values():
                        p["weight"] /= norm
            # 單邊換手 = 0.5 * (賣出權重 + 買進權重)；全期合計含停損、移動停利與順延成交
            total_one_way_turn += two_way_turn * 0.5
            if is_rebal_exec:
                turnover_events.append(two_way_turn * 0.5)

        # 3. 收盤後檢查部位停損／停利／移動停利（訊號產生於今日收盤，排入次一交易日執行！）
        if holdings and (
            spec.stop_loss_pct is not None
            or spec.take_profit_pct is not None
            or (spec.trail_stop_activation_pct is not None and spec.trail_stop_drawdown_pct is not None)
        ):
            for ci, pos in holdings.items():
                if ci in pending_sells and pending_sells[ci][2]:
                    continue
                ret_entry_pct = (pos["cur_tri"] / pos["entry_tri"] - 1.0) * 100.0
                peak_ret_pct = (pos["peak_tri"] / pos["entry_tri"] - 1.0) * 100.0
                if spec.stop_loss_pct is not None and ret_entry_pct <= -abs(float(spec.stop_loss_pct)):
                    rsn = f"觸發停損 (-{abs(float(spec.stop_loss_pct)):.1f}%)"
                    pos["exit_reason"] = rsn
                    pending_sells[ci] = (0.0, rsn, True)
                elif spec.take_profit_pct is not None and ret_entry_pct >= abs(float(spec.take_profit_pct)):
                    rsn = f"觸發停利 (+{abs(float(spec.take_profit_pct)):.1f}%)"
                    pos["exit_reason"] = rsn
                    pending_sells[ci] = (0.0, rsn, True)
                elif (
                    spec.trail_stop_activation_pct is not None
                    and spec.trail_stop_drawdown_pct is not None
                    and peak_ret_pct >= float(spec.trail_stop_activation_pct)
                ):
                    dd_from_peak_pct = (pos["cur_tri"] / pos["peak_tri"] - 1.0) * 100.0
                    if dd_from_peak_pct <= -abs(float(spec.trail_stop_drawdown_pct)):
                        rsn = f"觸發移動停利 (峰值 +{peak_ret_pct:.1f}% 回吐 {dd_from_peak_pct:.1f}%)"
                        pos["exit_reason"] = rsn
                        pending_sells[ci] = (0.0, rsn, True)

        # 4. 收盤後檢查是否為定期換倉訊號日（強制延遲至少 1 個交易日收盤執行）
        if t in sig_days:
            if research_scores is None:
                tw = _select_and_weight_at_signal(panel, t, spec, nav_mult=equity)
            else:
                tw = _select_and_weight_at_signal(panel, t, spec, nav_mult=equity,
                                                  research_scores=research_scores[t])
            pending_target = (t + max(1, spec.exec_delay_days), tw)

        eq_curve[step] = equity

    sim_dates = panel.dates[start_i : end_i + 1]
    cur_holdings_out = sorted(
        [
            {
                "code": panel.codes[ci],
                "name": panel.names.get(panel.codes[ci], ""),
                "industry": panel.industries.get(panel.codes[ci], ""),
                "weight_pct": round(pos["weight"] * 100.0, 2),
                "entry_date": pos["entry_date"],
                "entry_price": round(pos["entry_px"], 2),
                "latest_price": round(float(panel.close[end_i, ci]), 2) if np.isfinite(panel.close[end_i, ci]) else None,
                "unrealized_ret_pct": round((pos["cur_tri"] / pos["entry_tri"] - 1.0) * 100.0, 2),
            }
            for ci, pos in holdings.items()
        ],
        key=lambda x: -x["weight_pct"],
    )
    return {
        "dates": sim_dates,
        "eq_curve": eq_curve,
        "bm_curve": bm_curve,
        "bm_name": panel.bm_name,
        "trades": trades,
        "current_holdings": cur_holdings_out,
        "cash_weight_pct": round(cash_w * 100.0, 2),
        "avg_one_way_turnover_pct": round(float(np.mean(turnover_events)) * 100.0, 2) if turnover_events else 0.0,
        "total_one_way_turnover_pct": round(total_one_way_turn * 100.0, 2),
        "annualized_one_way_turnover_pct": round(total_one_way_turn * 100.0 / max(len(sim_dates) / 252.0, 1e-9), 2),
        "rebalance_count": len(turnover_events),
        "limit_blocked_buys": limit_blocked_buys,
        "limit_delayed_sells": limit_delayed_sells,
    }


def _compute_perf_metrics(dates: list[str], eq: np.ndarray, bm: np.ndarray) -> dict[str, Any]:
    T = len(eq)
    if T < 2:
        return {}
    d0 = dt.date.fromisoformat(dates[0])
    d1 = dt.date.fromisoformat(dates[-1])
    years = max(1.0 / 252.0, (d1 - d0).days / 365.25)

    tot_ret = (float(eq[-1]) / float(eq[0]) - 1.0) * 100.0
    bm_tot_ret = (float(bm[-1]) / float(bm[0]) - 1.0) * 100.0
    cagr = ((float(eq[-1]) / float(eq[0])) ** (1.0 / years) - 1.0) * 100.0 if float(eq[-1]) > 0 else -100.0
    bm_cagr = ((float(bm[-1]) / float(bm[0])) ** (1.0 / years) - 1.0) * 100.0 if float(bm[-1]) > 0 else -100.0

    r_d = np.diff(eq) / np.maximum(eq[:-1], 1e-12)
    bm_d = np.diff(bm) / np.maximum(bm[:-1], 1e-12)
    ann_vol = float(np.std(r_d, ddof=1) * math.sqrt(252)) * 100.0 if len(r_d) >= 2 else 0.0
    down_d = np.minimum(r_d, 0.0)
    down_vol = float(np.sqrt(np.mean(down_d ** 2)) * math.sqrt(252)) * 100.0 if len(r_d) >= 2 else 0.0
    mean_ann = float(np.mean(r_d) * 252) * 100.0
    sharpe = round(mean_ann / ann_vol, 2) if ann_vol > 1e-6 else 0.0
    sortino = round(mean_ann / down_vol, 2) if down_vol > 1e-6 else 0.0

    peaks = np.maximum.accumulate(eq)
    dd = (eq / np.maximum(peaks, 1e-12) - 1.0) * 100.0
    mdd = float(np.min(dd))
    bm_peaks = np.maximum.accumulate(bm)
    bm_dd = (bm / np.maximum(bm_peaks, 1e-12) - 1.0) * 100.0
    bm_mdd = float(np.min(bm_dd))
    calmar = round(cagr / abs(mdd), 2) if abs(mdd) > 1e-6 else 0.0

    # 月度報酬熱力表與對基準月超額檢定
    month_end_idx: dict[str, int] = {}
    for i, d in enumerate(dates):
        month_end_idx[d[:7]] = i
    yms = sorted(month_end_idx.keys())
    monthly_table: dict[str, dict[str, float]] = {}
    m_rets: list[float] = []
    m_excess: list[float] = []
    prev_e, prev_b = float(eq[0]), float(bm[0])
    for ym in yms:
        idx = month_end_idx[ym]
        cur_e, cur_b = float(eq[idx]), float(bm[idx])
        mr = (cur_e / prev_e - 1.0) * 100.0 if prev_e > 0 else 0.0
        br = (cur_b / prev_b - 1.0) * 100.0 if prev_b > 0 else 0.0
        prev_e, prev_b = cur_e, cur_b
        yr_s, mo_s = ym[:4], ym[5:7]
        monthly_table.setdefault(yr_s, {})[mo_s] = round(mr, 2)
        m_rets.append(mr)
        m_excess.append(mr - br)

    for yr_s, mdict in monthly_table.items():
        prod = 1.0
        for v in mdict.values():
            prod *= (1.0 + v / 100.0)
        mdict["YTD"] = round((prod - 1.0) * 100.0, 2)

    win_months_pct = round(sum(1 for x in m_rets if x > 0) / len(m_rets) * 100.0, 1) if m_rets else 0.0
    beat_bm_months_pct = round(sum(1 for x in m_excess if x > 0) / len(m_excess) * 100.0, 1) if m_excess else 0.0
    p_val_excess = centered_bootstrap_test(m_excess).get("p_one_sided") if len(m_excess) >= 8 else None
    holdout = temporal_holdout_check(m_rets) if len(m_rets) >= 12 else {"passed": False, "reason": "月數不足 12 期"}

    # 為控制 JSON 體積，前端曲線若超過 600 點做等距抽樣保留首尾與極值，同時保留精確指標
    stride = max(1, T // 550)
    idx_plot = sorted(set(range(0, T, stride)) | {0, T - 1, int(np.argmin(dd))})
    return {
        "from_date": dates[0],
        "to_date": dates[-1],
        "trading_days": T,
        "years": round(years, 2),
        "total_return_pct": round(tot_ret, 2),
        "bm_total_return_pct": round(bm_tot_ret, 2),
        "cagr_pct": round(cagr, 2),
        "bm_cagr_pct": round(bm_cagr, 2),
        "excess_cagr_pp": round(cagr - bm_cagr, 2),
        "ann_vol_pct": round(ann_vol, 2),
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "max_drawdown_pct": round(mdd, 2),
        "bm_max_drawdown_pct": round(bm_mdd, 2),
        "win_months_pct": win_months_pct,
        "beat_bm_months_pct": beat_bm_months_pct,
        "excess_monthly_pvalue": round(float(p_val_excess), 4) if p_val_excess is not None else None,
        "holdout_check": holdout,
        "monthly_heatmap": monthly_table,
        # 共用月／年報酬熱力矩陣（holdings/monthly_returns.py；含不完整月份標記與只用完整月份的底部統計）
        "monthly_matrix": compute_monthly_returns(zip(dates, (float(x) for x in eq)), as_of=dt.date.today()),
        "bm_monthly_matrix": compute_monthly_returns(zip(dates, (float(x) for x in bm)), as_of=dt.date.today()),
        "chart_series": {
            "dates": [dates[i] for i in idx_plot],
            "strategy_eq": [round(float(eq[i]) * 100.0, 2) for i in idx_plot],
            "benchmark_eq": [round(float(bm[i]) * 100.0, 2) for i in idx_plot],
            "strategy_dd": [round(float(dd[i]), 2) for i in idx_plot],
            "benchmark_dd": [round(float(bm_dd[i]), 2) for i in idx_plot],
        },
    }


# ── Phase 2：成交延遲掃描、滾動重選參數樣本外效率、報告卡三燈 ─────────────────
# 借鏡 Blave-TW/blave-agent（Apache-2.0）lib/runner.py 成交延遲重算、lib/walk_forward.py 滾動驗證、
# 報告卡 gate_checks 三燈之思路，自行重寫；延遲最小為 1 日（0 日等於同盤偷看收盤，不掃）。

EXEC_DELAY_SCAN_DAYS: tuple[int, ...] = (1, 2, 3, 5)
WF_TRAIN_MONTHS = 36
WF_TEST_MONTHS = 6
WF_MIN_OOS_TRADES = 30
# 各預設策略做滾動驗證時掃描的主門檻欄位（另一軸固定掃持股檔數）
WF_PRIMARY_AXIS: dict[str, str] = {
    "monthly_rev_quality": "min_rev_yoy",
    "three_margins_up": "min_rev_yoy",
    "roic_moat": "min_roic",
    "revenue_breakout": "min_rev_yoy",
    "forensic_turnaround": "min_f_score",
}
_WF_CUSTOM_AXIS_ORDER = (
    "min_rev_yoy", "min_roic", "min_op_margin", "min_gross_margin", "min_rev_cum_yoy", "min_rev_mom", "min_f_score",
)
LIGHT_LABELS = {"pass": "通過", "fail": "未通過", "not_applicable": "不適用"}


def _roundtrip_cost_pct(spec: SimSpec) -> float:
    """完整進出一次的成本（%）：雙邊手續費＋證交稅＋雙邊滑價。"""
    return (0.001425 * float(spec.fee_discount) * 2.0 + float(spec.tax_rate) + float(spec.slippage_bps) / 10000.0 * 2.0) * 100.0


def _monthly_returns_and_trades(sim: dict[str, Any]) -> tuple[list[str], list[float], list[float]]:
    """把逐日淨值轉成逐月報酬（%），並依進場月份統計每月新建部位筆數（含期末未平倉）。"""
    dates = list(sim["dates"])
    eq = sim["eq_curve"]
    month_end_idx: dict[str, int] = {}
    for i, d in enumerate(dates):
        month_end_idx[d[:7]] = i
    yms = sorted(month_end_idx)
    rets: list[float] = []
    prev = float(eq[0])
    for ym in yms:
        cur = float(eq[month_end_idx[ym]])
        rets.append((cur / prev - 1.0) * 100.0 if prev > 0 else 0.0)
        prev = cur
    cnt: dict[str, int] = {}
    for t in sim.get("trades") or []:
        k = str(t.get("entry_date") or "")[:7]
        cnt[k] = cnt.get(k, 0) + 1
    for h in sim.get("current_holdings") or []:
        k = str(h.get("entry_date") or "")[:7]
        cnt[k] = cnt.get(k, 0) + 1
    return yms, rets, [float(cnt.get(ym, 0)) for ym in yms]


def run_exec_delay_scan(
    panel: MarketPanel,
    spec: SimSpec,
    *,
    delays: tuple[int, ...] = EXEC_DELAY_SCAN_DAYS,
) -> dict[str, Any]:
    """成交延遲穩健度：把收盤訊號到收盤成交的延遲改成 1、2、3、5 個交易日重算。

    判定：基準延遲下年化夏普 <= 0 為「不適用」；所有延遲的年化報酬皆 > 0 且最差夏普至少保留基準的 50%
    為「通過」；否則「未通過」（策略獲利高度依賴成交時點）。
    """
    base_delay = max(1, min(5, int(spec.exec_delay_days)))
    scan = sorted({max(1, min(5, int(d))) for d in delays} | {base_delay})
    rows: list[dict[str, Any]] = []
    for d in scan:
        sim = _simulate_core(panel, dataclasses.replace(spec, exec_delay_days=d), cost_mult=1.0)
        perf = _compute_perf_metrics(sim["dates"], sim["eq_curve"], sim["bm_curve"])
        rows.append({
            "delay_days": d,
            "cagr_pct": perf.get("cagr_pct"),
            "sharpe": perf.get("sharpe"),
            "excess_cagr_pp": perf.get("excess_cagr_pp"),
            "max_drawdown_pct": perf.get("max_drawdown_pct"),
        })
    base = next(r for r in rows if r["delay_days"] == base_delay)
    base_sh = float(base.get("sharpe") or 0.0)
    sharpes = [float(r.get("sharpe") or 0.0) for r in rows]
    cagrs = [float(r.get("cagr_pct") or 0.0) for r in rows]
    worst = min(rows, key=lambda r: float(r.get("sharpe") or 0.0))
    if base_sh <= 0.0:
        status = "not_applicable"
        summary = f"基準延遲 {base_delay} 日下年化夏普 {base_sh:.2f} <= 0，策略本身沒有正向表現，延遲敏感度無判讀意義。"
        retention = None
    else:
        retention = min(sharpes) / base_sh
        if all(c > 0.0 for c in cagrs) and retention >= 0.5:
            status = "pass"
            summary = (
                f"延遲 {scan[0]} 到 {scan[-1]} 日成交，年化報酬皆為正，最差夏普 {worst['sharpe']}"
                f"（延遲 {worst['delay_days']} 日）保留基準 {base_sh:.2f} 的 {retention * 100:.0f}%。"
            )
        else:
            status = "fail"
            neg = [r["delay_days"] for r in rows if float(r.get("cagr_pct") or 0.0) <= 0.0]
            neg_txt = f"延遲 {'、'.join(str(x) for x in neg)} 日年化報酬轉負；" if neg else ""
            summary = (
                f"{neg_txt}最差夏普 {worst['sharpe']}（延遲 {worst['delay_days']} 日）只保留基準 {base_sh:.2f} 的 "
                f"{retention * 100:.0f}%（門檻 50%），獲利高度依賴成交時點。"
            )
    return {
        "status": status,
        "passed": status == "pass",
        "base_delay_days": base_delay,
        "sharpe_retention": round(retention, 3) if retention is not None else None,
        "rows": rows,
        "summary": summary,
    }


def _wf_axis_values(spec: SimSpec) -> tuple[str | None, list[Any] | None, str]:
    field = WF_PRIMARY_AXIS.get(spec.preset)
    if field is None:
        field = next((f for f in _WF_CUSTOM_AXIS_ORDER if getattr(spec, f) is not None), None)
    if field is None:
        return None, None, "沒有啟用任何可掃描的數值門檻，無法建立參數網格。"
    base = getattr(spec, field)
    if base is None:
        return None, None, f"主門檻 {field} 未設定，無法建立參數網格。"
    if field == "min_f_score":
        b = int(base)
        vals = sorted({max(0, b - 1), b, b + 1})
        if len(vals) < 3:
            return None, None, f"{field}={b} 無法對稱前後各掃 1 分。"
        return field, vals, ""
    bf = float(base)
    if bf <= 0.0:
        return None, None, f"主門檻 {field}={bf} 不是正數，無法做 ±20% 對稱掃描。"
    return field, [round(bf * 0.8, 4), bf, round(bf * 1.2, 4)], ""


def run_walk_forward_sim(
    panel: MarketPanel,
    spec: SimSpec,
    *,
    n_trials: int = 1,
    train_months: int = WF_TRAIN_MONTHS,
    test_months: int = WF_TEST_MONTHS,
    min_oos_trades: int = WF_MIN_OOS_TRADES,
) -> dict[str, Any]:
    """滾動重選參數樣本外效率：持股檔數 ×（主門檻 ±20%）3x3 網格，逐月淨報酬接 stat_guard.walk_forward_efficiency。

    每格以相同面板與成本模型完整模擬（每期淨報酬已含該格自身換倉成本）；
    換參數時另扣一次完整進出成本作為接縫成本保守上限。
    """
    field, col_vals, why = _wf_axis_values(spec)
    if field is None or col_vals is None:
        return {"status": "not_applicable", "passed": False, "summary": why, "grid": None}
    mp = int(spec.max_positions)
    row_vals = sorted({max(3, mp - 5), mp, mp + 5})
    if len(row_vals) < 3:
        row_vals = [mp, mp + 5, mp + 10]
    grid: list[list[list[float]]] = []
    trades_grid: list[list[list[float]]] = []
    yms_ref: list[str] | None = None
    for rv in row_vals:
        g_row: list[list[float]] = []
        t_row: list[list[float]] = []
        for cv in col_vals:
            cell_spec = dataclasses.replace(spec, max_positions=int(rv), **{field: cv})
            sim = _simulate_core(panel, cell_spec, cost_mult=1.0)
            yms, rets, tcnt = _monthly_returns_and_trades(sim)
            if yms_ref is None:
                yms_ref = yms
            elif yms != yms_ref:
                return {"status": "not_applicable", "passed": False, "summary": "各參數格月份不一致，無法對齊。", "grid": None}
            g_row.append(rets)
            t_row.append(tcnt)
        grid.append(g_row)
        trades_grid.append(t_row)
    n_months = len(yms_ref or [])
    if n_months < train_months + test_months:
        return {
            "status": "not_applicable",
            "passed": False,
            "summary": f"回測僅 {n_months} 個月，不足訓練 {train_months} 個月加測試 {test_months} 個月，無法滾動驗證。",
            "grid": {"rows": {"max_positions": row_vals}, "cols": {field: col_vals}},
        }
    wf = walk_forward_efficiency(
        n_trials=max(1, int(n_trials)),
        train_periods=train_months,
        test_periods=test_months,
        param_net_returns_pct=grid,
        param_trade_counts=trades_grid,
        seam_switch_cost_pct=round(_roundtrip_cost_pct(spec), 4),
        row_values=row_vals,
        col_values=col_vals,
        row_name="max_positions",
        col_name=field,
        annualize_per_year=12.0,
        min_oos_trades=min_oos_trades,
    )
    wf["grid"] = {"rows": {"max_positions": row_vals}, "cols": {field: col_vals}}
    wf["months"] = {"first": (yms_ref or [None])[0], "last": (yms_ref or [None])[-1], "count": n_months}
    wf["train_months"] = train_months
    wf["test_months"] = test_months
    return wf


# 滾動驗證狀態對應到穩健度燈號：效率本身的判讀（顯著性另由顯著性燈號負責）
_WF_LIGHT = {
    "pass": "pass",
    "oos_not_significant": "pass",
    "negative_oos": "fail",
    "low_efficiency": "fail",
}


def _light(status: str, summary: str, **extra: Any) -> dict[str, Any]:
    return {"status": status, "label": LIGHT_LABELS[status], "summary": summary, **extra}


def build_report_card(
    *,
    spec: SimSpec,
    perf: dict[str, Any],
    stress_2x_cagr: float | None,
    delay_scan: dict[str, Any] | None,
    walk_forward: dict[str, Any] | None,
    trials: dict[str, Any] | None,
) -> dict[str, Any]:
    """報告卡三燈：誠實成本、統計顯著、參數與時點穩健；每燈只有通過／未通過／不適用（附原因）。

    不設「已驗證」之類的總結綠燈：overall 只有在三燈全部通過時才是 pass，任何一燈未通過或不適用都不得顯示通過。
    """
    # 一、誠實成本：成本假設不得低於台股現股實際，且 2 倍費稅壓力下年化報酬仍為正
    if stress_2x_cagr is None:
        cost_l = _light("not_applicable", "未執行 2 倍費稅壓力測試。")
    elif float(spec.tax_rate) < 0.003 or float(spec.slippage_bps) <= 0.0:
        cost_l = _light(
            "fail",
            f"成本假設低於台股現股實際（證交稅 {float(spec.tax_rate) * 100:.2f}% 應 >= 0.30%、滑價 {float(spec.slippage_bps):.0f} bps 應 > 0）。",
        )
    elif float(stress_2x_cagr) > 0.0:
        cost_l = _light(
            "pass",
            f"費稅加倍後年化報酬 {float(stress_2x_cagr):+.2f}%（原始 {float(perf.get('cagr_pct') or 0.0):+.2f}%）仍為正。",
        )
    else:
        cost_l = _light(
            "fail",
            f"費稅加倍後年化報酬 {float(stress_2x_cagr):+.2f}% 不為正，獲利撐不住較高的實際成本。",
        )

    # 二、統計顯著：逐月超額報酬（對基準）單尾檢定，門檻依試驗帳本做 Bonferroni 校正
    p_ex = perf.get("excess_monthly_pvalue")
    n_tr = (trials or {}).get("n_trials_for_correction")
    if p_ex is None:
        sig_l = _light("not_applicable", "逐月超額報酬不足 8 期，無法檢定。")
    elif n_tr is None:
        sig_l = _light("not_applicable", "未接上試驗帳本，不知道累計試了幾組設定，無法做多重比較校正。", p_value=p_ex)
    else:
        mt = multiple_testing_risk(int(n_tr))
        thr = float(mt["bonferroni_alpha_exact"])
        corrected_note = "" if (trials or {}).get("corrected") else "（帳本雜湊鏈異常，次數已放大 10 倍保守計算）"
        if float(p_ex) <= thr:
            sig_l = _light(
                "pass",
                f"對基準逐月超額單尾 p={float(p_ex):.4g} <= Bonferroni 門檻 {thr:.4g}（累計 {n_tr} 組設定）{corrected_note}。",
                p_value=p_ex, threshold=thr, n_trials=n_tr,
            )
        else:
            sig_l = _light(
                "fail",
                f"對基準逐月超額單尾 p={float(p_ex):.4g} 未過 Bonferroni 門檻 {thr:.4g}（累計 {n_tr} 組設定）{corrected_note}，"
                "無法排除運氣。",
                p_value=p_ex, threshold=thr, n_trials=n_tr,
            )

    # 三、參數與時點穩健：前後期切分、成交延遲掃描、滾動重選參數樣本外效率，三項子檢查
    hold = perf.get("holdout_check") or {}
    h_status = hold.get("status")
    if h_status == "pass":
        sub_hold = ("pass", "前後期切分通過。")
    elif h_status in ("fail", "warn"):
        sub_hold = ("fail", f"前後期切分未通過（{hold.get('summary') or hold.get('reason') or h_status}）。")
    else:
        sub_hold = ("not_applicable", f"前後期切分不適用（{hold.get('reason') or hold.get('summary') or '樣本不足'}）。")
    if delay_scan is None:
        sub_delay = ("not_applicable", "未執行成交延遲掃描。")
    else:
        sub_delay = (delay_scan["status"], f"成交延遲：{delay_scan['summary']}")
    if walk_forward is None:
        sub_wf = ("not_applicable", "未執行滾動重選參數驗證。")
    else:
        sub_wf = (_WF_LIGHT.get(str(walk_forward.get("status")), "not_applicable"), f"滾動驗證：{walk_forward.get('summary')}")
    subs = {"temporal_holdout": sub_hold, "exec_delay": sub_delay, "walk_forward": sub_wf}
    sub_states = [s for s, _ in subs.values()]
    if "fail" in sub_states:
        rob_status = "fail"
    elif "not_applicable" in sub_states:
        rob_status = "not_applicable"
    else:
        rob_status = "pass"
    rob_l = _light(
        rob_status,
        " ".join(txt for _, txt in subs.values()),
        checks={k: {"status": s, "label": LIGHT_LABELS[s], "summary": t} for k, (s, t) in subs.items()},
    )

    lights = {"honest_cost": cost_l, "significance": sig_l, "robustness": rob_l}
    all_pass = all(v["status"] == "pass" for v in lights.values())
    blockers = [f"{name}：{v['label']}" for name, v in (("誠實成本", cost_l), ("統計顯著", sig_l), ("參數與時點穩健", rob_l)) if v["status"] != "pass"]
    return {
        "lights": lights,
        "overall": "pass" if all_pass else "not_pass",
        "overall_label": "三燈全部通過" if all_pass else "未全部通過（任何一燈未通過或不適用都不得視為通過）",
        "blockers": blockers,
        "trial_ledger": trials,
    }


def _data_fingerprint(panel: MarketPanel) -> str:
    if not panel.dates:
        return "empty"
    return f"{panel.dates[0]}~{panel.dates[-1]}:{len(panel.codes)}"


def run_backtest(
    store: Store | None = None,
    spec_in: dict[str, Any] | SimSpec | None = None,
    *,
    panel: MarketPanel | None = None,
    include_stress_gates: bool = True,
    include_robustness_scan: bool = True,
    public_only: bool = False,
    trial_ledger: Path | str | None = None,
    record_trial_entry: bool = True,
) -> dict[str, Any]:
    """執行通用策略回測並自動產出三關防自欺檢驗（前後期切分、2x 費稅壓力、含息 0050 對照）與報告卡三燈。

    trial_ledger：試驗帳本路徑。提供時（且 record_trial_entry=True）先記錄本次設定，再讀帳本的不重複設定數
    做顯著性 Bonferroni 校正；未提供時顯著性燈號標為「不適用」。只有使用者觸發的入口應記錄。
    include_robustness_scan：是否執行成交延遲掃描（4 次模擬）與 3x3 滾動驗證（9 次模擬）。
    """
    store = store or Store(readonly=True)
    spec = resolve_spec(spec_in)
    panel = panel or load_market_panel(store, start_date=spec.start_date, end_date=spec.end_date, public_only=public_only)

    trials: dict[str, Any] | None = None
    if trial_ledger is not None:
        if record_trial_entry:
            record_trial(
                kind="sim_backtest",
                strategy_id=spec.preset,
                params=dataclasses.asdict(spec),
                data_fingerprint=_data_fingerprint(panel),
                path=trial_ledger,
            )
        trials = summarize_trials(kind="sim_backtest", path=trial_ledger)

    sim = _simulate_core(panel, spec, cost_mult=1.0)
    perf = _compute_perf_metrics(sim["dates"], sim["eq_curve"], sim["bm_curve"])
    trades = sim["trades"]
    win_trades = [t for t in trades if t["ret_pct"] > 0]
    loss_trades = [t for t in trades if t["ret_pct"] <= 0]
    avg_win = round(sum(t["ret_pct"] for t in win_trades) / len(win_trades), 2) if win_trades else 0.0
    avg_loss = round(sum(t["ret_pct"] for t in loss_trades) / len(loss_trades), 2) if loss_trades else 0.0

    stress_2x_cagr = None
    if include_stress_gates:
        sim_2x = _simulate_core(panel, spec, cost_mult=2.0)
        p2 = _compute_perf_metrics(sim_2x["dates"], sim_2x["eq_curve"], sim_2x["bm_curve"])
        stress_2x_cagr = p2.get("cagr_pct")

    gates = {
        "beats_benchmark": bool(perf.get("cagr_pct", 0.0) > perf.get("bm_cagr_pct", 0.0)),
        "survives_2x_cost": bool(stress_2x_cagr is not None and stress_2x_cagr > 0.0),
        "stress_2x_cagr_pct": stress_2x_cagr,
        "temporal_holdout_pass": bool((perf.get("holdout_check") or {}).get("passed")),
    }
    delay_scan: dict[str, Any] | None = None
    walk_fwd: dict[str, Any] | None = None
    if include_robustness_scan:
        delay_scan = run_exec_delay_scan(panel, spec)
        walk_fwd = run_walk_forward_sim(
            panel, spec, n_trials=int((trials or {}).get("n_trials_for_correction") or 1),
        )
        if trials is None and walk_fwd.get("multiple_testing") is not None:
            walk_fwd["n_trials_note"] = "未接試驗帳本，滾動驗證的 Bonferroni 以 1 次計（偏樂觀，顯著性燈號另標不適用）。"
    report_card = build_report_card(
        spec=spec,
        perf=perf,
        stress_2x_cagr=stress_2x_cagr,
        delay_scan=delay_scan,
        walk_forward=walk_fwd,
        trials=trials,
    )
    preset_info = PRESET_TEMPLATES.get(spec.preset, {})
    return {
        "title": preset_info.get("title") or f"策略回測：{spec.preset}",
        "spec": dataclasses.asdict(spec),
        "benchmark_name": sim["bm_name"],
        "metrics": perf,
        "three_gates": gates,
        "report_card": report_card,
        "exec_delay_scan": delay_scan,
        "walk_forward": walk_fwd,
        "trade_summary": {
            "closed_trades": len(trades),
            "win_rate_pct": round(len(win_trades) / len(trades) * 100.0, 1) if trades else 0.0,
            "avg_win_pct": avg_win,
            "avg_loss_pct": avg_loss,
            "avg_one_way_turnover_pct": sim["avg_one_way_turnover_pct"],
            "total_one_way_turnover_pct": sim["total_one_way_turnover_pct"],
            "annualized_one_way_turnover_pct": sim["annualized_one_way_turnover_pct"],
            "rebalance_count": sim["rebalance_count"],
            "limit_blocked_buys": sim["limit_blocked_buys"],
            "limit_delayed_sells": sim["limit_delayed_sells"],
            "cash_weight_pct": sim["cash_weight_pct"],
        },
        "current_holdings": sim["current_holdings"],
        "recent_trades": list(reversed(trades[-500:])),
        "data_quality": dict(panel.data_quality),
        "disclaimer": "※ 客觀歷史回測模擬（含台股費稅與除權息還原），過去績效不代表未來表現，不構成任何買賣建議。",
    }


def verify_no_lookahead(
    store: Store | None = None,
    spec_in: dict[str, Any] | SimSpec | None = None,
    *,
    cutoff_date: str | None = None,
    panel: MarketPanel | None = None,
    public_only: bool = False,
) -> dict[str, Any]:
    """自動化防前視偏誤截斷自檢（對標 FinLab `verify_strategy()`）：
    從底層 SQLite 以 `end_date=cutoff_date` 全新重建截斷寬表（絕非只切片既有寬表），
    核驗完整回測與截斷重建回測在 `<= cutoff_date` 每一天淨值差異嚴格為 0。
    """
    store = store or Store(readonly=True)
    spec = resolve_spec(spec_in)
    panel = panel or load_market_panel(store, start_date=spec.start_date, end_date=spec.end_date, public_only=public_only)
    full_sim = _simulate_core(panel, spec, cost_mult=1.0)
    dates = full_sim["dates"]
    if len(dates) < 20:
        return {
            "passed": None,
            "status": "inconclusive",
            "checked_days": len(dates),
            "max_abs_diff": None,
            "reason": "回測交易日不足 20 天，無法做截斷比對（不代表通過）",
        }

    cut_d = cutoff_date or dates[int(len(dates) * 0.65)]
    trunc_panel = load_market_panel(
        store,
        start_date=spec.start_date,
        end_date=cut_d,
        use_cache=False,
        public_only=public_only,
    )
    trunc_spec = dataclasses.replace(spec, end_date=cut_d)
    trunc_sim = _simulate_core(trunc_panel, trunc_spec, cost_mult=1.0)

    k = len(trunc_sim["dates"])
    if list(full_sim["dates"][:k]) != list(trunc_sim["dates"]):
        return {
            "passed": False,
            "status": "fail",
            "cutoff_date": cut_d,
            "checked_days": k,
            "max_abs_diff": 999.0,
            "reason": "截斷前後交易日曆序列不一致",
        }
    max_diff = float(np.max(np.abs(full_sim["eq_curve"][:k] - trunc_sim["eq_curve"])))
    return {
        "passed": bool(max_diff < 1e-11),
        "status": "pass" if max_diff < 1e-11 else "fail",
        "cutoff_date": cut_d,
        "checked_days": k,
        "max_abs_diff": max_diff,
    }


def run_stock_event_study(
    store: Store | None = None,
    code: str = "2330",
    *,
    panel: MarketPanel | None = None,
    horizons: tuple[int, ...] = (5, 20, 60, 120),
    public_only: bool = False,
) -> dict[str, Any]:
    """單一個股 13 年歷史訊號事件前瞻勝率研究（Event Study）與動能×獲利四宮格矩陣。"""
    store = store or Store(readonly=True)
    code = str(code).strip()
    if panel is None:
        # 單股通道 load_from 為 2011-01-01（start_date 2013-10-01 往前推 2 年），超集合須 <= 2011-01-01 確保快取前後結果 100% 恆等
        sup = _find_cached_superset_panel(store, "2011-01-01", "2099-12-31", public_only)
        if sup is not None and code in sup.code_to_idx:
            panel = sup
        else:
            panel = load_market_panel(store, start_date="2013-10-01", use_cache=False, public_only=public_only, only_codes=(code,))
    ci = panel.code_to_idx.get(code)
    if ci is None:
        return {"ready": False, "code": code, "reason": "market_quotes 查無此代號"}

    tri_s = panel.tri[:, ci]
    bm_s = panel.bm_0050_tri
    T = len(panel.dates)
    valid_days = int(np.sum(np.isfinite(tri_s)))
    if valid_days < 60:
        return {"ready": False, "code": code, "valid_days": valid_days, "reason": "有效歷史交易日不足 60 日"}

    # 以每月 10 日起首個交易日收盤確認訊號，統一於次一交易日（t + 1）收盤進場杜絕盤後公告前視
    obs_days = sorted(_build_rebalance_schedule(panel.dates, 0, T - 1, "monthly"))
    event_defs = [
        ("rev_yoy_20", "月營收年增率 >= 20%", lambda t: np.isfinite(panel.rev_yoy[t, ci]) and panel.rev_yoy[t, ci] >= 20.0),
        ("rev_rec_12m", "月營收創近 12 個月新高", lambda t: bool(panel.rev_rec12[t, ci])),
        ("margins_up", "單季毛利率與營益率同步年增", lambda t: bool(panel.gm_up[t, ci] and panel.opm_up[t, ci])),
        ("above_ma240_rev_accel", "站上 240 日年線且 3M 營收 > 12M", lambda t: bool(panel.above_ma240[t, ci] and panel.rev_accel[t, ci])),
    ]

    studies: list[dict[str, Any]] = []
    for eid, label, pred in event_defs:
        trig_t = [t for t in obs_days if np.isfinite(tri_s[t]) and tri_s[t] > 0 and pred(t)]
        hz_stats: dict[str, Any] = {}
        for h in horizons:
            rets: list[float] = []
            ex_rets: list[float] = []
            for t in trig_t:
                t_ent = t + 1
                if t_ent + h < T and np.isfinite(tri_s[t_ent]) and tri_s[t_ent] > 0 and np.isfinite(tri_s[t_ent + h]) and tri_s[t_ent + h] > 0:
                    r = (tri_s[t_ent + h] / tri_s[t_ent] - 1.0) * 100.0
                    b = (bm_s[t_ent + h] / bm_s[t_ent] - 1.0) * 100.0 if bm_s[t_ent] > 0 else 0.0
                    rets.append(r)
                    ex_rets.append(r - b)
            if rets:
                hz_stats[f"{h}d"] = {
                    "samples": len(rets),
                    "win_rate_pct": round(sum(1 for x in rets if x > 0) / len(rets) * 100.0, 1),
                    "avg_ret_pct": round(float(np.mean(rets)), 2),
                    "median_ret_pct": round(float(np.median(rets)), 2),
                    "avg_excess_0050_pct": round(float(np.mean(ex_rets)), 2),
                }
            else:
                hz_stats[f"{h}d"] = None
        last_active = bool(obs_days and np.isfinite(tri_s[obs_days[-1]]) and pred(obs_days[-1]))
        studies.append({
            "id": eid,
            "label": label,
            "currently_triggered": last_active,
            "total_triggers": len(trig_t),
            "horizons": hz_stats,
        })

    # 動能（月營收 YoY >= 15% vs < 15%）× 獲利趨勢（營益率年增 vs 年減）60 日前瞻四宮格（同樣採 t + 1 收盤進場）
    regimes_grid: list[dict[str, Any]] = []
    quad_specs = [
        ("高營收動能 + 營益率擴張", lambda t: panel.rev_yoy[t, ci] >= 15.0 and panel.opm_up[t, ci]),
        ("高營收動能 + 營益率收斂", lambda t: panel.rev_yoy[t, ci] >= 15.0 and not panel.opm_up[t, ci]),
        ("溫和／衰退營收 + 營益率擴張", lambda t: panel.rev_yoy[t, ci] < 15.0 and panel.opm_up[t, ci]),
        ("溫和／衰退營收 + 營益率收斂", lambda t: panel.rev_yoy[t, ci] < 15.0 and not panel.opm_up[t, ci]),
    ]
    for q_lbl, q_fn in quad_specs:
        r60: list[float] = []
        for t in obs_days:
            t_ent = t + 1
            if (
                t_ent + 60 < T
                and np.isfinite(tri_s[t_ent])
                and tri_s[t_ent] > 0
                and np.isfinite(tri_s[t_ent + 60])
                and np.isfinite(panel.rev_yoy[t, ci])
                and np.isfinite(panel.opm_q[t, ci])
            ):
                if q_fn(t):
                    r60.append((tri_s[t_ent + 60] / tri_s[t_ent] - 1.0) * 100.0)
        regimes_grid.append({
            "quadrant": q_lbl,
            "samples": len(r60),
            "win_rate_60d_pct": round(sum(1 for x in r60 if x > 0) / len(r60) * 100.0, 1) if r60 else None,
            "avg_ret_60d_pct": round(float(np.mean(r60)), 2) if r60 else None,
        })

    valid_idx = np.flatnonzero(np.isfinite(tri_s))
    return {
        "ready": True,
        "code": code,
        "name": panel.names.get(code, ""),
        "from_date": panel.dates[int(valid_idx[0])],
        "to_date": panel.dates[int(valid_idx[-1])],
        "valid_trading_days": valid_days,
        "events": studies,
        "quadrant_60d": regimes_grid,
        "note": "以每月營收截止日後首個交易日收盤確認訊號、次一交易日收盤進場計算含息還原總報酬（60／120 日持有視窗具跨月重疊），不構成操作建議。",
    }


def render_backtest_html(res: dict[str, Any]) -> str:
    """產出免伺服器單檔離線互動回測報表（含淨值對比、水下回撤、月熱力圖、三關檢驗與 500 筆交易明細）。"""
    esc = html_lib.escape
    m = res.get("metrics") or {}
    ts = res.get("trade_summary") or {}
    gates = res.get("three_gates") or {}
    rc = res.get("report_card") or {}
    rc_lights = rc.get("lights") or {}
    rc_cls = {"pass": "ok", "fail": "warn", "not_applicable": "na"}
    rc_rows = "".join(
        f'<div class="light"><span class="badge {rc_cls.get(str(lt.get("status")), "na")}">{esc(nm)}：{esc(str(lt.get("label") or ""))}</span>'
        f'<div class="lsum">{esc(str(lt.get("summary") or ""))}</div></div>'
        for key, nm in (("honest_cost", "誠實成本"), ("significance", "統計顯著"), ("robustness", "參數與時點穩健"))
        if (lt := rc_lights.get(key))
    )
    rc_html = (
        f'<div class="sec"><h2>報告卡三燈｜{esc(str(rc.get("overall_label") or ""))}</h2>{rc_rows}</div>'
        if rc_rows else ""
    )
    cs = m.get("chart_series") or {"dates": [], "strategy_eq": [], "benchmark_eq": [], "strategy_dd": [], "benchmark_dd": []}
    hm = m.get("monthly_heatmap") or {}
    bm_lbl = str(res.get("benchmark_name") or "含息 0050")

    years_sorted = sorted(hm.keys(), reverse=True)
    months_cols = [f"{i:02d}" for i in range(1, 13)] + ["YTD"]
    hm_rows_html = []
    for yr in years_sorted:
        cells = [f"<td class='num'><b>{esc(yr)}</b></td>"]
        for mc in months_cols:
            val = hm[yr].get(mc)
            if val is None:
                cells.append("<td class='num mut'>–</td>")
            else:
                cls = "pos" if val > 0 else ("neg" if val < 0 else "")
                cells.append(f"<td class='num {cls}'>{val:+.1f}%</td>")
        hm_rows_html.append("<tr>" + "".join(cells) + "</tr>")

    tr_rows_html = []
    for tr in (res.get("recent_trades") or [])[:200]:
        rv = tr.get("ret_pct") or 0.0
        cls = "pos" if rv > 0 else "neg"
        tr_rows_html.append(
            f"<tr><td>{esc(str(tr.get('code')))} {esc(str(tr.get('name')))}</td>"
            f"<td class='num'>{esc(str(tr.get('entry_date')))}</td><td class='num'>{esc(str(tr.get('exit_date')))}</td>"
            f"<td class='num {cls}'>{rv:+.2f}%</td><td class='num'>{tr.get('mae_pct', 0):+.1f}% / {tr.get('mfe_pct', 0):+.1f}%</td>"
            f"<td>{esc(str(tr.get('reason')))}</td></tr>"
        )

    payload_json = json.dumps(cs, ensure_ascii=False).replace("<", "\\u003c").replace("</", "<\\/")
    mm_json = json.dumps(
        {"strategy": m.get("monthly_matrix"), "benchmark": m.get("bm_monthly_matrix"), "bm_label": bm_lbl},
        ensure_ascii=False,
    ).replace("<", "\\u003c")
    return inject_os_ui(f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(str(res.get("title") or "UAnalyze 量化回測報告"))}</title>
<style>
:root {{ --bg:#0c1017; --surface:#141a24; --line:#242e3e; --text:#e6edf5; --muted:#8c9bb0; --accent:#4da3ff; --up:#ef5350; --down:#26a69a; --good:#5ce0a8; --warn:#ffca63; }}
* {{ box-sizing:border-box; }}
html, body {{ margin:0; padding:0; min-height:100dvh; background:var(--bg); color:var(--text); font-family:system-ui,-apple-system,"Segoe UI","Microsoft JhengHei",sans-serif; overscroll-behavior:contain; touch-action:pan-y; -webkit-overflow-scrolling:touch; }}
.wrap {{ max-width:1180px; margin:0 auto; padding:20px 16px 48px; }}
h1 {{ font-size:22px; margin:0 0 6px; }}
.sub {{ color:var(--muted); font-size:13px; margin:0 0 16px; }}
.kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(145px,1fr)); gap:10px; margin-bottom:16px; }}
.kpi {{ background:var(--surface); border:1px solid var(--line); border-radius:10px; padding:12px; }}
.kpi .k {{ font-size:12px; color:var(--muted); }}
.kpi .v {{ font-size:20px; font-weight:700; margin-top:4px; font-variant-numeric:tabular-nums; }}
.kpi .d {{ font-size:12px; color:var(--muted); margin-top:3px; }}
.sec {{ background:var(--surface); border:1px solid var(--line); border-radius:10px; padding:14px; margin-bottom:16px; }}
.sec h2 {{ font-size:16px; margin:0 0 10px; }}
.table-scroll {{ overflow-x:auto; -webkit-overflow-scrolling:touch; }}
table {{ width:100%; border-collapse:collapse; font-size:13px; font-variant-numeric:tabular-nums; }}
th, td {{ padding:7px 8px; border-bottom:1px solid var(--line); text-align:left; white-space:nowrap; }}
.num {{ text-align:right; }}
.pos {{ color:var(--up); }} .neg {{ color:var(--down); }} .mut {{ color:var(--muted); }}
.badge {{ display:inline-block; padding:3px 8px; border-radius:6px; font-size:12px; margin-right:6px; border:1px solid var(--line); }}
.ok {{ color:var(--good); border-color:color-mix(in srgb,var(--good) 45%,transparent); }} .warn {{ color:var(--warn); border-color:color-mix(in srgb,var(--warn) 45%,transparent); }} .na {{ color:var(--muted); }}
.topbar {{ display:flex; justify-content:space-between; align-items:flex-start; gap:10px; flex-wrap:wrap; }}
.light {{ margin-bottom:10px; }}
.lsum {{ font-size:13px; color:var(--muted); margin-top:4px; line-height:1.55; overflow-wrap:anywhere; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar"><h1>{esc(str(res.get("title") or "UAnalyze 量化回測報告"))}</h1><span data-ua-os-slot></span></div>
  <p class="sub">區間 {esc(str(m.get("from_date")))} ～ {esc(str(m.get("to_date")))}（{m.get("trading_days", 0)} 交易日）｜基準：{esc(bm_lbl)}｜已計入台股手續費、證交稅與滑價</p>
  <div style="margin-bottom:14px">
    <span class="badge {'ok' if gates.get('beats_benchmark') else 'warn'}">對基準超額：{'通過' if gates.get('beats_benchmark') else '未贏基準'}（{m.get('excess_cagr_pp', 0):+.2f} pp/年）</span>
    <span class="badge {'ok' if gates.get('survives_2x_cost') else 'warn'}">2 倍成本壓力：年化 {gates.get('stress_2x_cagr_pct') if gates.get('stress_2x_cagr_pct') is not None else '–'}%</span>
    <span class="badge {'ok' if gates.get('temporal_holdout_pass') else 'warn'}">前後樣本切分：{'通過' if gates.get('temporal_holdout_pass') else '待觀察'}</span>
  </div>
  {rc_html}
  <div class="kpis">
    <div class="kpi"><div class="k">策略年化報酬（CAGR）</div><div class="v">{m.get('cagr_pct', 0):+.2f}%</div><div class="d">{esc(bm_lbl)} {m.get('bm_cagr_pct', 0):+.2f}%</div></div>
    <div class="kpi"><div class="k">累積總報酬</div><div class="v">{m.get('total_return_pct', 0):+.1f}%</div><div class="d">{esc(bm_lbl)} {m.get('bm_total_return_pct', 0):+.1f}%</div></div>
    <div class="kpi"><div class="k">夏普 / 索提諾</div><div class="v">{m.get('sharpe', 0):.2f} / {m.get('sortino', 0):.2f}</div><div class="d">年化波動 {m.get('ann_vol_pct', 0):.1f}%</div></div>
    <div class="kpi"><div class="k">最大水下回撤（MDD）</div><div class="v">{m.get('max_drawdown_pct', 0):.2f}%</div><div class="d">{esc(bm_lbl)} {m.get('bm_max_drawdown_pct', 0):.2f}%</div></div>
    <div class="kpi"><div class="k">交易勝率 / 總筆數</div><div class="v">{ts.get('win_rate_pct', 0):.1f}%</div><div class="d">共 {ts.get('closed_trades', 0)} 筆已平倉</div></div>
    <div class="kpi"><div class="k">單邊換手 / 現金水位</div><div class="v">{ts.get('avg_one_way_turnover_pct', 0):.1f}%</div><div class="d">期末現金 {ts.get('cash_weight_pct', 0):.1f}%</div></div>
  </div>
  <div class="sec"><h2>淨值曲線（起點 100）與水下回撤對照</h2><div id="chartSvg"></div></div>
  <div class="sec" id="uaHmSec"><h2>月度與年度報酬熱力表（%）</h2><div class="table-scroll"><table><thead><tr><th>年度</th>{''.join(f'<th class="num">{c}</th>' for c in months_cols)}</tr></thead><tbody>{''.join(hm_rows_html)}</tbody></table></div></div>
  <div class="sec"><h2>最近已平倉交易明細（附 MAE / MFE）</h2><div class="table-scroll"><table><thead><tr><th>標的</th><th class="num">進場日</th><th class="num">出場日</th><th class="num">含息淨報酬</th><th class="num">MAE / MFE</th><th>出場原因</th></tr></thead><tbody>{''.join(tr_rows_html) or '<tr><td colspan="6" class="mut">無已平倉交易</td></tr>'}</tbody></table></div></div>
  <p class="sub">{esc(str(res.get("disclaimer") or ""))}</p>
</div>
<script>
const CS = {payload_json};
const MM = {mm_json};
(function heat() {{
  const sec = document.getElementById('uaHmSec');
  if (!sec || !window.UAOS || !window.UAOS.renderHeatmap || !MM.strategy || !MM.strategy.ready) return;
  sec.innerHTML = window.UAOS.renderHeatmap(MM.strategy, {{ title: '策略月／年扣費淨報酬', sub: '逐日淨值換算（已扣手續費、證交稅與滑價）' }})
    + (MM.benchmark && MM.benchmark.ready
      ? '<details style="margin-top:10px"><summary>對照：' + String(MM.bm_label).replace(/[&<>]/g, '') + ' 同期月／年報酬</summary>'
        + window.UAOS.renderHeatmap(MM.benchmark, {{ title: String(MM.bm_label).replace(/[&<>]/g, '') + ' 同期月／年報酬' }}) + '</details>'
      : '');
}})();
function cssv(n, fb) {{ return window.UAOS && window.UAOS.color ? window.UAOS.color(n, fb) : fb; }}
window.addEventListener('ua-os-change', () => draw());
function draw() {{
  const el = document.getElementById('chartSvg');
  const ds = CS.dates || [], eq = CS.strategy_eq || [], bm = CS.benchmark_eq || [], dd = CS.strategy_dd || [];
  if (ds.length < 2) {{ el.textContent = '資料點不足'; return; }}
  const W = 920, H = 310, L = 52, R = 16, T1 = 18, H1 = 165, T2 = 212, H2 = 72, PW = W - L - R;
  const all = eq.concat(bm);
  let mn = Math.min(...all), mx = Math.max(...all);
  if (mx - mn < 1) {{ mn -= 1; mx += 1; }}
  const px = i => L + (i / (ds.length - 1)) * PW;
  const py1 = v => T1 + (1 - (v - mn) / (mx - mn)) * H1;
  const minDd = Math.min(-5, ...dd, ...(CS.benchmark_dd || []));
  const py2 = v => T2 + (v / minDd) * H2;
  const path = (arr, fn) => arr.map((v, i) => (i ? 'L' : 'M') + px(i).toFixed(1) + ',' + fn(v).toFixed(1)).join('');
  const mu = cssv('--muted', '#8c9bb0'), ac = cssv('--accent', '#4da3ff'), dn = cssv('--down', '#26a69a');
  el.innerHTML = '<svg viewBox="0 0 ' + W + ' ' + H + '" style="width:100%;height:auto;display:block">'
    + '<text x="' + L + '" y="12" font-size="11" fill="' + mu + '">實線＝策略淨值｜灰虛線＝基準淨值（起點 100）</text>'
    + '<path d="' + path(bm, py1) + '" fill="none" stroke="' + mu + '" stroke-width="1.5" stroke-dasharray="4 3"/>'
    + '<path d="' + path(eq, py1) + '" fill="none" stroke="' + ac + '" stroke-width="2.2"/>'
    + '<text x="' + L + '" y="' + (T2 - 6) + '" font-size="11" fill="' + mu + '">水下回撤（Drawdown %，最低 ' + minDd.toFixed(1) + '%）</text>'
    + '<path d="' + path(dd, py2) + '" fill="none" stroke="' + dn + '" stroke-width="1.6"/>'
    + '<text x="' + L + '" y="' + (H - 4) + '" font-size="11" fill="' + mu + '">' + ds[0] + '</text>'
    + '<text x="' + (W - R) + '" y="' + (H - 4) + '" text-anchor="end" font-size="11" fill="' + mu + '">' + ds[ds.length - 1] + '</text>'
    + '</svg>';
}}
draw();
</script>
</body>
</html>""")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="UAnalyze 6.0 通用跨頻向量化回測與個股事件研究引擎")
    ap.add_argument("--preset", default="monthly_rev_quality", choices=list(PRESET_TEMPLATES.keys()), help="策略模板")
    ap.add_argument("--start", default="2015-01-01", help="回測起始日 YYYY-MM-DD")
    ap.add_argument("--end", default=None, help="回測結束日 YYYY-MM-DD")
    ap.add_argument("--rebalance", default=None, choices=["monthly", "quarterly", "biweekly", "weekly"])
    ap.add_argument("--max-pos", type=int, default=None, help="持股檔數上限")
    ap.add_argument("--weight", default=None, choices=["equal", "inv_vol", "hrp_cvar"])
    ap.add_argument("--stop-loss", type=float, default=None, help="固定停損百分比")
    ap.add_argument("--trail-act", type=float, default=None, help="移動停利啟動門檻百分比")
    ap.add_argument("--trail-dd", type=float, default=None, help="移動停利回吐出場百分比")
    ap.add_argument("--verify-pit", action="store_true", help="執行自動防前視截斷自檢")
    ap.add_argument("--event-study", metavar="CODE", help="執行單一個股 13 年歷史事件勝率研究")
    ap.add_argument("--custom-spec", metavar="JSON_PATH", help="載入強型別自訂策略 JSON 規格執行開放式全市場回測（含 Spec Echo 與 stat_guard）")
    ap.add_argument("--html-out", metavar="PATH", help="輸出單檔離線互動 HTML 報表路徑")
    ap.add_argument("--pdf-out", metavar="PATH", help="輸出原生 Playwright A4 向量 PDF 報表路徑")
    ap.add_argument("--pdf-mode", default="telegram_2page", choices=["telegram_2page", "committee_full"], help="向量 PDF 版面模式（預設 telegram_2page 2 頁精簡分享版）")
    args = ap.parse_args(argv)

    st = Store(readonly=True)
    if args.event_study:
        ev = run_stock_event_study(st, args.event_study)
        print(json.dumps(ev, ensure_ascii=False, indent=2))
        return 0

    if args.custom_spec:
        from .pdf_export import render_backtest_report_pdf
        from .strategy_spec import run_declarative_spec
        from .trial_ledger import default_ledger_path

        spec_raw = json.loads(Path(args.custom_spec).read_text(encoding="utf-8"))
        res_c = run_declarative_spec(st, spec_raw, trial_ledger=default_ledger_path(), record_trial_entry=True)
        print(res_c["spec_echo"]["markdown"])
        if args.pdf_out:
            pdf_meta = render_backtest_report_pdf(res_c, Path(args.pdf_out), mode=args.pdf_mode)
            res_c["pdf_meta"] = pdf_meta
            print(f"已輸出向量 PDF 報表：{pdf_meta['path']}（{pdf_meta['pages']} 頁，{pdf_meta['bytes']:,} bytes）")
        summary_c = {
            "title": res_c["title"],
            "verdict_summary": res_c["verdict_summary"],
            "trade_stats": res_c["trade_stats"],
            "cluster_bootstrap": {k: v for k, v in res_c["cluster_bootstrap"].items() if k != "top_clusters"},
            "primary_portfolio": {k: v for k, v in res_c["primary_portfolio"].items() if k not in ("chart_series", "yearly", "monthly_matrix", "stat_guard")},
            "stat_guard_dsr": (res_c.get("stat_guard") or {}).get("deflated_sharpe"),
            "pdf_meta": res_c.get("pdf_meta"),
        }
        print(json.dumps(summary_c, ensure_ascii=False, indent=2))
        return 0

    overrides: dict[str, Any] = {"preset": args.preset, "start_date": args.start, "end_date": args.end}
    if args.rebalance:
        overrides["rebalance"] = args.rebalance
    if args.max_pos is not None:
        overrides["max_positions"] = args.max_pos
    if args.weight:
        overrides["weight_scheme"] = args.weight
    if args.stop_loss is not None:
        overrides["stop_loss_pct"] = args.stop_loss
    if args.trail_act is not None:
        overrides["trail_stop_activation_pct"] = args.trail_act
    if args.trail_dd is not None:
        overrides["trail_stop_drawdown_pct"] = args.trail_dd

    panel = load_market_panel(st, start_date=args.start, end_date=args.end)
    if args.verify_pit:
        chk = verify_no_lookahead(st, overrides, panel=panel)
        print(json.dumps(chk, ensure_ascii=False, indent=2))
        if chk.get("status") == "inconclusive":
            return 3
        return 0 if chk["passed"] is True else 1

    from .trial_ledger import default_ledger_path
    res = run_backtest(st, overrides, panel=panel, trial_ledger=default_ledger_path())
    if args.html_out:
        out_p = Path(args.html_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(render_backtest_html(res), encoding="utf-8")
        print(f"已輸出互動回測報表：{out_p}")
    pdf_meta = None
    if args.pdf_out:
        from .pdf_export import render_backtest_report_pdf
        pdf_meta = render_backtest_report_pdf(res, Path(args.pdf_out), mode=args.pdf_mode)
        print(f"已輸出向量 PDF 報表：{pdf_meta['path']}（{pdf_meta['pages']} 頁，{pdf_meta['bytes']:,} bytes）")
    summary_out = {
        "title": res["title"],
        "metrics": {k: v for k, v in res["metrics"].items()
                    if k not in ("chart_series", "monthly_heatmap", "monthly_matrix", "bm_monthly_matrix")},
        "three_gates": res["three_gates"],
        "report_card": {k: v for k, v in res["report_card"].items() if k != "trial_ledger"},
        "trade_summary": res["trade_summary"],
        "top_holdings": res["current_holdings"][:10],
        "pdf_meta": pdf_meta,
    }
    print(json.dumps(summary_out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
