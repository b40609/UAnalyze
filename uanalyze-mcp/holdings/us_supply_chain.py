"""OpenCIO 5.5 B1：美股關鍵客戶 SEC EDGAR 官方 XBRL 連動引擎（免金鑰、純確定性單季還原）。

核心職責：
1. 直連美國證管會 SEC EDGAR 官方免費公開 API（`data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json`），
   嚴格遵守白名單、Fair Access User-Agent 與 0.25s 節流（遠低於 SEC 10 req/s 上限）。
2. 追蹤 7 家台股科技鏈最核心的美股領先客戶：
   - 四大雲端巨頭（CSP）：MSFT、GOOGL、AMZN、META（核心指標：單季 CAPEX 總額、YoY/QoQ 斜率、CAPEX 佔營收強度）
   - 三大 AI／先進封裝晶片龍頭：NVDA、AMD、AVGO（核心指標：期末存貨、存銷比 Inventory/Revenue 與毛利率）
3. 精準處理美股非曆年制會計年度（MSFT 6 月底、NVDA 1 月底、AVGO 11 月初）與現金流量表 YTD 累計拆分：
   僅以相同會計年度起點（start 日誤差 <= 3 天）且區間差為 1 季（75～108 天）之累計值相減還原真實單季，
   絕不把 9M/12M 滾動累計誤當單季！
4. 提供台股 16 條細分供應鏈之對應美股領先錨點（`get_us_anchor_for_chain`），無縫串接供應鏈 PK 與研究工作檯。

嚴格遵守：零買賣推介禁語、零 LaTeX 數學語法、100% 官方公開數據確定性計算。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.us_supply_chain --sync
  python -X utf8 -m holdings.us_supply_chain
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import tempfile
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app_config
from public_data import PublicHttp  # noqa: E402
from .store import Store


def _load_edgar():
    """延遲匯入選配 MIT 套件 edgartools（避免 import 模組或離線測試時觸碰 ~/.edgar）。"""
    try:
        import edgar as _mod
        return _mod
    except Exception:
        return None

DISCLAIMER = (
    "免責聲明：本美股關鍵客戶財報與供應鏈連動分析完全由美國 SEC EDGAR 官方 XBRL 公開申報資料確定性還原，"
    "僅供產業景氣與資本支出趨勢研究參考，不構成任何投資推介或買賣建議。"
)

SEC_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"

# 7 家台股 AI／半導體／伺服器供應鏈最關鍵美股客戶（CIK 皆經 2026-11-24 一手實測驗證）
# 注意：tw_chains 嚴格對齊 peers.SUPPLY_CHAINS 的真實供應鏈 ID，並由單元測試契約強制守門
US_CUSTOMERS: dict[str, dict[str, Any]] = {
    "MSFT": {
        "ticker": "MSFT", "cik": "0000789019", "name": "Microsoft（微軟）", "group": "csp",
        "fy_end_month": 6, "fiscal_note": "會計年度 7/1～6/30",
        "tw_chains": [
            "ai_server_mech", "liquid_cooling", "ccl_pcb", "cpo_optical",
            "cowos_equip", "foundry_osat", "ic_design_ip", "connector_cable", "heavy_power",
        ],
    },
    "GOOGL": {
        "ticker": "GOOGL", "cik": "0001652044", "name": "Alphabet（Google）", "group": "csp",
        "fy_end_month": 12, "fiscal_note": "曆年制 1/1～12/31",
        "tw_chains": [
            "ai_server_mech", "ic_design_ip", "ccl_pcb", "cpo_optical",
            "liquid_cooling", "cowos_equip", "foundry_osat", "connector_cable", "heavy_power",
        ],
    },
    "AMZN": {
        "ticker": "AMZN", "cik": "0001018724", "name": "Amazon（AWS）", "group": "csp",
        "fy_end_month": 12, "fiscal_note": "曆年制 1/1～12/31",
        "tw_chains": [
            "ai_server_mech", "ic_design_ip", "ccl_pcb", "cpo_optical",
            "liquid_cooling", "foundry_osat", "connector_cable", "heavy_power",
        ],
    },
    "META": {
        "ticker": "META", "cik": "0001326801", "name": "Meta Platforms", "group": "csp",
        "fy_end_month": 12, "fiscal_note": "曆年制 1/1～12/31",
        "tw_chains": [
            "ai_server_mech", "liquid_cooling", "cpo_optical", "ccl_pcb",
            "ic_design_ip", "foundry_osat", "connector_cable", "heavy_power",
        ],
    },
    "NVDA": {
        "ticker": "NVDA", "cik": "0001045810", "name": "NVIDIA（輝達）", "group": "chip",
        "fy_end_month": 1, "fiscal_note": "會計年度約 1 月底結算",
        "tw_chains": [
            "foundry_osat", "cowos_equip", "liquid_cooling", "ccl_pcb", "abf_substrate",
            "ai_server_mech", "cpo_optical", "connector_cable", "memory_cycle", "spec_chem_semi",
        ],
    },
    "AMD": {
        "ticker": "AMD", "cik": "0000002488", "name": "AMD（超微）", "group": "chip",
        "fy_end_month": 12, "fiscal_note": "52/53 週曆年制",
        "tw_chains": [
            "foundry_osat", "cowos_equip", "abf_substrate", "ai_server_mech",
            "ccl_pcb", "liquid_cooling", "connector_cable", "memory_cycle", "spec_chem_semi",
        ],
    },
    "AVGO": {
        "ticker": "AVGO", "cik": "0001730168", "name": "Broadcom（博通）", "group": "chip",
        "fy_end_month": 10, "fiscal_note": "會計年度約 10 月底／11 月初結算",
        "tw_chains": [
            "ic_design_ip", "foundry_osat", "cpo_optical", "abf_substrate",
            "cowos_equip", "ccl_pcb", "connector_cable",
        ],
    },
    # 5.7 候選 1 擴充：AI 水冷電力、高速交換器與 HBM 記憶體美股領先節點（CIK 皆經 2026-11-27 edgartools 一手驗證）
    "VRT": {
        "ticker": "VRT", "cik": "0001674101", "name": "Vertiv（維諦水冷電力）", "group": "infra",
        "fy_end_month": 12, "fiscal_note": "曆年制 1/1～12/31",
        "tw_chains": [
            "liquid_cooling", "ai_server_mech", "heavy_power", "connector_cable",
        ],
    },
    "ANET": {
        "ticker": "ANET", "cik": "0001596532", "name": "Arista Networks（AI 交換器）", "group": "infra",
        "fy_end_month": 12, "fiscal_note": "曆年制 1/1～12/31",
        "tw_chains": [
            "cpo_optical", "ccl_pcb", "connector_cable", "ai_server_mech",
        ],
    },
    "MU": {
        "ticker": "MU", "cik": "0000723125", "name": "Micron（美光 HBM/DRAM）", "group": "infra",
        "fy_end_month": 8, "fiscal_note": "會計年度約 8 月底結算",
        "tw_chains": [
            "memory_cycle", "cowos_equip", "abf_substrate", "spec_chem_semi",
        ],
    },
}

# 反向索引：台股細分供應鏈 ID -> 對應美股領先客戶代號清單（供跨模組枚舉一致性契約直接驗證）
CHAIN_TO_US_ANCHORS: dict[str, list[str]] = {}
for _tk, _info in US_CUSTOMERS.items():
    for _cid in _info["tw_chains"]:
        CHAIN_TO_US_ANCHORS.setdefault(_cid, []).append(_tk)

LEGACY_CHAIN_ALIASES: dict[str, str] = {
    "ai_server_odm": "ai_server_mech",
    "ai_power_rack": "ai_server_mech",
    "asic_ip": "ic_design_ip",
    "semicap_test": "foundry_osat",
}

# 依 2026-11-24 SEC EDGAR 一手實測彙整之 US-GAAP XBRL 科目候選群組
_REV_TAGS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
)
_CAPEX_TAGS = (
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsToAcquireProductiveAssets",
    "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
)
_COGS_TAGS = (
    "CostOfGoodsAndServicesSold",
    "CostOfRevenue",
    "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization",
)
_INV_TAGS = ("InventoryNet",)
_INV_FG_TAGS = ("InventoryFinishedGoodsNetOfReserves",)


def _parse_iso(s: str | None) -> dt.date | None:
    if not s or len(s) < 10:
        return None
    try:
        return dt.date.fromisoformat(s[:10])
    except ValueError:
        return None


def _versioned_facts(gaap, as_of):
    """在選標籤與累計差分前切斷未來申報。同值重列沿用首次可見日。"""
    if as_of is not None:
        as_of = dt.date.fromisoformat(as_of).isoformat()
    out = {}
    for tag in set(_REV_TAGS + _CAPEX_TAGS + _COGS_TAGS + _INV_TAGS + _INV_FG_TAGS):
        groups = {}
        for item in (gaap.get(tag, {}).get("units") or {}).get("USD", []):
            filed = item.get("filed") or ""
            if item.get("form") not in ("10-K", "10-K/A", "10-Q", "10-Q/A"):
                continue
            if (not _parse_iso(filed) or not _parse_iso(item.get("end"))
                    or filed < item["end"] or (as_of and filed > as_of)):
                continue
            if not isinstance(item.get("val"), (int, float)) or not math.isfinite(item["val"]):
                continue
            groups.setdefault((item.get("start"), item.get("end")), []).append(item)
        selected = []
        for versions in groups.values():
            versions.sort(key=lambda v: (v["filed"], v.get("accn", ""), v["form"], v["val"]))
            changes = []
            for v in versions:
                if not changes or v["val"] != changes[-1]["val"]:
                    changes.append(v)
            last = changes[-1]
            selected.append({**last, "versions": [
                {k: v.get(k) for k in ("filed", "accn", "form", "val")} for v in versions
            ], "ambiguous": len(changes) > 1 and changes[-2]["filed"] == last["filed"]})
        out[tag] = {"units": {"USD": selected}}
    return out


def _collect_duration_facts(gaap: dict[str, Any], tags: tuple[str, ...]) -> list[dict[str, Any]]:
    """從多個候選 US-GAAP tag 蒐集全部 10-Q/10-K 區間流量紀錄，依 (start, end) 去重並保留最新申報值。"""
    # 若多 tag 同期間同時出現，優先取申報日較新、同日則按 tags 順序優先
    by_span: dict[tuple[str, str], tuple[str, int, dict[str, Any]]] = {}
    for prio, tag in enumerate(tags):
        node = gaap.get(tag)
        if not node:
            continue
        for item in (node.get("units") or {}).get("USD", []):
            form = str(item.get("form") or "")
            if form not in ("10-Q", "10-K", "10-Q/A", "10-K/A"):
                continue
            st = item.get("start")
            ed = item.get("end")
            val = item.get("val")
            if not st or not ed or val is None:
                continue
            d_st, d_ed = _parse_iso(st), _parse_iso(ed)
            if not d_st or not d_ed or d_ed <= d_st:
                continue
            days = (d_ed - d_st).days
            if days < 70 or days > 390:
                continue
            filed = str(item.get("filed") or "")
            key = (st[:10], ed[:10])
            rec = {
                "start": st[:10], "end": ed[:10], "days": days,
                "val": float(val), "filed": filed, "form": form,
                "fy": item.get("fy"), "fp": item.get("fp"), "tag": tag,
                "versions": item.get("versions", []), "conflict": item.get("ambiguous", False),
            }
            old = by_span.get(key)
            if old is None or (filed, -prio) > (old[0], -old[1]):
                by_span[key] = (filed, prio, rec)
    return [v[2] for v in by_span.values()]


def _derive_standalone_quarters(facts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """將混合了單季（~90 天）與累計（6M/9M/12M）之 XBRL 流量事實精準還原為真實單季字典 {end_date: rec}。"""
    standalone: dict[str, dict[str, Any]] = {}
    multi: list[dict[str, Any]] = []

    for r in facts:
        if 75 <= r["days"] <= 108:
            cur = standalone.get(r["end"])
            if cur is None or r["filed"] > cur["filed"]:
                standalone[r["end"]] = r
        elif 160 <= r["days"] <= 390:
            multi.append(r)

    # 依起迄區間整理所有候選（含單季與多季累計），供相同 start 日差分還原缺席之單季（例如 Q2/Q3/Q4 現金流 CAPEX）
    all_by_start: list[dict[str, Any]] = list(standalone.values()) + multi
    # 由短區間到長區間排序，確保 Q2/Q3/Q4 皆可找到剛好少 1 季（75~108 天）的前期同起點累計
    multi.sort(key=lambda x: (x["end"], x["days"]))
    for cur in multi:
        ed = cur["end"]
        if ed in standalone:
            continue
        c_st = _parse_iso(cur["start"])
        c_ed = _parse_iso(ed)
        if not c_st or not c_ed:
            continue
        # 尋找起點相同（±3 天，相容 52/53 週財報）且結束日早於 cur 約一季（75～108 天）的前期累計
        best_prev = None
        best_diff = 999
        for cand in all_by_start:
            if cand["end"] >= ed or cand["days"] >= cur["days"]:
                continue
            if cand.get("tag") != cur.get("tag"):
                continue
            p_st = _parse_iso(cand["start"])
            p_ed = _parse_iso(cand["end"])
            if not p_st or not p_ed:
                continue
            if abs((c_st - p_st).days) > 3:
                continue
            span = (c_ed - p_ed).days
            if 75 <= span <= 108:
                # 優先選同 tag 或最接近 91 天且申報日最新
                score_d = abs(span - 91)
                if best_prev is None or score_d < best_diff or (score_d == best_diff and cand["filed"] > best_prev["filed"]):
                    best_prev = cand
                    best_diff = score_d
        if best_prev is not None:
            q_val = cur["val"] - best_prev["val"]
            conflict = (best_prev["filed"] > cur["filed"] or best_prev.get("conflict")
                        or cur.get("conflict"))
            standalone[ed] = {
                "start": best_prev["end"],
                "end": ed,
                "days": (c_ed - _parse_iso(best_prev["end"])).days,
                "val": q_val,
                "filed": max(cur["filed"], best_prev["filed"]),
                "conflict": bool(conflict),
                "versions": cur.get("versions", []),
                "base_versions": best_prev.get("versions", []),
                "form": cur["form"],
                "fy": cur.get("fy"),
                "fp": "Q4" if cur["days"] >= 340 else cur.get("fp"),
                "tag": cur["tag"],
                "derived": True,
            }
    return standalone


def _collect_instant_facts(gaap: dict[str, Any], tags: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    """蒐集資產負債表期末存量（如存貨 InventoryNet），每個 end_date 取最新申報日。"""
    out: dict[str, dict[str, Any]] = {}
    for prio, tag in enumerate(tags):
        node = gaap.get(tag)
        if not node:
            continue
        for item in (node.get("units") or {}).get("USD", []):
            form = str(item.get("form") or "")
            if form not in ("10-Q", "10-K", "10-Q/A", "10-K/A"):
                continue
            ed = item.get("end")
            val = item.get("val")
            if not ed or val is None or _parse_iso(ed) is None:
                continue
            key = ed[:10]
            filed = str(item.get("filed") or "")
            old = out.get(key)
            if old is None or (filed, -prio) > (old["filed"], -old["_prio"]):
                out[key] = {
                    "end": key, "val": float(val), "filed": filed, "form": form,
                    "tag": tag, "versions": item.get("versions", []),
                    "conflict": item.get("ambiguous", False),
                    "fy": item.get("fy"), "fp": item.get("fp"), "_prio": prio,
                }
    return out


def _calendar_quarter_label(end_date: str) -> str:
    """將季末日期映射到最接近的標準曆年季別標籤（例如 2026-07-26 → 2026Q2、2026-08-02 → 2026Q2、2026-09-30 → 2026Q3），
    便於跨不同會計年度之公司對齊比較。"""
    d = _parse_iso(end_date)
    if not d:
        return end_date
    # 若季末落在月初前 7 天（如 8/02、11/02、2/01、5/03），往前歸屬上一個結束月份
    ref = d - dt.timedelta(days=10) if d.day <= 10 else d
    q = (ref.month - 1) // 3 + 1
    return f"{ref.year}Q{q}"


def _fiscal_quarter_from_end(end_date: str, fy_end_month: int = 12) -> str:
    """純由季末日期 end_date 與公司會計年度結束月推算正確 FYxxQy，絕不受 SEC 隔年 10-Q 比較欄 fy/fp 汙染。"""
    d = _parse_iso(end_date)
    if not d:
        return end_date
    ref = d - dt.timedelta(days=10) if d.day <= 10 else d
    cal_q = f"{ref.year}Q{(ref.month - 1) // 3 + 1}"
    # 計算距離會計年度起點之月份序（1..12）
    offset_m = (ref.month - fy_end_month - 1) % 12 + 1
    fq = (offset_m - 1) // 3 + 1
    if fy_end_month == 12:
        fy = ref.year
    elif fy_end_month <= 5:
        # 例 NVDA（1 月底結算）：2026-07 屬於 2027-01 結算之 FY27
        fy = ref.year + 1 if ref.month > fy_end_month else ref.year
    else:
        # 例 MSFT（6 月底）、AVGO（10 月底）：季末月大於結算月歸屬下一財年
        fy = ref.year + 1 if ref.month > fy_end_month else ref.year
    return f"{cal_q} (FY{str(fy)[-2:]}Q{fq})"


def parse_sec_companyfacts(raw: bytes, ticker: str, src: str, *, keep_quarters: int = 12, as_of: str | None = None) -> list[dict[str, Any]]:
    """純函式：將 SEC EDGAR companyfacts JSON 解析並還原為最近 N 季真實單季列（單位：百萬美元）。"""
    j = json.loads(raw.decode("utf-8"))
    gaap = _versioned_facts((j.get("facts") or {}).get("us-gaap") or {}, as_of)

    rev_q = _derive_standalone_quarters(_collect_duration_facts(gaap, _REV_TAGS))
    capex_q = _derive_standalone_quarters(_collect_duration_facts(gaap, _CAPEX_TAGS))
    cogs_q = _derive_standalone_quarters(_collect_duration_facts(gaap, _COGS_TAGS))
    inv_end = _collect_instant_facts(gaap, _INV_TAGS)
    inv_fg = _collect_instant_facts(gaap, _INV_FG_TAGS)

    all_ends = sorted(set(rev_q.keys()) | set(capex_q.keys()))
    if not all_ends:
        return []
    recent_ends = all_ends[-keep_quarters:]
    tk_u = ticker.upper()
    fy_end_m = (US_CUSTOMERS.get(tk_u) or {}).get("fy_end_month", 12)
    rows: list[dict[str, Any]] = []
    for ed in recent_ends:
        r_rec = rev_q.get(ed)
        c_rec = capex_q.get(ed)
        g_rec = cogs_q.get(ed)
        i_rec = inv_end.get(ed)
        fg_rec = inv_fg.get(ed)
        if not r_rec and not c_rec:
            continue

        inputs = dict(revenue=r_rec, capex=c_rec, cogs=g_rec, inventory=i_rec, finished=fg_rec)
        conflicts = [k for k, v in inputs.items() if v and v.get("conflict")]
        provenance = {k: {key: v.get(key) for key in ("tag", "filed", "versions", "base_versions")}
                      for k, v in inputs.items() if v}
        primary = r_rec or c_rec
        filed = max(v["filed"] for v in inputs.values() if v)
        r_rec, c_rec, g_rec, i_rec, fg_rec = [
            None if k in conflicts else v for k, v in inputs.items()
        ]
        rev_m = round(r_rec["val"] / 1e6, 2) if r_rec else None
        # SEC PaymentsToAcquire... 正常為正現金流出；若差分得出負值（通常為重編異常），誠實留 None 不盲目 abs()
        capex_m = None
        if c_rec is not None:
            if c_rec.get("derived") and c_rec["val"] < 0:
                capex_m = None
            else:
                capex_m = round(abs(c_rec["val"]) / 1e6, 2)
        cogs_m = round(g_rec["val"] / 1e6, 2) if g_rec else None
        inv_m = round(i_rec["val"] / 1e6, 2) if i_rec else None
        fg_m = round(fg_rec["val"] / 1e6, 2) if fg_rec else None

        capex_int = round(capex_m / rev_m * 100.0, 2) if (capex_m is not None and rev_m and rev_m > 0) else None
        inv_ratio = round(inv_m / rev_m, 3) if (inv_m is not None and rev_m and rev_m > 0) else None
        fiscal_lbl = _fiscal_quarter_from_end(ed, fy_end_m)

        rows.append({
            "ticker": tk_u,
            "end_date": ed,
            "fiscal_label": fiscal_lbl,
            "form": primary.get("form") or "",
            "rev_q": rev_m,
            "capex_q": capex_m,
            "cogs_q": cogs_m,
            "inv_end": inv_m,
            "inv_fg": fg_m,
            "capex_intensity_pct": capex_int,
            "inv_to_sales_ratio": inv_ratio,
            "filed": filed,
            "src": src,
            "conflicts": conflicts,
            "provenance": provenance,
            "unit": "USD million", "as_of": as_of,
        })
    return rows


_SEG_ALLOWED_AXES = (
    "ProductOrServiceAxis",
    "StatementBusinessSegmentsAxis",
    "ConsolidationItemsAxis",
)
_SEG_SKIP_LABELS = frozenset({
    "operating segments", "total", "total revenue", "total net sales", "revenue",
    "net sales", "unallocated", "eliminations", "intersegment eliminations",
    "corporate and other", "corporate, non-segment", "reconciling items", "all other",
})
_PERIOD_COL_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:\s*\(([^)]+)\))?$")


def _safe_float(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        fv = float(v)
        return fv if math.isfinite(fv) else None  # NaN / Inf 守門
    except (TypeError, ValueError):
        return None


def parse_edgartools_income_segments(
    records: list[dict[str, Any]],
    period_cols: list[str],
    ticker: str,
    *,
    form: str = "10-Q",
    filed: str = "",
    src: str = "edgartools:linkbase",
    max_segments: int = 6,
) -> list[dict[str, Any]]:
    """純函式（100% 離線可測）：從 edgartools Presentation Linkbase 損益表 DataFrame 紀錄抽取部門級單季營收與年增率。

    只截取「營收主列」與「營業成本／毛利主列」之間的業務／產品維度列，避免誤抓營業利益部門列或地區分佈列。
    """
    if not records or not period_cols:
        return []

    # 單季欄排除累計和全年。年報缺明確季度時，不當作第四季。
    parsed_cols: list[tuple[str, str, str]] = []  # (col_name, iso_date, tag)
    for col in period_cols:
        m = _PERIOD_COL_RE.match(str(col).strip())
        if not m:
            continue
        iso_d, tag = m.group(1), (m.group(2) or "").upper()
        if "YTD" in tag or "FY" in tag or (not tag and form.startswith("10-K")):
            continue
        parsed_cols.append((col, iso_d, tag))
    if not parsed_cols:
        return []
    q_cols = [c for c in parsed_cols if re.match(r"^Q[1-4]$", c[2])]
    use_cols = q_cols if q_cols else parsed_cols
    use_cols.sort(key=lambda x: x[1], reverse=True)
    cur_col, cur_end, _ = use_cols[0]
    d_cur = _parse_iso(cur_end)

    yoy_col: str | None = None
    if d_cur:
        best_err = 35
        for col, iso_d, _ in use_cols[1:]:
            d_cand = _parse_iso(iso_d)
            if not d_cand or d_cand >= d_cur:
                continue
            err = abs((d_cur - d_cand).days - 365)
            if err < best_err:
                best_err = err
                yoy_col = col

    # 找出總營收主列位置與營業成本／毛利截斷位置（杜絕誤讀下方 Operating Income 部門列）
    rev_idx: int | None = None
    total_rev_usd: float | None = None
    stop_idx = len(records)
    for idx, rec in enumerate(records):
        is_dim = bool(rec.get("dimension"))
        sc = str(rec.get("standard_concept") or "").strip()
        lbl = str(rec.get("label") or "").strip().lower()
        concept = str(rec.get("concept") or "").strip().lower()
        if not is_dim:
            if rev_idx is None and (sc == "Revenue" or "revenue" in lbl or "net sales" in lbl):
                val_c = _safe_float(rec.get(cur_col))
                if val_c and val_c > 0:
                    rev_idx = idx
                    total_rev_usd = val_c
                    continue
            if rev_idx is not None and (
                sc in ("CostOfGoodsAndServicesSold", "GrossProfit", "OperatingIncome")
                or lbl.startswith("cost of")
                or "gross profit" in lbl
                or "operating income" in lbl
                or "costofrevenue" in concept
                or "costofgoodsandservicessold" in concept
            ):
                stop_idx = idx
                break

    if rev_idx is None:
        return []

    # 收集營收區塊內之合法業務／產品維度列，依軸優先級挑選主要拆解維度
    candidates_by_axis: dict[str, list[dict[str, Any]]] = {}
    for rec in records[rev_idx + 1 : stop_idx]:
        if not rec.get("dimension"):
            continue
        axis_raw = str(rec.get("dimension_axis") or "")
        axis_short = axis_raw.split(":")[-1] if ":" in axis_raw else axis_raw
        if axis_short not in _SEG_ALLOWED_AXES:
            continue
        raw_lbl = str(rec.get("label") or rec.get("dimension_member_label") or "").strip()
        seg_name = re.sub(r"^Operating [Ss]egments\s*[-–—:]\s*", "", raw_lbl).strip()
        if not seg_name or seg_name.lower() in _SEG_SKIP_LABELS:
            continue
        v_cur = _safe_float(rec.get(cur_col))
        if v_cur is None or v_cur <= 0:
            continue
        if total_rev_usd and v_cur > total_rev_usd * 1.05:
            continue
        v_yoy = _safe_float(rec.get(yoy_col)) if yoy_col else None
        yoy_pct = round((v_cur - v_yoy) / v_yoy * 100.0, 1) if (v_yoy and v_yoy > 0) else None
        share_pct = round(v_cur / total_rev_usd * 100.0, 1) if (total_rev_usd and total_rev_usd > 0) else None
        candidates_by_axis.setdefault(axis_short, []).append({
            "ticker": ticker.upper(),
            "end_date": cur_end,
            "segment": seg_name[:80],
            "axis": axis_short,
            "rev_q": round(v_cur / 1e6, 2),
            "rev_yoy_pct": yoy_pct,
            "rev_share_pct": share_pct,
            "form": form,
            "filed": filed,
            "src": src,
        })

    # 若有多個軸（如 NVDA 同時有 ProductOrServiceAxis 與 ConsolidationItemsAxis），優先採最有意義的產品線／業務軸
    chosen: list[dict[str, Any]] = []
    for ax in _SEG_ALLOWED_AXES:
        rows_ax = candidates_by_axis.get(ax) or []
        if rows_ax:
            chosen = rows_ax
            break

    # 依部門名去重（保留較高營收值），降冪取前 max_segments 筆
    dedup: dict[str, dict[str, Any]] = {}
    for row in chosen:
        k = row["segment"].lower()
        if k not in dedup or row["rev_q"] > dedup[k]["rev_q"]:
            dedup[k] = row
    out = sorted(dedup.values(), key=lambda x: -(x["rev_q"] or 0.0))
    return out[:max_segments]


def _set_edgar_identity(edgar_mod: Any) -> str | None:
    """設定 SEC Fair Access 識別：優先 OPENCIO_SEC_CONTACT，否則沿用既有 EDGAR_IDENTITY；絕不自編假信箱覆寫環境變數。"""
    contact = app_config.public_setting("SEC_CONTACT").strip()
    if contact:
        ident = f"OpenCIOResearch/5.7 ({contact})"
        edgar_mod.set_identity(ident)
        return ident
    existing = os.getenv("EDGAR_IDENTITY", "").strip()
    if existing:
        edgar_mod.set_identity(existing)
        return existing
    return None


def sync_us_segments_edgartools(
    store: Store,
    tickers: list[str],
    *,
    log=print,
) -> dict[str, Any]:
    """以選配 MIT 套件 edgartools 解析 SEC Presentation Linkbase，同步最新單季部門級營收拆解至 us_sec_segments。

    註：實際單次 HTTP 請求速率由 edgartools 內建 EDGAR_RATE_LIMIT_PER_SEC（預設 <= 9 req/s）控管，
    本函式另於各檔間保守間隔 0.25s；此流程會直連 www.sec.gov，預設不於每日排程自動啟用，須由使用者顯式呼叫。
    """
    from . import sec_segments
    edgar_mod = _load_edgar()
    if edgar_mod is None and not any(t.upper() in sec_segments.LABELS for t in tickers):
        return {"enabled": False, "synced": {}, "total_rows": 0, "errors": ["edgartools 未安裝，略過部門級拆解"]}
    ident = _set_edgar_identity(edgar_mod) if edgar_mod else None
    if not ident and "@" not in app_config.public_setting("SEC_CONTACT"):
        msg = "未設定 OPENCIO_SEC_CONTACT 或 EDGAR_IDENTITY，依 SEC Fair Access 規範略過 edgartools 請求"
        log(f"[edgartools Linkbase] {msg}")
        return {"enabled": False, "synced": {}, "total_rows": 0, "errors": [msg]}
    synced: dict[str, int] = {}
    errors: list[str] = []

    http = PublicHttp()
    companies = compute_us_customer_snapshot(store).get("companies", {})
    for tk in tickers:
        tk_u = tk.upper()
        try:
            if tk_u in sec_segments.LABELS:
                if "@" not in app_config.public_setting("SEC_CONTACT"):
                    raise ValueError("直接下載部門原件需先設定 OPENCIO_SEC_CONTACT")
                rows = sec_segments.download(http, tk_u, US_CUSTOMERS[tk_u]["cik"], companies[tk_u])
                store.upsert("us_sec_segments", rows)
                synced[tk_u] = sum(r["axis"] == sec_segments.AXIS for r in rows)
                log(f"[SEC XBRL] {tk_u} {rows[0]['end_date']} 已核對 {synced[tk_u]} 個業務部門")
                continue
            if not edgar_mod or not ident:
                raise ValueError("缺 edgartools 或聯絡識別")
            time.sleep(0.25)  # 各檔間額外保守間隔（實際請求速率由 edgartools EDGAR_RATE_LIMIT_PER_SEC 控管）
            comp = edgar_mod.Company(tk_u)
            filing = comp.get_filings(form="10-Q").latest(1)
            if filing is None:
                continue
            qf = filing.obj().financials
            if qf is None:
                continue
            inc = qf.income_statement()
            if inc is None:
                continue
            df = inc.to_dataframe()
            if df is None or len(df) == 0:
                continue
            pcols = [str(c) for c in df.columns if _PERIOD_COL_RE.match(str(c).strip())]
            records = df.to_dict(orient="records")
            latest_q = str(filing.filing_date)
            accession = str(filing.accession_no)
            seg_rows = parse_edgartools_income_segments(
                records, pcols, tk_u, form="10-Q", filed=latest_q, src=f"edgartools:linkbase:{accession}",
            )
            if seg_rows and seg_rows[0]["end_date"] != str(filing.period_of_report):
                raise ValueError("部門期間與申報期末不同")
            if seg_rows:
                n = store.upsert("us_sec_segments", seg_rows)
                synced[tk_u] = n
                top = seg_rows[0]
                yoy_s = f"YoY {top['rev_yoy_pct']:+.1f}%" if top.get("rev_yoy_pct") is not None else "YoY —"
                log(f"[edgartools Linkbase] {tk_u}: 同步 {n} 個部門｜主力 {top['segment']} USD {top['rev_q']:,.0f}M ({yoy_s})")
            else:
                synced[tk_u] = 0
        except Exception as e:
            errors.append(f"{tk_u}: {e}")
            log(f"[edgartools Linkbase] {tk_u} 部門拆解略過：{e}")
            if getattr(e, "code", None) in (403, 429) or re.search(r"\b(403|429)\b", str(e)):
                break

    return {"enabled": True, "synced": synced, "total_rows": sum(synced.values()), "errors": errors}


def _live_facts(http, ticker, url, keep_quarters, store):
    """直接取得 SEC 新回應。驗過公司、申報日期與最新季後才發佈至回放快取。"""
    from .snapshot_provenance import atomic_write_json

    raw, meta = http.fetch(url, store_cache=False, force_refresh=True,
                           headers={"Cache-Control": "no-cache"})
    if meta.get("from_cache") is not False or meta.get("url") != url or not meta.get("fetched_at"):
        raise ValueError("即時回應來源、時間或快取狀態無法驗證")
    doc = json.loads(raw)
    if str(doc.get("cik")).zfill(10) != US_CUSTOMERS[ticker]["cik"]:
        raise ValueError("SEC 公司識別碼不符")
    rows = parse_sec_companyfacts(raw, ticker, url, keep_quarters=keep_quarters)
    if not rows or not rows[-1].get("filed") or not rows[-1].get("rev_q"):
        raise ValueError("SEC 缺可用的最新季營收與申報日")
    if rows[-1]["filed"] > dt.datetime.fromisoformat(meta["fetched_at"]).date().isoformat():
        raise ValueError("SEC 申報日晚於下載日期")
    stored = store.db.execute(
        "SELECT end_date, filed FROM us_sec_facts WHERE ticker=? ORDER BY end_date DESC LIMIT 1", (ticker,)
    ).fetchone()
    if stored and (rows[-1]["end_date"], rows[-1]["filed"]) < (stored[0], stored[1] or ""):
        raise ValueError("SEC 期間或申報日早於本機紀錄")
    path = http._cache_file(url, None)
    if path.is_file():
        try:
            old = parse_sec_companyfacts(path.read_bytes(), ticker, url, keep_quarters=1)
        except (json.JSONDecodeError, UnicodeError):
            old = []
        if old and (rows[-1]["end_date"], rows[-1]["filed"]) < (old[-1]["end_date"], old[-1]["filed"]):
            raise ValueError("SEC 期間或申報日倒退，保留原快取")
    receipt = dict(meta, sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw),
                   cik=doc["cik"], period=rows[-1]["end_date"], filed=rows[-1]["filed"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fh:
        fh.write(raw)
    os.replace(fh.name, path)
    atomic_write_json(path.with_suffix(".json"), receipt)
    return rows, receipt


def sync_us_sec_customers(
    store: Store | None = None,
    *,
    tickers: list[str] | None = None,
    http: PublicHttp | None = None,
    ttl: float | None = 12 * 3600,
    keep_quarters: int = 12,
    live: bool = False,
    include_segments: bool = False,
    allow_edgartools_fallback: bool = False,
    log=print,
) -> dict[str, Any]:
    """同步美股核心客戶（10 家）之 SEC EDGAR 官方 XBRL 財報；嚴格經 PublicHttp 白名單與 TTL 快取。

    include_segments 與 allow_edgartools_fallback 預設皆為 False（確保每日排程零繞過 PublicHttp）；
    僅在使用者於 CLI 明確加 --segments / --use-edgartools 且已設合法 SEC 聯絡識別時才啟用 edgartools。
    """
    store = store or Store()
    custom_http = http is not None
    http = http or PublicHttp()
    targets = list(dict.fromkeys(t.strip().upper() for t in (tickers or list(US_CUSTOMERS))))
    if any(t not in US_CUSTOMERS for t in targets):
        raise ValueError("包含未追蹤的 SEC 代號")
    if live and not custom_http and "@" not in app_config.public_setting("SEC_CONTACT"):
        raise ValueError("即時下載需先設定 OPENCIO_SEC_CONTACT")
    receipts = {}
    synced: dict[str, int] = {}
    errors: list[str] = []

    for tk in targets:
        info = US_CUSTOMERS[tk]
        url = SEC_FACTS_URL.format(cik=info["cik"])
        try:
            if live:
                rows, receipts[tk] = _live_facts(http, tk, url, keep_quarters, store)
            else:
                try:
                    raw, meta = http.fetch(url, ttl=ttl)
                    src_url = meta.get("url") or url
                except Exception as http_err:
                    is_403 = "403" in str(http_err)
                    edgar_mod = _load_edgar() if (allow_edgartools_fallback and (not custom_http) and is_403) else None
                    if edgar_mod is not None and _set_edgar_identity(edgar_mod):
                        time.sleep(0.25)
                        from edgar import httprequests as _ehttp
                        j_obj = _ehttp.download_json(url)
                        raw = json.dumps(j_obj).encode("utf-8")
                        src_url = f"edgartools:{url}"
                    else:
                        raise
                rows = parse_sec_companyfacts(raw, tk, src_url, keep_quarters=keep_quarters)
            for row in rows:
                if row["conflicts"]:
                    log(f"[SEC EDGAR] {tk} {row['end_date']} 申報版本衝突，略過欄位 {row['conflicts']}")
            n = store.upsert("us_sec_facts", rows) if rows else 0
            synced[tk] = n
            latest = rows[-1] if rows else None
            if latest:
                rev_disp = f"USD {latest['rev_q']:,.0f}M" if latest.get("rev_q") is not None else "—"
                cap_disp = f"USD {latest['capex_q']:,.0f}M" if latest.get("capex_q") is not None else "—"
                log(
                    f"[SEC EDGAR] {tk}: 同步 {n} 季｜最新 {latest['fiscal_label']} "
                    f"({latest['end_date']}) 營收 {rev_disp} / CAPEX {cap_disp}"
                )
        except Exception as e:
            errors.append(f"{tk}: {e}")
            log(f"[SEC EDGAR] {tk} 同步失敗：{e}")
            if getattr(e, "code", None) in (403, 429) or any(x in str(e) for x in ("403", "429")):
                log("[SEC EDGAR] 遇到拒絕或限流，本批停止，不改用另一個下載器。")
                include_segments = False
                break

    seg_res: dict[str, Any] = {"enabled": False, "synced": {}, "total_rows": 0, "errors": []}
    if include_segments and (not custom_http) and targets:
        seg_res = sync_us_segments_edgartools(store, targets, log=log)

    return {
        "synced": synced,
        "total_rows": sum(synced.values()),
        "errors": errors,
        "segments": seg_res,
        "receipts": receipts,
    }


def _pct_chg(cur: float | None, base: float | None) -> float | None:
    if cur is None or base is None or base <= 0:
        return None
    return round((cur - base) / base * 100.0, 1)


def _find_offset_quarter(series: list[dict[str, Any]], cur_end: str, target_days: int, tol: int = 25) -> dict[str, Any] | None:
    """依實際季末日期天數差精準尋找前季（91±25天）或去年同季（365±25天），杜絕缺季時用位置索引錯配。"""
    d_cur = _parse_iso(cur_end)
    if not d_cur:
        return None
    best = None
    best_err = tol + 1
    for item in series:
        d_it = _parse_iso(item.get("end_date"))
        if not d_it or d_it >= d_cur:
            continue
        diff = (d_cur - d_it).days
        err = abs(diff - target_days)
        if err <= tol and err < best_err:
            best = item
            best_err = err
    return best


def compute_us_customer_snapshot(store: Store | None = None) -> dict[str, Any]:
    """從本機 us_sec_facts 毫秒計算四大 CSP CAPEX 斜率與三大晶片龍頭存銷比連動快照。"""
    store = store or Store()
    rows = [dict(r) for r in store.db.execute("SELECT * FROM us_sec_facts ORDER BY ticker, end_date")]
    if not rows:
        return {
            "ready": False,
            "error": "本機尚未同步美股 SEC EDGAR 資料，請執行 python -X utf8 -m holdings.us_supply_chain --sync",
            "disclaimer": DISCLAIMER,
        }

    by_tk: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_tk.setdefault(r["ticker"], []).append(r)

    # 讀取 edgartools Presentation Linkbase 部門級營收（若表不存在或為空安全略過）
    seg_by_tk: dict[str, list[dict[str, Any]]] = {}
    try:
        seg_rows = [dict(r) for r in store.db.execute(
            "SELECT * FROM us_sec_segments ORDER BY ticker, end_date DESC, rev_q DESC"
        )]
        latest_seg_end: dict[str, str] = {}
        for sr in seg_rows:
            tk_s = sr["ticker"]
            if tk_s not in latest_seg_end:
                latest_seg_end[tk_s] = sr["end_date"]
            if sr["end_date"] == latest_seg_end[tk_s]:
                seg_by_tk.setdefault(tk_s, []).append({
                    "segment": sr["segment"],
                    "axis": sr.get("axis"),
                    "end_date": sr["end_date"],
                    "rev_q_usd_m": sr["rev_q"],
                    "rev_yoy_pct": sr["rev_yoy_pct"],
                    "rev_share_pct": sr["rev_share_pct"],
                    "filed": sr.get("filed"),
                    "src": sr.get("src"),
                })
    except Exception:
        seg_by_tk = {}

    companies: dict[str, dict[str, Any]] = {}
    csp_records: list[tuple[str, dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]] = []

    for tk, info in US_CUSTOMERS.items():
        series = by_tk.get(tk) or []
        if not series:
            continue
        cur = series[-1]
        prev = _find_offset_quarter(series, cur["end_date"], target_days=91, tol=25)
        yoy_base = _find_offset_quarter(series, cur["end_date"], target_days=365, tol=25)

        rev_yoy = _pct_chg(cur["rev_q"], yoy_base["rev_q"] if yoy_base else None)
        capex_qoq = _pct_chg(cur["capex_q"], prev["capex_q"] if prev else None)
        capex_yoy = _pct_chg(cur["capex_q"], yoy_base["capex_q"] if yoy_base else None)
        gm_pct = (
            round((cur["rev_q"] - cur["cogs_q"]) / cur["rev_q"] * 100.0, 1)
            if (cur.get("rev_q") and cur.get("cogs_q") is not None and cur["rev_q"] > 0)
            else None
        )
        prev_gm = (
            round((prev["rev_q"] - prev["cogs_q"]) / prev["rev_q"] * 100.0, 1)
            if (prev and prev.get("rev_q") and prev.get("cogs_q") is not None and prev["rev_q"] > 0)
            else None
        )
        inv_yoy = _pct_chg(cur["inv_end"], yoy_base["inv_end"] if yoy_base else None)
        inv_ratio_chg = (
            round(cur["inv_to_sales_ratio"] - prev["inv_to_sales_ratio"], 3)
            if (cur.get("inv_to_sales_ratio") is not None and prev and prev.get("inv_to_sales_ratio") is not None)
            else None
        )

        inv_signal = "無存貨科目"
        if cur.get("inv_to_sales_ratio") is not None:
            if inv_ratio_chg is not None and inv_ratio_chg <= -0.02 and (rev_yoy or 0) >= 10:
                inv_signal = "存銷比回落＋營收擴張（出貨拉貨強勁）"
            elif inv_ratio_chg is not None and inv_ratio_chg >= 0.05 and (rev_yoy or 0) < 10:
                inv_signal = "存銷比跳升＋營收趨緩（庫存積壓警戒）"
            elif inv_ratio_chg is not None and inv_ratio_chg > 0 and (rev_yoy or 0) >= 20:
                inv_signal = "高成長同步備料（須盯下季轉化率）"
            else:
                inv_signal = "存銷比持穩正常區間"

        cal_q = _calendar_quarter_label(cur["end_date"])
        if info["group"] == "csp" and cur.get("capex_q") is not None:
            csp_records.append((cal_q, cur, prev, yoy_base))

        segs = (seg_by_tk.get(tk) or [])[:6]
        noncontract = None
        if tk in ("GOOGL", "AVGO"):
            from . import sec_segments
            exact = [r for r in seg_by_tk.get(tk, []) if (r.get("src") or "").startswith("https://www.sec.gov/Archives/")]
            if exact:
                noncontract = next((r["rev_q_usd_m"] for r in exact if r["axis"] == sec_segments.OTHER), None)
                segs = [r for r in exact if r["axis"] == sec_segments.AXIS]
                if segs and segs[0]["end_date"] == cur["end_date"] and (
                    not cur.get("rev_q") or abs(sum(r["rev_q_usd_m"] for r in segs) + (noncontract or 0) - cur["rev_q"]) > 0.01
                ):
                    segs = []
        seg_state = ("missing" if not segs else "aligned" if segs[0]["end_date"] == cur["end_date"]
                     else "prior" if segs[0]["end_date"] < cur["end_date"] else "mismatch")
        seg_label = {"missing": "缺部門資料", "aligned": "同期期末",
                     "prior": "前期參考", "mismatch": "期間不符"}[seg_state]
        top_seg = None
        if segs:
            s0 = segs[0]
            yoy_txt = f"YoY {s0['rev_yoy_pct']:+.1f}%" if s0.get("rev_yoy_pct") is not None else "YoY —"
            sh_txt = f"佔 {s0['rev_share_pct']:.1f}%" if s0.get("rev_share_pct") is not None else ""
            rev_b = round(s0["rev_q_usd_m"] / 1000.0, 2) if s0.get("rev_q_usd_m") is not None else None
            seg_end = s0.get("end_date") or ""
            dt_tag = f" [{seg_end}]" if seg_end else ""
            top_seg = {
                "segment": s0["segment"],
                "end_date": seg_end,
                "rev_q_usd_bn": rev_b,
                "rev_yoy_pct": s0.get("rev_yoy_pct"),
                "rev_share_pct": s0.get("rev_share_pct"),
                "summary": f"{seg_label}｜{s0['segment']} {rev_b}B" + (f"（{sh_txt}，{yoy_txt}）" if sh_txt else f"（{yoy_txt}）") + dt_tag,
            }

        companies[tk] = {
            "ticker": tk,
            "name": info["name"],
            "group": info["group"],
            "fiscal_note": info["fiscal_note"],
            "tw_chains": info["tw_chains"],
            "latest_cal_q": cal_q,
            "latest_end_date": cur["end_date"],
            "latest_fiscal_label": cur["fiscal_label"],
            "latest_filed": cur["filed"],
            "rev_q_usd_m": cur["rev_q"],
            "rev_yoy_pct": rev_yoy,
            "capex_q_usd_m": cur["capex_q"],
            "capex_qoq_pct": capex_qoq,
            "capex_yoy_pct": capex_yoy,
            "capex_intensity_pct": cur["capex_intensity_pct"],
            "gross_margin_pct": gm_pct,
            "gm_qoq_pp": round(gm_pct - prev_gm, 1) if (gm_pct is not None and prev_gm is not None) else None,
            "inv_end_usd_m": cur["inv_end"],
            "inv_fg_usd_m": cur["inv_fg"],
            "inv_yoy_pct": inv_yoy,
            "inv_to_sales_ratio": cur["inv_to_sales_ratio"],
            "inv_ratio_qoq_chg": inv_ratio_chg,
            "inv_signal": inv_signal,
            "segments": segs,
            "top_segment": top_seg,
            "segment_state": seg_state,
            "noncontract_revenue_usd_m": noncontract if seg_state == "aligned" else None,
            "comparable_segments": segs if seg_state == "aligned" else [],
            "quarters": [
                {
                    "end_date": x["end_date"],
                    "fiscal_label": x["fiscal_label"],
                    "rev_q": x["rev_q"],
                    "capex_q": x["capex_q"],
                    "inv_end": x["inv_end"],
                    "inv_to_sales_ratio": x["inv_to_sales_ratio"],
                }
                for x in series[-6:]
            ],
        }

    # 四大 CSP 合成體制：僅以同一最新曆年季（且分子分母成對一致）加總計算 QoQ 與 YoY
    latest_csp_cal_q = max((x[0] for x in csp_records), default=None)
    aligned_csp = [x for x in csp_records if x[0] == latest_csp_cal_q] if latest_csp_cal_q else []
    csp_count = len(aligned_csp)
    csp_latest_capex_sum = sum(cur["capex_q"] for _, cur, _, _ in aligned_csp)
    csp_qoq_pairs = [(cur["capex_q"], prev["capex_q"]) for _, cur, prev, _ in aligned_csp if prev and prev.get("capex_q")]
    csp_yoy_pairs = [(cur["capex_q"], yb["capex_q"]) for _, cur, _, yb in aligned_csp if yb and yb.get("capex_q")]
    csp_qoq_agg = _pct_chg(sum(a for a, _ in csp_qoq_pairs), sum(b for _, b in csp_qoq_pairs)) if csp_qoq_pairs else None
    csp_yoy_agg = _pct_chg(sum(a for a, _ in csp_yoy_pairs), sum(b for _, b in csp_yoy_pairs)) if csp_yoy_pairs else None
    if csp_yoy_agg is None:
        csp_regime = "資料不足（待同步滿 5 季）"
    elif csp_yoy_agg >= 35.0 and (csp_qoq_agg is None or csp_qoq_agg >= 0.0):
        csp_regime = "CSP 資本支出加速擴張（AI 算力基建高景氣）"
    elif csp_yoy_agg >= 15.0:
        csp_regime = "CSP 資本支出高檔穩健擴張"
    elif csp_yoy_agg >= 0.0:
        csp_regime = "CSP 資本支出增速鈍化（須盯台廠訂單斜率）"
    else:
        csp_regime = "CSP 資本支出轉為年減收縮（供應鏈修正警戒）"

    chip_list = [companies[t] for t in ("NVDA", "AMD", "AVGO") if t in companies]
    csp_list = [companies[t] for t in ("MSFT", "GOOGL", "AMZN", "META") if t in companies]
    infra_list = [companies[t] for t in ("VRT", "ANET", "MU") if t in companies]

    return {
        "ready": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "extraction_backend": "edgartools_linkbase+sec_companyfacts" if any(c.get("segments") for c in companies.values()) else "sec_companyfacts",
        "has_segments": any(bool(c.get("segments")) for c in companies.values()),
        "csp_summary": {
            "count": csp_count,
            "latest_capex_sum_usd_bn": round(csp_latest_capex_sum / 1000.0, 2),
            "yoy_pct": csp_yoy_agg,
            "qoq_pct": csp_qoq_agg,
            "regime": csp_regime,
        },
        "csp_companies": csp_list,
        "chip_companies": chip_list,
        "infra_companies": infra_list,
        "companies": companies,
        "disclaimer": DISCLAIMER,
    }


def get_us_anchor_for_chain(store: Store, chain_id: str) -> dict[str, Any] | None:
    """依台股細分供應鏈 id 回傳對應之美股領先客戶摘要（供 peers.py 同業 PK 直接掛載）。"""
    canonical_id = LEGACY_CHAIN_ALIASES.get(chain_id, chain_id)
    snap = compute_us_customer_snapshot(store)
    if not snap.get("ready"):
        return None
    linked = [c for c in snap["companies"].values() if canonical_id in (c.get("tw_chains") or [])]
    if not linked:
        return None
    return {
        "csp_regime": snap["csp_summary"]["regime"],
        "csp_capex_sum_usd_bn": snap["csp_summary"]["latest_capex_sum_usd_bn"],
        "csp_capex_yoy_pct": snap["csp_summary"]["yoy_pct"],
        "linked_customers": [
            {
                "ticker": c["ticker"],
                "name": c["name"],
                "group": c["group"],
                "latest_fiscal_label": c["latest_fiscal_label"],
                "rev_yoy_pct": c["rev_yoy_pct"],
                "capex_q_usd_m": c["capex_q_usd_m"],
                "capex_yoy_pct": c["capex_yoy_pct"],
                "inv_to_sales_ratio": c["inv_to_sales_ratio"],
                "inv_signal": c["inv_signal"],
                "segment_state": c["segment_state"],
                "top_segment": (c.get("top_segment") or {}).get("summary"),
            }
            for c in linked
        ],
    }


def format_us_supply_chain_markdown(snap: dict[str, Any]) -> str:
    """輸出純文字零 LaTeX、零買賣禁語之美股關鍵客戶連動報告。"""
    if not snap.get("ready"):
        return f"尚無美股 SEC EDGAR 資料：{snap.get('error', '')}"

    na = lambda v, suf="": "—" if v is None else f"{v}{suf}"
    cs = snap["csp_summary"]
    L = [
        "# OpenCIO 5.5 美股關鍵客戶 SEC EDGAR 景氣領先連動報告",
        "",
        f"> **四大 CSP 資本支出總評**：**{cs['regime']}**",
        f"> 四大 CSP 最新單季 CAPEX 合計：**{cs['latest_capex_sum_usd_bn']} 十億美元（USD Bn）**（年增 {na(cs['yoy_pct'], '%')} ｜ 季增 {na(cs['qoq_pct'], '%')}）",
        "",
        "## 一、四大 CSP（雲端資本支出領先指標）",
        "| 代號 | 公司 | 最新期別(季末) | 單季營收(十億美元) | 營收 YoY | 單季 CAPEX(十億美元) | CAPEX YoY | CAPEX QoQ | CAPEX/營收 |",
        "| :---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for c in snap["csp_companies"]:
        rev_b = round(c["rev_q_usd_m"] / 1000.0, 2) if c["rev_q_usd_m"] is not None else None
        cap_b = round(c["capex_q_usd_m"] / 1000.0, 2) if c["capex_q_usd_m"] is not None else None
        L.append(
            f"| **{c['ticker']}** | {c['name']} | {c['latest_fiscal_label']} ({c['latest_end_date']}) "
            f"| {na(rev_b)} | {na(c['rev_yoy_pct'], '%')} | **{na(cap_b)}** "
            f"| {na(c['capex_yoy_pct'], '%')} | {na(c['capex_qoq_pct'], '%')} | {na(c['capex_intensity_pct'], '%')} |"
        )

    L += [
        "",
        "## 二、AI／先進封裝晶片龍頭（存貨與存銷比領先指標）",
        "| 代號 | 公司 | 最新期別(季末) | 單季營收(十億美元) | 營收 YoY | 毛利率 | 期末存貨(十億美元) | 存銷比 | 存銷比季變動 | 客觀判讀 |",
        "| :---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for c in snap["chip_companies"]:
        rev_b = round(c["rev_q_usd_m"] / 1000.0, 2) if c["rev_q_usd_m"] is not None else None
        inv_b = round(c["inv_end_usd_m"] / 1000.0, 2) if c["inv_end_usd_m"] is not None else None
        L.append(
            f"| **{c['ticker']}** | {c['name']} | {c['latest_fiscal_label']} ({c['latest_end_date']}) "
            f"| {na(rev_b)} | {na(c['rev_yoy_pct'], '%')} | {na(c['gross_margin_pct'], '%')} "
            f"| {na(inv_b)} | {na(c['inv_to_sales_ratio'])} | {na(c['inv_ratio_qoq_chg'])} | {c['inv_signal']} |"
        )

    infra_list = snap.get("infra_companies") or []
    if infra_list:
        L += [
            "",
            "## 三、AI 水冷電力、高速網通與 HBM 記憶體領先節點",
            "| 代號 | 公司 | 最新期別(季末) | 單季營收(十億美元) | 營收 YoY | 毛利率 | 期末存貨(十億美元) | 存銷比 | 主力部門（Linkbase） |",
            "| :---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
        for c in infra_list:
            rev_b = round(c["rev_q_usd_m"] / 1000.0, 2) if c["rev_q_usd_m"] is not None else None
            inv_b = round(c["inv_end_usd_m"] / 1000.0, 2) if c["inv_end_usd_m"] is not None else None
            seg_txt = (c.get("top_segment") or {}).get("summary") or "—"
            L.append(
                f"| **{c['ticker']}** | {c['name']} | {c['latest_fiscal_label']} ({c['latest_end_date']}) "
                f"| {na(rev_b)} | {na(c['rev_yoy_pct'], '%')} | {na(c['gross_margin_pct'], '%')} "
                f"| {na(inv_b)} | {na(c['inv_to_sales_ratio'])} | {seg_txt} |"
            )

    L += ["", "部門期末核對（與主表比較）"]
    for c in snap["companies"].values():
        state = {"aligned": "同期期末", "prior": "前期參考", "missing": "缺資料", "mismatch": "期間不符"}
        L.append(f"- {c['ticker']}：{state[c['segment_state']]}，主表 {c['latest_end_date']}，"
                 f"部門 {(c.get('top_segment') or {}).get('end_date') or '—'}")
        if c.get("noncontract_revenue_usd_m") is not None:
            L.append(f"  - 非合約收入調節項 {c['noncontract_revenue_usd_m']:,.2f} 百萬美元，獨立於部門營收。")
    seg_lines = []
    for c in (snap.get("companies") or {}).values():
        for s in (c.get("segments") or [])[:3]:
            rev_b = round(s["rev_q_usd_m"] / 1000.0, 2) if s.get("rev_q_usd_m") is not None else None
            seg_lines.append(
                f"| **{c['ticker']}** | {s['end_date']} | {s['segment']} | {na(rev_b)} | {na(s.get('rev_share_pct'), '%')} | {na(s.get('rev_yoy_pct'), '%')} |"
            )
    if seg_lines:
        L += [
            "",
            "## 四、SEC Presentation Linkbase 核心部門級營收成長（edgartools MIT 解析）",
            "| 美股 | 季末 | 業務／產品部門 | 單季營收(十億美元) | 營收佔比 | 部門 YoY |",
            "| :---: | :---: | :--- | ---: | ---: | ---: |",
            *seg_lines,
        ]

    L += ["", f"*{snap.get('disclaimer', DISCLAIMER)}*"]
    return "\n".join(L)


def customer_report(store, *, tickers=None, sync=False, live=False, forecasts=False,
                    include_segments=False, allow_edgartools_fallback=False, log=print):
    """CLI 與 MCP 使用同一下載、驗證與推演入口。"""
    targets = list(dict.fromkeys(t.strip().upper() for t in (tickers or list(US_CUSTOMERS))))
    if any(t not in US_CUSTOMERS for t in targets):
        raise ValueError("包含未追蹤的 SEC 代號")
    status = None
    if sync or live:
        status = sync_us_sec_customers(store, live=live, tickers=targets, include_segments=include_segments,
                                       allow_edgartools_fallback=allow_edgartools_fallback, log=log)
        if live and status["errors"]:
            return dict(ready=False, sync=status, error="即時下載未完成，未使用舊資料產生摘要或預測。",
                        disclaimer=DISCLAIMER)
    snap = compute_us_customer_snapshot(store)
    if status is not None:
        snap["sync"] = status
    if forecasts:
        from . import statements
        snap["statements"] = {}
        for tk in targets:
            receipt = status["receipts"].get(tk) if live else None
            snap["statements"][tk] = statements.report(statements.for_us, tk, receipt=receipt)
    return snap


def customer_markdown(snap):
    lines = []
    for tk, receipt in snap.get("sync", {}).get("receipts", {}).items():
        lines.append(f"{tk} SEC 即時下載 {receipt['fetched_at']}，{receipt['bytes']} bytes，SHA256 {receipt['sha256']}")
    if snap.get("ready"):
        lines.append(format_us_supply_chain_markdown(snap))
    else:
        lines.append(snap["error"])
    if snap.get("statements"):
        from . import statements
        for tk, result in snap["statements"].items():
            lines.append(statements.render(result) if result["ok"] else f"{tk} 三表缺件，{result['reason']}")
    if snap.get("statements") or not snap.get("ready"):
        lines.append(DISCLAIMER)
    return "\n\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="OpenCIO 5.7 美股關鍵客戶 SEC EDGAR 連動引擎")
    ap.add_argument("--forecasts", action="store_true", help="附指定美股的三年三表情境")
    ap.add_argument("--live", action="store_true", help="強制直連 SEC，驗證後更新本機資料與快取，附下載紀錄")
    ap.add_argument("--sync", action="store_true", help="從美國 SEC EDGAR 免費官方公開 API 同步 10 家美股財報")
    ap.add_argument("--segments", action="store_true", help="同步時一併以選配 edgartools 抓取最新 10-Q Presentation Linkbase 部門營收（需設 OPENCIO_SEC_CONTACT 或 EDGAR_IDENTITY）")
    ap.add_argument("--use-edgartools", action="store_true", help="若 PublicHttp 遇 SEC 403 時允許改走 edgartools 備援（需設聯絡識別）")
    ap.add_argument("--tickers", help="指定同步代號（逗號分隔，如 MSFT,NVDA）")
    ap.add_argument("--format", choices=("markdown", "json"), default="markdown")
    ap.add_argument("--as-of", help="僅用本機 SEC 原始快取回放，截至 YYYY-MM-DD，輸出 JSON")
    a = ap.parse_args(argv)
    if a.live and a.use_edgartools:
        ap.error("--live 僅接受直接下載，部門拆解另加 --segments")
    if a.as_of:
        if a.sync or a.live or a.forecasts:
            ap.error("回放不允許同步或套用最新年報推演")
        dt.date.fromisoformat(a.as_of)
        http = PublicHttp()
        results = {}
        for tk in ([s.strip().upper() for s in a.tickers.split(",")] if a.tickers else US_CUSTOMERS):
            if tk not in US_CUSTOMERS:
                ap.error(f"未追蹤的公司代號 {tk}")
            url = SEC_FACTS_URL.format(cik=US_CUSTOMERS[tk]["cik"])
            path = http._cache_file(url, None)
            rows = parse_sec_companyfacts(path.read_bytes(), tk, url, as_of=a.as_of) if path.exists() else []
            results[tk] = {"quarters": rows, "status": "ok" if rows else "no_history",
                           "cache_timestamp_utc": dt.datetime.fromtimestamp(
                               path.stat().st_mtime, dt.timezone.utc).isoformat() if path.exists() else None}
        print(json.dumps(results, ensure_ascii=False))
        return 0

    store = Store()
    try:
        tks = [x.strip().upper() for x in a.tickers.split(",") if x.strip()] if a.tickers else None
        snap = customer_report(store, tickers=tks, sync=a.sync, live=a.live, forecasts=a.forecasts,
                               include_segments=a.segments, allow_edgartools_fallback=a.use_edgartools,
                               log=print if a.format == "markdown" else (lambda *_: None))
        print(json.dumps(snap, ensure_ascii=False, indent=2) if a.format == "json" else customer_markdown(snap))
        sync = snap.get("sync")
        if sync and (sync["errors"] or sync["segments"]["errors"]):
            return 1
        if any(not item["ok"] for item in snap.get("statements", {}).values()):
            return 1
    finally:
        store.db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
