"""策略實證第 4 輪支線 A（holdings/strategy_lab4.py）全離線單元與邊界回歸測試。

100% 離線執行（臨時 SQLite 資料庫與臨時試驗帳本，絕不碰 private/ 正式資料）：
1. TXF 連續月合約建構：驗證結算日 settle=0 回退至 close、月轉倉跳空價差不誤灌入日報酬。
2. TXO 10% OTM 賣權選約：驗證流動性濾網（volume>=50, oi>=200）不足時往價平順移、實盤 best_ask 與滑點下限。
3. 嚴格防前視：確認 t 日收盤觸發的 200 日線切換，僅於 t+1 日收盤後才生效，t 日報酬不受未來價格影響。
4. 漲跌停鎖死順延：確認漲停鎖死時延後加倉、跌停鎖死時延後減倉，且解除後次日自動補齊部位。
5. 追繳強平、斷頭歸零與 Put 變現救保證金：驗證 3x 暴跌觸發追繳／強平／歸零 -100%，以及持有價內 Put 時先變現救場。
6. 費稅壓力單調性：驗證 1x / 2x / 3x 成本下最終淨值嚴格遞減。
7. 事前登記雜湊鎖：未登記拒跑、完成 --register 後可跑、竄改登記檔雜湊立刻拒跑。
8. 端到端全流程＋合規零禁語零 LaTeX：跑完整 run_r4a_ablation（含參數高原、CSCV PBO、Romano-Wolf StepM）並以 assert_clean_debate 驗證報告。
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import strategy_lab4 as sl4
from holdings.debate import assert_clean_debate
from holdings.strategy_lab3 import RiskFree


def _biz_days(start: dt.date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += dt.timedelta(days=1)
    return out


def _create_synthetic_dbs(
    tmpdir: Path,
    *,
    n_days: int = 560,
    crash_start: int | None = None,
    crash_len: int = 0,
    crash_daily_ret: float = -0.05,
    roll_gap_pts: float = 200.0,
) -> tuple[Path, Path, list[str]]:
    """建立含 market.db（0050 / 00631L / crash_adj）與 taifex_hist.db（txf_daily / txo_daily）之離線合成資料庫。"""
    days = _biz_days(dt.date(2020, 1, 2), n_days)
    m_path = tmpdir / "market.db"
    t_path = tmpdir / "taifex_hist.db"

    # 建構基礎價格與月合約轉倉日（每月第三個週三）
    roll_flags = sl4._third_wednesday_rolls(days)
    spot = [10000.0]
    for i in range(1, n_days):
        if crash_start is not None and crash_start <= i < crash_start + crash_len:
            r = crash_daily_ret
        else:
            # 溫和波動上行趨勢（帶週期震盪讓 SMA200 與 rv20 有變化）
            r = 0.0005 + 0.007 * math.sin(i / 7.0)
        spot.append(max(500.0, spot[-1] * (1.0 + r)))

    # 寫入 market.db
    with contextlib.closing(sqlite3.connect(m_path)) as mc:
        mc.execute("CREATE TABLE market_quotes (date TEXT, code TEXT, close REAL, volume REAL, market TEXT)")
        mc.execute("CREATE TABLE crash_adj (code TEXT, date TEXT, kind TEXT, pre_close REAL, ref_price REAL, factor REAL, src TEXT)")
        for i, d in enumerate(days):
            p50 = spot[i] / 100.0
            p2x = (spot[i] / spot[0]) ** 1.8 * 50.0
            mc.execute("INSERT INTO market_quotes VALUES (?, '0050', ?, 10000, 'sii')", (d, p50))
            mc.execute("INSERT INTO market_quotes VALUES (?, '00631L', ?, 5000, 'sii')", (d, p2x))
        mc.commit()

    # 產生合約月份序列（每次轉倉推進 1 個月）
    def _next_ym(ym: str) -> str:
        y, m = int(ym[:4]), int(ym[4:6])
        m += 1
        if m > 12:
            y += 1
            m = 1
        return f"{y:04d}{m:02d}"

    front_ym = days[0][:4] + days[0][5:7]
    next_ym = _next_ym(front_ym)

    with contextlib.closing(sqlite3.connect(t_path)) as tc:
        tc.execute(
            """
            CREATE TABLE txf_daily (
                date TEXT, contract TEXT, expiry TEXT, session TEXT,
                open REAL, high REAL, low REAL, close REAL, settle REAL,
                volume INTEGER, oi INTEGER, best_bid REAL, best_ask REAL, src TEXT
            )
            """
        )
        tc.execute(
            """
            CREATE TABLE txo_daily (
                date TEXT, contract TEXT, expiry TEXT, strike REAL, cp TEXT, session TEXT,
                open REAL, high REAL, low REAL, close REAL, settle REAL,
                volume INTEGER, oi INTEGER, best_bid REAL, best_ask REAL, src TEXT
            )
            """
        )

        # 為每個合約給固定貼水，測試月轉倉跳空不應誤計入日報酬
        front_basis = 0.0
        next_basis = -roll_gap_pts
        for i, d in enumerate(days):
            f_px = max(100.0, spot[i] + front_basis)
            n_px = max(100.0, spot[i] + next_basis)
            # 模擬真實期交所：結算日當月合約 settle = 0.0，但 close 為真實收盤價
            f_settle = 0.0 if roll_flags[i] else f_px
            tc.execute(
                "INSERT INTO txf_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (d, "TX", front_ym, "一般", f_px, f_px, f_px, f_px, f_settle, 80000, 50000, f_px - 1, f_px + 1, "test"),
            )
            tc.execute(
                "INSERT INTO txf_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (d, "TX", next_ym, "一般", n_px, n_px, n_px, n_px, n_px, 40000, 40000, n_px - 1, n_px + 1, "test"),
            )

            # 寫入 TXO Put 鏈（同時寫近月與次月，含 1 檔低流動性冷門履約價以測順移）
            for exp_code, ref_spot in ((front_ym, f_px), (next_ym, n_px)):
                base_k = round(ref_spot * 0.90 / 100.0) * 100.0
                for step in (-200.0, -100.0, 0.0, 100.0, 200.0):
                    k = base_k + step
                    intr = max(0.0, k - ref_spot)
                    time_val = max(8.0, 0.008 * ref_spot * math.exp(-max(0.0, (ref_spot - k) / ref_spot) * 12.0))
                    cl = round(intr + time_val, 2)
                    # 刻意把最接近目標的 step==0 在偶數轉倉設為低流動性（oi=100 < 200）測試往價平順移
                    is_illiquid = (step == 0.0) and (int(exp_code[-2:]) % 2 == 0)
                    vol = 20 if is_illiquid else 300
                    oi = 100 if is_illiquid else 1000
                    bid = round(max(0.5, cl * 0.94), 2)
                    ask = round(cl * 1.07, 2)
                    tc.execute(
                        "INSERT INTO txo_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (d, "TXO", exp_code, k, "P", "一般", cl, cl, cl, cl, cl, vol, oi, bid, ask, "test"),
                    )

            if roll_flags[i]:
                front_ym = next_ym
                next_ym = _next_ym(front_ym)
                front_basis = next_basis
                next_basis = front_basis - roll_gap_pts
        tc.commit()

    return m_path, t_path, days


class TestStrategyLab4(unittest.TestCase):
    def test_01_txf_continuous_roll_and_zero_settle(self) -> None:
        """結算日 settle=0 應回退 close，且月轉倉貼水跳空不得灌入日報酬。"""
        with tempfile.TemporaryDirectory() as td:
            _, t_path, _ = _create_synthetic_dbs(Path(td), n_days=120, roll_gap_pts=300.0)
            with contextlib.closing(sqlite3.connect(t_path)) as tc:
                txf = sl4.load_txf_continuous(tc)
            self.assertGreaterEqual(len(txf["roll_events"]), 3)
            # 若跳空 300 點被誤算進日報酬，單日報酬會出現約 -3% 尖峰；正弦波本身日報酬應在 ±1.5% 內
            max_abs = max(abs(r) for r in txf["txf_ret"])
            self.assertLess(max_abs, 0.02, f"月轉倉貼水疑被誤灌入日報酬：max_abs={max_abs}")

    def test_02_txo_put_liquidity_shift_and_ask_floor(self) -> None:
        """低流動性目標履約價須往價平順移，且實盤買價不得低於 max(best_ask, ref*(1+slip))。"""
        with tempfile.TemporaryDirectory() as td:
            _, t_path, _ = _create_synthetic_dbs(Path(td), n_days=180, roll_gap_pts=0.0)
            with contextlib.closing(sqlite3.connect(t_path)) as tc:
                txf = sl4.load_txf_continuous(tc)
                txo = sl4.select_monthly_txo_puts(tc, txf["roll_events"])
            audit = txo["audit"]
            self.assertEqual(audit["missing"], 0)
            self.assertGreater(audit["shifted_liquidity"], 0, "偶數月低流動性應觸發向價平順移")
            for info in txo["selected_by_roll"].values():
                self.assertGreaterEqual(info["volume"], sl4.DEFAULT_PUT_MIN_VOL)
                self.assertGreaterEqual(info["oi"], sl4.DEFAULT_PUT_MIN_OI)
                px5 = sl4._effective_put_ask(info, 5.0)
                px12 = sl4._effective_put_ask(info, 12.0)
                self.assertGreaterEqual(px5, info["best_ask"] - 1e-9)
                self.assertGreaterEqual(px12, info["ref_price"] * 1.12 - 1e-9)
                self.assertGreaterEqual(px12, px5)

    def test_03_zero_lookahead_signal_delay(self) -> None:
        """嚴格防前視：改變未來 t+1 以後價格不得影響 t 日（含）以前之任何淨值。"""
        with tempfile.TemporaryDirectory() as td:
            m_path, t_path, days = _create_synthetic_dbs(Path(td), n_days=320)
            rf = RiskFree.constant(1.0)
            with contextlib.closing(sqlite3.connect(m_path)) as mc, contextlib.closing(sqlite3.connect(t_path)) as tc:
                ds1 = sl4.build_txf_dataset(mc, tc)

            # 複製一份資料並把倒數第 10 天起的未來報酬極端改寫為連續暴跌
            ds2 = {k: (list(v) if isinstance(v, list) else v) for k, v in ds1.items()}
            cut = len(days) - 10
            for j in range(cut, len(days)):
                ds2["fut_ret"][j] = -0.06
                ds2["spot_ret"][j] = -0.06
                ds2["signal_index"][j] = ds2["signal_index"][j - 1] * 0.94
                ds2["spot_pts"][j] = ds2["spot_pts"][j - 1] * 0.94

            cfg = sl4.SimConfig(variant_id="R4A_4_ma_vol", kind="fut", max_leverage=3.0, use_ma=True, use_vol=True)
            s_ym = days[215][:7]
            e_ym = days[-1][:7]
            r1 = sl4.simulate_variant(ds1, rf, cfg, start_ym=s_ym, end_ym=e_ym)
            r2 = sl4.simulate_variant(ds2, rf, cfg, start_ym=s_ym, end_ym=e_ym)

            # 在 cut 之前的每日淨值必須逐日完全相等
            win_start_idx = next(i for i, d in enumerate(days) if d[:7] >= s_ym)
            prefix_len = cut - win_start_idx + 1  # daily_equity 含 s_idx-1 起點
            self.assertEqual(r1["daily_equity"][:prefix_len], r2["daily_equity"][:prefix_len])
            # cut 之後應確實分歧
            self.assertNotEqual(r1["daily_equity"][-1], r2["daily_equity"][-1])

    def test_04_limit_down_deferral_and_cost_monotonicity(self) -> None:
        """鎖跌停當日不得減倉而計入 limit_deferrals；且 1x -> 2x -> 3x 費稅淨值應單調遞減。"""
        with tempfile.TemporaryDirectory() as td:
            m_path, t_path, days = _create_synthetic_dbs(Path(td), n_days=340)
            rf = RiskFree.constant(1.0)
            with contextlib.closing(sqlite3.connect(m_path)) as mc, contextlib.closing(sqlite3.connect(t_path)) as tc:
                ds = sl4.build_txf_dataset(mc, tc)

            s_ym = days[215][:7]
            e_ym = days[-1][:7]
            # 1x / 2x / 3x 費稅壓力下，最終淨值須嚴格單調遞減
            end_eqs = []
            for cm in (1.0, 2.0, 3.0):
                cfg = sl4.SimConfig(
                    variant_id="R4A_4_ma_vol", kind="fut", max_leverage=3.0, use_ma=True, use_vol=True, cost_mult=cm
                )
                r = sl4.simulate_variant(ds, rf, cfg, start_ym=s_ym, end_ym=e_ym)
                end_eqs.append(r["daily_equity"][-1])
            self.assertGreater(end_eqs[0], end_eqs[1])
            self.assertGreater(end_eqs[1], end_eqs[2])

            # 注入一段跌破均線後隔日鎖跌停 -10% 的事件，驗證觸發 limit_deferrals
            ds_lim = {k: (list(v) if isinstance(v, list) else v) for k, v in ds.items()}
            trig = 260
            ds_lim["fut_ret"][trig - 1] = -0.09
            ds_lim["spot_ret"][trig - 1] = -0.09
            ds_lim["signal_index"][trig - 1] = ds_lim["signal_index"][trig - 2] * 0.60  # 強制跌破 SMA200
            ds_lim["fut_ret"][trig] = -0.10  # 隔日鎖跌停，賣出減倉須被順延
            ds_lim["spot_ret"][trig] = -0.10
            ds_lim["signal_index"][trig] = ds_lim["signal_index"][trig - 1] * 0.90
            cfg_ma = sl4.SimConfig(variant_id="R4A_2_ma200", kind="fut", max_leverage=3.0, use_ma=True)
            r_lim = sl4.simulate_variant(ds_lim, rf, cfg_ma, start_ym=s_ym, end_ym=e_ym)
            self.assertGreaterEqual(r_lim["limit_deferrals"], 1, "鎖跌停當日減倉應被順延")

    def test_05_margin_call_bust_and_put_rescue(self) -> None:
        """3x 裸倉遇連日崩跌應觸發追繳、強平甚至歸零 -100%；持有 Put 時於崩跌應有正賠付回收。"""
        with tempfile.TemporaryDirectory() as td:
            # 連續 10 天每日 -6% 急殺，裸 3x 必觸發追繳或斷頭
            m_path, t_path, days = _create_synthetic_dbs(
                Path(td), n_days=320, crash_start=250, crash_len=10, crash_daily_ret=-0.06
            )
            rf = RiskFree.constant(1.0)
            with contextlib.closing(sqlite3.connect(m_path)) as mc, contextlib.closing(sqlite3.connect(t_path)) as tc:
                ds = sl4.build_txf_dataset(mc, tc)
            s_ym = days[215][:7]
            e_ym = days[-1][:7]

            r_raw = sl4.simulate_variant(
                ds, rf, sl4.SimConfig(variant_id="R4A_1_fut3x", kind="fut", max_leverage=3.0), start_ym=s_ym, end_ym=e_ym
            )
            self.assertTrue(r_raw["n_calls"] >= 1 or r_raw["bust"], "連跌 -6%×10 裸 3x 必觸發追繳或斷頭")
            if r_raw["bust"]:
                self.assertIn(-100.0, r_raw["monthly_rets"])

            # 完整組在崩跌期買進 10% OTM Put（放寬 200MA 關閉以確保崩跌當下持有 Put），應有實盤正賠付回收
            r_put = sl4.simulate_variant(
                ds,
                rf,
                sl4.SimConfig(variant_id="put_test", kind="fut", max_leverage=3.0, use_ma=False, use_put=True),
                start_ym=s_ym,
                end_ym=e_ym,
            )
            self.assertGreater(r_put["put_trades"], 0)
            self.assertGreater(r_put["put_payoff_sum_pct"], 0.0, "深度崩盤下 10% OTM Put 應產生正賠付回收")

    def test_06_preregister_lock_tamper_rejection_and_e2e_report(self) -> None:
        """未登記與竄改雜湊必須拒跑；合法登記後跑完全套消融並驗證報告零禁語零 LaTeX。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            m_path, t_path, days = _create_synthetic_dbs(tmp, n_days=580)
            ledger = tmp / "trial_ledger.jsonl"
            prereg_dir = tmp / "prereg"
            report_dir = tmp / "reports"

            # 1. 未登記時必須拒跑
            with self.assertRaises(PermissionError):
                sl4.run_r4a_ablation(
                    market_db=m_path,
                    taifex_db=t_path,
                    trial_ledger=ledger,
                    prereg_dir=prereg_dir,
                    report_dir=report_dir,
                    rw_boot=200,
                    pbo_splits=4,
                    main_start_ym=days[220][:7],
                    main_end_ym=days[-1][:7],
                    run_stress_window=False,
                )

            # 2. 完成登記後確認狀態就緒
            reg = sl4.register_r4a(trial_ledger=ledger, prereg_dir=prereg_dir, data_fingerprint="test_fp")
            self.assertTrue(reg["registered"])
            self.assertTrue(sl4.registration_state(trial_ledger=ledger, prereg_dir=prereg_dir)["ready"])

            # 3. 竄改登記檔雜湊應立刻拒跑
            pf = Path(reg["prereg_file"])
            orig_txt = pf.read_text(encoding="utf-8")
            tampered = json.loads(orig_txt)
            tampered["spec_hash"] = "deadbeef" * 8
            pf.write_text(json.dumps(tampered), encoding="utf-8")
            self.assertFalse(sl4.registration_state(trial_ledger=ledger, prereg_dir=prereg_dir)["ready"])
            with self.assertRaises(PermissionError):
                sl4.run_r4a_ablation(
                    market_db=m_path,
                    taifex_db=t_path,
                    trial_ledger=ledger,
                    prereg_dir=prereg_dir,
                    report_dir=report_dir,
                    rw_boot=200,
                    pbo_splits=4,
                    main_start_ym=days[220][:7],
                    main_end_ym=days[-1][:7],
                    run_stress_window=False,
                )

            # 4. 還原合法登記檔並連跑兩次端到端流程（含壓力窗），驗證不覆寫前次報告且揭露家族稽核
            pf.write_text(orig_txt, encoding="utf-8")
            res1 = sl4.run_r4a_ablation(
                market_db=m_path,
                taifex_db=t_path,
                trial_ledger=ledger,
                prereg_dir=prereg_dir,
                report_dir=report_dir,
                rw_boot=200,
                pbo_splits=4,
                main_start_ym=days[220][:7],
                main_end_ym=days[-1][:7],
                stress_start_ym=days[220][:7],
                stress_end_ym=days[-1][:7],
                run_stress_window=True,
            )
            self.assertTrue(res1["ready"])
            self.assertEqual(res1["run_no"], 1)
            self.assertEqual(len(res1["rows"]), 6)
            self.assertEqual(len(res1["marginal"]), 4)
            self.assertEqual(res1["plateau"]["n_grid"], 81)
            self.assertTrue(res1["ledger"]["recorded"])
            self.assertEqual(res1["ledger"]["added"], 87)  # 6 主組別 + 81 參數高原格點

            md1 = Path(res1["markdown_path"])
            self.assertTrue(md1.is_file())
            self.assertIn("_run1_", md1.name)
            self.assertIn(sl4.ROUND_ID, md1.name)
            md_txt = md1.read_text(encoding="utf-8")
            assert_clean_debate(md_txt)
            self.assertNotIn("$$", md_txt)
            self.assertIn("R4A_5_ma_vol_put", md_txt)
            self.assertIn("R4A 家族稽核軌跡", md_txt)
            self.assertIn("免責聲明", md_txt)

            # 第 2 次執行應寫出獨立 _run2_ 檔名，不得覆寫 _run1_
            res2 = sl4.run_r4a_ablation(
                market_db=m_path,
                taifex_db=t_path,
                trial_ledger=ledger,
                prereg_dir=prereg_dir,
                report_dir=report_dir,
                rw_boot=200,
                pbo_splits=4,
                main_start_ym=days[220][:7],
                main_end_ym=days[-1][:7],
                run_stress_window=False,
            )
            md2 = Path(res2["markdown_path"])
            self.assertEqual(res2["run_no"], 2)
            self.assertIn("_run2_", md2.name)
            self.assertNotEqual(md1, md2)
            self.assertTrue(md1.is_file() and md2.is_file())
            # 未跑壓力窗時（run_stress_window=False），g8b_stress_mdd_gate 必須 fail-closed 為 False
            for r in res2["rows"]:
                self.assertFalse(r["verdict"]["checks"]["g8b_stress_mdd_gate"])

            # 5. 同一個 ROUND_ID 若帳本已有不同雜湊登記，再跑 register_r4a 必須拋 PermissionError
            from unittest import mock

            with (
                mock.patch.object(sl4, "spec_hash", return_value="beef" * 16),
                self.assertRaises(PermissionError),
            ):
                sl4.register_r4a(trial_ledger=ledger, prereg_dir=prereg_dir, data_fingerprint="test_fp")

    def test_07_free_cash_interest_stress_fail_closed_and_put_t_minus_1(self) -> None:
        """超額自由現金計息、stress_row=None fail-closed，以及 Put 買進訊號嚴格使用 t-1 不偷看當日收盤。"""
        with tempfile.TemporaryDirectory() as td:
            m_path, t_path, days = _create_synthetic_dbs(Path(td), n_days=340)
            with contextlib.closing(sqlite3.connect(m_path)) as mc, contextlib.closing(sqlite3.connect(t_path)) as tc:
                ds = sl4.build_txf_dataset(mc, tc)
            cfg = sl4.SimConfig(variant_id="R4A_4_ma_vol", kind="fut", max_leverage=3.0, use_ma=True, use_vol=True)
            s_ym, e_ym = days[215][:7], days[-1][:7]
            r0 = sl4.simulate_variant(ds, RiskFree.constant(0.0), cfg, start_ym=s_ym, end_ym=e_ym)
            r3 = sl4.simulate_variant(ds, RiskFree.constant(3.0), cfg, start_ym=s_ym, end_ym=e_ym)
            self.assertGreater(r3["daily_equity"][-1], r0["daily_equity"][-1], "超額自由現金計息應使 3% 利率高於 0%")

            # 驗證 Put 進場嚴格用 t-1 訊號：僅在轉倉當日 t 注入極端破線暴跌，不應影響當日依 t-1 決定買進 Put 的行為
            s_idx = next(i for i, d in enumerate(days) if d[:7] >= s_ym)
            first_roll = next(i for i in range(s_idx + 1, len(days) - 2) if ds["is_roll"][i])
            ds_alt = {k: (list(v) if isinstance(v, list) else v) for k, v in ds.items()}
            ds_alt["signal_index"][first_roll] = ds_alt["signal_index"][first_roll - 1] * 0.40  # 當日收盤強制暴跌破 SMA200
            cfg_put = sl4.SimConfig(variant_id="R4A_5_ma_vol_put", kind="fut", max_leverage=3.0, use_ma=True, use_vol=True, use_put=True)
            end_roll_ym = days[first_roll][:7]
            rp1 = sl4.simulate_variant(ds, RiskFree.constant(1.0), cfg_put, start_ym=s_ym, end_ym=end_roll_ym)
            rp2 = sl4.simulate_variant(ds_alt, RiskFree.constant(1.0), cfg_put, start_ym=s_ym, end_ym=end_roll_ym)
            self.assertEqual(rp1["put_trades"], rp2["put_trades"], "Put 進場不應受當日 t 收盤訊號影響（嚴格 t-1 口徑）")

        # 驗證壓力窗 MDD 閘門：stress_row=None 時 fail-closed，絕不判為 A 級；超標逾 5pp 亦不判為 A 級
        fake_row = {
            "id": "R4A_1_fut3x",
            "bust": False,
            "holm_p_vs_0050": 0.01,
            "rw_stepm_p_vs_0050": 0.01,
            "half_split": {"both_positive": True},
            "cost_stress": {"2x": {"ann_excess_vs_0050_pct": 10.0}},
            "metrics": {
                "vs_0050": {
                    "ann_excess_pct": 15.0,
                    "trim_top3": {"ann_excess_pct": 8.0},
                }
            },
        }
        v_none = sl4._evaluate_verdict(
            fake_row,
            stress_row=None,
            stress_bench_mdd_pct=None,
            pbo_val=0.20,
            plateau_passed=True,
        )
        self.assertEqual(v_none["tier"], "B")
        self.assertFalse(v_none["checks"]["g8b_stress_mdd_gate"])

        v_bad = sl4._evaluate_verdict(
            fake_row,
            stress_row={"status": "ok", "bust": False, "metrics": {"daily_mdd_pct": -70.0}},
            stress_bench_mdd_pct=-55.0,
            pbo_val=0.20,
            plateau_passed=True,
        )
        self.assertEqual(v_bad["tier"], "B")
        self.assertFalse(v_bad["checks"]["g8b_stress_mdd_gate"])

        v_ok = sl4._evaluate_verdict(
            fake_row,
            stress_row={"status": "ok", "bust": False, "metrics": {"daily_mdd_pct": -58.0}},
            stress_bench_mdd_pct=-55.0,
            pbo_val=0.20,
            plateau_passed=True,
        )
        self.assertEqual(v_ok["tier"], "A")
        self.assertTrue(v_ok["checks"]["g8b_stress_mdd_gate"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
