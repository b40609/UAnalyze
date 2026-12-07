"""美股雙引擎三軌本地紙上模擬追蹤調度器（holdings.us_paper_runner）離線測試（100% 離線，零觸碰 private/ 與台股 market.db）。

驗證項目：
1. 首次建帳零 T+0 收盤偷價（100% 現金建帳並掛出次一交易日開盤待執行模擬單）＋ 同日重跑完全冪等（檔案雜湊零變動）。
2. T+1 還原開盤兩段結算、摩擦成本扣除、閒置現金短債息、跨多日逐日 catch-up 推進與滿 21 交易日月頻自動輪動、現金恆 >= 0。
3. 日常同步（do_sync=True）僅透過免金鑰 Yahoo 請求現行在榜成分股與 SPY/QQQ，零請求已剔除股、零消耗 Tiingo 配額；AST 驗證零耦合台股 market.db 模組。
4. 偏離日誌 SHA-256 雜湊鏈防竄改、連續缺價逾 10 交易日終端折價結清，以及台灣投顧法合規零禁語、零討好語與零 LaTeX 語法。
"""
from __future__ import annotations

import ast
import datetime as dt
import hashlib
import io
import json
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import debate
from holdings import us_paper_runner as upr
from holdings import us_universe as uu


def _make_trading_dates(start_iso: str, count: int) -> list[str]:
    cur = dt.date.fromisoformat(start_iso)
    out: list[str] = []
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += dt.timedelta(days=1)
    return out


def _seed_synthetic_us_db(db_path: Path, dates: list[str]) -> None:
    conn = uu.connect(db_path)
    try:
        active_syms = [f"ACT{k:02d}" for k in range(12)]
        uu.store_index(
            conn,
            "NDX",
            [
                (dates[0], [*active_syms, "OLDX"], None, "src1", "2026-12-08T00:00:00"),
                (dates[200], active_syms, None, "src2", "2026-12-08T00:00:00"),
            ],
        )
        uu.store_index(
            conn,
            "SOX",
            [(dates[0], active_syms[:4], None, "src_sox", "2026-12-08T00:00:00")],
        )

        # SPY / QQQ 穩健上升趨勢（通過 SMA200 與 Carver 正向預測）
        for i, d in enumerate(dates):
            spy_px = 300.0 * (1.0006 ** i)
            qqq_px = 350.0 * (1.0008 ** i)
            conn.execute(
                "INSERT INTO us_prices VALUES (?,?,?,?,?,?,?,?,?,?,'yahoo','SPY','2026-12-08T00:00:00')",
                ("SPY", d, spy_px * 0.999, spy_px * 1.005, spy_px * 0.995, spy_px, spy_px, 1_000_000.0, 0.0, 1.0),
            )
            conn.execute(
                "INSERT INTO us_prices VALUES (?,?,?,?,?,?,?,?,?,?,'yahoo','QQQ','2026-12-08T00:00:00')",
                ("QQQ", d, qqq_px * 0.999, qqq_px * 1.006, qqq_px * 0.994, qqq_px, qqq_px, 1_000_000.0, 0.0, 1.0),
            )

        # 12 檔在榜個股皆處於 Stage 2 多頭排列；其中 ACT11 於 index 282 後模擬長期停牌斷價以測試逾 10 日保護
        for k, sym in enumerate(active_syms):
            max_idx = min(283, len(dates)) if sym == "ACT11" else len(dates)
            daily_g = 0.0009 + k * 0.00006
            for i in range(max_idx):
                px = 50.0 * ((1.0 + daily_g) ** i)
                conn.execute(
                    "INSERT INTO us_prices VALUES (?,?,?,?,?,?,?,?,?,?,'yahoo',?,'2026-12-08T00:00:00')",
                    (sym, dates[i], px * 0.998, px * 1.008, px * 0.992, px, px, 500_000.0, 0.0, 1.0, sym),
                )
        conn.commit()
    finally:
        conn.close()


class TestUsPaperRunner(unittest.TestCase):
    def test_01_ast_isolation_from_tw_market_db(self) -> None:
        """美股紙上帳本必須與台股 market.db 與台股每日排程完全物理隔離。"""
        src_path = HERE / "holdings" / "us_paper_runner.py"
        text = src_path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename="us_paper_runner.py")
        forbidden = {"store", "sources", "paper_runner", "strategy_paper", "strategy_lab", "strategy_lab2", "strategy_lab21", "strategy_lab3"}
        imported_leaves: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    imported_leaves.add(a.name.split(".")[-1])
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imported_leaves.add(node.module.split(".")[-1])
                for a in node.names:
                    imported_leaves.add(a.name)
        self.assertEqual(imported_leaves & forbidden, set(), f"不應耦合台股模組：{imported_leaves & forbidden}")

        ps1_text = (HERE / "holdings" / "run_us_paper_daily.ps1").read_text(encoding="utf-8")
        self.assertIn("holdings.us_paper_runner", ps1_text)
        self.assertNotIn("share.py", ps1_text)
        self.assertNotIn("notify", ps1_text)

    def test_02_init_idempotency_t1_open_catchup_and_21d_rebalance(self) -> None:
        """驗證建帳零 T+0 偷價、同日重跑冪等、T+1 開盤成交、跨 25 日逐日補跑、月頻輪動與停牌逾 10 日結清。"""
        dates = _make_trading_dates("2024-01-02", 310)
        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "us_test.db"
            ledger_p = Path(td) / "us_ledger.json"
            _seed_synthetic_us_db(db_p, dates)

            d0 = dates[280]
            r0 = upr.run_us_daily(db_path=db_p, ledger_path=ledger_p, do_sync=False, as_of_date=d0, log=lambda *_a: None)
            self.assertTrue(r0["ok"])
            self.assertTrue(r0["initialized"])
            self.assertTrue(ledger_p.exists())
            sha_before = hashlib.sha256(ledger_p.read_bytes()).hexdigest()

            # 建帳當日收盤三軌皆為 100,000 USD 現金、0 持股，且已掛出 pending_order 待 T+1 開盤執行
            tracks0 = r0["summary"]["tracks"]
            for tid in (upr.TRACK_DEFENSIVE, upr.TRACK_OFFENSIVE_FIP, upr.TRACK_OFFENSIVE_RS):
                self.assertEqual(tracks0[tid]["nav_usd"], 100000.0)
                self.assertEqual(tracks0[tid]["holding_count"], 0)
                self.assertIsNotNone(tracks0[tid]["pending_order"])
            self.assertEqual(len(tracks0[upr.TRACK_OFFENSIVE_FIP]["pending_order"]["targets"]), 10)
            self.assertEqual(len(tracks0[upr.TRACK_OFFENSIVE_RS]["pending_order"]["targets"]), 10)

            # 同日重跑完全冪等
            r0_again = upr.run_us_daily(db_path=db_p, ledger_path=ledger_p, do_sync=False, as_of_date=d0, log=lambda *_a: None)
            self.assertTrue(r0_again["ok"])
            self.assertTrue(r0_again["idempotent_noop"])
            self.assertEqual(r0_again["days_advanced"], 0)
            self.assertEqual(hashlib.sha256(ledger_p.read_bytes()).hexdigest(), sha_before)

            # 推進 1 日至 d1：pending_order 於 d1 開盤模擬成交，扣除單邊摩擦成本且現金 >= 0
            d1 = dates[281]
            r1 = upr.run_us_daily(db_path=db_p, ledger_path=ledger_p, do_sync=False, as_of_date=d1, log=lambda *_a: None)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["days_advanced"], 1)
            raw_ledger_1 = json.loads(ledger_p.read_text(encoding="utf-8"))
            for tid, tr in raw_ledger_1["tracks"].items():
                self.assertGreaterEqual(tr["cash_usd"], 0.0, f"{tid} 現金不得為負")
                self.assertGreater(tr["total_fees_usd"], 0.0, f"{tid} T+1 開盤建倉應計入摩擦成本")
                self.assertEqual(len(tr["history"]), 2)
            self.assertEqual(len(raw_ledger_1["tracks"][upr.TRACK_OFFENSIVE_FIP]["positions"]), 10)

            # 一次跨多日推進至 dates[305]（共推進 24 個交易日，涵蓋 ACT11 連續缺價 > 10 日結清 ＋ 第 21 日月頻換股 ＋ 第 22 日開盤成交）
            d_end = dates[305]
            r_end = upr.run_us_daily(db_path=db_p, ledger_path=ledger_p, do_sync=False, as_of_date=d_end, log=lambda *_a: None)
            self.assertTrue(r_end["ok"])
            self.assertEqual(r_end["days_advanced"], 24)
            raw_end = json.loads(ledger_p.read_text(encoding="utf-8"))
            self.assertTrue(upr.verify_deviation_chain(raw_end))
            # ACT11 已於缺價逾 10 交易日後結清並記入偏離日誌，最新持股中不應再有 ACT11
            self.assertTrue(any(e["kind"] == "stale_delist_liquidation" for e in raw_end["deviation_log"]))
            for tid in (upr.TRACK_OFFENSIVE_FIP, upr.TRACK_OFFENSIVE_RS):
                tr = raw_end["tracks"][tid]
                self.assertNotIn("ACT11", tr["positions"])
                self.assertGreaterEqual(len(tr["trades"]), 2, f"{tid} 應已完成初始建倉與滿 21 日月頻換股兩次模擬成交")
                self.assertGreaterEqual(tr["cash_usd"], 0.0)
                self.assertEqual(len(tr["history"]), 26)

            # 驗證偏離日誌防竄改：手動破壞 entry_hash 後推進應立即拒絕
            tampered = json.loads(ledger_p.read_text(encoding="utf-8"))
            tampered["deviation_log"][0]["detail"] = "tampered"
            ledger_p.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ValueError):
                upr.run_us_daily(db_path=db_p, ledger_path=ledger_p, do_sync=False, as_of_date=dates[306], log=lambda *_a: None)

    def test_03_daily_sync_active_only_zero_tiingo_and_compliance_scan(self) -> None:
        """日常同步僅查現行在榜股與 SPY/QQQ（零查已剔除股與 Tiingo），且 CLI 輸出通過台灣投顧法禁語與零 LaTeX 檢核。"""
        dates = _make_trading_dates("2024-01-02", 270)
        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "sync_us.db"
            ledger_p = Path(td) / "sync_ledger.json"
            _seed_synthetic_us_db(db_p, dates)

            seen_urls: list[str] = []

            class FakeYahooHttp:
                def fetch(self, url, data=None, ttl=None, *, force_refresh=False, store_cache=True, headers=None):
                    seen_urls.append(url)
                    ts = [int(dt.datetime.fromisoformat(dates[-1] + "T14:30:00+00:00").timestamp())]
                    body = json.dumps(
                        {
                            "chart": {
                                "result": [
                                    {
                                        "meta": {"gmtoffset": -18000},
                                        "timestamp": ts,
                                        "indicators": {
                                            "quote": [{"open": [500.0], "high": [505.0], "low": [498.0], "close": [502.0], "volume": [1000.0]}],
                                            "adjclose": [{"adjclose": [502.0]}],
                                        },
                                    }
                                ]
                            }
                        }
                    ).encode("utf-8")
                    return body, {"url": url, "fetched_at": "2026-12-08T06:30:00", "from_cache": False}

            res = upr.run_us_daily(
                db_path=db_p,
                ledger_path=ledger_p,
                http=FakeYahooHttp(),  # type: ignore[arg-type]
                do_sync=True,
                log=lambda *_a: None,
            )
            self.assertTrue(res["ok"])
            self.assertTrue(all("query1.finance.yahoo.com" in u for u in seen_urls))
            self.assertFalse(any("tiingo.com" in u for u in seen_urls))
            self.assertFalse(any("/OLDX?" in u for u in seen_urls), "日常增量不得去抓早已退出指數之舊股 OLDX")

            # 驗證 CLI --status 與 --status --json 及合規零禁語、零 LaTeX
            buf_txt = io.StringIO()
            with redirect_stdout(buf_txt):
                self.assertEqual(upr.main(["--status", "--ledger", str(ledger_p)]), 0)
            txt_out = buf_txt.getvalue()

            buf_js = io.StringIO()
            with redirect_stdout(buf_js):
                self.assertEqual(upr.main(["--status", "--json", "--ledger", str(ledger_p)]), 0)
            js_out = buf_js.getvalue()
            parsed_js = json.loads(js_out)
            self.assertEqual(parsed_js["mode"], "PAPER_MOCK_ONLY")

            combined_text = txt_out + "\n" + js_out + "\n" + ledger_p.read_text(encoding="utf-8")
            norm = debate.normalize_for_compliance(combined_text)
            for phrase in (*debate.BANNED_PHRASES, *debate.SYCOPHANCY_PHRASES):
                norm_p = debate.normalize_for_compliance(phrase)
                self.assertNotIn(norm_p, norm, f"輸出誤觸禁用詞：{phrase}")
            self.assertIsNone(re.search(r"\$[^$\n]+\$|\\\(|\\\[|\\frac\b|\\times\b", combined_text), "輸出不得含 LaTeX 數學語法")

    def test_04_split_and_dividend_full_rebase_scale_invariance(self) -> None:
        """R1 跨家審查回歸測試：拆股（10:1 / 1:5）與除息導致 Yahoo 整段重刷 adj_close 後，三軌 NAV 與 SPY/QQQ 基準報酬 100% 尺度不變。"""
        dates = _make_trading_dates("2024-01-02", 300)
        with tempfile.TemporaryDirectory() as td:
            db_ctrl = Path(td) / "ctrl.db"
            db_reb = Path(td) / "rebased.db"
            led_ctrl = Path(td) / "ctrl_ledger.json"
            led_reb = Path(td) / "reb_ledger.json"
            _seed_synthetic_us_db(db_ctrl, dates)
            _seed_synthetic_us_db(db_reb, dates)

            # 1) 兩組皆於 dates[270] 建帳並推進至 dates[275]（三軌皆已持有實際部位）
            for db_p, led_p in ((db_ctrl, led_ctrl), (db_reb, led_reb)):
                upr.run_us_daily(db_path=db_p, ledger_path=led_p, do_sync=False, as_of_date=dates[270], log=lambda *_a: None)
                upr.run_us_daily(db_path=db_p, ledger_path=led_p, do_sync=False, as_of_date=dates[275], log=lambda *_a: None)

            # 2) 於實驗組模擬 Yahoo 整段重刷：ACT02 10:1 拆股（÷10）、ACT05 1:5 反拆（×5）、SPY 2% 除息（×0.98）、QQQ 1.5% 除息（×0.985）
            conn = uu.connect(db_reb)
            try:
                for sym, factor in (("ACT02", 0.1), ("ACT05", 5.0), ("SPY", 0.98), ("QQQ", 0.985)):
                    conn.execute(
                        "UPDATE us_prices SET open=open*?, high=high*?, low=low*?, close=close*?, adj_close=adj_close*? WHERE symbol=?",
                        (factor, factor, factor, factor, factor, sym),
                    )
                conn.commit()
            finally:
                conn.close()

            # 3) 繼續推進非調倉日（dates[276]）並跨過月頻調倉成交日（dates[293]），驗證兩組完全一致
            for step_d in (dates[276], dates[293]):
                r_ctrl = upr.run_us_daily(db_path=db_ctrl, ledger_path=led_ctrl, do_sync=False, as_of_date=step_d, log=lambda *_a: None)
                r_reb = upr.run_us_daily(db_path=db_reb, ledger_path=led_reb, do_sync=False, as_of_date=step_d, log=lambda *_a: None)
                self.assertTrue(r_ctrl["ok"] and r_reb["ok"])
                for tid in (upr.TRACK_DEFENSIVE, upr.TRACK_OFFENSIVE_FIP, upr.TRACK_OFFENSIVE_RS):
                    tc = r_ctrl["summary"]["tracks"][tid]
                    tr = r_reb["summary"]["tracks"][tid]
                    self.assertAlmostEqual(tr["nav_usd"], tc["nav_usd"], places=2, msg=f"{tid}@{step_d} 拆股除息重刷後 NAV 失真")
                    self.assertAlmostEqual(tr["ret_pct"], tc["ret_pct"], places=2)
                    self.assertAlmostEqual(tr["bm_spy_ret_pct"], tc["bm_spy_ret_pct"], places=2)
                    self.assertAlmostEqual(tr["bm_qqq_ret_pct"], tc["bm_qqq_ret_pct"], places=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
