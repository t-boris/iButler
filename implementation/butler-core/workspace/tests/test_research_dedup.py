"""Research categorization / dedup / archive — the 2026-08-03 rework.

The vault lives under ~/Documents, which is TCC-protected and not writable from a
test run, so every test here points vault.vault_root() at a temp directory and reloads
the tracked workspace policies/write.yaml against it (never touching ~/.openclaw).
That keeps the policy under test (a move must be refused for anything not butler-managed)
instead of stubbing it out.

Embeddings need ollama; the dedup test that requires it is skipped when ollama is down,
and separate tests assert the degraded path still works without it.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from lib import embeddings, research, vault  # noqa: E402

try:
    import numpy as np
except ImportError:  # pragma: no cover - optional in minimal CI envs
    np = None


REPORT_FM = (
    "---\n"
    "type: research-report\n"
    "topic: \"whatever\"\n"
    "slug: {slug}\n"
    "managed_by: ai-butler\n"
    "---\n\n# Report\n"
)


def _write_report(root: Path, rel: str, slug: str = "x") -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(REPORT_FM.format(slug=slug), encoding="utf-8")


def _nb(path: str, topic_sim: float) -> research.Neighbour:
    return research.Neighbour(
        path=path,
        slug=path,
        topic=path,
        topic_sim=topic_sim,
        doc_sim=0.0,
        status="done",
    )


class _WorkspaceTestCase(unittest.TestCase):
    """Isolated temp vault + state backed by tracked workspace/policies/write.yaml."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmpdir.name)
        self.fake_vault = self.tmp_path / "KnowledgeDB"
        (self.fake_vault / research.REPORT_DIR).mkdir(parents=True)
        (self.fake_vault / research.TO_RESEARCH_DIR).mkdir(parents=True)

        self._patches = [
            mock.patch.object(vault, "POLICY_FILE", WORKSPACE_ROOT / "policies" / "write.yaml"),
            mock.patch.object(vault, "_policy_cache", None),
            mock.patch.object(vault, "vault_root", lambda: self.fake_vault),
            mock.patch.object(vault, "SNAPSHOT_DIR", self.tmp_path / "snapshots"),
            mock.patch.object(vault, "AUDIT_LOG", self.tmp_path / "audit.jsonl"),
            mock.patch.object(vault, "STAGING_DIR", self.tmp_path / "staged-writes"),
            mock.patch.object(vault, "CORE_WRITES_DIR", self.tmp_path / "core-writes"),
            mock.patch.object(vault, "core_switched", lambda: False),
            mock.patch.object(research, "STATE_FILE", self.tmp_path / "research-queue.json"),
            mock.patch.object(research, "CATEGORIES_FILE", self.tmp_path / "research-categories.json"),
            mock.patch.object(embeddings, "DB_PATH", self.tmp_path / "embeddings.db"),
        ]
        for patcher in self._patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self._patches):
            patcher.stop()
        self._tmpdir.cleanup()


class ResearchDedupTest(_WorkspaceTestCase):
    # ── vault.move: the new primitive and its guards ──────────────────────────
    def test_move_archives_a_butler_report(self) -> None:
        rel = f"{research.REPORT_DIR}/ai-coding/2026-06-01-x.md"
        _write_report(self.fake_vault, rel)
        res = vault.move(rel, f"{research.ARCHIVE_DIR}/2026/2026-06-01-x.md")
        self.assertTrue(res.ok)
        self.assertFalse((self.fake_vault / rel).exists())
        self.assertTrue((self.fake_vault / research.ARCHIVE_DIR / "2026/2026-06-01-x.md").exists())

    def test_move_refuses_a_file_boris_wrote(self) -> None:
        """The whole point of the managed_by guard: a human note in the same folder
        must be untouchable even though the path glob would allow the move."""
        rel = f"{research.REPORT_DIR}/my-own-notes.md"
        p = self.fake_vault / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("---\ntype: note\nmanaged_by: boris\n---\n\n# Mine\n", encoding="utf-8")
        with self.assertRaisesRegex(vault.PolicyError, "not butler-managed"):
            vault.move(rel, f"{research.ARCHIVE_DIR}/2026/my-own-notes.md")
        self.assertTrue(p.exists())

    def test_move_refuses_destination_outside_allowed_paths(self) -> None:
        """Destination is policy-checked too, so a report cannot be 'archived' into a
        folder it could never have been created in."""
        rel = f"{research.REPORT_DIR}/2026-06-01-x.md"
        _write_report(self.fake_vault, rel)
        with self.assertRaises(vault.PolicyError):
            vault.move(rel, "Daily Notes/2026-06-01-x.md")
        self.assertTrue((self.fake_vault / rel).exists())

    def test_move_never_clobbers(self) -> None:
        src = f"{research.REPORT_DIR}/2026-06-01-x.md"
        dst = f"{research.ARCHIVE_DIR}/2026/2026-06-01-x.md"
        _write_report(self.fake_vault, src)
        _write_report(self.fake_vault, dst)
        with self.assertRaisesRegex(vault.PolicyError, "already exists"):
            vault.move(src, dst)

    def test_move_is_idempotent_after_a_crash(self) -> None:
        """Source gone, destination present = the move already happened. A re-run of a
        half-finished drain must not raise."""
        dst = f"{research.ARCHIVE_DIR}/2026/2026-06-01-x.md"
        _write_report(self.fake_vault, dst)
        res = vault.move(f"{research.REPORT_DIR}/2026-06-01-x.md", dst)
        self.assertTrue(res.ok)
        self.assertEqual(res.action, "noop")

    # ── merge grouping: complete linkage, capped at 3 ─────────────────────────
    def test_merge_group_requires_all_pairs_similar(self) -> None:
        """Single-linkage chaining once glued 40 unrelated reports into one cluster;
        a member that is close to the seed but far from the rest must be dropped."""
        pool = [_nb("a", 0.95), _nb("b", 0.92), _nb("c", 0.91)]

        class M(list):
            def __matmul__(self, other):  # a@a.T stand-in
                return [
                    [1.0, 0.9, 0.5],
                    [0.9, 1.0, 0.5],
                    [0.5, 0.5, 1.0],
                ]

            @property
            def T(self):
                return self

        with mock.patch.object(research, "_topic_vectors", lambda texts: M()):
            group = research._mutually_similar(pool)
        self.assertEqual([nb.path for nb in group], ["a", "b"])

    def test_merge_group_is_capped_at_three(self) -> None:
        pool = [_nb(c, 0.95) for c in "abcde"]
        n = len(pool)

        class M(list):
            def __matmul__(self, other):
                return [[1.0] * n for _ in range(n)]

            @property
            def T(self):
                return self

        with mock.patch.object(research, "_topic_vectors", lambda texts: M()):
            self.assertEqual(len(research._mutually_similar(pool)), research.MERGE_MAX)

    def test_no_duplicate_paths_when_lists_overlap(self) -> None:
        """classify() concatenates `certain` with `neighbours`, which overlap — the
        same report must not end up listed twice in supersedes."""
        dup = _nb("same", 0.95)
        pool = [dup, dup, _nb("other", 0.93)]
        n = 2

        class M(list):
            def __matmul__(self, other):
                return [[1.0] * n for _ in range(n)]

            @property
            def T(self):
                return self

        with mock.patch.object(research, "_topic_vectors", lambda texts: M()):
            paths = [nb.path for nb in research._mutually_similar(pool)]
        self.assertEqual(paths, sorted(set(paths), key=paths.index))
        self.assertEqual(len(paths), 2)

    # ── graceful degradation ──────────────────────────────────────────────────
    def test_classify_falls_back_to_new_without_embeddings(self) -> None:
        """ollama down must not stop research from being queued."""
        with mock.patch.object(research, "_topic_vectors", lambda texts: None):
            research._save([
                research.Topic(
                    id="1",
                    slug="old",
                    topic="Kimi K3 architecture",
                    source="news",
                    note="",
                    status="done",
                    captured_at="2026-07-18T00:00:00",
                    report_path=f"{research.REPORT_DIR}/2026-07-18-kimi.md",
                )
            ])
            self.assertEqual(research.classify("Kimi K3 architecture"), ("new", [], []))

    def test_resolve_category_without_embeddings_still_registers(self) -> None:
        with mock.patch.object(research, "_topic_vectors", lambda texts: None):
            self.assertEqual(research.resolve_category("AI coding"), "ai-coding")
            self.assertEqual(research.resolve_category("AI coding"), "ai-coding")
            cats = research.list_categories()
            self.assertEqual(len(cats), 1)
            self.assertEqual(cats[0]["count"], 2)

    @unittest.skipUnless(np is not None, "numpy not installed")
    def test_resolve_category_matches_synonyms_semantically(self) -> None:
        """Free-form naming (Boris's choice) must not spawn a folder per phrasing."""
        cases = [
            (0.93, "ai-coding", 1),   # close enough -> reuse the existing folder
            (0.40, "ai-koding", 2),   # unrelated -> a genuinely new category
        ]
        for sim, expected_slug, expected_count in cases:
            with self.subTest(sim=sim, expected_slug=expected_slug):
                cat_file = self.tmp_path / f"categories-{sim}.json"
                with mock.patch.object(research, "CATEGORIES_FILE", cat_file):
                    with mock.patch.object(research, "_topic_vectors", lambda t: None):
                        self.assertEqual(research.resolve_category("AI coding"), "ai-coding")

                    # unit vectors whose dot product is exactly `sim`: [1,0] vs [sim, sqrt(1-sim^2)]
                    def vectors(texts, _sim=sim):
                        return np.array(
                            [[1.0, 0.0], [_sim, (1 - _sim ** 2) ** 0.5]],
                            dtype=np.float32,
                        )

                    with mock.patch.object(research, "_topic_vectors", vectors):
                        self.assertEqual(research.resolve_category("AI-кодинг"), expected_slug)
                        self.assertEqual(len(research.list_categories()), expected_count)

    def test_resolve_category_no_double_count_on_save(self) -> None:
        with mock.patch.object(research, "_topic_vectors", lambda texts: None):
            research.resolve_category("AI coding")
            research.resolve_category("AI coding", bump=False)
            self.assertEqual(research.list_categories()[0]["count"], 1)

    # ── save_report: category path, supersede, archive ────────────────────────
    def test_save_report_files_into_category_and_archives_superseded(self) -> None:
        with mock.patch.object(research, "_topic_vectors", lambda texts: None):
            old = f"{research.REPORT_DIR}/ai-models/2026-07-18-old.md"
            _write_report(self.fake_vault, old, slug="old")

            research._save([
                research.Topic(
                    id="1",
                    slug="kimi-k3",
                    topic="Kimi K3",
                    source="news",
                    note="",
                    status="queued",
                    captured_at="2026-07-20T00:00:00",
                    category="ai-models",
                    mode="merge",
                    supersedes=[old],
                )
            ])

            rel = research.save_report("kimi-k3", "# Consolidated\n\nbody")

            self.assertTrue(rel.startswith(f"{research.REPORT_DIR}/ai-models/"))
            body = (self.fake_vault / rel).read_text(encoding="utf-8")
            self.assertIn("category: ai-models", body)
            self.assertIn("mode: merge", body)
            self.assertIn(old, body)
            self.assertFalse((self.fake_vault / old).exists())
            self.assertTrue((self.fake_vault / research.ARCHIVE_DIR / "2026/2026-07-18-old.md").exists())
            self.assertEqual(research.get("kimi-k3").status, "done")

    def test_save_report_defaults_to_misc_without_category(self) -> None:
        with mock.patch.object(research, "_topic_vectors", lambda texts: None):
            rel = research.save_report("orphan", "# R\n\nbody", topic="Orphan topic")
            self.assertEqual(rel, f"{research.REPORT_DIR}/misc/{research._today()}-orphan.md")

    def test_archive_report_ignores_paths_outside_the_report_dir(self) -> None:
        self.assertFalse(research.archive_report("Daily Notes/2026-06-01.md"))

    # ── stub filing ───────────────────────────────────────────────────────────
    def test_clean_done_stub_deletes_only_finished_topics(self) -> None:
        """Boris: 'To Research должен быть пуст! Мне не нужен архив' — the folder is a
        work queue, so a researched topic's stub goes away entirely."""
        stub = f"{research.TO_RESEARCH_DIR}/2026-07-20-kimi.md"
        p = self.fake_vault / stub
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("---\ntype: research-queue\nmanaged_by: ai-butler\n---\n\n# stub\n", encoding="utf-8")

        t = research.Topic(
            id="1",
            slug="kimi",
            topic="Kimi",
            source="news",
            note="",
            status="queued",
            captured_at="2026-07-20T00:00:00",
        )
        research._save([t])
        self.assertFalse(research.clean_done_stub("kimi"))
        self.assertTrue(p.exists())

        t.status = "done"
        research._save([t])
        self.assertTrue(research.clean_done_stub("kimi"))
        self.assertFalse(p.exists())

    def test_clean_done_stub_never_touches_boris_own_docs(self) -> None:
        """Boris drops his own research requests into the same folder (`Crypto
        protocols.md`). Emptying the queue must not delete his content."""
        own = self.fake_vault / research.TO_RESEARCH_DIR / "Crypto protocols.md"
        own.parent.mkdir(parents=True, exist_ok=True)
        own.write_text("# Crypto protocols\n\nread this\n", encoding="utf-8")

        research._save([
            research.Topic(
                id="1",
                slug="Crypto protocols",
                topic="Crypto",
                source="boris",
                note="",
                status="done",
                captured_at="",
            )
        ])
        self.assertFalse(research.clean_done_stub("Crypto protocols"))
        self.assertTrue(own.exists())

    # ── sweep ─────────────────────────────────────────────────────────────────
    def test_sweep_is_dry_run_by_default(self) -> None:
        old = f"{research.REPORT_DIR}/misc/2026-01-01-ancient.md"
        _write_report(self.fake_vault, old, slug="ancient")
        research._save([
            research.Topic(
                id="1",
                slug="ancient",
                topic="Ancient",
                source="boris",
                note="",
                status="done",
                captured_at="2026-01-01T00:00:00",
                completed_at="2026-01-01T00:00:00",
                report_path=old,
            )
        ])

        r = research.sweep(older_than_days=30)
        self.assertTrue(r["dry_run"])
        self.assertEqual(r["archived"], [])
        self.assertEqual([c["slug"] for c in r["candidates"]], ["ancient"])
        self.assertTrue((self.fake_vault / old).exists())

        r = research.sweep(older_than_days=30, dry_run=False)
        self.assertEqual(r["archived"], [old])
        self.assertFalse((self.fake_vault / old).exists())

    def test_sweep_leaves_recent_reports_alone(self) -> None:
        recent = f"{research.REPORT_DIR}/misc/{research._today()}-fresh.md"
        _write_report(self.fake_vault, recent, slug="fresh")
        research._save([
            research.Topic(
                id="1",
                slug="fresh",
                topic="Fresh",
                source="boris",
                note="",
                status="done",
                captured_at=research._now_iso(),
                completed_at=research._now_iso(),
                report_path=recent,
            )
        ])
        self.assertEqual(research.sweep(older_than_days=30)["candidates"], [])

    # ── the 2026-06-19 bug: a same-day duplicate must be visible ──────────────
    @unittest.skipUnless(embeddings.is_available(), "ollama not running")
    def test_report_is_indexed_immediately_after_saving(self) -> None:
        """On 2026-06-19 five topics were researched twice because the index only
        refreshed at 03:30. save_report must make the new report searchable at once."""
        with mock.patch.object(research, "_topic_vectors", lambda texts: None):
            con = embeddings._connect()
            embeddings._stamp_meta(con)
            con.commit()
            con.close()

            rel = research.save_report(
                "gpt-live-voice",
                "# Отчёт\n\nGPT-Live full-duplex голосовая архитектура OpenAI.",
                topic="GPT-Live full-duplex голосовая архитектура",
            )
            paths, _mat = embeddings.doc_vectors(research.REPORT_DIR + "/")
            self.assertIn(rel, paths, "freshly saved report is not in the semantic index")


if __name__ == "__main__":
    unittest.main()
