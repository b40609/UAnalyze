"""林區方法、各家大師策略與成長股參數搜尋：嚴格 Point-in-Time、扣完整成本、對含息 0050 與正 2 的實證。

為什麼有這支（2026-11-28）
- 先前「現有策略扣費後都沒贏含息 0050」只涵蓋 factor_lab 6 組與 sim 5 組預設。使用者要求補跑林區方法、
  其他值得參考的大師方法，以及「讓電腦把成長股策略最佳化到極限」，目標是找出跑贏 0050 與正 2 的策略。
- 這支一次跑完三類，並把「搜尋本身造成的過度擬合」算進結論：
  1. 林區 10 組：依《選股戰略》六類股的精神寫成 8 組，加上 AAII 與 Validea 公開林區篩選的近似版。
  2. 其他大師 11 組：CAN SLIM、神奇公式、葛拉漢防禦型、葛拉漢淨流動資產、12-1 動能、毛利獲利能力加價值、
     Piotroski、巴菲特式長期高 ROE、費雪股價營收比、台股月營收創新高、歐夏尼西趨勢價值。
  3. 成長股參數搜尋 648 組。
  全部在計算前寫死規則並記進試驗帳本（kind=strategy_lab；同一設定重跑不重複記）。
- 兩種「讓電腦挑策略」的流程，都只用過去資料挑、套到下一季（滾動前推）：
  - 參數最佳化：每季從 648 組裡挑過去 12 季對 0050 超額最高的一組。
  - 策略輪動：每季從 21 組具名策略裡挑過去 12 季最好的一組。
  樣本外串接的報酬才是這兩個流程的實力；「整段事後挑最好」的數字只當過度擬合的上限對照。
- 顯著性：對 0050 扣費淨超額做單尾 t 檢定，Bonferroni 門檻 0.05 ÷ 同族試驗數。

口徑（與 factor_lab 一致）
- 再平衡日：法定財報截止日（3/31、5/15、8/14、11/14，遇假日順延）之後第一個交易日；持有 1 季、等權。
- 只用當時已公告的季報（date <= 訊號季）；月營收只用當時已過申報期限（次月 10 日）的月份；
  PE、PB 用進場日收盤價即時計算；動能與 52 週高低只用進場日（含）以前的價格。
- 報酬含官方除權息與減資還原；每季扣完整進出成本 0.685%（手續費 0.1425% x 2、證交稅 0.3%、滑價 0.1%），
  不論前後兩季持股是否重疊都照扣（保守）。
- 母體：收盤價 >= 15 元、進場日前 20 個交易日平均成交金額 >= 1,000 萬元。
- 選不到股票的季度視為持有現金（報酬 0）；出場日缺價（下市等）主口徑剔除，另列「缺價當 -50%」保守口徑。
- 第二基準：元大台灣 50 正 2（00631L，2014-10-31 上市，含 2026-03-31 的 22 比 1 分割還原）。正 2 是每日
  2 倍槓桿，報酬高時波動與回落也約 2 倍，所以同時列夏普值（無風險利率以 0 計）與最大回落。

限制
- 沒有歷史法人預估，也沒有優分析的歷史資料（優分析共識與導航員分類只有 2026-11 起的快照），
  所以成長率全部用「已公告的實際值」；用優分析預估的前瞻策略只能從現在開始記帳追蹤，不能回測。
- 沒有全市場歷史的存貨、現金、有息負債、現金流與機構持股，相關條件改用近似或略過（見各策略說明）。
- 52 週高低與大盤 200 日均線用未還原收盤價；除息造成的小幅落差未修正。
- 已知缺陷（2026-11-29 第二輪查出，舊定義保留不改）：加權指數表 taiex 只有換股月份前後的資料（2025 年以前每年約 104 筆），
  所以舊版 M1「大盤 200 日均線」實際上是「最近 200 筆稀疏樣本的平均」（約涵蓋兩年），不是 200 個交易日。
  第二輪的 M1b 改用 0050 每日還原收盤（series_above_ma，資料不連續就回 None）。
- 歷史統計不代表未來表現，不構成任何投資建議。

第二輪（2026-11-29）
- 對照原著修正的定義放在 NAMED_META_R2（新 ID；舊定義不動，路線 C v1 的規格雜湊引用舊說明文字）。
- 第二輪的完整實證（修正版、年頻持有、月頻策略、StepM／PBO／Deflated Sharpe、事前登記）在 holdings/strategy_lab2.py。

用法（在 uanalyze-mcp 資料夾）
  python -X utf8 -m holdings.strategy_lab --run              跑首輪實證，報告寫到 private/research/
  python -X utf8 -m holdings.strategy_lab --run --no-ledger  不記試驗帳本（離線檢查用）
  python -X utf8 -m holdings.strategy_lab2 --run             跑第二輪實證（含首輪 671 組，一起做多重比較）
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import itertools
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any

from .card import CYCLICAL_INDUSTRIES
from .crash import adjusted_return
from .data_integrity import cross_source_conflicts
from .factor_lab import (
    BENCHMARK_ETF_CODE,
    DEFAULT_ROUNDTRIP_COST_PCT,
    PRICE_SOURCE_TABLES,
    WF_PARAM_SCALES,
    _clean_code,
    _walk_forward_for_strategy,
    build_pit_snapshot,
    quarter_statutory_deadline,
    resolve_post_deadline_trading_day,
    shift_quarter,
)
from .fundamentals import parse_quarter_label, quarter_label
from .portfolio import PRIVATE
from .stat_guard import student_t_one_sided_p
from .store import Store, plausible_adj_factor
from .trial_ledger import default_ledger_path, record_trials_once, summarize_trials

LEDGER_KIND = "strategy_lab"
REPORT_DIR = PRIVATE / "research"
BENCH2_CODE = "00631L"          # 元大台灣 50 正 2
LIQ_MIN_VALUE_K = 10_000.0      # 進場日前 20 個交易日平均成交金額下限（千元）＝ 1,000 萬元
LIQ_WINDOW_DAYS = 20
MIN_MARKET_COVERAGE = 1400      # 單一再平衡日至少要有幾檔收盤價（與 factor_lab 相同）
TRAIN_QUARTERS = 12             # 滾動前推：每季用過去幾季的成績挑
MIN_TRAIN_AVG_PICKS = 5.0       # 訓練期平均持股檔數下限，避免挑到只選中一兩檔的偶然組合
MISSING_EXIT_CONSERVATIVE_PCT = -50.0
ALPHA = 0.05
FEATURE_COVERAGE_MIN = 0.3      # 某特徵在母體的可得比例達 30% 才把該季納入需要它的策略
TOP_N = 20                      # 成長股搜尋的取樣檔數
MASTER_TOP_N = 30               # 排名型大師策略的持股檔數
TV_TOP_N = 25                   # 歐夏尼西趨勢價值的持股檔數
MA_DAYS = 200
DISCLAIMER = (
    "客觀免責聲明：本實證只用已公告的歷史財報、月營收與收盤價計算，報酬已扣交易成本；"
    "歷史統計不代表未來表現，不構成任何有價證券或 ETF 的投資建議。"
)
SRC_SEARCH_NOTE = "依公開摘要整理（原文頁面未能讀取，門檻細節待驗證）"

NAMED_META: dict[str, dict[str, Any]] = {
    # ── 林區 ──
    "L1_peg": {
        "family": "林區", "name": "PEG 低於 1", "needs": "eps_g1",
        "desc": "近四季 EPS 年增 15～50%、本益比 ÷ 成長率 <= 1、負債比 <= 60%（金融業除外）",
        "source": "林區《選股戰略》：合理本益比約等於成長率；成長率超過 50% 難以持續",
    },
    "L2_div_adj_peg": {
        "family": "林區", "name": "股息調整 PEG", "needs": "eps_cagr3",
        "desc": "（3 年 EPS 年化成長率 + 近一年殖利率）÷ 本益比 >= 2、負債比 <= 60%",
        "source": "林區《選股戰略》股息調整 PEG；AAII 林區篩選取本益比 ÷（成長 + 殖利率）<= 0.5（同義）",
    },
    "L3_fast_grower": {
        "family": "林區", "name": "快速成長股", "needs": "eps_cagr3",
        "desc": "3 年 EPS 年化成長 20～60%、近四季 EPS 年增 >= 20%、本益比 ÷ 3 年成長率 <= 1、負債比 <= 50%、"
                "單季營收年增 >= 10%、近 4 季 EPS 皆為正",
        "source": "林區六類股之快速成長股（年成長 20～25% 以上、資產負債表健全、本益比不超過成長率）",
    },
    "L4_stalwart": {
        "family": "林區", "name": "大型穩健成長股", "needs": "eps_cagr3",
        "desc": "市值前 20%、3 年 EPS 年化成長 10～25%、本益比 <= 20、近一年殖利率 >= 2%、近 4 季 EPS 皆為正",
        "source": "林區六類股之穩健成長股（大型、年成長約 10～12% 以上）",
    },
    "L5_asset_play": {
        "family": "林區", "name": "資產股", "needs": None,
        "desc": "股價淨值比 <= 0.8、流動資產減總負債為正、近四季 EPS 為正、負債比 <= 50%",
        "source": "林區六類股之資產股（市場低估的資產）",
    },
    "L6_turnaround": {
        "family": "林區", "name": "轉機股", "needs": "eps_g1",
        "desc": "一年前近四季 EPS <= 0、現在 > 0、最近 2 季 EPS 皆為正、負債比 <= 60%、股價淨值比 <= 2",
        "source": "林區六類股之轉機股",
    },
    "L7_cyclical_recovery": {
        "family": "林區", "name": "景氣循環復甦", "needs": "ttm8",
        "desc": "景氣循環產業、前一年近四季 EPS 衰退、現在近四季 EPS 年增 >= 10% 且為正、股價淨值比 <= 1.5",
        "source": "林區六類股之景氣循環股（在獲利由谷底回升時介入）",
    },
    "L8_lynch_checklist": {
        "family": "林區", "name": "林區綜合清單", "needs": "eps_cagr3",
        "desc": "3 年 EPS 年化成長 15～50%、本益比 ÷ 3 年成長率 <= 1、負債比 <= 40%、近 4 季 EPS 皆為正、"
                "單季營收年增 >= 10%、市值低於母體中位數、本益比 <= 25",
        "source": "林區《選股戰略》最後檢查清單的可量化部分（成長、估值、負債、偏好中小型）",
    },
    "L9_aaii_lynch": {
        "family": "林區", "name": "AAII 林區篩選（近似）", "needs": "eps_cagr3",
        "desc": "本益比 ÷（3 年 EPS 年化成長 + 殖利率）<= 0.5、3 年成長 <= 50%、本益比低於同產業中位數、"
                "本益比低於自身過去 5 年平均、負債比低於同產業中位數；排除金融與建材營造（機構持股比例無資料，略過）",
        "source": f"AAII Lynch screen（{SRC_SEARCH_NOTE}）",
    },
    "L10_validea_lynch": {
        "family": "林區", "name": "Validea 林區 P/E/G（近似）", "needs": "eps_cagr3",
        "desc": "依 3 年 EPS 年化成長分類：20～50% 快速成長股要求 PEG <= 1；10～20% 且市值前 30% 的穩健成長股要求 PEG <= 1；"
                "10% 以下且殖利率高於母體中位數的緩慢成長股要求（成長 + 殖利率）÷ 本益比 >= 1；"
                "三類都要求負債比 <= 44%（約當負債權益比 0.8）（存貨、淨現金無全市場歷史資料，略過）",
        "source": f"Validea Peter Lynch P/E/Growth Investor（{SRC_SEARCH_NOTE}）",
    },
    # ── 其他大師 ──
    "M1_canslim": {
        "family": "大師", "name": "歐尼爾 CAN SLIM（近似）", "needs": "eps_cagr3",
        "desc": "最近一季 EPS 年增 >= 25%、3 年 EPS 年化成長 >= 25%、ROE >= 17%、股價在 52 週高點 15% 以內、"
                "近 12 個月報酬排名前 20%、大盤收盤在 200 日均線之上（否則持有現金）（機構認同度、籌碼面略過）",
        "source": "William O'Neil《笑傲股市》CAN SLIM",
    },
    "M2_magic_formula": {
        "family": "大師", "name": "葛林布雷神奇公式（近似）", "needs": None,
        "desc": "排除金融與油電燃氣、市值前 70%；依「營業利益 ÷（市值 + 總負債）」與「營業利益 ÷（總資產 − 流動負債）」"
                "兩項排名相加，取前 30 檔（企業價值與投入資本以財報科目近似）",
        "source": "Joel Greenblatt《打敗大盤的獲利公式》",
    },
    "M3_graham_defensive": {
        "family": "大師", "name": "葛拉漢防禦型", "needs": "eps_cagr3",
        "desc": "市值前 30%、流動比率 >= 2、近 3 年每年近四季 EPS 皆為正、近一年有配息、3 年 EPS 成長為正、"
                "本益比 <= 15、本益比 x 股價淨值比 <= 22.5",
        "source": "Benjamin Graham《智慧型股票投資人》防禦型投資人選股準則",
    },
    "M4_graham_netnet": {
        "family": "大師", "name": "葛拉漢淨流動資產", "needs": None,
        "desc": "股價 <= 每股（流動資產 − 總負債）的三分之二",
        "source": "Benjamin Graham 淨流動資產（net-net）",
    },
    "M5_momentum_12_1": {
        "family": "大師", "name": "12-1 動能", "needs": None,
        "desc": "依「12 個月前到 1 個月前」的還原報酬排名，取前 30 檔",
        "source": "Jegadeesh & Titman（1993）動能因子",
    },
    "M6_gross_profit_value": {
        "family": "大師", "name": "毛利獲利能力加價值", "needs": None,
        "desc": "排除金融；依「近四季毛利 ÷ 總資產」與「淨值 ÷ 市值」兩項排名相加，取前 30 檔",
        "source": "Robert Novy-Marx（2013）The Other Side of Value",
    },
    "M7_piotroski": {
        "family": "大師", "name": "Piotroski 高 F 分低淨值比", "needs": None,
        "desc": "股價淨值比在母體最低 20%、公開版 F 分 >= 滿分減 1（金融業除外）",
        "source": "Joseph Piotroski（2000）",
    },
    "M8_buffett_quality": {
        "family": "大師", "name": "巴菲特式長期高 ROE（近似）", "needs": "eps_cagr3",
        "desc": "近 3 年每年 ROE >= 15%、負債比 <= 50%、3 年 EPS 成長為正、近 4 季 EPS 皆為正、本益比 <= 25（金融業除外）",
        "source": "Hagstrom《巴菲特勝券在握》可量化部分",
    },
    "M9_fisher_psr": {
        "family": "大師", "name": "費雪股價營收比", "needs": "eps_g1",
        "desc": "股價營收比 <= 0.75、近四季營收年增 >= 15%、近四季淨利率 >= 5%、負債比 <= 40%（金融業除外）",
        "source": "Kenneth Fisher《超級強勢股》",
    },
    "M10_tw_revenue_high": {
        "family": "大師", "name": "台股月營收創新高動能", "needs": None,
        "desc": "最新可得月營收為近 12 個月新高、近 3 個月月營收年增平均 >= 20%、近四季 EPS 為正（金融業除外）",
        "source": "台股常見的月營收動能做法",
    },
    "M11_trending_value": {
        "family": "大師", "name": "歐夏尼西趨勢價值（近似）", "needs": None,
        "desc": "盈餘殖利率、淨值市值比、營收市值比、殖利率四項百分位平均取母體前 10%，再依近 6 個月還原報酬取前 25 檔"
                "（EV/EBITDA、股價現金流比無全市場歷史資料，略過）",
        "source": "James O'Shaughnessy《What Works on Wall Street》Trending Value",
    },
}
NAMED_ORDER = tuple(NAMED_META)

# ── 第二輪（2026-11-29）：對照原著修正的定義，一律用新 ID；上面的舊定義不動 ─────────────────
# 為什麼不直接改舊定義：路線 C v1 紙上帳本的規格雜湊引用 NAMED_META 的說明文字，首輪報告也要能重現。
# 逐項依據見 private/competitors/guru_oss_overfit_20261129.md 第 1.2 節；資料不足而略過的部分寫在各策略說明。
# 資料限制（2026-11-29 實查 market.db）：全市場歷史季報（fin_market，2013Q1 起）只有流動／非流動的資產與負債合計，
# 沒有現金、短期借款、不動產廠房設備、折舊攤銷與現金流量；fin／fin_detail 只有近 5 季約 60 檔，不能回測。
SRC_AAII_NOTE = "AAII 原文頁面被機器人驗證擋下未能讀取，7 年與 3% 門檻取自搜尋摘要，待驗證"
NAMED_META_R2: dict[str, dict[str, Any]] = {
    "M1b_canslim_full": {
        "family": "大師", "name": "歐尼爾 CAN SLIM（補營收與逐年成長）", "needs": "eps_cagr3", "hold": "1Q", "fixes": "M1_canslim",
        "desc": "最近一季 EPS 年增 >= 25% 且單季營收年增 >= 25%、近 3 年每一年的近四季 EPS 年增皆 >= 25%、ROE >= 17%、"
                "股價在 52 週高點 15% 以內、近 12 個月報酬排名前 20%、0050 還原收盤在 200 個交易日均線之上（否則持有現金）"
                "（機構認同度、籌碼面略過；舊版用的加權指數表只有換股月份的資料，200 日線改用 0050 每日還原收盤計算）",
        "source": "William O'Neil《笑傲股市》CAN SLIM；C 要求營收同步成長、A 要求每年成長，依調研報告 1.2 節補上",
    },
    "M2b_magic_formula_ev": {
        "family": "大師", "name": "葛林布雷神奇公式（企業價值修正）", "needs": None, "hold": "1Q", "fixes": "M2_magic_formula",
        "desc": "排除金融與油電燃氣、市值前 70%；依「營業利益 ÷（市值 + 非流動負債）」與「營業利益 ÷（淨營運資金 + 非流動資產）」"
                "兩項排名相加，取前 30 檔。企業價值改用非流動負債近似有息負債，不再把應付帳款與合約負債算進去；"
                "現金、短期借款與固定資產淨額沒有全市場歷史資料，所以沒有扣現金、沒有加短期借款，"
                "投入資本也無法排除現金與商譽（淨營運資金 + 非流動資產 等於舊版的 總資產 − 流動負債）",
        "source": "Joel Greenblatt《打敗大盤的獲利公式》：盈餘殖利率 = EBIT ÷ 企業價值、資本報酬率 = EBIT ÷（淨營運資金 + 淨固定資產）"
                  "（定義引自 en.wikipedia.org/wiki/Magic_formula_investing；原書頁碼待驗證）",
    },
    "M3b_graham_defensive_7y": {
        "family": "大師", "name": "葛拉漢防禦型（7 年版）", "needs": "eps7", "hold": "1Q", "fixes": "M3_graham_defensive",
        "desc": "市值前 30%、流動比率 >= 2、非流動負債 <=（流動資產 − 流動負債）、近 7 年每年近四季 EPS 皆為正、"
                "近 7 年每年都有除權息、6 年間 EPS 年化成長 >= 3%、股價 ÷ 近 3 年平均 EPS <= 15、"
                "該本益比 x 股價淨值比 <= 22.5（長期負債以非流動負債近似；季報自 2013Q1 起，所以最早從 2019Q4 開始）",
        "source": f"Benjamin Graham《智慧型股票投資人》防禦型投資人準則，年數採 AAII 放寬的 7 年版（{SRC_AAII_NOTE}）",
    },
    "M11b_trending_value_vc5": {
        "family": "大師", "name": "歐夏尼西趨勢價值（五項價值）", "needs": None, "hold": "1Q", "fixes": "M11_trending_value",
        "desc": "盈餘殖利率、淨值市值比、營收市值比、殖利率、營業利益 ÷ 企業價值五項百分位平均取母體前 10%，再依近 6 個月還原報酬取前 25 檔"
                "（營業利益 ÷ 企業價值是 EV/EBITDA 的近似：沒有折舊攤銷資料、企業價值 = 市值 + 非流動負債；"
                "股價現金流比沒有全市場歷史現金流量資料，略過；殖利率不含庫藏股）",
        "source": "James O'Shaughnessy《What Works on Wall Street》Trending Value（VC2 六項；規則引自 validea.com/james-p-oshaughnessy）",
    },
    "M2c_magic_formula_ev_annual": {
        "family": "大師", "name": "神奇公式（企業價值修正，年頻持有）", "needs": None, "hold": "1Y", "base": "M2b_magic_formula_ev",
        "desc": "選股同「神奇公式（企業價值修正）」，但只在每年年報截止日（3/31）後首個交易日換股，買進持有 4 季",
        "source": "Greenblatt 原著每檔持有約一年（magicformulainvesting.com 常見問答）",
    },
    "M7b_piotroski_annual": {
        "family": "大師", "name": "Piotroski 高 F 分低淨值比（年頻持有）", "needs": None, "hold": "1Y", "base": "M7_piotroski",
        "desc": "選股同「Piotroski 高 F 分低淨值比」，但只在每年年報截止日（3/31）後首個交易日換股，買進持有 4 季",
        "source": "Joseph Piotroski（2000）：年報公告後進場、持有一年",
    },
    "M11c_trending_value_vc5_annual": {
        "family": "大師", "name": "趨勢價值（五項價值，年頻持有）", "needs": None, "hold": "1Y", "base": "M11b_trending_value_vc5",
        "desc": "選股同「歐夏尼西趨勢價值（五項價值）」，但只在每年年報截止日（3/31）後首個交易日換股，買進持有 4 季",
        "source": "O'Shaughnessy 原著每年換股一次",
    },
}
R2_QUARTERLY: tuple[str, ...] = tuple(s for s, m in NAMED_META_R2.items() if m["hold"] == "1Q")
R2_ANNUAL: tuple[str, ...] = tuple(s for s, m in NAMED_META_R2.items() if m["hold"] == "1Y")

# 成長股策略搜尋的 6 個維度（3 x 3 x 4 x 3 x 2 x 3 = 648 組）
GRID_DIMS: dict[str, tuple[Any, ...]] = {
    "eps_min": (0.0, 15.0, 25.0),           # 近四季 EPS 年增下限（%），0 表示不限
    "rev_min": (0.0, 15.0, 30.0),           # 近 3 個月月營收年增平均下限（%），0 表示不限
    "val": ("none", "pe25", "peg15", "peg10"),  # 估值：不限／本益比 <= 25／PEG <= 1.5／PEG <= 1.0
    "quality": ("none", "roe10", "margins_up"),  # 品質：不限／ROE >= 10%／毛利率與營益率皆未年減
    "mom": ("none", "pos12m"),              # 動能：不限／近 12 個月還原報酬 > 0
    "rank": ("all", "top20_rev", "top20_eps"),  # 全部等權／取營收年增前 20 檔／取 EPS 年增前 20 檔
}
VAL_LABELS = {"none": "不限", "pe25": "本益比 <= 25", "peg15": "PEG <= 1.5", "peg10": "PEG <= 1"}
QUALITY_LABELS = {"none": "不限", "roe10": "ROE >= 10%", "margins_up": "毛利率與營益率未年減"}
MOM_LABELS = {"none": "不限", "pos12m": "近 12 個月報酬 > 0"}
RANK_LABELS = {"all": "全部等權", "top20_rev": "營收年增前 20 檔", "top20_eps": "EPS 年增前 20 檔"}


def grid_configs() -> list[dict[str, Any]]:
    keys = list(GRID_DIMS)
    return [dict(zip(keys, combo, strict=True)) for combo in itertools.product(*(GRID_DIMS[k] for k in keys))]


def config_id(cfg: dict[str, Any]) -> str:
    return "G|" + "|".join(f"{k}={cfg[k]}" for k in GRID_DIMS)


def describe_config(cfg: dict[str, Any]) -> str:
    parts = [
        f"EPS 年增 >= {cfg['eps_min']:g}%" if cfg["eps_min"] > 0 else "EPS 年增不限",
        f"月營收年增 >= {cfg['rev_min']:g}%" if cfg["rev_min"] > 0 else "月營收年增不限",
        f"估值{VAL_LABELS[cfg['val']]}",
        f"品質{QUALITY_LABELS[cfg['quality']]}",
        f"動能{MOM_LABELS[cfg['mom']]}",
        RANK_LABELS[cfg["rank"]],
    ]
    return "、".join(parts)


# ── 一、資料載入（全部唯讀） ─────────────────────────────────────────────────

def _chunks(xs: list[str], n: int) -> list[list[str]]:
    return [xs[i:i + n] for i in range(0, len(xs), n)]


def _trading_days(store: Store) -> list[str]:
    days = {r[0] for r in store.db.execute("SELECT date FROM taiex")}
    days |= {r[0] for r in store.db.execute("SELECT DISTINCT date FROM market_quotes")}
    return sorted(d for d in days if d)


def _load_prices_for_dates(store: Store, dates: list[str]) -> tuple[dict[str, dict[str, float]], list[dict[str, Any]]]:
    """只載入需要的日期；跨來源收盤價相差超過 1.5% 的槽位剔除（與 factor_lab 相同的防呆）。正 2 另外載入。"""
    want = sorted(set(dates))
    src_rows: list[tuple[str, list[dict[str, Any]]]] = []
    for tbl in PRICE_SOURCE_TABLES:
        rows: list[dict[str, Any]] = []
        for chunk in _chunks(want, 400):
            q = f"SELECT code, date, close FROM {tbl} WHERE close > 0 AND date IN ({','.join('?' * len(chunk))})"
            rows.extend(
                {"code": r[0], "date": r[1], "close": float(r[2])}
                for r in store.db.execute(q, chunk)
                if _clean_code(r[0]) or r[0] == BENCH2_CODE
            )
        src_rows.append((tbl, rows))
    px: dict[str, dict[str, float]] = {}
    for _tbl, rows in src_rows:
        for r in rows:
            px.setdefault(r["date"], {})[r["code"]] = r["close"]
    conflicts = cross_source_conflicts(src_rows, tol_pct=1.5)
    for cf in conflicts:
        px.get(cf["date"], {}).pop(cf["code"], None)
    return px, conflicts


def _coverage_by_date(store: Store, dates: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for chunk in _chunks(sorted(set(dates)), 400):
        q = f"SELECT date, COUNT(*) FROM market_quotes WHERE close > 0 AND date IN ({','.join('?' * len(chunk))}) GROUP BY date"
        for d, n in store.db.execute(q, chunk):
            out[d] = int(n)
    return out


def _liquidity_map(store: Store, d0: str, trading_days: list[str]) -> dict[str, float]:
    """進場日（含）前 LIQ_WINDOW_DAYS 個交易日的平均成交金額（千元；停牌日以 0 計）。"""
    i = bisect.bisect_right(trading_days, d0)
    window = trading_days[max(0, i - LIQ_WINDOW_DAYS):i]
    if not window:
        return {}
    q = (
        "SELECT code, SUM(close * volume) FROM market_quotes "
        f"WHERE close > 0 AND volume > 0 AND date IN ({','.join('?' * len(window))}) GROUP BY code"
    )
    return {c: float(v) / len(window) for c, v in store.db.execute(q, window) if v is not None}


def _hi_lo_52w(store: Store, d_from: str, d0: str) -> dict[str, tuple[float, float]]:
    q = "SELECT code, MAX(close), MIN(close) FROM market_quotes WHERE close > 0 AND date > ? AND date <= ? GROUP BY code"
    return {c: (float(h), float(lo)) for c, h, lo in store.db.execute(q, (d_from, d0)) if h and lo}


def _date_on_or_before(trading_days: list[str], target: str) -> str | None:
    i = bisect.bisect_right(trading_days, target)
    return trading_days[i - 1] if i > 0 else None


def _days_before(trading_days: list[str], d0: str, days: int) -> str | None:
    return _date_on_or_before(trading_days, (dt.date.fromisoformat(d0) - dt.timedelta(days=days)).isoformat())


def market_above_ma(taiex: list[tuple[str, float]], d0: str, n: int = MA_DAYS) -> bool | None:
    """加權指數在 d0（含）收盤是否高於 n 日均線；資料不足回 None。"""
    dates = [d for d, _ in taiex]
    i = bisect.bisect_right(dates, d0)
    if i < n:
        return None
    closes = [c for _, c in taiex[i - n:i]]
    return closes[-1] > sum(closes) / n


def revenue_available_month(d0: str) -> str:
    """進場日 d0 當天「已過申報期限」的最後一個月份（月營收法定次月 10 日前申報；10 日當天視為隔日才可用）。"""
    d = dt.date.fromisoformat(d0)
    y, m = d.year, d.month - (1 if d.day > 10 else 2)
    while m <= 0:
        m += 12
        y -= 1
    return f"{y:04d}-{m:02d}"


def _prev_month(ym: str) -> str:
    y, m = int(ym[:4]), int(ym[5:7]) - 1
    if m == 0:
        y, m = y - 1, 12
    return f"{y:04d}-{m:02d}"


def _recent_months(rows: list[tuple[str, float | None, float | None]], avail: str, n: int) -> list[tuple[str, float | None, float | None]] | None:
    """截至可得月份（或前一個月）的連續 n 個月；不連續或停在更早月份回 None（不拿舊資料充當最新）。"""
    if not rows:
        return None
    dates = [r[0] for r in rows]
    i = bisect.bisect_right(dates, avail)
    if i < n:
        return None
    last = rows[i - n:i]
    if last[-1][0] not in (avail, _prev_month(avail)):
        return None
    for a, b in itertools.pairwise(last):
        if _prev_month(b[0]) != a[0]:
            return None
    return last


def rev_3m_yoy(rows: list[tuple[str, float | None, float | None]], avail: str) -> float | None:
    """最近 3 個已可得月份的月營收年增率平均。"""
    last3 = _recent_months(rows, avail, 3)
    if not last3 or any(r[2] is None for r in last3):
        return None
    return round(sum(float(r[2]) for r in last3) / 3.0, 2)  # type: ignore[arg-type]


def rev_new_high_12m(rows: list[tuple[str, float | None, float | None]], avail: str) -> bool:
    """最新可得月營收是否為近 12 個月最高（含當月）。"""
    last12 = _recent_months(rows, avail, 12)
    if not last12 or any(r[1] is None for r in last12):
        return False
    vals = [float(r[1]) for r in last12]  # type: ignore[arg-type]
    return vals[-1] >= max(vals)


def _sum4(by_q: dict[str, Any], ql: str | None) -> float | None:
    p = parse_quarter_label(ql) if ql else None
    if not p:
        return None
    vals = [by_q.get(quarter_label(*shift_quarter(p[0], p[1], -k))) for k in range(4)]
    if any(v is None for v in vals):
        return None
    return round(sum(float(v) for v in vals), 4)  # type: ignore[arg-type]


def _ttm(eps_by_q: dict[str, float | None], ql: str) -> float | None:
    return _sum4(eps_by_q, ql)


def _q_shift(ql: str, k: int) -> str | None:
    p = parse_quarter_label(ql)
    return quarter_label(*shift_quarter(p[0], p[1], k)) if p else None


def _pct(a: float | None, b: float | None) -> float | None:
    return round((a / b - 1.0) * 100.0, 2) if (a is not None and b is not None and a > 0 and b > 0) else None


def stock_features(
    rec: dict[str, Any],
    *,
    q_sig: str,
    rows_by_q: dict[str, dict[str, Any]],
    adj_events: list[dict[str, Any]],
    rev_rows: list[tuple[str, float | None, float | None]],
    rev_avail: str,
    px_hist: dict[str, tuple[str | None, float | None]],
    hilo: tuple[float, float] | None,
    liq_k: float | None,
    pe_own_avg: float | None,
) -> dict[str, Any]:
    """單一標的於訊號季 q_sig、進場日 rec['entry_date'] 的特徵（只用當時可得資料）。

    px_hist：{"1y": (日期, 價), "1m": (...), "6m": (...)}，皆為進場日以前的未還原收盤價。
    """
    d0 = rec["entry_date"]
    price = float(rec["entry_price"])

    def col(name: str) -> dict[str, Any]:
        return {q: r.get(name) for q, r in rows_by_q.items()}

    eps_by_q = col("eps_q")
    q4, q8, q12 = _q_shift(q_sig, -4), _q_shift(q_sig, -8), _q_shift(q_sig, -12)
    ttm0 = _ttm(eps_by_q, q_sig)
    ttm4 = _ttm(eps_by_q, q4) if q4 else None
    ttm8 = _ttm(eps_by_q, q8) if q8 else None
    ttm12 = _ttm(eps_by_q, q12) if q12 else None
    eps_g1 = _pct(ttm0, ttm4)
    eps_cagr3 = (
        round(((ttm0 / ttm12) ** (1.0 / 3.0) - 1.0) * 100.0, 2)
        if (ttm0 is not None and ttm12 is not None and ttm0 > 0 and ttm12 > 0) else None
    )
    q_eps_yoy = _pct(eps_by_q.get(q_sig), eps_by_q.get(q4) if q4 else None)
    pe = rec.get("pe_pit")
    pb = rec.get("pb_pit")
    peg1 = round(pe / eps_g1, 3) if (pe and pe > 0 and eps_g1 and eps_g1 > 0) else None
    peg3 = round(pe / eps_cagr3, 3) if (pe and pe > 0 and eps_cagr3 and eps_cagr3 > 0) else None
    # 近一年殖利率：過去 365 天內除權息事件的 (1 - 參考價 / 前收) 加總（含股票股利的價值，屬近似）
    lo = (dt.date.fromisoformat(d0) - dt.timedelta(days=365)).isoformat()
    yld = 0.0
    for ev in adj_events:
        if ev.get("kind") == "ex" and lo < (ev.get("date") or "") <= d0:
            pre, ref = ev.get("pre_close"), ev.get("ref_price")
            if pre and ref and pre > 0 and 0 < ref <= pre:
                yld += (1.0 - float(ref) / float(pre)) * 100.0
    yld = round(yld, 2)
    lynch_ratio = round((eps_cagr3 + yld) / pe, 3) if (eps_cagr3 is not None and pe and pe > 0) else None
    q_labels = [_q_shift(q_sig, -k) for k in range(4)]
    eps_last4 = [eps_by_q.get(q) if q else None for q in q_labels]
    last4_pos = all(v is not None and v > 0 for v in eps_last4)
    last2_pos = all(v is not None and v > 0 for v in eps_last4[:2])
    fm_row = rows_by_q.get(q_sig) or {}
    shares_k = ncav_ps = mcap_k = None
    sc_cap = fm_row.get("share_capital")
    if sc_cap and sc_cap > 0:
        shares_k = float(sc_cap) / 10.0  # 股本（千元）÷ 面額 10 元 ＝ 千股
        ca, tl = fm_row.get("current_assets"), fm_row.get("total_liab")
        if ca is not None and tl is not None:
            ncav_ps = round((float(ca) - float(tl)) / shares_k, 3)
        mcap_k = round(price * shares_k, 1)
    # ROE 歷史（近四季母公司淨利 ÷ 期末母公司權益），訊號季、4 季前、8 季前
    ni_by_q = col("net_parent_q")

    def _roe_at(ql: str | None) -> float | None:
        if not ql:
            return None
        ni = _sum4(ni_by_q, ql)
        eq = (rows_by_q.get(ql) or {}).get("equity_parent")
        return round(ni / float(eq) * 100.0, 2) if (ni is not None and eq and eq > 0) else None

    roe_y0, roe_y1, roe_y2 = _roe_at(q_sig), _roe_at(q4), _roe_at(q8)
    rev_ttm = _sum4(col("revenue_q"), q_sig)
    rev_ttm4 = _sum4(col("revenue_q"), q4) if q4 else None
    gp_ttm = _sum4(col("gross_q"), q_sig)
    op_ttm = _sum4(col("op_inc_q"), q_sig)
    ta, cl, tl = fm_row.get("total_assets"), fm_row.get("current_liab"), fm_row.get("total_liab")
    gpa = round(gp_ttm / float(ta), 4) if (gp_ttm is not None and ta and ta > 0) else None
    ey = round(op_ttm / (mcap_k + float(tl)), 4) if (op_ttm is not None and mcap_k and tl is not None and mcap_k + tl > 0) else None
    cap_emp = (float(ta) - float(cl)) if (ta and cl is not None) else None
    roc = round(op_ttm / cap_emp, 4) if (op_ttm is not None and cap_emp and cap_emp > 0) else None
    psr = round(mcap_k / rev_ttm, 3) if (mcap_k and rev_ttm and rev_ttm > 0) else None
    # ── 第二輪新增特徵（舊策略不讀這些欄位） ──
    # 企業價值近似：市值 + 非流動負債（有息負債的近似；不含應付帳款、合約負債等流動負債，現金無資料所以沒扣）
    ncl = fm_row.get("non_current_liab")
    ev_k = (mcap_k + max(0.0, float(ncl))) if (mcap_k and ncl is not None) else None
    ey_ev = round(op_ttm / ev_k, 4) if (op_ttm is not None and ev_k and ev_k > 0) else None
    ca_v = fm_row.get("current_assets")
    lt_debt_ok = (float(ncl) <= float(ca_v) - float(cl)) if (ncl is not None and ca_v is not None and cl is not None) else None
    q16, q20, q24 = _q_shift(q_sig, -16), _q_shift(q_sig, -20), _q_shift(q_sig, -24)
    ttm16 = _ttm(eps_by_q, q16) if q16 else None
    ttm20 = _ttm(eps_by_q, q20) if q20 else None
    ttm24 = _ttm(eps_by_q, q24) if q24 else None
    ttm_7y = (ttm0, ttm4, ttm8, ttm12, ttm16, ttm20, ttm24)
    eps7_ready = all(v is not None for v in ttm_7y)
    eps7_all_pos = eps7_ready and all(v > 0 for v in ttm_7y)  # type: ignore[operator]
    eps_cagr6 = (
        round(((ttm0 / ttm24) ** (1.0 / 6.0) - 1.0) * 100.0, 2)
        if (ttm0 is not None and ttm24 is not None and ttm0 > 0 and ttm24 > 0) else None
    )
    avg3 = (ttm0 + ttm4 + ttm8) / 3.0 if all(v is not None for v in (ttm0, ttm4, ttm8)) else None  # type: ignore[operator]
    pe_avg3 = round(price / avg3, 2) if (avg3 is not None and avg3 > 0) else None
    d0_date = dt.date.fromisoformat(d0)
    div_years7 = 0
    for y in range(7):
        hi_d = (d0_date - dt.timedelta(days=365 * y)).isoformat()
        lo_d = (d0_date - dt.timedelta(days=365 * (y + 1))).isoformat()
        if any(ev.get("kind") == "ex" and lo_d < (ev.get("date") or "") <= hi_d and ev.get("pre_close") and ev.get("ref_price")
               and 0 < ev["ref_price"] < ev["pre_close"] for ev in adj_events):
            div_years7 += 1

    def _mom(a_key: str, b_key: str | None) -> float | None:
        da, pa = px_hist.get(a_key, (None, None))
        if b_key is None:
            db, pb_ = d0, price
        else:
            db, pb_ = px_hist.get(b_key, (None, None))
        if not (da and pa and db and pb_) or da >= db:
            return None
        return adjusted_return(pa, pb_, adj_events, da, db)[0]

    industry = rec.get("industry") or ""
    hi52, lo52 = hilo if hilo else (None, None)
    return {
        "code": rec["code"],
        "price": price,
        "industry": industry,
        "sector_type": rec.get("sector_type"),
        "pe": pe,
        "pb": pb,
        "roe": rec.get("roe_ttm_pct"),
        "roe_y0": roe_y0,
        "roe_y1": roe_y1,
        "roe_y2": roe_y2,
        "gm_yoy_pp": rec.get("gm_yoy_pp"),
        "om_yoy_pp": rec.get("om_yoy_pp"),
        "rev_q_yoy": rec.get("rev_q_yoy_pct"),
        "debt_ratio": rec.get("debt_ratio_pct"),
        "current_ratio": rec.get("current_ratio"),
        "net_margin_ttm": rec.get("net_margin_ttm"),
        "f_score": rec.get("f_score"),
        "f_score_max": rec.get("f_score_max"),
        "ttm0": ttm0,
        "ttm4": ttm4,
        "ttm8": ttm8,
        "ttm12": ttm12,
        "eps_g1": eps_g1,
        "eps_cagr3": eps_cagr3,
        "q_eps_yoy": q_eps_yoy,
        "peg1": peg1,
        "peg3": peg3,
        "yld": yld,
        "lynch_ratio": lynch_ratio,
        "last4_pos": last4_pos,
        "last2_pos": last2_pos,
        "mcap_k": mcap_k,
        "ncav_ps": ncav_ps,
        "sales_yoy_ttm": _pct(rev_ttm, rev_ttm4),
        "gpa": gpa,
        "ey": ey,
        "roc": roc,
        "psr": psr,
        "rev_3m_yoy": rev_3m_yoy(rev_rows, rev_avail),
        "rev_new_high": rev_new_high_12m(rev_rows, rev_avail),
        "mom12": _mom("1y", None),
        "mom12_1": _mom("1y", "1m"),
        "mom6": _mom("6m", None),
        "near_high": round(price / hi52, 4) if hi52 else None,
        "above_low": round(price / lo52, 4) if lo52 else None,
        "pe_own_avg": pe_own_avg,
        "liq_k": liq_k,
        "cyclical": rec.get("business_model_id") == "commodity_cyclical" or industry in CYCLICAL_INDUSTRIES,
        # 第二輪
        "ey_ev": ey_ev,
        "lt_debt_ok": lt_debt_ok,
        "eps7": 1.0 if eps7_ready else None,  # 只當「7 年資料齊不齊」的旗標，供起算季判斷
        "eps7_all_pos": eps7_all_pos,
        "eps_cagr6": eps_cagr6,
        "pe_avg3": pe_avg3,
        "div_years7": div_years7,
        "eps_g_y2": _pct(ttm4, ttm8),
        "eps_g_y3": _pct(ttm8, ttm12),
    }


# ── 二、每季母體脈絡（排名、分位、產業中位數） ─────────────────────────────

def _quantile(sorted_vals: list[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    k = min(len(sorted_vals) - 1, max(0, int(len(sorted_vals) * q)))
    return sorted_vals[k]


def _pct_rank(feats: list[dict[str, Any]], key: str, *, higher_better: bool = True) -> dict[str, float]:
    """百分位（0～100）；缺值不給。"""
    vals = sorted((f[key], f["code"]) for f in feats if f.get(key) is not None)
    n = len(vals)
    if n == 0:
        return {}
    out = {}
    for i, (_v, c) in enumerate(vals):
        p = (i / (n - 1) * 100.0) if n > 1 else 50.0
        out[c] = p if higher_better else 100.0 - p
    return out


def _general(f: dict[str, Any]) -> bool:
    return f.get("sector_type") in (None, "general") and "金融" not in (f.get("industry") or "")


def quarter_context(feats: list[dict[str, Any]], *, market_up: bool | None,
                    market_up_r2: bool | None = None) -> dict[str, Any]:
    """market_up：舊版 M1 用的加權指數判斷（保留原樣）；market_up_r2：第二輪 M1b 用的 0050 還原收盤 200 日線判斷。"""
    mc = sorted(f["mcap_k"] for f in feats if f.get("mcap_k"))
    pbs = sorted(f["pb"] for f in feats if f.get("pb") and f["pb"] > 0)
    ylds = sorted(f["yld"] for f in feats if f.get("yld") is not None)
    by_ind: dict[str, list[dict[str, Any]]] = {}
    for f in feats:
        by_ind.setdefault(f.get("industry") or "", []).append(f)
    pe_all = sorted(f["pe"] for f in feats if f.get("pe") and f["pe"] > 0)
    dr_all = sorted(f["debt_ratio"] for f in feats if f.get("debt_ratio") is not None)
    ind_pe: dict[str, float | None] = {}
    ind_dr: dict[str, float | None] = {}
    for ind, fs in by_ind.items():
        pes = sorted(f["pe"] for f in fs if f.get("pe") and f["pe"] > 0)
        drs = sorted(f["debt_ratio"] for f in fs if f.get("debt_ratio") is not None)
        ind_pe[ind] = statistics.median(pes) if len(pes) >= 5 else (statistics.median(pe_all) if pe_all else None)
        ind_dr[ind] = statistics.median(drs) if len(drs) >= 5 else (statistics.median(dr_all) if dr_all else None)
    mom_pct = _pct_rank(feats, "mom12")
    # 排名型策略的完整排序（各擾動尺度只差取幾檔）
    p30 = _quantile(mc, 0.3)
    magic_pool = [f for f in feats if _general(f) and f.get("industry") != "油電燃氣業" and f.get("ey") is not None
                  and f.get("roc") is not None and f["ey"] > 0 and f["roc"] > 0 and f.get("mcap_k") and p30 is not None
                  and f["mcap_k"] >= p30]
    r_ey = _pct_rank(magic_pool, "ey")
    r_roc = _pct_rank(magic_pool, "roc")
    magic_order = sorted((f["code"] for f in magic_pool), key=lambda c: (-(r_ey[c] + r_roc[c]), c))
    mom121_order = [c for _v, c in sorted((-f["mom12_1"], f["code"]) for f in feats if f.get("mom12_1") is not None)]
    gpv_pool = [dict(f, bm=1.0 / f["pb"]) for f in feats if _general(f) and f.get("gpa") is not None and f.get("pb") and f["pb"] > 0]
    r_gpa = _pct_rank(gpv_pool, "gpa")
    r_bm = _pct_rank(gpv_pool, "bm")
    gpv_order = sorted((f["code"] for f in gpv_pool), key=lambda c: (-(r_gpa[c] + r_bm[c]), c))
    # 趨勢價值：四項價值百分位平均（缺值以 0 分位計，偏保守），取前 10%，再依 6 個月動能排序
    tv_feats = [dict(f, ep=(1.0 / f["pe"]) if (f.get("pe") and f["pe"] > 0) else None,
                     bp=(1.0 / f["pb"]) if (f.get("pb") and f["pb"] > 0) else None,
                     sp=(1.0 / f["psr"]) if (f.get("psr") and f["psr"] > 0) else None) for f in feats]
    ranks = [_pct_rank(tv_feats, k) for k in ("ep", "bp", "sp", "yld")]
    vc = {f["code"]: sum(r.get(f["code"], 0.0) for r in ranks) / 4.0 for f in tv_feats}
    vc_sorted = sorted(vc, key=lambda c: (-vc[c], c))
    mom6 = {f["code"]: f.get("mom6") for f in feats}

    def tv_order(frac: float) -> list[str]:
        top = vc_sorted[:max(1, int(len(vc_sorted) * frac))]
        return [c for c in sorted(top, key=lambda c: (-(mom6[c] if mom6[c] is not None else -1e9), c)) if mom6[c] is not None]

    # ── 第二輪：神奇公式（企業價值修正）與趨勢價值（五項價值） ──
    magic2_pool = [f for f in feats if _general(f) and f.get("industry") != "油電燃氣業" and f.get("ey_ev") is not None
                   and f.get("roc") is not None and f["ey_ev"] > 0 and f["roc"] > 0 and f.get("mcap_k") and p30 is not None
                   and f["mcap_k"] >= p30]
    r_ey2 = _pct_rank(magic2_pool, "ey_ev")
    r_roc2 = _pct_rank(magic2_pool, "roc")
    magic2_order = sorted((f["code"] for f in magic2_pool), key=lambda c: (-(r_ey2[c] + r_roc2[c]), c))
    tv5_feats = [dict(f, ebit_ev=f.get("ey_ev") if (_general(f) and f.get("ey_ev") is not None and f["ey_ev"] > 0) else None)
                 for f in tv_feats]
    ranks5 = [*ranks, _pct_rank(tv5_feats, "ebit_ev")]
    vc5 = {f["code"]: sum(r.get(f["code"], 0.0) for r in ranks5) / 5.0 for f in tv5_feats}
    vc5_sorted = sorted(vc5, key=lambda c: (-vc5[c], c))

    def tv5_order(frac: float) -> list[str]:
        top = vc5_sorted[:max(1, int(len(vc5_sorted) * frac))]
        return [c for c in sorted(top, key=lambda c: (-(mom6[c] if mom6[c] is not None else -1e9), c)) if mom6[c] is not None]

    return {
        "market_up_r2": market_up_r2,
        "orders_r2": {"M2b_magic_formula_ev": magic2_order},
        "tv5_order": tv5_order,
        "mcap_p30": p30,
        "mcap_p70": _quantile(mc, 0.7),
        "mcap_p80": _quantile(mc, 0.8),
        "mcap_median": _quantile(mc, 0.5),
        "pb_p20": _quantile(pbs, 0.2),
        "yld_median": _quantile(ylds, 0.5),
        "ind_pe_median": ind_pe,
        "ind_dr_median": ind_dr,
        "mom_pct": mom_pct,
        "market_up": market_up,
        "orders": {"M2_magic_formula": magic_order, "M5_momentum_12_1": mom121_order, "M6_gross_profit_value": gpv_order},
        "tv_order": tv_order,
    }


def _top_sets(ctx: dict[str, Any], sc: float) -> dict[str, set[str]]:
    up = max(0.5, 2.0 - sc)
    n = max(1, round(MASTER_TOP_N * up))
    out = {k: set(v[:n]) for k, v in ctx["orders"].items()}
    out["M11_trending_value"] = set(ctx["tv_order"](0.10 * up)[:max(1, round(TV_TOP_N * up))])
    return out


# ── 三、策略規則 ─────────────────────────────────────────────────────────────

def _ge(v: Any, lim: float) -> bool:
    return v is not None and v >= lim


def _le(v: Any, lim: float) -> bool:
    return v is not None and v <= lim


def classify_named(
    f: dict[str, Any],
    ctx: dict[str, Any],
    *,
    sc: float = 1.0,
    top_sets: dict[str, set[str]] | None = None,
) -> dict[str, bool]:
    """21 組具名策略是否命中。sc 為 ±20% 擾動（下限 x sc、上限 x (2 - sc)、排名取樣檔數 x (2 - sc)），1.0 即原始定義。"""
    sc = max(0.5, min(1.5, float(sc)))
    up = max(0.5, 2.0 - sc)
    ts = top_sets if top_sets is not None else _top_sets(ctx, sc)
    code = f["code"]
    gen = _general(f)
    pe, pb, dr = f.get("pe"), f.get("pb"), f.get("debt_ratio")
    g1, g3 = f.get("eps_g1"), f.get("eps_cagr3")
    ttm0, ttm4, ttm8, ttm12 = f.get("ttm0"), f.get("ttm4"), f.get("ttm8"), f.get("ttm12")
    pe_pos = pe is not None and pe > 0
    pb_pos = pb is not None and pb > 0
    ind = f.get("industry") or ""
    ind_pe = ctx["ind_pe_median"].get(ind)
    ind_dr = ctx["ind_dr_median"].get(ind)
    peg_adj = (pe / (g3 + f["yld"])) if (pe_pos and g3 is not None and (g3 + f["yld"]) > 0) else None
    # Validea 林區分類
    is_fast = g3 is not None and 20.0 <= g3 <= 50.0
    is_stalwart = (g3 is not None and 10.0 <= g3 < 20.0 and ctx["mcap_p70"] is not None
                   and _ge(f.get("mcap_k"), ctx["mcap_p70"]))
    if is_fast or is_stalwart:
        validea_ok = _le(f.get("peg3"), 1.0 * up)
    elif g3 is not None and g3 < 10.0 and ctx["yld_median"] is not None and f["yld"] > ctx["yld_median"]:
        validea_ok = pe_pos and (g3 + f["yld"]) / pe >= 1.0 * sc
    else:
        validea_ok = False
    mom_pct = ctx["mom_pct"].get(code)
    return {
        "L1_peg": bool(
            gen and pe_pos and g1 is not None and 15.0 * sc <= g1 <= 50.0
            and _le(f.get("peg1"), 1.0 * up) and _le(dr, 60.0 * up)
        ),
        "L2_div_adj_peg": bool(
            gen and pe_pos and g3 is not None and g3 > 0
            and _ge(f.get("lynch_ratio"), 2.0 * sc) and _le(dr, 60.0 * up)
        ),
        "L3_fast_grower": bool(
            gen and pe_pos and g3 is not None and 20.0 * sc <= g3 <= 60.0 and _ge(g1, 20.0 * sc)
            and _le(f.get("peg3"), 1.0 * up) and _le(dr, 50.0 * up) and _ge(f.get("rev_q_yoy"), 10.0 * sc)
            and f.get("last4_pos")
        ),
        "L4_stalwart": bool(
            gen and pe_pos and ctx["mcap_p80"] is not None and _ge(f.get("mcap_k"), ctx["mcap_p80"])
            and g3 is not None and 10.0 * sc <= g3 <= 25.0 and _le(pe, 20.0 * up) and _ge(f.get("yld"), 2.0 * sc)
            and f.get("last4_pos")
        ),
        "L5_asset_play": bool(
            gen and pb_pos and pb <= 0.8 * up and f.get("ncav_ps") is not None and f["ncav_ps"] > 0
            and ttm0 is not None and ttm0 > 0 and _le(dr, 50.0 * up)
        ),
        "L6_turnaround": bool(
            gen and ttm4 is not None and ttm4 <= 0 and ttm0 is not None and ttm0 > 0 and f.get("last2_pos")
            and _le(dr, 60.0 * up) and pb_pos and pb <= 2.0 * up
        ),
        "L7_cyclical_recovery": bool(
            f.get("cyclical") and ttm8 is not None and ttm4 is not None and ttm4 < ttm8
            and ttm0 is not None and ttm0 > 0 and _ge(g1, 10.0 * sc) and pb_pos and pb <= 1.5 * up
        ),
        "L8_lynch_checklist": bool(
            gen and pe_pos and g3 is not None and 15.0 * sc <= g3 <= 50.0 and _le(f.get("peg3"), 1.0 * up)
            and _le(dr, 40.0 * up) and f.get("last4_pos") and _ge(f.get("rev_q_yoy"), 10.0 * sc)
            and ctx["mcap_median"] is not None and f.get("mcap_k") is not None and f["mcap_k"] < ctx["mcap_median"]
            and _le(pe, 25.0 * up)
        ),
        "L9_aaii_lynch": bool(
            gen and "建材營造" not in ind and pe_pos and g3 is not None and 0 < g3 <= 50.0
            and _le(peg_adj, 0.5 * up) and ind_pe is not None and pe < ind_pe * up
            and f.get("pe_own_avg") is not None and pe < f["pe_own_avg"] * up
            and ind_dr is not None and _le(dr, ind_dr * up)
        ),
        "L10_validea_lynch": bool(gen and validea_ok and _le(dr, 44.0 * up)),
        "M1_canslim": bool(
            ctx["market_up"] is True and _ge(f.get("q_eps_yoy"), 25.0 * sc) and _ge(g3, 25.0 * sc)
            and _ge(f.get("roe"), 17.0 * sc) and _ge(f.get("near_high"), 1.0 - 0.15 * up)
            and mom_pct is not None and mom_pct >= min(99.0, 80.0 * sc)
        ),
        "M2_magic_formula": code in ts["M2_magic_formula"],
        "M3_graham_defensive": bool(
            gen and ctx["mcap_p70"] is not None and _ge(f.get("mcap_k"), ctx["mcap_p70"])
            and _ge(f.get("current_ratio"), 2.0 * sc)
            and all(v is not None and v > 0 for v in (ttm0, ttm4, ttm8))
            and f["yld"] > 0 and ttm12 is not None and ttm0 is not None and ttm0 > ttm12
            and pe_pos and pe <= 15.0 * up and pb_pos and pe * pb <= 22.5 * up
        ),
        "M4_graham_netnet": bool(
            gen and f.get("ncav_ps") is not None and f["ncav_ps"] > 0 and f["price"] <= f["ncav_ps"] * (2.0 / 3.0) * up
        ),
        "M5_momentum_12_1": code in ts["M5_momentum_12_1"],
        "M6_gross_profit_value": code in ts["M6_gross_profit_value"],
        "M7_piotroski": bool(
            gen and pb_pos and ctx["pb_p20"] is not None and pb <= ctx["pb_p20"]
            and f.get("f_score") is not None and f.get("f_score_max")
            and f["f_score"] >= f["f_score_max"] - (1 if abs(sc - 1.0) < 1e-9 else (2 if sc < 1.0 else 0))
        ),
        "M8_buffett_quality": bool(
            gen and all(_ge(v, 15.0 * sc) for v in (f.get("roe_y0"), f.get("roe_y1"), f.get("roe_y2")))
            and _le(dr, 50.0 * up) and ttm12 is not None and ttm12 > 0 and ttm0 is not None and ttm0 > ttm12
            and f.get("last4_pos") and pe_pos and pe <= 25.0 * up
        ),
        "M9_fisher_psr": bool(
            gen and f.get("psr") is not None and f["psr"] <= 0.75 * up and _ge(f.get("sales_yoy_ttm"), 15.0 * sc)
            and _ge(f.get("net_margin_ttm"), 5.0 * sc) and _le(dr, 40.0 * up)
        ),
        "M10_tw_revenue_high": bool(
            gen and f.get("rev_new_high") and _ge(f.get("rev_3m_yoy"), 20.0 * sc) and ttm0 is not None and ttm0 > 0
        ),
        "M11_trending_value": code in ts["M11_trending_value"],
    }


def _top_sets_r2(ctx: dict[str, Any], sc: float) -> dict[str, set[str]]:
    up = max(0.5, 2.0 - sc)
    n = max(1, round(MASTER_TOP_N * up))
    out = {k: set(v[:n]) for k, v in ctx["orders_r2"].items()}
    out["M11b_trending_value_vc5"] = set(ctx["tv5_order"](0.10 * up)[:max(1, round(TV_TOP_N * up))])
    return out


def classify_named_r2(
    f: dict[str, Any],
    ctx: dict[str, Any],
    *,
    sc: float = 1.0,
    top_sets: dict[str, set[str]] | None = None,
) -> dict[str, bool]:
    """第二輪 4 組季頻新定義是否命中（年頻持有的 3 組沿用對應的季頻規則，只在年報季選股）。sc 的意義同 classify_named。"""
    sc = max(0.5, min(1.5, float(sc)))
    up = max(0.5, 2.0 - sc)
    ts = top_sets if top_sets is not None else _top_sets_r2(ctx, sc)
    code = f["code"]
    pb = f.get("pb")
    pb_pos = pb is not None and pb > 0
    pe3 = f.get("pe_avg3")
    mom_pct = ctx["mom_pct"].get(code)
    return {
        "M1b_canslim_full": bool(
            ctx.get("market_up_r2") is True and _ge(f.get("q_eps_yoy"), 25.0 * sc) and _ge(f.get("rev_q_yoy"), 25.0 * sc)
            and all(_ge(f.get(k), 25.0 * sc) for k in ("eps_g1", "eps_g_y2", "eps_g_y3"))
            and _ge(f.get("roe"), 17.0 * sc) and _ge(f.get("near_high"), 1.0 - 0.15 * up)
            and mom_pct is not None and mom_pct >= min(99.0, 80.0 * sc)
        ),
        "M2b_magic_formula_ev": code in ts["M2b_magic_formula_ev"],
        "M3b_graham_defensive_7y": bool(
            _general(f) and ctx["mcap_p70"] is not None and _ge(f.get("mcap_k"), ctx["mcap_p70"])
            and _ge(f.get("current_ratio"), 2.0 * sc) and f.get("lt_debt_ok") is True
            and f.get("eps7_all_pos") and f.get("div_years7") == 7 and _ge(f.get("eps_cagr6"), 3.0 * sc)
            and pe3 is not None and 0 < pe3 <= 15.0 * up and pb_pos and pe3 * pb <= 22.5 * up
        ),
        "M11b_trending_value_vc5": code in ts["M11b_trending_value_vc5"],
    }


def adjusted_close_series(rows: list[tuple[str, float]], adj_events: list[dict[str, Any]]) -> list[tuple[str, float]]:
    """把未還原收盤價序列（日期遞增）換成向後還原價：每個日期的價格除以「之後發生的」除權息、減資、分割係數連乘。

    任兩個日期的還原價比值，等於 adjusted_return 算出的還原報酬；所以用它算均線、新高、動能都不會被除權息缺口干擾，
    也不會用到未來資訊（之後才發生的事件對兩個日期的影響相同，比值不變）。
    """
    evs = sorted(((ev.get("date") or "", float(ev["factor"])) for ev in adj_events if plausible_adj_factor(ev.get("factor"))),
                 reverse=True)
    out: list[tuple[str, float]] = []
    f = 1.0
    j = 0
    for d, c in reversed(rows):
        while j < len(evs) and evs[j][0] > d:
            f *= evs[j][1]
            j += 1
        out.append((d, c / f))
    out.reverse()
    return out


def series_above_ma(series: list[tuple[str, float]], d0: str, n: int = MA_DAYS, *, max_gap_days: int = 10) -> bool | None:
    """序列在 d0（含）以前最近一筆是否高於它的 n 筆均線。

    與 market_above_ma 的差別：要求這 n 筆是「連續的每日資料」——最後一筆離 d0 不超過 max_gap_days 天、
    n 筆涵蓋的日曆天數不超過 n x 1.6 天；資料稀疏（例如只有部分月份）就回 None，不拿 n 筆稀疏樣本冒充 n 日均線。
    """
    dates = [d for d, _ in series]
    i = bisect.bisect_right(dates, d0)
    if i < n:
        return None
    win = series[i - n:i]
    last_d, first_d = dt.date.fromisoformat(win[-1][0]), dt.date.fromisoformat(win[0][0])
    if (dt.date.fromisoformat(d0) - last_d).days > max_gap_days or (last_d - first_d).days > n * 1.6:
        return None
    return win[-1][1] > sum(c for _, c in win) / n


def grid_level_sets(feats: list[dict[str, Any]]) -> dict[tuple[str, Any], set[str]]:
    """每個維度每個等級通過的代號集合；一組參數的選股 = 5 個集合取交集後再依 rank 取樣。"""
    allc = {f["code"] for f in feats}
    s: dict[tuple[str, Any], set[str]] = {}
    for lvl in GRID_DIMS["eps_min"]:
        s[("eps_min", lvl)] = allc if lvl <= 0 else {f["code"] for f in feats if _ge(f["eps_g1"], lvl)}
    for lvl in GRID_DIMS["rev_min"]:
        s[("rev_min", lvl)] = allc if lvl <= 0 else {f["code"] for f in feats if _ge(f["rev_3m_yoy"], lvl)}
    s[("val", "none")] = allc
    s[("val", "pe25")] = {f["code"] for f in feats if f["pe"] is not None and 0 < f["pe"] <= 25.0}
    s[("val", "peg15")] = {f["code"] for f in feats if _le(f["peg1"], 1.5)}
    s[("val", "peg10")] = {f["code"] for f in feats if _le(f["peg1"], 1.0)}
    s[("quality", "none")] = allc
    s[("quality", "roe10")] = {f["code"] for f in feats if _ge(f["roe"], 10.0)}
    s[("quality", "margins_up")] = {f["code"] for f in feats if _ge(f["gm_yoy_pp"], 0.0) and _ge(f["om_yoy_pp"], 0.0)}
    s[("mom", "none")] = allc
    s[("mom", "pos12m")] = {f["code"] for f in feats if f["mom12"] is not None and f["mom12"] > 0}
    return s


def grid_picks(cfg: dict[str, Any], sets: dict[tuple[str, Any], set[str]], by_code: dict[str, dict[str, Any]]) -> list[str]:
    picks = (
        sets[("eps_min", cfg["eps_min"])] & sets[("rev_min", cfg["rev_min"])] & sets[("val", cfg["val"])]
        & sets[("quality", cfg["quality"])] & sets[("mom", cfg["mom"])]
    )
    if cfg["rank"] == "all":
        return sorted(picks)
    key = "rev_3m_yoy" if cfg["rank"] == "top20_rev" else "eps_g1"
    ranked = sorted(
        (c for c in picks if by_code[c].get(key) is not None),
        key=lambda c: (-float(by_code[c][key]), c),
    )
    return ranked[:TOP_N]


# ── 四、統計 ─────────────────────────────────────────────────────────────────

def _ann_pct(rets: list[float], per_year: float = 4.0) -> float | None:
    if not rets:
        return None
    g = 1.0
    for r in rets:
        g *= 1.0 + r / 100.0
    if g <= 0:
        return -100.0
    return round((g ** (per_year / len(rets)) - 1.0) * 100.0, 2)


def _max_drawdown_pct(rets: list[float]) -> float | None:
    if not rets:
        return None
    peak = eq = 1.0
    mdd = 0.0
    for r in rets:
        eq *= 1.0 + r / 100.0
        peak = max(peak, eq)
        mdd = min(mdd, eq / peak - 1.0)
    return round(mdd * 100.0, 2)


def _sharpe_q(rets: list[float]) -> float | None:
    """季報酬年化夏普值（無風險利率以 0 計）。"""
    if len(rets) < 3:
        return None
    sd = statistics.stdev(rets)
    return round(statistics.fmean(rets) / sd * 2.0, 3) if sd > 0 else None


def series_stats(
    net: list[float],
    bench: list[float | None],
    *,
    n_trials: int,
    picks: list[int] | None = None,
    quarters: list[str] | None = None,
    bench2: list[float | None] | None = None,
) -> dict[str, Any]:
    """對含息 0050 的扣費淨超額統計（0050 缺值的期數整期剔除）；bench2（正 2）另在其可得期間比較。"""
    idx = [i for i, b in enumerate(bench) if b is not None]
    r = [net[i] for i in idx]
    b = [float(bench[i]) for i in idx]  # type: ignore[arg-type]
    ex = [x - y for x, y in zip(r, b, strict=True)]
    n = len(ex)
    out: dict[str, Any] = {
        "n_quarters": n,
        "first_quarter": quarters[idx[0]] if (quarters and idx) else None,
        "last_quarter": quarters[idx[-1]] if (quarters and idx) else None,
        "ann_net_pct": _ann_pct(r),
        "ann_0050_pct": _ann_pct(b),
        "mean_q_net_pct": round(statistics.fmean(r), 3) if r else None,
        "mean_q_excess_pct": round(statistics.fmean(ex), 3) if ex else None,
        "hit_rate_vs_0050_pct": round(sum(1 for x in ex if x > 0) / n * 100.0, 1) if n else None,
        "max_drawdown_pct": _max_drawdown_pct(r),
        "max_drawdown_0050_pct": _max_drawdown_pct(b),
        "sharpe": _sharpe_q(r),
        "sharpe_0050": _sharpe_q(b),
        "avg_picks": round(statistics.fmean(picks[i] for i in idx), 1) if (picks and idx) else None,
        "cash_quarters": sum(1 for i in idx if picks and picks[i] == 0) if picks else None,
        "n_trials": int(n_trials),
        "bonferroni_alpha": round(ALPHA / max(1, n_trials), 6),
    }
    out["ann_excess_pct"] = (
        round(out["ann_net_pct"] - out["ann_0050_pct"], 2)
        if (out["ann_net_pct"] is not None and out["ann_0050_pct"] is not None) else None
    )
    if n >= 3:
        sd = statistics.stdev(ex)
        t = statistics.fmean(ex) / (sd / math.sqrt(n)) if sd > 0 else 0.0
        p = student_t_one_sided_p(t, n - 1)
        out["t_stat"] = round(t, 3)
        out["p_one_sided"] = float(f"{p:.4g}")
        out["significant_after_bonferroni"] = bool(p <= ALPHA / max(1, n_trials))
        half = n // 2
        out["first_half_ann_excess_pct"] = (
            round((_ann_pct(r[:half]) or 0.0) - (_ann_pct(b[:half]) or 0.0), 2) if half >= 2 else None
        )
        out["second_half_ann_excess_pct"] = (
            round((_ann_pct(r[half:]) or 0.0) - (_ann_pct(b[half:]) or 0.0), 2) if n - half >= 2 else None
        )
    else:
        out.update({"t_stat": None, "p_one_sided": None, "significant_after_bonferroni": False,
                    "first_half_ann_excess_pct": None, "second_half_ann_excess_pct": None})
    out["beats_0050"] = bool(out["ann_excess_pct"] is not None and out["ann_excess_pct"] > 0)
    # 正 2：只在正 2 有報酬的期數比較
    if bench2 is not None:
        idx2 = [i for i in idx if bench2[i] is not None]
        r2 = [net[i] for i in idx2]
        b2 = [float(bench2[i]) for i in idx2]  # type: ignore[arg-type]
        a_s, a_b = _ann_pct(r2), _ann_pct(b2)
        out["vs_00631l"] = {
            "n_quarters": len(idx2),
            "ann_net_pct": a_s,
            "ann_00631l_pct": a_b,
            "ann_excess_pct": round(a_s - a_b, 2) if (a_s is not None and a_b is not None) else None,
            "sharpe": _sharpe_q(r2),
            "sharpe_00631l": _sharpe_q(b2),
            "max_drawdown_pct": _max_drawdown_pct(r2),
            "max_drawdown_00631l_pct": _max_drawdown_pct(b2),
        }
        out["beats_00631l"] = bool(out["vs_00631l"]["ann_excess_pct"] is not None and out["vs_00631l"]["ann_excess_pct"] > 0)
    return out


def walk_forward_select(
    net_by_cfg: list[list[float]],
    picks_by_cfg: list[list[int]],
    bench: list[float | None],
    entry_dates: list[str],
    exit_dates: list[str],
    *,
    start: int,
    train: int = TRAIN_QUARTERS,
    min_avg_picks: float = MIN_TRAIN_AVG_PICKS,
) -> dict[str, Any]:
    """滾動前推：第 i 季只用「出場日 <= 第 i 季進場日」的過去 train 季挑對 0050 超額均值最高的一組，套到第 i 季。

    硬性防前視：訓練期任何一季的出場日晚於本季進場日就丟掉該季（不是只靠索引順序）。
    """
    n_q = len(bench)
    chosen: list[dict[str, Any]] = []
    oos_net: list[float] = []
    oos_picks: list[int] = []
    oos_idx: list[int] = []
    for i in range(start + train, n_q):
        tr = [j for j in range(i - train, i) if j >= start and bench[j] is not None and exit_dates[j] <= entry_dates[i]]
        if len(tr) < max(3, int(train * 0.75)):
            continue
        best_k, best_v = None, None
        for k, series in enumerate(net_by_cfg):
            if statistics.fmean(picks_by_cfg[k][j] for j in tr) < min_avg_picks:
                continue
            v = statistics.fmean(series[j] - float(bench[j]) for j in tr)  # type: ignore[arg-type]
            if best_v is None or v > best_v + 1e-12:
                best_k, best_v = k, v
        if best_k is None:
            continue
        oos_idx.append(i)
        oos_net.append(net_by_cfg[best_k][i])
        oos_picks.append(picks_by_cfg[best_k][i])
        chosen.append({"test_index": i, "cfg_index": best_k, "train_mean_excess_pct": round(float(best_v), 3),
                       "train_quarters": len(tr)})
    return {"oos_index": oos_idx, "oos_net": oos_net, "oos_picks": oos_picks, "chosen": chosen}


# ── 五、主流程 ─────────────────────────────────────────────────────────────

def _fingerprint(store: Store) -> str:
    q = store.db.execute("SELECT MAX(date), COUNT(DISTINCT code) FROM fin_market").fetchone()
    p = store.db.execute("SELECT MAX(date) FROM market_quotes").fetchone()
    return f"fin_market:{q[0]}:{q[1]}|market_quotes:{p[0]}"


def ledger_items() -> list[tuple[str, dict[str, Any]]]:
    items: list[tuple[str, dict[str, Any]]] = [
        (s, {"rule": NAMED_META[s]["desc"], "scale": 1.0, "liq_min_k": LIQ_MIN_VALUE_K, "hold": "1Q"}) for s in NAMED_ORDER
    ]
    items += [(config_id(c), {**c, "liq_min_k": LIQ_MIN_VALUE_K, "hold": "1Q"}) for c in grid_configs()]
    meta = {"train_quarters": TRAIN_QUARTERS, "objective": "mean_excess_vs_0050_net", "min_avg_picks": MIN_TRAIN_AVG_PICKS}
    items.append(("WF_grid_optimizer", {**meta, "pool": "GRID_DIMS_v1"}))
    items.append(("WF_named_rotation", {**meta, "pool": "NAMED_v1"}))
    return items


def _wf_block(wf: dict[str, Any], *, labels: list[str], bench: list[float | None], bench2: list[float | None],
              cons_by_k: list[list[float]], signal_qs: list[str], n_trials_best: int,
              net_by_k: list[list[float]], best_k: int | None) -> dict[str, Any]:
    oos_q = [signal_qs[i] for i in wf["oos_index"]]
    ob = [bench[i] for i in wf["oos_index"]]
    ob2 = [bench2[i] for i in wf["oos_index"]]
    st = series_stats(wf["oos_net"], ob, n_trials=1, picks=wf["oos_picks"], quarters=oos_q, bench2=ob2)
    cons = series_stats([cons_by_k[c["cfg_index"]][c["test_index"]] for c in wf["chosen"]], ob, n_trials=1, quarters=oos_q)
    counts: dict[str, int] = {}
    for c in wf["chosen"]:
        counts[labels[c["cfg_index"]]] = counts.get(labels[c["cfg_index"]], 0) + 1
    same = (series_stats([net_by_k[best_k][i] for i in wf["oos_index"]], ob, n_trials=n_trials_best, quarters=oos_q, bench2=ob2)
            if (best_k is not None and wf["oos_index"]) else None)
    return {
        **st,
        "conservative_missing_exit": {k: cons[k] for k in ("ann_net_pct", "ann_excess_pct", "p_one_sided")},
        "n_switches": sum(1 for a, b in itertools.pairwise(wf["chosen"]) if a["cfg_index"] != b["cfg_index"]),
        "distinct_choices": len(counts),
        "most_chosen": sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5],
        "chosen_by_quarter": [{"quarter": signal_qs[c["test_index"]], "choice": labels[c["cfg_index"]],
                               "train_mean_excess_pct": c["train_mean_excess_pct"]} for c in wf["chosen"]],
        "in_sample_best_same_window": same,
    }


def _load_base(store: Store, *, min_market_coverage: int) -> dict[str, Any]:
    """全市場季報、交易日、加權指數、各季換股日（行情家數達標者）、除權息、產業與月營收。"""
    fm_by_code: dict[str, list[dict[str, Any]]] = {}
    for r in store.db.execute("SELECT * FROM fin_market ORDER BY code, date"):
        if _clean_code(r["code"]):
            fm_by_code.setdefault(r["code"], []).append(dict(r))
    all_quarters = sorted({r["date"] for rows in fm_by_code.values() for r in rows})
    trading_days = _trading_days(store)
    cand: dict[str, str] = {}
    for ql in all_quarters:
        dl = quarter_statutory_deadline(ql)
        td = resolve_post_deadline_trading_day(dl, trading_days) if dl else None
        if td:
            cand[ql] = td
    cov = _coverage_by_date(store, list(cand.values()))
    adj_by_code: dict[str, list[dict[str, Any]]] = {}
    for r in store.db.execute("SELECT code, date, kind, pre_close, ref_price, factor FROM crash_adj ORDER BY date"):
        adj_by_code.setdefault(r["code"], []).append(dict(r))
    ind_by_code: dict[str, str] = {}
    for r in store.db.execute("SELECT code, industry FROM revenue WHERE industry IS NOT NULL AND industry != '' ORDER BY date"):
        ind_by_code[r["code"]] = r["industry"]
    rev_by_code: dict[str, list[tuple[str, float | None, float | None]]] = {}
    for r in store.db.execute("SELECT code, date, revenue, yoy FROM revenue ORDER BY code, date"):
        rev_by_code.setdefault(r[0], []).append((r[1], r[2], r[3]))
    bench_rows = [(r[0], float(r[1])) for r in store.db.execute(
        "SELECT date, close FROM market_quotes WHERE code = ? AND close > 0 ORDER BY date", (BENCHMARK_ETF_CODE,))]
    return {
        # 0050 每日還原收盤（第二輪 M1b 的大盤 200 日線用；market_quotes 是每日完整資料）
        "bench_daily_adj": adjusted_close_series(bench_rows, adj_by_code.get(BENCHMARK_ETF_CODE, [])),
        "fm_by_code": fm_by_code,
        "row_by_code_q": {c: {r["date"]: r for r in rows} for c, rows in fm_by_code.items()},
        "all_quarters": all_quarters,
        "all_q_set": set(all_quarters),
        "fin_count": {ql: sum(1 for rows in fm_by_code.values() if any(r["date"] == ql for r in rows[-8:]))
                      for ql in all_quarters[-3:]},
        "trading_days": trading_days,
        "taiex": [(r[0], float(r[1])) for r in store.db.execute("SELECT date, close FROM taiex WHERE close > 0 ORDER BY date")],
        "q_to_date": {ql: d for ql, d in cand.items() if cov.get(d, 0) >= min_market_coverage},
        "adj_by_code": adj_by_code,
        "ind_by_code": ind_by_code,
        "rev_by_code": rev_by_code,
    }


def _has_prior4(ql: str, all_q_set: set[str]) -> bool:
    p = parse_quarter_label(ql)
    return bool(p) and all(quarter_label(*shift_quarter(p[0], p[1], -k)) in all_q_set for k in range(4))  # type: ignore[index]


def _hist_dates(trading_days: list[str], d0: str) -> dict[str, str | None]:
    return {"1y": _days_before(trading_days, d0, 365), "6m": _days_before(trading_days, d0, 182),
            "1m": _days_before(trading_days, d0, 30)}


def _feats_for_quarter(
    store: Store,
    base: dict[str, Any],
    ql: str,
    d0: str,
    *,
    px: dict[str, dict[str, float]],
    hist: dict[str, str | None],
    pe_hist: dict[str, list[float]],
    liq_min_k: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """單一訊號季的 PIT 快照與流動性母體特徵（回測與即時選股共用同一段程式）。"""
    snap = build_pit_snapshot(ql, d0, base["fm_by_code"], px.get(d0, {}), base["ind_by_code"])
    liq = _liquidity_map(store, d0, base["trading_days"])
    hilo = _hi_lo_52w(store, hist["1y"] or d0, d0)
    avail = revenue_available_month(d0)
    feats: list[dict[str, Any]] = []
    for rec in snap:
        c = rec["code"]
        lq = liq.get(c)
        if lq is None or lq < liq_min_k:
            continue
        past_pe = pe_hist.get(c, [])[-20:]
        feats.append(stock_features(
            rec, q_sig=ql, rows_by_q=base["row_by_code_q"].get(c, {}), adj_events=base["adj_by_code"].get(c, []),
            rev_rows=base["rev_by_code"].get(c, []), rev_avail=avail,
            px_hist={k: (hist[k], px.get(hist[k], {}).get(c) if hist[k] else None) for k in ("1y", "6m", "1m")},
            hilo=hilo.get(c), liq_k=round(lq, 1),
            pe_own_avg=round(statistics.fmean(past_pe), 2) if len(past_pe) >= 8 else None,
        ))
    return snap, feats, avail


FIN_COVERAGE_RATIO = 0.9  # 即時換股：訊號季財報家數至少要有前一季的九成才算到齊
LIVE_UNSUPPORTED = ("L9_aaii_lynch",)  # 需要自身 5 年本益比歷史，即時選股不支援（請用完整實證）


def live_picks(
    store: Store | None = None,
    *,
    strategies: tuple[str, ...] = NAMED_ORDER,
    q_sig: str | None = None,
    liq_min_k: float = LIQ_MIN_VALUE_K,
    min_market_coverage: int = MIN_MARKET_COVERAGE,
    fin_coverage_ratio: float = FIN_COVERAGE_RATIO,
) -> dict[str, Any]:
    """目前這一季依凍結規則的選股（不需要出場價），供紙上模擬換股。

    目前這一季＝最新一個「法定截止日後首個交易日已到、當日行情家數達標、財報家數達前一季九成」的季；
    最新一季還沒到齊時退回前一季，並在 pending 說明原因（紙上帳本沿用上一季持股、不換股）。
    """
    bad = [s for s in strategies if s in LIVE_UNSUPPORTED or (s not in NAMED_META and s not in R2_QUARTERLY)]
    if bad:
        raise ValueError(f"即時選股不支援：{bad}")
    store = store or Store(readonly=True)
    base = _load_base(store, min_market_coverage=min_market_coverage)
    pending: str | None = None
    chosen: str | None = None
    if q_sig:
        chosen = q_sig if (q_sig in base["q_to_date"] and _has_prior4(q_sig, base["all_q_set"])) else None
    else:
        for ql in reversed(base["all_quarters"]):
            if not _has_prior4(ql, base["all_q_set"]):
                continue
            if ql not in base["q_to_date"]:
                pending = pending or f"{ql} 的換股日還沒到或當日行情不足"
                continue
            prev = _q_shift(ql, -1)
            n_now, n_prev = base["fin_count"].get(ql), base["fin_count"].get(prev or "")
            if n_now is not None and n_prev and n_now < n_prev * fin_coverage_ratio:
                pending = pending or f"{ql} 財報只到 {n_now} 家（前一季 {n_prev} 家），等到齊再換股"
                continue
            chosen = ql
            break
    if not chosen:
        return {"ready": False, "error": pending or "找不到可用的訊號季", "disclaimer": DISCLAIMER}
    d0 = base["q_to_date"][chosen]
    hist = _hist_dates(base["trading_days"], d0)
    px, conflicts = _load_prices_for_dates(store, [d0] + [x for x in hist.values() if x])
    _snap, feats, avail = _feats_for_quarter(store, base, chosen, d0, px=px, hist=hist, pe_hist={}, liq_min_k=liq_min_k)
    ctx = quarter_context(feats, market_up=market_above_ma(base["taiex"], d0),
                          market_up_r2=series_above_ma(base["bench_daily_adj"], d0))
    ts = _top_sets(ctx, 1.0)
    ts2 = _top_sets_r2(ctx, 1.0)
    picks: dict[str, list[str]] = {s: [] for s in strategies}
    for f in feats:
        hit = {**classify_named(f, ctx, sc=1.0, top_sets=ts), **classify_named_r2(f, ctx, sc=1.0, top_sets=ts2)}
        for s in strategies:
            if hit[s]:
                picks[s].append(f["code"])
    return {
        "ready": True,
        "q_sig": chosen,
        "rebalance_date": d0,
        "revenue_month_used": avail,
        "universe": len(feats),
        "price_conflicts": len(conflicts),
        "picks": {s: sorted(v) for s, v in picks.items()},
        "pending": pending,
        "disclaimer": DISCLAIMER,
    }


def run_strategy_lab(
    store: Store | None = None,
    *,
    roundtrip_cost_pct: float = DEFAULT_ROUNDTRIP_COST_PCT,
    liq_min_k: float = LIQ_MIN_VALUE_K,
    min_market_coverage: int = MIN_MARKET_COVERAGE,
    trial_ledger: Path | str | None = None,
    record: bool = True,
    log=print,
    internals: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """21 組具名策略＋648 組成長股參數＋2 種滾動挑選流程的全市場實證；store 預設唯讀開正式資料庫。

    internals 傳入字典時，會把逐季特徵、報酬、基準與各策略的每季淨報酬序列放進去（第二輪實證 strategy_lab2 接著用，
    不必重算）；不影響回傳的結果。
    """
    store = store or Store(readonly=True)
    cost = max(0.0, float(roundtrip_cost_pct))
    configs = grid_configs()
    n_named, n_grid = len(NAMED_ORDER), len(configs)
    ledger_res: dict[str, Any] = {"recorded": False}
    if record and trial_ledger is not None:
        # 先記帳再計算：試了幾組在看到結果前就定案
        ledger_res = {"recorded": True, **record_trials_once(ledger_items(), kind=LEDGER_KIND,
                                                             data_fingerprint=_fingerprint(store), path=trial_ledger)}
        ledger_res["summary"] = summarize_trials(kind=LEDGER_KIND, path=trial_ledger)

    # 1. 季報、交易日、進場日
    base = _load_base(store, min_market_coverage=min_market_coverage)
    trading_days, taiex, q_to_date = base["trading_days"], base["taiex"], base["q_to_date"]
    signal_qs: list[str] = []
    for ql in base["all_quarters"]:
        nxt = _q_shift(ql, 1)
        if ql in q_to_date and nxt in q_to_date and q_to_date[nxt] > q_to_date[ql] and _has_prior4(ql, base["all_q_set"]):
            signal_qs.append(ql)
    if len(signal_qs) < TRAIN_QUARTERS + 4:
        return {"ready": False, "error": f"可用訊號季只有 {len(signal_qs)} 季，不足以滾動前推（至少 {TRAIN_QUARTERS + 4} 季）。",
                "disclaimer": DISCLAIMER}
    entry_dates = [q_to_date[q] for q in signal_qs]
    exit_dates = [q_to_date[_q_shift(q, 1)] for q in signal_qs]  # type: ignore[index]
    hist_dates = {d: _hist_dates(trading_days, d) for d in entry_dates}
    extra = [x for v in hist_dates.values() for x in v.values() if x]
    px, conflicts = _load_prices_for_dates(store, entry_dates + exit_dates + extra)
    adj_by_code = base["adj_by_code"]
    log(f"strategy_lab：{len(signal_qs)} 個訊號季（{signal_qs[0]}～{signal_qs[-1]}），開始逐季建構 PIT 特徵")

    # 2. 逐季特徵、報酬與脈絡
    quarters_out: list[dict[str, Any]] = []
    feats_by_q: list[list[dict[str, Any]]] = []
    ctx_by_q: list[dict[str, Any]] = []
    ret_by_q: list[dict[str, float | None]] = []
    bench: list[float | None] = []
    bench2: list[float | None] = []
    pe_hist: dict[str, list[float]] = {}
    for ql, d0, d1 in zip(signal_qs, entry_dates, exit_dates, strict=True):
        px0, px1 = px.get(d0, {}), px.get(d1, {})
        snap, feats, avail = _feats_for_quarter(
            store, base, ql, d0, px=px, hist=hist_dates[d0], pe_hist=pe_hist, liq_min_k=liq_min_k,
        )
        # 本季算完才把本季 PE 放進歷史（下一季起才用得到）
        for rec in snap:
            if rec.get("pe_pit") and rec["pe_pit"] > 0:
                pe_hist.setdefault(rec["code"], []).append(float(rec["pe_pit"]))
        rets: dict[str, float | None] = {}
        for f in feats:
            c = f["code"]
            p1 = px1.get(c)
            rets[c] = adjusted_return(px0.get(c), p1, adj_by_code.get(c, []), d0, d1)[0] if p1 is not None else None

        def _bench_ret(code: str, _px0: dict[str, float] = px0, _px1: dict[str, float] = px1,
                       _d0: str = d0, _d1: str = d1) -> float | None:
            if _px0.get(code) and _px1.get(code):
                return adjusted_return(_px0[code], _px1[code], adj_by_code.get(code, []), _d0, _d1)[0]
            return None

        b, b2 = _bench_ret(BENCHMARK_ETF_CODE), _bench_ret(BENCH2_CODE)
        mkt_up = market_above_ma(taiex, d0)
        feats_by_q.append(feats)
        ctx_by_q.append(quarter_context(feats, market_up=mkt_up,
                                        market_up_r2=series_above_ma(base["bench_daily_adj"], d0)))
        ret_by_q.append(rets)
        bench.append(b)
        bench2.append(b2)
        quarters_out.append({"signal_quarter": ql, "entry_date": d0, "exit_date": d1, "universe": len(feats),
                             "bench_0050_pct": b, "bench_00631l_pct": b2, "market_above_200ma": mkt_up,
                             "revenue_month_used": avail})

    n_q = len(signal_qs)

    def _port(codes: list[str], i: int) -> tuple[float, float, int]:
        """(主口徑淨報酬, 缺價 -50% 保守口徑淨報酬, 有效檔數)；沒有選股＝現金 0。"""
        if not codes:
            return 0.0, 0.0, 0
        vals = [ret_by_q[i].get(c) for c in codes]
        valid = [float(v) for v in vals if v is not None]
        miss = len(vals) - len(valid)
        main = round(statistics.fmean(valid) - cost, 4) if valid else 0.0
        cons = round((sum(valid) + miss * MISSING_EXIT_CONSERVATIVE_PCT) / len(vals) - cost, 4)
        return main, cons, len(valid)

    def _start_for(key: str | None) -> int:
        if key is None:
            return _start_for("eps_g1")
        for i, feats in enumerate(feats_by_q):
            if feats and sum(1 for f in feats if f.get(key) is not None) / len(feats) >= FEATURE_COVERAGE_MIN:
                return i
        return n_q

    # 3. 具名策略 21 組（含 ±20% 擾動，供滾動驗證）
    named_net: dict[str, dict[float, list[float]]] = {s: {sc: [] for sc in WF_PARAM_SCALES} for s in NAMED_ORDER}
    named_picks: dict[str, dict[float, list[int]]] = {s: {sc: [] for sc in WF_PARAM_SCALES} for s in NAMED_ORDER}
    named_cons: dict[str, list[float]] = {s: [] for s in NAMED_ORDER}
    latest_picks: dict[str, list[str]] = {}
    b0_net: list[float] = []
    b0_picks: list[int] = []
    for i, feats in enumerate(feats_by_q):
        ctx = ctx_by_q[i]
        hits: dict[float, dict[str, list[str]]] = {sc: {s: [] for s in NAMED_ORDER} for sc in WF_PARAM_SCALES}
        tsets = {sc: _top_sets(ctx, sc) for sc in WF_PARAM_SCALES}
        for f in feats:
            for sc in WF_PARAM_SCALES:
                for s, ok in classify_named(f, ctx, sc=sc, top_sets=tsets[sc]).items():
                    if ok:
                        hits[sc][s].append(f["code"])
        for s in NAMED_ORDER:
            for sc in WF_PARAM_SCALES:
                main, cons, nv = _port(hits[sc][s], i)
                named_net[s][sc].append(main)
                named_picks[s][sc].append(nv)
                if sc == 1.0:
                    named_cons[s].append(cons)
            if i == n_q - 1:
                latest_picks[s] = sorted(hits[1.0][s])
        m, _c, nv = _port([f["code"] for f in feats], i)
        b0_net.append(m)
        b0_picks.append(nv)

    named_results: list[dict[str, Any]] = []
    starts: dict[str, int] = {}
    for s in NAMED_ORDER:
        st = _start_for(NAMED_META[s]["needs"])
        starts[s] = st
        sl = slice(st, n_q)
        stats = series_stats(named_net[s][1.0][sl], bench[sl], n_trials=n_named, picks=named_picks[s][1.0][sl],
                             quarters=signal_qs[sl], bench2=bench2[sl])
        cons_stats = series_stats(named_cons[s][sl], bench[sl], n_trials=n_named, quarters=signal_qs[sl])
        wf = _walk_forward_for_strategy(
            {sc: named_net[s][sc][sl] for sc in WF_PARAM_SCALES},
            {sc: [float(x) for x in named_picks[s][sc][sl]] for sc in WF_PARAM_SCALES},
            k_strategies=n_named, bench=bench[sl],
        )
        named_results.append({
            "id": s, "family": NAMED_META[s]["family"], "name": NAMED_META[s]["name"], "desc": NAMED_META[s]["desc"],
            "source": NAMED_META[s]["source"], **stats,
            "conservative_missing_exit": {k: cons_stats[k] for k in ("ann_net_pct", "ann_excess_pct", "p_one_sided")},
            "walk_forward_vs_0050": {k: wf.get(k) for k in ("status", "passed", "n_folds", "efficiency", "oos_sharpe",
                                                             "p_value_one_sided", "summary")},
            "latest_signal_quarter": signal_qs[-1],
            "latest_picks": latest_picks.get(s, []),
        })

    # 4. 成長股 648 組搜尋
    grid_start = _start_for("eps_g1")
    net_by_cfg: list[list[float]] = [[] for _ in configs]
    picks_by_cfg: list[list[int]] = [[] for _ in configs]
    cons_by_cfg: list[list[float]] = [[] for _ in configs]
    for i, feats in enumerate(feats_by_q):
        sets = grid_level_sets(feats)
        by_code = {f["code"]: f for f in feats}
        for k, cfg in enumerate(configs):
            main, cons, nv = _port(grid_picks(cfg, sets, by_code), i)
            net_by_cfg[k].append(main)
            picks_by_cfg[k].append(nv)
            cons_by_cfg[k].append(cons)
    gsl = slice(grid_start, n_q)
    eligible = [k for k in range(n_grid) if statistics.fmean(picks_by_cfg[k][gsl] or [0]) >= MIN_TRAIN_AVG_PICKS]
    ins: list[tuple[float, int]] = []
    for k in eligible:
        st_k = series_stats(net_by_cfg[k][gsl], bench[gsl], n_trials=n_grid)
        if st_k["ann_excess_pct"] is not None:
            ins.append((st_k["ann_excess_pct"], k))
    ins.sort(key=lambda x: (-x[0], x[1]))
    top_in_sample: list[dict[str, Any]] = []
    for _v, k in ins[:10]:
        st_k = series_stats(net_by_cfg[k][gsl], bench[gsl], n_trials=n_grid, picks=picks_by_cfg[k][gsl],
                            quarters=signal_qs[gsl], bench2=bench2[gsl])
        top_in_sample.append({"cfg": configs[k], "id": config_id(configs[k]), "desc": describe_config(configs[k]), **st_k})
    share_beating = round(sum(1 for v, _k in ins if v > 0) / len(ins) * 100.0, 1) if ins else None
    wf_grid = walk_forward_select(net_by_cfg, picks_by_cfg, bench, entry_dates, exit_dates, start=grid_start)
    grid_block = _wf_block(wf_grid, labels=[describe_config(c) for c in configs], bench=bench, bench2=bench2,
                           cons_by_k=cons_by_cfg, signal_qs=signal_qs, n_trials_best=n_grid, net_by_k=net_by_cfg,
                           best_k=ins[0][1] if ins else None)

    # 5. 具名策略輪動（每季挑過去 12 季最好的一組具名策略）
    rot_net = [named_net[s][1.0] for s in NAMED_ORDER]
    rot_picks = [[(named_picks[s][1.0][i] if i >= starts[s] else 0) for i in range(n_q)] for s in NAMED_ORDER]
    rot_cons = [named_cons[s] for s in NAMED_ORDER]
    wf_rot = walk_forward_select(rot_net, rot_picks, bench, entry_dates, exit_dates, start=grid_start)
    best_named = max(named_results, key=lambda x: (x["ann_excess_pct"] if x["ann_excess_pct"] is not None else -1e9))
    rot_block = _wf_block(wf_rot, labels=[NAMED_META[s]["name"] for s in NAMED_ORDER], bench=bench, bench2=bench2,
                          cons_by_k=rot_cons, signal_qs=signal_qs, n_trials_best=n_named, net_by_k=rot_net,
                          best_k=NAMED_ORDER.index(best_named["id"]))
    b0_stats = series_stats(b0_net[gsl], bench[gsl], n_trials=1, picks=b0_picks[gsl], quarters=signal_qs[gsl],
                            bench2=bench2[gsl])

    res: dict[str, Any] = {
        "ready": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "params": {
            "roundtrip_cost_pct": cost,
            "liq_min_k": liq_min_k,
            "min_price": 15.0,
            "hold": "1Q",
            "train_quarters": TRAIN_QUARTERS,
            "min_train_avg_picks": MIN_TRAIN_AVG_PICKS,
            "grid_dims": {k: list(v) for k, v in GRID_DIMS.items()},
            "n_named": n_named,
            "n_grid": n_grid,
        },
        "quarters": quarters_out,
        "price_conflicts": len(conflicts),
        "liquid_market_eq": b0_stats,
        "named": named_results,
        "grid": {
            "start_quarter": signal_qs[grid_start] if grid_start < n_q else None,
            "n_configs": n_grid,
            "n_eligible": len(eligible),
            "share_beating_0050_in_sample_pct": share_beating,
            "top_in_sample": top_in_sample,
            "walk_forward": grid_block,
        },
        "rotation": rot_block,
        "trial_ledger": ledger_res,
        "limitations": [
            "優分析法人共識與導航員分類只有 2026-11 起的快照，沒有歷史資料可回測；這裡的成長率全部是已公告的實際值。",
            "存貨、現金、有息負債、現金流與機構持股比例沒有全市場歷史資料，相關條件改用財報科目近似或略過（見各策略說明）。",
            "AAII 與 Validea 林區篩選的原文頁面未能讀取，門檻依公開摘要整理，細節待驗證。",
            "每季照扣完整進出成本（不扣除前後兩季重疊持股），對低換手策略偏保守。",
            "缺出場價（下市、長期停牌）主口徑剔除；另列缺價當 -50% 的保守口徑。",
            "正 2 是每日再平衡的 2 倍槓桿 ETF，報酬與風險都約為 0050 的 2 倍；比較時請一起看夏普值與最大回落。",
        ],
        "disclaimer": DISCLAIMER,
    }
    res["conclusions"] = build_conclusions(res)
    if internals is not None:
        internals.update({
            "base": base, "signal_qs": signal_qs, "entry_dates": entry_dates, "exit_dates": exit_dates, "px": px,
            "feats_by_q": feats_by_q, "ctx_by_q": ctx_by_q, "ret_by_q": ret_by_q, "bench": bench, "bench2": bench2,
            "cost": cost, "named_net": {s: named_net[s][1.0] for s in NAMED_ORDER},
            "named_picks": {s: named_picks[s][1.0] for s in NAMED_ORDER}, "named_starts": starts,
            # 三個擾動尺度（0.8、1.0、1.2）的完整序列：第 2.1 輪把 ±20% 變體補登進試驗帳本並算進有效試驗數（複審 P2-6）
            "named_net_by_scale": named_net, "named_picks_by_scale": named_picks,
            "grid_net": net_by_cfg, "grid_picks": picks_by_cfg, "grid_start": grid_start, "grid_eligible": eligible,
            "grid_ids": [config_id(c) for c in configs],
            "wf_grid": wf_grid, "wf_rot": wf_rot, "liq_min_k": liq_min_k,
        })
    return res


def build_conclusions(res: dict[str, Any]) -> list[str]:
    out: list[str] = []
    named = res["named"]
    beat = [x for x in named if x["beats_0050"]]
    sig = [x for x in named if x.get("significant_after_bonferroni")]
    beat2 = [x for x in named if x.get("beats_00631l")]
    out.append(
        f"具名策略 {len(named)} 組（林區 10、其他大師 11）中，扣費後年化報酬高於同期含息 0050 的有 {len(beat)} 組"
        + (f"（{'、'.join(x['name'] for x in beat)}）" if beat else "")
        + f"；經 {len(named)} 組多重比較校正後統計上顯著的有 {len(sig)} 組"
        + (f"（{'、'.join(x['name'] for x in sig)}）" if sig else "")
        + f"；年化報酬高於同期正 2 的有 {len(beat2)} 組"
        + (f"（{'、'.join(x['name'] for x in beat2)}）" if beat2 else "")
        + "。"
    )
    g = res["grid"]
    if g["top_in_sample"]:
        t = g["top_in_sample"][0]
        out.append(
            f"648 組成長股參數裡，事後挑最好的一組年化超額 {t['ann_excess_pct']}%，但這是看過答案才挑的；"
            f"648 次比較校正後的 p 值門檻是 {t['bonferroni_alpha']}，這組 p 值 {t['p_one_sided']}，"
            f"{'有' if t['significant_after_bonferroni'] else '沒有'}通過。"
        )
    for label, w in (("參數最佳化（每季從 648 組挑）", g["walk_forward"]), ("具名策略輪動（每季從 21 組挑）", res["rotation"])):
        if w.get("n_quarters"):
            v2 = w.get("vs_00631l") or {}
            out.append(
                f"{label}的誠實成績：{w['first_quarter']}～{w['last_quarter']} 共 {w['n_quarters']} 季，年化 {w['ann_net_pct']}%，"
                f"同期含息 0050 {w['ann_0050_pct']}%（年化超額 {w['ann_excess_pct']}%，單尾 p {w['p_one_sided']}）；"
                f"同期正 2 年化 {v2.get('ann_00631l_pct')}%（年化超額 {v2.get('ann_excess_pct')}%）。"
            )
            same = w.get("in_sample_best_same_window")
            if same:
                out.append(f"  同一段期間，事後最好的那組年化超額 {same['ann_excess_pct']}%；兩者的差距就是「看過答案再挑」多出來的部分。")
    return out


# ── 六、報告 ─────────────────────────────────────────────────────────────────

def _fmt(v: Any, suffix: str = "") -> str:
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "是" if v else "否"
    if isinstance(v, float):
        return f"{v:g}{suffix}"
    return f"{v}{suffix}"


def _wf_lines(title: str, w: dict[str, Any]) -> list[str]:
    v2 = w.get("vs_00631l") or {}
    same = w.get("in_sample_best_same_window") or {}
    return [
        f"### {title}",
        "",
        (f"- 期間：{_fmt(w.get('first_quarter'))}～{_fmt(w.get('last_quarter'))}，{_fmt(w.get('n_quarters'))} 季；"
         f"平均持股 {_fmt(w.get('avg_picks'))} 檔，換選擇 {_fmt(w.get('n_switches'))} 次、共用過 {_fmt(w.get('distinct_choices'))} 種。"),
        (f"- 年化 {_fmt(w.get('ann_net_pct'), '%')}；含息 0050 {_fmt(w.get('ann_0050_pct'), '%')}，年化超額 "
         f"{_fmt(w.get('ann_excess_pct'), '%')}，單尾 p {_fmt(w.get('p_one_sided'))}，勝 0050 季數比 "
         f"{_fmt(w.get('hit_rate_vs_0050_pct'), '%')}；前後半段年化超額 {_fmt(w.get('first_half_ann_excess_pct'), '%')}／"
         f"{_fmt(w.get('second_half_ann_excess_pct'), '%')}。"),
        (f"- 正 2 同期（{_fmt(v2.get('n_quarters'))} 季）年化 {_fmt(v2.get('ann_00631l_pct'), '%')}，本流程 "
         f"{_fmt(v2.get('ann_net_pct'), '%')}，年化超額 {_fmt(v2.get('ann_excess_pct'), '%')}；夏普值 {_fmt(v2.get('sharpe'))} 對 "
         f"{_fmt(v2.get('sharpe_00631l'))}；最大回落 {_fmt(v2.get('max_drawdown_pct'), '%')} 對 {_fmt(v2.get('max_drawdown_00631l_pct'), '%')}。"),
        (f"- 缺價當 -50% 的保守口徑年化超額 {_fmt((w.get('conservative_missing_exit') or {}).get('ann_excess_pct'), '%')}；"
         f"同期事後最好那組年化超額 {_fmt(same.get('ann_excess_pct'), '%')}。"),
        f"- 最常被選中：{'；'.join(f'{k}（{v} 季）' for k, v in (w.get('most_chosen') or [])) or '—'}",
        "",
    ]


def format_markdown(res: dict[str, Any]) -> str:
    if not res.get("ready"):
        return f"# 大師策略與成長股搜尋實證\n\n無法執行：{res.get('error')}\n\n{DISCLAIMER}\n"
    p = res["params"]
    lines = [
        "# 大師策略與成長股搜尋實證（對含息 0050 與正 2）",
        "",
        f"- 產生時間：{res['generated_at']}",
        (f"- 口徑：法定財報截止日後首個交易日進場、持有 1 季、等權；每季扣完整進出成本 {p['roundtrip_cost_pct']}%；"
         f"母體為收盤價 >= 15 元且前 20 日均成交金額 >= {p['liq_min_k'] / 1000:g} 百萬元。"),
        (f"- 試驗數：具名策略 {p['n_named']} 組（計算前寫死規則）、成長股參數 {p['n_grid']} 組、滾動挑選流程 2 組；"
         "全部先記進試驗帳本再計算。"),
        "",
        "## 結論",
        "",
    ]
    lines += [f"- {c}" for c in res["conclusions"]]
    b0 = res["liquid_market_eq"]
    lines += [
        "",
        (f"同期對照：流動性母體全部等權（{b0['first_quarter']}～{b0['last_quarter']}）年化 {_fmt(b0['ann_net_pct'], '%')}，"
         f"含息 0050 年化 {_fmt(b0['ann_0050_pct'], '%')}。"),
        "",
        "## 具名策略 21 組",
        "",
        "| 類別 | 策略 | 期間 | 平均檔數 | 年化（扣費） | 同期 0050 | 年化超額 | 單尾 p | 校正後顯著 | 夏普（0050） | 最大回落 | 對正 2 年化超額 | 缺價當 -50% 超額 | 滾動驗證 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for x in res["named"]:
        wf = x["walk_forward_vs_0050"]
        v2 = x.get("vs_00631l") or {}
        lines.append(
            f"| {x['family']} | {x['name']} | {x['first_quarter']}～{x['last_quarter']}（{x['n_quarters']} 季） | "
            f"{_fmt(x['avg_picks'])} | {_fmt(x['ann_net_pct'], '%')} | {_fmt(x['ann_0050_pct'], '%')} | "
            f"{_fmt(x['ann_excess_pct'], '%')} | {_fmt(x['p_one_sided'])} | {_fmt(x['significant_after_bonferroni'])} | "
            f"{_fmt(x['sharpe'])}（{_fmt(x['sharpe_0050'])}） | {_fmt(x['max_drawdown_pct'], '%')} | "
            f"{_fmt(v2.get('ann_excess_pct'), '%')} | {_fmt(x['conservative_missing_exit']['ann_excess_pct'], '%')} | "
            f"{wf.get('status')} |"
        )
    lines += ["", "規則與出處：", ""]
    lines += [f"- {x['name']}：{x['desc']}。出處：{x['source']}" for x in res["named"]]
    g = res["grid"]
    lines += [
        "",
        "## 讓電腦挑策略（滾動前推，誠實版本）",
        "",
    ]
    lines += _wf_lines("參數最佳化：每季從 648 組成長股參數挑過去 12 季最好的一組", g["walk_forward"])
    lines += _wf_lines("策略輪動：每季從 21 組具名策略挑過去 12 季最好的一組", res["rotation"])
    lines += [
        "## 成長股參數 648 組（事後挑最好，只當過度擬合上限）",
        "",
        (f"- 期間起點：{g['start_quarter']}；平均持股 >= {p['min_train_avg_picks']:g} 檔的有 {g['n_eligible']} 組，"
         f"其中事後看年化報酬高於 0050 的佔 {_fmt(g['share_beating_0050_in_sample_pct'], '%')}。"),
        "",
        "| 名次 | 參數 | 平均檔數 | 年化 | 0050 | 年化超額 | 單尾 p | 648 次校正後通過 | 前半／後半年化超額 | 對正 2 年化超額 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for n, t in enumerate(g["top_in_sample"], start=1):
        v2 = t.get("vs_00631l") or {}
        lines.append(
            f"| {n} | {t['desc']} | {_fmt(t['avg_picks'])} | {_fmt(t['ann_net_pct'], '%')} | {_fmt(t['ann_0050_pct'], '%')} | "
            f"{_fmt(t['ann_excess_pct'], '%')} | {_fmt(t['p_one_sided'])} | {_fmt(t['significant_after_bonferroni'])} | "
            f"{_fmt(t['first_half_ann_excess_pct'], '%')}／{_fmt(t['second_half_ann_excess_pct'], '%')} | "
            f"{_fmt(v2.get('ann_excess_pct'), '%')} |"
        )
    lines += ["", "## 限制", ""]
    lines += [f"- {x}" for x in res["limitations"]]
    tl = res.get("trial_ledger") or {}
    if tl.get("recorded"):
        sm = tl.get("summary") or {}
        lines += ["", (f"試驗帳本：本次新增 {tl.get('added')} 筆、已存在略過 {tl.get('skipped_existing')} 筆；"
                       f"strategy_lab 累計不重複設定 {sm.get('distinct_configs')} 組，雜湊鏈完整：{_fmt(sm.get('chain_ok'))}。")]
    lines += ["", res["disclaimer"], ""]
    return "\n".join(lines)


def write_report(res: dict[str, Any], out_dir: Path = REPORT_DIR) -> dict[str, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.date.today().strftime("%Y%m%d")
    md = out_dir / f"strategy_lab_{stamp}.md"
    js = out_dir / f"strategy_lab_{stamp}.json"
    md.write_text(format_markdown(res), encoding="utf-8")
    js.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return {"markdown": str(md), "json": str(js)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="林區、各家大師策略與成長股參數搜尋（對含息 0050 與正 2）")
    ap.add_argument("--run", action="store_true", required=True)
    ap.add_argument("--no-ledger", action="store_true", help="不記試驗帳本（離線檢查用）")
    ap.add_argument("--liq-min", type=float, default=LIQ_MIN_VALUE_K, help="20 日均成交金額下限（千元）")
    a = ap.parse_args(argv)
    res = run_strategy_lab(liq_min_k=a.liq_min, trial_ledger=None if a.no_ledger else default_ledger_path(),
                           record=not a.no_ledger)
    if not res.get("ready"):
        print(res.get("error"), file=sys.stderr)
        return 1
    paths = write_report(res)
    print("\n".join(res["conclusions"]))
    print(json.dumps(paths, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
