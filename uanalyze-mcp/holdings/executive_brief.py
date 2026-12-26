"""單檔白話簡報。只投影公開表，絕不開啟私人卡、共識、遠端或預測模型。"""
from __future__ import annotations

import datetime as dt
import sqlite3
from contextlib import closing

from .ontology import FINANCIAL_IND_SET
from .stock_brief import _f
from .store import DEFAULT_DB, Store
from .trading_calendar import TradingCalendar
from .update import _is_stock_or_etf_code

DISCLAIMER = "僅整理公開資料，不構成投資建議。"
TAIPEI_TZ = dt.timezone(dt.timedelta(hours=8))
SCHEDULE_READY_TIME = dt.time(18, 30)
MAX_UNCONFIRMED_LAG_DAYS = 7


def _result(status, lines, **fields):
    return {"status": status, "text": "\n".join([*lines, DISCLAIMER]), **fields}


def expected_latest_trading_day(
    cal: TradingCalendar, now: dt.datetime, *, lookback_days: int = 45
) -> tuple[dt.date | None, list[dt.date], dt.date]:
    """依平日 18:30 盤後排程，算出此時最新已確認應到的交易日與中介未確認平日。"""
    cutoff = now.date() if now.time() >= SCHEDULE_READY_TIME else now.date() - dt.timedelta(days=1)
    unconfirmed: list[dt.date] = []
    expected: dt.date | None = None
    for i in range(lookback_days):
        d = cutoff - dt.timedelta(days=i)
        official = cal.is_trading_day(d)
        if official is True:
            expected = d
            break
        if official is False:
            continue
        if d.weekday() < 5:
            unconfirmed.append(d)
    return expected, sorted(unconfirmed), cutoff


def _delisted_date(store: Store, code: str, today: dt.date, observed: dt.date) -> str | None:
    try:
        row = store.db.execute(
            "SELECT MAX(event_date) FROM corporate_events "
            "WHERE code=? AND event_type='delisted' AND event_date<=?",
            (code, today.isoformat()),
        ).fetchone()
    except sqlite3.Error:
        return None
    d = row[0] if row else None
    return str(d) if d and str(d) >= observed.isoformat() else None


def latest_close(store, code):
    """只讀個股自己的未還原收盤，不能拿分割還原價或其他股票的日期補值。"""
    rows = store.series("market_quotes", code, 1)
    if not rows or (_f(rows[0]["close"]) or 0) <= 0 or not rows[0]["date"]:
        return None
    row = rows[0]
    try:
        day = dt.date.fromisoformat(row["date"])
    except (TypeError, ValueError):
        return None
    return {"date": day.isoformat(), "close": float(row["close"])}


def _company_lines(store, code, day, today, missing):
    from .workbench import (
        _eval_monthly_revenue_freshness,
        _eval_quarterly_fin_freshness,
    )

    lines = []
    fin = next(iter(store.series("fin_market", code, 1)), {})
    rev = next(iter(store.series("revenue", code, 1)), {})
    month, yoy = rev.get("date"), _f(rev.get("yoy"))
    if (yoy is None or not month or len(month) != 7 or not month[-2:].isdigit()
            or not 1 <= int(month[-2:]) <= 12
            or _eval_monthly_revenue_freshness(month, today)["status"] != "pass"
            or month >= today.isoformat()[:7]):
        missing.append(f"月營收年增率（{month or '無日期'}）")
    else:
        change = f"{'多' if yoy > 0 else '少'} {abs(yoy):.2f}%" if yoy else "持平"
        financial = rev.get("industry") in FINANCIAL_IND_SET or fin.get("sector_type") in ("fh", "bank", "ins", "sec")
        note = ("金融業的收入包含利息等項目，營收變動不等於獲利變動。" if financial
                else "營收是生意做了多少，還沒扣成本。")
        lines.append(f"{month} 營收比去年同月{change}。{note}")

    quarter, eps = fin.get("date"), _f(fin.get("eps_ytd"))
    if (eps is None or _eval_quarterly_fin_freshness(quarter, today)["status"] != "pass"
            or quarter >= f"{today.year}Q{(today.month-1)//3+1}"):
        missing.append(f"累計每股盈餘（{quarter or '無日期'}）")
    else:
        profit = f"{'賺' if eps > 0 else '虧'} {abs(eps):.2f} 元" if eps else "損益兩平"
        lines.append(f"{quarter[:4]} 年 1 至 {int(quarter[-1])*3} 月，平均每股{profit}。")

    per = next(iter(store.series("per", code, 1)), {})
    pe = _f(per.get("pe"))
    if per.get("date") != day:
        missing.append(f"可用本益比（{per.get('date') or '無日期'}）")
    elif pe is None or pe <= 0:
        missing.append(f"{day} 沒有可用的本益比，不能用它判斷股價高低")
    else:
        lines.append(f"{day} 股價是近四季每股獲利的 {pe:,.2f} 倍，這個倍數叫本益比。"
                     "獲利很少時，倍數會被放大。")
    return lines


def build_executive_brief(store: Store, query: str, *, today=None, now=None, calendar=None) -> dict:
    real_now = dt.datetime.now(TAIPEI_TZ)
    if now is not None:
        now = now.replace(tzinfo=TAIPEI_TZ) if now.tzinfo is None else now.astimezone(TAIPEI_TZ)
        today = today or now.date()
    elif today is not None:
        now = real_now if today == real_now.date() else dt.datetime.combine(today, dt.time(23, 59), tzinfo=TAIPEI_TZ)
    else:
        now = real_now
        today = now.date()
    query = str(query or "").strip()
    if not query or len(query) > 40:
        return _result("invalid", ["請輸入一個股票或 ETF 代號，也可以輸入完整名稱。"])
    # 不做前綴／模糊猜測。數字打錯時尤其不能改查另一檔。
    column = "code" if query.isascii() and query.isalnum() else "name"
    if column == "code":
        query = query.upper()
    matches = [r for r in store.db.execute(
        f"SELECT code,name,market FROM names WHERE {column}=? AND market IN ('sii','otc')", (query,))
        if _is_stock_or_etf_code(r["code"])]
    if not matches:
        if not store.db.execute("SELECT 1 FROM names LIMIT 1").fetchone():
            return _result("missing", ["本機沒有證券名單，無法核對代號，不作判斷。"])
        label = f"（{query}）" if column == "code" else ""
        return _result("unknown", [f"查無此股{label}。請核對上市、上櫃股票或 ETF 的代號或完整名稱。"])
    if len(matches) != 1:
        return _result("ambiguous", ["名稱對應多檔證券，請改用代號。"])
    code, name, market = matches[0]
    etf = code.startswith("00")
    bond = etf and (code.endswith("B") or "債" in (name or ""))
    kind = "債券 ETF" if bond else "ETF" if etf else "股票"
    fields = {"code": code, "kind": kind, "as_of": None}
    title = f"{code} {name or '名稱未收錄'}（{kind}）"
    quote = latest_close(store, code)
    if not quote:
        return _result("missing", [title, "缺少有效收盤價及對應日期，不作判斷。"], **fields)
    day = fields["as_of"] = quote["date"]
    observed = dt.date.fromisoformat(day)
    if observed > today:
        return _result("missing", [title, f"行情日期 {day} 晚於查詢日，不作判斷。"], **fields)
    source = "證交所" if market == "sii" else "櫃買中心"
    lines = [title, f"{day} {source}收盤 {quote['close']:,.2f} 元。這是收盤紀錄，並非即時報價。"]
    delisted = _delisted_date(store, code, today, observed)
    if delisted:
        return _result("stale", [*lines, f"交易所公告已於 {delisted} 終止上市，不再有最新行情，不作判斷。"], **fields)

    newer_row = store.db.execute(
        "SELECT MAX(date) FROM market_quotes WHERE date>? AND date<=?",
        (day, today.isoformat()),
    ).fetchone()
    newer = newer_row[0] if newer_row else None
    if newer:
        return _result(
            "stale",
            [*lines, f"全市場行情已更新至 {newer}，這檔股票可能暫停交易、已下市或漏更新，不作判斷。"],
            **fields,
        )

    cal = calendar or TradingCalendar.from_store(store)
    expected, unconfirmed, _cutoff = expected_latest_trading_day(cal, now)
    unconfirmed_after = [d for d in unconfirmed if d > observed]
    lag = (today - observed).days
    if expected is not None and observed < expected:
        return _result(
            "stale",
            [*lines, f"最近已確認交易日為 {expected.isoformat()}，這份行情已過期，不作判斷。"],
            **fields,
        )
    if unconfirmed_after and (lag > MAX_UNCONFIRMED_LAG_DAYS or len(unconfirmed_after) > 5):
        return _result("stale", [*lines, "行情可能已過期，無法確認最近交易日，不作判斷。"], **fields)
    if unconfirmed_after:
        dates_label = "、".join(d.isoformat() for d in unconfirmed_after)
        lines.append(f"交易日曆尚未確認 {dates_label} 是否開市，這份資料可能不是最新。")

    missing = [] if name else ["證券名稱"]
    if etf:
        lines.append("這檔基金持有一籃子債券。市場利率上升時，債券價格通常會下跌。" if bond else
                     "這是一籃子資產組成的基金。要了解它的表現，可對照追蹤指數和基金費用。")
    else:
        lines.extend(_company_lines(store, code, day, today, missing))

    flow = next(iter(store.series("insti", code, 1)), {})
    total = _f(flow.get("total"))
    if flow.get("date") != day or total is None:
        missing.append(f"同日法人資料（{flow.get('date') or '無日期'}）")
    else:
        unit = "個受益權單位" if etf else "股"
        diff = f"{'多買' if total > 0 else '多賣'} {abs(total)*1000:,.0f} {unit}" if total else "買賣相抵為零"
        lines.append(f"{day} 外資、投信和自營商合計{diff}。這只反映當天的交易。")
    if missing:
        lines.insert(1, "資料缺漏或過期，不作判斷。以下資料無法確認。\n" + "、".join(missing) + "。")
    status = "partial" if missing else ("unverified" if unconfirmed_after else "ok")
    return _result(status, lines, **fields)


def read_brief(query, db_path=DEFAULT_DB, *, now=None):
    try:
        store = Store(db_path, readonly=True)
        with closing(store.db) as db:
            # 使用一致的讀取快照，避免更新中混用兩個版本。
            db.execute("BEGIN")
            return build_executive_brief(store, query, now=now)
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return _result("unavailable", ["本機公開資料無法讀取或格式異常，不作判斷。"])
