"""S13 enforcement tests (recovery plan R1, R2, R4), written from the acceptance criteria.
Covers: rules_gate.py (operator rule 4 + push/PR approval gate) for the Claude `Bash` tool and the Codex `shell` tool,
tools/workflow_guard.py + tools/githooks/pre-push against a local bare remote, and agent_visibility.py (START deduplication,
STOP line, registration in the built settings.hooks.json).
Hooks run as subprocesses through harness/hooks/run_hook.py. All state and metrics live under D:\\tmp\\harness_v2_tests (hv2).
Run: C:\\Python314\\python.exe -I tests/test_s13_enforcement.py"""
import json
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import hv2  # noqa: E402

HOOKS = hv2.SRC / "harness" / "hooks"
RUNNER = HOOKS / "run_hook.py"
PY = hv2.PY


# ------------------------------------------------------------------ helpers
def hook(script, payload, client="claude", env=None):
    r = hv2.run([PY, "-s", "-X", "utf8", str(RUNNER), script, f"--harness-client={client}"], hv2.TMP, env,
                inp=json.dumps(payload))
    return r


def shell_payload(command, client="claude", agent_type="", cwd=None):
    p = {"hook_event_name": "PreToolUse", "tool_name": "Bash" if client == "claude" else "shell",
         "tool_input": {"command": command}, "cwd": str(cwd or hv2.TMP), "session_id": "s13"}
    if agent_type:
        p["agent_type"] = agent_type
    return p


def gate(command, client="claude", agent_type="", cwd=None, env=None):
    """(denied, reason, raw result)."""
    r = hook("rules_gate.py", shell_payload(command, client, agent_type, cwd), client, env)
    assert r.rc == 0, (command, r.rc, r.all)
    if not r.out.strip():
        return False, "", r
    o = json.loads(r.out)["hookSpecificOutput"]
    return o.get("permissionDecision") == "deny", o.get("permissionDecisionReason", ""), r


def wrapped(cmd):
    return [cmd, f"cd x && {cmd}", f'bash -c "{cmd}"', f'powershell -Command "{cmd}"']


def check(failures):
    assert not failures, "\n" + "\n".join(failures)


DENIED_R1 = ["npm test", "npm run test", "pnpm test", "yarn test", "npx vitest", "vitest run", "pytest", "pytest -q",
             "python -m pytest", "npm run lint", "eslint .", "ruff check .", "tsc --noEmit", "npm run typecheck",
             "mypy src", "npm run verify", "gh workflow run ci.yml", "gh workflow enable 123", "gh run rerun 5",
             "gh run watch", "gh pr checks 12"]


# ------------------------------------------------------------------ R1: rules gate, shell commands
def _denied_matrix(client):
    fails = []
    for base in DENIED_R1:
        for cmd in wrapped(base):
            denied, reason, r = gate(cmd, client)
            if not denied:
                fails.append(f"[{client}] NOT denied: {cmd!r} out={r.out!r} err={r.err!r}")
            elif "rule 4" not in reason.lower():
                fails.append(f"[{client}] reason lacks 'rule 4': {cmd!r} -> {reason[:120]!r}")
    check(fails)


def test_r1_denied_commands_claude_bash():
    _denied_matrix("claude")


def test_r1_denied_commands_codex_shell():
    _denied_matrix("codex")


def test_r1_allowed_commands_both_clients():
    fails = []
    for client in ("claude", "codex"):
        for cmd in ['git commit -m "npm test fix"', "python -I tests/test_x.py", "git status"]:
            denied, reason, r = gate(cmd, client)
            if denied:
                fails.append(f"[{client}] wrongly denied: {cmd!r}: {reason[:160]}")
    check(fails)


def test_r1_named_test_files_depend_on_agent_type():
    fails = []
    for client in ("claude", "codex"):
        for cmd in ("pytest tests/test_a.py", "npx vitest run src/a.test.ts"):
            for agent in ("functional-test-reviewer", "tdd-guide", "e2e-runner"):
                denied, reason, _ = gate(cmd, client, agent)
                if denied:
                    fails.append(f"[{client}] test agent {agent} wrongly denied {cmd!r}: {reason[:120]}")
            for agent in ("code-reviewer", ""):
                denied, reason, _ = gate(cmd, client, agent)
                if not denied:
                    fails.append(f"[{client}] agent {agent or 'main'!r} NOT denied for {cmd!r}")
                elif "rule 4" not in reason.lower():
                    fails.append(f"[{client}] reason lacks 'rule 4' for {agent or 'main'!r}/{cmd!r}")
    check(fails)


def test_r1_full_suite_still_denied_for_test_agent():
    denied, reason, r = gate("pytest", "claude", "tdd-guide")
    assert denied, (r.out, r.err)
    assert "rule 4" in reason.lower()


def test_r1_non_shell_tool_is_ignored():
    p = shell_payload("npm test")
    p["tool_name"] = "Read"
    r = hook("rules_gate.py", p)
    assert r.rc == 0 and r.out.strip() == "", (r.out, r.err)


# ------------------------------------------------------------------ R2: push / PR approval gate
def make_gate_repo(name, approval, tasks):
    """approval: None | 'head' | 'stale'. tasks: list of (state, blocked?) in one open sprint."""
    repo = hv2.mk_repo(name)
    first = hv2.head(repo)
    hv2.commit(repo, "a.txt", "a\n", "second")
    cur = hv2.head(repo)
    assert first != cur
    (repo / ".harness-tools").mkdir()
    shutil.copy2(hv2.TOOLS / "ledger.py", repo / ".harness-tools" / "ledger.py")
    ts = []
    for i, (state, blocked) in enumerate(tasks, 1):
        t = {"id": f"S1-T{i}", "title": f"task {i}", "state": state}
        if blocked:
            t["blocked"] = {"class": "OPERATOR", "cause": "needs operator", "at": "2026-11-12T00:00:00+00:00"}
        ts.append(t)
    ap = None
    # S14-T6: a real approval carries the PM Bridge request id; "typed" is the same approval without it (never accepted)
    if approval == "head":
        ap = {"head": cur, "by": "GPT-PM", "at": "2026-11-12T00:00:00+00:00", "evidence": "test", "request_id": "11111111-2222-4333-8444-555555555555", "reply_id": "r1"}
    elif approval == "stale":
        ap = {"head": first, "by": "GPT-PM", "at": "2026-11-12T00:00:00+00:00", "evidence": "test", "request_id": "11111111-2222-4333-8444-555555555555", "reply_id": "r1"}
    elif approval == "typed":
        ap = {"head": cur, "by": "GPT-PM", "at": "2026-11-12T00:00:00+00:00", "evidence": "test"}
    led = {"version": 1, "project": name, "sprints": [{"id": "S1", "title": "s", "state": "open", "tasks": ts}],
           "approval": ap, "events": []}
    (repo / ".harness").mkdir()
    (repo / ".harness" / "ledger.json").write_text(json.dumps(led), encoding="utf-8")
    return repo


# The only accepted push is a standalone literal-URL one (core/DECISION_LOG.md 'HK-PUSHURL B94' and 'B100/B103/B107');
# wrapped and compound pushes are refused (the wrapper-correction entry: 'retaining standalone git/git-C').
FLAGS = "--no-follow-tags --recurse-submodules=no"
BRANCH = "sprint/s1"
PR = "gh pr create --title t --body b"
FORM = "push form not accepted"
COMPOUND = "compound push is unsupported"
DONE = [("done", False)]


def delivery(name, approval, tasks):
    """make_gate_repo plus what the accepted push needs: a local bare remote with main on the first commit, the sprint's
    branch, and the PM Bridge registry and log of the approval. Returns (repo, gate env, words after `git`)."""
    repo = make_gate_repo(name, approval, tasks)
    bare = hv2.fresh(name + "-origin")
    assert hv2.git(bare, "init", "-q", "--bare", "-b", "main").rc == 0
    url = bare.as_uri()
    assert hv2.git(repo, "remote", "add", "origin", url).rc == 0
    base, cur = hv2.git(repo, "rev-parse", "HEAD~1").out.strip(), hv2.head(repo)
    assert hv2.git(repo, "push", "-q", "origin", base + ":refs/heads/main").rc == 0
    led = hv2.load_ledger(repo)
    led["sprints"][0]["branch"] = BRANCH
    (repo / ".harness" / "ledger.json").write_text(json.dumps(led), encoding="utf-8")
    pm = hv2.fresh(name + "-pm")
    (pm / "config").mkdir()
    (pm / "state").mkdir()
    (pm / "config" / "projects.json").write_text(
        json.dumps({"projects": [{"projectId": name, "repoRoots": [str(repo)]}]}), encoding="utf-8")
    rid = "11111111-2222-4333-8444-555555555555"  # the request id of make_gate_repo's approval
    rows = [{"direction": "outbound", "reviewRequestId": rid, "project": name,
             "text": f"HARNESS_REVIEW_SCOPE: SPRINT S1\nHEAD: {cur}\nBASE: {base}\nTARGET: {base}\n"},
            {"direction": "inbound", "reviewRequestId": rid, "project": name, "correlated": True, "replyId": "r1",
             "text": f"VERDICT: APPROVE\nHEAD: {cur}\n"}]
    log = pm / "state" / "messages.jsonl"
    log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    env = {"HARNESS_PM_BRIDGE_ROOT": str(pm), "HARNESS_PM_BRIDGE_MESSAGES": str(log)}
    return repo, env, f"push {FLAGS} {url} {cur}:refs/heads/{BRANCH}"


def _expect(made, push_says=None, pr_says=None, client="claude"):
    """The accepted push and gh pr create: allowed when no phrase is given, else denied with that check's own phrase.
    Every other push form is denied for its form, whatever the ledger says."""
    repo, env, words = made
    rp = repo.as_posix()
    cases = [(f"git {words}", repo, push_says), (f"git -C {rp} {words}", hv2.TMP, push_says),
             (PR, repo, pr_says), (f"cd {rp} && {PR}", hv2.TMP, pr_says),
             ("git push", repo, FORM), (f"cd {rp} && git push", hv2.TMP, COMPOUND),
             (f"git -C {rp} push", hv2.TMP, FORM), (f"git -C {rp} push origin main", hv2.TMP, FORM),
             (f"cd {rp} && git {words}", hv2.TMP, COMPOUND)]
    fails = []
    for cmd, cwd, says in cases:
        denied, reason, r = gate(cmd, client, cwd=cwd, env=env)
        if says is None:
            if denied or r.out.strip():
                fails.append(f"wrongly denied: {cmd!r} cwd={cwd} out={r.out!r} err={r.err!r}")
        elif not denied or says not in reason:
            fails.append(f"want denial with {says!r}: {cmd!r} cwd={cwd} out={r.out!r} err={r.err!r}")
    check(fails)


def test_r2_denied_without_approval():
    _expect(delivery("r2a", None, DONE), "no correlated GPT-PM approval", "no GPT-PM approval is recorded")
    _expect(delivery("r2a2", "head", DONE))


def test_r2_denied_when_approval_bound_to_other_head():
    _expect(delivery("r2b", "stale", DONE), "approval head does not equal the outgoing source commit",
            "not to the current HEAD")
    _expect(delivery("r2b2", "head", DONE))


def test_r2_denied_when_approval_has_no_request_id():
    _expect(delivery("r2t", "typed", DONE), "no correlated GPT-PM approval", "no PM Bridge request id")
    # twin: the same repo with the request id is allowed
    _expect(delivery("r2t2", "head", DONE))


def test_r2_denied_when_task_todo():
    says = "nor explicitly blocked or dispositioned: S1-T2 (todo)"
    _expect(delivery("r2c", "head", [("verified", False), ("todo", False)]), says, says)
    _expect(delivery("r2c2", "head", [("verified", False), ("verified", False)]))


def test_r2_denied_when_task_implemented():
    says = "nor explicitly blocked or dispositioned: S1-T2 (implemented)"
    _expect(delivery("r2d", "head", [("done", False), ("implemented", False)]), says, says)
    _expect(delivery("r2d2", "head", [("done", False), ("done", False)]))


def test_r2_allowed_when_approved_and_all_verified_done_or_blocked():
    made = delivery("r2e", "head", [("verified", False), ("done", False), ("todo", True)])
    _expect(made)
    # a blocked marker without `at` does not count (core/DECISION_LOG.md 'HK-D02.1', stricter blocked marker)
    led = hv2.load_ledger(made[0])
    del led["sprints"][0]["tasks"][2]["blocked"]["at"]
    (made[0] / ".harness" / "ledger.json").write_text(json.dumps(led), encoding="utf-8")
    says = "invalid blocked marker for task S1-T3"
    _expect(made, says, says)


def test_r2_dry_run_allowed_even_without_approval():
    repo = make_gate_repo("r2f", None, [("todo", False)])
    rp = repo.as_posix()
    for cmd, cwd in [("git push --dry-run", repo), (f"git -C {rp} push --dry-run", hv2.TMP),
                     (f"cd {rp} && git push --dry-run origin main", hv2.TMP)]:
        denied, reason, r = gate(cmd, "claude", cwd=cwd)
        assert not denied, (cmd, reason)


def test_r2_repo_without_ledger_allowed():
    repo = hv2.mk_repo("r2g")
    rp = repo.as_posix()
    for cmd, cwd in [("git push", repo), (f"git -C {rp} push", hv2.TMP), (f"cd {rp} && git push", hv2.TMP),
                     ("gh pr create --title t", repo)]:
        denied, reason, r = gate(cmd, "claude", cwd=cwd)
        assert not denied, (cmd, reason)


def test_r2_codex_shell_push_gate():
    _expect(delivery("r2h", "stale", DONE), "approval head does not equal the outgoing source commit",
            "not to the current HEAD", client="codex")
    _expect(delivery("r2i", "head", DONE), client="codex")


# ------------------------------------------------------------------ R1 git side: workflow_guard + pre-push hook
def refuses_new_main(repo):
    """Creating main on a remote is refused by design (core/DECISION_LOG.md 'HK-D02.1 review round 2')."""
    r = hv2.git(repo, "push", "origin", "main", env={"HARNESS_PYTHON": PY})
    assert r.rc != 0 and "protected branch creation requires a separate bootstrap" in r.all, r.all


def push_with_workflow(name, workflow_text):
    repo = hv2.mk_repo(name)
    hv2.commit(repo, ".github/workflows/ci.yml", workflow_text, "add workflow")
    bare = hv2.fresh(name + "-remote")
    assert hv2.git(bare, "init", "-q", "--bare", "-b", "main").rc == 0
    assert hv2.git(repo, "remote", "add", "origin", str(bare)).rc == 0
    tools = repo / ".harness-tools"
    tools.mkdir()
    for f in ("ledger.py", "workflow_guard.py"):
        shutil.copy2(hv2.TOOLS / f, tools / f)
    hooks = repo / "hooks-copy"
    shutil.copytree(hv2.TOOLS / "githooks", hooks)
    h = hv2.head(repo)
    (repo / ".harness").mkdir()
    (repo / ".harness" / "ledger.json").write_text(json.dumps(
        {"version": 1, "project": name, "sprints": [], "events": [],
         "approval": {"head": h, "by": "GPT-PM", "at": "2026-11-12T00:00:00+00:00", "evidence": "test", "request_id": "11111111-2222-4333-8444-555555555555", "reply_id": "r1"}}), encoding="utf-8")
    assert hv2.git(repo, "config", "core.hooksPath", hooks.as_posix()).rc == 0
    r = hv2.git(repo, "push", "origin", "main:refs/heads/" + BRANCH, env={"HARNESS_PYTHON": PY})
    remote_has = hv2.git(bare, "rev-parse", "--verify", "-q", "refs/heads/" + BRANCH)
    return r, remote_has.rc == 0, h, remote_has.out.strip(), repo


BAD_WORKFLOWS = {
    "push-list": "name: ci\non: [push]\njobs:\n  b:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n",
    "pull_request": "name: ci\non:\n  pull_request:\n    branches: [main]\njobs:\n  b:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n",
    "schedule": "name: ci\non:\n  schedule:\n    - cron: '0 3 * * *'\njobs:\n  b:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n",
}


def test_prepush_refuses_auto_trigger_workflows():
    fails = []
    for key, text in BAD_WORKFLOWS.items():
        r, pushed, head, remote_head, _ = push_with_workflow("wf-" + key.replace("_", ""), text)
        msg = r.all
        if r.rc == 0:
            fails.append(f"{key}: push accepted, expected refusal: {msg}")
        if pushed:
            fails.append(f"{key}: remote has the branch although push should be refused")
        if ".github/workflows/ci.yml" not in msg:
            fails.append(f"{key}: message does not name the file: {msg}")
        if "workflow_dispatch" not in msg:
            fails.append(f"{key}: message does not name workflow_dispatch: {msg}")
    check(fails)


def test_prepush_accepts_workflow_dispatch_only():
    text = "name: ci\non: workflow_dispatch\njobs:\n  b:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n"
    r, pushed, head, remote_head, repo = push_with_workflow("wf-ok", text)
    assert r.rc == 0, r.all
    assert pushed and remote_head == head, (remote_head, head, r.all)
    refuses_new_main(repo)


# ------------------------------------------------------------------ R4: agent visibility
def test_r4_build_registers_agent_visibility():
    src = hv2.copy_source("r4build")
    r = hv2.run([PY, "-I", str(src / "tools" / "build.py")], src)
    assert r.rc == 0, r.all
    cfg = json.loads((src / "out" / "claude" / "settings.hooks.json").read_text(encoding="utf-8"))["hooks"]

    def has(event, matcher):
        for g in cfg.get(event, []):
            if g.get("matcher", "") != matcher:
                continue
            for h in g["hooks"]:
                if "agent_visibility.py" in (h.get("args") or []) or "agent_visibility.py" in h.get("command", ""):
                    return True
        return False

    assert has("SubagentStart", ""), json.dumps(cfg.get("SubagentStart"))
    assert has("PreToolUse", "Agent|Task"), json.dumps([g.get("matcher") for g in cfg.get("PreToolUse", [])])
    assert has("SubagentStop", ""), json.dumps(cfg.get("SubagentStop"))


def _line_count(outputs, needle):
    n = 0
    for out in outputs:
        if out.strip():
            m = json.loads(out).get("systemMessage", "")
            n += m.count(needle)
    return n


def test_r4_start_line_printed_once_for_pre_pre_and_subagent_start():
    cwd = hv2.fresh("r4cwd")
    (cwd / ".git").mkdir()
    pre = {"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_use_id": "t1", "session_id": "r4s",
           "cwd": str(cwd), "tool_input": {"subagent_type": "code-reviewer", "description": "Review x"}}
    start = {"hook_event_name": "SubagentStart", "agent_type": "code-reviewer", "session_id": "r4s", "cwd": str(cwd)}
    stop = {"hook_event_name": "SubagentStop", "agent_type": "code-reviewer", "session_id": "r4s", "cwd": str(cwd)}
    # isolated state so earlier tests cannot leave a matching unfinished entry
    state = hv2.fresh("r4state")
    import os
    saved = os.environ.get("HARNESS_HOOK_STATE")
    outs = []
    try:
        os.environ["HARNESS_HOOK_STATE"] = str(state)
        for p in (pre, pre, start):
            r = hv2.run([PY, "-s", "-X", "utf8", str(RUNNER), "agent_visibility.py", "--harness-client=claude"],
                        hv2.TMP, env={"HARNESS_HOOK_STATE": str(state)}, inp=json.dumps(p))
            assert r.rc == 0, r.all
            outs.append(r.out)
        needle = "[agent START] code-reviewer | role code-reviewer"
        assert _line_count(outs, needle) == 1, outs
        assert _line_count(outs, "[agent START]") == 1, outs
        r = hv2.run([PY, "-s", "-X", "utf8", str(RUNNER), "agent_visibility.py", "--harness-client=claude"],
                    hv2.TMP, env={"HARNESS_HOOK_STATE": str(state)}, inp=json.dumps(stop))
        assert r.rc == 0, r.all
        assert _line_count([r.out], "[agent STOP] code-reviewer") == 1, r.out
        assert "[agent START]" not in r.out
    finally:
        if saved is None:
            os.environ.pop("HARNESS_HOOK_STATE", None)
        else:
            os.environ["HARNESS_HOOK_STATE"] = saved


if __name__ == "__main__":
    sys.exit(hv2.run_all(globals()))
