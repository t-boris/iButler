"""Unit tests for Codex usage extraction and capture in butler-core/workspace/lib/dispatch.py (DEC-004, DEC-009, REQ-003)."""
from __future__ import annotations

import dataclasses
import importlib.util
import io
import json
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

NEWS_VIDEO_ROOT = Path(__file__).resolve().parents[1]
if str(NEWS_VIDEO_ROOT) not in sys.path:
    sys.path.insert(0, str(NEWS_VIDEO_ROOT))

DISPATCH_PATH = Path(__file__).resolve().parents[2] / "butler-core" / "workspace" / "lib" / "dispatch.py"


@dataclasses.dataclass
class FakeEstimate:
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    estimated_usd: float


class FakeCostModule:
    """In-memory stand-in for workspace-butler/lib/cost.py that enforces float(estimated_usd)."""

    PRICING = {
        "anthropic/claude-haiku-4-5": (0.80, 4.00),
        "anthropic/claude-sonnet-4-6": (3.00, 15.00),
        "anthropic/claude-opus-4-7": (15.00, 75.00),
    }

    def __init__(self) -> None:
        self.logged: list[dict] = []

    def estimate(self, provider: str, model: str, input_tokens: int, output_tokens: int) -> FakeEstimate:
        key = f"{provider}/{model}" if "/" not in model else model
        in_rate, out_rate = self.PRICING.get(key, (0.0, 0.0))
        usd = (input_tokens / 1_000_000.0) * in_rate + (output_tokens / 1_000_000.0) * out_rate
        return FakeEstimate(provider, model, input_tokens, output_tokens, round(usd, 6))

    def log(self, est: FakeEstimate, *, job_kind: str = "", project_id: str = "", source: str = "internal") -> None:
        # Mirror legacy cost.py:81 which calls float(e.get("estimated_usd", 0)) and crashes on None.
        float(est.estimated_usd)
        self.logged.append({
            "job_kind": job_kind,
            "project_id": project_id,
            "source": source,
            **dataclasses.asdict(est),
        })


def _load_dispatch_module():
    fake_cost = FakeCostModule()
    fake_mod = types.ModuleType("lib.cost")
    fake_mod.Estimate = FakeEstimate
    fake_mod.estimate = fake_cost.estimate
    fake_mod.log = fake_cost.log

    import lib as news_video_lib  # type: ignore[import-not-found]

    had_cost = hasattr(news_video_lib, "cost")
    prev_cost = getattr(news_video_lib, "cost", None)
    spec = importlib.util.spec_from_file_location("butler_dispatch_under_test", DISPATCH_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with tempfile.TemporaryDirectory() as empty_home, \
         mock.patch.object(Path, "home", return_value=Path(empty_home)), \
         mock.patch.dict(sys.modules, {"lib.cost": fake_mod, spec.name: module}):
        setattr(news_video_lib, "cost", fake_mod)
        try:
            spec.loader.exec_module(module)
        finally:
            if had_cost:
                setattr(news_video_lib, "cost", prev_cost)
            else:
                delattr(news_video_lib, "cost")
    sys.modules[spec.name] = module
    return module


dispatch = _load_dispatch_module()


class ExtractCodexTokensTests(unittest.TestCase):
    def test_parses_standard_multiline_tokens_used(self) -> None:
        stderr = (
            "OpenAI Codex v0.167.0\n"
            "--------\n"
            "workdir: /tmp/demo\n"
            "tokens used\n"
            "55,127\n"
        )
        self.assertEqual(dispatch.extract_codex_tokens(stderr), 55127)

    def test_parses_inline_colon_format(self) -> None:
        self.assertEqual(dispatch.extract_codex_tokens("summary\ntokens used: 189,260\n"), 189260)
        self.assertEqual(dispatch.extract_codex_tokens("Tokens Used:\n  1,234,567\r\n"), 1234567)
        self.assertEqual(dispatch.extract_codex_tokens("tokens used 9876"), 9876)

    def test_takes_last_occurrence_when_multiple_present(self) -> None:
        text = "tokens used\n12,345\nmore output\ntokens used\n55,127\n"
        self.assertEqual(dispatch.extract_codex_tokens(text), 55127)

    def test_distinguishes_observed_zero_from_missing_none(self) -> None:
        zero_multiline = dispatch.extract_codex_tokens("tokens used\n0\n")
        self.assertIsNotNone(zero_multiline)
        self.assertEqual(zero_multiline, 0)

        zero_inline = dispatch.extract_codex_tokens("tokens used: 0")
        self.assertIsNotNone(zero_inline)
        self.assertEqual(zero_inline, 0)

        self.assertIsNone(dispatch.extract_codex_tokens(""))
        self.assertIsNone(dispatch.extract_codex_tokens("normal log output without usage\n"))
        self.assertIsNone(dispatch.extract_codex_tokens("tokens used\n"))
        self.assertIsNone(dispatch.extract_codex_tokens("tokens used: unknown"))
        self.assertIsNone(dispatch.extract_codex_tokens("tokens used: -5"))
        self.assertIsNone(dispatch.extract_codex_tokens("tokens used: 12.5"))

    def test_json_turn_completed_usage_fallback(self) -> None:
        jsonl = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t-1"}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1000, "output_tokens": 250}}),
        ])
        self.assertEqual(dispatch.extract_codex_tokens(jsonl), 1250)

        with_cached = json.dumps({
            "type": "turn.completed",
            "usage": {"input_tokens": 24763, "cached_input_tokens": 24448, "output_tokens": 122},
        })
        self.assertEqual(dispatch.extract_codex_tokens(with_cached), 24885)

        with_total = json.dumps({"type": "turn.completed", "usage": {"total_tokens": 900}})
        self.assertEqual(dispatch.extract_codex_tokens(with_total), 900)

        zero_json = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": 0}})
        self.assertEqual(dispatch.extract_codex_tokens(zero_json), 0)

        empty_usage_json = json.dumps({"type": "turn.completed", "usage": {}})
        self.assertIsNone(dispatch.extract_codex_tokens(empty_usage_json))

    def test_json_turn_completed_takes_last_valid_event(self) -> None:
        jsonl = "\n".join([
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 500, "output_tokens": 80}}),
        ])
        self.assertEqual(dispatch.extract_codex_tokens(jsonl), 580)


class DispatchHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.ws = self.root / "ws"
        self.project = self.root / "projects" / "demo"
        self.project.mkdir(parents=True)
        (self.ws / "state" / "dispatches").mkdir(parents=True)
        self.cost = FakeCostModule()
        self.notices: list[str] = []

    def make_script(self, name: str, body: str) -> Path:
        script = self.root / name
        script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        script.chmod(0o755)
        return script

    def patch_dispatch(self, *, codex_bin: Path | None = None, claude_bin: Path | None = None):
        patches = [
            mock.patch.object(dispatch, "WORKSPACE", self.ws),
            mock.patch.object(dispatch, "DISPATCH_ROOT", self.ws / "state" / "dispatches"),
            mock.patch.object(dispatch, "ALLOWED_PROJECT_ROOTS", [str(self.root / "projects")]),
            mock.patch.object(dispatch, "WAKE_FAIL_LOG", self.ws / "notify-failures.log"),
            mock.patch.object(dispatch, "cost_mod", self.cost),
            mock.patch.object(dispatch, "_notify", side_effect=self.notices.append),
            mock.patch.object(dispatch, "_wake_butler", return_value="skipped"),
            mock.patch.object(dispatch, "MONITOR_POLL", 0.05),
        ]
        if codex_bin is not None:
            patches.append(mock.patch.object(dispatch, "CODEX_BIN_CANDIDATES", [str(codex_bin)]))
        if claude_bin is not None:
            patches.append(mock.patch.object(dispatch, "CLAUDE_BIN", str(claude_bin)))
        return patches

    def run_monitor_case(
        self,
        *,
        dispatch_id: str,
        task_kind: str,
        backend: str,
        model: str,
        script_body: str,
    ) -> dict:
        d = self.ws / "state" / "dispatches" / dispatch_id
        d.mkdir(parents=True)
        (d / "output.log").touch()
        (d / "stderr.log").touch()
        (d / "meta.json").write_text(json.dumps({
            "dispatch_id": dispatch_id,
            "task_kind": task_kind,
            "backend": backend,
            "model": model,
            "project_path": str(self.project),
            "prompt": "do work",
            "timeout": 30,
            "chain_depth": 0,
            "started_at": "2026-12-08T10:00:00",
            "started_at_ts": int(time.time()),
            "status": "running",
            "monitor_pid": None,
        }), encoding="utf-8")
        bin_path = self.make_script(f"fake-{backend}", script_body)
        patches = self.patch_dispatch(
            codex_bin=bin_path if backend == "codex" else None,
            claude_bin=bin_path if backend == "claude" else None,
        )
        for p in patches:
            p.start()
        try:
            rc = dispatch._monitor(dispatch_id)
            self.assertEqual(rc, 0)
        finally:
            for p in reversed(patches):
                p.stop()
        return json.loads((d / "result.json").read_text(encoding="utf-8"))


class AsyncMonitorCodexUsageTests(DispatchHarness):
    def test_codex_monitor_captures_observed_tokens_from_stderr(self) -> None:
        result = self.run_monitor_case(
            dispatch_id="20261208-100001-aa1111",
            task_kind="architecture",
            backend="codex",
            model="gpt-6.1-sol",
            script_body=(
                "echo 'architecture plan complete'\n"
                "printf 'OpenAI Codex\\ntokens used\\n55,127\\n' >&2\n"
            ),
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["total_tokens"], 55127)
        self.assertEqual(result["usage_status"], "observed")
        self.assertEqual(result["usage_source"], "codex_stderr")
        self.assertEqual(result["cost_status"], "unavailable")
        self.assertIsNone(result["estimated_cost_usd"])
        self.assertIsNone(result["input_tokens"])
        self.assertIsNone(result["output_tokens"])
        self.assertEqual(self.cost.logged, [])
        self.assertEqual(len(self.notices), 1)
        self.assertNotIn("~$", self.notices[0])

        # CLI status/wait formatting must not crash when estimated_cost_usd is None.
        out = io.StringIO()
        with mock.patch.object(dispatch, "DISPATCH_ROOT", self.ws / "state" / "dispatches"), redirect_stdout(out):
            self.assertEqual(dispatch._main(["status", "20261208-100001-aa1111"]), 0)
            self.assertEqual(dispatch._main(["wait", "20261208-100001-aa1111", "5"]), 0)
        rendered = out.getvalue()
        self.assertIn("unavailable", rendered)
        self.assertIn("55,127 total", rendered)

    def test_codex_monitor_records_observed_zero_distinct_from_missing(self) -> None:
        result = self.run_monitor_case(
            dispatch_id="20261208-100002-aa2222",
            task_kind="architecture",
            backend="codex",
            model="gpt-6.1-sol",
            script_body="printf 'tokens used\\n0\\n' >&2\n",
        )
        self.assertEqual(result["total_tokens"], 0)
        self.assertEqual(result["usage_status"], "observed")
        self.assertEqual(result["usage_source"], "codex_stderr")
        self.assertEqual(result["cost_status"], "unavailable")
        self.assertIsNone(result["estimated_cost_usd"])
        self.assertEqual(self.cost.logged, [])

    def test_codex_monitor_marks_missing_usage_without_defaulting_to_zero(self) -> None:
        result = self.run_monitor_case(
            dispatch_id="20261208-100003-aa3333",
            task_kind="documentation",
            backend="codex",
            model="gpt-6.1-sol",
            script_body="echo 'finished'\necho 'stderr without usage' >&2\n",
        )
        self.assertIsNone(result["total_tokens"])
        self.assertEqual(result["usage_status"], "missing")
        self.assertIsNone(result["usage_source"])
        self.assertEqual(result["cost_status"], "unavailable")
        self.assertIsNone(result["estimated_cost_usd"])
        self.assertIsNone(result["input_tokens"])
        self.assertIsNone(result["output_tokens"])
        self.assertEqual(self.cost.logged, [])

    def test_codex_monitor_falls_back_to_output_log_json_breakdown(self) -> None:
        event = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1200, "output_tokens": 340}})
        result = self.run_monitor_case(
            dispatch_id="20261208-100004-aa4444",
            task_kind="architecture",
            backend="codex",
            model="gpt-6.1-sol",
            script_body=f"echo '{event}'\n",
        )
        self.assertEqual(result["total_tokens"], 1540)
        self.assertEqual(result["input_tokens"], 1200)
        self.assertEqual(result["output_tokens"], 340)
        self.assertEqual(result["usage_status"], "observed")
        self.assertEqual(result["usage_source"], "codex_output")
        self.assertEqual(result["cost_status"], "unavailable")
        self.assertIsNone(result["estimated_cost_usd"])
        self.assertEqual(self.cost.logged, [])

    def test_claude_monitor_behavior_remains_intact(self) -> None:
        event = json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "total_cost_usd": 1.25,
            "usage": {"input_tokens": 100, "output_tokens": 50},
            "result": "all good",
        })
        result = self.run_monitor_case(
            dispatch_id="20261208-100005-bb1111",
            task_kind="review",
            backend="claude",
            model="claude-sonnet-5",
            script_body=f"echo '{event}'\n",
        )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["estimated_cost_usd"], 1.25)
        self.assertEqual(result["input_tokens"], 100)
        self.assertEqual(result["output_tokens"], 50)
        self.assertEqual(result["total_tokens"], 150)
        self.assertEqual(result["usage_status"], "observed")
        self.assertEqual(result["cost_status"], "estimate")
        self.assertEqual(len(self.cost.logged), 1)
        self.assertEqual(self.cost.logged[0]["estimated_usd"], 1.25)
        self.assertEqual(self.cost.logged[0]["source"], "dispatch:claude")

    def test_claude_monitor_missing_usage_marks_missing_and_unavailable(self) -> None:
        result = self.run_monitor_case(
            dispatch_id="20261208-100006-bb2222",
            task_kind="review",
            backend="claude",
            model="claude-sonnet-5",
            script_body="echo 'plain output without json result'\n",
        )
        self.assertEqual(result["estimated_cost_usd"], 0.0)
        self.assertEqual(result["input_tokens"], 0)
        self.assertEqual(result["output_tokens"], 0)
        self.assertIsNone(result["total_tokens"])
        self.assertEqual(result["usage_status"], "missing")
        self.assertEqual(result["cost_status"], "unavailable")
        self.assertEqual(self.cost.logged, [])


class SyncDispatchCodexUsageTests(DispatchHarness):
    def run_sync(self, *, task_kind: str, backend: str, model: str, script_body: str):
        bin_path = self.make_script(f"fake-sync-{backend}", script_body)
        patches = self.patch_dispatch(
            codex_bin=bin_path if backend == "codex" else None,
            claude_bin=bin_path if backend == "claude" else None,
        )
        for p in patches:
            p.start()
        try:
            return dispatch.dispatch(
                task_kind,
                str(self.project),
                "do sync work",
                backend_override=backend,
                model_override=model,
                timeout=30,
            )
        finally:
            for p in reversed(patches):
                p.stop()

    def test_sync_codex_observed_usage(self) -> None:
        res = self.run_sync(
            task_kind="architecture",
            backend="codex",
            model="gpt-6.1-sol",
            script_body="echo 'design output'\nprintf 'tokens used\\n189,260\\n' >&2\n",
        )
        as_dict = dataclasses.asdict(res)
        self.assertTrue(res.success)
        self.assertEqual(as_dict["total_tokens"], 189260)
        self.assertEqual(as_dict["usage_status"], "observed")
        self.assertEqual(as_dict["usage_source"], "codex_stderr")
        self.assertEqual(as_dict["cost_status"], "unavailable")
        self.assertIsNone(as_dict["estimated_cost_usd"])
        self.assertIsNone(as_dict["input_tokens"])
        self.assertIsNone(as_dict["output_tokens"])
        self.assertEqual(self.cost.logged, [])

    def test_sync_codex_missing_usage(self) -> None:
        res = self.run_sync(
            task_kind="architecture",
            backend="codex",
            model="gpt-6.1-sol",
            script_body="echo 'design output'\necho 'no token count' >&2\n",
        )
        as_dict = dataclasses.asdict(res)
        self.assertTrue(res.success)
        self.assertIsNone(as_dict["total_tokens"])
        self.assertEqual(as_dict["usage_status"], "missing")
        self.assertIsNone(as_dict["usage_source"])
        self.assertEqual(as_dict["cost_status"], "unavailable")
        self.assertIsNone(as_dict["estimated_cost_usd"])
        self.assertIsNone(as_dict["input_tokens"])
        self.assertIsNone(as_dict["output_tokens"])
        self.assertEqual(self.cost.logged, [])

    def test_sync_codex_stdout_json_fallback(self) -> None:
        event = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 500, "output_tokens": 150}})
        res = self.run_sync(
            task_kind="architecture",
            backend="codex",
            model="gpt-6.1-sol",
            script_body=f"echo '{event}'\n",
        )
        self.assertEqual(res.total_tokens, 650)
        self.assertEqual(res.input_tokens, 500)
        self.assertEqual(res.output_tokens, 150)
        self.assertEqual(res.usage_status, "observed")
        self.assertEqual(res.usage_source, "codex_output")
        self.assertEqual(res.cost_status, "unavailable")
        self.assertIsNone(res.estimated_cost_usd)
        self.assertEqual(self.cost.logged, [])

    def test_sync_codex_cli_handles_none_cost_without_crashing(self) -> None:
        bin_path = self.make_script("fake-cli-codex", "echo 'ok'\nprintf 'tokens used\\n42\\n' >&2\n")
        patches = self.patch_dispatch(codex_bin=bin_path)
        patches.append(mock.patch.object(dispatch, "core_switched", return_value=False))
        for p in patches:
            p.start()
        out, err = io.StringIO(), io.StringIO()
        try:
            with redirect_stdout(out), redirect_stderr(err):
                rc = dispatch._main(["architecture", "--project", str(self.project), "--prompt", "hi"])
        finally:
            for p in reversed(patches):
                p.stop()
        self.assertEqual(rc, 0)
        self.assertIn("cost=unavailable", err.getvalue())

    def test_sync_claude_behavior_remains_intact(self) -> None:
        payload = json.dumps({
            "result": "sync done",
            "usage": {"input_tokens": 1000, "output_tokens": 200},
        })
        res = self.run_sync(
            task_kind="review",
            backend="claude",
            model="claude-sonnet-4-6",
            script_body=f"echo '{payload}'\n",
        )
        self.assertTrue(res.success)
        self.assertEqual(res.stdout, "sync done")
        self.assertEqual(res.input_tokens, 1000)
        self.assertEqual(res.output_tokens, 200)
        self.assertEqual(res.total_tokens, 1200)
        self.assertEqual(res.usage_status, "observed")
        self.assertEqual(res.cost_status, "estimate")
        self.assertAlmostEqual(res.estimated_cost_usd, 0.006, places=6)
        self.assertEqual(len(self.cost.logged), 1)
        self.assertEqual(self.cost.logged[0]["source"], "dispatch:claude")

    def test_sync_claude_missing_usage_marks_missing_and_unavailable(self) -> None:
        res = self.run_sync(
            task_kind="review",
            backend="claude",
            model="claude-sonnet-4-6",
            script_body="echo 'not json'\n",
        )
        self.assertEqual(res.estimated_cost_usd, 0.0)
        self.assertEqual(res.input_tokens, 0)
        self.assertEqual(res.output_tokens, 0)
        self.assertIsNone(res.total_tokens)
        self.assertEqual(res.usage_status, "missing")
        self.assertEqual(res.cost_status, "unavailable")
        self.assertEqual(self.cost.logged, [])


if __name__ == "__main__":
    unittest.main()
