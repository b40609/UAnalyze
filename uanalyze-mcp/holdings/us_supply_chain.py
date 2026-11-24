"""UAnalyze 5.5 B1：美股關鍵客戶 SEC EDGAR 官方 XBRL 連動引擎（免金鑰、純確定性單季還原）。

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
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from public_data import PublicHttp  # noqa: E402
from .store import Store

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
            standalone[ed] = {
                "start": best_prev["end"],
                "end": ed,
                "days": (c_ed - _parse_iso(best_prev["end"])).days,
                "val": q_val,
                "filed": cur["filed"],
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


def parse_sec_companyfacts(raw: bytes, ticker: str, src: str, *, keep_quarters: int = 12) -> list[dict[str, Any]]:
    """純函式：將 SEC EDGAR companyfacts JSON 解析並還原為最近 N 季真實單季列（單位：百萬美元）。"""
    j = json.loads(raw.decode("utf-8"))
    gaap = (j.get("facts") or {}).get("us-gaap") or {}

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
        primary = r_rec or c_rec
        fiscal_lbl = _fiscal_quarter_from_end(ed, fy_end_m)
        filed = max(x["filed"] for x in (r_rec, c_rec, g_rec, i_rec) if x and x.get("filed"))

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
        })
    return rows


def sync_us_sec_customers(
    store: Store | None = None,
    *,
    tickers: list[str] | None = None,
    http: PublicHttp | None = None,
    ttl: float | None = 12 * 3600,
    keep_quarters: int = 12,
    log=print,
) -> dict[str, Any]:
    """同步 7 家美股核心客戶之 SEC EDGAR 官方 XBRL 財報至本機 us_sec_facts 表。"""
    store = store or Store()
    http = http or PublicHttp()
    targets = [t.upper() for t in (tickers or list(US_CUSTOMERS.keys())) if t.upper() in US_CUSTOMERS]
    synced: dict[str, int] = {}
    errors: list[str] = []

    for tk in targets:
        info = US_CUSTOMERS[tk]
        url = SEC_FACTS_URL.format(cik=info["cik"])
        try:
            raw, meta = http.fetch(url, ttl=ttl)
            rows = parse_sec_companyfacts(raw, tk, meta.get("url") or url, keep_quarters=keep_quarters)
            n = store.upsert("us_sec_facts", rows) if rows else 0
            synced[tk] = n
            latest = rows[-1] if rows else None
            if latest:
                rev_disp = f"${latest['rev_q']:,.0f}M" if latest.get("rev_q") is not None else "—"
                cap_disp = f"${latest['capex_q']:,.0f}M" if latest.get("capex_q") is not None else "—"
                log(
                    f"[SEC EDGAR] {tk}: 同步 {n} 季｜最新 {latest['fiscal_label']} "
                    f"({latest['end_date']}) 營收 {rev_disp} / CAPEX {cap_disp}"
                )
        except Exception as e:
            errors.append(f"{tk}: {e}")
            log(f"[SEC EDGAR] {tk} 同步失敗：{e}")

    return {"synced": synced, "total_rows": sum(synced.values()), "errors": errors}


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

    return {
        "ready": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "csp_summary": {
            "count": csp_count,
            "latest_capex_sum_usd_bn": round(csp_latest_capex_sum / 1000.0, 2),
            "yoy_pct": csp_yoy_agg,
            "qoq_pct": csp_qoq_agg,
            "regime": csp_regime,
        },
        "csp_companies": csp_list,
        "chip_companies": chip_list,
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
        "# UAnalyze 5.5 美股關鍵客戶 SEC EDGAR 景氣領先連動報告",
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

    L += ["", f"*{snap.get('disclaimer', DISCLAIMER)}*"]
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="UAnalyze 5.5 美股關鍵客戶 SEC EDGAR 連動引擎")
    ap.add_argument("--sync", action="store_true", help="從美國 SEC EDGAR 免費官方公開 API 同步 7 家美股財報")
    ap.add_argument("--tickers", help="指定同步代號（逗號分隔，如 MSFT,NVDA）")
    ap.add_argument("--format", choices=("markdown", "json"), default="markdown")
    a = ap.parse_args(argv)

    store = Store()
    try:
        if a.sync:
            tks = [x.strip().upper() for x in a.tickers.split(",") if x.strip()] if a.tickers else None
            sync_us_sec_customers(store, tickers=tks, log=print if a.format == "markdown" else (lambda *_: None))
        snap = compute_us_customer_snapshot(store)
        if a.format == "json":
            print(json.dumps(snap, ensure_ascii=False, indent=2))
        else:
            print(format_us_supply_chain_markdown(snap))
    finally:
        store.db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
