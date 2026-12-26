"""公開資料只在證據完整時使用。全市場缺報阻止發布，個股缺值只停用相依指標。"""
from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path


def checked_rows(doc, table):
    rows = table.get("data")
    if not isinstance(rows, list) or not rows:
        raise ValueError("EMPTY_REPORT")
    for obj in (doc, table):
        for field in ("totalCount", "total"):
            if field in obj and str(obj[field]).strip() != str(len(rows)):
                raise ValueError("INCOMPLETE_REPORT")
    return rows


def earnings(rows):
    from .fundamentals import _sum4

    last = rows[-1] if rows else {}
    return last.get("eps_q"), last.get("eps_ytd"), _sum4(rows[-4:], "eps_q")


def check_pending(report):
    # 單檔空白已有 aunt_missing_<code>，其他股票仍可計算。
    failed = [s for s in report["pending"] if not s.startswith("missing:")]
    if failed:
        raise ValueError("RECONCILE_FAILED " + ",".join(failed))


def check_markets(db, day):
    for market, minimum in (("sii", 300), ("otc", 100)):
        n, named = db.execute(
            "SELECT count(*),count(n.code) FROM market_quotes q LEFT JOIN names n "
            "ON n.code=q.code AND n.market=q.market WHERE q.market=? AND q.date=? AND q.close>0",
            (market, day)).fetchone()
        mark = db.execute("SELECT rows FROM fetch_log WHERE kind='mquotes' AND market=? AND date=?",
                          (market, day)).fetchone()
        if not mark or n < minimum or n != mark[0] or named != n:
            raise ValueError("MARKET_INCOMPLETE " + market)


def wait_upstream(src, now, seconds):
    """沿用 run_daily 的完工紀錄。分享及通知的錯誤不影響市場資料。"""
    start = time.monotonic()
    end = start + seconds
    ops = src.parent / "ops_status.json"
    while True:
        try:
            run = json.loads((src.parent / "last_run.json").read_text(encoding="utf-8-sig"))
            finished = dt.datetime.fromisoformat(run["finished_at"])
            job = (json.loads(ops.read_text(encoding="utf-8-sig"))["jobs"]["run_daily"] if ops.exists() else {})
            if (not job.get("running") and finished.date() == now.date()
                    and dt.time(18, 30) <= finished.time() <= (now + dt.timedelta(seconds=time.monotonic() - start)).time()
                    and run["build"] in (0, 3) and run["invariants"] == run["freshness"] == 0
                    and run["exit"] in (0, 13, 14, 15)):
                return run["finished_at"]
        except (KeyError, AttributeError, ValueError, TypeError, OSError):
            pass
        remaining = end - time.monotonic()
        if remaining <= 0:
            raise ValueError("UPSTREAM_NOT_READY")
        time.sleep(min(15, remaining))


@contextmanager
def exclusive(dst):
    # 核心鎖隨行程退出而釋放，固定鎖檔不刪除，避免兩個行程鎖到不同檔案。
    with dst.with_suffix(dst.suffix + ".lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError("REBUILD_BUSY") from exc
        yield


def stage_status(path, data):
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())


def replace_file(src, dst):
    deadline = time.monotonic() + 30
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def previous_day(dst):
    if not dst.exists():
        return None
    with closing(sqlite3.connect(dst.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT MAX(date) FROM market_quotes").fetchone()[0]


def save_previous(dst, temp):
    # SQLite backup 可包含尚未併回的 WAL，備份本身須為可獨立使用的單檔。
    with closing(sqlite3.connect(dst.resolve().as_uri() + "?mode=ro", uri=True)) as db, \
            closing(sqlite3.connect(temp)) as out:
        db.backup(out)
        out.execute("PRAGMA journal_mode=DELETE")
        if out.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("BACKUP_FAILED")
    replace_file(temp, dst.with_suffix(".previous.db"))


def write_status(status, payload):
    from tempfile import TemporaryDirectory
    with TemporaryDirectory(dir=status.parent, ignore_cleanup_errors=True) as directory:
        temp = Path(directory) / "status.json"
        stage_status(temp, payload)
        replace_file(temp, status)
