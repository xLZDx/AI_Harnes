"""Focused protected-delivery range regression tests."""
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("ledger_under_test", Path(__file__).parents[1] / "tools" / "ledger.py")
ledger = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ledger)


def task(*commits):
    return {"id": "T1", "commits": list(commits), "commit_reviews": {}}


def sprint(name, *commits):
    return {"id": name, "state": "open", "branch": "main", "tasks": [task(*commits)]}


class ProtectedDeliveryRangeTests(unittest.TestCase):
    def test_old_active_sprint_and_receipts_are_excluded(self):
        old, new = "old-sha", "new-sha"
        data = {"sprints": [sprint("OLD", old), sprint("NEW", new)]}
        with patch.object(ledger, "is_ancestor", side_effect=lambda a, b: a == old and b == "base"), \
             patch.object(ledger, "git", return_value="base\nold-sha"):
            candidates = ledger.sprint_candidates(data, "tip", {"main"}, {new})
            self.assertEqual(["NEW"], [s["id"] for s in candidates])
            self.assertIsNone(ledger.sprint_receipt_error(data["sprints"][0], "tip", "Fitness_App", "request", "base"))

    def test_two_genuinely_outgoing_sprints_remain_ambiguous(self):
        data = {"sprints": [sprint("A", "sha-a"), sprint("B", "sha-b")]}
        candidates = ledger.sprint_candidates(data, "tip", {"main"}, {"sha-a", "sha-b"})
        self.assertEqual(2, len(candidates))

    def test_stale_target_and_off_branch_commit_are_rejected(self):
        with patch.object(ledger, "resolve", return_value="current-base"), \
             patch.object(ledger, "is_ancestor", return_value=True):
            with self.assertRaisesRegex(ledger.GitError, "protected master changed"):
                ledger.protected_delivery_base("master", "tip", "stale-base")
        data = {"sprints": [sprint("A", "off-branch")]}
        with patch.object(ledger, "is_ancestor", return_value=False), \
             patch.object(ledger, "git", return_value="base"):
            error = ledger.sprint_receipt_error(data["sprints"][0], "tip", "Fitness_App", "request", "base")
        self.assertIn("not an ancestor", error)


if __name__ == "__main__":
    unittest.main(verbosity=2)
