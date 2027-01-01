"""Sprint HK-DUAL acceptance criteria (tasks HK-DUAL-1 and HK-DUAL-2). Plain script, no pytest.

HK-DUAL-1: a transcript row's `promptId` (or `prompt_id`) that matches the UserPromptSubmit receipt plus a literal GO
allows ExitPlanMode exactly once; a row with no id, another id or two disagreeing spellings is refused.
HK-DUAL-2: no drive literal decides where PM Bridge, the ask-routing state and the scratch root are.
Every hook run is a real process with a temp HOME, temp state folders and a temp machine config. Nothing touches the
real home state, the real scratch root or the real PM Bridge log.
"""
import importlib.util
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

_s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_s)
sys.modules["hv2"] = h
_s.loader.exec_module(h)

HOOKS = h.SRC / "harness" / "hooks"
REAL_CONFIG = Path.home() / ".harness-hooks" / "config.json"  # read only, before any case changes HOME
DROP = ("CLAUDE", "CODEX", "HARNESS", "PM_BRIDGE", "SESSION_", "ANTHROPIC")


def _box(name):
    box = h.fresh("hkdual_" + name)
    (box / "home").mkdir()
    return box


def _env(box, **extra):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(DROP)}
    env.update({
        "PYTHONIOENCODING": "utf-8", "GIT_TERMINAL_PROMPT": "0",
        "HOME": str(box / "home"), "USERPROFILE": str(box / "home"),
        "HARNESS_HOOK_CONFIG": str(box / "machine.json"),  # absent unless a case writes it
        "HARNESS_HOOK_STATE": str(box / "hs"), "HARNESS_METRICS_DIR": str(box / "metrics"),
    })
    env.update(extra)
    return {k: v for k, v in env.items() if v is not None}


def _run(args, env, cwd, inp=""):
    return subprocess.run([h.PY, "-s", *args], input=inp, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, cwd=str(cwd), timeout=90)


def _json_of(code, env, cwd, *argv):
    cp = _run(["-c", code, *argv], env, cwd)
    assert cp.returncode == 0, cp.stderr[-1200:]
    return json.loads(cp.stdout)


# ------------------------------------------------------------------------------------------------ HK-DUAL-1
def _decision(cp):
    assert cp.returncode == 0, (cp.returncode, cp.stdout, cp.stderr[-800:])
    if not cp.stdout.strip():
        return "allow"
    out = json.loads(cp.stdout)
    return out.get("decision") or out["hookSpecificOutput"]["permissionDecision"]


def _plan_exits(name, row_ids, calls=1):
    """One literal GO row carrying `row_ids(receipt_id)`, its UserPromptSubmit receipt, then `calls` plan exits."""
    box = _box("plan_" + name)
    env = _env(box, CLAUDE_HOOK_STATE_DIR=str(box / "claude_state"))
    prompt_id, session = str(uuid.uuid4()), "hkdual-session"
    transcript = box / "transcript.jsonl"
    row = {"type": "user", "timestamp": "2026-12-01T12:00:00.000Z", "uuid": str(uuid.uuid4()),
           "message": {"role": "user", "content": "GO"}, **row_ids(prompt_id)}
    transcript.write_text(json.dumps(row) + "\n", encoding="utf-8", newline="\n")
    base = {"session_id": session, "prompt_id": prompt_id, "transcript_path": str(transcript)}
    gate = [str(HOOKS / "plan_approval_gate.py"), "--harness-client=claude"]
    submit = _run(gate, env, box, json.dumps({**base, "hook_event_name": "UserPromptSubmit", "prompt": "GO"}))
    assert _decision(submit) == "allow", submit.stdout
    got = []
    for n in range(calls):
        got.append(_decision(_run(gate, env, box, json.dumps({
            **base, "hook_event_name": "PreToolUse", "tool_name": "ExitPlanMode", "tool_input": {"plan": "p"},
            "tool_use_id": f"toolu_hkdual_{n}", "permission_mode": "bypassPermissions"}))))
    return got


def test_promptid_row_allows_plan_exit_exactly_once():
    assert _plan_exits("camel", lambda i: {"promptId": i}, calls=2) == ["allow", "deny"]


def test_prompt_id_row_is_read_too():
    assert _plan_exits("snake", lambda i: {"prompt_id": i}, calls=2) == ["allow", "deny"]


def test_two_agreeing_spellings_allow():
    assert _plan_exits("agree", lambda i: {"promptId": i, "prompt_id": i}) == ["allow"]


def test_row_without_prompt_id_is_refused():
    assert _plan_exits("none", lambda i: {}) == ["deny"]


def test_row_with_another_prompt_id_is_refused():
    other = str(uuid.uuid4())
    assert _plan_exits("other_camel", lambda i: {"promptId": other}) == ["deny"]
    assert _plan_exits("other_snake", lambda i: {"prompt_id": other}) == ["deny"]


def test_conflicting_spellings_are_refused_whichever_one_matches():
    other = str(uuid.uuid4())
    assert _plan_exits("conflict_a", lambda i: {"promptId": i, "prompt_id": other}) == ["deny"]
    assert _plan_exits("conflict_b", lambda i: {"promptId": other, "prompt_id": i}) == ["deny"]
    assert _plan_exits("conflict_type", lambda i: {"promptId": 7, "prompt_id": i}) == ["deny"]


# ------------------------------------------------------------------------------------------------ HK-DUAL-2: PM Bridge
PM_CODE = ("import sys,json,pathlib\n"
           "sys.path.insert(0, sys.argv[1]); import _pm_approval as p\n"
           "project, why = p.registered_project(pathlib.Path(sys.argv[2]))\n"
           "print(json.dumps({'root': str(p.pm_root()), 'absolute': p.pm_root().is_absolute(),"
           " 'project': project, 'why': why}))\n")


def _registry(folder, repo, project):
    (folder / "config").mkdir(parents=True)
    (folder / "config" / "projects.json").write_text(
        json.dumps({"projects": [{"projectId": project, "repoRoots": [str(repo)]}]}), encoding="utf-8")


def _pm(box, cwd=None, **env):
    return _json_of(PM_CODE, _env(box, **env), cwd or box, str(HOOKS), str(box / "repo"))


def test_pm_root_variable_wins_over_the_state_folder():
    box = _box("pm_var")
    _registry(box / "named", box / "repo", "from-variable")
    _registry(box / "other", box / "repo", "from-state")
    got = _pm(box, HARNESS_PM_BRIDGE_ROOT=str(box / "named"), PM_BRIDGE_STATE_DIR=str(box / "other" / "state"))
    assert Path(got["root"]) == box / "named" and got["project"] == "from-variable", got


def test_pm_root_is_the_parent_of_a_state_folder_from_environment_or_machine_config():
    box = _box("pm_state")
    _registry(box / "bridge", box / "repo", "from-state")
    got = _pm(box, PM_BRIDGE_STATE_DIR=str(box / "bridge" / "state"))
    assert Path(got["root"]) == box / "bridge" and got["project"] == "from-state", got
    (box / "machine.json").write_text(json.dumps({"PM_BRIDGE_STATE_DIR": str(box / "bridge" / "state")}),
                                      encoding="utf-8")
    got = _pm(box)
    assert Path(got["root"]) == box / "bridge" and got["project"] == "from-state", got


def test_pm_root_is_refused_when_nothing_names_it_even_beside_a_planted_registry():
    box = _box("pm_refused")
    planted = box / "planted"  # the working folder carries registries a relative root would pick up
    _registry(planted, box / "repo", "planted")
    _registry(planted / "rel", box / "repo", "planted-relative")
    _registry(box / "bridge", box / "repo", "not-a-state-folder")
    for env in ({}, {"PM_BRIDGE_STATE_DIR": str(box / "bridge" / "data")}, {"PM_BRIDGE_STATE_DIR": "state"},
                {"PM_BRIDGE_STATE_DIR": "rel/state"}):
        got = _pm(box, cwd=planted, **env)
        assert got["project"] is None and not got["absolute"] and got["why"], (env, got)


# ------------------------------------------------------------------------------------------- HK-DUAL-2: ask routing
def test_ask_routing_gate_writes_its_decisions_under_the_hook_state_folder():
    box = _box("ask")
    cp = _run([str(HOOKS / "ask_routing_gate.py")], _env(box), box, json.dumps({
        "session_id": "hkdual-ask", "tool_name": "AskUserQuestion",
        "tool_input": {"questions": [{"question": "Which colour?", "options": [{"label": "blue"}]}]}}))
    assert cp.returncode == 0, cp.stderr[-800:]
    log = box / "hs" / "ask_routing" / "decisions.jsonl"
    assert log.is_file() and log.read_text(encoding="utf-8").strip(), (cp.stdout, sorted(box.rglob("*")))


# --------------------------------------------------------------------------------------------- HK-DUAL-2: scratch
ROOT_CODE = ("import sys,json,importlib.util\n"
             "sys.path.insert(0, sys.argv[1])\n"
             "out={}\n"
             "for n in ('scratch_cleanup','worktree_policy'):\n"
             "    s=importlib.util.spec_from_file_location(n, sys.argv[1]+'/'+n+'.py'); m=importlib.util.module_from_spec(s)\n"
             "    s.loader.exec_module(m); out[n]=str(m.SCRATCH_ROOT)\n"
             "print(json.dumps(out))\n")


def test_scratch_root_equals_the_worktree_policy_root():
    box = _box("roots")
    for name, env, want in (
            ("variable", {"CLAUDE_WORKTREE_SCRATCH_ROOT": str(box / "mine")}, box / "mine"),
            ("default", {}, box / "hs" / "scratch_worktrees"),
            ("policy state", {"CLAUDE_WORKTREE_POLICY_STATE": str(box / "p" / "wp")}, box / "p" / "scratch_worktrees")):
        got = _json_of(ROOT_CODE, _env(box, **env), box, str(HOOKS))
        assert Path(got["scratch_cleanup"]) == want == Path(got["worktree_policy"]), (name, got)


def test_scratch_cleanup_honours_the_variable_and_refuses_a_relative_one():
    box = _box("clean")
    repo = h.new_repo(box / "repo")
    root = box / "sr"
    root.mkdir()
    target = root / "wt1"
    assert h.git(repo, "worktree", "add", "-q", "-b", "wt1", str(target)).rc == 0
    ledger = box / "home" / ".harness-hooks" / "state" / "worktree_policy" / "scratch.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps({"path": str(target), "sid": "hkdual-owner"}) + "\n", encoding="utf-8")

    def clean(value, cwd):
        cp = _run([str(HOOKS / "scratch_cleanup.py"), str(target)],
                  _env(box, CLAUDE_WORKTREE_SCRATCH_ROOT=value, CLAUDE_CODE_SESSION_ID="hkdual-owner"), cwd)
        assert cp.stdout.strip(), cp.stderr[-800:]
        return cp.returncode, json.loads(cp.stdout)

    (box / "elsewhere").mkdir()
    for value, cwd in (("sr", box), (str(box / "elsewhere"), box), (None, box)):
        code, row = clean(value, cwd)
        assert (code, row["status"]) == (1, "refused") and target.is_dir(), (value, row)
    code, row = clean("sr", box)
    assert "absolute" in row["reason"], row  # refused for being relative, not for something that happened later
    code, row = clean(str(root), box)
    assert (code, row["status"]) == (0, "quarantined"), row
    assert not target.exists() and Path(row["moved_to"]).parent == Path(os.path.normcase(root / "_quarantine")), row
    assert Path(row["moved_to"], "README.md").is_file(), row


# ------------------------------------------------------------------------------------- HK-DUAL-2: this machine
def test_this_machines_config_resolves_the_same_folders_as_before():
    if not REAL_CONFIG.is_file():
        print("SKIP machine config not installed on this machine")
        return
    box = _box("machine")
    (box / "machine.json").write_bytes(REAL_CONFIG.read_bytes())  # a copy; state paths with ~ land in the temp HOME
    env = _env(box, HARNESS_HOOK_STATE=None)
    code = ("import sys,json; sys.path.insert(0, sys.argv[1]); import _pm_approval as p, scratch_cleanup as s\n"
            "print(json.dumps({'pm': str(p.pm_root()), 'scratch': s.SCRATCH_ROOT}))\n")
    got = _json_of(code, env, box, str(HOOKS))
    norm = {k: os.path.normcase(os.path.normpath(v)) for k, v in got.items()}
    assert norm == {"pm": os.path.normcase(r"D:\Repo\pm-bridge"),
                    "scratch": os.path.normcase(r"D:\tmp\scratch_worktrees")}, got


if __name__ == "__main__":
    sys.exit(h.run_all(globals(), workers=8))
