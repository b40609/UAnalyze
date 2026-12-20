"""`market.db` 的 `database is locked` 重現與修正驗證（2026-12-09；100% 離線，資料庫都建在暫存目錄）。

事故：2026-12-07 22:30 全歷史回補在 `Store.upsert` 的 commit 等滿 60 秒後拋 `database is locked`（exit 2）。
根因：資料庫是 rollback journal 模式（`journal_mode=delete`），寫入方 commit 要拿獨佔鎖，
只要有任何連線還讀著沒放就得等。修正：改用 WAL，讀寫互不阻擋。

涵蓋：
1. 重現：舊模式下「有人讀著不放」時寫入方 commit 必定 `database is locked`；寫到一半時讀取方也讀不到。
2. 修正：`Store` 第一次寫入把既有資料庫切到 WAL；同一個情境寫入成功，讀取方讀到一致的資料。
3. 邊界：只讀不會改資料庫檔頭；切換當下有人在用就先不切、照常寫入，提交後與冷卻時間到再試，切成功才算數；
   新建資料庫直接是 WAL；唯讀連線照常可用。
4. 快取鍵：只有 -wal 變、主檔沒變時，指紋與寬表快取都要看得出資料變了。
5. 測試守門：開正式資料庫來讀不會動到主檔；真的寫入、或還沒併回的 -wal 內容不見了，一定被抓到（`run_tests._private_changes`）。
"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import sys
import tempfile
import threading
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

    def test_switch_blocked_by_reader_gives_up_quickly_and_restores_the_lock_wait(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            _make_legacy_db(db)
            reader, cur = _hold_read(db)
            raw = sqlite3.connect(str(db), timeout=7.5)  # 一條等鎖時間和 Store 不一樣的連線
            try:
                with mock.patch.object(store_mod, "WAL_SWITCH_WAIT_MS", 200):
                    t0 = time.monotonic()
                    self.assertEqual(store_mod.enable_wal(raw), "unknown", "有人讀著時切換要快速放棄，不能卡住")
                    self.assertLess(time.monotonic() - t0, 2.0)
                self.assertEqual(raw.execute("PRAGMA busy_timeout").fetchone()[0], 7500, "切換失敗後等鎖時間要還原成原本的")
                _release(reader, cur)
                self.assertEqual(store_mod.enable_wal(raw), "wal")
                self.assertEqual(raw.execute("PRAGMA busy_timeout").fetchone()[0], 7500, "切換成功後等鎖時間也要還原")
            finally:
                raw.close()

    def test_long_lived_writer_converts_right_after_the_blocking_reader_leaves(self):
        """審查 R1 第 3 項：排程用同一個 Store 連續寫幾百次。第一次寫入時剛好有人在讀、切換沒成功，
        不能就此放棄：這筆寫入一提交（代表讀取方已經放手）就要再試一次並切成功。"""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            _make_legacy_db(db)
            with mock.patch.object(store_mod, "WAL_SWITCH_WAIT_MS", 150), mock.patch.object(store_mod, "SQLITE_BUSY_TIMEOUT_S", 20.0):
                st = Store(db)
                reading = threading.Event()

                def brief_reader():  # 讀取方 0.8 秒後才放手：比切換願意等的 0.15 秒久（連線要在同一條執行緒開與關）
                    conn, cur = _hold_read(db)
                    reading.set()
                    time.sleep(0.8)
                    _release(conn, cur)

                t = threading.Thread(target=brief_reader)
                t.start()
                try:
                    self.assertTrue(reading.wait(10))
                    st.upsert("names", [{"code": "8001", "market": "sii", "name": "第一筆"}])  # 寫入前切換失敗 → 等讀取方 → 提交 → 再試
                finally:
                    t.join()
                self.assertFalse(st._wal_pending, "提交後那一次要切成功")
                self.assertEqual(_mode(db), "wal")
                reader2, cur2 = _hold_read(db)  # 之後再有人長時間讀，寫入不再被擋
                try:
                    t0 = time.monotonic()
                    st.upsert("names", [{"code": "8002", "market": "sii", "name": "第二筆"}])
                    self.assertLess(time.monotonic() - t0, 5.0)
                finally:
                    _release(reader2, cur2)
                    st.db.close()

    def test_failed_switch_is_retried_later_but_not_on_every_write(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            _make_legacy_db(db)
            st = Store(db)
            calls: list[float] = []

            def cannot_switch(_db):
                calls.append(time.monotonic())
                return "unknown"

            try:
                with mock.patch.object(store_mod, "enable_wal", side_effect=cannot_switch):
                    st.upsert("names", [{"code": "8001", "market": "sii", "name": "一"}])
                    self.assertEqual(len(calls), 2, "寫入前試一次，提交後再試一次")
                    for i in range(5):
                        st.upsert("names", [{"code": f"81{i:02d}", "market": "sii", "name": "多筆"}])
                        st.mark("probe", "sii", f"2026-12-0{i + 1}", 1)
                    self.assertEqual(len(calls), 2, "還在冷卻時間內，不能每一筆都再試（每試一次最多多等 2 秒）")
                    self.assertTrue(st._wal_pending)
                    st._wal_retry_at = 0.0  # 冷卻時間到
                    st.upsert("names", [{"code": "8200", "market": "sii", "name": "冷卻後"}])
                    self.assertEqual(len(calls), 4)
                st._wal_retry_at = 0.0
                st.mark("probe", "sii", "2026-12-09", 1)  # mark 也會帶動切換
                self.assertFalse(st._wal_pending)
                self.assertEqual(_mode(db), "wal")
            finally:
                st.db.close()

    def test_first_write_inside_a_transaction_converts_after_it_commits(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            _make_legacy_db(db)
            st = Store(db)
            try:
                st.db.execute("INSERT OR REPLACE INTO names VALUES ('7001', 'sii', '呼叫端自己先開了交易')")
                self.assertTrue(st.db.in_transaction)
                st.upsert("names", [{"code": "7002", "market": "sii", "name": "同一筆交易"}])
                self.assertFalse(st._wal_pending, "交易中不能切，但提交後要補切")
                self.assertEqual(_mode(db), "wal")
                self.assertEqual(st.db.execute("SELECT COUNT(*) FROM names WHERE code IN ('7001','7002')").fetchone()[0], 2)
            finally:
                st.db.close()

    def test_wal_file_is_trimmed_after_checkpoint(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            with mock.patch.object(store_mod, "WAL_SIZE_LIMIT_BYTES", 32 * 1024):
                st = Store(db)
            try:
                self.assertEqual(st.db.execute("PRAGMA journal_size_limit").fetchone()[0], 32 * 1024)
                st.upsert("names", [{"code": f"{i:05d}", "market": "sii", "name": "撐大預寫日誌" * 20} for i in range(4000)])
                wal = db.with_name("market.db-wal")
                self.assertGreater(wal.stat().st_size, 32 * 1024)
                # 用 RESTART：它只把寫入位置拉回檔頭、不縮檔（TRUNCATE 自己就會清空，測不出上限有沒有作用）
                st.db.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()
                self.assertGreater(wal.stat().st_size, 32 * 1024, "這題要成立，併回後 -wal 必須還是撐大的")
                st.upsert("names", [{"code": "99999", "market": "sii", "name": "併回後的第一筆"}])
                self.assertLessEqual(wal.stat().st_size, 32 * 1024, "併回主檔後 -wal 不能一直維持撐大後的大小")
            finally:
                st.db.close()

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


class TestCacheKeySeesWalWrites(unittest.TestCase):
    """審查 R1 第 1 項：WAL 模式下新寫入先進 -wal，主檔不變。拿主檔的大小與時間當快取鍵會一直命中過期資料。"""

    def setUp(self):
        env = mock.patch.dict(os.environ, {store_mod.NO_CKPT_ON_CLOSE_ENV: "0"}, clear=False)
        env.start()
        self.addCleanup(env.stop)

    def test_change_key_moves_when_only_the_wal_changed(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            st = Store(db)
            st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}])
            st.db.close()
            self.assertEqual(store_mod.db_change_key(db)[2:], (0, 0), "沒有 -wal 時後兩格是 0")
            reader = Store(db, readonly=True)  # 有人開著，寫入方關閉時就不會把 -wal 併回主檔
            writer = Store(db)
            try:
                keys = [store_mod.db_change_key(db)]
                main_before = (db.stat().st_size, db.stat().st_mtime_ns)
                for i in range(3):  # 寫入方連線一直開著、連寫三筆：每一筆都要讓指紋改變
                    time.sleep(0.02)
                    writer.upsert("names", [{"code": f"900{i}", "market": "sii", "name": "新"}])
                    keys.append(store_mod.db_change_key(db))
                self.assertEqual((db.stat().st_size, db.stat().st_mtime_ns), main_before, "這題要成立，主檔必須真的沒變")
                self.assertEqual(len(set(keys)), 4, keys)
                # 併回主檔後 -wal 從頭覆寫、大小可能不變：仍然要看得出變化
                writer.db.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()
                after_ckpt = store_mod.db_change_key(db)
                time.sleep(0.02)
                writer.upsert("names", [{"code": "9100", "market": "sii", "name": "併回後"}])
                self.assertNotEqual(store_mod.db_change_key(db), after_ckpt)
            finally:
                writer.db.close()
                reader.db.close()

    def test_read_only_open_and_close_does_not_move_the_change_key(self):
        """審查 R2：WAL 模式下光是開檔查詢就會生出 0 位元組的 -wal，關閉時又刪掉。沒有寫入，指紋就不能動。"""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            st = Store(db)
            st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}])
            st.db.close()
            wal = db.with_name("market.db-wal")
            base = store_mod.db_change_key(db)
            self.assertEqual(base[2:], (0, 0))
            saw_empty_wal = False
            for readonly in (True, False, True, False):
                time.sleep(0.02)
                s = Store(db, readonly=readonly)
                try:
                    self.assertEqual(len(s.names()), 1)
                    saw_empty_wal = saw_empty_wal or (wal.exists() and wal.stat().st_size == 0)
                    self.assertEqual(store_mod.db_change_key(db), base, f"連線開著（readonly={readonly}）")
                finally:
                    s.db.close()
                self.assertEqual(store_mod.db_change_key(db), base, f"連線關閉後（readonly={readonly}）")
            self.assertTrue(saw_empty_wal, "這題要成立，開檔查詢必須真的生出過空的 -wal")

    def test_strict_change_key_refuses_to_guess_when_the_wal_cannot_be_inspected(self):
        """PR #5 審查 R1 非阻擋 1：-wal 在但查不到資訊時，預設值和「沒有未併回寫入」長得一樣；strict 要丟例外。"""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            st = Store(db)
            st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}])
            st.db.close()
            base = store_mod.db_change_key(db)
            self.assertEqual(store_mod.db_change_key(db, strict=True), base, "沒有 -wal（查無此檔）兩種模式都當成 0")
            real_stat = Path.stat

            def stat(p, *a, **kw):
                if p.name.endswith("-wal"):
                    raise PermissionError("locked by scanner")
                return real_stat(p, *a, **kw)

            with mock.patch.object(Path, "stat", stat):
                self.assertEqual(store_mod.db_change_key(db), base, "既有呼叫端的行為不變")
                with self.assertRaises(PermissionError):
                    store_mod.db_change_key(db, strict=True)

    def test_read_only_open_escapes_the_path_in_the_uri(self):
        """PR #5 審查 R1 阻擋 1：資料夾名稱含 # 或 % 時，唯讀連線要開到同一個檔、真的唯讀、不在旁邊建出空檔。"""
        with tempfile.TemporaryDirectory() as td:
            for dname in ("proj#1", "rate%20test", "a b", "100%", "研究 #2"):
                base = Path(td) / dname
                base.mkdir()
                db = base / "market.db"
                st = Store(db)
                st.upsert("names", [{"code": "2330", "market": "sii", "name": dname}])
                st.db.close()
                before = sorted(p.name for p in Path(td).iterdir())
                ro = Store(db, readonly=True)
                try:
                    self.assertEqual(ro.names()["2330"]["name"], dname)
                    with self.assertRaises(sqlite3.OperationalError):
                        ro.db.execute("INSERT INTO names(code, market, name) VALUES ('1', 'sii', 'x')")
                finally:
                    ro.db.close()
                self.assertEqual(sorted(p.name for p in Path(td).iterdir()), before, dname)

    def test_checkpoint_between_the_two_stats_never_yields_an_older_states_key(self):
        """PR #3 審查 R3 非阻擋 1：指紋要查主檔與 -wal 兩個檔，兩次查詢之間剛好併回主檔時，
        不能拿到「寫入之前那個狀態」的指紋（會命中更舊的快取）。"""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            st = Store(db)
            st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}])
            st.db.close()
            before_write = store_mod.db_change_key(db)  # 狀態 0：只有主檔
            reader = Store(db, readonly=True)  # 有人開著，-wal 才會留著
            writer = Store(db)
            try:
                time.sleep(0.02)
                writer.upsert("names", [{"code": "9001", "market": "sii", "name": "新"}])
                in_wal = store_mod.db_change_key(db)  # 狀態 1：新資料在 -wal，主檔沒變
                self.assertEqual(in_wal[:2], before_write[:2], "這題要成立，新資料必須還在 -wal")
                self.assertNotEqual(in_wal[2:], (0, 0))
                time.sleep(0.02)
                real_stat = Path.stat
                seen: list[str] = []

                def stat_then_checkpoint(self_, *a, **kw):
                    res = real_stat(self_, *a, **kw)
                    if self_.name.startswith("market.db") and not seen:  # 第一個檔查完之後，馬上併回主檔
                        seen.append(self_.name)
                        row = writer.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                        self.assertEqual(row[0], 0, "這題要成立，併回主檔必須真的做完")
                    return res

                with mock.patch.object(Path, "stat", stat_then_checkpoint):
                    racy = store_mod.db_change_key(db)
                self.assertEqual(len(seen), 1)
                after = store_mod.db_change_key(db)  # 狀態 2：新資料已在主檔
                self.assertNotEqual(after[:2], before_write[:2], "這題要成立，併回後主檔必須真的變了")
                self.assertNotEqual(racy, before_write, "拿到了寫入之前那個狀態的指紋")
            finally:
                writer.db.close()
                reader.db.close()

    def test_market_panel_disk_cache_survives_read_only_reopens(self):
        """審查 R2：寬表磁碟快取只建一次。中間夾幾次沒有寫入的開關檔，之後還是要命中。"""
        from holdings import sim_engine as sim_mod

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"UANALYZE_DISABLE_DISK_CACHE": "0"}, clear=False):
            db = Path(td) / "market.db"
            days, d = [], dt.date(2025, 1, 2)
            while len(days) < 25:
                if d.weekday() < 5:
                    days.append(d.isoformat())
                d += dt.timedelta(days=1)
            st = Store(db)
            st.upsert("names", [{"code": "0050", "market": "sii", "name": "台灣50"}, {"code": "2330", "market": "sii", "name": "台積電"}])
            st.upsert("market_quotes", [{"code": c, "date": iso, "market": "sii", "open": 100.0 + i, "high": 101.0 + i, "low": 99.0 + i,
                                         "close": 100.0 + i, "volume": 5000.0, "src": "t"} for i, iso in enumerate(days) for c in ("0050", "2330")])
            st.db.close()
            saves, hits = [], []
            real_save, real_load = sim_mod._save_panel_to_disk, sim_mod._load_panel_from_disk

            def spy_save(path, panel):
                saves.append(path.name)
                return real_save(path, panel)

            def spy_load(path):
                got = real_load(path)
                hits.append(got is not None)
                return got

            def load_once(readonly: bool):
                with sim_mod._PANEL_LOCK:
                    sim_mod._PANEL_CACHE.clear()  # 模擬另一個行程：只剩磁碟快取可用
                s = Store(db, readonly=readonly)
                try:
                    return sim_mod.load_market_panel(s, start_date=days[0], use_cache=True, disk_cache=True)
                finally:
                    s.db.close()

            try:
                with mock.patch.object(sim_mod, "_save_panel_to_disk", side_effect=spy_save), \
                        mock.patch.object(sim_mod, "_load_panel_from_disk", side_effect=spy_load):
                    self.assertEqual(load_once(False).dates[-1], days[-1])
                    for readonly in (True, False, True):
                        time.sleep(0.02)
                        probe = Store(db)  # 像 MCP 工具那樣：預設可寫的連線，只查不寫
                        probe.names()
                        probe.db.close()
                        time.sleep(0.02)
                        self.assertEqual(load_once(readonly).dates[-1], days[-1])
                self.assertEqual(len(saves), 1, f"沒有寫入就不該重建磁碟快取：{saves}")
                self.assertEqual(hits, [False, True, True, True], "第一次沒有快取，之後三次都要命中")
            finally:
                with sim_mod._PANEL_LOCK:
                    sim_mod._PANEL_CACHE.clear()

    def test_market_panel_cache_is_not_stale_after_a_wal_only_write(self):
        from holdings import sim_engine as sim_mod

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"UANALYZE_DISABLE_DISK_CACHE": "0"}, clear=False):
            db = Path(td) / "market.db"
            days, d = [], dt.date(2025, 1, 2)
            while len(days) < 25:
                if d.weekday() < 5:
                    days.append(d.isoformat())
                d += dt.timedelta(days=1)
            st = Store(db)
            st.upsert("names", [{"code": "0050", "market": "sii", "name": "台灣50"}, {"code": "2330", "market": "sii", "name": "台積電"}])
            st.upsert("market_quotes", [{"code": c, "date": iso, "market": "sii", "open": 100.0 + i, "high": 101.0 + i, "low": 99.0 + i,
                                         "close": 100.0 + i, "volume": 5000.0, "src": "t"} for i, iso in enumerate(days) for c in ("0050", "2330")])
            st.db.close()
            ro = Store(db, readonly=True)
            try:
                first = sim_mod.load_market_panel(ro, start_date=days[0], use_cache=True, disk_cache=True)
                self.assertEqual(first.dates[-1], days[-1])
                main_before = (db.stat().st_size, db.stat().st_mtime_ns)
                time.sleep(0.05)
                w = Store(db)
                w.upsert("market_quotes", [{"code": c, "date": "2025-02-10", "market": "sii", "open": 200.0, "high": 201.0, "low": 199.0,
                                            "close": 200.0, "volume": 9000.0, "src": "t"} for c in ("0050", "2330")])
                w.db.close()
                self.assertEqual((db.stat().st_size, db.stat().st_mtime_ns), main_before, "這題要成立，新資料必須只在 -wal 裡")
                self.assertEqual(sim_mod.load_market_panel(ro, start_date=days[0], use_cache=True, disk_cache=True).dates[-1],
                                 "2025-02-10", "記憶體快取不能回舊資料")
                with sim_mod._PANEL_LOCK:
                    sim_mod._PANEL_CACHE.clear()
                self.assertEqual(sim_mod.load_market_panel(ro, start_date=days[0], use_cache=True, disk_cache=True).dates[-1],
                                 "2025-02-10", "磁碟快取不能回舊資料")
            finally:
                ro.db.close()
                with sim_mod._PANEL_LOCK:
                    sim_mod._PANEL_CACHE.clear()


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
        if not hasattr(sqlite3.Connection, "setconfig"):
            self.skipTest("sqlite3.Connection.setconfig 需要 Python 3.12+")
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
            changes = run_tests._private_changes(before, _snapshot(td))
            if hasattr(sqlite3.Connection, "setconfig"):
                self.assertEqual(changes, ["market.db-wal"])
            else:
                self.assertIn("market.db-wal", changes)

    def test_losing_unmerged_wal_content_is_flagged(self):
        """審查 R1 第 2 項：用真的資料庫走一遍——-wal 被清空或刪掉後查詢少了一筆，守門必須報出來。"""
        with tempfile.TemporaryDirectory() as tds:
            td = Path(tds)
            db = self._wal_db_with_pending_frames(td)
            wal = td / "market.db-wal"

            def count() -> int:
                c = Store(db, readonly=True)
                try:
                    return c.db.execute("SELECT COUNT(*) FROM names").fetchone()[0]
                finally:
                    c.db.close()

            self.assertEqual(count(), 2)
            before = _snapshot(td)
            wal.write_bytes(b"")
            self.assertEqual(count(), 1, "這題要成立，清空 -wal 必須真的讓資料少一筆")
            self.assertIn("market.db-wal", run_tests._private_changes(before, _snapshot(td)))
            wal.unlink()
            self.assertIn("market.db-wal", run_tests._private_changes(before, _snapshot(td)))

    def test_rules_for_sidecar_files(self):
        f = run_tests._private_changes
        self.assertEqual(f({"a.db": (10, 1)}, {"a.db": (10, 1), "a.db-shm": (32768, 5), "a.db-wal": (0, 5)}), [],
                         "開檔產生的空 -wal 與 -shm 不算寫入")
        self.assertEqual(f({"a.db": (10, 1), "a.db-wal": (0, 1), "a.db-shm": (32768, 1)}, {"a.db": (10, 1)}), [],
                         "空的 -wal 與 -shm 被清掉不算")
        self.assertEqual(f({"a.db": (10, 1), "a.db-wal": (100, 1), "a.db-shm": (32768, 1)}, {"a.db": (10, 1)}), ["a.db-wal"],
                         "原本有內容的 -wal 被刪掉：還沒併回主檔的正式資料不見了，一定要抓到")
        self.assertEqual(f({"a.db": (10, 1), "a.db-wal": (100, 1)}, {"a.db": (10, 1), "a.db-wal": (0, 2)}), ["a.db-wal"],
                         "原本有內容的 -wal 被清空也一樣")
        self.assertEqual(f({"a.db": (10, 1), "a.db-wal": (100, 1)}, {"a.db": (10, 1), "a.db-wal": (200, 2)}), ["a.db-wal"])
        self.assertEqual(f({"a.db": (10, 1)}, {"a.db": (10, 2)}), ["a.db"])
        self.assertEqual(f({"x.json": (1, 1)}, {}), ["x.json"], "一般檔案被刪掉要算")
        self.assertEqual(f({}, {"new.json": (1, 1)}), ["new.json"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
