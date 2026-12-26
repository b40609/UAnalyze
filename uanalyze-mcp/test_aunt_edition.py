"""UAnalyze 阿姨版（Aunt Edition）與 Streamable HTTP 唯讀入口離線單元測試（100% 離線、不碰正式資料庫）。"""
from __future__ import annotations

import datetime as dt
import http.client
import io
import secrets
from unittest.mock import patch
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import aunt_edition as ae
from holdings import aunt_http_mcp as ahttp
from holdings.store import Store


def _seed_sample_db(db_path: Path, *, latest_date: str = "2026-12-24") -> None:
    st = Store(db_path)
    try:
        st.upsert(
            "names",
            [
                {"code": "2330", "market": "sii", "name": "台積電"},
                {"code": "2317", "market": "sii", "name": "鴻海"},
                {"code": "2337", "market": "sii", "name": "旺宏"},
                {"code": "2412", "market": "sii", "name": "中華電"},
                {"code": "2002", "market": "sii", "name": "中鋼"},
                {"code": "0050", "market": "sii", "name": "元大台灣50"},
                {"code": "0056", "market": "sii", "name": "元大高股息"},
                {"code": "030001", "market": "sii", "name": "台積電權證測試"},
            ],
        )
        base = dt.date.fromisoformat(latest_date)
        quotes = []
        insti = []
        per_rows = []
        for back in range(25):
            d = (base - dt.timedelta(days=back)).isoformat()
            quotes.append({"code": "2330", "date": d, "market": "sii", "open": 2100, "high": 2130, "low": 2090, "close": 2120.0 - back, "volume": 30000, "src": "test"})
            quotes.append({"code": "2317", "date": d, "market": "sii", "open": 220, "high": 226, "low": 219, "close": 225.0, "volume": 50000, "src": "test"})
            quotes.append({"code": "2412", "date": d, "market": "sii", "open": 169, "high": 171, "low": 168, "close": 170.0, "volume": 12000, "src": "test"})
            quotes.append({"code": "0050", "date": d, "market": "sii", "open": 89, "high": 90, "low": 88, "close": 89.25, "volume": 80000, "src": "test"})
            quotes.append({"code": "0056", "date": d, "market": "sii", "open": 44.5, "high": 45.0, "low": 44.2, "close": 44.76, "volume": 90000, "src": "test"})
            insti.append({"code": "2317", "date": d, "foreign_net": 1200.0, "trust": 300.0, "dealer": -50.0, "total": 1450.0, "src": "test"})
            insti.append({"code": "0050", "date": d, "foreign_net": -500.0, "trust": 100.0, "dealer": 0.0, "total": -400.0, "src": "test"})
            insti.append({"code": "0056", "date": d, "foreign_net": -200.0, "trust": 50.0, "dealer": 0.0, "total": -150.0, "src": "test"})
        per_rows.append({"code": "2330", "date": latest_date, "pe": 21.5, "pb": 6.2, "yield": 1.8, "src": "test"})
        per_rows.append({"code": "2412", "date": latest_date, "pe": 31.1, "pb": 3.4, "yield": 3.06, "src": "test"})
        per_rows.append({"code": "0056", "date": latest_date, "pe": None, "pb": None, "yield": 6.5, "src": "test"})
        st.upsert("market_quotes", quotes)
        st.upsert("insti", insti)
        st.upsert("per", per_rows)
        st.upsert(
            "corporate_events",
            [
                {"code": "2330", "event_date": "2026-12-10", "event_type": "ex_dividend", "name": "台積電", "title": "除權息預告（息）", "detail": "現金股利 7.00 元", "extra": "{}", "src": "test"},
            ],
        )
        # 刻意放入私有表列，測試隔離與公開副本重建會徹底排除
        st.upsert("prices", [{"code": "2330", "date": latest_date, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1, "src": "private_holding"}])
        st.upsert(
            "ua_consensus_history",
            [
                {
                    "code": "2330", "asof": latest_date, "source_kind": "test", "name": "台積電",
                    "sub_industry": "晶圓代工", "curr_year": "2026", "next_year": "2027",
                    "eps_curr_y": 100.0, "eps_next_y": 120.0, "g_curr_pct": 20.0, "g_next_pct": 20.0,
                    "cagr_3y_pct": 20.0, "est_date": latest_date, "rev_12m_yoy_pct": 30.0,
                    "inv_qoq_pct": 0.0, "cl_qoq_pct": 0.0, "source_tier": "ua_private_data", "src": "private",
                }
            ],
        )
    finally:
        st.db.close()


class TestAuntEditionLogic(unittest.TestCase):
    def test_trade_requires_actual_price_and_time(self):
        with tempfile.TemporaryDirectory() as td, self.subTest(case="MIS"):
            db = Path(td) / "market.db"
            _seed_sample_db(db)
            raw, pub = ae.open_public_store(db)
            for z, t in [("-", "10:15:00"), ("92", ""), ("92", "bad"), ("92", "10:15:00")]:
                item = dict(c="2317", z=z, w="90", y="100", t=t, d="20261224", b="91_")
                with self.subTest(z=z, t=t), patch("urllib.request.urlopen", side_effect=lambda *a, **k:
                        io.BytesIO(json.dumps({"msgArray": [item]}).encode())), patch.object(
                            ae, "_taipei_now", create=True, return_value=dt.datetime(2026, 12, 24, 10, 16)):
                    txt = ae.aunt_realtime_price(pub, "2317")
                    if z == "92" and t == "10:15:00":
                        self.assertIn("92.0", txt)
                        self.assertIn(t, txt)
                    else:
                        self.assertIn("目前沒有成交資料", txt)
                        self.assertIn("225", txt)
                        self.assertIn("2026-12-24", txt)
                        self.assertNotIn("13:30", txt)
            with patch.object(ae, "_taipei_now", create=True, return_value=dt.datetime(2026, 12, 26)), patch(
                    "urllib.request.urlopen", side_effect=TimeoutError) as remote:
                self.assertIn("目前沒有成交資料", ae.aunt_realtime_price(pub, "2317"))
                remote.assert_not_called()
            raw.db.close()

    def test_public_update_error(self):
        s = Store(":memory:")
        self.addCleanup(s.db.close)
        with patch.object(ae, "_load_update_status", return_value={
                "ok": False, "error": "local-private-marker", "finished_at": "2026-12-24T18:31:00"}):
            txt = ae.aunt_check_data_status(s)
            self.assertNotIn("local-private-marker", txt)
            self.assertIn("UPDATE_FAILED", txt)
            self.assertIn("18:31:00", txt)

    def test_refusal_closes_and_reconnects(self):
        key = secrets.token_hex(20)
        for status in (401, 413, 429):
            with self.subTest(status=status):
                server = ahttp.create_server(port=0, expected_token=key, rate_limit_max=1 if status == 429 else 2, audit_log_path=None)
                threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
                conn = http.client.HTTPConnection(*server.server_address, timeout=3)
                def post(headers):
                    conn.request("POST", "/mcp", '{"id":1,"method":"ping"}', headers)
                    response = conn.getresponse()
                    response.read()
                    return response
                valid = {"Authorization": "Bearer " + key}
                try:
                    if status == 429:
                        self.assertEqual(post(valid).status, 200)
                    headers = {} if status == 401 else dict(valid)
                    if status == 413:
                        headers["Content-Length"] = str(ahttp.MAX_POST_BYTES + 1)
                    response = post(headers)
                    self.assertEqual(response.status, status)
                    self.assertTrue(response.will_close)
                    self.assertEqual(post(valid).status, 429 if status == 429 else 200)
                finally:
                    conn.close()
                    server.shutdown()
                    server.server_close()

    def test_resolve_chinese_alias_and_bad_code(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "pub.db"
            _seed_sample_db(db)
            raw, pub = ae.open_public_store(db)
            try:
                self.assertEqual(ae.resolve_stock_query(pub, "台積電")["code"], "2330")
                self.assertEqual(ae.resolve_stock_query(pub, "海公公")["code"], "2317")
                self.assertEqual(ae.resolve_stock_query(pub, "高股息")["code"], "0056")
                miss = ae.resolve_stock_query(pub, "23399")
                self.assertFalse(miss["found"])
                self.assertTrue(any(s["code"] == "2330" for s in miss["suggestions"]))
                # 錯代號查個股體檢絕不可印出「屬於資料還不夠齊全的公司」
                txt = ae.aunt_stock_check(pub, "23399")
                self.assertIn("查無此股", txt)
                self.assertNotIn("屬於資料還不夠齊全的公司", txt)
            finally:
                raw.db.close()

    def test_empty_and_stale_db_protection(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. 空資料庫絕不可誤報「穩健多頭」
            raw_empty, pub_empty = ae.open_public_store(Path(td) / "nonexistent.db")
            try:
                w_txt = ae.aunt_market_weather(pub_empty)
                self.assertIn("資料不足", w_txt)
                self.assertNotIn("穩健多頭", w_txt)
            finally:
                raw_empty.db.close()

            # 2. 過期資料庫與更新失敗狀態必須明確揭露
            stale_db = Path(td) / "stale.db"
            _seed_sample_db(stale_db, latest_date="2026-12-01")
            st_file = Path(td) / "status.json"
            st_file.write_text(json.dumps({"ok": False, "finished_at": "2026-12-25T18:45:00", "error": "timeout"}), encoding="utf-8")
            raw_s, pub_s = ae.open_public_store(stale_db)
            try:
                fresh = ae.check_db_freshness(pub_s, today=dt.date(2026, 12, 26), status_path=st_file)
                self.assertTrue(fresh["stale"])
                self.assertTrue(fresh["last_update_failed"])
                self.assertTrue(any("資料已過期" in w for w in fresh["warnings"]))
                self.assertTrue(any("上次自動更新沒有成功" in w for w in fresh["warnings"]))
            finally:
                raw_s.db.close()

    def test_public_isolation_etf_and_dividend_honesty(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "pub.db"
            _seed_sample_db(db)
            raw, pub = ae.open_public_store(db)
            try:
                # 私有表強制為空
                self.assertEqual(pub.series("prices", "2330"), [])
                self.assertEqual(pub.series("ua_consensus_history", "2330"), [])

                # ETF 專卡與 ETF 比較不比毛利率／ROIC／F-Score
                etf_card = ae.aunt_stock_check(pub, "0056")
                self.assertIn("ETF", etf_card)
                self.assertIn("不適用", etf_card)
                etf_cmp = ae.aunt_compare_stocks(pub, "0050", "0056")
                self.assertIn("不能拿一般公司的毛利率", etf_cmp)
                self.assertNotIn("單季毛利率（賺錢空間）", etf_cmp)

                # 中華電不被歸為 AI 硬體零組件製造
                cht_card = ae.aunt_stock_check(pub, "中華電")
                self.assertIn("電信防禦", cht_card)
                self.assertNotIn("AI 硬體零組件", cht_card)

                # 配息發放日誠實說查不到並附去哪看
                div_txt = ae.aunt_dividend_info(pub, "0056")
                self.assertIn("這個我查不到", div_txt)
                self.assertIn("發行投信官網", div_txt)
            finally:
                raw.db.close()

    def test_short_pe_history_never_claims_5y_or_cheap(self):
        """只有 15 個月日頻 PE（>=120 筆但 < 36 個月）時，不可硬寫「過去 5 年」也不可判「偏便宜／偏貴」。"""
        from holdings import card as cd

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "short_pe.db"
            st = Store(db)
            try:
                st.upsert("names", [{"code": "2330", "market": "sii", "name": "台積電"}])
                start = dt.date(2025, 9, 17)
                per_rows = []
                mq_rows = []
                for i in range(160):
                    d = (start + dt.timedelta(days=i * 2)).isoformat()
                    pe_v = 21.5 if i == 159 else 25.0 + (i % 8)
                    per_rows.append({"code": "2330", "date": d, "pe": pe_v, "pb": 7.5, "yield": 1.2, "src": "test"})
                    mq_rows.append({"code": "2330", "date": d, "market": "sii", "open": 2100, "high": 2130, "low": 2090, "close": 2120, "volume": 20000, "src": "test"})
                st.upsert("per", per_rows)
                st.upsert("market_quotes", mq_rows)
            finally:
                st.db.close()

            raw, pub = ae.open_public_store(db)
            try:
                pe = cd.pe_position(pub, "2330")
                self.assertIsNotNone(pe)
                self.assertTrue(pe["insufficient_history"])
                self.assertIn("不足 3 年", pe["span_label"])
                self.assertNotIn("近 5 年", pe["span_label"])
                txt = ae.aunt_stock_check(pub, "台積電")
                self.assertIn("不足 3 年", txt)
                self.assertIn("歷史資料不足（不評貴賤）", txt)
                self.assertNotIn("比過去 5 年多數時候便宜", txt)
                self.assertNotIn("歷史偏低區", txt)
            finally:
                raw.db.close()

    def test_rebuild_public_db_atomic_strips_private_tables(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src.db"
            dst = Path(td) / "aunt_public.db"
            st_f = Path(td) / "status.json"
            _seed_sample_db(src)
            # 額外寫入一筆 2022 年的 per，確認精簡重建完整保留 5 年 per 不被截斷
            st_src = Store(src)
            try:
                st_src.upsert("per", [{"code": "2330", "date": "2022-10-31", "pe": 13.27, "pb": 4.05, "yield": 2.82, "src": "test"}])
            finally:
                st_src.db.close()
            res = ae.rebuild_public_db_atomic(src, dst, status_path=st_f)
            self.assertTrue(res["ok"])
            self.assertTrue(dst.exists())
            con = sqlite3.connect(str(dst))
            try:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM prices").fetchone()[0], 0)
                self.assertEqual(con.execute("SELECT COUNT(*) FROM ua_consensus_history").fetchone()[0], 0)
                self.assertGreater(con.execute("SELECT COUNT(*) FROM market_quotes").fetchone()[0], 0)
                old_per = con.execute("SELECT pe FROM per WHERE code='2330' AND date='2022-10-31'").fetchone()
                self.assertIsNotNone(old_per)
                self.assertAlmostEqual(old_per[0], 13.27, places=2)
            finally:
                con.close()
            st_obj = json.loads(st_f.read_text(encoding="utf-8"))
            self.assertTrue(st_obj["ok"])


class TestAuntHttpMcpSecurity(unittest.TestCase):
    def _post_raw(self, url: str, body: dict, headers: dict[str, str] | None = None) -> tuple[int, dict]:
        req = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", **(headers or {})},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            return e.code, (json.loads(raw) if raw else {})

    def test_auth_whitelist_ratelimit_and_audit_redaction(self):
        token = "test_secret_token_aunt_20261226_xyz"
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "aunt_public.db"
            audit = Path(td) / "audit.log"
            _seed_sample_db(db)
            srv = ahttp.create_server(
                host="127.0.0.1",
                port=0,
                expected_token=token,
                db_path=db,
                rate_limit_max=5,
                rate_limit_window_s=60.0,
                audit_log_path=audit,
            )
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            url = f"http://127.0.0.1:{port}/mcp"
            try:
                # 1. 無權杖 → 401
                code1, _ = self._post_raw(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                self.assertEqual(code1, 401)

                # 2. 錯誤權杖 → 401
                code2, _ = self._post_raw(
                    url,
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    headers={"Authorization": "Bearer wrong_token_0000000000"},
                )
                self.assertEqual(code2, 401)

                auth_hdr = {"Authorization": f"Bearer {token}"}

                # 3. initialize 回傳 instructions 與 MCP-Session-Id
                code3, body3 = self._post_raw(
                    url,
                    {"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                    headers=auth_hdr,
                )
                self.assertEqual(code3, 200)
                self.assertIn("台灣繁體中文白話", body3["result"]["instructions"])

                # 4. tools/list 只含 8 支白名單工具，不含私有工具
                code4, body4 = self._post_raw(url, {"jsonrpc": "2.0", "id": 4, "method": "tools/list"}, headers=auth_hdr)
                self.assertEqual(code4, 200)
                names = {t["name"] for t in body4["result"]["tools"]}
                self.assertEqual(names, set(ahttp.ALLOWED_TOOL_NAMES))
                for priv in ("uanalyze_portfolio_review", "uanalyze_consensus_radar", "uanalyze_trade_review", "uanalyze_full_dossier"):
                    self.assertNotIn(priv, names)

                # 5. 呼叫不在白名單的工具 → -32601 拒絕
                code5, body5 = self._post_raw(
                    url,
                    {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "uanalyze_portfolio_review", "arguments": {}}},
                    headers=auth_hdr,
                )
                self.assertEqual(code5, 200)
                self.assertEqual(body5["error"]["code"], -32601)

                # 6. 呼叫白名單工具成功（中文名）
                code6, body6 = self._post_raw(
                    url,
                    {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "aunt_chips_check", "arguments": {"query": "鴻海"}}},
                    headers=auth_hdr,
                )
                self.assertEqual(code6, 200)
                txt6 = body6["result"]["content"][0]["text"]
                self.assertIn("2317 鴻海", txt6)
                self.assertIn("買超", txt6)

                # 7. 第 5 次呼叫（達上限）與第 6 次（觸發 429 限速）
                code7, _ = self._post_raw(url, {"jsonrpc": "2.0", "id": 7, "method": "ping"}, headers=auth_hdr)
                self.assertEqual(code7, 200)
                code8, _ = self._post_raw(url, {"jsonrpc": "2.0", "id": 8, "method": "ping"}, headers=auth_hdr)
                self.assertEqual(code8, 429)

                # 8. 稽核紀錄存在且絕不包含權杖原文
                log_txt = audit.read_text(encoding="utf-8")
                self.assertNotIn(token, log_txt)
                self.assertIn("tools/call:DENIED:uanalyze_portfolio_review", log_txt)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
