"""S45: the two gaps left by S44.

1. The approval behind the literal-URL push is produced by the real `ledger.py approve --sprint S1 --target master`,
   after `review-commit`, `verify` and `sprint-regression`; the agent runs those need are recorded by the real
   agent_visibility hook. Nothing in ledger.json is written by hand. PM Bridge messages are synthetic.
2. The same accept case and the foreign-URL refusal over ssh://, with a local fake ssh (GIT_SSH_COMMAND) that serves
   git-receive-pack / git-upload-pack from a local bare repository. No network.
"""
import contextlib
import importlib.util
import json
import os
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("s44", Path(__file__).resolve().parent / "test_s44_origin_url_push.py")
s44 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(s44)
h = s44.h

RUNNER = h.SRC / "harness" / "hooks" / "run_hook.py"
ROLE = "functional-test-reviewer"
SSH_HOST = "fake@harness.invalid"

FAKE_SSH = '''\
import os, shlex, subprocess, sys
root, log, args = sys.argv[1], sys.argv[2], sys.argv[3:]
if len(args) != 2 or args[0] != "fake@harness.invalid":
    sys.exit("fake ssh: unexpected arguments %r" % args)
service, path = shlex.split(args[1])
if service not in ("git-upload-pack", "git-receive-pack"):
    sys.exit("fake ssh: unexpected service " + service)
with open(log, "a", encoding="utf-8") as f:
    f.write(service + " " + path + "\\n")
env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_PROTOCOL")}
sys.exit(subprocess.call(["git", service[4:], os.path.join(root, path.lstrip("/"))], env=env))
'''


class RealFx(s44.Fx):
    """S44's repository, remotes and hooks; only the way the approval is produced differs."""

    def agent_run(self, name, role=ROLE):
        """One finished agent run as the lifecycle hook records it. The hook gives each git call 2 s and records
        snapshot_ok=False when a loaded machine misses that, so such a run is repeated (never edited), up to 3 times."""
        seen = []
        for attempt in range(3):
            agent_id = f"{name}-{attempt}"
            for event in ("SubagentStart", "SubagentStop"):
                payload = {"hook_event_name": event, "agent_type": role, "agent_id": agent_id,
                           "session_id": "s45", "cwd": str(self.repo)}
                s44._ok(h.run([h.PY, "-s", "-X", "utf8", str(RUNNER), "agent_visibility.py", "--harness-client=claude"],
                              self.repo, self.env, inp=json.dumps(payload)))
            state = Path(self.env["HARNESS_HOOK_STATE"]) / "agents" / "active.json"
            entries = json.loads(state.read_text(encoding="utf-8"))["agents"] if state.is_file() else []
            run = next((e for e in entries if e.get("agent_id") == agent_id), {})
            if run.get("stop") is not None and run.get("snapshot_ok") is True:
                return
            seen.append(run)
            print(f"note: agent run {agent_id} has no usable snapshot, repeating")
        raise AssertionError(f"agent_visibility recorded no usable {role} run: {seen}")

    def approve(self):
        self.env["HARNESS_HOOK_STATE"] = str(h.fresh("s45_state"))
        scope = self.ledger("delivery-scope", "--target", "master").out.split()
        assert scope[:3] == ["HARNESS_DELIVERY_BASE:", "master", self.base], scope
        rows = []
        for rid, reply, text in (
                (s44.COMMIT_REQ, "reply-commit", f"HARNESS_REVIEW_SCOPE: COMMIT S1-T1\nHEAD: {self.sha}\n"),
                (s44.SPRINT_REQ, "reply-sprint",
                 f"HARNESS_REVIEW_SCOPE: SPRINT S1\nHEAD: {self.sha}\nBASE: {self.base}\nTARGET: {self.base}\n"
                 f"{' '.join(scope)}\n")):
            rows.append({"direction": "outbound", "reviewRequestId": rid, "project": self.repo.name, "text": text})
            rows.append({"direction": "inbound", "reviewRequestId": rid, "project": self.repo.name,
                         "correlated": True, "replyId": reply, "text": f"VERDICT: APPROVE\nHEAD: {self.sha}\n"})
        self.messages.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8", newline="\n")
        approve = ("approve", "--sprint", "S1", "--target", "master", "--request-id", s44.SPRINT_REQ)

        self.ledger("review-commit", "S1-T1", "--head", self.sha, "--request-id", s44.COMMIT_REQ)
        self.agent_run("s45-verify")
        self.ledger("verify", "S1-T1", "--result", "pass", "--by", ROLE, "--evidence", "synthetic task run")
        self.agent_run("s45-review", "code-reviewer")
        self.ledger("review", "S1-T1", "--result", "accepted", "--by", "code-reviewer")
        early = h.run([h.PY, "-I", str(self.repo / ".harness-tools" / "ledger.py"), *approve], self.repo, self.env)
        assert early.rc != 0 and "requires a fresh `sprint-regression S1" in early.all, early.all
        self.agent_run("s45-regression")
        self.ledger("sprint-regression", "S1", "--by", ROLE, "--covered-tasks", "S1-T1",
                    "--evidence", "synthetic sprint run")
        done = self.ledger(*approve)
        assert f"approval bound to {self.sha[:12]} (GPT-PM reply reply-sprint)" in done.out, done.all

        saved = h.load_ledger(self.repo)["approval"]
        assert (saved["head"], saved["sprint"], saved["delivery_target"], saved["delivery_base"]) == (
            self.sha, "S1", "master", self.base), saved


class SshFx(RealFx):
    @staticmethod
    def _bare(name):
        path, _ = s44.Fx._bare(name)
        return path, f"ssh://{SSH_HOST}/{path.name}"


@contextlib.contextmanager
def fake_ssh():
    """Process-wide, because S44's fixture runs its first push and fetch without an explicit env."""
    folder = h.fresh("s45_ssh")
    script, log = folder / "fake_ssh.py", folder / "calls.log"
    script.write_text(FAKE_SSH, encoding="utf-8", newline="\n")
    values = {"GIT_SSH_COMMAND": " ".join(f'"{Path(p).as_posix()}"' if p != "-I" else p
                                          for p in (h.PY, "-I", script, h.TMP, log)),
              "GIT_SSH_VARIANT": "simple"}
    before = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield log
    finally:
        for key, value in before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _accept(fx):
    denied = fx.gate(fx.url)
    assert denied is None, denied
    pushed = fx.push(fx.url)
    assert pushed.rc == 0 and f"approval ok (1 ref(s), approved {fx.sha[:12]})" in pushed.all, pushed.all
    assert s44._remote_tip(fx.bare) == fx.sha


def test_real_approve_lets_the_literal_url_push_through():
    _accept(RealFx("s45_file"))


def test_real_approve_does_not_cover_a_newer_commit():
    fx = RealFx("s45_newer")
    _accept(fx)
    newer = h.commit(fx.repo, "a.py", "value = 2\n", "more work", "Task: S1-T1", env=fx.env)
    assert newer != fx.sha
    denied = fx.gate(fx.url, newer)
    assert denied and "approval head does not equal the outgoing source commit" in denied, denied
    pushed = fx.push(fx.url, newer)
    reason = "active sprint S1 needs an exact sprint-scoped APPROVE for outgoing HEAD " + newer[:12]
    assert pushed.rc != 0 and reason in pushed.all, pushed.all
    assert s44._remote_tip(fx.bare) == fx.sha, "a refused push must not move the remote branch"


def test_pre_change_ledger_refuses_the_push_after_the_same_real_approve():
    fx = RealFx("s45_prechange")
    old = h.git(h.SRC, "show", f"{s44.PRE_CHANGE}:tools/ledger.py")
    assert old.rc == 0 and "def pushes_to_origin" not in old.out, old.err
    (fx.repo / ".harness-tools" / "ledger.py").write_text(old.out, encoding="utf-8", newline="\n")
    s44._refused(fx.push(fx.url), s44.NOT_ORIGIN, fx.bare)


def test_ssh_literal_url_push_is_accepted():
    with fake_ssh() as log:
        fx = SshFx("s45_ssh_accept")
        assert fx.url.startswith("ssh://"), fx.url
        log.write_text("", encoding="utf-8")
        _accept(fx)
        assert f"git-receive-pack /{fx.bare.name}" in log.read_text(encoding="utf-8").splitlines()


def test_ssh_foreign_url_is_refused():
    with fake_ssh() as log:
        fx = SshFx("s45_ssh_foreign")
        bare, url = fx._bare("s45_ssh_other")
        # The control: the fake transport can write to this repository, so only the hook stands in the way below.
        s44._ok(h.git(fx.repo, "push", "-q", "--no-verify", url, f"{fx.base}:refs/heads/master"))
        assert f"git-receive-pack /{bare.name}" in log.read_text(encoding="utf-8").splitlines()
        denied = fx.gate(url)
        assert denied and "single push URL of exactly one configured remote" in denied, denied
        s44._refused(fx.push(url), s44.NOT_ORIGIN, bare)


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals()))
