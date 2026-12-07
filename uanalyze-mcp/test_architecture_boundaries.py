"""Architecture as Code — UAnalyze AST 邊界、TLS 安全紅線與 MCP 簽章防漂移測試（100% 離線）。

確保任何工程師或 AI 助手修改程式碼時守住核心架構不變量：
1. 全生產程式碼零本機使用者絕對路徑外洩（C:\\Users\\...、/Users/...、/home/...）。
2. TLS 安全紅線：禁止任何 CERT_NONE、check_hostname=False、verify=False 或 subprocess --insecure；
   統一使用 public_data.relaxed_ssl_ctx()（維持 100% 憑證鏈與主機名驗證）。
3. 純計算與渲染模組（strategy_spec、pdf_export、portfolio_hrp、valuation、debate、quality_gate、
   trade_review、metrics、alerts、options_gex）禁止直接 import urllib.request / requests / httpx / aiohttp。
4. 底層基礎模組（store、source_tier、debate）維持單向依賴，禁止逆向 import 高層編排模組。
5. server.js 實際暴露之 MCP 工具清單（<= 30 支上限）＋ LEGACY_BRIDGE_TOOLS 與 bridge.py 分支 100% 雙向同步，
   且每一支工具在 inputSchema.properties 宣告的參數鍵都在 bridge.py（或轉傳之 SimSpec）中被實際讀取。
6. holdings/ 生產碼除授權同步／側錄白名單模組外，禁止內嵌優分析私有端點（gidp / cronjob / uanalyze.com.tw/api）。
"""
from __future__ import annotations

import ast
import dataclasses
import json
import re
import ssl
import subprocess
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOLDINGS_DIR = HERE / "holdings"
sys.path.insert(0, str(HERE))

import public_data
from holdings.sim_engine import SimSpec

ABS_PATH_RE = re.compile(r"([A-Za-z]:[/\\]Users[/\\][A-Za-z0-9_.-]+|/Users/[A-Za-z0-9_.-]+|/home/[A-Za-z0-9_.-]+)")


def _iter_prod_py_files() -> list[Path]:
    """回傳 uanalyze-mcp/ 與 holdings/ 下所有生產 Python 檔案（排除測試與早期手動腳本）。"""
    out: list[Path] = []
    for p in sorted(HERE.glob("*.py")):
        if p.name.startswith("test_") or p.name in ("verify_10_stocks_live.py", "run_tests.py"):
            continue
        out.append(p)
    for p in sorted(HOLDINGS_DIR.glob("*.py")):
        if p.name.startswith("test_"):
            continue
        out.append(p)
    return out


def _extract_imports(tree: ast.AST) -> list[tuple[int, str, str]]:
    """擷取 AST 中所有 import（回傳 lineno, top_pkg, full_module）。"""
    items: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                items.append((node.lineno, alias.name.split(".")[0], alias.name))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                items.append((node.lineno, f".{mod}", f".{mod}"))
            elif mod:
                items.append((node.lineno, mod.split(".")[0], mod))
    return items


class TestArchitectureBoundaries(unittest.TestCase):
    def test_01_zero_local_absolute_path_leaks(self) -> None:
        """全生產碼不得夾帶本機使用者目錄絕對路徑；並以負例確認正則確實有效。"""
        self.assertIsNotNone(ABS_PATH_RE.search(r"C:\Users\alice\secret.json"))
        self.assertIsNotNone(ABS_PATH_RE.search("/Users/bob/Desktop/file.py"))

        leaks: list[str] = []
        for p in _iter_prod_py_files():
            rel = p.relative_to(HERE).as_posix()
            for lineno, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if ABS_PATH_RE.search(line):
                    leaks.append(f"{rel}:{lineno}: {line.strip()[:100]}")
        self.assertEqual(leaks, [], "偵測到本機絕對路徑外洩：\n" + "\n".join(leaks))

    def test_02_tls_security_redlines_and_relaxed_ssl_ctx(self) -> None:
        """AST 守衛全生產碼禁用 CERT_NONE / check_hostname=False / verify=False / --insecure，且 relaxed_ssl_ctx 驗證全開。"""
        ctx = public_data.relaxed_ssl_ctx(legacy_server_connect=False)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        mops_ctx = public_data.relaxed_ssl_ctx(legacy_server_connect=True)
        self.assertEqual(mops_ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(mops_ctx.check_hostname)

        violations: list[str] = []
        for p in _iter_prod_py_files():
            rel = p.relative_to(HERE).as_posix()
            tree = ast.parse(p.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                # 1. 禁止 ssl.CERT_NONE
                if isinstance(node, ast.Attribute) and node.attr == "CERT_NONE":
                    violations.append(f"{rel}:{node.lineno} 禁止使用 CERT_NONE")
                # 2. 禁止 check_hostname = False
                if isinstance(node, ast.Assign):
                    for tgt in node.targets:
                        if (
                            isinstance(tgt, ast.Attribute)
                            and tgt.attr == "check_hostname"
                            and isinstance(node.value, ast.Constant)
                            and node.value.value is False
                        ):
                            violations.append(f"{rel}:{node.lineno} 禁止將 check_hostname 設為 False")
                # 3. 禁止呼叫函式傳 verify=False
                if isinstance(node, ast.Call):
                    for kw in node.keywords:
                        if kw.arg == "verify" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                            violations.append(f"{rel}:{node.lineno} 禁止 verify=False")
                    # 4. 禁止 list/tuple 參數中包含 "--insecure"
                    for arg in node.args:
                        if isinstance(arg, (ast.List, ast.Tuple)):
                            for elt in arg.elts:
                                if isinstance(elt, ast.Constant) and elt.value == "--insecure":
                                    violations.append(f"{rel}:{node.lineno} 禁止傳入 --insecure")
        self.assertEqual(violations, [], "違反 TLS 安全紅線：\n" + "\n".join(violations))

    def test_03_pure_compute_modules_no_direct_http_imports(self) -> None:
        """純計算與渲染模組不得直接 import urllib.request / requests / httpx / aiohttp；網路統一走 PublicHttp。"""
        pure_modules = (
            "strategy_spec.py",
            "pdf_export.py",
            "portfolio_hrp.py",
            "valuation.py",
            "quality_gate.py",
            "trade_review.py",
            "metrics.py",
            "alerts.py",
            "options_gex.py",
            "branches.py",
        )
        forbidden_pkgs = {"requests", "httpx", "aiohttp"}
        violations: list[str] = []
        for fname in pure_modules:
            p = HOLDINGS_DIR / fname
            self.assertTrue(p.is_file(), f"缺少預期模組：{fname}")
            tree = ast.parse(p.read_text(encoding="utf-8"), filename=fname)
            for lineno, top, full in _extract_imports(tree):
                if top in forbidden_pkgs or full == "urllib.request" or full.startswith("urllib.request."):
                    violations.append(f"holdings/{fname}:{lineno} 禁止直接 import '{full}'")
        self.assertEqual(violations, [], "純計算／渲染層違反 HTTP 邊界：\n" + "\n".join(violations))

    def test_04_core_low_level_modules_unidirectional_dependencies(self) -> None:
        """底層模組（store、source_tier、debate）不得逆向依賴高層編排模組。"""
        low_level = ("store.py", "source_tier.py", "debate.py")
        forbidden_high = {"dossier", "build", "notify", "workbench", "local_server", "share"}
        violations: list[str] = []
        for fname in low_level:
            p = HOLDINGS_DIR / fname
            tree = ast.parse(p.read_text(encoding="utf-8"), filename=fname)
            for lineno, _, full in _extract_imports(tree):
                leaf = full.lstrip(".").split(".")[-1]
                if leaf in forbidden_high:
                    violations.append(f"holdings/{fname}:{lineno} 底層模組不得逆向 import '{full}'")
        self.assertEqual(violations, [], "違反底層單向依賴邊界：\n" + "\n".join(violations))

    def test_05_mcp_server_and_bridge_sync_and_schema_coverage(self) -> None:
        """server.js tools/list（<=30）＋ LEGACY_BRIDGE_TOOLS 與 bridge.py AST 分支 100% 雙向同步，且宣告參數零漂移。"""
        # 1. 透過真實 node server.js JSON-RPC tools/list 取得暴露工具與 inputSchema（不依賴正則猜測）
        rpc_input = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        ]) + "\n"
        proc = subprocess.run(
            ["node", str(HERE / "server.js")],
            input=rpc_input,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=True,
        )
        resps = [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]
        list_resp = next(r for r in resps if r.get("id") == 2)
        tools = list_resp["result"]["tools"]
        self.assertLessEqual(len(tools), 30, f"MCP 主力工具數不得超過 30 支上限，實得 {len(tools)}")

        server_tool_props: dict[str, set[str]] = {
            t["name"]: set(((t.get("inputSchema") or {}).get("properties") or {}).keys())
            for t in tools
        }
        server_src = (HERE / "server.js").read_text(encoding="utf-8")
        m_legacy = re.search(r"const LEGACY_BRIDGE_TOOLS = new Set\(\[([\s\S]*?)\]\);", server_src)
        self.assertIsNotNone(m_legacy, "找不到 LEGACY_BRIDGE_TOOLS 定義")
        legacy_tools = set(re.findall(r'"([^"]+)"', m_legacy.group(1)))

        # 2. 解析 bridge.py AST，擷取所有 tool_name == "..." 分支與存取到的 args 鍵
        bridge_tree = ast.parse((HERE / "bridge.py").read_text(encoding="utf-8"), filename="bridge.py")
        bridge_branches: dict[str, tuple[set[str], bool]] = {}

        def _walk_if(node: ast.AST) -> None:
            if isinstance(node, ast.If):
                if (
                    isinstance(node.test, ast.Compare)
                    and isinstance(node.test.left, ast.Name)
                    and node.test.left.id == "tool_name"
                    and node.test.comparators
                    and isinstance(node.test.comparators[0], ast.Constant)
                ):
                    tname = str(node.test.comparators[0].value)
                    used_keys: set[str] = set()
                    forwards_args = False
                    mod_body = ast.Module(body=node.body, type_ignores=[])
                    for sub in ast.walk(mod_body):
                        if isinstance(sub, ast.Call):
                            if (
                                isinstance(sub.func, ast.Attribute)
                                and sub.func.attr == "get"
                                and isinstance(sub.func.value, ast.Name)
                                and sub.func.value.id == "args"
                                and sub.args
                                and isinstance(sub.args[0], ast.Constant)
                            ):
                                used_keys.add(str(sub.args[0].value))
                            else:
                                for a in sub.args:
                                    if isinstance(a, ast.Name) and a.id == "args":
                                        forwards_args = True
                        elif (
                            isinstance(sub, ast.Subscript)
                            and isinstance(sub.value, ast.Name)
                            and sub.value.id == "args"
                            and isinstance(sub.slice, ast.Constant)
                        ):
                            used_keys.add(str(sub.slice.value))
                    bridge_branches[tname] = (used_keys, forwards_args)
                for o in node.orelse:
                    _walk_if(o)
            else:
                for child in ast.iter_child_nodes(node):
                    _walk_if(child)

        _walk_if(bridge_tree)

        all_server_tools = set(server_tool_props) | legacy_tools
        all_bridge_tools = set(bridge_branches)
        self.assertEqual(
            sorted(all_server_tools - all_bridge_tools),
            [],
            "server.js 有宣告但 bridge.py 未實作的工具",
        )
        self.assertEqual(
            sorted(all_bridge_tools - all_server_tools),
            [],
            "bridge.py 有實作但 server.js 未宣告（也不在 LEGACY_BRIDGE_TOOLS）的工具",
        )

        # 3. 參數簽章漂移檢查：schema 宣告的屬性必須在 bridge.py 被讀取，或屬轉傳之 SimSpec 欄位
        sim_spec_fields = {f.name for f in dataclasses.fields(SimSpec)}
        drift: list[str] = []
        for tname, props in sorted(server_tool_props.items()):
            used_keys, forwards_args = bridge_branches[tname]
            missing = props - used_keys
            if missing and forwards_args and tname == "uanalyze_sim_backtest":
                missing -= sim_spec_fields
            if missing:
                drift.append(f"{tname} 宣告但 bridge.py 未讀取：{sorted(missing)}")
        self.assertEqual(drift, [], "MCP inputSchema 與 bridge.py 參數簽章漂移：\n" + "\n".join(drift))

    def test_06_holdings_no_unauthorized_private_uanalyze_endpoints(self) -> None:
        """禁止在 holdings/ 偷藏未授權之優分析私有 API 端點（gidp / cronjob / uanalyze.com.tw/api）。"""
        allowed_ua_files = {"ua_sync.py", "ua_ingest.py", "ua_tables.py", "source_tier.py", "contract_canary.py"}
        bad_re = re.compile(r"https?://[^/\s]*uanalyze\.com\.tw/(?:api|gidp|cronjob)|/gidp/|/cronjob/", re.IGNORECASE)
        hits: list[str] = []
        for p in sorted(HOLDINGS_DIR.glob("*.py")):
            if p.name in allowed_ua_files or p.name.startswith("test_"):
                continue
            tree = ast.parse(p.read_text(encoding="utf-8"), filename=p.name)
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and bad_re.search(node.value):
                    hits.append(f"holdings/{p.name}:{node.lineno}: {node.value[:80]}")
        self.assertEqual(hits, [], "偵測到未授權私有優分析端點字串：\n" + "\n".join(hits))


if __name__ == "__main__":
    unittest.main(verbosity=2)
