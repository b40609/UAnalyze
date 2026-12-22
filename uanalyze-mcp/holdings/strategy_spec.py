"""UAnalyze 6.1 開放式防誤讀自訂回測原語（Typed Strategy Spec ＋ 無 LLM Spec Echo ＋ stat_guard 自動掛載）。

設計目標（100% 純確定性 NumPy，零碰觸保留期 7 支鎖定檔，僅唯讀 import `stat_guard.py`）：
1. 終結兩大回測事故：
   - 終結「規格誤讀」（如把「收盤觸發次日出場」誤當「隔日強制平倉」、把「融券張數」誤當「千元」）：
     透過強型別 `CustomStrategySpec` / `ConditionSpec` fail-closed 校驗與無 LLM 確定性中文規格確認卡
     `format_spec_echo()`，執行前明確鎖定標的池、單位、價格口徑、進出場時點與過擬合特徵警示。
   - 終結「每次測新想法都重寫千行 scratch 腳本」：
     直接複用本機 21 年全市場 PIT `MarketPanel`（含除權息還原 OHLC/TRI、漲跌停鎖死、月營收、季財報），
     提供向量化寬表算子與三大開放原語：
       * `run_custom_signals()`：事件驅動／路徑相依進出場 ＋ 強制固定槽位組合 vs 含息 0050 ＋ 叢集自助法 ＋ 極端事件剝離
       * `run_custom_weights()`：任意 `(T, N)` 目標權重寬表回測（含台股費稅、漲跌停順延、下市折價保護）
       * `run_custom_event_study()`：全市場任意布林訊號去重前瞻事件研究（T+1 ~ T+60 ＋ 叢集 p 值）
       * `run_declarative_spec()`：免寫 Python 之 JSON 宣告式自訂規則回測（供 CLI `--custom-spec` 與 MCP 直呼）
2. 強制自動掛載 `stat_guard.py` 防自欺統計（DSR、PSR、MinTRL、前後期切分、置中 Bootstrap、多重檢定風險與負期望警示）。

嚴格遵守：零買賣推介禁語、零 LaTeX 數學語法、100% 離線確定性執行。
"""
from __future__ import annotations

import bisect
import dataclasses
import datetime as dt
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Literal

import numpy as np

from .debate import assert_clean_debate
from .monthly_returns import compute_monthly_returns
from .sim_engine import MarketPanel, load_market_panel
from .stat_guard import (
    build_negative_expectancy_alert,
    centered_bootstrap_test,
    deflated_sharpe_ratio,
    min_track_record_length,
    multiple_testing_risk,
    probabilistic_sharpe_ratio,
    sample_moments,
    temporal_holdout_check,
)
from .store import Store
from .trial_ledger import record_trial, summarize_trials

# ── 型別常數與單位防呆字典 ────────────────────────────────────────────────────

VALID_SCOPES = frozenset({"stock", "market"})
VALID_OPERATORS = frozenset({"<", "<=", ">", ">=", "==", "!=", "between", "in", "custom"})
VALID_UNITS = frozenset({
    "lots",          # 張（台股成交量／融券張數／融資張數標準單位）
    "shares",        # 股
    "thousand_twd",  # 千元
    "million_twd",   # 百萬元
    "twd",           # 新台幣元
    "pct",           # 百分比 (%)
    "ratio",         # 倍數 / 比率
    "points",        # 指數點數 / 分數
    "rank_pct",      # 0–100 區間位置 (%)
    "days",          # 交易日數
    "month",         # 月份 (1-12)
    "boolean",       # 布林值
    "count",         # 檔數 / 筆數
})
UNIT_LABELS: dict[str, str] = {
    "lots": "張",
    "shares": "股",
    "thousand_twd": "千元",
    "million_twd": "百萬元",
    "twd": "元",
    "pct": "%",
    "ratio": "倍數",
    "points": "點／分",
    "rank_pct": "0–100 區間位置 (%)",
    "days": "交易日",
    "month": "月份",
    "boolean": "布林條件",
    "count": "檔／筆",
}

VALID_UNIVERSES = frozenset({"all_common", "sii_only", "otc_only", "custom_codes"})
UNIVERSE_LABELS: dict[str, str] = {
    "all_common": "全市場 4 碼普通股（上市＋上櫃，不含 ETF）",
    "sii_only": "僅上市（TWSE）4 碼普通股",
    "otc_only": "僅上櫃（TPEx）4 碼普通股",
    "custom_codes": "自訂指定代號清單",
}

VALID_PRICE_BASES = frozenset({"tri_adjusted", "raw_close"})
VALID_EXEC_TIMINGS = frozenset({"next_open", "next_close", "same_close"})
VALID_EXIT_MODES = frozenset({
    "rule_triggered_next_open",
    "rule_triggered_next_close",
    "fixed_holding_days",
    "rebalance_weights",
    "intraday_stop_plus_close_rule",
})
EXIT_MODE_LABELS: dict[str, str] = {
    "rule_triggered_next_open": "收盤觸發出場條件或停損後，於次一交易日開盤平倉（非隔日強制平倉）",
    "rule_triggered_next_close": "收盤觸發出場條件或停損後，於次一交易日收盤平倉（非隔日強制平倉）",
    "fixed_holding_days": "進場後固定持有指定交易日數到期平倉",
    "rebalance_weights": "依目標權重寬表排程於次一交易日調倉",
    "intraday_stop_plus_close_rule": "盤中觸及停損價即時出場，其餘出場條件於收盤確認後次日開盤平倉",
}
VALID_SLOT_RANK = frozenset({"turnover_20d", "score_desc", "code_asc"})

_SHARE_LOT_METRIC_KWS = ("short_shares", "short_chg", "margin_shares", "vol_lots", "融券餘額", "融券張", "融資張")
_MONEY_UNITS = frozenset({"thousand_twd", "million_twd", "twd"})
_MONEY_METRIC_KWS = ("turnover", "margin_amt", "成交金額", "成交值", "融資金額")
_COUNT_SHARE_UNITS = frozenset({"lots", "shares"})


def _has_float32_split_signature(val: Any) -> bool:
    """偵測疑似決策樹／XGBoost 吐出之 float32 切分小數精度（例如 0.9500000476837158）。"""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    fv = float(val)
    if not math.isfinite(fv) or fv == int(fv):
        return False
    s = f"{fv:.12f}".rstrip("0")
    frac = s.split(".", 1)[1] if "." in s else ""
    return len(frac) >= 5


@dataclasses.dataclass(frozen=True)
class ConditionSpec:
    """單一策略條件之強型別規格（強制顯式宣告單位與作用域，杜絕張／千元／百分比混淆）。"""

    name: str
    scope: Literal["stock", "market"]
    metric: str
    operator: Literal["<", "<=", ">", ">=", "==", "!=", "between", "in", "custom"]
    threshold: Any
    unit: str
    lookback_days: int | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if not str(self.name or "").strip():
            raise ValueError("ConditionSpec.name 不可為空")
        if self.scope not in VALID_SCOPES:
            raise ValueError(f"ConditionSpec.scope 不合法：{self.scope}（允許：{sorted(VALID_SCOPES)}）")
        if not str(self.metric or "").strip():
            raise ValueError("ConditionSpec.metric 不可為空")
        if self.operator not in VALID_OPERATORS:
            raise ValueError(f"ConditionSpec.operator 不合法：{self.operator}（允許：{sorted(VALID_OPERATORS)}）")
        if self.unit not in VALID_UNITS:
            raise ValueError(f"ConditionSpec.unit 不合法：{self.unit}（允許：{sorted(VALID_UNITS)}）")
        if self.lookback_days is not None and int(self.lookback_days) < 1:
            raise ValueError(f"ConditionSpec.lookback_days 須 >= 1，實得 {self.lookback_days}")

        # 單位防呆（Fail-Closed）：徹底堵死「融券張數誤填千元」「成交金額誤填張數」等致命規格錯誤
        m_low = f"{self.metric} {self.name}".lower()
        if any(kw in m_low for kw in _SHARE_LOT_METRIC_KWS) and self.unit in _MONEY_UNITS:
            raise ValueError(
                f"單位語意衝突：條件「{self.name}」（metric={self.metric}）屬張數／股數指標，"
                f"禁止宣告為金額單位 '{self.unit}'（{UNIT_LABELS[self.unit]}）；台股融券餘額請改用 'lots'（張）。"
            )
        if any(kw in m_low for kw in _MONEY_METRIC_KWS) and self.unit in _COUNT_SHARE_UNITS:
            raise ValueError(
                f"單位語意衝突：條件「{self.name}」（metric={self.metric}）屬金額指標，"
                f"禁止宣告為張／股單位 '{self.unit}'；請改用 'million_twd'、'thousand_twd' 或 'twd'。"
            )
        if self.operator == "between" and (not isinstance(self.threshold, (list, tuple)) or len(self.threshold) != 2):
            raise ValueError("operator='between' 時 threshold 必須為長度 2 之 [lo, hi]")


@dataclasses.dataclass(frozen=True)
class CustomStrategySpec:
    """開放式回測強型別規格契約（fail-closed 驗證，執行前必產出確定性 Spec Echo）。"""

    name: str
    universe: Literal["all_common", "sii_only", "otc_only", "custom_codes"] = "all_common"
    custom_codes: tuple[str, ...] = ()
    start_date: str = "2010-04-01"
    end_date: str | None = None
    price_basis: Literal["tri_adjusted", "raw_close"] = "tri_adjusted"
    exec_timing: Literal["next_open", "next_close", "same_close"] = "next_open"
    allow_idealized_same_close: bool = False
    exit_mode: Literal[
        "rule_triggered_next_open",
        "rule_triggered_next_close",
        "fixed_holding_days",
        "rebalance_weights",
        "intraday_stop_plus_close_rule",
    ] = "rule_triggered_next_open"
    holding_days: int | None = None
    exit_rule_description: str = ""
    conditions: tuple[ConditionSpec, ...] = ()
    exit_conditions: tuple[ConditionSpec, ...] = ()
    stop_loss_pct: float | None = None
    take_profit_pct: float | None = None
    max_hold_days: int | None = None
    fee_discount: float = 0.60
    tax_rate: float = 0.003
    slippage_bps: float = 10.0
    delisted_haircut: float = 0.50
    roundtrip_cost_override_pct: float | None = None
    respect_limit_locks: bool = True
    allow_overlap: bool = False
    min_avg_turnover_m: float = 0.0
    max_slots: int = 10
    compare_slots: tuple[int, ...] = (10, 20)
    slot_rank_by: Literal["turnover_20d", "score_desc", "code_asc"] = "turnover_20d"
    cluster_gap_days: int = 20
    strip_top_k_clusters: int = 3
    n_trials_assumed: int = 1
    sharpe_std_across_trials: float = 0.08
    notes: str = ""

    def __post_init__(self) -> None:
        if not str(self.name or "").strip():
            raise ValueError("CustomStrategySpec.name 不可為空")
        if self.universe not in VALID_UNIVERSES:
            raise ValueError(f"universe 不合法：{self.universe}")
        if self.universe == "custom_codes" and not self.custom_codes:
            raise ValueError("universe='custom_codes' 時必須提供非空的 custom_codes")
        if self.price_basis not in VALID_PRICE_BASES:
            raise ValueError(f"price_basis 不合法：{self.price_basis}")
        if self.exec_timing not in VALID_EXEC_TIMINGS:
            raise ValueError(f"exec_timing 不合法：{self.exec_timing}")
        if self.exec_timing == "same_close" and not self.allow_idealized_same_close:
            raise ValueError(
                "禁止未顯式授權之同日收盤進場（exec_timing='same_close' 存在盤中偷看前視偏差）；"
                "若僅作理想化對照組，請顯式傳入 allow_idealized_same_close=True。"
            )
        if self.exit_mode not in VALID_EXIT_MODES:
            raise ValueError(f"exit_mode 不合法：{self.exit_mode}")
        if self.exit_mode == "fixed_holding_days":
            if self.holding_days is None or int(self.holding_days) < 1:
                raise ValueError("exit_mode='fixed_holding_days' 時必須提供 holding_days >= 1")
        elif self.holding_days is not None:
            raise ValueError(
                f"exit_mode='{self.exit_mode}' 不應同時設定 holding_days={self.holding_days}；"
                "若要設定最長卡倉上限請改填 max_hold_days，避免與固定持有天數語意混淆。"
            )
        if self.max_hold_days is not None and int(self.max_hold_days) < 1:
            raise ValueError("max_hold_days 須 >= 1")
        if self.stop_loss_pct is not None:
            sl = abs(float(self.stop_loss_pct))
            if not math.isfinite(sl) or sl <= 0.0 or sl >= 99.0:
                raise ValueError(f"stop_loss_pct 須介於 (0, 99) 之間，實得 {self.stop_loss_pct}")
            object.__setattr__(self, "stop_loss_pct", sl)
        if self.take_profit_pct is not None:
            tp = abs(float(self.take_profit_pct))
            if not math.isfinite(tp) or tp <= 0.0:
                raise ValueError(f"take_profit_pct 須 > 0，實得 {self.take_profit_pct}")
            object.__setattr__(self, "take_profit_pct", tp)
        for _cname, _cval in (
            ("fee_discount", self.fee_discount),
            ("tax_rate", self.tax_rate),
            ("slippage_bps", self.slippage_bps),
        ):
            _fv = float(_cval)
            if not math.isfinite(_fv) or _fv < 0.0:
                raise ValueError(f"{_cname} 須為有限非負數，實得 {_cval}")
        if self.roundtrip_cost_override_pct is not None:
            _rov = float(self.roundtrip_cost_override_pct)
            if not math.isfinite(_rov) or _rov < 0.0:
                raise ValueError(f"roundtrip_cost_override_pct 須為有限非負數，實得 {self.roundtrip_cost_override_pct}")
        _dh = float(self.delisted_haircut)
        if not math.isfinite(_dh) or _dh < 0.0 or _dh > 0.95:
            raise ValueError(f"delisted_haircut 須為有限數且介於 [0, 0.95]，實得 {self.delisted_haircut}")
        if int(self.max_slots) < 1 or int(self.max_slots) > 200:
            raise ValueError(f"max_slots 須介於 1～200，實得 {self.max_slots}")
        if self.slot_rank_by not in VALID_SLOT_RANK:
            raise ValueError(f"slot_rank_by 不合法：{self.slot_rank_by}")
        if int(self.n_trials_assumed) < 1:
            raise ValueError("n_trials_assumed 須 >= 1")
        # 檢驗日期格式 YYYY-MM-DD
        dt.date.fromisoformat(self.start_date)
        if self.end_date is not None:
            dt.date.fromisoformat(self.end_date)
        # 確保 compare_slots 包含 max_slots 且皆合法
        slots_clean = tuple(sorted({int(self.max_slots)} | {int(s) for s in self.compare_slots if 1 <= int(s) <= 200}))
        object.__setattr__(self, "compare_slots", slots_clean)

    def buy_cost_rate(self, *, cost_mult: float = 1.0) -> float:
        if self.roundtrip_cost_override_pct is not None:
            # 依台股現股買/賣約 18.15% / 81.85% 比例拆回單邊買進成本
            return (float(self.roundtrip_cost_override_pct) / 100.0) * 0.181529 * cost_mult
        return (0.001425 * float(self.fee_discount) + float(self.slippage_bps) / 10000.0) * cost_mult

    def sell_cost_rate(self, *, cost_mult: float = 1.0) -> float:
        if self.roundtrip_cost_override_pct is not None:
            return (float(self.roundtrip_cost_override_pct) / 100.0) * 0.818471 * cost_mult
        return (0.001425 * float(self.fee_discount) + float(self.tax_rate) + float(self.slippage_bps) / 10000.0) * cost_mult

    def roundtrip_cost_rate(self, *, cost_mult: float = 1.0) -> float:
        if self.roundtrip_cost_override_pct is not None:
            return (float(self.roundtrip_cost_override_pct) / 100.0) * cost_mult
        return self.buy_cost_rate(cost_mult=cost_mult) + self.sell_cost_rate(cost_mult=cost_mult)


def spec_from_dict(raw: dict[str, Any]) -> CustomStrategySpec:
    """從 JSON/dict 嚴格建構 CustomStrategySpec（缺少關鍵欄位或型別不合直接 fail-closed）。"""
    if not isinstance(raw, dict):
        raise TypeError("custom_spec 必須為 dict 物件")
    d = dict(raw)
    conds_in = d.pop("conditions", ()) or ()
    exit_conds_in = d.pop("exit_conditions", ()) or ()
    conds = tuple(c if isinstance(c, ConditionSpec) else ConditionSpec(**c) for c in conds_in)
    exit_conds = tuple(c if isinstance(c, ConditionSpec) else ConditionSpec(**c) for c in exit_conds_in)
    if "custom_codes" in d and d["custom_codes"] is not None:
        d["custom_codes"] = tuple(str(x).strip() for x in d["custom_codes"] if str(x).strip())
    if "compare_slots" in d and d["compare_slots"] is not None:
        d["compare_slots"] = tuple(int(x) for x in d["compare_slots"])
    valid = {f.name for f in dataclasses.fields(CustomStrategySpec)}
    extra = sorted(set(d.keys()) - valid)
    if extra:
        raise ValueError(f"custom_spec 包含未定義欄位：{', '.join(extra)}")
    return CustomStrategySpec(conditions=conds, exit_conditions=exit_conds, **d)


def detect_spec_warnings(spec: CustomStrategySpec) -> list[dict[str, str]]:
    """純確定性規格風險與過擬合特徵偵測（無 LLM）。"""
    warns: list[dict[str, str]] = []
    f32_hits = [c.name for c in (*spec.conditions, *spec.exit_conditions) if _has_float32_split_signature(c.threshold)]
    if f32_hits:
        warns.append({
            "code": "FLOAT32_TREE_SPLIT",
            "level": "warn",
            "message": (
                f"條件（{', '.join(f32_hits)}）門檻具 >= 5 位小數精度，呈現典型決策樹 float32 切分特徵；"
                "資料探勘過擬合風險偏高，建議以 n_trials_assumed >= 100 檢視 DSR。"
            ),
        })
    if spec.universe == "custom_codes":
        warns.append({
            "code": "SURVIVORSHIP_CUSTOM_CODES",
            "level": "warn",
            "message": f"標的池限定於 {len(spec.custom_codes)} 檔自訂名單，可能引入「事後挑選現存贏家」倖存者偏差。",
        })
    if spec.price_basis == "raw_close":
        warns.append({
            "code": "UNADJUSTED_PRICE_BASIS",
            "level": "warn",
            "message": "採用未還原除權息價格，長期報酬與跌幅門檻易受除息缺口干擾。",
        })
    if spec.exec_timing == "same_close":
        warns.append({
            "code": "IDEALIZED_SAME_CLOSE",
            "level": "warn",
            "message": "啟用理想化同日收盤進場對照口徑（實盤無法於收盤前確知收盤條件，僅供對照用）。",
        })
    if spec.exit_mode in ("rule_triggered_next_open", "rule_triggered_next_close", "intraday_stop_plus_close_rule") and spec.max_hold_days is None:
        warns.append({
            "code": "NO_TIME_STOP",
            "level": "info",
            "message": "未設定 max_hold_days 時間停損上限，條件未觸發時可能出現多年長尾卡倉。",
        })
    if len(spec.conditions) >= 3 and spec.n_trials_assumed == 1:
        warns.append({
            "code": "LOW_TRIALS_COMPLEX_SPEC",
            "level": "info",
            "message": f"策略含 {len(spec.conditions)} 項條件但 n_trials_assumed=1，Deflated Sharpe 懲罰將偏寬鬆。",
        })
    if spec.tax_rate < 0.003 and spec.roundtrip_cost_override_pct is None:
        warns.append({
            "code": "LOW_TAX_RATE",
            "level": "warn",
            "message": f"賣出證交稅率 {spec.tax_rate * 100:.2f}% 低於台股現股法定 0.30%，請確認是否為當沖或 ETF 口徑。",
        })
    return warns


def format_spec_echo(spec: CustomStrategySpec) -> dict[str, Any]:
    """無 LLM 確定性中文規格確認卡（Spec Echo）：執行前原樣鎖定標的、單位、進出場語意與警示。"""
    warns = detect_spec_warnings(spec)
    rt_pct = spec.roundtrip_cost_rate() * 100.0
    timing_txt = {
        "next_open": "訊號確認後次一交易日開盤進場（無前視）",
        "next_close": "訊號確認後次一交易日收盤進場（無前視）",
        "same_close": "當日收盤進場（理想化對照口徑，非實戰）",
    }[spec.exec_timing]
    exit_txt = EXIT_MODE_LABELS[spec.exit_mode]
    if spec.exit_mode == "fixed_holding_days":
        exit_txt = f"進場後固定持有 {spec.holding_days} 個交易日到期平倉"
    if spec.exit_rule_description:
        exit_txt = f"{exit_txt}｜出場條件：{spec.exit_rule_description}"

    risk_parts = []
    if spec.stop_loss_pct is not None:
        risk_parts.append(f"停損 -{spec.stop_loss_pct:.2f}%")
    if spec.take_profit_pct is not None:
        risk_parts.append(f"停利 +{spec.take_profit_pct:.2f}%")
    if spec.max_hold_days is not None:
        risk_parts.append(f"最長持有 {spec.max_hold_days} 交易日")
    risk_txt = "；".join(risk_parts) if risk_parts else "無額外停損／時間停損"

    lines = [
        f"### 策略規格確定性確認卡（Spec Echo｜零 LLM 翻譯）：{spec.name}",
        f"- **標的池**：{UNIVERSE_LABELS[spec.universe]}"
        + (f"（{len(spec.custom_codes)} 檔）" if spec.universe == "custom_codes" else ""),
        f"- **回測區間**：{spec.start_date} ～ {spec.end_date or '庫內最新交易日'}",
        f"- **價格口徑**：{'官方除權息／減資／分割還原總報酬指數 (TRI)' if spec.price_basis == 'tri_adjusted' else '未還原原始收盤價'}",
        f"- **進場時點**：{timing_txt}",
        f"- **出場機制**：{exit_txt}",
        f"- **風控參數**：{risk_txt}｜漲跌停鎖死防呆：{'啟用' if spec.respect_limit_locks else '關閉'}｜同股重疊進場：{'允許' if spec.allow_overlap else '禁止'}",
        f"- **交易成本**：雙邊費稅＋滑價合計 `{rt_pct:.3f}%`（買 {spec.buy_cost_rate() * 100:.4f}% ＋ 賣 {spec.sell_cost_rate() * 100:.4f}%）",
        f"- **固定資金對照**：主組合 `{spec.max_slots}` 槽（對照槽位：{', '.join(str(s) for s in spec.compare_slots)} 槽；滿槽優先順序：`{spec.slot_rank_by}`）",
        f"- **統計檢定設定**：叢集分群間隔 `{spec.cluster_gap_days}` 交易日｜極端剝離前 `{spec.strip_top_k_clusters}` 大叢集｜DSR 試驗數 `{spec.n_trials_assumed}`",
    ]

    unit_summary: list[dict[str, Any]] = []
    if spec.conditions:
        lines.append("- **進場條件與明確單位**：")
        for idx, c in enumerate(spec.conditions, 1):
            u_lbl = UNIT_LABELS[c.unit]
            sc_lbl = "大盤" if c.scope == "market" else "個股"
            lb_txt = f"（回看 {c.lookback_days} 日）" if c.lookback_days else ""
            desc_txt = f" — {c.description}" if c.description else ""
            lines.append(f"  {idx}. [{sc_lbl}] `{c.name}` (`{c.metric}`) `{c.operator} {c.threshold}`（單位：**{u_lbl}** `{c.unit}`）{lb_txt}{desc_txt}")
            unit_summary.append({
                "name": c.name,
                "scope": c.scope,
                "metric": c.metric,
                "operator": c.operator,
                "threshold": c.threshold,
                "unit": c.unit,
                "unit_label": u_lbl,
            })
    if spec.exit_conditions:
        lines.append("- **出場條件與明確單位**：")
        for idx, c in enumerate(spec.exit_conditions, 1):
            u_lbl = UNIT_LABELS[c.unit]
            lines.append(f"  {idx}. `{c.name}` (`{c.metric}`) `{c.operator} {c.threshold}`（單位：**{u_lbl}** `{c.unit}`）")

    if warns:
        lines.append("- **自動偵測規格與過擬合警示**：")
        for w in warns:
            lines.append(f"  - [{w['code']}] {w['message']}")

    md = "\n".join(lines)
    assert_clean_debate(md)
    return {
        "markdown": md,
        "lines": lines,
        "warnings": warns,
        "unit_summary": unit_summary,
        "execution_semantics": {
            "entry": timing_txt,
            "exit": exit_txt,
            "roundtrip_cost_pct": round(rt_pct, 4),
            "respect_limit_locks": spec.respect_limit_locks,
            "allow_overlap": spec.allow_overlap,
        },
    }


# ── 向量化寬表算子庫（零前視、純 NumPy、支援 1D/2D） ─────────────────────────

def observed_tri(panel: MarketPanel) -> np.ndarray:
    """僅於真實有成交收盤價之日期保留還原價 TRI（排除停牌期間填補值，避免污染滾動技術指標）。"""
    return np.where(np.isfinite(panel.close) & (panel.close > 0), panel.tri, np.nan)


def observed_volume(panel: MarketPanel) -> np.ndarray:
    """僅於有效正成交量日保留張數，其餘為 NaN。"""
    return np.where(np.isfinite(panel.volume_lots) & (panel.volume_lots > 0), panel.volume_lots, np.nan)


def shift(arr: np.ndarray, periods: int = 1) -> np.ndarray:
    """沿時間軸（axis=0）向後平移 periods 期（正數代表取過去值，絕無前視）。"""
    p = int(periods)
    if p < 0:
        raise ValueError("shift(periods) 嚴禁傳入負數（防止未來資料前視偏誤）")
    if p == 0:
        return arr.copy()
    out = np.full_like(arr, np.nan, dtype=np.float64)
    if p < arr.shape[0]:
        out[p:] = arr[:-p]
    return out


def rolling_mean(arr: np.ndarray, win: int, min_valid: int | None = None) -> np.ndarray:
    """沿 axis=0 計算滾動平均（O(T*N) 累計和向量化，支援 1D 與 2D）。"""
    w = max(1, int(win))
    mv = w if min_valid is None else max(1, int(min_valid))
    a = np.asarray(arr, dtype=np.float64)
    is_1d = a.ndim == 1
    if is_1d:
        a = a[:, None]
    T, N = a.shape
    fin = np.isfinite(a)
    vals = np.where(fin, a, 0.0)
    cs = np.vstack([np.zeros((1, N), dtype=np.float64), np.cumsum(vals, axis=0)])
    cc = np.vstack([np.zeros((1, N), dtype=np.int32), np.cumsum(fin.astype(np.int32), axis=0)])
    out = np.full((T, N), np.nan, dtype=np.float64)
    if T >= w:
        s_win = cs[w:] - cs[:-w]
        c_win = cc[w:] - cc[:-w]
        ok = c_win >= mv
        out[w - 1 :] = np.where(ok, s_win / np.where(ok, c_win, 1), np.nan)
    return out[:, 0] if is_1d else out


def rolling_max(arr: np.ndarray, win: int, *, shift_days: int = 0, min_valid: int | None = None) -> np.ndarray:
    """沿 axis=0 計算滾動最大值（shift_days=1 代表嚴格不含今日之前 win 日高點）。"""
    w = max(1, int(win))
    sh = max(0, int(shift_days))
    mv = max(1, int(min_valid)) if min_valid is not None else max(1, math.ceil(w * 0.8))
    a = np.asarray(arr, dtype=np.float64)
    is_1d = a.ndim == 1
    if is_1d:
        a = a[:, None]
    T, N = a.shape
    out = np.full((T, N), np.nan, dtype=np.float64)
    start_t = w + sh - 1
    if start_t >= T:
        return out[:, 0] if is_1d else out
    fin = np.isfinite(a)
    filled = np.where(fin, a, -np.inf)
    # 沿時間軸分塊套用 sliding_window_view，避免一次配置超大 3D 記憶體同時保持 C 層向量化速度
    chunk = 256
    for t0 in range(start_t, T, chunk):
        t1 = min(T, t0 + chunk)
        src_lo = t0 - w - sh + 1
        src_hi = t1 - sh
        sub_f = filled[src_lo:src_hi]
        sub_ok = fin[src_lo:src_hi]
        win_v = np.lib.stride_tricks.sliding_window_view(sub_f, window_shape=w, axis=0)
        win_c = np.lib.stride_tricks.sliding_window_view(sub_ok, window_shape=w, axis=0)
        cnt = np.sum(win_c, axis=-1)
        mx = np.max(win_v, axis=-1)
        ok = (cnt >= mv) & np.isfinite(mx)
        out[t0:t1] = np.where(ok, mx, np.nan)
    return out[:, 0] if is_1d else out


def rolling_min(arr: np.ndarray, win: int, *, shift_days: int = 0, min_valid: int | None = None) -> np.ndarray:
    """沿 axis=0 計算滾動最小值。"""
    w = max(1, int(win))
    sh = max(0, int(shift_days))
    mv = max(1, int(min_valid)) if min_valid is not None else max(1, math.ceil(w * 0.8))
    a = np.asarray(arr, dtype=np.float64)
    is_1d = a.ndim == 1
    if is_1d:
        a = a[:, None]
    T, N = a.shape
    out = np.full((T, N), np.nan, dtype=np.float64)
    start_t = w + sh - 1
    if start_t >= T:
        return out[:, 0] if is_1d else out
    fin = np.isfinite(a)
    filled = np.where(fin, a, np.inf)
    chunk = 256
    for t0 in range(start_t, T, chunk):
        t1 = min(T, t0 + chunk)
        src_lo = t0 - w - sh + 1
        src_hi = t1 - sh
        sub_f = filled[src_lo:src_hi]
        sub_ok = fin[src_lo:src_hi]
        win_v = np.lib.stride_tricks.sliding_window_view(sub_f, window_shape=w, axis=0)
        win_c = np.lib.stride_tricks.sliding_window_view(sub_ok, window_shape=w, axis=0)
        cnt = np.sum(win_c, axis=-1)
        mn = np.min(win_v, axis=-1)
        ok = (cnt >= mv) & np.isfinite(mn)
        out[t0:t1] = np.where(ok, mn, np.nan)
    return out[:, 0] if is_1d else out


def rolling_range_pos(arr: np.ndarray, win: int = 5) -> np.ndarray:
    """近 win 日區間相對位置（0%～100%）：(x_t - min_w) / (max_w - min_w) * 100；全等時回 50.0。"""
    w = max(2, int(win))
    a = np.asarray(arr, dtype=np.float64)
    lo = rolling_min(a, w, shift_days=0, min_valid=w)
    hi = rolling_max(a, w, shift_days=0, min_valid=w)
    valid = np.isfinite(a) & np.isfinite(lo) & np.isfinite(hi)
    span = hi - lo
    out = np.full_like(a, np.nan, dtype=np.float64)
    out = np.where(valid, np.where(span > 1e-12, (a - lo) / np.where(span > 1e-12, span, 1.0) * 100.0, 50.0), np.nan)
    return out


def bias_pct(price: np.ndarray, win: int = 10) -> np.ndarray:
    """N 日乖離率 (%)：(price / MA_N - 1) * 100。"""
    ma = rolling_mean(price, win, min_valid=win)
    ok = np.isfinite(price) & np.isfinite(ma) & (ma > 0)
    return np.where(ok, (price / np.where(ok, ma, 1.0) - 1.0) * 100.0, np.nan)


def dist_from_high_pct(
    price: np.ndarray,
    high: np.ndarray,
    win: int = 10,
    *,
    shift_days: int = 1,
    min_valid: int | None = None,
) -> np.ndarray:
    """距前 win 日最高價漲跌幅 (%)：(price / prev_win_high - 1) * 100。"""
    mv = min_valid if min_valid is not None else max(1, math.ceil(win * 0.8))
    hi_n = rolling_max(high, win, shift_days=shift_days, min_valid=mv)
    ok = np.isfinite(price) & np.isfinite(hi_n) & (hi_n > 0)
    return np.where(ok, (price / np.where(ok, hi_n, 1.0) - 1.0) * 100.0, np.nan)


def vol_ratio(vol: np.ndarray, win: int = 3, *, include_today: bool = True) -> np.ndarray:
    """成交量對 N 日均量比（include_today=True 含當日；False 為前 N 日均量）。"""
    v_clean = np.where(np.isfinite(vol) & (vol > 0), vol, np.nan)
    if include_today:
        ma_v = rolling_mean(v_clean, win, min_valid=win)
    else:
        ma_v = shift(rolling_mean(v_clean, win, min_valid=win), 1)
    ok = np.isfinite(v_clean) & np.isfinite(ma_v) & (ma_v > 0)
    return np.where(ok, v_clean / np.where(ok, ma_v, 1.0), np.nan)


def pct_change(arr: np.ndarray, periods: int = 1) -> np.ndarray:
    """沿 axis=0 計算 periods 期報酬率 (%)。"""
    prev = shift(arr, periods)
    ok = np.isfinite(arr) & np.isfinite(prev) & (prev > 0)
    return np.where(ok, (arr / np.where(ok, prev, 1.0) - 1.0) * 100.0, np.nan)


def align_date_series(dates: list[str], series_map: dict[str, float]) -> np.ndarray:
    """將 `{YYYY-MM-DD: value}` 字典精確對齊至 `panel.dates`。"""
    out = np.full(len(dates), np.nan, dtype=np.float64)
    for i, d in enumerate(dates):
        v = series_map.get(d)
        if v is not None:
            fv = float(v)
            if math.isfinite(fv):
                out[i] = fv
    return out


def align_diff_series(dates: list[str], series_map: dict[str, float], lag: int = 60) -> np.ndarray:
    """先於外部完整日期序列計算 lag 交易日差分，再對齊至 `panel.dates`（避免起始前 lag 日缺值）。"""
    if lag < 1:
        raise ValueError("lag 須 >= 1")
    s_dates = sorted(k for k, v in series_map.items() if v is not None and math.isfinite(float(v)))
    vals = np.array([float(series_map[d]) for d in s_dates], dtype=np.float64)
    diff_map: dict[str, float] = {}
    for i in range(lag, len(s_dates)):
        diff_map[s_dates[i]] = float(vals[i] - vals[i - lag])
    return align_date_series(dates, diff_map)


def market_margin_maintenance_proxy(
    panel: MarketPanel,
    *,
    ma_win: int = 40,
    base_level: float = 166.7,
    real_mr_map: dict[str, float] | None = None,
    pos_win: int = 5,
) -> dict[str, Any]:
    """建構全歷史上市成交值加權大盤融資維持率代理序列，並支援覆蓋真實 TWSE 官方實算日（零前視）。"""
    T, N = panel.close.shape
    tri_obs = observed_tri(panel)
    if panel.mkt_is_sii is not None and np.any(panel.mkt_is_sii):
        sii_idx = np.flatnonzero(panel.mkt_is_sii)
    else:
        sii_idx = np.arange(N)

    vw_idx = np.full(T, 100.0, dtype=np.float64)
    for t in range(1, T):
        c0 = tri_obs[t - 1, sii_idx]
        c1 = tri_obs[t, sii_idx]
        v0 = panel.volume_lots[t - 1, sii_idx]
        raw_c0 = panel.close[t - 1, sii_idx]
        ok = np.isfinite(c0) & np.isfinite(c1) & (c0 > 0) & (c1 > 0)
        if not np.any(ok):
            vw_idx[t] = vw_idx[t - 1]
            continue
        r = c1[ok] / c0[ok] - 1.0
        good = (r > -0.15) & (r < 0.15)
        if not np.any(good):
            vw_idx[t] = vw_idx[t - 1]
            continue
        w = np.where(np.isfinite(v0[ok]) & np.isfinite(raw_c0[ok]) & (v0[ok] > 0), raw_c0[ok] * v0[ok], 0.0)[good]
        ws = float(np.sum(w))
        if ws > 0:
            vw_idx[t] = vw_idx[t - 1] * (1.0 + float(np.sum(r[good] * w) / ws))
        else:
            vw_idx[t] = vw_idx[t - 1]

    vw_ma = np.array([float(np.mean(vw_idx[max(0, t - ma_win + 1) : t + 1])) for t in range(T)], dtype=np.float64)
    mr_proxy = (vw_idx / np.maximum(vw_ma, 1e-12)) * float(base_level)
    proxy_pos = rolling_range_pos(mr_proxy, pos_win)

    real_mr = np.full(T, np.nan, dtype=np.float64)
    if real_mr_map:
        for i, d in enumerate(panel.dates):
            item = real_mr_map.get(d)
            if isinstance(item, dict) and item.get("mr_pct") is not None:
                real_mr[i] = float(item["mr_pct"])
            elif isinstance(item, (int, float)) and math.isfinite(float(item)):
                real_mr[i] = float(item)
    real_pos = rolling_range_pos(real_mr, pos_win)
    hybrid_pos = np.where(np.isfinite(real_pos), real_pos, proxy_pos)
    is_real_day = np.isfinite(real_pos)

    cal: dict[str, Any] = {"real_pos_days": int(np.sum(is_real_day))}
    both = is_real_day & np.isfinite(proxy_pos)
    if int(np.sum(both)) >= 6:
        cal["level_corr"] = round(float(np.corrcoef(real_mr[both], mr_proxy[both])[0, 1]), 4)
        cal["pos_corr"] = round(float(np.corrcoef(real_pos[both], proxy_pos[both])[0, 1]), 4)
    return {
        "proxy_mr": mr_proxy,
        "real_mr": real_mr,
        "proxy_pos": proxy_pos,
        "real_pos": real_pos,
        "hybrid_pos": hybrid_pos,
        "is_real_day": is_real_day,
        "calibration": cal,
    }


def signal_to_weights(
    signal_mask: np.ndarray,
    *,
    score: np.ndarray | None = None,
    top_n: int | None = None,
    rebalance_mask: np.ndarray | None = None,
) -> np.ndarray:
    """將 `(T, N)` 布林訊號矩陣轉為目標權重矩陣（非換倉日設為 NaN 以維持既有部位）。"""
    sig = np.asarray(signal_mask, dtype=bool)
    T, N = sig.shape
    w = np.full((T, N), np.nan, dtype=np.float64)
    for t in range(T):
        if rebalance_mask is not None and not bool(rebalance_mask[t]):
            continue
        idx = np.flatnonzero(sig[t])
        if len(idx) == 0:
            w[t, :] = 0.0
            continue
        if top_n is not None and len(idx) > int(top_n):
            if score is not None:
                sc = np.nan_to_num(score[t, idx], nan=-1e18)
                order = np.argsort(-sc, kind="mergesort")[: int(top_n)]
                idx = idx[order]
            else:
                idx = idx[: int(top_n)]
        w[t, :] = 0.0
        w[t, idx] = 1.0 / float(len(idx))
    return w


def build_funnel_trace(
    universe_mask: np.ndarray,
    named_steps: list[tuple[str, np.ndarray]],
    *,
    start_idx: int = 0,
    end_idx: int | None = None,
) -> list[dict[str, Any]]:
    """建構符合 AGENTS.md 要求的「選股漏斗透明帳本（Funnel Transparency Trace）」。"""
    u = np.asarray(universe_mask, dtype=bool)
    T = u.shape[0]
    hi = T if end_idx is None else min(T, int(end_idx))
    lo = max(0, int(start_idx))
    cur = u[lo:hi].copy()
    trace: list[dict[str, Any]] = [
        {
            "step": "標的池有效交易樣本（檔×日）",
            "remaining_signals": int(np.sum(cur)),
            "dropped_signals": 0,
            "active_days": int(np.sum(np.any(cur, axis=1))),
            "unique_stocks": int(np.sum(np.any(cur, axis=0))),
        }
    ]
    for label, mask in named_steps:
        m = np.asarray(mask, dtype=bool)
        if m.ndim == 1:
            m = m[:, None]
        m_sl = m[lo:hi]
        prev_cnt = int(np.sum(cur))
        cur = cur & m_sl
        rem = int(np.sum(cur))
        trace.append({
            "step": str(label),
            "remaining_signals": rem,
            "dropped_signals": prev_cnt - rem,
            "active_days": int(np.sum(np.any(cur, axis=1))),
            "unique_stocks": int(np.sum(np.any(cur, axis=0))),
        })
    return trace


# ── 核心內部統計：單筆統計、叢集自助法、固定資金組合與 stat_guard 封裝 ────────

def _universe_stock_mask(panel: MarketPanel, spec: CustomStrategySpec) -> np.ndarray:
    N = len(panel.codes)
    if spec.universe == "all_common":
        return np.ones(N, dtype=bool)
    if spec.universe == "sii_only":
        if panel.mkt_is_sii is not None:
            return panel.mkt_is_sii.copy()
        return np.ones(N, dtype=bool)
    if spec.universe == "otc_only":
        if panel.mkt_is_sii is not None:
            return ~panel.mkt_is_sii
        return np.ones(N, dtype=bool)
    wanted = set(spec.custom_codes)
    return np.array([c in wanted for c in panel.codes], dtype=bool)


def _summarize_trades(trades: list[dict[str, Any]], *, extra_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    n = len(trades)
    if n == 0:
        return {"n": 0, "unique_sig_days": 0, **(extra_meta or {})}
    rets = np.array([t["net_ret"] for t in trades], dtype=np.float64)
    holds = np.array([t["hold_days"] for t in trades], dtype=np.float64)
    wins = rets > 0
    pos_sum = float(np.sum(rets[rets > 0]))
    neg_sum = float(-np.sum(rets[rets < 0]))
    pf = pos_sum / neg_sum if neg_sum > 1e-12 else 999.0
    sl_rets = [t["net_ret"] * 100.0 for t in trades if str(t.get("reason") or "").startswith("SL")]
    out = {
        "n": n,
        "unique_sig_days": len({t["sig_date"] for t in trades}),
        "win_rate_pct": round(float(np.mean(wins) * 100.0), 2),
        "mean_net_ret_pct": round(float(np.mean(rets) * 100.0), 2),
        "median_net_ret_pct": round(float(np.median(rets) * 100.0), 2),
        "std_ret_pct": round(float(np.std(rets, ddof=1) * 100.0), 2) if n > 1 else 0.0,
        "avg_win_pct": round(float(np.mean(rets[wins]) * 100.0), 2) if np.any(wins) else 0.0,
        "avg_loss_pct": round(float(np.mean(rets[~wins]) * 100.0), 2) if np.any(~wins) else 0.0,
        "profit_factor": round(pf, 2) if math.isfinite(pf) else 999.0,
        "mean_hold_days": round(float(np.mean(holds)), 1),
        "median_hold_days": round(float(np.median(holds)), 1),
        "p90_hold_days": round(float(np.percentile(holds, 90)), 1),
        "max_hold_days": int(np.max(holds)),
        "hold_gt_60d_pct": round(float(np.mean(holds > 60) * 100.0), 1),
        "hold_gt_250d_pct": round(float(np.mean(holds > 250) * 100.0), 1),
        "p05_ret_pct": round(float(np.percentile(rets, 5) * 100.0), 2),
        "min_ret_pct": round(float(np.min(rets) * 100.0), 2),
        "max_ret_pct": round(float(np.max(rets) * 100.0), 2),
        "stop_loss_count": len(sl_rets),
        "stop_loss_avg_ret_pct": round(float(np.mean(sl_rets)), 2) if sl_rets else None,
        "exit_reasons": dict(Counter(t["reason"] for t in trades)),
    }
    if any("is_real_aux" in t for t in trades):
        out["real_aux_coverage_pct"] = round(float(np.mean([bool(t.get("is_real_aux")) for t in trades]) * 100.0), 1)
    if extra_meta:
        out.update(extra_meta)
    return out


def _group_event_clusters(trades: list[dict[str, Any]], gap_days: int = 20) -> list[list[dict[str, Any]]]:
    if not trades:
        return []
    sorted_tr = sorted(trades, key=lambda x: (x["sig_t"], x["code"]))
    clusters: list[list[dict[str, Any]]] = []
    cur = [sorted_tr[0]]
    for tr in sorted_tr[1:]:
        if tr["sig_t"] - cur[-1]["sig_t"] >= gap_days:
            clusters.append(cur)
            cur = [tr]
        else:
            cur.append(tr)
    clusters.append(cur)
    return clusters


def compute_cluster_bootstrap(
    trades: list[dict[str, Any]],
    *,
    gap_days: int = 20,
    n_boot: int = 5000,
    seed: int = 42,
) -> dict[str, Any]:
    """依交易日間距分群為獨立事件叢集，執行 Cluster Bootstrap 與 Kish 有效獨立事件數檢驗。"""
    clusters = _group_event_clusters(trades, gap_days=gap_days)
    K = len(clusters)
    if K == 0:
        return {"n_trades": 0, "n_clusters": 0, "kish_n_eff_events": 0.0, "top_clusters": []}
    cl_rets = [np.array([x["net_ret"] for x in cl], dtype=np.float64) for cl in clusters]
    cl_sizes = np.array([len(c) for c in cl_rets], dtype=np.int64)
    cl_sums = np.array([float(np.sum(c)) for c in cl_rets], dtype=np.float64)
    cl_means = np.array([float(np.mean(c)) for c in cl_rets], dtype=np.float64)

    obs_tw = float(np.sum(cl_sums) / np.sum(cl_sizes))
    obs_eq = float(np.mean(cl_means))
    n_eff = float((np.sum(cl_sizes) ** 2) / np.sum(cl_sizes ** 2))

    rng = np.random.default_rng(seed)
    idx = rng.integers(0, K, size=(n_boot, K))
    boot_tw = np.sum(cl_sums[idx], axis=1) / np.sum(cl_sizes[idx], axis=1)
    boot_eq = np.mean(cl_means[idx], axis=1)
    p_tw = float(np.mean((boot_tw - np.mean(boot_tw)) >= obs_tw))
    p_eq = float(np.mean((boot_eq - np.mean(boot_eq)) >= obs_eq))

    ranked_cl = sorted(
        [
            {
                "cluster_idx": ci,
                "start": cl[0]["sig_date"],
                "end": cl[-1]["sig_date"],
                "n": len(cl),
                "share_pct": round(len(cl) / len(trades) * 100.0, 1),
                "win_rate_pct": round(float(np.mean([x["net_ret"] > 0 for x in cl]) * 100.0), 1),
                "mean_net_ret_pct": round(float(np.mean([x["net_ret"] for x in cl]) * 100.0), 2),
            }
            for ci, cl in enumerate(clusters)
        ],
        key=lambda x: (-x["n"], x["start"]),
    )
    return {
        "n_trades": len(trades),
        "n_clusters": K,
        "kish_n_eff_events": round(n_eff, 2),
        "trade_weighted_mean_pct": round(obs_tw * 100.0, 2),
        "trade_weighted_ci95_pct": [
            round(float(np.percentile(boot_tw, 2.5) * 100.0), 2),
            round(float(np.percentile(boot_tw, 97.5) * 100.0), 2),
        ],
        "trade_weighted_p_val": round(p_tw, 4),
        "event_equal_weighted_mean_pct": round(obs_eq * 100.0, 2),
        "event_equal_weighted_ci95_pct": [
            round(float(np.percentile(boot_eq, 2.5) * 100.0), 2),
            round(float(np.percentile(boot_eq, 97.5) * 100.0), 2),
        ],
        "event_equal_weighted_p_val": round(p_eq, 4),
        "top_clusters": ranked_cl[:8],
    }


def _evaluate_curve_with_stat_guard(
    dates: list[str],
    eq_arr: np.ndarray,
    bm_arr: np.ndarray,
    spec: CustomStrategySpec,
    *,
    trials_info: dict[str, Any] | None = None,
    rf_annual: float = 0.012,
) -> dict[str, Any]:
    """對任意日頻淨值曲線計算績效指標，並自動唯讀掛載 `stat_guard.py` 完整防自欺檢定。"""
    T = len(eq_arr)
    if T < 2:
        return {"ready": False}
    d0 = dt.date.fromisoformat(dates[0])
    d1 = dt.date.fromisoformat(dates[-1])
    years = max(1.0 / 252.0, (d1 - d0).days / 365.25)

    tot_ret = (float(eq_arr[-1]) / float(eq_arr[0]) - 1.0) * 100.0
    bm_tot_ret = (float(bm_arr[-1]) / float(bm_arr[0]) - 1.0) * 100.0
    cagr = ((float(eq_arr[-1]) / float(eq_arr[0])) ** (1.0 / years) - 1.0) * 100.0 if float(eq_arr[-1]) > 0 else -100.0
    bm_cagr = ((float(bm_arr[-1]) / float(bm_arr[0])) ** (1.0 / years) - 1.0) * 100.0 if float(bm_arr[-1]) > 0 else -100.0

    r_d = np.diff(eq_arr) / np.maximum(eq_arr[:-1], 1e-12)
    bm_d = np.diff(bm_arr) / np.maximum(bm_arr[:-1], 1e-12)
    ann_fac = 245.0
    rf_d = rf_annual / ann_fac
    ann_vol = float(np.std(r_d, ddof=1) * math.sqrt(ann_fac)) * 100.0 if len(r_d) >= 2 else 0.0
    bm_vol = float(np.std(bm_d, ddof=1) * math.sqrt(ann_fac)) * 100.0 if len(bm_d) >= 2 else 0.0
    down_d = np.minimum(r_d, 0.0)
    down_vol = float(np.sqrt(np.mean(down_d ** 2)) * math.sqrt(ann_fac)) * 100.0 if len(r_d) >= 2 else 0.0
    sharpe = float((np.mean(r_d - rf_d) * ann_fac) / (ann_vol / 100.0)) if ann_vol > 1e-6 else 0.0
    bm_sharpe = float((np.mean(bm_d - rf_d) * ann_fac) / (bm_vol / 100.0)) if bm_vol > 1e-6 else 0.0
    sortino = float((np.mean(r_d - rf_d) * ann_fac) / (down_vol / 100.0)) if down_vol > 1e-6 else 0.0

    peaks = np.maximum.accumulate(eq_arr)
    dd = (eq_arr / np.maximum(peaks, 1e-12) - 1.0) * 100.0
    mdd = float(np.min(dd))
    bm_peaks = np.maximum.accumulate(bm_arr)
    bm_dd = (bm_arr / np.maximum(bm_peaks, 1e-12) - 1.0) * 100.0
    bm_mdd = float(np.min(bm_dd))
    calmar = round(cagr / abs(mdd), 2) if abs(mdd) > 1e-6 else 0.0

    # 逐月淨報酬與對基準超額報酬（供 stat_guard 唯讀檢定）
    month_end_idx: dict[str, int] = {}
    for i, d_s in enumerate(dates):
        month_end_idx[d_s[:7]] = i
    yms = sorted(month_end_idx.keys())
    m_rets: list[float] = []
    m_excess: list[float] = []
    yearly_map: dict[str, tuple[float, float]] = {}
    prev_e, prev_b = float(eq_arr[0]), float(bm_arr[0])
    for ym in yms:
        ix = month_end_idx[ym]
        cur_e, cur_b = float(eq_arr[ix]), float(bm_arr[ix])
        mr = (cur_e / prev_e - 1.0) * 100.0 if prev_e > 0 else 0.0
        br = (cur_b / prev_b - 1.0) * 100.0 if prev_b > 0 else 0.0
        prev_e, prev_b = cur_e, cur_b
        m_rets.append(mr)
        m_excess.append(mr - br)
        yearly_map[ym[:4]] = (cur_e, cur_b)

    yearly_rows: list[dict[str, Any]] = []
    pe, pb = float(eq_arr[0]), float(bm_arr[0])
    for yr in sorted(yearly_map.keys()):
        ye, yb = yearly_map[yr]
        yearly_rows.append({
            "year": yr,
            "strat_ret_pct": round((ye / pe - 1.0) * 100.0, 2),
            "bm_ret_pct": round((yb / pb - 1.0) * 100.0, 2),
        })
        pe, pb = ye, yb

    # 唯讀呼叫 stat_guard.py（絕不修改鎖定檔）
    n_tr_eff = max(int(spec.n_trials_assumed), int((trials_info or {}).get("n_trials_for_correction") or 1))
    m_moments = sample_moments(m_rets)
    dsr_res = deflated_sharpe_ratio(
        m_rets,
        n_trials=float(n_tr_eff),
        sharpe_std=float(spec.sharpe_std_across_trials),
    )
    psr_zero = (
        probabilistic_sharpe_ratio(
            m_moments["sharpe"],
            m_moments["n"],
            sharpe_benchmark=0.0,
            skew=m_moments["skew"],
            kurt=m_moments["kurt"],
        )
        if m_moments["sharpe"] is not None
        else None
    )
    min_trl_months = (
        min_track_record_length(
            m_moments["sharpe"],
            sharpe_benchmark=0.0,
            skew=m_moments["skew"],
            kurt=m_moments["kurt"],
            prob=0.95,
        )
        if m_moments["sharpe"] is not None
        else None
    )
    boot_net = centered_bootstrap_test(m_rets) if len(m_rets) >= 8 else {"p_one_sided": None, "note": "月數不足 8 期"}
    boot_ex = centered_bootstrap_test(m_excess) if len(m_excess) >= 8 else {"p_one_sided": None, "note": "月數不足 8 期"}
    holdout = temporal_holdout_check(m_rets) if len(m_rets) >= 12 else {"passed": False, "status": "insufficient", "reason": "月數不足 12 期"}
    mt_risk = multiple_testing_risk(n_tr_eff)
    neg_alert = build_negative_expectancy_alert(
        m_rets,
        excess_vs_0050_pct=m_excess,
        label=spec.name,
        min_periods=8,
        is_net=True,
    )

    # 下採樣曲線（最多 360 點保留首尾與最大回撤谷底）
    stride = max(1, T // 320)
    idx_plot = sorted(set(range(0, T, stride)) | {0, T - 1, int(np.argmin(dd))})

    return {
        "from_date": dates[0],
        "to_date": dates[-1],
        "trading_days": T,
        "years": round(years, 2),
        "final_equity": round(float(eq_arr[-1]), 4),
        "bm_final_equity": round(float(bm_arr[-1]), 4),
        "total_return_pct": round(tot_ret, 2),
        "bm_total_return_pct": round(bm_tot_ret, 2),
        "cagr_pct": round(cagr, 2),
        "bm_cagr_pct": round(bm_cagr, 2),
        "excess_cagr_pp": round(cagr - bm_cagr, 2),
        "ann_vol_pct": round(ann_vol, 2),
        "bm_ann_vol_pct": round(bm_vol, 2),
        "sharpe": round(sharpe, 2),
        "bm_sharpe": round(bm_sharpe, 2),
        "sortino": round(sortino, 2),
        "calmar": calmar,
        "mdd_pct": round(mdd, 2),
        "bm_mdd_pct": round(bm_mdd, 2),
        "yearly": yearly_rows,
        "monthly_matrix": compute_monthly_returns(zip(dates, (float(x) for x in eq_arr)), as_of=dt.date.today()),
        "stat_guard": {
            "n_months": len(m_rets),
            "n_trials_used": n_tr_eff,
            "monthly_moments": m_moments,
            "deflated_sharpe": dsr_res,
            "psr_vs_zero": round(float(psr_zero), 5) if psr_zero is not None else None,
            "min_trl_months": round(float(min_trl_months), 1) if min_trl_months is not None else None,
            "min_trl_years": round(float(min_trl_months) / 12.0, 2) if min_trl_months is not None else None,
            "monthly_net_bootstrap": boot_net,
            "monthly_excess_bootstrap": boot_ex,
            "temporal_holdout": holdout,
            "multiple_testing_risk": mt_risk,
            "negative_expectancy_alert": neg_alert,
        },
        "chart_series": {
            "dates": [dates[i] for i in idx_plot],
            "strategy_eq": [round(float(eq_arr[i]), 4) for i in idx_plot],
            "benchmark_eq": [round(float(bm_arr[i]), 4) for i in idx_plot],
            "strategy_dd": [round(float(dd[i]), 2) for i in idx_plot],
            "benchmark_dd": [round(float(bm_dd[i]), 2) for i in idx_plot],
        },
    }


def _simulate_slot_portfolio(
    panel: MarketPanel,
    trades: list[dict[str, Any]],
    spec: CustomStrategySpec,
    *,
    max_slots: int,
    t_start: int,
    t_end: int,
    cost_mult: float = 1.0,
    trials_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """固定資金槽位逐日 Mark-to-Market 實戰組合模擬（杜絕單日上百檔之無限槓桿幻覺）。"""
    dates = panel.dates
    c_idx = panel.code_to_idx
    tri_obs = observed_tri(panel)
    use_open = spec.exec_timing == "next_open" and panel.adj_open is not None
    exec_px_mat = panel.adj_open if use_open else tri_obs

    buy_c = spec.buy_cost_rate(cost_mult=cost_mult)
    sell_c = spec.sell_cost_rate(cost_mult=cost_mult)

    by_entry: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for tr in trades:
        if t_start <= tr["entry_t"] < t_end:
            by_entry[tr["entry_t"]].append(tr)

    cash = 1.0
    active: list[dict[str, Any]] = []
    eq_vals = np.ones(t_end - t_start, dtype=np.float64)
    bm_vals = np.ones(t_end - t_start, dtype=np.float64)
    inv_ratios = np.zeros(t_end - t_start, dtype=np.float64)

    bm0050 = panel.bm_0050_tri
    bm_base = float(bm0050[t_start])
    if not np.isfinite(bm_base) or bm_base <= 0:
        vt = np.flatnonzero(np.isfinite(bm0050[t_start:t_end]) & (bm0050[t_start:t_end] > 0))
        bm_base = float(bm0050[t_start + int(vt[0])]) if len(vt) > 0 else 1.0

    accepted = 0
    rejected_no_slot = 0

    for step, t in enumerate(range(t_start, t_end)):
        # 1. 處理排定於今日之出場
        still_active: list[dict[str, Any]] = []
        for pos in active:
            if pos["exit_t"] <= t:
                cash += pos["shares"] * pos["exit_px"] * (1.0 - sell_c)
            else:
                still_active.append(pos)
        active = still_active

        # 2. 處理排定於今日之新進場（若同日進出場如開盤買＋當日盤中停損，同日結算釋放槽位不死鎖）
        same_day_cash_return = 0.0
        cands = by_entry.get(t, [])
        if cands:
            if spec.slot_rank_by == "score_desc":
                cands = sorted(cands, key=lambda x: (-float(x.get("score") or 0.0), x["code"]))
            elif spec.slot_rank_by == "code_asc":
                cands = sorted(cands, key=lambda x: x["code"])
            else:
                cands = sorted(cands, key=lambda x: (-float(x.get("turnover_20d") or 0.0), x["code"]))

            held_codes = {p["code"] for p in active}
            free_slots = max_slots - len(active)
            if free_slots > 0 and cash > 1e-9:
                mtm_now = cash
                for p in active:
                    px_now = exec_px_mat[t, p["j"]]
                    if not np.isfinite(px_now) or px_now <= 0:
                        px_now = p["last_px"]
                    mtm_now += p["shares"] * float(px_now)
                slot_budget = mtm_now / float(max_slots)
                for tr in cands:
                    if tr["code"] in held_codes:
                        continue
                    if free_slots <= 0 or cash < 1e-6:
                        rejected_no_slot += 1
                        continue
                    j = c_idx[tr["code"]]
                    e_px = exec_px_mat[t, j]
                    if not np.isfinite(e_px) or e_px <= 0:
                        continue
                    alloc = min(slot_budget, cash)
                    shares = (alloc / (1.0 + buy_c)) / float(e_px)
                    cash -= alloc
                    exit_px_est = float(e_px) * (1.0 + float(tr["gross_ret"]))
                    if int(tr["exit_t"]) <= t:
                        same_day_cash_return += shares * exit_px_est * (1.0 - sell_c)
                    else:
                        active.append({
                            "code": tr["code"],
                            "j": j,
                            "shares": shares,
                            "exit_t": tr["exit_t"],
                            "exit_px": exit_px_est,
                            "last_px": float(e_px),
                        })
                    held_codes.add(tr["code"])
                    free_slots -= 1
                    accepted += 1
            else:
                rejected_no_slot += sum(1 for c in cands if c["code"] not in held_codes)
        if same_day_cash_return > 0.0:
            cash += same_day_cash_return

        # 3. 收盤 Mark-to-Market
        pos_val = 0.0
        for p in active:
            px_c = tri_obs[t, p["j"]]
            if np.isfinite(px_c) and px_c > 0:
                p["last_px"] = float(px_c)
            pos_val += p["shares"] * p["last_px"]
        eq = cash + pos_val
        eq_vals[step] = eq
        bm_v = float(bm0050[t]) / bm_base if (np.isfinite(bm0050[t]) and bm0050[t] > 0) else (bm_vals[step - 1] if step > 0 else 1.0)
        bm_vals[step] = bm_v
        inv_ratios[step] = pos_val / eq if eq > 0 else 0.0

    sim_dates = dates[t_start:t_end]
    eval_res = _evaluate_curve_with_stat_guard(sim_dates, eq_vals, bm_vals, spec, trials_info=trials_info)
    total_sig = accepted + rejected_no_slot
    eval_res.update({
        "max_slots": int(max_slots),
        "accepted_trades": accepted,
        "rejected_no_slot": rejected_no_slot,
        "acceptance_rate_pct": round(accepted / total_sig * 100.0, 1) if total_sig > 0 else 0.0,
        "avg_capital_utilization_pct": round(float(np.mean(inv_ratios) * 100.0), 1),
        "benchmark_name": panel.bm_name,
    })
    return eval_res


def _build_signal_exec_ctx(
    panel: MarketPanel,
    entry_mask: np.ndarray,
    spec: CustomStrategySpec,
    *,
    exit_mask: np.ndarray | None = None,
) -> dict[str, Any]:
    """預計算事件驅動訊號回測之共用價格、漲跌停、母體與最後有效收盤索引（單一真相來源）。"""
    dates = panel.dates
    T, N = panel.close.shape
    sig_mat = np.asarray(entry_mask, dtype=bool)
    if sig_mat.shape != (T, N):
        raise ValueError(f"entry_mask 形狀須為 {(T, N)}，實得 {sig_mat.shape}")
    if exit_mask is not None:
        exit_mat = np.asarray(exit_mask, dtype=bool)
        if exit_mat.shape != (T, N):
            raise ValueError(f"exit_mask 形狀須為 {(T, N)}，實得 {exit_mat.shape}")
    else:
        exit_mat = None

    tri_obs = observed_tri(panel)
    if spec.price_basis == "raw_close":
        px_close = panel.close
        px_open = panel.open_px if panel.open_px is not None else np.full((T, N), np.nan, dtype=np.float64)
        px_low = panel.low_px if panel.low_px is not None else np.full((T, N), np.nan, dtype=np.float64)
    else:
        px_close = tri_obs
        px_open = panel.adj_open if panel.adj_open is not None else np.full((T, N), np.nan, dtype=np.float64)
        px_low = panel.adj_low if panel.adj_low is not None else np.full((T, N), np.nan, dtype=np.float64)

    lim_open = np.array([0.065 if d < "2015-06-01" else 0.095 for d in dates], dtype=np.float64)[:, None]
    lim_close = np.array([0.066 if d < "2015-06-01" else 0.096 for d in dates], dtype=np.float64)[:, None]
    locked_up = panel.open_locked_up if panel.open_locked_up is not None else (panel.daily_ret >= lim_open)
    locked_down = panel.open_locked_down if panel.open_locked_down is not None else (panel.daily_ret <= -lim_open)
    close_locked_up = panel.daily_ret >= lim_close
    close_locked_down = panel.daily_ret <= -lim_close

    uni_mask = _universe_stock_mask(panel, spec)
    t_start = bisect.bisect_left(dates, spec.start_date)
    t_end = bisect.bisect_right(dates, spec.end_date) if spec.end_date else T
    t_start = max(0, min(t_start, T))
    t_end = max(t_start, min(t_end, T))

    if t_end > 0:
        valid_cl = np.isfinite(px_close[:t_end]) & (px_close[:t_end] > 0.0)
        has_valid = valid_cl.any(axis=0)
        last_valid_close = np.where(has_valid, (t_end - 1) - np.argmax(valid_cl[::-1], axis=0), -1)
    else:
        last_valid_close = np.full(N, -1, dtype=np.int64)

    return {
        "panel": panel,
        "spec": spec,
        "sig_mat": sig_mat,
        "exit_mat": exit_mat,
        "tri_obs": tri_obs,
        "px_close": px_close,
        "px_open": px_open,
        "px_low": px_low,
        "locked_up": locked_up,
        "locked_down": locked_down,
        "close_locked_up": close_locked_up,
        "close_locked_down": close_locked_down,
        "uni_mask": uni_mask,
        "t_start": t_start,
        "t_end": t_end,
        "last_valid_close": last_valid_close,
        "sl_th": -float(spec.stop_loss_pct) / 100.0 if spec.stop_loss_pct is not None else None,
        "tp_th": float(spec.take_profit_pct) / 100.0 if spec.take_profit_pct is not None else None,
        "min_to_m": float(spec.min_avg_turnover_m),
    }


def _resolve_signal_exit(
    ctx: dict[str, Any],
    e_t: int,
    e_px: float,
    j: int,
) -> tuple[int, float, str, int, int, int] | None:
    """針對單一已成交進場點 `(e_t, e_px, j)` 計算出場日、出場價與出場原因（可單筆按需即時呼叫）。"""
    spec: CustomStrategySpec = ctx["spec"]
    t_end: int = ctx["t_end"]
    px_close: np.ndarray = ctx["px_close"]
    px_open: np.ndarray = ctx["px_open"]
    px_low: np.ndarray = ctx["px_low"]
    locked_down: np.ndarray = ctx["locked_down"]
    close_locked_down: np.ndarray = ctx["close_locked_down"]
    exit_mat: np.ndarray | None = ctx["exit_mat"]
    sl_th: float | None = ctx["sl_th"]
    tp_th: float | None = ctx["tp_th"]

    exit_t: int | None = None
    exit_px: float | None = None
    exit_reason: str | None = None
    delayed_ld = 0
    unclosed = 0
    delisted = 0

    if spec.exit_mode == "fixed_holding_days":
        h_days = int(spec.holding_days or 1)
        x_t = e_t + h_days
        use_open_exit = spec.exec_timing == "next_open"
        px_exit_arr = px_open if use_open_exit else px_close
        lk_dn_arr = locked_down if use_open_exit else close_locked_down
        while x_t < t_end:
            px_x = float(px_exit_arr[x_t, j])
            if not math.isfinite(px_x) or px_x <= 0.0:
                x_t += 1
                continue
            if spec.respect_limit_locks and bool(lk_dn_arr[x_t, j]):
                delayed_ld += 1
                x_t += 1
                continue
            exit_t = x_t
            exit_px = px_x
            exit_reason = f"HOLD_{h_days}D"
            break
    else:
        d = e_t
        use_open_exit = spec.exit_mode in ("rule_triggered_next_open", "intraday_stop_plus_close_rule")
        px_exit_arr = px_open if use_open_exit else px_close
        lk_dn_arr = locked_down if use_open_exit else close_locked_down

        while d < t_end:
            c_d = float(px_close[d, j])
            if not math.isfinite(c_d) or c_d <= 0.0:
                d += 1
                continue

            if spec.exit_mode == "intraday_stop_plus_close_rule" and sl_th is not None and (d > e_t or spec.exec_timing == "next_open"):
                stop_px = e_px * (1.0 + sl_th)
                o_d = float(px_open[d, j])
                l_d = float(px_low[d, j])
                if math.isfinite(o_d) and o_d <= stop_px:
                    if not (spec.respect_limit_locks and bool(locked_down[d, j])):
                        exit_t = d
                        exit_px = o_d
                        exit_reason = "SL_gap"
                        break
                    delayed_ld += 1
                elif math.isfinite(l_d) and l_d <= stop_px and not (spec.respect_limit_locks and bool(locked_down[d, j])):
                    exit_t = d
                    exit_px = stop_px
                    exit_reason = "SL_intraday"
                    break

            check_close = (d > e_t) or (spec.exec_timing == "next_open")
            if check_close:
                ret_c = c_d / e_px - 1.0
                hit_sl = (sl_th is not None) and (ret_c <= sl_th)
                hit_tp = (tp_th is not None) and (ret_c >= tp_th)
                hit_rule = bool(exit_mat[d, j]) if exit_mat is not None else False
                hit_time = (spec.max_hold_days is not None) and ((d - e_t) >= int(spec.max_hold_days))
                if hit_sl or hit_tp or hit_rule or hit_time:
                    x_t = d + 1
                    while x_t < t_end:
                        px_x = float(px_exit_arr[x_t, j])
                        if not math.isfinite(px_x) or px_x <= 0.0:
                            x_t += 1
                            continue
                        if spec.respect_limit_locks and bool(lk_dn_arr[x_t, j]):
                            delayed_ld += 1
                            x_t += 1
                            continue
                        exit_t = x_t
                        exit_px = px_x
                        if hit_sl:
                            exit_reason = "SL"
                        elif hit_rule:
                            exit_reason = "EXIT_RULE"
                        elif hit_tp:
                            exit_reason = "TP"
                        else:
                            exit_reason = "MAX_HOLD"
                        break
                    break
            d += 1

    if exit_t is None or exit_px is None or exit_reason is None:
        last_v = int(ctx["last_valid_close"][j])
        if last_v < e_t:
            # 買入當日後全無收盤報價（極端停牌／下市）：改以買入價套用保守下市折價清算，絕不從歷史刪單
            if (t_end - 1) - e_t >= 30:
                haircut = max(0.0, min(0.95, float(spec.delisted_haircut)))
                exit_t = min(t_end - 1, e_t + 30)
                exit_px = e_px * (1.0 - haircut)
                exit_reason = "DELISTED_LIQ"
                delisted = 1
            else:
                return None
        elif (t_end - 1) - last_v >= 30:
            # 中途永久消失／長期停牌 >= 30 個交易日（非期末正常未平倉）：強制計入下市清算折價並凍結槽位 30 日
            haircut = max(0.0, min(0.95, float(spec.delisted_haircut)))
            exit_t = min(t_end - 1, last_v + 30)
            exit_px = float(px_close[last_v, j]) * (1.0 - haircut)
            exit_reason = "DELISTED_LIQ"
            delisted = 1
        elif last_v == e_t and spec.exec_timing != "next_open":
            return None
        else:
            exit_t = last_v
            exit_px = float(px_close[last_v, j])
            exit_reason = "OPEN_END"
            unclosed = 1

    return exit_t, float(exit_px), exit_reason, delayed_ld, unclosed, delisted


def _build_lazy_slot_buckets(
    ctx: dict[str, Any],
    exit_cache: dict[tuple[int, int], tuple[int, float] | None],
) -> dict[int, np.ndarray]:
    """向量化收集所有通過進場檢查之候選 `(e_t -> int32 array of stock idx)`，免預先展開出場日與大量 dict。"""
    panel: MarketPanel = ctx["panel"]
    spec: CustomStrategySpec = ctx["spec"]
    sig_mat: np.ndarray = ctx["sig_mat"]
    uni_mask: np.ndarray = ctx["uni_mask"]
    t_start: int = ctx["t_start"]
    t_end: int = ctx["t_end"]
    min_to_m: float = ctx["min_to_m"]
    px_open: np.ndarray = ctx["px_open"]
    px_close: np.ndarray = ctx["px_close"]
    locked_up: np.ndarray = ctx["locked_up"]
    close_locked_up: np.ndarray = ctx["close_locked_up"]
    last_valid_close: np.ndarray = ctx["last_valid_close"]

    if t_start >= t_end:
        return {}

    shift = 1 if spec.exec_timing in ("next_open", "next_close") else 0
    sig_end = t_end - shift
    if sig_end <= t_start:
        return {}

    cand = sig_mat[t_start:sig_end] & uni_mask[None, :]
    if min_to_m > 0.0:
        to_sub = panel.avg_turnover_20d_m[t_start:sig_end]
        cand = cand & np.isfinite(to_sub) & (to_sub >= min_to_m)

    e_slice = slice(t_start + shift, sig_end + shift)
    if spec.exec_timing == "next_open":
        px_entry = px_open[e_slice]
        if spec.respect_limit_locks:
            cand = cand & (~locked_up[e_slice])
    elif spec.exec_timing == "next_close":
        px_entry = px_close[e_slice]
        if spec.respect_limit_locks:
            cand = cand & (~close_locked_up[e_slice])
    else:
        px_entry = px_close[e_slice]

    cand = cand & np.isfinite(px_entry) & (px_entry > 0.0)
    t_rel, j_arr = np.nonzero(cand)
    if len(t_rel) == 0:
        return {}

    e_ts = t_rel + (t_start + shift)
    # 預先排除會於出場段回傳 None 之極端尾端列（僅 last_valid_close[j] <= e_t 需確認）
    keep = np.ones(len(e_ts), dtype=bool)
    edge_idx = np.flatnonzero(last_valid_close[j_arr] <= e_ts)
    for k in edge_idx:
        et = int(e_ts[k])
        j = int(j_arr[k])
        ep = float(px_open[et, j] if spec.exec_timing == "next_open" else px_close[et, j])
        ck = (et, j)
        if ck not in exit_cache:
            res = _resolve_signal_exit(ctx, et, ep, j)
            exit_cache[ck] = None if res is None else (res[0], res[1] / ep - 1.0)
        if exit_cache[ck] is None:
            keep[k] = False

    if not keep.all():
        e_ts = e_ts[keep]
        j_arr = j_arr[keep]
    if len(e_ts) == 0:
        return {}

    # np.nonzero 已依列（e_t 升冪）、欄（j 升冪）排序，直接用 split O(M) 切桶
    uniq_et, split_pos = np.unique(e_ts, return_index=True)
    parts = np.split(j_arr.astype(np.int32, copy=False), split_pos[1:])
    return {int(et): part for et, part in zip(uniq_et, parts)}


def _simulate_slot_portfolio_lazy(
    ctx: dict[str, Any],
    entry_buckets: dict[int, np.ndarray],
    exit_cache: dict[tuple[int, int], tuple[int, float] | None],
    *,
    max_slots: int,
    t_start: int | None = None,
    t_end: int | None = None,
    cost_mult: float = 1.0,
    score_matrix: np.ndarray | None = None,
    excluded_sig_mask: np.ndarray | None = None,
    trials_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按需即時求值之固定槽位組合模擬：與展開全候選 100% 數學等價（零幽靈佔倉），但僅計算真正成交筆之出場日。"""
    panel: MarketPanel = ctx["panel"]
    spec: CustomStrategySpec = ctx["spec"]
    dates = panel.dates
    codes = panel.codes
    T = len(dates)
    t_s = int(ctx["t_start"] if t_start is None else t_start)
    t_e = int(ctx["t_end"] if t_end is None else t_end)
    if T == 0:
        eval_res = _evaluate_curve_with_stat_guard([], np.zeros(0, dtype=np.float64), np.zeros(0, dtype=np.float64), spec, trials_info=trials_info)
        eval_res.update({
            "max_slots": int(max_slots),
            "accepted_trades": 0,
            "rejected_no_slot": 0,
            "acceptance_rate_pct": 0.0,
            "avg_capital_utilization_pct": 0.0,
            "benchmark_name": panel.bm_name,
        })
        return eval_res
    t_s = max(0, min(t_s, T - 1))
    t_e = max(t_s + 1, min(t_e, T))
    tri_obs: np.ndarray = ctx["tri_obs"]
    px_open: np.ndarray = ctx["px_open"]
    px_close: np.ndarray = ctx["px_close"]
    use_open = spec.exec_timing == "next_open" and panel.adj_open is not None
    exec_px_mat = panel.adj_open if use_open else tri_obs
    shift = 1 if spec.exec_timing in ("next_open", "next_close") else 0

    buy_c = spec.buy_cost_rate(cost_mult=cost_mult)
    sell_c = spec.sell_cost_rate(cost_mult=cost_mult)

    cash = 1.0
    active: list[dict[str, Any]] = []
    eq_vals = np.ones(t_e - t_s, dtype=np.float64)
    bm_vals = np.ones(t_e - t_s, dtype=np.float64)
    inv_ratios = np.zeros(t_e - t_s, dtype=np.float64)

    bm0050 = panel.bm_0050_tri
    bm_base = float(bm0050[t_s])
    if not np.isfinite(bm_base) or bm_base <= 0:
        vt = np.flatnonzero(np.isfinite(bm0050[t_s:t_e]) & (bm0050[t_s:t_e] > 0))
        bm_base = float(bm0050[t_s + int(vt[0])]) if len(vt) > 0 else 1.0

    accepted = 0
    rejected_no_slot = 0

    for step, t in enumerate(range(t_s, t_e)):
        # 1. 處理排定於今日之出場
        if active:
            still_active: list[dict[str, Any]] = []
            for pos in active:
                if pos["exit_t"] <= t:
                    cash += pos["shares"] * pos["exit_px"] * (1.0 - sell_c)
                else:
                    still_active.append(pos)
            active = still_active

        # 2. 處理排定於今日之新進場（僅對未持倉且有空槽之候選按需算出場日）
        same_day_cash_return = 0.0
        sig_t = t - shift
        js_arr = entry_buckets.get(t)
        if js_arr is not None and len(js_arr) > 0 and (excluded_sig_mask is None or not bool(excluded_sig_mask[sig_t])):
            held_js = {p["j"] for p in active}
            free_slots = max_slots - len(active)
            if free_slots > 0 and cash > 1e-9:
                unheld_js = [int(j) for j in js_arr if int(j) not in held_js]
                if unheld_js:
                    if spec.slot_rank_by == "score_desc":
                        if score_matrix is not None:
                            s_row = score_matrix[sig_t]
                            unheld_js.sort(
                                key=lambda j: (
                                    -(float(s_row[j]) if math.isfinite(float(s_row[j])) else 0.0),
                                    codes[j],
                                )
                            )
                        else:
                            unheld_js.sort(key=lambda j: codes[j])
                    elif spec.slot_rank_by == "code_asc":
                        unheld_js.sort(key=lambda j: codes[j])
                    else:
                        to_row = panel.avg_turnover_20d_m[sig_t]
                        unheld_js.sort(
                            key=lambda j: (
                                -(float(to_row[j]) * 1e6 if math.isfinite(float(to_row[j])) else 0.0),
                                codes[j],
                            )
                        )

                    mtm_now = cash
                    for p in active:
                        px_now = exec_px_mat[t, p["j"]]
                        if not np.isfinite(px_now) or px_now <= 0:
                            px_now = p["last_px"]
                        mtm_now += p["shares"] * float(px_now)
                    slot_budget = mtm_now / float(max_slots)

                    for j in unheld_js:
                        if j in held_js:
                            continue
                        if free_slots <= 0 or cash < 1e-6:
                            rejected_no_slot += 1
                            continue
                        e_px_mtm = exec_px_mat[t, j]
                        if not np.isfinite(e_px_mtm) or e_px_mtm <= 0:
                            continue
                        ck = (t, j)
                        cached = exit_cache.get(ck)
                        if ck not in exit_cache:
                            ep_trade = float(px_open[t, j] if spec.exec_timing == "next_open" else px_close[t, j])
                            res = _resolve_signal_exit(ctx, t, ep_trade, j)
                            cached = None if res is None else (res[0], res[1] / ep_trade - 1.0)
                            exit_cache[ck] = cached
                        if cached is None:
                            continue
                        exit_t_val, gross_ret = cached
                        alloc = min(slot_budget, cash)
                        shares = (alloc / (1.0 + buy_c)) / float(e_px_mtm)
                        cash -= alloc
                        exit_px_est = float(e_px_mtm) * (1.0 + float(gross_ret))
                        if int(exit_t_val) <= t:
                            same_day_cash_return += shares * exit_px_est * (1.0 - sell_c)
                        else:
                            active.append({
                                "code": codes[j],
                                "j": j,
                                "shares": shares,
                                "exit_t": int(exit_t_val),
                                "exit_px": exit_px_est,
                                "last_px": float(e_px_mtm),
                            })
                        held_js.add(j)
                        free_slots -= 1
                        accepted += 1
            else:
                if held_js:
                    rejected_no_slot += sum(1 for j in js_arr if int(j) not in held_js)
                else:
                    rejected_no_slot += len(js_arr)
        if same_day_cash_return > 0.0:
            cash += same_day_cash_return

        # 3. 收盤 Mark-to-Market
        pos_val = 0.0
        for p in active:
            px_c = tri_obs[t, p["j"]]
            if np.isfinite(px_c) and px_c > 0:
                p["last_px"] = float(px_c)
            pos_val += p["shares"] * p["last_px"]
        eq = cash + pos_val
        eq_vals[step] = eq
        bm_v = float(bm0050[t]) / bm_base if (np.isfinite(bm0050[t]) and bm0050[t] > 0) else (bm_vals[step - 1] if step > 0 else 1.0)
        bm_vals[step] = bm_v
        inv_ratios[step] = pos_val / eq if eq > 0 else 0.0

    sim_dates = dates[t_s:t_e]
    eval_res = _evaluate_curve_with_stat_guard(sim_dates, eq_vals, bm_vals, spec, trials_info=trials_info)
    total_sig = accepted + rejected_no_slot
    eval_res.update({
        "max_slots": int(max_slots),
        "accepted_trades": accepted,
        "rejected_no_slot": rejected_no_slot,
        "acceptance_rate_pct": round(accepted / total_sig * 100.0, 1) if total_sig > 0 else 0.0,
        "avg_capital_utilization_pct": round(float(np.mean(inv_ratios) * 100.0), 1),
        "benchmark_name": panel.bm_name,
    })
    return eval_res


# ── 原語 1：事件驅動自訂訊號回測 `run_custom_signals()` ──────────────────────

def _run_signal_trades_core(
    panel: MarketPanel,
    entry_mask: np.ndarray,
    spec: CustomStrategySpec,
    *,
    exit_mask: np.ndarray | None = None,
    score_matrix: np.ndarray | None = None,
    is_real_aux_day: np.ndarray | None = None,
    cost_mult: float = 1.0,
    dedup_overlap: bool | None = None,
    _ctx: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    ctx = _ctx if _ctx is not None else _build_signal_exec_ctx(panel, entry_mask, spec, exit_mask=exit_mask)
    dates = panel.dates
    codes = panel.codes
    N = len(codes)
    sig_mat: np.ndarray = ctx["sig_mat"]
    px_close: np.ndarray = ctx["px_close"]
    px_open: np.ndarray = ctx["px_open"]
    locked_up: np.ndarray = ctx["locked_up"]
    close_locked_up: np.ndarray = ctx["close_locked_up"]
    uni_mask: np.ndarray = ctx["uni_mask"]
    t_start: int = ctx["t_start"]
    t_end: int = ctx["t_end"]
    min_to_m: float = ctx["min_to_m"]

    cost_rt = spec.roundtrip_cost_rate(cost_mult=cost_mult)

    trades: list[dict[str, Any]] = []
    skipped_limit_up = 0
    skipped_missing_px = 0
    delayed_limit_down = 0
    unclosed_at_end = 0
    delisted_liquidations = 0
    enforce_overlap = (not spec.allow_overlap) if dedup_overlap is None else bool(dedup_overlap)

    for j in range(N):
        if not uni_mask[j]:
            continue
        sig_ts = np.flatnonzero(sig_mat[t_start:t_end, j]) + t_start
        if len(sig_ts) == 0:
            continue

        busy_until = -1
        for t_raw in sig_ts:
            t = int(t_raw)
            if enforce_overlap and t <= busy_until:
                continue
            if min_to_m > 0.0:
                to_m = float(panel.avg_turnover_20d_m[t, j])
                if not math.isfinite(to_m) or to_m < min_to_m:
                    continue

            if spec.exec_timing == "next_open":
                e_t = t + 1
                if e_t >= t_end:
                    continue
                if spec.respect_limit_locks and bool(locked_up[e_t, j]):
                    skipped_limit_up += 1
                    continue
                e_px = float(px_open[e_t, j])
            elif spec.exec_timing == "next_close":
                e_t = t + 1
                if e_t >= t_end:
                    continue
                if spec.respect_limit_locks and bool(close_locked_up[e_t, j]):
                    skipped_limit_up += 1
                    continue
                e_px = float(px_close[e_t, j])
            else:
                e_t = t
                e_px = float(px_close[e_t, j])

            if not math.isfinite(e_px) or e_px <= 0.0:
                skipped_missing_px += 1
                continue

            res = _resolve_signal_exit(ctx, e_t, e_px, j)
            if res is None:
                continue
            exit_t, exit_px, exit_reason, d_ld, d_unc, d_del = res
            delayed_limit_down += d_ld
            unclosed_at_end += d_unc
            delisted_liquidations += d_del

            gross_ret = exit_px / e_px - 1.0
            net_ret = gross_ret - cost_rt
            tr_rec: dict[str, Any] = {
                "code": codes[j],
                "name": panel.names.get(codes[j], ""),
                "sig_date": dates[t],
                "entry_date": dates[e_t],
                "exit_date": dates[exit_t],
                "sig_t": t,
                "entry_t": e_t,
                "exit_t": exit_t,
                "hold_days": exit_t - e_t,
                "gross_ret": float(gross_ret),
                "net_ret": float(net_ret),
                "reason": exit_reason,
                "turnover_20d": float(panel.avg_turnover_20d_m[t, j]) * 1e6,
            }
            if score_matrix is not None and math.isfinite(float(score_matrix[t, j])):
                tr_rec["score"] = float(score_matrix[t, j])
            if is_real_aux_day is not None:
                tr_rec["is_real_aux"] = bool(is_real_aux_day[t])
            trades.append(tr_rec)
            if enforce_overlap:
                busy_until = exit_t

    meta = {
        "skipped_limit_up": skipped_limit_up,
        "skipped_missing_px": skipped_missing_px,
        "delayed_limit_down": delayed_limit_down,
        "unclosed_at_end": unclosed_at_end,
        "delisted_liquidations": delisted_liquidations,
    }
    return trades, meta


def run_custom_signals(
    panel: MarketPanel,
    entry_mask: np.ndarray,
    spec: CustomStrategySpec,
    *,
    exit_mask: np.ndarray | None = None,
    score_matrix: np.ndarray | None = None,
    funnel_steps: list[tuple[str, np.ndarray]] | None = None,
    is_real_aux_day: np.ndarray | None = None,
    include_cost_stress: bool = True,
    n_boot: int = 5000,
    trial_ledger: Path | str | None = None,
    record_trial_entry: bool = False,
) -> dict[str, Any]:
    """開放式事件驅動自訂訊號回測（強制輸出 Spec Echo、漏斗帳本、叢集自助法、極端剝離、固定槽位組合與 stat_guard）。"""
    spec_echo = format_spec_echo(spec)
    dates = panel.dates
    T, N = panel.close.shape
    t_start = max(0, min(bisect.bisect_left(dates, spec.start_date), T - 1))
    t_end = max(t_start + 1, min(bisect.bisect_right(dates, spec.end_date) if spec.end_date else T, T))

    trials_info: dict[str, Any] | None = None
    if trial_ledger is not None:
        if record_trial_entry:
            record_trial(
                kind="custom_backtest",
                strategy_id=spec.name,
                params=dataclasses.asdict(spec),
                data_fingerprint=f"{dates[0]}~{dates[-1]}:{N}",
                path=trial_ledger,
            )
        trials_info = summarize_trials(kind="custom_backtest", path=trial_ledger)

    # 選股漏斗透明帳本
    uni_2d = np.isfinite(panel.close) & (panel.close > 0) & _universe_stock_mask(panel, spec)[None, :]
    steps_for_funnel = funnel_steps if funnel_steps is not None else [("完整策略進場訊號", entry_mask)]
    funnel_trace = build_funnel_trace(uni_2d, steps_for_funnel, start_idx=t_start, end_idx=t_end)

    # 1. 基準實戰單筆模擬（共用前置上下文避免重複計算漲跌停與價格矩陣）
    exec_ctx = _build_signal_exec_ctx(panel, entry_mask, spec, exit_mask=exit_mask)
    trades, exec_meta = _run_signal_trades_core(
        panel,
        entry_mask,
        spec,
        exit_mask=exit_mask,
        score_matrix=score_matrix,
        is_real_aux_day=is_real_aux_day,
        cost_mult=1.0,
        _ctx=exec_ctx,
    )
    trade_stats = _summarize_trades(trades, extra_meta=exec_meta)

    # 2. 事件叢集 Bootstrap ＋ 前 K 大極端事件剝離
    cb = compute_cluster_bootstrap(trades, gap_days=spec.cluster_gap_days, n_boot=n_boot)
    clusters = _group_event_clusters(trades, gap_days=spec.cluster_gap_days)
    top_k = min(int(spec.strip_top_k_clusters), len(clusters))
    ranked_idx = sorted(range(len(clusters)), key=lambda i: (-len(clusters[i]), clusters[i][0]["sig_date"]))
    top_k_set = set(ranked_idx[:top_k])
    top_k_trades = [tr for ci, cl in enumerate(clusters) if ci in top_k_set for tr in cl]
    ex_top_k_trades = [tr for ci, cl in enumerate(clusters) if ci not in top_k_set for tr in cl]
    ex_top_k_cb = compute_cluster_bootstrap(ex_top_k_trades, gap_days=spec.cluster_gap_days, n_boot=min(n_boot, 2000)) if ex_top_k_trades else {"n_trades": 0, "n_clusters": 0}

    # 3. 固定資金槽位組合模擬（按需即時求值：消除幽靈佔倉鎖死，同時避免展開全市場狀態型候選導致效能與記憶體爆炸）
    exit_cache: dict[tuple[int, int], tuple[int, float] | None] = {}
    for tr in trades:
        c_j = panel.code_to_idx.get(tr["code"])
        if c_j is not None:
            exit_cache[(int(tr["entry_t"]), c_j)] = (int(tr["exit_t"]), float(tr["gross_ret"]))
    lazy_buckets = _build_lazy_slot_buckets(exec_ctx, exit_cache)
    top_k_ranges = [
        (min(x["sig_date"] for x in clusters[ci]), max(x["sig_date"] for x in clusters[ci]))
        for ci in top_k_set
        if clusters[ci]
    ]
    ex_sig_mask = np.zeros(T, dtype=bool)
    if top_k_ranges:
        for t_i, d_str in enumerate(dates):
            if any(lo <= d_str <= hi for lo, hi in top_k_ranges):
                ex_sig_mask[t_i] = True

    portfolios: dict[str, Any] = {}
    for sl_n in spec.compare_slots:
        portfolios[f"slots_{sl_n}"] = _simulate_slot_portfolio_lazy(
            exec_ctx,
            lazy_buckets,
            exit_cache,
            max_slots=sl_n,
            t_start=t_start,
            t_end=t_end,
            cost_mult=1.0,
            score_matrix=score_matrix,
            trials_info=trials_info if sl_n == spec.max_slots else None,
        )
    ex_port_main = _simulate_slot_portfolio_lazy(
        exec_ctx,
        lazy_buckets,
        exit_cache,
        max_slots=spec.max_slots,
        t_start=t_start,
        t_end=t_end,
        cost_mult=1.0,
        score_matrix=score_matrix,
        excluded_sig_mask=ex_sig_mask,
    )
    primary_port = portfolios[f"slots_{spec.max_slots}"]

    # 4. 2 倍成本壓力測試（單筆交易出場點與毛報酬與費率無關，O(N) 重扣 2x 費稅並共用同一按需快取）
    cost_stress: dict[str, Any] | None = None
    if include_cost_stress:
        cost_rt_2x = spec.roundtrip_cost_rate(cost_mult=2.0)
        tr_2x = [{**tr, "net_ret": float(tr["gross_ret"]) - cost_rt_2x} for tr in trades]
        port_2x = _simulate_slot_portfolio_lazy(
            exec_ctx,
            lazy_buckets,
            exit_cache,
            max_slots=spec.max_slots,
            t_start=t_start,
            t_end=t_end,
            cost_mult=2.0,
            score_matrix=score_matrix,
        )
        cost_stress = {
            "roundtrip_cost_2x_pct": round(cost_rt_2x * 100.0, 3),
            "trade_mean_net_ret_pct": _summarize_trades(tr_2x).get("mean_net_ret_pct"),
            "trade_win_rate_pct": _summarize_trades(tr_2x).get("win_rate_pct"),
            "portfolio_cagr_pct": port_2x.get("cagr_pct"),
            "portfolio_sharpe": port_2x.get("sharpe"),
            "survives_2x_cost": bool((port_2x.get("cagr_pct") or -999.0) > 0.0),
        }

    # 5. 逐年單筆與組合明細
    by_yr: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for tr in trades:
        by_yr[tr["sig_date"][:4]].append(tr)
    port_yr_map = {r["year"]: r for r in primary_port.get("yearly", [])}
    all_yrs = sorted(set(by_yr.keys()) | set(port_yr_map.keys()))
    yearly_breakdown = []
    for yr in all_yrs:
        yt = by_yr.get(yr, [])
        pr = port_yr_map.get(yr, {})
        yearly_breakdown.append({
            "year": yr,
            "trades": len(yt),
            "win_rate_pct": round(float(np.mean([x["net_ret"] > 0 for x in yt]) * 100.0), 1) if yt else None,
            "mean_net_ret_pct": round(float(np.mean([x["net_ret"] for x in yt]) * 100.0), 2) if yt else None,
            "port_ret_pct": pr.get("strat_ret_pct"),
            "bm_ret_pct": pr.get("bm_ret_pct"),
        })

    # 6. 客觀一句話結論（零買賣禁語、零 LaTeX）
    top_share = round(len(top_k_trades) / len(trades) * 100.0, 1) if trades else 0.0
    ex_mean = _summarize_trades(ex_top_k_trades).get("mean_net_ret_pct") if ex_top_k_trades else None
    sg = primary_port.get("stat_guard") or {}
    dsr_v = (sg.get("deflated_sharpe") or {}).get("dsr")
    verdict_parts = [
        f"單筆實戰口徑共 {trade_stats['n']:,} 筆（勝率 {trade_stats.get('win_rate_pct', 0):.1f}%、淨報酬 {trade_stats.get('mean_net_ret_pct', 0):+.2f}%），",
        f"分群後有效獨立事件 Kish N_eff = {cb.get('kish_n_eff_events', 0):.2f}（事件等權 {cb.get('event_equal_weighted_mean_pct', 0):+.2f}%，p = {cb.get('event_equal_weighted_p_val', 1.0):.4f}）。",
        f"前 {top_k} 大事件佔總筆數 {top_share:.1f}%，剔除後常態平均為 {f'{ex_mean:+.2f}%' if ex_mean is not None else '—'}。",
        f"{spec.max_slots} 槽固定資金年化 {primary_port.get('cagr_pct', 0):+.2f}%（MDD {primary_port.get('mdd_pct', 0):.2f}%、Sharpe {primary_port.get('sharpe', 0):.2f}），",
        f"對照同期{panel.bm_name}年化 {primary_port.get('bm_cagr_pct', 0):+.2f}%（DSR = {dsr_v if dsr_v is not None else '—'}）。",
    ]
    verdict_text = "".join(verdict_parts)
    assert_clean_debate(verdict_text)

    return {
        "mode": "custom_signals",
        "title": spec.name,
        "spec": dataclasses.asdict(spec),
        "spec_echo": spec_echo,
        "funnel_trace": funnel_trace,
        "trade_stats": trade_stats,
        "cluster_bootstrap": cb,
        "extreme_strip_test": {
            "top_k": top_k,
            "top_k_share_pct": top_share,
            "top_k_clusters": cb.get("top_clusters", [])[:top_k],
            "top_k_only": _summarize_trades(top_k_trades),
            "ex_top_k": _summarize_trades(ex_top_k_trades),
            "ex_top_k_cluster_bootstrap": ex_top_k_cb,
            "ex_top_k_portfolio_main": ex_port_main,
        },
        "portfolios": portfolios,
        "primary_portfolio": primary_port,
        "stat_guard": sg,
        "cost_stress_2x": cost_stress,
        "yearly_breakdown": yearly_breakdown,
        "sample_trades": trades[:200],
        "verdict_summary": verdict_text,
        "data_quality": dict(panel.data_quality),
        "disclaimer": "※ 本報告係依據台灣公開歷史行情所進行之客觀量化回測與統計檢驗，僅供研究與方法論驗證參考，不構成任何投資建議或未來績效保證。",
    }


# ── 原語 2：目標權重寬表回測 `run_custom_weights()` ──────────────────────────

def _simulate_weights_core(
    panel: MarketPanel,
    target_weights: np.ndarray,
    spec: CustomStrategySpec,
    *,
    cost_mult: float = 1.0,
) -> dict[str, Any]:
    dates = panel.dates
    codes = panel.codes
    T, N = panel.close.shape
    tw_mat = np.asarray(target_weights, dtype=np.float64)
    if tw_mat.shape != (T, N):
        raise ValueError(f"target_weights 形狀須為 {(T, N)}，實得 {tw_mat.shape}")

    t_start = max(0, min(bisect.bisect_left(dates, spec.start_date), T))
    t_end_excl = max(t_start, min(bisect.bisect_right(dates, spec.end_date) if spec.end_date else T, T))
    if t_start >= t_end_excl:
        return {
            "dates": [],
            "eq_curve": np.array([], dtype=np.float64),
            "bm_curve": np.array([], dtype=np.float64),
            "rebalance_count": 0,
            "total_one_way_turnover_pct": 0.0,
            "annualized_one_way_turnover_pct": 0.0,
            "limit_blocked_buys": 0,
            "limit_delayed_sells": 0,
            "cash_weight_pct": 100.0,
            "current_holdings": [],
        }

    buy_c = spec.buy_cost_rate(cost_mult=cost_mult)
    sell_c = spec.sell_cost_rate(cost_mult=cost_mult)
    uni_mask = _universe_stock_mask(panel, spec)

    holdings: dict[int, dict[str, Any]] = {}
    pending_target: tuple[int, dict[int, float]] | None = None
    pending_sells: dict[int, float] = {}
    cash_w = 1.0
    equity = 1.0
    n_steps = t_end_excl - t_start
    eq_curve = np.ones(n_steps, dtype=np.float64)
    bm_slice = np.asarray(panel.bm_0050_tri[t_start:t_end_excl], dtype=np.float64)
    bm_curve = np.ones(n_steps, dtype=np.float64)
    bm_base = 0.0
    for _bi in range(n_steps):
        _bv = float(bm_slice[_bi])
        if math.isfinite(_bv) and _bv > 0.0:
            bm_base = _bv
            break
    if bm_base > 0.0:
        _last_bm = bm_base
        for _bi in range(n_steps):
            _bv = float(bm_slice[_bi])
            if math.isfinite(_bv) and _bv > 0.0:
                _last_bm = _bv
            bm_curve[_bi] = _last_bm / bm_base

    total_one_way_turn = 0.0
    rebal_count = 0
    limit_blocked_buys = 0
    limit_delayed_sells = 0
    delist_hc = max(0.0, min(0.95, float(spec.delisted_haircut)))
    exec_delay = 0 if spec.exec_timing == "same_close" else 1
    use_open_rebal = spec.exec_timing == "next_open"
    tri_obs = observed_tri(panel)
    px_open_mat = (
        panel.open_px
        if spec.price_basis == "raw_close"
        else panel.adj_open
    )
    px_close_mat = panel.close if spec.price_basis == "raw_close" else tri_obs
    open_lk_up = panel.open_locked_up
    open_lk_dn = panel.open_locked_down

    def _mtm_close_step(step_t: int, skip_cids: set[int] | None = None) -> None:
        nonlocal equity, cash_w
        if not holdings:
            return
        port_gross = cash_w
        delisted_now: list[int] = []
        for ci, pos in holdings.items():
            if skip_cids and ci in skip_cids:
                port_gross += pos["weight"]
                continue
            c_now = float(px_close_mat[step_t, ci])
            if not math.isfinite(c_now) or c_now <= 0.0:
                r_t = 0.0
                pos["missing_days"] = pos.get("missing_days", 0) + 1
                if pos["missing_days"] >= 30:
                    r_t = -delist_hc
                    delisted_now.append(ci)
            else:
                pos["missing_days"] = 0
                prev_c = pos.get("last_close")
                if prev_c and prev_c > 0.0:
                    r_t = c_now / float(prev_c) - 1.0
                elif spec.price_basis == "raw_close":
                    r_t = 0.0
                else:
                    r_t = float(panel.daily_ret[step_t, ci])
                pos["last_close"] = c_now
            pos["weight"] *= (1.0 + r_t)
            port_gross += pos["weight"]
        if port_gross > 1e-12:
            equity *= port_gross
            cash_w /= port_gross
            for pos in holdings.values():
                pos["weight"] /= port_gross
        for ci in delisted_now:
            pos = holdings.pop(ci)
            pending_sells.pop(ci, None)
            fee = pos["weight"] * sell_c
            cash_w += max(0.0, pos["weight"] - fee)
            equity *= max(0.0, 1.0 - fee)
            norm = cash_w + sum(p["weight"] for p in holdings.values())
            if norm > 1e-9:
                cash_w /= norm
                for p in holdings.values():
                    p["weight"] /= norm

    for step, t in enumerate(range(t_start, t_end_excl)):
        # 若 exec_delay == 0（僅允許於明確授權之理想化 same_close 對照），當日收盤即排定今日執行
        row_t = tw_mat[t]
        has_sig_t = bool(np.any(np.isfinite(row_t)))
        if exec_delay == 0 and has_sig_t:
            tgt_now = _extract_clean_target_row(row_t, uni_mask)
            pending_target = (t, tgt_now)

        is_rebal = pending_target is not None and t >= pending_target[0]
        has_trade_today = bool(pending_sells or is_rebal)

        if use_open_rebal and has_trade_today:
            # 次日開盤調倉三段式精確結算：1) 昨收→今開隔夜 MTM  2) 開盤調倉與扣費  3) 今開→今收盤中 MTM
            intraday_basis: dict[int, float] = {}
            overnight_done: set[int] = set()
            if step > 0 and holdings:
                port_gross = cash_w
                for ci, pos in holdings.items():
                    op_v = float(px_open_mat[t, ci]) if px_open_mat is not None else math.nan
                    prev_c = pos.get("last_close")
                    if math.isfinite(op_v) and op_v > 0 and prev_c and prev_c > 0:
                        pos["weight"] *= (op_v / float(prev_c))
                        # 立即推進基準價至當日開盤價，防止當日缺收盤價時隔日重複計算同一段隔夜報酬
                        pos["last_close"] = op_v
                        intraday_basis[ci] = op_v
                        overnight_done.add(ci)
                    port_gross += pos["weight"]
                if port_gross > 1e-12:
                    equity *= port_gross
                    cash_w /= port_gross
                    for pos in holdings.values():
                        pos["weight"] /= port_gross

            if is_rebal and pending_target is not None:
                tgt_map = dict(pending_target[1])
                pending_target = None
                pending_sells.clear()
                rebal_count += 1
            else:
                tgt_map = {ci: pending_sells.get(ci, pos["weight"]) for ci, pos in holdings.items()}

            two_way = 0.0
            cost_drag = 0.0

            for ci in list(holdings.keys()):
                cur_w = holdings[ci]["weight"]
                tw = tgt_map.get(ci, 0.0)
                if tw >= cur_w - 1e-5:
                    pending_sells.pop(ci, None)
                    continue
                op_v = float(px_open_mat[t, ci]) if px_open_mat is not None else math.nan
                vol_c = panel.volume_lots[t, ci]
                day_lim = float(panel.close_limit_pct[t])
                lk_dn = bool(open_lk_dn[t, ci]) if open_lk_dn is not None else (panel.daily_ret[t, ci] <= -day_lim)
                can_sell = math.isfinite(op_v) and op_v > 0 and vol_c > 0 and (not spec.respect_limit_locks or not lk_dn)
                if not can_sell:
                    limit_delayed_sells += 1
                    pending_sells[ci] = tw
                    continue
                pending_sells.pop(ci, None)
                diff = cur_w - tw
                two_way += diff
                cost_drag += diff * sell_c
                cash_w += diff
                if tw <= 1e-5:
                    holdings.pop(ci)
                    intraday_basis.pop(ci, None)
                else:
                    holdings[ci]["weight"] = tw

            buys: list[tuple[int, float, float]] = []
            for ci, tw in tgt_map.items():
                if ci in pending_sells:
                    continue
                cur_w = holdings[ci]["weight"] if ci in holdings else 0.0
                if tw > cur_w + 1e-5:
                    op_v = float(px_open_mat[t, ci]) if px_open_mat is not None else math.nan
                    vol_c = panel.volume_lots[t, ci]
                    day_lim = float(panel.close_limit_pct[t])
                    lk_up = bool(open_lk_up[t, ci]) if open_lk_up is not None else (panel.daily_ret[t, ci] >= day_lim)
                    can_buy = math.isfinite(op_v) and op_v > 0 and vol_c > 0 and (not spec.respect_limit_locks or not lk_up)
                    if not can_buy:
                        limit_blocked_buys += 1
                        continue
                    buys.append((ci, tw - cur_w, op_v))

            need = sum(x[1] for x in buys)
            avail = max(0.0, cash_w - cost_drag)
            scale = min(1.0, avail / (need * (1.0 + buy_c))) if need > 1e-9 else 1.0
            for ci, dw, op_v in buys:
                add_w = dw * scale
                if add_w <= 1e-5:
                    continue
                two_way += add_w
                cost_drag += add_w * buy_c
                cash_w -= add_w
                if ci in holdings:
                    holdings[ci]["weight"] += add_w
                    holdings[ci]["last_close"] = op_v
                else:
                    holdings[ci] = {"weight": add_w, "missing_days": 0, "last_close": op_v}
                intraday_basis[ci] = op_v

            if cost_drag > 0:
                equity *= max(0.0, 1.0 - cost_drag)
                cash_w = max(0.0, cash_w - cost_drag)
                norm = cash_w + sum(p["weight"] for p in holdings.values())
                if norm > 1e-9:
                    cash_w /= norm
                    for p in holdings.values():
                        p["weight"] /= norm
            total_one_way_turn += two_way * 0.5

            # 今開 → 今收 MTM（單趟精確結算：有真實開盤價者算開盤至收盤報酬；當日缺開盤價未調倉舊部位依同口徑價格計算）
            if holdings:
                port_gross = cash_w
                delisted_now_op: list[int] = []
                for ci, pos in holdings.items():
                    c_now = float(px_close_mat[t, ci])
                    if ci in intraday_basis:
                        if math.isfinite(c_now) and c_now > 0.0 and intraday_basis[ci] > 0.0:
                            pos["weight"] *= (c_now / intraday_basis[ci])
                            pos["last_close"] = c_now
                            pos["missing_days"] = 0
                        else:
                            # 當日缺收盤價時，last_close 已為開盤價 op_v，計入 missing_days 不重算隔夜漲幅
                            pos["missing_days"] = pos.get("missing_days", 0) + 1
                            if pos["missing_days"] >= 30:
                                pos["weight"] *= (1.0 - delist_hc)
                                delisted_now_op.append(ci)
                    elif step > 0 and ci not in overnight_done:
                        if not math.isfinite(c_now) or c_now <= 0.0:
                            r_t = 0.0
                            pos["missing_days"] = pos.get("missing_days", 0) + 1
                            if pos["missing_days"] >= 30:
                                r_t = -delist_hc
                                delisted_now_op.append(ci)
                        else:
                            pos["missing_days"] = 0
                            prev_c = pos.get("last_close")
                            if prev_c and prev_c > 0.0:
                                r_t = c_now / float(prev_c) - 1.0
                            elif spec.price_basis == "raw_close":
                                r_t = 0.0
                            else:
                                r_t = float(panel.daily_ret[t, ci])
                            pos["last_close"] = c_now
                        pos["weight"] *= (1.0 + r_t)
                    port_gross += pos["weight"]
                if port_gross > 1e-12:
                    equity *= port_gross
                    cash_w /= port_gross
                    for pos in holdings.values():
                        pos["weight"] /= port_gross
                for ci in delisted_now_op:
                    pos = holdings.pop(ci)
                    pending_sells.pop(ci, None)
                    fee = pos["weight"] * sell_c
                    cash_w += max(0.0, pos["weight"] - fee)
                    equity *= max(0.0, 1.0 - fee)
                    norm = cash_w + sum(p["weight"] for p in holdings.values())
                    if norm > 1e-9:
                        cash_w /= norm
                        for p in holdings.values():
                            p["weight"] /= norm
        else:
            # 非開盤調倉日（或收盤調倉模式）：先算昨收→今收 MTM，再於收盤執行調倉
            if step > 0 and holdings:
                _mtm_close_step(t)

            if has_trade_today:
                if is_rebal and pending_target is not None:
                    tgt_map = dict(pending_target[1])
                    pending_target = None
                    pending_sells.clear()
                    rebal_count += 1
                else:
                    tgt_map = {ci: pending_sells.get(ci, pos["weight"]) for ci, pos in holdings.items()}

                two_way = 0.0
                cost_drag = 0.0

                for ci in list(holdings.keys()):
                    cur_w = holdings[ci]["weight"]
                    tw = tgt_map.get(ci, 0.0)
                    if tw >= cur_w - 1e-5:
                        pending_sells.pop(ci, None)
                        continue
                    px_c = panel.close[t, ci]
                    vol_c = panel.volume_lots[t, ci]
                    ret_c = panel.daily_ret[t, ci]
                    day_lim = float(panel.close_limit_pct[t])
                    can_sell = np.isfinite(px_c) and px_c > 0 and vol_c > 0 and (not spec.respect_limit_locks or ret_c > -day_lim)
                    if not can_sell:
                        limit_delayed_sells += 1
                        pending_sells[ci] = tw
                        continue
                    pending_sells.pop(ci, None)
                    diff = cur_w - tw
                    two_way += diff
                    cost_drag += diff * sell_c
                    cash_w += diff
                    if tw <= 1e-5:
                        holdings.pop(ci)
                    else:
                        holdings[ci]["weight"] = tw

                buys_c: list[tuple[int, float]] = []
                for ci, tw in tgt_map.items():
                    if ci in pending_sells:
                        continue
                    cur_w = holdings[ci]["weight"] if ci in holdings else 0.0
                    if tw > cur_w + 1e-5:
                        px_c = panel.close[t, ci]
                        vol_c = panel.volume_lots[t, ci]
                        ret_c = panel.daily_ret[t, ci]
                        day_lim = float(panel.close_limit_pct[t])
                        can_buy = np.isfinite(px_c) and px_c > 0 and vol_c > 0 and (not spec.respect_limit_locks or ret_c < day_lim)
                        if not can_buy:
                            limit_blocked_buys += 1
                            continue
                        buys_c.append((ci, tw - cur_w))

                need = sum(x[1] for x in buys_c)
                avail = max(0.0, cash_w - cost_drag)
                scale = min(1.0, avail / (need * (1.0 + buy_c))) if need > 1e-9 else 1.0
                for ci, dw in buys_c:
                    add_w = dw * scale
                    if add_w <= 1e-5:
                        continue
                    two_way += add_w
                    cost_drag += add_w * buy_c
                    cash_w -= add_w
                    c_now = float(px_close_mat[t, ci])
                    if ci in holdings:
                        holdings[ci]["weight"] += add_w
                        if math.isfinite(c_now) and c_now > 0:
                            holdings[ci]["last_close"] = c_now
                    else:
                        holdings[ci] = {
                            "weight": add_w,
                            "missing_days": 0,
                            "last_close": c_now if (math.isfinite(c_now) and c_now > 0) else None,
                        }

                if cost_drag > 0:
                    equity *= max(0.0, 1.0 - cost_drag)
                    cash_w = max(0.0, cash_w - cost_drag)
                    norm = cash_w + sum(p["weight"] for p in holdings.values())
                    if norm > 1e-9:
                        cash_w /= norm
                        for p in holdings.values():
                            p["weight"] /= norm
                total_one_way_turn += two_way * 0.5

        # 3. 收盤產生次日調倉目標（無前視）
        if exec_delay >= 1 and has_sig_t:
            tgt_next = _extract_clean_target_row(row_t, uni_mask)
            pending_target = (t + exec_delay, tgt_next)

        eq_curve[step] = equity

    sim_dates = dates[t_start:t_end_excl]
    return {
        "dates": sim_dates,
        "eq_curve": eq_curve,
        "bm_curve": bm_curve,
        "rebalance_count": rebal_count,
        "total_one_way_turnover_pct": round(total_one_way_turn * 100.0, 2),
        "annualized_one_way_turnover_pct": round(total_one_way_turn * 100.0 / max(len(sim_dates) / 245.0, 1e-9), 2),
        "limit_blocked_buys": limit_blocked_buys,
        "limit_delayed_sells": limit_delayed_sells,
        "cash_weight_pct": round(cash_w * 100.0, 2),
        "current_holdings": sorted(
            [{"code": codes[ci], "name": panel.names.get(codes[ci], ""), "weight_pct": round(p["weight"] * 100.0, 2)} for ci, p in holdings.items()],
            key=lambda x: -x["weight_pct"],
        ),
    }


def _extract_clean_target_row(row: np.ndarray, uni_mask: np.ndarray) -> dict[int, float]:
    valid = np.isfinite(row) & (row > 1e-6) & uni_mask
    idx = np.flatnonzero(valid)
    if len(idx) == 0:
        return {}
    vals = row[idx]
    tot = float(np.sum(vals))
    if tot > 1.0 + 1e-9:
        vals = vals / tot
    return {int(idx[k]): float(vals[k]) for k in range(len(idx))}


def run_custom_weights(
    panel: MarketPanel,
    target_weights: np.ndarray,
    spec: CustomStrategySpec,
    *,
    funnel_steps: list[tuple[str, np.ndarray]] | None = None,
    include_cost_stress: bool = True,
    trial_ledger: Path | str | None = None,
    record_trial_entry: bool = False,
) -> dict[str, Any]:
    """開放式目標權重寬表回測原語（直接對標並超越 run_weights，自動掛載 stat_guard.py、漏斗帳本與 2x 成本壓力）。"""
    spec_echo = format_spec_echo(spec)
    dates = panel.dates
    T, _ = panel.close.shape
    t_start = max(0, min(bisect.bisect_left(dates, spec.start_date), T))
    t_end = max(t_start, min(bisect.bisect_right(dates, spec.end_date) if spec.end_date else T, T))
    uni_2d = np.isfinite(panel.close) & (panel.close > 0) & _universe_stock_mask(panel, spec)[None, :]
    tw_arr = np.asarray(target_weights, dtype=np.float64)
    steps_for_funnel = funnel_steps if funnel_steps is not None else [("非零目標權重標的", np.isfinite(tw_arr) & (tw_arr > 1e-6))]
    funnel_trace = build_funnel_trace(uni_2d, steps_for_funnel, start_idx=t_start, end_idx=t_end)

    trials_info: dict[str, Any] | None = None
    if trial_ledger is not None:
        if record_trial_entry:
            record_trial(
                kind="custom_weights",
                strategy_id=spec.name,
                params=dataclasses.asdict(spec),
                data_fingerprint=f"{panel.dates[0]}~{panel.dates[-1]}:{len(panel.codes)}",
                path=trial_ledger,
            )
        trials_info = summarize_trials(kind="custom_weights", path=trial_ledger)

    sim = _simulate_weights_core(panel, target_weights, spec, cost_mult=1.0)
    perf = _evaluate_curve_with_stat_guard(sim["dates"], sim["eq_curve"], sim["bm_curve"], spec, trials_info=trials_info)
    perf.update({
        "rebalance_count": sim["rebalance_count"],
        "total_one_way_turnover_pct": sim["total_one_way_turnover_pct"],
        "annualized_one_way_turnover_pct": sim["annualized_one_way_turnover_pct"],
        "limit_blocked_buys": sim["limit_blocked_buys"],
        "limit_delayed_sells": sim["limit_delayed_sells"],
        "cash_weight_pct": sim["cash_weight_pct"],
        "benchmark_name": panel.bm_name,
    })

    cost_stress: dict[str, Any] | None = None
    if include_cost_stress:
        sim2 = _simulate_weights_core(panel, target_weights, spec, cost_mult=2.0)
        p2 = _evaluate_curve_with_stat_guard(sim2["dates"], sim2["eq_curve"], sim2["bm_curve"], spec)
        cost_stress = {
            "roundtrip_cost_2x_pct": round(spec.roundtrip_cost_rate(cost_mult=2.0) * 100.0, 3),
            "portfolio_cagr_pct": p2.get("cagr_pct"),
            "portfolio_sharpe": p2.get("sharpe"),
            "survives_2x_cost": bool((p2.get("cagr_pct") or -999.0) > 0.0),
        }

    sg = perf.get("stat_guard") or {}
    dsr_v = (sg.get("deflated_sharpe") or {}).get("dsr")
    verdict = (
        f"開放權重回測（{perf.get('from_date')}～{perf.get('to_date')}，共調倉 {sim['rebalance_count']} 次）："
        f"年化報酬 {perf.get('cagr_pct', 0):+.2f}%（{panel.bm_name} {perf.get('bm_cagr_pct', 0):+.2f}%，"
        f"超額 {perf.get('excess_cagr_pp', 0):+.2f} pp/年）、Sharpe {perf.get('sharpe', 0):.2f}、"
        f"MDD {perf.get('mdd_pct', 0):.2f}%、DSR = {dsr_v if dsr_v is not None else '—'}。"
    )
    assert_clean_debate(verdict)
    return {
        "mode": "custom_weights",
        "title": spec.name,
        "spec": dataclasses.asdict(spec),
        "spec_echo": spec_echo,
        "funnel_trace": funnel_trace,
        "metrics": perf,
        "primary_portfolio": perf,
        "stat_guard": sg,
        "cost_stress_2x": cost_stress,
        "current_holdings": sim["current_holdings"],
        "verdict_summary": verdict,
        "data_quality": dict(panel.data_quality),
        "disclaimer": "※ 本報告係依據台灣公開歷史行情所進行之客觀量化回測與統計檢驗，僅供研究與方法論驗證參考，不構成任何投資建議或未來績效保證。",
    }


# ── 原語 3：全市場自訂事件研究 `run_custom_event_study()` ────────────────────

def run_custom_event_study(
    panel: MarketPanel,
    event_mask: np.ndarray,
    spec: CustomStrategySpec,
    *,
    horizons: tuple[int, ...] = (1, 5, 10, 20, 60),
    cooldown_days: int = 5,
) -> dict[str, Any]:
    """對全市場任意 `(T, N)` 布林訊號做去重前瞻事件研究（T+h 報酬、相對 0050 超額與叢集等權顯著性）。"""
    spec_echo = format_spec_echo(spec)
    dates = panel.dates
    T, N = panel.close.shape
    ev = np.asarray(event_mask, dtype=bool)
    if ev.shape != (T, N):
        raise ValueError(f"event_mask 形狀須為 {(T, N)}，實得 {ev.shape}")

    uni_mask = _universe_stock_mask(panel, spec)
    t_start = max(0, min(bisect.bisect_left(dates, spec.start_date), T))
    t_end = max(t_start, min(bisect.bisect_right(dates, spec.end_date) if spec.end_date else T, T))

    tri_obs = observed_tri(panel)
    if spec.exec_timing == "next_open":
        open_src = panel.open_px if spec.price_basis == "raw_close" else panel.adj_open
        px_entry = open_src if open_src is not None else np.full((T, N), np.nan, dtype=np.float64)
    else:
        px_entry = panel.close if spec.price_basis == "raw_close" else tri_obs
    px_exit = panel.close if spec.price_basis == "raw_close" else tri_obs
    locked_up = panel.open_locked_up if panel.open_locked_up is not None else (panel.daily_ret >= 0.095)
    bm = panel.bm_0050_tri

    # 收集去重事件 (sig_t, entry_t, j)
    events: list[tuple[int, int, int]] = []
    min_to_m = float(spec.min_avg_turnover_m)
    cd = max(0, int(cooldown_days))
    for j in range(N):
        if not uni_mask[j]:
            continue
        sig_ts = np.flatnonzero(ev[t_start:t_end, j]) + t_start
        last_t = -10**9
        for t_raw in sig_ts:
            t = int(t_raw)
            if t - last_t <= cd:
                continue
            if min_to_m > 0.0:
                _to_m = float(panel.avg_turnover_20d_m[t, j])
                if not math.isfinite(_to_m) or _to_m < min_to_m:
                    continue
            e_t = t if spec.exec_timing == "same_close" else (t + 1)
            if e_t >= t_end:
                continue
            if spec.respect_limit_locks and spec.exec_timing != "same_close" and bool(locked_up[e_t, j]):
                continue
            ep = float(px_entry[e_t, j])
            if not math.isfinite(ep) or ep <= 0.0:
                continue
            events.append((t, e_t, j))
            last_t = t

    hz_out: dict[str, Any] = {}
    for h in sorted({max(1, int(x)) for x in horizons}):
        rets: list[float] = []
        ex_rets: list[float] = []
        by_day_cluster: list[tuple[int, float, float]] = []
        for sig_t, e_t, j in events:
            x_t = e_t + h
            if x_t >= t_end:
                continue
            ep = float(px_entry[e_t, j])
            xp = float(px_exit[x_t, j])
            if not (math.isfinite(ep) and ep > 0 and math.isfinite(xp) and xp > 0):
                continue
            r = (xp / ep - 1.0) * 100.0
            b0, b1 = float(bm[e_t]), float(bm[x_t])
            b = (b1 / b0 - 1.0) * 100.0 if (math.isfinite(b0) and b0 > 0 and math.isfinite(b1) and b1 > 0) else 0.0
            rets.append(r)
            ex_rets.append(r - b)
            by_day_cluster.append((sig_t, r, r - b))

        if not rets:
            hz_out[f"T+{h}"] = {"horizon_days": h, "samples": 0}
            continue

        # 叢集等權檢定（呼叫 stat_guard.centered_bootstrap_test）
        by_day_cluster.sort(key=lambda x: x[0])
        cl_means: list[float] = []
        cl_ex_means: list[float] = []
        cur_r = [by_day_cluster[0][1]]
        cur_ex = [by_day_cluster[0][2]]
        last_s = by_day_cluster[0][0]
        for s_t, rv, exv in by_day_cluster[1:]:
            if s_t - last_s >= spec.cluster_gap_days:
                cl_means.append(float(np.mean(cur_r)))
                cl_ex_means.append(float(np.mean(cur_ex)))
                cur_r = [rv]
                cur_ex = [exv]
            else:
                cur_r.append(rv)
                cur_ex.append(exv)
            last_s = s_t
        cl_means.append(float(np.mean(cur_r)))
        cl_ex_means.append(float(np.mean(cur_ex)))

        boot_cl = centered_bootstrap_test(cl_means) if len(cl_means) >= 5 else {"p_one_sided": None}
        boot_ex_cl = centered_bootstrap_test(cl_ex_means) if len(cl_ex_means) >= 5 else {"p_one_sided": None}
        hz_out[f"T+{h}"] = {
            "horizon_days": h,
            "samples": len(rets),
            "n_clusters": len(cl_means),
            "win_rate_pct": round(sum(1 for x in rets if x > 0) / len(rets) * 100.0, 2),
            "mean_ret_pct": round(float(np.mean(rets)), 2),
            "median_ret_pct": round(float(np.median(rets)), 2),
            "mean_excess_bm_pct": round(float(np.mean(ex_rets)), 2),
            "cluster_equal_mean_pct": round(float(np.mean(cl_means)), 2),
            "cluster_equal_p_val": boot_cl.get("p_one_sided"),
            "cluster_equal_excess_p_val": boot_ex_cl.get("p_one_sided"),
        }

    return {
        "mode": "custom_event_study",
        "title": spec.name,
        "spec": dataclasses.asdict(spec),
        "spec_echo": spec_echo,
        "total_dedup_events": len(events),
        "cooldown_days": cd,
        "benchmark_name": panel.bm_name,
        "horizons": hz_out,
        "disclaimer": "※ 本事件研究採嚴格無前視進場與除權息還原報酬，僅供歷史統計驗證參考，不構成任何投資建議。",
    }


# ── 宣告式 JSON 規則執行器（供 CLI `--custom-spec` 與 MCP 直接呼叫） ─────────

_METRIC_PAT_VOL = re.compile(r"^vol_ratio_(\d+)d(_exc)?$")
_METRIC_PAT_DIST = re.compile(r"^dist_from_high_(\d+)d(_inc)?$")
_METRIC_PAT_BIAS = re.compile(r"^bias_(\d+)d$")
_METRIC_PAT_RET = re.compile(r"^ret_(\d+)d$")
_METRIC_PAT_MA = re.compile(r"^above_ma_(\d+)d$")
_METRIC_PAT_SHORT_CHG = re.compile(r"^market_short_chg_(\d+)d$")
_METRIC_PAT_MR_POS = re.compile(r"^market_mr_pos(\d+)$")


def _eval_metric_matrix(
    panel: MarketPanel,
    cond: ConditionSpec,
    *,
    extra_series: dict[str, np.ndarray] | None = None,
    cache: dict[str, np.ndarray] | None = None,
) -> np.ndarray:
    """將 ConditionSpec.metric 解析為 `(T, N)` 或 `(T,)` NumPy 陣列（嚴格零前視）。"""
    m = cond.metric.strip()
    if cache is not None and m in cache:
        return cache[m]
    ex = extra_series or {}
    if m in ex:
        arr = np.asarray(ex[m], dtype=np.float64)
        if cache is not None:
            cache[m] = arr
        return arr

    tri_obs = observed_tri(panel)
    adj_hi = np.where(np.isfinite(panel.adj_high), panel.adj_high, tri_obs) if panel.adj_high is not None else tri_obs
    vol_c = observed_volume(panel)

    arr: np.ndarray | None = None
    if (mo := _METRIC_PAT_VOL.match(m)) is not None:
        arr = vol_ratio(vol_c, int(mo.group(1)), include_today=(mo.group(2) is None))
    elif (mo := _METRIC_PAT_DIST.match(m)) is not None:
        arr = dist_from_high_pct(tri_obs, adj_hi, int(mo.group(1)), shift_days=(0 if mo.group(2) else 1))
    elif (mo := _METRIC_PAT_BIAS.match(m)) is not None:
        arr = bias_pct(tri_obs, int(mo.group(1)))
    elif (mo := _METRIC_PAT_RET.match(m)) is not None:
        arr = pct_change(tri_obs, int(mo.group(1)))
    elif (mo := _METRIC_PAT_MA.match(m)) is not None:
        w = int(mo.group(1))
        ma = rolling_mean(tri_obs, w, min_valid=max(5, int(w * 0.85)))
        arr = (np.isfinite(tri_obs) & np.isfinite(ma) & (tri_obs >= ma)).astype(np.float64)
    elif (mo := _METRIC_PAT_MR_POS.match(m)) is not None:
        mr_info = market_margin_maintenance_proxy(panel, pos_win=int(mo.group(1)))
        arr = mr_info["hybrid_pos"]
    elif (mo := _METRIC_PAT_SHORT_CHG.match(m)) is not None:
        lag = int(mo.group(1))
        s_raw = panel.market_stats.get("sii_short_shares")
        if s_raw is None:
            raise ValueError("market_stats 缺少 sii_short_shares 序列；請傳入 extra_series 或先同步 market_stats")
        arr = s_raw - shift(s_raw, lag)
    elif m == "rev_yoy":
        arr = panel.rev_yoy
    elif m == "rev_mom":
        arr = panel.rev_mom
    elif m == "rev_cum_yoy":
        arr = panel.rev_cum_yoy
    elif m == "rev_accel":
        arr = panel.rev_accel.astype(np.float64)
    elif m == "rev_rec12":
        arr = panel.rev_rec12.astype(np.float64)
    elif m == "gross_margin":
        arr = panel.gm_q
    elif m == "op_margin":
        arr = panel.opm_q
    elif m == "gm_up":
        arr = panel.gm_up.astype(np.float64)
    elif m == "opm_up":
        arr = panel.opm_up.astype(np.float64)
    elif m == "roic":
        arr = panel.roic_q
    elif m == "f_score":
        arr = panel.f_score_q
    elif m == "avg_turnover_20d_m":
        arr = panel.avg_turnover_20d_m
    elif m == "month":
        arr = np.array([int(d[5:7]) for d in panel.dates], dtype=np.float64)
    elif m in panel.market_stats:
        arr = panel.market_stats[m]
    else:
        raise ValueError(
            f"不支援的宣告式指標 '{m}'；支援 vol_ratio_<N>d、dist_from_high_<N>d、bias_<N>d、ret_<N>d、"
            "above_ma_<N>d、market_mr_pos<N>、market_short_chg_<N>d、rev_yoy、rev_cum_yoy、op_margin、"
            "gross_margin、roic、f_score、month 或 extra_series 注入鍵。"
        )
    if cache is not None:
        cache[m] = arr
    return arr


def _infer_metric_base_unit(metric_name: str) -> str | None:
    """回傳內建宣告式指標之原生數值單位（對齊 VALID_UNITS 與 sources.py 實際入庫單位），供自動換算與防呆。"""
    m = metric_name.strip()
    if m == "avg_turnover_20d_m":
        return "million_twd"
    if m in ("sii_margin_amt", "otc_margin_amt"):
        return "thousand_twd"
    # TWSE MI_MARGN 融券/融資(交易單位) 與 TPEx margin/balance 入庫口徑皆為「張」（lots）
    if m in ("sii_short_shares", "sii_margin_shares", "otc_margin_shares") or _METRIC_PAT_SHORT_CHG.match(m):
        return "lots"
    if _METRIC_PAT_VOL.match(m):
        return "ratio"
    if _METRIC_PAT_MR_POS.match(m):
        return "rank_pct"
    if (
        _METRIC_PAT_DIST.match(m)
        or _METRIC_PAT_BIAS.match(m)
        or _METRIC_PAT_RET.match(m)
        or m in ("rev_yoy", "rev_mom", "rev_cum_yoy", "gross_margin", "op_margin", "roic")
    ):
        return "pct"
    if m == "month":
        return "month"
    if m == "f_score":
        return "points"
    if m in ("rev_accel", "rev_rec12", "gm_up", "opm_up") or _METRIC_PAT_MA.match(m):
        return "boolean"
    return None


def _unit_scale_factor(cond_unit: str, base_unit: str | None) -> float:
    """將條件單位換算為指標原生單位之乘數；不相容跨維度單位直接拋 ValueError。"""
    if not base_unit or cond_unit == base_unit:
        return 1.0
    money_to_m = {"million_twd": 1.0, "thousand_twd": 1e-3, "twd": 1e-6}
    if base_unit in money_to_m and cond_unit in money_to_m:
        return money_to_m[cond_unit] / money_to_m[base_unit]
    qty_to_shares = {"shares": 1.0, "lots": 1000.0}
    if base_unit in qty_to_shares and cond_unit in qty_to_shares:
        return qty_to_shares[cond_unit] / qty_to_shares[base_unit]
    equiv_groups = (
        {"pct", "rank_pct"},
        {"month", "count"},
        {"points", "count"},
        {"boolean", "count"},
    )
    if any(base_unit in grp and cond_unit in grp for grp in equiv_groups):
        return 1.0
    raise ValueError(
        f"條件單位 '{cond_unit}' 與指標原生單位 '{base_unit}' 不相容，請核對 ConditionSpec.unit 防止單位誤讀"
    )


def _apply_condition(arr: np.ndarray, cond: ConditionSpec) -> np.ndarray:
    op = cond.operator
    th = cond.threshold
    scale = _unit_scale_factor(cond.unit, _infer_metric_base_unit(cond.metric))
    if op == "in":
        vals = th if isinstance(th, (list, tuple, set)) else [th]
        scaled_vals = [float(v) * scale if isinstance(v, (int, float)) and not isinstance(v, bool) else v for v in vals]
        return np.isin(arr, scaled_vals)
    if op == "between":
        lo, hi = float(th[0]) * scale, float(th[1]) * scale
        return np.isfinite(arr) & (arr >= lo) & (arr <= hi)
    if op == "==":
        tv = float(1.0 if th is True else (0.0 if th is False else float(th) * scale))
        return np.isfinite(arr) & (arr == tv)
    if op == "!=":
        tv = float(1.0 if th is True else (0.0 if th is False else float(th) * scale))
        return np.isfinite(arr) & (arr != tv)
    tv = float(th) * scale
    if op == "<":
        return np.isfinite(arr) & (arr < tv)
    if op == "<=":
        return np.isfinite(arr) & (arr <= tv)
    if op == ">":
        return np.isfinite(arr) & (arr > tv)
    if op == ">=":
        return np.isfinite(arr) & (arr >= tv)
    raise ValueError(f"宣告式執行器不支援 operator='{op}'，請於 Python 端傳入布林矩陣呼叫 run_custom_signals()")


def run_declarative_spec(
    store: Store | None = None,
    spec_in: dict[str, Any] | CustomStrategySpec | None = None,
    *,
    panel: MarketPanel | None = None,
    extra_series: dict[str, np.ndarray] | None = None,
    public_only: bool = False,
    trial_ledger: Path | str | None = None,
    record_trial_entry: bool = False,
    n_boot: int = 3000,
) -> dict[str, Any]:
    """從 JSON/dict 宣告式規格直接執行全市場開放式回測（免寫臨時腳本，CLI 與 MCP 共用入口）。"""
    if spec_in is None:
        raise ValueError("必須提供 spec_in（dict 或 CustomStrategySpec）")
    spec = spec_in if isinstance(spec_in, CustomStrategySpec) else spec_from_dict(spec_in)
    if not spec.conditions:
        raise ValueError("宣告式回測至少需包含 1 條 conditions")

    if panel is None:
        st = store or Store(readonly=True)
        fund_metrics = {"rev_yoy", "rev_mom", "rev_cum_yoy", "rev_accel", "rev_rec12", "gross_margin", "op_margin", "gm_up", "opm_up", "roic", "f_score"}
        need_fund = any(c.metric.strip() in fund_metrics for c in (*spec.conditions, *spec.exit_conditions))
        panel = load_market_panel(
            st,
            start_date=spec.start_date,
            end_date=spec.end_date,
            public_only=public_only,
            include_ohlc=True,
            include_fundamentals=need_fund,
        )

    T, N = panel.close.shape
    cache: dict[str, np.ndarray] = {}
    combined = np.ones((T, N), dtype=bool)
    funnel_steps: list[tuple[str, np.ndarray]] = []
    for cond in spec.conditions:
        mat = _eval_metric_matrix(panel, cond, extra_series=extra_series, cache=cache)
        m_bool = _apply_condition(mat, cond)
        if m_bool.ndim == 1:
            m_bool = np.broadcast_to(m_bool[:, None], (T, N))
        combined = combined & m_bool
        funnel_steps.append((f"{cond.name} ({cond.operator} {cond.threshold} {UNIT_LABELS[cond.unit]})", m_bool))

    exit_mask: np.ndarray | None = None
    if spec.exit_conditions:
        exit_mask = np.zeros((T, N), dtype=bool)
        for ec in spec.exit_conditions:
            mat = _eval_metric_matrix(panel, ec, extra_series=extra_series, cache=cache)
            m_bool = _apply_condition(mat, ec)
            if m_bool.ndim == 1:
                m_bool = np.broadcast_to(m_bool[:, None], (T, N))
            exit_mask = exit_mask | m_bool

    if spec.exit_mode == "rebalance_weights":
        eff_mask = combined & (~exit_mask) if exit_mask is not None else combined
        if float(spec.min_avg_turnover_m) > 0.0:
            eff_mask = eff_mask & np.isfinite(panel.avg_turnover_20d_m) & (panel.avg_turnover_20d_m >= float(spec.min_avg_turnover_m))
        uni_mask = _universe_stock_mask(panel, spec)
        eff_mask = eff_mask & uni_mask[None, :]
        score_mat = panel.avg_turnover_20d_m if spec.slot_rank_by == "turnover_20d" else None
        tw = signal_to_weights(eff_mask, score=score_mat, top_n=spec.max_slots)
        return run_custom_weights(
            panel,
            tw,
            spec,
            funnel_steps=funnel_steps,
            trial_ledger=trial_ledger,
            record_trial_entry=record_trial_entry,
        )

    return run_custom_signals(
        panel,
        combined,
        spec,
        exit_mask=exit_mask,
        funnel_steps=funnel_steps,
        n_boot=n_boot,
        trial_ledger=trial_ledger,
        record_trial_entry=record_trial_entry,
    )
