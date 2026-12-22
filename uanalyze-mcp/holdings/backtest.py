"""UAnalyze 4.0 本機參數歷史回測驗證器（Phase D 核心：Walk-Forward Regime Backtester）。

借鏡 Boris Cherny「Verification Loops」原則：
模型不應只背講義口訣（「崩盤買科技上游」、「買過去 4 次大漲 3 次的股票」），
而是直接用本機 `market.db` 內建的 2008／2011／2015／2018／2020／2022 共 6 次台股系統性大崩盤
官方還原價格（`crash_prices` ＋ `crash_adj`），執行無前視偏差（Walk-Forward）的參數消融實證：
  1. 策略組 A（盲目抄底跌幅最深前 30 檔，無低價防呆、無產業與歷史勝率過濾）
  2. 策略組 B（跌幅深於大盤 ＋ 排除低價股 >= 20 元）
  3. 策略組 C（科技上游族群 ＋ 跌幅深於大盤 ＋ 股價 >= 20 元）
  4. 策略組 D（嚴格 Walk-Forward M3：僅用「該次崩盤之前」的歷史崩盤勝率 >= 75% 且排除單次極端扭曲 ＋ 科技上游 ＋ 當次跌深 ＋ 股價 >= 20 元）
  5. 門檻敏感度消融掃描：調整「股價底線（10 / 20 / 50 元）」與「歷史反彈定義（>= 20% / 30% / 50%）」對真實 1 年報酬、勝率、擊敗大盤率與踩雷率（<= -20%）的影響！

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.backtest [--format markdown|json]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import statistics
import sys
from typing import Any

from .crash import (
    ALL_EVENTS,
    TECH_UPSTREAM_INDUSTRIES,
    adjusted_return,
    detect_single_spike_skew,
)
from .stat_guard import build_negative_expectancy_alert, evaluate_return_series
from .store import Store

DISCLAIMER = (
    "免責聲明：本歷史回測驗證完全以 TWSE／TPEx 官方歷史日收盤與除權息減資表進行事後與 Walk-Forward 統計，"
    "不計交易稅、手續費與滑價，且歷史上已下市公司未含於目前掛牌名單（具部分存活者偏差提醒）；"
    "僅供量化參數敏感度與紀律方法驗證，不構成任何投資推介。"
)


def _clean_code(code: str) -> bool:
    return len(code) == 4 and code.isdigit()


def _summarize_trades(trades: list[dict[str, Any]]) -> dict[str, Any]:
    if not trades:
        return {
            "count": 0,
            "avg_3m": None,
            "med_6m": None,
            "avg_1y": None,
            "med_1y": None,
            "win_rate_1y": None,
            "beat_taiex_rate_1y": None,
            "blowup_rate_1y": None,
        }
    r3 = [t["r3m"] for t in trades if t.get("r3m") is not None]
    r6 = [t["r6m"] for t in trades if t.get("r6m") is not None]
    r1 = [t["r1y"] for t in trades if t.get("r1y") is not None]
    n1 = len(r1)
    bm_pairs = [(t["r1y"], t["taiex_1y"]) for t in trades if t.get("r1y") is not None and t.get("taiex_1y") is not None]
    n_bm = len(bm_pairs)
    return {
        "count": len(trades),
        "avg_3m": round(sum(r3) / len(r3), 1) if r3 else None,
        "med_6m": round(statistics.median(r6), 1) if r6 else None,
        "avg_1y": round(sum(r1) / n1, 1) if n1 else None,
        "med_1y": round(statistics.median(r1), 1) if n1 else None,
        "win_rate_1y": round(sum(1 for x in r1 if x > 0) / n1 * 100.0, 1) if n1 else None,
        "beat_taiex_rate_1y": round(sum(1 for a, b in bm_pairs if a > b) / n_bm * 100.0, 1) if n_bm else None,
        "blowup_rate_1y": round(sum(1 for x in r1 if x <= -20.0) / n1 * 100.0, 1) if n1 else None,
    }


def run_crash_parameter_backtest(
    store: Store | None = None,
    *,
    events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """對本機 market.db 歷次系統性崩盤執行 Walk-Forward 參數消融與敏感度實證。"""
    store = store or Store()
    evs = events or ALL_EVENTS

    needed_dates = {ev[k] for ev in evs for k in ("peak", "trough", "m3", "m6", "y1")}
    ph = ",".join("?" * len(needed_dates))
    px_by_code: dict[str, dict[str, float]] = {}
    for r in store.db.execute(f"SELECT code, date, close FROM crash_prices WHERE date IN ({ph})", tuple(needed_dates)):
        if _clean_code(r["code"]) and r["close"] is not None:
            px_by_code.setdefault(r["code"], {})[r["date"]] = float(r["close"])

    if not px_by_code:
        return {
            "ready": False,
            "error": "本機 crash_prices 表尚無歷史崩盤資料，請先執行 python -X utf8 -m holdings.crash --update",
        }

    adj_by_code: dict[str, list[dict[str, Any]]] = {}
    for r in store.db.execute("SELECT code, date, kind, factor FROM crash_adj ORDER BY date"):
        adj_by_code.setdefault(r["code"], []).append(dict(r))

    # 全歷史 revenue 聯集補齊已下市／消失股之歷史產業分類（不再只讀最新單月致已下市科技股 100% 被剔除）
    ind_map: dict[str, str] = {}
    latest_rev_codes: set[str] = set()
    rev_date = store.latest_date("revenue")
    if rev_date:
        for r in store.db.execute("SELECT code, industry FROM revenue WHERE date=?", (rev_date,)):
            if r["industry"]:
                ind_map[r["code"]] = r["industry"]
                latest_rev_codes.add(r["code"])
    hist_filled = 0
    for r in store.db.execute(
        "SELECT code, industry FROM revenue WHERE industry IS NOT NULL AND industry != '' ORDER BY date DESC"
    ):
        c_h = r["code"]
        if c_h not in ind_map:
            ind_map[c_h] = r["industry"]
            hist_filled += 1

    # 計算歷次事件之含息 0050 一年還原報酬（若本機 market_quotes 或 crash_prices 具備 0050 報價，消除不含息基準偏誤）
    existing_tbs = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    bm0050_px: dict[str, float] = {}
    for tbl_bm in ("crash_prices", "market_quotes"):
        if tbl_bm not in existing_tbs:
            continue
        for r in store.db.execute(
            f"SELECT date, close FROM {tbl_bm} WHERE code='0050' AND date IN ({ph}) AND close > 0",
            tuple(needed_dates),
        ):
            bm0050_px.setdefault(r["date"], float(r["close"]))
    bm0050_adjs = adj_by_code.get("0050") or []
    ev_bm0050_1y: dict[str, float | None] = {}
    for ev in evs:
        p0, p1 = bm0050_px.get(ev["trough"]), bm0050_px.get(ev["y1"])
        if p0 and p1:
            r50, _ = adjusted_return(p0, p1, bm0050_adjs, ev["trough"], ev["y1"])
            ev_bm0050_1y[ev["id"]] = round(r50, 2) if r50 is not None else None
        else:
            ev_bm0050_1y[ev["id"]] = None

    # 預先計算每檔股票在每次事件之波段跌幅、3M/6M/1Y 還原報酬與谷底價
    # 同時記錄「谷底當日有交易但 1 年後失聯／下市無報價」之樣本（以 -100% 歸零下界納入保守稽核，透明揭露存活者偏差邊界）
    ev_records: list[dict[str, dict[str, Any]]] = []
    survivorship_per_event: list[dict[str, Any]] = []
    for ev in evs:
        rec: dict[str, dict[str, Any]] = {}
        missing_1y_cnt = 0
        trough_listed_cnt = 0
        for code, pmap in px_by_code.items():
            p_pk = pmap.get(ev["peak"])
            p_tr = pmap.get(ev["trough"])
            p_1y = pmap.get(ev["y1"])
            if p_pk is None or p_tr is None:
                continue
            trough_listed_cnt += 1
            adjs = adj_by_code.get(code) or []
            dd, _ = adjusted_return(p_pk, p_tr, adjs, ev["peak"], ev["trough"])
            if dd is None:
                continue
            if p_1y is None:
                missing_1y_cnt += 1
                rec[code] = {
                    "code": code,
                    "event_id": ev["id"],
                    "event_short": ev["short"],
                    "trough_price": p_tr,
                    "dd": dd,
                    "r3m": None,
                    "r6m": None,
                    "r1y": -100.0,
                    "missing_1y_imputed": True,
                    "taiex_dd": ev["taiex_dd"],
                    "taiex_1y": ev["taiex_1y"],
                    "is_tech": ind_map.get(code, "") in TECH_UPSTREAM_INDUSTRIES,
                }
                continue
            r3m, _ = adjusted_return(p_tr, pmap.get(ev["m3"]), adjs, ev["trough"], ev["m3"])
            r6m, _ = adjusted_return(p_tr, pmap.get(ev["m6"]), adjs, ev["trough"], ev["m6"])
            r1y, _ = adjusted_return(p_tr, p_1y, adjs, ev["trough"], ev["y1"])
            if r1y is None:
                continue
            rec[code] = {
                "code": code,
                "event_id": ev["id"],
                "event_short": ev["short"],
                "trough_price": p_tr,
                "dd": dd,
                "r3m": r3m,
                "r6m": r6m,
                "r1y": r1y,
                "missing_1y_imputed": False,
                "taiex_dd": ev["taiex_dd"],
                "taiex_1y": ev["taiex_1y"],
                "is_tech": ind_map.get(code, "") in TECH_UPSTREAM_INDUSTRIES,
            }
        ev_records.append(rec)
        survivorship_per_event.append({
            "event": ev["name"],
            "trough_listed_count": trough_listed_cnt,
            "missing_1y_imputed_minus100_count": missing_1y_cnt,
        })

    # Walk-Forward 測試視窗：從第 3 次事件開始（例如 2015/2018/2020/2022），確保每次都有 >= 2 次「過去已發生」的崩盤樣本！
    wf_start_idx = min(2, max(0, len(evs) - 1))

    def _evaluate_rule(
        *,
        min_trough_price: float = 0.0,
        require_tech: bool = False,
        deeper_buffer_pct: float = 0.0,
        require_prior_hist: bool = False,
        prior_rebound_thr: float = 30.0,
        prior_min_hit_rate: float = 0.75,
        naive_top_deepest: int | None = None,
    ) -> dict[str, Any]:
        all_trades: list[dict[str, Any]] = []
        per_event: list[dict[str, Any]] = []

        for idx in range(wf_start_idx, len(evs)):
            ev = evs[idx]
            cur_map = ev_records[idx]
            selected: list[dict[str, Any]] = []

            if naive_top_deepest is not None:
                cands = sorted(cur_map.values(), key=lambda x: x["dd"])[:naive_top_deepest]
                selected = cands
            else:
                for code, row in cur_map.items():
                    if row["trough_price"] < min_trough_price:
                        continue
                    if require_tech and not row["is_tech"]:
                        continue
                    if row["dd"] >= (row["taiex_dd"] - deeper_buffer_pct):
                        continue
                    if require_prior_hist:
                        prior_r1ys = [
                            ev_records[p][code]["r1y"]
                            for p in range(idx)
                            if code in ev_records[p]
                        ]
                        if len(prior_r1ys) < 2:
                            continue
                        hits = sum(1 for x in prior_r1ys if x >= prior_rebound_thr)
                        if (hits / len(prior_r1ys)) < prior_min_hit_rate:
                            continue
                        if detect_single_spike_skew(prior_r1ys):
                            continue
                    selected.append(row)

            all_trades.extend(selected)
            bm50_1y = ev_bm0050_1y.get(ev["id"])
            per_event.append({
                "event": ev["name"],
                "taiex_1y": ev["taiex_1y"],
                "bm_0050_tri_1y": bm50_1y,
                **_summarize_trades(selected),
            })

        event_means = [pe["avg_1y"] for pe in per_event if pe.get("avg_1y") is not None]
        event_excess = [
            round(pe["avg_1y"] - pe["taiex_1y"], 2)
            for pe in per_event
            if pe.get("avg_1y") is not None and pe.get("taiex_1y") is not None
        ]
        event_excess_0050 = [
            round(pe["avg_1y"] - pe["bm_0050_tri_1y"], 2)
            for pe in per_event
            if pe.get("avg_1y") is not None and pe.get("bm_0050_tri_1y") is not None
        ]
        # 關鍵防自欺原則：必須以「非重疊崩盤事件組合均值」為獨立樣本，絕不拿同次崩盤多檔個股當獨立樣本！
        sg_ret = evaluate_return_series(event_means, annualize_per_year=1.0, k_strategies=4)
        sg_ex = evaluate_return_series(event_excess, annualize_per_year=1.0, k_strategies=4)
        sg_ex_0050 = evaluate_return_series(event_excess_0050, annualize_per_year=1.0, k_strategies=4) if event_excess_0050 else None
        use_0050_ex = len(event_excess_0050) == len(event_means) and len(event_excess_0050) > 0
        alert = build_negative_expectancy_alert(
            event_means,
            excess_vs_0050_pct=event_excess_0050 if use_0050_ex else event_excess,
            label="崩盤策略",
            min_periods=3,
            is_net=False,
            benchmark_label="含息 0050 TRI" if use_0050_ex else "加權指數（價格指數不含息）",
        )
        return {
            "overall": _summarize_trades(all_trades),
            "by_event": per_event,
            "stat_guard": {
                "unit": "non_overlapping_crash_events",
                "event_returns": sg_ret,
                "event_excess_vs_taiex": sg_ex,
                "event_excess_vs_0050_tri": sg_ex_0050,
                "negative_expectancy_alert": alert,
            },
        }

    # 1. 四組核心消融策略（Walk-Forward 2015 / 2018 / 2020 / 2022，嚴格零前視偏差）
    strategies = [
        {
            "id": "A_naive_deepest",
            "name": "基準組 A｜盲目買當次跌最深前 30 檔（無過濾）",
            **_evaluate_rule(naive_top_deepest=30),
        },
        {
            "id": "B_price_guard",
            "name": "消融組 B｜跌深於大盤 ＋ 排除低價股（谷底 >= 20 元）",
            **_evaluate_rule(min_trough_price=20.0, require_tech=False, require_prior_hist=False),
        },
        {
            "id": "C_tech_deep",
            "name": "消融組 C｜科技上游族群 ＋ 跌深於大盤 ＋ 谷底 >= 20 元",
            **_evaluate_rule(min_trough_price=20.0, require_tech=True, require_prior_hist=False),
        },
        {
            "id": "D_walk_forward_m3",
            "name": "實戰組 D｜Walk-Forward M3（僅用過去崩盤勝率 >= 75% 無扭曲 ＋ 科技上游 ＋ 跌深 ＋ >= 20 元）",
            **_evaluate_rule(min_trough_price=20.0, require_tech=True, require_prior_hist=True, prior_rebound_thr=30.0),
        },
    ]

    # 2. 參數敏感度掃描表（讓模型看到「把門檻調鬆／調緊，真實勝率與踩雷率會怎麼變」）
    sensitivity_grid = [
        {
            "param": "谷底股價下限 = 10 元（放寬低價股）",
            **_evaluate_rule(min_trough_price=10.0, require_tech=True, require_prior_hist=True, prior_rebound_thr=30.0)["overall"],
        },
        {
            "param": "谷底股價下限 = 20 元（標準）",
            **_evaluate_rule(min_trough_price=20.0, require_tech=True, require_prior_hist=True, prior_rebound_thr=30.0)["overall"],
        },
        {
            "param": "谷底股價下限 = 50 元（聚焦中高價龍頭）",
            **_evaluate_rule(min_trough_price=50.0, require_tech=True, require_prior_hist=True, prior_rebound_thr=30.0)["overall"],
        },
        {
            "param": "歷史大漲定義 >= 20%（寬鬆歷史門檻）",
            **_evaluate_rule(min_trough_price=20.0, require_tech=True, require_prior_hist=True, prior_rebound_thr=20.0)["overall"],
        },
        {
            "param": "歷史大漲定義 >= 50%（極高彈性門檻）",
            **_evaluate_rule(min_trough_price=20.0, require_tech=True, require_prior_hist=True, prior_rebound_thr=50.0)["overall"],
        },
        {
            "param": "當次超跌深度 >= 大盤再多跌 10%（極度錯殺）",
            **_evaluate_rule(min_trough_price=20.0, require_tech=True, deeper_buffer_pct=10.0, require_prior_hist=True, prior_rebound_thr=30.0)["overall"],
        },
    ]

    # 3. 產出實證結論洞見
    sA, sD = strategies[0]["overall"], strategies[3]["overall"]
    insights = []
    if sA["med_1y"] is not None and sD["med_1y"] is not None:
        insights.append(
            f"Walk-Forward 實證對比：盲目買跌最深（A 組）低點後 1 年中位報酬 {sA['med_1y']:+}%、踩雷率（1 年後仍跌逾 20%）{sA['blowup_rate_1y']}%；"
            f"加入過去歷史崩盤勝率＋科技上游＋股價防呆（D 組）後，1 年中位報酬 {sD['med_1y']:+}%、勝率 {sD['win_rate_1y']}%、擊敗大盤率 {sD['beat_taiex_rate_1y']}%、踩雷率降至 {sD['blowup_rate_1y']}%。"
        )
    insights.append(
        "本回測於歷史勝率篩選採嚴格 Walk-Forward（僅用該次崩盤前之歷史反彈紀錄），並以全歷史 revenue 補齊消失／下市股產業分類；"
        "惟進場點以事後確認之各次崩盤谷底（trough）作條件式反彈基準，實戰左側承接須額外考量由 -18% 續跌至谷底之回撤風險，並以含息 0050 TRI 為對照口徑。"
    )

    total_imputed = sum(x["missing_1y_imputed_minus100_count"] for x in survivorship_per_event)
    unclassified_codes = sum(1 for c in px_by_code if not ind_map.get(c))
    survivorship_audit = {
        "includes_historical_trough_listings": True,
        "trough_timing_caveat": "進場日為事後確認之歷史崩盤最低點（trough），屬條件式谷底反彈統計，不含左側接刀過程之額外回撤",
        "missing_1y_policy": "當次崩盤谷底有官方收盤但 1 年後失聯／下市無報價者，一律按 -100.0% 歸零下界計入報酬與踩雷率",
        "total_imputed_delisted_samples": total_imputed,
        "historical_industry_filled_count": hist_filled,
        "unclassified_code_count": unclassified_codes,
        "industry_label_boundary": "產業別取自全歷史 revenue 表聯集（優先最新月並回填歷史已下市股最後所屬產業，零引用人工覆寫名單）",
        "by_event": survivorship_per_event,
    }

    return {
        "ready": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "walk_forward_events": [e["name"] for e in evs[wf_start_idx:]],
        "survivorship_audit": survivorship_audit,
        "strategies": strategies,
        "parameter_sensitivity": sensitivity_grid,
        "insights": insights,
        "disclaimer": DISCLAIMER,
    }


def format_backtest_markdown(rep: dict[str, Any]) -> str:
    if not rep.get("ready"):
        return f"# 本機歷史回測尚未就緒\n\n{rep.get('error', '缺少資料')}"
    na = lambda x, suf="": "—" if x is None else f"{x}{suf}"
    sa = rep.get("survivorship_audit") or {}
    L = [
        "# UAnalyze 4.0 台股崩盤選股 Walk-Forward 參數消融回測報告",
        "",
        f"- **測試事件視窗（嚴格無前視偏差）**：{'、'.join(rep['walk_forward_events'])}",
        f"- **存活者與偏誤防呆稽核**：谷底有掛牌而 1 年後失聯／下市樣本共 `{sa.get('total_imputed_delisted_samples', 0)}` 筆（{sa.get('missing_1y_policy', '')}；零引用 2026 人工覆寫名單）。",
        "",
        "## 一、四組核心條件消融對比（低點進場持有 1 年官方除權息還原報酬）",
        "",
        "| 策略消融組 | 總樣本次數 | 3M 均報酬 | 6M 中位報酬 | 1Y 中位報酬 | 1Y 均報酬 | 1Y 勝率(>0%) | 擊敗大盤率 | 踩雷率(<=-20%) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for s in rep["strategies"]:
        o = s["overall"]
        L.append(
            f"| {s['name']} | {o['count']} | {na(o['avg_3m'], '%')} | {na(o['med_6m'], '%')} | "
            f"**{na(o['med_1y'], '%')}** | {na(o['avg_1y'], '%')} | {na(o['win_rate_1y'], '%')} | "
            f"{na(o['beat_taiex_rate_1y'], '%')} | {na(o['blowup_rate_1y'], '%')} |"
        )

    L += [
        "",
        "## 二、參數調校敏感度實證（調鬆／調緊門檻的真實歷史後果）",
        "",
        "| 參數調整情境（基於 Walk-Forward M3） | 樣本次數 | 1Y 中位報酬 | 1Y 均報酬 | 1Y 勝率 | 擊敗大盤率 | 踩雷率(<=-20%) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for g in rep["parameter_sensitivity"]:
        L.append(
            f"| {g['param']} | {g['count']} | {na(g['med_1y'], '%')} | {na(g['avg_1y'], '%')} | "
            f"{na(g['win_rate_1y'], '%')} | {na(g['beat_taiex_rate_1y'], '%')} | {na(g['blowup_rate_1y'], '%')} |"
        )

    L += ["", "## 三、實證判讀與統計誠實提醒"]
    for ins in rep["insights"]:
        L.append(f"- {ins}")
    L += ["", f"※ {DISCLAIMER}"]
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description="UAnalyze 4.0 台股崩盤參數 Walk-Forward 實證回測")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    a = ap.parse_args(argv)
    rep = run_crash_parameter_backtest()
    if a.format == "json":
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(format_backtest_markdown(rep))


if __name__ == "__main__":
    sys.exit(main())
