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

import argparse
import datetime as dt
import html as html_lib
import json
import re
import sys
from pathlib import Path
from typing import Any

from .card import latest_ua
from .portfolio import PRIVATE
from .source_tier import TIER_UA_DATA, tag_record
from .store import DEFAULT_DB, Store
from .ua_tables import MARKET_TABLES_DIR, compute_eps_growth_cagr, load_market_tables

HERE = Path(__file__).resolve().parent
VENDOR_ECHARTS = HERE / "vendor" / "echarts-charts.min.js"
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
) -> dict[str, Any]:
    """建置本益比／本淨比河流圖序列：
    - 分位數與倍數帶嚴格按「每月最後一筆（月底月頻）」等權重取樣計算，消除近期日頻樣本權重偏誤；
    - 真實交易所收盤價與推估價（缺日收盤之早期月份）嚴格分線標示，不混充收盤價；
    - 最新本益比／本淨比只看最新一筆，為空（虧損）時回傳 None 絕不拿舊值充當現值。
    """
    per_rows = store.db.execute(
        "SELECT date, pe, pb, yield FROM per WHERE code=? ORDER BY date ASC",
        (code,),
    ).fetchall()
    if not per_rows:
        return {"ready": False, "dates": []}

    # 合併收盤價對照（優先 prices，其次 market_quotes）
    px_map: dict[str, float] = {}
    for tbl in ("market_quotes", "prices"):
        for r in store.db.execute(f"SELECT date, close FROM {tbl} WHERE code=? AND close>0", (code,)):
            px_map[r["date"]] = float(r["close"])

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


def build_stock_chart_pack(
    store: Store,
    code: str,
    *,
    include_ua: bool = True,
    ua_dir: Path | None = None,
    tables_dir: Path | None = None,
    river_points: int = 140,
) -> dict[str, Any]:
    """為單一代號組裝 6 張優分析同款互動圖表完整資料包。"""
    code = _validate_stock_code(code)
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
    return {
        "code": code,
        "name": name,
        "market": market,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "river": _build_river(store, code, max_points=river_points),
        "revenue": _build_revenue_chart(store, code),
        "margins": _build_margins_chart(store, code),
        "inventory": inv_c,
        "contract_liab": cl_c,
        "cashflow": cf_c,
        "eps_bridge": _build_eps_bridge(
            store, code, include_ua=include_ua, ua_dir=ua_dir, tables_dir=tables_dir
        ),
    }


def build_workbench_chart_packs(
    store: Store,
    codes: list[str],
    *,
    max_codes: int = 90,
    include_ua: bool = True,
    ua_dir: Path | None = None,
    tables_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """為 research.html 打包精選核心股圖表集（控制在合理單檔體積內，確保手機 WebKit 秒開）。"""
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
            ua_dir=ua_dir,
            tables_dir=tables_dir,
            river_points=100,
        )
        if pack["river"]["ready"] or pack["revenue"]["ready"] or pack["margins"]["ready"]:
            out[c] = pack
    return out


def load_echarts_vendor_js() -> str:
    """讀取本機預編譯精簡版 Apache ECharts JS（供離線單檔 HTML 內嵌）。"""
    if VENDOR_ECHARTS.exists():
        return VENDOR_ECHARTS.read_text(encoding="utf-8")
    return ""


def render_standalone_chart_html(
    store: Store,
    code: str,
    *,
    out_dir: Path = OUT_DIR,
    include_ua: bool = True,
) -> Path:
    """針對全市場任意個股產出單檔離線互動 6 圖網頁（private/dashboard/chart_<代號>.html）。"""
    pack = build_stock_chart_pack(store, code, include_ua=include_ua, river_points=180)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = (out_dir / f"chart_{pack['code']}.html").resolve()
    if out_path.parent != out_dir.resolve():
        raise ValueError(f"輸出路徑超出目標目錄：{out_path}")
    echarts_js = load_echarts_vendor_js().replace("</script>", "<\\/script>")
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
<title>{esc_code} {esc_name}｜UAnalyze 離線互動圖表工作檯</title>
<style>
:root{{--bg:#f6f6f4;--surface:#ffffff;--raised:#fafaf8;--line:rgba(28,30,33,.10);--text:#1c1e21;--text2:#4c5158;--muted:#767b82;--accent:#22477a;--good:#236c48;--bad:#b2372a;--warn:#966010;--mono:ui-monospace,Consolas,monospace;--sans:"Noto Sans TC","Microsoft JhengHei UI",system-ui,sans-serif}}
@media (prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--bg:#121417;--surface:#191c21;--raised:#20242b;--line:rgba(230,234,240,.10);--text:#e6eaf0;--text2:#a8b0bc;--muted:#7a828e;--accent:#7fa7dc;--good:#56b886;--bad:#e06b5d;--warn:#d8a44c}}}}
:root[data-theme="dark"]{{--bg:#121417;--surface:#191c21;--raised:#20242b;--line:rgba(230,234,240,.10);--text:#e6eaf0;--text2:#a8b0bc;--muted:#7a828e;--accent:#7fa7dc;--good:#56b886;--bad:#e06b5d;--warn:#d8a44c}}
*{{box-sizing:border-box}}
html,body{{margin:0;padding:0;min-height:100dvh;background:var(--bg);color:var(--text);font:14px/1.5 var(--sans);overflow-x:hidden;overscroll-behavior:contain;touch-action:pan-y;-webkit-overflow-scrolling:touch}}
.wrap{{max-width:1440px;margin:0 auto;padding:16px 20px 44px}}
.head{{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;padding-bottom:12px;border-bottom:1px solid var(--line);margin-bottom:16px}}
.head h1{{margin:0;font-size:18px}}
.sub{{font-size:12px;color:var(--muted);font-family:var(--mono)}}
.btn{{padding:6px 12px;min-height:38px;border-radius:8px;border:1px solid var(--line);background:var(--surface);color:var(--text);cursor:pointer;font:500 13px var(--sans)}}
.grid{{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}}
@media (max-width:900px){{.grid{{grid-template-columns:1fr}}}}
.card{{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:14px;min-width:0}}
.card h2{{margin:0 0 8px;font-size:14px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}}
.tag{{font-size:11px;font-family:var(--mono);color:var(--muted)}}
.chart-box{{width:100%;height:300px;touch-action:pan-y}}
.empty{{height:200px;display:flex;align-items:center;justify-content:center;color:var(--muted);font-size:13px;background:var(--raised);border-radius:8px}}
footer{{margin-top:20px;font-size:12px;color:var(--muted);border-top:1px solid var(--line);padding-top:10px}}
</style>
<script>{echarts_js}</script>
</head>
<body>
<div class="wrap">
  <div class="head">
    <div>
      <h1>{esc_code} {esc_name}｜優分析同款 6 大離線互動圖表</h1>
      <div class="sub">100% 本機官方公開資料庫（TWSE／TPEx／MOPS）＋ 選配個人法人預估虛線 ｜ 產出 {esc_gen}</div>
    </div>
    <div style="display:flex;gap:8px;flex-wrap:wrap">
      <button class="btn" id="btnRiverMode">切換 PE／PB 河流</button>
      <button class="btn" id="btnChart6Mode">圖 6：切 CAPEX／FCF</button>
      <button class="btn" id="btnTheme">切換明暗</button>
    </div>
  </div>
  <div class="grid">
    <div class="card"><h2><span>1. 本益比／本淨比河流圖</span><span class="tag" id="tRiver"></span></h2><div id="cRiver" class="chart-box"></div></div>
    <div class="card"><h2><span>2. 月營收與 3M／12M 均線＋YoY%</span><span class="tag" id="tRev"></span></h2><div id="cRev" class="chart-box"></div></div>
    <div class="card"><h2><span>3. 單季三率與營業費用率飛輪</span><span class="tag" id="tMar"></span></h2><div id="cMar" class="chart-box"></div></div>
    <div class="card"><h2><span>4. 存貨結構與存銷比轉折</span><span class="tag" id="tInv"></span></h2><div id="cInv" class="chart-box"></div></div>
    <div class="card"><h2><span>5. 合約負債與佔單季營收比重（5% 基準）</span><span class="tag" id="tCl"></span></h2><div id="cCl" class="chart-box"></div></div>
    <div class="card"><h2><span>6. 年度 EPS 預估銜接 ／ CAPEX・折舊・FCF</span><span class="tag" id="tCf"></span></h2><div id="cCf" class="chart-box"></div></div>
  </div>
  <footer>※ 本圖表資料完全取自本機公開官方資料與選配個人紀錄，僅供客觀量化研究參考，不構成任何個別有價證券之評價建議或交易指示。</footer>
</div>
<script>
const P = {pack_json};
let riverMode = 'pe';
let chart6Mode = 'eps';
let charts = [];
function css(v){{return getComputedStyle(document.documentElement).getPropertyValue(v).trim();}}
function drawAll(){{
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

  // 1. River（等權月頻分位帶；真實收盤與早期推估參考價嚴格分線；僅留滑桿避免手機手勢攔捲）
  const rv = P.river || {{}};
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

  // 2. Revenue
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

  // 3. Margins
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

  // 4. Inventory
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

  // 5. Contract Liabilities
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

  // 6. EPS 軌跡 ／ CAPEX・折舊・FCF 可一鍵切換
  const eb = P.eps_bridge || {{}};
  const cf = P.cashflow || {{}};
  const actYrs = Object.keys(eb.actual_years || {{}});
  const fcObj = (eb.ua_forecast && eb.ua_forecast.eps) || {{}};
  const fcYrs = Object.keys(fcObj);
  const btn6 = document.getElementById('btnChart6Mode');
  if (btn6) btn6.textContent = chart6Mode === 'eps' ? '圖 6：切 CAPEX／FCF' : '圖 6：切年度 EPS';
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
document.getElementById('btnRiverMode').onclick = () => {{ riverMode = riverMode === 'pe' ? 'pb' : 'pe'; drawAll(); }};
document.getElementById('btnChart6Mode').onclick = () => {{ chart6Mode = chart6Mode === 'eps' ? 'cf' : 'eps'; drawAll(); }};
document.getElementById('btnTheme').onclick = () => {{
  const cur = document.documentElement.getAttribute('data-theme');
  document.documentElement.setAttribute('data-theme', cur === 'dark' ? 'light' : 'dark');
  drawAll();
}};
window.addEventListener('resize', () => charts.forEach(c => c.resize()));
drawAll();
</script>
</body>
</html>
"""
    out_path.write_text(html, encoding="utf-8")
    return out_path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="優分析同款 6 大離線互動圖表引擎（100% 公開資料＋選配法人共識虛線）")
    ap.add_argument("code", help="台股股票代號（如 3017、2330、6187）")
    ap.add_argument("--html", action="store_true", help="產出單檔離線互動網頁 private/dashboard/chart_<代號>.html")
    ap.add_argument("--no-ua", action="store_true", help="純公開模式（不疊加個人優分析法人預估虛線）")
    ap.add_argument("--out", default=str(OUT_DIR), help="HTML 輸出目錄（預設 private/dashboard）")
    a = ap.parse_args(argv)

    st = Store()
    if a.html:
        p = render_standalone_chart_html(st, a.code, out_dir=Path(a.out), include_ua=not a.no_ua)
        print(f"已產出離線互動 6 圖工作頁：{p}（{p.stat().st_size / 1024:.1f} KB）")
        return 0

    pack = build_stock_chart_pack(st, a.code, include_ua=not a.no_ua)
    print(
        f"{pack['code']} {pack['name']} 圖表就緒度："
        f"河流圖={len(pack['river']['dates'])}點(PE分位 {pack['river'].get('pe_percentile')}%)｜"
        f"月營收={len(pack['revenue']['months'])}月｜三率={len(pack['margins']['quarters'])}季｜"
        f"存貨={len(pack['inventory']['quarters'])}季｜合約負債={len(pack['contract_liab']['quarters'])}季｜"
        f"年度EPS={len(pack['eps_bridge']['actual_years'])}年"
        + (f"（含法人預估 {list(pack['eps_bridge']['ua_forecast']['eps'].keys())}）" if pack["eps_bridge"].get("ua_forecast") else "")
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
