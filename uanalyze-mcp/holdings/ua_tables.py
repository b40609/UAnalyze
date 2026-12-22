"""優分析選項 A Phase 1a：2 張全市場整表（快速選股表＋訂單能見度）與免費隨頁 3 件套解析／儲存層。

設計鐵律：
1. 全純函式解析、零瀏覽器依賴、100% 離線可測。
2. 強制讀取回應內的 `column_title` 動態映射匿名欄位（`ua*_cp`），絕不寫死年度（如 2026）；
   若核心欄位缺失或出現未知 `ua*_cp` 欄位，立即拋出 `UASchemaError`（防優分析改版靜默錯讀）。
3. 每筆儲存資料一律標記 `source_tier`：
   - 整表數值、新高名單、同業池 → `ua_private_data`
   - `guides`（20 步結構摘要）、`stock-questions`（3 大爭議題）→ `ua_private_ai_summary`（強制附未核實警語）
4. 優分析訂單能見度表僅定位為「全市場粗篩標籤」，絕不取代 MOPS Stage B 原始存貨與合約負債金額。
"""
from __future__ import annotations

import tempfile

import os

import math

import datetime as dt
import json
import sys
import re
from pathlib import Path
from typing import Any

from .portfolio import PRIVATE
from .source_tier import TIER_UA_AI, TIER_UA_DATA, UNVERIFIED_AI_NOTICE, tag_record

UA_DIR = PRIVATE / "ua_data"
MARKET_TABLES_DIR = UA_DIR / "market_tables"
EXTRAS_DIR = UA_DIR / "extras"

_EPS_GROWTH_TITLE_RE = re.compile(r"^(\d{4})EPS增長率\(估\)$")
_ANON_COL_RE = re.compile(r"^ua[a-z0-9_]+$", re.I)

EPS_GROWTH_KNOWN_TITLES = {
    "名稱": "stock_title",
    "細產業分類": "sub_industry",
    "3日漲幅(%)": "chg_3d_pct",
    "5日外資買賣超": "foreign_5d_ua",
}

ORDER_VISIBILITY_KNOWN_TITLES = {
    "名稱": "stock_title",
    "季報公佈日": "report_date",
    "細產業分類": "sub_industry",
    "月營收年增率": "rev_yoy_pct",
    "短期月營收趨勢": "rev_trend",
    "近12月營收合計年增率": "rev_12m_yoy_pct",
    "存貨季增率": "inv_qoq_pct",
    "短期存銷比趨勢": "inv_sales_trend",
    "合約負債佔營收幾%": "cl_to_rev_pct",
    "季合約負債季增率": "cl_qoq_pct",
}

HIGH_RANKING_KNOWN_TITLES = {
    "名稱": "stock_title",
    "最新股價(元)": "close",
    "距離季線(%)": "vs_ma60_pct",
    "法人是否由賣轉買": "insti_turn_buy",
    "獲利提示": "profit_hint",
    "股價淨值比(倍)": "pb",
    "本益比(倍)": "pe",
    "現金殖利率(%)": "yield_pct",
}


class UASchemaError(ValueError):
    """優分析整表 column_title 缺失、核心欄位失蹤或出現未登記匿名代號時拋出。"""


def _to_float(v: Any) -> float | None:
    if v is None or isinstance(v, bool) or v == "" or v == "--":
        return None
    if isinstance(v, (int, float)):
        fv = float(v)
        return fv if math.isfinite(fv) else None
    try:
        fv = float(str(v).replace(",", "").strip())
        return fv if math.isfinite(fv) else None
    except ValueError:
        return None


def _to_str(v: Any) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _norm_slash_date(v: Any) -> str | None:
    s = _to_str(v)
    if not s:
        return None
    m = re.match(r"^(\d{4})[/-](\d{1,2})[/-](\d{1,2})", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return s


def _extract_column_map(body: dict[str, Any], table_name: str) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """從標準優分析 rankings_table 回應抽離 {col_key: cn_title} 與資料列。"""
    if not isinstance(body, dict):
        raise UASchemaError(f"{table_name}：回應非 JSON 物件")
    data_box = body.get("data")
    if not isinstance(data_box, dict):
        raise UASchemaError(f"{table_name}：缺少 data 物件")
    col_titles_raw = data_box.get("column_title")
    if not isinstance(col_titles_raw, list) or not col_titles_raw:
        raise UASchemaError(f"{table_name}：缺少 column_title 欄位定義表，拒絕盲猜匿名欄位")
    col_map: dict[str, str] = {}
    for entry in col_titles_raw:
        if isinstance(entry, dict):
            for k, v in entry.items():
                col_map[str(k).strip()] = str(v).strip()
    rows = data_box.get("data")
    if not isinstance(rows, list):
        raise UASchemaError(f"{table_name}：data.data 非清單")
    return col_map, rows


def _check_unknown_row_cols(
    rows: list[dict[str, Any]],
    col_map: dict[str, str],
    table_name: str,
    *,
    strict: bool,
) -> list[str]:
    """檢查資料列是否出現 column_title 未宣告之未知匿名代號（ua*_cp）。"""
    unknown: set[str] = set()
    for r in rows[:20]:
        if not isinstance(r, dict):
            continue
        for k in r.keys():
            if k in ("stock_title", "stock_code", "stock_name"):
                continue
            if _ANON_COL_RE.match(k) and k not in col_map:
                unknown.add(k)
    unknown_list = sorted(unknown)
    if unknown_list and strict:
        raise UASchemaError(f"{table_name}：偵測到未在 column_title 宣告之未知匿名欄位 {unknown_list}")
    return unknown_list


def parse_eps_growth_rankings(body: dict[str, Any], *, strict: bool = True) -> dict[str, Any]:
    """解析快速選股表 `EPSGrowthRankings`（依 column_title 動態解碼年度 EPS 成長率與細產業分類）。"""
    col_map, rows = _extract_column_map(body, "EPSGrowthRankings")
    unknown_row_cols = _check_unknown_row_cols(rows, col_map, "EPSGrowthRankings", strict=strict)

    key_for_field: dict[str, str] = {}
    growth_year_cols: dict[str, str] = {}  # year -> col_key
    unknown_titles: list[str] = []

    for col_k, title in col_map.items():
        if title in EPS_GROWTH_KNOWN_TITLES:
            key_for_field[EPS_GROWTH_KNOWN_TITLES[title]] = col_k
            continue
        m_yr = _EPS_GROWTH_TITLE_RE.match(title)
        if m_yr:
            growth_year_cols[m_yr.group(1)] = col_k
            continue
        unknown_titles.append(f"{col_k}:{title}")

    if "sub_industry" not in key_for_field or not growth_year_cols:
        raise UASchemaError(
            f"EPSGrowthRankings：缺少核心欄位（需含『細產業分類』與至少一欄『YYYYEPS增長率(估)』），實得 {col_map}"
        )
    if unknown_titles and strict:
        raise UASchemaError(f"EPSGrowthRankings：偵測到未預期欄位標題 {unknown_titles}，請先更新 schema 對應表")

    parsed: dict[str, dict[str, Any]] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        code = _to_str(r.get("stock_code"))
        if not code:
            continue
        g_map: dict[str, float] = {}
        for yr in sorted(growth_year_cols.keys()):
            val = _to_float(r.get(growth_year_cols[yr]))
            if val is not None:
                g_map[yr] = round(val, 2)
        rec: dict[str, Any] = {
            "code": code,
            "name": _to_str(r.get("stock_name")) or "",
            "sub_industry": _to_str(r.get(key_for_field["sub_industry"])),
            "chg_3d_pct": _to_float(r.get(key_for_field.get("chg_3d_pct", ""))),
            "foreign_5d_ua": _to_float(r.get(key_for_field.get("foreign_5d_ua", ""))),
            "eps_growth_est": g_map,
        }
        parsed[code] = tag_record(rec, TIER_UA_DATA)

    return {
        "table": "EPSGrowthRankings",
        "column_map": col_map,
        "growth_years": sorted(growth_year_cols.keys()),
        "count": len(parsed),
        "unknown_columns": unknown_row_cols + unknown_titles,
        "stocks": parsed,
    }


def parse_order_visibility_rankings(body: dict[str, Any], *, strict: bool = True) -> dict[str, Any]:
    """解析訂單能見度全市場整表 `OrderVisibilitySingleRankings`（粗篩標籤，不取代 MOPS Stage B 原始金額）。"""
    col_map, rows = _extract_column_map(body, "OrderVisibilitySingleRankings")
    unknown_row_cols = _check_unknown_row_cols(rows, col_map, "OrderVisibilitySingleRankings", strict=strict)

    key_for_field: dict[str, str] = {}
    unknown_titles: list[str] = []
    for col_k, title in col_map.items():
        if title in ORDER_VISIBILITY_KNOWN_TITLES:
            key_for_field[ORDER_VISIBILITY_KNOWN_TITLES[title]] = col_k
        else:
            unknown_titles.append(f"{col_k}:{title}")

    required = ("sub_industry", "inv_qoq_pct", "inv_sales_trend", "cl_to_rev_pct", "cl_qoq_pct")
    missing_req = [f for f in required if f not in key_for_field]
    if missing_req:
        raise UASchemaError(f"OrderVisibilitySingleRankings：缺少核心欄位 {missing_req}，實得 {col_map}")
    if unknown_titles and strict:
        raise UASchemaError(f"OrderVisibilitySingleRankings：偵測到未預期欄位標題 {unknown_titles}，請先更新 schema 對應表")

    parsed: dict[str, dict[str, Any]] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        code = _to_str(r.get("stock_code"))
        if not code:
            continue
        rec: dict[str, Any] = {
            "code": code,
            "name": _to_str(r.get("stock_name")) or "",
            "report_date": _norm_slash_date(r.get(key_for_field.get("report_date", ""))),
            "sub_industry": _to_str(r.get(key_for_field["sub_industry"])),
            "rev_yoy_pct": _to_float(r.get(key_for_field.get("rev_yoy_pct", ""))),
            "rev_trend": _to_str(r.get(key_for_field.get("rev_trend", ""))),
            "rev_12m_yoy_pct": _to_float(r.get(key_for_field.get("rev_12m_yoy_pct", ""))),
            "inv_qoq_pct": _to_float(r.get(key_for_field["inv_qoq_pct"])),
            "inv_sales_trend": _to_str(r.get(key_for_field["inv_sales_trend"])),
            "cl_to_rev_pct": _to_float(r.get(key_for_field["cl_to_rev_pct"])),
            "cl_qoq_pct": _to_float(r.get(key_for_field["cl_qoq_pct"])),
            "role_note": "全市場粗篩標籤（原始存貨與合約負債金額仍以 MOPS Stage B 為準）",
        }
        parsed[code] = tag_record(rec, TIER_UA_DATA)

    return {
        "table": "OrderVisibilitySingleRankings",
        "column_map": col_map,
        "count": len(parsed),
        "unknown_columns": unknown_row_cols + unknown_titles,
        "stocks": parsed,
    }


def parse_high_rankings(body: dict[str, Any], *, label: str = "120High", strict: bool = False) -> list[dict[str, Any]]:
    """解析快速選股表同頁順收之 120／240 日創新高名單（零額外頁面動作）。"""
    col_map, rows = _extract_column_map(body, label)
    _check_unknown_row_cols(rows, col_map, label, strict=strict)
    key_for_field: dict[str, str] = {}
    for col_k, title in col_map.items():
        if title in HIGH_RANKING_KNOWN_TITLES:
            key_for_field[HIGH_RANKING_KNOWN_TITLES[title]] = col_k
    out: list[dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        code = _to_str(r.get("stock_code"))
        if not code:
            continue
        item = {
            "code": code,
            "name": _to_str(r.get("stock_name")) or "",
            "close": _to_float(r.get(key_for_field.get("close", ""))),
            "vs_ma60_pct": _to_float(r.get(key_for_field.get("vs_ma60_pct", ""))),
            "insti_turn_buy": _to_str(r.get(key_for_field.get("insti_turn_buy", ""))),
            "profit_hint": _to_str(r.get(key_for_field.get("profit_hint", ""))),
            "pb": _to_float(r.get(key_for_field.get("pb", ""))),
            "pe": _to_float(r.get(key_for_field.get("pe", ""))),
            "yield_pct": _to_float(r.get(key_for_field.get("yield_pct", ""))),
        }
        out.append(tag_record(item, TIER_UA_DATA))
    return out


# ── 免費隨頁附帶 3 件套解析（零額外動作） ──────────────────────────────────

# ── 個股導航員分類（零額外請求：/api/guides/{code} 在切換股票時由頁面自己載入）──────────────
# 「股票分類」步驟（metadata.single_type == "IndexRating"）的說明會寫出分類套件的評分，例如
# 「被評為景氣循環股70分、轉機股62分」或「評分結果顯示長期成長屬性75分」；
# 「循環週期」步驟（single_type == "KeyIndicator"）會寫「目前處於復甦中段」。
# 只抽出分類名稱、分數與循環位置的短語，不轉存說明全文。
_NAV_TRAIL_WORDS = (
    r"(?:股票|股|屬性|類型|型|類)"
    r"|(?:分數|得分|評分)"
    r"|(?:僅有|只有|只得|僅得|僅為|只為|僅達|只達|高達|約為|約有|僅|只|達|約|為|有|得|獲|拿)"
)
_NAV_SCORE_RE = re.compile(
    rf"([一-鿿]{{2,8}}?)(?:{_NAV_TRAIL_WORDS})*[\s:：]*(\d{{1,3}})\s*分(?![位鐘之數])"
)
_NAV_TRAIL_RE = re.compile(rf"(?:{_NAV_TRAIL_WORDS})+$")
_NAV_CLASS_ROOTS = ("成長", "循環", "轉機", "資產", "股息", "配息", "收息", "價值", "防禦", "穩定", "穩健", "定存")
# 已知分類名稱（優分析分類套件與林區六類）；擷取到的字串以「結尾」比對，避免把「被評為」之類前綴算進名稱
_NAV_KNOWN = ("長期成長", "景氣循環", "穩定成長", "緩慢成長", "快速成長", "高速成長", "穩健成長", "資產價值",
              "高股息", "穩定配息", "轉機", "資產", "價值", "防禦", "定存")
_NAV_FILLER = set("被評為是顯示屬於的與及和且或其列偏而但惟雖在於對則卻")
_NAV_LEAD_RE = re.compile(
    r"^(?:此股|該股|本股|個股|公司|目前|另外|此外|同時|反觀|至於|結果|評分|套件|指標)+"
)


def _nav_name(raw: str) -> str | None:
    raw = _NAV_TRAIL_RE.sub("", raw.strip())
    for name in _NAV_KNOWN:
        if raw.endswith(name):
            return name
    t = raw
    while len(t) > 2:
        t2 = _NAV_LEAD_RE.sub("", t)
        if t2 != t and len(t2) >= 2:
            t = t2
            continue
        if len(t) > 4 or t[0] in _NAV_FILLER:
            t = t[1:]
            continue
        break
    return t if any(root in t for root in _NAV_CLASS_ROOTS) else None


_NAV_CYCLE_RE = re.compile(r"處於([^，。,；;：:！!？?\s]{2,16})")
NAV_SRC = "優分析個股導航員（隨頁已載入的 /api/guides 分類與循環週期步驟說明；第三方 AI 撰寫，未核實）"


def _nav_steps(body: Any) -> tuple[str | None, str | None, str | None]:
    """回傳 (分類步驟說明, 循環週期步驟說明, generated_at)。"""
    if not isinstance(body, dict):
        return None, None, None
    data = body.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("stages"), list):
        return None, None, None
    rating = cycle = None
    for st in data["stages"]:
        if not isinstance(st, dict):
            continue
        for step in st.get("steps") or []:
            if not isinstance(step, dict):
                continue
            meta = step.get("metadata") if isinstance(step.get("metadata"), dict) else {}
            typ = str(meta.get("single_type") or "")
            name = str(step.get("name") or "")
            desc = str(step.get("description") or "")
            if not desc:
                continue
            if rating is None and (typ == "IndexRating" or "分類" in name or "股票類型" in name):
                rating = desc
            elif cycle is None and (typ == "KeyIndicator" or "循環週期" in name or "週期位" in name):
                cycle = desc
    return rating, cycle, _to_str(data.get("generated_at"))


def parse_nav_classification(body: Any) -> dict[str, Any] | None:
    """從 guides 原始回應解析導航員分類分數與循環位置；沒有可解析內容回 None。

    回傳欄位與人工讀取時寫進每日快照的格式一致：
    nav_class（例：「景氣循環 70、轉機 62」）、nav_scores、nav_primary、cycle_stage、nav_generated_at、nav_src。
    """
    rating, cycle, gen_at = _nav_steps(body)
    scores: dict[str, int] = {}
    for m in _NAV_SCORE_RE.finditer(rating or ""):
        name, val = _nav_name(m.group(1)), int(m.group(2))
        if name is None or not (0 <= val <= 100):
            continue
        scores.setdefault(name, val)
    cyc = None
    m_c = _NAV_CYCLE_RE.search(cycle or "")
    if m_c:
        cyc = m_c.group(1)
    if not scores and not cyc:
        return None
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    out: dict[str, Any] = {
        "nav_class": "、".join(f"{k} {v}" for k, v in ranked) if ranked else None,
        "nav_scores": dict(ranked),
        "nav_primary": ranked[0][0] if ranked else None,
        "cycle_stage": cyc,
        "nav_generated_at": gen_at,
        "nav_src": NAV_SRC,
    }
    return out


def parse_guides(body: dict[str, Any], code: str) -> dict[str, Any] | None:
    """解析 `/api/guides/{code}`：萃取 3 階段 20 步結構標題與簡短重點（不轉載長篇原稿），標註第三方 AI 摘要。"""
    if not isinstance(body, dict):
        return None
    stages_raw = (body.get("data") or {}).get("stages")
    if not isinstance(stages_raw, list) or not stages_raw:
        return None
    stages_out = []
    total_steps = 0
    for st in stages_raw:
        if not isinstance(st, dict):
            continue
        steps_out = []
        for step in st.get("steps") or []:
            if not isinstance(step, dict):
                continue
            meta = step.get("metadata") or {}
            refs = meta.get("ref") or []
            # 僅留存標題、引導問句與極精簡重點前綴（<= 160 字），不搬運長篇專有文章
            snippet = ""
            if refs and isinstance(refs, list) and isinstance(refs[0], dict):
                raw_c = str(refs[0].get("content") or "").strip().splitlines()
                if raw_c:
                    snippet = raw_c[0].strip()[:160]
            steps_out.append({
                "id": step.get("id"),
                "name": _to_str(step.get("name")) or "",
                "question": _to_str(meta.get("question")),
                "snippet": snippet or None,
            })
            total_steps += 1
        stages_out.append({
            "id": st.get("id"),
            "name": _to_str(st.get("name")) or "",
            "steps": steps_out,
        })
    return tag_record({
        "code": str(code),
        "total_steps": total_steps,
        "stages": stages_out,
        "nav": parse_nav_classification(body),
    }, TIER_UA_AI)


def parse_stock_questions(body: dict[str, Any], code: str) -> dict[str, Any] | None:
    """解析 `/api/stock-questions?stock_code={code}`：萃取 3 大核心爭議題，強制標註第三方 AI 摘要（未核實）。"""
    if not isinstance(body, dict):
        return None
    d = body.get("data")
    if not isinstance(d, dict):
        return None
    qs = [str(x).strip() for x in (d.get("questions") or []) if str(x).strip()]
    if not qs:
        return None
    return tag_record({
        "code": str(d.get("stock_code") or code),
        "analyzed_at": _to_str(d.get("analyzed_at")),
        "questions": qs,
    }, TIER_UA_AI)


def parse_stock_pool(body: dict[str, Any], code: str) -> dict[str, Any] | None:
    """解析 `/StockComparisonStockPool/{code}`：萃取細分主產業、直接同業與子概念池（結構化資料）。"""
    if not isinstance(body, dict):
        return None
    d = body.get("data")
    if not isinstance(d, dict):
        return None
    peers = [str(x).strip() for x in (d.get("data") or []) if str(x).strip()]
    main_peers = [str(x).strip() for x in (d.get("main_industry_peers") or []) if str(x).strip()]
    sub_inds = []
    for si in d.get("sub_industries") or []:
        if isinstance(si, dict) and si.get("name"):
            sub_inds.append({
                "name": str(si["name"]).strip(),
                "stocks": [str(x).strip() for x in (si.get("stocks") or []) if str(x).strip()],
            })
    if not peers and not main_peers and not sub_inds:
        return None
    return tag_record({
        "code": str(d.get("stock_code") or code),
        "name": _to_str(d.get("stock_name")) or "",
        "main_industry": _to_str(d.get("main_industry")),
        "peers": peers,
        "main_industry_peers": main_peers,
        "sub_industries": sub_inds,
    }, TIER_UA_DATA)


# ── 合併寫入與查詢 ─────────────────────────────────────────────────────────

def compute_eps_growth_cagr(
    eps_growth_est: dict[str, float] | None,
    *,
    asof_year: int | None = None,
    max_years: int = 3,
) -> tuple[float | None, list[str]]:
    """從快速選股表的未來各年 EPS 增長率（%），計算真正前瞻年度（year > asof_year）之幾何平均年化增長率（%）。

    數學口徑對齊 card.py：
      EPS(Y0+3) / EPS(Y0) = (1 + g_{Y0+1}) * (1 + g_{Y0+2}) * (1 + g_{Y0+3})
    因此必須嚴格排除 year <= asof_year（例如 2026 年底時 g_2026 屬 2025->2026 成長，不可與 TTM EPS 重複計算）。
    """
    if not eps_growth_est:
        return None, []
    ref_y = asof_year if asof_year is not None else dt.date.today().year
    items = sorted(
        (
            (yr, float(v))
            for yr, v in eps_growth_est.items()
            if str(yr).isdigit() and int(yr) > ref_y and v is not None and float(v) > -95.0
        ),
        key=lambda x: int(x[0]),
    )
    if not items:
        return None, []
    picked = items[:max_years]
    prod = 1.0
    for _, g_pct in picked:
        prod *= 1.0 + g_pct / 100.0
    if prod <= 0:
        return None, [yr for yr, _ in picked]
    cagr_pct = round((prod ** (1.0 / len(picked)) - 1.0) * 100.0, 1)
    return cagr_pct, [yr for yr, _ in picked]


_CODE_RE = re.compile(r"^[0-9A-Za-z]{4,6}$")
_ASOF_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _validate_code(code: str) -> str:
    s = str(code or "").strip()
    if not _CODE_RE.match(s):
        raise ValueError(f"無效股票代號（僅允許 4~6 碼英數）：{code!r}")
    return s


def _validate_asof(asof: str) -> str:
    s = str(asof or "").strip()
    if not _ASOF_RE.match(s):
        raise ValueError(f"無效日期格式（須為 YYYY-MM-DD）：{asof!r}")
    return s


def merge_and_save_market_tables(
    asof: str,
    eps_parsed: dict[str, Any] | None,
    ov_parsed: dict[str, Any] | None,
    *,
    high120: list[dict[str, Any]] | None = None,
    high240: list[dict[str, Any]] | None = None,
    tables_dir: Path = MARKET_TABLES_DIR,
    incremental: bool = False,
) -> dict[str, Any]:
    """合併 2 張全市場整表與新高名單並落地 `latest.json` 與 `{asof}.json`（全部帶 source_tier）。
    incremental=True 時（供被動側錄使用），先讀取既有 `latest.json` 保留其餘表與代號，僅更新本次有抓到的部分。
    """
    asof = _validate_asof(asof)
    eps_stocks = (eps_parsed or {}).get("stocks") or {}
    ov_stocks = (ov_parsed or {}).get("stocks") or {}
    has_eps = bool(eps_parsed is not None and eps_stocks)
    has_ov = bool(ov_parsed is not None and ov_stocks)
    has_h120 = high120 is not None
    has_h240 = high240 is not None
    hi120_set = {x["code"] for x in (high120 or []) if x.get("code") and _CODE_RE.match(str(x["code"]))}
    hi240_set = {x["code"] for x in (high240 or []) if x.get("code") and _CODE_RE.match(str(x["code"]))}

    prev_payload = load_market_tables(tables_dir) if incremental else {}
    prev_stocks: dict[str, dict[str, Any]] = (
        dict(prev_payload.get("stocks") or {}) if isinstance(prev_payload, dict) else {}
    )
    if incremental:
        if not has_h120:
            hi120_set = set(prev_payload.get("high_120_codes") or [])
        if not has_h240:
            hi240_set = set(prev_payload.get("high_240_codes") or [])

    all_codes = sorted(
        (set(prev_stocks.keys()) if incremental else set())
        | set(eps_stocks.keys())
        | set(ov_stocks.keys())
        | (hi120_set if has_h120 else set())
        | (hi240_set if has_h240 else set())
    )
    asof_year = int(asof[:4])
    merged_stocks: dict[str, dict[str, Any]] = {}
    for code in all_codes:
        if not _CODE_RE.match(str(code)):
            continue
        prev_rec = prev_stocks.get(code) or {}
        er = eps_stocks.get(code)
        orr = ov_stocks.get(code)

        if er is not None:
            g_est = er.get("eps_growth_est") or {}
            cagr_3y, cagr_yrs = compute_eps_growth_cagr(g_est, asof_year=asof_year, max_years=3)
            chg_3d = er.get("chg_3d_pct")
            f5_ua = er.get("foreign_5d_ua")
        elif incremental and prev_rec:
            g_est = prev_rec.get("eps_growth_est") or {}
            cagr_3y = prev_rec.get("eps_growth_cagr_est")
            cagr_yrs = prev_rec.get("eps_growth_cagr_years") or []
            chg_3d = prev_rec.get("chg_3d_pct")
            f5_ua = prev_rec.get("foreign_5d_ua")
        else:
            g_est, cagr_3y, cagr_yrs, chg_3d, f5_ua = {}, None, [], None, None

        if orr is not None:
            ov_obj = {
                "report_date": orr.get("report_date"),
                "rev_yoy_pct": orr.get("rev_yoy_pct"),
                "rev_trend": orr.get("rev_trend"),
                "rev_12m_yoy_pct": orr.get("rev_12m_yoy_pct"),
                "inv_qoq_pct": orr.get("inv_qoq_pct"),
                "inv_sales_trend": orr.get("inv_sales_trend"),
                "cl_to_rev_pct": orr.get("cl_to_rev_pct"),
                "cl_qoq_pct": orr.get("cl_qoq_pct"),
                "role_note": "全市場粗篩標籤（原始存貨與合約負債金額仍以 MOPS Stage B 為準）",
                "source_tier": TIER_UA_DATA,
            }
        elif incremental and prev_rec:
            ov_obj = prev_rec.get("order_visibility")
        else:
            ov_obj = None

        rec: dict[str, Any] = {
            "code": code,
            "name": (er or {}).get("name") or (orr or {}).get("name") or prev_rec.get("name") or "",
            "asof": asof if (er is not None or orr is not None) else (prev_rec.get("asof") or asof),
            "sub_industry": (er or {}).get("sub_industry") or (orr or {}).get("sub_industry") or prev_rec.get("sub_industry"),
            "eps_growth_est": g_est,
            "eps_growth_cagr_est": cagr_3y,
            "eps_growth_cagr_years": cagr_yrs,
            "chg_3d_pct": chg_3d,
            "foreign_5d_ua": f5_ua,
            "is_120d_high": code in hi120_set,
            "is_240d_high": code in hi240_set,
            "order_visibility": ov_obj,
        }
        merged_stocks[code] = tag_record(rec, TIER_UA_DATA)

    table_asofs = dict((prev_payload.get("table_asofs") or {}) if incremental else {})
    if has_eps:
        table_asofs["eps_growth"] = asof
    if has_ov:
        table_asofs["order_visibility"] = asof
    if has_h120:
        table_asofs["high_120"] = asof
    if has_h240:
        table_asofs["high_240"] = asof

    eps_total = sum(1 for r in merged_stocks.values() if r.get("eps_growth_est"))
    ov_total = sum(1 for r in merged_stocks.values() if r.get("order_visibility"))
    payload = tag_record({
        "asof": max([asof] + [v for v in table_asofs.values() if _ASOF_RE.match(str(v))]),
        "table_asofs": table_asofs,
        "updated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "schema_version": "phase1a_v1",
        "eps_growth_count": eps_total,
        "eps_growth_years": (eps_parsed or {}).get("growth_years") or (prev_payload.get("eps_growth_years") if incremental else []) or [],
        "order_visibility_count": ov_total,
        "high_120_codes": sorted(hi120_set),
        "high_240_codes": sorted(hi240_set),
        "total_codes": len(merged_stocks),
        "stocks": merged_stocks,
    }, TIER_UA_DATA)

    tables_dir.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    for _dst in (tables_dir / f"{asof}.json", tables_dir / "latest.json"):
        _tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=tables_dir, suffix=".tmp", delete=False
            ) as _tf:
                _tmp_path = Path(_tf.name)
                _tf.write(blob)
                _tf.flush()
                os.fsync(_tf.fileno())
            os.replace(_tmp_path, _dst)
            _tmp_path = None
        finally:
            if _tmp_path is not None:
                _tmp_path.unlink(missing_ok=True)
    # 僅在正式 MARKET_TABLES_DIR 且正式 market.db 已存在時，自動追加至 ua_consensus_history（絕不汙染測試環境）
    try:
        if Path(tables_dir).resolve() == MARKET_TABLES_DIR.resolve():
            from .store import DEFAULT_DB, Store
            if DEFAULT_DB.exists():
                from .history_backfill import append_market_table_to_consensus_history
                st_hist = Store(DEFAULT_DB)
                try:
                    append_market_table_to_consensus_history(st_hist, payload)
                finally:
                    st_hist.db.close()
    except Exception as e:  # noqa: BLE001
        # 共識軌跡只是附帶累積，失敗不影響主流程，但要留下紀錄（排程日誌看得到）
        print(f"[ua_hist] 整表共識軌跡寫入 ua_consensus_history 失敗：{type(e).__name__}: {e}", file=sys.stderr)
    return payload


def load_market_tables(tables_dir: Path = MARKET_TABLES_DIR) -> dict[str, Any]:
    """讀取最新全市場優分析 2 張整表快取；不存在時回傳空字典。"""
    f = Path(tables_dir) / "latest.json"
    if not f.exists():
        return {}
    try:
        j = json.loads(f.read_text(encoding="utf-8"))
        return j if isinstance(j, dict) else {}
    except (OSError, ValueError):
        return {}


def load_ua_market_row(code: str, *, tables_dir: Path = MARKET_TABLES_DIR) -> dict[str, Any] | None:
    """查單一代號之優分析全市場整表資料。"""
    j = load_market_tables(tables_dir)
    stocks = j.get("stocks") or {}
    row = stocks.get(str(code).strip())
    return dict(row) if isinstance(row, dict) else None


def save_stock_extras(
    code: str,
    *,
    guides: dict[str, Any] | None = None,
    questions: dict[str, Any] | None = None,
    pool: dict[str, Any] | None = None,
    asof: str | None = None,
    extras_dir: Path = EXTRAS_DIR,
) -> dict[str, Any] | None:
    """儲存單股免費隨頁附帶 3 件套（guides / stock-questions / StockComparisonStockPool）。"""
    if not any((guides, questions, pool)):
        return None
    code = _validate_code(code)
    if asof is not None:
        asof = _validate_asof(asof)
    extras_dir = Path(extras_dir)
    extras_dir.mkdir(parents=True, exist_ok=True)
    p = extras_dir / f"{code}.json"
    cur: dict[str, Any] = {}
    if p.exists():
        try:
            cur = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cur = {}
    cur["code"] = code
    cur["asof"] = asof or dt.date.today().isoformat()
    cur["updated_at"] = dt.datetime.now().isoformat(timespec="seconds")
    cur["source_tier"] = TIER_UA_DATA
    if guides:
        cur["guides"] = guides
    if questions:
        cur["questions"] = questions
    if pool:
        cur["peer_pool"] = pool
    # 若任一區塊屬第三方 AI 摘要，頂層加註未核實警語方便消費端一眼辨識
    if cur.get("guides") or cur.get("questions"):
        cur["ai_summary_notice"] = UNVERIFIED_AI_NOTICE
    _tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=extras_dir, suffix=".tmp", delete=False
        ) as _tf:
            _tmp_path = Path(_tf.name)
            json.dump(cur, _tf, ensure_ascii=False, indent=1)
            _tf.flush()
            os.fsync(_tf.fileno())
        os.replace(_tmp_path, p)
        _tmp_path = None
    finally:
        if _tmp_path is not None:
            _tmp_path.unlink(missing_ok=True)
    return cur


def load_ua_extras(code: str, *, extras_dir: Path = EXTRAS_DIR) -> dict[str, Any] | None:
    """讀取單股免費隨頁附帶 3 件套快取。"""
    try:
        safe_code = _validate_code(code)
    except ValueError:
        return None
    base = Path(extras_dir).resolve()
    p = (base / f"{safe_code}.json").resolve()
    if p.parent != base or not p.exists():
        return None
    try:
        j = json.loads(p.read_text(encoding="utf-8"))
        return j if isinstance(j, dict) else None
    except (OSError, ValueError):
        return None
