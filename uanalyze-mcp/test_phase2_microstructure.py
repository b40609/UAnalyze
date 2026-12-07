"""Phase 2 免費台股微結構 4 件套全離線單元與整合測試（0 網路請求、0 修改 private/）。

涵蓋範圍：
1. 選擇權造市商 GEX 引擎（holdings/options_gex.py）：
   - Black-Scholes Put-Call Parity 與 IV 二分法還原精度
   - TXO 月選／週三選／週五選結算日推算
   - TAIFEX JSON/CSV 雙格式 ＋ TWVIX CP950/UTF-8 解析
   - 正／負 Gamma 體制判定、Zero Gamma Level、Call/Put Wall、Max Pain、Charm 與 Store 落盤整合
2. 自營商雙軌聰明錢 Z-Score（holdings/sources.py + holdings/regime.py）：
   - TWSE BFI82U 與 TPEx RWD/OpenAPI 雙格式解析（拆出自行買賣 vs 避險）
   - 樣本不足 15 日誠實降級、滿樣本滾動 Z-Score 與結構分歧偵測、併入 regime_snapshot 與 Markdown
3. 122 家台灣券商分點性格標籤庫與隔日沖倒貨預警（holdings/branches.py + metrics.py + alerts.py + card.py + dossier.py）：
   - 122 家載入、名稱正規化與別名模糊比對
   - 買賣超分點風格佔比與 5 類微結構風險提醒（隔日沖／散戶追高與停損／權證避險／波段鎖碼）
   - 串接 branch_metrics（免 br_daily 即可由 br_top 啟動）、alerts.evaluate 與 build_card
4. 處置股與注意股累計追蹤（holdings/deep_events.py + alerts.py + notify.py + card.py + dossier.py）：
   - 上市 punish/notice/notetrans（含空 Code 哨兵過濾）、上櫃與興櫃處置／注意／注意累計全 7 支解析器
   - 動態狀態分類（upcoming / new_today / active / expiring_today / expired_recent）、撮合週期與證券分類
   - 串接 query_governance_and_events、alerts.evaluate、notify.format_message、card 與 dossier，全數通過零禁語檢查
"""
from __future__ import annotations

import datetime as dt
import json
import math
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import (
    alerts,
    branches,
    card,
    deep_events,
    metrics,
    notify,
    options_gex,
    regime,
    sources,
)
from holdings.debate import assert_clean_debate
from holdings.metrics import branch_metrics
from holdings.store import Store


class TestPhase2OptionsGex(unittest.TestCase):
    def test_01_bs_put_call_parity_and_iv_inversion(self) -> None:
        s, k, t, r, sig = 23000.0, 23200.0, 20.0 / 365.0, 0.015, 0.24
        c = options_gex.bs_price(s, k, t, r, sig, "call")
        p = options_gex.bs_price(s, k, t, r, sig, "put")
        # 歐式選擇權 Put-Call Parity：C - P = S - K * exp(-r*T)
        self.assertAlmostEqual(c - p, s - k * math.exp(-r * t), places=5)

        iv_c = options_gex.implied_volatility(c, s, k, t, r, "call")
        iv_p = options_gex.implied_volatility(p, s, k, t, r, "put")
        self.assertIsNotNone(iv_c)
        self.assertIsNotNone(iv_p)
        self.assertAlmostEqual(iv_c, sig, places=4)
        self.assertAlmostEqual(iv_p, sig, places=4)

        g_call = options_gex.bs_greeks(s, k, t, r, sig, "call")
        g_put = options_gex.bs_greeks(s, k, t, r, sig, "put")
        self.assertAlmostEqual(g_call["gamma"], g_put["gamma"], places=8)
        self.assertAlmostEqual(g_call["delta"] - g_put["delta"], 1.0, places=6)

    def test_02_txo_expiry_parsing(self) -> None:
        # 2026-12 月第 3 個星期三為 2026-12-16
        self.assertEqual(options_gex.parse_txo_expiry_date("202612"), dt.date(2026, 12, 16))
        # 2026-12 第 2 個星期三為 2026-12-09
        self.assertEqual(options_gex.parse_txo_expiry_date("202612W2"), dt.date(2026, 12, 9))
        # 2026-12 第 2 個星期五為 2026-12-11
        self.assertEqual(options_gex.parse_txo_expiry_date("202612F2"), dt.date(2026, 12, 11))
        self.assertIsNone(options_gex.parse_txo_expiry_date("INVALID"))

    def test_03_parse_opt_daily_twvix_and_compute_gex_store_roundtrip(self) -> None:
        # 構造跨 Call/Put 履約價：低檔大 Put Wall (22500)、高檔大 Call Wall (23500)，現貨 23000
        raw_opt = json.dumps([
            {"Date": "20261204", "Contract": "TXO", "ContractMonth(Week)": "202612", "StrikePrice": "22500", "CallPut": "賣權", "Close": "180", "SettlementPrice": "180", "OpenInterest": "28000", "Volume": "5000", "TradingSession": "一般"},
            {"Date": "20261204", "Contract": "TXO", "ContractMonth(Week)": "202612", "StrikePrice": "22800", "CallPut": "賣權", "Close": "260", "SettlementPrice": "260", "OpenInterest": "12000", "Volume": "3000", "TradingSession": "一般"},
            {"Date": "20261204", "Contract": "TXO", "ContractMonth(Week)": "202612", "StrikePrice": "23000", "CallPut": "買權", "Close": "350", "SettlementPrice": "350", "OpenInterest": "15000", "Volume": "4200", "TradingSession": "一般"},
            {"Date": "20261204", "Contract": "TXO", "ContractMonth(Week)": "202612", "StrikePrice": "23000", "CallPut": "賣權", "Close": "340", "SettlementPrice": "340", "OpenInterest": "16000", "Volume": "4100", "TradingSession": "一般"},
            {"Date": "20261204", "Contract": "TXO", "ContractMonth(Week)": "202612", "StrikePrice": "23500", "CallPut": "買權", "Close": "140", "SettlementPrice": "140", "OpenInterest": "32000", "Volume": "6100", "TradingSession": "一般"},
            # 盤後時段與非 TXO 合約應自動濾除
            {"Date": "20261204", "Contract": "TXO", "ContractMonth(Week)": "202612", "StrikePrice": "23500", "CallPut": "買權", "Close": "140", "SettlementPrice": "140", "OpenInterest": "99999", "Volume": "100", "TradingSession": "盤後"},
            {"Date": "20261204", "Contract": "CAO", "ContractMonth(Week)": "202612", "StrikePrice": "190", "CallPut": "買權", "Close": "10", "SettlementPrice": "10", "OpenInterest": "5000", "Volume": "100", "TradingSession": "一般"},
        ], ensure_ascii=False).encode("utf-8")

        raw_twvix = (
            "交易日期\t時間\t臺指選擇權波動率指數\t收盤前1分鐘平均\n"
            "--------\t----\t----\t----\n"
            "20261203\t13450000\t24.10\t24.05\n"
            "20261204\t13450000\t26.50\t26.48\n"
        ).encode("cp950")

        vix_rows = options_gex.parse_taifex_twvix(raw_twvix)
        self.assertEqual(len(vix_rows), 2)
        self.assertEqual(vix_rows[-1]["date"], "2026-12-04")
        self.assertEqual(vix_rows[-1]["twvix"], 26.5)

        d_iso, parsed = options_gex.parse_taifex_opt_daily(raw_opt, contract="TXO")
        self.assertEqual(d_iso, "2026-12-04")
        self.assertEqual(len(parsed), 5)

        class _FakeHttp:
            def fetch(self, url: str, **kw):
                if "DailyMarketReportOpt" in url:
                    return raw_opt, {"url": url}
                if "log2data" in url:
                    return raw_twvix, {"url": url}
                raise AssertionError(f"非預期網址：{url}")

        st = Store(":memory:")
        st.upsert("taiex", [{"date": "2026-12-04", "open": 22950, "high": 23050, "low": 22900, "close": 23000.0, "src": "test"}])
        st.upsert("market_stats", [{"date": "2026-12-04", "vix": 18.5, "src": "existing"}])

        res = options_gex.sync_txo_gex_to_store(st, http=_FakeHttp(), today=dt.date(2026, 12, 4), save_snapshot=False)
        self.assertTrue(res["available"])
        self.assertEqual(res["call_wall"], 23500)
        self.assertEqual(res["put_wall"], 22500)
        self.assertEqual(res["iv_pct"], 26.5)
        self.assertIsNotNone(res["zero_gamma_level"])
        self.assertIsNotNone(res["max_pain"])

        # 確認原有 market_stats 欄位（vix=18.5）未被覆寫為 NULL
        ms_row = dict(st.db.execute("SELECT * FROM market_stats WHERE date='2026-12-04'").fetchone())
        self.assertEqual(ms_row["vix"], 18.5)
        self.assertEqual(ms_row["twvix"], 26.5)
        self.assertEqual(ms_row["txo_call_wall"], 23500)

        loaded = options_gex.load_latest_gex_from_store(st)
        self.assertTrue(loaded["available"])
        self.assertEqual(loaded["put_wall"], 22500)
        md = options_gex.format_gex_markdown(res)
        assert_clean_debate(md)
        self.assertNotIn("$", md)
        st.db.close()


class TestPhase2DealerSmartMoney(unittest.TestCase):
    def test_01_parse_twse_bfi82u_and_tpex_summary(self) -> None:
        raw_bfi = json.dumps({
            "stat": "OK",
            "fields": ["單位名稱", "買進金額", "賣出金額", "買賣差額"],
            "data": [
                ["自營商(自行買賣)", "8,109,054,798", "10,854,915,563", "-2,745,860,765"],
                ["自營商(避險)", "2,485,907,622", "4,661,324,943", "-2,175,417,321"],
                ["投信", "26,343,367,656", "18,938,116,435", "7,405,251,221"],
            ],
        }, ensure_ascii=False).encode("utf-8")
        p_sii = sources.parse_twse_bfi82u(raw_bfi, "2026-12-04", "test://bfi82u")
        self.assertIsNotNone(p_sii)
        self.assertAlmostEqual(p_sii["sii_dealer_prop_bn"], -27.4586, places=4)
        self.assertAlmostEqual(p_sii["sii_dealer_hedge_bn"], -21.7542, places=4)

        raw_tpex_openapi = json.dumps([
            {"Date": "1151204", "Investor": "\u3000自營商(自行買賣)", "PurchaseAmount": "1200000000", "SaleAmount": "1400000000", "Net": "-200000000"},
            {"Date": "1151204", "Investor": "\u3000自營商(避險)", "PurchaseAmount": "2000000000", "SaleAmount": "3000000000", "Net": "-1000000000"},
        ], ensure_ascii=False).encode("utf-8")
        p_otc = sources.parse_tpex_insti_summary(raw_tpex_openapi, "2026-12-04", "test://tpex_openapi")
        self.assertIsNotNone(p_otc)
        self.assertAlmostEqual(p_otc["otc_dealer_prop_bn"], -2.0, places=4)
        self.assertAlmostEqual(p_otc["otc_dealer_hedge_bn"], -10.0, places=4)

        raw_tpex_rwd = json.dumps({
            "tables": [{
                "data": [
                    ["\u3000自營商(自行買賣)", "1,200,000,000", "900,000,000", "300,000,000"],
                    ["\u3000自營商(避險)", "2,000,000,000", "2,500,000,000", "-500,000,000"],
                ]
            }]
        }, ensure_ascii=False).encode("utf-8")
        p_otc2 = sources.parse_tpex_insti_summary(raw_tpex_rwd, "2026-12-04", "test://tpex_rwd")
        self.assertAlmostEqual(p_otc2["otc_dealer_prop_bn"], 3.0, places=4)
        self.assertAlmostEqual(p_otc2["otc_dealer_hedge_bn"], -5.0, places=4)

    def test_02_dealer_zscore_and_regime_integration(self) -> None:
        # 樣本不足 15 日：誠實降級不捏造 Z-Score
        short_rows = [
            {"date": f"2026-11-{i:02d}", "sii_dealer_prop_bn": 2.0, "sii_dealer_hedge_bn": -3.0}
            for i in range(1, 10)
        ]
        res_short = regime.compute_dealer_smart_money(short_rows)
        self.assertTrue(res_short["available"])
        self.assertFalse(res_short["z_available"])
        self.assertIsNone(res_short["composite_z"])

        # 35 日常態後最後 5 日大幅賣超，應觸發顯著緊縮警戒（composite_z <= -1.5）
        st = Store(":memory:")
        base_d = dt.date(2026, 10, 1)
        ms_rows = []
        tx_rows = []
        for i in range(40):
            d_s = (base_d + dt.timedelta(days=i)).isoformat()
            prop = 1.5 if i < 35 else -38.0
            hedge = 2.0 if i < 35 else -55.0
            ms_rows.append({
                "date": d_s,
                "sii_dealer_prop_bn": prop,
                "sii_dealer_hedge_bn": hedge,
                "otc_dealer_prop_bn": 0.5 if i < 35 else -4.0,
                "otc_dealer_hedge_bn": 0.5 if i < 35 else -6.0,
                "txo_net_gex_100m": -15.2 if i == 39 else None,
                "txo_zero_gamma": 23400 if i == 39 else None,
                "txo_call_wall": 24000 if i == 39 else None,
                "txo_put_wall": 22500 if i == 39 else None,
                "txo_max_pain": 23100 if i == 39 else None,
                "twvix": 28.4 if i == 39 else None,
                "vix": 20.0,
                "src": "test",
            })
            tx_rows.append({"date": d_s, "open": 23000, "high": 23100, "low": 22900, "close": 23000.0, "src": "test"})
        st.upsert("market_stats", ms_rows)
        st.upsert("taiex", tx_rows)

        snap = regime.compute_regime_snapshot(st, today=dt.date(2026, 11, 10), save=False)
        d3 = snap["dimensions"]["3_leverage_sentiment"]
        self.assertTrue(d3["options_gex"]["available"])
        self.assertEqual(d3["options_gex"]["regime"], "NEGATIVE_GAMMA")
        self.assertTrue(d3["dealer_smart_money"]["z_available"])
        self.assertLessEqual(d3["dealer_smart_money"]["composite_z"], -1.5)
        md = regime.format_regime_markdown(snap)
        self.assertIn("TXO 造市商 Gamma 曝險", md)
        self.assertIn("自營商雙軌聰明錢", md)
        assert_clean_debate(md)
        st.db.close()


class TestPhase2BrokerPatternsAndDisposition(unittest.TestCase):
    def test_01_broker_patterns_122_and_overnight_alert_pipeline(self) -> None:
        data = branches.load_broker_patterns(reload=True)
        self.assertGreaterEqual(len(data.get("brokers") or []), 100)

        # 名稱正規化與別名模糊查詢
        self.assertIn("散戶", branches.tag_broker("國泰綜合-敦南"))
        self.assertIn("散戶", branches.tag_broker("國泰敦南"))
        self.assertIn("隔日沖", branches.tag_broker("凱基-松山"))
        self.assertIn("避險造市", branches.tag_broker("港商麥格理"))

        # 建立記憶體 DB：不提供 keyinfo（無一年逐日 br_daily），只靠 br_top 1d 應能觸發隔日沖預警
        st = Store(":memory:")
        st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}])
        st.upsert("prices", [
            {"code": "2330", "date": "2026-12-04", "open": 1000, "high": 1020, "low": 995, "close": 1015, "volume": 10000, "src": "test"}
        ])
        st.upsert("br_top", [
            {"code": "2330", "date": "2026-12-04", "period": "1d", "side": "buy", "rank": 1, "branch_id": "9268", "name": "凱基-松山", "buy": 1200, "sell": 100, "net": 1100, "pct": 11.0, "src": "test"},
            {"code": "2330", "date": "2026-12-04", "period": "1d", "side": "buy", "rank": 2, "branch_id": "9692", "name": "富邦-建國", "buy": 600, "sell": 50, "net": 550, "pct": 5.5, "src": "test"},
            {"code": "2330", "date": "2026-12-04", "period": "1d", "side": "buy", "rank": 3, "branch_id": "8888", "name": "國泰-敦南", "buy": 300, "sell": 100, "net": 200, "pct": 2.0, "src": "test"},
            {"code": "2330", "date": "2026-12-04", "period": "1d", "side": "sell", "rank": 1, "branch_id": "1360", "name": "港商麥格理", "buy": 50, "sell": 500, "net": 450, "pct": 4.5, "src": "test"},
        ])
        px = st.adjusted_prices("2330", 30)
        bm = branch_metrics("2330", st, None, px)
        self.assertIn("branch_style", bm)
        bs = bm["branch_style"]
        self.assertGreaterEqual(bs["overnight_buy_pct"], 80.0)
        self.assertGreaterEqual(bs["overnight_vol_ratio_pct"], 15.0)
        self.assertTrue(any("隔日沖倒貨預警" in a for a in bs["alerts"]))
        self.assertTrue(any("散戶集散地" in a for a in bs["alerts"]))
        assert_clean_debate("\n".join(bs["alerts"]))

        # 驗證 alerts.evaluate 觸發 branch_overnight_warn
        al_list = alerts.evaluate({"code": "2330", "name": "台積電", "m": bm})
        self.assertTrue(any(a["rule"] == "branch_overnight_warn" for a in al_list))

        # 驗證 build_card 與 Markdown 納入微結構警示
        c = card.build_card("2330", st, m=bm, allow_ua=False)
        self.assertIn("microstructure", c)
        md_c = card.to_markdown(c, mode="pro")
        self.assertIn("台股微結構風險提醒", md_c)
        self.assertIn("隔日沖倒貨預警", md_c)
        assert_clean_debate(md_c)
        st.db.close()

    def test_02_disposition_and_attention_accum_end_to_end(self) -> None:
        raw_twse_disp = json.dumps([{
            "Date": "1151203", "Code": "2313", "Name": "華通",
            "DispositionPeriod": "115/12/04～115/12/10", "ReasonsOfDisposition": "連續三次",
            "DispositionMeasures": "第一次處置", "Detail": "約每五分鐘撮合一次，單筆10張或累積30張預收",
        }], ensure_ascii=False).encode("utf-8")
        raw_tpex_disp = json.dumps([{
            "Date": "1151204", "SecuritiesCompanyCode": "3441", "CompanyName": "聯一光",
            "DispositionPeriod": "1151207~1151215", "DispositionReasons": "連續5個營業日",
            "DisposalCondition": "約每二十分鐘撮合一次，所有委託收取全部價金",
        }], ensure_ascii=False).encode("utf-8")
        raw_esb_disp = json.dumps([{
            "公布日期": "1151203", "證券代號": "7965", "證券名稱": "昆桐",
            "處置起訖時間": "1151204~1151207", "處置原因": "最近6日內4日注意",
            "處置內容": "單筆達10仟股或多筆累積達30仟股收取全部價金",
        }], ensure_ascii=False).encode("utf-8")
        # 含空 Code 哨兵列（TWSE notice 無資料時真實行為）
        raw_twse_notice = json.dumps([
            {"Number": "0", "Code": "", "Name": "", "Date": "", "TradingInfoForAttention": ""},
            {"Number": "2", "Code": "6187", "Name": "萬潤", "Date": "1151204", "TradingInfoForAttention": "六日漲幅達標", "ClosingPrice": "420", "PE": "35"},
        ], ensure_ascii=False).encode("utf-8")
        raw_twse_accum = json.dumps([{
            "Code": "4576", "Name": "大銀微系統",
            "RecentlyMetAttentionSecuritiesCriteria": "115年12月3日至115年12月4日連續二次",
        }], ensure_ascii=False).encode("utf-8")
        raw_tpex_accum = json.dumps([{
            "Date": "20261204", "SecuritiesCompanyCode": "3105", "CompanyName": "穩懋",
            "AccumulationSituation": "115年12月03日至115年12月04日連續二次",
        }], ensure_ascii=False).encode("utf-8")

        p_twse = deep_events.parse_twse_disposition(raw_twse_disp, "test://punish")
        p_tpex = deep_events.parse_tpex_disposition(raw_tpex_disp, "test://tpex_disp", market="otc")
        p_esb = deep_events.parse_tpex_disposition(raw_esb_disp, "test://esb_disp", market="esb")
        p_not = deep_events.parse_twse_attention(raw_twse_notice, "test://notice")
        p_acc1 = deep_events.parse_twse_attention_accum(raw_twse_accum, "test://notetrans", asof="2026-12-04")
        p_acc2 = deep_events.parse_tpex_attention_accum(raw_tpex_accum, "test://tpex_note", asof="2026-12-04")

        self.assertEqual(len(p_twse), 1)
        self.assertEqual(len(p_tpex), 1)
        self.assertEqual(len(p_esb), 1)
        self.assertEqual(len(p_not), 1)  # 空哨兵已濾除
        self.assertEqual(p_acc1[0]["event_date"], "2026-12-04")
        self.assertEqual(p_acc2[0]["event_date"], "2026-12-04")

        st = Store(":memory:")
        st.upsert("names", [
            {"code": "2313", "market": "sii", "name": "華通"},
            {"code": "3441", "market": "otc", "name": "聯一光"},
            {"code": "7965", "market": "esb", "name": "昆桐"},
            {"code": "4576", "market": "sii", "name": "大銀微系統"},
        ])
        st.upsert("corporate_events", p_twse + p_tpex + p_esb + p_not + p_acc1 + p_acc2)

        # 以 2026-12-06 檢視：2313 處置中、3441 即將處置、4576 注意累計警戒
        q_2313 = deep_events.query_governance_and_events(st, code="2313", today=dt.date(2026, 12, 6))
        self.assertEqual(q_2313["disposition_flag_code"], "active")
        self.assertIn("約每5分鐘", q_2313["disposition_status"])

        q_3441 = deep_events.query_governance_and_events(st, code="3441", today=dt.date(2026, 12, 6))
        self.assertEqual(q_3441["disposition_flag_code"], "upcoming")
        self.assertIn("約每20分鐘", q_3441["disposition_status"])

        q_7965_exp = deep_events.query_governance_and_events(st, code="7965", today=dt.date(2026, 12, 7))
        self.assertEqual(q_7965_exp["disposition_flag_code"], "expiring_today")

        q_4576 = deep_events.query_governance_and_events(st, code="4576", today=dt.date(2026, 12, 6))
        self.assertEqual(q_4576["disposition_flag_code"], "attention_accum")

        q_mkt = deep_events.query_governance_and_events(st, today=dt.date(2026, 12, 6))
        self.assertEqual(q_mkt["disposition_summary"]["counts"]["active"], 2)  # 2313 + 7965
        self.assertEqual(q_mkt["disposition_summary"]["counts"]["upcoming"], 1)  # 3441
        self.assertEqual(len(q_mkt["attention_accum_alerts"]), 2)
        md_mkt = deep_events.format_governance_markdown(q_mkt)
        self.assertIn("處置股（分盤交易）與注意累計警戒", md_mkt)
        assert_clean_debate(md_mkt)

        # 驗證 alerts + notify 盤後例外推播
        disp_m = {
            "disposition": {
                "flag_code": q_2313["disposition_flag_code"],
                "status": q_2313["disposition_status"],
                "date": "2026-12-04",
                "src": "test://punish",
            }
        }
        al_disp = alerts.evaluate({"code": "2313", "name": "華通", "m": disp_m})
        self.assertTrue(any(a["rule"] == "disposition_status" for a in al_disp))
        msg = notify.format_message({
            "last_trading_day": "2026-12-06",
            "rows": [{"code": "2313", "name": "華通", "m": disp_m}],
            "changes": al_disp,
        })
        self.assertIsNotNone(msg)
        self.assertIn("處置", msg)
        assert_clean_debate(msg)
        st.db.close()

    def test_06_review_regressions_expired_gex_future_twvix_dealer_days_branch_vol_and_disposition_pit(self) -> None:
        """跨家審查第 1 輪 6 項 Phase 2 缺陷防回歸測試（#9～#14 全覆蓋）。"""
        from unittest.mock import Mock, patch

        # #9：13:45 盤後快照必須剔除當日 13:30 已結算到期合約，不得扭曲 Net GEX 或反轉體制
        expired_call = {
            "date": "2026-12-16", "contract_month": "202612",
            "expiry": dt.date(2026, 12, 16), "strike": 23000.0, "oi": 10000, "option_type": "call",
        }
        active_put = {
            "date": "2026-12-16", "contract_month": "202701",
            "expiry": dt.date(2027, 1, 20), "strike": 23000.0, "oi": 100, "option_type": "put",
        }
        g_with = options_gex.compute_txo_gex([expired_call, active_put], spot=23000.0, iv_pct=20.0)
        g_only = options_gex.compute_txo_gex([active_put], spot=23000.0, iv_pct=20.0)
        self.assertEqual(g_with["total_oi"], 100)
        self.assertEqual(g_with["expired_rows_excluded"], 1)
        self.assertEqual(g_with["regime"], g_only["regime"])
        self.assertAlmostEqual(g_with["net_gex_100m"], g_only["net_gex_100m"], places=4)

        # #10：fetch_txo_gex 不得採用晚於快照日之未來 TWVIX
        q_opt = {
            "Contract": "TXO", "ContractMonth": "202701", "StrikePrice": "23000",
            "OpenInterest": "100", "CallPut": "Call", "Date": "20261216",
        }
        fake_http = Mock()
        fake_http.fetch.return_value = (json.dumps([q_opt]).encode(), "mock")
        with patch.object(options_gex, "fetch_latest_twvix", return_value=[{"date": "2026-12-17", "twvix": 22.0}]):
            g_fut = options_gex.fetch_txo_gex(http=fake_http, spot=23000.0)
            self.assertFalse(g_fut["available"])
            self.assertNotIn("2026-12-17", str(g_fut))

        # #11：自營商雙軌不足 5/20 日不得冒稱 5D/20D 或發結構分歧；當日缺上櫃不得標示「上市＋上櫃合計」
        d1 = regime.compute_dealer_smart_money([
            {"date": "2026-12-01", "sii_dealer_prop_bn": 11.0, "sii_dealer_hedge_bn": -31.0}
        ])
        self.assertIsNone(d1["prop_5d_bn"])
        self.assertIsNone(d1["hedge_5d_bn"])
        self.assertIsNone(d1["divergence_note"])
        d10 = regime.compute_dealer_smart_money([
            {
                "date": f"2026-12-{i:02d}",
                "sii_dealer_prop_bn": 11.0,
                "sii_dealer_hedge_bn": -31.0,
                "otc_dealer_prop_bn": 10.0 if i < 10 else None,
            }
            for i in range(1, 11)
        ])
        self.assertNotEqual(d10["basis"], "上市＋上櫃合計")
        self.assertIsNone(d10["prop_20d_bn"])

        # #12：分點當日缺成交量時嚴禁偷借次日成交量作分母
        st = Store(":memory:")
        for idx, (nm, net) in enumerate([("未分類測試分點", 900), ("凱基台北", 100)], 1):
            st.upsert("br_top", [{
                "code": "2330", "date": "2026-12-01", "period": "1d", "side": "buy",
                "rank": idx, "branch_id": str(idx), "name": nm, "net": net, "src": "test",
            }])
        bm_no_px = metrics.branch_metrics("2330", st, None, [])["branch_style"]
        bm_next_px = metrics.branch_metrics("2330", st, None, [{"date": "2026-12-02", "volume": 1000}])["branch_style"]
        self.assertIsNone(bm_no_px["overnight_vol_ratio_pct"])
        self.assertIsNone(bm_next_px["overnight_vol_ratio_pct"])
        self.assertEqual(len(bm_next_px["alerts"]), 0)
        st.db.close()

        # #13、#14：ISO 跨年處置期間不拆斷連字號；歷史查詢嚴格過濾晚於 ref_date 之未來公告日
        es_iso = deep_events.parse_twse_disposition(
            json.dumps([{"Code": "2330", "Date": "1151225", "DispositionPeriod": "2026-12-28～2027-01-08"}]).encode(),
            "fixture",
        )
        self.assertEqual(len(es_iso), 1)
        self.assertEqual(len(deep_events.classify_disposition_records(es_iso, dt.date(2026, 12, 30))["active"]), 1)

        es_roc = deep_events.parse_twse_disposition(
            json.dumps([{"Code": "2330", "Date": "1151225", "DispositionPeriod": "115/12/28～116/01/08"}]).encode(),
            "fixture",
        )
        self.assertEqual(len(deep_events.classify_disposition_records(es_roc, dt.date(2026, 12, 1))["upcoming"]), 0)
        self.assertEqual(len(deep_events.classify_disposition_records(es_roc, dt.date(2026, 12, 25))["upcoming"]), 1)

        # R2-7：最後一日僅有自行部位、缺避險部位時，避險 1D/5D/20D 不得往前借用前一日，口徑亦不得稱「上市＋上櫃合計」
        rows_21 = [
            {
                "date": f"2026-11-{i:02d}",
                "sii_dealer_prop_bn": 1.0,
                "sii_dealer_hedge_bn": 2.0,
                "otc_dealer_prop_bn": 0.0,
                "otc_dealer_hedge_bn": 0.0,
            }
            for i in range(1, 22)
        ]
        rows_21[-1]["sii_dealer_hedge_bn"] = None
        rows_21[-1]["otc_dealer_hedge_bn"] = None
        d21 = regime.compute_dealer_smart_money(rows_21)
        self.assertEqual(d21["date"], "2026-11-21")
        self.assertIsNone(d21["hedge_1d_bn"])
        self.assertIsNone(d21["hedge_5d_bn"])
        self.assertIsNone(d21["hedge_20d_bn"])
        self.assertNotEqual(d21["basis"], "上市＋上櫃合計")

        # R3-2：末日僅有上櫃資料、上市兩欄皆缺時，仍須以該末日為基準日，不得刪列而往前借前一天
        rows_20 = [
            {
                "date": f"2026-11-{i:02d}",
                "sii_dealer_prop_bn": 1.0,
                "sii_dealer_hedge_bn": 2.0,
                "otc_dealer_prop_bn": 1.0,
                "otc_dealer_hedge_bn": 1.0,
            }
            for i in range(1, 21)
        ]
        d_otc_only = regime.compute_dealer_smart_money(rows_20 + [{"date": "2026-11-21", "otc_dealer_prop_bn": 1.0}])
        self.assertEqual(d_otc_only["date"], "2026-11-21")
        self.assertIsNone(d_otc_only["hedge_1d_bn"])
        self.assertIsNone(d_otc_only["hedge_5d_bn"])
        self.assertIsNone(d_otc_only["hedge_20d_bn"])
        self.assertNotEqual(d_otc_only["basis"], "上市＋上櫃合計")


if __name__ == "__main__":
    unittest.main(verbosity=2)
