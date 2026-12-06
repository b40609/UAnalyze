"""UAnalyze 6.0 單一確定性複合檔案編譯器（Coarse-Grained Dossier Megatool）。

核心定位（對應 Anthropic Coarse-Grained Workflow Tools 與 Amplitude Outcome-Based Tool Consolidation）：
- 終結 Agent 在面對「單股深度研報」或「外部持股截圖／客製組合診斷」時，繞過深層引擎跑去 `scratch/` 臨場手寫淺層腳本、
  猜錯無型別字典鍵名與漏調 80% 獨門模組的結構性退化。
- 單一確定性入口同時支援：
  1. `compile_stock_dossier(code, ...)`：串接 `card(pro)` + `ua_tables` 預期差 Gap + `deep_events` Stage B 三表勾稽與治理 +
     `peers` 細分供應鏈市占 PK 與 `us_supply_chain` 美股 SEC 錨點 + `sim_engine` 13 年事件勝率 + `research_lab` 紅藍軍 The Crux
     + 選配產出優分析同款 7 大離線互動圖表 `chart_<代號>.html`，最後強制通過 `quality_gate` 雙重守門。
  2. `compile_portfolio_dossier(...)`：直接吃任意含股數／均價／損益之庫存 CSV（或記憶體驗證列），一次產出：
     - 本機專屬 3 模式切換互動儀表板 `index.html`（含 PCA 共振網路圖＋滑桿調倉沙盒）
     - 戰情總控台 `hub.html`（符合 WebKit 行動端無橫向溢位與 44px 觸控底線）
     - 核心重倉股 7 圖 Studio `chart_<代號>.html`
     - 通用確定性「三目標函數 × 條件式現金釋放有效前緣對照表」與投委會級 Markdown 深度報告，強制通過 `quality_gate` 雙重守門。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.dossier stock 6187 [--hydrate] [--no-ua] [--no-html]
  python -X utf8 -m holdings.dossier portfolio [--csv ../private/portfolios_local/aunt_holdings_2026-12-01.csv] [--cash-target 20] [--top-n 10]
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import html as html_lib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

from . import build as build_mod
from .card import build_card, ensure_stock_daily_k, market_metrics
from .charts import render_standalone_chart_html
from .data_integrity import adjusted_daily_returns, load_ev_factors
from .deep_events import analyze_stock_deep_structure, query_governance_and_events, sync_stock_deep_fin
from .os_ui import inject_os_ui
from .peers import compare_peers, resolve_supply_chain
from .portfolio import Holding, Lot, PRIVATE, _cb_underlying, _f, latest_holdings_csv, local_portfolios
from .quality_gate import (
    FINANCIAL_OR_LEASING_CODES,
    _is_financial_model,
    assert_dossier_quality,
    validate_portfolio_dossier,
    validate_stock_dossier,
)
from .research_lab import stock_debate
from .sim_engine import run_stock_event_study
from .store import DEFAULT_DB, Store
from .us_supply_chain import compute_us_customer_snapshot, get_us_anchor_for_chain

OUT_ROOT = PRIVATE / "dashboard"
REPORTS_ROOT = PRIVATE / "reports"


def fmt_num(v: Any, digits: int = 1, suffix: str = "", signed: bool = False) -> str:
    if v is None:
        return "—"
    try:
        fv = float(v)
        if not math.isfinite(fv):
            return "—"
        s = f"{fv:+,.{digits}f}" if signed else f"{fv:,.{digits}f}"
        return f"{s}{suffix}"
    except (TypeError, ValueError):
        return str(v)


def _sanitize_doc_text(txt: str) -> str:
    """清除外部字串可能帶入之錢號（防誤觸 LaTeX 規則）。"""
    return str(txt or "").replace("$", "USD ")


def _sanitize_slug(raw: str | None, default: str = "custom") -> str:
    """清理組合名稱 slug，禁止路徑遍歷（.. / \\）或空白檔名。"""
    s = str(raw or "").strip()
    if not s:
        return default
    if ".." in s or "/" in s or "\\" in s or ":" in s:
        raise ValueError(f"portfolio_name 包含不允許之路徑字元：{raw}")
    cleaned = re.sub(r"[^\w\-\u4e00-\u9fff]+", "_", s).strip("._")
    return cleaned or default


def parse_holdings_csv_text(csv_text: str) -> list[Holding]:
    """從標準庫存 CSV 純文字（帳戶,名稱,類別,市價,均價,股數,損益,報酬率%）解析 Holding 清單。"""
    by_name: dict[str, Holding] = {}
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    for r in reader:
        raw = (r.get("名稱") or "").strip()
        if not raw:
            continue
        name = raw.rstrip("*")
        kind = (r.get("類別") or "現股").strip() or "現股"
        under = _cb_underlying(name, kind)
        key = under or name
        h = by_name.setdefault(key, Holding(name=key, underlying_of=name if under else None))
        h.lots.append(Lot(
            account=(r.get("帳戶") or "主帳戶").strip(),
            kind=kind,
            price=_f(r.get("市價")) or 0.0,
            avg=_f(r.get("均價")),
            shares=_f(r.get("股數")) or 0.0,
            pnl=_f(r.get("損益")) or 0.0,
        ))
    return list(by_name.values())


def hydrate_public_gaps(store: Store, codes: list[str], *, log=print) -> dict[str, Any]:
    """按需連公開端點（TWSE/TPEx/MOPS，零優分析端點）補齊缺 240 日還原日 K 或缺 5 季 Stage B 細項財報之上市櫃普通股。"""
    names = store.names()
    px_added = 0
    deep_synced = 0
    errors: list[str] = []
    for raw_c in codes:
        c = str(raw_c or "").strip()
        info = names.get(c) or {}
        mkt = info.get("market")
        if mkt not in ("sii", "otc") or not c.isdigit() or c.startswith("00"):
            continue
        if len(store.unified_prices(c, 260, include_crash_prices=False)) < 240:
            try:
                px_added += ensure_stock_daily_k(store, c, months=14, log=log)
            except Exception as e:
                errors.append(f"ensure_k({c}): {e}")
        if not _is_financial_model(c, None, None):
            f_cnt = store.db.execute("SELECT COUNT(*) FROM fin WHERE code=?", (c,)).fetchone()[0]
            d_cnt = store.db.execute("SELECT COUNT(*) FROM fin_detail WHERE code=?", (c,)).fetchone()[0]
            if f_cnt < 5 or d_cnt < 5:
                res = sync_stock_deep_fin(store, [c], quarters=5, log=log)
                deep_synced += int(res.get("synced_codes") or 0)
                errors.extend(res.get("errors") or [])
    return {"px_added": px_added, "deep_synced": deep_synced, "errors": errors}


def _require_keys(obj: dict[str, Any], required: tuple[str, ...], source_name: str) -> None:
    """顯式上游回傳契約驗證：缺必要鍵直接拋 KeyError，嚴禁以 .get() or '—' 靜默偽裝成無資料。"""
    if not isinstance(obj, dict):
        raise KeyError(f"{source_name} 回傳型別錯誤：預期 dict，實得 {type(obj).__name__}")
    missing = [k for k in required if k not in obj]
    if missing:
        raise KeyError(f"{source_name} 上游 Schema 契約失配，缺少鍵名：{', '.join(missing)}")


def assert_event_study_schema(es: dict[str, Any]) -> None:
    """驗證 sim_engine.run_stock_event_study 回傳契約（ready=True 時必含 events 與 quadrant_60d）。"""
    if not isinstance(es, dict) or not es.get("ready"):
        return
    _require_keys(es, ("events", "quadrant_60d"), "sim_engine.run_stock_event_study")
    for ev in es["events"]:
        _require_keys(ev, ("id", "label", "currently_triggered", "total_triggers", "horizons"), "sim_engine.event")
    for q in es["quadrant_60d"]:
        _require_keys(q, ("quadrant", "samples", "win_rate_60d_pct", "avg_ret_60d_pct"), "sim_engine.quadrant_60d")


def assert_peers_schema(pk: dict[str, Any]) -> None:
    """驗證 peers.compare_peers 回傳契約（ok=True 時必含 rows 及其 quadrant_label / positioning）。"""
    if not isinstance(pk, dict) or not pk.get("ok"):
        return
    _require_keys(pk, ("title", "peer_count", "rows", "medians", "highlights"), "peers.compare_peers")
    for row in pk["rows"]:
        _require_keys(row, ("code", "quadrant_label", "positioning", "share_now_pct", "share_delta_pp"), "peers.row")


def assert_regime_schema(reg: dict[str, Any]) -> None:
    """驗證 regime.compute_regime_snapshot 回傳契約（synthesis 含 stress_score，dimensions 含 2_breadth_regime / 6_trend_hysteresis）。"""
    if not isinstance(reg, dict) or not reg.get("synthesis"):
        return
    syn = reg["synthesis"]
    _require_keys(syn, ("stress_score",), "regime.synthesis")
    if "regime_label" not in syn and "label" not in syn:
        raise KeyError("regime.synthesis 缺少 regime_label / label")
    _require_keys(reg, ("dimensions",), "regime")
    dims = reg["dimensions"]
    _require_keys(dims, ("2_breadth_regime", "6_trend_hysteresis"), "regime.dimensions")
    _require_keys(dims["2_breadth_regime"], ("breadth",), "regime.2_breadth_regime")


def _extract_stock_dossier_from_card(
    code: str,
    store: Store,
    *,
    card: dict[str, Any],
    m: dict[str, Any],
    weight: float | None = None,
    mv: float | None = None,
    pnl: float | None = None,
    pnl_pct: float | None = None,
    shares: float | None = None,
    risk_contrib_pct: float | None = None,
    vol_ann_pct: float | None = None,
    bucket: str | None = None,
) -> dict[str, Any]:
    """從確定性引擎產出之強結構組裝單股全模組 Dossier（嚴格對齊真實 schema，零猜鍵名）。"""
    names = store.names()
    nm_info = names.get(code) or {}
    um = card.get("ua_market") or {}
    ue = card.get("ua_extras") or {}
    ov = um.get("order_visibility") or {}
    fm = card.get("fin_market") or {}
    fn = card.get("fin") or {}
    dcf = card.get("dcf") or {}
    dc = card.get("dcf_causal") or {}
    dt_dcf = (dc.get("dual_track_dcf") or {}).get("fcf_roic_track") or {}
    tv_bd = dc.get("tv_breakdown") or {}
    pe_pos = card.get("pe_pos") or {}
    pb_pos = card.get("pb_pos") or {}
    bm = card.get("business_model") or {}
    ff = card.get("football") or {}

    g_est = um.get("eps_growth_est") or {}
    ua_cagr = um.get("eps_growth_cagr_est")
    if ua_cagr is None:
        ua_cagr = dcf.get("consensus_cagr")
    imp_a = dcf.get("implied") if dcf.get("implied") is not None else dc.get("implied_growth_pct")
    imp_b = dt_dcf.get("implied_g1_pct")
    gap_vs_a = round(float(ua_cagr) - float(imp_a), 1) if (ua_cagr is not None and imp_a is not None) else None
    gap_vs_b = round(float(ua_cagr) - float(imp_b), 1) if (ua_cagr is not None and imp_b is not None) else None

    deep = analyze_stock_deep_structure(store, code)
    gov = query_governance_and_events(store, code=code)
    pk = compare_peers(store, query=code, max_peers=6)
    assert_peers_schema(pk)
    chain_info = resolve_supply_chain(code)
    cid = (chain_info.get("id") or chain_info.get("chain_id")) if isinstance(chain_info, dict) else None
    us_anchor = pk.get("us_anchor") or (get_us_anchor_for_chain(store, cid) if cid else None)
    ev_study = run_stock_event_study(store, code=code, public_only=not bool(um))
    assert_event_study_schema(ev_study)
    deb = stock_debate(store, code)

    inv_sec = (deep.get("inventory_section") or {}) if deep.get("ok") else {}
    cap_sec = (deep.get("capex_depreciation_section") or {}) if deep.get("ok") else {}
    deep_ok = bool(
        deep.get("ok")
        and (inv_sec.get("inventory_k") is not None or cap_sec.get("dep_amort_ttm_k") is not None)
    )

    rev_box = (m.get("revenue") or {}) if isinstance(m.get("revenue"), dict) else (card.get("revenue") or {})
    close_val = ((m.get("close") or {}).get("v") if isinstance(m.get("close"), dict) else None) or card.get("close")

    return {
        "code": code,
        "name": card.get("name") or nm_info.get("name") or code,
        "market": nm_info.get("market") or card.get("market") or "sii",
        "industry": card.get("industry") or rev_box.get("industry"),
        "shares": shares,
        "mv": mv,
        "weight": weight,
        "pnl": pnl,
        "pnl_pct": pnl_pct,
        "close": close_val,
        "risk_contrib_pct": risk_contrib_pct,
        "vol_ann_pct": vol_ann_pct,
        "bucket": bucket,
        "lynch_class": (card.get("lynch") or {}).get("class"),
        "bm_id": bm.get("id"),
        "bm_label": bm.get("label"),
        "bm_core_metrics": bm.get("core_metrics") or [],
        "bm_inverse": bm.get("invalid_or_inverse_metrics") or [],
        "pe": pe_pos.get("pe") or ((m.get("pe") or {}).get("v") if isinstance(m.get("pe"), dict) else None),
        "pe_pct": pe_pos.get("pct"),
        "pe_zone": pe_pos.get("zone"),
        "pb": pb_pos.get("pb") or ((m.get("pb") or {}).get("v") if isinstance(m.get("pb"), dict) else None),
        "pb_pct": pb_pos.get("pct"),
        "pb_zone": pb_pos.get("zone"),
        "ttm_eps": card.get("ttm_eps"),
        "gm_q": fm.get("gross_margin_q"),
        "gm_yoy": fm.get("gm_yoy_pp"),
        "om_q": fm.get("op_margin_q"),
        "om_yoy": fm.get("om_yoy_pp"),
        "roic": fm.get("roic_approx_pct"),
        "roe": fm.get("roe_ttm_pct"),
        "core_purity": fm.get("core_purity_pct"),
        "non_op_trap": bool(fm.get("non_op_trap")),
        "f_score_num": fm.get("f_score"),
        "f_score": f"{fm['f_score']}/{fm['f_score_max']}" if fm.get("f_score") is not None else "—",
        "rev_month": rev_box.get("date") or rev_box.get("month"),
        "rev_yoy": rev_box.get("yoy"),
        "cum_yoy": rev_box.get("cum_yoy"),
        "ua_market": um if um else None,
        "ua_extras": ue if ue else None,
        "eps_g_2026": g_est.get("2026"),
        "eps_g_2027": g_est.get("2027"),
        "eps_g_2028": g_est.get("2028"),
        "eps_g_2029": g_est.get("2029"),
        "ua_cagr_27_29": ua_cagr,
        "ua_ov": ov,
        "implied_a": imp_a,
        "implied_b": imp_b,
        "tv_share_pct": tv_bd.get("tv_share_pct"),
        "reinv_rate_pct": dt_dcf.get("reinv_rate_1_5_pct"),
        "gap_vs_a": gap_vs_a,
        "gap_vs_b": gap_vs_b,
        "football_bars": ff.get("bars") or [],
        "deep_ok": deep_ok,
        "deep": deep,
        "fin_card": fn,
        "gov": gov,
        "peers": pk,
        "chain_info": chain_info,
        "us_anchor": us_anchor,
        "event_study_ready": bool(ev_study.get("ready")),
        "event_study": ev_study,
        "debate": deb,
        "the_crux": deb.get("the_crux"),
        "kill_switches": card.get("kill_switches") or [],
    }


def _pricing_verdict(d: dict[str, Any]) -> str:
    """純確定性客觀定價結構判讀（依據預期差 Gap、循環高峰、本業純度與金融本體論，零買賣喊單）。"""
    c = str(d.get("code") or "")
    if _is_financial_model(c, d.get("bm_id"), d.get("industry")):
        pb = d.get("pb")
        pb_p = d.get("pb_pct")
        roe = d.get("roe")
        if pb_p is not None and pb_p >= 75:
            return f"金融資本溢價帶：PB {fmt_num(pb, 2)}x 處 5Y 第 {pb_p} 分位（ROE {fmt_num(roe, 1, '%')}），留意利差與配息護城河"
        if pb_p is not None and pb_p <= 25:
            return f"金融資本防禦帶：PB {fmt_num(pb, 2)}x 處 5Y 第 {pb_p} 分位（ROE {fmt_num(roe, 1, '%')}），看淨值與配息保護"
        return f"金融資本均衡帶：PB {fmt_num(pb, 2)}x、ROE {fmt_num(roe, 1, '%')}，核心看利差與延滯率"
    if d.get("non_op_trap") or (d.get("om_q") is not None and float(d["om_q"]) <= 0):
        return f"本業弱化／業外警戒：營益率 {fmt_num(d.get('om_q'), 1, '%')}、本業純度 {fmt_num(d.get('core_purity'), 1, '%')}，表面 PE 失真度高"
    if d.get("bm_id") == "commodity_cyclical" and d.get("pe") is not None and float(d["pe"]) <= 10.0:
        cg = d.get("ua_cagr_27_29")
        if cg is not None and float(cg) <= 2.0:
            return f"景氣循環高峰訊號：PE 僅 {fmt_num(d.get('pe'), 1)}x 但中期預估複合 {fmt_num(cg, 1, '%', True)}，防獲利均值回歸"
        return f"景氣循環低 PE 區：PE {fmt_num(d.get('pe'), 1)}x，須以存銷比與現貨報價位置取代靜態 PE 判讀"
    gap_b = d.get("gap_vs_b")
    if gap_b is not None:
        if gap_b >= 15.0:
            return f"顯著正向預期差（{gap_b:+.1f}pp）：法人預估高於軌道 B 隱含門檻，關鍵在後續營收與毛利兌現"
        if gap_b <= -15.0:
            return f"顯著負向預期差（{gap_b:+.1f}pp）：現價反推門檻高於法人預估，容錯空間偏窄"
        return f"定價大致平衡（預期差 {gap_b:+.1f}pp）：市場隱含預期貼近法人共識軌跡"
    if d.get("ttm_eps") is not None and float(d["ttm_eps"]) <= 0.2:
        return f"低獲利基期效應：近四季 EPS 僅 {fmt_num(d.get('ttm_eps'), 2)} 元，宜改錨定 PB {fmt_num(d.get('pb'), 2)}x 歷史分位"
    return "缺乏完整法人預估覆蓋：以公開財報三率、Stage B 先行指標與反推門檻交叉核驗"


def _pricing_verdict_short(d: dict[str, Any]) -> str:
    """一頁精簡版專用完整短句判讀（禁止字串硬切片斷半字）。"""
    c = str(d.get("code") or "")
    if _is_financial_model(c, d.get("bm_id"), d.get("industry")):
        pb = d.get("pb")
        pb_p = d.get("pb_pct")
        if pb_p is not None and pb_p >= 75:
            return f"金融溢價帶（PB P{pb_p}），留意利差配息"
        if pb_p is not None and pb_p <= 25:
            return f"金融防禦帶（PB P{pb_p}），看淨值配息"
        return f"金融均衡帶（PB {fmt_num(pb, 2)}x），看利差延滯"
    if d.get("non_op_trap") or (d.get("om_q") is not None and float(d["om_q"]) <= 0):
        return f"本業弱/業外佔比高（純度{fmt_num(d.get('core_purity'), 0, '%')}），PE失真"
    if d.get("bm_id") == "commodity_cyclical" and d.get("pe") is not None and float(d["pe"]) <= 10.0:
        cg = d.get("ua_cagr_27_29")
        if cg is not None and float(cg) <= 2.0:
            return "循環低PE高峰，預估成長鈍化防回歸"
        return "循環低PE區，以存銷比與報價定錨"
    gap_b = d.get("gap_vs_b")
    if gap_b is not None:
        if gap_b >= 15.0:
            return "顯著正預期差，關鍵看營收毛利兌現"
        if gap_b <= -15.0:
            return "顯著負預期差，現價容錯空間偏窄"
        return "定價大致平衡，貼近法人共識軌跡"
    if d.get("ttm_eps") is not None and float(d["ttm_eps"]) <= 0.2:
        return f"低獲利基期，改錨定PB {fmt_num(d.get('pb'), 2)}x分位"
    return "缺法人覆蓋，以三率與Stage B核驗"


def _event_study_summary(d: dict[str, Any]) -> dict[str, Any]:
    """對齊 sim_engine.run_stock_event_study 顯式契約（events / quadrant_60d）萃取摘要，缺鍵直接拋錯。"""
    es = d.get("event_study") or {}
    if not es.get("ready"):
        return {"ready": False, "active_labels": "資料不足", "q_label": "—", "q_samples": 0, "q_win60": None, "q_ret60": None, "rev20_str": "—", "short_str": "—"}
    assert_event_study_schema(es)
    events = es["events"]
    active = [ev["label"] for ev in events if ev["currently_triggered"]]
    active_labels = "、".join(active) if active else "無多頭事件觸發"

    rev20 = next((ev for ev in events if ev["id"] == "rev_yoy_20"), None)
    rev20_short = "—"
    if rev20 and rev20["horizons"].get("60d"):
        h60 = rev20["horizons"]["60d"]
        rev20_str = f"{fmt_num(h60['win_rate_pct'], 1, '%')}（超額 {fmt_num(h60['avg_excess_0050_pct'], 1, '%', True)}，n={h60['samples']}）"
        rev20_short = f"營20%勝{fmt_num(h60['win_rate_pct'], 0, '%')}({fmt_num(h60['avg_excess_0050_pct'], 1, '%', True)})"
    else:
        rev20_str = "無歷史觸發"

    q_grid = es["quadrant_60d"]
    cur_ry = d.get("rev_yoy")
    cur_om_up = (d.get("om_yoy") or 0.0) > 0
    q_idx = (0 if cur_om_up else 1) if ((cur_ry or 0.0) >= 15.0) else (2 if cur_om_up else 3)
    q_cur = q_grid[q_idx] if len(q_grid) > q_idx else None
    if q_cur is None or int(q_cur["samples"] or 0) == 0:
        non_empty = [q for q in q_grid if int(q["samples"] or 0) > 0]
        if non_empty:
            best_q = max(non_empty, key=lambda x: int(x["samples"] or 0))
            q_label = f"{q_cur['quadrant'] if q_cur else '當前象限'}(n=0；常態:{best_q['quadrant']})"
            short_s = f"{fmt_num(best_q['win_rate_60d_pct'], 0, '%')} / {fmt_num(best_q['avg_ret_60d_pct'], 1, '%', True)}"
            return {
                "ready": True,
                "active_labels": active_labels,
                "q_label": q_label,
                "q_samples": int(best_q["samples"] or 0),
                "q_win60": best_q["win_rate_60d_pct"],
                "q_ret60": best_q["avg_ret_60d_pct"],
                "rev20_str": rev20_str,
                "short_str": short_s,
            }
        # 金控等無製造業營益率標的：改以歷史營收>=20%事件勝率呈現
        return {
            "ready": True,
            "active_labels": active_labels,
            "q_label": "金融業無營益率象限",
            "q_samples": 0,
            "q_win60": None,
            "q_ret60": None,
            "rev20_str": rev20_str,
            "short_str": rev20_short,
        }
    return {
        "ready": True,
        "active_labels": active_labels,
        "q_label": f"{q_cur['quadrant']} (n={int(q_cur['samples'] or 0)})",
        "q_samples": int(q_cur["samples"] or 0),
        "q_win60": q_cur["win_rate_60d_pct"],
        "q_ret60": q_cur["avg_ret_60d_pct"],
        "rev20_str": rev20_str,
        "short_str": f"{fmt_num(q_cur['win_rate_60d_pct'], 0, '%')} / {fmt_num(q_cur['avg_ret_60d_pct'], 1, '%', True)} (n={int(q_cur['samples'])})",
    }


def render_dossier_print_html(
    md_text: str,
    *,
    title: str = "UAnalyze 6.0 投委會深度報告",
    subtitle: str = "",
    compact: bool = False,
) -> str:
    """將投委會深度 Markdown 編譯為高密度 A4 橫式列印 HTML（跨頁表頭重複、列不截斷、色標對比、0 外部依賴）。"""
    lines = md_text.splitlines()
    out: list[str] = []
    i = 0

    def inline_fmt(s: str) -> str:
        s = html_lib.escape(s)
        s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"<span class='lnk'>\1</span>", s)
        s = re.sub(r"\*\*`([^`]+)`\*\*", r"<b><code>\1</code></b>", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        return s

    while i < len(lines):
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        if s == "---":
            out.append("<hr>")
            i += 1
            continue
        if s.startswith("# "):
            out.append(
                f"<div class='doc-banner'><div class='doc-kicker'>UANALYZE 6.0 INSTITUTIONAL RESEARCH DOSSIER</div>"
                f"<h1>{inline_fmt(s[2:])}</h1>"
                + (f"<div class='doc-sub'>{html_lib.escape(subtitle)}</div>" if subtitle else "")
                + "</div>"
            )
            i += 1
            continue
        if s.startswith("## "):
            out.append(f"<h2>{inline_fmt(s[3:])}</h2>")
            i += 1
            continue
        if s.startswith("### "):
            out.append(f"<h3>{inline_fmt(s[4:])}</h3>")
            i += 1
            continue
        if s.startswith(">"):
            q_lines = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q_lines.append(inline_fmt(lines[i].strip().lstrip(">").strip()))
                i += 1
            out.append("<div class='callout'>" + "<br>".join(q_lines) + "</div>")
            continue
        if s.startswith("|") and i + 1 < len(lines) and re.match(r"^\|\s*[:\-]", lines[i + 1].strip()):
            hdr = [c.strip() for c in s.strip("|").split("|")]
            align_raw = [c.strip() for c in lines[i + 1].strip().strip("|").split("|")]
            aligns = [
                "right" if (a.endswith(":") and not a.startswith(":"))
                else ("center" if (a.startswith(":") and a.endswith(":")) else "left")
                for a in align_raw
            ]
            i += 2
            body_rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                cols = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                tds = []
                for idx, col in enumerate(cols):
                    al = aligns[idx] if idx < len(aligns) else "left"
                    cls = ""
                    em_m = re.search(r"\*\*`([+-]\d+(?:\.\d+)?\s*(?:pp|%))`\*\*", col)
                    if em_m:
                        cls = " class='pos'" if em_m.group(1).startswith("+") else " class='neg'"
                    elif re.search(r"\+\d+(?:\.\d+)?\s*(?:pp|%)", col):
                        cls = " class='pos'"
                    elif re.search(r"-\d+(?:\.\d+)?\s*(?:pp|%)", col):
                        cls = " class='neg'"
                    tds.append(f"<td{cls} style='text-align:{al}'>{inline_fmt(col)}</td>")
                body_rows.append(f"<tr>{''.join(tds)}</tr>")
                i += 1
            ths = "".join(
                f"<th style='text-align:{aligns[idx] if idx < len(aligns) else 'left'}'>{inline_fmt(h)}</th>"
                for idx, h in enumerate(hdr)
            )
            out.append(f"<table><thead><tr>{ths}</tr></thead><tbody>{''.join(body_rows)}</tbody></table>")
            continue
        if s.startswith(("- ", "1. ", "2. ", "3. ")):
            ul_items = []
            while i < len(lines) and lines[i].strip().startswith(("- ", "  - ", "1. ", "2. ", "3. ")):
                raw_li = re.sub(r"^(\-|\d+\.)\s+", "", lines[i].strip())
                cls = "sub-li" if lines[i].startswith("  ") else ""
                ul_items.append(f"<li class='{cls}'>{inline_fmt(raw_li)}</li>")
                i += 1
            out.append(f"<ul>{''.join(ul_items)}</ul>")
            continue
        if s.startswith("※"):
            out.append(f"<div class='disclaimer'>{inline_fmt(s)}</div>")
            i += 1
            continue
        out.append(f"<p>{inline_fmt(s)}</p>")
        i += 1

    compact_css = """
  @page { size: A4 landscape; margin: 7.5mm 9mm 10.5mm 9mm; }
  body { font-size: 7.6pt; line-height: 1.32; }
  .doc-banner { padding: 7px 12px 6px; margin-bottom: 6px; }
  .doc-kicker { font-size: 6.5pt; margin-bottom: 1px; }
  .doc-banner h1 { font-size: 12.2pt; }
  .doc-sub { font-size: 7.4pt; margin-top: 2px; }
  h2 { font-size: 9.2pt; margin: 7px 0 3px; padding: 2px 7px; }
  h3 { font-size: 8.2pt; margin: 5px 0 2px; padding: 2px 6px; }
  ul { margin: 1px 0 4px 14px; }
  li { margin-bottom: 1.5px; }
  code { font-size: 7.1pt; padding: 0 2.5px; }
  table { margin: 3px 0 5px; font-size: 6.85pt; }
  th { padding: 3px 4.5px; }
  td { padding: 2.6px 4.5px; line-height: 1.28; }
  .callout { padding: 4px 8px; font-size: 7.4pt; margin-bottom: 5px; }
  .disclaimer { margin-top: 5px; padding: 4px 8px; font-size: 6.7pt; }
""" if compact else ""

    return f"""<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<title>{html_lib.escape(title)}</title>
<style>
  @page {{ size: A4 landscape; margin: 11mm 12mm 14mm 12mm; }}
  * {{ box-sizing: border-box; }}
  body {{ font-family: "Microsoft JhengHei", "Noto Sans TC", "PingFang TC", sans-serif; color: #0f172a; font-size: 8.8pt; line-height: 1.44; margin: 0; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
  .doc-banner {{ background: linear-gradient(135deg, #0f172a 0%, #1e3a5f 100%); color: #f8fafc; padding: 11px 15px 10px; border-radius: 6px; margin-bottom: 10px; border-bottom: 3px solid #0284c7; }}
  .doc-kicker {{ font-size: 7.2pt; letter-spacing: .14em; color: #38bdf8; font-weight: 700; margin-bottom: 3px; }}
  .doc-banner h1 {{ font-size: 14.5pt; color: #ffffff; margin: 0; border: none; padding: 0; }}
  .doc-sub {{ font-size: 8.1pt; color: #cbd5e1; margin-top: 4px; }}
  h2 {{ font-size: 11pt; color: #0c4a6e; margin: 13px 0 5px; padding: 3px 8px; border-left: 3.5px solid #0284c7; background: #f0f9ff; border-radius: 0 4px 4px 0; page-break-after: avoid; break-after: avoid; }}
  h3 {{ font-size: 9.4pt; color: #0f172a; margin: 8px 0 3px; background: #f1f5f9; border-left: 3px solid #475569; padding: 3px 8px; border-radius: 3px; page-break-after: avoid; break-after: avoid; }}
  p {{ margin: 3px 0 5px; }}
  hr {{ border: none; border-top: 1px solid #cbd5e1; margin: 9px 0; }}
  .callout {{ background: #f8fafc; border: 1px solid #cbd5e1; border-left: 3.5px solid #0284c7; border-radius: 4px; padding: 6px 10px; font-size: 8.3pt; color: #334155; margin-bottom: 8px; }}
  ul {{ margin: 2px 0 6px 16px; padding: 0; }}
  li {{ margin-bottom: 2px; }}
  li.sub-li {{ margin-left: 14px; font-size: 8.4pt; color: #334155; }}
  code {{ font-family: Consolas, ui-monospace, monospace; background: #f1f5f9; padding: 0.5px 3.5px; border-radius: 3px; font-size: 8.1pt; color: #0f172a; }}
  .lnk {{ color: #0369a1; font-weight: 600; }}
  table {{ width: 100%; border-collapse: collapse; margin: 5px 0 9px; font-size: 7.8pt; table-layout: auto; }}
  thead {{ display: table-header-group; }}
  tr {{ page-break-inside: avoid; break-inside: avoid; }}
  th {{ background: #0f172a; color: #f8fafc; padding: 4.5px 5.5px; font-weight: 600; border: 1px solid #334155; white-space: nowrap; }}
  td {{ padding: 4px 5.5px; border: 1px solid #cbd5e1; vertical-align: top; }}
  tbody tr:nth-child(even) {{ background: #f8fafc; }}
  td.pos b code {{ color: #b91c1c; background: #fef2f2; }}
  td.neg b code {{ color: #15803d; background: #f0fdf4; }}
  .disclaimer {{ margin-top: 12px; padding: 7px 10px; font-size: 7.6pt; color: #475569; background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 4px; page-break-inside: avoid; }}
  {compact_css}
</style>
</head>
<body>
{''.join(out)}
</body>
</html>"""


def _find_playwright_python() -> Path | None:
    """若當前解譯器未裝 Playwright，自動探測 repo 根目錄 .venv Python。"""
    repo_root = PRIVATE.parent
    for cand in (
        repo_root / ".venv" / "Scripts" / "python.exe",
        repo_root / ".venv" / "bin" / "python",
    ):
        if cand.is_file():
            return cand
    return None


def render_dossier_pdf(
    md_text: str,
    pdf_path: Path,
    *,
    title: str = "UAnalyze 6.0 投委會深度報告",
    subtitle: str = "",
    compact: bool = False,
) -> dict[str, Any]:
    """將深度報告確定性渲染為 A4 橫式投委會 PDF（compact=True 時採 1 頁精簡決策版面，並驗證 %PDF- 實體）。"""
    out_p = Path(pdf_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    html_doc = render_dossier_print_html(md_text, title=title, subtitle=subtitle, compact=compact)
    margin_cfg = (
        {"top": "7.5mm", "right": "9mm", "bottom": "10.5mm", "left": "9mm"}
        if compact
        else {"top": "11mm", "right": "12mm", "bottom": "14mm", "left": "12mm"}
    )

    footer_tpl = (
        '<div style="width:100%;font-family:\'Microsoft JhengHei\',sans-serif;font-size:7pt;'
        'color:#64748b;padding:0 9mm;display:flex;justify-content:space-between;align-items:center;">'
        '<span>UAnalyze 6.0 確定性複合編譯器自動產出 · 僅供客觀研究參考，非投資推介</span>'
        '<span>第 <span class="pageNumber"></span> / <span class="totalPages"></span> 頁</span>'
        '</div>'
    )

    with tempfile.TemporaryDirectory() as td:
        tmp_html = Path(td) / "dossier_print.html"
        tmp_html.write_text(html_doc, encoding="utf-8")
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    page = browser.new_page()
                    page.goto(tmp_html.resolve().as_uri(), wait_until="load", timeout=30000)
                    page.pdf(
                        path=str(out_p),
                        format="A4",
                        landscape=True,
                        print_background=True,
                        display_header_footer=True,
                        header_template="<div></div>",
                        footer_template=footer_tpl,
                        margin=margin_cfg,
                    )
                finally:
                    browser.close()
        except ImportError as exc:
            venv_py = _find_playwright_python()
            if venv_py is None or venv_py.resolve() == Path(sys.executable).resolve():
                raise RuntimeError(
                    "本環境未安裝 Playwright Chromium，無法直接渲染 PDF（請執行 uv pip install playwright && playwright install chromium）"
                ) from exc
            helper = (
                "import json, sys; from playwright.sync_api import sync_playwright; "
                "html_u, pdf_p, ft, mg = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4]); "
                "p = sync_playwright().start(); "
                "b = p.chromium.launch(headless=True); "
                "pg = b.new_page(); pg.goto(html_u, wait_until='load', timeout=30000); "
                "pg.pdf(path=pdf_p, format='A4', landscape=True, print_background=True, "
                "display_header_footer=True, header_template='<div></div>', footer_template=ft, margin=mg); "
                "b.close(); p.stop()"
            )
            r = subprocess.run(
                [str(venv_py), "-X", "utf8", "-c", helper, tmp_html.resolve().as_uri(), str(out_p), footer_tpl, json.dumps(margin_cfg)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
            if r.returncode != 0:
                raise RuntimeError(f"Playwright PDF 渲染失敗 (exit {r.returncode}): {r.stderr.strip()}") from exc

    raw = out_p.read_bytes()
    if not raw.startswith(b"%PDF-"):
        raise RuntimeError(f"產出檔案非有效 PDF 格式：{out_p}")
    pages = len(re.findall(rb"/Type\s*/Page\b", raw))
    return {"path": str(out_p), "bytes": len(raw), "pages": pages}


def _atomic_promote_file(src_file: Path, dst_file: Path) -> None:
    """將已通過品質閘門之暫存產物原子替換至正式路徑，確保閘門失敗時既有正式產物 100% 不被覆寫毀損。"""
    _transactional_promote_batch([(src_file, dst_file)])


def _atomic_write_text(dst_file: Path, content: str) -> None:
    dst_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_src = dst_file.with_name(f".{dst_file.name}.{os.getpid()}.src.tmp")
    try:
        tmp_src.write_text(content, encoding="utf-8")
        _transactional_promote_batch([(tmp_src, dst_file)])
    finally:
        if tmp_src.exists():
            tmp_src.unlink(missing_ok=True)


def _atomic_promote_tree(src_dir: Path, dst_dir: Path) -> None:
    items = [
        (p, dst_dir / p.relative_to(src_dir))
        for p in sorted(src_dir.rglob("*"))
        if p.is_file()
    ]
    _transactional_promote_batch(items)


def _transactional_promote_batch(items: list[tuple[Path, Path]]) -> None:
    """整批產物交易式原子發佈：優先測試替換易被檢視器獨佔鎖定之 PDF，中途任一目標失敗自動回滾全批至舊版。"""
    if not items:
        return
    ordered = sorted(items, key=lambda kv: (0 if kv[1].suffix.lower() == ".pdf" else 1, str(kv[1])))
    pid = os.getpid()
    staged_tmps: list[tuple[Path, Path]] = []
    backups: list[tuple[Path, Path | None]] = []
    all_tmps: list[Path] = []
    try:
        for idx, (src_f, dst_f) in enumerate(ordered):
            dst_f.parent.mkdir(parents=True, exist_ok=True)
            new_tmp = dst_f.with_name(f".{dst_f.name}.{pid}.{idx}.new.tmp")
            all_tmps.append(new_tmp)
            shutil.copy2(src_f, new_tmp)
            staged_tmps.append((new_tmp, dst_f))

        for idx, (new_tmp, dst_f) in enumerate(staged_tmps):
            bak_tmp: Path | None = None
            if dst_f.exists():
                bak_tmp = dst_f.with_name(f".{dst_f.name}.{pid}.{idx}.bak.tmp")
                all_tmps.append(bak_tmp)
                shutil.copy2(dst_f, bak_tmp)
            os.replace(new_tmp, dst_f)
            backups.append((dst_f, bak_tmp))
    except Exception:
        for dst_f, bak_tmp in reversed(backups):
            try:
                if bak_tmp is not None and bak_tmp.exists():
                    os.replace(bak_tmp, dst_f)
                else:
                    dst_f.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    finally:
        for tmp_p in all_tmps:
            if tmp_p.exists():
                tmp_p.unlink(missing_ok=True)


def render_stock_dossier_markdown(d: dict[str, Any], *, chart_path: Path | None = None) -> str:
    """將單一個股全模組 Dossier 渲染為買方投委會級深度 Markdown。"""
    c = d["code"]
    g_curve = " / ".join(fmt_num(d[k], 1, "%", True) for k in ("eps_g_2026", "eps_g_2027", "eps_g_2028", "eps_g_2029"))
    inv_s = (d["deep"].get("inventory_section") or {}) if d["deep"].get("ok") else {}
    cap_s = (d["deep"].get("capex_depreciation_section") or {}) if d["deep"].get("ok") else {}
    pk = d["peers"] or {}
    es = d["event_study"] or {}
    deb = d["debate"] or {}
    ks_hits = [k for k in d["kill_switches"] if k.get("hit")]
    gov = d.get("gov") or {}
    pl = gov.get("pledge") or {}

    L = [
        f"# {c} {d['name']}｜UAnalyze 6.0 單股全模組投委會深度檔案",
        "",
        f"- **商業模式本體論**：`{d.get('bm_label') or '—'}`｜**林區分類**：`{d.get('lynch_class') or '—'}`｜**最新收盤**：`{fmt_num(d.get('close'), 2)}` 元",
        f"- **定價結構客觀判讀**：{_pricing_verdict(d)}",
    ]
    if chart_path is not None:
        L.append(f"- **離線 7 大互動圖表 Studio**：[{chart_path.name}](file:///{chart_path.resolve().as_posix()})")
    L += [
        "",
        "## 一、預期差定錨（法人預估成長曲線 vs 雙軌反推 DCF）",
        f"- **估值分位**：PE `{fmt_num(d.get('pe'), 1)}x`（5Y 第 `{d.get('pe_pct') if d.get('pe_pct') is not None else '—'}` 百分位）｜PB `{fmt_num(d.get('pb'), 2)}x`（5Y 第 `{d.get('pb_pct') if d.get('pb_pct') is not None else '—'}` 百分位）",
        f"- **年度預估 EPS 成長軌跡（2026E～2029E）**：`{g_curve}`｜**中期預估複合**：**`{fmt_num(d.get('ua_cagr_27_29'), 1, '%', True)}`**",
        f"- **現價反推 5 年隱含成長率**：軌道 A（100% 會計 EPS 折現）`{fmt_num(d.get('implied_a'), 1, '%', True)}`（終值佔 `{fmt_num(d.get('tv_share_pct'), 1, '%')}`）｜軌道 B（ROIC 校準 FCF 折現）`{fmt_num(d.get('implied_b'), 1, '%', True)}`",
        f"- **定價預期差 Gap（法人預估 − 軌道 B 隱含門檻）**：**`{fmt_num(d.get('gap_vs_b'), 1, ' pp', True)}`**",
    ]
    if d.get("football_bars"):
        fb_txt = " ｜ ".join(
            f"{b['label']} `{fmt_num(b.get('low'), 1)}~{fmt_num(b.get('high'), 1)}`(中位 `{fmt_num(b.get('mid'), 1)}`)"
            for b in d["football_bars"][:4]
        )
        L.append(f"- **估值足球場客觀區間**：{fb_txt}")

    L += [
        "",
        "## 二、Stage B 三表勾稽與訂單能見度深剖",
        f"- **獲利體質**：單季毛利率 `{fmt_num(d.get('gm_q'), 1, '%')}`（YoY `{fmt_num(d.get('gm_yoy'), 1, 'pp', True)}`）｜營益率 `{fmt_num(d.get('om_q'), 1, '%')}`（YoY `{fmt_num(d.get('om_yoy'), 1, 'pp', True)}`）｜ROIC `{fmt_num(d.get('roic'), 1, '%')}`｜本業純度 `{fmt_num(d.get('core_purity'), 1, '%')}`｜F-Score `{d.get('f_score')}`",
    ]
    if pl.get("max_pledge_pct") is not None:
        L.append(f"- **公司治理設質**：董監最高設質 `{fmt_num(pl.get('max_pledge_pct'), 1, '%')}`（{gov.get('pledge_flag') or '—'}）")
    if _is_financial_model(c, d.get("bm_id"), d.get("industry")):
        L.append(f"- **金融／租賃資本指標**：TTM ROE `{fmt_num(d.get('roe'), 1, '%')}`｜PB `{fmt_num(d.get('pb'), 2)}x`（不適用製造業存貨與合約負債表）")
    else:
        L += [
            f"- **存貨與合約負債**：存貨 QoQ `{fmt_num(inv_s.get('inv_qoq_pct'), 1, '%', True)}`｜存銷比 `{fmt_num(inv_s.get('inv_to_sales'), 2)}`（DOIH `{fmt_num(inv_s.get('doih_days'), 0, '天')}`）｜合約負債佔單季營收 `{fmt_num(inv_s.get('contract_liab_to_rev_pct'), 2, '%')}`（QoQ `{fmt_num(inv_s.get('cl_qoq_pct'), 1, '%', True)}`）",
            f"- **收款品質與擴產時滯**：應收 DSO `{fmt_num(inv_s.get('dso_days'), 1, '天')}`｜CAPEX÷折舊 `{fmt_num(cap_s.get('capex_to_dep_ratio'), 2)}x`（折舊佔毛利 `{fmt_num(cap_s.get('dep_to_gross_pct'), 1, '%')}`）｜近四季 FCF `{fmt_num(cap_s.get('fcf_ttm_k'), 0)}` 仟元",
            f"- **結構判讀**：{inv_s.get('verdict') or '—'}；{cap_s.get('phase') or '—'}",
        ]

    L += ["", "## 三、細分供應鏈橫向市占 PK 與美股客戶錨點"]
    if pk.get("ok"):
        assert_peers_schema(pk)
        me = next((x for x in pk["rows"] if x["code"] == c), {})
        q_lbl = me.get("quadrant_label") or me.get("positioning") or "—"
        L.append(f"- **所屬同業池**：{pk['title']}（共 {pk['peer_count']} 家）｜池內營收份額 `{fmt_num(me.get('share_now_pct'), 2, '%')}`（年變動 `{fmt_num(me.get('share_delta_pp'), 2, 'pp', True)}`）｜定位：{q_lbl}")
        for hl in pk["highlights"][:3]:
            L.append(f"- {_sanitize_doc_text(hl)}")
    if d.get("us_anchor") and d["us_anchor"].get("linked_customers"):
        cust_s = "、".join(
            f"{u['ticker']}({u['latest_fiscal_label']} 營收YoY {fmt_num(u.get('rev_yoy_pct'), 1, '%', True)})"
            for u in d["us_anchor"]["linked_customers"][:4]
        )
        L.append(f"- **美股 SEC EDGAR 連動客戶**：{cust_s}（CSP 體制：{d['us_anchor'].get('csp_regime')}）")

    L += ["", "## 四、13 年無前視歷史事件勝率研究"]
    if es.get("ready"):
        assert_event_study_schema(es)
        for st_item in es["events"]:
            h60 = st_item["horizons"].get("60d") or {}
            trig_tag = "【當前觸發】" if st_item["currently_triggered"] else "【未觸發】"
            L.append(
                f"- {trig_tag} **{st_item['label']}**（歷史 {st_item['total_triggers']} 次）：60 日勝率 `{fmt_num(h60.get('win_rate_pct'), 1, '%')}`｜平均報酬 `{fmt_num(h60.get('avg_ret_pct'), 2, '%', True)}`｜對含息 0050 超額 `{fmt_num(h60.get('avg_excess_0050_pct'), 2, '%', True)}`"
            )

    L += [
        "",
        "## 五、反討好紅藍軍交鋒與唯一關鍵勝負手（The Crux）",
        f"- **唯一關鍵勝負手（The Crux）**：{deb.get('the_crux') or '—'}",
        "- **多方硬數據（Bull Case）**：" + "；".join(f"`[{b.get('id')}]` {b['point']}" for b in (deb.get("bull_case") or [])[:3]),
        "- **空方硬數據反證（Bear Case）**：" + "；".join(f"`[{b.get('id')}]` {b['point']}" for b in (deb.get("bear_case") or [])[:3]),
        f"- **證偽警戒線（已觸發 `{len(ks_hits)}/{len(d['kill_switches'])}` 項）**："
        + ("；".join(f"**【已觸發】{k['name']}**（{k['current']}）" for k in ks_hits) if ks_hits else "目前零項目觸發") + "。",
        "",
        "※ 客觀免責聲明：本檔案由確定性程式依官方公開財報、除權息還原行情與選配本機訂閱資料自動彙整，旨在提供客觀風險結構與假設檢驗參考，絕不構成任何個別證券之買進、賣出、部位增減指示或單一價位預測。",
    ]
    return "\n".join(L)


def render_stock_brief_markdown(d: dict[str, Any], *, chart_path: Path | None = None) -> str:
    """單股一頁精簡決策簡報（後端跑滿 8 大引擎，前端嚴格濃縮為 1 頁重點）。"""
    c = d["code"]
    inv_s = (d["deep"].get("inventory_section") or {}) if d["deep"].get("ok") else {}
    cap_s = (d["deep"].get("capex_depreciation_section") or {}) if d["deep"].get("ok") else {}
    pk = d["peers"] or {}
    me = next((x for x in (pk["rows"] if pk.get("ok") else []) if x["code"] == c), {})
    ev_sum = _event_study_summary(d)
    deb = d["debate"] or {}
    ks_hits = [k for k in d["kill_switches"] if k.get("hit")]
    pl = (d.get("gov") or {}).get("pledge") or {}

    if _is_financial_model(c, d.get("bm_id"), d.get("industry")):
        sb_line = f"金融資本型｜PB `{fmt_num(d.get('pb'),2)}x`（P{d['pb_pct'] if d.get('pb_pct') is not None else '—'}）｜ROE `{fmt_num(d.get('roe'),1,'%')}`"
    else:
        sb_line = (
            f"存銷比 `{fmt_num(inv_s.get('inv_to_sales'),2)}`（QoQ `{fmt_num(inv_s.get('inv_qoq_pct'),1,'%',True)}`）｜"
            f"合約負債 `{fmt_num(inv_s.get('contract_liab_to_rev_pct'),2,'%')}`｜CAPEX/折舊 `{fmt_num(cap_s.get('capex_to_dep_ratio'),2)}x`｜FCF `{fmt_num(cap_s.get('fcf_ttm_k'),0)}` 仟"
        )
    if pl.get("max_pledge_pct") is not None:
        sb_line += f"｜最高設質 `{fmt_num(pl.get('max_pledge_pct'),1,'%')}`"

    q_lbl = (me.get("quadrant_label") or me.get("positioning") or "—") if pk.get("ok") else "—"
    L = [
        f"# {c} {d['name']}｜一頁核心結論簡報",
        "",
        "## 一、核心結論（8 大引擎濃縮）",
        f"- **定位與定價**：`{d.get('bm_label') or '—'}`（{d.get('lynch_class') or '—'}）｜現價 `{fmt_num(d.get('close'),1)}`（PE `{fmt_num(d.get('pe'),1)}x` / P{d['pe_pct'] if d.get('pe_pct') is not None else '—'}）｜{_pricing_verdict(d)}",
        f"- **預期差 Gap**：法人複合 `{fmt_num(d.get('ua_cagr_27_29'),1,'%',True)}` vs 軌道 A `{fmt_num(d.get('implied_a'),1,'%',True)}` / 軌道 B `{fmt_num(d.get('implied_b'),1,'%',True)}` → **Gap `{fmt_num(d.get('gap_vs_b'),1,'pp',True)}`**",
        f"- **唯一勝負手（The Crux）**：{deb.get('the_crux') or '—'}",
        "",
        "## 二、關鍵硬數據總覽",
        "",
        "| 維度 | 核心量化指標 | 判讀摘要 |",
        "| :--- | :--- | :--- |",
        f"| **Stage B / 治理** | {sb_line} | {inv_s.get('verdict') or cap_s.get('phase') or '以 PB / ROE 資本效率為核心'} |",
        f"| **供應鏈同業 PK** | {q_lbl}｜份額 `{fmt_num(me.get('share_now_pct'),1,'%')}` (`{fmt_num(me.get('share_delta_pp'),1,'pp',True)}`) | {_sanitize_doc_text((pk.get('highlights') or ['—'])[0])[:90]} |",
        f"| **13 年事件勝率** | 象限 `{ev_sum['q_label']}`｜60 日勝率 `{fmt_num(ev_sum['q_win60'],1,'%')}`（`{fmt_num(ev_sum['q_ret60'],1,'%',True)}`） | 觸發：{ev_sum['active_labels']}；營20%：`{ev_sum['rev20_str']}` |",
        f"| **紅藍軍與證偽** | 證偽觸發 `{len(ks_hits)}/{len(d['kill_switches'])}` 項 | 多：{(deb.get('bull_case') or [{'point':'—'}])[0]['point'][:55]} ／ 空：{(deb.get('bear_case') or [{'point':'—'}])[0]['point'][:55]} |",
        "",
        "※ 客觀免責聲明：本精簡檔案由確定性程式整合官方公開財報與選配本機資料彙整，僅供客觀研究參考，絕不構成個別證券之買賣推介或操作指示。",
    ]
    return "\n".join(L)


def compile_stock_dossier(
    code: str,
    *,
    store: Store | None = None,
    include_ua: bool = True,
    hydrate: bool = False,
    render_html: bool = True,
    style: str = "brief",
    out_dir: Path | None = None,
    pdf_out: Path | None = None,
    ua_tables_dir: Path | None = None,
    ua_extras_dir: Path | None = None,
    strict_quality: bool = True,
) -> dict[str, Any]:
    """單股全模組確定性檔案編譯入口（style='brief' 預設 1 頁精簡決策版；'full' 為完整投委會明細）。"""
    style = str(style or "brief").strip().lower()
    if style not in ("brief", "full"):
        raise ValueError(f"不支援的報告模式 style={style}（僅支援 brief / full）")
    store = store or Store()
    code = str(code).strip()
    if hydrate:
        hydrate_public_gaps(store, [code])

    is_isolated_db = (str(store.path) == ":memory:") or (Path(store.path).resolve() != DEFAULT_DB.resolve())
    empty_ua_ctx = None
    temp_out_ctx = None
    stage_ctx = tempfile.TemporaryDirectory()
    try:
        stage_root = Path(stage_ctx.name)
        eff_ua_tables = ua_tables_dir
        eff_ua_extras = ua_extras_dir
        if (not include_ua) or (is_isolated_db and ua_tables_dir is None):
            empty_ua_ctx = tempfile.TemporaryDirectory()
            eff_ua_tables = Path(empty_ua_ctx.name)
            eff_ua_extras = Path(empty_ua_ctx.name)

        m = market_metrics(store, code)
        card = build_card(
            code,
            store,
            m=m,
            allow_ua=include_ua,
            ua_tables_dir=eff_ua_tables,
            ua_extras_dir=eff_ua_extras,
        )
        dossier = _extract_stock_dossier_from_card(code, store, card=card, m=m)

        final_chart_path: Path | None = None
        staged_chart_path: Path | None = None
        persist_html = False
        if render_html:
            if out_dir is not None:
                target_dir = Path(out_dir)
                persist_html = True
            elif is_isolated_db:
                temp_out_ctx = tempfile.TemporaryDirectory()
                target_dir = Path(temp_out_ctx.name)
            else:
                target_dir = OUT_ROOT
                persist_html = True
            stage_chart_dir = stage_root / "charts"
            stage_chart_dir.mkdir(parents=True, exist_ok=True)
            staged_chart_path = render_standalone_chart_html(
                store, code, out_dir=stage_chart_dir, include_ua=(include_ua and not is_isolated_db)
            )
            final_chart_path = target_dir / staged_chart_path.name

        eff_chart_link = final_chart_path if persist_html else None
        md_text = (
            render_stock_brief_markdown(dossier, chart_path=eff_chart_link)
            if style == "brief"
            else render_stock_dossier_markdown(dossier, chart_path=eff_chart_link)
        )
        pdf_meta = None
        staged_pdf_path: Path | None = None
        if pdf_out is not None:
            staged_pdf_path = stage_root / "staged_stock.pdf"
            pdf_meta = render_dossier_pdf(
                md_text,
                staged_pdf_path,
                title=f"{code} {dossier['name']}｜UAnalyze 6.0 {'一頁核心結論' if style == 'brief' else '單股投委會深度檔案'}",
                subtitle=f"商業模式：{dossier.get('bm_label') or '—'} ｜ 最新收盤：{fmt_num(dossier.get('close'), 2)} 元",
                compact=(style == "brief"),
            )
        q_rep = validate_stock_dossier(
            dossier,
            require_ua=False,
            require_stage_b=hydrate,
            require_chart_html=staged_chart_path if render_html else None,
            require_pdf_path=staged_pdf_path,
            max_pdf_pages=1 if style == "brief" else None,
            md_text=md_text,
        )
        if strict_quality:
            assert_dossier_quality(q_rep, strict_p1=False)

        promote_stock_items: list[tuple[Path, Path]] = []
        if staged_chart_path is not None and final_chart_path is not None and persist_html:
            promote_stock_items.append((staged_chart_path, final_chart_path))
        if staged_pdf_path is not None and pdf_out is not None:
            promote_stock_items.append((staged_pdf_path, Path(pdf_out)))
        _transactional_promote_batch(promote_stock_items)
        if staged_pdf_path is not None and pdf_out is not None and pdf_meta is not None:
            pdf_meta["path"] = str(Path(pdf_out))

        return {
            "ok": True,
            "mode": "stock",
            "style": style,
            "code": code,
            "name": dossier["name"],
            "chart_html": str(final_chart_path) if (final_chart_path and persist_html) else None,
            "pdf_path": str(pdf_out) if pdf_out is not None else None,
            "pdf_meta": pdf_meta,
            "quality_gate": q_rep,
            "dossier": dossier,
            "markdown": md_text,
        }
    finally:
        stage_ctx.cleanup()
        if empty_ua_ctx is not None:
            empty_ua_ctx.cleanup()
        if temp_out_ctx is not None:
            temp_out_ctx.cleanup()


def _solve_greedy_budget(candidates: list[tuple[str, float, float]], target_cash: float) -> dict[str, float]:
    """依排序後之 (code, mv, max_cut_ratio) 貪婪分配縮減比例以精確逼近 target_cash（純確定性算子）。"""
    cuts: dict[str, float] = {}
    rem_need = max(0.0, float(target_cash))
    for code, mv, max_r in candidates:
        if rem_need <= 1e-6 or mv <= 0 or max_r <= 0:
            continue
        cap = mv * min(1.0, max_r)
        take = min(rem_need, cap)
        cuts[code] = round(min(1.0, take / mv), 4)
        rem_need -= take
    return cuts


def compute_conditional_frontier(
    rows: list[dict[str, Any]],
    store: Store,
    *,
    analytics: dict[str, Any] | None = None,
    cash_target_pct: float = 20.0,
) -> list[dict[str, Any]]:
    """通用確定性多目標條件式有效前緣算子：對任意投資組合與目標現金比例算出 5 組正交風險／基本面權衡解集。"""
    total_mv = sum(max(0.0, float(r.get("mv") or 0.0)) for r in rows) or 1.0
    raw_ct = float(cash_target_pct)
    if not math.isfinite(raw_ct):
        raise ValueError("cash_target_pct 必須為有限數值")
    eff_cash_target = max(0.0, min(95.0, raw_ct))
    target_cash = total_mv * eff_cash_target / 100.0

    elig = [r for r in rows if r.get("code") and r.get("market") in ("sii", "otc")]
    ret_maps: dict[str, dict[str, float]] = {}
    for r in elig:
        c = r["code"]
        px = store.unified_prices(c, 260, include_crash_prices=False)
        if len(px) < 40:
            continue
        try:
            ev_f = load_ev_factors(store, c)
        except Exception:
            ev_f = {}
        rm = {
            d: float(rt)
            for d, rt in adjusted_daily_returns(px, ev_f)
            if rt is not None and math.isfinite(float(rt))
        }
        if len(rm) >= 35:
            ret_maps[c] = rm

    common_dates = sorted(set.intersection(*(set(m.keys()) for m in ret_maps.values()))) if ret_maps else []
    if len(common_dates) < 30 and ret_maps:
        # 若有剛掛牌新股導致完全交集過短，取全部有效日期聯集並對缺日補 0.0
        common_dates = sorted(set().union(*(set(m.keys()) for m in ret_maps.values())))[-250:]
    valid_codes = [r["code"] for r in elig if r["code"] in ret_maps]
    R_mat = (
        np.array([[ret_maps[c].get(d, 0.0) for c in valid_codes] for d in common_dates], dtype=float)
        if (common_dates and valid_codes)
        else np.zeros((60, max(1, len(valid_codes))), dtype=float)
    )

    rc_map = {x["code"]: float(x.get("risk_pct") or 0.0) for x in ((analytics or {}).get("risk_contrib") or []) if x.get("code")}
    row_by_key = {(r.get("code") or r["name"]): r for r in rows}

    def eval_plan(label: str, objective: str, cut_ratios: dict[str, float]) -> dict[str, Any]:
        cash_freed = 0.0
        realized_pnl = 0.0
        rem_mv: dict[str, float] = {}
        rem_count = 0
        touched: list[str] = []
        for r in rows:
            k = r.get("code") or r["name"]
            mv = max(0.0, float(r.get("mv") or 0.0))
            pnl = float(r.get("pnl") or 0.0)
            cut = min(1.0, max(0.0, float(cut_ratios.get(k, 0.0))))
            if cut > 0.004 and mv > 0:
                cash_freed += mv * cut
                realized_pnl += pnl * cut
                touched.append(f"{r['name']}({int(round(cut * 100))}%)")
            rem = mv * (1.0 - cut)
            rem_mv[k] = rem
            if rem >= max(1000.0, total_mv * 0.0005):
                rem_count += 1

        cash_pct = cash_freed / total_mv * 100.0
        if valid_codes and len(R_mat) >= 10:
            w_tot = np.array([rem_mv.get(c, 0.0) / total_mv for c in valid_codes], dtype=float)
            port_daily = R_mat @ w_tot
            ann_vol = float(np.std(port_daily, ddof=1) * math.sqrt(252) * 100.0) if len(port_daily) > 1 else 0.0
            q05 = float(np.quantile(port_daily, 0.05))
            tail = port_daily[port_daily <= q05]
            cvar95_pct = float(np.mean(tail) * 100.0) if len(tail) else q05 * 100.0
            eq = np.cumprod(1.0 + port_daily)
            peak = np.maximum.accumulate(eq)
            mdd_pct = float(np.min(eq / peak - 1.0) * 100.0)
            w_sum = float(w_tot.sum())
            if w_sum > 1e-6 and R_mat.shape[1] >= 2:
                w_sub = w_tot / w_sum
                cov = np.cov(R_mat, rowvar=False, ddof=1) * 252.0
                eigvals, eigvecs = np.linalg.eigh(cov)
                eigvals = np.maximum(eigvals, 1e-10)
                v_c = ((eigvecs.T @ w_sub) ** 2) * eigvals
                pk_prob = v_c / max(float(v_c.sum()), 1e-12)
                pk_prob = pk_prob[pk_prob > 1e-12]
                enb = float(math.exp(-np.sum(pk_prob * np.log(pk_prob))))
            else:
                enb = 1.0 if w_sum > 1e-6 else 0.0
        else:
            ann_vol = cvar95_pct = mdd_pct = enb = 0.0

        cvar95_w = abs(cvar95_pct / 100.0 * total_mv) / 10000.0
        w_cagr_num = w_cagr_den = w_roic_num = w_roic_den = 0.0
        for k, rem in rem_mv.items():
            if rem <= 0 or k not in row_by_key:
                continue
            cd = row_by_key[k].get("card") or {}
            um = cd.get("ua_market") or {}
            fm = cd.get("fin_market") or {}
            cg = um.get("eps_growth_cagr_est") if um.get("eps_growth_cagr_est") is not None else (cd.get("dcf") or {}).get("consensus_cagr")
            if cg is not None:
                w_cagr_num += rem * float(cg)
                w_cagr_den += rem
            roic = fm.get("roic_approx_pct")
            if roic is not None:
                w_roic_num += rem * float(roic)
                w_roic_den += rem

        return {
            "label": label,
            "objective": objective,
            "cash_pct": round(cash_pct, 1),
            "cash_w": round(cash_freed / 10000.0, 1),
            "realized_pnl_w": round(realized_pnl / 10000.0, 1),
            "ann_vol_pct": round(ann_vol, 1),
            "mdd_1y_pct": round(mdd_pct, 1),
            "cvar95_pct": round(cvar95_pct, 2),
            "cvar95_w": round(cvar95_w, 1),
            "enb": round(enb, 2),
            "rem_count": rem_count,
            "weighted_ua_cagr_pct": round(w_cagr_num / w_cagr_den, 1) if w_cagr_den > 0 else None,
            "weighted_roic_pct": round(w_roic_num / w_roic_den, 1) if w_roic_den > 0 else None,
            "rule_scope": "、".join(touched[:8]) + (f" 等 {len(touched)} 檔" if len(touched) > 8 else ""),
        }

    alpha = eff_cash_target / 100.0
    p0 = eval_plan("基準 0｜現況滿倉（0% 現金）", "無變動對照基準", {})
    p_pro_rata = eval_plan(
        f"對照 1｜全組合等比例縮減 {eff_cash_target:g}%",
        "無差別線性降倉（不改變內部風險集中結構）",
        {(r.get("code") or r["name"]): alpha for r in rows},
    )

    # 目標函數 A：按邊際風險貢獻密度（risk_pct / weight）與風險總貢獻排序，優先壓低前段高波風險源（單檔上限 65%，不足放寬至 100%）
    risk_ranked = sorted(
        rows,
        key=lambda r: (
            rc_map.get(r.get("code") or "", 0.0),
            rc_map.get(r.get("code") or "", 0.0) / max(0.1, float(r.get("weight") or 0.1)),
        ),
        reverse=True,
    )
    cuts_a = _solve_greedy_budget(
        [(r.get("code") or r["name"], float(r.get("mv") or 0.0), 0.60) for r in risk_ranked],
        target_cash,
    )
    if sum(float(row_by_key[k]["mv"]) * v for k, v in cuts_a.items()) < target_cash * 0.95:
        cuts_a = _solve_greedy_budget(
            [(r.get("code") or r["name"], float(r.get("mv") or 0.0), 1.0) for r in risk_ranked],
            target_cash,
        )
    p_obj_a = eval_plan(
        "目標 A｜極大化降波動與去同源週期共振",
        "依邊際風險貢獻比由高至低收斂前段高波風險源（每檔上限 60%），保留低波動緩衝底座",
        cuts_a,
    )

    # 目標函數 B：依基本面證偽／業外灌水／虧損／零共識／興櫃盲區客觀風險分排序清理
    def _fund_weakness_score(r: dict) -> tuple[float, float]:
        c = str(r.get("code") or "")
        if r.get("market") == "esb":
            return (100.0, float(r.get("mv") or 0.0))
        if not c.isdigit() or c.startswith("00"):
            return (5.0, 0.0)
        cd = r.get("card") or {}
        fm = cd.get("fin_market") or {}
        um = cd.get("ua_market") or {}
        ks_hit_cnt = sum(1 for k in (cd.get("kill_switches") or []) if k.get("hit"))
        sc = float(ks_hit_cnt) * 12.0
        if fm.get("non_op_trap") or ((fm.get("op_margin_q") is not None) and float(fm["op_margin_q"]) <= 0):
            sc += 45.0
        if (cd.get("ttm_eps") is not None) and float(cd["ttm_eps"]) <= 0:
            sc += 35.0
        if (fm.get("f_score") is not None) and int(fm["f_score"]) <= 3:
            sc += 20.0
        cg = um.get("eps_growth_cagr_est")
        if cg is not None and float(cg) <= 0:
            sc += 18.0
        roic = fm.get("roic_approx_pct")
        if roic is not None:
            sc += max(0.0, 12.0 - float(roic))
        return (sc, rc_map.get(c, 0.0))

    fund_ranked = sorted(rows, key=_fund_weakness_score, reverse=True)
    cuts_b = _solve_greedy_budget(
        [(r.get("code") or r["name"], float(r.get("mv") or 0.0), 1.0) for r in fund_ranked],
        target_cash,
    )
    p_obj_b = eval_plan(
        "目標 B｜基本面證偽與資訊盲區優先清理",
        "客觀對齊興櫃盲區、本業虧損／業外灌水、低 F-Score 與證偽觸發標的優先收斂",
        cuts_b,
    )

    # 目標函數 C：零碎部位熵減（先結清權重 < 1.5% 小部位，但不超過目標現金一半）＋ 高波無正預期差部位收斂
    small_rows = sorted([r for r in rows if float(r.get("weight") or 0.0) < 1.5], key=lambda x: float(x.get("mv") or 0.0))
    cuts_c: dict[str, float] = {}
    used_small = 0.0
    for sr in small_rows:
        mv_s = float(sr.get("mv") or 0.0)
        if mv_s <= 0 or used_small + mv_s > target_cash * 0.65:
            continue
        cuts_c[sr.get("code") or sr["name"]] = 1.0
        used_small += mv_s
    rem_c_need = max(0.0, target_cash - used_small)
    barbell_cands = []
    for r in risk_ranked:
        k = r.get("code") or r["name"]
        if k in cuts_c:
            continue
        cd = r.get("card") or {}
        um = cd.get("ua_market") or {}
        dt_b = (((cd.get("dcf_causal") or {}).get("dual_track_dcf") or {}).get("fcf_roic_track") or {}).get("implied_g1_pct")
        cg = um.get("eps_growth_cagr_est")
        # 若具備顯著正向預期差（法人預估高於軌道 B 隱含門檻 >= 15pp），保護不優先砍
        has_strong_pos_gap = (cg is not None and dt_b is not None and (float(cg) - float(dt_b)) >= 15.0)
        if not has_strong_pos_gap:
            barbell_cands.append((k, float(r.get("mv") or 0.0), 0.65))
    if not barbell_cands:
        barbell_cands = [(r.get("code") or r["name"], float(r.get("mv") or 0.0), 0.65) for r in risk_ranked if (r.get("code") or r["name"]) not in cuts_c]
    cuts_c.update(_solve_greedy_budget(barbell_cands, rem_c_need))
    p_obj_c = eval_plan(
        "目標 C｜零碎部位熵減＋高原收斂（保留正預期差核心）",
        "結清 <1.5% 零碎雜訊降低追蹤負擔，同步收斂無正預期差之高波風險源，保留高共識成長與防禦底座",
        cuts_c,
    )

    return [p0, p_pro_rata, p_obj_a, p_obj_b, p_obj_c]


def render_portfolio_hub_html(dash_data: dict[str, Any], top_dossiers: list[dict[str, Any]], frontier: list[dict[str, Any]], *, include_ua: bool = True) -> str:
    """渲染投資組合滿血戰情總控台 HTML（嚴守 omnikit-mobile-web 行動端 WebKit 無橫向溢位與 44px 觸控底線）。"""
    port = dash_data.get("portfolio") or {}
    an = dash_data.get("analytics") or {}
    syn = ((dash_data.get("regime") or {}).get("synthesis") or {})
    mode_badge = "本機軍師滿血版 · 含優分析預估與 Stage B 深剖" if include_ua else "100% 官方公開資料純淨版"

    chart_btns = "".join(
        f'<a class="chip" href="chart_{d["code"]}.html">{d["code"]} {html_lib.escape(d["name"])} · 7圖</a>'
        for d in top_dossiers
    )

    gap_rows = []
    for d in top_dossiers:
        g_s = " / ".join(fmt_num(d[k], 1, "%", True) for k in ("eps_g_2026", "eps_g_2027", "eps_g_2028", "eps_g_2029"))
        gap_b = d.get("gap_vs_b")
        cls_gap = "up" if (gap_b is not None and gap_b >= 8) else ("down" if (gap_b is not None and gap_b <= -8) else "")
        w_val = float(d.get("weight") or 0.0)
        gap_rows.append(
            f"<tr>"
            f"<td><a href='chart_{d['code']}.html'><b>{d['code']} {html_lib.escape(d['name'])}</b></a><div class='sub'>{html_lib.escape(d.get('bm_label') or '')}</div></td>"
            f"<td class='num'>{w_val:.2f}%<div class='sub'>風險 {fmt_num(d.get('risk_contrib_pct'),1,'%')}</div></td>"
            f"<td class='num'>{fmt_num(d.get('close'),1)}<div class='sub'>PE {fmt_num(d.get('pe'),1)}x (P{d['pe_pct'] if d.get('pe_pct') is not None else '—'})</div></td>"
            f"<td class='num mono'>{g_s}</td>"
            f"<td class='num'><b>{fmt_num(d.get('ua_cagr_27_29'),1,'%',True)}</b></td>"
            f"<td class='num'>{fmt_num(d.get('implied_a'),1,'%',True)} / {fmt_num(d.get('implied_b'),1,'%',True)}</td>"
            f"<td class='num {cls_gap}'><b>{fmt_num(gap_b,1,' pp',True)}</b></td>"
            f"<td>{html_lib.escape((d.get('the_crux') or '')[:90])}</td>"
            f"</tr>"
        )

    stageb_rows = []
    for d in top_dossiers:
        c = d["code"]
        inv_s = (d["deep"].get("inventory_section") or {}) if d["deep"].get("ok") else {}
        cap_s = (d["deep"].get("capex_depreciation_section") or {}) if d["deep"].get("ok") else {}
        if _is_financial_model(c, d.get("bm_id"), d.get("industry")):
            stageb_rows.append(
                f"<tr><td><b>{c} {html_lib.escape(d['name'])}</b></td>"
                f"<td colspan='5' class='muted'>金融／租賃資本型商業模式（不適用製造業存貨與合約負債表）｜TTM ROE <b>{fmt_num(d.get('roe'),1,'%')}</b>｜PB <b>{fmt_num(d.get('pb'),2)}x</b>（5Y P{d['pb_pct'] if d.get('pb_pct') is not None else '—'}）</td>"
                f"<td>聚焦淨值比歷史分位、資本適足與配息保護</td></tr>"
            )
        else:
            stageb_rows.append(
                f"<tr>"
                f"<td><a href='chart_{c}.html'><b>{c} {html_lib.escape(d['name'])}</b></a></td>"
                f"<td class='num'>{fmt_num(inv_s.get('inv_qoq_pct'),1,'%',True)} / {fmt_num(inv_s.get('inv_to_sales'),2)}<div class='sub'>DOIH {fmt_num(inv_s.get('doih_days'),0,'天')}</div></td>"
                f"<td class='num'>{fmt_num(inv_s.get('contract_liab_to_rev_pct'),2,'%')}<div class='sub'>QoQ {fmt_num(inv_s.get('cl_qoq_pct'),1,'%',True)}</div></td>"
                f"<td class='num'>{fmt_num(inv_s.get('dso_days'),1,'天')}<div class='sub'>YoY {fmt_num(inv_s.get('receivables_yoy_pct'),1,'%',True)}</div></td>"
                f"<td class='num'>{fmt_num(cap_s.get('capex_to_dep_ratio'),2)}x<div class='sub'>折舊/毛利 {fmt_num(cap_s.get('dep_to_gross_pct'),1,'%')}</div></td>"
                f"<td class='num'>{fmt_num(cap_s.get('fcf_ttm_k'),0)}</td>"
                f"<td>{html_lib.escape(inv_s.get('verdict') or '—')}｜{html_lib.escape(cap_s.get('phase') or '—')}</td>"
                f"</tr>"
            )

    fr_rows = []
    for fp in frontier:
        fr_rows.append(
            f"<tr>"
            f"<td><b>{html_lib.escape(fp['label'])}</b><div class='sub'>{html_lib.escape(fp['objective'])}</div></td>"
            f"<td class='num'><b>{fp['cash_pct']:.1f}%</b> ({fp['cash_w']:.1f}萬)</td>"
            f"<td class='num'>{fp['realized_pnl_w']:+.1f}萬</td>"
            f"<td class='num'><b>{fp['ann_vol_pct']:.1f}%</b></td>"
            f"<td class='num'><b>{fp['cvar95_pct']:.2f}%</b> ({fp['cvar95_w']:.1f}萬)</td>"
            f"<td class='num'>{fp['mdd_1y_pct']:.1f}%</td>"
            f"<td class='num'>{fp['enb']:.2f}</td>"
            f"<td class='num'>{fp['rem_count']} 檔</td>"
            f"<td class='num'>{fmt_num(fp['weighted_ua_cagr_pct'],1,'%',True)} / {fmt_num(fp['weighted_roic_pct'],1,'%')}</td>"
            f"<td>{html_lib.escape(fp['rule_scope'] or '—')}</td>"
            f"</tr>"
        )

    raw_html = f"""<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html_lib.escape(str(dash_data.get('title') or '投資組合'))}｜UAnalyze 6.0 戰情總控台</title>
<style>
  *, *::before, *::after {{ box-sizing: border-box; }}
  html, body {{ margin: 0; padding: 0; max-width: 100%; overflow-x: clip; overscroll-behavior: contain; touch-action: pan-y; -webkit-overflow-scrolling: touch; font-family: system-ui, -apple-system, "Microsoft JhengHei", sans-serif; background: var(--ua-bg, #0b0f17); color: var(--ua-fg, #e5e7eb); line-height: 1.5; }}
  .wrap {{ max-width: 1440px; width: 100%; margin: 0 auto; padding: 20px 16px 56px; }}
  .hero {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 12px; border-bottom: 1px solid rgba(148,163,184,.2); padding-bottom: 14px; margin-bottom: 18px; }}
  .hero-right {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; font-size: 12px; color: #94a3b8; }}
  h1 {{ margin: 6px 0 0; font-size: clamp(18px, 2.4vw, 22px); letter-spacing: .02em; }}
  .badge {{ display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 12px; background: rgba(34,211,238,.14); color: var(--ua-accent, #22d3ee); border: 1px solid rgba(34,211,238,.35); }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 10px; margin-bottom: 18px; }}
  .kpi {{ background: var(--ua-surface, #111827); border: 1px solid rgba(148,163,184,.18); border-radius: 10px; padding: 12px 14px; min-width: 0; }}
  .kpi .lbl {{ font-size: 12px; color: #94a3b8; }}
  .kpi .val {{ font-size: 20px; font-weight: 700; margin-top: 4px; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }}
  .cta-bar {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 22px; align-items: center; }}
  .btn-main {{ min-height: 44px; min-width: 44px; padding: 8px 16px; border-radius: 8px; background: var(--ua-accent, #06b6d4); color: #041016; font-weight: 700; text-decoration: none; font-size: 14px; display: inline-flex; align-items: center; justify-content: center; }}
  .chip {{ min-height: 44px; min-width: 44px; padding: 8px 12px; border-radius: 8px; background: var(--ua-surface, #111827); border: 1px solid rgba(148,163,184,.25); color: inherit; text-decoration: none; font-size: 13px; display: inline-flex; align-items: center; }}
  .chip:hover {{ border-color: var(--ua-accent, #22d3ee); }}
  h2 {{ font-size: 16px; margin: 26px 0 10px; padding-left: 10px; border-left: 3px solid var(--ua-accent, #22d3ee); }}
  .tbl-wrap {{ width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; background: var(--ua-surface, #111827); border: 1px solid rgba(148,163,184,.18); border-radius: 10px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ padding: 9px 11px; border-bottom: 1px solid rgba(148,163,184,.12); vertical-align: top; text-align: left; }}
  th {{ font-size: 12px; color: #94a3b8; background: rgba(15,23,42,.55); white-space: nowrap; }}
  td.num, th.num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
  td a {{ color: var(--ua-accent, #38bdf8); text-decoration: none; }}
  .sub {{ font-size: 11px; color: #94a3b8; margin-top: 2px; }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Consolas, monospace; font-size: 12px; }}
  .up {{ color: var(--ua-up, #ef4444); }}
  .down {{ color: var(--ua-down, #22c55e); }}
  .muted {{ color: #94a3b8; }}
  .disc {{ margin-top: 24px; font-size: 12px; color: #94a3b8; padding: 12px 14px; border: 1px solid rgba(148,163,184,.18); border-radius: 8px; }}
  @media (max-width: 767px) {{
    input, select, textarea {{ font-size: 16px !important; }}
    .wrap {{ padding: 14px 12px 44px; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <div>
      <span class="badge">{html_lib.escape(mode_badge)}</span>
      <h1>{html_lib.escape(str(dash_data.get('title') or '投資組合'))}｜UAnalyze 6.0 戰情總控台</h1>
    </div>
    <div class="hero-right">
      <span>基準日：{html_lib.escape(str(dash_data.get('last_trading_day') or '—'))}</span>
      <span data-ua-os-slot></span>
    </div>
  </div>

  <div class="kpis">
    <div class="kpi"><div class="lbl">組合總市值</div><div class="val">{port.get('total_mv',0):,} 元</div></div>
    <div class="kpi"><div class="lbl">未實現淨損益</div><div class="val">{port.get('total_pnl',0):+,} 元</div></div>
    <div class="kpi"><div class="lbl">PCA 有效獨立押注 (ENB)</div><div class="val">{fmt_num(an.get('effective_bets'),2)} 檔 / {len(dash_data.get('rows') or [])} 檔</div></div>
    <div class="kpi"><div class="lbl">年化波動 / PC1 集中度</div><div class="val">{fmt_num(an.get('port_vol_pct'),1,'%')} / {fmt_num(an.get('pc1_var_pct'),1,'%')}</div></div>
    <div class="kpi"><div class="lbl">大盤五維體制</div><div class="val" style="font-size:15px">{html_lib.escape(str(syn.get('label') or syn.get('regime_label') or '體制監測中'))}</div></div>
  </div>

  <div class="cta-bar">
    <a class="btn-main" href="index.html">開啟 3 模式主儀表板（共振網路圖 ＋ 滑桿調倉沙盒）</a>
    {chart_btns}
  </div>

  <h2>一、預期差定錨總表（法人預估成長曲線 vs 軌道 A/B 反推 DCF 隱含成長）</h2>
  <div class="tbl-wrap">
    <table>
      <thead><tr>
        <th>代號 名稱</th><th class="num">權重 / 風險</th><th class="num">現價 / PE分位</th>
        <th class="num">2026E / 2027E / 2028E / 2029E</th><th class="num">法人複合預估</th>
        <th class="num">軌道A / 軌道B 隱含g</th><th class="num">預期差 (法人−軌B)</th><th>唯一關鍵勝負手 (The Crux)</th>
      </tr></thead>
      <tbody>{''.join(gap_rows)}</tbody>
    </table>
  </div>

  <h2>二、Stage B 三表勾稽與訂單能見度深剖（存貨 × 合約負債 × DSO × CAPEX/折舊 × FCF）</h2>
  <div class="tbl-wrap">
    <table>
      <thead><tr>
        <th>代號 名稱</th><th class="num">存貨QoQ / 存銷比</th><th class="num">合約負債佔比</th>
        <th class="num">應收帳款 DSO</th><th class="num">CAPEX÷折舊</th><th class="num">近四季 FCF(仟元)</th><th>Stage B 結構與擴產時滯判讀</th>
      </tr></thead>
      <tbody>{''.join(stageb_rows)}</tbody>
    </table>
  </div>

  <h2>三、多目標函數 × 條件式現金釋放有效前緣對照表（合規反事實數學試算）</h2>
  <div class="tbl-wrap">
    <table>
      <thead><tr>
        <th>條件式目標函數</th><th class="num">釋放現金</th><th class="num">實現損益緩衝</th>
        <th class="num">年化波動</th><th class="num">單日 95% CVaR</th><th class="num">近1年 MDD</th>
        <th class="num">有效押注 ENB</th><th class="num">剩餘檔數</th><th class="num">加權預估CAGR / ROIC</th><th>客觀規則觸及範圍</th>
      </tr></thead>
      <tbody>{''.join(fr_rows)}</tbody>
    </table>
  </div>

  <div class="disc">※ 客觀免責聲明：本工作檯由確定性程式整合官方公開申報資料與選配本機訂閱資料，所有指標與條件式有效前緣試算均不構成任何個別證券之買進、賣出、部位增減指示或單一價位預測；實際投資決策應由投資人獨立評估並承擔風險。</div>
</div>
</body>
</html>"""
    return inject_os_ui(raw_html)


def render_portfolio_brief_markdown(
    dash_data: dict[str, Any],
    top_dossiers: list[dict[str, Any]],
    frontier: list[dict[str, Any]],
    us_snap: dict[str, Any],
    *,
    cash_target_pct: float = 20.0,
    include_ua: bool = True,
) -> str:
    """1 頁 A4 橫式高信噪比精簡重點報告：後端跑滿全 8 大 UAnalyze 引擎，前端只印決策核心結論。"""
    reg = dash_data.get("regime") or {}
    assert_regime_schema(reg)
    syn = reg.get("synthesis") or {}
    dims = reg.get("dimensions") or {}
    b2 = (dims.get("2_breadth_regime") or {}).get("breadth") or {}
    tr6 = dims.get("6_trend_hysteresis") or {}
    an = dash_data.get("analytics") or {}
    port = dash_data.get("portfolio") or {}
    rows_all = dash_data.get("rows") or []

    # 3 句話核心結論（全確定性彙整，零買賣喊單）
    rc_list = an.get("risk_contrib") or []
    top3_rc = rc_list[:3]
    top3_rc_sum = sum(float(x.get("risk_pct") or 0.0) for x in top3_rc)
    top3_rc_names = "＋".join(f"{x['code']}{x['name']}({float(x.get('risk_pct') or 0):.0f}%)" for x in top3_rc)

    red_flags: list[str] = []
    pos_anchors: list[str] = []
    for d in top_dossiers:
        tag_reasons: list[str] = []
        ks_cnt = sum(1 for k in d["kill_switches"] if k.get("hit"))
        if d.get("non_op_trap") or (d.get("om_q") is not None and float(d["om_q"]) <= 0):
            tag_reasons.append("本業弱/業外高")
        if d.get("bm_id") == "commodity_cyclical" and d.get("pe") is not None and float(d["pe"]) <= 10.0 and (d.get("ua_cagr_27_29") is not None and float(d["ua_cagr_27_29"]) <= 2.0):
            tag_reasons.append(f"循環低PE高峰(估{fmt_num(d.get('ua_cagr_27_29'),0,'%',True)})")
        if ks_cnt >= 2:
            tag_reasons.append(f"證偽觸發{ks_cnt}項")
        pl = (d.get("gov") or {}).get("pledge") or {}
        if pl.get("max_pledge_pct") is not None and float(pl["max_pledge_pct"]) >= 60.0:
            tag_reasons.append(f"高設質{float(pl['max_pledge_pct']):.0f}%")
        if tag_reasons:
            red_flags.append(f"**{d['code']}{d['name']}**（{'、'.join(tag_reasons[:2])}）")
        if d.get("gap_vs_b") is not None and float(d["gap_vs_b"]) >= 15.0:
            pos_anchors.append(f"**{d['code']}{d['name']}**（正預期差 `{float(d['gap_vs_b']):+.0f}pp`）")
        elif _is_financial_model(d["code"], d.get("bm_id"), d.get("industry")) and float(d.get("risk_contrib_pct") or 99) < float(d.get("weight") or 0):
            pos_anchors.append(f"**{d['code']}{d['name']}**（低波防禦 PB `{fmt_num(d.get('pb'),2)}x`）")

    reg_lbl = syn.get("regime_label") or syn.get("label") or "監測中"
    ma60_v = fmt_num(b2.get("above_ma60_pct"), 1, "%")
    stress_v = fmt_num(syn.get("stress_score"), 1)
    csp_sum = us_snap.get("csp_summary") or {}
    csp_note = f"美股四大CSP CAPEX YoY `{fmt_num(csp_sum.get('yoy_pct'),0,'%',True)}`" if csp_sum.get("yoy_pct") is not None else ""

    L = [
        f"# {dash_data.get('title') or '投資組合'}｜一頁核心結論簡報",
        "",
        "## 一、3 句話核心結論（全 8 大引擎濃縮）",
        f"- **風險高度集中**：表面 `{len(rows_all)}` 檔，PCA 有效獨立押注僅 **`{fmt_num(an.get('effective_bets'),2)} 檔`**（年化波動 `{fmt_num(an.get('port_vol_pct'),1,'%')}`）；前 3 檔波動源 {top3_rc_names or '—'} 吃掉 **`{top3_rc_sum:.1f}%`** 總風險。大盤處 `{reg_lbl}`（壓力 `{stress_v}/100`、站季線 `{ma60_v}`、趨勢 `{tr6.get('state_label') or '—'}`）。",
        "- **紅黃燈重點警戒**：" + ("；".join(red_flags[:5]) if red_flags else "核心重倉未觸發多項基本面警戒") + "。",
        "- **正預期差／低波底座**：" + ("；".join(pos_anchors[:4]) if pos_anchors else "以公開財報三率與現金緩衝為主") + (f"（{csp_note}）。" if csp_note else "。"),
        "",
        "## 二、核心重倉一頁總覽（預期差 × Stage B × 四象限 × 13 年事件勝率 × 勝負手）",
        "",
        "| 代號 名稱 (權重/風險) | 現價 (PE) / 預期差 Gap | Stage B 先行與設質 | 同業四象限 (份額消長) | 13年事件 60日勝率 | 核心勝負手 / 證偽燈號 |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]

    for d in top_dossiers:
        c = d["code"]
        inv_s = (d["deep"].get("inventory_section") or {}) if d["deep"].get("ok") else {}
        cap_s = (d["deep"].get("capex_depreciation_section") or {}) if d["deep"].get("ok") else {}
        pl = (d.get("gov") or {}).get("pledge") or {}
        pl_short = f"設質{float(pl['max_pledge_pct']):.0f}%" if pl.get("max_pledge_pct") is not None and float(pl["max_pledge_pct"]) >= 30.0 else ""

        if _is_financial_model(c, d.get("bm_id"), d.get("industry")):
            sb_cell = f"金融資本｜PB `{fmt_num(d.get('pb'),2)}x`(P{d['pb_pct'] if d.get('pb_pct') is not None else '—'}) ROE `{fmt_num(d.get('roe'),1,'%')}`"
        else:
            fcf_v = cap_s.get("fcf_ttm_k")
            fcf_s = "FCF負" if (fcf_v is not None and float(fcf_v) < 0) else ("FCF正" if fcf_v is not None else "—")
            sb_cell = f"存銷`{fmt_num(inv_s.get('inv_to_sales'),2)}` 合負`{fmt_num(inv_s.get('contract_liab_to_rev_pct'),1,'%')}` {fcf_s}"
        if pl_short:
            sb_cell += f" ⚠{pl_short}"

        pk = d["peers"] or {}
        if pk.get("ok"):
            assert_peers_schema(pk)
            me = next((x for x in pk["rows"] if x["code"] == c), {})
            q_raw = str(me.get("quadrant_label") or me.get("positioning") or "—")
            q_short = q_raw.split("(")[0].strip()
            pk_cell = f"{q_short} (`{fmt_num(me.get('share_delta_pp'),1,'pp',True)}`)"
        else:
            pk_cell = "—"

        ev_sum = _event_study_summary(d)
        ev_cell = ev_sum["short_str"]

        gap_b = d.get("gap_vs_b")
        if gap_b is not None:
            val_cell = f"{fmt_num(d.get('close'),1)} (`{fmt_num(d.get('pe'),1)}x`)｜估`{fmt_num(d.get('ua_cagr_27_29'),0,'%',True)}` Gap **`{gap_b:+.0f}pp`**"
        else:
            val_cell = f"{fmt_num(d.get('close'),1)} (`{fmt_num(d.get('pe'),1)}x`)｜估`{fmt_num(d.get('ua_cagr_27_29'),0,'%',True)}` 軌A`{fmt_num(d.get('implied_a'),0,'%',True)}`"

        ks_hits = [k["name"] for k in d["kill_switches"] if k.get("hit")]
        crux_raw = str((d.get("debate") or {}).get("the_crux") or _pricing_verdict(d))
        crux_tag = re.match(r"【[^】]+】", crux_raw)
        tag_s = crux_tag.group(0) if crux_tag else ""
        short_v = _pricing_verdict_short(d)
        if ks_hits:
            crux_cell = f"🔴{','.join(ks_hits[:2])}｜{short_v}"
        else:
            crux_cell = f"🟢{tag_s}{short_v}"

        L.append(
            f"| **{c} {d['name']}** ({float(d.get('weight') or 0):.1f}%/{fmt_num(d.get('risk_contrib_pct'),0,'%')}) | "
            f"{val_cell} | {sb_cell} | {pk_cell} | `{ev_cell}` | {crux_cell} |"
        )

    L += [
        "",
        f"## 三、{cash_target_pct:g}% 現金釋放條件式有效前緣對照（客觀數學試算）",
        "",
        "| 條件式目標方案 | 現金 (實現損益) | 年化波動 | 單日 95% CVaR | 剩餘檔數 (ENB) | 客觀規則觸及範圍 |",
        "| :--- | ---: | ---: | ---: | ---: | :--- |",
    ]
    for fp in frontier:
        scope_s = str(fp["rule_scope"] or "無變動")
        if len(scope_s) > 48:
            scope_s = scope_s[:47] + "…"
        L.append(
            f"| **{fp['label']}** | **`{fp['cash_pct']:.0f}%`** (`{fp['realized_pnl_w']:+.0f}萬`) | "
            f"**`{fp['ann_vol_pct']:.1f}%`** | **`{fp['cvar95_pct']:.2f}%`** (`{fp['cvar95_w']:.0f}萬`) | "
            f"{fp['rem_count']} 檔 (`{fp['enb']:.2f}`) | {scope_s} |"
        )

    L += [
        "",
        f"※ 客觀免責聲明：本 1 頁簡報由 UAnalyze 6.0 確定性引擎彙整官方公開財報{'與本機訂閱預估層（僅供自用）' if include_ua else '（純公開版）'}自動產出，不構成任何個別證券之買賣推介或操作指示；完整 8 頁明細可由 `--style full` 產出。",
    ]
    return "\n".join(L)


def render_portfolio_dossier_markdown(
    dash_data: dict[str, Any],
    top_dossiers: list[dict[str, Any]],
    frontier: list[dict[str, Any]],
    us_snap: dict[str, Any],
    *,
    dash_dir: Path | None = None,
    cash_target_pct: float = 20.0,
    include_ua: bool = True,
) -> str:
    """將投資組合全模組 Dossier 渲染為買方投委會級深度 Markdown 報告（所有鍵名經顯式契約驗證）。"""
    reg = dash_data.get("regime") or {}
    assert_regime_schema(reg)
    syn = reg.get("synthesis") or {}
    dims = reg.get("dimensions") or {}
    b2 = (dims.get("2_breadth_regime") or {}).get("breadth") or {}
    tr6 = dims.get("6_trend_hysteresis") or {}
    an = dash_data.get("analytics") or {}
    port = dash_data.get("portfolio") or {}
    tier_note = "本機自用滿血版（含優分析預估層，請勿直接對外散布）" if include_ua else "100% 官方公開資料純淨版"

    L = [
        f"# {dash_data.get('title') or '投資組合'}｜UAnalyze 6.0 滿血機構級投委會深度報告",
        "",
        "> **資料分級與全模組確定性覆蓋聲明**",
        f"> - **基準交易日**：`{dash_data.get('last_trading_day') or '—'}`｜**總市值**：`{port.get('total_mv', 0):,} 元`（共 `{len(dash_data.get('rows') or [])}` 檔）｜**帳面未實現淨損益**：`{port.get('total_pnl', 0):+,} 元`",
        f"> - **版本權限**：{tier_note}",
    ]
    if dash_dir is not None:
        L += [
            f"- **3 模式切換主儀表板（含共振網路圖＋滑桿調倉沙盒）**：[index.html](file:///{(dash_dir / 'index.html').resolve().as_posix()})",
            f"- **戰情總控台（一頁總覽預期差＋Stage B＋有效前緣）**：[hub.html](file:///{(dash_dir / 'hub.html').resolve().as_posix()})",
        ]

    reg_lbl = syn.get("regime_label") or syn.get("label") or "監測中"
    stress_v = fmt_num(syn.get("stress_score"), 1, " / 100")
    ma60_v = fmt_num(b2.get("above_ma60_pct"), 1, "%")
    trend_lbl = tr6.get("state_label") or "—"
    risk_lvl = tr6.get("risk_level") or "—"

    L += [
        "",
        "## 一、宏觀五維體制與組合共振 X 光",
        f"- **大盤五維體制**：`{reg_lbl}`｜**長期趨勢燈號**：`{trend_lbl}`（風險等級：`{risk_lvl}`）｜**綜合壓力分數**：`{stress_v}`｜**全市場站上季線比例**：`{ma60_v}`",
        f"- **組合風險結構**：**PCA 有效獨立押注數（ENB）**：`{fmt_num(an.get('effective_bets'), 2)} 檔`｜**PC1 解釋變異比**：`{fmt_num(an.get('pc1_var_pct'), 1, '%')}`｜**組合年化波動**：`{fmt_num(an.get('port_vol_pct'), 1, '%')}`｜**平均兩兩相關**：`{fmt_num(an.get('avg_corr'), 3)}`",
    ]
    edges = (an.get("edges") or [])[:6]
    if edges:
        L += [
            "",
            "| 高共振股票對（近 2 年還原日報酬） | 全期相關係數 | A 大跌 <= -2% 時 B 平均單日表現 | 同步下跌機率 | 共同交易日 |",
            "| :--- | ---: | ---: | ---: | ---: |",
        ]
        for e in edges:
            L.append(
                f"| **{e['code_a']} {e['a']} × {e['code_b']} {e['b']}** | `{e['corr']:+.2f}` | "
                f"`{fmt_num(e.get('tail_drop_pct'), 2, '%', True)}` | `{fmt_num(e.get('co_drop_prob'), 0, '%')}` | {e['days']} 日 |"
            )

    L += [
        "",
        "## 二、預期差定錨總表（法人預估成長 vs 雙軌反推 DCF）",
        "",
        "| 代號 名稱 | 權重 / 風險貢獻 | 現價 (PE / 5Y分位) | 2026E / 2027E / 2028E / 2029E | 法人複合預估 | 軌道 A / 軌道 B 隱含 g | 預期差 Gap (法人−軌B) | 定價結構客觀判讀 |",
        "| :--- | ---: | ---: | :--- | ---: | ---: | ---: | :--- |",
    ]
    for d in top_dossiers:
        g_s = " / ".join(fmt_num(d[k], 1, "%", True) for k in ("eps_g_2026", "eps_g_2027", "eps_g_2028", "eps_g_2029"))
        pe_s = f"{fmt_num(d.get('close'),1)} ({fmt_num(d.get('pe'),1)}x / P{d['pe_pct']})" if d.get("pe_pct") is not None else f"{fmt_num(d.get('close'),1)} ({fmt_num(d.get('pe'),1)}x)"
        L.append(
            f"| **{d['code']} {d['name']}** | {float(d.get('weight') or 0):.1f}% / {fmt_num(d.get('risk_contrib_pct'),1,'%')} | "
            f"{pe_s} | `{g_s}` | **`{fmt_num(d.get('ua_cagr_27_29'),1,'%',True)}`** | "
            f"`{fmt_num(d.get('implied_a'),1,'%',True)} / {fmt_num(d.get('implied_b'),1,'%',True)}` | **`{fmt_num(d.get('gap_vs_b'),1,'pp',True)}`** | {_pricing_verdict(d)} |"
        )

    L += [
        "",
        "## 三、Stage B 三表勾稽與訂單能見度深剖",
        "",
        "| 代號 名稱 | 存貨 QoQ / 存銷比 (DOIH) | 合約負債佔營收 (QoQ) | 應收 DSO | CAPEX÷折舊 (折舊/毛利) | 近四季 FCF (仟元) | 訂單粗篩 & 董監最高設質 | Stage B 結構判讀 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | :--- | :--- |",
    ]
    for d in top_dossiers:
        c = d["code"]
        inv_s = (d["deep"].get("inventory_section") or {}) if d["deep"].get("ok") else {}
        cap_s = (d["deep"].get("capex_depreciation_section") or {}) if d["deep"].get("ok") else {}
        gov = d.get("gov") or {}
        pl = gov.get("pledge") or {}
        pl_s = f"設質 {fmt_num(pl.get('max_pledge_pct'), 1, '%')}（{gov.get('pledge_flag') or '—'}）" if pl.get("max_pledge_pct") is not None else "設質 —"
        ov = d.get("ua_ov") or {}
        ov_s = f"營收{ov.get('rev_trend')}・存銷比{ov.get('inv_sales_trend')}｜{pl_s}" if ov.get("rev_trend") else pl_s
        if _is_financial_model(c, d.get("bm_id"), d.get("industry")):
            L.append(
                f"| **{c} {d['name']}** | 金融／租賃不適用 | 不適用 | 不適用 | ROE `{fmt_num(d.get('roe'),1,'%')}` | 金融口徑異於製造業 | PB `{fmt_num(d.get('pb'),2)}x`（5Y P{d['pb_pct'] if d.get('pb_pct') is not None else '—'}）｜{pl_s} | 聚焦淨值比歷史分位、利差、延滯率與資本適足 |"
            )
        else:
            L.append(
                f"| **{c} {d['name']}** | `{fmt_num(inv_s.get('inv_qoq_pct'),1,'%',True)}` / `{fmt_num(inv_s.get('inv_to_sales'),2)}` ({fmt_num(inv_s.get('doih_days'),0,'天')}) | "
                f"`{fmt_num(inv_s.get('contract_liab_to_rev_pct'),2,'%')}` (`{fmt_num(inv_s.get('cl_qoq_pct'),1,'%',True)}`) | "
                f"`{fmt_num(inv_s.get('dso_days'),1,'天')}` | `{fmt_num(cap_s.get('capex_to_dep_ratio'),2)}x` (`{fmt_num(cap_s.get('dep_to_gross_pct'),1,'%')}`) | "
                f"`{fmt_num(cap_s.get('fcf_ttm_k'),0)}` | {ov_s} | {inv_s.get('verdict') or '—'}；{cap_s.get('phase') or '—'} |"
            )

    csp_sum = us_snap.get("csp_summary") or {}
    L += [
        "",
        "## 四、細分供應鏈橫向市占 PK 與美股 SEC EDGAR 客戶錨點",
        f"- **美股雲端資本支出錨點**：四大 CSP 單季合計 CAPEX `{fmt_num(csp_sum.get('latest_capex_sum_usd_bn'),2)}` 十億美元（YoY `{fmt_num(csp_sum.get('yoy_pct'),1,'%',True)}`｜{csp_sum.get('regime') or '—'}）",
        "",
        "| 重倉標的 | 對標供應鏈 / 同業池 | 池內營收份額 (YoY 消長) | 毛利率 vs 池中位 | 四象限定位（角色定位） | 供應鏈重點與美股客戶訊號 |",
        "| :--- | :--- | ---: | ---: | :--- | :--- |",
    ]
    for d in top_dossiers:
        pk = d["peers"] or {}
        if not pk.get("ok"):
            continue
        me = next((x for x in (pk.get("rows") or []) if x["code"] == d["code"]), {})
        med = pk.get("medians") or {}
        q_lbl = me.get("quadrant_label") or me.get("positioning") or "—"
        if me.get("quadrant_label") and me.get("positioning"):
            q_lbl = f"{me['quadrant_label']}（{me['positioning']}）"
        us_txt = ""
        if d.get("us_anchor") and d["us_anchor"].get("linked_customers"):
            us_txt = "美股錨點：" + "、".join(
                f"{u['ticker']}({u['latest_fiscal_label']} 營收YoY {fmt_num(u.get('rev_yoy_pct'),1,'%',True)})"
                for u in d["us_anchor"]["linked_customers"][:3]
            ) + "。"
        hl = _sanitize_doc_text(us_txt + "；".join((pk.get("highlights") or [])[:2]))
        L.append(
            f"| **{d['code']} {d['name']}** | {pk.get('title')} ({pk.get('peer_count')}家) | "
            f"`{fmt_num(me.get('share_now_pct'),2,'%')}` (`{fmt_num(me.get('share_delta_pp'),2,'pp',True)}`) | "
            f"`{fmt_num(me.get('gross_margin_q'),1,'%')}` vs `{fmt_num(med.get('gross_margin_q'),1,'%')}` | {q_lbl} | {hl} |"
        )

    L += [
        "",
        "## 五、13 年無前視歷史事件勝率與四宮格",
        "",
        "| 代號 名稱 | 當前觸發之客觀訊號 | 當前『營收×營益率』象限 (樣本數) | 該象限 60 日勝率 | 該象限 60 日平均報酬 | 歷史『營收 YoY>=20%』60 日勝率 (超額 0050) |",
        "| :--- | :--- | :--- | ---: | ---: | :--- |",
    ]
    for d in top_dossiers:
        ev_sum = _event_study_summary(d)
        if not ev_sum["ready"]:
            L.append(f"| **{d['code']} {d['name']}** | 資料不足 | — | — | — | — |")
            continue
        L.append(
            f"| **{d['code']} {d['name']}** | {ev_sum['active_labels']} | {ev_sum['q_label']} | "
            f"`{fmt_num(ev_sum['q_win60'],1,'%')}` | **`{fmt_num(ev_sum['q_ret60'],2,'%',True)}`** | {ev_sum['rev20_str']} |"
        )

    L += ["", "## 六、反討好紅藍軍交鋒與唯一關鍵勝負手（The Crux）", ""]
    for d in top_dossiers:
        deb = d["debate"] or {}
        ks_hits = [k for k in d["kill_switches"] if k.get("hit")]
        fb_line = ""
        if d.get("football_bars"):
            fb_line = " ｜ ".join(
                f"{b['label']} `{fmt_num(b.get('low'),1)}~{fmt_num(b.get('high'),1)}`(中位 `{fmt_num(b.get('mid'),1)}`)"
                for b in d["football_bars"][:4]
            )
        L += [
            f"### {d['code']} {d['name']}（權重 `{float(d.get('weight') or 0):.2f}%`｜林區：`{d.get('lynch_class')}`｜本體論：`{d.get('bm_label')}`）",
            f"- **唯一關鍵勝負手（The Crux）**：{deb.get('the_crux') or '—'}",
        ]
        if fb_line:
            L.append(f"- **估值足球場客觀區間（現價 `{fmt_num(d.get('close'),1)}` 元）**：{fb_line}")
        L += [
            "- **多方硬數據**：" + "；".join(f"`[{b.get('id')}]` {b['point']}" for b in (deb.get("bull_case") or [])[:3]),
            "- **空方硬數據反證**：" + "；".join(f"`[{b.get('id')}]` {b['point']}" for b in (deb.get("bear_case") or [])[:3]),
            f"- **證偽警戒線（已觸發 `{len(ks_hits)}/{len(d['kill_switches'])}` 項）**："
            + ("；".join(f"**【已觸發】{k['name']}**（{k['current']}）" for k in ks_hits) if ks_hits else "零觸發") + "。",
            "",
        ]

    L += [
        f"## 七、多目標函數 × {cash_target_pct:g}% 現金釋放條件式有效前緣對照表",
        "",
        "| 條件式目標函數方案 | 釋放現金比例 (金額) | 實現淨損益緩衝 | 組合年化波動 | 單日 95% CVaR | 近 1 年 MDD | 有效押注 ENB | 剩餘檔數 | 客觀規則觸及範圍 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for fp in frontier:
        L.append(
            f"| **{fp['label']}** | **`{fp['cash_pct']:.1f}%`** (`{fp['cash_w']:.1f}萬`) | `{fp['realized_pnl_w']:+.1f}萬` | "
            f"**`{fp['ann_vol_pct']:.1f}%`** | **`{fp['cvar95_pct']:.2f}%`** (`{fp['cvar95_w']:.1f}萬`) | `{fp['mdd_1y_pct']:.1f}%` | "
            f"`{fp['enb']:.2f}` | {fp['rem_count']} 檔 | {fp['rule_scope'] or '無變動'} |"
        )

    L += [
        "",
        "※ 客觀免責聲明：本報告所有數據、風險歸因、雙軌反推 DCF、歷史事件勝率與條件式有效前緣試算均由確定性程式依官方公開申報資料與選配本機訂閱資料自動運算產出，旨在提供客觀風險結構與假設檢驗參考，絕不構成任何個別證券之買進、賣出、部位增減指示或單一價位預測；所有資產配置與投資決策應由投資人自行獨立評估並承擔風險。",
    ]
    return "\n".join(L)


def compile_portfolio_dossier(
    *,
    holdings_csv: Path | None = None,
    csv_text: str | None = None,
    portfolio_name: str | None = None,
    cash_target_pct: float = 20.0,
    top_n: int = 10,
    store: Store | None = None,
    include_ua: bool = True,
    hydrate: bool = False,
    render_html: bool = True,
    style: str = "brief",
    out_dir: Path | None = None,
    report_out: Path | None = None,
    pdf_out: Path | None = None,
    ua_dir: Path | None = None,
    strict_quality: bool = True,
) -> dict[str, Any]:
    """任意投資組合全模組確定性檔案編譯入口（style='brief' 預設 1 頁精簡重點；'full' 為完整投委會明細）。"""
    style = str(style or "brief").strip().lower()
    if style not in ("brief", "full"):
        raise ValueError(f"不支援的報告模式 style={style}（僅支援 brief / full）")
    store = store or Store()

    # 解析輸入組合來源
    tmp_csv_ctx = None
    if csv_text:
        slug = _sanitize_slug(portfolio_name, "custom")
        tmp_csv_ctx = tempfile.TemporaryDirectory()
        csv_p = Path(tmp_csv_ctx.name) / f"holdings-{slug}.csv"
        csv_p.write_text(csv_text, encoding="utf-8")
    elif holdings_csv is not None:
        csv_p = Path(holdings_csv)
        slug = _sanitize_slug(portfolio_name or csv_p.stem, "custom")
    elif portfolio_name:
        slug = _sanitize_slug(portfolio_name, "custom")
        lp_map = dict(local_portfolios())
        if slug in lp_map:
            csv_p = lp_map[slug]
        else:
            raise FileNotFoundError(f"在 private/portfolios_local/ 找不到組合：{slug}")
    else:
        csv_p = latest_holdings_csv()
        slug = _sanitize_slug(portfolio_name, "main")

    try:
        hs_preview = parse_holdings_csv_text(csv_p.read_text(encoding="utf-8-sig"))
        if not hs_preview:
            raise ValueError(f"庫存 CSV 無有效持股列：{csv_p.name}")
        raw_ct = float(cash_target_pct)
        if not math.isfinite(raw_ct):
            raise ValueError("cash_target_pct 必須為有限數值")
        eff_cash_target = max(0.0, min(95.0, raw_ct))
        from .portfolio import resolve_codes
        resolve_codes(hs_preview, store.names())
        all_codes = [h.code for h in hs_preview if h.code]
        if hydrate and all_codes:
            hydrate_public_gaps(store, all_codes)

        # 決定輸出與隔離目錄；所有產物一律先寫入 stage_ctx 暫存區，通過品質閘門後才原子發佈至正式路徑
        is_isolated_db = (str(store.path) == ":memory:") or (Path(store.path).resolve() != DEFAULT_DB.resolve())
        temp_out_ctx = None
        persist_dash = False
        if out_dir is not None:
            final_dash_dir = Path(out_dir)
            persist_dash = render_html
        elif (not render_html) or is_isolated_db:
            temp_out_ctx = tempfile.TemporaryDirectory()
            final_dash_dir = Path(temp_out_ctx.name) / slug
            persist_dash = render_html
        else:
            final_dash_dir = (OUT_ROOT / slug) if slug != "main" else (OUT_ROOT / "dossier_main")
            persist_dash = True

        stage_ctx = tempfile.TemporaryDirectory()
        stage_root = Path(stage_ctx.name)
        stage_dash_dir = stage_root / "dash"

        empty_ua_ctx = None
        if not include_ua:
            empty_ua_ctx = tempfile.TemporaryDirectory()
            eff_ua_dir = Path(empty_ua_ctx.name)
        elif ua_dir is not None:
            eff_ua_dir = Path(ua_dir)
        elif is_isolated_db:
            empty_ua_ctx = tempfile.TemporaryDirectory()
            eff_ua_dir = Path(empty_ua_ctx.name)
        else:
            eff_ua_dir = build_mod.UA_DIR

        try:
            # 預先依最新收盤價估算前 N 大重倉代號，讓 build_mod.build 單次完成含 7 圖導覽列（避免雙倍耗時）
            est_sii_otc: list[tuple[float, str]] = []
            for h in hs_preview:
                if h.code and h.market in ("sii", "otc") and str(h.code).isdigit() and not str(h.code).startswith("00"):
                    last_px = store.unified_prices(h.code, 1, include_crash_prices=False)
                    c_px = float(last_px[-1]["close"]) if (last_px and last_px[-1].get("close")) else None
                    est_sii_otc.append((h.market_value(c_px), h.code))
            est_sii_otc.sort(key=lambda x: -x[0])
            est_top_codes = [c for _, c in est_sii_otc[: max(1, int(top_n))]]

            nav_init = [{"name": "戰情總控台 (Hub)", "href": "hub.html"}] + (
                [{"name": f"{c} 七圖", "href": f"chart_{c}.html"} for c in est_top_codes] if render_html else []
            )
            prior_state_bytes: bytes | None = None
            prior_state_file = final_dash_dir / "state.json"
            if prior_state_file.is_file():
                prior_state_bytes = prior_state_file.read_bytes()
                stage_dash_dir.mkdir(parents=True, exist_ok=True)
                (stage_dash_dir / "state.json").write_bytes(prior_state_bytes)

            dash_raw = build_mod.build(
                store=store,
                out=stage_dash_dir,
                ua_dir=eff_ua_dir,
                holdings_csv=csv_p,
                title=f"{slug} 持股總表",
                nav=nav_init,
                with_cards=True,
            )

            rows = dash_raw.get("rows") or []
            sii_otc_ord = [
                r for r in rows
                if r.get("code") and r.get("market") in ("sii", "otc")
                and str(r["code"]).isdigit() and not str(r["code"]).startswith("00")
            ]
            top_rows = sii_otc_ord[: max(1, int(top_n))]
            top_codes = [r["code"] for r in top_rows]

            # 若實際權重排序與預估有差異，才補刷一次導覽列以確保 100% 精準對齊（並還原暫存 state.json 防二次建構吃掉新營收警示）
            if render_html and top_codes and top_codes != est_top_codes:
                if prior_state_bytes is not None:
                    (stage_dash_dir / "state.json").write_bytes(prior_state_bytes)
                else:
                    (stage_dash_dir / "state.json").unlink(missing_ok=True)
                nav_full = [{"name": "戰情總控台 (Hub)", "href": "hub.html"}] + [
                    {"name": f"{c} 七圖", "href": f"chart_{c}.html"} for c in top_codes
                ]
                dash_raw = build_mod.build(
                    store=store,
                    out=stage_dash_dir,
                    ua_dir=eff_ua_dir,
                    holdings_csv=csv_p,
                    title=f"{slug} 持股總表",
                    nav=nav_full,
                    with_cards=True,
                )
                rows = dash_raw.get("rows") or []
                top_rows = [r for r in rows if r.get("code") in set(top_codes)]

            rc_by_c = {x["code"]: x for x in ((dash_raw.get("analytics") or {}).get("risk_contrib") or []) if x.get("code")}
            mx_by_c = {x["code"]: x for x in ((dash_raw.get("review") or {}).get("matrix") or []) if x.get("code")}

            staged_chart_files: list[str] = []
            final_chart_files: list[str] = []
            top_dossiers: list[dict[str, Any]] = []
            for r in top_rows:
                c = r["code"]
                rc_it = rc_by_c.get(c) or {}
                mx_it = mx_by_c.get(c) or {}
                td = _extract_stock_dossier_from_card(
                    c,
                    store,
                    card=r.get("card") or {},
                    m=r.get("m") or {},
                    weight=r.get("weight"),
                    mv=r.get("mv"),
                    pnl=r.get("pnl"),
                    pnl_pct=r.get("pnl_pct"),
                    shares=r.get("shares"),
                    risk_contrib_pct=rc_it.get("risk_pct"),
                    vol_ann_pct=rc_it.get("vol_pct") or mx_it.get("vol60"),
                    bucket=mx_it.get("bucket"),
                )
                top_dossiers.append(td)
                if render_html:
                    cp = render_standalone_chart_html(
                        store, c, out_dir=stage_dash_dir, include_ua=(include_ua and not is_isolated_db)
                    )
                    staged_chart_files.append(str(cp))
                    final_chart_files.append(str(final_dash_dir / cp.name))

            frontier = compute_conditional_frontier(
                rows,
                store,
                analytics=dash_raw.get("analytics"),
                cash_target_pct=eff_cash_target,
            )
            us_snap = compute_us_customer_snapshot(store)

            staged_hub_path = None
            if render_html:
                hub_html = render_portfolio_hub_html(dash_raw, top_dossiers, frontier, include_ua=(include_ua and not is_isolated_db))
                staged_hub_path = stage_dash_dir / "hub.html"
                staged_hub_path.write_text(hub_html, encoding="utf-8")

            eff_inc_ua = include_ua and not is_isolated_db
            if style == "brief":
                md_text = render_portfolio_brief_markdown(
                    dash_raw,
                    top_dossiers,
                    frontier,
                    us_snap,
                    cash_target_pct=eff_cash_target,
                    include_ua=eff_inc_ua,
                )
            else:
                md_text = render_portfolio_dossier_markdown(
                    dash_raw,
                    top_dossiers,
                    frontier,
                    us_snap,
                    dash_dir=final_dash_dir if render_html else None,
                    cash_target_pct=eff_cash_target,
                    include_ua=eff_inc_ua,
                )

            pdf_meta = None
            staged_pdf_path = None
            if pdf_out is not None:
                staged_pdf_path = stage_root / "staged_portfolio.pdf"
                port_meta = dash_raw.get("portfolio") or {}
                an_meta = dash_raw.get("analytics") or {}
                pdf_meta = render_dossier_pdf(
                    md_text,
                    staged_pdf_path,
                    title=f"{dash_raw.get('title') or slug}｜UAnalyze 6.0 {'一頁核心結論簡報' if style == 'brief' else '投委會深度報告'}",
                    subtitle=(
                        f"基準日 {dash_raw.get('last_trading_day') or '—'} ｜ 總市值 {port_meta.get('total_mv', 0):,} 元 ｜ "
                        f"未實現 {port_meta.get('total_pnl', 0):+,} 元 ｜ ENB {fmt_num(an_meta.get('effective_bets'), 2)} 檔"
                    ),
                    compact=(style == "brief"),
                )

            bundle = {
                "ok": True,
                "mode": "portfolio",
                "style": style,
                "portfolio_name": slug,
                "last_trading_day": dash_raw.get("last_trading_day"),
                "portfolio": dash_raw.get("portfolio"),
                "analytics": {
                    k: v for k, v in (dash_raw.get("analytics") or {}).items()
                    if k not in ("corr_matrix", "tail_matrix", "co_drop_matrix", "replay_meta")
                },
                "rows": rows,
                "top_dossiers": top_dossiers,
                "frontier": frontier,
                "dashboard_html": str(stage_dash_dir / "index.html") if render_html else None,
                "hub_html": str(staged_hub_path) if staged_hub_path else None,
                "chart_files": staged_chart_files,
                "report_path": str(report_out) if report_out else None,
                "pdf_path": str(pdf_out) if pdf_out is not None else None,
                "pdf_meta": pdf_meta,
                "markdown": md_text,
            }
            q_rep = validate_portfolio_dossier(
                bundle,
                style=style,
                require_ua=False,
                require_stage_b=hydrate,
                require_html=render_html,
                require_pdf_path=staged_pdf_path,
                max_pdf_pages=1 if style == "brief" else None,
            )
            bundle["quality_gate"] = q_rep
            if strict_quality:
                assert_dossier_quality(q_rep, strict_p1=False)

            promote_port_items: list[tuple[Path, Path]] = []
            if persist_dash:
                for p in sorted(stage_dash_dir.rglob("*")):
                    if p.is_file():
                        promote_port_items.append((p, final_dash_dir / p.relative_to(stage_dash_dir)))
            if report_out is not None:
                staged_md_path = stage_root / "staged_portfolio.md"
                staged_md_path.write_text(md_text, encoding="utf-8")
                promote_port_items.append((staged_md_path, Path(report_out)))
            if staged_pdf_path is not None and pdf_out is not None:
                promote_port_items.append((staged_pdf_path, Path(pdf_out)))
            _transactional_promote_batch(promote_port_items)
            if persist_dash:
                bundle["dashboard_html"] = str(final_dash_dir / "index.html")
                bundle["hub_html"] = str(final_dash_dir / "hub.html") if staged_hub_path else None
                bundle["chart_files"] = final_chart_files
            if staged_pdf_path is not None and pdf_out is not None and pdf_meta is not None:
                pdf_meta["path"] = str(Path(pdf_out))
            return bundle
        finally:
            stage_ctx.cleanup()
            if empty_ua_ctx is not None:
                empty_ua_ctx.cleanup()
            if temp_out_ctx is not None:
                temp_out_ctx.cleanup()
    finally:
        if tmp_csv_ctx is not None:
            tmp_csv_ctx.cleanup()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="UAnalyze 6.0 單一確定性複合檔案編譯器（單股與投資組合滿血研報＋互動網頁）")
    sub = ap.add_subparsers(dest="subcmd")

    sp_stock = sub.add_parser("stock", help="編譯單一個股全模組投委會檔案與 7 圖 Studio")
    sp_stock.add_argument("code", help="台股代號（如 6187、3017、8299）")
    sp_stock.add_argument("--hydrate", action="store_true", help="按需連 TWSE/TPEx/MOPS 補齊公開日 K 與 Stage B 細項季財報")
    sp_stock.add_argument("--no-ua", action="store_true", help="純公開資料模式（不載入本機優分析訂閱層）")
    sp_stock.add_argument("--no-html", action="store_true", help="僅輸出資料與報告，不寫入離線 HTML")
    sp_stock.add_argument("--style", choices=("brief", "full"), default="brief", help="報告篇幅：brief（預設 1 頁核心結論）或 full（完整投委會明細）")
    sp_stock.add_argument("--out-dir", default=None, help="指定 HTML 輸出目錄")
    sp_stock.add_argument("--pdf-out", default=None, help="選填：直接渲染並輸出 A4 橫式投委會 PDF 檔案路徑")
    sp_stock.add_argument("--json", action="store_true", help="以 JSON 輸出完整結構")

    sp_port = sub.add_parser("portfolio", help="編譯投資組合全模組投委會檔案、條件式有效前緣與離線互動工作檯")
    sp_port.add_argument("--csv", default=None, help="庫存 CSV 路徑（未指定時讀 --name 或最新主持股 CSV）")
    sp_port.add_argument("--name", default=None, help="private/portfolios_local/<名稱>.csv 名稱或輸出子目錄名")
    sp_port.add_argument("--cash-target", type=float, default=20.0, help="條件式有效前緣目標現金比例 %%（預設 20）")
    sp_port.add_argument("--top-n", type=int, default=10, help="執行全模組深剖與產出 7 圖之重倉檔數（預設 10）")
    sp_port.add_argument("--style", choices=("brief", "full"), default="brief", help="報告篇幅：brief（預設 1 頁核心結論）或 full（完整投委會附錄）")
    sp_port.add_argument("--hydrate", action="store_true", help="按需連公開端點補齊缺口日 K 與 Stage B 細項財報")
    sp_port.add_argument("--no-ua", action="store_true", help="純公開資料模式（不載入本機優分析訂閱層）")
    sp_port.add_argument("--no-html", action="store_true", help="不產出離線互動 HTML")
    sp_port.add_argument("--out-dir", default=None, help="指定儀表板輸出目錄")
    sp_port.add_argument("--report-out", default=None, help="選填：將 Markdown 報告另存檔案路徑")
    sp_port.add_argument("--pdf-out", default=None, help="選填：直接渲染並輸出 A4 橫式投委會 PDF 檔案路徑")
    sp_port.add_argument("--json", action="store_true", help="以 JSON 輸出摘要與檔案路徑")

    a = ap.parse_args(argv)
    if a.subcmd == "stock":
        res = compile_stock_dossier(
            a.code,
            include_ua=not a.no_ua,
            hydrate=a.hydrate,
            render_html=not a.no_html,
            style=a.style,
            out_dir=Path(a.out_dir) if a.out_dir else None,
            pdf_out=Path(a.pdf_out) if a.pdf_out else None,
        )
        if a.json:
            print(json.dumps({k: v for k, v in res.items() if k != "markdown"}, ensure_ascii=False, indent=2))
        else:
            print(res["markdown"])
        return 0

    if a.subcmd == "portfolio":
        res = compile_portfolio_dossier(
            holdings_csv=Path(a.csv) if a.csv else None,
            portfolio_name=a.name,
            cash_target_pct=a.cash_target,
            top_n=a.top_n,
            include_ua=not a.no_ua,
            hydrate=a.hydrate,
            render_html=not a.no_html,
            style=a.style,
            out_dir=Path(a.out_dir) if a.out_dir else None,
            report_out=Path(a.report_out) if a.report_out else None,
            pdf_out=Path(a.pdf_out) if a.pdf_out else None,
        )
        if a.json:
            slim = {k: v for k, v in res.items() if k not in ("rows", "top_dossiers", "markdown")}
            print(json.dumps(slim, ensure_ascii=False, indent=2))
        else:
            print(res["markdown"])
        return 0

    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
