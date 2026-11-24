"""UAnalyze 5.0 Stage 4 離線單元測試：Point-in-Time 因子實驗室、防前視隔離、除權息還原與合規守門。

完全離線（記憶體 SQLite :memory: 與 tmpdir），不發任何網路請求。
執行：python -X utf8 test_stage4_factor_lab.py
"""
from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from holdings.debate import BANNED_PHRASES, SYCOPHANCY_PHRASES
from holdings.factor_lab import (
    classify_pit_strategies,
    format_factor_lab_markdown,
    quarter_effective_start,
    quarter_statutory_deadline,
    resolve_first_trading_day,
    resolve_post_deadline_trading_day,
    run_factor_lab,
)
from holdings.fundamentals import compute_stock_fundamental_profile, recompute_standalone_quarters
from holdings.peers import _compute_share_shifts
from holdings.store import Store
from holdings.valuation import two_segment_valuation, what_if_dcf
from holdings.workbench import build_research_payload, build_research_workbench
import bridge


def _make_ytd_row(
    code: str,
    q: str,
    rev_ytd: float,
    gm_ratio: float,
    opex_ratio: float,
    non_op_ytd: float,
    eps_ytd: float,
    *,
    ta: float = 10000.0,
    ca: float = 5000.0,
    cl: float = 2000.0,
    ncl: float = 1000.0,
    eq: float = 7000.0,
    sc: float = 1000.0,
    nav: float = 40.0,
) -> dict:
    gross = round(rev_ytd * gm_ratio, 2)
    cogs = round(rev_ytd - gross, 2)
    opex = round(rev_ytd * opex_ratio, 2)
    op_inc = round(gross - opex, 2)
    pretax = round(op_inc + non_op_ytd, 2)
    net_p = round(pretax * 0.8, 2)
    return {
        "code": code,
        "date": q,
        "market": "sii",
        "sector_type": "general",
        "revenue_q": None, "cogs_q": None, "gross_q": None, "opex_q": None,
        "op_inc_q": None, "non_op_q": None, "pretax_q": None, "net_parent_q": None, "eps_q": None,
        "revenue_ytd": rev_ytd, "cogs_ytd": cogs, "gross_ytd": gross, "opex_ytd": opex,
        "op_inc_ytd": op_inc, "non_op_ytd": non_op_ytd, "pretax_ytd": pretax,
        "net_parent_ytd": net_p, "eps_ytd": eps_ytd,
        "current_assets": ca, "non_current_assets": ta - ca, "total_assets": ta,
        "current_liab": cl, "non_current_liab": ncl, "total_liab": cl + ncl,
        "share_capital": sc, "equity_parent": eq, "equity_total": eq, "nav_per_share": nav,
        "src": "test",
    }


def _seed_pit_store() -> Store:
    """建構 6 季（2024Q1～2025Q2）× 5 檔典型標的之離線記憶體資料庫，驗證所有策略與消融分組。"""
    st = Store(":memory:")
    st.upsert("names", [
        {"code": "2330", "market": "sii", "name": "乾淨護城河飛輪"},
        {"code": "9901", "market": "sii", "name": "業外灌水假高ROE"},
        {"code": "2408", "market": "sii", "name": "記憶體循環高峰低PE"},
        {"code": "9902", "market": "sii", "name": "F-Score低估值防禦"},
        {"code": "9903", "market": "sii", "name": "下市失聯樣本"},
    ])
    st.upsert("revenue", [
        {"code": "2330", "date": "2025-10", "revenue": 1000, "yoy": 30, "mom": 5, "cum_yoy": 28, "industry": "半導體業", "src": "test"},
        {"code": "9901", "date": "2025-10", "revenue": 500, "yoy": 2, "mom": 0, "cum_yoy": 1, "industry": "電子零組件業", "src": "test"},
        {"code": "2408", "date": "2025-10", "revenue": 800, "yoy": 40, "mom": 5, "cum_yoy": 35, "industry": "半導體業", "src": "test"},
        {"code": "9902", "date": "2025-10", "revenue": 600, "yoy": 6, "mom": 1, "cum_yoy": 5, "industry": "電機機械", "src": "test"},
        {"code": "9903", "date": "2025-10", "revenue": 400, "yoy": 0, "mom": 0, "cum_yoy": 0, "industry": "光電業", "src": "test"},
    ])

    fm_rows = []
    # 2024Q1 ~ 2024Q4（基期）與 2025Q1（YoY 擴張期）與 2025Q2（出場日對應季）
    # 1) 2330：高毛利 42%→46%，費用率 12%→9%（飛輪），純本業，TTM EPS ~ 12，ROE > 20%，ROIC > 15%
    for i, q in enumerate(("2024Q1", "2024Q2", "2024Q3", "2024Q4"), start=1):
        fm_rows.append(_make_ytd_row("2330", q, rev_ytd=2500.0 * i, gm_ratio=0.42, opex_ratio=0.12, non_op_ytd=10.0 * i, eps_ytd=3.0 * i, eq=8000.0, ta=11000.0, nav=50.0))
    fm_rows.append(_make_ytd_row("2330", "2025Q1", rev_ytd=3300.0, gm_ratio=0.46, opex_ratio=0.09, non_op_ytd=10.0, eps_ytd=4.5, eq=8500.0, ta=11500.0, nav=55.0))
    fm_rows.append(_make_ytd_row("2330", "2025Q2", rev_ytd=6800.0, gm_ratio=0.47, opex_ratio=0.09, non_op_ytd=20.0, eps_ytd=9.2, eq=9000.0, ta=12000.0, nav=58.0))

    # 2) 9901：業外灌水（本業營益極低，全靠業外撐出高 ROE 與低 PE），觸發 non_op_trap → 進 S1 & S6，不得進 S2
    for i, q in enumerate(("2024Q1", "2024Q2", "2024Q3", "2024Q4"), start=1):
        fm_rows.append(_make_ytd_row("9901", q, rev_ytd=1500.0 * i, gm_ratio=0.18, opex_ratio=0.15, non_op_ytd=500.0 * i, eps_ytd=2.5 * i, eq=6000.0, ta=10000.0, nav=35.0))
    fm_rows.append(_make_ytd_row("9901", "2025Q1", rev_ytd=1500.0, gm_ratio=0.18, opex_ratio=0.15, non_op_ytd=600.0, eps_ytd=3.0, eq=6200.0, ta=10200.0, nav=36.0))
    fm_rows.append(_make_ytd_row("9901", "2025Q2", rev_ytd=3000.0, gm_ratio=0.18, opex_ratio=0.15, non_op_ytd=1200.0, eps_ytd=6.0, eq=6400.0, ta=10400.0, nav=37.0))

    # 3) 2408（在 ontology 歸為記憶體 commodity_cyclical）：高 ROE > 25%、極低 PE = 6 倍、高資本支出負債比 62% → 觸發 cyclical_peak_warning → 進 S1 & S6，不得進 S2 與 S5
    for i, q in enumerate(("2024Q1", "2024Q2", "2024Q3", "2024Q4"), start=1):
        fm_rows.append(_make_ytd_row("2408", q, rev_ytd=3000.0 * i, gm_ratio=0.38, opex_ratio=0.10, non_op_ytd=0.0, eps_ytd=3.0 * i, ta=18000.0, ca=5000.0, cl=5200.0, ncl=6000.0, eq=6800.0, nav=45.0))
    fm_rows.append(_make_ytd_row("2408", "2025Q1", rev_ytd=3200.0, gm_ratio=0.40, opex_ratio=0.10, non_op_ytd=0.0, eps_ytd=3.5, ta=18400.0, ca=5000.0, cl=5400.0, ncl=6000.0, eq=7000.0, nav=46.0))
    fm_rows.append(_make_ytd_row("2408", "2025Q2", rev_ytd=6400.0, gm_ratio=0.40, opex_ratio=0.10, non_op_ytd=0.0, eps_ytd=7.0, ta=18800.0, ca=5000.0, cl=5600.0, ncl=6000.0, eq=7200.0, nav=47.0))

    # 4) 9902：體質全面改善（F-Score >= 6/7）、低負債 30%、高流動比 2.5、低 PB = 1.1 → 進 S5_fscore_quality
    for i, q in enumerate(("2024Q1", "2024Q2", "2024Q3", "2024Q4"), start=1):
        fm_rows.append(_make_ytd_row("9902", q, rev_ytd=2000.0 * i, gm_ratio=0.22, opex_ratio=0.14, non_op_ytd=0.0, eps_ytd=1.0 * i, ta=12000.0, ca=4800.0, cl=2400.0, ncl=1800.0, eq=7800.0, sc=1000.0, nav=50.0))
    fm_rows.append(_make_ytd_row("9902", "2025Q1", rev_ytd=2250.0, gm_ratio=0.26, opex_ratio=0.13, non_op_ytd=0.0, eps_ytd=1.4, ta=11800.0, ca=5500.0, cl=2000.0, ncl=1400.0, eq=8400.0, sc=1000.0, nav=52.0))
    fm_rows.append(_make_ytd_row("9902", "2025Q2", rev_ytd=4500.0, gm_ratio=0.26, opex_ratio=0.13, non_op_ytd=0.0, eps_ytd=2.8, ta=11800.0, ca=5600.0, cl=2000.0, ncl=1300.0, eq=8500.0, sc=1000.0, nav=53.0))

    # 5) 9903：2025Q1 進場有價，但 2025Q2 出場日已消失（高負債 65%，不進 S5，測試 missing_exit_count 誠實揭露）
    for i, q in enumerate(("2024Q1", "2024Q2", "2024Q3", "2024Q4"), start=1):
        fm_rows.append(_make_ytd_row("9903", q, rev_ytd=1000.0 * i, gm_ratio=0.20, opex_ratio=0.15, non_op_ytd=0.0, eps_ytd=0.5 * i, ta=10000.0, ca=3000.0, cl=4000.0, ncl=2500.0, eq=3500.0, nav=20.0))
    fm_rows.append(_make_ytd_row("9903", "2025Q1", rev_ytd=1050.0, gm_ratio=0.20, opex_ratio=0.15, non_op_ytd=0.0, eps_ytd=0.5, ta=10000.0, ca=3000.0, cl=4000.0, ncl=2500.0, eq=3500.0, nav=20.0))
    fm_rows.append(_make_ytd_row("9903", "2025Q2", rev_ytd=2100.0, gm_ratio=0.20, opex_ratio=0.15, non_op_ytd=0.0, eps_ytd=1.0, ta=10000.0, ca=3000.0, cl=4000.0, ncl=2500.0, eq=3500.0, nav=20.0))

    st.upsert("fin_market", fm_rows)
    recompute_standalone_quarters(st)

    # 官方交易日曆與法定公告日後首交易日收盤：
    # 2024Q4 → 2025-04-01；2025Q1 → 2025-05-16；2025Q2 → 2025-08-15
    st.upsert("taiex", [
        {"date": "2025-04-01", "open": 21000, "high": 21200, "low": 20900, "close": 21100, "src": "test"},
        {"date": "2025-05-16", "open": 21500, "high": 21600, "low": 21400, "close": 21550, "src": "test"},
        {"date": "2025-08-15", "open": 22000, "high": 22100, "low": 21900, "close": 22050, "src": "test"},
    ])
    st.upsert("factor_prices", [
        # 2025-04-01（2024Q4 進場）
        {"code": "2330", "date": "2025-04-01", "close": 180.0, "src": "test"},
        {"code": "9901", "date": "2025-04-01", "close": 100.0, "src": "test"},
        {"code": "2408", "date": "2025-04-01", "close": 72.0, "src": "test"},
        {"code": "9902", "date": "2025-04-01", "close": 55.0, "src": "test"},
        {"code": "9903", "date": "2025-04-01", "close": 25.0, "src": "test"},
        # 2025-05-16（2025Q1 進場 / 2024Q4 1Q 出場）
        {"code": "2330", "date": "2025-05-16", "close": 200.0, "src": "test"},  # PE ~ 14.8
        {"code": "9901", "date": "2025-05-16", "close": 100.0, "src": "test"},  # PE ~ 9.5
        {"code": "2408", "date": "2025-05-16", "close": 75.0, "src": "test"},   # PE ~ 6.0 → 循環高峰警訊
        {"code": "9902", "date": "2025-05-16", "close": 56.0, "src": "test"},   # PB ~ 1.08
        {"code": "9903", "date": "2025-05-16", "close": 26.0, "src": "test"},
        # 2025-08-15（2025Q1 1Q 出場 / 2024Q4 2Q 出場）
        # 2330 名目漲到 220，期間還除息 factor=1.10 → 還原價 242 → +21.0%！
        {"code": "2330", "date": "2025-08-15", "close": 220.0, "src": "test"},
        # 9901 業外退潮大跌至 70 → -30.0%（踩雷 <= -20%）
        {"code": "9901", "date": "2025-08-15", "close": 70.0, "src": "test"},
        # 2408 循環反轉大跌至 54 → -28.0%（踩雷 <= -20%）
        {"code": "2408", "date": "2025-08-15", "close": 54.0, "src": "test"},
        # 9902 穩健漲至 61.6 → +10.0%
        {"code": "9902", "date": "2025-08-15", "close": 61.6, "src": "test"},
        # 9903 故意缺席 2025-08-15（模擬下市）
    ])
    # 官方除權息事件：2330 在 2025-07-01 除息（factor = 1.10），另設一筆 2025-03-01（早於進場日，不應誤算）
    st.upsert("crash_adj", [
        {"code": "2330", "date": "2025-03-01", "kind": "exright", "pre_close": 190.0, "ref_price": 170.0, "factor": 1.1176, "src": "test"},
        {"code": "2330", "date": "2025-07-01", "kind": "exright", "pre_close": 220.0, "ref_price": 200.0, "factor": 1.10, "src": "test"},
    ])
    return st


def test_effective_dates():
    assert quarter_effective_start("2024Q4") == dt.date(2025, 4, 1)
    assert quarter_effective_start("2025Q1") == dt.date(2025, 5, 16)
    assert quarter_effective_start("2025Q2") == dt.date(2025, 8, 15)
    assert quarter_effective_start("2025Q3") == dt.date(2025, 11, 15)
    assert resolve_first_trading_day(dt.date(2025, 11, 15), ["2025-11-14", "2025-11-17", "2025-11-18"]) == "2025-11-17"
    assert resolve_first_trading_day(dt.date(2025, 11, 15), ["2025-11-14"]) is None
    print("[PASS] 1. 法定財報公告生效日與首個交易日對齊正確")


def test_zero_lookahead_isolation():
    """核心防前視偏差測試：竄改未來一季（2025Q2）暴衝財報與最新 per 表，2025Q1 進場期結果必須 100% 不變。"""
    st = _seed_pit_store()
    res_before = run_factor_lab(st, horizons=(1, 2), min_market_coverage=3)
    assert res_before["ready"] is True

    # 取得 2025Q1 進場期在 1Q 持有期之各策略明細
    def _extract_2025q1(r):
        out = {}
        for s in r["horizons"]["1Q"]["strategies"]:
            p = next(x for x in s["periods"] if x["signal_quarter"] == "2025Q1")
            out[s["id"]] = (p["selected_count"], p["valid_picks"], p["portfolio_mean_pct"], p["blowup_rate_pct"])
        return out

    snap_before = _extract_2025q1(res_before)

    # 刻意塞入「未來污染」：把 9902 在 2025Q2 改成暴衝十倍高毛利，且在 per 表塞假低 PE=1.0
    st.upsert("fin_market", [
        _make_ytd_row("9902", "2025Q2", rev_ytd=50000.0, gm_ratio=0.80, opex_ratio=0.05, non_op_ytd=0.0, eps_ytd=80.0, nav=100.0),
    ])
    recompute_standalone_quarters(st)
    st.upsert("per", [
        {"code": "9902", "date": "2026-11-23", "pe": 1.0, "pb": 0.2, "yield": 10.0, "src": "future_leak"},
        {"code": "2330", "date": "2026-11-23", "pe": 999.0, "pb": 50.0, "yield": 0.1, "src": "future_leak"},
    ])

    res_after = run_factor_lab(st, horizons=(1, 2), min_market_coverage=3)
    snap_after = _extract_2025q1(res_after)
    assert snap_before == snap_after, f"偵測到前視偏差洩漏！前：{snap_before} vs 後：{snap_after}"
    print("[PASS] 2. 嚴格 Point-in-Time 防前視偏差測試通過（未來財報與最新 per 表 0% 洩漏）")


def test_ablation_and_adjusted_return():
    st = _seed_pit_store()
    res = run_factor_lab(st, horizons=(1, 2), min_market_coverage=3)
    assert res["ready"] is True
    h1 = res["horizons"]["1Q"]
    by_id = {x["id"]: x for x in h1["strategies"]}

    # 檢查 2025Q1 進場期（2025-05-16 → 2025-08-15）
    # 1. S2 排雷護城河：僅 2330 入選（9901 業外灌水被擋、2408 循環低 PE 被擋）
    s2_q1 = next(x for x in by_id["S2_pure_roic_moat"]["periods"] if x["signal_quarter"] == "2025Q1")
    assert s2_q1["selected_count"] == 1
    # 2330：200 → 220 * 1.10(除息還原) = 242 → +21.0%（且不誤乘 2025-03-01 舊除息！）
    assert s2_q1["portfolio_mean_pct"] == 21.0, f"除權息還原報酬應為 +21.0%，實得 {s2_q1['portfolio_mean_pct']}"
    assert s2_q1["blowup_rate_pct"] == 0.0

    # 2. S1 未排雷高 ROE：2330 + 9901 + 2408 共 3 檔入選（包含 2 顆地雷！）
    s1_q1 = next(x for x in by_id["S1_naive_high_roe"]["periods"] if x["signal_quarter"] == "2025Q1")
    assert s1_q1["selected_count"] == 3
    assert s1_q1["blowup_rate_pct"] == 66.7  # 2/3 踩雷（-30%, -28%）

    # 3. S6 反面警戒池：9901（業外灌水）與 2408（循環低 PE）雙雙被抓進警戒池，踩雷率 100%！
    s6_q1 = next(x for x in by_id["S6_trap_cohort"]["periods"] if x["signal_quarter"] == "2025Q1")
    assert s6_q1["selected_count"] == 2
    assert s6_q1["blowup_rate_pct"] == 100.0
    assert s6_q1["portfolio_mean_pct"] == -29.0  # avg(-30%, -28%)

    # 4. S3 三率雙升：2330 (+21%) 與 9902 (+10%，營收+12.5%、毛利+4點、營益+5點) 皆達標；S4 營業費用飛輪僅 2330（營收>=15%）達標
    s3_q1 = next(x for x in by_id["S3_three_margins_up"]["periods"] if x["signal_quarter"] == "2025Q1")
    s4_q1 = next(x for x in by_id["S4_opex_flywheel"]["periods"] if x["signal_quarter"] == "2025Q1")
    assert s3_q1["selected_count"] == 2 and s3_q1["portfolio_mean_pct"] == 15.5
    assert s4_q1["selected_count"] == 1 and s4_q1["portfolio_mean_pct"] == 21.0

    # 5. S5 F-Score 高體質防禦：9902 入選（+10.0%）
    s5_q1 = next(x for x in by_id["S5_fscore_quality"]["periods"] if x["signal_quarter"] == "2025Q1")
    assert s5_q1["selected_count"] == 1 and s5_q1["portfolio_mean_pct"] == 10.0

    # 6. B0 全市場基準：9903 在 2025-08-15 消失 → missing_exit == 1 透明揭露
    b0_q1 = next(x for x in by_id["B0_market_eq"]["periods"] if x["signal_quarter"] == "2025Q1")
    assert b0_q1["selected_count"] == 5 and b0_q1["valid_picks"] == 4 and b0_q1["missing_exit"] == 1

    # 7. 驗證消融結論文字已正確自動生成
    assert len(h1["ablation"]) >= 2
    print("[PASS] 3. 7 組策略分流、官方除權息還原、下市缺失揭露與消融摘要全數精準")


def test_compliance_no_banned_no_latex_and_cli_help():
    st = _seed_pit_store()
    res = run_factor_lab(st, horizons=(1, 2), min_market_coverage=3)
    md = format_factor_lab_markdown(res, horizon="all")
    assert "Point-in-Time" in md and "免責聲明" in md

    for w in BANNED_PHRASES:
        assert w not in md, f"Markdown 報告觸及合規禁語：{w}"
    for w in SYCOPHANCY_PHRASES:
        assert w not in md, f"Markdown 報告觸及反討好禁語：{w}"
    for latex_tok in ("$$", "\\frac", "\\times", "\\cdot", "\\sigma", "\\alpha"):
        assert latex_tok not in md, f"Markdown 報告含 LaTeX 語法：{latex_tok}"

    # 驗證 CLI --help 在 Python 3.14 下無 argparse % 格式錯誤
    cp = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "holdings.factor_lab", "--help"],
        cwd=str(Path(__file__).resolve().parent),
        capture_output=True, text=True, check=False,
    )
    assert cp.returncode == 0, f"factor_lab --help 失敗：{cp.stderr}"
    print("[PASS] 4. 合規零禁語、零 LaTeX 與 CLI --help 驗證通過")


def test_empty_db_graceful_and_workbench_integration():
    empty = Store(":memory:")
    res_empty = run_factor_lab(empty)
    assert res_empty["ready"] is False
    md_empty = format_factor_lab_markdown(res_empty)
    assert "--sync" in md_empty

    # 驗證 workbench 整合：空庫與有資料皆可成功打包單檔 HTML，且無禁語
    st = _seed_pit_store()
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        payload = build_research_payload(st, private_dir=tdp, ledger_path=tdp / "ledger.json", factor_lab_min_coverage=3)
        assert "factor_lab" in payload
        assert payload["factor_lab"]["ready"] is True
        out_html = build_research_workbench(st, out_dir=tdp / "dash", private_dir=tdp, ledger_path=tdp / "ledger.json", factor_lab_min_coverage=3)
        html_txt = out_html.read_text(encoding="utf-8")
        assert "實證勝率實驗室" in html_txt
        for w in BANNED_PHRASES:
            assert w not in html_txt, f"research.html 觸及合規禁語：{w}"

        # 空庫打包亦不得報錯
        out_empty = build_research_workbench(empty, out_dir=tdp / "dash_empty", private_dir=tdp, ledger_path=tdp / "ledger2.json")
        assert out_empty.exists()
    print("[PASS] 5. 空庫降級與 research.html 實證實驗室整合驗證通過")


def test_p0_1_non_consecutive_quarters_no_fake_ttm():
    """盲審 P0-1 回歸：當某公司缺 2024Q4 一列時，2025Q1 絕不可拼湊 [2024Q1,Q2,Q3,2025Q1] 假 TTM 或錯配 QoQ。"""
    st = _seed_pit_store()
    st.db.execute("DELETE FROM fin_market WHERE code='2330' AND date IN ('2024Q4', '2025Q2')")
    st.db.commit()
    prof = compute_stock_fundamental_profile(st, "2330")
    fm = prof["fundamental_metrics"]
    assert fm["fin_quarter"] == "2025Q1"
    assert fm["ttm_eps"] is None, f"缺 2024Q4 卻仍算出假 TTM EPS={fm['ttm_eps']}"
    assert fm["roe_ttm_pct"] is None
    assert fm["roic_approx_pct"] is None
    assert fm["gm_qoq_pp"] is None, f"缺 2024Q4 卻錯用 2024Q3 算 QoQ={fm['gm_qoq_pp']}"
    print("[PASS] 6. [P0-1 回歸] 缺季時嚴格回 None，杜絕跨 5 季假 TTM 與錯配 QoQ")


def test_p1_holiday_rollover_coverage_and_worst_case():
    """盲審 P1-1～P1-4 回歸：法定截止日假日順延、價格覆蓋門檻、缺出場 -100% 歸零下界與非重疊統計。"""
    # P1-1: 2024-03-31 為週日 → 法定順延至週一 2024-04-01 → 進場日必須為週二 2024-04-02
    assert quarter_statutory_deadline("2023Q4") == dt.date(2024, 3, 31)
    cal = ["2024-03-29", "2024-04-01", "2024-04-02", "2024-04-03"]
    assert resolve_post_deadline_trading_day(dt.date(2024, 3, 31), cal) == "2024-04-02"
    # 若截止日當天本身是開盤日（如 2025-05-15 週四），則隔日 2025-05-16 即可進場
    cal2 = ["2025-05-15", "2025-05-16", "2025-05-19"]
    assert resolve_post_deadline_trading_day(dt.date(2025, 5, 15), cal2) == "2025-05-16"

    # P1-2: 預設 1400 覆蓋門檻應跳過僅 5 檔的小樣本並寫入 skipped_low_coverage_dates
    st = _seed_pit_store()
    res_strict = run_factor_lab(st, horizons=(1, 2))
    assert res_strict["ready"] is False
    assert len(res_strict.get("skipped_low_coverage_dates") or []) >= 2

    # P1-3 & P1-4: 驗證缺出場樣本 9903 計入 -100% 歸零下界，且 2Q 明確標註重疊與 non_overlap_periods
    res = run_factor_lab(st, horizons=(1, 2), min_market_coverage=3)
    b0 = next(x for x in res["horizons"]["1Q"]["strategies"] if x["id"] == "B0_market_eq")
    b0_q1 = next(x for x in b0["periods"] if x["signal_quarter"] == "2025Q1")
    assert b0_q1["missing_exit"] == 1
    assert b0_q1["worst_case_mean_minus100_pct"] < b0_q1["portfolio_mean_pct"]
    assert b0["missing_exit_pct"] > 0
    assert res["horizons"]["2Q"]["overlapping"] is True
    assert "滾動重疊" in res["horizons"]["2Q"]["label"]
    print("[PASS] 7. [P1-1~P1-4 回歸] 假日順延、覆蓋門檻、缺出場歸零下界與非重疊揭露全過")


def test_p1_peers_valuation_bridge_and_xss_guard():
    """盲審 P1-5～P1-8 回歸：同業份額共同分母、估值業外隔離縮放、bridge 布林安全解析與 HTML 零動態 onclick。"""
    # P1-5: 共同分母驗證（9903 故意刪掉去年同季，確保不混分母且其餘共同成員加總 100.0%）
    st = _seed_pit_store()
    st.db.execute("DELETE FROM fin_market WHERE code='9903' AND date='2024Q2'")
    st.db.commit()
    sh = _compute_share_shifts(st, ["2330", "9901", "9903"])
    assert sh["9903"]["share_now_pct"] is None
    tot = round((sh["2330"]["share_now_pct"] or 0) + (sh["9901"]["share_now_pct"] or 0), 1)
    assert abs(tot - 100.0) <= 0.1, f"共同成員份額加總應為 100%，實得 {tot}%"

    # P1-6: 估值沙盒對業外灌水股（9901）只對本業部分做營益率槓桿縮放，並拒絕負 legacy_pe
    st.upsert("market_quotes", [{"code": "9901", "date": "2025-08-15", "market": "sii", "close": 100.0, "volume": 1000, "src": "test"}])
    res_val = what_if_dcf(st, code="9901", delta_gm_pp=3.0)
    assert res_val["ok"] is True
    assert "隔離業外" in res_val["inputs"]["margin_note"]
    bad_sotp = two_segment_valuation(name="負倍數測試", legacy_eps=5.0, legacy_pe=-3.0, new_biz_eps=2.0)
    assert bad_sotp["ok"] is False

    # P1-7: research_workbench.html 不得殘留動態 onclick="...('${...}')" 插值
    tpl = (Path(__file__).resolve().parent / "holdings" / "research_workbench.html").read_text(encoding="utf-8")
    assert "onclick=\"" not in tpl or ("'${" not in tpl and "onclick=\"setStrategy" not in tpl)
    for bad_pat in ("onclick=\"setStrategy", "onclick=\"toggleSort", "onclick=\"jumpToDcf", "onclick=\"delLocalLedger", "onclick=\"setFlStrat", "onclick=\"setPkChain"):
        assert bad_pat not in tpl, f"HTML 仍殘留不安全動態 onclick：{bad_pat}"

    # P1-8: bridge._parse_bool("false") 絕不可變 True
    assert bridge._parse_bool("false") is False
    assert bridge._parse_bool("0") is False
    assert bridge._parse_bool("true") is True
    assert bridge._parse_int("bad", 16, 6, 20) == 16
    assert bridge._parse_int(999, 16, 6, 20) == 20
    print("[PASS] 8. [P1-5~P1-8 回歸] 共同分母、業外隔離縮放、XSS 委派與安全解析全過")


if __name__ == "__main__":
    test_effective_dates()
    test_zero_lookahead_isolation()
    test_ablation_and_adjusted_return()
    test_compliance_no_banned_no_latex_and_cli_help()
    test_empty_db_graceful_and_workbench_integration()
    test_p0_1_non_consecutive_quarters_no_fake_ttm()
    test_p1_holiday_rollover_coverage_and_worst_case()
    test_p1_peers_valuation_bridge_and_xss_guard()
    print("\nALL 8/8 STAGE 4 FACTOR LAB & AUDIT REGRESSION TESTS PASSED")
