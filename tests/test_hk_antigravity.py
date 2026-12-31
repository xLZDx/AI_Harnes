"""Functional tests for HK-AG-1 and HK-AG-2: the Antigravity adapter gives a subagent its role in the command gate and records its
start and end as evidence for the ledger. The adapter runs as its own process with the documented hook payload on stdin.
Run: python -I tests/test_hk_antigravity.py"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import hv2  # noqa: E402

SRC = HERE.parent
HOOKS = Path(os.environ.get("HK_AG_HOOKS") or SRC / "harness" / "hooks")  # override: run against an older adapter
PY = sys.executable
PARENT = "11111111-aaaa-4aaa-8aaa-000000000001"
OTHER = "22222222-bbbb-4bbb-8bbb-000000000002"
CHILD = "33333333-cccc-4ccc-8ccc-000000000003"
CHILD2 = "44444444-dddd-4ddd-8ddd-000000000004"
TESTERS = ("functional-test-reviewer", "tdd-guide", "e2e-runner")
NAMED = "node --test tests/a.test.mjs"
PYNAMED = "python tests/test_x.py"
_MODULES = {}


def load(name, path):
    if name not in _MODULES:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(Path(path).parent))
        spec.loader.exec_module(module)
        _MODULES[name] = module
    return _MODULES[name]


def stamp(when=None):
    """created_at of a log row: whole seconds, UTC."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if when is None else when))


def each(cases, fn):
    """Independent cases, each with its own World, at the same time; the first failure is raised."""
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(fn, cases))


def clean_env(d):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HARNESS_", "CLAUDE_")) and k != "CODEX_HOME"}
    env.update(HARNESS_HOOK_STATE=str(d / "state"), HARNESS_METRICS_DIR=str(d / "metrics"),
               HARNESS_HOOK_CONFIG=str(d / "no-config.json"), CLAUDE_CONTROL_PLANE_HOME=str(d / "home"),
               CODEX_HOME=str(d / "codex"), PYTHONIOENCODING="utf-8")
    return env


class World:
    """One git project, one private hook state and one Antigravity 'brain' folder with conversation logs."""

    def __init__(self, name, hooks=HOOKS):
        self.repo = hv2.mk_repo("ag-" + name)
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "a.test.mjs").write_text("// named test\n", encoding="utf-8")
        self.side = hv2.fresh("ag-side-" + name)  # outside the repo: state files must not look like product changes
        self.env = clean_env(self.side)
        self.adapter = hooks / "antigravity_adapter.py"

    def log_path(self, conv):
        return self.side / "brain" / conv / ".system_generated" / "logs" / "transcript.jsonl"

    def hook(self, event, payload):
        p = subprocess.run([PY, "-I", "-X", "utf8", str(self.adapter), event], input=json.dumps(payload),
                           capture_output=True, text=True, encoding="utf-8", env=self.env, timeout=60)
        assert p.returncode == 0, (event, p.returncode, p.stderr)
        self.err = p.stderr
        out = json.loads(p.stdout)  # always valid JSON
        assert isinstance(out, dict), p.stdout
        return out

    def base(self, event, conv):
        return {"hookEventName": event, "conversationId": conv, "cwd": str(self.repo),
                "workspacePaths": [str(self.repo)], "transcriptPath": str(self.log_path(conv))}

    def command(self, conv, line):
        payload = {**self.base("PreToolUse", conv),
                   "toolCall": {"id": "cmd-1", "name": "run_command", "args": {"CommandLine": line}}}
        return self.hook("PreToolUse", payload)["decision"]

    def call(self, event, parent, call_id, type_name, role, **extra):
        args = {"Prompt": "Run the named tests.", "Model": "policy"}
        if type_name is not None:
            args["TypeName"] = type_name
        if role is not None:
            args["Role"] = role
        return {**self.base(event, parent), "toolCall": {"id": call_id, "name": "invoke_subagent", "args": args},
                **extra}

    def spawn(self, child=CHILD, type_name="functional-test-reviewer", role="Tester", parent=PARENT, call_id="call-1"):
        assert self.hook("PreToolUse", self.call("PreToolUse", parent, call_id, type_name, role)) == {"decision": "allow"}
        self.post(child, type_name, role, parent, call_id)

    def post(self, child, type_name="functional-test-reviewer", role="Tester", parent=PARENT, call_id="call-1"):
        result = 'Created subagent:\n{\n  "conversationId":  "%s"\n}' % child
        self.hook("PostToolUse", self.call("PostToolUse", parent, call_id, type_name, role, toolResponse=result))

    def stop(self, conv=CHILD, reason="NO_TOOL_CALL", idle=True, error=""):
        payload = {**self.base("Stop", conv), "terminationReason": reason, "error": error}
        if idle is not None:
            payload["fullyIdle"] = idle
        return self.hook("Stop", payload)

    def runs(self):
        state = self.side / "state" / "agents" / "active.json"
        return json.loads(state.read_text(encoding="utf-8"))["agents"] if state.is_file() else []

    def accepted(self, role="functional-test-reviewer"):
        ledger = load("ledger_ag", SRC / "tools" / "ledger.py")
        return list(ledger._accepted_runs(self.runs(), role, os.path.normcase(str(self.repo.resolve()))))

    def write_log(self, rows, child=CHILD, raw="", when=None):
        path = self.log_path(child)
        path.parent.mkdir(parents=True, exist_ok=True)
        at = stamp(when)
        text = "".join(json.dumps({"created_at": at, **r}) + "\n" for r in rows)
        path.write_text(text + raw, encoding="utf-8", newline="\n")

    def child_log(self, child=CHILD, parent=PARENT, report=True, tail=None, raw="", work=(), when=None):
        rows = [{"type": "USER_INPUT", "status": "DONE", "content": "Run the named tests."}]
        rows += [{"type": "PLANNER_RESPONSE", "status": "DONE", "content": "", "tool_calls": [{"name": n}]}
                 for n in (*work, "send_message")]
        if report:
            rows.append({"type": "GENERIC", "status": "DONE", "content": f'Message sent to "{parent}".'})
        rows.append(tail or {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Report sent."})
        self.write_log(rows, child, raw, when)


# ---------- AC1: the role in the command gate ----------
def test_named_tests_are_for_tester_children_only():
    w = World("roles")
    assert w.command(PARENT, NAMED) == "deny", "main conversation"
    kids = [(t, "Tester", "allow") for t in TESTERS]
    kids += [("code-reviewer", "Reviewer", "deny"), ("self", "functional-test-reviewer", "deny"),
             (None, "functional-test-reviewer", "deny")]
    got = {}
    for i, (type_name, role, want) in enumerate(kids):
        child = f"5555555{i}-eeee-4eee-8eee-00000000000{i}"
        w.spawn(child, type_name, role, call_id=f"call-{i}")
        got[(type_name, role)] = (w.command(child, NAMED), want)
    wrong = {k: v for k, v in got.items() if v[0] != v[1]}
    assert not wrong, wrong
    assert w.command(PARENT, NAMED) == "deny", "children must not change the main conversation"


def test_prohibited_checks_stay_denied_for_a_tester_child():
    w = World("prohibited")
    w.spawn()
    assert w.command(CHILD, NAMED) == "allow"
    for line in ("npm test", "npm run lint", "npm run typecheck", "npx tsc --noEmit"):
        assert w.command(CHILD, line) == "deny", line


# ---------- AC2: starts ----------
def test_one_start_per_call_and_child_id_keeps_the_run_open():
    w = World("start")
    pre = w.call("PreToolUse", PARENT, "call-1", "functional-test-reviewer", "Tester")
    w.hook("PreToolUse", pre)
    w.hook("PreToolUse", pre)
    assert len(w.runs()) == 1, w.runs()
    w.post(CHILD)
    (run,) = w.runs()
    assert run.get("agent_id") == CHILD and not run.get("stop"), run
    assert run.get("type") == "functional-test-reviewer"
    assert w.accepted() == [], "a start is not evidence"


def test_repeated_post_tool_use_keeps_the_run_open():
    w = World("post-twice")
    w.spawn()
    w.post(CHILD)
    (run,) = w.runs()
    assert not run.get("stop"), ("a repeated PostToolUse ended the run", run.get("status"), run.get("confirmed"))
    w.stop()
    assert len(w.accepted()) == 1, w.runs()


def test_post_without_one_child_id_ends_the_run_without_evidence():
    two = '{"conversationId":  "%s"} {"conversationId":  "%s"}' % (CHILD, CHILD2)
    one = '{"conversationId":  "%s"}' % CHILD
    cases = {"error": {"error": "spawn failed", "toolResponse": one},
             "error-object": {"toolResponse": {"isError": True, "output": one}},
             "no-id": {"toolResponse": "Created subagent."},
             "two-ids": {"toolResponse": two}}
    def one(name):
        extra = cases[name]
        w = World(name)
        w.hook("PreToolUse", w.call("PreToolUse", PARENT, "call-1", "functional-test-reviewer", "Tester"))
        w.hook("PostToolUse", w.call("PostToolUse", PARENT, "call-1", "functional-test-reviewer", "Tester", **extra))
        if name in ("no-id", "two-ids"):
            assert "[agent]" in w.err and "no single subagent conversation" in w.err, (name, w.err)
        (run,) = w.runs()
        assert run.get("stop") and not run.get("agent_id"), (name, run)
        w.stop()
        assert w.accepted() == [], (name, w.runs())
    each(cases, one)


def test_parallel_children_and_parents_stay_separate_runs():
    w = World("parallel")
    w.spawn(CHILD, call_id="call-1")
    w.spawn(CHILD2, "e2e-runner", call_id="call-2")
    w.spawn("66666666-ffff-4fff-8fff-000000000006", parent=OTHER, call_id="call-1")  # same call id, other parent
    runs = w.runs()
    assert len(runs) == 3 and len({r["tool_use_id"] for r in runs}) == 3, runs
    assert not [r for r in runs if r.get("stop")]
    w.stop(CHILD2)
    assert [r["agent_id"] for r in w.runs() if r.get("stop")] == [CHILD2]
    assert [r["agent_id"] for r in w.accepted("e2e-runner")] == [CHILD2]
    assert w.accepted() == []


# ---------- AC3: the child's Stop ----------
def test_stop_of_a_finished_tester_is_accepted_once():
    w = World("stop")
    w.spawn()
    with ThreadPoolExecutor(2) as pool:  # two Stop events of one child at the same time
        assert list(pool.map(lambda _: w.stop(), range(2))) == [{}, {}]
    (run,) = w.accepted()
    assert (run["status"], run["confirmed"], run["snapshot_ok"], run["agent_id"]) == ("completed", True, True, CHILD)
    before = w.runs()
    assert w.stop() == {}
    assert w.stop(reason="ERROR", error="late") == {}
    assert w.runs() == before, "a later Stop changes nothing"
    assert w.command(CHILD, NAMED) == "allow", "the child keeps its role after its Stop"


def test_stop_that_is_not_a_clean_end_gives_no_evidence():
    cases = {"error": {"reason": "ERROR", "error": "boom"}, "error-text": {"error": "boom"},
             "canceled": {"reason": "USER_CANCELED"}, "not-idle": {"idle": False}, "idle-missing": {"idle": None},
             "idle-string": {"idle": "true"}, "unknown-conversation": {"conv": OTHER}}
    def one(name):
        w = World("bad-" + name)
        w.spawn()
        assert w.stop(**cases[name]) == {}, name
        assert w.accepted() == [], (name, w.runs())
    each(cases, one)


def test_role_text_alone_is_never_evidence():
    for name, type_name in (("self", "self"), ("none", None)):
        w = World("role-" + name)
        w.spawn(CHILD, type_name, "functional-test-reviewer")
        w.stop()
        (run,) = w.runs()
        assert run.get("stop"), run
        assert w.accepted() == [], run


def test_malformed_input_answers_json_and_exit_0():
    w = World("malformed")
    for text in ("", "not json", "[]", "null", '{"hookEventName": "Stop", "fullyIdle": true}'):
        for event in ("Stop", "PostToolUse", "PreToolUse"):
            p = subprocess.run([PY, "-I", "-X", "utf8", str(w.adapter), event], input=text, capture_output=True,
                               text=True, encoding="utf-8", env=w.env, timeout=60)
            assert p.returncode == 0, (event, text, p.stderr)
            out = json.loads(p.stdout)
            assert out.get("decision") == "deny" if event == "PreToolUse" else out == {}, (event, text, out)
    assert w.runs() == []


# ---------- AC4: the Stop event was missed ----------
def test_missed_stop_is_closed_by_the_parents_next_command():
    w = World("missed")
    w.spawn()
    w.child_log()
    assert w.accepted() == []
    assert w.command(PARENT, "git status") == "allow"
    (run,) = w.accepted()
    assert (run["status"], run["snapshot_ok"], run["agent_id"]) == ("completed", True, CHILD)
    before = w.runs()
    w.command(PARENT, "git status")
    w.stop()
    assert w.runs() == before


def test_missed_stop_needs_a_final_answer_and_a_report_to_this_parent():
    working = {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "", "tool_calls": [{"name": "run_command"}]}
    cases = {"last-has-tool-calls": {"tail": working},
             "last-not-done": {"tail": {"type": "PLANNER_RESPONSE", "status": "RUNNING", "content": "..."}},
             "last-not-planner": {"tail": {"type": "GENERIC", "status": "DONE", "content": "output"}},
             "no-report": {"report": False},
             "report-to-other": {"parent": OTHER},
             "half-written": {"raw": '{"type": "PLANNER_RESPONSE", "status": "DO'},
             "missing": None}
    def one(name):
        kw = cases[name]
        w = World("open-" + name)
        w.spawn()
        if kw is not None:
            w.child_log(**kw)
        assert w.command(PARENT, "git status") == "allow", name
        (run,) = w.runs()
        assert not run.get("stop"), (name, run)
        assert w.accepted() == [], name
    each(cases, one)


def test_a_product_change_during_the_run_is_not_accepted():
    for how in ("stop", "missed-stop"):
        w = World("change-" + how)
        w.spawn()
        (w.repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        if how == "stop":
            w.stop()
        else:
            w.child_log()
            w.command(PARENT, "git status")
        (run,) = w.runs()
        assert run.get("stop") and run.get("product_changed_during_run") is True, (how, run)
        assert w.accepted() == [], how


def test_missed_stop_waits_for_background_tasks_and_for_the_report_of_the_last_turn():
    task = f"{CHILD}/task-1"
    line = f"Tool is running as a background task with task id: {task}"
    ask = {"type": "USER_INPUT", "status": "DONE", "content": "Run."}
    started = {"type": "GENERIC", "status": "DONE", "content": f"Command sent.\n{line}\nWait for it."}
    quoted = {"type": "GENERIC", "status": "DONE", "content": f'12: note = "{line}"'}
    ended = {"type": "SYSTEM_MESSAGE", "status": "DONE", "content": f'Task id "{task}" finished with result: ok'}
    other = {**ended, "content": f'Task id "{CHILD}/task-2" finished with result: ok'}
    sent = {"type": "GENERIC", "status": "DONE", "content": f'Message sent to "{PARENT}".'}
    final = {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Done."}
    cases = {"task-finished": ([ask, started, ended, sent, final], True),
             "task-only-quoted": ([ask, quoted, sent, final], True),
             "task-running": ([ask, started, sent, final], False),
             "other-task-finished": ([ask, started, other, sent, final], False),
             "report-before-system-message": ([ask, sent, ended, final], False),
             "report-before-new-input": ([ask, sent, ask, final], False),
             "no-input-row": ([sent, final], False)}

    def one(name):
        rows, closed = cases[name]
        w = World("bg-" + name)
        w.spawn()
        w.write_log(rows)
        w.command(PARENT, "git status")
        assert len(w.accepted()) == int(closed), (name, w.runs())
    each(cases, one)


def test_only_log_rows_since_the_second_of_the_start_count():
    """Boundary of created_at: the second of the start counts, the second before it does not."""
    w = World("since")
    w.spawn()
    (run,) = w.runs()
    w.child_log(when=int(run["start"]) - 1)
    w.command(PARENT, "git status")
    assert w.accepted() == [], ("an older report closed the run", w.runs())
    w.child_log(when=int(run["start"]))
    w.command(PARENT, "git status")
    assert len(w.accepted()) == 1, w.runs()


def test_missed_stop_closes_one_child_per_allowed_command_only():
    w = World("one-per-command")
    w.spawn(CHILD, call_id="call-1")
    w.spawn(CHILD2, call_id="call-2")
    w.child_log(CHILD)
    w.child_log(CHILD2)
    assert w.command(PARENT, "npm test") == "deny"
    assert w.accepted() == [], "a refused command must not run the check"
    w.command(PARENT, "git status")
    assert len(w.accepted()) == 1, w.runs()
    w.command(PARENT, "git status")
    assert sorted(r["agent_id"] for r in w.accepted()) == [CHILD, CHILD2], w.runs()


def test_the_end_is_measured_where_the_start_was():
    def one(how):
        for changed in (False, True):
            w = World(f"dir-{how}-{changed}")
            w.spawn()
            elsewhere = str(hv2.mk_repo("ag-elsewhere"))
            if changed:
                (w.repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            moved = {"cwd": elsewhere, "workspacePaths": [elsewhere]}
            if how == "stop":
                w.hook("Stop", {**w.base("Stop", CHILD), **moved, "terminationReason": "NO_TOOL_CALL",
                                "fullyIdle": True, "error": ""})
            else:
                w.child_log()
                w.hook("PreToolUse", {**w.base("PreToolUse", PARENT), **moved, "toolCall": {
                    "id": "cmd-2", "name": "run_command", "args": {"CommandLine": "git status"}}})
            (run,) = w.runs()
            assert run.get("stop"), (how, run)
            assert len(w.accepted()) == int(not changed), (how, changed, run)
    each(("stop", "parent"), one)


def test_a_repeated_post_tool_use_after_the_end_changes_nothing():
    w = World("post-after-stop")
    w.spawn()
    w.stop()
    before = w.runs()
    w.post(CHILD)
    assert w.runs() == before and len(w.accepted()) == 1, w.runs()


# ---------- AC5: a message to a finished child ----------
def send(w, conv, recipient, call_id="msg-1"):
    payload = {**w.base("PreToolUse", conv), "toolCall": {"id": call_id, "name": "send_message",
                                                          "args": {"Recipient": recipient, "Message": "Run again."}}}
    assert w.hook("PreToolUse", payload) == {"decision": "allow"}, "send_message is always allowed"


def resumed(name, recipient=CHILD):
    """A first run ended by its Stop, its report in the log from before the message, then one new run."""
    w = World(name)
    w.spawn()
    w.child_log(work=("run_command",))
    w.stop()
    assert len(w.accepted()) == 1, ("a first run needs no log work for Stop", w.runs())
    time.sleep(1.1)  # the log keeps whole seconds: the old report must be older than the new start
    send(w, PARENT, recipient)
    return w


def new_turn(w, *work):
    """The message arrived in the child's log, it used these tools, reported and answered."""
    old = w.log_path(CHILD).read_text(encoding="utf-8")
    w.child_log(work=work)
    w.log_path(CHILD).write_text(old + w.log_path(CHILD).read_text(encoding="utf-8"), encoding="utf-8", newline="\n")


def test_a_message_to_a_finished_child_starts_one_new_run():
    w = resumed("resume", recipient=f'"{CHILD}"')  # quotes around the recipient are accepted
    send(w, PARENT, CHILD)
    runs = w.runs()
    assert len(runs) == 2 and len([r for r in runs if not r.get("stop")]) == 1, runs
    w.command(PARENT, "git status")
    assert w.runs()[-1].get("stop") is None and len(w.accepted()) == 1, ("old report closed the new run", w.runs())


def test_a_resumed_run_counts_only_with_new_work():
    talk = ("update_steps", "manage_subagents")  # child_log adds send_message itself
    cases = [(how, work, ok) for how in ("stop", "log") for work, ok in (("run_command", True), ("talk", False))]
    cases += [("stop", "unreadable", False), ("stop", "missing", False), ("stop", "old-work-only", False)]

    def one(case):
        how, work, ok = case
        w = resumed(f"work-{how}-{work}")
        if work == "unreadable":
            w.log_path(CHILD).write_text("not json\n", encoding="utf-8")
        elif work == "missing":
            w.log_path(CHILD).unlink()
        elif work != "old-work-only":
            new_turn(w, *(talk if work == "talk" else (work,)))
        if how == "stop":
            w.stop()
        else:
            w.command(PARENT, "git status")
        run = w.runs()[-1]
        assert len(w.runs()) == 2 and run.get("stop"), (case, w.runs())
        assert len(w.accepted()) == 1 + int(ok), (case, run)
        if not ok:
            assert run.get("status") == "unconfirmed" and "not evidence" in w.err, (case, run, w.err)
    each(cases, one)


def test_other_messages_start_nothing():
    w = World("no-resume")
    w.spawn()
    before = w.runs()
    send(w, PARENT, CHILD)  # still running
    assert w.runs() == before
    w.stop()
    before = w.runs()
    send(w, PARENT, CHILD2)  # unknown recipient
    send(w, OTHER, CHILD)  # not its parent
    assert w.runs() == before, w.runs()


# ---------- AC6: state that cannot be read ----------
def test_unreadable_state_refuses_test_commands_only():
    def one(name):
        w = World("state-" + name)
        (w.repo / "tests" / "test_x.py").write_text("print(1)\n", encoding="utf-8")
        w.spawn()
        assert w.command(CHILD, NAMED) == "allow"
        assert w.command(PARENT, PYNAMED) == "allow", "baseline: the main conversation may diagnose with one script"
        folder = w.side / "state" / "agents"
        if name == "active":
            (folder / "active.json").write_text("{broken", encoding="utf-8")
            asked = (CHILD, PARENT)
        else:
            (folder / "history.jsonl").write_text("not json\n", encoding="utf-8")
            asked = (PARENT, OTHER)  # conversations that are not in the live state
        for conv in asked:
            for line in (NAMED, PYNAMED):
                assert w.command(conv, line) == "deny", (name, conv, line)
                assert "[agent]" in w.err, (name, conv, line, w.err)
            assert w.command(conv, "git status") == "allow", (name, conv)
        send(w, PARENT, CHILD)
    each(("active", "history"), one)


# ---------- AC8: the model rule in the built Antigravity rule file ----------
def test_built_rule_names_helium_as_the_one_model():
    build = load("build_ag", SRC / "tools" / "build.py")
    target = hv2.fresh("ag-rule")
    build.emit_antigravity(target, (SRC / "harness" / "rules" / "CORE.md").read_text(encoding="utf-8"), PY)
    raw = (target / ".agents" / "rules" / "harness.md").read_bytes()
    assert len(raw) <= 24000, len(raw)
    text = " ".join(raw.decode("utf-8").split())
    assert "Antigravity uses one model for everything" in text
    assert "Helium at medium effort" in text
    assert "step down to Hydrogen at medium effort" in text
    assert "step up to Neon at low effort" in text
    assert "chooses models for its own agents" not in text


# ---------- AC5 (build): the registration and the shipped module set ----------
def test_registered_stop_handler_is_flat_owned_and_runs_from_the_shipped_modules():
    build = load("build_ag", SRC / "tools" / "build.py")
    runtime = hv2.fresh("ag-runtime")
    for module in build.ANTIGRAVITY_MODULES:
        shutil.copy2(HOOKS / module, runtime / module)
    group = build.antigravity_hook_group(runtime, PY)
    (stop,) = group["Stop"]
    assert stop["type"] == "command" and "hooks" not in stop and "matcher" not in stop, stop
    assert stop["command"].rstrip().endswith("Stop"), stop
    assert "^send_message$" in [g.get("matcher") for g in group["PreToolUse"]], group["PreToolUse"]
    assert build._antigravity_group_owned(group, [runtime])
    foreign = {**group, "Stop": [{**stop, "command": stop["command"].replace("antigravity_adapter", "x/../../other")}]}
    assert not build._antigravity_group_owned(foreign, [runtime])

    w = World("shipped", hooks=runtime)
    w.spawn()
    assert w.command(CHILD, NAMED) == "allow"
    p = subprocess.run(stop["command"], shell=True, capture_output=True, text=True, encoding="utf-8", env=w.env,
                       input=json.dumps({**w.base("Stop", CHILD), "terminationReason": "NO_TOOL_CALL",
                                         "fullyIdle": True, "error": ""}), timeout=60)
    assert p.returncode == 0 and json.loads(p.stdout) == {}, p.stderr
    assert len(w.accepted()) == 1, (w.runs(), p.stderr)


if __name__ == "__main__":
    sys.exit(hv2.run_all(globals(), workers=6))
