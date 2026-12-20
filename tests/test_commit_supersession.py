"""Focused tests for audited protected-commit supersession."""
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "ledger_supersession_under_test", Path(__file__).parents[1] / "tools" / "ledger.py"
)
ledger = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ledger)

OLD = "a" * 40
REPLACEMENT = "b" * 40
TIP = "c" * 40
BASE = "d" * 40
REMOTE = "e" * 64
REQUEST = "11111111-1111-4111-8111-111111111111"
SPRINT_REQUEST = "22222222-2222-4222-8222-222222222222"
TASK = {"id": "FUX-36", "commits": [OLD, TIP], "commit_reviews": {
    TIP: {"request_id": SPRINT_REQUEST, "reply_id": "tip-reply", "verdict": "APPROVE"}
}}


class CommitSupersessionTests(unittest.TestCase):
    def record(self, **changes):
        result = {"replacement": REPLACEMENT, "target": "master", "base": BASE,
                  "head": TIP, "remote": REMOTE, "request_id": REQUEST}
        result.update(changes)
        return result

    def test_valid_reviewed_replacement_preserves_original_and_checks_latest(self):
        item = dict(TASK, commit_reviews=dict(TASK["commit_reviews"]))
        item["commit_supersessions"] = {OLD: {TIP: {**self.record(), "reply_id": "supersede-reply"}}}
        with patch.object(ledger, "delivery_remote_fingerprint", return_value=REMOTE), \
             patch.object(ledger, "protected_delivery_base", return_value=BASE), \
             patch.object(ledger, "is_ancestor", side_effect=lambda a, b: (a == REPLACEMENT and b == BASE)
                          or (a == TIP and b == TIP)), \
             patch.object(ledger, "find_pm_review", side_effect=[
                 ("supersede-reply", "", "APPROVE"),
                 ("tip-reply", "", "APPROVE"),
             ]) as review, \
             patch.object(ledger, "git", return_value="") :
            error = ledger.sprint_receipt_error(
                {"id": "FUX-CLOUD", "tasks": [item]}, TIP, "Fitness_App", "33333333-3333-4333-8333-333333333333", BASE, "master"
            )
        self.assertIsNone(error)
        self.assertEqual([OLD, TIP], item["commits"])
        self.assertEqual(2, review.call_count)

    def test_rejects_latest_commit_as_supersession_candidate(self):
        item = {"id": "FUX-36", "commits": [TIP], "commit_reviews": {}}
        record = self.record()
        with patch.object(ledger, "delivery_remote_fingerprint", return_value=REMOTE), \
             patch.object(ledger, "protected_delivery_base", return_value=BASE), \
             patch.object(ledger, "is_ancestor", return_value=True):
            reply, why = ledger.check_supersession(item, TIP, TIP, "Fitness_App", BASE, record)
        self.assertIsNone(reply)
        self.assertIn("older recorded candidate", why)

    def test_rejects_mismatched_head_base_remote_or_unprotected_replacement(self):
        item = TASK
        cases = [
            self.record(head="f" * 40),
            self.record(base="f" * 40),
            self.record(replacement="not-a-sha"),
            self.record(request_id="bad"),
        ]
        for record in cases:
            with self.subTest(record=record):
                with patch.object(ledger, "delivery_remote_fingerprint", return_value=REMOTE), \
                     patch.object(ledger, "protected_delivery_base", return_value=BASE), \
                     patch.object(ledger, "is_ancestor", return_value=False):
                    reply, _ = ledger.check_supersession(item, OLD, TIP, "Fitness_App", BASE, record)
                self.assertIsNone(reply)

    def test_rejects_revoked_or_reused_supersession_request(self):
        item = {"id": "FUX-36", "commits": [OLD, TIP], "commit_reviews": {
            TIP: {"request_id": SPRINT_REQUEST, "reply_id": "tip-reply", "verdict": "APPROVE"}
        }, "commit_supersessions": {OLD: {TIP: {**self.record(), "reply_id": "supersede-reply"}}}}
        with patch.object(ledger, "delivery_remote_fingerprint", return_value=REMOTE), \
             patch.object(ledger, "protected_delivery_base", return_value=BASE), \
             patch.object(ledger, "is_ancestor", side_effect=lambda a, b: (a == REPLACEMENT and b == BASE) or (a == TIP and b == TIP)), \
             patch.object(ledger, "find_pm_review", side_effect=[
                 (None, "latest reply is REVISE", None), ("tip-reply", "", "APPROVE")
             ]), patch.object(ledger, "git", return_value=""):
            error = ledger.sprint_receipt_error(
                {"id": "FUX-CLOUD", "tasks": [item]}, TIP, "Fitness_App", SPRINT_REQUEST, BASE, "master"
            )
        self.assertIn("invalid supersession", error)


if __name__ == "__main__":
    unittest.main(verbosity=2)
