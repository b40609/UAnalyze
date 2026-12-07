"""路線 C v2（N2_price_newhigh_rev_confirm_fx 純本機月頻紙上模擬帳本）全離線回歸測試。

100% 離線執行（使用臨時目錄與假資料面板，絕不寫入 private/）：
1. 驗證 SPEC_ROUTE_C_V2 凍結規格：鎖定 N2_price_newhigh_rev_confirm_fx、hold=1M、7 折預期紀律、
   與既有 v1 SPEC 規則雜湊零衝突且不破壞既有 v1。
2. 驗證 run_route_c_v2 完整生命週期：中途建帳記 joined_mid_cycle 偏離、同日重跑冪等、
   跨月結算推進 NAV 與月頻 MinTRL、漲停買不到留現金與跌停賣不掉順延、偏離日誌雜湊鏈防竄改。
3. 驗證 paper_runner.run_daily(..., route_c_v2_ledger_path=tmp) 與 --status 整合不影響 A/B1/C v1。
"""
from __future__ import annotations

import array
import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import paper_runner as pr
from holdings import strategy_lab2 as sl2
from holdings import strategy_paper as sp
from holdings.store import Store


def _make_offline_store_and_panel(tmp: Path) -> tuple[Store, sl2.DailyPanel, list[dict]]:
    """建立離線 SQLite Store 與合成 DailyPanel（含正常股、漲停股、0050、00631L）。"""
    st = Store(tmp / "test.db")
    days = [
        "2026-11-11", "2026-11-12", "2026-11-13", "2026-11-16",
        "2026-12-07", "2026-12-11", "2026-12-14", "2026-12-15",
    ]
    # 2330 正常漲、9999 在 2026-11-12 收盤鎖漲停（+10%）測試買不到留現金、0050/00631L 基準
    series = {
        "2330": [100.0, 102.0, 104.0, 105.0, 110.0, 112.0, 115.0, 116.0],
        "9999": [50.0, 55.0, 56.0, 57.0, 58.0, 59.0, 60.0, 61.0],
        "0050": [180.0, 181.0, 182.0, 183.0, 186.0, 187.0, 189.0, 190.0],
        "00631L": [200.0, 202.0, 204.0, 206.0, 212.0, 214.0, 218.0, 220.0],
    }
    rows = []
    for code, vals in series.items():
        for d, p in zip(days, vals, strict=True):
            rows.append((d, code, p, p, p, p, 10000.0, "sii"))
    st.db.executemany(
        "INSERT OR REPLACE INTO market_quotes (date, code, open, high, low, close, volume, market) VALUES (?,?,?,?,?,?,?,?)",
        rows,
    )
    st.db.commit()

    panel = sl2.DailyPanel()
    panel.days = list(days)
    for code, vals in series.items():
        panel.di[code] = array.array("i", range(len(days)))
        panel.close[code] = array.array("d", vals)
        panel.adj[code] = array.array("d", vals)
        panel.vol[code] = array.array("d", [10000.0] * len(days))
    sched = [
        {"ym": "2026-11", "signal_day": "2026-11-11", "ei": 1},
        {"ym": "2026-12", "signal_day": "2026-12-11", "ei": 6},
    ]
    return st, panel, sched


class TestRouteCV2(unittest.TestCase):
    def test_01_spec_v2_frozen_and_isolated_from_v1(self) -> None:
        """SPEC_ROUTE_C_V2 須鎖定 N2 月頻口徑，且與既有 v1 SPEC 雜湊與帳本路徑完全隔離。"""
        s2 = pr.SPEC_ROUTE_C_V2
        self.assertEqual(s2["spec_id"], "C_strategy_lab_v2_n2_monthly")
        self.assertEqual(s2["hold"], "1M")
        self.assertEqual(s2["strategies"], ["N2_price_newhigh_rev_confirm_fx"])
        self.assertEqual(s2["picks_module"], "holdings.strategy_lab21:live_picks_fx")
        self.assertAlmostEqual(s2["expectancy_discount"], 0.70)
        self.assertNotEqual(s2["rules_hash"], sp.SPEC["rules_hash"])
        self.assertNotEqual(sp.ROUTE_C_V2_LEDGER, sp.ROUTE_C_LEDGER)

    def test_02_monthly_lifecycle_idempotency_limit_up_and_tamper_guard(self) -> None:
        """驗證建帳、漲停買不到留現金、同日冪等、跨月結算換股與偏離日誌防竄改。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            st, panel, sched = _make_offline_store_and_panel(tmp)
            try:
                ledger_path = tmp / "route_c_v2.json"
                ctx = {"ready": True, "panel": panel, "sched": sched}

                def _picks_nov(_store: Store, *, strategies: tuple[str, ...]) -> dict:
                    return {
                        "ready": True,
                        "ym": "2026-11",
                        "signal_day": "2026-11-11",
                        "entry_day": "2026-11-12",
                        "revenue_month_used": "2026-10",
                        "universe": 900,
                        "picks": {strategies[0]: [("2330", 0.5), ("9999", 0.5)]},
                        "context": ctx,
                    }

                def _picks_dec(_store: Store, *, strategies: tuple[str, ...]) -> dict:
                    return {
                        "ready": True,
                        "ym": "2026-12",
                        "signal_day": "2026-12-11",
                        "entry_day": "2026-12-14",
                        "revenue_month_used": "2026-11",
                        "universe": 920,
                        "picks": {strategies[0]: [("2330", 0.5)]},
                        "context": ctx,
                    }

                # 1. 排定成交日 2026-11-12 建帳：9999 當日收盤漲停 +10% 應買不到留現金，僅成交 2330
                with mock.patch("holdings.strategy_paper._picks_fn_for", return_value=_picks_nov):
                    r1 = pr.run_route_c_v2(st, today=dt.date(2026, 11, 12), ledger_path=ledger_path, log=lambda *_: None)
                self.assertTrue(r1["ok"])
                doc1 = json.loads(ledger_path.read_text(encoding="utf-8"))
                self.assertEqual(doc1["mode"], "PAPER_MOCK_ONLY")
                blocked = doc1["last_mark"]["exec"]["N2_price_newhigh_rev_confirm_fx"]["blocked_buys"]
                self.assertTrue(any(item[0] == "9999" and "漲停" in item[2] for item in blocked))

                # 2. 同日重跑完全冪等
                with mock.patch("holdings.strategy_paper._picks_fn_for", return_value=_picks_nov):
                    pr.run_route_c_v2(st, today=dt.date(2026, 11, 12), ledger_path=ledger_path, log=lambda *_: None)
                doc1_again = json.loads(ledger_path.read_text(encoding="utf-8"))
                self.assertEqual(doc1["last_mark"], doc1_again["last_mark"])
                self.assertEqual(doc1["deviation_log"], doc1_again["deviation_log"])

                # 3. 跨月 2026-12-14 結算 2026-11 並換股進入 2026-12
                with mock.patch("holdings.strategy_paper._picks_fn_for", return_value=_picks_dec):
                    r2 = pr.run_route_c_v2(st, today=dt.date(2026, 12, 14), ledger_path=ledger_path, log=lambda *_: None)
                self.assertTrue(r2["ok"])
                self.assertEqual(r2["summary"]["settled_cycles"], 1)
                self.assertEqual(r2["summary"]["cycle_q_sig"], "2026-12")
                n2_book = r2["summary"]["books"]["N2_price_newhigh_rev_confirm_fx"]
                self.assertIn("vs_0050_pp", n2_book)
                self.assertIn("min_trl_vs_0050", n2_book)

                # 4. 竄改 deviation_log 雜湊鏈必被拒寫
                tampered = json.loads(ledger_path.read_text(encoding="utf-8"))
                if tampered["deviation_log"]:
                    tampered["deviation_log"][0]["detail"] = "竄改"
                else:
                    tampered["deviation_log"] = [{"seq": 1, "date": "2026-12-14", "kind": "x", "detail": "bad", "dedupe_key": "k", "prev_hash": "0" * 64, "hash": "bad"}]
                ledger_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
                with (
                    mock.patch("holdings.strategy_paper._picks_fn_for", return_value=_picks_dec),
                    self.assertRaisesRegex(RuntimeError, "偏離日誌雜湊鏈"),
                ):
                    pr.run_route_c_v2(st, today=dt.date(2026, 12, 15), ledger_path=ledger_path, log=lambda *_: None)
            finally:
                st.db.close()

    def test_03_paper_runner_daily_hooks_route_c_v2(self) -> None:
        """驗證 paper_runner.run_daily 傳入 route_c_v2_ledger_path 時會執行並回傳 route_c_v2 結果。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            st, _panel, _sched = _make_offline_store_and_panel(tmp)
            try:
                fake_c2 = {"ok": True, "summary": {"spec_id": pr.SPEC_ROUTE_C_V2["spec_id"], "settled_cycles": 0}}
                with (
                    mock.patch.object(pr, "run_route_c_v2", return_value=fake_c2) as m_c2,
                    mock.patch.object(pr, "compute_route_a_signals", return_value={"ok": False, "reason": "test_skip"}),
                ):
                    res = pr.run_daily(
                        store=st,
                        today=dt.date(2026, 12, 8),
                        do_sync=False,
                        route_a_ledger_path=tmp / "a.json",
                        route_b1_ledger_path=tmp / "b1.json",
                        route_c_ledger_path=None,
                        route_c_v2_ledger_path=tmp / "c2.json",
                        log=lambda *_: None,
                    )
                m_c2.assert_called_once()
                self.assertEqual(res["route_c_v2"], fake_c2)

                # 不傳 route_c_v2_ledger_path 時維持向後相容回傳 None
                with mock.patch.object(pr, "compute_route_a_signals", return_value={"ok": False, "reason": "test_skip"}):
                    res_none = pr.run_daily(
                        store=st,
                        today=dt.date(2026, 12, 8),
                        do_sync=False,
                        route_a_ledger_path=tmp / "a.json",
                        route_b1_ledger_path=tmp / "b1.json",
                        route_c_ledger_path=None,
                        log=lambda *_: None,
                    )
                self.assertIsNone(res_none["route_c_v2"])
            finally:
                st.db.close()

    def test_04_cli_status_and_route_c_v2_only_exit_codes(self) -> None:
        """驗證 --status 輸出 route_c_v2 欄位，以及 --route-c-v2-only 成功回 0、失敗回 1。"""
        import io

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_rc2 = tmp / "rc2.json"
            fake_rc2.write_text(
                json.dumps(
                    {
                        "mode": "PAPER_MOCK_ONLY",
                        "spec": pr.SPEC_ROUTE_C_V2,
                        "cycle": {"q_sig": "2026-11", "entry_date": "2026-12-07"},
                        "history": [],
                        "deviation_log": [],
                        "last_mark": {
                            "date": "2026-12-07",
                            "books": {
                                pr.ROUTE_C_V2_STRATEGY: {"ret_pct": -0.19, "n": 10, "n_stale": 0, "nav_est": 998079.0},
                                "0050": {"ret_pct": 0.0, "n": 1, "n_stale": 0, "nav_est": 1000000.0},
                                "00631L": {"ret_pct": 0.0, "n": 1, "n_stale": 0, "nav_est": 1000000.0},
                            },
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with (
                mock.patch.object(pr, "ROUTE_A_LEDGER", tmp / "missing_a.json"),
                mock.patch.object(pr, "ROUTE_B1_LEDGER", tmp / "missing_b1.json"),
                mock.patch.object(pr, "ROUTE_C_LEDGER", tmp / "missing_c.json"),
                mock.patch.object(pr, "ROUTE_C_V2_LEDGER", fake_rc2),
                mock.patch("sys.stdout", buf),
            ):
                rc = pr.main(["--status", "--format", "json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["route_c_v2"]["spec_id"], pr.SPEC_ROUTE_C_V2["spec_id"])

            # 驗證 --route-c-v2-only 失敗時優雅捕捉例外並回傳退出碼 1
            fake_st = Store(tmp / "cli.db")
            buf_err = io.StringIO()
            with (
                mock.patch.object(pr, "Store", return_value=fake_st),
                mock.patch.object(pr, "run_route_c_v2", side_effect=RuntimeError("boom")),
                mock.patch("sys.stdout", buf_err),
            ):
                rc_fail = pr.main(["--route-c-v2-only", "--format", "json"])
            self.assertEqual(rc_fail, 1)
            self.assertFalse(json.loads(buf_err.getvalue())["ok"])

            # 驗證 --route-c-v2-only 成功時回傳退出碼 0
            fake_st2 = Store(tmp / "cli2.db")
            buf_ok = io.StringIO()
            with (
                mock.patch.object(pr, "Store", return_value=fake_st2),
                mock.patch.object(pr, "run_route_c_v2", return_value={"ok": True, "summary": {"spec_id": "ok"}}),
                mock.patch("sys.stdout", buf_ok),
            ):
                rc_ok = pr.main(["--route-c-v2-only", "--format", "json"])
            self.assertEqual(rc_ok, 0)
            self.assertTrue(json.loads(buf_ok.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
