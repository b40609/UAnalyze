"""台股官方交易日曆：證交所「每日市場成交資訊」（FMTQIK）逐月列出當月每一個交易日，含週六補行交易日。

為什麼需要：日行情回補與每日更新原本用「週一到週五」當交易日，漏掉週六補行交易日
（例如 2012-02-04、2012-03-03、2012-12-22、2013-02-23、2013-09-14、2018-03-31）。
缺一天會讓那天的報酬併進下一個交易日，漲跌停、停損與追繳日都差一天。

來源與限流
- 網址：https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date=YYYYMM01&response=json（一次一個月）。
- 走 public_data.PublicHttp 的白名單、同主機節流（www.twse.com.tw 3 秒一次）與本機快取；
  和 regime.py 讀成交金額用的是同一個網址，共用快取，不重複請求。
- 上櫃與上市同一套交易日曆（2012-02-04、2018-03-31 兩個週六已用櫃買指數月表核對過，上櫃同樣開市）。

存放（market.db）
- trading_calendar：每個交易日一列（date、weekday、src 來源網址、fetched_at 抓取時間）。
- trading_calendar_months：每個已抓月份一列（ym、n_days、src、fetched_at）。
  某天「不在日曆裡」只有在該月是那天之後才抓的，才算確定休市；否則當作「不知道」（None），由呼叫端退回週一到週五的舊判斷。

用法（於 uanalyze-mcp/ 執行）：
  python -X utf8 -m holdings.trading_calendar --sync --max-requests 40
  python -X utf8 -m holdings.trading_calendar --status
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from typing import Any

from .sources import TWSE, MarketSource, parse_twse_fmtqik, ymd
from .store import Store

# FMTQIK 最早可查到 2004 年以前；日行情（MI_INDEX）上市最早 2004-02-11，日曆從 2004-01 起就夠用
CALENDAR_FIRST_MONTH = "2004-01"


def fmtqik_url(month_first: dt.date) -> str:
    return f"{TWSE}/afterTrading/FMTQIK?date={ymd(month_first)}&response=json"


def _month_first(ym: str) -> dt.date:
    y, m = ym.split("-")
    return dt.date(int(y), int(m), 1)


def _next_month(d: dt.date) -> dt.date:
    return (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1)


def _months_desc(first_ym: str, last: dt.date) -> list[dt.date]:
    out: list[dt.date] = []
    cur = last.replace(day=1)
    stop = _month_first(first_ym)
    while cur >= stop:
        out.append(cur)
        cur = (cur - dt.timedelta(days=1)).replace(day=1)
    return out


def ensure_tables(store: Store) -> None:
    store.db.execute("CREATE TABLE IF NOT EXISTS trading_calendar "
                     "(date TEXT PRIMARY KEY, weekday INTEGER, src TEXT, fetched_at TEXT)")
    store.db.execute("CREATE TABLE IF NOT EXISTS trading_calendar_months "
                     "(ym TEXT PRIMARY KEY, n_days INTEGER, src TEXT, fetched_at TEXT)")
    store.db.commit()


def _has_tables(store: Store) -> bool:
    names = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {"trading_calendar", "trading_calendar_months"} <= names


def save_month(store: Store, month_first: dt.date, days: list[str], src: str, fetched_at: str) -> int:
    """整月覆寫：先刪該月再寫入，官方若更正（例如颱風臨時休市）以最新一次為準。"""
    ensure_tables(store)
    ym = month_first.strftime("%Y-%m")
    store.db.execute("DELETE FROM trading_calendar WHERE substr(date, 1, 7) = ?", (ym,))
    store.db.executemany(
        "INSERT OR REPLACE INTO trading_calendar (date, weekday, src, fetched_at) VALUES (?,?,?,?)",
        [(d, dt.date.fromisoformat(d).weekday(), src, fetched_at) for d in sorted(set(days))],
    )
    store.db.execute("INSERT OR REPLACE INTO trading_calendar_months (ym, n_days, src, fetched_at) VALUES (?,?,?,?)",
                     (ym, len(set(days)), src, fetched_at))
    store.db.commit()
    return len(set(days))


class TradingCalendar:
    """讀本機交易日曆（不連網）。is_trading_day 回 True／False／None（不知道）。"""

    def __init__(self, days: set[str] | None = None, month_fetched_at: dict[str, str] | None = None):
        self.days = set(days or ())
        self.month_fetched_at = dict(month_fetched_at or {})

    @classmethod
    def from_store(cls, store: Store) -> TradingCalendar:
        if not _has_tables(store):
            return cls()
        days = {r[0] for r in store.db.execute("SELECT date FROM trading_calendar")}
        months = {r[0]: str(r[1] or "") for r in store.db.execute("SELECT ym, fetched_at FROM trading_calendar_months")}
        return cls(days, months)

    def is_trading_day(self, d: dt.date | str) -> bool | None:
        iso = d if isinstance(d, str) else d.isoformat()
        if iso in self.days:
            return True  # 官方有列出就一定是交易日（當天收盤後抓的也算）
        fetched_at = self.month_fetched_at.get(iso[:7])
        if not fetched_at:
            return None
        # 沒列出：只有該月是在那天「之後」才抓的，才能確定休市（當天或更早抓的可能只是還沒公布）
        nxt = (dt.date.fromisoformat(iso) + dt.timedelta(days=1)).isoformat()
        return False if fetched_at >= nxt else None

    def is_trading_day_or_weekday(self, d: dt.date) -> bool:
        """日曆不知道時退回舊判斷（週一到週五）。"""
        v = self.is_trading_day(d)
        return (d.weekday() < 5) if v is None else v

    def covered_months(self) -> int:
        return len(self.month_fetched_at)


def _month_needs_fetch(month_first: dt.date, fetched_at: str | None, today: dt.date) -> bool:
    if not fetched_at:
        return True
    nxt = _next_month(month_first)
    if nxt > today:
        # 當月：每次都經過快取（12 小時）取一次，月中新的交易日才會進來
        return True
    # 已結束的月份：在月底之前抓的不完整，要重抓；月底之後抓的就定案
    return fetched_at < nxt.isoformat()


def sync_trading_calendar(
    store: Store | None = None,
    src: MarketSource | None = None,
    *,
    first_month: str = CALENDAR_FIRST_MONTH,
    today: dt.date | None = None,
    max_requests: int = 40,
    log=print,
) -> dict[str, Any]:
    """由新到舊補齊官方交易日曆。只有真的打到網路的請求計入 max_requests（快取命中不計）。

    遇到錯誤或已結束月份卻回 0 個交易日（可能被限流或來源異常）就停止本批，下次續跑。
    """
    store = store or Store()
    today = today or dt.date.today()
    src = src or MarketSource(today=today)
    ensure_tables(store)
    have = {r[0]: str(r[1] or "") for r in store.db.execute("SELECT ym, fetched_at FROM trading_calendar_months")}
    requests = 0
    months_saved: list[str] = []
    errors: list[str] = []
    for m0 in _months_desc(first_month, today):
        ym = m0.strftime("%Y-%m")
        if not _month_needs_fetch(m0, have.get(ym), today):
            continue
        done = _next_month(m0) <= today
        url = fmtqik_url(m0)
        try:
            raw, meta = src.http.fetch(url, ttl=None if done else 12 * 3600)
            # 已結束的月份若快取是月底前寫的（例如 regime.py 月中抓過），強制重抓一次
            if done and meta.get("from_cache") and str(meta.get("fetched_at") or "") < _next_month(m0).isoformat():
                if requests >= max_requests:
                    break
                raw, meta = src.http.fetch(url, ttl=None, force_refresh=True)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{ym}: {e}")
            break
        if not meta.get("from_cache"):
            requests += 1
        try:
            rows = parse_twse_fmtqik(raw, url)
        except Exception as e:  # noqa: BLE001  非 JSON（限流頁、維護頁）
            if hasattr(src.http, "invalidate"):
                src.http.invalidate(url)
            errors.append(f"{ym}: 回應無法解析（{type(e).__name__}），已清除快取")
            break
        days = sorted({r["date"] for r in rows if str(r.get("date", "")).startswith(ym)})
        if done and not days:
            if hasattr(src.http, "invalidate"):
                src.http.invalidate(url)
            errors.append(f"{ym}: 已結束的月份卻沒有任何交易日，疑似限流或來源異常，已清除快取並停止")
            break
        fetched_at = str(meta.get("fetched_at") or dt.datetime.now().isoformat(timespec="seconds"))
        save_month(store, m0, days, url, fetched_at)
        months_saved.append(ym)
        sat = [d for d in days if dt.date.fromisoformat(d).weekday() >= 5]
        if sat:
            log(f"[calendar] {ym}：{len(days)} 個交易日，含週末交易日 {', '.join(sat)}")
        if requests >= max_requests:
            break
    return {"months_saved": len(months_saved), "requests": requests, "errors": errors,
            "status": calendar_status(store, today=today, first_month=first_month)}


def calendar_status(store: Store, *, today: dt.date | None = None, first_month: str = CALENDAR_FIRST_MONTH) -> dict[str, Any]:
    today = today or dt.date.today()
    if not _has_tables(store):
        return {"months": 0, "months_expected": len(_months_desc(first_month, today)), "days": 0,
                "first": None, "last": None, "weekend_trading_days": []}
    n_m = store.db.execute("SELECT COUNT(*) FROM trading_calendar_months").fetchone()[0]
    n_d, mn, mx = store.db.execute("SELECT COUNT(*), MIN(date), MAX(date) FROM trading_calendar").fetchone()
    wk = [r[0] for r in store.db.execute("SELECT date FROM trading_calendar WHERE weekday >= 5 ORDER BY date")]
    return {"months": n_m, "months_expected": len(_months_desc(first_month, today)), "days": n_d,
            "first": mn, "last": mx, "weekend_trading_days": wk}


def missing_quote_days(store: Store, *, since: str = "2004-02-11", until: str | None = None,
                       sii_min: int = 300, otc_min: int = 100, otc_from: str = "2007-04-23") -> dict[str, list[str]]:
    """官方交易日中，market_quotes 沒有完整上市／上櫃行情的日子（只讀）。"""
    cal = TradingCalendar.from_store(store)
    until = until or dt.date.today().isoformat()
    sii = {r[0] for r in store.db.execute(
        "SELECT date FROM market_quotes WHERE market='sii' GROUP BY date HAVING COUNT(*) >= ?", (sii_min,))}
    otc = {r[0] for r in store.db.execute(
        "SELECT date FROM market_quotes WHERE market='otc' GROUP BY date HAVING COUNT(*) >= ?", (otc_min,))}
    days = sorted(d for d in cal.days if since <= d <= until)
    return {"sii": [d for d in days if d not in sii], "otc": [d for d in days if d >= otc_from and d not in otc]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="台股官方交易日曆（證交所 FMTQIK，含週六補行交易日）")
    ap.add_argument("--sync", action="store_true", help="由新到舊補抓官方交易日曆（每月 1 次請求，走既有限流與快取）")
    ap.add_argument("--max-requests", type=int, default=40, help="單次最多打幾次網路請求（快取命中不計）")
    ap.add_argument("--first-month", default=CALENDAR_FIRST_MONTH, help="最早補到哪個月（YYYY-MM）")
    ap.add_argument("--status", action="store_true", help="看本機交易日曆覆蓋與週末交易日清單")
    args = ap.parse_args(argv)
    if args.sync:
        res = sync_trading_calendar(Store(), first_month=args.first_month, max_requests=args.max_requests)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 2 if res["errors"] else 0
    st = Store(readonly=True)
    print(json.dumps(calendar_status(st, first_month=args.first_month), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
