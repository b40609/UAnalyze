"""UAnalyze 5.0 Stage 3：反討好紅藍軍思辨室 × 雙股二選一 PK × 蘇格拉底反詰 × 免綁持股研究論點時光機（Thesis Ledger）。

三大認知鐵律（對齊 UAnalyze 5.0 設計稿與反討好協議）：
1. 先反詰再總結（Anti-Sycophancy）：面對使用者強烈多頭或空頭預設，強制先站對立面調出本機硬數據反證。
2. 證據三級標註：每條論點明確標示 [硬數據 Fact]（附期別來源）、[跨鏈推論 Inference] 或 [待驗證假設 Assumption]。
3. 提煉唯一關鍵勝負手（The Crux）與事前驗屍（Pre-Mortem），並產出可量化的證偽線（Kill Switches）寫入論點時光機。

嚴格遵守：零買賣推介禁語（debate.BANNED_PHRASES）、零討好緩頰詞（SYCOPHANCY_PHRASES）、零 LaTeX、100% 確定性計算。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.research_lab debate 3324
  python -X utf8 -m holdings.research_lab h2h 3017 3324
  python -X utf8 -m holdings.research_lab challenge 3324 --stance bull --thesis "水冷滲透率翻倍且PE僅17倍"
  python -X utf8 -m holdings.research_lab ledger list
  python -X utf8 -m holdings.research_lab ledger audit
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import math
import os
import statistics
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from . import judgement
from .debate import assert_clean_debate
from .fundamentals import compute_stock_fundamental_profile
from .ontology import classify_business_model
from .peers import compare_peers, resolve_supply_chain
from .portfolio import PRIVATE
from .stat_guard import multiple_testing_risk, student_t_two_sided_p
from .store import Store, plausible_adj_factor
from .valuation import what_if_dcf

DISCLAIMER = (
    "免責聲明：本多空思辨、反詰問題與論點追蹤完全基於官方公開財報與行情之客觀事實對照，"
    "旨在輔助獨立思考與檢驗假設盲點，不構成任何買進、賣出或個人化投資建議。"
)

THESIS_LEDGER_PATH = PRIVATE / "data" / "thesis_ledger.json"
LIVING_RULES_PATH = PRIVATE / "data" / "living_rules.json"

EVIDENCE_TYPES: tuple[str, ...] = ("EXTRACTED", "INFERRED")
DECAY_STATES: tuple[str, ...] = ("active", "monitoring", "decayed", "disabled")
RULE_CATEGORIES: tuple[str, ...] = ("screening", "risk_filter", "exit", "regime", "discipline")
MIN_DECAY_SAMPLES = 15
DEFAULT_REVIEW_INTERVAL_DAYS = 90
_MAX_RULE_HISTORY = 50
_LEDGER_THREAD_LOCKS: dict[Path, threading.RLock] = {}
_LEDGER_THREAD_LOCKS_GUARD = threading.Lock()
_LOCK_STATE = threading.local()


@contextlib.contextmanager
def _locked_ledger_file(path: Path, *, timeout_sec: float = 10.0):
    """跨執行緒＋跨程序檔案互斥鎖（防讀改寫競態遺失已確認寫入；同執行緒支援可重入）。"""
    resolved = path.resolve()
    with _LEDGER_THREAD_LOCKS_GUARD:
        tlock = _LEDGER_THREAD_LOCKS.setdefault(resolved, threading.RLock())
    held: dict[Path, int] = getattr(_LOCK_STATE, "held", None)
    if held is None:
        held = {}
        _LOCK_STATE.held = held

    with tlock:
        depth = held.get(resolved, 0)
        if depth > 0:
            held[resolved] = depth + 1
            try:
                yield
            finally:
                held[resolved] -= 1
            return

        lock_path = resolved.parent / f"{resolved.name}.lock"
        resolved.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + float(timeout_sec)
        fd: int | None = None
        while fd is None:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
            except FileExistsError:
                try:
                    age = time.time() - lock_path.stat().st_mtime
                    if age > 30.0:
                        lock_path.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"等待帳本檔案鎖逾時：{lock_path}") from None
                time.sleep(0.01)
        held[resolved] = 1
        try:
            yield
        finally:
            held.pop(resolved, None)
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _normalize_evidence_type(val: Any, *, default: str = "INFERRED") -> str:
    raw = str(default if val is None or str(val).strip() == "" else val).strip().upper()
    if raw not in EVIDENCE_TYPES:
        raise ValueError(f"evidence_type 僅支援 {EVIDENCE_TYPES}，收到 {val!r}")
    return raw


def _clamp_confidence(val: Any, *, default: float = 0.6) -> float:
    if val is None or (isinstance(val, str) and not val.strip()):
        return round(float(default), 3)
    if isinstance(val, bool):
        raise TypeError(f"confidence 不可為布林值：{val!r}")
    try:
        fv = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"confidence 必須為有限數值，收到 {val!r}") from exc
    if not math.isfinite(fv):
        raise ValueError(f"confidence 必須為有限數值，收到 {val!r}")
    return round(max(0.10, min(0.95, fv)), 3)


def _normalize_rule_ids(rule_ids: Any) -> list[str]:
    if rule_ids is None:
        return []
    raw_items: list[str]
    if isinstance(rule_ids, str):
        raw_items = [x.strip() for x in rule_ids.replace("，", ",").split(",")]
    elif isinstance(rule_ids, (list, tuple, set)):
        raw_items = [str(x).strip() for x in rule_ids]
    else:
        raise TypeError(f"rule_ids 必須為字串或字串清單，收到 {type(rule_ids).__name__}")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _resolve_ref_date(ref_date: str | None) -> dt.date:
    if not ref_date:
        return dt.date.today()
    return dt.date.fromisoformat(str(ref_date).strip()[:10])


def _opt_finite_float(val: Any, name: str) -> float | None:
    if val is None or (isinstance(val, str) and not val.strip()):
        return None
    if isinstance(val, bool):
        raise TypeError(f"{name} 不可為布林值")
    try:
        fv = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必須為有限數值，收到 {val!r}") from exc
    if not math.isfinite(fv):
        raise ValueError(f"{name} 必須為有限數值，收到 {val!r}")
    return fv


def _ev(level: str, point: str, cite: str) -> dict[str, str]:
    """統一結構化證據格式：level 限 Fact / Inference / Assumption。"""
    tag_map = {
        "Fact": "硬數據 Fact",
        "Inference": "跨鏈推論 Inference",
        "Assumption": "待驗證假設 Assumption",
    }
    return {"level": level, "tag": tag_map.get(level, level), "point": point, "cite": cite}


def _build_stock_context(store: Store, code: str) -> dict[str, Any] | None:
    """組裝單股思辨所需的全維度本機數據快照（零外網）。"""
    code = str(code).strip()
    prof = compute_stock_fundamental_profile(store, code)
    fm = prof.get("fundamental_metrics") or {}
    rv = prof.get("revenue_metrics") or {}
    val = prof.get("valuation") or {}
    px_rows = store.series("market_quotes", code, 25) or store.series("prices", code, 25)
    close = float(px_rows[-1]["close"]) if px_rows else None
    price_date = str(px_rows[-1]["date"]) if px_rows else None
    ret20 = None
    if len(px_rows) >= 5 and px_rows[0].get("close") and px_rows[-1].get("close"):
        ref_i = -20 if len(px_rows) >= 20 else 0
        if px_rows[ref_i]["close"] > 0:
            ret20 = round((px_rows[-1]["close"] / px_rows[ref_i]["close"] - 1.0) * 100.0, 1)

    insti_rows = store.series("insti", code, 20)
    f20 = round(sum(float(r.get("foreign_net") or 0) for r in insti_rows), 1) if insti_rows else None
    t20 = round(sum(float(r.get("trust") or 0) for r in insti_rows), 1) if insti_rows else None

    if not fm and not rv and not val and close is None:
        return None

    pe = round(float(val["pe"]), 1) if val.get("pe") is not None else None
    pb = round(float(val["pb"]), 2) if val.get("pb") is not None else None
    yld = round(float(val["yield"]), 2) if val.get("yield") is not None else None
    pe_date = val.get("date")
    if pe is None and close and (fm.get("ttm_eps") or 0) > 0:
        pe_date = price_date
        pe = round(close / fm["ttm_eps"], 1)

    bm = prof.get("business_model") or classify_business_model(code, prof.get("industry"))
    cyclical_peak = bool(
        bm["id"] == "commodity_cyclical"
        and pe is not None and 0 < pe <= 10.0
        and fm.get("roe_ttm_pct") is not None and fm["roe_ttm_pct"] >= 20.0
    )

    # 反推現價隱含 5 年成長率與同業基準率
    sb = what_if_dcf(store, code=code, wacc_pct=10.0, g2_pct=2.0) if (close and (fm.get("ttm_eps") or pe)) else {"ok": False}
    implied_g = sb["reverse_dcf"]["implied_g1_base_pct"] if sb.get("ok") else None
    base_rate = sb["reverse_dcf"]["industry_base_rate"] if sb.get("ok") else {"available": False}

    # 所屬細分供應鏈與池內相對份額
    chain = resolve_supply_chain(code)
    peer_rank = None
    if chain:
        pk = compare_peers(store, query=code, max_peers=8)
        if pk.get("ok"):
            peer_rank = next((r for r in pk["rows"] if r["code"] == code), None)

    return {
        "code": code,
        "name": prof["name"],
        "industry": prof["industry"],
        "business_model": bm,
        "chain": chain,
        "peer_rank": peer_rank,
        "price": close,
        "price_date": price_date,
        "per_date": val.get("date"), "pe_date": pe_date,
        "ret_20d": ret20,
        "pe": pe,
        "pb": pb,
        "yield": yld,
        "foreign_20d": f20,
        "trust_20d": t20,
        "cyclical_peak_warning": cyclical_peak,
        "implied_g_5y_pct": implied_g,
        "base_rate": base_rate,
        "fm": fm,
        "rv": rv,
        "quarterly_trend": prof.get("quarterly_trend") or [],
    }


def _default_kill_switches(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """依標的商業模式與目前硬數據自動產生 3 條可量化證偽線（寫入 Thesis Ledger 可自動亮燈核對）。"""
    fm, rv = ctx["fm"], ctx["rv"]
    bm_id = ctx["business_model"]["id"]
    ks: list[dict[str, Any]] = []

    # 1. 營收動能破位線
    cy = rv.get("cum_yoy")
    thr_cy = 5.0 if (cy is not None and cy >= 25.0) else 0.0
    ks.append({
        "metric": "cum_yoy_lt",
        "label": f"累計月營收年增跌破 {thr_cy:+.0f}%",
        "threshold": thr_cy,
        "current": cy,
        "unit": "%",
    })

    # 2. 獲利結構（毛利率或營益率）破位線
    gm = fm.get("gross_margin_q")
    if gm is not None and gm > 5.0:
        gm_floor = round(gm - 3.0, 1)
        ks.append({
            "metric": "gm_lt",
            "label": f"單季毛利率跌破 {gm_floor}%（較現況下滑 3 個百分點以上）",
            "threshold": gm_floor,
            "current": gm,
            "unit": "%",
        })
    else:
        ks.append({
            "metric": "core_purity_lt",
            "label": "本業獲利純度跌破 80%（業外灌水占比過高）",
            "threshold": 80.0,
            "current": fm.get("core_purity_pct"),
            "unit": "%",
        })

    # 3. 依商業模式配適第三條核心防線
    if bm_id == "commodity_cyclical":
        pb_lim = round((ctx["pb"] or 1.5) * 1.4, 2)
        ks.append({
            "metric": "pb_gt",
            "label": f"循環股淨值比衝破 {pb_lim} 倍（過熱風險區）",
            "threshold": pb_lim,
            "current": ctx["pb"],
            "unit": "倍",
        })
    elif fm.get("f_score") is not None:
        ks.append({
            "metric": "f_score_lt",
            "label": "Piotroski F-Score 跌破 3 分（財務體質全面轉弱）",
            "threshold": 3.0,
            "current": fm.get("f_score"),
            "unit": "分",
        })
    else:
        ks.append({
            "metric": "core_purity_lt",
            "label": "本業獲利純度跌破 80%",
            "threshold": 80.0,
            "current": fm.get("core_purity_pct"),
            "unit": "%",
        })
    return ks[:3]


# ── 一、單股紅藍軍買方圓桌對決 ──────────────────────────────────────────────

def stock_debate(store: Store | None, code: str) -> dict[str, Any]:
    """對任意台股執行結構化三方思辨（成長護城河派 × 空頭排雷派 × 裁判提煉 The Crux 與 Pre-Mortem）。"""
    store = store or Store()
    ctx = _build_stock_context(store, code)
    if not ctx:
        return {"ok": False, "error": f"本機 market.db 查無 {code} 之公開行情或財報資料。"}

    fm, rv = ctx["fm"], ctx["rv"]
    q_lbl = fm.get("fin_quarter") or "最新季報"
    rm_lbl = rv.get("rev_month") or "最新月營收"
    bm = ctx["business_model"]

    bull: list[dict[str, str]] = []
    bear: list[dict[str, str]] = []

    # ── 成長與動能證據 ──
    if rv.get("cum_yoy") is not None:
        yoy_s = f"（最新單月年增 {rv['yoy']:+.1f}%）" if rv.get("yoy") is not None else ""
        if rv["cum_yoy"] >= 15.0:
            bull.append(_ev("Fact", f"今年累計月營收年增 {rv['cum_yoy']:+.1f}%{yoy_s}，主業營收維持強勁擴張", f"公開月營收 {rm_lbl}"))
        elif rv["cum_yoy"] < 0:
            bear.append(_ev("Fact", f"今年累計月營收年減 {rv['cum_yoy']:+.1f}%{yoy_s}，終端需求仍處衰退區間", f"公開月營收 {rm_lbl}"))
    if rv.get("rev_is_new_high"):
        bull.append(_ev("Fact", f"最新單月營收創庫內近 {rv['rev_months_count']} 個月新高（連續 {rv.get('rev_yoy_streak', 0)} 個月年增為正）", f"MOPS 月營收 {rm_lbl}"))

    # ── 三率與營運槓桿飛輪 ──
    if fm.get("three_margins_up_yoy"):
        nm_s = f"、淨利率 {fm['net_margin_q']}%" if fm.get("net_margin_q") is not None else ""
        bull.append(_ev("Fact", f"單季三率較去年同季全面擴張：毛利率 {fm['gross_margin_q']}%({fm['gm_yoy_pp']:+.1f}點)、營益率 {fm['op_margin_q']}%({fm['om_yoy_pp']:+.1f}點){nm_s}", f"MOPS {q_lbl}"))
    elif fm.get("gm_yoy_pp") is not None and fm["gm_yoy_pp"] <= -2.0 and fm.get("gross_margin_q") is not None:
        bear.append(_ev("Fact", f"最新單季毛利率 {fm['gross_margin_q']}% 較去年同季下滑 {abs(fm['gm_yoy_pp']):.1f} 個百分點，須查證屬「擴產折舊／產品轉換期」或「價格競爭失血」", f"MOPS {q_lbl}"))
    if fm.get("opex_flywheel_hit"):
        dol_s = f"（營運槓桿 DOL {fm['dol']:.2f} 倍）" if fm.get("dol") is not None else ""
        bull.append(_ev("Fact", f"營業費用飛輪啟動：營收年增 {fm['rev_q_yoy_pct']:+.1f}% 且費用率稀釋 {fm['opex_dilution_pp']:+.1f} 點{dol_s}", f"MOPS {q_lbl}"))
    elif fm.get("om_yoy_pp") is not None and fm["om_yoy_pp"] <= -2.0 and fm.get("op_margin_q") is not None:
        bear.append(_ev("Fact", f"最新單季營益率 {fm['op_margin_q']}% 較去年同季縮減 {abs(fm['om_yoy_pp']):.1f} 點，獲利轉換效率轉弱", f"MOPS {q_lbl}"))

    # ── 資本效率與會計品質排雷 ──
    if fm.get("roic_approx_pct") is not None and fm["roic_approx_pct"] >= 15.0 and not ctx["cyclical_peak_warning"]:
        dup_parts = []
        if fm.get("net_margin_ttm") is not None:
            dup_parts.append(f"淨利率 {fm['net_margin_ttm']}%")
        if fm.get("asset_turnover") is not None:
            dup_parts.append(f"週轉 {fm['asset_turnover']}x")
        dup_s = f"（{' × '.join(dup_parts)}）" if dup_parts else ""
        roe_s = f"TTM ROE {fm['roe_ttm_pct']}%、" if fm.get("roe_ttm_pct") is not None else ""
        bull.append(_ev("Fact", f"資本回報優異：{roe_s}ROIC 近似 {fm['roic_approx_pct']}%{dup_s}", f"MOPS {q_lbl}"))
    if fm.get("non_op_trap"):
        non_op_s = f"（業外佔稅前 {fm['non_op_share_pct']}%）" if fm.get("non_op_share_pct") is not None else ""
        cp_s = f"{fm['core_purity_pct']}%" if fm.get("core_purity_pct") is not None else "偏低"
        bear.append(_ev("Fact", f"會計排雷紅燈：近四季本業獲利純度僅 {cp_s}{non_op_s}，表面本益比含大量非本業一次性損益", f"MOPS {q_lbl}"))
    elif fm.get("core_purity_pct") is not None and fm["core_purity_pct"] >= 90.0:
        bull.append(_ev("Fact", f"獲利含金結構紮實：本業獲利純度達 {fm['core_purity_pct']}%（非靠業外撐場）", f"MOPS {q_lbl}"))

    if fm.get("f_score") is not None:
        if fm["f_score"] >= fm["f_score_max"] - 1:
            bull.append(_ev("Fact", f"Piotroski F-Score 達 {fm['f_score']}/{fm['f_score_max']} 高標，獲利力、流動性與營運效率同步改善", f"MOPS {q_lbl}"))
        elif fm["f_score"] <= 3:
            bear.append(_ev("Fact", f"Piotroski F-Score 僅 {fm['f_score']}/{fm['f_score_max']} 偏低，部分財務效率或毛利／槓桿因子較去年同期退步", f"MOPS {q_lbl}"))

    is_fin_model = (bm["id"] == "financial_capital") or (fm.get("sector_type") == "financial")
    if (not is_fin_model) and fm.get("debt_ratio_pct") is not None and fm["debt_ratio_pct"] >= 60.0 and fm.get("sector_type") == "general":
        em_s = f"（權益乘數 {fm['equity_multiplier']} 倍）" if fm.get("equity_multiplier") is not None else ""
        bear.append(_ev("Fact", f"負債比率達 {fm['debt_ratio_pct']}%{em_s}，高槓桿在景氣反轉期放大盈餘波動", f"MOPS {q_lbl}"))

    # ── 估值隱含預期與商業模式陷阱 ──
    if ctx["cyclical_peak_warning"]:
        roe_txt = f" × ROE {fm['roe_ttm_pct']}%" if fm.get("roe_ttm_pct") is not None else ""
        bear.append(_ev("Inference", f"景氣循環高峰低 PE 警示：屬「{bm['label']}」卻呈現 PE {ctx['pe']} 倍{roe_txt}，依歷史循環規律低 PE 常對應獲利峰值而非長線低估", "商業模式本體論＋MOPS 財報"))

    imp_g = ctx["implied_g_5y_pct"]
    br = ctx["base_rate"]
    if imp_g is not None:
        if imp_g >= 25.0:
            br_txt = f"（同產業僅 {br['peers_reaching_pct']}% 公司達標）" if br.get("available") else ""
            bear.append(_ev("Inference", f"估值容錯率偏低：現價 {ctx['price']} 元反推隱含未來 5 年 EPS 年化成長達 {imp_g}%{br_txt}，任何單季失速皆易觸發倍數修正", "反推 DCF 模型（WACC 10%）"))
        elif imp_g <= 10.0 and (rv.get("cum_yoy") or 0) >= 15.0 and not ctx["cyclical_peak_warning"]:
            bull.append(_ev("Inference", f"市場定價相對保守：現價 {ctx['price']} 元僅隱含未來 5 年年化成長 {imp_g}%，對比累計營收年增 {rv['cum_yoy']:+.1f}% 存在預期差", "反推 DCF 模型（WACC 10%）"))

    # ── 細分供應鏈地位與籌碼 ──
    pr_r = ctx.get("peer_rank")
    if pr_r and pr_r.get("share_delta_pp") is not None:
        if pr_r["share_delta_pp"] >= 0.5:
            bull.append(_ev("Fact", f"在「{ctx['chain']['name']}」中具競爭優勢：池內營收份額達 {pr_r['share_now_pct']}%（年增 {pr_r['share_delta_pp']:+.2f} 點，定位：{pr_r['positioning']}）", "細分供應鏈同業 PK"))
        elif pr_r["share_delta_pp"] <= -1.0:
            bear.append(_ev("Fact", f"在「{ctx['chain']['name']}」中相對份額流失：池內營收份額年變動 {pr_r['share_delta_pp']:+.2f} 點，成長落後同賽道領先者", "細分供應鏈同業 PK"))

    if ctx["foreign_20d"] is not None:
        if ctx["foreign_20d"] >= 1000:
            bull.append(_ev("Fact", f"外資近 20 日累計買超 {ctx['foreign_20d']:+,.0f} 張，機構資金呈正向配置", "證交所／櫃買三大法人"))
        elif ctx["foreign_20d"] <= -1000:
            bear.append(_ev("Fact", f"外資近 20 日累計賣超 {ctx['foreign_20d']:+,.0f} 張，法人籌碼短線承壓", "證交所／櫃買三大法人"))

    # ── Stage B 存貨與現金流補充（金融／租賃業依本體論改看 PB／ROE 與資本結構，不誤報缺製造業存貨） ──
    if is_fin_model:
        if ctx.get("pb") is not None and ctx["pb"] >= 1.6:
            bear.append(_ev("Fact", f"目前股價淨值比 PB {ctx['pb']} 倍處歷史相對高檔，須留意利差回落或配息預期修正時之淨值倍數收斂風險", "金融資本估值錨點"))
        elif ctx.get("pb") is not None and ctx["pb"] <= 1.1:
            bull.append(_ev("Fact", f"股價淨值比 PB {ctx['pb']} 倍接近淨值防禦帶，具備資本面下檔緩衝參考", "金融資本估值錨點"))
        if fm.get("roe_ttm_pct") is not None and fm["roe_ttm_pct"] >= 12.0:
            bull.append(_ev("Fact", f"近四季資本報酬率 TTM ROE 達 {fm['roe_ttm_pct']}%，資本複利效率穩健", f"MOPS {q_lbl}"))
    elif fm.get("has_detailed_fin"):
        if fm.get("fcf_ttm") is not None and fm["fcf_ttm"] < 0:
            bear.append(_ev("Fact", f"近四季自由現金流為負（{fm['fcf_ttm'] / 1e5:.1f} 億元），處於高資本支出擴張或現金回收偏慢階段", f"MOPS 現金流量表 {fm.get('detailed_quarter')}"))
        if fm.get("cl_qoq") is not None and fm["cl_qoq"] >= 15.0:
            cl_s = f"（佔季營收 {fm['cl_pct']}%）" if fm.get("cl_pct") is not None else ""
            bull.append(_ev("Fact", f"合約負債單季跳增 {fm['cl_qoq']:+.1f}%{cl_s}，在手訂單能見度升溫", f"MOPS 資產負債表 {fm.get('detailed_quarter')}"))
    else:
        bear.append(_ev("Assumption", "本機尚未補抓該股 Stage B 個股存貨細項、合約負債與現金流量表，自由現金流與存銷比方向仍待補抓驗證", "資料覆蓋聲明"))

    if not bull:
        bull.append(_ev("Assumption", "目前公開量化數據尚未顯現突出多頭催化劑，多方論述高度依賴尚未反映於財報之未來新訂單或轉型預期", "本機公開資料庫"))
    if not bear:
        bear.append(_ev("Assumption", "目前財報與估值未亮顯著紅燈，主要風險來自大盤系統性回撤、大客戶資本支出下修與同業擴產搶單", "跨市場風險檢核"))

    # ── 裁判提煉：唯一關鍵勝負手（The Crux）與事前驗屍（Pre-Mortem） ──
    if ctx["cyclical_peak_warning"]:
        roe_crux = f"（{fm['roe_ttm_pct']}%）" if fm.get("roe_ttm_pct") is not None else ""
        the_crux = f"【週期位置之爭】{ctx['name']} 的高 ROE{roe_crux}與低 PE（{ctx['pe']} 倍）究竟是新結構需求剛起步，還是大宗報價週期頂部？關鍵驗證在未來 2 季現貨報價與存銷比是否反轉抬頭。"
    elif fm.get("non_op_trap"):
        cp_crux = f"{fm['core_purity_pct']}%" if fm.get("core_purity_pct") is not None else "偏低"
        the_crux = f"【獲利真偽之爭】{ctx['name']} 扣除業外（純度僅 {cp_crux}）後，本業營益率與營收是否足以支撐當前市值？"
    elif is_fin_model:
        pb_txt = f"PB {ctx['pb']} 倍" if ctx.get("pb") is not None else "淨值倍數"
        roe_txt = f"ROE {fm['roe_ttm_pct']}%" if fm.get("roe_ttm_pct") is not None else "資本回報"
        the_crux = f"【利差與資產品質之爭】{ctx['name']} 在目前 {pb_txt} 與 {roe_txt} 下，未來 2 季淨利差、延滯率／備抵呆帳提存與配息能力能否維持穩定，決定淨值倍數擴張或收斂。"
    elif (rv.get("cum_yoy") or 0) >= 20.0 and (fm.get("gm_yoy_pp") or 0) <= -2.0:
        the_crux = f"【量增利縮之爭】{ctx['name']} 營收高增（{rv['cum_yoy']:+.1f}%）但單季毛利率年減 {abs(fm['gm_yoy_pp']):.1f} 點——毛利下滑究竟是「擴產初期折舊與產品換代陣痛」，還是「同業價格戰侵蝕定價權」？未來 2 季毛利率能否止穩回升即為勝負手。"
    elif imp_g is not None and imp_g >= 25.0:
        the_crux = f"【高預期兌現之爭】現價已提前定價未來 5 年年化成長 {imp_g}%；未來 2 季月營收與營益率能否持續超越高基期、守住溢價倍數？"
    else:
        the_crux = f"【成長延續 vs 邊際風險】核心拉鋸在於「{bull[0]['point'][:42]}…」能否持續壓過「{bear[0]['point'][:42]}…」。"

    if is_fin_model:
        pm_b = "情境 B（信用成本／資產減損升溫）：景氣放緩推升逾放率、延滯率或海外曝險提存，導致 ROE 明顯滑落並引發 PB 估值倍數下修。"
    else:
        gm_now_s = f"（{fm['gross_margin_q']}%）" if fm.get("gross_margin_q") is not None else ""
        pm_b = f"情境 B（毛利／成本失守）：原物料上漲、新廠折舊過重或二線同業殺價，導致單季毛利率較目前{gm_now_s}再跌逾 3 個百分點且無法靠費用稀釋彌補。"
    pre_mortem = [
        f"情境 A（需求／訂單證偽）：大客戶資本支出遞延或下單放緩，導致累計月營收年增滑落至 {max(0.0, (rv.get('cum_yoy') or 0) * 0.2):.0f}% 以下，市場同步下修獲利與本益比倍數。",
        pm_b,
        "情境 C（系統性估值重定價）：無風險利率走高或市場進入去槓桿體制（WACC +1%～+1.5%），高久期估值中樞被全面壓縮。",
    ]

    # 回灌同代號既有論點時光機紀錄（記憶體資料庫測試不讀正式檔；僅查同代號，不吞除錯外之磁碟錯誤）
    prior_theses: list[dict[str, Any]] = []
    is_mem_db = str(store.path) == ":memory:"
    if (not is_mem_db) and THESIS_LEDGER_PATH.exists():
        prev_audit = audit_thesis_ledger(store, path=THESIS_LEDGER_PATH, filter_code=ctx["code"])
        for pe in (prev_audit.get("entries") or []):
            prior_theses.append({
                "id": pe.get("id"),
                "created_at": pe.get("created_at"),
                "stance": pe.get("stance"),
                "thesis": pe.get("thesis"),
                "verdict": pe.get("verdict"),
                "price_change_pct": pe.get("price_change_pct"),
                "excess_return_pct": pe.get("excess_return_pct"),
                "excess_band": pe.get("excess_band"),
            })

    # ── 為每條多空證據配發穩定 EvidenceStore [e#] 編號（TradingAgents 1.0 強綁定溯源） ──
    bull_top = bull[:5]
    bear_top = bear[:5]
    evidence_store: list[dict[str, str]] = []
    for side_lbl, lst in (("bull", bull_top), ("bear", bear_top)):
        for it in lst:
            eid = f"e{len(evidence_store) + 1}"
            it["id"] = eid
            evidence_store.append({
                "id": eid,
                "side": side_lbl,
                "level": it["level"],
                "cite": it["cite"],
                "point": it["point"],
            })

    result = {
        "ok": True,
        "engine_role": "deterministic_fact_sheet",
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "code": ctx["code"],
        "name": ctx["name"],
        "industry": ctx["industry"],
        "business_model": bm["label"],
        "snapshot": {
            "price": ctx["price"], "pe": ctx["pe"], "pb": ctx["pb"], "yield": ctx["yield"],
            "implied_g_5y_pct": imp_g, "cum_yoy": rv.get("cum_yoy"),
            "gross_margin_q": fm.get("gross_margin_q"), "op_margin_q": fm.get("op_margin_q"),
            "roe_ttm_pct": fm.get("roe_ttm_pct"), "roic_approx_pct": fm.get("roic_approx_pct"),
            "core_purity_pct": fm.get("core_purity_pct"), "f_score": fm.get("f_score"), "f_score_max": fm.get("f_score_max"),
        },
        "bull_case": bull_top,
        "bear_case": bear_top,
        "evidence_store": evidence_store,
        "the_crux": the_crux,
        "pre_mortem": pre_mortem,
        "suggested_kill_switches": _default_kill_switches(ctx),
        "prior_theses": prior_theses[:5],
        "disclaimer": DISCLAIMER,
    }
    assert_clean_debate(result)
    return result


# ── 二、雙股二選一 PK 辯論（Head-to-Head） ────────────────────────────────────

def head_to_head_debate(store: Store | None, code_a: str, code_b: str) -> dict[str, Any]:
    """兩檔個股 8 維硬數據正面對決，提煉各自領先維度與情境取捨（不給買賣指令）。"""
    store = store or Store()
    a = _build_stock_context(store, code_a)
    b = _build_stock_context(store, code_b)
    if not a or not b:
        miss = [c for c, x in ((code_a, a), (code_b, b)) if not x]
        return {"ok": False, "error": f"本機 market.db 查無以下代號資料：{', '.join(miss)}"}

    dims_spec = [
        ("營收成長動能（累計年增）", a["rv"].get("cum_yoy"), b["rv"].get("cum_yoy"), "%", True),
        ("單季毛利率（定價權）", a["fm"].get("gross_margin_q"), b["fm"].get("gross_margin_q"), "%", True),
        ("單季營益率（本業賺錢力）", a["fm"].get("op_margin_q"), b["fm"].get("op_margin_q"), "%", True),
        ("資本回報（ROIC 近似）", a["fm"].get("roic_approx_pct"), b["fm"].get("roic_approx_pct"), "%", True),
        ("本業獲利純度（排雷）", a["fm"].get("core_purity_pct"), b["fm"].get("core_purity_pct"), "%", True),
        ("財務體質（F-Score）", a["fm"].get("f_score"), b["fm"].get("f_score"), "分", True),
        ("市場定價門檻（反推隱含成長，越低越保守）", a["implied_g_5y_pct"], b["implied_g_5y_pct"], "%", False),
        ("外資近 20 日籌碼（張）", a["foreign_20d"], b["foreign_20d"], "張", True),
    ]

    scoreboard = []
    a_wins, b_wins = [], []
    for label, va, vb, unit, higher_better in dims_spec:
        winner = "平手／缺資料"
        if va is not None and vb is not None:
            if abs(va - vb) < 1e-6:
                winner = "平手"
            elif (va > vb) if higher_better else (va < vb):
                winner = f"{a['code']} {a['name']}"
                a_wins.append(label)
            else:
                winner = f"{b['code']} {b['name']}"
                b_wins.append(label)
        scoreboard.append({
            "dimension": label, "a_val": va, "b_val": vb, "unit": unit, "winner": winner,
        })

    # 各自紅藍軍精華
    deb_a = stock_debate(store, a["code"])
    deb_b = stock_debate(store, b["code"])

    tradeoff = (
        f"量化 8 維對決結果：**{a['code']} {a['name']}** 領先 {len(a_wins)} 項（{'、'.join(a_wins[:3]) or '無'}），"
        f"**{b['code']} {b['name']}** 領先 {len(b_wins)} 項（{'、'.join(b_wins[:3]) or '無'}）。"
        f"核心取捨在於：偏重「{a['name']} 的 {a_wins[0] if a_wins else '現行結構'}」vs「{b['name']} 的 {b_wins[0] if b_wins else '現行結構'}」。"
    )
    res = {
        "ok": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "stock_a": {"code": a["code"], "name": a["name"], "industry": a["industry"], "business_model": a["business_model"]["label"],
                    "price": a["price"], "pe": a["pe"], "implied_g_5y_pct": a["implied_g_5y_pct"], "the_crux": deb_a["the_crux"]},
        "stock_b": {"code": b["code"], "name": b["name"], "industry": b["industry"], "business_model": b["business_model"]["label"],
                    "price": b["price"], "pe": b["pe"], "implied_g_5y_pct": b["implied_g_5y_pct"], "the_crux": deb_b["the_crux"]},
        "scoreboard": scoreboard,
        "a_lead_dims": a_wins,
        "b_lead_dims": b_wins,
        "tradeoff_summary": tradeoff,
        "disclaimer": DISCLAIMER,
    }
    assert_clean_debate(res)
    return res


# ── 三、反討好蘇格拉底反詰（Devil's Advocate） ───────────────────────────────

def devils_advocate(
    store: Store | None,
    code: str,
    user_thesis: str,
    stance: str = "bull",
) -> dict[str, Any]:
    """反討好思辨協議：先站在使用者立場的對立面，強制調出本機硬數據挑刺與反詰，再客觀並列正反條件。"""
    store = store or Store()
    deb = stock_debate(store, code)
    if not deb.get("ok"):
        return deb

    st_norm = "bear" if str(stance).strip().lower() in ("bear", "short", "空", "看空") else "bull"
    # 嚴守反討好原則：用戶看多 → 先亮出最強空方反證；用戶看空 → 先亮出最強多方反證
    counter_evidence = deb["bear_case"] if st_norm == "bull" else deb["bull_case"]
    supporting_evidence = deb["bull_case"] if st_norm == "bull" else deb["bear_case"]
    snap = deb["snapshot"]
    thesis_clean = (user_thesis or "").strip() or ("看好基本面成長與評價具吸引力" if st_norm == "bull" else "看壞獲利動能與估值下修風險")

    # 針對使用者論點文字中的關鍵詞產生量身打造的蘇格拉底反問句
    questions: list[str] = []
    if st_norm == "bull":
        if any(k in thesis_clean for k in ("便宜", "低估", "本益比", "pe", "PE")):
            questions.append(
                f"你提到估值便宜（目前 PE {snap['pe']} 倍、反推 5 年隱含成長 {snap['implied_g_5y_pct']}%）："
                f"這組低倍數是市場錯誤定價，還是市場正在提前反映未來 2 季毛利率／景氣循環見頂？你的證偽線設在哪裡？"
            )
        if any(k in thesis_clean for k in ("擴產", "翻倍", "滲透", "水冷", "AI", "訂單")):
            questions.append(
                f"若新產品／擴產如期放量，毛利率（最新 {snap['gross_margin_q']}%）與營業利益率（{snap['op_margin_q']}%）能否同步擴張？"
                "抑或折舊與二線殺價會吃掉營收成長的獲利彈性？"
            )
        questions.append(f"如果 1 年後回頭看，{deb['name']} 的股價表現大幅落後大盤，事後最可能發現你今天忽略了哪一個反方硬數據？")
        questions.append(f"面對目前最強反證「{counter_evidence[0]['point'][:50]}」，你需要看到下季財報出現哪個具體數字，才算化解這項風險？")
    else:
        questions.append(f"你持偏空觀點，但面對目前最強多方硬數據「{counter_evidence[0]['point'][:50]}」，這股動能若再延續 2 季，你的看空假設何時會被證偽？")
        questions.append(f"目前現價隱含 5 年成長為 {snap['implied_g_5y_pct']}%、PE {snap['pe']} 倍，市場是否早已把你擔心的利空定價進去大半？")
        questions.append(f"若未來 2 季同業整體出現估值修復，{deb['name']} 是否有獨立於族群之外的結構性衰退證據？")

    res = {
        "ok": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "code": deb["code"],
        "name": deb["name"],
        "industry": deb["industry"],
        "user_stance": "看多假設" if st_norm == "bull" else "看空假設",
        "user_thesis": thesis_clean,
        "protocol_note": "【反討好協議啟動】以下優先呈現與你觀點相反之本機硬數據反證與蘇格拉底詰問，避免確認偏誤。",
        "counter_evidence_first": counter_evidence,
        "socratic_questions": questions[:3],
        "supporting_evidence": supporting_evidence,
        "the_crux": deb["the_crux"],
        "suggested_kill_switches": deb["suggested_kill_switches"],
        "disclaimer": DISCLAIMER,
    }
    assert_clean_debate(res)
    return res


# ── 四、免綁持股「研究論點時光機（Thesis Ledger）」 ───────────────────────────

def load_thesis_ledger(path: Path = THESIS_LEDGER_PATH, *, strict: bool = False) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        if strict:
            raise ValueError(f"論點帳本檔案損壞或無法解析，已拒絕操作以保護原檔：{path}") from exc
        return []
    if isinstance(raw, dict):
        if "entries" not in raw:
            if strict and raw:
                raise ValueError(f"論點帳本結構異常（缺少 entries 欄位）：{path}")
            return []
        entries = raw["entries"]
        if not isinstance(entries, list):
            if strict:
                raise ValueError(f"論點帳本結構異常（entries 非清單）：{path}")
            return []
        if strict and any(not (isinstance(e, dict) and e.get("code")) for e in entries):
            raise ValueError(f"論點帳本包含缺少 code 之無效條目，已拒絕操作以保護原檔：{path}")
        return entries
    if isinstance(raw, list):
        if strict and any(not (isinstance(e, dict) and e.get("code")) for e in raw):
            raise ValueError(f"論點帳本包含缺少 code 之無效條目，已拒絕操作以保護原檔：{path}")
        return raw
    if strict:
        raise ValueError(f"論點帳本頂層結構異常：{path}")
    return []


def save_thesis_ledger(entries: list[dict[str, Any]], path: Path = THESIS_LEDGER_PATH) -> None:
    if any(not judgement.intact(e) for e in entries):
        raise ValueError("論點版本檢查失敗，請先核對備份")
    # 首次寫回舊格式前，保留可直接還原的原始位元組。讀取不寫檔。
    if path.exists():
        backup = path.with_name(path.name + ".pre-recheck.bak")
        if not backup.exists():
            with backup.open("xb") as dest:
                dest.write(path.read_bytes())
    payload = {"updated_at": dt.datetime.now().isoformat(timespec="seconds"), "entries": entries}
    _atomic_write_json(path, payload)


EXCESS_NEUTRAL_BAND_PCT = 2.0
BENCHMARK_MAX_LAG_DAYS = 5  # 約 3 個交易日，超過即視為基準停更


def _lookup_specific_benchmark(store: Store, bm_code: str) -> list[tuple[str, float]]:
    """嚴格查詢指定基準代碼序列（絕不跨商品退回，避免 0050 元與 TAIEX 點數混除）。"""
    c = str(bm_code or "").strip().upper()
    if c == "TAIEX":
        rows = store.db.execute("SELECT date, close FROM taiex WHERE close>0 ORDER BY date ASC").fetchall()
        return [(str(r["date"]), float(r["close"])) for r in rows]
    px = store.unified_prices(c, limit=1000, include_crash_prices=False)
    pts = [(str(p["date"]), float(p["close"])) for p in px if p.get("close") and float(p["close"]) > 0]
    return sorted(pts, key=lambda x: x[0])


def _lookup_benchmark_series(store: Store) -> tuple[str, list[tuple[str, float]]]:
    """建卡預設基準：優先查詢本機官方 0050 收盤價序列；若無則改採加權指數 TAIEX。"""
    pts_0050 = _lookup_specific_benchmark(store, "0050")
    if pts_0050:
        return "0050", pts_0050
    pts_taiex = _lookup_specific_benchmark(store, "TAIEX")
    if pts_taiex:
        return "TAIEX", pts_taiex
    return "0050", []


def _price_on_or_before(series: list[tuple[str, float]], iso_date: str) -> tuple[str | None, float | None]:
    if not series or not iso_date:
        return None, None
    best_d: str | None = None
    best_px: float | None = None
    for d, px in series:
        if d <= iso_date:
            best_d, best_px = d, px
        else:
            break
    return best_d, best_px


def _adj_factor_between(store: Store, code: str, start_date: str, end_date: str) -> tuple[float, int, bool]:
    """回傳 (還原倍數連乘積, crash_adj 事件數, 是否有無係數之除權息事件)。
    若期間內有官方 crash_adj 還原係數，實際含息報酬 = (end_px * factor / start_px) - 1。
    """
    if not code or not start_date or not end_date or end_date <= start_date:
        return 1.0, 0, False
    adjs = [
        float(r["factor"])
        for r in store.db.execute(
            "SELECT factor FROM crash_adj WHERE code=? AND date>? AND date<=? ORDER BY date ASC",
            (str(code).strip(), start_date, end_date),
        )
        if plausible_adj_factor(r["factor"])
    ]
    mult = 1.0
    for f in adjs:
        mult *= f
    has_unadj_ex = False
    if not adjs:
        ev = store.db.execute(
            "SELECT 1 FROM corporate_events WHERE code=? AND event_type='ex_dividend' AND event_date>? AND event_date<=? LIMIT 1",
            (str(code).strip(), start_date, end_date),
        ).fetchone()
        has_unadj_ex = ev is not None
    return mult, len(adjs), has_unadj_ex


def _date_gap_days(d1: str | None, d2: str | None) -> int | None:
    if not d1 or not d2:
        return None
    try:
        return abs((dt.date.fromisoformat(d1[:10]) - dt.date.fromisoformat(d2[:10])).days)
    except ValueError:
        return None


def _classify_excess_band(
    excess_pct: float | None,
    *,
    band: float = EXCESS_NEUTRAL_BAND_PCT,
    stance: str = "看多研究",
) -> str:
    if excess_pct is None:
        return "無基準資料"
    is_bear = ("偏空" in str(stance)) or (str(stance).lower() in ("bear", "short"))
    if is_bear:
        if excess_pct <= -band:
            return "論點方向吻合（相對落後）"
        if excess_pct >= band:
            return "論點方向背離（相對領先）"
        return f"中性帶內(±{int(band)}%)"
    if excess_pct >= band:
        return "領先基準"
    if excess_pct <= -band:
        return "落後基準"
    return f"中性帶內(±{int(band)}%)"


def _entry_snapshot(store, ctx):
    bm, series = _lookup_benchmark_series(store)
    snap = judgement.snapshot(ctx)
    keys = {k for _, field, period, _, _ in judgement.METRICS.values() for k in (field, period)}
    return {
        **{k: snap.get(k) for k in sorted(keys)}, "benchmark_code": bm,
        "benchmark_price": series[-1][1] if series else None,
        "benchmark_date": series[-1][0] if series else None,
    }


def add_thesis_entry(
    store: Store | None,
    *,
    code: str,
    thesis: str,
    stance: str = "bull",
    kill_switches: list[dict[str, Any]] | None = None,
    tags: list[str] | None = None,
    notes: str = "",
    horizon_days: int = 90,
    source_quote: str = "",
    evidence_type: str = "INFERRED",
    confidence: float = 0.6,
    rule_ids: list[str] | str | None = None,
    path: Path = THESIS_LEDGER_PATH,
) -> dict[str, Any]:
    """保存原始論點、證據、條件與當時的資料快照。"""
    store = store or Store()
    ctx = _build_stock_context(store, code)
    if not ctx:
        return {"ok": False, "error": f"本機 market.db 查無 {code} 資料，無法建立論點卡。"}

    ev_type = _normalize_evidence_type(evidence_type, default="INFERRED")
    conf = _clamp_confidence(confidence, default=0.6)
    r_ids = _normalize_rule_ids(rule_ids)
    quote_s = str(source_quote or "").strip()

    stamp = dt.datetime.now(judgement.TAIPEI)
    today_iso = stamp.date().isoformat()
    if not thesis.strip() or type(horizon_days) is not int or horizon_days < 1:
        return {"ok": False, "error": "請填寫假設及正整數天數"}
    if kill_switches is None:
        if any(c.isdigit() or c in "%％<>" for c in thesis + notes):
            return {"ok": False, "error": "文字不會自動轉為規則，請明確指定認錯條件"}
        ks = _default_kill_switches(ctx)  # 舊版 Python 呼叫相容
    else:
        try:
            ks = judgement.normalize(kill_switches)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
    entry = {
        "id": uuid.uuid4().hex,
        "version": 1, "history": [], "recorded_at": stamp.isoformat(),
        "condition_source": "explicit" if kill_switches is not None else "template",
        "created_at": today_iso,
        "horizon_days": int(horizon_days),
        "code": ctx["code"],
        "name": ctx["name"],
        "industry": ctx["industry"],
        "stance": "看多研究" if str(stance).lower() not in ("bear", "short", "空", "看空") else "偏空警戒",
        "thesis": thesis.strip(),
        "notes": notes.strip(),
        "tags": tags or ([ctx["chain"]["name"]] if ctx.get("chain") else [ctx["industry"]]),
        "status": "active",
        "source_quote": quote_s,
        "evidence_type": ev_type,
        "proof_count": 1 if (ev_type == "EXTRACTED" and quote_s) else 0,
        "confidence": conf,
        "decay_state": "active",
        "rule_ids": r_ids,
        "entry_snapshot": _entry_snapshot(store, ctx),
        "kill_switches": ks,
    }
    assert_clean_debate(entry)
    entry["fingerprint"] = judgement.fingerprint(entry)
    with _locked_ledger_file(path):
        try:
            entries = load_thesis_ledger(path, strict=True)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        entries.insert(0, entry)
        save_thesis_ledger(entries, path)
    return {"ok": True, "entry": entry, "total_entries": len(entries)}


def revise_thesis_entry(store: Store, *, entry_id: str, expected_version: int,
                        kill_switches: list[dict[str, Any]], path: Path = THESIS_LEDGER_PATH) -> dict[str, Any]:
    """以最新快照為新版本基準，保留舊條件及改版當下的核對結果。"""
    with _locked_ledger_file(path):
        try:
            entries = load_thesis_ledger(path, strict=True)
            rules = judgement.normalize(kill_switches)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        matches = [e for e in entries if e.get("id") == entry_id]
        if not entry_id or len(matches) != 1:
            return {"ok": False, "error": "找不到唯一論點編號"}
        entry = matches[0]
        if (not judgement.intact(entry) or type(expected_version) is not int
                or entry.get("version", 1) != expected_version):
            return {"ok": False, "error": "版本不符，請重新核對"}
        try:
            judgement.require_changed_conditions(entry.get("kill_switches"), rules)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        ctx = _build_stock_context(store, entry["code"])
        if not ctx:
            return {"ok": False, "error": "缺少本機資料，無法建立新版基準"}
        last_check = judgement.recheck(entry, ctx)
        history = entry.pop("history", [])
        prior = dict(entry, version=expected_version, last_check=last_check)
        prior.pop("fingerprint", None)
        stamp = dt.datetime.now(judgement.TAIPEI)
        entry.update(version=expected_version + 1, history=[*history, prior],
                     recorded_at=stamp.isoformat(), created_at=stamp.date().isoformat(),
                     kill_switches=rules, condition_source="explicit",
                     entry_snapshot=_entry_snapshot(store, ctx))
        entry["fingerprint"] = judgement.fingerprint(entry)
        save_thesis_ledger(entries, path)
    return {"ok": True, "entry": entry}


def audit_thesis_ledger(
    store: Store | None = None,
    *,
    path: Path = THESIS_LEDGER_PATH,
    filter_code: str | None = None,
) -> dict[str, Any]:
    """拿本機最新 market.db 數據自動對已存論點卡對答案：判定「仍成立 / 要重看 / 證據不足」，
    並以建卡同一基準商品、日期對齊檢核、除權息還原（或未還原標記）計算超額報酬與 ±2% 中性帶。
    """
    store = store or Store()
    entries = load_thesis_ledger(path, strict=True)
    if filter_code:
        fc = str(filter_code).strip()
        entries = [e for e in entries if str(e.get("code") or "").strip() == fc]
    audited: list[dict[str, Any]] = []
    ctx_cache: dict[str, dict[str, Any] | None] = {}
    default_bm_code, _ = _lookup_benchmark_series(store)
    bm_cache: dict[str, list[tuple[str, float]]] = {}

    def _get_bm(bm_c: str) -> list[tuple[str, float]]:
        k = str(bm_c or "").strip().upper()
        if k not in bm_cache:
            bm_cache[k] = _lookup_specific_benchmark(store, k)
        return bm_cache[k]

    for e in entries:
        code = e["code"]
        if code not in ctx_cache:
            ctx_cache[code] = _build_stock_context(store, code)
        ctx = ctx_cache[code]
        result = judgement.recheck(e, ctx)
        es = e.get("entry_snapshot") or {}
        target_bm = str(es.get("benchmark_code") or default_bm_code)
        bm_series = _get_bm(target_bm)
        bm_latest_date = bm_series[-1][0] if bm_series else None
        bm_latest = bm_series[-1][1] if bm_series else None

        if not ctx:
            audited.append({
                **e,
                **result,
                "price_change_pct": None,
                "benchmark_code": target_bm,
                "benchmark_change_pct": None,
                "excess_return_pct": None,
                "excess_band": "無基準資料",
                "return_basis": "unavailable",
            })
            continue

        entry_date = str(es.get("price_date") or e.get("created_at") or "")
        stock_date = ctx.get("price_date")
        # 除權息還原係數：有 crash_adj 則算含息還原報酬；無還原係數但有除權息日則顯式標記未還原
        stk_mult, stk_adj_n, stk_unadj_ex = _adj_factor_between(store, code, entry_date, stock_date or "")
        px_chg_raw: float | None = None
        if ctx.get("price") and es.get("price") and es["price"] > 0:
            px_chg_raw = ((float(ctx["price"]) * stk_mult) / float(es["price"]) - 1.0) * 100.0
        px_chg = round(px_chg_raw, 1) if px_chg_raw is not None else None

        # 基準比對：僅限同一商品（target_bm），並檢核基準最新日期是否落後個股超過 5 個日曆日
        gap_days = _date_gap_days(stock_date, bm_latest_date)
        bm_stale = (gap_days is not None and gap_days > BENCHMARK_MAX_LAG_DAYS)
        bm_entry = es.get("benchmark_price")
        bm_entry_date = es.get("benchmark_date") or str(e.get("created_at") or "")
        if bm_entry is None:
            bm_entry_date_found, bm_entry = _price_on_or_before(bm_series, str(e.get("created_at") or ""))
            if bm_entry_date_found:
                bm_entry_date = bm_entry_date_found

        bm_mult, bm_adj_n, bm_unadj_ex = (
            _adj_factor_between(store, target_bm, str(bm_entry_date or ""), bm_latest_date or "")
            if target_bm != "TAIEX"
            else (1.0, 0, False)
        )
        bm_chg_raw: float | None = None
        if (not bm_stale) and bm_latest is not None and bm_entry and float(bm_entry) > 0:
            bm_chg_raw = ((bm_latest * bm_mult) / float(bm_entry) - 1.0) * 100.0
        bm_chg = round(bm_chg_raw, 1) if bm_chg_raw is not None else None

        # 用未四捨五入原始值相減再取位（消除雙重四捨五入邊界漂移）
        excess_pct = round(px_chg_raw - bm_chg_raw, 1) if (px_chg_raw is not None and bm_chg_raw is not None) else None
        if stk_unadj_ex or bm_unadj_ex:
            return_basis = "price_return_unadjusted_ex_div"
            excess_band = "期間含除權息(未還原)"
        else:
            return_basis = "total_return_adjusted" if (stk_adj_n > 0 or bm_adj_n > 0) else "price_return"
            if bm_stale:
                excess_band = "無基準資料（基準停更）"
            else:
                excess_band = _classify_excess_band(excess_pct, stance=str(e.get("stance") or "看多研究"))

        # 檢核追蹤期間（horizon_days）是否已屆滿
        horizon_days = int(e.get("horizon_days") or 90)
        elapsed_days = _date_gap_days(str(e.get("created_at") or ""), stock_date or dt.date.today().isoformat())
        horizon_status = (
            f"已屆滿（{elapsed_days}/{horizon_days}天）"
            if (elapsed_days is not None and elapsed_days >= horizon_days)
            else f"觀察中（{elapsed_days or 0}/{horizon_days}天）"
        )

        cur_cy = ctx["rv"].get("cum_yoy")
        cur_gm = ctx["fm"].get("gross_margin_q")
        verdict_code = result["verdict_code"]

        if verdict_code == "falsified":
            suggested_decay = "decayed"
        elif verdict_code == "insufficient":
            suggested_decay = str(e.get("decay_state") or "active")
        elif excess_pct is not None and (
            (excess_pct <= -5.0 and "偏空" not in str(e.get("stance") or ""))
            or (excess_pct >= 5.0 and "偏空" in str(e.get("stance") or ""))
        ):
            suggested_decay = "monitoring"
        else:
            suggested_decay = str(e.get("decay_state") or "active")

        audited.append({
            **e,
            "source_quote": str(e.get("source_quote") or ""),
            "evidence_type": str(e.get("evidence_type") or "INFERRED"),
            "proof_count": int(e.get("proof_count") or 0),
            "confidence": round(float(e["confidence"]), 3) if e.get("confidence") is not None else 0.5,
            "decay_state": str(e.get("decay_state") or "active"),
            "suggested_decay_state": suggested_decay,
            "rule_ids": _normalize_rule_ids(e.get("rule_ids")),
            "current_snapshot": {
                "yoy": ctx["rv"].get("yoy"), "per_date": ctx.get("per_date"), "pe_date": ctx.get("pe_date"),
                "price": ctx["price"], "price_date": stock_date,
                "pe": ctx["pe"], "pb": ctx["pb"],
                "benchmark_code": target_bm,
                "benchmark_price": bm_latest,
                "benchmark_date": bm_latest_date,
                "cum_yoy": cur_cy, "gross_margin_q": cur_gm,
                "op_margin_q": ctx["fm"].get("op_margin_q"),
                "core_purity_pct": ctx["fm"].get("core_purity_pct"),
                "f_score": ctx["fm"].get("f_score"),
                "fin_quarter": ctx["fm"].get("fin_quarter"),
                "rev_month": ctx["rv"].get("rev_month"),
            },
            "price_change_pct": px_chg,
            "benchmark_code": target_bm,
            "benchmark_change_pct": bm_chg,
            "excess_return_pct": excess_pct,
            "excess_band": excess_band,
            "return_basis": return_basis,
            "horizon_status": horizon_status,
            **result,
        })

    return {
        "ok": True,
        "schema_version": "judgement.v1",
        "audited_at": dt.datetime.now(judgement.TAIPEI).isoformat(timespec="seconds"),
        "benchmark_code": default_bm_code,
        "neutral_band_pct": EXCESS_NEUTRAL_BAND_PCT,
        "total": len(audited),
        "falsified_count": sum(1 for x in audited if x.get("verdict_code") == "falsified"),
        "strengthened_count": 0,
        "insufficient_count": sum(x["verdict_code"] == "insufficient" for x in audited),
        "entries": audited,
        "disclaimer": DISCLAIMER,
    }


def delete_thesis_entry(entry_id: str, path: Path = THESIS_LEDGER_PATH) -> dict[str, Any]:
    with _locked_ledger_file(path):
        try:
            entries = load_thesis_ledger(path, strict=True)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        kept = [e for e in entries if e.get("id") != entry_id]
        if len(kept) == len(entries):
            return {"ok": False, "error": f"找不到論點編號 {entry_id}"}
        save_thesis_ledger(kept, path)
    return {"ok": True, "deleted_id": entry_id, "remaining": len(kept)}


# ── 四之一、活知識證據鏈與實績驅動衰退狀態機（Living Rules Ledger） ─────────────

def load_living_rules(path: Path = LIVING_RULES_PATH, *, strict: bool = True) -> list[dict[str, Any]]:
    """讀取活規則帳本；檔案不存在回傳空清單，若檔案存在但損壞則 fail-closed 拋 ValueError 防止寫入覆蓋。"""
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        if strict:
            raise ValueError(f"活規則帳本檔案損壞或無法解析，已拒絕讀寫以免覆蓋原始資料：{path}") from exc
        return []
    if isinstance(raw, dict):
        if "rules" not in raw:
            if strict and raw:
                raise ValueError(f"活規則帳本結構異常（缺少 rules 欄位）：{path}")
            return []
        rows = raw["rules"]
        if not isinstance(rows, list):
            if strict:
                raise ValueError(f"活規則帳本結構異常（rules 欄位非清單）：{path}")
            return []
    elif isinstance(raw, list):
        rows = raw
    else:
        if strict:
            raise ValueError(f"活規則帳本頂層結構異常：{path}")
        return []
    if strict and any(not (isinstance(r, dict) and str(r.get("id") or "").strip()) for r in rows):
        raise ValueError(f"活規則帳本包含缺少 id 之損壞規則條目，已拒絕讀寫以保護原始資料：{path}")
    return [r for r in rows if isinstance(r, dict) and str(r.get("id") or "").strip()]


def save_living_rules(rules: list[dict[str, Any]], path: Path = LIVING_RULES_PATH) -> None:
    payload = {"updated_at": dt.datetime.now().isoformat(timespec="seconds"), "rules": rules}
    _atomic_write_json(path, payload)


def evaluate_rule_decay(
    rule: dict[str, Any],
    *,
    ref_date: str | None = None,
    min_samples: int = MIN_DECAY_SAMPLES,
) -> dict[str, Any]:
    """純確定性活規則衰退狀態機（active -> monitoring -> decayed -> disabled）。

    設計鐵律：
    1. 低頻保護：proof_count < min_samples（預設 15 筆）時絕不自動進入 decayed / disabled，
       改依 review_due_date 標記到期人工覆審（Karpathy lint 模式）。
    2. 足量樣本（proof_count >= min_samples）時，依滾動 IC、滾動 Sharpe、平均超額報酬與實盤勝率
       執行單步確定性轉換，並同步更新信心值（0.10～0.95）。
    3. 已停用（disabled）之規則不自動重啟，須由人工呼叫 revive_living_rule 附理由覆審重啟。
    """
    if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 1:
        raise ValueError(f"min_samples 必須為正整數，收到 {min_samples!r}")

    ref_d = _resolve_ref_date(ref_date)
    ref_iso = ref_d.isoformat()
    cur_state = str(rule.get("decay_state") or "active").strip().lower()
    if cur_state not in DECAY_STATES:
        cur_state = "active"

    conf = _clamp_confidence(rule.get("confidence"), default=0.6)
    proof_count = max(0, int(rule.get("proof_count") or 0))
    wins = max(0, int(rule.get("wins") or 0))
    losses = max(0, int(rule.get("losses") or 0))
    decided = wins + losses
    win_rate = (wins / decided) if decided > 0 else None
    avg_excess = _opt_finite_float(rule.get("avg_excess_pct"), "avg_excess_pct")
    rolling_ic = _opt_finite_float(rule.get("rolling_ic"), "rolling_ic")
    rolling_sharpe = _opt_finite_float(rule.get("rolling_sharpe"), "rolling_sharpe")
    consec_weak = max(0, int(rule.get("consecutive_weak") or 0))
    review_due = str(rule.get("review_due_date") or "").strip()[:10]
    due_reached = bool(review_due and len(review_due) == 10 and review_due <= ref_iso)

    if cur_state == "disabled":
        return {
            "current_state": cur_state,
            "next_state": "disabled",
            "changed": False,
            "next_confidence": conf,
            "proof_count": proof_count,
            "win_rate_pct": round(win_rate * 100.0, 1) if win_rate is not None else None,
            "low_frequency_protected": proof_count < min_samples,
            "needs_manual_review": False,
            "severity": "disabled",
            "reasons": ["規則已處於停用狀態，須經人工覆審並附理由重啟。"],
            "evaluated_at": ref_iso,
        }

    # ── 低頻保護分支：樣本數未達門檻時禁止自動 decayed / disabled ──
    if proof_count < min_samples:
        reasons: list[str] = []
        early_warn = (
            (decided >= 3 and win_rate is not None and win_rate < 0.40 and avg_excess is not None and avg_excess < -2.0)
            or (proof_count >= 3 and consec_weak >= 2)
        )
        next_state = cur_state
        next_conf = conf
        severity = "insufficient_samples"
        if early_warn and cur_state == "active":
            next_state = "monitoring"
            next_conf = _clamp_confidence(conf - 0.04)
            severity = "early_warning"
            reasons.append(
                f"樣本數 {proof_count} < {min_samples}，但近期連續轉弱（連弱 {consec_weak} 次），先降為觀察（monitoring）且依低頻保護不自動停用。"
            )
        elif cur_state in ("decayed", "monitoring") and not early_warn and consec_weak == 0 and decided >= 3 and win_rate is not None and win_rate >= 0.60:
            next_state = "active"
            next_conf = _clamp_confidence(conf + 0.03)
            severity = "recovering"
            reasons.append(f"低頻規則近期表現回穩（勝率 {win_rate * 100.0:.1f}%），恢復為 active。")
        elif cur_state == "decayed":
            next_state = "monitoring"
            reasons.append(f"樣本數 {proof_count} < {min_samples}，依低頻保護鎖定於 monitoring 而不自動停用。")
        else:
            reasons.append(f"低頻規則樣本累積中（{proof_count}/{min_samples} 筆），依保護條款不自動停用。")

        if due_reached:
            reasons.append(f"已達定期覆審日（{review_due} <= {ref_iso}），請進行人工覆審（lint 檢視）。")

        return {
            "current_state": cur_state,
            "next_state": next_state,
            "changed": next_state != cur_state,
            "next_confidence": next_conf,
            "proof_count": proof_count,
            "win_rate_pct": round(win_rate * 100.0, 1) if win_rate is not None else None,
            "low_frequency_protected": True,
            "needs_manual_review": due_reached,
            "severity": severity,
            "reasons": reasons,
            "evaluated_at": ref_iso,
        }

    # ── 足量樣本分支（proof_count >= min_samples）：確定性衰退狀態機 ──
    severe_reasons: list[str] = []
    weak_reasons: list[str] = []
    strong_reasons: list[str] = []

    if rolling_ic is not None:
        if rolling_ic <= -0.02:
            severe_reasons.append(f"滾動 Rank IC 轉負（{rolling_ic:+.4f} <= -0.02）")
        elif rolling_ic < 0.02:
            weak_reasons.append(f"滾動 Rank IC 偏弱（{rolling_ic:+.4f} < 0.02）")
        elif rolling_ic >= 0.03:
            strong_reasons.append(f"滾動 Rank IC 正向穩定（{rolling_ic:+.4f} >= 0.03）")

    if rolling_sharpe is not None:
        if rolling_sharpe <= 0.0:
            severe_reasons.append(f"滾動 Sharpe <= 0（{rolling_sharpe:+.3f}）")
        elif rolling_sharpe < 0.4:
            weak_reasons.append(f"滾動 Sharpe 低於門檻（{rolling_sharpe:+.3f} < 0.40）")
        elif rolling_sharpe >= 0.7:
            strong_reasons.append(f"滾動 Sharpe 達標（{rolling_sharpe:+.3f} >= 0.70）")

    if avg_excess is not None:
        if avg_excess <= -3.0:
            severe_reasons.append(f"累積平均超額顯著為負（{avg_excess:+.2f}% <= -3.0%）")
        elif avg_excess < 0.0:
            weak_reasons.append(f"累積平均超額為負（{avg_excess:+.2f}% < 0%）")
        elif avg_excess >= 1.5:
            strong_reasons.append(f"累積平均超額為正（{avg_excess:+.2f}% >= 1.5%）")

    if decided >= min_samples and win_rate is not None:
        if win_rate < 0.35:
            severe_reasons.append(f"實績勝率過低（{win_rate * 100.0:.1f}% < 35.0%，n={decided}）")
        elif win_rate < 0.45:
            weak_reasons.append(f"實績勝率偏弱（{win_rate * 100.0:.1f}% < 45.0%，n={decided}）")
        elif win_rate >= 0.55:
            strong_reasons.append(f"實績勝率穩健（{win_rate * 100.0:.1f}% >= 55.0%，n={decided}）")

    next_state = cur_state
    conf_delta = 0.0
    reasons_out: list[str] = []
    severity = "neutral"

    if severe_reasons:
        severity = "severe"
        reasons_out.extend(severe_reasons)
        conf_delta = -0.10
        if cur_state == "active":
            next_state = "decayed" if consec_weak >= 2 else "monitoring"
        elif cur_state == "monitoring":
            next_state = "decayed"
        elif cur_state == "decayed":
            next_state = "disabled"
    elif weak_reasons:
        severity = "weak"
        reasons_out.extend(weak_reasons)
        conf_delta = -0.05
        if cur_state == "active":
            next_state = "monitoring"
        elif cur_state == "monitoring":
            next_state = "decayed" if consec_weak >= 2 else "monitoring"
        elif cur_state == "decayed":
            next_state = "disabled" if consec_weak >= 4 else "decayed"
    elif strong_reasons:
        severity = "strong"
        reasons_out.extend(strong_reasons)
        conf_delta = 0.04
        if cur_state == "decayed":
            next_state = "monitoring"
        elif cur_state == "monitoring":
            next_state = "active"
        else:
            next_state = "active"
    else:
        reasons_out.append("各項實證指標位於中性區間，維持現行狀態。")

    if due_reached and next_state != "disabled":
        reasons_out.append(f"已達定期覆審日（{review_due} <= {ref_iso}），建議排入例行覆核。")

    return {
        "current_state": cur_state,
        "next_state": next_state,
        "changed": next_state != cur_state,
        "next_confidence": _clamp_confidence(conf + conf_delta),
        "proof_count": proof_count,
        "win_rate_pct": round(win_rate * 100.0, 1) if win_rate is not None else None,
        "low_frequency_protected": False,
        "needs_manual_review": due_reached and next_state != "disabled",
        "severity": severity,
        "reasons": reasons_out,
        "evaluated_at": ref_iso,
    }


def add_living_rule(
    *,
    name: str,
    rule_text: str,
    source_quote: str,
    category: str = "screening",
    evidence_type: str = "INFERRED",
    confidence: float = 0.6,
    review_interval_days: int = DEFAULT_REVIEW_INTERVAL_DAYS,
    rule_id: str | None = None,
    tags: list[str] | None = None,
    linked_factor: str | None = None,
    ref_date: str | None = None,
    path: Path = LIVING_RULES_PATH,
) -> dict[str, Any]:
    """建立一條帶原文出處（source_quote）與證據等級（EXTRACTED/INFERRED）之原子活規則。"""
    nm = str(name or "").strip()
    rt = str(rule_text or "").strip()
    sq = str(source_quote or "").strip()
    if not nm or not rt:
        raise ValueError("name 與 rule_text 不可為空")
    if not sq:
        raise ValueError("source_quote 不可為空（須記錄規則來源原文、回測報告或覆盤依據）")
    cat = str(category or "screening").strip().lower()
    if cat not in RULE_CATEGORIES:
        raise ValueError(f"category 僅支援 {RULE_CATEGORIES}，收到 {category!r}")
    ev_type = _normalize_evidence_type(evidence_type, default="INFERRED")
    conf = _clamp_confidence(confidence, default=0.6)
    interval = max(7, min(365, int(review_interval_days)))

    today_d = _resolve_ref_date(ref_date)
    due_iso = (today_d + dt.timedelta(days=interval)).isoformat()
    rid = str(rule_id or "").strip() or f"rule_{uuid.uuid4().hex[:8]}"

    rule = {
        "id": rid,
        "name": nm,
        "category": cat,
        "rule_text": rt,
        "source_quote": sq,
        "evidence_type": ev_type,
        "linked_factor": str(linked_factor).strip() if linked_factor else None,
        "tags": [str(t).strip() for t in (tags or []) if str(t).strip()],
        "created_at": today_d.isoformat(),
        "updated_at": today_d.isoformat(),
        "review_interval_days": interval,
        "review_due_date": due_iso,
        "proof_count": 0,
        "wins": 0,
        "losses": 0,
        "excess_obs_count": 0,
        "avg_excess_pct": None,
        "rolling_ic": None,
        "rolling_icir": None,
        "rolling_sharpe": None,
        "consecutive_weak": 0,
        "confidence": conf,
        "decay_state": "active",
        "needs_manual_review": False,
        "last_evaluated_at": today_d.isoformat(),
        "history": [
            {
                "date": today_d.isoformat(),
                "event": "created",
                "from_state": None,
                "to_state": "active",
                "evidence_type": ev_type,
                "note": sq[:160],
            }
        ],
    }
    assert_clean_debate(rule)
    with _locked_ledger_file(path):
        try:
            rules = load_living_rules(path, strict=True)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if any(r.get("id") == rid for r in rules):
            return {"ok": False, "error": f"活規則編號 {rid} 已存在，請更換 rule_id。"}
        rules.insert(0, rule)
        save_living_rules(rules, path)
    return {"ok": True, "rule": rule, "total_rules": len(rules)}


def record_rule_evidence(
    rule_id: str,
    *,
    outcome: str = "neutral",
    excess_pct: float | None = None,
    rolling_ic: float | None = None,
    rolling_icir: float | None = None,
    rolling_sharpe: float | None = None,
    evidence_quote: str = "",
    source: str = "",
    evidence_type: str = "EXTRACTED",
    sample_increment: int = 1,
    advance_weak_streak: bool = True,
    advance_state: bool = True,
    extra_rule_fields: dict[str, Any] | None = None,
    ref_date: str | None = None,
    min_samples: int = MIN_DECAY_SAMPLES,
    path: Path = LIVING_RULES_PATH,
) -> dict[str, Any]:
    """將一筆回測、因子 IC 或真實對帳單實績證據灌入活規則，並以確定性狀態機更新衰退狀態。

    安全防呆：
    - 嚴格拒收空白證據（neutral 且無量化指標亦無 evidence_quote），防止空刷次數解除低頻保護。
    - 僅具實質勝負（win/loss）或量化績效指標之證據才累加 proof_count 並允許升級為 EXTRACTED。
    - 全程持跨執行緒／跨程序檔案鎖執行「讀 → 改 → 原子寫回」，損壞帳本 fail-closed 拒覆寫。
    """
    out_k = str(outcome or "neutral").strip().lower()
    if out_k not in ("win", "loss", "neutral", "metric_update"):
        raise ValueError(f"outcome 僅支援 win / loss / neutral / metric_update，收到 {outcome!r}")
    ev_type = _normalize_evidence_type(evidence_type, default="EXTRACTED")
    ex_v = _opt_finite_float(excess_pct, "excess_pct")
    ic_v = _opt_finite_float(rolling_ic, "rolling_ic")
    icir_v = _opt_finite_float(rolling_icir, "rolling_icir")
    sh_v = _opt_finite_float(rolling_sharpe, "rolling_sharpe")
    if isinstance(sample_increment, bool) or not isinstance(sample_increment, int) or sample_increment < 0:
        raise ValueError(f"sample_increment 必須為非負整數，收到 {sample_increment!r}")

    quote_clean = str(evidence_quote or "").strip()
    has_metric = any(v is not None for v in (ex_v, ic_v, icir_v, sh_v))
    if out_k == "neutral" and not has_metric and not quote_clean:
        raise ValueError("空白證據已攔截：請提供具體 outcome（win/loss）、至少一項量化指標或非空 evidence_quote")
    if out_k == "metric_update" and not has_metric:
        raise ValueError("outcome='metric_update' 時至少須提供一項量化指標（excess_pct / rolling_ic / rolling_icir / rolling_sharpe）")

    is_substantive = (out_k in ("win", "loss")) or has_metric
    eff_inc = sample_increment if is_substantive else 0

    rid = str(rule_id or "").strip()
    ref_iso = _resolve_ref_date(ref_date).isoformat()

    with _locked_ledger_file(path):
        try:
            rules = load_living_rules(path, strict=True)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        idx = next((i for i, r in enumerate(rules) if r.get("id") == rid), None)
        if idx is None:
            return {"ok": False, "error": f"找不到活規則編號 {rid}"}

        rule = dict(rules[idx])
        rule["proof_count"] = int(rule.get("proof_count") or 0) + eff_inc
        if out_k == "win":
            rule["wins"] = int(rule.get("wins") or 0) + 1
        elif out_k == "loss":
            rule["losses"] = int(rule.get("losses") or 0) + 1

        if ex_v is not None:
            prev_n = int(rule.get("excess_obs_count") or 0)
            prev_avg = _opt_finite_float(rule.get("avg_excess_pct"), "avg_excess_pct")
            if prev_n > 0 and prev_avg is not None:
                new_avg = (prev_avg * prev_n + ex_v) / (prev_n + 1)
            else:
                new_avg = ex_v
            rule["excess_obs_count"] = prev_n + 1
            rule["avg_excess_pct"] = round(new_avg, 3)

        if ic_v is not None:
            rule["rolling_ic"] = round(ic_v, 4)
        if icir_v is not None:
            rule["rolling_icir"] = round(icir_v, 3)
        if sh_v is not None:
            rule["rolling_sharpe"] = round(sh_v, 3)

        # 判定本次事件本身是否屬於走弱觀察，以驅動 consecutive_weak 計數器（原地重算不重複累積）
        if advance_weak_streak and is_substantive:
            metric_weak = (
                (ic_v is not None and ic_v < 0.02)
                or (sh_v is not None and sh_v < 0.4)
                or (ex_v is not None and ex_v < 0.0)
            )
            metric_strong = (
                (ic_v is not None and ic_v >= 0.03)
                or (sh_v is not None and sh_v >= 0.7)
                or (ex_v is not None and ex_v >= 1.5)
            )
            consec = int(rule.get("consecutive_weak") or 0)
            if out_k == "loss" or (out_k in ("metric_update", "neutral") and metric_weak):
                consec += 1
            elif out_k == "win" or (out_k == "metric_update" and metric_strong and not metric_weak):
                consec = 0
            rule["consecutive_weak"] = consec

        # 僅在具備實質勝負或量化數據且標示 EXTRACTED 時升級證據等級
        if is_substantive and ev_type == "EXTRACTED":
            rule["evidence_type"] = "EXTRACTED"

        if extra_rule_fields:
            for fk_ex, fv_ex in extra_rule_fields.items():
                rule[fk_ex] = fv_ex

        # 僅具實質勝負或量化數據且允許推進時才重推衰退狀態；純文字備忘只留痕不推進衰退或扣信心
        should_advance = bool(advance_state and is_substantive)
        ev_res = evaluate_rule_decay(rule, ref_date=ref_iso, min_samples=min_samples)
        prev_state = str(rule.get("decay_state") or "active")
        if should_advance:
            rule["decay_state"] = ev_res["next_state"]
            rule["confidence"] = ev_res["next_confidence"]
        rule["needs_manual_review"] = ev_res["needs_manual_review"]
        rule["last_evaluated_at"] = ref_iso
        rule["updated_at"] = ref_iso

        ev_kind = "evidence" if should_advance else ("memo" if not is_substantive else "metric_revision")
        hist = list(rule.get("history") or [])
        hist.append({
            "date": ref_iso,
            "event": ev_kind,
            "outcome": out_k,
            "source": str(source or "").strip() or "manual",
            "evidence_type": ev_type if is_substantive else "INFERRED",
            "sample_increment": eff_inc,
            "excess_pct": round(ex_v, 3) if ex_v is not None else None,
            "rolling_ic": round(ic_v, 4) if ic_v is not None else None,
            "rolling_icir": round(icir_v, 3) if icir_v is not None else None,
            "rolling_sharpe": round(sh_v, 3) if sh_v is not None else None,
            "from_state": prev_state,
            "to_state": rule["decay_state"],
            "quote": quote_clean[:180],
            "reasons": ev_res["reasons"],
        })
        rule["history"] = hist[-_MAX_RULE_HISTORY:]

        assert_clean_debate(rule)
        rules[idx] = rule
        save_living_rules(rules, path)
    return {"ok": True, "rule": rule, "evaluation": ev_res}


def revive_living_rule(
    rule_id: str,
    *,
    reason: str,
    target_state: str = "monitoring",
    review_interval_days: int | None = None,
    ref_date: str | None = None,
    path: Path = LIVING_RULES_PATH,
) -> dict[str, Any]:
    """人工覆審重啟已衰退或已停用之活規則（預設先回到 monitoring 觀察，強制附重啟理由留痕）。"""
    rsn = str(reason or "").strip()
    if not rsn:
        raise ValueError("人工重啟規則必須提供 reason 說明覆審依據")
    tgt = str(target_state or "monitoring").strip().lower()
    if tgt not in ("monitoring", "active"):
        raise ValueError(f"target_state 僅支援 monitoring 或 active，收到 {target_state!r}")

    rid = str(rule_id or "").strip()
    ref_d = _resolve_ref_date(ref_date)
    ref_iso = ref_d.isoformat()

    with _locked_ledger_file(path):
        try:
            rules = load_living_rules(path, strict=True)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        idx = next((i for i, r in enumerate(rules) if r.get("id") == rid), None)
        if idx is None:
            return {"ok": False, "error": f"找不到活規則編號 {rid}"}

        rule = dict(rules[idx])
        prev_state = str(rule.get("decay_state") or "active")
        interval = max(7, min(365, int(review_interval_days or rule.get("review_interval_days") or DEFAULT_REVIEW_INTERVAL_DAYS)))

        rule["decay_state"] = tgt
        rule["consecutive_weak"] = 0
        rule["confidence"] = _clamp_confidence(max(float(rule.get("confidence") or 0.4), 0.45))
        rule["review_interval_days"] = interval
        rule["review_due_date"] = (ref_d + dt.timedelta(days=interval)).isoformat()
        rule["needs_manual_review"] = False
        rule["last_evaluated_at"] = ref_iso
        rule["updated_at"] = ref_iso

        hist = list(rule.get("history") or [])
        hist.append({
            "date": ref_iso,
            "event": "manual_revive",
            "from_state": prev_state,
            "to_state": tgt,
            "note": rsn[:200],
        })
        rule["history"] = hist[-_MAX_RULE_HISTORY:]

        assert_clean_debate(rule)
        rules[idx] = rule
        save_living_rules(rules, path)
    return {"ok": True, "rule": rule}


def sync_ic_scorecard_to_rules(
    scorecard: dict[str, Any],
    *,
    ref_date: str | None = None,
    create_missing: bool = False,
    min_samples: int = MIN_DECAY_SAMPLES,
    path: Path = LIVING_RULES_PATH,
) -> dict[str, Any]:
    """將 compute_ic_scorecard 產出之 PIT 因子 Spearman IC/ICIR 實證結果確定性同步至活規則。

    設計防呆：
    - 嚴格區分獨立期數增量：僅當 periods > 歷史已同步最大期數時才累加 proof_count；
      同 periods 重播或交替修訂數值時 sample_increment=0 且不疊加 consecutive_weak，絕不擊穿低頻 15 筆保護。
    - ICIR 獨立寫入 rolling_icir，絕不寫入 rolling_sharpe 造成單一因子檢驗被雙重計罰。
    """
    factors = scorecard.get("factors") or []
    ref_iso = _resolve_ref_date(ref_date).isoformat()
    horizon_note = str(scorecard.get("horizon") or "PIT 1Q 橫截面檢驗")
    updated: list[dict[str, Any]] = []
    skipped: list[str] = []

    with _locked_ledger_file(path):
        try:
            load_living_rules(path, strict=True)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        for row in factors:
            fk = str(row.get("factor") or "").strip()
            periods = int(row.get("periods") or 0)
            mean_ic = row.get("mean_ic")
            icir = row.get("icir")
            if not fk or periods <= 0 or mean_ic is None:
                skipped.append(fk or "unknown")
                continue

            rules = load_living_rules(path, strict=True)
            matched = [r for r in rules if r.get("linked_factor") == fk]
            if not matched and create_missing:
                rid = f"factor_{fk}"
                add_living_rule(
                    name=f"基本面因子：{row.get('label') or fk}",
                    rule_text=f"PIT 季報橫截面排序因子 {fk}（{row.get('label') or fk}）作為選股評分依據。",
                    source_quote=f"compute_ic_scorecard（{horizon_note}，有效期數 {periods}）",
                    category="screening",
                    evidence_type="EXTRACTED",
                    confidence=0.6,
                    rule_id=rid,
                    linked_factor=fk,
                    ref_date=ref_iso,
                    path=path,
                )
                rules = load_living_rules(path, strict=True)
                matched = [r for r in rules if r.get("linked_factor") == fk]

            for r in matched:
                sync_key = f"{fk}:{periods}:{round(float(mean_ic), 4)}:{icir}"
                # 偵測舊版帳本（曾誤將 icir 寫入 rolling_sharpe 而缺 rolling_icir）：須於同步時單次原子清回 None 並遷移為 rolling_icir
                hist_rows = r.get("history") or []
                has_ic_sh = any(h.get("source") == "ic_scorecard" and h.get("rolling_sharpe") is not None for h in hist_rows)
                has_real_sh = any(h.get("source") != "ic_scorecard" and h.get("rolling_sharpe") is not None for h in hist_rows)
                needs_legacy_sh_clean = bool(
                    r.get("rolling_icir") is None
                    and r.get("rolling_sharpe") is not None
                    and has_ic_sh
                    and not has_real_sh
                )
                if r.get("last_synced_ic_key") == sync_key and not needs_legacy_sh_clean:
                    skipped.append(str(r["id"]))
                    continue
                prev_periods = int(r.get("last_synced_ic_periods") or 0)
                has_new_periods = periods > prev_periods
                inc = (periods - prev_periods) if has_new_periods else 0
                extra_fields: dict[str, Any] = {
                    "last_synced_ic_key": sync_key,
                    "last_synced_ic_periods": max(prev_periods, periods),
                }
                if needs_legacy_sh_clean:
                    extra_fields["rolling_sharpe"] = None
                # 單次原子落盤：證據與 last_synced_ic_key / last_synced_ic_periods 同批寫入，消除中斷重試重複計數風險
                res = record_rule_evidence(
                    str(r["id"]),
                    outcome="metric_update",
                    rolling_ic=float(mean_ic),
                    rolling_icir=float(icir) if icir is not None else None,
                    evidence_quote=f"PIT 因子計分卡（{periods} 期，平均 IC {float(mean_ic):+.4f}，ICIR {icir}）",
                    source="ic_scorecard",
                    evidence_type="EXTRACTED",
                    sample_increment=inc,
                    advance_weak_streak=has_new_periods,
                    advance_state=has_new_periods,
                    extra_rule_fields=extra_fields,
                    ref_date=ref_iso,
                    min_samples=min_samples,
                    path=path,
                )
                if res.get("ok"):
                    updated.append({
                        "rule_id": r["id"],
                        "factor": fk,
                        "decay_state": res["rule"]["decay_state"],
                        "proof_count": res["rule"]["proof_count"],
                    })

    return {"ok": True, "updated": updated, "skipped": skipped, "synced_at": ref_iso}


def sync_backtest_to_rule(
    rule_id: str,
    backtest_res: dict[str, Any],
    *,
    ref_date: str | None = None,
    min_samples: int = MIN_DECAY_SAMPLES,
    path: Path = LIVING_RULES_PATH,
) -> dict[str, Any]:
    """將 sim_engine / strategy_spec（含 run_custom_signals / run_custom_weights）回測結果確定性灌入指定活規則。"""
    perf = backtest_res.get("metrics") or backtest_res.get("primary_portfolio") or {}
    tstats = backtest_res.get("trade_stats") or {}
    tsum = backtest_res.get("trade_summary") or {}
    if not perf and not tstats and not tsum:
        return {"ok": False, "error": "回測結果缺少 metrics / primary_portfolio / trade_stats 欄位，無法建立規則實證紀錄。"}

    sharpe = _opt_finite_float(perf.get("sharpe"), "sharpe")
    ex_pp = _opt_finite_float(perf.get("excess_cagr_pp"), "excess_cagr_pp")
    cagr = _opt_finite_float(perf.get("cagr_pct"), "cagr_pct")
    bm_cagr = _opt_finite_float(perf.get("bm_cagr_pct"), "bm_cagr_pct")
    tot_ret = _opt_finite_float(perf.get("total_return_pct"), "total_return_pct")
    bm_ret = _opt_finite_float(perf.get("bm_total_return_pct"), "bm_total_return_pct")
    excess_pct: float | None = None
    if ex_pp is not None:
        excess_pct = round(ex_pp, 3)
    elif cagr is not None and bm_cagr is not None:
        excess_pct = round(cagr - bm_cagr, 3)
    elif tot_ret is not None and bm_ret is not None:
        excess_pct = round(tot_ret - bm_ret, 3)

    if sharpe is None and excess_pct is None:
        return {"ok": False, "error": "回測結果缺少有效的 sharpe 或超額報酬數據，無法寫入規則實證。"}

    # 顯式 is not None 優先序讀取真實樣本數（保留 0 筆成交不誤退回 1，並支援 sim_engine.trade_summary.closed_trades）
    raw_trades: Any = None
    for cand in (
        tsum.get("closed_trades"),
        perf.get("accepted_trades"),
        tstats.get("trades"),
        perf.get("trades_count"),
        perf.get("rebalance_count"),
    ):
        if cand is not None:
            raw_trades = cand
            break
    if raw_trades is None:
        sample_inc = 1
    else:
        sample_inc = max(0, min(int(raw_trades), 200))
    has_samples = sample_inc > 0

    sg = backtest_res.get("stat_guard") or perf.get("stat_guard") or {}
    dsr_val = sg.get("dsr") if sg.get("dsr") is not None else (sg.get("deflated_sharpe") or {}).get("dsr")
    preset_name = str(
        (backtest_res.get("spec") or {}).get("name")
        or (backtest_res.get("spec") or {}).get("preset")
        or backtest_res.get("preset")
        or backtest_res.get("title")
        or "backtest"
    )
    quote = (
        f"回測 {preset_name}：Sharpe {sharpe if sharpe is not None else '—'}，"
        f"超額 {f'{excess_pct:+.2f}%' if excess_pct is not None else '—'}，"
        f"DSR {dsr_val if dsr_val is not None else '—'}（樣本增量 {sample_inc}）"
    )
    return record_rule_evidence(
        rule_id,
        outcome="metric_update",
        excess_pct=excess_pct if has_samples else None,
        rolling_sharpe=sharpe if has_samples else None,
        evidence_quote=quote,
        source=f"backtest:{preset_name}",
        evidence_type="EXTRACTED",
        sample_increment=sample_inc,
        advance_weak_streak=has_samples,
        advance_state=has_samples,
        ref_date=ref_date,
        min_samples=min_samples,
        path=path,
    ) if has_samples else record_rule_evidence(
        rule_id,
        outcome="neutral",
        evidence_quote=f"{quote}（0 筆交易，僅留紀錄不累加實證次數）",
        source=f"backtest:{preset_name}",
        evidence_type="INFERRED",
        sample_increment=0,
        advance_weak_streak=False,
        advance_state=False,
        ref_date=ref_date,
        min_samples=min_samples,
        path=path,
    )


def audit_living_rules(
    *,
    path: Path = LIVING_RULES_PATH,
    ref_date: str | None = None,
    min_samples: int = MIN_DECAY_SAMPLES,
) -> dict[str, Any]:
    """唯讀稽核所有活規則的當前衰退狀態、低頻保護狀態與到期人工覆審清單。"""
    ref_iso = _resolve_ref_date(ref_date).isoformat()
    rules = load_living_rules(path)
    state_counts = {st_k: 0 for st_k in DECAY_STATES}
    evidence_counts = {ev_k: 0 for ev_k in EVIDENCE_TYPES}
    due_for_review: list[dict[str, Any]] = []
    audited_rules: list[dict[str, Any]] = []

    for r in rules:
        ev = evaluate_rule_decay(r, ref_date=ref_iso, min_samples=min_samples)
        st_k = str(r.get("decay_state") or "active")
        if st_k in state_counts:
            state_counts[st_k] += 1
        ev_k = str(r.get("evidence_type") or "INFERRED").upper()
        if ev_k in evidence_counts:
            evidence_counts[ev_k] += 1
        item = {
            **r,
            "live_evaluation": ev,
        }
        audited_rules.append(item)
        if ev["needs_manual_review"]:
            due_for_review.append({
                "id": r["id"],
                "name": r.get("name"),
                "review_due_date": r.get("review_due_date"),
                "proof_count": ev["proof_count"],
                "low_frequency_protected": ev["low_frequency_protected"],
            })

    res = {
        "ok": True,
        "audited_at": ref_iso,
        "min_decay_samples": min_samples,
        "total": len(audited_rules),
        "state_counts": state_counts,
        "evidence_counts": evidence_counts,
        "due_for_review_count": len(due_for_review),
        "due_for_review": due_for_review,
        "rules": audited_rules,
        "disclaimer": DISCLAIMER,
    }
    assert_clean_debate(res)
    return res


def format_living_rules_markdown(audit_res: dict[str, Any]) -> str:
    sc = audit_res.get("state_counts") or {}
    ec = audit_res.get("evidence_counts") or {}
    L = [
        f"# UAnalyze 活知識證據鏈與衰退狀態帳本（稽核日 {audit_res.get('audited_at', '')}）",
        "",
        f"- 總規則數：**{audit_res.get('total', 0)}** ｜ active **{sc.get('active', 0)}** ｜ monitoring **{sc.get('monitoring', 0)}** ｜ decayed **{sc.get('decayed', 0)}** ｜ disabled **{sc.get('disabled', 0)}**",
        f"- 證據分層：EXTRACTED（實證硬數據）**{ec.get('EXTRACTED', 0)}** ｜ INFERRED（經驗推論）**{ec.get('INFERRED', 0)}** ｜ 到期人工覆審：**{audit_res.get('due_for_review_count', 0)}** 條（低頻門檻 < {audit_res.get('min_decay_samples', MIN_DECAY_SAMPLES)} 筆不自動停用）",
        "",
    ]
    rules = audit_res.get("rules") or []
    if not rules:
        L.append("> 目前尚未登記任何活知識規則；可使用 `python -X utf8 -m holdings.research_lab rules add ...` 或 MCP `uanalyze_thesis_ledger(action='rule_add')` 寫入。")
    else:
        L += [
            "| 編號 | 規則名稱 | 分類 | 狀態 | 建議狀態 | 證據型別 | 樣本數 | 信心 | 平均超額 | IC / Sharpe | 覆審日 |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | ---: | ---: | ---: | :--- | :--- |",
        ]
        for r in rules:
            ev = r.get("live_evaluation") or {}
            ex_s = f"{r['avg_excess_pct']:+.2f}%" if r.get("avg_excess_pct") is not None else "—"
            ic_s = f"{r['rolling_ic']:+.3f}" if r.get("rolling_ic") is not None else "—"
            sh_s = f"{r['rolling_sharpe']:+.2f}" if r.get("rolling_sharpe") is not None else "—"
            due_mark = " (到期)" if ev.get("needs_manual_review") else ""
            L.append(
                f"| `{r['id']}` | {r.get('name', '')} | {r.get('category', '')} | **{r.get('decay_state', 'active')}** "
                f"| {ev.get('next_state', r.get('decay_state', 'active'))} | `{r.get('evidence_type', 'INFERRED')}` "
                f"| {int(r.get('proof_count') or 0)} | {float(r.get('confidence') or 0.5):.2f} | {ex_s} "
                f"| {ic_s} / {sh_s} | {r.get('review_due_date', '—')}{due_mark} |"
            )
        L.append("")
        for r in rules:
            ev = r.get("live_evaluation") or {}
            L.append(f"- **`{r['id']}` {r.get('name', '')}**：{r.get('rule_text', '')}")
            L.append(f"  - 原文出處：`{r.get('source_quote', '')}`")
            if ev.get("reasons"):
                L.append(f"  - 狀態判讀：{'；'.join(ev['reasons'])}")
    L += ["", f"※ {audit_res.get('disclaimer', DISCLAIMER)}"]
    out = "\n".join(L)
    assert_clean_debate(out)
    return out


# ── 四之二、ai-hedge-fund 風格「因子與分析師 Spearman Rank IC 計分卡」 ──────────

def _average_ranks(vals: list[float]) -> list[float]:
    """純標準庫平手平均秩次（Tie-aware Average Ranking），供精準計算 Spearman Rank IC。"""
    n = len(vals)
    indexed = sorted(enumerate(vals), key=lambda x: x[1])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_r = 0.5 * (i + j) + 1.0
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = avg_r
        i = j + 1
    return ranks


def spearman_rank_ic(xs: list[float], ys: list[float]) -> float | None:
    """計算橫截面 Spearman 秩相關係數（Information Coefficient, IC）。"""
    n = len(xs)
    if n < 5 or n != len(ys):
        return None
    rx = _average_ranks(xs)
    ry = _average_ranks(ys)
    mx = sum(rx) / n
    my = sum(ry) / n
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    if sxx <= 1e-12 or syy <= 1e-12:
        return None
    sxy = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    return sxy / math.sqrt(sxx * syy)


_IC_FACTORS: tuple[tuple[str, str], ...] = (
    ("gm_yoy_pp", "毛利率年增（定價權改善）"),
    ("om_yoy_pp", "營益率年增（本業營運槓桿）"),
    ("rev_q_yoy_pct", "單季營收年增（成長動能）"),
    ("roic_approx_pct", "TTM ROIC 近似（資本效率）"),
    ("opex_dilution_pp", "費用率稀釋（營業費用飛輪）"),
    ("f_score", "Piotroski F-Score（財務排雷）"),
)


def compute_ic_scorecard(
    store: Store | None = None,
    *,
    ledger_audit: dict[str, Any] | None = None,
    ledger_path: Path = THESIS_LEDGER_PATH,
    min_cross_section: int = 30,
    min_market_coverage: int = 1200,
) -> dict[str, Any]:
    """計算 PIT 季報因子橫截面 Spearman IC / ICIR 計分卡 ＋ 研究論點時光機命中率計分卡。

    方法論與限制（誠實揭露）：
    - 已同步至 fin_filing_dates 的個股採用實際上傳公告日（強制 filed_date < entry_date），其餘退回法定截止日。
    - 單期橫截面僅涵蓋進出場皆有收盤價之個股（下市缺出場價標的未計入，存在輕微存活者偏誤）。
    - 權重乘數須同時通過期數 >= 8 與 6 因子 Bonferroni 多重檢定門檻（alpha = 0.05 / 6）才啟用非 1.0x 乘數。
    """
    store = store or Store()
    from .factor_lab import (
        _clean_code,
        _load_price_table,
        build_pit_snapshot,
        load_filing_dates_map,
        quarter_statutory_deadline,
        resolve_post_deadline_trading_day,
    )

    filed_map = load_filing_dates_map(store)
    use_actual = bool(filed_map)

    # 載入 fin_market 依個股整理（舊→新）與官方產業別
    fm_by_code: dict[str, list[dict[str, Any]]] = {}
    all_q_set: set[str] = set()
    for r in store.db.execute("SELECT * FROM fin_market ORDER BY code, date ASC"):
        d_row = dict(r)
        if not _clean_code(d_row.get("code") or ""):
            continue
        fm_by_code.setdefault(d_row["code"], []).append(d_row)
        all_q_set.add(d_row["date"])
    all_qs = sorted(all_q_set)

    ind_by_code: dict[str, str] = {}
    for r in store.db.execute("SELECT code, industry FROM revenue WHERE industry IS NOT NULL AND industry != '' ORDER BY date"):
        ind_by_code[r["code"]] = r["industry"]

    fprices = _load_price_table(store)
    adj_events: dict[str, list[tuple[str, float]]] = {}
    for r in store.db.execute("SELECT code, date, factor FROM crash_adj WHERE factor IS NOT NULL ORDER BY code, date ASC"):
        if plausible_adj_factor(r["factor"]):
            adj_events.setdefault(r["code"], []).append((str(r["date"]), float(r["factor"])))
    tdays = sorted(fprices.keys())

    # 對應各季法定公告後首交易日
    q_entry: dict[str, str] = {}
    for ql in all_qs:
        dl = quarter_statutory_deadline(ql)
        if not dl:
            continue
        td = resolve_post_deadline_trading_day(dl, tdays)
        if td and len(fprices.get(td) or {}) >= min_market_coverage:
            q_entry[ql] = td

    valid_qs = [q for q in all_qs if q in q_entry]
    ic_series: dict[str, list[dict[str, Any]]] = {fk: [] for fk, _ in _IC_FACTORS}

    def _adj_ret(code: str, d0: str, d1: str) -> float | None:
        p0 = (fprices.get(d0) or {}).get(code)
        p1 = (fprices.get(d1) or {}).get(code)
        if not p0 or not p1 or p0 <= 0 or p1 <= 0:
            return None
        mult = 1.0
        for ev_d, f in adj_events.get(code, ()):
            if d0 < ev_d <= d1:
                mult *= f
        return (p1 * mult / p0) - 1.0

    for idx in range(len(valid_qs) - 1):
        q0 = valid_qs[idx]
        q1 = valid_qs[idx + 1]
        d0, d1 = q_entry[q0], q_entry[q1]
        if d1 <= d0 or idx < 4:
            continue
        snap_rows = build_pit_snapshot(
            q0,
            d0,
            fm_by_code,
            fprices.get(d0) or {},
            ind_by_code,
            filed_map=filed_map,
            use_actual_filing_dates=use_actual,
        )
        if not snap_rows:
            continue
        for fk, _ in _IC_FACTORS:
            xs: list[float] = []
            ys: list[float] = []
            for ft in snap_rows:
                if ft.get("sector_type") != "general":
                    continue
                val = ft.get(fk)
                if val is None or not math.isfinite(float(val)):
                    continue
                ret = _adj_ret(ft["code"], d0, d1)
                if ret is None or not math.isfinite(ret):
                    continue
                xs.append(float(val))
                ys.append(float(ret))
            if len(xs) >= min_cross_section:
                ic = spearman_rank_ic(xs, ys)
                if ic is not None:
                    ic_series[fk].append({"quarter": q0, "n": len(xs), "ic": round(ic, 4)})

    mt_info = multiple_testing_risk(len(_IC_FACTORS), alpha=0.05)
    alpha_bonf = float(mt_info["bonferroni_alpha"])
    factor_rows: list[dict[str, Any]] = []
    for fk, flabel in _IC_FACTORS:
        pts = ic_series[fk]
        ics = [p["ic"] for p in pts]
        m = len(ics)
        if m == 0:
            factor_rows.append({
                "factor": fk,
                "label": flabel,
                "periods": 0,
                "mean_ic": None,
                "ic_std": None,
                "icir": None,
                "t_stat": None,
                "p_value": None,
                "pos_ic_rate_pct": None,
                "weight_multiplier": 1.0,
                "verdict": "樣本不足（尚未同步足夠 PIT 季別）",
            })
            continue
        mean_ic = sum(ics) / m
        ic_std = statistics.stdev(ics) if m >= 2 else 0.0
        icir = (mean_ic / ic_std) if ic_std > 1e-9 else None
        t_stat = (mean_ic / (ic_std / math.sqrt(m))) if (m >= 2 and ic_std > 1e-9) else None
        p_val = student_t_two_sided_p(t_stat, m - 1) if (t_stat is not None and m >= 2) else None
        pos_rate = round(sum(1 for x in ics if x > 0) / m * 100.0, 1)

        # 保守權重乘數（ai-hedge-fund 精神＋Bonferroni 多重比較防過擬合）
        if m >= 8 and p_val is not None and p_val < alpha_bonf and icir is not None:
            mult = round(max(0.5, min(1.5, 1.0 + 0.5 * icir)), 2)
            verdict = "通過多重檢定顯著正向（可適度加權觀察）" if mean_ic > 0 else "通過多重檢定顯著反向（須警覺反轉效應）"
        elif m < 8:
            mult = 1.0
            verdict = f"期數偏少（{m} 期 < 8），維持基準 1.0x"
        elif p_val is not None and p_val < 0.05:
            mult = 1.0
            verdict = f"未過 6 因子 Bonferroni 門檻（p={p_val:.4f} >= {alpha_bonf:.4f}），維持 1.0x"
        else:
            mult = 1.0
            verdict = "未達 5% 統計顯著（與隨機難分，維持 1.0x）"

        factor_rows.append({
            "factor": fk,
            "label": flabel,
            "periods": m,
            "mean_ic": round(mean_ic, 4),
            "ic_std": round(ic_std, 4),
            "icir": round(icir, 3) if icir is not None else None,
            "t_stat": round(t_stat, 2) if t_stat is not None else None,
            "p_value": round(p_val, 4) if p_val is not None else None,
            "pos_ic_rate_pct": pos_rate,
            "weight_multiplier": mult,
            "verdict": verdict,
        })

    factor_rows.sort(key=lambda r: -(r["icir"] if r["icir"] is not None else -999.0))

    # 論點時光機歷史命中率計分卡（排除未還原除權息與基準停更條目，並區分已屆滿期 vs 觀察中）
    la = ledger_audit if ledger_audit is not None else audit_thesis_ledger(store, path=ledger_path)
    entries = la.get("entries") or []
    scored_entries = [
        e for e in entries
        if e.get("excess_return_pct") is not None
        and e.get("return_basis") != "price_return_unadjusted_ex_div"
        and "無基準" not in str(e.get("excess_band") or "")
        and "停更" not in str(e.get("excess_band") or "")
    ]
    matured_entries = [e for e in scored_entries if str(e.get("horizon_status") or "").startswith("已屆滿")]
    eval_pool = matured_entries if len(matured_entries) >= 5 else scored_entries
    hits = 0
    signed_excess: list[float] = []
    for e in eval_pool:
        ex = float(e["excess_return_pct"])
        is_bear = "偏空" in str(e.get("stance") or "")
        s_ex = -ex if is_bear else ex
        signed_excess.append(s_ex)
        if s_ex >= EXCESS_NEUTRAL_BAND_PCT:
            hits += 1
    n_sc = len(eval_pool)
    ledger_card = {
        "total_entries": len(entries),
        "scored_entries": len(scored_entries),
        "matured_entries": len(matured_entries),
        "direction_hit_rate_pct": round(hits / n_sc * 100.0, 1) if n_sc > 0 else None,
        "mean_signed_excess_pct": round(sum(signed_excess) / n_sc, 2) if n_sc > 0 else None,
        "falsified_count": int(la.get("falsified_count") or 0),
        "status": (
            f"樣本累積中（已屆滿 {len(matured_entries)} 筆／有效對帳 {len(scored_entries)} 筆 < 5，暫不自動調權）"
            if len(matured_entries) < 5
            else f"已屆滿對帳 {len(matured_entries)} 筆，方向勝率 {round(hits / n_sc * 100.0, 1)}%"
        ),
    }

    return {
        "ok": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "horizon": "1Q (PIT 公告後首交易日至下季公告後首交易日，含除權息還原；進出場缺價標的未計入，含輕微存活者偏誤)",
        "actual_filing_dates_used": len(filed_map),
        "multiple_testing": mt_info,
        "factors": factor_rows,
        "ledger_scorecard": ledger_card,
        "disclaimer": DISCLAIMER,
    }


def format_scorecard_markdown(sc: dict[str, Any]) -> str:
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    lc = sc.get("ledger_scorecard") or {}
    L = [
        f"# UAnalyze 因子與研究論點 Spearman IC 計分卡（{sc.get('generated_at', '')}）",
        "",
        f"> **檢驗口徑**：{sc.get('horizon', '')}",
        f"> **論點時光機計分**：總筆數 {lc.get('total_entries', 0)} ｜ 有效對帳 {lc.get('scored_entries', 0)} ｜ {lc.get('status', '')}",
        "",
        "| 基本面因子（派別） | 有效期數 | 平均 Rank IC | IC 標準差 | ICIR | t 值 | p 值 | 正 IC 占比 | 建議乘數 | 客觀判讀 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for r in sc.get("factors") or []:
        L.append(
            f"| **{r['label']}** | {r['periods']} | {na(r['mean_ic'])} | {na(r['ic_std'])} "
            f"| {na(r['icir'])} | {na(r['t_stat'])} | {na(r['p_value'])} | {na(r['pos_ic_rate_pct'], '%')} "
            f"| {r['weight_multiplier']:.2f}x | {r['verdict']} |"
        )
    L += ["", f"※ {sc.get('disclaimer', DISCLAIMER)}"]
    return "\n".join(L)


# ── 五、Markdown 格式化（嚴格零 LaTeX、零買賣禁語） ───────────────────────────

def format_debate_markdown(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"無法產生思辨報告：{res.get('error', '未知錯誤')}"
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    s = res["snapshot"]
    fs = f"{s['f_score']}/{s['f_score_max']}" if s.get("f_score") is not None else "—"
    L = [
        f"# UAnalyze 5.0 買方紅藍軍思辨報告｜{res['code']} {res['name']}（{res['industry']}）",
        "",
        f"> **商業模式**：{res['business_model']} ｜ 現價 {na(s['price'], ' 元')} ｜ PE {na(s['pe'])} ｜ 反推 5 年隱含成長 {na(s['implied_g_5y_pct'], '%')} ｜ 累計營收年增 {na(s['cum_yoy'], '%')} ｜ 毛利 {na(s['gross_margin_q'], '%')} ｜ ROE {na(s['roe_ttm_pct'], '%')} ｜ 本業純度 {na(s['core_purity_pct'], '%')} ｜ F-Score {fs}",
        "",
        "## 一、唯一關鍵勝負手（The Crux）",
        f"- {res['the_crux']}",
        "",
        "## 二、正方論證（成長與護城河派）",
    ]
    for it in res["bull_case"]:
        eid = f"[{it['id']}] " if it.get("id") else ""
        L.append(f"- {eid}`[{it['tag']}]` {it['point']} *（來源：{it['cite']}）*")
    L += ["", "## 三、反方論證（空頭排雷與價值懷疑派）"]
    for it in res["bear_case"]:
        eid = f"[{it['id']}] " if it.get("id") else ""
        L.append(f"- {eid}`[{it['tag']}]` {it['point']} *（來源：{it['cite']}）*")
    L += ["", "## 四、事前驗屍（Pre-Mortem：1 年後若不如預期，最可能怎麼發生？）"]
    for pm in res["pre_mortem"]:
        L.append(f"- {pm}")
    L += ["", "## 五、建議寫入論點時光機之 3 條量化證偽線（Kill Switches）"]
    for ks in res["suggested_kill_switches"]:
        L.append(f"- **{ks['label']}**（現況：{na(ks.get('current'), ks.get('unit', ''))}）")
    L += ["", f"※ {DISCLAIMER}"]
    return "\n".join(L)


def format_h2h_markdown(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"無法產生雙股對決：{res.get('error', '未知錯誤')}"
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    a, b = res["stock_a"], res["stock_b"]
    L = [
        f"# UAnalyze 5.0 雙股二選一 PK 辯論｜{a['code']} {a['name']} vs {b['code']} {b['name']}",
        "",
        f"> **核心取捨總結**：{res['tradeoff_summary']}",
        "",
        f"| 比較維度 | {a['code']} {a['name']} | {b['code']} {b['name']} | 領先方 |",
        "| :--- | ---: | ---: | :--- |",
    ]
    for row in res["scoreboard"]:
        u = row["unit"]
        L.append(f"| {row['dimension']} | {na(row['a_val'], u)} | {na(row['b_val'], u)} | **{row['winner']}** |")
    L += [
        "",
        "## 雙方各自的唯一關鍵勝負手（The Crux）",
        f"- **{a['code']} {a['name']}**（{a['business_model']}，現價 {na(a['price'])} / PE {na(a['pe'])}）：{a['the_crux']}",
        f"- **{b['code']} {b['name']}**（{b['business_model']}，現價 {na(b['price'])} / PE {na(b['pe'])}）：{b['the_crux']}",
        "",
        f"※ {DISCLAIMER}",
    ]
    return "\n".join(L)


def format_devils_advocate_markdown(res: dict[str, Any]) -> str:
    if not res.get("ok"):
        return f"無法執行反詰：{res.get('error', '未知錯誤')}"
    L = [
        f"# UAnalyze 5.0 蘇格拉底反詰（Devil's Advocate）｜{res['code']} {res['name']}",
        "",
        f"> **你的初始立場（{res['user_stance']}）**：{res['user_thesis']}",
        f"> {res['protocol_note']}",
        "",
        "## 一、先看對立面硬數據反證（挑戰你的核心假設）",
    ]
    for it in res["counter_evidence_first"]:
        L.append(f"- `[{it['tag']}]` {it['point']} *（來源：{it['cite']}）*")
    L += ["", "## 二、直擊盲點的 3 個蘇格拉底反問"]
    for i, q in enumerate(res["socratic_questions"], 1):
        L.append(f"{i}. {q}")
    L += ["", "## 三、客觀並列：支持你觀點的硬數據證據"]
    for it in res["supporting_evidence"]:
        L.append(f"- `[{it['tag']}]` {it['point']} *（來源：{it['cite']}）*")
    L += ["", "## 四、收斂為唯一關鍵勝負手（The Crux）", f"- {res['the_crux']}", "", f"※ {DISCLAIMER}"]
    return "\n".join(L)


def format_ledger_markdown(audit_res: dict[str, Any]) -> str:
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    L = [
        f"# UAnalyze 5.0 研究論點時光機（Thesis Ledger｜更新於 {audit_res['audited_at']}）",
        "",
        f"- 總論點數：**{audit_res['total']}** ｜ 證據不足：**{audit_res.get('insufficient_count', 0)}** ｜ 要重看：**{audit_res['falsified_count']}**",
        "",
    ]
    if not audit_res["entries"]:
        L.append("> 目前尚未儲存任何研究論點卡；可在討論完個股後執行 `ledger add <代號> --thesis \"...\" --condition gm_lt=25` 或透過 MCP `uanalyze_thesis_ledger` 寫入。")
    for e in audit_res["entries"]:
        es = e.get("entry_snapshot") or {}
        cs = e.get("current_snapshot") or {}
        px_s = f"{e['price_change_pct']:+}%" if e.get("price_change_pct") is not None else "—"
        bm_code = e.get("benchmark_code") or "0050"
        ex_s = (
            f"｜相對 {bm_code} 超額 {e['excess_return_pct']:+}%（{e.get('excess_band', '')}）"
            if e.get("excess_return_pct") is not None
            else ""
        )
        L += [
            f"## [{e['verdict']}] {e['code']} {e.get('name', '')}（`#{e.get('id', '—')}`｜建卡 {e.get('created_at', '—')}｜{e.get('stance', '—')}）",
            f"- **核心假設**：{e.get('thesis', '—')}（v{e['version']}）",
            f"- **核對原因**：{e['reason']}",
            f"- **建卡 vs 現況**：股價 {na(es.get('price'))} → {na(cs.get('price'))}（{px_s}{ex_s}）｜累計營收年增 {na(es.get('cum_yoy'), '%')} → {na(cs.get('cum_yoy'), '%')}｜毛利率 {na(es.get('gross_margin_q'), '%')} → {na(cs.get('gross_margin_q'), '%')}",
        ]
        ev_bits = [
            f"證據型別 `{e.get('evidence_type', 'INFERRED')}`",
            f"實證次數 {int(e.get('proof_count') or 0)}",
            f"信心 {float(e.get('confidence') if e.get('confidence') is not None else 0.5):.2f}",
            f"狀態 `{e.get('decay_state', 'active')}`" + (
                f" → 建議 `{e['suggested_decay_state']}`"
                if e.get("suggested_decay_state") and e.get("suggested_decay_state") != e.get("decay_state")
                else ""
            ),
        ]
        if e.get("rule_ids"):
            ev_bits.append(f"綁定規則 `{','.join(e['rule_ids'])}`")
        if e.get("source_quote"):
            ev_bits.append(f"依據：{e['source_quote']}")
        L.append(f"- **證據鏈**：{' ｜ '.join(ev_bits)}")
        L.append("- **證偽線對帳**：")
        for ck in e.get("ks_checks") or []:
            if ck["missing"]:
                tag = "【待補】"
            elif not ck.get("new", True):
                tag = "【尚無新資料】"
            else:
                tag = "【已觸發】" if ck["triggered"] else "【未觸發】"
            L.append(f"  - {tag} {ck['label']}（{ck.get('period') or '期別待補'}：{na(ck.get('current'), ck.get('unit', ''))}）")
        L.append("")
    L.append(f"※ {DISCLAIMER}")
    return "\n".join(L)


# ── 六、CLI 入口 ─────────────────────────────────────────────────────────────

def main(argv=None):
    ap = argparse.ArgumentParser(description="UAnalyze 5.0 反討好紅藍軍思辨室與研究論點時光機")
    sub = ap.add_subparsers(dest="cmd")

    p_deb = sub.add_parser("debate", help="單股買方紅藍軍對決")
    p_deb.add_argument("code")
    p_deb.add_argument("--format", choices=["markdown", "json"], default="markdown")

    p_h2h = sub.add_parser("h2h", help="雙股二選一 PK 辯論")
    p_h2h.add_argument("code_a")
    p_h2h.add_argument("code_b")
    p_h2h.add_argument("--format", choices=["markdown", "json"], default="markdown")

    p_ch = sub.add_parser("challenge", help="反討好蘇格拉底反詰（Devil's Advocate）")
    p_ch.add_argument("code")
    p_ch.add_argument("--thesis", required=True)
    p_ch.add_argument("--stance", choices=["bull", "bear"], default="bull")
    p_ch.add_argument("--format", choices=["markdown", "json"], default="markdown")

    p_led = sub.add_parser("ledger", help="免綁持股研究論點時光機（add / list / audit / delete）")
    p_led.add_argument("action", choices=["add", "revise", "list", "audit", "delete"])
    p_led.add_argument("--condition", action="append", default=[], help="可重複，例如 gm_lt=25")
    p_led.add_argument("--expected-version", type=int)
    p_led.add_argument("--horizon-days", type=int, default=90)
    p_led.add_argument("target", nargs="?", default=None, help="add 時填代號、delete 時填論點 id")
    p_led.add_argument("--thesis", type=str, default="")
    p_led.add_argument("--stance", choices=["bull", "bear"], default="bull")
    p_led.add_argument("--notes", type=str, default="")
    p_led.add_argument("--source-quote", type=str, default="", help="論點依據原文或數據出處")
    p_led.add_argument("--evidence-type", choices=list(EVIDENCE_TYPES), default="INFERRED", help="證據型別（EXTRACTED 或 INFERRED）")
    p_led.add_argument("--confidence", type=float, default=0.6, help="初始信心值（0.10 至 0.95）")
    p_led.add_argument("--rule-ids", type=str, default="", help="綁定活規則編號（逗號分隔）")
    p_led.add_argument("--format", choices=["markdown", "json"], default="markdown")

    p_rules = sub.add_parser("rules", help="活知識證據鏈與實績衰退狀態機（audit / list / add / evidence / revive）")
    p_rules.add_argument("action", choices=["audit", "list", "add", "evidence", "revive"])
    p_rules.add_argument("rule_id", nargs="?", default=None, help="evidence / revive 時填規則編號；add 時選填自訂編號")
    p_rules.add_argument("--name", type=str, default="", help="add 必填：規則名稱")
    p_rules.add_argument("--text", type=str, default="", help="add 必填：規則內容")
    p_rules.add_argument("--quote", type=str, default="", help="add 必填或 evidence 選填：原文依據")
    p_rules.add_argument("--category", choices=list(RULE_CATEGORIES), default="screening", help="add 選填：規則分類")
    p_rules.add_argument("--evidence-type", choices=list(EVIDENCE_TYPES), default="INFERRED", help="證據型別（EXTRACTED 或 INFERRED）")
    p_rules.add_argument("--confidence", type=float, default=0.6, help="add 選填：初始信心值（0.10 至 0.95）")
    p_rules.add_argument("--outcome", choices=["win", "loss", "neutral", "metric_update"], default="neutral", help="evidence 選填：結果類別")
    p_rules.add_argument("--excess", type=float, default=None, help="evidence 選填：超額或報酬（百分點）")
    p_rules.add_argument("--ic", type=float, default=None, help="evidence 選填：滾動 Spearman Rank IC")
    p_rules.add_argument("--sharpe", type=float, default=None, help="evidence 選填：滾動 Sharpe")
    p_rules.add_argument("--source", type=str, default="", help="evidence 選填：證據來源標記")
    p_rules.add_argument("--reason", type=str, default="", help="revive 必填：人工覆審重啟理由")
    p_rules.add_argument("--target-state", choices=["monitoring", "active"], default="monitoring", help="revive 選填：重啟目標狀態")
    p_rules.add_argument("--format", choices=["markdown", "json"], default="markdown")

    p_sc = sub.add_parser("scorecard", help="因子與論點 Spearman Rank IC 計分卡")
    p_sc.add_argument("--format", choices=["markdown", "json"], default="markdown")

    a = ap.parse_args(argv)
    if a.cmd == "rules":
        if a.action == "add":
            res = add_living_rule(
                name=a.name,
                rule_text=a.text,
                source_quote=a.quote,
                category=a.category,
                evidence_type=a.evidence_type,
                confidence=a.confidence,
                rule_id=a.rule_id,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif a.action == "evidence":
            res = record_rule_evidence(
                a.rule_id or "",
                outcome=a.outcome,
                excess_pct=a.excess,
                rolling_ic=a.ic,
                rolling_sharpe=a.sharpe,
                evidence_quote=a.quote,
                source=a.source,
                evidence_type=a.evidence_type,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif a.action == "revive":
            res = revive_living_rule(a.rule_id or "", reason=a.reason, target_state=a.target_state)
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            res = audit_living_rules()
            print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_living_rules_markdown(res))
        return 0

    store = Store()
    if a.cmd == "debate":
        res = stock_debate(store, a.code)
        print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_debate_markdown(res))
    elif a.cmd == "scorecard":
        res = compute_ic_scorecard(store)
        print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_scorecard_markdown(res))
    elif a.cmd == "h2h":
        res = head_to_head_debate(store, a.code_a, a.code_b)
        print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_h2h_markdown(res))
    elif a.cmd == "challenge":
        res = devils_advocate(store, a.code, a.thesis, stance=a.stance)
        print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_devils_advocate_markdown(res))
    elif a.cmd == "ledger":
        rules = []
        for item in a.condition:
            key, _, limit = item.partition("=")
            try:
                rules.append({"metric": key, "threshold": float(limit)})
            except ValueError:
                ap.error("條件格式範例：--condition gm_lt=25")
        if a.action == "revise":
            res = revise_thesis_entry(store, entry_id=a.target or "", expected_version=a.expected_version,
                                      kill_switches=rules)
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif a.action == "add":
            res = add_thesis_entry(
                store,
                code=a.target or "",
                thesis=a.thesis,
                kill_switches=rules, horizon_days=a.horizon_days,
                stance=a.stance,
                notes=a.notes,
                source_quote=a.source_quote,
                evidence_type=a.evidence_type,
                confidence=a.confidence,
                rule_ids=a.rule_ids or None,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif a.action == "delete":
            res = delete_thesis_entry(a.target or "")
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            res = audit_thesis_ledger(store, filter_code=a.target)
            print(json.dumps(res, ensure_ascii=False, indent=2) if a.format == "json" else format_ledger_markdown(res))
    else:
        ap.print_help()


if __name__ == "__main__":
    sys.exit(main())
