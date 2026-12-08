"""Corrections to a butler research report (2026-10-26).

A deep-research report is write-once, but a wrong claim found after the fact must be
correctable: `append` is allowed on a butler-managed report when the call carries
source metadata, and nothing else about the report becomes writable. The vault is a
temp directory governed by the tracked workspace policies/write.yaml (never ~/.openclaw).
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from lib import research, vault  # noqa: E402

REPORT_REL = f"{research.REPORT_DIR}/ai-agents/2026-10-26-claude-duet.md"
CORRECTION = "\n## Correction, 2026-10-26\n\nThe security page exists.\n"


def _put(root: Path, rel: str, managed_by: str | None = "ai-butler") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    fm = f"managed_by: {managed_by}\n" if managed_by else ""
    p.write_text(f"---\ntype: research-report\n{fm}---\n\n# Report\n", encoding="utf-8")
    return p


class VaultReportCorrectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmpdir.name)
        self.fake_vault = self.tmp_path / "KnowledgeDB"
        (self.fake_vault / research.REPORT_DIR / "ai-agents").mkdir(parents=True)

        self._patches = [
            mock.patch.object(vault, "POLICY_FILE", WORKSPACE_ROOT / "policies" / "write.yaml"),
            mock.patch.object(vault, "_policy_cache", None),
            mock.patch.object(vault, "vault_root", lambda: self.fake_vault),
            mock.patch.object(vault, "SNAPSHOT_DIR", self.tmp_path / "snapshots"),
            mock.patch.object(vault, "AUDIT_LOG", self.tmp_path / "audit.jsonl"),
            mock.patch.object(vault, "STAGING_DIR", self.tmp_path / "staged-writes"),
            mock.patch.object(vault, "CORE_WRITES_DIR", self.tmp_path / "core-writes"),
            mock.patch.object(vault, "core_switched", lambda: False),
        ]
        for patcher in self._patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self._patches):
            patcher.stop()
        self._tmpdir.cleanup()

    def test_append_correction_to_a_managed_report(self) -> None:
        p = _put(self.fake_vault, REPORT_REL)
        res = vault.append(REPORT_REL, CORRECTION, source="butler-verification", source_metadata=True)
        self.assertTrue(res.ok)
        self.assertEqual(res.action, "allow")
        self.assertTrue(p.read_text(encoding="utf-8").endswith(CORRECTION))

    def test_append_without_source_metadata_is_blocked_with_a_reason(self) -> None:
        """The exact shape of the 2026-10-26 failure: source= but no source_metadata."""
        _put(self.fake_vault, REPORT_REL)
        with self.assertRaises(vault.PolicyError) as ctx:
            vault.append(REPORT_REL, CORRECTION, source="butler-verification")
        self.assertTrue(str(ctx.exception).rstrip().endswith("default deny); see policies/write.yaml"))

    def test_a_caller_cannot_assert_managed_by(self) -> None:
        other = f"{research.REPORT_DIR}/ai-agents/mine.md"
        p = _put(self.fake_vault, other, managed_by="boris")
        before = p.read_text(encoding="utf-8")
        with self.assertRaises(vault.PolicyError):
            vault.append(other, CORRECTION, source="x", source_metadata=True, managed_by="ai-butler")
        self.assertEqual(p.read_text(encoding="utf-8"), before)

    def test_a_file_without_frontmatter_owner_stays_untouchable(self) -> None:
        rel = f"{research.REPORT_DIR}/ai-agents/no-owner.md"
        _put(self.fake_vault, rel, managed_by=None)
        with self.assertRaises(vault.PolicyError):
            vault.append(rel, CORRECTION, source="x", source_metadata=True)

    def test_append_outside_the_report_folder_is_still_blocked(self) -> None:
        rel = "Research/To Research/some-stub.md"
        _put(self.fake_vault, rel)
        with self.assertRaises(vault.PolicyError):
            vault.append(rel, CORRECTION, source="x", source_metadata=True)

    def test_editing_a_report_is_still_blocked(self) -> None:
        """Only the dated append opens up; the report body stays write-once."""
        p = _put(self.fake_vault, REPORT_REL)
        before = p.read_text(encoding="utf-8")
        with self.assertRaises(vault.PolicyError):
            vault.edit(REPORT_REL, "# rewritten\n", source="deep-research", source_metadata=True)
        self.assertEqual(p.read_text(encoding="utf-8"), before)

    def test_every_block_audited_now_carries_a_reason(self) -> None:
        _put(self.fake_vault, REPORT_REL)
        with self.assertRaises(vault.PolicyError):
            vault.append(REPORT_REL, CORRECTION, source="butler-verification")
        entries = [json.loads(line) for line in (self.tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
        blocked = [e for e in entries if e["decision"] == "block"]
        self.assertTrue(blocked)
        self.assertTrue(all(e["reason"] for e in blocked))


if __name__ == "__main__":
    unittest.main()
