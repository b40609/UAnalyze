"""策略實證第 3 輪：槓桿對齊（選股部位＋台指期多單疊加）、合成正 2，以及 2014 年以前保留期的事前登記與資料閘門。

為什麼有這支（2026-11-29）
- 第 2.1 輪（strategy_lab21，報告 private/research/strategy_lab_r21_20261129.md）的 7 組月頻策略，對含息 0050 的年化超額最高
  +7.30%，對正 2（00631L）全部是負的。正 2 本身是「0050 曝險再加一倍槓桿」，不加槓桿的選股要贏它，等於要多賺一整份大盤報酬。
  比較公平的比法是把曝險對齊：選股部位之外再疊一份台指期多單，讓總股票曝險和正 2 一樣約 2 倍，再比。
  這樣「贏正 2」大致等於「同曝險下贏 0050」。槓桿包裝本身不會產生新的證據，顯著性仍然只看對 0050 的超額。
- 證據不夠的主因是樣本只有 151 個月。market_quotes 正在每晚回補到 2004 年（上市 2004-02-11、上櫃 2007-04-23，含已下市股）。
  2014-03 以前的資料沒有被這 7 組月頻規則用過，是保留期。這一輪先把「要怎麼檢驗」凍結登記，等資料補齊再一次跑完。

這一輪做四件事
A. 槓桿對齊（描述性比較，不是新的顯著性證據）：2014-04～2026-10，7 組 _fx 策略各算
   (1) 主要構造：選股 80%＋保證金現金 20%＋台指期多單名目本金 120%（總股票曝險約 2 倍），每月再平衡、逐日檢查保證金；
   (2) 對照構造：選股 50%＋正 2 50%（不用期貨，總曝險約 1.5 倍）。
   正 2 擇時（T7）持有的就是正 2，本身已經是槓桿部位，不再疊期貨，主要構造那一欄列它自己。
B. 合成正 2：含息 0050 日報酬乘 2、扣融資成本與內扣費用；2014-10-31 以後和實際 00631L 比追蹤差異。
C. 2014 年以前保留期：只登記（規格、通過標準、程式檔雜湊）與資料閘門，這一輪不計算保留期的任何策略報酬。
D. 報告寫到 private/research/strategy_lab_r3_日期.md。

主要構造的假設（都寫進事前登記，改任何一項都要換新的輪次）
- 期貨多單每天的報酬用「含息 0050 當天報酬 − 當天的短期無風險利率」近似（持有成本模型：期貨不領股利、也不用付全額本金，
  兩者相抵後多單的超額報酬約等於含息現貨報酬減融資利率）。台指期追蹤的是加權指數不是 0050，逆價差與正價差也不會剛好等於
  理論值，這一塊的追蹤誤差沒有建模；報告用「合成正 2 對實際正 2」的差距當這個近似誤差的量級參考。
- 無風險利率：中央銀行統計資料庫「五大銀行一個月期存款牌告利率」月資料（holdings/rf_tw_1m_deposit.csv），
  另做固定 0%、1%、2%、3% 的敏感度。保證金現金不計利息（偏保守）。
- 保證金：原始保證金取名目本金的 10%、維持保證金 7.67%（期交所的比例是結算保證金的 1.35 倍與 1.035 倍，兩者相除 0.767）。
  期交所 2026-08-12 公告的臺股期貨原始保證金 701,000 元、維持 538,000 元，約是當時契約價值的 7.7% 與 5.9%；
  行情劇烈時期交所會調高，所以主口徑取 10%，另列 7.7% 與 13.5% 兩個敏感度。
- 追繳：某天收盤保證金現金低於維持保證金，隔一個交易日收盤賣選股（賣出成本照算）把現金補回原始保證金；
  選股賣光還不夠就砍期貨部位；淨值歸零就記為 −100%。
- 期貨成本：單邊 0.02%（期交稅十萬分之二＋手續費＋一檔滑價的概估），每月全部轉倉一次（平舊倉、建新倉各算一次）。
  每月再平衡時選股部位放大或縮小的金額，照股票的買進 0.1925%、賣出 0.4925% 計。

用法（在 uanalyze-mcp 資料夾）
  python -X utf8 -m holdings.strategy_lab3 --run                A＋B 的描述性比較，寫報告（試驗先記進試驗帳本）
  python -X utf8 -m holdings.strategy_lab3 --run --no-ledger    同上，但不記帳本（離線檢查用，報告會標明）
  python -X utf8 -m holdings.strategy_lab3 --register-holdout   保留期事前登記（只寫一次；同一輪次已經登記過不同內容就拒絕）
  python -X utf8 -m holdings.strategy_lab3 --gate               只跑保留期資料閘門，列出還缺什麼
  python -X utf8 -m holdings.strategy_lab3 --holdout            保留期執行：登記相符且資料閘門通過才計算，否則結束碼非 0
"""
from __future__ import annotations

import argparse
import array
import datetime as dt
import hashlib
import itertools
import json
import math
import re
import statistics
import sys
from pathlib import Path
from typing import Any

from . import strategy_lab as sl
from . import strategy_lab2 as sl2
from . import strategy_lab21 as s21
from .factor_lab import BENCHMARK_ETF_CODE, _clean_code
from .stat_guard import student_t_one_sided_p
from .store import ADJ_FACTOR_MAX, ADJ_FACTOR_MIN, DEFAULT_DB, Store
from .trial_ledger import (
    _read_entries,
    _verify_chain,
    default_ledger_path,
    params_hash,
    record_trials_once,
    summarize_trials,
)

HERE = Path(__file__).resolve().parent
ROUND_ID = "r3_20261129"
HOLDOUT_ROUND_ID = "r3_holdout_v2_20261207"
REPORT_DIR = sl2.REPORT_DIR
DISCLAIMER = sl2.DISCLAIMER
LEV2 = sl.BENCH2_CODE
HOLDOUT_RUN_KIND = "strategy_lab_holdout_run"   # 保留期每執行一次記一筆；不算進策略試驗數

# 2014 年以後的視窗（與第 2.1 輪相同，寫死：之後重跑不會因為資料變長而改變數字）
POST_START, POST_END = "2014-04", "2026-10"
# 保留期：到 2014-03 為止（第 2.1 輪從 2014-04 起算）
HOLDOUT_END = "2014-03"
HOLDOUT_CUTOFF_DAY = "2014-04-01"

FX_ORDER, FX_STOCK, FX_TIMING, META_FX = s21.FX_ORDER, s21.FX_STOCK, s21.FX_TIMING, s21.META_FX

# 事前登記要鎖住的程式檔與資料檔（LF 正規化後的 SHA-256）
CODE_FILES: tuple[str, ...] = ("strategy_lab3.py", "strategy_lab21.py", "strategy_lab2.py", "strategy_lab.py",
                               "stat_guard.py", "factor_lab.py", "rf_tw_1m_deposit.csv")
RF_FILE = HERE / "rf_tw_1m_deposit.csv"
RF_SOURCE = ("中央銀行統計資料庫 cpx.cbc.gov.tw/api/DataAPI/Get?FileName=EG2BM01"
             "（五大銀行存放款平均利率：一個月期存款牌告利率，月資料；2026-11-29 讀取，資料更新日 2026-10-28）")
RF_FIXED_SCENARIOS: tuple[float, ...] = (0.0, 1.0, 2.0, 3.0)

# ── 槓桿對齊規格（主要構造） ──
SLEEVE_W = 0.80                 # 選股部位佔淨值
FUT_NOTIONAL = 1.20             # 台指期多單名目本金佔淨值；選股 0.80 + 期貨 1.20 = 總股票曝險 2.00
IM_PCT = 10.0                   # 原始保證金佔名目本金
MM_PCT = 7.67                   # 維持保證金佔名目本金（原始 x 1.035 ÷ 1.35）
FUT_ONE_WAY_COST_PCT = 0.02     # 期貨單邊成本（期交稅 0.002% + 手續費 + 一檔滑價的概估）
CASH_INTEREST_SHARE = 0.0       # 保證金現金計息的比例（0 = 不計息，偏保守）
MARGIN_SENSITIVITY: tuple[tuple[float, float], ...] = ((7.7, 5.9), (13.5, 10.35))
TAIFEX_MARGIN_FACT = ("期交所保證金一覽表（taifex.com.tw/cht/5/indexMarging，更新日期 2026/08/12，2026-11-29 讀取）："
                      "臺股期貨結算保證金 519,000 元、維持保證金 538,000 元、原始保證金 701,000 元；"
                      "當天加權指數約 45,518 點、契約價值約 910 萬元，原始約 7.7%、維持約 5.9%")
# ── 對照構造 ──
MIX_SLEEVE_W = 0.5              # 選股 50% + 正 2 50%
# ── 合成正 2 ──
SYN_LEVERAGE = 2.0
SYN_FEE_PCT = 1.04              # 內扣費用：經理費 1.00% + 保管費 0.04%（元大投信商品頁所列費率；其他交易費用未計）

# ── 保留期規格 ──
HOLDOUT_PRICE_START = "2005-03"     # 只用價量：上市日行情自 2004-02-11 起，250 個交易日回看期滿後的第一個完整月份
HOLDOUT_REVENUE_START = "2010-01"   # 用月營收：統一從 2010-01 起算（最長回看 37 個月，資料閘門要求月營收自 2006-12 起）
OTC_UNIVERSE_FROM = "2008-12-01"    # 上櫃官方除權息係數自 2007-12 起；再留 250 個交易日回看期，上櫃股票自這天起才進母體
JUMP_LIMIT_PCT = 9.0                # 保留期（漲跌幅上限 7%）還原後漲跌超過 9% 視為還原係數缺漏（下跌的門檻隨沒成交的天數放寬）
JUMP_SKIP_ROWS = 5                  # 每檔最前面 5 筆不檢查（新上市櫃前 5 個交易日沒有漲跌幅限制）
JUMP_DAILY_LIMIT_PCT = 7.0          # 保留期的每日漲跌幅上限：隔了幾個交易日沒有成交，下跌的門檻就多放寬幾個跌停
JUMP_CLUSTER_MIN = 10               # 同一天有這麼多檔跳價，視為前面缺了一個交易日（例如沒有回補的週六補行交易日）
MIN_HOLDOUT_MONTHS = 36
HOLM_M = 7
HOLDOUT_ALPHA = 0.05
SUBPERIOD_BEFORE = "2013-05"        # 首輪季頻回測從 2013-05 起算；另列這之前的子期間
_NO_FIN = "季報自 2013Q1 起，保留期內算不出近四季 EPS 與 ROE"
HOLDOUT_PLAN: dict[str, dict[str, Any]] = {
    "M10m_tw_revenue_high_monthly_fx": {
        "start": None, "status": "untestable",
        "note": _NO_FIN + "；規則要求近四季 EPS 為正，保留期內沒有任何一檔符合，無法檢驗。不另外做拿掉 EPS 條件的版本（那是新策略）"},
    "N1_rev_momentum_newhigh_first_fx": {"start": HOLDOUT_REVENUE_START, "status": "full", "note": "用月營收與價量，不用季報"},
    "N2_price_newhigh_rev_confirm_fx": {"start": HOLDOUT_REVENUE_START, "status": "full", "note": "用月營收與價量，不用季報"},
    "N3_revenue_surprise_fx": {"start": HOLDOUT_REVENUE_START, "status": "full", "note": "用月營收（回看 37 個月）與價量，不用季報"},
    "N4_near_52w_high_fx": {"start": HOLDOUT_PRICE_START, "status": "full", "note": "只用價量"},
    "N5_rev_pool_four_factor_fx": {
        "start": HOLDOUT_REVENUE_START, "status": "degraded",
        "note": _NO_FIN + "；規則寫明缺值以 0 計，所以保留期內 ROE 這一項對每一檔都是 0，等於三因子版。照跑照列，但不能列為通過"},
    "T7_00631l_ma200_timing_fx": {
        "start": HOLDOUT_PRICE_START, "status": "full",
        "note": "只用 0050 還原收盤；正 2 在 2014-10-31 才掛牌，保留期內持有的是合成正 2"},
}

GATE_SPEC: dict[str, Any] = {
    "quotes_from_max": "2004-02-27",          # market_quotes 最早日期不得晚於這天
    "window_first_month": "2004-03",
    "window_last_month": HOLDOUT_END,
    "full_years": [2005, 2013],
    "min_trading_days_per_year": 235,
    "max_gap_calendar_days": 16,
    "min_sii_codes_per_month": 600,
    "otc_first_month": "2007-05",
    "min_otc_codes_per_month": 350,
    "bench_coverage_min": 0.99,
    "sii_ex_years": [2004, 2013], "min_sii_ex_per_year": 400,
    "otc_ex_years": [2008, 2013], "min_otc_ex_per_year": 300,
    "bench_ex_years": [2005, 2013],
    "revenue_from_max": "2006-12", "revenue_to": "2014-02", "min_revenue_codes_per_month": 1000,
    "revenue_yoy_share_min": 0.8,
    "min_delisted_codes": 100,                # 最後一筆行情早於 2014-01-01 的代號數（確認含已下市股）
    "max_neutralized_jumps_per_year": 400,
    "max_same_day_jumps": JUMP_CLUSTER_MIN - 1,   # 同一天、與前一筆相鄰（span = 1）的跳價檔數上限；超過代表前面缺交易日
}

KNOWN_BEFORE_HOLDOUT_REGISTRATION: tuple[str, ...] = (
    "第 2.1 輪 7 組策略在 2014-04～2026-10 的全部結果（6 項標準 0 組全過；對含息 0050 年化超額最高是正 2 擇時 +7.30%、營收池四因子 +5.51%；對正 2 全部為負）。",
    "本輪 A 的槓桿對齊結果與 B 的合成正 2 追蹤差異（同一個 2014 年以後的期間）。",
    ("登記時本機 market_quotes 最早到 2011-10-27：2011-10-27～2014-03 的行情已經在本機，但這 7 組月頻規則沒有在這段期間算過任何報酬；"
     "更早的行情登記時還沒有下載。"),
    ("首輪季頻策略的回測自 2013-05 起算，所以 2013-05～2014-03 這 11 個月的市場報酬被其他規則用過（不是這 7 組月頻規則）；"
     "保留期的判定用整段，另外列出 2013-05 以前的子期間。"),
    ("登記前為了訂保留期資料規則，用本機 2011-10-27～2014-03 的還原價做過資料品質檢查：只統計各檔單日漲跌超過 9% 的筆數、"
     "日期、隔了幾個交易日（2012 年 282 筆、2013 年 144 筆，其中 181 筆集中在 5 個缺週六補行交易日之後的日子）；"
     "沒有算任何策略的選股名單或報酬。跳價門檻、每年筆數上限與交易日完整性檢查是看了這些筆數之後訂的。"),
    "候選策略取自已公開的台股回測，來源方的回測期間可能涵蓋保留期；來源方試過多少版本無從得知。",
    "登記與執行由 agent 完成；見證方式是先把程式 commit 並 push，再登記，登記雜湊寫進下一個 commit。",
    ("2026-12-07 開立 v2 輪次（r3_holdout_v2_20261207）重登說明：前輪 r3_holdout_20261129 尚未開箱（runs=0、資料閘門未過、未計算任何保留期報酬），"
     "經跨家唯讀審查發現 5 項鎖檔內程式缺陷（滿倉費用縮放、置換持倉口徑、閘門零係數與獨立日曆漏日、帳本雜湊鏈驗證、正 2 追蹤跨日樣本），"
     "修補並補齊回歸測試後開新輪次重登，舊登記保留於帳本與檔案供稽核；重登當下 market_quotes 最早推至 2005-10-12，仍未計算保留期報酬。"),
)

HOLDOUT_CRITERIA: dict[str, Any] = {
    "round": HOLDOUT_ROUND_ID,
    "window": f"各策略自登記的起算月份到 {HOLDOUT_END}（每月成交日與第 2.1 輪相同；最後一期在 2014-04 的成交日結束）",
    "benchmark": "含息 0050（同一組成交日買進持有、不扣成本；成交日當天沒有成交時用之前最後一筆收盤）",
    "h1_excess_positive": "保留期扣費後年化報酬 − 同期含息 0050 年化報酬 > 0（正好等於 0 不算）",
    "h2_newey_west_holm": (
        "每月超額報酬（策略 − 含息 0050）平均 > 0 的單尾檢定：Newey-West 標準誤（Bartlett 權重、落後期數 = "
        "floor(4 x (月數 ÷ 100) 的 2/9 次方)），p 值用自由度 = 月數 − 1 的 t 分布；"
        f"7 組為一族做 Holm 逐步校正（無法檢驗或樣本不足的也佔名額，固定用 {HOLM_M}），校正後 p <= {HOLDOUT_ALPHA} 才算過"),
    "h3_aligned_beats_synthetic_lev2": (
        "槓桿對齊版（選股策略是主要構造、無風險利率用央行月資料；正 2 擇時是它自己）保留期扣費年化 > 同期合成正 2 年化"
        "（正好等於不算），而且期間內淨值沒有歸零。選股策略另外要求對齊版年化 > 同期「0050 對齊版」（0050 80% + 期貨 120%，"
        "同一個構造、同一組成本）年化：2014 年以後的資料顯示這個構造本身就比正 2 高，只贏正 2 不代表選股有貢獻"),
    "h4_eligible": f"保留期月數 >= {MIN_HOLDOUT_MONTHS}，而且登記的狀態是 full（降階版與無法檢驗的不能列為通過）",
    "holdout_pass": "h1、h2、h3、h4 全部成立",
    "combined_reading": {
        "A": "保留期通過，而且 2014-04～2026-10 扣費後對含息 0050 年化超額 > 0：兩段都支持。才有資格提請另開路線 C v2 紙上帳本（開不開仍由使用者決定）",
        "C": "保留期對含息 0050 年化超額 <= 0：未獲支持，從候選名單移除；不得用保留期資料調整規則後重試（調整後是新策略、新試驗、新登記）",
        "B": "其餘（可檢驗且月數足夠）：方向一致但證據不足，或只通過一段；維持觀察，不新增任何宣稱",
        "na": "無法檢驗或月數不足：只列數字，不判定",
    },
    "also_reported_not_gating": (
        "保留期與 2014 年以後合併的 Newey-West t 值、2013-05 以前的子期間、對照構造（選股 50% + 合成正 2 50%）、"
        "無風險利率固定 0% 到 3% 的敏感度、最大回撤、追繳次數"),
    "run_once": ("保留期只有第一次執行的結果算數；每次執行都在試驗帳本記一筆，報告會寫明是第幾次。"
                 "登記之後改了被鎖住的程式檔或利率資料檔，執行會被擋下來，要換新的輪次 ID 重新登記"),
    "data_rules": [
        (f"上櫃股票：訊號日早於 {OTC_UNIVERSE_FROM} 時，已經有上櫃行情的代號不進母體"
         "（上櫃日行情自 2007-04-23 起、官方除權息係數自 2007-12 起，再留 250 個交易日回看期）"),
        (f"還原係數缺漏的處理（當時漲跌幅上限 {JUMP_DAILY_LIMIT_PCT:g}%；每檔最前面 {JUMP_SKIP_ROWS} 筆不檢查）：保留期內任一檔還原後"
         f"相對前一筆收盤上漲超過 {JUMP_LIMIT_PCT:g}%，不管中間隔了幾個交易日沒有成交，都視為沒有被還原的公司事件"
         "（例如 2011 年以前的減資），把那一筆的報酬改成 0（往前等比例調整還原價）。"
         f"下跌的門檻隨沒有成交的天數放寬：隔 d 個交易日時跌幅超過「{JUMP_LIMIT_PCT:g}% 再加上 d − 1 個跌停」才改成 0，"
         "連續跌停沒有成交的真實下跌與沒被還原的小額除權息缺口都留著當虧損。兩個方向都是寧可少算選股的報酬；每一筆都列在保留期報告"),
        (f"交易日完整性：同一天有 {JUMP_CLUSTER_MIN} 檔以上、與前一筆相鄰的跳價，代表前面缺了一個交易日"
         "（登記時本機日行情沒有任何週六補行交易日的資料，2012-02-04、2012-03-03、2012-12-22、2013-02-23、2013-09-14 的隔一個交易日"
         "各有 28 到 59 檔跳價）。資料閘門遇到這種日子就拒跑，要先把缺的交易日補進來，不用報酬改 0 的方式帶過"),
        "正 2 擇時在保留期持有合成正 2（公式見 synthetic_lev2）；漲跌停門檻照第 2.1 輪（保留期為 6.5%，正 2 為 2 倍）",
        "保留期內季報資料缺：金融業排除只靠月營收表的產業別（與第 2.1 輪相同的限制）",
    ],
}


# ── 一、無風險利率 ───────────────────────────────────────────────────────────

class RiskFree:
    """短期無風險利率（年息百分比）：央行月資料或固定值。月資料範圍以外的月份沿用最近一筆。"""

    def __init__(self, table: dict[str, float] | None = None, *, fixed: float | None = None, label: str = "") -> None:
        self.table = dict(table or {})
        self.fixed = fixed
        self.months = sorted(self.table)
        self.label = label or (f"固定 {fixed:g}%" if fixed is not None else "央行月資料")

    @classmethod
    def load(cls, path: Path = RF_FILE) -> RiskFree:
        table: dict[str, float] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith(("#", "ym")):
                continue
            ym, v = s.split(",")[:2]
            table[ym] = float(v)
        if not table:
            raise ValueError(f"利率資料檔是空的：{path}")
        return cls(table, label="央行月資料（五大銀行一個月期存款牌告利率）")

    @classmethod
    def constant(cls, pct: float) -> RiskFree:
        return cls(None, fixed=float(pct))

    def annual_pct(self, day_iso: str) -> float:
        if self.fixed is not None:
            return self.fixed
        ym = day_iso[:7]
        v = self.table.get(ym)
        if v is not None:
            return v
        if ym < self.months[0]:
            return self.table[self.months[0]]
        prior = [m for m in self.months if m <= ym]
        return self.table[prior[-1]]

    def daily_frac(self, prev_day: str, day: str) -> float:
        """prev_day 收盤到 day 收盤這段的利率（小數；照日曆天數 ÷ 365）。"""
        gap = (dt.date.fromisoformat(day) - dt.date.fromisoformat(prev_day)).days
        return self.annual_pct(day) / 100.0 * gap / 365.0


def file_hash(name: str) -> str:
    return hashlib.sha256((HERE / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def code_hashes() -> dict[str, str]:
    return {name: file_hash(name) for name in CODE_FILES}


# ── 二、每日序列小工具與合成正 2 ─────────────────────────────────────────────

def ff_levels(panel: sl2.DailyPanel, code: str) -> list[float | None]:
    """該檔每個交易日的還原收盤（當天沒有成交沿用前一筆；第一筆以前是 None）。"""
    out: list[float | None] = [None] * len(panel.days)
    if code not in panel.adj:
        return out
    di, adj = panel.di[code], panel.adj[code]
    for k in range(len(di)):
        out[di[k]] = adj[k]
    last: float | None = None
    for u in range(len(out)):
        if out[u] is None:
            out[u] = last
        else:
            last = out[u]
    return out


def daily_mdd_pct(levels: list[float]) -> float | None:
    if not levels:
        return None
    peak, mdd = levels[0], 0.0
    for v in levels:
        peak = max(peak, v)
        if peak > 0:
            mdd = min(mdd, v / peak - 1.0)
    return round(mdd * 100.0, 2)


def synthetic_lev2(panel: sl2.DailyPanel, rf: RiskFree, *, base_code: str = BENCHMARK_ETF_CODE,
                   leverage: float = SYN_LEVERAGE, fee_pct: float = SYN_FEE_PCT) -> tuple[array.array, array.array]:
    """合成正 2 的（交易日索引、淨值）：只在 0050 有成交的日子有值，第一筆 = 1。

    每天的報酬 = 槓桿 x 含息 0050 當天報酬 −（槓桿 − 1）x 當天無風險利率 − 當天內扣費用。
    含息 0050 報酬用還原收盤算；利率與費用照日曆天數 ÷ 365 攤到每個交易日。
    槓桿 − 1 那一份是借來的曝險，付融資利率；基金自己的錢那一份的利息與期貨超額報酬裡的融資成本相抵。
    """
    di, adj = panel.di[base_code], panel.adj[base_code]
    out_i = array.array("i", di)
    out_v = array.array("d", [1.0] * len(di))
    for k in range(1, len(di)):
        d0, d1 = panel.days[di[k - 1]], panel.days[di[k]]
        gap = (dt.date.fromisoformat(d1) - dt.date.fromisoformat(d0)).days
        r = adj[k] / adj[k - 1] - 1.0
        r_syn = leverage * r - (leverage - 1.0) * rf.daily_frac(d0, d1) - fee_pct / 100.0 * gap / 365.0
        out_v[k] = max(out_v[k - 1] * (1.0 + r_syn), 1e-12)
    return out_i, out_v


def _copy_panel(panel: sl2.DailyPanel) -> sl2.DailyPanel:
    p = sl2.DailyPanel()
    p.days = panel.days
    p.di, p.close, p.vol, p.adj = dict(panel.di), dict(panel.close), dict(panel.vol), dict(panel.adj)
    return p


def panel_with_synthetic_lev2(panel: sl2.DailyPanel, rf: RiskFree) -> sl2.DailyPanel:
    """回傳一份新的面板：00631L 整條換成合成正 2（其他代號共用原面板的陣列，不複製）。"""
    p = _copy_panel(panel)
    if BENCHMARK_ETF_CODE not in panel.adj:
        return p
    di, lv = synthetic_lev2(panel, rf)
    p.di[LEV2], p.adj[LEV2], p.close[LEV2] = di, lv, lv
    p.vol[LEV2] = array.array("d", [1.0] * len(di))
    return p


def tracking_report(panel: sl2.DailyPanel, rf: RiskFree) -> dict[str, Any]:
    """合成正 2 對實際 00631L：只用兩邊當天都有成交、而且前一筆也是同一個前一交易日的日子。"""
    if LEV2 not in panel.adj or BENCHMARK_ETF_CODE not in panel.adj:
        return {"ready": False, "error": "面板裡沒有 0050 或 00631L"}
    s_di, s_lv = synthetic_lev2(panel, rf)
    syn = {int(s_di[k]): s_lv[k] for k in range(len(s_di))}
    a_di, a_adj = panel.di[LEV2], panel.adj[LEV2]
    act = {int(a_di[k]): a_adj[k] for k in range(len(a_di))}
    common = sorted(set(syn) & set(act))
    ra: list[float] = []
    rs: list[float] = []
    by_year: dict[str, list[float]] = {}
    skipped_gap_pairs = 0
    for u0, u1 in itertools.pairwise(common):
        a, s = act[u1] / act[u0] - 1.0, syn[u1] / syn[u0] - 1.0
        y = by_year.setdefault(panel.days[u1][:4], [1.0, 1.0])
        y[0] *= 1.0 + a
        y[1] *= 1.0 + s
        if u1 - u0 != 1:
            skipped_gap_pairs += 1
            continue
        ra.append(a)
        rs.append(s)
    if len(ra) < 60:
        return {"ready": False, "n_days": len(ra), "skipped_gap_pairs": skipped_gap_pairs,
                "error": f"相鄰單日重疊的交易日不足 60 天（僅 {len(ra)} 天，另跳過 {skipped_gap_pairs} 組跨日缺口）"}
    years = (dt.date.fromisoformat(panel.days[common[-1]]) - dt.date.fromisoformat(panel.days[common[0]])).days / 365.25
    ga = act[common[-1]] / act[common[0]]
    gs = syn[common[-1]] / syn[common[0]]
    ann_a, ann_s = (ga ** (1.0 / years) - 1.0) * 100.0, (gs ** (1.0 / years) - 1.0) * 100.0
    diff = [s - a for a, s in zip(ra, rs, strict=True)]
    ma, ms = statistics.fmean(ra), statistics.fmean(rs)
    cov = sum((a - ma) * (s - ms) for a, s in zip(ra, rs, strict=True))
    corr = cov / math.sqrt(sum((a - ma) ** 2 for a in ra) * sum((s - ms) ** 2 for s in rs))
    return {
        "ready": True, "first_day": panel.days[common[0]], "last_day": panel.days[common[-1]], "n_days": len(ra),
        "skipped_gap_pairs": skipped_gap_pairs,
        "ann_actual_pct": round(ann_a, 2), "ann_synthetic_pct": round(ann_s, 2), "ann_diff_pct": round(ann_s - ann_a, 2),
        "daily_corr": round(corr, 4),
        "tracking_error_ann_pct": round(statistics.stdev(diff) * math.sqrt(252.0) * 100.0, 2),
        "vol_actual_ann_pct": round(statistics.stdev(ra) * math.sqrt(252.0) * 100.0, 2),
        "vol_synthetic_ann_pct": round(statistics.stdev(rs) * math.sqrt(252.0) * 100.0, 2),
        "by_year": [{"year": y, "actual_pct": round((v[0] - 1.0) * 100.0, 1), "synthetic_pct": round((v[1] - 1.0) * 100.0, 1),
                     "diff_pp": round((v[1] - v[0]) * 100.0, 1)} for y, v in sorted(by_year.items())],
        "rf": rf.label, "fee_pct": SYN_FEE_PCT, "leverage": SYN_LEVERAGE,
    }


def neutralize_jumps(panel: sl2.DailyPanel, *, before_day: str = HOLDOUT_CUTOFF_DAY, limit_pct: float = JUMP_LIMIT_PCT,
                     skip_rows: int = JUMP_SKIP_ROWS) -> tuple[sl2.DailyPanel, list[dict[str, Any]]]:
    """保留期資料規則：before_day 以前，還原後漲跌超過門檻的那一筆視為沒被還原的公司事件，報酬改成 0。

    門檻兩個方向不同，原則是「寧可少算選股的報酬」：
    - 上漲：這一筆相對該檔前一筆收盤漲超過 limit_pct 就改成 0，不管中間隔了幾個交易日沒有成交
      （缺漏的減資係數會讓價格憑空大漲；隔幾天沒成交的真實上漲也一起被拿掉，只會讓選股報酬變低）。
    - 下跌：隔 d 個交易日時，跌幅超過「limit_pct 再加上 d − 1 個跌停」才改成 0（門檻 = (1 − limit_pct) x 0.93 的 d − 1 次方）。
      連續跌停鎖死、沒有成交的真實下跌要留著；沒被還原的小額除權息缺口也留著（當成虧損，同樣偏保守）。
    做法是把那一天以前的還原價全部乘上（當天 ÷ 前一筆），等於補一個還原係數；之後的日子不受影響。
    回傳新的面板（原面板不動）與被處理的清單（含隔了幾個交易日 span）。ETF 與基準代號不處理。
    """
    p = _copy_panel(panel)
    events: list[dict[str, Any]] = []
    lim = limit_pct / 100.0
    down_step = 1.0 - JUMP_DAILY_LIMIT_PCT / 100.0

    def _hit(code_di: Any, adj: Any, t: int) -> bool:
        if not (math.isfinite(adj[t - 1]) and math.isfinite(adj[t]) and adj[t - 1] > 0.0 and adj[t] > 0.0):
            return False
        ratio = adj[t] / adj[t - 1]
        if ratio - 1.0 > lim:
            return True
        return ratio < (1.0 - lim) * down_step ** max(0, code_di[t] - code_di[t - 1] - 1)

    for code, adj in panel.adj.items():
        if not _clean_code(code) or sl2.is_etf_code(code):
            continue
        di = panel.di[code]
        hits = [t for t in range(max(1, skip_rows), len(adj)) if panel.days[di[t]] < before_day and _hit(di, adj, t)]
        if not hits:
            continue
        out = array.array("d", adj)
        hit_set = set(hits)
        f = 1.0
        for t in range(len(adj) - 1, 0, -1):
            out[t] = adj[t] * f
            if t in hit_set:
                f *= adj[t] / adj[t - 1]
        out[0] = adj[0] * f
        p.adj[code] = out
        events += [{"code": code, "day": panel.days[di[t]], "ret_pct": round((adj[t] / adj[t - 1] - 1.0) * 100.0, 2),
                    "span": di[t] - di[t - 1]} for t in hits]
    events.sort(key=lambda e: (e["day"], e["code"]))
    return p, events


# ── 三、選股部位的每日淨值路徑 ───────────────────────────────────────────────

def lots_daily_path(panel: sl2.DailyPanel, r: dict[str, Any], ei: int, xi: int) -> list[float]:
    """由 feasible_period 的結果還原這一期每天收盤的部位淨值（ei 收盤換股前 = 1；最後一筆 = 1 + 當期扣費淨報酬）。

    換股當下的買賣成本記在第一天；期中賣出（停損、順延賣出、過期結清）的成本記在賣出那天。
    """
    n = xi - ei
    val = [0.0] * (n + 1)
    cost = [0.0] * (n + 1)
    for lt in r["lots"]:
        c, w = lt["code"], lt["w"]
        di, adj = panel.di[c], panel.adj[c]
        p = panel.pos_le(c, ei)
        a0 = adj[p]
        sold_day = lt["sold_day"] if lt["sold"] else None
        for k in range(1, n + 1):
            u = ei + k
            if sold_day is not None and u >= sold_day:
                f = lt["ret"]
            else:
                while p + 1 < len(di) and di[p + 1] <= u:
                    p += 1
                f = adj[p] / a0 - 1.0
            val[k] += w * f
        if sold_day is not None:
            c_mid = sl2.SELL_COST_PCT / 100.0 * w * (1.0 + lt["ret"])
            for k in range(max(1, sold_day - ei), n + 1):
                cost[k] += c_mid
    start_cost = (sl2.BUY_COST_PCT * r["buys"] + sl2.SELL_COST_PCT * r["sells_now"]) / 100.0
    return [1.0] + [1.0 - start_cost + val[k] - cost[k] for k in range(1, n + 1)]


def stock_sleeve(panel: sl2.DailyPanel, sched: list[dict[str, Any]], weights_by_i: list[list[tuple[str, float]] | None],
                 *, stop_pct: float | None, i0: int, i1: int) -> dict[str, Any]:
    """選股部位（成交可行性口徑）由第 i0 期到第 i1 期的每月扣費淨報酬與每日淨值路徑。

    每期呼叫 strategy_lab2.feasible_period（和第 2.1 輪同一個函式），持股逐期接續；i0 以前沒有部位。
    """
    n_p = len(sched) - 1
    net: list[float | None] = [None] * n_p
    paths: list[list[float] | None] = [None] * n_p
    n_held = [0] * n_p
    prev_end: dict[str, float] = {}
    for i in range(i0, i1 + 1):
        w_in = weights_by_i[i]
        if w_in is None:
            continue
        ei, xi = sched[i]["ei"], sched[i + 1]["ei"]
        r = sl2.feasible_period(panel, ei, xi, prev_end, dict(w_in), stop_pct=stop_pct)
        prev_end = r["end_weights"]
        net[i] = round(r["net_pct"], 4)
        paths[i] = lots_daily_path(panel, r, ei, xi)
        n_held[i] = len(r["start_weights"])
    return {"net": net, "paths": paths, "n_held": n_held}


def timing_sleeve(tm: dict[str, Any], sched: list[dict[str, Any]], *, i0: int, i1: int) -> dict[str, Any]:
    """正 2 擇時由 timing_series 的每日部位還原每月淨報酬與每日淨值路徑（任何一天資料不足的期別是 None）。"""
    n_p = len(sched) - 1
    net: list[float | None] = [None] * n_p
    paths: list[list[float] | None] = [None] * n_p
    pos, sw, fwd, cost = tm.get("pos_by_day"), tm.get("sw_by_day"), tm.get("fwd_by_day"), tm.get("one_way_cost_pct")
    if pos is None:
        return {"net": net, "paths": paths, "n_held": [0] * n_p}
    for i in range(i0, i1 + 1):
        ei, xi = sched[i]["ei"], sched[i + 1]["ei"]
        path = [1.0]
        ok = xi > ei
        for u in range(ei + 1, xi + 1):
            if pos[u] is None or fwd[u] is None:
                ok = False
                break
            path.append(path[-1] * (1.0 + (pos[u] * fwd[u] - sw[u] * cost) / 100.0))
        if ok:
            net[i] = round((path[-1] - 1.0) * 100.0, 4)
            paths[i] = path
    return {"net": net, "paths": paths, "n_held": [0] * n_p}


def bench_sleeve(panel: sl2.DailyPanel, sched: list[dict[str, Any]], *, i0: int, i1: int,
                 code: str = BENCHMARK_ETF_CODE) -> dict[str, Any]:
    """把含息 0050 自己當成「選股部位」（買進持有、不扣成本，與基準的算法相同）。

    用來算「0050 對齊版」：0050 80% + 期貨 120%。對齊後的選股策略要和它比，才看得出選股有沒有貢獻；
    只和正 2 比的話，構造本身的差異（沒有內扣費用、再平衡頻率不同）會被誤認成選股的功勞。
    """
    n_p = len(sched) - 1
    ff = ff_levels(panel, code)
    net: list[float | None] = [None] * n_p
    paths: list[list[float] | None] = [None] * n_p
    for i in range(i0, i1 + 1):
        ei, xi = sched[i]["ei"], sched[i + 1]["ei"]
        if ff[ei] is None:
            continue
        path = [float(ff[u]) / float(ff[ei]) for u in range(ei, xi + 1)]  # type: ignore[arg-type]
        paths[i] = path
        net[i] = round((path[-1] - 1.0) * 100.0, 4)
    return {"net": net, "paths": paths, "n_held": [1] * n_p}


# ── 四、槓桿對齊：選股＋台指期多單疊加 ───────────────────────────────────────

def overlay_spec(*, im_pct: float = IM_PCT, mm_pct: float = MM_PCT) -> dict[str, float]:
    return {"sleeve_w": SLEEVE_W, "fut_notional": FUT_NOTIONAL, "im_pct": im_pct, "mm_pct": mm_pct,
            "fut_one_way_cost_pct": FUT_ONE_WAY_COST_PCT, "cash_interest_share": CASH_INTEREST_SHARE,
            "stock_buy_cost_pct": sl2.BUY_COST_PCT, "stock_sell_cost_pct": sl2.SELL_COST_PCT}


def overlay_period(path: list[float], bench_seg: list[float], rf_seg: list[float], spec: dict[str, float],
                   prev: dict[str, float] | None) -> dict[str, Any]:
    """主要構造的一期（單位：期初淨值 = 1）。

    path：選股部位每日淨值（長度 n+1，第 0 筆 = 1）；bench_seg：含息 0050 每日還原收盤（長度 n+1）；
    rf_seg：每個交易日的無風險利率（小數，長度 n+1，第 0 筆不用）；prev：上一期期末的選股與期貨名目本金佔淨值比重
    （第一期傳 None）。
    流程：
    1. 期初再平衡：選股調到淨值的 sleeve_w、其餘是保證金現金、期貨名目本金調到 fut_notional。
       成本 = 選股調整金額 x 股票買或賣的成本 + 期貨轉倉（平掉舊倉、建立新倉各算一次單邊成本）；第一期只有建倉。
    2. 每天：選股照自己的路徑漲跌；期貨損益 = 名目本金 x（含息 0050 當天報酬 − 當天利率），當天進出保證金現金，名目本金跟著變。
    3. 前一個交易日收盤被追繳的，今天收盤賣選股（扣賣出成本）把現金補回原始保證金；選股賣光還不夠就砍期貨到保證金足夠。
    4. 今天收盤現金低於維持保證金就記一次追繳，隔一個交易日處理（期末最後一天被追繳的，由下一期的再平衡處理）。
    5. 淨值（選股 + 現金）<= 0 記為歸零。
    """
    w, k = spec["sleeve_w"], spec["fut_notional"]
    im, mm = spec["im_pct"] / 100.0, spec["mm_pct"] / 100.0
    fc, sell_c = spec["fut_one_way_cost_pct"] / 100.0, spec["stock_sell_cost_pct"] / 100.0
    if prev is None:
        cost0 = fc * k
    else:
        d = w - prev["s_frac"]
        cost0 = ((spec["stock_buy_cost_pct"] * max(d, 0.0) + spec["stock_sell_cost_pct"] * max(-d, 0.0)) / 100.0
                 + fc * (prev["f_frac"] + k))
    e0 = 1.0 - cost0
    s, c, f = w * e0, (1.0 - w) * e0, k * e0
    equity = [1.0]
    calls: list[int] = []
    out: dict[str, Any] = {"rebalance_cost": cost0, "margin_sale_cost": 0.0, "margin_sold": 0.0, "forced_cuts": 0, "bust": False}
    pending = False
    for t in range(1, len(path)):
        r_s = path[t] / path[t - 1] - 1.0 if path[t - 1] > 0 else -1.0
        r_f = bench_seg[t] / bench_seg[t - 1] - 1.0 - rf_seg[t]
        s *= 1.0 + r_s
        c += c * rf_seg[t] * spec["cash_interest_share"]
        c += f * r_f
        f *= 1.0 + r_f
        if pending:
            need = im * f - c
            if need > 0:
                sold = min(s, need / (1.0 - sell_c))
                s -= sold
                c += sold * (1.0 - sell_c)
                out["margin_sale_cost"] += sold * sell_c
                out["margin_sold"] += sold
                if c < im * f - 1e-12 and c > 0:
                    # 砍到「扣掉平倉成本後的現金 = 新名目本金 x 原始保證金」：c − fc x (f − f') = im x f'
                    f_new = max(0.0, (c - fc * f) / (im - fc))
                    c -= fc * (f - f_new)
                    f = f_new
                    out["forced_cuts"] += 1
            pending = False
        if s + c <= 0:
            out["bust"] = True
            equity.append(0.0)
            break
        if c < mm * f:
            calls.append(t)
            pending = True
        equity.append(s + c)
    e_end = equity[-1]
    out.update({"equity": equity, "net_pct": (e_end - 1.0) * 100.0, "calls": calls,
                "end": {"s_frac": s / e_end, "f_frac": f / e_end} if e_end > 0 else None})
    return out


def simulate_overlay(sleeve: dict[str, Any], sched: list[dict[str, Any]], days: list[str], bench_ff: list[float | None],
                     rf: RiskFree, spec: dict[str, float], *, i0: int, i1: int) -> dict[str, Any]:
    """把 overlay_period 逐期串起來。回傳每月扣費淨報酬、每日淨值曲線的最大回撤、追繳紀錄與成本合計。"""
    n_p = len(sched) - 1
    net: list[float | None] = [None] * n_p
    prev: dict[str, float] | None = None
    curve: list[float] = [1.0]
    call_days: list[str] = []
    tot = {"rebalance_cost": 0.0, "margin_sale_cost": 0.0, "margin_sold": 0.0, "forced_cuts": 0}
    bust_at: str | None = None
    for i in range(i0, i1 + 1):
        path = sleeve["paths"][i]
        ei, xi = sched[i]["ei"], sched[i + 1]["ei"]
        if bust_at is not None:
            net[i] = 0.0 if path is not None else None
            continue
        if path is None or bench_ff[ei] is None:
            prev = None
            continue
        b_seg = [float(bench_ff[u]) for u in range(ei, xi + 1)]  # type: ignore[arg-type]
        rf_seg = [0.0] + [rf.daily_frac(days[u - 1], days[u]) for u in range(ei + 1, xi + 1)]
        r = overlay_period(path, b_seg, rf_seg, spec, prev)
        net[i] = round(r["net_pct"], 4)
        base = curve[-1]
        curve += [base * v for v in r["equity"][1:]]
        call_days += [days[ei + t] for t in r["calls"]]
        for key in tot:
            tot[key] += r[key]
        if r["bust"]:
            bust_at = days[min(xi, ei + len(r["equity"]) - 1)]
            net[i] = -100.0
            continue
        prev = r["end"]
    return {"net": net, "daily_mdd_pct": daily_mdd_pct(curve), "n_calls": len(call_days), "call_days": call_days,
            "bust_at": bust_at, "forced_cuts": tot["forced_cuts"],
            "rebalance_cost_sum_pct": round(tot["rebalance_cost"] * 100.0, 3),
            "margin_sale_cost_sum_pct": round(tot["margin_sale_cost"] * 100.0, 3),
            "margin_sold_sum_pct": round(tot["margin_sold"] * 100.0, 2)}


def aligned_bench(core: dict[str, Any], rf: RiskFree, *, i0: int, i1: int, spec: dict[str, float] | None = None) -> dict[str, Any]:
    """0050 對齊版（0050 80% + 保證金現金 20% + 期貨 120%）在同一組期間的結果。"""
    panel, sched = core["panel"], core["sched"]
    return simulate_overlay(bench_sleeve(panel, sched, i0=i0, i1=i1), sched, panel.days, ff_levels(panel, BENCHMARK_ETF_CODE),
                            rf, spec or overlay_spec(), i0=i0, i1=i1)


def simulate_mix(sleeve_net: list[float | None], lev2_net: list[float | None], *, i0: int, i1: int,
                 sleeve_w: float = MIX_SLEEVE_W) -> list[float | None]:
    """對照構造：選股 sleeve_w + 正 2（1 − sleeve_w），每月再平衡回目標比重。

    成本：建倉時正 2 那一邊扣 ETF 單邊成本（選股那一邊的買進成本已經在選股報酬裡）；之後每月把漂移的比重調回來，
    選股調整的金額照股票買或賣的成本、正 2 調整的金額照 ETF 單邊成本。任一邊沒有資料的月份是 None。
    """
    out: list[float | None] = [None] * len(sleeve_net)
    prev_w: float | None = None
    etf_c = sl2.ETF_ONE_WAY_COST_PCT
    for i in range(i0, i1 + 1):
        rs, rl = sleeve_net[i], lev2_net[i]
        if rs is None or rl is None:
            prev_w = None
            continue
        if prev_w is None:
            cost = etf_c * (1.0 - sleeve_w)
        else:
            d = sleeve_w - prev_w
            cost = sl2.BUY_COST_PCT * max(d, 0.0) + sl2.SELL_COST_PCT * max(-d, 0.0) + etf_c * abs(d)
        g_s, g_l = sleeve_w * (1.0 + rs / 100.0), (1.0 - sleeve_w) * (1.0 + rl / 100.0)
        tot = g_s + g_l
        out[i] = round((tot - 1.0) * 100.0 - cost, 4)
        prev_w = g_s / tot if tot > 0 else None
    return out


# ── 五、統計 ─────────────────────────────────────────────────────────────────

def nw_lag(n: int) -> int:
    return math.floor(4.0 * (n / 100.0) ** (2.0 / 9.0)) if n > 0 else 0


def newey_west_t(xs: list[float], *, lag: int | None = None) -> dict[str, Any]:
    """平均 > 0 的單尾檢定，標準誤用 Newey-West（Bartlett 權重）。p 值用自由度 n − 1 的 t 分布。"""
    n = len(xs)
    if n < 3:
        return {"n": n, "mean": statistics.fmean(xs) if xs else None, "t": None, "p_one_sided": None, "lag": None, "se": None}
    L = nw_lag(n) if lag is None else int(lag)
    L = max(0, min(L, n - 1))
    m = statistics.fmean(xs)
    e = [x - m for x in xs]
    lrv = sum(v * v for v in e) / n
    for j in range(1, L + 1):
        g = sum(e[t] * e[t - j] for t in range(j, n)) / n
        lrv += 2.0 * (1.0 - j / (L + 1.0)) * g
    if lrv <= 0:
        return {"n": n, "mean": round(m, 4), "t": None, "p_one_sided": None, "lag": L, "se": None}
    se = math.sqrt(lrv / n)
    t = m / se
    return {"n": n, "mean": round(m, 4), "se": round(se, 4), "t": round(t, 3), "lag": L,
            "p_one_sided": float(f"{student_t_one_sided_p(t, n - 1):.4g}")}


def holm_adjust(pvals: dict[str, float], *, m_total: int) -> dict[str, float]:
    """Holm 逐步校正後的 p 值；m_total 是整族的假設數（沒有進檢定的也佔名額，所以比只算有檢定的更保守）。"""
    order = sorted(pvals, key=lambda k: (pvals[k], k))
    out: dict[str, float] = {}
    running = 0.0
    for j, key in enumerate(order):
        running = max(running, min(1.0, (m_total - j) * pvals[key]))
        out[key] = float(f"{running:.4g}")
    return out


def summarize(net: list[float | None], labels: list[str], idx: list[int]) -> dict[str, Any]:
    use = [i for i in idx if net[i] is not None]
    r = [float(net[i]) for i in use]  # type: ignore[arg-type]
    if not r:
        return {"n": 0}
    wi = min(use, key=lambda i: net[i])  # type: ignore[arg-type,return-value]
    return {"n": len(r), "first": labels[use[0]], "last": labels[use[-1]], "ann_pct": sl2._ann_pct(r, 12.0),
            "mdd_pct": sl._max_drawdown_pct(r), "sharpe": sl2._sharpe_ann(r, 12.0),
            "worst_month_pct": round(float(net[wi]), 2), "worst_month": labels[wi]}  # type: ignore[arg-type]


def compare(net: list[float | None], other: list[float | None], idx: list[int]) -> dict[str, Any]:
    """兩條月報酬序列在共同有資料的月份上的年化與差距（年化相減）。"""
    use = [i for i in idx if net[i] is not None and other[i] is not None]
    a = [float(net[i]) for i in use]    # type: ignore[arg-type]
    b = [float(other[i]) for i in use]  # type: ignore[arg-type]
    if not a:
        return {"n": 0, "ann_pct": None, "ann_other_pct": None, "ann_excess_pct": None}
    aa, ab = sl2._ann_pct(a, 12.0), sl2._ann_pct(b, 12.0)
    ex = [x - y for x, y in zip(a, b, strict=True)]
    return {"n": len(a), "ann_pct": aa, "ann_other_pct": ab,
            "ann_excess_pct": round(aa - ab, 2) if (aa is not None and ab is not None) else None,
            "mean_excess_pct": round(statistics.fmean(ex), 4), "nw": newey_west_t(ex)}


# ── 六、共用核心：建面板、逐月選股、算各部位 ─────────────────────────────────

def build_core(store: Store, *, starts: dict[str, str | None], end_label: str, holdout: bool, rf: RiskFree,
               liq_min_k: float = sl.LIQ_MIN_VALUE_K, base: dict[str, Any] | None = None,
               panel: sl2.DailyPanel | None = None, _holdout_authorized: bool = False, log=print) -> dict[str, Any]:
    """建立每日面板與月頻排程，從各策略的起算月份到 end_label 逐月選股，算出選股部位的每月報酬與每日路徑。

    holdout=False（2014 年以後）：面板就是 market_quotes 的原樣，流程與第 2.1 輪相同；起算月份早於 POST_START 會被拒絕，
    避免不小心算到保留期。
    holdout=True（保留期）：先套保留期資料規則（還原係數缺漏的單日跳價改成 0、上櫃股票 2008-12 以前不進母體），
    正 2 換成合成正 2。這個分支必須經由 run_holdout 驗證事前登記與資料閘門授權才能呼叫。
    """
    live = {s: v for s, v in starts.items() if v}
    if holdout and not _holdout_authorized:
        raise PermissionError("禁止繞過 run_holdout 事前登記與資料閘門直接呼叫 build_core(..., holdout=True)。")
    if not holdout and any(v < POST_START for v in live.values()):
        raise ValueError(f"起算月份早於 {POST_START} 的只能走保留期流程（run_holdout）。")
    base = base or sl._load_base(store, min_market_coverage=0)
    panel = panel or sl2.DailyPanel.load(store, base["adj_by_code"])
    raw_panel = panel
    jumps: list[dict[str, Any]] = []
    otc_first: dict[str, str] = {}
    if holdout:
        panel, jumps = neutralize_jumps(panel)
        panel = panel_with_synthetic_lev2(panel, rf)
        otc_first = {r[0]: r[1] for r in store.db.execute(
            "SELECT code, MIN(date) FROM market_quotes WHERE market = 'otc' AND date < ? GROUP BY code", (OTC_UNIVERSE_FROM,))}
    sched = sl2.monthly_schedule(panel.days)
    n_p = len(sched) - 1
    labels = [pt["ym"] for pt in sched[:n_p]] if n_p > 0 else []
    pos = {lab: i for i, lab in enumerate(labels)}
    missing = sorted({v for v in (*live.values(), end_label) if v not in pos})
    if missing:
        return {"ready": False, "error": f"月頻排程裡沒有這些月份（資料還沒有涵蓋）：{'、'.join(missing)}"}
    i1 = pos[end_label]
    start_i = {s: pos[v] for s, v in live.items()}
    if any(i > i1 for i in start_i.values()):
        return {"ready": False, "error": "起算月份晚於結束月份。"}
    md = sl2.MonthlyData(base)
    stock = [s for s in FX_STOCK if s in start_i]
    weights: dict[str, list[list[tuple[str, float]] | None]] = {s: [None] * n_p for s in stock}
    universe_n = [0] * n_p
    otc_excluded = 0
    if stock:
        lo = min(start_i[s] for s in stock)
        log(f"strategy_lab3：{labels[lo]}～{labels[i1]} 逐月建構特徵與目標權重（{'保留期' if holdout else '2014 年以後'}）")
        for i in range(lo, i1 + 1):
            feats = [f for f in sl2.month_features(panel, md, sched[i], liq_min_k=liq_min_k) if not sl2.is_etf_code(f["code"])]
            if holdout and sched[i]["signal_day"] < OTC_UNIVERSE_FROM:
                n0 = len(feats)
                feats = [f for f in feats if not (f["code"] in otc_first and otc_first[f["code"]] <= sched[i]["signal_day"])]
                otc_excluded += n0 - len(feats)
            universe_n[i] = len(feats)
            for s in stock:
                if i >= start_i[s]:
                    weights[s][i] = sl2.monthly_picks(META_FX[s]["base"], feats)
    sleeves: dict[str, dict[str, Any]] = {}
    for s in stock:
        sleeves[s] = stock_sleeve(panel, sched, weights[s], stop_pct=META_FX[s]["stop_pct"], i0=start_i[s], i1=i1)
    tm: dict[str, Any] | None = None
    if FX_TIMING in start_i:
        tm = sl2.timing_series(panel, sched, feasible=True)
        sleeves[FX_TIMING] = timing_sleeve(tm, sched, i0=start_i[FX_TIMING], i1=i1)
    bench, bench_stale = sl2.bench_series(panel, sched, BENCHMARK_ETF_CODE, fallback=True)
    lev2, _st2 = sl2.bench_series(panel, sched, LEV2, fallback=True)   # 保留期這一條就是合成正 2
    return {"ready": True, "panel": panel, "raw_panel": raw_panel, "base": base, "sched": sched, "labels": labels,
            "start_i": start_i, "i1": i1, "sleeves": sleeves, "weights": weights, "bench": bench, "lev2": lev2,
            "bench_stale": [labels[i] for i in bench_stale], "universe_n": universe_n, "timing": tm,
            "jumps": jumps, "otc_excluded": otc_excluded, "holdout": holdout}


def constructs_for(core: dict[str, Any], sid: str, rf: RiskFree, *, lev2_for_mix: list[float | None],
                   spec: dict[str, float] | None = None) -> dict[str, Any]:
    """單一策略的兩種構造。正 2 擇時不疊期貨（主要構造 = 它自己）。"""
    sleeve, sched, i1 = core["sleeves"][sid], core["sched"], core["i1"]
    i0 = core["start_i"][sid]
    if sid == FX_TIMING:
        aligned: dict[str, Any] = {"net": sleeve["net"], "n_calls": 0, "call_days": [], "bust_at": None, "forced_cuts": 0,
                                   "daily_mdd_pct": None, "is_self": True}
    else:
        bench_ff = ff_levels(core["panel"], BENCHMARK_ETF_CODE)
        aligned = simulate_overlay(sleeve, sched, core["panel"].days, bench_ff, rf, spec or overlay_spec(), i0=i0, i1=i1)
        aligned["is_self"] = False
    return {"aligned": aligned, "mix": simulate_mix(sleeve["net"], lev2_for_mix, i0=i0, i1=i1)}


# ── 七、A＋B：2014 年以後的槓桿對齊與合成正 2（描述性比較） ──────────────────

def la_id(sid: str, tag: str) -> str:
    return f"{sid}@{tag}"


def ledger_items_alignment() -> list[tuple[str, dict[str, Any]]]:
    """本輪 A＋B 在真實資料上算的全部變體（描述性比較也算試驗，照實記帳）。"""
    items: list[tuple[str, dict[str, Any]]] = []
    ex = s21._exec_rule_hash()
    common = {"window": f"{POST_START}~{POST_END}", "exec_rule": ex, "round": ROUND_ID}
    for s in FX_STOCK:
        for rf_tag in ("rf_cbc", *(f"rf_{v:g}" for v in RF_FIXED_SCENARIOS)):
            items.append((la_id(s, f"la:{rf_tag}"), {**common, "base": s, "construct": "overlay", "rf": rf_tag, **overlay_spec()}))
        for im, mm in MARGIN_SENSITIVITY:
            items.append((la_id(s, f"la:rf_cbc:im{im:g}"), {**common, "base": s, "construct": "overlay", "rf": "rf_cbc",
                                                            **overlay_spec(im_pct=im, mm_pct=mm)}))
    for s in FX_ORDER:
        items.append((la_id(s, "mix50"), {**common, "base": s, "construct": "mix", "sleeve_w": MIX_SLEEVE_W,
                                          "etf_one_way_pct": sl2.ETF_ONE_WAY_COST_PCT}))
    for rf_tag in ("rf_cbc", *(f"rf_{v:g}" for v in RF_FIXED_SCENARIOS)):
        items.append((f"SYN_LEV2@{rf_tag}", {**common, "construct": "synthetic_lev2", "leverage": SYN_LEVERAGE,
                                             "fee_pct": SYN_FEE_PCT, "rf": rf_tag}))
        items.append((f"ALIGNED_0050@la:{rf_tag}", {**common, "base": BENCHMARK_ETF_CODE, "construct": "overlay", "rf": rf_tag,
                                                    **overlay_spec()}))
    return items


def _r21_check(core: dict[str, Any], lev2_actual: list[float | None], idx: list[int], old_json: Path | None) -> dict[str, Any]:
    """選股部位的月報酬用本檔重算，和第 2.1 輪報告逐項比（確認兩支程式算的是同一件事）。"""
    path = old_json if old_json is not None else REPORT_DIR / "strategy_lab_r21_20261129.json"
    if not path.exists():
        return {"checked": False, "note": "找不到第 2.1 輪報告的 JSON，未比對。"}
    rep = json.loads(path.read_text(encoding="utf-8"))
    by = {r["id"]: r for r in rep["monthly"]["rows"]}
    ms = slice(idx[0], idx[-1] + 1)
    rows = []
    for s in FX_ORDER:
        st = sl2.period_stats(core["sleeves"][s]["net"][ms], core["bench"][ms], per_year=12.0, bench2=lev2_actual[ms])
        r = by.get(s) or {}
        now = (st["ann_net_pct"], st["ann_excess_pct"], st["t_stat"], (st.get("vs_00631l") or {}).get("ann_excess_pct"))
        was = (r.get("ann_net_pct"), r.get("ann_excess_pct"), r.get("t_stat"), (r.get("vs_00631l") or {}).get("ann_excess_pct"))
        rows.append({"id": s, "now": now, "report": was, "same": now == was})
    return {"checked": True, "all_same": all(x["same"] for x in rows), "rows": rows,
            "report_fingerprint": rep.get("data_fingerprint"),
            "basis": "年化扣費、對 0050 年化超額、t 值、對正 2 年化超額"}


def run_alignment(store: Store | None = None, *, trial_ledger: Path | str | None = None, record: bool = True,
                  old_report_json: Path | None = None, prereg_dir: Path | None = None, today: dt.date | None = None,
                  log=print) -> dict[str, Any]:
    """A＋B：2014-04～2026-10 的槓桿對齊、對照構造與合成正 2 追蹤差異。描述性比較，不做通過與否的判定。"""
    store = store or Store(readonly=True)
    rf_cbc = RiskFree.load()
    scen: dict[str, RiskFree] = {"rf_cbc": rf_cbc, **{f"rf_{v:g}": RiskFree.constant(v) for v in RF_FIXED_SCENARIOS}}
    led: dict[str, Any] = {"recorded": False}
    if record:
        trial_ledger = trial_ledger if trial_ledger is not None else default_ledger_path()
        added = record_trials_once(ledger_items_alignment(), kind=sl.LEDGER_KIND, data_fingerprint=sl._fingerprint(store),
                                   path=trial_ledger)
        led = {"recorded": True, "trials_added": added["added"], "trials_existing": added["skipped_existing"],
               "summary": summarize_trials(kind=sl.LEDGER_KIND, path=trial_ledger)}
    core = build_core(store, starts={s: POST_START for s in FX_ORDER}, end_label=POST_END, holdout=False, rf=rf_cbc, log=log)
    if not core.get("ready"):
        return {"ready": False, "error": core.get("error"), "disclaimer": DISCLAIMER}
    labels, sched, panel, i1 = core["labels"], core["sched"], core["panel"], core["i1"]
    i0 = min(core["start_i"].values())
    idx = list(range(i0, i1 + 1))
    bench, lev2 = core["bench"], core["lev2"]
    syn: dict[str, list[float | None]] = {
        tag: sl2.bench_series(panel_with_synthetic_lev2(panel, r), sched, LEV2, fallback=True)[0] for tag, r in scen.items()}
    log("strategy_lab3：槓桿對齊（主要構造 x 利率 5 種 + 保證金 2 種）與對照構造")
    base_al = {tag: aligned_bench(core, r, i0=i0, i1=i1) for tag, r in scen.items()}
    rows: list[dict[str, Any]] = []
    for s in FX_ORDER:
        sleeve = core["sleeves"][s]["net"]
        main = constructs_for(core, s, rf_cbc, lev2_for_mix=lev2)
        al = main["aligned"]
        row: dict[str, Any] = {
            "id": s, "name": META_FX[s]["name"], "aligned_is_self": al["is_self"],
            "sleeve": {**summarize(sleeve, labels, idx), "vs_0050": compare(sleeve, bench, idx), "vs_lev2": compare(sleeve, lev2, idx)},
            "aligned": {**summarize(al["net"], labels, idx), "daily_mdd_pct": al["daily_mdd_pct"], "n_calls": al["n_calls"],
                        "call_days": al["call_days"], "forced_cuts": al["forced_cuts"], "bust_at": al["bust_at"],
                        "rebalance_cost_sum_pct": al.get("rebalance_cost_sum_pct"),
                        "margin_sale_cost_sum_pct": al.get("margin_sale_cost_sum_pct"),
                        "vs_0050": compare(al["net"], bench, idx), "vs_lev2": compare(al["net"], lev2, idx),
                        "vs_syn_lev2": compare(al["net"], syn["rf_cbc"], idx),
                        "vs_aligned_0050": compare(al["net"], base_al["rf_cbc"]["net"], idx)},
            "mix": {**summarize(main["mix"], labels, idx), "vs_lev2": compare(main["mix"], lev2, idx),
                    "vs_0050": compare(main["mix"], bench, idx)},
            "rf_sensitivity": [], "margin_sensitivity": [],
        }
        if not al["is_self"]:
            for tag, r in scen.items():
                a2 = al if tag == "rf_cbc" else constructs_for(core, s, r, lev2_for_mix=lev2)["aligned"]
                row["rf_sensitivity"].append({"rf": tag, "label": r.label, **{k: v for k, v in summarize(a2["net"], labels, idx).items()
                                                                              if k in ("ann_pct", "mdd_pct")},
                                              "n_calls": a2["n_calls"], "vs_lev2_ann_excess_pct": compare(a2["net"], lev2, idx)["ann_excess_pct"],
                                              "vs_syn_lev2_ann_excess_pct": compare(a2["net"], syn[tag], idx)["ann_excess_pct"],
                                              "vs_aligned_0050_ann_excess_pct": compare(a2["net"], base_al[tag]["net"], idx)["ann_excess_pct"]})
            for im, mm in MARGIN_SENSITIVITY:
                a3 = constructs_for(core, s, rf_cbc, lev2_for_mix=lev2, spec=overlay_spec(im_pct=im, mm_pct=mm))["aligned"]
                row["margin_sensitivity"].append({"im_pct": im, "mm_pct": mm, "ann_pct": summarize(a3["net"], labels, idx).get("ann_pct"),
                                                  "n_calls": a3["n_calls"], "forced_cuts": a3["forced_cuts"],
                                                  "margin_sale_cost_sum_pct": a3.get("margin_sale_cost_sum_pct"),
                                                  "vs_lev2_ann_excess_pct": compare(a3["net"], lev2, idx)["ann_excess_pct"]})
        rows.append(row)

    def _lv(code_panel: sl2.DailyPanel, code: str) -> float | None:
        ff = ff_levels(code_panel, code)
        seg = [v for v in ff[sched[i0]["ei"]:sched[i1 + 1]["ei"] + 1] if v is not None]
        return daily_mdd_pct(seg)

    benches = {
        "0050": {"name": "含息 0050", **summarize(bench, labels, idx), "daily_mdd_pct": _lv(panel, BENCHMARK_ETF_CODE)},
        "00631L": {"name": "正 2（00631L，實際）", **summarize(lev2, labels, idx), "daily_mdd_pct": _lv(panel, LEV2)},
        "SYN_LEV2": {"name": "合成正 2（央行月資料利率）", **summarize(syn["rf_cbc"], labels, idx),
                     "daily_mdd_pct": _lv(panel_with_synthetic_lev2(panel, rf_cbc), LEV2),
                     "vs_lev2": compare(syn["rf_cbc"], lev2, idx)},
        "ALIGNED_0050": {"name": "0050 對齊版（0050 80% + 期貨 120%）", **summarize(base_al["rf_cbc"]["net"], labels, idx),
                         "daily_mdd_pct": base_al["rf_cbc"]["daily_mdd_pct"], "n_calls": base_al["rf_cbc"]["n_calls"],
                         "vs_lev2": compare(base_al["rf_cbc"]["net"], lev2, idx),
                         "vs_syn_lev2": compare(base_al["rf_cbc"]["net"], syn["rf_cbc"], idx),
                         "vs_0050": compare(base_al["rf_cbc"]["net"], bench, idx),
                         "by_rf": [{"rf": tag, "label": scen[tag].label,
                                    "ann_pct": summarize(base_al[tag]["net"], labels, idx).get("ann_pct"),
                                    "n_calls": base_al[tag]["n_calls"],
                                    "vs_lev2_ann_excess_pct": compare(base_al[tag]["net"], lev2, idx)["ann_excess_pct"],
                                    "vs_syn_lev2_ann_excess_pct": compare(base_al[tag]["net"], syn[tag], idx)["ann_excess_pct"]}
                                   for tag in scen]},
    }
    tracking = {tag: tracking_report(panel, r) for tag, r in scen.items()}
    pre = holdout_registration_state(trial_ledger if record else None, prereg_dir=prereg_dir)
    gate = data_gate(store, deep=False)
    res: dict[str, Any] = {
        "ready": True, "round": ROUND_ID, "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "data_fingerprint": sl._fingerprint(store), "ledger": led,
        "window": {"first": labels[i0], "last": labels[i1], "n_months": len(idx),
                   "lev2_months": sum(1 for i in idx if lev2[i] is not None), "bench_stale_months": [m for m in core["bench_stale"] if labels[i0] <= m <= labels[i1]]},
        "spec": {"overlay": overlay_spec(), "mix_sleeve_w": MIX_SLEEVE_W, "margin_sensitivity": [list(x) for x in MARGIN_SENSITIVITY],
                 "taifex_margin_fact": TAIFEX_MARGIN_FACT, "rf_source": RF_SOURCE, "rf_last_month": rf_cbc.months[-1],
                 "rf_range_in_window": [min(rf_cbc.annual_pct(f"{m}-15") for m in labels[i0:i1 + 1]),
                                        max(rf_cbc.annual_pct(f"{m}-15") for m in labels[i0:i1 + 1])],
                 "synthetic": {"leverage": SYN_LEVERAGE, "fee_pct": SYN_FEE_PCT}},
        "rows": rows, "benchmarks": benches, "tracking": tracking,
        "reproduction_check": _r21_check(core, lev2, idx, old_report_json),
        "holdout": {"registration": pre, "plan": HOLDOUT_PLAN, "criteria": HOLDOUT_CRITERIA, "gate_spec": GATE_SPEC,
                    "gate_now": gate, "eta": backfill_eta(store, today=today)},
        "limitations": LIMITATIONS,
        "disclaimer": DISCLAIMER,
    }
    res["conclusions"] = build_conclusions(res)
    return res


LIMITATIONS: list[str] = [
    ("期貨多單的報酬用「含息 0050 − 無風險利率」近似，沒有用真實的台指期價格。台指期追蹤加權指數、不是 0050；實際的逆價差與正價差"
     "也不等於理論值。合成正 2 對實際正 2 的年化差距就是這個近似誤差的量級，方向是「近似值比實際低」時，主要構造也同樣被低估。"),
    "保證金比例用固定的 10% 與 7.67%：實際是期交所公告的固定金額，會隨行情調整；歷史上每一次調整沒有建模，只做 7.7% 與 13.5% 兩個敏感度。",
    ("追繳時假設隔一個交易日收盤可以把選股等比例賣掉，沒有逐檔檢查當天是不是跌停賣不掉。大跌時期這個假設偏樂觀；"
     "實際上期貨商可能在盤中就先砍期貨部位。"),
    "保證金現金不計利息、每月全部轉倉、再平衡時選股調整金額不和選股部位自己的換股互相抵銷：這三項都偏保守。",
    "期貨單邊成本 0.02% 是概估（期交稅十萬分之二加手續費與一檔滑價），沒有逐年核對當時的手續費與最小跳動點。",
    ("槓桿對齊只是把曝險調成和正 2 相當再比，不是新的顯著性證據：選股部位對含息 0050 的超額在第 2.1 輪的 6 項標準下 0 組通過，"
     "加上期貨不會改變這件事。這一輪的數字不做通過與否的判定。"),
    "合成正 2 的內扣費用只算經理費與保管費 1.04%，沒有算基金自己的交易成本；利率用存款牌告利率代替期貨隱含的融資利率。",
    "選股部位沿用第 2.1 輪的全部限制（只有收盤價、漲跌停是收盤鎖住的近似、買不到留現金、沒有估策略容量、月營收沒有公告日期欄位）。",
    ("本機日行情沒有任何週六補行交易日的資料（這一輪檢查保留期資料時發現）。缺的那一天報酬會併進下一個交易日，策略與基準同樣受影響，"
     "月報酬不變；但漲跌停判斷、停損觸發日與保證金追繳日會因此差一天或多擋。2014 年以後有哪些週六實際有交易，這一輪沒有逐日核對。"),
]


# ── 八、保留期：事前登記 ─────────────────────────────────────────────────────

def ledger_items_holdout() -> list[tuple[str, dict[str, Any]]]:
    items: list[tuple[str, dict[str, Any]]] = [
        ("ALIGNED_0050@holdout:la", {"round": HOLDOUT_ROUND_ID, "base": BENCHMARK_ETF_CODE, "construct": "overlay",
                                     "window": f"{HOLDOUT_PRICE_START}~{HOLDOUT_END}", **overlay_spec()})]
    for s in FX_ORDER:
        plan = HOLDOUT_PLAN[s]
        if plan["status"] == "untestable":
            continue
        common = {"round": HOLDOUT_ROUND_ID, "base": s, "window": f"{plan['start']}~{HOLDOUT_END}", "status": plan["status"]}
        items.append((la_id(s, "holdout"), {**common, "construct": "sleeve"}))
        items.append((la_id(s, "holdout:la"), {**common, "construct": "self" if s == FX_TIMING else "overlay", **overlay_spec()}))
        items.append((la_id(s, "holdout:mix50"), {**common, "construct": "mix", "sleeve_w": MIX_SLEEVE_W}))
    return items


def holdout_prereg_document() -> dict[str, Any]:
    body = {
        "round": HOLDOUT_ROUND_ID,
        "criteria": HOLDOUT_CRITERIA,
        "plan": HOLDOUT_PLAN,
        "strategies": {s: {"rule": META_FX[s]["desc"], "top_n": META_FX[s]["top_n"], "stop_pct": META_FX[s]["stop_pct"]}
                       for s in FX_ORDER},
        "exec_rule": list(s21.EXEC_RULE),
        "liq_min_k": sl.LIQ_MIN_VALUE_K,
        "overlay": overlay_spec(),
        "mix_sleeve_w": MIX_SLEEVE_W,
        "synthetic_lev2": {"leverage": SYN_LEVERAGE, "fee_pct": SYN_FEE_PCT,
                           "formula": "每日報酬 = 2 x 含息 0050 日報酬 − 1 x 當日無風險利率 − 當日內扣費用（日曆天數 ÷ 365）"},
        "costs": {"stock_buy_pct": sl2.BUY_COST_PCT, "stock_sell_pct": sl2.SELL_COST_PCT,
                  "etf_one_way_pct": sl2.ETF_ONE_WAY_COST_PCT, "fut_one_way_pct": FUT_ONE_WAY_COST_PCT},
        "rf": {"source": RF_SOURCE, "file": RF_FILE.name},
        "post_window": [POST_START, POST_END],
        "gate": GATE_SPEC,
        "trials": {sid: p for sid, p in ledger_items_holdout()},
        "code_files": code_hashes(),
        "known_before_registration": list(KNOWN_BEFORE_HOLDOUT_REGISTRATION),
    }
    return {**body, "prereg_hash": hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()}


def _prereg_sid(round_id: str = HOLDOUT_ROUND_ID) -> str:
    return f"PREREG_{round_id}"


def _read_verified_ledger(trial_ledger: Path | str) -> tuple[list[dict[str, Any]], list[str]]:
    """讀取試驗帳本並完整驗證 JSON 與雜湊鏈，不忽略任何解析錯誤或斷鏈。"""
    p = Path(trial_ledger)
    if not p.exists():
        return [], []
    entries, problems = _read_entries(p)
    return entries, problems + _verify_chain(entries)


def holdout_prereg_entries(trial_ledger: Path | str, *, all_rounds: bool = False) -> list[dict[str, Any]]:
    """試驗帳本裡的保留期登記紀錄。all_rounds=True 時連其他輪次 ID（PREREG_r3_holdout 開頭）一起列。"""
    entries, problems = _read_verified_ledger(trial_ledger)
    if problems:
        return []
    out = []
    for e in entries:
        if e.get("kind") != sl2.PREREG_KIND:
            continue
        sid = str(e.get("strategy_id") or "")
        if sid == _prereg_sid() or (all_rounds and sid.startswith("PREREG_r3_holdout")):
            out.append(e)
    return out


def holdout_registration_state(trial_ledger: Path | str | None, *, prereg_dir: Path | None = None) -> dict[str, Any]:
    doc = holdout_prereg_document()
    out: dict[str, Any] = {"round": HOLDOUT_ROUND_ID, "current_hash": doc["prereg_hash"], "registered": False,
                           "matches_current_code": False, "chain_ok": None, "ledger_errors": [],
                           "code_files": doc["code_files"]}
    if trial_ledger is None:
        out["note"] = "這次執行沒有查試驗帳本。"
        return out
    entries, ledger_errors = _read_verified_ledger(trial_ledger)
    chain_ok = not ledger_errors
    out["chain_ok"] = chain_ok
    out["ledger_errors"] = ledger_errors[:20]
    if not chain_ok:
        out["runs"] = len([e for e in entries if e.get("kind") == HOLDOUT_RUN_KIND and e.get("strategy_id") == f"HOLDOUT_RUN_{HOLDOUT_ROUND_ID}"])
        out["error"] = f"試驗帳本雜湊鏈損毀或存在壞行（{len(ledger_errors)} 處），拒絕採信任何登記紀錄。"
        return out
    ents = [e for e in entries if e.get("kind") == sl2.PREREG_KIND and str(e.get("strategy_id") or "") == _prereg_sid()]
    all_ents = [e for e in entries if e.get("kind") == sl2.PREREG_KIND and str(e.get("strategy_id") or "").startswith("PREREG_r3_holdout")]
    want = params_hash({"prereg_hash": doc["prereg_hash"]})
    out.update({"registered": bool(ents), "matches_current_code": any(e.get("param_hash") == want for e in ents),
                "registered_at": [e.get("ts") for e in ents],
                "all_rounds": [{"id": e.get("strategy_id"), "ts": e.get("ts")} for e in all_ents],
                "runs": len([e for e in entries if e.get("kind") == HOLDOUT_RUN_KIND and e.get("strategy_id") == f"HOLDOUT_RUN_{HOLDOUT_ROUND_ID}"])})
    f = (prereg_dir or REPORT_DIR) / f"strategy_lab_{HOLDOUT_ROUND_ID}_prereg_{doc['prereg_hash'][:12]}.json"
    if f.exists():
        out["prereg_file"] = str(f)
    return out


def register_holdout(*, trial_ledger: Path | str, data_fingerprint: str = "", data_state: dict[str, Any] | None = None,
                     prereg_dir: Path | None = None, now: dt.datetime | None = None) -> dict[str, Any]:
    """保留期事前登記：只寫一次。

    同一個輪次 ID 已經有登記：內容相同就原樣回報（不重複記）；內容不同就拒絕（registered=False），
    程式或規格要改必須換新的輪次 ID，舊的登記留在帳本裡。既有帳本雜湊鏈損毀時亦拒絕寫入。
    """
    doc = holdout_prereg_document()
    _entries, ledger_errors = _read_verified_ledger(trial_ledger)
    if ledger_errors:
        return {"registered": False, "prereg_hash": doc["prereg_hash"], "chain_ok": False,
                "ledger_errors": ledger_errors[:20],
                "error": f"試驗帳本雜湊鏈損毀或存在壞行（{len(ledger_errors)} 處），拒絕寫入保留期事前登記。"}
    want = params_hash({"prereg_hash": doc["prereg_hash"]})
    ents = holdout_prereg_entries(trial_ledger)
    if ents and not any(e.get("param_hash") == want for e in ents):
        return {"registered": False, "prereg_hash": doc["prereg_hash"], "existing_registrations": [e.get("ts") for e in ents],
                "error": (f"輪次 {HOLDOUT_ROUND_ID} 已經登記過，而且內容和現在的程式或規格不同。登記只寫一次："
                          "要改就換新的輪次 ID 重新登記（舊的登記會留在試驗帳本）。")}
    kw = {"data_fingerprint": data_fingerprint, "path": trial_ledger, "now": now}
    added = record_trials_once(ledger_items_holdout(), kind=sl.LEDGER_KIND, **kw)
    crit = record_trials_once([(_prereg_sid(), {"prereg_hash": doc["prereg_hash"]})], kind=sl2.PREREG_KIND, **kw)
    out: dict[str, Any] = {"registered": True, "already": crit["added"] == 0, "prereg_hash": doc["prereg_hash"],
                           "trials_added": added["added"], "criteria_added": crit["added"], "code_files": doc["code_files"],
                           "summary": summarize_trials(kind=sl.LEDGER_KIND, path=trial_ledger)}
    if prereg_dir is not None:
        prereg_dir.mkdir(parents=True, exist_ok=True)
        f = prereg_dir / f"strategy_lab_{HOLDOUT_ROUND_ID}_prereg_{doc['prereg_hash'][:12]}.json"
        if not f.exists():
            f.write_text(json.dumps({**doc, "registered_at": (now or dt.datetime.now()).isoformat(timespec="seconds"),
                                     "data_fingerprint": data_fingerprint, "data_state_at_registration": data_state or {},
                                     "disclaimer": DISCLAIMER}, ensure_ascii=False, indent=1), encoding="utf-8")
        out["prereg_file"] = str(f)
    return out


def holdout_run_entries(trial_ledger: Path | str) -> list[dict[str, Any]]:
    entries, _problems = _read_verified_ledger(trial_ledger)
    return [e for e in entries if e.get("kind") == HOLDOUT_RUN_KIND and e.get("strategy_id") == f"HOLDOUT_RUN_{HOLDOUT_ROUND_ID}"]


# ── 九、保留期：資料閘門 ─────────────────────────────────────────────────────

def _months_between(a: str, b: str) -> list[str]:
    y, m = int(a[:4]), int(a[5:7])
    out = []
    while f"{y:04d}-{m:02d}" <= b:
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def data_state(store: Store) -> dict[str, Any]:
    q = store.db.execute("SELECT MIN(date), MAX(date) FROM market_quotes WHERE close > 0").fetchone()
    r = store.db.execute("SELECT MIN(date), MAX(date) FROM revenue").fetchone()
    return {"market_quotes_first": q[0], "market_quotes_last": q[1], "revenue_first": r[0], "revenue_last": r[1]}


def data_gate(store: Store, *, spec: dict[str, Any] | None = None, deep: bool = True,
              jumps: list[dict[str, Any]] | None = None, calendar_days: list[str] | tuple[str, ...] | None = None) -> dict[str, Any]:
    """保留期資料閘門：只檢查資料覆蓋度（日期、檔數、除權息與月營收筆數），不讀也不算任何策略報酬。

    deep=False 只做便宜的查詢；deep=True 另外檢查「還原係數缺漏的單日跳價」筆數（需要 jumps，由呼叫端載入面板後傳進來）。
    同時比對資料庫內獨立交易日曆（calendar／taiex／otc 日期）與有效還原係數區間（ADJ_FACTOR_MIN～ADJ_FACTOR_MAX）。
    回傳 ok 與逐項結果；沒過的項目在 need 寫明還缺什麼。
    """
    g = spec or GATE_SPEC
    db = store.db
    checks: list[dict[str, Any]] = []

    def _add(cid: str, ok: bool, detail: str, need: str = "") -> None:
        checks.append({"id": cid, "ok": bool(ok), "detail": detail, "need": "" if ok else need})

    first = db.execute("SELECT MIN(date) FROM market_quotes WHERE close > 0").fetchone()[0]
    ok_first = bool(first) and first <= g["quotes_from_max"]
    _add("g1_quotes_first_day", ok_first, f"market_quotes 最早 {first}",
         f"日行情要回補到 {g['quotes_from_max']} 以前（上市最早可到 2004-02-11）")
    w0, w1 = f"{g['window_first_month']}-01", f"{g['window_last_month']}-31"
    days = [r[0] for r in db.execute(
        "SELECT DISTINCT date FROM market_quotes WHERE market = 'sii' AND close > 0 AND date >= ? AND date <= ? ORDER BY date",
        (w0, w1))]
    day_set = set(days)
    ref_days: set[str] = {str(d) for d in (calendar_days or ()) if w0 <= str(d) <= w1}
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for cal_tbl in ("trading_calendar", "calendar"):
        if cal_tbl in tables:
            ref_days.update(str(r[0]) for r in db.execute(f"SELECT DISTINCT date FROM {cal_tbl} WHERE date >= ? AND date <= ?", (w0, w1)))
    if "taiex" in tables:
        ref_days.update(str(r[0]) for r in db.execute("SELECT DISTINCT date FROM taiex WHERE close > 0 AND date >= ? AND date <= ?", (w0, w1)))
    ref_days.update(str(r[0]) for r in db.execute(
        "SELECT DISTINCT date FROM market_quotes WHERE market = 'otc' AND close > 0 AND date >= ? AND date <= ?", (w0, w1)))
    missing_ref_days = sorted(ref_days - day_set)
    by_year: dict[int, int] = {}
    for d in days:
        by_year[int(d[:4])] = by_year.get(int(d[:4]), 0) + 1
    y0, y1 = g["full_years"]
    short = [f"{y} 年 {by_year.get(y, 0)} 天" for y in range(y0, y1 + 1) if by_year.get(y, 0) < g["min_trading_days_per_year"]]
    _add("g2_trading_days_per_year", not short, f"{y0}～{y1} 各年交易日數：" + ("都達標" if not short else "、".join(short)),
         f"每年至少 {g['min_trading_days_per_year']} 個交易日；不足的年份：{'、'.join(short)}")
    gaps = [(a, b) for a, b in itertools.pairwise(days)
            if (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days > g["max_gap_calendar_days"]]
    _add("g3_no_long_gap", ok_first and not gaps, f"相鄰交易日相隔超過 {g['max_gap_calendar_days']} 天的缺口 {len(gaps)} 個",
         "日行情中間有缺口：" + "、".join(f"{a}→{b}" for a, b in gaps[:5]) if gaps else "先補齊日行情")
    _add("g3b_calendar_days_complete", not missing_ref_days,
         f"比對獨立參考交易日（{len(ref_days)} 天），上市行情缺漏 {len(missing_ref_days)} 天",
         "獨立參考交易日於上市行情缺漏：" + "、".join(missing_ref_days[:10]) + ("…" if len(missing_ref_days) > 10 else ""))
    per_m: dict[tuple[str, str], int] = {}
    for ym, mkt, n in db.execute(
            "SELECT substr(date, 1, 7), market, COUNT(DISTINCT code) FROM market_quotes WHERE close > 0 AND date >= ? AND date <= ? "
            "AND length(code) = 4 GROUP BY 1, 2", (w0, w1)):
        per_m[(ym, mkt)] = n
    months = _months_between(g["window_first_month"], g["window_last_month"])
    bad_sii = [m for m in months if per_m.get((m, "sii"), 0) < g["min_sii_codes_per_month"]]
    _add("g4_sii_codes_per_month", not bad_sii, f"上市每月有行情的檔數不足 {g['min_sii_codes_per_month']} 的月份 {len(bad_sii)} 個",
         f"上市日行情缺 {len(bad_sii)} 個月（{bad_sii[0]}～{bad_sii[-1]}）" if bad_sii else "")
    otc_months = [m for m in months if m >= g["otc_first_month"]]
    bad_otc = [m for m in otc_months if per_m.get((m, "otc"), 0) < g["min_otc_codes_per_month"]]
    _add("g5_otc_codes_per_month", not bad_otc, f"上櫃每月有行情的檔數不足 {g['min_otc_codes_per_month']} 的月份 {len(bad_otc)} 個",
         f"上櫃日行情缺 {len(bad_otc)} 個月（{bad_otc[0]}～{bad_otc[-1]}）" if bad_otc else "")
    b_days = {r[0] for r in db.execute(
        "SELECT date FROM market_quotes WHERE code = ? AND close > 0 AND date >= ? AND date <= ?", (BENCHMARK_ETF_CODE, w0, w1))}
    denom_days = day_set | ref_days
    cov = (len(b_days & denom_days) / len(denom_days)) if denom_days else 0.0
    _add("g6_bench_coverage", ok_first and cov >= g["bench_coverage_min"], f"0050 在視窗內交易日的覆蓋率 {cov:.3f}",
         f"0050 日行情覆蓋率要 >= {g['bench_coverage_min']}")
    ex_by: dict[tuple[int, str], int] = {}
    for y, src, n in db.execute(
            "SELECT substr(date, 1, 4), src, COUNT(*) FROM crash_adj "
            "WHERE kind = 'ex' AND date <= ? AND factor IS NOT NULL AND factor >= ? AND factor <= ? GROUP BY 1, 2",
            (w1, ADJ_FACTOR_MIN, ADJ_FACTOR_MAX)):
        mkt = "otc" if "tpex" in str(src).lower() else "sii"
        ex_by[(int(y), mkt)] = ex_by.get((int(y), mkt), 0) + n
    for cid, mkt, (a, b), lo, name in (("g7_sii_exright", "sii", g["sii_ex_years"], g["min_sii_ex_per_year"], "上市"),
                                       ("g8_otc_exright", "otc", g["otc_ex_years"], g["min_otc_ex_per_year"], "上櫃")):
        lack = [f"{y} 年 {ex_by.get((y, mkt), 0)} 筆" for y in range(a, b + 1) if ex_by.get((y, mkt), 0) < lo]
        _add(cid, not lack, f"{name}除權息係數 {a}～{b} 各年筆數：" + ("都達標" if not lack else "、".join(lack)),
             f"{name}除權息每年至少 {lo} 筆；不足：{'、'.join(lack)}")
    b_ex = {int(r[0]) for r in db.execute(
        "SELECT substr(date, 1, 4) FROM crash_adj WHERE code = ? AND kind = 'ex' "
        "AND factor IS NOT NULL AND factor >= ? AND factor <= ?",
        (BENCHMARK_ETF_CODE, ADJ_FACTOR_MIN, ADJ_FACTOR_MAX))}
    lack_b = [str(y) for y in range(g["bench_ex_years"][0], g["bench_ex_years"][1] + 1) if y not in b_ex]
    _add("g9_bench_exright", not lack_b, "0050 每年除息係數：" + ("齊全" if not lack_b else "缺 " + "、".join(lack_b)),
         "0050 缺除息係數的年份：" + "、".join(lack_b))
    rev_n: dict[str, tuple[int, int]] = {}
    for ym, n, n_yoy in db.execute("SELECT date, COUNT(*), SUM(CASE WHEN yoy IS NOT NULL THEN 1 ELSE 0 END) FROM revenue "
                                   "WHERE date >= ? AND date <= ? GROUP BY 1", (g["revenue_from_max"], g["revenue_to"])):
        rev_n[ym] = (n, n_yoy or 0)
    rev_months = _months_between(g["revenue_from_max"], g["revenue_to"])
    bad_rev = [m for m in rev_months if rev_n.get(m, (0, 0))[0] < g["min_revenue_codes_per_month"]]
    _add("g10_revenue_months", not bad_rev, f"月營收每月家數不足 {g['min_revenue_codes_per_month']} 的月份 {len(bad_rev)} 個",
         f"月營收缺 {len(bad_rev)} 個月（{bad_rev[0]}～{bad_rev[-1]}），要回補到 {g['revenue_from_max']}" if bad_rev else "")
    bad_yoy = [m for m in rev_months if m in rev_n and rev_n[m][0] > 0 and rev_n[m][1] / rev_n[m][0] < g["revenue_yoy_share_min"]]
    _add("g11_revenue_yoy", not bad_rev and not bad_yoy, f"月營收年增率欄位覆蓋不足的月份 {len(bad_yoy)} 個",
         ("月營收年增率缺值太多的月份：" + "、".join(bad_yoy[:6])) if bad_yoy else "先補齊月營收")
    n_del = db.execute("SELECT COUNT(*) FROM (SELECT code, MAX(date) AS m FROM market_quotes WHERE close > 0 AND length(code) = 4 "
                       "GROUP BY code HAVING m < '2014-01-01')").fetchone()[0]
    _add("g12_delisted_included", n_del >= g["min_delisted_codes"], f"最後一筆行情早於 2014-01-01 的代號 {n_del} 個",
         f"已下市股至少要有 {g['min_delisted_codes']} 個代號（確認回補的資料含下市股）")
    if deep:
        if jumps is None:
            _add("g13_neutralized_jumps", False, "沒有載入面板，未檢查", "需要載入每日面板後檢查還原係數缺漏的筆數")
            _add("g14_no_missing_trading_day", False, "沒有載入面板，未檢查", "需要載入每日面板後檢查有沒有缺交易日")
        else:
            jy: dict[str, int] = {}
            for e in jumps:
                jy[e["day"][:4]] = jy.get(e["day"][:4], 0) + 1
            over = [f"{y} 年 {n} 筆" for y, n in sorted(jy.items()) if n > g["max_neutralized_jumps_per_year"]]
            _add("g13_neutralized_jumps", not over, f"還原係數缺漏的單日跳價共 {len(jumps)} 筆（各年：{dict(sorted(jy.items()))}）",
                 f"每年不得超過 {g['max_neutralized_jumps_per_year']} 筆；超過的年份：{'、'.join(over)}（要先補除權息或減資係數）")
            same: dict[str, int] = {}
            for e in jumps:
                if e.get("span", 1) == 1:
                    same[e["day"]] = same.get(e["day"], 0) + 1
            cap = g.get("max_same_day_jumps", JUMP_CLUSTER_MIN - 1)
            clustered = [f"{d}（{n} 檔）" for d, n in sorted(same.items()) if n > cap]
            _add("g14_no_missing_trading_day", not clustered,
                 f"同一天與前一筆相鄰的跳價最多 {max(same.values(), default=0)} 檔",
                 (f"同一天不得超過 {cap} 檔；超過的日子：{'、'.join(clustered[:12])}"
                  f"{'…' if len(clustered) > 12 else ''}（前一個交易日的行情沒有回補，常見的是週六補行交易日，要先補進來）"))
    failed = [c for c in checks if not c["ok"]]
    return {"ok": not failed, "deep": deep, "checks": checks, "missing": [f"{c['id']}：{c['need']}" for c in failed],
            "state": data_state(store)}


def backfill_eta(store: Store, *, today: dt.date | None = None) -> dict[str, Any]:
    """依每晚回補排程的上限估保留期日行情何時補齊（只看 market_quotes 最早日期與排程設定，是估計不是保證）。"""
    today = today or dt.date.today()
    first = store.db.execute("SELECT MIN(date) FROM market_quotes WHERE close > 0").fetchone()[0]
    target = dt.date(2004, 2, 11)
    cap = 250
    try:
        m = re.search(r"--max-days',\s*'(\d+)'", (HERE / "run_history_backfill.ps1").read_text(encoding="utf-8-sig"))
        cap = int(m.group(1)) if m else cap
    except OSError:
        pass
    out: dict[str, Any] = {"market_quotes_first": first, "target_first": target.isoformat(), "nightly_weekday_cap": cap}
    if not first:
        return {**out, "note": "沒有行情資料，無法估計。"}
    d = dt.date.fromisoformat(first)
    if d <= target:
        return {**out, "weekdays_remaining": 0, "nights_needed": 0, "eta": today.isoformat(), "note": "日行情已經回補到目標日期。"}
    wd = sum(1 for k in range((d - target).days) if (target + dt.timedelta(days=k)).weekday() < 5)
    nights = math.ceil(wd / cap)
    last_obs = None
    try:
        last_obs = store.db.execute(
            "SELECT substr(fetched_at, 1, 10), COUNT(*) FROM fetch_log WHERE kind = 'mquotes' AND market = 'sii' AND date < '2013-10-01' "
            "GROUP BY 1 ORDER BY 1 DESC LIMIT 1").fetchone()
    except Exception:  # noqa: BLE001  fetch_log 不存在（離線測試）就不列
        last_obs = None
    eta = today + dt.timedelta(days=nights)
    n_sat = store.db.execute("SELECT COUNT(DISTINCT date) FROM market_quotes WHERE strftime('%w', date) = '6'").fetchone()[0]
    sat_note = "" if n_sat else (
        "另外，本機日行情沒有任何週六的資料：回補與每日更新都跳過週六，週六補行交易日沒有進來，資料閘門的交易日完整性檢查會擋下來。"
        "要先讓回補涵蓋週六補行交易日，實際補齊日以那項修正完成、補完為準，上面的日期只是平日行情的部分。")
    return {**out, "weekdays_remaining": wd, "nights_needed": nights, "eta": eta.isoformat(), "saturday_dates_in_db": n_sat,
            "last_observed": {"date": last_obs[0], "days_fetched": last_obs[1]} if last_obs else None,
            "note": (f"排程每晚 22:30 往前補 {cap} 個平日（含假日）；還差 {wd} 個平日，約 {nights} 個晚上。"
                     f"從今晚（{today.isoformat()}）起算、每晚都成功的話，最快 {eta.isoformat()} 早上補齊；抓取失敗會自動續跑但日期順延。"
                     "月營收另外要回補到 2006-12（排程目標 2005-01），上櫃 2007-04-23 以前官方沒有日行情。" + sat_note)}


# ── 十、保留期：執行器 ───────────────────────────────────────────────────────

def _verdict(plan: dict[str, Any], st: dict[str, Any]) -> dict[str, Any]:
    if plan["status"] == "untestable":
        return {"tier": "na", "label": "無法檢驗", "checks": {}, "holdout_pass": False}
    n = st["n_months"]
    checks = {
        "h1_excess_positive": bool(st["vs_0050"]["ann_excess_pct"] is not None and st["vs_0050"]["ann_excess_pct"] > 0),
        "h2_newey_west_holm": bool(st.get("holm_p") is not None and st["holm_p"] <= HOLDOUT_ALPHA),
        "h3_aligned_beats_synthetic_lev2": bool(
            st["aligned_vs_syn"]["ann_excess_pct"] is not None and st["aligned_vs_syn"]["ann_excess_pct"] > 0
            and not st["aligned_bust"]
            and (st["aligned"]["is_self"] or (st["aligned_vs_base"]["ann_excess_pct"] is not None
                                              and st["aligned_vs_base"]["ann_excess_pct"] > 0))),
        "h4_eligible": bool(n >= MIN_HOLDOUT_MONTHS and plan["status"] == "full"),
    }
    if n < MIN_HOLDOUT_MONTHS:
        return {"tier": "na", "label": f"月數不足（{n} 個月）", "checks": checks, "holdout_pass": False}
    hp = all(checks.values())
    post_pos = bool(st.get("post_ann_excess_pct") is not None and st["post_ann_excess_pct"] > 0)
    if hp and post_pos:
        tier, label = "A", "兩段都支持"
    elif not checks["h1_excess_positive"]:
        tier, label = "C", "未獲支持"
    else:
        tier, label = "B", ("降階版，不列通過" if plan["status"] != "full" else
                            ("保留期通過、2014 年以後不支持" if hp else "方向一致但證據不足"))
    return {"tier": tier, "label": label, "checks": checks, "holdout_pass": hp, "post_excess_positive": post_pos}


def evaluate_holdout(core_h: dict[str, Any], core_post: dict[str, Any] | None, rf: RiskFree, plan: dict[str, dict[str, Any]],
                     *, end_label: str) -> dict[str, Any]:
    """由保留期（與 2014 年以後）的核心結果算每個策略的統計與判定。純計算，不碰資料庫。"""
    labels, bench, lev2 = core_h["labels"], core_h["bench"], core_h["lev2"]
    i1 = core_h["i1"]
    rows: list[dict[str, Any]] = []
    pvals: dict[str, float] = {}
    base_al = (aligned_bench(core_h, rf, i0=min(core_h["start_i"].values()), i1=i1) if core_h["start_i"]
               else {"net": [None] * len(labels)})
    for s in FX_ORDER:
        p = plan[s]
        row: dict[str, Any] = {"id": s, "name": META_FX[s]["name"], "status": p["status"], "start": p.get("start"), "note": p.get("note")}
        if p["status"] == "untestable" or s not in core_h["start_i"]:
            row["verdict"] = _verdict({**p, "status": "untestable"}, {})
            rows.append(row)
            continue
        idx = list(range(core_h["start_i"][s], i1 + 1))
        sleeve = core_h["sleeves"][s]["net"]
        cons = constructs_for(core_h, s, rf, lev2_for_mix=lev2)
        al = cons["aligned"]
        vs0 = compare(sleeve, bench, idx)
        st: dict[str, Any] = {
            "n_months": vs0["n"], "sleeve": summarize(sleeve, labels, idx), "vs_0050": vs0,
            "aligned": {**summarize(al["net"], labels, idx), "n_calls": al["n_calls"], "daily_mdd_pct": al["daily_mdd_pct"],
                        "forced_cuts": al["forced_cuts"], "is_self": al["is_self"]},
            "aligned_vs_syn": compare(al["net"], lev2, idx), "aligned_bust": al["bust_at"] is not None,
            "aligned_vs_base": compare(al["net"], base_al["net"], idx),
            "base_vs_syn": compare(base_al["net"], lev2, idx),
            "mix": {**summarize(cons["mix"], labels, idx), "vs_syn": compare(cons["mix"], lev2, idx)},
            "sub_before": compare(sleeve, bench, [i for i in idx if labels[i] < SUBPERIOD_BEFORE]),
            "rf_sensitivity": [],
        }
        if not al["is_self"]:
            for v in RF_FIXED_SCENARIOS:
                r2 = RiskFree.constant(v)
                syn2 = sl2.bench_series(panel_with_synthetic_lev2(core_h["panel"], r2), core_h["sched"], LEV2, fallback=True)[0]
                a2 = constructs_for(core_h, s, r2, lev2_for_mix=syn2)["aligned"]
                st["rf_sensitivity"].append({"rf_pct": v, "ann_pct": summarize(a2["net"], labels, idx).get("ann_pct"),
                                             "vs_syn_ann_excess_pct": compare(a2["net"], syn2, idx)["ann_excess_pct"]})
        if vs0["nw"].get("p_one_sided") is not None and vs0["n"] >= MIN_HOLDOUT_MONTHS:
            pvals[s] = vs0["nw"]["p_one_sided"]
        if core_post is not None and s in core_post["start_i"]:
            pidx = list(range(core_post["start_i"][s], core_post["i1"] + 1))
            pc = compare(core_post["sleeves"][s]["net"], core_post["bench"], pidx)
            st["post_ann_excess_pct"] = pc["ann_excess_pct"]
            ex = ([float(sleeve[i]) - float(bench[i]) for i in idx if sleeve[i] is not None and bench[i] is not None]  # type: ignore[arg-type]
                  + [float(core_post["sleeves"][s]["net"][i]) - float(core_post["bench"][i]) for i in pidx  # type: ignore[arg-type]
                     if core_post["sleeves"][s]["net"][i] is not None and core_post["bench"][i] is not None])
            st["combined_nw"] = newey_west_t(ex)
        row.update(st)
        rows.append(row)
    adj = holm_adjust(pvals, m_total=HOLM_M)
    for row in rows:
        if "vs_0050" not in row:
            continue
        row["holm_p"] = adj.get(row["id"])
        row["verdict"] = _verdict(plan[row["id"]], row)
    return {"rows": rows, "end_label": end_label, "holm_m": HOLM_M, "alpha": HOLDOUT_ALPHA,
            "tiers": {t: [r["id"] for r in rows if r["verdict"]["tier"] == t] for t in ("A", "B", "C", "na")}}


def run_holdout(store: Store | None = None, *, trial_ledger: Path | str | None = None, prereg_dir: Path | None = None,
                plan: dict[str, dict[str, Any]] | None = None, gate_spec: dict[str, Any] | None = None,
                end_label: str | None = None, post_window: tuple[str, str] | None = None, log=print) -> dict[str, Any]:
    """保留期執行。順序：登記相符 → 資料閘門（便宜的查詢）→ 載入面板、檢查還原係數缺漏筆數 → 計算。

    任何一關沒過都不計算，回傳 ready=False 與 stage（registration／gate）。
    plan、gate_spec、end_label、post_window 只給離線測試覆寫；有任何一項被覆寫，結果標 official=False、不記執行紀錄。
    """
    store = store or Store(readonly=True)
    official = plan is None and gate_spec is None and end_label is None and post_window is None
    is_prod_db = (str(store.path) != ":memory:") and (Path(store.path).resolve() == DEFAULT_DB.resolve())
    if (not official) and is_prod_db:
        return {"ready": False, "stage": "registration", "disclaimer": DISCLAIMER,
                "error": "正式資料庫禁止覆寫 plan／gate_spec／end_label／post_window 進行非正式保留期執行。"}
    plan = plan or HOLDOUT_PLAN
    end_label = end_label or HOLDOUT_END
    post_window = post_window or (POST_START, POST_END)
    trial_ledger = trial_ledger if trial_ledger is not None else default_ledger_path()
    state = holdout_registration_state(trial_ledger, prereg_dir=prereg_dir)
    if (not state.get("chain_ok")) or (not state["matches_current_code"]):
        return {"ready": False, "stage": "registration", "registration": state, "disclaimer": DISCLAIMER, "error": (
            state.get("error") or
            "保留期還沒有事前登記，或登記之後改過被鎖住的程式檔、利率資料檔或規格（雜湊不符）。"
            "還沒登記請先執行 --register-holdout；登記後改過的要換新的輪次 ID 重新登記。")}
    gate = data_gate(store, spec=gate_spec, deep=False)
    if not gate["ok"]:
        return {"ready": False, "stage": "gate", "gate": gate, "registration": state, "disclaimer": DISCLAIMER,
                "error": "保留期資料閘門沒過，不計算。還缺：\n- " + "\n- ".join(gate["missing"])}
    rf = RiskFree.load()
    base = sl._load_base(store, min_market_coverage=0)
    panel = sl2.DailyPanel.load(store, base["adj_by_code"])
    _p, jumps = neutralize_jumps(panel)
    gate = data_gate(store, spec=gate_spec, deep=True, jumps=jumps)
    if not gate["ok"]:
        return {"ready": False, "stage": "gate", "gate": gate, "registration": state, "disclaimer": DISCLAIMER,
                "error": "保留期資料閘門沒過，不計算。還缺：\n- " + "\n- ".join(gate["missing"])}
    prior_runs = len(holdout_run_entries(trial_ledger))
    starts = {s: plan[s].get("start") for s in FX_ORDER if plan[s]["status"] != "untestable"}
    core_h = build_core(store, starts=starts, end_label=end_label, holdout=True, rf=rf, base=base, panel=panel,
                        _holdout_authorized=True, log=log)
    if not core_h.get("ready"):
        return {"ready": False, "stage": "gate", "gate": gate, "registration": state, "error": core_h.get("error"),
                "disclaimer": DISCLAIMER}
    core_post = build_core(store, starts={s: post_window[0] for s in FX_ORDER}, end_label=post_window[1], holdout=False,
                           rf=rf, base=base, panel=panel, log=log)
    ev = evaluate_holdout(core_h, core_post if core_post.get("ready") else None, rf, plan, end_label=end_label)
    res: dict[str, Any] = {
        "ready": True, "official": official, "round": HOLDOUT_ROUND_ID, "run_no": prior_runs + 1,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"), "data_fingerprint": sl._fingerprint(store),
        "registration": state, "gate": gate, "criteria": HOLDOUT_CRITERIA, "plan": plan, **ev,
        "jumps": core_h["jumps"], "otc_excluded_rows": core_h["otc_excluded"],
        "post_window": list(post_window), "disclaimer": DISCLAIMER,
    }
    if official:
        body = json.dumps({"rows": ev["rows"]}, ensure_ascii=False, sort_keys=True, default=str)
        record_trials_once([(f"HOLDOUT_RUN_{HOLDOUT_ROUND_ID}", {"run_no": prior_runs + 1,
                                                                 "result_hash": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                                                                 "data_fingerprint": res["data_fingerprint"]})],
                           kind=HOLDOUT_RUN_KIND, data_fingerprint=res["data_fingerprint"], path=trial_ledger)
    return res


# ── 十一、報告 ───────────────────────────────────────────────────────────────

F = sl2._fmt


def _sg(v: Any, suffix: str = "%") -> str:
    """帶正負號的數字（用在差距）。"""
    return "—" if v is None else f"{v:+.2f}{suffix}"


def _short(name: str) -> str:
    return name.replace("（成交可行性口徑）", "").replace("（0050 還原收盤對自身 200 日線，成交可行性口徑）", "")


def build_conclusions(res: dict[str, Any]) -> list[str]:
    rows, b = res["rows"], res["benchmarks"]
    stock = [r for r in rows if not r["aligned_is_self"]]
    beat = [r for r in stock if (r["aligned"]["vs_lev2"]["ann_excess_pct"] or -1e9) > 0]
    best = max(stock, key=lambda r: r["aligned"]["vs_lev2"]["ann_excess_pct"] or -1e9)
    worst = min(stock, key=lambda r: r["aligned"]["vs_lev2"]["ann_excess_pct"] or 1e9)
    beat_syn = [r for r in stock if (r["aligned"]["vs_syn_lev2"]["ann_excess_pct"] or -1e9) > 0]
    ab = b["ALIGNED_0050"]
    vb = [r["aligned"]["vs_aligned_0050"]["ann_excess_pct"] for r in stock]
    beat_base = [r for r in stock if (r["aligned"]["vs_aligned_0050"]["ann_excess_pct"] or -1e9) > 0]
    mix_beat = [r for r in rows if (r["mix"]["vs_lev2"]["ann_excess_pct"] or -1e9) > 0]
    tr = res["tracking"]["rf_cbc"]
    out = [
        (f"同期（{res['window']['first']}～{res['window']['last']}）含息 0050 年化 {F(b['0050']['ann_pct'], '%')}、"
         f"實際正 2 年化 {F(b['00631L']['ann_pct'], '%')}（{b['00631L']['n']} 個月）、合成正 2 年化 {F(b['SYN_LEV2']['ann_pct'], '%')}。"),
        (f"槓桿對齊後（選股 80% + 台指期多單名目 120%），6 組選股策略扣費年化高於同期實際正 2 的有 {len(beat)} 組"
         + (f"（{'、'.join(_short(r['name']) for r in beat)}）" if beat else "")
         + f"；差距最大 {_sg(best['aligned']['vs_lev2']['ann_excess_pct'])}（{_short(best['name'])}）、"
           f"最小 {_sg(worst['aligned']['vs_lev2']['ann_excess_pct'])}（{_short(worst['name'])}）。"
           f"高於合成正 2 的有 {len(beat_syn)} 組。"),
        (f"但是把選股部位換成 0050 本身的同一個構造（0050 對齊版）年化就有 {F(ab['ann_pct'], '%')}，對實際正 2 "
         f"{_sg(ab['vs_lev2']['ann_excess_pct'])}、對合成正 2 {_sg(ab['vs_syn_lev2']['ann_excess_pct'])}：對齊後高於正 2 主要來自構造本身，不是選股。"
         f"選股的貢獻要看「對 0050 對齊版」：6 組裡高於它的有 {len(beat_base)} 組，差距 {_sg(min(vb))} 到 {_sg(max(vb))}。"
         "這個差距不等於選股本身對 0050 的年化超額（組合每月再平衡，分散效果與波動拖累都會影響），"
         "有沒有統計意義仍以選股本身對含息 0050 的月超額檢定為準。"),
        (f"對照構造（選股 50% + 正 2 50%）扣費年化高於同期實際正 2 的有 {len(mix_beat)} 組"
         + (f"（{'、'.join(_short(r['name']) for r in mix_beat)}）" if mix_beat else "") + "。"),
        (f"追繳：主要構造在 {res['window']['n_months']} 個月裡，各策略被追繳 "
         f"{min(r['aligned']['n_calls'] for r in stock)} 到 {max(r['aligned']['n_calls'] for r in stock)} 次，"
         f"沒有任何一組淨值歸零" if not any(r["aligned"]["bust_at"] for r in stock) else "有策略淨值歸零") + "。",
    ]
    if tr.get("ready"):
        out.append(f"合成正 2 對實際正 2（{tr['first_day']}～{tr['last_day']}）：年化 {F(tr['ann_synthetic_pct'], '%')} 對 "
                   f"{F(tr['ann_actual_pct'], '%')}，差 {_sg(tr['ann_diff_pct'])}；日報酬相關係數 {tr['daily_corr']}，"
                   f"年化追蹤誤差 {F(tr['tracking_error_ann_pct'], '%')}。")
    out.append("這些是描述性比較：槓桿對齊沒有改變「選股部位對含息 0050 的超額在統計上不顯著」這件事（第 2.1 輪 6 項標準 0 組通過）。")
    return out


def plain_summary(res: dict[str, Any]) -> list[str]:
    """給非專業讀者的白話結論。"""
    rows, b = res["rows"], res["benchmarks"]
    stock = [r for r in rows if not r["aligned_is_self"]]
    beat = [r for r in stock if (r["aligned"]["vs_lev2"]["ann_excess_pct"] or -1e9) > 0]
    best = max(stock, key=lambda r: r["aligned"]["vs_lev2"]["ann_excess_pct"] or -1e9)
    tr = res["tracking"]["rf_cbc"]
    ho = res["holdout"]
    eta = ho["eta"]
    reg = ho["registration"]
    lines = [
        ("正 2 是「把 0050 的漲跌放大成兩倍」的 ETF。前幾輪選股策略贏不了它，很大一部分是因為它多扛了一倍的大盤風險。"
         "這一輪把選股策略也加到差不多兩倍的曝險（選股之外再買一份台指期多單），用同樣的風險水準再比一次。"),
        (f"結果：{res['window']['first']}～{res['window']['last']} 這段期間，實際正 2 的年化報酬是 {F(b['00631L']['ann_pct'], '%')}。"
         f"加了期貨之後，6 組選股策略裡有 {len(beat)} 組的年化報酬高過它"
         + (f"（{'、'.join(_short(r['name']) for r in beat)}）" if beat else "")
         + f"；差距最大的是{_short(best['name'])}：在正 2 有資料的 {best['aligned']['vs_lev2']['n']} 個月裡年化 "
           f"{F(best['aligned']['vs_lev2']['ann_pct'], '%')}，比同期正 2 {_sg(best['aligned']['vs_lev2']['ann_excess_pct'])}，"
           f"最大回撤 {F(best['aligned']['mdd_pct'], '%')}（正 2 是 {F(b['00631L']['mdd_pct'], '%')}）。"),
        (f"但這個結果大部分不是選股的功勞。把選股部位換成 0050 本身、其他完全一樣（0050 80% 加一份期貨），年化也有 "
         f"{F(b['ALIGNED_0050']['ann_pct'], '%')}，同樣高過正 2（{_sg(b['ALIGNED_0050']['vs_lev2']['ann_excess_pct'])}）。"
         "也就是說，自己用期貨把 0050 放大到兩倍，帳面上就比買正 2 好，原因是省掉基金每年約 1% 的內扣費用、調整頻率不同，"
         "再加上這裡的期貨報酬是用公式估的（見下一點，公式偏樂觀）。扣掉這一塊，選股真正多出來的是 "
         f"{_sg(min(r['aligned']['vs_aligned_0050']['ann_excess_pct'] for r in stock))} 到 "
         f"{_sg(max(r['aligned']['vs_aligned_0050']['ann_excess_pct'] for r in stock))}。"),
        ("所以這一輪沒有產生新的證據：選股本身有沒有真本事，要看它對 0050 多賺的部分，而那一塊在上一輪的檢驗裡沒有任何一組"
         "達到事先定好的標準。加槓桿只是把同一份不確定的優勢放大，風險也一起放大（最大回撤約五成，期間內被追繳保證金 "
         f"{min(r['aligned']['n_calls'] for r in stock)} 到 {max(r['aligned']['n_calls'] for r in stock)} 次）。"),
    ]
    if tr.get("ready"):
        lines.append(f"同一套公式拿來合成正 2，再和真的正 2 比，年化差了 {_sg(tr['ann_diff_pct'])}"
                     f"（合成 {F(tr['ann_synthetic_pct'], '%')}、實際 {F(tr['ann_actual_pct'], '%')}）。"
                     "期貨的報酬是用公式估的，不是真實的期貨價格；這個差距就是公式的誤差量級，"
                     "上面「選股加期貨」與「0050 加期貨」的數字也有同樣方向、同樣量級的高估。")
    lines.append(
        "接下來真正能增加證據的，是 2014 年以前的資料。那段資料這 7 組規則從來沒有用過。這一輪已經把檢驗方法、通過標準與程式全部凍結登記"
        + (f"（登記雜湊 {reg['current_hash'][:12]}）" if reg.get("matches_current_code") else "（登記狀態見下方）")
        + f"，等資料補齊就一次跑完，不能再改。資料目前回補到 {eta.get('market_quotes_first')}，"
        + (f"照每晚的進度最快 {eta.get('eta')} 補齊。" if eta.get("eta") else "補齊時間無法估計。")
        + "7 組裡面有 1 組在那段期間缺財報資料、無法檢驗，1 組只能跑少一個因子的版本、不列通過。")
    return lines


def format_markdown(res: dict[str, Any]) -> str:
    if not res.get("ready"):
        return f"# 策略實證第 3 輪\n\n無法執行：{res.get('error')}\n\n{DISCLAIMER}\n"
    rows, b, w, sp, ho = res["rows"], res["benchmarks"], res["window"], res["spec"], res["holdout"]
    ov = sp["overlay"]
    lines = ["# 策略實證第 3 輪：槓桿對齊、合成正 2 與 2014 年以前保留期的事前登記", "", "## 白話結論", ""]
    lines += [f"{i}. {t}" for i, t in enumerate(plain_summary(res), start=1)]
    lines += [
        "", "## 基本資訊", "",
        f"- 產生時間：{res['generated_at']}；資料指紋：{res['data_fingerprint']}",
        f"- 期間：{w['first']}～{w['last']} 共 {w['n_months']} 個月（實際正 2 有資料的 {w['lev2_months']} 個月）；與第 2.1 輪相同。",
        ("- 試驗帳本：" + (f"本輪 A＋B 的變體新記 {res['ledger']['trials_added']} 組、已存在 {res['ledger']['trials_existing']} 組；"
                           f"{res['ledger']['summary']['note']}" if res["ledger"].get("recorded")
                           else "這次執行沒有記帳本（--no-ledger），數字只供檢查。")),
        "", "## 結論", "",
    ]
    lines += [f"- {c}" for c in res["conclusions"]]
    lines += [
        "", "## A. 槓桿對齊（描述性比較，不是新的顯著性證據）", "",
        (f"主要構造：選股 {ov['sleeve_w'] * 100:g}% + 保證金現金 {(1 - ov['sleeve_w']) * 100:g}% + 台指期多單名目本金 "
         f"{ov['fut_notional'] * 100:g}%（總股票曝險約 {(ov['sleeve_w'] + ov['fut_notional']):g} 倍）；原始保證金 {ov['im_pct']:g}%、"
         f"維持保證金 {ov['mm_pct']:g}%；每月再平衡、逐日檢查保證金；無風險利率用央行月資料"
         f"（期間內 {sp['rf_range_in_window'][0]:g}% 到 {sp['rf_range_in_window'][1]:g}%）。"),
        "", "### 主表（扣費後；對正 2 的差距只用正 2 有資料的月份）", "",
        "| 策略 | 選股本身年化 | 對齊後年化 | 最大回撤（月） | 最大回撤（日） | 夏普 | 最差月 | 追繳次數 | 對實際正 2 | 對合成正 2 | 對 0050 對齊版 | 對含息 0050 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        a = r["aligned"]
        lines.append(
            f"| {_short(r['name'])}{'（不疊期貨，列原值）' if r['aligned_is_self'] else ''} | {F(r['sleeve'].get('ann_pct'), '%')} | "
            f"{F(a.get('ann_pct'), '%')} | {F(a.get('mdd_pct'), '%')} | {F(a.get('daily_mdd_pct'), '%')} | {F(a.get('sharpe'))} | "
            f"{F(a.get('worst_month_pct'), '%')}（{a.get('worst_month')}） | {'—' if r['aligned_is_self'] else a['n_calls']} | "
            f"{_sg(a['vs_lev2']['ann_excess_pct'])} | {_sg(a['vs_syn_lev2']['ann_excess_pct'])} | "
            f"{_sg(a['vs_aligned_0050']['ann_excess_pct'])} | {_sg(a['vs_0050']['ann_excess_pct'])} |")
    for key in ("ALIGNED_0050", "0050", "00631L", "SYN_LEV2"):
        x = b[key]
        lines.append(f"| 基準：{x['name']} | — | {F(x.get('ann_pct'), '%')} | {F(x.get('mdd_pct'), '%')} | {F(x.get('daily_mdd_pct'), '%')} | "
                     f"{F(x.get('sharpe'))} | {F(x.get('worst_month_pct'), '%')}（{x.get('worst_month')}） | {x.get('n_calls', '—')} | "
                     f"{_sg((x.get('vs_lev2') or {}).get('ann_excess_pct'))} | {_sg((x.get('vs_syn_lev2') or {}).get('ann_excess_pct'))} | — | "
                     f"{_sg((x.get('vs_0050') or {}).get('ann_excess_pct'))} |")
    lines += [
        "",
        (f"- 「對實際正 2」的欄位：兩邊都有資料的月份上，年化相減（實際正 2 同期年化 {F(b['00631L']['ann_pct'], '%')}）。"
         "「對合成正 2」用全部月份。夏普 = 月報酬平均 ÷ 標準差再年化，沒有扣無風險利率（與前幾輪相同）。"),
        "- 正 2 擇時持有的就是正 2，本身已是槓桿部位，不再疊期貨；它那一列的「對齊後」就是它自己。",
        ("- 「0050 對齊版」是把選股部位換成含息 0050 本身、其餘完全相同的構造。它對正 2 的差距來自構造（沒有內扣費用、每月而不是每天調回 2 倍、"
         "期貨報酬用公式估），和選股無關；選股的貢獻看「對 0050 對齊版」那一欄。"),
        "", "### 追繳紀錄（主要構造）", "",
    ]
    for r in rows:
        if r["aligned_is_self"]:
            continue
        a = r["aligned"]
        lines.append(f"- {_short(r['name'])}：追繳 {a['n_calls']} 次" + (f"（{'、'.join(a['call_days'])}）" if a["call_days"] else "")
                     + f"；賣選股補繳的成本合計 {F(a.get('margin_sale_cost_sum_pct'), '%')}、每月再平衡與轉倉成本合計 "
                       f"{F(a.get('rebalance_cost_sum_pct'), '%')}（都是佔當期期初淨值的百分比加總）；砍期貨 {a['forced_cuts']} 次。")
    lines += ["", "### 無風險利率敏感度（主要構造：年化 / 對實際正 2 / 對同一利率的合成正 2 / 追繳次數）", "",
              "| 策略 | " + " | ".join(x["label"] for x in next(r for r in rows if r["rf_sensitivity"])["rf_sensitivity"]) + " |",
              "|---|" + "---|" * 5]
    for r in rows:
        if r["rf_sensitivity"]:
            lines.append(f"| {_short(r['name'])} | " + " | ".join(
                f"{F(x.get('ann_pct'), '%')} / {_sg(x['vs_lev2_ann_excess_pct'])} / {_sg(x['vs_syn_lev2_ann_excess_pct'])} / {x['n_calls']}"
                for x in r["rf_sensitivity"]) + " |")
    lines += ["", "### 保證金比例敏感度（主要構造、央行月資料利率：年化 / 對實際正 2 / 追繳次數 / 砍期貨次數）", "",
              "| 策略 | 主口徑 10% / 7.67% | " + " | ".join(f"原始 {im:g}% / 維持 {mm:g}%" for im, mm in MARGIN_SENSITIVITY) + " |",
              "|---|---|" + "---|" * len(MARGIN_SENSITIVITY)]
    for r in rows:
        if r["margin_sensitivity"]:
            a = r["aligned"]
            lines.append(f"| {_short(r['name'])} | {F(a.get('ann_pct'), '%')} / {_sg(a['vs_lev2']['ann_excess_pct'])} / {a['n_calls']} / {a['forced_cuts']} | "
                         + " | ".join(f"{F(x.get('ann_pct'), '%')} / {_sg(x['vs_lev2_ann_excess_pct'])} / {x['n_calls']} / {x['forced_cuts']}"
                                      for x in r["margin_sensitivity"]) + " |")
    lines += ["", f"- {sp['taifex_margin_fact']}。", "",
              "### 對照構造：選股 50% + 正 2 50%（不用期貨；只有正 2 有資料的月份）", "",
              "| 策略 | 年化 | 最大回撤（月） | 夏普 | 最差月 | 對實際正 2 | 對含息 0050 |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        m = r["mix"]
        lines.append(f"| {_short(r['name'])} | {F(m.get('ann_pct'), '%')} | {F(m.get('mdd_pct'), '%')} | {F(m.get('sharpe'))} | "
                     f"{F(m.get('worst_month_pct'), '%')}（{m.get('worst_month')}） | {_sg(m['vs_lev2']['ann_excess_pct'])} | "
                     f"{_sg(m['vs_0050']['ann_excess_pct'])} |")
    rc = res["reproduction_check"]
    lines += ["", "### 與第 2.1 輪的重現檢查", ""]
    if rc.get("checked"):
        lines.append(f"- 選股部位的月報酬用本檔重算，和第 2.1 輪報告的 7 組數字（{rc['basis']}）"
                     + ("逐項相同。" if rc["all_same"] else "有出入：") + ("" if rc["all_same"] else
                       "；".join(f"{x['id']} 這次 {x['now']}、報告 {x['report']}" for x in rc["rows"] if not x["same"])))
    else:
        lines.append(f"- {rc.get('note')}")
    lines += ["", "## B. 合成正 2 對實際正 2", "",
              (f"公式：每日報酬 = {sp['synthetic']['leverage']:g} x 含息 0050 日報酬 − 1 x 當日無風險利率 − 當日內扣費用"
               f"（年 {sp['synthetic']['fee_pct']:g}%，日曆天數 ÷ 365）。只比兩邊當天都有成交的日子。"), "",
              "| 利率假設 | 期間 | 實際正 2 年化 | 合成正 2 年化 | 年化差（合成 − 實際） | 日報酬相關係數 | 年化追蹤誤差 | 年化波動（實際 / 合成） |",
              "|---|---|---|---|---|---|---|---|"]
    for tag, t in res["tracking"].items():
        if t.get("ready"):
            lines.append(f"| {t['rf']} | {t['first_day']}～{t['last_day']}（{t['n_days']} 天） | {F(t['ann_actual_pct'], '%')} | "
                         f"{F(t['ann_synthetic_pct'], '%')} | {_sg(t['ann_diff_pct'])} | {t['daily_corr']} | {F(t['tracking_error_ann_pct'], '%')} | "
                         f"{F(t['vol_actual_ann_pct'], '%')} / {F(t['vol_synthetic_ann_pct'], '%')} |")
        else:
            lines.append(f"| {tag} | {t.get('error')} | — | — | — | — | — | — |")
    t0 = res["tracking"]["rf_cbc"]
    if t0.get("ready"):
        lines += ["", "分年（央行月資料利率；年報酬 %）：", "", "| 年 | 實際 | 合成 | 差（百分點） |", "|---|---|---|---|"]
        lines += [f"| {y['year']} | {y['actual_pct']:+.1f} | {y['synthetic_pct']:+.1f} | {y['diff_pp']:+.1f} |" for y in t0["by_year"]]
        lines += ["", ("- 差距的可能來源（沒有逐項拆解）：實際正 2 用台指期與股票期貨建立曝險，期貨長期逆價差時轉倉有額外收益；"
                       "正 2 追蹤的是台灣 50 指數的單日 2 倍，和 0050 本身有追蹤差；基金有申贖與交易成本。"
                       "保留期（2014-10-31 以前）沒有實際正 2，只能用合成的，所以保留期的「贏正 2」是贏這個公式算出來的正 2。")]
    reg, eta, gate = ho["registration"], ho["eta"], ho["gate_now"]
    lines += [
        "", "## C. 2014 年以前保留期：事前登記與資料閘門（這一輪沒有計算保留期的任何策略報酬）", "",
        (f"- 輪次 {reg['round']}；目前程式與規格算出的登記雜湊 {reg['current_hash']}。"
         + ("試驗帳本已有相符的登記" + f"（登記時間 {'、'.join(str(x) for x in reg.get('registered_at') or [])}）"
            + (f"，登記檔 {Path(reg['prereg_file']).name}" if reg.get("prereg_file") else "") + "。"
            if reg.get("matches_current_code") else
            ("試驗帳本裡有這一輪的登記，但和目前的程式不符。" if reg.get("registered") else "還沒有登記（或這次沒有查帳本）。"))),
        "- 鎖住的檔案雜湊（前 12 碼）：" + "、".join(f"{k} {v[:12]}" for k, v in reg["code_files"].items()) + "。",
        "", "### 各策略在保留期的起訖與狀態（寫死在登記裡）", "",
        "| 策略 | 起算月份 | 結束月份 | 狀態 | 說明 |", "|---|---|---|---|---|",
    ]
    stat_lbl = {"full": "完整", "degraded": "降階版（不列通過）", "untestable": "無法檢驗"}
    for s in FX_ORDER:
        p = ho["plan"][s]
        lines.append(f"| {_short(META_FX[s]['name'])} | {p['start'] or '—'} | {HOLDOUT_END if p['start'] else '—'} | {stat_lbl[p['status']]} | {p['note']} |")
    c = ho["criteria"]
    lines += ["", "### 通過標準（等號都寫明）", "", f"- 視窗：{c['window']}。", f"- 基準：{c['benchmark']}。",
              f"- h1：{c['h1_excess_positive']}。", f"- h2：{c['h2_newey_west_holm']}。", f"- h3：{c['h3_aligned_beats_synthetic_lev2']}。",
              f"- h4：{c['h4_eligible']}。", f"- 保留期通過 = {c['holdout_pass']}。", "", "保留期與 2014 年以後合併的判讀：", ""]
    lines += [f"- {k} 級：{v}。" for k, v in c["combined_reading"].items() if k != "na"]
    lines += [f"- 不判定：{c['combined_reading']['na']}。", f"- 另外列出但不當門檻：{c['also_reported_not_gating']}。",
              f"- 只算第一次：{c['run_once']}。", "", "保留期的資料規則：", ""]
    lines += [f"- {x}。" for x in c["data_rules"]]
    lines += ["", "登記當下已經知道的事：", ""] + [f"- {x}" for x in KNOWN_BEFORE_HOLDOUT_REGISTRATION]
    lines += ["", "### 資料閘門（現在的狀態）", "",
              ("- 指令：`python -X utf8 -m holdings.strategy_lab3 --holdout`（登記相符且閘門通過才計算，否則結束碼非 0）；"
               f"只看閘門用 `--gate`。現在：{'通過' if gate['ok'] else '沒過'}"
               "（這裡只跑便宜的查詢；還原係數缺漏筆數要載入面板後才檢查）。"), "",
              "| 項目 | 結果 | 現況 | 還缺什麼 |", "|---|---|---|---|"]
    lines += [f"| {x['id']} | {'過' if x['ok'] else '沒過'} | {x['detail']} | {x['need'] or '—'} |" for x in gate["checks"]]
    lines += ["", "### 資料預計何時補齊", "", f"- {eta.get('note')}"]
    if eta.get("last_observed"):
        lines.append(f"- 最近一次觀察：{eta['last_observed']['date']} 當天補了 {eta['last_observed']['days_fetched']} 個交易日的上市日行情。")
    lines += ["", "## 限制", ""] + [f"- {x}" for x in res["limitations"]]
    lines += ["", res["disclaimer"], ""]
    return "\n".join(lines)


def format_holdout_markdown(res: dict[str, Any]) -> str:
    if not res.get("ready"):
        return f"# 策略實證第 3 輪：保留期\n\n沒有計算：{res.get('error')}\n\n{DISCLAIMER}\n"
    lines = [
        "# 策略實證第 3 輪：2014 年以前保留期的結果", "",
        f"- 產生時間：{res['generated_at']}；資料指紋：{res['data_fingerprint']}；第 {res['run_no']} 次執行"
        + ("（只有第 1 次算數）" if res["run_no"] > 1 else "") + ("" if res["official"] else "；非正式執行（參數被覆寫），不能引用"),
        f"- 登記雜湊 {res['registration']['current_hash']}（登記時間 {'、'.join(str(x) for x in res['registration'].get('registered_at') or [])}）。",
        "", "| 策略 | 狀態 | 月數 | 選股年化 | 對含息 0050 年化超額 | NW t 值 | 單尾 p | Holm 校正後 p | 對齊後年化 | 對合成正 2 | 對 0050 對齊版 | 追繳 | 2014 年後超額 | 合併 NW t | 判定 |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in res["rows"]:
        v = r["verdict"]
        if "vs_0050" not in r:
            lines.append(f"| {_short(r['name'])} | {r['status']} | — | — | — | — | — | — | — | — | — | — | — | — | {v['label']} |")
            continue
        nw = r["vs_0050"]["nw"]
        lines.append(
            f"| {_short(r['name'])} | {r['status']} | {r['n_months']} | {F(r['sleeve'].get('ann_pct'), '%')} | "
            f"{_sg(r['vs_0050']['ann_excess_pct'])} | {F(nw.get('t'))} | {F(nw.get('p_one_sided'))} | {F(r.get('holm_p'))} | "
            f"{F(r['aligned'].get('ann_pct'), '%')} | {_sg(r['aligned_vs_syn']['ann_excess_pct'])} | "
            f"{'—' if r['aligned']['is_self'] else _sg(r['aligned_vs_base']['ann_excess_pct'])} | {r['aligned']['n_calls']} | "
            f"{_sg(r.get('post_ann_excess_pct'))} | {F((r.get('combined_nw') or {}).get('t'))} | {v['tier']}：{v['label']} |")
    lines += ["", f"- 還原係數缺漏而把單日報酬改成 0 的共 {len(res['jumps'])} 筆；因上櫃規則排除的母體列數 {res['otc_excluded_rows']}。"]
    lines += [f"- {e['day']} {e['code']} {e['ret_pct']:+.2f}%" for e in res["jumps"][:200]]
    lines += ["", res["disclaimer"], ""]
    return "\n".join(lines)


def write_report(res: dict[str, Any], out_dir: Path = REPORT_DIR) -> dict[str, str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.date.today().strftime("%Y%m%d")
    md, js = out_dir / f"strategy_lab_r3_{stamp}.md", out_dir / f"strategy_lab_r3_{stamp}.json"
    md.write_text(format_markdown(res), encoding="utf-8")
    js.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return {"markdown": str(md), "json": str(js)}


def write_holdout_report(res: dict[str, Any], out_dir: Path = REPORT_DIR) -> dict[str, str]:
    """保留期報告：檔名帶第幾次執行，已經存在就不覆寫（第一次的結果要留著）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"strategy_lab_{HOLDOUT_ROUND_ID}_run{res.get('run_no', 0)}"
    md, js = out_dir / f"{stem}.md", out_dir / f"{stem}.json"
    k = 1
    while md.exists() or js.exists():
        k += 1
        md, js = out_dir / f"{stem}_{k}.md", out_dir / f"{stem}_{k}.json"
    md.write_text(format_holdout_markdown(res), encoding="utf-8")
    js.write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return {"markdown": str(md), "json": str(js)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="策略實證第 3 輪（槓桿對齊、合成正 2、2014 年以前保留期的事前登記與資料閘門）")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run", action="store_true", help="A＋B：2014 年以後的槓桿對齊與合成正 2（描述性比較），寫報告")
    g.add_argument("--register-holdout", action="store_true", help="保留期事前登記（只寫一次）")
    g.add_argument("--gate", action="store_true", help="只跑保留期資料閘門，列出還缺什麼")
    g.add_argument("--holdout", action="store_true", help="保留期執行：登記相符且資料閘門通過才計算，否則結束碼非 0")
    ap.add_argument("--no-ledger", action="store_true", help="搭配 --run：不記試驗帳本（離線檢查用）")
    a = ap.parse_args(argv)
    store = Store(readonly=True)
    if a.register_holdout:
        out = register_holdout(trial_ledger=default_ledger_path(), data_fingerprint=sl._fingerprint(store),
                               data_state=data_state(store), prereg_dir=REPORT_DIR)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0 if out.get("registered") else 1
    if a.gate:
        gate = data_gate(store, deep=False)
        print(json.dumps(gate, ensure_ascii=False, indent=1))
        if gate["ok"]:
            print("便宜的檢查都過了；還原係數缺漏筆數與有沒有缺交易日要在 --holdout 載入面板後檢查。")
        return 0 if gate["ok"] else 2
    if a.holdout:
        res = run_holdout(store)
        if not res.get("ready"):
            print(res.get("error"), file=sys.stderr)
            return 3 if res.get("stage") == "registration" else 2
        paths = write_holdout_report(res)
        print(json.dumps({"tiers": res["tiers"], **paths}, ensure_ascii=False, indent=1))
        return 0
    res = run_alignment(store, trial_ledger=None if a.no_ledger else default_ledger_path(), record=not a.no_ledger)
    if not res.get("ready"):
        print(res.get("error"), file=sys.stderr)
        return 1
    paths = write_report(res)
    print("\n".join(res["conclusions"]))
    print(json.dumps(paths, ensure_ascii=False))
    return 0


__all__ = ["GATE_SPEC", "HOLDOUT_CRITERIA", "HOLDOUT_PLAN", "data_gate", "register_holdout", "run_alignment", "run_holdout"]

if __name__ == "__main__":
    sys.exit(main())
