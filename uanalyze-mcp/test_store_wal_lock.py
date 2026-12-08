"""`market.db` 的 `database is locked` 重現與修正驗證（2026-12-09；100% 離線，資料庫都建在暫存目錄）。

事故：2026-12-07 22:30 全歷史回補在 `Store.upsert` 的 commit 等滿 60 秒後拋 `database is locked`（exit 2）。
根因：資料庫是 rollback journal 模式（`journal_mode=delete`），寫入方 commit 要拿獨佔鎖，
只要有任何連線還讀著沒放就得等。修正：改用 WAL，讀寫互不阻擋。

涵蓋：
1. 重現：舊模式下「有人讀著不放」時寫入方 commit 必定 `database is locked`；寫到一半時讀取方也讀不到。
2. 修正：`Store` 第一次寫入把既有資料庫切到 WAL；同一個情境寫入成功，讀取方讀到一致的資料。
3. 邊界：只讀不會改資料庫檔頭；切換當下有人在用就先不切、照常寫入；新建資料庫直接是 WAL；唯讀連線照常可用。
4. 測試守門：開正式資料庫來讀不會動到主檔；真的寫入一定被抓到（`run_tests._private_changes`）。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import run_tests
from holdings import store as store_mod
from holdings.store import Store

SHORT_WAIT_S = 0.4  # 測試裡的等鎖秒數（正式是 60 秒）；只要比「讀取方放手」短就能重現


def _mode(path: Path) -> str:
    c = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        return str(c.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    finally:
        c.close()


def _make_legacy_db(path: Path, rows: int = 50) -> None:
    """做出和事故當時一樣的資料庫：既有表、既有資料、rollback journal 模式。"""
    st = Store(path)
    st.upsert("names", [{"code": f"{1000 + i}", "market": "sii", "name": f"測試{i}"} for i in range(rows)])
    st.db.execute("PRAGMA journal_mode = DELETE").fetchone()
    st.db.close()
    assert _mode(path) == "delete"


def _hold_read(path: Path) -> tuple[sqlite3.Connection, sqlite3.Cursor]:
    """模擬長時間回測：查詢開始了、游標還沒讀完，讀取鎖（或 WAL 的讀取快照）一直握著。"""
    c = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=SHORT_WAIT_S)
    cur = c.execute("SELECT code FROM names ORDER BY code")
    cur.fetchone()
    return c, cur


def _release(conn: sqlite3.Connection, cur: sqlite3.Cursor) -> None:
    """讀取方放手。游標要先關：Python 的連線關閉時若還有沒讀完的游標，鎖會留到游標被回收才放。"""
    cur.close()
    conn.close()


class TestLockReproduction(unittest.TestCase):
    """改動前的行為：直接用 sqlite3 在 rollback journal 模式下重現，和 Store 的修正無關，永遠成立。"""

    def test_reader_holding_makes_writer_commit_fail_in_delete_mode(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            _make_legacy_db(db)
            reader, cur = _hold_read(db)
            writer = sqlite3.connect(str(db), timeout=SHORT_WAIT_S)
            try:
                writer.execute("INSERT OR REPLACE INTO names VALUES ('9999', 'sii', '新資料')")
                t0 = time.monotonic()
                with self.assertRaises(sqlite3.OperationalError) as ctx:
                    writer.commit()
                self.assertIn("database is locked", str(ctx.exception))
                self.assertGreaterEqual(time.monotonic() - t0, SHORT_WAIT_S * 0.8, "要等滿等鎖秒數才放棄，和事故一致")
            finally:
                writer.rollback()
                writer.close()
                _release(reader, cur)

    def test_writer_mid_transaction_blocks_new_reader_in_delete_mode(self):
        """反方向：寫入方進到 commit 階段時，新的讀取方也被擋（MCP 查詢逾時的來源之一）。"""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            _make_legacy_db(db)
            writer = sqlite3.connect(str(db), timeout=SHORT_WAIT_S, isolation_level=None)
            try:
                writer.execute("BEGIN EXCLUSIVE")
                writer.execute("INSERT OR REPLACE INTO names VALUES ('9999', 'sii', '新資料')")
                reader = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=SHORT_WAIT_S)
                try:
                    with self.assertRaises(sqlite3.OperationalError):
                        reader.execute("SELECT COUNT(*) FROM names").fetchone()
                finally:
                    reader.close()
            finally:
                writer.execute("ROLLBACK")
                writer.close()


class TestWalFix(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(store_mod, "SQLITE_BUSY_TIMEOUT_S", SHORT_WAIT_S)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {store_mod.NO_CKPT_ON_CLOSE_ENV: "0"}, clear=False)
        env.start()
        self.addCleanup(env.stop)

    def test_first_write_converts_legacy_db_and_reader_no_longer_blocks_writer(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            _make_legacy_db(db)
            first = Store(db)
            self.assertEqual(_mode(db), "delete", "只是開檔不能改資料庫檔頭")
            first.upsert("names", [{"code": "8888", "market": "otc", "name": "第一次寫入"}])
            first.db.close()
            self.assertEqual(_mode(db), "wal", "第一次寫入就要切到 WAL，而且關閉後仍然有效")

            reader, cur = _hold_read(db)  # 和重現測試完全相同的情境
            writer = Store(db)
            try:
                t0 = time.monotonic()
                n = writer.upsert("names", [{"code": "9999", "market": "sii", "name": "新資料"}])
                self.assertEqual(n, 1)
                self.assertLess(time.monotonic() - t0, SHORT_WAIT_S, "寫入不該再等讀取方放手")
                seen = 1 + len(cur.fetchall())
                self.assertEqual(seen, 51, "讀到一半的查詢看到的是它開始當下的資料（50 筆＋第一次寫入 1 筆），不含中途寫入的那筆")
                self.assertEqual(reader.execute("SELECT COUNT(*) FROM names").fetchone()[0], 52, "讀完之後的新查詢要看得到新資料")
            finally:
                writer.db.close()
                _release(reader, cur)

    def test_uncommitted_writer_does_not_block_reader_in_wal(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            _make_legacy_db(db)
            writer = Store(db)
            writer.upsert("names", [{"code": "8888", "market": "otc", "name": "切換"}])
            try:
                writer.db.execute("INSERT OR REPLACE INTO names VALUES ('9999', 'sii', '還沒 commit')")
                ro = Store(db, readonly=True)
                try:
                    self.assertEqual(ro.db.execute("SELECT COUNT(*) FROM names").fetchone()[0], 51)
                    self.assertEqual(ro.names()["8888"]["name"], "切換")
                finally:
                    ro.db.close()
                writer.db.commit()
            finally:
                writer.db.close()

    def test_read_only_use_never_touches_the_database_header(self):
        """MCP 查詢、回測、離線測試讀正式資料庫：開檔、查詢、關閉，檔案一個位元都不能變。"""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            _make_legacy_db(db)
            before = (db.stat().st_size, db.stat().st_mtime_ns, db.read_bytes())
            for _ in range(2):
                st = Store(db)
                self.assertEqual(len(st.names()), 50)
                self.assertEqual(st.latest_date("prices"), None)
                st.db.close()
            ro = Store(db, readonly=True)
            self.assertEqual(len(ro.names()), 50)
            ro.db.close()
            self.assertEqual(_mode(db), "delete")
            self.assertEqual((db.stat().st_size, db.stat().st_mtime_ns, db.read_bytes()), before)

    def test_conversion_blocked_by_active_reader_is_skipped_quickly_and_retried_next_time(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            _make_legacy_db(db)
            reader, cur = _hold_read(db)
            st = Store(db)
            with mock.patch.object(store_mod, "WAL_SWITCH_WAIT_MS", 200):
                t0 = time.monotonic()
                self.assertEqual(store_mod.enable_wal(st.db), "unknown", "有人讀著時切換要快速放棄，不能卡住")
                self.assertLess(time.monotonic() - t0, 2.0)
            _release(reader, cur)
            st.upsert("names", [{"code": "9999", "market": "sii", "name": "讀取方放手後照常寫入"}])
            st.db.close()
            self.assertEqual(_mode(db), "wal", "讀取方放手後，下一次寫入就切換成功")

    def test_new_database_starts_in_wal_and_memory_db_is_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "new.db"
            st = Store(db)
            st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}])
            st.db.close()
            self.assertEqual(_mode(db), "wal")
        mem = Store(":memory:")
        mem.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}])
        self.assertEqual(mem.db.execute("PRAGMA journal_mode").fetchone()[0], "memory")

    def test_schema_upgrade_on_open_does_not_break_pending_conversion(self):
        """舊資料庫缺欄位時，開檔會補欄位（寫入）；之後第一次 upsert 仍要能切到 WAL。"""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "old.db"
            raw = sqlite3.connect(str(db))
            raw.execute("CREATE TABLE market_quotes (code TEXT, date TEXT, market TEXT, close REAL, volume REAL, src TEXT, PRIMARY KEY (code, date))")
            raw.commit()
            raw.close()
            st = Store(db)
            st.upsert("market_quotes", [{"code": "2330", "date": "2026-12-08", "market": "sii", "open": 1, "high": 2, "low": 1, "close": 2, "volume": 3, "src": "t"}])
            st.db.close()
            self.assertEqual(_mode(db), "wal")
            chk = Store(db, readonly=True)
            self.assertEqual(chk.db.execute("SELECT high FROM market_quotes").fetchone()[0], 2)
            chk.db.close()


def _snapshot(folder: Path) -> dict[str, tuple[int, int]]:
    return {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in folder.iterdir() if p.is_file()}


class TestOfflineTestGuardUnderWal(unittest.TestCase):
    """`run_tests.py` 的「測試不得寫正式資料」檢查：WAL 模式下不誤報、也不漏報。"""

    def _wal_db_with_pending_frames(self, td: Path) -> Path:
        """做出「主檔之外還有沒併回去的 WAL 內容」的狀態（排程剛寫完、同時有人在讀時的常態）。"""
        db = td / "market.db"
        with mock.patch.dict(os.environ, {store_mod.NO_CKPT_ON_CLOSE_ENV: "0"}, clear=False):
            st = Store(db)
            st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}])
            st.db.close()
            holder = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
            holder.execute("SELECT COUNT(*) FROM names").fetchone()
            w = Store(db)
            w.upsert("names", [{"code": "2454", "market": "sii", "name": "聯發科"}])
            w.db.close()   # 不是最後一個連線，不會併回主檔
            holder.close()  # 唯讀連線關閉也不會併回
        self.assertGreater((td / "market.db-wal").stat().st_size, 0)
        return db

    def test_reading_the_real_db_during_tests_is_not_flagged(self):
        with tempfile.TemporaryDirectory() as tds:
            td = Path(tds)
            db = self._wal_db_with_pending_frames(td)
            before = _snapshot(td)
            time.sleep(0.05)
            with mock.patch.dict(os.environ, {store_mod.NO_CKPT_ON_CLOSE_ENV: "1"}, clear=False):
                st = Store(db)
                self.assertEqual(len(st.names()), 2)
                st.db.close()
            after = _snapshot(td)
            self.assertEqual(after["market.db"], before["market.db"], "只讀不能動到主檔")
            self.assertEqual(run_tests._private_changes(before, after), [])

    def test_without_the_env_flag_closing_would_rewrite_the_main_file(self):
        """對照組：證明上面那題不是空測試。沒設環境變數時，最後一個連線關閉會把 WAL 併回主檔。"""
        with tempfile.TemporaryDirectory() as tds:
            td = Path(tds)
            db = self._wal_db_with_pending_frames(td)
            before = _snapshot(td)
            time.sleep(0.05)
            with mock.patch.dict(os.environ, {store_mod.NO_CKPT_ON_CLOSE_ENV: "0"}, clear=False):
                st = Store(db)
                st.names()
                st.db.close()
            self.assertIn("market.db", run_tests._private_changes(before, _snapshot(td)))

    def test_a_test_that_really_writes_is_flagged(self):
        with tempfile.TemporaryDirectory() as tds:
            td = Path(tds)
            db = self._wal_db_with_pending_frames(td)
            before = _snapshot(td)
            time.sleep(0.05)
            with mock.patch.dict(os.environ, {store_mod.NO_CKPT_ON_CLOSE_ENV: "1"}, clear=False):
                st = Store(db)
                st.upsert("names", [{"code": "9999", "market": "sii", "name": "測試偷寫正式資料"}])
                st.db.close()
            self.assertEqual(run_tests._private_changes(before, _snapshot(td)), ["market.db-wal"])

    def test_rules_for_sidecar_files(self):
        f = run_tests._private_changes
        self.assertEqual(f({"a.db": (10, 1)}, {"a.db": (10, 1), "a.db-shm": (32768, 5), "a.db-wal": (0, 5)}), [],
                         "開檔產生的空 -wal 與 -shm 不算寫入")
        self.assertEqual(f({"a.db": (10, 1), "a.db-wal": (100, 1), "a.db-shm": (32768, 1)}, {"a.db": (10, 1)}), [],
                         "附屬檔被清掉本身不算；若真的併回主檔，主檔會變、另外被抓到")
        self.assertEqual(f({"a.db": (10, 1), "a.db-wal": (100, 1)}, {"a.db": (10, 1), "a.db-wal": (200, 2)}), ["a.db-wal"])
        self.assertEqual(f({"a.db": (10, 1)}, {"a.db": (10, 2)}), ["a.db"])
        self.assertEqual(f({"x.json": (1, 1)}, {}), ["x.json"], "一般檔案被刪掉要算")
        self.assertEqual(f({}, {"new.json": (1, 1)}), ["new.json"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
