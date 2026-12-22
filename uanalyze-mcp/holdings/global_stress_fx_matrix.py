"""UAnalyze 6.0 v15 全球壓力分解、跨國美債流向與多極影子匯率矩陣（`holdings/global_stress_fx_matrix.py`）。

超越單一美中雙邊視角的全球四極資金流引擎（100% 免金鑰官方公開資料，純 Python 標準庫）：
1. 美國財政部 OFR Financial Stress Index（`financialresearch.gov/financial-stress-index/data/fsi.csv`）：
   - 33 項市場變數主成分（PCA）分解：5 維度（Credit / Equity Valuation / Funding / Safe Assets / Volatility）
   - 3 區域壓力歸因（US / Other Advanced Economies / Emerging Markets）
2. 美國財政部 TIC Major Foreign Holders（`ticdata.treasury.gov` 的 `slt_table5.txt`）：
   - 追蹤日本、英國（離岸託管中心）、中國大陸、比利時（Euroclear 託管）等主要美債持有國餘額與月變動
3. 國際清算銀行 BIS Stats API v2（`WS_EER` SDMX CSV）：
   - 計算美/中/日/台 NEER 與 REER 結構性背離（捕捉通縮/通膨驅動的實質有效匯率重估）
4. 多極匯率與套利平倉定量模型：
   - 無拋補利率平價遠期折價公式：`Fair_FX = Spot * ((1 + r_us) / (1 + r_dom))^n`
   - 影子資本管制溢價反推：由境內跨境 ETF 市價相對淨值（NAV）溢價反推影子匯率
   - 日圓套利平倉壓力（Yen Carry Unwind Pressure）：整合美日 10Y 利差、USD/JPY 20 日回撤與 JGB 波動。
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import re
import urllib.request
from pathlib import Path
from typing import Any

from . import snapshot_provenance as prov

PRIVATE_DATA_DIR = Path(__file__).resolve().parents[2] / "private" / "data"
GLOBAL_STRESS_FX_FILE = PRIVATE_DATA_DIR / "global_stress_fx_v15_snapshot.json"

USER_AGENT = "UAnalyze/6.0 (+local-research)"

OFR_FSI_CSV_URL = "https://www.financialresearch.gov/financial-stress-index/data/fsi.csv"
# 舊網址 /Publish/mfh.txt 仍可下載但內容停在 2023-01（2026-12-22 實測）；財政部現行表為 slt_table5.txt
US_TREASURY_TIC_MFH_URL = "https://ticdata.treasury.gov/resource-center/data-chart-center/tic/Documents/slt_table5.txt"
BIS_EER_V2_CSV_URL = (
    "https://stats.bis.org/api/v2/data/dataflow/BIS/WS_EER/1.0/"
    "M.N+R.B.US+CN+JP+TW?format=csv&lastNObservations=12"
)

# 各區塊可接受的最大資料年齡（天）：FSI 日頻；TIC 約落後六週公布、次月才更新；BIS EER 月頻。
MAX_AGE_DAYS: dict[str, int] = {"ofr_fsi": 10, "treasury_tic": 85, "bis_eer": 65}
FX_VALUATION_MAX_AGE_DAYS = 10

# 程式內建範例值：只供從未同步時顯示結構，status=baseline 一律不計分。
DEFAULT_GLOBAL_STRESS_FX: dict[str, Any] = {
    "as_of_date": "2026-12-18",
    "source": "v15_baseline_only",
    "ofr_fsi": {
        "date": "2026-12-16",
        "fsi_total": -1.294,
        "categories": {
            "credit": -0.38,
            "equity_valuation": -0.25,
            "safe_assets": -0.18,
            "funding": -0.22,
            "volatility": -0.264,
        },
        "regions": {
            "us": -0.74,
            "other_advanced": -0.35,
            "emerging_markets": -0.204,
        },
        "status": "baseline",
    },
    "treasury_tic": {
        "as_of_month": "2026-10",
        "holders_usd_bn": {
            "Japan": 1090.0,
            "United Kingdom": 945.0,
            "China, Mainland": 559.0,
            "Belgium": 372.0,
            "Taiwan": 288.0,
        },
        "mom_change_usd_bn": {
            "Japan": -12.4,
            "United Kingdom": 28.5,
            "China, Mainland": -18.2,
            "Belgium": 9.1,
            "Taiwan": 4.2,
        },
        "custody_shift_alert": True,
        "status": "baseline",
    },
    "bis_eer": {
        "date": "2026-11",
        "areas": {
            "CN": {"neer": 113.15, "reer": 91.77, "reer_neer_gap_pct": -18.89},
            "JP": {"neer": 74.20, "reer": 69.80, "reer_neer_gap_pct": -5.93},
            "US": {"neer": 124.50, "reer": 128.40, "reer_neer_gap_pct": 3.13},
            "TW": {"neer": 108.60, "reer": 103.90, "reer_neer_gap_pct": -4.33},
        },
        "status": "baseline",
    },
    "fx_valuation": {
        "usdcny_spot": 7.18,
        "us_5y_pct": 4.35,
        "cn_5y_pct": 1.45,
        "qdii_etf_premium_pct": 8.5,
        "usdjpy_spot": 152.5,
        "us_10y_pct": 4.45,
        "jp_10y_pct": 1.12,
        "usdjpy_20d_chg_pct": -1.8,
        "jgb_vol_bps": 7.5,
        # 這一塊沒有任何同步來源，永遠是內建範例；要計分必須由呼叫端傳入實測值
        "status": "baseline",
    },
}


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s or s in (".", "-", "N/A", "null", "None", "n.a."):
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


# ── 一、純函式官方資料解析器 ────────────────────────────────────────────────

def parse_ofr_fsi_csv(raw_bytes: bytes) -> dict[str, Any]:
    """解析美國財政部 OFR Financial Stress Index CSV（日期 + 5 維度 + 3 區域）。"""
    if not raw_bytes:
        return {"ok": False, "error": "OFR FSI CSV 為空"}
    text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    if not text or text.lstrip().startswith("<"):
        return {"ok": False, "error": "OFR FSI 回傳非 CSV 內容"}

    reader = csv.DictReader(io.StringIO(text))
    rows = [dict(r) for r in reader if isinstance(r, dict)]
    if not rows:
        return {"ok": False, "error": "OFR FSI CSV 無資料列"}

    valid_rows: list[tuple[str, dict[str, Any]]] = []
    for r in rows:
        # 欄位名稱可能為 Date / OFR FSI / Credit / Equity valuation / Safe assets / Funding / Volatility / United States / ...
        lower_map = {str(k).strip().lower(): v for k, v in r.items() if k is not None}
        d = str(lower_map.get("date") or "").strip()[:10]
        fsi = _to_float(lower_map.get("ofr fsi") or lower_map.get("fsi"))
        if len(d) == 10 and fsi is not None:
            valid_rows.append((d, lower_map))

    if not valid_rows:
        return {"ok": False, "error": "OFR FSI 無有效觀測值"}

    valid_rows.sort(key=lambda x: x[0])
    d_latest, m = valid_rows[-1]
    fsi_total = _to_float(m.get("ofr fsi") or m.get("fsi"))

    def _col(name: str) -> float | None:
        v = _to_float(m.get(name))
        return round(v, 4) if v is not None else None

    return {
        "ok": True,
        "date": d_latest,
        "fsi_total": round(fsi_total, 4),
        "categories": {
            "credit": _col("credit"),
            "equity_valuation": _col("equity valuation"),
            "safe_assets": _col("safe assets"),
            "funding": _col("funding"),
            "volatility": _col("volatility"),
        },
        "regions": {
            "us": _col("united states"),
            "other_advanced": _col("other advanced economies"),
            "emerging_markets": _col("emerging markets"),
        },
        "sample_count": len(valid_rows),
        "status": "live",
    }


_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def _tic_header_month(header: str, prev_line: str) -> str:
    """由 TIC 表頭取最新一期 YYYY-MM；認不出月份就回空字串（不得用今天代替）。"""
    m = re.search(r"\b(20\d{2})-(\d{2})\b", header)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    m = re.search(r"\b([A-Za-z]{3})[a-z]*\.?\s+(20\d{2})\b", header)
    if m and m.group(1).lower() in _MONTHS:
        return f"{m.group(2)}-{_MONTHS.index(m.group(1).lower()) + 1:02d}"
    yr = re.search(r"\b(20\d{2})\b", header)
    mo = re.search(r"\b([A-Za-z]{3})\b", prev_line)
    if yr and mo and mo.group(1).lower() in _MONTHS:
        return f"{yr.group(1)}-{_MONTHS.index(mo.group(1).lower()) + 1:02d}"
    return ""


def parse_treasury_tic_mfh_text(raw_bytes: bytes) -> dict[str, Any]:
    """解析美國財政部 TIC Major Foreign Holders 固定欄寬文字檔（mfh.txt / slt_table5.txt）。"""
    if not raw_bytes:
        return {"ok": False, "error": "TIC MFH 文字檔為空"}
    text = raw_bytes.decode("utf-8", errors="replace")
    if text.lstrip().startswith("<"):
        return {"ok": False, "error": "TIC MFH 回傳 HTML 而非文字表"}

    targets = ("Japan", "United Kingdom", "China, Mainland", "Belgium", "Taiwan")
    holders: dict[str, float] = {}
    mom_chg: dict[str, float] = {}
    as_of_month = ""

    lines = text.splitlines()
    for i, line in enumerate(lines):
        s = line.strip()
        if not s:
            continue
        # 表頭的「第一欄月份」就是最新一期；現行表為 `Country<TAB>2026-10`，舊表為月份列在上、年份列在 Country 同列
        if not as_of_month and s.startswith("Country"):
            as_of_month = _tic_header_month(s, lines[i - 1] if i > 0 else "")
        for country in targets:
            if s.startswith(country):
                rest = s[len(country):].strip()
                nums = [_to_float(tok) for tok in re.findall(r"-?\d+(?:,\d+)*(?:\.\d+)?", rest)]
                nums_clean = [x for x in nums if x is not None]
                if nums_clean:
                    holders[country] = round(nums_clean[0], 2)
                    if len(nums_clean) >= 2:
                        mom_chg[country] = round(nums_clean[0] - nums_clean[1], 2)

    if not holders:
        return {"ok": False, "error": "TIC MFH 未解析到主要美債持有國列"}
    if not as_of_month:
        return {"ok": False, "error": "TIC MFH 表頭認不出資料月份，無法判斷新舊"}

    # 託管地偏移警示：中國大陸減持但英國或比利時明顯增持
    cn_chg = mom_chg.get("China, Mainland", 0.0)
    custody_chg = mom_chg.get("United Kingdom", 0.0) + mom_chg.get("Belgium", 0.0)
    custody_shift_alert = (cn_chg < -5.0 and custody_chg > 5.0)

    return {
        "ok": True,
        "as_of_month": as_of_month,
        "holders_usd_bn": holders,
        "mom_change_usd_bn": mom_chg,
        "custody_shift_alert": custody_shift_alert,
        "status": "live",
    }


def parse_bis_eer_csv(raw_bytes: bytes) -> dict[str, Any]:
    """解析 BIS Stats API v2 WS_EER SDMX CSV，計算各國 NEER vs REER 結構性背離（%）。"""
    if not raw_bytes:
        return {"ok": False, "error": "BIS EER CSV 為空"}
    text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    if not text or text.lstrip().startswith("<"):
        return {"ok": False, "error": "BIS EER 回傳非 CSV"}

    reader = csv.DictReader(io.StringIO(text))
    by_key: dict[tuple[str, str], list[tuple[str, float]]] = {}
    for r in reader:
        if not isinstance(r, dict):
            continue
        area = str(r.get("REF_AREA") or r.get("ref_area") or "").strip().upper()
        eer_type = str(r.get("EER_TYPE") or r.get("eer_type") or "").strip().upper()  # N=NEER, R=REER
        d = str(r.get("TIME_PERIOD") or r.get("time_period") or "").strip()
        v = _to_float(r.get("OBS_VALUE") or r.get("obs_value"))
        if area and eer_type in ("N", "R") and d and v is not None:
            by_key.setdefault((area, eer_type), []).append((d, v))

    if not by_key:
        return {"ok": False, "error": "BIS EER CSV 無有效觀測列"}

    areas_out: dict[str, dict[str, float]] = {}
    all_dates: list[str] = []
    area_names = sorted({a for a, _ in by_key.keys()})
    for area in area_names:
        n_pts = sorted(by_key.get((area, "N"), []), key=lambda x: x[0])
        r_pts = sorted(by_key.get((area, "R"), []), key=lambda x: x[0])
        if not n_pts and not r_pts:
            continue
        # NEER 與 REER 必須是同一個月才能相減
        n_map, r_map = dict(n_pts), dict(r_pts)
        common = sorted(set(n_map) & set(r_map))
        if not common:
            continue
        d_common = common[-1]
        neer, reer = n_map[d_common], r_map[d_common]
        if neer <= 0:
            continue
        all_dates.append(d_common)
        areas_out[area] = {
            "neer": round(neer, 2),
            "reer": round(reer, 2),
            "reer_neer_gap_pct": round((reer - neer) / neer * 100.0, 2),
            "month": d_common,
        }

    if not areas_out:
        return {"ok": False, "error": "BIS EER 沒有同月份的 NEER／REER 配對"}
    return {
        "ok": True,
        "date": min(all_dates),
        "areas": areas_out,
        "status": "live",
    }


# ── 二、多極匯率估值、影子資本管制與日圓套利平倉模型 ────────────────────────

def compute_uip_fair_fx(
    spot: float,
    r_us_pct: float,
    r_dom_pct: float,
    years: float = 5.0,
) -> dict[str, float]:
    """無拋補利率平價遠期折價公式：Fair_FX = Spot * ((1 + r_us) / (1 + r_dom))^n。"""
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in (spot, r_us_pct, r_dom_pct, years)):
        return {"fair_fx": 0.0, "implied_depreciation_pct": 0.0, "rate_spread_bps": 0.0}
    if spot <= 0 or years <= 0:
        return {"fair_fx": 0.0, "implied_depreciation_pct": 0.0, "rate_spread_bps": 0.0}
    r_us = r_us_pct / 100.0
    r_dom = r_dom_pct / 100.0
    if (1.0 + r_dom) <= 0:
        return {"fair_fx": round(spot, 4), "implied_depreciation_pct": 0.0, "rate_spread_bps": 0.0}
    try:
        factor = ((1.0 + r_us) / (1.0 + r_dom)) ** years
        fair_fx = spot * factor
    except OverflowError:
        return {"fair_fx": 0.0, "implied_depreciation_pct": 0.0, "rate_spread_bps": round((r_us_pct - r_dom_pct) * 100.0, 1)}
    if not math.isfinite(fair_fx) or not math.isfinite(factor):
        return {"fair_fx": 0.0, "implied_depreciation_pct": 0.0, "rate_spread_bps": round((r_us_pct - r_dom_pct) * 100.0, 1)}
    depr_pct = (factor - 1.0) * 100.0
    return {
        "fair_fx": round(fair_fx, 4),
        "implied_depreciation_pct": round(depr_pct, 2),
        "rate_spread_bps": round((r_us_pct - r_dom_pct) * 100.0, 1),
    }


def compute_shadow_fx_from_etf_premium(
    official_spot: float,
    etf_premium_pct: float,
) -> dict[str, float]:
    """由境內跨境 ETF（如 QDII 納指 ETF）市價相對 NAV 溢價反推影子資本管制匯率。"""
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in (official_spot, etf_premium_pct)):
        return {"shadow_fx": 0.0, "capital_control_wedge_pct": 0.0}
    if official_spot <= 0:
        return {"shadow_fx": 0.0, "capital_control_wedge_pct": 0.0}
    prem = max(-50.0, min(100.0, float(etf_premium_pct)))
    shadow_fx = official_spot * (1.0 + prem / 100.0)
    return {
        "shadow_fx": round(shadow_fx, 4),
        "capital_control_wedge_pct": round(prem, 2),
    }


def compute_yen_carry_unwind_pressure(
    us_10y_pct: float,
    jp_10y_pct: float,
    usdjpy_20d_chg_pct: float,
    jgb_vol_bps: float = 7.5,
) -> dict[str, Any]:
    """量化日圓套利平倉（Yen Carry Trade Unwind）對全球科技股與亞股的邊際衝擊分數（0–100）。"""
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in (us_10y_pct, jp_10y_pct, usdjpy_20d_chg_pct, jgb_vol_bps)):
        return {
            "us_jp_10y_spread_pct": 0.0,
            "usdjpy_20d_chg_pct": 0.0,
            "jgb_vol_bps": 0.0,
            "unwind_pressure_score": 0.0,
            "state": "NO_DATA",
        }
    spread_pct = us_10y_pct - jp_10y_pct
    score = 0.0
    # 日圓急升（USD/JPY 20 日大跌）觸發槓桿套利強制平倉
    if usdjpy_20d_chg_pct <= -5.0:
        score += 45.0
    elif usdjpy_20d_chg_pct <= -2.5:
        score += 24.0
    elif usdjpy_20d_chg_pct <= -1.0:
        score += 10.0

    # 美日 10Y 利差收斂至 2.5% 以下降低套利緩衝
    if spread_pct <= 2.0:
        score += 30.0
    elif spread_pct <= 3.0:
        score += 15.0

    # JGB 殖利率波動放大（BOJ 縮表或升息衝擊）
    if jgb_vol_bps >= 15.0:
        score += 25.0
    elif jgb_vol_bps >= 10.0:
        score += 12.0

    score = round(min(100.0, max(0.0, score)), 1)
    if score >= 60.0:
        state = "HIGH_UNWIND_RISK"
    elif score >= 30.0:
        state = "ELEVATED_WATCH"
    else:
        state = "CONTAINED"

    return {
        "us_jp_10y_spread_pct": round(spread_pct, 3),
        "usdjpy_20d_chg_pct": round(usdjpy_20d_chg_pct, 2),
        "jgb_vol_bps": round(jgb_vol_bps, 2),
        "unwind_pressure_score": score,
        "state": state,
    }


def score_global_stress_fx(snapshot: dict[str, Any] | None = None, *, today: dt.date | None = None) -> dict[str, Any]:
    """綜合 OFR FSI、TIC 美債流向、BIS REER/NEER 與多極匯率模型輸出結構化壓力評估。

    只採用實際抓到且未過期的區塊；缺資料時狀態為 NO_DATA、對數勝算為 0，不以內建值代替。
    """
    snap = snapshot if isinstance(snapshot, dict) else load_global_stress_fx_snapshot()
    fsi = prov.usable(snap.get("ofr_fsi"), max_age_days=MAX_AGE_DAYS["ofr_fsi"], today=today)
    tic = prov.usable(snap.get("treasury_tic"), max_age_days=MAX_AGE_DAYS["treasury_tic"], today=today)
    eer = prov.usable(snap.get("bis_eer"), max_age_days=MAX_AGE_DAYS["bis_eer"], today=today)
    fxv = prov.usable(snap.get("fx_valuation"), max_age_days=FX_VALUATION_MAX_AGE_DAYS, today=today)

    fsi_val = _to_float(fsi.get("fsi_total"))
    spot, us5, cn5, qdii = (_to_float(fxv.get(k)) for k in ("usdcny_spot", "us_5y_pct", "cn_5y_pct", "qdii_etf_premium_pct"))
    uip = compute_uip_fair_fx(spot, us5, cn5, years=5.0) if None not in (spot, us5, cn5) else None
    shadow = compute_shadow_fx_from_etf_premium(spot, qdii) if None not in (spot, qdii) else None
    us10, jp10, jpy20, jgbv = (_to_float(fxv.get(k)) for k in ("us_10y_pct", "jp_10y_pct", "usdjpy_20d_chg_pct", "jgb_vol_bps"))
    if None not in (us10, jp10, jpy20, jgbv):
        yen_carry = compute_yen_carry_unwind_pressure(us10, jp10, jpy20, jgbv)
    else:
        yen_carry = {"us_jp_10y_spread_pct": None, "usdjpy_20d_chg_pct": None, "jgb_vol_bps": None,
                     "unwind_pressure_score": None, "state": "NO_DATA"}

    # OFR FSI 壓力分級（0 為長期平均；> +2.5 警戒；> +6.0 危機）
    if fsi_val is None:
        fsi_regime = "NO_DATA"
        delta = 0.0
    elif fsi_val >= 6.0:
        fsi_regime = "CRISIS_STRESS"
        delta = -0.35
    elif fsi_val >= 2.5:
        fsi_regime = "ELEVATED_STRESS"
        delta = -0.20
    elif fsi_val >= 0.5:
        fsi_regime = "MILD_TENSION"
        delta = -0.06
    else:
        fsi_regime = "CALM_BELOW_AVG"
        delta = 0.05

    if yen_carry["state"] == "HIGH_UNWIND_RISK":
        delta -= 0.18
    elif yen_carry["state"] == "ELEVATED_WATCH":
        delta -= 0.06

    # 找出 OFR FSI 最大壓力貢獻維度與區域
    raw_cats = fsi.get("categories") if isinstance(fsi.get("categories"), dict) else {}
    raw_regs = fsi.get("regions") if isinstance(fsi.get("regions"), dict) else {}
    cats = {k: v for k, raw in raw_cats.items() if (v := _to_float(raw)) is not None}
    regs = {k: v for k, raw in raw_regs.items() if (v := _to_float(raw)) is not None}
    top_cat = max(cats.items(), key=lambda kv: kv[1])[0] if cats else "none"
    top_reg = max(regs.items(), key=lambda kv: kv[1])[0] if regs else "none"

    return {
        "schema_version": "u6_global_stress_fx_v15",
        "as_of_date": snap.get("as_of_date"),
        "source": snap.get("source"),
        "data_available": fsi_val is not None,
        "ofr_fsi_total": round(fsi_val, 4) if fsi_val is not None else None,
        "ofr_fsi_regime": fsi_regime,
        "ofr_top_stress_category": top_cat,
        "ofr_top_stress_region": top_reg,
        "ofr_categories": cats,
        "ofr_regions": regs,
        "tic_custody_shift_alert": bool(tic["custody_shift_alert"]) if "custody_shift_alert" in tic else None,
        "tic_as_of_month": tic.get("as_of_month"),
        "tic_holders_usd_bn": tic.get("holders_usd_bn") or {},
        "bis_eer_areas": eer.get("areas") or {},
        "uip_cny_5y": uip,
        "shadow_cny_qdii": shadow,
        "yen_carry_pressure": yen_carry,
        "log_odds_delta": round(max(-0.50, min(0.15, delta)), 4),
    }


# ── 三、故障隔離同步與快照讀寫 ──────────────────────────────────────────────

MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MB 單次回應上限，防止異常端點造成記憶體耗盡


def _fetch_bytes(url: str, timeout: float = 8.0) -> bytes:
    if not str(url).lower().startswith("https://"):
        raise ValueError(f"僅允許 HTTPS 官方端點：{url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(data) > MAX_RESPONSE_BYTES:
            raise ValueError(f"回應超過 {MAX_RESPONSE_BYTES} 位元組上限")
        return data


def load_global_stress_fx_snapshot(path: Path = GLOBAL_STRESS_FX_FILE) -> dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "ofr_fsi" in data:
                return data
        except Exception:
            pass
    return json.loads(json.dumps(DEFAULT_GLOBAL_STRESS_FX))


def sync_global_stress_fx(
    out_path: Path | None = GLOBAL_STRESS_FX_FILE,
    timeout: float = 8.0,
    fetcher: Any = None,
) -> dict[str, Any]:
    """逐一故障隔離同步 OFR FSI、US Treasury TIC、BIS EER，抓不到的區塊沿用上次實測值並標 cached；從未抓到則不計分。"""
    fetch = fetcher or _fetch_bytes
    snap = load_global_stress_fx_snapshot(out_path) if (out_path and out_path.exists()) else json.loads(json.dumps(DEFAULT_GLOBAL_STRESS_FX))
    errors: dict[str, str] = {}
    live_count = 0
    prov.demote_live_to_cached(snap, MAX_AGE_DAYS)
    # fx_valuation 沒有同步來源；舊快照若沒標狀態，一律視為內建範例
    if isinstance(snap.get("fx_valuation"), dict):
        snap["fx_valuation"].setdefault("status", prov.BASELINE)

    try:
        fsi_res = parse_ofr_fsi_csv(fetch(OFR_FSI_CSV_URL, timeout=timeout))
        if fsi_res.get("ok"):
            snap["ofr_fsi"] = {k: v for k, v in fsi_res.items() if k != "ok"}
            live_count += 1
        else:
            errors["ofr_fsi"] = str(fsi_res.get("error"))
    except Exception as e:
        errors["ofr_fsi"] = str(e)

    try:
        tic_res = parse_treasury_tic_mfh_text(fetch(US_TREASURY_TIC_MFH_URL, timeout=timeout))
        if tic_res.get("ok"):
            snap["treasury_tic"] = {k: v for k, v in tic_res.items() if k != "ok"}
            live_count += 1
        else:
            errors["treasury_tic"] = str(tic_res.get("error"))
    except Exception as e:
        errors["treasury_tic"] = str(e)

    try:
        eer_res = parse_bis_eer_csv(fetch(BIS_EER_V2_CSV_URL, timeout=timeout))
        if eer_res.get("ok"):
            snap["bis_eer"] = {k: v for k, v in eer_res.items() if k != "ok"}
            live_count += 1
        else:
            errors["bis_eer"] = str(eer_res.get("error"))
    except Exception as e:
        errors["bis_eer"] = str(e)

    prov.summarize_sources(snap, MAX_AGE_DAYS, version="v15", baseline_as_of=DEFAULT_GLOBAL_STRESS_FX["as_of_date"])
    snap["fetched_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds") if live_count else None
    snap["live_sources_count"] = live_count
    snap["sync_errors"] = errors

    if out_path is not None:
        prov.atomic_write_json(out_path, snap)
    return snap
