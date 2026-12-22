"""每日盤後更新：持股的日 K（回補 13 個月）、三大法人、融資融券、借券、本益比、集保大戶。

只抓持股（含其他觀察組合與觀察清單）需要的資料：日 K 逐檔逐月抓（過去的月份永久快取，之後每天只多抓當月）；
籌碼表是單日全市場一張表，每個交易日每個市場各一次，只存持股的列。

用法：python -X utf8 -m holdings.update [--days 20] [--months 13]
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys

import json
from .portfolio import PRIVATE, load_optional, resolve_codes, universe
from .sources import MarketSource, PublicDataError
from .store import Store
from .trading_calendar import TradingCalendar

CHIP_KINDS = ("insti", "margin", "sbl", "per")
RESEARCH_SYNC_STATE = PRIVATE / "data" / "research_sync_state.json"


def month_starts(today: dt.date, n: int) -> list[dt.date]:
    out, y, m = [], today.year, today.month
    for _ in range(n):
        out.append(dt.date(y, m, 1))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out[::-1]


def _is_stock_or_etf_code(code: str | None) -> bool:
    """保留 4 碼純數字普通股（1101~9999）與 00 開頭 ETF（如 0050、0056、00631L），排除 6 碼權證。"""
    s = (code or "").strip()
    if len(s) == 4 and s.isdigit() and not s.startswith("0"):
        return True
    if s.startswith("00") and 4 <= len(s) <= 6 and s[:4].isdigit() and s.isalnum():
        return True
    return False


def _should_try_day(cal: TradingCalendar, d: dt.date, today: dt.date) -> bool:
    """官方交易日曆說是交易日就抓（含週六補行交易日）、確定休市就跳過；日曆還不知道時：
    平日照舊抓，今天剛好是週末也抓一次（週六補行交易日當天，日曆要收盤後才會列出），其餘週末跳過。"""
    official = cal.is_trading_day(d)
    if official is not None:
        return official
    return d.weekday() < 5 or d == today


def refresh_names(src: MarketSource, store: Store, today: dt.date, log) -> dt.date | None:
    """找最近一個有行情的交易日（往回最多 10 天），順便更新代號名稱表與當日完整 OHLCV 行情。

    交易日以本機官方交易日曆（`trading_calendar.py`）為準，週六補行交易日也會抓；日曆由夜間回補維護，這裡不連網補日曆。
    """
    cal = TradingCalendar.from_store(store)
    for back in range(0, 10):
        d = today - dt.timedelta(days=back)
        if not _should_try_day(cal, d, today):
            continue
        got = {}
        for mkt in ("sii", "otc"):
            rows = src.day("quotes", mkt, d)
            got[mkt] = rows
        if got["sii"] and got["otc"]:
            for mkt, rows in got.items():
                store.upsert("names", [{"code": r["code"], "market": mkt, "name": r["name"]} for r in rows])
                # 零額外請求：同步保留當日全市場 4 碼普通股與 00 開頭 ETF 之完整 OHLCV，供回測與非持股日 K 使用
                mq = [{"code": r["code"], "date": d.isoformat(), "market": mkt,
                       "open": r.get("open"), "high": r.get("high"), "low": r.get("low"),
                       "close": r.get("close"), "volume": r.get("volume"), "src": r.get("src")}
                      for r in rows if _is_stock_or_etf_code(r.get("code")) and r.get("close") is not None]
                if mq:
                    store.upsert("market_quotes", mq)
                    store.mark("mquotes", mkt, d.isoformat(), len(mq))
            log(f"最近交易日 {d}：上市 {len(got['sii'])} 檔、上櫃 {len(got['otc'])} 檔")
            return d
    return None


def per_history(store: Store, src: MarketSource, holdings, today: dt.date, years: int = 5, log=print,
                errors: list[str] | None = None) -> int:
    """本益比河流圖用：個股近 N 年每日本益比，逐月抓（過去月份永久快取；第一次每檔約 60 個請求）。

    單一月份的回應解析不了（來源改版、欄位對不上、回了維護頁）就略過那個月並記進 errors，不讓整個每日更新中斷：
    河流圖歷史是加值資料，少一個月只是圖上缺一段。解析器看不懂時一律丟 ValueError（見 `parse_stock_per_month`），
    所以這裡只接 ValueError；連不上來源（PublicDataError）與程式錯誤照舊往上丟。
    """
    n = 0
    failed: list[str] = []
    for h in holdings:
        if not h.code or h.market not in ("sii", "otc"):
            continue
        have: dict[str, int] = {}
        for (d,) in store.db.execute("SELECT date FROM per WHERE code=?", (h.code,)):
            have[d[:7]] = have.get(d[:7], 0) + 1
        for m0 in month_starts(today, years * 12):
            ym = m0.strftime("%Y-%m")
            if have.get(ym, 0) >= 8 and ym != today.strftime("%Y-%m"):
                continue
            try:
                rows = src.per_month(h.code, h.market, m0)
            except ValueError as e:
                failed.append(f"{h.code} {ym}：{type(e).__name__}: {e}"[:200])
                continue
            store.upsert("per", rows)
            n += 1
    log(f"本益比歷史完成：本次新抓 {n} 個月份")
    if failed:
        log(f"本益比歷史有 {len(failed)} 個月份解析失敗、已略過（第一筆：{failed[0]}）")
        if errors is not None:
            errors.extend(failed)
    return n


def _recent_trading_days(store: Store, src: MarketSource, today: dt.date, last: dt.date,
                         days: int, ref_code: str | None) -> list[str]:
    """取得最近 N 個交易日曆：有持股基準股用其 prices，無持股時依序改用 taiex、2330 月 K 或 market_quotes。"""
    if ref_code:
        tdays = [r["date"] for r in store.series("prices", ref_code, days)]
        if len(tdays) >= min(days, 5):
            return tdays
    # 無持股環境：優先取 taiex 交易日曆
    taiex_rows = [r[0] for r in store.db.execute("SELECT date FROM taiex ORDER BY date DESC LIMIT ?", (days,))]
    if len(taiex_rows) >= min(days, 5):
        return taiex_rows[::-1]
    # 否則抓台積電（2330）近 2 個月日 K 作為官方交易日曆（最多 2 次請求且永久快取）
    for m0 in month_starts(today, max(2, (days // 18) + 2)):
        rows = src.stock_month("2330", "sii", m0)
        if rows:
            store.upsert("prices", rows)
    tdays = [r["date"] for r in store.series("prices", "2330", days)]
    if tdays:
        return tdays
    return [last.isoformat()]


def _has_pending_factor_deadline(store: Store, today: dt.date) -> list[str]:
    """檢查已過法定公告截止日之 fin_market 季度，是否有對應公告首交易日尚未補齊 factor_prices（>=1400 檔）。

    防平日重複重抓規則：
    - 對應交易日兩市皆已 mark('factor_q', mkt, td) 且非當日，即使歷史檔數 < 1400 亦不再視為 pending。
    - 若尚無 taiex 對應首交易日（td is None），僅對截止日在 12 天內之最新季度觸發補抓，避免舊季重複重試。
    """
    from .factor_lab import quarter_statutory_deadline, resolve_post_deadline_trading_day

    # 若本機尚未初始化過任何 factor_prices，避免於平日盤後排程觸發首次多季大量補抓
    existing_any = store.db.execute("SELECT COUNT(*) FROM factor_prices").fetchone()[0]
    if existing_any == 0:
        return []

    all_q = [r[0] for r in store.db.execute("SELECT DISTINCT date FROM fin_market ORDER BY date")]
    trading_days = [r[0] for r in store.db.execute("SELECT date FROM taiex ORDER BY date")]
    today_iso = today.isoformat()
    pending: list[str] = []
    for ql in all_q:
        dl = quarter_statutory_deadline(ql)
        if not dl or dl >= today:
            continue
        td = resolve_post_deadline_trading_day(dl, trading_days)
        if not td:
            if (today - dl).days <= 12:
                pending.append(ql)
            continue
        cnt = store.db.execute("SELECT COUNT(*) FROM factor_prices WHERE date=?", (td,)).fetchone()[0]
        if cnt >= 1400:
            continue
        if td != today_iso and store.fetched("factor_q", "sii", td) and store.fetched("factor_q", "otc", td):
            continue
        pending.append(ql)
    return pending


def sync_research_base(
    store: Store | None = None,
    today: dt.date | None = None,
    *,
    src: MarketSource | None = None,
    pd=None,
    log=print,
    fin_quarters: int = 6,
    rev_months: int = 13,
    sync_factor_prices: bool = True,
    state_path=RESEARCH_SYNC_STATE,
) -> dict:
    """每日盤後增量同步 UAnalyze 4.0/5.0 全市場研究底座（已結束期別永久快取、平日零重抓、單源異常容錯）。"""
    store = store or Store()
    today = today or dt.date.today()
    src = src or MarketSource(today=today)
    summary: dict = {"financials": None, "revenue_history": None, "regime": None, "factor_lab": None, "errors": []}

    # 1. 全市場季報彙總表增量（新季度出爐自動抓取並重算單季差分；已同步季別 0 請求）
    try:
        from .fundamentals import sync_market_financials
        summary["financials"] = sync_market_financials(
            store, quarters=fin_quarters, today=today, pd=pd, log=log
        )
    except Exception as e:
        summary["errors"].append(f"fin_market: {e}")
        log(f"[5.0 增量] 全市場季報同步略過：{e}")

    # 2. 全市場多月月營收歷史增量（保留既有 OpenAPI 產業別；已同步月份 0 請求）
    try:
        from .fundamentals import sync_market_revenue_history
        summary["revenue_history"] = sync_market_revenue_history(
            store, months=rev_months, today=today, pd=pd, log=log
        )
    except Exception as e:
        summary["errors"].append(f"rev_hist: {e}")
        log(f"[5.0 增量] 多月營收歷史同步略過：{e}")

    # 3. 4.0 五維全景體制公開源增量（國發會／期交所／美債／CBOE VIX／大盤指數與寬度）
    try:
        from .regime import sync_regime_data
        summary["regime"] = sync_regime_data(store, src, today=today, log=log)
    except Exception as e:
        summary["errors"].append(f"regime: {e}")
        log(f"[5.0 增量] 五維體制資料同步略過：{e}")

    # 4. 因子實驗室公告日增量：僅在已有因子底座且偵測到新公告日缺口時補抓，平日 0 請求
    if sync_factor_prices:
        try:
            pending_q = _has_pending_factor_deadline(store, today)
            if pending_q:
                from .factor_lab import sync_factor_lab_data
                log(f"[5.0 增量] 偵測到新財報公告日因子缺口 {pending_q}，自動補齊公告日收盤與當年還原表...")
                summary["factor_lab"] = sync_factor_lab_data(
                    store, quarters=fin_quarters, today=today, src=src, log=log
                )
            else:
                summary["factor_lab"] = {"skipped": True, "reason": "無新公告日缺口或尚未啟用因子底座"}
        except Exception as e:
            summary["errors"].append(f"factor_lab: {e}")
            log(f"[5.0 增量] 因子實驗室公告日同步略過：{e}")

    # 5. 5.5 B1 美股關鍵客戶 SEC EDGAR 增量（吃 12 小時快取，平日幾乎零耗時）
    try:
        from .us_supply_chain import sync_us_sec_customers
        summary["us_sec"] = sync_us_sec_customers(store, log=log)
    except Exception as e:
        summary["errors"].append(f"us_sec: {e}")
        log(f"[5.5 增量] 美股 SEC EDGAR 客戶同步略過：{e}")

    # 6. 5.5 B2 全市場董監質押、內部人轉讓、法說會與除權息預告增量
    try:
        from .deep_events import sync_governance_and_events
        summary["governance"] = sync_governance_and_events(store, today=today, log=log)
    except Exception as e:
        summary["errors"].append(f"governance: {e}")
        log(f"[5.5 增量] 董監質押與公司行事曆同步略過：{e}")

    summary["errors"] = merge_step_errors(summary)

    # 寫入最近一次研究底座同步狀態（供盤後例外推播揭露同步異常；無錯誤時自動清空）
    if state_path is not None:
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps(
                    {
                        "at": dt.datetime.now().isoformat(timespec="seconds"),
                        "date": today.isoformat(),
                        "errors": summary["errors"],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except Exception:
            pass

    return summary


SYNC_STEPS = ("financials", "revenue_history", "regime", "factor_lab", "us_sec", "governance")


def merge_step_errors(summary: dict) -> list[str]:
    """子步驟自己接住、放在回傳 dict 裡的 errors 也要往上彙總，否則狀態檔會把部分失敗寫成全綠（A-04）。"""
    out = list(summary.get("errors") or [])
    for step in SYNC_STEPS:
        sub = summary.get(step)
        sub_errs = sub.get("errors") if isinstance(sub, dict) else None
        if isinstance(sub_errs, (list, tuple)) and sub_errs:
            head = "；".join(str(x)[:120] for x in list(sub_errs)[:3])
            out.append(f"{step}: {len(sub_errs)} 項失敗（{head}）")
    return out


def run_u6_daily_audit(
    store: Store,
    codes: list[str],
    *,
    today: dt.date | None = None,
    guidance_path: Path | None = None,
    catalyst_path: Path | None = None,
    out_path: Path | None = None,
) -> dict:
    """盤後自動執行 UAnalyze 6.0 四合一研究稽核：前置稀釋／籌碼雷達、月營收毛利交叉、催化劑倒數與管理層誠信跨季回測。"""
    import json as _json
    import os as _os
    from .catalyst_engine import CATALYST_FILE
    from .notify import build_overhang_alerts, build_pre_event_catalyst_alerts, compute_monthly_revenue_run_rate
    try:
        from uanalyze_transcript_analyzer import UAnalyzeTranscriptAnalyzer, backtest_management_credibility
    except ImportError:
        _mcp_root = str(Path(__file__).resolve().parent.parent)
        if _mcp_root not in sys.path:
            sys.path.insert(0, _mcp_root)
        from uanalyze_transcript_analyzer import UAnalyzeTranscriptAnalyzer, backtest_management_credibility

    ref_day = today or dt.date.today()
    cpath = catalyst_path or CATALYST_FILE
    clean_codes = sorted({str(c).strip() for c in codes if str(c or "").strip()})

    overhang = build_overhang_alerts(store, clean_codes, today=ref_day, catalyst_path=cpath)
    rev_rr = [
        x for x in compute_monthly_revenue_run_rate(store, clean_codes)
        if isinstance(x, dict) and x.get("signal") != "in_line"
    ]
    catalysts = build_pre_event_catalyst_alerts(clean_codes or None, today=ref_day, window_days=7, path=cpath)

    # 針對 guidance_ledger.json 中已有紀錄的標的自動重算跨季誠信回測
    claims = UAnalyzeTranscriptAnalyzer.load_guidance_claims(guidance_path)
    claim_codes = sorted({str(cl.get("code", "")).strip() for cl in claims if str(cl.get("code", "")).strip()})
    target_cred_codes = sorted(set(clean_codes) & set(claim_codes)) if clean_codes else claim_codes
    credibility_scores: list[dict] = []
    for c in target_cred_codes:
        bt = backtest_management_credibility(store, c, claims=claims, guidance_path=guidance_path, catalyst_path=cpath)
        credibility_scores.append({
            "code": c,
            "name": bt.get("name"),
            "composite_score": bt.get("composite_score"),
            "tier": bt.get("tier"),
            "optimism_bias_pct": bt.get("optimism_bias_pct"),
            "verified_count": bt.get("verified_count", 0),
            "qtd_provisional_count": bt.get("qtd_provisional_count", 0),
        })

    snapshot = {
        "as_of_date": ref_day.isoformat(),
        "scanned_codes_count": len(clean_codes),
        "overhang_alerts": overhang,
        "revenue_run_rate_alerts": rev_rr,
        "upcoming_catalyst_alerts": catalysts,
        "credibility_backtests": credibility_scores,
    }
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(out_path.suffix + ".tmp")
        tmp.write_text(_json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        _os.replace(tmp, out_path)
    return snapshot


def run(days: int = 20, months: int = 13, today: dt.date | None = None, store: Store | None = None,
        src: MarketSource | None = None, log=print, market_only: bool = False,
        include_research: bool = False, include_u6_audit: bool = False,
        include_global_macro: bool = False) -> dict:
    """更新全市場公開底座（代號、收盤寬度、籌碼、月營收、集保、5.0 增量研究底座）；若本機有持股清單則同步更新個股日 K、5 年 PE 與季報。"""
    today = today or dt.date.today()
    store = store or Store()
    src = src or MarketSource(today=today)
    holdings, asof = ([], None) if market_only else load_optional()
    last = refresh_names(src, store, today, log)
    if last is None:
        raise PublicDataError("最近 10 天找不到交易日行情，停止更新")
    esb = src.esb()
    store.upsert("names", [{"code": r["code"], "market": "esb", "name": r["name"]} for r in esb])

    missing: list[str] = []
    if market_only:
        holdings = []
    else:
        missing = resolve_codes(holdings, store.names()) if holdings else []
        holdings = universe(store.names())  # 若無任何個人持股或觀察清單則為空，不報錯
        if missing:
            log(f"對不到代號：{', '.join(missing)}")

    codes = {h.code for h in holdings if h.code}
    by_mkt = {m: {h.code for h in holdings if h.market == m} for m in ("sii", "otc", "esb")}

    # 1. 個股日 K（僅在有持股／觀察清單時執行）
    if codes:
        if by_mkt["esb"]:
            store.upsert("prices", esb, by_mkt["esb"])
        for h in holdings:
            if not h.code or h.market == "esb":
                continue
            have = {r["date"][:7] for r in store.series("prices", h.code, months * 23 + 30)}
            for m0 in month_starts(today, months):
                ym = m0.strftime("%Y-%m")
                if ym in have and ym != today.strftime("%Y-%m") and ym != last.strftime("%Y-%m"):
                    continue
                store.upsert("prices", src.stock_month(h.code, h.market, m0))
        log(f"個股日 K 完成：{len(codes)} 檔")
    else:
        log("無個人持股檔（全市場研究模式）：略過個股日 K，直接更新全市場公開底座")

    # 2. 全市場籌碼與評價（每天全市場一張表，無論有無持股都抓上市＋上櫃）
    ref = next(iter(sorted(by_mkt["sii"])), None) or (next(iter(codes)) if codes else None)
    tdays = _recent_trading_days(store, src, today, last, days, ref)
    fetched = 0
    for idx, iso in enumerate(tdays, start=1):
        d = dt.date.fromisoformat(iso)
        day_new = 0
        for mkt in ("sii", "otc"):
            for kind in CHIP_KINDS:
                if store.fetched(kind + "*", mkt, iso):
                    continue
                rows = src.day(kind, mkt, d)
                n = store.upsert(kind, rows)
                if rows:
                    store.mark(kind + "*", mkt, iso, n)
                fetched += 1
                day_new += 1
        if day_new:
            log(f"籌碼同步進度 [{idx}/{len(tdays)}] {iso}：新抓 {day_new} 張（累計 {fetched} 張）")
    log(f"全市場籌碼與評價完成：{len(tdays)} 個交易日，本次新抓 {fetched} 張表")

    # 3. 全市場月營收（OpenAPI 最新一個月，上市與上櫃各一次）
    n = store.upsert("revenue", src.revenue())
    log(f"月營收完成：{n} 檔")

    # 4. 集保大戶（每週五資料，全市場一次下載即存全市場，並同步壓縮歸檔原始 1～17 級 CSV 作為平日備援）
    if hasattr(src, "tdcc_raw") and str(store.path) != ":memory:":
        from .tdcc_archive import archive_tdcc_snapshot
        arch = archive_tdcc_snapshot(src.tdcc_raw(), store=store)
        log(f"集保完成（全市場）：{arch['db_rows']} 檔（期別 {arch['date']}，歸檔狀態 {arch['status']}，累計 {arch['total_weeks_archived']} 週）")
    else:
        n = store.upsert("tdcc", src.tdcc(None))
        log(f"集保完成（全市場）：{n} 檔")

    # 5. 個股 5 年本益比歷史與個股精細季報（僅對有持股／觀察清單執行）
    per_errors: list[str] = []
    if codes:
        per_history(store, src, holdings, today, log=log, errors=per_errors)
        from . import fin_update
        fin_update.run(store, holdings, log=log)

    # 6. UAnalyze 4.0/5.0 全市場研究底座增量（季報彙總、多月營收、五維體制、新公告日因子）
    research_sync = None
    if include_research:
        research_sync = sync_research_base(store, today, src=src, log=log)

    u6_audit = None
    if include_u6_audit:
        u6_out = (Path(store.path).parent / "u6_daily_audit.json") if str(store.path) != ":memory:" else None
        u6_audit = run_u6_daily_audit(store, sorted(codes), today=today, out_path=u6_out)
        log(
            f"[U6 盤後稽核] 掃描 {u6_audit['scanned_codes_count']} 檔｜"
            f"前置稀釋/籌碼 {len(u6_audit['overhang_alerts'])} 檔｜"
            f"月營收毛利異動 {len(u6_audit['revenue_run_rate_alerts'])} 檔｜"
            f"催化劑倒數 {len(u6_audit['upcoming_catalyst_alerts'])} 項｜"
            f"誠信回測 {len(u6_audit['credibility_backtests'])} 檔"
        )

    global_macro = None
    if include_global_macro:
        from pathlib import Path as _Path
        from .global_forecast import (
            detect_macro_regime_transition,
            load_global_macro_snapshot,
            sync_global_macro_fred,
        )
        m_out = (_Path(store.path).parent / "global_macro_snapshot.json") if str(store.path) != ":memory:" else None
        prev_snap = load_global_macro_snapshot(m_out) if (m_out is not None and m_out.exists()) else None
        cur_snap = sync_global_macro_fred(out_path=m_out)
        global_macro = detect_macro_regime_transition(prev_snap, cur_snap)
        log(f"[全球總經 FRED] {global_macro['line']}")
        from .global_signals import sync_global_signals
        s_out = (_Path(store.path).parent / "global_signals_snapshot.json") if str(store.path) != ":memory:" else None
        sig_snap = sync_global_signals(out_path=s_out)
        global_macro["global_signals_v12"] = {
            "source": sig_snap.get("source"),
            "updated_providers": sig_snap.get("updated_providers") or [],
            "error_count": len(sig_snap.get("errors") or []),
        }
        log(f"[全球高頻訊號 v12] 已更新 {len(sig_snap.get('updated_providers') or [])} 項來源（{sig_snap.get('source')}）")
        from .apac_eu_supply_chain import sync_apac_eu_hard_data
        hd_out = (_Path(store.path).parent / "apac_eu_hard_data_snapshot.json") if str(store.path) != ":memory:" else None
        hd_snap = sync_apac_eu_hard_data(out_path=hd_out)
        global_macro["apac_eu_hard_data_v13"] = {
            "source": hd_snap.get("source"),
            "updated_providers": hd_snap.get("updated_providers") or [],
            "error_count": len(hd_snap.get("errors") or []),
        }
        log(f"[亞太歐盟硬數據 v13] 已更新 {len(hd_snap.get('updated_providers') or [])} 項來源（{hd_snap.get('source')}）")
        from .global_liquidity_energy import sync_global_liquidity_energy
        le_out = (_Path(store.path).parent / "global_liquidity_energy_snapshot.json") if str(store.path) != ":memory:" else None
        le_snap = sync_global_liquidity_energy(out_path=le_out)
        global_macro["global_liquidity_energy_v14"] = {
            "source": le_snap.get("source"),
            "updated_providers": le_snap.get("updated_providers") or [],
            "error_count": len(le_snap.get("errors") or []),
        }
        log(f"[全球流動性與能源 v14] 已更新 {len(le_snap.get('updated_providers') or [])} 項來源（{le_snap.get('source')}）")
        from .regime_falsification_engine import sync_v15_monetary_microstructure_bundle
        v15_dir = _Path(store.path).parent if str(store.path) != ":memory:" else None
        if v15_dir is not None:
            v15_bundle = sync_v15_monetary_microstructure_bundle(data_dir=v15_dir)
            p9_v15 = v15_bundle.get("pillar_9") or {}
            global_macro["monetary_plumbing_v15"] = {
                "systemic_state": p9_v15.get("systemic_state"),
                "triggered_stress_count": p9_v15.get("triggered_stress_count"),
                "volatility_band_multiplier": p9_v15.get("volatility_band_multiplier"),
            }
            log(f"[全球貨幣管道與微結構 v15] 狀態={p9_v15.get('systemic_state')}（觸發 {p9_v15.get('triggered_stress_count')}/{p9_v15.get('total_falsification_checks')} 項）")

    return {"last_trading_day": last.isoformat(), "holdings_asof": asof, "codes": len(codes),
            "missing": missing, "market_only": not bool(codes), "research_sync": research_sync,
            "u6_audit": u6_audit, "global_macro": global_macro, "per_history_errors": per_errors}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=20)
    ap.add_argument("--months", type=int, default=13)
    ap.add_argument("--market-only", action="store_true", help="僅更新全市場公開底座，不讀取個人持股檔")
    ap.add_argument("--skip-research", action="store_true", help="略過 4.0/5.0 全市場季報、多月營收與五維體制增量同步")
    ap.add_argument("--with-u6-audit", action="store_true", help="盤後同步執行 UAnalyze 6.0 前置稀釋、月營收毛利與誠信回測稽核")
    ap.add_argument("--with-global-macro", action="store_true", help="盤後透過官方免金鑰 FRED CSV 同步 8 項全球跨資產指標與體制時鐘")
    a = ap.parse_args(argv)
    print(run(a.days, a.months, market_only=a.market_only, include_research=not a.skip_research, include_u6_audit=a.with_u6_audit, include_global_macro=a.with_global_macro))


if __name__ == "__main__":
    sys.exit(main())
