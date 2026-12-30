"""HK-SYNC.1: one GPT-PM review for the whole sprint. Expected values come from the task's acceptance criteria.

Every repository is temporary with a local bare origin; the PM Bridge log is a temporary file. The fixture class is
the one of test_hkd02_delivery_refusals.py. The control of the main cases runs the SAME repository state through the
stored old ledger (tests/data/ledger_f2ec681.tar.gz), which must refuse it: so these cases can fail."""
import hashlib
import importlib.util
import json
import re
import sys
import tarfile
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, _HERE / file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


h = _load("hv2", "hv2.py")
hkd = _load("hkd02", "test_hkd02_delivery_refusals.py")
ok, refused = hkd.ok, hkd.refused


def _old_ledger():
    dst = h.fresh("old_ledger")
    with tarfile.open(_HERE / "data" / "ledger_f2ec681.tar.gz") as tar:
        tar.extractall(dst, filter="data")
    return dst / "tools" / "ledger.py"


def _evidence(d, review=True):
    """Passing verify, accepted internal review and sprint regression on HEAD for every task; NO GPT-PM commit review."""
    data = d.data()
    sprint = data["sprints"][0]
    for t in sprint["tasks"]:
        t["verify"] = {"result": "pass", "run_start": 100.0, "run_stop": 101.0, "task_commit": t["commits"][-1]}
        t["review"] = ({"result": "accepted", "findings": 0, "at": "2026-01-01T00:00:00Z",
                        "task_commit": t["commits"][-1]} if review else None)
    sprint["regression"] = {"head": h.head(d.repo), "run_starts": {"functional-test-reviewer": 200.0},
                            "oldest_run_start": 200.0,
                            "declared_covered_tasks": [t["id"] for t in sprint["tasks"]]}
    d.write(data)


def _approve_args(d, rid, head=None, target="main"):
    return ["approve", "--sprint", "S1", "--target", target, "--head", head or h.head(d.repo), "--request-id", rid]


def _sprint_reply(d, sha=None, scope="SPRINT S1", marker=None):
    return d.reply(scope, sha or h.head(d.repo), d.marker() if marker is None else marker)


def _refuse(d, rid, *needles, head=None, target="main"):
    result = d.ledger(*_approve_args(d, rid, head, target))
    refused(result, *needles)
    d.assert_not_approved()
    return result


def _rows(d, rid, inbound):
    """A request of its own shape: the outbound row with the right scope and marker, then the given inbound rows."""
    rows = [{"direction": "outbound", "reviewRequestId": rid, "project": d.repo.name,
             "text": "HARNESS_REVIEW_SCOPE: SPRINT S1\n" + d.marker() + f"HEAD: {h.head(d.repo)}\n"}]
    for extra in inbound:
        rows.append({"direction": "inbound", "reviewRequestId": rid, "project": d.repo.name, **extra})
    with open(d.pm, "a", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows))


# ---- 1.1 ------------------------------------------------------------------

def test_sprint_approval_succeeds_with_no_commit_receipt_at_all():
    d = hkd.Delivery("sync_noreceipt")
    d.task_commit("a.py", "value = 2\n")
    ok(d.ledger("task-add", "--sprint", "S1", "--id", "S1-T2", "--title", "u", "--risk", "local"))
    d.task_commit("b.py", "other = 1\n", "S1-T2")
    _evidence(d)
    assert not any(t.get("commit_reviews") for t in d.data()["sprints"][0]["tasks"])
    rid = _sprint_reply(d)
    # control: the old rule refuses exactly this state
    old = h.run([h.PY, "-I", str(_old_ledger()), *_approve_args(d, rid)], d.repo, d.env)
    assert old.rc != 0 and "missing commit review receipt" in old.all, old.all
    d.assert_not_approved()
    result = d.ledger(*_approve_args(d, rid))
    assert result.rc == 0 and "approval bound to" in result.all, result.all
    approval = d.data()["approval"]
    assert approval["head"] == h.head(d.repo) and approval["sprint"] == "S1" and approval["delivery_target"] == "main"
    ok(d.push())
    ok(d.push("main"))


# ---- 1.2 ------------------------------------------------------------------

def test_approve_needs_a_real_correlated_approve_of_the_sprint_scope():
    d = hkd.Delivery("sync_real")
    _evidence(d)
    head = h.head(d.repo)
    good = {"correlated": True, "replyId": "x", "text": f"VERDICT: APPROVE\nHEAD: {head}\n"}
    _refuse(d, "00000000-0000-4000-8000-000000000001")  # no such request in the PM log
    cases = [(2, []),  # sent, never answered
             (3, [{**good, "correlated": False}]),
             (4, [{**good, "text": f"VERDICT: REVISE\nHEAD: {head}\n"}]),
             (5, [{**good, "text": "VERDICT: APPROVE\nHEAD: " + "1" * 40 + "\n"}])]
    for n, inbound in cases:
        rid = f"00000000-0000-4000-8000-00000000000{n}"
        _rows(d, rid, inbound)
        _refuse(d, rid)
    _refuse(d, _sprint_reply(d, scope="COMMIT S1-T1"), "SPRINT S1")  # a commit-scoped APPROVE is no sprint APPROVE
    _refuse(d, _sprint_reply(d, scope="SPRINT S2"), "SPRINT S1")
    ok(d.ledger(*_approve_args(d, _sprint_reply(d))))  # control: the same state with a real reply is approved


def test_approve_is_refused_for_another_head_and_a_new_commit_needs_a_new_approval():
    d = hkd.Delivery("sync_head")
    first = h.head(d.repo)
    old_reply = _sprint_reply(d)
    d.task_commit("a.py", "value = 2\n")
    _evidence(d)
    _refuse(d, old_reply)  # the reply names the earlier head
    _refuse(d, _sprint_reply(d, first), head=first)  # approval of a head that is not HEAD
    rid = _sprint_reply(d)
    ok(d.ledger(*_approve_args(d, rid)))
    ok(d.push())
    d.task_commit("a.py", "value = 3\n")
    refused(d.push(), "push blocked")


def test_a_changed_reply_of_the_sprint_request_blocks_the_push():
    d = hkd.Delivery("sync_revoked")
    _evidence(d)
    rid = _sprint_reply(d)
    ok(d.ledger(*_approve_args(d, rid)))
    ok(d.push())
    with open(d.pm, "a", encoding="utf-8") as f:
        f.write(json.dumps({"direction": "inbound", "reviewRequestId": rid, "project": d.repo.name, "correlated": True,
                            "replyId": "later", "text": f"VERDICT: REVISE\nHEAD: {h.head(d.repo)}\n"}) + "\n")
    refused(d.push())


def test_approve_is_refused_for_a_changed_target():
    d = hkd.Delivery("sync_target")
    ok(h.git(d.repo, "push", "-q", "origin", "main:refs/heads/master"))
    ok(h.git(d.repo, "fetch", "-q", "origin"))
    _evidence(d)
    rid = _sprint_reply(d)  # reviewed for target main
    _refuse(d, rid, "HARNESS_DELIVERY_BASE", target="master")
    ok(d.ledger(*_approve_args(d, rid)))


def test_approve_and_push_are_refused_for_a_changed_base():
    d = hkd.Delivery("sync_base")
    _evidence(d)
    rid = _sprint_reply(d)
    d.publish_on_target("other.md", "moved\n")
    refused(d.ledger(*_approve_args(d, rid)))
    d.assert_not_approved()
    ok(h.git(d.repo, "fetch", "-q", "origin"))
    ok(h.git(d.repo, "merge", "-q", "--no-edit", "origin/main"))
    _evidence(d)
    head = h.head(d.repo)
    stale_marker = next(r["text"] for r in map(json.loads, d.pm.read_text(encoding="utf-8").splitlines())
                        if r["direction"] == "outbound" and r["reviewRequestId"] == rid).split("\n", 1)[1].split("HEAD: ")[0]
    _refuse(d, d.reply("SPRINT S1", head, stale_marker), "HARNESS_DELIVERY_BASE")  # reviewed on the old base
    ok(d.ledger(*_approve_args(d, _sprint_reply(d))))
    ok(d.push())  # approved for this base: the push goes through, so the refusal below is caused by the new base
    d.publish_on_target("again.md", "moved again\n")
    refused(d.push(), "main changed on origin")
    ok(h.git(d.repo, "fetch", "-q", "origin"))
    refused(d.push(), "not a fast-forward of protected main")  # still refused once the move is fetched


def _side_commit(d, rel, content):
    ok(h.git(d.repo, "checkout", "-q", "-b", "side"))
    sha = d.task_commit(rel, content)
    ok(h.git(d.repo, "checkout", "-q", "sprint/s1"))
    return sha


def test_task_commit_outside_the_outgoing_history_needs_a_valid_supersession():
    d = hkd.Delivery("sync_supersede")
    lost = _side_commit(d, "lost.py", "lost = 1\n")
    replacement = d.task_commit("new.py", "new = 1\n")
    ok(h.git(d.repo, "push", "-q", "origin", f"{replacement}:refs/heads/main"))
    ok(h.git(d.repo, "fetch", "-q", "origin"))
    d.task_commit("tip.py", "tip = 1\n")
    _evidence(d)
    _refuse(d, _sprint_reply(d), "not an ancestor", lost[:12])
    head = h.head(d.repo)
    scope = f"SUPERSEDE S1-T1 {lost} {replacement}"
    record = ["record-supersession", "S1-T1", "--old", lost, "--replacement", replacement, "--target", "main",
              "--request-id"]
    no_echo = d.reply(scope, head, d.marker())  # APPROVE without the SUPERSEDE line: not a valid supersession
    refused(d.ledger(*record, no_echo), "supersession reply must confirm")
    _refuse(d, _sprint_reply(d), "not an ancestor")
    rid = "00000000-0000-4000-8000-00000000000a"
    rows = [{"direction": "outbound", "reviewRequestId": rid, "project": d.repo.name,
             "text": f"HARNESS_REVIEW_SCOPE: {scope}\n" + d.marker() + f"HEAD: {head}\n"},
            {"direction": "inbound", "reviewRequestId": rid, "project": d.repo.name, "correlated": True,
             "replyId": "sup", "text": f"VERDICT: APPROVE\nHEAD: {head}\nSUPERSEDE: {lost} \u2192 {replacement}\n"}]
    with open(d.pm, "a", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows))
    ok(d.ledger(*record, rid))
    _refuse(d, rid)  # the supersession request is not the sprint approval
    ok(d.ledger(*_approve_args(d, _sprint_reply(d))))


# ---- 1.3 ------------------------------------------------------------------

def test_approve_is_refused_while_a_task_has_no_recorded_verification():
    d = hkd.Delivery("sync_noverify")
    ok(d.ledger("task-add", "--sprint", "S1", "--id", "S1-T2", "--title", "u", "--risk", "local"))
    d.task_commit("b.py", "other = 1\n", "S1-T2")
    _evidence(d)
    data = d.data()
    data["sprints"][0]["tasks"][1]["verify"] = None
    d.write(data)
    _refuse(d, _sprint_reply(d), "without a passing verify", "S1-T2")


def test_approve_is_refused_while_a_task_has_no_recorded_internal_review():
    d = hkd.Delivery("sync_noreview")
    ok(d.ledger("task-add", "--sprint", "S1", "--id", "S1-T2", "--title", "u", "--risk", "local"))
    d.task_commit("b.py", "other = 1\n", "S1-T2")
    _evidence(d)
    data = d.data()
    data["sprints"][0]["tasks"][1]["review"] = None
    d.write(data)
    result = d.ledger(*_approve_args(d, _sprint_reply(d)))
    assert result.rc != 0, "approved although S1-T2 has no recorded internal review: " + result.all
    d.assert_not_approved()


# ---- the internal-review rule (decision log, fix after the first test round) --------

UNREVIEWED = "without an accepted internal review"


def _two_tasks(name, risk="local"):
    """S1-T1 and S1-T2, each with a product commit, evidence for both and a real sprint APPROVE not yet recorded."""
    d = hkd.Delivery(name)
    ok(d.ledger("task-add", "--sprint", "S1", "--id", "S1-T2", "--title", "u", "--risk", risk))
    d.task_commit("b.py", "other = 1\n", "S1-T2")
    _evidence(d)
    return d


def _task(d, index=1):
    return d.data()["sprints"][0]["tasks"][index]


def _set_review(d, review, index=1):
    data = d.data()
    data["sprints"][0]["tasks"][index]["review"] = review
    d.write(data)


def _accepted(commit):
    return {"result": "accepted", "findings": 0, "at": "2026-01-01T00:00:00Z", "task_commit": commit}


def test_missing_review_is_the_only_thing_that_refuses_the_state_the_old_ledger_approves():
    d = _two_tasks("rv_red")
    _set_review(d, None)
    for n in (0, 1):  # the old rule wants a GPT-PM receipt per task commit; give them, so only the review is missing
        task = _task(d, n)
        for sha in task["commits"]:
            rid = d.reply(f"COMMIT {task['id']}", sha)
            ok(d.ledger("review-commit", task["id"], "--head", sha, "--request-id", rid))
    rid = _sprint_reply(d)
    before = d.data()
    old = h.run([h.PY, "-I", str(_old_ledger()), *_approve_args(d, rid)], d.repo, d.env)
    assert old.rc == 0 and "approval bound" in old.all, old.all  # red: the old ledger lets it through
    d.write(before)
    _refuse(d, rid, UNREVIEWED, "S1-T2")


def test_review_with_result_changes_refuses_approval_until_it_is_accepted():
    d = _two_tasks("rv_changes")
    ok(d.ledger("review", "S1-T2", "--result", "changes", "--findings", "2"))  # the real command
    assert _task(d)["review"]["result"] == "changes"
    rid = _sprint_reply(d)
    result = _refuse(d, rid, UNREVIEWED, "S1-T2")
    assert "S1-T1" not in result.all, result.all
    _set_review(d, _accepted(_task(d)["commits"][-1]))
    ok(d.ledger(*_approve_args(d, rid)))


def test_product_code_commit_after_the_accepted_review_refuses_approval():
    for name, later in (("rv_stale", ["b.py"]), ("rv_stale_mixed", ["docs/n.md", "b.py", "tests/test_n.py"])):
        d = _two_tasks(name)
        reviewed = _task(d)["commits"][-1]
        for i, rel in enumerate(later):
            d.task_commit(rel, f"# {i}\nother = 2\n", "S1-T2")
        _evidence(d)  # verification and regression are fresh; only the review stays at the old commit
        _set_review(d, _accepted(reviewed))
        rid = _sprint_reply(d)
        result = _refuse(d, rid, UNREVIEWED, "S1-T2")
        assert "S1-T1" not in result.all, result.all
        _set_review(d, _accepted(_task(d)["commits"][-1]))
        ok(d.ledger(*_approve_args(d, rid)))


def test_docs_only_or_tests_only_commit_after_the_review_keeps_it_fresh():
    for name, later in (("rv_docs", ["docs/n.md"]), ("rv_tests", ["tests/test_n.py"]),
                        ("rv_both", ["docs/n.md", "tests/test_n.py"])):
        d = _two_tasks(name)
        reviewed = _task(d)["commits"][-1]
        for rel in later:
            d.task_commit(rel, "note = 1\n", "S1-T2")
        _evidence(d)
        _set_review(d, _accepted(reviewed))
        assert _task(d)["commits"][-1] != reviewed
        ok(d.ledger(*_approve_args(d, _sprint_reply(d))))
        ok(d.push())
        ok(d.push("main"))


def _docs_second_task(name, risk="local"):
    """S1-T1 with a product commit, S1-T2 with a docs-only commit; verify and regression for both, no review for T2."""
    d = hkd.Delivery(name)
    ok(d.ledger("task-add", "--sprint", "S1", "--id", "S1-T2", "--title", "u", "--risk", risk))
    d.task_commit("docs/n.md", "note\n", "S1-T2")
    _evidence(d)
    _set_review(d, None)
    return d


# exemptions narrowed by d2adcab: only a task with no product-code commit is exempt (the rest is in
# test_hk_sync_review.py, items R2 and R3)
def test_a_trivial_task_needs_no_review():
    d = _docs_second_task("rv_trivial", risk="trivial")
    ok(d.ledger(*_approve_args(d, _sprint_reply(d))))
    ok(d.push())
    ok(d.push("main"))


def test_a_blocked_task_is_not_counted():
    d = _docs_second_task("rv_blocked")
    rid = _sprint_reply(d)
    _refuse(d, rid, UNREVIEWED, "S1-T2")  # control: the same task counts while it is not blocked
    ok(d.ledger("block", "S1-T2", "--class", "EXTERNAL", "--cause", "test: waits for a supplier"))
    assert _task(d)["blocked"]
    ok(d.ledger(*_approve_args(d, rid)))
    ok(d.push())


def test_push_is_refused_when_the_review_record_is_removed_after_approval():
    d = _two_tasks("rv_push")
    good = _task(d)["review"]
    ok(d.ledger(*_approve_args(d, _sprint_reply(d))))
    ok(d.push())
    ok(d.manual_check())
    stale = _accepted("f" * 40)
    for review in (None, {**good, "result": "changes"}, stale):
        _set_review(d, review)
        for result in (d.push(), d.push("main"), d.manual_check()):
            refused(result, "push blocked", UNREVIEWED, "S1-T2")
    _set_review(d, good)
    ok(d.push())  # control: the refusal came from the review record alone
    ok(d.push("main"))


# ---- 1.4 ------------------------------------------------------------------

def test_old_commit_review_records_even_revise_on_the_latest_neither_break_nor_block():
    d = hkd.Delivery("sync_oldrecords")
    first = d.code
    latest = d.task_commit("a.py", "value = 2\n")
    good = d.reply("COMMIT S1-T1", first)
    ok(d.ledger("review-commit", "S1-T1", "--head", first, "--request-id", good))  # stays usable
    revise = "00000000-0000-4000-8000-00000000000b"
    with open(d.pm, "a", encoding="utf-8") as f:
        for row in ({"direction": "outbound", "text": "HARNESS_REVIEW_SCOPE: COMMIT S1-T1\n"},
                    {"direction": "inbound", "correlated": True, "replyId": "rv",
                     "text": f"VERDICT: REVISE\nHEAD: {latest}\n"}):
            f.write(json.dumps({"reviewRequestId": revise, "project": d.repo.name, **row}) + "\n")
    ok(d.ledger("review-commit", "S1-T1", "--head", latest, "--request-id", revise))
    reviews = d.data()["sprints"][0]["tasks"][0]["commit_reviews"]
    assert [reviews[s]["verdict"] for s in (first, latest)] == ["APPROVE", "REVISE"], reviews
    _evidence(d)
    rid = _sprint_reply(d)
    old = h.run([h.PY, "-I", str(_old_ledger()), *_approve_args(d, rid)], d.repo, d.env)
    assert old.rc != 0 and "latest commit" in old.all, old.all  # control: the old rule blocked on this record
    ok(d.ledger(*_approve_args(d, rid)))
    ok(d.push())
    assert d.data()["sprints"][0]["tasks"][0]["commit_reviews"] == reviews  # kept, not rewritten


def test_record_whose_request_left_the_pm_log_does_not_block():
    d = hkd.Delivery("sync_gone")
    data = d.data()
    data["sprints"][0]["tasks"][0]["commit_reviews"] = {
        d.code: {"request_id": "gone", "reply_id": "gone", "verdict": "REVISE"}}
    d.write(data)
    _evidence(d)
    ok(d.ledger(*_approve_args(d, _sprint_reply(d))))
    ok(d.push())


# ---- 1.5 ------------------------------------------------------------------

DOCS = ["harness/rules/CORE.md", "harness/skills/gpt-pm-gate/SKILL.md", "harness/skills/harness-flow/SKILL.md",
        "harness/commands/next.md", "harness/commands/ship.md"]
ONE_PER_SPRINT = re.compile(r"once per sprint|for the full sprint|full[- ]sprint (?:GPT-PM )?(?:diff|APPROVE|approval|review)",
                            re.I)
NO_COMMIT_REVIEW = re.compile(r"no GPT-PM review|do not send the (?:task )?commit to GPT-PM|without (?:a )?GPT-PM review", re.I)
DEMAND = re.compile(r"per-commit (?:path|review|GPT)|(?:each|every) (?:new |resulting |task )?commit[^.\n]{0,60}"
                    r"(?:GPT|gpt-pm|needs? (?:its own )?review)|(?:GPT-PM|gpt-pm)[^.\n]{0,60}(?:each|every) (?:task )?commit|"
                    r"missing (?:GPT-PM )?commit reviews|send that exact commit to GPT-PM", re.I)


def _text(rel):
    return (h.SRC / rel).read_text(encoding="utf-8")


def test_each_procedure_states_one_review_per_sprint_and_no_commit_review():
    for rel in DOCS:
        assert ONE_PER_SPRINT.search(_text(rel)), rel
        assert NO_COMMIT_REVIEW.search(_text(rel)), rel
    for rel in ("harness/rules/CORE.md", "harness/skills/gpt-pm-gate/SKILL.md"):
        assert re.search(r"covered by the internal reviewers'\s+consensus", _text(rel)), rel


def test_no_rule_skill_or_command_under_harness_demands_a_review_of_every_commit():
    found = []
    for p in (h.SRC / "harness").rglob("*.md"):
        for m in DEMAND.finditer(p.read_text(encoding="utf-8")):
            found.append((p.relative_to(h.SRC).as_posix(), m.group(0)))
    assert not found, found
    for old in ("Send the exact commit through the per-commit path", "Complete missing per-commit reviews",
                "Every new commit needs its own review and a new sprint approval",
                "After each task commit, send that exact commit to GPT-PM"):
        assert DEMAND.search(old), old  # the pattern finds the sentences of the removed rule


def test_no_hook_text_under_harness_demands_a_review_of_every_commit():
    found = []
    for p in (h.SRC / "harness" / "hooks").glob("*.py"):
        text = p.read_text(encoding="utf-8")
        for pattern in (r"every commit still requires a review", r"`git commit` is blocked unless [^\n]*review\.js"):
            found += [(p.name, m.group(0)) for m in re.finditer(pattern, text)]
    assert not found, found


def test_ship_and_flow_run_reviewers_once_per_sprint_at_the_final_task():
    """b09d176: one review round at the final task, one record per task; an intermediate task goes on without one."""
    for rel in ("harness/commands/ship.md", "harness/skills/harness-flow/SKILL.md"):
        text = _text(rel)
        assert re.search(r"once per sprint, at the final task", text), rel
        assert re.search(r"every task of the sprint", text), rel
        assert re.search(r"record step 2 for each task|one `review` record per task", text), rel
        assert re.search(r"intermediate tasks? (?:goes|go) to `/next` without (?:a review|a push)", text), rel
        assert not re.search(r"intermediate task[^.\n]*(?:once its internal review|after its internal review|"
                             r"review is recorded)", text, re.I), rel
    assert "goes to `/next` without a review and without a push" in _text("harness/commands/ship.md")
    assert re.search(r"Steps 1-2 run once per sprint[^\n]*intermediate tasks go to `/next`",
                     _text("harness/skills/harness-flow/SKILL.md"))


def test_ship_gives_the_push_in_the_one_accepted_form():
    line = "git push --no-follow-tags --recurse-submodules=no <remote url> <full sha>:refs/heads/"
    text = _text("harness/commands/ship.md")
    assert re.search(re.escape(line) + r"<[^>]*branch>`", text), "push line not found"


if __name__ == "__main__":
    sys.exit(h.run_all(globals(), workers=6))
