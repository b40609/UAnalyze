"""UAnalyze Phase 0 地基止血與信任修復離線回歸測試套件（100% 離線 :memory: / mock）。

涵蓋驗證：
1. PublicHttp / MarketSource 空回應不毒化快取，隔日自動重抓歷史當日空快取，當日空回應自動清除。
2. Store.unified_prices / card.valuation_football_field 52 週股價嚴格排除舊年 crash_prices（不再出現 2008 年 10.0 元）。
3. deep_events.analyze_stock_deep_structure 合約負債佔單季營收 < 5% 不誤判為客製備料訊號。
4. fundamentals.screen_market_fundamentals 預設排除循環／電子通路低 PE 高峰股（顯式 False 或指定該產業才放行）。
5. debate.build_debate_dossier 永遠輸出合法 JSON 且不超過字元預算，略過鍵誠實列於 _omitted_fields。
6. data_integrity.check_table_freshness 日更表新鮮度守衛與 notify.py 斷檔告警整合。
7. paper_runner.main 在路線 B1 子腳本失敗時回傳非零退出碼。
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from public_data import PublicHttp  # noqa: E402
from holdings import card, data_integrity, debate, deep_events, fundamentals, notify, paper_runner  # noqa: E402
from holdings.sources import MarketSource  # noqa: E402
from holdings.store import Store  # noqa: E402


class _FakeResp:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestPhase0Fixes(unittest.TestCase):
    def test_01_empty_response_cache_self_heal_and_today_invalidate(self):
        """模擬 18:30 融資融券未公布拿到空 JSON，隔日不再被 ttl=None 永久鎖死，當日也不留毒快取。"""
        with tempfile.TemporaryDirectory() as td:
            calls: list[str] = []
            payloads = {
                "empty": json.dumps({"stat": "很抱歉，沒有符合條件的資料"}).encode("utf-8"),
                "full": json.dumps({
                    "stat": "OK",
                    "date": "20261125",
                    "tables": [{
                        "fields": ["代號", "名稱", "買進", "賣出", "現金償還", "前日餘額", "今日餘額",
                                   "買進", "賣出", "現券償還", "前日餘額", "今日餘額"],
                        "data": [["2330", "台積電", "10", "5", "0", "100", "105", "1", "0", "0", "20", "21"]],
                    }],
                }).encode("utf-8"),
            }
            mode = {"cur": "empty"}

            def fake_open(req, context=None, timeout=30):
                calls.append(req.full_url)
                return _FakeResp(payloads[mode["cur"]])

            http = PublicHttp(cache_dir=Path(td), opener=fake_open)
            http.retry_delays = ()
            target_d = dt.date(2026, 11, 25)

            # A. 當天（11-25 18:30）抓空 → 回傳 [] 且自動移除當日空快取，同日 21:00 重跑即可抓到
            src_day0 = MarketSource(http=http, today=target_d)
            r0 = src_day0.day("margin", "sii", target_d)
            self.assertEqual(r0, [])
            self.assertEqual(len(list(Path(td).glob("*.bin"))), 0, "當日空回應應自動清除，不應留在快取")

            # B. 模擬既有歷史遺留毒快取：11-25 當日寫入的空快取仍存在磁碟上
            url = "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date=20261125&selectType=ALL&response=json"
            cf = http._cache_file(url, None)
            cf.parent.mkdir(parents=True, exist_ok=True)
            cf.write_bytes(payloads["empty"])
            cf.with_suffix(".json").write_text(
                json.dumps({"url": url, "post": None, "fetched_at": "2026-11-25T18:31:35"}),
                encoding="utf-8",
            )

            # 隔天（11-26）再跑，交易所已公布完整資料 → 必須自動 force_refresh 並拿到真實資料
            mode["cur"] = "full"
            src_day1 = MarketSource(http=http, today=dt.date(2026, 11, 26))
            r1 = src_day1.day("margin", "sii", target_d)
            self.assertEqual(len(r1), 1)
            self.assertEqual(r1[0]["code"], "2330")
            self.assertEqual(r1[0]["margin"], 105.0)

            # 再跑一次應命中覆寫後的永久快取（不再新增 HTTP 請求）
            n_before = len(calls)
            r2 = src_day1.day("margin", "sii", target_d)
            self.assertEqual(len(r2), 1)
            self.assertEqual(len(calls), n_before, "補齊後應命中快取不重複打網")

            # C. 真假日（隔日重抓仍空）：重抓一次後 fetched_at 更新為隔日 > target_d，再跑一次不無限重打
            holiday = dt.date(2026, 11, 24)
            url_h = "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date=20261124&selectType=ALL&response=json"
            cf_h = http._cache_file(url_h, None)
            cf_h.write_bytes(payloads["empty"])
            cf_h.with_suffix(".json").write_text(
                json.dumps({"url": url_h, "post": None, "fetched_at": "2026-11-24T18:30:00"}),
                encoding="utf-8",
            )
            mode["cur"] = "empty"
            c_before = len(calls)
            self.assertEqual(src_day1.day("margin", "sii", holiday), [])
            self.assertEqual(len(calls), c_before + 1)
            # 第二次：fetched_at 已變成 today > holiday，不應再重抓
            self.assertEqual(src_day1.day("margin", "sii", holiday), [])
            self.assertEqual(len(calls), c_before + 1)

    def test_02_52w_football_field_excludes_old_crash_prices(self):
        """3017 模擬：crash_prices 有 2008 年 10.0 元，近 30 日 market_quotes 在 1200～1400 元，w52 絕不得出現 10.0。"""
        st = Store(":memory:")
        st.upsert("names", [{"code": "3017", "market": "sii", "name": "奇鋐"}])
        st.upsert("crash_prices", [
            {"code": "3017", "date": "2008-11-20", "close": 10.0, "src": "crash"},
            {"code": "3017", "date": "2020-03-19", "close": 35.0, "src": "crash"},
        ])
        base_d = dt.date(2026, 10, 1)
        mq_rows = []
        for i in range(30):
            d = (base_d + dt.timedelta(days=i)).isoformat()
            mq_rows.append({"code": "3017", "date": d, "market": "sii", "close": 1200.0 + i * 5.0, "volume": 5000.0, "src": "mq"})
        st.upsert("market_quotes", mq_rows)

        c = {"code": "3017", "close": 1345.0, "lynch": {"class": "快速成長"}}
        ff = card.valuation_football_field(c, st)
        self.assertIsNotNone(ff)
        w52 = next((b for b in ff["bars"] if b["id"] == "w52"), None)
        self.assertIsNotNone(w52)
        self.assertGreaterEqual(w52["low"], 1200.0, f"52 週低點遭到舊年 crash_prices 汙染：{w52}")
        self.assertNotIn("10.0", w52["note"])

    def test_03_contract_liab_materiality_threshold_5pct(self):
        """合約負債佔單季營收 < 5%（如 3017 僅 567 千元）不得誤判為客製備料；>= 5% 才判定。"""
        st = Store(":memory:")
        st.upsert("names", [
            {"code": "3017", "market": "sii", "name": "奇鋐"},
            {"code": "6187", "market": "otc", "name": "萬潤"},
        ])
        # 3017：單季營收 20,000,000 千元，合約負債 61 -> 567 千元（+829.5%，但僅佔營收 0.003%）
        st.upsert("fin", [
            {"code": "3017", "date": "2026Q2", "revenue": 18_000_000, "cogs": 13_000_000, "net_parent": 2_000_000,
             "inventory": 10_000_000, "contract_liab": 61, "src": "test"},
            {"code": "3017", "date": "2026Q3", "revenue": 20_000_000, "cogs": 14_000_000, "net_parent": 2_500_000,
             "inventory": 12_500_000, "contract_liab": 567, "src": "test"},
        ])
        # 6187：單季營收 1,500,000 千元，合約負債 150,000 -> 210,000 千元（+40%，佔營收 14%）
        st.upsert("fin", [
            {"code": "6187", "date": "2026Q2", "revenue": 1_200_000, "cogs": 600_000, "net_parent": 300_000,
             "inventory": 800_000, "contract_liab": 150_000, "src": "test"},
            {"code": "6187", "date": "2026Q3", "revenue": 1_500_000, "cogs": 750_000, "net_parent": 400_000,
             "inventory": 960_000, "contract_liab": 210_000, "src": "test"},
        ])
        res_3017 = deep_events.analyze_stock_deep_structure(st, "3017")
        inv_3017 = res_3017["inventory_section"]
        self.assertFalse(inv_3017["contract_liab_material"])
        self.assertLess(inv_3017["contract_liab_to_rev_pct"], 5.0)
        self.assertIn("不採信為客製備料訊號", inv_3017["verdict"])

        res_6187 = deep_events.analyze_stock_deep_structure(st, "6187")
        inv_6187 = res_6187["inventory_section"]
        self.assertTrue(inv_6187["contract_liab_material"])
        self.assertGreaterEqual(inv_6187["contract_liab_to_rev_pct"], 5.0)
        self.assertIn("客製備料訊號", inv_6187["verdict"])

    def test_04_roic_moat_default_excludes_cyclical_peak(self):
        """roic_moat 預設排除循環高峰股；顯式傳 False 或直接指定循環產業時放行。"""
        st = Store(":memory:")
        st.upsert("names", [
            {"code": "2330", "market": "sii", "name": "台積電"},
            {"code": "3006", "market": "sii", "name": "晶豪科"},
            {"code": "6265", "market": "otc", "name": "方土昶"},
        ])
        quarters = ("2025Q4", "2026Q1", "2026Q2", "2026Q3")
        fm_rows = []
        for c, mkt in (("2330", "sii"), ("3006", "sii"), ("6265", "otc")):
            for q in quarters:
                fm_rows.append({
                    "code": c, "date": q, "market": mkt, "sector_type": "general",
                    "revenue_q": 100000.0, "cogs_q": 50000.0, "gross_q": 50000.0,
                    "opex_q": 10000.0, "op_inc_q": 40000.0, "non_op_q": 0.0,
                    "pretax_q": 40000.0, "net_parent_q": 32000.0, "eps_q": 5.0,
                    "current_assets": 200000.0, "non_current_assets": 200000.0, "total_assets": 400000.0,
                    "current_liab": 50000.0, "non_current_liab": 50000.0, "total_liab": 100000.0,
                    "share_capital": 64000.0, "equity_parent": 300000.0, "equity_total": 300000.0,
                    "nav_per_share": 46.8, "src": "test",
                })
        st.upsert("fin_market", fm_rows)
        st.upsert("revenue", [
            {"code": "2330", "date": "2026-10", "revenue": 100000.0, "yoy": 30.0, "mom": 5.0, "cum_yoy": 30.0, "industry": "半導體業", "src": "test"},
            {"code": "3006", "date": "2026-10", "revenue": 100000.0, "yoy": 40.0, "mom": 5.0, "cum_yoy": 40.0, "industry": "半導體業", "src": "test"},
            {"code": "6265", "date": "2026-10", "revenue": 100000.0, "yoy": 40.0, "mom": 5.0, "cum_yoy": 40.0, "industry": "電子通路業", "src": "test"},
        ])
        st.upsert("per", [
            {"code": "2330", "date": "2026-11-26", "pe": 25.0, "pb": 5.0, "yield": 1.8, "src": "test"},
            {"code": "3006", "date": "2026-11-26", "pe": 3.2, "pb": 1.5, "yield": 2.0, "src": "test"},
            {"code": "6265", "date": "2026-11-26", "pe": 5.0, "pb": 1.5, "yield": 2.0, "src": "test"},
        ])
        st.upsert("market_quotes", [
            {"code": "2330", "date": "2026-11-26", "market": "sii", "close": 1000.0, "volume": 20000.0, "src": "test"},
            {"code": "3006", "date": "2026-11-26", "market": "sii", "close": 80.0, "volume": 10000.0, "src": "test"},
            {"code": "6265", "date": "2026-11-26", "market": "otc", "close": 30.0, "volume": 10000.0, "src": "test"},
        ])

        res_def = fundamentals.screen_market_fundamentals(st, strategy="roic_moat")
        codes_def = {r["code"] for r in res_def["rows"]}
        self.assertIn("2330", codes_def)
        self.assertNotIn("3006", codes_def)
        self.assertNotIn("6265", codes_def)

        res_raw = fundamentals.screen_market_fundamentals(st, strategy="roic_moat", exclude_cyclical_peak=False)
        self.assertEqual({r["code"] for r in res_raw["rows"]}, {"2330", "3006", "6265"})

        # 使用者明確查「電子通路業」時應自動尊重意圖不清空
        res_dist = fundamentals.screen_market_fundamentals(st, strategy="roic_moat", industry="電子通路業")
        self.assertIn("6265", {r["code"] for r in res_dist["rows"]})

    def test_05_debate_dossier_always_valid_json(self):
        """即使輸入 card 超過 40,000 字元，build_debate_dossier 必輸出合法 JSON 且不截斷結構。"""
        huge_card = {
            "code": "3017",
            "name": "奇鋐",
            "industry": "電腦及週邊設備業",
            "close": 1400.0,
            "lynch": {"class": "快速成長", "why": ["高成長"]},
            "dcf": {"implied": 18.5, "base_eps": 35.0},
            "fin_market": {"roic_approx_pct": 32.1},
            "sensitivity": {"rows": [[{"val": i, "diff_pct": i} for i in range(100)] for _ in range(30)]},
            "ua": {"note": "x" * 20000},
        }
        dossier = debate.build_debate_dossier(huge_card, max_chars=2500)
        dumped = json.dumps(dossier, ensure_ascii=False, separators=(",", ":"))
        parsed = json.loads(dumped)
        self.assertLessEqual(len(dumped), 2600)
        self.assertEqual(parsed["code"], "3017")
        self.assertIn("lynch", parsed)
        self.assertIn("dcf", parsed)
        self.assertIn("_omitted_fields", parsed)
        self.assertIn("sensitivity", parsed["_omitted_fields"])

    def test_06_table_freshness_guard_and_notify_alert(self):
        """日更表落後 1 交易日 warn、落後 >= 2 交易日 block，並能觸發 notify 斷檔警報且零禁語。"""
        st = Store(":memory:")
        tdays = ("2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26")
        for d in tdays:
            st.upsert("taiex", [{"date": d, "open": 22000, "high": 22100, "low": 21900, "close": 22050, "src": "test"}])
            st.upsert("tpex_index", [{"date": d, "open": 250, "high": 251, "low": 249, "close": 250.5, "src": "test"}])
            st.upsert("market_quotes", [{"code": "2330", "date": d, "market": "sii", "close": 1000, "volume": 10000, "src": "test"}])
            st.upsert("insti", [{"code": "2330", "date": d, "foreign_net": 100, "trust": 10, "dealer": 5, "total": 115, "src": "test"}])
            st.upsert("per", [{"code": "2330", "date": d, "pe": 20, "pb": 5, "yield": 2, "src": "test"}])
            st.upsert("market_stats", [{"date": d, "taiex_turnover": 3000, "sii_margin_amt": 3000 if d == "2026-11-20" else None, "src": "test"}])
        # margin 停在 11-25（落後 1 交易日 → warn）；sbl 停在 11-20（落後 4 交易日 → block）
        st.upsert("margin", [{"code": "2330", "date": "2026-11-25", "margin": 100, "short": 10, "src": "test"}])
        st.upsert("sbl", [{"code": "2330", "date": "2026-11-20", "sbl_sell": 5, "sbl_bal": 50, "src": "test"}])

        fr = data_integrity.check_table_freshness(st, max_lag_trading_days=1)
        self.assertEqual(fr["status"], "block")
        self.assertIn("sbl", fr["blocked_tables"])
        self.assertIn("market_stats.sii_margin_amt", fr["blocked_tables"])
        self.assertIn("margin", fr["warned_tables"])

        fr_strict = data_integrity.check_table_freshness(st, strict=True)
        self.assertIn("margin", fr_strict["blocked_tables"])

        msg = notify.format_message(None, research=None, prev_state={}, freshness_state=fr)
        self.assertIsNotNone(msg)
        self.assertIn("日更資料表斷檔警報", msg)
        self.assertIn("sbl", msg)
        debate.assert_clean_debate(msg)

        # 同指紋重跑不重複洗版
        _, cur_st = notify.extract_research_signals(None, {}, freshness_state=fr)
        msg2 = notify.format_message(None, research=None, prev_state=cur_st, freshness_state=fr)
        self.assertIsNone(msg2)

    def test_07_paper_runner_nonzero_on_b1_failure(self):
        """當路線 B1 應執行 signal/settle 卻失敗時，paper_runner.main 不得回傳 0。"""
        fake_res = {
            "route_a": {"ok": True},
            "route_b1": {"plan": {"action": "signal", "rev_ym": "2026-11"}, "executed": False, "stderr": "boom"},
        }
        with mock.patch.object(paper_runner, "run_daily", return_value=fake_res), \
             mock.patch.object(paper_runner, "ROUTE_B1_SCRIPT", Path(__file__)):
            rc = paper_runner.main(["--format", "json"])
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
