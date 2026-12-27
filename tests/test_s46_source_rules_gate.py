"""S46: behaviour of the SOURCE push gate harness/hooks/rules_gate.py (protections ported from the installed hook).

The gate is run as a real PreToolUse subprocess against temporary repositories with local bare file:// remotes.
PM Bridge log and registry are synthetic (HARNESS_PM_BRIDGE_ROOT). The ledger is written as data, so no other
Harness tool takes part in the decision.
"""
import importlib.util
import json
import sys
import uuid
from pathlib import Path

_spec = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_spec)
sys.modules["hv2"] = h
_spec.loader.exec_module(h)

GATE = h.SRC / "harness" / "hooks" / "rules_gate.py"
BRANCH = "sprint/s1"
FLAGS = "--no-follow-tags --recurse-submodules=no"
RID = str(uuid.UUID(int=4601))
AT = "2026-12-01T10:00:00+00:00"


def _ok(result):
    assert result.rc == 0, result.all
    return result


def _bare(name, head="master"):
    path = h.fresh(name)
    _ok(h.git(path, "init", "-q", "--bare", f"--initial-branch={head}"))
    return path, path.as_uri()


class Fx:
    def __init__(self, name, tasks=None):
        self.repo = h.mk_repo(name)
        _ok(h.git(self.repo, "branch", "-m", "master"))
        self.bare, self.url = _bare(name + "_origin")
        _ok(h.git(self.repo, "remote", "add", "origin", self.url))
        _ok(h.git(self.repo, "push", "-q", "origin", "master"))
        self.base = h.head(self.repo)
        _ok(h.git(self.repo, "checkout", "-q", "-b", BRANCH))
        self.sha = h.commit(self.repo, "a.py", "value = 1\n", "work")
        (self.repo / ".git" / "info" / "exclude").write_text(".harness/\n.harness-tools/\ntools/\n", encoding="utf-8")

        self.pm = h.fresh(name + "_pm")
        (self.pm / "state").mkdir()
        (self.pm / "config").mkdir()
        self.registry([{"projectId": "proj", "repoRoots": [str(self.repo)]}])

        (self.repo / ".harness").mkdir()
        self.ledger = {
            "project": "proj",
            "sprints": [{"id": "S1", "state": "active", "branch": BRANCH,
                         "tasks": tasks or [{"id": "S1-T1", "state": "verified"}]}],
            "approval": {"head": self.sha, "request_id": RID, "reply_id": "reply-1"},
        }
        self.save()
        self.messages()

    def registry(self, entries):
        (self.pm / "config" / "projects.json").write_text(json.dumps({"projects": entries}), encoding="utf-8")

    def save(self):
        (self.repo / ".harness" / "ledger.json").write_text(json.dumps(self.ledger), encoding="utf-8")

    def request_text(self, scope="SPRINT S1", base=None, target=None):
        return (f"HARNESS_REVIEW_SCOPE: {scope}\nHEAD: {self.sha}\nBASE: {base or self.base}\n"
                f"TARGET: {target or self.base}\n")

    def messages(self, request=None, reply=None, reply_id="reply-1", correlated=True, project="proj"):
        rows = [
            {"direction": "outbound", "reviewRequestId": RID, "project": project,
             "text": self.request_text() if request is None else request},
            {"direction": "inbound", "reviewRequestId": RID, "project": project, "correlated": correlated,
             "replyId": reply_id, "text": f"VERDICT: APPROVE\nHEAD: {self.sha}\n" if reply is None else reply},
        ]
        (self.pm / "state" / "messages.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8", newline="\n")

    def good(self, url=None, sha=None, branch=BRANCH):
        return f"git push {FLAGS} {url or self.url} {sha or self.sha}:refs/heads/{branch}"

    def decide(self, command=None, gate=GATE):
        """Deny reason of the gate for `command`, or None when allowed. A hook crash is not an allow."""
        state = self.pm / "hookstate"
        payload = {"tool_name": "Bash", "cwd": str(self.repo), "tool_input": {"command": command or self.good()}}
        result = _ok(h.run([h.PY, "-I", str(gate)], self.repo,
                           {"HARNESS_PM_BRIDGE_ROOT": str(self.pm), "HARNESS_HOOK_STATE": str(state),
                            "PYTHONDONTWRITEBYTECODE": "1",
                            "HARNESS_PM_BRIDGE_MESSAGES": str(self.pm / "state" / "messages.jsonl")},
                           inp=json.dumps(payload)))
        log = state / "rules_gate" / "gate.log"
        assert not log.is_file() or "hook-error" not in log.read_text(encoding="utf-8"), log.read_text(encoding="utf-8")
        if not result.out.strip():
            return None
        return json.loads(result.out)["hookSpecificOutput"]["permissionDecisionReason"]

    def allowed(self, command=None):
        reason = self.decide(command)
        assert reason is None, reason

    def refused(self, needle, command=None):
        reason = self.decide(command)
        assert reason and needle in reason, f"command={command!r} expected {needle!r}, got {reason!r}"


# ---- AC1: command form ---------------------------------------------------------------------------------------------

def test_ac1_approved_literal_url_push_is_allowed():
    fx = Fx("s46_allow")
    fx.allowed()


def test_ac1_every_other_push_form_is_refused():
    fx = Fx("s46_forms")
    u, sha, ref = fx.url, fx.sha, f"refs/heads/{BRANCH}"
    spec = f"{sha}:{ref}"
    cases = {
        "remote name and branch": (f"git push origin {BRANCH}", "push form not accepted"),
        "remote name and sha refspec": (f"git push origin {spec}", "push form not accepted"),
        "remote name with both flags": (f"git push {FLAGS} origin {spec}", "must be a literal"),
        "no --no-follow-tags": (f"git push --recurse-submodules=no {u} {spec}", "push form not accepted"),
        "no --recurse-submodules=no": (f"git push --no-follow-tags {u} {spec}", "push form not accepted"),
        "recurse on-demand": (f"git push --no-follow-tags --recurse-submodules=on-demand {u} {spec}",
                              "denied"),
        "extra --follow-tags": (f"git push {FLAGS} --follow-tags {u} {spec}", "option --follow-tags denied"),
        "--force": (f"git push {FLAGS} --force {u} {spec}", "option --force denied"),
        "-f": (f"git push {FLAGS} -f {u} {spec}", "option -f denied"),
        "--force-with-lease": (f"git push {FLAGS} --force-with-lease {u} {spec}", "denied"),
        "plus refspec": (f"git push {FLAGS} {u} +{spec}", "denied"),
        "--delete": (f"git push {FLAGS} --delete {u} {BRANCH}", "option --delete denied"),
        "empty source deletes": (f"git push {FLAGS} {u} :{ref}", "full commit id"),
        "--no-verify": (f"git push {FLAGS} --no-verify {u} {spec}", "option --no-verify denied"),
        "--mirror": (f"git push {FLAGS} --mirror {u}", "option --mirror denied"),
        "abbreviated sha": (f"git push {FLAGS} {u} {sha[:12]}:{ref}", "full commit id"),
        "branch as source": (f"git push {FLAGS} {u} {BRANCH}:{ref}", "full commit id"),
        "HEAD as source": (f"git push {FLAGS} {u} HEAD:{ref}", "full commit id"),
        "implicit destination": (f"git push {FLAGS} {u} {sha}", "implicit destination"),
        "tag destination": (f"git push {FLAGS} {u} {sha}:refs/tags/v1", "non-branch"),
        "two refspecs": (f"git push {FLAGS} {u} {spec} {sha}:refs/heads/other", "push form not accepted"),
        "git -c": (f"git -c push.followTags=true push {FLAGS} {u} {spec}", "config-overridden"),
        "git --git-dir": (f"git --git-dir=.git push {FLAGS} {u} {spec}", "config-overridden"),
        "env prefix": (f"GIT_DIR=.git git push {FLAGS} {u} {spec}", "compound push is unsupported"),
        "&& compound": (f"git status && {fx.good()}", "compound push is unsupported"),
        "; compound": (f"git config push.followTags true; {fx.good()}", "compound push is unsupported"),
        "shell -c": (f'bash -c "{fx.good()}"', "compound push is unsupported"),
    }
    bad = []
    for label, (command, needle) in cases.items():
        reason = fx.decide(command)
        if not reason or needle not in reason:
            bad.append((label, needle, reason))
    assert not bad, bad


def test_ac1_insteadof_and_pushinsteadof_are_refused():
    for key in ("insteadOf", "pushInsteadOf"):
        fx = Fx("s46_rewrite")
        fx.allowed()
        _ok(h.git(fx.repo, "config", f"url.file:///nowhere/.{key}", "zzz://unrelated/"))
        fx.refused("insteadOf")


def test_ac1_url_must_be_the_single_push_url_of_exactly_one_remote():
    needle = "single push URL of exactly one configured remote"
    fx = Fx("s46_url")
    _, foreign = _bare("s46_foreign")
    fx.refused(needle, fx.good(url=foreign))
    _ok(h.git(fx.repo, "remote", "add", "alias", fx.url))  # two owners
    fx.refused(needle)
    _ok(h.git(fx.repo, "remote", "remove", "alias"))
    fx.allowed()
    _ok(h.git(fx.repo, "remote", "set-url", "--add", "--push", "origin", fx.url))
    _ok(h.git(fx.repo, "remote", "set-url", "--add", "--push", "origin", foreign))  # two push URLs
    fx.refused(needle)


def test_ac1_unapproved_commit_and_protected_destination_are_refused():
    fx = Fx("s46_unapproved")
    newer = h.commit(fx.repo, "a.py", "value = 2\n", "more")
    fx.refused("approval head does not equal", fx.good(sha=newer))
    fx.refused("does not match an active sprint branch", fx.good(branch="sprint/other"))


# ---- published primary sync (no active sprint on the destination) --------------------------------------------------

def test_published_primary_tip_syncs_to_the_other_primary_only_as_a_fast_forward():
    fx = Fx("s46_sync")

    def approve(sha):
        fx.sha = sha
        fx.ledger["approval"]["head"] = sha
        fx.save()
        fx.messages()

    def publish(sha, branch):
        _ok(h.git(fx.repo, "push", "-q", "--no-verify", fx.url, f"{sha}:refs/heads/{branch}"))

    _ok(h.git(fx.repo, "checkout", "-q", "master"))
    main_tip = h.commit(fx.repo, "m.py", "m = 1\n", "merged on main")
    approve(main_tip)
    fx.refused("not an exact published main/master tip", fx.good(branch="master"))  # approved, not published yet

    publish(main_tip, "main")
    fx.allowed(fx.good(branch="master"))

    # master moves on its own: the published, approved main tip is no longer a fast-forward of it
    _ok(h.git(fx.repo, "checkout", "-q", "-b", "side", fx.base))
    diverged = h.commit(fx.repo, "s.py", "s = 1\n", "master only")
    publish(diverged, "master")
    fx.refused("not a resolvable ancestor", fx.good(branch="master"))


# ---- AC3: the judged repository's code is never executed -----------------------------------------------------------

def test_ac3_repository_ledger_py_is_never_executed():
    fx = Fx("s46_noexec")
    marker = fx.pm / "executed.txt"
    body = (f"open({str(marker)!r}, 'a').write('ran')\n"
            "# single source of sprint and task state\n"
            "def find_pm_approve(*a, **k):\n    return ('reply-1', '')\n")
    for folder in (".harness-tools", "tools"):
        (fx.repo / folder).mkdir(exist_ok=True)
        for name in ("ledger.py", "_pm_approval.py", "_agentio.py"):
            (fx.repo / folder / name).write_text(body, encoding="utf-8")
    fx.allowed()
    # even when the trusted log has no approval, the repository's permissive verifier must not decide
    (fx.pm / "state" / "messages.jsonl").write_text("", encoding="utf-8")
    fx.refused("exactly one outbound review request")
    fx.decide("gh pr create --title t --body b")
    assert not marker.exists(), "the gate executed code from the judged repository"


# ---- AC4: scope, BASE, TARGET, registry, default branch ------------------------------------------------------------

def test_ac4_request_must_be_sprint_scope_with_one_base_and_target():
    fx = Fx("s46_scope")
    for label, request, needle in (
            ("commit scope", fx.request_text(scope="COMMIT S1-T1"), "not a full-sprint review of S1"),
            ("other sprint", fx.request_text(scope="SPRINT S2"), "not a full-sprint review of S1"),
            ("no scope", f"HEAD: {fx.sha}\nBASE: {fx.base}\nTARGET: {fx.base}\n", "not a full-sprint review"),
            ("no base", f"HARNESS_REVIEW_SCOPE: SPRINT S1\nHEAD: {fx.sha}\nTARGET: {fx.base}\n", "`BASE:`"),
            ("no target", f"HARNESS_REVIEW_SCOPE: SPRINT S1\nHEAD: {fx.sha}\nBASE: {fx.base}\n", "`TARGET:`"),
            ("two targets", fx.request_text() + f"TARGET: {fx.sha}\n", "`TARGET:`")):
        fx.messages(request=request)
        reason = fx.decide()
        assert reason and needle in reason, (label, reason)


def test_ac4_wrong_base_is_refused():
    fx = Fx("s46_base")
    fx.messages(request=fx.request_text(base=fx.sha))
    fx.refused("is not the merge-base")


def test_ac4_target_other_than_the_live_tip_is_refused():
    fx = Fx("s46_target")
    fx.messages(request=fx.request_text(target=fx.sha))
    fx.refused("is not the live refs/heads/master tip")
    fx.messages()
    fx.allowed()
    # master moves on the remote after the review
    _ok(h.git(fx.repo, "checkout", "-q", "master"))
    moved = h.commit(fx.repo, "b.py", "b = 1\n", "someone else")
    _ok(h.git(fx.repo, "push", "-q", "--no-verify", fx.url, f"{moved}:refs/heads/master"))
    _ok(h.git(fx.repo, "checkout", "-q", BRANCH))
    fx.refused("re-review the sprint")


def test_ac4_repository_must_be_registered_in_pm_bridge():
    fx = Fx("s46_registry")
    fx.registry([{"projectId": "proj", "repoRoots": [str(h.fresh("s46_elsewhere"))]}])
    fx.refused("not registered in PM Bridge")
    entry = {"projectId": "proj", "repoRoots": [str(fx.repo)]}
    fx.registry([entry, {"projectId": "twin", "repoRoots": [str(fx.repo)]}])
    fx.refused("more than one PM Bridge project")
    (fx.pm / "config" / "projects.json").unlink()
    fx.refused("registry is missing or unreadable")
    fx.registry([entry])
    fx.messages(project="someone-else")  # another project's approval does not count
    fx.refused("exactly one outbound review request")


def test_ac4_with_main_and_master_the_remote_default_branch_decides():
    fx = Fx("s46_two_primary")
    _ok(h.git(fx.repo, "checkout", "-q", "master"))
    main_tip = h.commit(fx.repo, "m.py", "m = 1\n", "main only")
    _ok(h.git(fx.repo, "push", "-q", "--no-verify", fx.url, f"{main_tip}:refs/heads/main"))
    _ok(h.git(fx.repo, "checkout", "-q", BRANCH))

    # HEAD -> master: the master tip is the target
    fx.messages(request=fx.request_text(target=fx.base))
    fx.allowed()
    fx.messages(request=fx.request_text(target=main_tip))
    fx.refused("is not the live refs/heads/master tip")

    # HEAD -> main: the main tip is the target
    _ok(h.git(fx.bare, "symbolic-ref", "HEAD", "refs/heads/main"))
    fx.messages(request=fx.request_text(target=main_tip))
    fx.allowed()
    fx.messages(request=fx.request_text(target=fx.base))
    fx.refused("is not the live refs/heads/main tip")

    # HEAD -> a third branch: cannot decide, refuse
    _ok(h.git(fx.repo, "push", "-q", "--no-verify", fx.url, f"{fx.base}:refs/heads/dev"))
    _ok(h.git(fx.bare, "symbolic-ref", "HEAD", "refs/heads/dev"))
    fx.refused("both main and master")


# ---- AC5: reply verdict and id ---------------------------------------------------------------------------------------

def test_ac5_blocked_verdict_and_none_reply_id_are_refused():
    fx = Fx("s46_reply")
    head = f"HEAD: {fx.sha}\n"
    for reply in (f"VERDICT: APPROVE\nVERDICT: BLOCKED\n{head}", f"FINAL_VERDICT: BLOCKED\n{head}APPROVE\n",
                  f"**VERDICT: BLOCKED**\nVERDICT: APPROVE\n{head}"):
        fx.messages(reply=reply)
        reason = fx.decide()
        assert reason and "not a bare APPROVE" in reason, (reply, reason)
    for line in ("VERDICT: BLOCKED - x", "VERDICT: BLOCKED (B1)", "VERDICT: `BLOCKED`", "BLOCKED"):
        fx.messages(reply=f"VERDICT: APPROVE\n{line}\n{head}")
        reason = fx.decide()
        assert reason and "not a bare APPROVE" in reason, (line, reason)
    fx.messages(reply=f"VERDICT: APPROVE\nBlocked items: none\n{head}")
    fx.allowed()
    for reply_id in ("none", "None", " NONE "):
        fx.ledger["approval"]["reply_id"] = reply_id  # even a ledger that recorded the same id
        fx.save()
        fx.messages(reply_id=reply_id)
        reason = fx.decide()
        assert reason and "no reply id" in reason, (reply_id, reason)


def test_ac5_uncorrelated_or_mismatching_reply_is_refused():
    fx = Fx("s46_reply2")
    fx.messages(correlated="true")
    fx.refused("no correlated GPT-PM reply")
    fx.messages(reply=f"VERDICT: APPROVE\nHEAD: {fx.base}\n")
    fx.refused("does not name HEAD")
    fx.messages(reply_id="reply-2")
    fx.refused("no matching recorded GPT-PM reply id")


# ---- AC6: task states ------------------------------------------------------------------------------------------------

def _marker(**over):
    return {"class": "EXTERNAL", "cause": "vendor API is down today", "at": AT, **over}


def test_ac6_task_states():
    fx = Fx("s46_tasks")
    disp = lambda state, reason="replaced by S2-T1": {"state": state, "reason": reason}
    passing = {
        "verified": {"state": "verified"},
        "done": {"state": "done"},
        "blocked marker": {"state": "pending", "blocked": _marker()},
        "blocked marker Z": {"state": "pending", "blocked": _marker(at="2026-12-01T10:00:00Z")},
        "superseded": {"state": "superseded", "disposition": disp("superseded")},
        "deferred": {"state": "deferred", "disposition": disp("deferred")},
    }
    failing = {
        "pending": ({"state": "pending"}, "neither verified/done"),
        "implemented": ({"state": "implemented"}, "neither verified/done"),
        "unknown class": ({"state": "pending", "blocked": _marker(**{"class": "OTHER"})}, "invalid blocked marker"),
        "short cause": ({"state": "pending", "blocked": _marker(cause="   short   ")}, "invalid blocked marker"),
        "naive time": ({"state": "pending", "blocked": _marker(at="2026-12-01T10:00:00")}, "invalid blocked marker"),
        "date only": ({"state": "pending", "blocked": _marker(at="2026-12-01")}, "invalid blocked marker"),
        "free text time": ({"state": "pending", "blocked": _marker(at="yesterday")}, "invalid blocked marker"),
        "blocked true": ({"state": "pending", "blocked": True}, "invalid blocked marker"),
        "verified but bad marker": ({"state": "verified", "blocked": _marker(cause="x")}, "invalid blocked marker"),
        "superseded bare": ({"state": "superseded"}, "without a recorded disposition"),
        "deferred blank reason": ({"state": "deferred", "disposition": disp("deferred", "  ")},
                                  "without a recorded disposition"),
        "deferred wrong state": ({"state": "deferred", "disposition": disp("superseded")},
                                 "without a recorded disposition"),
        "superseded blocked but no disposition": ({"state": "superseded", "blocked": _marker()},
                                                  "without a recorded disposition"),
        "disposition on pending": ({"state": "pending", "disposition": disp("deferred")}, "neither verified/done"),
    }
    bad = []
    for label, task in passing.items():
        fx.ledger["sprints"][0]["tasks"] = [{"id": "S1-T1", **task}]
        fx.save()
        reason = fx.decide()
        if reason:
            bad.append((label, reason))
    for label, (task, needle) in failing.items():
        fx.ledger["sprints"][0]["tasks"] = [{"id": "S1-T0", "state": "done"}, {"id": "S1-T1", **task}]
        fx.save()
        reason = fx.decide()
        if not reason or needle not in reason:
            bad.append((label, needle, reason))
    assert not bad, bad


# ---- AC7: Antigravity runtime ----------------------------------------------------------------------------------------

def test_ac7_antigravity_runtime_carries_the_approval_verifier():
    target = h.fresh("s46_antigravity")
    _ok(h.run([h.PY, "-I", str(h.TOOLS / "build.py"), "--antigravity-project", str(target)], h.SRC))
    found = list((target / ".agents").rglob("rules_gate.py"))
    assert len(found) == 1, found
    gate = found[0]
    assert (gate.parent / "_pm_approval.py").is_file(), sorted(p.name for p in gate.parent.iterdir())
    fx = Fx("s46_antigravity_repo")
    # the runtime copy must reach and use the verifier: an approved push passes, a BLOCKED reply does not
    assert fx.decide(gate=gate) is None
    fx.messages(reply=f"VERDICT: BLOCKED\nHEAD: {fx.sha}\n")
    reason = fx.decide(gate=gate)
    assert reason and "not a bare APPROVE" in reason, reason


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals()))
