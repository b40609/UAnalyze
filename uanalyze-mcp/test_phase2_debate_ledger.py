"""Phase 2 離線單元測試：防繞過淨化、雙層卷宗非指令條款、分離角色思辨、最小數字核對與論點帳本對 0050 超額結算。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from holdings.debate import (
    DATA_ONLY_CLAUSE,
    assert_clean_debate,
    attach_debates,
    audit_debate_numbers,
    build_debate_dossier,
    normalize_for_compliance,
    run_debate_for_code,
)
from holdings.research_lab import (
    add_thesis_entry,
    audit_thesis_ledger,
    format_ledger_markdown,
    stock_debate,
)
from holdings.share import sanitize_for_share
from holdings.source_tier import TIER_PUBLIC, TIER_UA_AI, TIER_UA_DATA
from holdings.store import Store


def _seed_store_with_0050() -> Store:
    st = Store(":memory:")
    st.upsert("names", [
        {"code": "3017", "market": "sii", "name": "奇鋐"},
        {"code": "0050", "market": "sii", "name": "元大台灣50"},
    ])
    st.upsert("prices", [
        {"code": "3017", "date": "2026-10-01", "open": 600, "high": 610, "low": 595, "close": 600.0, "volume": 5000, "src": "test"},
        {"code": "3017", "date": "2026-11-26", "open": 680, "high": 695, "low": 675, "close": 690.0, "volume": 6000, "src": "test"},
        {"code": "0050", "date": "2026-10-01", "open": 180, "high": 181, "low": 179, "close": 180.0, "volume": 10000, "src": "test"},
        {"code": "0050", "date": "2026-11-26", "open": 188, "high": 190, "low": 187, "close": 189.0, "volume": 12000, "src": "test"},
    ])
    st.upsert("per", [
        {"code": "3017", "date": "2026-11-26", "pe": 22.5, "pb": 7.2, "yield": 1.5, "src": "test"},
    ])
    st.upsert("revenue", [
        {"code": "3017", "date": "2026-10", "revenue": 85e5, "yoy": 35.0, "mom": 4.2, "cum_yoy": 42.5, "industry": "電腦及週邊設備業", "src": "test"},
    ])
    fm_rows = []
    for yr in (2025, 2026):
        for q in (1, 2, 3, 4):
            if yr == 2026 and q == 4:
                continue
            fm_rows.append({
                "code": "3017", "date": f"{yr}Q{q}", "market": "sii", "sector_type": "general",
                "revenue_q": 220e5, "cogs_q": 165e5, "gross_q": 55e5, "opex_q": 22e5,
                "op_inc_q": 33e5, "non_op_q": 1e5, "pretax_q": 34e5, "net_parent_q": 27e5,
                "eps_q": 7.5, "equity_parent": 350e5, "total_assets": 600e5, "total_liab": 250e5,
                "current_assets": 300e5, "current_liab": 150e5, "nav_per_share": 95.0, "src": "test",
            })
    st.upsert("fin_market", fm_rows)
    return st


class TestPhase2DebateAndLedger(unittest.TestCase):
    def test_compliance_blocks_obfuscated_and_simplified_chinese_phrases(self):
        # P1-2a：驗證所有 10+ 種拆字、換行、Tab、星號、頓號、刪除線、Hangul 填充字、全形與簡體變體全攔
        obfuscated = [
            "近期建\u200b議 買 進此股",
            "给出目标价 800 元并强烈推荐加仓",
            "目.標.價上看 900",
            "強\n力\t買進",
            "建*議*買*進",
            "停、損、價 500",
            "目\u0336標\u0336價",
            "建\u3164議\u3164賣\u3164出",
            "强力买进",
            "停损价",
            "减码并续抱",
            "摊平或出清",
        ]
        for s in obfuscated:
            with self.assertRaises(ValueError, msg=f"應攔截繞過字串：{s!r}"):
                assert_clean_debate({"note": s})
        # 正規合法客觀語句放行
        assert_clean_debate({"note": "反推 DCF 隱含成長 18.5%，估值區間介於歷史 50%～75% 分位。"})
        self.assertIn("買進", normalize_for_compliance("买 入"))

    def test_dossier_has_data_only_clause_and_number_fidelity_audit(self):
        card = {
            "code": "3017",
            "name": "奇鋐",
            "close": 690.0,
            "close_date": "2026-11-26",
            "revenue": {"cum_yoy": 42.5, "yoy": -11.4},
            "fin_market": {"gross_margin_q": 25.0, "cyclical_peak_warning": True},
            "dcf": {"implied": 18.4, "consensus_cagr": 28.5},
        }
        dossier = build_debate_dossier(card)
        self.assertEqual(dossier["_data_only_clause"], DATA_ONLY_CLAUSE)
        self.assertIn("public_official", dossier["_source_layers"])
        self.assertIn("dcf", dossier["_source_layers"]["ua_private_data"])
        self.assertTrue(any("循環" in f for f in dossier["_mandatory_risk_flags"]))

        clean_out = {
            "key_debate": "現價 690 元隱含成長 18.4% 對比累計營收年增 42.5%，單月年減 11.4%。",
            "bull": [{"point": "累計營收年增 42.5%，毛利率 25.0%。", "cite": "revenue.cum_yoy"}],
            "bear": [{"point": "須留意循環高峰風險與估值倍數壓力。", "cite": "fin_market"}],
            "the_crux": {"bull_trigger": "毛利率守穩 25.0%"},
        }
        a_ok = audit_debate_numbers(clean_out, dossier)
        self.assertTrue(a_ok["ok"], f"合法數字誤報：{a_ok}")

        # P1-2b：白名單已移除（50%）、日期字串不當憑據（26倍）、the_crux 必檢、正負號不可顛倒
        hallucinated = {
            "key_debate": "毛利率 50% 且本益比 26倍，單月營收年增 +11.4%。",
            "bull": [{"point": "訂單成長 137.2%", "cite": "臆測"}],
            "bear": [],
            "the_crux": {"bear_trigger": "毛利率跌破 19.3%"},
        }
        a_bad = audit_debate_numbers(hallucinated, dossier)
        self.assertFalse(a_bad["ok"])
        for tok in ("50%", "26倍", "+11.4%", "137.2%", "19.3%"):
            self.assertIn(tok, a_bad["ungrounded_numbers"], f"應抓出捏造或反號數字：{tok}")

    def test_p0_source_tier_prevents_ua_extras_debate_leak_in_share(self):
        # P0-1：卷宗含 ua_extras 的 AI 辯論必須帶 ua_private_ai_summary，經 sanitize_for_share 後絕不得外流任何文字
        rows = [{"code": "3017", "name": "奇鋐", "weight": 20.0, "m": {}, "card": {"revenue": {"cum_yoy": 30.0}}}]
        debates = {
            "3017": {
                "mode": "ic_debate",
                "source_tier": TIER_UA_AI,
                "stance": "PRIVATE_AI_SUMMARY_LEAK_TOKEN",
                "key_debate": "PRIVATE_AI_SUMMARY_KEY_DEBATE",
                "bull": [{"point": "PRIVATE_AI_BULL", "cite": "ua_extras"}],
                "bear": [],
            }
        }
        summary = attach_debates(rows, debates)
        self.assertEqual(summary[0]["source_tier"], TIER_UA_AI)

        data = {"title": "測試", "rows": rows, "debates": summary, "changes": [], "watch": []}
        for pub in (True, False):
            clean = sanitize_for_share(data, public_only=pub)
            blob = json.dumps(clean, ensure_ascii=False)
            self.assertNotIn("PRIVATE_AI_SUMMARY_LEAK_TOKEN", blob)
            self.assertNotIn("PRIVATE_AI_SUMMARY_KEY_DEBATE", blob)
            self.assertEqual(clean["rows"][0]["debate"]["mode"], "data_draft")
            self.assertEqual(clean["rows"][0]["debate"]["source_tier"], TIER_PUBLIC)

    def test_split_bear_and_three_role_isolated_calls(self):
        st = _seed_store_with_0050()
        calls: list[str] = []

        def fake_caller(prompt: str) -> dict:
            calls.append(prompt)
            if "反方挑刺研究員" in prompt:
                return {
                    "competitive_threats": "同業擴產壓縮毛利 25.0%",
                    "bear": [{"point": "毛利率 25.0% 面臨同業競爭", "cite": "fin_market"}],
                    "bear_rebuttal_note": "聚焦毛利延續性",
                }
            if "多方分析師" in prompt and "看不到空方" in prompt:
                return {"theme_tags": ["散熱"], "industry_position": "水冷模組廠", "bull": [{"point": "累計營收年增 42.5%", "cite": "revenue"}]}
            if "空方做空研究員" in prompt and "看不到多方" in prompt:
                return {"competitive_threats": "同業競爭", "bear": [{"point": "股價 690 元波動風險", "cite": "close"}]}
            if "風控長與主席" in prompt:
                return {
                    "stance": "多空分歧（重裁決）",
                    "key_debate": "成長 42.5% 與估值拉鋸",
                    "risk_officer": {"verdict": "中性觀察", "note": "追蹤毛利 25.0% 與營收", "cite": "fin_market"},
                    "the_crux": {"metric": "毛利率", "timeline": "下季", "bull_trigger": "維持 25.0%", "bear_trigger": "毛利下滑"},
                    "plain": {"why_watch": "營收成長快", "pro": "營收年增 42.5%", "con": "同業競爭", "watch_next": "看下月營收"},
                }
            return {
                "theme_tags": ["散熱"],
                "industry_position": "散熱供應鏈",
                "competitive_threats": "初版競爭",
                "stance": "多空分歧",
                "key_debate": "成長 42.5% 能否延續",
                "bull": [{"point": "累計營收年增 42.5%", "cite": "revenue"}],
                "bear": [{"point": "初版風險", "cite": "fin_market"}],
                "risk_officer": {"verdict": "追蹤", "note": "監控毛利 25.0%", "cite": "fin_market"},
                "the_crux": {"metric": "毛利率", "timeline": "下季", "bull_trigger": "續升", "bear_trigger": "下滑"},
                "plain": {"why_watch": "成長", "pro": "成長", "con": "波動", "watch_next": "月營收"},
            }

        # Step 2B (P1-2c)：split_bear 含主呼叫 + 隔離反方 + 基於新空方重做裁決 = 3 次，且保留 bear_initial 並標 source_tier
        res_2b = run_debate_for_code("3017", store=st, mode="split_bear", caller=fake_caller, save=False)
        self.assertEqual(len(calls), 3)
        self.assertEqual(res_2b["debate_protocol"], "split_bear_isolated")
        self.assertEqual(res_2b["stance"], "多空分歧（重裁決）")
        self.assertEqual(res_2b["bear_initial"][0]["point"], "初版風險")
        self.assertEqual(res_2b["bear_rebuttal_note"], "聚焦毛利延續性")
        self.assertEqual(res_2b["source_tier"], TIER_PUBLIC)
        self.assertTrue(res_2b["number_audit"]["ok"], res_2b["number_audit"])

        # Step 2C: three_role 必觸發 3 次隔離呼叫
        calls.clear()
        res_2c = run_debate_for_code("3017", store=st, mode="three_role", caller=fake_caller, save=False)
        self.assertEqual(len(calls), 3)
        self.assertEqual(res_2c["debate_protocol"], "three_role_isolated")
        self.assertTrue(res_2c["number_audit"]["ok"], res_2c["number_audit"])

        # P2-2a：非法 mode 必拋 ValueError
        with self.assertRaises(ValueError):
            run_debate_for_code("3017", store=st, mode="typo_mode", caller=fake_caller, save=False)

    def test_thesis_ledger_excess_return_vs_0050_and_neutral_band(self):
        st = _seed_store_with_0050()
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "ledger.json"
            # 手動寫入一筆 2026-10-01 建卡的紀錄（3017: 600→690 = +15.0%；0050: 180→189 = +5.0% → 超額 +10.0% 領先基準）
            add_res = add_thesis_entry(st, code="3017", thesis="水冷滲透率帶動營收擴張", path=lp)
            self.assertTrue(add_res["ok"])
            # 改寫建卡快照模擬 2026-10-01 進場
            raw = json.loads(lp.read_text(encoding="utf-8"))
            raw["entries"][0]["created_at"] = "2026-10-01"
            raw["entries"][0]["entry_snapshot"]["price"] = 600.0
            raw["entries"][0]["entry_snapshot"]["benchmark_price"] = 180.0
            raw["entries"][0]["entry_snapshot"]["benchmark_code"] = "0050"
            lp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

            aud = audit_thesis_ledger(st, path=lp)
            self.assertEqual(aud["benchmark_code"], "0050")
            ent = aud["entries"][0]
            self.assertAlmostEqual(ent["price_change_pct"], 15.0, places=1)
            self.assertAlmostEqual(ent["benchmark_change_pct"], 5.0, places=1)
            self.assertAlmostEqual(ent["excess_return_pct"], 10.0, places=1)
            self.assertEqual(ent["excess_band"], "領先基準")

            md = format_ledger_markdown(aud)
            self.assertIn("相對 0050 超額 +10.0%", md)
            assert_clean_debate(md)

            # 測試 ±2% 中性帶（+6.2% vs +5.0% → 超額 +1.2% 落入中性帶）
            raw["entries"][0]["entry_snapshot"]["price"] = 650.0  # 690/650 - 1 = +6.2%
            lp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
            aud2 = audit_thesis_ledger(st, path=lp)
            self.assertEqual(aud2["entries"][0]["excess_band"], "中性帶內(±2%)")

            # 驗證 stock_debate 正名 engine_role 並維持合規
            deb = stock_debate(st, "3017")
            self.assertEqual(deb["engine_role"], "deterministic_fact_sheet")
            assert_clean_debate(deb)

            # P1-2d：建卡用 0050，稽核時刪除 0050 只留 TAIEX，絕不可拿 23,100 點除以 180 元
            st.db.execute("DELETE FROM prices WHERE code='0050'")
            st.upsert("taiex", [{"date": "2026-11-26", "open": 23000, "high": 23150, "low": 22950, "close": 23100.0, "src": "test"}])
            aud_no_bm = audit_thesis_ledger(st, path=lp)
            self.assertIsNone(aud_no_bm["entries"][0]["benchmark_change_pct"])
            self.assertIsNone(aud_no_bm["entries"][0]["excess_return_pct"])
            self.assertEqual(aud_no_bm["entries"][0]["excess_band"], "無基準資料")

            # P1-2e：基準停更（2026-10-01 vs 個股 2026-11-26 超過 5 天）必判基準停更
            st.upsert("prices", [{"code": "0050", "date": "2026-10-01", "open": 180, "high": 181, "low": 179, "close": 180.0, "volume": 10000, "src": "test"}])
            aud_stale = audit_thesis_ledger(st, path=lp)
            self.assertIsNone(aud_stale["entries"][0]["excess_return_pct"])
            self.assertIn("基準停更", aud_stale["entries"][0]["excess_band"])

            # P1-2f：期間含官方 crash_adj 還原係數時，自動還原含息報酬
            st.upsert("prices", [{"code": "0050", "date": "2026-11-26", "open": 188, "high": 190, "low": 187, "close": 189.0, "volume": 12000, "src": "test"}])
            st.upsert("crash_adj", [{"code": "3017", "date": "2026-10-15", "kind": "ex_div", "pre_close": 650.0, "ref_price": 620.0, "factor": 650.0 / 620.0, "src": "test"}])
            raw["entries"][0]["entry_snapshot"]["price"] = 600.0
            raw["entries"][0]["entry_snapshot"]["price_date"] = "2026-10-01"
            lp.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
            aud_adj = audit_thesis_ledger(st, path=lp)
            self.assertEqual(aud_adj["entries"][0]["return_basis"], "total_return_adjusted")
            self.assertGreater(aud_adj["entries"][0]["price_change_pct"], 19.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
