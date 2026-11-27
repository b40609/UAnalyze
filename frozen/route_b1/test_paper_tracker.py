"""路線 B1 前向紙上模擬追蹤器離線單元測試（零網路，驗證處置股濾網、StrictLU 漲跌停防呆、帳本守恆與合規紅線）。"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pandas as pd

WORK = Path(__file__).resolve().parent
ROOT = next((p for p in (WORK, *WORK.parents) if (p / "uanalyze-mcp" / "holdings").is_dir()), WORK.parents[2])
sys.path.insert(0, str(WORK))
sys.path.insert(0, str(ROOT / "uanalyze-mcp"))

from holdings.debate import BANNED_PHRASES
import paper_tracker as PT

LATEX_RE = re.compile(r"\$\$|\\frac\{|\\times\b|\\approx\b|\\geq\b|\\leq\b")


def _synthetic_panel(n: int = 40) -> pd.DataFrame:
    rows = []
    for i in range(1, n + 1):
        code = f"{2000 + i}"
        rows.append({
            "code": code,
            "name": f"測試股{i}",
            "close_sig": 50.0 + i,
            "money_sig": 2e7,
            "adv_est": 8e7,
            "yoy_3m": 5.0 + i,
            "yoy_1m": 3.0 + i,
            "yoy_3m_accel": float(i),
            "rev_sue": 0.1 * i,
            "rev_ratio_12m": 0.90 + 0.005 * i,
            "insti_lots_1m": 100.0 * i,
            "trust_lots_1m": 20.0 * i,
            "insti_flow_1m": 0.01 * i,
            "insti_flow_3m": 0.01 * i,
            "trust_flow_1m": 0.005 * i,
            "insti_streak_3m": 3.0,
            "mom_3m": 0.02 * i,
            "mom_6m": 0.03 * i,
        })
    return pd.DataFrame(rows)


def test_disposal_parsers_and_filter():
    twse_raw = json.dumps({
        "data": [["1", "115/11/01", "2040", "測試股40", "3", "原因", "115/11/05～115/11/18", "每5分鐘撮合一次"]]
    }).encode("utf-8")
    tpex_raw = json.dumps({
        "tables": [{"data": [["1", "115/11/02", "2039", "測試股39", "原因", "115/11/08~115/11/20", "10", "每20分鐘撮合"]]}]
    }).encode("utf-8")
    r1 = PT.parse_twse_disposal(twse_raw)
    r2 = PT.parse_tpex_disposal(tpex_raw)
    assert r1 == [{"mkt": "sii", "code": "2040", "start": "2026-11-05", "end": "2026-11-18", "measure": "每5分鐘撮合一次"}]
    assert r2 == [{"mkt": "otc", "code": "2039", "start": "2026-11-08", "end": "2026-11-20", "measure": "每20分鐘撮合"}]

    # 2040（非既有持股）本應是第 1 名，但在處置期間必須被嚴格禁止新買並列入 disposal_blocked_high_candidates；
    # 2039（既有持股）雖進處置期，但排名第 2 <= K_out(35)，應保留續留並標註 in_disposal_hold_warning（不強制在分盤期砍出）；
    # 2001（既有持股）排名第 40 > K_out(35) 且進入處置期，應列入 planned_exits 並附處置分盤提醒。
    r3 = [{"mkt": "sii", "code": "2001", "start": "2026-11-05", "end": "2026-11-18", "measure": "每5分鐘撮合"}]
    dmap = PT.active_disposal_map(r1 + r2 + r3, ["2026-11-10", "2026-11-11"])
    df = _synthetic_panel(40)
    sig = PT.score_s5c_period(df, dmap, held_codes=["2039", "2001"])
    tgt_codes = [x["code"] for x in sig["target_portfolio"]]
    assert "2040" not in tgt_codes, "非既有持股的處置股禁止新買"
    assert "2039" in tgt_codes, "既有持股排名 <= 35 不因進處置期被強制砍出"
    row_2039 = next(x for x in sig["target_portfolio"] if x["code"] == "2039")
    assert row_2039["role"] == "KEEP" and row_2039["in_disposal_hold_warning"] is True
    assert len(tgt_codes) == 15
    blocked_codes = {x["code"] for x in sig["disposal_blocked_high_candidates"]}
    assert "2040" in blocked_codes and "2039" not in blocked_codes
    assert any(x["code"] == "2001" and x["in_disposal"] and "處置" in x["reason"] for x in sig["planned_exits"])
    assert sig["funnel"][0]["remain"] == 40 and sig["funnel"][6]["dropped"] == 3
    print("[PASS] 1. 官方處置股解析、禁新買排除、既有持股緩衝保留與分盤警示、漏斗透明帳本正確")


def test_strict_limit_up_and_ledger_conservation():
    df = _synthetic_panel(40)
    sig = PT.score_s5c_period(df, {}, held_codes=[])
    sig["rev_ym"] = "2026-11"
    sig["sig_date"] = "2026-12-10"

    # 讓第 1 名（2040）在 T_exec 收盤漲停鎖死，驗證自動跳過並由備取池遞補
    top1 = sig["target_portfolio"][0]["code"]
    reserve1 = sig["reserve_pool"][0]["code"]
    sig_quotes = {r.code: float(r.close_sig) for r in df.itertuples(index=False)}
    exec_quotes = {}
    for code, px in sig_quotes.items():
        if code == top1:
            exec_quotes[code] = {"open": px * 1.08, "high": px * 1.10, "low": px * 1.07, "close": px * 1.10}
        else:
            exec_quotes[code] = {"open": px, "high": px * 1.02, "low": px * 0.99, "close": px * 1.01}

    ledger = {
        "mode": "PAPER_MOCK_ONLY",
        "spec_id": PT.FROZEN_SPEC["strategy_id"],
        "spec_sha256": PT.spec_fingerprint(),
        "initial_cash_ntd": 1_000_000.0,
        "cash_ntd": 1_000_000.0,
        "last_nav_ntd": 1_000_000.0,
        "last_exec_date": None,
        "positions": {},
        "pending_signal": sig,
        "history": [],
    }
    led2 = PT.settle_paper_rebalance(ledger, sig, exec_quotes, sig_quotes, {}, {}, "2026-12-11", bm_0050_ret=0.01)
    h = led2["history"][-1]
    assert top1 in h["lock_up_skipped"] and top1 not in led2["positions"]
    assert reserve1 in led2["positions"] and len(led2["positions"]) == 15
    assert led2["cash_ntd"] >= 0.0
    assert abs(led2["last_nav_ntd"] - (1_000_000.0 - h["total_fee_ntd"])) < 5.0

    # 下一期讓其中一檔持股鎖跌停且不在目標名單內，驗證強制續抱
    held_drop = sorted(led2["positions"].keys())[0]
    sig2 = dict(sig)
    sig2["rev_ym"] = "2026-12"
    sig2["sig_date"] = "2027-01-11"
    sig2["target_portfolio"] = [x for x in sig["target_portfolio"] if x["code"] != held_drop][:15]
    exec_quotes2 = {k: dict(v) for k, v in exec_quotes.items()}
    p0 = sig_quotes[held_drop]
    exec_quotes2[held_drop] = {"open": p0 * 0.92, "high": p0 * 0.93, "low": p0 * 0.90, "close": p0 * 0.90}
    led3 = PT.settle_paper_rebalance(led2, sig2, exec_quotes2, sig_quotes, {}, {}, "2027-01-12", bm_0050_ret=0.02)
    h2 = led3["history"][-1]
    assert held_drop in h2["locked_dn_kept"] and held_drop in led3["positions"]
    assert led3["cash_ntd"] >= 0.0
    print("[PASS] 2. T+1 收盤漲停跳過遞補、跌停強制續抱、情境 B 不對稱稅費與現金守恆通過")


def test_kill_switch_and_compliance():
    led = {
        "history": [
            {"rev_ym": "2026-11", "period_ret_pct": -6.0, "bm_0050_ret_pct": 2.0, "lock_up_skipped": ["A", "B"], "trades": [{"side": "BUY"}]},
            {"rev_ym": "2026-12", "period_ret_pct": -5.0, "bm_0050_ret_pct": 3.0, "lock_up_skipped": ["C"], "trades": [{"side": "BUY"}]},
            {"rev_ym": "2027-01", "period_ret_pct": -4.0, "bm_0050_ret_pct": 2.0, "lock_up_skipped": [], "trades": [{"side": "BUY"}]},
        ]
    }
    ks = PT.evaluate_kill_switch(led)
    assert ks["forward_periods_completed"] == 3 and ks["triggered"] is True and len(ks["triggers"]) >= 2

    # 檢查腳本內建文案無買賣喊單禁語與 LaTeX
    text = PT.DISCLAIMER + "\n" + "\n".join(ks["triggers"])
    for w in BANNED_PHRASES:
        assert w not in text, f"觸犯禁語：{w}"
    assert LATEX_RE.search(text) is None
    print("[PASS] 3. 證偽紅線自動偵測與投顧法合規／無 LaTeX 檢查通過")


def _ledger_with(positions: dict, cash: float) -> dict:
    nav = cash + sum(p["last_value_ntd"] for p in positions.values())
    return {
        "mode": "PAPER_MOCK_ONLY", "spec_id": PT.FROZEN_SPEC["strategy_id"], "spec_sha256": PT.spec_fingerprint(),
        "initial_cash_ntd": nav, "cash_ntd": cash, "last_nav_ntd": nav, "last_exec_date": "2026-12-11",
        "positions": positions, "pending_signal": None, "history": [],
    }


def test_no_quote_holding_stays_in_ledger():
    """A-07：T+1 沒有報價（停牌／下市）的持股不得從帳本消失，也不得讓結算當掉；淨值要守恆。"""
    targets = [{"code": f"{2001 + i}"} for i in range(15)]
    sig = {"rev_ym": "2026-12", "sig_date": "2027-01-11", "target_portfolio": targets, "reserve_pool": []}
    sig_quotes = {t["code"]: 100.0 for t in targets}
    exec_quotes = {t["code"]: {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0} for t in targets}

    # 情境 1：不在新名單、沒有報價、部位比目標權重大（原本走賣出分支直接 continue，部位蒸發）
    big = {"9991": {"shares": 3000.0, "last_close": 100.0, "last_value_ntd": 300_000.0}}
    led = PT.settle_paper_rebalance(_ledger_with(big, 700_000.0), sig, exec_quotes, sig_quotes, {}, {}, "2027-01-12")
    h = led["history"][-1]
    assert "9991" in led["positions"], "沒有報價的持股從帳本消失了"
    assert led["positions"]["9991"]["last_value_ntd"] == 300_000.0
    assert h["no_quote_carried"] == ["9991"]
    assert abs(h["nav_after_ntd"] - (h["nav_before_ntd"] - h["total_fee_ntd"])) < 5.0, "淨值沒有守恆（部位價值憑空消失）"

    # 情境 2：同樣沒有報價，但部位比目標權重小（原本走買進分支，exec_quotes[c] 直接 KeyError）
    small = {"9992": {"shares": 100.0, "last_close": 100.0, "last_value_ntd": 10_000.0}}
    led2 = PT.settle_paper_rebalance(_ledger_with(small, 990_000.0), sig, exec_quotes, sig_quotes, {}, {}, "2027-01-12")
    h2 = led2["history"][-1]
    assert "9992" in led2["positions"] and led2["positions"]["9992"]["last_value_ntd"] == 10_000.0
    assert h2["no_quote_carried"] == ["9992"]
    assert led2["cash_ntd"] >= 0.0
    assert abs(h2["nav_after_ntd"] - (h2["nav_before_ntd"] - h2["total_fee_ntd"])) < 5.0
    print("[PASS] 4. 沒有報價的持股留在帳本、淨值守恆、結算不當掉")


def test_code_fingerprint_tracks_code_content(tmp_dir: Path | None = None):
    """A-06：指紋要涵蓋程式內容，改了計分或結算程式必須看得出來；換行差異不算變動。"""
    import tempfile

    fp = PT.code_fingerprint()
    assert set(fp["files"]) == set(PT.FROZEN_CODE_FILES) and all(fp["files"].values()), "凍結檔案缺漏"
    assert fp["combined"] == PT.code_fingerprint()["combined"]
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        for name in PT.FROZEN_CODE_FILES:
            (base / name).write_bytes((WORK / name).read_bytes())
        same = PT.code_fingerprint(base)
        assert same["combined"] == fp["combined"]
        p = base / "b1_monthly_lab.py"
        p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        assert PT.code_fingerprint(base)["combined"] == fp["combined"], "只有換行不同不應視為程式變動"
        p.write_bytes(p.read_bytes() + b"\n# tweak\n")
        changed = PT.code_fingerprint(base)
        assert changed["combined"] != fp["combined"], "改了程式內容指紋卻沒變"
    assert PT.spec_fingerprint() == "edb22f0e49238925", "參數指紋不得因這次修補而改變"

    led = {"history": [], "code_sha256": "0" * 16, "code_files_sha256": {}}
    chg = PT.note_code_fingerprint(led, when="2026-11-27T00:00:00")
    assert chg and chg["to"] == fp["combined"] and led["code_changes"] == [chg]
    assert PT.note_code_fingerprint(led) is None and len(led["code_changes"]) == 1
    print("[PASS] 5. 程式內容指紋涵蓋四支凍結檔、變動會記入帳本")


def _flat_market(n: int = 15) -> tuple[dict, dict, dict]:
    targets = [{"code": f"{2001 + i}"} for i in range(n)]
    sig = {"rev_ym": "2026-12", "sig_date": "2027-01-11", "target_portfolio": targets, "reserve_pool": []}
    sig_quotes = {t["code"]: 100.0 for t in targets}
    exec_quotes = {t["code"]: {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0} for t in targets}
    return sig, sig_quotes, exec_quotes


def test_no_quote_holding_is_isolated_not_a_limit_down():
    """審查 F-06 缺陷 1：沒有報價的既有持股不是「跌停鎖死」，不得佔 15 席、不得扭曲買單縮放，且一律要記入 no_quote_carried。"""
    sig, sig_quotes, exec_quotes = _flat_market()

    # (a) 不在新名單、沒有報價：不算跌停續抱，也不佔席位，15 檔目標照樣買滿
    big = {"9991": {"shares": 3000.0, "last_close": 100.0, "last_value_ntd": 300_000.0}}
    led = PT.settle_paper_rebalance(_ledger_with(big, 700_000.0), sig, exec_quotes, sig_quotes, {}, {}, "2027-01-12")
    h = led["history"][-1]
    assert "9991" not in h["locked_dn_kept"], "沒有報價被當成跌停鎖死"
    assert h["no_quote_carried"] == ["9991"]
    assert len(led["positions"]) == 16, f"沒有報價的持股佔掉了目標席位：{sorted(led['positions'])}"

    # (b) 部位市值剛好等於目標權重：原本走「不動」分支，沒有記入 no_quote_carried
    even = {"9994": {"shares": 1000.0, "last_close": 100.0, "last_value_ntd": 1_000_000.0 / 15}}
    led_b = PT.settle_paper_rebalance(_ledger_with(even, 1_000_000.0 - 1_000_000.0 / 15), sig, exec_quotes, sig_quotes, {}, {}, "2027-01-12")
    assert led_b["history"][-1]["no_quote_carried"] == ["9994"], "沒有報價的持股漏記"
    assert led_b["positions"]["9994"]["shares"] == 1000.0, "沒有報價時不得改寫股數"

    # (c) 部位比目標權重小：原本把買不到的加碼金額算進買單總額，其他買單被多縮一截，留下一大筆沒用掉的現金
    small = {"9992": {"shares": 100.0, "last_close": 100.0, "last_value_ntd": 10_000.0}}
    led_c = PT.settle_paper_rebalance(_ledger_with(small, 990_000.0), sig, exec_quotes, sig_quotes, {}, {}, "2027-01-12")
    h_c = led_c["history"][-1]
    assert h_c["no_quote_carried"] == ["9992"] and len(led_c["positions"]) == 16
    assert led_c["cash_ntd"] < 1_000.0, f"買單縮放被買不到的部位扭曲，剩下現金 {led_c['cash_ntd']}"
    assert abs(h_c["nav_after_ntd"] - (h_c["nav_before_ntd"] - h_c["total_fee_ntd"])) < 5.0
    print("[PASS] 6. 沒有報價的持股獨立隔離：不算跌停、不佔席位、不扭曲買單、一律留下紀錄")


def test_in_target_holding_without_quote_is_not_a_lock_up_skip():
    """審查 F-06 缺陷 3：在榜的既有持股 T+1 停牌，不是「漲停買不到」，不得計入 lock_up_skipped（會灌水漲停漏單率紅線）。"""
    sig, sig_quotes, exec_quotes = _flat_market()
    held = sig["target_portfolio"][0]["code"]
    del exec_quotes[held]
    pos = {held: {"shares": 500.0, "last_close": 100.0, "last_value_ntd": 50_000.0}}
    led = PT.settle_paper_rebalance(_ledger_with(pos, 950_000.0), sig, exec_quotes, sig_quotes, {}, {}, "2027-01-12")
    h = led["history"][-1]
    assert held not in h["lock_up_skipped"], "停牌的既有持股被算成漲停跳過"
    assert h["no_quote_carried"] == [held]
    assert led["positions"][held]["last_value_ntd"] == 50_000.0
    print("[PASS] 7. 在榜持股 T+1 停牌不計入漲停跳過")


def test_adjustment_during_suspension_is_applied_on_resume():
    """審查 F-06 缺陷 2：停牌期間發生減資（還原係數 0.5），復牌那一期要把係數補乘回去，不能憑空多出一倍市值。"""
    sig, sig_quotes, exec_quotes = _flat_market()
    pos = {"9993": {"shares": 1000.0, "last_close": 100.0, "last_value_ntd": 100_000.0}}
    # 第 1 期：9993 停牌沒有報價，期間減資 50%（股數減半、價格加倍）
    led1 = PT.settle_paper_rebalance(_ledger_with(pos, 900_000.0), sig, exec_quotes, sig_quotes, {}, {"9993": 0.5}, "2027-01-12")
    h1 = led1["history"][-1]
    assert h1["no_quote_carried"] == ["9993"]
    # 第 2 期：復牌，收盤 200（減資後），這一期本身沒有新的還原事件；其他股票價格不變
    sig2 = dict(sig, rev_ym="2027-01", sig_date="2027-02-10")
    exec2 = {k: dict(v) for k, v in exec_quotes.items()}
    exec2["9993"] = {"open": 200.0, "high": 201.0, "low": 199.0, "close": 200.0}
    sq2 = dict(sig_quotes)
    sq2["9993"] = 200.0
    led2 = PT.settle_paper_rebalance(led1, sig2, exec2, sq2, {}, dict.fromkeys(led1["positions"], 1.0), "2027-02-11")
    h2 = led2["history"][-1]
    assert abs(h2["nav_before_ntd"] - h1["nav_after_ntd"]) < 1.0, (
        f"停牌期間的減資係數沒有補乘：復牌前淨值 {h1['nav_after_ntd']}，復牌後期初淨值 {h2['nav_before_ntd']}"
    )
    assert "pending_adj_factor" not in (led2["positions"].get("9993") or {}), "係數補乘後要清掉"
    print("[PASS] 8. 停牌期間的還原係數在復牌時補乘")


def _fill_month(con, rev_ym: str, dates: list[str], *, rev: int, insti: dict[str, int], quotes: dict[str, int]) -> None:
    con.executemany(
        "INSERT OR REPLACE INTO monthly_rev VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [(f"{1000 + i}", rev_ym, 1.0, 1.0, 1.0, 0.0, 0.0, 1.0, 0.0, "", "sii", "t") for i in range(rev)],
    )
    base = {"sii": 1000, "otc": 5000}
    for mkt, n in insti.items():
        con.executemany(
            "INSERT OR REPLACE INTO monthly_insti VALUES (?,?,?,?,?,?,?,?)",
            [(f"{base[mkt] + i}", rev_ym, mkt, 0.0, 0.0, 0.0, 0.0, "t") for i in range(n)],
        )
    for d in dates:
        for mkt, n in quotes.items():
            con.executemany(
                "INSERT OR REPLACE INTO daily_quotes VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [(f"{base[mkt] + i}", d, mkt, "n", 10.0, 10.0, 10.0, 10.0, 1.0, 1.0, "t") for i in range(n)],
            )
    con.commit()


def test_incomplete_month_is_rejected():
    """審查 F-01（P0）：月營收／法人／行情抓不齊時，sync-month 不得回 0，signal 不得把殘缺母體算出的名單寫進帳本。"""
    import sqlite3
    import tempfile
    from unittest import mock

    from fetch_b1_data import init_db

    m = PT.COMPLETENESS_MIN
    full = {"rev": m["monthly_rev"], "insti": dict(m["monthly_insti"]), "quotes": dict(m["daily_quotes"])}
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "b1.db"
        con = sqlite3.connect(str(db))
        init_db(con)
        _fill_month(con, "2026-11", ["2026-12-10"], **full)
        assert PT.check_month_completeness(con, "2026-11", ["2026-12-10"]) == []
        # 上櫃月營收整批沒抓到（只剩上市約一半）、上櫃行情缺、法人月報缺
        _fill_month(con, "2026-12", ["2027-01-11"], rev=m["monthly_rev"] // 2,
                    insti={"sii": m["monthly_insti"]["sii"], "otc": 0},
                    quotes={"sii": m["daily_quotes"]["sii"], "otc": 3})
        probs = PT.check_month_completeness(con, "2026-12", ["2027-01-11"])
        assert len(probs) == 3 and any("月營收" in p for p in probs) and any("法人" in p for p in probs) and any("收盤" in p for p in probs), probs
        con.close()

        # sync-month：MOPS 四個表全部連不上，其餘來源回空表 → 必須回報不完整，指令回非 0
        class _Http:
            def fetch(self, url, ttl=0):
                raise OSError("connection reset")

        class _Src:
            today = __import__("datetime").date(2027, 2, 11)

            def __init__(self, http=None, **_kw):
                pass

            def _get(self, url, d=None, **_kw):
                return b'{"stat": "NO DATA", "tables": []}', {}

        db2 = Path(td) / "b1_sync.db"
        with mock.patch.object(PT, "DB_PATH", db2), mock.patch.object(PT, "fetch_official_disposals", lambda *a, **k: []), \
                mock.patch("public_data.PublicHttp", _Http), mock.patch("holdings.sources.MarketSource", _Src):
            res = PT.sync_month_to_b1_db("2027-01", "2027-02-10")
            assert res["ok"] is False and res["rev_rows"] == 0 and len(res["problems"]) >= 3, res
            rc = PT.main(["--ledger", str(Path(td) / "led.json"), "sync-month", "--rev-ym", "2027-01", "--sig-date", "2027-02-10"])
            assert rc == 2, f"月營收全部抓不到，sync-month 卻回 {rc}"

        # signal：資料庫裡這一期是殘缺的 → 拒絕寫入待結算訊號
        cal = pd.DataFrame([{"rev_ym": "2026-12", "t_sig": "2027-01-11", "t_exec": "2027-01-12"}])
        lpath = Path(td) / "ledger.json"
        with mock.patch.object(PT, "DB_PATH", db), mock.patch.object(PT, "LEDGER_DIR", Path(td)), \
                mock.patch.object(PT, "load_panel_for_period", lambda ym=None: (_synthetic_panel(40), cal, "2026-12")), \
                mock.patch.object(PT, "load_disposal_records", list):
            rc = PT.main(["--ledger", str(lpath), "signal", "--rev-ym", "2026-12"])
            assert rc == 2, f"殘缺母體，signal 卻回 {rc}"
            assert json.loads(lpath.read_text(encoding="utf-8"))["pending_signal"] is None, "殘缺母體的名單被寫進帳本"
            assert not (Path(td) / "signal_2026-12.json").exists()
            # --dry-run 只顯示不寫帳本，照常可以看（但要有警告）
            assert PT.main(["--ledger", str(lpath), "signal", "--rev-ym", "2026-12", "--dry-run"]) == 0
    print("[PASS] 9. 資料抓不齊：sync-month 回非 0、signal 拒絕寫入帳本")


def test_deps_fingerprint_tracks_shared_modules_and_seeds():
    """審查 F-07 缺陷 3：共用模組（sources、public_data、paper_runner）與種子檔改了，帳本裡要看得出來。"""
    import tempfile

    fp = PT.deps_fingerprint()
    for key in ("uanalyze-mcp/holdings/sources.py", "uanalyze-mcp/public_data.py", "uanalyze-mcp/holdings/paper_runner.py"):
        assert fp["files"].get(key), f"相依檔沒有納入指紋：{key}"
    assert {"extra_splits.json", "disposal_2020_2026.csv"} <= set(fp["files"]), "種子檔沒有納入指紋"
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "seed.json"
        f.write_text("{}", encoding="utf-8")
        a = PT.deps_fingerprint({"seed.json": f})
        f.write_text('{"x": 1}', encoding="utf-8")
        b = PT.deps_fingerprint({"seed.json": f})
        assert a["combined"] != b["combined"]
    led = {"history": [], "deps_sha256": "0" * 16, "deps_files_sha256": {}}
    chg = PT.note_deps_fingerprint(led, when="2026-11-27T00:00:00")
    assert chg and chg["to"] == fp["combined"] and led["deps_changes"] == [chg] and led["deps_sha256"] == fp["combined"]
    assert PT.note_deps_fingerprint(led) is None
    assert PT.spec_fingerprint() == "edb22f0e49238925", "參數指紋不得因這次修補而改變"
    print("[PASS] 10. 共用模組與種子檔指紋記入帳本")


ALL_TESTS = (
    test_disposal_parsers_and_filter,
    test_strict_limit_up_and_ledger_conservation,
    test_kill_switch_and_compliance,
    test_no_quote_holding_stays_in_ledger,
    test_code_fingerprint_tracks_code_content,
    test_no_quote_holding_is_isolated_not_a_limit_down,
    test_in_target_holding_without_quote_is_not_a_lock_up_skip,
    test_adjustment_during_suspension_is_applied_on_resume,
    test_incomplete_month_is_rejected,
    test_deps_fingerprint_tracks_shared_modules_and_seeds,
)


def _main() -> int:
    failed = 0
    for fn in ALL_TESTS:
        try:
            fn()
        except Exception as e:  # noqa: BLE001  逐項列出失敗，不在第一個失敗就停
            failed += 1
            print(f"[FAIL] {fn.__name__}：{type(e).__name__}: {str(e)[:300]}")
    print(f"\n{len(ALL_TESTS) - failed}/{len(ALL_TESTS)} B1 PAPER TRACKER OFFLINE TESTS PASSED")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_main())
