"""「讓失敗看得見」離線回歸測試（2026-11-27 套用優化檢視建議；100% 離線，資料一律寫在暫存目錄）。

涵蓋：
1. A-01：借券「stat 是 OK 但 0 列」、上櫃只有表頭的空表，當日不留快取；跨午夜抓到的空表隔天會重抓。
2. UA-X-02：單一設定載入點不覆寫既有環境變數、測試行程預設不讀 .env、只回報鍵名。
3. A-03：有訊息但沒設定推播管道時回非 0 且不更新基準狀態；排程異常（--ops-alert）一定組得出訊息。
4. A-04：同步子步驟自己接住的 errors 會往上彙總進 research_sync_state。
5. 新鮮度：四張關鍵表最新日期固定列出；自動發佈遇到 block 不發佈並回非 0。
6. run_daily.ps1：不變量或新鮮度沒過就不發佈、結束碼非 0（用假的 python 指令實跑腳本副本）。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import app_config
import frozen_snapshot
from holdings import data_integrity, notify, share, update
from holdings.sources import MarketSource
from holdings.store import Store
from public_data import PublicHttp


class _FakeResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _sbl_row(code: str) -> list[str]:
    return [code, "測試", "0", "0", "0", "0", "0", "0", "0", "5,000", "0", "0", "50,000", "0", ""]


SBL_OK_EMPTY = json.dumps({"stat": "OK", "date": "20261125", "fields": ["代號"], "data": []}).encode("utf-8")
SBL_OK_FULL = json.dumps({"stat": "OK", "date": "20261125", "fields": ["代號"], "data": [_sbl_row("2330")]}).encode("utf-8")
TPEX_HEADER_ONLY = json.dumps({"tables": [{"date": "115/11/25", "fields": ["代號"], "data": []}], "stat": "ok"}).encode("utf-8")


class TestEmptyCacheGuards(unittest.TestCase):
    def _http(self, td: str, mode: dict, payloads: dict, calls: list):
        def fake_open(req, context=None, timeout=30):
            calls.append(req.full_url)
            return _FakeResp(payloads[mode["cur"]])

        http = PublicHttp(cache_dir=Path(td), opener=fake_open)
        http.retry_delays = ()
        return http

    def test_sbl_stat_ok_but_zero_rows_is_not_cached_today(self):
        """審查者點名的那一類：借券回 stat=OK 但沒有資料列（2,543 bytes），只擋 stat 失敗會漏掉。"""
        with tempfile.TemporaryDirectory() as td:
            mode, calls = {"cur": "empty"}, []
            http = self._http(td, mode, {"empty": SBL_OK_EMPTY, "full": SBL_OK_FULL}, calls)
            d = dt.date(2026, 11, 25)
            src = MarketSource(http=http, today=d)
            self.assertEqual(src.day("sbl", "sii", d), [])
            self.assertEqual(list(Path(td).glob("*.bin")), [], "當日 0 列的回應不得留在快取")
            mode["cur"] = "full"
            rows = src.day("sbl", "sii", d)
            self.assertEqual([r["code"] for r in rows], ["2330"], "同一晚重跑要能抓到剛公布的資料")
            self.assertEqual(rows[0]["sbl_bal"], 50.0)

    def test_otc_header_only_table_is_not_cached_today(self):
        with tempfile.TemporaryDirectory() as td:
            mode, calls = {"cur": "empty"}, []
            http = self._http(td, mode, {"empty": TPEX_HEADER_ONLY}, calls)
            d = dt.date(2026, 11, 25)
            src = MarketSource(http=http, today=d)
            for kind in ("margin", "sbl"):
                self.assertEqual(src.day(kind, "otc", d), [])
            self.assertEqual(list(Path(td).glob("*.bin")), [], "上櫃只有表頭的空表不得留在快取")

    def test_empty_cache_written_after_midnight_is_refetched(self):
        """跨午夜手動重跑（例如 11-26 00:40 抓 11-25）抓到的空表，之後的執行必須重抓，不能當成永久快取。"""
        with tempfile.TemporaryDirectory() as td:
            mode, calls = {"cur": "full"}, []
            http = self._http(td, mode, {"empty": SBL_OK_EMPTY, "full": SBL_OK_FULL}, calls)
            target = dt.date(2026, 11, 25)
            url = "https://www.twse.com.tw/rwd/zh/marginTrading/TWT93U?date=20261125&response=json"
            cf = http._cache_file(url, None)
            cf.parent.mkdir(parents=True, exist_ok=True)
            cf.write_bytes(SBL_OK_EMPTY)
            cf.with_suffix(".json").write_text(
                json.dumps({"url": url, "post": None, "fetched_at": "2026-11-26T00:40:00"}), encoding="utf-8")
            src = MarketSource(http=http, today=dt.date(2026, 11, 26))
            rows = src.day("sbl", "sii", target)
            self.assertEqual([r["code"] for r in rows], ["2330"])
            self.assertEqual(len(calls), 1)

    def test_true_holiday_empty_is_refetched_once_only(self):
        """真的沒資料的日子：過了定案期（目標日後第 3 天 08:00）抓到的空表可信，不會每次執行都重打來源。

        2026-11-27 審查 F-05 之後界線從「隔天 08:00」延到第 3 天：隔天早上交易所延遲公布時，空表不能就此定案。
        """
        with tempfile.TemporaryDirectory() as td:
            mode, calls = {"cur": "empty"}, []
            http = self._http(td, mode, {"empty": SBL_OK_EMPTY}, calls)
            target = dt.date(2026, 11, 25)
            url = "https://www.twse.com.tw/rwd/zh/marginTrading/TWT93U?date=20261125&response=json"
            cf = http._cache_file(url, None)
            cf.parent.mkdir(parents=True, exist_ok=True)
            cf.write_bytes(SBL_OK_EMPTY)
            cf.with_suffix(".json").write_text(
                json.dumps({"url": url, "post": None, "fetched_at": "2026-11-28T18:31:00"}), encoding="utf-8")
            src = MarketSource(http=http, today=dt.date(2026, 11, 30))
            self.assertEqual(src.day("sbl", "sii", target), [])
            self.assertEqual(src.day("sbl", "sii", target), [])
            self.assertEqual(calls, [], "定案期之後抓到的空表視為可信，不應再重抓")


class TestSingleConfigLoader(unittest.TestCase):
    def test_legacy_config_and_database_are_read_without_migration(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "legacy.env"
            db = Path(td) / "legacy.db"
            cfg.write_text(f"UANALYZE_DB_PATH={db}\nUANALYZE_PUBLIC_MIN_INTERVAL=7\n",
                           encoding="utf-8")
            # Fresh interpreter so the module-level path is resolved after loading the fixture.
            script = """
import os, sqlite3, sys, unittest
from pathlib import Path
import app_config
app_config.load_env(Path(sys.argv[1]), force=True)
os.environ["UANALYZE_DOTENV"] = "0"
from holdings.store import DEFAULT_DB
assert DEFAULT_DB == Path(sys.argv[2])
with sqlite3.connect(DEFAULT_DB.as_uri() + "?mode=ro", uri=True) as conn:
    assert conn.execute("PRAGMA user_version").fetchone() == (37,)
assert app_config.public_setting("PUBLIC_MIN_INTERVAL") == "7"
os.environ["OPENCIO_PUBLIC_MIN_INTERVAL"] = "9"
assert app_config.public_setting("PUBLIC_MIN_INTERVAL") == "9"
"""
            import sqlite3
            conn = sqlite3.connect(db)
            conn.execute("PRAGMA user_version=37")
            conn.close()
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith(("OPENCIO_", "UANALYZE_"))}
            env.update(UANALYZE_DOTENV="1", UANALYZE_WINCRED="0")
            subprocess.run([sys.executable, "-X", "utf8", "-c", script, str(cfg), str(db)],
                           cwd=HERE, env=env, check=True)

    def test_parse_and_no_override_and_names_only(self):
        with tempfile.TemporaryDirectory() as td:
            env_p = Path(td) / "dotenv"
            env_p.write_text(
                "# 註解\nUA_TEST_NEW=from_file\nUA_TEST_EXISTING=from_file\nUA_TEST_QUOTED=\"q v\"\n壞行沒有等號\n",
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"UA_TEST_EXISTING": "from_process", "UANALYZE_DOTENV": "1"}, clear=False):
                os.environ.pop("UA_TEST_NEW", None)
                os.environ.pop("UA_TEST_QUOTED", None)
                applied = app_config.load_env(env_p, force=True)
                self.assertEqual(sorted(applied), ["UA_TEST_NEW", "UA_TEST_QUOTED"], "只回報鍵名，且不含既有的鍵")
                self.assertEqual(os.environ["UA_TEST_NEW"], "from_file")
                self.assertEqual(os.environ["UA_TEST_QUOTED"], "q v")
                self.assertEqual(os.environ["UA_TEST_EXISTING"], "from_process", "行程既有的環境變數不得被 .env 覆寫")
                st = app_config.status(["UA_TEST_NEW", "UA_TEST_MISSING"])
                self.assertEqual(st, {"UA_TEST_NEW": True, "UA_TEST_MISSING": False})
                for k in ("UA_TEST_NEW", "UA_TEST_QUOTED"):
                    os.environ.pop(k, None)

    def test_test_process_does_not_read_dotenv_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            env_p = Path(td) / "dotenv"
            env_p.write_text("UA_TEST_SHOULD_NOT_LOAD=1\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("UANALYZE_DOTENV", None)
                os.environ.pop("UA_TEST_SHOULD_NOT_LOAD", None)
                self.assertEqual(app_config.load_env(env_p), [])
                self.assertNotIn("UA_TEST_SHOULD_NOT_LOAD", os.environ, "測試行程預設不讀 .env（全離線原則）")
            with mock.patch.dict(os.environ, {"UANALYZE_DOTENV": "0"}, clear=False):
                self.assertEqual(app_config.load_env(env_p, force=True), [])

    def test_every_entry_goes_through_the_single_loader(self):
        """holdings 套件、public_data、uanalyze_client 都只能經 app_config 讀 .env，不得各自解析。"""
        init_src = (HERE / "holdings" / "__init__.py").read_text(encoding="utf-8")
        self.assertIn("app_config.load_env()", init_src)
        pd_src = (HERE / "public_data.py").read_text(encoding="utf-8")
        self.assertLess(pd_src.index("app_config.load_env()"), pd_src.index('app_config.public_setting("SEC_CONTACT"'),
                        "SEC 聯絡資訊必須在載入 .env 之後才讀")
        uc_src = (HERE / "uanalyze_client.py").read_text(encoding="utf-8")
        self.assertIn("app_config.load_env()", uc_src)
        self.assertNotIn("os.environ[k.strip()] = v.strip()", uc_src, "uanalyze_client 不得再自行覆寫 os.environ")
        example = (HERE.parent / ".env.example").read_text(encoding="utf-8")
        for key in app_config.KNOWN_KEYS:
            self.assertIn(key, example, f".env.example 缺 {key}")


def _research_with_signal() -> dict:
    return {
        "generated_at": "2026-11-26T18:50:00",
        "meta": {"fin_market_latest": "2026Q3", "rev_latest": "2026-10"},
        "regime": {"asof_date": "2026-11-26", "synthesis": {"regime_code": "X", "regime_label": "測試體制", "stress_score": 50}},
        "routing": {"primary_id": "P2", "primary_name": "測試劇本"},
        "thesis_ledger": {"entries": []},
    }


class TestNotifyVisibility(unittest.TestCase):
    def test_message_without_channel_returns_nonzero_and_keeps_state(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sync_p = tmp / "sync.json"
            sync_p.write_text(json.dumps({"date": "2026-11-26", "errors": ["us_sec: 7 項失敗"]}), encoding="utf-8")
            state_p = tmp / "state.json"
            args = ["--data", str(tmp / "none.json"), "--research", str(tmp / "none2.json"),
                    "--sync-state", str(sync_p), "--freshness-state", str(tmp / "none3.json"), "--state", str(state_p)]
            with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}, clear=False), \
                    mock.patch.object(notify, "send_telegram") as send:
                rc = notify.main(args)
            self.assertEqual(rc, notify.EXIT_NO_CHANNEL)
            self.assertNotEqual(rc, 0, "有訊息要推卻沒有管道，不能回 0")
            send.assert_not_called()
            self.assertFalse(state_p.exists(), "沒送出就不能更新基準狀態，否則補上設定後這則訊息會永遠漏掉")

    def test_no_message_without_channel_still_returns_zero(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            sync_p = tmp / "sync.json"
            sync_p.write_text(json.dumps({"date": "2026-11-26", "errors": []}), encoding="utf-8")
            args = ["--data", str(tmp / "none.json"), "--research", str(tmp / "none2.json"),
                    "--sync-state", str(sync_p), "--freshness-state", str(tmp / "none3.json"),
                    "--state", str(tmp / "state.json")]
            with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}, clear=False):
                self.assertEqual(notify.main(args), 0)

    def test_ops_alert_always_builds_message_and_ops_only_keeps_state(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            state_p = tmp / "state.json"
            base = ["--data", str(tmp / "none.json"), "--research", str(tmp / "none2.json"),
                    "--sync-state", str(tmp / "none4.json"), "--freshness-state", str(tmp / "none3.json"),
                    "--state", str(state_p)]
            sent: list[str] = []

            def fake_send(text, token, chat_id, opener=None):
                sent.append(text)
                return {"ok": True}

            with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "fake-token", "TELEGRAM_CHAT_ID": "fake-chat"}, clear=False), \
                    mock.patch.object(notify, "send_telegram", side_effect=fake_send):
                rc = notify.main(base + ["--ops-alert", "build exit 1", "--ops-only"])
            self.assertEqual(rc, 0)
            self.assertEqual(len(sent), 1)
            self.assertIn("排程異常", sent[0])
            self.assertIn("build exit 1", sent[0])
            self.assertFalse(state_p.exists(), "--ops-only 不得用空白狀態覆寫推播基準")
            with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}, clear=False):
                self.assertEqual(notify.main(base + ["--ops-alert", "build exit 1", "--ops-only"]), notify.EXIT_NO_CHANNEL)


class TestSyncErrorRollup(unittest.TestCase):
    def test_sub_step_errors_are_rolled_up(self):
        """11-26 實況：SEC 7 檔全部 403，us_supply_chain 自己接住，research_sync_state.errors 卻是 []。"""
        summary = {
            "errors": ["regime: boom"],
            "us_sec": {"synced": {}, "total_rows": 0, "errors": [f"{t}: HTTP Error 403: Forbidden" for t in "ABCDEFG"]},
            "governance": {"pledge": 1, "errors": []},
            "financials": None,
        }
        out = update.merge_step_errors(summary)
        self.assertEqual(out[0], "regime: boom")
        joined = "\n".join(out)
        self.assertIn("us_sec: 7 項失敗", joined)
        self.assertIn("403", joined)
        self.assertNotIn("governance", joined)


def _store_with_days(margin_last: str, sbl_last: str) -> Store:
    st = Store(":memory:")
    tdays = ("2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26")
    for d in tdays:
        st.upsert("taiex", [{"date": d, "open": 1, "high": 1, "low": 1, "close": 1, "src": "t"}])
        st.upsert("tpex_index", [{"date": d, "open": 1, "high": 1, "low": 1, "close": 1, "src": "t"}])
        st.upsert("market_quotes", [{"code": "2330", "date": d, "market": "sii", "close": 1000, "volume": 1, "src": "t"}])
        st.upsert("prices", [{"code": "2330", "date": d, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1, "src": "t"}])
        st.upsert("insti", [{"code": "2330", "date": d, "foreign_net": 1, "trust": 1, "dealer": 1, "total": 3, "src": "t"}])
        st.upsert("per", [{"code": "2330", "date": d, "pe": 20, "pb": 5, "yield": 2, "src": "t"}])
        st.upsert("market_stats", [{"date": d, "taiex_turnover": 1, "sii_margin_amt": 1, "src": "t"}])
    st.upsert("margin", [{"code": "2330", "date": margin_last, "margin": 1, "short": 1, "src": "t"}])
    st.upsert("sbl", [{"code": "2330", "date": sbl_last, "sbl_sell": 1, "sbl_bal": 1, "src": "t"}])
    return st


class TestFreshnessGate(unittest.TestCase):
    def test_key_dates_list_the_four_tables(self):
        fr = data_integrity.check_table_freshness(_store_with_days("2026-11-25", "2026-11-20"))
        self.assertEqual(
            fr["key_dates"],
            {"prices": "2026-11-26", "margin": "2026-11-25", "sbl": "2026-11-20", "us_sec_facts.filed": None},
        )
        self.assertEqual(fr["status"], "block")

    def test_gate_blocks_on_stale_and_passes_on_one_day_lag(self):
        stale = share.freshness_gate(_store_with_days("2026-11-20", "2026-11-20"))
        self.assertFalse(stale["ok"])
        self.assertIn("margin", stale["reason"])
        self.assertIn("2026-11-20", stale["reason"])
        lag1 = share.freshness_gate(_store_with_days("2026-11-25", "2026-11-25"))
        self.assertTrue(lag1["ok"], "18:30 時融資借券落後 1 個交易日是常態，不擋發佈")
        self.assertIn("margin 2026-11-25", lag1["reason"], "通過時也要把各表日期帶進紀錄")

    def test_gate_treats_check_failure_as_not_passed(self):
        with mock.patch.object(data_integrity, "check_table_freshness", side_effect=RuntimeError("db locked")):
            g = share.freshness_gate(Store(":memory:"))
        self.assertFalse(g["ok"])
        self.assertIn("db locked", g["reason"])

    def test_publish_if_auto_does_not_publish_when_stale(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "share_config.json"
            cfg.write_text(json.dumps({"auto_publish": True, "repo": "x/y"}), encoding="utf-8")
            with mock.patch.object(share, "CONFIG_PATH", cfg), \
                    mock.patch.object(share, "publish_site") as pub, \
                    mock.patch.object(share, "freshness_gate",
                                      return_value={"ok": False, "status": "block", "reason": "margin 停在 2026-11-20"}):
                rc = share.main(["--publish-if-auto"])
            self.assertEqual(rc, share.EXIT_STALE_NO_PUBLISH)
            self.assertNotEqual(rc, 0)
            pub.assert_not_called()
            with mock.patch.object(share, "CONFIG_PATH", cfg), \
                    mock.patch.object(share, "publish_site", return_value=[]) as pub2, \
                    mock.patch.object(share, "freshness_gate",
                                      return_value={"ok": True, "status": "warn", "reason": "基準日 2026-11-26"}):
                rc2 = share.main(["--publish-if-auto"])
            self.assertEqual(rc2, 0)
            pub2.assert_called_once()


class TestFrozenB1Snapshot(unittest.TestCase):
    """A-06＋B-05：實際在跑的 B1 程式在 private/（不進版控），repo 內要有凍結快照，改了看得出來。"""

    def test_repo_snapshot_matches_manifest_and_live_code(self):
        res = frozen_snapshot.check()
        self.assertTrue(res["ok"], "；".join(res["problems"]))
        self.assertRegex(res["code_sha256"] or "", r"^[0-9a-f]{16}$")

    def test_tampering_live_or_snapshot_is_detected(self):
        with tempfile.TemporaryDirectory() as td:
            live, frozen = Path(td) / "live", Path(td) / "frozen"
            live.mkdir()
            for name in frozen_snapshot.CODE_FILES + frozen_snapshot.EXTRA_FILES:
                (live / name).write_text(f"# {name}\nX = 1\n", encoding="utf-8")
            man_p = frozen / "MANIFEST.json"
            man = frozen_snapshot.update(live_dir=live, frozen_dir=frozen, manifest_path=man_p, note="init")
            self.assertTrue(frozen_snapshot.check(live, frozen, man_p)["ok"])
            # 只有換行不同不算變動
            (live / "paper_tracker.py").write_bytes(b"# paper_tracker.py\r\nX = 1\r\n")
            self.assertTrue(frozen_snapshot.check(live, frozen, man_p)["ok"])
            # 改了實際程式但沒更新快照
            (live / "b1_monthly_lab.py").write_text("# b1_monthly_lab.py\nX = 2\n", encoding="utf-8")
            res = frozen_snapshot.check(live, frozen, man_p)
            self.assertFalse(res["ok"])
            self.assertIn("b1_monthly_lab.py", "；".join(res["problems"]))
            # 更新快照後恢復一致，指紋改變並留下歷史
            man2 = frozen_snapshot.update(live_dir=live, frozen_dir=frozen, manifest_path=man_p, note="改門檻")
            self.assertNotEqual(man2["code_sha256"], man["code_sha256"])
            self.assertEqual([h["note"] for h in man2["history"]], ["init", "改門檻"])
            # 直接改 repo 內的快照檔
            (frozen / "fetch_b1_data.py").write_text("# 被改過\n", encoding="utf-8")
            self.assertFalse(frozen_snapshot.check(live, frozen, man_p)["ok"])


# 2026-11-27：改用 findstr 比對。原本的 if "%ARGS:x=%"=="%ARGS%" 遇到帶引號與空白的 --ops-alert 文字會解析失敗（exit 255）。
FAKE_PYTHON_CMD = r"""@echo off
setlocal
echo %* >> "%FAKE_CALLS%"
echo %* >"%FAKE_CALLS%.last"
findstr /c:"holdings.build" "%FAKE_CALLS%.last" >nul && exit /b %FAKE_BUILD%
findstr /c:"test_system_invariants" "%FAKE_CALLS%.last" >nul && exit /b %FAKE_INV%
findstr /c:"holdings.data_integrity" "%FAKE_CALLS%.last" >nul && exit /b %FAKE_FRESH%
findstr /c:"holdings.share" "%FAKE_CALLS%.last" >nul && exit /b %FAKE_SHARE%
findstr /c:"holdings.notify" "%FAKE_CALLS%.last" >nul && exit /b %FAKE_NOTIFY%
exit /b 0
"""


@unittest.skipUnless(os.name == "nt" and shutil.which("pwsh"), "需要 Windows 與 pwsh")
class TestRunDailyScript(unittest.TestCase):
    """把 run_daily.ps1 複製到暫存目錄，用假的 python 指令實跑：不連網、不碰正式的 private/。"""

    def _run(self, **codes: int) -> tuple[int, str, dict, str]:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hold = root / "uanalyze-mcp" / "holdings"
            hold.mkdir(parents=True)
            shutil.copy2(HERE / "holdings" / "run_daily.ps1", hold / "run_daily.ps1")
            (root / "private").mkdir()
            (root / "private" / "share_config.json").write_text("{}", encoding="utf-8")
            bindir = root / "bin"
            bindir.mkdir()
            (bindir / "python.cmd").write_text(FAKE_PYTHON_CMD, encoding="ascii")
            calls = root / "calls.txt"
            env = dict(os.environ)
            env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
            env["FAKE_CALLS"] = str(calls)
            for k in ("BUILD", "INV", "FRESH", "SHARE", "NOTIFY"):
                env[f"FAKE_{k}"] = str(codes.get(k.lower(), 0))
            r = subprocess.run(
                ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(hold / "run_daily.ps1")],
                capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=120,
                check=False,
            )
            called = calls.read_text(encoding="utf-8", errors="replace") if calls.exists() else ""
            log = (root / "private" / "data" / "daily.log").read_text(encoding="utf-8-sig", errors="replace")
            lr = root / "private" / "data" / "last_run.json"
            summary = json.loads(lr.read_text(encoding="utf-8-sig")) if lr.exists() else {}
            return r.returncode, called, summary, log

    def test_all_green_publishes_and_exits_zero(self):
        rc, called, summary, log = self._run()
        self.assertEqual(rc, 0, log)
        self.assertIn("holdings.share --publish-if-auto", called)
        self.assertIn("holdings.notify", called)
        self.assertTrue(summary.get("published"))
        self.assertEqual(summary.get("exit"), 0)

    def test_invariants_failure_blocks_publish_and_exits_nonzero(self):
        rc, called, summary, log = self._run(inv=1)
        self.assertEqual(rc, 11, log)
        self.assertNotIn("holdings.share", called, "不變量測試失敗就不得發佈")
        self.assertIn("--ops-alert", called)
        self.assertIn("share skipped", log)
        self.assertFalse(summary.get("published"))
        self.assertEqual(summary.get("invariants"), 1)

    def test_freshness_block_blocks_publish_and_exits_nonzero(self):
        rc, called, summary, log = self._run(fresh=2)
        self.assertEqual(rc, 12, log)
        self.assertEqual(summary.get("freshness"), 2)
        self.assertNotIn("holdings.share", called, "新鮮度沒通過就不得發佈")
        self.assertIn("新鮮度沒通過", log)

    def test_build_failure_exits_nonzero_and_still_alerts(self):
        rc, called, summary, log = self._run(build=1)
        self.assertEqual(rc, 10, log)
        self.assertFalse(summary.get("published"))
        self.assertNotIn("holdings.share", called)
        self.assertIn("--ops-only", called, "build 失敗仍要推排程異常，且不重送舊的持股變化")

    def test_build_soft_failure_still_publishes_but_alerts_and_exits_nonzero(self):
        """審查 F-04：分點或優分析同步失敗（build exit 3）總表照發，但要推異常、結束碼非 0。"""
        rc, called, summary, log = self._run(build=3)
        self.assertEqual(rc, 15, log)
        self.assertIn("holdings.share --publish-if-auto", called)
        self.assertTrue(summary.get("published"))
        self.assertIn("--ops-alert", called)
        self.assertNotIn("--ops-only", called, "軟失敗不能把當天的持股變化推播也吃掉")
        self.assertEqual(len(summary.get("soft_failures") or []), 1)

    def test_partial_publish_alerts_and_exits_nonzero(self):
        """審查 F-04：朋友頁已發佈但研究頁匯出失敗（share exit 5）。"""
        rc, called, summary, log = self._run(share=5)
        self.assertEqual(rc, 13, log)
        self.assertTrue(summary.get("published"), "朋友頁確實發了，摘要要照實寫")
        self.assertIn("--ops-alert", called)

    def test_notify_not_delivered_exits_nonzero(self):
        rc, called, summary, log = self._run(notify=3)
        self.assertEqual(rc, 14, log)
        self.assertIn("holdings.share --publish-if-auto", called)
        self.assertTrue(summary.get("published"))
        self.assertEqual(summary.get("notify"), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
