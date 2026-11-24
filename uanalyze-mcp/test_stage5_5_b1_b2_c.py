"""UAnalyze 5.5 離線單元測試（B1 美股 SEC 連動×法說言行兌現 ＋ B2 財報深剖×開獎轉折×董監法說 ＋ C 工程清債）。

100% 離線（零外網請求、零修改本機 private/）。
執行：python -X utf8 uanalyze-mcp/test_stage5_5_b1_b2_c.py
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mops_audit_service as mas
import public_data as pd_mod
from holdings import deep_events as de
from holdings import peers as peers_mod
from holdings import us_supply_chain as us_mod
from holdings.store import Store
from uanalyze_transcript_analyzer import UAnalyzeTranscriptAnalyzer

BANNED_WORDS = ("強力買進", "建議買進", "建議賣出", "停損價", "目標價", "逢回加碼", "順勢續抱")


def test_b1_sec_edgar_non_calendar_ytd_diff_and_supply_chain_anchor():
    # 1. 模擬美股非曆年制＋YTD 現金流 CAPEX 累計拆分（含 Q1 90天、Q2 180天、Q3 270天、12M 滾動不可誤判）
    fake_sec = {
        "entityName": "TEST CSP INC",
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {"start": "2025-07-01", "end": "2025-09-30", "val": 80_000_000_000, "form": "10-Q", "filed": "2025-10-30", "fy": 2026, "fp": "Q1"},
                            {"start": "2025-10-01", "end": "2025-12-31", "val": 85_000_000_000, "form": "10-Q", "filed": "2026-01-30", "fy": 2026, "fp": "Q2"},
                            {"start": "2026-01-01", "end": "2026-03-31", "val": 88_000_000_000, "form": "10-Q", "filed": "2026-04-30", "fy": 2026, "fp": "Q3"},
                            {"start": "2026-04-01", "end": "2026-06-30", "val": 90_000_000_000, "form": "10-K", "filed": "2026-07-30", "fy": 2026, "fp": "Q4"},
                            {"start": "2026-07-01", "end": "2026-09-30", "val": 96_000_000_000, "form": "10-Q", "filed": "2026-10-30", "fy": 2027, "fp": "Q1"},
                        ]
                    }
                },
                "PaymentsToAcquireProductiveAssets": {
                    "units": {
                        "USD": [
                            # Q1 單季 20B；Q2 累計 45B → Q2 單季必為 25B；Q3 累計 75B → Q3 單季必為 30B；FY 累計 110B → Q4 單季必為 35B
                            {"start": "2025-07-01", "end": "2025-09-30", "val": 20_000_000_000, "form": "10-Q", "filed": "2025-10-30", "fy": 2026, "fp": "Q1"},
                            {"start": "2025-07-01", "end": "2025-12-31", "val": 45_000_000_000, "form": "10-Q", "filed": "2026-01-30", "fy": 2026, "fp": "Q2"},
                            {"start": "2025-07-01", "end": "2026-03-31", "val": 75_000_000_000, "form": "10-Q", "filed": "2026-04-30", "fy": 2026, "fp": "Q3"},
                            {"start": "2025-07-01", "end": "2026-06-30", "val": 110_000_000_000, "form": "10-K", "filed": "2026-07-30", "fy": 2026, "fp": "FY"},
                            # 滾動 12M（start=2025-10-01 不應取代單季 Q1 40B）
                            {"start": "2025-10-01", "end": "2026-09-30", "val": 130_000_000_000, "form": "10-Q", "filed": "2026-10-30", "fy": 2027, "fp": "Q1"},
                            {"start": "2026-07-01", "end": "2026-09-30", "val": 40_000_000_000, "form": "10-Q", "filed": "2026-10-30", "fy": 2027, "fp": "Q1"},
                        ]
                    }
                },
                "CostOfRevenue": {
                    "units": {
                        "USD": [
                            {"start": "2026-07-01", "end": "2026-09-30", "val": 24_000_000_000, "form": "10-Q", "filed": "2026-10-30", "fy": 2027, "fp": "Q1"},
                        ]
                    }
                },
                "InventoryNet": {
                    "units": {
                        "USD": [
                            {"end": "2026-06-30", "val": 20_000_000_000, "form": "10-K", "filed": "2026-07-30", "fy": 2026, "fp": "FY"},
                            {"end": "2026-09-30", "val": 18_000_000_000, "form": "10-Q", "filed": "2026-10-30", "fy": 2027, "fp": "Q1"},
                        ]
                    }
                },
            }
        },
    }
    rows = us_mod.parse_sec_companyfacts(json.dumps(fake_sec).encode("utf-8"), "MSFT", "https://data.sec.gov/test")
    by_ed = {r["end_date"]: r for r in rows}
    assert by_ed["2025-12-31"]["capex_q"] == 25000.0
    assert by_ed["2026-03-31"]["capex_q"] == 30000.0
    assert by_ed["2026-06-30"]["capex_q"] == 35000.0
    # 滾動 12M 130B 絕不能蓋掉單季 40B
    assert by_ed["2026-09-30"]["capex_q"] == 40000.0
    assert by_ed["2026-09-30"]["capex_intensity_pct"] == round(40000.0 / 96000.0 * 100, 2)

    # 2. 寫入記憶體 DB，驗證聚合體制、Markdown 單位（十億美元）與 peers 掛載
    st = Store(":memory:")
    st.upsert("us_sec_facts", rows)
    nv_rows = us_mod.parse_sec_companyfacts(json.dumps(fake_sec).encode("utf-8"), "NVDA", "https://data.sec.gov/test")
    st.upsert("us_sec_facts", nv_rows)
    snap = us_mod.compute_us_customer_snapshot(st)
    assert snap["ready"] is True
    assert snap["csp_summary"]["latest_capex_sum_usd_bn"] == 40.0
    assert snap["csp_summary"]["yoy_pct"] == 100.0
    assert "加速擴張" in snap["csp_summary"]["regime"]
    md = us_mod.format_us_supply_chain_markdown(snap)
    assert "十億美元" in md and not any(w in md for w in BANNED_WORDS)
    anchor = us_mod.get_us_anchor_for_chain(st, "liquid_cooling")
    assert anchor is not None and any(c["ticker"] == "NVDA" for c in anchor["linked_customers"])
    assert "data.sec.gov" in pd_mod.ALLOWED_HOSTS

    # P1-1 回歸：隔年 10-Q 比較欄 fy=2027 絕不可把 2025-09-30 誤標成 FY27
    comp_sec = {
        "facts": {"us-gaap": {"Revenues": {"units": {"USD": [
            {"start": "2025-07-01", "end": "2025-09-30", "val": 80_000_000_000, "form": "10-Q", "filed": "2026-10-30", "fy": 2027, "fp": "Q1"},
            {"start": "2026-07-01", "end": "2026-09-30", "val": 96_000_000_000, "form": "10-Q", "filed": "2026-10-30", "fy": 2027, "fp": "Q1"},
        ]}}}}
    }
    c_rows = us_mod.parse_sec_companyfacts(json.dumps(comp_sec).encode("utf-8"), "MSFT", "test")
    c_by = {r["end_date"]: r for r in c_rows}
    assert "FY26Q1" in c_by["2025-09-30"]["fiscal_label"] and "FY27Q1" in c_by["2026-09-30"]["fiscal_label"]

    # P1-2 回歸：缺少中間季時，YoY 仍靠 365±25 天精準配對、QoQ 缺前季須誠實回 None（不拿去年同季當 QoQ）
    st_gap = Store(":memory:")
    st_gap.upsert("us_sec_facts", c_rows)
    s_gap = us_mod.compute_us_customer_snapshot(st_gap)
    assert s_gap["companies"]["MSFT"]["rev_yoy_pct"] == 20.0
    assert s_gap["companies"]["MSFT"]["capex_qoq_pct"] is None
    st_gap.db.close()
    st.db.close()


def test_b1_transcript_credibility_chinese_and_verification():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        st = Store(tmp / "t.db")
        try:
            st.upsert("names", [
                {"code": "2330", "market": "sii", "name": "台積電"},
                {"code": "9999", "market": "otc", "name": "吹牛電子"},
            ])
            # 2330：2026Q1 → 2026Q2/Q3 營收與毛利雙雙成長（高度兌現）
            # 9999：2026Q1 → 2026Q2/Q3 營收大跌、毛利下滑（言過其實）
            fm_rows = [
                {"code": "2330", "date": "2026Q1", "market": "sii", "sector_type": "general", "revenue_q": 1000.0, "gross_q": 500.0, "op_inc_q": 400.0, "src": "t"},
                {"code": "2330", "date": "2026Q2", "market": "sii", "sector_type": "general", "revenue_q": 1150.0, "gross_q": 610.0, "op_inc_q": 490.0, "src": "t"},
                {"code": "2330", "date": "2026Q3", "market": "sii", "sector_type": "general", "revenue_q": 1300.0, "gross_q": 715.0, "op_inc_q": 580.0, "src": "t"},
                {"code": "9999", "date": "2026Q1", "market": "otc", "sector_type": "general", "revenue_q": 1000.0, "gross_q": 300.0, "op_inc_q": 150.0, "src": "t"},
                {"code": "9999", "date": "2026Q2", "market": "otc", "sector_type": "general", "revenue_q": 850.0, "gross_q": 220.0, "op_inc_q": 80.0, "src": "t"},
                {"code": "9999", "date": "2026Q3", "market": "otc", "sector_type": "general", "revenue_q": 780.0, "gross_q": 180.0, "op_inc_q": 40.0, "src": "t"},
            ]
            st.upsert("fin_market", fm_rows)

            analyzer = UAnalyzeTranscriptAnalyzer()
            ledger_p = tmp / "guidance.json"
            # 中文法說萃取＋合規檢查（零「逢回加碼」「順勢續抱」禁語）
            zh_txt = "本公司受惠 AI 先進封裝產能滿載，預計後續逐季成長且毛利率提升，資本支出將持續擴產。"
            nlp_res = analyzer.analyze_full_transcript("2330", custom_text=zh_txt)
            md_rep = analyzer.format_markdown_report(nlp_res)
            assert nlp_res["sentiment"]["net_sentiment_score"] > 10
            assert "積極擴張" in nlp_res["guidance"]["capex_stance"]
            assert not any(w in md_rep for w in BANNED_WORDS)

            analyzer.extract_claim_from_text("2330", "2026Q1", zh_txt, save=True, path=ledger_p)
            analyzer.record_guidance_claim("9999", "2026Q1", rev_direction="up", gm_direction="up", summary="宣稱營收毛利同步創高", path=ledger_p)

            v_good = analyzer.verify_management_credibility("2330", store=st, path=ledger_p)
            assert v_good["fulfillment_rate_pct"] == 100.0 and "高度一致" in v_good["overall_rating"]
            assert v_good["results"][0]["status"] == "fulfilled"

            v_bad = analyzer.verify_management_credibility("9999", store=st, path=ledger_p)
            assert v_bad["fulfillment_rate_pct"] == 0.0 and "落差偏大" in v_bad["overall_rating"]
            assert v_bad["results"][0]["status"] == "missed"
            md_cred = analyzer.format_credibility_markdown(v_bad)
            assert "言過其實" in md_cred and not any(w in md_cred for w in BANNED_WORDS)

            # P1-6 回歸：Q4→Q1 季節性回落但 YoY 大幅成長時，改以 YoY 核驗不誤判「言過其實」；重複記帳同季採 upsert 不灌高次數
            st.upsert("fin_market", [
                {"code": "2330", "date": "2025Q1", "market": "sii", "sector_type": "general", "revenue_q": 700.0, "gross_q": 350.0, "op_inc_q": 280.0, "src": "t"},
                {"code": "2330", "date": "2025Q4", "market": "sii", "sector_type": "general", "revenue_q": 1200.0, "gross_q": 600.0, "op_inc_q": 480.0, "src": "t"},
            ])
            analyzer.record_guidance_claim("2330", "2025Q4", rev_direction="up", gm_direction="up", summary="Q4旺季後Q1仍年增", path=ledger_p)
            analyzer.record_guidance_claim("2330", "2025Q4", rev_direction="up", gm_direction="up", summary="覆寫同季不重複", path=ledger_p)
            v_seas = analyzer.verify_management_credibility("2330", store=st, path=ledger_p)
            q4_item = next(x for x in v_seas["results"] if x["base_quarter"] == "2025Q4")
            assert q4_item["status"] == "fulfilled" and "YoY" in q4_item["checks"][0]["metric"]
            assert sum(1 for x in v_seas["results"] if x["base_quarter"] == "2025Q4") == 1
        finally:
            st.db.close()


def test_b2_deep_structure_radar_and_governance():
    with tempfile.TemporaryDirectory() as td:
        st = Store(Path(td) / "b2.db")
        try:
            # 1. 董監質押（含 TWSE 尾端空白鍵名、P1-4 缺年月略過、P1-5 同人重複申報去重）
            raw_pl = json.dumps([
                {"資料年月": "11510", "公司代號": "2330", "公司名稱": "台積電", "職稱": "董事長本人", "姓名": "甲", "選任時持股 ": "1000", "目前持股": "1000", "設質股數": "0", "設質股數佔持股比例": "0.00%"},
                {"資料年月": "11510", "公司代號": "8888", "公司名稱": "高質押股", "職稱": "董事長本人", "姓名": "乙", "選任時持股 ": "1000", "目前持股": "1000", "設質股數": "800", "設質股數佔持股比例": "80.00%"},
                {"資料年月": "11510", "公司代號": "8888", "公司名稱": "高質押股", "職稱": "董事長本人", "姓名": "乙", "選任時持股 ": "1000", "目前持股": "1000", "設質股數": "800", "設質股數佔持股比例": "80.00%"},
                {"資料年月": "", "公司代號": "7777", "公司名稱": "缺年月股", "職稱": "董事", "姓名": "丙", "目前持股": "500", "設質股數": "400", "設質股數佔持股比例": "80.00%"},
            ]).encode("utf-8")
            pl_rows = de.parse_insider_pledge(raw_pl, "sii", "test")
            assert all(r["code"] != "7777" for r in pl_rows)  # P1-4: 缺資料年月直接略過，絕不塞 'latest'
            pl_8888 = next(r for r in pl_rows if r["code"] == "8888")
            assert pl_8888["total_shares"] == 1000.0 and pl_8888["insider_count"] == 1  # P1-5: 同人去重不重複加總
            st.upsert("insider_pledge", pl_rows)

            raw_tr = json.dumps([
                {"出表日期": "1151123", "公司代號": "8888", "公司名稱": "高質押股", "申報人身分": "董事本人", "姓名": "王大明", "預定轉讓方式及股數-轉讓方式": "一般交易", "預定轉讓方式及股數-轉讓股數": "500000", "有效轉讓期間": "115/11/26~115/12/25"},
                {"Date": "1151123", "SecuritiesCompanyCode": "", "CompanyName": ""},
            ]).encode("utf-8")
            tr_rows = de.parse_insider_transfers(raw_tr, "sii", "test")
            assert len(tr_rows) == 1 and "500.0 張" in tr_rows[0]["detail"]

            conf_html = "<table><tr><td>2330</td><td>台積電</td><td>115/11/28</td><td>14:00</td><td>線上法說會</td><td>Q3營運說明</td><td>2330.pdf</td></tr></table>"
            cf_rows = de.parse_mops_conferences(conf_html, "sii", "test")
            assert len(cf_rows) == 1 and cf_rows[0]["event_date"] == "2026-11-28"

            raw_ex = json.dumps([
                {"Date": "1151205", "Code": "2330", "Name": "台積電", "Exdividend": "息", "CashDividend": "4.50", "StockDividendRatio": "0"},
            ]).encode("utf-8")
            ex_rows = de.parse_exdiv_preannounce(raw_ex, "sii", "test")
            assert len(ex_rows) == 1 and "4.50 元" in ex_rows[0]["detail"]

            st.upsert("corporate_events", tr_rows + cf_rows + ex_rows)
            st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}, {"code": "8888", "market": "sii", "name": "高質押股"}])

            gov_mkt = de.query_governance_and_events(st, today=dt.date(2026, 11, 24))
            assert len(gov_mkt["high_pledge_alerts"]) == 1 and gov_mkt["high_pledge_alerts"][0]["code"] == "8888"
            assert len(gov_mkt["upcoming_conferences"]) == 1 and gov_mkt["upcoming_conferences"][0]["code"] == "2330"
            assert len(gov_mkt["recent_insider_transfers"]) == 1
            gov_8888 = de.query_governance_and_events(st, code="8888", today=dt.date(2026, 11, 24))
            assert "高質押警戒" in gov_8888["pledge_flag"]

            # 2. Stage B 財報深剖：CAPEX 擴產期 + 附註存貨三細項判讀（放入 5 季歷史驗證 >4 季時仍精準切出最新連續 4 季 TTM）
            for q in ("2025Q3", "2025Q4", "2026Q1", "2026Q2", "2026Q3"):
                st.upsert("fin_market", [{
                    "code": "2330", "date": q, "market": "sii", "sector_type": "general",
                    "revenue_q": 1000.0, "cogs_q": 450.0, "gross_q": 550.0, "op_inc_q": 400.0,
                    "pretax_q": 410.0, "net_parent_q": 350.0, "eps_q": 10.0, "src": "t",
                }])
                st.upsert("fin", [{
                    "code": "2330", "date": q, "revenue": 1000.0, "cogs": 450.0, "net_parent": 350.0,
                    "inventory": 300.0 if q != "2026Q3" else 360.0,
                    "contract_liab": 100.0 if q != "2026Q3" else 135.0,
                    "ocf_ttm": 2000.0, "capex_ttm": -1200.0, "fcf_ttm": 800.0, "src": "t",
                }])
            # 驗證 5 季歷史下 MopsAuditService.get_audit_trail_item("2330", "core_eps") 與 inventory_days 正常回值
            it_core = mas.MopsAuditService.get_audit_trail_item("2330", "core_eps", store=st)
            assert it_core is not None and it_core["official_raw"] == 1600.0 and it_core["system_val"] == 40.0
            it_inv = mas.MopsAuditService.get_audit_trail_item("2330", "inventory_days", store=st)
            assert it_inv is not None and it_inv["system_val"] == 73.0
            st.upsert("fin_detail", [
                {"code": "2330", "date": "2025Q4", "receivables": 350.0, "ppe": 3000.0, "src": "t"},
                {"code": "2330", "date": "2026Q3", "receivables": 400.0, "ppe": 4200.0, "dep_amort_ttm": 500.0, "capex_ttm_abs": 1200.0, "src": "t"},
            ])
            de.save_inventory_breakdown(st, "2330", "2026Q3", inv_raw=140.0, inv_wip=140.0, inv_fg=80.0, note="Q3附註")
            deep = de.analyze_stock_deep_structure(st, "2330")
            assert deep["ok"] is True
            assert deep["inventory_section"]["has_note_split"] is True
            assert "積極備料" in deep["inventory_section"]["verdict"]
            assert deep["capex_depreciation_section"]["capex_to_dep_ratio"] == 2.4
            assert "積極擴產" in deep["capex_depreciation_section"]["phase"]
            assert deep["capex_depreciation_section"]["ebitda_ttm_k"] == 2100.0
            md_deep = de.format_deep_structure_markdown(deep)
            assert not any(w in md_deep for w in BANNED_WORDS)

            # P1-3 回歸：缺中間季（不連續 4 季）時，TTM 與 DSO/CAPEX占比須誠實為 None，絕不拿 3 季當 TTM
            st.upsert("names", [{"code": "7700", "market": "sii", "name": "缺季測試股"}])
            for q in ("2025Q3", "2026Q1", "2026Q2", "2026Q3"):  # 缺 2025Q4
                st.upsert("fin_market", [{"code": "7700", "date": q, "market": "sii", "sector_type": "general", "revenue_q": 1000.0, "gross_q": 400.0, "op_inc_q": 200.0, "cogs_q": 600.0, "src": "t"}])
            st.upsert("fin_detail", [{"code": "7700", "date": "2026Q3", "receivables": 300.0, "ppe": 1000.0, "dep_amort_ttm": 100.0, "capex_ttm_abs": 200.0, "src": "t"}])
            deep_gap = de.analyze_stock_deep_structure(st, "7700")
            assert deep_gap["inventory_section"]["dso_days"] is None
            assert deep_gap["capex_depreciation_section"]["capex_to_rev_pct"] is None
            assert mas.MopsAuditService.get_audit_trail_item("7700", "core_eps", store=st) is None

            # 3. S3 開獎夜去季節性 Z-Score + 細族群共振（造 3 家 CCL 鏈同步爆發 + 1 家建材營造應被濾除）
            ccl_codes = [("2383", "台光電", "電子零組件業"), ("6274", "台燿", "電子零組件業"), ("2368", "金像電", "電子零組件業"), ("2505", "國揚", "建材營造")]
            st.upsert("names", [{"code": c, "market": "sii", "name": n} for c, n, _ in ccl_codes])
            for c, n, ind in ccl_codes:
                rev_rows = []
                for m_idx in range(1, 12):
                    val = 1000.0 + (m_idx % 3) * 15.0
                    rev_rows.append({"code": c, "date": f"2026-{m_idx:02d}" if m_idx <= 9 else "2026-10", "revenue": val, "yoy": 12.0, "mom": 1.0, "cum_yoy": 15.0, "industry": ind, "src": "t"})
                # 2026-10 放量暴衝（高 Z-Score）
                rev_rows[-1] = {"code": c, "date": "2026-10", "revenue": 1600.0, "yoy": 55.0, "mom": 30.0, "cum_yoy": 28.0, "industry": ind, "src": "t"}
                # 補齊去年 11、12 月讓歷史點數充足
                rev_rows.insert(0, {"code": c, "date": "2025-11", "revenue": 990.0, "yoy": 5.0, "mom": 0.0, "cum_yoy": 5.0, "industry": ind, "src": "t"})
                rev_rows.insert(0, {"code": c, "date": "2025-12", "revenue": 1005.0, "yoy": 6.0, "mom": 1.0, "cum_yoy": 6.0, "industry": ind, "src": "t"})
                st.upsert("revenue", rev_rows)
                st.upsert("market_quotes", [{"code": c, "date": "2026-11-23", "market": "sii", "close": 100.0, "volume": 1000, "src": "t"}])
                st.upsert("per", [{"code": c, "date": "2026-11-23", "pe": 15.0, "pb": 2.0, "yield": 3.0, "src": "t"}])
            radar = de.compute_earnings_night_radar(st, exclude_construction=True)
            hit_codes = {r["code"] for r in radar["rev_zscore_top"]}
            assert {"2383", "6274", "2368"}.issubset(hit_codes)
            assert "2505" not in hit_codes  # 建材營造已濾除
            assert any(ch["id"] == "ccl_pcb" and ch["strong_resonance"] for ch in radar["chain_resonance"])
            md_rad = de.format_radar_markdown(radar)
            assert not any(w in md_rad for w in BANNED_WORDS)
        finally:
            st.db.close()


def test_c_legacy_debt_cleaned():
    # 1. mops_audit_service 不再含寫死的 OFFICIAL_MOPS_MASTER_RECORDS 假資料表
    assert not hasattr(mas, "OFFICIAL_MOPS_MASTER_RECORDS")
    st = Store(":memory:")
    assert mas.MopsAuditService.get_audit_trail_item("2330", "gross_margin", store=st) is None
    st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}])
    st.upsert("fin_market", [{
        "code": "2330", "date": "2026Q3", "market": "sii", "sector_type": "general",
        "revenue_q": 1000.0, "gross_q": 580.0, "op_inc_q": 480.0, "src": "MOPS ajax_t163sb04",
    }])
    it = mas.MopsAuditService.get_audit_trail_item("2330", "gross_margin", store=st)
    assert it is not None and it["period"] == "2026Q3" and it["system_val"] == 58.0
    st.db.close()

    # 2. uanalyze_client.py 不再殘留 D2024Q3 寫死假備援
    uc_txt = (ROOT / "uanalyze_client.py").read_text(encoding="utf-8")
    assert '"D2024Q3"' not in uc_txt


if __name__ == "__main__":
    tests = [
        test_b1_sec_edgar_non_calendar_ytd_diff_and_supply_chain_anchor,
        test_b1_transcript_credibility_chinese_and_verification,
        test_b2_deep_structure_radar_and_governance,
        test_c_legacy_debt_cleaned,
    ]
    for fn in tests:
        fn()
        print(f"PASS: {fn.__name__}")
    print(f"ALL {len(tests)}/{len(tests)} STAGE 5.5 (B1+B2+C) TESTS PASSED")
