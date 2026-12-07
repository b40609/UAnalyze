"""期交所（TAIFEX）免費歷史台指期（TX）與台指選擇權（TXO）日表回補與 Data Gate R4-A2 底座。

100% 免費官方公開端點（經 `public_data.PublicHttp` 白名單與溫和節流，零金鑰）：
- 台指期日表：`https://www.taifex.com.tw/cht/3/futDataDown`（`down_type=1`, `commodity_id=TX`）
- 台指選全履約價日鏈：`https://www.taifex.com.tw/cht/3/dlOptDataDown`（`down_type=1`, `commodity_id=TXO`）

資料獨立存於 `private/data/taifex_hist.db`（不寫台股 `market.db`，避免改動既有 schema 或與夜間回補搶鎖），
完整保留每筆契約之 `open/high/low/close/settle/volume/oi/best_bid/best_ask` 與 `session`（一般／盤後），
供 R4 支線 A 階段 2 以實盤買賣價差驗證 OTM Put 尾部保險，絕不以理論價冒充實盤報價。

用法（於 uanalyze-mcp/ 執行）：
  python -X utf8 -m holdings.taifex_hist --status
  python -X utf8 -m holdings.taifex_hist --sync --earliest-ym 2014-01 --max-months 12
  python -X utf8 -m holdings.taifex_hist --sync --only txf --earliest-ym 2014-01 --max-months 24
"""
from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
import io
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from public_data import PublicDataError, PublicHttp

from .sources import num

REPO = Path(__file__).resolve().parents[2]
DEFAULT_DB = (
    Path(os.environ["UANALYZE_TAIFEX_DB_PATH"])
    if os.environ.get("UANALYZE_TAIFEX_DB_PATH")
    else REPO / "private" / "data" / "taifex_hist.db"
)

TAIFEX_FUT_DOWN_URL = "https://www.taifex.com.tw/cht/3/futDataDown"
TAIFEX_OPT_DOWN_URL = "https://www.taifex.com.tw/cht/3/dlOptDataDown"
VALID_KINDS = ("txf", "txo")
R4_A2_MIN_YEARS = 8.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS txf_daily (
    date TEXT NOT NULL,
    contract TEXT NOT NULL,
    expiry TEXT NOT NULL,
    session TEXT NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    settle REAL,
    volume INTEGER,
    oi INTEGER,
    best_bid REAL,
    best_ask REAL,
    src TEXT NOT NULL,
    PRIMARY KEY (date, contract, expiry, session)
);
CREATE INDEX IF NOT EXISTS ix_txf_daily_date ON txf_daily (date, session);

CREATE TABLE IF NOT EXISTS txo_daily (
    date TEXT NOT NULL,
    contract TEXT NOT NULL,
    expiry TEXT NOT NULL,
    strike REAL NOT NULL,
    cp TEXT NOT NULL,
    session TEXT NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    settle REAL,
    volume INTEGER,
    oi INTEGER,
    best_bid REAL,
    best_ask REAL,
    src TEXT NOT NULL,
    PRIMARY KEY (date, contract, expiry, strike, cp, session)
);
CREATE INDEX IF NOT EXISTS ix_txo_daily_date ON txo_daily (date, session);

CREATE TABLE IF NOT EXISTS taifex_fetch_log (
    kind TEXT NOT NULL,
    ym TEXT NOT NULL,
    rows INTEGER NOT NULL,
    complete INTEGER NOT NULL,
    src TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (kind, ym)
);
"""


def connect(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=60)
    conn.executescript(SCHEMA)
    return conn


def _decode_csv(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    try:
        return raw.decode("big5")
    except UnicodeDecodeError:
        return raw.decode("cp950", errors="replace")


def _norm_date(s: str | None) -> str | None:
    t = (s or "").strip()
    if not t:
        return None
    parts = t.replace("-", "/").split("/")
    if len(parts) != 3:
        return None
    try:
        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None
    if y < 1911:
        y += 1911
    return f"{y:04d}-{m:02d}-{d:02d}"


def _int_or_none(s: Any) -> int | None:
    v = num(s)
    return round(v) if v is not None else None


def _norm_cp(s: str | None) -> str | None:
    t = (s or "").strip().upper()
    if t in ("買權", "CALL", "C"):
        return "C"
    if t in ("賣權", "PUT", "P"):
        return "P"
    return None


def parse_taifex_fut_csv(raw: bytes, src: str, *, contract_filter: str = "TX") -> list[dict[str, Any]]:
    """解析期交所 `futDataDown` Big5 CSV（跳過跨月價差單 `YYYYMM/YYYYMM`，完整保留一般與盤後時段及 bid/ask）。"""
    text = _decode_csv(raw)
    if not text.strip() or "<html" in text[:400].lower():
        return []
    reader = csv.DictReader(io.StringIO(text))
    fields = set(reader.fieldnames or ())
    required = {"交易日期", "契約", "到期月份(週別)", "收盤價", "結算價", "成交量", "未沖銷契約數"}
    if not required.issubset(fields):
        raise ValueError(f"期交所期貨 CSV 欄位契約不相符，缺少：{sorted(required - fields)}")

    want = contract_filter.strip().upper()
    out: list[dict[str, Any]] = []
    for row in reader:
        c = (row.get("契約") or "").strip().upper()
        if want and c != want:
            continue
        expiry = (row.get("到期月份(週別)") or "").strip()
        if not expiry or "/" in expiry:
            continue  # 跨月價差委託（例如 202406/202407）另計，避免汙染單月連續合約
        iso = _norm_date(row.get("交易日期"))
        if not iso:
            continue
        session = (row.get("交易時段") or "一般").strip() or "一般"
        out.append({
            "date": iso,
            "contract": c,
            "expiry": expiry,
            "session": session,
            "open": num(row.get("開盤價")),
            "high": num(row.get("最高價")),
            "low": num(row.get("最低價")),
            "close": num(row.get("收盤價")),
            "settle": num(row.get("結算價")),
            "volume": _int_or_none(row.get("成交量")),
            "oi": _int_or_none(row.get("未沖銷契約數")),
            "best_bid": num(row.get("最後最佳買價")),
            "best_ask": num(row.get("最後最佳賣價")),
            "src": src,
        })
    return out


def parse_taifex_opt_csv(raw: bytes, src: str, *, contract_filter: str = "TXO") -> list[dict[str, Any]]:
    """解析期交所 `dlOptDataDown` Big5 CSV（完整保留全履約價買賣權、成交量、未平倉與最後最佳買賣價）。"""
    text = _decode_csv(raw)
    if not text.strip() or "<html" in text[:400].lower():
        return []
    reader = csv.DictReader(io.StringIO(text))
    fields = set(reader.fieldnames or ())
    required = {"交易日期", "契約", "到期月份(週別)", "履約價", "買賣權", "收盤價", "結算價", "成交量", "未沖銷契約數"}
    if not required.issubset(fields):
        raise ValueError(f"期交所選擇權 CSV 欄位契約不相符，缺少：{sorted(required - fields)}")

    want = contract_filter.strip().upper()
    out: list[dict[str, Any]] = []
    for row in reader:
        c = (row.get("契約") or "").strip().upper()
        if want and c != want:
            continue
        expiry = (row.get("到期月份(週別)") or "").strip()
        cp = _norm_cp(row.get("買賣權"))
        strike = num(row.get("履約價"))
        iso = _norm_date(row.get("交易日期"))
        if not (iso and expiry and cp and strike is not None and strike > 0):
            continue
        session = (row.get("交易時段") or "一般").strip() or "一般"
        out.append({
            "date": iso,
            "contract": c,
            "expiry": expiry,
            "strike": float(strike),
            "cp": cp,
            "session": session,
            "open": num(row.get("開盤價")),
            "high": num(row.get("最高價")),
            "low": num(row.get("最低價")),
            "close": num(row.get("收盤價")),
            "settle": num(row.get("結算價")),
            "volume": _int_or_none(row.get("成交量")),
            "oi": _int_or_none(row.get("未沖銷契約數")),
            "best_bid": num(row.get("最後最佳買價")),
            "best_ask": num(row.get("最後最佳賣價")),
            "src": src,
        })
    return out


def _months_desc(earliest_ym: str, today: dt.date) -> list[tuple[int, int]]:
    y0, m0 = (int(x) for x in earliest_ym.split("-")[:2])
    y, m = today.year, today.month
    out: list[tuple[int, int]] = []
    while (y, m) >= (y0, m0):
        out.append((y, m))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return out


def _month_range_slash(y: int, m: int, today: dt.date) -> tuple[str, str, bool]:
    last_day = calendar.monthrange(y, m)[1]
    end_d = min(dt.date(y, m, last_day), today)
    start_d = dt.date(y, m, 1)
    # 過去完整月（隔月 3 日之後）才標 complete=1，避免月底交易日尚未結算被提早鎖定
    complete = dt.date(y, m, last_day) + dt.timedelta(days=3) <= today
    return start_d.strftime("%Y/%m/%d"), end_d.strftime("%Y/%m/%d"), complete


def _store_rows(conn: sqlite3.Connection, kind: str, rows: list[dict[str, Any]]) -> int:
    if not rows:
        return 0
    if kind == "txf":
        conn.executemany(
            """
            INSERT OR REPLACE INTO txf_daily
            (date, contract, expiry, session, open, high, low, close, settle, volume, oi, best_bid, best_ask, src)
            VALUES (:date, :contract, :expiry, :session, :open, :high, :low, :close, :settle, :volume, :oi, :best_bid, :best_ask, :src)
            """,
            rows,
        )
    else:
        conn.executemany(
            """
            INSERT OR REPLACE INTO txo_daily
            (date, contract, expiry, strike, cp, session, open, high, low, close, settle, volume, oi, best_bid, best_ask, src)
            VALUES (:date, :contract, :expiry, :strike, :cp, :session, :open, :high, :low, :close, :settle, :volume, :oi, :best_bid, :best_ask, :src)
            """,
            rows,
        )
    return len(rows)


def sync_taifex_history(
    conn: sqlite3.Connection,
    http: PublicHttp,
    *,
    kinds: tuple[str, ...] = VALID_KINDS,
    earliest_ym: str = "2014-01",
    max_months: int = 12,
    today: dt.date | None = None,
    log=print,
) -> dict[str, Any]:
    """按月斷點續傳期交所免費歷史 TXF／TXO 日表至 `taifex_hist.db`（`store_cache=False` 避免塞爆 HTTP 快取）。"""
    today = today or dt.date.today()
    clean_kinds = tuple(k for k in kinds if k in VALID_KINDS)
    if not clean_kinds:
        raise ValueError(f"kinds 必須包含於 {VALID_KINDS}，收到：{kinds}")

    done = {
        (r[0], r[1])
        for r in conn.execute("SELECT kind, ym FROM taifex_fetch_log WHERE complete=1")
    }
    months_fetched = 0
    rows_written: dict[str, int] = {k: 0 for k in clean_kinds}
    errors: list[str] = []

    for y, m in _months_desc(earliest_ym, today):
        if months_fetched >= max_months:
            break
        ym = f"{y:04d}-{m:02d}"
        pending = [k for k in clean_kinds if (k, ym) not in done]
        if not pending:
            continue
        q_start, q_end, complete = _month_range_slash(y, m, today)
        aborted = False
        for kind in pending:
            url = TAIFEX_FUT_DOWN_URL if kind == "txf" else TAIFEX_OPT_DOWN_URL
            cid = "TX" if kind == "txf" else "TXO"
            form = {
                "down_type": "1",
                "commodity_id": cid,
                "queryStartDate": q_start,
                "queryEndDate": q_end,
            }
            src_tag = f"{url} POST commodity_id={cid}&queryStartDate={q_start}&queryEndDate={q_end}"
            try:
                raw, meta = http.fetch(url, data=form, store_cache=False)
                rows = parse_taifex_fut_csv(raw, src_tag) if kind == "txf" else parse_taifex_opt_csv(raw, src_tag)
            except (PublicDataError, ValueError, OSError) as e:
                errors.append(f"{ym} {kind}: {e}")
                aborted = True
                break
            n = _store_rows(conn, kind, rows)
            # 僅當確有資料列時才標記 complete，防止期交所維護回空白頁被誤鎖定
            is_complete = int(complete and n > 0)
            conn.execute(
                "INSERT OR REPLACE INTO taifex_fetch_log (kind, ym, rows, complete, src, fetched_at) VALUES (?,?,?,?,?,?)",
                (kind, ym, n, is_complete, src_tag, str(meta.get("fetched_at") or dt.datetime.now().isoformat(timespec="seconds"))),
            )
            conn.commit()
            rows_written[kind] += n
            log(f"[taifex_hist] {ym} {kind.upper()}：寫入 {n:,} 列（complete={is_complete}）")
        if aborted:
            break
        months_fetched += 1

    return {
        "earliest_ym": earliest_ym,
        "kinds": list(clean_kinds),
        "months_fetched": months_fetched,
        "rows_written": rows_written,
        "errors": errors,
    }


def status(conn: sqlite3.Connection) -> dict[str, Any]:
    """回傳期交所歷史 TXF／TXO 覆蓋深度與 R4-A2（>= 8 年）閘門狀態。"""
    out: dict[str, Any] = {}
    for kind, tbl in (("txf", "txf_daily"), ("txo", "txo_daily")):
        cnt, days, d0, d1 = conn.execute(
            f"SELECT COUNT(*), COUNT(DISTINCT date), MIN(date), MAX(date) FROM {tbl}"
        ).fetchone()
        comp_m, last_fat = conn.execute(
            "SELECT COALESCE(SUM(complete), 0), MAX(fetched_at) FROM taifex_fetch_log WHERE kind=?",
            (kind,),
        ).fetchone()
        span_years = 0.0
        if d0 and d1:
            span_years = round((dt.date.fromisoformat(d1) - dt.date.fromisoformat(d0)).days / 365.25, 2)
        out[kind] = {
            "rows": int(cnt or 0),
            "trading_days": int(days or 0),
            "first_date": d0,
            "last_date": d1,
            "span_years": span_years,
            "complete_months": int(comp_m or 0),
            "last_fetched": last_fat,
        }
    out["r4_a2_gate"] = {
        "min_years": R4_A2_MIN_YEARS,
        "txf_years": out["txf"]["span_years"],
        "txo_years": out["txo"]["span_years"],
        "passed": bool(out["txf"]["span_years"] >= R4_A2_MIN_YEARS and out["txo"]["span_years"] >= R4_A2_MIN_YEARS),
    }
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="期交所免費歷史 TXF／TXO 日表回補器（獨立 taifex_hist.db）")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true", help="查看目前 TXF／TXO 歷史覆蓋深度與 R4-A2 閘門狀態")
    g.add_argument("--sync", action="store_true", help="按月斷點續傳期交所歷史 TXF／TXO 日表")
    ap.add_argument("--only", default="txf,txo", help="逗號分隔：txf,txo（預設兩者皆抓）")
    ap.add_argument("--earliest-ym", default="2014-01", help="最早回溯年月 YYYY-MM（預設 2014-01）")
    ap.add_argument("--max-months", type=int, default=12, help="單次最多抓幾個月（預設 12）")
    ap.add_argument("--db", default=None, help="資料庫路徑（預設 private/data/taifex_hist.db）")
    args = ap.parse_args(argv)

    db = Path(args.db) if args.db else DEFAULT_DB
    conn = connect(db)
    try:
        if args.sync:
            kinds = tuple(k.strip().lower() for k in str(args.only or "").split(",") if k.strip())
            res = sync_taifex_history(
                conn,
                PublicHttp(),
                kinds=kinds,
                earliest_ym=args.earliest_ym,
                max_months=args.max_months,
            )
            res["status"] = status(conn)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 2 if res.get("errors") else 0
        st = status(conn)
        st["db"] = {"path": str(db), "mb": round(db.stat().st_size / 1e6, 2) if db.exists() else 0.0}
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
