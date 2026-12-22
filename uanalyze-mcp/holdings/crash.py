"""M3 崩盤選股引擎（崩盤漲跌統計全市場排序與林區三條件檢驗）。

方法出處（docs/方法庫-2026-11-21.md 第 1、2 節）：
- 以台股歷次系統性大崩盤為基準：
  * 經典 4 次（classic4，對應優分析原版）：2008 金融海嘯、2011 歐債危機、2015 中國股災、2018 美中貿易戰
  * 完整 6 次（all6）：經典 4 次 ＋ 2020 新冠疫情 ＋ 2022 升息熊市
- 100% 採用 TWSE／TPEx 官方歷史全市場收盤價，並搭配官方除權息結果表（TWSE TWT49U／TPEx exDailyQ）
  與官方減資恢復買賣表（TWSE TWTAUU／TPEx revivt）進行還原報酬計算，跨上櫃轉上市無縫銜接。
- 內建大盤近 1 年回檔與三等分門檻進度（-9% / -18% / -27%）、林區三大條件檢驗、
  歷史勝率（>= 75%，即 4 次至少 3 次大漲）與單次極端值扭曲排除。
- 純客觀研究與歷史統計工具，嚴禁買賣推介用語與 LaTeX 語法。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.crash --update          # 抓取／更新官方歷史崩盤與近期波段資料（過去日期永久快取）
  python -X utf8 -m holdings.crash                   # 毫秒級查詢本機崩盤排行（經典 4 次，Markdown）
  python -X utf8 -m holdings.crash --strict --html   # 套用林區三條件並產出互動網頁 private/dashboard/crash.html
  python -X utf8 -m holdings.crash --code 2330,6187  # 查詢指定個股歷次崩盤詳細還原統計
"""
from __future__ import annotations

import math

import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import statistics
import sys
from pathlib import Path
from typing import Any

from .portfolio import PRIVATE, load as load_holdings, resolve_codes
from .os_ui import inject_os_ui
from .sources import MarketSource, PublicDataError
from .store import Store, plausible_adj_factor

HERE = Path(__file__).resolve().parent
OUT_HTML = PRIVATE / "dashboard" / "crash.html"

# 台股歷次系統性重大崩盤基準交易日（波段收盤高點 → 波段收盤低點 → 低點後 3 月／半年／1 年）
# 日期經加權指數（TAIEX）實際收盤驗證；所有個股收盤與除權息皆取自 TWSE／TPEx 官方端點。
CLASSIC_EVENTS: list[dict[str, Any]] = [
    {
        "id": "2008_gfc",
        "name": "2008 金融海嘯",
        "short": "2008",
        "peak": "2007-10-29",
        "trough": "2008-11-20",
        "m3": "2009-02-19",
        "m6": "2009-05-21",
        "y1": "2009-11-20",
        "taiex_peak": 9809.9,
        "taiex_trough": 4089.9,
        "taiex_dd": -58.31,
        "taiex_1y": 87.85,
    },
    {
        "id": "2011_euro",
        "name": "2011 歐債危機",
        "short": "2011",
        "peak": "2011-01-28",
        "trough": "2011-12-19",
        "m3": "2012-03-19",
        "m6": "2012-06-18",
        "y1": "2012-12-18",
        "taiex_peak": 9145.3,
        "taiex_trough": 6633.3,
        "taiex_dd": -27.47,
        "taiex_1y": 15.23,
    },
    {
        "id": "2015_china",
        "name": "2015 中國股災",
        "short": "2015",
        "peak": "2015-04-27",
        "trough": "2015-08-24",
        "m3": "2015-11-23",
        "m6": "2016-02-22",
        "y1": "2016-08-23",
        "taiex_peak": 9973.1,
        "taiex_trough": 7410.3,
        "taiex_dd": -25.70,
        "taiex_1y": 21.87,
    },
    {
        "id": "2018_trade",
        "name": "2018 美中貿易戰",
        "short": "2018",
        "peak": "2018-01-23",
        "trough": "2019-01-04",
        "m3": "2019-04-08",
        "m6": "2019-07-05",
        "y1": "2020-01-06",
        "taiex_peak": 11253.1,
        "taiex_trough": 9382.5,
        "taiex_dd": -16.62,
        "taiex_1y": 27.40,
    },
]

MODERN_EVENTS: list[dict[str, Any]] = [
    {
        "id": "2020_covid",
        "name": "2020 新冠疫情",
        "short": "2020",
        "peak": "2020-01-14",
        "trough": "2020-03-19",
        "m3": "2020-06-18",
        "m6": "2020-09-17",
        "y1": "2021-03-19",
        "taiex_peak": 12179.8,
        "taiex_trough": 8681.3,
        "taiex_dd": -28.72,
        "taiex_1y": 85.11,
    },
    {
        "id": "2022_rates",
        "name": "2022 升息熊市",
        "short": "2022",
        "peak": "2022-01-04",
        "trough": "2022-10-25",
        "m3": "2023-01-30",
        "m6": "2023-04-25",
        "y1": "2023-10-25",
        "taiex_peak": 18526.3,
        "taiex_trough": 12666.1,
        "taiex_dd": -31.63,
        "taiex_1y": 29.15,
    },
]

ALL_EVENTS: list[dict[str, Any]] = CLASSIC_EVENTS + MODERN_EVENTS

# 科技與硬體上游循環產業（對應方法庫第 1 節條件 1：科技股、循環大的上游族群）
TECH_UPSTREAM_INDUSTRIES = {
    "半導體業",
    "電子零組件業",
    "其他電子業",
    "光電業",
    "電腦及週邊設備業",
    "通信網路業",
    "電機機械",
}

DEFENSIVE_INDUSTRIES = {
    "金融保險業",
    "油電燃氣業",
    "食品工業",
    "貿易百貨",
    "觀光餐旅",
}

DISCLAIMER = (
    "免責聲明：本崩盤漲跌統計表完全以證交所（TWSE）與櫃買中心（TPEx）公開歷史股價、除權息、減資、"
    "月營收與本益比數據計算，僅供歷史統計與客觀條件篩選參考，非個人化投資推介；歷史反彈幅度不保證未來表現。"
)


def get_events(event_set: str = "classic4") -> list[dict[str, Any]]:
    return ALL_EVENTS if event_set == "all6" else CLASSIC_EVENTS


def _month_starts(today: dt.date, n: int) -> list[dt.date]:
    out, y, m = [], today.year, today.month
    for _ in range(n):
        out.append(dt.date(y, m, 1))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out[::-1]


# ── 純計算函式（離線可測） ──────────────────────────────────────────────────

def adjusted_return(
    p0: float | None,
    p1: float | None,
    adj_events: list[dict[str, Any]],
    d0: str,
    d1: str,
) -> tuple[float | None, float]:
    """計算 d0 → d1 之官方除權息／減資還原報酬率（%），並回傳連乘還原係數。

    公式：adj_return = (p1 / p0 * ∏_{d0 < date <= d1} (pre_close / ref_price) - 1) * 100
    """
    if p0 is None or p1 is None or p0 <= 0 or p1 <= 0:
        return None, 1.0
    mult = 1.0
    for ev in adj_events:
        ed = ev.get("date") or ""
        if d0 < ed <= d1:
            f = ev.get("factor")
            if plausible_adj_factor(f):
                mult *= float(f)
    ret = round((p1 / p0 * mult - 1.0) * 100.0, 2)
    return ret, round(mult, 4)


def detect_single_spike_skew(returns_1y: list[float], min_trimmed_avg: float = 25.0) -> bool:
    """檢查平均漲幅是否僅由單一一次極端暴漲拉高（方法庫第 1 節條件 2）。

    當有效次數 >= 2 時，若最高單次正報酬佔所有正報酬總和超過 60%，
    且去除最高單次後的平均漲幅低於 min_trimmed_avg（預設 25%），判定為單次極端扭曲。
    """
    if len(returns_1y) < 2:
        return False
    ordered = sorted(returns_1y)
    top = ordered[-1]
    rest = ordered[:-1]
    pos_sum = sum(x for x in returns_1y if x > 0)
    if top <= 0 or pos_sum <= 0:
        return False
    top_share = top / pos_sum
    trimmed_avg = sum(rest) / len(rest)
    return top_share > 0.60 and trimmed_avg < min_trimmed_avg


def compute_market_status(taiex_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """由加權指數日收盤計算近 1 年高點回檔幅度、近 1／3 月漲跌與歷史三分門檻進度（-9% / -18% / -27%）。"""
    rows = []
    for r in taiex_rows:
        _c = r.get("close")
        if _c is None or isinstance(_c, bool):
            continue
        try:
            _cf = float(_c)
        except (TypeError, ValueError):
            continue
        if math.isfinite(_cf) and _cf > 0:
            rows.append(r)
    rows.sort(key=lambda x: x["date"])
    if not rows:
        return {
            "available": False,
            "note": "尚未同步加權指數資料，請先執行 python -X utf8 -m holdings.crash --update",
        }
    win = rows[-252:]
    last = win[-1]
    peak = max(win, key=lambda x: x["close"])
    idx_1m = max(0, len(win) - 22)
    idx_3m = max(0, len(win) - 64)
    d1m = win[idx_1m]
    d3m = win[idx_3m]
    d1y = win[0]

    dd = round((last["close"] / peak["close"] - 1.0) * 100.0, 2)
    ret_1m = round((last["close"] / d1m["close"] - 1.0) * 100.0, 2) if d1m["close"] else None
    ret_3m = round((last["close"] / d3m["close"] - 1.0) * 100.0, 2) if d3m["close"] else None
    ret_1y = round((last["close"] / d1y["close"] - 1.0) * 100.0, 2) if d1y["close"] else None

    tranches = []
    for i, thr in enumerate((-9.0, -18.0, -27.0), start=1):
        hit = dd <= thr
        tranches.append({
            "step": i,
            "threshold_pct": thr,
            "hit": hit,
            "gap_pct": round(dd - thr, 2),
            "label": f"第 {i} 份門檻（大盤自高點回檔 {thr:.0f}%）",
        })
    hit_count = sum(1 for t in tranches if t["hit"])
    if hit_count == 0:
        stage_text = f"加權指數自近 1 年高點回檔 {dd:+.2f}%，尚未觸及 -9% 歷史三分首段門檻。"
    elif hit_count == 1:
        stage_text = f"加權指數自近 1 年高點回檔 {dd:+.2f}%，已觸及第 1 段門檻（-9%），距第 2 段（-18%）尚有 {abs(dd + 18):.2f} 個百分點。"
    elif hit_count == 2:
        stage_text = f"加權指數自近 1 年高點回檔 {dd:+.2f}%，已觸及第 2 段門檻（-18%），距歷史平均降息修正基準（-27%）尚有 {abs(dd + 27):.2f} 個百分點。"
    else:
        stage_text = f"加權指數自近 1 年高點回檔 {dd:+.2f}%，已達歷史降息週期平均回檔基準（-27%）第 3 段門檻。"

    return {
        "available": True,
        "last_date": last["date"],
        "last_close": round(last["close"], 2),
        "peak_date": peak["date"],
        "peak_close": round(peak["close"], 2),
        "drawdown_pct": dd,
        "d1m_date": d1m["date"],
        "ret_1m_pct": ret_1m,
        "d3m_date": d3m["date"],
        "ret_3m_pct": ret_3m,
        "d1y_date": d1y["date"],
        "ret_1y_pct": ret_1y,
        "tranches_hit": hit_count,
        "tranches": tranches,
        "stage_text": stage_text,
        "src": last.get("src"),
    }


def _clean_stock_code(code: str) -> bool:
    return len(code) == 4 and code.isdigit()


# ── 資料同步（TWSE／TPEx 雙主機並跑，各自嚴守 PublicHttp 單主機節流） ───────

def sync_crash_data(
    store: Store | None = None,
    src: MarketSource | None = None,
    *,
    event_set: str = "all6",
    today: dt.date | None = None,
    log=print,
) -> dict[str, Any]:
    """抓取並快取全市場歷史崩盤快照、官方除權息／減資還原表與近期加權指數。

    所有歷史已結束日期皆以 ttl=None 永久快取於 cache/public 並寫入 market.db；
    第二次執行僅更新最新交易日行情、當月加權指數與最新月營收／本益比。
    """
    store = store or Store()
    today = today or dt.date.today()
    src = src or MarketSource(today=today)
    events = get_events(event_set)

    # 1. 更新近 13 個月加權指數（計算大盤高點、近 1/3/12 月基準交易日）
    log("[1/4] 同步 TWSE 官方加權指數（近 13 個月）...")
    taiex_months = _month_starts(today, 13)
    taiex_new = 0
    for m0 in taiex_months:
        ym = m0.strftime("%Y-%m")
        is_cur = ym == today.strftime("%Y-%m")
        if not is_cur and store.fetched("taiex_m", "sii", ym):
            continue
        rows = src.taiex_month(m0)
        if rows:
            taiex_new += store.upsert("taiex", rows)
            if not is_cur:
                store.mark("taiex_m", "sii", ym, len(rows))
    taiex_rows = [dict(r) for r in store.db.execute("SELECT * FROM taiex ORDER BY date")]
    mkt_status = compute_market_status(taiex_rows)
    if not mkt_status.get("available"):
        raise PublicDataError("無法取得 TWSE 加權指數資料，請確認網路連線後重試")

    # 2. 整理全部需要抓取的交易日與除權息／減資區間
    hist_dates: list[str] = []
    for ev in events:
        for k in ("peak", "trough", "m3", "m6", "y1"):
            if ev[k] not in hist_dates:
                hist_dates.append(ev[k])

    recent_dates: list[str] = []
    for k in ("d1y_date", "peak_date", "d3m_date", "d1m_date", "last_date"):
        d_iso = mkt_status.get(k)
        if d_iso and d_iso not in recent_dates and d_iso not in hist_dates:
            recent_dates.append(d_iso)

    all_dates = hist_dates + recent_dates
    last_date_iso = mkt_status["last_date"]

    adj_ranges: list[tuple[str, str, str]] = []
    for ev in events:
        adj_ranges.append((ev["id"], ev["peak"], ev["y1"]))
    if mkt_status.get("d1y_date") and last_date_iso:
        adj_ranges.append(("recent_1y", mkt_status["d1y_date"], last_date_iso))

    # 事先在主執行緒查出哪些已抓過（避免背景執行緒碰 SQLite 連線）
    pending_quotes: dict[str, list[str]] = {"sii": [], "otc": []}
    for mkt in ("sii", "otc"):
        for d_iso in all_dates:
            # 最新交易日若是今天可能盤中未收盤，非當日或已記 fetch_log 的歷史日可直接跳過
            if d_iso != today.isoformat() and store.fetched("crash_q", mkt, d_iso):
                continue
            pending_quotes[mkt].append(d_iso)

    pending_adj: dict[str, list[tuple[str, str, str]]] = {"sii": [], "otc": []}
    for mkt in ("sii", "otc"):
        for tag, s_iso, e_iso in adj_ranges:
            key_date = f"{s_iso}_{e_iso}"
            if tag != "recent_1y" and store.fetched("crash_adj", mkt, key_date):
                continue
            pending_adj[mkt].append((tag, s_iso, e_iso))

    need_per = not store.fetched("per*", "sii", last_date_iso) or not store.fetched("per*", "otc", last_date_iso)

    total_reqs = (
        len(pending_quotes["sii"]) + len(pending_quotes["otc"])
        + (len(pending_adj["sii"]) + len(pending_adj["otc"])) * 2
        + (2 if need_per else 0)
    )
    log(
        f"[2/4] 準備同步全市場歷史收盤與官方除權息／減資表（範圍 {event_set}，需補抓約 {total_reqs} 次官方請求；"
        f"過去日期會永久快取）..."
    )

    def _fetch_market_worker(mkt: str) -> dict[str, Any]:
        q_results: list[tuple[str, list[dict[str, Any]]]] = []
        adj_results: list[tuple[str, str, list[dict[str, Any]]]] = []
        per_rows: list[dict[str, Any]] = []
        errors: list[str] = []

        for idx, d_iso in enumerate(pending_quotes[mkt], start=1):
            d_obj = dt.date.fromisoformat(d_iso)
            try:
                rows = src.day("quotes", mkt, d_obj)
                q_results.append((d_iso, rows))
                if idx == 1 or idx % 5 == 0 or idx == len(pending_quotes[mkt]):
                    log(f"  [{mkt.upper()}] 歷史日收盤進度 {idx}/{len(pending_quotes[mkt])}（{d_iso}：{len(rows)} 檔）")
            except Exception as e:
                errors.append(f"{mkt} quotes {d_iso}: {e}")

        for tag, s_iso, e_iso in pending_adj[mkt]:
            s_d = dt.date.fromisoformat(s_iso)
            e_d = dt.date.fromisoformat(e_iso)
            combined: list[dict[str, Any]] = []
            adj_ok = True
            try:
                combined.extend(src.exright_range(mkt, s_d, e_d))
            except Exception as e:
                adj_ok = False
                errors.append(f"{mkt} exright {tag}: {e}")
            try:
                combined.extend(src.capred_range(mkt, s_d, e_d))
            except Exception as e:
                adj_ok = False
                errors.append(f"{mkt} capred {tag}: {e}")
            try:
                combined.extend(src.split_range(mkt, s_d, e_d))
            except Exception as e:
                adj_ok = False
                errors.append(f"{mkt} split {tag}: {e}")
            adj_results.append((tag, f"{s_iso}_{e_iso}", combined, adj_ok))
            log(f"  [{mkt.upper()}] 除權息＋減資還原表 {tag}（{s_iso}～{e_iso}）：{len(combined)} 筆")

        if need_per:
            try:
                per_rows = src.day("per", mkt, dt.date.fromisoformat(last_date_iso))
            except Exception as e:
                errors.append(f"{mkt} per {last_date_iso}: {e}")

        return {"mkt": mkt, "quotes": q_results, "adj": adj_results, "per": per_rows, "errors": errors}

    # TWSE 與 TPEx 屬不同主機，各開一條執行緒平行抓取，同時各自嚴守 PublicHttp 單主機節流
    with ThreadPoolExecutor(max_workers=2) as ex:
        futs = [ex.submit(_fetch_market_worker, m) for m in ("sii", "otc")]
        worker_out = [f.result() for f in futs]

    # 3. 主執行緒統一寫入 SQLite
    log("[3/4] 寫入本機 SQLite（crash_prices / crash_adj / names / per / revenue）...")
    inserted_px = 0
    inserted_adj = 0
    all_errors: list[str] = []
    # 先寫 otc 再寫 sii，確保同日萬一衝突時以上市為準
    worker_out.sort(key=lambda x: 0 if x["mkt"] == "otc" else 1)
    for res in worker_out:
        mkt = res["mkt"]
        all_errors.extend(res["errors"])
        for d_iso, rows in res["quotes"]:
            clean_px = [
                {"code": r["code"], "date": d_iso, "close": r["close"], "src": r["src"]}
                for r in rows
                if _clean_stock_code(r.get("code") or "") and r.get("close") is not None
            ]
            if clean_px:
                inserted_px += store.upsert("crash_prices", clean_px)
                if d_iso != today.isoformat():
                    store.mark("crash_q", mkt, d_iso, len(clean_px))
            if d_iso == last_date_iso and rows:
                store.upsert("names", [{"code": r["code"], "market": mkt, "name": r["name"]} for r in rows])
        for item in res["adj"]:
            tag, key_date, arows = item[0], item[1], item[2]
            adj_ok = item[3] if len(item) >= 4 else True
            clean_adj = [r for r in arows if _clean_stock_code(r.get("code") or "")]
            if clean_adj:
                inserted_adj += store.upsert("crash_adj", clean_adj)
            if tag != "recent_1y" and adj_ok:
                store.mark("crash_adj", mkt, key_date, len(clean_adj))
        if res["per"]:
            store.upsert("per", res["per"])
            store.mark("per*", mkt, last_date_iso, len(res["per"]))

    # 4. 更新全市場最新月營收與官方產業別（上市＋上櫃各一次 OpenAPI）
    rev_rows = src.revenue()
    rev_n = store.upsert("revenue", rev_rows) if rev_rows else 0
    log(f"[4/4] 同步完成：收盤 {inserted_px} 筆、還原事件 {inserted_adj} 筆、月營收與產業別 {rev_n} 檔。")

    return {
        "event_set": event_set,
        "last_trading_day": last_date_iso,
        "taiex_rows": len(taiex_rows),
        "inserted_prices": inserted_px,
        "inserted_adj": inserted_adj,
        "revenue_rows": rev_n,
        "errors": all_errors,
        "market_status": mkt_status,
    }


# ── 全市場與個股崩盤統計計算（純本機 SQLite，毫秒級） ────────────────────────

def _load_holding_codes(store: Store) -> set[str]:
    """若本機已有 private/holdings-*.csv，回傳持有中股票代號集合；沒有則回空集合。"""
    try:
        hs, _ = load_holdings()
        resolve_codes(hs, store.names())
        return {h.code for h in hs if h.code}
    except Exception:
        return set()


def compute_crash_ranking(
    store: Store | None = None,
    *,
    event_set: str = "classic4",
    codes: list[str] | None = None,
    tech_only: bool = False,
    deep_only: bool = False,
    strict: bool = False,
    min_price: float | None = None,
    min_avg_1y: float | None = None,
    rebound_threshold: float = 30.0,
    holdings_only: bool = False,
    limit: int | None = None,
) -> dict[str, Any]:
    """從本機 market.db 計算全市場（或指定代號池）崩盤漲跌統計與林區三條件篩選結果。"""
    store = store or Store()
    events = get_events(event_set)
    taiex_rows = [dict(r) for r in store.db.execute("SELECT * FROM taiex ORDER BY date")]
    mkt = compute_market_status(taiex_rows)

    needed_dates: set[str] = set()
    modern_ref_events = [ev for ev in ALL_EVENTS if ev["short"] in ("2015", "2018", "2020", "2022")]
    for ev in list(events) + modern_ref_events:
        for k in ("peak", "trough", "m3", "m6", "y1"):
            needed_dates.add(ev[k])
    for k in ("d1y_date", "peak_date", "d3m_date", "d1m_date", "last_date"):
        if mkt.get(k):
            needed_dates.add(mkt[k])

    if not needed_dates:
        return {
            "ready": False,
            "error": "本機尚未建立崩盤歷史基準資料，請先執行：python -X utf8 -m holdings.crash --update",
            "event_set": event_set,
            "events": events,
            "market_status": mkt,
            "rows": [],
        }

    # 一次讀出所需日期之全市場收盤價
    placeholders = ",".join("?" * len(needed_dates))
    px_by_code: dict[str, dict[str, float]] = {}
    for r in store.db.execute(
        f"SELECT code, date, close FROM crash_prices WHERE date IN ({placeholders})",
        tuple(needed_dates),
    ):
        px_by_code.setdefault(r["code"], {})[r["date"]] = r["close"]

    if not px_by_code:
        return {
            "ready": False,
            "error": "本機 crash_prices 表尚無資料，請先執行：python -X utf8 -m holdings.crash --update",
            "event_set": event_set,
            "events": events,
            "market_status": mkt,
            "rows": [],
        }

    # 讀出官方除權息與減資還原表
    adj_by_code: dict[str, list[dict[str, Any]]] = {}
    for r in store.db.execute("SELECT code, date, kind, factor FROM crash_adj ORDER BY date"):
        adj_by_code.setdefault(r["code"], []).append(dict(r))

    names_map = store.names()
    rev_date = store.latest_date("revenue")
    rev_map: dict[str, dict[str, Any]] = {}
    if rev_date:
        for r in store.db.execute("SELECT code, yoy, cum_yoy, industry FROM revenue WHERE date=?", (rev_date,)):
            rev_map[r["code"]] = dict(r)

    per_date = store.latest_date("per")
    per_map: dict[str, dict[str, Any]] = {}
    if per_date:
        for r in store.db.execute("SELECT code, pe, pb, yield FROM per WHERE date=?", (per_date,)):
            per_map[r["code"]] = dict(r)

    # 計算各產業本益比中位數（用於條件 3 客觀估值比對）
    ind_pe_vals: dict[str, list[float]] = {}
    for c, rv in rev_map.items():
        ind = rv.get("industry") or ""
        pe = (per_map.get(c) or {}).get("pe")
        if ind and pe is not None and 0 < pe < 200:
            ind_pe_vals.setdefault(ind, []).append(pe)
    ind_pe_median = {k: round(statistics.median(v), 1) for k, v in ind_pe_vals.items() if len(v) >= 3}

    holding_codes = _load_holding_codes(store)
    last_d = mkt.get("last_date")
    peak_d = mkt.get("peak_date")
    d1m = mkt.get("d1m_date")
    d3m = mkt.get("d3m_date")
    d1y = mkt.get("d1y_date")
    mkt_dd = mkt.get("drawdown_pct")
    mkt_1m = mkt.get("ret_1m_pct")

    if codes is not None:
        universe_codes = [c.strip() for c in codes if c.strip()]
    else:
        # 預設全市場目前掛牌之 4 碼上市櫃普通股（有最新收盤價或有歷史收盤紀錄）
        universe_codes = sorted(
            c for c in px_by_code
            if _clean_stock_code(c) and (last_d is None or last_d in px_by_code[c])
        )
        if not universe_codes:
            universe_codes = sorted(c for c in px_by_code if _clean_stock_code(c))

    min_valid = 3 if event_set == "classic4" else 4
    rows_out: list[dict[str, Any]] = []

    for code in universe_codes:
        pmap = px_by_code.get(code) or {}
        adjs = adj_by_code.get(code) or []
        nm_info = names_map.get(code) or {}
        rv = rev_map.get(code) or {}
        pm = per_map.get(code) or {}

        name = nm_info.get("name") or code
        market = nm_info.get("market") or ""
        industry = rv.get("industry") or "未分類"
        cum_yoy = rv.get("cum_yoy")
        yoy = rv.get("yoy")
        pe = pm.get("pe")
        pb = pm.get("pb")
        yld = pm.get("yield")
        ind_pe = ind_pe_median.get(industry)

        # 逐次歷史崩盤還原報酬
        ev_details: list[dict[str, Any]] = []
        r1y_list: list[float] = []
        r6m_list: list[float] = []
        r3m_list: list[float] = []
        dd_list: list[float] = []
        big_hits = 0
        beat_mkt_hits = 0

        for ev in events:
            p_pk = pmap.get(ev["peak"])
            p_tr = pmap.get(ev["trough"])
            p_3m = pmap.get(ev["m3"])
            p_6m = pmap.get(ev["m6"])
            p_1y = pmap.get(ev["y1"])

            dd, _ = adjusted_return(p_pk, p_tr, adjs, ev["peak"], ev["trough"])
            r3m, _ = adjusted_return(p_tr, p_3m, adjs, ev["trough"], ev["m3"])
            r6m, _ = adjusted_return(p_tr, p_6m, adjs, ev["trough"], ev["m6"])
            r1y, mult_1y = adjusted_return(p_tr, p_1y, adjs, ev["trough"], ev["y1"])

            if dd is not None:
                dd_list.append(dd)
            if r3m is not None:
                r3m_list.append(r3m)
            if r6m is not None:
                r6m_list.append(r6m)
            if r1y is not None:
                r1y_list.append(r1y)
                if r1y >= rebound_threshold:
                    big_hits += 1
                if r1y > ev["taiex_1y"]:
                    beat_mkt_hits += 1

            ev_details.append({
                "id": ev["id"],
                "name": ev["name"],
                "short": ev["short"],
                "trough_date": ev["trough"],
                "y1_date": ev["y1"],
                "trough_price": p_tr,
                "y1_price": p_1y,
                "adj_mult_1y": mult_1y if r1y is not None else None,
                "crash_dd": dd,
                "r3m": r3m,
                "r6m": r6m,
                "r1y": r1y,
                "taiex_dd": ev["taiex_dd"],
                "taiex_1y": ev["taiex_1y"],
                "big_hit": (r1y is not None and r1y >= rebound_threshold),
                "beat_mkt": (r1y is not None and r1y > ev["taiex_1y"]),
            })

        valid_events = len(r1y_list)
        avg_1y = round(sum(r1y_list) / valid_events, 2) if valid_events else None
        median_1y = round(statistics.median(r1y_list), 2) if valid_events else None
        trimmed_avg_1y = (
            round(sum(sorted(r1y_list)[:-1]) / (valid_events - 1), 2)
            if valid_events >= 2 else avg_1y
        )
        avg_6m = round(sum(r6m_list) / len(r6m_list), 2) if r6m_list else None
        avg_3m = round(sum(r3m_list) / len(r3m_list), 2) if r3m_list else None
        avg_dd = round(sum(dd_list) / len(dd_list), 2) if dd_list else None
        hit_rate = round(big_hits / valid_events * 100.0, 1) if valid_events else None
        spike_skew = detect_single_spike_skew(r1y_list)

        # 本次波段表現（官方除權息／減資還原）
        cur_price = pmap.get(last_d) if last_d else None
        ret_peak, _ = adjusted_return(pmap.get(peak_d), cur_price, adjs, peak_d, last_d) if (peak_d and last_d) else (None, 1.0)
        ret_1m, _ = adjusted_return(pmap.get(d1m), cur_price, adjs, d1m, last_d) if (d1m and last_d) else (None, 1.0)
        ret_3m, _ = adjusted_return(pmap.get(d3m), cur_price, adjs, d3m, last_d) if (d3m and last_d) else (None, 1.0)
        ret_1y, _ = adjusted_return(pmap.get(d1y), cur_price, adjs, d1y, last_d) if (d1y and last_d) else (None, 1.0)

        # 本次是否跌深（跌幅超越大盤）
        deeper = False
        if mkt_dd is not None and mkt_dd <= -3.0 and ret_peak is not None:
            deeper = ret_peak < mkt_dd
        elif mkt_1m is not None and ret_1m is not None:
            deeper = ret_1m < min(mkt_1m, -5.0)

        # 低價／長期弱勢真殺地雷防呆提醒
        warn_reasons = []
        if cur_price is not None and cur_price < 20.0:
            warn_reasons.append("股價低於 20 元")
        if ret_1y is not None and ret_1y <= -35.0 and (cum_yoy is None or cum_yoy < 0):
            warn_reasons.append("近 1 年跌超 35% 且營收衰退")
        if pe is None and (cum_yoy is not None and cum_yoy < -15.0):
            warn_reasons.append("無正本益比且累計營收明顯衰退")
        zombie_warning = bool(warn_reasons)

        # 林區三大條件客觀檢驗（不設靜態 PE 硬上限，僅要求正獲利防虧損殭屍股＋累計營收正成長）
        cond1_tech = industry in TECH_UPSTREAM_INDUSTRIES
        cond2_hist = (valid_events >= min_valid) and (hit_rate is not None and hit_rate >= 75.0) and (not spike_skew)
        cond2_deep = deeper and (not zombie_warning)
        pe_positive = pe is not None and pe > 0
        cond3_fund = (cum_yoy is not None and cum_yoy > 0) and pe_positive

        if valid_events < min_valid:
            status = "歷史樣本不足"
        elif zombie_warning and deeper:
            status = "留意基本面惡化"
        elif cond1_tech and cond2_hist and cond2_deep and cond3_fund:
            status = "符合三條件（核心觀察）"
        elif cond2_hist and cond2_deep:
            status = "歷史高彈性・條件待核"
        elif cond2_hist:
            status = "歷史高彈性・本次抗跌"
        else:
            status = "一般樣本"

        # 分齡雙軌制（解決 2012 年後掛牌之台灣 AI 核心龍頭因無 2008/2011 紀錄被機械式歸入樣本不足排擠）
        mod_r1ys: list[float] = []
        mod_hits = 0
        for mev in modern_ref_events:
            mr1, _ = adjusted_return(pmap.get(mev["trough"]), pmap.get(mev["y1"]), adjs, mev["trough"], mev["y1"])
            if mr1 is not None:
                mod_r1ys.append(mr1)
                if mr1 >= rebound_threshold:
                    mod_hits += 1
        mod_valid = len(mod_r1ys)
        mod_avg = round(sum(mod_r1ys) / mod_valid, 1) if mod_valid else None
        mod_hit_rate = round(mod_hits / mod_valid * 100.0, 1) if mod_valid else None
        mod_skew = detect_single_spike_skew(mod_r1ys)

        emerging_track = None
        if valid_events < min_valid and cond1_tech and cond2_deep and pe_positive and (cum_yoy is not None and cum_yoy >= 15.0):
            if mod_valid >= 2 and mod_hit_rate is not None and mod_hit_rate >= 75.0 and not mod_skew:
                emerging_track = "中生代崩盤實證（現代股災達標）"
            elif mod_valid < 2 and cum_yoy >= 25.0:
                emerging_track = "新掛牌高成長錯殺觀察"

        if mod_valid > 0:
            modern_crash_summary = f"{mod_hits}/{mod_valid} 次大漲（均 {mod_avg:+.1f}%）"
        else:
            modern_crash_summary = "2022 後新掛牌（無舊股災樣本）"

        item = {
            "code": code,
            "name": name,
            "market": market,
            "industry": industry,
            "is_holding": code in holding_codes,
            "price": round(cur_price, 2) if cur_price is not None else None,
            "ret_from_peak": ret_peak,
            "ret_1m": ret_1m,
            "ret_3m": ret_3m,
            "ret_1y": ret_1y,
            "avg_1y": avg_1y,
            "median_1y": median_1y,
            "trimmed_avg_1y": trimmed_avg_1y,
            "avg_6m": avg_6m,
            "avg_3m": avg_3m,
            "avg_dd": avg_dd,
            "valid_events": valid_events,
            "total_events": len(events),
            "big_hits": big_hits,
            "hit_rate": hit_rate,
            "beat_mkt_hits": beat_mkt_hits,
            "single_spike_skew": spike_skew,
            "modern_valid_events": mod_valid,
            "modern_avg_1y": mod_avg,
            "modern_hit_rate": mod_hit_rate,
            "modern_crash_summary": modern_crash_summary,
            "emerging_track": emerging_track,
            "cum_yoy": round(cum_yoy, 1) if cum_yoy is not None else None,
            "yoy": round(yoy, 1) if yoy is not None else None,
            "pe": round(pe, 1) if pe is not None else None,
            "pb": round(pb, 2) if pb is not None else None,
            "yield": round(yld, 2) if yld is not None else None,
            "ind_pe_median": ind_pe,
            "checks": {
                "cond1_tech": cond1_tech,
                "cond2_hist": cond2_hist,
                "cond2_deep": cond2_deep,
                "cond3_fund": cond3_fund,
            },
            "deeper_than_market": deeper,
            "zombie_warning": zombie_warning,
            "warn_reasons": warn_reasons,
            "status": status,
            "events": ev_details,
        }
        rows_out.append(item)

    # 依「大盤低點 1 年後平均還原漲幅」由高至低排序（對齊方法庫第 1 節步驟 3）
    rows_out.sort(
        key=lambda x: (
            x["avg_1y"] is not None,
            x["avg_1y"] if x["avg_1y"] is not None else -9999.0,
            x["trimmed_avg_1y"] if x["trimmed_avg_1y"] is not None else -9999.0,
        ),
        reverse=True,
    )

    total_universe = len(rows_out)
    filtered = rows_out
    if holdings_only:
        filtered = [x for x in filtered if x["is_holding"]]
    if tech_only:
        filtered = [x for x in filtered if x["checks"]["cond1_tech"]]
    if deep_only:
        filtered = [x for x in filtered if x["deeper_than_market"]]
    if strict:
        filtered = [
            x for x in filtered
            if x["checks"]["cond1_tech"]
            and x["checks"]["cond2_hist"]
            and x["checks"]["cond2_deep"]
            and x["checks"]["cond3_fund"]
        ]
    if min_price is not None:
        filtered = [x for x in filtered if x["price"] is not None and x["price"] >= min_price]
    if min_avg_1y is not None:
        filtered = [x for x in filtered if x["avg_1y"] is not None and x["avg_1y"] >= min_avg_1y]

    matched_count = len(filtered)
    if limit is not None and limit > 0:
        filtered = filtered[:limit]

    # 組裝分齡雙軌之「新世代高彈性科技成長池」
    emerging_pool = [
        x for x in rows_out
        if x.get("emerging_track") is not None
        and (not holdings_only or x["is_holding"])
        and (min_price is None or (x["price"] is not None and x["price"] >= min_price))
    ]
    emerging_pool.sort(
        key=lambda x: (
            1 if x["emerging_track"].startswith("中生代") else 0,
            x["modern_avg_1y"] if x.get("modern_avg_1y") is not None else -9999.0,
            x["cum_yoy"] if x.get("cum_yoy") is not None else -9999.0,
        ),
        reverse=True,
    )
    emerging_out = emerging_pool[:limit] if (limit is not None and limit > 0) else emerging_pool

    # 統計摘要（方便 CLI 與互動頁顯示）
    summary = {
        "total_universe": total_universe,
        "core_matched": sum(1 for x in rows_out if x["status"] == "符合三條件（核心觀察）"),
        "emerging_growth_count": len(emerging_pool),
        "hist_consistent": sum(1 for x in rows_out if x["checks"]["cond2_hist"]),
        "deeper_count": sum(1 for x in rows_out if x["deeper_than_market"]),
        "skew_excluded": sum(1 for x in rows_out if x["single_spike_skew"]),
        "holdings_count": sum(1 for x in rows_out if x["is_holding"]),
    }

    return {
        "ready": True,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "event_set": event_set,
        "events": events,
        "rebound_threshold_pct": rebound_threshold,
        "min_valid_events": min_valid,
        "rev_date": rev_date,
        "per_date": per_date,
        "market_status": mkt,
        "summary": summary,
        "matched_count": matched_count,
        "rows": filtered,
        "emerging_growth_rows": emerging_out,
        "disclaimer": DISCLAIMER,
    }


def stock_crash_report(stock_code: str, store: Store | None = None, *, event_set: str = "all6") -> dict[str, Any]:
    """單一股票歷次崩盤還原統計（供 PublicClient.get_crash_statistics 與體檢卡呼叫）。"""
    store = store or Store()
    code = str(stock_code).strip()
    rep = compute_crash_ranking(store, event_set=event_set, codes=[code])
    if not rep.get("ready"):
        return {
            "stock_code": code,
            "error": rep.get("error") or "本機尚無崩盤統計資料，請先執行 python -X utf8 -m holdings.crash --update",
            "data_source": "public",
        }
    row = rep["rows"][0] if rep["rows"] else None
    if not row:
        return {"stock_code": code, "error": f"本機崩盤基準表查無 {code}", "data_source": "public"}

    # 同時附經典 4 次與完整 6 次摘要
    c4_rep = compute_crash_ranking(store, event_set="classic4", codes=[code])
    c4_row = c4_rep["rows"][0] if c4_rep.get("rows") else None
    return {
        "stock_code": code,
        "stock_name": row["name"],
        "industry": row["industry"],
        "data_source": "public",
        "method": "TWSE／TPEx 官方歷史日收盤 ＋ 官方除權息（TWT49U／exDailyQ）與減資（TWTAUU／revivt）還原計算",
        "market_status": rep["market_status"],
        "classic4_summary": {
            "valid_events": c4_row["valid_events"],
            "avg_1y_pct": c4_row["avg_1y"],
            "median_1y_pct": c4_row["median_1y"],
            "trimmed_avg_1y_pct": c4_row["trimmed_avg_1y"],
            "big_hits": c4_row["big_hits"],
            "hit_rate_pct": c4_row["hit_rate"],
            "single_spike_skew": c4_row["single_spike_skew"],
            "status": c4_row["status"],
        } if c4_row else None,
        "all6_summary": {
            "valid_events": row["valid_events"],
            "avg_1y_pct": row["avg_1y"],
            "median_1y_pct": row["median_1y"],
            "trimmed_avg_1y_pct": row["trimmed_avg_1y"],
            "big_hits": row["big_hits"],
            "hit_rate_pct": row["hit_rate"],
            "single_spike_skew": row["single_spike_skew"],
            "status": row["status"],
        },
        "current_drawdown": {
            "price": row["price"],
            "ret_from_peak_pct": row["ret_from_peak"],
            "ret_1m_pct": row["ret_1m"],
            "ret_3m_pct": row["ret_3m"],
            "ret_1y_pct": row["ret_1y"],
            "deeper_than_market": row["deeper_than_market"],
        },
        "checks": row["checks"],
        "events": row["events"],
        "disclaimer": DISCLAIMER,
    }


# ── 輸出格式化（Markdown 與獨立互動 HTML） ────────────────────────────────────

def _fmt_pct(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v:+.1f}%"


def _mark(ok: bool) -> str:
    return "✓" if ok else "✗"


def format_markdown(report: dict[str, Any], *, show_details: int = 5) -> str:
    """輸出純文字 Markdown 崩盤選股排行與條件矩陣（零 LaTeX、零買賣禁語）。"""
    if not report.get("ready"):
        return f"# 崩盤漲跌統計（尚未初始化）\n\n{report.get('error', '')}"

    ev_label = "經典 4 次（2008 / 2011 / 2015 / 2018）" if report["event_set"] == "classic4" else "完整 6 次（2008 / 2011 / 2015 / 2018 / 2020 / 2022）"
    mkt = report.get("market_status") or {}
    sm = report.get("summary") or {}
    rows = report.get("rows") or []

    L = [
        "# 【M3 崩盤選股】全市場崩盤漲跌統計與條件檢驗",
        f"**基準事件**：{ev_label} ｜ **大漲認定門檻**：低點後 1 年還原 >= +{report['rebound_threshold_pct']:.0f}% ｜ "
        f"**資料來源**：TWSE／TPEx 官方歷史行情、除權息與減資表",
        f"**全市場掃描**：{sm.get('total_universe', 0)} 檔 ｜ **符合林區三條件**：{sm.get('core_matched', 0)} 檔 ｜ "
        f"**歷史一致性通過**：{sm.get('hist_consistent', 0)} 檔 ｜ **單次扭曲標記**：{sm.get('skew_excluded', 0)} 檔",
        "",
    ]

    if mkt.get("available"):
        L += [
            "## 一、大盤回檔位階與三分門檻進度（方法庫第 1 節）",
            f"- **加權指數（{mkt['last_date']}）**：`{mkt['last_close']:,.2f}`（近 1 年高點 `{mkt['peak_close']:,.2f}`，日期 {mkt['peak_date']}）",
            f"- **波段變動**：自近 1 年高點 `{_fmt_pct(mkt['drawdown_pct'])}` ｜ 近 1 月 `{_fmt_pct(mkt['ret_1m_pct'])}` ｜ 近 3 月 `{_fmt_pct(mkt['ret_3m_pct'])}`",
            f"- **進度摘要**：{mkt['stage_text']}",
            "| 門檻階段 | 參考波段回檔 | 狀態 | 距門檻差距 |",
            "| :--- | :---: | :---: | :---: |",
        ]
        for tr in mkt.get("tranches") or []:
            st_txt = "已觸及" if tr["hit"] else "未觸及"
            L.append(f"| {tr['label']} | {tr['threshold_pct']:.0f}% | {st_txt} | {tr['gap_pct']:+.2f}% |")
        L.append("")

    L += [
        f"## 二、崩盤反彈排序結果（顯示 {len(rows)} 檔，符合篩選共 {report['matched_count']} 檔）",
        "",
    ]

    if not rows:
        L += ["> 目前篩選條件下無符合標的，可放寬 `--strict` 或改用預設清單檢視全市場排序。", "", DISCLAIMER]
        return "\n".join(L)

    L += [
        "| 代號與名稱 | 產業 | 現價 | 波段跌幅 | 近1月 | 1年後均漲 | 中位數 | 去最高均 | 歷史勝率 | 累計營收 | PE | 三條件(科/史/深/基) | 狀態 |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :---: | :--- |",
    ]
    for r in rows:
        ck = r["checks"]
        c_str = f"{_mark(ck['cond1_tech'])}{_mark(ck['cond2_hist'])}{_mark(ck['cond2_deep'])}{_mark(ck['cond3_fund'])}"
        hit_s = f"{r['big_hits']}/{r['valid_events']}" + (" (偏)" if r["single_spike_skew"] else "")
        hold_mark = " ★" if r.get("is_holding") else ""
        pe_s = f"{r['pe']}" if r["pe"] is not None else "—"
        px_s = f"{r['price']}" if r["price"] is not None else "—"
        L.append(
            f"| **{r['code']} {r['name']}**{hold_mark} | {r['industry']} | {px_s} | {_fmt_pct(r['ret_from_peak'])} | "
            f"{_fmt_pct(r['ret_1m'])} | **{_fmt_pct(r['avg_1y'])}** | {_fmt_pct(r['median_1y'])} | "
            f"{_fmt_pct(r['trimmed_avg_1y'])} | {hit_s} | {_fmt_pct(r['cum_yoy'])} | {pe_s} | `{c_str}` | {r['status']} |"
        )

    em_rows = report.get("emerging_growth_rows") or []
    if em_rows:
        L += [
            "",
            f"## 二之二、分齡雙軌：2012 後新掛牌高彈性科技成長池（共 {sm.get('emerging_growth_count', len(em_rows))} 檔，顯示前 {min(15, len(em_rows))} 檔）",
            "> 說明：老牌股（2011 前掛牌）要求經歷經典股災 >= 3 次；針對 2012 年後掛牌之台灣 AI／半導體新銳龍頭，改以現代股災（2015/2018/2020/2022）實績與高營收成長雙軌並列。",
            "",
            "| 代號與名稱 | 產業 | 現價 | 波段跌幅 | 現代股災實證(2015-2022) | 累計營收年增 | PE | 分齡雙軌定位 |",
            "| :--- | :--- | ---: | ---: | :--- | ---: | ---: | :--- |",
        ]
        for er in em_rows[:15]:
            pe_s = f"{er['pe']}" if er["pe"] is not None else "—"
            px_s = f"{er['price']}" if er["price"] is not None else "—"
            L.append(
                f"| **{er['code']} {er['name']}** | {er['industry']} | {px_s} | {_fmt_pct(er['ret_from_peak'])} | "
                f"{er.get('modern_crash_summary', '—')} | {_fmt_pct(er['cum_yoy'])} | {pe_s} | {er.get('emerging_track', '')} |"
            )

    if show_details > 0:
        L += ["", "## 三、前段標的歷次崩盤還原明細（對照同期大盤）", ""]
        for r in rows[:show_details]:
            warn_s = f" ⚠️ {', '.join(r['warn_reasons'])}" if r["warn_reasons"] else ""
            L.append(f"### {r['code']} {r['name']}（{r['industry']}｜{r['status']}）{warn_s}")
            L.append(
                f"- **彙總**：低點後 1 年平均 `{_fmt_pct(r['avg_1y'])}`（中位數 `{_fmt_pct(r['median_1y'])}`、去最高值均 `{_fmt_pct(r['trimmed_avg_1y'])}`）、"
                f"半年均 `{_fmt_pct(r['avg_6m'])}`、3 月均 `{_fmt_pct(r['avg_3m'])}`、歷史勝率 `{r['big_hits']}/{r['valid_events']}`"
                f"（勝大盤 `{r['beat_mkt_hits']}/{r['valid_events']}`）"
            )
            L.append("| 股災事件 | 大盤跌幅 | 個股跌幅 | 低點後3月 | 低點後半年 | 低點後1年(還原) | 同期大盤1年 | 還原係數 |")
            L.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
            for ev in r["events"]:
                mult_s = f"×{ev['adj_mult_1y']:.3f}" if ev.get("adj_mult_1y") is not None else "—"
                L.append(
                    f"| {ev['name']} | {_fmt_pct(ev['taiex_dd'])} | {_fmt_pct(ev['crash_dd'])} | "
                    f"{_fmt_pct(ev['r3m'])} | {_fmt_pct(ev['r6m'])} | {_fmt_pct(ev['r1y'])} | "
                    f"{_fmt_pct(ev['taiex_1y'])} | {mult_s} |"
                )
            L.append("")

    L += ["---", DISCLAIMER]
    return "\n".join(L)


def build_crash_html(store: Store | None = None, *, out_path: Path = OUT_HTML) -> Path:
    """輸出單頁離線互動 HTML（同時內嵌經典 4 次與完整 6 次全市場統計，免後端即時篩選排序）。"""
    store = store or Store()
    rep4 = compute_crash_ranking(store, event_set="classic4")
    rep6 = compute_crash_ranking(store, event_set="all6")
    if not rep4.get("ready"):
        raise RuntimeError(rep4.get("error") or "尚無崩盤統計資料，請先執行 --update")

    # 只打包精簡必要欄位，控制單檔體積（1,900 檔約 ~1.2 MB，瀏覽器毫秒渲染）
    def _slim(rep: dict[str, Any]) -> dict[str, Any]:
        return {
            "event_set": rep["event_set"],
            "events": rep["events"],
            "summary": rep["summary"],
            "rows": rep["rows"],
            "emerging_growth_rows": rep.get("emerging_growth_rows") or [],
        }

    bundle = {
        "generated_at": rep4["generated_at"],
        "rev_date": rep4["rev_date"],
        "per_date": rep4["per_date"],
        "rebound_threshold_pct": rep4["rebound_threshold_pct"],
        "market_status": rep4["market_status"],
        "disclaimer": DISCLAIMER,
        "sets": {
            "classic4": _slim(rep4),
            "all6": _slim(rep6),
        },
    }
    tpl = inject_os_ui((HERE / "crash_dashboard.html").read_text(encoding="utf-8"))
    payload = json.dumps(bundle, ensure_ascii=False).replace("</", "<\\/")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text_v32(out_path, tpl.replace("/*__DATA__*/null", payload))
    return out_path


# ── CLI 入口 ──────────────────────────────────────────────────────────────────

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

def main(argv: list[str] | None = None) -> int:
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="UAnalyze M3 崩盤選股與全市場崩盤漲跌統計引擎")
    ap.add_argument("--update", action="store_true", help="從 TWSE／TPEx 官方端點同步歷史崩盤與近期波段資料（過去日期永久快取）")
    ap.add_argument("--events", choices=("classic4", "all6"), default="classic4",
                    help="歷史崩盤事件組：classic4（2008/11/15/18，對齊優分析）或 all6（加 2020/2022）")
    ap.add_argument("--code", help="查詢指定個股（逗號分隔，如 '2330,6187,2467'）")
    ap.add_argument("--tech-only", action="store_true", help="只顯示科技與硬體上游循環族群")
    ap.add_argument("--deep-only", action="store_true", help="只顯示本次波段跌幅深於大盤之標的")
    ap.add_argument("--strict", action="store_true", help="套用林區全部三大條件交集（科技上游＋歷史勝率達標且無單次扭曲＋本次跌深＋營收正成長與合理 PE）")
    ap.add_argument("--holdings", action="store_true", help="只顯示本機持股清單中的標的（空頭換股彈性對照）")
    ap.add_argument("--min-price", type=float, default=None, help="最低股價門檻（建議 20 排除低價地雷）")
    ap.add_argument("--min-avg", type=float, default=None, help="低點後 1 年平均還原漲幅下限（%%）")
    ap.add_argument("--limit", type=int, default=30, help="最多顯示筆數（預設 30）")
    ap.add_argument("--html", action="store_true", help="輸出單頁離線互動網頁至 private/dashboard/crash.html")
    ap.add_argument("--format", choices=("markdown", "json"), default="markdown", help="終端輸出格式")
    args = ap.parse_args(argv)

    store = Store()
    if args.update:
        sync_crash_data(store, event_set="all6")

    codes_arg = [c.strip() for c in args.code.replace("，", ",").split(",") if c.strip()] if args.code else None
    rep = compute_crash_ranking(
        store,
        event_set=args.events,
        codes=codes_arg,
        tech_only=args.tech_only,
        deep_only=args.deep_only,
        strict=args.strict,
        min_price=args.min_price,
        min_avg_1y=args.min_avg,
        holdings_only=args.holdings,
        limit=None if codes_arg else args.limit,
    )

    if args.html and rep.get("ready"):
        p = build_crash_html(store)
        print(f"[互動網頁已產出] {p}", file=sys.stderr if args.format == "json" else sys.stdout)

    if args.format == "json":
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(format_markdown(rep, show_details=len(codes_arg) if codes_arg else 5))
    return 0


if __name__ == "__main__":
    sys.exit(main())
