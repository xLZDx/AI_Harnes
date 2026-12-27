"""S51: `ledger sprint-set`, the backfill it opens for `link-commit`, and four fixes shipped with it (empty-diff agent
runs, cross-sprint commit hook, Cline managed-manifest names), plus: regression runs must start after the verify run
ended, strict link/junction inspection and the Antigravity hook-command parser in tools/build.py.

Everything runs in temporary repositories with tools/ledger.py and tools/build.py of this source tree. Recorded states
the CLI cannot cheaply produce (a regression, an approval, a closed sprint) are written into the temporary ledger.

Usage: python tests/test_s51_sprint_set.py [prefix ...]   (prefixes select tests, e.g. test_a test_b)"""
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HERE = Path(__file__).resolve().parent
s49 = _load("s51_s49", HERE / "test_s49_stale_verify.py")
hkd, h, ok, refused = s49.hkd, s49.h, s49.ok, s49.refused
build = _load("s51_build", h.TOOLS / "build.py")

REASON = "correcting the sprint record"


class Fx:
    """main: c0 -> c1 (both published on origin/main); sprint/s1: u1 -> u2 (unpublished). S1's base is `at`."""

    def __init__(self, name, at="u2"):
        self.repo = h.mk_repo("s51_" + name)
        self.c0 = h.head(self.repo)
        self.c1 = h.commit(self.repo, "p.py", "p = 1\n", "published")
        self.bare = h.fresh("s51_origin_" + name) / "origin.git"
        ok(h.git(self.repo, "init", "-q", "--bare", str(self.bare)))
        ok(h.git(self.repo, "remote", "add", "origin", str(self.bare)))
        self.publish("main", self.c1)
        ok(h.git(self.repo, "checkout", "-q", "-b", "sprint/s1"))
        self.u1 = h.commit(self.repo, "a.py", "a = 1\n", "older work")
        self.u2 = h.commit(self.repo, "b.py", "b = 1\n", "later work")
        ok(h.git(self.repo, "checkout", "-q", getattr(self, at)))
        ok(self.ledger("sprint-add", "--id", "S1", "--title", "one", "--branch", "sprint/s1"))
        ok(self.ledger("task-add", "--sprint", "S1", "--id", "S1-T1", "--title", "t", "--risk", "local"))
        ok(h.git(self.repo, "checkout", "-q", "sprint/s1"))

    def publish(self, branch, sha):
        ok(h.git(self.repo, "push", "-q", "origin", f"{sha}:refs/heads/{branch}"))
        ok(h.git(self.repo, "fetch", "-q", "origin"))

    def ledger(self, *args):
        return h.ledger(self.repo, *args)

    def data(self):
        return h.load_ledger(self.repo)

    def write(self, data):
        (self.repo / ".harness" / "ledger.json").write_text(json.dumps(data), encoding="utf-8")

    def raw(self):
        return (self.repo / ".harness" / "ledger.json").read_bytes()

    def sprint(self, sid="S1"):
        return next(s for s in self.data()["sprints"] if s["id"] == sid)

    def set(self, *args, sid="S1", reason=REASON):
        return self.ledger("sprint-set", sid, *args, "--reason", reason)

    def assert_refused(self, result, needle):
        refused(result, needle)

    def refuse_unchanged(self, needle, *args, **kw):
        before = self.raw()
        refused(self.set(*args, **kw), needle)
        assert self.raw() == before, "a refused sprint-set changed the ledger"

    def stored(self, approval_sprint, head=None):
        """Put a regression on S1 (and S2 when present) and a stored approval into the ledger."""
        data = self.data()
        for s in data["sprints"]:
            s["regression"] = {"head": head or self.u2, "marker": s["id"]}
        data["approval"] = {"head": head or self.u2, "by": "GPT-PM"}
        if approval_sprint:
            data["approval"]["sprint"] = approval_sprint
        self.write(data)


# ---- A. --branch -----------------------------------------------------------

def test_a_branch_change_writes_the_event_with_before_after_reason():
    f = Fx("a_ok")
    ok(h.git(f.repo, "branch", "delivery"))
    ok(f.set("--branch", "delivery"))
    assert f.sprint()["branch"] == "delivery"
    assert f.sprint()["base"] == f.u2
    events = [e for e in f.data()["events"] if e["kind"] == "sprint-set"]
    assert len(events) == 1, events
    e = events[0]
    assert (e["sprint"], e["before"], e["after"], e["reason"]) == (
        "S1", {"branch": "sprint/s1", "base": f.u2}, {"branch": "delivery", "base": f.u2}, REASON), e


def test_a_unknown_and_closed_sprint_are_refused():
    f = Fx("a_closed")
    ok(h.git(f.repo, "branch", "delivery"))
    f.refuse_unchanged("sprint S9 not found", "--branch", "delivery", sid="S9")
    data = f.data()
    data["sprints"][0]["state"] = "closed"
    f.write(data)
    f.refuse_unchanged("is closed", "--branch", "delivery")
    f.refuse_unchanged("is closed", "--base", f.c1)


def test_a_main_master_missing_and_non_branch_names_are_refused():
    f = Fx("a_names")
    ok(h.git(f.repo, "branch", "master"))  # main and master both exist: only the name rule can refuse
    ok(h.git(f.repo, "tag", "only-a-tag"))
    f.refuse_unchanged("cannot be main or master", "--branch", "main")
    f.refuse_unchanged("cannot be main or master", "--branch", "master")
    for name in ("nope", "only-a-tag", f.u1, "origin/main"):
        f.refuse_unchanged("does not exist", "--branch", name)


def test_a_branch_of_another_open_sprint_is_refused_and_of_a_closed_one_is_free():
    f = Fx("a_taken")
    ok(h.git(f.repo, "branch", "sprint/s2"))
    ok(f.ledger("sprint-add", "--id", "S2", "--title", "two", "--branch", "sprint/s2"))
    f.refuse_unchanged("already belongs to open sprint S2", "--branch", "sprint/s2")
    data = f.data()
    data["sprints"][1]["state"] = "closed"
    f.write(data)
    ok(f.set("--branch", "sprint/s2"))
    assert f.sprint()["branch"] == "sprint/s2"


def test_a_neither_option_and_short_reason_are_refused_ten_characters_pass():
    f = Fx("a_reason")
    ok(h.git(f.repo, "branch", "delivery"))
    f.refuse_unchanged("needs --branch or --base")
    f.refuse_unchanged("at least 10 characters", "--branch", "delivery", reason="123456789")
    f.refuse_unchanged("at least 10 characters", "--branch", "delivery", reason="   123456789     ")
    f.refuse_unchanged("at least 10 characters", "--base", f.c1, reason="")
    before = f.raw()
    assert f.ledger("sprint-set", "S1", "--branch", "delivery").rc != 0  # --reason absent
    assert f.raw() == before
    ok(f.set("--branch", "delivery", reason="1234567890"))


def test_a_valid_branch_with_invalid_base_changes_nothing():
    f = Fx("a_atomic")
    ok(h.git(f.repo, "branch", "delivery"))
    f.stored("S1")
    f.refuse_unchanged("must be an ancestor", "--branch", "delivery", "--base", f.u2)


# ---- B. --base -------------------------------------------------------------

def test_b_base_moves_back_to_a_published_ancestor():
    f = Fx("b_ok")
    ok(f.set("--base", f.c1))
    assert f.sprint()["base"] == f.c1
    e = [e for e in f.data()["events"] if e["kind"] == "sprint-set"][-1]
    assert (e["before"]["base"], e["after"]["base"], e["reason"]) == (f.u2, f.c1, REASON), e
    ok(f.set("--base", f.c0[:10]))  # further back, short sha
    assert f.sprint()["base"] == f.c0


def test_b_published_through_master_only_is_accepted():
    f = Fx("b_master")
    f.publish("master", f.u1)  # origin/main stays at c1
    ok(f.set("--base", f.u1))
    assert f.sprint()["base"] == f.u1


def test_b_descendant_same_and_unrelated_commits_are_refused_even_when_published():
    f = Fx("b_refuse", at="c1")
    f.publish("main", f.u2)  # u1 and u2 are published, so only ancestry can refuse them
    f.refuse_unchanged("must be an ancestor", "--base", f.u1)
    f.refuse_unchanged("must be an ancestor", "--base", f.u2)
    f.refuse_unchanged("must be an ancestor", "--base", f.c1)
    ok(h.git(f.repo, "checkout", "-q", "--orphan", "other"))
    unrelated = h.commit(f.repo, "z.py", "z = 1\n", "unrelated")
    f.publish("master", unrelated)
    f.refuse_unchanged("must be an ancestor", "--base", unrelated)


def test_b_unpublished_ancestor_is_refused():
    f = Fx("b_unpub")
    f.publish("feature", f.u2)  # on origin, but not on origin's main or master
    f.refuse_unchanged("is not published", "--base", f.u1)
    before = f.raw()
    assert f.set("--base", "0" * 40).rc != 0
    assert f.raw() == before


# ---- C. recorded regression and approval ------------------------------------

def test_c_sprint_set_drops_its_regression_and_its_own_approval_only():
    for i, (kind, approval_sprint, kept) in enumerate(
            [(k, sp, sp != "S1") for k in ("branch", "base") for sp in ("S1", "S2", None)]):
        f = Fx(f"c{i}")
        ok(h.git(f.repo, "branch", "delivery"))
        ok(h.git(f.repo, "branch", "sprint/s2"))
        ok(f.ledger("sprint-add", "--id", "S2", "--title", "two", "--branch", "sprint/s2"))
        f.stored(approval_sprint)
        approval = f.data()["approval"]
        ok(f.set(*(("--branch", "delivery") if kind == "branch" else ("--base", f.c1))))
        assert "regression" not in f.sprint(), (kind, approval_sprint)
        assert f.sprint("S2")["regression"]["marker"] == "S2"
        assert f.data()["approval"] == (approval if kept else None), (kind, approval_sprint, f.data()["approval"])


# ---- D. link-commit after widening ------------------------------------------

def _link(f, sha):
    return f.ledger("link-commit", "S1-T1", "--head", sha)


def _commits(f):
    return h.task(f.repo, "S1-T1")["commits"]


def test_d_without_widening_older_commits_stay_refused():
    f = Fx("d_narrow")
    f.stored(None)
    refused(_link(f, f.u1), "is not after sprint S1 baseline")
    assert _commits(f) == []
    g = Fx("d_approved", at="c1")  # after the baseline: only the stored approval can refuse
    g.stored(None)
    refused(_link(g, g.u1), "predates or equals prior approved head")
    assert _commits(g) == []


def test_d_branch_change_alone_does_not_open_the_backfill():
    f = Fx("d_branch", at="c1")
    ok(h.git(f.repo, "branch", "delivery"))
    f.stored(None)
    ok(f.set("--branch", "delivery"))
    refused(_link(f, f.u1), "predates or equals prior approved head")


def test_d_widening_accepts_unpublished_commits_under_a_sprintless_approval():
    f = Fx("d_wide")
    f.stored(None)
    ok(f.set("--base", f.c1))
    assert f.data()["approval"]["head"] == f.u2
    ok(_link(f, f.u2))
    ok(_link(f, f.u1))
    assert _commits(f) == [f.u1, f.u2]
    ok(_link(f, f.u1))  # repeated link does not duplicate
    assert _commits(f) == [f.u1, f.u2]


def test_d_published_commit_stays_refused_after_widening():
    f = Fx("d_published")
    f.stored(None)
    ok(f.set("--base", f.c0))
    refused(_link(f, f.c1), "predates or equals prior approved head")
    assert _commits(f) == []


# ---- E. a linked older commit still needs its own review --------------------

def test_e_linked_commit_needs_a_review_receipt_before_sprint_approval():
    d = hkd.Delivery("s51_receipt", sprint=False)
    published = h.head(d.repo)
    older = d.commit("a.py", "value = 1\n", "Task: S1-T1")
    ok(d.ledger("sprint-add", "--id", "S1", "--title", "one", "--branch", "sprint/s1"))
    ok(d.ledger("task-add", "--sprint", "S1", "--id", "S1-T1", "--title", "t", "--risk", "local"))
    newer = d.task_commit("b.py", "value = 2\n")
    ok(d.ledger("sprint-set", "S1", "--base", published, "--reason", REASON))
    ok(d.ledger("link-commit", "S1-T1", "--head", older))
    assert d.data()["sprints"][0]["tasks"][0]["commits"] == [older, newer]
    rid = d.reply("COMMIT S1-T1", newer)
    ok(d.ledger("review-commit", "S1-T1", "--head", newer, "--request-id", rid))
    result = d.approve()
    refused(result, "missing commit review receipt", older[:12])
    d.assert_not_approved()
    d.evidence()  # control: with the older commit reviewed too the same sprint is approved
    ok(d.approve())
    assert d.data()["approval"]["head"] == newer


# ---- F. agent runs bound to an empty diff -----------------------------------

def test_f_run_before_change_and_revert_does_not_verify_the_revert():
    d = s49.Sprint("s51_revert")
    d.agent()  # clean run on commit A
    d.task_commit("a.py", "value = 2\n")
    d.task_commit("a.py", "value = 1\n")  # same content as A, net diff empty
    refused(d.claim_pass(), s49.NOT_BOUND)
    assert not d.data()["sprints"][0]["tasks"][0].get("verify")
    d.agent()  # control: a run on the revert itself counts
    ok(d.claim_pass())


def test_f_run_before_revert_with_docs_commit_on_top_is_refused():
    d = s49.Sprint("s51_revert_docs")
    d.agent()
    d.task_commit("a.py", "value = 2\n")
    d.task_commit("a.py", "value = 1\n")
    d.task_commit("docs/note.md", "note\n")
    refused(d.claim_pass(), s49.NOT_BOUND)


def test_f_pre_commit_run_with_the_matching_diff_is_accepted():
    d = s49.Sprint("s51_precommit")
    (d.repo / "a.py").write_text("value = 7\n", encoding="utf-8", newline="\n")
    d.agent()  # run on the uncommitted change
    assert d.last_run()["head_at_stop"] == d.code
    sha = d.task_commit("a.py", "value = 7\n")
    ok(d.claim_pass())
    assert d.data()["sprints"][0]["tasks"][0]["verify"]["task_commit"] == sha


def test_f_pre_commit_run_on_a_different_diff_is_refused():
    d = s49.Sprint("s51_precommit_other")
    (d.repo / "a.py").write_text("value = 7\n", encoding="utf-8", newline="\n")
    d.agent()
    d.task_commit("a.py", "value = 8\n")
    refused(d.claim_pass(), s49.NOT_BOUND)


# ---- G. commit hook across sprints ------------------------------------------

def _two_sprints(name):
    f = Fx(name)
    ok(f.ledger("task-add", "--sprint", "S1", "--id", "S1-T2", "--title", "u", "--risk", "local"))
    ok(f.ledger("sprint-add", "--id", "S2", "--title", "two", "--branch", "sprint/s2"))
    ok(f.ledger("task-add", "--sprint", "S2", "--id", "S2-T1", "--title", "v", "--risk", "local"))
    return f


def _hooked(f, *trailers):
    sha = h.commit(f.repo, "c.py", f"c = {trailers!r}\n", "work", *trailers)
    result = f.ledger("commit-hook")
    ok(result)
    return sha, result


def _hook_errors(f):
    return [e["message"] for e in f.data()["events"] if e["kind"] == "hook-error"]


def test_g_commit_naming_two_open_sprints_is_recorded_for_the_first_only():
    for i, (trailers, first, second, owner) in enumerate([
            (("Task: S1-T1, S2-T1",), "S1-T1", "S2-T1", "S1"),
            (("Task: S2-T1\nTask: S1-T1",), "S2-T1", "S1-T1", "S2")]):
        f = _two_sprints(f"g_cross{i}")
        sha, result = _hooked(f, *trailers)
        assert h.task(f.repo, first)["commits"] == [sha]
        assert h.task(f.repo, second)["commits"] == []
        errors = _hook_errors(f)
        assert len(errors) == 1 and sha[:12] in errors[0] and second in errors[0] and owner in errors[0], errors
        assert "HARNESS HOOK ERROR" in result.err, result.all


def test_g_rerun_of_the_hook_does_not_move_the_commit_to_the_second_sprint():
    f = _two_sprints("g_rerun")
    sha, _ = _hooked(f, "Task: S1-T1, S2-T1")
    ok(f.ledger("commit-hook"))
    assert h.task(f.repo, "S1-T1")["commits"] == [sha]
    assert h.task(f.repo, "S2-T1")["commits"] == []


def test_g_two_tasks_of_one_sprint_both_get_the_commit():
    f = _two_sprints("g_same")
    sha, _ = _hooked(f, "Task: S1-T1, S1-T2")
    assert h.task(f.repo, "S1-T1")["commits"] == [sha]
    assert h.task(f.repo, "S1-T2")["commits"] == [sha]
    assert _hook_errors(f) == []


# ---- H. Cline managed manifest ----------------------------------------------

def _cline(name, *bad):
    """A Cline home whose previous manifest lists a legitimate stale skill plus the given names."""
    root = h.fresh("s51_cline_" + name).resolve()
    home = root / "home"
    stale = home / "skills" / "old" / "SKILL.md"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"old skill\n")
    files = {"skills/old/SKILL.md": hashlib.sha256(b"old skill\n").hexdigest()}
    for rel in bad:
        files[rel] = hashlib.sha256(b"victim\n").hexdigest()  # matching hash: only the name check protects the file
    (home / ".harness-managed.json").write_text(json.dumps({"files": files}), encoding="utf-8")
    return root, home, stale


def _tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_h_unsafe_manifest_names_are_refused_and_nothing_is_deleted():
    cases = {
        "parent": lambda root, home: ("../x", root / "x"),
        "nested_parent": lambda root, home: ("skills/../../x", root / "x"),
        "absolute": lambda root, home: ((root / "x").as_posix()[2:], root / "x"),
        "drive": lambda root, home: ((root / "x").as_posix(), root / "x"),
        "backslash": lambda root, home: ("skills\\old\\x.md", home / "skills" / "old" / "x.md"),
        "outside_folder": lambda root, home: ("notes/x.md", home / "notes" / "x.md"),
    }
    for name, make in cases.items():
        root, home, stale = _cline(name)
        rel, victim = make(root, home)
        victim.parent.mkdir(parents=True, exist_ok=True)
        victim.write_bytes(b"victim\n")
        manifest = json.loads((home / ".harness-managed.json").read_text(encoding="utf-8"))
        manifest["files"][rel] = hashlib.sha256(b"victim\n").hexdigest()
        (home / ".harness-managed.json").write_text(json.dumps(manifest), encoding="utf-8")
        before = _tree(root)
        try:
            build.emit_cline(home, "core\n", root / "backup")
        except ValueError as exc:
            assert "outside the managed folders" in str(exc), (name, exc)
        else:
            raise AssertionError(f"{name}: {rel!r} was accepted")
        assert _tree(root) == before, (name, sorted(set(before) ^ set(_tree(root))))
        assert not (root / "backup").exists(), name


def test_h_legitimate_stale_skill_is_removed_and_backed_up():
    root, home, stale = _cline("legit")
    build.emit_cline(home, "core\n", root / "backup")
    assert not stale.exists()
    assert (root / "backup" / "skills" / "old" / "SKILL.md").read_bytes() == b"old skill\n"
    assert (home / "rules" / "harness-v2.md").read_bytes() == b"core\n"


# ---- I. a regression run must start after every verify run has ended ---------

TESTER = "functional-test-reviewer"


class Runs(s49.Sprint):
    """S49's sprint with agent runs of chosen times written into the hook state, so overlap is deterministic."""

    def __init__(self, name):
        super().__init__(name)
        self.t = time.time()

    def record(self, *runs):
        """Replace the registry with finished clean runs on HEAD: (role, start offset, stop offset)."""
        folder = Path(self.env["HARNESS_HOOK_STATE"]) / "agents"
        folder.mkdir(parents=True, exist_ok=True)
        entries = [{"type": role, "start": self.t + a, "stop": self.t + b, "project": str(self.repo.resolve()),
                    "session": "s", "head_at_stop": h.head(self.repo),
                    "product_diff_hash": hashlib.sha256(b"").hexdigest(), "snapshot_ok": True, "snapshot_version": 5}
                   for role, a, b in runs]
        (folder / "active.json").write_text(json.dumps({"agents": entries}), encoding="utf-8")

    def verify_run(self, start, stop, tid="S1-T1"):
        self.record((TESTER, start, stop))
        ok(self.claim_pass(tid))

    def regress_from(self, start, covered="S1-T1"):
        self.record((TESTER, start, start + 500))
        return self.regression(covered)

    def verify_record(self):
        return self.data()["sprints"][0]["tasks"][0]["verify"]


def test_i_verify_stores_the_end_of_the_run_the_latest_of_all_roles():
    d = Runs("s51_stop")
    d.record((TESTER, 0, 100), ("tdd-guide", 1, 300))
    ok(d.ledger("verify", "S1-T1", "--result", "pass", "--by", f"{TESTER},tdd-guide", "--evidence", "x"))
    v = d.verify_record()
    assert (v["run_start"], v["run_stop"]) == (d.t + 1, d.t + 300), (v, d.t)


def test_i_regression_started_during_the_verify_run_is_refused():
    d = Runs("s51_overlap")
    d.verify_run(0, 100)
    for start in (50, 100):  # during the run, and at the very instant it ended
        refused(d.regress_from(start), "no confirmed finished")
        assert d.recorded_regression_head() is None
    ok(d.regress_from(101))
    assert d.recorded_regression_head() == h.head(d.repo)


def test_i_regression_waits_for_the_latest_ending_verify_of_all_tasks():
    d = Runs("s51_two")
    d.verify_run(0, 100)  # before the second task's commit: the run is bound to the HEAD it tested
    d.add_task("S1-T2")
    d.task_commit("b.py", "other = 1\n", "S1-T2")
    d.verify_run(10, 20, "S1-T2")  # started later, ended earlier
    refused(d.regress_from(50, "S1-T1,S1-T2"), "no confirmed finished")
    ok(d.regress_from(101, "S1-T1,S1-T2"))


def test_i_regression_falls_back_to_run_start_without_run_stop():
    d = Runs("s51_old_record")
    d.verify_run(100, 900)
    data = d.data()
    del data["sprints"][0]["tasks"][0]["verify"]["run_stop"]
    d.write(data)
    refused(d.regress_from(99), "no confirmed finished")
    ok(d.regress_from(101))


def test_i_approve_requires_the_regression_to_start_after_run_stop():
    d = hkd.Delivery("s51_stop_approve")
    d.evidence()  # verify run_start 100, regression run started at 200

    def verify_times(start, **stop):
        data = d.data()
        v = data["sprints"][0]["tasks"][0]["verify"]
        v.pop("run_stop", None)
        v.update(run_start=start, **stop)
        d.write(data)

    for start, stop in ((100.0, {"run_stop": 250.0}), (100.0, {"run_stop": 200.0}), (200.0, {}),
                        (250.0, {"run_stop": None})):
        verify_times(start, **stop)
        refused(d.approve(), "requires a fresh `sprint-regression S1")
        d.assert_not_approved()
    for start, stop in ((100.0, {"run_stop": 199.0}), (199.0, {}), (199.0, {"run_stop": None})):
        verify_times(start, **stop)
        ok(d.approve())


# ---- J. link and junction inspection in tools/build.py -----------------------

def _raising_lstat(target, error):
    real = Path.lstat

    def lstat(self, *args, **kwargs):
        if self == target:
            raise error(str(self))
        return real(self, *args, **kwargs)

    return mock.patch.object(Path, "lstat", lstat)


def _raises(kind, call, *args):
    try:
        call(*args)
    except kind as exc:
        return exc
    raise AssertionError(f"{call.__name__}{args} did not raise {kind.__name__}")


def test_j_only_confirmed_absence_means_no_link():
    folder = h.fresh("s51_lstat").resolve()
    target = folder / "f"
    target.write_text("x", encoding="utf-8")
    assert build._is_link_or_junction(target) is False
    assert build._is_link_or_junction(folder) is False
    assert build._is_link_or_junction(folder / "missing") is False
    for error in (FileNotFoundError, NotADirectoryError):
        with _raising_lstat(target, error):
            assert build._is_link_or_junction(target) is False, error
            build._validate_no_redirect(target, "x")
    for error in (PermissionError, OSError):
        with _raising_lstat(target, error):
            _raises(error, build._is_link_or_junction, target)
            _raises(error, build._validate_no_redirect, target, "x")
    with _raising_lstat(folder, PermissionError):  # an ancestor that cannot be inspected
        _raises(PermissionError, build._validate_no_redirect, target, "x")


def test_j_live_and_dangling_junction_ancestors_are_refused():
    folder = h.fresh("s51_junction").resolve()
    real, link = folder / "real", folder / "link"
    real.mkdir()
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)], capture_output=True, timeout=60)
    assert made.returncode == 0, made
    try:
        for dangling in (False, True):
            if dangling:
                real.rmdir()
                assert not link.exists(), "the junction should be dangling"
            assert build._is_link_or_junction(link) is True, dangling
            for path in (link, link / "a" / "b"):
                assert "link/junction" in str(_raises(ValueError, build._validate_no_redirect, path, "x"))
        _raises(ValueError, build.emit_cline, link / "home", "core\n")
        assert not real.exists()
    finally:
        os.rmdir(link)


# ---- K. Antigravity hook commands --------------------------------------------

def test_k_script_is_found_behind_known_interpreter_options():
    for options in ("", "-I -X utf8", "-W x", "-X utf8 -W ignore", "-s", "-S", "-E", "-B", "-u", "-I -s -S -E -B -u"):
        cmd = f'"C:/Py Dir/python.exe" {options} "C:/a b/script.py" --flag -c'
        assert build._extract_python_script(cmd) == "C:/a b/script.py", cmd


def test_k_code_module_and_unknown_options_give_no_script():
    for options in ("-c code", "-m mod", "-I -c code", "-X utf8 -m mod", "-O", "-i", "--unknown"):
        cmd = f"python {options} C:/r/script.py"
        assert build._extract_python_script(cmd) == "", (cmd, build._extract_python_script(cmd))


def test_k_group_is_owned_only_when_the_command_runs_the_managed_script():
    root = h.fresh("s51_owned").resolve()

    def group(options):
        command = f'python {options} "{(root / "s.py").as_posix()}"'
        return {"PreToolUse": [{"matcher": "x", "hooks": [{"type": "command", "command": command}]}]}

    assert build._antigravity_group_owned(group("-I -X utf8"), [root]) is True
    for options in ("-c pass", "-m http.server", "--unknown"):
        assert build._antigravity_group_owned(group(options), [root]) is False, options
    # control: what the installer itself writes must still be recognised as its own
    python = sys.executable.replace("\\", "/")
    for workspace in (None, root):
        own = build.antigravity_hook_group(root, python, workspace)
        assert build._antigravity_group_owned(own, [root]) is True, (workspace, own)


if __name__ == "__main__":
    wanted = tuple(sys.argv[1:])
    sys.exit(h.run_all({n: g for n, g in list(globals().items())
                        if n.startswith("test_") and (not wanted or n.startswith(wanted))}))
