"""單一測試入口：全專案離線測試清單只寫在這裡（A-19＋B-03）。

用法（在 repo 根目錄或 uanalyze-mcp/ 都可以）：
    python -X utf8 uanalyze-mcp/run_tests.py            # 完整版：跑全部，任一支失敗就回非 0（合併前必跑）
    python -X utf8 uanalyze-mcp/run_tests.py --fast     # 快層：跳過 SLOW_CASES 的慢項、多支同時跑（開發中反覆跑用）
    python -X utf8 uanalyze-mcp/run_tests.py --list     # 只列出清單（加 --fast 另列快層會跳過的慢項）
    python -X utf8 uanalyze-mcp/run_tests.py test_ops_visibility.py   # 只跑指定的

AGENTS.md、CLAUDE.md、NOW.md、README 與 pyproject.toml 都指向這份清單；
`test_doc_commands.py` 會檢查「磁碟上的 test_*.py」都登記在這份清單或 EXCLUDED，新增測試檔忘了登記會直接紅。

另外在跑完後比對 `private/` 的檔案修改時間：離線測試不得改到正式資料（UA-X-01 的防呆）。
沒有正式資料庫的 checkout（例如新開的 worktree）每支測試改用自己的暫存資料庫路徑，不會在 `private/data/` 建出空的 market.db。
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
PRIVATE = HERE.parent / "private"

# 必跑的離線測試（順序即執行順序；第一支是四層不變量稽核閘門）
OFFLINE_TESTS: tuple[str, ...] = (
    "test_system_invariants.py",
    "test_remote_guard.py",
    "test_request_throttle.py",
    "test_public_data.py",
    "test_public_client.py",
    "test_crash.py",
    "test_holdings.py",
    "test_daily_update_resilience.py",
    "test_regime_4_0.py",
    "test_fundamentals_stage1.py",
    "test_fundamentals_cache.py",
    "test_perf_gate.py",
    "test_stage2_peers_valuation.py",
    "test_stage3_research_workbench.py",
    "test_judgement.py",
    "test_recheck_ui.py",
    "test_stage4_factor_lab.py",
    "test_ops_5_0.py",
    "test_stage5_5_b1_b2_c.py",
    "test_stage5_6_redteam_guards.py",
    "test_phase0_fixes.py",
    "test_phase1a_ua_tables.py",
    "test_phase_b_passive_ingest.py",
    "test_phase_a_charts.py",
    "test_phase2_debate_ledger.py",
    "test_phase3_notify_mcp.py",
    "test_ops_visibility.py",
    "test_ops_status_alert.py",
    "test_store_wal_lock.py",
    "test_review_fixes_1127.py",
    "test_doc_commands.py",
    "test_workbench_focus.py",
    "test_option_c_guards.py",
    "test_us_hrp_evidence_health.py",
    "test_u6_sim_review_server.py",
    "test_phase2_wfe_report_card.py",
    "test_strategy_lab.py",
    "test_stat_guard_multitest.py",
    "test_strategy_lab2.py",
    "test_strategy_lab21.py",
    "test_strategy_lab3.py",
    "test_us_universe.py",
    "test_os_ui_phase1.py",
    "test_phase2_views.py",
    "test_dossier_and_quality_gate.py",
    "test_maint_canary_verdict.py",
    "test_phase1_custom_backtest_pdf.py",
    "test_architecture_boundaries.py",
    "test_phase2_microstructure.py",
    "test_phase3_living_knowledge.py",
    "test_felix_p0_fixes.py",
    "test_r4_chip_backfill.py",
    "test_us_strategies.py",
    "test_strategy_lab4.py",
    "test_qc_algorithms.py",
    "test_route_c_v2.py",
    "test_us_paper_runner.py",
    "test_us_paper_data_gate.py",
    "test_run_tests_fast.py",
    "test_ua_relogin_auto.py",
    "test_catalyst_and_memo.py",
    "test_v15_monetary_microstructure.py",
    "test_executive_brief.py",
    "test_batch2_engine_fixes.py",
    "test_research_evidence.py",
    "test_statements.py",
)

# 不在必跑清單的 test_*.py，以及原因（會連外或是早期手動腳本）。新增檔案必須登記在上面或這裡。
EXCLUDED: dict[str, str] = {
    "test_live_api_deep_audit.py": "會連外（直接打優分析主機），遠端存取預設關閉，不得列入離線測試",
    "test_null_penetration.py": "早期手動檢查腳本，依賴遠端客戶端",
    "test_realtime_sentinel.py": "即時報價，會連外",
    "test_realtime_verification_engine.py": "即時報價驗證，會連外",
    "test_run.py": "早期手動冒煙腳本",
    "test_transcript_analyzer.py": "早期逐字稿分析手動腳本",
}

# 快層（--fast）會跳過的慢項：測試檔 → {類別或「類別.方法」: 跳過原因}。完整版（不加 --fast）照跑。
# 測試檔裡用 `@run_tests.slow_case` 標記；標了沒登記，匯入測試檔就報錯；登記了沒標，test_run_tests_fast.py 會紅。
FAST_ENV = "UANALYZE_TEST_FAST"
SLOW_CASES: dict[str, dict[str, str]] = {
    "test_system_invariants.py": {
        "TestLayer1CrossModuleContracts.test_local_real_db_contracts_if_present": "讀正式資料庫的涵蓋檔數契約",
        "TestLayer4GoldenQueriesAndRepoGovernance.test_gq20_legacy_bridge_routes_to_5_0_engine":
            "黃金題 GQ20：另開 bridge.py 行程讀正式資料庫做全市場同業比較",
    },
    "test_ops_status_alert.py": {
        "TestScheduleScriptsWriteOpsStatus": "用 pwsh 實跑六支排程腳本副本的情境",
    },
}


def slow_case(obj):
    """把測試類別或方法標成慢項：完整版照跑，快層（環境變數 UANALYZE_TEST_FAST=1）跳過。"""
    fname = Path(sys.modules[obj.__module__].__file__).name
    reason = SLOW_CASES.get(fname, {}).get(obj.__qualname__)
    if reason is None:
        raise LookupError(f"{fname} 的 {obj.__qualname__} 標了 slow_case，卻沒登記在 run_tests.SLOW_CASES")
    return unittest.skipIf(os.environ.get(FAST_ENV) == "1", f"快層跳過：{reason}")(obj)


def _private_snapshot() -> dict[str, tuple[int, int]]:
    """private/ 底下（深度 3 以內）每個檔案的大小與修改時間；用來抓離線測試寫到正式資料。"""
    snap: dict[str, tuple[int, int]] = {}
    if not PRIVATE.exists():
        return snap
    base_depth = len(PRIVATE.parts)
    for root, dirs, files in os.walk(PRIVATE):
        depth = len(Path(root).parts) - base_depth
        if depth >= 3:
            dirs[:] = []
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git", "node_modules")]
        for f in files:
            p = Path(root) / f
            try:
                st = p.stat()
            except OSError:
                continue
            snap[str(p.relative_to(PRIVATE))] = (st.st_size, st.st_mtime_ns)
    return snap


def _private_changes(before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> list[str]:
    """兩份快照之間「算數的」變動。SQLite WAL 模式的附屬檔另外處理，避免「只是開來讀」被當成寫入：

    - `-shm`（共享記憶體索引）：任何連線開檔都會動到它，不含資料，一律不看。
    - `-wal`（預寫日誌）：只讀不會改它的內容。前後都是「沒有或空的（0 位元組）」才不算；
      其餘一律算：變大或被改寫是寫入；原本有內容卻被刪掉或清空，是還沒併回主檔的正式資料不見了。
    - 主檔與其他所有檔案：大小或修改時間不同就算。測試行程已設 UANALYZE_SQLITE_NO_CKPT_ON_CLOSE=1，
      關閉連線時不會把既有的 -wal 併回主檔，所以主檔在只讀時不會變。
    """
    changed: list[str] = []
    for k in sorted(set(before) | set(after)):
        if before.get(k) == after.get(k) or k.endswith("-shm"):
            continue
        if k.endswith("-wal") and before.get(k, (0, 0))[0] == 0 and after.get(k, (0, 0))[0] == 0:
            continue
        changed.append(k)
    return changed


_REAL_HERE = HERE


def has_populated_db(db_path: Path, *, required_code: str | None = None) -> bool:
    """確認路徑上是否真的有完整結構與資料的 5.0 資料庫（排除不存在、0-byte、缺表／缺欄／缺索引或無資料的殘缺庫，避免 Store() 開庫建表改寫原檔）。"""
    try:
        if not db_path.is_file() or db_path.stat().st_size <= 0:
            return False
        if str(_REAL_HERE) not in sys.path:
            sys.path.insert(0, str(_REAL_HERE))
        from holdings.store import SCHEMA

        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            for tbl, ddl in SCHEMA.items():
                expected_cols = {c.strip().split()[0] for c in ddl.split(",") if c.strip()}
                actual_cols = {r[1] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                if not expected_cols.issubset(actual_cols):
                    return False
            has_idx = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_market_quotes_date' LIMIT 1"
            ).fetchone() is not None
            if not has_idx:
                return False
            if required_code is None:
                checks = (
                    ("SELECT 1 FROM names LIMIT 1", ()),
                    ("SELECT 1 FROM market_quotes WHERE close > 0 LIMIT 1", ()),
                    ("SELECT 1 FROM revenue LIMIT 1", ()),
                    ("SELECT 1 FROM fin_market LIMIT 1", ()),
                )
            else:
                checks = (
                    ("SELECT 1 FROM names WHERE code = ? LIMIT 1", (required_code,)),
                    ("SELECT 1 FROM market_quotes WHERE code = ? AND close > 0 LIMIT 1", (required_code,)),
                    ("SELECT 1 FROM revenue WHERE code = ? LIMIT 1", (required_code,)),
                    ("SELECT 1 FROM fin_market WHERE code = ? LIMIT 1", (required_code,)),
                )
            return all(conn.execute(sql, params).fetchone() is not None for sql, params in checks)
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return False


def _needs_db_isolation(env: dict[str, str]) -> bool:
    """沒指定 UANALYZE_DB_PATH、checkout 裡也沒有實質正式資料庫（含不存在、0-byte 或空表空殼）時要隔離：
    否則測試經由 `Store()` 預設路徑會在 private/data/ 建出空的 market.db，下一輪還會被當成正式資料庫。"""
    return not env.get("UANALYZE_DB_PATH") and not has_populated_db(PRIVATE / "data" / "market.db")


def _run_one(name: str, env: dict[str, str], isolate_db: bool) -> tuple[subprocess.CompletedProcess, float]:
    t0 = time.time()
    with tempfile.TemporaryDirectory(prefix="uanalyze-testdb-", ignore_cleanup_errors=True) as td:
        child_env = dict(env)
        if isolate_db:  # 每支測試各用一個還不存在的暫存路徑：和新開的 worktree 一樣乾淨，彼此也不互相影響
            child_env["UANALYZE_DB_PATH"] = str(Path(td) / "market.db")
        r = subprocess.run(
            [sys.executable, "-X", "utf8", name], cwd=HERE, env=child_env,
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
    return r, time.time() - t0


def _skipped_slow_cases(targets) -> list[str]:
    return [f"{f}  {case}：{why}" for f, cases in SLOW_CASES.items() if f in targets for case, why in cases.items()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="OpenCIO 單一離線測試入口")
    ap.add_argument("tests", nargs="*", help="只跑指定的測試檔（預設全部）")
    ap.add_argument("--list", action="store_true", help="只列出必跑清單（加 --fast 另列快層會跳過的慢項）")
    ap.add_argument("--fast", action="store_true", help="快層：跳過 SLOW_CASES 的慢項、多支同時跑；合併前仍要跑完整版")
    ap.add_argument("--jobs", type=int, default=None, help="同時跑幾支（預設：完整版 1、快層 8）")
    ap.add_argument("--no-private-check", action="store_true", help="不比對 private/ 是否被測試改動")
    a = ap.parse_args(argv)

    if a.list:
        print("\n".join(OFFLINE_TESTS))
        if a.fast:
            print("\n快層（--fast）會跳過的慢項（完整版照跑）：")
            print("\n".join(f"  {x}" for x in _skipped_slow_cases(OFFLINE_TESTS)))
        return 0
    targets = tuple(a.tests) or OFFLINE_TESTS
    unknown = [t for t in targets if t not in OFFLINE_TESTS]
    if unknown:
        print(f"不在必跑清單：{', '.join(unknown)}", file=sys.stderr)
        return 2

    env = dict(os.environ)
    for key in ("DB_PATH", "US_DB_PATH", "TAIFEX_DB_PATH", "TRIAL_LEDGER", "SEC_CONTACT", "PUBLIC_MIN_INTERVAL"):
        env.pop("OPENCIO_" + key, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    # P1-6 測試隔離加固：避免先 import holdings 再 import unittest 的測試讀入本機真實 .env 或 Windows 憑證庫
    env["UANALYZE_DOTENV"] = "0"
    env["UANALYZE_WINCRED"] = "0"
    # P2-1 測試隔離：離線測試禁止寫入 private/data/.panel_cache
    env["UANALYZE_DISABLE_DISK_CACHE"] = "1"
    # 測試開正式資料庫來讀時，關閉連線不把 WAL 併回主檔（見 holdings/store.py 的 NO_CKPT_ON_CLOSE_ENV）
    env["UANALYZE_SQLITE_NO_CKPT_ON_CLOSE"] = "1"
    # 完整版一律清掉快層旗標：外層殘留的環境變數不能讓完整版默默跳過慢項
    env.pop(FAST_ENV, None)
    if a.fast:
        env[FAST_ENV] = "1"
    isolate_db = _needs_db_isolation(env)
    if isolate_db:
        print("這個 checkout 沒有正式資料庫：每支測試改用自己的暫存資料庫路徑（不在 private/data/ 建空的 market.db）")
    jobs = max(1, a.jobs or (min(8, os.cpu_count() or 1) if a.fast else 1))
    before = {} if a.no_private_check else _private_snapshot()
    failed: list[str] = []
    t_all = time.time()
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [(name, pool.submit(_run_one, name, env, isolate_db)) for name in targets]
        for name, fut in futures:  # 依清單順序回報（保留重複指定）；同時跑時，先跑完的等前面的回報完才印
            r, secs = fut.result()
            ok = r.returncode == 0
            print(f"{'PASS' if ok else 'FAIL'}  {name}  ({secs:.1f}s, exit {r.returncode})", flush=True)
            if not ok:
                failed.append(name)
                tail = (r.stdout + "\n" + r.stderr).strip().splitlines()[-25:]
                print("    " + "\n    ".join(tail))

    changed: list[str] = []
    if not a.no_private_check:
        after = _private_snapshot()
        changed = _private_changes(before, after)
        if changed:
            print(f"FAIL  離線測試改動了 private/ 底下 {len(changed)} 個檔案（測試不得寫正式資料）：")
            for k in changed[:20]:
                print(f"    {k}")

    print(f"\n{len(targets) - len(failed)}/{len(targets)} 支通過"
          + (f"；失敗：{', '.join(failed)}" if failed else "")
          + ("" if a.no_private_check else f"；private/ 變動 {len(changed)} 個檔")
          + f"；耗時 {time.time() - t_all:.1f}s")
    if a.fast:
        skipped = _skipped_slow_cases(targets)
        print(f"\n快層模式：已跳過 {len(skipped)} 項慢項（完整版照跑）：")
        print("\n".join(f"  {x}" for x in skipped) or "  （這次指定的測試檔沒有慢項）")
        print("快層通過不代表完整版會過；合併前必須跑完整版：python -X utf8 uanalyze-mcp/run_tests.py")
    return 1 if (failed or changed) else 0


if __name__ == "__main__":
    sys.exit(main())
