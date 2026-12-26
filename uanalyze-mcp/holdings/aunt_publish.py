"""公開資料只在證據完整時使用。全市場缺報阻止發布，個股缺值只停用相依指標。"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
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


def _market_run(log, now, running):
    """市場排程在 Python 結束並檢查研究同步後才追加 exit。只認最後一輪。"""
    if running:
        # 舊 run_daily 被中止後可能永久殘留 running。仍在舊排程 72 小時上限內就保守等待。
        started = dt.datetime.fromisoformat(running["started_at"])
        if now - started <= dt.timedelta(hours=72):
            return None
    text = log.read_text(encoding="utf-8-sig")
    if not text.endswith("\n"):
        return None
    lines = text.splitlines()
    markers = [line for line in lines if line.startswith(("===", "market_update exit"))]
    if len(markers) < 2 or markers[-1] != lines[-1]:
        return None
    date = now.date().isoformat()
    begin = re.fullmatch(r"=== " + date + r" (\d{2}:\d{2}:\d{2})", markers[-2])
    end = re.fullmatch(r"market_update exit 0 (\d{2}:\d{2}:\d{2})", markers[-1])
    if not begin or not end:
        return None
    start = dt.datetime.fromisoformat(f"{date}T{begin[1]}")
    finish = dt.datetime.fromisoformat(f"{date}T{end[1]}")
    # update 寫狀態失敗時只記警告，不能讓上一次的空錯誤清單冒充本次成功。
    state = json.loads(log.with_name("research_sync_state.json").read_text(encoding="utf-8-sig"))
    synced = dt.datetime.fromisoformat(state["at"])
    if (state["date"] == date and state["errors"] == [] and start.time() >= dt.time(18, 30)
            and start <= synced <= finish <= now):
        return f"market_update:{start.isoformat()}:{finish.isoformat()}"
    return None


def _completed_run(folder, now):
    ops = folder / "ops_status.json"
    jobs = json.loads(ops.read_text(encoding="utf-8-sig"))["jobs"] if ops.exists() else {"run_daily": {}}
    running = jobs.get("run_daily", {}).get("running")
    market = folder / "market_update.log"
    if market.exists():
        return _market_run(market, now, running)

    # 尚未切換的安裝才使用舊排程。分享及通知的錯誤不影響市場資料。
    run = json.loads((folder / "last_run.json").read_text(encoding="utf-8-sig"))
    finished = dt.datetime.fromisoformat(run["finished_at"])
    if ("run_daily" in jobs and not running and finished.date() == now.date()
            and dt.time(18, 30) <= finished.time() <= now.time()
            and run["build"] in (0, 3) and run["invariants"] == run["freshness"] == 0
            and run["exit"] in (0, 13, 14, 15)):
        return run["finished_at"]
    return None


def wait_upstream(src, now, seconds):
    """開始匯出與換檔前都必須能辨識同一輪已完工的更新。"""
    start = time.monotonic()
    end = start + seconds
    while True:
        try:
            run = _completed_run(src.parent, now + dt.timedelta(seconds=time.monotonic() - start))
            if run:
                return run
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
