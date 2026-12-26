"""阿姨公開副本盤後對帳。只有重建程序可連網，查詢端不會呼叫。"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path

from .sources import PublicHttp, TWSE, parse_twse_t86, _roc_any


def _url(day: str) -> str:
    return f"{TWSE}/fund/T86?date={day.replace('-', '')}&selectType=ALLBUT0999&response=json"


def reconcile_day(db: sqlite3.Connection, day: str, raw: bytes) -> int:
    """使用與原始同步相同的欄位口徑，逐股核對股數，僅更新公開副本。"""
    doc = json.loads(raw)
    if doc.get("date") != day.replace("-", "") or doc.get("stat") != "OK":
        raise ValueError("T86_DATE")
    rows = parse_twse_t86(raw, day, _url(day))
    if not rows or len({r["code"] for r in rows}) != len(rows):
        raise ValueError("T86_INCOMPLETE")
    old = {r[0]: tuple(r[1:]) for r in db.execute(
        "SELECT code,foreign_net,trust,dealer,total FROM insti WHERE date=? AND src LIKE ?",
        (day, TWSE + "/fund/T86%"))}
    current = {r["code"]: (r["foreign"], r["trust"], r["dealer"], r["total"]) for r in rows}
    if old.keys() - current.keys():
        raise ValueError("T86_MISSING_CODES")
    changes = [(code, day, *values, _url(day)) for code, values in current.items() if old.get(code) != values]
    db.executemany("INSERT OR REPLACE INTO insti(code,date,foreign_net,trust,dealer,total,src) VALUES(?,?,?,?,?,?,?)",
                   changes)
    return len(changes)


def _cash_events(db: sqlite3.Connection, raw: bytes, url: str) -> int:
    """只採純除息事件的公告息值，除權及分割價差不等於配息。"""
    doc = json.loads(raw)
    if "沒有符合" in str(doc.get("stat")):
        return 0
    fields = doc["fields"]
    if doc.get("stat") != "OK" or not doc.get("data"):
        raise ValueError("TWT49U_EMPTY")
    values = []
    for row in doc["data"]:
        item = dict(zip(fields, row, strict=True))
        if item["權/息"] != "息":
            continue
        amount = float(item["權值+息值"])
        if not 0 < amount < 1e6:
            continue
        values.append((item["股票代號"].strip(), _roc_any(item["資料日期"]), "ex_dividend",
                       item["股票名稱"], "證交所除息結果", f"現金股利 {amount:.6f} 元",
                       json.dumps({"cash_dividend": amount}), url))
    db.executemany("INSERT OR REPLACE INTO corporate_events(code,event_date,event_type,name,title,detail,extra,src) "
                   "VALUES(?,?,?,?,?,?,?,?)", values)
    return len(values)


def reconcile_public(db: sqlite3.Connection, cache: Path) -> dict:
    """逐日核對最近二十個交易日。新資料隔日再查，已結算日期重用獨立快取。"""
    http = PublicHttp(cache_dir=cache)
    today = dt.date.today()
    days = [r[0] for r in db.execute(
        "SELECT DISTINCT date FROM market_quotes WHERE market='sii' ORDER BY date DESC LIMIT 20")]
    if not days:
        raise ValueError("NO_DATES")
    changes = {}
    with db:
        for day in days:
            age = (today - dt.date.fromisoformat(day)).days
            url = _url(day)
            # 初抓時間若在交易後三天內，滿三天再刷新一次。避免每天重抓整個月。
            file = http._cache_file(url, None)
            cutoff = dt.date.fromisoformat(day) + dt.timedelta(days=3)
            refresh = age >= 3 and file.exists() and dt.date.fromtimestamp(file.stat().st_mtime) < cutoff
            raw, _ = http.fetch(url, ttl=12 * 3600 if age < 3 else None, force_refresh=refresh)
            changes[day] = reconcile_day(db, day, raw)
        events = 0
        for year in range(today.year - 2, today.year + 1):
            end = min(today, dt.date(year, 12, 31))
            url = f"{TWSE}/exRight/TWT49U?startDate={year}0101&endDate={end:%Y%m%d}&response=json"
            if year == today.year and days[0][:4] != str(year):
                continue
            raw, _ = http.fetch(url, ttl=None, store_cache=year != today.year)
            events += _cash_events(db, raw, url)
    return {"t86_changes": changes, "cash_events": events}
