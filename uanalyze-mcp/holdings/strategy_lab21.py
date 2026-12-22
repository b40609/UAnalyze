"""策略實證第 2.1 輪：月頻策略改用「成交可行性口徑」重新事前登記（修跨家複審 P1-1 與 P2）。

為什麼有這支（2026-11-29）
- 第二輪（strategy_lab2，報告 private/research/strategy_lab_r2_20261129.md）的月頻數字建立在「成交日收盤一定買得到」上。
  跨家複審用真實資料重算：把成交日收盤漲停的檔次改成買不到之後，股價創新高加營收確認（N2）對含息 0050 的年化超額
  由 +16.93% 掉到 +3.70%、對正 2 由 +5.91% 變成 −8.28%。原口徑的「高於正 2」不能引用。
- 成交規則改了就是新的策略，所以這一輪用新的策略 ID（原 ID 加 _fx）重新事前登記、重新計算；第二輪的 ID、登記檔與報告都不動，
  原口徑在這一輪只當對照。

這一輪改了什麼（對應複審編號）
- P1-1 成交可行性：成交日收盤漲停（或當天沒有成交）買不到，那部分權重留現金；要賣的部位遇到收盤跌停（或沒有成交）賣不掉，
  順延到下一個可賣日。漲跌停用還原價判斷（見 strategy_lab2.DailyPanel.limit_state）。
  買不到為什麼選「留現金」而不是「順延到隔天再買」：(1) 鎖漲停的股票隔天常常繼續鎖，順延要再定義追幾天、追價上限，
  每多一個參數就多一組可以事後挑的設定；(2) 留現金讓每期的持股在成交日就確定，和複審的重算（甲）同一種處理，方便互相核對；
  (3) 對策略來說留現金是比較不利的假設（放棄後面的漲幅），不會把報酬墊高。
- P2-9 停損：收盤觸發、下一個交易日收盤成交（原口徑是觸發當天同一個收盤價成交，實務做不到）。
- P2-1 StepM 自助次數 2,000 → 20,000。
- P2-2 PBO：績效指標固定用超額報酬的夏普；樣本外名次正好在正中間（logit = 0）算半次；矩陣改收 7 組策略 x 3 個擾動尺度共 21 組。
- P2-3 基準：成交日當天 0050 或正 2 沒有成交時，用成交日以前最後一筆收盤並標記，不再整期剔除。
- P2-5 事前登記檔寫入程式檔雜湊；執行時雜湊對不上就拒絕（要重新登記，帳本會留下紀錄）。
- P2-6 ±20% 擾動變體全部記入試驗帳本（本輪新算的，加上首輪與第二輪算過但沒記的）。
- P2-8 月頻選股母體排除 00 開頭的 ETF。
- P2-10 報告加分年表、前後半、拿掉超額最大 3 個月後的 t 值。
- P2-11 正 2 擇時的名稱與說明統一寫「0050 還原收盤對自身 200 日線」。

用法（在 uanalyze-mcp 資料夾）
  python -X utf8 -m holdings.strategy_lab21 --register        只做事前登記（寫試驗帳本與登記檔，不計算）
  python -X utf8 -m holdings.strategy_lab21 --run             跑第 2.1 輪（登記過且程式檔雜湊相符才會算），報告寫到 private/research/
  python -X utf8 -m holdings.strategy_lab21 --run --no-ledger 不查登記、不記帳本（離線檢查用，報告會標明未登記）
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any

from . import strategy_lab as sl
from . import strategy_lab2 as sl2
from .factor_lab import BENCHMARK_ETF_CODE, WF_PARAM_SCALES
from .stat_guard import (
    DEFAULT_SEED,
    effective_number_of_trials,
    mcpt_return_permutation,
    pbo_cscv,
    romano_wolf_stepm,
    sample_moments,
)
from .store import Store
from .trial_ledger import (
    _read_entries,
    default_ledger_path,
    params_hash,
    record_trials_once,
    summarize_trials,
)

HERE = Path(__file__).resolve().parent
ROUND_ID = "r21_20261129"
FX = "_fx"                               # 成交可行性口徑的新策略 ID 尾碼
REPORT_DIR = sl2.REPORT_DIR
STEPM_BOOT = 20000
PLACEBO_PERM = 200
ALPHA_MONTHLY = 0.025                    # 與第二輪相同：季頻族、月頻族各用 2.5%
PBO_SPLITS = 10
PBO_MAX_LAG = 12
PBO_TIE = "half"
PBO_METRIC = "sharpe"
PERTURB_SCALES: tuple[float, ...] = tuple(sc for sc in WF_PARAM_SCALES if sc != 1.0)
# 事前登記要鎖住的程式檔（LF 正規化後的 SHA-256）；登記後改任何一支，執行時都會被擋下來
CODE_FILES: tuple[str, ...] = ("strategy_lab21.py", "strategy_lab2.py", "strategy_lab.py", "stat_guard.py", "factor_lab.py")
DISCLAIMER = sl2.DISCLAIMER

EXEC_RULE: tuple[str, ...] = (
    ("漲跌停判斷：當天收盤 ÷ 該檔前一筆收盤 − 1（用還原價，等於對除權息參考價的漲跌幅，除權息日不會誤判）。"
     f"2015-06-01 起達 +{sl2.LIMIT_PCT_NEW}% 視為收盤漲停、達 −{sl2.LIMIT_PCT_NEW}% 視為收盤跌停；之前門檻是 {sl2.LIMIT_PCT_OLD}%。"
     "正 2 的門檻是 2 倍。只有收盤價，這是「收盤鎖住」的近似。"),
    "買進：成交日當天沒有成交或收盤漲停就買不到，那部分權重留現金到下一次換股（不順延、不分給其他持股）；收盤跌停買得到。",
    ("賣出：成交日當天沒有成交或收盤跌停就賣不掉，順延到之後第一個「有成交且收盤不是跌停」的交易日收盤賣出，賣出後留現金；"
     "到下一個成交日還賣不掉就併入下一期持股重新判斷；整期都沒有行情的，在下一個成交日以最後一筆收盤結清並標記過期。收盤漲停賣得掉。"),
    "上一期已經持有、這一期仍在名單裡的部位不需要成交；目標權重比現有權重高的差額才算買進，低的差額才算賣出。",
    "賣不掉佔住資金、現金不夠時，各檔買進金額等比例縮小，不融資。",
    ("停損（只有設停損的策略）：以當期成交日收盤為基準（上一期留下來的部位每期重新起算），之後任一天收盤跌幅達門檻就觸發，"
     "下一個交易日收盤賣出；那天收盤跌停就再順延；下一個成交日當天不另外觸發，由當月換股處理。賣出後留現金。"),
    f"成本：買進 {sl2.BUY_COST_PCT}%、賣出 {sl2.SELL_COST_PCT}%，依實際成交金額計；正 2 擇時每次切換單邊 {sl2.ETF_ONE_WAY_COST_PCT}%。",
    "基準：含息 0050 與正 2 在同一組成交日買進持有、不扣成本；成交日當天基準沒有成交時用成交日以前最後一筆收盤並標記。",
    ("母體：與第二輪相同（4 碼數字代號、收盤 >= 15 元、20 日均成交金額 >= 1,000 萬元），另外排除 00 開頭的 ETF。"
     "起算月份沿用第二輪的判定，新舊口徑期間相同。"),
)


def fx_id(base: str) -> str:
    return f"{base}{FX}"


def _fx_meta() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    old_stop = "每月換股，單檔自進場價下跌 10%（收盤判定）就在當日收盤出場、其餘時間持有現金"
    new_stop = "每月換股，單檔自當期成交日收盤下跌 10%（收盤判定）觸發停損、下一個交易日收盤賣出，其餘時間持有現金"
    for base, m in sl2.MONTHLY_META.items():
        d = dict(m)
        d["base"] = base
        if base == sl2.TIMING_ID:
            d["name"] = "正 2 擇時（0050 還原收盤對自身 200 日線，成交可行性口徑）"
            d["desc"] = ("0050 還原收盤高於自身 200 個交易日均線時持有正 2（00631L），否則空手（報酬以 0 計）；"
                         "訊號隔一個交易日收盤成交，每次切換扣單邊 0.25%；成交那天正 2 沒有成交、要買而收盤漲停、"
                         "或要賣而收盤跌停，就維持原部位、隔天再試；0050 沒有收盤的日子訊號沿用前一天")
        else:
            desc = m["desc"]
            if m["stop_pct"]:
                assert old_stop in desc, "N1 的停損文字與預期不同，請同步更新第 2.1 輪的規則文字"
                desc = desc.replace(old_stop, new_stop)
            d["name"] = m["name"] + "（成交可行性口徑）"
            d["desc"] = desc + "；母體排除 00 開頭的 ETF；成交依第 2.1 輪執行規則（成交日收盤漲停買不到、跌停賣不掉順延）"
        out[fx_id(base)] = d
    return out


META_FX: dict[str, dict[str, Any]] = _fx_meta()
FX_ORDER: tuple[str, ...] = tuple(META_FX)
FX_STOCK: tuple[str, ...] = tuple(s for s in FX_ORDER if META_FX[s]["base"] != sl2.TIMING_ID)
FX_TIMING = fx_id(sl2.TIMING_ID)
WF_FLOW_FX = "WF_monthly_rotation_fx"

PREREG_CRITERIA: dict[str, Any] = {
    "round": ROUND_ID,
    "criteria_version": 2,
    "benchmark": "含息 0050（同一組成交日買進持有、不扣成本；成交日當天沒有成交時用之前最後一筆收盤）",
    "pass_rule": ("本輪 7 組成交可行性口徑的月頻策略（擾動尺度 1.0）要以下 6 項全部成立才算通過；"
                  "通過者才有資格另開路線 C v2 紙上帳本。擾動變體、延後一天、原口徑與滾動挑選流程只進多重比較，不判定通過與否"),
    "c1_full_sample": "全期扣費後年化報酬 − 同期含息 0050 年化報酬 > 0",
    "c2_rolling_oos": ("±20% 參數滾動重選的樣本外檢驗（訓練 36 個月、測試 12 個月）狀態為 pass 或 oos_not_significant："
                       "折數 >= 3、樣本內夏普 >= 0.25、樣本外對 0050 的扣費淨超額平均 > 0、樣本外成交筆數 >= 30"
                       "（選股策略算持股檔數、正 2 擇時算切換次數）、樣本外效率 >= 0.5（顯著性由 c3 判定）。與第二輪相同"),
    "c3_stepm": (f"Romano-Wolf StepM（平穩區塊自助 {STEPM_BOOT} 次、平均區塊 = 期數的立方根、亂數種子 {DEFAULT_SEED}）在月頻族以 "
                 f"{ALPHA_MONTHLY} 拒絕「平均超額 <= 0」。月頻族 = 這個資料集上算過的全部月頻序列：本輪 7 組、它們的 ±20% 擾動 14 組、"
                 "本輪滾動挑選流程、延後一天成交的敏感度 14 組（新口徑 7、原口徑 7）、第二輪原口徑 7 組與其滾動流程、"
                 "第二輪算過但當時沒記帳的原口徑 ±20% 擾動 14 組，共 58 條"),
    "c4_deflated_sharpe": (f"對 0050 超額報酬的 Deflated Sharpe >= {sl2.DSR_MIN}；試驗數 = 季頻族與月頻族各自依報酬相關性估的有效試驗數"
                           "（平均相關法與參與比取大者）相加；季頻族 = 第二輪的 679 條加上補登的 ±20% 擾動 56 條，月頻族 = c3 的 58 條；"
                           "夏普的橫斷面標準差用全部序列的年化值合併估計"),
    "c5_pbo": (f"月頻的 CSCV 回測過擬合機率 PBO < {sl2.PBO_MAX}。矩陣 = 本輪 7 組 x 3 個擾動尺度共 21 組可實際選用的設定"
               f"（起算點比最早者晚超過一年的不收，裁到共同期間），切 {PBO_SPLITS} 段，績效指標 = 超額報酬的夏普，"
               "樣本外名次正好在正中間（logit = 0）算半次；算不出來視為未過"),
    "c6_placebo": (f"選股策略：打亂代號安慰劑 {PLACEBO_PERM} 次的 p 值 <= {sl2.PLACEBO_P_MAX}"
                   "（真實那一邊用成交可行性模擬的實際淨報酬；安慰劑那一邊用同樣的目標權重隨機換成母體內其他股票，"
                   "隨機抽到成交日收盤漲停的同樣買不到、同樣套用停損）；正 2 擇時：固定部位、區塊置換報酬的置換檢定 p 值 <= 0.05"),
    "also_reported_not_gating": ("是否扣費後年化高於同期正 2（00631L）、最短績效紀錄長度 MinTRL、t 值是否 >= 3.0、"
                                 "PBO 的另外兩種等號算法、分年表、前後半、拿掉超額最大 3 個月後的 t 值"),
    "changes_vs_round2": [
        (f"c3 自助次數由 {sl2.STEPM_BOOT} 提高到 {STEPM_BOOT}：複審換 5 個亂數種子，N2 的調整後 p 在 0.028 到 0.051 之間跳動，"
         "2,000 次對落在門檻附近的策略不夠穩（複審 P2-1）。"),
        ("c3 的月頻族由 8 條擴大到 58 條：擾動變體、延後一天與原口徑都是在同一份資料上算過的設定，不放進來就低估了試驗數（複審 P2-6）。"
         "原口徑的序列被漲停價成交墊高，放進來只會讓臨界值更高（更嚴）。"),
        ("c5 的等號處理由「算進後半」改成「算半次」：策略數是奇數時，樣本外正好排中間的組合，算進後半在純雜訊下的期望值是 "
         "(K+1) ÷ 2K（7 組時 0.571），不算是 (K−1) ÷ 2K，都不等於 0.5；算半次的期望值正好 0.5，門檻 0.5 才有「不比亂選好」的意義。"
         "原論文 Definition 2.2 寫的是樣本外名次嚴格小於 N/2（不含正中間），算半次比原論文略嚴。三種算法報告都會列出（複審 P2-2）。"),
        ("c5 的績效指標維持超額報酬的夏普、不改用平均超額：原論文的示範用夏普；平均超額會偏袒波動大的槓桿擇時策略，"
         "而且 c4 也是用夏普，兩項一致。"),
        ("c5 的矩陣由 7 組改成 21 組：原論文要求策略數遠大於 10，否則相對名次太粗；擾動變體本來就是可以選用的設定。"
         "不收原口徑與延後一天：前者實際上買不到，後者是穩健性檢查，都不是會拿來選用的候選。"),
        "c6 的安慰劑改成兩邊都套用成交可行性規則。",
        "基準缺價改用成交日以前最後一筆收盤（複審 P2-3）：第二輪因 0050 分割停牌整期剔除了 2 個月。",
    ],
    "costs": {"monthly_buy_pct": sl2.BUY_COST_PCT, "monthly_sell_pct": sl2.SELL_COST_PCT,
              "etf_one_way_pct": sl2.ETF_ONE_WAY_COST_PCT},
}

# 登記當下已經知道的事（照實寫進登記檔；這些不是盲測）
KNOWN_BEFORE_REGISTRATION: tuple[str, ...] = (
    "第二輪原口徑的全部結果（7 組月頻策略的年化、t 值、StepM、PBO）。",
    ("複審的兩個敏感度重算：漲停檔次留現金時 N2 年化 23.01%、對 0050 超額 +3.70%、t 值 0.68、對正 2 −8.28%；"
     "延後一天時 N2 年化 30.95%、對 0050 超額 +11.70%。所以登記時已經預期本輪沒有策略會通過。"),
    "候選策略取自 FinLab 等已公開的台股回測，期間與本實證高度重疊；來源方試過多少版本無從得知。",
    "首輪已知「月營收創新高」是唯一明顯贏 0050 的一組；M10 月頻版、N1、N2 都是同一個訊號家族，不算獨立假設。",
    "登記與執行由同一個 agent 完成；見證方式是登記後先把程式與登記雜湊 commit 並 push 到遠端，再跑真實資料。",
)


# ── 一、事前登記 ─────────────────────────────────────────────────────────────

def code_hashes() -> dict[str, str]:
    """登記要鎖住的程式檔雜湊（換行統一成 LF 再算，Windows 與 git 的換行轉換不影響）。"""
    out: dict[str, str] = {}
    for name in CODE_FILES:
        out[name] = hashlib.sha256((HERE / name).read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    return out


def _exec_rule_hash() -> str:
    return params_hash({"exec_rule": list(EXEC_RULE)})


def ledger_items_r21() -> list[tuple[str, dict[str, Any], str]]:
    """本輪記進試驗帳本的全部設定：（策略 ID、參數、角色）。規則改任何一個字就是新的一筆試驗。

    角色：main 本輪主口徑 7 組；perturbation 它們的 ±20% 擾動；flow 滾動挑選流程；delay_fx／delay_orig 延後一天成交的敏感度
    （新口徑／原口徑）；retro_* 首輪與第二輪在真實資料上算過、當時沒有記帳的 ±20% 擾動（補登）。
    """
    ex = _exec_rule_hash()
    items: list[tuple[str, dict[str, Any], str]] = []

    def _p(sid: str, scale: float, **kw: Any) -> dict[str, Any]:
        m = META_FX[sid]
        return {"rule": m["desc"], "scale": scale, "liq_min_k": sl.LIQ_MIN_VALUE_K, "hold": "1M", "top_n": m["top_n"],
                "stop_pct": m["stop_pct"], "cost": "turnover_buy_sell", "exec_rule": ex, "exclude_etf": True,
                "ma_days": round(sl2.MA_TIMING * scale) if sid == FX_TIMING else None, **kw}

    for s in FX_ORDER:
        items.append((s, _p(s, 1.0), "main"))
    for s in FX_ORDER:
        for sc in PERTURB_SCALES:
            items.append((f"{s}@x{sc:g}", _p(s, sc), "perturbation"))
    items.append((WF_FLOW_FX, {"train_months": sl2.MONTH_ROT_TRAIN, "objective": "mean_excess_vs_0050_net",
                               "min_avg_picks": 1.0, "pool": "MONTHLY_fx", "exec_rule": ex}, "flow"))
    for s in FX_ORDER:
        items.append((f"{s}@d1", _p(s, 1.0, entry_delay_days=1), "delay_fx"))
    for base in sl2.MONTHLY_ORDER:
        m = sl2.MONTHLY_META[base]
        items.append((f"{base}@d1", {"rule": m["desc"], "scale": 1.0, "hold": "1M", "entry_delay_days": 1,
                                     "exec": "round2_original"}, "delay_orig"))
    for base in sl2.MONTHLY_ORDER:
        m = sl2.MONTHLY_META[base]
        for sc in PERTURB_SCALES:
            items.append((f"{base}@x{sc:g}", {"rule": m["desc"], "scale": sc, "hold": "1M", "exec": "round2_original",
                                              "retro": "第二輪已在真實資料上計算，當時未記帳"}, "retro_monthly"))
    for s in (*sl.R2_QUARTERLY, *sl.R2_ANNUAL):
        m = sl.NAMED_META_R2[s]
        for sc in PERTURB_SCALES:
            items.append((f"{s}@x{sc:g}", {"rule": m["desc"], "scale": sc, "hold": m["hold"],
                                           "retro": "第二輪已在真實資料上計算，當時未記帳"}, "retro_quarterly"))
    for s in sl.NAMED_ORDER:
        for sc in PERTURB_SCALES:
            items.append((f"{s}@x{sc:g}", {"rule": sl.NAMED_META[s]["desc"], "scale": sc, "hold": "1Q",
                                           "retro": "首輪已在真實資料上計算，當時未記帳"}, "retro_quarterly"))
    return items


def prereg_document() -> dict[str, Any]:
    items = ledger_items_r21()
    body = {
        "round": ROUND_ID,
        "criteria": PREREG_CRITERIA,
        "exec_rule": list(EXEC_RULE),
        "trials": {sid: p for sid, p, _role in items},
        "roles": {sid: role for sid, _p, role in items},
        "code_files": code_hashes(),
        "known_before_registration": list(KNOWN_BEFORE_REGISTRATION),
    }
    return {**body, "prereg_hash": hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()}


def prereg_entries(trial_ledger: Path | str) -> list[dict[str, Any]]:
    """試驗帳本裡本輪的全部登記紀錄（重新登記幾次都會留著，報告照列）。"""
    entries, _problems = _read_entries(Path(trial_ledger))
    return [e for e in entries if e.get("kind") == sl2.PREREG_KIND and e.get("strategy_id") == f"PREREG_{ROUND_ID}"]


def is_registered(trial_ledger: Path | str, prereg_hash: str) -> bool:
    want = params_hash({"prereg_hash": prereg_hash})
    return any(e.get("param_hash") == want for e in prereg_entries(trial_ledger))


def register_round21(
    *,
    trial_ledger: Path | str,
    data_fingerprint: str = "",
    prereg_dir: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """把本輪的新試驗與通過標準寫進試驗帳本（只增不減），並把完整登記內容（含程式檔雜湊）存成不覆寫的登記檔。

    首輪 671 組與第二輪 16 組若還不在帳本裡會一併補記（正式帳本已經有，不會重複）。重複執行不會重複記；
    程式檔或規則改過再登記，雜湊不同，帳本會多一筆登記紀錄、登記檔也是另一個檔。
    """
    doc = prereg_document()
    kw = {"kind": sl.LEDGER_KIND, "data_fingerprint": data_fingerprint, "path": trial_ledger, "now": now}
    prior = record_trials_once([*sl.ledger_items(), *sl2.ledger_items_r2()], **kw)
    added = record_trials_once([(sid, p) for sid, p, _role in ledger_items_r21()], **kw)
    crit = record_trials_once([(f"PREREG_{ROUND_ID}", {"prereg_hash": doc["prereg_hash"]})], kind=sl2.PREREG_KIND,
                              data_fingerprint=data_fingerprint, path=trial_ledger, now=now)
    out: dict[str, Any] = {"prereg_hash": doc["prereg_hash"], "trials_added": added["added"],
                           "trials_existing": added["skipped_existing"], "prior_rounds_added": prior["added"],
                           "criteria_added": crit["added"], "code_files": doc["code_files"],
                           "registrations_in_ledger": len(prereg_entries(trial_ledger)),
                           "summary": summarize_trials(kind=sl.LEDGER_KIND, path=trial_ledger)}
    if prereg_dir is not None:
        prereg_dir.mkdir(parents=True, exist_ok=True)
        f = prereg_dir / f"strategy_lab_{ROUND_ID}_prereg_{doc['prereg_hash'][:12]}.json"
        if not f.exists():  # 同一份內容只寫一次；內容變了雜湊就不同，會是另一個檔
            _atomic_write_text_v32(f, json.dumps({**doc, "registered_at": (now or dt.datetime.now()).isoformat(timespec="seconds"),
                                                  "data_fingerprint": data_fingerprint, "disclaimer": DISCLAIMER},
                                                 ensure_ascii=False, indent=1))
        out["prereg_file"] = str(f)
    return out


# ── 二、月頻各口徑的序列 ─────────────────────────────────────────────────────

def eval_monthly_fx(prep: dict[str, Any], mres_old: dict[str, Any], *, log=print) -> dict[str, Any]:
    """由共用的月頻前置（特徵與目標權重）算出成交可行性口徑、延後一天與基準回補的全部序列。"""
    panel, sched, labels, m0 = prep["panel"], prep["sched"], prep["labels"], prep["start"]
    n_m = len(labels)
    last_i = len(panel.days) - 1
    bench, bench_stale = sl2.bench_series(panel, sched, BENCHMARK_ETF_CODE, fallback=True)
    bench2, bench2_stale = sl2.bench_series(panel, sched, sl.BENCH2_CODE, fallback=True)
    w_fx, w_old = prep["weights"]["no_etf"], prep["weights"]["all"]
    log("strategy_lab21：成交可行性口徑模擬（7 組 x 3 個擾動尺度）")
    sims: dict[str, dict[float, dict[str, Any]]] = {}
    for s in FX_STOCK:
        base = META_FX[s]["base"]
        sims[s] = {sc: sl2.simulate_monthly_feasible(panel, sched, w_fx[base][sc], stop_pct=META_FX[s]["stop_pct"])
                   for sc in WF_PARAM_SCALES}
    timing = {sc: sl2.timing_series(panel, sched, ma_days=round(sl2.MA_TIMING * sc), feasible=True) for sc in WF_PARAM_SCALES}
    uni: list[dict[str, float | None]] = [{} for _ in range(n_m)]
    uni_stop: list[dict[str, float | None]] = [{} for _ in range(n_m)]
    for i in range(m0, n_m):
        codes = prep["codes"]["no_etf"][i]
        ei, xi = sched[i]["ei"], sched[i + 1]["ei"]
        uni[i] = dict(sl2.fresh_entry_returns(panel, codes, ei, xi))
        uni_stop[i] = dict(sl2.fresh_entry_returns(panel, codes, ei, xi, stop_pct=10.0))
    log("strategy_lab21：延後一天成交的敏感度（新口徑與原口徑各 7 組）")
    sched_d = sl2.shift_schedule(sched, 1, last_i)
    bench_d, _s1 = sl2.bench_series(panel, sched_d, BENCHMARK_ETF_CODE, fallback=True)
    bench2_d, _s2 = sl2.bench_series(panel, sched_d, sl.BENCH2_CODE, fallback=True)
    bench_d_nofb, _s3 = sl2.bench_series(panel, sched_d, BENCHMARK_ETF_CODE)
    bench2_d_nofb, _s4 = sl2.bench_series(panel, sched_d, sl.BENCH2_CODE)
    delay_fx: dict[str, list[float | None]] = {}
    delay_orig: dict[str, list[float | None]] = {}
    for s in FX_STOCK:
        base = META_FX[s]["base"]
        stop = META_FX[s]["stop_pct"]
        delay_fx[s] = sl2.simulate_monthly_feasible(panel, sched_d, w_fx[base][1.0], stop_pct=stop)["net"]
        delay_orig[base] = sl2.simulate_monthly(panel, sched_d, w_old[base][1.0], stop_pct=stop)["net"]
    delay_fx[FX_TIMING] = sl2.timing_series(panel, sched_d, feasible=True, lag=3)["net"]
    delay_orig[sl2.TIMING_ID] = sl2.timing_series(panel, sched_d, lag=3)["net"]
    return {"panel": panel, "sched": sched, "labels": labels, "start": m0, "bench": bench, "bench2": bench2,
            "bench_stale": [labels[i] for i in bench_stale if i >= m0],
            "bench2_stale": [labels[i] for i in bench2_stale if i >= m0 and bench2[i] is not None],
            "sims": sims, "timing": timing, "uni": uni, "uni_stop": uni_stop,
            "bench_d": bench_d, "bench2_d": bench2_d, "bench_d_nofb": bench_d_nofb, "bench2_d_nofb": bench2_d_nofb,
            "delay_fx": delay_fx, "delay_orig": delay_orig,
            "universe_n": prep["universe_n"]["no_etf"], "old": mres_old}


def extra_stats(net: list[float | None], bench: list[float | None], bench2: list[float | None], labels: list[str]
                ) -> dict[str, Any]:
    """分年報酬（策略、含息 0050、正 2）與拿掉超額最大 3 個月後的 t 值（複審 P2-10）。"""
    by_year: dict[str, list[float]] = {}
    ex: list[tuple[float, str]] = []
    for i, lab in enumerate(labels):
        if net[i] is None or bench[i] is None:
            continue
        a = by_year.setdefault(lab[:4], [1.0, 1.0, 1.0, 0.0, 0.0])
        a[0] *= 1.0 + float(net[i]) / 100.0      # type: ignore[arg-type]
        a[1] *= 1.0 + float(bench[i]) / 100.0    # type: ignore[arg-type]
        if bench2[i] is not None:
            a[2] *= 1.0 + float(bench2[i]) / 100.0  # type: ignore[arg-type]
            a[4] += 1
        a[3] += 1
        ex.append((float(net[i]) - float(bench[i]), lab))  # type: ignore[arg-type]
    years = [{"year": y, "months": int(a[3]), "net_pct": round((a[0] - 1.0) * 100.0, 1),
              "b0050_pct": round((a[1] - 1.0) * 100.0, 1),
              "b00631l_pct": round((a[2] - 1.0) * 100.0, 1) if a[4] == a[3] else None,
              "excess_vs_0050_pp": round((a[0] - a[1]) * 100.0, 1)} for y, a in sorted(by_year.items())]
    top = sorted(ex, reverse=True)[:3]
    rest = sorted(ex, reverse=True)[3:]
    xs = [v for v, _l in rest]
    t_ex = (round(statistics.fmean(xs) / (statistics.stdev(xs) / math.sqrt(len(xs))), 3)
            if (len(xs) >= 3 and statistics.stdev(xs) > 0) else None)
    return {"by_year": years, "years_beating_0050": sum(1 for y in years if y["excess_vs_0050_pp"] > 0), "n_years": len(years),
            "top3_excess_months": [{"month": lab, "excess_pp": round(v, 2)} for v, lab in top],
            "t_stat_ex_top3": t_ex, "mean_excess_ex_top3_pct": round(statistics.fmean(xs), 4) if xs else None}


def _brief(st: dict[str, Any]) -> dict[str, Any]:
    v2 = st.get("vs_00631l") or {}
    return {"n_periods": st.get("n_periods"), "ann_net_pct": st.get("ann_net_pct"), "ann_0050_pct": st.get("ann_0050_pct"),
            "ann_excess_pct": st.get("ann_excess_pct"), "t_stat": st.get("t_stat"), "p_one_sided": st.get("p_one_sided"),
            "vs_00631l_ann_excess_pct": v2.get("ann_excess_pct"), "max_drawdown_pct": st.get("max_drawdown_pct")}


def _pbo_matrix(ids: list[str], cols: list[list[float | None]]) -> dict[str, Any]:
    first = [next((t for t, v in enumerate(c) if v is not None), len(c)) for c in cols]
    fam0 = min(first)
    sel = [k for k in range(len(ids)) if first[k] <= fam0 + PBO_MAX_LAG]
    dropped = [ids[k] for k in range(len(ids)) if k not in set(sel)]
    if len(sel) < 2:
        return {"pbo": None, "error": "可比較的策略不足 2 組。", "n_strategies": len(sel), "excluded": dropped}
    w0 = max(first[k] for k in sel)
    mat = [[float(v) for v in cols[k][w0:]] for k in sel]  # type: ignore[arg-type]
    try:
        out = pbo_cscv(mat, n_splits=PBO_SPLITS, metric=PBO_METRIC, labels=[ids[k] for k in sel], tie=PBO_TIE)
    except ValueError as e:
        return {"pbo": None, "error": str(e), "n_strategies": len(sel), "excluded": dropped}
    out["excluded"] = dropped
    return out


# ── 三、主流程 ───────────────────────────────────────────────────────────────

def run_round21(
    store: Store | None = None,
    *,
    liq_min_k: float = sl.LIQ_MIN_VALUE_K,
    min_market_coverage: int = sl.MIN_MARKET_COVERAGE,
    trial_ledger: Path | str | None = None,
    record: bool = True,
    n_boot: int = STEPM_BOOT,
    n_perm: int = PLACEBO_PERM,
    old_report_json: Path | None = None,
    prereg_dir: Path | None = None,
    log=print,
) -> dict[str, Any]:
    """第 2.1 輪實證。record=True 時必須已經用目前的程式與規則登記過（雜湊相符），否則不計算。

    record=True 而沒有指定 trial_ledger 時查正式的試驗帳本；record=False 不查登記（報告會標明不是事前登記的結果）。
    """
    store = store or Store(readonly=True)
    doc = prereg_document()
    reg: dict[str, Any] = {"recorded": False, "prereg_hash": doc["prereg_hash"], "code_files": doc["code_files"]}
    if record:
        trial_ledger = trial_ledger if trial_ledger is not None else default_ledger_path()
        if not is_registered(trial_ledger, doc["prereg_hash"]):
            return {"ready": False, "disclaimer": DISCLAIMER, "error": (
                "目前的程式與規則還沒有事前登記（或登記之後改過，雜湊不符）。請先執行 --register；"
                "重新登記會在試驗帳本多留一筆紀錄，報告會列出全部登記次數。")}
        ents = prereg_entries(trial_ledger)
        reg.update({"recorded": True, "registrations_in_ledger": len(ents),
                    "registered_at": next((e.get("ts") for e in ents
                                           if e.get("param_hash") == params_hash({"prereg_hash": doc["prereg_hash"]})), None),
                    "all_registration_times": [e.get("ts") for e in ents],
                    "summary": summarize_trials(kind=sl.LEDGER_KIND, path=trial_ledger)})
        f = (prereg_dir or REPORT_DIR) / f"strategy_lab_{ROUND_ID}_prereg_{doc['prereg_hash'][:12]}.json"
        if f.exists():
            reg["prereg_file"] = str(f)
    n_r21 = len(ledger_items_r21())
    n_trials_total = (reg.get("summary") or {}).get("n_trials_for_correction") or (
        len(sl.ledger_items()) + len(sl2.ledger_items_r2()) + n_r21)

    it: dict[str, Any] = {}
    res1 = sl.run_strategy_lab(store, liq_min_k=liq_min_k, min_market_coverage=min_market_coverage,
                               trial_ledger=None, record=False, log=log, internals=it)
    if not res1.get("ready"):
        return {"ready": False, "error": res1.get("error"), "disclaimer": DISCLAIMER}
    q2 = sl2.eval_quarterly_r2(it)
    qf = sl2.quarterly_family(it, q2)
    keep_q, bench_q, n_q = qf["keep_q"], it["bench"], len(it["signal_qs"])
    q_ids, q_cols = list(qf["q_ids"]), list(qf["q_cols"])
    # 補登的季頻 ±20% 擾動（第二輪 7 組、首輪 21 組）：只進有效試驗數，不重新檢定
    for s in (*sl.R2_QUARTERLY, *sl.R2_ANNUAL):
        for sc in PERTURB_SCALES:
            q_ids.append(f"{s}@x{sc:g}")
            q_cols.append(sl2._fill_after_start(sl2._excess_col(list(q2["net"][s][sc]), bench_q, keep_q)))
    for s in sl.NAMED_ORDER:
        st0 = it["named_starts"][s]
        for sc in PERTURB_SCALES:
            ser = [it["named_net_by_scale"][s][sc][i] if i >= st0 else None for i in range(n_q)]
            q_ids.append(f"{s}@x{sc:g}")
            q_cols.append(sl2._fill_after_start(sl2._excess_col(ser, bench_q, keep_q)))
    neff_q = effective_number_of_trials(q_cols)

    prep = sl2.monthly_prepare(store, it["base"], liq_min_k=liq_min_k, log=log)
    if not prep.get("ready"):
        return {"ready": False, "error": prep.get("error"), "disclaimer": DISCLAIMER}
    old = sl2.eval_monthly(store, it["base"], liq_min_k=liq_min_k, log=lambda *_a: None, prep=prep)
    mx = eval_monthly_fx(prep, old, log=log)
    labels, bench, bench2, m0, sched = mx["labels"], mx["bench"], mx["bench2"], mx["start"], mx["sched"]
    n_m = len(labels)
    ms = slice(m0, n_m)
    keep_m = [i for i in range(n_m) if bench[i] is not None and i >= m0]

    def _col(net: list[float | None], b: list[float | None] = bench) -> list[float | None]:
        return sl2._fill_after_start(sl2._excess_col(net, b, keep_m))

    net_fx: dict[str, dict[float, list[float | None]]] = {s: {sc: mx["sims"][s][sc]["net"] for sc in WF_PARAM_SCALES}
                                                          for s in FX_STOCK}
    net_fx[FX_TIMING] = {sc: mx["timing"][sc]["net"] for sc in WF_PARAM_SCALES}
    cnt_fx: dict[str, dict[float, list[int]]] = {s: {sc: mx["sims"][s][sc]["n_held"] for sc in WF_PARAM_SCALES}
                                                 for s in FX_STOCK}
    cnt_fx[FX_TIMING] = {sc: mx["timing"][sc]["switches"] for sc in WF_PARAM_SCALES}
    net_old: dict[str, dict[float, list[float | None]]] = {s: {sc: old["sims"][s][sc]["net"] for sc in WF_PARAM_SCALES}
                                                           for s in sl2.MONTHLY_STOCK}
    net_old[sl2.TIMING_ID] = {sc: old["timing"][sc]["net"] for sc in WF_PARAM_SCALES}
    cnt_old: dict[str, list[int]] = {s: old["sims"][s][1.0]["n_held"] for s in sl2.MONTHLY_STOCK}
    cnt_old[sl2.TIMING_ID] = old["timing"][1.0]["switches"]

    m_entry = [pt["entry_day"] for pt in sched[:n_m]]
    m_exit = [pt["entry_day"] for pt in sched[1:n_m + 1]]

    def _rotation(order: tuple[str, ...], nets: dict[str, list[float | None]], cnts: dict[str, list[int]],
                  b: list[float | None]) -> tuple[dict[str, Any], list[float | None]]:
        rn = [[(nets[s][i] if nets[s][i] is not None else 0.0) for i in range(n_m)] for s in order]
        rc = [[(max(1, cnts[s][i]) if nets[s][i] is not None else 0) for i in range(n_m)] for s in order]
        wf = sl.walk_forward_select(rn, rc, b, m_entry, m_exit, start=m0, train=sl2.MONTH_ROT_TRAIN, min_avg_picks=1.0)
        ser: list[float | None] = [None] * n_m
        for i, v in zip(wf["oos_index"], wf["oos_net"], strict=True):
            ser[i] = v
        return wf, ser

    wf_fx, rot_fx = _rotation(FX_ORDER, {s: net_fx[s][1.0] for s in FX_ORDER}, {s: cnt_fx[s][1.0] for s in FX_ORDER}, bench)
    # 第二輪的月頻滾動流程照原樣重算（挑選時用第二輪的基準，缺價月份不進訓練），再放到本輪的共同期間上
    _wf_old, rot_old = _rotation(sl2.MONTHLY_ORDER, {s: net_old[s][1.0] for s in sl2.MONTHLY_ORDER}, cnt_old, old["bench"])

    # ── 月頻族 58 條 ──
    m_ids: list[str] = []
    m_cols: list[list[float | None]] = []
    m_roles: dict[str, str] = {}

    def _add(sid: str, col: list[float | None], role: str) -> None:
        m_ids.append(sid)
        m_cols.append(col)
        m_roles[sid] = role

    for s in FX_ORDER:
        _add(s, _col(net_fx[s][1.0]), "main")
    _add(WF_FLOW_FX, _col(rot_fx), "flow")
    for s in FX_ORDER:
        for sc in PERTURB_SCALES:
            _add(f"{s}@x{sc:g}", _col(net_fx[s][sc]), "perturbation")
    for s in FX_ORDER:
        _add(f"{s}@d1", _col(mx["delay_fx"][s], mx["bench_d"]), "delay_fx")
    for s in sl2.MONTHLY_ORDER:
        _add(f"{s}@d1", _col(mx["delay_orig"][s], mx["bench_d"]), "delay_orig")
    for s in sl2.MONTHLY_ORDER:
        _add(s, _col(net_old[s][1.0]), "round2_original")
    _add(sl2.WF_FLOW_M, _col(rot_old), "round2_original_flow")
    for s in sl2.MONTHLY_ORDER:
        for sc in PERTURB_SCALES:
            _add(f"{s}@x{sc:g}", _col(net_old[s][sc]), "retro_monthly")
    log(f"strategy_lab21：月頻族 {len(m_ids)} 條 x {len(keep_m)} 個月，StepM 自助 {n_boot} 次")
    stepm_m = romano_wolf_stepm(m_cols, labels=m_ids, alpha=ALPHA_MONTHLY, n_boot=n_boot)
    for r in stepm_m["results"]:
        r["role"] = m_roles.get(r["label"])
    stepm_by = {r["label"]: r for r in stepm_m["results"]}
    neff_m = effective_number_of_trials(m_cols)
    n_eff_total = float(neff_q["conservative"]) + float(neff_m["conservative"])
    sr_ann: list[float] = []
    for cols, ppy in ((q_cols, 4.0), (m_cols, 12.0)):
        for col in cols:
            mo = sample_moments(col)
            if mo.get("sharpe") is not None and mo["n"] >= 8:
                sr_ann.append(mo["sharpe"] * math.sqrt(ppy))
    sr_std_ann = statistics.stdev(sr_ann) if len(sr_ann) >= 2 else 0.0

    pbo_ids = [s if sc == 1.0 else f"{s}@x{sc:g}" for s in FX_ORDER for sc in WF_PARAM_SCALES]
    pbo_cols = [_col(net_fx[s][sc]) for s in FX_ORDER for sc in WF_PARAM_SCALES]
    pbo_m = _pbo_matrix(pbo_ids, pbo_cols)

    def _verdict(c1: bool, wf: dict[str, Any], sid: str, dsr: dict[str, Any], placebo_p: float | None) -> dict[str, Any]:
        sm = stepm_by.get(sid) or {}
        checks = {
            "c1_full_sample_excess_positive": bool(c1),
            "c2_rolling_oos_ok": wf.get("status") in sl2.WF_OK_STATUS,
            "c3_stepm_rejected": bool(sm.get("rejected")),
            "c4_dsr_ok": bool(dsr.get("dsr") is not None and dsr["dsr"] >= sl2.DSR_MIN),
            "c5_family_pbo_ok": bool(pbo_m.get("pbo") is not None and pbo_m["pbo"] < sl2.PBO_MAX),
            "c6_placebo_ok": bool(placebo_p is not None and placebo_p <= sl2.PLACEBO_P_MAX),
        }
        return {"checks": checks, "passed": all(checks.values()), "failed": [k for k, v in checks.items() if not v]}

    log("strategy_lab21：安慰劑與逐策略統計")
    rows: list[dict[str, Any]] = []
    w_fx = prep["weights"]["no_etf"]
    for s in FX_ORDER:
        meta = META_FX[s]
        base = meta["base"]
        stats = sl2.period_stats(net_fx[s][1.0][ms], bench[ms], per_year=12.0, labels=labels[ms], bench2=bench2[ms])
        wf = sl2._wfe_monthly({sc: net_fx[s][sc][ms] for sc in WF_PARAM_SCALES}, {sc: cnt_fx[s][sc][ms] for sc in WF_PARAM_SCALES},
                              bench[ms], n_trials=n_trials_total)
        dsr = sl2._dsr_block(sl2._excess_col(net_fx[s][1.0], bench, keep_m), per_year=12.0, n_eff=n_eff_total,
                             sr_std_ann=sr_std_ann)
        row: dict[str, Any] = {"id": s, "base_id": base, "family": "月頻", "name": meta["name"], "hold": "1M",
                               "desc": meta["desc"], "source": meta["source"], "deviation": meta.get("deviation"), **stats}
        if s == FX_TIMING:
            tm = mx["timing"][1.0]
            mc = (mcpt_return_permutation(tm["daily_ret"], tm["daily_pos"], one_way_fee_pct=sl2.ETF_ONE_WAY_COST_PCT,
                                          block_size=20, n_perm=1000) if len(tm["daily_ret"]) >= 60 else {"p_value": None})
            placebo: dict[str, Any] = {"p_value": mc.get("p_value"), "method": "固定部位、區塊置換報酬（MCPT，區塊 20 日）",
                                       "summary": mc.get("summary")}
            row.update({"avg_held": None, "in_market_share": tm["in_market_share"], "switches": sum(tm["switches"][m0:]),
                        "blocked_switches": tm["blocked_switches"], "latest_signal_hold": tm.get("latest_signal")})
        else:
            sim = mx["sims"][s][1.0]
            targets = [dict(w) if w is not None else None for w in w_fx[base][1.0]]
            sched_ms = mx["sched"][m0 : n_m + 1]
            codes_ms = prep["codes"]["no_etf"][ms]
            placebo = sl2._placebo_brief(sl2.feasible_shuffled_label_placebo(
                mx["panel"], sched_ms, targets[ms], codes_ms,
                bench_by_period=bench[ms], stop_pct=meta["stop_pct"], n_perm=n_perm))
            cons_stats = sl2.period_stats(sim["cons"][ms], bench[ms], per_year=12.0)
            held = [n for n, v in zip(sim["n_held"][ms], sim["net"][ms], strict=True) if v is not None]
            fz = sim["feasibility"]
            row.update({"avg_held": round(statistics.fmean(held), 1) if held else None,
                        "avg_turnover_pct": round(statistics.fmean(sim["turnover"][ms]) * 100.0, 1),
                        "avg_cost_pct_per_month": round(statistics.fmean(sim["cost_pct"][ms]), 3),
                        "full_cost_ann_excess_pct": cons_stats["ann_excess_pct"],
                        "stale_exits": sim["stale_exits"], "stop_exits": sim["stop_exits"],
                        "feasibility": {**fz, "blocked_up_share_of_buy_orders_pct": (
                            round(fz["blocked_up"] / fz["buy_orders"] * 100.0, 1) if fz["buy_orders"] else None),
                            "blocked_weight_share_pct": (round(fz["blocked_weight"] / fz["target_weight"] * 100.0, 1)
                                                         if fz["target_weight"] else None)},
                        "latest_picks": sorted(sim["weights"][n_m - 1])})
        row.update({"walk_forward_vs_0050": sl2._wf_brief(wf), "stepm": stepm_by.get(s), "deflated_sharpe": dsr,
                    "placebo": placebo, "t_ge_3": bool(stats.get("t_stat") is not None and stats["t_stat"] >= 3.0),
                    "extra": extra_stats(net_fx[s][1.0][ms], bench[ms], bench2[ms], labels[ms]),
                    "verdict": _verdict(bool(stats.get("beats_0050")), wf, s, dsr, placebo.get("p_value"))})
        # 對照：原口徑（第二輪的基準，重現舊報告）、原口徑放到本輪基準、延後一天（新口徑／原口徑）
        o_net = net_old[base][1.0]
        row["compare"] = {
            "original_round2_basis": _brief(sl2.period_stats(o_net[ms], old["bench"][ms], per_year=12.0, bench2=old["bench2"][ms])),
            "original_on_new_bench": _brief(sl2.period_stats(o_net[ms], bench[ms], per_year=12.0, bench2=bench2[ms])),
            "delay1_fx": _brief(sl2.period_stats(mx["delay_fx"][s][ms], mx["bench_d"][ms], per_year=12.0, bench2=mx["bench2_d"][ms])),
            "delay1_original": _brief(sl2.period_stats(mx["delay_orig"][base][ms], mx["bench_d"][ms], per_year=12.0,
                                                       bench2=mx["bench2_d"][ms])),
            "delay1_original_review_basis": _brief(sl2.period_stats(mx["delay_orig"][base][ms], mx["bench_d_nofb"][ms],
                                                                    per_year=12.0, bench2=mx["bench2_d_nofb"][ms])),
        }
        rows.append(row)

    idx = wf_fx["oos_index"]
    flow_st = sl2.period_stats([rot_fx[i] for i in idx], [bench[i] for i in idx], per_year=12.0,
                               labels=[labels[i] for i in idx], bench2=[bench2[i] for i in idx])
    counts: dict[str, int] = {}
    for c in wf_fx["chosen"]:
        nm = META_FX[FX_ORDER[c["cfg_index"]]]["name"]
        counts[nm] = counts.get(nm, 0) + 1
    flow = {"id": WF_FLOW_FX, **flow_st, "stepm": stepm_by.get(WF_FLOW_FX),
            "most_chosen": sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]}

    passed = [r for r in rows if r["verdict"]["passed"]]
    res: dict[str, Any] = {
        "ready": True,
        "round": ROUND_ID,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "prereg": {**reg, "criteria": PREREG_CRITERIA, "exec_rule": list(EXEC_RULE),
                   "known_before_registration": list(KNOWN_BEFORE_REGISTRATION)},
        "params": {"liq_min_k": liq_min_k, "n_boot": n_boot, "n_perm": n_perm, "alpha_monthly": ALPHA_MONTHLY,
                   "n_trials_total": n_trials_total, "round1_trials": len(sl.ledger_items()),
                   "round2_trials": len(sl2.ledger_items_r2()), "round21_trials": n_r21,
                   "pbo_tie": PBO_TIE, "pbo_metric": PBO_METRIC},
        "data_fingerprint": sl._fingerprint(store),
        "monthly": {"n_months": len(keep_m), "first": labels[keep_m[0]], "last": labels[keep_m[-1]], "rows": rows,
                    "n_columns": len(m_ids), "avg_universe": round(statistics.fmean(mx["universe_n"][m0:]), 0),
                    "bench_stale_months": mx["bench_stale"], "bench2_stale_months": mx["bench2_stale"],
                    "round2_months": sum(1 for i in range(m0, n_m) if old["bench"][i] is not None)},
        "flow": flow,
        "multiple_testing": {
            "stepm_monthly": stepm_m, "n_eff_quarterly": neff_q, "n_eff_monthly": neff_m, "n_eff_total": round(n_eff_total, 2),
            "sharpe_std_ann_across_trials": round(sr_std_ann, 4), "n_sharpe_trials": len(sr_ann),
            "pbo_monthly": pbo_m, "quarterly_columns": len(q_ids),
        },
        "reproduction_check": _reproduction_check(old, labels, m0, sl._fingerprint(store), old_report_json),
        "passed_ids": [r["id"] for r in passed],
        "limitations": [
            ("只有收盤價，沒有最高最低價與委買委賣：「收盤漲跌幅達門檻」是「收盤鎖漲停／鎖跌停」的近似。盤中鎖住但收盤打開的買得到，"
             "收盤才拉上漲停、實際仍有賣單的會被當成買不到；兩種誤差都存在，方向不確定。"),
            ("還原係數缺漏或被合理範圍檢查擋下的除權息、減資日，會被當成漲跌停（多擋不少擋）。新上市櫃前 5 個交易日沒有漲跌幅限制，"
             "但母體要求至少 20 個交易日的資料，不受影響。正 2 的漲跌幅上限 20% 是依本機還原日報酬極值推定，官方條文未逐字核對。"),
            "買不到的權重留現金、不順延：實際操作可以隔天再買，結果會介於本口徑與「延後一天」之間；兩者都列在對照表。",
            ("候選策略來自已公開的回測（FinLab 等），期間與本實證高度重疊；來源方試過多少版本無從得知，"
             "所以帳本的試驗數與有效試驗數低估了真正的試驗數。"),
            "M10 月頻版、N1、N2 都是「月營收創新高」同一個訊號家族，而且是在首輪知道這個訊號有效之後才加進來的，不算獨立假設。",
            ("事前登記鎖住規則、通過標準與程式檔雜湊，但登記時已經知道原口徑的結果與複審的敏感度重算（見登記檔的 known_before_registration），"
             "不是盲測。登記與執行是同一個 agent；見證方式是登記後先 commit 並 push 再跑真實資料。"),
            "月頻策略持股 10 到 40 檔，沒有估算策略容量；滑價單邊 0.05% 對小型動能股偏樂觀。",
            "月營收表沒有公告日期欄位，無法確認是否為事後修正值。產業分類用目前的分類，金融業排除有輕微的事後資訊。",
            "季頻族本輪沒有新策略，不重新檢定；補登的 ±20% 擾動 56 條只用來估有效試驗數。",
        ],
        "disclaimer": DISCLAIMER,
    }
    res["conclusions"] = build_conclusions(res)
    return res


def _reproduction_check(old: dict[str, Any], labels: list[str], m0: int, fingerprint: str, old_json: Path | None
                        ) -> dict[str, Any]:
    """原口徑用同一支程式重算，和第二輪報告的數字逐項比（確認引擎重構沒有改到原口徑）。"""
    path = old_json if old_json is not None else REPORT_DIR / "strategy_lab_r2_20261129.json"
    if not path.exists():
        return {"checked": False, "note": "找不到第二輪報告的 JSON，未比對。"}
    rep = json.loads(path.read_text(encoding="utf-8"))
    by = {r["id"]: r for r in rep["monthly"]["rows"]}
    n_m = len(labels)
    ms = slice(m0, n_m)
    out: list[dict[str, Any]] = []
    for s in sl2.MONTHLY_ORDER:
        net = old["timing"][1.0]["net"] if s == sl2.TIMING_ID else old["sims"][s][1.0]["net"]
        st = sl2.period_stats(net[ms], old["bench"][ms], per_year=12.0, bench2=old["bench2"][ms])
        r = by.get(s) or {}
        now = (st["ann_net_pct"], st["ann_excess_pct"], st["t_stat"], (st.get("vs_00631l") or {}).get("ann_excess_pct"))
        was = (r.get("ann_net_pct"), r.get("ann_excess_pct"), r.get("t_stat"), (r.get("vs_00631l") or {}).get("ann_excess_pct"))
        out.append({"id": s, "now": now, "report": was, "same": now == was})
    return {"checked": True, "same_fingerprint": rep.get("data_fingerprint") == fingerprint,
            "report_fingerprint": rep.get("data_fingerprint"), "all_same": all(x["same"] for x in out), "rows": out,
            "basis": "年化扣費、對 0050 年化超額、t 值、對正 2 年化超額"}


# ── 四、結論與報告 ───────────────────────────────────────────────────────────

def build_conclusions(res: dict[str, Any]) -> list[str]:
    rows = res["monthly"]["rows"]
    mt = res["multiple_testing"]
    beat = [r for r in rows if r.get("beats_0050")]
    beat2 = [r for r in rows if r.get("beats_00631l")]
    passed = [r for r in rows if r["verdict"]["passed"]]
    out = [
        f"成交可行性口徑的 7 組月頻策略中，扣費後年化報酬高於同期含息 0050 的有 {len(beat)} 組"
        + (f"（{'、'.join(r['name'] for r in beat)}）" if beat else "")
        + f"；高於同期正 2 的有 {len(beat2)} 組" + (f"（{'、'.join(r['name'] for r in beat2)}）" if beat2 else "") + "。"
    ]
    ts = [(r["t_stat"], r["name"]) for r in rows if r.get("t_stat") is not None]
    if ts:
        t_max, n_max = max(ts)
        out.append(f"對 0050 超額的 t 值最高是 {t_max}（{n_max}）；7 組裡 t 值 >= 2 的有 {sum(1 for t, _n in ts if t >= 2.0)} 組。")
    sm = mt["stepm_monthly"]
    main_rej = [r["label"] for r in sm["results"] if r.get("role") == "main" and r["rejected"]]
    out.append(
        f"多重比較：月頻族 {sm['n_hypotheses']} 條序列的 StepM（自助 {res['params']['n_boot']} 次、整族錯誤率 {res['params']['alpha_monthly']}）"
        f"共拒絕 {sm['n_rejected']} 條，其中本輪主口徑 {len(main_rej)} 條；"
        f"月頻 PBO {sl2._fmt(mt['pbo_monthly'].get('pbo'))}（正中間算半次；算進後半 {sl2._fmt(mt['pbo_monthly'].get('pbo_le'))}、"
        f"不算 {sl2._fmt(mt['pbo_monthly'].get('pbo_lt'))}）；有效獨立試驗數約 {mt['n_eff_total']}（帳本累計 {res['params']['n_trials_total']} 組）。"
    )
    if passed:
        out.append("事前登記的 6 項標準全部通過的有：" + "、".join(r["name"] for r in passed) + "。")
    else:
        near = sorted(rows, key=lambda r: (len(r["verdict"]["failed"]), -(r.get("ann_excess_pct") or -1e9)))[:3]
        out.append("事前登記的 6 項標準沒有任何一組全部通過，不開路線 C v2 紙上帳本；最接近的是 "
                   + "；".join(f"{r['name']}（未過：{'、'.join(sl2.CHECK_LABELS[k] for k in r['verdict']['failed'])}）" for r in near) + "。")
    rc = res.get("reproduction_check") or {}
    if rc.get("checked"):
        out.append("原口徑用同一支程式重算，" + ("與第二輪報告的 7 組數字逐項相同" if rc["all_same"] else "與第二輪報告有出入（見 JSON 的 reproduction_check）")
                   + ("。" if rc.get("same_fingerprint") else "（資料指紋與第二輪報告不同）。"))
    w = res["flow"]
    if w.get("n_periods"):
        out.append(f"月頻滾動挑選（每月從 7 組挑過去 12 個月最好的）的樣本外成績：{w['first_period']}～{w['last_period']} 共 {w['n_periods']} 期，"
                   f"年化 {w['ann_net_pct']}%，同期含息 0050 {w['ann_0050_pct']}%（年化超額 {w['ann_excess_pct']}%）。")
    return out


F = sl2._fmt
CMP_KEYS = (("original_round2_basis", "原口徑（第二輪報告的算法）"), ("delay1_fx", "新口徑延後一天"),
            ("delay1_original", "原口徑延後一天"))


def format_markdown(res: dict[str, Any]) -> str:
    if not res.get("ready"):
        return f"# 策略實證第 2.1 輪\n\n無法執行：{res.get('error')}\n\n{DISCLAIMER}\n"
    p, mt, pre, m = res["params"], res["multiple_testing"], res["prereg"], res["monthly"]
    rows = m["rows"]
    lines = [
        "# 策略實證第 2.1 輪：月頻策略改用成交可行性口徑（對含息 0050 與正 2）",
        "",
        f"- 產生時間：{res['generated_at']}；資料指紋：{res['data_fingerprint']}",
        (f"- 事前登記：雜湊 {pre['prereg_hash'][:12]}" + (f"，登記檔 {Path(pre['prereg_file']).name}" if pre.get("prereg_file") else "")
         + (f"，登記時間 {pre.get('registered_at')}；帳本裡本輪共登記 {pre.get('registrations_in_ledger')} 次"
            f"（{'、'.join(str(x) for x in pre.get('all_registration_times') or [])}）。" if pre.get("recorded")
            else "。這次執行沒有查登記（--no-ledger），數字不能當作事前登記的結果。")),
        "- 登記鎖住的程式檔雜湊（前 12 碼）：" + "、".join(f"{k} {v[:12]}" for k, v in pre["code_files"].items()) + "。",
        (f"- 試驗數：首輪 {p['round1_trials']} 組 + 第二輪 {p['round2_trials']} 組 + 本輪 {p['round21_trials']} 組"
         f"（含補登的 ±20% 擾動）；帳本累計 {p['n_trials_total']} 組。"),
        (f"- 月頻：{m['first']}～{m['last']} 共 {m['n_months']} 個月（第二輪是 {m['round2_months']} 個月）、{m['n_columns']} 條序列進多重比較"
         f"（母體平均 {m['avg_universe']:g} 檔）。基準用到過期收盤的月份：0050 {('、'.join(m['bench_stale_months']) or '無')}；"
         f"正 2 {('、'.join(m['bench2_stale_months']) or '無')}。"),
        "",
        "## 結論",
        "",
    ]
    lines += [f"- {c}" for c in res["conclusions"]]
    lines += ["", "## 主表：成交可行性口徑 7 組（事前登記的主口徑）", "", *sl2.TABLE_HEAD]
    lines += [sl2._row_line(r, period_key="period") for r in rows]
    lines += ["", "## 三種口徑對照（年化扣費 / 對 0050 年化超額 / t 值 / 對正 2 年化超額）", "",
              "| 策略 | 新口徑（主表） | " + " | ".join(lbl for _k, lbl in CMP_KEYS) + " |", "|---|---|---|---|---|"]

    def _cell(b: dict[str, Any]) -> str:
        return (f"{F(b.get('ann_net_pct'), '%')} / {F(b.get('ann_excess_pct'), '%')} / {F(b.get('t_stat'))} / "
                f"{F(b.get('vs_00631l_ann_excess_pct'), '%')}")

    for r in rows:
        main = {"ann_net_pct": r.get("ann_net_pct"), "ann_excess_pct": r.get("ann_excess_pct"), "t_stat": r.get("t_stat"),
                "vs_00631l_ann_excess_pct": (r.get("vs_00631l") or {}).get("ann_excess_pct")}
        lines.append(f"| {r['name']} | {_cell(main)} | " + " | ".join(_cell(r["compare"][k]) for k, _l in CMP_KEYS) + " |")
    lines += ["", "- 原口徑那一欄用第二輪的算法（基準缺價的月份整期剔除），用來確認和舊報告相同；其餘三欄的基準缺價都用之前最後一筆收盤。",
              "- 延後一天：訊號日不變，進出場都往後一個交易日；正 2 擇時是訊號後第二個交易日收盤成交。",
              "", "## 成交可行性統計", ""]
    for r in rows:
        if r["id"] == FX_TIMING:
            lines.append(f"- {r['name']}：持有正 2 的天數佔 {F(r.get('in_market_share'))}，共切換 {F(r.get('switches'))} 次，"
                         f"因正 2 漲跌停或沒有成交而延後的切換 {F(r.get('blocked_switches'))} 次。")
            continue
        fz = r["feasibility"]
        lines.append(
            f"- {r['name']}：買單 {fz['buy_orders']} 筆，成交日收盤漲停買不到 {fz['blocked_up']} 筆"
            f"（{F(fz['blocked_up_share_of_buy_orders_pct'], '%')}），當天沒有成交 {fz['blocked_none']} 筆；買不到的權重佔目標權重 "
            f"{F(fz['blocked_weight_share_pct'], '%')}。賣不掉順延 {fz['deferred_sells']} 筆（期內賣掉 {fz['deferred_sold']} 筆），"
            f"停損賣出 {fz['stop_exits']} 筆（觸發後到期末還沒賣掉 {fz['stop_unsold']} 筆），期末用到過期收盤 {fz['stale_exits']} 筆，"
            f"現金不足等比例縮小買進的期數 {fz['scaled_periods']}。平均持有 {F(r.get('avg_held'))} 檔、每月換手 {F(r.get('avg_turnover_pct'), '%')}、"
            f"每月成本 {F(r.get('avg_cost_pct_per_month'), '%')}；每月照扣完整 0.685% 的保守口徑年化超額 {F(r.get('full_cost_ann_excess_pct'), '%')}。")
    lines += ["", "## 前後半與集中度", "",
              "| 策略 | 前半年化超額 | 後半年化超額 | 贏 0050 的年數 | 全期 t 值 | 拿掉超額最大 3 個月後的 t 值 | 超額最大的 3 個月 |",
              "|---|---|---|---|---|---|---|"]
    for r in rows:
        e = r["extra"]
        lines.append(f"| {r['name']} | {F(r.get('first_half_ann_excess_pct'), '%')} | {F(r.get('second_half_ann_excess_pct'), '%')} | "
                     f"{e['years_beating_0050']} / {e['n_years']} | {F(r.get('t_stat'))} | {F(e.get('t_stat_ex_top3'))} | "
                     + "、".join(f"{x['month']}（{x['excess_pp']:+g}）" for x in e["top3_excess_months"]) + " |")
    years = [y["year"] for y in rows[0]["extra"]["by_year"]]
    b_by = {y["year"]: y for y in rows[0]["extra"]["by_year"]}
    lines += ["", "## 分年報酬（扣費後，%；括號內是當年進統計的月數）", "",
              "| 年 | 含息 0050 | 正 2 | " + " | ".join(r["name"].replace("（成交可行性口徑）", "") for r in rows) + " |",
              "|---|---|---|" + "---|" * len(rows)]
    for y in years:
        cells = []
        for r in rows:
            yy = next((v for v in r["extra"]["by_year"] if v["year"] == y), None)
            cells.append(F(yy["net_pct"]) if (yy and yy["months"] == b_by[y]["months"]) else "—")  # 月份不齊的年度不列
        b2 = b_by[y].get("b00631l_pct")
        lines.append(f"| {y}（{b_by[y]['months']}） | {F(b_by[y]['b0050_pct'])} | {F(b2)} | " + " | ".join(cells) + " |")
    lines += ["", "- 正 2 自 2014-10-31 掛牌：掛牌前與當年月份不齊的年度，正 2 與正 2 擇時兩欄都不列（以 — 表示）。"]
    sm = mt["stepm_monthly"]
    main_res = [x for x in sm["results"] if x.get("role") == "main"]
    lines += [
        "", "## 多重比較與過擬合診斷", "",
        f"- 月頻 StepM：{sm['summary']} 單步臨界 t 值 {F(sm.get('single_step_critical_t'))}。本輪主口徑 7 組："
        + "；".join(f"{x['label']}（t {x['t_stat']}、調整後 p {x['p_adjusted']}）" for x in main_res) + "。",
        "- 月頻族 t 值最高的 8 條（含對照與敏感度）："
        + "；".join(f"{x['label']}［{x.get('role')}］（t {x['t_stat']}、調整後 p {x['p_adjusted']}、{'拒絕' if x['rejected'] else '未拒絕'}）"
                   for x in sm["results"][:8]) + "。",
        (f"- 有效試驗數：季頻 {mt['n_eff_quarterly']['conservative']}（{mt['n_eff_quarterly']['n_trials']} 條、平均相關 "
         f"{F(mt['n_eff_quarterly']['avg_corr'])}）、月頻 {mt['n_eff_monthly']['conservative']}（{mt['n_eff_monthly']['n_trials']} 條、平均相關 "
         f"{F(mt['n_eff_monthly']['avg_corr'])}），合計 {mt['n_eff_total']}；年化夏普的橫斷面標準差 {mt['sharpe_std_ann_across_trials']}。"),
        (f"- PBO（月頻 21 組設定、夏普、正中間算半次）：{F(mt['pbo_monthly'].get('pbo'))}；算進後半 {F(mt['pbo_monthly'].get('pbo_le'))}、"
         f"不算 {F(mt['pbo_monthly'].get('pbo_lt'))}；正中間的組合 {F(mt['pbo_monthly'].get('n_ties_at_median'))} 個。"
         f"{mt['pbo_monthly'].get('summary') or mt['pbo_monthly'].get('error') or ''}"
         + (f" 沒有納入：{'、'.join(mt['pbo_monthly'].get('excluded') or [])}。" if mt["pbo_monthly"].get("excluded") else "")),
        "- 安慰劑：" + "；".join(
            f"{r['name']} p {F((r['placebo'] or {}).get('p_value'))}"
            + (f"（隨機選股平均超額為正的比例 {F((r['placebo'] or {}).get('placebo_beats_0050_share'))}）" if r["id"] != FX_TIMING else "")
            for r in rows) + "。",
        "", "## 滾動挑選流程（樣本外串接）", "",
    ]
    w = res["flow"]
    v2 = w.get("vs_00631l") or {}
    lines.append(
        f"- 月頻：每月從 7 組成交可行性口徑的策略挑過去 12 個月最好的一組：{F(w.get('first_period'))}～{F(w.get('last_period'))}"
        f"（{F(w.get('n_periods'))} 期）年化 {F(w.get('ann_net_pct'), '%')}，含息 0050 {F(w.get('ann_0050_pct'), '%')}，"
        f"年化超額 {F(w.get('ann_excess_pct'), '%')}（單尾 p {F(w.get('p_one_sided'))}、StepM 調整後 p {F((w.get('stepm') or {}).get('p_adjusted'))}）；"
        f"對正 2 年化超額 {F(v2.get('ann_excess_pct'), '%')}；最常被選中："
        + ("；".join(f"{k}（{v} 期）" for k, v in w.get("most_chosen") or []) or "—") + "。")
    c = pre["criteria"]
    lines += ["", "## 事前登記的通過標準（看到本輪結果前寫進試驗帳本）", "", f"- {c['pass_rule']}。"]
    lines += [f"- {c[k]}。" for k in ("c1_full_sample", "c2_rolling_oos", "c3_stepm", "c4_deflated_sharpe", "c5_pbo", "c6_placebo")]
    lines += [f"- 另外列出但不當門檻：{c['also_reported_not_gating']}。", "", "和第二輪標準不同的地方與理由：", ""]
    lines += [f"- {x}" for x in c["changes_vs_round2"]]
    lines += ["", "登記當下已經知道的事：", ""] + [f"- {x}" for x in pre["known_before_registration"]]
    lines += ["", "## 執行規則（成交可行性口徑）", ""] + [f"- {x}" for x in pre["exec_rule"]]
    lines += ["", "## 規則、出處與偏離來源之處", ""]
    for r in rows:
        lines.append(f"- {r['name']}（{r['id']}，原 ID {r['base_id']}）：{r['desc']}。出處：{r['source']}"
                     + (f"。與來源不同之處：{r['deviation']}" if r.get("deviation") else "") + "。")
    rc = res.get("reproduction_check") or {}
    lines += ["", "## 原口徑重現檢查", ""]
    if rc.get("checked"):
        lines.append(f"- 第二輪報告的資料指紋 {rc.get('report_fingerprint')}，" + ("與這次相同" if rc.get("same_fingerprint") else "與這次不同") + "。"
                     f"比對項目：{rc['basis']}。")
        for x in rc["rows"]:
            lines.append(f"- {x['id']}：這次 {x['now']}，第二輪報告 {x['report']}，{'相同' if x['same'] else '不同'}。")
    else:
        lines.append(f"- {rc.get('note')}")
    lines += ["", "## 限制", ""] + [f"- {x}" for x in res["limitations"]]
    lines += ["", res["disclaimer"], ""]
    return "\n".join(lines)


def _atomic_write_text_v32(path: Path, text: str) -> None:
    import os as _os
    import tempfile as _tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = None
    try:
        with _tempfile.NamedTemporaryFile(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp", delete=False) as tf:
            tmp_name = tf.name
            tf.write(text.encode("utf-8"))
            tf.flush()
            _os.fsync(tf.fileno())
        _os.replace(tmp_name, path)
    finally:
        if tmp_name and _os.path.exists(tmp_name):
            try:
                _os.unlink(tmp_name)
            except OSError:
                pass

def write_report(res: dict[str, Any], out_dir: Path = REPORT_DIR) -> dict[str, str]:
    """報告寫成新檔名（strategy_lab_r21_日期），不覆蓋第二輪的報告；同一天重跑才會覆蓋本輪自己的檔。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.date.today().strftime("%Y%m%d")
    md = out_dir / f"strategy_lab_r21_{stamp}.md"
    js = out_dir / f"strategy_lab_r21_{stamp}.json"
    _atomic_write_text_v32(md, format_markdown(res))
    _atomic_write_text_v32(js, json.dumps(res, ensure_ascii=False, indent=1, default=str))
    return {"markdown": str(md), "json": str(js)}


# ── 五、紙上帳本（路線 C v2）用的規格與即時選股 ─────────────────────────────

def live_picks_fx(store: Store | None = None, *, strategies: tuple[str, ...] = FX_ORDER) -> dict[str, Any]:
    """成交可行性口徑的最新一期目標權重（策略 ID 是 _fx 版）；回傳值帶 context（面板與排程）給紙上帳本估值用。"""
    bad = [s for s in strategies if s not in META_FX]
    if bad:
        raise ValueError(f"不是第 2.1 輪的月頻策略：{bad}")
    base_ids = tuple(META_FX[s]["base"] for s in strategies)
    out = sl2.live_picks_monthly(store, strategies=base_ids, exclude_etf=True, feasible_timing=True, with_context=True)
    if out.get("ready"):
        out["picks"] = {fx_id(b): v for b, v in out["picks"].items()}
    return out


def route_c_v2_spec(strategy_ids: list[str], *, source_report: str, frozen_at: str | None = None) -> dict[str, Any]:
    """通過事前登記標準的策略要開路線 C v2 紙上帳本時用的凍結規格（月頻、成交可行性口徑）。"""
    bad = [s for s in strategy_ids if s not in META_FX]
    if bad or not strategy_ids:
        raise ValueError(f"只有第 2.1 輪的月頻策略可以開 v2 帳本：{bad}")
    spec: dict[str, Any] = {
        "spec_id": "C_strategy_lab_v2",
        "frozen_at": frozen_at or dt.date.today().isoformat(),
        "strategies": list(strategy_ids),
        "benchmarks": ["0050", "00631L"],
        "liq_min_k": sl.LIQ_MIN_VALUE_K,
        "hold": "1M",
        "exec_model": "feasible_v1",
        "stop_pct": {s: META_FX[s]["stop_pct"] for s in strategy_ids if META_FX[s]["stop_pct"]},
        "timing_ids": [s for s in strategy_ids if s == FX_TIMING],
        "picks_module": "holdings.strategy_lab21:live_picks_fx",
        "source_report": source_report,
    }
    spec["rules_hash"] = params_hash({
        **{k: v for k, v in spec.items() if k != "source_report"},
        **{s: META_FX[s]["desc"] for s in strategy_ids},
        "exec_rule": list(EXEC_RULE),
    })
    return spec


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="策略實證第 2.1 輪（月頻成交可行性口徑，重新事前登記）")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--run", action="store_true", help="跑第 2.1 輪（登記過且程式檔雜湊相符才會算）")
    g.add_argument("--register", action="store_true", help="只做事前登記，不計算")
    ap.add_argument("--no-ledger", action="store_true", help="不查登記、不記試驗帳本（離線檢查用）")
    a = ap.parse_args(argv)
    if a.register:
        store = Store(readonly=True)
        out = register_round21(trial_ledger=default_ledger_path(), data_fingerprint=sl._fingerprint(store),
                               prereg_dir=REPORT_DIR)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    res = run_round21(trial_ledger=None if a.no_ledger else default_ledger_path(), record=not a.no_ledger)
    if not res.get("ready"):
        print(res.get("error"), file=sys.stderr)
        return 1
    paths = write_report(res)
    print("\n".join(res["conclusions"]))
    print(json.dumps(paths, ensure_ascii=False))
    return 0


__all__ = ["EXEC_RULE", "META_FX", "PREREG_CRITERIA", "live_picks_fx", "register_round21", "route_c_v2_spec", "run_round21"]

if __name__ == "__main__":
    sys.exit(main())
