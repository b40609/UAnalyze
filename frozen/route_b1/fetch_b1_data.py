"""路線 B1 資料擷取管線：獨立、可斷點續傳、四主機平行、完全唯讀 market.db。

所有輸出、快取與 SQLite 資料庫均位於 private/research/route_b1_monthly/。
嚴禁修改 private/data/market.db，嚴禁存取 *.uanalyze.com.tw。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd


# 2026-11-27：根目錄改由檔案位置推得（預設值與原本寫死的路徑相同），整個資料夾複製到別處時會讀寫副本，供演練使用。
def _find_root(start: Path) -> Path:
    """repo 根目錄：往上找含 uanalyze-mcp/holdings 的那一層（審查 F-07：從 frozen/route_b1/ 執行也要對）；找不到退回原本算法。"""
    for p in (start, *start.parents):
        if (p / "uanalyze-mcp" / "holdings").is_dir():
            return p
    return start.parents[2]


ROOT = _find_root(Path(__file__).resolve().parent)
WORK =ROOT / "private" / "research" / "route_b1_monthly"
CACHE = WORK / "cache"
DB_OUT = WORK / "b1_data.db"
MARKET_DB = ROOT / "private" / "data" / "market.db"
PUBLIC_CACHE_RO = ROOT / "uanalyze-mcp" / "cache" / "public"
OFFICIAL_0050 = ROOT / "private" / "research" / "quant_20261124" / "red_team" / "raw" / "official_0050.csv"

sys.path.insert(0, str(ROOT / "uanalyze-mcp"))
from holdings.sources import (  # noqa: E402
    _roc_any,
    _tpex_table,
    num,
    parse_tpex_quotes,
    parse_twse_quotes,
    roc_to_iso,
)
from public_data import _rows, decode_html, to_number  # noqa: E402

CACHE.mkdir(parents=True, exist_ok=True)
UA = "UAnalyze-Research/5.5 (personal open-source research; github.com/b40609/UAnalyze)"
ALLOWED_HOSTS = {
    "www.twse.com.tw",
    "www.tpex.org.tw",
    "mopsov.twse.com.tw",
    "api.finmindtrade.com",
}

CTX = ssl.create_default_context()
CTX.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)


class PoliteFetcher:
    """按主機獨立節流與永久快取，唯讀複用既有 uanalyze-mcp/cache/public。"""

    def __init__(self, intervals: dict[str, float]):
        self.intervals = intervals
        self._locks: dict[str, threading.Lock] = {h: threading.Lock() for h in ALLOWED_HOSTS}
        self._last: dict[str, float] = {}

    @staticmethod
    def _hash(url: str) -> str:
        return hashlib.sha256((url + "|").encode("utf-8")).hexdigest()

    def _check(self, url: str) -> str:
        host = urllib.parse.urlsplit(url).hostname or ""
        if host.endswith("uanalyze.com.tw") or host not in ALLOWED_HOSTS:
            raise RuntimeError(f"Forbidden host: {host}")
        return host

    def get(self, url: str, retries: int = 3, timeout: int = 25) -> tuple[bytes, bool]:
        host = self._check(url)
        h = self._hash(url)
        local_f = CACHE / f"{h}.bin"
        if local_f.exists() and local_f.stat().st_size > 0:
            return local_f.read_bytes(), True
        ro_f = PUBLIC_CACHE_RO / f"{h}.bin"
        if ro_f.exists() and ro_f.stat().st_size > 0:
            return ro_f.read_bytes(), True

        interval = self.intervals.get(host, 2.0)
        last_err: Exception | None = None
        for attempt in range(retries):
            with self._locks[host]:
                now = time.time()
                wait = max(0.0, self._last.get(host, 0.0) + interval - now)
                if wait > 0:
                    time.sleep(wait)
                self._last[host] = time.time()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
                with urllib.request.urlopen(req, context=CTX, timeout=timeout) as resp:
                    raw = resp.read()
                if not raw or not raw.strip():
                    raise RuntimeError("empty response")
                if host == "mopsov.twse.com.tw" and any(
                    "查詢過於頻繁".encode(enc) in raw for enc in ("utf-8", "cp950")
                ):
                    raise RuntimeError("MOPS rate limited")
                local_f.write_bytes(raw)
                (CACHE / f"{h}.url").write_text(url, encoding="utf-8")
                return raw, False
            except Exception as e:
                last_err = e
                backoff = min(30.0, (attempt + 1) * 6.0)
                if host == "mopsov.twse.com.tw":
                    self.intervals[host] = min(6.5, self.intervals.get(host, 3.5) + 0.8)
                time.sleep(backoff)
        raise RuntimeError(f"Failed after {retries} attempts: {url} | {last_err}")


def init_db(con: sqlite3.Connection) -> None:
    con.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS rebal_calendar (
        rev_ym TEXT PRIMARY KEY,
        pub_ym TEXT NOT NULL,
        deadline TEXT NOT NULL,
        t_sig TEXT NOT NULL,
        t_exec TEXT NOT NULL,
        t_mid TEXT NOT NULL,
        t_prev_sig TEXT
    );
    CREATE TABLE IF NOT EXISTS monthly_rev (
        code TEXT NOT NULL,
        ym TEXT NOT NULL,
        revenue REAL,
        prev_month REAL,
        last_year_month REAL,
        mom_pct REAL,
        yoy_pct REAL,
        cum_revenue REAL,
        cum_yoy_pct REAL,
        industry TEXT,
        market TEXT,
        src TEXT,
        PRIMARY KEY (code, ym)
    );
    CREATE TABLE IF NOT EXISTS daily_quotes (
        code TEXT NOT NULL,
        date TEXT NOT NULL,
        market TEXT,
        name TEXT,
        open REAL,
        high REAL,
        low REAL,
        close REAL,
        volume_lots REAL,
        money REAL,
        src TEXT,
        PRIMARY KEY (code, date)
    );
    CREATE TABLE IF NOT EXISTS monthly_insti (
        code TEXT NOT NULL,
        ym TEXT NOT NULL,
        market TEXT,
        foreign_lots REAL,
        trust_lots REAL,
        dealer_lots REAL,
        total_lots REAL,
        src TEXT,
        PRIMARY KEY (code, ym)
    );
    CREATE TABLE IF NOT EXISTS adj_factors (
        code TEXT NOT NULL,
        date TEXT NOT NULL,
        kind TEXT NOT NULL,
        pre_close REAL,
        ref_price REAL,
        factor REAL NOT NULL,
        src TEXT,
        PRIMARY KEY (code, date, kind)
    );
    CREATE TABLE IF NOT EXISTS delisted_audit (
        code TEXT PRIMARY KEY,
        first_seen TEXT,
        last_seen TEXT,
        in_mops_rev INTEGER,
        fm_rev_rows INTEGER,
        fm_rev_min TEXT,
        fm_rev_max TEXT,
        status TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_rev_ym ON monthly_rev(ym);
    CREATE INDEX IF NOT EXISTS idx_dq_date ON daily_quotes(date);
    CREATE INDEX IF NOT EXISTS idx_mi_ym ON monthly_insti(ym);
    CREATE INDEX IF NOT EXISTS idx_adj_code ON adj_factors(code);
    """)
    con.commit()


def build_calendar(con: sqlite3.Connection) -> tuple[list[dict], list[str]]:
    df50 = pd.read_csv(OFFICIAL_0050).sort_values("date").reset_index(drop=True)
    tdays = df50["date"].tolist()
    tidx = {d: i for i, d in enumerate(tdays)}

    def first_ge(target_iso: str) -> str | None:
        for d in tdays:
            if d >= target_iso:
                return d
        return None

    # rev_ym: 2019-12 (pub 2020-01) .. 2026-10 (pub 2026-11)
    yms = []
    y, m = 2019, 12
    while (y, m) <= (2026, 10):
        yms.append((y, m))
        m += 1
        if m == 13:
            y, m = y + 1, 1

    rows = []
    prev_sig = None
    for y, m in yms:
        py, pm = (y + 1, 1) if m == 12 else (y, m + 1)
        deadline = f"{py:04d}-{pm:02d}-10"
        t_sig = first_ge(deadline)
        if not t_sig:
            continue
        i_sig = tidx[t_sig]
        if i_sig + 1 >= len(tdays):
            continue
        t_exec = tdays[i_sig + 1]
        t_mid = tdays[max(0, i_sig - 10)]
        rows.append({
            "rev_ym": f"{y:04d}-{m:02d}",
            "pub_ym": f"{py:04d}-{pm:02d}",
            "deadline": deadline,
            "t_sig": t_sig,
            "t_exec": t_exec,
            "t_mid": t_mid,
            "t_prev_sig": prev_sig,
        })
        prev_sig = t_sig

    con.executemany(
        "INSERT OR REPLACE INTO rebal_calendar VALUES (:rev_ym,:pub_ym,:deadline,:t_sig,:t_exec,:t_mid,:t_prev_sig)",
        rows,
    )
    con.commit()
    return rows, tdays


def parse_mops_rev_with_industry(raw: bytes, ym: str, mkt: str, src: str) -> list[dict]:
    html_text = decode_html(raw)
    out = []
    cur_ind = ""
    # Split by industry blocks or scan tr rows sequentially
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html_text, re.S | re.I):
        text_plain = re.sub(r"<[^>]+>", " ", tr)
        m_ind = re.search(r"產業別[：:]\s*([^\s<]+)", text_plain)
        if m_ind:
            cur_ind = m_ind.group(1).strip()
            continue
        cells = [
            re.sub(r"<[^>]+>", "", c).replace("&nbsp;", " ").replace("\xa0", " ").strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)
        ]
        if len(cells) >= 10 and re.fullmatch(r"\d{4}", cells[0] or ""):
            out.append({
                "code": cells[0],
                "ym": ym,
                "revenue": to_number(cells[2]),
                "prev_month": to_number(cells[3]),
                "last_year_month": to_number(cells[4]),
                "mom_pct": to_number(cells[5]),
                "yoy_pct": to_number(cells[6]),
                "cum_revenue": to_number(cells[7]),
                "cum_yoy_pct": to_number(cells[9]),
                "industry": cur_ind,
                "market": mkt,
                "src": src,
            })
    return out


def parse_twse_quotes_with_money(raw: bytes, date: str, src: str) -> list[dict]:
    j = json.loads(raw.decode("utf-8"))
    for t in j.get("tables") or []:
        f = t.get("fields") or []
        if f[:2] == ["證券代號", "證券名稱"]:
            ix = {k: f.index(k) for k in ("成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價") if k in f}
            out = []
            for r in t.get("data") or []:
                code = r[0].strip()
                if not re.fullmatch(r"[1-9]\d{3}", code):
                    continue
                cl = num(r[ix["收盤價"]])
                if cl is None or cl <= 0:
                    continue
                vol_sh = num(r[ix["成交股數"]]) or 0.0
                money = num(r[ix["成交金額"]]) if "成交金額" in ix else (vol_sh * cl)
                out.append({
                    "code": code,
                    "date": date,
                    "market": "sii",
                    "name": (r[1] or "").strip(),
                    "open": num(r[ix["開盤價"]]),
                    "high": num(r[ix["最高價"]]),
                    "low": num(r[ix["最低價"]]),
                    "close": cl,
                    "volume_lots": vol_sh / 1000.0,
                    "money": money or 0.0,
                    "src": src,
                })
            return out
    return []


def parse_tpex_quotes_with_money(raw: bytes, date: str, src: str) -> list[dict]:
    t = _tpex_table(raw)
    if not t:
        return []
    if t.get("date") and roc_to_iso(t["date"]) != date:
        return []
    f = t.get("fields") or []
    ix = {}
    for k in ("收盤", "開盤", "最高", "最低", "成交股數", "成交金額(元)", "成交金額"):
        if k in f:
            ix[k] = f.index(k)
    m_key = "成交金額(元)" if "成交金額(元)" in ix else ("成交金額" if "成交金額" in ix else None)
    out = []
    for r in t.get("data") or []:
        code = (r[0] or "").strip()
        if not re.fullmatch(r"[1-9]\d{3}", code):
            continue
        cl = num(r[ix["收盤"]])
        if cl is None or cl <= 0:
            continue
        vol_sh = num(r[ix["成交股數"]]) or 0.0
        money = num(r[ix[m_key]]) if m_key else (vol_sh * cl)
        out.append({
            "code": code,
            "date": date,
            "market": "otc",
            "name": (r[1] or "").strip(),
            "open": num(r[ix["開盤"]]),
            "high": num(r[ix["最高"]]),
            "low": num(r[ix["最低"]]),
            "close": cl,
            "volume_lots": vol_sh / 1000.0,
            "money": money or 0.0,
            "src": src,
        })
    return out


def parse_twse_twt47u(raw: bytes, ym: str, src: str) -> list[dict]:
    j = json.loads(raw.decode("utf-8"))
    if j.get("stat") != "OK":
        return []
    f = j.get("fields") or []
    ix = {
        "f1": f.index("外陸資買賣超股數(不含外資自營商)"),
        "f2": f.index("外資自營商買賣超股數"),
        "trust": f.index("投信買賣超股數"),
        "dealer": f.index("自營商買賣超股數"),
        "total": f.index("三大法人買賣超股數"),
    }
    out = []
    for r in j.get("data") or []:
        code = (r[0] or "").strip()
        if not re.fullmatch(r"[1-9]\d{3}", code):
            continue
        k = lambda name: (num(r[ix[name]]) or 0.0) / 1000.0  # noqa: E731
        out.append({
            "code": code,
            "ym": ym,
            "market": "sii",
            "foreign_lots": k("f1") + k("f2"),
            "trust_lots": k("trust"),
            "dealer_lots": k("dealer"),
            "total_lots": k("total"),
            "src": src,
        })
    return out


def parse_tpex_insti_monthly(raw: bytes, ym: str, src: str) -> list[dict]:
    t = _tpex_table(raw)
    if not t:
        return []
    out = []
    for r in t.get("data") or []:
        code = (r[0] or "").strip()
        if not re.fullmatch(r"[1-9]\d{3}", code) or len(r) < 24:
            continue
        k = lambda idx: (num(r[idx]) or 0.0) / 1000.0  # noqa: E731
        out.append({
            "code": code,
            "ym": ym,
            "market": "otc",
            "foreign_lots": k(10),
            "trust_lots": k(13),
            "dealer_lots": k(22),
            "total_lots": k(23),
            "src": src,
        })
    return out


def import_readonly_market_db(con: sqlite3.Connection) -> None:
    """唯讀匯入 market.db 的 crash_adj 與 2023-11~2026-10 revenue（不寫入 market.db）。"""
    mcon = sqlite3.connect(f"file:{MARKET_DB}?mode=ro", uri=True)
    # 1. crash_adj
    adj = pd.read_sql("SELECT code, date, kind, pre_close, ref_price, factor, src FROM crash_adj", mcon)
    con.executemany(
        "INSERT OR REPLACE INTO adj_factors VALUES (?,?,?,?,?,?,?)",
        adj.itertuples(index=False, name=None),
    )
    # 2. revenue (2023-11 .. 2026-10)
    rev = pd.read_sql("SELECT code, date as ym, revenue, mom as mom_pct, yoy as yoy_pct, cum_yoy as cum_yoy_pct, industry, src FROM revenue", mcon)
    rev = rev[rev["code"].str.fullmatch(r"[1-9]\d{3}")].copy()
    rows = [
        (r.code, r.ym, r.revenue, None, None, r.mom_pct, r.yoy_pct, None, r.cum_yoy_pct, r.industry or "", "", r.src)
        for r in rev.itertuples(index=False)
    ]
    con.executemany(
        "INSERT OR IGNORE INTO monthly_rev VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    mcon.close()
    con.commit()
    print(f"[INIT] Imported {len(adj)} adj_factors & {len(rows)} recent revenue rows from market.db (read-only)", flush=True)


def fetch_twse_par_value_splits(fetcher: PoliteFetcher, con: sqlite3.Connection) -> None:
    url = "https://www.twse.com.tw/rwd/zh/change/TWTB8U?startDate=20180101&endDate=20261124&response=json"
    raw, cached = fetcher.get(url)
    j = json.loads(raw.decode("utf-8"))
    rows = []
    for r in j.get("data") or []:
        iso = _roc_any(r[0])
        code = str(r[1]).strip()
        pre = num(r[3])
        ref = num(r[4])
        if pre and ref and pre > 0 and ref > 0:
            rows.append((code, iso, "par_split", pre, ref, round(pre / ref, 8), url))
    # Known ETF splits (0050) for reference
    rows.append(("0050", "2025-06-18", "etf_split", None, None, 4.0, "TWSE_official_0050_4to1"))
    con.executemany("INSERT OR REPLACE INTO adj_factors VALUES (?,?,?,?,?,?,?)", rows)
    con.commit()
    print(f"[ADJ] Loaded {len(rows)} official TWSE par-value splits (TWTB8U, cached={cached})", flush=True)


def main():
    t0 = time.time()
    con = sqlite3.connect(DB_OUT, check_same_thread=False)
    init_db(con)
    cal, tdays = build_calendar(con)
    import_readonly_market_db(con)

    fetcher = PoliteFetcher({
        "www.twse.com.tw": 2.3,
        "www.tpex.org.tw": 1.3,
        "mopsov.twse.com.tw": 3.5,
        "api.finmindtrade.com": 0.6,
    })
    fetch_twse_par_value_splits(fetcher, con)

    # Determine target quote dates: all t_sig, t_exec, t_mid + 6 pre-2020 dates (for 3M/6M momentum) + 2026-11-24
    pre_dates = []
    for ym_pre in ["2019-07-10", "2019-08-12", "2019-09-10", "2019-10-14", "2019-11-11", "2019-12-10"]:
        d_hit = next((d for d in tdays if d >= ym_pre), None)
        if d_hit:
            pre_dates.append(d_hit)
    quote_dates = sorted(
        set(pre_dates)
        | {r["t_sig"] for r in cal}
        | {r["t_exec"] for r in cal}
        | {r["t_mid"] for r in cal}
        | {"2026-11-24"}
    )

    # Target insti months: 2019-09 .. 2026-10 (86 months)
    insti_yms = []
    y, m = 2019, 9
    while (y, m) <= (2026, 10):
        insti_yms.append((y, m))
        m += 1
        if m == 13:
            y, m = y + 1, 1

    # Target MOPS months: 2018-01 .. 2023-10 (70 months; 2023-11..2026-10 already imported from market.db)
    # Also fetch 2023-11..2026-10 only if missing market/prev_month? Wait: market.db already has revenue, yoy, mom, cum_yoy, industry!
    # So MOPS only needs 2018-01 .. 2023-10 (70 months x 4 = 280 files, minus any already cached!).
    mops_yms = []
    y, m = 2018, 1
    while (y, m) <= (2023, 10):
        mops_yms.append((y, m))
        m += 1
        if m == 13:
            y, m = y + 1, 1

    # Check what's already stored in DB to allow instant resume
    done_sii_q = {r[0] for r in con.execute("SELECT date FROM daily_quotes WHERE market='sii' GROUP BY date HAVING COUNT(*)>=500")}
    done_otc_q = {r[0] for r in con.execute("SELECT date FROM daily_quotes WHERE market='otc' GROUP BY date HAVING COUNT(*)>=400")}
    done_sii_i = {r[0] for r in con.execute("SELECT ym FROM monthly_insti WHERE market='sii' GROUP BY ym HAVING COUNT(*)>=500")}
    done_otc_i = {r[0] for r in con.execute("SELECT ym FROM monthly_insti WHERE market='otc' GROUP BY ym HAVING COUNT(*)>=400")}
    done_rev_ym = {r[0] for r in con.execute("SELECT ym FROM monthly_rev GROUP BY ym HAVING COUNT(*)>=1400")}

    todo_sii_q = [d for d in quote_dates if d not in done_sii_q]
    todo_otc_q = [d for d in quote_dates if d not in done_otc_q]
    todo_sii_i = [(y, m) for y, m in insti_yms if f"{y:04d}-{m:02d}" not in done_sii_i]
    todo_otc_i = [(y, m) for y, m in insti_yms if f"{y:04d}-{m:02d}" not in done_otc_i]
    todo_mops = [(y, m) for y, m in mops_yms if f"{y:04d}-{m:02d}" not in done_rev_ym]

    print(
        f"[PLAN] quotes_total={len(quote_dates)} (todo sii={len(todo_sii_q)}, otc={len(todo_otc_q)}) | "
        f"insti_total={len(insti_yms)} (todo sii={len(todo_sii_i)}, otc={len(todo_otc_i)}) | "
        f"mops_todo={len(todo_mops)} months",
        flush=True,
    )

    db_lock = threading.Lock()

    def write_quotes(rows: list[dict]):
        if not rows:
            return
        with db_lock:
            con.executemany(
                "INSERT OR REPLACE INTO daily_quotes VALUES (:code,:date,:market,:name,:open,:high,:low,:close,:volume_lots,:money,:src)",
                rows,
            )
            con.commit()

    def write_insti(rows: list[dict]):
        if not rows:
            return
        with db_lock:
            con.executemany(
                "INSERT OR REPLACE INTO monthly_insti VALUES (:code,:ym,:market,:foreign_lots,:trust_lots,:dealer_lots,:total_lots,:src)",
                rows,
            )
            con.commit()

    def write_rev(rows: list[dict]):
        if not rows:
            return
        with db_lock:
            con.executemany(
                "INSERT OR REPLACE INTO monthly_rev VALUES (:code,:ym,:revenue,:prev_month,:last_year_month,:mom_pct,:yoy_pct,:cum_revenue,:cum_yoy_pct,:industry,:market,:src)",
                rows,
            )
            con.commit()

    def worker_twse():
        errs = 0
        for idx, (y, m) in enumerate(todo_sii_i, 1):
            ym = f"{y:04d}-{m:02d}"
            u = f"https://www.twse.com.tw/rwd/zh/fund/TWT47U?date={y:04d}{m:02d}01&selectType=ALLBUT0999&response=json"
            try:
                raw, _ = fetcher.get(u)
                rows = parse_twse_twt47u(raw, ym, u)
                write_insti(rows)
            except Exception as e:
                errs += 1
                print(f"  [TWSE insti ERR] {ym}: {e}", flush=True)
            if idx % 20 == 0 or idx == len(todo_sii_i):
                print(f"  [TWSE insti] {idx}/{len(todo_sii_i)} ({ym}) elapsed={time.time()-t0:.0f}s", flush=True)

        for idx, d in enumerate(todo_sii_q, 1):
            d8 = d.replace("-", "")
            u = f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={d8}&type=ALLBUT0999&response=json"
            try:
                raw, _ = fetcher.get(u)
                rows = parse_twse_quotes_with_money(raw, d, u)
                write_quotes(rows)
            except Exception as e:
                errs += 1
                print(f"  [TWSE quote ERR] {d}: {e}", flush=True)
            if idx % 30 == 0 or idx == len(todo_sii_q):
                print(f"  [TWSE quotes] {idx}/{len(todo_sii_q)} ({d}) elapsed={time.time()-t0:.0f}s", flush=True)
        return ("TWSE", errs)

    def worker_tpex():
        errs = 0
        for idx, (y, m) in enumerate(todo_otc_i, 1):
            ym = f"{y:04d}-{m:02d}"
            u = f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Monthly&sect=EW&date={y:04d}/{m:02d}/01&response=json"
            try:
                raw, _ = fetcher.get(u)
                rows = parse_tpex_insti_monthly(raw, ym, u)
                write_insti(rows)
            except Exception as e:
                errs += 1
                print(f"  [TPEx insti ERR] {ym}: {e}", flush=True)
            if idx % 20 == 0 or idx == len(todo_otc_i):
                print(f"  [TPEx insti] {idx}/{len(todo_otc_i)} ({ym}) elapsed={time.time()-t0:.0f}s", flush=True)

        for idx, d in enumerate(todo_otc_q, 1):
            ds = d.replace("-", "/")
            u = f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={ds}&response=json"
            try:
                raw, _ = fetcher.get(u)
                rows = parse_tpex_quotes_with_money(raw, d, u)
                write_quotes(rows)
            except Exception as e:
                errs += 1
                print(f"  [TPEx quote ERR] {d}: {e}", flush=True)
            if idx % 30 == 0 or idx == len(todo_otc_q):
                print(f"  [TPEx quotes] {idx}/{len(todo_otc_q)} ({d}) elapsed={time.time()-t0:.0f}s", flush=True)
        return ("TPEx", errs)

    def worker_mops():
        errs = 0
        for idx, (y, m) in enumerate(todo_mops, 1):
            ym = f"{y:04d}-{m:02d}"
            roc = y - 1911
            month_rows = []
            for mkt in ("sii", "otc"):
                for kind in (0, 1):
                    u = f"https://mopsov.twse.com.tw/nas/t21/{mkt}/t21sc03_{roc}_{m}_{kind}.html"
                    try:
                        raw, _ = fetcher.get(u, retries=4, timeout=25)
                        month_rows.extend(parse_mops_rev_with_industry(raw, ym, mkt, u))
                    except Exception as e:
                        errs += 1
                        print(f"  [MOPS ERR] {ym} {mkt}_{kind}: {e}", flush=True)
            write_rev(month_rows)
            if idx % 10 == 0 or idx == len(todo_mops):
                print(f"  [MOPS rev] {idx}/{len(todo_mops)} ({ym}: {len(month_rows)} rows) elapsed={time.time()-t0:.0f}s", flush=True)
        return ("MOPS", errs)

    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = [ex.submit(worker_twse), ex.submit(worker_tpex), ex.submit(worker_mops)]
        for f in futs:
            print("[WORKER DONE]", f.result(), flush=True)

    # ── Phase 2: Find EVERY stock that appeared in official quotes >= 2020-01-01
    #    whose last quote date < 2026-11-01 OR is missing revenue in its active window,
    #    and backfill from FinMind TaiwanStockMonthRevenue! ──
    print("\n[PHASE 2] Auditing & backfilling ALL delisted/merged stocks from FinMind...", flush=True)
    dq_life = pd.read_sql(
        "SELECT code, MIN(date) first_seen, MAX(date) last_seen, COUNT(*) days FROM daily_quotes WHERE date >= '2020-01-01' GROUP BY code",
        con,
    )
    rev_life = pd.read_sql(
        "SELECT code, MIN(ym) rmin, MAX(ym) rmax, COUNT(*) rcnt FROM monthly_rev GROUP BY code",
        con,
    ).set_index("code")

    candidates = []
    for r in dq_life.itertuples(index=False):
        code = r.code
        in_rev = code in rev_life.index
        need_backfill = False
        if not in_rev:
            need_backfill = True
        else:
            # If stock disappeared before 2026-11-01 or its last revenue is >3 months earlier than last_seen
            rmax = rev_life.loc[code, "rmax"]
            if r.last_seen < "2026-11-01":
                need_backfill = True
            elif rmax < r.last_seen[:7] and r.last_seen[:7] >= "2020-03":
                # Could be delisted in late 2026 or missing recent months
                y1, m1 = int(rmax[:4]), int(rmax[5:7])
                y2, m2 = int(r.last_seen[:4]), int(r.last_seen[5:7])
                if (y2 - y1) * 12 + (m2 - m1) >= 2:
                    need_backfill = True
        if need_backfill:
            candidates.append((code, r.first_seen, r.last_seen, int(in_rev)))

    print(f"  Found {len(candidates)} delisted / revenue-gap stocks since 2020-01-01 to backfill via FinMind.", flush=True)
    fm_ok, fm_miss = 0, 0
    for idx, (code, first_seen, last_seen, in_mops) in enumerate(candidates, 1):
        u = f"https://api.finmindtrade.com/api/v4/data?dataset=TaiwanStockMonthRevenue&data_id={code}&start_date=2018-01-01&end_date=2026-11-24"
        try:
            raw, _ = fetcher.get(u, retries=3, timeout=25)
            j = json.loads(raw.decode("utf-8"))
            data = j.get("data") or []
            # Note: FinMind revenue_year + revenue_month is the actual revenue month!
            # Revenue unit in FinMind is NTD (元), while MOPS is 1,000 NTD (仟元)!
            # Convert FinMind revenue to 仟元 (divide by 1000.0) so units match MOPS!
            by_ym = {}
            for drow in data:
                ry, rm = int(drow["revenue_year"]), int(drow["revenue_month"])
                rev_k = float(drow["revenue"]) / 1000.0
                by_ym[f"{ry:04d}-{rm:02d}"] = rev_k

            rev_rows = []
            for ym_s, rev_k in sorted(by_ym.items()):
                yy, mm = int(ym_s[:4]), int(ym_s[5:7])
                prev_ym = f"{yy-1:04d}-12" if mm == 1 else f"{yy:04d}-{mm-1:02d}"
                ly_ym = f"{yy-1:04d}-{mm:02d}"
                prev_v = by_ym.get(prev_ym)
                ly_v = by_ym.get(ly_ym)
                mom = ((rev_k / prev_v - 1.0) * 100.0) if (prev_v and prev_v > 0) else None
                yoy = ((rev_k / ly_v - 1.0) * 100.0) if (ly_v and ly_v > 0) else None
                # cum_yoy from Jan..mm
                cum_cur = sum(by_ym[f"{yy:04d}-{k:02d}"] for k in range(1, mm + 1) if f"{yy:04d}-{k:02d}" in by_ym)
                have_all_cur = all(f"{yy:04d}-{k:02d}" in by_ym for k in range(1, mm + 1))
                have_all_ly = all(f"{yy-1:04d}-{k:02d}" in by_ym for k in range(1, mm + 1))
                cum_ly = sum(by_ym[f"{yy-1:04d}-{k:02d}"] for k in range(1, mm + 1) if f"{yy-1:04d}-{k:02d}" in by_ym)
                cum_yoy = ((cum_cur / cum_ly - 1.0) * 100.0) if (have_all_cur and have_all_ly and cum_ly > 0) else None
                rev_rows.append({
                    "code": code,
                    "ym": ym_s,
                    "revenue": rev_k,
                    "prev_month": prev_v,
                    "last_year_month": ly_v,
                    "mom_pct": mom,
                    "yoy_pct": yoy,
                    "cum_revenue": cum_cur if have_all_cur else None,
                    "cum_yoy_pct": cum_yoy,
                    "industry": "",
                    "market": "delisted_fm",
                    "src": u,
                })
            if rev_rows:
                # Use INSERT OR IGNORE so MOPS industry metadata is kept if already present, while filling all missing months!
                con.executemany(
                    "INSERT OR IGNORE INTO monthly_rev VALUES (:code,:ym,:revenue,:prev_month,:last_year_month,:mom_pct,:yoy_pct,:cum_revenue,:cum_yoy_pct,:industry,:market,:src)",
                    rev_rows,
                )
                fm_ok += 1
                st_str = "backfilled"
                r_mn, r_mx = min(by_ym), max(by_ym)
            else:
                fm_miss += 1
                st_str = "fm_empty"
                r_mn, r_mx = None, None
            con.execute(
                "INSERT OR REPLACE INTO delisted_audit VALUES (?,?,?,?,?,?,?,?)",
                (code, first_seen, last_seen, in_mops, len(rev_rows), r_mn, r_mx, st_str),
            )
            con.commit()
        except Exception as e:
            fm_miss += 1
            con.execute(
                "INSERT OR REPLACE INTO delisted_audit VALUES (?,?,?,?,?,?,?,?)",
                (code, first_seen, last_seen, in_mops, 0, None, None, f"err:{str(e)[:60]}"),
            )
            con.commit()
            print(f"  [FM ERR] {code}: {e}", flush=True)
        if idx % 25 == 0 or idx == len(candidates):
            print(f"  [FM delisted] {idx}/{len(candidates)} ok={fm_ok} miss={fm_miss} elapsed={time.time()-t0:.0f}s", flush=True)

    # Final summary
    print("\n=== B1 DATA COLLECTION SUMMARY ===", flush=True)
    for tbl in ["rebal_calendar", "monthly_rev", "daily_quotes", "monthly_insti", "adj_factors", "delisted_audit"]:
        cnt = con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        print(f"  {tbl:18s}: {cnt:,} rows", flush=True)
    print(f"Total elapsed: {time.time()-t0:.1f}s", flush=True)
    con.close()


if __name__ == "__main__":
    main()
