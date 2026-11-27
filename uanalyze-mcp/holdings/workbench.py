"""UAnalyze 5.0 Stage 3：免持股全市場研究與思辨主工作檯打包器（research.html）。

設計原則：
1. 零持股 CSV 依賴：任何投資人或同事不建 private/holdings-*.csv 即可直接建置並開啟 private/dashboard/research.html。
2. 個人持股退居選用外掛（Optional Overlay）：僅當偵測到本機存在 private/holdings-*.csv 且已有 index.html 時，
   於頂部導覽列自動掛上「我的持股組合」分頁入口；無持股檔時完全隱藏、零報錯。
3. 四合一單頁離線終端（unslop 介面，嚴守行動端 WebKit 底線）：
   - Tab 1：全景體制與產業輪動（五維快照、動態劇本、封鎖陷阱、RRG 產業表）
   - Tab 2：全市場 1,986 檔基本面選股與遺珠實驗室（預設策略＋即時多因子滑桿＋排除業外與循環低 PE）
   - Tab 3：16 條細分供應鏈同業 PK 擂台 × 互動式反推 DCF 驅動因子滑桿（即時重算 5×5 矩陣與同業 Base-Rate）
   - Tab 4：反討好紅藍軍思辨室（單股對決／雙股二選一 PK／蘇格拉底反詰）× 研究論點時光機（Thesis Ledger）

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.workbench
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

from .charts import build_workbench_chart_packs, load_echarts_vendor_js, load_lwc_vendor_js
from .data_integrity import check_table_freshness
from .factor_lab import run_factor_lab
from .fundamentals import STRATEGIES, compute_market_fundamentals, screen_market_fundamentals
from .peers import COMMODITY_SENSITIVITY_PROFILES, load_supply_chains
from .portfolio import PRIVATE, has_holdings_csv
from .regime import compute_regime_snapshot
from .research_lab import DISCLAIMER, THESIS_LEDGER_PATH, audit_thesis_ledger
from .router import PLAYBOOKS, route_playbooks
from .source_tier import TIER_PUBLIC, TIER_UA_DATA, tag_record
from .store import Store

HERE = Path(__file__).resolve().parent
OUT_DIR = PRIVATE / "dashboard"


def _slim_stock_row(r: dict[str, Any]) -> dict[str, Any]:
    """將 1,986 檔全市場寬表瘦身為高密度前端鍵名（控制單檔離線 HTML 體積、秒開零卡頓）。"""
    return {
        "c": r["code"],
        "n": r["name"],
        "i": r.get("industry") or "未分類",
        "bm": r.get("business_model_id") or "general_operating",
        "bml": (r.get("business_model") or "")[:12],
        "p": r.get("price"),
        "r20": r.get("ret_20d"),
        "pe": r.get("pe"),
        "ig": r.get("implied_g_pct"),
        "pb": r.get("pb"),
        "con": 1 if r.get("is_construction") else 0,
        "y": r.get("yield"),
        "cy": r.get("cum_yoy"),
        "my": r.get("yoy"),
        "acc": r.get("rev_accel"),
        "nh": 1 if r.get("rev_is_new_high") else 0,
        "gm": r.get("gross_margin_q"),
        "gmy": r.get("gm_yoy_pp"),
        "om": r.get("op_margin_q"),
        "omt": r.get("op_margin_ttm"),
        "omy": r.get("om_yoy_pp"),
        "nm": r.get("net_margin_q"),
        "opx": r.get("opex_dilution_pp"),
        "dol": r.get("dol"),
        "rqy": r.get("rev_q_yoy_pct"),
        "rev": round(r["ttm_rev"] / 1e6, 2) if r.get("ttm_rev") else None,  # TTM 營收（十億）
        "eps": r.get("ttm_eps"),
        "roe": r.get("roe_ttm_pct"),
        "roic": r.get("roic_approx_pct"),
        "nmt": r.get("net_margin_ttm"),
        "at": r.get("asset_turnover"),
        "em": r.get("equity_multiplier"),
        "pur": r.get("core_purity_pct"),
        "nop": 1 if r.get("non_op_trap") else 0,
        "cyc": 1 if r.get("cyclical_peak_warning") else 0,
        "cr": r.get("current_ratio"),
        "dr": r.get("debt_ratio_pct"),
        "fs": r.get("f_score"),
        "fsm": r.get("f_score_max"),
        "f20": r.get("foreign_20d"),
        "t20": r.get("trust_20d"),
        "q": r.get("fin_quarter"),
        "rm": r.get("rev_month"),
    }


def _collect_share_map(store: Store) -> dict[str, dict[str, float]]:
    """為 16 條細分供應鏈成員收集最新單季與去年同季單季營收，供前端即時計算任意組合之池內相對份額消長。"""
    chains = load_supply_chains()
    all_codes = sorted({m["code"] for ch in chains.values() for m in ch.get("members", [])})
    if not all_codes:
        return {}
    ph = ",".join("?" * len(all_codes))
    by_code: dict[str, dict[str, float]] = {}
    for r in store.db.execute(
        f"SELECT code, date, revenue_q FROM fin_market WHERE code IN ({ph}) AND revenue_q IS NOT NULL ORDER BY date",
        all_codes,
    ):
        if r["revenue_q"] and r["revenue_q"] > 0:
            by_code.setdefault(r["code"], {})[r["date"]] = float(r["revenue_q"])
    # 只留最近 5 季以控制體積
    out: dict[str, dict[str, float]] = {}
    for c, qm in by_code.items():
        qs = sorted(qm.keys())[-5:]
        out[c] = {q: round(qm[q], 1) for q in qs}
    return out


def _build_freshness_summary(
    store: Store,
    *,
    private_dir: Path,
    meta: dict[str, Any],
) -> dict[str, Any]:
    """離線組裝頂部資料新鮮度列：公開表與優分析私有日嚴格分層（source_tier）。

    對外分享（share.sanitize_research_for_share）執行 strip_non_public 時，
    標記為 TIER_UA_DATA 的項目會自動剔除，僅留公開官方資料表日期。
    """
    ua_dir = private_dir / "ua_data"
    fr = check_table_freshness(store, ua_dir=ua_dir if ua_dir.exists() else None)
    by_tbl = {e["table"]: e for e in (fr.get("tables") or [])}

    items: list[dict[str, Any]] = []

    def _add_pub(key: str, label: str, tbl_key: str | None = None, fallback_date: str | None = None) -> None:
        e = by_tbl.get(tbl_key or key)
        if e:
            items.append(tag_record({
                "key": key,
                "label": label,
                "date": e.get("latest_date"),
                "lag_days": e.get("lag_trading_days"),
                "status": e.get("status") or "warn",
                "detail": e.get("detail") or "",
            }, TIER_PUBLIC))
        elif fallback_date:
            items.append(tag_record({
                "key": key,
                "label": label,
                "date": str(fallback_date),
                "lag_days": 0,
                "status": "pass",
                "detail": f"最新期別 {fallback_date}",
            }, TIER_PUBLIC))

    # 行情日 K（優先呈現 market_quotes；若 prices 存在且落後則顯示較嚴格狀態）
    mq = by_tbl.get("market_quotes")
    px = by_tbl.get("prices")
    if mq or px:
        st_order = {"pass": 0, "warn": 1, "block": 2}
        chosen = mq or px
        if mq and px and st_order.get(px["status"], 0) > st_order.get(mq["status"], 0):
            chosen = px
        items.append(tag_record({
            "key": "daily_price",
            "label": "行情日K",
            "date": (mq or px).get("latest_date"),
            "lag_days": chosen.get("lag_trading_days"),
            "status": chosen.get("status") or "pass",
            "detail": chosen.get("detail") or "",
        }, TIER_PUBLIC))

    _add_pub("insti", "法人籌碼")
    _add_pub("margin", "融資融券")
    _add_pub("revenue", "月營收", fallback_date=meta.get("rev_latest"))
    _add_pub("fin_market", "季財報", fallback_date=meta.get("fin_market_latest"))
    if "us_sec_facts.filed" in by_tbl:
        _add_pub("us_sec", "美股SEC", tbl_key="us_sec_facts.filed")

    # 本機限定優分析共識新鮮度（標記 ua_private_data，分享版自動剔除）
    if "ua_data" in by_tbl:
        ue = by_tbl["ua_data"]
        items.append(tag_record({
            "key": "consensus_local",
            "label": "優分析共識",
            "date": ue.get("latest_date"),
            "lag_days": ue.get("lag_trading_days"),
            "status": ue.get("status") or "pass",
            "detail": ue.get("detail") or "",
        }, TIER_UA_DATA))

    st_order = {"pass": 0, "warn": 1, "block": 2}
    pub_statuses = [it["status"] for it in items if it.get("source_tier") == TIER_PUBLIC]
    overall_pub = max(pub_statuses, key=lambda s: st_order.get(s, 0)) if pub_statuses else (fr.get("status") or "pass")

    return {
        "status": overall_pub,
        "ref_date": fr.get("ref_date"),
        "checked_at": fr.get("checked_at"),
        "items": items,
    }


def build_research_payload(
    store: Store | None = None,
    *,
    today: dt.date | None = None,
    private_dir: Path = PRIVATE,
    ledger_path: Path = THESIS_LEDGER_PATH,
    factor_lab_min_coverage: int = 1400,
) -> dict[str, Any]:
    """組裝全市場研究與思辨主工作檯所需之完整本機 JSON 載荷（零外網、免持股檔）。"""
    store = store or Store()
    today = today or dt.date.today()

    universe, meta = compute_market_fundamentals(store)
    slim_stocks = [_slim_stock_row(r) for r in universe]

    # 計算各官方產業的累計營收年增樣本（供前端互動 DCF 沙盒即時算同業 Base-Rate！）
    ind_growth: dict[str, list[float]] = {}
    for r in universe:
        cy = r.get("cum_yoy")
        ind = r.get("industry") or "未分類"
        if cy is not None and -80.0 <= cy <= 300.0:
            ind_growth.setdefault(ind, []).append(round(float(cy), 1))
    for k in ind_growth:
        ind_growth[k].sort()

    # 五維體制快照與動態劇本路由（容錯：若本機尚未同步五維體制也不擋工作檯建置）
    regime_snap = None
    routing = None
    try:
        regime_snap = compute_regime_snapshot(store, today=today, save=False)
        routing = route_playbooks(regime_snap)
    except Exception:
        regime_snap = None
        routing = None

    # 偵測本機是否有選用個人持股外掛與獨立工具頁
    dash_dir = private_dir / "dashboard"
    has_holdings = has_holdings_csv(private_dir) and (dash_dir / "index.html").exists()
    optional_links = {
        "has_holdings": has_holdings,
        "holdings_href": "index.html" if has_holdings else None,
        "has_regime": (dash_dir / "regime.html").exists(),
        "regime_href": "regime.html" if (dash_dir / "regime.html").exists() else None,
        "has_crash": (dash_dir / "crash.html").exists(),
        "crash_href": "crash.html" if (dash_dir / "crash.html").exists() else None,
    }

    ledger_audit = audit_thesis_ledger(store, path=ledger_path)
    factor_lab = None
    try:
        factor_lab = run_factor_lab(store, min_market_coverage=factor_lab_min_coverage)
    except Exception as e:
        factor_lab = {"ready": False, "error": f"因子勝率實驗室計算異常：{e}"}

    # 5.5 B1/B2：美股關鍵客戶連動、開獎夜事件轉折榜與董監質押／法說行事曆（均零外網容錯，不外洩本機異常細節）
    us_customers = None
    try:
        from .us_supply_chain import compute_us_customer_snapshot
        us_customers = compute_us_customer_snapshot(store)
    except Exception:
        us_customers = {"ready": False, "error": "本機美股 SEC EDGAR 資料暫時不可用"}

    earnings_radar = None
    governance_events = None
    try:
        from .deep_events import compute_earnings_night_radar, query_governance_and_events
        earnings_radar = compute_earnings_night_radar(store, limit=15)
        governance_events = query_governance_and_events(store, today=today, days_ahead=30, limit=15)
    except Exception:
        earnings_radar = None
        governance_events = None

    # 產出精簡全市場焦點統計摘要（供 research_data.json 與 5.0 盤後推播使用，不重掃 SQLite）
    # 代表例優先排除單季交屋認列波動劇烈的「建材營造」與循環低 PE 警訊股，total_matched 仍保留完整命中數
    highlights: dict[str, Any] = {}
    for st_key in ("three_margins_up", "revenue_breakout"):
        try:
            sc = screen_market_fundamentals(
                store, strategy=st_key, exclude_non_op_trap=True, exclude_cyclical_peak=True, limit=25
            )
            rows_sc = sc.get("rows") or []
            non_const = [r for r in rows_sc if "營造" not in (r.get("industry") or "") and "營建" not in (r.get("industry") or "")]
            picked = (non_const + [r for r in rows_sc if r not in non_const])[:3]
            highlights[st_key] = {
                "total_matched": sc.get("passed_count", 0),
                "funnel_summary": sc.get("funnel_summary"),
                "top": [
                    {
                        "code": r["code"],
                        "name": r["name"],
                        "industry": r.get("industry") or "",
                        "gm_yoy_pp": r.get("gm_yoy_pp"),
                        "om_yoy_pp": r.get("om_yoy_pp"),
                        "cum_yoy": r.get("cum_yoy"),
                        "yoy": r.get("yoy"),
                    }
                    for r in picked
                ],
            }
        except Exception:
            highlights[st_key] = {"total_matched": 0, "top": []}

    chains = load_supply_chains()
    # 整理給前端使用的精簡供應鏈結構
    chains_slim = [
        {
            "id": ch["id"],
            "name": ch["name"],
            "summary": ch["summary"],
            "key_drivers": ch.get("key_drivers", []),
            "cyclical_risk": ch.get("cyclical_risk", ""),
            "commodity_profile": COMMODITY_SENSITIVITY_PROFILES.get(ch.get("commodity_profile") or ""),
            "members": ch["members"],
        }
        for ch in chains.values()
    ]

    # 精選核心池（16 條供應鏈成員 ＋ 精選亮點 ＋ 論點卡標的 ＋ 前段高分股）建置離線 6 圖資料包（控體積、秒開）
    chart_focus: list[str] = []
    for ch in chains.values():
        for m in ch.get("members", []):
            chart_focus.append(str(m.get("code") or ""))
    for hl_v in highlights.values():
        for item in (hl_v.get("top") or []):
            chart_focus.append(str(item.get("code") or ""))
    for ent in (ledger_audit.get("entries") or []):
        chart_focus.append(str(ent.get("code") or ""))
    for r in universe[:25]:
        chart_focus.append(str(r.get("code") or ""))
    chart_packs = build_workbench_chart_packs(store, chart_focus, max_codes=80, kline_days=120)
    freshness = _build_freshness_summary(store, private_dir=private_dir, meta=meta)

    return {
        "version": "5.5.0",
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "meta": meta,
        "freshness": freshness,
        "optional_links": optional_links,
        "regime": regime_snap,
        "routing": routing,
        "playbooks": {k: {"id": v["id"], "name": v["name"], "trigger_desc": v["trigger_desc"],
                          "active_modules": v["active_modules"], "blocked_traps": v["blocked_traps"]}
                      for k, v in PLAYBOOKS.items()},
        "strategies": {k: {"name": v["name"], "desc": v["desc"], "default_sort": v["default_sort"]}
                       for k, v in STRATEGIES.items()},
        "highlights": highlights,
        "chains": chains_slim,
        "us_customers": us_customers,
        "earnings_radar": earnings_radar,
        "governance": governance_events,
        "q_revs": _collect_share_map(store),
        "ind_growth": ind_growth,
        "ledger": ledger_audit,
        "factor_lab": factor_lab,
        "chart_packs": chart_packs,
        "stocks": slim_stocks,
        "disclaimer": DISCLAIMER,
    }


def build_research_workbench(
    store: Store | None = None,
    *,
    out_dir: Path = OUT_DIR,
    today: dt.date | None = None,
    private_dir: Path = PRIVATE,
    ledger_path: Path = THESIS_LEDGER_PATH,
    factor_lab_min_coverage: int = 1400,
) -> Path:
    """產出免持股單頁離線互動工作檯 private/dashboard/research.html。"""
    payload = build_research_payload(
        store,
        today=today,
        private_dir=private_dir,
        ledger_path=ledger_path,
        factor_lab_min_coverage=factor_lab_min_coverage,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    tpl_path = HERE / "research_workbench.html"
    tpl = tpl_path.read_text(encoding="utf-8")
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace("</", "<\\/")
    echarts_js = load_echarts_vendor_js().replace("</script>", "<\\/script>")
    lwc_js = load_lwc_vendor_js().replace("</script>", "<\\/script>")
    html_text = (
        tpl.replace("/*__ECHARTS_VENDOR__*/", echarts_js)
        .replace("/*__LWC_VENDOR__*/", lwc_js)
        .replace("/*__WORKBENCH_DATA__*/null", blob)
    )
    out_html = out_dir / "research.html"
    out_html.write_text(html_text, encoding="utf-8")
    (out_dir / "research_data.json").write_text(
        json.dumps({k: v for k, v in payload.items() if k not in ("stocks", "chart_packs")}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    return out_html


def main(argv=None):
    ap = argparse.ArgumentParser(description="建置 UAnalyze 5.0 免持股全市場選股與深度思辨主工作檯 (research.html)")
    ap.add_argument("--out", type=str, default=str(OUT_DIR), help="輸出目錄（預設 private/dashboard）")
    a = ap.parse_args(argv)
    out_html = build_research_workbench(Store(), out_dir=Path(a.out))
    sz_kb = round(out_html.stat().st_size / 1024, 1)
    print(f"已產出 UAnalyze 5.0 全市場研究工作檯：{out_html}（{sz_kb} KB）")


if __name__ == "__main__":
    sys.exit(main())
