"""UAnalyze Phase 1a（選項 A 階梯第 1 階：2 張全市場整表＋隨頁免費 3 件套＋source_tier 白名單防線）離線回歸測試。

全測試預設 100% 離線（:memory: + 暫存目錄 + 合成 fixture），絕不啟動瀏覽器或打外網。
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from holdings import build, card, debate, fundamentals, share, source_tier, ua_sync, ua_tables  # noqa: E402
from holdings.store import Store  # noqa: E402


def _sample_eps_growth_body(*, year0: int = 2026, extra_unknown_col: bool = False) -> dict:
    row = {
        "stock_title": "3017 奇鋐",
        "stock_code": "3017",
        "stock_name": "奇鋐",
        "ua80444_cp": "電子中游-散熱模組/零件",
        "ua80311_cp": 7.5,
        "uae100205_cp": 118.3,
        "uae102006_cp": 57.4,
        "uae102007_cp": 26.1,
        "uae102008_cp": 6.9,
        "uae102009_cp": "",
        "ua80091_cp": -1364.75,
    }
    if extra_unknown_col:
        row["ua99999_cp"] = 123.4
    return {
        "status": "OK",
        "state": "old",
        "data": {
            "type": "rankings_table",
            "column_title": [
                {"stock_title": "名稱"},
                {"ua80444_cp": "細產業分類"},
                {"ua80311_cp": "3日漲幅(%)"},
                {"uae100205_cp": f"{year0}EPS增長率(估)"},
                {"uae102006_cp": f"{year0 + 1}EPS增長率(估)"},
                {"uae102007_cp": f"{year0 + 2}EPS增長率(估)"},
                {"uae102008_cp": f"{year0 + 3}EPS增長率(估)"},
                {"uae102009_cp": f"{year0 + 4}EPS增長率(估)"},
                {"ua80091_cp": "5日外資買賣超"},
            ],
            "data": [row],
        },
    }


def _sample_order_vis_body(*, drop_title: bool = False) -> dict:
    col_title = [
        {"stock_title": "名稱"},
        {"ua60261_cp": "季報公佈日"},
        {"ua80444_cp": "細產業分類"},
        {"ua70030_cp": "月營收年增率"},
        {"ua70273_cp": "短期月營收趨勢"},
        {"ua70263_cp": "近12月營收合計年增率"},
        {"ua60245_cp": "存貨季增率"},
        {"ua70300_cp": "短期存銷比趨勢"},
        {"ua60255_cp": "合約負債佔營收幾%"},
        {"ua60213_cp": "季合約負債季增率"},
    ]
    return {
        "status": "OK",
        "state": "old",
        "data": {
            "type": "rankings_table",
            "column_title": [] if drop_title else col_title,
            "data": [{
                "stock_title": "3017 奇鋐",
                "stock_code": "3017",
                "stock_name": "奇鋐",
                "ua60261_cp": "2026/11/10",
                "ua80444_cp": "電子中游-散熱模組/零件",
                "ua70030_cp": 34.4,
                "ua70273_cp": "向上",
                "ua70263_cp": 72.5,
                "ua60245_cp": 30.1,
                "ua70300_cp": "持平",
                "ua60255_cp": 0,
                "ua60213_cp": 829.5,
            }],
        },
    }


def _seed_store_3017(with_full_k: bool = True) -> Store:
    st = Store(":memory:")
    st.upsert("names", [
        {"code": "3017", "market": "sii", "name": "奇鋐"},
        {"code": "3324", "market": "otc", "name": "雙鴻"},
        {"code": "3653", "market": "sii", "name": "健策"},
    ])
    base_d = dt.date(2025, 11, 1)
    tdays = []
    cur = base_d
    while len(tdays) < (255 if with_full_k else 30):
        if cur.weekday() < 5:
            tdays.append(cur.isoformat())
        cur += dt.timedelta(days=1)
    last_d = tdays[-1]
    mq = [{"code": "3017", "date": d, "market": "sii", "close": 1200.0 + i * 2.0, "volume": 5000.0, "src": "mq"} for i, d in enumerate(tdays)]
    st.upsert("market_quotes", mq)
    st.upsert("insti", [{"code": "3017", "date": d, "foreign_net": 200.0, "trust": 50.0, "dealer": 10.0, "total": 260.0, "src": "t"} for d in tdays[-20:]])
    st.upsert("margin", [{"code": "3017", "date": d, "margin": 1000.0 + i, "short": 100.0, "src": "t"} for i, d in enumerate(tdays[-10:])])
    st.upsert("per", [{"code": "3017", "date": d, "pe": 30.0 + (i % 10) * 0.5, "pb": 8.0, "yield": 1.2, "src": "t"} for i, d in enumerate(tdays[-140:])])
    st.upsert("per", [
        {"code": "3324", "date": last_d, "pe": 28.0, "pb": 6.0, "yield": 1.5, "src": "t"},
        {"code": "3653", "date": last_d, "pe": 35.0, "pb": 9.0, "yield": 1.1, "src": "t"},
    ])
    for c in ("3017", "3324", "3653"):
        st.upsert("revenue", [{"code": c, "date": "2026-10", "revenue": 15_000_000.0, "yoy": 40.0, "mom": 5.0, "cum_yoy": 55.0, "industry": "電腦及週邊設備業", "src": "t"}])
    quarters = ("2025Q4", "2026Q1", "2026Q2", "2026Q3")
    for q in quarters:
        st.upsert("fin_market", [{
            "code": "3017", "date": q, "market": "sii", "sector_type": "general",
            "revenue_q": 20_000_000.0, "cogs_q": 14_000_000.0, "gross_q": 6_000_000.0,
            "opex_q": 2_000_000.0, "op_inc_q": 4_000_000.0, "non_op_q": 100_000.0,
            "pretax_q": 4_100_000.0, "net_parent_q": 3_200_000.0, "eps_q": 12.5,
            "current_assets": 40_000_000.0, "non_current_assets": 20_000_000.0, "total_assets": 60_000_000.0,
            "current_liab": 20_000_000.0, "non_current_liab": 10_000_000.0, "total_liab": 30_000_000.0,
            "share_capital": 3_800_000.0, "equity_parent": 30_000_000.0, "equity_total": 30_000_000.0,
            "nav_per_share": 78.0, "src": "t",
        }])
    return st


class TestPhase1aUATables(unittest.TestCase):
    def test_01_dynamic_column_title_and_unknown_col_rejection(self):
        """動態解碼跨年 EPS 成長率欄位；遇未知 ua*_cp 或缺失 column_title 立即拋 UASchemaError。"""
        p_2027 = ua_tables.parse_eps_growth_rankings(_sample_eps_growth_body(year0=2027), strict=True)
        self.assertEqual(p_2027["growth_years"], ["2027", "2028", "2029", "2030", "2031"])
        r3017 = p_2027["stocks"]["3017"]
        self.assertEqual(r3017["source_tier"], source_tier.TIER_UA_DATA)
        self.assertEqual(r3017["eps_growth_est"]["2027"], 118.3)
        self.assertEqual(r3017["sub_industry"], "電子中游-散熱模組/零件")

        with self.assertRaises(ua_tables.UASchemaError):
            ua_tables.parse_eps_growth_rankings(_sample_eps_growth_body(extra_unknown_col=True), strict=True)

        with self.assertRaises(ua_tables.UASchemaError):
            ua_tables.parse_order_visibility_rankings(_sample_order_vis_body(drop_title=True), strict=True)

        ov = ua_tables.parse_order_visibility_rankings(_sample_order_vis_body(), strict=True)
        o3017 = ov["stocks"]["3017"]
        self.assertEqual(o3017["report_date"], "2026-11-10")
        self.assertEqual(o3017["cl_to_rev_pct"], 0.0)
        self.assertEqual(o3017["inv_sales_trend"], "持平")
        self.assertEqual(o3017["source_tier"], source_tier.TIER_UA_DATA)

    def test_02_extras_parsing_tags_unverified_ai_summary(self):
        """免費隨頁 3 件套：guides 與 stock-questions 必標 ua_private_ai_summary＋未核實警語，pool 標 ua_private_data。"""
        guides_raw = {
            "status": "success",
            "data": {
                "stages": [{
                    "id": 1,
                    "name": "新手必看 5 步驟",
                    "steps": [{
                        "id": 1,
                        "name": "認識核心營運模式",
                        "metadata": {"question": "公司怎麼賺錢？", "ref": [{"content": "第一行核心摘要\n很長的第二行原文不應整篇搬運" + "A" * 500}]},
                    }],
                }],
            },
        }
        q_raw = {
            "status": "success",
            "data": {"stock_code": "3017", "analyzed_at": "2026-11-25 00:34:16", "questions": ["毛利率創高關鍵？", "ASIC 水冷進度？"]},
        }
        pool_raw = {
            "status": "OK",
            "data": {
                "stock_code": "3017",
                "stock_name": "奇鋐",
                "main_industry": "散熱",
                "data": ["3324", "6230"],
                "main_industry_peers": ["3653", "3324"],
                "sub_industries": [{"name": "液冷", "stocks": ["3324", "6230"]}],
            },
        }
        g = ua_tables.parse_guides(guides_raw, "3017")
        q = ua_tables.parse_stock_questions(q_raw, "3017")
        p = ua_tables.parse_stock_pool(pool_raw, "3017")
        self.assertEqual(g["source_tier"], source_tier.TIER_UA_AI)
        self.assertIn("未核實", g["unverified_notice"])
        self.assertLessEqual(len(g["stages"][0]["steps"][0]["snippet"]), 160)
        self.assertEqual(q["source_tier"], source_tier.TIER_UA_AI)
        self.assertEqual(p["source_tier"], source_tier.TIER_UA_DATA)
        self.assertEqual(p["main_industry"], "散熱")

    def test_03_source_tier_default_deny_whitelist_blocks_leaks(self):
        """預設白名單防線：public_only=True 徹底剔除 card.ua / ua_market / ua_extras；非 public_only 亦擋第三方 AI 摘要。"""
        fake_share = {
            "title": "朋友健檢",
            "rows": [{
                "code": "3017",
                "name": "奇鋐",
                "m": {"close": {"v": 1500.0}, "ua_eps_26": {"v": 50.0}},
                "alerts": [{"rule": "ua_rev_up", "text": "上修"}],
                "card": {
                    "code": "3017",
                    "close": 1500.0,
                    "ua": {"est_date": "2026-11-25", "source_tier": source_tier.TIER_UA_DATA},
                    "ua_market": {"sub_industry": "散熱", "source_tier": source_tier.TIER_UA_DATA},
                    "ua_extras": {
                        "source_tier": source_tier.TIER_UA_DATA,
                        "peer_pool": {"peers": ["3324"], "source_tier": source_tier.TIER_UA_DATA},
                        "questions": {"questions": ["秘密題"], "source_tier": source_tier.TIER_UA_AI},
                    },
                    "custom_ai_box": {"text": "內部AI", "source_tier": source_tier.TIER_UA_AI},
                },
            }],
            "changes": [],
            "watch": [],
        }

        pub = share.sanitize_for_share(fake_share, public_only=True)
        r0 = pub["rows"][0]
        self.assertNotIn("ua_eps_26", r0["m"])
        self.assertNotIn("ua", r0["card"])
        self.assertNotIn("ua_market", r0["card"])
        self.assertNotIn("ua_extras", r0["card"])
        self.assertNotIn("custom_ai_box", r0["card"])
        source_tier.assert_no_private_leak(pub, allowed_tiers=source_tier.PUBLIC_ONLY_TIERS)

        # 非 public_only 仍必須阻擋 ua_private_ai_summary 外流
        priv_share = share.sanitize_for_share(fake_share, public_only=False)
        r0_priv = priv_share["rows"][0]
        self.assertIn("ua_market", r0_priv["card"])
        self.assertNotIn("questions", r0_priv["card"]["ua_extras"])
        self.assertNotIn("custom_ai_box", r0_priv["card"])
        source_tier.assert_no_private_leak(priv_share, allowed_tiers=(source_tier.TIER_PUBLIC, source_tier.TIER_UA_DATA))

    def test_04_card_completeness_gaps_and_ua_tables_integration(self):
        """缺日 K 時標 incomplete 並列 gaps[]；接入整表＋滿日 K 後覆蓋達 complete，且 allow_ua=False 完全隔離。"""
        with tempfile.TemporaryDirectory() as td:
            t_dir = Path(td) / "tables"
            e_dir = Path(td) / "extras"
            eps_p = ua_tables.parse_eps_growth_rankings(_sample_eps_growth_body(), strict=True)
            ov_p = ua_tables.parse_order_visibility_rankings(_sample_order_vis_body(), strict=True)
            ua_tables.merge_and_save_market_tables("2026-11-27", eps_p, ov_p, tables_dir=t_dir)
            ua_tables.save_stock_extras(
                "3017",
                questions=ua_tables.parse_stock_questions({"data": {"stock_code": "3017", "questions": ["毛利率創高？"]}}, "3017"),
                pool=ua_tables.parse_stock_pool({"data": {"stock_code": "3017", "main_industry": "散熱", "data": ["3324"]}}, "3017"),
                asof="2026-11-27",
                extras_dir=e_dir,
            )

            # A. 缺年線與本益比歷史、關閉優分析 → 誠實標 incomplete 並明確列 gaps[]
            st_short = _seed_store_3017(with_full_k=False)
            c_inc = card.build_card(
                "3017", st_short, ua=None, m=card.market_metrics(st_short, "3017"),
                allow_ua=False, ua_tables_dir=t_dir, ua_extras_dir=e_dir,
            )
            self.assertEqual(c_inc["completeness_status"], "incomplete")
            gap_fields = {g["field"] for g in c_inc["gaps"]}
            self.assertIn("ma240", gap_fields)
            self.assertIn("forward_growth", gap_fields)
            self.assertNotIn("ua_market", c_inc)
            self.assertNotIn("ua_extras", c_inc)
            md_inc = card.to_markdown(c_inc, "standard")
            self.assertIn("incomplete", md_inc)
            debate.assert_clean_debate(md_inc)

            # B. 補滿日 K 並啟用 Phase 1a 整表＋附帶 → 達 complete (10/10)、自動填 consensus_cagr、Markdown 含未核實警語
            st_full = _seed_store_3017(with_full_k=True)
            c_ok = card.build_card(
                "3017", st_full, ua=None, m=card.market_metrics(st_full, "3017"),
                allow_ua=True, ua_tables_dir=t_dir, ua_extras_dir=e_dir,
            )
            self.assertEqual(c_ok["completeness_status"], "complete")
            self.assertGreaterEqual(c_ok["completeness"]["covered"], 9)
            self.assertIsNotNone(c_ok["dcf"]["consensus_cagr"])
            self.assertIn("快速選股整表", c_ok["dcf"]["consensus_source"])
            self.assertEqual(c_ok["ua_market"]["source_tier"], source_tier.TIER_UA_DATA)
            md_pro = card.to_markdown(c_ok, "pro")
            self.assertIn("優分析全市場整表補充", md_pro)
            self.assertIn("第三方 AI 摘要（未核實", md_pro)
            debate.assert_clean_debate(md_pro)

    def test_05_fundamentals_optional_ua_tables_isolation(self):
        """fundamentals 預設不掛優分析整表（零外洩）；開 include_ua_tables=True 可依預估成長率與存銷比趨勢篩選。"""
        with tempfile.TemporaryDirectory() as td:
            t_dir = Path(td) / "tables"
            eps_p = ua_tables.parse_eps_growth_rankings(_sample_eps_growth_body(), strict=True)
            ov_p = ua_tables.parse_order_visibility_rankings(_sample_order_vis_body(), strict=True)
            ua_tables.merge_and_save_market_tables("2026-11-27", eps_p, ov_p, tables_dir=t_dir)

            st = _seed_store_3017(with_full_k=True)
            uni_pub, meta_pub = fundamentals.compute_market_fundamentals(st)
            self.assertFalse(meta_pub.get("ua_tables_enabled"))
            self.assertTrue(all("ua_market" not in r for r in uni_pub))

            res_ua = fundamentals.screen_market_fundamentals(
                st,
                strategy="custom",
                min_cum_yoy=20.0,
                include_ua_tables=True,
                ua_tables_dir=t_dir,
                min_ua_eps_cagr=20.0,
                ua_inv_sales_trend="持平",
            )
            self.assertEqual([r["code"] for r in res_ua["rows"]], ["3017"])
            self.assertEqual(res_ua["rows"][0]["ua_market"]["source_tier"], source_tier.TIER_UA_DATA)

    def test_05b_forward_cagr_excludes_current_year_double_counting(self):
        """數學口徑驗證：2026 年底計算前瞻成長率時，嚴格排除 2026 當年度，只取 2027～2029 真正未來年度。"""
        # 緯穎實例：2026 為 -44.1%，但 2027~2029 為 +31.9%、+18.1%、+9.6%
        cagr, yrs = ua_tables.compute_eps_growth_cagr(
            {"2026": -44.1, "2027": 31.9, "2028": 18.1, "2029": 9.6},
            asof_year=2026,
            max_years=3,
        )
        self.assertEqual(yrs, ["2027", "2028", "2029"])
        self.assertAlmostEqual(cagr, 19.5, delta=0.2)

        # 奇鋐實例：排除 2026 (+118.3%) 後，2027~2029 為 +57.4%、+26.1%、+6.9% -> +28.5%
        cagr_3017, yrs_3017 = ua_tables.compute_eps_growth_cagr(
            {"2026": 118.3, "2027": 57.4, "2028": 26.1, "2029": 6.9},
            asof_year=2026,
            max_years=3,
        )
        self.assertEqual(yrs_3017, ["2027", "2028", "2029"])
        self.assertAlmostEqual(cagr_3017, 28.5, delta=0.2)

    def test_06_build_cli_decoupled_from_ua_sync_by_default(self):
        """build.py --update 預設不再內嵌呼叫 ua_sync（已拆離為獨立排程 run_ua_sync.ps1）。"""
        with mock.patch("holdings.update.run") as m_upd, \
             mock.patch("holdings.build.has_holdings_csv", return_value=True), \
             mock.patch("holdings.ua_sync.sync") as m_ua, \
             mock.patch("holdings.branch_update.run"), \
             mock.patch("holdings.build.other_portfolios", return_value=[]), \
             mock.patch("holdings.build.build", return_value={"rows": [], "changes": [], "watch": []}), \
             mock.patch("holdings.regime.build_regime_html"), \
             mock.patch("holdings.workbench.build_research_workbench"):
            build.main(["--update", "--skip-research"])
            m_upd.assert_called_once()
            m_ua.assert_not_called()

    def test_07_real_phase1a_schema_fixture_if_present(self):
        """若本機已留存 Phase 1a 原始探勘檔，驗證真實 1,967 檔＋1,897 檔 100% 通過嚴格 column_title 解析。"""
        raw_dir = HERE.parent / "private" / "ua_raw" / "phase1a_schema_20261127"
        eps_f = raw_dir / "EPSGrowthRankings.json"
        ov_f = raw_dir / "OrderVisibilitySingleRankings.json"
        if not (eps_f.exists() and ov_f.exists()):
            return
        eps_p = ua_tables.parse_eps_growth_rankings(json.loads(eps_f.read_text(encoding="utf-8")), strict=True)
        ov_p = ua_tables.parse_order_visibility_rankings(json.loads(ov_f.read_text(encoding="utf-8")), strict=True)
        self.assertGreaterEqual(eps_p["count"], 1800)
        self.assertGreaterEqual(ov_p["count"], 1800)
        self.assertEqual(eps_p["unknown_columns"], [])
        self.assertEqual(ov_p["unknown_columns"], [])
        self.assertIn("3017", eps_p["stocks"])
        self.assertIn("3017", ov_p["stocks"])

    def test_08_nav_classification_auto_read_from_guides(self):
        """導航員分類自動讀：解析同頁已載入的 guides，零額外請求；同一天人工讀的分類優先。"""

        def _guides(rating_desc: str, cycle_desc: str, *, rating_type: str = "IndexRating") -> dict:
            return {"status": "success", "data": {"stock_code": "9999", "generated_at": "2026-11-25T03:06:30Z",
                    "stages": [{"id": 1, "name": "第一階段", "steps": [
                        {"id": 1, "name": "認識核心營運模式", "description": "營收八成來自本業，股價看10分鐘線無意義。",
                         "metadata": {"single_type": "aiChat"}},
                        {"id": 2, "name": "看懂股票分類屬性", "description": rating_desc,
                         "metadata": {"single_type": rating_type}},
                    ]}, {"id": 2, "name": "第二階段", "steps": [
                        {"id": 6, "name": "確認循環週期位階", "description": cycle_desc,
                         "metadata": {"single_type": "KeyIndicator"}},
                    ]}]}}

        nav = ua_tables.parse_nav_classification(_guides(
            "此股被評為景氣循環股70分、轉機股62分，代表股價受景氣驅動；位於歷史80分位不算分類。",
            "循環週期顯示目前處於復甦中段，谷底距今約4個季度。"))
        self.assertEqual(nav["nav_class"], "景氣循環 70、轉機 62")
        self.assertEqual(nav["nav_scores"], {"景氣循環": 70, "轉機": 62})
        self.assertEqual(nav["nav_primary"], "景氣循環")
        self.assertEqual(nav["cycle_stage"], "復甦中段")
        self.assertIn("未核實", nav["nav_src"])
        nav2 = ua_tables.parse_nav_classification(_guides(
            "看股票分類套件，評分結果顯示長期成長屬性75分，主要屬性是成長股。",
            "瞭解目前處於高速成長期中段，谷底已遠。", rating_type="IndexRating"))
        self.assertEqual(nav2["nav_class"], "長期成長 75")
        self.assertEqual(nav2["cycle_stage"], "高速成長期中段")
        # 含「僅、只有、僅有」等限制副詞時不得切掉首字或殘留副詞（12-03 實盤 2023/2327/8039 案例回歸）
        nav_2327 = ua_tables.parse_nav_classification(_guides(
            "此股被評為景氣循環股80分，而評分結果顯示長期成長僅50分。",
            "目前處於復甦初段。"))
        self.assertEqual(nav_2327["nav_class"], "景氣循環 80、長期成長 50")
        self.assertEqual(nav_2327["nav_scores"], {"景氣循環": 80, "長期成長": 50})
        nav_8039 = ua_tables.parse_nav_classification(_guides(
            "評分結果顯示長期成長僅 40 分，尚未顯著轉強。",
            "目前處於盤整期。"))
        self.assertEqual(nav_8039["nav_class"], "長期成長 40")
        nav_2023 = ua_tables.parse_nav_classification(_guides(
            "看股票分類套件，長期成長只有 42 分。",
            "目前處於谷底盤整。"))
        self.assertEqual(nav_2023["nav_class"], "長期成長 42")
        nav_short = ua_tables.parse_nav_classification(_guides(
            "此股成長股只有 42 分、長期成長屬性評分僅有 38 分，位於歷史 80 分位。",
            "目前處於谷底。"))
        self.assertEqual(nav_short["nav_class"], "成長 42、長期成長 38")
        # 沒有分類步驟、空回應都回 None，不會寫入假分類
        self.assertIsNone(ua_tables.parse_nav_classification(_guides("營收成長20%。", "無週期資訊。", rating_type="aiChat")))
        self.assertIsNone(ua_tables.parse_nav_classification(None))
        # parse_guides 一併帶出 nav（extras 檔也看得到）
        g = ua_tables.parse_guides(_guides("被評為轉機股80分。", "目前處於谷底。"), "9999")
        self.assertEqual(g["nav"]["nav_class"], "轉機 80")
        # 每日快照合併：同一天人工讀的分類優先、自動讀的以最新為準
        with tempfile.TemporaryDirectory() as td:
            snap = Path(td) / "2026-11-28.json"
            snap.write_text(json.dumps({"asof": "2026-11-28", "stocks": {
                "1111": {"nav_class": "轉機 80、景氣循環 75", "note": "人工備註"},
                "2222": {"nav_class": "長期成長 60", "nav_src": ua_tables.NAV_SRC},
            }}, ensure_ascii=False), encoding="utf-8")
            auto = {**nav, "eps": {}}
            j = ua_sync.merge_snapshot(snap, "2026-11-28", {"1111": dict(auto), "2222": dict(auto)})
            self.assertEqual(j["stocks"]["1111"]["nav_class"], "轉機 80、景氣循環 75")
            self.assertNotIn("nav_src", j["stocks"]["1111"])
            self.assertEqual(j["stocks"]["1111"]["note"], "人工備註")
            self.assertEqual(j["stocks"]["2222"]["nav_class"], "景氣循環 70、轉機 62")
            self.assertEqual(j["stocks"]["2222"]["cycle_stage"], "復甦中段")
        # 體檢卡標籤：並陳與本系統林區分類是否一致
        self.assertIn("與本系統林區分類一致", card.nav_tag(nav, "景氣循環"))
        self.assertIn("不同", card.nav_tag(nav2, "景氣循環"))
        self.assertIn("循環位置：復甦中段", card.nav_tag(nav, None))


if __name__ == "__main__":
    unittest.main(verbosity=2)
