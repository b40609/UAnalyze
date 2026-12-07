"""QuantConnect 免費網頁版 Cloud IDE 零倖存者偏差（PIT）交叉驗證腳本。

對齊 UAnalyze 美股實證報告（2026-12-07）：
- 2A-1 宏觀防守腿（MODE="macro_spy_vol18"）：SPY SMA200 × 18% 波動目標（1.0x，現金泊 SHY）
- 2A-2 宏觀雙動能（MODE="macro_dual_vol25"）：SPY/QQQ 雙動能（110D/220D）× 25% 波動目標（上限 1.5x）
- 2B-2 個股進攻腿（MODE="rot_stage2_top10"，預設）：全美股 PIT 宇宙（100% 含歷史已下市與併購股）
       月頻持有 Stage 2 趨勢模板 × RS 前 10 強等權，單檔上限 15% 內生降倉轉泊 SHY（無大盤 SMA200 雙重滯後）
- 雙引擎組合（MODE="blend_50_50"）：50% 2A-1 宏觀防守腿 ＋ 50% 2B-2 個股進攻腿

QuantConnect 免費網頁版官方規格與設計說明（2026-12-08 查證 quantconnect.com/pricing 與 docs）：
- 官方 Free Tier 配額（$0）：B-MICRO 回測節點 1 顆、單檔上限 32 KB、單次回測委託＋Insight 上限 10,000 筆、回測 Log 上限 10 KB。本腳本約 19 KB、月頻 21.9 年約 2,000～3,000 筆委託，全數落在免費配額內。
- 嚴格零前視與購買力防呆：每月首日開盤前 15 分鐘（BeforeMarketOpen，符合官方 MOO 需開盤前 >= 2 分鐘送出規範）以截至前一日收盤之歷史日 K 計算目標權重，
  先以 MarketOnOpenOrder 於開盤清倉退出標的釋放現金，再開盤後 1 分鐘（AfterMarketOpen +1m）依可用資金買進新標的，
  並預留 FREE_CASH_BUFFER = 0.01（1% 隔夜跳空購買力緩衝，直接套用於股數計算並同步設定 free_portfolio_value_percentage）及單邊 10 bps 固定滑價。
- 除權息還原採 DataNormalizationMode.ADJUSTED（官方標準向後比例還原），與本機均線及 52 週高低點口徑一致。
- 注意：macro_dual_vol25 模式之 1.5x 槓桿於 QuantConnect 預設未扣除固定 3.5% 借貸利息，跨平台對照時須扣除超額借貸成本。

免責聲明：本腳本僅供歷史公開市場資料之點時（Point-in-Time）量化方法論交叉驗證與研究對照，
不構成任何有價證券或 ETF 之投資建議或績效保證。
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

try:
    from AlgorithmImports import (
        ConstantSlippageModel,
        DataNormalizationMode,
        QCAlgorithm,
        Resolution,
    )

    _QC_AVAILABLE = True
except ImportError:  # 本機離線測試環境無 Lean 套件時安全降級，供單元測試驗證純計算函式
    _QC_AVAILABLE = False
    QCAlgorithm = object  # type: ignore[misc,assignment]
    ConstantSlippageModel = None  # type: ignore[assignment]
    DataNormalizationMode = None  # type: ignore[assignment]
    Resolution = None  # type: ignore[assignment]

# ── 使用者可切換參數（貼上 QuantConnect Cloud IDE 後僅需調整此區） ────────────

MODE = "rot_stage2_top10"  # "rot_stage2_top10" | "macro_spy_vol18" | "macro_dual_vol25" | "blend_50_50"
UNIVERSE_FILTER = "nasdaq_tech_top150"  # "nasdaq_tech_top150"（貼近 NDX∪SOX）| "us_large_top200"
START_YEAR, START_MONTH, START_DAY = 2005, 1, 3
END_YEAR, END_MONTH, END_DAY = 2026, 11, 27
INITIAL_CASH = 100_000

# 2B-2 個股進攻腿參數（對齊實證報告，零事後微調）
TOP_N = 10
MAX_SINGLE_WEIGHT = 0.15     # 單檔上限 15%；符合 Stage 2 檔數 < 7 時自動內生降倉轉泊 SHY
MIN_PRICE = 5.0
MIN_DOLLAR_VOL = 20_000_000  # 2,000 萬美元日均成交額（過濾低流動性雜訊）
COARSE_CAP = 350
FINE_CAP = 150               # 鎖定當期 PIT 前 150 大流動性科技／成長股（100% 含已下市股）
TECH_SECTOR_CODES = {311, 308}  # Morningstar：311=Technology, 308=Communication Services

# 2A 宏觀防守／雙動能參數（對齊實證報告）
VOL_TARGET_DEFENSE = 0.18
VOL_TARGET_DUAL = 0.25
DUAL_MAX_LEVERAGE = 1.50
VOL_FLOOR = 0.08
MACRO_REBAL_BAND = 0.10      # 10% 調倉緩衝帶，壓低無效換手與委託數
SLIPPAGE_BPS = 10.0          # 單邊 10 bps（0.001）摩擦成本
FREE_CASH_BUFFER = 0.01      # 1% 隔夜跳空購買力現金緩衝（實際套用於目標股數計算）


# ── 純計算核心（可於 QuantConnect 執行，亦可於本機 100% 離線單元測試） ────────

def _sma(xs: Sequence[float], win: int) -> float | None:
    if len(xs) < win or win <= 0:
        return None
    return sum(xs[-win:]) / win


def _realized_vol_ann(closes: Sequence[float], win: int = 20) -> float | None:
    if len(closes) < win + 1:
        return None
    rets: list[float] = []
    sub = closes[-(win + 1) :]
    for i in range(1, len(sub)):
        if sub[i - 1] <= 0.0:
            return None
        rets.append(sub[i] / sub[i - 1] - 1.0)
    m = sum(rets) / len(rets)
    var = sum((r - m) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(max(0.0, var)) * math.sqrt(252.0)


def evaluate_stage2_and_rs(closes: Sequence[float]) -> tuple[bool, float | None]:
    """檢驗單一標的截至 t-1 日收盤是否通過 Minervini Stage 2 模板並計算多期加權 RS 分數。

    條件（嚴格對齊實證報告）：
    1. 至少具備 252 個已結束交易日收盤價；
    2. Close > SMA50 > SMA150 > SMA200；
    3. SMA200 呈近 20 日上升（今日 SMA200 > 20 交易日前 SMA200）；
    4. 距 52 週（252 日）低點 >= +25%；
    5. 距 52 週（252 日）高點 <= -25%（不跌破高點逾 25%）。
    RS 分數 = 0.40×63D + 0.20×126D + 0.20×189D + 0.20×252D 累積報酬。
    """
    n = len(closes)
    if n < 252:
        return False, None
    c = float(closes[-1])
    if c <= 0.0 or any(float(x) <= 0.0 for x in closes[-252:]):
        return False, None

    sma50 = _sma(closes, 50)
    sma150 = _sma(closes, 150)
    sma200 = _sma(closes, 200)
    sma200_prev = _sma(closes[:-20], 200) if n >= 220 else None
    if sma50 is None or sma150 is None or sma200 is None or sma200_prev is None:
        return False, None

    win252 = closes[-252:]
    lo252 = min(win252)
    hi252 = max(win252)
    passed = (
        c > sma50 > sma150 > sma200 > sma200_prev
        and c >= lo252 * 1.25
        and c >= hi252 * 0.75
    )
    if not passed:
        return False, None

    r63 = c / closes[-64] - 1.0
    r126 = c / closes[-127] - 1.0
    r189 = c / closes[-190] - 1.0
    r252 = c / (closes[-253] if n >= 253 else closes[0]) - 1.0
    rs_score = 0.40 * r63 + 0.20 * r126 + 0.20 * r189 + 0.20 * r252
    return True, rs_score


def select_stage2_top_weights(
    candidates: dict[Any, Sequence[float]],
    *,
    top_n: int = TOP_N,
    max_single_weight: float = MAX_SINGLE_WEIGHT,
    budget: float = 1.0,
) -> tuple[dict[Any, float], float]:
    """依 Stage 2 模板與 RS 排序挑選前 top_n 強，回傳 (個股權重表, 內生剩餘現金/SHY 權重)。

    關鍵內生降倉機制：每檔權重上限為 min(budget / k, budget * max_single_weight)；
    當熊市符合 Stage 2 檔數縮減至 k < 7 檔時，自動將未用資金轉泊短債現金，無須外掛大盤開關。
    """
    scored: list[tuple[float, str, Any]] = []
    for sym, closes in candidates.items():
        ok, rs = evaluate_stage2_and_rs(closes)
        if ok and rs is not None and math.isfinite(rs):
            scored.append((rs, str(sym), sym))
    scored.sort(key=lambda x: (-x[0], x[1]))
    picks = [x[2] for x in scored[:top_n]]
    if not picks or budget <= 0.0:
        return {}, max(0.0, budget)

    w_each = min(budget / len(picks), budget * max_single_weight)
    weights = {sym: w_each for sym in picks}
    used = w_each * len(picks)
    cash_rem = max(0.0, budget - used)
    return weights, cash_rem


def compute_macro_weights(
    mode: str,
    spy_closes: Sequence[float],
    qqq_closes: Sequence[float],
    shy_closes: Sequence[float],
    *,
    budget: float = 1.0,
) -> dict[str, float]:
    """計算宏觀腿目標權重（回傳 'SPY' / 'QQQ' / 'SHY' 權重字典，總和 <= budget × 1.5）。"""
    if budget <= 0.0 or len(spy_closes) < 221:
        return {"SHY": max(0.0, budget)}

    if mode == "macro_spy_vol18":
        sma200 = _sma(spy_closes, 200)
        rv20 = _realized_vol_ann(spy_closes, 20)
        if sma200 is None or rv20 is None or spy_closes[-1] <= sma200:
            return {"SHY": budget}
        w_eq = min(1.0, VOL_TARGET_DEFENSE / max(VOL_FLOOR, rv20)) * budget
        return {"SPY": w_eq, "SHY": max(0.0, budget - w_eq)}

    if mode == "macro_dual_vol25":
        if len(qqq_closes) < 221 or len(shy_closes) < 221:
            return {"SHY": budget}

        def _mom(xs: Sequence[float]) -> float:
            return 0.5 * (xs[-1] / xs[-111] - 1.0) + 0.5 * (xs[-1] / xs[-221] - 1.0)

        m_spy, m_qqq, m_shy = _mom(spy_closes), _mom(qqq_closes), _mom(shy_closes)
        pick_sym = "QQQ" if m_qqq > m_spy else "SPY"
        pick_xs = qqq_closes if pick_sym == "QQQ" else spy_closes
        pick_m = m_qqq if pick_sym == "QQQ" else m_spy
        sma200 = _sma(pick_xs, 200)
        rv20 = _realized_vol_ann(pick_xs, 20)
        if sma200 is None or rv20 is None or pick_xs[-1] <= sma200 or pick_m <= m_shy:
            return {"SHY": budget}
        w_eq = min(DUAL_MAX_LEVERAGE, VOL_TARGET_DUAL / max(VOL_FLOOR, rv20)) * budget
        out = {pick_sym: w_eq}
        if w_eq < budget:
            out["SHY"] = budget - w_eq
        return out

    return {"SHY": budget}


# ── QuantConnect QCAlgorithm 實作 ─────────────────────────────────────────────

class UAnalyzeDualEnginePITAlgorithm(QCAlgorithm):  # type: ignore[misc]
    """QuantConnect 免費網頁版即貼即跑之無倖存者偏差雙引擎實證演算法。"""

    def initialize(self) -> None:
        self.set_start_date(START_YEAR, START_MONTH, START_DAY)
        self.set_end_date(END_YEAR, END_MONTH, END_DAY)
        self.set_cash(INITIAL_CASH)

        # 統一使用比例除權息與分割還原口徑（ADJUSTED，確保百分比報酬與均線與本機一致）並設 1% 隔夜跳空購買力緩衝
        self.universe_settings.resolution = Resolution.DAILY
        self.universe_settings.data_normalization_mode = DataNormalizationMode.ADJUSTED
        self.settings.free_portfolio_value_percentage = FREE_CASH_BUFFER
        self.set_security_initializer(self._init_security)

        self.spy = self.add_equity("SPY", Resolution.DAILY).symbol
        self.qqq = self.add_equity("QQQ", Resolution.DAILY).symbol
        self.shy = self.add_equity("SHY", Resolution.DAILY).symbol
        self.set_benchmark(self.qqq if MODE == "rot_stage2_top10" else self.spy)

        self._active_universe: list[Any] = []
        self._last_macro_weights: dict[str, float] = {}
        self._pending_targets: dict[Any, float] = {}
        self._order_count = 0

        if MODE in ("rot_stage2_top10", "blend_50_50"):
            self.add_universe(self._coarse_filter, self._fine_filter)

        # 兩段式嚴格零前視調倉：
        # 1) 開盤前 15 分鐘：僅用 <= t-1 收盤歷史決定目標權重，並以 MarketOnOpenOrder 先賣出退場部位釋放購買力
        # 2) 開盤後 1 分鐘：待開盤賣單成交入帳後，再對增倉／新進部位送出買單，杜絕滿倉換股購買力拒單
        self.schedule.on(
            self.date_rules.month_start(self.spy),
            self.time_rules.before_market_open(self.spy, 15),
            self._prepare_and_sell_exits,
        )
        self.schedule.on(
            self.date_rules.month_start(self.spy),
            self.time_rules.after_market_open(self.spy, 1),
            self._execute_target_buys,
        )

    def _init_security(self, security: Any) -> None:
        security.set_data_normalization_mode(DataNormalizationMode.ADJUSTED)
        security.set_slippage_model(ConstantSlippageModel(SLIPPAGE_BPS / 10_000.0))

    def _coarse_filter(self, coarse: Any) -> list[Any]:
        # 只在每月上旬（1～7 日）重新更新 PIT 宇宙名單，大幅節省免費雲端回測運算時間
        if self.time.day > 7 and self._active_universe:
            return self._active_universe
        liquid = [
            c
            for c in coarse
            if c.has_fundamental_data and c.price >= MIN_PRICE and c.dollar_volume >= MIN_DOLLAR_VOL
        ]
        liquid.sort(key=lambda c: c.dollar_volume, reverse=True)
        return [c.symbol for c in liquid[:COARSE_CAP]]

    def _fine_filter(self, fine: Any) -> list[Any]:
        filtered = []
        for f in fine:
            if f.market_cap <= 0:
                continue
            if UNIVERSE_FILTER == "nasdaq_tech_top150":
                exch = str(getattr(f.security_reference, "exchange_id", "") or "")
                sector = int(getattr(f.asset_classification, "morningstar_sector_code", 0) or 0)
                if exch != "NAS" and sector not in TECH_SECTOR_CODES:
                    continue
            filtered.append(f)
        filtered.sort(key=lambda f: f.market_cap, reverse=True)
        cap = FINE_CAP if UNIVERSE_FILTER == "nasdaq_tech_top150" else 200
        self._active_universe = [f.symbol for f in filtered[:cap]]
        return self._active_universe

    def _extract_closes(self, history_df: Any, symbol: Any) -> list[float]:
        if history_df is None or history_df.empty:
            return []
        try:
            if symbol in history_df.index.get_level_values(0):
                ser = history_df.loc[symbol]["close"].dropna()
                return [float(x) for x in ser.tolist()]
        except (KeyError, ValueError, TypeError):
            return []
        return []

    def _prepare_and_sell_exits(self) -> None:
        """開盤前 15 分鐘：僅用 <= t-1 已收盤資料計算目標權重，並以開盤市價單先清倉或下調超配權重釋放現金。"""
        if self.is_warming_up:
            return

        macro_budget = 0.0
        stock_budget = 0.0
        macro_mode = "macro_spy_vol18"
        if MODE == "rot_stage2_top10":
            stock_budget = 1.0
        elif MODE == "macro_spy_vol18":
            macro_budget = 1.0
            macro_mode = "macro_spy_vol18"
        elif MODE == "macro_dual_vol25":
            macro_budget = 1.0
            macro_mode = "macro_dual_vol25"
        elif MODE == "blend_50_50":
            macro_budget = 0.50
            stock_budget = 0.50
            macro_mode = "macro_spy_vol18"

        target_weights: dict[Any, float] = {}
        shy_weight = 0.0

        # 1. 計算宏觀腿目標權重（套用 10% 緩衝帶防止碎單）
        if macro_budget > 0.0:
            m_hist = self.history([self.spy, self.qqq, self.shy], 235, Resolution.DAILY)
            m_raw = compute_macro_weights(
                macro_mode,
                self._extract_closes(m_hist, self.spy),
                self._extract_closes(m_hist, self.qqq),
                self._extract_closes(m_hist, self.shy),
                budget=macro_budget,
            )
            if self._last_macro_weights:
                max_diff = max(
                    abs(m_raw.get(k, 0.0) - self._last_macro_weights.get(k, 0.0))
                    for k in ("SPY", "QQQ", "SHY")
                )
                if max_diff < MACRO_REBAL_BAND * macro_budget:
                    m_raw = dict(self._last_macro_weights)
            self._last_macro_weights = dict(m_raw)
            sym_map = {"SPY": self.spy, "QQQ": self.qqq}
            for k, w in m_raw.items():
                if k == "SHY":
                    shy_weight += w
                elif w > 0.0:
                    target_weights[sym_map[k]] = target_weights.get(sym_map[k], 0.0) + w

        # 2. 計算個股進攻腿目標權重（PIT Stage 2 × RS Top-10，單檔上限 15% 內生降倉）
        if stock_budget > 0.0 and self._active_universe:
            s_hist = self.history(self._active_universe, 260, Resolution.DAILY)
            cands = {
                sym: self._extract_closes(s_hist, sym)
                for sym in self._active_universe
            }
            stock_w, cash_rem = select_stage2_top_weights(
                cands,
                top_n=TOP_N,
                max_single_weight=MAX_SINGLE_WEIGHT,
                budget=stock_budget,
            )
            for sym, w in stock_w.items():
                target_weights[sym] = target_weights.get(sym, 0.0) + w
            shy_weight += cash_rem
        elif stock_budget > 0.0:
            shy_weight += stock_budget

        if shy_weight > 0.02:
            target_weights[self.shy] = target_weights.get(self.shy, 0.0) + shy_weight

        self._pending_targets = target_weights

        # 3. 階段一（開盤市價單）：先清倉退場標的並下調超配權重，確保開盤即時釋放購買力
        total_val = float(self.portfolio.total_portfolio_value)
        if total_val <= 0.0:
            return

        for sym, holding in list(self.portfolio.items()):
            if not holding.invested:
                continue
            qty = int(holding.quantity)
            if qty == 0:
                continue
            if sym not in target_weights:
                self.market_on_open_order(sym, -qty)
                self._order_count += 1
            else:
                sec = self.securities.get(sym)
                if sec is None or sec.price <= 0.0:
                    continue
                cur_val = float(holding.holdings_value)
                tgt_val = total_val * (1.0 - FREE_CASH_BUFFER) * target_weights[sym]
                if cur_val - tgt_val >= total_val * 0.015:
                    sell_qty = int((tgt_val - cur_val) / float(sec.price))
                    if sell_qty < 0:
                        self.market_on_open_order(sym, sell_qty)
                        self._order_count += 1

    def _execute_target_buys(self) -> None:
        """開盤後 1 分鐘：待開盤清倉單成交釋放購買力後，再對目標名單增倉／新進部位送出買單。"""
        if self.is_warming_up or not self._pending_targets:
            return
        targets = self._pending_targets
        self._pending_targets = {}

        total_val = float(self.portfolio.total_portfolio_value)
        if total_val <= 0.0:
            return

        for sym, w in targets.items():
            sec = self.securities.get(sym)
            if sec is None or sec.price <= 0.0:
                continue
            cur_val = float(self.portfolio[sym].holdings_value) if sym in self.portfolio else 0.0
            tgt_val = total_val * (1.0 - FREE_CASH_BUFFER) * w
            diff_val = tgt_val - cur_val
            if diff_val < total_val * 0.015:
                continue
            buy_qty = int(diff_val / float(sec.price))
            if buy_qty > 0:
                self.market_order(sym, buy_qty)
                self._order_count += 1

    def on_end_of_algorithm(self) -> None:
        self.debug(
            f"UAnalyze PIT 交叉驗證完成 | MODE={MODE} | UNIVERSE={UNIVERSE_FILTER} | 總委託筆數={self._order_count}"
        )
