"""Phase 3 離線單元測試：盤後推播一句話燈號、靜音時段與冷卻防洗版、零私有外流，以及 server.js K1 瘦身收斂。"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from holdings.debate import assert_clean_debate
from holdings.notify import (
    build_watchlist_traffic_lights,
    format_message,
    is_cooled_down,
    is_in_quiet_hours,
    main as notify_main,
    message_fingerprint,
)
from holdings.source_tier import TIER_UA_AI, TIER_UA_DATA

HERE = Path(__file__).resolve().parent


class TestPhase3NotifyAndMcp(unittest.TestCase):
    def test_traffic_lights_are_single_line_clean_and_strip_private_ua(self):
        data = {
            "last_trading_day": "2026-11-26",
            "rows": [
                {
                    "code": "3017",
                    "name": "奇鋐",
                    "bucket": "core",
                    "m": {"vs_ma240": {"v": 18.5}},
                    "card": {
                        "revenue": {"cum_yoy": 42.3},
                        "ua": {"source_tier": TIER_UA_DATA, "note": "SECRET_UA_SHOULD_NOT_APPEAR"},
                        "ua_extras": {"source_tier": TIER_UA_AI, "text": "SECRET_AI_SUMMARY"},
                    },
                },
                {
                    "code": "2327",
                    "name": "國巨",
                    "bucket": "review",
                    "m": {"vs_ma240": {"v": -8.2}},
                    "card": {"revenue": {"cum_yoy": -12.4}},
                },
            ],
        }
        research = {
            "ledger": {
                "entries": [
                    {
                        "id": "abc1",
                        "code": "6187",
                        "name": "萬潤",
                        "verdict": "假設強化",
                        "verdict_code": "strengthened",
                        "excess_return_pct": 8.4,
                    }
                ]
            }
        }
        lights = build_watchlist_traffic_lights(data, research)
        self.assertEqual(len(lights), 3)
        self.assertTrue(lights[0].startswith("🟢 奇鋐 3017："))
        self.assertTrue(lights[1].startswith("🔴 國巨 2327："))
        self.assertTrue(lights[2].startswith("🟢 萬潤 6187："))
        for ln in lights:
            self.assertNotIn("\n", ln)
            self.assertNotIn("SECRET_UA", ln)
            self.assertNotIn("SECRET_AI", ln)
        assert_clean_debate(lights)

        msg = format_message(data, research=research, include_traffic_lights=True)
        self.assertIsNotNone(msg)
        self.assertIn("一句話燈號摘要", msg)
        self.assertNotIn("SECRET_UA", msg)
        assert_clean_debate(msg)

    def test_ua_changes_filtered_by_default_for_group_safety(self):
        # P2-3d：預設 public_only=True 必濾除 ua_revision 等優分析私有預估變動，避免群組推播外流
        only_ua = {
            "last_trading_day": "2026-11-27",
            "changes": [
                {"code": "3017", "name": "奇鋐", "rule": "ua_revision", "text": "2027 法人預估 EPS 上修至 58.2 元"},
                {"code": "2330", "name": "台積電", "rule": "ua_stale", "text": "法人預估超過半年未更新"},
            ],
        }
        self.assertIsNone(format_message(only_ua))

        mixed = {
            "last_trading_day": "2026-11-27",
            "changes": [
                {"code": "3017", "name": "奇鋐", "rule": "ua_revision", "text": "PRIVATE_CONSENSUS_58_2"},
                {"code": "2330", "name": "台積電", "rule": "ma240_break", "text": "收盤跌破年線"},
            ],
        }
        pub_msg = format_message(mixed)
        self.assertIsNotNone(pub_msg)
        self.assertNotIn("PRIVATE_CONSENSUS_58_2", pub_msg)
        self.assertIn("收盤跌破年線", pub_msg)

        # 僅在個人顯式傳 public_only=False 時才包含
        priv_msg = format_message(mixed, public_only=False)
        self.assertIsNotNone(priv_msg)
        self.assertIn("PRIVATE_CONSENSUS_58_2", priv_msg)

    def test_quiet_hours_and_cooldown_guard(self):
        # 跨午夜靜音 23:00-07:30
        self.assertTrue(is_in_quiet_hours(dt.datetime(2026, 11, 27, 23, 30), "23:00-07:30"))
        self.assertTrue(is_in_quiet_hours(dt.datetime(2026, 11, 27, 6, 45), "23:00-07:30"))
        self.assertFalse(is_in_quiet_hours(dt.datetime(2026, 11, 27, 18, 35), "23:00-07:30"))
        # 未設定靜音不阻擋
        self.assertFalse(is_in_quiet_hours(dt.datetime(2026, 11, 27, 3, 0), ""))

        fp = message_fingerprint("測試推播內容")
        now = dt.datetime(2026, 11, 27, 18, 30)
        prev_recent = {"sent_fingerprints": {fp: (now - dt.timedelta(hours=5)).isoformat(timespec="seconds")}}
        prev_old = {"sent_fingerprints": {fp: (now - dt.timedelta(hours=30)).isoformat(timespec="seconds")}}
        self.assertTrue(is_cooled_down(fp, prev_recent, now=now, cooldown_hours=24))
        self.assertFalse(is_cooled_down(fp, prev_old, now=now, cooldown_hours=24))

    def test_state_preserved_when_research_missing_and_compliance_block_does_not_crash(self):
        # P1-3a + P1-3b + P2-3b 回歸測試
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_p = root / "notify_state.json"
            prev_state = {
                "regime_code": "R2",
                "regime_label": "溫和擴張",
                "fin_market_latest": "2026Q3",
                "falsified_keys": ["id1:3017|gm_lt:20"],
                "sent_fingerprints": {"oldfp": "2026-11-26T18:30:00"},
            }
            state_p.write_text(json.dumps(prev_state, ensure_ascii=False), encoding="utf-8")
            data_p = root / "data.json"
            data_p.write_text(
                json.dumps({
                    "last_trading_day": "2026-11-27",
                    "changes": [{"code": "3017", "name": "奇鋐", "rule": "big_drop", "text": "單日波動擴大"}],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            missing_research = root / "missing_research.json"
            env_patch = {"TELEGRAM_BOT_TOKEN": "dummy", "TELEGRAM_CHAT_ID": "123"}
            with mock.patch.dict(os.environ, env_patch), mock.patch("holdings.notify.send_telegram", return_value={"ok": True}):
                rc = notify_main([
                    "--data", str(data_p),
                    "--research", str(missing_research),
                    "--sync-state", str(root / "no_sync.json"),
                    "--freshness-state", str(root / "no_fresh.json"),
                    "--state", str(state_p),
                ])
            self.assertEqual(rc, 0)
            after = json.loads(state_p.read_text(encoding="utf-8"))
            # P1-3a：research 缺席時不得清掉原本的 regime_code / falsified_keys / fin_market_latest
            self.assertEqual(after.get("regime_code"), "R2")
            self.assertEqual(after.get("fin_market_latest"), "2026Q3")
            self.assertEqual(after.get("falsified_keys"), ["id1:3017|gm_lt:20"])
            self.assertIn("oldfp", after.get("sent_fingerprints", {}))

            # P1-3b：changes 觸發合規禁語時不崩潰，轉發安全告警並回傳非 0
            bad_data = root / "bad_data.json"
            bad_data.write_text(
                json.dumps({"changes": [{"code": "3017", "name": "奇鋐", "text": "含禁語：建議買進"}]}, ensure_ascii=False),
                encoding="utf-8",
            )
            sent_texts: list[str] = []
            with mock.patch.dict(os.environ, env_patch), mock.patch("holdings.notify.send_telegram", side_effect=lambda t, *_: (sent_texts.append(t) or {"ok": True})):
                rc_bad = notify_main([
                    "--data", str(bad_data),
                    "--research", str(missing_research),
                    "--sync-state", str(root / "no_sync.json"),
                    "--freshness-state", str(root / "no_fresh.json"),
                    "--state", str(state_p),
                ])
            self.assertNotEqual(rc_bad, 0)
            self.assertEqual(len(sent_texts), 1)
            self.assertIn("觸及合規禁語", sent_texts[0])

    def test_mcp_server_tools_pruned_and_legacy_callable(self):
        # 啟動真正 server.js 送 initialize + tools/list + 實際呼叫 1 支下架舊工具（P2-3e）
        req_lines = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1.0"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "uanalyze_calculate_dcf", "arguments": {"eps": 10, "growth_rate_5y": 0.15, "discount_rate": 0.10}}}),
        ]) + "\n"
        p = subprocess.run(
            ["node", str(HERE / "server.js")],
            input=req_lines,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        resps = [json.loads(ln) for ln in p.stdout.splitlines() if ln.strip().startswith("{")]
        list_resp = next(r for r in resps if r.get("id") == 2)
        names = [t["name"] for t in list_resp["result"]["tools"]]
        # 確認主力清單收斂（移除 10 支舊 v1-v3 冗餘工具，5.5 版 26 支 ＋ 6.0 版新增 4 支實證／覆盤工具，合計 <= 30 支）
        self.assertLessEqual(len(names), 30)
        for tool_name in (
            "uanalyze_full_dossier",
            "uanalyze_stock_charts",
            "uanalyze_market_screen",
            "uanalyze_stock_card",
            "uanalyze_sim_backtest",
            "uanalyze_event_study",
            "uanalyze_consensus_radar",
            "uanalyze_trade_review",
        ):
            self.assertIn(tool_name, names)
        for legacy in ("uanalyze_get_valuation_metrics", "uanalyze_screener", "uanalyze_peer_matrix", "uanalyze_generate_decision_report", "uanalyze_causal_dcf"):
            self.assertNotIn(legacy, names, f"舊冗餘工具 {legacy} 應自 tools/list 下架")

        # 驗證下架舊工具仍可經 LEGACY_BRIDGE_TOOLS 正常呼叫（非 -32601 Tool not found）
        call_resp = next(r for r in resps if r.get("id") == 3)
        self.assertNotIn("error", call_resp)
        self.assertIn("content", call_resp.get("result", {}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
