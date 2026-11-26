"""Phase B 看盤被動側錄匯入器（ua_ingest.py）完整離線單元測試。"""
from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from holdings.source_tier import TIER_UA_AI, TIER_UA_DATA, assert_no_private_leak, strip_non_public
from holdings.ua_ingest import (
    extract_safe_items_from_bundle,
    extract_safe_items_from_har,
    ingest_file,
    ingest_inbox,
)
from holdings.ua_tables import UASchemaError


def _sample_annual(code: str = "3017", name: str = "奇鋐") -> dict:
    return {
        "status": "success",
        "data": {
            "stock_code": code,
            "stock_name": name,
            "display": {
                "d1": {"ChineseAccount": "最近法人預估日期", "Data": "2026/11/26"},
            },
            "data": {
                "s1": {
                    "EnglishAccount": "EPS_5YearsEstimated",
                    "Data": {"2025": 24.5, "2026(f)": 42.0, "2027(f)": 55.0, "2028(f)": 68.0},
                },
                "s2": {
                    "EnglishAccount": "CoreEPS_5YearsEstimated",
                    "Data": {"2025": 24.0, "2026(f)": 41.5},
                },
                "s3": {
                    "EnglishAccount": "Revenue_5YearsEstimated",
                    "Data": {"2025": 75000, "2026(f)": 120000},
                },
            },
        },
    }


def _sample_quarterly() -> dict:
    return {
        "status": "success",
        "data": {
            "data": {
                "q1": {
                    "EnglishAccount": "EPS_5QuartersEstimated",
                    "Data": {"2026Q3": 11.2, "2026Q4(f)": 12.5, "2027Q1(f)": 13.0},
                },
                "q2": {
                    "EnglishAccount": "Revenue_5QuartersEstimated",
                    "Data": {"2026Q3": 31000, "2026Q4(f)": 34000},
                },
            }
        },
    }


def _sample_eps_growth_table() -> dict:
    return {
        "status": "success",
        "data": {
            "column_title": [
                {"stock_title": "名稱"},
                {"ua80444_cp": "細產業分類"},
                {"ua80311_cp": "3日漲幅(%)"},
                {"uae100205_cp": "2026EPS增長率(估)"},
                {"uae100206_cp": "2027EPS增長率(估)"},
                {"uae100207_cp": "2028EPS增長率(估)"},
                {"ua80091_cp": "5日外資買賣超"},
            ],
            "data": [
                {
                    "stock_code": "3017",
                    "stock_name": "奇鋐",
                    "ua80444_cp": "散熱模組",
                    "ua80311_cp": 2.3,
                    "uae100205_cp": 71.4,
                    "uae100206_cp": 31.0,
                    "uae100207_cp": 23.6,
                    "ua80091_cp": 1520,
                }
            ],
        },
    }


def _sample_guides() -> dict:
    return {
        "status": "success",
        "data": {
            "stages": [
                {
                    "id": 1,
                    "name": "商業模式",
                    "steps": [
                        {
                            "id": 101,
                            "name": "營收結構",
                            "metadata": {
                                "question": "主要成長動能來自哪裡？",
                                "ref": [{"content": "水冷板與機殼雙軸成長" * 20}],
                            },
                        }
                    ],
                }
            ]
        },
    }


def _sample_questions() -> dict:
    return {
        "status": "success",
        "data": {
            "stock_code": "3017",
            "analyzed_at": "2026-11-26",
            "questions": ["GB300 水冷滲透率進度為何？"],
        },
    }


def _sample_pool() -> dict:
    return {
        "status": "success",
        "data": {
            "stock_code": "3017",
            "stock_name": "奇鋐",
            "data": ["3324", "3653"],
            "main_industry_peers": ["3324", "3653"],
        },
    }


class TestPassiveCaptureIngest(unittest.TestCase):
    def test_har_ingest_filters_secrets_and_deletes_source_by_default(self):
        secret_cookie = "SESSION_SECRET_DO_NOT_LEAK_99999"
        ann_b64 = base64.b64encode(json.dumps(_sample_annual(), ensure_ascii=False).encode("utf-8")).decode("ascii")
        har = {
            "log": {
                "version": "1.2",
                "entries": [
                    {
                        "request": {
                            "url": "https://api.uanalyze.com.tw/user/info?token=secret123",
                            "headers": [{"name": "Cookie", "value": secret_cookie}],
                        },
                        "response": {
                            "status": 200,
                            "content": {"text": json.dumps({"email": "me@example.com", "token": secret_cookie})},
                        },
                    },
                    {
                        "request": {
                            "url": "https://evil.example.com/data_fetch/api/EPSRevenueConsensusEstimate/3017",
                        },
                        "response": {
                            "status": 200,
                            "content": {"text": json.dumps(_sample_annual("9999", "假公司"))},
                        },
                    },
                    {
                        "request": {
                            "url": "https://gidp.uanalyze.com.tw/data_fetch/api/EPSRevenueConsensusEstimate/3017?country=TW",
                            "headers": [{"name": "Authorization", "value": f"Bearer {secret_cookie}"}],
                        },
                        "response": {
                            "status": 200,
                            "content": {"text": ann_b64, "encoding": "base64"},
                        },
                    },
                    {
                        "request": {
                            "url": "https://gidp.uanalyze.com.tw/data_fetch/api/QEPSRevenueConsensusEstimateRoute/3017?country=TW",
                        },
                        "response": {
                            "status": 200,
                            "content": {"text": json.dumps(_sample_quarterly())},
                        },
                    },
                    {
                        "request": {
                            "url": "https://gidp.uanalyze.com.tw/data_fetch/api/EPSGrowthRankings",
                        },
                        "response": {
                            "status": 200,
                            "content": {"text": json.dumps(_sample_eps_growth_table(), ensure_ascii=False)},
                        },
                    },
                    {
                        "request": {"url": "https://data.uanalyze.com.tw/api/guides/3017"},
                        "response": {"status": 200, "content": {"text": json.dumps(_sample_guides(), ensure_ascii=False)}},
                    },
                    {
                        "request": {"url": "https://data.uanalyze.com.tw/api/stock-questions?stock_code=3017"},
                        "response": {"status": 200, "content": {"text": json.dumps(_sample_questions(), ensure_ascii=False)}},
                    },
                    {
                        "request": {"url": "https://cronjob.uanalyze.com.tw/data_fetch/api/StockComparisonStockPool/3017"},
                        "response": {"status": 200, "content": {"text": json.dumps(_sample_pool(), ensure_ascii=False)}},
                    },
                ],
            }
        }
        items, skipped = extract_safe_items_from_har(har)
        self.assertEqual(len(items), 6)
        self.assertEqual(skipped, 2)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            har_path = root / "session.har"
            har_path.write_text(json.dumps(har, ensure_ascii=False), encoding="utf-8")
            ua_dir = root / "ua_data"
            tables_dir = ua_dir / "market_tables"
            extras_dir = ua_dir / "extras"

            res = ingest_file(
                har_path,
                asof="2026-11-27",
                ua_dir=ua_dir,
                tables_dir=tables_dir,
                extras_dir=extras_dir,
            )
            self.assertTrue(res["source_deleted"])
            self.assertFalse(har_path.exists(), "預設必須自動刪除含 Cookie 之原始 HAR 檔")
            self.assertEqual(res["consensus_codes"], ["3017"])
            self.assertEqual(res["eps_growth_count"], 1)
            self.assertEqual(res["extras_codes"], ["3017"])

            # 驗證所有輸出檔案皆完全不含任何敏感字串，且正確打上 source_tier
            snap = json.loads((ua_dir / "2026-11-27.json").read_text(encoding="utf-8"))
            self.assertNotIn(secret_cookie, json.dumps(snap))
            self.assertEqual(snap["stocks"]["3017"]["source_tier"], TIER_UA_DATA)
            self.assertEqual(snap["stocks"]["3017"]["eps"]["2027f"], 55.0)
            self.assertEqual(snap["stocks"]["3017"]["q_eps"]["26Q4f"], 12.5)

            extras = json.loads((extras_dir / "3017.json").read_text(encoding="utf-8"))
            self.assertEqual(extras["guides"]["source_tier"], TIER_UA_AI)
            self.assertEqual(extras["questions"]["source_tier"], TIER_UA_AI)
            # 確認白名單防線能徹底清理所有匯入之優分析節點
            cleaned = strip_non_public({"public": {"ok": 1}, "ua": snap["stocks"]["3017"], "extras": extras})
            assert_no_private_leak(cleaned)
            self.assertNotIn("ua", cleaned)
            self.assertNotIn("extras", cleaned)

    def test_bundle_json_and_inbox_batch(self):
        bundle = {
            "format": "ua_passive_capture_v1",
            "items": [
                {
                    "url": "https://api.uanalyze.com.tw/user/login",
                    "status": 200,
                    "body": {"secret": "blocked"},
                },
                {
                    "url": "https://gidp.uanalyze.com.tw/data_fetch/api/EPSRevenueConsensusEstimate/2330?country=TW",
                    "status": 200,
                    "body": _sample_annual("2330", "台積電"),
                },
            ],
        }
        items, skipped = extract_safe_items_from_bundle(bundle)
        self.assertEqual(len(items), 1)
        self.assertEqual(skipped, 1)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inbox = root / "inbox"
            inbox.mkdir()
            f = inbox / "ua-capture-20261127.json"
            f.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")

            out = ingest_inbox(
                inbox,
                asof="2026-11-27",
                ua_dir=root / "ua_data",
                tables_dir=root / "ua_data" / "market_tables",
                extras_dir=root / "ua_data" / "extras",
            )
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0]["consensus_codes"], ["2330"])
            self.assertTrue(f.exists(), "乾淨擴充 JSON 包預設保留除非指定 delete_json_source")

    def test_unknown_schema_column_raises_and_still_deletes_ua_har(self):
        bad_table = _sample_eps_growth_table()
        bad_table["data"]["column_title"].append({"ua99999_cp": "神秘新欄位"})
        har = {
            "log": {
                "entries": [
                    {
                        "startedDateTime": "2026-11-27T08:00:00.000Z",
                        "request": {
                            "url": "https://gidp.uanalyze.com.tw/data_fetch/api/EPSGrowthRankings",
                            "headers": [{"name": "Cookie", "value": "MUST_DELETE_ON_ERROR"}],
                        },
                        "response": {
                            "status": 200,
                            "content": {"text": json.dumps(bad_table, ensure_ascii=False)},
                        },
                    }
                ]
            }
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f = root / "bad_schema.har"
            f.write_text(json.dumps(har, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(UASchemaError):
                ingest_file(
                    f,
                    asof="2026-11-27",
                    ua_dir=root / "ua_data",
                    tables_dir=root / "ua_data" / "market_tables",
                    extras_dir=root / "ua_data" / "extras",
                )
            # P1-B1：即使拋 UASchemaError，含優分析 Cookie 的 HAR 也必須已刪除
            self.assertFalse(f.exists(), "P1-B1：匯入失敗時仍必刪除含 Cookie 之優分析 HAR")

    def test_incremental_merge_preserves_existing_tables_and_rejects_older_date(self):
        # P1-B2 + P1-B3 + P2-B1/B2 綜合防呆測試
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ua_dir = root / "ua_data"
            tables_dir = ua_dir / "market_tables"
            extras_dir = ua_dir / "extras"

            ua_dir.mkdir(parents=True)
            (ua_dir / "2026-11-26.json").write_text(
                json.dumps({
                    "asof": "2026-11-26",
                    "stocks": {
                        "2330": {"code": "2330", "name": "台積電", "eps": {"2026f": 60.0}, "source_tier": TIER_UA_DATA},
                        "3017": {"code": "3017", "name": "奇鋐", "eps": {"2026f": 40.0}, "source_tier": TIER_UA_DATA},
                    },
                }),
                encoding="utf-8",
            )
            tables_dir.mkdir(parents=True)
            (tables_dir / "latest.json").write_text(
                json.dumps({
                    "asof": "2026-11-26",
                    "source_tier": TIER_UA_DATA,
                    "table_asofs": {"order_visibility": "2026-11-26"},
                    "stocks": {
                        "2330": {
                            "code": "2330", "name": "台積電", "asof": "2026-11-26",
                            "eps_growth_est": {}, "order_visibility": {"rev_yoy_pct": 30.0, "source_tier": TIER_UA_DATA},
                            "source_tier": TIER_UA_DATA,
                        },
                    },
                }),
                encoding="utf-8",
            )

            # 1) 2026-11-27 片段側錄只抓 3017 成長率與共識（含 1 個路徑穿越 stock_code 攻擊）
            b_new = {
                "format": "ua_passive_capture_v1",
                "captured_at": "2026-11-27T10:00:00Z",
                "items": [
                    {"url": "https://gidp.uanalyze.com.tw/data_fetch/api/EPSRevenueConsensusEstimate/3017", "status": 200, "body": _sample_annual("3017", "奇鋐")},
                    {"url": "https://gidp.uanalyze.com.tw/data_fetch/api/EPSGrowthRankings", "status": 200, "body": _sample_eps_growth_table()},
                    {"url": "https://data.uanalyze.com.tw/api/stock-questions?stock_code=..%2F..%2Fescaped", "status": 200, "body": _sample_questions()},
                ],
            }
            p_new = root / "partial.json"
            p_new.write_text(json.dumps(b_new, ensure_ascii=False), encoding="utf-8")
            r_new = ingest_file(p_new, ua_dir=ua_dir, tables_dir=tables_dir, extras_dir=extras_dir)
            self.assertEqual(r_new["asof"], "2026-11-27")
            self.assertEqual(r_new["extras_count"], 0, "P2-B1：路徑穿越 stock_code 必須被擋")

            # 驗證單股快照承接了 2330，不會只剩 3017（P1-B2）
            snap27 = json.loads((ua_dir / "2026-11-27.json").read_text(encoding="utf-8"))
            self.assertIn("2330", snap27["stocks"])
            self.assertIn("3017", snap27["stocks"])
            self.assertEqual(snap27["stocks"]["3017"]["eps"]["2026f"], 42.0)

            # 驗證整表 latest.json 保留既有 2330 訂單能見度並新增 3017（P1-B2）
            mt = json.loads((tables_dir / "latest.json").read_text(encoding="utf-8"))
            self.assertIn("2330", mt["stocks"])
            self.assertIn("3017", mt["stocks"])
            self.assertEqual(mt["order_visibility_count"], 1)
            self.assertEqual(mt["eps_growth_count"], 1)

            # 2) 舊日期（2026-11-20）側錄包必須被拒絕舊覆新（P1-B3）
            b_old = {
                "format": "ua_passive_capture_v1",
                "captured_at": "2026-11-20T09:00:00Z",
                "items": [
                    {"url": "https://gidp.uanalyze.com.tw/data_fetch/api/EPSGrowthRankings", "status": 200, "body": _sample_eps_growth_table()},
                ],
            }
            p_old = root / "old.json"
            p_old.write_text(json.dumps(b_old, ensure_ascii=False), encoding="utf-8")
            r_old = ingest_file(p_old, ua_dir=ua_dir, tables_dir=tables_dir, extras_dir=extras_dir)
            self.assertTrue(r_old["skipped_older_tables"])

            # 3) 與優分析無關的 HAR 不誤刪（P2-B2）
            other_har = root / "unrelated.har"
            other_har.write_text(json.dumps({"log": {"entries": [{"request": {"url": "https://example.com/a"}, "response": {"status": 200, "content": {"text": "{}"}}}]}}), encoding="utf-8")
            r_unrel = ingest_file(other_har, ua_dir=ua_dir, tables_dir=tables_dir, extras_dir=extras_dir)
            self.assertTrue(r_unrel["unrelated_har_warning"])
            self.assertFalse(r_unrel["source_deleted"])
            self.assertTrue(other_har.exists())

    def test_extension_manifest_has_minimal_permissions(self):
        ext_dir = Path(__file__).resolve().parent / "browser_extension" / "ua_passive_capture"
        manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifest_version"], 3)
        perms = set(manifest["permissions"])
        self.assertEqual(perms, {"debugger", "activeTab", "downloads"})
        self.assertNotIn("cookies", perms)
        self.assertNotIn("host_permissions", manifest)


if __name__ == "__main__":
    unittest.main(verbosity=2)
