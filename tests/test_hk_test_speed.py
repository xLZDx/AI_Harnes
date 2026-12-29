"""HK-TEST-SPEED.2 / .3b: the shared test helpers. Plain Python, no pytest: `python -I tests/test_hk_test_speed.py [filter]`.

A: a repository copied from the template is what `git init` gives, and copies are independent.
C: a call inside the test process gives the exit code, stdout and stderr of a real process, and leaves no state behind.
D: a case over its time limit fails by name; a stuck case cannot silence the cases after it."""
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
import warnings
from pathlib import Path

_s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_s)
sys.modules["hv2"] = h
_s.loader.exec_module(h)

HOOKS = h.SRC / "harness" / "hooks"
# every hook script that a converted test file runs inside its own process
INSIDE_HOOKS = sorted({e["script"] for e in json.loads((HOOKS / "registry.json").read_text(encoding="utf-8"))["hooks"]})


# ================================================================================================ template repository
def _plain_repo(name):
    p = h.fresh(name)
    for args in (["init", "-q", "-b", "main"], ["config", "user.name", "t"], ["config", "user.email", "t@t"],
                 ["config", "core.autocrlf", "false"]):
        assert h.git(p, *args).rc == 0
    h.commit(p, "README.md", "hello\n", "init")
    return p


def _facts(repo):
    ask = (["config", "--local", "--list"], ["symbolic-ref", "HEAD"], ["status", "--porcelain"], ["show-ref", "--head"],
           ["log", "--format=%s|%an|%ae"], ["ls-files", "-s"])
    out = {a[0]: h.git(repo, *a) for a in ask}
    return {k: (r.rc, re.sub(r"\b[0-9a-f]{40}\b", "<SHA>", r.out)) for k, r in out.items()}


def test_copied_repository_equals_a_freshly_initialised_one():
    copy, plain = h.mk_repo("ts_copy"), _plain_repo("ts_plain")
    assert _facts(copy) == _facts(plain), (_facts(copy), _facts(plain))
    assert (copy / "README.md").read_bytes() == b"hello\n"
    assert h.git(copy, "fsck", "--full").rc == 0


def test_copied_repositories_are_independent():
    a, b = h.mk_repo("ts_ind_a"), h.mk_repo("ts_ind_b")
    first = h.head(b)
    h.commit(a, "only_a.py", "x = 1\n", "only a")
    h.git(a, "config", "user.name", "changed")
    c = h.mk_repo("ts_ind_c")
    for other in (b, c):
        assert h.head(other) == first and not (other / "only_a.py").exists()
        assert h.git(other, "config", "user.name").out.strip() == "t"


def test_repository_without_a_commit_has_no_head():
    p = h.mk_repo("ts_empty", with_commit=False)
    assert h.git(p, "rev-parse", "--verify", "HEAD").rc != 0
    assert h.git(p, "symbolic-ref", "HEAD").out.strip() == "refs/heads/main"


# ================================================================================================ inside == process
def _norm(text, *roots):
    for root in roots:
        r = str(root)
        for v in (r.replace("\\", "\\\\"), r.replace("\\", "/"), r, root.name):
            text = text.replace(v, "<ROOT>")
    text = re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d)?(\.\d+)?([+-]\d\d:\d\d|Z)?", "<TS>", text)
    return text


def _same(real, fake, roots_real, roots_fake, what):
    a = (real.rc, _norm(real.out, *roots_real), _norm(real.err, *roots_real))
    b = (fake.rc, _norm(fake.out, *roots_fake), _norm(fake.err, *roots_fake))
    assert a == b, f"{what}\nprocess: {a}\ninside : {b}"


def test_ledger_inside_gives_the_answers_of_a_ledger_process():
    real, fake = h.mk_repo("ts_led_p"), h.mk_repo("ts_led_i")
    steps = [("status",), ("next",), ("task-add", "--title", "x"), ("sprint-add", "--id", "S1", "--title", "Sprint one"),
             ("sprint-add", "--id", "S1", "--title", "again"), ("task-add", "--title", "first", "--risk", "local"),
             ("task-add", "--title", "second"), ("next",), ("start", "S1-T1"), ("start", "nope"),
             ("verify", "S1-T1", "--result", "pass", "--evidence", "e"), ("no-such-command",), ("start",), ("-h",),
             "commit", ("commit-hook",), ("status",), ("check-approval",),
             ("block", "S1-T2", "--class", "EXTERNAL", "--cause", "provider is unreachable today")]
    codes = set()
    for step in steps:
        if step == "commit":
            for repo in (real, fake):
                h.commit(repo, "a.py", "x = 1\n", "x", "Task: S1-T1",  # equal dates: the message names the commit id
                         env={"GIT_AUTHOR_DATE": "2026-12-01T10:00:00Z", "GIT_COMMITTER_DATE": "2026-12-01T10:00:00Z"})
            continue
        r, f = h.ledger(real, *step), h.ledger_in(fake, *step)
        _same(r, f, (real,), (fake,), step)
        codes.add(r.rc)
    assert {0, 1, 2} <= codes, codes  # success, refusal by sys.exit(text), usage error
    for tid in ("S1-T1", "S1-T2"):
        a, b = h.task(real, tid), h.task(fake, tid)
        assert (a["state"], len(a["commits"])) == (b["state"], len(b["commits"])), (tid, a, b)
    assert h.task(fake, "S1-T1")["state"] == "implemented"


def test_ledger_inside_reads_stdin_like_a_process():
    real, fake = h.mk_repo("ts_std_p"), h.mk_repo("ts_std_i")
    for repo, run in ((real, h.ledger), (fake, h.ledger_in)):
        h.setup_tasks(repo, 1, run=run)
    line = f"refs/heads/main {h.head(real)} refs/heads/main {'0' * 40}\n"
    r, f = h.ledger(real, "check-approval", inp=line), h.ledger_in(fake, "check-approval", inp=line.replace(h.head(real), h.head(fake)))
    assert r.rc != 0, r.all
    _same(r, f, (real,), (fake,), "check-approval with refs on stdin")


def test_route_and_uncaught_errors_inside_match_a_process():
    repo = h.mk_repo("ts_err")
    (repo / ".harness").mkdir()
    (repo / ".harness" / "ledger.json").write_text("{not json", encoding="utf-8")
    r, f = h.ledger(repo, "status"), h.ledger_in(repo, "status")
    assert r.rc == f.rc == 1 and r.out == f.out, (r.all, f.all)
    assert r.err.strip().splitlines()[-1] == f.err.strip().splitlines()[-1], (r.err, f.err)  # frames differ, the error not


def _hook_env(root):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("HARNESS_", "CLAUDE", "CODEX", "SESSION_", "PM_BRIDGE"))}
    home = root / "home"
    home.mkdir(exist_ok=True)
    env.update({"HOME": str(home), "USERPROFILE": str(home), "HARNESS_HOOK_STATE": str(root / "state"),
                "HARNESS_METRICS_DIR": str(root / "metrics"), "HARNESS_HOOK_CONFIG": str(root / "none.json"),
                "CLAUDE_HOOK_STATE_DIR": str(root / "dstate"), "CLAUDE_CONTROL_PLANE_HOME": str(root / "cp"),
                "PM_BRIDGE_STATE_DIR": str(root / "pm"), "SESSION_SUPERVISOR_DIR": str(root / "sup"),
                "CLAUDE_GPT_REVIEW_STATE": str(root / "gpt"), "CLAUDE_GPT_REVIEW_ROOTS": str(root),
                "CLAUDE_WORKTREE_POLICY_STATE": str(root / "wt"), "CLAUDE_REPEAT_WORK_STATE": str(root / "rw"),
                "CLAUDE_QUESTION_POLICY_STATE": str(root / "qp"), "PYTHONIOENCODING": "utf-8"})
    return env


def _payloads(repo):
    base = {"session_id": "sess-eq", "cwd": str(repo)}

    def tool(name, ti, event="PreToolUse", **more):
        return {**base, "hook_event_name": event, "tool_name": name, "tool_input": ti, **more}

    return [tool("Bash", {"command": "git status"}), tool("Bash", {"command": "git push --force origin main"}),
            tool("Bash", {"command": "git commit -m \"feat: x\""}), tool("Bash", {"command": "cat .env"}),
            tool("Agent", {"subagent_type": "general-purpose", "description": "x", "prompt": "y", "model": "opus"}),
            tool("Edit", {"file_path": str(repo / "a.py"), "old_string": "a", "new_string": "b"}),
            {**base, "hook_event_name": "Stop", "last_assistant_message": "Everything works now. Should I run it?"},
            {**base, "hook_event_name": "UserPromptSubmit", "prompt": "continue with the task"},
            tool("Bash", {"command": "ls"}, "PostToolUse", tool_response={"stdout": "token ghp_" + "Ab1" * 12, "stderr": ""}),
            tool("Bash", {"command": "ls"}, "PostToolUseFailure", error="failed: ghp_" + "Ab1" * 12),
            {**base, "hook_event_name": "SubagentStop", "agent_type": "code-reviewer", "agent_id": "a1",
             "last_assistant_message": "Fixed in src/none.py:12, all tests pass."},
            {**base, "hook_event_name": "PreCompact", "trigger": "auto"}]


def _hook_sides():
    base = h.fresh("ts_hooks")
    sides = {}
    for side in ("p", "i"):
        root = base / f"tsroot_{side}"
        root.mkdir()
        repo = h.new_repo(root / "repo")
        (repo / "core").mkdir()
        (repo / "core" / "DECISION_LOG.md").write_text("# log\n", encoding="utf-8")
        (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
        assert h.git(repo, "add", "a.py").rc == 0
        sides[side] = (root, repo, _hook_env(root))
    return sides


# Each script gets every payload of the events it is registered for, and one of an event it is not registered for.
REGISTRY = json.loads((HOOKS / "registry.json").read_text(encoding="utf-8"))["hooks"]
EVENTS = {s: {e["event"] for e in REGISTRY if e["script"] == s} for s in INSIDE_HOOKS}
FOREIGN = {s: next(n for n, e in ((6, "Stop"), (7, "UserPromptSubmit"), (0, "PreToolUse")) if e not in EVENTS[s] or n == 0)
           for s in INSIDE_HOOKS}


def _same_answers(script):
    sides, bad = _hook_sides(), []
    for client in ("claude", "codex"):
        for n, (p, i) in enumerate(zip(_payloads(sides["p"][1]), _payloads(sides["i"][1]))):
            if p["hook_event_name"] not in EVENTS[script] and n != FOREIGN[script]:
                continue
            flag = f"--harness-client={client}"
            root, repo, env = sides["p"]
            cp = subprocess.run([h.PY, "-s", str(HOOKS / script), flag], input=json.dumps(p), capture_output=True,
                                text=True, encoding="utf-8", errors="replace", env=env, cwd=str(root), timeout=90)
            iroot, _, ienv = sides["i"]
            fake = h.inside(HOOKS / script, [flag], iroot, ienv, json.dumps(i))
            try:
                _same(h.R(cp), fake, (root,), (iroot,), (script, client, n))
            except AssertionError as e:
                bad.append(str(e)[:900])
    assert not bad, f"{len(bad)} differences\n" + "\n".join(bad[:8])


for _script in INSIDE_HOOKS:  # one case per hook script, so they can run at the same time
    globals()[f"test_inside_equals_process_{_script[:-3]}"] = lambda s=_script: _same_answers(s)


def test_the_compared_payloads_reach_an_allow_a_decision_and_exit_2():
    root, repo, env = _hook_sides()["i"]
    seen = set()
    for script in ("plan_approval_gate.py", "agent_model_gate.py", "keep_going_gate.py"):
        for client in ("claude", "codex"):
            for p in _payloads(repo):
                r = h.inside(HOOKS / script, [f"--harness-client={client}"], root, env, json.dumps(p))
                seen.add((r.rc, bool(r.out.strip())))
    assert (0, False) in seen and (0, True) in seen and any(rc == 2 for rc, _ in seen), seen


PROBE = r"""
import os, sys, warnings
import probe_helper
probe_helper.SEEN.append(1)
print("seen", len(probe_helper.SEEN), "env", os.environ.get("TS_PROBE"), "cwd", os.path.basename(os.getcwd()))
print("globals", "LEAK" in globals(), "argv", sys.argv[1:])
LEAK = 1
os.environ["TS_PROBE"] = "dirty"
os.environ["TS_PROBE_NEW"] = "dirty"
os.chdir(os.path.dirname(os.getcwd()))
sys.path.append("ts-probe-path")
sys.argv.append("dirty")
warnings.simplefilter("error")
sys.setrecursionlimit(5000)
print("err", file=sys.stderr)
sys.exit(3)
"""


def test_state_is_reset_between_inside_calls_and_put_back_after():
    d = h.fresh("ts_probe")
    (d / "probe_helper.py").write_text("SEEN = []\n", encoding="utf-8")
    for name in ("claude_probe.py",):
        (d / name).write_text(PROBE, encoding="utf-8", newline="\n")
    (d / "work").mkdir()
    def project_modules(*more):
        folders = tuple(os.path.normcase(str(x)) + os.sep for x in (h.HOOKS, h.TOOLS, *more))
        return {n: id(m) for n, m in sys.modules.items()
                if os.path.normcase(str(getattr(m, "__file__", None) or "")).startswith(folders)}

    h._group_runner()  # the runner itself is loaded once and stays
    own_before = project_modules(d)
    before = (dict(os.environ), os.getcwd(), sys.path[:], sys.argv, warnings.filters[:], sys.getrecursionlimit(),
              set(sys.modules), sys.stdin, sys.stdout, sys.stderr, sys.modules["__main__"])
    env = {**os.environ, "TS_PROBE": "clean"}
    for args in ([], ["--harness-client=claude"]):  # the plain runner and run_hook_group's
        for _ in range(2):
            r = h.inside(d / "claude_probe.py", args, d / "work", env)
            assert (r.rc, r.err) == (3, "err\n"), r.all
            assert r.out == f"seen 1 env clean cwd work\nglobals False argv {args}\n", r.out
    after = (dict(os.environ), os.getcwd(), sys.path[:], sys.argv, warnings.filters[:], sys.getrecursionlimit(),
             set(sys.modules), sys.stdin, sys.stdout, sys.stderr, sys.modules["__main__"])
    names = ("environ", "cwd", "path", "argv", "warnings", "recursion", "modules", "stdin", "stdout", "stderr", "main")
    assert project_modules(d) == own_before, "modules of the hooks, the tools or the script's folder were left or replaced"
    for i, name in enumerate(names):
        if name != "modules":  # standard library modules may be imported for the first time
            assert before[i] == after[i], name


def test_ledger_inside_keeps_no_module_state_between_calls():
    a, b = h.mk_repo("ts_memo_a"), h.mk_repo("ts_memo_b")
    h.setup_tasks(a, 1, run=h.ledger_in)
    assert h.ledger_in(b, "status").out == "ledger empty\n"  # nothing of repository a is left in the tool's tables
    assert "Sprint one" in h.ledger_in(a, "status").out


# ================================================================================================ case time limit
CASES = r"""
import importlib.util, subprocess, sys, time
from pathlib import Path
_s = importlib.util.spec_from_file_location("hv2", sys.argv[1])
h = importlib.util.module_from_spec(_s); sys.modules["hv2"] = h; _s.loader.exec_module(h)

def test_stuck_child():
    subprocess.run([sys.executable, "-c",
        "import subprocess,sys,time; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']);"
        "open(sys.argv[1],'w').write(str(p.pid)); time.sleep(60)", sys.argv[2]], capture_output=True)

def test_quick():
    assert 1 + 1 == 2

def test_late_but_ends():
    time.sleep(3)

def test_stuck_loop():
    while True:
        pass

def test_after_one():
    raise AssertionError("must not run")

def test_after_two():
    raise AssertionError("must not run")

names = sys.argv[3].split(",")
sys.exit(h.run_all({n: globals()[n] for n in names}))
"""


def _cases(names, limit="2"):
    d = h.fresh("ts_limit")
    (d / "cases.py").write_text(CASES, encoding="utf-8", newline="\n")
    started = time.monotonic()
    cp = subprocess.run([h.PY, "-I", str(d / "cases.py"), str(Path(h.__file__)), str(d / "grandchild.pid"), ",".join(names)],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                        env={**os.environ, h.LIMIT_ENV: limit})
    return h.R(cp), time.monotonic() - started, d


def _alive(pid):
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, errors="replace").stdout
    return str(pid) in out.split()


def test_stuck_child_process_fails_by_name_its_tree_is_ended_and_the_next_case_runs():
    r, secs, d = _cases(["test_stuck_child", "test_quick"])
    assert r.rc == 1, r.all
    assert "FAIL test_stuck_child (time limit of 2 s)" in r.out.splitlines(), r.all
    assert "PASS test_quick" in r.out.splitlines() and "PASS test_stuck_child" not in r.out, r.all
    assert "NOT_RUN" not in r.out and "FAILED: 1 failing" in r.out, r.all
    assert secs < 30, secs
    if os.name == "nt":
        assert not _alive(int((d / "grandchild.pid").read_text())), "the grandchild of the stuck case survived"


def test_a_case_that_ends_late_is_a_failure():
    r, _, _ = _cases(["test_late_but_ends", "test_quick"])
    assert r.rc == 1, r.all
    lines = r.out.splitlines()
    assert lines.count("FAIL test_late_but_ends (time limit of 2 s)") == 1 and "PASS test_late_but_ends" not in lines, r.all
    assert "PASS test_quick" in lines and lines[-1] == "FAILED: 1 failing", r.all


def test_stuck_python_loop_ends_the_file_and_lists_every_remaining_case():
    r, secs, _ = _cases(["test_quick", "test_stuck_loop", "test_after_one", "test_after_two"])
    assert r.rc == 3, r.all
    lines = r.out.splitlines()
    assert lines[0] == "PASS test_quick" and "FAIL test_stuck_loop (time limit of 2 s)" in lines, r.all
    not_run = [x.split()[1] for x in lines if x.startswith("NOT_RUN ")]
    assert not_run == ["test_after_one", "test_after_two"], r.all
    assert "must not run" not in r.all and secs < 30, (secs, r.all)


def test_quick_cases_pass_unchanged():
    r, _, _ = _cases(["test_quick"], limit="30")
    assert (r.rc, r.out.splitlines()) == (0, ["PASS test_quick", "OK: 0 failing"]), r.all


def test_limit_is_600_s_by_default_per_case_by_attribute_and_only_lowered_by_environment():
    def plain():
        pass

    def long():
        pass
    long.time_limit = 900
    saved = os.environ.pop(h.LIMIT_ENV, None)
    try:
        assert (h.limit_of(plain), h.limit_of(long)) == (600.0, 900.0)
        os.environ[h.LIMIT_ENV] = "5"
        assert (h.limit_of(plain), h.limit_of(long)) == (5.0, 5.0)
        os.environ[h.LIMIT_ENV] = "1000"
        assert (h.limit_of(plain), h.limit_of(long)) == (600.0, 900.0)
    finally:
        os.environ.pop(h.LIMIT_ENV, None)
        if saved is not None:
            os.environ[h.LIMIT_ENV] = saved


PARALLEL_FILE = """
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("hv2", HV2)
h = importlib.util.module_from_spec(spec); sys.modules["hv2"] = h; spec.loader.exec_module(h)
def test_good(): pass
def test_other(): pass
def test_two_results(): print("FAIL test_two_results"); 
def test_says_pass_then_crashes(): print("PASS test_says_pass_then_crashes", flush=True); os._exit(7)
def test_silent_exit_0(): sys.stdout.flush(); os._exit(0)
def test_skip(): raise h.Skip("no gpu here")
def test_skip_then_crash(): print("SKIPPED test_skip_then_crash: x", flush=True); os._exit(7)
def test_skip_and_pass(): print("PASS test_skip_and_pass"); raise h.Skip("both")
if __name__ == "__main__":
    if BREAK == "start": h.PY = "Z:/no/python.exe"
    sys.exit(h.run_all({n: globals()[n] for n in NAMES}, workers=3))
"""


def _parallel(names, broken="", env=None):
    f = h.fresh("par") / "test_mini.py"
    text = PARALLEL_FILE.replace("HV2)", repr(str(Path(h.__file__))) + ")").replace("BREAK", repr(broken)).replace("NAMES", repr(names))
    f.write_text(text, encoding="utf-8")
    return h.run([h.PY, "-I", str(f)], f.parent, env)


def test_parallel_runner_passes_a_good_file():
    r = _parallel(["test_good", "test_other"])
    assert r.rc == 0 and "OK: 0 failing of 2 in" in r.out, r.all


def test_parallel_runner_fails_contradictory_lost_and_crashed_results_by_name():
    bad = ["test_two_results", "test_says_pass_then_crashes", "test_silent_exit_0"]
    r = _parallel(["test_good", *bad])
    assert r.rc == 1 and "FAILED: 3 failing of 4 in" in r.out and "PASS test_good" in r.out, r.all
    for name in bad:
        assert any(x.startswith(f"FAIL {name}") for x in r.out.splitlines()), (name, r.all)


def test_parallel_runner_fails_every_case_that_cannot_be_started():
    r = _parallel(["test_good", "test_other"], broken="start")
    assert r.rc == 1 and "FAILED: 2 failing of 2 in" in r.out, r.all
    assert "FAIL test_good (the runner: " in r.out and "FAIL test_other (the runner: " in r.out, r.all


def test_a_file_without_a_selected_case_is_a_failure():
    r = _parallel([])
    assert r.rc == 1 and "no case selected" in r.out and "OK: " not in r.out, r.all


def test_a_single_case_never_reads_like_the_whole_file():
    r = _parallel(["test_good", "test_two_results"], env={"HV2_CASE": "test_good"})
    assert r.rc == 0 and "SINGLE CASE test_good: passed" in r.out and "OK: " not in r.out, r.all


def test_a_skipped_case_is_counted_apart_and_the_file_exits_0():
    r = _parallel(["test_good", "test_skip"])
    assert r.rc == 0 and "SKIPPED test_skip: no gpu here" in r.out.splitlines(), r.all
    assert re.fullmatch(r"OK: 0 failing of 2 in \d+ s, 1 skipped", r.out.splitlines()[-1]), r.all


def test_a_skip_line_followed_by_a_crash_is_a_failure():
    r = _parallel(["test_good", "test_skip_then_crash"])
    last = r.out.splitlines()[-1]
    assert r.rc == 1 and last.startswith("FAILED: 1 failing of 2 in") and "skipped" not in last, r.all
    assert "FAIL test_skip_then_crash (exit code 7" in r.out, r.all


def test_skip_and_pass_from_one_case_is_a_failure():
    r = _parallel(["test_good", "test_skip_and_pass"])
    last = r.out.splitlines()[-1]
    assert r.rc == 1 and last.startswith("FAILED: 1 failing of 2 in") and "skipped" not in last, r.all
    assert "FAIL test_skip_and_pass (exit code 0" in r.out, r.all


def test_a_skipped_case_never_adds_to_the_passed_cases():
    r = _parallel(["test_good", "test_skip"])
    assert [x for x in r.out.splitlines() if x.startswith("PASS ")] == ["PASS test_good"], r.all


if __name__ == "__main__":
    pick = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit(h.run_all({n: f for n, f in list(globals().items()) if n.startswith("test_") and pick in n}, workers=16))
