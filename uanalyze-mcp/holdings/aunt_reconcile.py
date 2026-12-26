"""阿姨公開副本盤後對帳。只有重建程序可連網，查詢端不會呼叫。"""
from __future__ import annotations

import csv
import datetime as dt
import json
import math
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from public_data import PublicDataError
from .aunt_publish import checked_rows
from .sources import (PublicHttp, TWSE, TPEX, invalidate_bad_report, parse_twse_t86,
                      parse_tpex_insti, _roc_any, _date_any)

FH = "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_fh"
DELIST = "https://www.twse.com.tw/company/suspendListingCsvAndHtml?lang=zh&type=csv"


def market_days(db, n=20):
    # 行情表有日期索引。官方日曆補全行情整天缺漏的日期，不以個股筆數決定視窗。
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='trading_calendar'").fetchone():
        return [r[0] for r in db.execute("SELECT DISTINCT date FROM market_quotes ORDER BY date DESC LIMIT ?", (n,))]
    return [r[0] for r in db.execute(
        "SELECT date FROM (SELECT DISTINCT date FROM market_quotes ORDER BY date DESC LIMIT ?) "
        "UNION SELECT date FROM trading_calendar WHERE date <= (SELECT MAX(date) FROM market_quotes) "
        "ORDER BY date DESC LIMIT ?", (n, n))]


def _url(day: str, otc=False) -> str:
    if otc:
        return f"{TPEX}/insti/dailyTrade?type=Daily&sect=EW&date={day.replace('-', '/')}&response=json"
    return f"{TWSE}/fund/T86?date={day.replace('-', '')}&selectType=ALLBUT0999&response=json"


def _mark(db, kind, market, day, count):
    db.execute("INSERT OR REPLACE INTO fetch_log(kind,market,date,rows,fetched_at) VALUES(?,?,?,?,?)",
               (kind, market, day, count, dt.datetime.now().isoformat(timespec="seconds")))


def reconcile_day(db: sqlite3.Connection, day: str, raw: bytes, *, otc=False) -> int:
    doc = json.loads(raw)
    try:
        top_ok = bool(doc.get("date")) and _date_any(str(doc["date"])) == day
    except ValueError:
        top_ok = False
    if not top_ok or doc.get("stat", "").upper() != "OK":
        raise ValueError("INSTI_DATE")
    url = _url(day, otc)
    market = "otc" if otc else "sii"
    table = doc["tables"][0] if otc else doc
    if otc:
        try:
            if not table.get("date") or _date_any(str(table["date"])) != day:
                raise ValueError("INSTI_DATE")
        except ValueError as exc:
            raise ValueError("INSTI_DATE") from exc
    if otc and (len(table["fields"]) != 24 or any(table["fields"][i] != "買賣超股數" for i in (10, 13, 22))):
        raise ValueError("INSTI_FIELDS")
    fields = table["fields"]
    indexes = (10, 13, 22, 23) if otc else [fields.index(k) for k in (
        "外陸資買賣超股數(不含外資自營商)", "外資自營商買賣超股數", "投信買賣超股數",
        "自營商買賣超股數", "三大法人買賣超股數")]
    blank_codes: set[str] = set()
    valid_rows = []
    for row in checked_rows(doc, table):
        code = str(row[0]).strip() if isinstance(row, (list, tuple)) and row else ""
        try:
            for index in indexes:
                # 逐列驗證交易所確實提供股數；單檔空白或短列只隔離該檔標缺，不填零亦不拖垮全市場。
                int(str(row[index]).replace(",", ""))
        except (ValueError, TypeError, IndexError):
            if code:
                blank_codes.add(code)
            continue
        if not code:
            raise ValueError("INSTI_CODE")
        valid_rows.append(row)
    if not valid_rows:
        raise ValueError("INSTI_INCOMPLETE")
    if len(valid_rows) != len(table["data"]):
        table["data"] = valid_rows
        raw = json.dumps(doc, ensure_ascii=False).encode("utf-8")
    rows = [r for r in (parse_tpex_insti if otc else parse_twse_t86)(raw, day, url) if r["code"] not in blank_codes]
    current = {r["code"]: (r["foreign"], r["trust"], r["dealer"], r["total"]) for r in rows}
    if not rows or len(current) != len(valid_rows) or len(rows) != len(current):
        raise ValueError("INSTI_INCOMPLETE")
    old = {r[0]: tuple(r[1:]) for r in db.execute(
        "SELECT code,foreign_net,trust,dealer,total FROM insti WHERE date=? AND "
        "(src LIKE ? OR code IN (SELECT code FROM names WHERE market=?))",
        (day, url.split("?")[0] + "%", market))}
    # 缺碼或單檔空白時保留先前數值供稽核，僅停用該檔的區間，其他代碼仍照常對帳。
    for code in (old.keys() - current.keys()) | blank_codes:
        _mark(db, "aunt_missing_" + code, market, day, 0)
    changes = [(code, day, *values, url) for code, values in current.items() if old.get(code) != values]
    db.executemany("INSERT OR REPLACE INTO insti(code,date,foreign_net,trust,dealer,total,src) VALUES(?,?,?,?,?,?,?)",
                   changes)
    db.executemany("DELETE FROM fetch_log WHERE kind=? AND market=? AND date=?",
                   [("aunt_missing_" + code, market, day) for code in current])
    _mark(db, "aunt_insti", market, day, len(current))
    return len(changes)


def _carry_forward(db, previous):
    """重建只以已對帳的公開副本補回歷史，保留期間仍服從新副本。"""
    if not previous or not previous.is_file():
        return
    start = db.execute("SELECT MIN(date) FROM market_quotes").fetchone()[0]
    with closing(sqlite3.connect(previous.resolve().as_uri() + "?mode=ro", uri=True)) as old:
        verified = list(old.execute(
            "SELECT market,date,rows,fetched_at FROM fetch_log WHERE kind='aunt_insti' AND rows<>0 AND date>=?",
            (start,)))
        if verified:
            valid = {(market, day) for market, day, _, _ in verified}
            rows = old.execute("SELECT code,date,foreign_net,trust,dealer,total,src FROM insti WHERE date>=?", (start,))
            db.executemany("INSERT OR REPLACE INTO insti(code,date,foreign_net,trust,dealer,total,src) "
                           "VALUES(?,?,?,?,?,?,?)", (r for r in rows if r[6] and (
                               ("sii", r[1]) in valid and r[6].startswith(TWSE + "/fund/T86?") or
                               ("otc", r[1]) in valid and r[6].startswith(TPEX + "/insti/dailyTrade?"))))
            db.executemany("INSERT OR REPLACE INTO fetch_log VALUES('aunt_insti',?,?,?,?)", verified)
        db.executemany("INSERT INTO fin_market(code,date,market,sector_type,eps_ytd,src) "
                       "VALUES(?,?,?,?,?,?) ON CONFLICT(code,date) DO NOTHING",
                       old.execute("SELECT code,date,market,sector_type,eps_ytd,src FROM fin_market "
                                   "WHERE src=? AND date>=?", (FH, str(dt.date.today().year - 4) + "Q1")))


def _number(value):
    parts = str(value).replace(",", "").split()
    if not parts:
        raise ValueError("EVENT_VALUE")
    n = float(parts[0])
    if not math.isfinite(n) or not 0 <= n < 1e6:
        raise ValueError("EVENT_VALUE")
    return n


def _cash_events(db, raw, url, *, otc=False, detail=None, cutoff=""):
    doc = json.loads(raw)
    if "沒有符合" in str(doc.get("stat")):
        return 0
    table = doc["tables"][0] if otc else doc
    if doc.get("stat", "").upper() != "OK" or not table.get("data"):
        raise ValueError("EX_EMPTY")
    values = []
    rights = []
    for row in checked_rows(doc, table):
        item = dict(zip(table["fields"], row, strict=True))
        kind = item["權/息"].removeprefix("除")
        if kind not in ("息", "權息", "權"):
            continue
        code = item["代號" if otc else "股票代號"].strip()
        day = _roc_any(item["除權息日期" if otc else "資料日期"])
        if day < cutoff:
            continue
        name = item["名稱" if otc else "股票名稱"].strip()
        # 單獨除權的權值不能當成現金，也不能直接用前後收盤價算含息報酬。
        if kind == "權":
            try:
                shares = _number(item.get("每仟股無償配股", ""))
            except ValueError:
                shares = None
            rights.append((code, day, name, json.dumps({"stock_per_1000": shares}), url))
            continue
        stock = 0
        if otc or kind == "息":
            try:
                cash = _number(item["現金股利" if otc else "權值+息值"])
                if kind == "權息":
                    stock = _number(item["每仟股無償配股"])
            except ValueError:
                cash = stock = None
        else:
            try:
                info = detail(code, day.replace("-", ""))
                fields = dict(zip(info["fields"], info["data"][0], strict=True))
                if info["stat"].lower() != "ok" or fields["股票代號"].strip() != code:
                    raise ValueError("EX_DETAIL")
                cash = _number(fields["(每股配發現金股利)除息"])
                stock = _number(fields.get("A. 按普通股股東持股比例每千股無償配股") or
                                fields["F. 按特別股股東持股比例每千股無償配股"])
            except (ValueError, KeyError, TypeError, IndexError, OSError, RuntimeError, PublicDataError):
                cash = stock = None
        extra = {"cash_dividend": cash, "stock_per_1000": stock, "mixed": kind == "權息"}
        values.append((code, day, "ex_dividend", name, "櫃買中心除息結果" if otc else "證交所除息結果",
                       "現金與配股分列", json.dumps(extra), url))
    db.executemany("INSERT OR REPLACE INTO corporate_events(code,event_date,name,extra,src,event_type,title) "
                   "VALUES(?,?,?,?,?,'ex_right','單獨除權')", rights)
    db.executemany("INSERT OR REPLACE INTO corporate_events(code,event_date,event_type,name,title,detail,extra,src) "
                   "VALUES(?,?,?,?,?,?,?,?)", values)
    return len(values)


def _financials(db, records):
    count = 0
    for r in records:
        code = r["公司代號"].strip()
        period = f"{int(r['年度']) + 1911}Q{int(r['季別'])}"
        if int(r["季別"]) not in range(1, 5):
            raise ValueError("FH_PERIOD")
        try:
            eps = float(r["基本每股盈餘（元）"])
            if not math.isfinite(eps):
                eps = None
        except (TypeError, ValueError):
            eps = None
        db.execute("INSERT INTO fin_market(code,date,market,sector_type,eps_ytd,src) VALUES(?,?,'sii','fh',?,?) "
                   "ON CONFLICT(code,date) DO UPDATE SET eps_ytd=excluded.eps_ytd", (code, period, eps, FH))
        count += int(eps is not None)
    return count


def _delisted(db, raw):
    count = 0
    for r in csv.reader(raw.decode("cp950").splitlines()):
        if len(r) == 3 and r[0].startswith("民國") and r[2].isdigit():
            db.execute("INSERT OR REPLACE INTO corporate_events(code,event_date,event_type,name,title,src) "
                       "VALUES(?,?,'delisted',?,'終止上市',?)", (r[2], _roc_any(r[0]), r[1], DELIST))
            count += 1
    if not count:
        raise ValueError("DELIST_EMPTY")


def _check_totals(raw):
    """MarketSource 解析前，先比對交易所宣告的原始筆數。"""
    doc = json.loads(raw)
    for table in doc.get("tables", [doc]):
        if table.get("data") or table.get("totalCount"):
            checked_rows(doc, table)


SUPPLEMENTS = {
    "sii_names": "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
    "otc_names": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O",
    "otc_status": "https://www.tpex.org.tw/openapi/v1/tpex_cmode",
    "etf_pay": "https://www.twse.com.tw/zh/ETFortune/dividendList",
    "otc_etf_pay": "https://info.tpex.org.tw/api/etfExDiv",
}


def _payment_cells(raw, otc):
    if otc:
        records = json.loads(raw)
        if not isinstance(records, list):
            raise ValueError("PAY_HEADER")
        for row in records:
            yield (row["stockNo"].strip(), row["stockName"].strip(), row["divDate"].strip(),
                   row["inDate"].strip(), row["amount"].strip())
        return
    page = raw.decode("utf-8")
    fields = re.findall(r"<th\b[^>]*>([^<]*)</th>", page)
    if len(fields) < 6 or not fields[5].strip().startswith("收益分配金額") or [x.strip() for x in fields[:5]] != [
            "證券代號", "證券簡稱", "除息交易日", "收益分配基準日", "收益分配發放日"]:
        raise ValueError("PAY_HEADER")
    for row in page.split("</tr>"):
        cells = [re.sub("<[^>]*>", "", cell).strip() for cell in
                 re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S)[:6]]
        if len(cells) == 6:
            code, name, ex, _, paid, cash = cells
            yield code, name, ex, paid, cash


def _payment_rows(raw, *, otc=False):
    """兩市皆可能先公告日期再補金額。同一期僅採用一致的日期與已公布的金額。"""
    payments = {}
    for code, name, ex, paid, cash in _payment_cells(raw, otc):
        if not re.fullmatch(r"00[A-Z0-9]{2,4}", code):
            continue
        if not all(re.fullmatch(r"\d{3}年\d{1,2}月\d{1,2}日", x) for x in (ex, paid)):
            continue
        ex, paid = (dt.date.fromisoformat(_roc_any(x)).isoformat() for x in (ex, paid))
        if ex > paid or (cash and not (re.fullmatch(r"\d+(?:\.\d+)?", cash) and 0 < float(cash) < 1e6)):
            continue
        amount = float(cash) if cash else None
        key = (code, ex)
        if key in payments:
            old_name, old_paid, old_amount = payments[key]
            if (old_name, old_paid) != (name, paid) or (
                    old_amount is not None and amount is not None and old_amount != amount):
                raise ValueError("PAY_CONFLICT")
            if amount is None:
                continue
        payments[key] = (name, paid, amount)
    for (code, ex), (name, paid, cash) in payments.items():
        yield code, ex, name, paid, json.dumps({"cash": cash})


def _supplement_rows(kind, raw, day):
    if kind in ("etf_pay", "otc_etf_pay"):
        yield from _payment_rows(raw, otc=kind == "otc_etf_pay")
        return
    for row in json.loads(raw):
        listed = kind == "sii_names"
        code = row["公司代號" if listed else "SecuritiesCompanyCode"].strip()
        if not re.fullmatch(r"[0-9]{4}", code):
            continue
        if kind == "otc_status":
            if _roc_any(row["Date"]) != day:
                raise ValueError("STATUS_DATE")
            if row["SuspensionOfTrading"] in ("Ｙ", "Y"):
                yield code, day, row["CompanyName"], "停止交易", None
        else:
            full = row["公司名稱" if listed else "CompanyName"].strip()
            short = row["公司簡稱" if listed else "CompanyAbbreviation"].strip()
            if full and short:
                yield code, day, full, short, None


def _supplements(db, http, day):
    """補充資料獨立驗證。官網缺頁不影響核心日報對帳，查詢端只採已寫入的事實。"""
    counts = {}
    # 兩市按公告年度查詢，年底可能已列出隔年除息及發放日。各取一次全市場。
    year = dt.date.today().year
    for kind, url in SUPPLEMENTS.items():
        data = None
        if kind == "etf_pay":
            url += f"?stkNo=&startDate={year - 2}&endDate={year}"
        elif kind == "otc_etf_pay":
            data = dict(stkNo="", startDate=f"{year - 2}0101", endDate=f"{year}1231", lang="zh-tw")
        try:
            raw = http.fetch(url, data=data, ttl=6 * 3600)[0]
            with invalidate_bad_report(http, url, data=data):
                rows = list(_supplement_rows(kind, raw, day))
                if not rows and kind != "otc_status":
                    raise ValueError("EMPTY_SUPPLEMENT")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError, PublicDataError, OSError):
            counts[kind] = None
            continue
        db.executemany("INSERT OR REPLACE INTO corporate_events"
                       "(code,event_date,name,detail,extra,event_type,title,src) VALUES(?,?,?,?,?,?,?,?)",
                       ((*row, kind, kind, url) for row in rows))
        counts[kind] = len(rows)
    return counts


def _quote_facts(db, raw, day, market):
    """保留零成交及官方漲跌價差，避免除權息日直接用昨天收盤算漲跌。"""
    events = []
    for table in json.loads(raw)["tables"]:
        fields = table.get("fields", [])
        if fields[:2] not in (["證券代號", "證券名稱"], ["代號", "名稱"]):
            continue
        for row in table["data"]:
            r = dict(zip(fields, row))
            code = row[0].strip()
            if not re.fullmatch(r"(?:\d{4}|00[A-Z0-9]{2,4})", code):
                continue
            delta = str(r.get("漲跌", "")).strip()
            if market == "sii":
                sign = re.sub("<[^>]+>", "", r.get("漲跌(+/-)", "")).strip()
                amount = str(r.get("漲跌價差", "")).replace(",", "")
                delta = sign + amount if sign in ("+", "-") or amount in ("0", "0.00") else ""
            volume = str(r.get("成交股數", "")).strip().replace(",", "")
            close = str(r.get("收盤價" if market == "sii" else "收盤", "")).strip()
            if volume == "0":
                fact = "零成交"
            elif volume.isdigit() and close in {"--", "---", ""} and ("收盤價" in r or "收盤" in r):
                fact = f"成交 {int(volume):,} 股，日報未列收盤價"
            elif re.fullmatch(r"[+-]?\d+(?:\.\d+)?", delta.replace(",", "")):
                fact = delta.replace(",", "")
            else:
                continue
            events.append((code, day, row[1].strip(), fact, market))
    db.executemany("INSERT OR REPLACE INTO corporate_events"
                   "(code,event_date,name,detail,src,event_type,title) VALUES(?,?,?,?,?,'quote_fact','行情日報')",
                   events)


def verify_market_reports(db, http, days):
    from .sources import MarketSource
    from .update import _is_stock_or_etf_code

    source = MarketSource(http=http)
    current = dt.date.fromisoformat(days[0])
    if len(days) != 20:
        raise ValueError("CALENDAR_INCOMPLETE")
    # 個人補抓會覆寫同日 per 列。只沿用全市場報表日期，各市場每月取最後一份官方整表。
    for market in ("sii", "otc"):
        def check_quotes(raw):
            _check_totals(raw)
            _quote_facts(db, raw, days[0], market)

        quotes = source.day("quotes", market, current, revised=True, validate_report=check_quotes)
        expected = {r["code"]: r["close"] for r in quotes
                    if _is_stock_or_etf_code(r["code"]) and r["close"] is not None}
        actual = dict(db.execute("SELECT code,close FROM market_quotes WHERE market=? AND date=?",
                                 (market, days[0])))
        if not expected or expected != actual:
            raise ValueError("QUOTE_MISMATCH " + market)
        # 20 日報酬需要 21 個收盤；日曆有基期但暖機庫沒有時只補該日整表。
        window = market_days(db, 21)
        if len(window) == 21 and not db.execute(
                "SELECT 1 FROM market_quotes WHERE date=? AND market=?", (window[-1], market)).fetchone():
            base = dt.date.fromisoformat(window[-1])
            try:
                prior = source.day("quotes", market, base, validate_report=_check_totals)
            except (PublicDataError, OSError, ValueError, KeyError, TypeError, IndexError):
                prior = []
            db.executemany("INSERT OR IGNORE INTO market_quotes"
                           "(code,date,market,open,high,low,close,volume,src) VALUES(?,?,?,?,?,?,?,?,?)",
                           ((r["code"], window[-1], market, r["open"], r["high"], r["low"], r["close"],
                             r["volume"], r["src"]) for r in prior
                            if r.get("date") == window[-1] and _is_stock_or_etf_code(r["code"]) and r["close"]))
        dates = [row[0] for row in db.execute(
            "SELECT MAX(date) FROM fetch_log WHERE market=? AND kind='per*' AND rows>0 AND date BETWEEN ? AND ? "
            "GROUP BY substr(date,1,7) ORDER BY 1", (market, (current-dt.timedelta(days=1825)).isoformat(), days[0]))]
        if not dates or dates[-1] != days[0]:
            raise ValueError("PER_INCOMPLETE " + market)
        for day in dates:
            rows = source.day("per", market, dt.date.fromisoformat(day), revised=day == days[0],
                              validate_report=_check_totals)
            if not rows:
                raise ValueError("PER_EMPTY " + market + " " + day)
            db.executemany("INSERT OR REPLACE INTO per(code,date,pe,pb,yield,src) VALUES(?,?,?,?,?,?)",
                           ((r["code"], day, r["pe"], r["pb"], r["yield"], "market_monthly") for r in rows))


def reconcile_public(db: sqlite3.Connection, cache: Path, previous=None, *, verify_market=False) -> dict:
    http = PublicHttp(cache_dir=cache)
    today = dt.date.today()
    days = market_days(db)
    if not days:
        raise ValueError("NO_DATES")
    pending = []
    result = {"t86_changes": {}, "otc_changes": {}, "cash_events": 0, "pending": pending}

    def detail(code, stamp):
        if not re.fullmatch(r"[A-Z0-9]+", code):
            raise ValueError("EX_CODE")
        url = f"{TWSE}/exRight/TWT49UDetail?STK_NO={code}&T1={stamp}&response=json"
        raw = http.fetch(url, ttl=90 * 86400)[0]
        with invalidate_bad_report(http, url):
            doc = json.loads(raw)
            if doc.get("stat", "").lower() != "ok":
                raise ValueError("EX_DETAIL")
            return doc

    with db:
        if verify_market:
            verify_market_reports(db, http, days)
            result["supplements"] = _supplements(db, http, days[0])
        _carry_forward(db, previous)
        for market, key in (("sii", "t86_changes"), ("otc", "otc_changes")):
            otc = market == "otc"
            for day in days:
                url = _url(day, otc)
                # 最新日期每日重查，舊報表每週再驗，避免事後更正永久漏掉。
                age = (today - dt.date.fromisoformat(day)).days
                ttl = 12 * 3600 if age <= 3 else 7 * 86400
                try:
                    raw = http.fetch(url, ttl=ttl)[0]
                    with invalidate_bad_report(http, url):
                        changes = reconcile_day(db, day, raw, otc=otc)
                except sqlite3.Error:
                    raise
                except Exception:
                    # 負值表示仍有先前已核對的版本，但本輪無法確認，禁止對外計算。
                    prior = db.execute("SELECT rows FROM fetch_log WHERE kind='aunt_insti' AND market=? "
                                       "AND date=?", (market, day)).fetchone()
                    _mark(db, "aunt_insti", market, day, -abs(prior[0]) if prior else 0)
                    pending.append(f"{market}:{day}")
                    continue
                result[key][day] = changes
                if db.execute("SELECT 1 FROM fetch_log WHERE kind GLOB 'aunt_missing_*' AND market=? AND date=?",
                              (market, day)).fetchone():
                    pending.append(f"missing:{market}:{day}")
            complete = True
            for year in range(today.year - 2, today.year + 1):
                end = min(today, dt.date(year, 12, 31))
                if year == today.year and days[0][:4] != str(year):
                    continue
                url = (f"{TPEX}/bulletin/exDailyQ?startDate={year}/01/01&endDate={end:%Y/%m/%d}&response=json"
                       if otc else f"{TWSE}/exRight/TWT49U?startDate={year}0101&endDate={end:%Y%m%d}&response=json")
                try:
                    raw = http.fetch(url, ttl=None if year < today.year else 12 * 3600)[0]
                    with invalidate_bad_report(http, url):
                        metadata = json.loads(raw)
                        expected = f"{year}0101~{end:%Y%m%d}"
                        period = metadata.get("date") if otc else f"{metadata.get('strDate')}~{metadata.get('endDate')}"
                        if period != expected:
                            raise ValueError("EX_DATE")
                        cutoff = (today - dt.timedelta(days=730)).isoformat()
                        result["cash_events"] += _cash_events(db, raw, url, otc=otc, detail=detail, cutoff=cutoff)
                except sqlite3.Error:
                    raise
                except Exception:
                    complete = False
                    pending.append(f"ex:{market}:{year}")
            _mark(db, "aunt_dividends", market, days[0], int(complete))
        for name, url in (("fh", FH), ("delisted", DELIST)):
            try:
                raw = http.fetch(url, ttl=12 * 3600)[0]
                with invalidate_bad_report(http, url):
                    if name == "fh":
                        result["fh"] = _financials(db, json.loads(raw))
                        if not result["fh"]:
                            raise ValueError("FH_EMPTY")
                    else:
                        _delisted(db, raw)
            except sqlite3.Error:
                raise
            except Exception:
                pending.append(name)
    return result
