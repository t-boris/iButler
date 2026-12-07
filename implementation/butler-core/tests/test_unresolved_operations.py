"""BUG-039: operations whose outcome is unknown must not sit unseen and unchecked for weeks.

On 2026-12-07 fourteen operations (eleven vault writes of 2026-11-14..17 and three mail scans; the report counted
fifteen) were still in ``needs_reconciliation`` with no resolution. Each had been looked at exactly once, the owner had been told once, and
nothing ever looked at them again or put them in front of the owner again.

* the daily attention digest lists them with the commands that record the owner's check and the last thing an
  automatic look found;
* a bounded recheck lets later PROOF of the effect close an operation; "not found" and "unknown" are recorded as
  evidence and never retry it (a rewritten file does not prove that the earlier write never happened);
* the vault adapter keeps the library's message when its check fails.
"""
import datetime as dt
import subprocess
import time
import unittest
from zoneinfo import ZoneInfo

from butler_core.adapters.base import UNKNOWN
from butler_core.adapters.testing import ScriptedAdapter
from butler_core.adapters.vault import VaultAdapter
from butler_core.operations import RECHECK_AFTER

from support import OWNER, CoreCase, base_config

ZONE = ZoneInfo("America/Chicago")


def at(day, hour, minute=0):
    return dt.datetime(2026, 11, day, hour, minute, tzinfo=ZONE).timestamp()


class UnresolvedCase(CoreCase):
    def unresolved(self, key="u1", kind="test.write", script=("ambiguous",), supported=False):
        """An operation whose first look found nothing conclusive, as the 14 on 2026-12-07 were."""
        self.adapter.script, self.adapter.reconcile_supported = list(script), supported
        op = self.core.submit(self.request(kind=kind, key=key), "system2")
        self.assertEqual(self.core.operations.run(op["id"]), "needs_reconciliation")
        return op

    def state(self, op):
        return self.core.operations.get(op["id"])["state"]

    def looks(self, op):
        return self.core.store.query("SELECT outcome, evidence FROM reconciliations WHERE operation=? ORDER BY at",
                                     (op["id"],))


class RecheckTest(UnresolvedCase):
    def test_later_proof_that_the_effect_exists_closes_the_operation_without_the_owner(self):
        op = self.unresolved()
        self.assertEqual(self.core.operations.due_for_recheck(), [])              # not yet
        self.adapter.reconcile_supported = True                                   # the lookup works now; the effect is there
        self.clock.advance(RECHECK_AFTER[0] + 1)
        self.assertEqual(self.core.operations.due_for_recheck(), [op["id"]])
        self.assertEqual(self.core.operations.reconcile(op["id"], recheck=True), "succeeded")
        row = self.core.operations.get(op["id"])
        self.assertTrue(row["receipt"])
        self.assertIn("reconciled", row["reason"])
        self.assertEqual(self.core.store.one("SELECT COUNT(*) FROM resolutions")[0], 0)   # not an owner resolution
        self.assertEqual(self.adapter.effects, {"u1": 1})                          # and nothing was run again

    def test_not_found_later_is_evidence_only_and_never_retries(self):
        op = self.unresolved(script=("ambiguous_none",))
        self.adapter.reconcile_supported = True                                   # lookup works, finds no effect
        before = list(self.adapter.calls)
        self.clock.advance(RECHECK_AFTER[0] + 1)
        self.assertEqual(self.core.operations.reconcile(op["id"], recheck=True), "needs_reconciliation")
        self.assertEqual(self.adapter.calls, before)                              # no new execute: a rewritten target proves nothing
        self.assertEqual(self.adapter.effects, {})
        self.assertEqual([r["outcome"] for r in self.looks(op)], ["unknown", "not_done"])
        self.assertEqual(self.core.operations.ready(), [])

    def test_first_look_after_a_lost_response_still_retries_when_nothing_happened(self):
        self.adapter.script = ["ambiguous_none", "ok"]
        op = self.core.submit(self.request(key="fresh"), "system2")
        self.assertEqual(self.core.operations.run(op["id"]), "requested")        # unchanged behaviour of the first look

    def test_rechecks_are_spaced_and_stop_after_the_last_one(self):
        op = self.unresolved()
        taken = 0
        for wait in RECHECK_AFTER:
            self.clock.advance(wait - 1)
            self.assertEqual(self.core.operations.due_for_recheck(), [], "too early")
            self.clock.advance(1)
            self.assertEqual(self.core.operations.due_for_recheck(), [op["id"]])
            self.core.operations.reconcile(op["id"], recheck=True)
            taken += 1
        self.assertEqual(len(self.looks(op)), 1 + taken)
        self.clock.advance(30 * 86400)
        self.assertEqual(self.core.operations.due_for_recheck(), [])              # it waits for the owner, at no cost
        self.assertEqual(self.state(op), "needs_reconciliation")

    def test_kinds_the_owner_must_check_are_never_rechecked(self):
        content = base_config()
        content["operations"]["test.owner"] = {"adapter": "test", "approval": "none", "reconcile": "owner",
                                               "max_attempts": 1, "timeout": 5}
        content["personas"]["butler"]["actions"].append("test.owner")
        self.activate(content)
        op = self.unresolved(key="owner-kind", kind="test.owner")
        self.clock.advance(30 * 86400)
        self.assertEqual(self.core.operations.due_for_recheck(), [])
        self.assertEqual(self.state(op), "needs_reconciliation")

    def test_a_resolved_operation_is_not_looked_at_again(self):
        op = self.unresolved()
        self.core.operations.resolve(op["id"], "done", "found it in the service", "terminal:owner", "terminal")
        self.clock.advance(30 * 86400)
        self.assertEqual(self.core.operations.due_for_recheck(), [])
        self.assertEqual(self.core.operations.reconcile(op["id"], recheck=True), "succeeded")   # no-op on a final state

    def test_the_scheduler_entry_exists_and_runs_the_recheck_on_the_reconcile_pool(self):
        self.core.start(workers=False)                                            # registers the periodic entries
        self.assertIn(("reconcile-recheck", 600), [(entry[2], entry[0]) for entry in self.core.scheduler.periodic])
        op = self.unresolved()
        self.adapter.reconcile_supported = True
        self.clock.advance(RECHECK_AFTER[0] + 1)
        self.assertEqual(self.core.recheck_unresolved(), {"rechecked": 1})
        deadline = time.monotonic() + 5
        while self.state(op) != "succeeded" and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.state(op), "succeeded")


class DigestTest(UnresolvedCase):
    def test_the_daily_digest_lists_unresolved_operations_until_they_are_resolved(self):
        self.clock.now = at(14, 18)
        first = self.unresolved(key="inbox-1")
        self.clock.now = at(18, 9)
        self.assertEqual(self.core.attention.maybe_send()["sent"], True)
        (digest,) = self.core.store.query("SELECT * FROM deliveries WHERE idempotency_key LIKE 'attention:%'")
        text = digest["content"]
        self.assertIn("Результат неизвестен (1)", text)
        self.assertIn("test.write → test:target", text)
        self.assertIn("3 дн", text)
        self.assertIn("проверка: no external lookup", text)                       # what the last automatic look found
        ident = first["id"].split("-", 1)[-1][:8]
        self.assertIn(f"/resolve_{ident}_done <что проверено>", text)
        self.assertIn(f"/resolve_{ident}_notdone <что проверено>", text)
        self.assertEqual(self.core.delivery.send(digest["id"]), "delivered")
        # Unlike an expired operation, it is listed again every day while it is still unresolved.
        self.clock.now = at(19, 9)
        self.assertEqual(self.core.attention.maybe_send()["sent"], True)
        self.core.operations.resolve(first["id"], "not_done", "the line is not in the file", OWNER, "telegram:butler")
        self.clock.now = at(20, 9)
        self.assertEqual(self.core.attention.maybe_send(), {"sent": False, "reason": "nothing to report"})

    def test_a_long_list_is_cut_with_the_way_to_see_the_rest(self):
        self.clock.now = at(14, 18)
        for number in range(12):
            self.unresolved(key=f"op-{number}")
        self.clock.now = at(15, 9)
        text = self.core.attention.build()
        self.assertEqual(text.count("/resolve_"), 20)                             # ten operations, two commands each
        self.assertIn("…и ещё 2 (весь список: butler-core operations --state needs_reconciliation)", text)

    def test_what_the_last_look_found_is_shown_when_the_effect_was_not_found(self):
        self.clock.now = at(14, 18)
        self.unresolved(script=("ambiguous_none",))
        self.adapter.reconcile_supported = True
        self.clock.now = at(14, 19)
        self.core.operations.reconcile(self.core.operations.list(["needs_reconciliation"])[0]["id"], recheck=True)
        self.clock.now = at(15, 9)
        self.assertIn("проверка: эффект не найден", self.core.attention.build())


class VaultCheckEvidenceTest(unittest.TestCase):
    OPERATION = {"params": {"spec": "/x/spec.json", "sha256": "ab", "rel_path": "Tasks/Inbox.md", "kind": "edit"}}

    def adapter(self, completed):
        return VaultAdapter("/ws", "python3", "/usr/bin", run=lambda *a, **k: completed)

    def test_a_failed_check_keeps_the_message_of_the_library(self):
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="Traceback (most recent call last):\n"
                                             "PermissionError: [Errno 1] Operation not permitted: '/x/spec.json'\n")
        outcome, evidence = self.adapter(failed).reconcile(self.OPERATION)
        self.assertEqual(outcome, UNKNOWN)
        self.assertEqual(evidence["reason"], "vault check failed: exit 1: PermissionError: [Errno 1] Operation not "
                         "permitted: '/x/spec.json'")

    def test_a_failed_check_without_output_still_says_so(self):
        outcome, evidence = self.adapter(subprocess.CompletedProcess([], 3, stdout="", stderr="")).reconcile(self.OPERATION)
        self.assertEqual((outcome, evidence["reason"]), (UNKNOWN, "vault check failed: exit 3"))


if __name__ == "__main__":
    unittest.main()
