"""HK-SYNC: the internal review asked for at approval, items R2-R5 of the task's specification (R1 is in
test_hk_sync.py). Expected values come from the specification.

Every repository is temporary with a local bare origin; the PM Bridge log and the agent registry are temporary files.
The agent registry entries are written with the fields the lifecycle hook records (as test_sprint_commit_reviews.py
does); the main R5 case also records its run through the real agent_visibility hook."""
import hashlib
import importlib.util
import json
import sys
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
UNREVIEWED = "without an accepted internal review"
RUNNER = h.SRC / "harness" / "hooks" / "run_hook.py"
CLEAN = hashlib.sha256(b"").hexdigest()
TESTER = "functional-test-reviewer"


def _accepted(commit):
    return {"result": "accepted", "findings": 0, "at": "2026-01-01T00:00:00Z", "task_commit": commit}


def _tasks(d):
    return d.data()["sprints"][0]["tasks"]


def _set(d, index, **fields):
    data = d.data()
    data["sprints"][0]["tasks"][index].update(fields)
    d.write(data)


def _add(d, tid="S1-T2", risk="local"):
    ok(d.ledger("task-add", "--sprint", "S1", "--id", tid, "--title", "u", "--risk", risk))


def _evidence(d):
    """Passing verify and sprint regression for every task with a commit; accepted review for S1-T1 only."""
    data = d.data()
    sprint = data["sprints"][0]
    for n, t in enumerate(sprint["tasks"]):
        if not t["commits"]:
            continue
        t["verify"] = {"result": "pass", "run_start": 100.0, "run_stop": 101.0, "task_commit": t["commits"][-1]}
        t["review"] = _accepted(t["commits"][-1]) if n == 0 else None
    sprint["regression"] = {"head": h.head(d.repo), "run_starts": {TESTER: 200.0}, "oldest_run_start": 200.0,
                            "declared_covered_tasks": [t["id"] for t in sprint["tasks"]]}
    d.write(data)


def _rid(d):
    return d.reply("SPRINT S1", h.head(d.repo), d.marker())


def _approve(d, rid):
    return d.ledger("approve", "--sprint", "S1", "--target", "main", "--head", h.head(d.repo), "--request-id", rid)


def _refused_unreviewed(d, rid, tid="S1-T2"):
    result = _approve(d, rid)
    refused(result, UNREVIEWED, tid)
    d.assert_not_approved()


def _block(d, tid="S1-T2"):
    ok(d.ledger("block", tid, "--class", "EXTERNAL", "--cause", "test: waits for a supplier"))


# ---- R2 ---------------------------------------------------------------

def test_r2_a_blocked_task_with_an_outgoing_product_commit_needs_the_review():
    d = hkd.Delivery("r2_code")
    _add(d)
    d.task_commit("b.py", "other = 1\n", "S1-T2")
    _evidence(d)
    _block(d)
    rid = _rid(d)
    _refused_unreviewed(d, rid)
    _set(d, 1, review=_accepted(_tasks(d)[1]["commits"][-1]))
    ok(_approve(d, rid))  # control
    ok(d.push())
    _set(d, 1, review=None)
    refused(d.push(), "push blocked", UNREVIEWED, "S1-T2")
    refused(d.manual_check(), "push blocked", UNREVIEWED, "S1-T2")


def test_r2_a_product_commit_under_later_docs_commits_still_counts():
    d = hkd.Delivery("r2_mixed")
    _add(d)
    d.task_commit("b.py", "other = 1\n", "S1-T2")
    d.task_commit("docs/n.md", "note\n", "S1-T2")
    _evidence(d)
    _block(d)
    _refused_unreviewed(d, _rid(d))


def test_r2_a_blocked_task_with_docs_or_tests_commits_only_or_none_is_exempt():
    for name, files in (("r2_docs", ["docs/n.md"]), ("r2_tests", ["tests/test_n.py"]),
                        ("r2_both", ["docs/n.md", "tests/test_n.py"]), ("r2_none", [])):
        d = hkd.Delivery(name)
        _add(d)
        for rel in files:
            d.task_commit(rel, "note = 1\n", "S1-T2")
        _evidence(d)
        _block(d)
        ok(_approve(d, _rid(d)))
        ok(d.push())
        ok(d.push("main"))


def test_r2_a_blocked_task_whose_commits_are_all_published_is_exempt():
    d = hkd.Delivery("r2_published")
    _add(d)
    published = d.task_commit("b.py", "other = 1\n", "S1-T2")
    ok(h.git(d.repo, "push", "-q", "origin", f"{published}:refs/heads/main"))
    ok(h.git(d.repo, "fetch", "-q", "origin"))
    d.task_commit("a.py", "value = 2\n")
    _evidence(d)
    _block(d)
    ok(_approve(d, _rid(d)))
    ok(d.push())
    ok(d.push("main"))


def test_r2_one_outgoing_product_commit_among_published_ones_counts():
    d = hkd.Delivery("r2_partly")
    _add(d)
    published = d.task_commit("b.py", "other = 1\n", "S1-T2")
    ok(h.git(d.repo, "push", "-q", "origin", f"{published}:refs/heads/main"))
    ok(h.git(d.repo, "fetch", "-q", "origin"))
    d.task_commit("c.py", "more = 1\n", "S1-T2")
    _evidence(d)
    _block(d)
    _refused_unreviewed(d, _rid(d))


# ---- R3 ---------------------------------------------------------------

def test_r3_a_trivial_task_with_docs_only_commits_needs_no_review():
    for name, routing in (("r3_docs", None), ("r3_docs_triv", {"risk": "trivial"})):
        d = hkd.Delivery(name)
        _add(d, risk="trivial")
        d.task_commit("docs/n.md", "note\n", "S1-T2")
        d.task_commit("tests/test_n.py", "note = 1\n", "S1-T2")
        _evidence(d)
        _set(d, 1, routing=routing)
        ok(_approve(d, _rid(d)))
        ok(d.push())
        ok(d.push("main"))


def test_r3_a_trivial_task_with_a_product_commit_needs_the_review():
    for name, routing in (("r3_code", None), ("r3_code_triv", {"risk": "trivial"})):
        d = hkd.Delivery(name)
        _add(d, risk="trivial")
        d.task_commit("b.py", "other = 1\n", "S1-T2")
        d.task_commit("docs/n.md", "note\n", "S1-T2")
        _evidence(d)
        _set(d, 1, routing=routing)
        rid = _rid(d)
        _refused_unreviewed(d, rid)
        _set(d, 1, review=_accepted(_tasks(d)[1]["commits"][-1]))
        ok(_approve(d, rid))


def test_r3_a_trivial_docs_task_that_routing_calls_risky_needs_the_review():
    d = hkd.Delivery("r3_routed")
    _add(d, risk="trivial")
    d.task_commit("docs/n.md", "note\n", "S1-T2")
    _evidence(d)
    _set(d, 1, routing={"risk": "risky"})
    rid = _rid(d)
    _refused_unreviewed(d, rid)
    _set(d, 1, review=_accepted(_tasks(d)[1]["commits"][-1]))
    ok(_approve(d, rid))


# ---- R4 ---------------------------------------------------------------

def test_r4_a_review_value_that_is_not_an_object_counts_as_missing():
    d = hkd.Delivery("r4_shape")
    _add(d)
    d.task_commit("b.py", "other = 1\n", "S1-T2")
    _evidence(d)
    rid = _rid(d)
    good = _accepted(_tasks(d)[1]["commits"][-1])
    bad = ("accepted", ["accepted"], [good], 1, True)
    for value in bad:
        _set(d, 1, review=value)
        _refused_unreviewed(d, rid)
    _set(d, 1, review=good)
    ok(_approve(d, rid))
    for value in bad:
        _set(d, 1, review=value)
        for result in (d.push(), d.manual_check()):
            refused(result, "push blocked", UNREVIEWED, "S1-T2")


# ---- R5 ---------------------------------------------------------------

def _state(d):
    d.env.setdefault("HARNESS_HOOK_STATE", str(h.fresh("r5_state")))
    folder = Path(d.env["HARNESS_HOOK_STATE"]) / "agents"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "active.json"


def _when(d, sha):
    return int(ok(h.git(d.repo, "show", "-s", "--format=%ct", sha)).out)


def _run(d, role="code-reviewer", head=None, start=None, **extra):
    head = head or h.head(d.repo)
    start = _when(d, head) + 1 if start is None else start
    entry = {"type": role, "start": start, "stop": start + 1, "project": str(d.repo.resolve()), "session": "s",
             "head_at_stop": head, "product_diff_hash": CLEAN, "snapshot_ok": True, "snapshot_version": 5, **extra}
    _state(d).write_text(json.dumps({"agents": [entry]}), encoding="utf-8")


def _review(d, tid):
    return d.ledger("review", tid, "--result", "accepted", "--by", "code-reviewer")


def _sprint(name):
    """S1-T1 (commit d.code) and then S1-T2, each with a product commit."""
    d = hkd.Delivery(name)
    _add(d)
    d.task_commit("b.py", "other = 1\n", "S1-T2")
    _state(d)
    return d


def _not_accepted(d, tid="S1-T1", index=0):
    before = _tasks(d)[index].get("review")
    result = _review(d, tid)
    refused(result, "no confirmed finished code-reviewer agent run")
    assert _tasks(d)[index].get("review") == before, _tasks(d)[index]


def _real_run(d, name, role="code-reviewer"):
    """One finished run as the real lifecycle hook records it; repeated when a loaded machine gives no snapshot.
    The fixture repository does not ignore .harness/, which the hook would record as an uncommitted product file."""
    (d.repo / ".git" / "info" / "exclude").write_text(".harness/\n", encoding="utf-8")
    for attempt in range(3):
        agent_id = f"{name}-{attempt}"
        for event in ("SubagentStart", "SubagentStop"):
            payload = {"hook_event_name": event, "agent_type": role, "agent_id": agent_id, "session_id": "r5",
                       "cwd": str(d.repo)}
            ok(h.run([h.PY, "-s", "-X", "utf8", str(RUNNER), "agent_visibility.py", "--harness-client=claude"],
                     d.repo, d.env, inp=json.dumps(payload)))
        entries = json.loads(_state(d).read_text(encoding="utf-8"))["agents"]
        run = next((e for e in entries if e.get("agent_id") == agent_id), {})
        if run.get("stop") is not None and run.get("snapshot_ok") is True:
            return
    raise AssertionError(f"agent_visibility recorded no usable run: {run}")


def test_r5_one_real_review_run_after_the_last_task_counts_for_both_tasks():
    d = _sprint("r5_real")
    _real_run(d, "r5-review")
    ok(_review(d, "S1-T2"))
    ok(_review(d, "S1-T1"))
    assert [t["review"]["result"] for t in _tasks(d)] == ["accepted", "accepted"]
    assert _tasks(d)[0]["review"]["task_commit"] == d.code
    _evidence(d)
    ok(_review(d, "S1-T1"))
    ok(_review(d, "S1-T2"))
    ok(_approve(d, _rid(d)))


def test_r5_a_run_at_a_later_docs_only_commit_counts():
    d = _sprint("r5_docs")
    d.commit("docs/n.md", "note\n")
    _run(d)
    ok(_review(d, "S1-T1"))
    ok(_review(d, "S1-T2"))


def test_r5_a_run_that_started_before_the_first_task_commit_does_not_count():
    d = _sprint("r5_early")
    _run(d, start=_when(d, d.code) - 100)
    _not_accepted(d)
    _run(d)  # control
    ok(_review(d, "S1-T1"))


def test_r5_a_run_with_a_product_change_in_the_tree_does_not_count():
    d = _sprint("r5_dirty")
    _run(d, product_diff_hash=hashlib.sha256(b"dirty").hexdigest())
    _not_accepted(d)
    _run(d)
    ok(_review(d, "S1-T1"))


def test_r5_a_run_with_product_changed_during_run_does_not_count():
    d = _sprint("r5_changed")
    _run(d, product_changed_during_run=True)
    _not_accepted(d)
    _run(d, product_changed_during_run=False)
    ok(_review(d, "S1-T1"))


def test_r5_a_product_commit_that_no_task_of_the_sprint_records_does_not_count():
    d = _sprint("r5_stray")
    d.commit("stray.py", "stray = 1\n")
    _run(d)
    _not_accepted(d)
    _not_accepted(d, "S1-T2", 1)


def test_r5_a_run_on_a_head_without_the_task_commit_does_not_count():
    d = _sprint("r5_side")
    ok(h.git(d.repo, "checkout", "-q", "-b", "side", "main"))
    other = d.commit("docs/side.md", "note\n")
    ok(h.git(d.repo, "checkout", "-q", "sprint/s1"))
    _run(d, head=other, start=_when(d, h.head(d.repo)) + 1)
    _not_accepted(d)


def test_r5_verify_keeps_the_old_binding():
    d = _sprint("r5_verify")
    _run(d, role=TESTER)
    result = d.ledger("verify", "S1-T1", "--result", "pass", "--by", TESTER, "--evidence", "e")
    refused(result, "no confirmed finished functional-test-reviewer agent run")
    assert not _tasks(d)[0].get("verify")
    ok(d.ledger("verify", "S1-T2", "--result", "pass", "--by", TESTER, "--evidence", "e"))  # control


if __name__ == "__main__":
    sys.exit(h.run_all(globals(), workers=6))
