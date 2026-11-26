"""路線 B1 前向紙上模擬追蹤器離線單元測試（零網路，驗證處置股濾網、StrictLU 漲跌停防呆、帳本守恆與合規紅線）。"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pandas as pd

WORK = Path(__file__).resolve().parent
ROOT = WORK.parents[2]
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


if __name__ == "__main__":
    test_disposal_parsers_and_filter()
    test_strict_limit_up_and_ledger_conservation()
    test_kill_switch_and_compliance()
    test_no_quote_holding_stays_in_ledger()
    test_code_fingerprint_tracks_code_content()
    print("\nALL 5/5 B1 PAPER TRACKER OFFLINE TESTS PASSED")
