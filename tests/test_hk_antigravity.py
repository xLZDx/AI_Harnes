"""Functional tests for HK-AG-1 and HK-AG-2: the Antigravity adapter gives a subagent its role in the command gate and records its
start and end as evidence for the ledger. The adapter runs as its own process with the documented hook payload on stdin.
Run: python -I tests/test_hk_antigravity.py"""
import importlib.util
import json
import os
import re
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


def sent_text(to, header="Created At: 2026-12-31T10:00:00Z\nCompleted At: 2026-12-31T10:00:00Z\n"):
    """The client's own result row of a delivered send_message."""
    return f'{header}Message sent to "{to}".'


def planner(*calls, content=""):
    return {"type": "PLANNER_RESPONSE", "status": "DONE", "content": content,
            "tool_calls": [c if isinstance(c, dict) else {"name": c, "args": {}} for c in calls]}


def send_call(to):
    return {"name": "send_message", "args": {"Recipient": to, "Message": "Report."}}


def generic(content, status="DONE"):
    return {"type": "GENERIC", "status": status, "content": content}


def task_end(task, sender=None):
    return (f"[Message] timestamp=2026-12-31T10:00:00Z sender={sender or task} priority=MESSAGE_PRIORITY_LOW "
            f'content=Task id "{task}" finished with result: ok')


def system(content):
    return {"type": "SYSTEM_MESSAGE", "status": "DONE", "content": content}


ASK = {"type": "USER_INPUT", "status": "DONE", "content": "Run the named tests."}
FINAL = {"type": "PLANNER_RESPONSE", "status": "DONE", "content": "Report sent."}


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
        self.options = []  # --workspace-root <root> --rules-file <file>, as the registered hook passes them

    def log_path(self, conv):
        return self.side / "brain" / conv / ".system_generated" / "logs" / "transcript.jsonl"

    def hook(self, event, payload):
        p = subprocess.run([PY, "-I", "-X", "utf8", str(self.adapter), event, *self.options],
                           input=json.dumps(payload),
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

    def write_log(self, rows, child=CHILD, raw="", first=0):
        path = self.log_path(child)
        path.parent.mkdir(parents=True, exist_ok=True)
        # created_at is in the real log; the adapter must not rely on it (step_index is the position)
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        text = "".join(json.dumps({"step_index": first + i, "created_at": at, **r}) + "\n" for i, r in enumerate(rows))
        path.write_text(text + raw, encoding="utf-8", newline="\n")

    def append_log(self, rows, child=CHILD):
        old = self.log_path(child).read_text(encoding="utf-8")
        last = max(json.loads(x)["step_index"] for x in old.splitlines())
        self.write_log(rows, child, first=last + 1)
        new = self.log_path(child).read_text(encoding="utf-8")
        self.log_path(child).write_text(old + new, encoding="utf-8", newline="\n")

    def child_log(self, child=CHILD, parent=PARENT, report=True, tail=None, raw="", work=()):
        rows = [ASK, *[planner(n) for n in work], planner(send_call(parent))]
        if report:
            rows.append(generic(sent_text(parent)))
        rows.append(tail or FINAL)
        self.write_log(rows, child, raw)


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


def closes(cases, prefix):
    """Each case: log rows of a first run and whether the parent's next command may confirm it."""
    def one(name):
        rows, closed = cases[name]
        w = World(f"{prefix}-{name}")
        w.spawn()
        w.write_log(rows)
        assert w.command(PARENT, "git status") == "allow", name
        assert len(w.accepted()) == int(closed), (name, w.runs(), w.err)
        assert bool(w.runs()[0].get("stop")) is closed, (name, w.runs())
        if name in ("task-running", "other-task-finished", "quoted-line"):
            assert "[agent]" in w.err and "no recorded end" in w.err, (name, w.err)
        if closed:
            assert "no recorded end" not in w.err, (name, w.err)
    each(cases, one)


def report(to=PARENT, result=None):
    return [planner(send_call(to)), generic(sent_text(PARENT) if result is None else result)]


def test_missed_stop_waits_for_background_tasks_and_for_the_report_of_the_last_turn():
    task, task2 = f"{CHILD}/task-1", f"{CHILD}/task-2"
    line = f"Tool is running as a background task with task id: {task}"
    started = generic(f"Command sent.\n{line}\nWait for it.")
    quoted = generic(f'12: note = "{line}"')
    ended = system(task_end(task))
    words = f'Task id "{task}" finished with result: ok'
    closes({"task-finished": ([ASK, started, ended, *report(), FINAL], True),
            "task-only-quoted": ([ASK, quoted, *report(), FINAL], True),
            "task-running": ([ASK, started, *report(), FINAL], False),
            "other-task-finished": ([ASK, started, system(task_end(task2)), *report(), FINAL], False),
            "task-canceled": ([ASK, started, system(task_end(task).split(" finished")[0] + " was canceled"),
                               *report(), FINAL], True),
            "bare-canceled-words": ([ASK, started, system(f'Task id "{task}" was canceled'), *report(), FINAL], False),
            "canceled-from-another-sender": ([ASK, started, system(
                task_end(task, sender=OTHER).split(" finished")[0] + " was canceled"), *report(), FINAL], False),
            "bare-words": ([ASK, started, system(words), *report(), FINAL], False),
            "words-from-another-sender": ([ASK, started, system(task_end(task, sender=OTHER)), *report(), FINAL], False),
            "words-from-another-task": ([ASK, started, system(task_end(task, sender=task2)), *report(), FINAL], False),
            "end-in-command-output": ([ASK, started, generic(task_end(task)), *report(), FINAL], False),
            "report-before-system-message": ([ASK, *report(), ended, FINAL], False),
            "report-before-new-input": ([ASK, *report(), ASK, FINAL], False),
            "no-input-row": ([*report(), FINAL], False)}, "bg")


def test_a_whole_task_end_line_quoted_by_another_sender_does_not_end_the_task():
    task = f"{CHILD}/task-1"
    started = generic(f"Tool is running as a background task with task id: {task}")
    quote = (f"[Message] timestamp=2026-12-31T10:00:00Z sender={OTHER} priority=MESSAGE_PRIORITY_HIGH "
             f"content=Your log had this line: {task_end(task)}")
    closes({"quoted-line": ([ASK, started, system(quote), *report(), FINAL], False)}, "quote")


def test_the_report_counts_only_as_the_result_of_a_send_message_to_the_parent():
    once = 'Created At: 2026-12-31T10:00:00Z\nMessage sent to "%s".' % PARENT
    head = "Created At: 2026-12-31T10:00:00Z\nCompleted At: 2026-12-31T10:00:01Z\n"
    sentence = sent_text(PARENT)
    run = planner("run_command")
    closes({"plain": ([ASK, *report(), FINAL], True),
            "quoted-recipient": ([ASK, *report(to=f'"{PARENT}"'), FINAL], True),
            "header-once": ([ASK, *report(result=once), FINAL], True),
            "header-repeated": ([ASK, *report(result=sent_text(PARENT, head + head)), FINAL], True),
            "command-output-only": ([ASK, run, generic(sentence), FINAL], False),
            "command-after-send": ([ASK, planner(send_call(PARENT)), run, generic(sentence), FINAL], False),
            "send-to-other-then-command": ([ASK, *report(to=OTHER, result=sent_text(OTHER)), run,
                                            generic(sentence), FINAL], False),
            "send-to-other": ([ASK, *report(to=OTHER, result=sent_text(OTHER)), FINAL], False),
            "send-to-other-result-names-parent": ([ASK, *report(to=OTHER), FINAL], False),
            "send-to-parent-result-names-other": ([ASK, *report(result=sent_text(OTHER)), FINAL], False),
            "no-header": ([ASK, *report(result=f'Message sent to "{PARENT}".'), FINAL], False),
            "text-before": ([ASK, *report(result=head + "output:\n" + f'Message sent to "{PARENT}".'), FINAL], False),
            "text-after": ([ASK, *report(result=sentence + "\nbut it failed"), FINAL], False),
            "not-done": ([ASK, planner(send_call(PARENT)), generic(sentence, "ERROR"), FINAL], False)}, "report")


def test_rows_are_placed_by_step_index_not_by_their_time():
    w = World("no-clock")
    w.spawn()
    old = {"created_at": "2001-01-01T00:00:00Z"}
    w.write_log([{**r, **old} for r in (ASK, *report(), FINAL)])
    w.command(PARENT, "git status")
    assert len(w.accepted()) == 1, ("a first run counts all its rows, whatever their time", w.runs(), w.err)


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


def first_run(name, hooks=HOOKS):
    """A first run ended by its Stop, its complete report in the log."""
    w = World(name, hooks=hooks)
    w.spawn()
    w.child_log(work=("run_command",))
    w.stop()
    assert len(w.accepted()) == 1, ("a first run needs no log work for Stop", w.runs())
    return w


def resumed(name, recipient=CHILD, hooks=HOOKS):
    """first_run, then at once (same second) a message from the parent."""
    w = first_run(name, hooks)
    send(w, PARENT, recipient)
    return w


def turn(*work):
    """The message arrived in the child's log, it used these tools, reported and answered."""
    return [system("Run again."), *[planner(n) for n in work], *report(), FINAL]


def new_turn(w, *work):
    w.append_log(turn(*work))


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


def test_a_resume_right_after_the_end_is_not_confirmed_by_the_old_log():
    w = resumed("same-second")
    for _ in range(2):
        assert w.command(PARENT, "git status") == "allow"
    assert len(w.runs()) == 2 and not w.runs()[-1].get("stop"), ("the old report closed the new run", w.runs())
    assert len(w.accepted()) == 1, w.runs()
    w.stop()
    run = w.runs()[-1]
    assert run.get("stop") and run.get("status") == "unconfirmed" and len(w.accepted()) == 1, (run, w.err)


def test_rows_between_the_resume_and_the_message_do_not_count():
    """The tail of the old turn may be written after the resume: only rows from the incoming message count."""
    tail = [planner("run_command"), *report(), FINAL]
    for how in ("stop", "log"):
        w = resumed(f"tail-{how}")
        w.append_log(tail)
        w.command(PARENT, "git status")
        assert not w.runs()[-1].get("stop"), ("closed before the message arrived", how, w.runs())
        w.append_log(turn())  # the message arrives; the child only talks
        if how == "stop":
            w.stop()
        else:
            w.command(PARENT, "git status")
        run = w.runs()[-1]
        assert run.get("stop") and run.get("status") == "unconfirmed" and len(w.accepted()) == 1, (how, run, w.err)


def test_a_log_not_read_at_the_resume_can_never_confirm_that_run():
    def one(case):
        how, broken = case
        w = first_run(f"noread-{how}-{broken}")
        good = w.log_path(CHILD).read_text(encoding="utf-8")
        if broken == "missing":
            w.log_path(CHILD).unlink()
        else:
            w.log_path(CHILD).write_text(good + "{half", encoding="utf-8", newline="\n")
        send(w, PARENT, CHILD)
        assert "cannot be confirmed" in w.err, (case, w.err)
        w.log_path(CHILD).write_text(good, encoding="utf-8", newline="\n")
        new_turn(w, "run_command")  # readable again, with real new work
        if how == "stop":
            w.stop()
        else:
            w.command(PARENT, "git status")
        assert len(w.runs()) == 2 and len(w.accepted()) == 1, (case, w.runs(), w.err)
    each([(h, b) for h in ("stop", "log") for b in ("missing", "half-written")], one)


def test_a_second_message_replaces_only_a_run_whose_message_never_came():
    w = resumed("twice")
    waiting = w.runs()
    send(w, PARENT, CHILD)  # the same call id again
    assert w.runs() == waiting, w.runs()
    send(w, PARENT, CHILD, call_id="msg-2")
    runs = w.runs()
    assert len(runs) == 3, runs
    assert runs[1].get("stop") and runs[1].get("status") == "failed", runs[1]
    assert not runs[2].get("stop") and len(w.accepted()) == 1, runs[2]
    w.append_log([system("Run again.")])  # the message arrived: a further one changes nothing
    before = w.runs()
    send(w, PARENT, CHILD, call_id="msg-3")
    assert w.runs() == before, w.runs()
    w.append_log([planner("run_command"), *report(), FINAL])
    w.stop()
    assert len(w.runs()) == 3 and len(w.accepted()) == 2, (w.runs(), w.err)


def test_the_next_message_replaces_a_run_whose_log_was_not_read_at_the_resume():
    def one(broken):
        w = first_run(f"replace-{broken}")
        good = w.log_path(CHILD).read_text(encoding="utf-8")
        if broken == "missing":
            w.log_path(CHILD).unlink()
        else:
            w.log_path(CHILD).write_text(good + "{half", encoding="utf-8", newline="\n")
        send(w, PARENT, CHILD)
        w.log_path(CHILD).write_text(good, encoding="utf-8", newline="\n")
        before = w.runs()
        send(w, PARENT, CHILD)  # the same call id again
        assert w.runs() == before, (broken, w.runs())
        send(w, PARENT, CHILD, call_id="msg-2")
        runs = w.runs()
        assert len(runs) == 3, (broken, runs, w.err)
        assert runs[1].get("stop") and runs[1].get("status") == "failed", (broken, runs[1])
        assert not runs[2].get("stop") and len(w.accepted()) == 1, (broken, runs[2])
        new_turn(w, "run_command")
        w.stop()
        assert len(w.accepted()) == 2, (broken, w.runs(), w.err)
        assert w.accepted()[-1]["tool_use_id"] == runs[2]["tool_use_id"], (broken, w.runs())
    each(("missing", "half-written"), one)


def test_a_child_with_an_open_subagent_of_its_own_is_not_ended_by_the_log_check():
    w = World("grandchild")
    w.spawn()
    w.spawn(CHILD2, "e2e-runner", parent=CHILD, call_id="call-2")
    w.child_log()
    for _ in range(2):
        assert w.command(PARENT, "git status") == "allow"
    assert not [r for r in w.runs() if r.get("stop")], w.runs()
    w.stop(CHILD2)
    w.command(PARENT, "git status")
    assert [r["agent_id"] for r in w.accepted()] == [CHILD], (w.runs(), w.err)


def test_an_unrecognised_delivery_row_leaves_the_run_open_and_says_so():
    def one(case):
        name, rows, said = case
        w = World("delivery-" + name)
        w.spawn()
        w.write_log(rows)
        assert w.command(PARENT, "git status") == "allow"
        assert not w.runs()[0].get("stop"), (name, w.runs())
        assert ("was not recognised" in w.err and "[agent]" in w.err) is said, (name, w.err)
    each([("other-form", [ASK, *report(result=f"Delivered your message to {PARENT}."), FINAL], True),
          ("no-header", [ASK, *report(result=f'Message sent to "{PARENT}".'), FINAL], True),
          ("sent-to-other", [ASK, *report(to=OTHER, result="Delivered."), FINAL], False)], one)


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


# ---------- a report sent together with another tool ----------
def test_a_report_sent_together_with_another_tool_leaves_the_run_open():
    """The log does not say which call a result belongs to: the one delivery row may be the other tool's output."""
    send_, ok = send_call(PARENT), generic(sent_text(PARENT))
    failed = generic("Error: the message was not delivered.", "ERROR")

    def one(case):
        name, calls, results, closed = case
        w = World("mixed-" + name)
        w.spawn()
        w.write_log([ASK, planner(*calls), *results, FINAL])
        assert w.command(PARENT, "git status") == "allow", name
        assert bool(w.runs()[0].get("stop")) is closed, (name, w.runs(), w.err)
        assert len(w.accepted()) == int(closed), (name, w.runs(), w.err)
        said = "[agent]" in w.err and "was not recognised" in w.err
        assert said is (not closed and name != "mixed-to-other"), (name, w.err)
    each([("command", (send_, "run_command"), [ok], False),
          ("command-first", ("run_command", send_), [ok], False),
          ("send-failed", (send_, "run_command"), [failed, ok], False),
          ("send-failed-command-first", ("run_command", send_), [ok, failed], False),
          ("other-tool", (send_, "view_file"), [ok], False),
          ("talk-and-command", (send_, "update_steps", "run_command"), [ok], False),
          ("mixed-to-other", (send_call(OTHER), "run_command"), [generic(sent_text(OTHER))], False),
          ("with-update-steps", (send_, "update_steps"), [ok], True),  # controls: talk tools only
          ("with-manage-subagents", ("manage_subagents", send_), [ok], True)], one)


# ---------- runs that were moved to the archive ----------
def archive(w):
    """Move every finished run from active.json to history.jsonl with the product's own eviction (cap of one, a filler
    last); returns the archived rows."""
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import agent_visibility as v; v.CAP = 1; "
            "assert v.mutate(lambda d: d['agents'].append({'type': 'filler', 'start': 0, 'stop': 1}))")
    p = subprocess.run([PY, "-I", "-c", code, str(w.adapter.parent)], env=w.env, capture_output=True, text=True,
                       timeout=60)
    assert p.returncode == 0, p.stderr
    assert [r["type"] for r in w.runs()] == ["filler"], w.runs()
    path = w.side / "state" / "agents" / "history.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def newest_entry(w, child=CHILD):
    code = ("import json, sys; sys.path.insert(0, sys.argv[1]); import agent_visibility as v; "
            "print(json.dumps(v.child_entry(sys.argv[2])))")
    p = subprocess.run([PY, "-I", "-c", code, str(w.adapter.parent), child], env=w.env, capture_output=True,
                       text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout)


def test_the_newest_archived_run_of_a_child_is_found_and_resumed():
    def one(which):
        w = resumed("archive-" + which)
        new_turn(w, "run_command")
        w.stop()
        assert len(w.accepted()) == 2, (which, w.runs(), w.err)
        first, second = archive(w)
        assert first["agent_id"] == CHILD and second["agent_id"].startswith(CHILD + "#"), (first, second)
        if which == "resumed-only":
            path = w.side / "state" / "agents" / "history.jsonl"
            path.write_text(json.dumps(second) + "\n", encoding="utf-8", newline="\n")
        found = newest_entry(w)
        assert found and found["tool_use_id"] == second["tool_use_id"], (which, "not the newest run", found)
        assert w.command(CHILD, NAMED) == "allow", (which, "role from the archive")
        assert w.command(OTHER, NAMED) == "deny", which

        send(w, PARENT, CHILD, call_id="msg-2")
        (run,) = [r for r in w.runs() if r["type"] != "filler"]
        assert not run.get("stop") and run["type"] == run["spawn_type"] == "functional-test-reviewer", (which, run)
        assert run["child"] == CHILD and run["tool_use_id"] not in (first["tool_use_id"], second["tool_use_id"]), run
        assert w.command(CHILD, NAMED) == "allow", which
        new_turn(w, "run_command")
        w.stop()
        assert [r["tool_use_id"] for r in w.accepted()] == [run["tool_use_id"]], (which, w.runs(), w.err)
    each(("both", "resumed-only"), one)


def test_an_unterminated_history_line_does_not_make_a_conversation_unknown():
    """An append in progress, or one cut off by a crash, is the last line without its line end."""
    def one(case):
        who, where = case
        w = World(f"torn-{who}-{where}")
        (w.repo / "tests" / "test_x.py").write_text("print(1)\n", encoding="utf-8")
        w.spawn()
        w.stop()
        history = w.side / "state" / "agents" / "history.jsonl"
        if where == "archived":
            archive(w)
        else:  # the child stays live; the archive holds another run of this parent
            history.write_text(json.dumps({"type": "x", "session": PARENT, "child": CHILD2, "agent_id": CHILD2,
                                           "tool_use_id": "t-old", "start": 1, "stop": 2}) + "\n",
                               encoding="utf-8", newline="\n")
        with history.open("ab") as fh:
            key = {"parent": "session", "child": "child"}[who]
            fh.write(('{"type": "x", "%s": "%s", "sta' % (key, PARENT if who == "parent" else CHILD)).encode())
        for conv, line, want in ((PARENT, PYNAMED, "allow"), (PARENT, NAMED, "deny"), (CHILD, NAMED, "allow")):
            assert w.command(conv, line) == want, (case, conv, line, w.err)
            assert "agent state not read" not in w.err, (case, conv, line, w.err)
        entry = newest_entry(w)
        assert entry and entry["agent_id"] == CHILD and entry["type"] == "functional-test-reviewer", (case, entry)
        assert newest_entry(w, PARENT) is None, case
    each([(w_, h) for w_ in ("parent", "child") for h in ("archived", "live")], one)


# ---------- a resumed start that is not tied to its subagent ----------
def test_a_resumed_start_that_cannot_be_attached_is_closed_as_unconfirmed():
    def one(state):
        hooks = hook_copy("attach-" + state)
        w = first_run("attach-" + state, hooks=hooks)
        module = hooks / "agent_visibility.py"
        real = module.read_bytes()
        body = 'raise OSError("cut off")' if state == "crash" else f'return "{state}"'
        module.write_bytes(real.replace(b"def attach_child(", b"def _unused(", 1)
                           + f"\n\ndef attach_child(*a, **k):\n    {body}\n".encode())
        send(w, PARENT, CHILD, call_id="msg-2")
        said = w.err
        module.write_bytes(real)
        first, run = w.runs()
        if state == "crash":  # nothing closed it: the same message, tried again, ties the start it left
            assert not run.get("stop") and not run.get("child"), (state, run, said)
            send(w, PARENT, CHILD, call_id="msg-2")
            first, run = w.runs()
            assert run.get("child") == CHILD and not run.get("stop"), (state, run, w.err)
        else:
            assert run.get("stop") and run.get("status") == "unconfirmed" and run.get("confirmed") is False, run
            assert "[agent]" in said and f"not tied to its run ({state})" in said, (state, said)
            before = w.runs()
            send(w, PARENT, CHILD, call_id="msg-2")  # handled before
            assert w.runs() == before, (state, w.runs())
            send(w, PARENT, CHILD, call_id="msg-3")  # control: a later message starts a run that can count
        new_turn(w, "run_command")
        w.stop()
        assert len(w.accepted()) == 2 and not [r for r in w.runs() if not r.get("stop")], (state, w.runs(), w.err)
    each(("busy", "unknown", "crash"), one)


def test_a_repeated_message_that_lost_the_race_changes_nothing():
    """The loser read the finished run before the winner was tied; its start was closed. The client delivers it again
    while the child's log still has no new message: the winner's open run stays."""
    hooks = hook_copy("loser")
    w = first_run("loser", hooks=hooks)
    (stale,) = w.runs()
    send(w, PARENT, CHILD, call_id="msg-1")  # the winner
    module = hooks / "agent_visibility.py"
    real = module.read_bytes()
    module.write_bytes(real + f"\n\ndef child_entry(conversation):\n    return {stale!r}\n".encode("utf-8"))
    send(w, PARENT, CHILD, call_id="msg-2")  # the loser: it saw only the finished run
    module.write_bytes(real)
    _, winner, loser = w.runs()
    assert not winner.get("stop") and winner.get("child") == CHILD, winner
    assert loser.get("stop") and not loser.get("child") and loser.get("status") == "unconfirmed", loser
    before = w.runs()
    send(w, PARENT, CHILD, call_id="msg-2")  # delivered again
    assert w.runs() == before, ("the repeated message changed the runs", w.runs(), w.err)
    new_turn(w, "run_command")
    w.stop()
    assert [r["tool_use_id"] for r in w.accepted()] == [stale["tool_use_id"], winner["tool_use_id"]], (w.runs(), w.err)
    assert not [r for r in w.runs() if not r.get("stop")], w.runs()


# ---------- two messages at the same moment ----------
def test_two_messages_at_the_same_moment_leave_one_open_run():
    bad = []
    for n in range(8):
        w = first_run(f"race-{n}")
        procs = [subprocess.Popen([PY, "-I", "-X", "utf8", str(w.adapter), "PreToolUse"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                  env=w.env) for _ in range(2)]
        time.sleep(0.5)  # both interpreters are up and wait for their payload
        for i, p in enumerate(procs):
            p.stdin.write(json.dumps({**w.base("PreToolUse", PARENT), "toolCall": {
                "id": f"msg-{i}", "name": "send_message", "args": {"Recipient": CHILD, "Message": "Run again."}}}))
        for p in procs:
            p.stdin.close()
        errs = []
        for p in procs:
            out = p.stdout.read()
            errs.append(p.stderr.read())
            assert p.wait(timeout=60) == 0 and json.loads(out) == {"decision": "allow"}, (n, out, errs)
        opened = [r for r in w.runs() if not r.get("stop")]
        new_turn(w, "run_command")
        w.stop()
        left = [r for r in w.runs() if not r.get("stop")]
        if len(opened) > 1 or len(w.accepted()) != 2 or left:
            bad.append({"round": n, "open_after_race": len(opened), "accepted": len(w.accepted()),
                        "open_after_stop": len(left), "stderr": errs})
    assert not bad, (len(bad), "of 8 rounds", bad)


def test_a_run_that_cannot_be_closed_is_not_replaced():
    w = resumed("held")  # its second run waits for a message that has not arrived
    before = w.runs()
    agentio = load("agentio_ag", HOOKS / "_agentio.py")
    with agentio.file_lock(w.side / "state" / "agents" / "active.json", wait=5.0) as got:  # every write is "busy"
        assert got
        send(w, PARENT, CHILD, call_id="msg-2")
    assert "[agent]" in w.err and "the earlier run could not be closed" in w.err, w.err
    assert "[agent START]" not in w.err and "not tied to its run" not in w.err, ("a new run was tried", w.err)
    assert w.runs() == before, w.runs()
    send(w, PARENT, CHILD, call_id="msg-3")  # control: with the lock free the same message replaces the run
    runs = w.runs()
    assert len(runs) == 3 and runs[1].get("stop") and not runs[2].get("stop"), (runs, w.err)


# ---------- limits of the log check ----------
def hook_copy(name):
    """A private copy of the hooks, in the layout of the source tree (they look for tools/route.py beside them). One
    world uses one copy from start to end: a test changes a limit by rewriting the constant in it."""
    tree = hv2.fresh("ag-hooks-" + name)
    folder = tree / "harness" / "hooks"
    ignore = shutil.ignore_patterns("__pycache__")
    shutil.copytree(HOOKS, folder, ignore=ignore)
    shutil.copytree(SRC / "tools", tree / "tools", ignore=ignore)
    return folder


def set_limit(hooks, constant, value):
    """Set one limit of the copied adapter; returns the earlier value."""
    path = hooks / "antigravity_adapter.py"
    text = path.read_text(encoding="utf-8")
    old = re.search(rf"(?m)^{constant} = (.*)$", text)
    assert old, f"the adapter has no constant {constant}"
    path.write_text(text[:old.start(1)] + value + text[old.end(1):], encoding="utf-8", newline="\n")
    return old.group(1)


def test_the_log_check_stops_at_its_time_limit():
    hooks = hook_copy("time")
    w = World("time-limit", hooks=hooks)
    w.spawn()
    w.child_log()
    real = set_limit(hooks, "RECOVERY_S", "-1.0")  # the time is used up before the first log
    assert w.command(PARENT, "git status") == "allow"
    assert "[agent]" in w.err and "not every open subagent was checked" in w.err, w.err
    assert not w.runs()[0].get("stop") and w.accepted() == [], w.runs()
    set_limit(hooks, "RECOVERY_S", real)  # the same state and log with the real limit
    w.command(PARENT, "git status")
    assert len(w.accepted()) == 1, ("control: the log itself proves the end", w.runs(), w.err)


def test_a_log_over_the_size_limit_is_refused():
    hooks = hook_copy("size")
    w = World("size-limit", hooks=hooks)
    w.spawn()
    w.child_log()
    real = set_limit(hooks, "CHILD_LOG_MAX", "64")
    assert w.command(PARENT, "git status") == "allow"
    assert "[agent]" in w.err and "too large" in w.err, w.err
    assert not w.runs()[0].get("stop") and w.accepted() == [], w.runs()
    set_limit(hooks, "CHILD_LOG_MAX", real)
    w.command(PARENT, "git status")
    assert len(w.accepted()) == 1, ("control", w.runs(), w.err)

    # a resumed run whose log is too large at its Stop, then one whose log is too large at the resume
    r = resumed("size-resume", hooks=hooks)
    new_turn(r, "run_command")
    set_limit(hooks, "CHILD_LOG_MAX", "64")
    r.stop()
    run = r.runs()[-1]
    assert run.get("stop") and run.get("status") == "unconfirmed" and len(r.accepted()) == 1, (run, r.err)
    assert "too large" in r.err, r.err

    set_limit(hooks, "CHILD_LOG_MAX", real)
    n = first_run("size-mark", hooks=hooks)
    set_limit(hooks, "CHILD_LOG_MAX", "64")
    send(n, PARENT, CHILD)
    assert "cannot be confirmed" in n.err, n.err
    set_limit(hooks, "CHILD_LOG_MAX", real)
    new_turn(n, "run_command")
    n.stop()
    assert len(n.runs()) == 2 and len(n.accepted()) == 1, ("oversized at the resume", n.runs(), n.err)


# ---------- the registered form: --workspace-root ----------
def test_stop_is_judged_by_the_recorded_run_outside_the_workspace_root():
    w = World("outside-root")
    rules = w.side / "rules.md"
    rules.write_text("rules\n", encoding="utf-8")
    w.options = ["--workspace-root", str(w.repo), "--rules-file", str(rules)]
    w.spawn()
    elsewhere = str(hv2.mk_repo("ag-outside"))
    moved = {"cwd": elsewhere, "workspacePaths": [elsewhere]}
    end = {"terminationReason": "NO_TOOL_CALL", "fullyIdle": True, "error": ""}
    before = w.runs()
    assert w.hook("Stop", {**w.base("Stop", OTHER), **moved, **end}) == {}
    assert w.runs() == before, ("an unknown conversation outside the root", w.runs())

    def outside(line):
        return w.hook("PreToolUse", {**w.base("PreToolUse", PARENT), **moved, "toolCall": {
            "id": "cmd-9", "name": "run_command", "args": {"CommandLine": line}}})

    assert w.command(PARENT, "npm test") == "deny", "control: inside the root the gate applies"
    assert outside("npm test") == {"decision": "allow"} and w.runs() == before
    assert w.hook("Stop", {**w.base("Stop", CHILD), **moved, **end}) == {}
    assert len(w.accepted()) == 1, w.runs()


# ---------- push ----------
def test_git_push_without_approval_is_denied_for_every_conversation():
    w = World("push")
    bare = hv2.fresh("ag-push-origin")
    assert hv2.git(bare, "init", "-q", "--bare").rc == 0
    assert hv2.git(w.repo, "checkout", "-q", "-b", "sprint/s1").rc == 0
    sha = hv2.head(w.repo)
    assert hv2.git(w.repo, "remote", "add", "origin", bare.as_uri()).rc == 0
    (w.repo / ".git" / "info" / "exclude").write_text(".harness/\n", encoding="utf-8")
    (w.repo / ".harness").mkdir()
    (w.repo / ".harness" / "ledger.json").write_text(json.dumps({
        "project": "proj", "sprints": [{"id": "S1", "state": "active", "branch": "sprint/s1",
                                        "tasks": [{"id": "S1-T1", "state": "verified"}]}]}), encoding="utf-8")
    line = f"git push --no-follow-tags --recurse-submodules=no {bare.as_uri()} {sha}:refs/heads/sprint/s1"
    kids = {"main": PARENT}
    for i, type_name in enumerate((*TESTERS, "code-reviewer")):
        kids[type_name] = f"7777777{i}-eeee-4eee-8eee-00000000000{i}"
        w.spawn(kids[type_name], type_name, "Agent", call_id=f"call-{i}")
    for who, conv in kids.items():
        payload = {**w.base("PreToolUse", conv),
                   "toolCall": {"id": "cmd-1", "name": "run_command", "args": {"CommandLine": line}}}
        out = w.hook("PreToolUse", payload)
        assert out["decision"] == "deny" and "GPT-PM approval" in out["reason"], (who, out)
        assert "Missing: no correlated GPT-PM approval" in out["reason"], (who, out)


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
