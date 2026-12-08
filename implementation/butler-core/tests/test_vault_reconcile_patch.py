"""BUG-044: vault reconciliation must not treat a later edit of the target as "not applied"
and re-apply stale content over it.

The library-side fix is tracked in ``implementation/butler-core/workspace/lib/vault.py``
and also ships as an assertion-guarded patch (``workspace/patches/vault_reconcile_preimage.py``),
paired with handling and defense-in-depth in ``VaultAdapter.reconcile``.

Both pure unit tests and end-to-end harness tests run against temporary copies of the
tracked repository ``workspace/lib/vault.py`` and never touch live files or the live vault.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from butler_core.adapters.base import DONE, NOT_DONE, UNKNOWN
from butler_core.adapters.vault import KnowledgeAdapter, VaultAdapter
from butler_core.service import Core

from support import TRACKED_WORKSPACE, CoreCase, assert_tracked_files
from test_dispatch import substitute_any
from test_knowledge import knowledge_config

PYTHON = Path(sys.executable)

PATCH_FILE = Path(__file__).resolve().parents[1] / "workspace/patches/vault_reconcile_preimage.py"
_spec = importlib.util.spec_from_file_location("vault_reconcile_preimage", PATCH_FILE)
patch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(patch)

DELETE_PATCH_FILE = Path(__file__).resolve().parents[1] / "workspace/patches/vault_delete_managed_by.py"
_del_spec = importlib.util.spec_from_file_location("vault_delete_managed_by", DELETE_PATCH_FILE)
delete_patch = importlib.util.module_from_spec(_del_spec)
_del_spec.loader.exec_module(delete_patch)

STUB = "---\ntype: research-queue\nmanaged_by: ai-butler\nstatus: queued\n---\n# Тема\n"


def unpatched(text):
    """The installed library as it was before BUG-044, whether or not it has been patched since."""
    return patch.revert(text)


class VaultAdapterReconcileTest(unittest.TestCase):
    """Pure unit tests for VaultAdapter.reconcile; need nothing installed."""

    def operation(self, kind="edit", rel_path="Daily Notes/2026-10-25.md"):
        return {"params": {"spec": "/ws/state/core-writes/abc.json", "sha256": "ab" * 32,
                           "rel_path": rel_path, "kind": kind}}

    def reconcile_payload(self, payload, kind="edit"):
        stdout = payload if isinstance(payload, str) else json.dumps(payload)
        completed = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
        adapter = VaultAdapter("/ws", "python3", "/usr/bin", run=lambda *a, **k: completed)
        return adapter.reconcile(self.operation(kind=kind))

    def test_applied_true_returns_done(self):
        outcome, evidence = self.reconcile_payload({"applied": True}, kind="edit")
        self.assertEqual(outcome, DONE)
        self.assertEqual(evidence["receipt"], "vault:edit:Daily Notes/2026-10-25.md@reconciled")
        self.assertEqual(evidence["result"], {"path": "Daily Notes/2026-10-25.md", "evidence": "content present"})

    def test_unknown_flag_returns_unknown_with_reason_and_truncates(self):
        outcome, evidence = self.reconcile_payload(
            {"applied": False, "unknown": True, "reason": "target changed since spec was created"}, kind="create")
        self.assertEqual(outcome, UNKNOWN)
        self.assertEqual(evidence["reason"], "target changed since spec was created")

        long_reason = "x" * 240
        outcome, evidence = self.reconcile_payload({"applied": False, "unknown": True, "reason": long_reason}, kind="create")
        self.assertEqual(outcome, UNKNOWN)
        self.assertEqual(len(evidence["reason"]), 160)

        outcome, evidence = self.reconcile_payload({"applied": False, "unknown": True, "reason": "   "}, kind="create")
        self.assertEqual((outcome, evidence["reason"]), (UNKNOWN, "vault target no longer matches pre-image"))

    def test_pre_image_matches_false_returns_unknown_even_without_unknown_flag(self):
        outcome, evidence = self.reconcile_payload({"applied": False, "pre_image_matches": False}, kind="create")
        self.assertEqual((outcome, evidence["reason"]), (UNKNOWN, "vault target no longer matches pre-image"))

        outcome, evidence = self.reconcile_payload(
            {"applied": False, "pre_image_matches": False, "reason": "owner edited note"}, kind="edit")
        self.assertEqual((outcome, evidence["reason"]), (UNKNOWN, "owner edited note"))

    def test_pre_image_matches_true_returns_not_done(self):
        for kind in ("create", "edit"):
            with self.subTest(kind=kind):
                outcome, evidence = self.reconcile_payload({"applied": False, "pre_image_matches": True}, kind=kind)
                self.assertEqual((outcome, evidence), (NOT_DONE, {}))

    def test_unpatched_edit_bare_applied_false_returns_unknown(self):
        outcome, evidence = self.reconcile_payload({"applied": False}, kind="edit")
        self.assertEqual(outcome, UNKNOWN)
        self.assertEqual(evidence["reason"], "vault edit target does not match spec and pre-image was not verified")

    def test_unpatched_create_append_and_delete_bare_false_return_not_done(self):
        for kind in ("create", "append", "delete"):
            with self.subTest(kind=kind):
                outcome, evidence = self.reconcile_payload({"applied": False}, kind=kind)
                self.assertEqual((outcome, evidence), (NOT_DONE, {}))

    def test_non_dict_json_payload_returns_unknown(self):
        for raw in ("null", "[]", "123"):
            with self.subTest(raw=raw):
                outcome, evidence = self.reconcile_payload(raw, kind="create")
                self.assertEqual((outcome, evidence["reason"]), (UNKNOWN, "vault check answered without a record"))


class PatchScriptTest(unittest.TestCase):
    """Pure unit tests for vault_reconcile_preimage.py on a synthetic source; need nothing installed."""

    HUNK_WRITE_SPEC, HUNK_CORE_CHECK = (pair[0] for pair in patch.HUNKS)
    SOURCE = (
        "from __future__ import annotations\n"
        "import datetime as dt\n"
        "import hashlib\n"
        "import json\n"
        "from pathlib import Path\n"
        "from typing import Optional\n"
        "CORE_WRITES_DIR = Path('/tmp/unused-core-writes')\n"
        "VAULT_ROOT = Path('/tmp/unused-vault')\n"
        "class PolicyError(Exception): pass\n"
        "class VaultPathError(Exception): pass\n"
        "def _resolve_in_vault(rel_path: str) -> Path:\n"
        "    root = VAULT_ROOT.resolve()\n"
        "    target = (root / rel_path).resolve()\n"
        "    try:\n"
        "        target.relative_to(root)\n"
        "    except ValueError:\n"
        "        raise VaultPathError(f'path escapes vault: {rel_path}')\n"
        "    return target\n"
        "def _spec_digest(kind: str, rel_path: str, content: str) -> str:\n"
        "    return hashlib.sha256(f'{kind}\\n{rel_path}\\n'.encode() + content.encode()).hexdigest()\n"
        + HUNK_WRITE_SPEC
        + "def read_spec(path: str, sha256: str) -> dict:\n"
        "    spec = Path(path)\n"
        "    if not spec.is_file() or spec.resolve().parent != CORE_WRITES_DIR.resolve():\n"
        "        raise VaultPathError(f'no such spec: {path}')\n"
        "    value = json.loads(spec.read_text())\n"
        "    if _spec_digest(value['kind'], value['rel_path'], value['content']) != sha256:\n"
        "        raise PolicyError('spec checksum mismatch')\n"
        "    return value\n"
        + HUNK_CORE_CHECK
    )

    def test_patch_compiles_and_is_idempotent(self):
        once = patch.apply_patch(self.SOURCE)
        compile(once, "vault.py", "exec")
        self.assertEqual(patch.state(once), "patched")
        self.assertEqual(patch.apply_patch(once), once)

    def test_revert_restores_the_original_text(self):
        self.assertEqual(patch.revert(patch.apply_patch(self.SOURCE)), self.SOURCE)
        self.assertEqual(patch.revert(self.SOURCE), self.SOURCE)

    def test_changed_shape_is_refused_and_nothing_is_written(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "vault.py"
            changed = self.SOURCE.replace('return {"applied": current == value["content"]}',
                                          'return {"applied": current.strip() == value["content"].strip()}')
            target.write_text(changed)
            with self.assertRaises(patch.UnexpectedShape):
                patch.write_patched(target)
            self.assertEqual(target.read_text(), changed)
            self.assertEqual([p.name for p in Path(folder).iterdir()], ["vault.py"])      # no backup, no temp file
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(patch.main(["--target", str(target), "--apply"]), 2)

    def test_a_partly_patched_file_is_refused(self):
        for index, (old, new) in enumerate(patch.HUNKS):
            with self.subTest(only_hunk=index):
                half = self.SOURCE.replace(old, new)
                with self.assertRaises(patch.UnexpectedShape):
                    patch.state(half)
                with self.assertRaises(patch.UnexpectedShape):
                    patch.apply_patch(half)

    def test_apply_keeps_a_pristine_backup_and_never_overwrites_one(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "vault.py"
            target.write_text(self.SOURCE)
            target.chmod(0o640)
            today = dt.date(2026, 12, 7)
            backup = patch.write_patched(target, today=today)
            self.assertEqual(backup.name, "vault.py.bak-bug044-2026-12-07")
            self.assertEqual(backup.read_text(), self.SOURCE)
            self.assertEqual(patch.state(target.read_text()), "patched")
            self.assertEqual(target.stat().st_mode & 0o777, 0o640)
            self.assertIsNone(patch.write_patched(target, today=today))     # already patched: nothing to do
            target.write_text(self.SOURCE)
            with self.assertRaises(patch.UnexpectedShape):                  # same-day backup exists
                patch.write_patched(target, today=today)

    def test_command_line_check_is_read_only(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "vault.py"
            target.write_text(self.SOURCE)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(patch.main(["--target", str(target)]), 1)
            self.assertEqual(target.read_text(), self.SOURCE)
            target.write_text(patch.apply_patch(self.SOURCE))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(patch.main(["--target", str(target)]), 0)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(patch.main(["--target", str(Path(folder) / "missing.py")]), 2)

    def test_synthetic_patched_functions_cover_all_preimage_branches(self):
        """Executes the patched write_spec/core_check directly in a temp dir so CI tests the behavior without ~/.openclaw."""
        ns = {}
        exec(compile(patch.apply_patch(self.SOURCE), "vault.py", "exec"), ns)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ns["VAULT_ROOT"] = root / "vault"
            ns["CORE_WRITES_DIR"] = root / "core-writes"
            ns["VAULT_ROOT"].mkdir()

            # 1. create on absent file -> pre_image exists=False
            spec, digest = ns["write_spec"]("create", "note.md", "# spec\n", action="allow", reason="t",
                                            ensure_newline=True, meta={})
            self.assertEqual(json.loads(spec.read_text())["pre_image"], {"exists": False, "sha256": None})
            self.assertEqual(ns["core_check"](str(spec), digest), {"applied": False, "pre_image_matches": True})
            (ns["VAULT_ROOT"] / "note.md").write_text("# spec\n")
            self.assertEqual(ns["core_check"](str(spec), digest), {"applied": True})
            (ns["VAULT_ROOT"] / "note.md").write_text("# owner edit\n")
            changed = ns["core_check"](str(spec), digest)
            self.assertEqual((changed["applied"], changed["pre_image_matches"], changed["unknown"]), (False, False, True))

            # 2. edit on existing file -> pre_image captures sha256
            (ns["VAULT_ROOT"] / "note.md").write_text("v1\n")
            spec2, digest2 = ns["write_spec"]("edit", "note.md", "v2\n", action="allow", reason="t",
                                              ensure_newline=True, meta={})
            self.assertEqual(json.loads(spec2.read_text())["pre_image"],
                             {"exists": True, "sha256": hashlib.sha256(b"v1\n").hexdigest()})
            self.assertEqual(ns["core_check"](str(spec2), digest2), {"applied": False, "pre_image_matches": True})
            (ns["VAULT_ROOT"] / "note.md").write_text("v2\n")
            self.assertEqual(ns["core_check"](str(spec2), digest2), {"applied": True})
            (ns["VAULT_ROOT"] / "note.md").write_text("v3\n")
            changed2 = ns["core_check"](str(spec2), digest2)
            self.assertEqual((changed2["applied"], changed2["pre_image_matches"], changed2["unknown"]), (False, False, True))

            # 3. legacy specs (pre_image removed)
            data = json.loads(spec.read_text())
            data.pop("pre_image")
            spec.write_text(json.dumps(data))
            (ns["VAULT_ROOT"] / "note.md").write_text("# modified\n")
            self.assertTrue(ns["core_check"](str(spec), digest)["unknown"])
            (ns["VAULT_ROOT"] / "note.md").unlink()
            self.assertEqual(ns["core_check"](str(spec), digest), {"applied": False, "pre_image_matches": True})

            # 4. path escape raises VaultPathError
            with self.assertRaises(ns["VaultPathError"]):
                ns["write_spec"]("create", "../outside.md", "x", action="allow", reason="t",
                                 ensure_newline=True, meta={})

    def test_the_installed_library_has_the_shape_the_patch_expects(self):
        vault_file = TRACKED_WORKSPACE / "lib/vault.py"
        assert_tracked_files(vault_file)
        text = vault_file.read_text()
        self.assertEqual(patch.state(text), "patched")
        self.assertEqual(patch.apply_patch(patch.revert(text)), text)
        # Orthogonality with BUG-035: patching BUG-044 leaves BUG-035's state intact.
        before_bug035 = delete_patch.state(text)
        after_bug044 = patch.apply_patch(text)
        self.assertEqual(delete_patch.state(after_bug044), before_bug035)


class VaultReconcileHarnessTest(CoreCase):
    """End-to-end reconciliation through Operations + VaultAdapter + temporary copies of tracked lib/vault.py."""

    def setUp(self):
        assert_tracked_files(TRACKED_WORKSPACE / "lib/vault.py", TRACKED_WORKSPACE / "policies/write.yaml")
        super().setUp()
        self.activate(knowledge_config())

    def make_core(self, **kwargs):
        self.ws = (self.tmp / "ws").resolve()
        self.vault_root = (self.tmp / "vault").resolve()
        self.private_home = (self.tmp / "home").resolve()
        (self.ws / "lib").mkdir(parents=True)
        (self.ws / "policies").mkdir()
        (self.ws / "state").mkdir()
        self.private_home.mkdir()
        (self.vault_root / "Daily Notes").mkdir(parents=True)
        (self.vault_root / "Research/To Research").mkdir(parents=True)
        self._base_source = substitute_any(
            (TRACKED_WORKSPACE / "lib/vault.py").read_text(),
            (
                'WORKSPACE = Path.home() / ".openclaw" / "workspace-butler"',
                'WORKSPACE = Path("/Users/boris/.openclaw/workspace-butler")',
            ),
            f'WORKSPACE = Path("{self.ws}")',
        )
        (self.ws / "lib/vault.py").write_text(patch.apply_patch(unpatched(self._base_source)))
        policy = substitute_any(
            (TRACKED_WORKSPACE / "policies/write.yaml").read_text(),
            ("  path: ~/Documents/KnowledgeDB", "  path: /Users/boris/Documents/KnowledgeDB"),
            f"  path: {self.vault_root}",
        )
        (self.ws / "policies/write.yaml").write_text(policy)
        (self.ws / "lib/__init__.py").write_text("")
        self.vault = VaultAdapter(self.ws, PYTHON, os.environ.get("PATH", "/usr/bin:/bin"),
                                  {"TMPDIR": "/tmp", "HOME": str(self.private_home)})
        return Core(self.tmp / "state", adapters={"test": self.adapter, "vault": self.vault, "knowledge": KnowledgeAdapter()},
                    transports={"telegram:butler": self.transport}, clock=self.clock, reserve=0)

    def use_patched(self, patched):
        source = patch.apply_patch(unpatched(self._base_source)) if patched else unpatched(self._base_source)
        (self.ws / "lib/vault.py").write_text(source)

    def _run_py(self, code):
        return subprocess.run([str(PYTHON), "-c", code], capture_output=True, text=True,
                              env={**os.environ, "HOME": str(self.private_home), "PYTHONPATH": str(self.ws)},
                              cwd=self.ws, timeout=60)

    def write_spec(self, kind, rel_path, content, action="allow", ensure_newline=True):
        code = (f"import json\nfrom lib import vault\n"
                f"spec, digest = vault.write_spec({kind!r}, {rel_path!r}, {content!r}, action={action!r}, reason='test', "
                f"ensure_newline={ensure_newline!r}, meta={{'source': 'test'}})\n"
                f"print(json.dumps({{'spec': str(spec), 'sha256': digest}}))")
        done = self._run_py(code)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def core_check(self, spec_info):
        done = subprocess.run([str(PYTHON), "-m", "lib.vault", "core-check", spec_info["spec"], spec_info["sha256"]],
                              capture_output=True, text=True,
                              env={**os.environ, "HOME": str(self.private_home), "PYTHONPATH": str(self.ws)},
                              cwd=self.ws, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def core_apply(self, spec_info, op_id="op-applied"):
        done = subprocess.run([str(PYTHON), "-m", "lib.vault", "core-apply", spec_info["spec"], spec_info["sha256"],
                               "--operation", op_id], capture_output=True, text=True,
                              env={**os.environ, "HOME": str(self.private_home), "PYTHONPATH": str(self.ws)},
                              cwd=self.ws, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def submit_lost(self, kind, rel_path, content, key, *, spec_info=None, action="allow"):
        """Submit a vault operation and place it in ``dispatching`` as if the response were lost after attempt 1."""
        spec_info = spec_info or self.write_spec(kind, rel_path, content, action=action)
        target = "vault:" + re.sub(r"[^A-Za-z0-9._/-]", "_", rel_path)
        op = self.core.submit({"kind": "vault.write", "persona": "butler", "principal": "agent:butler", "target": target,
                               "params": {**spec_info, "kind": kind, "rel_path": rel_path, "action": action},
                               "idempotency_key": key}, "system2")
        self.core.store.db.execute("UPDATE operations SET state='dispatching', attempts=1 WHERE id=?", (op["id"],))
        return op, spec_info

    def last_reconciliation(self, op_id):
        row = self.core.store.one("SELECT outcome, evidence FROM reconciliations WHERE operation=? ORDER BY at DESC LIMIT 1",
                                  (op_id,))
        return row["outcome"], json.loads(row["evidence"])

    def test_control_unpatched_create_after_owner_edit_retries_and_clobbers(self):
        self.use_patched(False)
        rel = "Daily Notes/2026-10-25.md"
        op, spec = self.submit_lost("create", rel, "# stale initial\n", "ctrl-create")
        self.core_apply(spec, op["id"])
        # Owner edits the note in Obsidian before reconciliation runs.
        (self.vault_root / rel).write_text("# stale initial\n- owner's important addition\n")
        self.assertEqual(self.core_check(spec), {"applied": False})
        self.assertEqual(self.core.operations.reconcile(op["id"]), "requested")
        # The scheduled retry runs and overwrites the owner's edit with the stale spec content.
        self.clock.advance(60)
        self.assertEqual(self.core.operations.run(op["id"]), "succeeded")
        self.assertEqual((self.vault_root / rel).read_text(), "# stale initial\n")

    def test_patched_create_after_owner_edit_needs_reconciliation_and_preserves_edit(self):
        self.use_patched(True)
        rel = "Daily Notes/2026-10-25.md"
        op, spec = self.submit_lost("create", rel, "# initial\n", "patched-create-edited")
        self.assertEqual(json.loads(Path(spec["spec"]).read_text())["pre_image"], {"exists": False, "sha256": None})
        self.core_apply(spec, op["id"])
        owner_text = "# initial\n- owner's newer note\n"
        (self.vault_root / rel).write_text(owner_text)

        check = self.core_check(spec)
        self.assertEqual((check["applied"], check["pre_image_matches"], check["unknown"]), (False, False, True))
        self.assertTrue(check["reason"])

        self.assertEqual(self.core.operations.reconcile(op["id"]), "needs_reconciliation")
        self.assertEqual(self.core.operations.ready(self.clock() + 3600), [])
        outcome, evidence = self.last_reconciliation(op["id"])
        self.assertEqual(outcome, "unknown")
        self.assertIn("different content", evidence["reason"])
        self.assertEqual((self.vault_root / rel).read_text(), owner_text)

    def test_patched_edit_after_owner_edit_needs_reconciliation_and_preserves_edit(self):
        self.use_patched(True)
        rel = "Daily Notes/2026-10-26.md"
        (self.vault_root / rel).write_text("# v1\n")
        op, spec = self.submit_lost("edit", rel, "# v2\n", "patched-edit-edited")
        self.assertEqual(json.loads(Path(spec["spec"]).read_text())["pre_image"],
                         {"exists": True, "sha256": hashlib.sha256(b"# v1\n").hexdigest()})
        self.core_apply(spec, op["id"])
        owner_text = "# v3 owner edited\n"
        (self.vault_root / rel).write_text(owner_text)

        check = self.core_check(spec)
        self.assertEqual((check["applied"], check["pre_image_matches"], check["unknown"]), (False, False, True))
        self.assertEqual(self.core.operations.reconcile(op["id"]), "needs_reconciliation")
        self.assertEqual(self.core.operations.ready(self.clock() + 3600), [])
        self.assertEqual((self.vault_root / rel).read_text(), owner_text)

    def test_patched_edit_when_target_deleted_needs_reconciliation(self):
        self.use_patched(True)
        rel = "Daily Notes/2026-10-26-del.md"
        (self.vault_root / rel).write_text("# v1\n")
        op, spec = self.submit_lost("edit", rel, "# v2\n", "patched-edit-deleted")
        (self.vault_root / rel).unlink()
        check = self.core_check(spec)
        self.assertEqual((check["applied"], check["pre_image_matches"], check["unknown"]), (False, False, True))
        self.assertEqual(self.core.operations.reconcile(op["id"]), "needs_reconciliation")
        self.assertFalse((self.vault_root / rel).exists())

    def test_patched_edit_never_applied_with_matching_preimage_retries_and_succeeds(self):
        self.use_patched(True)
        rel = "Daily Notes/2026-10-27.md"
        (self.vault_root / rel).write_text("# v1\n")
        op, spec = self.submit_lost("edit", rel, "# v2\n", "patched-edit-retry")
        # Write genuinely never happened: file still holds exact pre-image.
        self.assertEqual(self.core_check(spec), {"applied": False, "pre_image_matches": True})
        self.assertEqual(self.core.operations.reconcile(op["id"]), "requested")
        self.clock.advance(60)
        self.assertEqual(self.core.operations.run(op["id"]), "succeeded")
        self.assertEqual((self.vault_root / rel).read_text(), "# v2\n")

    def test_patched_create_never_applied_with_absent_target_retries_and_succeeds(self):
        self.use_patched(True)
        rel = "Daily Notes/2026-10-28.md"
        op, spec = self.submit_lost("create", rel, "# fresh\n", "patched-create-retry")
        self.assertEqual(self.core_check(spec), {"applied": False, "pre_image_matches": True})
        self.assertEqual(self.core.operations.reconcile(op["id"]), "requested")
        self.clock.advance(60)
        self.assertEqual(self.core.operations.run(op["id"]), "succeeded")
        self.assertEqual((self.vault_root / rel).read_text(), "# fresh\n")

    def test_patched_create_and_edit_when_applied_and_unchanged_reconcile_to_succeeded(self):
        self.use_patched(True)
        rel_c = "Daily Notes/2026-10-29.md"
        op_c, spec_c = self.submit_lost("create", rel_c, "# created\n", "patched-create-ok")
        self.core_apply(spec_c, op_c["id"])
        self.assertEqual(self.core_check(spec_c), {"applied": True})
        self.assertEqual(self.core.operations.reconcile(op_c["id"]), "succeeded")

        rel_e = "Daily Notes/2026-10-30.md"
        (self.vault_root / rel_e).write_text("# before\n")
        op_e, spec_e = self.submit_lost("edit", rel_e, "# after\n", "patched-edit-ok")
        self.core_apply(spec_e, op_e["id"])
        self.assertEqual(self.core_check(spec_e), {"applied": True})
        self.assertEqual(self.core.operations.reconcile(op_e["id"]), "succeeded")

    def test_legacy_specs_without_pre_image(self):
        self.use_patched(True)

        def strip_pre_image(spec_info):
            path = Path(spec_info["spec"])
            data = json.loads(path.read_text())
            data.pop("pre_image", None)
            path.write_text(json.dumps(data))

        # 1. Legacy create with existing modified file -> UNKNOWN -> needs_reconciliation
        rel1 = "Daily Notes/2026-11-01.md"
        spec1 = self.write_spec("create", rel1, "# spec\n")
        strip_pre_image(spec1)
        (self.vault_root / rel1).write_text("# owner wrote this\n")
        op1, _ = self.submit_lost("create", rel1, "# spec\n", "legacy-create-modified", spec_info=spec1)
        check1 = self.core_check(spec1)
        self.assertEqual((check1["applied"], check1["pre_image_matches"], check1["unknown"]), (False, False, True))
        self.assertEqual(self.core.operations.reconcile(op1["id"]), "needs_reconciliation")
        self.assertEqual((self.vault_root / rel1).read_text(), "# owner wrote this\n")

        # 2. Legacy create with absent file -> pre_image_matches=True -> NOT_DONE -> requested
        rel2 = "Daily Notes/2026-11-02.md"
        spec2 = self.write_spec("create", rel2, "# spec2\n")
        strip_pre_image(spec2)
        op2, _ = self.submit_lost("create", rel2, "# spec2\n", "legacy-create-absent", spec_info=spec2)
        self.assertEqual(self.core_check(spec2), {"applied": False, "pre_image_matches": True})
        self.assertEqual(self.core.operations.reconcile(op2["id"]), "requested")

        # 3. Legacy edit without pre_image (file differs) -> UNKNOWN -> needs_reconciliation
        rel3 = "Daily Notes/2026-11-03.md"
        (self.vault_root / rel3).write_text("# v1\n")
        spec3 = self.write_spec("edit", rel3, "# v2\n")
        strip_pre_image(spec3)
        op3, _ = self.submit_lost("edit", rel3, "# v2\n", "legacy-edit-no-pre", spec_info=spec3)
        check3 = self.core_check(spec3)
        self.assertEqual((check3["applied"], check3["pre_image_matches"], check3["unknown"]), (False, False, True))
        self.assertEqual(self.core.operations.reconcile(op3["id"]), "needs_reconciliation")

        # 4. Legacy edit where target already matches spec -> DONE -> succeeded
        (self.vault_root / rel3).write_text("# v2\n")
        op4, _ = self.submit_lost("edit", rel3, "# v2\n", "legacy-edit-done", spec_info=spec3)
        self.assertEqual(self.core_check(spec3), {"applied": True})
        self.assertEqual(self.core.operations.reconcile(op4["id"]), "succeeded")

    def test_append_and_delete_remain_unaffected(self):
        self.use_patched(True)
        # Append: missing file -> requested; present without line -> requested; present with line + later edit -> succeeded
        rel_a = "Daily Notes/2026-11-04.md"
        op_a1, spec_a1 = self.submit_lost("append", rel_a, "- line one\n", "append-missing")
        self.assertEqual(self.core_check(spec_a1), {"applied": False})
        self.assertEqual(self.core.operations.reconcile(op_a1["id"]), "requested")

        (self.vault_root / rel_a).write_text("# header\n")
        op_a2, spec_a2 = self.submit_lost("append", rel_a, "- line two\n", "append-absent-line")
        self.assertEqual(self.core_check(spec_a2), {"applied": False})
        self.assertEqual(self.core.operations.reconcile(op_a2["id"]), "requested")

        (self.vault_root / rel_a).write_text("# header\n- line two\n- owner later edit\n")
        op_a3, _ = self.submit_lost("append", rel_a, "- line two\n", "append-present", spec_info=spec_a2)
        self.assertEqual(self.core_check(spec_a2), {"applied": True})
        self.assertEqual(self.core.operations.reconcile(op_a3["id"]), "succeeded")

        # Delete: existing file -> requested; deleted file -> succeeded
        rel_d = "Research/To Research/2026-11-04-stub.md"
        (self.vault_root / rel_d).write_text(STUB)
        op_d1, spec_d = self.submit_lost("delete", rel_d, STUB, "delete-still-there")
        self.assertEqual(self.core_check(spec_d), {"applied": False})
        self.assertEqual(self.core.operations.reconcile(op_d1["id"]), "requested")

        (self.vault_root / rel_d).unlink()
        op_d2, _ = self.submit_lost("delete", rel_d, STUB, "delete-gone", spec_info=spec_d)
        self.assertEqual(self.core_check(spec_d), {"applied": True})
        self.assertEqual(self.core.operations.reconcile(op_d2["id"]), "succeeded")

    def test_unpatched_edit_defense_in_depth_blocks_blind_retry(self):
        self.use_patched(False)
        rel = "Daily Notes/2026-11-05.md"
        (self.vault_root / rel).write_text("# v1\n")
        op, spec = self.submit_lost("edit", rel, "# v2\n", "unpatched-edit-defense")
        (self.vault_root / rel).write_text("# v3 owner edit\n")
        self.assertEqual(self.core_check(spec), {"applied": False})
        # Even before patching lib/vault.py, VaultAdapter refuses to blindly retry an unverified edit.
        self.assertEqual(self.core.operations.reconcile(op["id"]), "needs_reconciliation")
        self.assertEqual((self.vault_root / rel).read_text(), "# v3 owner edit\n")

    def test_spec_digest_compatibility_and_path_escape_rejected(self):
        self.use_patched(False)
        unpatched_spec = self.write_spec("create", "Daily Notes/2026-11-06.md", "# same\n")
        self.use_patched(True)
        patched_spec = self.write_spec("create", "Daily Notes/2026-11-06.md", "# same\n")
        self.assertEqual(unpatched_spec["sha256"], patched_spec["sha256"])

        done = self._run_py(
            "from lib import vault\n"
            "try:\n"
            "    vault.write_spec('create', '../escape.md', 'x', action='allow', reason='t', ensure_newline=True, meta={})\n"
            "except vault.VaultPathError:\n"
            "    print('ESCAPED_BLOCKED')\n"
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "ESCAPED_BLOCKED")


if __name__ == "__main__":
    unittest.main()
