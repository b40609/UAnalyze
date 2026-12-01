"""UAnalyze 5.0 營運閉環離線單元測試（每日增量排程 × research.html 加密分享 × 5.0 例外推播）。

零外網請求、零實際發送 Telegram、零修改本機 private/ 設定檔。
執行：python -X utf8 uanalyze-mcp/test_ops_5_0.py
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from holdings import notify as nf
from holdings import share as sh
from holdings import update as upd
from holdings.store import Store
from holdings.workbench import build_research_payload

BANNED_WORDS = ("強力買進", "建議買進", "建議賣出", "停損價", "目標價", "買進評等", "賣出評等")


def _seed_minimal_store(db_path: Path) -> Store:
    st = Store(db_path)
    st.upsert("names", [
        {"code": "2330", "market": "sii", "name": "台積電"},
        {"code": "3324", "market": "otc", "name": "雙鴻"},
    ])
    st.upsert("market_quotes", [
        {"code": "2330", "date": "2026-11-23", "market": "sii", "close": 1000.0, "volume": 25000, "src": "test"},
        {"code": "3324", "date": "2026-11-23", "market": "otc", "close": 650.0, "volume": 5000, "src": "test"},
    ])
    st.upsert("per", [
        {"code": "2330", "date": "2026-11-23", "pe": 20.0, "pb": 6.0, "yield": 1.8, "src": "test"},
        {"code": "3324", "date": "2026-11-23", "pe": 18.0, "pb": 5.0, "yield": 1.5, "src": "test"},
    ])
    st.upsert("revenue", [
        {"code": "2330", "date": "2026-10", "revenue": 300000000.0, "yoy": 35.0, "mom": 6.0, "cum_yoy": 32.0, "industry": "半導體業", "src": "test"},
        {"code": "3324", "date": "2026-10", "revenue": 2500000.0, "yoy": 48.0, "mom": 10.0, "cum_yoy": 40.0, "industry": "電子零組件業", "src": "test"},
    ])
    # 建立連續 5 季損益＋資產負債以支援三率雙升與基本面摘要
    q_specs = [
        ("2025Q3", 1000.0, 400.0, 200.0, 200.0, 180.0, 5.0),
        ("2025Q4", 1100.0, 450.0, 210.0, 240.0, 210.0, 6.0),
        ("2026Q1", 1200.0, 510.0, 220.0, 290.0, 260.0, 7.0),
        ("2026Q2", 1300.0, 570.0, 230.0, 340.0, 300.0, 8.0),
        ("2026Q3", 1450.0, 667.0, 240.0, 427.0, 380.0, 10.0),
    ]
    rows = []
    for code, mkt in (("2330", "sii"), ("3324", "otc")):
        for q, rev, gm, opex, opi, netp, eps in q_specs:
            rows.append({
                "code": code, "date": q, "market": mkt, "sector_type": "general",
                "revenue_q": rev, "cogs_q": rev - gm, "gross_q": gm, "opex_q": opex,
                "op_inc_q": opi, "non_op_q": 10.0, "pretax_q": opi + 10.0,
                "net_parent_q": netp, "eps_q": eps,
                "revenue_ytd": rev, "cogs_ytd": rev - gm, "gross_ytd": gm, "opex_ytd": opex,
                "op_inc_ytd": opi, "non_op_ytd": 10.0, "pretax_ytd": opi + 10.0,
                "net_parent_ytd": netp, "eps_ytd": eps,
                "current_assets": 5000.0, "non_current_assets": 5000.0, "total_assets": 10000.0,
                "current_liab": 2000.0, "non_current_liab": 1000.0, "total_liab": 3000.0,
                "share_capital": 1000.0, "equity_parent": 7000.0, "equity_total": 7000.0,
                "nav_per_share": 70.0, "src": "test",
            })
    st.upsert("fin_market", rows)
    return st


def test_has_pending_factor_deadline():
    with tempfile.TemporaryDirectory() as td:
        st = _seed_minimal_store(Path(td) / "t.db")
        try:
            # 1. factor_prices 全空時，每日排程不觸發冷啟動大量補抓
            assert upd._has_pending_factor_deadline(st, dt.date(2026, 11, 24)) == []

            # 2. 放入舊公告日收盤（>=1400 檔），2026Q3 截止 2026-11-14（週六）順延至週一 11-16 → 首進場日 2026-11-17
            st.upsert("taiex", [
                {"date": "2026-08-17", "close": 22000.0, "src": "t"},
                {"date": "2026-11-16", "close": 23000.0, "src": "t"},
                {"date": "2026-11-17", "close": 23100.0, "src": "t"},
            ])
            fp_old = [
                {"code": f"{1000 + i}", "date": "2026-08-17", "market": "sii", "close": 50.0, "src": "t"}
                for i in range(1450)
            ]
            st.upsert("factor_prices", fp_old)
            # 2026Q3 的公告首交易日 2026-11-17 尚未補齊，應偵測出缺口
            pend = upd._has_pending_factor_deadline(st, dt.date(2026, 11, 24))
            assert "2026Q3" in pend

            # 補滿所有相關日期後不再報缺口（僅留 2026Q2 與 2026Q3 測試）
            st.db.execute("DELETE FROM fin_market WHERE date NOT IN ('2026Q2', '2026Q3')")
            st.db.commit()
            fp_new = [
                {"code": f"{1000 + i}", "date": "2026-11-17", "market": "sii", "close": 55.0, "src": "t"}
                for i in range(1450)
            ]
            st.upsert("factor_prices", fp_new)
            assert upd._has_pending_factor_deadline(st, dt.date(2026, 11, 24)) == []

            # P1-1 回歸：筆數不足 1400 但雙市已 mark('factor_q', ...)，不應重複判定為 pending
            st.db.execute("DELETE FROM factor_prices WHERE date='2026-11-17'")
            st.upsert("factor_prices", [{"code": "2330", "date": "2026-11-17", "market": "sii", "close": 1000.0, "src": "t"}])
            st.mark("factor_q", "sii", "2026-11-17", 1)
            st.mark("factor_q", "otc", "2026-11-17", 0)
            assert upd._has_pending_factor_deadline(st, dt.date(2026, 11, 24)) == []

            # P1-1 回歸：缺少 taiex 首交易日時，古老季別不觸發 pending，但 12 天內新截止日仍觸發 pending
            st.db.execute("DELETE FROM taiex")
            st.db.commit()
            pend_no_taiex = upd._has_pending_factor_deadline(st, dt.date(2026, 11, 24))
            assert "2026Q3" in pend_no_taiex and "2026Q2" not in pend_no_taiex
        finally:
            st.db.close()


def test_sync_research_base_orchestration_and_fault_isolation():
    with tempfile.TemporaryDirectory() as td:
        st = _seed_minimal_store(Path(td) / "t.db")
        try:
            calls: list[str] = []

            def fake_fin(store, **kw):
                calls.append(f"fin:{kw.get('quarters')}")
                return {"fetched_pairs": 0, "skipped_pairs": 14}

            def fake_rev(store, **kw):
                calls.append(f"rev:{kw.get('months')}")
                raise RuntimeError("MOPS 暫時維護")

            def fake_reg(store, src, **kw):
                calls.append("regime")
                return {"errors": []}

            def fake_fl(store, **kw):
                calls.append("factor_lab")
                return {"ok": True}

            sync_st_p = Path(td) / "sync_state.json"
            with (
                patch("holdings.fundamentals.sync_market_financials", side_effect=fake_fin),
                patch("holdings.fundamentals.sync_market_revenue_history", side_effect=fake_rev),
                patch("holdings.regime.sync_regime_data", side_effect=fake_reg),
                patch("holdings.factor_lab.sync_factor_lab_data", side_effect=fake_fl),
                patch("holdings.us_supply_chain.sync_us_sec_customers", return_value={"total_rows": 0, "errors": []}),
                patch("holdings.deep_events.sync_governance_and_events", return_value={"pledge": 0, "errors": []}),
                patch("holdings.update._has_pending_factor_deadline", return_value=[]),
            ):
                res = upd.sync_research_base(st, dt.date(2026, 11, 24), log=lambda *_: None, state_path=sync_st_p)

            assert calls == ["fin:6", "rev:13", "regime"]
            assert res["financials"]["skipped_pairs"] == 14
            assert len(res["errors"]) == 1 and "rev_hist" in res["errors"][0]
            assert res["factor_lab"]["skipped"] is True
            saved_sync_err = json.loads(sync_st_p.read_text(encoding="utf-8"))
            assert len(saved_sync_err["errors"]) == 1 and "rev_hist" in saved_sync_err["errors"][0]

            # 有新公告日缺口時應自動觸發 factor_lab，且全部成功時清空 sync_state.errors
            calls.clear()
            with (
                patch("holdings.fundamentals.sync_market_financials", side_effect=fake_fin),
                patch("holdings.fundamentals.sync_market_revenue_history", return_value={"fetched": 0}),
                patch("holdings.regime.sync_regime_data", side_effect=fake_reg),
                patch("holdings.factor_lab.sync_factor_lab_data", side_effect=fake_fl),
                patch("holdings.us_supply_chain.sync_us_sec_customers", return_value={"total_rows": 0, "errors": []}),
                patch("holdings.deep_events.sync_governance_and_events", return_value={"pledge": 0, "errors": []}),
                patch("holdings.update._has_pending_factor_deadline", return_value=["2026Q3"]),
            ):
                res2 = upd.sync_research_base(st, dt.date(2026, 11, 24), log=lambda *_: None, state_path=sync_st_p)
            assert "factor_lab" in calls and res2["factor_lab"] == {"ok": True}
            assert json.loads(sync_st_p.read_text(encoding="utf-8"))["errors"] == []

            # update.run 預設 include_research=False（既有離線單測零外網副作用）；顯式 True 才呼叫 sync_research_base
            class _FakeSrc:
                def day(self, kind, mkt, d):
                    return [{"code": "2330", "name": "台積電", "close": 1000.0, "volume": 10000, "src": "t"}] if kind == "quotes" else []
                def esb(self): return []
                def revenue(self): return [{"code": "2330", "date": "2026-10", "revenue": 100.0, "yoy": 10.0, "mom": 1.0, "cum_yoy": 10.0, "industry": "半導體業", "src": "t"}]
                def tdcc(self, _): return []
                def stock_month(self, code, mkt, m0): return [{"code": code, "date": "2026-11-23", "open": 1000.0, "high": 1010.0, "low": 990.0, "close": 1000.0, "volume": 10000, "src": "t"}]

            with patch("holdings.update.sync_research_base", side_effect=AssertionError("預設不應呼叫 sync_research_base")):
                r_def = upd.run(days=2, today=dt.date(2026, 11, 24), store=Store(":memory:"), src=_FakeSrc(), log=lambda *_: None, market_only=True)
                assert r_def["research_sync"] is None

            with patch("holdings.update.sync_research_base", return_value={"errors": []}) as m_sync:
                r_inc = upd.run(days=2, today=dt.date(2026, 11, 24), store=Store(":memory:"), src=_FakeSrc(), log=lambda *_: None, market_only=True, include_research=True)
                assert m_sync.call_count == 1 and r_inc["research_sync"] == {"errors": []}
        finally:
            st.db.close()


def test_share_research_sanitize_encrypt_and_mobile_baseline():
    # 1. 行動端 WebKit 底線檢查：禁 100vh、輸入框 16px、按鈕 44px
    for tpl in (sh._LINK_UNLOCK_TEMPLATE, sh._UNLOCK_TEMPLATE, sh._ROOT_INDEX_HTML):
        assert "100vh" not in tpl
        assert "100dvh" in tpl
    assert "font:16px var(--sans)" in sh._UNLOCK_TEMPLATE
    assert "height:44px" in sh._UNLOCK_TEMPLATE

    # 2. 隱私清理檢查
    raw_payload = {
        "version": "5.0.0",
        "generated_at": "2026-11-24T15:00:00",
        "meta": {"universe_size": 2, "fin_market_latest": "2026Q3", "fin_market_codes": 2, "rev_latest": "2026-10"},
        "optional_links": {
            "has_holdings": True, "holdings_href": "index.html",
            "has_regime": True, "regime_href": "regime.html",
            "has_crash": True, "crash_href": "crash.html",
        },
        "ledger": {
            "ok": True, "total": 1, "falsified_count": 0, "strengthened_count": 1,
            "entries": [{"id": "priv1", "code": "2330", "thesis": "我的私密研究筆記"}],
        },
        "disclaimer": "僅供研究",
    }
    clean = sh.sanitize_research_for_share(raw_payload)
    assert clean["shared"] is True and clean["public_only"] is True
    assert clean["optional_links"]["has_holdings"] is False and clean["optional_links"]["holdings_href"] is None
    assert clean["optional_links"]["has_regime"] is False and clean["optional_links"]["has_crash"] is False
    assert clean["ledger"]["entries"] == [] and clean["ledger"]["total"] == 0
    # 原本的 payload 不應被原地修改
    assert len(raw_payload["ledger"]["entries"]) == 1

    keep = sh.sanitize_research_for_share(raw_payload, include_ledger=True)
    assert len(keep["ledger"]["entries"]) == 1

    # 3. 端到端 export_all（含研究工作檯、無朋友持股檔也能獨立發佈，且向後相容）
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        st = _seed_minimal_store(tmp / "m.db")
        try:
            cfg_p = tmp / "share_config.json"
            site_d = tmp / "site"
            files_d = tmp / "files"

            with patch("holdings.share.other_portfolios", return_value=[]):
                # 未傳 with_research 且 config 無 research 時，不強行寫入 research
                cfg_plain = sh.load_or_init_config(cfg_p, [], repo="demo/site")
                assert "research" not in cfg_plain

                # 啟用 with_research 匯出研究工作檯
                res = sh.export_all(
                    cfg_p,
                    only="research",
                    site_dir=site_d,
                    files_dir=files_d,
                    store=st,
                    with_research=True,
                )
                assert len(res) == 1
                item = res[0]
                assert item["name"] == "research" and item["kind"] == "research" and item["auth"] == "link"
                assert Path(item["plain_file"]).exists()
                enc_path = Path(item["encrypted_file"])
                assert enc_path.exists()
                enc_text = enc_path.read_text(encoding="utf-8")
                assert "noindex" in enc_text and "台積電" not in enc_text and "雙鴻" not in enc_text

                # 用設定檔中的 link_key 驗證可完整解密還原
                cfg_saved = json.loads(cfg_p.read_text(encoding="utf-8"))
                lk = cfg_saved["research"]["link_key"]
                m = re.search(r"const BLOB = (\{.*?\});", enc_text)
                assert m is not None
                decrypted = sh.decrypt_link_payload(json.loads(m.group(1)), lk).decode("utf-8")
                assert '"shared":true' in decrypted and "公開研究分享版" in decrypted and "台積電" in decrypted
                assert '"has_holdings":false' in decrypted
                # 分享版頁首要有「使用說明」連結，指向同金鑰加密的 guide/
                assert "使用說明" in decrypted and "guide/" in decrypted
                g_text = Path(item["guide_file"]).read_text(encoding="utf-8")
                assert Path(item["guide_file"]).parent.name == "guide" and "noindex" in g_text
                gm = re.search(r"const BLOB = (\{.*?\});", g_text)
                assert gm is not None
                guide_plain = sh.decrypt_link_payload(json.loads(gm.group(1)), lk).decode("utf-8")
                assert "報告卡三燈" in guide_plain and "免責聲明" in guide_plain and "台積電" not in guide_plain
                from holdings.debate import BANNED_PHRASES, SYCOPHANCY_PHRASES
                for w in BANNED_PHRASES + SYCOPHANCY_PHRASES:
                    assert w not in guide_plain, f"使用說明含禁語：{w}"
                for t in ("$$", "\\frac", "\\times", "\\("):
                    assert t not in guide_plain, f"使用說明含 LaTeX：{t}"

                # 重跑一次（模擬每日 auto_publish），research slug 不得被誤刪
                res2 = sh.export_all(cfg_p, site_dir=site_d, files_dir=files_d, store=st)
                assert len(res2) == 1 and (site_d / cfg_saved["research"]["slug"] / "index.html").exists()

                # P1-2 回歸：研究工作檯拋例外時，已顯式核准啟用的朋友持股頁仍可正常匯出發佈（不退化中斷）；
                # 同時驗證未顯式啟用的新組合預設 Fail-Closed（enabled=False, public_only=True）不會誤外發。
                fake_holding_item = {"title": "朋友A", "rows": [], "changes": [], "watch": [], "nav": [], "pending": []}
                with (
                    patch("holdings.share.other_portfolios", return_value=[("朋友A", [])]),
                    patch("holdings.share.build_share_data", return_value=fake_holding_item),
                    patch("holdings.share.render_html", return_value="<!doctype html><html><body>OK_A</body></html>"),
                    patch("holdings.share.build_research_payload", side_effect=RuntimeError("模擬研究表異常")),
                ):
                    res_unenabled = sh.export_all(cfg_p, site_dir=site_d, files_dir=files_d, store=st)
                    cfg_after_new = json.loads(cfg_p.read_text(encoding="utf-8"))
                    assert cfg_after_new["portfolios"]["朋友A"]["enabled"] is False
                    assert cfg_after_new["portfolios"]["朋友A"]["public_only"] is True
                    assert [r["name"] for r in res_unenabled if not r.get("error")] == []

                    cfg_after_new["portfolios"]["朋友A"]["enabled"] = True
                    cfg_p.write_text(json.dumps(cfg_after_new, ensure_ascii=False, indent=2), encoding="utf-8")
                    res_fault = sh.export_all(cfg_p, site_dir=site_d, files_dir=files_d, store=st)
                    ok_items = [r for r in res_fault if not r.get("error")]
                    assert len(ok_items) == 1 and ok_items[0]["name"] == "朋友A"
                    # 2026-11-27 審查 F-04：研究頁匯出失敗要留在結果裡，不能無聲略過
                    assert [r["name"] for r in res_fault if r.get("error")] == ["research"]
        finally:
            st.db.close()


def test_workbench_highlights_and_notify_5_0():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        st = _seed_minimal_store(tmp / "m.db")
        try:
            payload = build_research_payload(st, private_dir=tmp, ledger_path=tmp / "ledger.json")
            assert "highlights" in payload
            assert "three_margins_up" in payload["highlights"]
            assert "revenue_breakout" in payload["highlights"]
            assert payload["highlights"]["three_margins_up"]["total_matched"] >= 1
            assert payload["highlights"]["revenue_breakout"]["total_matched"] >= 1
            assert len(payload["highlights"]["three_margins_up"]["top"]) >= 1
        finally:
            st.db.close()

        # 建構 5.0 research_data 測試情境
        res_base = {
            "generated_at": "2026-11-24T18:30:00",
            "meta": {"fin_market_latest": "2026Q3", "fin_market_codes": 1940, "rev_latest": "2026-10"},
            "regime": {
                "asof_date": "2026-11-24",
                "synthesis": {"regime_code": "BULL_EXPANSION", "regime_label": "穩健多頭擴張體制", "stress_score": 28.0},
            },
            "routing": {"primary_id": "P2", "primary_name": "成長動能主升劇本"},
            "highlights": {
                "three_margins_up": {"total_matched": 42, "top": [{"code": "3324", "name": "雙鴻"}]},
                "revenue_breakout": {"total_matched": 35, "top": [{"code": "2330", "name": "台積電"}]},
            },
            "ledger": {"total": 1, "falsified_count": 0, "entries": [
                {"id": "th1", "code": "3324", "name": "雙鴻", "verdict_code": "intact", "triggered_count": 0, "ks_checks": []},
            ]},
        }

        # 1. 首次且無任何證偽與持股變動 → 回 None（不打擾）
        assert nf.format_message(None, research=res_base, prev_state=None) is None
        st0 = nf.build_notify_state(res_base)
        assert st0["regime_code"] == "BULL_EXPANSION" and st0["fin_market_latest"] == "2026Q3"

        # 2. 論點時光機觸發證偽（無持股檔也可獨立推播）
        res_hit = json.loads(json.dumps(res_base))
        res_hit["ledger"]["falsified_count"] = 1
        res_hit["ledger"]["entries"] = [{
            "id": "th1", "code": "3324", "name": "雙鴻", "verdict_code": "falsified", "triggered_count": 1,
            "ks_checks": [{"metric": "cum_yoy", "label": "累計營收年增", "current": -3.2, "threshold": 0.0, "triggered": True}],
        }]
        msg1 = nf.format_message(None, research=res_hit, prev_state=st0)
        assert msg1 is not None and "論點時光機證偽觸發" in msg1 and "雙鴻 3324" in msg1
        assert not any(w in msg1 for w in BANNED_WORDS)

        # 記錄狀態後同一證偽不重複洗版
        st1 = nf.build_notify_state(res_hit)
        assert nf.format_message(None, research=res_hit, prev_state=st1) is None

        # 3. 體制切換 + 新季報 + 新月營收推進
        res_next = json.loads(json.dumps(res_hit))
        res_next["regime"]["synthesis"]["regime_code"] = "PLATEAU_SHARP_PULLBACK"
        res_next["regime"]["synthesis"]["regime_label"] = "景氣擴張中之急殺去槓桿修正"
        res_next["regime"]["synthesis"]["stress_score"] = 68.5
        res_next["routing"] = {"primary_id": "P1", "primary_name": "急殺撿鑽石劇本"}
        res_next["meta"]["fin_market_latest"] = "2026Q4"
        res_next["meta"]["rev_latest"] = "2026-11"
        msg2 = nf.format_message(None, research=res_next, prev_state=st1)
        assert msg2 is not None
        assert "五維體制切換" in msg2 and "P1" in msg2
        assert "新季報彙總就緒：2026Q4" in msg2 and "雙鴻(3324)" in msg2
        assert "新月營收彙總就緒：2026-11" in msg2 and "台積電(2330)" in msg2
        assert not any(w in msg2 for w in BANNED_WORDS)

        # 4. CLI --dry-run 不修改 state 檔；有訊息卻沒有 token 是「應推而沒推」：回非 0、不覆寫 state 檔（A-03）
        r_path = tmp / "research_data.json"
        s_path = tmp / "notify_state.json"
        r_path.write_text(json.dumps(res_hit, ensure_ascii=False), encoding="utf-8")
        rc = nf.main([
            "--data", str(tmp / "no_data.json"),
            "--research", str(r_path),
            "--sync-state", str(tmp / "no_sync.json"),
            "--freshness-state", str(tmp / "no_fresh.json"),
            "--state", str(s_path),
            "--dry-run",
        ])
        assert rc == 0 and not s_path.exists()

        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}, clear=False):
            rc2 = nf.main([
                "--data", str(tmp / "no_data.json"),
                "--research", str(r_path),
                "--sync-state", str(tmp / "no_sync.json"),
                "--freshness-state", str(tmp / "no_fresh.json"),
                "--state", str(s_path),
            ])
            assert rc2 == nf.EXIT_NO_CHANNEL and rc2 != 0 and not s_path.exists()

        # P1-3 回歸：證偽解除且無其他訊息時應同步清除舊指紋，之後同一條件再觸發須重新推播
        s_path.write_text(json.dumps(st1, ensure_ascii=False), encoding="utf-8")
        r_clear = tmp / "research_clear.json"
        r_clear.write_text(json.dumps(res_base, ensure_ascii=False), encoding="utf-8")
        rc3 = nf.main([
            "--data", str(tmp / "no_data.json"),
            "--research", str(r_clear),
            "--sync-state", str(tmp / "no_sync.json"),
            "--freshness-state", str(tmp / "no_fresh.json"),
            "--state", str(s_path),
        ])
        assert rc3 == 0
        st_after_clear = json.loads(s_path.read_text(encoding="utf-8"))
        assert st_after_clear["falsified_keys"] == []
        msg_retrigger = nf.format_message(None, research=res_hit, prev_state=st_after_clear)
        assert msg_retrigger is not None and "雙鴻 3324" in msg_retrigger

        # P2 回歸：非合法格式期別（如民國年混用）不誤觸新期別通知；同步異常會於推播提示
        res_bad_fmt = json.loads(json.dumps(res_base))
        res_bad_fmt["meta"]["fin_market_latest"] = "9999Q9"
        res_bad_fmt["meta"]["rev_latest"] = "2026-9"
        assert nf.format_message(None, research=res_bad_fmt, prev_state=st0) is None
        msg_err = nf.format_message(None, research=res_base, prev_state=st0, sync_state={"date": "2026-11-24", "errors": ["rev_hist: timeout"]})
        assert msg_err is not None and "5.0 研究底座增量同步異常" in msg_err


if __name__ == "__main__":
    tests = [
        test_has_pending_factor_deadline,
        test_sync_research_base_orchestration_and_fault_isolation,
        test_share_research_sanitize_encrypt_and_mobile_baseline,
        test_workbench_highlights_and_notify_5_0,
    ]
    for fn in tests:
        fn()
        print(f"PASS: {fn.__name__}")
    print(f"ALL {len(tests)}/{len(tests)} OPS 5.0 TESTS PASSED")
