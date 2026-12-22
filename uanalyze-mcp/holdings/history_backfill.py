"""UAnalyze 6.0 全歷史無限期資料海底座 × 本機官方分片高速灌庫 × 優分析共識修正軌跡雷達。

核心職責：
1. 本機官方歷史分片高速融合灌庫（`hydrate_local_archives`）：
   - 串流融合本機既有路線 B1 / B2 官方 TWSE / TPEx / MOPS 分片庫（`prices_sii*.db`、`prices_otc*.db`、`revenue_hist.csv`、`b1_data.db`），
     零重複網路請求將 `market_quotes` 擴充至 2013-10-01 迄今 3,200+ 個交易日完整 OHLCV（含已下市股，零倖存者剔除），
     並將 `revenue` 擴充至 2011-12 迄今 179+ 個月完整月營收。
   - 掃描 `private/ua_data/` 下所有歷史單股共識與全市場整表 JSON，建立只增不減之 `ua_consensus_history` 時序快照表。
2. 線上無限期向最早年份斷點續傳（`backfill_quotes_online`、`backfill_revenue_online`、`backfill_filing_dates_online`）：
   - 全市場日 OHLCV：支援往更早年份一路回溯至 TWSE 2004-02-11 / TPEx 2007-04-23。
   - 全市場月營收：支援跨 2013 IFRSs 分界自動切換新舊 MOPS 端點，一路回溯至民國 90 年（2001）。
   - 全市場實際財報上傳日：支援全市場代號回溯至民國 102 年（2013Q1）。
3. 優分析法人共識上修／下修軌跡與導航員細產業共振雷達（`compute_consensus_revision_radar`）：
   - 嚴格打上 `source_tier: ua_private_data` 標籤（對外分享版 100% 自動剝除零外流）。

用法（於 uanalyze-mcp/ 執行）：
  python -X utf8 -m holdings.history_backfill --status
  python -X utf8 -m holdings.history_backfill --hydrate-local
  python -X utf8 -m holdings.history_backfill --backfill-filing-dates --max-requests 40
  python -X utf8 -m holdings.history_backfill --backfill-quotes --max-days 15
  python -X utf8 -m holdings.history_backfill --backfill-revenue --max-requests 20
  python -X utf8 -m holdings.history_backfill --revision-radar
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from public_data import PublicData, PublicDataError  # noqa: E402

from .portfolio import PRIVATE
from .source_tier import TIER_UA_DATA, tag_record
from .sources import MarketSource
from .store import Store, plausible_adj_factor
from .trading_calendar import TradingCalendar, sync_trading_calendar
from .update import _is_stock_or_etf_code

RESEARCH_DIR = PRIVATE / "research"
UA_DIR = PRIVATE / "ua_data"
TWSE_EARLIEST_DATE = dt.date(2004, 2, 11)
RADAR_STALE_DAYS = 45
TPEX_EARLIEST_DATE = dt.date(2007, 4, 23)
CHIP_EARLIEST_DATE = dt.date(2015, 1, 1)
CHIP_VALID_KINDS = ("margin", "insti")
CHIP_GATE_MIN_DAYS = 2700
CHIP_GATE_MAX_MISSING_PCT = 1.0
# 官方除權息表實測可回溯範圍（2026-11-28 實抓驗證）：TWSE TWT49U 至少到 2004 年；TPEx exDailyQ 2007 年只有 12 月資料。
# 上櫃 2007-04-23～2007-12 的日 K 沒有官方除權息係數可還原，回測涵蓋說明須揭露此段。
ADJ_HIST_FIRST_YEAR = 2004
ADJ_COVERED_FROM_YEAR = 2007  # crash.py 既有除權息同步已涵蓋 2007 年起
OTC_ADJ_AVAILABLE_FROM = dt.date(2007, 12, 1)


def _to_float_or_none(v: Any) -> float | None:
    if v is None or v == "" or v == "--":
        return None
    try:
        f = float(v)
        return f if f == f else None  # exclude NaN
    except (TypeError, ValueError):
        return None


def append_single_snapshot_to_consensus_history(store: Store, snap: dict[str, Any]) -> int:
    """將單股共識快照（`private/ua_data/YYYY-MM-DD.json`）追加至 `ua_consensus_history`。"""
    if not isinstance(snap, dict):
        return 0
    asof = str(snap.get("asof") or "").strip()[:10]
    if len(asof) != 10:
        return 0
    asof_yr = int(asof[:4]) if asof[:4].isdigit() else dt.date.today().year
    stocks = snap.get("stocks") or {}
    if not isinstance(stocks, dict):
        return 0

    rows: list[dict[str, Any]] = []
    for code, rec in stocks.items():
        if not isinstance(rec, dict):
            continue
        c = str(code).strip()
        if not c:
            continue
        eps_map = rec.get("eps") if isinstance(rec.get("eps"), dict) else {}
        fc_years = sorted(
            (int(k[:-1]), float(v))
            for k, v in eps_map.items()
            if str(k).endswith("f") and str(k)[:-1].isdigit() and _to_float_or_none(v) is not None
        )
        act_years = sorted(
            (int(k), float(v))
            for k, v in eps_map.items()
            if str(k).isdigit() and _to_float_or_none(v) is not None
        )
        curr_pair = next(((y, v) for y, v in fc_years if y == asof_yr), None)
        if curr_pair is None and fc_years:
            curr_pair = fc_years[0]
        curr_yr_val = curr_pair[0] if curr_pair else asof_yr
        eps_curr = curr_pair[1] if curr_pair else None

        next_pair = next(((y, v) for y, v in fc_years if y == curr_yr_val + 1), None)
        if next_pair is None:
            next_pair = next(((y, v) for y, v in fc_years if y > curr_yr_val), None)
        next_yr_val = next_pair[0] if next_pair else (curr_yr_val + 1)
        eps_next = next_pair[1] if next_pair else None

        g_curr = None
        if eps_curr is not None and act_years:
            prev_act = next((v for y, v in reversed(act_years) if y < curr_yr_val), None)
            if prev_act and prev_act > 0:
                g_curr = round((eps_curr / prev_act - 1.0) * 100.0, 2)
        g_next = None
        if eps_curr and eps_curr > 0 and eps_next is not None:
            g_next = round((eps_next / eps_curr - 1.0) * 100.0, 2)

        cagr_3y = None
        if len(fc_years) >= 2 and fc_years[0][1] > 0 and fc_years[-1][1] > 0:
            span = fc_years[-1][0] - fc_years[0][0]
            if span > 0:
                cagr_3y = round(((fc_years[-1][1] / fc_years[0][1]) ** (1.0 / span) - 1.0) * 100.0, 2)

        rows.append({
            "code": c,
            "asof": asof,
            "source_kind": "single_consensus",
            "name": str(rec.get("name") or ""),
            "sub_industry": str(rec.get("nav_class") or rec.get("sub_industry") or "") or None,
            "curr_year": str(curr_yr_val),
            "next_year": str(next_yr_val) if eps_next is not None else None,
            "eps_curr_y": round(eps_curr, 3) if eps_curr is not None else None,
            "eps_next_y": round(eps_next, 3) if eps_next is not None else None,
            "g_curr_pct": g_curr,
            "g_next_pct": g_next,
            "cagr_3y_pct": cagr_3y,
            "est_date": str(rec.get("est_date") or "")[:10] or None,
            "rev_12m_yoy_pct": None,
            "inv_qoq_pct": None,
            "cl_qoq_pct": None,
            "source_tier": TIER_UA_DATA,
            "src": str(rec.get("src") or f"ua_data/{asof}.json"),
        })
    return store.upsert("ua_consensus_history", rows) if rows else 0


def append_market_table_to_consensus_history(store: Store, payload: dict[str, Any]) -> int:
    """將 Phase 1a 全市場優分析整表（`market_tables/YYYY-MM-DD.json`）追加至 `ua_consensus_history`。"""
    if not isinstance(payload, dict):
        return 0
    asof = str(payload.get("asof") or "").strip()[:10]
    if len(asof) != 10:
        return 0
    asof_yr = int(asof[:4]) if asof[:4].isdigit() else dt.date.today().year
    stocks = payload.get("stocks") or {}
    if not isinstance(stocks, dict):
        return 0

    rows: list[dict[str, Any]] = []
    for code, rec in stocks.items():
        if not isinstance(rec, dict):
            continue
        c = str(code).strip()
        if not c:
            continue
        g_est = rec.get("eps_growth_est") if isinstance(rec.get("eps_growth_est"), dict) else {}
        g_curr = _to_float_or_none(g_est.get(str(asof_yr)))
        next_yr_str = str(asof_yr + 1)
        g_next = _to_float_or_none(g_est.get(next_yr_str))
        if g_next is None and g_est:
            fut_keys = sorted(int(k) for k in g_est if str(k).isdigit() and int(k) > asof_yr)
            if fut_keys:
                next_yr_str = str(fut_keys[0])
                g_next = _to_float_or_none(g_est.get(next_yr_str))
        ov = rec.get("order_visibility") if isinstance(rec.get("order_visibility"), dict) else {}
        rows.append({
            "code": c,
            "asof": asof,
            "source_kind": "market_table",
            "name": str(rec.get("name") or ""),
            "sub_industry": str(rec.get("sub_industry") or "") or None,
            "curr_year": str(asof_yr),
            "next_year": next_yr_str if g_next is not None else None,
            "eps_curr_y": None,
            "eps_next_y": None,
            "g_curr_pct": round(g_curr, 2) if g_curr is not None else None,
            "g_next_pct": round(g_next, 2) if g_next is not None else None,
            "cagr_3y_pct": _to_float_or_none(rec.get("eps_growth_cagr_est")),
            "est_date": str(ov.get("report_date") or asof)[:10],
            "rev_12m_yoy_pct": _to_float_or_none(ov.get("rev_12m_yoy_pct")),
            "inv_qoq_pct": _to_float_or_none(ov.get("inv_qoq_pct")),
            "cl_qoq_pct": _to_float_or_none(ov.get("cl_qoq_pct")),
            "source_tier": TIER_UA_DATA,
            "src": f"ua_market_tables/{asof}.json",
        })
    return store.upsert("ua_consensus_history", rows) if rows else 0


def hydrate_ua_history_from_disk(store: Store, ua_dir: Path = UA_DIR, log=print) -> dict[str, int]:
    """掃描本機 `private/ua_data/` 既有單股快照與全市場整表歷史檔，回填 `ua_consensus_history`。"""
    ua_dir = Path(ua_dir)
    single_files = 0
    single_rows = 0
    table_files = 0
    table_rows = 0
    if ua_dir.exists():
        for p in sorted(ua_dir.glob("20??-??-??.json")):
            try:
                j = json.loads(p.read_text(encoding="utf-8"))
                n = append_single_snapshot_to_consensus_history(store, j)
                single_files += 1
                single_rows += n
            except Exception as e:
                log(f"[ua_hist] 略過單股快照 {p.name}: {e}")
        mt_dir = ua_dir / "market_tables"
        if mt_dir.exists():
            for p in sorted(mt_dir.glob("20??-??-??.json")):
                try:
                    j = json.loads(p.read_text(encoding="utf-8"))
                    n = append_market_table_to_consensus_history(store, j)
                    table_files += 1
                    table_rows += n
                except Exception as e:
                    log(f"[ua_hist] 略過整表快照 {p.name}: {e}")
    return {
        "single_files": single_files,
        "single_rows": single_rows,
        "table_files": table_files,
        "table_rows": table_rows,
    }


def hydrate_local_archives(
    store: Store | None = None,
    *,
    research_dir: Path = RESEARCH_DIR,
    ua_dir: Path = UA_DIR,
    log=print,
) -> dict[str, Any]:
    """一鍵將本機已下載之官方 TWSE / TPEx / MOPS 研究分片庫高速融合進正式 `market.db`。

    - 價格分片：`route_b2_events/cache/prices_sii*.db` 與 `prices_otc*.db`（2013-10-01 ～ 2026-11-24 全市場 OHLCV）
    - 月營收歷史：`route_b2_events/cache/revenue_hist.csv`（2011-12 ～ 2026-10，179 個月）與 `route_b1_monthly/b1_data.db`
    - 優分析快照：`private/ua_data/` 下既有單股與整表快照
    """
    store = store or Store()
    research_dir = Path(research_dir)
    b2_cache = research_dir / "route_b2_events" / "cache"

    # 1. 高速批次融合 13+ 年全市場上市＋上櫃日頻 OHLCV（排除 6 碼短期權證）
    quote_shards: list[tuple[str, Path, str]] = []
    if b2_cache.exists():
        for p in sorted(b2_cache.glob("prices_sii*.db")):
            quote_shards.append(("sii", p, "TWSE MI_INDEX (local official archive)"))
        for p in sorted(b2_cache.glob("prices_otc*.db")):
            quote_shards.append(("otc", p, "TPEx dailyQuotes (local official archive)"))

    existing_names = {r[0] for r in store.db.execute("SELECT code FROM names")}
    new_names: dict[str, tuple[str, str, str]] = {}
    quotes_written = 0
    shards_processed = 0

    upsert_mq_sql = """
        INSERT INTO market_quotes (code, date, market, open, high, low, close, volume, src)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(code, date) DO UPDATE SET
            open = COALESCE(market_quotes.open, excluded.open),
            high = COALESCE(market_quotes.high, excluded.high),
            low = COALESCE(market_quotes.low, excluded.low),
            close = COALESCE(market_quotes.close, excluded.close),
            volume = COALESCE(market_quotes.volume, excluded.volume)
    """

    for mkt, db_p, src_tag in quote_shards:
        try:
            conn = sqlite3.connect(f"file:{db_p.resolve().as_posix()}?mode=ro", uri=True)
        except sqlite3.Error as e:
            log(f"[hydrate] 無法開啟分片 {db_p.name}: {e}")
            continue

        try:
            for c_raw, n_raw in conn.execute("SELECT code, name FROM names"):
                c_str = str(c_raw or "").strip()
                if _is_stock_or_etf_code(c_str) and c_str not in existing_names and c_str not in new_names:
                    n_str = str(n_raw or "").strip()
                    if n_str:
                        new_names[c_str] = (c_str, mkt, n_str)
        except sqlite3.Error:
            pass

        batch: list[tuple] = []
        shard_cnt = 0
        cur = conn.execute("SELECT code, date, open, high, low, close, volume FROM px WHERE close IS NOT NULL AND close > 0")
        for code, d, o, h, lo, cl, vol in cur:
            c_str = str(code or "").strip()
            if not _is_stock_or_etf_code(c_str):
                continue
            batch.append((c_str, str(d)[:10], mkt, o, h, lo, cl, vol, src_tag))
            if len(batch) >= 50_000:
                store.db.executemany(upsert_mq_sql, batch)
                store.db.commit()
                shard_cnt += len(batch)
                batch.clear()
        if batch:
            store.db.executemany(upsert_mq_sql, batch)
            store.db.commit()
            shard_cnt += len(batch)
            batch.clear()
        conn.close()
        quotes_written += shard_cnt
        shards_processed += 1
        log(f"[hydrate] 分片 {db_p.name} ({mkt})：融合 {shard_cnt:,} 列 OHLCV")

    if new_names:
        store.db.executemany(
            "INSERT OR IGNORE INTO names (code, market, name) VALUES (?, ?, ?)",
            list(new_names.values()),
        )
        store.db.commit()
        log(f"[hydrate] 補齊歷史／下市代號名稱：{len(new_names)} 檔")

    # 2. 融合 15 年全市場月營收（保留既有 industry 不覆蓋；歷史列的 industry 是以「目前分類」回填，不是當時分類，回測端會揭露）
    ind_map: dict[str, str] = {}
    for code, ind in store.db.execute("SELECT code, industry FROM revenue WHERE industry IS NOT NULL AND industry != '' GROUP BY code"):
        ind_map[code] = ind

    upsert_rev_sql = """
        INSERT INTO revenue (code, date, revenue, yoy, mom, cum_yoy, industry, src)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(code, date) DO UPDATE SET
            revenue = COALESCE(market_rev_keep, excluded.revenue),
            yoy = COALESCE(revenue.yoy, excluded.yoy),
            mom = COALESCE(revenue.mom, excluded.mom),
            cum_yoy = COALESCE(revenue.cum_yoy, excluded.cum_yoy),
            industry = CASE WHEN revenue.industry IS NOT NULL AND revenue.industry != '' THEN revenue.industry ELSE excluded.industry END
    """.replace("market_rev_keep", "revenue.revenue")

    rev_written = 0
    rev_csv = b2_cache / "revenue_hist.csv"
    if rev_csv.exists():
        rev_batch: list[tuple] = []
        seen_yms: dict[tuple[str, str], int] = {}
        with rev_csv.open("r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for r in reader:
                c_str = str(r.get("code") or "").strip()
                ym = str(r.get("ym") or "").strip()[:7]
                mkt = str(r.get("market") or "sii").strip()
                if not (len(c_str) == 4 and c_str.isdigit() and len(ym) == 7):
                    continue
                rv = _to_float_or_none(r.get("revenue"))
                if rv is None:
                    continue
                rev_batch.append((
                    c_str,
                    ym,
                    rv,
                    _to_float_or_none(r.get("yoy")),
                    _to_float_or_none(r.get("mom")),
                    _to_float_or_none(r.get("cum_yoy")),
                    ind_map.get(c_str, ""),
                    f"MOPS t21sc03 ({ym}, local official archive)",
                ))
                seen_yms[(mkt, ym)] = seen_yms.get((mkt, ym), 0) + 1
                if len(rev_batch) >= 30_000:
                    store.db.executemany(upsert_rev_sql, rev_batch)
                    store.db.commit()
                    rev_written += len(rev_batch)
                    rev_batch.clear()
        if rev_batch:
            store.db.executemany(upsert_rev_sql, rev_batch)
            store.db.commit()
            rev_written += len(rev_batch)
            rev_batch.clear()
        for (mkt, ym), cnt in seen_yms.items():
            if cnt >= 200:
                store.mark("rev_hist", mkt, ym, cnt)
        log(f"[hydrate] 月營收 CSV：融合 {rev_written:,} 列（涵蓋 {len({ym for _, ym in seen_yms})} 個月）")

    # 3. 回填優分析共識與整表歷史快照
    ua_res = hydrate_ua_history_from_disk(store, ua_dir=ua_dir, log=log)
    log(f"[hydrate] 優分析共識時序快照：單股 {ua_res['single_files']} 檔（{ua_res['single_rows']} 列）、整表 {ua_res['table_files']} 檔（{ua_res['table_rows']} 列）")

    return {
        "quote_shards": shards_processed,
        "quote_rows_processed": quotes_written,
        "new_names_added": len(new_names),
        "revenue_rows_processed": rev_written,
        "ua_history": ua_res,
        "status": get_history_coverage_status(store),
    }


def backfill_quotes_online(
    store: Store | None = None,
    *,
    earliest_date: str = "2004-02-11",
    max_days: int = 15,
    today: dt.date | None = None,
    src: MarketSource | None = None,
    calendar: TradingCalendar | None = None,
    log=print,
) -> dict[str, Any]:
    """向更早年份（上市 2004-02-11、上櫃 2007-04-23）或近期缺漏日執行官方日頻 OHLCV 斷點續傳。

    交易日以本機官方交易日曆（`trading_calendar.py`，證交所 FMTQIK，含週六補行交易日）為準，由今天往回掃：
    - 日曆列出的交易日，只要上市或上櫃行情不完整就補（已涵蓋期間內缺的日子，例如 2011-10-27 以後缺的週六，也會補）；
    - 日曆確定休市的日子不抓（平日國定假日也不再白打請求）；
    - 日曆還不知道的日子：已涵蓋期間（現有最早日之後）不回頭猜，更早的照舊用週一到週五往回推。
    """
    store = store or Store()
    today = today or dt.date.today()
    src = src or MarketSource(today=today)
    target_min = max(TWSE_EARLIEST_DATE, dt.date.fromisoformat(earliest_date))

    have_sii = {
        r[0] for r in store.db.execute(
            "SELECT date FROM market_quotes WHERE market='sii' GROUP BY date HAVING COUNT(*) >= 300"
        )
    }
    have_otc = {
        r[0] for r in store.db.execute(
            "SELECT date FROM market_quotes WHERE market='otc' GROUP BY date HAVING COUNT(*) >= 100"
        )
    }
    cur_min_row = store.db.execute("SELECT MIN(date) FROM market_quotes").fetchone()
    # 現有最早日「本身」也算在往回推的範圍（而非前一日）：若上次在該日只寫入上市、上櫃抓取失敗而中止，下次仍會補回該日上櫃
    cur_min = (
        dt.date.fromisoformat(cur_min_row[0])
        if (cur_min_row and cur_min_row[0])
        else today
    )
    cal = calendar if calendar is not None else TradingCalendar.from_store(store)

    days_done = 0
    rows_written = 0
    errors: list[str] = []
    d = today
    while d >= target_min and days_done < max_days:
        official = cal.is_trading_day(d)
        if official is None:
            # 日曆還不知道：已涵蓋期間內不回頭猜（避免把每個平日假日都打一次），往更早推進時照舊用週一到週五
            is_trading = d <= cur_min and d.weekday() < 5
        else:
            is_trading = official
        if not is_trading:
            d -= dt.timedelta(days=1)
            continue
        iso = d.isoformat()
        sii_ok = (iso in have_sii) or store.fetched("mquotes", "sii", iso)
        otc_ok = (d < TPEX_EARLIEST_DATE) or (iso in have_otc) or store.fetched("mquotes", "otc", iso)
        if sii_ok and otc_ok:
            d -= dt.timedelta(days=1)
            continue

        day_rows = 0
        mkts = ("sii", "otc") if d >= TPEX_EARLIEST_DATE else ("sii",)
        aborted = False
        for mkt in mkts:
            if (mkt == "sii" and sii_ok) or (mkt == "otc" and otc_ok):
                continue
            try:
                raw_rows = src.day("quotes", mkt, d)
            except (PublicDataError, Exception) as e:
                err_s = str(e)
                errors.append(f"{iso} {mkt}: {err_s}")
                aborted = True
                break
            mq = [
                {
                    "code": r["code"], "date": iso, "market": mkt,
                    "open": r.get("open"), "high": r.get("high"), "low": r.get("low"),
                    "close": r.get("close"), "volume": r.get("volume"), "src": r.get("src"),
                }
                for r in raw_rows
                if _is_stock_or_etf_code(r.get("code")) and r.get("close") is not None
            ]
            if mq:
                n = store.upsert("market_quotes", mq)
                store.mark("mquotes", mkt, iso, n)
                day_rows += n
        if aborted:
            break
        days_done += 1
        rows_written += day_rows
        if day_rows:
            log(f"[quotes_backfill] {iso}：寫入 {day_rows} 檔 OHLCV")
        d -= dt.timedelta(days=1)

    return {
        "target_earliest": target_min.isoformat(),
        "days_checked": days_done,
        "rows_written": rows_written,
        "stopped_at": d.isoformat(),
        "errors": errors,
    }


def backfill_chips_online(
    store: Store | None = None,
    *,
    earliest_date: str = "2015-01-01",
    kinds: tuple[str, ...] = CHIP_VALID_KINDS,
    max_days: int = 15,
    today: dt.date | None = None,
    src: MarketSource | None = None,
    calendar: TradingCalendar | None = None,
    log=print,
) -> dict[str, Any]:
    """向歷史年份（預設 2015-01-01，對齊 R4 支線 B 11 年籌碼閘門）斷點續傳全市場融資融券（margin）與三大法人（insti）。

    - 100% 免費官方公開端點（TWSE MI_MARGN／T86 ＋ TPEx margin／insti），完整保留歷史與已下市股（不按現行名單過濾，只排除 6 碼權證）。
    - 與日常 `update.py` 共用 `fetch_log` 鍵值（`margin*`、`insti*`），零重複抓取近 30 日；遇網路或契約錯誤立即中止且不誤標，下次從斷點無痛續傳。
    - 目標日距今不足 3 天且來源回空時絕不標記完成，避免交易所尚未公布被誤鎖。
    """
    store = store or Store()
    today = today or dt.date.today()
    src = src or MarketSource(today=today)
    target_min = dt.date.fromisoformat(earliest_date)
    clean_kinds = tuple(k for k in kinds if k in CHIP_VALID_KINDS)
    if not clean_kinds:
        raise ValueError(f"kinds 必須包含於 {CHIP_VALID_KINDS}，收到：{kinds}")

    cal = calendar if calendar is not None else TradingCalendar.from_store(store)

    # 預先彙整兩表已達標之 (kind, market, date)，讓既有資料不必重複連網
    existing_days: dict[tuple[str, str], set[str]] = {}
    thresholds = {
        ("margin", "sii"): 300,
        ("margin", "otc"): 200,
        ("insti", "sii"): 300,
        ("insti", "otc"): 150,
    }
    host_like = {"sii": "%twse.com.tw%", "otc": "%tpex.org.tw%"}
    for kind in clean_kinds:
        for mkt in ("sii", "otc"):
            min_n = thresholds[(kind, mkt)]
            existing_days[(kind, mkt)] = {
                str(r[0])
                for r in store.db.execute(
                    f"SELECT date FROM {kind} WHERE date >= ? AND src LIKE ? GROUP BY date HAVING COUNT(*) >= ?",
                    (target_min.isoformat(), host_like[mkt], min_n),
                )
            }

    days_done = 0
    rows_written: dict[str, int] = {k: 0 for k in clean_kinds}
    empty_days: list[str] = []
    errors: list[str] = []
    d = today
    while d >= target_min and days_done < max_days:
        official = cal.is_trading_day(d)
        is_trading = (d.weekday() < 5) if official is None else official
        if not is_trading:
            d -= dt.timedelta(days=1)
            continue
        iso = d.isoformat()
        pending_pairs: list[tuple[str, str]] = []
        for kind in clean_kinds:
            for mkt in ("sii", "otc"):
                if store.fetched(f"{kind}*", mkt, iso):
                    continue
                if iso in existing_days[(kind, mkt)]:
                    store.mark(f"{kind}*", mkt, iso, thresholds[(kind, mkt)])
                    continue
                pending_pairs.append((kind, mkt))
        if not pending_pairs:
            d -= dt.timedelta(days=1)
            continue

        aborted = False
        day_total = 0
        for kind, mkt in pending_pairs:
            try:
                raw_rows = src.day(kind, mkt, d)
            except (PublicDataError, ValueError, KeyError, OSError) as e:
                errors.append(f"{iso} {kind} {mkt}: {e}")
                aborted = True
                break
            clean = [r for r in raw_rows if _is_stock_or_etf_code(r.get("code"))]
            if clean:
                n = store.upsert(kind, clean)
                store.mark(f"{kind}*", mkt, iso, n)
                rows_written[kind] += n
                day_total += n
            else:
                empty_days.append(f"{iso}:{kind}:{mkt}")
                # 僅針對已過定案期（>= 3 天前）且官方日曆尚未涵蓋該月（退回 weekday 猜測、可能撞上國定假日）之空回應記 0 筆，
                # 防止平日國定假日每次重打耗掉 max_days，同時絕不誤鎖近期未公布日或日曆確認開市卻回空之日期
                if (today - d).days >= 3 and official is None:
                    store.mark(f"{kind}*", mkt, iso, 0)
        if aborted:
            break
        days_done += 1
        if day_total:
            log(f"[chips_backfill] {iso}：寫入 {day_total} 筆籌碼（{', '.join(clean_kinds)}）")
        d -= dt.timedelta(days=1)

    return {
        "target_earliest": target_min.isoformat(),
        "kinds": list(clean_kinds),
        "days_checked": days_done,
        "rows_written": rows_written,
        "total_rows_written": sum(rows_written.values()),
        "empty_days": empty_days[:50],
        "stopped_at": d.isoformat(),
        "errors": errors,
    }


def repair_missing_ohl_online(
    store: Store | None = None,
    *,
    since_date: str = "2026-11-25",
    max_days: int = 30,
    today: dt.date | None = None,
    src: MarketSource | None = None,
    log=print,
) -> dict[str, Any]:
    """補回 `market_quotes` 中普通股 `open / high / low` 遭抹空為 NULL 之交易日。"""
    store = store or Store()
    today = today or dt.date.today()
    src = src or MarketSource(today=today)
    targets = [
        (str(r[0]), str(r[1]))
        for r in store.db.execute(
            """
            SELECT date, market
            FROM market_quotes
            WHERE date >= ? AND length(code) = 4 AND code NOT LIKE '0%' AND open IS NULL
            GROUP BY date, market
            HAVING COUNT(*) >= 10
            ORDER BY date ASC, market ASC
            """,
            (since_date,),
        ).fetchall()
    ]
    repaired_days: list[str] = []
    rows_written = 0
    errors: list[str] = []
    for iso, mkt in targets[: max(1, int(max_days) * 2)]:
        if mkt not in ("sii", "otc"):
            continue
        try:
            raw_rows = src.day("quotes", mkt, dt.date.fromisoformat(iso))
        except (PublicDataError, OSError, ValueError, KeyError) as e:
            errors.append(f"{iso} {mkt}: {e}")
            continue
        mq = [
            {
                "code": r["code"],
                "date": iso,
                "market": mkt,
                "open": r.get("open"),
                "high": r.get("high"),
                "low": r.get("low"),
                "close": r.get("close"),
                "volume": r.get("volume"),
                "src": r.get("src"),
            }
            for r in raw_rows
            if _is_stock_or_etf_code(r.get("code")) and r.get("close") is not None
        ]
        if mq:
            n = store.upsert("market_quotes", mq)
            rows_written += n
            repaired_days.append(f"{iso}:{mkt}")
            log(f"[ohl_repair] {iso} {mkt.upper()}：補寫 {n} 檔完整 OHLCV")
    remaining_nulls = int(
        store.db.execute(
            "SELECT COUNT(*) FROM market_quotes WHERE date >= ? AND length(code) = 4 AND code NOT LIKE '0%' AND open IS NULL",
            (since_date,),
        ).fetchone()[0]
    )
    return {
        "since_date": since_date,
        "targets_found": len(targets),
        "repaired": repaired_days,
        "rows_written": rows_written,
        "remaining_null_open_rows": remaining_nulls,
        "errors": errors,
    }


def backfill_corp_adj_online(
    store: Store | None = None,
    *,
    first_year: int = ADJ_HIST_FIRST_YEAR,
    today: dt.date | None = None,
    src: MarketSource | None = None,
    log=print,
) -> dict[str, Any]:
    """補齊 crash.py 尚未涵蓋年份（2004～2006）的上市官方除權息係數，讓回補到 2004 年的日 K 能正確還原。

    減資恢復買賣表 TWSE 自 2011 年起才有結構化資料，更早的減資事件無法自動還原（由 data_integrity 極端跳價掃描揭露）。
    每年一個請求，完成後記入 fetch_log，可重複執行。
    """
    store = store or Store()
    today = today or dt.date.today()
    src = src or MarketSource(today=today)
    written = 0
    fetched_years: list[str] = []
    errors: list[str] = []
    for year in range(int(first_year), ADJ_COVERED_FROM_YEAR):
        key = str(year)
        if store.fetched("adj_hist", "sii", key):
            continue
        try:
            rows = src.exright_range("sii", dt.date(year, 1, 1), dt.date(year, 12, 31))
        except Exception as e:  # noqa: BLE001
            errors.append(f"sii exright {year}: {e}")
            break
        clean = [r for r in rows if _is_stock_or_etf_code(r.get("code")) and plausible_adj_factor(r.get("factor"))]
        n = store.upsert("crash_adj", clean) if clean else 0
        store.mark("adj_hist", "sii", key, n)
        written += n
        fetched_years.append(key)
        log(f"[adj_backfill] 上市 {year} 年官方除權息：寫入 {n} 筆")
    return {"fetched_years": fetched_years, "rows_written": written, "errors": errors}


def backfill_revenue_online(
    store: Store | None = None,
    *,
    earliest_ym: str = "2005-01",
    max_requests: int = 20,
    today: dt.date | None = None,
    pd: PublicData | None = None,
    log=print,
) -> dict[str, Any]:
    """往最早公開年月（支援跨 2013 IFRSs 分界回溯至 2001/2005）分段續傳全市場月營收。"""
    from .fundamentals import sync_market_revenue_history
    today = today or dt.date.today()
    y0, m0 = (int(x) for x in earliest_ym.split("-")[:2])
    total_months = max(12, (today.year - y0) * 12 + (today.month - m0))
    return sync_market_revenue_history(
        store,
        months=total_months,
        today=today,
        pd=pd,
        max_requests=max_requests,
        log=log,
    )


def backfill_filing_dates_online(
    store: Store | None = None,
    *,
    years: int = 14,
    max_requests: int = 40,
    all_market: bool = False,
    today: dt.date | None = None,
    pd: PublicData | None = None,
    log=print,
) -> dict[str, Any]:
    """批次續傳 TWSE 電子書實際財報上傳日（預設優先補齊供應鏈＋觀察池，all_market=True 擴及全市場 1,986 檔）。"""
    from .fundamentals import sync_fin_filing_dates
    store = store or Store()
    if all_market:
        raw_codes = [r[0] for r in store.db.execute("SELECT DISTINCT code FROM fin_market ORDER BY code")]
    else:
        from .peers import load_supply_chains
        chains = load_supply_chains()
        chain_codes = {
            str(m.get("code") or "").strip()
            for ch in chains.values()
            for m in ch.get("members", [])
            if m.get("code")
        }
        top_mkt_codes = {
            r[0]
            for r in store.db.execute(
                "SELECT code FROM fin_market WHERE date=(SELECT MAX(date) FROM fin_market) ORDER BY COALESCE(revenue_q, 0) DESC LIMIT 80"
            )
        }
        raw_codes = sorted(chain_codes | top_mkt_codes)
    codes = [c for c in raw_codes if len(str(c)) == 4 and str(c).isdigit() and not str(c).startswith("00")]
    return sync_fin_filing_dates(
        store,
        codes=codes,
        years=years,
        today=today,
        pd=pd,
        max_requests=max_requests,
        log=log,
    )


def compute_consensus_revision_radar(
    store: Store | None = None,
    *,
    top_n: int = 25,
) -> dict[str, Any]:
    """計算優分析法人共識 EPS／預估成長率修正軌跡雷達與導航員細產業共振排行（僅限本機 TIER_UA_DATA）。"""
    store = store or Store(readonly=True)
    tables = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "ua_consensus_history" not in tables:
        return tag_record({"ready": False, "reason": "ua_consensus_history 尚未建立"}, TIER_UA_DATA)

    rows = [
        dict(r)
        for r in store.db.execute(
            "SELECT * FROM ua_consensus_history ORDER BY code ASC, source_kind ASC, asof ASC"
        )
    ]
    if not rows:
        return tag_record({"ready": False, "snapshot_dates": [], "revisions": [], "industry_breadth": []}, TIER_UA_DATA)

    snap_dates = sorted({str(r["asof"]) for r in rows if r.get("asof")})
    # 過期過濾：最新一筆快照距全體最新快照超過 RADAR_STALE_DAYS 天的個股，修正訊號與產業廣度都不納入（舊消息不當新訊號）
    try:
        stale_cut = (dt.date.fromisoformat(snap_dates[-1][:10]) - dt.timedelta(days=RADAR_STALE_DAYS)).isoformat()
    except (IndexError, ValueError):
        stale_cut = "0000-00-00"
    by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    latest_by_code: dict[str, dict[str, Any]] = {}
    for r in rows:
        by_key.setdefault((r["code"], r["source_kind"]), []).append(r)
        # 優先取包含細產業與訂單能見度的 market_table，並合併單股精確 EPS
        prev = latest_by_code.get(r["code"])
        if prev is None or str(r["asof"]) >= str(prev["asof"]):
            merged = dict(prev or {})
            for k, v in r.items():
                if v is not None and v != "":
                    merged[k] = v
            latest_by_code[r["code"]] = merged

    def _eps_by_target_year(row: dict[str, Any]) -> dict[str, float]:
        out_y: dict[str, float] = {}
        base_y = int(str(row["asof"])[:4]) if str(row.get("asof") or "")[:4].isdigit() else 0
        cy = str(row.get("curr_year") or (base_y if base_y else ""))
        ny = str(row.get("next_year") or (base_y + 1 if base_y else ""))
        if cy and row.get("eps_curr_y") is not None:
            out_y[cy] = float(row["eps_curr_y"])
        if ny and ny != cy and row.get("eps_next_y") is not None:
            out_y[ny] = float(row["eps_next_y"])
        return out_y

    revisions: list[dict[str, Any]] = []
    for (code, skind), seq in by_key.items():
        if len(seq) < 2:
            continue
        first_r, prev_r, cur_r = seq[0], seq[-2], seq[-1]
        if prev_r["asof"] == cur_r["asof"] or str(cur_r["asof"]) < stale_cut:
            continue
        prev_ymap = _eps_by_target_year(prev_r)
        cur_ymap = _eps_by_target_year(cur_r)
        shared_years = sorted((set(prev_ymap) & set(cur_ymap)), reverse=True)
        eps_chg_pct = None
        eps_diff = None
        signal_kind = None
        for sy in shared_years:
            pv, cv = prev_ymap[sy], cur_ymap[sy]
            if pv >= 0.2:
                eps_chg_pct = round((cv / pv - 1.0) * 100.0, 2)
                signal_kind = "eps_pct"
                break
            elif abs(cv - pv) > 1e-4:
                eps_diff = round(cv - pv, 3)
                signal_kind = "turnaround" if (pv <= 0 and cv > 0) else "eps_diff"
                break

        cagr_delta_pp = None
        # 3 年 CAGR 的起訖年會隨快照年度移動，只比較同一年度內的兩期快照，避免跨距不同的數字相減
        same_cagr_base = str(cur_r["asof"])[:4] == str(prev_r["asof"])[:4]
        if same_cagr_base and cur_r.get("cagr_3y_pct") is not None and prev_r.get("cagr_3y_pct") is not None:
            cagr_delta_pp = round(float(cur_r["cagr_3y_pct"]) - float(prev_r["cagr_3y_pct"]), 2)
        g_next_delta_pp = None
        same_next_yr = (
            cur_r.get("next_year")
            and prev_r.get("next_year")
            and str(cur_r["next_year"]) == str(prev_r["next_year"])
        ) or (str(cur_r["asof"])[:4] == str(prev_r["asof"])[:4])
        if same_next_yr and cur_r.get("g_next_pct") is not None and prev_r.get("g_next_pct") is not None:
            g_next_delta_pp = round(float(cur_r["g_next_pct"]) - float(prev_r["g_next_pct"]), 2)

        if eps_chg_pct is not None:
            signal_val = eps_chg_pct
            unit_tier = 0
        elif eps_diff is not None:
            signal_val = eps_diff
            unit_tier = 1
        elif cagr_delta_pp is not None:
            signal_val = cagr_delta_pp
            signal_kind = "cagr_pp"
            unit_tier = 2
        elif g_next_delta_pp is not None:
            signal_val = g_next_delta_pp
            signal_kind = "g_next_pp"
            unit_tier = 2
        else:
            continue
        meta_latest = latest_by_code.get(code) or cur_r
        revisions.append(tag_record({
            "code": code,
            "name": meta_latest.get("name") or cur_r.get("name") or "",
            "sub_industry": meta_latest.get("sub_industry"),
            "source_kind": skind,
            "signal_kind": signal_kind,
            "unit_tier": unit_tier,
            "from_asof": prev_r["asof"],
            "to_asof": cur_r["asof"],
            "first_asof": first_r["asof"],
            "snapshots_count": len(seq),
            "eps_curr_y": cur_r.get("eps_curr_y"),
            "eps_next_y": cur_r.get("eps_next_y"),
            "eps_chg_pct": eps_chg_pct,
            "eps_diff": eps_diff,
            "g_next_pct": cur_r.get("g_next_pct"),
            "g_next_delta_pp": g_next_delta_pp,
            "cagr_3y_pct": cur_r.get("cagr_3y_pct"),
            "cagr_delta_pp": cagr_delta_pp,
            "direction": "up" if signal_val > 0.05 else ("down" if signal_val < -0.05 else "flat"),
            "signal_score": round(float(signal_val), 2),
        }, TIER_UA_DATA))

    up_list = sorted(
        [r for r in revisions if r["direction"] == "up"],
        key=lambda x: (x["unit_tier"], -x["signal_score"], x["code"]),
    )[:top_n]
    down_list = sorted(
        [r for r in revisions if r["direction"] == "down"],
        key=lambda x: (x["unit_tier"], x["signal_score"], x["code"]),
    )[:top_n]

    # 導航員細產業橫斷面預估成長廣度（即使只有 1 期整表也能立即產出細產業共識強弱排行！）
    ind_agg: dict[str, list[dict[str, Any]]] = {}
    for code, rec in latest_by_code.items():
        sub = rec.get("sub_industry")
        if not sub or str(rec.get("asof") or "") < stale_cut:
            continue
        ind_agg.setdefault(str(sub), []).append(rec)

    ind_rows: list[dict[str, Any]] = []
    for sub, items in ind_agg.items():
        if len(items) < 3:
            continue
        cagrs = [float(x["cagr_3y_pct"]) for x in items if x.get("cagr_3y_pct") is not None]
        g_nxts = [float(x["g_next_pct"]) for x in items if x.get("g_next_pct") is not None]
        cl_ups = [x for x in items if (x.get("cl_qoq_pct") or 0) > 10.0]
        def _g_metric(rec: dict[str, Any], default: float) -> float:
            c = rec.get("cagr_3y_pct")
            if c is not None:
                return float(c)
            gn = rec.get("g_next_pct")
            return float(gn) if gn is not None else default

        high_g = [x for x in items if _g_metric(x, 0.0) >= 20.0]
        avg_cagr = round(sum(cagrs) / len(cagrs), 1) if cagrs else None
        avg_gn = round(sum(g_nxts) / len(g_nxts), 1) if g_nxts else None
        ind_rows.append(tag_record({
            "sub_industry": sub,
            "stock_count": len(items),
            "high_growth_20_count": len(high_g),
            "high_growth_share_pct": round(len(high_g) / len(items) * 100.0, 1),
            "avg_cagr_3y_pct": avg_cagr,
            "avg_g_next_pct": avg_gn,
            "cl_expanding_count": len(cl_ups),
            "leaders": [f"{x['code']}{x.get('name') or ''}" for x in sorted(items, key=lambda z: -_g_metric(z, -999.0))[:4]],
        }, TIER_UA_DATA))

    ind_rows.sort(key=lambda x: (-(x["avg_cagr_3y_pct"] if x["avg_cagr_3y_pct"] is not None else -999), -x["high_growth_share_pct"]))

    return tag_record({
        "ready": True,
        "snapshot_dates": snap_dates,
        "total_tracked_codes": len(latest_by_code),
        "multi_period_compared_count": len(revisions),
        "upgrades": up_list,
        "downgrades": down_list,
        "industry_breadth": ind_rows[:top_n],
        "stale_cutoff_asof": stale_cut,
        "note": f"只納入 {stale_cut} 之後仍有更新的個股。本機限定優分析共識修正軌跡與導航員細產業景氣排行（每次 02:30 排程與單股同步自動累積時序，對外分享自動剝除）。",
    }, TIER_UA_DATA)


def get_history_coverage_status(store: Store | None = None) -> dict[str, Any]:
    """回傳核心歷史資料海各維度之目前深度統計。"""
    store = store or Store(readonly=True)
    cur = store.db.cursor()
    out: dict[str, Any] = {}
    specs = (
        ("market_quotes", "date", "code"),
        ("revenue", "date", "code"),
        ("fin_market", "date", "code"),
        ("fin_filing_dates", "date", "code"),
        ("crash_adj", "date", "code"),
        ("fin_detail", "date", "code"),
        ("margin", "date", "code"),
        ("insti", "date", "code"),
        ("ua_consensus_history", "asof", "code"),
    )
    existing = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for tbl, dcol, ccol in specs:
        if tbl not in existing:
            out[tbl] = {"rows": 0, "codes": 0, "periods": 0, "min": None, "max": None}
            continue
        cnt, codes, periods, mn, mx = cur.execute(
            f"SELECT COUNT(*), COUNT(DISTINCT {ccol}), COUNT(DISTINCT {dcol}), MIN({dcol}), MAX({dcol}) FROM {tbl}"
        ).fetchone()
        out[tbl] = {"rows": cnt, "codes": codes, "periods": periods, "min": mn, "max": mx}

    # R4 支線 B 籌碼覆蓋閘門進度（目標：2015-01-01 起 >= 2,700 日、雙市合計 >= 1,400 檔、缺日率 < 1%）
    gate_from = CHIP_EARLIEST_DATE.isoformat()
    cal_days = 0
    if "market_quotes" in existing:
        cal_days = int(
            cur.execute(
                "SELECT COUNT(DISTINCT date) FROM market_quotes WHERE market='sii' AND date >= ?",
                (gate_from,),
            ).fetchone()[0]
        )
    m_days = (
        int(cur.execute("SELECT COUNT(DISTINCT date) FROM margin WHERE date >= ?", (gate_from,)).fetchone()[0])
        if "margin" in existing else 0
    )
    i_days = (
        int(cur.execute("SELECT COUNT(DISTINCT date) FROM insti WHERE date >= ?", (gate_from,)).fetchone()[0])
        if "insti" in existing else 0
    )
    denom = max(cal_days, CHIP_GATE_MIN_DAYS)
    m_miss = round(max(0.0, (1.0 - m_days / denom) * 100.0), 2) if denom > 0 else 100.0
    i_miss = round(max(0.0, (1.0 - i_days / denom) * 100.0), 2) if denom > 0 else 100.0
    out["r4_b_chip_gate"] = {
        "target_from": gate_from,
        "min_days": CHIP_GATE_MIN_DAYS,
        "calendar_days_since_2015": cal_days,
        "margin_days_since_2015": m_days,
        "insti_days_since_2015": i_days,
        "margin_missing_pct": m_miss,
        "insti_missing_pct": i_miss,
        "passed": bool(
            m_days >= CHIP_GATE_MIN_DAYS
            and i_days >= CHIP_GATE_MIN_DAYS
            and m_miss < CHIP_GATE_MAX_MISSING_PCT
            and i_miss < CHIP_GATE_MAX_MISSING_PCT
        ),
    }
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="UAnalyze 6.0 全歷史無限期回補與共識軌跡引擎")
    ap.add_argument("--status", action="store_true", help="查看目前歷史資料海覆蓋深度")
    ap.add_argument("--hydrate-local", action="store_true", help="從本機官方歷史分片庫高速融合 13+ 年日 K 與 15 年月營收")
    ap.add_argument("--backfill-adj", action="store_true", help="補齊 2004～2006 上市官方除權息還原係數（每年 1 次請求）")
    ap.add_argument("--backfill-quotes", action="store_true", help="向更早年份（2004/2007）線上斷點續傳全市場日 OHLCV")
    ap.add_argument("--backfill-chips", action="store_true", help="向歷史年份（預設 2015-01-01）線上斷點續傳全市場融資融券與三大法人（R4 支線 B 前置）")
    ap.add_argument("--chip-kinds", default="margin,insti", help="搭配 --backfill-chips 指定籌碼類別（逗號分隔：margin,insti）")
    ap.add_argument("--repair-missing-ohl", action="store_true", help="補回 market_quotes 普通股 open/high/low 缺漏交易日")
    ap.add_argument("--since-date", default="2026-11-25", help="搭配 --repair-missing-ohl 掃描起始日（預設 2026-11-25）")
    ap.add_argument("--earliest-date", default=None, help="線上回補最早目標日（--backfill-quotes 預設 2004-02-11；--backfill-chips 預設 2015-01-01）")
    ap.add_argument("--max-days", type=int, default=15, help="單次線上日行情最多回補幾個交易日")
    ap.add_argument("--calendar-max-requests", type=int, default=40,
                    help="回補日行情前，官方交易日曆單次最多補抓幾個月（快取命中不計）")
    ap.add_argument("--backfill-revenue", action="store_true", help="向更早年份（2005-01）線上斷點續傳全市場月營收")
    ap.add_argument("--earliest-ym", default="2005-01", help="月營收最早回溯目標年月（預設 2005-01）")
    ap.add_argument("--backfill-filing-dates", action="store_true", help="批次續傳 TWSE 電子書實際財報上傳日")
    ap.add_argument("--all-market", action="store_true", help="財報上傳日擴及全市場 1,986 檔（預設優先供應鏈＋持股池）")
    ap.add_argument("--max-requests", type=int, default=40, help="單次線上請求上限（防限流，可隨時續跑）")
    ap.add_argument("--revision-radar", action="store_true", help="輸出優分析法人共識修正軌跡與導航員細產業共振排行")
    args = ap.parse_args(argv)

    st = Store()

    def _emit(res: dict[str, Any]) -> int:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        # 有抓取錯誤時回傳 2，讓排程日誌與工作排程器看得出這一批有失敗（用完單次請求額度的 stopped_early 屬正常分批，不算失敗）
        return 2 if res.get("errors") else 0

    if args.backfill_adj:
        return _emit(backfill_corp_adj_online(st))
    if args.hydrate_local:
        res = hydrate_local_archives(st)
        print(json.dumps(res["status"], ensure_ascii=False, indent=2))
        return 0
    if args.repair_missing_ohl:
        return _emit(repair_missing_ohl_online(st, since_date=args.since_date, max_days=args.max_days))
    if args.backfill_quotes:
        # 先補官方交易日曆（含週六補行交易日；每月 1 次請求、走同一套限流與快取，補齊後每晚只多 1～2 次）
        cal_res = sync_trading_calendar(st, max_requests=args.calendar_max_requests)
        res = backfill_quotes_online(
            st,
            earliest_date=args.earliest_date or TWSE_EARLIEST_DATE.isoformat(),
            max_days=args.max_days,
        )
        res["calendar"] = {k: cal_res[k] for k in ("months_saved", "requests", "errors")}
        res["errors"] = [f"calendar {e}" for e in cal_res["errors"]] + list(res["errors"])
        return _emit(res)
    if args.backfill_chips:
        cal_res = sync_trading_calendar(st, max_requests=args.calendar_max_requests)
        kinds = tuple(k.strip() for k in str(args.chip_kinds or "").split(",") if k.strip())
        res = backfill_chips_online(
            st,
            earliest_date=args.earliest_date or CHIP_EARLIEST_DATE.isoformat(),
            kinds=kinds,
            max_days=args.max_days,
        )
        res["calendar"] = {k: cal_res[k] for k in ("months_saved", "requests", "errors")}
        res["errors"] = [f"calendar {e}" for e in cal_res["errors"]] + list(res["errors"])
        return _emit(res)
    if args.backfill_revenue:
        return _emit(backfill_revenue_online(st, earliest_ym=args.earliest_ym, max_requests=args.max_requests))
    if args.backfill_filing_dates:
        return _emit(backfill_filing_dates_online(st, max_requests=args.max_requests, all_market=args.all_market))
    if args.revision_radar:
        res = compute_consensus_revision_radar(st)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(get_history_coverage_status(st), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
