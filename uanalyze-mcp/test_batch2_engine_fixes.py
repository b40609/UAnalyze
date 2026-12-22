"""vm/backup-20261222 第二批（v12～v15 新引擎）修正的回歸測試。

每個測試重現備份版的一個原始錯誤，並用手算或獨立公式驗證修正後的數字。全部離線：只用暫存夾、:memory: 與固定日期。
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from statistics import NormalDist

from holdings import apac_eu_supply_chain as APAC
from holdings import catalyst_engine as CE
from holdings import dealer_microstructure_engine as DM
from holdings import global_forecast as GF
from holdings import global_liquidity_energy as GLE
from holdings import global_signals as GS
from holdings import global_stress_fx_matrix as GFX
from holdings import onchain_stablecoin_liquidity as ONC
from holdings import regime_falsification_engine as RF
from holdings import tsfm_volatility_baseline as TSFM
from holdings import usd_plumbing_telemetry as USD
from holdings.ontology import classify_business_model
from holdings.store import Store

TODAY = dt.date(2026, 12, 22)
EMPTY_V15 = {"usd_plumbing": {}, "global_stress_fx": {}, "onchain_stablecoin": {}, "txo_gex_path": "/nonexistent/x.json"}


def _offline(*_a, **_k):
    raise ConnectionError("offline simulated")


def _j(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


# ── 1. 轉換債稀釋 ─────────────────────────────────────────────────────────────

class TestConvertibleDilution(unittest.TestCase):
    """依據：發行人募集與發行有價證券處理準則第 30 條，轉換公司債面額限 10 萬元或其倍數；新股數 = 發行總面額 ÷ 轉換價。"""

    def test_cb_lot_is_a_bond_not_1000_shares(self):
        # 5 億 ÷ 50 = 1,000 萬股；1,000 萬 ÷（1 億 + 1,000 萬）= 9.09%。原程式：5,000 張 × 1,000 = 500 萬股、4.76%
        for text in (
            "董事會決議發行可轉債 5,000 張，總額新台幣 5 億元，轉換價格 50 元",
            "發行國內第一次無擔保轉換公司債 5,000 張，總額新台幣 5 億元，轉換價格 50 元",
        ):
            r = CE.parse_fundraising_announcement(text, outstanding_shares=100_000_000)
            self.assertEqual(r["estimated_new_shares"], 10_000_000.0, text)
            self.assertEqual(r["estimated_dilution_pct"], 9.09, text)

    def test_cb_lots_without_total_use_statutory_face_value(self):
        for text in (
            "發行國內無擔保轉換公司債上限 5,000 張，暫定轉換價格為每股新台幣 50 元",
            "發行國內無擔保轉換公司債 5,000 張，每張面額新台幣 10 萬元，轉換價格 50 元",
            "發行國內第一次無擔保轉換公司債 5,000 張，轉換價格 50 元",
        ):
            r = CE.parse_fundraising_announcement(text, outstanding_shares=100_000_000)
            self.assertEqual(r["issue_amount_twd"], 500_000_000.0, text)
            self.assertEqual(r["estimated_dilution_pct"], 9.09, text)
        # 私募轉換債不受該條面額限制，只有張數時不猜
        priv = CE.parse_fundraising_announcement("私募轉換公司債 5,000 張，轉換價格 50 元", outstanding_shares=100_000_000)
        self.assertIsNone(priv["estimated_dilution_pct"])

    def test_common_share_lot_is_still_1000_shares(self):
        r = CE.parse_fundraising_announcement("辦理現金增資發行 8,000 張普通股，認購價 65 元", outstanding_shares=50_000_000)
        self.assertEqual(r["estimated_new_shares"], 8_000_000.0)
        self.assertEqual(r["estimated_dilution_pct"], 13.79)

    def test_unit_price_is_not_total_amount(self):
        r = CE.parse_fundraising_announcement("辦理現金增資，發行價格 45 元，募集總金額 9 億元", outstanding_shares=100_000_000)
        self.assertEqual(r["issue_amount_twd"], 900_000_000.0)
        self.assertEqual(r["estimated_new_shares"], 20_000_000.0)

    def test_foreign_currency_is_not_read_as_twd(self):
        r = CE.parse_fundraising_announcement("海外可轉債發行總額 3 億美元，轉換價格 100 元", outstanding_shares=100_000_000)
        self.assertIsNone(r["issue_amount_twd"])
        self.assertIsNone(r["estimated_dilution_pct"])

    def test_non_dilutive_announcements_do_not_match(self):
        for text in (
            "ECB 利率決議：維持利率不變",
            "國內第一次無擔保轉換公司債到期還本及終止上櫃",
            "私募普通股案剩餘額度不繼續辦理",
            "董事會決議取消辦理現金增資",
        ):
            self.assertFalse(CE.parse_fundraising_announcement(text)["matched"], text)
        mixed = CE.parse_fundraising_announcement("前次私募案不繼續辦理，本次擬辦理現金增資發行 5,000 張", outstanding_shares=100_000_000)
        self.assertEqual(mixed["fundraising_type"], "rights_issue")

    def _dilution(self, with_stock_dividend: bool) -> dict:
        st = Store(":memory:")
        try:
            st.upsert("fin_market", [
                {"code": "9999", "date": "2025Q3", "share_capital": 1_000_000.0},
                {"code": "9999", "date": "2026Q3", "share_capital": 1_200_000.0},
            ])
            if with_stock_dividend:
                st.upsert("corporate_events", [{
                    "code": "9999", "event_date": "2026-08-20", "event_type": "ex_dividend", "title": "除權息預告（權）",
                    "extra": json.dumps({"cash_dividend": 0, "stock_dividend": 0.2}),
                }])
            with tempfile.TemporaryDirectory() as td:
                return CE.detect_equity_dilution(st, "9999", catalyst_path=Path(td) / "c.json", today=TODAY)
        finally:
            st.db.close()

    def test_stock_dividend_is_not_high_dilution(self):
        # 股票股利讓每位股東等比例增加，不攤薄持股；原程式一律判 high
        self.assertEqual(self._dilution(True)["severity"], "moderate")
        plain = self._dilution(False)
        self.assertEqual(plain["severity"], "high")
        self.assertIn("成因待確認", plain["summary"])


# ── 2. Charm 口數 ─────────────────────────────────────────────────────────────

class TestCharmContracts(unittest.TestCase):
    SPOT, SIGMA, RATE = 23000.0, 0.18, 0.015
    CHAIN = {22000: (500, 3000), 22500: (1500, 4000), 23000: (3000, 3000), 23500: (5000, 1500), 24000: (6000, 500), 24500: (2000, 100)}

    def _lines(self) -> list[str]:
        rows = []
        for k, (c_oi, p_oi) in self.CHAIN.items():
            for cp, oi in (("買權", c_oi), ("賣權", p_oi)):
                rows.append(json.dumps({"Contract": "TXO", "TradingSession": "一般", "OpenInterest": str(oi), "StrikePrice": str(k),
                                        "ContractMonth(Week)": "202701", "Date": "20261221", "CallPut": cp}, ensure_ascii=False))
        return rows

    def _delta(self, strike: float, t: float, call: bool) -> float:
        d1 = (math.log(self.SPOT / strike) + (self.RATE + 0.5 * self.SIGMA ** 2) * t) / (self.SIGMA * math.sqrt(t))
        return NormalDist().cdf(d1) - (0.0 if call else 1.0)

    def test_charm_matches_independent_one_day_delta_change(self):
        """不用 bs_greeks，直接算「明天的 Delta 減今天的 Delta」。原程式把已經是每日值的 charm 再除 365，且方向相反。"""
        days = 20.0
        out = DM.parse_taifex_txo_lines(self._lines(), spot_hint=self.SPOT, iv_annual=self.SIGMA, dte_days=int(days))
        now, tomorrow = days / 365.0, (days - 1.0) / 365.0
        dealer = 0.0  # 造市商做多 Call、做空 Put
        for k, (c_oi, p_oi) in self.CHAIN.items():
            dealer += c_oi * (self._delta(k, tomorrow, True) - self._delta(k, now, True))
            dealer -= p_oi * (self._delta(k, tomorrow, False) - self._delta(k, now, False))
        expected = -dealer * 50.0 / 200.0  # 對沖方向與部位 Delta 變動相反；TXO 50 元/點、TXF 200 元/點
        self.assertGreater(abs(expected), 20.0)
        self.assertAlmostEqual(out["charm_txf_contracts"] / expected, 1.0, delta=0.06)

    def test_charm_agrees_with_options_gex(self):
        """與 repo 既有 options_gex 的同名計算一致。"""
        from holdings.options_gex import _compute_net_gex_at_spot
        out = DM.parse_taifex_txo_lines(self._lines(), spot_hint=self.SPOT, iv_annual=self.SIGMA, dte_days=20)
        legs = []
        for k, (c_oi, p_oi) in self.CHAIN.items():
            legs.append({"strike": float(k), "option_type": "call", "oi": c_oi, "iv": self.SIGMA, "t_years": 20 / 365.0})
            legs.append({"strike": float(k), "option_type": "put", "oi": p_oi, "iv": self.SIGMA, "t_years": 20 / 365.0})
        ref = _reference_charm(_compute_net_gex_at_spot, legs, self.SPOT, self.RATE)
        self.assertAlmostEqual(out["charm_txf_contracts"], ref, delta=0.2)

    def test_no_builtin_market_state_when_inputs_missing(self):
        """原程式沒有 GEX 時沿用寫死的正 Gamma +125 億與寬度，直接加分；VIX>=20 也被當成負 Gamma。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "txo_gex_latest.json"
            empty = DM.score_dealer_microstructure(txo_gex_path=p, today=TODAY)
            self.assertEqual(empty["log_odds_delta"], 0.0)
            self.assertIsNone(empty["txo_gex"]["net_gex_twd_bn"])
            vix_only = DM.score_dealer_microstructure({"vix_level": 24.0}, txo_gex_path=p, today=TODAY)
            self.assertIsNone(vix_only["negative_gamma_active"])
            # 一個月前的 GEX 快照不能代表今天
            p.write_text(json.dumps({"net_gex_twd_bn": -25.0, "spot": 23000.0, "zero_gamma_level": 23500.0, "as_of_date": "2026-11-20"}), encoding="utf-8")
            old = DM.score_dealer_microstructure(txo_gex_path=p, today=TODAY)
            self.assertEqual(old["log_odds_delta"], 0.0)
            self.assertNotEqual(old["txo_gex_source"], "live_options_gex")


def _reference_charm(fn, legs, spot, rate) -> float:
    """options_gex 的函式介面若調整，這裡會直接報錯而不是默默略過。"""
    import inspect
    from holdings.options_gex import bs_greeks
    assert "charm" in inspect.getsource(fn)
    total = 0.0
    for leg in legs:
        ch = bs_greeks(spot, leg["strike"], leg["t_years"], rate, leg["iv"], leg["option_type"])["charm"]
        total += (1.0 if leg["option_type"] == "call" else -1.0) * leg["oi"] * ch
    return -total * 50.0 / 200.0


# ── 3. Fed 升息／降息機率 ─────────────────────────────────────────────────────

def _fred(*pts: tuple[str, str]) -> bytes:
    return _j({"observations": [{"date": d, "value": v} for d, v in pts]})


def _pm_event(title: str, end: str, legs: list[tuple[str, str, float, float]]) -> dict:
    return {"title": title, "endDate": end, "markets": [
        {"question": q, "groupItemTitle": g, "outcomes": '["Yes", "No"]', "outcomePrices": json.dumps([str(p), str(round(1 - p, 4))]),
         "volume": str(v), "endDate": end} for q, g, p, v in legs]}


FED_JAN = _pm_event("Fed decision in January?", "2027-01-27T00:00:00Z", [
    ("Will the Fed decrease interest rates by 50+ bps after the January 2027 meeting?", "50+ bps decrease", 0.002, 3e6),
    ("Will the Fed decrease interest rates by 25 bps after the January 2027 meeting?", "25 bps decrease", 0.008, 3e6),
    ("Will there be no change in Fed interest rates after the January 2027 meeting?", "No change", 0.145, 5e6),
    ("Will the Fed increase interest rates by 25+ bps after the January 2027 meeting?", "25+ bps increase", 0.855, 9e6),
])
FED_YEAR_COUNT = _pm_event("How many Fed rate cuts in 2027?", "2027-12-31T00:00:00Z", [
    ("Will no Fed rate cuts happen in 2027?", "0 (0 bps)", 0.60, 9e6),
    ("Will 2 Fed rate cuts happen in 2027?", "2 (50 bps)", 0.12, 8e6),
])


class TestFedProbability(unittest.TestCase):
    """依據：同一次會議的「降／不變／升」互斥且合計為 1；全年降息次數是另一個題目，不能混進單次會議機率。"""

    def test_hike_contract_is_not_counted_as_cut(self):
        r = GS.parse_polymarket_events(_j([FED_YEAR_COUNT, FED_JAN]), today=TODAY)["topic_probs"]
        # 降息 0.010、不變 0.145、升息 0.855，合計 1.010；正規化後 0.0099 / 0.1436 / 0.8465
        self.assertAlmostEqual(r["fed_cut_prob"], 0.0099, delta=0.0005)
        self.assertAlmostEqual(r["fed_hike_prob"], 0.8465, delta=0.0005)
        self.assertAlmostEqual(r["fed_cut_prob"] + r["fed_hold_prob"] + r["fed_hike_prob"], 1.0, delta=0.001)

    def test_no_change_market_alone_is_not_a_cut(self):
        ev = _pm_event("Fed decision in January?", "2027-01-27T00:00:00Z", [
            ("Will there be no change in Fed interest rates after the January 2027 meeting?", "No change", 0.90, 5e6)])
        self.assertIsNone(GS.parse_polymarket_events(_j([ev]), today=TODAY)["topic_probs"].get("fed_cut_prob"))

    def test_kalshi_hike_by_zero_means_hold(self):
        """題目格式取自 2026-12-22 的 KXFEDDECISION-27JAN；「Hike rates by 0bps」是維持不變。"""
        def leg(move: str, sub: str, bid: str, ask: str) -> dict:
            return {"title": f"Will the Federal Reserve {move} at their January 2027 meeting?", "yes_sub_title": sub, "status": "active",
                    "yes_bid_dollars": bid, "yes_ask_dollars": ask, "volume_fp": "100000", "event_ticker": "KXFEDDECISION-27JAN"}
        legs = [leg("Cut rates by >25bps", "Cut >25bps", "0.0000", "0.0100"), leg("Cut rates by 25bps", "Cut 25bps", "0.0000", "0.0100"),
                leg("Hike rates by 0bps", "Fed maintains rate", "0.1500", "0.1600"), leg("Hike rates by 25bps", "Hike 25bps", "0.8300", "0.8400"),
                leg("Hike rates by >25bps", "Hike >25bps", "0.0100", "0.0200")]
        r = GS.parse_kalshi_markets(_j({"markets": legs}), today=TODAY)["topic_probs"]
        # 降 0.010、不變 0.155、升 0.850，合計 1.015
        self.assertAlmostEqual(r["fed_cut_prob"], 0.0099, delta=0.0005)
        self.assertAlmostEqual(r["fed_hold_prob"], 0.1527, delta=0.0005)
        self.assertAlmostEqual(r["fed_hike_prob"], 0.8374, delta=0.0005)

    def test_hold_or_hike_gives_no_easing_bonus(self):
        """備份版把「維持不變 90%」當成降息 90%，第 7 柱因此加 0.05。"""
        hold = _pm_event("Fed decision in January?", "2027-01-27T00:00:00Z", [
            ("Will there be no change in Fed interest rates after the January 2027 meeting?", "No change", 0.90, 5e6)])
        for ev in (hold, FED_JAN):
            probs = GS.parse_polymarket_events(_j([ev]), today=TODAY)["topic_probs"]
            out = GS.score_global_signals_pillar({"prediction_markets": {**probs, "date": "2026-12-22", "status": "live"}}, {}, today=TODAY)
            self.assertEqual(out["delta"], 0.0)
            self.assertNotIn("降息機率", out["detail"])


# ── 4. 舊資料不得標成即時 ─────────────────────────────────────────────────────

class TestStaleDataNotLive(unittest.TestCase):
    def test_partial_sync_is_not_live(self):
        """備份版只要有一個來源成功，就把整包標成 live＋今天日期。"""
        sofr = _j({"refRates": [{"effectiveDate": "2026-12-18", "type": "SOFR", "percentRate": 3.70, "percentPercentile99": 3.80}]})

        def only_sofr(url: str, timeout: float = 8.0) -> bytes:
            if "secured/sofr" in url:
                return sofr
            raise ConnectionError("offline")
        with tempfile.TemporaryDirectory() as td:
            s = USD.sync_usd_plumbing_telemetry(out_path=Path(td) / "u.json", fetcher=only_sofr)
        self.assertEqual(s["source"], "v15_partial_live")
        self.assertEqual(s["as_of_date"], "2026-12-18")
        self.assertEqual(s["net_liquidity"]["status"], "baseline")
        # 只有 SOFR、沒有同一天的 IORB，不能拿內建 IORB 湊出利差
        self.assertIsNone(s["repo_plumbing"].get("sofr_iorb_bps"))

    def test_builtin_values_never_score(self):
        """沒有任何快照時，各柱都不得用內建值加減分。"""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self.assertEqual(USD.score_usd_plumbing(USD.load_usd_plumbing_snapshot(base / "a.json"), today=TODAY)["log_odds_delta"], 0.0)
            self.assertEqual(GFX.score_global_stress_fx(GFX.load_global_stress_fx_snapshot(base / "b.json"), today=TODAY)["log_odds_delta"], 0.0)
            self.assertEqual(ONC.score_onchain_liquidity(ONC.load_onchain_stablecoin_snapshot(base / "c.json"), today=TODAY)["log_odds_delta"], 0.0)
            p8 = APAC.score_supply_chain_hard_data(APAC.load_apac_eu_hard_data_snapshot(base / "d.json"), business_model_id="moat_heavy_capex", today=TODAY)
            self.assertEqual(p8["delta"], 0.0)
            self.assertNotEqual(p8["cycle_id"], "supercycle_expansion")
            p7 = GS.score_global_signals_pillar(GS.load_global_signals_snapshot(base / "e.json"), {}, today=TODAY)
            self.assertEqual(p7["delta"], 0.0)
            bundle = RF.load_v15_monetary_microstructure_bundle(data_dir=base, today=TODAY)["pillar_9"]
            self.assertEqual(bundle["delta"], 0.0)
            self.assertNotEqual(bundle["systemic_state"], "NORMAL")

    def test_failed_resync_demotes_to_cached_with_old_date(self):
        llama = _j({"peggedAssets": [{"symbol": "USDT", "pegType": "peggedUSD", "price": 1.0, "circulating": {"peggedUSD": 170e9},
                                       "circulatingPrevWeek": {"peggedUSD": 169e9}, "circulatingPrevMonth": {"peggedUSD": 168e9}}]})
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "s.json"
            first = ONC.sync_onchain_stablecoins(out_path=p, fetcher=lambda *_a, **_k: llama)
            second = ONC.sync_onchain_stablecoins(out_path=p, fetcher=_offline)
        self.assertEqual(first["status"], "live")
        self.assertEqual(second["status"], "cached")
        self.assertEqual(second["as_of_date"], first["as_of_date"])
        later = ONC.score_onchain_liquidity(second, today=dt.date.today() + dt.timedelta(days=30))
        self.assertEqual(later["onchain_regime"], "NO_DATA")

    def test_old_tic_file_is_dated_by_its_own_header(self):
        """備份版抓的 mfh.txt 停在 2023-01，卻標今天日期與 live。"""
        old = (b"MAJOR FOREIGN HOLDERS OF TREASURY SECURITIES\n(in billions of dollars)\n"
               b"                          Jan      Dec      Nov\n"
               b"Country                  2023     2022     2022\n"
               b"Japan                  1104.4   1076.3   1082.3\n"
               b"China, Mainland         859.4    867.1    870.2\n"
               b"United Kingdom          668.3    654.5    645.8\n"
               b"Belgium                 331.1    354.3    332.9\n"
               b"Taiwan                  234.6    226.4    222.5\n")
        r = GFX.parse_treasury_tic_mfh_text(old)
        self.assertEqual(r.get("as_of_month"), "2023-01")
        scored = GFX.score_global_stress_fx({"treasury_tic": {**r, "status": "live"}}, today=TODAY)
        self.assertEqual(scored["log_odds_delta"], 0.0)
        self.assertFalse(scored["tic_custody_shift_alert"])

    def test_tga_reads_closing_balance_row(self):
        """現行 API 的 close_today_bal 是字串 null；期末餘額在 Closing Balance 那一列的 open_today_bal。"""
        def row(day: str, acct: str, bal: str) -> dict:
            return {"record_date": day, "account_type": acct, "open_today_bal": bal, "close_today_bal": "null"}
        raw = _j({"data": [
            row("2026-12-18", "Treasury General Account (TGA) Opening Balance", "880000"),
            row("2026-12-18", "Treasury General Account (TGA) Closing Balance", "901730"),
            row("2026-11-18", "Treasury General Account (TGA) Opening Balance", "700000"),
            row("2026-11-18", "Treasury General Account (TGA) Closing Balance", "892310"),
        ]})
        r = GLE.parse_us_treasury_tga_json(raw)
        self.assertTrue(r.get("ok"))
        self.assertAlmostEqual(r["tga_balance_usd_bn"], 901.73, places=2)
        self.assertAlmostEqual(r["tga_change_30d_usd_bn"], 9.42, places=2)

    def test_taifex_put_call_current_field_names(self):
        raw = b"\xef\xbb\xbf" + _j([
            {"Date": "20261221", "PutVolume": "1", "CallVolume": "2", "PutCallVolumeRatio%": "95.1", "PutOI": "1", "CallOI": "2", "PutCallOIRatio%": "56.04"},
            {"Date": "20261218", "PutVolume": "1", "CallVolume": "2", "PutCallVolumeRatio%": "97.0", "PutOI": "1", "CallOI": "2", "PutCallOIRatio%": "60.10"},
        ])
        r = GS.parse_taifex_put_call_json(raw)
        self.assertAlmostEqual(r["oi_ratio_pct"], 56.04, places=2)
        self.assertEqual(r["date"], "2026-12-21")

    def test_taifex_request_does_not_ask_for_csv(self):
        """期交所 OpenAPI 依 Accept 決定格式：帶 text/csv 就回中文 CSV，備份版因此永遠抓不到 P/C 比。"""
        def server(req, timeout=0):
            accept = req.get_header("Accept") or ""
            body = "日期,賣權成交量\n20261221,113093\n".encode("utf-8-sig") if "csv" in accept else _j([{"Date": "20261221", "PutCallOIRatio%": "56.04"}])
            resp = mock.MagicMock()
            resp.read.return_value, resp.headers = body, {"Content-Type": "application/octet-stream"}
            resp.__enter__.return_value = resp
            return resp

        with mock.patch("urllib.request.urlopen", side_effect=server):
            raw, _ = GS._http_get(GS.TAIFEX_PUT_CALL_URL)
        self.assertEqual(GS.parse_taifex_put_call_json(raw).get("oi_ratio_pct"), 56.04)

    def test_fred_partial_failure_does_not_fill_with_builtin(self):
        """備份版 FRED 失敗的欄位用內建值補，再把整包標成最新日期。"""
        def fetch(_url: str, sid: str) -> bytes:
            if sid == "DGS10":
                return _fred(("2026-12-17", "4.10"), ("2026-12-18", "4.12"))
            raise TimeoutError("timeout")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "m.json"
            snap = GF.sync_global_macro_fred(out_path=p, fetcher=fetch)
            self.assertEqual(snap["source"], "fred_partial_live")
            self.assertNotIn("hy_oas", snap)
            reg = GF.classify_global_macro_regime(json.loads(p.read_text(encoding="utf-8")), today=TODAY)
        self.assertEqual(reg["regime_id"], "insufficient_data")
        self.assertIsNone(reg["signals"]["vix"])

    def test_fred_without_key_makes_no_request_and_scores_nothing(self):
        from holdings import fred_api
        with tempfile.TemporaryDirectory() as td, mock.patch.dict("os.environ"), \
                mock.patch("urllib.request.urlopen", side_effect=OSError("offline")) as net:
            os.environ.pop(fred_api.API_KEY_ENV, None)
            macro = GF.sync_global_macro_fred(out_path=Path(td) / "m.json")
            self.assertEqual(net.call_count, 0)
            usd = USD.sync_usd_plumbing_telemetry(out_path=Path(td) / "u.json")
            self.assertFalse([c for c in net.call_args_list if "stlouisfed" in c.args[0].full_url])
        self.assertTrue(all("未設定" in e for e in macro["errors"]))
        self.assertIn("未設定", usd["sync_errors"]["fred_WALCL"])
        self.assertEqual(GF.classify_global_macro_regime(macro, today=TODAY)["regime_id"], "insufficient_data")
        self.assertEqual(USD.score_usd_plumbing(usd, today=TODAY)["log_odds_delta"], 0.0)

    def test_fred_key_goes_to_official_api_only_and_never_into_output(self):
        import http.client
        import urllib.error
        from holdings import fred_api
        fake = "0123456789abcdef" * 2  # 測試假值
        ok = mock.MagicMock()
        ok.__enter__.return_value = ok
        ok.read.return_value = _fred(("2026-12-18", "4.12"))
        with mock.patch.dict("os.environ", {fred_api.API_KEY_ENV: fake}):
            with mock.patch("urllib.request.urlopen", return_value=ok) as net, tempfile.TemporaryDirectory() as td:
                p = Path(td) / "m.json"
                snap = GF.sync_global_macro_fred(out_path=p)
                self.assertNotIn(fake, p.read_text(encoding="utf-8"))
            self.assertEqual((snap["us10y"], snap["source"]), (4.12, "fred_live_api"))
            for c in net.call_args_list:
                self.assertTrue(c.args[0].full_url.startswith("https://api.stlouisfed.org/fred/series/observations?"))
                self.assertIn(fake, c.args[0].full_url)
            leaky = f"https://api.stlouisfed.org/?api_key={fake}"
            for exc in (urllib.error.HTTPError(leaky, 400, leaky, {}, None), http.client.InvalidURL(leaky), TimeoutError(leaky)):
                with mock.patch("urllib.request.urlopen", side_effect=exc), self.assertRaises(fred_api.FredApiError) as cm:
                    fred_api.fetch_observations("DGS10")
                self.assertNotIn(fake, str(cm.exception))
                self.assertIsNone(cm.exception.__context__)
        self.assertNotIn(fake, fred_api.observations_url("DGS10"))

    def test_each_macro_field_keeps_its_own_date(self):
        def fetch(_url: str, sid: str) -> bytes:
            day = "2026-10-01" if sid == "VIXCLS" else "2026-12-18"
            return _fred((day, "20.0"))
        with tempfile.TemporaryDirectory() as td:
            snap = GF.sync_global_macro_fred(out_path=Path(td) / "m.json", fetcher=fetch)
        self.assertEqual(snap["as_of_date"], "2026-10-01")
        reg = GF.classify_global_macro_regime(snap, today=TODAY)
        self.assertIsNone(reg["signals"]["vix"])  # 近三個月前的 VIX 不能代表現在
        self.assertIsNone(reg["signals"]["vix_term_ratio"])

    def test_no_macro_snapshot_means_unknown_regime(self):
        """備份版沒有快照時用內建值判成「高利率緊縮」，並對各商業模式加減分。"""
        reg = GF.classify_global_macro_regime(dict(GF.DEFAULT_GLOBAL_MACRO), today=TODAY)
        self.assertEqual(reg["regime_id"], "insufficient_data")

    def test_stablecoin_missing_prior_is_not_zero_change(self):
        raw = _j({"peggedAssets": [
            {"symbol": "USDT", "pegType": "peggedUSD", "price": 1.0, "circulating": {"peggedUSD": 100e9}},
            {"symbol": "USDC", "pegType": "peggedUSD", "price": 1.0, "circulating": {"peggedUSD": 100e9},
             "circulatingPrevWeek": {"peggedUSD": 99e9}, "circulatingPrevMonth": {"peggedUSD": 98e9}}]})
        self.assertIsNone(ONC.parse_defillama_stablecoins_json(raw)["change_30d_pct"])


# ── 5. 回測前視偏差 ───────────────────────────────────────────────────────────

def _quarters(start_year: int, n: int) -> list[str]:
    return [f"{start_year + i // 4}Q{i % 4 + 1}" for i in range(n)]


def _fin_store(quarters: list[str], codes: dict[str, object]) -> Store:
    st = Store(":memory:")
    rows = []
    for i, q in enumerate(quarters):
        for c, fn in codes.items():
            v = fn(i)  # type: ignore[operator]
            if v is not None:
                rows.append({"code": c, "date": q, "sector_type": "general", "revenue_q": v, "gross_q": v * 0.4, "op_inc_q": v * 0.2, "eps_q": v / 100.0})
    st.upsert("fin_market", rows)
    return st


def _panel(n_codes: int):
    out = {}
    for k in range(n_codes):
        out[f"{8000 + k}"] = (lambda i, k=k: 1000.0 * (1.0 + 0.02 * i) * (1.0 + 0.25 * math.sin(i * 1.7 + k)))
    return out


class TestNoLookAhead(unittest.TestCase):
    def test_driver_list_written_later_does_not_score_history(self):
        """受惠名單 2026-12-20 才寫，不能替 2025 年的預測加分。"""
        st = _fin_store(_quarters(2024, 10), {"2330": lambda i: 1000.0 + 50 * i, "2383": lambda i: 500.0 + 20 * i})
        try:
            bt = GF.backtest_global_forecast_walkforward(st, codes=["2330", "2383"], mode="yoy", return_records=True)
            self.assertTrue(bt["ok"])
            self.assertTrue(all(r["p2"] == 0.0 for r in bt["_records"]))
            known = {"t": {"as_of_date": "2025-06-01", "expires_at": "2025-12-31", "tailwind_codes": {"2330"}, "headwind_codes": set()}}
            bt2 = GF.backtest_global_forecast_walkforward(st, codes=["2330"], mode="yoy", return_records=True, drivers=known)
            scored = {r["quarter"] for r in bt2["_records"] if r["p2"] > 0}
            # 可得日：2025Q2 = 2025-08-14、2025Q3 = 2025-11-14 在名單有效期內；2025Q1 = 2025-05-15、2025Q4 = 2026-03-31 不在
            self.assertEqual(scored, {"2025Q2", "2025Q3"})
        finally:
            st.db.close()

    def test_universe_is_ranked_within_each_quarter(self):
        """備份版用最新一季營收排名回推歷史股池：後來才長大的公司會混進早期樣本。"""
        qs = _quarters(2024, 10)
        codes = {f"{7000 + k}": (lambda i, k=k: 1000.0 + k + i) for k in range(20)}
        codes["9001"] = lambda i: 1.0 + 0.1 * i if i < 7 else 1e6 * (1 + i)  # 最後三季才暴增
        st = _fin_store(qs, codes)
        try:
            bt = GF.backtest_global_forecast_walkforward(st, limit=20, mode="yoy", return_records=True, drivers={})
            self.assertTrue(bt["ok"], "備份版先把事後寫的驅動名單塞滿股池，這裡會選不到任何有資料的公司")
            early = [r for r in bt["_records"] if r["code"] == "9001" and r["pair"].startswith(("2025Q1", "2025Q2", "2025Q3"))]
            self.assertEqual(early, [])
        finally:
            st.db.close()

    def test_missing_quarter_is_not_treated_as_adjacent(self):
        qs = [q for q in _quarters(2024, 11) if q != "2025Q4"]
        st = _fin_store(qs, {"8001": lambda i: 1000.0 + 10 * i})
        try:
            bt = GF.backtest_global_forecast_walkforward(st, codes=["8001"], mode="qoq", drivers={})
            self.assertNotIn("2025Q3->2026Q1", bt["quarters_evaluated"])
            self.assertIn("2025Q3->2025Q4", bt["skipped_quarter_gaps"])
        finally:
            st.db.close()

    def test_calibration_uses_only_earlier_quarters(self):
        """改動最後一季的答案，不得影響更早各季的校準後機率。"""
        qs = _quarters(2023, 14)
        panel = _panel(12)
        st1, st2 = _fin_store(qs, panel), _fin_store(qs, panel)
        try:
            st2.db.execute("UPDATE fin_market SET op_inc_q = -op_inc_q WHERE date=?", (qs[-1],))
            a = GF.backtest_global_forecast_walkforward(st1, codes=list(panel), mode="yoy", drivers={})
            b = GF.backtest_global_forecast_walkforward(st2, codes=list(panel), mode="yoy", drivers={})
            for k in ("fitted_temperature", "fitted_intercept", "train_base_rate"):
                self.assertEqual(a["oos_temperature_calibration"][k], b["oos_temperature_calibration"][k])
            self.assertNotEqual(a["oos_temperature_calibration"]["holdout_calibrated_brier"], b["oos_temperature_calibration"]["holdout_calibrated_brier"])
        finally:
            st1.db.close()
            st2.db.close()

    def test_aci_updates_once_per_quarter(self):
        """同一季的結果同時揭曉：同季內的排列順序不得改變任何半徑或覆蓋率。"""
        import random
        rng = random.Random(7)
        by_q = {q: [(rng.uniform(0.3, 0.7), float(rng.random() < 0.6)) for _ in range(12)] for q in "ABCDEF"}
        fwd = [(p, q) for q in "ABCDEF" for p in by_q[q]]
        rev = [(p, q) for q in "ABCDEF" for p in reversed(by_q[q])]
        r1 = GF.compute_aci_calibration([x[0] for x in fwd], groups=[x[1] for x in fwd])
        r2 = GF.compute_aci_calibration([x[0] for x in rev], groups=[x[1] for x in rev])
        self.assertEqual(r1, r2)
        self.assertEqual(r1["evaluated_batches"], 5)

    def test_cpcv_never_splits_or_touches_a_test_quarter(self):
        """依據：López de Prado 的 purge，剔除標籤期間與測試集重疊的訓練樣本。q 季標籤就是 q+1 季財報，所以前後各剔一整季。"""
        qs = _quarters(2022, 18)
        panel = _panel(15)
        st = _fin_store(qs, panel)
        try:
            r = GF.run_cpcv_validation(st, codes=list(panel), n_groups=6, k_test=2, mode="yoy", purge_gap=0, drivers={})
        finally:
            st.db.close()
        self.assertTrue(r["ok"], r)
        self.assertGreaterEqual(r["purge_gap"], 1)
        order = {q: i for i, q in enumerate(qs)}
        for path in r["sample_paths"]:
            train, test = set(path["train_quarters"]), set(path["test_quarters"])
            self.assertFalse(train & test)
            gap = min(abs(order[a] - order[b]) for a in train for b in test)
            self.assertGreaterEqual(gap, 2)
        # 每筆樣本只計一次，不因出現在多條路徑而重複
        self.assertLessEqual(r["unique_oos_samples"], r["sample_count"])
        self.assertEqual(r["aci_oos_calibration"]["sample_count"], r["unique_oos_samples"])

    def test_cpcv_refuses_when_too_few_quarters(self):
        panel = _panel(24)
        st = _fin_store(_quarters(2025, 7), panel)
        try:
            r = GF.run_cpcv_validation(st, codes=list(panel), mode="yoy", drivers={})
        finally:
            st.db.close()
        self.assertFalse(r["ok"])

    def test_partial_pillar_calibration_is_not_applied_to_nine_pillars(self):
        card = {"code": "2330", "name": "台積電", "buy_side_memo": {"evidence_grade": "A", "expectation_gap": {}, "global_drivers": {}}}
        kw = dict(macro={"status": "override"}, global_signals={}, hard_data={}, liquidity_energy={}, today=TODAY,
                  monetary_microstructure_v15=EMPTY_V15)
        raw = GF.synthesize_global_forecast(card, **kw)
        cal = {"temperature": 2.0, "intercept": 0.9, "aci_radius": 0.3, "aci_target_coverage": 0.85, "pillar_scope": "walkforward_p1_p2_p4_yoy_op_inc"}
        out = GF.synthesize_global_forecast(card, calibration=cal, **kw)
        self.assertFalse(out["calibration_applied"]["active"])
        self.assertEqual(out["scenario_probabilities"], raw["scenario_probabilities"])
        # 沒有同一組柱的實證覆蓋率，就不宣稱 85% 區間（備份版用預設半徑 0.22 宣稱）
        self.assertFalse(out["conformal_interval"]["available"])
        self.assertIsNone(out["conformal_interval"]["target_coverage_pct"])
        same = GF.synthesize_global_forecast(card, calibration={**cal, "pillar_scope": GF.LIVE_PILLAR_SCOPE}, **kw)
        self.assertTrue(same["calibration_applied"]["active"])

    def test_auto_resolve_does_not_settle_with_already_known_quarter(self):
        """12 月發出的預測，不能拿 11 月就公告的 Q3 財報結算。"""
        st = _fin_store(_quarters(2025, 7), {"2330": lambda i: 1000.0 * (1 + i)})  # 2025Q1～2026Q3
        try:
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / "f.json"
                e = GF.record_forecast_prediction(code="2330", question="下季營業利益年增", prob_yes=0.7, resolve_by="2027-03-31", metric="op_inc_yoy", threshold=0.0, path=p)
                rows = json.loads(p.read_text(encoding="utf-8"))
                rows[0]["issued_at"] = "2026-12-01T09:00:00"
                p.write_text(json.dumps(rows), encoding="utf-8")
                r = GF.auto_resolve_forecast_ledger(st, path=p, today=dt.date(2027, 4, 1))
                self.assertEqual(r["newly_resolved_count"], 0)
                self.assertIn(e["id"], r["skipped_reasons"])
                st.upsert("fin_market", [{"code": "2330", "date": "2026Q4", "sector_type": "general", "revenue_q": 1.0, "op_inc_q": 1.0}])
                r2 = GF.auto_resolve_forecast_ledger(st, path=p, today=dt.date(2027, 4, 1))
                self.assertEqual(r2["newly_resolved_count"], 1)
                self.assertIn("2026Q4", r2["newly_resolved"][0]["resolution_note"])
        finally:
            st.db.close()


# ── 6. 其他一併修正 ───────────────────────────────────────────────────────────

class TestWiringAndLedgers(unittest.TestCase):
    def test_every_business_model_id_exists_in_ontology(self):
        """備份版用了不存在的 backlog_equipment_fab：設備股的體制傾斜與第 8 柱永遠是 0。"""
        import re
        src = Path(__file__).with_name("holdings").joinpath("ontology.py").read_text(encoding="utf-8")
        known = set(re.findall(r'"id":\s*"([a-z_]+)"', src)) | {classify_business_model("2330", "半導體業", None)["id"]}
        used = {bm for t in GF._REGIME_BM_TILTS.values() for bm in t} | set(APAC._TECH_SUPPLY_CHAIN_BMS)
        for d in CE.GLOBAL_DRIVERS.values():
            used |= set(d["tailwind_models"]) | set(d["headwind_models"])
        self.assertEqual(used - known, set())
        self.assertIn("custom_equipment", used)

    def test_tech_driver_gate_opens_pillar8(self):
        """備份版讀不存在的 matched_drivers 欄位，靠驅動映射的科技股永遠不套用第 8 柱。"""
        memo = {"evidence_grade": "A", "expectation_gap": {}, "global_drivers": {"tailwinds": [{"driver_id": "hbm4_memory_supercycle"}]}}
        hard = {"kr_customs_semi": {"semi_yoy_pct": 40.0}, "jp_seaj_equipment": {"yoy_pct": 25.0}, "tw_moea_orders": {"electronics_yoy_pct": 20.0}}
        fc = GF.synthesize_global_forecast({"code": "2408", "name": "測試", "buy_side_memo": memo}, macro={"status": "override"}, global_signals={},
                                           hard_data=hard, liquidity_energy={}, today=TODAY, monetary_microstructure_v15=EMPTY_V15)
        self.assertEqual(fc["factor_attribution"][7]["delta"], 0.25)
        self.assertEqual(set(getattr(GF, "TECH_SUPPLY_DRIVER_IDS", ())) - set(CE.GLOBAL_DRIVERS), set())

    def test_fomc_seed_date(self):
        """聯準會 2027 年 3 月會議為 16–17 日；備份版寫 3/19。"""
        seed = next(s for s in CE.SEED_CATALYSTS if "fomc" in s["id"])
        self.assertEqual(seed["date"], "2027-03-17")

    def test_corrupt_ledgers_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as td:
            for name, call in (
                ("cat.json", lambda p: CE.add_catalyst(date="2027-01-01", title="t", codes=["2330"], verify_metric="v", path=p)),
                ("drv.json", lambda p: CE.upsert_global_driver("x", {"label": "y"}, path=p)),
                ("fc.json", lambda p: GF.record_forecast_prediction(code="2330", question="q", prob_yes=0.5, resolve_by="2027-01-01", path=p)),
            ):
                p = Path(td) / name
                p.write_text('{"broken": [1, 2', encoding="utf-8")
                with self.assertRaises(ValueError):
                    call(p)
                self.assertEqual(p.read_text(encoding="utf-8"), '{"broken": [1, 2')

    def test_opex_ratio_is_not_shown_as_cash_flow(self):
        k = CE.extract_industry_kpis({"business_model": {"id": "moat_heavy_capex"}, "fin_market": {"opex_dilution_pp": -1.2}})
        ocf = next(x for x in k["kpis"] if "OCF" in x["name"])
        self.assertEqual(ocf["value"], "無資料")

    def test_seasonality_growth_uses_actual_month_distance(self):
        """每月固定成長 2%。備份版把相距 9 個月的成長開 12 次方，又漏算 3 個月平均的中心落後，低估約 10%，p10 還高於 p50。"""
        revs = []
        y, m = 2024, 1
        for i in range(24):
            revs.append((f"{y}-{m:02d}", 1000.0 * 1.02 ** i))
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        r = TSFM.forecast_revenue_seasonality_baseline(revs, horizon_months=1)
        nxt = 1000.0 * 1.02 ** 24
        fc = r["forecasts"][0]
        self.assertAlmostEqual(fc["p50"] / nxt, 1.0, delta=0.06)
        self.assertLessEqual(fc["p10"], fc["p50"])
        self.assertLessEqual(fc["p50"], fc["p90"])

    def test_stale_monthly_revenue_does_not_score(self):
        st = Store(":memory:")
        try:
            st.upsert("revenue", [{"code": "9999", "date": f"{y}-{m:02d}", "revenue": 1000.0 * (2 if y == 2026 else 1), "yoy": 100.0 if y == 2026 else 0.0}
                                  for y in (2025, 2026) for m in (1, 2, 3)])
            card = {"code": "9999", "name": "測試", "buy_side_memo": {"evidence_grade": "B", "expectation_gap": {}, "global_drivers": {}}, "dilution_risk": {}}
            fc = GF.synthesize_global_forecast(card, store=st, macro={"status": "override"}, global_signals={}, hard_data={}, liquidity_energy={}, today=TODAY,
                                               monetary_microstructure_v15=EMPTY_V15)
        finally:
            st.db.close()
        self.assertEqual(fc["factor_attribution"][3]["delta"], 0.0)

    def test_stress_scenario_does_not_mix_in_local_snapshot(self):
        shock = GF.HISTORICAL_MACRO_SHOCKS[-1]["macro"]
        reg = GF.classify_global_macro_regime(shock, today=TODAY)
        self.assertEqual(reg["regime_id"], "risk_off_crisis")
        self.assertIsNone(reg["signals"]["vix3m"])


if __name__ == "__main__":
    unittest.main()
