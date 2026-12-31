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


def setup(name):
    """(box, older, newer): two commits of the open sprint S2, `older` the parent of `newer`."""
    b = Box(name)
    b.ok("sprint-add", "--id", "S1", "--title", "t")
    b.ok("task-add", "--title", "t")
    two_sprints(b)
    older = commit(b.repo, "a.py", "a = 1\n", "one")
    newer = commit(b.repo, "b.py", "b = 1\n", "two")
    for sha in (LOST, LOST2):
        assert h.git(b.repo, "cat-file", "-e", sha).rc != 0, ("the lost id exists", sha)
    return b, older, newer


def closed_records(box, *ids):
    data = box.data()
    data["sprints"][0]["tasks"][0]["commits"] = list(ids)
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


if __name__ == "__main__":
    sys.exit(h.run_all({k: v for k, v in globals().items()
                        if k.startswith("test_") and (not sys.argv[1:] or sys.argv[1] in k)}, workers=8))
