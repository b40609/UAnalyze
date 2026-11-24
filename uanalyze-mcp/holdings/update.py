"""每日盤後更新：持股的日 K（回補 13 個月）、三大法人、融資融券、借券、本益比、集保大戶。

只抓持股（含其他觀察組合與觀察清單）需要的資料：日 K 逐檔逐月抓（過去的月份永久快取，之後每天只多抓當月）；
籌碼表是單日全市場一張表，每個交易日每個市場各一次，只存持股的列。

用法：python -X utf8 -m holdings.update [--days 20] [--months 13]
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys

from .portfolio import load, resolve_codes, universe
from .sources import MarketSource, PublicDataError
from .store import Store

CHIP_KINDS = ("insti", "margin", "sbl", "per")


def month_starts(today: dt.date, n: int) -> list[dt.date]:
    out, y, m = [], today.year, today.month
    for _ in range(n):
        out.append(dt.date(y, m, 1))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return out[::-1]


def refresh_names(src: MarketSource, store: Store, today: dt.date, log) -> dt.date | None:
    """找最近一個有行情的交易日（往回最多 10 天），順便更新代號名稱表與當日行情。"""
    for back in range(0, 10):
        d = today - dt.timedelta(days=back)
        if d.weekday() >= 5:
            continue
        got = {}
        for mkt in ("sii", "otc"):
            rows = src.day("quotes", mkt, d)
            got[mkt] = rows
        if got["sii"] and got["otc"]:
            for mkt, rows in got.items():
                store.upsert("names", [{"code": r["code"], "market": mkt, "name": r["name"]} for r in rows])
                # 零額外請求：同步保留當日全市場 4 碼普通股收盤與成交量供市場寬度與產業輪動計算
                mq = [{"code": r["code"], "date": d.isoformat(), "market": mkt,
                       "close": r.get("close"), "volume": r.get("volume"), "src": r.get("src")}
                      for r in rows if len(r.get("code") or "") == 4 and (r.get("code") or "").isdigit() and r.get("close") is not None]
                if mq:
                    store.upsert("market_quotes", mq)
                    store.mark("mquotes", mkt, d.isoformat(), len(mq))
            log(f"最近交易日 {d}：上市 {len(got['sii'])} 檔、上櫃 {len(got['otc'])} 檔")
            return d
    return None


def per_history(store: Store, src: MarketSource, holdings, today: dt.date, years: int = 5, log=print) -> int:
    """本益比河流圖用：個股近 N 年每日本益比，逐月抓（過去月份永久快取；第一次每檔約 60 個請求）。"""
    n = 0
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
            store.upsert("per", src.per_month(h.code, h.market, m0))
            n += 1
    log(f"本益比歷史完成：本次新抓 {n} 個月份")
    return n


def run(days: int = 20, months: int = 13, today: dt.date | None = None, store: Store | None = None,
        src: MarketSource | None = None, log=print) -> dict:
    today = today or dt.date.today()
    store = store or Store()
    src = src or MarketSource(today=today)
    holdings, asof = load()
    last = refresh_names(src, store, today, log)
    if last is None:
        raise PublicDataError("最近 10 天找不到交易日行情，停止更新")
    esb = src.esb()
    store.upsert("names", [{"code": r["code"], "market": "esb", "name": r["name"]} for r in esb])
    missing = resolve_codes(holdings, store.names())
    holdings = universe(store.names())  # 加上其他人的持股與觀察清單
    if missing:
        log(f"對不到代號：{', '.join(missing)}")
    codes = {h.code for h in holdings if h.code}
    by_mkt = {m: {h.code for h in holdings if h.market == m} for m in ("sii", "otc", "esb")}
    # 興櫃只有當日行情（OpenAPI），歷史日 K 從開始跑這支程式那天起累積
    store.upsert("prices", esb, by_mkt["esb"])

    # 1. 日 K：逐檔逐月（已有完整月份就跳過）
    for h in holdings:
        if not h.code or h.market == "esb":
            continue
        have = {r["date"][:7] for r in store.series("prices", h.code, months * 23 + 30)}  # 一個月最多 23 個交易日
        for m0 in month_starts(today, months):
            ym = m0.strftime("%Y-%m")
            if ym in have and ym != today.strftime("%Y-%m") and ym != last.strftime("%Y-%m"):
                continue
            store.upsert("prices", src.stock_month(h.code, h.market, m0))
    log(f"日 K 完成：{len(codes)} 檔")

    # 2. 籌碼：最近 N 個交易日（用台積電或任一上市持股的日 K 當交易日曆）
    ref = next(iter(sorted(by_mkt["sii"])), None) or next(iter(codes))
    tdays = [r["date"] for r in store.series("prices", ref, days)]
    fetched = 0
    for iso in tdays:
        d = dt.date.fromisoformat(iso)
        for mkt in ("sii", "otc"):
            if not by_mkt[mkt]:
                continue
            for kind in CHIP_KINDS:
                # 全市場都存（每天一張表，跟只存持股一樣是一次請求）：新加進清單的股票不用回補，任何代號的體檢卡也有籌碼
                # fetch_log 用 kind + "*" 記「已存全市場」；舊的只存持股的紀錄會再抓一次
                if store.fetched(kind + "*", mkt, iso):
                    continue
                rows = src.day(kind, mkt, d)
                n = store.upsert(kind, rows)
                if rows:  # 空表（資料還沒出）不記，下次再抓
                    store.mark(kind + "*", mkt, iso, n)
                fetched += 1
    log(f"籌碼完成：{len(tdays)} 個交易日，本次新抓 {fetched} 張表")

    # 3. 月營收（OpenAPI 最新一個月，上市與上櫃各一次）
    n = store.upsert("revenue", src.revenue())  # 全市場都存（一次兩張表），任何代號的體檢卡都用得到
    log(f"月營收完成：{n} 檔")

    # 4. 集保大戶（每週五資料，全市場一次下載即存全市場，零額外請求）
    n = store.upsert("tdcc", src.tdcc(None))
    log(f"集保完成（全市場）：{n} 檔")

    # 5. 本益比歷史（河流圖）
    per_history(store, src, holdings, today, log=log)

    # 6. 季財報（只有新一季出來才抓）
    from . import fin_update
    fin_update.run(store, holdings, log=log)
    return {"last_trading_day": last.isoformat(), "holdings_asof": asof, "codes": len(codes), "missing": missing}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=20)
    ap.add_argument("--months", type=int, default=13)
    a = ap.parse_args(argv)
    print(run(a.days, a.months))


if __name__ == "__main__":
    sys.exit(main())
