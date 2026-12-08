"""排程失敗告警（方案 1）離線回歸測試（2026-12-09；100% 離線，資料一律寫在暫存目錄）。

涵蓋：
1. 六支排程腳本：用假的 python 實跑腳本副本，結束碼不變，`ops_status.json` 記下開始、結束與結束碼；
   上一輪沒跑完會被標成中斷；狀態檔壞掉或共用函式不見都不影響結束碼；儀表板旁路檔 `ops_status.js` 同步寫出。
2. 判斷規則：失敗、中斷、跑太久沒結束、太久沒跑；Python 與儀表板 JS 對同一份資料給出相同文字。
3. 推播補報：之前失敗或中斷、還沒成功推過的排程補報一次；送失敗不記已報；不重複；全綠不多話。
4. 防外流：對外分享頁不含排程狀態資料與 `ops_status.js` 引用；本機頁才有。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import build as build_mod
from holdings import notify, ops_status, share
from holdings.store import Store

HOLD = HERE / "holdings"

# 假 python：把參數記下來，回傳 FAKE_EXIT（預設 0）。
FAKE_PYTHON_CMD = '@echo off\r\necho %* >> "%FAKE_CALLS%"\r\nexit /b %FAKE_EXIT%\r\n'

SCRIPTS = {
    # 腳本檔: (排程名, log 檔, 結束碼非 0 時腳本自己的結束碼)
    "run_daily.ps1": ("run_daily", "daily.log", 10),
    "run_history_backfill.ps1": ("run_history_backfill", "history_backfill.log", 2),
    "run_paper_daily.ps1": ("run_paper_daily", "paper_track.log", 1),
    "run_tdcc_weekly.ps1": ("run_tdcc_weekly", "tdcc_weekly.log", 1),
    "run_ua_sync.ps1": ("run_ua_sync", "ua_sync.log", 1),
    "run_us_paper_daily.ps1": ("run_us_paper_daily", "us_paper_track.log", 1),
}


def _status(td: Path) -> dict:
    return json.loads((td / "private" / "data" / "ops_status.json").read_text(encoding="utf-8-sig"))


@unittest.skipUnless(os.name == "nt" and shutil.which("pwsh"), "需要 Windows 與 pwsh")
class TestScheduleScriptsWriteOpsStatus(unittest.TestCase):
    """把腳本複製到暫存目錄，用假的 python 實跑：不連網、不碰正式的 private/。"""

    def _tree(self, td: Path, *, with_helper: bool = True, with_dashboard: bool = True) -> Path:
        hold = td / "uanalyze-mcp" / "holdings"
        hold.mkdir(parents=True)
        for name in SCRIPTS:
            shutil.copy2(HOLD / name, hold / name)
        if with_helper:
            shutil.copy2(HOLD / "ops_status.ps1", hold / "ops_status.ps1")
        (td / "private" / "data").mkdir(parents=True)
        if with_dashboard:
            (td / "private" / "dashboard").mkdir()
        (td / "bin").mkdir()
        (td / "bin" / "python.cmd").write_text(FAKE_PYTHON_CMD, encoding="ascii", newline="")
        return hold

    def _run(self, td: Path, script: str, fake_exit: int = 0) -> tuple[int, str]:
        env = dict(os.environ)
        env["PATH"] = str(td / "bin") + os.pathsep + env.get("PATH", "")
        env["FAKE_CALLS"] = str(td / "calls.txt")
        env["FAKE_EXIT"] = str(fake_exit)
        r = subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(td / "uanalyze-mcp" / "holdings" / script)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=120, check=False,
        )
        return r.returncode, r.stdout + r.stderr

    def test_all_six_scripts_record_success_and_failure_without_changing_exit_code(self):
        with tempfile.TemporaryDirectory() as tds:
            td = Path(tds)
            self._tree(td)
            for script, (job, log, fail_code) in SCRIPTS.items():
                rc, out = self._run(td, script, 0)
                self.assertEqual(rc, 0, f"{script}：{out}")
                j = _status(td)["jobs"][job]
                self.assertIsNone(j["running"], f"{script} 結束後不該還掛著執行中")
                self.assertEqual(j["last"]["exit"], 0)
                self.assertFalse(j["last"]["aborted"])
                self.assertTrue(j["last"]["started_at"] and j["last"]["finished_at"])
                self.assertEqual(j["log"], log)
                self.assertTrue(j["label"] and j["max_minutes"] > 0 and j["expect_hours"] > 0)
                self.assertEqual(j.get("last_ok_at"), j["last"]["finished_at"])

                rc, out = self._run(td, script, 1)
                self.assertEqual(rc, fail_code, f"{script} 的結束碼被狀態紀錄改掉了：{out}")
                j = _status(td)["jobs"][job]
                self.assertEqual(j["last"]["exit"], fail_code)
                self.assertTrue(j["last"]["detail"], f"{script} 失敗時要留下是哪一步失敗")
                self.assertEqual([h["exit"] for h in j["history"]], [0, fail_code])
                self.assertNotEqual(j.get("last_ok_at"), j["last"]["finished_at"], "失敗不能更新上次成功時間")
            self.assertEqual(set(_status(td)["jobs"]), {v[0] for v in SCRIPTS.values()})
            self.assertEqual(ops_status.problems(_status(td)).__len__(), 6, "六支都失敗時六支都要被列出")

    def test_dashboard_bypass_js_is_written_and_safe_to_inline(self):
        with tempfile.TemporaryDirectory() as tds:
            td = Path(tds)
            self._tree(td)
            self.assertEqual(self._run(td, "run_paper_daily.ps1", 1)[0], 1)
            js = (td / "private" / "dashboard" / "ops_status.js").read_text(encoding="utf-8")
            self.assertTrue(js.startswith("window.__OPS_STATUS__ = {"), js[:80])
            self.assertNotIn("<", js, "旁路檔不得出現 <（防 </script> 截斷）")
            payload = json.loads(js[len("window.__OPS_STATUS__ = "):].rstrip().rstrip(";"))
            self.assertEqual(payload["jobs"]["run_paper_daily"]["last"]["exit"], 1)

    def test_no_dashboard_dir_means_no_bypass_file(self):
        with tempfile.TemporaryDirectory() as tds:
            td = Path(tds)
            self._tree(td, with_dashboard=False)
            self.assertEqual(self._run(td, "run_tdcc_weekly.ps1", 0)[0], 0)
            self.assertFalse((td / "private" / "dashboard").exists(), "免持股模式不該被硬建出儀表板資料夾")
            self.assertEqual(_status(td)["jobs"]["run_tdcc_weekly"]["last"]["exit"], 0)

    def test_previous_run_without_tail_is_marked_aborted(self):
        """12-02、12-03 那種只有開頭、沒有結尾的執行：下一輪開跑時要留下「中斷」紀錄。"""
        with tempfile.TemporaryDirectory() as tds:
            td = Path(tds)
            self._tree(td)
            seed = {"schema": 1, "jobs": {"run_daily": {"label": "每日盤後更新", "running": {"started_at": "2026-12-02T18:30:02"},
                                                       "history": [], "last": None}}}
            (td / "private" / "data" / "ops_status.json").write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")
            (td / "private" / "share_config.json").write_text("{}", encoding="utf-8")
            self.assertEqual(self._run(td, "run_daily.ps1", 0)[0], 0)
            j = _status(td)["jobs"]["run_daily"]
            first = j["history"][0]
            self.assertEqual((first["started_at"], first["aborted"], first["exit"]), ("2026-12-02T18:30:02", True, None))
            self.assertEqual(j["history"][-1]["exit"], 0)
            self.assertEqual(len(j["history"]), 2)
            late = ops_status.unreported(_status(td), {}, now=dt.datetime(2026, 12, 3, 18, 40))
            self.assertEqual([x["sig"] for x in late], ["run_daily@2026-12-02T18:30:02"], "中斷的那一輪要進補報清單")

    def test_corrupt_status_file_or_missing_helper_never_changes_exit_code(self):
        with tempfile.TemporaryDirectory() as tds:
            td = Path(tds)
            self._tree(td)
            (td / "private" / "data" / "ops_status.json").write_text("{這不是 JSON", encoding="utf-8")
            self.assertEqual(self._run(td, "run_us_paper_daily.ps1", 1)[0], 1)
            self.assertEqual(_status(td)["jobs"]["run_us_paper_daily"]["last"]["exit"], 1, "壞掉的狀態檔要重建，不能卡住")
        with tempfile.TemporaryDirectory() as tds:
            td = Path(tds)
            self._tree(td, with_helper=False)
            for script, (_job, _log, fail_code) in SCRIPTS.items():
                self.assertEqual(self._run(td, script, 0)[0], 0, f"{script}：共用函式不見時仍要照常結束")
                self.assertEqual(self._run(td, script, 1)[0], fail_code, script)
            self.assertFalse((td / "private" / "data" / "ops_status.json").exists())

    def test_run_daily_passes_catchup_flags_and_failure_detail(self):
        with tempfile.TemporaryDirectory() as tds:
            td = Path(tds)
            self._tree(td)
            self.assertEqual(self._run(td, "run_daily.ps1", 1)[0], 10)
            calls = (td / "calls.txt").read_text(encoding="utf-8", errors="replace")
            self.assertIn("holdings.notify --ops-catchup --ops-self run_daily", calls)
            detail = _status(td)["jobs"]["run_daily"]["last"]["detail"]
            self.assertIn("build exit 1", detail)
            self.assertIn("invariants exit 1", detail)

    def test_history_keeps_only_last_ten_runs(self):
        with tempfile.TemporaryDirectory() as tds:
            td = Path(tds)
            self._tree(td)
            for i in range(12):
                self.assertEqual(self._run(td, "run_paper_daily.ps1", 1 if i == 11 else 0)[0], 1 if i == 11 else 0)
            hist = _status(td)["jobs"]["run_paper_daily"]["history"]
            self.assertEqual(len(hist), 10)
            self.assertEqual(hist[-1]["exit"], 1)


def _fixture() -> dict:
    """六種狀況各一支排程；now 固定 2026-12-09 12:00。"""
    return {"schema": 1, "updated_at": "2026-12-09T06:31:00", "jobs": {
        "run_daily": {"label": "每日盤後更新", "log": "daily.log", "max_minutes": 120, "expect_hours": 100, "running": None,
                      "last": {"started_at": "2026-12-08T18:30:02", "finished_at": "2026-12-08T18:46:36", "exit": 10,
                               "aborted": False, "detail": "build exit 1；新鮮度沒通過（freshness exit 2）"},
                      "history": [
                          {"started_at": "2026-12-07T18:30:01", "finished_at": "2026-12-07T18:44:00", "exit": 10, "aborted": False, "detail": "build exit 1"},
                          {"started_at": "2026-12-08T18:30:02", "finished_at": "2026-12-08T18:46:36", "exit": 10, "aborted": False,
                           "detail": "build exit 1；新鮮度沒通過（freshness exit 2）"}]},
        "run_paper_daily": {"label": "紙上模擬追蹤", "log": "paper_track.log", "max_minutes": 60, "expect_hours": 100, "running": None,
                            "last": {"started_at": "2026-12-08T19:00:01", "finished_at": None, "exit": None, "aborted": True, "detail": "沒有結束紀錄（中途中斷）"},
                            "history": [{"started_at": "2026-12-08T19:00:01", "finished_at": None, "exit": None, "aborted": True, "detail": "沒有結束紀錄（中途中斷）"}]},
        "run_history_backfill": {"label": "全歷史回補", "log": "history_backfill.log", "max_minutes": 200, "expect_hours": 36,
                                 "running": {"started_at": "2026-12-08T22:30:02"},
                                 "last": {"started_at": "2026-12-07T22:30:02", "finished_at": "2026-12-07T23:50:00", "exit": 0, "aborted": False, "detail": ""},
                                 "history": [{"started_at": "2026-12-07T22:30:02", "finished_at": "2026-12-07T23:50:00", "exit": 0, "aborted": False, "detail": ""}]},
        "run_tdcc_weekly": {"label": "TDCC 每週歸檔", "log": "tdcc_weekly.log", "max_minutes": 60, "expect_hours": 200, "running": None,
                            "last": {"started_at": "2026-11-28T10:00:01", "finished_at": "2026-11-28T10:00:40", "exit": 0, "aborted": False, "detail": ""},
                            "history": [{"started_at": "2026-11-28T10:00:01", "finished_at": "2026-11-28T10:00:40", "exit": 0, "aborted": False, "detail": ""}]},
        "run_us_paper_daily": {"label": "美股紙上模擬追蹤", "log": "us_paper_track.log", "max_minutes": 60, "expect_hours": 100, "running": None,
                               "last": {"started_at": "2026-12-09T06:30:01", "finished_at": "2026-12-09T06:31:00", "exit": 0, "aborted": False, "detail": ""},
                               "history": [{"started_at": "2026-12-09T06:30:01", "finished_at": "2026-12-09T06:31:00", "exit": 0, "aborted": False, "detail": ""}]},
        "run_ua_sync": {"label": "優分析低頻同步", "log": "ua_sync.log", "max_minutes": 90, "expect_hours": 100,
                        "running": {"started_at": "2026-12-09T11:50:00"},
                        "last": {"started_at": "2026-12-08T02:30:01", "finished_at": "2026-12-08T02:59:00", "exit": 0, "aborted": False, "detail": ""},
                        "history": []},
    }}


NOW = dt.datetime(2026, 12, 9, 12, 0, 0)


def _dashboard_js_functions() -> str:
    """從 dashboard.html 取出排程健康狀態那幾個純函式（不需要 DOM）。"""
    html = (HOLD / "dashboard.html").read_text(encoding="utf-8")
    start = html.index("function opsWhen(ts)")
    end = html.index("function renderNotice()")
    return html[start:end]


class TestOpsStatusRules(unittest.TestCase):
    def test_python_rules_cover_failed_aborted_stuck_stale_and_skip_healthy(self):
        got = {p["job"]: p for p in ops_status.problems(_fixture(), NOW)}
        self.assertEqual({k: v["kind"] for k, v in got.items()}, {
            "run_daily": "failed", "run_paper_daily": "aborted",
            "run_history_backfill": "stuck", "run_tdcc_weekly": "stale",
        }, "正常結束的美股紙上、還在合理時間內執行中的優分析同步都不該被列出")
        self.assertIn("結束碼 10", got["run_daily"]["text"])
        self.assertIn("build exit 1", got["run_daily"]["text"])
        self.assertIn("沒有跑完", got["run_paper_daily"]["text"])
        self.assertIn("一直沒有結束紀錄", got["run_history_backfill"]["text"])
        self.assertIn("已經 11 天沒有跑", got["run_tdcc_weekly"]["text"])

    def test_all_green_or_missing_status_reports_nothing(self):
        self.assertEqual(ops_status.problems(None, NOW), [])
        self.assertEqual(ops_status.problems({"jobs": {}}, NOW), [])
        green = _fixture()
        green["jobs"] = {"run_us_paper_daily": green["jobs"]["run_us_paper_daily"]}
        self.assertEqual(ops_status.problems(green, NOW), [])
        self.assertEqual(ops_status.unreported(green, {}, NOW), [])

    def test_load_tolerates_missing_and_corrupt_file(self):
        with tempfile.TemporaryDirectory() as tds:
            p = Path(tds) / "ops_status.json"
            self.assertIsNone(ops_status.load(p))
            p.write_text("{壞掉", encoding="utf-8")
            self.assertIsNone(ops_status.load(p))
            p.write_text('["不是物件"]', encoding="utf-8")
            self.assertIsNone(ops_status.load(p))
            p.write_text("﻿" + json.dumps(_fixture(), ensure_ascii=False), encoding="utf-8")
            self.assertEqual(len(ops_status.load(p)["jobs"]), 6, "PowerShell 5.1 寫出的 BOM 要讀得進來")

    def test_dashboard_js_gives_the_same_text_as_python(self):
        """同一份狀態、同一個時間點，儀表板與 Python 對每支排程的判斷與文字必須一致（兩邊各寫一份規則，靠這題鎖住）。"""
        node = shutil.which("node")
        if node is None:
            self.fail("找不到 node：儀表板的排程狀態規則無法驗證（不允許靜默跳過）")
        script = (
            _dashboard_js_functions()
            + "\nconst st = JSON.parse(process.argv[2]);\nconst now = Number(process.argv[3]);\n"
            + "const DATA = {ua_notice: null, shared: false, ops_status: st, generated_at: '2026-12-04T19:11:00'};\n"
            + "const shared = (() => { DATA.shared = true; const x = noticeLines(now); DATA.shared = false; return x; })();\n"
            + "console.log(JSON.stringify({problems: opsProblems(st, now), lines: noticeLines(now), shared}));\n"
        )
        with tempfile.TemporaryDirectory() as tds:
            js_p = Path(tds) / "ops_rules.js"
            js_p.write_text(script, encoding="utf-8")
            # JS 的 Date.parse 與 Python 的 naive datetime 都用本機時區解讀沒有時區的字串
            now_ms = int(NOW.timestamp() * 1000)
            r = subprocess.run([node, str(js_p), json.dumps(_fixture(), ensure_ascii=False), str(now_ms)],
                               capture_output=True, text=True, encoding="utf-8", check=False, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout)
        py = ops_status.problems(_fixture(), NOW)
        self.assertEqual([(p["job"], p["kind"], p["text"]) for p in got["problems"]],
                         [(p["job"], p["kind"], p["text"]) for p in py])
        self.assertEqual(got["shared"], [], "對外分享頁不顯示本機排程狀態")
        self.assertIn("排程異常 4 項", got["lines"][0])
        self.assertTrue(any("private/data/daily.log" in x for x in got["lines"]))
        self.assertIn("數字可能是舊的", got["lines"][-1], "總表比失敗的那一輪還舊時要明講這一頁是舊資料")


def _notify_args(tmp: Path, *extra: str) -> list[str]:
    return ["--data", str(tmp / "none.json"), "--research", str(tmp / "none2.json"),
            "--sync-state", str(tmp / "none3.json"), "--freshness-state", str(tmp / "none4.json"),
            "--state", str(tmp / "state.json"), "--ops-status", str(tmp / "ops_status.json"), *extra]


FAKE_CHANNEL = {"TELEGRAM_BOT_TOKEN": "fake-token", "TELEGRAM_CHAT_ID": "fake-chat"}


class TestNotifyCatchup(unittest.TestCase):

    def _seed(self, tmp: Path, doc: dict | None = None) -> None:
        (tmp / "ops_status.json").write_text(json.dumps(doc or _fixture(), ensure_ascii=False), encoding="utf-8")

    def _fresh(self) -> dict:
        """把固定資料的日期平移到今天附近，避免超過補報的 14 天視窗。"""
        doc = _fixture()
        shift = dt.datetime.now().replace(microsecond=0) - NOW

        def mv(ts):
            return (dt.datetime.fromisoformat(ts) + shift).isoformat(timespec="seconds") if ts else ts

        for j in doc["jobs"].values():
            for rec in [j.get("last"), j.get("running"), *(j.get("history") or [])]:
                if isinstance(rec, dict):
                    for k in ("started_at", "finished_at"):
                        if k in rec:
                            rec[k] = mv(rec[k])
        return doc

    def test_catchup_reports_once_then_stays_quiet(self):
        with tempfile.TemporaryDirectory() as tds:
            tmp = Path(tds)
            self._seed(tmp, self._fresh())
            sent: list[str] = []
            with mock.patch.dict(os.environ, FAKE_CHANNEL, clear=False), \
                    mock.patch.object(notify, "send_telegram", side_effect=lambda t, *_a, **_k: sent.append(t) or {"ok": True}):
                self.assertEqual(notify.main(_notify_args(tmp, "--ops-catchup")), 0)
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0].count("補報｜"), 3, sent[0])  # 每日更新兩輪失敗＋紙上模擬一輪中斷
                self.assertIn("紙上模擬追蹤", sent[0])
                self.assertIn("結束碼 10", sent[0])
                reported = json.loads((tmp / "state.json").read_text(encoding="utf-8"))["ops_reported"]
                self.assertEqual(len(reported), 3)
                self.assertEqual(notify.main(_notify_args(tmp, "--ops-catchup")), 0)
                self.assertEqual(len(sent), 1, "已經補報過的不再重送")
                self.assertEqual(json.loads((tmp / "state.json").read_text(encoding="utf-8"))["ops_reported"], reported,
                                 "沒有新訊息的那條路徑不能把已報簽章洗掉")

    def test_send_failure_records_nothing_and_next_run_retries(self):
        """12-07 的情況：斷網時推播送不出去。不能記成已報，隔天連得上時要補報。"""
        with tempfile.TemporaryDirectory() as tds:
            tmp = Path(tds)
            self._seed(tmp, self._fresh())
            with mock.patch.dict(os.environ, FAKE_CHANNEL, clear=False), \
                    mock.patch.object(notify, "send_telegram", side_effect=urllib.error.URLError("getaddrinfo failed")):
                self.assertEqual(notify.main(_notify_args(tmp, "--ops-catchup")), 1, "送不出去要回非 0，且不能丟例外")
            self.assertFalse((tmp / "state.json").exists())
            sent: list[str] = []
            with mock.patch.dict(os.environ, FAKE_CHANNEL, clear=False), \
                    mock.patch.object(notify, "send_telegram", side_effect=lambda t, *_a, **_k: sent.append(t) or {"ok": True}):
                self.assertEqual(notify.main(_notify_args(tmp, "--ops-catchup", "--ops-only")), 0)
            self.assertEqual(sent[0].count("補報｜"), 3)
            self.assertEqual(len(json.loads((tmp / "state.json").read_text(encoding="utf-8"))["ops_reported"]), 3,
                             "--ops-only 也要記下已補報的簽章")

    def test_telegram_not_ok_records_nothing(self):
        with tempfile.TemporaryDirectory() as tds:
            tmp = Path(tds)
            self._seed(tmp, self._fresh())
            with mock.patch.dict(os.environ, FAKE_CHANNEL, clear=False), \
                    mock.patch.object(notify, "send_telegram", return_value={"ok": False}):
                self.assertEqual(notify.main(_notify_args(tmp, "--ops-catchup")), 1)
            self.assertFalse((tmp / "state.json").exists())

    def test_own_alerts_delivered_today_are_not_repeated_tomorrow(self):
        with tempfile.TemporaryDirectory() as tds:
            tmp = Path(tds)
            now = dt.datetime.now().replace(microsecond=0)
            started = (now - dt.timedelta(minutes=10)).isoformat(timespec="seconds")
            running = {"schema": 1, "jobs": {"run_daily": {"label": "每日盤後更新", "running": {"started_at": started}, "last": None, "history": []}}}
            self._seed(tmp, running)
            sent: list[str] = []
            with mock.patch.dict(os.environ, FAKE_CHANNEL, clear=False), \
                    mock.patch.object(notify, "send_telegram", side_effect=lambda t, *_a, **_k: sent.append(t) or {"ok": True}):
                rc = notify.main(_notify_args(tmp, "--ops-catchup", "--ops-self", "run_daily", "--ops-alert", "build exit 1", "--ops-only"))
                self.assertEqual(rc, 0)
                self.assertNotIn("補報｜", sent[0], "這一輪自己的異常不是補報")
                # 隔天：那一輪已經寫進紀錄（結束碼 10），但當天已送達，不該再補報
                rec = {"started_at": started, "finished_at": now.isoformat(timespec="seconds"), "exit": 10, "aborted": False, "detail": "build exit 1"}
                done = {"schema": 1, "jobs": {"run_daily": {"label": "每日盤後更新", "running": None, "last": rec, "history": [rec]}}}
                self._seed(tmp, done)
                self.assertEqual(notify.main(_notify_args(tmp, "--ops-catchup", "--ops-self", "run_daily")), 0)
            self.assertEqual(len(sent), 1)

    def test_without_flag_status_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as tds:
            tmp = Path(tds)
            self._seed(tmp, self._fresh())
            with mock.patch.dict(os.environ, FAKE_CHANNEL, clear=False), mock.patch.object(notify, "send_telegram") as send:
                self.assertEqual(notify.main(_notify_args(tmp)), 0)
            send.assert_not_called()

    def test_old_failures_outside_window_are_dropped(self):
        old = ops_status.unreported(_fixture(), {}, now=NOW + dt.timedelta(days=30))
        self.assertEqual(old, [])


SHARE_DATA = {"title": "測試", "mode": "weights", "nav": [], "ua_notice": "x", "rows": [], "changes": [], "watch": [],
              "pending": [], "missing_codes": [], "ops_status": None}


class TestShareNeverLeaksOpsStatus(unittest.TestCase):
    def test_sanitize_and_render_strip_everything(self):
        d = dict(SHARE_DATA, ops_status=_fixture())
        for public_only in (False, True):
            clean = share.sanitize_for_share(d, public_only=public_only)
            self.assertIsNone(clean["ops_status"])
            html = share.render_html(clean)
            for leak in ("ops_status.js", ops_status.SCRIPT_PLACEHOLDER, "daily.log", "history_backfill.log",
                         "build exit 1", "每日盤後更新"):
                self.assertFalse(leak in html, f"對外頁面不得出現 {leak}")
        self.assertEqual(d["ops_status"]["jobs"]["run_daily"]["last"]["exit"], 10, "消毒不得改到原始資料")

    def test_template_has_exactly_one_placeholder_before_the_data_script(self):
        tpl = (HOLD / "dashboard.html").read_text(encoding="utf-8")
        self.assertEqual(tpl.count(ops_status.SCRIPT_PLACEHOLDER), 1)
        self.assertLess(tpl.index(ops_status.SCRIPT_PLACEHOLDER), tpl.index("const DATA = /*__DATA__*/null;"))


class TestBuildLocalPage(unittest.TestCase):
    def _build(self, tmp: Path, out: Path):
        (tmp / "holdings-2026-12-08.csv").write_text(
            "帳戶,名稱,類別,市價,均價,股數,損益,報酬率%\nA,台積電,現股,2000,500,1000,1500000,300\n", encoding="utf-8")
        st = Store(":memory:")
        st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}])
        base = dt.date(2026, 1, 1)
        st.upsert("prices", [{"code": "2330", "date": (base + dt.timedelta(days=i)).isoformat(), "open": 100, "high": 101,
                              "low": 99, "close": 100.0, "src": "https://example.test/"} for i in range(260)])
        return build_mod.build(store=st, today=dt.date(2026, 12, 8), out=out, ua_dir=tmp / "ua",
                               holdings_csv=tmp / "holdings-2026-12-08.csv", with_cards=False)

    def test_local_pages_embed_status_and_reference_bypass_file(self):
        with tempfile.TemporaryDirectory() as tds:
            tmp = Path(tds)
            dash = tmp / "dashboard"
            status_p = tmp / "ops_status.json"
            status_p.write_text(json.dumps(_fixture(), ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(build_mod, "OUT", dash), mock.patch.object(ops_status, "STATUS_PATH", status_p):
                d = self._build(tmp, dash)
                self.assertEqual(d["ops_status"]["jobs"]["run_daily"]["last"]["exit"], 10)
                html = (dash / "index.html").read_text(encoding="utf-8")
                self.assertTrue('<script src="ops_status.js"></script>' in html, "主頁要引用同層的旁路檔")
                self.assertFalse(ops_status.SCRIPT_PLACEHOLDER in html)
                js = (dash / "ops_status.js").read_text(encoding="utf-8")
                self.assertTrue(js.startswith("window.__OPS_STATUS__ = {"))
                self.assertNotIn("<", js)
                self._build(tmp, dash / "子組合")
                sub = (dash / "子組合" / "index.html").read_text(encoding="utf-8")
                self.assertTrue('<script src="../ops_status.js"></script>' in sub, "子組合頁在下一層，要往上一層讀旁路檔")

    def test_missing_status_file_still_writes_a_loadable_bypass_file(self):
        """還沒有任何排程寫過狀態時，旁路檔也要存在（內容 null），頁面的 script 引用才不會變成載入錯誤。"""
        with tempfile.TemporaryDirectory() as tds:
            tmp = Path(tds)
            dash = tmp / "dashboard"
            with mock.patch.object(build_mod, "OUT", dash), mock.patch.object(ops_status, "STATUS_PATH", tmp / "沒有.json"):
                d = self._build(tmp, dash)
                self.assertIsNone(d["ops_status"])
                self.assertEqual((dash / "ops_status.js").read_text(encoding="utf-8").strip(), "window.__OPS_STATUS__ = null;")

    def test_non_local_output_has_no_status_and_no_script(self):
        with tempfile.TemporaryDirectory() as tds:
            tmp = Path(tds)
            status_p = tmp / "ops_status.json"
            status_p.write_text(json.dumps(_fixture(), ensure_ascii=False), encoding="utf-8")
            with mock.patch.object(build_mod, "OUT", tmp / "dashboard"), mock.patch.object(ops_status, "STATUS_PATH", status_p):
                d = self._build(tmp, tmp / "別處")
            self.assertIsNone(d["ops_status"])
            html = (tmp / "別處" / "index.html").read_text(encoding="utf-8")
            self.assertFalse("ops_status.js" in html, "不是本機儀表板的輸出不該引用旁路檔")
            self.assertFalse((tmp / "dashboard" / "ops_status.js").exists())
            self.assertIsNone(re.search(r"每日盤後更新|daily\.log", html))


if __name__ == "__main__":
    unittest.main(verbosity=2)
