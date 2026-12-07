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

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import debate as db_mod
from holdings import research_lab as rl
from holdings import trade_review as tr_mod
from holdings.store import Store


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
