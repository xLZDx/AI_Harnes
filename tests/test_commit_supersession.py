"""Focused tests for audited protected-commit supersession."""
import importlib.util
import json
import tempfile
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
TASK = {"id": "FUX-36", "commits": [OLD, REPLACEMENT, TIP], "commit_reviews": {
    REPLACEMENT: {"request_id": "44444444-4444-4444-8444-444444444444",
                  "reply_id": "replacement-reply", "verdict": "APPROVE"},
    TIP: {"request_id": SPRINT_REQUEST, "reply_id": "tip-reply", "verdict": "APPROVE"}
}}


class CommitSupersessionTests(unittest.TestCase):
    def record(self, **changes):
        result = {"replacement": REPLACEMENT, "target": "master", "base": BASE,
                  "head": TIP, "remote": REMOTE, "request_id": REQUEST}
        result.update(changes)
        return result

    def test_valid_reviewed_replacement_preserves_original_and_checks_latest(self):
        item = dict(TASK, commits=list(TASK["commits"]), commit_reviews=dict(TASK["commit_reviews"]))
        item["commit_supersessions"] = {OLD: {TIP: {**self.record(), "reply_id": "supersede-reply"}}}
        with patch.object(ledger, "delivery_remote_fingerprint", return_value=REMOTE), \
             patch.object(ledger, "protected_delivery_base", return_value=BASE), \
             patch.object(ledger, "is_ancestor", side_effect=lambda a, b: (a == REPLACEMENT and b in {BASE, TIP})
                          or (a == TIP and b == TIP)), \
             patch.object(ledger, "find_pm_review", side_effect=[
                 ("supersede-reply", "", "APPROVE"),
                 ("replacement-reply", "", "APPROVE"),
                 ("tip-reply", "", "APPROVE"),
             ]) as review, \
             patch.object(ledger, "git", return_value="") :
            error = ledger.sprint_receipt_error(
                {"id": "FUX-CLOUD", "tasks": [item]}, TIP, "Fitness_App", "33333333-3333-4333-8333-333333333333", BASE, "master"
            )
        self.assertIsNone(error)
        self.assertEqual([OLD, REPLACEMENT, TIP], item["commits"])
        self.assertEqual(3, review.call_count)

    def test_rejects_latest_commit_as_supersession_candidate(self):
        item = {"id": "FUX-36", "commits": [OLD, REPLACEMENT, TIP], "commit_reviews": {}}
        record = self.record()
        with patch.object(ledger, "delivery_remote_fingerprint", return_value=REMOTE), \
             patch.object(ledger, "protected_delivery_base", return_value=BASE), \
             patch.object(ledger, "is_ancestor", side_effect=lambda a, b: a == REPLACEMENT and b == BASE), \
             patch.object(ledger, "find_pm_review", return_value=("supersede-reply", "", "APPROVE")) as review:
            reply, why = ledger.check_supersession(item, TIP, TIP, "Fitness_App", BASE, record)
        self.assertIsNone(reply)
        self.assertIn("older recorded candidate", why)
        review.assert_not_called()

    def test_rejects_mismatched_head_base_remote_or_unprotected_replacement(self):
        item = TASK
        unbound = "supersession is not bound to this protected delivery"
        unprotected = "supersession requires an older recorded candidate and a protected replacement"
        cases = [
            (self.record(head="f" * 40), unbound),
            (self.record(base="f" * 40), unbound),
            (self.record(replacement="not-a-sha"), unprotected),
            # a recorded, well-formed commit that is not an ancestor of the protected base
            (self.record(replacement=TIP), unprotected),
            (self.record(remote="f" * 64), unbound),
            (self.record(request_id="bad"), "supersession has no valid request ID"),
        ]
        for record, refusal in cases:
            with self.subTest(record=record):
                with patch.object(ledger, "delivery_remote_fingerprint", return_value=REMOTE), \
                     patch.object(ledger, "protected_delivery_base", return_value=BASE), \
                     patch.object(ledger, "is_ancestor", side_effect=lambda a, b: a == REPLACEMENT and b == BASE), \
                     patch.object(ledger, "find_pm_review",
                                  return_value=("supersede-reply", "", "APPROVE")) as review:
                    reply, why = ledger.check_supersession(item, OLD, TIP, "Fitness_App", BASE, record)
                self.assertIsNone(reply)
                self.assertEqual(refusal, why)
                review.assert_not_called()

    def test_rejects_revoked_or_reused_supersession_request(self):
        item = {"id": "FUX-36", "commits": [OLD, REPLACEMENT, TIP], "commit_reviews": {
            REPLACEMENT: {"request_id": SPRINT_REQUEST, "reply_id": "replacement-reply", "verdict": "APPROVE"},
            TIP: {"request_id": SPRINT_REQUEST, "reply_id": "tip-reply", "verdict": "APPROVE"}
        }, "commit_supersessions": {OLD: {TIP: {**self.record(), "reply_id": "supersede-reply"}}}}
        with patch.object(ledger, "delivery_remote_fingerprint", return_value=REMOTE), \
             patch.object(ledger, "protected_delivery_base", return_value=BASE), \
             patch.object(ledger, "is_ancestor", side_effect=lambda a, b: (a == REPLACEMENT and b == BASE) or (a == REPLACEMENT and b == TIP) or (a == TIP and b == TIP)), \
             patch.object(ledger, "find_pm_review", side_effect=[
                 ("supersede-reply", "", "APPROVE"),
                 ("replacement-reply", "", "APPROVE"),
                 ("tip-reply", "", "APPROVE")
             ]), patch.object(ledger, "git", return_value=""):
            error = ledger.sprint_receipt_error(
                {"id": "FUX-CLOUD", "tasks": [item]}, TIP, "Fitness_App", SPRINT_REQUEST, BASE, "master"
            )
        self.assertIn("distinct request IDs", error)

    def test_rejects_missing_or_wrong_supersession_echo(self):
        scope = f"SUPERSEDE FUX-36 {OLD} {REPLACEMENT}"
        outbound = (f"HARNESS_REVIEW_SCOPE: {scope}\n"
                    f"HARNESS_DELIVERY_BASE: master {BASE} {REMOTE}")
        for echo in ("", f"SUPERSEDE: {OLD} → {'f' * 40}",
                     f"SUPERSEDE: {OLD} → {REPLACEMENT}\nSUPERSEDE: {OLD} → {REPLACEMENT}"):
            messages = [
                {"reviewRequestId": REQUEST, "project": "Fitness_App", "direction": "outbound", "text": outbound},
                {"reviewRequestId": REQUEST, "project": "Fitness_App", "direction": "inbound", "correlated": True,
                 "messageId": "reply", "text": f"VERDICT: APPROVE\nHEAD: {TIP}\n{echo}"},
            ]
            with self.subTest(echo=echo), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "messages.jsonl"
                path.write_text("".join(json.dumps(message) + "\n" for message in messages), encoding="utf-8")
                item = self.record()
                with patch.object(ledger, "delivery_remote_fingerprint", return_value=REMOTE), \
                     patch.object(ledger, "protected_delivery_base", return_value=BASE), \
                     patch.object(ledger, "is_ancestor", side_effect=lambda a, b: a == REPLACEMENT and b == BASE), \
                     patch.object(ledger, "pm_bridge_messages", return_value=path):
                    reply, why = ledger.check_supersession(TASK, OLD, TIP, "Fitness_App", BASE, item)
                self.assertIsNone(reply)
                self.assertIn("supersession reply must confirm", why)


if __name__ == "__main__":
    unittest.main(verbosity=2)
