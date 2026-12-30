"""S44: the literal-URL delivery push accepted by rules_gate is also accepted by the pre-push `check-approval`.

Every push here is a real `git push` from a temporary project with the real installed hooks to local bare repositories
over file:// URLs, so the pre-push arguments come from git. PM Bridge messages and registry are synthetic.

The rules_gate under test is the installed global one (~/.claude/hooks/rules_gate.py), run as a PreToolUse subprocess;
HARNESS_TEST_RULES_GATE points the same tests at another copy.
"""
import importlib.util
import json
import os
import sys
import uuid
from pathlib import Path

_spec = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_spec)
sys.modules["hv2"] = h
_spec.loader.exec_module(h)

GATE = Path(os.environ.get("HARNESS_TEST_RULES_GATE") or Path.home() / ".claude" / "hooks" / "rules_gate.py")
PRE_CHANGE = "3d094b3"  # last commit whose tools/ledger.py lacks pushes_to_origin
NOT_ORIGIN = "protected delivery is restricted to origin with verified remote identity"
BRANCH = "sprint/s1"
FLAGS = ("--no-follow-tags", "--recurse-submodules=no")
COMMIT_REQ, SPRINT_REQ = str(uuid.UUID(int=4401)), str(uuid.UUID(int=4402))


def _ok(result):
    assert result.rc == 0, result.all
    return result


class Fx:
    def __init__(self, name):
        self.repo = h.mk_repo(name)
        _ok(h.git(self.repo, "branch", "-m", "master"))
        self.bare, self.url = self._bare(name + "_origin")
        _ok(h.git(self.repo, "remote", "add", "origin", self.url))
        _ok(h.git(self.repo, "push", "-q", "origin", "master"))
        _ok(h.git(self.repo, "fetch", "-q", "origin"))
        self.base = h.head(self.repo)

        self.pm = h.fresh(name + "_pm")
        (self.pm / "state").mkdir()
        (self.pm / "config").mkdir()
        self.messages = self.pm / "state" / "messages.jsonl"
        self.messages.write_text("", encoding="utf-8")
        (self.pm / "config" / "projects.json").write_text(json.dumps(
            {"projects": [{"projectId": self.repo.name, "repoRoots": [str(self.repo)]}]}), encoding="utf-8")
        self.env = {"HARNESS_PM_BRIDGE_MESSAGES": str(self.messages), "HARNESS_PM_BRIDGE_ROOT": str(self.pm),
                    "HARNESS_PYTHON": h.PY}

        _ok(h.run([h.PY, "-I", str(h.TOOLS / "build.py"), "--install-project", str(self.repo)], h.SRC, self.env))
        (self.repo / ".git" / "info" / "exclude").write_text(".harness/\n.harness-tools/\n", encoding="utf-8")
        _ok(h.git(self.repo, "checkout", "-q", "-b", BRANCH))
        self.ledger("sprint-add", "--id", "S1", "--title", "Sprint one", "--branch", BRANCH)
        self.ledger("task-add", "--title", "task 1", "--risk", "local")
        self.sha = h.commit(self.repo, "a.py", "value = 1\n", "task work", "Task: S1-T1", env=self.env)
        self.approve()

    @staticmethod
    def _bare(name):
        path = h.fresh(name)
        _ok(h.git(path, "init", "-q", "--bare", "--initial-branch=master"))
        return path, path.as_uri()

    def ledger(self, *args):
        """The project's installed copy, the one its hooks run."""
        return _ok(h.run([h.PY, "-I", str(self.repo / ".harness-tools" / "ledger.py"), *args], self.repo, self.env))

    def approve(self):
        scope = self.ledger("delivery-scope", "--target", "master").out.split()
        assert scope[:3] == ["HARNESS_DELIVERY_BASE:", "master", self.base], scope
        rows = []
        for rid, reply, text in (
                (COMMIT_REQ, "reply-commit", f"HARNESS_REVIEW_SCOPE: COMMIT S1-T1\nHEAD: {self.sha}\n"),
                (SPRINT_REQ, "reply-sprint",
                 f"HARNESS_REVIEW_SCOPE: SPRINT S1\nHEAD: {self.sha}\nBASE: {self.base}\nTARGET: {self.base}\n"
                 f"{' '.join(scope)}\n")):
            rows.append({"direction": "outbound", "reviewRequestId": rid, "project": self.repo.name, "text": text})
            rows.append({"direction": "inbound", "reviewRequestId": rid, "project": self.repo.name,
                         "correlated": True, "replyId": reply, "text": f"VERDICT: APPROVE\nHEAD: {self.sha}\n"})
        self.messages.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8", newline="\n")
        self.ledger("review-commit", "S1-T1", "--head", self.sha, "--request-id", COMMIT_REQ)
        # The saved state `approve --sprint --target` leaves behind; its agent-run prerequisites are not under test.
        path = self.repo / ".harness" / "ledger.json"
        data = h.load_ledger(self.repo)
        data["sprints"][0]["tasks"][0]["state"] = "verified"
        data["sprints"][0]["tasks"][0]["verify"] = {"result": "pass", "run_start": 100.0, "task_commit": self.sha}
        data["sprints"][0]["tasks"][0]["review"] = {"result": "accepted", "findings": 0,
                                                    "at": "2026-01-01T00:00:00Z", "task_commit": self.sha}
        data["approval"] = {"head": self.sha, "by": "GPT-PM", "at": "2026-01-01T00:00:00Z", "evidence": "",
                            "request_id": SPRINT_REQ, "reply_id": "reply-sprint", "sprint": "S1",
                            "delivery_base": self.base, "delivery_target": "master",
                            "delivery_remote": scope[3], "delivery_branch": BRANCH}
        path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8", newline="\n")

    def other_remote(self):
        bare, url = self._bare("s44_other")
        _ok(h.git(self.repo, "push", "-q", "--no-verify", url, f"{self.base}:refs/heads/master"))
        _ok(h.git(self.repo, "remote", "add", "other", url))
        return bare, url

    def push_args(self, destination, sha=None):
        return ["push", *FLAGS, destination, f"{sha or self.sha}:refs/heads/{BRANCH}"]

    def push(self, destination, sha=None):
        return h.git(self.repo, *self.push_args(destination, sha), env=self.env)

    def gate(self, destination, sha=None):
        """Deny reason of the PreToolUse gate for the very command `push` runs, or None when allowed."""
        assert GATE.is_file(), f"rules_gate not found: {GATE}"
        payload = {"tool_name": "Bash", "cwd": str(self.repo),
                   "tool_input": {"command": " ".join(["git", *self.push_args(destination, sha)])}}
        result = _ok(h.run([h.PY, str(GATE)], self.repo, {**self.env, "PYTHONDONTWRITEBYTECODE": "1"},
                           inp=json.dumps(payload)))
        if not result.out.strip():
            return None
        return json.loads(result.out)["hookSpecificOutput"]["permissionDecisionReason"]


def _remote_tip(bare):
    r = h.git(bare, "rev-parse", "--verify", "-q", f"refs/heads/{BRANCH}")
    return r.out.strip() if r.rc == 0 else None


def _refused(result, reason, bare):
    assert result.rc != 0 and reason in result.all, result.all
    assert _remote_tip(bare) is None, "a refused push must leave the remote untouched"


def test_literal_url_push_is_accepted_by_rules_gate_and_by_the_real_pre_push_hook():
    fx = Fx("s44_accept")
    denied = fx.gate(fx.url)
    assert denied is None, denied
    pushed = fx.push(fx.url)
    assert pushed.rc == 0 and "approval ok" in pushed.all, pushed.all
    assert _remote_tip(fx.bare) == fx.sha


def test_pre_change_ledger_refuses_the_same_literal_url_push():
    fx = Fx("s44_prechange")
    old = h.git(h.SRC, "show", f"{PRE_CHANGE}:tools/ledger.py")
    assert old.rc == 0 and "def pushes_to_origin" not in old.out, old.err
    (fx.repo / ".harness-tools" / "ledger.py").write_text(old.out, encoding="utf-8", newline="\n")
    _refused(fx.push(fx.url), NOT_ORIGIN, fx.bare)


def test_url_that_is_not_origins_push_url_is_refused():
    fx = Fx("s44_foreign_url")
    bare, url = fx._bare("s44_foreign")
    _ok(h.git(fx.repo, "push", "-q", "--no-verify", url, f"{fx.base}:refs/heads/master"))
    denied = fx.gate(url)
    assert denied and "single push URL of exactly one configured remote" in denied, denied
    _refused(fx.push(url), NOT_ORIGIN, bare)


def test_remote_other_than_origin_is_refused_by_name_and_by_url():
    fx = Fx("s44_other_remote")
    bare, url = fx.other_remote()
    for destination in ("other", url):
        _refused(fx.push(destination), NOT_ORIGIN, bare)


def test_alias_remote_sharing_origins_url_is_refused_by_name():
    fx = Fx("s44_alias")
    _ok(h.git(fx.repo, "remote", "add", "alias", fx.url))
    _refused(fx.push("alias"), NOT_ORIGIN, fx.bare)


def test_origin_with_two_push_urls_refuses_the_literal_url_of_either():
    fx = Fx("s44_two_urls")
    second, second_url = fx._bare("s44_second")
    _ok(h.git(second, "fetch", "-q", fx.url, "master:master"))
    _ok(h.git(fx.repo, "remote", "set-url", "--add", "--push", "origin", fx.url))
    _ok(h.git(fx.repo, "remote", "set-url", "--add", "--push", "origin", second_url))
    assert h.git(fx.repo, "remote", "get-url", "--push", "--all", "origin").out.split() == [fx.url, second_url]
    for url, bare in ((fx.url, fx.bare), (second_url, second)):
        denied = fx.gate(url)
        assert denied and "single push URL of exactly one configured remote" in denied, denied
        _refused(fx.push(url), NOT_ORIGIN, bare)


def test_unapproved_sha_is_refused_by_both_checks():
    fx = Fx("s44_unapproved")
    newer = h.commit(fx.repo, "a.py", "value = 2\n", "more work", "Task: S1-T1", env=fx.env)
    assert newer != fx.sha
    denied = fx.gate(fx.url, newer)
    assert denied and "approval head does not equal the outgoing source commit" in denied, denied
    _refused(fx.push(fx.url, newer), "needs an exact sprint-scoped APPROVE for outgoing HEAD " + newer[:12], fx.bare)


def test_rules_gate_still_refuses_a_remote_name():
    fx = Fx("s44_gate_name")
    denied = fx.gate("origin")
    assert denied and "the destination must be a literal" in denied, denied


def test_push_by_the_name_origin_is_still_accepted_by_check_approval():
    fx = Fx("s44_by_name")
    pushed = fx.push("origin")
    assert pushed.rc == 0 and "approval ok" in pushed.all, pushed.all
    assert _remote_tip(fx.bare) == fx.sha


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals()))
