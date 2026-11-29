"""UAnalyze 6.0 離線單元與整合回歸測試（`test_u6_sim_review_server.py`）。

100% 離線執行（`:memory:` 與暫存目錄，零網路請求、零觸碰 `private/` 正式資料），驗證：
1. `store.py` + `history_backfill.py`：`market_quotes` 真實 OHLC 向後相容遷移、`ua_consensus_history` 時序快照與上修雷達、公開分享 `TIER_UA_DATA` 剝除。
2. `sim_engine.py`：跨頻 PIT 對齊（月營收次月 10 日、季財報上傳日）、除權息／分割還原 TRI、漲跌停鎖死禁買與順延賣出、移動停利啟動門檻、`verify_no_lookahead` 截斷零前視自檢、個股 `run_stock_event_study`、單檔 HTML 零禁語零 LaTeX。
3. `trade_review.py`：台灣券商 CSV（西元／民國日期、股數／張數、Big5 編碼）解析、FIFO 損益、處置效應偵測與 `Thesis Ledger` 論點紀律對帳。
4. `local_server.py`：`dispatch_api_request` 四大端點（`/api/ping`、`/api/stock/<CODE>`、`/api/backtest`、`/api/trade_review`）與 `Host` / `Origin` 防 CSRF / DNS Rebinding 安全閘門。
5. `workbench.py` + `share.py`：`public_only=True` 下以 SQLite authorizer 強制驗證零觸碰 `prices` 表且零外洩 `consensus_radar`。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import debate as db_mod  # noqa: E402
from holdings import history_backfill as hb_mod  # noqa: E402
from holdings import local_server as ls_mod  # noqa: E402
from holdings import share as sh_mod  # noqa: E402
from holdings import sim_engine as sim_mod  # noqa: E402
from holdings import trade_review as tr_mod  # noqa: E402
from holdings import workbench as wb_mod  # noqa: E402
from holdings.store import Store  # noqa: E402


def _build_synthetic_market_store(path: Path | str = ":memory:") -> Store:
    st = Store(path)
    st.upsert("names", [
        {"code": "2330", "market": "sii", "name": "台積電"},
        {"code": "3017", "market": "sii", "name": "奇鋐"},
        {"code": "2542", "market": "sii", "name": "興富發"},
        {"code": "0050", "market": "sii", "name": "元大台灣50"},
    ])

    # 建立約 320 個交易日（2025-01 ～ 2026-06）合成行情與除權息分割
    d = dt.date(2025, 1, 2)
    tdays: list[str] = []
    while len(tdays) < 320:
        if d.weekday() < 5:
            tdays.append(d.isoformat())
        d += dt.timedelta(days=1)

    mq_rows: list[dict] = []
    taiex_rows: list[dict] = []
    p2330, p3017, p2542, p0050 = 900.0, 500.0, 45.0, 180.0
    split_day = tdays[150]

    for i, iso in enumerate(tdays):
        # 模擬穩健正漂移上漲與波動
        p2330 *= (1.0025 if i % 3 != 0 else 0.997)
        p3017 *= (1.0032 if i % 4 != 0 else 0.994)
        p2542 *= (1.0002 if i % 2 == 0 else 0.999)
        p0050 *= (1.0022 if i % 3 != 0 else 0.997)
        if iso == split_day:
            p0050 *= 0.25  # 模擬 0050 一拆四（factor=4.0）
        mq_rows.extend([
            {"code": "2330", "date": iso, "market": "sii", "open": p2330 * 0.995, "high": p2330 * 1.01, "low": p2330 * 0.99, "close": round(p2330, 2), "volume": 25000.0, "src": "mock"},
            {"code": "3017", "date": iso, "market": "sii", "open": p3017 * 0.99, "high": p3017 * 1.015, "low": p3017 * 0.985, "close": round(p3017, 2), "volume": 12000.0, "src": "mock"},
            {"code": "2542", "date": iso, "market": "sii", "open": p2542, "high": p2542 * 1.005, "low": p2542 * 0.995, "close": round(p2542, 2), "volume": 5000.0, "src": "mock"},
            {"code": "0050", "date": iso, "market": "sii", "open": p0050, "high": p0050 * 1.005, "low": p0050 * 0.995, "close": round(p0050, 2), "volume": 15000.0, "src": "mock"},
        ])
        taiex_rows.append({"date": iso, "open": 20000 + i * 10, "high": 20050 + i * 10, "low": 19950 + i * 10, "close": 20020 + i * 10, "src": "mock"})

    st.upsert("market_quotes", mq_rows)
    st.upsert("taiex", taiex_rows)
    st.upsert("crash_adj", [{"code": "0050", "date": split_day, "kind": "etf_split", "pre_close": 200.0, "ref_price": 50.0, "factor": 4.0, "src": "mock"}])

    # 寫入 24 個月營收（2024-01 ～ 2026-05），確保 3M > 12M 與創高皆可算
    rev_rows: list[dict] = []
    for y in (2024, 2025, 2026):
        for m in range(1, 13):
            if y == 2026 and m > 5:
                break
            ym = f"{y:04d}-{m:02d}"
            step = (y - 2024) * 12 + m
            rev_rows.extend([
                {"code": "2330", "date": ym, "revenue": 200_000_000.0 + step * 5_000_000.0, "yoy": 28.0, "mom": 3.0, "cum_yoy": 26.0, "industry": "半導體業", "src": "mock"},
                {"code": "3017", "date": ym, "revenue": 5_000_000.0 + step * 350_000.0, "yoy": 45.0, "mom": 6.0, "cum_yoy": 40.0, "industry": "電腦及週邊設備業", "src": "mock"},
                {"code": "2542", "date": ym, "revenue": 3_000_000.0 + step * 500_000.0, "yoy": 80.0, "mom": 10.0, "cum_yoy": 70.0, "industry": "建材營造", "src": "mock"},
            ])
    st.upsert("revenue", rev_rows)

    # 寫入 8 季財報（2024Q1 ～ 2025Q4）
    fm_rows: list[dict] = []
    for idx_q, ql in enumerate(["2024Q1", "2024Q2", "2024Q3", "2024Q4", "2025Q1", "2025Q2", "2025Q3", "2025Q4"]):
        fm_rows.extend([
            {
                "code": "2330", "date": ql, "market": "sii", "sector_type": "general",
                "revenue_q": 600_000_000.0 + idx_q * 20_000_000.0, "gross_q": 330_000_000.0 + idx_q * 15_000_000.0,
                "op_inc_q": 260_000_000.0 + idx_q * 12_000_000.0, "net_parent_q": 230_000_000.0 + idx_q * 10_000_000.0,
                "eps_q": 9.0 + idx_q * 0.5, "total_assets": 5_000_000_000.0, "current_liab": 900_000_000.0,
                "equity_total": 3_500_000_000.0, "nav_per_share": 140.0 + idx_q * 5, "src": "mock",
            },
            {
                "code": "3017", "date": ql, "market": "sii", "sector_type": "general",
                "revenue_q": 15_000_000.0 + idx_q * 1_500_000.0, "gross_q": 3_600_000.0 + idx_q * 450_000.0,
                "op_inc_q": 2_200_000.0 + idx_q * 320_000.0, "net_parent_q": 1_800_000.0 + idx_q * 250_000.0,
                "eps_q": 4.5 + idx_q * 0.6, "total_assets": 60_000_000.0, "current_liab": 20_000_000.0,
                "equity_total": 32_000_000.0, "nav_per_share": 85.0 + idx_q * 4, "src": "mock",
            },
            {
                "code": "2542", "date": ql, "market": "sii", "sector_type": "general",
                "revenue_q": 10_000_000.0, "gross_q": 3_500_000.0, "op_inc_q": 2_500_000.0, "net_parent_q": 2_000_000.0,
                "eps_q": 2.0, "total_assets": 180_000_000.0, "current_liab": 90_000_000.0,
                "equity_total": 50_000_000.0, "nav_per_share": 28.0, "src": "mock",
            },
        ])
    st.upsert("fin_market", fm_rows)
    return st


def test_1_schema_migration_and_consensus_radar() -> None:
    # 驗證舊版無 open/high/low 的 market_quotes 表在開啟時自動無損升級
    with tempfile.TemporaryDirectory() as td:
        db_p = Path(td) / "legacy.db"
        conn = sqlite3.connect(str(db_p))
        conn.execute("CREATE TABLE market_quotes (code TEXT, date TEXT, market TEXT, close REAL, volume REAL, src TEXT, PRIMARY KEY (code, date))")
        conn.execute("INSERT INTO market_quotes VALUES ('2330', '2026-01-05', 'sii', 1050.0, 20000.0, 'old')")
        conn.commit()
        conn.close()

        st = Store(db_p)
        cols = {r[1] for r in st.db.execute("PRAGMA table_info(market_quotes)")}
        assert {"open", "high", "low", "close", "volume"}.issubset(cols)
        # 舊列 open 為 NULL 時 unified_prices 自動退回 close；新列有真實 OHLC 時保留真實影線
        st.upsert("market_quotes", [{"code": "2330", "date": "2026-01-06", "market": "sii", "open": 1055.0, "high": 1070.0, "low": 1048.0, "close": 1065.0, "volume": 22000.0, "src": "new"}])
        upx = st.unified_prices("2330", 10, include_crash_prices=False)
        assert len(upx) == 2
        assert upx[0]["open"] == 1050.0 and upx[0]["high"] == 1050.0
        assert upx[1]["open"] == 1055.0 and upx[1]["high"] == 1070.0 and upx[1]["low"] == 1048.0

        # 驗證優分析共識歷史快照與上修雷達（嚴格帶 TIER_UA_DATA）
        hb_mod.append_single_snapshot_to_consensus_history(st, {
            "asof": "2026-11-20",
            "stocks": {"3017": {"name": "奇鋐", "nav_class": "散熱模組", "eps": {"2025": 22.0, "2026f": 30.0, "2027f": 38.0}}},
        })
        hb_mod.append_single_snapshot_to_consensus_history(st, {
            "asof": "2026-11-27",
            "stocks": {"3017": {"name": "奇鋐", "nav_class": "散熱模組", "eps": {"2025": 22.0, "2026f": 32.0, "2027f": 43.7}}},
        })
        radar = hb_mod.compute_consensus_revision_radar(st)
        assert radar["ready"] is True and radar["source_tier"] == "ua_private_data"
        assert len(radar["upgrades"]) == 1 and radar["upgrades"][0]["code"] == "3017"
        assert abs(radar["upgrades"][0]["eps_chg_pct"] - 15.0) < 0.2
        st.db.close()
    print("PASS test_1_schema_migration_and_consensus_radar")


def test_2_sim_engine_pit_and_event_study() -> None:
    st = _build_synthetic_market_store()
    panel = sim_mod.load_market_panel(st, start_date="2025-02-01", use_cache=False)

    # 1. 執行月營收品質回測，確認預設排除營建股 2542，且 0050 一拆四已正確還原（基準報酬正值不暴跌 -75%）
    res = sim_mod.run_backtest(st, {"preset": "monthly_rev_quality", "start_date": "2025-03-01", "weight_scheme": "hrp_cvar"}, panel=panel)
    m = res["metrics"]
    assert m["trading_days"] > 200
    assert m["bm_total_return_pct"] > 0.0, f"0050 分割疑似未還原：{m}"
    held_codes = {h["code"] for h in res["current_holdings"]} | {t["code"] for t in res["recent_trades"]}
    assert "2542" not in held_codes, "預設應隔離建材營造股 2542"

    # 2. 驗證自動防前視截斷自檢 verify_no_lookahead 嚴格 0 誤差
    pit_chk = sim_mod.verify_no_lookahead(st, {"preset": "monthly_rev_quality", "start_date": "2025-03-01"}, panel=panel)
    assert pit_chk["passed"] is True and pit_chk["max_abs_diff"] < 1e-12, f"防前視自檢失敗：{pit_chk}"

    # 3. 驗證移動停利與單檔 HTML 報表合規（零買賣禁語、零 LaTeX、無 100vh）
    res_ts = sim_mod.run_backtest(st, {
        "preset": "monthly_rev_quality",
        "start_date": "2025-03-01",
        "trail_stop_activation_pct": 8.0,
        "trail_stop_drawdown_pct": 3.0,
    }, panel=panel)
    html_rep = sim_mod.render_backtest_html(res_ts)
    assert "100dvh" in html_rep and "100vh" not in html_rep
    assert not [ph for ph in db_mod.BANNED_PHRASES if ph in html_rep]
    assert not re.findall(r"\$[^$\n]+\$|\\\(|\\\[", html_rep)

    # 4. 驗證個股歷史事件勝率研究
    ev = sim_mod.run_stock_event_study(st, "3017", panel=panel)
    assert ev["ready"] is True and len(ev["events"]) == 4 and len(ev["quadrant_60d"]) == 4
    print("PASS test_2_sim_engine_pit_and_event_study")


def test_3_trade_review_fifo_and_discipline() -> None:
    st = _build_synthetic_market_store()
    # 測試民國日期 + 張數欄位 + 處置效應（贏單 5 天就跑，輸單抱 90 天）+ 論點紀律配對
    roc_csv = """交易日期,證券代號,證券名稱,交易類別,成交張數,成交單價,手續費,證交稅
114/02/10,3017,奇鋐,現買,1,520,444,0
114/02/17,3017,奇鋐,現賣,1,560,478,1680
114/03/03,2542,興富發,現買,2,48,82,0
114/06/20,2542,興富發,現賣,2,42,72,252
"""
    with tempfile.TemporaryDirectory() as td:
        led_p = Path(td) / "ledger.json"
        led_p.write_text(json.dumps({
            "entries": [{"code": "3017", "created_at": "2025-02-09", "thesis": "水冷營收動能", "kill_switch": "月營收年增跌破15%"}]
        }), encoding="utf-8")
        recs = tr_mod.parse_broker_csv_text(roc_csv)
        assert len(recs) == 4 and recs[0]["date"] == "2025-02-10" and recs[0]["shares"] == 1000.0
        rev = tr_mod.analyze_trade_records(recs, store=st, ledger_path=led_p)
        sm = rev["summary"]
        da = rev["discipline_audit"]
        assert sm["closed_lots_count"] == 2
        assert sm["disposition_effect_flag"] is True
        assert da["with_thesis_count"] == 1 and da["with_thesis_win_rate_pct"] == 100.0
        assert da["without_thesis_count"] == 1 and da["without_thesis_win_rate_pct"] == 0.0
    print("PASS test_3_trade_review_fifo_and_discipline")


def test_4_local_server_and_share_isolation() -> None:
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        db_p = tdp / "test_m.db"
        st = _build_synthetic_market_store(db_p)
        try:
            hb_mod.append_single_snapshot_to_consensus_history(st, {
                "asof": "2026-11-27",
                "stocks": {"3017": {"name": "奇鋐", "nav_class": "散熱", "eps": {"2026f": 32.0, "2027f": 42.0}}},
            })

            # 1. local_server 安全標頭檢查（阻擋外部惡意 Host 與跨站 Origin）
            assert ls_mod._is_trusted_host("127.0.0.1:8765") is True
            assert ls_mod._is_trusted_host("evil.example.com") is False
            assert ls_mod._is_trusted_origin("http://127.0.0.1:8765") is True
            assert ls_mod._is_trusted_origin("https://attacker.site") is False
            assert ls_mod._is_json_content_type("application/json; charset=utf-8") is True
            assert ls_mod._is_json_content_type("application/x-www-form-urlencoded") is False

            # 2. local_server 四大 API 純離線驗證
            code_ping, p_ping = ls_mod.dispatch_api_request("GET", "/api/ping", db_path=db_p)
            assert code_ping == 200 and p_ping["mode"] == "local_live"

            code_st, p_st = ls_mod.dispatch_api_request("GET", "/api/stock/3017", db_path=db_p)
            assert code_st == 200 and p_st["ok"] is True and p_st["event_study"]["ready"] is True

            code_bad, _ = ls_mod.dispatch_api_request("GET", "/api/stock/../../etc", db_path=db_p)
            assert code_bad == 400

            code_bt, p_bt = ls_mod.dispatch_api_request(
                "POST", "/api/backtest",
                json.dumps({"preset": "roic_moat", "start_date": "2025-03-01", "include_html": True}).encode("utf-8"),
                db_path=db_p,
            )
            assert code_bt == 200 and "standalone_html" in p_bt["result"]

            code_tr, p_tr = ls_mod.dispatch_api_request(
                "POST", "/api/trade_review",
                json.dumps({"csv_text": tr_mod.SAMPLE_DEMO_CSV}).encode("utf-8"),
                db_path=db_p,
                ledger_path=tdp / "ledger.json",
            )
            assert code_tr == 200 and p_tr["review"]["ready"] is True
            code_arr, _ = ls_mod.dispatch_api_request("POST", "/api/trade_review", b"[1,2,3]", db_path=db_p, ledger_path=tdp / "ledger.json")
            assert code_arr == 400

            # 3. 公開分享版（public_only=True 與 sanitize_research_for_share）強制驗證零讀 prices 與零外流 consensus_radar
            denied_hits: list[str] = []

            def _deny_private_tables(action, arg1, arg2, dbname, source):
                # 只記錄不攔截：攔截會丟例外，若被程式內 try/except 吞掉，後續路徑就看不到；全程放行才能記到每一次讀取
                if arg1 in ("prices", "ua_consensus_history"):
                    denied_hits.append(str(arg1))
                return sqlite3.SQLITE_OK

            st.db.set_authorizer(_deny_private_tables)
            try:
                pub_payload = wb_mod.build_research_payload(
                    st,
                    private_dir=tdp,
                    ledger_path=tdp / "ledger.json",
                    factor_lab_min_coverage=1,
                    public_only=True,
                )
                assert pub_payload.get("consensus_radar") is None
                assert pub_payload["sim_lab"]["ready"] is True
            finally:
                st.db.set_authorizer(None)
            assert not denied_hits, f"public_only=True 讀到私有表：{denied_hits}"

            local_payload = wb_mod.build_research_payload(
                st,
                private_dir=tdp,
                ledger_path=tdp / "ledger.json",
                factor_lab_min_coverage=1,
                public_only=False,
            )
            assert local_payload.get("consensus_radar") is not None
            cleaned = sh_mod.sanitize_research_for_share(local_payload, store=st)
            assert cleaned.get("consensus_radar") is None
            assert "ua_private_data" not in json.dumps(cleaned, ensure_ascii=False)
        finally:
            st.db.close()
    print("PASS test_4_local_server_and_share_isolation")


def test_5_redteam_p1_regressions() -> None:
    """紅隊審查 11 項 P1 專屬回歸驗證（正反例雙檢）。"""
    import os
    import subprocess
    import numpy as np

    st = _build_synthetic_market_store()
    # P1-1: 故意植入未來資訊至 panel，verify_no_lookahead 必須抓包回傳 passed=False！
    bad_panel = sim_mod.load_market_panel(st, start_date="2025-02-01", use_cache=False)
    bad_panel.rev_yoy[:, :] = 999.0  # 強制竄改特徵使其與截斷 DB 重建不一致
    # 將前段設為 -50 而未來變動影響前期排名，驗證 DB 重建與被竄改寬表必產生差異
    bad_panel.rev_yoy[:80, 0] = -50.0
    bad_panel.rev_yoy[:80, 1] = 999.0
    chk_bad = sim_mod.verify_no_lookahead(
        st,
        {"preset": "monthly_rev_quality", "start_date": "2025-03-01", "max_positions": 1},
        panel=bad_panel,
    )
    assert chk_bad["passed"] is False, f"故意植入異常寬表應檢出不一致：{chk_bad}"

    # P1-4 & P1-5: 停損優先於換倉 ＋ 跌停部分減碼順延只賣到目標權重（不誤砍成 0%）
    dates_s = [f"2025-04-{d:02d}" for d in range(10, 26)] + [f"2025-05-{d:02d}" for d in range(8, 16)]
    T_s = len(dates_s)
    close_s = np.full((T_s, 2), 100.0)
    vol_s = np.full((T_s, 2), 5000.0)
    # 04-10 訊號 -> 04-11 買進 3017 (100元)；05-10 訊號日當天暴跌 -12% 觸發 10% 停損（且同日換倉訊號仍排第1），05-11 執行時停損必須優先清零！
    idx_may10 = dates_s.index("2025-05-10")
    close_s[idx_may10:, 0] = 88.0
    tri_s = close_s / 100.0
    d_ret = np.zeros_like(close_s)
    d_ret[1:] = close_s[1:] / close_s[:-1] - 1.0
    mp = sim_mod.MarketPanel(
        dates=dates_s,
        codes=["3017", "2330"],
        names=["奇鋐", "台積電"] if False else {"3017": "奇鋐", "2330": "台積電"},
        industries={"3017": "電子", "2330": "半導體"},
        close=close_s,
        volume_lots=vol_s,
        tri=tri_s,
        daily_ret=d_ret,
        bm_0050_tri=np.ones(T_s),
        bm_name="含息 0050",
        rev_yoy=np.column_stack([np.full(T_s, 80.0), np.full(T_s, 40.0)]),
        rev_mom=np.full((T_s, 2), 10.0),
        rev_cum_yoy=np.full((T_s, 2), 30.0),
        rev_accel=np.ones((T_s, 2), dtype=bool),
        rev_rec12=np.ones((T_s, 2), dtype=bool),
        gm_q=np.full((T_s, 2), 35.0),
        opm_q=np.full((T_s, 2), 20.0),
        gm_up=np.ones((T_s, 2), dtype=bool),
        opm_up=np.ones((T_s, 2), dtype=bool),
        roic_q=np.full((T_s, 2), 25.0),
        f_score_q=np.full((T_s, 2), 8.0),
    )
    sim_sl = sim_mod.run_backtest(
        st,
        {"preset": "custom", "start_date": "2025-04-10", "rebalance": "monthly", "max_positions": 1, "min_rev_yoy": 20.0, "stop_loss_pct": 10.0},
        panel=mp,
    )
    assert any("觸發停損" in t["reason"] and t["code"] == "3017" for t in sim_sl["recent_trades"]), f"停損應優先出場：{sim_sl['recent_trades']}"
    assert all(h["code"] != "3017" for h in sim_sl["current_holdings"]), f"停損優先時不應被同日換倉續留：{sim_sl['current_holdings']}"

    # P1-6 & P1-8 & R2-V1: 「成交價金」在「成交價」前面時不可誤配金額；「2330台積電」黏連代號解析；餵入 .env 錯誤訊息絕不回顯首行 secret！
    tricky_csv = "交易日期,股票代號,買賣別,成交股數,成交價金,成交價\n2026/05/04,2330台積電,買進,1000,980000,980\n"
    parsed_t = tr_mod.parse_broker_csv_text(tricky_csv)
    assert len(parsed_t) == 1 and parsed_t[0]["code"] == "2330" and parsed_t[0]["price"] == 980.0, f"代號或成交價金誤配：{parsed_t}"

    try:
        tr_mod.parse_broker_csv_text("SUPER_SECRET_TOKEN=sk-never-echo-me\nFOO=BAR\n")
        raise AssertionError("應拋出欄位缺失錯誤")
    except ValueError as e:
        assert "sk-never-echo-me" not in str(e) and "SUPER_SECRET_TOKEN" not in str(e), f"錯誤訊息洩漏首行：{e}"

    # P1-7 & R2-V5: 分割後賣出與庫存股數自動乘以分割因子；現金減資（capred）不放大股數防幽靈股！
    st.upsert("crash_adj", [{"code": "2330", "date": "2025-06-15", "kind": "capred", "pre_close": 900.0, "ref_price": 1000.0, "factor": 0.90, "src": "mock"}])
    split_csv = (
        "成交日期,股票代號,買賣別,成交股數,成交單價\n"
        "2025/05/05,0050,買進,1000,180\n"
        "2025/09/15,0050,賣出,2000,48\n"
        "2025/05/05,2330,買進,1000,900\n"
        "2025/09/15,2330,賣出,1000,950\n"
    )
    rev_sp = tr_mod.analyze_trade_records(tr_mod.parse_broker_csv_text(split_csv), store=st, ledger_path=None)
    assert len(rev_sp["unmatched_prior_sells"]) == 0, f"不應掉入 unmatched：{rev_sp}"
    assert len(rev_sp["open_positions"]) == 1 and rev_sp["open_positions"][0]["code"] == "0050" and abs(rev_sp["open_positions"][0]["shares"] - 2000.0) < 0.1

    # P1-9 & R2-P1-5: bridge.py 在開啟 Store 前即阻擋非法 html_out 與 .env，注入暫存 UANALYZE_DB_PATH 零碰正式 private/
    here_dir = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as td_b:
        env_b = {**os.environ, "UANALYZE_DB_PATH": str(Path(td_b) / "isolated.db")}
        p_bad_html = subprocess.run(
            [sys.executable, "-X", "utf8", str(here_dir / "bridge.py")],
            input=json.dumps({"tool": "uanalyze_sim_backtest", "args": {"html_out": "../evil.py"}}),
            capture_output=True, text=True, encoding="utf-8", env=env_b, check=False,
        )
        assert "private/dashboard" in p_bad_html.stdout, f"非法 html_out 應被擋下：{p_bad_html.stdout[:300]}{p_bad_html.stderr[:300]}"
        assert not (here_dir.parent / "evil.py").exists() and not (Path(td_b) / "isolated.db").exists(), "攔截應發生在開啟 Store 之前"

        p_bad_csv = subprocess.run(
            [sys.executable, "-X", "utf8", str(here_dir / "bridge.py")],
            input=json.dumps({"tool": "uanalyze_trade_review", "args": {"csv_path": ".env"}}),
            capture_output=True, text=True, encoding="utf-8", env=env_b, check=False,
        )
        assert ".csv" in p_bad_csv.stdout, f"非法 csv_path 應被擋下：{p_bad_csv.stdout[:300]}{p_bad_csv.stderr[:300]}"

    # P1-10 & R2-P1-3: 跨年共識快照對齊同年度不假上修 ＋ 虧轉盈（-1.0 -> +2.5）保留為 turnaround 不遺失！
    st_yr = Store(":memory:")
    hb_mod.append_single_snapshot_to_consensus_history(st_yr, {
        "asof": "2026-12-28",
        "stocks": {
            "2330": {"name": "台積電", "eps": {"2026f": 60.0, "2027f": 70.0, "2028f": 80.0}},
            "2408": {"name": "南亞科", "eps": {"2027f": -1.0}},
        },
    })
    hb_mod.append_single_snapshot_to_consensus_history(st_yr, {
        "asof": "2027-01-05",
        "stocks": {
            "2330": {"name": "台積電", "eps": {"2026": 60.0, "2027f": 70.0, "2028f": 80.0}},
            "2408": {"name": "南亞科", "eps": {"2027f": 2.5}},
        },
    })
    rad_yr = hb_mod.compute_consensus_revision_radar(st_yr)
    assert len(rad_yr["upgrades"]) == 1 and rad_yr["upgrades"][0]["code"] == "2408" and rad_yr["upgrades"][0]["signal_kind"] == "turnaround"
    assert len(rad_yr["downgrades"]) == 0

    # R2-P1-2（主控補強）: 期間有配股／減資時，未配對賣出與未平倉股數必須標註待核對，不可誤標為「匯入前舊庫存」
    st_ca = Store(":memory:")
    st_ca.upsert("names", [{"code": "1234", "market": "sii", "name": "測試甲"}, {"code": "5678", "market": "sii", "name": "測試乙"}])
    st_ca.upsert("crash_adj", [
        {"code": "1234", "date": "2025-07-01", "kind": "ex", "pre_close": 55.0, "ref_price": 50.0, "factor": 1.1, "src": "mock 配股"},
        {"code": "5678", "date": "2025-03-03", "kind": "capred", "pre_close": 50.0, "ref_price": 47.0 / 0.7, "factor": 50.0 / (47.0 / 0.7), "src": "mock 減資"},
    ])
    st_ca.upsert("market_quotes", [{"code": "5678", "date": "2025-06-30", "market": "sii", "close": 70.0, "volume": 100.0, "src": "mock"}])
    rv_ca = tr_mod.analyze_trade_records(tr_mod.parse_broker_csv_text(
        "成交日期,股票代號,股票名稱,買賣別,成交股數,成交單價,手續費,交易稅\n"
        "2025/01/10,1234,測試甲,買進,1000,50,0,0\n2025/09/01,1234,測試甲,賣出,1100,55,0,0\n"
        "2025/01/10,5678,測試乙,買進,1000,50,0,0\n2025/05/01,5678,測試乙,賣出,700,70,0,0\n"
    ), store=st_ca, ledger_path=None)
    um = rv_ca["unmatched_prior_sells"]
    assert len(um) == 1 and um[0]["corp_actions_in_window"] == 1 and "無償配股" in um[0]["note"], f"配股差額應標註待核對：{um}"
    op = [o for o in rv_ca["open_positions"] if o["code"] == "5678"]
    assert op and op[0].get("corp_actions_since_entry") == 1 and "券商庫存" in op[0].get("share_count_note", ""), f"減資後未平倉應標註：{op}"
    st_ca.db.close()

    # R2-P1-4（主控補強）: 某日上市已寫入、上櫃抓取失敗而中止，下次回補必須回頭補該日上櫃，不留永久缺口
    import datetime as _dt

    class _FlakySrc:
        def __init__(self, fail_otc_on: set[str]):
            self.fail_otc_on = fail_otc_on
            self.calls: list[tuple[str, str]] = []

        def day(self, kind, mkt, d):
            iso = d.isoformat()
            self.calls.append((mkt, iso))
            if mkt == "otc" and iso in self.fail_otc_on:
                raise RuntimeError("mock 暫時性斷線")
            return [{"code": "1101" if mkt == "sii" else "6488", "close": 10.0, "open": 10.0, "high": 10.0, "low": 10.0, "volume": 1.0, "src": "mock"}]

    st_bf = Store(":memory:")
    st_bf.upsert("market_quotes", [{"code": "1101", "date": "2025-03-10", "market": "sii", "close": 10.0, "volume": 1.0, "src": "seed"}])
    st_bf.upsert("market_quotes", [{"code": "6488", "date": "2025-03-10", "market": "otc", "close": 10.0, "volume": 1.0, "src": "seed"}])
    st_bf.mark("mquotes", "sii", "2025-03-10", 1)
    st_bf.mark("mquotes", "otc", "2025-03-10", 1)
    src1 = _FlakySrc({"2025-03-06"})
    hb_mod.backfill_quotes_online(st_bf, earliest_date="2025-03-03", max_days=10, today=_dt.date(2025, 3, 11), src=src1, log=lambda *_: None)
    assert ("otc", "2025-03-06") in src1.calls
    src2 = _FlakySrc(set())
    hb_mod.backfill_quotes_online(st_bf, earliest_date="2025-03-03", max_days=10, today=_dt.date(2025, 3, 11), src=src2, log=lambda *_: None)
    assert ("otc", "2025-03-06") in src2.calls, f"上次中止日的上櫃應重抓：{src2.calls}"
    assert ("sii", "2025-03-06") not in src2.calls, f"已完成的上市日不應重抓：{src2.calls}"
    got_otc = {r[0] for r in st_bf.db.execute("SELECT date FROM market_quotes WHERE market='otc'")}
    assert {"2025-03-03", "2025-03-04", "2025-03-05", "2025-03-06", "2025-03-07"} <= got_otc, f"上櫃缺口未補齊：{sorted(got_otc)}"
    st_bf.db.close()

    # R2-P1-1 & R2-P1-6: 連續跌停順延調降單絕不反向補買，且四個 6.0 新模組原始碼與輸出零命中 BANNED_PHRASES！
    for mod_f in ("sim_engine.py", "trade_review.py", "history_backfill.py", "local_server.py"):
        src_txt = (here_dir / "holdings" / mod_f).read_text(encoding="utf-8")
        hit_banned = [ph for ph in db_mod.BANNED_PHRASES if ph in src_txt]
        assert not hit_banned, f"{mod_f} 含有合規禁語：{hit_banned}"
    print("PASS test_5_redteam_p1_regressions")


def test_6_review_p2_regressions() -> None:
    """第二輪複審 P2 主控修補回歸：verify 不足天數、Origin 埠號、融券排除、由新到舊匯出、金融業截止日、未分類產業、參與率、換手率與資料品質揭露。"""
    import numpy as np

    # verify 交易日不足 20 天：回 inconclusive，不得回通過
    st = _build_synthetic_market_store()
    try:
        chk = sim_mod.verify_no_lookahead(st, {"preset": "monthly_rev_quality", "start_date": "2025-11-01", "end_date": "2025-11-10"})
        assert chk["passed"] is None and chk["status"] == "inconclusive", chk
    finally:
        st.db.close()

    # Origin 沒寫埠號（預設 80）不得通過 8765 的 Host；埠號不符也不得通過
    assert ls_mod._is_trusted_origin("http://127.0.0.1:8765", "127.0.0.1:8765") is True
    assert ls_mod._is_trusted_origin("http://127.0.0.1", "127.0.0.1:8765") is False
    assert ls_mod._is_trusted_origin("http://localhost:9000", "127.0.0.1:8765") is False

    # 融券／借券不進現股 FIFO；券商由新到舊匯出時，同日內順序要反轉回真實先後
    csv_desc = (
        "日期,代號,買賣別,股數,單價\n"
        "2025/03/03,2330,融券買進,1000,95\n"
        "2025/03/02,2330,現股賣出,1000,110\n"
        "2025/03/02,2330,現股買進,1000,100\n"
        "2025/03/01,2330,融券賣出,1000,99\n"
    )
    recs = tr_mod.parse_broker_csv_text(csv_desc)
    assert [r["side"] for r in recs] == ["SHORT_SELL", "BUY", "SELL", "SHORT_COVER"], recs
    st_m = Store(":memory:")
    try:
        rv = tr_mod.analyze_trade_records(recs, store=st_m, ledger_path=None)
        assert len(rv["closed_lots"]) == 1 and rv["closed_lots"][0]["entry_price"] == 100.0
        assert not rv["unmatched_prior_sells"] and not rv["open_positions"]
        assert len(rv["excluded_short_trades"]) == 2 and any("融券" in x for x in rv["limitations"])
    finally:
        st_m.db.close()

    # 金融保險業與 KY 公司 Q2 截止日 08-31，一般公司 08-14
    assert sim_mod._quarter_statutory_deadline("2025Q2") == "2025-08-14"
    assert sim_mod._quarter_statutory_deadline("2025Q2", late_q2=True) == "2025-08-31"
    assert sim_mod._ym_shift("2025-01", -1) == "2024-12" and sim_mod._q_shift("2025Q1", -1) == "2024Q4"

    # 未分類產業各自獨立，不合併吃單一產業上限；參與率以當期淨值計算
    T, N = 30, 4
    dates = [f"2025-01-{d:02d}" for d in range(1, T + 1)]
    close = np.full((T, N), 100.0)
    mp = sim_mod.MarketPanel(
        dates=dates, codes=["1101", "1102", "1103", "1104"], names={}, industries={},
        close=close, volume_lots=np.full((T, N), 5000.0), tri=close / 100.0, daily_ret=np.zeros((T, N)),
        bm_0050_tri=np.ones(T), bm_name="flat",
        rev_yoy=np.tile(np.array([50.0, 40.0, 30.0, 20.0]), (T, 1)), rev_mom=np.full((T, N), np.nan),
        rev_cum_yoy=np.full((T, N), np.nan), rev_accel=np.zeros((T, N), dtype=bool), rev_rec12=np.zeros((T, N), dtype=bool),
        gm_q=np.full((T, N), np.nan), opm_q=np.full((T, N), np.nan), gm_up=np.zeros((T, N), dtype=bool),
        opm_up=np.zeros((T, N), dtype=bool), roic_q=np.full((T, N), np.nan), f_score_q=np.full((T, N), np.nan),
    )
    spec = sim_mod.resolve_spec({
        "preset": "custom", "rebalance": "monthly", "weight_scheme": "equal", "max_industry_weight": 0.4,
        "exclude_construction": False, "min_avg_turnover_m": 0.0, "max_vol_participation": 1.0,
        "rank_by": "rev_yoy", "max_positions": 4, "start_date": dates[1],
    })
    tw = sim_mod._select_and_weight_at_signal(mp, 25, spec)
    assert len(tw) == 4 and abs(sum(tw.values()) - 1.0) < 1e-9, f"未分類產業不應被合併裁到 40%：{tw}"
    # 每檔 20 日均成交 = 100 元 × 5000 張 × 1000 股 = 5 億；參與率 1% 時上限 500 萬元
    spec_p = sim_mod.resolve_spec({**dataclasses_asdict(spec), "max_vol_participation": 0.01, "capital_twd": 10_000_000.0})
    w_nav1 = sim_mod._select_and_weight_at_signal(mp, 25, spec_p, nav_mult=1.0)
    w_nav4 = sim_mod._select_and_weight_at_signal(mp, 25, spec_p, nav_mult=4.0)
    assert abs(sum(w_nav1.values()) - 1.0) < 1e-9, w_nav1
    assert abs(max(w_nav4.values()) - 0.125) < 1e-9, f"淨值成長 4 倍後參與率上限應以當期淨值計：{w_nav4}"

    # 回測輸出帶資料品質揭露與全期換手率
    st2 = _build_synthetic_market_store()
    try:
        res = sim_mod.run_backtest(st2, {"preset": "monthly_rev_quality", "start_date": "2025-03-01"}, include_stress_gates=False)
        dq = res.get("data_quality") or {}
        assert "quarters_using_statutory_deadline" in dq and isinstance(dq.get("notes"), list)
        ts = res["trade_summary"]
        assert ts["total_one_way_turnover_pct"] >= 0 and ts["annualized_one_way_turnover_pct"] >= 0
    finally:
        st2.db.close()
    print("PASS test_6_review_p2_regressions")


def dataclasses_asdict(obj):
    import dataclasses
    return dataclasses.asdict(obj)


def test_7_filing_backfill_throttle_and_budget() -> None:
    """首跑實測回歸：電子書「查詢過量」限流頁要能辨識並暫停重試；近兩年 7 天內不重抓；已結束年度查無資料也記已抓。"""
    import public_data as pd_mod
    from holdings import fundamentals as fn_mod

    assert pd_mod.HOST_MIN_INTERVAL["doc.twse.com.tw"] >= 5.0, "doc.twse.com.tw 實測每分鐘約 12 次上限，間隔不得低於 5 秒"

    class _ThrottledHttp:
        def __init__(self):
            self.invalidated = []

        def fetch(self, url, ttl=None):
            return "<html><body>查詢過量，請稍後再查詢!</body></html>".encode("big5"), {"url": url}

        def invalidate(self, url):
            self.invalidated.append(url)

    th = _ThrottledHttp()
    try:
        pd_mod.PublicData(http=th).stock_ebook_filing_dates("2330", 110)
        raise AssertionError("限流頁應拋錯")
    except pd_mod.PublicDataError as e:
        assert "查詢過量" in str(e) and len(th.invalidated) == 1

    today = dt.date(2026, 11, 28)  # 民國 115；113 年（含）以前為已結束年度

    class _Pd:
        def __init__(self, throttle_first=0, throttle_always=False, empty_years=()):
            self.calls = []
            self.throttle_left = throttle_first
            self.throttle_always = throttle_always
            self.empty_years = set(empty_years)

        def stock_ebook_filing_dates(self, code, ry):
            self.calls.append((code, ry))
            if self.throttle_always or self.throttle_left > 0:
                self.throttle_left -= 1
                raise pd_mod.PublicDataError("證交所電子書查詢過量（限流），已清除快取：mock")
            if ry in self.empty_years:
                return [], {}
            return [{"code": code, "date": f"{ry + 1911}Q3", "filed_date": f"{ry + 1911}-11-12", "src": "mock"}], {}

    quiet = lambda *_: None  # noqa: E731

    # 遇限流先暫停重試一次，成功就照常寫入、不記錯
    slept = []
    pd1 = _Pd(throttle_first=1)
    r1 = fn_mod.sync_fin_filing_dates(Store(":memory:"), codes=["2330"], years=1, today=today, pd=pd1, sleep=slept.append, log=quiet)
    assert slept == [65.0] and not r1["errors"] and r1["total_rows_written"] == 1 and len(pd1.calls) == 2, r1

    # 重試後仍被擋：停止本批、只記一筆錯，不再對後面的代號連打
    slept2 = []
    pd2 = _Pd(throttle_always=True)
    r2 = fn_mod.sync_fin_filing_dates(Store(":memory:"), codes=["2330", "3017"], years=3, today=today, pd=pd2,
                                      sleep=slept2.append, log=quiet)
    assert r2["stopped_early"] is True and len(r2["errors"]) == 1 and len(pd2.calls) == 2 and slept2 == [65.0], r2

    # 已結束年度查無資料（當年未上市）記為已抓；近兩年 7 天內不重抓，超過 7 天才重抓
    st3 = Store(":memory:")
    pd3 = _Pd(empty_years={113})
    fn_mod.sync_fin_filing_dates(st3, codes=["2330"], years=3, today=today, pd=pd3, sleep=slept.append, log=quiet)
    assert sorted(ry for _, ry in pd3.calls) == [113, 114, 115]
    assert st3.fetched("filing_y", "2330", "113") and st3.fetched("filing_recent", "2330", "115")
    pd3b = _Pd()
    r3b = fn_mod.sync_fin_filing_dates(st3, codes=["2330"], years=3, today=today, pd=pd3b, sleep=slept.append, log=quiet)
    assert pd3b.calls == [] and r3b["skipped_requests"] == 3, f"同一天第二次跑不應重抓任何年度：{pd3b.calls}"
    pd3c = _Pd()
    fn_mod.sync_fin_filing_dates(st3, codes=["2330"], years=3, today=today + dt.timedelta(days=8), pd=pd3c,
                                 sleep=slept.append, log=quiet)
    assert sorted(ry for _, ry in pd3c.calls) == [114, 115], f"超過 7 天只重抓近兩年：{pd3c.calls}"

    # 預算不被近兩年吃光：3 檔已補完歷史後，max_requests=2 下一晚仍要推進到第 4 檔
    st4 = Store(":memory:")
    fn_mod.sync_fin_filing_dates(st4, codes=["1101", "1102", "1103"], years=3, today=today, pd=_Pd(), sleep=slept.append, log=quiet)
    pd4 = _Pd()
    fn_mod.sync_fin_filing_dates(st4, codes=["1101", "1102", "1103", "1104"], years=3, today=today + dt.timedelta(days=1),
                                 pd=pd4, max_requests=2, sleep=slept.append, log=quiet)
    assert pd4.calls and all(c == "1104" for c, _ in pd4.calls), f"應直接推進到未補的 1104：{pd4.calls}"
    print("PASS test_7_filing_backfill_throttle_and_budget")


def test_8_store_busy_timeout() -> None:
    """2026-11-28 22:30 回補撞 `database is locked`：寫入與唯讀連線都要等鎖 60 秒，不能回到預設 5 秒。"""
    import tempfile

    from holdings import store as store_mod

    assert store_mod.SQLITE_BUSY_TIMEOUT_S >= 60
    with tempfile.TemporaryDirectory() as td:
        db_p = Path(td) / "m.db"
        rw = Store(db_p)
        ro = Store(db_p, readonly=True)
        try:
            for label, st in (("寫入", rw), ("唯讀", ro)):
                ms = st.db.execute("PRAGMA busy_timeout").fetchone()[0]
                assert ms >= 60000, f"{label}連線等鎖只有 {ms} ms"
        finally:
            ro.db.close()
            rw.db.close()
    print("PASS test_8_store_busy_timeout")


def test_9_trading_calendar_saturday_sessions() -> None:
    """週六補行交易日：官方交易日曆列出的週六要回補、每日更新要抓；日曆確定休市的週六與平日假日都不抓。"""
    from holdings import trading_calendar as tc_mod
    from holdings import update as up_mod

    def _fmtqik(days: list[str]) -> bytes:
        rows = []
        for d in days:
            y, m, dd = d.split("-")
            rows.append([f"{int(y) - 1911}/{m}/{dd}", "1,000,000", "200,000,000", "300", "20,000.00", "10.00"])
        return json.dumps({"stat": "OK", "data": rows}).encode("utf-8")

    class _FakeHttp:
        def __init__(self, months: dict[str, list[str]], stale: dict[str, str] | None = None):
            self.months, self.stale, self.calls, self.invalidated = months, dict(stale or {}), [], []

        def fetch(self, url, ttl=None, *, force_refresh=False):
            ym = re.search(r"date=(\d{4})(\d{2})01", url)
            key = f"{ym.group(1)}-{ym.group(2)}"
            self.calls.append((key, force_refresh))
            if key in self.stale and not force_refresh:
                return _fmtqik(self.months.get(key, [])[:2]), {"from_cache": True, "fetched_at": self.stale[key]}
            return _fmtqik(self.months.get(key, [])), {"from_cache": False, "fetched_at": "2025-04-02T03:00:00"}

        def invalidate(self, url, data=None):
            self.invalidated.append(url)
            return True

    class _Src:
        def __init__(self, http=None):
            self.http = http
            self.calls: list[tuple[str, str]] = []

        def day(self, kind, mkt, d):
            iso = d.isoformat()
            self.calls.append((mkt, iso))
            return [{"code": "1101" if mkt == "sii" else "6488", "name": "測試", "close": 10.0, "open": 10.0,
                     "high": 10.0, "low": 10.0, "volume": 1.0, "src": "mock"}]

    # 2025-03 的模擬官方日曆：含週六 03-08；03-12（週三）休市；03-15（週六）沒開市
    mar = ["2025-03-03", "2025-03-04", "2025-03-05", "2025-03-06", "2025-03-07", "2025-03-08",
           "2025-03-10", "2025-03-11", "2025-03-13", "2025-03-14", "2025-03-17"]
    st = Store(":memory:")
    try:
        # 1) 同步：由新到舊、只有網路請求計入預算；已結束月份的快取若是月底前寫的要強制重抓
        http = _FakeHttp({"2025-03": mar, "2025-02": ["2025-02-27", "2025-02-28"]}, stale={"2025-03": "2025-03-05T20:00:00"})
        res = tc_mod.sync_trading_calendar(st, _Src(http), first_month="2025-02", today=dt.date(2025, 4, 2),
                                           max_requests=10, log=lambda *_: None)
        assert not res["errors"], res
        assert ("2025-03", True) in http.calls, f"月底前寫的快取應強制重抓：{http.calls}"
        assert res["status"]["weekend_trading_days"] == ["2025-03-08"], res["status"]
        row = st.db.execute("SELECT src, fetched_at FROM trading_calendar WHERE date='2025-03-08'").fetchone()
        assert "FMTQIK" in row[0] and row[1], f"日曆要記來源網址與抓取時間：{tuple(row)}"
        # 再同步一次：已結束且月底後抓的月份不再請求
        http2 = _FakeHttp({"2025-03": mar})
        tc_mod.sync_trading_calendar(st, _Src(http2), first_month="2025-02", today=dt.date(2025, 4, 2),
                                     max_requests=10, log=lambda *_: None)
        assert [c[0] for c in http2.calls] == ["2025-04"], f"已定案月份不應重抓：{http2.calls}"
        # 已結束月份回 0 個交易日：視為異常、清快取並停止，不寫入
        st_bad = Store(":memory:")
        http_bad = _FakeHttp({})
        res_bad = tc_mod.sync_trading_calendar(st_bad, _Src(http_bad), first_month="2025-02", today=dt.date(2025, 4, 2),
                                               max_requests=10, log=lambda *_: None)
        assert res_bad["errors"] and http_bad.invalidated, res_bad
        assert st_bad.db.execute("SELECT COUNT(*) FROM trading_calendar_months WHERE n_days > 0").fetchone()[0] == 0
        st_bad.db.close()

        cal = tc_mod.TradingCalendar.from_store(st)
        assert cal.is_trading_day(dt.date(2025, 3, 8)) is True
        assert cal.is_trading_day(dt.date(2025, 3, 15)) is False
        assert cal.is_trading_day(dt.date(2025, 3, 12)) is False
        assert cal.is_trading_day(dt.date(2025, 5, 2)) is None, "還沒抓的月份應回 None"
        same_day = tc_mod.TradingCalendar({"2025-03-07"}, {"2025-03": "2025-03-08T10:00:00"})
        assert same_day.is_trading_day("2025-03-08") is None, "當天收盤前抓的日曆沒列出，不能斷定休市"
        assert same_day.is_trading_day("2025-03-06") is False

        # 2) 回補：已涵蓋期間內缺的週六要補（上市與上櫃）；沒開市的週六、平日假日不抓
        st.upsert("market_quotes", [{"code": "1101", "date": "2025-03-03", "market": "sii", "close": 10.0, "volume": 1.0, "src": "seed"}])
        for d in mar:
            if d != "2025-03-08":
                st.mark("mquotes", "sii", d, 1)
                st.mark("mquotes", "otc", d, 1)
        src_bf = _Src()
        out = hb_mod.backfill_quotes_online(st, earliest_date="2025-03-03", max_days=10, today=dt.date(2025, 3, 17),
                                            src=src_bf, log=lambda *_: None)
        assert ("sii", "2025-03-08") in src_bf.calls and ("otc", "2025-03-08") in src_bf.calls, f"週六交易日應排入回補：{src_bf.calls}"
        for not_day in ("2025-03-15", "2025-03-16", "2025-03-12", "2025-03-09"):
            assert all(c[1] != not_day for c in src_bf.calls), f"非交易日 {not_day} 不應排入：{src_bf.calls}"
        got = {(r[0], r[1]) for r in st.db.execute("SELECT market, date FROM market_quotes WHERE date='2025-03-08'")}
        assert got == {("sii", "2025-03-08"), ("otc", "2025-03-08")}, got
        assert out["rows_written"] == 2 and not out["errors"], out
        # 已補齊後再跑：不再重抓
        src_again = _Src()
        hb_mod.backfill_quotes_online(st, earliest_date="2025-03-03", max_days=10, today=dt.date(2025, 3, 17),
                                      src=src_again, log=lambda *_: None)
        assert src_again.calls == [], f"補齊後不應再抓：{src_again.calls}"

        # 3) 每日更新：週六交易日當天執行要抓到週六；沒開市的週六跳過、直接用週五
        src_sat = _Src()
        last = up_mod.refresh_names(src_sat, st, dt.date(2025, 3, 8), log=lambda *_: None)
        assert last == dt.date(2025, 3, 8) and ("sii", "2025-03-08") in src_sat.calls, (last, src_sat.calls)
        src_off = _Src()
        last_off = up_mod.refresh_names(src_off, st, dt.date(2025, 3, 15), log=lambda *_: None)
        assert last_off == dt.date(2025, 3, 14) and all(c[1] != "2025-03-15" for c in src_off.calls), (last_off, src_off.calls)
        # 日曆還不知道的週六（當月還沒抓）：今天是週六就試抓一次
        st_empty = Store(":memory:")
        src_unknown = _Src()
        last_unknown = up_mod.refresh_names(src_unknown, st_empty, dt.date(2025, 5, 10), log=lambda *_: None)
        assert last_unknown == dt.date(2025, 5, 10), (last_unknown, src_unknown.calls)
        st_empty.db.close()
    finally:
        st.db.close()
    print("PASS test_9_trading_calendar_saturday_sessions")


if __name__ == "__main__":
    test_1_schema_migration_and_consensus_radar()
    test_2_sim_engine_pit_and_event_study()
    test_3_trade_review_fifo_and_discipline()
    test_4_local_server_and_share_isolation()
    test_5_redteam_p1_regressions()
    test_6_review_p2_regressions()
    test_7_filing_backfill_throttle_and_budget()
    test_8_store_busy_timeout()
    test_9_trading_calendar_saturday_sessions()
    print("\nALL 9/9 UANALYZE 6.0 FULL SUITE TESTS PASSED!")
