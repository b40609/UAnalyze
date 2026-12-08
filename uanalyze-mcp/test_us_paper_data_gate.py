"""美股三軌紙上帳本：資料就緒閘門與補跑確定性的回歸測試（100% 離線，只寫暫存目錄，不碰 private/）。

對應 2026-12-08 風險清單（狀態 repo UAnalyze/reports/2026-12-08-錢路徑不變量測試-fable.md）：
- 第 1 條：Yahoo 同步只成功一半時帳本照樣往前記，掛單標的缺開盤報價就整期留現金。
- 第 6 條：一次補跑多日、逐日跑、資料逐日到貨三種走法，帳本必須逐位元相同（閘門「先不記、之後補跑」的安全前提）。
- 第 8 條：帳本檔寫到一半被中止時，原檔必須完整。

預期值的來源都不是照抄正式公式：
- 變形關係：出過狀況再補齊的帳本 = 從頭資料齊全的帳本；一次補跑 = 逐日跑；閘門放行後 = 沒有閘門的原行為。
- 手算：同步請求順序是 QQQ、SPY、ACT00～ACT11，第 9 次起限流，所以缺的是 ACT06～ACT11。
只在網路邊界造假（假的 Yahoo 回應）；同步、閘門、記帳全走正式程式。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import us_paper_runner as upr
from holdings import us_universe as uu
from test_us_paper_runner import _make_trading_dates, _seed_synthetic_us_db

N_DAYS = 302
RS, FIP = upr.TRACK_OFFENSIVE_RS, upr.TRACK_OFFENSIVE_FIP


class _YahooFeed:
    """假 Yahoo 行情源：upto 是「今天資料到哪一天」；fail_after 是當次同步成功幾個請求後開始失敗
    （預設回 429 限流；net_down 為真時改成連線中斷）；late 是「這個代號這一天的資料還沒出來」的（代號, 日期）集合。"""

    def __init__(self, truth: dict[str, list[tuple]]) -> None:
        self.truth = truth
        self.upto = ""
        self.fail_after: int | None = None
        self.net_down = False
        self.late: set[tuple[str, str]] = set()
        self.n = 0

    def fetch(self, url, data=None, ttl=None, *, force_refresh=False, store_cache=True, headers=None):
        self.n += 1
        if self.fail_after is not None and self.n > self.fail_after:
            if self.net_down:
                raise urllib.error.URLError("connection reset by peer")
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", hdrs=None, fp=None)
        m = re.search(r"/chart/([^?]+)\?", url)
        assert m, url
        sym = m.group(1)
        rows = [r for r in self.truth.get(sym, []) if r[0] <= self.upto and (sym, r[0]) not in self.late]
        body = {
            "chart": {
                "result": [
                    {
                        "meta": {"gmtoffset": -18000},
                        "timestamp": [int(dt.datetime.fromisoformat(r[0] + "T14:30:00+00:00").timestamp()) for r in rows],
                        "indicators": {
                            "quote": [
                                {
                                    "open": [r[1] for r in rows],
                                    "high": [r[2] for r in rows],
                                    "low": [r[3] for r in rows],
                                    "close": [r[4] for r in rows],
                                    "volume": [r[6] for r in rows],
                                }
                            ],
                            "adjclose": [{"adjclose": [r[5] for r in rows]}],
                        },
                    }
                ]
            }
        }
        return json.dumps(body).encode("utf-8"), {"url": url, "fetched_at": "2020-01-01T00:00:00", "from_cache": False}


class _World:
    """一份完整的合成行情（真相）加上數個「只有到起算日」的資料庫副本；之後的資料由假 Yahoo 或測試逐日送進去。"""

    def __init__(self, td: Path, start_idx: int) -> None:
        self.td = td
        self.dates = _make_trading_dates("2024-01-02", N_DAYS)
        self.start = self.dates[start_idx]
        self.full = td / "truth.db"
        _seed_synthetic_us_db(self.full, self.dates)
        conn = uu.connect(self.full)
        try:
            self.truth: dict[str, list[tuple]] = {}
            for sym, d, o, h, lo, c, a, v in conn.execute(
                "SELECT symbol, d, open, high, low, close, adj_close, volume FROM us_prices ORDER BY symbol, d"
            ):
                self.truth.setdefault(sym, []).append((d, o, h, lo, c, a, v))
        finally:
            conn.close()

    def new_db(self, name: str) -> Path:
        db = self.td / f"{name}.db"
        shutil.copy(self.full, db)
        conn = uu.connect(db)
        try:
            conn.execute("CREATE TABLE later_rows AS SELECT * FROM us_prices WHERE d > ?", (self.start,))
            conn.execute("DELETE FROM us_prices WHERE d > ?", (self.start,))
            conn.commit()
        finally:
            conn.close()
        return db

    def feed(self) -> _YahooFeed:
        return _YahooFeed(self.truth)


def _run(db: Path, ledger: Path, feed: _YahooFeed, upto: str, *, fail_after: int | None = None, net_down: bool = False,
         today: dt.date | None = None, logs: list[str] | None = None) -> dict:
    """模擬一次排程：資料到 upto 那一天，排程在隔天早上跑。"""
    feed.upto, feed.fail_after, feed.net_down, feed.n = upto, fail_after, net_down, 0
    sink = logs if logs is not None else []
    return upr.run_us_daily(
        db_path=db, ledger_path=ledger, http=feed, do_sync=True,  # type: ignore[arg-type]
        today=today or (dt.date.fromisoformat(upto) + dt.timedelta(days=1)),
        log=lambda *a: sink.append(" ".join(str(x) for x in a)),
    )


def _kinds(ledger_path: Path) -> list[str]:
    return [e["kind"] for e in json.loads(ledger_path.read_text(encoding="utf-8"))["deviation_log"]]


class TestUsPaperDataGate(unittest.TestCase):
    def setUp(self) -> None:
        quiet = mock.patch.object(uu, "_log", lambda *_a, **_k: None)   # 只關掉同步的進度列印，不影響任何計算
        quiet.start()
        self.addCleanup(quiet.stop)

    def test_a_partial_sync_on_fill_day_waits_then_equals_complete_run(self) -> None:
        """成交日同步到一半連線中斷、重跑又被限流：當天帳本一個位元都不動；隔天補齊後，整本帳本檔與「資料一直齊全」的對照組逐位元相同。"""
        with tempfile.TemporaryDirectory() as td:
            w = _World(Path(td), start_idx=270)
            d0, d1, d2, d3 = w.dates[270:274]
            db_c, db_e, db_n = w.new_db("ctrl"), w.new_db("exp"), w.new_db("nogate")
            led_c, led_e, led_n = (Path(td) / f"{k}_ledger.json" for k in ("ctrl", "exp", "nogate"))
            feed_c, feed_e, feed_n = w.feed(), w.feed(), w.feed()

            # 第 0 天：三組都在資料齊全時建帳，掛出 10 檔待次日開盤的模擬單
            for db, led, feed in ((db_c, led_c, feed_c), (db_e, led_e, feed_e), (db_n, led_n, feed_n)):
                r0 = _run(db, led, feed, d0)
                self.assertTrue(r0["ok"] and r0["initialized"] and r0["data_wait"] is None)
            self.assertEqual(led_e.read_bytes(), led_c.read_bytes())
            base_bytes = led_e.read_bytes()
            pend = json.loads(base_bytes)["tracks"][RS]["pending_order"]["targets"]
            self.assertEqual(sorted(pend), [f"ACT{k:02d}" for k in range(2, 12)])

            # 第 1 天（成交日）：對照組同步完整；實驗組同一個排程日跑兩次，第 9 個請求起先是連線中斷、重跑時被限流
            self.assertEqual(_run(db_c, led_c, feed_c, d1)["days_advanced"], 1)
            r1n = _run(db_e, led_e, feed_e, d1, fail_after=8, net_down=True)
            self.assertIn("URLError", r1n["sync_error"])
            self.assertEqual(r1n["days_advanced"], 0)
            self.assertEqual(r1n["data_wait"]["symbols"], [f"ACT{k:02d}" for k in range(6, 12)])
            self.assertEqual(led_e.read_bytes(), base_bytes, "同步中斷的那次，帳本檔不得有任何變動")
            logs: list[str] = []
            r1 = _run(db_e, led_e, feed_e, d1, fail_after=8, logs=logs)
            self.assertTrue(r1["ok"])
            self.assertIsNone(r1["sync_error"])
            self.assertTrue(r1["sync"]["rate_limited"])
            self.assertEqual(r1["days_advanced"], 0)
            self.assertEqual(len(r1["data_wait"]["run_days"]), 1)
            self.assertEqual(r1["data_wait"]["blocked_date"], d1)
            self.assertEqual(r1["data_wait"]["symbols"], [f"ACT{k:02d}" for k in range(6, 12)])
            self.assertEqual(led_e.read_bytes(), base_bytes, "資料沒到齊的那天，帳本檔不得有任何變動")
            self.assertTrue(upr.data_wait_path(led_e).exists())
            self.assertTrue(any("資料未到齊" in ln and "限流" in ln for ln in logs), logs)
            self.assertEqual(list(Path(td).glob("*.tmp")), [], "原子寫入不得留下暫存檔")

            # 第 2、3 天：實驗組資料補齊，一次補記兩天；之後整本帳本檔與對照組逐位元相同
            self.assertEqual(_run(db_c, led_c, feed_c, d2)["days_advanced"], 1)
            r2 = _run(db_e, led_e, feed_e, d2)
            self.assertIsNone(r2["data_wait"])
            self.assertEqual(r2["days_advanced"], 2)
            self.assertEqual(led_e.read_bytes(), led_c.read_bytes())
            self.assertFalse(upr.data_wait_path(led_e).exists())
            _run(db_c, led_c, feed_c, d3)
            _run(db_e, led_e, feed_e, d3)
            self.assertEqual(led_e.read_bytes(), led_c.read_bytes())
            end_e = json.loads(led_e.read_text(encoding="utf-8"))
            self.assertNotIn("missing_entry_price", _kinds(led_e))
            self.assertEqual(len(end_e["tracks"][RS]["positions"]), 10)
            self.assertEqual(len(end_e["tracks"][FIP]["positions"]), 10)

            # 反向對照：同一個情境把等待上限設成 0（等於沒有閘門），帳本就會歪掉，證明這個情境真的咬得到問題
            with mock.patch.object(upr, "MAX_DATA_WAIT_RUNS", 0):
                _run(db_n, led_n, feed_n, d1, fail_after=8)
                _run(db_n, led_n, feed_n, d2)
                _run(db_n, led_n, feed_n, d3)
            end_n = json.loads(led_n.read_text(encoding="utf-8"))
            self.assertIn("missing_entry_price", _kinds(led_n))
            self.assertEqual(sorted(end_n["tracks"][RS]["positions"]), ["ACT02", "ACT03", "ACT04", "ACT05"])
            self.assertNotEqual(led_n.read_bytes(), led_c.read_bytes())

    def test_b_catchup_equals_daily_equals_incremental_arrival(self) -> None:
        """一次補跑 30 個交易日 = 資料逐日到貨、每天跑兩次；涵蓋開盤成交、月頻輪動與停牌結清，整本帳本逐位元相同。

        合成資料的成長率固定、排名不隨時間變，偷看未來也選到同一批，所以這裡讓排名在訊號日之後翻轉：
        ACT00（訊號日排第 11、落選）在訊號日的下一個交易日跳空上漲 50% 並維持。補跑時資料庫裡已經有這段未來資料，
        訊號日的選股仍必須是 ACT01～ACT10（手算：ACT11 停牌，剩 11 檔依成長率取前 10）。
        """
        with tempfile.TemporaryDirectory() as td:
            w = _World(Path(td), start_idx=270)
            span = w.dates[271:301]
            d_signal = w.dates[291]
            conn_a, conn_b = uu.connect(w.new_db("oneshot")), uu.connect(w.new_db("daily"))
            try:
                for c in (conn_a, conn_b):
                    c.execute(
                        "UPDATE later_rows SET open=open*1.5, high=high*1.5, low=low*1.5, close=close*1.5, adj_close=adj_close*1.5 "
                        "WHERE symbol='ACT00' AND d > ?",
                        (d_signal,),
                    )
                    c.commit()
                led_a = upr.step_us_dual_engine_ledger(conn_a, None)["ledger"]
                led_b = upr.step_us_dual_engine_ledger(conn_b, None)["ledger"]
                self.assertEqual(json.dumps(led_a, sort_keys=True), json.dumps(led_b, sort_keys=True))

                # 走法甲：30 天資料一次到齊，一次補跑
                conn_a.execute("INSERT INTO us_prices SELECT * FROM later_rows WHERE d <= ?", (span[-1],))
                conn_a.commit()
                res_a = upr.step_us_dual_engine_ledger(conn_a, led_a)
                self.assertEqual(res_a["days_advanced"], 30)
                led_a = res_a["ledger"]
                # 排名確實翻轉了（否則這支測試抓不到偷看未來）：以期末那天為準，ACT00 會擠進前 10
                iv, bars = upr._us.load_pit_stock_data(conn_a, ("NDX", "SOX"))
                at_end = upr._us.select_pit_rotation_targets(span[-1], iv, bars, top_n=upr.TOP_N, use_fip_quality=False)
                self.assertIn("ACT00", at_end)

                # 走法乙：資料一天一天到，每天跑一次再重跑一次（重跑必須是什麼都不做）
                for d in span:
                    conn_b.execute("INSERT INTO us_prices SELECT * FROM later_rows WHERE d = ?", (d,))
                    conn_b.commit()
                    res_b = upr.step_us_dual_engine_ledger(conn_b, led_b)
                    self.assertEqual(res_b["days_advanced"], 1)
                    led_b = res_b["ledger"]
                    again = upr.step_us_dual_engine_ledger(conn_b, json.loads(json.dumps(led_b)))
                    self.assertTrue(again["idempotent_noop"])
                    self.assertEqual(json.dumps(again["ledger"], sort_keys=True), json.dumps(led_b, sort_keys=True))
            finally:
                conn_a.close()
                conn_b.close()

            self.assertEqual(json.dumps(led_a, sort_keys=True), json.dumps(led_b, sort_keys=True))
            # 這段期間確實走過各種記帳路徑，不是空轉：31 筆歷史、兩次模擬成交（建倉與滿 21 日輪動）、ACT11 停牌逾 10 日結清
            for tid in (RS, FIP):
                self.assertEqual(len(led_a["tracks"][tid]["history"]), 31)
                self.assertEqual([t["exec_date"] for t in led_a["tracks"][tid]["trades"]], [w.dates[271], w.dates[292]])
            self.assertEqual(sorted(led_a["tracks"][RS]["last_targets"]), [f"ACT{k:02d}" for k in range(1, 11)])
            self.assertIn("stale_delist_liquidation", [e["kind"] for e in led_a["deviation_log"]])

    def test_d_signal_day_candidate_data_late_waits_instead_of_silently_swapping_pick(self) -> None:
        """月頻訊號日有一檔候選股（不是持股、也不在掛單裡）資料晚到、之後基準 QQQ 晚到：都先不記；補齊後與資料齊全的對照組逐位元相同。

        手算：ACT11 自第 283 日起停牌，訊號日（建帳後第 21 個交易日）有報價的是 ACT00～ACT10 共 11 檔，
        成長率由低到高排列，前 10 強是 ACT01～ACT10。若 ACT01 當天缺價而帳本照記，會悄悄改選 ACT00，且沒有任何偏離紀錄。
        """
        with tempfile.TemporaryDirectory() as td:
            w = _World(Path(td), start_idx=270)
            d290, d291, d292 = w.dates[290:293]
            dbs = {k: w.new_db(k) for k in ("ctrl", "exp")}
            leds = {k: Path(td) / f"{k}_ledger.json" for k in dbs}
            feeds = {k: w.feed() for k in dbs}
            for k, db in dbs.items():
                _run(db, leds[k], feeds[k], w.start)
                conn = uu.connect(db)   # 快轉到訊號日前一天：資料直接到位，用不啟動閘門的 --no-sync 路徑補跑
                try:
                    conn.execute("INSERT INTO us_prices SELECT * FROM later_rows WHERE d <= ?", (d290,))
                    conn.commit()
                finally:
                    conn.close()
                upr.run_us_daily(db_path=db, ledger_path=leds[k], do_sync=False, as_of_date=d290, log=lambda *_a: None)
            before = leds["exp"].read_bytes()
            self.assertEqual(before, leds["ctrl"].read_bytes())
            self.assertNotIn("ACT01", json.loads(before)["tracks"][RS]["positions"])
            self.assertEqual(json.loads(before)["tracks"][RS]["trading_days_since_rebal"], 20)

            feeds["exp"].late = {("ACT01", d291)}
            r = _run(dbs["exp"], leds["exp"], feeds["exp"], d291)
            self.assertEqual(r["data_wait"]["symbols"], ["ACT01"])
            self.assertEqual(r["data_wait"]["blocked_date"], d291)
            self.assertEqual(leds["exp"].read_bytes(), before)
            feeds["exp"].late = set()
            self.assertEqual(_run(dbs["exp"], leds["exp"], feeds["exp"], d292)["days_advanced"], 2)

            _run(dbs["ctrl"], leds["ctrl"], feeds["ctrl"], d291)
            _run(dbs["ctrl"], leds["ctrl"], feeds["ctrl"], d292)
            self.assertEqual(leds["exp"].read_bytes(), leds["ctrl"].read_bytes())
            end = json.loads(leds["exp"].read_text(encoding="utf-8"))
            for tid in (RS, FIP):
                self.assertEqual(sorted(end["tracks"][tid]["last_targets"]), [f"ACT{k:02d}" for k in range(1, 11)])
                self.assertEqual(end["tracks"][tid]["trades"][-1]["exec_date"], d292)

            # 基準 QQQ 不是成分股，靠閘門把「帳本自己用到的代號」列入檢查；它晚到一天也要等，補齊後仍與對照組逐位元相同
            d293, d294 = w.dates[293:295]
            mid = leds["exp"].read_bytes()
            feeds["exp"].late = {("QQQ", d293)}
            r = _run(dbs["exp"], leds["exp"], feeds["exp"], d293)
            self.assertEqual(r["data_wait"]["symbols"], ["QQQ"])
            self.assertEqual(leds["exp"].read_bytes(), mid)
            feeds["exp"].late = set()
            self.assertEqual(_run(dbs["exp"], leds["exp"], feeds["exp"], d294)["days_advanced"], 2)
            _run(dbs["ctrl"], leds["ctrl"], feeds["ctrl"], d293)
            _run(dbs["ctrl"], leds["ctrl"], feeds["ctrl"], d294)
            self.assertEqual(leds["exp"].read_bytes(), leds["ctrl"].read_bytes())

    def test_c_permanently_missing_symbol_stops_blocking_after_cap(self) -> None:
        """持股從某天起來源就沒有資料（停牌）：最多等 3 個排程日（同一天重跑不多算），之後放行且結果與沒有閘門的原行為逐位元相同。"""
        self.assertEqual(upr.MAX_DATA_WAIT_RUNS, 3)
        with tempfile.TemporaryDirectory() as td:
            w = _World(Path(td), start_idx=281)
            d281, d282, d283, d284, d285, d286, d287 = w.dates[281:288]
            db_e, db_c = w.new_db("exp"), w.new_db("ctrl")
            led_e, led_c = Path(td) / "exp_ledger.json", Path(td) / "ctrl_ledger.json"
            feed_e, feed_c = w.feed(), w.feed()

            def ctrl_to(day: str, *, do_sync: bool = False) -> None:
                """對照組：用正式同步程式把資料收進來，再用不啟動閘門的 --no-sync 路徑記帳（原行為）。"""
                feed_c.upto, feed_c.fail_after, feed_c.n = day, None, 0
                if do_sync:
                    upr.run_us_daily(db_path=db_c, ledger_path=led_c, http=feed_c, do_sync=True,  # type: ignore[arg-type]
                                     today=dt.date(2030, 1, 1), log=lambda *_a: None)
                    return
                conn = uu.connect(db_c)
                try:
                    uu.sync_yahoo_prices(conn, feed_c, index_codes=("NDX", "SOX"), etfs=("SPY", "QQQ"), active_only=True)  # type: ignore[arg-type]
                finally:
                    conn.close()
                upr.run_us_daily(db_path=db_c, ledger_path=led_c, do_sync=False, as_of_date=day, log=lambda *_a: None)

            ctrl_to(d281, do_sync=True)
            _run(db_e, led_e, feed_e, d281)
            self.assertEqual(led_e.read_bytes(), led_c.read_bytes())
            self.assertEqual(_run(db_e, led_e, feed_e, d282)["days_advanced"], 1)   # ACT11 最後一個有報價的交易日
            held_bytes = led_e.read_bytes()
            self.assertIn("ACT11", json.loads(held_bytes)["tracks"][RS]["positions"])

            # ACT11 從 d283 起沒有報價：第 1～3 個排程日都先不記；同一天重跑不多算一次
            t1 = dt.date(2025, 3, 3)
            for k, (upto, today) in enumerate(((d283, t1), (d284, t1 + dt.timedelta(days=1)), (d285, t1 + dt.timedelta(days=2))), start=1):
                for _rerun in range(2):
                    r = _run(db_e, led_e, feed_e, upto, today=today)
                    self.assertEqual(r["data_wait"]["blocked_date"], d283)
                    self.assertEqual(r["data_wait"]["symbols"], ["ACT11"])
                    self.assertEqual(len(r["data_wait"]["run_days"]), k)
                    self.assertEqual(r["days_advanced"], 0)
                self.assertEqual(led_e.read_bytes(), held_bytes)

            # 第 4 個排程日：放行，一次補記 d283～d286，等待紀錄檔刪除
            logs: list[str] = []
            r4 = _run(db_e, led_e, feed_e, d286, today=t1 + dt.timedelta(days=3), logs=logs)
            self.assertIsNone(r4["data_wait"])
            self.assertEqual(r4["days_advanced"], 4)
            self.assertFalse(upr.data_wait_path(led_e).exists())
            self.assertTrue(any("照原規則記帳" in ln for ln in logs), logs)
            # 之後 ACT11 不再擋住帳本（它前一個交易日就沒有報價，不算缺）
            r5 = _run(db_e, led_e, feed_e, d287, today=t1 + dt.timedelta(days=4))
            self.assertIsNone(r5["data_wait"])
            self.assertEqual(r5["days_advanced"], 1)

            # 閘門只會延後，不會改內容：與沒有閘門的原行為逐位元相同；ACT11 仍在帳上，已連續缺價 5 個交易日
            ctrl_to(d287)
            self.assertEqual(led_e.read_bytes(), led_c.read_bytes())
            end = json.loads(led_e.read_text(encoding="utf-8"))
            self.assertEqual(end["tracks"][RS]["missing_streaks"], {"ACT11": 5})
            self.assertEqual(end["last_date"], d287)


    def test_e_interrupted_ledger_write_leaves_previous_file_intact(self) -> None:
        """帳本寫到一半被中止（磁碟滿、行程被砍）：原帳本檔一個位元都不變；下一次排程照常記帳，結果與沒出過事的對照組逐位元相同。"""
        with tempfile.TemporaryDirectory() as td:
            w = _World(Path(td), start_idx=270)
            d0, d1 = w.dates[270:272]
            db_c, db_e = w.new_db("ctrl"), w.new_db("exp")
            led_c, led_e = Path(td) / "ctrl_ledger.json", Path(td) / "exp_ledger.json"
            feed_c, feed_e = w.feed(), w.feed()
            _run(db_c, led_c, feed_c, d0)
            _run(db_e, led_e, feed_e, d0)
            before = led_e.read_bytes()
            real_write = Path.write_text

            def half_then_die(self_p: Path, data: str, *a, **k):
                if self_p.name.startswith(led_e.name):   # 帳本檔本身或它的暫存檔：寫一半就失敗
                    real_write(self_p, data[: len(data) // 2], *a, **k)
                    raise OSError(28, "No space left on device")
                return real_write(self_p, data, *a, **k)

            with mock.patch.object(Path, "write_text", half_then_die), self.assertRaises(OSError):
                _run(db_e, led_e, feed_e, d1)
            self.assertEqual(led_e.read_bytes(), before, "寫入中止後，原帳本檔必須完整不變")

            self.assertEqual(_run(db_e, led_e, feed_e, d1)["days_advanced"], 1)
            _run(db_c, led_c, feed_c, d1)
            self.assertEqual(led_e.read_bytes(), led_c.read_bytes())
            self.assertNotEqual(led_e.read_bytes(), before)
            self.assertEqual(list(Path(td).glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
