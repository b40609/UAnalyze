"""Phase 3 離線單元與整合測試：活知識證據鏈、確定性衰退狀態機、對帳單實績歸因與回測/IC 閉環。

100% 離線執行（:memory: 與暫存目錄，零網路請求、零觸碰 private/ 正式資料），驗證：
1. Thesis Ledger 論點卡證據鏈（source_quote / evidence_type / confidence / rule_ids）與舊格式向後相容。
2. 原子活規則（Living Rules）防呆檢核（無出處拒寫、合規禁語攔截、數值邊界校驗）。
3. 低頻保護條款（proof_count < 15 絕不自動停用，到期標記人工覆審 Karpathy lint 模式）。
4. 足量樣本確定性衰退狀態機（active -> monitoring -> decayed -> disabled -> manual revive -> active）。
5. compute_ic_scorecard 冪等同步與 sim_engine 回測結果回灌閉環。
6. trade_review.py 預設論點路徑對齊（含舊路徑向後相容）、rule_attribution 與唯讀證據匯出閉環。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from unittest.mock import patch

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import debate as db_mod
from holdings import research_lab as rl
from holdings import sim_engine as sim_mod
from holdings import strategy_spec as ss_mod
from holdings import trade_review as tr_mod
from holdings.store import Store
from test_phase1_custom_backtest_pdf import _build_synthetic_crash_store


def _seed_store() -> Store:
    st = Store(":memory:")
    st.upsert("names", [
        {"code": "3017", "market": "sii", "name": "奇鋐"},
        {"code": "2330", "market": "sii", "name": "台積電"},
        {"code": "0050", "market": "sii", "name": "元大台灣50"},
    ])
    st.upsert("market_quotes", [
        {"code": "3017", "date": "2026-09-01", "market": "sii", "open": 600.0, "high": 610.0, "low": 595.0, "close": 600.0, "volume": 5000.0, "src": "test"},
        {"code": "3017", "date": "2026-11-26", "market": "sii", "open": 680.0, "high": 695.0, "low": 675.0, "close": 690.0, "volume": 6000.0, "src": "test"},
        {"code": "2330", "date": "2026-09-01", "market": "sii", "open": 1000.0, "high": 1010.0, "low": 995.0, "close": 1000.0, "volume": 20000.0, "src": "test"},
        {"code": "2330", "date": "2026-11-26", "market": "sii", "open": 1120.0, "high": 1130.0, "low": 1110.0, "close": 1120.0, "volume": 22000.0, "src": "test"},
        {"code": "0050", "date": "2026-09-01", "market": "sii", "open": 180.0, "high": 181.0, "low": 179.0, "close": 180.0, "volume": 10000.0, "src": "test"},
        {"code": "0050", "date": "2026-11-26", "market": "sii", "open": 188.0, "high": 190.0, "low": 187.0, "close": 189.0, "volume": 12000.0, "src": "test"},
    ])
    st.upsert("per", [
        {"code": "3017", "date": "2026-11-26", "pe": 22.0, "pb": 7.0, "yield": 1.5, "src": "test"},
        {"code": "2330", "date": "2026-11-26", "pe": 20.0, "pb": 6.5, "yield": 1.8, "src": "test"},
    ])
    st.upsert("revenue", [
        {"code": "3017", "date": "2026-10", "revenue": 90e5, "yoy": 38.0, "mom": 5.0, "cum_yoy": 42.0, "industry": "電腦及週邊設備業", "src": "test"},
        {"code": "2330", "date": "2026-10", "revenue": 3100e5, "yoy": 30.0, "mom": 3.0, "cum_yoy": 28.0, "industry": "半導體業", "src": "test"},
    ])
    fm_rows = []
    for code in ("3017", "2330"):
        for yr in (2025, 2026):
            for q in (1, 2, 3, 4):
                if yr == 2026 and q == 4:
                    continue
                fm_rows.append({
                    "code": code, "date": f"{yr}Q{q}", "market": "sii", "sector_type": "general",
                    "revenue_q": 220e5, "cogs_q": 160e5, "gross_q": 60e5, "opex_q": 20e5,
                    "op_inc_q": 40e5, "non_op_q": 1e5, "pretax_q": 41e5, "net_parent_q": 33e5,
                    "eps_q": 8.0, "equity_parent": 350e5, "total_assets": 600e5, "total_liab": 250e5,
                    "current_assets": 300e5, "current_liab": 150e5, "nav_per_share": 95.0, "src": "test",
                })
    st.upsert("fin_market", fm_rows)
    return st


class TestPhase3LivingKnowledge(unittest.TestCase):
    def test_01_thesis_evidence_fields_and_legacy_compat(self) -> None:
        st = _seed_store()
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "thesis_ledger.json"
            add_r = rl.add_thesis_entry(
                st,
                code="3017",
                thesis="AI 水冷散熱滲透率提升帶動高毛利擴張",
                source_quote="2026-10 累計營收年增 42.0%，單季毛利率 27.3%",
                evidence_type="EXTRACTED",
                confidence=0.8,
                rule_ids=["r_roic_moat", "r_rev_accel"],
                path=lp,
            )
            self.assertTrue(add_r["ok"])
            ent = add_r["entry"]
            self.assertEqual(ent["evidence_type"], "EXTRACTED")
            self.assertEqual(ent["proof_count"], 1)
            self.assertEqual(ent["confidence"], 0.8)
            self.assertEqual(ent["decay_state"], "active")
            self.assertEqual(ent["rule_ids"], ["r_roic_moat", "r_rev_accel"])

            # 注入一筆舊格式（缺證據鏈新欄）論點卡，驗證 100% 向後相容
            raw = json.loads(lp.read_text(encoding="utf-8"))
            raw["entries"].append({
                "id": "legacy01",
                "created_at": "2026-09-01",
                "horizon_days": 90,
                "code": "2330",
                "name": "台積電",
                "industry": "半導體業",
                "stance": "看多研究",
                "thesis": "先進製程產能利用率維持高檔",
                "entry_snapshot": {"price": 1000.0, "benchmark_code": "0050", "benchmark_price": 180.0},
                "kill_switches": [{"metric": "cum_yoy_lt", "threshold": 50.0, "label": "累計營收低於 50%", "unit": "%"}],
            })
            lp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

            aud = rl.audit_thesis_ledger(st, path=lp)
            self.assertTrue(aud["ok"])
            self.assertEqual(aud["total"], 2)
            leg = next(e for e in aud["entries"] if e["id"] == "legacy01")
            self.assertEqual(leg["evidence_type"], "INFERRED")
            self.assertEqual(leg["proof_count"], 0)
            self.assertEqual(leg["rule_ids"], [])
            self.assertEqual(leg["verdict_code"], "falsified")
            self.assertEqual(leg["suggested_decay_state"], "decayed")

            md = rl.format_ledger_markdown(aud)
            self.assertIn("r_roic_moat,r_rev_accel", md)
            db_mod.assert_clean_debate(md)
            self.assertFalse(re.findall(r"\$[^$\n]+\$|\\\(|\\\[", md))

    def test_02_living_rule_validation_and_compliance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "living_rules.json"
            with self.assertRaises(ValueError):
                rl.add_living_rule(name="無出處規則", rule_text="某條件", source_quote="", path=rp)
            with self.assertRaises(ValueError):
                rl.add_living_rule(
                    name="非法證據型別", rule_text="條件", source_quote="來源", evidence_type="GUESS", path=rp
                )
            with self.assertRaises(TypeError):
                rl.add_living_rule(
                    name="非法信心", rule_text="條件", source_quote="來源", confidence=True, path=rp  # type: ignore[arg-type]
                )
            # 投顧法禁語攔截
            with self.assertRaises(ValueError):
                rl.add_living_rule(
                    name="違規規則", rule_text="符合條件就強力買進", source_quote="測試來源", path=rp
                )

            ok_r = rl.add_living_rule(
                name="排除營建交屋脈衝",
                rule_text="月營收爆發篩選預設隔離建材營造業單季交屋脈衝。",
                source_quote="2026-11 回測實證：排除營建可明顯降低單季脈衝誤判。",
                category="risk_filter",
                evidence_type="EXTRACTED",
                confidence=0.75,
                rule_id="r_no_const",
                ref_date="2026-09-01",
                path=rp,
            )
            self.assertTrue(ok_r["ok"])
            self.assertEqual(ok_r["rule"]["review_due_date"], "2026-11-30")
            # 重複 ID 應拒絕
            dup = rl.add_living_rule(
                name="重複", rule_text="重複", source_quote="來源", rule_id="r_no_const", path=rp
            )
            self.assertFalse(dup["ok"])

    def test_03_low_frequency_protection_and_due_manual_review(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "living_rules.json"
            rl.add_living_rule(
                name="崩盤反彈深跌科技濾網",
                rule_text="系統性崩盤後優先檢視歷次反彈勝率達標之科技上游。",
                source_quote="2008-2022 Walk-Forward 崩盤回測報告",
                category="regime",
                evidence_type="EXTRACTED",
                confidence=0.7,
                review_interval_days=60,
                rule_id="r_crash_lowfreq",
                ref_date="2026-09-01",
                path=rp,
            )
            # 連續灌入 5 筆虧損（總樣本 5 < 15）：最多降到 monitoring，絕不可自動 decayed 或 disabled
            for i in range(5):
                r = rl.record_rule_evidence(
                    "r_crash_lowfreq",
                    outcome="loss",
                    excess_pct=-4.5,
                    evidence_quote=f"第 {i + 1} 次低頻事件偏弱",
                    source="unit_test",
                    ref_date=f"2026-09-{10 + i:02d}",
                    path=rp,
                )
                self.assertTrue(r["ok"])
                self.assertIn(r["rule"]["decay_state"], ("active", "monitoring"))
                self.assertTrue(r["evaluation"]["low_frequency_protected"])

            # 推進日期至超過 60 天覆審日（2026-10-31）→ 觸發 Karpathy lint 人工覆審提醒，依然不自動停用
            aud = rl.audit_living_rules(path=rp, ref_date="2026-11-15")
            self.assertEqual(aud["due_for_review_count"], 1)
            self.assertEqual(aud["due_for_review"][0]["id"], "r_crash_lowfreq")
            self.assertEqual(aud["rules"][0]["live_evaluation"]["next_state"], "monitoring")
            self.assertEqual(aud["state_counts"]["disabled"], 0)

    def test_04_high_frequency_full_decay_lifecycle_and_manual_revive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "living_rules.json"
            rl.add_living_rule(
                name="月營收加速規則",
                rule_text="近 3 月營收年增高於近 12 月均值且站穩正成長。",
                source_quote="2015-2026 PIT 月營收研究基準",
                category="screening",
                evidence_type="INFERRED",
                confidence=0.65,
                rule_id="r_rev_fast",
                ref_date="2026-01-01",
                path=rp,
            )
            # 先建立 15 筆正向樣本 → 達門檻後開始加權信心，再補 4 筆確認信心穩定上升破 0.80
            for _ in range(15):
                r = rl.record_rule_evidence(
                    "r_rev_fast",
                    outcome="win",
                    excess_pct=2.5,
                    rolling_ic=0.045,
                    rolling_sharpe=0.95,
                    source="sim",
                    ref_date="2026-03-01",
                    path=rp,
                )
            self.assertEqual(r["rule"]["decay_state"], "active")
            self.assertEqual(r["rule"]["proof_count"], 15)
            self.assertEqual(r["rule"]["evidence_type"], "EXTRACTED")
            self.assertAlmostEqual(r["rule"]["confidence"], 0.69, places=3)
            for _ in range(4):
                r = rl.record_rule_evidence(
                    "r_rev_fast",
                    outcome="win",
                    excess_pct=2.5,
                    rolling_ic=0.045,
                    rolling_sharpe=0.95,
                    source="sim",
                    ref_date="2026-03-15",
                    path=rp,
                )
            self.assertGreater(r["rule"]["confidence"], 0.8)

            # 連續嚴重衰退：active -> monitoring -> decayed -> disabled
            r1 = rl.record_rule_evidence(
                "r_rev_fast", outcome="metric_update", rolling_ic=-0.03, rolling_sharpe=-0.2,
                evidence_quote="Q2 結構切換 IC 轉負", ref_date="2026-06-01", path=rp,
            )
            self.assertEqual(r1["rule"]["decay_state"], "monitoring")

            r2 = rl.record_rule_evidence(
                "r_rev_fast", outcome="metric_update", rolling_ic=-0.04, rolling_sharpe=-0.5,
                evidence_quote="Q3 續弱", ref_date="2026-09-01", path=rp,
            )
            self.assertEqual(r2["rule"]["decay_state"], "decayed")

            r3 = rl.record_rule_evidence(
                "r_rev_fast", outcome="metric_update", rolling_ic=-0.05, rolling_sharpe=-0.8,
                evidence_quote="Q4 持續負期望，自動停用", ref_date="2026-12-01", path=rp,
            )
            self.assertEqual(r3["rule"]["decay_state"], "disabled")

            # 已停用規則不會因單筆正向資料自動復活
            r4 = rl.record_rule_evidence(
                "r_rev_fast", outcome="win", excess_pct=5.0, rolling_ic=0.06, rolling_sharpe=1.2,
                ref_date="2026-12-15", path=rp,
            )
            self.assertEqual(r4["rule"]["decay_state"], "disabled")

            # 人工覆審重啟：先回到 monitoring，附理由留痕
            with self.assertRaises(ValueError):
                rl.revive_living_rule("r_rev_fast", reason="", path=rp)
            rv = rl.revive_living_rule(
                "r_rev_fast",
                reason="完成 2026 產業體制重校準，先置於 monitoring 觀察一季",
                ref_date="2026-12-20",
                path=rp,
            )
            self.assertTrue(rv["ok"])
            self.assertEqual(rv["rule"]["decay_state"], "monitoring")
            self.assertEqual(rv["rule"]["consecutive_weak"], 0)

            # 重啟後再獲強實績證據 → 恢復為 active
            r5 = rl.record_rule_evidence(
                "r_rev_fast", outcome="metric_update", rolling_ic=0.05, rolling_sharpe=1.1,
                excess_pct=3.0, ref_date="2027-01-10", path=rp,
            )
            self.assertEqual(r5["rule"]["decay_state"], "active")

            aud = rl.audit_living_rules(path=rp, ref_date="2027-01-10")
            md = rl.format_living_rules_markdown(aud)
            self.assertIn("r_rev_fast", md)
            db_mod.assert_clean_debate(md)
            self.assertFalse(re.findall(r"\$[^$\n]+\$|\\\(|\\\[", md))

    def test_05_ic_scorecard_and_backtest_sync_closed_loop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "living_rules.json"
            fake_scorecard = {
                "ok": True,
                "horizon": "1Q PIT 測試",
                "factors": [
                    {"factor": "gm_yoy_pp", "label": "毛利率年增", "periods": 18, "mean_ic": 0.042, "icir": 0.85},
                    {"factor": "f_score", "label": "F-Score", "periods": 18, "mean_ic": -0.031, "icir": -0.45},
                ],
            }
            s1 = rl.sync_ic_scorecard_to_rules(fake_scorecard, create_missing=True, ref_date="2026-12-01", path=rp)
            self.assertTrue(s1["ok"])
            self.assertEqual(len(s1["updated"]), 2)
            # 相同計分卡重跑必須冪等跳過，不重複灌水 proof_count
            s2 = rl.sync_ic_scorecard_to_rules(fake_scorecard, create_missing=True, ref_date="2026-12-01", path=rp)
            self.assertEqual(len(s2["updated"]), 0)
            rules_map = {r["id"]: r for r in rl.load_living_rules(rp)}
            self.assertEqual(rules_map["factor_gm_yoy_pp"]["proof_count"], 18)
            self.assertEqual(rules_map["factor_gm_yoy_pp"]["decay_state"], "active")
            self.assertEqual(rules_map["factor_f_score"]["decay_state"], "monitoring")

            # sim_engine / strategy_spec 回測結果直灌活規則
            rl.add_living_rule(
                name="自訂回測策略規則",
                rule_text="月營收年增與毛利擴張交集策略",
                source_quote="strategy_spec 測試規格",
                rule_id="r_bt_01",
                ref_date="2026-12-01",
                path=rp,
            )
            fake_bt = {
                "spec": {"name": "rev_gm_combo"},
                "metrics": {"sharpe": -0.25, "cagr_pct": 2.0, "bm_cagr_pct": 11.0, "trades_count": 24},
                "stat_guard": {"dsr": 0.12},
            }
            bt_r = rl.sync_backtest_to_rule("r_bt_01", fake_bt, ref_date="2026-12-02", path=rp)
            self.assertTrue(bt_r["ok"])
            self.assertEqual(bt_r["rule"]["proof_count"], 24)
            self.assertEqual(bt_r["rule"]["decay_state"], "monitoring")
            self.assertIn("DSR 0.12", bt_r["rule"]["history"][-1]["quote"])

    def test_06_trade_review_ledger_path_fix_and_rule_evidence_closed_loop(self) -> None:
        # 1. 確認 DEFAULT_LEDGER_PATH 已對齊 research_lab.THESIS_LEDGER_PATH（private/data/thesis_ledger.json）
        self.assertEqual(tr_mod.DEFAULT_LEDGER_PATH, rl.THESIS_LEDGER_PATH)

        st = _seed_store()
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            lp = tdp / "thesis_ledger.json"
            rp = tdp / "living_rules.json"

            # 建立一條活規則與一筆綁定該規則的論點卡（進場日之前建卡）
            rl.add_living_rule(
                name="水冷核心成長紀律",
                rule_text="進場前必先於論點帳本立下累計營收與毛利率雙證偽線。",
                source_quote="2026-09 覆盤紀律原則",
                category="discipline",
                rule_id="r_wc_disc",
                ref_date="2026-08-15",
                path=rp,
            )
            lp.write_text(json.dumps({
                "entries": [
                    {
                        "id": "th_3017",
                        "created_at": "2026-08-25",
                        "code": "3017",
                        "thesis": "水冷模組毛利擴張",
                        "rule_ids": ["r_wc_disc"],
                        "kill_switches": [{"label": "毛利率低於 22%"}],
                    }
                ]
            }, ensure_ascii=False), encoding="utf-8")

            csv_text = """成交日期,股票代號,股票名稱,買賣別,成交股數,成交單價,手續費,交易稅
2026/09/01,3017,奇鋐,買進,1000,600,513,0
2026/10/15,3017,奇鋐,賣出,1000,690,590,2070
2026/09/05,2330,台積電,買進,1000,1000,855,0
2026/10/20,2330,台積電,賣出,1000,960,820,2880
"""
            recs, st_csv = tr_mod.parse_broker_csv_with_stats(csv_text)
            rev = tr_mod.analyze_trade_records(
                recs,
                store=st,
                ledger_path=lp,
                rejected_rows=st_csv["rejected_rows"],
                duplicate_rows=st_csv["duplicate_rows"],
                n_bootstrap=200,
            )
            self.assertTrue(rev["ready"])
            ra = rev["rule_attribution"]
            self.assertIn("r_wc_disc", ra)
            self.assertEqual(ra["r_wc_disc"]["closed_lots_count"], 1)
            self.assertEqual(ra["r_wc_disc"]["wins"], 1)
            self.assertEqual(ra["r_wc_disc"]["win_rate_pct"], 100.0)

            # 唯讀匯出實績證據批次（確認 trade_review 未主動修改 rp）
            self.assertEqual(rl.load_living_rules(rp)[0]["proof_count"], 0)
            ev_batch = tr_mod.derive_rule_evidence_from_review(rev)
            self.assertEqual(len(ev_batch), 1)
            self.assertEqual(ev_batch[0]["rule_id"], "r_wc_disc")
            self.assertEqual(ev_batch[0]["outcome"], "win")
            self.assertEqual(ev_batch[0]["evidence_type"], "EXTRACTED")

            # 顯式灌入活規則帳本完成閉環
            for ev in ev_batch:
                res_rec = rl.record_rule_evidence(path=rp, **ev)
                self.assertTrue(res_rec["ok"])
            updated_rule = rl.load_living_rules(rp)[0]
            self.assertEqual(updated_rule["proof_count"], 1)
            self.assertEqual(updated_rule["wins"], 1)
            self.assertEqual(updated_rule["evidence_type"], "EXTRACTED")

            # 驗證預設路徑 fallback 舊路徑之向後相容邏輯（全程於暫存目錄隔離）
            orig_def, orig_leg = tr_mod.DEFAULT_LEDGER_PATH, tr_mod._LEGACY_LEDGER_PATH
            try:
                tr_mod.DEFAULT_LEDGER_PATH = tdp / "missing_data" / "thesis_ledger.json"
                tr_mod._LEGACY_LEDGER_PATH = lp
                loaded = tr_mod._load_thesis_by_code(tr_mod.DEFAULT_LEDGER_PATH)
                self.assertIn("3017", loaded)
            finally:
                tr_mod.DEFAULT_LEDGER_PATH = orig_def
                tr_mod._LEGACY_LEDGER_PATH = orig_leg

    def test_07_cli_rules_help_clean(self) -> None:
        with self.assertRaises(SystemExit) as cm:
            rl.main(["rules", "--help"])
        self.assertEqual(cm.exception.code, 0)

    def test_08_r2_regressions_ic_replay_icir_empty_evidence_concurrency_damage_signal_sync_and_review_batch(self) -> None:
        """跨家審查第 2 輪 8 項 Phase 3 缺陷防回歸測試（R2-8～R2-15）。"""
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            rp = tdp / "rules.json"

            # R2-8 & R2-9：同一 12 期交替重播不得累加 proof_count 突破低頻保護，且 icir 不得寫入 rolling_sharpe
            for ic in (-0.05, -0.06) * 4:
                card = {"factors": [{"factor": "x", "periods": 12, "mean_ic": ic, "icir": -0.3}]}
                rl.sync_ic_scorecard_to_rules(card, create_missing=True, path=rp)
            r_ic = rl.load_living_rules(rp)[0]
            self.assertEqual(r_ic["proof_count"], 12)
            self.assertEqual(r_ic["decay_state"], "active")
            self.assertIsNone(r_ic["rolling_sharpe"])
            self.assertEqual(r_ic["rolling_icir"], -0.3)

            # 升至 15 期（累計連 2 期負 IC）進入 decayed 後，後續交替重播同一 15 期不得重複推進成 disabled
            for ic in (-0.05, -0.06) * 4:
                card15 = {"factors": [{"factor": "x", "periods": 15, "mean_ic": ic, "icir": -0.3}]}
                rl.sync_ic_scorecard_to_rules(card15, path=rp)
            r_ic15 = rl.load_living_rules(rp)[0]
            self.assertEqual(r_ic15["proof_count"], 15)
            self.assertEqual(r_ic15["decay_state"], "decayed")

            # R2-13：run_custom_signals 真實回傳值可直接交給 sync_backtest_to_rule
            st_c = _build_synthetic_crash_store()
            panel = sim_mod.load_market_panel(st_c, start_date="2024-01-02", include_ohlc=True, use_cache=False)
            m = np.zeros_like(panel.close, dtype=bool)
            m[80, 0] = True
            spec = ss_mod.CustomStrategySpec(
                name="sig_sync", start_date=panel.dates[70], end_date=panel.dates[85],
                max_slots=1, compare_slots=(1,), roundtrip_cost_override_pct=0.0,
            )
            sig_res = ss_mod.run_custom_signals(panel, m, spec, include_cost_stress=False, n_boot=32)
            bt_sync = rl.sync_backtest_to_rule("factor_x", sig_res, path=rp)
            self.assertTrue(bt_sync["ok"], bt_sync)

            # R2-12：損壞 JSON 帳本必須 fail-closed 拒寫並完整保留原檔
            bad_p = tdp / "damaged.json"
            bad_p.write_text('{"rules":[{"id":"previous"}', encoding="utf-8")
            bad_add = rl.add_living_rule(name="x", rule_text="x", source_quote="q", rule_id="x", path=bad_p)
            self.assertFalse(bad_add["ok"])
            self.assertIn("previous", bad_p.read_text(encoding="utf-8"))
            with self.assertRaises(ValueError):
                rl.load_living_rules(bad_p)

            # R2-10：空白證據不可累加 proof_count 或升等 EXTRACTED
            rl.add_living_rule(name="空測", rule_text="內容", source_quote="來源", rule_id="r_empty", path=rp)
            with self.assertRaises(ValueError):
                rl.record_rule_evidence("r_empty", path=rp)
            # 純文字 neutral 備忘亦不累加 proof_count 或升等 EXTRACTED
            note_r = rl.record_rule_evidence("r_empty", outcome="neutral", evidence_quote="純觀察備忘", path=rp)
            self.assertEqual(note_r["rule"]["proof_count"], 0)
            self.assertEqual(note_r["rule"]["evidence_type"], "INFERRED")

            # R2-11：多執行緒並行寫入不得遺失任何已確認更新
            rl.add_living_rule(name="並行", rule_text="內容", source_quote="來源", rule_id="r_conc", path=rp)
            oks: list[bool] = []

            def _writer(idx: int) -> None:
                res = rl.record_rule_evidence("r_conc", outcome="win", source=f"W{idx}", path=rp)
                oks.append(bool(res.get("ok")))

            threads = [Thread(target=_writer, args=(i,)) for i in range(10)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            self.assertEqual(len(oks), 10)
            self.assertTrue(all(oks))
            r_conc = next(x for x in rl.load_living_rules(rp) if x["id"] == "r_conc")
            self.assertEqual(r_conc["proof_count"], 10)
            self.assertEqual(r_conc["wins"], 10)

            # R2-14 & R2-15：論點歸因命中最新建卡；301 筆證據不受 300 筆顯示截斷；無同期基準時 excess_pct 嚴格為 None
            lp = tdp / "th_301.json"
            lp.write_text(json.dumps({
                "entries": [
                    {"id": "new", "code": "3017", "created_at": "2019-12-10", "rule_ids": ["new"]},
                    {"id": "old", "code": "3017", "created_at": "2019-11-01", "rule_ids": ["old"]},
                ]
            }), encoding="utf-8")
            recs = [
                {
                    "date": (dt.date(2020, 1, 1) + dt.timedelta(days=2 * i + j)).isoformat(),
                    "code": "3017", "side": side, "shares": 100.0, "price": px, "fee": 0.0, "tax": 0.0,
                }
                for i in range(301)
                for j, side, px in ((0, "BUY", 100.0), (1, "SELL", 105.0))
            ]
            rep = tr_mod.analyze_trade_records(recs, store=st_c, ledger_path=lp, n_bootstrap=32)
            self.assertEqual(list(rep["rule_attribution"].keys()), ["new"])
            self.assertEqual(rep["rule_attribution"]["new"]["closed_lots_count"], 301)
            batch = tr_mod.derive_rule_evidence_from_review(rep)
            self.assertEqual(len(batch), 301)
            self.assertIsNone(batch[0]["excess_pct"])

            # 有同期 0050 報價時，excess_pct 須為真實超額報酬（ret_pct - bm_0050_ret_pct）
            st_bm = _seed_store()
            recs_bm = [
                {"date": "2026-09-01", "code": "3017", "side": "BUY", "shares": 1000.0, "price": 600.0, "fee": 0.0, "tax": 0.0},
                {"date": "2026-11-26", "code": "3017", "side": "SELL", "shares": 1000.0, "price": 690.0, "fee": 0.0, "tax": 0.0},
            ]
            rep_bm = tr_mod.analyze_trade_records(recs_bm, store=st_bm, ledger_path=lp, n_bootstrap=32)
            batch_bm = tr_mod.derive_rule_evidence_from_review(rep_bm)
            self.assertEqual(len(batch_bm), 1)
            # 3017 +15.0% vs 0050 (180->189 = +5.0%) => 超額 +10.0%
            self.assertAlmostEqual(float(batch_bm[0]["excess_pct"]), 10.0, places=1)

            # R3-3：跨日平倉但出場日缺 0050 報價時，不可命中進場同日報價而算出 0% 假基準
            st_bm.upsert("market_quotes", [{"code": "3017", "date": "2026-09-02", "market": "sii", "close": 660.0, "src": "test"}])
            recs_no_ex_bm = [
                {"date": "2026-09-01", "code": "3017", "side": "BUY", "shares": 1000.0, "price": 600.0, "fee": 0.0, "tax": 0.0},
                {"date": "2026-09-02", "code": "3017", "side": "SELL", "shares": 1000.0, "price": 660.0, "fee": 0.0, "tax": 0.0},
            ]
            rep_no_bm = tr_mod.analyze_trade_records(recs_no_ex_bm, store=st_bm, ledger_path=lp, n_bootstrap=32)
            self.assertIsNone(rep_no_bm["closed_lots"][0]["bm_0050_ret_pct"])
            self.assertIsNone(tr_mod.derive_rule_evidence_from_review(rep_no_bm)[0]["excess_pct"])

            # R3-4：語法合法但結構損壞之 JSON 帳本（缺 id 規則、缺 entries 鍵）須 fail-closed 拒寫並保留原資料
            bad_struct_r = tdp / "bad_struct_r.json"
            bad_struct_r.write_text('{"rules":[{"name":"recover_me","history":[1]}]}', encoding="utf-8")
            self.assertFalse(rl.add_living_rule(name="x", rule_text="x", source_quote="q", rule_id="r", path=bad_struct_r)["ok"])
            self.assertIn("recover_me", bad_struct_r.read_text(encoding="utf-8"))

            bad_struct_t = tdp / "bad_struct_t.json"
            bad_struct_t.write_text('{"entry":[{"id":"recover_me"}]}', encoding="utf-8")
            self.assertFalse(rl.add_thesis_entry(st_bm, code="3017", thesis="x", path=bad_struct_t)["ok"])
            self.assertIn("recover_me", bad_struct_t.read_text(encoding="utf-8"))

            # R3-5：IC 同步單次原子寫入，寫入中斷失敗後重試絕不重複計數（12 期仍是 12 期）
            retry_p = tdp / "retry_atomic.json"
            rl.add_living_rule(name="r", rule_text="r", source_quote="q", rule_id="r", linked_factor="x", path=retry_p)
            real_write = rl._atomic_write_json

            def _fail_on_sync(p_w: Path, data_w: dict) -> None:
                if data_w["rules"][0].get("last_synced_ic_key"):
                    raise OSError("disk full")
                real_write(p_w, data_w)

            card_12 = {"factors": [{"factor": "x", "periods": 12, "mean_ic": -0.05, "icir": -0.3}]}
            with patch.object(rl, "_atomic_write_json", _fail_on_sync), self.assertRaises(OSError):
                rl.sync_ic_scorecard_to_rules(card_12, path=retry_p)
            self.assertEqual(rl.load_living_rules(retry_p)[0]["proof_count"], 0)
            rl.sync_ic_scorecard_to_rules(card_12, path=retry_p)
            self.assertEqual(rl.load_living_rules(retry_p)[0]["proof_count"], 12)
            self.assertEqual(rl.load_living_rules(retry_p)[0]["decay_state"], "active")

            # R3-6：純文字備忘（neutral memo）不得借用舊量化數據重複推進衰退狀態
            memo_p = tdp / "memo_safe.json"
            rl.add_living_rule(name="r", rule_text="r", source_quote="q", rule_id="r", linked_factor="x", path=memo_p)
            rl.sync_ic_scorecard_to_rules({"factors": [{"factor": "x", "periods": 15, "mean_ic": -0.05, "icir": -0.3}]}, path=memo_p)
            self.assertEqual(rl.load_living_rules(memo_p)[0]["decay_state"], "monitoring")
            for _ in range(3):
                rl.record_rule_evidence("r", evidence_quote="純人工觀察備忘", path=memo_p)
            self.assertEqual(rl.load_living_rules(memo_p)[0]["decay_state"], "monitoring")

            # R3-7：舊版帳本誤將 icir 寫入 rolling_sharpe 時，同步計分卡須自動清回 None 並遷移為 rolling_icir
            leg_p = tdp / "legacy_icir.json"
            leg_p.write_text(json.dumps({
                "rules": [{
                    "id": "factor_x", "name": "舊版因子", "category": "screening", "rule_text": "x",
                    "source_quote": "legacy", "evidence_type": "EXTRACTED", "linked_factor": "x",
                    "proof_count": 15, "wins": 0, "losses": 0, "rolling_ic": -0.05, "rolling_sharpe": -0.3,
                    "consecutive_weak": 1, "confidence": 0.5, "decay_state": "monitoring",
                    "last_synced_ic_key": "x:15:-0.05:-0.3", "last_synced_ic_periods": 15,
                    "history": [{"source": "ic_scorecard", "rolling_ic": -0.05, "rolling_sharpe": -0.3}],
                }]
            }, ensure_ascii=False), encoding="utf-8")
            rl.sync_ic_scorecard_to_rules({"factors": [{"factor": "x", "periods": 15, "mean_ic": -0.05, "icir": -0.3}]}, path=leg_p)
            m0 = rl.load_living_rules(leg_p)[0]
            self.assertEqual(m0["rolling_icir"], -0.3)
            self.assertIsNone(m0["rolling_sharpe"])
            rl.sync_ic_scorecard_to_rules({"factors": [{"factor": "x", "periods": 16, "mean_ic": 0.06, "icir": 0.8}]}, path=leg_p)
            m1 = rl.load_living_rules(leg_p)[0]
            self.assertEqual(m1["rolling_icir"], 0.8)
            self.assertIsNone(m1["rolling_sharpe"])
            self.assertEqual(m1["decay_state"], "active")

            # R3-8：sync_backtest_to_rule 須準確區分 0 筆交易（+0）與 sim_engine.trade_summary.closed_trades
            zero_sig = ss_mod.run_custom_signals(panel, np.zeros_like(m), spec, include_cost_stress=False, n_boot=32)
            z_p = tdp / "zero_bt.json"
            rl.add_living_rule(name="z", rule_text="z", source_quote="q", rule_id="z", path=z_p)
            rl.sync_backtest_to_rule("z", zero_sig, path=z_p)
            self.assertEqual(rl.load_living_rules(z_p)[0]["proof_count"], 0)

            sim_bt_p = tdp / "sim_bt.json"
            rl.add_living_rule(name="sb", rule_text="sb", source_quote="q", rule_id="sb", path=sim_bt_p)
            panel.rev_yoy[:] = 30.0
            sim_spec = sim_mod.SimSpec(
                preset="custom", start_date=panel.dates[0], end_date=panel.dates[-1],
                rebalance="weekly", min_avg_turnover_m=0.0, take_profit_pct=1.0,
            )
            bt_res = sim_mod.run_backtest(st_c, sim_spec, panel=panel, include_stress_gates=False, include_robustness_scan=False)
            closed_n = int(bt_res["trade_summary"]["closed_trades"])
            self.assertGreater(closed_n, 1)
            rl.sync_backtest_to_rule("sb", bt_res, path=sim_bt_p)
            self.assertEqual(rl.load_living_rules(sim_bt_p)[0]["proof_count"], min(closed_n, 200))
            st_c.db.close()
            st_bm.db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
