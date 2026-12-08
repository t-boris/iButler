"""BUG-036: an empty day must end a cron run as a silent success, not as "Agent couldn't generate a response".

The gateway records a run that ends with no text as an error and a run that ends with ``NO_REPLY`` as ``ok`` with
nothing delivered (cron history 2026-11-10..12-07: 145 Memory Dreaming runs and 16 Bamberg runs ending in NO_REPLY
are all ``ok``; all 11 empty turns of project-digest-daily were runs whose buffer was empty). The prompt of
project-digest-daily said "finish quietly, write nothing". These tests pin the repository copy of that prompt and
the playbook section it points to; the live job is changed by `openclaw cron edit` (see the CHANGELOG).
"""
import re
import unittest
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
WORKSPACE = CORE / "workspace"
PROMPT = WORKSPACE / "state/project-digest-daily-cron-prompt.txt"
PLAYBOOKS = [WORKSPACE / "docs/ingest-and-inbox.md"]
ENTRYPOINTS = [WORKSPACE / "AGENTS.md", WORKSPACE / "CLAUDE.md"]
SILENT_WITHOUT_TOKEN = re.compile(r"(finish|end|stop)\s+(quietly|silently)|write nothing|say nothing|reply with nothing", re.I)


def digest_section(text):
    start = text.index("### Project chats → digests")
    return text[start:text.index("\n## ", start)]


class ProjectDigestPromptTest(unittest.TestCase):
    def test_the_empty_buffer_branch_ends_with_the_no_reply_token(self):
        steps = re.split(r"\n(?=\d\. )", PROMPT.read_text())
        first = next(step for step in steps if step.startswith("1. "))
        self.assertIn("butler-ingest buffers", first)
        self.assertIn("exactly `NO_REPLY`", first)

    def test_no_branch_asks_for_a_turn_without_text(self):
        self.assertIsNone(SILENT_WITHOUT_TOKEN.search(PROMPT.read_text()))

    def test_a_non_empty_day_still_replies_with_a_summary(self):
        self.assertRegex(PROMPT.read_text(), r"(?m)^4\. Reply with a short summary per project")

    def test_both_playbooks_give_the_same_empty_day_instruction(self):
        for playbook in PLAYBOOKS:
            with self.subTest(playbook.name):
                section = digest_section(playbook.read_text())
                first_step = next(line for line in section.splitlines() if line.startswith("1. "))
                self.assertIn("exactly `NO_REPLY`", first_step)
                self.assertIsNone(SILENT_WITHOUT_TOKEN.search(first_step))

    def test_agents_and_claude_point_to_ingest_and_inbox_playbook(self):
        for doc in ENTRYPOINTS:
            with self.subTest(doc.name):
                text = doc.read_text()
                self.assertIn("`docs/ingest-and-inbox.md`", text)
                self.assertIn("project chat digests", text)


if __name__ == "__main__":
    unittest.main()
