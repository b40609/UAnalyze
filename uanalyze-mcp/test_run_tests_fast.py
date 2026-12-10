"""run_tests.py 快慢兩層與暫存資料庫隔離的離線測試（階段 F 提案 3；100% 離線，資料一律寫在暫存目錄）。

1. 預設（不加 --fast）是完整版：一支接一支跑、清掉外層殘留的快層旗標，慢項照跑。
2. --fast：設快層旗標、多支同時跑，最後列出跳過的慢項並提醒合併前跑完整版；--list／--fast --list 列得出來。
3. SLOW_CASES 登記和測試檔裡的 @slow_case 標記兩邊一致；慢項只在快層跳過。
4. 沒有正式資料庫的 checkout：測試經由預設路徑建資料庫時，落在暫存目錄，不在 private/data/ 建空的 market.db。
"""
from __future__ import annotations

import ast
import contextlib
import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import run_tests


def _fake_result(returncode: int = 0):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout="", stderr=""), 0.01


class _Recorder:
    """替換 run_tests._run_one 與 ThreadPoolExecutor：記下每支拿到的環境變數與同時跑的支數，不真的跑測試。"""

    def __init__(self):
        self.envs: dict[str, dict[str, str]] = {}
        self.isolate: dict[str, bool] = {}
        self.max_workers: list[int] = []

    def run_one(self, name, env, isolate_db):
        self.envs[name] = dict(env)
        self.isolate[name] = isolate_db
        return _fake_result()

    def pool(self, max_workers):
        self.max_workers.append(max_workers)
        return ThreadPoolExecutor(max_workers=max_workers)


def _main(argv, rec: _Recorder, extra_env: dict[str, str] | None = None) -> tuple[int, str]:
    out = io.StringIO()
    env = {k: v for k, v in os.environ.items() if k not in (run_tests.FAST_ENV, "UANALYZE_DB_PATH")}
    env.update(extra_env or {})
    with mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(run_tests, "_run_one", rec.run_one), \
            mock.patch.object(run_tests, "ThreadPoolExecutor", rec.pool), \
            contextlib.redirect_stdout(out):
        code = run_tests.main(argv)
    return code, out.getvalue()


class TestFastAndFullModes(unittest.TestCase):
    def test_default_is_full_sequential_and_ignores_leftover_fast_flag(self):
        rec = _Recorder()
        code, out = _main(["--no-private-check"], rec, {run_tests.FAST_ENV: "1"})
        self.assertEqual(code, 0)
        self.assertEqual(list(rec.envs), list(run_tests.OFFLINE_TESTS), "完整版要跑清單上的每一支，依清單順序")
        self.assertEqual(rec.max_workers, [1], "完整版一支接一支跑")
        leaked = [n for n, e in rec.envs.items() if run_tests.FAST_ENV in e]
        self.assertEqual(leaked, [], "外層殘留的快層旗標不能讓完整版跳過慢項")
        self.assertNotIn("快層模式", out)

    def test_fast_sets_flag_runs_in_parallel_and_says_what_it_skipped(self):
        rec = _Recorder()
        with mock.patch("os.cpu_count", return_value=4):
            code, out = _main(["--fast", "--no-private-check"], rec)
        self.assertEqual(code, 0)
        self.assertEqual(set(rec.envs), set(run_tests.OFFLINE_TESTS), "快層也跑每一支，只跳過支裡登記的慢項")
        self.assertTrue(all(e.get(run_tests.FAST_ENV) == "1" for e in rec.envs.values()))
        self.assertGreater(rec.max_workers[0], 1, "快層要多支同時跑")
        self.assertIn("快層模式", out)
        self.assertIn("合併前必須跑完整版：python -X utf8 uanalyze-mcp/run_tests.py", out)
        for cases in run_tests.SLOW_CASES.values():
            for case in cases:
                self.assertIn(case, out, f"快層沒有列出跳過的慢項 {case}")

    def test_duplicate_targets_do_not_swallow_earlier_failure(self):
        """R1 P1-1 回歸：重複指定同一測試檔時，第一次失敗不可被第二次成功覆寫吞掉。"""
        codes = iter((1, 0))
        rec = _Recorder()
        rec.run_one = lambda name, env, iso: _fake_result(next(codes))
        target = run_tests.OFFLINE_TESTS[0]
        code, out = _main(["--jobs", "1", "--no-private-check", target, target], rec)
        self.assertEqual(code, 1, out)
        self.assertIn(f"FAIL  {target}", out)
        self.assertIn(f"PASS  {target}", out)
        self.assertIn("1/2 支通過", out)

    def test_jobs_overrides_worker_count(self):
        rec = _Recorder()
        _main(["--fast", "--jobs", "1", "--no-private-check"], rec)
        self.assertEqual(rec.max_workers, [1])

    def test_failure_in_fast_mode_still_returns_nonzero(self):
        rec = _Recorder()
        target = run_tests.OFFLINE_TESTS[3]
        rec.run_one = lambda name, env, iso: _fake_result(1 if name == target else 0)
        code, out = _main(["--fast", "--no-private-check"], rec)
        self.assertEqual(code, 1)
        self.assertIn(f"FAIL  {target}", out)

    def test_list_and_fast_list(self):
        code, out = _main(["--list"], _Recorder())
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), list(run_tests.OFFLINE_TESTS), "--list 輸出維持一行一支")
        code, out = _main(["--fast", "--list"], _Recorder())
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("\n".join(run_tests.OFFLINE_TESTS)))
        self.assertIn("快層（--fast）會跳過的慢項", out)
        for f, cases in run_tests.SLOW_CASES.items():
            for case, why in cases.items():
                self.assertIn(f"{f}  {case}：{why}", out)


def _decorated_slow_cases(path: Path) -> set[str]:
    """用 AST 找出測試檔裡所有標了 @slow_case（或 @run_tests.slow_case）的類別與「類別.方法」。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()

    def is_slow(dec) -> bool:
        return (isinstance(dec, ast.Name) and dec.id == "slow_case") or \
            (isinstance(dec, ast.Attribute) and dec.attr == "slow_case")

    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        if any(is_slow(d) for d in node.decorator_list):
            found.add(node.name)
        for item in node.body:
            if isinstance(item, ast.FunctionDef) and any(is_slow(d) for d in item.decorator_list):
                found.add(f"{node.name}.{item.name}")
    return found


class TestSlowCaseRegistry(unittest.TestCase):
    def test_registry_matches_decorators_in_test_files(self):
        self.assertTrue(run_tests.SLOW_CASES, "SLOW_CASES 不該是空的")
        for f in run_tests.SLOW_CASES:
            self.assertIn(f, run_tests.OFFLINE_TESTS, f"{f} 不在必跑清單，登記慢項沒有意義")
        on_disk = {p.name: _decorated_slow_cases(p) for p in sorted(HERE.glob("test_*.py"))}
        on_disk = {f: cases for f, cases in on_disk.items() if cases}
        registered = {f: set(cases) for f, cases in run_tests.SLOW_CASES.items()}
        self.assertEqual(on_disk, registered, "SLOW_CASES 和測試檔裡的 @slow_case 標記不一致")

    def test_slow_case_skips_only_in_fast_mode(self):
        def make():
            class Probe(unittest.TestCase):
                def test_x(self):
                    pass
            return Probe

        qual = make().__qualname__
        with mock.patch.dict(run_tests.SLOW_CASES, {Path(__file__).name: {qual: "測試用"}}):
            with mock.patch.dict(os.environ, {run_tests.FAST_ENV: "1"}):
                fast = run_tests.slow_case(make())
            env = {k: v for k, v in os.environ.items() if k != run_tests.FAST_ENV}
            with mock.patch.dict(os.environ, env, clear=True):
                full = run_tests.slow_case(make())
        self.assertTrue(getattr(fast, "__unittest_skip__", False), "快層要跳過慢項")
        self.assertIn("快層跳過：測試用", fast.__unittest_skip_why__)
        self.assertFalse(getattr(full, "__unittest_skip__", False), "完整版不能跳過慢項")

    def test_unregistered_slow_case_fails_loudly(self):
        class NotRegistered(unittest.TestCase):
            pass

        with self.assertRaises(LookupError):
            run_tests.slow_case(NotRegistered)

    def test_real_slow_cases_are_skipped_in_fast_mode(self):
        """真的匯入測試檔：快層下每個登記的慢項都回報「快層跳過」，而且一個都沒執行。"""
        env = {**os.environ, run_tests.FAST_ENV: "1", "PYTHONUTF8": "1", "UANALYZE_DOTENV": "0",
               "UANALYZE_WINCRED": "0", "UANALYZE_DISABLE_DISK_CACHE": "1"}
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            env["UANALYZE_DB_PATH"] = str(Path(td) / "market.db")
            for f, cases in run_tests.SLOW_CASES.items():
                ids = [f"{f[:-3]}.{case}" for case in cases]
                r = subprocess.run([sys.executable, "-X", "utf8", "-m", "unittest", "-v", *ids], cwd=HERE, env=env,
                                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                                   check=False)
                self.assertEqual(r.returncode, 0, r.stderr[-2000:])
                self.assertIn("快層跳過", r.stderr)
                self.assertNotIn(" ... ok", r.stderr, f"{f} 的慢項在快層還是跑了")
            self.assertFalse((Path(td) / "market.db").exists(), "快層跳過的慢項不該建資料庫")


class TestNoOfficialDbIsolation(unittest.TestCase):
    """沒有正式資料庫的 checkout：用假的 repo 結構實跑 run_tests.main，確認 private/data/ 不會多出空的 market.db。"""

    FAKE_TEST = textwrap.dedent('''
        import os, sqlite3
        from pathlib import Path
        # 和 holdings/store.py 的 DEFAULT_DB 同一套規則：有 UANALYZE_DB_PATH 用它，否則用 repo 的 private/data/market.db
        p = Path(os.environ["UANALYZE_DB_PATH"]) if os.environ.get("UANALYZE_DB_PATH") else \\
            Path(__file__).resolve().parent.parent / "private" / "data" / "market.db"
        p.parent.mkdir(parents=True, exist_ok=True)
        sqlite3.connect(p).execute("CREATE TABLE IF NOT EXISTS t (x)").connection.close()
        print(p)
    ''')

    def _run(self, *, isolation_patch=None) -> tuple[int, str, Path]:
        td = Path(tempfile.mkdtemp(prefix="fake-repo-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(td, ignore_errors=True))
        mcp = td / "uanalyze-mcp"
        mcp.mkdir()
        (mcp / "test_fake_db.py").write_text(self.FAKE_TEST, encoding="utf-8")
        (td / "private").mkdir()
        out = io.StringIO()
        env = {k: v for k, v in os.environ.items() if k not in ("UANALYZE_DB_PATH", run_tests.FAST_ENV)}
        patches = [mock.patch.object(run_tests, "HERE", mcp), mock.patch.object(run_tests, "PRIVATE", td / "private"),
                   mock.patch.object(run_tests, "OFFLINE_TESTS", ("test_fake_db.py",)),
                   mock.patch.dict(os.environ, env, clear=True)]
        if isolation_patch is not None:
            patches.append(mock.patch.object(run_tests, "_needs_db_isolation", isolation_patch))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(contextlib.redirect_stdout(out))
            code = run_tests.main(["test_fake_db.py"])
        return code, out.getvalue(), td / "private" / "data" / "market.db"

    def test_missing_official_db_goes_to_temp_path(self):
        code, out, db = self._run()
        self.assertEqual(code, 0, out)
        self.assertFalse(db.exists(), "沒有正式資料庫時，測試不得在 private/data/ 建出空的 market.db")
        self.assertIn("暫存資料庫路徑", out)
        self.assertIn("private/ 變動 0 個檔", out)

    def test_without_isolation_the_private_check_turns_red(self):
        """突變對照：拿掉隔離就會在 private/data/ 建出空庫，而且被 private/ 比對抓到。"""
        code, out, db = self._run(isolation_patch=lambda env: False)
        self.assertEqual(code, 1, out)
        self.assertTrue(db.exists())
        self.assertIn("data", out)
        self.assertIn("market.db", out)

    def test_existing_official_db_or_explicit_path_is_not_redirected(self):
        """R1 P1-2 回歸：不存在、0-byte 或僅含空表的空殼檔仍要隔離；僅含實際公開行情的正式庫或顯式路徑不改導。"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            priv = Path(td) / "private"
            (priv / "data").mkdir(parents=True)
            db = priv / "data" / "market.db"
            with mock.patch.object(run_tests, "PRIVATE", priv):
                self.assertTrue(run_tests._needs_db_isolation({}))
                self.assertFalse(run_tests._needs_db_isolation({"UANALYZE_DB_PATH": "X:/official/market.db"}))
                # 0-byte 空殼檔不可被當成正式資料庫
                db.write_bytes(b"")
                self.assertTrue(run_tests._needs_db_isolation({}))
                # 僅含空表結構的 SQLite 空殼庫也不可被當成正式資料庫
                conn = sqlite3.connect(db)
                conn.execute("CREATE TABLE names (code TEXT, market TEXT, name TEXT)")
                conn.execute("CREATE TABLE market_quotes (code TEXT, date TEXT, close REAL)")
                conn.commit()
                conn.close()
                self.assertTrue(run_tests._needs_db_isolation({}))
                # 僅含名稱與行情但缺少 revenue / fin_market 的殘缺庫仍要隔離
                conn = sqlite3.connect(db)
                conn.execute("INSERT INTO names VALUES ('3017', 'sii', '奇鋐')")
                conn.execute("INSERT INTO market_quotes VALUES ('3017', '2026-12-01', 600.0)")
                conn.commit()
                conn.close()
                self.assertTrue(run_tests._needs_db_isolation({}))
                # 具備四張核心表但缺少必要欄位（如 revenue.yoy）或缺少 fin/per/insti 表的殘缺庫仍要隔離
                conn = sqlite3.connect(db)
                conn.execute("CREATE TABLE revenue (code TEXT, date TEXT, revenue REAL)")
                conn.execute("CREATE TABLE fin_market (code TEXT, date TEXT, revenue_q REAL)")
                conn.execute("INSERT INTO revenue VALUES ('3017', '2026-10', 1000.0)")
                conn.execute("INSERT INTO fin_market VALUES ('3017', '2026Q3', 3000.0)")
                conn.commit()
                conn.close()
                self.assertTrue(run_tests._needs_db_isolation({}))
                # 寫齊符合 Store.SCHEMA 完整欄位的 7 張核心表與資料列，才視為有效正式資料庫
                db.unlink()
                from holdings.store import Store
                st = Store(db)
                try:
                    st.upsert("names", [{"code": "3017", "market": "sii", "name": "奇鋐"}])
                    st.upsert("market_quotes", [{"code": "3017", "date": "2026-12-01", "market": "sii", "close": 600.0}])
                    st.upsert("revenue", [{"code": "3017", "date": "2026-10", "revenue": 1000.0, "yoy": 20.0}])
                    st.upsert("fin_market", [{"code": "3017", "date": "2026Q3", "market": "sii", "revenue_q": 3000.0}])
                finally:
                    st.db.close()
                self.assertFalse(run_tests._needs_db_isolation({}))

    def test_gq20_uses_golden_fixture_and_never_touches_network_on_empty_shell_db(self):
        """R1 P1-2 回歸：DEFAULT_DB 為 0-byte 或空表空殼檔時，GQ20 必自動備份黃金夾具且零對外網路呼叫。"""
        probe = textwrap.dedent('''
            import subprocess, sys, unittest
            from pathlib import Path
            from unittest.mock import patch
            import test_system_invariants as inv

            real_run = subprocess.run
            child_guard = """
            import runpy, sys
            def reject_network(event, args):
                if event in {"socket.getaddrinfo", "socket.connect"}:
                    print(f"BLOCKED outbound {event}: {args[:2]!r}", file=sys.stderr, flush=True)
                    raise SystemExit(86)
            sys.addaudithook(reject_network)
            runpy.run_path(sys.argv[1], run_name="__main__")
            """

            def guarded_run(args, **kwargs):
                bridge = str(Path(args[-1]).resolve())
                return real_run([args[0], "-X", "utf8", "-c", child_guard, bridge], **kwargs)

            suite = unittest.TestSuite([
                inv.TestLayer4GoldenQueriesAndRepoGovernance("test_gq20_legacy_bridge_routes_to_5_0_engine"),
            ])
            with patch.object(subprocess, "run", side_effect=guarded_run):
                res = unittest.TextTestRunner(verbosity=2).run(suite)
            raise SystemExit(0 if res.wasSuccessful() else 1)
        ''')
        base_env = {
            **os.environ,
            "PYTHONUTF8": "1",
            "UANALYZE_DOTENV": "0",
            "UANALYZE_WINCRED": "0",
            "UANALYZE_REMOTE_ENABLED": "0",
            "UANALYZE_DISABLE_DISK_CACHE": "1",
        }
        base_env.pop(run_tests.FAST_ENV, None)
        with tempfile.TemporaryDirectory(prefix="gq20-shell-", ignore_cleanup_errors=True) as td:
            # 情境 A：0-byte 空殼檔
            db_zero = Path(td) / "zero.db"
            db_zero.write_bytes(b"")
            r0 = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", probe],
                cwd=HERE, env={**base_env, "UANALYZE_DB_PATH": str(db_zero)},
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
            )
            self.assertEqual(r0.returncode, 0, f"0-byte 空殼失敗：\n{r0.stdout}\n{r0.stderr}")

            # 情境 B：僅有空表結構的 SQLite 檔
            db_empty = Path(td) / "empty_tables.db"
            conn = sqlite3.connect(db_empty)
            conn.execute("CREATE TABLE names (code TEXT, market TEXT, name TEXT)")
            conn.execute("CREATE TABLE market_quotes (code TEXT, date TEXT, close REAL)")
            conn.commit()
            conn.close()
            r1 = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", probe],
                cwd=HERE, env={**base_env, "UANALYZE_DB_PATH": str(db_empty)},
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
            )
            self.assertEqual(r1.returncode, 0, f"空表空殼失敗：\n{r1.stdout}\n{r1.stderr}")

            # 情境 C：僅有名稱與行情（缺 3017 或缺 revenue／fin_market）的殘缺庫
            db_partial = Path(td) / "partial.db"
            conn = sqlite3.connect(db_partial)
            conn.execute("CREATE TABLE names (code TEXT, market TEXT, name TEXT)")
            conn.execute("CREATE TABLE market_quotes (code TEXT, date TEXT, close REAL)")
            conn.execute("INSERT INTO names VALUES ('2330', 'sii', '台積電')")
            conn.execute("INSERT INTO market_quotes VALUES ('2330', '2026-12-01', 1000.0)")
            conn.commit()
            conn.close()
            r2 = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", probe],
                cwd=HERE, env={**base_env, "UANALYZE_DB_PATH": str(db_partial)},
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
            )
            self.assertEqual(r2.returncode, 0, f"殘缺庫失敗：\n{r2.stdout}\n{r2.stderr}")

            # 情境 D（R2 P1 回歸）：四張核心表都有 3017，但缺少 revenue.yoy 等必要欄位
            db_missing_cols = Path(td) / "missing_cols.db"
            conn = sqlite3.connect(db_missing_cols)
            conn.executescript("""
                CREATE TABLE names (code TEXT PRIMARY KEY, market TEXT, name TEXT);
                CREATE TABLE market_quotes (code TEXT, date TEXT, close REAL, PRIMARY KEY (code, date));
                CREATE TABLE revenue (code TEXT, date TEXT, revenue REAL, PRIMARY KEY (code, date));
                CREATE TABLE fin_market (code TEXT, date TEXT, revenue_q REAL, PRIMARY KEY (code, date));
                INSERT INTO names VALUES ('3017', 'sii', '奇鋐');
                INSERT INTO market_quotes VALUES ('3017', '2026-12-01', 600.0);
                INSERT INTO revenue VALUES ('3017', '2026-10', 1000.0);
                INSERT INTO fin_market VALUES ('3017', '2026Q3', 3000.0);
            """)
            conn.close()
            r3 = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", probe],
                cwd=HERE, env={**base_env, "UANALYZE_DB_PATH": str(db_missing_cols)},
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
            )
            self.assertEqual(r3.returncode, 0, f"缺欄四表失敗：\n{r3.stdout}\n{r3.stderr}")

            # 情境 E（R2 P1 回歸）：完整黃金夾具僅移除 revenue.yoy 欄位
            import test_system_invariants as inv
            db_drop_yoy = Path(td) / "drop_yoy.db"
            fx = inv._build_golden_fixture_store()
            try:
                dst = sqlite3.connect(db_drop_yoy)
                try:
                    fx.db.backup(dst)
                    dst.execute("ALTER TABLE revenue DROP COLUMN yoy")
                    dst.commit()
                finally:
                    dst.close()
            finally:
                fx.db.close()
            r4 = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", probe],
                cwd=HERE, env={**base_env, "UANALYZE_DB_PATH": str(db_drop_yoy)},
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
            )
            self.assertEqual(r4.returncode, 0, f"黃金夾具缺 yoy 失敗：\n{r4.stdout}\n{r4.stderr}")

            # 情境 F（R3 P1 回歸）：完整黃金夾具僅缺 margin 表或缺索引，GQ20 不可沿用並由 Store() 建回表改寫原檔
            import hashlib
            for drop_label, drop_sql in (
                ("drop_margin", "DROP TABLE margin"),
                ("drop_idx", "DROP INDEX idx_market_quotes_date"),
            ):
                db_drop = Path(td) / f"{drop_label}.db"
                fx2 = inv._build_golden_fixture_store()
                try:
                    dst = sqlite3.connect(db_drop)
                    try:
                        fx2.db.backup(dst)
                        dst.execute(drop_sql)
                        dst.commit()
                    finally:
                        dst.close()
                finally:
                    fx2.db.close()
                self.assertFalse(run_tests.has_populated_db(db_drop, required_code="3017"), f"{drop_label} 不應判為完整庫")
                sha_before = hashlib.sha256(db_drop.read_bytes()).hexdigest()
                rf = subprocess.run(
                    [sys.executable, "-X", "utf8", "-c", probe],
                    cwd=HERE, env={**base_env, "UANALYZE_DB_PATH": str(db_drop), "UANALYZE_SQLITE_NO_CKPT_ON_CLOSE": "1"},
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False,
                )
                self.assertEqual(rf.returncode, 0, f"{drop_label} GQ20 失敗：\n{rf.stdout}\n{rf.stderr}")
                self.assertEqual(
                    hashlib.sha256(db_drop.read_bytes()).hexdigest(), sha_before,
                    f"{drop_label} GQ20 不得改寫原始資料庫檔案",
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
