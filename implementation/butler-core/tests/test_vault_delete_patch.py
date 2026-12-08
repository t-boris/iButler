"""BUG-035: stub deletions waited for an approval nobody gave (262 operations, 0 approved), and the library
crashed with a TypeError after submitting each of them.

``lib/vault.py`` is an installed-only file, so the fix is an assertion-guarded patch
(workspace/patches/vault_delete_managed_by.py). These tests run the library from a
temporary workspace copy - the installed file and the live vault are never touched -
with a stand-in core client that records what the library submits.

The control is built by REVERSING the patch on the installed text, so it keeps working
whether or not the installed file has been patched yet.
"""
import contextlib
import importlib.util
import inspect
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from support import TRACKED_WORKSPACE, assert_tracked_files
from test_vault_workspace import load, workspace

PATCH_FILE = Path(__file__).resolve().parents[1] / "workspace/patches/vault_delete_managed_by.py"
_spec = importlib.util.spec_from_file_location("vault_delete_managed_by", PATCH_FILE)
patch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(patch)

STUB = "---\ntype: research-queue\nmanaged_by: ai-butler\nstatus: queued\n---\n# Тема\nКонтекст.\n"
REPORT = "---\ntype: research\nmanaged_by: ai-butler\n---\n# Отчёт\n"
HUMAN = "---\ntype: research-queue\n---\n# Моя заметка\n"
TO_RESEARCH = "Research/To Research"


def unpatched(text):
    """The installed library as it was before the patch, whether or not it has been patched since."""
    return patch.revert(text)


class PatchScriptTest(unittest.TestCase):
    """The patch itself, on a synthetic source; needs nothing installed."""

    HUNK_DELETE, HUNK_BLOCK, HUNK_WAIT, HUNK_DENIED = (pair[0] for pair in patch.HUNKS)
    SOURCE = ("def _audit(*a, **k): return 'a'\ndef core_switched(): return True\ndef _frontmatter_fields(c): return {}\n"
              "def decide(kind, rel_path, **meta): return 'allow', ''\n"
              "def _via_core(kind, rel_path, content, ensure_newline, meta):\n" + HUNK_BLOCK +
              "        raise RuntimeError\n    state = 'x'\n    if state == 'waiting':\n" + HUNK_WAIT +
              "    if state == 'denied':\n" + HUNK_DENIED + "    return None\n"
              "def delete(rel_path: str):\n    target = 1\n" + HUNK_DELETE + "    return None\n")

    def test_patch_compiles_and_is_idempotent(self):
        once = patch.apply_patch(self.SOURCE)
        compile(once, "vault.py", "exec")
        self.assertEqual(patch.state(once), "patched")
        self.assertEqual(patch.apply_patch(once), once)

    def test_changed_shape_is_refused_and_nothing_is_written(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "vault.py"
            changed = self.SOURCE.replace('{"action": "delete"}', '{"action": "delete", "extra": 1}')
            target.write_text(changed)
            with self.assertRaises(patch.UnexpectedShape):
                patch.write_patched(target)
            self.assertEqual(target.read_text(), changed)
            self.assertEqual([p.name for p in Path(folder).iterdir()], ["vault.py"])      # no backup, no temp file
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(patch.main(["--target", str(target), "--apply"]), 2)

    def test_a_partly_patched_file_is_refused(self):
        half = self.SOURCE.replace(patch.HUNKS[0][0], patch.HUNKS[0][1])
        with self.assertRaises(patch.UnexpectedShape):
            patch.state(half)
        with self.assertRaises(patch.UnexpectedShape):
            patch.apply_patch(half)

    def test_revert_restores_the_original_text(self):
        self.assertEqual(patch.revert(patch.apply_patch(self.SOURCE)), self.SOURCE)

    def test_apply_keeps_a_pristine_backup_and_never_overwrites_one(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "vault.py"
            target.write_text(self.SOURCE)
            target.chmod(0o640)
            backup = patch.write_patched(target)
            self.assertEqual(backup.read_text(), self.SOURCE)
            self.assertEqual(patch.state(target.read_text()), "patched")
            self.assertEqual(target.stat().st_mode & 0o777, 0o640)
            self.assertIsNone(patch.write_patched(target))                  # already patched: nothing to do
            target.write_text(self.SOURCE)
            with self.assertRaises(patch.UnexpectedShape):                  # same-day backup exists
                patch.write_patched(target)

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

    def test_the_installed_library_has_the_shape_the_patch_expects(self):
        vault_file = TRACKED_WORKSPACE / "lib/vault.py"
        assert_tracked_files(vault_file)
        text = vault_file.read_text()
        self.assertEqual(patch.state(text), "patched")
        self.assertEqual(patch.apply_patch(patch.revert(text)), text)


class StubDeleteRoutingTest(unittest.TestCase):
    """The routing of a delete through the core, on temporary copies of the installed library."""

    def build(self, patched):
        self.root = Path(tempfile.mkdtemp(prefix="vault-delete-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.ws, self.vault_root = workspace(self.root)
        library = self.ws / "lib/vault.py"
        text = library.read_text()
        library.write_text(patch.apply_patch(unpatched(text)) if patched else unpatched(text))
        (self.vault_root / TO_RESEARCH).mkdir(parents=True)
        (self.vault_root / "Research/Archive").mkdir(parents=True)
        self.vault = load(self.ws, "vault")

        def cleanup():
            for key in [k for k in sys.modules if k == "lib" or k.startswith("lib.")]:
                del sys.modules[key]
            if str(self.ws) in sys.path:
                sys.path.remove(str(self.ws))
        self.addCleanup(cleanup)

    def put(self, rel, text):
        path = self.vault_root / rel
        path.write_text(text)
        return path

    def calls(self):
        path = self.ws / "lib/calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def kinds(self):
        return [call["kind"] for call in self.calls()]

    def setUp(self):
        assert_tracked_files(TRACKED_WORKSPACE / "lib/vault.py", TRACKED_WORKSPACE / "policies/write.yaml")

    def audit(self):
        path = self.ws / "logs/obsidian-writes.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_control_without_the_patch_the_stub_delete_waits_for_approval_and_the_library_crashes(self):
        self.build(patched=False)
        stub = self.put(f"{TO_RESEARCH}/2026-12-06-tema.md", STUB)
        with self.assertRaises(TypeError) as caught:
            self.vault.delete(f"{TO_RESEARCH}/2026-12-06-tema.md")
        self.assertIn("multiple values for argument 'action'", str(caught.exception))
        self.assertEqual(self.kinds(), ["vault.write_confirmed"])           # the core already holds the operation
        self.assertTrue(stub.exists())
        self.assertEqual([line for line in self.audit() if line.get("core_operation")], [])   # and nothing was audited

    def test_butler_managed_stub_is_removed_without_a_prompt_and_stays_recoverable(self):
        self.build(patched=True)
        rel = f"{TO_RESEARCH}/2026-12-06-tema.md"
        stub = self.put(rel, STUB)
        result = self.vault.delete(rel)
        self.assertTrue(result.ok)
        self.assertFalse(stub.exists())
        self.assertEqual(self.kinds(), ["vault.write"])
        params = self.calls()[0]["params"]
        self.assertEqual((params["kind"], params["action"]), ("delete", "allow"))
        snapshots = list((self.ws / "logs/obsidian-snapshots").rglob("*"))
        self.assertTrue(any(p.is_file() for p in snapshots), "the delete keeps a snapshot")
        again = self.vault.delete(rel)                                           # idempotent: already absent
        self.assertEqual(again.action, "noop")
        self.assertEqual(self.kinds(), ["vault.write"])

    def test_everything_outside_the_allow_rule_still_waits_for_the_owner_and_is_audited(self):
        self.build(patched=True)
        cases = {
            "no managed_by (the owner's own note)": (f"{TO_RESEARCH}/human.md", HUMAN),
            "butler-managed but a report, not a queue stub": (f"{TO_RESEARCH}/report.md", REPORT),
            "butler-managed stub outside Research/To Research": ("Research/Archive/old-stub.md", STUB),
        }
        for label, (rel, text) in cases.items():
            with self.subTest(label):
                path = self.put(rel, text)
                before = len(self.calls())
                result = self.vault.delete(rel)
                made = self.calls()[before:]
                self.assertEqual([c["kind"] for c in made], ["vault.write_confirmed"])
                self.assertEqual((result.ok, result.action), (False, "confirm"))
                self.assertNotIn("managed_by", made[0]["params"])
                self.assertTrue(path.exists())
                self.assertTrue(any(line.get("core_operation") == "op-c" and (line.get("action"), line.get("decision")) == ("delete", "confirm")
                                    for line in self.audit()), "the waiting delete is audited")

    def test_a_refusal_by_the_core_is_a_policy_error_not_a_type_error(self):
        self.build(patched=True)
        (self.ws / "lib/mode").write_text("deny")
        self.put(f"{TO_RESEARCH}/human.md", HUMAN)
        with self.assertRaises(self.vault.PolicyError):
            self.vault.delete(f"{TO_RESEARCH}/human.md")

    def test_an_approved_delete_of_a_non_stub_is_still_refused_when_the_core_applies_it(self):
        self.build(patched=True)
        self.put(f"{TO_RESEARCH}/human.md", HUMAN)
        self.vault.delete(f"{TO_RESEARCH}/human.md")
        call = self.calls()[0]
        self.assertEqual(call["kind"], "vault.write_confirmed")
        with self.assertRaises(self.vault.PolicyError):
            self.vault.core_apply(call["params"]["spec"], call["params"]["sha256"], "op-c")
        self.assertTrue((self.vault_root / f"{TO_RESEARCH}/human.md").exists())

    def test_the_caller_cannot_assert_managed_by(self):
        self.build(patched=True)
        self.assertEqual(list(inspect.signature(self.vault.delete).parameters), ["rel_path"])
        self.put(f"{TO_RESEARCH}/human.md", HUMAN)
        self.vault.delete(f"{TO_RESEARCH}/human.md")
        self.assertNotIn("managed_by", self.calls()[0]["params"])


if __name__ == "__main__":
    unittest.main()
