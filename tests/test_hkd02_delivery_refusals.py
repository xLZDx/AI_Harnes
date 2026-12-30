"""HK-D02 protected-delivery refusals, driven through the real ledger CLI and agent hook.

Every repository is temporary (hv2.TMP) with a local bare remote; the PM Bridge log and the hook state are temporary
files outside the repository. Verify/regression evidence for the delivery cases is written into the temporary ledger;
the run-evidence cases (5) record it through the real agent_visibility hook and `ledger verify`."""
import hashlib
import importlib.util
import json
import sys
import uuid
from pathlib import Path

_spec = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_spec)
sys.modules["hv2"] = h
_spec.loader.exec_module(h)

HOOKS = h.SRC / "harness" / "hooks"
ZERO = "0" * 40
STRAY = "recorded by no task"


def ok(result):
    assert result.rc == 0, result.all
    return result


def refused(result, *needles):
    assert result.rc != 0 and "approval ok" not in result.all and "approval bound" not in result.all, result.all
    assert "Traceback" not in result.all, result.all
    for needle in needles:
        assert needle in result.all, (needle, result.all)


class Delivery:
    """A repo on sprint/s1 with a published target branch, one reviewed and verified task commit."""

    def __init__(self, name, sprint=True, target="main"):
        self.target = target
        self.repo = h.mk_repo("hkd02_" + name)
        side = h.fresh("hkd02_side_" + name)
        self.pm, self.bare = side / "pm.jsonl", side / "origin.git"
        self.pm.write_text("", encoding="utf-8")
        self.env = {"HARNESS_PM_BRIDGE_MESSAGES": str(self.pm)}
        if target != "main":
            ok(h.git(self.repo, "branch", "-m", "main", target))
        ok(h.run(["git", "init", "-q", "--bare", str(self.bare)], side))
        ok(h.git(self.repo, "remote", "add", "origin", str(self.bare)))
        ok(h.git(self.repo, "push", "-q", "origin", target))
        ok(h.git(self.repo, "fetch", "-q", "origin"))
        ok(h.git(self.repo, "checkout", "-q", "-b", "sprint/s1"))
        self.code = None
        if sprint:
            ok(self.ledger("sprint-add", "--id", "S1", "--title", "one", "--branch", "sprint/s1"))
            ok(self.ledger("task-add", "--sprint", "S1", "--id", "S1-T1", "--title", "t", "--risk", "local"))
            self.code = self.task_commit("a.py", "value = 1\n")

    def ledger(self, *args, inp=None):
        return h.ledger(self.repo, *args, env=self.env, inp=inp)

    def commit(self, rel, content, *trailer):
        return h.commit(self.repo, rel, content, "change " + rel, *trailer)

    def task_commit(self, rel, content, tid="S1-T1"):
        sha = self.commit(rel, content, f"Task: {tid}")
        ok(self.ledger("commit-hook"))
        return sha

    def data(self):
        return h.load_ledger(self.repo)

    def write(self, data):
        (self.repo / ".harness" / "ledger.json").write_text(json.dumps(data), encoding="utf-8")

    def reply(self, scope, sha, marker=""):
        rid = str(uuid.uuid4())
        head_text = f"HARNESS_REVIEW_SCOPE: {scope}\n" if scope else "review\n"
        rows = [
            {"direction": "outbound", "reviewRequestId": rid, "project": self.repo.name, "text": head_text + marker + f"HEAD: {sha}\n"},
            {"direction": "inbound", "reviewRequestId": rid, "project": self.repo.name, "correlated": True,
             "replyId": "r-" + rid, "text": f"VERDICT: APPROVE\nHEAD: {sha}\n"},
        ]
        with open(self.pm, "a", encoding="utf-8") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))
        return rid

    def marker(self):
        return ok(self.ledger("delivery-scope", "--target", self.target)).out.strip() + "\n"

    def evidence(self):
        """Review receipts for recorded commits, a passing verify, an accepted internal review and a fresh sprint
        regression on HEAD."""
        for sha in self.data()["sprints"][0]["tasks"][0]["commits"]:
            rid = self.reply("COMMIT S1-T1", sha)
            ok(self.ledger("review-commit", "S1-T1", "--head", sha, "--request-id", rid))
        data = self.data()
        sprint = data["sprints"][0]
        sprint["tasks"][0]["verify"] = {"result": "pass", "run_start": 100.0, "run_stop": 101.0,
                                        "task_commit": sprint["tasks"][0]["commits"][-1]}
        sprint["tasks"][0]["review"] = {"result": "accepted", "findings": 0, "at": "2026-01-01T00:00:00Z",
                                        "task_commit": sprint["tasks"][0]["commits"][-1]}
        sprint["regression"] = {"head": h.head(self.repo), "run_starts": {"functional-test-reviewer": 200.0},
                                "oldest_run_start": 200.0, "declared_covered_tasks": ["S1-T1"]}
        self.write(data)

    def approve(self, sprint=True, target=True):
        sha = h.head(self.repo)
        marker = self.marker() if target else ""
        rid = self.reply("SPRINT S1" if sprint else None, sha, marker)
        args = ["approve", "--head", sha, "--request-id", rid]
        args += ["--sprint", "S1"] if sprint else []
        args += ["--target", self.target] if target else []
        return self.ledger(*args)

    def push(self, dest="sprint/s1"):
        advertised = ZERO
        if dest == self.target:
            advertised = h.git(self.repo, "rev-parse", f"refs/remotes/origin/{dest}").out.strip()
        line = f"refs/heads/sprint/s1 {h.head(self.repo)} refs/heads/{dest} {advertised}\n"
        return self.ledger("check-approval", "--remote", "origin", "--url", str(self.bare), inp=line)

    def manual_check(self):
        return self.ledger("check-approval")

    def publish_on_target(self, rel, content):
        """Somebody else moves the target on origin; the local tracking ref is not fetched."""
        other = h.fresh("hkd02_other") / "clone"
        ok(h.run(["git", "clone", "-q", "-b", self.target, str(self.bare), str(other)], other.parent))
        for key, value in (("user.name", "o"), ("user.email", "o@o"), ("core.autocrlf", "false")):
            ok(h.git(other, "config", key, value))
        h.commit(other, rel, content, "published")
        ok(h.git(other, "push", "-q", "origin", self.target))

    def assert_not_approved(self):
        assert self.data().get("approval") is None, self.data()["approval"]

    def assert_delivers(self):
        ok(self.approve())
        assert self.data()["approval"]["head"] == h.head(self.repo)
        assert self.data()["approval"]["delivery_target"] == self.target
        ok(self.push())
        ok(self.push(self.target))


# ---- (1) unrecorded code in the outgoing range ----------------------------

def test_control_fully_recorded_sprint_is_delivered():
    d = Delivery("control")
    d.evidence()
    d.assert_delivers()
    ok(d.manual_check())


def _other_sprint(d, with_commit):
    ok(d.ledger("sprint-add", "--id", "S2", "--title", "two", "--branch", "sprint/s2"))
    if with_commit:
        ok(d.ledger("task-add", "--sprint", "S2", "--id", "S2-T1", "--title", "u", "--risk", "local"))
        data = d.data()
        # recorded work of another sprint that is not part of this outgoing range
        data["sprints"][1]["tasks"][0]["commits"] = ["f" * 40]
        d.write(data)


def test_unrecorded_code_commit_refuses_approval():
    cases = [("src.py", None), ("docs/build.py", None), ("requirements.txt", None),
             ("docs/build.py", False), ("requirements.txt", True), ("src.py", True)]
    for i, (rel, other) in enumerate(cases):
        d = Delivery(f"stray{i}")
        d.evidence()
        if other is not None:
            _other_sprint(d, other)
        stray = d.commit(rel, "x==1\n")
        d.evidence()  # regression on the new HEAD, so only the unrecorded commit can refuse
        result = d.approve()
        # another sprint with recorded work is refused earlier, as unaccounted work
        refused(result, *(["unaccounted active sprint work: S2"] if other else [STRAY, stray[:12]]))
        d.assert_not_approved()


def test_unrecorded_code_commit_refuses_push_even_with_a_stored_approval():
    for i, rel in enumerate(("docs/build.py", "requirements.txt")):
        d = Delivery(f"stored{i}")
        extra = d.task_commit(rel, "x==1\n")
        d.evidence()
        d.assert_delivers()
        data = d.data()
        data["sprints"][0]["tasks"][0]["commits"].remove(extra)
        d.write(data)
        for result in (d.push(), d.push("main"), d.manual_check()):
            refused(result, STRAY, extra[:12])


def test_logs_and_generated_reports_need_no_task():
    for other in (None, True):
        d = Delivery(f"logs{other}")
        if other:
            _other_sprint(d, True)
        d.commit("core/DECISION_LOG.md", "entry\n")
        d.commit("core/LESSONS_LOG.md", "entry\n")
        d.commit("reports/P_PROGRAM_STATUS_LIVE.ru.html", "<p></p>\n")
        d.commit("reports/P_PROGRAM_STATUS_LIVE.ru.html.docs/docs/TDD.html", "<p></p>\n")
        d.evidence()
        d.assert_delivers()


def _publish_and_fetch(d, rel, content):
    d.publish_on_target(rel, content)
    ok(h.git(d.repo, "fetch", "-q", "origin"))


def test_clean_merge_of_published_target_history_is_allowed():
    d = Delivery("merge_clean")
    _publish_and_fetch(d, "published.py", "p = 1\n")
    ok(h.git(d.repo, "merge", "-q", "--no-ff", "-m", "join main", "origin/main"))
    d.evidence()
    d.assert_delivers()


def test_merge_with_hand_added_code_is_refused():
    d = Delivery("merge_evil")
    _publish_and_fetch(d, "published.py", "p = 1\n")
    ok(h.git(d.repo, "merge", "-q", "--no-ff", "--no-commit", "origin/main"))
    (d.repo / "sneaked.py").write_text("s = 1\n", encoding="utf-8", newline="\n")
    ok(h.git(d.repo, "add", "sneaked.py"))
    ok(h.git(d.repo, "commit", "-q", "-m", "join main"))
    merge = h.head(d.repo)
    d.evidence()
    refused(d.approve(), STRAY, merge[:12])
    d.assert_not_approved()


def test_merge_with_resolved_code_conflict_is_refused():
    d = Delivery("merge_conflict")
    _publish_and_fetch(d, "a.py", "value = 99\n")
    assert h.git(d.repo, "merge", "--no-ff", "origin/main").rc != 0
    (d.repo / "a.py").write_text("value = 100\n", encoding="utf-8", newline="\n")
    ok(h.git(d.repo, "add", "a.py"))
    ok(h.git(d.repo, "commit", "-q", "-m", "resolve"))
    merge = h.head(d.repo)
    d.evidence()
    refused(d.approve(), STRAY, merge[:12])
    d.assert_not_approved()


def test_without_any_sprint_an_unrecorded_commit_is_not_refused():
    d = Delivery("nosprint", sprint=False)
    d.commit("docs/build.py", "x = 1\n")
    d.commit("requirements.txt", "x==1\n")
    ok(d.approve(sprint=False))
    assert d.data()["approval"]["head"] == h.head(d.repo)
    ok(d.push())
    ok(d.push("main"))
    ok(d.manual_check())


# ---- (2) a later fail / NOT_RUN verify ------------------------------------

def test_later_fail_or_not_run_refuses_approval_and_push():
    for result_name in ("fail", "NOT_RUN"):
        d = Delivery("late_" + result_name.lower())
        d.evidence()
        d.assert_delivers()
        ok(d.ledger("verify", "S1-T1", "--result", result_name, "--evidence", "later run"))
        for result in (d.push(), d.push("main"), d.manual_check()):
            refused(result, "without a passing verify", "S1-T1")
        data = d.data()
        data["approval"] = None
        d.write(data)
        refused(d.approve(), "without a passing verify", "S1-T1")
        d.assert_not_approved()


# ---- (3) --target is mandatory --------------------------------------------

def test_sprint_approval_without_target_is_refused_when_origin_target_exists():
    for target in ("main", "master"):
        d = Delivery("notarget_" + target, target=target)
        d.evidence()
        refused(d.approve(target=False), "--target")
        d.assert_not_approved()
        d.assert_delivers()


# ---- (4) origin moved or unreadable ---------------------------------------

def test_moved_origin_target_refuses_approval():
    d = Delivery("moved_approve")
    d.evidence()
    marker_before = d.marker()
    d.publish_on_target("published.py", "p = 1\n")
    sha = h.head(d.repo)
    rid = d.reply("SPRINT S1", sha, marker_before)
    refused(d.ledger("approve", "--target", "main", "--sprint", "S1", "--head", sha, "--request-id", rid),
            "changed on origin")
    d.assert_not_approved()


def test_moved_origin_target_refuses_sprint_branch_push_and_manual_check():
    d = Delivery("moved_push")
    d.evidence()
    d.assert_delivers()
    d.publish_on_target("published.py", "p = 1\n")
    refused(d.push(), "changed on origin")
    refused(d.manual_check(), "changed on origin")


def test_target_deleted_on_origin_refuses_push():
    d = Delivery("deleted_target")
    d.evidence()
    d.assert_delivers()
    ok(h.git(d.bare, "update-ref", "-d", "refs/heads/main"))
    refused(d.push(), "changed on origin")


def test_unreadable_origin_refuses_approval_and_push():
    d = Delivery("unreadable")
    d.evidence()
    d.assert_delivers()
    d.bare.rename(d.bare.with_name("gone.git"))
    refused(d.push(), "cannot look up")
    refused(d.manual_check(), "cannot look up")
    data = d.data()
    data["approval"] = None
    d.write(data)
    refused(d.approve(), "cannot look up")
    d.assert_not_approved()


# ---- (5) run evidence bound to the commit ----------------------------------

_HOOK = ("import json,sys; sys.path.insert(0, sys.argv[1]); import agent_visibility as av; "
         "data = json.loads(sys.argv[3]); getattr(av, sys.argv[2])(data, 'claude')")


class Run:
    def __init__(self, name, autocrlf="false"):
        self.repo = h.mk_repo("hkd02_run_" + name)
        ok(h.git(self.repo, "config", "core.autocrlf", autocrlf))
        h.commit(self.repo, ".gitignore", ".harness/\n", "ignore ledger state")
        self.env = {"HARNESS_HOOK_STATE": str(h.fresh("hkd02_state_" + name))}
        ok(self.ledger("sprint-add", "--id", "S1", "--title", "one", "--branch", "main"))
        ok(self.ledger("task-add", "--sprint", "S1", "--id", "S1-T1", "--title", "t", "--risk", "local"))

    def ledger(self, *args):
        return h.ledger(self.repo, *args, env=self.env)

    def agent(self):
        data = {"cwd": str(self.repo), "session_id": "s", "tool_use_id": "tu-" + uuid.uuid4().hex,
                "agent_type": "functional-test-reviewer",
                "tool_input": {"subagent_type": "functional-test-reviewer"}}
        for fn in ("announce_start", "announce_stop"):
            ok(h.run([h.PY, "-I", "-c", _HOOK, str(HOOKS), fn, json.dumps(data)], self.repo, self.env))

    def write(self, rel, raw):
        (self.repo / rel).write_bytes(raw)

    def commit_all(self, task=True):
        ok(h.git(self.repo, "add", "-A"))
        args = ["commit", "-q", "-m", "work"] + (["-m", "Task: S1-T1"] if task else [])
        ok(h.git(self.repo, *args))
        ok(self.ledger("commit-hook"))

    def verify(self):
        return self.ledger("verify", "S1-T1", "--result", "pass", "--by", "functional-test-reviewer",
                           "--evidence", "run")

    def base_file(self):
        self.write("a.py", b"one = 1\ntwo = 2\n")
        self.commit_all(task=False)


def test_crlf_checkout_run_before_commit_is_evidence():
    r = Run("crlf", autocrlf="true")
    r.base_file()
    r.write("a.py", b"one = 1\r\ntwo = 3\r\n")
    r.write("new.py", b"n = 1\r\n")
    r.agent()
    r.commit_all()
    ok(r.verify())


def test_crlf_checkout_run_after_commit_is_evidence():
    r = Run("crlf_after", autocrlf="true")
    r.write("a.py", b"one = 1\r\n")
    r.commit_all()
    r.agent()
    ok(r.verify())


def test_rename_run_before_commit_is_evidence():
    for staged in (True, False):
        r = Run(f"rename{int(staged)}")
        r.base_file()
        if staged:
            ok(h.git(r.repo, "mv", "a.py", "b.py"))
        else:
            (r.repo / "a.py").rename(r.repo / "b.py")
        r.agent()
        r.commit_all()
        ok(r.verify())


def test_content_changed_after_the_run_is_not_evidence():
    for autocrlf in ("true", "false"):
        r = Run("stale_" + autocrlf, autocrlf=autocrlf)
        r.base_file()
        r.write("a.py", b"one = 1\r\ntwo = 3\r\n")
        r.agent()
        r.write("a.py", b"one = 1\r\ntwo = 4\r\n")
        r.commit_all()
        refused(r.verify(), "agent run bound to")


def test_rename_to_another_path_after_the_run_is_not_evidence():
    r = Run("stale_rename")
    r.base_file()
    ok(h.git(r.repo, "mv", "a.py", "b.py"))
    r.agent()
    ok(h.git(r.repo, "mv", "b.py", "c.py"))
    r.commit_all()
    refused(r.verify(), "agent run bound to")


# ---- (F01) the push URL is the remote that counts -------------------------

def _split_urls(d):
    """origin fetches from a second bare copy and pushes to d.bare."""
    fetch = d.bare.with_name("fetch.git")
    ok(h.run(["git", "clone", "-q", "--bare", str(d.bare), str(fetch)], fetch.parent))
    ok(h.git(d.repo, "remote", "set-url", "origin", str(fetch)))
    ok(h.git(d.repo, "remote", "set-url", "--push", "origin", str(d.bare)))
    return fetch


def _move_main(bare, sha_repo):
    """Give `bare` a main SHA of its own without touching the repository under test."""
    other = h.fresh("hkd02_move") / "clone"
    ok(h.run(["git", "clone", "-q", "-b", "main", str(bare), str(other)], other.parent))
    for key, value in (("user.name", "o"), ("user.email", "o@o"), ("core.autocrlf", "false")):
        ok(h.git(other, "config", key, value))
    h.commit(other, sha_repo + ".py", "p = 1\n", "moved")
    ok(h.git(other, "push", "-q", "origin", "main"))


def test_moved_fetch_url_main_does_not_block_delivery_to_push_url():
    d = Delivery("url_fetch_moved")
    _move_main(_split_urls(d), "fetchside")
    d.evidence()
    d.assert_delivers()
    ok(d.manual_check())


def test_moved_push_url_main_refuses_although_fetch_url_is_current():
    d = Delivery("url_push_moved")
    _split_urls(d)
    d.evidence()
    d.assert_delivers()
    _move_main(d.bare, "pushside")
    refused(d.push(), "changed on origin")
    refused(d.manual_check(), "changed on origin")
    data = d.data()
    data["approval"] = None
    d.write(data)
    refused(d.approve(), "changed on origin")
    d.assert_not_approved()


def test_two_push_urls_are_refused():
    d = Delivery("url_two")
    d.evidence()
    d.assert_delivers()
    marker = d.marker()  # delivery-scope itself refuses two push URLs, so take it while there is one
    second = d.bare.with_name("second.git")
    ok(h.run(["git", "clone", "-q", "--bare", str(d.bare), str(second)], second.parent))
    ok(h.git(d.repo, "remote", "set-url", "--push", "origin", str(d.bare)))
    ok(h.git(d.repo, "remote", "set-url", "--add", "--push", "origin", str(second)))
    refused(d.push(), "exactly one push URL")
    refused(d.manual_check(), "exactly one push URL")
    data = d.data()
    data["approval"] = None
    d.write(data)
    sha = h.head(d.repo)
    rid = d.reply("SPRINT S1", sha, marker)
    args = ("approve", "--target", "main", "--sprint", "S1", "--head", sha, "--request-id", rid)
    refused(d.ledger(*args), "exactly one push URL")
    d.assert_not_approved()
    ok(h.git(d.repo, "config", "--unset-all", "remote.origin.pushurl"))
    ok(h.git(d.repo, "remote", "set-url", "--push", "origin", str(d.bare)))
    ok(d.ledger(*args))  # control: the same request is approved once there is one push URL again


def test_second_push_url_refuses_direct_main_push_without_printing_urls():
    d = Delivery("url_two_main")
    d.evidence()
    d.assert_delivers()  # control: the same push to main passes with one push URL
    second = d.bare.with_name("second.git")
    ok(h.run(["git", "clone", "-q", "--bare", str(d.bare), str(second)], second.parent))
    ok(h.git(d.repo, "remote", "set-url", "--push", "origin", str(d.bare)))
    ok(h.git(d.repo, "remote", "set-url", "--add", "--push", "origin", str(second)))
    urls = h.git(d.repo, "remote", "get-url", "--push", "--all", "origin").out.splitlines()
    assert urls == [str(d.bare), str(second)], urls  # the URL handed to the check is still the first one
    result = d.push("main")
    refused(result, "exactly one push URL")
    for path in (d.bare, second):
        assert str(path) not in result.all and path.as_posix() not in result.all, result.all


# ---- (F02) a backslash in a symlink target is not a slash on POSIX --------

_SNAPSHOT = """
import os, sys, pathlib
sys.path.insert(0, sys.argv[1])
import agent_visibility as av
platform, target = sys.argv[2], sys.argv[3]
if platform != "real":  # only the hook's view of os and of this one path is replaced
    class Os:
        name = platform
        def readlink(self, p): return target
        def __getattr__(self, n): return getattr(os, n)
    av.os = Os()
    real_is_symlink = pathlib.Path.is_symlink
    pathlib.Path.is_symlink = lambda p: p.name == "link" or real_is_symlink(p)
print(av._product_diff_snapshot(os.getcwd())[1])
"""


def _link_digest(target):
    """Independent formula: sha256 of path, mode and the git blob id of the link target."""
    oid = hashlib.sha1(b"blob %d\0" % len(target) + target).hexdigest()
    return hashlib.sha256(b"link\x00" + f"120000:{oid}".encode("ascii") + b"\x00").hexdigest()


def _snapshot(repo, platform, target):
    return ok(h.run([h.PY, "-I", "-c", _SNAPSHOT, str(HOOKS), platform, target], repo)).out.strip()


def test_simulated_backslash_link_target_is_kept_on_posix_only():
    repo = h.mk_repo("hkd02_link_sim")
    ok(h.git(repo, "config", "core.symlinks", "false"))
    oid = ok(h.git(repo, "hash-object", "-w", "--stdin", inp="old")).out.strip()
    ok(h.git(repo, "update-index", "--add", "--cacheinfo", f"120000,{oid},link"))
    ok(h.git(repo, "commit", "-q", "-m", "link"))
    (repo / "link").write_bytes(b"d\\f")
    assert _snapshot(repo, "posix", "d\\f") == _link_digest(b"d\\f")
    assert _snapshot(repo, "posix", "d/f") == _link_digest(b"d/f")
    assert _snapshot(repo, "nt", "d\\f") == _link_digest(b"d/f")  # control: Git for Windows stores "/"


def test_real_backslash_symlink_on_posix():
    probe = h.fresh("hkd02_link_probe") / "l"
    try:
        probe.symlink_to("x")
    except (OSError, NotImplementedError) as exc:
        print(f"SKIP real symlink test: cannot create symlinks here ({type(exc).__name__}: {exc})")
        return
    if sys.platform == "win32":
        print("SKIP real symlink test: Windows treats a backslash as a path separator; POSIX behaviour not observable")
        return
    repo = h.mk_repo("hkd02_link_real")
    (repo / "link").symlink_to("d\\f")
    assert _snapshot(repo, "real", "") == _link_digest(b"d\\f")


# ---- (F03) origin has main but no local tracking ref -----------------------

def _drop_tracking(d):
    ok(h.git(d.repo, "update-ref", "-d", f"refs/remotes/origin/{d.target}"))
    assert h.git(d.repo, "for-each-ref", "refs/remotes").out.strip() == ""


def test_untracked_origin_target_still_requires_target():
    for target in ("main", "master"):
        d = Delivery("untracked_" + target, target=target)
        d.evidence()
        _drop_tracking(d)
        refused(d.approve(target=False), "--target")
        d.assert_not_approved()


def test_untracked_unreachable_origin_refuses_sprint_approval():
    d = Delivery("untracked_gone")
    d.evidence()
    _drop_tracking(d)
    d.bare.rename(d.bare.with_name("gone.git"))
    result = d.approve(target=False)
    refused(result, "cannot look up")
    assert str(d.bare) not in result.all and d.bare.as_posix() not in result.all, result.all
    d.assert_not_approved()


def test_without_origin_remote_approval_is_unaffected_and_adding_it_blocks_the_old_approval():
    d = Delivery("no_origin")
    d.evidence()
    ok(h.git(d.repo, "remote", "remove", "origin"))
    ok(d.approve(target=False))
    assert d.data()["approval"]["head"] == h.head(d.repo)
    ok(d.manual_check())
    ok(h.git(d.repo, "remote", "add", "origin", str(d.bare)))  # never fetched
    # not refused(): this refusal message itself contains "approval bound"
    for result in (d.manual_check(), d.push()):
        assert result.rc != 0 and "Traceback" not in result.all, result.all
        assert "bound to a protected target" in result.all, result.all


# ---- (F04) a sprint whose baseline already holds the outgoing head --------

UNACCOUNTED = "unaccounted active sprint work: S2"


def _open_s2(d, start):
    """Open S2 with its baseline at `start`, record one task commit after it, return to the outgoing branch."""
    ok(h.git(d.repo, "checkout", "-q", "-b", "sprint/s2", start))
    ok(d.ledger("sprint-add", "--id", "S2", "--title", "two", "--branch", "sprint/s2"))
    ok(d.ledger("task-add", "--sprint", "S2", "--id", "S2-T1", "--title", "u", "--risk", "local"))
    d.task_commit("s2.py", "s2 = 1\n", "S2-T1")
    ok(h.git(d.repo, "checkout", "-q", "sprint/s1"))


def _outgoing_without_sprint(name):
    """sprint/s1 carries one code commit on top of main and belongs to no sprint."""
    d = Delivery(name, sprint=False)
    d.commit("out.py", "out = 1\n")
    return d


def _set_base(d, value):
    data = d.data()
    sprint = next(s for s in data["sprints"] if s["id"] == "S2")
    if value is None:
        del sprint["base"]
    else:
        sprint["base"] = value
    d.write(data)


def _all_refuse_unaccounted(d):
    for result in (d.push(), d.push("main"), d.manual_check()):
        refused(result, UNACCOUNTED)


def test_head_at_or_before_a_sprint_baseline_is_not_blocked_by_it():
    for where in ("equals", "precedes"):
        d = _outgoing_without_sprint("base_" + where)
        tip = h.head(d.repo)
        start = tip
        if where == "precedes":
            ok(h.git(d.repo, "checkout", "-q", "-b", "later"))
            start = d.commit("later.py", "later = 1\n")
            ok(h.git(d.repo, "checkout", "-q", "sprint/s1"))
        _open_s2(d, start)
        s2 = d.data()["sprints"][0]
        assert s2["base"] == start and s2["tasks"][0]["commits"], s2  # the sprint has recorded work
        assert h.head(d.repo) == tip
        ok(d.approve(sprint=False))
        assert d.data()["approval"]["head"] == tip
        ok(d.push())
        ok(d.push("main"))
        ok(d.manual_check())


def test_head_newer_than_a_sprint_baseline_without_its_commits_is_refused():
    d = _outgoing_without_sprint("base_newer")
    ok(d.approve(sprint=False))
    ok(d.push("main"))  # control: delivered before S2 exists
    _open_s2(d, "main")  # baseline is older than the outgoing head
    _all_refuse_unaccounted(d)
    data = d.data()
    data["approval"] = None
    d.write(data)
    refused(d.approve(sprint=False), UNACCOUNTED)
    d.assert_not_approved()


def test_sprint_with_missing_or_unknown_baseline_still_blocks():
    for label, value in (("absent", None), ("empty", ""), ("unknown", "f" * 40)):
        d = _outgoing_without_sprint("base_" + label)
        _open_s2(d, h.head(d.repo))
        ok(d.approve(sprint=False))  # control: with the real baseline this sprint does not block
        ok(d.push("main"))
        _set_base(d, value)
        _all_refuse_unaccounted(d)
        data = d.data()
        data["approval"] = None
        d.write(data)
        refused(d.approve(sprint=False), UNACCOUNTED)
        d.assert_not_approved()


if __name__ == "__main__":
    sys.exit(h.run_all(globals()))
