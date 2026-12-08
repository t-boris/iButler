"""REQ-003 / I-8 regression guard: tests must run against tracked repository sources, never live workspaces.

Scans every test file under ``implementation/*/tests/`` and ``implementation/butler-core/workspace/tests/``
and fails if any test:
  - skips on a missing live ``~/.openclaw/workspace-*`` (or ``~/.openclaw/extensions/whatsapp/dist``),
  - loads code-under-test or policies from live ``~/.openclaw/workspace-{butler,bamberg-news,tetyana-dyck}``,
  - binds a test runner to host-only ``WORKSPACE_PYTHON`` / ``AMBIENT_PYTHON`` or ``/opt/miniconda3``, or
  - references the removed ``news-video/live-patches`` directory.
"""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from support import REPO_ROOT

THIS_FILE = Path(__file__).resolve()
LIVE_WORKSPACES = (
    "workspace-butler",
    "workspace-bamberg-news",
    "workspace-tetyana-dyck",
)
LIVE_CODE_SUBPATHS = ("lib/", "bin/", "policies/", "docs/", "AGENTS.md", "CLAUDE.md", "tetyana-pr")
SKIP_REASON_RE = re.compile(
    r"butler workspace|private workspace|local butler dispatcher|private inbox|whatsapp extension",
    re.I,
)
JS_COMMENT_RE = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/")
JS_LIVE_HOME_RE = re.compile(
    r"homedir\s*\(\s*\)[^;\n]*(?:workspace-(?:butler|bamberg-news|tetyana-dyck)|\.openclaw/extensions/whatsapp)",
)
JS_SKIP_RE = re.compile(r"skip\s*:[^,\n}]*(?:INSTALLED_|workspace-(?:butler|bamberg-news|tetyana-dyck)|private )", re.I)


def iter_test_files() -> list[Path]:
    roots = [
        *sorted((REPO_ROOT / "implementation").glob("*/tests")),
        REPO_ROOT / "implementation/butler-core/workspace/tests",
    ]
    files: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.suffix not in {".py", ".mjs", ".js"}:
                continue
            resolved = path.resolve()
            if resolved == THIS_FILE or resolved in seen:
                continue
            seen.add(resolved)
            files.append(resolved)
    return files


def _is_path_home_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "home"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "Path"
    )


def _path_chain_parts(node: ast.AST) -> tuple[bool, list[str]]:
    """If ``node`` is a ``Path.home() / ...`` or ``Path("~/.openclaw/...")`` chain, return ``(True, literal_parts)``."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        is_home, left_parts = _path_chain_parts(node.left)
        if not is_home:
            return False, []
        if isinstance(node.right, ast.Constant) and isinstance(node.right.value, str):
            return True, [*left_parts, node.right.value]
        return True, left_parts
    if _is_path_home_call(node):
        return True, []
    if isinstance(node, ast.Call):
        func_name = node.func.id if isinstance(node.func, ast.Name) else (
            node.func.attr if isinstance(node.func, ast.Attribute) else ""
        )
        if func_name in {"Path", "expanduser"} and node.args:
            arg0 = node.args[0]
            if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                text = arg0.value
                if text.startswith("~") or text.startswith("/Users/"):
                    return True, [text]
    return False, []


def _mentions_live_workspace(parts: list[str]) -> str | None:
    joined = "/".join(parts)
    for ws in LIVE_WORKSPACES:
        if ws in joined:
            return ws
    return None


def _is_docstring_expr(node: ast.AST, parent: ast.AST | None) -> bool:
    if not isinstance(node, ast.Expr):
        return False
    if not (isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)):
        return False
    if isinstance(parent, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return bool(parent.body) and parent.body[0] is node
    return False


def _is_assert_equal_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"assertEqual", "assertNotEqual", "assertIn", "assertNotIn"}
    )


def _is_canary_stat_function(ancestors: list[ast.AST]) -> bool:
    """Allow read-free stat-only anti-leak canaries (never reading live code-under-test)."""
    for anc in ancestors:
        if isinstance(anc, ast.FunctionDef) and "audit" in anc.name and "stat" in anc.name:
            return True
    return False


def check_python_source(source: str, label: str) -> list[str]:
    tree = ast.parse(source, filename=label)
    violations: list[str] = []

    def visit(node: ast.AST, ancestors: list[ast.AST]) -> None:
        parent = ancestors[-1] if ancestors else None
        if _is_docstring_expr(node, parent):
            return

        # 1. Forbid calling require_files(...) anywhere in tests.
        if isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id == "require_files":
                violations.append(f"{label}:{node.lineno}: calls deprecated require_files() skip helper")
            if isinstance(fn, ast.Attribute) and fn.attr in {"skipUnless", "skipIf"}:
                snippet = ast.unparse(node)
                if (
                    any(ws in snippet for ws in LIVE_WORKSPACES)
                    or SKIP_REASON_RE.search(snippet)
                    or "WORKSPACE_PYTHON" in snippet
                    or "AMBIENT_PYTHON" in snippet
                ):
                    violations.append(f"{label}:{node.lineno}: skips test on live workspace/host dependency: {snippet}")
            if isinstance(fn, ast.Attribute) and fn.attr == "SkipTest":
                snippet = ast.unparse(node)
                if SKIP_REASON_RE.search(snippet) or any(ws in snippet for ws in LIVE_WORKSPACES):
                    violations.append(f"{label}:{node.lineno}: raises SkipTest on live workspace: {snippet}")

        # 2. Forbid importing butler_ambient.components.WORKSPACE as a test fixture source.
        if isinstance(node, ast.ImportFrom) and node.module == "butler_ambient.components":
            if any(alias.name == "WORKSPACE" for alias in node.names):
                violations.append(f"{label}:{node.lineno}: imports live butler_ambient.components.WORKSPACE")

        # 3. Forbid binding module constants to host-only WORKSPACE_PYTHON / AMBIENT_PYTHON.
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Attribute):
            if node.value.attr in {"WORKSPACE_PYTHON", "AMBIENT_PYTHON"}:
                violations.append(f"{label}:{node.lineno}: binds test runner to host-only {node.value.attr}")

        # 4. Forbid references to removed news-video/live-patches path.
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "live-patches" in node.value:
            violations.append(f"{label}:{node.lineno}: references removed live-patches path")

        # 5. Forbid constructing live ~/.openclaw/workspace-* paths outside synthetic assertions and stat canaries.
        is_home_chain, parts = _path_chain_parts(node)
        if is_home_chain:
            ws = _mentions_live_workspace(parts)
            if ws is not None:
                # Only report the outermost path-division node, not each sub-expression.
                parent_is_div = isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Div) and parent.left is node
                if not parent_is_div:
                    in_assert = any(_is_assert_equal_call(anc) for anc in ancestors)
                    joined = "/".join(parts)
                    reads_code = any(sub in joined for sub in LIVE_CODE_SUBPATHS)
                    is_stat_canary = _is_canary_stat_function(ancestors) and not reads_code
                    if not in_assert and not is_stat_canary:
                        violations.append(
                            f"{label}:{node.lineno}: constructs live workspace path ({ws}): {ast.unparse(node)}"
                        )

        next_ancestors = [*ancestors, node]
        for child in ast.iter_child_nodes(node):
            visit(child, next_ancestors)

    visit(tree, [])
    return violations


def check_js_source(source: str, label: str) -> list[str]:
    stripped = JS_COMMENT_RE.sub("", source)
    violations: list[str] = []
    for lineno, line in enumerate(stripped.splitlines(), start=1):
        if JS_LIVE_HOME_RE.search(line):
            violations.append(f"{label}:{lineno}: reads live ~/.openclaw path via homedir(): {line.strip()}")
        if JS_SKIP_RE.search(line):
            violations.append(f"{label}:{lineno}: skips test on live workspace/extension: {line.strip()}")
        if "/opt/miniconda3" in line:
            violations.append(f"{label}:{lineno}: hardcodes host-specific /opt/miniconda3 interpreter")
    return violations


class NoLiveWorkspaceReadsTest(unittest.TestCase):
    def test_no_test_file_reads_or_skips_on_live_workspaces(self):
        test_files = iter_test_files()
        self.assertGreater(len(test_files), 20, "expected repository test suites to be discovered")
        violations: list[str] = []
        for path in test_files:
            rel = str(path.relative_to(REPO_ROOT))
            text = path.read_text(encoding="utf-8")
            if path.suffix == ".py":
                violations.extend(check_python_source(text, rel))
            else:
                violations.extend(check_js_source(text, rel))
        self.assertEqual(violations, [], "Live-workspace test violations found:\n" + "\n".join(violations))

    def test_guard_catches_live_workspace_regressions_and_allows_benign_patterns(self):
        bad_py = "\n".join([
            'from pathlib import Path',
            'import unittest',
            'INSTALLED = Path.home() / ".openclaw/workspace-butler"',
            'BAMBERG = Path.home() / ".openclaw" / "workspace-bamberg-news" / "lib/news_video.py"',
            'TETYANA = Path.home() / ".openclaw/workspace-tetyana-dyck/bin/tetyana-pr"',
            'PYTHON = workspace_adapters.WORKSPACE_PYTHON',
            '@unittest.skipUnless((INSTALLED / "lib/dispatch.py").is_file(), "Butler workspace not installed")',
            'class Bad(unittest.TestCase):',
            '    def test_x(self):',
            '        require_files(INSTALLED / "lib/vault.py")',
            '        p = Path("news-video/live-patches/lib/dispatch.py")',
        ])
        py_violations = check_python_source(bad_py, "bad.py")
        self.assertGreaterEqual(len(py_violations), 7, py_violations)

        good_py = "\n".join([
            '"""Docstring mentioning ~/.openclaw/workspace-butler and live-patches."""',
            'from pathlib import Path',
            'import unittest',
            'class Good(unittest.TestCase):',
            '    def test_default_path_constant(self):',
            '        self.assertEqual(mod.DEFAULT_WORKSPACE, Path.home() / ".openclaw" / "workspace-butler")',
            '    def test_string_replace(self):',
            '        src = src.replace(\'WORKSPACE = Path.home() / ".openclaw" / "workspace-butler"\', "WORKSPACE = x")',
            '        tmp = self.home / ".openclaw/workspace-butler/state/dispatches"',
        ])
        self.assertEqual(check_python_source(good_py, "good.py"), [])

        bad_js = "\n".join([
            'const INSTALLED_INBOX = join(homedir(), ".openclaw/workspace-butler/lib/inbox.py");',
            'const PY = existsSync("/opt/miniconda3/bin/python3") ? "/opt/miniconda3/bin/python3" : "python3";',
            'test("x", { skip: !existsSync(INSTALLED_INBOX) && "private inbox" }, () => {});',
        ])
        self.assertEqual(len(check_js_source(bad_js, "bad.mjs")), 3)

        good_js = "\n".join([
            '// comment mentioning homedir() workspace-butler',
            'const logPath = path.join(tmp, "workspace-tetyana-dyck/state/ci-deploy-events.jsonl");',
        ])
        self.assertEqual(check_js_source(good_js, "good.mjs"), [])


if __name__ == "__main__":
    unittest.main()
