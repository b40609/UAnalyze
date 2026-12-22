"""美股回測資料轉接層（第一步）：與價格來源無關、全部免金鑰的三塊資料，外加價格提供者介面。

1. 四個指數的 PIT 歷史成分股（含後來被剔除的）
   - 那斯達克 100（NDX）、費城半導體（SOX）：Nasdaq 官方權重端點 `indexes.nasdaqomx.com/Index/WeightingData`，
     每月第一個交易日開盤前（SOD）的名單；NDX 2003-01 起、SOX 2004-10 起（更早回 0 筆，記在抓取紀錄）。
   - 標普 500（SP500）：GitHub `fja05680/sp500`（MIT）的「S&P 500 Historical Components & Changes (Updated).csv」，
     1996 起每個變動日一列完整名單；用 GitHub API 取該檔最新 commit 雜湊，下載網址釘在那個 commit。
   - 道瓊 30（DJIA）：Wikipedia「Historical components of the Dow Jones Industrial Average」，經 MediaWiki API
     取 wikitext（記 revid），程式解析每個變動日的 30 檔表格；表格只有公司名稱，代號用本檔 `DJIA_TICKERS` 對照
     （對照表是名稱到代號，成分本身全部由程式從頁面解析，不手抄）。
2. 四個基準的含息總報酬日序列：標普 `^SP500TR`（Yahoo）、那指 100 `XNDX`、綜合 `XCMP`、費半 `XSOX`（Nasdaq 官方
   歷史端點）、道瓊用 `DIA` 還原價（Yahoo adjclose）；另存費半價格指數 `SOX`（2004 起）只當補充，標明是價格報酬。
   SOXX 在 2021-06 改追 ICE 半導體指數，不拿來當費半基準。
3. SEC 財報可用日表：EDGAR 季度索引 `full-index/<年>/QTR<n>/master.gz`，每家公司每份 10-K／10-Q（含 10-K405、
   10-KT、10-QT、20-F、40-F 與修正版）的申報日；可用日取申報日的「下一個交易日」（保守，不看受理時間）。
   為什麼不用 FSDS `sub.txt`：FSDS 每季 zip 綁著 num.txt，實測 2015q1 約 99 MB、2024q1 約 124 MB，而且只從 2009 年起、
   只含 XBRL 申報；master.gz 每季約 4 MB、1993 年起涵蓋全部申報人。缺點是只有申報日沒有受理時間，所以一律取下一個交易日。
4. 價格提供者介面 `PriceProvider` 與只讀本機 CSV 的 `CsvPriceProvider`；`survivorship_check` 檢查被剔除成分股在價格
   面板裡找得到幾成（做法參考 finance-broski/backtest-bias 的「期間內死掉幾檔、應該死幾檔」，自寫）。

資料存 `private/data/us_market.db`（不寫台股 market.db，避免跟夜間回補搶鎖）；每張表都有 source_url 與 fetched_at。
交易日曆取 `^SP500TR` 的交易日。

CLI（於 uanalyze-mcp/ 執行）：
    python -X utf8 -m holdings.us_universe --sync              # 抓三塊資料（溫和限流，沿用 public_data 白名單）
    python -X utf8 -m holdings.us_universe --sync --only benchmarks,constituents
    python -X utf8 -m holdings.us_universe --sync-yahoo        # 免金鑰抓 NDX,SOX 存活股與 SPY,QQQ OHLC（絕不覆蓋 tiingo）
    python -X utf8 -m holdings.us_universe --status            # 各表筆數、起訖、最後抓取時間、道瓊每月 30 檔檢查
"""
from __future__ import annotations

import argparse
import bisect
import csv
import datetime as dt
import gzip
import io
import json
import math
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from public_data import PublicDataError, PublicHttp

REPO = Path(__file__).resolve().parents[2]
DEFAULT_DB = (Path(os.environ["UANALYZE_US_DB_PATH"]) if os.environ.get("UANALYZE_US_DB_PATH")
              else REPO / "private" / "data" / "us_market.db")

NASDAQ_WEIGHTING_URL = "https://indexes.nasdaqomx.com/Index/WeightingData"
NASDAQ_HISTORY_URL = "https://indexes.nasdaqomx.com/Index/HistoryData"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
SP500_REPO = "fja05680/sp500"
SP500_FILE = "S&P 500 Historical Components & Changes (Updated).csv"
WIKI_API = "https://en.wikipedia.org/w/api.php"
DJIA_PAGE = "Historical_components_of_the_Dow_Jones_Industrial_Average"
SEC_INDEX_URL = "https://www.sec.gov/Archives/edgar/full-index/{year}/QTR{q}/master.gz"
TIINGO_SUPPORTED_TICKERS_URL = "https://apimedia.tiingo.com/docs/tiingo/daily/supported_tickers.zip"
TIINGO_PRICES_URL = "https://api.tiingo.com/tiingo/daily/{query_id}/prices"
TIINGO_SEARCH_URL = "https://api.tiingo.com/tiingo/utilities/search"

# 經核實之原公司存續純改名對照（舊 PIT 代號 → (現行查詢代號, 舊代號最晚適用日)）。
# 僅在成員區間結束於最晚適用日（含）之前時生效，防止把重用同代號之新公司／ETF 張冠李戴。
US_TICKER_ALIASES: dict[str, tuple[str, str]] = {
    "FB": ("META", "2022-07-15"),
    "CREE": ("WOLF", "2021-12-01"),
    "CTRP": ("TCOM", "2020-01-15"),
    "BRKS": ("AZTA", "2022-01-15"),
    "DISCA": ("WBD", "2022-05-01"),
    "SYMC": ("GEN", "2020-01-15"),
    "NLOK": ("GEN", "2022-12-15"),
    "WLTW": ("WTW", "2022-02-01"),
    "SGH": ("PENG", "2024-11-15"),
    "ERTS": ("EA", "2012-02-15"),
    "ANTM": ("ELV", "2022-07-15"),
    "ABC": ("COR", "2023-09-15"),
    "HWP": ("HPQ", "2002-05-15"),
    "KFT": ("MDLZ", "2012-10-15"),
    "UTX": ("RTX", "2020-04-15"),
}

# 抓 Nasdaq 成分股的起點：比實測第一個非空月份早幾個月，讓抓取紀錄能證明更早是 0 筆。
NASDAQ_INDEX_START = {"NDX": (2002, 7), "SOX": (2004, 6)}
INDEX_LABELS = {"SP500": "標普 500", "NDX": "那斯達克 100", "SOX": "費城半導體", "DJIA": "道瓊工業 30"}
DJIA_CHECK_FROM = (2000, 1)
SEC_FORMS = ("10-K", "10-K405", "10-KT", "10-Q", "10-QT", "20-F", "40-F")
SEC_FORMS_ALL = frozenset(SEC_FORMS) | frozenset(f + "/A" for f in SEC_FORMS)

# 基準序列：key → (說明, 種類, 來源)
BENCHMARKS: dict[str, dict] = {
    "SP500TR": {"label": "標普 500 總報酬指數 ^SP500TR", "kind": "total_return", "src": "yahoo", "sym": "^SP500TR",
                "field": "close"},
    "XNDX": {"label": "那斯達克 100 總報酬指數 XNDX", "kind": "total_return", "src": "nasdaq", "sym": "XNDX"},
    "XCMP": {"label": "那斯達克綜合總報酬指數 XCMP", "kind": "total_return", "src": "nasdaq", "sym": "XCMP"},
    "XSOX": {"label": "費城半導體總報酬指數 XSOX", "kind": "total_return", "src": "nasdaq", "sym": "XSOX"},
    "DIA_ADJ": {"label": "道瓊工業：DIA 還原價（含息，含 ETF 費用拖累）", "kind": "etf_adj_close", "src": "yahoo",
                "sym": "DIA", "field": "adjclose"},
    "SOX_PR": {"label": "費城半導體價格指數 SOX（補充，不含息）", "kind": "price_return", "src": "nasdaq", "sym": "SOX"},
}
CORE_TR_SERIES = ("SP500TR", "XNDX", "XCMP", "XSOX", "DIA_ADJ")

# 道瓊公司名稱 → 當時代號。(名稱正規化後的 regex, 代號, 生效起, 生效迄(不含))；同一名稱多段代號時用日期區分。
# 只需涵蓋 1999-11-01 以後各表出現的名稱；對不到的會在 --status 列出，不會靜默略過。
DJIA_TICKERS: list[tuple[str, str, str | None, str | None]] = [
    (r"\b3m\b|minnesota mining", "MMM", None, None),
    (r"american express", "AXP", None, None),
    (r"american international group", "AIG", None, None),
    (r"alcoa", "AA", None, None),
    (r"altria|philip morris", "MO", None, None),
    (r"alliedsignal|honeywell", "HON", None, None),
    (r"\bamgen\b", "AMGN", None, None),
    (r"\bamazon\b", "AMZN", None, None),
    (r"\balphabet\b", "GOOGL", None, None),
    (r"\bapple\b", "AAPL", None, None),
    (r"at t corporation", "T", None, None),
    (r"at t inc", "T", None, None),
    (r"bank of america", "BAC", None, None),
    (r"\bboeing\b", "BA", None, None),
    (r"caterpillar", "CAT", None, None),
    (r"chevron", "CVX", None, None),
    (r"\bcisco\b", "CSCO", None, None),
    (r"citigroup", "C", None, None),
    (r"coca cola", "KO", None, None),
    (r"dowdupont", "DWDP", None, None),
    (r"\bdow inc\b|dow chemical", "DOW", None, None),
    (r"du pont|dupont", "DD", None, None),
    (r"eastman kodak|\bkodak\b", "EK", None, None),
    (r"exxon", "XOM", None, None),
    (r"general electric", "GE", None, None),
    (r"general motors|motors liquidation", "GM", None, None),
    (r"goldman sachs", "GS", None, None),
    # HP 併 Compaq 後 2002-05-06 起改用 HPQ（之前 HWP）
    (r"hewlett packard", "HWP", None, "2002-05-06"),
    (r"hewlett packard", "HPQ", "2002-05-06", None),
    (r"home depot", "HD", None, None),
    (r"\bintel\b", "INTC", None, None),
    (r"international business machines|\bibm\b", "IBM", None, None),
    (r"international paper", "IP", None, None),
    (r"johnson johnson", "JNJ", None, None),
    (r"jpmorgan|j p morgan", "JPM", None, None),
    (r"kraft", "KFT", None, None),
    (r"mcdonald", "MCD", None, None),
    (r"\bmerck\b", "MRK", None, None),
    (r"microsoft", "MSFT", None, None),
    (r"\bnike\b", "NKE", None, None),
    (r"\bnvidia\b", "NVDA", None, None),
    (r"\bpfizer\b", "PFE", None, None),
    (r"procter", "PG", None, None),
    (r"raytheon", "RTX", None, None),
    (r"salesforce", "CRM", None, None),
    (r"\bsbc\b", "SBC", None, None),
    (r"sherwin", "SHW", None, None),
    (r"travelers", "TRV", None, None),
    (r"unitedhealth", "UNH", None, None),
    (r"united technologies", "UTX", None, None),
    (r"verizon", "VZ", None, None),
    (r"\bvisa\b", "V", None, None),
    (r"walgreens", "WBA", None, None),
    (r"wal mart|walmart", "WMT", None, None),
    (r"walt disney", "DIS", None, None),
]
DJIA_FROM = "1999-11-01"  # 2000-01 當時有效的那張表從這天起

SCHEMA = """
CREATE TABLE IF NOT EXISTS us_trading_days (
    d TEXT PRIMARY KEY, source_url TEXT NOT NULL, fetched_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS us_index_snapshots (
    index_code TEXT NOT NULL, snap_date TEXT NOT NULL, n INTEGER NOT NULL,
    symbols TEXT NOT NULL, names TEXT, source_url TEXT NOT NULL, fetched_at TEXT NOT NULL,
    PRIMARY KEY (index_code, snap_date));
CREATE TABLE IF NOT EXISTS us_index_members (
    index_code TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT, start_date TEXT NOT NULL, end_date TEXT,
    source_url TEXT NOT NULL, fetched_at TEXT NOT NULL,
    PRIMARY KEY (index_code, symbol, start_date));
CREATE TABLE IF NOT EXISTS us_index_fetch_log (
    index_code TEXT NOT NULL, request_date TEXT NOT NULL, n INTEGER NOT NULL,
    source_url TEXT NOT NULL, fetched_at TEXT NOT NULL, PRIMARY KEY (index_code, request_date));
CREATE TABLE IF NOT EXISTS us_benchmarks (
    series TEXT NOT NULL, d TEXT NOT NULL, value REAL NOT NULL,
    source_url TEXT NOT NULL, fetched_at TEXT NOT NULL, PRIMARY KEY (series, d));
CREATE TABLE IF NOT EXISTS us_benchmark_meta (
    series TEXT PRIMARY KEY, label TEXT, kind TEXT, first_date TEXT, last_date TEXT, n INTEGER,
    source_url TEXT NOT NULL, fetched_at TEXT NOT NULL, note TEXT);
CREATE TABLE IF NOT EXISTS us_sec_filings (
    accession TEXT NOT NULL, cik INTEGER NOT NULL, form TEXT NOT NULL, filed TEXT NOT NULL,
    avail_date TEXT, avail_basis TEXT, source_url TEXT NOT NULL, fetched_at TEXT NOT NULL,
    PRIMARY KEY (accession, cik));
CREATE INDEX IF NOT EXISTS ix_us_sec_filings_cik ON us_sec_filings (cik, filed);
CREATE TABLE IF NOT EXISTS us_sec_companies (
    cik INTEGER PRIMARY KEY, name TEXT, last_filed TEXT, source_url TEXT NOT NULL, fetched_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS us_sec_index_files (
    quarter TEXT PRIMARY KEY, n_lines INTEGER, n_kept INTEGER, complete INTEGER,
    source_url TEXT NOT NULL, fetched_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS us_sources (
    item TEXT PRIMARY KEY, version TEXT, note TEXT, source_url TEXT NOT NULL, fetched_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS us_prices (
    symbol TEXT NOT NULL, d TEXT NOT NULL,
    open REAL, high REAL, low REAL, close REAL NOT NULL, adj_close REAL NOT NULL,
    volume REAL, div_cash REAL, split_factor REAL,
    source TEXT NOT NULL, query_id TEXT NOT NULL, fetched_at TEXT NOT NULL,
    PRIMARY KEY (symbol, d));
CREATE INDEX IF NOT EXISTS ix_us_prices_d ON us_prices (d);
CREATE TABLE IF NOT EXISTS us_price_meta (
    symbol TEXT NOT NULL, query_id TEXT NOT NULL, source TEXT NOT NULL,
    entity_name TEXT, perma_ticker TEXT, first_date TEXT, last_date TEXT,
    n_rows INTEGER NOT NULL, is_delisted INTEGER NOT NULL DEFAULT 0,
    delist_date TEXT, fetched_at TEXT NOT NULL,
    PRIMARY KEY (symbol, query_id, source));
"""


def connect(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.executescript(SCHEMA)
    return conn


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _log(msg: str) -> None:
    print(f"[us_universe] {msg}", flush=True)


# ── 交易日曆 ──────────────────────────────────────────────────────────

def trading_days(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT d FROM us_trading_days ORDER BY d")]


def first_trading_days_by_month(days: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for d in days:
        out.setdefault(d[:7], d)
    return out


def next_trading_day(days: list[str], d: str) -> tuple[str, str]:
    """回傳 (嚴格晚於 d 的下一個交易日, 依據)。超出日曆尾端時退回下一個平日並標記。"""
    i = bisect.bisect_right(days, d)
    if i < len(days):
        return days[i], "next_trading_day"
    x = dt.date.fromisoformat(d) + dt.timedelta(days=1)
    while x.weekday() >= 5:
        x += dt.timedelta(days=1)
    return x.isoformat(), "next_weekday_fallback"


# ── PIT 成分股查詢 ────────────────────────────────────────────────────

def members_on(conn: sqlite3.Connection, index_code: str, date: str) -> list[str] | None:
    """date 當天（開盤前）的成分股代號；早於第一份名單回 None。"""
    row = conn.execute("SELECT symbols FROM us_index_snapshots WHERE index_code=? AND snap_date<=? "
                       "ORDER BY snap_date DESC LIMIT 1", (index_code, date)).fetchone()
    return None if row is None else json.loads(row[0])


def removed_members(conn: sqlite3.Connection, index_code: str, start: str, end: str) -> list[dict]:
    """在 [start, end] 之間被剔除（end_date 落在區間內）的成分股區間。"""
    rows = conn.execute("SELECT symbol, name, start_date, end_date FROM us_index_members WHERE index_code=? "
                        "AND end_date IS NOT NULL AND end_date>=? AND end_date<=? ORDER BY end_date, symbol",
                        (index_code, start, end)).fetchall()
    return [{"symbol": r[0], "name": r[1], "start_date": r[2], "end_date": r[3]} for r in rows]


def build_intervals(snapshots: list[tuple[str, list[str], dict[str, str] | None]]) -> list[dict]:
    """由依日期排序的完整名單推出成員區間：start 為第一次出現的名單日，end 為第一次消失的名單日（不含），仍在者 end=None。"""
    out: list[dict] = []
    open_: dict[str, dict] = {}
    for snap_date, symbols, names in sorted(snapshots, key=lambda x: x[0]):
        cur = set(symbols)
        for sym in sorted(set(open_) - cur):
            iv = open_.pop(sym)
            iv["end_date"] = snap_date
            out.append(iv)
        for sym in sorted(cur - set(open_)):
            open_[sym] = {"symbol": sym, "name": (names or {}).get(sym), "start_date": snap_date, "end_date": None}
    out.extend(open_[s] for s in sorted(open_))
    return sorted(out, key=lambda x: (x["symbol"], x["start_date"]))


def store_index(conn: sqlite3.Connection, index_code: str,
                snapshots: list[tuple[str, list[str], dict[str, str] | None, str, str]]) -> int:
    """整批覆寫某指數的名單與區間。snapshots 每筆 (snap_date, symbols, names, source_url, fetched_at)。"""
    conn.execute("DELETE FROM us_index_snapshots WHERE index_code=?", (index_code,))
    conn.execute("DELETE FROM us_index_members WHERE index_code=?", (index_code,))
    conn.executemany(
        "INSERT INTO us_index_snapshots VALUES (?,?,?,?,?,?,?)",
        [(index_code, d, len(syms), json.dumps(sorted(syms)), json.dumps(names, ensure_ascii=False) if names else None,
          url, fat) for d, syms, names, url, fat in snapshots])
    src = {d: (url, fat) for d, _s, _n, url, fat in snapshots}
    ivs = build_intervals([(d, syms, names) for d, syms, names, _u, _f in snapshots])
    conn.executemany("INSERT INTO us_index_members VALUES (?,?,?,?,?,?,?)",
                     [(index_code, iv["symbol"], iv["name"], iv["start_date"], iv["end_date"],
                       *src[iv["start_date"]]) for iv in ivs])
    conn.commit()
    return len(snapshots)


# ── 解析（純函式，離線可測） ───────────────────────────────────────────

def parse_nasdaq_weighting(raw: bytes) -> list[tuple[str, str]]:
    data = json.loads(raw.decode("utf-8"))
    out = []
    for row in data.get("aaData") or []:
        sym = (row.get("Symbol") or "").strip()
        name = re.sub(r"\s+", " ", (row.get("Name") or "").replace("#", " ")).strip()
        if sym:
            out.append((sym, name))
    return out


def _valid_positive_float(val: object) -> float | None:
    """只接受嚴格大於 0 且有限的數值；排除 None、布林、0、負數、NaN 與 Inf。"""
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fv) or fv <= 0.0:
        return None
    return fv


def parse_nasdaq_history(raw: bytes) -> list[tuple[str, float]]:
    data = json.loads(raw.decode("utf-8"))
    out = {}
    for row in data.get("aaData") or []:
        ts, val = row.get("TimeStamp"), _valid_positive_float(row.get("Value"))
        if ts and val is not None:
            out[ts[:10]] = val
    return sorted(out.items())


def parse_yahoo_chart(raw: bytes, field_name: str = "close") -> list[tuple[str, float]]:
    data = json.loads(raw.decode("utf-8"))
    res = (data.get("chart") or {}).get("result") or []
    if not res:
        raise PublicDataError(f"Yahoo chart 回傳空結果：{(data.get('chart') or {}).get('error')}")
    r = res[0]
    off = int((r.get("meta") or {}).get("gmtoffset") or 0)
    ts = r.get("timestamp") or []
    ind = r.get("indicators") or {}
    vals = (ind.get("adjclose") or [{}])[0].get("adjclose") if field_name == "adjclose" else \
        (ind.get("quote") or [{}])[0].get(field_name)
    out = {}
    for t, v in zip(ts, vals or []):
        fv = _valid_positive_float(v)
        if fv is None:
            continue
        d = dt.datetime.fromtimestamp(t + off, tz=dt.UTC).date().isoformat()
        out[d] = fv
    return sorted(out.items())


def parse_yahoo_ohlc(raw: bytes) -> list[dict]:
    """解析 Yahoo v8 chart JSON 之完整日 K（open, high, low, close, adj_close, volume, div_cash, split_factor）。

    僅保留 close 與 adj_close 皆嚴格大於 0 且有限的交易日，並強制夾緊 low <= open,close <= high 確保日內區間合法。
    """
    data = json.loads(raw.decode("utf-8"))
    res = (data.get("chart") or {}).get("result") or []
    if not res:
        raise PublicDataError(f"Yahoo chart 回傳空結果：{(data.get('chart') or {}).get('error')}")
    r = res[0]
    off = int((r.get("meta") or {}).get("gmtoffset") or 0)
    ts = r.get("timestamp") or []
    ind = r.get("indicators") or {}
    quote = (ind.get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    volumes = quote.get("volume") or []
    adj_list = (ind.get("adjclose") or [{}])[0].get("adjclose")
    adjs = adj_list if adj_list else closes

    events = r.get("events") or {}
    divs_by_d: dict[str, float] = {}
    for dv in (events.get("dividends") or {}).values():
        if not isinstance(dv, dict):
            continue
        dt_ts = dv.get("date")
        amt = _valid_nonneg_float(dv.get("amount"))
        if isinstance(dt_ts, (int, float)) and amt is not None:
            dd = dt.datetime.fromtimestamp(int(dt_ts) + off, tz=dt.UTC).date().isoformat()
            divs_by_d[dd] = divs_by_d.get(dd, 0.0) + amt

    splits_by_d: dict[str, float] = {}
    for sp in (events.get("splits") or {}).values():
        if not isinstance(sp, dict):
            continue
        dt_ts = sp.get("date")
        num = _valid_positive_float(sp.get("numerator"))
        den = _valid_positive_float(sp.get("denominator"))
        if isinstance(dt_ts, (int, float)) and num is not None and den is not None:
            dd = dt.datetime.fromtimestamp(int(dt_ts) + off, tz=dt.UTC).date().isoformat()
            splits_by_d[dd] = splits_by_d.get(dd, 1.0) * (num / den)

    by_date: dict[str, dict] = {}
    n = len(ts)
    for idx in range(n):
        t = ts[idx]
        if not isinstance(t, (int, float)):
            continue
        cl = _valid_positive_float(closes[idx] if idx < len(closes) else None)
        ad = _valid_positive_float(adjs[idx] if idx < len(adjs) else None)
        if cl is None or ad is None:
            continue
        op = _valid_positive_float(opens[idx] if idx < len(opens) else None) or cl
        hi_raw = _valid_positive_float(highs[idx] if idx < len(highs) else None) or max(op, cl)
        lo_raw = _valid_positive_float(lows[idx] if idx < len(lows) else None) or min(op, cl)
        hi = max(hi_raw, lo_raw, op, cl)
        lo = min(hi_raw, lo_raw, op, cl)
        vol = _valid_nonneg_float(volumes[idx] if idx < len(volumes) else None)
        d = dt.datetime.fromtimestamp(int(t) + off, tz=dt.UTC).date().isoformat()
        by_date[d] = {
            "d": d,
            "open": op,
            "high": hi,
            "low": lo,
            "close": cl,
            "adj_close": ad,
            "volume": vol,
            "div_cash": round(divs_by_d.get(d, 0.0), 6),
            "split_factor": round(splits_by_d.get(d, 1.0), 6),
        }
    return [by_date[k] for k in sorted(by_date)]


def parse_sp500_csv(text: str) -> list[tuple[str, list[str]]]:
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        d = (row.get("date") or "").strip()
        syms = sorted({s.strip() for s in (row.get("tickers") or "").split(",") if s.strip()})
        if d and syms:
            out.append((d, syms))
    return sorted(out)


def _strip_wiki(cell: str) -> str:
    s = re.sub(r"<ref[^>]*/>|<ref[^>]*>.*?</ref>", "", cell, flags=re.DOTALL)
    s = re.sub(r"\{\{small\|.*?\}\}", "", s, flags=re.DOTALL)
    s = re.sub(r"<br\s*/?>", " ", s)
    s = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", s)
    s = re.sub(r"\{\{[^{}]*\}\}", "", s)
    s = re.sub(r"<[^>]+>", "", s)
    if "|" in s:  # 表格屬性（style=... | 名稱）或少了中括號的連結（Microsoft|Microsoft Corporation）
        s = s.split("|")[-1]
    s = s.replace("'''", "").replace("''", "")
    s = re.sub(r"[↑↓†*]", "", s)
    return re.sub(r"\s+", " ", s).strip()


_MONTHS = {m: i for i, m in enumerate(("january", "february", "march", "april", "may", "june", "july", "august",
                                        "september", "october", "november", "december"), 1)}


def _wiki_date(h: str) -> str | None:
    m = re.match(r"\s*([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})\s*$", h)
    if not m or m.group(1).lower() not in _MONTHS:
        return None
    return dt.date(int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2))).isoformat()


def parse_djia_wikitext(text: str) -> list[tuple[str, list[str]]]:
    """每個「== 日期 ==」段落的表格 → (生效日, 成分公司名稱)。不收 Dropped from Average 之後的列。"""
    parts = re.split(r"^==\s*([^=\n]+?)\s*==\s*$", text, flags=re.MULTILINE)
    out = []
    for i in range(1, len(parts) - 1, 2):
        d = _wiki_date(parts[i])
        body = parts[i + 1]
        if not d or "{|" not in body:
            continue
        table = body[body.index("{|"):]
        table = table[:table.index("|}")] if "|}" in table else table
        names: list[str] = []
        for line in table.splitlines()[1:]:
            ls = line.strip()
            if "Dropped from Average" in ls:
                break
            if not ls.startswith("|") or ls.startswith(("|-", "|}", "|+", "{|")):
                continue
            for cell in ls[1:].split("||"):
                name = _strip_wiki(cell)
                if name:
                    names.append(name)
        out.append((d, names))
    return sorted(out)


def _norm_name(name: str) -> str:
    s = name.lower().replace("&", " ").replace(".", " ").replace("-", " ").replace(",", " ")
    return re.sub(r"\s+", " ", s).strip()


def djia_ticker(name: str, on: str) -> str | None:
    n = _norm_name(name)
    for pat, sym, frm, to in DJIA_TICKERS:
        if re.search(pat, n) and (frm is None or on >= frm) and (to is None or on < to):
            return sym
    return None


def djia_snapshots(sections: list[tuple[str, list[str]]], *, from_date: str = DJIA_FROM
                   ) -> tuple[list[tuple[str, list[str], dict[str, str]]], list[tuple[str, str]]]:
    """把 Wikipedia 段落轉成代號名單；代號變更日（例如 HWP→HPQ）另外切一份名單。回傳 (名單, 對不到代號的 (日期, 名稱))。"""
    secs = [s for s in sections if s[0] >= from_date]
    prior = [s for s in sections if s[0] < from_date]
    if prior:  # from_date 當天有效的那張表
        secs = [(from_date, prior[-1][1])] + secs if not secs or secs[0][0] != from_date else secs
    change_days = sorted({frm for _p, _s, frm, _t in DJIA_TICKERS if frm} | {to for _p, _s, _f, to in DJIA_TICKERS if to})
    dates = sorted({d for d, _ in secs} | {c for c in change_days if secs and c > secs[0][0]})
    out, unmapped = [], []
    for d in dates:
        names = [n for sd, n in secs if sd <= d][-1]
        syms: dict[str, str] = {}
        for nm in names:
            sym = djia_ticker(nm, d)
            if sym is None:
                unmapped.append((d, nm))
                sym = "UNMAPPED:" + nm
            syms[sym] = nm
        out.append((d, sorted(syms), syms))
    return out, unmapped


def parse_sec_master(raw_text: str) -> list[dict]:
    """EDGAR master.idx：CIK|Company Name|Form Type|Date Filed|Filename，只留 SEC_FORMS_ALL。"""
    out = []
    started = False
    for line in raw_text.splitlines():
        if not started:
            if line.startswith("-----"):
                started = True
            continue
        parts = line.split("|")
        if len(parts) != 5:
            continue
        cik, company, form, filed, fname = (p.strip() for p in parts)
        if form not in SEC_FORMS_ALL:
            continue
        if re.fullmatch(r"\d{8}", filed):
            filed = f"{filed[:4]}-{filed[4:6]}-{filed[6:]}"
        acc = fname.rsplit("/", 1)[-1].removesuffix(".txt")
        out.append({"cik": int(cik), "company": company, "form": form, "filed": filed, "accession": acc})
    return out


# ── 抓取 ──────────────────────────────────────────────────────────────

def _yahoo_url(sym: str) -> str:
    end = int(time.time()) + 86400
    return (YAHOO_CHART_URL.format(sym=urllib.parse.quote(sym, safe="")) +
            f"?period1=473385600&period2={end}&interval=1d&events=div%2Csplit")


def _ts(d: str) -> str:
    return f"{d}T00:00:00.000"


def find_invalid_benchmarks(conn: sqlite3.Connection) -> list[dict]:
    """掃描 us_benchmarks 中 value 非正或非有限之異常列（例如休市日來源回傳 0.0）。"""
    out: list[dict] = []
    for series, d, val in conn.execute("SELECT series, d, value FROM us_benchmarks ORDER BY series, d"):
        if _valid_positive_float(val) is None:
            out.append({"series": series, "date": d, "value": val})
    return out


def clean_invalid_benchmarks(conn: sqlite3.Connection) -> dict:
    """移除 us_benchmarks 中非正／非有限異常列並重算受影響序列之 us_benchmark_meta（與必要時之交易日曆）。"""
    bad = find_invalid_benchmarks(conn)
    if not bad:
        return {"removed_count": 0, "removed_rows": [], "updated_series": []}
    by_series: dict[str, list[str]] = {}
    for r in bad:
        by_series.setdefault(r["series"], []).append(r["date"])
    conn.executemany(
        "DELETE FROM us_benchmarks WHERE series=? AND d=?",
        [(r["series"], r["date"]) for r in bad],
    )
    updated: list[str] = []
    for series in sorted(by_series):
        mn, mx, cnt = conn.execute(
            "SELECT MIN(d), MAX(d), COUNT(*) FROM us_benchmarks WHERE series=?",
            (series,),
        ).fetchone()
        conn.execute(
            "UPDATE us_benchmark_meta SET first_date=?, last_date=?, n=? WHERE series=?",
            (mn, mx, cnt, series),
        )
        if series == "SP500TR":
            conn.executemany(
                "DELETE FROM us_trading_days WHERE d=?",
                [(d,) for d in by_series[series]],
            )
        updated.append(series)
    conn.commit()
    return {"removed_count": len(bad), "removed_rows": bad, "updated_series": updated}


def sync_benchmarks(conn: sqlite3.Connection, http: PublicHttp, *, today: str | None = None) -> dict:
    today = today or dt.date.today().isoformat()
    report = {}
    for key, spec in BENCHMARKS.items():
        if spec["src"] == "yahoo":
            url = _yahoo_url(spec["sym"])
            raw, meta = http.fetch(url, ttl=6 * 3600)
            rows = parse_yahoo_chart(raw, spec["field"])
            src = url
        else:
            form = {"id": spec["sym"], "startDate": _ts("1990-01-01"), "endDate": _ts(today), "timeOfDay": "EOD"}
            raw, meta = http.fetch(NASDAQ_HISTORY_URL, data=form, ttl=6 * 3600)
            rows = parse_nasdaq_history(raw)
            src = f"{NASDAQ_HISTORY_URL} POST id={spec['sym']}&startDate=1990-01-01&endDate={today}&timeOfDay=EOD"
        if not rows:
            raise PublicDataError(f"基準 {key} 回 0 筆：{src}")
        fat = meta["fetched_at"]
        conn.execute("DELETE FROM us_benchmarks WHERE series=?", (key,))
        conn.executemany("INSERT INTO us_benchmarks VALUES (?,?,?,?,?)", [(key, d, v, src, fat) for d, v in rows])
        note = {"DIA_ADJ": "Yahoo adjclose 會隨新股利回頭改寫，每次重抓都以 fetched_at 為版本",
                "SOX_PR": "價格報酬；XSOX 總報酬 2009-12 才開始，之前的費半只能用這條並註明不含息",
                "XSOX": "SOXX 2021-06 起改追 ICE 半導體指數，不當費半基準"}.get(key)
        conn.execute("INSERT OR REPLACE INTO us_benchmark_meta VALUES (?,?,?,?,?,?,?,?,?)",
                     (key, spec["label"], spec["kind"], rows[0][0], rows[-1][0], len(rows), src, fat, note))
        if key == "SP500TR":
            conn.execute("DELETE FROM us_trading_days")
            conn.executemany("INSERT INTO us_trading_days VALUES (?,?,?)", [(d, src, fat) for d, _ in rows])
        conn.commit()
        report[key] = {"first": rows[0][0], "last": rows[-1][0], "n": len(rows)}
        _log(f"基準 {key}：{rows[0][0]} ～ {rows[-1][0]}，{len(rows)} 筆")
    return report


def _month_iter(start: tuple[int, int], end: str):
    y, m = start
    while f"{y:04d}-{m:02d}" <= end[:7]:
        yield f"{y:04d}-{m:02d}"
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def sync_nasdaq_index(conn: sqlite3.Connection, http: PublicHttp, index_code: str, *, today: str | None = None) -> dict:
    today = today or dt.date.today().isoformat()
    days = trading_days(conn)
    if not days:
        raise PublicDataError("交易日曆是空的：先跑 --sync --only benchmarks（交易日取 ^SP500TR）")
    firsts = first_trading_days_by_month(days)
    snaps = []
    for ym in _month_iter(NASDAQ_INDEX_START[index_code], today):
        d = firsts.get(ym)
        if d is None or d > today:
            continue
        form = {"id": index_code, "tradeDate": _ts(d), "timeOfDay": "SOD"}
        past = d < (dt.date.fromisoformat(today) - dt.timedelta(days=7)).isoformat()
        raw, meta = http.fetch(NASDAQ_WEIGHTING_URL, data=form, ttl=None if past else 6 * 3600)
        rows = parse_nasdaq_weighting(raw)
        src = f"{NASDAQ_WEIGHTING_URL} POST id={index_code}&tradeDate={d}&timeOfDay=SOD"
        conn.execute("INSERT OR REPLACE INTO us_index_fetch_log VALUES (?,?,?,?,?)",
                     (index_code, d, len(rows), src, meta["fetched_at"]))
        if rows:
            names = {s: n for s, n in rows}
            snaps.append((d, sorted(names), names, src, meta["fetched_at"]))
    conn.commit()
    store_index(conn, index_code, snaps)
    rep = {"snapshots": len(snaps), "first": snaps[0][0] if snaps else None, "last": snaps[-1][0] if snaps else None}
    _log(f"{index_code}：{rep}")
    return rep


def sync_sp500(conn: sqlite3.Connection, http: PublicHttp) -> dict:
    api = (f"https://api.github.com/repos/{SP500_REPO}/commits?path={urllib.parse.quote(SP500_FILE)}&per_page=1")
    raw, _meta = http.fetch(api, ttl=6 * 3600)
    commits = json.loads(raw.decode("utf-8"))
    if not commits:
        raise PublicDataError(f"GitHub 查不到 {SP500_FILE} 的 commit")
    sha = commits[0]["sha"]
    commit_date = commits[0]["commit"]["committer"]["date"]
    url = f"https://raw.githubusercontent.com/{SP500_REPO}/{sha}/{urllib.parse.quote(SP500_FILE)}"
    raw, meta = http.fetch(url, ttl=None)  # 釘在 commit 上，內容不會變
    rows = parse_sp500_csv(raw.decode("utf-8"))
    fat = meta["fetched_at"]
    store_index(conn, "SP500", [(d, syms, None, url, fat) for d, syms in rows])
    conn.execute("INSERT OR REPLACE INTO us_sources VALUES (?,?,?,?,?)",
                 ("SP500", sha, (f"{SP500_REPO}（MIT）；commit 日期 {commit_date}；最後一筆名單 {rows[-1][0]}，"
                                 "之後的變動尚未納入"), url, fat))
    conn.commit()
    rep = {"snapshots": len(rows), "first": rows[0][0], "last": rows[-1][0], "commit": sha}
    _log(f"SP500：{rep}")
    return rep


def sync_djia(conn: sqlite3.Connection, http: PublicHttp) -> dict:
    q = {"action": "parse", "page": DJIA_PAGE, "prop": "wikitext|revid", "format": "json", "formatversion": "2"}
    url = WIKI_API + "?" + urllib.parse.urlencode(q)
    raw, meta = http.fetch(url, ttl=6 * 3600)
    data = json.loads(raw.decode("utf-8"))["parse"]
    revid = str(data.get("revid"))
    snaps, unmapped = djia_snapshots(parse_djia_wikitext(data["wikitext"]))
    page_url = f"https://en.wikipedia.org/w/index.php?title={DJIA_PAGE}&oldid={revid}"
    fat = meta["fetched_at"]
    store_index(conn, "DJIA", [(d, syms, names, page_url, fat) for d, syms, names in snaps])
    conn.execute("INSERT OR REPLACE INTO us_sources VALUES (?,?,?,?,?)",
                 ("DJIA", revid, (f"Wikipedia revid {revid}；經 MediaWiki API 解析 wikitext；代號由 us_universe.DJIA_TICKERS 對照；"
                                  f"對不到代號 {len(unmapped)} 筆"), page_url, fat))
    conn.commit()
    rep = {"snapshots": len(snaps), "first": snaps[0][0], "last": snaps[-1][0], "revid": revid,
           "unmapped": sorted({n for _d, n in unmapped})}
    _log(f"DJIA：{rep}")
    return rep


def sync_constituents(conn: sqlite3.Connection, http: PublicHttp, *, today: str | None = None) -> dict:
    return {"SP500": sync_sp500(conn, http), "DJIA": sync_djia(conn, http),
            "NDX": sync_nasdaq_index(conn, http, "NDX", today=today),
            "SOX": sync_nasdaq_index(conn, http, "SOX", today=today)}


def _quarter_of(d: dt.date) -> tuple[int, int]:
    return d.year, (d.month - 1) // 3 + 1


def store_sec_quarter(conn: sqlite3.Connection, quarter: str, rows: list[dict], days: list[str], *,
                      n_lines: int, complete: bool, source_url: str, fetched_at: str) -> int:
    recs, comps = [], {}
    for r in rows:
        avail, basis = next_trading_day(days, r["filed"])
        recs.append((r["accession"], r["cik"], r["form"], r["filed"], avail, basis, source_url, fetched_at))
        c = comps.get(r["cik"])
        if c is None or r["filed"] >= c[1]:
            comps[r["cik"]] = (r["company"], r["filed"])
    conn.executemany("INSERT OR REPLACE INTO us_sec_filings VALUES (?,?,?,?,?,?,?,?)", recs)
    conn.executemany(
        "INSERT INTO us_sec_companies VALUES (?,?,?,?,?) ON CONFLICT(cik) DO UPDATE SET "
        "name=excluded.name, last_filed=excluded.last_filed, source_url=excluded.source_url, "
        "fetched_at=excluded.fetched_at WHERE excluded.last_filed >= us_sec_companies.last_filed",
        [(cik, nm, f, source_url, fetched_at) for cik, (nm, f) in comps.items()])
    conn.execute("INSERT OR REPLACE INTO us_sec_index_files VALUES (?,?,?,?,?,?)",
                 (quarter, n_lines, len(recs), int(complete), source_url, fetched_at))
    conn.commit()
    return len(recs)


def refresh_avail_fallbacks(conn: sqlite3.Connection, days: list[str]) -> int:
    """日曆延長後，把先前退回「下一個平日」的可用日改用真正的下一個交易日。"""
    rows = conn.execute("SELECT accession, cik, filed FROM us_sec_filings WHERE avail_basis='next_weekday_fallback'"
                        ).fetchall()
    upd = []
    for acc, cik, filed in rows:
        avail, basis = next_trading_day(days, filed)
        if basis == "next_trading_day":
            upd.append((avail, basis, acc, cik))
    conn.executemany("UPDATE us_sec_filings SET avail_date=?, avail_basis=? WHERE accession=? AND cik=?", upd)
    conn.commit()
    return len(upd)


def sync_sec(conn: sqlite3.Connection, http: PublicHttp, *, from_year: int = 1999, today: str | None = None) -> dict:
    today_d = dt.date.fromisoformat(today) if today else dt.date.today()
    days = trading_days(conn)
    if not days:
        raise PublicDataError("交易日曆是空的：先跑 --sync --only benchmarks（交易日取 ^SP500TR）")
    cur_y, cur_q = _quarter_of(today_d)
    done = {r[0] for r in conn.execute("SELECT quarter FROM us_sec_index_files WHERE complete=1")}
    loaded, skipped = 0, 0
    for y in range(from_year, cur_y + 1):
        for q in range(1, 5):
            if (y, q) > (cur_y, cur_q):
                break
            key = f"{y}Q{q}"
            if key in done:
                skipped += 1
                continue
            url = SEC_INDEX_URL.format(year=y, q=q)
            raw, meta = http.fetch(url, store_cache=False)
            text = gzip.decompress(raw).decode("latin-1")
            rows = parse_sec_master(text)
            n = store_sec_quarter(conn, key, rows, days, n_lines=text.count("\n"), complete=(y, q) < (cur_y, cur_q),
                                  source_url=url, fetched_at=meta["fetched_at"])
            loaded += 1
            _log(f"SEC {key}：{n} 筆 10-K／10-Q 類申報")
    fixed = refresh_avail_fallbacks(conn, days)
    return {"quarters_loaded": loaded, "quarters_skipped": skipped, "fallback_fixed": fixed}


# ── 價格提供者介面 ────────────────────────────────────────────────────

@dataclass
class PricePanel:
    """價格面板：symbol → [(date, close 原始價, adj_close 總報酬還原價)]；delistings：symbol → 下市資訊。"""
    source: str
    prices: dict[str, list[tuple[str, float | None, float | None]]] = field(default_factory=dict)
    delistings: dict[str, dict] = field(default_factory=dict)

    def dates(self, symbol: str) -> list[str]:
        return [r[0] for r in self.prices.get(symbol, [])]

    def span(self) -> tuple[str | None, str | None]:
        ds = [r[0] for rows in self.prices.values() for r in rows]
        return (min(ds), max(ds)) if ds else (None, None)


class PriceProvider(Protocol):
    """價格來源轉接介面：給代號清單與日期區間，回傳含還原價與下市日的 PricePanel。

    之後接 QuantConnect 匯出、Norgate 或 Tiingo 時各寫一個實作；回測層只依賴這個介面。
    約定：close 是當日原始收盤（股價門檻、市值用），adj_close 是含息總報酬還原價（算報酬用）；
    下市股要出現在 delistings（delist_date、reason，有的話附 delist_return）。
    """
    name: str

    def get_prices(self, symbols: Iterable[str], start: str, end: str) -> PricePanel: ...


class CsvPriceProvider:
    """只讀本機 CSV：root/prices.csv（symbol,date,close,adj_close）、root/delistings.csv（symbol,delist_date,reason,delist_return，可省略）。"""
    name = "csv"

    def __init__(self, root: Path | str):
        self.root = Path(root)

    @staticmethod
    def _num(s: str | None) -> float | None:
        s = (s or "").strip()
        if not s:
            return None
        try:
            v = float(s)
        except ValueError:
            return None
        return v if math.isfinite(v) else None

    def get_prices(self, symbols: Iterable[str] | None, start: str, end: str) -> PricePanel:
        want = None if symbols is None else set(symbols)
        panel = PricePanel(source=f"csv:{self.root}")
        with open(self.root / "prices.csv", encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                sym, d = row["symbol"].strip(), row["date"].strip()
                if (want is not None and sym not in want) or not (start <= d <= end):
                    continue
                panel.prices.setdefault(sym, []).append((d, self._num(row.get("close")), self._num(row.get("adj_close"))))
        for rows in panel.prices.values():
            rows.sort()
        dl = self.root / "delistings.csv"
        if dl.exists():
            with open(dl, encoding="utf-8", newline="") as f:
                for row in csv.DictReader(f):
                    sym = row["symbol"].strip()
                    if want is None or sym in want:
                        panel.delistings[sym] = {"delist_date": row.get("delist_date") or None,
                                                 "reason": row.get("reason") or None,
                                                 "delist_return": self._num(row.get("delist_return"))}
        return panel


# ── Tiingo 免費 Starter EOD 轉接層（含下市股與 permaTicker 重複代號隔離） ────

def _valid_nonneg_float(val: object) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fv) or fv < 0.0:
        return None
    return fv


def parse_tiingo_supported_tickers(raw_zip: bytes) -> dict[str, list[dict]]:
    """解析 Tiingo 免金鑰公開 supported_tickers.zip，只留 USD 股票／ETF 並依 startDate 排序。"""
    out: dict[str, list[dict]] = {}
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        csv_name = next((n for n in zf.namelist() if n.lower().endswith(".csv")), zf.namelist()[0])
        with zf.open(csv_name) as f:
            for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")):
                ticker = (row.get("ticker") or "").strip().upper()
                ccy = (row.get("priceCurrency") or "").strip().upper()
                atype = (row.get("assetType") or "").strip()
                sd = (row.get("startDate") or "").strip()[:10]
                ed = (row.get("endDate") or "").strip()[:10]
                if not ticker or ccy != "USD" or atype.lower() not in ("stock", "etf", ""):
                    continue
                if not sd or not ed:
                    continue
                out.setdefault(ticker, []).append({
                    "ticker": ticker,
                    "exchange": (row.get("exchange") or "").strip(),
                    "assetType": atype or "Stock",
                    "startDate": sd,
                    "endDate": ed,
                })
    for rows in out.values():
        rows.sort(key=lambda r: (r["startDate"], r["endDate"]))
    return out


def _trim_trailing_stale_zero_volume(rows: list[dict]) -> list[dict]:
    """裁切已下市股尾端連續「成交量=0 且收盤價與前日完全平盤」之停牌殭屍尾段，使最後一筆對齊真實最後交易日。"""
    end = len(rows)
    while end >= 2:
        cur, prev = rows[end - 1], rows[end - 2]
        if cur.get("volume") == 0.0 and cur["close"] == prev["close"]:
            end -= 1
        else:
            break
    return rows[:end]


def parse_tiingo_prices(raw: bytes, *, trim_stale_tail: bool = True) -> list[dict]:
    """解析 Tiingo /tiingo/daily/{id}/prices JSON，僅保留 close 與 adjClose 皆嚴格正數且有限的列。"""
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, list):
        raise PublicDataError(f"Tiingo 價格回應格式非陣列：{str(data)[:160]}")
    by_date: dict[str, dict] = {}
    for row in data:
        if not isinstance(row, dict):
            continue
        d = (row.get("date") or "").strip()[:10]
        close = _valid_positive_float(row.get("close"))
        adj_close = _valid_positive_float(row.get("adjClose"))
        if not d or close is None or adj_close is None:
            continue
        by_date[d] = {
            "d": d,
            "open": _valid_positive_float(row.get("open")),
            "high": _valid_positive_float(row.get("high")),
            "low": _valid_positive_float(row.get("low")),
            "close": close,
            "adj_close": adj_close,
            "volume": _valid_nonneg_float(row.get("volume")),
            "div_cash": _valid_nonneg_float(row.get("divCash")) or 0.0,
            "split_factor": _valid_positive_float(row.get("splitFactor")) or 1.0,
        }
    ordered = [by_date[k] for k in sorted(by_date)]
    return _trim_trailing_stale_zero_volume(ordered) if trim_stale_tail else ordered


def _tiingo_candidates(catalog: dict[str, list[dict]], sym: str) -> list[dict]:
    u = sym.upper()
    cands = catalog.get(u) or catalog.get(u.replace(".", "-")) or catalog.get(u.replace("-", ".")) or []
    stocks = [c for c in cands if c["assetType"].lower() == "stock"]
    return stocks or cands


def _select_catalog_entry(cands: list[dict], need_start: str, need_end: str | None) -> tuple[dict | None, bool]:
    """從同一代號的候選區段選出覆蓋成員期間者；回傳 (matched_entry, needs_perma_ticker)。"""
    if not cands:
        return None, False
    # 剔除日取月初快照，可能比實際最後交易日晚 1~35 天；留 45 天容差比對覆蓋
    if need_end is not None:
        end_floor = (dt.date.fromisoformat(need_end) - dt.timedelta(days=45)).isoformat()
    else:
        end_floor = need_start
    best = None
    best_overlap = -1
    for entry in cands:
        es, ee = entry["startDate"], entry["endDate"]
        if need_end is not None and es > need_end:
            continue
        if ee < end_floor:
            continue
        ov_lo = max(es, need_start)
        ov_hi = min(ee, need_end or ee)
        if ov_hi < ov_lo:
            # 雖無直接日期重疊但仍在 45 天月底下市容差內（例如短命成分或 2016-01 起算）
            ov_days = 0
        else:
            ov_days = (dt.date.fromisoformat(ov_hi) - dt.date.fromisoformat(ov_lo)).days + 1
        if ov_days > best_overlap:
            best_overlap = ov_days
            best = entry
    if best is None:
        return None, False
    # 同代號有多筆區段且命中者並非最晚結束那一筆（例如舊 SNDK、舊 ALTR）→ 必須透過 permaTicker 隔離
    latest_end = max(c["endDate"] for c in cands)
    needs_perma = len(cands) > 1 and best["endDate"] < latest_end
    return best, needs_perma


def _choose_perma_ticker(search_rows: list[dict], lookup_ticker: str, entity_name: str | None,
                         *, expect_delisted: bool) -> dict | None:
    """從 /tiingo/utilities/search 回應中挑出最吻合目標歷史實體的 permaTicker 紀錄。"""
    lt = lookup_ticker.upper()
    exact = [
        r for r in search_rows
        if isinstance(r, dict)
        and (r.get("ticker") or "").strip().upper() == lt
        and (r.get("countryCode") or "").strip().upper() == "US"
        and (r.get("assetType") or "").strip().lower() in ("stock", "")
        and (r.get("permaTicker") or "").strip()
    ]
    if not exact:
        return None
    target_tokens = {w for w in _norm_name(entity_name or "").split()
                     if len(w) >= 3 and w not in ("inc", "corp", "corporation", "ltd", "llc", "plc", "group", "holdings")}

    def score(item: dict) -> tuple[int, int, str]:
        is_active = bool(item.get("isActive"))
        status_match = 1 if (not is_active if expect_delisted else is_active) else 0
        cand_tokens = set(_norm_name(item.get("name") or "").split())
        name_overlap = len(target_tokens & cand_tokens) if target_tokens else 0
        # 舊歷史實體在 Tiingo 系統的 permaTicker 數字序號較小，字串字典序反向作為 tie-breaker
        pt = (item.get("permaTicker") or "").strip()
        # 轉為反序鍵使較小序號排較前面：直接比較 (-status_match, -name_overlap, pt) 並取 min
        return (-status_match, -name_overlap, pt)

    return min(exact, key=score)


def fetch_tiingo_catalog(http: PublicHttp, *, force_refresh: bool = False) -> dict[str, list[dict]]:
    """下載並快取 Tiingo 免金鑰 supported_tickers.zip（7 天 TTL）。"""
    raw, _meta = http.fetch(TIINGO_SUPPORTED_TICKERS_URL, ttl=7 * 86400, force_refresh=force_refresh)
    return parse_tiingo_supported_tickers(raw)


def plan_tiingo_sync(
    conn: sqlite3.Connection,
    catalog: dict[str, list[dict]],
    index_codes: Iterable[str] = ("NDX", "SOX"),
    *,
    start: str = "2005-01-01",
    end: str | None = None,
    delisted_only: bool = False,
    force_refresh: bool = False,
) -> dict:
    """離線規劃 Tiingo 同步任務（零付配額呼叫）：依每個實體區段比對公開清單、改名對照與本機已快取狀態。"""
    end_d = end or dt.date.today().isoformat()
    delist_cutoff = (dt.date.fromisoformat(end_d) - dt.timedelta(days=30)).isoformat()
    codes = [c.strip().upper() for c in index_codes if c.strip()]
    placeholders = ",".join("?" for _ in codes)
    rows = conn.execute(
        f"SELECT symbol, name, start_date, end_date FROM us_index_members "
        f"WHERE index_code IN ({placeholders}) ORDER BY symbol, start_date",
        codes,
    ).fetchall()

    # 讀取本機已快取中繼資訊
    cached: dict[tuple[str, str], dict] = {}
    for sym, qid, pt, f_d, l_d, n_r, is_dl in conn.execute(
        "SELECT symbol, query_id, perma_ticker, first_date, last_date, n_rows, is_delisted "
        "FROM us_price_meta WHERE source='tiingo'"
    ):
        cached[(sym, qid)] = {
            "perma_ticker": pt, "first_date": f_d, "last_date": l_d, "n_rows": n_r, "is_delisted": bool(is_dl),
        }

    # 按 (symbol, lookup_ticker, catalog_start, catalog_end) 合併同實體的多段進出區間
    grouped: dict[tuple[str, str, str, str], dict] = {}
    unmatched: dict[str, dict] = {}
    for sym, name, s_d, e_d in rows:
        if e_d is not None and e_d < start:
            continue
        lookup = sym
        via_alias = False
        alias = US_TICKER_ALIASES.get(sym.upper())
        if alias and e_d is not None and e_d <= alias[1]:
            lookup = alias[0]
            via_alias = True
        cands = _tiingo_candidates(catalog, lookup)
        entry, needs_perma = _select_catalog_entry(cands, max(s_d, start), e_d)
        if entry is None and via_alias:
            # 若改名後對照未命中，退回原代號再試一次
            cands = _tiingo_candidates(catalog, sym)
            entry, needs_perma = _select_catalog_entry(cands, max(s_d, start), e_d)
            lookup = sym
            via_alias = False
        if entry is None:
            u_rec = unmatched.setdefault(sym, {"symbol": sym, "name": name or "", "start": s_d, "end": e_d})
            if name and not u_rec["name"]:
                u_rec["name"] = name
            u_rec["start"] = min(u_rec["start"], s_d)
            u_rec["end"] = None if (u_rec["end"] is None or e_d is None) else max(u_rec["end"], e_d)
            continue

        is_delisted_series = entry["endDate"] < delist_cutoff
        if delisted_only and not is_delisted_series and not via_alias:
            continue

        key = (sym, lookup, entry["startDate"], entry["endDate"])
        g = grouped.get(key)
        # 計算該實體實際應拉取的合法起訖日（回看均線 250 日需提前約 1 年緩衝，但不超出實體本身存續區間）
        buf_start = max(
            entry["startDate"],
            (dt.date.fromisoformat(max(s_d, start)) - dt.timedelta(days=400)).isoformat(),
        )
        # 若成員已退出指數，收斂 fetch_end 至退出日後 60 天，避免吸進多年後重用同代號之新公司／ETF 報價
        member_end_cap = (
            (dt.date.fromisoformat(e_d) + dt.timedelta(days=60)).isoformat()
            if e_d is not None else end_d
        )
        req_end = min(entry["endDate"], end_d, member_end_cap)
        if via_alias and alias:
            req_end = min(req_end, alias[1])
        if g is None:
            grouped[key] = {
                "symbol": sym,
                "lookup_ticker": lookup,
                "via_alias": via_alias,
                "entity_name": name or "",
                "member_start": max(s_d, start),
                "member_end": e_d,
                "catalog_start": entry["startDate"],
                "catalog_end": entry["endDate"],
                "fetch_start": buf_start,
                "fetch_end": req_end,
                "is_delisted": is_delisted_series,
                "needs_perma_ticker": needs_perma,
            }
        else:
            if name and not g["entity_name"]:
                g["entity_name"] = name
            g["member_start"] = min(g["member_start"], max(s_d, start))
            g["member_end"] = None if (g["member_end"] is None or e_d is None) else max(g["member_end"], e_d)
            g["fetch_start"] = min(g["fetch_start"], buf_start)
            g["fetch_end"] = max(g["fetch_end"], req_end)

    tasks: list[dict] = []
    skipped_cached = 0
    for item in sorted(grouped.values(), key=lambda x: (not x["is_delisted"], x["symbol"], x["catalog_start"])):
        # 檢查本機快取是否已涵蓋（下市股比對歷史終點、存續／改名股比對 fetch_end 容差）
        already = False
        if not force_refresh:
            target_cut = (dt.date.fromisoformat(item["fetch_end"]) - dt.timedelta(days=10)).isoformat()
            for (c_sym, _c_qid), meta in cached.items():
                if c_sym != item["symbol"] or meta["n_rows"] <= 0 or not meta["last_date"]:
                    continue
                if item["is_delisted"]:
                    # 已下市實體：最後交易日落於 catalog_end 鄰近或已涵蓋 member_end（容差 45 天內）即永久跳過
                    ld = dt.date.fromisoformat(meta["last_date"])
                    m_end = item.get("member_end")
                    covers_member_end = (
                        m_end is not None
                        and (dt.date.fromisoformat(m_end) - dt.timedelta(days=45)).isoformat()
                        <= meta["last_date"]
                        <= item["fetch_end"]
                    )
                    if (
                        abs((ld - dt.date.fromisoformat(item["catalog_end"])).days) <= 15
                        or covers_member_end
                    ):
                        already = True
                        break
                elif item["via_alias"]:
                    if abs((dt.date.fromisoformat(meta["last_date"]) - dt.date.fromisoformat(item["fetch_end"])).days) <= 15:
                        already = True
                        break
                else:
                    if meta["last_date"] >= target_cut:
                        already = True
                        break
        if already:
            skipped_cached += 1
            continue
        tasks.append(item)

    est_requests = sum(2 if t["needs_perma_ticker"] else 1 for t in tasks)
    return {
        "indexes": codes,
        "start": start,
        "end": end_d,
        "delisted_only": delisted_only,
        "total_matched_entities": len(grouped),
        "skipped_cached": skipped_cached,
        "pending_tasks": len(tasks),
        "pending_delisted": sum(1 for t in tasks if t["is_delisted"]),
        "pending_recycled_perma": [t["symbol"] for t in tasks if t["needs_perma_ticker"]],
        "pending_aliases": [f"{t['symbol']}->{t['lookup_ticker']}" for t in tasks if t["via_alias"]],
        "estimated_requests": est_requests,
        "unmatched_count": len(unmatched),
        "unmatched_sample": sorted(unmatched)[:25],
        "tasks": tasks,
    }


def _tiingo_token(api_key: str | None = None) -> str:
    tok = (api_key or os.getenv("TIINGO_API_KEY") or os.getenv("TIINGO_API_TOKEN") or "").strip()
    if not tok:
        raise PublicDataError(
            "缺少 Tiingo API Token：請設定環境變數 TIINGO_API_KEY（免費 Starter 方案 $0/月，免信用卡）"
        )
    return tok


def sync_tiingo_prices(
    conn: sqlite3.Connection,
    http: PublicHttp,
    *,
    index_codes: Iterable[str] = ("NDX", "SOX"),
    start: str = "2005-01-01",
    end: str | None = None,
    delisted_only: bool = False,
    max_requests: int = 40,
    api_key: str | None = None,
    catalog: dict[str, list[dict]] | None = None,
    force_refresh: bool = False,
) -> dict:
    """增量同步 Tiingo 免費 EOD 還原日 K 至 us_market.db（嚴守免費配額上限與 permaTicker 隔離）。"""
    token = _tiingo_token(api_key)
    auth_headers = {"Authorization": f"Token {token}", "Accept": "application/json"}
    cat = catalog if catalog is not None else fetch_tiingo_catalog(http)
    plan = plan_tiingo_sync(
        conn, cat, index_codes, start=start, end=end, delisted_only=delisted_only, force_refresh=force_refresh,
    )

    req_used = 0
    synced: list[dict] = []
    empty_or_404: list[str] = []
    rate_limited = False
    remaining = len(plan["tasks"])

    def _rows_cover_member(rows: list[dict], task: dict) -> bool:
        if not rows:
            return False
        m_start = task.get("member_start")
        m_end = task.get("member_end")
        first_d, last_d = rows[0]["d"], rows[-1]["d"]
        if m_end is not None and first_d > m_end:
            return False
        return not (m_start is not None and last_d < m_start)

    def _resolve_perma(task: dict) -> tuple[dict | None, bool, str | None]:
        nonlocal req_used
        search_url = TIINGO_SEARCH_URL + "?" + urllib.parse.urlencode({
            "query": task["lookup_ticker"],
            "includeDelisted": "true",
        })
        req_used += 1
        try:
            raw_s, _ = http.fetch(search_url, ttl=None, store_cache=False, headers=auth_headers)
            search_rows = json.loads(raw_s.decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                return None, True, None
            return None, False, f"search_http_{e.code}"
        picked = _choose_perma_ticker(
            search_rows if isinstance(search_rows, list) else [],
            task["lookup_ticker"],
            task["entity_name"],
            expect_delisted=task["is_delisted"],
        )
        if not picked:
            return None, False, "perma_not_found"
        return picked, False, None

    def _fetch_prices(qid: str, task: dict) -> tuple[list[dict], dict | None, bool, str | None]:
        nonlocal req_used
        qs = urllib.parse.urlencode({"startDate": task["fetch_start"], "endDate": task["fetch_end"]})
        url = TIINGO_PRICES_URL.format(query_id=urllib.parse.quote(qid, safe="")) + "?" + qs
        req_used += 1
        try:
            raw_p, meta = http.fetch(url, ttl=None, store_cache=False, headers=auth_headers)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                return [], None, True, None
            return [], None, False, f"http_{e.code}"
        rows = [
            r for r in parse_tiingo_prices(raw_p)
            if task["fetch_start"] <= r["d"] <= task["fetch_end"]
        ]
        return rows, meta, False, None

    for task in plan["tasks"]:
        needed = 2 if task["needs_perma_ticker"] else 1
        if req_used + needed > max_requests:
            break
        sym = task["symbol"]
        query_id = task["lookup_ticker"]
        perma_ticker = None
        entity_name = task["entity_name"] or None
        used_perma = False

        if task["needs_perma_ticker"]:
            picked, rl, err = _resolve_perma(task)
            if rl:
                rate_limited = True
                break
            if err or not picked:
                empty_or_404.append(f"{sym}:{err or 'perma_not_found'}")
                remaining -= 1
                continue
            perma_ticker = picked["permaTicker"]
            query_id = perma_ticker
            used_perma = True
            if picked.get("name"):
                entity_name = picked["name"]

        rows, meta, rl, err = _fetch_prices(query_id, task)
        if rl:
            rate_limited = True
            break

        # 隱性 Recycled Ticker / ETF 蓋台防呆：若直接以代號查回 0 筆或未覆蓋成員在榜期間，
        # 自動退回 permaTicker 重試一次，絕不把錯實體報價寫入資料庫。
        if (err or not _rows_cover_member(rows, task)) and not used_perma and (req_used + 2 <= max_requests):
            picked, rl2, err2 = _resolve_perma(task)
            if rl2:
                rate_limited = True
                break
            if picked and not err2:
                perma_ticker = picked["permaTicker"]
                query_id = perma_ticker
                used_perma = True
                if picked.get("name"):
                    entity_name = picked["name"]
                rows, meta, rl3, err = _fetch_prices(query_id, task)
                if rl3:
                    rate_limited = True
                    break

        if err:
            empty_or_404.append(f"{sym}({query_id}):{err}")
            remaining -= 1
            continue
        if not rows:
            empty_or_404.append(f"{sym}({query_id}):0_rows")
            remaining -= 1
            continue
        if not _rows_cover_member(rows, task):
            empty_or_404.append(f"{sym}({query_id}):range_mismatch")
            remaining -= 1
            continue

        fat = meta["fetched_at"]

        conn.executemany(
            "INSERT OR REPLACE INTO us_prices VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(sym, r["d"], r["open"], r["high"], r["low"], r["close"], r["adj_close"],
              r["volume"], r["div_cash"], r["split_factor"], "tiingo", query_id, fat) for r in rows],
        )
        first_d, last_d = rows[0]["d"], rows[-1]["d"]
        is_dl = int(task["is_delisted"])
        conn.execute(
            "INSERT OR REPLACE INTO us_price_meta VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (sym, query_id, "tiingo", entity_name, perma_ticker, first_d, last_d,
             len(rows), is_dl, last_d if is_dl else None, fat),
        )
        conn.commit()
        synced.append({
            "symbol": sym,
            "query_id": query_id,
            "rows": len(rows),
            "first": first_d,
            "last": last_d,
            "is_delisted": bool(is_dl),
            "via_alias": task["via_alias"],
        })
        remaining -= 1
        _log(f"Tiingo {sym}（query={query_id}）：{first_d} ～ {last_d}，{len(rows)} 筆"
             + (" [已下市]" if is_dl else ""))

    return {
        "indexes": plan["indexes"],
        "requests_used": req_used,
        "max_requests": max_requests,
        "rate_limited": rate_limited,
        "synced_count": len(synced),
        "synced": synced,
        "skipped_cached": plan["skipped_cached"],
        "empty_or_404": empty_or_404,
        "remaining_planned": remaining,
    }


class TiingoPriceProvider:
    """讀取本機 us_market.db 中 Tiingo EOD 還原日 K（100% 離線可用，符合 PriceProvider 介面）。"""
    name = "tiingo"

    def __init__(self, db_or_conn: Path | str | sqlite3.Connection = DEFAULT_DB):
        self._conn = db_or_conn if isinstance(db_or_conn, sqlite3.Connection) else None
        self._db_path = None if self._conn is not None else Path(db_or_conn)

    def get_prices(self, symbols: Iterable[str] | None, start: str, end: str) -> PricePanel:
        conn = self._conn if self._conn is not None else connect(self._db_path)
        close_after = self._conn is None
        try:
            want = None if symbols is None else sorted({s.strip().upper() for s in symbols if s.strip()})
            panel = PricePanel(source=f"tiingo:{self._db_path or ':memory:'}")
            if want is not None and not want:
                return panel
            if want is None:
                cur = conn.execute(
                    "SELECT symbol, d, close, adj_close FROM us_prices "
                    "WHERE source='tiingo' AND d>=? AND d<=? ORDER BY symbol, d",
                    (start, end),
                )
                meta_cur = conn.execute(
                    "SELECT symbol, delist_date, perma_ticker, entity_name FROM us_price_meta "
                    "WHERE source='tiingo' AND is_delisted=1 AND delist_date>=? AND delist_date<=? "
                    "ORDER BY symbol, last_date",
                    (start, end),
                )
            else:
                ph = ",".join("?" for _ in want)
                cur = conn.execute(
                    f"SELECT symbol, d, close, adj_close FROM us_prices "
                    f"WHERE source='tiingo' AND symbol IN ({ph}) AND d>=? AND d<=? ORDER BY symbol, d",
                    (*want, start, end),
                )
                meta_cur = conn.execute(
                    f"SELECT symbol, delist_date, perma_ticker, entity_name FROM us_price_meta "
                    f"WHERE source='tiingo' AND is_delisted=1 AND symbol IN ({ph}) "
                    f"AND delist_date>=? AND delist_date<=? ORDER BY symbol, last_date",
                    (*want, start, end),
                )
            for sym, d, close, adj_close in cur:
                panel.prices.setdefault(sym, []).append((d, close, adj_close))
            for sym, dl_date, pt, ename in meta_cur:
                panel.delistings[sym] = {
                    "delist_date": dl_date,
                    "reason": "delisted_or_acquired",
                    "delist_return": None,
                    "perma_ticker": pt,
                    "entity_name": ename,
                }
            return panel
        finally:
            if close_after:
                conn.close()


# ── Yahoo Finance 免金鑰存活股／ETF OHLC 同步與雙源合併提供者 ──────────────

_UPSERT_YAHOO_SQL = """
INSERT INTO us_prices (
    symbol, d, open, high, low, close, adj_close,
    volume, div_cash, split_factor, source, query_id, fetched_at
) VALUES (?,?,?,?,?,?,?,?,?,?,'yahoo',?,?)
ON CONFLICT(symbol, d) DO UPDATE SET
    open=excluded.open,
    high=excluded.high,
    low=excluded.low,
    close=excluded.close,
    adj_close=excluded.adj_close,
    volume=excluded.volume,
    div_cash=excluded.div_cash,
    split_factor=excluded.split_factor,
    source='yahoo',
    query_id=excluded.query_id,
    fetched_at=excluded.fetched_at
WHERE us_prices.source != 'tiingo'
"""


def _yahoo_ohlc_url(query_sym: str, *, start_date: str = "1993-01-01", end_date: str | None = None) -> str:
    p1 = max(0, int(dt.datetime.fromisoformat(f"{start_date}T00:00:00+00:00").timestamp()))
    if end_date:
        p2 = int(dt.datetime.fromisoformat(f"{end_date}T23:59:59+00:00").timestamp()) + 86400
    else:
        p2 = int(time.time()) + 86400
    return (
        YAHOO_CHART_URL.format(sym=urllib.parse.quote(query_sym, safe=""))
        + f"?period1={p1}&period2={p2}&interval=1d&events=div%2Csplit"
    )


def _trim_after_long_gap(rows: list[dict], *, max_gap_days: int = 180) -> list[dict]:
    """對早已退出指數之歷史代號，若中間出現超過 max_gap_days 之停牌斷層（下市後多年被借殼重用），截斷於斷層前。"""
    if len(rows) <= 1:
        return rows
    for i in range(1, len(rows)):
        d_prev = dt.date.fromisoformat(rows[i - 1]["d"])
        d_cur = dt.date.fromisoformat(rows[i]["d"])
        if (d_cur - d_prev).days > max_gap_days:
            return rows[:i]
    return rows


def sync_yahoo_prices(
    conn: sqlite3.Connection,
    http: PublicHttp,
    *,
    index_codes: Iterable[str] = ("NDX", "SOX"),
    etfs: Iterable[str] = ("SPY", "QQQ"),
    start: str = "2005-01-01",
    end: str | None = None,
    active_only: bool = False,
    force_refresh: bool = False,
    fresh_ttl_seconds: int = 1800,
) -> dict:
    """免金鑰透過 PublicHttp 白名單與節流同步 Yahoo Finance 存活股／墮落天使與 ETF 日 K 至 us_prices。

    防呆契約：
    1. 絕不覆蓋 `source='tiingo'` 之已下市／改名實體列（如 SNDK 舊段 1995-2016 為 Tiingo、新段 2025-2026 為 Yahoo 可依日期分區共存）。
    2. 已退出指數且不在現行名單之舊代號：若 Tiingo 已有紀錄或屬純改名舊代號則直接跳過；若 Yahoo 首筆日期晚於退出日（同名新 ETF／新殼股）則整檔拒收。
    3. 已有 Yahoo 底倉（>= 260 筆）時預設先增量抓近 20 天；若重疊日 adj_close 比例變動 > 1e-4（新除息或拆股）自動重抓全段刷新 source='yahoo'。
    """
    end_d = end or dt.date.today().isoformat()
    stock_buf_start = (dt.date.fromisoformat(start) - dt.timedelta(days=400)).isoformat()
    etf_list = sorted({s.strip().upper() for s in etfs if s and s.strip()})
    etf_set = set(etf_list)
    codes = [c.strip().upper() for c in index_codes if c and c.strip()]

    member_info: dict[str, dict] = {}
    if codes:
        ph = ",".join("?" for _ in codes)
        for sym_raw, name, s_d, e_d in conn.execute(
            f"SELECT symbol, name, start_date, end_date FROM us_index_members "
            f"WHERE index_code IN ({ph}) ORDER BY symbol, start_date",
            codes,
        ):
            sym = str(sym_raw).strip().upper()
            if not sym or sym.startswith("UNMAPPED:"):
                continue
            info = member_info.setdefault(
                sym,
                {"is_active": False, "min_start": s_d, "max_end": e_d, "entity_name": name or ""},
            )
            info["min_start"] = min(info["min_start"], s_d)
            if e_d is None:
                info["is_active"] = True
                info["max_end"] = None
            elif not info["is_active"] and info["max_end"] is not None:
                info["max_end"] = max(info["max_end"], e_d)
            if name:
                info["entity_name"] = name

    tiingo_covered = {
        str(r[0]).upper()
        for r in conn.execute("SELECT DISTINCT symbol FROM us_price_meta WHERE source='tiingo' AND n_rows > 0")
    }
    yahoo_meta: dict[str, dict] = {}
    for sym_r, qid_r, f_d, l_d, n_r, fat_r in conn.execute(
        "SELECT symbol, query_id, first_date, last_date, n_rows, fetched_at FROM us_price_meta WHERE source='yahoo'"
    ):
        yahoo_meta[str(sym_r).upper()] = {
            "query_id": qid_r,
            "first_date": f_d,
            "last_date": l_d,
            "n_rows": int(n_r or 0),
            "fetched_at": fat_r or "",
        }

    targets: list[dict] = []
    for esym in etf_list:
        targets.append(
            {
                "symbol": esym,
                "query_id": esym.replace(".", "-"),
                "is_etf": True,
                "is_active": True,
                "max_end": None,
                "entity_name": f"ETF {esym}",
                "full_start": "1993-01-01",
            }
        )

    skipped_tiingo_covered = 0
    skipped_alias_retired = 0
    for sym in sorted(member_info):
        if sym in etf_set:
            continue
        inf = member_info[sym]
        if active_only and not inf["is_active"]:
            continue
        if not inf["is_active"]:
            max_end = inf["max_end"] or ""
            if max_end < start:
                continue
            if sym in tiingo_covered:
                skipped_tiingo_covered += 1
                continue
            alias = US_TICKER_ALIASES.get(sym)
            if alias and max_end <= alias[1]:
                skipped_alias_retired += 1
                continue
        targets.append(
            {
                "symbol": sym,
                "query_id": sym.replace(".", "-"),
                "is_etf": False,
                "is_active": bool(inf["is_active"]),
                "max_end": inf["max_end"],
                "entity_name": inf["entity_name"] or sym,
                "full_start": stock_buf_start,
            }
        )

    now_dt = dt.datetime.now()
    req_used = 0
    synced: list[dict] = []
    skipped_fresh = 0
    rejected_recycled: list[str] = []
    empty_or_404: list[str] = []
    rate_limited = False

    def _fetch_yahoo_rows(qid: str, s_from: str) -> tuple[list[dict], str | None, bool, str | None]:
        nonlocal req_used
        url = _yahoo_ohlc_url(qid, start_date=s_from, end_date=end_d)
        req_used += 1
        try:
            raw_y, meta_y = http.fetch(url, ttl=None, store_cache=False)
            rows_y = [r for r in parse_yahoo_ohlc(raw_y) if s_from <= r["d"] <= end_d]
            return rows_y, meta_y["fetched_at"], False, None
        except urllib.error.HTTPError as e:
            if e.code == 429:
                return [], None, True, None
            return [], None, False, f"http_{e.code}"
        except PublicDataError as e:
            return [], None, False, f"empty:{str(e)[:60]}"

    for item in targets:
        sym = item["symbol"]
        qid = item["query_id"]
        ym = yahoo_meta.get(sym)
        if not force_refresh and ym and ym["n_rows"] > 0 and fresh_ttl_seconds > 0 and ym["fetched_at"]:
            try:
                age = (now_dt - dt.datetime.fromisoformat(ym["fetched_at"])).total_seconds()
                if 0 <= age < fresh_ttl_seconds:
                    skipped_fresh += 1
                    continue
            except ValueError:
                pass

        do_incremental = (
            not force_refresh
            and ym is not None
            and ym["n_rows"] >= 260
            and bool(ym["last_date"])
        )
        need_full_wipe_yahoo = force_refresh

        if do_incremental:
            assert ym is not None
            inc_start = (dt.date.fromisoformat(ym["last_date"]) - dt.timedelta(days=20)).isoformat()
            rows, fat, rl, err = _fetch_yahoo_rows(qid, inc_start)
            if rl:
                rate_limited = True
                break
            if not err and rows:
                existing_adj = dict(
                    conn.execute(
                        "SELECT d, adj_close FROM us_prices WHERE symbol=? AND source='yahoo' AND d>=?",
                        (sym, inc_start),
                    ).fetchall()
                )
                adj_drifted = False
                for r in rows:
                    old_adj = existing_adj.get(r["d"])
                    if old_adj and old_adj > 0 and abs(r["adj_close"] / float(old_adj) - 1.0) > 1e-4:
                        adj_drifted = True
                        break
                if adj_drifted:
                    # 偵測到新除息或股票分割導致 Yahoo 歷史 adj_close 重算 → 全段重刷 source='yahoo'
                    rows, fat, rl, err = _fetch_yahoo_rows(qid, item["full_start"])
                    if rl:
                        rate_limited = True
                        break
                    need_full_wipe_yahoo = True
        else:
            rows, fat, rl, err = _fetch_yahoo_rows(qid, item["full_start"])
            if rl:
                rate_limited = True
                break

        if err:
            empty_or_404.append(f"{sym}({qid}):{err}")
            continue
        if not rows:
            empty_or_404.append(f"{sym}({qid}):0_rows")
            continue

        if not item["is_active"] and not item["is_etf"] and item["max_end"]:
            if rows[0]["d"] > item["max_end"]:
                rejected_recycled.append(f"{sym}@{rows[0]['d']}>{item['max_end']}")
                continue
            rows = _trim_after_long_gap(rows, max_gap_days=180)

        fat_str = fat or _now()
        if need_full_wipe_yahoo:
            conn.execute("DELETE FROM us_prices WHERE symbol=? AND source='yahoo'", (sym,))

        conn.executemany(
            _UPSERT_YAHOO_SQL,
            [
                (
                    sym,
                    r["d"],
                    r["open"],
                    r["high"],
                    r["low"],
                    r["close"],
                    r["adj_close"],
                    r["volume"],
                    r["div_cash"],
                    r["split_factor"],
                    qid,
                    fat_str,
                )
                for r in rows
            ],
        )
        y_first, y_last, y_cnt = conn.execute(
            "SELECT MIN(d), MAX(d), COUNT(*) FROM us_prices WHERE symbol=? AND source='yahoo'",
            (sym,),
        ).fetchone()
        if y_cnt and y_cnt > 0:
            conn.execute(
                "INSERT OR REPLACE INTO us_price_meta VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (sym, qid, "yahoo", item["entity_name"], None, y_first, y_last, int(y_cnt), 0, None, fat_str),
            )
        conn.commit()
        synced.append(
            {
                "symbol": sym,
                "query_id": qid,
                "upserted_rows": len(rows),
                "total_yahoo_rows": int(y_cnt or 0),
                "first": y_first,
                "last": y_last,
                "incremental": do_incremental and not need_full_wipe_yahoo,
            }
        )

    _log(
        f"Yahoo 同步完成：寫入 {len(synced)} 檔（請求 {req_used} 次，近期快取略過 {skipped_fresh} 檔，"
        f"Tiingo 已涵蓋舊股略過 {skipped_tiingo_covered} 檔，拒收借殼重用 {len(rejected_recycled)} 檔）"
    )
    return {
        "indexes": codes,
        "etfs": etf_list,
        "active_only": active_only,
        "requests_used": req_used,
        "rate_limited": rate_limited,
        "synced_count": len(synced),
        "synced": synced,
        "skipped_fresh": skipped_fresh,
        "skipped_tiingo_covered": skipped_tiingo_covered,
        "skipped_alias_retired": skipped_alias_retired,
        "rejected_recycled": rejected_recycled,
        "empty_or_404": empty_or_404,
    }


class CombinedUsPriceProvider:
    """讀取本機 us_market.db 中 Tiingo + Yahoo 雙源合併日 K（同日 Tiingo 優先，100% 離線可用）。"""
    name = "tiingo+yahoo"

    def __init__(self, db_or_conn: Path | str | sqlite3.Connection = DEFAULT_DB):
        self._conn = db_or_conn if isinstance(db_or_conn, sqlite3.Connection) else None
        self._db_path = None if self._conn is not None else Path(db_or_conn)

    def get_prices(self, symbols: Iterable[str] | None, start: str, end: str) -> PricePanel:
        conn = self._conn if self._conn is not None else connect(self._db_path)
        close_after = self._conn is None
        try:
            want = None if symbols is None else sorted({s.strip().upper() for s in symbols if s.strip()})
            panel = PricePanel(source=f"tiingo+yahoo:{self._db_path or ':memory:'}")
            if want is not None and not want:
                return panel
            if want is None:
                cur = conn.execute(
                    "SELECT symbol, d, close, adj_close, source FROM us_prices "
                    "WHERE source IN ('tiingo', 'yahoo') AND d>=? AND d<=? "
                    "ORDER BY symbol, d, CASE WHEN source='tiingo' THEN 0 ELSE 1 END",
                    (start, end),
                )
                meta_cur = conn.execute(
                    "SELECT symbol, delist_date, perma_ticker, entity_name FROM us_price_meta "
                    "WHERE is_delisted=1 AND delist_date>=? AND delist_date<=? "
                    "ORDER BY symbol, last_date",
                    (start, end),
                )
            else:
                ph = ",".join("?" for _ in want)
                cur = conn.execute(
                    f"SELECT symbol, d, close, adj_close, source FROM us_prices "
                    f"WHERE source IN ('tiingo', 'yahoo') AND symbol IN ({ph}) AND d>=? AND d<=? "
                    f"ORDER BY symbol, d, CASE WHEN source='tiingo' THEN 0 ELSE 1 END",
                    (*want, start, end),
                )
                meta_cur = conn.execute(
                    f"SELECT symbol, delist_date, perma_ticker, entity_name FROM us_price_meta "
                    f"WHERE is_delisted=1 AND symbol IN ({ph}) "
                    f"AND delist_date>=? AND delist_date<=? ORDER BY symbol, last_date",
                    (*want, start, end),
                )
            seen_day: set[tuple[str, str]] = set()
            for sym, d, close, adj_close, _src in cur:
                key = (str(sym).upper(), str(d))
                if key in seen_day:
                    continue
                seen_day.add(key)
                panel.prices.setdefault(key[0], []).append((key[1], close, adj_close))
            for sym, dl_date, pt, ename in meta_cur:
                panel.delistings[str(sym).upper()] = {
                    "delist_date": dl_date,
                    "reason": "delisted_or_acquired",
                    "delist_return": None,
                    "perma_ticker": pt,
                    "entity_name": ename,
                }
            return panel
        finally:
            if close_after:
                conn.close()


def survivorship_check(conn: sqlite3.Connection, index_code: str, panel: PricePanel, start: str, end: str,
                       *, tolerance_days: int = 10) -> dict:
    """被剔除的成分股中，有幾成在價格面板裡找得到價格（剔除前 tolerance_days 天內有報價才算找得到）。

    另外比照 backtest-bias 的思路回報面板裡「期間內死掉」（最後報價早於面板尾端）的檔數；
    長區間內死掉 0 檔，幾乎可以斷定面板只有存活者。
    """
    removed = removed_members(conn, index_code, start, end)
    found, missing, by_year = [], [], {}
    for iv in removed:
        ds = panel.dates(iv["symbol"])
        lo = (dt.date.fromisoformat(iv["end_date"]) - dt.timedelta(days=tolerance_days)).isoformat()
        ok = any(lo <= d < iv["end_date"] for d in ds)
        (found if ok else missing).append(iv)
        y = by_year.setdefault(iv["end_date"][:4], [0, 0])
        y[0] += 1
        y[1] += int(ok)
    p_start, p_end = panel.span()
    dead = []
    if p_end:
        cut = (dt.date.fromisoformat(p_end) - dt.timedelta(days=tolerance_days)).isoformat()
        dead = sorted(s for s, rows in panel.prices.items() if rows and rows[-1][0] < cut)
    n = len(removed)
    ratio = (len(found) / n) if n else None
    span_days = (dt.date.fromisoformat(p_end) - dt.date.fromisoformat(p_start)).days if p_start else 0
    warnings = []
    if ratio is not None and ratio < 0.9:
        warnings.append(f"被剔除成分股只找得到 {ratio:.0%} 的價格，回測會有存活偏誤")
    if span_days >= 365 and not dead:
        warnings.append("面板超過一年卻沒有任何一檔中途消失，疑似只有存活者")
    return {"index": index_code, "start": start, "end": end, "removed": n, "found": len(found), "ratio": ratio,
            "by_year": {k: {"removed": v[0], "found": v[1], "ratio": v[1] / v[0]} for k, v in sorted(by_year.items())},
            "missing": [m["symbol"] + "@" + m["end_date"] for m in missing],
            "panel_span": [p_start, p_end], "panel_symbols": len(panel.prices), "panel_dead": len(dead),
            "panel_delistings": len(panel.delistings), "warnings": warnings}


# ── 狀態 ──────────────────────────────────────────────────────────────

def djia_month_check(conn: sqlite3.Connection, *, from_ym: tuple[int, int] = DJIA_CHECK_FROM,
                     today: str | None = None) -> dict:
    today = today or dt.date.today().isoformat()
    firsts = first_trading_days_by_month(trading_days(conn))
    bad, n = [], 0
    for ym in _month_iter(from_ym, today):
        d = firsts.get(ym)
        if d is None or d > today:
            continue
        n += 1
        syms = members_on(conn, "DJIA", d)
        cnt = len(syms) if syms is not None else 0
        unm = [s for s in (syms or []) if s.startswith("UNMAPPED:")]
        if cnt != 30 or unm:
            bad.append({"month": ym, "date": d, "n": cnt, "unmapped": unm})
    return {"months": n, "bad": bad}


def status(conn: sqlite3.Connection, *, today: str | None = None) -> dict:
    out: dict = {"db": None, "tables": {}}
    for t in ("us_trading_days", "us_index_snapshots", "us_index_members", "us_index_fetch_log", "us_benchmarks",
              "us_benchmark_meta", "us_sec_filings", "us_sec_companies", "us_sec_index_files", "us_sources",
              "us_prices", "us_price_meta"):
        n, fat = conn.execute(f"SELECT COUNT(*), MAX(fetched_at) FROM {t}").fetchone()
        out["tables"][t] = {"rows": n, "last_fetched": fat}
    d0, d1 = conn.execute("SELECT MIN(d), MAX(d) FROM us_trading_days").fetchone()
    out["tables"]["us_trading_days"].update(first=d0, last=d1)
    idx = {}
    for code in ("SP500", "NDX", "SOX", "DJIA"):
        r = conn.execute("SELECT COUNT(*), MIN(snap_date), MAX(snap_date), MIN(n), MAX(n), MAX(fetched_at) "
                         "FROM us_index_snapshots WHERE index_code=?", (code,)).fetchone()
        rm = conn.execute("SELECT COUNT(*), COUNT(DISTINCT symbol) FROM us_index_members WHERE index_code=? "
                          "AND end_date IS NOT NULL", (code,)).fetchone()
        info = {"snapshots": r[0], "first": r[1], "last": r[2], "min_n": r[3], "max_n": r[4], "last_fetched": r[5],
                "removed_intervals": rm[0], "removed_symbols": rm[1]}
        if code in NASDAQ_INDEX_START:
            empty = [x[0] for x in conn.execute("SELECT request_date FROM us_index_fetch_log WHERE index_code=? AND n=0 "
                                                "ORDER BY request_date", (code,))]
            info["empty_before_first"] = [d for d in empty if r[1] and d < r[1]]
            info["gaps_after_first"] = [d for d in empty if r[1] and d > r[1]]
        src = conn.execute("SELECT version, note, source_url FROM us_sources WHERE item=?", (code,)).fetchone()
        if src:
            info["source"] = {"version": src[0], "note": src[1], "url": src[2]}
        idx[code] = info
    out["indexes"] = idx
    out["djia_month_check"] = djia_month_check(conn, today=today)
    out["benchmarks"] = [dict(zip(("series", "label", "kind", "first", "last", "n", "source_url", "fetched_at", "note"), r))
                         for r in conn.execute("SELECT * FROM us_benchmark_meta ORDER BY series")]
    out["invalid_benchmarks"] = find_invalid_benchmarks(conn)
    starts = [b["first"] for b in out["benchmarks"] if b["series"] in CORE_TR_SERIES]
    out["common_start"] = max(starts) if len(starts) == len(CORE_TR_SERIES) else None
    sec = conn.execute("SELECT COUNT(*), MIN(filed), MAX(filed), COUNT(DISTINCT cik), "
                       "SUM(avail_basis='next_weekday_fallback') FROM us_sec_filings").fetchone()
    q = conn.execute("SELECT MIN(quarter), MAX(quarter), COUNT(*), SUM(complete) FROM us_sec_index_files").fetchone()
    forms = dict(conn.execute("SELECT form, COUNT(*) FROM us_sec_filings GROUP BY form ORDER BY 2 DESC").fetchall())
    out["sec"] = {"filings": sec[0], "first_filed": sec[1], "last_filed": sec[2], "ciks": sec[3],
                  "avail_fallback": sec[4] or 0, "quarters": {"first": q[0], "last": q[1], "n": q[2], "complete": q[3]},
                  "forms": forms}
    pr = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(d), MAX(d), MAX(fetched_at) FROM us_prices"
    ).fetchone()
    dl_n = conn.execute("SELECT COUNT(DISTINCT symbol) FROM us_price_meta WHERE is_delisted=1").fetchone()[0]
    by_src = {}
    for src_name, cnt_r, sym_r, f_r, l_r, fat_r in conn.execute(
        "SELECT source, COUNT(*), COUNT(DISTINCT symbol), MIN(d), MAX(d), MAX(fetched_at) "
        "FROM us_prices GROUP BY source ORDER BY source"
    ):
        by_src[src_name] = {
            "rows": cnt_r,
            "symbols": sym_r,
            "first": f_r,
            "last": l_r,
            "last_fetched": fat_r,
        }
    out["prices"] = {
        "rows": pr[0], "symbols": pr[1], "delisted_symbols": dl_n,
        "first": pr[2], "last": pr[3], "last_fetched": pr[4],
        "by_source": by_src,
    }
    return out


def print_status(st: dict) -> None:
    print("# 美股回測資料（us_market.db）狀態")
    if st.get("db"):
        print(f"資料庫：{st['db']['path']}（{st['db']['mb']:.1f} MB）")
    print("\n## 各表筆數與最後抓取時間")
    for t, v in st["tables"].items():
        extra = f"，{v['first']} ～ {v['last']}" if v.get("first") else ""
        print(f"- {t}：{v['rows']:,} 列{extra}，最後抓取 {v['last_fetched'] or '無'}")
    print("\n## 指數成分股（PIT 名單）")
    for code, v in st["indexes"].items():
        print(f"- {code} {INDEX_LABELS[code]}：名單 {v['snapshots']} 份，{v['first'] or '無'} ～ {v['last'] or '無'}，"
              f"每份 {v['min_n']} ～ {v['max_n']} 檔；被剔除區間 {v['removed_intervals']} 段（{v['removed_symbols']} 個代號）；"
              f"最後抓取 {v['last_fetched'] or '無'}")
        if "empty_before_first" in v:
            emp = v["empty_before_first"]
            print(f"    第一份之前回 0 筆的月份：{', '.join(emp) if emp else '無'}"
                  + ("（SOX 2004-09 以前缺）" if code == "SOX" else ""))
            print(f"    第一份之後的空月份：{', '.join(v['gaps_after_first']) if v['gaps_after_first'] else '無'}")
        if v.get("source"):
            print(f"    來源：{v['source']['url']}（版本 {v['source']['version']}）；{v['source']['note']}")
    dj = st["djia_month_check"]
    print(f"\n## 道瓊每月 30 檔檢查（{DJIA_CHECK_FROM[0]}-{DJIA_CHECK_FROM[1]:02d} 起每月第一個交易日）")
    if dj["bad"]:
        print(f"- {dj['months']} 個月中 {len(dj['bad'])} 個月不是剛好 30 檔或有對不到代號：")
        for b in dj["bad"][:40]:
            print(f"    {b['month']}（{b['date']}）：{b['n']} 檔 {b['unmapped'] or ''}")
    else:
        print(f"- {dj['months']} 個月全部剛好 30 檔，代號全部對得到")
    print("\n## 基準序列")
    for b in st["benchmarks"]:
        print(f"- {b['series']}（{b['label']}，{b['kind']}）：{b['first']} ～ {b['last']}，{b['n']:,} 筆；"
              f"來源 {b['source_url']}；抓取 {b['fetched_at']}" + (f"；註：{b['note']}" if b["note"] else ""))
    print(f"- 五條含息序列共同起點：{st['common_start'] or '尚未齊'}（受限於最晚起始的那條）")
    bad_bm = st.get("invalid_benchmarks") or []
    if bad_bm:
        sample = "、".join(f"{r['series']}@{r['date']}={r['value']}" for r in bad_bm[:10])
        print(f"- 基準異常列（<= 0 或非有限）：{len(bad_bm)} 筆（{sample}；可執行 --clean-benchmarks 清理）")
    else:
        print("- 基準數值健康檢查：0 筆異常（全部嚴格大於 0 且有限）")
    s = st["sec"]
    print("\n## SEC 財報可用日（EDGAR 季度索引 master.gz）")
    print(f"- 季度索引 {s['quarters']['n']} 季（{s['quarters']['first']} ～ {s['quarters']['last']}，完整季 {s['quarters']['complete']}）；"
          f"申報 {s['filings']:,} 筆、{s['ciks']:,} 家，申報日 {s['first_filed']} ～ {s['last_filed']}")
    print(f"- 可用日 = 申報日的下一個交易日；超出交易日曆尾端暫用下一個平日的：{s['avail_fallback']} 筆")
    if s["forms"]:
        print("- 表單分布：" + "、".join(f"{k} {v:,}" for k, v in list(s["forms"].items())[:12]))
    pr = st.get("prices") or {}
    if pr.get("rows"):
        print("\n## 本機美股個股與 ETF 還原日 K（us_prices：Tiingo 下市股 ＋ Yahoo 免金鑰存活股／ETF）")
        print(f"- 合計已快取 {pr['symbols']:,} 檔（其中已下市／併購 {pr['delisted_symbols']:,} 檔），"
              f"共 {pr['rows']:,} 筆（{pr['first']} ～ {pr['last']}），最後抓取 {pr['last_fetched'] or '無'}")
        for src_k, sv in (pr.get("by_source") or {}).items():
            print(f"  - source={src_k}：{sv['symbols']:,} 檔、{sv['rows']:,} 筆（{sv['first']} ～ {sv['last']}），最後抓取 {sv['last_fetched']}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="美股回測資料轉接層：PIT 成分股、基準總報酬、SEC 財報可用日、Tiingo＋Yahoo 雙源日 K")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--sync", action="store_true", help="抓取資料寫進 private/data/us_market.db（免金鑰，溫和限流）")
    g.add_argument("--status", action="store_true", help="列出各表筆數、起訖、最後抓取時間與檢查結果")
    g.add_argument("--clean-benchmarks", action="store_true", help="清除 us_benchmarks 中非正或非有限異常列並重算中繼統計")
    g.add_argument("--tiingo-plan", action="store_true", help="免金鑰比對 Tiingo 公開代號清單與本機缺口，列出待補檔數與估計請求數")
    g.add_argument("--sync-tiingo", action="store_true", help="以 TIINGO_API_KEY（免費 Starter $0/月）增量補齊美股個股與已下市股日 K")
    g.add_argument("--sync-yahoo", action="store_true", help="免金鑰同步 Yahoo Finance 存活股／墮落天使與 SPY/QQQ OHLC（絕不覆蓋 source='tiingo'）")
    ap.add_argument("--only", default="benchmarks,constituents,sec",
                    help="--sync 時只抓哪幾塊（逗號分隔：benchmarks、constituents、sec）；constituents 與 sec 需要先有 benchmarks 的交易日曆")
    ap.add_argument("--index", default="NDX,SOX", help="--tiingo-plan / --sync-tiingo / --sync-yahoo 目標指數（逗號分隔，預設 NDX,SOX）")
    ap.add_argument("--etfs", default="SPY,QQQ", help="--sync-yahoo 同步之基準 ETF 清單（逗號分隔，預設 SPY,QQQ）")
    ap.add_argument("--active-only", action="store_true", help="--sync-yahoo 僅同步現行在榜成分股與指定 ETF（供日常紙上帳本快速增量更新）")
    ap.add_argument("--force-refresh", action="store_true", help="忽略近期快取強制重抓全段（仍嚴格保護 source='tiingo' 不被覆蓋）")
    ap.add_argument("--start", default="2005-01-01", help="個股歷史起始日（預設 2005-01-01）")
    ap.add_argument("--delisted-only", action="store_true", help="僅補已下市／併購與改名股（節省免費額度）")
    ap.add_argument("--max-requests", type=int, default=40, help="單次 --sync-tiingo 最多送出幾次 HTTP 請求（免費每小時上限 50，預設 40）")
    ap.add_argument("--sec-from-year", type=int, default=1999, help="SEC 季度索引從哪一年開始（預設 1999）")
    ap.add_argument("--db", default=None, help="資料庫路徑（預設 private/data/us_market.db）")
    ap.add_argument("--json", action="store_true", help="以 JSON 輸出")
    a = ap.parse_args(argv)

    db = Path(a.db) if a.db else DEFAULT_DB
    conn = connect(db)
    try:
        if a.sync:
            parts = {p.strip() for p in a.only.split(",") if p.strip()}
            unknown = parts - {"benchmarks", "constituents", "sec"}
            if unknown:
                ap.error(f"--only 不認得：{', '.join(sorted(unknown))}")
            http = PublicHttp()
            if "benchmarks" in parts:
                sync_benchmarks(conn, http)
            if "constituents" in parts:
                sync_constituents(conn, http)
            if "sec" in parts:
                _log(f"SEC：{sync_sec(conn, http, from_year=a.sec_from_year)}")
            return 0
        if a.clean_benchmarks:
            res = clean_invalid_benchmarks(conn)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if a.tiingo_plan:
            http = PublicHttp()
            cat = fetch_tiingo_catalog(http)
            idxs = [x.strip().upper() for x in a.index.split(",") if x.strip()]
            plan = plan_tiingo_sync(conn, cat, idxs, start=a.start, delisted_only=a.delisted_only)
            out = {k: v for k, v in plan.items() if k != "tasks"}
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        if a.sync_tiingo:
            http = PublicHttp()
            idxs = [x.strip().upper() for x in a.index.split(",") if x.strip()]
            rep = sync_tiingo_prices(
                conn, http, index_codes=idxs, start=a.start,
                delisted_only=a.delisted_only, max_requests=a.max_requests,
                force_refresh=a.force_refresh,
            )
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0
        if a.sync_yahoo:
            http = PublicHttp()
            idxs = [x.strip().upper() for x in a.index.split(",") if x.strip()]
            etf_syms = [x.strip().upper() for x in a.etfs.split(",") if x.strip()]
            rep = sync_yahoo_prices(
                conn, http, index_codes=idxs, etfs=etf_syms, start=a.start,
                active_only=a.active_only, force_refresh=a.force_refresh,
            )
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0
        st = status(conn)
        st["db"] = {"path": str(db), "mb": db.stat().st_size / 1e6 if db.exists() else 0.0}
        if a.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            print_status(st)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
