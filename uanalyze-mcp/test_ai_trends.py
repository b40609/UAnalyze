"""UAnalyze 6.0 AI 趨勢與跨資產研究引擎離線測試套件（100% 離線、網路全用假資料、零寫入正式 private/）。"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from holdings import ai_trends, global_forecast
from holdings.debate import BANNED_PHRASES, assert_clean_debate
from holdings.source_tier import TIER_PUBLIC, assert_no_private_leak
from holdings.store import Store

LATEX_RE = re.compile(r"\$\$[\s\S]+?\$\$|\\frac\s*\{|\\times\b|\\approx\b|\\geq\b|\\leq\b")


def _make_inline_xlsx(rows: list[list[str]]) -> bytes:
    """組裝最小合法 inlineStr XLSX（供 Census BTOS 離線測試）。"""
    row_xml = []
    for r_idx, row in enumerate(rows, start=1):
        cells = []
        for c_val in row:
            esc = (
                str(c_val)
                .replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )
            cells.append(f'<c t="inlineStr"><is><t>{esc}</t></is></c>')
        row_xml.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(row_xml)}</sheetData></worksheet>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", sheet.encode("utf-8"))
        dates = ["2026-11-30", "2026-12-13", "2026-11-16", "2026-11-29", "2026-12-17"]
        cells = '<c r="D2"><v>202625</v></c>' + "".join(
            f'<c r="{col}2"><v>{(dt.date.fromisoformat(d) - dt.date(1899, 12, 30)).days}</v></c>'
            for col, d in zip("EFGHI", dates, strict=True)
        )
        zf.writestr("xl/worksheets/sheet5.xml", f"<worksheet><sheetData><row>{cells}</row></sheetData></worksheet>")
    return buf.getvalue()


def _make_fake_sec_json(
    cik: str,
    *,
    rev_cur: float = 100_000e6,
    rev_prev: float = 80_000e6,
    capex_cur: float = 40_000e6,
    capex_prev: float = 20_000e6,
    dep_cur: float = 10_000e6,
    dep_prev: float = 7_000e6,
    rpo_cur: float | None = 500_000e6,
    rpo_prev: float | None = 350_000e6,
    end_cur: str = "2026-09-30",
    end_prev: str = "2025-09-30",
    filed_cur: str = "2026-10-28",
    rpo_end_override: str | None = None,
) -> bytes:
    start_cur = "2026-07-01"
    start_prev = "2025-07-01"
    gaap: dict = {
        "RevenueFromContractWithCustomerExcludingAssessedTax": {
            "units": {
                "USD": [
                    {"start": start_prev, "end": end_prev, "val": rev_prev, "form": "10-Q", "filed": "2025-10-28"},
                    {"start": start_cur, "end": end_cur, "val": rev_cur, "form": "10-Q", "filed": filed_cur},
                ]
            }
        },
        "PaymentsToAcquirePropertyPlantAndEquipment": {
            "units": {
                "USD": [
                    {"start": start_prev, "end": end_prev, "val": capex_prev, "form": "10-Q", "filed": "2025-10-28"},
                    {"start": start_cur, "end": end_cur, "val": capex_cur, "form": "10-Q", "filed": filed_cur},
                ]
            }
        },
        "Depreciation": {
            "units": {
                "USD": [
                    {"start": start_prev, "end": end_prev, "val": dep_prev, "form": "10-Q", "filed": "2025-10-28"},
                    {"start": start_cur, "end": end_cur, "val": dep_cur, "form": "10-Q", "filed": filed_cur},
                ]
            }
        },
    }
    if rpo_cur is not None:
        r_end = rpo_end_override or end_cur
        items = [{"end": r_end, "val": rpo_cur, "form": "10-Q", "filed": filed_cur}]
        if rpo_prev is not None and not rpo_end_override:
            items.insert(0, {"end": end_prev, "val": rpo_prev, "form": "10-Q", "filed": "2025-10-28"})
        gaap["RevenueRemainingPerformanceObligation"] = {"units": {"USD": items}}
    return json.dumps({"cik": int(cik), "facts": {"us-gaap": gaap}}).encode("utf-8")


def _make_fake_yahoo_json(last_ts: int, first_px: float, last_px: float) -> bytes:
    return json.dumps({
        "chart": {
            "result": [{
                "timestamp": [last_ts - 365 * 86400, last_ts],
                "indicators": {"quote": [{"close": [first_px, last_px]}]},
            }]
        }
    }).encode("utf-8")


def _build_full_fake_fetcher(*, fail_names: set[str] | None = None):
    fail = fail_names or set()

    btos_xlsx = _make_inline_xlsx([
        ["Question ID", "Question", "Answer ID", "Answer", "202625", "202624"],
        ["7", "AI business use", "1", "Yes", "24.7%", "24.6%"],
        ["8", "Worker GenAI", "1", "Yes", "27.8%", "27.9%"],
        ["9", "Headcount", "1", "Increased", "6.8%", "6.3%"],
        ["9", "Headcount", "2", "Decreased", "2.5%", "2.3%"],
        ["9", "Headcount", "3", "No change", "87.9%", "88.2%"],
        ["10", "Hiring", "1", "Increased", "2.0%", "1.9%"],
        ["10", "Hiring", "2", "Decreased", "3.1%", "2.9%"],
        ["10", "Hiring", "3", "No change", "91.0%", "91.4%"],
        ["28", "Expected 6m", "1", "Yes", "29.0%", "28.3%"],
    ])
    eia_xlsx = _make_inline_xlsx([
        ["Table 5.6.A. Average Price of Electricity"],
        ["by State, October 2026 and 2025 (Cents per Kilowatthour)"],
        ["State", "Res26", "Res25", "Com26", "Com25", "Ind26", "Ind25"],
        ["U.S. Total", "18.64", "17.95", "14.06", "13.44", "9.16", "8.53"],
        ["Virginia", "17.89", "16.35", "11.85", "10.51", "10.27", "10.35"],
        ["Ohio", "19.77", "17.77", "12.95", "12.45", "10.41", "9.02"],
    ])
    bls_json = json.dumps({
        "status": "REQUEST_SUCCEEDED",
        "Results": {
            "series": [
                {"seriesID": "CES5000000001", "data": [
                    {"year": "2026", "period": "M11", "value": "2739"},
                    {"year": "2025", "period": "M11", "value": "2750"},
                ]},
                {"seriesID": "CES5051320001", "data": [
                    {"year": "2026", "period": "M10", "value": "655.9"},
                    {"year": "2025", "period": "M10", "value": "657.6"},
                ]},
                {"seriesID": "CES6054150001", "data": [
                    {"year": "2026", "period": "M11", "value": "2351.1"},
                    {"year": "2025", "period": "M11", "value": "2360.0"},
                    {"year": "2026", "period": "M10", "value": "2351.1"},
                    {"year": "2025", "period": "M10", "value": "2379.7"},
                ]},
            ]
        },
    }).encode("utf-8")
    indeed_ai_csv = (
        b"date,jobcountry,AI_share_postings\n"
        b"2025-11-30,US,5.20\n"
        b"2026-11-30,US,8.08\n"
    )
    indeed_sec_csv = (
        b"date,jobcountry,indeed_job_postings_index,variable,display_name\n"
        b"2025-12-04,US,85.00,total postings,Software Development\n"
        b"2026-12-04,US,81.95,total postings,Software Development\n"
        b"2026-12-04,US,76.54,new postings,Software Development\n"
    )
    epoch_csv = (
        b"run_id,model,benchmark,effort,budget_axis,budget,acc,mean_tokens_used,mean_output_tokens,"
        b"mean_input_tokens,mean_cached_input_tokens,mean_cache_write_tokens,cost_per_task_usd,"
        b"full_run_acc,n_samples,price_date,price_source\n"
        b"r1,M1,gpqa,def,out,100,0.60,10,5,5,0,0,1.00,0.60,10,2025-09-15,openrouter\n"
        b"r2,M2,gpqa,def,out,100,0.62,10,5,5,0,0,0.08,0.62,10,2026-09-15,openrouter\n"
        b"r3,M1,aime,def,out,100,0.55,10,5,5,0,0,0.50,0.55,10,2025-09-15,openrouter\n"
        b"r4,M2,aime,def,out,100,0.58,10,5,5,0,0,0.04,0.58,10,2026-09-15,openrouter\n"
    )
    defillama_json = json.dumps({
        "peggedAssets": [
            {
                "symbol": "USDT", "pegType": "peggedUSD", "price": 1.0,
                "circulating": {"peggedUSD": 180e9},
                "circulatingPrevWeek": {"peggedUSD": 179e9},
                "circulatingPrevMonth": {"peggedUSD": 175e9},
            },
            {
                "symbol": "USDC", "pegType": "peggedUSD", "price": 1.0,
                "circulating": {"peggedUSD": 100e9},
                "circulatingPrevWeek": {"peggedUSD": 99e9},
                "circulatingPrevMonth": {"peggedUSD": 97e9},
            },
        ]
    }).encode("utf-8")

    ts_end = int(dt.datetime(2026, 12, 31, 12, 0, tzinfo=dt.UTC).timestamp())
    yh_prices = {
        "yahoo_HG=F": (5.60, 5.98),
        "yahoo_NG=F": (3.62, 2.69),
        "yahoo_GC=F": (4328.0, 3596.7),
        "yahoo_BTC-USD": (90000.0, 47037.0),
        "yahoo_EQIX": (764.0, 1049.22),
        "yahoo_DLR": (155.0, 167.53),
        "yahoo_BXP": (67.8, 60.77),
        "yahoo_VNQ": (88.5, 94.81),
        "yahoo_SMH": (373.0, 431.04),
        "yahoo_IGV": (102.6, 104.72),
    }

    def fetcher(name: str, url: str, body: bytes | None, headers: dict | None) -> bytes:
        if name in fail:
            raise RuntimeError(f"simulated network failure: {name}")
        if name == "census_btos":
            return btos_xlsx
        if name == "eia_electricity":
            return eia_xlsx
        if name == "bls_v1":
            return bls_json
        if name == "indeed_ai":
            return indeed_ai_csv
        if name == "indeed_sector":
            return indeed_sec_csv
        if name == "epoch_inference":
            return epoch_csv
        if name == "defillama_stablecoins":
            return defillama_json
        if name in yh_prices:
            p0, p1 = yh_prices[name]
            return _make_fake_yahoo_json(ts_end, p0, p1)
        if name.startswith("sec_"):
            tk = name.split("_", 1)[1]
            cik = ai_trends.SEC_AI_COMPANIES[tk]["cik"]
            if tk == "CHGG":
                return _make_fake_sec_json(cik, rev_cur=46.5e6, rev_prev=77.8e6, capex_cur=1.7e6, capex_prev=5.7e6, dep_cur=5e6, dep_prev=6e6, rpo_cur=None)
            if tk == "UPWK":
                return _make_fake_sec_json(cik, rev_cur=185.6e6, rev_prev=201.7e6, capex_cur=4.2e6, capex_prev=1.0e6, dep_cur=1.1e6, dep_prev=0.7e6, rpo_cur=None)
            if tk == "DUOL":
                return _make_fake_sec_json(cik, rev_cur=309e6, rev_prev=271.8e6, capex_cur=11e6, capex_prev=4.9e6, dep_cur=1.3e6, dep_prev=1.25e6, rpo_cur=None)
            if tk == "NOW":
                return _make_fake_sec_json(cik, rev_cur=4106e6, rev_prev=3407e6, rpo_cur=29700e6, rpo_prev=24300e6)
            if tk == "CRM":
                return _make_fake_sec_json(cik, rev_cur=11630e6, rev_prev=10255e6, rpo_cur=65300e6, rpo_prev=59526e6)
            if tk == "ADBE":
                return _make_fake_sec_json(cik, rev_cur=6760e6, rev_prev=5988e6, rpo_cur=22160e6, rpo_prev=20443e6)
            if tk in ("AMZN", "META"):
                return _make_fake_sec_json(cik, rev_cur=150000e6, rev_prev=130000e6, capex_cur=55000e6, capex_prev=27000e6, dep_cur=11000e6, dep_prev=7800e6, rpo_cur=None)
            return _make_fake_sec_json(cik)
        raise ValueError(f"unexpected fetch name: {name}")

    return fetcher


def _seed_temp_market_db(db_path: Path) -> None:
    st = Store(db_path)
    try:
        st.upsert("names", [
            {"code": "2330", "market": "sii", "name": "台積電"},
            {"code": "3017", "market": "sii", "name": "奇鋐"},
            {"code": "2383", "market": "sii", "name": "台光電"},
            {"code": "3131", "market": "otc", "name": "弘塑"},
            {"code": "2382", "market": "sii", "name": "廣達"},
            {"code": "2308", "market": "sii", "name": "台達電"},
        ])
        st.upsert("revenue", [
            {"code": "2330", "date": "2026-11", "revenue": 561906541.0, "yoy": 63.53, "mom": -4.2, "cum_yoy": 45.29, "industry": "半導體業", "src": "mops"},
            {"code": "3017", "date": "2026-11", "revenue": 24130000.0, "yoy": 38.8, "mom": 2.1, "cum_yoy": 61.9, "industry": "電腦及週邊", "src": "mops"},
            {"code": "2383", "date": "2026-11", "revenue": 26510000.0, "yoy": 226.1, "mom": 5.0, "cum_yoy": 124.7, "industry": "電子零組件", "src": "mops"},
            {"code": "3131", "date": "2026-11", "revenue": 840000.0, "yoy": 48.3, "mom": 1.2, "cum_yoy": 29.6, "industry": "其他電子", "src": "mops"},
            {"code": "2382", "date": "2026-11", "revenue": 370240000.0, "yoy": 91.9, "mom": 3.0, "cum_yoy": 99.1, "industry": "電腦及週邊", "src": "mops"},
            {"code": "2308", "date": "2026-11", "revenue": 71960000.0, "yoy": 42.4, "mom": 1.5, "cum_yoy": 36.9, "industry": "電子零組件", "src": "mops"},
        ])
        st.upsert("market_stats", [
            {"date": "2026-12-30", "us10y": 5.06, "us2y": 4.83, "usdtwd": 33.05, "vix": 16.82, "src": "treasury"},
        ])
    finally:
        st.db.close()


class TestAiTrendsParsers(unittest.TestCase):
    def test_xxe_rejected_in_xlsx_parsers(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("xl/worksheets/sheet1.xml", b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><worksheet/>')
        r1 = ai_trends.parse_census_btos_xlsx(buf.getvalue())
        r2 = ai_trends.parse_eia_electricity_xlsx(buf.getvalue())
        self.assertFalse(r1["ok"])
        self.assertFalse(r2["ok"])

    def test_sec_stale_rpo_and_cik_mismatch_rejected(self):
        # CIK mismatch
        bad = _make_fake_sec_json("0000000001")
        res_bad = ai_trends.parse_sec_ai_company(bad, "MSFT", "0000789019", "csp")
        self.assertFalse(res_bad["ok"])

        # Stale RPO (> 200 days older than latest revenue) must become None, not spoofed
        stale_rpo = _make_fake_sec_json("0001018724", rpo_cur=41000e6, rpo_end_override="2020-06-30")
        res_stale = ai_trends.parse_sec_ai_company(stale_rpo, "AMZN", "0001018724", "csp")
        self.assertTrue(res_stale["ok"])
        self.assertIsNone(res_stale["rpo"])

    def test_bls_failure_status_returns_not_ok(self):
        res = ai_trends.parse_bls_v1_json(json.dumps({"status": "REQUEST_NOT_PROCESSED", "message": ["limit"]}).encode())
        self.assertFalse(res["ok"])


class TestAiTrendsEngineAndHonesty(unittest.TestCase):
    def test_missing_data_honesty_without_sync_or_db(self):
        """未同步且無公開庫時，auto_public 與 local_db 指標必須為 missing_data，絕不寫死假官方數值。"""
        with tempfile.TemporaryDirectory() as td:
            missing_snap = Path(td) / "no_snap.json"
            missing_db = Path(td) / "no_market.db"
            rep = ai_trends.build_ai_trends_report(
                snapshot_path=missing_snap,
                db_path=missing_db,
                today=dt.date(2027, 1, 2),
            )
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["source_tier"], TIER_PUBLIC)
        self.assertEqual(len(rep["indicators"]), 16)
        self.assertFalse(missing_db.exists(), "只讀偵測不得在缺庫時建立空 market.db")

        for iid, dp in rep["indicators"].items():
            if dp["fetch_mode"] in ("auto_public", "local_db"):
                self.assertEqual(dp["status"], "missing_data", f"{iid} 未同步卻非 missing_data")
                self.assertIsNone(dp["value"], f"{iid} 未同步不得硬填數值")
                self.assertTrue(dp["is_stale"])
                self.assertTrue(dp["missing_reason"])
            else:
                self.assertEqual(dp["fetch_mode"], "manual_verified")
                self.assertEqual(dp["status"], "ok")
        assert_no_private_leak(rep)
        assert_clean_debate(rep)

        body = json.dumps(rep["trends"], ensure_ascii=False)
        for number in ("201.9", "107.6", "4.87", "12.7", "24.7", "6.8%", "3.1%", "22.2%", "337.83", "280B"):
            self.assertNotIn(number, body)
        self.assertNotIn("增速落後營收", body)
        self.assertNotIn("增速低於營收", body)
        for trend in rep["trends"]:
            self.assertIn("暫不判定", trend["core_thesis"])
            self.assertTrue(all(ev["status"] == "missing_data" for ev in trend["evidence"]))

    def test_periods_and_invalid_sources(self):
        fake = _build_full_fake_fetcher()
        data = json.loads(fake("bls_v1", "", None, None))
        bls = ai_trends.parse_bls_v1_json(json.dumps(data).encode())
        self.assertEqual((bls["combined_tech_latest_k"], bls["combined_tech_yoy_pct"], bls["observation_date"]),
                         (3007.0, -1.0, "2026-10-31"))
        data["Results"]["series"].pop()
        self.assertFalse(ai_trends.parse_bls_v1_json(json.dumps(data).encode())["ok"])
        for bad in (b"[]", b'{"chart":[1],"Results":[1],"status":"REQUEST_SUCCEEDED","cik":1,"facts":[1]}'):
            self.assertFalse(ai_trends.parse_bls_v1_json(bad)["ok"])
            self.assertFalse(ai_trends.parse_sec_ai_company(bad, "A", "1", "")["ok"])
            self.assertFalse(ai_trends.parse_yahoo_chart_json(bad, "A")["ok"])
        snap = ai_trends.sync_ai_trends_snapshot(out_path=None, fetcher=fake)
        bt = snap["raw_sources"]["census_btos"]
        self.assertEqual((bt["reference_start"], bt["observation_date"], bt["release_date"]),
                         ("2026-11-16", "2026-11-29", "2026-12-17"))
        early = ai_trends.build_ai_trends_report(snapshot_override=snap, local_db_override={}, today=dt.date(2020, 1, 1))
        self.assertEqual(early["coverage_summary"]["ok_count"], 0)
        report = ai_trends.build_ai_trends_report(snapshot_override=snap, local_db_override={}, today=dt.date(2026, 12, 16))
        self.assertIsNone(report["indicators"]["census_btos_ai_adoption_hiring"]["value"])
        sec = snap["raw_sources"]["sec_companies"]
        sec["MSFT"]["capex_q"]["end_date"] = "2026-12-31"
        sec["MSFT"]["dep_q"]["end_date"] = "2026-12-31"
        sec["GOOGL"]["capex_q"]["prior_usd_m"] = None
        sec["NOW"]["rpo"]["end_date"] = "2026-06-30"
        sec["ORCL"]["rpo"] = None
        inds = ai_trends.build_ai_trends_report(snapshot_override=snap, local_db_override={}, today=dt.date(2027, 1, 2))["indicators"]
        self.assertEqual(inds["csp_capex_vs_depreciation"]["observation_date"], "2026-09-30")
        self.assertIsNone(inds["csp_capex_vs_depreciation"]["details"]["total_capex_yoy_pct"])
        self.assertIsNone(inds["csp_cloud_rpo_total"]["value"])
        self.assertIn("NOW", inds["enterprise_saas_rpo_vs_rev"]["details"]["missing_codes"])
        self.assertEqual(inds["pjm_capacity_auction_price"]["value"], 337.83)

    def test_cache_fallback_and_epoch(self):
        fake = _build_full_fake_fetcher()
        class Cached:
            def fetch(self, url, **kwargs):
                if url == ai_trends.BLS_PUBLIC_API_V1_URL:
                    return fake("bls_v1", url, None, None), {"from_cache": True, "fetched_at": "2026-12-19"}
                return b"[]", {"from_cache": False}
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sample.json"
            snap = ai_trends.sync_ai_trends_snapshot(out_path=path, http=Cached())
            self.assertEqual(snap["raw_sources"]["bls_v1"]["_status"], "cached")
            self.assertEqual(snap["source_audit"]["sec_MSFT"]["origin"], "missing")
            snap = ai_trends.sync_ai_trends_snapshot(out_path=path, fetcher=_build_full_fake_fetcher(fail_names={"bls_v1"}))
            report = ai_trends.build_ai_trends_report(snapshot_override=snap, local_db_override={})
            self.assertEqual(report["source_audit"]["bls_v1"]["last_success_at"], "2026-12-19")
            self.assertIn("snapshot_fallback", ai_trends.format_ai_trends_markdown(report))
            self.assertTrue(report["sync_errors"])
        raw = fake("epoch_inference", "", None, None).replace(b"0.08,", b"2.00,").replace(b"0.04,", b"0.50,")
        result = ai_trends.parse_epoch_inference_csv(raw)
        self.assertEqual(result["csv_median_annual_drop_x"], 0.75)
        self.assertNotIn("paper_headline_annual_drop_x", result)

    def test_cumulative_inclusive_settlement_and_supply_month(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "market.db"
            _seed_temp_market_db(db)
            store = Store(db)
            try:
                store.upsert("revenue", [
                    {"code": "2330", "date": "2027-06", "revenue": 100, "yoy": -10, "cum_yoy": 20, "src": "mock"},
                    {"code": "3017", "date": "2026-12", "revenue": 100, "yoy": -10, "cum_yoy": 20, "src": "mock"},
                ])
                tpl = ai_trends._build_forecast_templates(dt.date(2027, 1, 2))[1]
                path = Path(td) / "ledger.json"
                entry = global_forecast.record_forecast_prediction(path=path, **{
                    k: v for k, v in tpl.items() if k not in {"status", "resolution_source"}
                })
                entry["issued_at"] = "2027-01-02T12:00:00+08:00"
                global_forecast._save_forecast_ledger([entry], path)
                result = global_forecast.auto_resolve_forecast_ledger(store, path=path, today=dt.date(2027, 7, 15))
                self.assertTrue(result["newly_resolved"][0]["outcome_yes"])
            finally:
                store.db.close()
            tw = ai_trends.read_local_market_db(db)["tw_ai_chains"]
            self.assertEqual((tw["latest_month"], tw["total_samples"]), ("2026-11", 5))
            self.assertEqual(len(tw["missing_codes"]), tw["expected_samples"] - 5)

    def test_full_offline_sync_report_staleness_and_forecast_compatibility(self):
        """完整離線假資料同步 → 16 指標全有效 → 過期判定 → 7 趨勢與 6 大資產 → 預測帳本相容零寫入。"""
        today = dt.date(2027, 1, 2)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            snap_p = root / "ai_trends_snap.json"
            db_p = root / "market.db"
            _seed_temp_market_db(db_p)

            sync_res = ai_trends.sync_ai_trends_snapshot(
                out_path=snap_p,
                fetcher=_build_full_fake_fetcher(),
                today=today,
            )
            self.assertEqual(sync_res["errors"], [])
            self.assertTrue(snap_p.is_file())

            rep = ai_trends.build_ai_trends_report(snapshot_path=snap_p, db_path=db_p, today=today)
            self.assertEqual(rep["coverage_summary"]["total_indicators"], 16)
            self.assertEqual(rep["coverage_summary"]["ok_count"], 16, f"應全數有效：{rep['coverage_summary']}")
            self.assertEqual(rep["coverage_summary"]["missing_count"], 0)

            # 驗證必填元資料欄位
            req_fields = {
                "indicator_id", "value", "unit", "observation_date", "release_date",
                "source_url", "license_url", "definition", "credibility", "is_stale", "status",
            }
            for iid, dp in rep["indicators"].items():
                self.assertTrue(req_fields.issubset(dp.keys()), f"{iid} 缺欄位")

            # 驗證 NRR / 續約率誠實標缺資料（不補假數）
            saas_d = rep["indicators"]["enterprise_saas_rpo_vs_rev"]["details"]
            self.assertEqual(saas_d["nrr_retention_status"], "missing_data")
            self.assertIsNone(saas_d["companies"]["NOW"]["nrr_net_retention_pct"])

            # 驗證 7 趨勢結構與 6 大資產類別
            self.assertEqual(len(rep["trends"]), 7)
            for tr in rep["trends"]:
                self.assertTrue(tr["evidence"])
                self.assertTrue(tr["counter_evidence"])
                self.assertTrue(tr["profit_pools"]["beneficiaries"])
                self.assertTrue(tr["profit_pools"]["pressured"])
                self.assertTrue(tr["companies"]["us_beneficiaries"])
                self.assertTrue(tr["companies"]["tw_beneficiaries"])
                self.assertTrue(tr["tracking_metrics_and_thresholds"])
            self.assertEqual(
                set(rep["cross_asset_implications"].keys()),
                {"equities", "bonds", "commodities", "fx", "real_estate", "crypto"},
            )

            # 驗證過期偵測：時間推進 500 天後，全數應轉為 stale
            rep_future = ai_trends.build_ai_trends_report(
                snapshot_path=snap_p, db_path=db_p, today=dt.date(2028, 6, 1)
            )
            self.assertEqual(rep_future["coverage_summary"]["ok_count"], 0)
            self.assertEqual(rep_future["coverage_summary"]["stale_count"], 16)

            # 驗證預測模板與 global_forecast.py 相容，且預設絕不寫入正式帳本
            fl = rep["forecast_ledger_integration"]
            self.assertFalse(fl["ledger_written"])
            self.assertGreaterEqual(len(fl["templates"]), 5)
            tmp_ledger = root / "tmp_forecast_ledger.json"
            tpl = fl["templates"][0]
            entry = global_forecast.record_forecast_prediction(
                code=tpl["code"],
                question=tpl["question"],
                prob_yes=tpl["prob_yes"],
                resolve_by=tpl["resolve_by"],
                metric=tpl["metric"],
                threshold=tpl["threshold"],
                regime_id=tpl["regime_id"],
                rationale=tpl["rationale"],
                target_period=tpl["target_period"],
                path=tmp_ledger,
            )
            self.assertEqual(entry["status"], "pending")
            resolved = global_forecast.resolve_forecast_prediction(entry["id"], True, note="test", path=tmp_ledger)
            self.assertTrue(resolved["ok"])
            self.assertAlmostEqual(resolved["prediction"]["brier_score"], (1.0 - tpl["prob_yes"]) ** 2, places=4)

            # 驗證 Markdown 渲染：零禁語、零 LaTeX
            md = ai_trends.format_ai_trends_markdown(rep)
            assert_clean_debate(md)
            self.assertIsNone(LATEX_RE.search(md))
            for phrase in BANNED_PHRASES:
                self.assertNotIn(phrase, md)

    def test_partial_network_failure_isolated(self):
        """單一或部分公開來源失敗時只標該指標缺資料，不拖垮其他指標也不填假值。"""
        today = dt.date(2027, 1, 2)
        with tempfile.TemporaryDirectory() as td:
            snap_p = Path(td) / "partial.json"
            db_p = Path(td) / "market.db"
            _seed_temp_market_db(db_p)
            res = ai_trends.sync_ai_trends_snapshot(
                out_path=snap_p,
                fetcher=_build_full_fake_fetcher(fail_names={"bls_v1", "eia_electricity"}),
                today=today,
            )
            self.assertEqual(len(res["errors"]), 2)
            rep = ai_trends.build_ai_trends_report(snapshot_path=snap_p, db_path=db_p, today=today)
            self.assertEqual(rep["indicators"]["bls_tech_sector_employment"]["status"], "missing_data")
            self.assertEqual(rep["indicators"]["us_datacenter_electricity_price"]["status"], "missing_data")
            self.assertEqual(rep["indicators"]["census_btos_ai_adoption_hiring"]["status"], "ok")
            self.assertEqual(rep["indicators"]["csp_capex_vs_depreciation"]["status"], "ok")

    def test_cli_and_mcp_tool_offline_roundtrip(self):
        """驗證 CLI 參數與真實 server.js MCP tools/list + tools/call（不帶 sync、全離線隔離）。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            snap_p = root / "snap.json"
            db_p = root / "market.db"
            _seed_temp_market_db(db_p)
            ai_trends.sync_ai_trends_snapshot(
                out_path=snap_p,
                fetcher=_build_full_fake_fetcher(),
                today=dt.date(2027, 1, 2),
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ai_trends.main([
                    "--snapshot", str(snap_p),
                    "--db", str(db_p),
                    "--trend", "T6",
                    "--as-of", "2027-01-02",
                    "--format", "json",
                ])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(len(parsed["trends"]), 1)
            self.assertEqual(parsed["trends"][0]["trend_id"], "T6")

            # MCP server.js 實測（隔離環境變數，不連網、不碰正式 private/）
            rpc = "\n".join([
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                json.dumps({
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "uanalyze_ai_trends", "arguments": {"sync": False, "trend": "T1", "as_of": "2027-01-02", "format": "json"}},
                }),
                json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                            "params": {"name": "uanalyze_get_realtime_quote", "arguments": {"stock_code": "2330"}}}),
            ]) + "\n"
            # 在子行程啟動時只替換行情提供者，保留 Node、bridge 和 JSON-RPC 序列化。
            (root / "sitecustomize.py").write_text(
                "import sys, types\n"
                "sys.modules['realtime_quote_provider'] = types.SimpleNamespace("
                "get_realtime_quote=lambda code: dict(mock=True, code=code, price=123.45))\n", encoding="utf-8")
            env = dict(os.environ)
            env["PYTHONPATH"] = str(root)
            env["UANALYZE_DB_PATH"] = str(root / "isolated_empty.db")
            proc = subprocess.run(
                ["node", str(HERE / "server.js")],
                input=rpc,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=20,
                check=True,
            )
            resps = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip().startswith("{")]
            tool_names = [t["name"] for t in next(r for r in resps if r.get("id") == 2)["result"]["tools"]]
            self.assertIn("uanalyze_ai_trends", tool_names)
            self.assertLessEqual(len(tool_names), 30)
            self.assertNotIn("uanalyze_get_realtime_quote", tool_names)
            quote = next(r for r in resps if r.get("id") == 4)["result"]["content"][0]["text"]
            self.assertEqual(json.loads(quote), {"mock": True, "code": "2330", "price": 123.45})

            call_resp = next(r for r in resps if r.get("id") == 3)
            self.assertNotIn("error", call_resp)
            payload = json.loads(call_resp["result"]["content"][0]["text"])
            self.assertTrue(payload["ok"])
            self.assertEqual(len(payload["trends"]), 1)
            self.assertEqual(payload["trends"][0]["trend_id"], "T1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
