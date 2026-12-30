"""Focused protected-delivery range regression tests."""
import importlib.util
import unittest
import argparse
import io
import json
import tempfile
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
    def test_published_commit_is_skipped_and_outgoing_commit_needs_no_receipt(self):
        published, outgoing = "published-latest", "new-outgoing"
        item = sprint("MIXED", outgoing, published)
        with patch.object(ledger, "git", return_value="published-latest"), \
             patch.object(ledger, "is_ancestor", side_effect=lambda a, b: a == outgoing and b == "tip"):
            self.assertIsNone(ledger.sprint_receipt_error(item, "tip", "Fitness_App", "sprint-review", "base"))
        with patch.object(ledger, "git", return_value="published-latest"), \
             patch.object(ledger, "is_ancestor", return_value=False):
            error = ledger.sprint_receipt_error(item, "tip", "Fitness_App", "sprint-review", "base")
        self.assertIn(f"recorded commit T1 {outgoing[:12]} is not an ancestor", error)

    def test_protected_source_must_match_bound_sprint_branch(self):
        args = argparse.Namespace(remote="origin", url="https://example.test/repo.git")
        data = {"approval": {"delivery_target": "master", "delivery_base": "base",
                             "delivery_remote": "fingerprint", "delivery_branch": "feature"},
                "sprints": []}
        line = "refs/heads/other tip refs/heads/master old-base\n"
        with patch.object(ledger.sys, "stdin", io.StringIO(line)), \
             patch.object(ledger, "delivery_remote_fingerprint", return_value="fingerprint"), \
             patch.object(ledger, "protected_delivery_base", return_value="base"):
            result = ledger.c_check_approval(args, data)
        self.assertEqual(1, result)

    def test_delivery_base_review_marker_binds_remote_fingerprint(self):
        with tempfile.TemporaryDirectory() as temporary:
            messages = Path(temporary) / "messages.jsonl"
            request = "request-remote-bound"
            head = "a" * 40
            records = [
                {"direction": "outbound", "reviewRequestId": request, "project": "Fitness_App",
                 "text": "HARNESS_REVIEW_SCOPE: SPRINT FUX-CLOUD\nHARNESS_DELIVERY_BASE: master base fingerprint\n"},
                {"direction": "inbound", "reviewRequestId": request, "project": "Fitness_App",
                 "correlated": True, "replyId": "reply-1",
                 "text": f"VERDICT: APPROVE\nHEAD: {head}\n"},
            ]
            messages.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
            with patch.object(ledger, "pm_bridge_messages", return_value=messages):
                mismatch = ledger.find_pm_review(
                    request, head, "Fitness_App", "SPRINT FUX-CLOUD",
                    delivery_scope=("master", "other-base", "other-fingerprint"),
                )
                match = ledger.find_pm_review(
                    request, head, "Fitness_App", "SPRINT FUX-CLOUD",
                    delivery_scope=("master", "base", "fingerprint"),
                )
            self.assertIsNone(mismatch[0])
            self.assertIn("HARNESS_DELIVERY_BASE", mismatch[1])
            self.assertEqual(("reply-1", "", "APPROVE"), match)

    def test_old_active_sprint_and_receipts_are_excluded(self):
        old, new = "old-sha", "new-sha"
        data = {"sprints": [sprint("OLD", old), sprint("NEW", new)]}
        with patch.object(ledger, "is_ancestor", side_effect=lambda a, b: a == old and b == "base"), \
             patch.object(ledger, "git", return_value="base\nold-sha"):
            candidates = ledger.sprint_candidates(data, "tip", {"main"}, {new})
            self.assertEqual(["NEW"], [s["id"] for s in candidates])
            with patch.object(ledger, "is_ancestor", return_value=True), patch.object(ledger, "git", return_value="base"):
                self.assertIsNone(ledger.sprint_receipt_error(data["sprints"][1], "tip", "Fitness_App", "request", "base"))


    def test_check_approval_rejects_zero_old_sha_and_remote_mismatch(self):
        args = argparse.Namespace(remote="origin", url="https://example.test/repo.git")
        data = {"approval": {"head": "tip", "delivery_target": "master",
                              "delivery_base": "base", "delivery_remote": "fingerprint"},
                "sprints": []}
        line = "refs/heads/feature tip refs/heads/master " + "0" * 40 + "\n"
        with patch.object(ledger.sys, "stdin", io.StringIO(line)), \
             patch.object(ledger, "delivery_remote_fingerprint", return_value="fingerprint"):
            self.assertEqual(1, ledger.c_check_approval(args, data))
        line = "refs/heads/feature tip refs/heads/master old-base\n"
        with patch.object(ledger.sys, "stdin", io.StringIO(line)), \
             patch.object(ledger, "delivery_remote_fingerprint", side_effect=ledger.GitError("remote mismatch")):
            with self.assertRaises(ledger.GitError):
                ledger.c_check_approval(args, data)

    def test_check_approval_rejects_wrong_sprint_branch_and_matching_branch_reaches_receipts(self):
        args = argparse.Namespace(remote="origin", url="https://example.test/repo.git")
        data = {"approval": {"head": "tip", "delivery_target": "master",
                              "delivery_base": "base", "delivery_remote": "fingerprint",
                              "delivery_branch": "feature", "sprint": "NEW",
                              "request_id": "request", "reply_id": "reply"},
                "sprints": [sprint("NEW", "new-sha")]}
        with patch.object(ledger.sys, "stdin", io.StringIO("refs/heads/feature tip refs/heads/other old-base\n")), \
             patch.object(ledger, "delivery_remote_fingerprint", return_value="fingerprint"):
            blocked = ledger.c_check_approval(args, data)
        self.assertEqual(1, blocked)

        line = "refs/heads/feature tip refs/heads/master old-base\n"
        with patch.object(ledger.sys, "stdin", io.StringIO(line)), \
             patch.object(ledger, "delivery_remote_fingerprint", return_value="fingerprint"), \
             patch.object(ledger, "protected_delivery_base", return_value="base"), \
             patch.object(ledger, "main_root") as main_root, \
             patch.object(ledger, "outgoing_commits", return_value={"new-sha"}), \
             patch.object(ledger, "current_branch", return_value="feature"), \
             patch.object(ledger, "resolve", return_value="base"), \
             patch.object(ledger, "sprint_candidates", return_value=[data["sprints"][0]]), \
             patch.object(ledger, "unaccounted_protected_sprints", return_value=[]), \
             patch.object(ledger, "sprint_receipt_error", return_value="missing latest receipt") as receipts, \
             patch.object(ledger, "find_pm_review", return_value=("reply", None, "APPROVE")):
            main_root.return_value.name = "Fitness_App"
            result = ledger.c_check_approval(args, data)
        self.assertEqual(1, result)
        receipts.assert_called_once()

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
