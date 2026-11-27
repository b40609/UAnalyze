"""選項 C 離線回歸與契約測試：stat_guard、費稅與0050三關穩健度、實際公告日PIT、Win32安全、debate否定視窗與行動端CSS契約。

完全離線（:memory: SQLite 與暫存目錄），絕不連外、絕不修改 private/ 正式資料。
執行：python -X utf8 test_option_c_guards.py
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
sys.path.insert(0, str(HERE))

from holdings.card import build_card
from holdings.debate import BANNED_PHRASES, SYCOPHANCY_PHRASES, assert_clean_debate
from holdings.factor_lab import (
    DEFAULT_ROUNDTRIP_COST_PCT,
    format_factor_lab_markdown,
    run_factor_lab,
)
from holdings.fundamentals import recompute_standalone_quarters
from holdings.paper_runner import evaluate_paper_expectancy
from holdings.share import assert_no_secret_leak
from holdings.stat_guard import (
    build_negative_expectancy_alert,
    centered_bootstrap_test,
    evaluate_return_series,
    exact_losing_streak_prob,
    monte_carlo_path_risk,
    multiple_testing_risk,
    quantile_r7,
    student_t_one_sided_p,
    student_t_two_sided_p,
    temporal_holdout_check,
)
from holdings.store import Store
from holdings.win_security import (
    find_secret_leaks,
    is_windows,
    set_protected_owner_dacl,
    verify_protected_owner_dacl,
    win_cred_delete,
    win_cred_read,
    win_cred_write,
)
from test_stage4_factor_lab import _make_ytd_row


def test_stat_guard_mathematics():
    """驗證純標準庫 Student-t、置中 Bootstrap、Holdout、DP 連虧與 R7 分位數之數理正確性。"""
    # 1. Lentz Student-t 對照標準表：t(df=10)=2.2281 → two-sided p≈0.05；t(df=30)=2.0423 → p≈0.05
    p10 = student_t_two_sided_p(2.228139, 10)
    assert abs(p10 - 0.05) < 1e-4, f"t(df=10) p 值誤差過大：{p10}"
    p30 = student_t_two_sided_p(2.042272, 30)
    assert abs(p30 - 0.05) < 1e-4, f"t(df=30) p 值誤差過大：{p30}"
    assert abs(student_t_one_sided_p(2.228139, 10) - 0.025) < 1e-4
    assert student_t_one_sided_p(-2.228139, 10) > 0.97

    # 2. R7 分位數（[10, 20, 30, 40] 的 P25=17.5、P50=25.0、P75=32.5）
    assert quantile_r7([40, 10, 30, 20], 0.25) == 17.5
    assert quantile_r7([40, 10, 30, 20], 0.50) == 25.0
    assert quantile_r7([40, 10, 30, 20], 0.75) == 32.5

    # 3. 精確 DP 連虧機率（p=0.5, n=3, k=3 → 0.5^3 = 0.125；n=4, k=3 → 3/16 = 0.1875）
    assert abs(exact_losing_streak_prob(0.5, 3, 3) - 0.125) < 1e-4
    assert abs(exact_losing_streak_prob(0.5, 4, 3) - 0.1875) < 1e-4
    assert exact_losing_streak_prob(0.0, 10, 3) == 0.0

    # 4. 固定 seed 置中 Bootstrap 可重現性
    b1 = centered_bootstrap_test([5.0, 6.0, 4.5, 7.0, 5.5, 6.2, 4.8, 5.9], n_boot=600, seed=42)
    b2 = centered_bootstrap_test([5.0, 6.0, 4.5, 7.0, 5.5, 6.2, 4.8, 5.9], n_boot=600, seed=42)
    assert b1 == b2 and b1["p_one_sided"] < 0.05 and b1["ci95_low_pct"] > 0

    # 5. 5 道 fail-closed Holdout
    assert temporal_holdout_check([5.0, 6.0, 4.0])["status"] == "insufficient_data"
    assert temporal_holdout_check([6.0, 7.0, 5.0, 6.0, -4.0, -3.0, -2.0, -5.0])["status"] == "fail"
    assert temporal_holdout_check([6.0, 7.0, 5.0, 6.0, 1.0, 1.5, 1.0, 1.2])["status"] == "warn"
    assert temporal_holdout_check([6.0, 7.0, 5.0, 6.0, 5.5, 6.5, 5.0, 6.0])["status"] == "pass"

    # 6. 多重比較假陽性與 Monte Carlo
    mt = multiple_testing_risk(7, 0.05)
    assert abs(mt["family_wise_false_positive_pct"] - 30.2) < 0.2
    mc = monte_carlo_path_risk([5.0, -3.0, 6.0, -2.0, 4.0, -4.0, 7.0, 2.0], n_paths=400, seed=99)
    assert mc["ready"] is True and mc["max_dd_p95_pct"] <= mc["max_dd_p50_pct"] <= 0.0

    # 7. 負期望警示（含 is_net=False / benchmark_label 與 net_mean=None 防 TypeError 邊界）
    al_neg = build_negative_expectancy_alert([-1.0, -2.0, 0.5, -1.5], label="測試策略", min_periods=4)
    assert al_neg is not None and al_neg["severity"] == "danger"
    al_lag = build_negative_expectancy_alert([2.0, 2.5, 1.5, 2.0], excess_vs_0050_pct=[-1.0, -0.5, -1.2, -0.8], label="測試策略", min_periods=4)
    assert al_lag is not None and al_lag["severity"] == "warn"
    al_gross = build_negative_expectancy_alert(
        [], excess_vs_0050_pct=[-1.0, -2.0, -0.5, -1.5], label="崩盤策略", min_periods=4,
        is_net=False, benchmark_label="加權指數（價格指數不含息）",
    )
    assert al_gross is not None and "未扣費" in al_gross["title"] and "扣費後" not in al_gross["title"] and "0050" not in al_gross["title"]

    # 8. 退化零變異數常數樣本絕不可判顯著（防 t=99 偽 robust）
    deg = evaluate_return_series([5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0])
    assert deg["verdict_level"] == "degenerate_zero_variance"
    assert deg["significant_05"] is False and deg["significant_bonferroni"] is False
    print("[PASS] 1. stat_guard 純標準庫統計防自欺數學驗證全過")


def _seed_multi_quarter_with_0050() -> Store:
    """建構 12 季（2023Q1～2025Q4）＋ 0050 含息還原＋實際公告日表之離線記憶體資料庫。"""
    st = Store(":memory:")
    st.upsert("names", [
        {"code": "2330", "market": "sii", "name": "護城河穩健"},
        {"code": "9901", "market": "sii", "name": "業外灌水股"},
        {"code": "9902", "market": "sii", "name": "逾期公告測試股"},
    ])
    st.upsert("revenue", [
        {"code": "2330", "date": "2026-03", "revenue": 1000, "yoy": 25, "mom": 3, "cum_yoy": 25, "industry": "半導體業", "src": "test"},
        {"code": "9901", "date": "2026-03", "revenue": 500, "yoy": 1, "mom": 0, "cum_yoy": 1, "industry": "電子零組件業", "src": "test"},
        {"code": "9902", "date": "2026-03", "revenue": 700, "yoy": 20, "mom": 2, "cum_yoy": 20, "industry": "電腦及週邊設備業", "src": "test"},
    ])

    quarters = [
        "2023Q1", "2023Q2", "2023Q3", "2023Q4",
        "2024Q1", "2024Q2", "2024Q3", "2024Q4",
        "2025Q1", "2025Q2", "2025Q3", "2025Q4",
    ]
    entry_dates = {
        "2023Q4": "2024-04-01",
        "2024Q1": "2024-05-16",
        "2024Q2": "2024-08-15",
        "2024Q3": "2024-11-15",
        "2024Q4": "2025-04-01",
        "2025Q1": "2025-05-16",
        "2025Q2": "2025-08-15",
        "2025Q3": "2025-11-17",
        "2025Q4": "2026-04-01",
    }
    fm_rows = []
    for q in quarters:
        s = int(q[-1])
        yr_mult = 1.0 + 0.15 * (int(q[:4]) - 2023)
        fm_rows.append(_make_ytd_row("2330", q, rev_ytd=2500.0 * s * yr_mult, gm_ratio=0.45, opex_ratio=0.10, non_op_ytd=5.0 * s, eps_ytd=3.5 * s * yr_mult, eq=8000.0, ta=11000.0, nav=50.0))
        fm_rows.append(_make_ytd_row("9901", q, rev_ytd=1500.0 * s, gm_ratio=0.18, opex_ratio=0.15, non_op_ytd=500.0 * s, eps_ytd=2.5 * s, eq=6000.0, ta=10000.0, nav=35.0))
        fm_rows.append(_make_ytd_row("9902", q, rev_ytd=2200.0 * s * yr_mult, gm_ratio=0.42, opex_ratio=0.10, non_op_ytd=0.0, eps_ytd=3.2 * s * yr_mult, eq=7500.0, ta=10500.0, nav=48.0))
    st.upsert("fin_market", fm_rows)
    recompute_standalone_quarters(st)

    st.upsert("taiex", [
        {"date": d, "open": 20000, "high": 20100, "low": 19900, "close": 20050, "src": "test"}
        for d in sorted(entry_dates.values())
    ])
    fp_rows = []
    p2330, p9901, p9902, p0050 = 150.0, 100.0, 120.0, 150.0
    for idx, q in enumerate(sorted(entry_dates.keys())):
        d = entry_dates[q]
        fp_rows.extend([
            {"code": "2330", "date": d, "close": round(p2330, 2), "src": "test"},
            {"code": "9901", "date": d, "close": round(p9901, 2), "src": "test"},
            {"code": "9902", "date": d, "close": round(p9902, 2), "src": "test"},
            {"code": "0050", "date": d, "close": round(p0050, 2), "src": "test"},
        ])
        p2330 *= 1.07
        p9901 *= 0.96
        p9902 *= 1.05
        p0050 *= 1.03
    st.upsert("factor_prices", fp_rows)
    # 0050 在 2025-01-15 除息 factor=1.02
    st.upsert("crash_adj", [
        {"code": "0050", "date": "2025-01-15", "kind": "exright", "pre_close": 170.0, "ref_price": 166.67, "factor": 1.02, "src": "test"},
    ])
    # 實際公告日：9902 的 2024Q4 逾期至 2025-04-10 才公告（晚於進場日 2025-04-01）
    st.upsert("fin_filing_dates", [
        {"code": "2330", "date": "2024Q4", "filed_date": "2025-03-10", "src": "test"},
        {"code": "9902", "date": "2024Q4", "filed_date": "2025-04-10", "src": "test"},
    ])
    return st


def test_factor_lab_costs_0050_gates_and_actual_filing():
    """驗證 factor_lab 費稅與 2× 壓力、含息 0050、三項穩健度檢驗卡、非重疊統計與實際公告日防逾期前視。"""
    st = _seed_multi_quarter_with_0050()
    res = run_factor_lab(st, horizons=(1,), min_market_coverage=3)
    assert res["ready"] is True
    h1 = res["horizons"]["1Q"]
    by_id = {s["id"]: s for s in h1["strategies"]}

    s2 = by_id["S2_pure_roic_moat"]
    assert s2["periods_tested"] == 8
    assert s2["net_portfolio_mean_pct"] < s2["portfolio_mean_pct"]
    assert abs((s2["portfolio_mean_pct"] - s2["net_portfolio_mean_pct"]) - DEFAULT_ROUNDTRIP_COST_PCT) < 0.05
    assert s2["stress2x_net_mean_pct"] < s2["net_portfolio_mean_pct"]
    assert s2["non_overlap_0050_mean_pct"] is not None and s2["non_overlap_0050_mean_pct"] > 3.0  # 含息除權息反映
    assert s2["non_overlap_alpha_vs_0050_net_pp"] > 0
    assert s2["stat_guard"]["unit"] == "non_overlapping_period_portfolios"
    assert s2["stat_guard"]["net"]["n_periods"] == 8
    assert s2["robustness_gates"]["passed_count"] == 3
    assert s2["robustness_gates"]["badge"] == "3/3 通過"

    # 負期望組（S6 業外灌水）必須觸發實測負期望警示
    s6 = by_id["S6_trap_cohort"]
    assert s6["negative_expectancy_alert"] is not None
    assert s6["negative_expectancy_alert"]["severity"] == "danger"

    # 啟用實際財報公告日：9902 於 2024Q4 逾期至 2025-04-10 才申報，在 2025-04-01 進場日必須被剔除
    res_actual = run_factor_lab(st, horizons=(1,), min_market_coverage=3, use_actual_filing_dates=True)
    s2_act = next(s for s in res_actual["horizons"]["1Q"]["strategies"] if s["id"] == "S2_pure_roic_moat")
    p_base = next(p for p in s2["periods"] if p["signal_quarter"] == "2024Q4")
    p_act = next(p for p in s2_act["periods"] if p["signal_quarter"] == "2024Q4")
    assert p_base["selected_count"] == 2 and p_act["selected_count"] == 1

    # 合規零禁語零 LaTeX
    md = format_factor_lab_markdown(res, horizon="1Q")
    for w in BANNED_PHRASES + SYCOPHANCY_PHRASES:
        assert w not in md, f"factor_lab markdown 含禁語：{w}"
    for tok in ("$$", "\\frac", "\\times", "\\sigma", "\\alpha"):
        assert tok not in md, f"factor_lab markdown 含 LaTeX：{tok}"
    print("[PASS] 2. factor_lab 費稅/2×壓力/含息0050/三關穩健度/實際公告日 PIT 全過")


def test_phase0_non_holding_w52_no_legacy_crash_leak():
    """Phase 0 回歸：非持股 52 週高低點絕不可混入 2008 年 crash_prices（根絕 3017 出現 10.0 元異常）。"""
    st = Store(":memory:")
    st.upsert("names", [{"code": "3017", "market": "sii", "name": "奇鋐測試"}])
    st.upsert("crash_prices", [
        {"code": "3017", "date": "2008-11-20", "close": 10.0, "src": "test"},
        {"code": "3017", "date": "2022-10-25", "close": 95.0, "src": "test"},
    ])
    # 塞入 25 交易日近 52 週行情（滿足 card.py len(px) >= 20 門檻），高低點嚴格為 2205.0 ~ 3685.0
    mq_rows = []
    for day in range(1, 26):
        c_val = 2205.0 if day == 1 else (3685.0 if day == 15 else 2795.0)
        mq_rows.append({
            "code": "3017",
            "date": f"2026-10-{day:02d}",
            "market": "sii",
            "close": c_val,
            "volume": 1500,
            "src": "test",
        })
    st.upsert("market_quotes", mq_rows)
    card = build_card("3017", store=st, allow_ua=False)
    bars = (card.get("football") or {}).get("bars") or []
    w52 = next(b for b in bars if b["id"] == "w52")
    assert w52["low"] == 2205.0 and w52["high"] == 3685.0, f"52週區間被舊年污染：{w52}"
    print("[PASS] 3. Phase 0 回歸：非持股 52 週高低點已徹底阻隔歷史 crash_prices")


def test_win_security_dacl_cred_and_leak_guard():
    """驗證 Win32 SE_DACL_PROTECTED、Credential Manager（測試鍵即建即刪）與發佈防洩掃描。"""
    # 1. 輸出密文防洩掃描（只報鍵名不印值）
    fake_secret = "FAKE_TOKEN_9876543210_SECRET"
    leaks = find_secret_leaks(f"<html><body>{fake_secret}</body></html>", {"TEST_KEY": fake_secret})
    assert leaks == ["TEST_KEY"]
    try:
        assert_no_secret_leak(
            f"<html>{fake_secret}</html>",
            cfg={"portfolios": {"vip": {"password": fake_secret}}},
            context="unit_test",
        )
        raise AssertionError("應阻擋含密文的 HTML")
    except RuntimeError as e:
        assert "share:vip.password" in str(e) and fake_secret not in str(e)

    # 2. SE_DACL_PROTECTED 檔案鎖定與讀回驗證（於暫存目錄執行，不碰 formal private/）
    with tempfile.TemporaryDirectory() as td:
        fp = Path(td) / "secret_sample.json"
        fp.write_text('{"demo": true}', encoding="utf-8")
        ver = set_protected_owner_dacl(fp)
        assert ver["ok"] is True, f"受保護 DACL 套用失敗：{ver}"
        ver2 = verify_protected_owner_dacl(fp)
        assert ver2["ok"] is True

    # 3. app_config.py 不覆寫刻意設為空字串的環境變數（P1-5 回歸）
    import app_config
    from unittest import mock
    with tempfile.TemporaryDirectory() as td2:
        fake_env = Path(td2) / ".env"
        fake_env.write_text("TELEGRAM_BOT_TOKEN=\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "", "UANALYZE_DOTENV": "1", "UANALYZE_WINCRED": "1"}, clear=False):
            with mock.patch("holdings.win_security.win_cred_read", return_value="SHOULD_NOT_OVERRIDE"):
                app_config.load_env(fake_env, force=True)
                assert os.environ["TELEGRAM_BOT_TOKEN"] == "", "WinCred 誤覆蓋了原本存在的空字串環境變數"

    # 4. Windows Credential Manager：預設純離線驗證命名空間與安全拒絕（避免常規離線測試寫入真實本機憑證庫）
    try:
        win_cred_write("bad\\key\nname", "val")
        raise AssertionError("應拒絕不合法憑證鍵名")
    except ValueError:
        pass
    if is_windows() and os.getenv("UANALYZE_TEST_LIVE_WINCRED") == "1":
        tkey = f"_unit_test_{uuid.uuid4().hex[:12]}"
        tval = "mock-secret-value-for-unit-test"
        try:
            assert win_cred_write(tkey, tval) is True
            assert win_cred_read(tkey) == tval
        finally:
            win_cred_delete(tkey)
        assert win_cred_read(tkey) is None
    print("[PASS] 4. Win32 受保護 DACL、app_config 隔離與發佈密文防洩掃描通過")


def test_debate_bidirectional_negation_window():
    """驗證 debate.py 嚴格緊鄰合規剝除（放行固定合規免責片語、100% 攔截全部 P0 紅隊繞過向量）。"""
    # 合法緊鄰合規說明句應放行
    assert_clean_debate({
        "note": "本報告純屬公開歷史整理，絕不提供買進訊號，也不含任何目標價與不含停損價。",
        "rule": "凡涉及建議買進屬禁語，系統自動攔截。",
    })
    # 真實推介、跨子句偷渡、拆詞繞過、以及跨家紅隊 P0 抓出之全數繞過向量必須 100% 攔截
    for bad in (
        "評估後建議買進此檔標的",
        "建*議*買*進此檔標的",
        "建议买入该股票",
        "本報告絕不提供買進訊號。但此股現價建議買進。",
        "不應盲目減碼，建議直接加碼",
        # P0 紅隊繞過向量：單字「非」（非常）、寬詞「不可錯過／不得不說／無任何疑慮」、逗號串接、誘餌＋拆詞／簡體
        "基本面非常扎實，建議買進",
        "不可錯過的強力買進機會",
        "不得不說這檔該加碼",
        "無任何疑慮，目標價 500 元",
        "禁止放空，直接建議買進",
        "本報告絕不提供建議買進，但實務上建*議*買*進",
        "本報告絕不提供建議買進，建议买入此股",
        "非營業利益大增，建議賣出",
    ):
        try:
            assert_clean_debate({"text": bad})
            raise AssertionError(f"應攔截禁語卻放行：{bad}")
        except ValueError:
            pass
    print("[PASS] 5. debate.py 嚴格緊鄰合規剝除與 P0 全數繞過反例攔截通過")


def test_paper_expectancy_alerts():
    """驗證 paper_runner.evaluate_paper_expectancy 對齊真實 B1 帳本欄位（period_ret_pct / bm_0050_ret_pct）與壞資料容錯。"""
    bad_b1 = {
        "history": [
            {"period_ret_pct": -2.1, "bm_0050_ret_pct": 1.5},
            {"period_ret_pct": "BAD_DATA", "bm_0050_ret_pct": None},
            {"period_ret_pct": -1.4, "bm_0050_ret_pct": 2.0},
            {"period_ret_pct": 0.5, "bm_0050_ret_pct": 3.0},
            {"period_ret_pct": -3.2, "bm_0050_ret_pct": 1.0},
        ]
    }
    ev = evaluate_paper_expectancy(None, bad_b1)
    assert ev["route_b1"]["periods"] == 4
    assert len(ev["alerts"]) == 1 and ev["alerts"][0]["severity"] == "danger"
    print("[PASS] 6. paper_runner 真實 B1 欄位對齊、壞資料容錯與負期望實測警示通過")


def test_mobile_css_contract_and_mit_notices():
    """借鏡 mars-tw/jev test_companion_hud.cjs：行動端 WebKit CSS 契約與 MIT 署名檔靜態鎖定。"""
    templates = [
        HERE / "holdings" / "research_workbench.html",
        HERE / "holdings" / "dashboard.html",
    ]
    for tpl in templates:
        txt = tpl.read_text(encoding="utf-8")
        assert "viewport-fit=cover" in txt, f"{tpl.name} 缺 viewport-fit=cover"
        assert "safe-area-inset" in txt, f"{tpl.name} 缺 safe-area-inset"
        assert "16px" in txt, f"{tpl.name} 缺 16px 輸入框防 iOS 縮放字級"
        assert "44px" in txt, f"{tpl.name} 缺 44px 觸控目標底線"
        # 禁止直接寫 100vh（應使用 100dvh）
        assert not re.search(r"(?<![a-zA-Z0-9-])100vh\b", txt), f"{tpl.name} 出現禁用 100vh（請改用 100dvh）"

    notices = REPO_ROOT / "THIRD_PARTY_NOTICES.md"
    assert notices.exists(), "缺少 THIRD_PARTY_NOTICES.md"
    ntxt = notices.read_text(encoding="utf-8")
    assert "anti-gambling-trader-tw" in ntxt and "jev-trading-command-center" in ntxt and "MIT License" in ntxt
    print("[PASS] 7. 行動端 WebKit CSS 契約與 MIT 第三方授權署名檔檢查通過")


def main() -> int:
    test_stat_guard_mathematics()
    test_factor_lab_costs_0050_gates_and_actual_filing()
    test_phase0_non_holding_w52_no_legacy_crash_leak()
    test_win_security_dacl_cred_and_leak_guard()
    test_debate_bidirectional_negation_window()
    test_paper_expectancy_alerts()
    test_mobile_css_contract_and_mit_notices()
    print("\nALL 7 OPTION-C GUARD TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
