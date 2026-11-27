"""路線 B1（S5c 凍結規格＋官方處置股濾網）前向紙上模擬追蹤器（純本地 Mock，嚴禁實盤下單）。

背景（2026-11-25 跨家紅隊驗收 REDTEAM_B1.md 後定案）：
- B1 歷史回測（2020-01～2026-11）因嘗試逾 200 組變體，多重檢定後超額顯著性不足，降級為「觀察」。
- 解決多重檢定的唯一方法，是以完全未經回測的未來樣本外資料做前向紙上追蹤（目標 6 個月：2026-12 ～ 2027-05）。
- 選用 S5c 作為凍結規格的原因：S5c 不排除任何產業，完全免疫「事後產業別回填」偏差；並補齊原回測漏實作的官方處置股濾網。

凍結規格（B1_S5c_Frozen_v1，鎖定 SHA-256 指紋不可更動）：
- 母體：上市櫃 4 碼普通股（排除 91xx TDR、排除訊號日 T_sig 或成交日 T_exec 處於官方處置期間之個股；不排除任何產業）。
- 流動性硬濾網：ADV_est >= 3,000 萬、T_sig 當日成交額 >= 500 萬、T_sig 收盤 >= 15 元。
- 四項硬門檻：近 3M 合計營收年增 > 0、修正當月年增 > 0（2 月取累計年增、1 月取 3M 年增）、
  前一個完整曆月三大法人或投信淨買超 > 0、近 3M 還原動能 > 0。
- 評分公式（僅於合格母體內算橫截面 0–1 百分位）：
  RevComp   = 0.30*r(yoy_3m) + 0.25*r(yoy_3m_accel) + 0.25*r(rev_sue) + 0.20*r(rev_ratio_12m)
  InstiComp = 0.35*r(insti_flow_1m) + 0.25*r(insti_flow_3m) + 0.25*r(trust_flow_1m) + 0.15*r(insti_streak_3m)
  MomComp   = 0.50*r(mom_3m) + 0.50*r(mom_6m)
  S5c_Score = 0.40*RevComp + 0.40*InstiComp + 0.20*MomComp
- 換股緩衝與成交防呆：目標 15 檔等權重（單檔上限 1/15，不足留現金），既有持股掉出前 35 名或進入處置期間才換出；
  T_exec（T_sig + 1 交易日）收盤鎖漲停（>= +9.4% 且 close >= high * 0.999）強制跳過並由下一名遞補；
  既有持股鎖跌停（<= -9.4% 且 close <= low * 1.001）強制順延續抱。
- 真實不對稱稅費帳本（紅隊情境 B 基準）：建倉／買入 28.55 bps（手續費 6 折 8.55 + 滑價 20）、
  賣出 58.55 bps（手續費 6 折 8.55 + 證交稅 30 + 滑價 20）。

指令用法（於 private/research/route_b1_monthly/ 執行）：
  python -X utf8 paper_tracker.py init                     # 初始化前向紙上帳本（2026-12 起算 6 期純樣本外）
  python -X utf8 paper_tracker.py sync-month --rev-ym 2026-11 --sig-date 2026-12-10 [--exec-date 2026-12-11]
  python -X utf8 paper_tracker.py signal [--rev-ym 2026-11] # 訊號日盤後產出目標名單、漏斗帳本並掛出待結算單
  python -X utf8 paper_tracker.py settle [--exec-date 2026-12-11] # T+1 收盤結算紙上帳本並更新對 0050 超額
  python -X utf8 paper_tracker.py status                   # 檢視目前淨值、持股、6 期前向進度與證偽燈號
  python -X utf8 paper_tracker.py replay-check --months 12 # 離線重播近 12 期（含官方處置股濾網與情境 B 稅費）

免責聲明：本工具僅為客觀量化研究與本地紙上模擬紀錄（Mock），絕不觸發任何實盤委託，亦不構成任何個別證券之投資建議。
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


def _find_root(start: Path) -> Path:
    """repo 根目錄：往上找含 uanalyze-mcp/holdings 的那一層。

    2026-11-27（審查 F-07）：原本寫死 WORK.parents[2]，只有放在 private/research/route_b1_monthly/ 才對；
    從 repo 內的凍結快照 frozen/route_b1/ 執行會算到 repo 外面，import 直接失敗。找不到時退回原本的算法。
    """
    for p in (start, *start.parents):
        if (p / "uanalyze-mcp" / "holdings").is_dir():
            return p
    return start.parents[2]


WORK = Path(__file__).resolve().parent  # 程式所在目錄：兄弟模組與程式指紋用
ROOT = _find_root(WORK)
# 資料（b1_data.db、帳本）固定放在 private/ 底下，不跟著程式所在目錄走：從凍結快照執行時讀寫的仍是同一份
DATA_HOME = ROOT / "private" / "research" / "route_b1_monthly"
DB_PATH = DATA_HOME / "b1_data.db"
MARKET_DB = ROOT / "private" / "data" / "market.db"
REDTEAM_DISPOSAL_CSV = ROOT / "private" / "research" / "route_b1_redteam" / "out" / "disposal_2020_2026.csv"
OFFICIAL_0050_CSV = ROOT / "private" / "research" / "quant_20261124" / "red_team" / "raw" / "official_0050.csv"

LEDGER_DIR = DATA_HOME / "paper_ledger"
if DATA_HOME.is_dir():  # 沒有 private 資料的環境（乾淨 clone、worktree）不要憑空建目錄
    LEDGER_DIR.mkdir(parents=True, exist_ok=True)
DEFAULT_LEDGER_PATH = LEDGER_DIR / "b1_s5c_ledger.json"
DEFAULT_DISPOSAL_CACHE = LEDGER_DIR / "disposal_cache.json"

sys.path.insert(0, str(ROOT / "uanalyze-mcp"))

DISCLAIMER = (
    "※ 客觀免責聲明：本工具與輸出皆屬歷史與前向公開資料之量化研究及本地模擬帳本（PAPER_MOCK_ONLY），"
    "絕不發送真實委託單，亦不構成對任何有價證券之投資建議或獲利保證。"
)

# 凍結規格常數：任何參數變動皆會改變 spec_sha256，確保 6 個月前向驗證期間零偷改
FROZEN_SPEC: dict[str, Any] = {
    "strategy_id": "B1_S5c_Frozen_v1",
    "frozen_on": "2026-11-25",
    "mode": "PAPER_MOCK_ONLY",
    "forward_target_months": 6,
    "forward_start_rev_ym": "2026-11",  # 2026-12-10 公告 2026-11 月營收，為第 1 期純樣本外
    "universe": "TWSE+TPEx 4-digit common stocks (exclude 91xx TDR; no new buys during official disposal period; NO sector exclusion)",
    "adv_min_ntd": 30_000_000.0,
    "money_sig_min_ntd": 5_000_000.0,
    "price_min_ntd": 15.0,
    "exclude_sector_regex": "",
    "disposal_policy": "no_new_buy_only",  # 僅禁新買進處置股；既有持股仍依 K_out=35 緩衝規則運作並加註分盤警示（避免飆股變處置反而被強制砍出）
    "k_in": 15,
    "k_out": 35,
    "strict_close_limit": True,
    "limit_up_ret": 0.094,
    "limit_dn_ret": -0.094,
    "buy_bps": 28.55,   # 手續費 6 折 (8.55 bps) + 單邊滑價 (20 bps)
    "sell_bps": 58.55,  # 手續費 6 折 (8.55 bps) + 證交稅 (30 bps) + 單邊滑價 (20 bps)
    "weights": {
        "rev_comp": 0.40,
        "insti_comp": 0.40,
        "mom_comp": 0.20,
        "rev_sub": {"yoy_3m": 0.30, "yoy_3m_accel": 0.25, "rev_sue": 0.25, "rev_ratio_12m": 0.20},
        "insti_sub": {"insti_flow_1m": 0.35, "insti_flow_3m": 0.25, "trust_flow_1m": 0.25, "insti_streak_3m": 0.15},
        "mom_sub": {"mom_3m": 0.50, "mom_6m": 0.50},
    },
    "kill_switch": {
        "max_cum_underperform_0050_pp": -15.0,
        "max_lock_up_skip_rate_pct": 25.0,
        "max_single_period_dd_gap_pp": 20.0,
    },
}


def spec_fingerprint(spec: dict[str, Any] = FROZEN_SPEC) -> str:
    payload = json.dumps(spec, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


# 程式內容指紋（2026-11-27，A-06）：spec_fingerprint 只雜湊參數 dict，改了計分或結算程式它不會變。
# 這裡把「會影響名單與帳本」的程式檔內容一起雜湊（換行統一成 LF），每次 signal／settle 都寫進帳本。
FROZEN_CODE_FILES: tuple[str, ...] = (
    "paper_tracker.py",
    "b1_monthly_lab.py",
    "b1_audit_and_engine.py",
    "fetch_b1_data.py",
)


def code_fingerprint(base: Path = WORK) -> dict[str, Any]:
    files: dict[str, str | None] = {}
    h_all = hashlib.sha256()
    for name in FROZEN_CODE_FILES:
        p = base / name
        if not p.exists():
            files[name] = None
            h_all.update(f"{name}:MISSING\n".encode())
            continue
        digest = hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
        files[name] = digest
        h_all.update(f"{name}:{digest}\n".encode())
    return {"combined": h_all.hexdigest()[:16], "files": files}


def note_code_fingerprint(ledger: dict[str, Any], when: str | None = None) -> dict[str, Any] | None:
    """把目前的程式指紋記進帳本；跟上次不同就追加一筆 code_changes（回傳那一筆，沒變回傳 None）。"""
    cur = code_fingerprint()
    prev = ledger.get("code_sha256")
    change = None
    if prev and prev != cur["combined"]:
        prev_files = ledger.get("code_files_sha256") or {}
        changed = sorted(k for k, v in cur["files"].items() if prev_files.get(k) != v)
        change = {
            "at": when or dt.datetime.now().isoformat(timespec="seconds"),
            "from": prev,
            "to": cur["combined"],
            "files": changed,
            "after_periods": len(ledger.get("history") or []),
        }
        ledger.setdefault("code_changes", []).append(change)
    ledger["code_sha256"] = cur["combined"]
    ledger["code_files_sha256"] = cur["files"]
    return change


# 相依檔指紋（2026-11-27，審查 F-07 缺陷 3）：上面四支之外，還有會影響名單與結算的共用模組與種子檔。
# 這些檔會隨平常維護合法變動（例如新增一筆還原事件），所以只「記錄」進帳本與每期紀錄，不拿來擋執行。
def _deps_paths() -> dict[str, Path]:
    return {
        "uanalyze-mcp/holdings/sources.py": ROOT / "uanalyze-mcp" / "holdings" / "sources.py",
        "uanalyze-mcp/public_data.py": ROOT / "uanalyze-mcp" / "public_data.py",
        "uanalyze-mcp/holdings/paper_runner.py": ROOT / "uanalyze-mcp" / "holdings" / "paper_runner.py",
        "extra_splits.json": DATA_HOME / "outputs" / "extra_splits.json",
        "disposal_2020_2026.csv": REDTEAM_DISPOSAL_CSV,
    }


def deps_fingerprint(paths: dict[str, Path] | None = None) -> dict[str, Any]:
    files: dict[str, str | None] = {}
    h_all = hashlib.sha256()
    for name, p in (paths or _deps_paths()).items():
        digest = hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest() if p.exists() else None
        files[name] = digest
        h_all.update(f"{name}:{digest or 'MISSING'}\n".encode())
    return {"combined": h_all.hexdigest()[:16], "files": files}


def note_deps_fingerprint(ledger: dict[str, Any], when: str | None = None) -> dict[str, Any] | None:
    """把相依檔指紋記進帳本；跟上次不同就追加一筆 deps_changes（回傳那一筆，沒變回傳 None）。"""
    cur = deps_fingerprint()
    prev = ledger.get("deps_sha256")
    change = None
    if prev and prev != cur["combined"]:
        prev_files = ledger.get("deps_files_sha256") or {}
        change = {
            "at": when or dt.datetime.now().isoformat(timespec="seconds"),
            "from": prev,
            "to": cur["combined"],
            "files": sorted(k for k, v in cur["files"].items() if prev_files.get(k) != v),
            "after_periods": len(ledger.get("history") or []),
        }
        ledger.setdefault("deps_changes", []).append(change)
    ledger["deps_sha256"] = cur["combined"]
    ledger["deps_files_sha256"] = cur["files"]
    return change


def _roc_to_iso(s: str) -> str:
    y, m, d = ("".join(ch for ch in x if ch.isdigit()) for x in s.strip().split("/"))
    return f"{int(y) + 1911:04d}-{int(m):02d}-{int(d):02d}"


def parse_twse_disposal(raw: bytes) -> list[dict[str, str]]:
    """解析 TWSE announcement/punish 官方處置有價證券公告 JSON（純函式，離線可測）。"""
    j = json.loads(raw.decode("utf-8"))
    out: list[dict[str, str]] = []
    for r in j.get("data") or []:
        if len(r) < 8:
            continue
        code = str(r[2]).strip()
        dates = re.findall(r"\d{2,3}/\d{2}/\d{2}", str(r[6]))
        if len(dates) >= 2 and re.fullmatch(r"\d{4}", code):
            out.append({
                "mkt": "sii",
                "code": code,
                "start": _roc_to_iso(dates[0]),
                "end": _roc_to_iso(dates[1]),
                "measure": str(r[7]).strip()[:40],
            })
    return out


def parse_tpex_disposal(raw: bytes) -> list[dict[str, str]]:
    """解析 TPEx bulletin/disposal 官方上櫃處置有價證券公告 JSON（純函式，離線可測）。"""
    j = json.loads(raw.decode("utf-8"))
    tabs = j.get("tables") or []
    data = (tabs[0].get("data") or []) if tabs else []
    out: list[dict[str, str]] = []
    for r in data:
        if len(r) < 8:
            continue
        code = str(r[2]).strip()
        dates = re.findall(r"\d{2,3}/\d{2}/\d{2}", str(r[5]))
        if len(dates) >= 2 and re.fullmatch(r"\d{4}", code):
            out.append({
                "mkt": "otc",
                "code": code,
                "start": _roc_to_iso(dates[0]),
                "end": _roc_to_iso(dates[1]),
                "measure": str(r[7]).strip()[:40],
            })
    return out


def load_disposal_records(
    cache_path: Path = DEFAULT_DISPOSAL_CACHE,
    seed_csv: Path = REDTEAM_DISPOSAL_CSV,
) -> list[dict[str, str]]:
    """載入本機官方處置股公告紀錄（合併紅隊既有 2020–2026 快取與後續增量更新）。"""
    recs: dict[tuple[str, str, str], dict[str, str]] = {}
    if seed_csv.exists():
        df = pd.read_csv(seed_csv, dtype=str).fillna("")
        for r in df.itertuples(index=False):
            key = (str(r.code).strip(), str(r.start).strip(), str(r.end).strip())
            recs[key] = {
                "mkt": str(r.mkt).strip(),
                "code": key[0],
                "start": key[1],
                "end": key[2],
                "measure": str(r.measure).strip(),
            }
    if cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            for item in cached.get("records") or []:
                key = (str(item["code"]), str(item["start"]), str(item["end"]))
                recs[key] = item
        except (OSError, json.JSONDecodeError, KeyError):
            pass
    return sorted(recs.values(), key=lambda x: (x["start"], x["code"]))


def fetch_official_disposals(
    years: list[int],
    cache_path: Path = DEFAULT_DISPOSAL_CACHE,
    http=None,
) -> list[dict[str, str]]:
    """透過 uanalyze-mcp PublicHttp（白名單＋節流）向 TWSE/TPEx 抓取指定年份官方處置股公告並更新快取。"""
    from public_data import PublicHttp

    http = http or PublicHttp()
    existing = {(r["code"], r["start"], r["end"]): r for r in load_disposal_records(cache_path)}
    today_y = dt.date.today().year
    for y in years:
        ttl = 6 * 3600 if y >= today_y else None
        url_sii = f"https://www.twse.com.tw/rwd/zh/announcement/punish?startDate={y}0101&endDate={y}1231&response=json"
        raw_sii, _ = http.fetch(url_sii, ttl=ttl)
        for item in parse_twse_disposal(raw_sii):
            existing[(item["code"], item["start"], item["end"])] = item

        url_otc = f"https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?startDate={y}/01/01&endDate={y}/12/31&response=json"
        raw_otc, _ = http.fetch(url_otc, ttl=ttl)
        for item in parse_tpex_disposal(raw_otc):
            existing[(item["code"], item["start"], item["end"])] = item

    merged = sorted(existing.values(), key=lambda x: (x["start"], x["code"]))
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(
            {"updated_at": dt.datetime.now().isoformat(timespec="seconds"), "count": len(merged), "records": merged},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return merged


def active_disposal_map(records: list[dict[str, str]], check_dates: list[str]) -> dict[str, dict[str, str]]:
    """找出在任一檢查日（如 T_sig 或 T_exec）處於官方處置期間 [start, end] 之個股字典。"""
    dates = [d for d in check_dates if d]
    out: dict[str, dict[str, str]] = {}
    for r in records:
        st, en = r["start"], r["end"]
        if any(st <= d <= en for d in dates):
            out[r["code"]] = r
    return out


def _pct_rank(s: pd.Series) -> pd.Series:
    return s.rank(pct=True, method="average")


def score_s5c_period(
    df_period: pd.DataFrame,
    disposal_map: dict[str, dict[str, str]],
    held_codes: list[str] | None = None,
    spec: dict[str, Any] = FROZEN_SPEC,
) -> dict[str, Any]:
    """對單一期點對點面板執行凍結版 S5c 篩選、處置股濾網與漏斗透明帳本計算（全純函式、零前視）。"""
    held_codes = list(held_codes or [])
    g = df_period.copy()
    g["code"] = g["code"].astype(str).str.strip()
    g = g[~g["code"].str.startswith("91")].reset_index(drop=True)
    n_total = len(g)

    g["is_disposal"] = g["code"].isin(disposal_map)
    g["disposal_detail"] = g["code"].map(lambda c: f"{disposal_map[c]['start']}~{disposal_map[c]['end']} {disposal_map[c]['measure']}" if c in disposal_map else "")

    n_after_disp = int((~g["is_disposal"]).sum())
    n_disp_removed = n_total - n_after_disp

    adv_min = float(spec["adv_min_ntd"])
    money_min = float(spec["money_sig_min_ntd"])
    price_min = float(spec["price_min_ntd"])

    # 先對全流動性合格母體算橫截面評分與名次，使既有持股若恰逢處置期仍可按 K_out=35 緩衝規則判斷續留，
    # 而「新買進候選與備取池」嚴格排除處置股（disposal_policy = no_new_buy_only）。
    liq_only = (g["adv_est"] >= adv_min) & (g["money_sig"] >= money_min) & (g["close_sig"] >= price_min)
    g["elig"] = liq_only
    n_after_liq_all = int(liq_only.sum())
    n_after_liq_nodisp = int((liq_only & (~g["is_disposal"])).sum())

    # ±20% 流動性門檻梯度（符合 AGENTS.md 第二節漏斗透明帳本規範）
    liq_loose = int(((g["adv_est"] >= adv_min * 0.8) & (g["money_sig"] >= money_min * 0.8) & (g["close_sig"] >= price_min) & (~g["is_disposal"])).sum())
    liq_tight = int(((g["adv_est"] >= adv_min * 1.2) & (g["money_sig"] >= money_min * 1.2) & (g["close_sig"] >= price_min) & (~g["is_disposal"])).sum())

    sub = g[g["elig"]].copy()
    if len(sub) < 15:
        return {
            "error": f"合格流動性母體僅 {len(sub)} 檔（< 15），無法計算橫截面百分位",
            "funnel": [],
            "target_portfolio": [],
        }

    # 橫截面百分位排名（與 b1_monthly_lab.py:312-352 逐項完全一致）
    r_y3 = _pct_rank(sub["yoy_3m"])
    r_y3a = _pct_rank(sub["yoy_3m_accel"])
    r_h12 = _pct_rank(sub["rev_ratio_12m"])
    r_sue = _pct_rank(sub["rev_sue"])

    r_if1 = _pct_rank(sub["insti_flow_1m"])
    r_if3 = _pct_rank(sub["insti_flow_3m"])
    r_tf1 = _pct_rank(sub["trust_flow_1m"])
    r_istr = _pct_rank(sub["insti_streak_3m"])

    r_m3 = _pct_rank(sub["mom_3m"])
    r_m6 = _pct_rank(sub["mom_6m"])

    rev_comp = 0.30 * r_y3 + 0.25 * r_y3a + 0.25 * r_sue + 0.20 * r_h12
    insti_comp = 0.35 * r_if1 + 0.25 * r_if3 + 0.25 * r_tf1 + 0.15 * r_istr
    mom_comp = 0.50 * r_m3 + 0.50 * r_m6
    raw_score = 0.40 * rev_comp + 0.40 * insti_comp + 0.20 * mom_comp

    c_y3 = sub["yoy_3m"] > 0
    c_y1 = sub["yoy_1m"] > 0
    c_ins = (sub["insti_lots_1m"] > 0) | (sub["trust_lots_1m"] > 0)
    c_mom = sub["mom_3m"] > 0
    all_gates = c_y3 & c_y1 & c_ins & c_mom

    sub["comp_rev"] = rev_comp
    sub["comp_insti"] = insti_comp
    sub["comp_mom"] = mom_comp
    sub["raw_s5c_score"] = raw_score
    sub["s5c_score"] = raw_score.where(all_gates)
    sub["pass_count"] = c_y3.astype(int) + c_y1.astype(int) + c_ins.astype(int) + c_mom.astype(int)

    ranked_all = sub[sub["s5c_score"].notna()].sort_values("s5c_score", ascending=False).reset_index(drop=True)
    ranked_all["rank"] = np.arange(1, len(ranked_all) + 1)
    rank_map = dict(zip(ranked_all["code"], ranked_all["rank"]))
    ranked_by_code = ranked_all.set_index("code")

    # 紀錄「已通過 S5c 全部門檻、但因在處置期被禁止新買」的候選名單（透明稽核證據）
    held_set = set(held_codes)
    disp_blocked_list = []
    for r in ranked_all[ranked_all["is_disposal"]].itertuples(index=False):
        if r.code not in held_set:
            disp_blocked_list.append({
                "code": r.code,
                "name": getattr(r, "name", ""),
                "rank_if_allowed": int(r.rank),
                "s5c_score": round(float(r.s5c_score), 4),
                "close_sig": round(float(r.close_sig), 2),
                "disposal_detail": r.disposal_detail,
            })

    # 新買進可用排序（嚴格剔除處置股）
    ranked_buyable = ranked_all[~ranked_all["is_disposal"]].reset_index(drop=True)

    k_in = int(spec["k_in"])
    k_out = int(spec["k_out"])

    # 15 進 / 35 出低換手緩衝邏輯（純 T_sig 計畫名單；既有持股不因進處置期強制砍出，但加註分盤警示）
    kept: list[str] = []
    exits: list[dict[str, Any]] = []
    for c in held_codes:
        rk = rank_map.get(c)
        in_disp = c in disposal_map
        if rk is not None and rk <= k_out:
            kept.append(c)
        else:
            note = f"名次掉出前 {k_out} 名（當期名次：{rk or '未通過門檻'}）"
            if in_disp:
                note += f"；注意：目前處於官方處置期間（{disposal_map[c]['start']}~{disposal_map[c]['end']}），須留意分盤撮合滑價"
            exits.append({"code": c, "reason": note, "in_disposal": in_disp})

    if len(kept) > k_in:
        kept = sorted(kept, key=lambda c: rank_map.get(c, 999999))[:k_in]

    target_codes = list(kept)
    target_set = set(target_codes)
    for c in ranked_buyable["code"]:
        if len(target_codes) >= k_in:
            break
        if c not in target_set:
            target_codes.append(c)
            target_set.add(c)

    # 備取遞補池（嚴格不含處置股；萬一 T_exec 有標的鎖漲停跳過，依此順序遞補）
    reserve_codes = [c for c in ranked_buyable["code"].tolist() if c not in target_set][:15]

    def _row_brief(c: str, role: str) -> dict[str, Any]:
        r = ranked_by_code.loc[c]
        return {
            "code": c,
            "name": str(r.get("name", "")),
            "role": role,  # KEEP | NEW_CANDIDATE | RESERVE
            "rank": int(r["rank"]),
            "in_disposal_hold_warning": bool(c in disposal_map),
            "disposal_detail": str(r.get("disposal_detail", "")),
            "s5c_score": round(float(r["s5c_score"]), 4),
            "comp_rev": round(float(r["comp_rev"]), 3),
            "comp_insti": round(float(r["comp_insti"]), 3),
            "comp_mom": round(float(r["comp_mom"]), 3),
            "close_sig": round(float(r["close_sig"]), 2),
            "adv_m_ntd": round(float(r["adv_est"]) / 1e6, 1),
            "yoy_3m_pct": round(float(r["yoy_3m"]), 1) if pd.notna(r["yoy_3m"]) else None,
            "yoy_1m_pct": round(float(r["yoy_1m"]), 1) if pd.notna(r["yoy_1m"]) else None,
            "rev_sue": round(float(r["rev_sue"]), 2) if pd.notna(r["rev_sue"]) else None,
            "insti_lots_1m": round(float(r["insti_lots_1m"]), 0),
            "mom_3m_pct": round(float(r["mom_3m"]) * 100.0, 1) if pd.notna(r["mom_3m"]) else None,
        }

    target_portfolio = [_row_brief(c, "KEEP" if c in kept else "NEW_CANDIDATE") for c in target_codes]
    reserve_pool = [_row_brief(c, "RESERVE") for c in reserve_codes]

    # 差一項遺珠（Near-Misses：非處置合格母體內通過 3/4 硬門檻且 raw_s5c_score 最高前 8 檔）
    near_df = sub[(~sub["is_disposal"]) & (sub["pass_count"] == 3) & sub["raw_s5c_score"].notna()].sort_values("raw_s5c_score", ascending=False).head(8)
    near_misses = []
    for r in near_df.itertuples(index=False):
        failed = []
        if not (pd.notna(r.yoy_3m) and r.yoy_3m > 0):
            failed.append("3M營收年增<=0")
        if not (pd.notna(r.yoy_1m) and r.yoy_1m > 0):
            failed.append("當月修正年增<=0")
        if not ((r.insti_lots_1m > 0) or (r.trust_lots_1m > 0)):
            failed.append("前月法人與投信皆未買超")
        if not (pd.notna(r.mom_3m) and r.mom_3m > 0):
            failed.append("3M還原動能<=0")
        near_misses.append({
            "code": r.code,
            "name": getattr(r, "name", ""),
            "raw_score": round(float(r.raw_s5c_score), 4),
            "missed_gate": "、".join(failed),
            "close_sig": round(float(r.close_sig), 2),
        })

    n_after_y3 = int(c_y3.sum())
    n_after_y1 = int((c_y3 & c_y1).sum())
    n_after_ins = int((c_y3 & c_y1 & c_ins).sum())
    n_after_all = int(all_gates.sum())
    n_buyable = len(ranked_buyable)

    funnel = [
        {"step": "1. 上市櫃 4 碼普通股（排除 91xx TDR）", "remain": n_total, "dropped": 0},
        {"step": "2. 流動性與股價濾網（ADV >= 3,000萬、當日額 >= 500萬、股價 >= 15元）", "remain": n_after_liq_all, "dropped": n_total - n_after_liq_all},
        {"step": "3. 3M 合計營收年增 > 0", "remain": n_after_y3, "dropped": n_after_liq_all - n_after_y3},
        {"step": "4. 當月修正營收年增 > 0（春節平滑）", "remain": n_after_y1, "dropped": n_after_y3 - n_after_y1},
        {"step": "5. 前月三大法人或投信淨買超 > 0", "remain": n_after_ins, "dropped": n_after_y1 - n_after_ins},
        {"step": "6. 近 3M 還原股價動能 > 0（S5c 全部合格池）", "remain": n_after_all, "dropped": n_after_ins - n_after_all},
        {"step": "7. 官方處置股禁新買濾網（TWSE punish + TPEx disposal）", "remain": n_buyable, "dropped": n_after_all - n_buyable},
        {"step": "8. 15 進 / 35 出緩衝最終目標組合（不排除任何產業）", "remain": len(target_portfolio), "dropped": max(0, n_buyable - len(target_portfolio))},
    ]

    return {
        "spec_id": spec["strategy_id"],
        "spec_sha256": spec_fingerprint(spec),
        "funnel": funnel,
        "sensitivity_gradient": {
            "adv_minus_20pct_24m": liq_loose,
            "adv_base_30m": n_after_liq_nodisp,
            "adv_plus_20pct_36m": liq_tight,
        },
        "disposal_blocked_high_candidates": disp_blocked_list,
        "target_portfolio": target_portfolio,
        "reserve_pool": reserve_pool,
        "planned_exits": exits,
        "near_misses": near_misses,
        "eligible_ranked_count": len(ranked_all),
        "buyable_ranked_count": n_buyable,
    }


def settle_paper_rebalance(
    ledger: dict[str, Any],
    pending_signal: dict[str, Any],
    exec_quotes: dict[str, dict[str, float]],
    sig_quotes: dict[str, float],
    adj_sig_to_exec: dict[str, float],
    adj_prev_to_exec: dict[str, float],
    exec_date: str,
    bm_0050_ret: float | None = None,
    spec: dict[str, Any] = FROZEN_SPEC,
) -> dict[str, Any]:
    """依 T_exec 收盤價、StrictLU 漲跌停防呆與情境 B 不對稱稅費結算本地紙上帳本（全純函式、守恆斷言）。

    exec_quotes[code] = {"open", "high", "low", "close"}（未還原官方價）
    adj_prev_to_exec[code] = 上次結算日到本次 exec_date 的官方還原連乘係數（含除權息／減資／面額分割）。
    """
    buy_rate = float(spec["buy_bps"]) / 10000.0
    sell_rate = float(spec["sell_bps"]) / 10000.0
    lu_thr = float(spec["limit_up_ret"])
    ld_thr = float(spec["limit_dn_ret"])
    k_in = int(spec["k_in"])

    positions: dict[str, dict[str, Any]] = {k: dict(v) for k, v in ledger.get("positions", {}).items()}
    cash = float(ledger.get("cash_ntd", 1_000_000.0))

    # 1. 以最新 T_exec 官方價與還原係數計算既有部位市值（除權息／配股自動轉入等值現值）
    #    2026-11-27（審查 F-06）：沒有報價的既有持股獨立成 frozen_codes，整筆隔離在再平衡之外。
    pos_vals: dict[str, float] = {}
    frozen_codes: list[str] = []
    for code, pos in list(positions.items()):
        q = exec_quotes.get(code)
        fac = float(adj_prev_to_exec.get(code, 1.0))
        if q and q.get("close", 0) > 0:
            # 持有期間除權息／分割反映在等值股數乘上 fac（或以還原報酬直接更新部位現值）；
            # 之前停牌期間沒套用到的係數（pending_adj_factor）在復牌這一期補乘回來
            fac *= float(positions[code].pop("pending_adj_factor", 1.0))
            eff_shares = float(pos["shares"]) * fac
            positions[code]["shares"] = eff_shares
            pos_vals[code] = eff_shares * float(q["close"])
        else:
            # 若 T_exec 停牌／下市無報價，保留最後已知市值（不假設免費變現）；這一期的還原係數先累乘存著
            pos_vals[code] = float(pos.get("last_value_ntd", 0.0))
            pend = float(pos.get("pending_adj_factor", 1.0)) * fac
            if abs(pend - 1.0) > 1e-12:
                positions[code]["pending_adj_factor"] = pend
            frozen_codes.append(code)
    frozen_set = set(frozen_codes)
    frozen_value = sum(pos_vals[c] for c in frozen_codes)

    nav_before = cash + sum(pos_vals.values())
    # 再平衡只分配「動得了」的資金：凍結部位既賣不掉也買不到，不拿它的市值去算其他股票的目標金額
    nav_tradable = nav_before - frozen_value

    def _is_lock_up(c: str) -> bool:
        q = exec_quotes.get(c)
        c_sig = sig_quotes.get(c)
        if not q or not c_sig or c_sig <= 0 or not q.get("close"):
            return True
        fac = float(adj_sig_to_exec.get(c, 1.0))
        day_ret = q["close"] * fac / c_sig - 1.0
        hi = q.get("high") or q["close"]
        return bool(day_ret >= lu_thr and q["close"] >= hi * 0.999)

    def _is_lock_dn(c: str) -> bool:
        q = exec_quotes.get(c)
        c_sig = sig_quotes.get(c)
        if not q or not c_sig or c_sig <= 0 or not q.get("close"):
            return True
        fac = float(adj_sig_to_exec.get(c, 1.0))
        day_ret = q["close"] * fac / c_sig - 1.0
        lo = q.get("low") or q["close"]
        return bool(day_ret <= ld_thr and q["close"] <= lo * 1.001)

    target_entries = pending_signal.get("target_portfolio") or []
    reserve_entries = pending_signal.get("reserve_pool") or []
    planned_target_codes = [x["code"] for x in target_entries]
    planned_target_set = set(planned_target_codes)

    locked_dn_kept: list[str] = []
    lock_up_skipped: list[str] = []
    final_codes: list[str] = []

    # 2. 檢查既有部位：續留目標或跌停鎖死強制續抱
    for c in list(positions.keys()):
        if c in frozen_set:
            continue  # 沒有報價：不是跌停鎖死，不佔席位（審查 F-06 缺陷 1）
        if c in planned_target_set:
            final_codes.append(c)
        elif _is_lock_dn(c):
            final_codes.append(c)
            locked_dn_kept.append(c)

    # 3. 補進新候選（StrictLU：T_exec 收盤漲停鎖死則跳過，由備取池遞補）
    #    在榜但停牌的既有持股不進候選佇列：它不是「漲停買不到」，不得計入 lock_up_skipped（審查 F-06 缺陷 3）
    final_set = set(final_codes)
    skip_set = final_set | frozen_set
    candidate_queue = [x["code"] for x in target_entries if x["code"] not in skip_set] + [
        x["code"] for x in reserve_entries if x["code"] not in skip_set
    ]
    for c in candidate_queue:
        if len(final_codes) >= k_in:
            break
        if c in final_set:
            continue
        if _is_lock_up(c):
            lock_up_skipped.append(c)
            continue
        if c not in exec_quotes or exec_quotes[c].get("close", 0) <= 0:
            continue
        final_codes.append(c)
        final_set.add(c)

    # 4. 計算目標權重與真實不對稱稅費結算（確保現金恆 >= 0）
    w_per = 1.0 / max(k_in, len(final_codes)) if final_codes else 0.0
    target_w = {c: w_per for c in final_codes}

    trades: list[dict[str, Any]] = []
    total_sell_amt = 0.0
    total_buy_amt = 0.0
    total_fee = 0.0
    new_positions: dict[str, dict[str, Any]] = {}
    no_quote_carried: list[str] = []

    # 4.0 沒有報價的既有持股：照最後已知市值原樣留在帳本並記錄（A-07：不得讓部位憑空消失；F-06：一律留下紀錄）
    for c in sorted(frozen_codes):
        kept = dict(positions[c])
        kept["last_value_ntd"] = pos_vals[c]
        new_positions[c] = kept
        no_quote_carried.append(c)

    # 4a. 先執行全部賣出／減碼，釋放現金（以下只處理有報價的股票）
    all_codes = sorted((set(positions.keys()) - frozen_set) | set(final_codes))
    desired_delta: dict[str, float] = {}
    for c in all_codes:
        cur_v = pos_vals.get(c, 0.0)
        tgt_v = nav_tradable * target_w.get(c, 0.0)
        desired_delta[c] = tgt_v - cur_v

    for c in all_codes:
        dv = desired_delta[c]
        if dv < -1.0:
            sell_v = min(-dv, pos_vals.get(c, 0.0))
            fee = sell_v * sell_rate
            cash += sell_v - fee
            total_sell_amt += sell_v
            total_fee += fee
            rem_v = pos_vals.get(c, 0.0) - sell_v
            px = float(exec_quotes[c]["close"])
            if rem_v > 1.0 and c in final_set:
                new_positions[c] = {"shares": rem_v / px, "last_close": px, "last_value_ntd": rem_v}
            trades.append({"code": c, "side": "SELL", "amount_ntd": round(sell_v, 1), "price": px, "fee_ntd": round(fee, 1)})
        elif c in positions and c in final_set and abs(dv) <= 1.0:
            px = float(exec_quotes[c]["close"]) if c in exec_quotes else float(positions[c]["last_close"])
            new_positions[c] = {"shares": pos_vals[c] / px if px > 0 else positions[c]["shares"], "last_close": px, "last_value_ntd": pos_vals[c]}

    # 4b. 再執行買進／加碼（若現金因賣出稅費略有不足，按比例縮放買單使現金恆 >= 0）
    gross_buys = sum(dv for dv in desired_delta.values() if dv > 1.0)
    buy_scale = 1.0
    if gross_buys * (1.0 + buy_rate) > cash and gross_buys > 1e-6:
        buy_scale = max(0.0, cash / (gross_buys * (1.0 + buy_rate)))

    for c in all_codes:
        dv = desired_delta[c]
        if dv > 1.0 and c in final_set:
            px = float(exec_quotes[c]["close"])
            buy_v = dv * buy_scale
            fee = buy_v * buy_rate
            cash -= buy_v + fee
            total_buy_amt += buy_v
            total_fee += fee
            prev_v = pos_vals.get(c, 0.0) if c in positions else 0.0
            tot_v = prev_v + buy_v
            new_positions[c] = {"shares": tot_v / px, "last_close": px, "last_value_ntd": tot_v}
            trades.append({"code": c, "side": "BUY", "amount_ntd": round(buy_v, 1), "price": px, "fee_ntd": round(fee, 1)})

    if abs(cash) < 1e-3:
        cash = 0.0

    nav_after = cash + sum(p["last_value_ntd"] for p in new_positions.values())
    assert cash >= -1e-2, f"紙上帳本出現負現金：{cash}"

    two_way_turn = (total_buy_amt + total_sell_amt) / nav_before if nav_before > 0 else 0.0
    prev_nav = float(ledger.get("last_nav_ntd", nav_before))
    period_ret = (nav_after / prev_nav - 1.0) if prev_nav > 0 else 0.0

    record = {
        "rev_ym": pending_signal.get("rev_ym"),
        "sig_date": pending_signal.get("sig_date"),
        "exec_date": exec_date,
        "nav_before_ntd": round(nav_before, 2),
        "nav_after_ntd": round(nav_after, 2),
        "period_ret_pct": round(period_ret * 100.0, 2),
        "bm_0050_ret_pct": round(bm_0050_ret * 100.0, 2) if bm_0050_ret is not None else None,
        "holdings_count": len(new_positions),
        "holdings_codes": sorted(new_positions.keys()),
        "cash_ntd": round(cash, 2),
        "two_way_turnover_pct": round(two_way_turn * 100.0, 1),
        "total_fee_ntd": round(total_fee, 1),
        "lock_up_skipped": lock_up_skipped,
        "locked_dn_kept": locked_dn_kept,
        "no_quote_carried": no_quote_carried,
        "no_quote_value_ntd": round(frozen_value, 2),
        "code_sha256": code_fingerprint()["combined"],
        "deps_sha256": deps_fingerprint()["combined"],
        "trades_count": len(trades),
        "trades": trades,
    }

    updated = dict(ledger)
    updated["positions"] = new_positions
    updated["cash_ntd"] = round(cash, 2)
    updated["last_nav_ntd"] = round(nav_after, 2)
    updated["last_exec_date"] = exec_date
    updated["pending_signal"] = None
    hist = list(ledger.get("history") or [])
    hist.append(record)
    updated["history"] = hist
    return updated


def evaluate_kill_switch(ledger: dict[str, Any], spec: dict[str, Any] = FROZEN_SPEC) -> dict[str, Any]:
    """檢驗 6 個月前向紙上追蹤進度與紅線證偽條件。"""
    hist = ledger.get("history") or []
    fwd_start = spec["forward_start_rev_ym"]
    fwd = [h for h in hist if (h.get("rev_ym") or "") >= fwd_start]
    n_fwd = len(fwd)
    target_n = int(spec["forward_target_months"])

    strat_eq = 1.0
    bm_eq = 1.0
    peak_s, peak_b = 1.0, 1.0
    max_dd_s, max_dd_b = 0.0, 0.0
    total_skips = 0
    total_new_attempts = 0

    for h in fwd:
        rs = float(h.get("period_ret_pct") or 0.0) / 100.0
        rb = float(h.get("bm_0050_ret_pct") or 0.0) / 100.0
        strat_eq *= 1.0 + rs
        bm_eq *= 1.0 + rb
        peak_s = max(peak_s, strat_eq)
        peak_b = max(peak_b, bm_eq)
        max_dd_s = min(max_dd_s, strat_eq / peak_s - 1.0)
        max_dd_b = min(max_dd_b, bm_eq / peak_b - 1.0)
        sk = len(h.get("lock_up_skipped") or [])
        buys = sum(1 for t in (h.get("trades") or []) if t.get("side") == "BUY")
        total_skips += sk
        total_new_attempts += sk + buys

    cum_strat = (strat_eq - 1.0) * 100.0
    cum_bm = (bm_eq - 1.0) * 100.0
    cum_excess = cum_strat - cum_bm
    skip_rate = (total_skips / total_new_attempts * 100.0) if total_new_attempts > 0 else 0.0
    dd_gap = (max_dd_b - max_dd_s) * 100.0  # 正值代表策略回撤比 0050 深多少 pp

    ks = spec["kill_switch"]
    triggers: list[str] = []
    if n_fwd >= 3 and cum_excess <= float(ks["max_cum_underperform_0050_pp"]):
        triggers.append(f"前向累積落後 0050 達 {cum_excess:+.1f} pp（觸及 {ks['max_cum_underperform_0050_pp']} pp 紅線）")
    if n_fwd >= 2 and skip_rate >= float(ks["max_lock_up_skip_rate_pct"]):
        triggers.append(f"T+1 收盤漲停漏單率達 {skip_rate:.1f}%（觸及 {ks['max_lock_up_skip_rate_pct']}% 紅線）")
    if dd_gap >= float(ks["max_single_period_dd_gap_pp"]):
        triggers.append(f"前向最大回撤深於 0050 達 {dd_gap:.1f} pp（觸及 {ks['max_single_period_dd_gap_pp']} pp 紅線）")

    return {
        "forward_periods_completed": n_fwd,
        "forward_target_months": target_n,
        "progress_label": f"{n_fwd} / {target_n} 期",
        "cum_strat_pct": round(cum_strat, 2),
        "cum_0050_pct": round(cum_bm, 2),
        "cum_excess_pp": round(cum_excess, 2),
        "lock_up_skip_rate_pct": round(skip_rate, 1),
        "dd_gap_vs_0050_pp": round(dd_gap, 2),
        "triggered": bool(triggers),
        "triggers": triggers,
    }


def _merged_adj_lookup() -> dict[str, list[tuple[str, float]]]:
    """合併 market.db 修正後之 crash_adj（優先）與 b1_data.db 之 adj_factors，確保最新除權息與分割修補同步生效。"""
    merged: dict[tuple[str, str, str], float] = {}
    if DB_PATH.exists():
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        for code, d, kind, fac in con.execute("SELECT code, date, kind, factor FROM adj_factors"):
            merged[(code, d, kind)] = float(fac)
        con.close()
    if MARKET_DB.exists():
        con = sqlite3.connect(f"file:{MARKET_DB}?mode=ro", uri=True)
        for code, d, kind, fac in con.execute("SELECT code, date, kind, factor FROM crash_adj"):
            merged[(code, d, kind)] = float(fac)
        con.close()
    by_cd: dict[tuple[str, str], float] = {}
    for (code, d, _kind), fac in merged.items():
        by_cd[(code, d)] = by_cd.get((code, d), 1.0) * fac
    lkp: dict[str, list[tuple[str, float]]] = {}
    for (code, d), fac in by_cd.items():
        lkp.setdefault(code, []).append((d, fac))
    return {c: sorted(v) for c, v in lkp.items()}


def _period_factor(adj_lkp: dict[str, list[tuple[str, float]]], code: str, d0: str, d1: str) -> float:
    f = 1.0
    for d, v in adj_lkp.get(code, []):
        if d0 < d <= d1:
            f *= v
    return f


def load_panel_for_period(rev_ym: str | None = None) -> tuple[pd.DataFrame, pd.DataFrame, str]:
    """從 b1_data.db 建構指定期別（預設最新一期）的點對點橫截面面板。"""
    sys.path.insert(0, str(WORK))
    from b1_monthly_lab import build_monthly_panel

    panel, cal, _ = build_monthly_panel(exclude_delisted=False, strict_close_limit=True)
    target_ym = rev_ym or str(cal["rev_ym"].iloc[-1])
    sub = panel[panel["rev_ym"] == target_ym].copy()
    if sub.empty:
        raise ValueError(f"b1_data.db 找不到 rev_ym={target_ym}，請先執行 sync-month")
    return sub, cal, target_ym


# 資料完整性下限（2026-11-27，審查 F-01）。這是資料品質檢查，不是策略參數，所以不放進 FROZEN_SPEC（參數指紋不變）。
# 依 b1_data.db 2025-09 以來各期實際筆數訂定：月營收每期約 1,984 到 1,988 筆；月法人上市 1,056 到 1,088、上櫃 836 到 884；
# 全市場收盤上市約 1,085 到 1,091、上櫃約 868 到 889。下限抓在「少掉一整張表一定會被擋」的位置。
COMPLETENESS_MIN: dict[str, Any] = {
    "monthly_rev": 1800,
    "monthly_insti": {"sii": 900, "otc": 700},
    "daily_quotes": {"sii": 900, "otc": 700},
}
_MKT_LABEL = {"sii": "上市", "otc": "上櫃"}


def check_month_completeness(con: sqlite3.Connection, rev_ym: str, dates: list[str]) -> list[str]:
    """檢查某一期要用到的資料是否抓齊，回傳問題清單（空清單＝完整）。只讀不寫。"""
    problems: list[str] = []
    n_rev = con.execute("SELECT COUNT(*) FROM monthly_rev WHERE ym=?", (rev_ym,)).fetchone()[0]
    if n_rev < COMPLETENESS_MIN["monthly_rev"]:
        problems.append(f"{rev_ym} 月營收只有 {n_rev} 筆（下限 {COMPLETENESS_MIN['monthly_rev']}）")
    insti = dict(con.execute("SELECT market, COUNT(*) FROM monthly_insti WHERE ym=? GROUP BY market", (rev_ym,)).fetchall())
    short = [f"{_MKT_LABEL[k]} {insti.get(k, 0)} 筆（下限 {v}）" for k, v in COMPLETENESS_MIN["monthly_insti"].items() if insti.get(k, 0) < v]
    if short:
        problems.append(f"{rev_ym} 月法人買賣超不齊：" + "、".join(short))
    for d in dates:
        q = dict(con.execute("SELECT market, COUNT(*) FROM daily_quotes WHERE date=? AND close>0 GROUP BY market", (d,)).fetchall())
        short = [f"{_MKT_LABEL[k]} {q.get(k, 0)} 筆（下限 {v}）" for k, v in COMPLETENESS_MIN["daily_quotes"].items() if q.get(k, 0) < v]
        if short:
            problems.append(f"{d} 全市場收盤不齊：" + "、".join(short))
    return problems


def sync_month_to_b1_db(rev_ym: str, sig_date: str, exec_date: str | None = None) -> dict[str, Any]:
    """每月 10 日（及次一交易日）從官方公開來源增量同步單期月營收、法人月報、全市場收盤與處置股公告至 b1_data.db。"""
    from holdings.sources import TPEX, TWSE, MarketSource, slash, ymd
    from public_data import PublicHttp

    sys.path.insert(0, str(WORK))
    from fetch_b1_data import (
        init_db,
        parse_mops_rev_with_industry,
        parse_tpex_quotes_with_money,
        parse_twse_quotes_with_money,
    )

    http = PublicHttp()
    src = MarketSource(http=http)
    y, m = (int(x) for x in rev_ym.split("-"))
    roc_y = y - 1911
    sig_d = dt.date.fromisoformat(sig_date)

    con = sqlite3.connect(str(DB_PATH))
    init_db(con)

    # 1. 月營收（MOPS t21sc03 上市/上櫃 × 國內/KY）
    #    2026-11-27（審查 F-01）：任何一張表抓不到或解析出 0 筆都記進 fetch_problems，最後讓整個指令回非 0；
    #    原本只印一行 stderr 就繼續，殘缺的母體會被當成完整資料算出名單。
    rev_rows: list[dict[str, Any]] = []
    fetch_problems: list[str] = []
    for mkt in ("sii", "otc"):
        for kind in (0, 1):
            url = f"https://mopsov.twse.com.tw/nas/t21/{mkt}/t21sc03_{roc_y}_{m}_{kind}.html"
            try:
                raw, _ = http.fetch(url, ttl=12 * 3600)
                got = parse_mops_rev_with_industry(raw, rev_ym, mkt, url)
            except Exception as e:  # noqa: BLE001  逐表記錄後繼續抓其他表，最後統一回報失敗
                fetch_problems.append(f"月營收表 {mkt}/{kind} 抓取失敗：{type(e).__name__}: {e}")
                print(f"[sync-month] MOPS {mkt}/{kind} 失敗：{e}", file=sys.stderr)
                continue
            if not got:
                fetch_problems.append(f"月營收表 {mkt}/{kind} 解析出 0 筆")
            rev_rows += got
    if rev_rows:
        con.executemany(
            "INSERT OR REPLACE INTO monthly_rev VALUES "
            "(:code,:ym,:revenue,:prev_month,:last_year_month,:mom_pct,:yoy_pct,:cum_revenue,:cum_yoy_pct,:industry,:market,:src)",
            rev_rows,
        )

    # 2. 全市場當日收盤（T_sig 與可選 T_exec）
    dates_to_fetch = [sig_date] + ([exec_date] if exec_date else [])
    q_count = 0
    for d_iso in dates_to_fetch:
        d_obj = dt.date.fromisoformat(d_iso)
        url_sii = f"{TWSE}/afterTrading/MI_INDEX?date={ymd(d_obj)}&type=ALLBUT0999&response=json"
        raw_sii, _ = src._get(url_sii, d_obj if d_obj < src.today else None)
        rows_sii = parse_twse_quotes_with_money(raw_sii, d_iso, url_sii)

        url_otc = f"{TPEX}/afterTrading/dailyQuotes?date={slash(d_obj)}&response=json"
        raw_otc, _ = src._get(url_otc, d_obj if d_obj < src.today else None)
        rows_otc = parse_tpex_quotes_with_money(raw_otc, d_iso, url_otc)

        all_q = rows_sii + rows_otc
        if all_q:
            con.executemany(
                "INSERT OR REPLACE INTO daily_quotes VALUES "
                "(:code,:date,:market,:name,:open,:high,:low,:close,:volume_lots,:money,:src)",
                all_q,
            )
            q_count += len(all_q)

    # 3. 官方月度三大法人（TWSE TWT47U + TPEx Monthly）
    mi_rows: list[dict[str, Any]] = []
    first_of_m = dt.date(y, m, 1)
    url_mi_sii = f"{TWSE}/fund/TWT47U?date={ymd(first_of_m)}&selectType=ALLBUT0999&response=json"
    raw_mi_sii, _ = src._get(url_mi_sii, first_of_m)
    j_sii = json.loads(raw_mi_sii.decode("utf-8"))
    if j_sii.get("stat") == "OK":
        from holdings.sources import num
        f = j_sii.get("fields") or []
        i_f1 = next((i for i, k in enumerate(f) if "外陸資買賣超" in k), 4)
        i_f2 = next((i for i, k in enumerate(f) if "外資自營商買賣超" in k), 7)
        i_tr = next((i for i, k in enumerate(f) if "投信買賣超" in k), 10)
        i_dl = next((i for i, k in enumerate(f) if "自營商買賣超" in k), 11)
        i_tot = next((i for i, k in enumerate(f) if "三大法人買賣超" in k), len(f) - 1)
        for r in j_sii.get("data") or []:
            code = str(r[0]).strip()
            if not re.fullmatch(r"[1-9]\d{3}", code):
                continue
            f_lots = ((num(r[i_f1]) or 0.0) + (num(r[i_f2]) or 0.0)) / 1000.0
            tr_lots = (num(r[i_tr]) or 0.0) / 1000.0
            dl_lots = (num(r[i_dl]) or 0.0) / 1000.0
            tot_lots = (num(r[i_tot]) or 0.0) / 1000.0
            mi_rows.append({"code": code, "ym": rev_ym, "market": "sii", "foreign_lots": f_lots, "trust_lots": tr_lots, "dealer_lots": dl_lots, "total_lots": tot_lots, "src": url_mi_sii})

    url_mi_otc = f"{TPEX}/insti/dailyTrade?type=Monthly&sect=EW&date={slash(first_of_m)}&response=json"
    raw_mi_otc, _ = src._get(url_mi_otc, first_of_m)
    from holdings.sources import _tpex_table, num
    t_otc = _tpex_table(raw_mi_otc)
    if t_otc:
        for r in t_otc.get("data") or []:
            code = str(r[0]).strip()
            if not re.fullmatch(r"[1-9]\d{3}", code):
                continue
            mi_rows.append({
                "code": code, "ym": rev_ym, "market": "otc",
                "foreign_lots": (num(r[10]) or 0.0) / 1000.0,
                "trust_lots": (num(r[13]) or 0.0) / 1000.0,
                "dealer_lots": (num(r[22]) or 0.0) / 1000.0,
                "total_lots": (num(r[23]) or 0.0) / 1000.0,
                "src": url_mi_otc,
            })
    if mi_rows:
        con.executemany(
            "INSERT OR REPLACE INTO monthly_insti VALUES "
            "(:code,:ym,:market,:foreign_lots,:trust_lots,:dealer_lots,:total_lots,:src)",
            mi_rows,
        )

    # 4. 更新行事曆與處置股公告
    py, pm = (y + 1, 1) if m == 12 else (y, m + 1)
    deadline = f"{py:04d}-{pm:02d}-10"
    prev_sig = con.execute("SELECT MAX(t_sig) FROM rebal_calendar WHERE rev_ym < ?", (rev_ym,)).fetchone()[0]
    t_mid_est = (sig_d - dt.timedelta(days=14)).isoformat()
    con.execute(
        "INSERT OR REPLACE INTO rebal_calendar VALUES (?,?,?,?,?,?,?)",
        (rev_ym, f"{py:04d}-{pm:02d}", deadline, sig_date, exec_date or sig_date, t_mid_est, prev_sig),
    )
    con.commit()
    problems = fetch_problems + check_month_completeness(con, rev_ym, dates_to_fetch)
    con.close()

    disposals = fetch_official_disposals([sig_d.year], http=http)
    return {
        "rev_ym": rev_ym,
        "sig_date": sig_date,
        "exec_date": exec_date,
        "rev_rows": len(rev_rows),
        "quote_rows": q_count,
        "insti_rows": len(mi_rows),
        "disposal_cache_total": len(disposals),
        "ok": not problems,
        "problems": problems,
    }


def init_ledger(path: Path = DEFAULT_LEDGER_PATH, initial_cash: float = 1_000_000.0, force: bool = False) -> dict[str, Any]:
    if path.exists() and not force:
        return json.loads(path.read_text(encoding="utf-8"))
    ledger = {
        "mode": "PAPER_MOCK_ONLY",
        "spec_id": FROZEN_SPEC["strategy_id"],
        "spec_sha256": spec_fingerprint(FROZEN_SPEC),
        "frozen_spec": FROZEN_SPEC,
        "created_at": dt.datetime.now().isoformat(timespec="seconds"),
        "initial_cash_ntd": float(initial_cash),
        "cash_ntd": float(initial_cash),
        "last_nav_ntd": float(initial_cash),
        "last_exec_date": None,
        "positions": {},
        "pending_signal": None,
        "history": [],
        "disclaimer": DISCLAIMER,
    }
    note_code_fingerprint(ledger)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    return ledger


def run_replay_check(months: int = 12, initial_cash: float = 1_000_000.0) -> dict[str, Any]:
    """用最近 N 期官方歷史資料＋官方處置股濾網＋情境 B 稅費重播本追蹤器，驗證零偏差與帳本守恆。"""
    sys.path.insert(0, str(WORK))
    from b1_monthly_lab import build_monthly_panel

    panel, cal, _ = build_monthly_panel(exclude_delisted=False, strict_close_limit=True)
    disposals = load_disposal_records()
    adj_lkp = _merged_adj_lookup()

    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    dq = pd.read_sql("SELECT code, date, open, high, low, close FROM daily_quotes", con)
    con.close()
    dq_by_d = {d: {r.code: {"open": float(r.open or r.close), "high": float(r.high or r.close), "low": float(r.low or r.close), "close": float(r.close)} for r in g.itertuples(index=False)} for d, g in dq.groupby("date")}

    sub_cal = cal.tail(months).reset_index(drop=True)
    ledger = {
        "mode": "PAPER_MOCK_ONLY",
        "spec_id": FROZEN_SPEC["strategy_id"],
        "spec_sha256": spec_fingerprint(FROZEN_SPEC),
        "initial_cash_ntd": initial_cash,
        "cash_ntd": initial_cash,
        "last_nav_ntd": initial_cash,
        "last_exec_date": None,
        "positions": {},
        "pending_signal": None,
        "history": [],
    }

    prev_exec = None
    disp_blocked_total = 0
    for r in sub_cal.itertuples(index=False):
        ym, t_sig, t_exec = str(r.rev_ym), str(r.t_sig), str(r.t_exec)
        df_p = panel[panel["rev_ym"] == ym].copy()
        dmap = active_disposal_map(disposals, [t_sig, t_exec])
        sig = score_s5c_period(df_p, dmap, held_codes=list(ledger["positions"].keys()))
        sig["rev_ym"] = ym
        sig["sig_date"] = t_sig
        disp_blocked_total += len(sig["disposal_blocked_high_candidates"])

        q_exec = dq_by_d.get(t_exec, {})
        q_sig = {k: v["close"] for k, v in dq_by_d.get(t_sig, {}).items()}
        adj_se = {c: _period_factor(adj_lkp, c, t_sig, t_exec) for c in q_exec}
        adj_pe = {c: (_period_factor(adj_lkp, c, prev_exec, t_exec) if prev_exec else 1.0) for c in ledger["positions"]}

        # 注意：cal["ret_0050_c"] 是「本期 t_exec 到下期 t_next_exec」的報酬；
        # 結算日計算的是「上一期 t_prev_exec 到本期 t_exec」已實現的組合報酬，所以對應上一期 0050 報酬
        bm_prev = None
        if prev_exec is not None:
            prev_row = sub_cal[sub_cal["t_exec"] == prev_exec]
            if not prev_row.empty:
                bm_prev = float(prev_row["ret_0050_c"].iloc[0])

        ledger = settle_paper_rebalance(ledger, sig, q_exec, q_sig, adj_se, adj_pe, t_exec, bm_0050_ret=bm_prev)
        prev_exec = t_exec

    # 依最新收盤（cal 最後一期的 t_next_exec，即 2026-11-24）做期末市值結算（Mark-to-Market）
    last_d = str(sub_cal["t_next_exec"].iloc[-1])
    q_last = dq_by_d.get(last_d, {})
    final_val = ledger["cash_ntd"]
    for c, pos in ledger["positions"].items():
        fac = _period_factor(adj_lkp, c, prev_exec, last_d)
        px = q_last.get(c, {}).get("close") or pos["last_close"]
        final_val += pos["shares"] * fac * px

    strat_tot = (final_val / initial_cash - 1.0) * 100.0
    bm_tot = (float(np.prod(1.0 + sub_cal["ret_0050_c"].values)) - 1.0) * 100.0
    return {
        "window": [str(sub_cal["t_exec"].iloc[0]), last_d],
        "periods": len(sub_cal),
        "initial_cash_ntd": initial_cash,
        "final_mtm_nav_ntd": round(final_val, 2),
        "strat_total_return_pct": round(strat_tot, 2),
        "bm_0050_total_return_pct": round(bm_tot, 2),
        "excess_pp": round(strat_tot - bm_tot, 2),
        "disposal_blocked_high_candidates_total": disp_blocked_total,
        "lock_up_skips_total": sum(len(h["lock_up_skipped"]) for h in ledger["history"]),
        "total_fees_ntd": round(sum(h["total_fee_ntd"] for h in ledger["history"]), 1),
        "latest_holdings": sorted(ledger["positions"].keys()),
        "spec_sha256": ledger["spec_sha256"],
        "disclaimer": DISCLAIMER,
    }


def _print_signal_report(sig: dict[str, Any]) -> None:
    print(f"=== 路線 B1 凍結規格紙上訊號（{sig['spec_id']}｜指紋 {sig['spec_sha256']}）===")
    print(f"營收期別：{sig['rev_ym']} | 訊號日：{sig['sig_date']} | 模式：PAPER_MOCK_ONLY")
    print("\n【選股漏斗透明帳本（Funnel Transparency Trace）】")
    for st in sig["funnel"]:
        print(f"  {st['step']} → 剩 {st['remain']} 檔（刷除 {st['dropped']} 檔）")
    sg = sig["sensitivity_gradient"]
    print(f"  ±20% 流動性門檻梯度：ADV>=2,400萬 {sg['adv_minus_20pct_24m']} 檔 ｜ 基準 3,000萬 {sg['adv_base_30m']} 檔 ｜ ADV>=3,600萬 {sg['adv_plus_20pct_36m']} 檔")
    if sig["disposal_blocked_high_candidates"]:
        print(f"\n【官方處置股濾網剔除（已過門檻但在處置期，共 {len(sig['disposal_blocked_high_candidates'])} 檔）】")
        for d in sig["disposal_blocked_high_candidates"]:
            print(f"  - {d['code']} {d['name']}（收 {d['close_sig']}）：{d['disposal_detail']}")
    print(f"\n【目標等權配置（{len(sig['target_portfolio'])} 檔，單檔目標權重 {100.0/max(15,len(sig['target_portfolio'])):.2f}%，T+1 收盤鎖漲停則依備取池遞補）】")
    for x in sig["target_portfolio"]:
        print(f"  #{x['rank']:2d} [{x['role']:13s}] {x['code']} {x['name']:8s} | S5c={x['s5c_score']:.3f} (Rev={x['comp_rev']:.2f}, Ins={x['comp_insti']:.2f}, Mom={x['comp_mom']:.2f}) | 收={x['close_sig']} ADV={x['adv_m_ntd']}M | 3M年增={x['yoy_3m_pct']}% SUE={x['rev_sue']}")
    if sig["reserve_pool"]:
        print("\n【漲停鎖死備取遞補池（前 5 名）】")
        for x in sig["reserve_pool"][:5]:
            print(f"  #{x['rank']:2d} {x['code']} {x['name']:8s} | S5c={x['s5c_score']:.3f} | 收={x['close_sig']}")
    if sig["near_misses"]:
        print("\n【差一項遺珠（Near-Misses，僅差 1 項門檻）】")
        for x in sig["near_misses"][:5]:
            print(f"  - {x['code']} {x['name']:8s} (原分 {x['raw_score']:.3f}，收 {x['close_sig']})：差「{x['missed_gate']}」")
    print(f"\n{DISCLAIMER}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="路線 B1 S5c 凍結規格＋處置股濾網 前向紙上模擬追蹤器（純 Mock）")
    ap.add_argument("--ledger", default=str(DEFAULT_LEDGER_PATH), help="紙上帳本 JSON 路徑")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="初始化本地前向紙上帳本")
    p_init.add_argument("--cash", type=float, default=1_000_000.0)
    p_init.add_argument("--force", action="store_true")

    p_sync = sub.add_parser("sync-month", help="從官方來源增量同步當月營收、法人月報、全市場行情與處置股公告")
    p_sync.add_argument("--rev-ym", required=True, help="營收月份，例如 2026-11")
    p_sync.add_argument("--sig-date", required=True, help="訊號日 YYYY-MM-DD（次月 10 日遇假日順延）")
    p_sync.add_argument("--exec-date", default=None, help="成交日 YYYY-MM-DD（T+1 交易日，可於隔日補跑）")

    p_sig = sub.add_parser("signal", help="計算指定期別 S5c 凍結名單與漏斗透明帳本，並寫入待結算訊號")
    p_sig.add_argument("--rev-ym", default=None, help="營收月份（預設資料庫最新期）")
    p_sig.add_argument("--dry-run", action="store_true", help="只顯示結果，不寫入帳本 pending_signal")

    p_set = sub.add_parser("settle", help="以 T+1 官方收盤價結算待執行紙上單")
    p_set.add_argument("--exec-date", required=True, help="成交日 YYYY-MM-DD")
    p_set.add_argument("--bm-ret-pct", type=float, default=None, help="可選：當期 0050 官方含息報酬率（百分點）")

    sub.add_parser("status", help="顯示前向紙上帳本淨值、持股、6 期進度與證偽紅線狀態")

    p_rep = sub.add_parser("replay-check", help="用歷史官方資料與處置股濾網重播近 N 期驗證")
    p_rep.add_argument("--months", type=int, default=12)
    p_rep.add_argument("--cash", type=float, default=1_000_000.0)

    args = ap.parse_args(argv)
    lpath = Path(args.ledger)

    if args.cmd == "init":
        led = init_ledger(lpath, initial_cash=args.cash, force=args.force)
        print(f"已初始化路線 B1 前向紙上帳本：{lpath}")
        print(f"凍結規格：{led['spec_id']}（指紋 {led['spec_sha256']}）| 初始模擬資金：{led['initial_cash_ntd']:,.0f} 元")
        print(f"前向驗證起始營收期：{FROZEN_SPEC['forward_start_rev_ym']}（預計 2026-12-10 產出第 1 期純樣本外名單，共追蹤 6 期）")
        print(DISCLAIMER)
        return 0

    if args.cmd == "sync-month":
        res = sync_month_to_b1_db(args.rev_ym, args.sig_date, args.exec_date)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res["ok"]:
            print("[sync-month] 資料沒有抓齊，這一期不得拿去算訊號或結算：" + "；".join(res["problems"]), file=sys.stderr)
            return 2
        return 0

    if args.cmd == "signal":
        led = init_ledger(lpath)
        df_p, cal, ym = load_panel_for_period(args.rev_ym)
        row_c = cal[cal["rev_ym"] == ym].iloc[0]
        t_sig, t_exec = str(row_c["t_sig"]), str(row_c["t_exec"])
        dmap = active_disposal_map(load_disposal_records(), [t_sig, t_exec])
        sig = score_s5c_period(df_p, dmap, held_codes=list(led["positions"].keys()))
        sig["rev_ym"] = ym
        sig["sig_date"] = t_sig
        sig["planned_exec_date"] = t_exec
        _print_signal_report(sig)
        # 審查 F-01：這一期的月營收、法人、訊號日行情沒抓齊就不寫帳本（名單是用殘缺母體算的，不能當成正式訊號）
        con_chk = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            gaps = check_month_completeness(con_chk, ym, [t_sig])
        finally:
            con_chk.close()
        if gaps:
            print(f"【資料不齊】{ym} 這一期的母體不完整：" + "；".join(gaps), file=sys.stderr)
            if not args.dry_run:
                print("已拒絕寫入待結算訊號；請先重跑 sync-month 把資料補齊。", file=sys.stderr)
                return 2
        if not args.dry_run:
            sig["code_sha256"] = code_fingerprint()["combined"]
            sig["deps_sha256"] = deps_fingerprint()["combined"]
            chg = note_code_fingerprint(led)
            if chg:
                print(f"【注意】程式內容指紋自上次紀錄後變動：{chg['from']} -> {chg['to']}（{', '.join(chg['files'])}），已記入帳本 code_changes", file=sys.stderr)
            dchg = note_deps_fingerprint(led)
            if dchg:
                print(f"【注意】共用模組或種子檔自上次紀錄後變動（{', '.join(dchg['files'])}），已記入帳本 deps_changes", file=sys.stderr)
            led["pending_signal"] = sig
            lpath.write_text(json.dumps(led, ensure_ascii=False, indent=2), encoding="utf-8")
            (LEDGER_DIR / f"signal_{ym}.json").write_text(json.dumps(sig, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"\n已寫入待結算模擬訊號至：{lpath}")
        return 0

    if args.cmd == "settle":
        led = init_ledger(lpath)
        pending = led.get("pending_signal")
        if not pending:
            print("目前帳本無待結算訊號，請先執行 signal。", file=sys.stderr)
            return 1
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        q_ex_df = pd.read_sql("SELECT code, open, high, low, close FROM daily_quotes WHERE date=?", con, params=(args.exec_date,))
        q_sig_df = pd.read_sql("SELECT code, close FROM daily_quotes WHERE date=?", con, params=(pending["sig_date"],))
        con.close()
        if q_ex_df.empty:
            print(f"b1_data.db 尚無 {args.exec_date} 全市場收盤，請先執行 sync-month 補齊。", file=sys.stderr)
            return 1
        exec_quotes = {r.code: {"open": float(r.open or r.close), "high": float(r.high or r.close), "low": float(r.low or r.close), "close": float(r.close)} for r in q_ex_df.itertuples(index=False)}
        sig_quotes = {r.code: float(r.close) for r in q_sig_df.itertuples(index=False)}
        adj_lkp = _merged_adj_lookup()
        adj_se = {c: _period_factor(adj_lkp, c, pending["sig_date"], args.exec_date) for c in exec_quotes}
        prev_ex = led.get("last_exec_date")
        adj_pe = {c: (_period_factor(adj_lkp, c, prev_ex, args.exec_date) if prev_ex else 1.0) for c in led["positions"]}
        bm_ret = (args.bm_ret_pct / 100.0) if args.bm_ret_pct is not None else None
        updated = settle_paper_rebalance(led, pending, exec_quotes, sig_quotes, adj_se, adj_pe, args.exec_date, bm_0050_ret=bm_ret)
        chg = note_code_fingerprint(updated)
        if chg:
            print(f"【注意】程式內容指紋自上次紀錄後變動：{chg['from']} -> {chg['to']}（{', '.join(chg['files'])}），已記入帳本 code_changes", file=sys.stderr)
        dchg = note_deps_fingerprint(updated)
        if dchg:
            print(f"【注意】共用模組或種子檔自上次紀錄後變動（{', '.join(dchg['files'])}），已記入帳本 deps_changes", file=sys.stderr)
        lpath.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
        last_h = updated["history"][-1]
        if last_h.get("no_quote_carried"):
            print(f"沒有報價、照最後已知市值留在帳本的持股：{', '.join(last_h['no_quote_carried'])}")
        print(f"已完成 {args.exec_date} 紙上模擬結算 | 淨值：{last_h['nav_after_ntd']:,.0f} 元 | 持股 {last_h['holdings_count']} 檔 | 漲停跳過：{last_h['lock_up_skipped']} | 摩擦費：{last_h['total_fee_ntd']:,.1f} 元")
        print(DISCLAIMER)
        return 0

    if args.cmd == "status":
        led = init_ledger(lpath)
        ks = evaluate_kill_switch(led)
        print(f"=== 路線 B1 凍結規格前向紙上追蹤儀表板（{led['spec_id']}｜指紋 {led['spec_sha256']}）===")
        print(f"前向進度：{ks['progress_label']}（自營收期 {FROZEN_SPEC['forward_start_rev_ym']} 起）| 最新淨值：{led['last_nav_ntd']:,.0f} 元（現金 {led['cash_ntd']:,.0f} 元）")
        print(f"前向累積報酬：{ks['cum_strat_pct']:+.2f}% vs 0050 {ks['cum_0050_pct']:+.2f}%（超額 {ks['cum_excess_pp']:+.2f} pp）| 漲停漏單率：{ks['lock_up_skip_rate_pct']:.1f}%")
        print(f"證偽紅線狀態：{'【觸發警示】' + '；'.join(ks['triggers']) if ks['triggered'] else '正常觀察中（未觸發紅線）'}")
        print(f"目前模擬持股：{len(led['positions'])} 檔 -> {', '.join(sorted(led['positions'].keys())) or '尚無（待 2026-12-10 首期訊號建倉）'}")
        if led.get("pending_signal"):
            print(f"待結算訊號：營收期 {led['pending_signal']['rev_ym']}（訊號日 {led['pending_signal']['sig_date']}）")
        cur_code = code_fingerprint()["combined"]
        rec_code = led.get("code_sha256")
        code_note = "與帳本紀錄一致" if rec_code == cur_code else f"與帳本紀錄 {rec_code or '（尚未記錄）'} 不同，下次 signal／settle 會記入 code_changes"
        print(f"程式內容指紋：{cur_code}（{code_note}）| 歷來程式變動 {len(led.get('code_changes') or [])} 次")
        print(DISCLAIMER)
        return 0

    if args.cmd == "replay-check":
        rep = run_replay_check(months=args.months, initial_cash=args.cash)
        out_f = LEDGER_DIR / f"replay_check_{args.months}m.json"
        out_f.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"=== B1 S5c（含官方處置股濾網＋情境 B 稅費）近 {rep['periods']} 期重播驗證 ===")
        print(f"區間：{rep['window'][0]} ～ {rep['window'][1]} | 指紋：{rep['spec_sha256']}")
        print(f"期末模擬淨值：{rep['final_mtm_nav_ntd']:,.0f} 元（總報酬 {rep['strat_total_return_pct']:+.2f}% vs 0050 {rep['bm_0050_total_return_pct']:+.2f}%，超額 {rep['excess_pp']:+.2f} pp）")
        print(f"處置股濾網攔截高分候選：{rep['disposal_blocked_high_candidates_total']} 次 | T+1 漲停跳過：{rep['lock_up_skips_total']} 次 | 累計摩擦費：{rep['total_fees_ntd']:,.1f} 元")
        print(f"最新一期模擬持倉（{len(rep['latest_holdings'])} 檔）：{', '.join(rep['latest_holdings'])}")
        print(f"結果存至：{out_f}\n{DISCLAIMER}")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
