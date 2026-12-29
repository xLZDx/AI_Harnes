"""Regression coverage for task-commit reviews and separate sprint delivery approval."""
import hashlib
import json
import importlib.util
import sys
import time
import uuid
from pathlib import Path

_spec = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_spec)
sys.modules["hv2"] = h
_spec.loader.exec_module(h)


def _request(n):
    return str(uuid.UUID(int=n))


def _repo(name, branch="main"):
    repo = h.mk_repo(name)
    sprint = h.ledger(repo, "sprint-add", "--id", "S1", "--title", "Sprint one", "--branch", branch)
    assert sprint.rc == 0, sprint.all
    task = h.ledger(repo, "task-add", "--title", "task 1", "--risk", "local")
    assert task.rc == 0, task.all
    return repo


def _task_commit(repo, filename, content):
    sha = h.commit(repo, filename, content, "task work", "Task: S1-T1")
    result = h.ledger(repo, "commit-hook")
    assert result.rc == 0, result.all
    return sha


def _pm_record(request_id, project, scope, sha, verdict, reply_id):
    return [
        {"direction": "outbound", "reviewRequestId": request_id, "project": project,
         "text": f"HARNESS_REVIEW_SCOPE: {scope}\n"},
        {"direction": "inbound", "reviewRequestId": request_id, "project": project,
         "correlated": True, "replyId": reply_id, "text": f"VERDICT: {verdict}\nHEAD: {sha}\n"},
    ]


def _legacy_pm_record(request_id, project, sha, reply_id):
    return [
        {"direction": "outbound", "reviewRequestId": request_id, "project": project,
         "text": "Review this HEAD for delivery.\n"},
        {"direction": "inbound", "reviewRequestId": request_id, "project": project,
         "correlated": True, "replyId": reply_id, "text": f"VERDICT: APPROVE\nHEAD: {sha}\n"},
    ]


def _write_pm(repo, records):
    path = repo / "synthetic-pm-messages.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8", newline="\n")
    return {"HARNESS_PM_BRIDGE_MESSAGES": str(path)}


def _review(repo, sha, request_id, env=None):
    return h.ledger(repo, "review-commit", "S1-T1", "--head", sha, "--request-id", request_id, env=env)


def _approve(repo, sha, request_id, env=None):
    return h.ledger(repo, "approve", "--sprint", "S1", "--head", sha,
                    "--request-id", request_id, env=env)


def _verify_and_regress(repo):
    """Record the passing task verify and the later full-sprint regression that sprint approval requires, each backed by
    a confirmed tester run bound to the current HEAD (as the lifecycle hooks record it)."""
    env = {"HARNESS_HOOK_STATE": str(repo.parent / (repo.name + "-state"))}
    folder = Path(env["HARNESS_HOOK_STATE"]) / "agents"
    folder.mkdir(parents=True, exist_ok=True)
    tester = "functional-test-reviewer"
    for args in (("verify", "S1-T1", "--result", "pass"), ("sprint-regression", "S1", "--covered-tasks", "S1-T1")):
        # the regression starts after the verify run stopped (start + 1); a fixed offset, not the command's own duration
        start = time.time() + (2 if args[0] == "sprint-regression" else 0)
        run = {"type": tester, "start": start, "stop": start + 1, "project": str(repo.resolve()), "session": "s",
               "head_at_stop": h.head(repo), "product_diff_hash": hashlib.sha256(b"").hexdigest(),
               "snapshot_ok": True, "snapshot_version": 5}
        (folder / "active.json").write_text(json.dumps({"agents": [run]}), encoding="utf-8")
        result = h.ledger(repo, *args, "--evidence", "ran", "--by", tester, env=env)
        assert result.rc == 0, result.all


def _with_origin(repo, *branches):
    """A bare origin holding the current HEAD as each protected branch; returns (baseline sha, push URL)."""
    bare = h.fresh("commit_review_origin") / "origin.git"
    assert h.git(repo, "init", "-q", "--bare", str(bare)).rc == 0
    assert h.git(repo, "remote", "add", "origin", str(bare)).rc == 0
    for branch in branches:
        assert h.git(repo, "push", "-q", "origin", f"HEAD:refs/heads/{branch}").rc == 0
        assert h.git(repo, "fetch", "-q", "origin").rc == 0
    return h.head(repo), h.git(repo, "remote", "get-url", "--push", "origin").out.strip()


def _with_marker(repo, records, request_id):
    """Add the delivery-range marker for protected main to the outbound request request_id."""
    scope = h.ledger(repo, "delivery-scope", "--target", "main")
    assert scope.rc == 0, scope.all
    for row in records:
        if row["direction"] == "outbound" and row["reviewRequestId"] == request_id:
            row["text"] += scope.out
    return records


def _saved_approval(repo, url, base, target, head, request_id, reply_id, **extra):
    """Persist an approval as an earlier version would have, bound to the protected target."""
    ledger = h.load_ledger(repo)
    ledger["approval"] = {"head": head, "by": "GPT-PM", "at": "2026-01-01T00:00:00Z", "evidence": "",
                          "request_id": request_id, "reply_id": reply_id, "delivery_target": target,
                          "delivery_base": base, "delivery_remote": hashlib.sha256(url.encode("utf-8")).hexdigest(),
                          "delivery_branch": "main", **extra}
    (repo / ".harness" / "ledger.json").write_text(
        json.dumps(ledger, indent=1) + "\n", encoding="utf-8", newline="\n")


def test_each_task_commit_records_its_own_approve_or_revise_review():
    repo = _repo("commit_review_each")
    first = _task_commit(repo, "a.py", "value = 1\n")
    second = _task_commit(repo, "a.py", "value = 2\n")
    approve_id, revise_id = _request(1), _request(2)
    env = _write_pm(repo, [
        *_pm_record(approve_id, repo.name, "COMMIT S1-T1", first, "APPROVE", "reply-1"),
        *_pm_record(revise_id, repo.name, "COMMIT S1-T1", second, "REVISE", "reply-2"),
    ])

    first_review = _review(repo, first, approve_id, env)
    second_review = _review(repo, second, revise_id, env)
    assert first_review.rc == 0, first_review.all
    assert second_review.rc == 0, second_review.all
    task = h.task(repo, "S1-T1")
    assert list(task["commit_reviews"]) == [first, second]
    assert [task["commit_reviews"][sha]["verdict"] for sha in (first, second)] == ["APPROVE", "REVISE"]


def test_sprint_approval_requires_every_commit_receipt_and_distinct_scoped_request():
    repo = _repo("commit_review_missing")
    first = _task_commit(repo, "a.py", "value = 1\n")
    second = _task_commit(repo, "a.py", "value = 2\n")
    commit_id, sprint_id = _request(11), _request(12)
    env = _write_pm(repo, [
        *_pm_record(commit_id, repo.name, "COMMIT S1-T1", first, "APPROVE", "reply-11"),
        *_pm_record(sprint_id, repo.name, "SPRINT S1", h.head(repo), "APPROVE", "reply-12"),
    ])
    reviewed = _review(repo, first, commit_id, env)
    assert reviewed.rc == 0, reviewed.all
    missing = _approve(repo, h.head(repo), sprint_id, env)
    assert missing.rc != 0 and "missing commit review receipt" in missing.all
    assert h.load_ledger(repo).get("approval") is None

    wrong_scope_id = _request(13)
    wrong_scope_env = _write_pm(repo, [
        *_pm_record(wrong_scope_id, repo.name, "SPRINT S1", second, "APPROVE", "reply-13"),
    ])
    wrong_scope = _review(repo, second, wrong_scope_id, wrong_scope_env)
    assert wrong_scope.rc != 0 and "HARNESS_REVIEW_SCOPE: COMMIT S1-T1" in wrong_scope.all


def test_wrong_head_and_reused_request_ids_cannot_authorize_sprint():
    repo = _repo("commit_review_scope_head")
    first = _task_commit(repo, "a.py", "value = 1\n")
    second = _task_commit(repo, "a.py", "value = 2\n")
    reused_id, sprint_id = _request(21), _request(22)
    env = _write_pm(repo, [
        *_pm_record(reused_id, repo.name, "COMMIT S1-T1", first, "APPROVE", "reply-21"),
        *_pm_record(sprint_id, repo.name, "SPRINT S1", second, "APPROVE", "reply-22"),
    ])
    reviewed = _review(repo, first, reused_id, env)
    assert reviewed.rc == 0, reviewed.all
    wrong_commit_head = _review(repo, second, reused_id, env)
    assert wrong_commit_head.rc != 0 and "HEAD" in wrong_commit_head.all
    # Reuse of the commit request ID as the sprint request ID is rejected before delivery approval is stored.
    reused = _approve(repo, second, reused_id, env)
    assert reused.rc != 0 and "distinct request IDs" in reused.all
    assert h.load_ledger(repo).get("approval") is None


def test_missing_pm_receipt_fails_closed():
    repo = _repo("commit_review_no_pm")
    commit_sha = _task_commit(repo, "a.py", "value = 1\n")
    result = _review(repo, commit_sha, _request(29), {"HARNESS_PM_BRIDGE_MESSAGES": str(repo / "missing.jsonl")})
    assert result.rc != 0 and "cannot read" in result.all
    assert h.task(repo, "S1-T1").get("commit_reviews", {}) == {}


def test_distinct_sprint_approval_allows_delivery_and_new_commit_invalidates_it():
    repo = _repo("commit_review_delivery")
    first = _task_commit(repo, "a.py", "value = 1\n")
    second = _task_commit(repo, "a.py", "value = 2\n")
    commit_one, commit_two, sprint_id = _request(31), _request(32), _request(33)
    approved_head = h.head(repo)
    env = _write_pm(repo, [
        *_pm_record(commit_one, repo.name, "COMMIT S1-T1", first, "REVISE", "reply-31"),
        *_pm_record(commit_two, repo.name, "COMMIT S1-T1", second, "APPROVE", "reply-32"),
        *_pm_record(sprint_id, repo.name, "SPRINT S1", approved_head, "APPROVE", "reply-33"),
    ])
    for sha, request_id in ((first, commit_one), (second, commit_two)):
        reviewed = _review(repo, sha, request_id, env)
        assert reviewed.rc == 0, reviewed.all
    _verify_and_regress(repo)
    approved = _approve(repo, approved_head, sprint_id, env)
    assert approved.rc == 0, approved.all
    approval = h.load_ledger(repo)["approval"]
    assert approval["head"] == approved_head and approval["sprint"] == "S1"
    outgoing = f"refs/heads/main {approved_head} refs/heads/origin/main {'0' * 40}\n"
    delivery = h.ledger(repo, "check-approval", env=env, inp=outgoing)
    assert delivery.rc == 0 and "approval ok" in delivery.all
    assert len(h.task(repo, "S1-T1")["commit_reviews"]) == 2

    newer = _task_commit(repo, "a.py", "value = 3\n")
    blocked = h.ledger(repo, "check-approval", env=env,
                       inp=f"refs/heads/main {newer} refs/heads/origin/main {'0' * 40}\n")
    assert blocked.rc != 0 and "needs an exact sprint-scoped APPROVE" in blocked.all
    assert h.load_ledger(repo)["approval"]["head"] == approved_head


def test_latest_revise_blocks_sprint_until_fix_commit_is_approved():
    repo = _repo("commit_review_latest_revise")
    first = _task_commit(repo, "a.py", "value = 1\n")
    revise_id = _request(41)
    env = _write_pm(repo, _pm_record(revise_id, repo.name, "COMMIT S1-T1", first, "REVISE", "reply-41"))
    reviewed = _review(repo, first, revise_id, env)
    assert reviewed.rc == 0, reviewed.all
    sprint_id = _request(42)
    env = _write_pm(repo, [
        *_pm_record(revise_id, repo.name, "COMMIT S1-T1", first, "REVISE", "reply-41"),
        *_pm_record(sprint_id, repo.name, "SPRINT S1", first, "APPROVE", "reply-42"),
    ])
    refused = _approve(repo, first, sprint_id, env)
    assert refused.rc != 0 and "latest commit" in refused.all.lower(), refused.all
    assert h.load_ledger(repo).get("approval") is None

    fix = _task_commit(repo, "a.py", "value = 2\n")
    fix_id, delivery_id = _request(43), _request(44)
    env = _write_pm(repo, [
        *_pm_record(revise_id, repo.name, "COMMIT S1-T1", first, "REVISE", "reply-41"),
        *_pm_record(fix_id, repo.name, "COMMIT S1-T1", fix, "APPROVE", "reply-43"),
        *_pm_record(delivery_id, repo.name, "SPRINT S1", fix, "APPROVE", "reply-44"),
    ])
    fixed_review = _review(repo, fix, fix_id, env)
    assert fixed_review.rc == 0, fixed_review.all
    _verify_and_regress(repo)
    delivery = _approve(repo, fix, delivery_id, env)
    assert delivery.rc == 0, delivery.all


def test_updated_revise_reply_invalidates_unchanged_sprint_delivery_head():
    repo = _repo("commit_review_revised_after_approval")
    sha = _task_commit(repo, "a.py", "value = 1\n")
    commit_id, sprint_id = _request(51), _request(52)
    env = _write_pm(repo, [
        *_pm_record(commit_id, repo.name, "COMMIT S1-T1", sha, "APPROVE", "reply-51"),
        *_pm_record(sprint_id, repo.name, "SPRINT S1", sha, "APPROVE", "reply-52"),
    ])
    reviewed = _review(repo, sha, commit_id, env)
    assert reviewed.rc == 0, reviewed.all
    _verify_and_regress(repo)
    approved = _approve(repo, sha, sprint_id, env)
    assert approved.rc == 0, approved.all

    # The same request's latest correlated reply changes after approval; the outbound scope remains single and exact.
    env = _write_pm(repo, [
        {"direction": "outbound", "reviewRequestId": commit_id, "project": repo.name,
         "text": "HARNESS_REVIEW_SCOPE: COMMIT S1-T1\n"},
        {"direction": "inbound", "reviewRequestId": commit_id, "project": repo.name,
         "correlated": True, "replyId": "reply-51", "text": f"VERDICT: APPROVE\nHEAD: {sha}\n"},
        {"direction": "inbound", "reviewRequestId": commit_id, "project": repo.name,
         "correlated": True, "replyId": "reply-51-revised", "text": f"VERDICT: REVISE\nHEAD: {sha}\n"},
        *_pm_record(sprint_id, repo.name, "SPRINT S1", sha, "APPROVE", "reply-52"),
    ])
    outgoing = f"refs/heads/main {sha} refs/heads/origin/main {'0' * 40}\n"
    result = h.ledger(repo, "check-approval", env=env, inp=outgoing)
    assert result.rc != 0 and "approval ok" not in result.all, result.all
    assert "invalid commit review receipt" in result.all, result.all


def test_integrated_sprint_work_rejects_legacy_approval_for_head_and_sha_sources():
    repo = _repo("commit_review_integrated_legacy", branch="sprint/s1")
    assert h.git(repo, "checkout", "-b", "sprint/s1").rc == 0
    sprint_sha = _task_commit(repo, "feature.py", "feature = True\n")
    assert h.git(repo, "checkout", "main").rc == 0
    merged = h.git(repo, "merge", "--no-ff", "-m", "Integrate sprint work", "sprint/s1")
    assert merged.rc == 0, merged.all
    integration_sha = h.head(repo)
    request_id = _request(61)
    env = _write_pm(repo, _legacy_pm_record(request_id, repo.name, integration_sha, "legacy-61"))
    legacy = h.ledger(repo, "approve", "--head", integration_sha, "--request-id", request_id, env=env)
    assert legacy.rc != 0 and h.load_ledger(repo).get("approval") is None, legacy.all

    # Model a valid legacy approval persisted before the sprint-scope gate existed.
    # The temporary ledger and synthetic PM record keep this independent of live approval state.
    ledger = h.load_ledger(repo)
    ledger["approval"] = {"head": integration_sha, "by": "GPT-PM", "at": "2026-01-01T00:00:00Z",
                          "evidence": "", "request_id": request_id, "reply_id": "legacy-61"}
    (repo / ".harness" / "ledger.json").write_text(
        json.dumps(ledger, indent=1) + "\n", encoding="utf-8", newline="\n")

    for source in ("HEAD", integration_sha):
        outgoing = f"{source} {integration_sha} refs/heads/main {'0' * 40}\n"
        checked = h.ledger(repo, "check-approval", env=env, inp=outgoing)
        assert checked.rc != 0 and "approval ok" not in checked.all, (source, checked.all)
    assert sprint_sha in h.task(repo, "S1-T1")["commits"]


def test_commit_scoped_request_cannot_be_reused_for_legacy_approval_outside_sprint_branch():
    repo = _repo("commit_review_scope_legacy", branch="sprint/s1")
    assert h.git(repo, "checkout", "-b", "sprint/s1").rc == 0
    sha = _task_commit(repo, "feature.py", "feature = True\n")
    assert h.git(repo, "checkout", "main").rc == 0
    request_id = _request(71)
    env = _write_pm(repo, _pm_record(request_id, repo.name, "COMMIT S1-T1", sha, "APPROVE", "reply-71"))
    reused = h.ledger(repo, "approve", "--head", sha, "--request-id", request_id, env=env)
    assert reused.rc != 0 and h.load_ledger(repo).get("approval") is None, reused.all


def test_approved_correction_on_another_branch_is_not_covered_by_sprint_head():
    repo = _repo("commit_review_branch_correction")
    first = _task_commit(repo, "a.py", "value = 1\n")
    assert h.git(repo, "checkout", "-b", "correction").rc == 0
    correction = _task_commit(repo, "a.py", "value = 2\n")
    assert h.git(repo, "checkout", "main").rc == 0
    commit_one, commit_two, sprint_id = _request(81), _request(82), _request(83)
    env = _write_pm(repo, [
        *_pm_record(commit_one, repo.name, "COMMIT S1-T1", first, "APPROVE", "reply-81"),
        *_pm_record(commit_two, repo.name, "COMMIT S1-T1", correction, "APPROVE", "reply-82"),
        *_pm_record(sprint_id, repo.name, "SPRINT S1", first, "APPROVE", "reply-83"),
    ])
    for sha, request_id in ((first, commit_one), (correction, commit_two)):
        reviewed = _review(repo, sha, request_id, env)
        assert reviewed.rc == 0, reviewed.all
    refused = _approve(repo, first, sprint_id, env)
    assert refused.rc != 0 and h.load_ledger(repo).get("approval") is None, refused.all
    assert correction not in h.git(repo, "rev-list", "HEAD").out.splitlines()


def test_squashed_sprint_commit_cannot_use_legacy_approval_or_explicit_sha_push():
    repo = _repo("commit_review_squash_legacy", branch="sprint/s1")
    base, url = _with_origin(repo, "main", "master")
    assert h.git(repo, "checkout", "-b", "sprint/s1").rc == 0
    sprint_sha = _task_commit(repo, "feature.py", "feature = True\n")
    assert h.git(repo, "checkout", "main").rc == 0
    squashed = h.git(repo, "merge", "--squash", "sprint/s1")
    assert squashed.rc == 0, squashed.all
    squash_commit = h.git(repo, "commit", "-q", "-m", "Squash sprint work")
    assert squash_commit.rc == 0, squash_commit.all
    squash_head = h.head(repo)
    assert h.git(repo, "merge-base", "--is-ancestor", sprint_sha, squash_head).rc == 1

    request_id = _request(91)
    env = _write_pm(repo, _with_marker(
        repo, _legacy_pm_record(request_id, repo.name, squash_head, "legacy-91"), request_id))
    approval = h.ledger(repo, "approve", "--target", "main", "--head", squash_head,
                        "--request-id", request_id, env=env)
    assert approval.rc != 0 and h.load_ledger(repo).get("approval") is None, approval.all
    assert "unaccounted active sprint work: S1" in approval.all, approval.all

    # Model a prior-version approval so the pre-push guard is independently exercised.
    for target in ("main", "master"):
        _saved_approval(repo, url, base, target, squash_head, request_id, "legacy-91")
        outgoing = f"{squash_head} {squash_head} refs/heads/{target} {base}\n"
        delivery = h.ledger(repo, "check-approval", "--remote", "origin", "--url", url, env=env, inp=outgoing)
        assert delivery.rc != 0 and "unscoped delivery" in delivery.all.lower(), (target, delivery.all)
    assert sprint_sha in h.task(repo, "S1-T1")["commits"]


def test_protected_delivery_rejects_partial_coverage_when_another_sprint_is_unaccounted():
    repo = h.mk_repo("commit_review_mixed_sprints")
    for sprint_id, branch in (("S1", "sprint/a"), ("S2", "sprint/b")):
        sprint = h.ledger(repo, "sprint-add", "--id", sprint_id, "--title", sprint_id, "--branch", branch)
        assert sprint.rc == 0, sprint.all
        task = h.ledger(repo, "task-add", "--sprint", sprint_id, "--title", "work", "--risk", "local")
        assert task.rc == 0, task.all

    base, url = _with_origin(repo, "main")
    assert h.git(repo, "checkout", "-b", "sprint/a").rc == 0
    commit_a = h.commit(repo, "a.py", "a = True\n", "Sprint A work", "Task: S1-T1")
    recorded_a = h.ledger(repo, "commit-hook")
    assert recorded_a.rc == 0, recorded_a.all
    assert h.git(repo, "checkout", "main").rc == 0
    integrated_a = h.git(repo, "merge", "--no-ff", "-m", "Integrate sprint A", "sprint/a")
    assert integrated_a.rc == 0, integrated_a.all
    combined_head = h.head(repo)

    assert h.git(repo, "checkout", "-b", "sprint/b").rc == 0
    commit_b = h.commit(repo, "b.py", "b = True\n", "Sprint B work", "Task: S2-T1")
    recorded_b = h.ledger(repo, "commit-hook")
    assert recorded_b.rc == 0, recorded_b.all
    assert h.git(repo, "checkout", "main").rc == 0
    squashed_b = h.git(repo, "merge", "--squash", "sprint/b")
    assert squashed_b.rc == 0, squashed_b.all
    squash_commit = h.git(repo, "commit", "-q", "-m", "Squash sprint B")
    assert squash_commit.rc == 0, squash_commit.all
    combined_head = h.head(repo)
    assert h.git(repo, "merge-base", "--is-ancestor", commit_a, combined_head).rc == 0
    assert h.git(repo, "merge-base", "--is-ancestor", commit_b, combined_head).rc == 1
    assert (repo / "b.py").read_text(encoding="utf-8") == "b = True\n"

    commit_request, sprint_request = _request(101), _request(102)
    env = _write_pm(repo, _with_marker(repo, [
        *_pm_record(commit_request, repo.name, "COMMIT S1-T1", commit_a, "APPROVE", "reply-101"),
        *_pm_record(sprint_request, repo.name, "SPRINT S1", combined_head, "APPROVE", "reply-102"),
    ], sprint_request))
    commit_review = h.ledger(repo, "review-commit", "S1-T1", "--head", commit_a,
                             "--request-id", commit_request, env=env)
    assert commit_review.rc == 0, commit_review.all
    sprint_approval = h.ledger(repo, "approve", "--target", "main", "--sprint", "S1", "--head", combined_head,
                               "--request-id", sprint_request, env=env)
    assert sprint_approval.rc != 0 and "unaccounted active sprint work: S2" in sprint_approval.all, sprint_approval.all
    assert h.load_ledger(repo).get("approval") is None

    # Model an older saved S1-scoped approval so the independent pre-push guard is exercised.
    _saved_approval(repo, url, base, "main", combined_head, sprint_request, "reply-102", sprint="S1")
    outgoing = f"{combined_head} {combined_head} refs/heads/main {base}\n"
    pre_push = h.ledger(repo, "check-approval", "--remote", "origin", "--url", url, env=env, inp=outgoing)
    assert pre_push.rc != 0 and "unaccounted active sprint work: S2" in pre_push.all, pre_push.all


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals(), workers=12))
