"""Functional tests for HK-AGSTOP-1: after a plain order to go on, Antigravity's Stop event holds a main conversation until
its sprint is merged and closed. The adapter runs as its own process with the Stop payload on stdin, as the client runs it;
every case has its own project and hook state. The word rule itself is covered by tests/test_hk_agstop_words.py.
Run: python -I -X utf8 tests/test_hk_agstop.py   (HK_AG_HOOKS=<folder> runs against another adapter)"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import hv2  # noqa: E402
import test_hk_antigravity as ag  # noqa: E402  the recorded fixtures: World, planner, clean environment

CONV = ag.PARENT
CLAIM = "Выполнимых задач не осталось"
GO = "продолжай"
BLOCKED = {"class": "EXTERNAL", "cause": "the provider is down, HTTP 503", "at": "2027-01-02T10:00:00+00:00"}
NOT_BLOCKED = {"class": "OPERATOR"}  # no cause and no time: not a valid marker
TWO = (("T1", "todo"), ("T2", "implemented"))
DONE = (("T1", "done"), ("T2", "done"))
OTHER_SPRINT = (("U1", "todo"), ("U2", "todo"))


def call(name, **args):
    """A tool call as the transcript records it: every value is a JSON string inside the string."""
    return {"name": name, "args": {k: json.dumps(str(v)) for k, v in args.items()}}


def edit(path):
    return call("write_file", Path=Path(path).as_posix())


def run(line):
    return call("run_command", CommandLine=line)


def start(task):
    return run(f'python "D:/x/.harness-tools/ledger.py" start {task}')


def ledger_used():
    """A ledger command that names no sprint and no task."""
    return run('python "D:/x/.harness-tools/ledger.py" status')


def user(text):
    return {"type": "USER_INPUT", "status": "DONE", "content": text}


def git(repo, *args):
    r = hv2.git(repo, *args)
    assert r.rc == 0, r.all
    return r.out


def sprint(sid, tasks, state="open"):
    rows = [{"id": t[0], "title": "title of " + t[0], "state": t[1], **({"blocked": t[2]} if len(t) > 2 else {})}
            for t in tasks]
    return {"id": sid, "title": sid, "state": state, "branch": "sprint/" + sid.lower(), "tasks": rows}


class P(ag.World):
    """A harness project with a ledger, on the branch of sprint S1 unless another branch is given."""

    def __init__(self, name, tasks=TWO, branch="sprint/s1", sprints=None, hooks=ag.HOOKS):
        super().__init__("agstop-" + name, hooks)
        self.said = GO
        self.rows = []
        self.env["HARNESS_ANTIGRAVITY_STOP"] = "hold"  # by default the check only observes
        hv2.commit(self.repo, "a.py", "x = 1\n", "a")
        if branch != "main":
            git(self.repo, "checkout", "-q", "-b", branch)
        self.ledger(*(sprints or [sprint("S1", tasks)]))

    def ledger(self, *sprints):
        path = self.repo / ".harness" / "ledger.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"sprints": list(sprints)}), encoding="utf-8")

    def talk(self, *calls, order=GO, say="Done for now.", conv=CONV):
        """One operator message, the agent's tool calls, its final answer."""
        self.chat(user(order), *([ag.planner(*calls)] if calls else []), say=say, conv=conv)

    def chat(self, *rows, say="Done for now.", conv=CONV):
        self.rows = list(rows)
        self.said = [r["content"] for r in rows if r["type"] == "USER_INPUT"][-1]
        self.write_log([*rows, {**ag.FINAL, "content": say}], conv)

    def payload(self, conv=CONV, **over):
        """The payload repeats the last operator message, as the client does."""
        return {"hookEventName": "Stop", "conversationId": conv, "rootConversationId": conv,
                "workspacePaths": [str(self.repo)], "transcriptPath": str(self.log_path(conv)), "cwd": str(self.repo),
                "lastUserInput": self.said, "terminationReason": "NO_TOOL_CALL", "error": "", "fullyIdle": True,
                **over}

    def end(self, conv=CONV, **over):
        """The reason of the hold, or None when the turn may end."""
        out = self.hook("Stop", self.payload(conv, **over))
        if out.get("decision") == "continue":
            assert isinstance(out.get("reason"), str) and out["reason"].strip(), out
            return out["reason"]
        assert out == {}, out
        return None

    def decisions(self):
        path = self.side / "state" / "antigravity_stop" / "decisions.jsonl"
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []

    def verdicts(self):
        return [d.get("verdict") for d in self.decisions()]


def held(p, *parts, absent=(), conv=CONV, **over):
    reason = p.end(conv, **over)
    assert reason, ("the turn was released", over, p.decisions()[-2:])
    assert not [x for x in parts if x not in reason], ("missing in the reason", parts, reason)
    assert not [x for x in absent if x in reason], ("must not be in the reason", absent, reason)
    return reason


def released(p, **over):
    reason = p.end(**over)
    assert reason is None, ("the turn was held", over, reason)
    assert "error" not in p.verdicts(), p.decisions()


def stops(p, n, **over):
    return [bool(p.end(**over)) for _ in range(n)]


# ---------- AC1: held after an order, every open task is listed ----------
def test_ac1_each_example_order_holds_and_lists_every_open_task():
    tasks = (("B255", "todo"), ("B270", "implemented"), ("B271", "verified"), ("B272", "reviewed"), ("B273", "todo"),
             ("B274", "todo", NOT_BLOCKED), ("B100", "done"), ("B101", "todo", BLOCKED))
    p = P("orders", tasks)
    for order in (GO, "Продолжай дальше по плану", "continue", "/harness-flow продолжай",
                  "<USER_REQUEST>\nпродолжай\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nnow\n</ADDITIONAL_METADATA>"):
        p.talk(order=order)
        held(p, "S1", "B255", "B270", "B271", "B272", "B273", "B274", absent=("B100", "B101"))


def test_ac1_all_tasks_done_and_the_sprint_not_closed():
    p = P("alldone", DONE)
    p.talk()
    held(p, "S1", "sprint-close", "Того, что оператор запретил или что требует его отдельного приказа, не делай",
         "Do not do what the operator forbade or has to order first")
    p.ledger(sprint("S1", DONE, state="closed"))
    released(p)


def two_sprints(name, branch):
    return P(name, branch=branch, sprints=[sprint("S1", TWO), sprint("S2", OTHER_SPRINT)])


def test_ac1_the_project_of_the_workspace_when_cwd_is_outside_any_project():
    p = P("cwd-outside")
    outside = p.side / "outside"
    outside.mkdir()
    p.talk()
    held(p, "S1", "T1", "T2", cwd=str(outside), workspacePaths=[str(p.repo)])


def test_ac1_checked_out_branch_beats_the_ledger_command():
    p = two_sprints("branch", "sprint/s2")
    p.talk(start("T1"))
    held(p, "S2", "U1", "U2", absent=("T1", "T2"))


def test_ac1_branch_of_the_edited_files_linked_worktree():
    p = two_sprints("linked", "main")
    wt = p.side / "wt"
    git(p.repo, "worktree", "add", "-q", "-b", "sprint/s2", str(wt))
    p.talk(call("replace_file_content", TargetFile=(wt / "a.py").as_posix()))
    held(p, "S2", "U1", "U2", absent=("T1", "T2"))


def test_ac1_sprint_named_last_in_a_ledger_or_commit_command():
    p = two_sprints("command", "main")
    p.talk(start("T1"), start("U1"))
    held(p, "S2", "U1", "U2", absent=("T1", "T2"))
    p.talk(start("U1"), run('git commit -m "Work." -m "Task: T1"'))
    held(p, "S1", "T1", "T2", absent=("U1", "U2"))


def test_ac1_the_only_open_sprint_beside_a_closed_one():
    p = P("only", branch="main", sprints=[sprint("S0", (("Z1", "done"),), state="closed"), sprint("S1", TWO)])
    p.talk(run("git status"))
    released(p)  # the only open sprint, but nothing says that this conversation works with it
    assert p.verdicts() == ["incomplete"], p.decisions()
    p.talk(ledger_used())
    held(p, "S1", "T1", "T2", absent=("S0", "Z1"))


def test_ac1_each_project_of_the_workspace_and_of_an_edited_file():
    a, b = P("proj-a"), P("proj-b", sprints=[sprint("S1", OTHER_SPRINT)])
    a.talk(edit(b.repo / "a.py"))
    held(a, "T1", "T2", "U1", "U2", a.repo.name, b.repo.name)


def test_ac1_the_worktree_that_is_edited_beats_the_branch_of_the_workspace():
    p = P("edit-wins", sprints=[sprint("S1", TWO), sprint("S2", OTHER_SPRINT)])  # the workspace is on the branch of S1
    wt = p.side / "wt"
    git(p.repo, "worktree", "add", "-q", "-b", "sprint/s2", str(wt))
    p.talk(edit(wt / "a.py"))
    held(p, "S2", "U1", "U2", absent=("S1", "T1", "T2"))
    p.ledger(sprint("S1", (("T1", "todo", BLOCKED), ("T2", "todo", BLOCKED))), sprint("S2", OTHER_SPRINT))
    held(p, "S2", "U1", "U2", absent=("S1", "T1", "T2"))
    assert stops(p, 2) == [True, False], "the third hold without progress is the last"
    hv2.commit(wt, "b.py", "z = 1\n", "b")
    held(p, "S2", "U1")  # a commit in the worktree is progress


def test_ac1_many_edited_folders_outside_any_project_do_not_hide_the_workspace():
    p = P("many-outside")
    folders = [p.side / f"d{i:02}" for i in range(14)]
    for f in folders:
        f.mkdir()
    p.talk(*[edit(f / "x.txt") for f in folders])
    held(p, "S1", "T1", "T2")


# ---------- AC2: anything else than a plain order lets the turn end ----------
def test_ac2_question_ban_stop_limit_also_after_an_order():
    p = P("words")
    work = [user(GO), ag.planner(edit(p.repo / "a.py"))]
    p.chat(*work)
    held(p, "T1")  # the control
    for text in ("ты всё сделал?", "не продолжай", "стоп", "продолжай до T1", "продолжай завтра",
                 "объясни, что значит продолжай"):
        p.chat(*work, user(text), say="Tests: NOT_RUN.\n" + CLAIM)
        released(p)
    p.chat(*work, user("стоп"), user(GO))
    held(p, "T1")  # a later order counts again


def test_ac2_the_payload_message_ahead_of_the_log_decides():
    p = P("ahead")
    p.talk()
    released(p, lastUserInput="стоп")
    held(p, "T1")


def test_ac2_an_order_with_an_id_or_an_end_is_no_order():
    p = P("no-order", sprints=[sprint("S1", TWO), sprint("S2", (("B255", "todo"), ("B270", "todo")))])
    p.talk()
    held(p, "T1")  # the control
    for text in ("доведи B255 и B270 до слияния и установки", "доведи до конца", "continue to the end",
                 "продолжай спринт S12", "доведи S2 до слияния", "продолжай спринт S1", "доведи S2 и S1 до слияния",
                 "продолжай спринт S999"):
        p.talk(order=text, say="Tests: NOT_RUN.\n" + CLAIM)
        released(p)


# ---------- AC3: the closing line beside an open item ----------
def test_ac3_the_agents_own_open_items_never_hold_alone():
    said = "Tests: NOT_RUN.\n" + CLAIM
    closed = sprint("S1", DONE, state="closed")
    unknown = two_sprints("claim-unknown", "main")
    p = P("claim", sprints=[closed])
    for item in ("Tests: NOT_RUN.", "Отчёт ещё не готов.\nNo doable tasks left"):
        p.talk(say=f"{item}\n{CLAIM}")
        released(p)
        assert p.verdicts()[-1] == "pass", p.decisions()
    unknown.talk(say=said)
    released(unknown)
    assert unknown.verdicts() == ["incomplete"], unknown.decisions()
    plain = hv2.mk_repo("agstop-plain")  # no harness at all
    p.talk(say=said)
    released(p, cwd=str(plain), workspacePaths=[str(plain)])
    assert p.verdicts()[-1] == "incomplete", p.decisions()
    (p.repo / ".harness" / "ledger.json").write_text("{not json", encoding="utf-8")
    assert p.end() is None, p.decisions()
    assert p.verdicts()[-1] == "error", p.decisions()
    (p.repo / ".harness" / "ledger.json").unlink()
    assert p.end() is None and p.verdicts()[-1] == "incomplete", p.decisions()
    p.ledger(sprint("S1", TWO))  # the control: beside an open sprint the items are named
    for item, say in (("NOT_RUN", said), ("ещё не готов", "Отчёт ещё не готов.\nNo doable tasks left")):
        p.talk(say=say)
        held(p, "T1", item)


def test_ac3_no_open_item_no_claim_or_no_order_adds_nothing():
    p = P("noitem")
    for say in ("Замечаний не осталось, ничего не осталось.\n" + CLAIM, "Всё слито.\n" + CLAIM, "Tests: NOT_RUN."):
        p.talk(say=say)
        held(p, "T1", absent=("in your own message",))
    p.talk(order="дай репорт", say="Tests: NOT_RUN.\n" + CLAIM)
    released(p)


def test_ac3_claim_and_open_task_are_both_listed():
    p = P("both")
    p.talk(say="Проверка: NOT_RUN.\n" + CLAIM)
    held(p, "T1", "T2", "NOT_RUN")


# ---------- AC4: turns that are never held ----------
def test_ac4_payload_that_is_no_finished_turn_of_a_main_conversation():
    p = P("payload")
    p.talk()
    held(p, "T1")
    for over in ({"rootConversationId": ag.OTHER}, {"terminationReason": "ERROR"}, {"terminationReason": "USER_CANCELED"},
                 {"terminationReason": "MAX_STEPS"}, {"error": "model request failed"}, {"fullyIdle": False},
                 {"fullyIdle": "true"}, {"fullyIdle": None}):
        released(p, **over)
    held(p, "T1")


def test_ac4_a_recorded_child_is_never_held():
    p = P("child")
    p.spawn(ag.CHILD, parent=CONV)
    p.talk(conv=ag.CHILD)
    released(p, conv=ag.CHILD)
    released(p, conv=ag.CHILD)  # its run has ended: still a subagent


def test_ac4_a_running_subagent():
    p = P("running")
    p.talk()
    held(p, "T1")
    p.spawn(ag.CHILD, parent=CONV)
    released(p)
    p.talk(conv=ag.CHILD)
    p.stop(ag.CHILD)
    held(p, "T1")  # it has ended
    p.talk(call("invoke_subagent", TypeName="code-reviewer"))
    released(p)  # the log ends with a start of a subagent


def test_ac4_all_open_tasks_blocked_or_sprint_closed():
    p = P("blocked", (("T1", "todo", BLOCKED), ("T2", "implemented", BLOCKED)))
    p.talk(edit(p.repo / "a.py"), say="Tests: NOT_RUN.\n" + CLAIM)
    released(p)
    p.talk(edit(p.repo / "a.py"))
    released(p)
    p.ledger(sprint("S1", (("T1", "done"), ("T2", "todo", BLOCKED))))
    released(p)
    p.ledger(sprint("S1", TWO, state="closed"))
    released(p)
    p.ledger(sprint("S1", TWO))
    held(p, "T1")


def test_ac4_several_open_sprints_none_known_is_incomplete():
    p = two_sprints("unknown", "main")
    p.talk()
    released(p)
    assert p.verdicts() == ["incomplete"], p.decisions()


def test_ac4_a_subagent_start_that_failed_is_not_a_running_subagent():
    p = P("spawn-failed")
    work = [user(GO), ag.planner(call("invoke_subagent", TypeName="code-reviewer"))]
    p.chat(*work, ag.generic("Created subagent."))
    released(p)  # the control: with a normal result the subagent is taken for running
    p.chat(*work, ag.generic("the subagent could not be started", status="ERROR"))
    held(p, "T1", "T2")


LOST_SHIM = """import subprocess, sys
sys.path.insert(0, sys.argv[1])
import _agentio, rules_gate, antigravity_adapter
real, find, mode = _agentio.run_git, rules_gate.find_ledger, sys.argv[2]
def git(args, cwd=None, timeout=None):
    if mode == "git" and "elsewhere" in str(cwd):
        return subprocess.CompletedProcess(args, 127, "", "git gave no answer")
    return real(args, cwd=cwd, timeout=timeout)
def ledger(cwd):
    if mode == "os" and "elsewhere" in str(cwd):
        raise PermissionError(cwd)
    return find(cwd)
_agentio.run_git, rules_gate.find_ledger = git, ledger
sys.exit(antigravity_adapter.main(["Stop"]))
"""


def test_several_open_sprints_and_git_that_does_not_answer_take_none():
    p = two_sprints("no-branch", "sprint/s2")
    folder = p.side / "elsewhere"
    folder.mkdir()
    p.talk(start("T1"), edit(folder / "x.txt"))
    held(p, "U1", absent=("T1",))  # the control
    for mode in ("git", "os"):  # the project of one folder is not looked up
        assert not through(p, LOST_SHIM, mode), (mode, p.decisions())
        assert p.verdicts()[-1] == "incomplete", (mode, p.decisions())
    (p.repo / ".git" / "refs" / "heads" / "sprint" / "s2").write_text("junk\n", encoding="utf-8")
    released(p)  # the branch is not told: the command does not choose another sprint
    assert p.verdicts()[-1] == "incomplete", p.decisions()


def test_a_last_message_without_words_is_no_order():
    p = P("no-words")
    p.talk()
    held(p, "T1")  # the control
    released(p, lastUserInput="<USER_REQUEST></USER_REQUEST>")  # the payload is ahead of the log
    held(p, "T1", lastUserInput="")  # the client sent nothing: the log counts
    payload = p.payload()
    del payload["lastUserInput"]
    assert p.hook("Stop", payload).get("decision") == "continue", p.decisions()
    for empty in ("<USER_REQUEST>\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nnow\n</ADDITIONAL_METADATA>", ""):
        p.chat(user(GO), user(empty))
        released(p, lastUserInput=GO)


# ---------- AC5: limits ----------
def test_ac5_three_holds_then_a_new_message_and_a_new_commit_count_anew():
    p = P("limit")
    p.talk()
    assert stops(p, 5) == [True, True, True, False, False]
    p.chat(*p.rows, user(GO))  # the same words as a new message
    assert stops(p, 4) == [True, True, True, False], "a new message"
    hv2.commit(p.repo, "b.py", "z = 1\n", "b")
    assert stops(p, 4) == [True, True, True, False], "a new commit"


def test_ac5_blocker_named_in_the_message():
    def check(case):
        name, tasks, say, want = case
        p = P("named-" + name, tasks)
        p.talk(say=say)
        got = stops(p, len(want))
        assert got == want, (name, got)

    ag.each((("operator", TWO, "Блокеры: OPERATOR - нужен доступ оператора", [True, False]),
             ("after-last", DONE, "Блокеры: EXTERNAL - GitHub HTTP 503", [True, False]),
             ("external-open", TWO, "Блокеры: EXTERNAL - GitHub HTTP 503", [True, True, True, False])), check)


def test_ac5_ten_holds_in_an_hour_and_again_when_they_are_older():
    p = P("hour")
    rows, got = [], []
    for _ in range(11):
        rows.append(user(GO))  # every round is a new message, so only the hourly limit can release
        p.chat(*rows)
        got.append(bool(p.end()))
    assert got == [True] * 10 + [False], got
    path = count_file(p)
    rec = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**rec, "held": [t - 3601 for t in rec["held"]]}), encoding="utf-8")
    held(p, "T1")  # the ten are more than an hour old


def test_ac5_a_changed_task_state_is_progress():
    p = P("state")
    p.talk()
    assert stops(p, 4) == [True, True, True, False]
    p.ledger(sprint("S1", (("T1", "implemented"), ("T2", "implemented"))))  # no commit, the same message
    held(p, "T1 [implemented]")


def test_ac5_kill_switch():
    p = P("off")
    p.talk()
    p.env["HARNESS_ANTIGRAVITY_STOP"] = "off"
    released(p)
    assert p.decisions() == [], p.decisions()
    p.env["HARNESS_ANTIGRAVITY_STOP"] = "hold"
    held(p, "T1")


# ---------- AC6: failures ----------
def only_error(p, n=1, **over):
    assert p.end(**over) is None, "a broken check held the turn"
    assert p.verdicts().count("error") == n, p.decisions()


def test_ac6_broken_ledger_and_missing_transcript():
    p = P("broken")
    p.talk()
    (p.repo / ".harness" / "ledger.json").write_text("{not json", encoding="utf-8")
    only_error(p, 1)
    p.ledger(sprint("S1", TWO))
    only_error(p, 2, transcriptPath=str(p.side / "no-such.jsonl"))
    held(p, "T1")


def test_ac6_unreadable_agent_state():
    p = P("agents")
    p.talk()
    active = p.side / "state" / "agents" / "active.json"
    active.parent.mkdir(parents=True, exist_ok=True)
    active.write_text("{damaged", encoding="utf-8")
    only_error(p)


def test_ac6_a_failed_git_call_is_incomplete_never_pass():
    def check(kind):
        p = P("nogit-" + kind)
        p.talk(edit(p.repo / "a.py"))
        if kind == "no-git":
            empty = p.side / "empty"
            empty.mkdir()
            p.env["PATH"] = str(empty)
        else:
            bad = p.side / "bad.gitconfig"
            bad.write_text("[broken\n", encoding="utf-8")
            p.env["GIT_CONFIG_GLOBAL"] = str(bad)
        assert p.end() is None, kind
        assert p.verdicts() == ["incomplete"], (kind, p.decisions())

    ag.each(("no-git", "bad-config"), check)


def test_ac6_the_end_of_a_recorded_subagent_is_recorded_when_the_check_cannot_work():
    p = P("end")
    # broken before the run starts: a file changed during a run would make the run no evidence for another reason
    (p.repo / ".harness" / "ledger.json").write_text("{not json", encoding="utf-8")
    p.spawn(ag.CHILD, parent=CONV)
    p.child_log(ag.CHILD, CONV, work=("view_file",))
    assert not p.accepted()
    assert p.end(ag.CHILD) is None
    assert len(p.accepted()) == 1, p.runs()


def nothing_open(name):
    return P(name, sprints=[sprint("S1", DONE, state="closed")])


def test_ac6_a_log_that_was_not_wholly_read_is_incomplete_never_pass():
    row = json.dumps(user(GO)).encode("utf-8")
    cases = {"empty": (b"", "incomplete"), "no-row": (b"\x00\xff not a row\n{cut", "incomplete"),
             "bad-line-inside": (row + b"\n{damaged\n" + row + b"\n", "incomplete"),
             "last-line-stays-cut": (row + b"\n{cut", "incomplete"),
             "whole": (row + b"\n", "pass")}  # the control

    def check(kind):
        data, want = cases[kind]
        p = nothing_open("log-" + kind)
        p.talk()
        p.log_path(CONV).write_bytes(data)
        assert p.end(lastUserInput=GO) is None, kind
        assert p.verdicts() == [want], (kind, p.decisions())

    ag.each(cases, check)


LATE_SHIM = """import sys, threading
sys.path.insert(0, sys.argv[1])
import antigravity_adapter, antigravity_stop
real, reads = antigravity_stop.read_log, []
def read(path):
    facts = real(path)
    if not reads:  # the rest of the row arrives a moment after the first read
        def finish():
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(sys.argv[2])
        threading.Timer(0.15, finish).start()
    reads.append(facts)
    return facts
antigravity_stop.read_log = read
sys.exit(antigravity_adapter.main(["Stop"]))
"""


def through(p, shim_text, *args):
    """The Stop event through a wrapper of the adapter; True when the turn was held."""
    shim = p.side / "shim.py"
    shim.write_text(shim_text, encoding="utf-8")
    r = subprocess.run([ag.PY, "-I", "-X", "utf8", str(shim), str(ag.HOOKS), *args], input=json.dumps(p.payload()),
                       capture_output=True, text=True, encoding="utf-8", env=p.env, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout).get("decision") == "continue"


def test_ac6_a_last_row_that_is_completed_a_moment_later_is_read():
    p = P("late-row")
    p.talk()
    rest = json.dumps(ag.FINAL)[10:] + "\n"
    whole_log = p.log_path(CONV).read_text(encoding="utf-8")
    p.log_path(CONV).write_text(whole_log + json.dumps(ag.FINAL)[:10], encoding="utf-8", newline="\n")
    released(p)  # it stays cut off
    assert p.verdicts() == ["incomplete"], p.decisions()
    assert through(p, LATE_SHIM, rest), p.decisions()


def test_ac6_more_edited_folders_than_are_checked_is_incomplete():
    def check(case):
        count, want = case
        p = nothing_open(f"folders-{count}")
        folders = [p.side / f"d{i:02}" for i in range(count)]
        for f in folders:
            f.mkdir()
        p.talk(*[edit(f / "x.txt") for f in folders])
        released(p)
        assert p.verdicts() == [want], (count, p.decisions())

    ag.each(((13, "incomplete"), (3, "pass")), check)


def test_ac6_a_damaged_project_does_not_hide_a_healthy_one():
    def check(kind):
        bad, good = P("damaged-" + kind), P("healthy-" + kind, sprints=[sprint("S1", OTHER_SPRINT)])
        text = "{not json" if kind == "text" else json.dumps({"sprints": [{"state": "open"}]})
        (bad.repo / ".harness" / "ledger.json").write_text(text, encoding="utf-8")
        bad.talk(edit(good.repo / "a.py"))
        held(bad, "U1", "U2", good.repo.name)
        good.talk(edit(bad.repo / "a.py"))
        held(good, "U1", "U2")
        alone = P("alone-" + kind)
        (alone.repo / ".harness" / "ledger.json").write_text(text, encoding="utf-8")
        alone.talk()
        assert alone.end() is None, kind
        assert alone.verdicts() == ["error"], (kind, alone.decisions())

    ag.each(("text", "shape"), check)


def count_file(p):
    (path,) = (p.side / "state" / "antigravity_stop").glob("count-*.json")
    return path


def deny_read(path, deny):
    """The file stays where it is and can be replaced, but its content cannot be read."""
    if os.name == "nt":
        args = ["/deny", "*S-1-1-0:(RD)"] if deny else ["/remove:d", "*S-1-1-0"]
        r = subprocess.run(["icacls", str(path), *args], capture_output=True)
        assert r.returncode == 0, r.stdout
    else:
        path.chmod(0 if deny else 0o600)


def test_ac6_a_damaged_count_file_gives_a_fresh_count():
    p = P("count-damaged")
    p.talk()
    assert stops(p, 4) == [True, True, True, False]
    assert "count damaged" not in p.verdicts(), p.decisions()  # the control
    for n, junk in enumerate(("{damaged", "[]", '{"same": "x"}'), 1):
        count_file(p).write_text(junk, encoding="utf-8")
        held(p, "T1")
        assert p.verdicts()[-2:] == ["count damaged", "hold"], (junk, p.decisions())
        assert p.verdicts().count("count damaged") == n, p.decisions()


def test_ac6_a_count_file_that_cannot_be_read_ends_the_turn_with_an_error():
    p = P("count-unreadable")
    p.talk()
    held(p, "T1")
    path = count_file(p)
    deny_read(path, True)
    try:
        try:
            path.read_bytes()
        except OSError:
            pass
        else:
            raise hv2.Skip("this account reads a file it was denied")
        only_error(p, 1)
    finally:
        if path.exists():
            deny_read(path, False)  # a replaced file has lost the entry already; then this changes nothing
    path.unlink()
    path.mkdir()  # a folder in its place
    only_error(p, 2)


# ---------- findings of the later review ----------
def test_the_latest_edit_moving_between_two_projects_is_no_progress():
    a, b = P("move-a"), P("move-b", sprints=[sprint("S1", OTHER_SPRINT)])
    edits, got = [edit(a.repo / "a.py")], []
    for repo in (b.repo, a.repo, b.repo, a.repo):
        edits.append(edit(repo / "a.py"))
        a.talk(*edits)
        got.append(bool(a.end()))
    assert got == [True, True, True, False], got


def test_a_head_that_git_cannot_tell_for_one_stop_is_no_progress():
    p = P("head-gone")
    p.talk(ledger_used())
    ref = p.repo / ".git" / "refs" / "heads" / "sprint" / "s1"
    sha = ref.read_bytes()
    got = [bool(p.end())]
    ref.write_text("junk\n", encoding="utf-8")
    got.append(bool(p.end()))
    assert any("git rev-parse" in x for x in p.decisions()[-1]["problems"]), p.decisions()  # it did fail
    ref.write_bytes(sha)
    got += stops(p, 2)
    assert got == [True, True, True, False], got


def test_a_workspace_that_is_not_there_is_incomplete():
    p = P("no-workspace")
    p.talk()
    missing = str(p.side / "not-there")
    assert p.end(cwd=missing, workspacePaths=[missing]) is None
    payload = p.payload()
    del payload["cwd"], payload["workspacePaths"]
    assert p.hook("Stop", payload) == {}
    assert p.verdicts() == ["incomplete", "incomplete"], p.decisions()


def unanswered(p, before):
    """The operator's order again, after an earlier answer, with no answer yet in the log."""
    p.write_log([user(GO), {**ag.FINAL, "content": before}, user(GO)], CONV)


def test_a_blocker_of_the_turn_before_does_not_count():
    p = P("old-blocker")
    unanswered(p, "Блокеры: OPERATOR - x")
    assert stops(p, 4) == [True, True, True, False]


def test_a_closing_claim_of_the_turn_before_does_not_count():
    p = P("old-claim")
    unanswered(p, "Tests: NOT_RUN.\n" + CLAIM)
    held(p, "T1", absent=("NOT_RUN",))


def test_an_unread_line_lets_go_with_and_without_a_message_in_the_payload():
    p = P("unread-last")
    p.talk()
    held(p, "T1")  # the control: the log without a damaged line
    rows = [json.dumps(r, ensure_ascii=False) for r in (user(GO), ag.FINAL)]
    p.log_path(CONV).write_text(f"{rows[0]}\n{{damaged\n{rows[1]}\n", encoding="utf-8")
    released(p)  # the payload can be behind the log
    assert p.verdicts()[-1] == "incomplete", p.decisions()
    payload = p.payload()
    del payload["lastUserInput"]
    assert p.hook("Stop", payload) == {}
    assert p.verdicts()[-1] == "incomplete", p.decisions()


def test_a_lone_surrogate_in_an_open_item_holds_and_the_log_stays_readable():
    p = P("surrogate")
    p.talk(say="Tests: NOT_RUN \ud83d\n" + CLAIM)
    assert "NOT_RUN" in (p.end() or ""), p.decisions()
    assert p.verdicts() == ["hold"], p.decisions()


def test_an_end_of_a_subagent_that_cannot_be_recorded_is_logged():
    p = P("end-lost")
    p.spawn(ag.CHILD, parent=CONV)
    p.child_log(ag.CHILD, CONV, work=("view_file",))
    (p.side / "state" / "agents" / "active.json").write_text("{damaged", encoding="utf-8")
    assert p.end(ag.CHILD) is None
    assert "subagent end not recorded" in p.verdicts(), p.decisions()


def spawn_row(count, age=0):
    """One invoke_subagent call that starts `count` subagents, `age` seconds ago."""
    specs = [{"TypeName": "code-reviewer", "Role": "r", "Prompt": "p"}] * count
    row = ag.planner({"name": "invoke_subagent", "args": {"Subagents": json.dumps(specs)}})
    if age:
        row["created_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))
    return row


def report(n):
    sender = f"{n * 8}-cccc-4ccc-8ccc-{n * 12}"
    return ag.system(f"[Message] timestamp=2027-01-02T10:00:00Z sender={sender} priority=MESSAGE_PRIORITY_LOW content=ok")


def test_subagents_started_together_are_waited_for_until_all_have_reported():
    p = P("batch")
    other = ag.planner(call("view_file", Path=p.repo / "a.py"))
    for rows in ([spawn_row(3), report("5")], [spawn_row(2), report("5"), report("5")],
                 [spawn_row(3), other], [spawn_row(3), report("5"), other], [spawn_row(3, age=29 * 60), report("5")]):
        p.chat(user(GO), *rows)
        assert p.end() is None, (rows, p.decisions()[-1])
    # each held step follows a new message of the operator, so that each counts anew
    for n, rows in enumerate(([spawn_row(3), report("5"), report("6"), report("7"), other],
                              [spawn_row(3, age=31 * 60), report("5")],
                              [spawn_row(2), ag.generic("could not be started", status="ERROR")]), 2):
        p.chat(*[user(GO)] * n, *rows)
        held(p, "T1")


def test_other_words_of_the_agent_are_no_progress():
    p = P("words-of-agent")
    got = []
    for say in ("Done.", "Tests: NOT_RUN.\n" + CLAIM) * 2:
        p.talk(say=say)
        got.append(bool(p.end()))
    assert got == [True, True, True, False], got


def test_work_outside_the_sprints_branch_is_no_progress():
    p = P("elsewhere", branch="main")
    git(p.repo, "branch", "sprint/s1")
    p.talk(ledger_used())
    held(p, "T1")
    hv2.commit(p.repo, "b.py", "z = 1\n", "on main")
    held(p, "T1")
    wt = p.side / "wt"
    git(p.repo, "worktree", "add", "-q", "-b", "other", str(wt))
    p.talk(ledger_used(), edit(wt / "a.py"))
    held(p, "T1")
    hv2.commit(wt, "c.py", "z = 1\n", "on another branch")
    released(p)


def test_a_commit_on_the_sprints_branch_that_is_checked_out_nowhere_is_progress():
    p = P("unvisited", branch="main")
    git(p.repo, "branch", "sprint/s1")
    p.talk(ledger_used())
    assert stops(p, 4) == [True, True, True, False]
    sha = git(p.repo, "commit-tree", "HEAD^{tree}", "-p", "sprint/s1", "-m", "work").strip()
    git(p.repo, "update-ref", "refs/heads/sprint/s1", sha)
    held(p, "T1")


def test_the_last_id_of_the_latest_command_decides():
    p = P("last-id", branch="main", sprints=[sprint("S1", (("S1-T1", "todo"),)), sprint("S2", (("S2-T1", "todo"),))])
    p.talk(run("git commit -m 'Port the S2-T1 fix to S1' -m 'Task: S2-T1'"))
    held(p, "S2-T1", absent=("S1-T1",))


def test_a_shorter_payload_message_that_is_no_order_counts():
    p = P("cut")
    p.talk()
    held(p, "T1")  # the control
    p.talk(order="продолжай, но не сливай")
    released(p, lastUserInput=GO)


def test_a_damaged_closed_sprint_does_not_disturb_the_open_one():
    p = P("old-damaged")
    old = {"id": "S0", "state": "closed", "tasks": [{"state": "done"}]}  # a task without an id
    p.ledger(old, sprint("S1", TWO))
    p.talk()
    held(p, "S1", "T1", "T2")
    assert "error" not in p.verdicts() and not p.decisions()[-1]["problems"], p.decisions()


# ---------- GPT-PM findings F02, F04, F05 ----------
def test_f02_when_the_log_and_the_payload_differ_the_one_that_is_no_order_counts():
    p = P("differ")
    for logged, sent in (("стоп", GO), (GO, "стоп"), ("сделай сводку", GO)):
        p.talk(order=logged)
        assert p.end(lastUserInput=sent) is None, (logged, sent, p.decisions()[-1])
    for logged in ("continue", "Продолжай дальше"):
        p.talk(order=logged)
        held(p, "T1", lastUserInput=GO)  # both are orders


HEAD_SHIM = """import subprocess, sys
sys.path.insert(0, sys.argv[1])
import _agentio, antigravity_adapter
real = _agentio.run_git
def fake(args, cwd=None, timeout=None):
    if any(str(a).startswith("refs/heads/sprint/") for a in args):
        return subprocess.CompletedProcess(args, 128, "", "fatal: injected")
    return real(args, cwd=cwd, timeout=timeout)
_agentio.run_git = fake
sys.exit(antigravity_adapter.main(["Stop"]))
"""


def test_f04_a_failed_lookup_of_the_branch_head_is_a_problem():
    p = P("head-128")
    p.talk()
    shim = p.side / "shim.py"
    shim.write_text(HEAD_SHIM, encoding="utf-8")
    r = subprocess.run([ag.PY, "-I", "-X", "utf8", str(shim), str(ag.HOOKS)], input=json.dumps(p.payload()),
                       capture_output=True, text=True, encoding="utf-8", env=p.env, timeout=60)
    assert r.returncode == 0 and json.loads(r.stdout).get("decision") == "continue", (r.stdout, r.stderr)
    assert any("git rev-parse" in x and "128" in x for x in p.decisions()[-1]["problems"]), p.decisions()


SLOW_SHIM = """import sys, time
sys.path.insert(0, sys.argv[1])
import _agentio, antigravity_adapter
real = _agentio.atomic_write_text
def slow(*args, **kwargs):
    time.sleep(0.25)  # between reading the count and writing it: without a lock every process reads the same count
    return real(*args, **kwargs)
_agentio.atomic_write_text = slow
sys.exit(antigravity_adapter.main(["Stop"]))
"""


def test_f05_stop_events_at_the_same_moment_hold_three_times():
    p = P("at-once")
    p.talk()
    shim = p.side / "slow.py"
    shim.write_text(SLOW_SHIM, encoding="utf-8")
    data = json.dumps(p.payload()).encode("utf-8")
    procs = [subprocess.Popen([ag.PY, "-I", "-X", "utf8", str(shim), str(ag.HOOKS)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=p.env) for _ in range(6)]
    for proc in procs:  # all are running before any gets its payload
        proc.stdin.write(data)
        proc.stdin.close()
    got = []
    for proc in procs:
        out, err = proc.stdout.read(), proc.stderr.read()
        assert proc.wait(60) == 0, err
        got.append(json.loads(out).get("decision") == "continue")
    assert sum(got) == 3 and "error" not in p.verdicts(), (got, p.decisions())


def test_f05_a_count_that_stays_locked_ends_the_turn_with_an_error():
    p = P("locked")
    p.talk()
    held(p, "T1")
    agentio = ag.load("agentio_agstop", HERE.parent / "harness" / "hooks" / "_agentio.py")
    with agentio.file_lock(count_file(p)) as got:
        assert got
        only_error(p)
    held(p, "T1")  # released again


# ---------- words of the operator that are no message ----------
def answered(text):
    """The operator's answer to ask_question as the client writes it."""
    stamp = "Created At: 2026-12-05T23:21:34+02:00\nCompleted At: 2026-12-05T23:27:45+02:00\n"
    return [ag.planner(call("ask_question", Question="?")), {**ag.generic(stamp + "A1: " + text), "source": "MODEL"}]


def test_an_answered_question_after_the_order_lets_go():
    p = P("asked")
    for n, text in enumerate(("Остановиться здесь", "User Skipped", "Продолжай"), 1):
        p.chat(*[user(GO)] * n, *answered(text))
        released(p)
    p.chat(user(GO), *answered("Остановиться здесь"), user(GO))
    held(p, "T1")  # a new order after the answer


def test_a_cancelled_action_after_the_order_lets_go_and_before_it_does_not():
    p = P("cancelled")
    cancelled = {**ag.generic("Step was canceled", status="CANCELED"), "source": "MODEL"}
    p.chat(user(GO), cancelled)
    released(p)
    p.chat(user("do the task"), cancelled, user(GO))
    held(p, "T1")  # cancelled before the order
    words = 'permission check failed for unsandboxed "adb uninstall x": user denied permission to run command'
    denied = {**ag.generic("", status="ERROR"), "source": "MODEL", "error": words}
    p.chat(*[user(GO)] * 2, denied)
    released(p)
    p.chat(*[user(GO)] * 3, {**ag.generic(words), "source": "MODEL"})
    held(p, "T1")  # the words in the output of a command are no answer of the operator
    p.chat(user(GO), denied, user(GO))
    held(p, "T1")  # a new order after the refusal


ROTATE_SHIM = """import os, random, sys, time
sys.path.insert(0, sys.argv[1])
import antigravity_adapter
real = os.replace
def slow(src, dst, **kwargs):
    if str(dst).endswith(".old.jsonl"):
        time.sleep(random.uniform(0.05, 0.6))  # without a lock a second rotation takes the new log over the old one
    return real(src, dst, **kwargs)
os.replace = slow
sys.exit(antigravity_adapter.main(["Stop"]))
"""


def test_a_full_log_is_rotated_once_and_old_counts_leave_the_lock_files():
    p = P("rotate")
    p.talk(order="стоп")
    state = p.side / "state" / "antigravity_stop"
    state.mkdir(parents=True)
    old = [json.dumps({"verdict": "old", "n": n, "pad": "x" * 1000}) for n in range(1100)]
    (state / "decisions.jsonl").write_text("\n".join(old) + "\n", encoding="utf-8")
    shim = p.side / "rotate.py"
    shim.write_text(ROTATE_SHIM, encoding="utf-8")
    data = json.dumps(p.payload()).encode("utf-8")
    procs = [subprocess.Popen([ag.PY, "-I", "-X", "utf8", str(shim), str(ag.HOOKS)], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=p.env) for _ in range(5)]
    for proc in procs:
        proc.stdin.write(data)
        proc.stdin.close()
    for proc in procs:
        out, err = proc.stdout.read(), proc.stderr.read()
        assert proc.wait(60) == 0 and json.loads(out) == {}, (out, err)
    kept = (state / "decisions.old.jsonl").read_text(encoding="utf-8").splitlines()
    assert kept[:len(old)] == old, ("lines of the full log were lost", len(kept))
    assert len(kept) - len(old) + len(p.decisions()) == 5, (len(kept), p.decisions())
    stale = [state / "count-dead.json", state / "count-dead.json.lock.os"]
    for f in stale:
        f.write_text("{}", encoding="utf-8")
        os.utime(f, (time.time() - 8 * 86400,) * 2)
    p.talk()
    held(p, "T1")  # a hold removes old count files
    assert [f.exists() for f in stale] == [False, True], [f.name for f in state.iterdir()]


# ---------- the default: the check observes and holds nobody ----------
class Observed(P):
    """As the check is delivered: HARNESS_ANTIGRAVITY_STOP is not set, or has the value given."""

    def __init__(self, name, *args, mode=None, **kwargs):
        super().__init__("observed-" + name, *args, **kwargs)
        self.mode(mode)

    def mode(self, value):
        if value is None:
            self.env.pop("HARNESS_ANTIGRAVITY_STOP", None)
        else:
            self.env["HARNESS_ANTIGRAVITY_STOP"] = value

    def would_hold(self, *parts, times=1, **over):
        """The answer is {} each time and the log says "would hold"; returns that line without its time."""
        before = len(self.decisions())
        for _ in range(times):
            assert self.hook("Stop", self.payload(**over)) == {}, "the default held the turn"
        lines = [{k: v for k, v in d.items() if k != "ts"} for d in self.decisions()[before:]]
        assert [d["verdict"] for d in lines] == ["would hold"] * times, lines
        assert all(d == lines[0] for d in lines), ("repeated stops differ", lines)
        assert lines[0]["order"] == GO, lines[0]
        missing = [x for x in parts if x not in " ".join(lines[0]["items"])]
        assert not missing, (missing, lines[0])
        assert not list((self.side / "state" / "antigravity_stop").glob("count-*")), "a count file was written"
        return lines[0]


def test_default_an_open_task_is_logged_and_never_held():
    p = Observed("open")
    p.talk()
    p.would_hold("S1", "T1", "T2", times=5)  # also the second and the fifth stop
    p.talk(say="Tests: NOT_RUN.\n" + CLAIM)
    p.would_hold("T1", "in your own message", "NOT_RUN")


def test_default_all_done_but_not_closed_is_logged_and_never_held():
    p = Observed("done", DONE)
    p.talk()
    p.would_hold("S1", "sprint-close", times=2)


def test_default_a_stop_a_question_and_an_error_are_never_a_would_hold():
    p = Observed("quiet")
    for order in ("стоп", "ты всё сделал?"):
        p.talk(order=order)
        assert p.end() is None, order
    p.talk()
    for over in ({"terminationReason": "ERROR"}, {"error": "model request failed"},
                 {"transcriptPath": str(p.side / "no-such.jsonl")}):
        assert p.end(**over) is None, over
    (p.repo / ".harness" / "ledger.json").write_text("{not json", encoding="utf-8")
    assert p.end() is None
    assert p.verdicts() == ["let go", "let go", "let go", "let go", "error", "error"], p.decisions()


def test_default_an_unknown_value_holds_nobody():
    p = Observed("unknown-value")
    p.talk()
    for value in ("", "on", "1", "true", "observe", "holding"):
        p.mode(value)
        p.would_hold("T1")
    p.mode("hold")
    held(p, "T1")  # the control


def test_default_switched_off_writes_nothing():
    p = Observed("switched-off")
    p.talk()
    for value in ("off", "0", "false", "OFF"):
        p.mode(value)
        assert p.end() is None, value
    assert not (p.side / "state" / "antigravity_stop").exists(), p.decisions()


def test_default_the_end_of_a_recorded_subagent_is_recorded():
    p = Observed("child-end")
    p.spawn(ag.CHILD, parent=CONV)
    p.child_log(ag.CHILD, CONV, work=("view_file",))
    assert not p.accepted()
    assert p.end(ag.CHILD) is None
    assert len(p.accepted()) == 1, p.runs()


# ---------- AC7: the built copy ----------
def test_ac7_the_built_antigravity_hooks_hold_the_turn():
    src = hv2.copy_source("agstop_build")
    r = hv2.run([hv2.PY, "-I", str(src / "tools" / "build.py")], src)
    assert r.rc == 0, r.all
    built = src / "out" / "antigravity" / ".agents" / "harness-hooks"
    p = P("built", hooks=built)
    assert p.adapter.is_file(), p.adapter
    p.spawn(ag.CHILD, parent=CONV)
    p.child_log(ag.CHILD, CONV, work=("view_file",))
    p.stop(ag.CHILD)
    assert len(p.accepted()) == 1, p.runs()
    p.talk(edit(p.repo / "a.py"), start("T1"), say="Tests: NOT_RUN.\n" + CLAIM)
    held(p, "S1", "T1", "T2", "NOT_RUN")
    assert p.verdicts() == ["hold"] and not p.decisions()[0].get("problems"), p.decisions()
    assert "Traceback" not in p.err and "No module" not in p.err, p.err
    d = Observed("built", hooks=built)  # the same built copy as it is delivered: no variable set
    d.talk()
    d.would_hold("S1", "T1", "T2", times=2)
    registered = (built.parent / "hooks.json").read_text(encoding="utf-8")
    assert "HARNESS_ANTIGRAVITY_STOP" not in registered, registered
    d.options = ["--workspace-root", str(d.repo), "--rules-file", str(hv2.SRC / "harness" / "rules" / "CORE.md")]
    d.would_hold("T1")  # with the options of the registered hook


if __name__ == "__main__":
    sys.exit(hv2.run_all(globals(), workers=10))
