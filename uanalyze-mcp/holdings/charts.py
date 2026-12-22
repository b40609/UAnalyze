"""優分析同款 6 大基本面／估值互動圖表資料引擎與離線單檔 HTML 渲染器（Chart Studio）。

核心特色：
1. 100% 基於本機 `market.db` 官方公開資料（零額外優分析請求、零風控風險）重現 6 張優分析核心看板圖：
   - 圖 1：本益比／股價淨值比河流圖（PE/PB River Band，5 年歷史分位帶＋收盤價疊線）
   - 圖 2：月營收與長短期均線（3M vs 12M）＋ YoY% 雙軸柱折圖
   - 圖 3：單季三率（毛利率／營益率／淨利率）＋ 營業費用率飛輪
   - 圖 4：存貨結構（原料／在製品／製成品或總存貨）＋ 存銷比轉折（作弊工具主圖）
   - 圖 5：合約負債與佔單季營收比重（訂單能見度主圖，內建 5% 顯著性虛線基準）
   - 圖 6：資本支出（CAPEX）vs 折舊攤提＋自由現金流（FCF）＆ 年度 EPS 實際 vs 選配法人共識虛線
2. 嚴格來源分級防線：年度法人預估（`ua_forecast`）一律打上 `source_tier: "ua_private_data"`，
   經 `source_tier.strip_non_public()` 自動剝除，確保對外分享零外流。
3. 離線內嵌 Tree-Shaken Apache ECharts（`holdings/vendor/echarts-charts.min.js`），完全不依賴外部 CDN。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.charts 3017              # 印出 3017 六圖資料摘要
  python -X utf8 -m holdings.charts 3017 --html       # 產出單檔離線 private/dashboard/chart_3017.html
"""
from __future__ import annotations

import math

import argparse
import datetime as dt
import html as html_lib
import json
import re
import sys
from pathlib import Path
from typing import Any

from .card import latest_ua
from .os_ui import inject_os_ui
from .phase2_views import build_kline_layers
from .portfolio import PRIVATE
from .source_tier import TIER_UA_DATA, tag_record
from .stock_brief import build_stock_brief
from .store import DEFAULT_DB, Store
from .ua_tables import MARKET_TABLES_DIR, compute_eps_growth_cagr, load_market_tables

HERE = Path(__file__).resolve().parent
VENDOR_ECHARTS = HERE / "vendor" / "echarts-charts.min.js"
VENDOR_LWC = HERE / "vendor" / "lightweight-charts.standalone.min.js"
VENDOR_KLINECHARTS = HERE / "vendor" / "klinecharts.min.js"
OUT_DIR = PRIVATE / "dashboard"

_VALID_CODE_RE = re.compile(r"^[0-9A-Za-z]{4,6}$")


def _validate_stock_code(code: str) -> str:
    s = str(code or "").strip()
    if not _VALID_CODE_RE.match(s):
        raise ValueError(f"無效台股代號（僅允許 4~6 碼英數）：{code!r}")
    return s


def _quantile(sorted_vals: list[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    n = len(sorted_vals)
    pos = q * (n - 1)
    lo = int(pos)
    hi = min(n - 1, lo + 1)
    frac = pos - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 2)


def _r(v: Any, digits: int = 2) -> float | None:
    if v is None:
        return None
    try:
        return round(float(v), digits)
    except (TypeError, ValueError):
        return None


def _quarter_statutory_date(q_str: str) -> str:
    """將季別轉為台股法定公告截止日（防前視偏誤）：Q1→05-15、Q2→08-14、Q3→11-14、Q4→隔年03-31。"""
    s = str(q_str or "").strip()
    if len(s) >= 6 and s[:4].isdigit() and s[4] in ("Q", "q") and s[5] in "1234":
        yr = int(s[:4])
        q = s[5]
        if q == "1":
            return f"{yr}-05-15"
        if q == "2":
            return f"{yr}-08-14"
        if q == "3":
            return f"{yr}-11-14"
        return f"{yr + 1}-03-31"
    return f"{s[:4]}-12-31"


def _build_river(
    store: Store,
    code: str,
    *,
    max_points: int = 160,
    public_only: bool = False,
) -> dict[str, Any]:
    """建置本益比／本淨比河流圖序列：
    - 分位數與倍數帶嚴格按「每月最後一筆（月底月頻）」等權重取樣計算，消除近期日頻樣本權重偏誤；
    - 真實交易所收盤價與推估價（缺日收盤之早期月份）嚴格分線標示，不混充收盤價；
    - 最新本益比／本淨比只看最新一筆，為空（虧損）時回傳 None 絕不拿舊值充當現值；
    - public_only=True 時純讀 market_quotes，絕不讀 prices 表，消除持股密度側通道（F-01）。
    """
    per_rows = store.db.execute(
        "SELECT date, pe, pb, yield FROM per WHERE code=? ORDER BY date ASC",
        (code,),
    ).fetchall()
    if not per_rows:
        return {"ready": False, "dates": []}

    # 收盤價對照：本機版優先 prices 其次 market_quotes；公開分享版純用 market_quotes 絕不讀 prices
    px_map: dict[str, float] = {}
    for r in store.db.execute("SELECT date, close FROM market_quotes WHERE code=? AND close>0", (code,)):
        px_map[r["date"]] = float(r["close"])
    used_prices_tbl = False
    if not public_only:
        for r in store.db.execute("SELECT date, close FROM prices WHERE code=? AND close>0", (code,)):
            px_map[r["date"]] = float(r["close"])
            used_prices_tbl = True

    # 由 fin_market 建 TTM EPS 與每股淨值序列（嚴格對齊法定公告期限防前視偏誤）
    fm_rows = store.db.execute(
        "SELECT date, eps_q, nav_per_share FROM fin_market WHERE code=? ORDER BY date ASC",
        (code,),
    ).fetchall()
    q_list = [dict(r) for r in fm_rows]
    ttm_eps_by_q: list[tuple[str, float | None, float | None]] = []
    for i, r in enumerate(q_list):
        win = [q_list[j]["eps_q"] for j in range(max(0, i - 3), i + 1) if q_list[j]["eps_q"] is not None]
        ttm_eps = sum(win) if len(win) == 4 else None
        nav = float(r["nav_per_share"]) if r.get("nav_per_share") is not None else None
        ttm_eps_by_q.append((_quarter_statutory_date(r["date"]), ttm_eps, nav))
    ttm_eps_by_q.sort(key=lambda x: x[0])

    def _ttm_for_date(iso_d: str) -> tuple[float | None, float | None]:
        best_eps = best_nav = None
        for qd, te, nv in ttm_eps_by_q:
            if qd <= iso_d:
                if te is not None:
                    best_eps = te
                if nv is not None:
                    best_nav = nv
            else:
                break
        return best_eps, best_nav

    # 按 yyyy-mm 重取樣為每月最後一筆（等權月頻），供分位數與倍數帶計算（杜絕近期日頻佔 29% 扭曲）
    monthly_by_ym: dict[str, Any] = {}
    for r in per_rows:
        ym = str(r["date"])[:7]
        monthly_by_ym[ym] = r
    monthly_rows = [monthly_by_ym[ym] for ym in sorted(monthly_by_ym.keys())]

    pe_pos = sorted(float(r["pe"]) for r in monthly_rows if r["pe"] is not None and 0 < float(r["pe"]) < 300)
    pb_pos = sorted(float(r["pb"]) for r in monthly_rows if r["pb"] is not None and 0 < float(r["pb"]) < 60)

    pe_mults = [
        _quantile(pe_pos, q) for q in (0.10, 0.25, 0.50, 0.75, 0.90)
    ] if len(pe_pos) >= 12 else []
    pb_mults = [
        _quantile(pb_pos, q) for q in (0.10, 0.25, 0.50, 0.75, 0.90)
    ] if len(pb_pos) >= 12 else []

    # 均勻抽樣（月頻樣本＋最後一筆最新交易日，確保 X 軸時間密度一致）
    plot_rows = list(monthly_rows)
    if per_rows[-1]["date"] != plot_rows[-1]["date"]:
        plot_rows.append(per_rows[-1])
    n = len(plot_rows)
    if n > max_points:
        step = (n - 1) / (max_points - 1)
        idxs = sorted({int(round(i * step)) for i in range(max_points)} | {0, n - 1})
        sampled = [plot_rows[i] for i in idxs]
    else:
        sampled = plot_rows

    dates: list[str] = []
    pe_vals: list[float | None] = []
    pb_vals: list[float | None] = []
    prices: list[float | None] = []
    est_prices: list[float | None] = []
    pe_bands: list[list[float | None]] = [[] for _ in range(len(pe_mults))]
    pb_bands: list[list[float | None]] = [[] for _ in range(len(pb_mults))]

    for r in sampled:
        d = r["date"]
        pe = _r(r["pe"], 2) if (r["pe"] is not None and 0 < float(r["pe"]) < 300) else None
        pb = _r(r["pb"], 2) if (r["pb"] is not None and 0 < float(r["pb"]) < 60) else None
        real_px = px_map.get(d)
        ttm_eps, nav = _ttm_for_date(d)
        # 嚴格區分真實收盤價與推估參考價（絕不把反推值標成真實收盤價）
        est_px = None
        if real_px is None:
            if pe is not None and ttm_eps is not None and ttm_eps > 0:
                est_px = round(pe * ttm_eps, 2)
            elif pb is not None and nav is not None and nav > 0:
                est_px = round(pb * nav, 2)
        base_eps = (
            (real_px / pe) if (real_px is not None and pe is not None and pe > 0)
            else (ttm_eps if (ttm_eps and ttm_eps > 0) else None)
        )
        base_nav = (
            (real_px / pb) if (real_px is not None and pb is not None and pb > 0)
            else (nav if (nav and nav > 0) else None)
        )

        dates.append(d)
        pe_vals.append(pe)
        pb_vals.append(pb)
        prices.append(_r(real_px, 2))
        est_prices.append(_r(est_px, 2))
        for bi, mult in enumerate(pe_mults):
            pe_bands[bi].append(round(base_eps * mult, 2) if (base_eps is not None and mult is not None) else None)
        for bi, mult in enumerate(pb_mults):
            pb_bands[bi].append(round(base_nav * mult, 2) if (base_nav is not None and mult is not None) else None)

    # 嚴格只看最新最後一筆（虧損無本益比即回傳 None，不拿歷史舊值充當現值）
    last_r = per_rows[-1]
    cur_pe = _r(last_r["pe"], 2) if (last_r["pe"] is not None and 0 < float(last_r["pe"]) < 300) else None
    cur_pb = _r(last_r["pb"], 2) if (last_r["pb"] is not None and 0 < float(last_r["pb"]) < 60) else None
    pe_pct = round(sum(1 for x in pe_pos if x <= cur_pe) / len(pe_pos) * 100.0, 1) if (cur_pe is not None and pe_pos) else None
    pb_pct = round(sum(1 for x in pb_pos if x <= cur_pb) / len(pb_pos) * 100.0, 1) if (cur_pb is not None and pb_pos) else None

    span_start = str(monthly_rows[0]["date"])[:7] if monthly_rows else ""
    span_end = str(per_rows[-1]["date"])[:7] if per_rows else ""
    span_label = f"{span_start}～{span_end}（{len(monthly_rows)}月）" if (span_start and span_end) else ""

    return {
        "ready": bool(dates),
        "dates": dates,
        "span_label": span_label,
        "sample_months": len(monthly_rows),
        "price": prices,
        "est_price": est_prices,
        "pe": pe_vals,
        "pb": pb_vals,
        "pe_mults": pe_mults,
        "pe_bands": pe_bands,
        "pe_current": cur_pe,
        "pe_percentile": pe_pct,
        "pb_mults": pb_mults,
        "pb_bands": pb_bands,
        "pb_current": cur_pb,
        "pb_percentile": pb_pct,
        "provenance": {
            "formula": "每月最後一筆等權重取樣，計算歷史 P10／P25／P50／P75／P90 倍數分位帶；收盤價取真實日收盤，早期缺日收盤另線標註推估參考價",
            "source_tables": (
                ["per", "prices", "market_quotes", "fin_market"]
                if (not public_only and used_prices_tbl)
                else ["per", "market_quotes", "fin_market"]
            ),
            "sample_months": len(monthly_rows),
            "pe_valid_months": len(pe_pos),
            "pb_valid_months": len(pb_pos),
            "date_from": str(monthly_rows[0]["date"]) if monthly_rows else None,
            "date_to": str(per_rows[-1]["date"]) if per_rows else None,
        },
    }


def _build_revenue_chart(store: Store, code: str, *, months: int = 36) -> dict[str, Any]:
    rows = store.db.execute(
        "SELECT date, revenue, yoy, cum_yoy FROM revenue WHERE code=? ORDER BY date DESC LIMIT ?",
        (code, months),
    ).fetchall()
    rows = list(reversed(rows))
    if not rows:
        return {"ready": False, "months": []}

    ms: list[str] = []
    rev_b: list[float | None] = []
    yoy: list[float | None] = []
    cum_yoy: list[float | None] = []
    for r in rows:
        ms.append(r["date"])
        # revenue 表單位為仟元 → 除以 1e5 轉為億元
        rev_b.append(round(float(r["revenue"]) / 1e5, 2) if r["revenue"] is not None else None)
        yoy.append(_r(r["yoy"], 1))
        cum_yoy.append(_r(r["cum_yoy"], 1))

    def _ma(arr: list[float | None], w: int) -> list[float | None]:
        out: list[float | None] = []
        for i in range(len(arr)):
            if i + 1 < w:
                out.append(None)
                continue
            win = [x for x in arr[i - w + 1 : i + 1] if x is not None]
            out.append(round(sum(win) / len(win), 2) if len(win) == w else None)
        return out

    valid_revs = [x for x in rev_b if x is not None]
    hi_val = max(valid_revs) if valid_revs else None
    hi_idx = next((i for i in range(len(rev_b) - 1, -1, -1) if rev_b[i] == hi_val), None) if hi_val is not None else None

    return {
        "ready": True,
        "months": ms,
        "rev_b": rev_b,
        "ma3_b": _ma(rev_b, 3),
        "ma12_b": _ma(rev_b, 12),
        "yoy": yoy,
        "cum_yoy": cum_yoy,
        "high_idx": hi_idx,
    }


def _build_margins_chart(store: Store, code: str, *, quarters: int = 24) -> dict[str, Any]:
    rows = store.db.execute(
        "SELECT date, revenue_q, gross_q, opex_q, op_inc_q, net_parent_q, eps_q, equity_parent "
        "FROM fin_market WHERE code=? ORDER BY date DESC LIMIT ?",
        (code, quarters),
    ).fetchall()
    rows = list(reversed(rows))
    if not rows:
        return {"ready": False, "quarters": []}

    qs, gm, om, nm, opx, eps_q = [], [], [], [], [], []
    for r in rows:
        rev = float(r["revenue_q"]) if r["revenue_q"] else None
        qs.append(r["date"])
        gm.append(round(float(r["gross_q"]) / rev * 100.0, 2) if (rev and r["gross_q"] is not None) else None)
        om.append(round(float(r["op_inc_q"]) / rev * 100.0, 2) if (rev and r["op_inc_q"] is not None) else None)
        nm.append(round(float(r["net_parent_q"]) / rev * 100.0, 2) if (rev and r["net_parent_q"] is not None) else None)
        opx.append(round(abs(float(r["opex_q"])) / rev * 100.0, 2) if (rev and r["opex_q"] is not None) else None)
        eps_q.append(_r(r["eps_q"], 2))
    return {
        "ready": True,
        "quarters": qs,
        "gm_pct": gm,
        "om_pct": om,
        "nm_pct": nm,
        "opex_pct": opx,
        "eps_q": eps_q,
    }


def _build_inventory_and_cl_charts(store: Store, code: str, *, quarters: int = 16) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """一次讀取 fin + fin_detail + fin_market 產出存銷比、合約負債與現金流／CAPEX 三張圖。"""
    fin_rows = {
        r["date"]: dict(r)
        for r in store.db.execute("SELECT * FROM fin WHERE code=? ORDER BY date ASC", (code,))
    }
    det_rows = {
        r["date"]: dict(r)
        for r in store.db.execute("SELECT * FROM fin_detail WHERE code=? ORDER BY date ASC", (code,))
    }
    fm_rev = {
        r["date"]: float(r["revenue_q"])
        for r in store.db.execute("SELECT date, revenue_q FROM fin_market WHERE code=? AND revenue_q>0", (code,))
    }

    all_q = sorted(set(fin_rows.keys()) | set(det_rows.keys()))[-quarters:]
    inv_qs, inv_b, inv_raw_b, inv_wip_b, inv_fg_b, inv_ratio = [], [], [], [], [], []
    cl_qs, cl_b, cl_pct = [], [], []
    cf_qs, ocf_b, capex_b, fcf_b, dep_b = [], [], [], [], []
    has_inv_split = False

    for q in all_q:
        f = fin_rows.get(q) or {}
        d = det_rows.get(q) or {}
        rev = f.get("revenue") or fm_rev.get(q)
        inv = f.get("inventory")
        if inv is not None or any(d.get(k) is not None for k in ("inv_raw", "inv_wip", "inv_fg")):
            inv_qs.append(q)
            inv_b.append(round(float(inv) / 1e5, 2) if inv is not None else None)
            r_raw = round(float(d["inv_raw"]) / 1e5, 2) if d.get("inv_raw") is not None else None
            r_wip = round(float(d["inv_wip"]) / 1e5, 2) if d.get("inv_wip") is not None else None
            r_fg = round(float(d["inv_fg"]) / 1e5, 2) if d.get("inv_fg") is not None else None
            if any(x is not None for x in (r_raw, r_wip, r_fg)):
                has_inv_split = True
            inv_raw_b.append(r_raw)
            inv_wip_b.append(r_wip)
            inv_fg_b.append(r_fg)
            inv_ratio.append(round(float(inv) / float(rev), 3) if (inv is not None and rev and rev > 0) else None)

        cl = f.get("contract_liab")
        if cl is not None:
            cl_qs.append(q)
            cl_b.append(round(float(cl) / 1e5, 2))
            cl_pct.append(round(float(cl) / float(rev) * 100.0, 2) if (rev and rev > 0) else None)

        if any(f.get(k) is not None for k in ("ocf_ttm", "capex_ttm", "fcf_ttm")) or d.get("dep_amort_ttm") is not None:
            cf_qs.append(q)
            ocf_b.append(round(float(f["ocf_ttm"]) / 1e5, 2) if f.get("ocf_ttm") is not None else None)
            cap_v = d.get("capex_ttm_abs") if d.get("capex_ttm_abs") is not None else (abs(float(f["capex_ttm"])) if f.get("capex_ttm") is not None else None)
            capex_b.append(round(float(cap_v) / 1e5, 2) if cap_v is not None else None)
            fcf_b.append(round(float(f["fcf_ttm"]) / 1e5, 2) if f.get("fcf_ttm") is not None else None)
            dep_b.append(round(float(d["dep_amort_ttm"]) / 1e5, 2) if d.get("dep_amort_ttm") is not None else None)

    inv_chart = {
        "ready": bool(inv_qs),
        "quarters": inv_qs,
        "inv_b": inv_b,
        "has_split": has_inv_split,
        "inv_raw_b": inv_raw_b,
        "inv_wip_b": inv_wip_b,
        "inv_fg_b": inv_fg_b,
        "inv_to_sales": inv_ratio,
    }
    cl_chart = {
        "ready": bool(cl_qs),
        "quarters": cl_qs,
        "cl_b": cl_b,
        "cl_to_rev_pct": cl_pct,
        "material_threshold_pct": 5.0,
    }
    cf_chart = {
        "ready": bool(cf_qs),
        "quarters": cf_qs,
        "ocf_b": ocf_b,
        "capex_b": capex_b,
        "fcf_b": fcf_b,
        "dep_amort_b": dep_b,
    }
    return inv_chart, cl_chart, cf_chart


def _build_eps_bridge(
    store: Store,
    code: str,
    *,
    include_ua: bool = True,
    ua_dir: Path | None = None,
    tables_dir: Path | None = None,
) -> dict[str, Any]:
    """年度 EPS 實際值（公開 MOPS fin_market）＋ 選配優分析法人預估虛線（標記 ua_private_data）。"""
    rows = store.db.execute(
        "SELECT date, eps_q FROM fin_market WHERE code=? AND eps_q IS NOT NULL ORDER BY date ASC",
        (code,),
    ).fetchall()
    by_yr: dict[str, list[float]] = {}
    for r in rows:
        yr = str(r["date"])[:4]
        by_yr.setdefault(yr, []).append(float(r["eps_q"]))

    actual_years: dict[str, float] = {}
    for yr in sorted(by_yr.keys())[-6:]:
        vals = by_yr[yr]
        if len(vals) == 4:
            actual_years[yr] = round(sum(vals), 2)
    # 最新 TTM EPS 供尚未滿四季當年基準參考
    all_q_eps = [float(r["eps_q"]) for r in rows[-4:]]
    ttm_eps = round(sum(all_q_eps), 2) if len(all_q_eps) == 4 else None

    out: dict[str, Any] = {
        "ready": bool(actual_years or ttm_eps is not None),
        "actual_years": actual_years,
        "ttm_eps": ttm_eps,
        "provenance": {
            "formula": "實際年度 EPS 取 MOPS 公開單季 EPS 滿四季加總；法人預估虛線（僅本機）採個人優分析共識或最後完整年度連乘整表預估成長率",
            "source_tables": ["fin_market"],
            "actual_years_count": len(actual_years),
            "latest_actual_year": sorted(actual_years.keys())[-1] if actual_years else None,
        },
    }

    is_default_db = str(store.path) != ":memory:" and store.path.resolve() == DEFAULT_DB.resolve()
    if include_ua and (is_default_db or ua_dir is not None or tables_dir is not None):
        forecast_eps: dict[str, float] = {}
        est_date: str | None = None
        ua_source = None
        # 1. 優先單股法人共識
        u_stock = (
            latest_ua(code, ua_dir=ua_dir)
            if ua_dir is not None
            else (latest_ua(code) if is_default_db else None)
        )
        if isinstance(u_stock, dict) and isinstance(u_stock.get("eps"), dict):
            est_date = u_stock.get("est_date")
            for k, v in u_stock["eps"].items():
                if str(k).endswith("f") and v is not None:
                    yr = str(k).rstrip("f")
                    forecast_eps[yr] = round(float(v), 2)
            if forecast_eps:
                ua_source = "single_consensus"
        # 2. 無單股共識時，以最後完整實際年度為基期，嚴格從下一年起逐年連續乘上整表預估成長率（缺中間年份即停）
        if not forecast_eps:
            t_dir = tables_dir if tables_dir is not None else (MARKET_TABLES_DIR if is_default_db else None)
            mt = load_market_tables(t_dir) if t_dir is not None else None
            mt_rec = ((mt or {}).get("stocks") or {}).get(code)
            g_map = (mt_rec or {}).get("eps_growth_est") or {}
            if actual_years and g_map:
                last_act_yr = int(sorted(actual_years.keys())[-1])
                base_val = actual_years[str(last_act_yr)]
                if base_val is not None and base_val > 0:
                    cur = base_val
                    next_yr = last_act_yr + 1
                    while str(next_yr) in g_map and g_map[str(next_yr)] is not None:
                        g_pct = float(g_map[str(next_yr)])
                        cur = round(cur * (1.0 + g_pct / 100.0), 2)
                        forecast_eps[str(next_yr)] = cur
                        next_yr += 1
                    if forecast_eps:
                        ua_source = "market_table_implied"
                        est_date = mt.get("asof")
                        cagr_pct, cagr_years = compute_eps_growth_cagr(g_map, asof_year=last_act_yr)
                        out["ua_forecast"] = tag_record(
                            {
                                "eps": forecast_eps,
                                "est_date": est_date,
                                "kind": ua_source,
                                "base_actual_year": str(last_act_yr),
                                "cagr_pct": cagr_pct,
                                "cagr_years": cagr_years,
                            },
                            TIER_UA_DATA,
                        )
        if forecast_eps and "ua_forecast" not in out:
            out["ua_forecast"] = tag_record(
                {"eps": forecast_eps, "est_date": est_date, "kind": ua_source},
                TIER_UA_DATA,
            )

    return out


def _build_kline_chip_chart(
    store: Store,
    code: str,
    *,
    days: int = 180,
    public_only: bool = False,
) -> dict[str, Any]:
    """第 7 張圖：還原日 K 線＋MA20／MA60／MA240 均線＋外資／投信日買賣超多副圖聯動資料。

    - 本機版（public_only=False）採 `store.adjusted_prices(..., include_crash_prices=False)`（含真實 OHLC）；
    - 對外分享版（public_only=True）純用 `market_quotes`＋`crash_adj`（絕不讀 `prices` 表），
      固定 `ohlc_source="market_quotes_close_only"` 與公開 `source_tables`，根除持股側通道（F-01）；
    - 先取 `days + 260` 筆計算完整 240 日均線，再截取最後 `days` 筆輸出以控制單檔離線網頁體積。
    """
    raw = store.adjusted_prices(
        code,
        days + 260,
        include_crash_prices=False,
        public_quotes_only=public_only,
    )
    # 過濾無效收盤並去重排序（lightweight-charts 要求時間嚴格遞增）
    valid: list[dict[str, Any]] = []
    seen_dates: set[str] = set()
    for p in raw:
        d = str(p.get("date") or "")[:10]
        c = p.get("adj_close")
        if not d or d in seen_dates or c is None or isinstance(c, bool):
            continue
        try:
            _cf = float(c)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(_cf) or _cf <= 0:
            continue
        seen_dates.add(d)
        if public_only:
            cf = round(float(c), 2)
            valid.append({
                "time": d,
                "open": cf,
                "high": cf,
                "low": cf,
                "close": cf,
                "volume": round(float(p.get("volume") or 0.0), 1),
                "src": "market_quotes",
            })
            continue
        def _pos_fin(val: Any) -> float | None:
            if val is None or isinstance(val, bool):
                return None
            try:
                fv = float(val)
            except (TypeError, ValueError):
                return None
            return fv if (math.isfinite(fv) and fv > 0) else None

        o = _pos_fin(p.get("adj_open"))
        o = o if o is not None else _cf
        h = _pos_fin(p.get("adj_high"))
        h = h if h is not None else _cf
        lo = _pos_fin(p.get("adj_low"))
        lo = lo if lo is not None else _cf
        cf, of, hf, lf = float(c), float(o), float(h), float(lo)
        # 防呆確保 high >= max(o, c) 且 low <= min(o, c)
        hf = max(hf, of, cf)
        lf = min(lf, of, cf)
        valid.append({
            "time": d,
            "open": round(of, 2),
            "high": round(hf, 2),
            "low": round(lf, 2),
            "close": round(cf, 2),
            "volume": round(float(p.get("volume") or 0.0), 1),
            "src": str(p.get("src") or ""),
        })

    if not valid:
        return {"ready": False, "bars": [], "ma20": [], "ma60": [], "ma240": [], "foreign": [], "trust": []}

    closes = [b["close"] for b in valid]
    start_idx = max(0, len(valid) - days)

    def _ma_series(window: int) -> list[dict[str, Any]]:
        out_ma: list[dict[str, Any]] = []
        if len(valid) < window:
            return out_ma
        run_sum = sum(closes[: window - 1])
        for i in range(window - 1, len(valid)):
            run_sum += closes[i]
            if i >= window:
                run_sum -= closes[i - window]
            if i >= start_idx:
                out_ma.append({"time": valid[i]["time"], "value": round(run_sum / window, 2)})
        return out_ma

    sliced = valid[start_idx:]
    if public_only:
        has_real_ohlc = False
        ohlc_source = "market_quotes_close_only"
        src_tables = ["market_quotes", "crash_adj", "insti"]
    else:
        has_real_ohlc = any((b["high"] != b["low"] or b["open"] != b["close"]) for b in sliced)
        ohlc_source = "prices_ohlc" if has_real_ohlc else "market_quotes_close_only"
        src_tables = ["prices" if has_real_ohlc else "market_quotes", "crash_adj", "insti"]
    bars = [{k: b[k] for k in ("time", "open", "high", "low", "close", "volume")} for b in sliced]

    bar_dates = {b["time"] for b in bars}
    insti_rows = store.series("insti", code, days + 60)
    foreign_arr: list[dict[str, Any]] = []
    trust_arr: list[dict[str, Any]] = []
    seen_insti: set[str] = set()
    for r in insti_rows:
        d = str(r.get("date") or "")[:10]
        if d not in bar_dates or d in seen_insti:
            continue
        seen_insti.add(d)
        if r.get("foreign_net") is not None:
            foreign_arr.append({"time": d, "value": round(float(r["foreign_net"]), 1)})
        if r.get("trust") is not None:
            trust_arr.append({"time": d, "value": round(float(r["trust"]), 1)})

    ma20 = _ma_series(20)
    ma60 = _ma_series(60)
    ma240 = _ma_series(240)
    f_20d = round(sum(x["value"] for x in foreign_arr[-20:]), 1) if foreign_arr else None
    t_20d = round(sum(x["value"] for x in trust_arr[-20:]), 1) if trust_arr else None

    return {
        "ready": True,
        "ohlc_source": ohlc_source,
        "bars": bars,
        "ma20": ma20,
        "ma60": ma60,
        "ma240": ma240,
        "foreign": foreign_arr,
        "trust": trust_arr,
        "last_close": bars[-1]["close"],
        "last_date": bars[-1]["time"],
        "foreign_20d": f_20d,
        "trust_20d": t_20d,
        "provenance": {
            "formula": "向前還原日 K（除權息／減資係數對齊最新真實市價）＋ 簡單移動平均 MA20／MA60／MA240 ＋ 外資／投信每日買賣超（張）",
            "source_tables": src_tables,
            "ohlc_source": ohlc_source,
            "sample_days": len(bars),
            "insti_days": len(foreign_arr),
            "date_from": bars[0]["time"],
            "date_to": bars[-1]["time"],
        },
    }


def build_stock_chart_pack(
    store: Store,
    code: str,
    *,
    include_ua: bool = True,
    public_only: bool = False,
    ua_dir: Path | None = None,
    tables_dir: Path | None = None,
    river_points: int = 140,
    kline_days: int = 180,
) -> dict[str, Any]:
    """為單一代號組裝 7 張離線互動圖表完整資料包（日 K＋均線＋外資投信聯動 ＋ 6 大優分析基本面圖）。"""
    code = _validate_stock_code(code)
    eff_include_ua = False if public_only else include_ua
    names = store.names()
    rec = names.get(code)
    if isinstance(rec, dict):
        name = str(rec.get("name") or code)
        market = str(rec.get("market") or "")
    elif isinstance(rec, (tuple, list)) and len(rec) >= 3:
        market, name = str(rec[1] or ""), str(rec[2] or code)
    elif isinstance(rec, (tuple, list)) and len(rec) == 2:
        name, market = str(rec[0] or code), str(rec[1] or "")
    else:
        name, market = code, ""
    inv_c, cl_c, cf_c = _build_inventory_and_cl_charts(store, code)
    kc = _build_kline_chip_chart(store, code, days=kline_days, public_only=public_only)
    k_layers = build_kline_layers(
        store,
        code,
        kc.get("bars") or [],
        kc.get("ma20") or [],
        kc.get("ma60") or [],
        kc.get("ma240") or [],
        ohlc_source=str(kc.get("ohlc_source") or "market_quotes_close_only"),
        public_only=public_only,
    )
    out_pack: dict[str, Any] = {
        "code": code,
        "name": name,
        "market": market,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "kline_chip": kc,
        "kline_layers": k_layers,
        "river": _build_river(store, code, max_points=river_points, public_only=public_only),
        "revenue": _build_revenue_chart(store, code),
        "margins": _build_margins_chart(store, code),
        "inventory": inv_c,
        "contract_liab": cl_c,
        "cashflow": cf_c,
        "eps_bridge": _build_eps_bridge(
            store, code, include_ua=eff_include_ua, ua_dir=ua_dir, tables_dir=tables_dir
        ),
        # 個股四問決策總覽＋垂直關鍵價位梯（holdings/stock_brief.py 純函式算數值，前端只畫）
        "brief": build_stock_brief(store, code, public_only=public_only, name=name),
    }
    if not public_only:
        has_priv_px = store.db.execute("SELECT 1 FROM prices WHERE code=? LIMIT 1", (code,)).fetchone() is not None
        if has_priv_px:
            pub_kc = _build_kline_chip_chart(store, code, days=kline_days, public_only=True)
            out_pack["_public_kline_chip"] = pub_kc
            out_pack["_public_kline_layers"] = build_kline_layers(
                store,
                code,
                pub_kc.get("bars") or [],
                pub_kc.get("ma20") or [],
                pub_kc.get("ma60") or [],
                pub_kc.get("ma240") or [],
                ohlc_source="market_quotes_close_only",
                public_only=True,
            )
            out_pack["_public_river"] = _build_river(store, code, max_points=river_points, public_only=True)
            out_pack["_public_brief"] = build_stock_brief(store, code, public_only=True, name=name)
    return out_pack


def build_workbench_chart_packs(
    store: Store,
    codes: list[str],
    *,
    max_codes: int = 90,
    include_ua: bool = True,
    public_only: bool = False,
    ua_dir: Path | None = None,
    tables_dir: Path | None = None,
    kline_days: int = 120,
) -> dict[str, dict[str, Any]]:
    """為 research.html 打包精選核心股 7 圖資料集（控制在合理單檔體積內，確保手機 WebKit 秒開）。"""
    seen: list[str] = []
    for c in codes:
        s = str(c).strip()
        if s and s not in seen:
            seen.append(s)
        if len(seen) >= max_codes:
            break
    out: dict[str, dict[str, Any]] = {}
    for c in seen:
        pack = build_stock_chart_pack(
            store,
            c,
            include_ua=include_ua,
            public_only=public_only,
            ua_dir=ua_dir,
            tables_dir=tables_dir,
            river_points=100,
            kline_days=kline_days,
        )
        if pack["kline_chip"]["ready"] or pack["river"]["ready"] or pack["revenue"]["ready"] or pack["margins"]["ready"]:
            out[c] = pack
    return out


def load_echarts_vendor_js() -> str:
    """讀取本機預編譯精簡版 Apache ECharts JS（供離線單檔 HTML 內嵌）。"""
    if VENDOR_ECHARTS.exists():
        return VENDOR_ECHARTS.read_text(encoding="utf-8")
    return ""


def load_lwc_vendor_js() -> str:
    """讀取本機離線 Apache-2.0 Lightweight Charts v5 standalone JS（供日 K＋籌碼多副圖內嵌）。"""
    if VENDOR_LWC.exists():
        return VENDOR_LWC.read_text(encoding="utf-8")
    return ""


def load_klinecharts_vendor_js() -> str:
    """讀取本機離線 Apache-2.0 KLineChart v10 UMD JS（供雙圖層專業覆盤 K 線內嵌）。"""
    if VENDOR_KLINECHARTS.exists():
        return VENDOR_KLINECHARTS.read_text(encoding="utf-8")
    return ""


def render_standalone_chart_html(
    store: Store,
    code: str,
    *,
    out_dir: Path = OUT_DIR,
    include_ua: bool = True,
) -> Path:
    """針對全市場任意個股產出單檔離線互動 7 圖網頁（private/dashboard/chart_<代號>.html）。"""
    pack = build_stock_chart_pack(store, code, include_ua=include_ua, river_points=180, kline_days=180)
    pack.pop("_public_kline_chip", None)
    pack.pop("_public_kline_layers", None)
    pack.pop("_public_river", None)
    pack.pop("_public_brief", None)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = (out_dir / f"chart_{pack['code']}.html").resolve()
    if out_path.parent != out_dir.resolve():
        raise ValueError(f"輸出路徑超出目標目錄：{out_path}")
    echarts_js = load_echarts_vendor_js().replace("</script>", "<\\/script>")
    lwc_js = load_lwc_vendor_js().replace("</script>", "<\\/script>")
    klc_js = load_klinecharts_vendor_js().replace("</script>", "<\\/script>")
    pack_json = json.dumps(pack, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace("</", "<\\/")
    esc_code = html_lib.escape(str(pack["code"]))
    esc_name = html_lib.escape(str(pack["name"]))
    esc_gen = html_lib.escape(str(pack["generated_at"]))

    html = f"""<!doctype html>
<html lang="zh-Hant-TW">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<link rel="icon" href="data:,">
<title>{esc_code} {esc_name}｜UAnalyze 7 大離線互動圖表工作檯</title>
<style>
:root{{--bg:#f6f6f4;--surface:#ffffff;--raised:#fafaf8;--line:rgba(28,30,33,.10);--text:#1c1e21;--text2:#4c5158;--muted:#767b82;--accent:#22477a;--accent-weak:rgba(34,71,122,.09);--good:#236c48;--bad:#b2372a;--warn:#966010;--mono:ui-monospace,Consolas,monospace;--sans:"Noto Sans TC","Microsoft JhengHei UI",system-ui,sans-serif}}
@media (prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--bg:#121417;--surface:#191c21;--raised:#20242b;--line:rgba(230,234,240,.10);--text:#e6eaf0;--text2:#a8b0bc;--muted:#7a828e;--accent:#7fa7dc;--accent-weak:rgba(127,167,220,.14);--good:#56b886;--bad:#e06b5d;--warn:#d8a44c}}}}
:root[data-theme="dark"]{{--bg:#121417;--surface:#191c21;--raised:#20242b;--line:rgba(230,234,240,.10);--text:#e6eaf0;--text2:#a8b0bc;--muted:#7a828e;--accent:#7fa7dc;--accent-weak:rgba(127,167,220,.14);--good:#56b886;--bad:#e06b5d;--warn:#d8a44c}}
*{{box-sizing:border-box}}
html,body{{margin:0;padding:0;min-height:100dvh;background:var(--bg);color:var(--text);font:14px/1.5 var(--sans);overflow-x:hidden;overscroll-behavior:contain;touch-action:pan-y;-webkit-overflow-scrolling:touch}}
.wrap{{max-width:1440px;margin:0 auto;padding:16px 20px 44px}}
.head{{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;padding-bottom:12px;border-bottom:1px solid var(--line);margin-bottom:16px}}
.head h1{{margin:0;font-size:18px}}
.sub{{font-size:12px;color:var(--muted);font-family:var(--mono)}}
.btn{{padding:6px 12px;min-height:38px;border-radius:8px;border:1px solid var(--line);background:var(--surface);color:var(--text);cursor:pointer;font:500 13px var(--sans)}}
.btn[aria-pressed="true"]{{background:var(--accent-weak);border-color:var(--accent);color:var(--accent)}}
.grid{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}}
.card.wide{{grid-column:1 / -1}}
@media (max-width:900px){{.grid{{grid-template-columns:1fr}}.card.wide{{grid-column:auto}}}}
.card{{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:14px;min-width:0}}
.card h2{{margin:0 0 8px;font-size:14px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}}
.tag{{font-size:11px;font-family:var(--mono);color:var(--muted)}}
.chart-box{{width:100%;height:300px;touch-action:pan-y}}
.lwc-box{{width:100%;height:420px;touch-action:pan-y}}
.lwc-legend{{display:flex;gap:12px;flex-wrap:wrap;font-size:11px;font-family:var(--mono);color:var(--text2);margin-bottom:6px}}
.lwc-legend span{{display:inline-flex;align-items:center;gap:4px}}
.lwc-dot{{display:inline-block;width:10px;height:3px;border-radius:2px}}
details.prov{{margin-top:8px;border-top:1px solid var(--line);padding-top:6px;font-size:12px;color:var(--text2)}}
details.prov summary{{cursor:pointer;color:var(--muted);font-size:11px;user-select:none}}
details.prov .prov-body{{margin-top:6px;font-family:var(--mono);font-size:11px;line-height:1.55;color:var(--text2);background:var(--raised);padding:8px 10px;border-radius:6px}}
html[data-privacy="1"] .priv-mask{{color:transparent!important;user-select:none;position:relative;display:inline-block;min-width:3.2em}}
html[data-privacy="1"] .priv-mask::after{{content:"••••";color:var(--muted);position:absolute;inset:0;display:inline-flex;align-items:center;justify-content:center;font-family:var(--mono);letter-spacing:1px;pointer-events:none}}
.empty{{height:200px;display:flex;align-items:center;justify-content:center;color:var(--muted);font-size:13px;background:var(--raised);border-radius:8px}}
footer{{margin-top:20px;font-size:12px;color:var(--muted);border-top:1px solid var(--line);padding-top:10px}}
</style>
<script>/*__ECHARTS_VENDOR__*/</script>
<script>/*__LWC_VENDOR__*/</script>
<script>/*__KLINECHARTS_VENDOR__*/</script>
</head>
<body>
<div class="wrap">
  <div class="head">
    <div>
      <h1>{esc_code} {esc_name}｜7 大離線互動圖表工作檯</h1>
      <div class="sub">100% 本機官方公開資料庫（TWSE／TPEx／MOPS）＋ 選配個人法人預估虛線 ｜ 產出 {esc_gen}</div>
    </div>
    <div style="display:flex;gap:8px;flex-wrap:wrap">
      <button class="btn" id="btnRiverMode">切換 PE／PB 河流</button>
      <button class="btn" id="btnChart6Mode">圖 7：切 CAPEX／FCF</button>
      <button class="btn" id="btnPrivacy" aria-pressed="false">隱私遮蔽</button>
      <span data-ua-os-slot></span>
    </div>
  </div>
  <div class="grid">
    <section class="card wide" id="briefCard" aria-label="個股四問決策總覽"></section>
    <div class="card wide">
      <h2><span>1. 還原日 K 線＋MA20／MA60／MA240＋雙圖層覆盤／法人副圖</span><span class="tag" id="tKline"></span></h2>
      <div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">
        <button class="btn" id="btnKlineEngine" aria-pressed="true">KLineChart v10 雙圖層</button>
        <button class="btn" id="btnKlLevels" aria-pressed="true">層 1：價位上還在的</button>
        <button class="btn" id="btnKlEvents" aria-pressed="true">層 2：已經發生的</button>
      </div>
      <div class="lwc-legend">
        <span><i class="lwc-dot" style="background:var(--chart-ma20,#d97706)"></i>MA20</span>
        <span><i class="lwc-dot" style="background:var(--chart-ma60,#2563eb)"></i>MA60</span>
        <span><i class="lwc-dot" style="background:var(--chart-ma240,#7c3aed)"></i>MA240</span>
        <span>副圖 1：外資日買賣超（張）</span>
        <span>副圖 2：投信日買賣超（張）</span>
      </div>
      <div id="cKline" class="lwc-box"></div>
      <details class="prov"><summary>口徑與來源（Provenance）</summary><div class="prov-body" id="pKline"></div></details>
    </div>
    <div class="card"><h2><span>2. 本益比／本淨比河流圖</span><span class="tag" id="tRiver"></span></h2><div id="cRiver" class="chart-box"></div><details class="prov"><summary>口徑與來源（Provenance）</summary><div class="prov-body" id="pRiver"></div></details></div>
    <div class="card"><h2><span>3. 月營收與 3M／12M 均線＋YoY%</span><span class="tag" id="tRev"></span></h2><div id="cRev" class="chart-box"></div></div>
    <div class="card"><h2><span>4. 單季三率與營業費用率飛輪</span><span class="tag" id="tMar"></span></h2><div id="cMar" class="chart-box"></div></div>
    <div class="card"><h2><span>5. 存貨結構與存銷比轉折</span><span class="tag" id="tInv"></span></h2><div id="cInv" class="chart-box"></div></div>
    <div class="card"><h2><span>6. 合約負債與佔單季營收比重（5% 基準）</span><span class="tag" id="tCl"></span></h2><div id="cCl" class="chart-box"></div></div>
    <div class="card"><h2><span>7. 年度 EPS 預估銜接 ／ CAPEX・折舊・FCF</span><span class="tag" id="tCf"></span></h2><div id="cCf" class="chart-box"></div></div>
  </div>
  <footer>※ 本圖表資料完全取自本機公開官方資料與選配個人紀錄（圖 1 採用 Apache-2.0 TradingView Lightweight Charts v5，圖 2～7 採用 Apache ECharts），僅供客觀量化研究參考，不構成任何個別有價證券之評價建議或交易指示。</footer>
</div>
<script>
const P = /*__CHART_PACK__*/null;
let riverMode = 'pe';
let chart6Mode = 'eps';
let klineEngine = 'klc';
let klShowLevels = true;
let klShowEvents = true;
let charts = [];
let lwcChart = null;
let klcChart = null;
let klcEl = null;
function css(v, fb){{return (window.UAOS && window.UAOS.color(v, fb)) || getComputedStyle(document.documentElement).getPropertyValue(v).trim() || fb || '';}}
function isoToUtcMs(s){{const p=String(s||'').split('-');return p.length===3?Date.UTC(+p[0],+p[1]-1,+p[2]):NaN;}}
function drawKline(){{
  if (klcEl && window.klinecharts) {{ try{{window.klinecharts.dispose(klcEl);}}catch{{}} }}
  klcEl = null; klcChart = null;
  if (lwcChart) {{ try{{lwcChart.remove();}}catch{{}} lwcChart = null; }}
  const el = document.getElementById('cKline');
  const kc = P.kline_chip || {{}};
  const kl = P.kline_layers || {{}};
  const pkEl = document.getElementById('pKline');
  if (pkEl && kc.provenance) {{
    const pv = kc.provenance;
    pkEl.textContent = '公式：' + pv.formula + '｜來源表：' + (pv.source_tables || []).join(', ')
      + '｜口徑：' + (pv.ohlc_source === 'prices_ohlc' ? '開高低收日K' : '收盤價序列')
      + '｜樣本：' + pv.sample_days + ' 交易日（' + pv.date_from + ' ～ ' + pv.date_to + '；法人 ' + pv.insti_days + ' 日）';
  }}
  if (!el) return;
  if (!kc.ready || !kc.bars || !kc.bars.length) {{
    el.innerHTML = '<div class="empty">本機尚無足夠日 K 線資料</div>';
    return;
  }}
  el.innerHTML = '';
  const bg = css('--surface'), raised = css('--raised'), tc = css('--text'), mc = css('--muted'), lc = css('--line'), ac = css('--accent'), acFg = css('--accent-fg', '#ffffff'), gc = css('--good'), bc = css('--bad'), wc = css('--warn'), up = css('--up', '#ef4444'), dn = css('--down', '#10b981');
  const tEl = document.getElementById('tKline');
  if (tEl) {{
    const f20 = kc.foreign_20d != null ? ('外資20D ' + (kc.foreign_20d > 0 ? '+' : '') + Math.round(kc.foreign_20d).toLocaleString() + '張') : '無外資日資料';
    const t20 = kc.trust_20d != null ? ('投信20D ' + (kc.trust_20d > 0 ? '+' : '') + Math.round(kc.trust_20d).toLocaleString() + '張') : '';
    tEl.replaceChildren();
    const sClose = document.createElement('span');
    sClose.className = 'priv-mask';
    sClose.textContent = String(kc.last_close ?? '—');
    const sInsti = document.createElement('span');
    sInsti.className = 'priv-mask';
    sInsti.textContent = f20 + (t20 ? ' · ' + t20 : '');
    tEl.append('截至 ' + String(kc.last_date ?? '—') + ' 收盤 ', sClose, '｜', sInsti);
  }}
  if (klineEngine === 'klc' && window.klinecharts) {{
    const bars = kc.bars.map(b => ({{timestamp: isoToUtcMs(b.time), open: +b.open, high: +b.high, low: +b.low, close: +b.close, volume: +(b.volume || 0)}})).filter(b => isFinite(b.timestamp));
    klcChart = window.klinecharts.init(el);
    klcEl = el;
    if (klcChart) {{
      klcChart.setStyles({{
        grid: {{show:true, horizontal:{{color:lc,style:'dashed'}}, vertical:{{color:lc,style:'dashed'}}}},
        candle: {{type: kc.ohlc_source === 'market_quotes_close_only' ? 'area' : 'candle_solid', bar:{{upColor:up,downColor:dn,noChangeColor:mc,upBorderColor:up,downBorderColor:dn,upWickColor:up,downWickColor:dn}}, tooltip:{{showRule:'follow_cross',text:{{color:tc,size:11}}}}}},
        indicator: {{lines:[{{color:css('--chart-ma20','#d97706'),size:1.4}},{{color:css('--chart-ma60','#2563eb'),size:1.6}},{{color:css('--chart-ma240','#7c3aed'),size:1.8}}], tooltip:{{showRule:'follow_cross',text:{{color:mc,size:10}}}}}},
        xAxis:{{axisLine:{{color:lc}},tickText:{{color:mc,size:10}}}}, yAxis:{{axisLine:{{color:lc}},tickText:{{color:mc,size:10}}}},
        crosshair:{{show:true, horizontal:{{line:{{color:mc,style:'dashed'}},text:{{color:tc,backgroundColor:raised,size:10}}}}, vertical:{{line:{{color:ac,style:'dashed'}},text:{{color:acFg,backgroundColor:ac,size:10}}}}}}
      }});
      klcChart.setSymbol({{ticker: String(P.code || ''), pricePrecision: 2, volumePrecision: 0}});
      klcChart.setPeriod({{type: 'day', span: 1}});
      klcChart.setDataLoader({{getBars: ({{callback}}) => callback(bars, false)}});
      try {{ klcChart.createIndicator({{name:'MA',calcParams:[20,60,240],paneId:'candle_pane'}}, true); }} catch {{}}
      try {{ klcChart.createIndicator({{name:'VOL'}}, false, {{height:84}}); }} catch {{}}
      const tsMap = new Map();
      kc.bars.forEach(b => {{ const t = isoToUtcMs(b.time); if (isFinite(t)) tsMap.set(b.time, t); }});
      const darkInk = '#101114';
      if (klShowLevels && kl.ready && kl.active_levels) {{
        (kl.active_levels.levels || []).forEach(lv => {{
          if (lv.kind === 'ma' || lv.id === 'high_20d' || lv.id === 'low_20d') return;
          const lc2 = lv.kind === 'resistance' ? up : (lv.kind === 'support' ? dn : wc);
          const tc2 = lv.kind === 'atr_ref' ? darkInk : '#ffffff';
          try {{ klcChart.createOverlay({{name:'priceLine',lock:true,points:[{{timestamp:tsMap.get(lv.date)||bars[0].timestamp,value:+lv.price}}],styles:{{line:{{color:lc2,size:1,style:'dashed'}},text:{{color:tc2,backgroundColor:lc2,size:10}}}}}}); }} catch {{}}
        }});
      }}
      if (klShowEvents && kl.ready && kl.historical_events) {{
        const cmap = {{filing:ac, ex_div:gc, conference:wc, insider:bc, vol_spike:mc}};
        const tmap = {{filing:acFg, ex_div:darkInk, conference:darkInk, insider:'#ffffff', vol_spike:darkInk}};
        (kl.historical_events.events || []).slice(-24).forEach(ev => {{
          const t = tsMap.get(ev.date);
          if (!t || ev.price == null) return;
          const ec = cmap[ev.kind] || ac;
          const et = tmap[ev.kind] || '#ffffff';
          try {{ klcChart.createOverlay({{name:'simpleAnnotation',lock:true,extendData:ev.short_tag||ev.kind,points:[{{timestamp:t,value:+(ev.high??ev.price)}}],styles:{{line:{{color:ec,size:1}},symbol:{{color:ec,size:5}},text:{{color:et,backgroundColor:ec,size:10,paddingLeft:4,paddingRight:4,paddingTop:2,paddingBottom:2,borderRadius:3}}}}}}); }} catch {{}}
        }});
      }}
      return;
    }}
  }}
  if (!window.LightweightCharts) {{
    el.innerHTML = '<div class="empty">未載入離線 K 線腳本</div>';
    return;
  }}
  lwcChart = LightweightCharts.createChart(el, {{
    width: el.clientWidth || 800,
    height: 420,
    layout: {{ background: {{ type: LightweightCharts.ColorType.Solid, color: bg }}, textColor: mc, fontFamily: css('--mono') }},
    grid: {{ vertLines: {{ color: lc }}, horzLines: {{ color: lc }} }},
    crosshair: {{ mode: LightweightCharts.CrosshairMode.Normal }},
    rightPriceScale: {{ borderColor: lc }},
    timeScale: {{ borderColor: lc, timeVisible: false }},
    handleScroll: {{ mouseWheel: false, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false }},
    handleScale: {{ mouseWheel: false, pinch: true, axisPressedMouseMove: true }},
  }});
  const candle = lwcChart.addSeries(LightweightCharts.CandlestickSeries, {{
    upColor: up, downColor: dn, borderUpColor: up, borderDownColor: dn, wickUpColor: up, wickDownColor: dn,
  }}, 0);
  candle.setData(kc.bars);
  if (kc.ma20 && kc.ma20.length) lwcChart.addSeries(LightweightCharts.LineSeries, {{ color: css('--chart-ma20', '#d97706'), lineWidth: 1.4, priceLineVisible: false, lastValueVisible: false }}, 0).setData(kc.ma20);
  if (kc.ma60 && kc.ma60.length) lwcChart.addSeries(LightweightCharts.LineSeries, {{ color: css('--chart-ma60', '#2563eb'), lineWidth: 1.6, priceLineVisible: false, lastValueVisible: false }}, 0).setData(kc.ma60);
  if (kc.ma240 && kc.ma240.length) lwcChart.addSeries(LightweightCharts.LineSeries, {{ color: css('--chart-ma240', '#7c3aed'), lineWidth: 1.8, priceLineVisible: false, lastValueVisible: false }}, 0).setData(kc.ma240);
  let paneIdx = 1;
  if (kc.foreign && kc.foreign.length) {{
    const fSer = lwcChart.addSeries(LightweightCharts.HistogramSeries, {{ priceLineVisible: false, title: '外資(張)' }}, paneIdx);
    fSer.setData(kc.foreign.map(x => ({{ time: x.time, value: x.value, color: x.value >= 0 ? up : dn }})));
    paneIdx += 1;
  }}
  if (kc.trust && kc.trust.length) {{
    const tSer = lwcChart.addSeries(LightweightCharts.HistogramSeries, {{ priceLineVisible: false, title: '投信(張)' }}, paneIdx);
    tSer.setData(kc.trust.map(x => ({{ time: x.time, value: x.value, color: x.value >= 0 ? up : dn }})));
    paneIdx += 1;
  }}
  try {{
    const panes = lwcChart.panes ? lwcChart.panes() : [];
    for (let i = 1; i < panes.length; i++) panes[i].setHeight(84);
  }} catch {{}}
  lwcChart.timeScale().fitContent();
}}
function drawAll(){{
  drawKline();
  charts.forEach(c => {{try{{c.dispose();}}catch{{}}}});
  charts = [];
  if (!window.echarts) return;
  const tc = css('--text'), mc = css('--muted'), lc = css('--line'), ac = css('--accent'), gc = css('--good'), bc = css('--bad'), wc = css('--warn');
  const baseGrid = {{left:48,right:48,top:34,bottom:46}};
  const mount = (id, opt) => {{
    const el = document.getElementById(id);
    if (!el) return;
    el.innerHTML = '';
    const inst = echarts.init(el, null, {{devicePixelRatio: Math.min(window.devicePixelRatio || 1, 2)}});
    inst.setOption(opt);
    charts.push(inst);
  }};
  const empty = (id, msg) => {{ const el = document.getElementById(id); if (el) el.innerHTML = '<div class="empty">'+msg+'</div>'; }};

  // 2. River（等權月頻分位帶；真實收盤與早期推估參考價嚴格分線；僅留滑桿避免手機手勢攔捲）
  const rv = P.river || {{}};
  const prEl = document.getElementById('pRiver');
  if (prEl && rv.provenance) {{
    const pv = rv.provenance;
    prEl.textContent = '公式：' + pv.formula + '｜來源表：' + (pv.source_tables || []).join(', ')
      + '｜月頻樣本：' + pv.sample_months + ' 月（有效 PE ' + pv.pe_valid_months + ' 月／PB ' + pv.pb_valid_months + ' 月；' + pv.date_from + ' ～ ' + pv.date_to + '）';
  }}
  const mults = riverMode === 'pe' ? (rv.pe_mults || []) : (rv.pb_mults || []);
  const bands = riverMode === 'pe' ? (rv.pe_bands || []) : (rv.pb_bands || []);
  if (rv.ready && mults.length) {{
    const curV = riverMode === 'pe' ? rv.pe_current : rv.pb_current;
    const pct = riverMode === 'pe' ? rv.pe_percentile : rv.pb_percentile;
    const spanTxt = rv.span_label || '歷史月頻';
    document.getElementById('tRiver').textContent = (curV == null)
      ? ((riverMode==='pe'?'目前無本益比（虧損或無資料）':'目前無本淨比') + '｜' + spanTxt)
      : ((riverMode==='pe'?'PE ':'PB ') + curV + 'x（' + spanTxt + ' ' + (pct ?? '—') + '% 分位）');
    const colors = ['#2a9d8f','#52b788','#e9c46a','#f4a261','#e76f51'];
    const series = mults.map((m, i) => ({{
      name: m + 'x', type: 'line', data: bands[i] || [], showSymbol: false,
      lineStyle: {{width: 1, color: colors[i % colors.length]}},
      areaStyle: {{opacity: 0.08, color: colors[i % colors.length]}},
    }}));
    series.push({{name:'收盤價', type:'line', data:rv.price, showSymbol:false, lineStyle:{{width:2.2, color:tc}}, z:10}});
    if (Array.isArray(rv.est_price) && rv.est_price.some(x => x != null)) {{
      series.push({{name:'推估參考價(缺日收盤)', type:'line', data:rv.est_price, showSymbol:false, lineStyle:{{width:1.4, type:'dashed', color:mc}}, z:9}});
    }}
    mount('cRiver', {{
      tooltip:{{trigger:'axis'}}, legend:{{top:0,textStyle:{{color:mc,fontSize:11}}}}, grid:baseGrid,
      dataZoom:[{{type:'slider',height:16,bottom:4}}],
      xAxis:{{type:'category',data:rv.dates,axisLabel:{{color:mc,fontSize:10}}}},
      yAxis:{{type:'value',scale:true,axisLabel:{{color:mc,fontSize:10}},splitLine:{{lineStyle:{{color:lc}}}}}},
      series
    }});
  }} else empty('cRiver', '本機尚無足夠本益比／本淨比歷史資料');

  // 3. Revenue
  const rev = P.revenue || {{}};
  if (rev.ready) {{
    document.getElementById('tRev').textContent = '最新 ' + rev.months[rev.months.length-1] + '｜YoY ' + (rev.yoy[rev.yoy.length-1] ?? '—') + '%';
    mount('cRev', {{
      tooltip:{{trigger:'axis'}}, legend:{{top:0,textStyle:{{color:mc,fontSize:11}}}}, grid:baseGrid,
      xAxis:{{type:'category',data:rev.months,axisLabel:{{color:mc,fontSize:10}}}},
      yAxis:[
        {{type:'value',name:'億元',nameTextStyle:{{color:mc,fontSize:10}},axisLabel:{{color:mc,fontSize:10}},splitLine:{{lineStyle:{{color:lc}}}}}},
        {{type:'value',name:'YoY%',nameTextStyle:{{color:mc,fontSize:10}},axisLabel:{{color:mc,fontSize:10}},splitLine:{{show:false}}}}
      ],
      series:[
        {{name:'單月營收',type:'bar',data:rev.rev_b,itemStyle:{{color:ac,opacity:0.45}}}},
        {{name:'3M均',type:'line',data:rev.ma3_b,showSymbol:false,lineStyle:{{width:2,color:bc}}}},
        {{name:'12M均',type:'line',data:rev.ma12_b,showSymbol:false,lineStyle:{{width:2,color:gc}}}},
        {{name:'YoY%',type:'line',yAxisIndex:1,data:rev.yoy,showSymbol:false,lineStyle:{{width:1.4,type:'dashed',color:wc}}}}
      ]
    }});
  }} else empty('cRev', '本機尚無月營收資料');

  // 4. Margins
  const ma = P.margins || {{}};
  if (ma.ready) {{
    document.getElementById('tMar').textContent = '涵蓋 ' + ma.quarters.length + ' 季（至 ' + ma.quarters[ma.quarters.length-1] + '）';
    mount('cMar', {{
      tooltip:{{trigger:'axis'}}, legend:{{top:0,textStyle:{{color:mc,fontSize:11}}}}, grid:baseGrid,
      xAxis:{{type:'category',data:ma.quarters,axisLabel:{{color:mc,fontSize:10}}}},
      yAxis:{{type:'value',name:'%',axisLabel:{{color:mc,fontSize:10}},splitLine:{{lineStyle:{{color:lc}}}}}},
      series:[
        {{name:'毛利率%',type:'line',data:ma.gm_pct,lineStyle:{{width:2,color:ac}}}},
        {{name:'營益率%',type:'line',data:ma.om_pct,lineStyle:{{width:2,color:gc}}}},
        {{name:'淨利率%',type:'line',data:ma.nm_pct,lineStyle:{{width:1.6,color:wc}}}},
        {{name:'費用率%',type:'line',data:ma.opex_pct,lineStyle:{{width:1.6,type:'dashed',color:bc}}}}
      ]
    }});
  }} else empty('cMar', '本機尚無季財報三率資料');

  // 5. Inventory
  const inv = P.inventory || {{}};
  if (inv.ready) {{
    document.getElementById('tInv').textContent = inv.has_split ? '含附註三細項' : '總存貨＋存銷比';
    const invSeries = inv.has_split ? [
      {{name:'原料',type:'bar',stack:'inv',data:inv.inv_raw_b}},
      {{name:'在製品',type:'bar',stack:'inv',data:inv.inv_wip_b}},
      {{name:'製成品',type:'bar',stack:'inv',data:inv.inv_fg_b}},
      {{name:'存銷比',type:'line',yAxisIndex:1,data:inv.inv_to_sales,lineStyle:{{width:2.2,color:bc}}}}
    ] : [
      {{name:'總存貨(億)',type:'bar',data:inv.inv_b,itemStyle:{{color:ac,opacity:0.55}}}},
      {{name:'存銷比',type:'line',yAxisIndex:1,data:inv.inv_to_sales,lineStyle:{{width:2.2,color:bc}}}}
    ];
    mount('cInv', {{
      tooltip:{{trigger:'axis'}}, legend:{{top:0,textStyle:{{color:mc,fontSize:11}}}}, grid:baseGrid,
      xAxis:{{type:'category',data:inv.quarters,axisLabel:{{color:mc,fontSize:10}}}},
      yAxis:[
        {{type:'value',name:'億元',axisLabel:{{color:mc,fontSize:10}},splitLine:{{lineStyle:{{color:lc}}}}}},
        {{type:'value',name:'存銷比',axisLabel:{{color:mc,fontSize:10}},splitLine:{{show:false}}}}
      ],
      series: invSeries
    }});
  }} else empty('cInv', '尚未抓取 Stage B 精細財報（可執行 card --fetch 補齊）');

  // 6. Contract Liabilities
  const cl = P.contract_liab || {{}};
  if (cl.ready) {{
    document.getElementById('tCl').textContent = '顯著門檻 >= 5%';
    mount('cCl', {{
      tooltip:{{trigger:'axis'}}, legend:{{top:0,textStyle:{{color:mc,fontSize:11}}}}, grid:baseGrid,
      xAxis:{{type:'category',data:cl.quarters,axisLabel:{{color:mc,fontSize:10}}}},
      yAxis:[
        {{type:'value',name:'億元',axisLabel:{{color:mc,fontSize:10}},splitLine:{{lineStyle:{{color:lc}}}}}},
        {{type:'value',name:'佔營收%',axisLabel:{{color:mc,fontSize:10}},splitLine:{{show:false}}}}
      ],
      series:[
        {{name:'合約負債(億)',type:'bar',data:cl.cl_b,itemStyle:{{color:gc,opacity:0.55}}}},
        {{name:'佔單季營收%',type:'line',yAxisIndex:1,data:cl.cl_to_rev_pct,lineStyle:{{width:2,color:wc}},
          markLine:{{silent:true,symbol:'none',data:[{{yAxis:5,lineStyle:{{type:'dashed',color:bc}},label:{{formatter:'5% 顯著線'}}}}]}}}}
      ]
    }});
  }} else empty('cCl', '尚未抓取合約負債精細財報（可執行 card --fetch 補齊）');

  // 7. EPS 軌跡 ／ CAPEX・折舊・FCF 可一鍵切換
  const eb = P.eps_bridge || {{}};
  const cf = P.cashflow || {{}};
  const actYrs = Object.keys(eb.actual_years || {{}});
  const fcObj = (eb.ua_forecast && eb.ua_forecast.eps) || {{}};
  const fcYrs = Object.keys(fcObj);
  const btn6 = document.getElementById('btnChart6Mode');
  if (btn6) btn6.textContent = chart6Mode === 'eps' ? '圖 7：切 CAPEX／FCF' : '圖 7：切年度 EPS';
  if (chart6Mode === 'cf' && cf.ready) {{
    document.getElementById('tCf').textContent = 'CAPEX vs 折舊攤提與 FCF(TTM)';
    mount('cCf', {{
      tooltip:{{trigger:'axis'}}, legend:{{top:0,textStyle:{{color:mc,fontSize:11}}}}, grid:baseGrid,
      xAxis:{{type:'category',data:cf.quarters,axisLabel:{{color:mc,fontSize:10}}}},
      yAxis:{{type:'value',name:'億元',axisLabel:{{color:mc,fontSize:10}},splitLine:{{lineStyle:{{color:lc}}}}}},
      series:[
        {{name:'CAPEX',type:'bar',data:cf.capex_b,itemStyle:{{color:wc}}}},
        {{name:'折舊攤提',type:'bar',data:cf.dep_amort_b,itemStyle:{{color:ac}}}},
        {{name:'FCF(TTM)',type:'line',data:cf.fcf_b,lineStyle:{{width:2,color:gc}}}}
      ]
    }});
  }} else if (chart6Mode === 'cf' && !cf.ready) {{
    document.getElementById('tCf').textContent = 'CAPEX／FCF 待補抓';
    empty('cCf', '尚未抓取 Stage B 現金流量表（可執行 card --fetch 補齊）');
  }} else if (actYrs.length || fcYrs.length) {{
    const allYrs = [...actYrs, ...fcYrs.filter(y => !actYrs.includes(y))].sort();
    const actData = allYrs.map(y => eb.actual_years[y] ?? null);
    const fcData = allYrs.map((y, idx) => {{
      if (fcObj[y] !== undefined) return fcObj[y];
      if (idx === actYrs.length - 1 && fcYrs.length) return eb.actual_years[y] ?? null;
      return null;
    }});
    document.getElementById('tCf').textContent = fcYrs.length ? '含個人法人預估虛線' : '純公開年度 EPS 軌跡';
    const series = [{{name:'實際年度 EPS',type:'bar',data:actData,itemStyle:{{color:ac}}}}];
    if (fcYrs.length) series.push({{name:'法人預估 EPS(估)',type:'line',data:fcData,lineStyle:{{width:2.4,type:'dashed',color:bc}}}});
    mount('cCf', {{
      tooltip:{{trigger:'axis'}}, legend:{{top:0,textStyle:{{color:mc,fontSize:11}}}}, grid:baseGrid,
      xAxis:{{type:'category',data:allYrs,axisLabel:{{color:mc,fontSize:10}}}},
      yAxis:{{type:'value',name:'元',axisLabel:{{color:mc,fontSize:10}},splitLine:{{lineStyle:{{color:lc}}}}}},
      series
    }});
  }} else if (cf.ready) {{
    document.getElementById('tCf').textContent = 'CAPEX vs 折舊攤提與 FCF(TTM)';
    mount('cCf', {{
      tooltip:{{trigger:'axis'}}, legend:{{top:0,textStyle:{{color:mc,fontSize:11}}}}, grid:baseGrid,
      xAxis:{{type:'category',data:cf.quarters,axisLabel:{{color:mc,fontSize:10}}}},
      yAxis:{{type:'value',name:'億元',axisLabel:{{color:mc,fontSize:10}},splitLine:{{lineStyle:{{color:lc}}}}}},
      series:[
        {{name:'CAPEX',type:'bar',data:cf.capex_b,itemStyle:{{color:wc}}}},
        {{name:'折舊攤提',type:'bar',data:cf.dep_amort_b,itemStyle:{{color:ac}}}},
        {{name:'FCF(TTM)',type:'line',data:cf.fcf_b,lineStyle:{{width:2,color:gc}}}}
      ]
    }});
  }} else empty('cCf', '尚無年度 EPS 或現金流資料');
}}
function setPrivacy(on){{
  if (on) document.documentElement.setAttribute('data-privacy', '1');
  else document.documentElement.removeAttribute('data-privacy');
  const b = document.getElementById('btnPrivacy');
  if (b) b.setAttribute('aria-pressed', on ? 'true' : 'false');
  try{{ localStorage.setItem('ua_privacy_mode', on ? '1' : '0'); }}catch{{}}
}}
try{{ if (localStorage.getItem('ua_privacy_mode') === '1') setPrivacy(true); }}catch{{}}
document.getElementById('btnPrivacy').onclick = () => setPrivacy(document.documentElement.getAttribute('data-privacy') !== '1');
document.getElementById('btnRiverMode').onclick = () => {{ riverMode = riverMode === 'pe' ? 'pb' : 'pe'; drawAll(); }};
document.getElementById('btnChart6Mode').onclick = () => {{ chart6Mode = chart6Mode === 'eps' ? 'cf' : 'eps'; drawAll(); }};
const btnEng = document.getElementById('btnKlineEngine');
const btnLv = document.getElementById('btnKlLevels');
const btnEv = document.getElementById('btnKlEvents');
if (btnEng) btnEng.onclick = () => {{
  klineEngine = klineEngine === 'klc' ? 'lwc' : 'klc';
  btnEng.textContent = klineEngine === 'klc' ? 'KLineChart v10 雙圖層' : 'Lightweight Charts 籌碼副圖';
  btnEng.setAttribute('aria-pressed', klineEngine === 'klc' ? 'true' : 'false');
  drawKline();
}};
if (btnLv) btnLv.onclick = () => {{ klShowLevels = !klShowLevels; btnLv.setAttribute('aria-pressed', klShowLevels ? 'true' : 'false'); drawKline(); }};
if (btnEv) btnEv.onclick = () => {{ klShowEvents = !klShowEvents; btnEv.setAttribute('aria-pressed', klShowEvents ? 'true' : 'false'); drawKline(); }};
// 切換底色／輔色／漲跌慣例時，canvas 圖表從 CSS 變數重新取色重畫（DOM 元件走 CSS 變數不必重畫）
window.addEventListener('ua-os-change', () => drawAll());
(function () {{
  const el = document.getElementById('briefCard');
  if (!el) return;
  if (window.UAOS && window.UAOS.renderBrief) el.innerHTML = window.UAOS.renderBrief(P.brief);
  else el.hidden = true;
}})();
window.addEventListener('resize', () => {{
  charts.forEach(c => c.resize());
  const el = document.getElementById('cKline');
  if (lwcChart && el) lwcChart.applyOptions({{ width: el.clientWidth }});
  if (klcChart) klcChart.resize();
}});
drawAll();
</script>
</body>
</html>
"""
    # 先嵌 OS 個人化層，再塞 vendor 與資料（避免 payload 內的標籤字串干擾插入位置）
    html = (
        inject_os_ui(html)
        .replace("/*__ECHARTS_VENDOR__*/", echarts_js)
        .replace("/*__LWC_VENDOR__*/", lwc_js)
        .replace("/*__KLINECHARTS_VENDOR__*/", klc_js)
        .replace("/*__CHART_PACK__*/null", pack_json)
    )
    _atomic_write_text_v32(out_path, html)
    return out_path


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

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="優分析同款 7 大離線互動圖表引擎（100% 公開資料＋選配法人共識虛線）")
    ap.add_argument("code", help="台股股票代號（如 3017、2330、6187）")
    ap.add_argument("--html", action="store_true", help="產出單檔離線互動網頁 private/dashboard/chart_<代號>.html")
    ap.add_argument("--no-ua", action="store_true", help="純公開模式（不疊加個人優分析法人預估虛線）")
    ap.add_argument("--out", default=str(OUT_DIR), help="HTML 輸出目錄（預設 private/dashboard）")
    a = ap.parse_args(argv)

    st = Store()
    if a.html:
        p = render_standalone_chart_html(st, a.code, out_dir=Path(a.out), include_ua=not a.no_ua)
        print(f"已產出離線互動 7 圖工作頁：{p}（{p.stat().st_size / 1024:.1f} KB）")
        return 0

    pack = build_stock_chart_pack(st, a.code, include_ua=not a.no_ua)
    print(
        f"{pack['code']} {pack['name']} 圖表就緒度："
        f"日K籌碼={len(pack['kline_chip']['bars'])}日(法人{len(pack['kline_chip']['foreign'])}日)｜"
        f"河流圖={len(pack['river']['dates'])}點(PE分位 {pack['river'].get('pe_percentile')}%)｜"
        f"月營收={len(pack['revenue']['months'])}月｜三率={len(pack['margins']['quarters'])}季｜"
        f"存貨={len(pack['inventory']['quarters'])}季｜合約負債={len(pack['contract_liab']['quarters'])}季｜"
        f"年度EPS={len(pack['eps_bridge']['actual_years'])}年"
        + (f"（含法人預估 {list(pack['eps_bridge']['ua_forecast']['eps'].keys())}）" if pack["eps_bridge"].get("ua_forecast") else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
