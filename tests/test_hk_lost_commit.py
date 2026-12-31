"""HK-LOST-1: link-commit when a closed sprint records a commit id that the repository no longer holds.

Plain Python, no pytest: `python -u tests/test_hk_lost_commit.py [name-filter]`. Every case is asked twice: with single git
calls (HARNESS_LEDGER_BULK=off) and with the default open process.
"""
import importlib.util
import sys
from pathlib import Path

_s = importlib.util.spec_from_file_location("gl_cases", Path(__file__).resolve().parent / "test_hk_git_load.py")
g = importlib.util.module_from_spec(_s)
_s.loader.exec_module(g)
c, h, Box, git, commit = g.c, g.h, g.Box, g.git, g.commit

MODES = (("off", {"HARNESS_LEDGER_BULK": "off"}), ("bulk", {}))
LOST, LOST2 = "1234abcd" * 5, "0fedcba9" * 5  # no object of a fresh repository has these ids


def two_sprints(box):
    """S1 closed, S2 open with the task S2-T1. The baseline of S2 is the HEAD at this call."""
    data = box.data()
    data["sprints"][0]["state"] = "closed"
    box.write(data)
    box.ok("sprint-add", "--id", "S2", "--title", "t2")
    box.ok("task-add", "--title", "t2")
    assert box.task("S2-T1")["commits"] == []


def setup(name, pre=False):
    """(box, older, newer): two commits of the open sprint S2, `older` the parent of `newer`. With `pre`, one more commit
    is made before S2 opens, so that a shallow clone can cut the first commit and still hold the baseline of S2."""
    b = Box(name)
    b.ok("sprint-add", "--id", "S1", "--title", "t")
    b.ok("task-add", "--title", "t")
    if pre:
        commit(b.repo, "pre.py", "p = 1\n", "pre")
    two_sprints(b)
    older = commit(b.repo, "a.py", "a = 1\n", "one")
    newer = commit(b.repo, "b.py", "b = 1\n", "two")
    for sha in (LOST, LOST2):
        assert h.git(b.repo, "cat-file", "-e", sha).rc != 0, ("the lost id exists", sha)
    return b, older, newer


def closed_records(box, *ids, approval=None):
    """What the closed sprint S1 recorded: the commits of its task and, when given, its approval head."""
    data = box.data()
    data["sprints"][0]["tasks"][0]["commits"] = list(ids)
    data["sprints"][0].pop("closed_approval_head", None)
    if approval:
        data["sprints"][0]["closed_approval_head"] = approval
    box.write(data)


def ask(box, sha, env):
    """link-commit of `sha` into S2-T1 on the same starting ledger: (result, stored commits afterwards)."""
    saved = box.ledger_file.read_bytes()
    r = box.run("link-commit", "S2-T1", "--head", sha, env=env)
    stored = box.task("S2-T1")["commits"]
    box.ledger_file.write_bytes(saved)
    return r, stored


def accepted(box, sha, *lost, extra=None):
    for mode, env in MODES:
        r, stored = ask(box, sha, {**env, **(extra or {})})
        assert r.rc == 0 and stored == [sha], (mode, r.rc, stored, r.all)
        for gone in lost:
            notes = [line for line in r.err.splitlines() if gone[:12] in line]
            assert notes and all("S1" in line for line in notes), (mode, "no note for", gone[:12], r.err)
            assert gone[:12] not in r.out, (mode, "the note belongs on stderr", r.out)
        if not lost:
            assert not r.err.strip(), (mode, r.err)


def refused_as_older(box, sha, present):
    for mode, env in MODES:
        r, stored = ask(box, sha, env)
        assert r.rc != 0 and stored == [], (mode, r.rc, stored, r.all)
        assert f"predates closed sprint S1 ({present[:12]})" in r.err, (mode, r.err)


# ---- criterion 1 -------------------------------------------------------------------------------------------------

def test_a_lost_commit_of_a_closed_sprint_is_noted_and_the_link_succeeds():
    b, older, newer = setup("lost_ok")
    closed_records(b, LOST)
    accepted(b, older, LOST)


def test_every_lost_commit_is_noted_also_beside_a_present_older_one():
    b, older, newer = setup("lost_two")
    closed_records(b, LOST, older, LOST2)  # `older` is present and `newer` is not its ancestor
    accepted(b, newer, LOST, LOST2)


def test_without_a_lost_commit_there_is_no_note():
    b, older, newer = setup("lost_none")
    closed_records(b, older)
    accepted(b, newer)


def test_a_really_removed_commit_counts_as_lost():
    b, older, newer = setup("lost_gone")
    stray = git(b.repo, "commit-tree", "-p", older, "-m", "stray", older + "^{tree}")
    loose = b.repo / ".git" / "objects" / stray[:2] / stray[2:]
    loose.chmod(0o600)
    loose.unlink()  # an object this case made itself, in its own temporary repository
    closed_records(b, stray)
    accepted(b, newer, stray)


def test_a_sha256_repository_skips_a_lost_commit_too():
    b, first = g.other_format("lost_sha256", "--object-format=sha256")
    two_sprints(b)
    new = commit(b.repo, "b.py", "b = 1\n", "two")
    gone = "1234abcd" * 8
    assert len(new) == len(gone) == 64
    closed_records(b, gone)
    accepted(b, new, gone)


# ---- criterion 2 -------------------------------------------------------------------------------------------------

def test_an_ancestor_of_a_present_commit_of_a_closed_sprint_is_refused():
    b, older, newer = setup("lost_refuse")
    closed_records(b, newer)
    refused_as_older(b, older, newer)


def test_the_refusal_stays_when_the_lost_commit_is_recorded_first():
    b, older, newer = setup("lost_first")
    closed_records(b, LOST, newer)
    refused_as_older(b, older, newer)


def test_the_refusal_stays_when_the_lost_commit_is_recorded_last():
    b, older, newer = setup("lost_last")
    closed_records(b, newer, LOST)
    refused_as_older(b, older, newer)


# ---- criterion 4 (each in both modes, as criterion 3 asks) -------------------------------------------------------

def test_an_object_that_exists_but_is_no_commit_is_not_taken_as_lost():
    b, older, newer = setup("lost_tree")
    closed_records(b, git(b.repo, "rev-parse", older + "^{tree}"))
    for mode, env in MODES:
        r, stored = ask(b, newer, env)
        assert r.rc != 0 and stored == [], (mode, r.rc, stored, r.all)


def unanswered(name, **fake):
    b, older, newer = setup(name)
    closed_records(b, LOST)
    accepted(b, older, LOST)  # the same ledger links while git answers, so the failure below is git's
    for mode, env in MODES:
        log = b.parent / f"{mode}.log"
        log.write_text("")
        r, stored = ask(b, older, {**env, **c.fake_env(log, **fake)})
        assert "--batch-check" in log.read_text(), (mode, "the question was never asked", log.read_text())
        if fake.get("mangle"):
            assert "MANGLED" in log.read_text(), (mode, "nothing was damaged", log.read_text())
        assert r.rc != 0 and stored == [], (mode, r.rc, stored, r.all)


def test_a_failing_existence_question_fails_the_command():
    unanswered("lost_fail", fail="--batch-check")


def test_an_empty_answer_to_the_existence_question_fails_the_command():
    unanswered("lost_empty", mangle="empty")


def test_a_cut_answer_to_the_existence_question_fails_the_command():
    unanswered("lost_half", mangle="half")


def test_an_answer_with_extra_text_fails_the_command():
    unanswered("lost_garbage", mangle="garbage")


# ---- the approval head of a closed sprint -------------------------------------------------------------------------

def test_a_lost_approval_head_of_a_closed_sprint_is_noted_and_the_link_succeeds():
    b, older, newer = setup("ap_lost")
    closed_records(b, approval=LOST)
    accepted(b, older, LOST)


def test_a_lost_approval_head_does_not_hide_a_present_recorded_commit():
    b, older, newer = setup("ap_lost_refuse")
    closed_records(b, newer, approval=LOST)
    refused_as_older(b, older, newer)


def test_a_present_approval_head_refuses_its_ancestors_and_itself():
    b, older, newer = setup("ap_present")
    for records in ((), (LOST,)):  # a lost task commit beside it changes nothing
        closed_records(b, *records, approval=newer)
        for sha in (older, newer):
            for mode, env in MODES:
                r, stored = ask(b, sha, env)
                assert r.rc != 0 and stored == [], (mode, r.rc, stored, r.all)
                assert f"predates closed sprint S1 approval {newer[:12]}" in r.err, (mode, r.err)


def test_a_present_approval_head_allows_a_later_commit():
    b, older, newer = setup("ap_later")
    closed_records(b, approval=older)
    accepted(b, newer)


# ---- shallow clone: a missing id is not taken as lost ------------------------------------------------------------

def shallow(name):
    """(full box, box of a depth-3 clone with the same ledger, older, newer, a commit the clone does not hold)."""
    b, older, newer = setup(name, pre=True)
    cut = git(b.repo, "rev-list", "--max-parents=0", "HEAD")
    parent = h.fresh(name + "_clone")
    git(b.repo, "clone", "-q", "--depth", "3", b.repo.as_uri(), str(parent / "proj"))
    s = Box(name, parent=parent)
    assert git(s.repo, "rev-parse", "--is-shallow-repository") == "true"
    assert h.git(s.repo, "cat-file", "-e", cut).rc != 0, "the clone holds the commit that should be cut"
    s.write(b.data())
    return b, s, older, newer, cut


def nothing_linked(box, sha, extra=None):
    saved = box.ledger_file.read_bytes()
    for mode, env in MODES:
        r = box.run("link-commit", "S2-T1", "--head", sha, env={**env, **(extra or {})})
        assert r.rc != 0, (mode, r.all)
        assert box.ledger_file.read_bytes() == saved, (mode, "the ledger changed", box.task("S2-T1")["commits"])


def check_shallow(name, field):
    b, s, older, newer, cut = shallow(name)
    closed_records(s, older)
    accepted(s, newer)  # the clone itself links, so the failures below come from the missing id
    for gone in (cut, LOST):
        if field == "approval":
            closed_records(s, approval=gone)
        else:
            closed_records(s, gone)
        nothing_linked(s, newer)


def test_in_a_shallow_clone_a_missing_recorded_commit_fails_the_command():
    check_shallow("sh_task", "commit")


def test_in_a_shallow_clone_a_missing_approval_head_fails_the_command():
    check_shallow("sh_ap", "approval")


def test_a_failing_shallow_question_fails_the_command():
    b, older, newer = setup("sh_fail")
    closed_records(b, LOST)
    accepted(b, older, LOST)
    log = b.parent / "shallow.log"
    log.write_text("")
    nothing_linked(b, older, c.fake_env(log, fail="--is-shallow-repository"))
    assert "--is-shallow-repository" in log.read_text(), "the question was never asked"


# ---- the commit-link event names what was not checked ------------------------------------------------------------

def link_event(box, sha, env):
    """The commit-link event one successful link writes; the ledger is restored."""
    saved = box.ledger_file.read_bytes()
    r = box.run("link-commit", "S2-T1", "--head", sha, env=env)
    assert r.rc == 0, r.all
    events = [e for e in box.data()["events"] if e["kind"] == "commit-link"]
    box.ledger_file.write_bytes(saved)
    assert len(events) == 1, events
    return events[0]


def test_the_link_event_names_the_sprint_and_every_skipped_id():
    b, older, newer = setup("ev_skipped")
    for records, approval in (((LOST,), None), ((), LOST), ((LOST, older), LOST2)):
        closed_records(b, *records, approval=approval)
        gone = [x for x in (*records, approval) if x in (LOST, LOST2)]
        for mode, env in MODES:
            unchecked = link_event(b, newer, env).get("unchecked")
            assert isinstance(unchecked, list) and len(unchecked) == len(gone), (mode, unchecked)
            for sha in gone:
                assert [u for u in unchecked if "S1" in str(u) and sha in str(u)], (mode, sha, unchecked)


def test_the_link_event_has_no_unchecked_key_when_nothing_was_skipped():
    b, older, newer = setup("ev_none")
    for records, approval in (((), None), ((older,), None), ((older,), older)):
        closed_records(b, *records, approval=approval)
        for mode, env in MODES:
            event = link_event(b, newer, env)
            assert "unchecked" not in event, (mode, records, approval, event)


# ---- the state a real sprint-close leaves: the approval record stays and its head is copied into the closed sprint ----

def closed_by_the_command(box, head, *ids):
    """S1 closed by `sprint-close` while the ledger holds its approval of `head` (the fields `approve` writes).
    Without a PM reply `approve` cannot run here, so the record is written and the closing is the real command."""
    closed_records(box, *ids)
    data = box.data()
    data["sprints"][0]["state"] = "open"
    data["approval"] = {"head": head, "by": "GPT-PM", "at": "2026-12-31T00:00:00+00:00", "evidence": "",
                        "request_id": "req-1", "reply_id": "reply-1", "sprint": "S1"}
    box.write(data)
    box.ok("sprint-close", "S1", "--force")
    data = box.data()
    s1 = data["sprints"][0]
    assert s1["state"] == "closed" and s1["closed_approval_head"] == head, s1
    assert (data["approval"]["head"], data["approval"]["sprint"]) == (head, "S1"), data["approval"]


def test_after_sprint_close_a_lost_approval_head_is_noted_once_and_the_link_succeeds():
    b, older, newer = setup("sc_lost")
    for ids in ((), (LOST,)):  # also when a task of S1 recorded the same id
        closed_by_the_command(b, LOST, *ids)
        for sha in (older, newer):
            accepted(b, sha, LOST)
            for mode, env in MODES:
                r, _ = ask(b, sha, env)
                notes = [line for line in r.err.splitlines() if LOST[:12] in line]
                assert len(notes) == 1, (mode, ids, r.err)
                unchecked = link_event(b, sha, env).get("unchecked")
                assert unchecked and len(unchecked) == 1, (mode, ids, unchecked)
                assert "S1" in unchecked[0] and LOST in unchecked[0], (mode, ids, unchecked)


def test_after_sprint_close_a_present_approval_head_refuses_its_ancestors():
    b, older, newer = setup("sc_present")
    closed_by_the_command(b, newer)
    for sha in (older, newer):
        for mode, env in MODES:
            r, stored = ask(b, sha, env)
            assert r.rc != 0 and stored == [], (mode, r.rc, stored, r.all)
            assert f"approved head {newer[:12]}" in r.err, (mode, r.err)
    closed_by_the_command(b, older)
    accepted(b, newer)


def test_a_lost_approval_head_that_no_closed_sprint_records_fails_the_command():
    b, older, newer = setup("sc_unrecorded")
    closed_by_the_command(b, LOST)
    accepted(b, older, LOST)  # control: recorded by the closed sprint, the same repository links
    for recorded in (None, LOST2):  # nothing recorded, or another head
        data = b.data()
        data["sprints"][0].pop("closed_approval_head", None)
        if recorded:
            data["sprints"][0]["closed_approval_head"] = recorded
        b.write(data)
        for sha in (older, newer):
            nothing_linked(b, sha)


if __name__ == "__main__":
    sys.exit(h.run_all({k: v for k, v in globals().items()
                        if k.startswith("test_") and (not sys.argv[1:] or sys.argv[1] in k)}, workers=8))
