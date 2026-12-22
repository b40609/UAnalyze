"""全市場基本面寬表（compute_market_fundamentals）：特性測試＋磁碟快取回歸測試（夜間衝刺階段 C／D，2026-12-09）。

守三件事：
1. 特性（characterization）：黃金夾具上的輸出雜湊是「加快取之前」的程式算出來的，寫死在這裡；
   之後不管怎麼加速，公開層與優分析疊加層的輸出（含欄位順序）都不能變。
2. 快取只是加速：命中時回傳的內容與重算完全相同；資料庫或程式一變就不能再命中；
   快取壞掉、寫不進去、被停用都只是退回重算；快取檔裡不得出現優分析私有欄位。
3. 報價日只取尾端 60 天的寫法，與「掃整張表取最後 60 天」在任意資料下相同。

全離線：只用 `:memory:` 夾具與暫存資料夾裡的資料庫檔，不碰 private/。
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

MCP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MCP_DIR))

from holdings import fundamentals as F
from holdings.store import Store
from test_system_invariants import _build_golden_fixture_store

# 這兩個雜湊是在 d74b65c（加快取之前）的程式上，對同一份黃金夾具算出來的（連跑兩次相同）。
# 不要為了讓測試變綠而更新它們：除非是刻意改變寬表內容，而且在提交說明裡寫清楚改了什麼。
# v24 刻意更新寬表內容：金融股 implied_g_val=None、F-Score 嚴格限縮於 general、core_purity_pct 夾限 [0,100]（保留 core_purity_raw_pct）並新增結構化 non_op_trap 子旗標
GOLDEN_PUBLIC_SHA = "3f33be00a0f328273d113e661616e2c05ad54b75b3612fcd2ca667adb8204349"
GOLDEN_UA_SHA = "da56ce4e7119391eec56af9c5a2bc9b58ffe070666da9f5d847d5a62e45edddb"

UA_FIXTURE = {
    "asof": "2026-11-27",
    "stocks": {
        "3017": {"sub_industry": "散熱模組", "eps_growth_cagr_est": 31.5,
                 "order_visibility": {"inv_sales_trend": "下降", "rev_trend": "上升", "cl_to_rev_pct": 12.3}},
        "2330": {"sub_industry": "晶圓代工", "eps_growth_cagr_est": 22.0},
        "0000": {"sub_industry": "不存在"},
    },
}


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False).encode("utf-8")).hexdigest()


def _dump(obj) -> str:
    """含欄位順序的完整序列化；兩份結果「完全相同」用它比。"""
    return json.dumps(obj, ensure_ascii=False)


def _write_ua_dir(td: Path) -> Path:
    d = td / "ua_tables"
    d.mkdir()
    (d / "latest.json").write_text(json.dumps(UA_FIXTURE, ensure_ascii=False), encoding="utf-8")
    return d


def _golden_file_db(td: Path) -> Path:
    """把 `:memory:` 黃金夾具整份複製成暫存資料夾裡的資料庫檔（快取只對檔案資料庫生效）。"""
    src = _build_golden_fixture_store()
    p = td / "market.db"
    dst = sqlite3.connect(str(p))
    try:
        src.db.backup(dst)
    finally:
        dst.close()
        src.db.close()
    return p


class _CacheOn:
    """測試行程裡 run_tests.py 會設 UANALYZE_DISABLE_DISK_CACHE=1；要測快取時暫時打開。"""

    def __enter__(self):
        self._p = mock.patch.dict(os.environ, {"UANALYZE_DISABLE_DISK_CACHE": "0"})
        self._p.start()
        return self

    def __exit__(self, *exc):
        self._p.stop()


class _CountCompute:
    """數「真的重算」了幾次（包住重算函式，不改它的行為）。"""

    def __enter__(self):
        self.calls = 0
        real = F._compute_public_market_fundamentals

        def wrapped(store):
            self.calls += 1
            return real(store)

        self._p = mock.patch.object(F, "_compute_public_market_fundamentals", wrapped)
        self._p.start()
        return self

    def __exit__(self, *exc):
        self._p.stop()


class TestGoldenCharacterization(unittest.TestCase):
    def test_public_output_is_byte_identical_to_pre_cache_code(self):
        st = _build_golden_fixture_store()
        try:
            u, m = F.compute_market_fundamentals(st)
        finally:
            st.db.close()
        self.assertEqual(len(u), 20)
        self.assertEqual(_sha([u, m]), GOLDEN_PUBLIC_SHA)

    def test_ua_overlay_output_is_byte_identical_to_pre_cache_code(self):
        st = _build_golden_fixture_store()
        try:
            with tempfile.TemporaryDirectory() as td:
                u, m = F.compute_market_fundamentals(st, include_ua_tables=True, ua_tables_dir=_write_ua_dir(Path(td)))
        finally:
            st.db.close()
        self.assertEqual(m["ua_tables_matched"], 2)
        self.assertEqual(_sha([u, m]), GOLDEN_UA_SHA)

    def test_same_golden_output_through_cache_miss_and_hit(self):
        """檔案資料庫、快取開著：第一次（重算並存檔）與第二次（讀快取）都要等於寫死的黃金雜湊。"""
        with tempfile.TemporaryDirectory() as td, _CacheOn():
            db = _golden_file_db(Path(td))
            ua_dir = _write_ua_dir(Path(td))
            for label in ("miss", "hit"):
                st = Store(db, readonly=True)
                try:
                    with _CountCompute() as cnt:
                        pub = F.compute_market_fundamentals(st)
                        ua = F.compute_market_fundamentals(st, include_ua_tables=True, ua_tables_dir=ua_dir)
                finally:
                    st.db.close()
                self.assertEqual(_sha(list(pub)), GOLDEN_PUBLIC_SHA, label)
                self.assertEqual(_sha(list(ua)), GOLDEN_UA_SHA, label)
                self.assertEqual(cnt.calls, 1 if label == "miss" else 0, f"{label}：重算次數不對")


class TestDiskCache(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self.db = _golden_file_db(self.td)
        self._on = _CacheOn()
        self._on.__enter__()
        self.addCleanup(self._td.cleanup)
        self.addCleanup(self._on.__exit__)

    def _run(self, *, readonly: bool = True, **kw):
        st = Store(self.db, readonly=readonly)
        try:
            with _CountCompute() as cnt:
                out = F.compute_market_fundamentals(st, **kw)
            return out, cnt.calls
        finally:
            st.db.close()

    def _cache_files(self) -> list[Path]:
        d = self.db.parent / F.FUND_CACHE_DIRNAME
        return sorted(d.glob("*")) if d.exists() else []

    def test_hit_returns_identical_content_without_recompute(self):
        fresh, n1 = self._run()
        cached, n2 = self._run()
        self.assertEqual((n1, n2), (1, 0))
        self.assertEqual(_dump(cached), _dump(fresh), "命中快取的內容（含欄位順序）要與重算完全相同")
        self.assertEqual(len(self._cache_files()), 1, "每個資料庫只留一個快取檔，不留暫存檔")
        # 型別也要一樣（JSON 讀回來不能把整數變小數、把布林變整數）
        for a, b in zip(fresh[0], cached[0]):
            self.assertEqual([type(v) for v in a.values()], [type(v) for v in b.values()], a["code"])

    def test_each_call_returns_fresh_objects(self):
        """呼叫端會直接改回傳的 dict（選股器會加欄位）；改過的東西不能從快取漏到下一次呼叫。"""
        (u1, m1), _ = self._run()
        clean = _dump([u1, m1])
        u1[0]["price"] = -1
        u1[0]["polluted"] = True
        u1.pop()
        m1["universe_size"] = -1
        (u2, m2), n = self._run()
        self.assertEqual(n, 0)
        self.assertEqual(_dump([u2, m2]), clean)

    def test_db_write_invalidates_cache(self):
        """資料庫一有寫入（不管是直接進主檔還是先進 -wal），下一次呼叫必須看到新資料。"""
        (u0, _), _ = self._run()
        before = next(x for x in u0 if x["code"] == "2330")
        for mode, pe in (("delete", 77.7), ("wal", 88.8)):
            con = sqlite3.connect(str(self.db))
            try:
                self.assertEqual(con.execute(f"PRAGMA journal_mode = {mode}").fetchone()[0], mode)
                self._run()  # 先讓快取對目前的內容暖起來
                per_date = con.execute("SELECT MAX(date) FROM per").fetchone()[0]
                con.execute("UPDATE per SET pe=? WHERE code='2330' AND date=?", (pe, per_date))
                con.commit()
                (u1, _), n = self._run()
                (u2, _), n2 = self._run()  # 寫入方還開著、資料庫沒有再變：這一次要命中
            finally:
                con.close()  # WAL 模式下最後一條連線關閉會把 -wal 併回主檔，指紋會再變一次
            self.assertEqual(n, 1, f"{mode}：資料庫變了卻沒有重算")
            after = next(x for x in u1 if x["code"] == "2330")
            self.assertNotEqual(before["pe"], pe)
            self.assertEqual(after["pe"], pe, f"{mode}：讀到過期的快取")
            self.assertEqual((n2, next(x for x in u2 if x["code"] == "2330")["pe"]), (0, pe), mode)
            (u3, _), _ = self._run()  # 併回主檔之後（指紋變了、內容沒變）仍是新資料
            self.assertEqual(next(x for x in u3 if x["code"] == "2330")["pe"], pe, mode)

    def test_code_or_format_change_invalidates_cache(self):
        self._run()
        self.assertEqual(len(F._fund_code_fingerprint()), 20)
        for attr, val in (("_FUND_CODE_FP", "0" * 20), ("FUND_CACHE_VER", "v0_test")):
            with mock.patch.object(F, attr, val):
                _, n = self._run()
                self.assertEqual(n, 1, f"{attr} 變了卻還命中舊快取")
            _, n = self._run()  # 換回原本的鍵：上一步已經把檔案覆寫成別的鍵，要重算一次
            self.assertEqual(n, 1)
            _, n = self._run()
            self.assertEqual(n, 0)

    def test_code_fingerprint_covers_every_module_in_the_package(self):
        """程式指紋看整個 holdings/ 的 .py：任何一支被改（大小或時間變了）、新增、刪除，指紋都要變。"""
        for name in ("fundamentals.py", "ontology.py", "peers.py"):  # 寬表內容實際用到的三支都在被看的資料夾裡
            self.assertTrue((F._PKG_DIR / name).is_file(), name)
        pkg = self.td / "pkg"
        pkg.mkdir()
        for name in ("a.py", "b.py", "notes.txt"):
            (pkg / name).write_text("x = 1\n", encoding="utf-8")

        def fp() -> str:
            return F._scan_code_fingerprint(pkg)

        seen = [fp()]
        self.assertEqual(fp(), seen[0], "沒有任何改動，指紋不能變")
        (pkg / "notes.txt").write_text("不是程式", encoding="utf-8")
        self.assertEqual(fp(), seen[0], "不是 .py 的檔不算")
        def grow_keeping_mtime():
            keep = (pkg / "b.py").stat().st_mtime_ns
            (pkg / "b.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
            os.utime(pkg / "b.py", ns=(keep, keep))

        steps = {
            "b.py 內容變長但時間不變": grow_keeping_mtime,
            "b.py 改名成 d.py（大小與時間都不變）": lambda: (pkg / "b.py").rename(pkg / "d.py"),
            "a.py 大小不變只有時間變": lambda: os.utime(pkg / "a.py", ns=(1, (pkg / "a.py").stat().st_mtime_ns + 10**9)),
            "新增 c.py": lambda: (pkg / "c.py").write_text("", encoding="utf-8"),
            "刪掉 a.py": lambda: (pkg / "a.py").unlink(),
        }
        for label, do in steps.items():
            do()
            now = fp()
            self.assertNotIn(now, seen, label)
            seen.append(now)

    def test_supply_chain_table_in_peers_changes_the_classification(self):
        """記錄一個不明顯的相依：商業模式分類會查 peers.SUPPLY_CHAINS（寬表的 business_model_id 由它決定），
        所以程式指紋不能只看 fundamentals.py 與 ontology.py。"""
        from holdings import ontology, peers

        def classify_all() -> dict[str, str]:
            with mock.patch.object(ontology, "_SUPPLY_CHAIN_CODE_CACHE", None):
                codes = sorted(ontology._get_supply_chain_code_map())
                return {c: ontology.classify_business_model(c, "其他")["id"] for c in codes}

        with_chains = classify_all()
        self.assertTrue(with_chains, "供應鏈表是空的，這題驗不到東西")
        with mock.patch.object(peers, "SUPPLY_CHAINS", {}), mock.patch.object(ontology, "_SUPPLY_CHAIN_CODE_CACHE", None):
            without = {c: ontology.classify_business_model(c, "其他")["id"] for c in with_chains}
        moved = [c for c in with_chains if with_chains[c] != without[c]]
        self.assertTrue(moved, "拿掉供應鏈表後沒有任何一檔的分類改變：相依不存在了，可以把這題與說明一起更新")

    def test_uncommitted_writes_bypass_the_cache(self):
        """呼叫端連線有還沒提交的寫入：它看到的和磁碟上不同，不能讀快取、也不能把結果存成快取。"""
        (u0, _), _ = self._run()  # 快取已暖
        base_pe = next(x for x in u0 if x["code"] == "2330")["pe"]
        (cf,) = self._cache_files()
        before = cf.read_bytes()
        st = Store(self.db)
        try:
            per_date = st.latest_date("per")
            st.db.execute("UPDATE per SET pe=55.5 WHERE code='2330' AND date=?", (per_date,))
            self.assertTrue(st.db.in_transaction)
            with _CountCompute() as cnt:
                u1, _ = F.compute_market_fundamentals(st)
            self.assertEqual(cnt.calls, 1, "有未提交寫入時不能讀快取")
            self.assertEqual(next(x for x in u1 if x["code"] == "2330")["pe"], 55.5, "要看到這條連線自己還沒提交的值")
            self.assertEqual(cf.read_bytes(), before, "未提交的資料不能寫進快取檔")
            st.db.rollback()
            with _CountCompute() as cnt:
                u2, _ = F.compute_market_fundamentals(st)
            self.assertEqual((cnt.calls, next(x for x in u2 if x["code"] == "2330")["pe"]), (0, base_pe))
        finally:
            st.db.close()

    def test_stale_read_snapshot_of_the_caller_is_not_cached_under_the_current_key(self):
        """WAL 模式下，呼叫端連線若有沒讀完的游標，會一直停在較早的快照。
        這時別人提交了新資料：存進快取的必須是新資料，不能把舊快照的內容存到新的指紋底下。"""
        con = sqlite3.connect(str(self.db))
        try:
            self.assertEqual(con.execute("PRAGMA journal_mode = wal").fetchone()[0], "wal")
            reader = Store(self.db, readonly=True)
            try:
                cur = reader.db.execute("SELECT code FROM revenue")  # 讀一列就停：這條連線的快照被釘住
                self.assertIsNotNone(cur.fetchone())
                per_date = con.execute("SELECT MAX(date) FROM per").fetchone()[0]
                con.execute("UPDATE per SET pe=66.6 WHERE code='2330' AND date=?", (per_date,))
                con.commit()
                pinned = reader.db.execute("SELECT pe FROM per WHERE code='2330' AND date=?", (per_date,)).fetchone()[0]
                self.assertNotEqual(pinned, 66.6, "這題要成立，呼叫端連線必須真的還看著舊快照")
                u1, _ = F.compute_market_fundamentals(reader)
                self.assertEqual(next(x for x in u1 if x["code"] == "2330")["pe"], 66.6)
                self.assertIsNotNone(cur.fetchone())
            finally:
                reader.db.close()
            (u2, _), n = self._run()
            self.assertEqual((n, next(x for x in u2 if x["code"] == "2330")["pe"]), (0, 66.6), "快取裡存的是舊快照")
        finally:
            con.close()

    def test_corrupt_or_foreign_cache_file_falls_back_to_recompute(self):
        fresh, _ = self._run()
        (cf,) = self._cache_files()
        good = cf.read_text(encoding="utf-8")
        j = json.loads(good)
        bad_variants = {
            "截斷": good[: len(good) // 2],
            "空檔": "",
            "不是物件": "[1, 2, 3]",
            "鍵對但內容不是清單": json.dumps({"key": j["key"], "universe": {}, "meta": j["meta"]}),
            "鍵對但 universe 是數字": json.dumps({"key": j["key"], "universe": 20, "meta": j["meta"]}),
            "鍵對但 meta 是清單": json.dumps({"key": j["key"], "universe": j["universe"], "meta": []}),
            "鍵對但檔數對不上": json.dumps({"key": j["key"], "universe": j["universe"][:-1], "meta": j["meta"]}),
            "鍵對但混進不是 dict 的列": json.dumps({"key": j["key"], "universe": [*j["universe"][:-1], 5], "meta": j["meta"]}),
            "鍵是別的資料庫狀態": json.dumps({**j, "key": [*j["key"][:-1], j["key"][-1] + 1]}),
        }
        for label, text in bad_variants.items():
            cf.write_text(text, encoding="utf-8")
            out, n = self._run()
            self.assertEqual(n, 1, f"{label}：壞快取被當成命中")
            self.assertEqual(_dump(out), _dump(fresh), label)
            self.assertEqual(cf.read_text(encoding="utf-8"), good, f"{label}：重算後要把快取檔修好")

    def test_cache_write_failure_never_breaks_the_call(self):
        fresh, _ = self._run()
        (cf,) = self._cache_files()
        cf.unlink()
        for label, patcher in (
            ("換名失敗", mock.patch.object(F.os, "replace", side_effect=PermissionError("locked"))),
            ("寫暫存檔失敗", mock.patch.object(Path, "write_text", side_effect=OSError("disk full"))),
            ("建資料夾失敗", mock.patch.object(Path, "mkdir", side_effect=PermissionError("ro"))),
        ):
            with patcher:
                out, n = self._run()
            self.assertEqual(n, 1, label)
            self.assertEqual(_dump(out), _dump(fresh), label)
            self.assertEqual(self._cache_files(), [], f"{label}：失敗後不能留下半個檔或暫存檔")
        out, n = self._run()
        self.assertEqual(n, 1)
        self.assertEqual(len(self._cache_files()), 1)

    def test_unreadable_cache_never_breaks_the_call(self):
        fresh, _ = self._run()
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("locked")):
            out, n = self._run()
        self.assertEqual(n, 1)
        self.assertEqual(_dump(out), _dump(fresh))

    def test_not_saved_when_db_changes_during_compute(self):
        """重算到一半資料庫被寫入：多條查詢可能跨了兩個狀態，這份結果不能存成快取。"""
        real = F._compute_public_market_fundamentals

        def compute_then_db_changes(store):
            out = real(store)
            con = sqlite3.connect(str(self.db))
            try:
                con.execute("UPDATE per SET pe=pe WHERE code='2330'")
                con.commit()
            finally:
                con.close()
            os.utime(self.db, ns=(1, self.db.stat().st_mtime_ns + 5_000_000_000))
            return out

        st = Store(self.db, readonly=True)
        try:
            with mock.patch.object(F, "_compute_public_market_fundamentals", compute_then_db_changes):
                F.compute_market_fundamentals(st)
        finally:
            st.db.close()
        self.assertEqual(self._cache_files(), [])

    def test_unserializable_result_is_not_cached(self):
        """JSON 存不了或讀回來會走樣的東西（NaN、tuple、非字串鍵）一律不存，照樣回傳重算結果。"""
        real = F._compute_public_market_fundamentals
        for label, poison in (("NaN", float("nan")), ("tuple", (1, 2)), ("非字串鍵", {1: "a"}), ("set", {1})):
            def poisoned(store, _v=poison):
                u, m = real(store)
                u[0]["poison"] = _v
                return u, m
            st = Store(self.db, readonly=True)
            try:
                with mock.patch.object(F, "_compute_public_market_fundamentals", poisoned):
                    u, _ = F.compute_market_fundamentals(st)
            finally:
                st.db.close()
            self.assertIn("poison", u[0], label)
            self.assertEqual(self._cache_files(), [], f"{label}：走樣的資料被存成快取")

    def test_private_ua_fields_never_reach_the_cache_file(self):
        ua_dir = _write_ua_dir(self.td)
        (u, m), n = self._run(include_ua_tables=True, ua_tables_dir=ua_dir)  # 第一次就帶優分析：重算後存檔
        self.assertEqual((n, m["ua_tables_matched"]), (1, 2))
        self.assertTrue(any("ua_market" in x for x in u))
        (cf,) = self._cache_files()
        text = cf.read_text(encoding="utf-8")
        for needle in ("ua_market", "ua_sub_industry", "ua_eps_cagr_est", "散熱模組", "晶圓代工", "2026-11-27"):
            self.assertNotIn(needle, text, "快取檔裡出現優分析私有欄位")
        self.assertFalse(json.loads(text)["meta"]["ua_tables_enabled"])
        (u2, m2), n2 = self._run()  # 之後不帶優分析：命中快取，而且完全沒有私有欄位
        self.assertEqual(n2, 0)
        self.assertFalse(any(k.startswith("ua_") for x in u2 for k in x))
        self.assertEqual((m2["ua_tables_enabled"], m2["ua_tables_asof"], m2["ua_tables_matched"]), (False, None, 0))

    def test_disabled_by_env_and_for_memory_db(self):
        with mock.patch.dict(os.environ, {"UANALYZE_DISABLE_DISK_CACHE": "1"}):
            _, n1 = self._run()
            _, n2 = self._run()
        self.assertEqual((n1, n2), (1, 1))
        self.assertEqual(self._cache_files(), [])
        st = _build_golden_fixture_store()
        try:
            with _CountCompute() as cnt, mock.patch.object(F, "_save_fund_cache") as save:
                F.compute_market_fundamentals(st)
                F.compute_market_fundamentals(st)
            self.assertFalse(F._fund_cache_enabled(st), ":memory: 不快取")
            self.assertIsNone(F._fund_db_path(st))
        finally:
            st.db.close()
        self.assertEqual(cnt.calls, 2)
        save.assert_not_called()
        self.assertFalse(F._fund_cache_enabled(st), "已經關閉的連線不快取（也不能因此丟例外）")
        gone = Store(self.db, readonly=True)
        try:
            with mock.patch.object(F, "_fund_db_path", return_value=self.td / "not_there.db"):
                self.assertFalse(F._fund_cache_enabled(gone), "資料庫檔不在就不快取")
            with mock.patch.object(F, "_fund_db_path", return_value=None):
                self.assertFalse(F._fund_cache_enabled(gone), "問不到實際開著哪個檔就不快取")
            self.assertTrue(F._fund_cache_enabled(gone))
            self.assertEqual(F._fund_db_path(gone), self.db.resolve())
            if os.name == "nt":  # 檔名不分大小寫的系統：同一個檔換一種大小寫寫法開，也要整理成同一個路徑（才會對到同一個快取檔）
                # 用一般連線開（唯讀連線在 Store 裡已經先整理過路徑）；比字串，因為 Windows 的 Path 相等本來就不分大小寫
                shouty = Store(str(self.db.resolve()).upper())
                try:
                    self.assertNotEqual(str(shouty.path), str(self.db.resolve()))
                    self.assertEqual(str(F._fund_db_path(shouty)), str(self.db.resolve()))
                    self.assertEqual(F._fund_cache_file(F._fund_db_path(shouty)).name,
                                     F._fund_cache_file(F._fund_db_path(gone)).name)
                finally:
                    shouty.db.close()
            asked = mock.Mock(path=self.db)
            asked.db.execute.side_effect = sqlite3.OperationalError("disk I/O error")
            self.assertIsNone(F._fund_db_path(asked), "問不到就回 None，不能退回去猜 store.path")
        finally:
            gone.db.close()

    def test_read_only_store_does_not_touch_the_database_file(self):
        """快取寫在資料庫旁邊的資料夾；資料庫檔本身（大小、修改時間）不能因為查詢而變。"""
        st0 = self.db.stat()
        self._run()
        self._run()
        st1 = self.db.stat()
        self.assertEqual((st0.st_size, st0.st_mtime_ns), (st1.st_size, st1.st_mtime_ns))

    def test_code_fingerprint_is_taken_when_the_module_loads(self):
        """審查 R1 非阻擋 2：指紋要對應「行程記憶體裡的程式」，所以模組一載入就算好，之後不再重掃磁碟。"""
        probe = ("import sys; sys.path.insert(0, sys.argv[1]); from holdings import fundamentals as F; "
                 "fp = F._FUND_CODE_FP; assert isinstance(fp, str) and len(fp) == 20, fp; "
                 "assert fp == F._scan_code_fingerprint(F._PKG_DIR); print('ok')")
        proc = subprocess.run([sys.executable, "-X", "utf8", "-c", probe, str(MCP_DIR)],
                              capture_output=True, text=True, encoding="utf-8", timeout=120, check=False)
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "ok"), proc.stderr[-400:])
        pkg = self.td / "other_pkg"
        pkg.mkdir()
        (pkg / "a.py").write_text("x = 1\n", encoding="utf-8")
        with mock.patch.object(F, "_PKG_DIR", pkg):  # 載入之後磁碟上的程式變了：這個行程的指紋不跟著變
            self.assertEqual(F._fund_code_fingerprint(), F._FUND_CODE_FP)

    def test_db_folder_name_with_uri_special_characters(self):
        """審查 R1 阻擋 1：資料夾名稱含 #、%、空白或中文時，快取開著也要算得出來、不能在旁邊多建出檔案。"""
        expect, _ = self._run()
        for dname in ("proj#1", "rate%20test", "a b", "100%", "研究 #2"):
            base = self.td / "special" / dname
            base.mkdir(parents=True)
            db = base / "market.db"
            shutil.copyfile(self.db, db)
            siblings = sorted(p.name for p in base.parent.iterdir())
            calls = []
            for _ in range(2):
                st = Store(db)
                try:
                    with _CountCompute() as cnt:
                        out = F.compute_market_fundamentals(st)
                finally:
                    st.db.close()
                self.assertEqual(_dump(out), _dump(expect), dname)
                calls.append(cnt.calls)
            self.assertEqual(calls, [1, 0], f"{dname}：第二次要命中快取")
            self.assertEqual(sorted(p.name for p in base.parent.iterdir()), siblings, f"{dname}：上層資料夾多了東西")
            self.assertEqual(sorted(p.name for p in base.iterdir() if not p.name.startswith("market.db")),
                             [F.FUND_CACHE_DIRNAME], dname)

    def test_failing_to_open_the_extra_read_only_connection_falls_back_to_the_callers(self):
        """審查 R1 阻擋 1：為了存快取另開的唯讀連線開不起來時，改用呼叫端的連線算，這次不存快取。"""
        expect, _ = self._run()
        for cf in self._cache_files():
            cf.unlink()
        real = F.Store
        for err in (sqlite3.OperationalError("unable to open database file"), PermissionError("denied")):
            def flaky(path=self.db, *, readonly=False, _err=err, **kw):
                if readonly:
                    raise _err
                return real(path, readonly=readonly, **kw)

            st = real(self.db)
            try:
                with mock.patch.object(F, "Store", flaky), _CountCompute() as cnt:
                    out = F.compute_market_fundamentals(st)
            finally:
                st.db.close()
            self.assertEqual(cnt.calls, 1, repr(err))
            self.assertEqual(_dump(out), _dump(expect), repr(err))
            self.assertEqual(self._cache_files(), [], f"{err!r}：沒有用新連線算的結果不能存成快取")
        _, n = self._run()
        self.assertEqual((n, len(self._cache_files())), (1, 1), "恢復正常後照常存快取")

    def test_unknowable_wal_state_bypasses_the_cache(self):
        """審查 R1 非阻擋 1：-wal 在但查不到檔案資訊時，不能當成「沒有未併回的寫入」去命中舊快取。"""
        expect, _ = self._run()
        (cf,) = self._cache_files()
        saved = cf.read_bytes()
        real_stat = Path.stat

        def stat(p, *a, **kw):
            if p.name.endswith("-wal"):
                raise PermissionError("locked by scanner")
            return real_stat(p, *a, **kw)

        with mock.patch.object(Path, "stat", stat):
            out, n = self._run()
        self.assertEqual(n, 1, "查不到 -wal 狀態時要重算")
        self.assertEqual(_dump(out), _dump(expect))
        self.assertEqual(cf.read_bytes(), saved, "這一次也不能改寫快取檔")
        _, n = self._run()
        self.assertEqual(n, 0)

    def test_every_save_uses_its_own_temp_file(self):
        """審查 R1 阻擋 2：暫存檔名要每次、每條執行緒都不同；共用同一個會交錯寫出壞掉的快取檔。"""
        cp = self.td / F.FUND_CACHE_DIRNAME / "fund_names.json"
        seen: list[str] = []
        real_replace = os.replace

        def recording(src, dst):
            seen.append(Path(src).name)
            return real_replace(src, dst)

        def save():
            self.assertTrue(F._save_fund_cache(cp, ["k"], [{"code": "2330"}], {"universe_size": 1}))

        with mock.patch.object(F.os, "replace", recording):
            save()
            save()  # 同一條執行緒連存兩次
            for _ in range(2):  # 執行緒結束後識別碼可能被重複使用，所以名字還要帶隨機碼
                t = threading.Thread(target=save)
                t.start()
                t.join()
        self.assertEqual(len(seen), 4)
        self.assertEqual(len(set(seen)), 4, seen)
        self.assertTrue(all(n.startswith(cp.name + ".") and n.endswith(".tmp") for n in seen), seen)
        self.assertEqual(sorted(p.name for p in cp.parent.iterdir()), [cp.name], "不留暫存檔")

    def test_two_threads_saving_at_once_never_leave_a_corrupt_cache(self):
        """審查 R1 阻擋 2 的原始重現：兩條執行緒同時存大小不同的內容，正式快取檔必須永遠是其中一份完整的。"""
        cp = self.td / F.FUND_CACHE_DIRNAME / "fund_mt.json"
        key = ["v", "fp", "3.x", 1, 2, 0, 0]
        big = [{"code": f"{1000 + i}", "name": "A" * 200, "price": float(i)} for i in range(1500)]
        small = [{"code": "2330", "name": "台積電", "price": 1000.0}]
        payloads = {len(big): big, len(small): small}
        for rnd in range(20):
            bar = threading.Barrier(2)
            rets: list[bool] = []

            def work(u, _bar=bar, _rets=rets):
                _bar.wait()
                _rets.append(F._save_fund_cache(cp, key, u, {"universe_size": len(u)}))

            ts = [threading.Thread(target=work, args=(u,)) for u in (big, small)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            if any(rets):  # 兩邊同時換名時 Windows 可能讓其中一邊失敗（回 False），那不算錯；寫壞才算
                got = F._load_fund_cache(cp, key)
                self.assertIsNotNone(got, f"第 {rnd} 輪：快取檔壞了（{rets}）")
                self.assertEqual(got[0], payloads[len(got[0])], f"第 {rnd} 輪")
            self.assertEqual([p.name for p in cp.parent.iterdir() if p.name.endswith(".tmp")], [], f"第 {rnd} 輪留下暫存檔")

    def test_import_survives_when_the_package_folder_cannot_be_scanned(self):
        """審查 R2 阻擋 1：載入時掃程式指紋失敗（某支檔被鎖、剛好被刪）不能讓 import 失敗；這個行程改成不用快取。"""
        probe = (
            "import sys; from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "real = Path.stat\n"
            "def stat(p, *a, **kw):\n"
            "    if p.name == 'update.py':\n"
            "        raise PermissionError('locked by scanner')\n"
            "    return real(p, *a, **kw)\n"
            "Path.stat = stat\n"
            "from holdings import fundamentals as F\n"
            "Path.stat = real\n"
            "print('fp', F._FUND_CODE_FP)\n"
        )
        proc = subprocess.run([sys.executable, "-X", "utf8", "-c", probe, str(MCP_DIR)],
                              capture_output=True, text=True, encoding="utf-8", timeout=120, check=False)
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "fp None"), proc.stderr[-400:])
        expect, _ = self._run()
        for cf in self._cache_files():
            cf.unlink()
        with mock.patch.object(F, "_FUND_CODE_FP", None):
            for _ in range(2):
                out, n = self._run()
                self.assertEqual(n, 1, "沒有程式指紋時每次都重算")
                self.assertEqual(_dump(out), _dump(expect))
            self.assertEqual(self._cache_files(), [], "沒有程式指紋時不能存快取（鍵裡會少一個維度）")
        with mock.patch.object(F, "_fund_code_fingerprint", return_value=None):  # 指紋只有一個出口：換掉函式也一樣停用
            _, n = self._run()
            self.assertEqual((n, self._cache_files()), (1, []))

    def test_query_failure_on_the_extra_connection_falls_back_to_the_callers(self):
        """審查 R2 阻擋 2：另開的連線開得起來、查到一半才失敗，也要退回呼叫端連線，而且不存快取。"""
        expect, _ = self._run()
        for cf in self._cache_files():
            cf.unlink()
        real = F._compute_public_market_fundamentals
        seen: list[bool] = []

        def flaky(store):
            seen.append(store.readonly)
            if store.readonly:
                raise sqlite3.OperationalError("database is locked")
            return real(store)

        st = Store(self.db)  # 呼叫端是一般連線，另開的那條是唯讀，用這個分辨
        try:
            with mock.patch.object(F, "_compute_public_market_fundamentals", flaky):
                out = F.compute_market_fundamentals(st)
        finally:
            st.db.close()
        self.assertEqual(seen, [True, False])
        self.assertEqual(_dump(out), _dump(expect))
        self.assertEqual(self._cache_files(), [])

    def test_extra_connection_does_not_stall_a_reader_and_a_waiting_writer(self):
        """審查 R2 阻擋 2 的原始重現（不用 mock）：舊式日誌模式下，呼叫端握著沒讀完的游標、另一邊有寫入在等提交。

        另開的連線排不進去；它若照預設等 60 秒，讀的人等它、寫的人等讀的人，三方一起卡到逾時。"""
        con = sqlite3.connect(str(self.db))
        try:
            self.assertEqual(con.execute("PRAGMA journal_mode=delete").fetchone()[0], "delete")
        finally:
            con.close()
        with mock.patch.dict(os.environ, {"UANALYZE_DISABLE_DISK_CACHE": "1"}):
            expect, _ = self._run()
        reader = Store(self.db, readonly=True)
        cur = reader.db.execute("SELECT code FROM revenue")
        self.assertIsNotNone(cur.fetchone())
        started, wres = threading.Event(), {}

        def writer():
            w = sqlite3.connect(str(self.db), timeout=20.0)
            try:
                w.execute("BEGIN IMMEDIATE")
                w.execute("UPDATE names SET name = name || '改'")  # 內容要真的變，提交時才需要等讀鎖
                started.set()
                w.commit()  # 要等讀的人放掉讀鎖
                wres.update(ok=True, done_at=time.perf_counter())
            except sqlite3.Error as e:
                wres.update(ok=False, err=repr(e))
            finally:
                w.close()

        wt = threading.Thread(target=writer)
        wt.start()
        try:
            self.assertTrue(started.wait(10))
            time.sleep(0.3)  # 讓寫入方進到「等讀鎖放掉」的狀態，新的讀取從這時起排不進去
            t0 = time.perf_counter()
            out = F.compute_market_fundamentals(reader)
            t_end = time.perf_counter()
            took = t_end - t0
        finally:
            cur.close()
            reader.db.close()
            wt.join(30)
        self.assertEqual(_dump(out), _dump(expect), "呼叫端握著讀鎖，看到的是寫入前的內容")
        self.assertLess(took, 8.0, "不能為了另開連線等到鎖逾時")
        self.assertEqual(wres.get("ok"), True, wres)
        self.assertGreater(wres["done_at"], t_end, "這題要成立，寫入方必須真的被讀的人擋到算完之後")
        self.assertEqual(self._cache_files(), [], "沒用新連線算的結果不存快取")

    def test_relative_path_store_after_the_process_changes_directory(self):
        """審查 R2 阻擋 2：用相對路徑開檔後行程換了工作目錄，快取、指紋與另開的連線都要跟著「實際開著的那個檔」。"""
        expect, _ = self._run()
        a, b = self.td / "dir_a", self.td / "dir_b"
        a.mkdir()
        b.mkdir()
        shutil.copyfile(self.db, a / "market.db")
        sqlite3.connect(str(b / "market.db")).close()  # 另一個資料夾裡同名的空資料庫
        home = os.getcwd()
        try:
            os.chdir(a)
            st = Store("market.db")
            try:
                os.chdir(b)
                calls = []
                for _ in range(2):
                    with _CountCompute() as cnt:
                        out = F.compute_market_fundamentals(st)
                    self.assertEqual(_dump(out), _dump(expect))
                    calls.append(cnt.calls)
            finally:
                st.db.close()
        finally:
            os.chdir(home)
        self.assertEqual(calls, [1, 0])
        self.assertEqual(len(list((a / F.FUND_CACHE_DIRNAME).iterdir())), 1, "快取放在實際那個資料庫旁邊")
        self.assertFalse((b / F.FUND_CACHE_DIRNAME).exists(), "不能對另一個資料夾的同名檔建快取")


class TestRecentQuoteDatesProperty(unittest.TestCase):
    def test_tail_query_equals_full_scan_tail(self):
        """任意報價日集合（0～150 天、同日多檔、亂序寫入）：尾端查詢 == 全表去重排序後取最後 n 個。"""
        rnd = random.Random(20261209)
        for case in range(120):
            con = sqlite3.connect(":memory:")
            con.execute("CREATE TABLE market_quotes (code TEXT, date TEXT, close REAL, PRIMARY KEY (code, date))")
            if case % 2:
                con.execute("CREATE INDEX idx_market_quotes_date ON market_quotes(date)")
            n_days = rnd.choice([0, 1, 4, 5, 19, 20, 21, 59, 60, 61, rnd.randint(0, 150)])
            days = [f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}" for i in rnd.sample(range(336), n_days)]
            rows = [(f"{rnd.randint(1000, 1030)}", d, rnd.choice([0.0, 10.0])) for d in days for _ in range(rnd.randint(1, 3))]
            rnd.shuffle(rows)
            con.executemany("INSERT OR REPLACE INTO market_quotes VALUES (?,?,?)", rows)
            full = [r[0] for r in con.execute("SELECT DISTINCT date FROM market_quotes ORDER BY date")]
            for n in (1, 5, 20, F.RECENT_QUOTE_DAYS):
                self.assertEqual(F._recent_quote_dates(con, n), full[-n:], f"case={case} n={n} days={n_days}")
            self.assertEqual(F._recent_quote_dates(con), full[-60:])
            con.close()

    def test_prices_and_ret20_unchanged_when_history_is_short_or_long(self):
        """報價日天數跨過 5／20／60 這幾個門檻時，price／price_date／ret_20d 與「掃整張表」的舊寫法相同。"""
        def old_recent(db, n=F.RECENT_QUOTE_DAYS):
            return [r[0] for r in db.execute("SELECT DISTINCT date FROM market_quotes ORDER BY date")]

        for keep_days in (0, 1, 4, 5, 19, 20, 21, 59, 60, 61, 200):
            st = _build_golden_fixture_store()
            try:
                all_days = [r[0] for r in st.db.execute("SELECT DISTINCT date FROM market_quotes ORDER BY date")]
                if keep_days < len(all_days):
                    cutoff = all_days[-keep_days] if keep_days else "9999-12-31"
                    st.db.execute("DELETE FROM market_quotes WHERE date < ?", (cutoff,))
                    st.db.commit()
                new = F.compute_market_fundamentals(st)
                with mock.patch.object(F, "_recent_quote_dates", old_recent):
                    old = F.compute_market_fundamentals(st)
            finally:
                st.db.close()
            self.assertEqual(_dump(new), _dump(old), f"保留 {keep_days} 個報價日")


if __name__ == "__main__":
    unittest.main(verbosity=2)
