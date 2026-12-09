"""單一測試入口：全專案離線測試清單只寫在這裡（A-19＋B-03）。

用法（在 repo 根目錄或 uanalyze-mcp/ 都可以）：
    python -X utf8 uanalyze-mcp/run_tests.py            # 跑全部，任一支失敗就回非 0
    python -X utf8 uanalyze-mcp/run_tests.py --list     # 只列出清單
    python -X utf8 uanalyze-mcp/run_tests.py test_ops_visibility.py   # 只跑指定的

AGENTS.md、CLAUDE.md、NOW.md、README 與 pyproject.toml 都指向這份清單；
`test_doc_commands.py` 會檢查「磁碟上的 test_*.py」都登記在這份清單或 EXCLUDED，新增測試檔忘了登記會直接紅。

另外在跑完後比對 `private/` 的檔案修改時間：離線測試不得改到正式資料（UA-X-01 的防呆）。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="UAnalyze 單一離線測試入口")
    ap.add_argument("tests", nargs="*", help="只跑指定的測試檔（預設全部）")
    ap.add_argument("--list", action="store_true", help="只列出必跑清單")
    ap.add_argument("--no-private-check", action="store_true", help="不比對 private/ 是否被測試改動")
    a = ap.parse_args(argv)

    if a.list:
        print("\n".join(OFFLINE_TESTS))
        return 0
    targets = tuple(a.tests) or OFFLINE_TESTS
    unknown = [t for t in targets if t not in OFFLINE_TESTS]
    if unknown:
        print(f"不在必跑清單：{', '.join(unknown)}", file=sys.stderr)
        return 2

    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    # P1-6 測試隔離加固：避免先 import holdings 再 import unittest 的測試讀入本機真實 .env 或 Windows 憑證庫
    env["UANALYZE_DOTENV"] = "0"
    env["UANALYZE_WINCRED"] = "0"
    # P2-1 測試隔離：離線測試禁止寫入 private/data/.panel_cache
    env["UANALYZE_DISABLE_DISK_CACHE"] = "1"
    # 測試開正式資料庫來讀時，關閉連線不把 WAL 併回主檔（見 holdings/store.py 的 NO_CKPT_ON_CLOSE_ENV）
    env["UANALYZE_SQLITE_NO_CKPT_ON_CLOSE"] = "1"
    before = {} if a.no_private_check else _private_snapshot()
    failed: list[str] = []
    for name in targets:
        t0 = time.time()
        r = subprocess.run(
            [sys.executable, "-X", "utf8", name], cwd=HERE, env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        ok = r.returncode == 0
        print(f"{'PASS' if ok else 'FAIL'}  {name}  ({time.time() - t0:.1f}s, exit {r.returncode})")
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
          + ("" if a.no_private_check else f"；private/ 變動 {len(changed)} 個檔"))
    return 1 if (failed or changed) else 0


if __name__ == "__main__":
    sys.exit(main())
