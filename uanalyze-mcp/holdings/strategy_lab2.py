"""策略實證第二輪：修正版大師規則、年頻持有、月頻策略與正 2 擇時，加上 StepM／PBO／Deflated Sharpe 的多重比較控制。

為什麼有這支（2026-11-29）
- 首輪（strategy_lab，2026-11-28）21 組具名策略只有 2 組扣費後年化高於含息 0050，Bonferroni 校正後 0 組顯著。
  唯讀調研（private/competitors/guru_oss_overfit_20261129.md）指出兩件事：有 4 組規則明顯偏離原著；
  648 組網格彼此高度相關，Bonferroni 過度保守，該換成能處理相關性的方法。
- 這一輪做三件事，而且「先登記、後計算」：
  1. 新試驗 16 組（全部新 ID，舊定義不動）：
     季頻修正版 4 組（M1b、M2b、M3b、M11b）、年頻持有 3 組（M2c、M7b、M11c）、
     月頻 7 組（M10 月頻版、調研報告第 4 節的 #1～#5、#7 正 2 擇時：0050 還原收盤對自身 200 日線）、滾動挑選流程 2 組。
  2. 多重比較把首輪 671 組一起算進來：季頻族與月頻族各做一次 Romano-Wolf StepM（各用 2.5%，合計整族錯誤率 5%），
     另算 CSCV 的 PBO、依報酬相關性估有效試驗數的 Deflated Sharpe、最短績效紀錄長度與打亂代號安慰劑。
  3. 通過標準在看到結果前寫進試驗帳本與事前登記檔（見 PREREG_CRITERIA）；通過的策略才有資格另開路線 C v2 紙上帳本。

口徑
- 季頻族：沿用首輪（法定財報截止日後首個交易日進場、等權、每季照扣完整進出成本 0.685%）。
  年頻持有只在年報季（Q4，3/31 後）換股，買進持有 4 季，成本只在換股那一季扣一次。
- 月頻族：月營收申報期限日（每月 10 日，遇假日順延到下一個交易日）的下一個交易日收盤算訊號，再下一個交易日收盤成交
  （訊號日與成交日分開，避免用同一個收盤價又算訊號又成交）；持有到下個月的成交日。
  訊號用還原價（均線、新高、動能不受除權息缺口干擾）；母體與首輪相同（收盤 >= 15 元、20 日均成交金額 >= 1,000 萬元）。
  成本依實際換手計算：買進 0.1925%（手續費 0.1425% + 滑價 0.05%）、賣出 0.4925%（手續費 + 證交稅 0.3% + 滑價 0.05%），
  合計與首輪的 0.685% 相同；另列「每月照扣完整 0.685%」的保守口徑。
- 正 2 擇時：0050 還原收盤對自己的 200 個交易日均線，訊號隔一個交易日收盤成交，每次切換扣單邊 0.25%（與路線 A 相同），空手報酬以 0 計。
  本機加權指數表只有換股月份的資料、算不出 200 日線，所以用 0050（正 2 追蹤的是台灣 50 指數的每日 2 倍）代替加權指數。
- 基準：含息 0050 與正 2 在同一組日期買進持有，不扣成本。

限制
- 全市場歷史季報沒有現金、有息負債、固定資產、折舊攤銷與現金流量，所以神奇公式的企業價值與趨勢價值的兩個因子只能近似
  （各策略說明寫明略過什麼）。
- 本檔的月頻主流程（第二輪原口徑）沒有建模漲跌停買不到、賣不掉；月頻策略檔數少（10 檔上下）時單一個股影響大，沒有估算策略容量。
  跨家複審（2026-11-29）指出這個假設把月頻報酬墊高很多，所以第 2.1 輪（holdings/strategy_lab21.py）改用「成交可行性口徑」
  重新事前登記：成交日收盤漲停買不到、跌停賣不掉順延、停損隔日成交。相關引擎（feasible_period、simulate_monthly_feasible、
  timing_series 的 feasible 參數、bench_series 的缺價回補）放在本檔，全部是選用參數，預設值就是第二輪原口徑，舊 ID 的結果不變。
- 產業分類用目前的分類（與首輪相同），金融業排除有輕微的事後資訊。
- 歷史統計不代表未來表現，不構成任何投資建議。

用法（在 uanalyze-mcp 資料夾）
  python -X utf8 -m holdings.strategy_lab2 --register        只做事前登記（寫試驗帳本與登記檔，不計算）
  python -X utf8 -m holdings.strategy_lab2 --run             跑第二輪實證（會先確認已登記），報告寫到 private/research/
  python -X utf8 -m holdings.strategy_lab2 --run --no-ledger 不記帳本（離線檢查用）
"""
from __future__ import annotations

import argparse
import array
import bisect
import datetime as dt
import hashlib
import json
import math
import random
import statistics
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import strategy_lab as sl
from .crash import adjusted_return
from .factor_lab import (
    BENCHMARK_ETF_CODE,
    DEFAULT_ROUNDTRIP_COST_PCT,
    MIN_ENTRY_PRICE,
    WF_PARAM_SCALES,
    _clean_code,
    _walk_forward_for_strategy,
    quarter_statutory_deadline,
    resolve_post_deadline_trading_day,
)
from .portfolio import PRIVATE
from .stat_guard import (
    DEFAULT_SEED,
    deflated_sharpe_ratio,
    effective_number_of_trials,
    mcpt_return_permutation,
    min_track_record_length,
    pbo_cscv,
    quantile_r7,
    romano_wolf_stepm,
    sample_moments,
    shuffled_label_placebo,
    student_t_one_sided_p,
    walk_forward_efficiency,
)
from .store import Store, plausible_adj_factor
from .trial_ledger import (
    default_ledger_path,
    params_hash,
    record_trials_once,
    summarize_trials,
)

ROUND_ID = "r2_20261129"
PREREG_KIND = "strategy_lab_prereg"     # 登記通過標準用；不算進策略試驗數
REPORT_DIR = PRIVATE / "research"
BUY_COST_PCT = 0.1925                   # 手續費 0.1425% + 滑價 0.05%
SELL_COST_PCT = 0.4925                  # 手續費 0.1425% + 證交稅 0.3% + 滑價 0.05%
ETF_ONE_WAY_COST_PCT = 0.25             # 正 2 擇時每次切換的單邊成本（與 paper_runner 路線 A 的 25 bps 相同）
MONTH_ROT_TRAIN = 12                    # 月頻滾動挑選：用過去幾個月的成績挑
WF_M_TRAIN, WF_M_TEST = 36, 12          # 月頻 ±20% 滾動驗證：訓練 36 個月、測試 12 個月
ALPHA_FAMILY = 0.05
ALPHA_PER_FAMILY = 0.025                # 季頻族、月頻族各用一半
STEPM_BOOT = 2000
PLACEBO_PERM = 200
PBO_SPLITS_Q, PBO_SPLITS_M = 8, 10
PBO_MAX_LAG_Q, PBO_MAX_LAG_M = 4, 12      # PBO 只收起算點不晚於該族最早起算點一年的策略
DSR_MIN = 0.95
PBO_MAX = 0.5
PLACEBO_P_MAX = 0.05
WF_OK_STATUS = ("pass", "oos_not_significant")
MA_TIMING = 200
# 成交可行性口徑（第 2.1 輪）：收盤相對前一筆收盤（還原價，等同對除權息參考價）漲跌幅達門檻就視為鎖漲停／鎖跌停。
# 台股漲跌幅上限 2015-06-01 起由 7% 放寬到 10%；因升降單位取整，鎖住時實際漲跌幅略低於上限，所以門檻取 9.5% 與 6.5%。
LIMIT_SWITCH_DAY = "2015-06-01"
LIMIT_PCT_NEW, LIMIT_PCT_OLD = 9.5, 6.5
LEV2_LIMIT_MULT = 2.0                   # 正 2 的漲跌幅上限為標的指數的 2 倍（依本機還原日報酬極值 ±20% 推定，官方條文未逐字核對）
DISCLAIMER = (
    "客觀免責聲明：本實證只用已公告的歷史財報、月營收與收盤價計算，報酬已扣交易成本；"
    "歷史統計不代表未來表現，不構成任何有價證券或 ETF 的投資建議。"
)

SRC_FINLAB_REVHIGH = "FinLab〈營收創新高選股〉finlab.finance/blog/revenue-new-high-stock-selection（2026-11-29 讀取）"
SRC_FINLAB_NEWHIGH = "FinLab〈創新高策略實測〉finlab.finance/blog/new-high-strategy（2026-11-29 讀取）"
SRC_FINLAB_REVSIG = "FinLab〈月營收進階訊號回測〉finlab.finance/blog/monthly-revenue-signals-backtest（2026-11-29 讀取）"
SRC_FINLAB_4F = "FinLab 公開策略〈四因子選股〉finlab.finance/strategies/multi-factor-stock-selection-beat-0050（2026-11-29 讀取）"
SRC_HOMUCHEN = "homuchen〈AI 選股實測〉homuchen.com/posts/ai-stock-picking-taiwan-backtest/（2026-11-29 讀取）"
SRC_GAYED = ("Gayed & Bilello（2016）Leverage for the Long Run；規則引自 cxoadvisory.com/?p=28316 的摘要（2026-11-29 讀取）："
             "指數收在 200 日均線之上持有槓桿部位、之下換成短期公債")
COMMON_DEV = "本實驗室統一口徑：母體為收盤 >= 15 元且 20 日均成交金額 >= 1,000 萬元、訊號用還原價、訊號日隔一個交易日收盤成交、成本含滑價"

MONTHLY_META: dict[str, dict[str, Any]] = {
    "M10m_tw_revenue_high_monthly": {
        "family": "月頻", "name": "台股月營收創新高動能（月頻版）", "top_n": None, "stop_pct": None,
        "desc": "規則同首輪 M10（最新可得月營收為近 12 個月新高、近 3 個月月營收年增平均 >= 20%、近四季 EPS 為正、金融業除外），"
                "改成每月換股、命中者全部等權",
        "source": "首輪 M10 的月頻版；月營收是月頻訊號，調研報告 1.2 節建議補月頻口徑",
    },
    "N1_rev_momentum_newhigh_first": {
        "family": "月頻", "name": "營收創新高優先的月營收動能", "top_n": 10, "stop_pct": 10.0,
        "desc": "候選：收盤同時站上 20、60、120 日均線，且近 3 個月平均營收高於近 12 個月平均營收；"
                "排序：單月營收創 12 個月新高的非金融普通股排前面，同組內依近 5 日平均日漲跌幅由高到低；取前 10 檔等權；"
                "每月換股，單檔自進場價下跌 10%（收盤判定）就在當日收盤出場、其餘時間持有現金",
        "source": SRC_FINLAB_REVHIGH,
        "deviation": COMMON_DEV + "；來源沒有流動性門檻、停損由回測引擎隔日執行",
    },
    "N2_price_newhigh_rev_confirm": {
        "family": "月頻", "name": "股價創新高加營收確認", "top_n": 10, "stop_pct": None,
        "desc": "收盤創近 20 日新高、近 3 個月平均營收創 12 個月新高、月營收年增 > 10%、RSI(14) > 50、20 日均量 > 300 張；"
                "依月營收年增由高到低取前 10 檔，單檔上限 12%（不足 9 檔時其餘留現金），每月換股",
        "source": SRC_FINLAB_NEWHIGH,
        "deviation": COMMON_DEV + "；來源跟著月營收公布日換股，這裡統一在月頻成交日換股",
    },
    "N3_revenue_surprise": {
        "family": "月頻", "name": "營收驚喜", "top_n": 30, "stop_pct": None,
        "desc": "營收驚喜 =（本月營收 − 去年同月營收）減去「前 24 個月同一差額」的平均，再除以其標準差；"
                "非金融普通股、20 日均成交金額 >= 2,000 萬元，依分數取前 30 檔等權，每月換股，不設停損",
        "source": SRC_FINLAB_REVSIG + "；原始概念為 Jegadeesh & Livnat（2006）",
        "deviation": COMMON_DEV,
    },
    "N4_near_52w_high": {
        "family": "月頻", "name": "接近 52 週高點", "top_n": 30, "stop_pct": None,
        "desc": "分數 = 收盤 ÷ 過去 250 個交易日最高收盤（還原價），越接近 1 越高；取前 30 檔等權，每月換股"
                "（同分時 20 日均成交金額大者優先）",
        "source": SRC_HOMUCHEN + "；原始概念為 George & Hwang（2004）",
        "deviation": COMMON_DEV + "；來源以隔日開盤價成交、成本 0.585%，同分的排序方式來源未說明",
    },
    "N5_rev_pool_four_factor": {
        "family": "月頻", "name": "營收池四因子", "top_n": 40, "stop_pct": None,
        "desc": "選股池：月營收年增連續 3 個月為正，且最新一個月介於 10% 到 150%；池內對月營收年增、60 日動能、近四季 ROE、"
                "60 日低波動四項百分位相加（缺值以 0 計），取前 40 檔，依分數平方加權，每月換股",
        "source": SRC_FINLAB_4F,
        "deviation": COMMON_DEV + "；來源用月底值、次月 14 日換股，這裡統一用月頻訊號日的值",
    },
    "T7_00631l_ma200_timing": {
        "family": "月頻", "name": "正 2 擇時（0050 還原收盤對自身 200 日線）", "top_n": None, "stop_pct": None,
        "desc": "0050 還原收盤高於自己的 200 個交易日均線時持有正 2（00631L），否則空手（報酬以 0 計）；"
                "訊號隔一個交易日收盤成交，每次切換扣單邊 0.25%",
        "source": SRC_GAYED,
        "deviation": "來源用 S&P 500 含息指數與短期公債、不計切換成本；本機加權指數日資料不完整，改用 0050 還原收盤"
                     "（正 2 追蹤的是台灣 50 指數）",
    },
}
MONTHLY_ORDER: tuple[str, ...] = tuple(MONTHLY_META)
MONTHLY_STOCK: tuple[str, ...] = tuple(s for s in MONTHLY_ORDER if not s.startswith("T7"))
TIMING_ID = "T7_00631l_ma200_timing"
WF_FLOW_Q = "WF_named_rotation_r2"
WF_FLOW_M = "WF_monthly_rotation"

PREREG_CRITERIA: dict[str, Any] = {
    "round": ROUND_ID,
    "criteria_version": 1,
    "benchmark": "含息 0050（同一組日期買進持有、不扣成本）",
    "pass_rule": "第二輪的新策略要以下 6 項全部成立才算通過；通過者才有資格另開路線 C v2 紙上帳本",
    "c1_full_sample": "全期扣費後年化報酬 − 同期含息 0050 年化報酬 > 0",
    "c2_rolling_oos": ("±20% 參數滾動重選的樣本外檢驗（季頻訓練 12 季測試 4 季、月頻訓練 36 個月測試 12 個月）"
                       "狀態為 pass 或 oos_not_significant：折數 >= 3、樣本內夏普 >= 0.25、樣本外對 0050 的扣費淨超額平均 > 0、"
                       "樣本外成交筆數 >= 30（選股策略算持股檔數、正 2 擇時算切換次數）、樣本外效率 >= 0.5"
                       "（顯著性改由 c3 的 StepM 判定）"),
    "c3_stepm": (f"Romano-Wolf StepM（平穩區塊自助 {STEPM_BOOT} 次、平均區塊 = 期數的立方根、亂數種子 {DEFAULT_SEED}）在所屬族"
                 f"以 {ALPHA_PER_FAMILY} 拒絕「平均超額 <= 0」。季頻族 = 首輪 21 組具名 + 648 組網格 + 2 組滾動流程 + 本輪季頻 7 組與"
                 f"季頻滾動流程；月頻族 = 本輪月頻 7 組與月頻滾動流程；兩族合計整族錯誤率 {ALPHA_FAMILY}"),
    "c4_deflated_sharpe": (f"對 0050 超額報酬的 Deflated Sharpe >= {DSR_MIN}；試驗數 = 季頻族與月頻族各自依報酬相關性估的有效試驗數"
                           "（平均相關法與參與比取大者）相加；夏普的橫斷面標準差用全部試驗的年化值合併估計"),
    "c5_pbo": (f"所屬族的 CSCV 回測過擬合機率 PBO < {PBO_MAX}（季頻切 {PBO_SPLITS_Q} 段、月頻切 {PBO_SPLITS_M} 段，績效指標為超額報酬的夏普；"
               "矩陣只收起算點不晚於該族最早起算點一年的策略、不含滾動挑選流程，裁到共同期間；算不出來視為未過）"),
    "c6_placebo": (f"選股策略：打亂代號安慰劑 {PLACEBO_PERM} 次的 p 值 <= {PLACEBO_P_MAX}；"
                   "正 2 擇時：固定部位、區塊置換報酬的置換檢定 p 值 <= 0.05"),
    "also_reported_not_gating": "是否扣費後年化高於同期正 2（00631L）、最短績效紀錄長度 MinTRL、t 值是否 >= 3.0",
    "costs": {"quarterly_roundtrip_pct": DEFAULT_ROUNDTRIP_COST_PCT, "monthly_buy_pct": BUY_COST_PCT,
              "monthly_sell_pct": SELL_COST_PCT, "etf_one_way_pct": ETF_ONE_WAY_COST_PCT},
}


# ── 一、事前登記 ─────────────────────────────────────────────────────────────

def ledger_items_r2() -> list[tuple[str, dict[str, Any]]]:
    """第二輪 16 組新試驗（策略 ID 與完整規則文字、參數）；規則改任何一個字就是新的一筆試驗。"""
    items: list[tuple[str, dict[str, Any]]] = []
    for s in sl.R2_QUARTERLY + sl.R2_ANNUAL:
        m = sl.NAMED_META_R2[s]
        items.append((s, {"rule": m["desc"], "scale": 1.0, "liq_min_k": sl.LIQ_MIN_VALUE_K, "hold": m["hold"],
                          "base": m.get("base"), "cost": "roundtrip_per_rebalance"}))
    for s in MONTHLY_ORDER:
        m = MONTHLY_META[s]
        items.append((s, {"rule": m["desc"], "scale": 1.0, "liq_min_k": sl.LIQ_MIN_VALUE_K, "hold": "1M",
                          "top_n": m["top_n"], "stop_pct": m["stop_pct"], "cost": "turnover_buy_sell",
                          "ma_days": MA_TIMING if s == TIMING_ID else None}))
    items.append((WF_FLOW_Q, {"train_quarters": sl.TRAIN_QUARTERS, "objective": "mean_excess_vs_0050_net",
                              "min_avg_picks": sl.MIN_TRAIN_AVG_PICKS, "pool": "NAMED_v1+R2_quarterly+R2_annual"}))
    items.append((WF_FLOW_M, {"train_months": MONTH_ROT_TRAIN, "objective": "mean_excess_vs_0050_net",
                              "min_avg_picks": 1.0, "pool": "MONTHLY_v1"}))
    return items


def prereg_document() -> dict[str, Any]:
    trials = {sid: p for sid, p in ledger_items_r2()}
    body = {"criteria": PREREG_CRITERIA, "trials": trials}
    return {**body, "prereg_hash": hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()}


def register_round2(
    *,
    trial_ledger: Path | str,
    data_fingerprint: str = "",
    prereg_dir: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """把本輪新試驗與通過標準寫進試驗帳本（只增不減），並把完整登記內容存成不覆寫的登記檔。重複執行不會重複記。"""
    doc = prereg_document()
    added = record_trials_once(ledger_items_r2(), kind=sl.LEDGER_KIND, data_fingerprint=data_fingerprint,
                               path=trial_ledger, now=now)
    crit = record_trials_once([(f"PREREG_{ROUND_ID}", {"prereg_hash": doc["prereg_hash"]})], kind=PREREG_KIND,
                              data_fingerprint=data_fingerprint, path=trial_ledger, now=now)
    out: dict[str, Any] = {"prereg_hash": doc["prereg_hash"], "trials_added": added["added"],
                           "trials_existing": added["skipped_existing"], "criteria_added": crit["added"],
                           "summary": summarize_trials(kind=sl.LEDGER_KIND, path=trial_ledger)}
    if prereg_dir is not None:
        prereg_dir.mkdir(parents=True, exist_ok=True)
        f = prereg_dir / f"strategy_lab_{ROUND_ID}_prereg_{doc['prereg_hash'][:12]}.json"
        if not f.exists():  # 同一份內容只寫一次；內容變了雜湊就不同，會是另一個檔
            f.write_text(json.dumps({**doc, "registered_at": (now or dt.datetime.now()).isoformat(timespec="seconds"),
                                     "data_fingerprint": data_fingerprint, "disclaimer": DISCLAIMER},
                                    ensure_ascii=False, indent=1), encoding="utf-8")
        out["prereg_file"] = str(f)
    return out


# ── 二、統計小工具 ───────────────────────────────────────────────────────────

def _ann_pct(rets: list[float], per_year: float) -> float | None:
    if not rets:
        return None
    g = 1.0
    for r in rets:
        g *= 1.0 + r / 100.0
    if g <= 0:
        return -100.0
    return round((g ** (per_year / len(rets)) - 1.0) * 100.0, 2)


def _sharpe_ann(rets: list[float], per_year: float) -> float | None:
    if len(rets) < 3:
        return None
    sd = statistics.stdev(rets)
    return round(statistics.fmean(rets) / sd * math.sqrt(per_year), 3) if sd > 0 else None


def period_stats(
    net: list[float | None],
    bench: list[float | None],
    *,
    per_year: float,
    labels: list[str] | None = None,
    bench2: list[float | None] | None = None,
) -> dict[str, Any]:
    """任意頻率的扣費淨報酬對基準統計（net 或基準缺值的期別整期剔除）。欄位名稱沿用 strategy_lab.series_stats。"""
    idx = [i for i in range(len(net)) if net[i] is not None and bench[i] is not None]
    r = [float(net[i]) for i in idx]      # type: ignore[arg-type]
    b = [float(bench[i]) for i in idx]    # type: ignore[arg-type]
    ex = [x - y for x, y in zip(r, b, strict=True)]
    n = len(ex)
    out: dict[str, Any] = {
        "n_periods": n,
        "first_period": labels[idx[0]] if (labels and idx) else None,
        "last_period": labels[idx[-1]] if (labels and idx) else None,
        "ann_net_pct": _ann_pct(r, per_year),
        "ann_0050_pct": _ann_pct(b, per_year),
        "mean_excess_pct": round(statistics.fmean(ex), 4) if ex else None,
        "hit_rate_vs_0050_pct": round(sum(1 for x in ex if x > 0) / n * 100.0, 1) if n else None,
        "max_drawdown_pct": sl._max_drawdown_pct(r),
        "max_drawdown_0050_pct": sl._max_drawdown_pct(b),
        "sharpe": _sharpe_ann(r, per_year),
        "sharpe_0050": _sharpe_ann(b, per_year),
    }
    out["ann_excess_pct"] = (round(out["ann_net_pct"] - out["ann_0050_pct"], 2)
                             if (out["ann_net_pct"] is not None and out["ann_0050_pct"] is not None) else None)
    if n >= 3 and statistics.stdev(ex) > 0:
        t = statistics.fmean(ex) / (statistics.stdev(ex) / math.sqrt(n))
        out["t_stat"] = round(t, 3)
        out["p_one_sided"] = float(f"{student_t_one_sided_p(t, n - 1):.4g}")
        half = n // 2
        out["first_half_ann_excess_pct"] = round((_ann_pct(r[:half], per_year) or 0.0) - (_ann_pct(b[:half], per_year) or 0.0), 2)
        out["second_half_ann_excess_pct"] = round((_ann_pct(r[half:], per_year) or 0.0) - (_ann_pct(b[half:], per_year) or 0.0), 2)
    else:
        out.update({"t_stat": None, "p_one_sided": None, "first_half_ann_excess_pct": None, "second_half_ann_excess_pct": None})
    out["beats_0050"] = bool(out["ann_excess_pct"] is not None and out["ann_excess_pct"] > 0)
    if bench2 is not None:
        idx2 = [i for i in idx if bench2[i] is not None]
        r2 = [float(net[i]) for i in idx2]      # type: ignore[arg-type]
        b2 = [float(bench2[i]) for i in idx2]   # type: ignore[arg-type]
        a_s, a_b = _ann_pct(r2, per_year), _ann_pct(b2, per_year)
        out["vs_00631l"] = {
            "n_periods": len(idx2), "ann_net_pct": a_s, "ann_00631l_pct": a_b,
            "ann_excess_pct": round(a_s - a_b, 2) if (a_s is not None and a_b is not None) else None,
            "sharpe": _sharpe_ann(r2, per_year), "sharpe_00631l": _sharpe_ann(b2, per_year),
            "max_drawdown_pct": sl._max_drawdown_pct(r2), "max_drawdown_00631l_pct": sl._max_drawdown_pct(b2),
        }
        out["beats_00631l"] = bool(out["vs_00631l"]["ann_excess_pct"] is not None and out["vs_00631l"]["ann_excess_pct"] > 0)
    return out


def _excess_col(net: list[float | None], bench: list[float | None], keep: list[int]) -> list[float | None]:
    """對基準的超額序列（只留 keep 這些期別）；策略還沒開始的期別是 None。"""
    return [None if net[i] is None else float(net[i]) - float(bench[i]) for i in keep]  # type: ignore[arg-type]


def _fill_after_start(col: list[float | None]) -> list[float | None]:
    """開頭的 None 保留（還沒開始），開始之後的缺值補 0（視為該期空手）。"""
    out: list[float | None] = []
    started = False
    for v in col:
        if v is not None:
            started = True
        out.append(v if (v is not None or not started) else 0.0)
    return out


# ── 三、季頻：修正版 4 組與年頻持有 3 組 ─────────────────────────────────────

def _port(codes: list[str], rets: dict[str, float | None], cost: float) -> tuple[float, int]:
    """等權組合的扣費淨報酬與有效檔數；沒有選股＝現金 0（與首輪主口徑相同：缺出場價的剔除）。"""
    valid = [float(rets[c]) for c in codes if rets.get(c) is not None]  # type: ignore[arg-type]
    return (round(statistics.fmean(valid) - cost, 4), len(valid)) if valid else (0.0, 0)


def _start_for(feats_by_q: list[list[dict[str, Any]]], key: str | None) -> int:
    key = key or "eps_g1"
    for i, feats in enumerate(feats_by_q):
        if feats and sum(1 for f in feats if f.get(key) is not None) / len(feats) >= sl.FEATURE_COVERAGE_MIN:
            return i
    return len(feats_by_q)


def eval_quarterly_r2(it: dict[str, Any]) -> dict[str, Any]:
    """用首輪的逐季特徵與報酬，算第二輪季頻 4 組（含 ±20% 擾動）與年頻持有 3 組的每季淨報酬。"""
    feats_by_q, ctx_by_q, ret_by_q = it["feats_by_q"], it["ctx_by_q"], it["ret_by_q"]
    signal_qs, entry_dates, exit_dates = it["signal_qs"], it["entry_dates"], it["exit_dates"]
    px, cost = it["px"], it["cost"]
    adj_by_code = it["base"]["adj_by_code"]
    n_q = len(signal_qs)
    net: dict[str, dict[float, list[float | None]]] = {}
    cnt: dict[str, dict[float, list[int]]] = {}
    picks: dict[str, list[list[str]]] = {}
    cost_by_q: dict[str, list[float]] = {}
    # 每季每個擾動尺度的命中名單（季頻 4 組＋年頻要用到的 M7 舊規則）
    hits: list[dict[float, dict[str, list[str]]]] = []
    for i, feats in enumerate(feats_by_q):
        ctx = ctx_by_q[i]
        per_sc: dict[float, dict[str, list[str]]] = {}
        for sc in WF_PARAM_SCALES:
            ts2 = sl._top_sets_r2(ctx, sc)
            ts1 = sl._top_sets(ctx, sc)
            h: dict[str, list[str]] = {s: [] for s in (*sl.R2_QUARTERLY, "M7_piotroski")}
            for f in feats:
                for s, ok in sl.classify_named_r2(f, ctx, sc=sc, top_sets=ts2).items():
                    if ok:
                        h[s].append(f["code"])
                if sl.classify_named(f, ctx, sc=sc, top_sets=ts1)["M7_piotroski"]:
                    h["M7_piotroski"].append(f["code"])
            per_sc[sc] = h
        hits.append(per_sc)
    starts: dict[str, int] = {}
    for s in sl.R2_QUARTERLY:
        st = _start_for(feats_by_q, sl.NAMED_META_R2[s]["needs"])
        starts[s] = st
        net[s] = {sc: [None] * n_q for sc in WF_PARAM_SCALES}
        cnt[s] = {sc: [0] * n_q for sc in WF_PARAM_SCALES}
        picks[s] = [[] for _ in range(n_q)]
        cost_by_q[s] = [cost] * n_q
        for i in range(st, n_q):
            for sc in WF_PARAM_SCALES:
                r, nv = _port(hits[i][sc][s], ret_by_q[i], cost)
                net[s][sc][i] = r
                cnt[s][sc][i] = nv
            picks[s][i] = sorted(hits[i][1.0][s])
    # 年頻持有：只在年報季（Q4）換股，買進持有到下一個年報季；每季報酬 = 組合市值的季變動，成本只在換股季扣
    stale_annual: dict[str, int] = {}
    for s in sl.R2_ANNUAL:
        base_id = sl.NAMED_META_R2[s]["base"]
        st0 = _start_for(feats_by_q, sl.NAMED_META_R2[s]["needs"])
        reb = [i for i in range(st0, n_q) if signal_qs[i].endswith("Q4")]
        starts[s] = reb[0] if reb else n_q
        net[s] = {sc: [None] * n_q for sc in WF_PARAM_SCALES}
        cnt[s] = {sc: [0] * n_q for sc in WF_PARAM_SCALES}
        picks[s] = [[] for _ in range(n_q)]
        cost_by_q[s] = [0.0] * n_q
        stale_annual[s] = 0
        for sc in WF_PARAM_SCALES:
            for k, i0 in enumerate(reb):
                i1 = reb[k + 1] if k + 1 < len(reb) else n_q
                held = [c for c in hits[i0][sc][base_id] if px.get(entry_dates[i0], {}).get(c)]
                last_val = dict.fromkeys(held, 1.0)
                v_prev = 1.0
                for j in range(i0, i1):
                    if not held:
                        net[s][sc][j] = 0.0
                        continue
                    for c in held:
                        p1 = px.get(exit_dates[j], {}).get(c)
                        if p1 is None:
                            if sc == 1.0:
                                stale_annual[s] += 1
                            continue  # 缺價：沿用上一季的市值
                        r, _m = adjusted_return(px[entry_dates[i0]][c], p1, adj_by_code.get(c, []), entry_dates[i0], exit_dates[j])
                        if r is not None:
                            last_val[c] = 1.0 + r / 100.0
                    v = statistics.fmean(last_val.values())
                    net[s][sc][j] = round((v / v_prev - 1.0) * 100.0 - (cost if j == i0 else 0.0), 4)
                    cnt[s][sc][j] = len(held)
                    v_prev = v
                    if sc == 1.0:
                        picks[s][j] = sorted(held)
                        cost_by_q[s][j] = cost if j == i0 else 0.0
    return {"net": net, "cnt": cnt, "picks": picks, "starts": starts, "cost_by_q": cost_by_q,
            "annual_stale_marks": stale_annual}


# ── 四、月頻引擎 ─────────────────────────────────────────────────────────────

class DailyPanel:
    """market_quotes 的每日收盤與成交量（唯讀、分年載入）；每檔各自一組依日期遞增的陣列，另有向後還原價。"""

    def __init__(self) -> None:
        self.days: list[str] = []
        self.di: dict[str, array.array] = {}      # 該筆是第幾個交易日（self.days 的索引）
        self.close: dict[str, array.array] = {}   # 未還原收盤
        self.vol: dict[str, array.array] = {}     # 成交量（張）
        self.adj: dict[str, array.array] = {}     # 向後還原收盤

    @classmethod
    def load(cls, store: Store, adj_by_code: dict[str, list[dict[str, Any]]], *, date_from: str | None = None,
             extra_codes: tuple[str, ...] = (BENCHMARK_ETF_CODE, sl.BENCH2_CODE)) -> DailyPanel:
        p = cls()
        lo, hi = store.db.execute("SELECT MIN(date), MAX(date) FROM market_quotes WHERE close > 0").fetchone()
        if not lo:
            return p
        lo = max(lo, date_from) if date_from else lo
        day_idx: dict[str, int] = {}
        for y in range(int(lo[:4]), int(hi[:4]) + 1):  # 分年讀，避免長時間佔住資料庫的讀取鎖
            rows = store.db.execute(
                "SELECT date, code, close, volume FROM market_quotes WHERE date >= ? AND date < ? AND close > 0 ORDER BY date",
                (max(lo, f"{y:04d}-01-01"), f"{y + 1:04d}-01-01")).fetchall()
            for r in rows:
                code = r[1]
                if not (_clean_code(code) or code in extra_codes):
                    continue
                d = r[0]
                i = day_idx.get(d)
                if i is None:
                    i = day_idx[d] = len(p.days)
                    p.days.append(d)
                if code not in p.di:
                    p.di[code] = array.array("i")
                    p.close[code] = array.array("d")
                    p.vol[code] = array.array("d")
                p.di[code].append(i)
                p.close[code].append(float(r[2]))
                p.vol[code].append(float(r[3] or 0.0))
        for code, cl in p.close.items():
            evs = sorted(((ev.get("date") or "", float(ev["factor"])) for ev in adj_by_code.get(code, [])
                          if plausible_adj_factor(ev.get("factor"))), reverse=True)
            if not evs:
                p.adj[code] = cl
                continue
            out = array.array("d", cl)
            di = p.di[code]
            f, j = 1.0, 0
            for t in range(len(cl) - 1, -1, -1):
                d = p.days[di[t]]
                while j < len(evs) and evs[j][0] > d:
                    f *= evs[j][1]
                    j += 1
                out[t] = cl[t] / f
            p.adj[code] = out
        return p

    def pos_le(self, code: str, day_i: int) -> int:
        """該檔在 day_i（含）以前最後一筆的位置；沒有回 -1。"""
        di = self.di.get(code)
        return (bisect.bisect_right(di, day_i) - 1) if di is not None else -1

    def pos_eq(self, code: str, day_i: int) -> int:
        """該檔在 day_i 當天那一筆的位置；當天沒有成交回 -1。"""
        p = self.pos_le(code, day_i)
        return p if (p >= 0 and self.di[code][p] == day_i) else -1

    def limit_state(self, code: str, day_i: int, *, mult: float = 1.0) -> str:
        """該檔在 day_i 收盤的成交可行性：'none' 當天沒有成交、'up' 收盤漲停、'down' 收盤跌停、'ok' 其餘。

        用還原價算「當天收盤 ÷ 該檔前一筆收盤 − 1」：還原價的前一筆已除以除權息／減資係數（係數 = 前收 ÷ 參考價），
        所以這個比值就是「收盤 ÷ 漲跌停的計算基準價」，除權息日不會被誤判；用原始價會把除息缺口當成下跌、減資當成暴漲。
        只有收盤價、沒有最高最低價與委買委賣，「收盤漲跌幅達門檻」是「收盤鎖住」的近似。
        還原係數缺漏或不合理（被 plausible_adj_factor 擋下）的除權息日會被當成漲跌停，方向是多擋不少擋。
        """
        p = self.pos_eq(code, day_i)
        if p < 0:
            return "none"
        if p == 0:
            return "ok"
        adj = self.adj[code]
        chg = (adj[p] / adj[p - 1] - 1.0) * 100.0
        lim = (LIMIT_PCT_OLD if self.days[day_i] < LIMIT_SWITCH_DAY else LIMIT_PCT_NEW) * mult
        return "up" if chg >= lim - 1e-9 else ("down" if chg <= -lim + 1e-9 else "ok")  # 容許浮點誤差，正好等於門檻也算


def monthly_schedule(days: list[str]) -> list[dict[str, Any]]:
    """每個月的（申報期限日、訊號日、成交日）：期限日 = 當月 10 日起第一個交易日；訊號日、成交日依序往後各一個交易日。"""
    out: list[dict[str, Any]] = []
    if not days:
        return out
    y, m = int(days[0][:4]), int(days[0][5:7])
    while f"{y:04d}-{m:02d}-10" <= days[-1]:
        tenth = f"{y:04d}-{m:02d}-10"
        i = bisect.bisect_left(days, tenth)
        if i + 2 < len(days) and (dt.date.fromisoformat(days[i]) - dt.date.fromisoformat(tenth)).days <= 10:
            s = days[i + 1]
            out.append({"ym": tenth[:7], "deadline_day": days[i], "signal_day": s, "entry_day": days[i + 2],
                        "si": i + 1, "ei": i + 2, "rev_month": sl.revenue_available_month(s)})
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def _months_exact(rows: list[tuple[str, float | None, float | None]], dates: list[str], avail: str, n: int
                  ) -> list[tuple[str, float | None, float | None]] | None:
    """最後一個月必須正好是可得月份 avail 的連續 n 個月（月頻訊號不接受晚申報公司的舊資料）。"""
    i = bisect.bisect_right(dates, avail)
    if i < n or rows[i - 1][0] != avail:
        return None
    last = rows[i - n:i]
    y, m = int(avail[:4]), int(avail[5:7])
    for k in range(n - 1, -1, -1):
        if last[k][0] != f"{y:04d}-{m:02d}":
            return None
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return last


def revenue_signals(rows: list[tuple[str, float | None, float | None]], dates: list[str], avail: str) -> dict[str, Any]:
    """月營收訊號（只用可得月份以前的資料）。"""
    out: dict[str, Any] = {"rev3_gt_12": None, "new_high12": None, "rev3_hi12": None, "yoy": None, "yoy3_pos": None,
                           "surge": None}
    m12 = _months_exact(rows, dates, avail, 12)
    if m12 and all(r[1] is not None for r in m12):
        v = [float(r[1]) for r in m12]  # type: ignore[arg-type]
        out["rev3_gt_12"] = sum(v[-3:]) / 3.0 > sum(v) / 12.0
        out["new_high12"] = v[-1] > 0 and v[-1] >= max(v)
    m3 = m12[-3:] if m12 else _months_exact(rows, dates, avail, 3)
    if m3:
        out["yoy"] = float(m3[-1][2]) if m3[-1][2] is not None else None
        out["yoy3_pos"] = all(r[2] is not None and r[2] > 0 for r in m3)
    m14 = _months_exact(rows, dates, avail, 14)
    if m14 and all(r[1] is not None for r in m14):
        v = [float(r[1]) for r in m14]  # type: ignore[arg-type]
        avg3 = [sum(v[k - 2:k + 1]) / 3.0 for k in range(2, 14)]
        out["rev3_hi12"] = avg3[-1] >= max(avg3)
    m37 = _months_exact(rows, dates, avail, 37)
    if m37 and all(r[1] is not None for r in m37):
        v = [float(r[1]) for r in m37]  # type: ignore[arg-type]
        chg = [v[k] - v[k - 12] for k in range(12, 37)]   # 25 個年成長金額；最後一個是本月
        past = chg[:-1]
        sd = statistics.stdev(past)
        if sd > 0:
            out["surge"] = (chg[-1] - statistics.fmean(past)) / sd
    return out


def rsi_wilder(adj: array.array, p: int, n: int = 14, warmup: int = 100) -> float | None:
    """Wilder RSI（以 p 為最後一筆，往前取 warmup 筆變動暖機）。"""
    lo = max(1, p - warmup + 1)
    if p - lo + 1 < n + 1:
        return None
    gains = losses = 0.0
    for t in range(lo, lo + n):
        ch = adj[t] - adj[t - 1]
        gains += max(ch, 0.0)
        losses += max(-ch, 0.0)
    ag, al = gains / n, losses / n
    for t in range(lo + n, p + 1):
        ch = adj[t] - adj[t - 1]
        ag = (ag * (n - 1) + max(ch, 0.0)) / n
        al = (al * (n - 1) + max(-ch, 0.0)) / n
    if al <= 0:
        return 100.0 if ag > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + ag / al)


class MonthlyData:
    """月頻特徵要用到的季報與月營收（由 strategy_lab._load_base 的結果整理，全部唯讀）。"""

    def __init__(self, base: dict[str, Any]) -> None:
        self.base = base
        self.rev_dates = {c: [r[0] for r in rows] for c, rows in base["rev_by_code"].items()}
        ready: list[tuple[str, str]] = []
        for ql in base["all_quarters"]:
            dl = quarter_statutory_deadline(ql)
            td = resolve_post_deadline_trading_day(dl, base["trading_days"]) if dl else None
            if td:
                ready.append((td, ql))
        self.q_ready = sorted(ready)
        self._fund: dict[tuple[str, str], tuple[float | None, float | None, str | None]] = {}

    def latest_quarter(self, signal_day: str) -> str | None:
        """訊號日當天已過法定截止日（且已到截止後第一個交易日）的最新一季。"""
        i = bisect.bisect_right(self.q_ready, (signal_day, "9999Q9"))
        return self.q_ready[i - 1][1] if i > 0 else None

    def fundamentals(self, code: str, ql: str | None) -> tuple[float | None, float | None, str | None]:
        """(近四季 EPS, 近四季 ROE %, 產業別型態)；該季沒申報就退一季，再沒有就回空值。"""
        if not ql:
            return None, None, None
        key = (code, ql)
        if key in self._fund:
            return self._fund[key]
        rows = self.base["row_by_code_q"].get(code, {})
        use = ql if ql in rows else sl._q_shift(ql, -1)
        res: tuple[float | None, float | None, str | None] = (None, None, None)
        if use and use in rows:
            ttm = sl._sum4({q: r.get("eps_q") for q, r in rows.items()}, use)
            ni = sl._sum4({q: r.get("net_parent_q") for q, r in rows.items()}, use)
            eq = rows[use].get("equity_parent")
            roe = round(ni / float(eq) * 100.0, 2) if (ni is not None and eq and eq > 0) else None
            res = (ttm, roe, rows[use].get("sector_type"))
        self._fund[key] = res
        return res


def month_features(panel: DailyPanel, md: MonthlyData, pt: dict[str, Any], *, liq_min_k: float) -> list[dict[str, Any]]:
    """單一訊號日的母體與特徵。只讀訊號日（含）以前的價格、可得月份以前的月營收、已過截止日的季報。"""
    si, avail = pt["si"], pt["rev_month"]
    ql = md.latest_quarter(pt["signal_day"])
    ind_by_code = md.base["ind_by_code"]
    rev_by_code = md.base["rev_by_code"]
    feats: list[dict[str, Any]] = []
    for code, di in panel.di.items():
        if not _clean_code(code):
            continue
        p = bisect.bisect_right(di, si) - 1
        if p < 19 or di[p] != si or di[p - 19] < si - 30:
            continue
        cl = panel.close[code]
        if cl[p] < MIN_ENTRY_PRICE:
            continue
        vol = panel.vol[code]
        to20 = sum(cl[t] * vol[t] for t in range(p - 19, p + 1)) / 20.0
        if to20 < liq_min_k:
            continue
        adj = panel.adj[code]
        a = adj[p]
        f: dict[str, Any] = {"code": code, "close": cl[p], "to20": to20, "vol20": sum(vol[p - 19:p + 1]) / 20.0,
                             "above_ma": None, "mom5": None, "mom60": None, "vol60": None, "near_hi": None, "rsi14": None}
        f["hi20"] = a >= max(adj[p - 19:p + 1])
        if p >= 119 and di[p - 119] >= si - 180:
            f["above_ma"] = (a > sum(adj[p - 19:p + 1]) / 20.0 and a > sum(adj[p - 59:p + 1]) / 60.0
                             and a > sum(adj[p - 119:p + 1]) / 120.0)
        if di[p - 5] >= si - 10:
            f["mom5"] = sum(adj[t] / adj[t - 1] - 1.0 for t in range(p - 4, p + 1)) / 5.0
        if p >= 60 and di[p - 60] >= si - 90:
            f["mom60"] = a / adj[p - 60] - 1.0
            f["vol60"] = statistics.stdev(adj[t] / adj[t - 1] - 1.0 for t in range(p - 59, p + 1))
        if p >= 249 and di[p - 249] >= si - 375:
            f["near_hi"] = a / max(adj[p - 249:p + 1])
        rows = rev_by_code.get(code, [])
        f.update(revenue_signals(rows, md.rev_dates.get(code, []), avail))
        f["m10_new_high"] = sl.rev_new_high_12m(rows, avail)
        f["m10_rev3yoy"] = sl.rev_3m_yoy(rows, avail)
        ttm, roe, sector = md.fundamentals(code, ql)
        f["ttm_eps"], f["roe"] = ttm, roe
        f["general"] = sl._general({"sector_type": sector, "industry": ind_by_code.get(code) or ""})
        if f["hi20"] and f["rev3_hi12"]:
            f["rsi14"] = rsi_wilder(adj, p)
        feats.append(f)
    return feats


def _pct_rank01(pool: list[dict[str, Any]], key: str, *, ascending: bool = True) -> dict[str, float]:
    """池內百分位（名次 ÷ 有值的檔數，同分取平均名次；ascending=False 代表越小越好）。缺值不給。"""
    vals = [(f[key], f["code"]) for f in pool if f.get(key) is not None]
    if not vals:
        return {}
    xs = [v if ascending else -v for v, _c in vals]
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for q in range(i, j + 1):
            ranks[order[q]] = (i + j) / 2.0 + 1.0
        i = j + 1
    return {vals[k][1]: ranks[k] / len(xs) for k in range(len(xs))}


def monthly_picks(sid: str, feats: list[dict[str, Any]], *, sc: float = 1.0) -> list[tuple[str, float]]:
    """月頻選股策略的持股與權重（權重總和 <= 1，不足的部分是現金）。sc 為 ±20% 擾動：門檻 x sc、取樣檔數 x (2 − sc)。"""
    up = max(0.5, 2.0 - sc)
    meta = MONTHLY_META[sid]
    n_top = max(1, round(meta["top_n"] * up)) if meta["top_n"] else None

    def _equal(codes: list[str]) -> list[tuple[str, float]]:
        return [(c, 1.0 / len(codes)) for c in codes] if codes else []

    if sid == "M10m_tw_revenue_high_monthly":
        return _equal(sorted(f["code"] for f in feats if f["general"] and f["m10_new_high"]
                             and f["m10_rev3yoy"] is not None and f["m10_rev3yoy"] >= 20.0 * sc
                             and f["ttm_eps"] is not None and f["ttm_eps"] > 0))
    if sid == "N1_rev_momentum_newhigh_first":
        cand = [f for f in feats if f["above_ma"] is True and f["rev3_gt_12"] is True and f["mom5"] is not None]
        cand.sort(key=lambda f: (-(1 if (f["new_high12"] and f["general"]) else 0), -f["mom5"], f["code"]))
        return _equal([f["code"] for f in cand[:n_top]])
    if sid == "N2_price_newhigh_rev_confirm":
        cand = [f for f in feats if f["hi20"] and f["rev3_hi12"] and f["yoy"] is not None and f["yoy"] > 10.0 * sc
                and f["rsi14"] is not None and f["rsi14"] > 50.0 and f["vol20"] > 300.0]
        cand.sort(key=lambda f: (-f["yoy"], f["code"]))
        top = cand[:n_top]
        return [(f["code"], min(1.0 / len(top), 0.12)) for f in top]
    if sid == "N3_revenue_surprise":
        cand = [f for f in feats if f["general"] and f["to20"] >= 20_000.0 and f["surge"] is not None]
        cand.sort(key=lambda f: (-f["surge"], f["code"]))
        return _equal([f["code"] for f in cand[:n_top]])
    if sid == "N4_near_52w_high":
        cand = [f for f in feats if f["near_hi"] is not None]
        cand.sort(key=lambda f: (-f["near_hi"], -f["to20"], f["code"]))
        return _equal([f["code"] for f in cand[:n_top]])
    if sid == "N5_rev_pool_four_factor":
        pool = [f for f in feats if f["yoy3_pos"] and f["yoy"] is not None and 10.0 < f["yoy"] < 150.0]
        ranks = [_pct_rank01(pool, "yoy"), _pct_rank01(pool, "mom60"), _pct_rank01(pool, "roe"),
                 _pct_rank01(pool, "vol60", ascending=False)]
        score = {f["code"]: sum(r.get(f["code"], 0.0) for r in ranks) for f in pool}
        top = sorted(score, key=lambda c: (-score[c], c))[:n_top]
        tot = sum(score[c] ** 2 for c in top)
        return [(c, score[c] ** 2 / tot) for c in top] if tot > 0 else []
    raise ValueError(f"不是月頻選股策略：{sid}")


def period_returns(panel: DailyPanel, codes: list[str], ei: int, xi: int, *, stop_pct: float | None = None
                   ) -> dict[str, tuple[float, bool, bool]]:
    """各檔由成交日 ei 收盤持有到 xi 收盤的還原報酬（%）。回傳 code -> (報酬, 是否停損出場, 出場價是否過期)。

    成交日當天沒有成交的買不到（不在回傳裡）；出場日沒有成交的用最後一筆收盤（下市、停牌），並標記過期。
    stop_pct 有值時：期間內任一天收盤自進場價下跌達 stop_pct% 就在當天收盤出場。
    """
    out: dict[str, tuple[float, bool, bool]] = {}
    for c in codes:
        p0 = panel.pos_eq(c, ei)
        if p0 < 0:
            continue
        p1 = panel.pos_le(c, xi)
        adj = panel.adj[c]
        a0 = adj[p0]
        if stop_pct is not None:
            lim = 1.0 - stop_pct / 100.0
            hit = next((t for t in range(p0 + 1, p1 + 1) if adj[t] / a0 <= lim), None)
            if hit is not None:
                out[c] = ((adj[hit] / a0 - 1.0) * 100.0, True, False)
                continue
        out[c] = ((adj[p1] / a0 - 1.0) * 100.0, False, panel.di[c][p1] < xi)
    return out


def simulate_monthly(panel: DailyPanel, sched: list[dict[str, Any]], weights_by_i: list[list[tuple[str, float]] | None],
                     *, stop_pct: float | None = None) -> dict[str, Any]:
    """依每月持股權重算每期扣費淨報酬（成本依實際換手）。weights_by_i[i] 為 None 代表策略還沒開始。"""
    n_p = len(sched) - 1
    net: list[float | None] = [None] * n_p
    cons: list[float | None] = [None] * n_p
    gross: list[float | None] = [None] * n_p
    cost_pct: list[float] = [0.0] * n_p
    n_held: list[int] = [0] * n_p
    turnover: list[float] = [0.0] * n_p
    held_final: list[dict[str, float]] = [{} for _ in range(n_p)]
    prev_end: dict[str, float] = {}
    stale = stopped_n = 0
    for i in range(n_p):
        w_in = weights_by_i[i]
        if w_in is None:
            continue
        ei, xi = sched[i]["ei"], sched[i + 1]["ei"]
        rets = period_returns(panel, [c for c, _w in w_in], ei, xi, stop_pct=stop_pct)
        tradable = [(c, w) for c, w in w_in if c in rets]
        tot_in, tot_ok = sum(w for _c, w in w_in), sum(w for _c, w in tradable)
        w = {c: wt * tot_in / tot_ok for c, wt in tradable} if tot_ok > 0 else {}  # 買不到的權重分給其餘持股
        r_gross = sum(wt * rets[c][0] / 100.0 for c, wt in w.items())
        buys = sum(max(0.0, wt - prev_end.get(c, 0.0)) for c, wt in w.items())
        sells = sum(max(0.0, pw - w.get(c, 0.0)) for c, pw in prev_end.items())
        stop_sells = sum(wt * (1.0 + rets[c][0] / 100.0) for c, wt in w.items() if rets[c][1])
        c_pct = BUY_COST_PCT * buys + SELL_COST_PCT * (sells + stop_sells)
        nav_end = 1.0 + r_gross
        prev_end = ({c: wt * (1.0 + rets[c][0] / 100.0) / nav_end for c, wt in w.items() if not rets[c][1]}
                    if nav_end > 0 else {})
        gross[i] = round(r_gross * 100.0, 4)
        net[i] = round(r_gross * 100.0 - c_pct, 4)
        cons[i] = round(r_gross * 100.0 - DEFAULT_ROUNDTRIP_COST_PCT * sum(w.values()), 4)
        cost_pct[i] = round(c_pct, 5)
        n_held[i] = len(w)
        turnover[i] = round(buys, 4)
        held_final[i] = w
        stale += sum(1 for c in w if rets[c][2])
        stopped_n += sum(1 for c in w if rets[c][1])
    return {"net": net, "cons": cons, "gross": gross, "cost_pct": cost_pct, "n_held": n_held, "turnover": turnover,
            "weights": held_final, "stale_exits": stale, "stop_exits": stopped_n}


# ── 四之二、成交可行性口徑（第 2.1 輪；複審 P1-1、P2-9） ─────────────────────

def _lot_path(panel: DailyPanel, c: str, ei: int, xi: int, *, stop_pct: float | None, pending: bool, final: bool
              ) -> dict[str, Any]:
    """單一部位由 ei 收盤到 xi 收盤的結果（報酬為小數）。pending=True 代表 ei 當天想賣但賣不掉、等第一個可賣日。

    回傳 ret、sold（期間內是否已賣出變現金）、why（stop 停損、deferred 順延賣出、stale 整期無行情結清）、
    sold_day／trig_day（交易日索引）、stale（期末沒有當天收盤、沿用最後一筆）。
    """
    di, adj = panel.di[c], panel.adj[c]
    p0, p1 = panel.pos_le(c, ei), panel.pos_le(c, xi)
    a0 = adj[p0]
    out: dict[str, Any] = {"ret": adj[p1] / a0 - 1.0, "sold": False, "why": None, "sold_day": None, "trig_day": None,
                           "stale": di[p1] < xi}

    def _first_sellable(start_p: int) -> int | None:
        for t in range(start_p, p1 + 1):
            if panel.limit_state(c, di[t]) != "down":
                return t
        return None

    if pending:
        if p1 == p0:  # ei 之後整期都沒有行情（下市、長期停牌）
            if final:
                out.update({"ret": 0.0, "sold": True, "why": "stale", "sold_day": xi, "stale": True})
            return out
        t = _first_sellable(p0 + 1)
        if t is not None:
            out.update({"ret": adj[t] / a0 - 1.0, "sold": True, "why": "deferred", "sold_day": di[t], "stale": False})
        return out
    if stop_pct is not None:
        lim = 1.0 - stop_pct / 100.0
        trig = next((t for t in range(p0 + 1, p1 + 1) if di[t] < xi and adj[t] / a0 <= lim), None)
        if trig is not None:
            out["trig_day"] = di[trig]
            t = _first_sellable(trig + 1)
            if t is not None:
                out.update({"ret": adj[t] / a0 - 1.0, "sold": True, "why": "stop", "sold_day": di[t], "stale": False})
    return out


def feasible_period(panel: DailyPanel, ei: int, xi: int, prev_end: dict[str, float], targets: dict[str, float],
                    *, stop_pct: float | None = None, final: bool = True) -> dict[str, Any]:
    """成交可行性口徑下，一期（ei 收盤換股、持有到 xi 收盤）的組合結果。

    prev_end：上一期留下來的持股，權重 = 市值 ÷ ei 收盤當下的淨值（其餘是現金）；targets：這一期的目標權重（總和 <= 1）。
    規則（事前登記的執行規則就是這一段的白話版）：
    1. 目標權重高於現有權重、要再買進的部分：ei 當天沒有成交或收盤漲停就買不到，那部分權重留現金（不順延、也不分給其他持股）；收盤跌停買得到。
    2. 目標權重低於現有權重、要賣出（部分或全部）的部分：ei 當天沒有成交或收盤跌停就賣不掉，順延到之後第一個「有成交且收盤不是跌停」的交易日收盤賣出，
       賣出後留現金到下一次換股；到 xi 還賣不掉就併入下一期的持股重新判斷；ei 之後整期都沒有行情的，在 xi 以最後一筆收盤結清並標記過期。
       收盤漲停賣得掉。繼續持有的部分不需要成交。
    3. 賣不掉佔住資金、現金不夠買齊時，各檔買進金額等比例縮小（不融資）。
    4. 停損（stop_pct 有值）：以 ei 收盤為基準（繼續持有的每期重新起算），之後任一天（xi 當天除外，那天由換股處理）收盤跌幅達門檻就觸發，
       下一個交易日收盤賣出；那天收盤跌停就再順延；到 xi 還沒賣掉的併入下一期。賣出後留現金。
    成本：買進 BUY_COST_PCT、賣出 SELL_COST_PCT，依實際成交金額（佔期初淨值的比重）計算；期中賣出以賣出當時的市值計。
    final=False 用於期中估值（紙上帳本每日市值）：整期無行情的待賣部位先不結清。
    """
    keep: dict[str, float] = {}
    pend: dict[str, float] = {}
    want: dict[str, float] = {}
    blocked: list[tuple[str, float, str]] = []
    deferred: list[tuple[str, float, str]] = []
    sells_now = 0.0
    for c in sorted(set(prev_end) | set(targets)):
        held, tgt = float(prev_end.get(c, 0.0)), float(targets.get(c, 0.0))
        st = panel.limit_state(c, ei)
        if tgt >= held - 1e-12:
            if held > 1e-12:
                keep[c] = held
            if tgt > held + 1e-12:
                if st in ("ok", "down"):
                    want[c] = tgt - held
                else:
                    blocked.append((c, tgt - held, st))
        else:
            if tgt > 1e-12:
                keep[c] = tgt
            if st in ("ok", "up"):
                sells_now += held - tgt
            else:
                pend[c] = held - tgt
                deferred.append((c, held - tgt, st))
    sell_rate = SELL_COST_PCT / 100.0
    buy_rate = BUY_COST_PCT / 100.0
    cash_available = max(0.0, 1.0 - sum(keep.values()) - sum(pend.values()) - sell_rate * sells_now)
    max_affordable_buy = cash_available / (1.0 + buy_rate)
    need = sum(want.values())
    scale = 1.0 if (need <= 1e-12 or need <= max_affordable_buy + 1e-12) else max_affordable_buy / need
    buys = 0.0
    for c, b in want.items():
        keep[c] = keep.get(c, 0.0) + b * scale
        buys += b * scale
    cash_after_entry = max(0.0, cash_available - buys * (1.0 + buy_rate))
    lots: list[dict[str, Any]] = []
    for c, w in keep.items():
        if w > 1e-12:
            lots.append({"code": c, "w": w, "pending": False,
                         **_lot_path(panel, c, ei, xi, stop_pct=stop_pct, pending=False, final=final)})
    for c, w in pend.items():
        lots.append({"code": c, "w": w, "pending": True,
                     **_lot_path(panel, c, ei, xi, stop_pct=None, pending=True, final=final)})
    gross = sum(lt["w"] * lt["ret"] for lt in lots)
    mid_sells = sum(lt["w"] * (1.0 + lt["ret"]) for lt in lots if lt["sold"])
    c_pct = BUY_COST_PCT * buys + SELL_COST_PCT * (sells_now + mid_sells)
    nav_end = 1.0 + gross - c_pct / 100.0
    end_w: dict[str, float] = {}
    if nav_end > 0:
        for lt in lots:
            if not lt["sold"]:
                end_w[lt["code"]] = end_w.get(lt["code"], 0.0) + lt["w"] * (1.0 + lt["ret"]) / nav_end
    start_w: dict[str, float] = {}
    for lt in lots:
        start_w[lt["code"]] = start_w.get(lt["code"], 0.0) + lt["w"]
    return {
        "gross_pct": gross * 100.0, "cost_pct": c_pct, "net_pct": gross * 100.0 - c_pct,
        "cons_pct": gross * 100.0 - DEFAULT_ROUNDTRIP_COST_PCT * sum(start_w.values()),
        "start_weights": start_w, "end_weights": end_w, "buys": buys, "sells_now": sells_now, "mid_sells": mid_sells,
        "cash_after_entry": cash_after_entry,
        "blocked": blocked, "deferred": deferred,
        "scaled": need > cash_available + 1e-12,
        "fee_scaled": scale < 1.0 - 1e-12,
        "lots": lots,
        "n_buy_orders": len(want) + len(blocked),
        "n_stop": sum(1 for lt in lots if lt["why"] == "stop"),
        "n_stop_unsold": sum(1 for lt in lots if lt["trig_day"] is not None and not lt["sold"]),
        "n_deferred_sold": sum(1 for lt in lots if lt["why"] == "deferred"),
        "n_stale": sum(1 for lt in lots if lt["stale"]),
    }


def shift_schedule(sched: list[dict[str, Any]], shift: int, last_i: int) -> list[dict[str, Any]]:
    """把每期成交日往後移 shift 個交易日（訊號日不變；超出資料尾端的截在最後一天）。延後成交的敏感度用。"""
    return [{**pt, "ei": min(pt["ei"] + shift, last_i)} for pt in sched] if shift else sched


def simulate_monthly_feasible(panel: DailyPanel, sched: list[dict[str, Any]],
                              weights_by_i: list[list[tuple[str, float]] | None], *, stop_pct: float | None = None
                              ) -> dict[str, Any]:
    """成交可行性口徑的月頻模擬（每期呼叫 feasible_period，持股逐期接續）。輸出欄位與 simulate_monthly 相同，另加可行性統計。"""
    n_p = len(sched) - 1
    net: list[float | None] = [None] * n_p
    cons: list[float | None] = [None] * n_p
    gross: list[float | None] = [None] * n_p
    cost_pct: list[float] = [0.0] * n_p
    n_held: list[int] = [0] * n_p
    turnover: list[float] = [0.0] * n_p
    held_final: list[dict[str, float]] = [{} for _ in range(n_p)]
    prev_end: dict[str, float] = {}
    tot: dict[str, Any] = {"buy_orders": 0, "blocked_up": 0, "blocked_none": 0, "blocked_weight": 0.0, "target_weight": 0.0,
                           "deferred_sells": 0, "deferred_sold": 0, "scaled_periods": 0, "stop_exits": 0, "stop_unsold": 0,
                           "stale_exits": 0}
    for i in range(n_p):
        w_in = weights_by_i[i]
        if w_in is None:
            continue
        r = feasible_period(panel, sched[i]["ei"], sched[i + 1]["ei"], prev_end, dict(w_in), stop_pct=stop_pct)
        prev_end = r["end_weights"]
        gross[i] = round(r["gross_pct"], 4)
        net[i] = round(r["net_pct"], 4)
        cons[i] = round(r["cons_pct"], 4)
        cost_pct[i] = round(r["cost_pct"], 5)
        n_held[i] = len(r["start_weights"])
        turnover[i] = round(r["buys"], 4)
        held_final[i] = r["start_weights"]
        tot["buy_orders"] += r["n_buy_orders"]
        tot["blocked_up"] += sum(1 for _c, _w, st in r["blocked"] if st == "up")
        tot["blocked_none"] += sum(1 for _c, _w, st in r["blocked"] if st == "none")
        tot["blocked_weight"] += sum(w for _c, w, _st in r["blocked"])
        tot["target_weight"] += sum(w for _c, w in w_in)
        tot["deferred_sells"] += len(r["deferred"])
        tot["deferred_sold"] += r["n_deferred_sold"]
        tot["scaled_periods"] += 1 if r["scaled"] else 0
        tot["stop_exits"] += r["n_stop"]
        tot["stop_unsold"] += r["n_stop_unsold"]
        tot["stale_exits"] += r["n_stale"]
    tot["blocked_weight"] = round(tot["blocked_weight"], 4)
    tot["target_weight"] = round(tot["target_weight"], 4)
    return {"net": net, "cons": cons, "gross": gross, "cost_pct": cost_pct, "n_held": n_held, "turnover": turnover,
            "weights": held_final, "stale_exits": tot["stale_exits"], "stop_exits": tot["stop_exits"], "feasibility": tot}


def fresh_entry_returns(panel: DailyPanel, codes: list[str], ei: int, xi: int, *, stop_pct: float | None = None
                        ) -> dict[str, float]:
    """成交可行性口徑下「這一期新買進」各檔的報酬（%）：ei 收盤漲停買不到 = 0（留現金）；當天沒有成交的不在回傳裡。安慰劑的母體報酬用。"""
    out: dict[str, float] = {}
    for c in codes:
        st = panel.limit_state(c, ei)
        if st == "none":
            continue
        if st == "up":
            out[c] = 0.0
            continue
        out[c] = _lot_path(panel, c, ei, xi, stop_pct=stop_pct, pending=False, final=True)["ret"] * 100.0
    return out


def feasible_shuffled_label_placebo(
    panel: DailyPanel,
    sched: list[dict[str, Any]],
    targets_by_period: Sequence[dict[str, float] | None],
    universe_codes_by_period: Sequence[Sequence[str]],
    *,
    bench_by_period: Sequence[float | None] | None = None,
    stop_pct: float | None = None,
    n_perm: int = 200,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """成交可行性口徑的對等標籤置換安慰劑：真策略與每次置換共用同一套 simulate_monthly_feasible 規則。

    保留相鄰期別的延續持倉映射（carry-over bijection）：若真策略連續持有同一檔，置換組在該替代標的仍在當期母體內時
    亦延續持有同一檔，確保真組與置換組具備對等的換手結構、既有持倉免漲停擋單、跌停順延與費用計算。
    當每期母體只有唯一標籤（或全選）時，所有置換皆與原策略完全同路徑，尾端機率恆等於 1.0。
    """
    n_p = len(targets_by_period)
    if len(sched) != n_p + 1:
        raise ValueError("sched 長度必須等於 targets_by_period 長度加 1。")
    if len(universe_codes_by_period) != n_p:
        raise ValueError("universe_codes_by_period 與 targets_by_period 期數必須相同。")
    if int(n_perm) < 20:
        raise ValueError("n_perm 至少 20。")
    if bench_by_period is not None and len(bench_by_period) != n_p:
        raise ValueError("bench_by_period 長度須與期數相同。")

    real_weights: list[list[tuple[str, float]] | None] = [
        sorted((str(c), float(w)) for c, w in t.items() if float(w) > 0) if t is not None else None
        for t in targets_by_period
    ]
    real_sim = simulate_monthly_feasible(panel, sched, real_weights, stop_pct=stop_pct)
    real_net = real_sim["net"]
    use = [
        i for i in range(n_p)
        if real_net[i] is not None and (bench_by_period is None or bench_by_period[i] is not None)
    ]
    if len(use) < 3:
        return {"n_periods": len(use), "p_value": None, "note": "有效期數不足 3 期，未檢定。"}

    pools: list[list[str]] = []
    pool_sets: list[set[str]] = []
    for i in range(n_p):
        t = targets_by_period[i] or {}
        p_set = {str(c) for c in universe_codes_by_period[i]} | {str(c) for c, w in t.items() if float(w) > 0}
        pools.append(sorted(p_set))
        pool_sets.append(p_set)

    real_excess = [
        float(real_net[i]) - (float(bench_by_period[i]) if bench_by_period is not None else 0.0)  # type: ignore[arg-type]
        for i in use
    ]
    real_mean = sum(real_excess) / len(real_excess)

    rng = random.Random(seed)
    placebo_means: list[float] = []
    placebo_series: list[list[float]] = []
    ge = 0
    for _ in range(int(n_perm)):
        prev_map: dict[str, str] = {}
        perm_weights: list[list[tuple[str, float]] | None] = []
        for i in range(n_p):
            t_raw = targets_by_period[i]
            if t_raw is None:
                perm_weights.append(None)
                prev_map = {}
                continue
            t_items = [(str(c), float(w)) for c, w in sorted(t_raw.items()) if float(w) > 0]
            if not t_items:
                perm_weights.append([])
                prev_map = {}
                continue
            cur_map: dict[str, str] = {}
            used_codes: set[str] = set()
            new_keys: list[str] = []
            for c, _w in t_items:
                prev_target = prev_map.get(c)
                if prev_target is not None and prev_target in pool_sets[i] and prev_target not in used_codes:
                    cur_map[c] = prev_target
                    used_codes.add(prev_target)
                else:
                    new_keys.append(c)
            avail = [u for u in pools[i] if u not in used_codes]
            drawn = rng.sample(avail, len(new_keys)) if len(avail) >= len(new_keys) else rng.sample(pools[i], len(new_keys))
            for c, d_code in zip(new_keys, drawn, strict=True):
                cur_map[c] = d_code
            perm_weights.append([(cur_map[c], w) for c, w in t_items])
            prev_map = cur_map
        p_sim = simulate_monthly_feasible(panel, sched, perm_weights, stop_pct=stop_pct)
        p_net = p_sim["net"]
        s = [
            (float(p_net[i]) if p_net[i] is not None else 0.0)
            - (float(bench_by_period[i]) if bench_by_period is not None else 0.0)  # type: ignore[arg-type]
            for i in use
        ]
        mval = sum(s) / len(s)
        placebo_means.append(mval)
        placebo_series.append(s)
        if mval >= real_mean - 1e-12:
            ge += 1

    p = (1 + ge) / (int(n_perm) + 1)
    return {
        "n_periods": len(use),
        "n_perm": int(n_perm),
        "basis": "excess_vs_bench" if bench_by_period is not None else "absolute_net",
        "method": "成交可行性對等標籤置換（延續持倉映射＋同成交與費用規則）",
        "real_mean_pct": round(real_mean, 4),
        "placebo_mean_pct": round(sum(placebo_means) / len(placebo_means), 4),
        "placebo_p95_pct": round(quantile_r7(placebo_means, 0.95) or 0.0, 4),
        "p_value": round(p, 5),
        "placebo_series": placebo_series,
    }


def bench_series(panel: DailyPanel, sched: list[dict[str, Any]], code: str, *, fallback: bool = False
                 ) -> tuple[list[float | None], list[int]]:
    """基準在同一組成交日買進持有的每期還原報酬（%）。

    fallback=False（第二輪原口徑）：成交日當天基準沒有成交，該期回 None（整期不進統計）。
    fallback=True（複審 P2-3）：改用成交日以前最後一筆收盤，並把用到過期價的期別索引放進第二個回傳值；掛牌前仍回 None。
    """
    n_p = len(sched) - 1
    out: list[float | None] = [None] * n_p
    stale: list[int] = []
    if code not in panel.adj:
        return out, stale
    adj, di = panel.adj[code], panel.di[code]
    for i in range(n_p):
        e, x = sched[i]["ei"], sched[i + 1]["ei"]
        p0, p1 = (panel.pos_le(code, e), panel.pos_le(code, x)) if fallback else (panel.pos_eq(code, e), panel.pos_eq(code, x))
        if p0 < 0 or p1 < 0:
            continue
        out[i] = round((adj[p1] / adj[p0] - 1.0) * 100.0, 4)
        if di[p0] != e or di[p1] != x:
            stale.append(i)
    return out, stale


def timing_series(panel: DailyPanel, sched: list[dict[str, Any]], *, ma_days: int = MA_TIMING,
                  one_way_cost_pct: float = ETF_ONE_WAY_COST_PCT, lag: int = 2, feasible: bool = False) -> dict[str, Any]:
    """正 2 對 0050 還原收盤均線的擇時：每日訊號隔一個交易日收盤成交，回傳月頻格點上的扣費淨報酬與每日序列。

    lag：第 u 天的報酬適用第 u − lag 天收盤的訊號（預設 2 = 訊號隔一個交易日收盤成交；3 = 再晚一天，延後成交的敏感度用）。
    feasible=True（第 2.1 輪）：成交那天正 2 沒有成交、要買而收盤漲停、或要賣而收盤跌停，就維持原部位、隔天再試；
    0050 當天沒有收盤（停牌）時訊號沿用前一天。預設 False 就是第二輪原口徑。
    """
    n_p = len(sched) - 1
    b, lv = BENCHMARK_ETF_CODE, sl.BENCH2_CODE
    empty = {"net": [None] * n_p, "switches": [0] * n_p, "daily_ret": [], "daily_pos": [], "daily_index": [],
             "in_market_share": None, "latest_signal": None}
    if b not in panel.adj or lv not in panel.adj:
        return empty
    n_d = len(panel.days)
    sig: list[int | None] = [None] * n_d           # 當天收盤的訊號：1 持有、0 空手、None 資料不足
    bd, ba = panel.di[b], panel.adj[b]
    run = 0.0
    for k in range(len(ba)):
        run += ba[k]
        if k >= ma_days:
            run -= ba[k - ma_days]
        if k >= ma_days - 1 and bd[k] - bd[k - ma_days + 1] <= ma_days * 1.2:
            sig[bd[k]] = 1 if ba[k] > run / ma_days else 0
    if feasible:  # 0050 沒有收盤的日子沒有新資訊，訊號沿用前一天
        last_sig: int | None = None
        for u in range(n_d):
            if sig[u] is None:
                sig[u] = last_sig
            else:
                last_sig = sig[u]
    lpx: list[float | None] = [None] * n_d          # 正 2 還原收盤（缺的日子沿用前值）
    ld, la = panel.di[lv], panel.adj[lv]
    for k in range(len(la)):
        lpx[ld[k]] = la[k]
    last = None
    for u in range(n_d):
        if lpx[u] is None:
            lpx[u] = last
        else:
            last = lpx[u]
    # 第 u 天的報酬（u−1 收盤到 u 收盤）適用的部位 = 第 u−lag 天收盤的訊號（第 u−1 天收盤成交；lag 預設 2）
    day_ret: list[float | None] = [None] * n_d
    day_pos: list[int | None] = [None] * n_d
    day_sw: list[int] = [0] * n_d
    day_fwd: list[float | None] = [None] * n_d
    prev_pos = 0
    blocked_sw = 0
    for u in range(lag, n_d):
        if sig[u - lag] is None or lpx[u - 1] is None or lpx[u] is None:
            continue
        pos = int(sig[u - lag])  # type: ignore[arg-type]
        if feasible and pos != prev_pos:
            st = panel.limit_state(lv, u - 1, mult=LEV2_LIMIT_MULT)
            if st == "none" or (pos > prev_pos and st == "up") or (pos < prev_pos and st == "down"):
                pos = prev_pos
                blocked_sw += 1
        sw = abs(pos - prev_pos)
        day_fwd[u] = (lpx[u] / lpx[u - 1] - 1.0) * 100.0  # type: ignore[operator]
        day_ret[u] = pos * (lpx[u] / lpx[u - 1] - 1.0) * 100.0 - sw * one_way_cost_pct  # type: ignore[operator]
        day_pos[u] = pos
        day_sw[u] = sw
        prev_pos = pos
    net: list[float | None] = [None] * n_p
    switches = [0] * n_p
    for i in range(n_p):
        ei, xi = sched[i]["ei"], sched[i + 1]["ei"]
        seg = day_ret[ei + 1:xi + 1]
        if any(v is None for v in seg) or not seg:
            continue
        g = 1.0
        for v in seg:
            g *= 1.0 + v / 100.0  # type: ignore[operator]
        net[i] = round((g - 1.0) * 100.0, 4)
        switches[i] = sum(day_sw[ei + 1:xi + 1])
    valid = [u for u in range(n_d) if day_ret[u] is not None]
    fwd = [(lpx[u] / lpx[u - 1] - 1.0) * 100.0 for u in valid]  # type: ignore[operator]
    pos_l = [float(day_pos[u]) for u in valid]  # type: ignore[arg-type]
    return {"net": net, "switches": switches, "daily_ret": fwd, "daily_pos": pos_l, "daily_index": valid,
            "in_market_share": round(sum(pos_l) / len(pos_l), 3) if pos_l else None,
            "latest_signal": next((sig[u] for u in range(n_d - 1, -1, -1) if sig[u] is not None), None),
            "pos_by_day": day_pos, "sw_by_day": day_sw, "fwd_by_day": day_fwd, "blocked_switches": blocked_sw,
            "one_way_cost_pct": one_way_cost_pct}


def timing_window_pct(tm: dict[str, Any], start_i: int, end_i: int, *, enter_flat_at: int | None = None) -> float | None:
    """擇時部位由 start_i 收盤到 end_i 收盤的扣費累積報酬（%）；紙上帳本用（與回測共用同一組每日部位）。

    enter_flat_at：帳本是在這一天收盤才從空手進場（建帳日）；隔天那一筆的切換成本改用「空手 → 當天部位」計算。
    期間內有任何一天資料不足回 None。
    """
    pos, sw, fwd, cost = tm["pos_by_day"], tm["sw_by_day"], tm["fwd_by_day"], tm["one_way_cost_pct"]
    g = 1.0
    for u in range(start_i + 1, end_i + 1):
        if pos[u] is None or fwd[u] is None:
            return None
        k = pos[u] if (enter_flat_at is not None and u == enter_flat_at + 1) else sw[u]
        g *= 1.0 + (pos[u] * fwd[u] - k * cost) / 100.0
    return (g - 1.0) * 100.0


def is_etf_code(code: str) -> bool:
    """4 碼代號裡 00 開頭的是 ETF（例如 0050、0056）；月頻選股母體在第 2.1 輪排除（複審 P2-8）。"""
    return code.startswith("00")


def monthly_prepare(store: Store, base: dict[str, Any], *, liq_min_k: float, log=print) -> dict[str, Any]:
    """月頻共用的前置：載入每日面板、排程，逐月算特徵並存下 6 組選股策略在三個擾動尺度的目標權重。

    兩個母體各存一份：all（第二輪原口徑，4 碼數字代號全收）與 no_etf（排除 00 開頭的 ETF）。
    特徵是逐檔獨立計算的，所以 no_etf 等於把 all 的特徵表濾掉 ETF 再選股。起算月份兩個母體共用（沿用原口徑的判定），
    這樣新舊口徑的期間完全相同、可以逐期對照。
    """
    panel = DailyPanel.load(store, base["adj_by_code"])
    sched = monthly_schedule(panel.days)
    n_p = len(sched) - 1
    if n_p < WF_M_TRAIN + WF_M_TEST:
        return {"ready": False, "error": f"月頻期數只有 {max(0, n_p)} 期，不足以驗證。"}
    md = MonthlyData(base)
    labels = [pt["ym"] for pt in sched[:n_p]]
    log(f"strategy_lab2：月頻 {n_p} 期（{labels[0]}～{labels[-1]}），開始逐月建構特徵")
    unis = ("all", "no_etf")
    weights: dict[str, dict[str, dict[float, list[list[tuple[str, float]] | None]]]] = {
        u: {s: {sc: [None] * n_p for sc in WF_PARAM_SCALES} for s in MONTHLY_STOCK} for u in unis}
    codes: dict[str, list[list[str]]] = {u: [[] for _ in range(n_p)] for u in unis}
    universe_n: dict[str, list[int]] = {u: [0] * n_p for u in unis}
    start = None
    need = ("near_hi", "surge", "ttm_eps", "above_ma")
    for i in range(n_p):
        feats = month_features(panel, md, sched[i], liq_min_k=liq_min_k)
        by_u = {"all": feats, "no_etf": [f for f in feats if not is_etf_code(f["code"])]}
        for u in unis:
            universe_n[u][i] = len(by_u[u])
        if start is None:
            ok = feats and all(sum(1 for f in feats if f.get(k) is not None) / len(feats) >= sl.FEATURE_COVERAGE_MIN
                               for k in need)
            if not ok:
                continue
            start = i
        for u in unis:
            codes[u][i] = [f["code"] for f in by_u[u]]
            for s in MONTHLY_STOCK:
                for sc in WF_PARAM_SCALES:
                    weights[u][s][sc][i] = monthly_picks(s, by_u[u], sc=sc)
    if start is None:
        return {"ready": False, "error": "月頻特徵的資料覆蓋不足，找不到起算月份。"}
    return {"ready": True, "panel": panel, "sched": sched, "labels": labels, "md": md, "start": start,
            "weights": weights, "codes": codes, "universe_n": universe_n}


def eval_monthly(store: Store, base: dict[str, Any], *, liq_min_k: float, log=print,
                 prep: dict[str, Any] | None = None) -> dict[str, Any]:
    """月頻 7 組（含 ±20% 擾動）在全期間的每月淨報酬、基準與安慰劑要用的母體報酬（第二輪原口徑）。"""
    prep = prep or monthly_prepare(store, base, liq_min_k=liq_min_k, log=log)
    if not prep.get("ready"):
        return prep
    panel, sched, labels, start = prep["panel"], prep["sched"], prep["labels"], prep["start"]
    n_p = len(sched) - 1
    bench, _stale = bench_series(panel, sched, BENCHMARK_ETF_CODE)
    bench2, _stale2 = bench_series(panel, sched, sl.BENCH2_CODE)
    weights = prep["weights"]["all"]
    uni_ret: list[dict[str, float | None]] = [{} for _ in range(n_p)]
    uni_ret_stop: list[dict[str, float | None]] = [{} for _ in range(n_p)]
    for i in range(start, n_p):
        codes = prep["codes"]["all"][i]
        ei, xi = sched[i]["ei"], sched[i + 1]["ei"]
        uni_ret[i] = {c: v[0] for c, v in period_returns(panel, codes, ei, xi).items()}
        uni_ret_stop[i] = {c: v[0] for c, v in period_returns(panel, codes, ei, xi, stop_pct=10.0).items()}
    sims: dict[str, dict[float, dict[str, Any]]] = {}
    for s in MONTHLY_STOCK:
        sims[s] = {sc: simulate_monthly(panel, sched, weights[s][sc], stop_pct=MONTHLY_META[s]["stop_pct"])
                   for sc in WF_PARAM_SCALES}
    timing = {sc: timing_series(panel, sched, ma_days=round(MA_TIMING * sc)) for sc in WF_PARAM_SCALES}
    return {"ready": True, "panel": panel, "sched": sched, "labels": labels, "bench": bench, "bench2": bench2,
            "start": start, "sims": sims, "timing": timing, "uni_ret": uni_ret, "uni_ret_stop": uni_ret_stop,
            "universe_n": prep["universe_n"]["all"], "md": prep["md"], "prep": prep}


def live_context_monthly(store: Store, *, lookback_days: int = 520) -> dict[str, Any]:
    """最新一段日價面板與月頻排程（唯讀；紙上帳本月頻估值與選股共用同一份）。"""
    base = sl._load_base(store, min_market_coverage=0)
    hi = store.db.execute("SELECT MAX(date) FROM market_quotes WHERE close > 0").fetchone()[0]
    if not hi:
        return {"ready": False, "error": "沒有任何行情資料"}
    date_from = (dt.date.fromisoformat(hi) - dt.timedelta(days=lookback_days)).isoformat()
    panel = DailyPanel.load(store, base["adj_by_code"], date_from=date_from)
    sched = monthly_schedule(panel.days)
    # monthly_schedule 只收「成交日已經有行情」的月份，所以最後一筆就是目前該持有的那一期
    if not sched:
        return {"ready": False, "error": "找不到已到成交日的月頻訊號"}
    return {"ready": True, "panel": panel, "sched": sched, "md": MonthlyData(base)}


def live_picks_monthly(store: Store | None = None, *, strategies: tuple[str, ...] = MONTHLY_STOCK,
                       liq_min_k: float = sl.LIQ_MIN_VALUE_K, lookback_days: int = 520, exclude_etf: bool = False,
                       feasible_timing: bool = False, context: dict[str, Any] | None = None,
                       with_context: bool = False) -> dict[str, Any]:
    """最新一個月頻訊號日依凍結規則的選股與權重（供紙上帳本月頻換股；只載入最近一段日價）。

    exclude_etf、feasible_timing 是第 2.1 輪成交可行性口徑用的（預設 False = 第二輪原口徑）；
    context 可傳入 live_context_monthly 的結果避免重複載入；with_context=True 時回傳值多一個 context 欄位
    （面板與排程，只給程式用，不能序列化）。
    """
    bad = [s for s in strategies if s not in MONTHLY_META]
    if bad:
        raise ValueError(f"不是月頻策略：{bad}")
    store = store or Store(readonly=True)
    ctx = context or live_context_monthly(store, lookback_days=lookback_days)
    if not ctx.get("ready"):
        return {"ready": False, "error": ctx.get("error"), "disclaimer": DISCLAIMER}
    panel, sched, md = ctx["panel"], ctx["sched"], ctx["md"]
    pt = sched[-1]
    out: dict[str, Any] = {"ready": True, "ym": pt["ym"], "signal_day": pt["signal_day"], "entry_day": pt["entry_day"],
                           "revenue_month_used": pt["rev_month"], "picks": {}, "disclaimer": DISCLAIMER}
    if with_context:
        out["context"] = ctx
    stock = [s for s in strategies if s != TIMING_ID]
    if stock:
        feats = month_features(panel, md, pt, liq_min_k=liq_min_k)
        if exclude_etf:
            feats = [f for f in feats if not is_etf_code(f["code"])]
        out["universe"] = len(feats)
        for s in stock:
            out["picks"][s] = [[c, round(w, 6)] for c, w in monthly_picks(s, feats)]
    if TIMING_ID in strategies:
        out["timing_hold_00631l"] = timing_series(panel, sched, feasible=feasible_timing).get("latest_signal")
    return out


# ── 五、主流程 ───────────────────────────────────────────────────────────────

def _wfe_monthly(cells: dict[float, list[float | None]], trades: dict[float, list[int]], bench: list[float | None],
                 *, n_trials: int) -> dict[str, Any]:
    keep = [i for i in range(len(bench)) if bench[i] is not None and all(cells[sc][i] is not None for sc in WF_PARAM_SCALES)]
    if len(keep) < WF_M_TRAIN + WF_M_TEST:
        return {"status": "insufficient_folds", "passed": False, "n_folds": 0, "summary": "月頻有效期數不足。"}
    grid = [[float(cells[sc][i]) - float(bench[i]) for i in keep] for sc in WF_PARAM_SCALES]  # type: ignore[arg-type]
    tgrid = [[float(trades[sc][i]) for i in keep] for sc in WF_PARAM_SCALES]
    res = walk_forward_efficiency(
        n_trials=max(1, int(n_trials)), train_periods=WF_M_TRAIN, test_periods=WF_M_TEST,
        param_net_returns_pct=grid, param_trade_counts=tgrid, seam_cost_included=True,
        col_values=list(WF_PARAM_SCALES), row_name="unused", col_name="param_scale", annualize_per_year=12.0, min_folds=3)
    res["basis"] = "excess_vs_0050_net"
    return res


def _wf_brief(wf: dict[str, Any]) -> dict[str, Any]:
    return {k: wf.get(k) for k in ("status", "passed", "n_folds", "efficiency", "oos_sharpe", "oos_mean_pct",
                                   "p_value_one_sided", "summary")}


def _dsr_block(excess: list[float | None], *, per_year: float, n_eff: float, sr_std_ann: float) -> dict[str, Any]:
    xs = [v for v in excess if v is not None]
    d = deflated_sharpe_ratio(xs, n_trials=n_eff, sharpe_std=sr_std_ann / math.sqrt(per_year))
    mo = sample_moments(xs)
    mt = (min_track_record_length(mo["sharpe"], skew=mo["skew"], kurt=mo["kurt"]) if mo.get("sharpe") is not None else None)
    d["min_track_record_periods"] = round(mt, 1) if mt is not None else None
    d["min_track_record_years"] = round(mt / per_year, 1) if mt is not None else None
    d["sharpe_ann"] = round(mo["sharpe"] * math.sqrt(per_year), 3) if mo.get("sharpe") is not None else None
    return d


def _placebo_brief(pl: dict[str, Any]) -> dict[str, Any]:
    """拿掉逐次序列（太大），只留「隨機選股的平均每期超額也是正的」比例。"""
    ser = pl.pop("placebo_series", None) or []
    pl["placebo_beats_0050_share"] = (round(sum(1 for s in ser if s and sum(s) > 0) / len(ser), 3) if ser else None)
    return pl


def quarterly_family(it: dict[str, Any], q2: dict[str, Any]) -> dict[str, Any]:
    """季頻族對 0050 的超額序列（首輪 21 組具名 + 本輪季頻 7 組 + 648 組網格 + 3 組滾動流程，共 679 條）。

    由 run_round2 抽出來讓第 2.1 輪共用（有效試驗數與 Deflated Sharpe 要用同一組季頻序列）；內容與第二輪相同。
    """
    signal_qs, bench_q = it["signal_qs"], it["bench"]
    n_q = len(signal_qs)
    keep_q = [i for i in range(n_q) if bench_q[i] is not None]
    q_ids: list[str] = []
    q_cols: list[list[float | None]] = []
    q_net: dict[str, list[float | None]] = {}
    for s in sl.NAMED_ORDER:
        q_net[s] = [it["named_net"][s][i] if i >= it["named_starts"][s] else None for i in range(n_q)]
    for s in (*sl.R2_QUARTERLY, *sl.R2_ANNUAL):
        q_net[s] = list(q2["net"][s][1.0])
    for s in (*sl.NAMED_ORDER, *sl.R2_QUARTERLY, *sl.R2_ANNUAL):
        q_ids.append(s)
        q_cols.append(_fill_after_start(_excess_col(q_net[s], bench_q, keep_q)))
    gs = it["grid_start"]
    for k, gid in enumerate(it["grid_ids"]):
        q_ids.append(gid)
        q_cols.append(_excess_col([it["grid_net"][k][i] if i >= gs else None for i in range(n_q)], bench_q, keep_q))

    def _wf_series(wf: dict[str, Any]) -> list[float | None]:
        ser: list[float | None] = [None] * n_q
        for i, v in zip(wf["oos_index"], wf["oos_net"], strict=True):
            ser[i] = v
        return ser

    # 第二輪季頻滾動挑選：每季從 28 組具名策略（首輪 21 + 本輪 7）挑過去 12 季最好的一組
    rot_ids = [*sl.NAMED_ORDER, *sl.R2_QUARTERLY, *sl.R2_ANNUAL]
    rot_net = [[(q_net[s][i] if q_net[s][i] is not None else 0.0) for i in range(n_q)] for s in rot_ids]
    rot_cnt = ([[(it["named_picks"][s][i] if i >= it["named_starts"][s] else 0) for i in range(n_q)] for s in sl.NAMED_ORDER]
               + [[(q2["cnt"][s][1.0][i] if i >= q2["starts"][s] else 0) for i in range(n_q)]
                  for s in (*sl.R2_QUARTERLY, *sl.R2_ANNUAL)])
    wf_rot2 = sl.walk_forward_select(rot_net, rot_cnt, bench_q, it["entry_dates"], it["exit_dates"], start=gs)
    for fid, wf in (("WF_grid_optimizer", it["wf_grid"]), ("WF_named_rotation", it["wf_rot"]), (WF_FLOW_Q, wf_rot2)):
        q_net[fid] = _wf_series(wf)
        q_ids.append(fid)
        q_cols.append(_fill_after_start(_excess_col(q_net[fid], bench_q, keep_q)))
    return {"keep_q": keep_q, "q_ids": q_ids, "q_cols": q_cols, "q_net": q_net, "wf_rot2": wf_rot2, "rot_ids": rot_ids}


def run_round2(
    store: Store | None = None,
    *,
    liq_min_k: float = sl.LIQ_MIN_VALUE_K,
    min_market_coverage: int = sl.MIN_MARKET_COVERAGE,
    trial_ledger: Path | str | None = None,
    record: bool = True,
    prereg_dir: Path | None = None,
    n_boot: int = STEPM_BOOT,
    n_perm: int = PLACEBO_PERM,
    log=print,
) -> dict[str, Any]:
    """第二輪實證。先登記（record=True 時）再計算；首輪 671 組在同一次執行裡重算，一起進多重比較。"""
    store = store or Store(readonly=True)
    reg: dict[str, Any] = {"recorded": False}
    if record and trial_ledger is not None:
        reg = {"recorded": True, **register_round2(trial_ledger=trial_ledger, data_fingerprint=sl._fingerprint(store),
                                                   prereg_dir=prereg_dir)}
    it: dict[str, Any] = {}
    res1 = sl.run_strategy_lab(store, liq_min_k=liq_min_k, min_market_coverage=min_market_coverage,
                               trial_ledger=trial_ledger, record=record and trial_ledger is not None, log=log, internals=it)
    if not res1.get("ready"):
        return {"ready": False, "error": res1.get("error"), "disclaimer": DISCLAIMER}
    if reg.get("recorded"):  # 首輪 671 組也記完之後再彙總（新帳本時首輪是這一步才寫進去的）
        reg["summary"] = summarize_trials(kind=sl.LEDGER_KIND, path=trial_ledger)
    n_trials_total = (reg.get("summary") or {}).get("n_trials_for_correction") or (
        len(sl.ledger_items()) + len(ledger_items_r2()))
    signal_qs, bench_q, bench2_q = it["signal_qs"], it["bench"], it["bench2"]
    n_q = len(signal_qs)
    q2 = eval_quarterly_r2(it)

    # ── 季頻族 ──
    qf = quarterly_family(it, q2)
    keep_q, q_ids, q_cols, q_net, wf_rot2, rot_ids = (qf[k] for k in ("keep_q", "q_ids", "q_cols", "q_net", "wf_rot2", "rot_ids"))
    log(f"strategy_lab2：季頻族 {len(q_ids)} 組 x {len(keep_q)} 季，開始 StepM")
    stepm_q = romano_wolf_stepm(q_cols, labels=q_ids, alpha=ALPHA_PER_FAMILY, n_boot=n_boot)
    neff_q = effective_number_of_trials(q_cols)

    # ── 月頻族 ──
    mres = eval_monthly(store, base=it["base"], liq_min_k=liq_min_k, log=log)
    if not mres.get("ready"):
        return {"ready": False, "error": mres.get("error"), "disclaimer": DISCLAIMER}
    labels_m, bench_m, bench2_m, m0 = mres["labels"], mres["bench"], mres["bench2"], mres["start"]
    n_m = len(labels_m)
    m_net: dict[str, dict[float, list[float | None]]] = {
        s: {sc: mres["sims"][s][sc]["net"] for sc in WF_PARAM_SCALES} for s in MONTHLY_STOCK}
    m_net[TIMING_ID] = {sc: mres["timing"][sc]["net"] for sc in WF_PARAM_SCALES}
    m_cnt: dict[str, dict[float, list[int]]] = {
        s: {sc: mres["sims"][s][sc]["n_held"] for sc in WF_PARAM_SCALES} for s in MONTHLY_STOCK}
    m_cnt[TIMING_ID] = {sc: mres["timing"][sc]["switches"] for sc in WF_PARAM_SCALES}
    keep_m = [i for i in range(n_m) if bench_m[i] is not None and i >= m0]
    rot_m_net = [[(m_net[s][1.0][i] if m_net[s][1.0][i] is not None else 0.0) for i in range(n_m)] for s in MONTHLY_ORDER]
    rot_m_cnt = [[(max(1, m_cnt[s][1.0][i]) if m_net[s][1.0][i] is not None else 0) for i in range(n_m)] for s in MONTHLY_ORDER]
    m_entry = [pt["entry_day"] for pt in mres["sched"][:n_m]]
    m_exit = [pt["entry_day"] for pt in mres["sched"][1:n_m + 1]]
    wf_rot_m = sl.walk_forward_select(rot_m_net, rot_m_cnt, bench_m, m_entry, m_exit, start=m0, train=MONTH_ROT_TRAIN,
                                      min_avg_picks=1.0)
    rot_m_series: list[float | None] = [None] * n_m
    for i, v in zip(wf_rot_m["oos_index"], wf_rot_m["oos_net"], strict=True):
        rot_m_series[i] = v
    m_ids = [*MONTHLY_ORDER, WF_FLOW_M]
    m_cols = [_fill_after_start(_excess_col(m_net[s][1.0], bench_m, keep_m)) for s in MONTHLY_ORDER]
    m_cols.append(_fill_after_start(_excess_col(rot_m_series, bench_m, keep_m)))
    log(f"strategy_lab2：月頻族 {len(m_ids)} 組 x {len(keep_m)} 個月，開始 StepM")
    stepm_m = romano_wolf_stepm(m_cols, labels=m_ids, alpha=ALPHA_PER_FAMILY, n_boot=n_boot)
    neff_m = effective_number_of_trials(m_cols)

    # ── Deflated Sharpe 的共同參數：有效試驗數相加、年化夏普的橫斷面標準差合併估計 ──
    n_eff_total = float(neff_q["conservative"]) + float(neff_m["conservative"])
    sr_ann: list[float] = []
    for cols, ppy in ((q_cols, 4.0), (m_cols, 12.0)):
        for col in cols:
            mo = sample_moments(col)
            if mo.get("sharpe") is not None and mo["n"] >= 8:
                sr_ann.append(mo["sharpe"] * math.sqrt(ppy))
    sr_std_ann = statistics.stdev(sr_ann) if len(sr_ann) >= 2 else 0.0

    # ── PBO：矩陣不能有缺值，所以只收「起算點不晚於該族最早起算點一年」的策略，再裁到它們都有資料的期間 ──
    def _pbo(ids: list[str], cols: list[list[float | None]], n_splits: int, exclude: tuple[str, ...], max_lag: int
             ) -> dict[str, Any]:
        first = [next((t for t, v in enumerate(c) if v is not None), len(c)) for c in cols]
        fam0 = min(first)
        sel = [k for k, sid in enumerate(ids) if sid not in exclude and first[k] <= fam0 + max_lag]
        dropped = [ids[k] for k in range(len(ids)) if k not in set(sel)]
        if len(sel) < 2:
            return {"pbo": None, "error": "可比較的策略不足 2 組。", "n_strategies": len(sel), "excluded": dropped}
        w0 = max(first[k] for k in sel)
        mat = [[float(v) for v in cols[k][w0:]] for k in sel]  # type: ignore[arg-type]
        try:
            out = pbo_cscv(mat, n_splits=n_splits, labels=[ids[k] for k in sel])
        except ValueError as e:
            return {"pbo": None, "error": str(e), "n_strategies": len(sel), "excluded": dropped}
        out["excluded"] = dropped
        return out

    flows_q = ("WF_grid_optimizer", "WF_named_rotation", WF_FLOW_Q)
    pbo_q = _pbo(q_ids, q_cols, PBO_SPLITS_Q, flows_q, PBO_MAX_LAG_Q)
    named_ids = [*sl.NAMED_ORDER, *sl.R2_QUARTERLY, *sl.R2_ANNUAL]
    pbo_q_named = _pbo(named_ids, q_cols[:len(named_ids)], PBO_SPLITS_Q, (), PBO_MAX_LAG_Q)
    pbo_m = _pbo(m_ids, m_cols, PBO_SPLITS_M, (WF_FLOW_M,), PBO_MAX_LAG_M)

    stepm_by = {r["label"]: r for r in (*stepm_q["results"], *stepm_m["results"])}

    def _verdict(c1: bool, wf: dict[str, Any], sid: str, dsr: dict[str, Any], pbo: dict[str, Any], placebo_p: float | None
                 ) -> dict[str, Any]:
        sm = stepm_by.get(sid) or {}
        checks = {
            "c1_full_sample_excess_positive": bool(c1),
            "c2_rolling_oos_ok": wf.get("status") in WF_OK_STATUS,
            "c3_stepm_rejected": bool(sm.get("rejected")),
            "c4_dsr_ok": bool(dsr.get("dsr") is not None and dsr["dsr"] >= DSR_MIN),
            "c5_family_pbo_ok": bool(pbo.get("pbo") is not None and pbo["pbo"] < PBO_MAX),
            "c6_placebo_ok": bool(placebo_p is not None and placebo_p <= PLACEBO_P_MAX),
        }
        return {"checks": checks, "passed": all(checks.values()), "failed": [k for k, v in checks.items() if not v]}

    # ── 季頻逐策略結果 ──
    log("strategy_lab2：季頻安慰劑與逐策略統計")
    old_by_id = {x["id"]: x for x in res1["named"]}
    quarterly_rows: list[dict[str, Any]] = []
    for s in named_ids:
        is_new = s in sl.NAMED_META_R2
        meta = sl.NAMED_META_R2[s] if is_new else sl.NAMED_META[s]
        st = q2["starts"][s] if is_new else it["named_starts"][s]
        sl_ = slice(st, n_q)
        if is_new:
            stats = sl.series_stats([float(v) for v in q_net[s][sl_]], bench_q[sl_], n_trials=n_trials_total,  # type: ignore[arg-type]
                                    picks=q2["cnt"][s][1.0][sl_], quarters=signal_qs[sl_], bench2=bench2_q[sl_])
            wf = _walk_forward_for_strategy(
                {sc: [float(v) for v in q2["net"][s][sc][sl_]] for sc in WF_PARAM_SCALES},  # type: ignore[arg-type]
                {sc: [float(x) for x in q2["cnt"][s][sc][sl_]] for sc in WF_PARAM_SCALES},
                k_strategies=n_trials_total, bench=bench_q[sl_])
            picks_q, cost_q = q2["picks"][s], q2["cost_by_q"][s]
        else:
            stats = {k: old_by_id[s].get(k) for k in (
                "n_quarters", "first_quarter", "last_quarter", "ann_net_pct", "ann_0050_pct", "ann_excess_pct", "t_stat",
                "p_one_sided", "sharpe", "sharpe_0050", "max_drawdown_pct", "avg_picks", "beats_0050", "beats_00631l",
                "vs_00631l", "first_half_ann_excess_pct", "second_half_ann_excess_pct", "hit_rate_vs_0050_pct")}
            wf = old_by_id[s]["walk_forward_vs_0050"]
            picks_q, cost_q = None, [it["cost"]] * n_q
        ex = _excess_col(q_net[s], bench_q, keep_q)
        dsr = _dsr_block(ex, per_year=4.0, n_eff=n_eff_total, sr_std_ann=sr_std_ann)
        placebo: dict[str, Any] = {"p_value": None, "note": "首輪策略未保留逐季選股名單，未做安慰劑"}
        if picks_q is not None:
            placebo = _placebo_brief(shuffled_label_placebo(
                picks_q[sl_], it["ret_by_q"][sl_], bench_by_period=bench_q[sl_], cost_pct_by_period=cost_q[sl_],
                n_perm=n_perm))
            if meta["hold"] == "1Y":
                placebo["note"] = "年頻持有的安慰劑以每季等權近似（真實報酬是買進持有）"
        row = {"id": s, "round": 2 if is_new else 1, "family": meta["family"], "name": meta["name"], "hold": meta.get("hold", "1Q"),
               "desc": meta["desc"], "source": meta["source"], **stats, "walk_forward_vs_0050": _wf_brief(wf),
               "stepm": stepm_by.get(s), "deflated_sharpe": dsr, "placebo": placebo,
               "t_ge_3": bool(stats.get("t_stat") is not None and stats["t_stat"] >= 3.0)}
        if is_new:
            row["verdict"] = _verdict(bool(stats.get("beats_0050")), wf, s, dsr, pbo_q, placebo.get("p_value"))
            row["latest_picks"] = picks_q[n_q - 1] if picks_q else []
        quarterly_rows.append(row)

    # ── 月頻逐策略結果 ──
    log("strategy_lab2：月頻安慰劑與逐策略統計")
    monthly_rows: list[dict[str, Any]] = []
    ms = slice(m0, n_m)
    for s in MONTHLY_ORDER:
        meta = MONTHLY_META[s]
        stats = period_stats(m_net[s][1.0][ms], bench_m[ms], per_year=12.0, labels=labels_m[ms], bench2=bench2_m[ms])
        wf = _wfe_monthly({sc: m_net[s][sc][ms] for sc in WF_PARAM_SCALES}, {sc: m_cnt[s][sc][ms] for sc in WF_PARAM_SCALES},
                          bench_m[ms], n_trials=n_trials_total)
        ex = _excess_col(m_net[s][1.0], bench_m, keep_m)
        dsr = _dsr_block(ex, per_year=12.0, n_eff=n_eff_total, sr_std_ann=sr_std_ann)
        row: dict[str, Any] = {"id": s, "round": 2, "family": meta["family"], "name": meta["name"], "hold": "1M",
                               "desc": meta["desc"], "source": meta["source"], "deviation": meta.get("deviation"), **stats}
        if s == TIMING_ID:
            tm = mres["timing"][1.0]
            mc = mcpt_return_permutation(tm["daily_ret"], tm["daily_pos"], one_way_fee_pct=ETF_ONE_WAY_COST_PCT,
                                         block_size=20, n_perm=1000) if len(tm["daily_ret"]) >= 60 else {"p_value": None}
            placebo = {"p_value": mc.get("p_value"), "method": "固定部位、區塊置換報酬（MCPT，區塊 20 日）",
                       "summary": mc.get("summary")}
            row.update({"avg_held": None, "in_market_share": tm["in_market_share"],
                        "switches": sum(tm["switches"][m0:]), "latest_signal_hold": tm.get("latest_signal")})
        else:
            sim = mres["sims"][s][1.0]
            uni = mres["uni_ret_stop"] if meta["stop_pct"] else mres["uni_ret"]
            placebo = _placebo_brief(shuffled_label_placebo(
                [list(w) for w in sim["weights"][ms]], uni[ms], weights_by_period=sim["weights"][ms],
                bench_by_period=bench_m[ms], cost_pct_by_period=sim["cost_pct"][ms], n_perm=n_perm))
            cons_stats = period_stats(sim["cons"][ms], bench_m[ms], per_year=12.0)
            held = [n for n, v in zip(sim["n_held"][ms], sim["net"][ms], strict=True) if v is not None]
            row.update({"avg_held": round(statistics.fmean(held), 1) if held else None,
                        "avg_turnover_pct": round(statistics.fmean(sim["turnover"][ms]) * 100.0, 1),
                        "avg_cost_pct_per_month": round(statistics.fmean(sim["cost_pct"][ms]), 3),
                        "full_cost_ann_excess_pct": cons_stats["ann_excess_pct"],
                        "stale_exits": sim["stale_exits"], "stop_exits": sim["stop_exits"],
                        "latest_picks": sorted(sim["weights"][n_m - 1])})
        row.update({"walk_forward_vs_0050": _wf_brief(wf), "stepm": stepm_by.get(s), "deflated_sharpe": dsr,
                    "placebo": placebo, "t_ge_3": bool(stats.get("t_stat") is not None and stats["t_stat"] >= 3.0),
                    "verdict": _verdict(bool(stats.get("beats_0050")), wf, s, dsr, pbo_m, placebo.get("p_value"))})
        monthly_rows.append(row)

    def _flow(series: list[float | None], bench: list[float | None], bench2: list[float | None], labels: list[str],
              per_year: float, wf: dict[str, Any], names: list[str], sid: str) -> dict[str, Any]:
        idx = wf["oos_index"]
        st = period_stats([series[i] for i in idx], [bench[i] for i in idx], per_year=per_year,
                          labels=[labels[i] for i in idx], bench2=[bench2[i] for i in idx])
        counts: dict[str, int] = {}
        for c in wf["chosen"]:
            counts[names[c["cfg_index"]]] = counts.get(names[c["cfg_index"]], 0) + 1
        return {"id": sid, **st, "stepm": stepm_by.get(sid),
                "most_chosen": sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]}

    flows = {
        WF_FLOW_Q: _flow(q_net[WF_FLOW_Q], bench_q, bench2_q, signal_qs, 4.0, wf_rot2,
                         [(sl.NAMED_META_R2.get(s) or sl.NAMED_META[s])["name"] for s in rot_ids], WF_FLOW_Q),
        WF_FLOW_M: _flow(rot_m_series, bench_m, bench2_m, labels_m, 12.0, wf_rot_m,
                         [MONTHLY_META[s]["name"] for s in MONTHLY_ORDER], WF_FLOW_M),
    }
    new_rows = [r for r in quarterly_rows if r["round"] == 2] + monthly_rows
    passed = [r for r in new_rows if r["verdict"]["passed"]]
    res: dict[str, Any] = {
        "ready": True,
        "round": ROUND_ID,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "prereg": {**reg, "criteria": PREREG_CRITERIA, "prereg_hash": prereg_document()["prereg_hash"]},
        "params": {"liq_min_k": liq_min_k, "n_boot": n_boot, "n_perm": n_perm, "alpha_per_family": ALPHA_PER_FAMILY,
                   "n_trials_total": n_trials_total, "round1_trials": len(sl.ledger_items()),
                   "round2_trials": len(ledger_items_r2())},
        "data_fingerprint": sl._fingerprint(store),
        "quarterly": {"n_quarters": len(keep_q), "first": signal_qs[keep_q[0]], "last": signal_qs[keep_q[-1]],
                      "rows": quarterly_rows, "n_columns": len(q_ids),
                      "annual_stale_marks": q2["annual_stale_marks"]},
        "monthly": {"n_months": len(keep_m), "first": labels_m[keep_m[0]], "last": labels_m[keep_m[-1]],
                    "rows": monthly_rows, "n_columns": len(m_ids),
                    "avg_universe": round(statistics.fmean(mres["universe_n"][m0:]), 0)},
        "flows": flows,
        "multiple_testing": {
            "stepm_quarterly": {k: v for k, v in stepm_q.items() if k != "results"} | {"top": stepm_q["results"][:10]},
            "stepm_monthly": stepm_m,
            "n_eff_quarterly": neff_q, "n_eff_monthly": neff_m, "n_eff_total": round(n_eff_total, 2),
            "sharpe_std_ann_across_trials": round(sr_std_ann, 4), "n_sharpe_trials": len(sr_ann),
            "pbo_quarterly_all": pbo_q, "pbo_quarterly_named_only": pbo_q_named, "pbo_monthly": pbo_m,
        },
        "round1_conclusions": res1["conclusions"],
        "passed_ids": [r["id"] for r in passed],
        "limitations": [
            ("全市場歷史季報沒有現金、短期借款、固定資產淨額、折舊攤銷與現金流量：神奇公式的企業價值只能用「市值 + 非流動負債」近似、"
             "投入資本無法排除現金與商譽；趨勢價值少了股價現金流比，EV/EBITDA 以「營業利益 ÷ 企業價值」近似。"),
            "加權指數表只有換股月份的資料：首輪 M1 的「大盤 200 日線」其實是最近 200 筆稀疏樣本的平均；本輪 M1b 與正 2 擇時改用 0050 每日還原收盤。",
            "AAII 的葛拉漢與 CAN SLIM 原文頁面被機器人驗證擋下，7 年、3% 等門檻取自搜尋摘要，待驗證。",
            "月頻策略以收盤價成交、沒有建模漲跌停買不到或賣不掉；持股 10 檔上下時單一個股影響大，沒有估算容量。",
            "月頻成本依實際換手計算（含滑價 0.1%）；另列每月照扣完整 0.685% 的保守口徑。季頻沿用首輪每季照扣完整成本。",
            "年頻持有的安慰劑以每季等權近似；首輪 21 組沒有保留逐季選股名單，未做安慰劑。",
            "PBO 的矩陣要所有策略同一段期間都有資料：起算點比該族最早起算點晚超過一年的策略與滾動挑選流程沒有納入（名單見 JSON 的 excluded）。",
            "產業分類用目前的分類，金融業排除有輕微的事後資訊（與首輪相同）。",
        ],
        "disclaimer": DISCLAIMER,
    }
    res["conclusions"] = build_conclusions(res)
    return res


# ── 六、結論與報告 ───────────────────────────────────────────────────────────

CHECK_LABELS = {
    "c1_full_sample_excess_positive": "全期贏 0050", "c2_rolling_oos_ok": "滾動樣本外", "c3_stepm_rejected": "StepM",
    "c4_dsr_ok": "Deflated Sharpe", "c5_family_pbo_ok": "PBO", "c6_placebo_ok": "安慰劑",
}


def build_conclusions(res: dict[str, Any]) -> list[str]:
    out: list[str] = []
    qn = [r for r in res["quarterly"]["rows"] if r["round"] == 2]
    mn = res["monthly"]["rows"]
    new = qn + mn
    beat = [r for r in new if r.get("beats_0050")]
    beat2 = [r for r in new if r.get("beats_00631l")]
    passed = [r for r in new if r["verdict"]["passed"]]
    mt = res["multiple_testing"]
    out.append(
        f"第二輪新策略 {len(new)} 組（季頻修正版與年頻持有 {len(qn)} 組、月頻 {len(mn)} 組）中，扣費後年化報酬高於同期含息 0050 的有 "
        f"{len(beat)} 組" + (f"（{'、'.join(r['name'] for r in beat)}）" if beat else "")
        + f"；高於同期正 2 的有 {len(beat2)} 組" + (f"（{'、'.join(r['name'] for r in beat2)}）" if beat2 else "") + "。"
    )
    sq, sm = mt["stepm_quarterly"], mt["stepm_monthly"]
    out.append(
        f"多重比較（把首輪 671 組一起算）：季頻族 {sq['n_hypotheses']} 組的 StepM 拒絕 {sq['n_rejected']} 組"
        + (f"（t 值最高的幾組：{'、'.join(sq['rejected'][:5])}）" if sq["rejected"] else "")
        + f"；月頻族 {sm['n_hypotheses']} 組拒絕 {sm['n_rejected']} 組"
        + (f"（{'、'.join(sm['rejected'])}）" if sm["rejected"] else "")
        + f"。兩族各用 {res['params']['alpha_per_family']}，合計整族錯誤率 5%。"
    )
    out.append(
        f"回測過擬合機率 PBO：季頻族 {_fmt(mt['pbo_quarterly_all'].get('pbo'))}（只看具名策略 {_fmt(mt['pbo_quarterly_named_only'].get('pbo'))}）、"
        f"月頻族 {_fmt(mt['pbo_monthly'].get('pbo'))}；有效獨立試驗數約 {mt['n_eff_total']}（帳本累計 {res['params']['n_trials_total']} 組）。"
    )
    if passed:
        out.append("事前登記的 6 項標準全部通過的有：" + "、".join(r["name"] for r in passed) + "。")
    else:
        near = sorted(new, key=lambda r: (len(r["verdict"]["failed"]), -(r.get("ann_excess_pct") or -1e9)))[:3]
        out.append(
            "事前登記的 6 項標準沒有任何一組全部通過；最接近的是 "
            + "；".join(f"{r['name']}（未過：{'、'.join(CHECK_LABELS[k] for k in r['verdict']['failed'])}）" for r in near) + "。"
        )
    for fid, label in ((WF_FLOW_Q, "季頻滾動挑選（每季從 28 組具名策略挑過去 12 季最好的）"),
                       (WF_FLOW_M, "月頻滾動挑選（每月從 7 組月頻策略挑過去 12 個月最好的）")):
        w = res["flows"][fid]
        if w.get("n_periods"):
            v2 = w.get("vs_00631l") or {}
            out.append(
                f"{label}的樣本外成績：{w['first_period']}～{w['last_period']} 共 {w['n_periods']} 期，年化 {w['ann_net_pct']}%，"
                f"同期含息 0050 {w['ann_0050_pct']}%（年化超額 {w['ann_excess_pct']}%，單尾 p {w['p_one_sided']}）；"
                f"同期正 2 年化 {v2.get('ann_00631l_pct')}%（年化超額 {v2.get('ann_excess_pct')}%）。"
            )
    return out


def _fmt(v: Any, suffix: str = "") -> str:
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "是" if v else "否"
    if isinstance(v, float):
        return f"{v:g}{suffix}"
    return f"{v}{suffix}"


def _row_line(r: dict[str, Any], *, period_key: str) -> str:
    v2 = r.get("vs_00631l") or {}
    wf = r.get("walk_forward_vs_0050") or {}
    sm = r.get("stepm") or {}
    ds = r.get("deflated_sharpe") or {}
    pl = r.get("placebo") or {}
    vd = r.get("verdict")
    n = r.get("n_quarters") if period_key == "quarter" else r.get("n_periods")
    first = r.get("first_quarter") if period_key == "quarter" else r.get("first_period")
    last = r.get("last_quarter") if period_key == "quarter" else r.get("last_period")
    verdict = "—" if vd is None else ("通過" if vd["passed"] else "未過：" + "、".join(CHECK_LABELS[k] for k in vd["failed"]))
    return (
        f"| {r['name']} | {first}～{last}（{n} 期） | {_fmt(r.get('ann_net_pct'), '%')} | {_fmt(r.get('ann_0050_pct'), '%')} | "
        f"{_fmt(r.get('ann_excess_pct'), '%')} | {_fmt(v2.get('ann_excess_pct'), '%')} | {_fmt(r.get('sharpe'))}（{_fmt(r.get('sharpe_0050'))}） | "
        f"{_fmt(r.get('max_drawdown_pct'), '%')} | {_fmt(r.get('t_stat'))} | {wf.get('status', '—')} | "
        f"{_fmt(sm.get('p_adjusted'))} | {_fmt(ds.get('dsr'))} | {_fmt(pl.get('p_value'))} | "
        f"{_fmt(ds.get('min_track_record_years'))} | {verdict} |"
    )


TABLE_HEAD = [
    "| 策略 | 期間 | 年化（扣費） | 同期 0050 | 對 0050 年化超額 | 對正 2 年化超額 | 夏普（0050） | 最大回落 | t 值 | 滾動樣本外 | StepM 調整後 p | Deflated Sharpe | 安慰劑 p | MinTRL（年） | 事前登記判定 |",
    "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
]


def format_markdown(res: dict[str, Any]) -> str:
    if not res.get("ready"):
        return f"# 策略實證第二輪\n\n無法執行：{res.get('error')}\n\n{DISCLAIMER}\n"
    p, mt, pre = res["params"], res["multiple_testing"], res["prereg"]
    q, m = res["quarterly"], res["monthly"]
    lines = [
        "# 策略實證第二輪：修正版大師規則、月頻策略與正 2 擇時（對含息 0050 與正 2）",
        "",
        f"- 產生時間：{res['generated_at']}；資料指紋：{res['data_fingerprint']}",
        (f"- 試驗數：首輪 {p['round1_trials']} 組 + 本輪 {p['round2_trials']} 組；帳本累計 {p['n_trials_total']} 組，全部算進多重比較。"
         f"事前登記雜湊 {pre['prereg_hash'][:12]}" + (f"，登記檔 {Path(pre['prereg_file']).name}" if pre.get("prereg_file") else "") + "。"),
        (f"- 季頻族：{q['first']}～{q['last']} 共 {q['n_quarters']} 季、{q['n_columns']} 組；"
         f"月頻族：{m['first']}～{m['last']} 共 {m['n_months']} 個月、{m['n_columns']} 組（母體平均 {m['avg_universe']:g} 檔）。"),
        "",
        "## 結論",
        "",
    ]
    lines += [f"- {c}" for c in res["conclusions"]]
    lines += ["", "## 事前登記的通過標準（看到結果前寫進試驗帳本）", ""]
    c = pre["criteria"]
    lines += [f"- {c['pass_rule']}。"] + [f"- {c[k]}。" for k in ("c1_full_sample", "c2_rolling_oos", "c3_stepm", "c4_deflated_sharpe",
                                                                 "c5_pbo", "c6_placebo")]
    lines += [f"- 另外列出但不當門檻：{c['also_reported_not_gating']}。", "",
              "## 月頻族（本輪新增 7 組）", "", *TABLE_HEAD]
    lines += [_row_line(r, period_key="period") for r in m["rows"]]
    lines += ["", "月頻補充（換手、成本與保守口徑）：", ""]
    for r in m["rows"]:
        if r["id"] == TIMING_ID:
            lines.append(f"- {r['name']}：持有正 2 的天數佔 {_fmt(r.get('in_market_share'))}，共切換 {_fmt(r.get('switches'))} 次；"
                         f"安慰劑採{(r['placebo'] or {}).get('method')}。")
        else:
            lines.append(
                f"- {r['name']}：平均持有 {_fmt(r.get('avg_held'))} 檔、每月換手 {_fmt(r.get('avg_turnover_pct'), '%')}、"
                f"每月成本 {_fmt(r.get('avg_cost_pct_per_month'), '%')}；每月照扣完整 0.685% 的保守口徑年化超額 "
                f"{_fmt(r.get('full_cost_ann_excess_pct'), '%')}；停損出場 {_fmt(r.get('stop_exits'))} 次、出場價過期 {_fmt(r.get('stale_exits'))} 次；"
                f"隨機選股（安慰劑）平均超額為正的比例 {_fmt((r['placebo'] or {}).get('placebo_beats_0050_share'))}。")
    lines += ["", "## 季頻族：本輪新增 7 組（修正版 4 組、年頻持有 3 組）", "", *TABLE_HEAD]
    lines += [_row_line(r, period_key="quarter") for r in q["rows"] if r["round"] == 2]
    lines += ["", "## 季頻族：首輪 21 組用同一把尺重看", "", *TABLE_HEAD]
    lines += [_row_line(r, period_key="quarter") for r in q["rows"] if r["round"] == 1]
    sq, sm = mt["stepm_quarterly"], mt["stepm_monthly"]
    lines += [
        "", "## 多重比較與過擬合診斷", "",
        f"- 季頻 StepM：{sq['summary']} 單步臨界 t 值 {_fmt(sq.get('single_step_critical_t'))}；t 值最高的 5 組："
        + "；".join(f"{x['label']}（t {x['t_stat']}、調整後 p {x['p_adjusted']}）" for x in sq["top"][:5]) + "。",
        f"- 月頻 StepM：{sm['summary']} 單步臨界 t 值 {_fmt(sm.get('single_step_critical_t'))}；"
        + "；".join(f"{x['label']}（t {x['t_stat']}、調整後 p {x['p_adjusted']}）" for x in sm["results"]) + "。",
        (f"- 有效試驗數：季頻 {mt['n_eff_quarterly']['conservative']}（{mt['n_eff_quarterly']['n_trials']} 組、平均相關 "
         f"{_fmt(mt['n_eff_quarterly']['avg_corr'])}）、月頻 {mt['n_eff_monthly']['conservative']}（{mt['n_eff_monthly']['n_trials']} 組、平均相關 "
         f"{_fmt(mt['n_eff_monthly']['avg_corr'])}），合計 {mt['n_eff_total']}；年化夏普的橫斷面標準差 {mt['sharpe_std_ann_across_trials']}。"),
        f"- PBO（季頻全部）：{mt['pbo_quarterly_all'].get('summary') or mt['pbo_quarterly_all'].get('error')}",
        f"- PBO（季頻只看具名策略）：{mt['pbo_quarterly_named_only'].get('summary') or mt['pbo_quarterly_named_only'].get('error')}",
        f"- PBO（月頻）：{mt['pbo_monthly'].get('summary') or mt['pbo_monthly'].get('error')}",
        "", "## 滾動挑選流程（樣本外串接）", "",
    ]
    for fid, label in ((WF_FLOW_Q, "季頻：每季從 28 組具名策略挑過去 12 季最好的一組"),
                       (WF_FLOW_M, "月頻：每月從 7 組月頻策略挑過去 12 個月最好的一組")):
        w = res["flows"][fid]
        v2 = w.get("vs_00631l") or {}
        lines.append(
            f"- {label}：{_fmt(w.get('first_period'))}～{_fmt(w.get('last_period'))}（{_fmt(w.get('n_periods'))} 期）年化 "
            f"{_fmt(w.get('ann_net_pct'), '%')}，含息 0050 {_fmt(w.get('ann_0050_pct'), '%')}，年化超額 {_fmt(w.get('ann_excess_pct'), '%')}"
            f"（單尾 p {_fmt(w.get('p_one_sided'))}、StepM 調整後 p {_fmt((w.get('stepm') or {}).get('p_adjusted'))}）；"
            f"對正 2 年化超額 {_fmt(v2.get('ann_excess_pct'), '%')}；最常被選中："
            + ("；".join(f"{k}（{v} 期）" for k, v in w.get("most_chosen") or []) or "—") + "。")
    lines += ["", "## 規則、出處與偏離來源之處", ""]
    for r in [x for x in q["rows"] if x["round"] == 2] + m["rows"]:
        lines.append(f"- {r['name']}（{r['id']}）：{r['desc']}。出處：{r['source']}"
                     + (f"。與來源不同之處：{r['deviation']}" if r.get("deviation") else "") + "。")
    lines += ["", "## 限制", ""] + [f"- {x}" for x in res["limitations"]]
    lines += ["", "## 首輪結論（同一次執行重算，供對照）", ""] + [f"- {x}" for x in res["round1_conclusions"]]
    lines += ["", res["disclaimer"], ""]
    return "\n".join(lines)


def write_report(res: dict[str, Any], out_dir: Path = REPORT_DIR) -> dict[str, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.date.today().strftime("%Y%m%d")
    md = out_dir / f"strategy_lab_r2_{stamp}.md"
    js = out_dir / f"strategy_lab_r2_{stamp}.json"
    md.write_text(format_markdown(res), encoding="utf-8")
    js.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return {"markdown": str(md), "json": str(js)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="策略實證第二輪（修正版大師規則、月頻策略、StepM／PBO／Deflated Sharpe）")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run", action="store_true", help="跑第二輪實證（會先確認事前登記）")
    g.add_argument("--register", action="store_true", help="只做事前登記，不計算")
    ap.add_argument("--no-ledger", action="store_true", help="不記試驗帳本（離線檢查用）")
    ap.add_argument("--liq-min", type=float, default=sl.LIQ_MIN_VALUE_K, help="20 日均成交金額下限（千元）")
    a = ap.parse_args(argv)
    if a.register:
        store = Store(readonly=True)
        out = register_round2(trial_ledger=default_ledger_path(), data_fingerprint=sl._fingerprint(store),
                              prereg_dir=REPORT_DIR)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    res = run_round2(liq_min_k=a.liq_min, trial_ledger=None if a.no_ledger else default_ledger_path(),
                     record=not a.no_ledger, prereg_dir=None if a.no_ledger else REPORT_DIR)
    if not res.get("ready"):
        print(res.get("error"), file=sys.stderr)
        return 1
    paths = write_report(res)
    print("\n".join(res["conclusions"]))
    print(json.dumps(paths, ensure_ascii=False))
    return 0


__all__ = ["MONTHLY_META", "PREREG_CRITERIA", "bench_series", "feasible_period", "feasible_shuffled_label_placebo", "live_context_monthly",
           "live_picks_monthly", "monthly_prepare", "params_hash", "register_round2", "run_round2",
           "simulate_monthly_feasible", "timing_window_pct"]

if __name__ == "__main__":
    sys.exit(main())
