"""UAnalyze 6.0 v13 亞太半導體高頻硬數據 × 歐盟 ESEF XBRL × OpenFIGI 跨市場對齊引擎。

所有來源均為免費官方／監管介面，純 Python 標準庫實作、逐一容錯隔離，抓不到時沿用上次實測值並標 cached，從未抓到則不計分：
1. 韓國關稅廳（관세청）10 日 / 20 日出口暫定值與 HS 10 位數半導體明細（data.go.kr ID 15157941）
2. 日本半導體製造裝置協會（SEAJ）月度日本製半導體設備銷售額速報（3 個月移動平均）
3. 台灣經濟部（MOEA）月度外銷訂單（總額、資通訊與電子產品年增率）
4. 歐盟 ESEF XBRL 公開申報庫（`https://filings.xbrl.org/api/filings`，JSON:API `data` + `included`）
5. Bloomberg OpenFIGI 跨交易所代號／ISIN 標準化對齊（`https://api.openfigi.com/v3/mapping`）
"""
from __future__ import annotations

MAX_RESPONSE_BYTES = 10 * 1024 * 1024

import datetime as dt
import json
import math
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from . import snapshot_provenance as prov

PRIVATE_DATA_DIR = Path(__file__).resolve().parents[2] / "private" / "data"
APAC_EU_HARD_DATA_FILE = PRIVATE_DATA_DIR / "apac_eu_hard_data_snapshot.json"

USER_AGENT = "UAnalyze/6.0 (+local-research)"

# 官方免費端點常數
KR_CUSTOMS_PORTAL_ID = "15157941"
KR_CUSTOMS_API_BASE = "https://apis.data.go.kr/1220000/nitemtrade/getNitemtradeList"
JP_SEAJ_EN_STATS_URL = "https://www.seaj.or.jp/english/statistics/index.html"
TW_MOEA_ORDERS_URL = "https://www.moea.gov.tw/Mns/english/content/ContentMenu.aspx?menu_id=32925"
EU_ESEF_FILINGS_URL = (
    "https://filings.xbrl.org/api/filings"
    "?include=entity&sort=-processed&page[size]=30"
)
OPENFIGI_MAPPING_URL = "https://api.openfigi.com/v3/mapping"

# 跨市場核心龍頭離線標準化對照表（OpenFIGI 離線退回底座）
OFFLINE_BELLWETHER_FIGI_MAP: dict[str, dict[str, str]] = {
    "2330": {"ticker": "2330", "exchCode": "TT", "name": "TAIWAN SEMICONDUCTOR MANUFAC", "figi": "BBG000BDTBL9", "isin": "TW0002330008", "market": "TW"},
    "TSM": {"ticker": "TSM", "exchCode": "US", "name": "TAIWAN SEMICONDUCTOR-SP ADR", "figi": "BBG000BD8ZK0", "isin": "US8740391003", "market": "US"},
    "NVDA": {"ticker": "NVDA", "exchCode": "US", "name": "NVIDIA CORP", "figi": "BBG000BBJQV0", "isin": "US67066G1040", "market": "US"},
    "ASML": {"ticker": "ASML", "exchCode": "NA", "name": "ASML HOLDING NV", "figi": "BBG000F539R2", "isin": "NL0010273215", "market": "EU"},
    "005930": {"ticker": "005930", "exchCode": "KS", "name": "SAMSUNG ELECTRONICS CO LTD", "figi": "BBG000BCQZS4", "isin": "KR7005930003", "market": "KR"},
    "000660": {"ticker": "000660", "exchCode": "KS", "name": "SK HYNIX INC", "figi": "BBG000F484T8", "isin": "KR7000660001", "market": "KR"},
    "8035": {"ticker": "8035", "exchCode": "JP", "name": "TOKYO ELECTRON LTD", "figi": "BBG000BFR9T3", "isin": "JP3571400005", "market": "JP"},
    "6981": {"ticker": "6981", "exchCode": "JP", "name": "MURATA MANUFACTURING CO LTD", "figi": "BBG000BC0S83", "isin": "JP3914400001", "market": "JP"},
}

# 各區塊可接受的最大資料年齡（天）：皆為月頻或旬頻，次月中下旬才公布上月數字。
MAX_AGE_DAYS: dict[str, int] = {"kr_customs_semi": 45, "jp_seaj_equipment": 65, "tw_moea_orders": 60, "eu_esef_filings": 30}
SCORED_BLOCKS = ("kr_customs_semi", "jp_seaj_equipment", "tw_moea_orders")

# 程式內建範例值：只供從未同步時顯示結構，status=baseline 一律不計分（數字未附可重查的官方來源）。
DEFAULT_APAC_EU_HARD_DATA: dict[str, Any] = {
    "as_of_date": "2026-12-18",
    "source": "v13_baseline_only",
    "kr_customs_semi": {
        "period": "2026-12-01..2026-12-10",
        "semi_export_usd_bn": 18.12,
        "semi_yoy_pct": 243.8,
        "prev_full_month": "2026-11",
        "prev_full_month_semi_usd_bn": 62.98,
        "prev_full_month_semi_yoy_pct": 264.9,
        "memory_share_pct": 90.4,
        "hs_dram_code": "8542321010",
        "portal_id": KR_CUSTOMS_PORTAL_ID,
        "status": "baseline",
    },
    "jp_seaj_equipment": {
        "month": "2026-11",
        "billings_3ma_jpy_bn": 597.92,
        "yoy_pct": 47.4,
        "fy2026_forecast_jpy_tn": 6.5502,
        "fy2026_forecast_yoy_pct": 26.0,
        "fy2027_forecast_jpy_tn": 7.4017,
        "fy2027_forecast_yoy_pct": 13.0,
        "status": "baseline",
    },
    "tw_moea_orders": {
        "month": "2026-11",
        "total_usd_bn": 56.8,
        "total_yoy_pct": 11.4,
        "electronics_yoy_pct": 18.2,
        "ict_yoy_pct": 14.5,
        "status": "baseline",
    },
    "eu_esef_filings": {
        "total_fetched": 0,
        "latest_filings": [],
        "countries_covered": ["NL", "DE", "FR", "DK", "GB"],
        "status": "baseline",
    },
}

# 具備半導體／硬體資本支出高度連動的商業模式 ID
_TECH_SUPPLY_CHAIN_BMS = frozenset({
    "moat_heavy_capex",
    "custom_equipment",
    "spec_upgrade_mfg",
    "asset_light_design_retail",
})


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(float(val)) else None
    s = str(val).strip().replace(",", "").replace("%", "").replace("+", "")
    if not s or s in ("-", "N/A", "null", "None"):
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


# ── 一、各國官方硬數據解析器（純函式）────────────────────────────────────────

def parse_kr_customs_semi_response(raw_bytes: bytes) -> dict[str, Any]:
    """解析韓國關稅廳（관세청）10日/20日出口暫定值或 HS 確定值（同時支援 JSON 與 XML）。"""
    text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return {"ok": False, "error": "韓國關稅廳回傳空白"}

    items: list[dict[str, Any]] = []
    if text.startswith("{") or text.startswith("["):
        try:
            payload = json.loads(text)
        except ValueError as e:
            return {"ok": False, "error": f"韓國關稅廳 JSON 解析失敗：{e}"}
        if isinstance(payload, list):
            items = [x for x in payload if isinstance(x, dict)]
        elif isinstance(payload, dict):
            # 支援 data.go.kr 標準 response.body.items.item 或扁平 items/data
            resp_blk = payload.get("response") if isinstance(payload.get("response"), dict) else {}
            body = resp_blk.get("body") if isinstance(resp_blk.get("body"), dict) else {}
            items_blk = body.get("items")
            raw_items = items_blk.get("item") if isinstance(items_blk, dict) else items_blk
            if raw_items is None:
                raw_items = payload.get("items") or payload.get("data") or []
            if isinstance(raw_items, dict):
                items = [raw_items]
            elif isinstance(raw_items, list):
                items = [x for x in raw_items if isinstance(x, dict)]
    elif text.startswith("<"):
        try:
            root = ET.fromstring(text)
            for node in root.findall(".//item"):
                row = {child.tag: (child.text or "").strip() for child in node}
                if row:
                    items.append(row)
        except ET.ParseError as e:
            return {"ok": False, "error": f"韓國關稅廳 XML 解析失敗：{e}"}
    else:
        return {"ok": False, "error": "韓國關稅廳回傳格式非 JSON/XML"}

    if not items:
        return {"ok": False, "error": "韓國關稅廳資料列為空"}

    # 篩選半導體（반도체 / semiconductor / HS 8542）；找不到就視為解析失敗
    semi_rows: list[dict[str, Any]] = []
    for r in items:
        blob = " ".join(str(v) for v in r.values()).lower()
        if any(k in blob for k in ("반도체", "semiconductor", "8542", "dram", "memory")):
            semi_rows.append(r)
    if not semi_rows and not any("semi_export_usd_bn" in r or "semi_yoy_pct" in r for r in items):
        return {"ok": False, "error": "韓國關稅廳回傳沒有半導體列（不得以出口總計代替）"}
    chosen = semi_rows[-1] if semi_rows else items[-1]

    period = str(
        chosen.get("period")
        or chosen.get("year")
        or chosen.get("priodTitle")
        or chosen.get("statDate")
        or ""
    ).strip()
    m_ym = re.search(r"(20\d{2})\s*[-./年]?\s*(0[1-9]|1[0-2])(?:\s*[-./月]?\s*(\d{2}))?", period)
    obs = (f"{m_ym.group(1)}-{m_ym.group(2)}" + (f"-{m_ym.group(3)}" if m_ym.group(3) else "")) if m_ym else ""
    # 支援美元金額（expDlr 單位通常為千美元或美元，另支援直接欄位 semi_export_usd_bn）
    usd_bn = _to_float(chosen.get("semi_export_usd_bn"))
    if usd_bn is None:
        exp_dlr = _to_float(chosen.get("expDlr") or chosen.get("exportUsd"))
        if exp_dlr is not None:
            unit_hint = str(chosen.get("unit") or "").strip().upper()
            if unit_hint in ("USD", "DOLLAR", "DOLLARS"):
                usd_bn = exp_dlr / 1e9
            elif unit_hint in ("THOUSAND_USD", "KUSD", "1000USD"):
                usd_bn = exp_dlr / 1e6
            elif exp_dlr >= 1e8:
                usd_bn = exp_dlr / 1e9
            elif exp_dlr >= 1e3:
                usd_bn = exp_dlr / 1e6
            else:
                usd_bn = exp_dlr
    yoy = _to_float(
        chosen.get("semi_yoy_pct")
        or chosen.get("expYoy")
        or chosen.get("yoy_pct")
        or chosen.get("incrsRate")
    )
    if usd_bn is None and yoy is None:
        return {"ok": False, "error": "韓國關稅廳缺少有效出口金額或年增率欄位"}

    return {
        "ok": True,
        "period": period,
        "date": obs,  # 認不出日期就留空，不以今天代替；沒有日期的區塊不計分
        "semi_export_usd_bn": round(usd_bn, 2) if usd_bn is not None else None,
        "semi_yoy_pct": round(yoy, 1) if yoy is not None else None,
        "rows_parsed": len(items),
        "portal_id": KR_CUSTOMS_PORTAL_ID,
        "status": "live",
    }


def parse_jp_seaj_html_or_json(raw_bytes: bytes) -> dict[str, Any]:
    """解析日本 SEAJ 月度日本製半導體設備銷售速報（3 個月移動平均，支援 JSON 與官網 HTML）。"""
    text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return {"ok": False, "error": "SEAJ 回傳空白"}

    if text.startswith("{"):
        try:
            j = json.loads(text)
            bill = _to_float(j.get("billings_3ma_jpy_bn") or j.get("billings_jpy_bn"))
            yoy = _to_float(j.get("yoy_pct"))
            if bill is not None or yoy is not None:
                return {
                    "ok": True,
                    "month": str(j.get("month") or ""),
                    "billings_3ma_jpy_bn": round(bill, 2) if bill is not None else None,
                    "yoy_pct": round(yoy, 1) if yoy is not None else None,
                    "status": "live",
                }
        except ValueError:
            pass

    # 解析 SEAJ 英文/日文統計表格或快訊文字（例如 "Nov 2026: 597,915 million yen (+47.4% YoY)" 或 <tr><td>2026/11</td><td>597,915</td><td>+47.4%</td></tr>）
    tr_matches = re.findall(r"<tr[^>]*>(.*?)</tr>", text, flags=re.IGNORECASE | re.DOTALL)
    parsed_rows: list[tuple[str, float, float | None]] = []
    for tr in tr_matches:
        cells = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.IGNORECASE | re.DOTALL)]
        if len(cells) < 2:
            continue
        m_date = re.search(r"(20\d{2})\s*[-/年.]\s*(\d{1,2})", cells[0])
        if not m_date:
            continue
        ym = f"{m_date.group(1)}-{int(m_date.group(2)):02d}"
        val = _to_float(cells[1])
        yoy = _to_float(cells[2]) if len(cells) >= 3 else None
        if val is not None and val > 0:
            # 若數值大於 10,000 代表單位為百萬日圓（million JPY），自動換算為十億日圓（billion JPY）
            bill_bn = val / 1000.0 if val >= 10000.0 else val
            parsed_rows.append((ym, bill_bn, yoy))

    if parsed_rows:
        parsed_rows.sort(key=lambda x: x[0])
        ym_l, bill_l, yoy_l = parsed_rows[-1]
        return {
            "ok": True,
            "month": ym_l,
            "billings_3ma_jpy_bn": round(bill_l, 2),
            "yoy_pct": round(yoy_l, 1) if yoy_l is not None else None,
            "rows_parsed": len(parsed_rows),
            "status": "live",
        }

    return {"ok": False, "error": "SEAJ 頁面未偵測到標準月度設備銷售表格"}


def parse_tw_moea_orders(raw_bytes: bytes) -> dict[str, Any]:
    """解析台灣經濟部外銷訂單（支援標準 JSON 與 HTML 表格）。"""
    text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return {"ok": False, "error": "經濟部外銷訂單回傳空白"}

    if text.startswith("{") or text.startswith("["):
        try:
            data = json.loads(text)
            row = data[-1] if isinstance(data, list) and data else (data if isinstance(data, dict) else {})
            tot_bn = _to_float(row["total_usd_bn"] if row.get("total_usd_bn") is not None else row.get("total_usd"))
            tot_yoy = _to_float(row["total_yoy_pct"] if row.get("total_yoy_pct") is not None else row.get("yoy_pct"))
            elec_yoy = _to_float(row.get("electronics_yoy_pct"))
            ict_yoy = _to_float(row.get("ict_yoy_pct"))
            if tot_yoy is not None or elec_yoy is not None:
                return {
                    "ok": True,
                    "month": str(row.get("month") or row.get("period") or ""),
                    "total_usd_bn": round(tot_bn, 2) if tot_bn is not None else None,
                    "total_yoy_pct": round(tot_yoy, 1) if tot_yoy is not None else None,
                    "electronics_yoy_pct": round(elec_yoy, 1) if elec_yoy is not None else None,
                    "ict_yoy_pct": round(ict_yoy, 1) if ict_yoy is not None else None,
                    "status": "live",
                }
        except ValueError:
            pass

    # 解析經濟部 HTML 統計表格（支援西元 2026/11、2026-11 或民國 115年11月）
    tr_matches = re.findall(r"<tr[^>]*>(.*?)</tr>", text, flags=re.IGNORECASE | re.DOTALL)
    html_rows: list[tuple[str, float | None, float | None, float | None, float | None]] = []
    for tr in tr_matches:
        cells = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.IGNORECASE | re.DOTALL)]
        if len(cells) < 2:
            continue
        ym = ""
        m_ad = re.search(r"(20\d{2})\s*[-/年.]\s*(\d{1,2})", cells[0])
        m_roc = re.search(r"(1\d{2})\s*[-/年.]\s*(\d{1,2})", cells[0])
        if m_ad:
            ym = f"{m_ad.group(1)}-{int(m_ad.group(2)):02d}"
        elif m_roc:
            ym = f"{int(m_roc.group(1)) + 1911}-{int(m_roc.group(2)):02d}"
        if not ym:
            continue
        tot_v = _to_float(cells[1])
        tot_bn = (tot_v / 1000.0 if tot_v >= 1000.0 else tot_v) if (tot_v is not None and tot_v > 0) else None
        tot_yoy = _to_float(cells[2]) if len(cells) >= 3 else None
        elec_yoy = _to_float(cells[3]) if len(cells) >= 4 else None
        ict_yoy = _to_float(cells[4]) if len(cells) >= 5 else None
        if tot_yoy is not None or elec_yoy is not None or tot_bn is not None:
            html_rows.append((ym, tot_bn, tot_yoy, elec_yoy, ict_yoy))
    if html_rows:
        html_rows.sort(key=lambda x: x[0])
        ym_l, tot_bn_l, tot_yoy_l, elec_yoy_l, ict_yoy_l = html_rows[-1]
        return {
            "ok": True,
            "month": ym_l,
            "total_usd_bn": round(tot_bn_l, 2) if tot_bn_l is not None else None,
            "total_yoy_pct": round(tot_yoy_l, 1) if tot_yoy_l is not None else None,
            "electronics_yoy_pct": round(elec_yoy_l, 1) if elec_yoy_l is not None else None,
            "ict_yoy_pct": round(ict_yoy_l, 1) if ict_yoy_l is not None else None,
            "rows_parsed": len(html_rows),
            "status": "live",
        }

    return {"ok": False, "error": "經濟部外銷訂單缺少可解析之數值欄位"}


def parse_eu_esef_filings_json(raw_bytes: bytes) -> dict[str, Any]:
    """解析歐盟 ESEF XBRL 公開 API（`filings.xbrl.org/api/filings`，JSON:API `data` + `included`）。"""
    try:
        payload = json.loads(raw_bytes.decode("utf-8-sig", errors="replace"))
    except ValueError as e:
        return {"ok": False, "error": f"ESEF JSON 解析失敗：{e}"}

    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return {"ok": False, "error": "ESEF 回傳缺少 JSON:API data 陣列"}

    # 建立 included entity 索引（JSON:API relationship resolution）
    entity_map: dict[str, dict[str, Any]] = {}
    raw_inc = payload.get("included")
    for inc in (raw_inc if isinstance(raw_inc, list) else []):
        if isinstance(inc, dict) and inc.get("type") == "entity":
            eid = str(inc.get("id") or "")
            attrs = inc.get("attributes") if isinstance(inc.get("attributes"), dict) else {}
            if eid:
                entity_map[eid] = {
                    "name": str(attrs.get("name") or ""),
                    "identifier": str(attrs.get("identifier") or ""),
                }

    filings: list[dict[str, Any]] = []
    countries: set[str] = set()
    for item in payload["data"]:
        if not isinstance(item, dict):
            continue
        attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
        rels = item.get("relationships") if isinstance(item.get("relationships"), dict) else {}
        ent_blk = rels.get("entity") if isinstance(rels.get("entity"), dict) else {}
        rel_ent = ent_blk.get("data") if isinstance(ent_blk.get("data"), dict) else {}
        eid = str(rel_ent.get("id") or "")
        ent = entity_map.get(eid, {})
        country = str(attrs.get("country") or "").upper()
        if country:
            countries.add(country)
        filings.append({
            "filing_id": str(item.get("id") or ""),
            "entity_name": ent.get("name") or str(attrs.get("entity_name") or eid),
            "lei": ent.get("identifier") or "",
            "country": country,
            "period_end": str(attrs.get("period_end") or "")[:10],
            "processed": str(attrs.get("processed") or "")[:10],
            "report_url": str(attrs.get("report_url") or ""),
            "error_count": int(_to_float(attrs.get("error_count")) or 0),
        })

    return {
        "ok": True,
        "date": max((f["processed"] for f in filings), default=""),
        "total_fetched": len(filings),
        "countries_covered": sorted(countries),
        "latest_filings": filings[:15],
        "status": "live",
    }


def parse_openfigi_response(raw_bytes: bytes, jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """解析 Bloomberg OpenFIGI `/v3/mapping` 批次對齊結果。"""
    try:
        arr = json.loads(raw_bytes.decode("utf-8-sig", errors="replace"))
    except ValueError:
        return []
    if not isinstance(arr, list):
        return []

    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(arr):
        req_job = jobs[idx] if idx < len(jobs) else {}
        if isinstance(entry, dict) and isinstance(entry.get("data"), list) and entry["data"]:
            first = entry["data"][0]
            out.append({
                "ok": True,
                "query": req_job,
                "figi": str(first.get("figi") or ""),
                "compositeFIGI": str(first.get("compositeFIGI") or ""),
                "shareClassFIGI": str(first.get("shareClassFIGI") or ""),
                "ticker": str(first.get("ticker") or ""),
                "exchCode": str(first.get("exchCode") or ""),
                "name": str(first.get("name") or ""),
                "securityType": str(first.get("securityType") or ""),
                "source": "openfigi_live",
            })
        else:
            err = entry.get("error") or entry.get("warning") if isinstance(entry, dict) else "no_match"
            out.append({"ok": False, "query": req_job, "error": str(err)})
    return out


def map_identifiers_openfigi(
    jobs: list[dict[str, Any]],
    *,
    api_key: str | None = None,
    timeout: float = 8.0,
    fetcher: Any | None = None,
) -> dict[str, Any]:
    """透過 Bloomberg OpenFIGI v3 批次對齊跨市場代號／ISIN，離線或查無時退回內建核心龍頭對照表。"""
    if not jobs:
        return {"ok": False, "error": "jobs 不可為空", "results": []}

    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if api_key:
        headers["X-OPENFIGI-APIKEY"] = api_key

    try:
        body = json.dumps(jobs).encode("utf-8")
        if fetcher is not None:
            raw = fetcher(OPENFIGI_MAPPING_URL, body, headers)
        else:
            if not str(OPENFIGI_MAPPING_URL).lower().startswith("https://"):
                raise ValueError(f"僅允許 HTTPS 端點：{OPENFIGI_MAPPING_URL!r}")
            req = urllib.request.Request(OPENFIGI_MAPPING_URL, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise ValueError(f"回應超過 {MAX_RESPONSE_BYTES} 位元組上限")
        parsed = parse_openfigi_response(raw, jobs)
        if parsed:
            return {"ok": True, "source": "openfigi_live", "count": len(parsed), "results": parsed}
    except Exception as e:
        live_err = str(e)
    else:
        live_err = "empty_response"

    # 離線退回內建核心龍頭對照表
    fallback: list[dict[str, Any]] = []
    for jb in jobs:
        val = str(jb.get("idValue") or "").strip().upper()
        hit = OFFLINE_BELLWETHER_FIGI_MAP.get(val)
        if hit is None:
            for rec in OFFLINE_BELLWETHER_FIGI_MAP.values():
                if rec["isin"].upper() == val or rec["figi"].upper() == val:
                    hit = rec
                    break
        if hit:
            fallback.append({"ok": True, "query": jb, **hit, "source": "offline_bellwether_map"})
        else:
            fallback.append({"ok": False, "query": jb, "error": f"offline_unmapped ({live_err})"})

    return {
        "ok": True,
        "source": "offline_bellwether_fallback",
        "live_error": live_err,
        "count": len(fallback),
        "results": fallback,
    }


# ── 二、快照載入與多源容錯同步（Sync）────────────────────────────────────────

def load_apac_eu_hard_data_snapshot(
    path: Path = APAC_EU_HARD_DATA_FILE,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """載入本機 v13 亞太半導體硬數據與歐盟 ESEF 快照；若無則回傳內建範例結構（不計分）。"""
    snap = json.loads(json.dumps(DEFAULT_APAC_EU_HARD_DATA))
    if path.exists():
        try:
            disk = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(disk, dict):
                snap.update(disk)
        except Exception:
            pass
    if overrides and isinstance(overrides, dict):
        for k, v in overrides.items():
            if v is not None:
                snap[k] = prov.merge_override(snap.get(k), v) if isinstance(v, dict) else v
    return snap


def sync_apac_eu_hard_data(
    *,
    out_path: Path = APAC_EU_HARD_DATA_FILE,
    timeout: float = 10.0,
    fetcher: Any | None = None,
    kr_service_key: str | None = None,
) -> dict[str, Any]:
    """同步韓國關稅廳、日本 SEAJ、台灣經濟部外銷訂單與歐盟 ESEF XBRL，逐一容錯隔離。"""
    snap = load_apac_eu_hard_data_snapshot(out_path) if out_path is not None else json.loads(json.dumps(DEFAULT_APAC_EU_HARD_DATA))
    prov.demote_live_to_cached(snap, MAX_AGE_DAYS)
    updated: list[str] = []
    errors: list[str] = []

    def _fetch(name: str, url: str) -> bytes:
        if fetcher is not None:
            return fetcher(name, url)
        if not str(url).lower().startswith("https://"):
            raise ValueError(f"僅允許 HTTPS 端點：{url!r}")
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise ValueError(f"回應超過 {MAX_RESPONSE_BYTES} 位元組上限")
            return data

    # 1. 韓國關稅廳（若有 serviceKey 或測試注入 fetcher）
    key = kr_service_key or os.environ.get("DATA_GO_KR_API_KEY", "").strip()
    if key or fetcher is not None:
        try:
            kr_url = f"{KR_CUSTOMS_API_BASE}?serviceKey={urllib.parse.quote(key)}&type=json"
            raw = _fetch("kr_customs_semi", kr_url)
            parsed = parse_kr_customs_semi_response(raw)
            if parsed.get("ok"):
                snap["kr_customs_semi"] = parsed  # 整塊換掉，不把內建欄位混進實測區塊
                updated.append("kr_customs_semi")
            else:
                errors.append(f"kr_customs_semi: {parsed.get('error')}")
        except Exception as e:
            errors.append(f"kr_customs_semi: {e}")

    # 2. 日本 SEAJ 半導體設備 3MA
    try:
        raw = _fetch("jp_seaj_equipment", JP_SEAJ_EN_STATS_URL)
        parsed = parse_jp_seaj_html_or_json(raw)
        if parsed.get("ok"):
            snap["jp_seaj_equipment"] = parsed  # 整塊換掉，不把內建欄位混進實測區塊
            updated.append("jp_seaj_equipment")
        else:
            errors.append(f"jp_seaj_equipment: {parsed.get('error')}")
    except Exception as e:
        errors.append(f"jp_seaj_equipment: {e}")

    # 3. 台灣經濟部外銷訂單
    try:
        raw = _fetch("tw_moea_orders", TW_MOEA_ORDERS_URL)
        parsed = parse_tw_moea_orders(raw)
        if parsed.get("ok"):
            snap["tw_moea_orders"] = parsed  # 整塊換掉，不把內建欄位混進實測區塊
            updated.append("tw_moea_orders")
        else:
            errors.append(f"tw_moea_orders: {parsed.get('error')}")
    except Exception as e:
        errors.append(f"tw_moea_orders: {e}")

    # 4. 歐盟 ESEF XBRL（免金鑰公開 API）
    try:
        raw = _fetch("eu_esef_filings", EU_ESEF_FILINGS_URL)
        parsed = parse_eu_esef_filings_json(raw)
        if parsed.get("ok"):
            snap["eu_esef_filings"] = parsed
            updated.append("eu_esef_filings")
        else:
            errors.append(f"eu_esef_filings: {parsed.get('error')}")
    except Exception as e:
        errors.append(f"eu_esef_filings: {e}")

    prov.summarize_sources(snap, MAX_AGE_DAYS, version="v13", baseline_as_of=DEFAULT_APAC_EU_HARD_DATA["as_of_date"])
    snap["fetched_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds") if updated else None
    snap["updated_providers"] = updated
    snap["errors"] = errors

    if out_path is not None:
        prov.atomic_write_json(out_path, snap)
    return snap


# ── 三、第八柱：亞太半導體硬數據週期評分（嚴格產業門檻過濾）────────────────────

def score_supply_chain_hard_data(
    hard_data: dict[str, Any] | None = None,
    *,
    business_model_id: str = "general_operating",
    is_tech_supply_chain: bool = False,
    today: dt.date | None = None,
) -> dict[str, Any]:
    """依韓關稅廳 10/20 日出口、日 SEAJ 設備與台外銷訂單判定亞太半導體景氣週期，並僅對科技供應鏈標的施加受限對數勝算。"""
    hd = hard_data if isinstance(hard_data, dict) else load_apac_eu_hard_data_snapshot()
    kr = prov.usable(hd.get("kr_customs_semi"), max_age_days=MAX_AGE_DAYS["kr_customs_semi"], today=today)
    jp = prov.usable(hd.get("jp_seaj_equipment"), max_age_days=MAX_AGE_DAYS["jp_seaj_equipment"], today=today)
    tw = prov.usable(hd.get("tw_moea_orders"), max_age_days=MAX_AGE_DAYS["tw_moea_orders"], today=today)

    kr_yoy = _to_float(kr.get("semi_yoy_pct"))
    jp_yoy = _to_float(jp.get("yoy_pct"))
    tw_elec_yoy = _to_float(tw.get("electronics_yoy_pct") if tw.get("electronics_yoy_pct") is not None else tw.get("total_yoy_pct"))

    # 計算亞太硬數據綜合景氣分（-3 ~ +3）
    pts = 0.0
    notes: list[str] = []
    if kr_yoy is not None:
        notes.append(f"韓半導體出口 YoY {kr_yoy:+.1f}%")
        if kr_yoy >= 30.0:
            pts += 1.2
        elif kr_yoy >= 10.0:
            pts += 0.6
        elif kr_yoy <= -15.0:
            pts -= 1.2
        elif kr_yoy < 0.0:
            pts -= 0.6
    if jp_yoy is not None:
        notes.append(f"日 SEAJ 設備 YoY {jp_yoy:+.1f}%")
        if jp_yoy >= 20.0:
            pts += 1.0
        elif jp_yoy >= 5.0:
            pts += 0.5
        elif jp_yoy <= -15.0:
            pts -= 1.0
        elif jp_yoy < 0.0:
            pts -= 0.5
    if tw_elec_yoy is not None:
        notes.append(f"台電子外銷訂單 YoY {tw_elec_yoy:+.1f}%")
        if tw_elec_yoy >= 15.0:
            pts += 0.8
        elif tw_elec_yoy >= 5.0:
            pts += 0.4
        elif tw_elec_yoy <= -10.0:
            pts -= 0.8
        elif tw_elec_yoy < 0.0:
            pts -= 0.4

    n_series = sum(1 for v in (kr_yoy, jp_yoy, tw_elec_yoy) if v is not None)
    if n_series < 2:
        # 三個來源至少要有兩個實測值才談「週期」；不足時不給任何加減分
        pts = 0.0
        cycle_id = "insufficient_data"
        cycle_label = f"可用實測數據不足（{n_series}/3），無法判定週期"
    elif pts >= 2.2:
        cycle_id = "supercycle_expansion"
        cycle_label = "亞太半導體超週期擴張（韓出口×日設備×台訂單三線共振）"
    elif pts >= 0.8:
        cycle_id = "healthy_upcycle"
        cycle_label = "亞太科技供應鏈穩健上行"
    elif pts <= -1.5:
        cycle_id = "downcycle_contraction"
        cycle_label = "亞太半導體景氣下行收縮（須防範去庫存與稼動率下滑）"
    else:
        cycle_id = "inventory_digestion"
        cycle_label = "亞太供應鏈庫存去化／結構分化"

    # 嚴格產業門檻：僅對科技供應鏈商業模式或明確映射標的施加對數勝算（-0.25 ~ +0.25）
    applicable = bool(is_tech_supply_chain or (business_model_id in _TECH_SUPPLY_CHAIN_BMS))
    if applicable:
        raw_delta = (pts / 3.0) * 0.25
        delta = max(-0.25, min(0.25, round(raw_delta, 3)))
        detail = f"{cycle_label}｜" + ("；".join(notes) if notes else "沒有可用的實測數據")
    else:
        delta = 0.0
        detail = f"非半導體／科技硬體鏈（{business_model_id}），不套用亞太硬數據偏移（目前週期：{cycle_id}）"

    return {
        "pillar": "8. 亞太半導體硬數據週期",
        "delta": delta,
        "applicable": applicable,
        "cycle_id": cycle_id,
        "cycle_label": cycle_label,
        "signal": cycle_label if applicable else "產業不適用（中性 0.0）",
        "detail": detail,
        "hard_data_source": str(hd.get("source") or "caller_input"),
        "data_available": n_series >= 2,
        "coverage": prov.coverage_of(hd, {k: MAX_AGE_DAYS[k] for k in SCORED_BLOCKS}, today=today),
    }
