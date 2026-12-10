"""文件指令冒煙測試＋測試清單一致性（B-02、A-19＋B-03、UA-X-04；100% 離線，不執行指令本體）。

1. 文件（AGENTS.md、CLAUDE.md、README.md、NOW.md）裡每一條 `python -X utf8 -m holdings.<模組> ...` 指令，
   都拿去給該模組真正的 argparse 解析：解析成功就立刻中止，不執行任何查詢或連網；解析失敗（exit 2）就是壞指令。
2. 路由表「組合診斷」那一列不得指向會連網同步、對外發佈的 run_daily.ps1。
3. 單一測試入口 run_tests.py 的清單要涵蓋磁碟上所有 test_*.py（列入必跑或寫明排除原因），
   pyproject.toml 與各文件都指向同一份清單。
"""
from __future__ import annotations

import argparse
import importlib
import re
import shlex
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))

import run_tests

DOCS = ("AGENTS.md", "CLAUDE.md", "README.md", "NOW.md")
CMD_RE = re.compile(r"python -X utf8 -m (holdings\.[a-z_0-9]+)((?: [^`<\n|]*(?:<[^>\n]+>)?[^`<\n|]*)*)")
RUN_TESTS_CMD_RE = re.compile(r"python -X utf8 uanalyze-mcp/run_tests\.py((?:[ \t]+[^\s`<|\n（；。]+)*)")
PLACEHOLDERS = {"<策略>": "roic_moat", "<代號>": "6187", "<題材或代號>": "水冷"}


class _ParsedOK(Exception):
    """參數解析成功的記號：在真正做事之前就中止。"""


def doc_commands() -> list[tuple[str, str, list[str]]]:
    out: list[tuple[str, str, list[str]]] = []
    seen: set[tuple[str, str]] = set()
    for doc in DOCS:
        p = REPO / doc
        if not p.exists():
            continue
        text = p.read_text(encoding="utf-8").replace("<br/>", "\n").replace("<br>", "\n")
        for m in CMD_RE.finditer(text):
            mod, rest = m.group(1), m.group(2).strip()
            for k, v in PLACEHOLDERS.items():
                rest = rest.replace(k, v)
            rest = re.split(r"\s+#|（|；|。", rest)[0].strip()
            if (mod, rest) in seen:
                continue
            seen.add((mod, rest))
            out.append((doc, mod, shlex.split(rest)))
    return out


def parse_only(mod_name: str, argv: list[str]) -> tuple[bool, str]:
    """用模組自己的 argparse 解析 argv；成功回 (True, '')，不執行後續邏輯。"""
    mod = importlib.import_module(mod_name)
    real_parse = argparse.ArgumentParser.parse_args

    def parse_then_stop(self, args=None, namespace=None):
        real_parse(self, args, namespace)
        raise _ParsedOK

    with mock.patch.object(argparse.ArgumentParser, "parse_args", parse_then_stop), \
            mock.patch.object(sys, "argv", [mod_name, *argv]), \
            mock.patch("sys.stderr"):
        try:
            mod.main(argv)
        except _ParsedOK:
            return True, ""
        except SystemExit as e:
            return False, f"argparse 結束碼 {e.code}"
    return False, "main() 沒有經過 argparse 就結束"


class TestDocCommands(unittest.TestCase):
    def test_every_documented_cli_command_parses(self):
        cmds = doc_commands()
        self.assertGreaterEqual(len(cmds), 10, "文件裡抓到的指令太少，可能是擷取規則壞了")
        bad = []
        for doc, mod, argv in cmds:
            ok, why = parse_only(mod, argv)
            if not ok:
                bad.append(f"{doc}: python -X utf8 -m {mod} {' '.join(argv)} → {why}")
        self.assertEqual(bad, [], "文件裡有跑不起來的指令：\n" + "\n".join(bad))

    def test_parse_only_catches_a_known_bad_command(self):
        """已知該失敗的樣本：確認這個檢查真的擋得住。"""
        ok, why = parse_only("holdings.deep_events", ["radar"])
        self.assertFalse(ok)
        self.assertIn("2", why)
        self.assertTrue(parse_only("holdings.deep_events", ["--radar"])[0])

    def test_portfolio_row_is_read_only(self):
        """UA-X-04：只是問「幫我看組合」，不得被導去跑整條每日排程（連網同步＋對外發佈＋推播）。"""
        agents = (REPO / "AGENTS.md").read_text(encoding="utf-8")
        rows = [ln for ln in agents.splitlines() if ln.startswith("| **8.")]
        self.assertEqual(len(rows), 1, "找不到路由表第 8 列")
        cells = [c.strip() for c in rows[0].split("|")]
        self.assertNotIn("run_daily.ps1", cells[2], "第 8 列的指令欄不得是 run_daily.ps1")
        self.assertIn("uanalyze_portfolio_review", rows[0])
        ps1 = (HERE / "holdings" / "run_daily.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("僅供排程使用", ps1)


def _read_doc_with_at_imports(doc: str) -> str:
    """讀取專案文件；若為 Claude Code `@<檔名>` 單行引用，驗證目標存在並展開檢查。"""
    raw = (REPO / doc).read_text(encoding="utf-8")
    stripped = raw.strip()
    if stripped.startswith("@") and "\n" not in stripped:
        ref = stripped[1:].strip()
        target = (REPO / ref).resolve()
        if REPO.resolve() not in target.parents or not target.is_file():
            raise AssertionError(f"{doc} 的 @ 引用目標不存在或越界：{ref}")
        return target.read_text(encoding="utf-8")
    return raw


class TestSingleTestEntry(unittest.TestCase):
    def test_every_test_file_is_listed_or_excluded(self):
        on_disk = {p.name for p in HERE.glob("test_*.py")}
        listed = set(run_tests.OFFLINE_TESTS)
        excluded = set(run_tests.EXCLUDED)
        self.assertEqual(listed & excluded, set())
        self.assertEqual(listed - on_disk, set(), "清單裡有不存在的測試檔")
        self.assertEqual(on_disk - listed - excluded, set(), "有測試檔沒登記在 run_tests.py（必跑或排除都要寫）")
        self.assertEqual(len(run_tests.OFFLINE_TESTS), len(listed), "清單有重複")

    def test_pyproject_and_docs_point_to_the_single_list(self):
        py = (REPO / "pyproject.toml").read_text(encoding="utf-8")
        m = re.search(r"python_files\s*=\s*\[([^\]]*)\]", py)
        self.assertIsNotNone(m)
        in_py = set(re.findall(r'"([^"]+)"', m.group(1)))
        self.assertEqual(in_py, set(run_tests.OFFLINE_TESTS), "pyproject.toml 的 python_files 與 run_tests.py 不一致")
        for doc in ("AGENTS.md", "CLAUDE.md", "NOW.md"):
            text = _read_doc_with_at_imports(doc)
            self.assertIn("uanalyze-mcp/run_tests.py", text, f"{doc} 沒有指向單一測試入口")
            stale = sorted(set(re.findall(r"uanalyze-mcp/(test_[a-z_0-9]+\.py)", text)) - {"test_system_invariants.py"})
            self.assertEqual(stale, [], f"{doc} 還留著自己的一份測試清單，會跟 run_tests.py 漂移")

    def test_docs_document_fast_tier_and_full_gate_requirement(self):
        full_re = re.compile(r"python -X utf8 uanalyze-mcp/run_tests\.py(?:\s*$|[`#\r\n（])", re.MULTILINE)
        for doc in ("AGENTS.md", "CLAUDE.md", "README.md"):
            text = _read_doc_with_at_imports(doc)
            self.assertIn("python -X utf8 uanalyze-mcp/run_tests.py --fast", text, f"{doc} 缺少 --fast 快層指令說明")
            self.assertIsNotNone(full_re.search(text), f"{doc} 缺少不帶 --fast 的完整版 run_tests.py 指令")
            self.assertIn("開發中可用 `--fast`，提交／合併前仍必跑完整版 `run_tests.py`", text,
                          f"{doc} 缺少快層與提交／合併前必跑完整版的規範說明")
        self.assertFalse(parse_only("run_tests", ["--not-a-real-flag"])[0])
        seen_argvs: set[tuple[str, ...]] = set()
        for doc in DOCS:
            p = REPO / doc
            if not p.exists():
                continue
            text = _read_doc_with_at_imports(doc)
            for m in RUN_TESTS_CMD_RE.finditer(text):
                rest = re.split(r"\s+#", m.group(1))[0].strip()
                argv = shlex.split(rest)
                seen_argvs.add(tuple(argv))
                ok, why = parse_only("run_tests", argv)
                self.assertTrue(ok, f"{doc}: python -X utf8 uanalyze-mcp/run_tests.py {rest} → {why}")
        self.assertIn((), seen_argvs)
        self.assertIn(("--fast",), seen_argvs)

    def test_at_import_rejects_missing_or_outside_target(self):
        with mock.patch.object(Path, "read_text", return_value="@MISSING_DOC.md\n"):
            with self.assertRaises(AssertionError):
                _read_doc_with_at_imports("CLAUDE.md")


if __name__ == "__main__":
    unittest.main(verbosity=2)
