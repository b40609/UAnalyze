"""UAnalyze 4.0 五維全景市場體制感知層（Phase A 核心）。

整合 100% 免費官方公開資料（TWSE／TPEx／期交所 OpenAPI／國發會 Open Data 6099／
美國財政部殖利率曲線／CBOE VIX），每日產出 `regime_snapshot.json`，涵蓋五大維度：
  1. 總經與實體景氣（國發會燈號、領先÷落後比、外銷訂單動向、半導體設備進口、美債 10Y/2Y、USD/TWD）
  2. 大盤體制與市場內部寬度（TAIEX／TPEx／扣除台積電背離、-9/-18/-27% 回撤刻度、除權息還原寬度分、Jump Model）
  3. 籌碼槓桿與恐慌情緒（全市場融資餘額變化、近似整戶融資維持率、外資期貨淨部位、Put/Call Ratio、CBOE VIX）
  4. 台股時間與財報日曆狀態機（月營收窗 1-10 日、四大季報窗、財報空窗作夢期、除權息假破線季節提醒）
  5. 產業輪動與跨市場傳導（30+ 產業營收景氣矩陣、外資 20 日集中族群、RRG 相對強弱四象限）

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 -m holdings.regime --update          # 同步官方總經、大盤/櫃買、期交所、美債、VIX 與市場寬度
  python -X utf8 -m holdings.regime                   # 毫秒級由本機 market.db 產出五維全景報告（Markdown）
  python -X utf8 -m holdings.regime --format json     # 輸出完整 JSON 並更新 private/data/regime_snapshot.json
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any

from .crash import compute_market_status
from .os_ui import inject_os_ui
from .portfolio import PRIVATE
from .sources import MarketSource
from .store import Store, plausible_adj_factor

SNAPSHOT_PATH = PRIVATE / "data" / "regime_snapshot.json"
OUT_HTML = PRIVATE / "dashboard" / "regime.html"
HERE = Path(__file__).resolve().parent

DISCLAIMER = (
    "免責聲明：本全景市場體制雷達完全由證交所、櫃買中心、期交所、國發會、美國財政部與 CBOE "
    "官方公開資料計算，僅供客觀宏觀與市場結構研究輔助，不構成任何投資推介或操作建議。"
)


def _month_starts(today: dt.date, n: int) -> list[dt.date]:
    out, y, m = [], today.year, today.month
    for _ in range(n):
        out.append(dt.date(y, m, 1))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out[::-1]


def _clean_code(code: str) -> bool:
    return len(code) == 4 and code.isdigit()


def _merge_market_stats(store: Store, updates_by_date: dict[str, dict[str, Any]]) -> int:
    """保留既有非空欄位之安全合併寫入 market_stats，避免不同來源互蓋成 NULL。"""
    if not updates_by_date:
        return 0
    existing = {
        r["date"]: dict(r)
        for r in store.db.execute("SELECT * FROM market_stats")
    }
    merged_rows = []
    for d_iso, patch in sorted(updates_by_date.items()):
        base = existing.get(d_iso, {"date": d_iso})
        for k, v in patch.items():
            if v is not None:
                if k == "src":
                    cur_tokens = [t.strip() for t in str(base.get("src") or "").split(";") if t.strip()]
                    new_tokens = [t.strip() for t in str(v).split(";") if t.strip()]
                    for tok in new_tokens:
                        if tok not in cur_tokens:
                            cur_tokens.append(tok)
                    if cur_tokens:
                        base["src"] = " ; ".join(cur_tokens)
                else:
                    base[k] = v
        merged_rows.append(base)
    return store.upsert("market_stats", merged_rows)


# ── 資料同步（100% 免費官方公開源） ──────────────────────────────────────────

def sync_regime_data(
    store: Store | None = None,
    src: MarketSource | None = None,
    *,
    width_days: int = 25,
    today: dt.date | None = None,
    log=print,
) -> dict[str, Any]:
    """同步五維全景所需的全部官方公開來源（過去日期永久快取，重複執行只補最新一日）。"""
    store = store or Store()
    today = today or dt.date.today()
    src = src or MarketSource(today=today)
    errors: list[str] = []

    # 1. 加權指數（TAIEX）＋ 櫃買指數（TPEx）近 13 個月
    log("[1/5] 同步 TWSE 加權指數與 TPEx 櫃買指數（近 13 個月）...")
    months13 = _month_starts(today, 13)
    taiex_n, tpex_n = 0, 0
    cur_ym = today.strftime("%Y-%m")
    for m0 in months13:
        ym = m0.strftime("%Y-%m")
        is_cur = (ym == cur_ym)
        if is_cur or not store.fetched("taiex_m", "sii", ym):
            try:
                rows = src.taiex_month(m0)
                if rows:
                    taiex_n += store.upsert("taiex", rows)
                    if not is_cur:
                        store.mark("taiex_m", "sii", ym, len(rows))
            except Exception as e:
                errors.append(f"taiex {ym}: {e}")
        if is_cur or not store.fetched("tpex_idx_m", "otc", ym):
            try:
                rows = src.tpex_index_month(m0)
                if rows:
                    tpex_n += store.upsert("tpex_index", rows)
                    if not is_cur:
                        store.mark("tpex_idx_m", "otc", ym, len(rows))
            except Exception as e:
                errors.append(f"tpex_index {ym}: {e}")

    taiex_rows = [dict(r) for r in store.db.execute("SELECT * FROM taiex ORDER BY date")]
    recent_tdays = [r["date"] for r in taiex_rows[-max(width_days, 25):]]

    # 2. 國發會景氣對策信號與領先／同時／落後指標（data.gov.tw 6099）
    log("[2/5] 同步國發會官方景氣對策信號與領先／落後指標（data.gov.tw 6099）...")
    ndc_n = 0
    try:
        ndc_rows = src.ndc_macro()
        if ndc_rows:
            ndc_n = store.upsert("macro_ndc", ndc_rows)
    except Exception as e:
        errors.append(f"ndc_macro: {e}")

    # 3. 市場總體統計：TWSE 成交值、期交所外資期貨/PCR/匯率、美債殖利率、CBOE VIX
    log("[3/5] 同步期交所 OpenAPI、美國財政部殖利率曲線、CBOE VIX 與大盤成交量值...")
    stats_patch: dict[str, dict[str, Any]] = {}

    def _put(d_iso: str, kv: dict[str, Any]):
        slot = stats_patch.setdefault(d_iso, {"date": d_iso})
        for k, v in kv.items():
            if v is not None:
                slot[k] = v

    for m0 in _month_starts(today, 3):
        try:
            for r in src.twse_fmtqik_month(m0):
                _put(r["date"], {"taiex_turnover": r["taiex_turnover"], "taiex_vol": r["taiex_vol"], "src": r["src"]})
        except Exception as e:
            errors.append(f"fmtqik {m0}: {e}")

    for label, fn in (
        ("taifex_futures", src.taifex_insti_futures),
        ("taifex_pcr", src.taifex_pcr),
        ("taifex_fx", src.taifex_fx),
    ):
        try:
            for r in fn():
                _put(r["date"], r)
        except Exception as e:
            errors.append(f"{label}: {e}")

    for yr in ({today.year - 1, today.year} if today.month <= 2 else {today.year}):
        try:
            for r in src.us_treasury_yields(yr):
                _put(r["date"], r)
        except Exception as e:
            errors.append(f"us_treasury {yr}: {e}")

    try:
        vix_rows = src.cboe_vix()
        cutoff = (today - dt.timedelta(days=400)).isoformat()
        for r in vix_rows:
            if r["date"] >= cutoff:
                _put(r["date"], r)
    except Exception as e:
        errors.append(f"cboe_vix: {e}")

    # 4. 上市／上櫃大盤信用交易合計、自營商雙軌買賣超（自行 vs 避險，近 20 個交易日）與全市場收盤價寬度底座
    log(f"[4/5] 同步全市場近期寬度收盤（最多 {width_days} 交易日）、大盤信用交易與自營商雙軌金額...")
    target_quote_days = recent_tdays[-width_days:] if recent_tdays else []
    target_margin_days = recent_tdays[-20:] if recent_tdays else []

    pending_q: dict[str, list[str]] = {"sii": [], "otc": []}
    pending_m: dict[str, list[str]] = {"sii": [], "otc": []}
    pending_d: dict[str, list[str]] = {"sii": [], "otc": []}
    for mkt in ("sii", "otc"):
        for d_iso in target_quote_days:
            if d_iso != today.isoformat() and store.fetched("mquotes", mkt, d_iso):
                continue
            pending_q[mkt].append(d_iso)
        for d_iso in target_margin_days:
            if d_iso != today.isoformat() and store.fetched("mstats_m", mkt, d_iso):
                continue
            pending_m[mkt].append(d_iso)
        for d_iso in target_margin_days:
            if d_iso != today.isoformat() and store.fetched("mstats_dealer", mkt, d_iso):
                continue
            pending_d[mkt].append(d_iso)

    def _worker(mkt: str) -> dict[str, Any]:
        q_out, m_out, d_out, errs = [], [], [], []
        for idx, d_iso in enumerate(pending_q[mkt], start=1):
            try:
                rows = src.day("quotes", mkt, dt.date.fromisoformat(d_iso))
                q_out.append((d_iso, rows))
                if idx == 1 or idx % 5 == 0 or idx == len(pending_q[mkt]):
                    log(f"  [{mkt.upper()}] 寬度收盤 {idx}/{len(pending_q[mkt])}（{d_iso}: {len(rows)} 檔）")
            except Exception as e:
                errs.append(f"{mkt} quotes {d_iso}: {e}")
        for d_iso in pending_m[mkt]:
            try:
                ms = src.twse_margin_summary(dt.date.fromisoformat(d_iso)) if mkt == "sii" else src.tpex_margin_summary(dt.date.fromisoformat(d_iso))
                if ms:
                    m_out.append((d_iso, ms))
            except Exception as e:
                errs.append(f"{mkt} margin_summary {d_iso}: {e}")
        for d_iso in pending_d[mkt]:
            try:
                ds = src.twse_bfi82u(dt.date.fromisoformat(d_iso)) if mkt == "sii" else src.tpex_insti_summary(dt.date.fromisoformat(d_iso))
                if ds:
                    d_out.append((d_iso, ds))
            except Exception as e:  # noqa: BLE001
                errs.append(f"{mkt} dealer_summary {d_iso}: {e}")
        return {"mkt": mkt, "quotes": q_out, "margin": m_out, "dealer": d_out, "errors": errs}

    with ThreadPoolExecutor(max_workers=2) as ex:
        w_res = [f.result() for f in [ex.submit(_worker, m) for m in ("sii", "otc")]]

    mq_n = 0
    for res in w_res:
        mkt = res["mkt"]
        errors.extend(res["errors"])
        for d_iso, rows in res["quotes"]:
            clean = [
                {
                    "code": r["code"],
                    "date": d_iso,
                    "market": mkt,
                    "open": r.get("open"),
                    "high": r.get("high"),
                    "low": r.get("low"),
                    "close": r.get("close"),
                    "volume": r.get("volume"),
                    "src": r.get("src"),
                }
                for r in rows
                if _clean_code(r.get("code") or "") and r.get("close") is not None
            ]
            if clean:
                mq_n += store.upsert("market_quotes", clean)
                if d_iso != today.isoformat():
                    store.mark("mquotes", mkt, d_iso, len(clean))
        for d_iso, ms in res["margin"]:
            _put(d_iso, ms)
            if d_iso != today.isoformat():
                store.mark("mstats_m", mkt, d_iso, 1)
        for d_iso, ds in res["dealer"]:
            _put(d_iso, ds)
            if d_iso != today.isoformat():
                store.mark("mstats_dealer", mkt, d_iso, 1)

    # 補今年官方除權息還原係數（供 6～9 月除權息假破線修正）
    if target_quote_days:
        s_ex, e_ex = target_quote_days[0], target_quote_days[-1]
        for mkt in ("sii", "otc"):
            key_ex = f"regime_ex_{s_ex}_{e_ex}"
            if not store.fetched("crash_adj", mkt, key_ex):
                try:
                    ex_rows = src.exright_range(mkt, dt.date.fromisoformat(s_ex), dt.date.fromisoformat(e_ex))
                    clean_ex = [r for r in ex_rows if _clean_code(r.get("code") or "")]
                    if clean_ex:
                        store.upsert("crash_adj", clean_ex)
                    store.mark("crash_adj", mkt, key_ex, len(clean_ex))
                except Exception as e:
                    errors.append(f"{mkt} exright {s_ex}~{e_ex}: {e}")

    stats_n = _merge_market_stats(store, stats_patch)

    # 4.5 同步期交所 TXO 選擇權造市商 GEX 與官方 TWVIX（100% 免費公開端點，失敗不擋主流程）
    try:
        from .options_gex import sync_txo_gex_to_store
        sync_txo_gex_to_store(store, http=src.http, today=today, save_snapshot=False)
    except Exception as e:  # noqa: BLE001
        errors.append(f"options_gex: {e}")

    # 5. 若本機尚無最新月營收則順手補齊
    rev_n = 0
    if not store.latest_date("revenue"):
        try:
            rev_n = store.upsert("revenue", src.revenue())
        except Exception as e:  # noqa: BLE001
            errors.append(f"revenue: {e}")

    log(f"[5/5] 全景同步完成：TAIEX +{taiex_n}、TPEx +{tpex_n}、國發會 {ndc_n} 月、市場統計 {stats_n} 日、寬度行情 {mq_n} 筆。")
    return {
        "taiex_added": taiex_n,
        "tpex_added": tpex_n,
        "ndc_rows": ndc_n,
        "market_stats_rows": stats_n,
        "market_quotes_added": mq_n,
        "revenue_added": rev_n,
        "errors": errors,
    }


# ── 維度 4：台股時間與財報日曆狀態機（100% 確定性純函式） ─────────────────────

def compute_calendar_state(today: dt.date | None = None) -> dict[str, Any]:
    """判定台股當下處於哪個「月營收窗 × 季報開獎窗 × 季節性效應」。"""
    d = today or dt.date.today()
    m, day = d.month, d.day

    # 1. 月內營收窗口（法定每月 10 號前公告上月營收）
    if 1 <= day <= 10:
        monthly_window = {
            "id": "REVENUE_WINDOW",
            "label": "月營收密集開獎窗（1～10 日）",
            "driver": "最新月營收年增／創歷史新高與細產業集體超預期為市場最核心催化劑。",
        }
    else:
        monthly_window = {
            "id": "POST_REVENUE",
            "label": "月營收公告後追蹤期（11 日～月底）",
            "driver": "消化已公告之月營收結果，重心轉向法說會指引、季報與法人籌碼動向。",
        }

    # 2. 財報季窗口（年報 3/31、Q1 5/15、Q2 8/14、Q3 11/14）
    md = (m, day)
    if (3, 15) <= md <= (4, 5):
        earnings_window = {
            "id": "ANNUAL_REPORT_WINDOW",
            "label": "年報與股利政策密集揭露窗（3/15～4/05）",
            "recent_report": f"{d.year - 1} 全年年報與 Q4 財報",
            "driver": "檢驗全年本業純度、自由現金流轉化率、資本支出規劃與現金股利配發率。",
        }
    elif (5, 1) <= md <= (5, 20):
        earnings_window = {
            "id": "Q1_REPORT_WINDOW",
            "label": "Q1 季報開獎與三率檢驗窗（5/01～5/20）",
            "recent_report": f"{d.year}Q1 季報",
            "driver": "檢驗年初毛利率／營益率是否如法說預期、存銷比與合約負債開年動能。",
        }
    elif (8, 1) <= md <= (8, 20):
        earnings_window = {
            "id": "Q2_REPORT_WINDOW",
            "label": "Q2 半年報開獎與上下半年切換窗（8/01～8/20）",
            "recent_report": f"{d.year}Q2 半年報",
            "driver": "檢驗旺季前備貨存銷比與夏季電費／原物料成本對毛利率之真實衝擊。",
        }
    elif (11, 1) <= md <= (11, 25):
        earnings_window = {
            "id": "Q3_REPORT_WINDOW",
            "label": "Q3 季報全數揭露與三率重估窗（11/01～11/25）",
            "recent_report": f"{d.year}Q3 季報",
            "driver": "全年最關鍵之旺季獲利成績單剛出爐，適合全面重算存銷比位階、合約負債與明年估值切換。",
        }
    elif md >= (11, 26) or md <= (3, 14):
        earnings_window = {
            "id": "EARNINGS_VACUUM",
            "label": "財報空窗作夢期（11/26～隔年 3/14）",
            "recent_report": f"{d.year if m >= 11 else d.year - 1}Q3 季報（最新季報已隔段時間）",
            "driver": "長達 3.5～4.5 個月無新季報揭露，市場定價高度由月營收動能、明年成長敘事、資本支出指引與投信／主力籌碼主導。",
        }
    else:
        earnings_window = {
            "id": "INTER_EARNINGS",
            "label": "季報間基本面追蹤期",
            "recent_report": "最近一季財報與最新月營收",
            "driver": "核對累計月營收達成率是否符合法人季度預期，提防連續兩月落後進度引發下修。",
        }

    # 3. 台股季節性與除權息效應
    ex_div_warning = False
    if m in (10, 11, 12, 1, 2, 3):
        seasonality = {
            "id": "WINTER_SPRING_PEAK",
            "label": "冬春電子旺季／年底作帳與開春作夢期（10～3 月）",
            "note": "歷史上台股成長敘事與隔年展望定價最強之季節；須留意 11 月底至年底法人結帳與次年新規格展望切換。",
        }
    elif m in (4, 5):
        seasonality = {
            "id": "TAX_AND_SLOW_SEASON",
            "label": "報稅季與電子五窮六絕傳統淡季（4～5 月）",
            "note": "內資繳稅賣壓與電子出貨淡季常造成股價震盪；逆勢出現月營收創高或備料存銷比下降者具高度辨識度。",
        }
    else:
        ex_div_warning = True
        seasonality = {
            "id": "DIVIDEND_SEASON",
            "label": "台股除權息蒸發與旺季備貨期（6～9 月）",
            "note": "7～8 月密集除息將使未還原股價與加權指數自然蒸發點數，單看未還原均線易誤判為破年線／破季線，市場寬度必須套用除權息還原修正！",
        }

    return {
        "date": d.isoformat(),
        "month": m,
        "day": day,
        "monthly_window": monthly_window,
        "earnings_window": earnings_window,
        "seasonality": seasonality,
        "ex_dividend_distortion_warning": ex_div_warning,
    }


# ── 維度 2 內核：Statistical Jump Model（純 Python 確定性動態規劃，防假切換） ──

JUMP_STATES = [
    {"id": "BULL_EXPANSION", "label": "多頭擴張", "center": (0.25, 0.14, -0.02)},
    {"id": "SIDEWAYS_CHOP", "label": "高檔震盪盤整", "center": (0.02, 0.17, -0.06)},
    {"id": "SHARP_PULLBACK", "label": "急殺修正去槓桿", "center": (-0.35, 0.30, -0.15)},
    {"id": "BEAR_CONTRACTION", "label": "空頭深幅修正", "center": (-0.45, 0.28, -0.26)},
]


def fit_jump_model_regime(
    taiex_rows: list[dict[str, Any]],
    *,
    jump_penalty: float = 1.8,
) -> dict[str, Any]:
    """借鏡 Princeton Statistical Jump Model（Yizhan Shu et al.）：

    在每日（20 日年化趨勢報酬、20 日年化已實現波動率、距近一年高點回撤）三維特徵上，
    以動態規劃極小化「狀態距離成本 ＋ lambda × 狀態切換次數」，有效濾除單日強彈造成的假切換（Whipsaw）。
    """
    rows = [r for r in taiex_rows if r.get("close") and r["close"] > 0]
    rows.sort(key=lambda x: x["date"])
    if len(rows) < 25:
        return {
            "available": False,
            "state_id": "UNKNOWN",
            "state_label": "大盤日數不足（< 25 日）",
            "streak_days": 0,
            "recent_switches": [],
        }

    closes = [float(r["close"]) for r in rows]
    dates = [r["date"] for r in rows]
    daily_rets = [0.0] + [(closes[i] / closes[i - 1] - 1.0) for i in range(1, len(closes))]

    # 建立每日三維特徵 (ret20_ann, vol20_ann, drawdown)
    feats: list[tuple[str, tuple[float, float, float]]] = []
    for i in range(20, len(rows)):
        r20 = closes[i] / closes[i - 20] - 1.0
        ret20_ann = max(-1.2, min(1.2, r20 * (252.0 / 20.0)))
        win_rets = daily_rets[i - 19:i + 1]
        vol20_ann = statistics.stdev(win_rets) * math.sqrt(252.0) if len(win_rets) >= 2 else 0.15
        pk = max(closes[max(0, i - 251):i + 1])
        dd = closes[i] / pk - 1.0
        feats.append((dates[i], (ret20_ann, vol20_ann, dd)))

    # 歸一化尺度（讓三個特徵量級平衡：趨勢 0.35、波動 0.10、回撤 0.08）
    scales = (0.35, 0.10, 0.08)
    n_t = len(feats)
    n_s = len(JUMP_STATES)

    def _loss(f: tuple[float, float, float], s_idx: int) -> float:
        c = JUMP_STATES[s_idx]["center"]
        return sum(((f[k] - c[k]) / scales[k]) ** 2 for k in range(3))

    # 動態規劃（Viterbi with Jump Penalty）
    dp = [[0.0] * n_s for _ in range(n_t)]
    prev_idx = [[0] * n_s for _ in range(n_t)]
    for s in range(n_s):
        dp[0][s] = _loss(feats[0][1], s)

    for t in range(1, n_t):
        f_t = feats[t][1]
        for s in range(n_s):
            base_cost = _loss(f_t, s)
            best_val = float("inf")
            best_p = 0
            for p in range(n_s):
                pen = 0.0 if p == s else jump_penalty
                cand = dp[t - 1][p] + pen + base_cost
                if cand < best_val:
                    best_val = cand
                    best_p = p
            dp[t][s] = best_val
            prev_idx[t][s] = best_p

    # 回溯最佳穩定體制路徑
    path = [0] * n_t
    last_s = min(range(n_s), key=lambda s: dp[n_t - 1][s])
    path[n_t - 1] = last_s
    for t in range(n_t - 2, -1, -1):
        path[t] = prev_idx[t + 1][path[t + 1]]

    cur_s = path[-1]
    streak = 1
    for t in range(n_t - 2, -1, -1):
        if path[t] == cur_s:
            streak += 1
        else:
            break

    switches = []
    for t in range(max(1, n_t - 60), n_t):
        if path[t] != path[t - 1]:
            switches.append({
                "date": feats[t][0],
                "from": JUMP_STATES[path[t - 1]]["label"],
                "to": JUMP_STATES[path[t]]["label"],
            })

    last_f = feats[-1][1]
    return {
        "available": True,
        "asof": feats[-1][0],
        "state_id": JUMP_STATES[cur_s]["id"],
        "state_label": JUMP_STATES[cur_s]["label"],
        "streak_days": streak,
        "jump_penalty": jump_penalty,
        "features": {
            "ret20_ann_pct": round(last_f[0] * 100.0, 1),
            "vol20_ann_pct": round(last_f[1] * 100.0, 1),
            "drawdown_pct": round(last_f[2] * 100.0, 2),
        },
        "recent_switches": switches[-5:],
        "note": "採用跳躍懲罰模型（Jump Penalty = %.1f）濾除單日劇烈震盪造成之假體制切換。" % jump_penalty,
    }


# ── 維度 1：總經與實體景氣 ──────────────────────────────────────────────────

def compute_macro_dimension(store: Store) -> dict[str, Any]:
    ndc_rows = [dict(r) for r in store.db.execute("SELECT * FROM macro_ndc ORDER BY ym")]
    stat_rows = [dict(r) for r in store.db.execute("SELECT * FROM market_stats ORDER BY date")]

    ndc_info: dict[str, Any] = {"available": False}
    if ndc_rows:
        last = ndc_rows[-1]
        prev = ndc_rows[-2] if len(ndc_rows) >= 2 else None
        m3 = ndc_rows[-4] if len(ndc_rows) >= 4 else None
        yago = ndc_rows[-13] if len(ndc_rows) >= 13 else None

        # 計算連續相同燈號月數
        cur_light = last.get("light") or ""
        streak = 0
        for r in reversed(ndc_rows):
            if r.get("light") == cur_light:
                streak += 1
            else:
                break

        lead = last.get("lead_idx")
        lag = last.get("lag_idx")
        lead_lag_ratio = round(lead / lag, 4) if (lead and lag and lag > 0) else None
        prev_ratio = (
            round(m3["lead_idx"] / m3["lag_idx"], 4)
            if (m3 and m3.get("lead_idx") and m3.get("lag_idx") and m3["lag_idx"] > 0)
            else None
        )
        ratio_3m_chg = round(lead_lag_ratio - prev_ratio, 4) if (lead_lag_ratio and prev_ratio) else None
        lead_3m_pct = (
            round((lead / m3["lead_idx"] - 1.0) * 100.0, 2)
            if (lead and m3 and m3.get("lead_idx"))
            else None
        )
        semi_imp_yoy = (
            round((last["semi_equip_import"] / yago["semi_equip_import"] - 1.0) * 100.0, 1)
            if (last.get("semi_equip_import") and yago and yago.get("semi_equip_import"))
            else None
        )
        exports_yoy = (
            round((last["exports_bn"] / yago["exports_bn"] - 1.0) * 100.0, 1)
            if (last.get("exports_bn") and yago and yago.get("exports_bn"))
            else None
        )

        # 景氣階段分類
        sc = last.get("score")
        if sc is not None:
            if sc >= 38:
                cycle_phase = "景氣過熱／紅燈高原期"
            elif sc >= 32:
                cycle_phase = "景氣轉熱／黃紅燈擴張期"
            elif sc >= 23:
                cycle_phase = "景氣穩健／綠燈平衡期"
            elif sc >= 17:
                cycle_phase = "景氣趨緩／黃藍燈警訊期"
            else:
                cycle_phase = "景氣低迷／藍燈谷底區"
        else:
            cycle_phase = "未知"

        ndc_info = {
            "available": True,
            "ym": last["ym"],
            "score": sc,
            "score_mom": (sc - prev["score"]) if (sc is not None and prev and prev.get("score") is not None) else None,
            "light": cur_light,
            "light_streak_months": streak,
            "cycle_phase": cycle_phase,
            "lead_idx": round(lead, 2) if lead is not None else None,
            "lead_notrend": round(last["lead_notrend"], 2) if last.get("lead_notrend") is not None else None,
            "lead_3m_pct": lead_3m_pct,
            "lag_idx": round(lag, 2) if lag is not None else None,
            "lead_lag_ratio": lead_lag_ratio,
            "lead_lag_3m_chg": ratio_3m_chg,
            "export_order_idx": last.get("export_order_idx"),
            "semi_equip_import_mn": last.get("semi_equip_import"),
            "semi_equip_import_yoy_pct": semi_imp_yoy,
            "exports_bn": last.get("exports_bn"),
            "exports_yoy_pct": exports_yoy,
            "src": last.get("src"),
        }

    # 美債殖利率與台幣匯率
    y10_series = [(r["date"], r["us10y"], r["us2y"]) for r in stat_rows if r.get("us10y") is not None]
    fx_series = [(r["date"], r["usdtwd"]) for r in stat_rows if r.get("usdtwd") is not None]

    rates_info: dict[str, Any] = {"available": False}
    if y10_series:
        d_last, y10, y2 = y10_series[-1]
        d_20, y10_20, _ = y10_series[max(0, len(y10_series) - 21)]
        spread = round(y10 - y2, 2) if y2 is not None else None
        chg_20d_bps = round((y10 - y10_20) * 100.0, 1) if y10_20 is not None else None
        rates_info = {
            "available": True,
            "date": d_last,
            "us10y_pct": round(y10, 2),
            "us2y_pct": round(y2, 2) if y2 is not None else None,
            "spread_10y_2y_pct": spread,
            "curve_inverted": (spread is not None and spread < 0),
            "us10y_20d_chg_bps": chg_20d_bps,
            "valuation_pressure": (
                "高利率估值壓抑（美債 10Y >= 4.5%）"
                if y10 >= 4.5 else ("中性利率區間" if y10 >= 3.5 else "低利率估值順風")
            ),
        }

    fx_info: dict[str, Any] = {"available": False}
    if fx_series:
        d_fx, fx_now = fx_series[-1]
        _, fx_20 = fx_series[max(0, len(fx_series) - 21)]
        chg_20d_pct = round((fx_now / fx_20 - 1.0) * 100.0, 2) if fx_20 else None
        fx_info = {
            "available": True,
            "date": d_fx,
            "usdtwd": round(fx_now, 3),
            "chg_20d_pct": chg_20d_pct,
            "export_effect": (
                "台幣偏貶（對電子外銷毛利與匯兌偏向順風，但須留意資金外流壓力）"
                if (chg_20d_pct is not None and chg_20d_pct >= 1.0)
                else ("台幣走升（外資回流訊號，但對外銷毛利率短線略偏逆風）"
                      if (chg_20d_pct is not None and chg_20d_pct <= -1.0)
                      else "匯率區間平穩")
            ),
        }

    return {"ndc": ndc_info, "rates": rates_info, "fx": fx_info}


# ── 維度 2：大盤體制、市場寬度（除權息還原修正）與拉積盤背離 ──────────────────

def compute_breadth_dimension(
    store: Store,
    taiex_rows: list[dict[str, Any]],
    tpex_rows: list[dict[str, Any]],
    *,
    ex_div_warning: bool = False,
) -> dict[str, Any]:
    taiex_status = compute_market_status(taiex_rows)
    tpex_status = compute_market_status(tpex_rows) if tpex_rows else {"available": False}
    jump = fit_jump_model_regime(taiex_rows)

    # TPEx vs TAIEX 20 日相對強弱（偵測拉積盤／中小型背離）
    otc_vs_sii_1m = None
    if taiex_status.get("available") and tpex_status.get("available"):
        t1 = taiex_status.get("ret_1m_pct")
        o1 = tpex_status.get("ret_1m_pct")
        if t1 is not None and o1 is not None:
            otc_vs_sii_1m = round(o1 - t1, 2)

    # 從 market_quotes 計算真實全市場內部寬度（含除權息還原係數修正）
    q_dates = [r[0] for r in store.db.execute("SELECT DISTINCT date FROM market_quotes ORDER BY date")]
    breadth: dict[str, Any] = {"available": False, "days_available": len(q_dates)}

    if len(q_dates) >= 2:
        win_dates = q_dates[-60:]
        last_d = win_dates[-1]
        prev_d = win_dates[-2]
        start_d = win_dates[0]

        # 載入視窗內官方除權息係數，將歷史收盤換算為「還原至最新日口徑」避免假破線
        adj_map: dict[str, list[tuple[str, float]]] = {}
        for r in store.db.execute(
            "SELECT code, date, factor FROM crash_adj WHERE date>? AND date<=? ORDER BY date",
            (start_d, last_d),
        ):
            if plausible_adj_factor(r["factor"]):
                adj_map.setdefault(r["code"], []).append((r["date"], float(r["factor"])))

        series_by_code: dict[str, list[tuple[str, float]]] = {}
        for r in store.db.execute(
            "SELECT code, date, close FROM market_quotes WHERE date>=? AND close IS NOT NULL ORDER BY date",
            (start_d,),
        ):
            c_str = str(r["code"] or "")
            if not (len(c_str) == 4 and c_str.isdigit() and not c_str.startswith("0")):
                continue
            series_by_code.setdefault(c_str, []).append((r["date"], float(r["close"])))

        adv, dec, flat = 0, 0, 0
        above_20, cnt_20 = 0, 0
        above_60, cnt_60 = 0, 0
        new_hi, new_lo = 0, 0
        ret20_all: list[float] = []
        tsmc_ret20 = None

        for code, pts in series_by_code.items():
            if len(pts) < 2 or pts[-1][0] != last_d:
                continue
            adjs = adj_map.get(code)
            # 往前還原價格：若某除權息日 ed > d，則將 d 日收盤除以 factor（使其與最新日可比）
            if adjs:
                adj_pts = []
                for d_i, cl in pts:
                    m_f = 1.0
                    for ed, fac in adjs:
                        if d_i < ed <= last_d:
                            m_f *= fac
                    adj_pts.append((d_i, cl / m_f))
            else:
                adj_pts = pts

            cur_p = adj_pts[-1][1]
            prev_p = adj_pts[-2][1] if adj_pts[-2][0] == prev_d else None
            if prev_p and prev_p > 0:
                if cur_p > prev_p:
                    adv += 1
                elif cur_p < prev_p:
                    dec += 1
                else:
                    flat += 1

            closes_adj = [p for _, p in adj_pts]
            if len(closes_adj) >= 20:
                ma20 = sum(closes_adj[-20:]) / 20.0
                cnt_20 += 1
                if cur_p >= ma20:
                    above_20 += 1
                r20 = (cur_p / closes_adj[-20] - 1.0) * 100.0 if closes_adj[-20] > 0 else None
                if r20 is not None and -80.0 <= r20 <= 300.0:
                    ret20_all.append(r20)
                    if code == "2330":
                        tsmc_ret20 = round(r20, 2)
                if cur_p >= max(closes_adj[-20:]) * 0.999:
                    new_hi += 1
                elif cur_p <= min(closes_adj[-20:]) * 1.001:
                    new_lo += 1
            if len(closes_adj) >= 60:
                ma60 = sum(closes_adj[-60:]) / 60.0
                cnt_60 += 1
                if cur_p >= ma60:
                    above_60 += 1

        tot_ad = adv + dec + flat
        adv_pct = round(adv / tot_ad * 100.0, 1) if tot_ad else None
        pct_ma20 = round(above_20 / cnt_20 * 100.0, 1) if cnt_20 >= 100 else None
        pct_ma60 = round(above_60 / cnt_60 * 100.0, 1) if cnt_60 >= 100 else None
        median_ret20 = round(statistics.median(ret20_all), 2) if len(ret20_all) >= 50 else None
        nh_nl_ratio = round(new_hi / max(new_hi + new_lo, 1) * 100.0, 1) if (new_hi + new_lo) > 0 else None

        # 合成台股市場寬度健康分 0～100（權重：站上 20MA 50% + 新高新低比 25% + 當日上漲家數比 25%）
        parts = []
        if pct_ma20 is not None:
            parts.append((pct_ma20, 0.50))
        if nh_nl_ratio is not None:
            parts.append((nh_nl_ratio, 0.25))
        if adv_pct is not None:
            parts.append((adv_pct, 0.25))
        if pct_ma60 is not None:
            parts.append((pct_ma60, 0.20))
        health_score = round(sum(v * w for v, w in parts) / sum(w for _, w in parts), 1) if parts else None

        if health_score is None:
            b_zone = "寬度日數累積中"
        elif health_score >= 65:
            b_zone = "強勢擴張（百花齊放）"
        elif health_score >= 45:
            b_zone = "溫和輪動（中性健康）"
        elif health_score >= 30:
            b_zone = "寬度轉弱（結構背離警戒）"
        else:
            b_zone = "全面超賣恐慌（極端低寬度）"

        # 拉積盤／權值背離偵測（Pink Zone）
        taiex_1m = taiex_status.get("ret_1m_pct")
        pink_zone = False
        pink_reason = ""
        if taiex_status.get("drawdown_pct") is not None and taiex_status["drawdown_pct"] > -5.0:
            if (pct_ma20 is not None and pct_ma20 < 42.0) or (otc_vs_sii_1m is not None and otc_vs_sii_1m <= -6.0):
                pink_zone = True
                pink_reason = (
                    f"加權指數距高點僅 {taiex_status['drawdown_pct']}%，但站上 20MA 比例僅 {pct_ma20}%、"
                    f"櫃買相對加權近月落後 {otc_vs_sii_1m}%，呈現典型「拉積盤／權值掩護背離」。"
                )

        breadth = {
            "available": True,
            "asof": last_d,
            "days_available": len(q_dates),
            "total_stocks": tot_ad,
            "advancing": adv,
            "declining": dec,
            "flat": flat,
            "adv_pct": adv_pct,
            "above_ma20_pct": pct_ma20,
            "above_ma60_pct": pct_ma60,
            "new_high_20d": new_hi,
            "new_low_20d": new_lo,
            "equal_weight_ret20_median_pct": median_ret20,
            "tsmc_ret20_pct": tsmc_ret20,
            "ex_tsmc_gap_pct": (
                round(median_ret20 - taiex_1m, 2)
                if (median_ret20 is not None and taiex_1m is not None)
                else None
            ),
            "health_score": health_score,
            "zone": b_zone,
            "pink_zone_divergence": pink_zone,
            "pink_zone_reason": pink_reason,
            "ex_dividend_adjusted": bool(adj_map),
            "ex_dividend_note": (
                "已套用官方除權息還原係數修正均線位階，避免除權息旺季假破線失真。"
                if ex_div_warning or adj_map
                else "非除權息密集月，視窗內無須大量還原修正。"
            ),
        }

    return {
        "taiex": taiex_status,
        "tpex": tpex_status,
        "otc_vs_sii_1m_pct": otc_vs_sii_1m,
        "jump_model": jump,
        "breadth": breadth,
    }


# ── 維度 3：籌碼槓桿與恐慌情緒 ──────────────────────────────────────────────

def compute_leverage_sentiment(store: Store) -> dict[str, Any]:
    rows = [dict(r) for r in store.db.execute("SELECT * FROM market_stats ORDER BY date")]

    # 1. 上市＋上櫃合計融資餘額金額（億元）與 5D / 20D 變化（嚴格同口徑比對，避免缺上櫃時出現假斷崖）
    m_series = []
    for r in rows:
        sii = r.get("sii_margin_amt")
        otc = r.get("otc_margin_amt")
        if sii is not None:
            sii_bn = round(sii / 1e5, 2)
            otc_bn = round(otc / 1e5, 2) if otc is not None else None
            tot_bn = round(sii_bn + otc_bn, 2) if otc_bn is not None else None
            m_series.append((r["date"], tot_bn, sii_bn, otc_bn))

    margin_info: dict[str, Any] = {"available": False}
    if m_series:
        d_last, tot_now, sii_now, otc_now = m_series[-1]
        _, tot_5, sii_5, _ = m_series[max(0, len(m_series) - 6)]
        _, tot_20, sii_20, _ = m_series[max(0, len(m_series) - 21)]
        if tot_now is not None and tot_5:
            chg_5d = round((tot_now / tot_5 - 1.0) * 100.0, 2)
            basis_5d = "上市＋上櫃合計"
        else:
            chg_5d = round((sii_now / sii_5 - 1.0) * 100.0, 2) if sii_5 else None
            basis_5d = "上市口徑（當日上櫃未揭露）"
        if tot_now is not None and tot_20:
            chg_20d = round((tot_now / tot_20 - 1.0) * 100.0, 2)
        else:
            chg_20d = round((sii_now / sii_20 - 1.0) * 100.0, 2) if sii_20 else None
        # 若最新一日缺上櫃，顯示合計時沿用最近一日可得合計或明確僅列上市
        display_tot = tot_now if tot_now is not None else sii_now
        margin_info = {
            "available": True,
            "date": d_last,
            "total_margin_bn": display_tot,
            "sii_margin_bn": sii_now,
            "otc_margin_bn": otc_now,
            "chg_5d_pct": chg_5d,
            "chg_20d_pct": chg_20d,
            "chg_basis": basis_5d,
        }

    # 2. 近似全市場整戶融資維持率推估（本機公開融資張數 × 收盤價 vs 近 20 日均價成本 × 0.60 融資成數）
    # 明確標註為本機公開數據推估近似值（因交易所未公開每筆個別融資進場成本）
    est_maint = None
    maint_note = "缺少多日全市場收盤與融資餘額交集，暫無法推估"
    latest_mq_d = store.latest_date("market_quotes")
    latest_mg_d = store.latest_date("margin")
    if latest_mq_d and latest_mg_d:
        mg_map = {
            r["code"]: float(r["margin"])
            for r in store.db.execute("SELECT code, margin FROM margin WHERE date=? AND margin>0", (latest_mg_d,))
        }
        if len(mg_map) >= 100:
            cur_px = {
                r["code"]: float(r["close"])
                for r in store.db.execute("SELECT code, close FROM market_quotes WHERE date=? AND close>0", (latest_mq_d,))
            }
            # 取每檔近 20 日均價近似近期融資平均買進成本
            avg_px = {
                r["code"]: float(r["avg_c"])
                for r in store.db.execute(
                    "SELECT code, AVG(close) AS avg_c FROM ("
                    "  SELECT code, close FROM market_quotes WHERE date IN ("
                    "    SELECT DISTINCT date FROM market_quotes ORDER BY date DESC LIMIT 20"
                    "  ) AND close>0"
                    ") GROUP BY code"
                )
            }
            mv_sum, loan_sum, used = 0.0, 0.0, 0
            for code, lots in mg_map.items():
                cp, ap = cur_px.get(code), avg_px.get(code)
                if cp and ap and ap > 0:
                    mv_sum += lots * cp
                    loan_sum += lots * ap * 0.60  # 上市櫃標準融資成數 6 成（60%），基準維持率 166.7%
                    used += 1
            if loan_sum > 0 and used >= 100:
                est_maint = round(mv_sum / loan_sum * 100.0, 1)
                maint_note = (
                    f"本機公開資料近似推估（涵蓋 {used} 檔，以近 20 日均價 × 60% 融資成數對照最新收盤；"
                    f"166.7% 為基準水位、140% 警戒、130% 追繳斷頭線）。"
                )
    margin_info["est_maintenance_ratio_pct"] = est_maint
    margin_info["maintenance_note"] = maint_note
    if est_maint is not None:
        margin_info["margin_call_zone"] = (
            "極端追繳斷頭清洗區（<= 138%）" if est_maint <= 138.0
            else ("槓桿受壓警戒區（138%～152%）" if est_maint <= 152.0
                  else ("正常健康區（152%～172%）" if est_maint <= 172.0 else "高檔樂觀槓桿區（> 172%）"))
        )

    # 3. 期交所外資台指期未平倉淨口數 & 選擇權 Put/Call Ratio & CBOE VIX
    fut_rows = [(r["date"], r["taifex_foreign_net_oi"]) for r in rows if r.get("taifex_foreign_net_oi") is not None]
    pcr_rows = [(r["date"], r["taifex_pcr_vol"], r["taifex_pcr_oi"]) for r in rows if r.get("taifex_pcr_oi") is not None]
    vix_rows = [(r["date"], r["vix"]) for r in rows if r.get("vix") is not None]

    vix_now = vix_rows[-1][1] if vix_rows else None
    vix_date = vix_rows[-1][0] if vix_rows else None
    vix_peak_5d = round(max(v for _, v in vix_rows[-5:]), 2) if vix_rows else None
    if vix_now is None:
        vix_level = "無資料"
    elif vix_now >= 30.0 or (vix_peak_5d and vix_peak_5d >= 35.0):
        vix_level = "極端恐慌區（VIX >= 30 或近 5 日曾破 35）"
    elif vix_now >= 22.0:
        vix_level = "避險警戒區（VIX 22～30）"
    elif vix_now >= 15.0:
        vix_level = "常態波動區（VIX 15～22）"
    else:
        vix_level = "低波動樂觀區（VIX < 15）"

    from .options_gex import load_latest_gex_from_store

    options_gex = load_latest_gex_from_store(store)
    dealer_smart = compute_dealer_smart_money(rows)

    return {
        "margin": margin_info,
        "taifex_foreign_net_oi": {
            "available": bool(fut_rows),
            "date": fut_rows[-1][0] if fut_rows else None,
            "contracts": int(round(fut_rows[-1][1])) if fut_rows else None,
        },
        "taifex_pcr": {
            "available": bool(pcr_rows),
            "date": pcr_rows[-1][0] if pcr_rows else None,
            "volume_ratio_pct": pcr_rows[-1][1] if pcr_rows else None,
            "oi_ratio_pct": pcr_rows[-1][2] if pcr_rows else None,
        },
        "options_gex": options_gex,
        "dealer_smart_money": dealer_smart,
        "vix": {
            "available": vix_now is not None,
            "date": vix_date,
            "close": vix_now,
            "peak_5d": vix_peak_5d,
            "twvix": options_gex.get("twvix") if options_gex.get("available") else None,
            "level": vix_level,
            "source_note": "CBOE 官方 VIX 收盤；期交所官方 TWVIX 透過官網免費日誌檔同步於 options_gex",
        },
    }


def _rolling_sum_zscore(vals: list[float], sum_win: int, lookback: int = 60, min_obs: int = 15) -> float | None:
    """對日序列先做 sum_win 日滾動加總，再計算最新值相對過去最多 lookback 日之 Z-Score。"""
    if len(vals) < max(sum_win, min_obs):
        return None
    roll = [sum(vals[i - sum_win + 1:i + 1]) for i in range(sum_win - 1, len(vals))]
    sample = roll[-lookback:]
    if len(sample) < min_obs:
        return None
    mu = statistics.mean(sample)
    sd = statistics.pstdev(sample)
    if sd <= 1e-9:
        return 0.0
    return round((sample[-1] - mu) / sd, 2)


def compute_dealer_smart_money(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """計算台股自營商雙軌聰明錢（自行買賣 vs 權證／ETF 避險）累計金額與滾動 Z-Score。

    解決被動式 ETF 買盤鈍化投信訊號後的內資籌碼盲區：
    - 自行買賣（Proprietary）：券商自有資金每日盯市 VaR 風控與內資真實風險偏好。
    - 避險（Hedging）：權證 Delta 對沖與 ETF 次級市場申贖造市流量。
    """
    ordered_rows = sorted(
        (
            r for r in rows
            if any(
                r.get(k) is not None
                for k in ("sii_dealer_prop_bn", "sii_dealer_hedge_bn", "otc_dealer_prop_bn", "otc_dealer_hedge_bn")
            )
        ),
        key=lambda x: str(x.get("date") or ""),
    )
    if not ordered_rows:
        return {
            "available": False,
            "note": "尚未累積自營商雙軌（自行／避險）金額資料（執行 regime --update 同步 TWSE BFI82U 與 TPEx 三大法人明細）",
        }

    # 嚴格依同一基準交易日（asof）對齊，不濾掉缺值後借用前一日作為當日或滾動視窗
    prop_aligned: list[float | None] = []
    hedge_aligned: list[float | None] = []
    prop_otc_aligned: list[bool] = []
    hedge_otc_aligned: list[bool] = []
    for r in ordered_rows:
        sp = r.get("sii_dealer_prop_bn")
        sh = r.get("sii_dealer_hedge_bn")
        op = r.get("otc_dealer_prop_bn")
        oh = r.get("otc_dealer_hedge_bn")
        if sp is not None:
            prop_aligned.append(float(sp) + (float(op) if op is not None else 0.0))
            prop_otc_aligned.append(op is not None)
        else:
            prop_aligned.append(None)
            prop_otc_aligned.append(False)
        if sh is not None:
            hedge_aligned.append(float(sh) + (float(oh) if oh is not None else 0.0))
            hedge_otc_aligned.append(oh is not None)
        else:
            hedge_aligned.append(None)
            hedge_otc_aligned.append(False)

    asof = str(ordered_rows[-1]["date"])
    p_nonnull = [v for v in prop_aligned if v is not None]
    h_nonnull = [v for v in hedge_aligned if v is not None]

    def _window_sum_strict(seq: list[float | None], win: int) -> float | None:
        if len(seq) < win:
            return None
        tail = seq[-win:]
        if any(v is None for v in tail):
            return None
        return round(sum(float(v) for v in tail if v is not None), 2)

    latest_prop_ok = prop_aligned[-1] is not None
    latest_hedge_ok = hedge_aligned[-1] is not None
    latest_has_otc = (
        (latest_prop_ok and prop_otc_aligned[-1])
        and (latest_hedge_ok and hedge_otc_aligned[-1])
    )
    all_have_otc = (
        all(p is not None and otc for p, otc in zip(prop_aligned, prop_otc_aligned, strict=True))
        and all(h is not None and otc for h, otc in zip(hedge_aligned, hedge_otc_aligned, strict=True))
    )
    any_has_otc = any(prop_otc_aligned) or any(hedge_otc_aligned)
    if all_have_otc:
        basis = "上市＋上櫃合計"
    elif any_has_otc and latest_has_otc:
        basis = "上市＋上櫃（歷史部分缺上櫃）"
    elif any_has_otc and not latest_has_otc:
        basis = "部分缺值口徑（當日缺避險或上櫃；歷史部分含上櫃）"
    else:
        basis = "上市口徑（TWSE BFI82U）"

    prop_1d = round(float(prop_aligned[-1]), 2) if prop_aligned[-1] is not None else None
    prop_5d = _window_sum_strict(prop_aligned, 5)
    prop_20d = _window_sum_strict(prop_aligned, 20)
    hedge_1d = round(float(hedge_aligned[-1]), 2) if hedge_aligned[-1] is not None else None
    hedge_5d = _window_sum_strict(hedge_aligned, 5)
    hedge_20d = _window_sum_strict(hedge_aligned, 20)

    prop_z5 = _rolling_sum_zscore(p_nonnull, 5, lookback=60, min_obs=15) if prop_5d is not None else None
    hedge_z5 = _rolling_sum_zscore(h_nonnull, 5, lookback=60, min_obs=15) if hedge_5d is not None else None
    prop_z20 = _rolling_sum_zscore(p_nonnull, 20, lookback=60, min_obs=25) if prop_20d is not None else None
    hedge_z20 = _rolling_sum_zscore(h_nonnull, 20, lookback=60, min_obs=25) if hedge_20d is not None else None
    p_vals = p_nonnull
    h_vals = h_nonnull

    # 綜合雙軌 Z-Score（自行 55% ＋ 避險 45%，對應 30:25 權重比）
    z_parts = []
    if prop_z5 is not None:
        z_parts.append((prop_z5, 0.55))
    if hedge_z5 is not None:
        z_parts.append((hedge_z5, 0.45))
    comp_z = round(sum(v * w for v, w in z_parts) / sum(w for _, w in z_parts), 2) if z_parts else None

    if comp_z is not None:
        if comp_z >= 1.2:
            state = "內資自營商雙軌明顯偏多（風險偏好與造市對沖共振）"
        elif comp_z >= -0.5:
            state = "內資自營商動能中性溫和"
        elif comp_z > -1.5:
            state = "內資自營商溫和收縮（風險偏好轉保守）"
        else:
            state = "內資自營商顯著緊縮警戒（Z <= -1.5，流動性收斂壓力）"
    else:
        state = f"日數累積中（已有 {max(len(p_vals), len(h_vals))} 日，滿 15 日計算滾動 Z-Score）"

    divergence_note = None
    if prop_5d is not None and hedge_5d is not None:
        if prop_5d >= 10.0 and hedge_5d <= -30.0:
            divergence_note = "結構分歧：自營商自行買賣近 5 日偏多，但避險盤明顯調節（可能受權證獲利了結或 ETF 申贖對沖影響）。"
        elif prop_5d <= -10.0 and hedge_5d >= 30.0:
            divergence_note = "結構分歧：自營商自行買賣近 5 日轉保守，但避險盤受權證／ETF 被動需求推升。"

    return {
        "available": True,
        "date": asof,
        "days_available": max(len(p_vals), len(h_vals)),
        "basis": basis,
        "z_available": comp_z is not None,
        "prop_1d_bn": prop_1d,
        "prop_5d_bn": prop_5d,
        "prop_20d_bn": prop_20d,
        "prop_z5": prop_z5,
        "prop_z20": prop_z20,
        "hedge_1d_bn": hedge_1d,
        "hedge_5d_bn": hedge_5d,
        "hedge_20d_bn": hedge_20d,
        "hedge_z5": hedge_z5,
        "hedge_z20": hedge_z20,
        "composite_z": comp_z,
        "state": state,
        "divergence_note": divergence_note,
        "source": "TWSE BFI82U + TPEx 三大法人買賣金額彙總表",
    }


# ── 維度 5：產業輪動與 RRG 相對強弱熱圖 ──────────────────────────────────────

def compute_sector_rotation(store: Store, taiex_rows: list[dict[str, Any]]) -> dict[str, Any]:
    rev_date = store.latest_date("revenue")
    if not rev_date:
        return {"available": False, "sectors": []}

    rev_rows = [
        dict(r) for r in store.db.execute(
            "SELECT code, yoy, cum_yoy, industry FROM revenue WHERE date=?",
            (rev_date,),
        )
        if _clean_code(r["code"]) and r["industry"]
    ]
    by_ind_codes: dict[str, list[dict[str, Any]]] = {}
    for r in rev_rows:
        by_ind_codes.setdefault(r["industry"], []).append(r)

    # 計算近 20 日外資各產業買賣超
    insti_dates = [r[0] for r in store.db.execute("SELECT DISTINCT date FROM insti ORDER BY date DESC LIMIT 20")]
    f20_map: dict[str, float] = {}
    if insti_dates:
        for r in store.db.execute(
            "SELECT code, SUM(foreign_net) AS fn FROM insti WHERE date>=? GROUP BY code",
            (insti_dates[-1],),
        ):
            f20_map[r["code"]] = float(r["fn"] or 0.0)

    # 計算 RRG 相對強弱（以 market_quotes 近 20 日與近 5 日中位報酬對照 TAIEX）
    q_dates = [r[0] for r in store.db.execute("SELECT DISTINCT date FROM market_quotes ORDER BY date")]
    ret20_map: dict[str, float] = {}
    ret5_map: dict[str, float] = {}
    tx_by_date: dict[str, float] = {}
    for r in taiex_rows:
        c_val = r.get("close")
        if c_val is None:
            continue
        try:
            fv = float(c_val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(fv) and fv > 0:
            tx_by_date[r["date"]] = fv
    taiex_r20: float | None = None
    taiex_r5: float | None = None

    if len(q_dates) >= 6:
        d_last = q_dates[-1]
        d_5 = q_dates[-6]
        d_20 = q_dates[-21] if len(q_dates) >= 21 else None

        if d_last in tx_by_date and d_5 in tx_by_date:
            taiex_r5 = (tx_by_date[d_last] / tx_by_date[d_5] - 1.0) * 100.0

        if d_20 is not None and d_last in tx_by_date and d_20 in tx_by_date:
            taiex_r20 = (tx_by_date[d_last] / tx_by_date[d_20] - 1.0) * 100.0

        query_dates = (d_20, d_5, d_last) if d_20 is not None else (d_5, d_last)
        ph_d = ",".join("?" * len(query_dates))
        px_d = {}
        for r in store.db.execute(
            f"SELECT code, date, close FROM market_quotes WHERE date IN ({ph_d}) AND close>0",
            query_dates,
        ):
            px_d.setdefault(r["code"], {})[r["date"]] = float(r["close"])
        for c, pm in px_d.items():
            if d_last in pm and d_5 in pm and pm[d_5] > 0:
                ret5_map[c] = (pm[d_last] / pm[d_5] - 1.0) * 100.0
            if d_20 is not None and d_last in pm and d_20 in pm and pm[d_20] > 0:
                ret20_map[c] = (pm[d_last] / pm[d_20] - 1.0) * 100.0

    sectors = []
    for ind, items in by_ind_codes.items():
        if len(items) < 5:
            continue
        yoys = [x["yoy"] for x in items if x.get("yoy") is not None]
        cyoys = [x["cum_yoy"] for x in items if x.get("cum_yoy") is not None]
        if not cyoys:
            continue
        pos_pct = round(sum(1 for x in cyoys if x > 0) / len(cyoys) * 100.0, 1)
        med_yoy = round(statistics.median(yoys), 1) if yoys else None
        med_cyoy = round(statistics.median(cyoys), 1)
        f20_sum = round(sum(f20_map.get(x["code"], 0.0) for x in items))

        r20s = [ret20_map[x["code"]] for x in items if x["code"] in ret20_map]
        r5s = [ret5_map[x["code"]] for x in items if x["code"] in ret5_map]
        rs_ratio = round(statistics.median(r20s) - taiex_r20, 2) if (len(r20s) >= 3 and taiex_r20 is not None) else None
        rs_mom = round(statistics.median(r5s) - taiex_r5, 2) if (len(r5s) >= 3 and taiex_r5 is not None) else None

        if rs_ratio is not None and rs_mom is not None:
            if rs_ratio >= 0 and rs_mom >= 0:
                quad = "領先（Leading）"
            elif rs_ratio >= 0 and rs_mom < 0:
                quad = "轉弱（Weakening）"
            elif rs_ratio < 0 and rs_mom >= 0:
                quad = "改善（Improving）"
            else:
                quad = "落後（Lagging）"
        else:
            quad = "基本面排序（寬度日數累積中）"

        sectors.append({
            "industry": ind,
            "count": len(items),
            "yoy_median": med_yoy,
            "cum_yoy_median": med_cyoy,
            "positive_growth_pct": pos_pct,
            "foreign_20d_net_lots": f20_sum,
            "rs_20d_vs_taiex": rs_ratio,
            "rs_5d_vs_taiex": rs_mom,
            "rrg_quadrant": quad,
        })

    sectors.sort(key=lambda x: (x["cum_yoy_median"], x["positive_growth_pct"]), reverse=True)
    leading = [s for s in sectors if s["rrg_quadrant"].startswith("領先")][:6]
    improving = [s for s in sectors if s["rrg_quadrant"].startswith("改善")][:6]
    lagging = [s for s in sectors if s["rrg_quadrant"].startswith("落後")][-6:]

    return {
        "available": True,
        "rev_date": rev_date,
        "total_industries": len(sectors),
        "top_fundamental": sectors[:8],
        "bottom_fundamental": sectors[-5:][::-1],
        "rrg_leading": leading,
        "rrg_improving": improving,
        "rrg_lagging": lagging,
        "sectors": sectors,
    }


# ── 五維合成引擎（Regime Synthesizer） ───────────────────────────────────────

TREND_MA_DAYS = 120
TREND_BAND_PCT = 2.0
TREND_SOURCE_CODE = "0050"


def compute_trend_hysteresis(
    rows: list[dict[str, Any]],
    *,
    ma_n: int = TREND_MA_DAYS,
    band_pct: float = TREND_BAND_PCT,
    source_label: str = "",
) -> dict[str, Any]:
    """長期均線遲滯（Schmitt trigger）趨勢體制燈號（對應紅隊 T1b 體制定位）。

    規則（確定性、只用當日以前收盤，零前視）：
    - 收盤 > 均線 × (1 + band) → 切到「多方趨勢體制」；收盤 < 均線 × (1 - band) → 切到「空方趨勢體制」；
      落在遲滯帶內維持前一狀態（避免在均線附近來回切換）。首個有均線的交易日依收盤相對均線的方向初始化。
    - 風險等級：多方且在帶外 → 低；多方但已回到遲滯帶內 → 中；空方 → 高。
    只呈現客觀趨勢位置與風險等級，不含任何部位或操作指示。
    """
    rows = [r for r in sorted(rows, key=lambda x: x["date"]) if r.get("close") is not None and r["close"] > 0]
    if len(rows) < ma_n + 1:
        return {
            "available": False,
            "source": source_label,
            "reason": f"日收盤僅 {len(rows)} 筆，不足 {ma_n + 1} 筆無法計算 {ma_n} 日均線遲滯體制",
        }
    closes = [float(r["close"]) for r in rows]
    band = band_pct / 100.0
    state: str | None = None
    switches: list[dict[str, Any]] = []
    win_sum = sum(closes[:ma_n])
    ma = win_sum / ma_n
    for i in range(ma_n - 1, len(rows)):
        if i >= ma_n:
            win_sum += closes[i] - closes[i - ma_n]
            ma = win_sum / ma_n
        c = closes[i]
        new_state = state
        if c > ma * (1 + band):
            new_state = "UP"
        elif c < ma * (1 - band):
            new_state = "DOWN"
        elif state is None:
            new_state = "UP" if c >= ma else "DOWN"
        if state is not None and new_state != state:
            switches.append({"date": rows[i]["date"], "to": new_state})
        state = new_state

    last_c = closes[-1]
    dist_pct = round((last_c / ma - 1.0) * 100.0, 2)
    in_band = abs(dist_pct) <= band_pct
    last_date = rows[-1]["date"]
    since = switches[-1]["date"] if switches else rows[ma_n - 1]["date"]
    days_in_state = sum(1 for r in rows if r["date"] > since) if switches else len(rows) - ma_n + 1
    lookback = rows[-242:][0]["date"] if len(rows) >= 242 else rows[0]["date"]
    switches_1y = sum(1 for s in switches if s["date"] >= lookback)

    if state == "UP":
        label = "多方趨勢體制"
        risk = "中" if in_band else "低"
    else:
        label = "空方趨勢體制"
        risk = "高"
    whipsaw = switches_1y >= 4
    notes = [
        f"收盤距 {ma_n} 日均線 {dist_pct:+.2f}%（遲滯帶 ±{band_pct:g}%，帶內維持前一狀態）",
        f"目前狀態自 {since} 起已持續 {days_in_state} 個交易日；近一年切換 {switches_1y} 次",
    ]
    if whipsaw:
        notes.append("近一年切換 >= 4 次，屬均線附近來回震盪型態，趨勢燈號可信度偏低（參考 2018 年半年線來回切換案例）")
    if in_band:
        notes.append("收盤位於遲滯帶內，下一次狀態切換門檻較近")
    return {
        "available": True,
        "source": source_label,
        "asof_date": last_date,
        "ma_days": ma_n,
        "band_pct": band_pct,
        "close": round(last_c, 2),
        "ma": round(ma, 2),
        "upper_band": round(ma * (1 + band), 2),
        "lower_band": round(ma * (1 - band), 2),
        "distance_pct": dist_pct,
        "in_band": in_band,
        "state": state,
        "state_label": label,
        "risk_level": risk,
        "state_since": since,
        "days_in_state": days_in_state,
        "switches_1y": switches_1y,
        "whipsaw_warning": whipsaw,
        "recent_switches": switches[-6:],
        "notes": notes,
    }


def compute_trend_dimension(store: Store, *, public_only: bool = False) -> dict[str, Any]:
    """維度 6：長期均線遲滯趨勢體制。

    優先用本機 market_quotes（或非 public_only 時之 prices 表）的 0050 還原收盤（先經 data_integrity 掃描，有未還原跳空即不採用）；
    0050 不足或未通過完整性檢查時，改用加權指數收盤作代理（價格指數，未含息），並在 source 註明。
    """
    from .data_integrity import load_ev_factors, scan_price_series

    fallback_reason = None
    raw = [dict(r) for r in store.db.execute(
        "SELECT date, close, volume FROM market_quotes WHERE code=? AND close>0 ORDER BY date", (TREND_SOURCE_CODE,)
    )]
    if not public_only and len(raw) < TREND_MA_DAYS + 1:
        raw_px = [dict(r) for r in store.db.execute(
            "SELECT date, close, volume FROM prices WHERE code=? ORDER BY date", (TREND_SOURCE_CODE,)
        )]
        if len(raw_px) > len(raw):
            raw = raw_px
    if len(raw) >= TREND_MA_DAYS + 1:
        ev = load_ev_factors(store, TREND_SOURCE_CODE)
        scan = scan_price_series(raw, code=TREND_SOURCE_CODE, ev_factor=ev)
        if scan["status"] != "block":
            adj_rows: list[dict[str, Any]] = []
            mult = 1.0
            # 由最新往回還原：事件日之前的收盤除以該事件係數，最新收盤維持原值
            for r in reversed(raw):
                adj_rows.append({"date": r["date"], "close": r["close"] / mult if r["close"] else None})
                f = ev.get(r["date"])
                if f:
                    mult *= f
            res = compute_trend_hysteresis(list(reversed(adj_rows)), source_label=f"{TREND_SOURCE_CODE} 還原收盤（含息）")
            res["integrity"] = {"status": scan["status"], "issues": scan["issues"][:5]}
            return res
        fallback_reason = f"{TREND_SOURCE_CODE} 序列未通過完整性檢查（{scan['issues'][0]['detail']}），改用加權指數代理"
    else:
        fallback_reason = f"本機 {TREND_SOURCE_CODE} 日收盤僅 {len(raw)} 筆，改用加權指數代理"

    tx = [dict(r) for r in store.db.execute("SELECT date, close FROM taiex ORDER BY date")]
    res = compute_trend_hysteresis(tx, source_label="加權指數收盤（0050 半年線體制之代理，價格指數未含息）")
    res["fallback_reason"] = fallback_reason
    return res


def compute_regime_snapshot(
    store: Store | None = None,
    *,
    today: dt.date | None = None,
    save: bool = False,
    snapshot_path: Path | None = None,
    public_only: bool = False,
) -> dict[str, Any]:
    """從本機 market.db 毫秒級計算完整五維全景體制快照。

    save=True 時寫入 snapshot_path；未指定則寫正式的 SNAPSHOT_PATH（體檢卡 card._load_regime_context 會讀它），
    測試與夾具資料一律要傳暫存路徑，避免覆寫正式快照。
    """
    store = store or Store()
    today = today or dt.date.today()

    taiex_rows = [dict(r) for r in store.db.execute("SELECT * FROM taiex ORDER BY date")]
    tpex_rows = [dict(r) for r in store.db.execute("SELECT * FROM tpex_index ORDER BY date")]

    dim4_cal = compute_calendar_state(today)
    dim1_macro = compute_macro_dimension(store)
    dim2_breadth = compute_breadth_dimension(
        store, taiex_rows, tpex_rows, ex_div_warning=dim4_cal["ex_dividend_distortion_warning"]
    )
    dim3_sent = compute_leverage_sentiment(store)
    dim5_sector = compute_sector_rotation(store, taiex_rows)
    dim6_trend = compute_trend_dimension(store, public_only=public_only)

    # ── 綜合體制合成（確定性規則） ──
    ndc = dim1_macro["ndc"]
    ndc_score = ndc.get("score")
    taiex = dim2_breadth["taiex"]
    dd = taiex.get("drawdown_pct")
    jump_id = dim2_breadth["jump_model"].get("state_id")
    breadth_score = dim2_breadth["breadth"].get("health_score")
    pink_zone = dim2_breadth["breadth"].get("pink_zone_divergence", False)
    vix_close = dim3_sent["vix"].get("close")
    vix_peak5 = dim3_sent["vix"].get("peak_5d")
    mg_5d = dim3_sent["margin"].get("chg_5d_pct")
    maint = dim3_sent["margin"].get("est_maintenance_ratio_pct")
    us10y = dim1_macro["rates"].get("us10y_pct")

    # 計算風險壓力指數 0～100（越高代表短線恐慌／風險壓力越大）
    stress = 25.0
    if dd is not None:
        stress += min(35.0, max(0.0, -dd * 1.5))
    if vix_close is not None:
        stress += min(25.0, max(0.0, (vix_close - 16.0) * 1.2))
    if breadth_score is not None:
        stress += min(20.0, max(0.0, (50.0 - breadth_score) * 0.6))
    if ndc_score is not None and ndc_score <= 22:
        stress += 15.0
    stress_score = round(max(0.0, min(100.0, stress)), 1)

    # 計算全市場企業基本面是否仍處擴張（營收年增中位數）
    sec_list = dim5_sector.get("sectors") or []
    mkt_rev_med = (
        round(statistics.median([s["cum_yoy_median"] for s in sec_list if s.get("cum_yoy_median") is not None]), 1)
        if sec_list else None
    )

    # 決定核心體制標籤與動態 WACC 風險溢酬調整
    wacc_adj = 0.0
    reasons: list[str] = []

    is_macro_recession = (ndc_score is not None and ndc_score <= 22) or (
        jump_id == "BEAR_CONTRACTION"
        and (dd is not None and dd <= -22.0)
        and (ndc_score is None or ndc_score < 23)
        and (mkt_rev_med is None or mkt_rev_med < 0.0)
    )
    if is_macro_recession:
        regime_code = "RECESSION_BEAR"
        regime_label = "景氣衰退／長空去庫存體制"
        wacc_adj = 1.5
        reasons.append(f"景氣對策分數 {ndc_score} 分（{ndc.get('light')}燈）且大盤深幅回撤 {dd}%")
    elif (dd is not None and dd <= -9.0) or jump_id in ("SHARP_PULLBACK", "BEAR_CONTRACTION") or (
        vix_peak5 is not None and vix_peak5 >= 28.0
    ):
        regime_code = "PLATEAU_SHARP_PULLBACK" if (ndc_score is None or ndc_score >= 23) else "BEAR_PULLBACK"
        deep_tag = "極端深幅" if (dd is not None and dd <= -20.0) else ""
        regime_label = (
            f"{ndc.get('cycle_phase', '景氣擴張')}中之{deep_tag}急殺去槓桿修正"
            if regime_code == "PLATEAU_SHARP_PULLBACK"
            else "景氣趨緩下之系統性急殺"
        )
        wacc_adj = 1.0 if ((vix_close is not None and vix_close >= 25.0) or (dd is not None and dd <= -18.0)) else 0.5
        if dd is not None:
            reasons.append(f"加權指數自近一年高點回撤 {dd:+.2f}%（觸及三分門檻第 {taiex.get('tranches_hit', 0)} 段）")
        if vix_close is not None:
            reasons.append(f"CBOE VIX 收 {vix_close}（近 5 日高點 {vix_peak5}）")
        if ndc.get("available"):
            reasons.append(f"實體景氣仍處國發會 {ndc['ym']} {ndc['light']}燈（{ndc['score']} 分，連 {ndc['light_streak_months']} 月）")
        if mkt_rev_med is not None:
            reasons.append(f"全台股 30+ 產業累計營收年增中位數為 {mkt_rev_med:+.1f}%（實體獲利尚未轉入衰退）")
    elif pink_zone or (ndc_score is not None and ndc_score >= 38 and breadth_score is not None and breadth_score < 45.0):
        regime_code = "OVERHEATED_DIVERGENCE"
        regime_label = "景氣過熱高檔＋拉積盤寬度背離體制"
        wacc_adj = 0.5
        reasons.append(dim2_breadth["breadth"].get("pink_zone_reason") or f"紅燈高檔但市場寬度健康分僅 {breadth_score}")
    elif jump_id == "SIDEWAYS_CHOP":
        regime_code = "SIDEWAYS_ROTATION"
        regime_label = "高檔區間震盪與產業輪動體制"
        wacc_adj = 0.0
        reasons.append("大盤處區間震盪整理，市場以個別產業與財報動能輪動為主")
    else:
        regime_code = "BULL_EXPANSION"
        regime_label = "穩健多頭擴張體制"
        wacc_adj = 0.0
        reasons.append(f"大盤回撤溫和（{dd}%）、Jump Model 判為「{dim2_breadth['jump_model'].get('state_label')}」")

    if us10y is not None and us10y >= 4.75 and wacc_adj < 0.5:
        wacc_adj = 0.5
        reasons.append(f"美國 10 年期公債殖利率處 {us10y:.2f}% 高檔，對長久期高估值成長股形成折現率壓力")
    if maint is not None and maint <= 150.0:
        reasons.append(f"全市場推估近似融資維持率降至 {maint}%（接近追繳警戒帶，籌碼去槓桿壓力浮現）")
    if mg_5d is not None and mg_5d <= -4.0:
        reasons.append(f"近 5 日全市場融資餘額減幅達 {mg_5d:+.2f}%（籌碼加速清洗訊號）")

    gex_info = dim3_sent.get("options_gex") or {}
    if gex_info.get("available") and gex_info.get("regime") == "NEGATIVE_GAMMA":
        reasons.append(
            f"TXO 選擇權造市商處負 Gamma 體制（Net GEX {gex_info['net_gex_100m']:+.2f} 億，"
            f"Zero Gamma {gex_info.get('zero_gamma_level') or '—'}，Put Wall {gex_info.get('put_wall') or '—'}），短線波動放大機率升高"
        )
    dlr_info = dim3_sent.get("dealer_smart_money") or {}
    if dlr_info.get("available") and dlr_info.get("composite_z") is not None and dlr_info["composite_z"] <= -1.5:
        reasons.append(
            f"自營商雙軌聰明錢綜合 Z-Score 降至 {dlr_info['composite_z']:+.2f}（自行 5D {dlr_info.get('prop_5d_bn')} 億／避險 5D {dlr_info.get('hedge_5d_bn')} 億），內資流動性收縮"
        )

    if dim6_trend.get("available"):
        reasons.append(
            f"長期趨勢燈號：{dim6_trend['source']} 處「{dim6_trend['state_label']}」（距 {dim6_trend['ma_days']} 日均線 "
            f"{dim6_trend['distance_pct']:+.2f}%，風險等級{dim6_trend['risk_level']}，近一年切換 {dim6_trend['switches_1y']} 次）"
        )

    snap = {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "asof_date": taiex.get("last_date") or today.isoformat(),
        "synthesis": {
            "regime_code": regime_code,
            "regime_label": regime_label,
            "stress_score": stress_score,
            "wacc_adj_pct": wacc_adj,
            "us10y": us10y,
            "reasons": reasons,
            "trend_regime": {
                k: dim6_trend.get(k)
                for k in ("available", "state", "state_label", "risk_level", "distance_pct", "source")
            },
            "headline": f"【{regime_label}】壓力指數 {stress_score}/100；日曆處「{dim4_cal['earnings_window']['label']}」與「{dim4_cal['monthly_window']['label']}」。",
        },
        "dimensions": {
            "1_macro": dim1_macro,
            "2_breadth_regime": dim2_breadth,
            "3_leverage_sentiment": dim3_sent,
            "4_calendar": dim4_cal,
            "5_sector_rotation": dim5_sector,
            "6_trend_hysteresis": dim6_trend,
        },
        "disclaimer": DISCLAIMER,
    }

    if save:
        dest = snapshot_path or SNAPSHOT_PATH
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")

    return snap


def format_regime_markdown(snap: dict[str, Any]) -> str:
    """輸出五維全景市場體制雷達 Markdown 報告（嚴格純文字、零 LaTeX、零買賣禁語）。"""
    na = lambda x, suf="": "無資料" if x is None else f"{x}{suf}"
    syn = snap["synthesis"]
    dims = snap["dimensions"]
    d1, d2, d3, d4, d5 = (
        dims["1_macro"], dims["2_breadth_regime"], dims["3_leverage_sentiment"],
        dims["4_calendar"], dims["5_sector_rotation"],
    )

    L = [
        f"# UAnalyze 4.0 五維全景市場體制雷達（基準日 {snap['asof_date']}）",
        "",
        f"> **{syn['headline']}**",
        f"> 建議體制折現率溢酬調整：`{syn['wacc_adj_pct']:+.1f}%`（基準 10% → 參考 {10.0 + syn['wacc_adj_pct']:.1f}%）",
        "",
        "### 核心判讀依據",
    ]
    for r in syn["reasons"]:
        L.append(f"- {r}")

    # 維度 1
    ndc = d1["ndc"]
    rt = d1["rates"]
    fx = d1["fx"]
    L += ["", "## 維度 1｜總經與實體景氣週期（國發會／美國財政部／期交所）"]
    if ndc.get("available"):
        L += [
            f"- **國發會景氣對策信號（{ndc['ym']}）**：**{ndc['light']}燈 · {ndc['score']} 分**（連 {ndc['light_streak_months']} 個月{ndc['light']}燈；{ndc['cycle_phase']}）",
            f"- **領先／落後動能**：領先指數 {na(ndc['lead_idx'])}（近 3 月 {na(ndc['lead_3m_pct'], '%')}）、領先÷落後比值 {na(ndc['lead_lag_ratio'])}（近 3 月變化 {na(ndc['lead_lag_3m_chg'])}）",
            f"- **實體電子先行指標**：外銷訂單動向指數 {na(ndc['export_order_idx'])}｜半導體設備進口年增 {na(ndc['semi_equip_import_yoy_pct'], '%')}｜海關出口年增 {na(ndc['exports_yoy_pct'], '%')}",
        ]
    else:
        L.append("- 國發會景氣指標：尚未同步（執行 `python -X utf8 -m holdings.regime --update`）")
    if rt.get("available"):
        L.append(
            f"- **無風險利率（{rt['date']}）**：美債 10Y **{rt['us10y_pct']}%**｜2Y {na(rt['us2y_pct'], '%')}｜"
            f"10Y-2Y 利差 {na(rt['spread_10y_2y_pct'], '%')}｜近 20 日變動 {na(rt['us10y_20d_chg_bps'], ' bps')}（{rt['valuation_pressure']}）"
        )
    if fx.get("available"):
        L.append(f"- **匯率傳導（{fx['date']}）**：USD/TWD **{fx['usdtwd']}**（近 20 日 {na(fx['chg_20d_pct'], '%')}；{fx['export_effect']}）")

    # 維度 2
    tx, tp, jm, br = d2["taiex"], d2["tpex"], d2["jump_model"], d2["breadth"]
    L += ["", "## 維度 2｜大盤體制、Jump Model 與市場內部寬度"]
    if tx.get("available"):
        L.append(
            f"- **加權指數（{tx['last_date']}）**：收 **{tx['last_close']:,.2f}**（自近一年高點 {tx['peak_close']:,.2f} 回撤 **{tx['drawdown_pct']:+.2f}%**；"
            f"近 1 月 {na(tx['ret_1m_pct'], '%')}｜觸及三分門檻第 **{tx['tranches_hit']}** 段）"
        )
    if tp.get("available"):
        L.append(
            f"- **櫃買指數（{tp['last_date']}）**：收 **{tp['last_close']:,.2f}**（自高點回撤 {tp['drawdown_pct']:+.2f}%；"
            f"近 1 月相對加權差 {na(d2['otc_vs_sii_1m_pct'], '%')}）"
        )
    if jm.get("available"):
        f = jm["features"]
        L.append(
            f"- **Statistical Jump Model 體制**：**{jm['state_label']}**（已連續維持 {jm['streak_days']} 交易日；"
            f"20 日年化趨勢 {f['ret20_ann_pct']:+}%、年化波動 {f['vol20_ann_pct']}%）"
        )
    if br.get("available"):
        L += [
            f"- **全市場內部寬度（{br['asof']}，樣本 {br['total_stocks']} 檔）**：健康分 **{na(br['health_score'])} / 100**（{br['zone']}）",
            f"  - 當日漲跌家數：漲 {br['advancing']} / 跌 {br['declining']} / 平 {br['flat']}（上漲佔比 {na(br['adv_pct'], '%')}）",
            f"  - 站上 20MA 比例：{na(br['above_ma20_pct'], '%')}｜站上 60MA 比例：{na(br['above_ma60_pct'], '%')}｜20 日新高 {br['new_high_20d']} 家 vs 新低 {br['new_low_20d']} 家",
            f"  - 扣除權值對照：全市場等權 20 日中位報酬 {na(br['equal_weight_ret20_median_pct'], '%')} vs 台積電 {na(br['tsmc_ret20_pct'], '%')}（{br['ex_dividend_note']}）",
        ]
        if br.get("pink_zone_divergence"):
            L.append(f"  - **【背離警訊】**：{br['pink_zone_reason']}")
    else:
        L.append("- 全市場寬度：本機 `market_quotes` 尚不足 2 個交易日，請先執行 `--update`。")

    # 維度 3
    mg, fut, pcr, vx = d3["margin"], d3["taifex_foreign_net_oi"], d3["taifex_pcr"], d3["vix"]
    L += ["", "## 維度 3｜籌碼槓桿與恐慌情緒（信用交易／期交所／CBOE）"]
    if mg.get("available"):
        L.append(
            f"- **全市場融資餘額（{mg['date']}）**：合計 **{mg['total_margin_bn']} 億元**（上市 {mg['sii_margin_bn']} 億＋上櫃 {na(mg['otc_margin_bn'], ' 億')}；"
            f"5 日變化 {na(mg['chg_5d_pct'], '%')}、20 日變化 {na(mg['chg_20d_pct'], '%')}）"
        )
    if mg.get("est_maintenance_ratio_pct") is not None:
        L.append(f"- **推估全市場整戶融資維持率**：約 **{mg['est_maintenance_ratio_pct']}%**（{mg.get('margin_call_zone', '')}；{mg['maintenance_note']}）")
    if fut.get("available"):
        L.append(f"- **外資臺股期貨（TX）淨未平倉（{fut['date']}）**：**{fut['contracts']:+,} 口**")
    if pcr.get("available"):
        L.append(f"- **臺指選擇權 Put/Call Ratio（{pcr['date']}）**：成交量比 {na(pcr['volume_ratio_pct'], '%')}｜未平倉比 {na(pcr['oi_ratio_pct'], '%')}")
    gex_info = d3.get("options_gex") or {}
    if gex_info.get("available"):
        L.append(
            f"- **TXO 造市商 Gamma 曝險（{gex_info['date']}）**：**{gex_info['regime_zh']}**｜Net GEX `{gex_info['net_gex_100m']:+.2f}` 億｜"
            f"Zero Gamma `{na(gex_info.get('zero_gamma_level'))}`｜Put Wall `{na(gex_info.get('put_wall'))}`｜Call Wall `{na(gex_info.get('call_wall'))}`｜"
            f"Max Pain `{na(gex_info.get('max_pain'))}`｜TWVIX `{na(gex_info.get('twvix'), '%')}`"
        )
    dlr_info = d3.get("dealer_smart_money") or {}
    if dlr_info.get("available"):
        z_s = f"綜合 Z `{dlr_info['composite_z']:+.2f}`（自行 Z `{na(dlr_info.get('prop_z5'))}`／避險 Z `{na(dlr_info.get('hedge_z5'))}`）" if dlr_info.get("z_available") else f"累積 {dlr_info['days_available']} 日"
        L.append(
            f"- **自營商雙軌聰明錢（{dlr_info['date']}，{dlr_info['basis']}）**：自行買賣 5D `{na(dlr_info.get('prop_5d_bn'), ' 億')}`｜"
            f"避險 5D `{na(dlr_info.get('hedge_5d_bn'), ' 億')}`｜{z_s}（{dlr_info['state']}）"
        )
        if dlr_info.get("divergence_note"):
            L.append(f"  - {dlr_info['divergence_note']}")
    if vx.get("available"):
        L.append(f"- **CBOE VIX 恐慌指標（{vx['date']}）**：收 **{vx['close']}**（近 5 日高點 {vx['peak_5d']}；{vx['level']}）")

    # 維度 4
    L += [
        "",
        "## 維度 4｜台股時間與財報日曆狀態機",
        f"- **月內節奏**：{d4['monthly_window']['label']} — {d4['monthly_window']['driver']}",
        f"- **財報季窗口**：{d4['earnings_window']['label']}（最新財報：{d4['earnings_window']['recent_report']}）— {d4['earnings_window']['driver']}",
        f"- **台股季節效應**：{d4['seasonality']['label']} — {d4['seasonality']['note']}",
    ]

    # 維度 5
    L += ["", "## 維度 5｜全台股產業基本面與 RRG 輪動熱圖"]
    if d5.get("available"):
        L += [
            f"- 統計涵蓋 **{d5['total_industries']} 個產業**（營收基準 {d5['rev_date']}）：",
            "",
            "| 領先／基本面最強產業 | 家數 | 累計營收年增中位 | 單月年增中位 | 成長家數佔比 | 外資 20 日(張) | RRG 輪動象限 |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
        for s in d5["top_fundamental"][:8]:
            L.append(
                f"| {s['industry']} | {s['count']} | {s['cum_yoy_median']:+}% | "
                f"{na(s['yoy_median'], '%')} | {s['positive_growth_pct']}% | "
                f"{s['foreign_20d_net_lots']:+,} | {s['rrg_quadrant']} |"
            )
    else:
        L.append("- 尚無全市場月營收資料。")

    # 維度 6
    d6 = dims.get("6_trend_hysteresis") or {}
    L += ["", "## 維度 6｜長期均線遲滯趨勢體制（半年線 ±2% 遲滯帶）"]
    if d6.get("available"):
        L += [
            f"- **資料來源**：{d6['source']}（基準日 {d6['asof_date']}）" + (f"；{d6['fallback_reason']}" if d6.get("fallback_reason") else ""),
            f"- **趨勢體制**：**{d6['state_label']}** ｜ 風險等級 **{d6['risk_level']}** ｜ 收盤 {d6['close']}、{d6['ma_days']} 日均線 {d6['ma']}（遲滯帶 {d6['lower_band']} ～ {d6['upper_band']}）",
            *[f"- {n}" for n in d6.get("notes") or []],
            "- 判讀邊界：此燈號只描述長期趨勢位置；紅隊回測顯示其價值主要在壓低深度回撤，並非統計顯著的超額報酬來源，且均線附近易來回切換。",
        ]
    else:
        L.append(f"- 尚無足夠日收盤資料：{d6.get('reason') or '未計算'}")

    L += ["", f"※ {DISCLAIMER}"]
    return "\n".join(L)


def build_regime_html(
    store: Store | None = None,
    *,
    out_path: Path = OUT_HTML,
    today: dt.date | None = None,
    snapshot_path: Path | None = None,
) -> Path:
    """產出 UAnalyze 4.0 全景體制 × 動態策略路由 × Walk-Forward 回測互動工作台（unslop 風格）。

    會順便存體制快照：snapshot_path 未指定時寫正式 SNAPSHOT_PATH（每日排程用）；
    out_path 只管 HTML，測試必須另傳暫存的 snapshot_path。
    """
    from .backtest import run_crash_parameter_backtest
    from .router import PLAYBOOKS, run_router

    store = store or Store()
    snap = compute_regime_snapshot(store, today=today, save=True, snapshot_path=snapshot_path)
    auto_route = run_router(store, override_playbook=None, limit=15, today=today)
    all_playbooks = {}
    for pid in ("P1", "P2", "P3", "P4", "P5", "P6", "P0"):
        if pid == auto_route["routing"]["primary_id"]:
            all_playbooks[pid] = auto_route
        else:
            all_playbooks[pid] = run_router(store, override_playbook=pid, limit=12, today=today)
    bt = run_crash_parameter_backtest(store)

    bundle = {
        "snapshot": snap,
        "auto_primary_id": auto_route["routing"]["auto_primary_id"],
        "playbooks_meta": PLAYBOOKS,
        "routes": all_playbooks,
        "backtest": bt,
    }
    tpl = inject_os_ui((HERE / "regime_dashboard.html").read_text(encoding="utf-8"))
    payload = json.dumps(bundle, ensure_ascii=False).replace("</", "<\\/")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(tpl.replace("/*__DATA__*/null", payload), encoding="utf-8")
    return out_path


def main(argv=None):
    ap = argparse.ArgumentParser(description="UAnalyze 4.0 五維全景市場體制雷達")
    ap.add_argument("--update", action="store_true", help="先從免費官方公開端點同步五維全景資料")
    ap.add_argument("--width-days", type=int, default=25, help="同步全市場寬度行情之交易日數（預設 25）")
    ap.add_argument("--html", action="store_true", help="產出互動全景體制工作台 private/dashboard/regime.html")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    a = ap.parse_args(argv)
    store = Store()
    if a.update:
        sync_regime_data(store, width_days=a.width_days, log=print if a.format == "markdown" else (lambda *_: None))
    snap = compute_regime_snapshot(store, save=True)
    if a.html:
        hp = build_regime_html(store)
        if a.format == "markdown":
            print(f"[HTML] 已輸出全景體制工作台：{hp}")
    if a.format == "json":
        print(json.dumps(snap, ensure_ascii=False, indent=2))
    else:
        print(format_regime_markdown(snap))


if __name__ == "__main__":
    sys.exit(main())
