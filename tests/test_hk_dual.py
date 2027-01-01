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
import tarfile
import time
import uuid
from pathlib import Path

_s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_s)
sys.modules["hv2"] = h
_s.loader.exec_module(h)

HOOKS = h.SRC / "harness" / "hooks"
REAL_CONFIG = Path.home() / ".harness-hooks" / "config.json"  # read only, before any case changes HOME
DROP = ("CLAUDE", "CODEX", "HARNESS", "PM_BRIDGE", "SESSION_", "ANTHROPIC")
OLD_READER = "636785c"  # the last main commit whose gate did not read `promptId`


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


def _plan_setup(name, row_ids):
    """One literal GO row carrying `row_ids(receipt_id)` and its recorded UserPromptSubmit receipt."""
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
    return box, env, gate, base


def _exit_payload(base, n):
    return json.dumps({**base, "hook_event_name": "PreToolUse", "tool_name": "ExitPlanMode",
                       "tool_input": {"plan": "p"}, "tool_use_id": f"toolu_hkdual_{n}",
                       "permission_mode": "bypassPermissions"})


def _plan_exits(name, row_ids, calls=1):
    """`calls` plan exits, one after another, over one prepared GO."""
    box, env, gate, base = _plan_setup(name, row_ids)
    return [_decision(_run(gate, env, box, _exit_payload(base, n))) for n in range(calls)]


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


def test_an_explicit_null_spelling_beside_a_matching_one_is_refused():
    assert _plan_exits("null_snake", lambda i: {"promptId": i, "prompt_id": None}) == ["deny"]
    assert _plan_exits("null_camel", lambda i: {"promptId": None, "prompt_id": i}) == ["deny"]


# ----------------------------------------------------------------------------- HK-DUAL-1: the GO is consumed once
def _together(box, env, args, payloads):
    """Start one hook process per payload, let all reach their stdin read, then release them together."""
    procs = [subprocess.Popen([h.PY, "-s", *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=env,
                              cwd=str(box)) for _ in payloads]
    try:
        time.sleep(1.0)
        for proc, payload in zip(procs, payloads):
            proc.stdin.write(payload)
        for proc in procs:
            proc.stdin.close()
            proc.stdin = None
        done = []
        for proc in procs:
            out, err = proc.communicate(timeout=60)
            done.append(subprocess.CompletedProcess(args, proc.returncode, out, err))
        return done
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()


# Runs the gate with every os.replace onto the marker held back, so the process that consumes the GO stays between
# reading and writing the marker while the other one runs. It leaves the time each process had its payload and was
# about to enter the gate, and the time each delayed write was let go.
SLOW_REPLACE = ("import io,os,sys,time,runpy,pathlib\n"
                "gate, marker, traces = sys.argv[1:4]\n"
                "sys.path.insert(0, os.path.dirname(gate))\n"
                "import _agentio\n"  # loaded before the payload is taken, so that start-up time is not in the window
                "real = os.replace\n"
                "def note(kind):\n"
                "    pathlib.Path(traces, f'{kind}_{os.getpid()}').write_text(repr(time.time()), encoding='utf-8')\n"
                "def replace(src, dst, *a, **k):\n"
                "    if os.path.normcase(os.fspath(dst)) == os.path.normcase(marker):\n"
                "        time.sleep(2.0)\n"
                "        note('released')\n"
                "    return real(src, dst, *a, **k)\n"
                "os.replace = replace\n"
                "sys.stdin = io.TextIOWrapper(io.BytesIO(sys.stdin.buffer.read()), encoding='utf-8')\n"
                "note('ready')\n"
                "sys.argv = [gate, '--harness-client=claude']\n"
                "runpy.run_path(gate, run_name='__main__')\n")


def test_two_plan_exits_started_together_consume_one_go_once():
    box, env, gate, base = _plan_setup("race", lambda i: {"promptId": i})
    marker, = (box / "claude_state" / "claude_plan_approval").glob("*.json")
    wrapper, traces = box / "slow_replace.py", box / "traces"
    wrapper.write_text(SLOW_REPLACE, encoding="utf-8")
    traces.mkdir()
    done = _together(box, env, [str(wrapper), gate[0], str(marker), str(traces)],
                     [_exit_payload(base, 0), _exit_payload(base, 1)])
    got = sorted(_decision(cp) for cp in done)
    times = {kind: [float(p.read_text(encoding="utf-8")) for p in traces.glob(kind + "_*")]
             for kind in ("ready", "released")}
    # the overlap really happened: both were at the gate before the first delayed write was let go
    assert len(times["ready"]) == 2 and times["released"] and max(times["ready"]) < min(times["released"]), times
    assert got == ["allow", "deny"], (got, [cp.stdout for cp in done])


# Runs the gate with every os.replace onto the marker failing, and leaves a trace that the failure was reached.
BROKEN_REPLACE = ("import os,sys,runpy,pathlib\n"
                  "gate, marker, trace = sys.argv[1:4]\n"
                  "real = os.replace\n"
                  "def replace(src, dst, *a, **k):\n"
                  "    if os.path.normcase(os.fspath(dst)) == os.path.normcase(marker):\n"
                  "        pathlib.Path(trace).write_text('hit', encoding='utf-8')\n"
                  "        raise OSError('marker write refused by the test')\n"
                  "    return real(src, dst, *a, **k)\n"
                  "os.replace = replace\n"
                  "sys.path.insert(0, os.path.dirname(gate))\n"
                  "sys.argv = [gate, '--harness-client=claude']\n"
                  "runpy.run_path(gate, run_name='__main__')\n")


def test_a_go_whose_consumption_cannot_be_written_is_refused_and_stays_unconsumed():
    box, env, gate, base = _plan_setup("nowrite", lambda i: {"promptId": i})
    marker, = (box / "claude_state" / "claude_plan_approval").glob("*.json")
    before = marker.read_bytes()
    wrapper, trace = box / "broken_replace.py", box / "replace_hit"
    wrapper.write_text(BROKEN_REPLACE, encoding="utf-8")
    cp = _run([str(wrapper), gate[0], str(marker), str(trace)], env, box, _exit_payload(base, 0))
    assert _decision(cp) == "deny", cp.stdout
    assert trace.is_file(), cp.stdout  # refused because of the write, not for an earlier reason
    assert marker.read_bytes() == before
    # the same GO is still good once the marker can be written, and only once
    assert [_decision(_run(gate, env, box, _exit_payload(base, n))) for n in (1, 2)] == ["allow", "deny"]


# ------------------------------------------------------------------------------- HK-DUAL-1: who counts as a human
HUMAN_CODE = ("import sys,json\n"
              "sys.path.insert(0, sys.argv[1]); import repeat_work_gate as g\n"
              "print(json.dumps([g.is_human({'type': 'user', 'turnOrigin': 'human', 'message': {'role': 'user',"
              " 'content': [{'type': 'text', 'text': t} for t in texts]}}) for texts in json.loads(sys.argv[2])]))\n")
REMINDER = "<system-reminder>injected</system-reminder>"


def _humans(name, rows):
    box = _box(name)
    return _json_of(HUMAN_CODE, _env(box), box, str(HOOKS), json.dumps(rows))


def test_typed_text_after_an_empty_block_and_a_reminder_counts_as_a_human_message():
    rows = [[blank, REMINDER, "try once more"] for blank in ("", "   ", "\n\t")]
    rows += [[REMINDER, "", "try once more"], ["", REMINDER, " ", REMINDER, "try once more"]]
    assert _humans("human_typed", rows) == [True] * len(rows)


def test_only_empty_blocks_and_reminders_are_not_a_human_message():
    rows = [[""], ["  ", "\n"], ["", REMINDER], [REMINDER, " "], ["", REMINDER, "  ", REMINDER, ""]]
    assert _humans("human_injected", rows) == [False] * len(rows)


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


# --------------------------------------------------------------------- HK-DUAL-1: state saved by the OLD reader
class _Session:
    """One session whose plan gate marker the gate of OLD_READER wrote, before the gate of this tree takes over."""

    def __init__(self, name):
        self.box = _box("old_" + name)
        tar = self.box / "old.tar"
        made = h.git(h.SRC, "archive", "--format=tar", "-o", str(tar), OLD_READER, "harness")
        assert made.rc == 0, made.all
        with tarfile.open(tar) as t:
            t.extractall(self.box / "old", filter="data")
        self.old = self.box / "old" / "harness" / "hooks"
        self.env = _env(self.box, CLAUDE_HOOK_STATE_DIR=str(self.box / "claude_state"))
        self.transcript = self.box / "transcript.jsonl"
        self.transcript.write_text("", encoding="utf-8")
        self.rows = 0

    def row(self, text):
        prompt_id = str(uuid.uuid4())
        with self.transcript.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({"type": "user", "timestamp": f"2026-12-01T12:00:{self.rows:02d}.000Z",
                                 "uuid": str(uuid.uuid4()), "promptId": prompt_id,
                                 "message": {"role": "user", "content": text}}) + "\n")
        self.rows += 1
        return prompt_id

    def _gate(self, hooks, prompt_id, **event):
        return _decision(_run([str(hooks / "plan_approval_gate.py"), "--harness-client=claude"], self.env, self.box,
                              json.dumps({"session_id": "hkdual-old", "prompt_id": prompt_id,
                                          "transcript_path": str(self.transcript), **event})))

    def submit(self, prompt_id, text, hooks=HOOKS):
        assert self._gate(hooks, prompt_id, hook_event_name="UserPromptSubmit", prompt=text) == "allow"

    def leave(self, prompt_id, hooks=HOOKS):
        return self._gate(hooks, prompt_id, hook_event_name="PreToolUse", tool_name="ExitPlanMode",
                          tool_input={"plan": "p"}, tool_use_id="toolu_old", permission_mode="bypassPermissions")

    def marker(self):
        path, = (self.box / "claude_state" / "claude_plan_approval").glob("*.json")
        return path

    def frontier(self):
        return json.loads(self.marker().read_text(encoding="utf-8"))["prompt_event_frontier"]

    def change_frontier(self, **fields):
        value = json.loads(self.marker().read_text(encoding="utf-8"))
        value["prompt_event_frontier"].update(fields)
        self.marker().write_text(json.dumps(value), encoding="utf-8")


def _old_marker_on_the_go_row(name):
    """The old gate recorded the GO itself and refused the exit: its frontier names the GO row without an id."""
    s = _Session(name)
    go = s.row("GO")
    s.submit(go, "GO", hooks=s.old)
    assert s.leave(go, hooks=s.old) == "deny"  # the defect that was in the field
    assert s.frontier()["source_id"] and s.frontier()["prompt_id"] is None, s.frontier()
    return s, go


def _old_marker_before_the_go_row(name):
    """The old gate recorded an earlier message; the GO row comes after the upgrade."""
    s = _Session(name)
    first = s.row("make a plan")
    s.submit(first, "make a plan", hooks=s.old)
    assert s.frontier()["source_id"] and s.frontier()["prompt_id"] is None, s.frontier()
    return s


def test_old_marker_on_the_go_row_lets_that_go_be_consumed_once():
    s, go = _old_marker_on_the_go_row("same")
    assert [s.leave(go), s.leave(go)] == ["allow", "deny"]


def test_old_marker_on_an_earlier_row_lets_a_later_go_be_consumed_once():
    s = _old_marker_before_the_go_row("later")
    go = s.row("GO")
    s.submit(go, "GO")
    assert [s.leave(go), s.leave(go)] == ["allow", "deny"]


def test_frontier_with_another_prompt_id_is_still_refused():
    s, go = _old_marker_on_the_go_row("wrong_same")
    s.change_frontier(prompt_id=str(uuid.uuid4()))
    assert s.leave(go) == "deny"
    s = _old_marker_before_the_go_row("wrong_later")
    s.change_frontier(prompt_id=str(uuid.uuid4()))
    go = s.row("GO")
    s.submit(go, "GO")
    assert s.leave(go) == "deny"


def test_old_frontier_that_no_longer_matches_its_row_is_refused():
    for name, change in (("line", {"source_line": 2}), ("time", {"source_timestamp": "2026-12-01T11:00:00.000Z"}),
                         ("identity", {"source_id": "0" * 64})):
        s, go = _old_marker_on_the_go_row("moved_" + name)
        s.change_frontier(**change)
        assert s.leave(go) == "deny", name


# --------------------------------------------------------------------------------- HK-DUAL-2: the evidence guard
def _guard(box, path, **env):
    """'' when the guard lets a Write and a shell redirect to `path` pass; "deny" when it refuses both."""
    got = []
    for tool, tool_input in (("Write", {"file_path": str(path)}),
                             ("Bash", {"command": f'echo x >> "{path.as_posix()}"'})):
        cp = _run([str(HOOKS / "evidence_guard.py"), "--harness-client=claude"], _env(box, **env), box, json.dumps(
            {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": tool_input, "cwd": str(box)}))
        assert cp.returncode == 0 and "Traceback" not in cp.stderr, cp.stderr[-800:]
        got.append(_decision(cp) if cp.stdout.strip() else "")
    assert got[0] == got[1], (str(path), got)
    return got[0]


def test_guard_protects_pm_bridge_files_by_name_when_nothing_names_the_checkout():
    box = _box("guard_none")
    assert _guard(box, box / "x" / "pm-bridge" / "state" / "messages.jsonl") == "deny"
    assert _guard(box, box / "x" / "pm-bridge" / "config" / "projects.json") == "deny"
    assert _guard(box, box / "x" / "other" / "state" / "messages.jsonl") == ""  # control: not every such name
    assert _guard(box, box / "x" / "other" / "config" / "projects.json") == ""


def test_guard_protects_the_log_in_a_state_folder_of_any_name():
    box = _box("guard_data")
    log = box / "bridge" / "data" / "messages.jsonl"
    assert _guard(box, log) == ""  # control: without the setting nothing names this file
    assert _guard(box, log, PM_BRIDGE_STATE_DIR=str(log.parent)) == "deny"


def _shell(box, cwd, command, **env):
    """The guard's decision on one Bash command run in `cwd`; only `env` can name the PM Bridge checkout."""
    cp = _run([str(HOOKS / "evidence_guard.py"), "--harness-client=claude"], _env(box, **env), box, json.dumps(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command},
         "cwd": str(cwd)}))
    assert cp.returncode == 0 and "Traceback" not in cp.stderr, cp.stderr[-800:]
    return _decision(cp) if cp.stdout.strip() else ""


def test_guard_lets_a_bare_wildcard_pass_in_an_ordinary_project_and_still_refuses_the_pm_bridge_files():
    box = _box("guard_bare_star")
    project = box / "project"
    for made in ("dist/a/b/c.json", "runs/a/b/c.jsonl"):
        (project / made).parent.mkdir(parents=True)
        (project / made).write_text("{}\n", encoding="utf-8")
    checkout = box / "named" / "pm-bridge"
    _registry(checkout, box / "repo", "configured")
    for name, env in (("unnamed", {}), ("configured", {"HARNESS_PM_BRIDGE_ROOT": str(checkout)})):
        for command in ("rm dist/*/*/*.json", "rm runs/*/*/*.jsonl"):
            assert _shell(box, project, command, **env) == "", (name, command)
        # the configured checkout and one that only its name gives away
        for root in (checkout, box / "x" / "pm-bridge"):
            for tail in ("state/messages.jsonl", "config/projects.json"):
                assert _guard(box, root / tail, **env) == "deny", (name, str(root), tail)


def test_guard_refuses_a_partial_glob_for_pm_bridge_when_nothing_names_the_checkout():
    box = _box("guard_partial_glob")  # the files do not exist: only the names can be the reason for the refusal
    for path in ("x/pm-bridg?/state/messages.jsonl", "x/pm-*/config/projects.json"):
        for command in (f"echo x >> {path}", f"rm {path}"):
            assert _shell(box, box, command) == "deny", command


def _lookalike(box, name, kind, repo=False):
    """A folder (`repo`: a git repository) whose `pm-bridge` only looks like a checkout: neither PM Bridge file is
    in it. Removal cases need a plain folder: removing a repository is refused for its own .git/config."""
    tree = h.new_repo(box / name) if repo else box / name
    if kind == "config":
        (tree / "pm-bridge" / "config").mkdir(parents=True)
        (tree / "pm-bridge" / "config" / "other.md").write_text("x\n", encoding="utf-8")
    else:
        (tree / "pm-bridge" / "state").mkdir(parents=True)
    return tree


def test_guard_allows_removing_a_folder_that_only_looks_like_a_pm_bridge_checkout():
    box = _box("guard_lookalike")
    for kind in ("config", "state"):
        tree = _lookalike(box, kind, kind)
        for folder in (tree, tree / "pm-bridge", tree / "pm-bridge" / kind):
            assert _shell(box, box, f'rm -rf "{folder.as_posix()}"') == "", (kind, str(folder))
        above = box / ("above_" + kind)  # the look-alike is found only by the scan below the removed folder
        (above / "sub").mkdir(parents=True)
        tree.rename(above / "sub" / "tree")
        assert _shell(box, box, f'rm -rf "{above.as_posix()}"') == "", (kind, "above")


def test_guard_allows_git_checkout_in_a_tree_that_only_looks_like_a_pm_bridge_checkout():
    box = _box("guard_checkout")
    for kind in ("config", "state"):
        tree = _lookalike(box, kind, kind, repo=True)
        assert _shell(box, tree, "git checkout .") == "", kind
        assert _shell(box, tree / "pm-bridge", "git checkout .") == "", kind
    held = h.new_repo(box / "held")  # control: the same command is refused where the tree holds a protected file
    (held / ".harness").mkdir()
    (held / ".harness" / "ledger.json").write_text("{}", encoding="utf-8")
    assert _shell(box, held, "git checkout .") == "deny"


def test_guard_refuses_removing_a_folder_with_a_ledger_repository_below_a_pm_bridge_folder():
    box = _box("guard_below")
    for name, beside in (("bare", None), ("beside_config", "config"), ("beside_state", "state")):
        holder = box / name
        repo = holder / "pm-bridge" / "repo"  # no .git: only the ledger can be the reason for the refusal
        (repo / ".harness").mkdir(parents=True)
        (repo / ".harness" / "ledger.json").write_text("{}", encoding="utf-8")
        if beside:
            (holder / "pm-bridge" / beside).mkdir()
        for folder in (holder, holder / "pm-bridge"):
            assert _shell(box, box, f'rm -rf "{folder.as_posix()}"') == "deny", (name, str(folder))


def test_guard_refuses_a_write_to_pm_bridge_files_behind_an_unresolved_variable():
    box = _box("guard_unresolved")
    for tail in ("pm-bridge/config/projects.json", "pm-bridge/state/messages.jsonl"):
        assert _shell(box, box, f'echo x >> "$PMX_UNSET/{tail}"') == "deny", tail
    # control: for the registry the checkout name decides. No such control for the log: `messages.jsonl` after an
    # unresolved variable is refused by its name alone.
    assert _shell(box, box, 'echo x >> "$PMX_UNSET/other/config/projects.json"') == ""


def _find_delete(box, folder):
    return _shell(box, box, f'find "{folder.as_posix()}" -name messages.jsonl -delete')


def test_guard_refuses_find_delete_of_a_real_pm_bridge_log():
    box = _box("guard_find")
    state = box / "holder" / "pm-bridge" / "state"
    state.mkdir(parents=True)
    (state / "messages.jsonl").write_text("{}\n", encoding="utf-8")
    for folder in (state.parent.parent, state.parent, state):
        assert _find_delete(box, folder) == "deny", str(folder)


def test_guard_allows_find_delete_where_there_is_no_pm_bridge_log():
    box = _box("guard_find_none")
    state = box / "holder" / "pm-bridge" / "state"
    state.mkdir(parents=True)
    (state / "other.jsonl").write_text("{}\n", encoding="utf-8")
    for folder in (state.parent.parent, state.parent, state):
        assert _find_delete(box, folder) == "", str(folder)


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
        raise h.Skip("machine config not installed on this machine")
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
