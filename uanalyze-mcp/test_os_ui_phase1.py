"""OS 個人化層 Phase 1 離線測試（OS token 契約、建置點注入、月／年報酬矩陣、個股四問、風險計算器、合規掃描）。

風險計算器是純前端 JS：這支會用 subprocess 執行 `node --test tests/os_ui_risk_math_test.mjs`；
找不到 node 時直接判失敗（不靜默跳過），避免 JS 測試其實沒有被執行。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import numpy as np

from holdings import os_ui
from holdings.debate import assert_clean_debate
from holdings.monthly_returns import (
    BENCHMARK_LABELS,
    METHOD_NOTE,
    compute_monthly_returns,
)
from holdings.stock_brief import (
    BRIEF_NOTE,
    assemble_brief,
    build_price_ladder,
    compute_atr,
    compute_chips,
    compute_trend,
    compute_valuation,
    moving_average,
    normalize_bars,
)

HOLD = HERE / "holdings"
OS_DIR = HOLD / "os_ui"
NODE_TEST = HERE / "tests" / "os_ui_risk_math_test.mjs"
LATEX_MARKERS = ("\\frac", "\\times", "\\cdot", "\\sqrt", "\\left", "\\right", "\\sum", "\\geq", "\\leq",
                 "\\Delta", "\\pm", "\\text{", "$$")


def _synthetic_bars(n: int = 300, start: float = 100.0, step: float = 1.0) -> list[dict]:
    d0 = dt.date(2025, 1, 1)
    rows = []
    for i in range(n):
        rows.append({"date": (d0 + dt.timedelta(days=i)).isoformat(), "adj_close": start + step * i})
    return normalize_bars(rows)


class TestOsTokenContract(unittest.TestCase):
    def test_counts_and_defaults(self):
        self.assertEqual(list(os_ui.SURFACES), ["noir", "oled", "titanium", "midnight", "carbon", "emerald-dark"])
        self.assertEqual(list(os_ui.ACCENTS), ["cyan", "silver", "emerald", "blue", "violet", "gold", "amber", "rose"])
        self.assertEqual(list(os_ui.CONVENTIONS), ["red-up", "green-up", "blue-up", "gold-up"])
        meta = os_ui.os_meta()
        self.assertEqual(len(meta["surfaces"]), 6)
        self.assertEqual(len(meta["accents"]), 8)
        self.assertEqual(len(meta["conventions"]), 4)
        self.assertEqual(os_ui.DEFAULTS, {"tone": "noir", "accent": "cyan", "conv": "red-up"})
        preset = next(p for p in os_ui.PRESETS if p["id"] == "ua-noir-redup")
        self.assertEqual((preset["tone"], preset["accent"], preset["conv"]), ("noir", "cyan", "red-up"))

    def test_token_css_has_every_attribute_rule(self):
        css = os_ui.build_token_css()
        for tone in os_ui.SURFACES:
            self.assertIn(f'html:root[data-surface-tone="{tone}"]', css)
        for accent in os_ui.ACCENTS:
            self.assertIn(f'html:root[data-accent="{accent}"]', css)
        for conv in os_ui.CONVENTIONS:
            self.assertIn(f'html:root[data-color-conv="{conv}"]', css)
        red = re.search(r'html:root\[data-color-conv="red-up"\]\{([^}]*)\}', css).group(1)
        self.assertIn("--up:#ef4444", red)
        self.assertIn("--down:#10b981", red)

    def test_judgement_colours_are_decoupled_from_up_down_convention(self):
        css = os_ui.build_token_css()
        conv_blocks = re.findall(r'html:root\[data-color-conv="[^"]+"\]\{([^}]*)\}', css)
        self.assertEqual(len(conv_blocks), 4)
        for body in conv_blocks:
            self.assertNotIn("--good", body)
            self.assertNotIn("--bad", body)
        # 判斷色只在基底規則定義一次（固定值，不跟著漲跌慣例變）
        self.assertIn("--good:#34d399", css)
        self.assertIn("--bad:#f87171", css)

    def test_meta_is_json_and_storage_key(self):
        meta = os_ui.os_meta()
        json.dumps(meta, ensure_ascii=False)
        self.assertEqual(meta["storageKey"], os_ui.STORAGE_KEY)
        self.assertEqual(meta["defaults"], os_ui.DEFAULTS)


class TestInjection(unittest.TestCase):
    def test_inject_is_idempotent_and_placed_in_head(self):
        tpl = "<!doctype html><html><head><title>x</title></head><body><p>a</p></body></html>"
        once = os_ui.inject_os_ui(tpl)
        twice = os_ui.inject_os_ui(once)
        self.assertEqual(once, twice)
        self.assertEqual(once.count(os_ui.MARKER), 1)
        head_end = once.index("</head>")
        self.assertLess(once.index('id="ua-os-css"'), head_end)
        self.assertLess(once.index('id="ua-os-js"'), head_end)
        self.assertNotIn("/*__UA_OS_META__*/", once)
        self.assertEqual(os_ui.inject_os_ui("<p>沒有 head</p>"), "<p>沒有 head</p>")

    def test_head_script_cannot_break_out(self):
        head = os_ui.os_head_html()
        # 只能有我們自己的一組 </script> 與 </style>
        self.assertEqual(head.count("</script>"), 1)
        self.assertEqual(head.count("</style>"), 1)

    def test_every_build_point_injects(self):
        for mod in ("build.py", "regime.py", "crash.py", "share.py", "workbench.py", "charts.py", "sim_engine.py", "dossier.py"):
            src = (HOLD / mod).read_text(encoding="utf-8")
            self.assertIn("inject_os_ui(", src, f"{mod} 沒有呼叫 inject_os_ui")
        self.assertEqual((HOLD / "share.py").read_text(encoding="utf-8").count("inject_os_ui("), 3)

    def test_every_template_has_an_entry_point(self):
        for tpl in ("dashboard.html", "crash_dashboard.html", "friend_guide.html"):
            self.assertIn("data-ua-os-slot", (HOLD / tpl).read_text(encoding="utf-8"), tpl)
        for tpl in ("regime_dashboard.html", "research_workbench.html"):
            self.assertIn("UAOS.gearHtml()", (HOLD / tpl).read_text(encoding="utf-8"), tpl)
        self.assertIn("data-ua-os-slot", (HOLD / "charts.py").read_text(encoding="utf-8"))
        self.assertIn("data-ua-os-slot", (HOLD / "sim_engine.py").read_text(encoding="utf-8"))
        self.assertIn("data-ua-os-slot", (HOLD / "dossier.py").read_text(encoding="utf-8"))

    def test_guide_page_render_contains_os_layer(self):
        from holdings import share
        html = share.render_guide_html()
        self.assertIn(os_ui.MARKER, html)
        self.assertLess(html.index('id="ua-os-js"'), html.index("</head>"))


class TestTemplateColourSemantics(unittest.TestCase):
    def test_workbench_clsnum_is_direction_and_clsjudge_is_judgement(self):
        s = (HOLD / "research_workbench.html").read_text(encoding="utf-8")
        cls_num = re.search(r"function clsNum\([^)]*\)\s*\{.*?\n\}", s, re.DOTALL).group(0)
        self.assertIn("'up'", cls_num)
        self.assertIn("'down'", cls_num)
        self.assertNotIn("'good'", cls_num)
        cls_judge = re.search(r"function clsJudge\([^)]*\)\s*\{.*?\n\}", s, re.DOTALL).group(0)
        self.assertIn("'good'", cls_judge)
        self.assertIn("'bad'", cls_judge)

    def test_regime_clsnum_is_direction(self):
        s = (HOLD / "regime_dashboard.html").read_text(encoding="utf-8")
        cls_num = re.search(r"function clsNum\([^)]*\)\s*\{[^\n]*", s).group(0)
        self.assertIn("'up'", cls_num)
        self.assertNotIn("'good'", cls_num)

    def test_dashboard_judgement_badges_use_good_bad(self):
        s = (HOLD / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn(".badge.good{color:var(--good)", s)
        self.assertIn(".badge.high{color:var(--bad)", s)
        self.assertIn(".pdot.warn{background:var(--bad-weak);color:var(--bad)}", s)
        # 偏多／偏空是方向，走漲跌慣例
        self.assertIn(".ic-side.bull{border-top:2px solid var(--up)}", s)
        crash = (HOLD / "crash_dashboard.html").read_text(encoding="utf-8")
        self.assertIn(".badge.core{color:var(--good)", crash)
        self.assertIn(".m-ok{color:var(--good)}", crash)

    def test_mobile_baseline_rules(self):
        css = (OS_DIR / "os_ui.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"@media \(max-width:767px\)\{\s*input,select,textarea\{font-size:16px")
        self.assertIn("overflow-x:clip", css)
        self.assertIn("min-height:100dvh", css)
        self.assertIn("overscroll-behavior-y:contain", css)


class TestMonthlyReturns(unittest.TestCase):
    def test_catos_partial_month_case(self):
        """移植 CatOS analytics_math_test 的案例：首尾不完整月份不計入平均與上漲比例。"""
        curve = [
            ("2026-01-15", 1000), ("2026-01-31", 1100),
            ("2026-02-01", 1110), ("2026-02-28", 1210),
            ("2026-03-01", 1200), ("2026-03-31", 1089),
            ("2026-04-01", 1100), ("2026-04-10", 1143.45),
        ]
        res = compute_monthly_returns(curve)
        self.assertTrue(res["ready"])
        self.assertEqual(len(res["rows"]), 1)
        self.assertEqual(res["rows"][0]["year"], 2026)
        self.assertEqual(res["total_complete_months"], 2)
        self.assertEqual(res["total_incomplete_months"], 2)
        jan, feb, mar, apr = res["rows"][0]["months"][:4]
        self.assertTrue(jan["incomplete"])
        self.assertFalse(feb["incomplete"])
        self.assertFalse(mar["incomplete"])
        self.assertTrue(apr["incomplete"])
        self.assertAlmostEqual(feb["return_pct"], 10.0, places=6)   # 上月底 1100 → 1210
        self.assertAlmostEqual(mar["return_pct"], -10.0, places=6)  # 1210 → 1089
        self.assertEqual(res["summary"][0]["sample_count"], 0)
        self.assertEqual(res["summary"][1]["sample_count"], 1)
        self.assertAlmostEqual(res["overall_avg_pct"], 0.0, places=6)
        self.assertAlmostEqual(res["overall_win_rate_pct"], 50.0, places=6)
        self.assertAlmostEqual(res["rows"][0]["ytd_pct"], 14.345, delta=0.006)
        self.assertTrue(res["rows"][0]["ytd_partial"])
        self.assertIsNone(res["rows"][0]["months"][4]["return_pct"])

    def test_as_of_marks_running_month_incomplete(self):
        curve = [("2026-10-01", 100), ("2026-10-30", 105), ("2026-11-02", 106), ("2026-11-27", 110)]
        closed = compute_monthly_returns(curve, as_of="2026-12-05")
        running = compute_monthly_returns(curve, as_of="2026-11-28")
        self.assertFalse(closed["rows"][0]["months"][10]["incomplete"])
        self.assertTrue(running["rows"][0]["months"][10]["incomplete"])
        self.assertIn("還沒走完", running["rows"][0]["months"][10]["incomplete_reason"])

    def test_interior_gap_month_is_incomplete(self):
        """中間整月沒資料時，缺口後那一格的報酬跨越多月，要標不完整、不進底部統計。"""
        curve = [("2026-01-02", 100), ("2026-01-30", 110), ("2026-02-02", 111), ("2026-02-27", 121),
                 ("2026-05-04", 130), ("2026-05-29", 133.1), ("2026-06-01", 134), ("2026-06-30", 146.41)]
        res = compute_monthly_returns(curve, as_of="2026-12-31")
        months = res["rows"][0]["months"]
        self.assertFalse(months[1]["incomplete"])
        self.assertTrue(months[4]["incomplete"])
        self.assertIn("跨越 3 個月", months[4]["incomplete_reason"])
        self.assertFalse(months[5]["incomplete"])
        self.assertEqual(res["summary"][4]["sample_count"], 0)
        self.assertEqual(res["total_incomplete_months"], 1)

    def test_empty_and_bad_input(self):
        res = compute_monthly_returns([])
        self.assertFalse(res["ready"])
        self.assertEqual(len(res["summary"]), 12)
        res2 = compute_monthly_returns([("壞日期", 1), ("2026-01-02", "abc"), ("2026-01-03", float("nan"))])
        self.assertFalse(res2["ready"])

    def test_multi_year_rows_descending(self):
        curve = [("2024-01-02", 100), ("2024-12-31", 120), ("2025-01-02", 121), ("2025-12-31", 110)]
        res = compute_monthly_returns(curve)
        self.assertEqual([r["year"] for r in res["rows"]], [2025, 2024])
        self.assertAlmostEqual(res["rows"][0]["ytd_pct"], (110 / 120 - 1) * 100, delta=0.006)

    def test_sim_perf_metrics_carry_matrices(self):
        from holdings import sim_engine
        d0 = dt.date(2024, 1, 2)
        dates, d = [], d0
        while len(dates) < 320:
            if d.weekday() < 5:
                dates.append(d.isoformat())
            d += dt.timedelta(days=1)
        eq = np.linspace(100.0, 140.0, len(dates))
        bm = np.linspace(100.0, 120.0, len(dates))
        perf = sim_engine._compute_perf_metrics(dates, eq, bm)
        self.assertTrue(perf["monthly_matrix"]["ready"])
        self.assertTrue(perf["bm_monthly_matrix"]["ready"])
        self.assertGreater(perf["monthly_matrix"]["total_complete_months"], 10)
        html = sim_engine.render_backtest_html({"metrics": perf, "title": "測試回測"})
        self.assertIn(os_ui.MARKER, html)
        self.assertIn("const MM = ", html)


class TestStockBrief(unittest.TestCase):
    def test_moving_average_and_trend(self):
        bars = _synthetic_bars()
        closes = [b["close"] for b in bars]
        self.assertAlmostEqual(moving_average(closes, 20), sum(closes[-20:]) / 20)
        self.assertIsNone(moving_average(closes[:10], 20))
        q = compute_trend(bars)
        self.assertTrue(q["ready"])
        ok = {c["id"]: c["ok"] for c in q["conditions"]}
        for w in (20, 60, 120, 240):
            self.assertTrue(ok[f"above_ma{w}"], w)
        self.assertGreaterEqual(q["passed"], 4)
        self.assertTrue(q["falsify"])

    def test_ladder_sorted_high_to_low_with_distances(self):
        bars = _synthetic_bars()
        lad = build_price_ladder(bars)
        prices = [lv["price"] for lv in lad["levels"]]
        self.assertEqual(prices, sorted(prices, reverse=True))
        cur = next(lv for lv in lad["levels"] if lv["kind"] == "current")
        self.assertEqual(cur["distance_pct"], 0.0)
        ma240 = next(lv for lv in lad["levels"] if lv["id"] == "ma240")
        expect = (ma240["price"] / cur["price"] - 1) * 100
        self.assertAlmostEqual(ma240["distance_pct"], expect, delta=0.02)
        self.assertTrue(all(lv["date"] for lv in lad["levels"]))

    def test_atr_close_only_fallback(self):
        bars = _synthetic_bars(n=40)
        atr = compute_atr(bars)
        self.assertAlmostEqual(atr["value"], 1.0)
        self.assertIn("只有收盤價", atr["method"])
        short = compute_atr(bars[:5])
        self.assertIsNone(short["value"])

    def test_missing_data_is_none_not_guessed(self):
        chips = compute_chips([], [], [])
        self.assertFalse(chips["ready"])
        self.assertTrue(all(c["ok"] is None for c in chips["conditions"]))
        val = compute_valuation(None)
        self.assertFalse(val["ready"])
        self.assertEqual(val["total"], 0)
        empty = build_price_ladder([])
        self.assertFalse(empty["ready"])
        trend = compute_trend([])
        self.assertFalse(trend["ready"])

    def test_chip_windows(self):
        d0 = dt.date(2026, 1, 1)
        insti = [{"date": (d0 + dt.timedelta(days=i)).isoformat(), "foreign_net": 100, "trust": -10,
                  "dealer": 5, "total": 95} for i in range(25)]
        margin = [{"date": (d0 + dt.timedelta(days=i)).isoformat(), "margin": 5000 - i * 10} for i in range(25)]
        tdcc = [{"date": "2026-01-10", "big1000_pct": 70.0}, {"date": "2026-01-17", "big1000_pct": 70.5}]
        q = compute_chips(insti, margin, tdcc)
        m = q["metrics"]
        self.assertEqual(m["foreign_20d"], 2000)
        self.assertEqual(m["foreign_5d"], 500)
        self.assertEqual(m["trust_20d"], -200)
        self.assertEqual(m["margin_20d_change"], -200)
        self.assertAlmostEqual(m["big1000_change_pp"], 0.5)
        self.assertEqual(q["total"], 5)
        self.assertEqual(q["passed"], 4)  # 投信 20 日為淨賣

    def test_public_store_view_never_reads_private_prices(self):
        from holdings.stock_brief import _PublicStoreView

        class _Rec:
            def __init__(self):
                self.calls = []

            def unified_prices(self, code, limit=500, **kw):
                self.calls.append(("unified", kw.get("public_quotes_only")))
                return []

            def adjusted_prices(self, code, limit=500, **kw):
                self.calls.append(("adjusted", kw.get("public_quotes_only")))
                return []

            def series(self, table, code, limit=400):
                self.calls.append(("series", table))
                return []

            def names(self):
                return {}

        rec = _Rec()
        view = _PublicStoreView(rec)
        view.unified_prices("2330", 1)
        view.adjusted_prices("2330", 10, include_crash_prices=False)
        self.assertEqual(view.series("prices", "2330", 5), [])
        view.series("per", "2330", 1)
        self.assertEqual(view.names(), {})
        self.assertEqual(rec.calls, [("unified", True), ("adjusted", True), ("series", "per")])

    def test_brief_is_compliant(self):
        bars = _synthetic_bars()
        card = {"pe_pos": {"pe": 18.2, "pct": 35.0, "zone": "偏低", "p25": 15, "median": 20, "p75": 25},
                "dcf": {"implied": 8.0, "past_cagr": 12.0}, "revenue": {"month": "2026-10", "yoy": 12.3, "cum_yoy": 9.8}}
        brief = assemble_brief("9999", "測試股", bars, [], [], [], card, price_basis="還原收盤價")
        self.assertTrue(brief["ready"])
        self.assertEqual(len(brief["questions"]), 4)
        for q in brief["questions"]:
            self.assertIn("falsify", q)
            self.assertIn("passed", q)
        assert_clean_debate(brief)


class TestCompliance(unittest.TestCase):
    def _texts(self) -> dict[str, str]:
        out = {p.name: p.read_text(encoding="utf-8") for p in sorted(OS_DIR.glob("*.*")) if p.suffix in (".js", ".css")}
        out["meta"] = json.dumps(os_ui.os_meta(), ensure_ascii=False)
        out["notes"] = "\n".join([METHOD_NOTE, BRIEF_NOTE, *BENCHMARK_LABELS.values()])
        wb = (HOLD / "research_workbench.html").read_text(encoding="utf-8")
        i0 = wb.index("function renderBenchmarkHeatPanel")
        i1 = wb.index("function renderFactorLabTab")
        out["workbench_new_panels"] = wb[i0:i1]
        return out

    def test_no_banned_or_sycophancy_phrases(self):
        for name, txt in self._texts().items():
            with self.subTest(name=name):
                assert_clean_debate(txt)

    def test_no_latex(self):
        for name, txt in self._texts().items():
            for mk in LATEX_MARKERS:
                self.assertNotIn(mk, txt, f"{name} 含 LaTeX 標記 {mk}")

    def test_head_layer_passes_existing_page_latex_scans(self):
        """OS 層會嵌進每一頁：用既有頁面測試（test_u6、test_ops_5_0）同一組樣式掃，避免把整頁弄紅。"""
        head = os_ui.os_head_html()
        self.assertEqual(re.findall(r"\$[^$\n]+\$|\\\(|\\\[", head), [])

    def test_calculator_states_it_is_arithmetic_only(self):
        js = (OS_DIR / "os_ui.js").read_text(encoding="utf-8")
        self.assertIn("純確定性算術，不是行情預測，也不是部位建議", js)


class TestRiskMathNode(unittest.TestCase):
    def test_node_suite_runs_and_passes(self):
        node = shutil.which("node")
        if node is None:
            self.fail("找不到 node：風險計算器的 JS 測試無法執行（不允許靜默跳過）")
        self.assertTrue(NODE_TEST.exists(), NODE_TEST)
        r = subprocess.run([node, "--test", str(NODE_TEST)], cwd=HERE, capture_output=True, check=False,
                           text=True, encoding="utf-8", errors="replace", timeout=120)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out[-3000:])
        # node 18 到 20 的 TAP 報告寫「# pass N」，node 22 之後的 spec 報告寫「ℹ pass N」
        m_pass = re.search(r"^(?:#|ℹ) pass (\d+)", out, re.MULTILINE)
        m_fail = re.search(r"^(?:#|ℹ) fail (\d+)", out, re.MULTILINE)
        self.assertIsNotNone(m_pass, out[-2000:])
        self.assertGreaterEqual(int(m_pass.group(1)), 9, "JS 測試數少於 9，可能沒有真的被執行")
        self.assertEqual(int(m_fail.group(1)), 0)
        print(f"\n[node] {node} --test → pass {m_pass.group(1)}, fail {m_fail.group(1)}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
