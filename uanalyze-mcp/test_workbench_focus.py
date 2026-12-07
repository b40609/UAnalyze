"""工作檯輸入元件回歸測試（B-01）：重繪不得銷毀使用者正在操作的輸入框與滑桿。

背景：`research_workbench.html` 的 render() 以前每次都把整個 #root 換掉，
搜尋框打一個字就失焦、中文輸入法組字中斷、估值滑桿拖不動。現在改成就地更新（mountHtml）。

兩層檢查：
1. 靜態：樣板不得再有「整頁換掉」的寫法（一定會跑）。
2. 行為：用 headless Chromium 開啟離線建出的頁面實際打字、拖滑桿（file://，零外網）。
   這台沒裝 Playwright 或 Chromium 時行為層會標成 skipped 並印出原因，不會當成通過的證據。

用法（在 uanalyze-mcp 資料夾）：
  python -X utf8 test_workbench_focus.py
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import fundamentals as fnd
from holdings import workbench as wb
from holdings.store import Store

TEMPLATE = HERE / "holdings" / "research_workbench.html"


def _seed_store() -> Store:
    """兩檔假公司（含 260 日 OHLC 日 K、法人籌碼、月頻 PER 與 Stage B 明細）：
    確保 Chart Studio 實際掛滿 6 個 ECharts 實例與 1 個 Lightweight Charts 實例，避免切頁測試假綠（F-02）。
    """
    import datetime as dt

    st = Store(":memory:")
    st.upsert("names", [
        {"code": "3017", "market": "sii", "name": "奇鋐"},
        {"code": "3324", "market": "otc", "name": "雙鴻"},
    ])
    for code, mkt, r25, r26 in (("3017", "sii", 18000, 28000), ("3324", "otc", 6000, 10000)):
        rows = []
        for q, mult, rev_base in (("2025Q2", 2, r25), ("2025Q3", 3, r25), ("2025Q4", 4, r25),
                                  ("2026Q1", 1, r26), ("2026Q2", 2, r26), ("2026Q3", 3, r26)):
            rev = rev_base * mult
            rows.append({
                "code": code, "date": q, "market": mkt, "sector_type": "general",
                "revenue_ytd": rev, "cogs_ytd": rev * 0.7, "gross_ytd": rev * 0.3, "opex_ytd": rev * 0.1,
                "op_inc_ytd": rev * 0.2, "non_op_ytd": 0, "pretax_ytd": rev * 0.2, "net_parent_ytd": rev * 0.16,
                "eps_ytd": 5.0 * mult, "current_assets": 54000, "non_current_assets": 36000, "total_assets": 90000,
                "current_liab": 22500, "non_current_liab": 13500,
                "total_liab": 36000, "share_capital": 9000, "equity_parent": 45000, "equity_total": 45000,
                "nav_per_share": 100.0, "src": "test",
            })
        st.upsert("fin_market", rows)
    fnd.recompute_standalone_quarters(st)

    per_rows, px_rows, mq_rows, insti_rows, rev_rows = [], [], [], [], []
    d0 = dt.date(2025, 11, 3)
    for code, mkt, base_px, yoy_v, ind in (
        ("3017", "sii", 520.0, 65.0, "電腦及週邊設備業"),
        ("3324", "otc", 480.0, 68.0, "其他電子業"),
    ):
        for i in range(20):
            yr = 2025 + (i // 12)
            mo = (i % 12) + 1
            d_m = f"{yr}-{mo:02d}-28"
            per_rows.append({
                "code": code, "date": d_m, "pe": 16.0 + i * 0.4,
                "pb": 3.5 + i * 0.1, "yield": 1.6, "src": "test",
            })
        for k in range(260):
            dd = (d0 + dt.timedelta(days=k)).isoformat()
            cl = round(base_px + k * 0.6, 2)
            px_rows.append({
                "code": code, "date": dd,
                "open": round(cl - 2.0, 2), "high": round(cl + 4.0, 2),
                "low": round(cl - 5.0, 2), "close": cl, "volume": 1500 + k, "src": "test",
            })
            mq_rows.append({
                "code": code, "date": dd, "market": mkt, "close": cl, "volume": 1500 + k, "src": "test",
            })
            insti_rows.append({
                "code": code, "date": dd,
                "foreign_net": float((k % 7 - 3) * 120), "trust": float((k % 5 - 2) * 40),
                "dealer": 10.0, "total": 100.0, "src": "test",
            })
        for m_i in range(15):
            yr = 2025 + ((m_i + 7) // 12)
            mo = ((m_i + 7) % 12) + 1
            rev_rows.append({
                "code": code, "date": f"{yr}-{mo:02d}", "revenue": (8000 + m_i * 300),
                "yoy": 45.0 + m_i, "mom": 4.0, "cum_yoy": yoy_v, "industry": ind, "src": "test",
            })
        st.upsert("fin", [{
            "code": code, "date": "2026Q3", "revenue": 28000, "cogs": 19600, "net_parent": 4480,
            "inventory": 9000, "contract_liab": 2100, "ocf_ttm": 15000, "capex_ttm": -4500, "fcf_ttm": 10500,
            "fcf_period": "2026Q3", "src": "test",
        }])
        st.upsert("fin_detail", [{
            "code": code, "date": "2026Q3", "receivables": 5000, "ppe": 20000,
            "depreciation_ytd": 1800, "amortization_ytd": 200, "dep_amort_ttm": 2400, "capex_ttm_abs": 4500,
            "inv_raw": 3000, "inv_wip": 3500, "inv_fg": 2500, "inv_note": "財報附註", "src": "test",
        }])
    st.upsert("per", per_rows)
    st.upsert("prices", px_rows)
    st.upsert("market_quotes", mq_rows)
    st.upsert("insti", insti_rows)
    st.upsert("revenue", rev_rows)
    return st


class TestTemplateStatic(unittest.TestCase):
    def test_render_no_longer_replaces_whole_root(self):
        tpl = TEMPLATE.read_text(encoding="utf-8")
        self.assertIn("function mountHtml(", tpl)
        self.assertIn("function morphChildren(", tpl)
        self.assertNotIn("document.getElementById('root').innerHTML = `", tpl,
                         "render() 又把整個 #root 換掉了：搜尋框會打一個字就失焦")


class TestWorkbenchInputsSurviveRerender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as e:
            print(f"SKIPPED 行為層沒跑：這台沒裝 Playwright（{e}）")
            raise unittest.SkipTest("沒裝 Playwright") from e
        cls._tmp = tempfile.TemporaryDirectory()
        priv = Path(cls._tmp.name) / "priv"
        out = wb.build_research_workbench(
            _seed_store(), out_dir=priv / "dashboard", private_dir=priv,
            ledger_path=Path(cls._tmp.name) / "ledger.json",
        )
        cls._pw = sync_playwright().start()
        try:
            cls._browser = cls._pw.chromium.launch()
        except Exception as e:  # 沒下載瀏覽器時 Playwright 丟一般 Error
            cls._pw.stop()
            cls._tmp.cleanup()
            print(f"SKIPPED 行為層沒跑：Chromium 起不來（{type(e).__name__}）")
            raise unittest.SkipTest("Chromium 起不來") from e
        cls.page = cls._browser.new_page(viewport={"width": 1280, "height": 900})
        cls.errors = []
        cls.page.on("pageerror", lambda e: cls.errors.append(str(e)))
        cls.page.goto(out.as_uri())
        cls.page.wait_for_selector("input[type=search]")

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._pw.stop()
        cls._tmp.cleanup()

    def _search_state(self):
        return self.page.evaluate(
            "({v: document.querySelector('input[type=search]').value,"
            " f: !!document.activeElement && document.activeElement.type === 'search', q: state.q})")

    def test_1_search_box_keeps_focus_while_typing(self):
        self.page.click("input[type=search]")
        self.page.keyboard.type("3324", delay=20)
        s = self._search_state()
        self.assertEqual(s, {"v": "3324", "f": True, "q": "3324"}, "搜尋框打字途中失焦或掉字")
        # 游標移到中間再插字，不得被重繪推到尾端
        self.page.keyboard.press("ArrowLeft")
        self.page.keyboard.type("9")
        self.assertEqual(self._search_state()["v"], "33294")

    def test_2_ime_composition_survives(self):
        self.page.fill("input[type=search]", "")
        self.page.click("input[type=search]")
        cdp = self.page.context.new_cdp_session(self.page)
        cdp.send("Input.imeSetComposition", {"text": "ㄕ", "selectionStart": 1, "selectionEnd": 1})
        cdp.send("Input.imeSetComposition", {"text": "ㄕㄨ", "selectionStart": 2, "selectionEnd": 2})
        cdp.send("Input.insertText", {"text": "雙鴻"})
        s = self._search_state()
        self.assertEqual((s["v"], s["f"]), ("雙鴻", True), "輸入法組字被重繪打斷")

    def test_3_reset_button_still_clears_typed_value(self):
        """就地更新不能反過來讓「程式改值」失效：按重設後搜尋框要清空。"""
        self.page.fill("input[type=search]", "")
        self.page.click("input[type=search]")
        self.page.keyboard.type("3017")
        self.page.evaluate("document.activeElement.blur(); resetFilters()")
        s = self._search_state()
        self.assertEqual((s["v"], s["q"]), ("", ""))

    def test_4_slider_keyboard_and_drag(self):
        self.page.click("[data-tab=pk_dcf]")
        sel = "input[type=range][oninput*=dcfRevCagr]"
        self.page.wait_for_selector(sel)
        start = self.page.evaluate("state.dcfRevCagr")
        self.page.focus(sel)
        for _ in range(3):
            self.page.keyboard.press("ArrowRight")
        self.assertEqual(self.page.evaluate("state.dcfRevCagr") - start, 3, "滑桿鍵盤連按只吃到第一下")
        self.page.locator(sel).scroll_into_view_if_needed()
        box = self.page.locator(sel).bounding_box()
        y = box["y"] + box["height"] / 2
        self.page.mouse.move(box["x"] + box["width"] * 0.2, y)
        self.page.mouse.down()
        seen = []
        for frac in (0.4, 0.6, 0.8):
            self.page.mouse.move(box["x"] + box["width"] * frac, y, steps=4)
            seen.append(self.page.evaluate("state.dcfRevCagr"))
        self.page.mouse.up()
        self.assertEqual(len(set(seen)), 3, f"滑桿拖曳途中沒有跟著動：{seen}")
        self.page.click("[data-tab=screen]")

    def test_4b_charts_to_pk_dcf_preserves_right_pane(self):
        """切進 Chart Studio 渲染滿載 ECharts＋KLineChart／LWC 再切到 pk_dcf，兩條路徑右側 DCF 與 provenance 皆不得被清空（F-02）。"""
        def _assert_pk_dcf_intact(via: str) -> None:
            self.page.click("[data-tab=pk_dcf]")
            self.page.wait_for_selector("[data-view=pk_dcf]")
            kpi_cnt = self.page.locator(".kpi").count()
            prov_cnt = self.page.locator("details.prov").count()
            main_txt = self.page.locator("main").inner_text()
            self.assertGreaterEqual(kpi_cnt, 3, f"由 {via} 切回 pk_dcf 後 .kpi 被清空，剩 {kpi_cnt} 個")
            self.assertGreaterEqual(prov_cnt, 1, f"由 {via} 切回 pk_dcf 後 details.prov 被清空，剩 {prov_cnt} 個")
            self.assertIn("軌道 A", main_txt, f"由 {via} 切回 pk_dcf 後右側缺少『軌道 A』估值區塊")

        # 路徑 1：預設 KLineChart v10 掛著時直接切到 pk_dcf
        self.page.click("[data-tab=charts]")
        self.page.wait_for_selector("#chartStudioGrid")
        mounted = self.page.evaluate("({ec: __uaCharts.length, klc: __uaKlcChart !== null, lwc: __uaLwcChart !== null})")
        self.assertGreaterEqual(mounted["ec"], 6, f"charts 分頁未掛滿 6 個 ECharts 實例：{mounted}")
        self.assertTrue(mounted["klc"], f"charts 分頁預設未建立 KLineChart 實例：{mounted}")
        _assert_pk_dcf_intact("KLineChart")

        # 路徑 2：切回 charts 改掛 Lightweight Charts 後再切到 pk_dcf
        self.page.click("[data-tab=charts]")
        self.page.wait_for_selector("#chartStudioGrid")
        self.page.click('button[data-act="klineEngine"][data-arg="lwc"]')
        self.assertTrue(self.page.evaluate("__uaLwcChart !== null"), "切換至 LWC 後未建立 Lightweight Charts 實例")
        _assert_pk_dcf_intact("LightweightCharts")
        self.page.click("[data-tab=screen]")

    def test_5_no_page_errors(self):
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
