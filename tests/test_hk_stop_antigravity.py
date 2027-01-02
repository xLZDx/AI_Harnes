"""Functional tests for HK-STOP-2: Antigravity's Stop event holds a main conversation that leaves its sprint unfinished.
The adapter runs as its own process with the documented Stop payload on stdin; every case has its own project and state.
Run: python -I -X utf8 tests/test_hk_stop_antigravity.py   (HK_AG_HOOKS=<folder> runs against another adapter)"""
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
BRANCH = "sprint/s1"
CLAIM = "Выполнимых задач не осталось"
NOT_BLOCKED = {"class": "OPERATOR"}  # no cause and no time: not a valid marker
BLOCKED = {"class": "EXTERNAL", "cause": "the provider is down, HTTP 503", "at": "2027-01-02T10:00:00+00:00"}
TWO = (("T1", "todo"), ("T2", "implemented"))


def call(name, **args):
    """A tool call as the transcript records it: every value is a JSON string inside the string."""
    return {"name": name, "args": {k: json.dumps(str(v)) for k, v in args.items()}}


def edit(path):
    return call("write_file", Path=Path(path).as_posix())


def run(line):
    return call("run_command", CommandLine=line)


def start(task, verb="start"):
    return run(f'python "D:/x/.harness-tools/ledger.py" {verb} {task}')


def git(repo, *args):
    r = hv2.git(repo, *args)
    assert r.rc == 0, r.all
    return r.out


class P(ag.World):
    """A project on the sprint branch (or on main with a linked worktree) with a ledger of one sprint."""

    def __init__(self, name, tasks=TWO, state="open", linked=False, hooks=ag.HOOKS):
        super().__init__("stop-" + name, hooks)
        self.said = "do the task"
        hv2.commit(self.repo, "a.py", "x = 1\n", "a")
        if linked:
            self.wt = self.side / "wt"
            git(self.repo, "worktree", "add", "-q", "-b", BRANCH, str(self.wt))
        else:
            git(self.repo, "checkout", "-q", "-b", BRANCH)
            self.wt = self.repo
        self.ledger(tasks, state)

    def ledger(self, tasks, state="open"):
        rows = [{"id": t[0], "title": "title of " + t[0], "state": t[1], **({"blocked": t[2]} if len(t) > 2 else {})}
                for t in tasks]
        path = self.repo / ".harness" / "ledger.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"sprints": [{"id": "S1", "title": "one", "state": state, "branch": BRANCH,
                                                 "tasks": rows}]}), encoding="utf-8")

    def talk(self, *calls, say="Done for now.", conv=CONV):
        self.chat(user("do the task"), *([ag.planner(*calls)] if calls else []), say=say, conv=conv)

    def chat(self, *rows, say="Done for now.", conv=CONV):
        """A log of these rows and a final answer; the payload repeats the last operator message, as the client does."""
        self.said = [r["content"] for r in rows if r["type"] == "USER_INPUT"][-1]
        self.write_log([*rows, {**ag.FINAL, "content": say}], conv)

    def payload(self, conv=CONV, active=False, **over):
        return {"hookEventName": "Stop", "conversationId": conv, "rootConversationId": conv,
                "workspacePaths": [str(self.repo)], "transcriptPath": str(self.log_path(conv)), "cwd": str(self.repo),
                "lastUserInput": self.said, "terminationReason": "NO_TOOL_CALL", "error": "", "fullyIdle": True,
                "executionNum": 1, "continuationActive": active, **over}

    def end(self, conv=CONV, active=False, **over):
        """The reason of the hold, or None when the turn may end."""
        out = self.hook("Stop", self.payload(conv, active, **over))
        if out.get("decision") == "continue":
            assert out.get("reason"), out
            return out["reason"]
        assert out == {}, out
        return None

    def decisions(self):
        path = self.side / "state" / "antigravity_stop" / "decisions.jsonl"
        return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.is_file() else []

    def verdicts(self):
        return [d.get("verdict") for d in self.decisions()]

    def errors(self):
        return [d for d in self.decisions() if d.get("verdict") == "error"]


def user(text):
    return {"type": "USER_INPUT", "status": "DONE", "content": text}


def stops(p, n, **over):
    return [bool(p.end(**over)) for _ in range(n)]


def gate():
    """The check in this process, for its pure readers; its import writes state folders, so they are temporary ones."""
    os.environ["HARNESS_HOOK_STATE"] = str(hv2.fresh("stop-inproc"))
    return ag.load("antigravity_stop_inproc", ag.HOOKS / "antigravity_stop.py")


def held(p, *ids, **over):
    reason = p.end(**over)
    assert reason, ("the turn was released", p.decisions())
    for i in ("S1", *ids):
        assert i in reason, (i, reason)
    return reason


def released(p, **over):
    reason = p.end(**over)
    assert reason is None, ("the turn was held", reason)
    assert not p.errors(), p.errors()


# ---------- AC5: the limits (the longest sequence, so it starts first) ----------
def test_ac5_three_holds_a_new_message_counts_anew_and_ten_an_hour():
    p = P("limits")
    work = [user("do the task"), ag.planner(edit(p.wt / "a.py"))]
    p.chat(*work)

    def stop(active, **over):
        payload = p.payload(**over)
        del payload["continuationActive"]
        if active is not None:
            payload["continuationActive"] = active
        return p.hook("Stop", payload).get("decision") == "continue"

    assert [stop(a) for a in (False, None, True, False)] == [True, True, True, False]
    p.chat(*work, user("continue the sprint"))  # another USER_INPUT row
    assert [stop(a) for a in (False, False, False)] == [True] * 3, "a new operator message"
    p.ledger((("T1", "implemented"), ("T2", "implemented")))
    assert [stop(a) for a in (None, None, None)] == [True] * 3, "a changed task state"
    assert stop(True, lastUserInput="go on"), "the tenth hold of the hour"
    p.ledger(TWO)
    assert [stop(a, lastUserInput="once more") for a in (False, None)] == [False, False], "an eleventh hold in one hour"


# ---------- AC1: the rule and the built copy ----------
def test_ac1_rule_in_every_build_and_stop_runs_from_the_built_copy():
    rule = "never stop working until the current sprint is merged"
    assert rule in (hv2.SRC / "harness" / "rules" / "CORE.md").read_text(encoding="utf-8")
    src = hv2.copy_source("stop_build")
    r = hv2.run([hv2.PY, "-I", str(src / "tools" / "build.py")], src)
    assert r.rc == 0, r.all
    for rel in ("claude/CLAUDE.md", "codex/AGENTS.md", "antigravity/.agents/rules/harness.md",
                "cline/rules/harness-v2.md"):
        assert rule in (src / "out" / rel).read_text(encoding="utf-8"), rel
    size = len((src / "out" / "antigravity" / ".agents" / "rules" / "harness.md").read_bytes())
    assert size < 24000, size
    p = P("built", hooks=src / "out" / "antigravity" / ".agents" / "harness-hooks")
    assert p.adapter.is_file(), p.adapter
    p.talk(edit(p.wt / "a.py"), say=CLAIM)
    (p.wt / "a.py").write_text("x = 2\n", encoding="utf-8")
    reason = held(p, "T1", "T2")
    assert "a.py" in reason and not p.errors(), (reason, p.errors())


# ---------- AC2: the sprint the conversation worked on ----------
def test_ac2_edit_on_the_sprint_branch_holds_for_every_open_task():
    p = P("edit", (("T1", "done"), ("T2", "implemented"), ("T3", "todo"), ("T4", "verified", NOT_BLOCKED),
                   ("T5", "todo", BLOCKED)))
    p.talk(edit(p.wt / "a.py"))
    reason = held(p, "T2 [implemented]", "T3 [todo]", "T4 [verified]")
    assert "T5 [" not in reason and "T1 [" not in reason, reason


def test_ac2_linked_worktree_and_replace_tool():
    p = P("linked", linked=True)
    p.talk(call("replace_file_content", TargetFile=(p.wt / "a.py").as_posix()))
    held(p, "T1 [todo]", "T2 [implemented]")


def test_ac2_task_id_given_to_start_verify_or_review():
    p = P("ids")
    for verb in ("start", "verify", "review"):
        p.talk(start("T1", verb))
        held(p, "T1 [todo]", "T2 [implemented]")


def test_ac2_all_done_but_not_closed():
    p = P("alldone", (("T1", "done"), ("T2", "done")))
    p.talk(edit(p.wt / "a.py"))
    assert "sprint-close" in held(p)


def test_ac2_done_task_with_a_leftover_block_marker_still_needs_the_close():
    # `ledger.py verify`/`review` do not remove a marker set by `block`; only `start` does.
    p = P("leftover", (("T1", "done", BLOCKED), ("T2", "done")))
    p.talk(edit(p.wt / "a.py"))
    held(p)


def test_ac2_task_id_route_when_the_payload_cwd_is_empty():
    p = P("nocwd")
    p.talk(start("T1"))
    held(p, "T1", cwd="")


# ---------- AC3: the closing line ----------
def test_ac3_claim_beside_an_open_item_of_its_own_message():
    p = P("phrase")
    p.talk(say="Tests: NOT_RUN.\n" + CLAIM)
    reason = p.end()
    assert reason and "NOT_RUN" in reason, reason
    p.talk(say="Tests: NOT_RUN.\nNo doable tasks left")
    assert p.end(), "english closing line"
    p.talk(say="Tests: NOT_RUN.")
    released(p)  # no claim: a conversation without sprint work


def test_ac3_only_the_conversations_own_uncommitted_files():
    p = P("dirty", (("T1", "done"),), state="closed")
    hv2.commit(p.repo, "other.py", "y = 1\n", "other")
    (p.repo / "a.py").write_text("x = 2\n", encoding="utf-8")
    (p.repo / "other.py").write_text("y = 2\n", encoding="utf-8")
    p.talk(edit(p.repo / "a.py"), say=CLAIM)
    reason = p.end()
    assert reason and "a.py" in reason and "other.py" not in reason, reason
    git(p.repo, "checkout", "-q", "--", "a.py")
    released(p)  # only somebody else's change is left


def test_ac3_uncommitted_file_with_a_non_ascii_name():
    p = P("unicode", (("T1", "done"),), state="closed")
    hv2.commit(p.repo, "отчёт.py", "y = 1\n", "u")
    (p.repo / "отчёт.py").write_text("y = 2\n", encoding="utf-8")
    p.talk(edit(p.repo / "отчёт.py"), say=CLAIM)
    assert p.end(), ("released with an uncommitted own file", p.decisions())


def test_ac3_uncommitted_renamed_file():
    p = P("rename", (("T1", "done"),), state="closed")
    git(p.repo, "mv", "a.py", "b.py")
    p.talk(run("git mv a.py b.py"), edit(p.repo / "b.py"), say=CLAIM)
    assert p.end(), ("released with an uncommitted own file", git(p.repo, "status", "--porcelain"))


def test_ac3_nothing_remaining_in_other_words_is_not_an_open_item():
    p = P("noremarks")
    p.talk(say="Замечаний не осталось.\n" + CLAIM)
    released(p)


# ---------- AC4: turns that may end ----------
def test_ac4_payload_reasons_to_end():
    p = P("payload")
    p.talk(edit(p.wt / "a.py"))
    held(p)  # the control: without the change below this turn is held
    for over in ({"rootConversationId": ag.OTHER}, {"fullyIdle": False}, {"lastUserInput": "пауза"},
                 {"lastUserInput": "Стоп."}, {"lastUserInput": "<USER_REQUEST>\nстоп\n</USER_REQUEST>"},
                 {"lastUserInput": "<USER_REQUEST>пауза</USER_REQUEST>"}, {"terminationReason": "USER_CANCELED"},
                 {"terminationReason": "ERROR"}, {"error": "model request failed"}):
        assert p.end(**over) is None, over
        assert not p.errors(), (over, p.errors())
    held(p, lastUserInput="не ставь на паузу, продолжай")


def test_ac4_conversation_without_work_on_a_sprint():
    p = P("questions")
    p.talk()
    released(p)
    p.talk(run("git status"), run(f'python "D:/x/.harness-tools/ledger.py" status'), call("view_file", Path=p.wt / "a.py"))
    released(p)


def test_ac4_searching_the_history_for_a_task_trailer_is_not_work():
    p = P("grep")
    p.talk(run('git log --grep="Task: T1" --oneline'))
    released(p)


def test_ac4_reading_git_with_the_word_commit_is_not_work():
    p = P("gitread")
    p.talk(run(f"git -C {p.wt.as_posix()} rev-parse HEAD^{{commit}}"))
    released(p)


def test_ac4_own_open_subagent():
    p = P("child-open")
    p.talk(edit(p.wt / "a.py"))
    held(p)
    p.spawn(ag.CHILD, parent=CONV)
    released(p)
    assert p.verdicts() == ["hold", "let go"], ("the release for a running subagent is not logged", p.decisions())


def test_ac4_recorded_subagent_and_ac6_its_end_is_recorded():
    p = P("child")
    p.spawn(ag.CHILD, parent=CONV)
    p.child_log(ag.CHILD, CONV, work=("view_file",))
    assert not p.accepted()
    released(p, conv=ag.CHILD, active=False)
    assert len(p.accepted()) == 1, p.runs()
    p.talk(edit(p.wt / "a.py"), conv=ag.CHILD)
    released(p, conv=ag.CHILD)  # ended run: still a subagent, never held


def test_ac4_all_blocked_and_closed_sprint():
    p = P("blocked", (("T1", "todo", BLOCKED), ("T2", "implemented", BLOCKED)))
    p.talk(edit(p.wt / "a.py"))
    released(p)
    p.ledger((("T1", "done"), ("T2", "todo", BLOCKED)))
    released(p)
    p.ledger(TWO, state="closed")
    released(p)


def test_ac4_workspace_root_scope():
    p = P("scope")
    p.talk(edit(p.wt / "a.py"))
    rules = hv2.SRC / "harness" / "rules" / "CORE.md"
    p.options = ["--workspace-root", str(p.repo), "--rules-file", str(rules)]
    held(p)
    p.options = ["--workspace-root", str(p.side / "elsewhere"), "--rules-file", str(rules)]
    released(p)


def test_ac4_the_same_task_id_in_two_projects():
    a, b = P("two-a"), P("two-b")
    forms = (f'cd "{a.repo.as_posix()}" && python .harness-tools/ledger.py start T1',
             f'git -C "{a.repo.as_posix()}" commit -m "Work." -m "Task: T1"',
             f'python "{a.repo.as_posix()}/.harness-tools/ledger.py" start T1')
    for form in forms:
        b.talk(run(form))
        reason = b.end()
        assert reason and a.repo.name in reason and b.repo.name not in reason, (form, reason)
    b.talk(run("python .harness-tools/ledger.py start T1"))  # the control: no project named, so the cwd's
    reason = b.end()
    assert reason and b.repo.name in reason and a.repo.name not in reason, reason


def test_ac4_pause_and_no_edit_orders():
    p = P("orders")
    work = ag.planner(edit(p.wt / "a.py"))
    first = [user("do the task"), work]
    p.chat(*first, user("стоп"), user("почему так?"))
    released(p)  # a pause lasts over a question
    p.chat(*first, user("пауза"), user("продолжай"), work)
    held(p)
    p.chat(*first, user("Стоп, ничего не меняй"))
    released(p)
    p.chat(*first, user("не трогай X, доведи спринт до конца"))
    held(p)


def test_ac4_which_operator_messages_let_the_turn_end():
    let_go = gate()._let_go
    cases = [(["Сделай только ревью, ничего не меняй"], True),
             (["do not change any files, just finish your report"], True),
             (["не трогай ПДСС, доведи спринт до конца"], False),
             (["стоп", "ок, спасибо"], True), (["пауза", "возьми B255 в спринт"], False),
             (["stop working now"], True), (["остановись пока"], True), (["пожалуйста, остановись"], True),
             (["не останавливайся"], False), (["wait for CI and finish the sprint"], False),
             # a negated order after a pause is not an order
             (["стоп", "пока не продолжай"], True), (["стоп", "ничего не делай"], True),
             (["stop", "don't continue yet"], True), (["stop", "do not start anything"], True),
             (["стоп", "завершай спринт"], False), (["стоп", "закончите задачи"], False),
             (["стоп", "закончим спринт"], False),
             (["Review only, do not edit any files. How close are we to finishing the tasks"], True),
             (["ничего не меняй, перечисли законченные задачи"], True)]
    wrong = [(inputs, want) for inputs, want in cases if bool(let_go(inputs, True)) != want]
    assert not wrong, ("(messages, should the turn end)", wrong)


def test_ac5_long_texts_are_read_in_time():
    g = gate()
    p = P("long")
    slow = []

    def timed(name, fn):
        began = time.perf_counter()
        fn()
        took = time.perf_counter() - began
        if took >= 2:
            slow.append((name, round(took, 1)))

    for start_of in ("close the ", "закончи "):
        timed(start_of + "-*20000", lambda: g._let_go([start_of + "-" * 20000], True))
    for name, text in (("newlines", "\n" * 20000), ("D:/", "D:/" * 20000)):
        # the tail makes the command one of the ledger, so that the folder patterns read the long text too
        for tail in ("", " python ledger.py start T1", " git commit -m x"):
            p.talk(run(text + tail))
            timed(name + tail, lambda: g.read_log(str(p.log_path(CONV))))
    assert not slow, ("(input, seconds)", slow)


def test_ac4_the_folder_a_commit_belongs_to():
    read_log = gate().read_log
    p = P("commit-folder")
    wt, other = "D:/x/wt", "D:/x/other"
    wrong = []
    for line in (f'git -C {wt} commit -m "Refuse git commit without a trailer" -m "Task: X-1"',
                 f'git -C {other} status; cd {wt}; git commit -m "Task: X-1"'):
        p.talk(run(line))
        facts = read_log(str(p.log_path(CONV)))
        if facts["commits"] != [wt] or set(facts["ids"]) != {("X-1", wt)}:
            wrong.append((line, facts["commits"], facts["ids"]))
    assert not wrong, ("(command, commit folders, ids)", wrong)


def test_ac4_three_subagents_in_one_call_and_an_old_spawn():
    read_log = gate().read_log
    p = P("three-children")
    specs = [{"TypeName": "code-reviewer", "Role": "r", "Prompt": "p"}] * 3
    spawn = ag.planner({"name": "invoke_subagent", "args": {"Subagents": json.dumps(specs)}})  # a list is its JSON text
    a, b, c = (f"{n * 8}-cccc-4ccc-8ccc-{n * 12}" for n in "567")

    def waits(*extra, row=spawn):
        p.chat(user("do the task"), row, *extra)
        return read_log(str(p.log_path(CONV)))["waits"]

    def sent(sender):
        return ag.system(f"[Message] timestamp=2027-01-02T10:00:00Z sender={sender} priority=MESSAGE_PRIORITY_LOW content=ok")

    got = [waits(), waits(sent(a)), waits(sent(a), sent(b), sent(a)), waits(sent(a), sent(b), sent(c))]
    assert got == [True, True, True, False], got

    def at(age):
        return {**spawn, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age))}

    assert [waits(row=at(29 * 60)), waits(row=at(31 * 60))] == [True, False]
    # the same through the hook: still waiting, then held
    p.talk(edit(p.wt / "a.py"))
    p.chat(user("do the task"), ag.planner(edit(p.wt / "a.py")), spawn, sent(a), sent(b))
    released(p)
    p.chat(user("do the task"), ag.planner(edit(p.wt / "a.py")), spawn, sent(a), sent(b), sent(c))
    held(p)


def test_ac5_the_hooks_own_words_as_a_user_row_do_not_restart_the_count():
    p = P("own-words")
    work = [user("do the task"), ag.planner(edit(p.wt / "a.py"))]
    p.chat(*work)
    reason = held(p)
    assert stops(p, 2) == [True, True]
    p.chat(*work, user(reason))  # the log and lastUserInput now end with the hold itself
    assert p.end() is None, ("the count started anew", p.decisions()[-1])


def test_ac5_an_empty_or_rowless_log_is_incomplete_never_pass():
    def check(kind):
        p = P("log-" + kind)
        p.write_log([ag.ASK], CONV)
        p.log_path(CONV).write_bytes(b"" if kind == "empty" else b"\x00\xff not a row\n{cut")
        assert p.end() is None
        assert p.verdicts() == ["incomplete"], (kind, p.decisions())

    ag.each(("empty", "rowless"), check)


def test_ac4_git_c_of_another_project_before_the_ledger_call():
    a, b = P("reads-a"), P("reads-b")
    a.talk(run(f'git -C "{b.repo.as_posix()}" log -1; python .harness-tools/ledger.py start T1'))
    reason = a.end()
    assert reason and a.repo.name in reason and b.repo.name not in reason, reason


def test_ac4_a_question_and_a_waiting_agent():
    p = P("question")
    work = ag.planner(edit(p.wt / "a.py"))
    p.chat(user("do the task"), work, user("что в спринте?"))
    released(p)
    p.chat(user("что в спринте?"), work)
    held(p)
    spawn = ag.planner(call("invoke_subagent", TypeName="code-reviewer"))
    p.chat(user("do the task"), work, spawn)
    released(p)
    message = f"[Message] timestamp=2027-01-02T10:00:00Z sender={ag.CHILD} priority=MESSAGE_PRIORITY_LOW content=done"
    p.chat(user("do the task"), work, spawn, ag.system(message))
    held(p)


def test_ac4_a_blocker_named_in_the_message():
    def check(case):
        name, tasks, say, want = case
        p = P("blocker-" + name, tasks)
        p.talk(edit(p.wt / "a.py"), say=say)
        got = stops(p, len(want))
        assert got == want, (name, got)

    ag.each((("alldone", (("T1", "done"), ("T2", "done")), "Блокеры: EXTERNAL - GitHub HTTP 503", [True, False]),
             ("external", TWO, "Блокеры: EXTERNAL - GitHub HTTP 503", [True, True, True, False]),
             ("operator", TWO, "Блокеры: OPERATOR - нужен пароль оператора", [True, False])), check)


# ---------- AC5: limits, errors, parallel conversations ----------
def test_ac5_a_changed_last_user_input_alone_counts_anew():
    p = P("lastinput")
    p.talk(edit(p.wt / "a.py"))
    assert stops(p, 4, lastUserInput="продолжай") == [True, True, True, False]
    assert p.end(lastUserInput="доведи спринт до конца"), ("a changed lastUserInput did not start the count anew",
                                                           p.decisions()[-1])
    # a new message that is not in the log yet starts a turn without work
    assert p.end(lastUserInput="Объясни архитектуру") is None, p.decisions()[-1]


def test_ac5_a_new_commit_is_progress():
    def check(kind):  # the repository is known from an edit, or only from the task id and `git commit`
        p = P("commit-" + kind)
        p.talk(*([edit(p.wt / "a.py")] if kind == "edit" else [start("T1"), run("git commit -m work")]))
        assert stops(p, 4) == [True, True, True, False], kind
        hv2.commit(p.wt, "b.py", "z = 1\n", "b")
        assert p.end(), (kind, "a new commit did not count as progress")

    ag.each(("edit", "task-id"), check)


def test_ac5_git_that_cannot_answer_is_incomplete_never_pass():
    def check(kind):
        p = P("nogit-" + kind, TWO, state="closed" if kind == "index" else "open")
        p.talk(edit(p.wt / "a.py"), say=CLAIM)
        (p.wt / "a.py").write_text("x = 2\n", encoding="utf-8")
        if kind == "path":
            empty = p.side / "empty"
            empty.mkdir()
            p.env["PATH"] = str(empty)
        elif kind == "config":
            bad = p.side / "bad.gitconfig"
            bad.write_text("[broken\n", encoding="utf-8")
            p.env["GIT_CONFIG_GLOBAL"] = str(bad)
        else:
            (p.repo / ".git" / "index").write_bytes(b"junk" * 20)  # only `git status` fails
        assert p.end() is None, kind
        verdicts = [d["verdict"] for d in p.decisions()]
        assert verdicts == ["incomplete"], (kind, p.decisions())

    ag.each(("path", "config", "index"), check)


def test_ac5_damaged_agent_state_and_ambiguous_workspace_are_errors():
    p = P("damaged")
    p.talk(edit(p.wt / "a.py"))
    rules = hv2.SRC / "harness" / "rules" / "CORE.md"
    p.options = ["--workspace-root", str(p.repo), "--rules-file", str(rules)]
    assert p.end(workspacePaths=["relative/folder"], cwd="") is None
    assert len(p.errors()) == 1, p.decisions()
    active = p.side / "state" / "agents" / "active.json"
    active.parent.mkdir(parents=True, exist_ok=True)
    active.write_text("{damaged", encoding="utf-8")
    assert p.end() is None  # World.hook asserts exit 0 and a JSON object
    assert len(p.errors()) == 2, p.decisions()


def test_ac5_broken_ledger_and_unreadable_transcript_end_the_turn_with_an_error_entry():
    p = P("broken")
    p.talk(edit(p.wt / "a.py"))
    (p.repo / ".harness" / "ledger.json").write_text("{not json", encoding="utf-8")
    assert p.end() is None
    assert len(p.errors()) == 1, p.decisions()
    p.ledger(TWO)
    assert p.end(transcriptPath=str(p.side / "no-such.jsonl")) is None
    assert len(p.errors()) == 2, p.decisions()


def test_ac5_broken_count_file_gives_a_fresh_count():
    p = P("count")
    p.talk(edit(p.wt / "a.py"))
    assert p.end()
    (count,) = (p.side / "state" / "antigravity_stop").glob("*.json")
    for junk in ("{broken", "[]", '{"same": "x"}'):
        count.write_text(junk, encoding="utf-8")
        assert p.end(active=True), junk
    count.unlink()
    count.mkdir()  # it cannot be read or written
    assert p.end(active=True) is None and p.errors(), p.decisions()


def test_ac5_parallel_conversations_keep_their_own_counts():
    p = P("parallel")
    convs = (CONV, ag.OTHER)
    for c in convs:
        p.talk(edit(p.wt / "a.py"), conv=c)
    got = {c: [] for c in convs}
    for i in range(4):
        procs = {c: subprocess.Popen([ag.PY, "-I", "-X", "utf8", str(p.adapter), "Stop"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=p.env) for c in convs}
        for c, proc in procs.items():  # both are running before either gets its payload
            proc.stdin.write(json.dumps(p.payload(c, active=i > 0)).encode("utf-8"))
            proc.stdin.close()
        for c, proc in procs.items():
            out, err = proc.stdout.read(), proc.stderr.read()
            assert proc.wait(60) == 0, err
            got[c].append(json.loads(out).get("decision") == "continue")
    assert got == {c: [True, True, True, False] for c in convs}, got
    assert not p.errors(), p.errors()


# ---------- GPT-PM F01..F04: whose words decide, what is work, failed git calls ----------
def wrong_ends(messages, want):
    """The messages for which "the turn may end" is not `want`, in a conversation that did work in this turn."""
    g = gate()
    return [m for m in messages if bool(g._let_go([g._request(m)], True)) != want]


def test_f01_listed_pauses_and_orders():
    assert not (w := wrong_ends(["Stop after this commit.", "Please stop for the rest of today.",
                                 "For now, stop working.", "Остановись после этого коммита", "на сегодня хватит",
                                 "Стоп, продолжим завтра"], True)), ("not taken as a pause", w)
    assert not (w := wrong_ends(["do not stop", "не останавливайся", "stop the server and continue the sprint",
                                 "wait for CI and finish the sprint"], False)), ("taken as a pause", w)


def test_f01_other_ordinary_ways_to_say_stop():
    assert not (w := wrong_ends([
        "Стой", "Остановись уже.", "Немедленно остановись", "ничего не делай", "Больше ничего не делай",
        "Не надо продолжать", "Можешь остановиться.", "Stop it.", "Stop right now.", "Stop immediately.",
        "You can stop now.", "I want you to stop.", "Don't do anything else."], True)), ("not taken as a pause", w)


def test_f01_a_stop_that_follows_an_order_in_the_same_message():
    assert not (w := wrong_ends(["Доделай HK-STOP-2 и остановись", "Исправь это, потом стоп",
                                 "Finish this task and then stop.", "Fix the test, then stop for today."],
                                True)), ("the stop is lost behind the order", w)


def test_f01_words_that_are_no_pause():
    assert not (w := wrong_ends(["Остановись на втором варианте", "Don't work on main directly, use a branch"],
                                False)), ("taken as a pause", w)


def test_f02_listed_orders_and_questions():
    orders = gate().orders
    for text in ("продолжай", "finish the HK-STOP-2 tasks", "закончи, пожалуйста, текущий спринт"):
        assert orders(text)[1], text
    for text in ("Explain the architecture of this repository.", "Summarize the current implementation.",
                 "Explain how to continue the sprint", "дай репорт"):
        assert orders(text) == ("", False), text
    for text, want in (("исправь опечатку в README", ("order", False)),
                       ("Доделай HK-STOP-2 и остановись", ("pause", False)),
                       ("stop the server and continue the sprint", ("order", True)),
                       ("продолжай завтра", ("", False))):
        assert orders(text) == want, (text, orders(text), want)


def test_f02_other_ordinary_orders_to_go_on():
    orders = gate().orders
    missed = [t for t in ("Давай продолжим спринт", "Доделывайте спринт", "Заканчивай спринт",
                          "Сначала доделай задачи", "Carry on with the sprint.", "Let's continue.",
                          "I want you to finish the sprint.",
                          "Finish the sprint today so we can release tomorrow.") if not orders(t)[1]]
    assert not missed, ("not taken as an order to go on", missed)


def test_f02_the_current_request_decides_end_to_end():
    p = P("request")
    earlier = [user("continue the sprint"), ag.planner(edit(p.wt / "a.py"))]
    wrong = []
    for text in ("Explain the architecture of this repository.", "Summarize the current implementation.",
                 "Explain how to continue the sprint", "дай репорт"):
        p.chat(*earlier, user(text), say="Tests: NOT_RUN.\n" + CLAIM)
        if p.end() is not None:
            wrong.append(("held", text))
    for text in ("продолжай", "finish the HK-STOP-2 tasks", "закончи, пожалуйста, текущий спринт"):
        p.chat(*earlier, user(text))
        reason = p.end()
        if not reason or "S1" not in reason:
            wrong.append(("released", text))
    other = hv2.mk_repo("stop-readme")
    fix = user("исправь опечатку в README")
    p.chat(*earlier, fix, ag.planner(edit(other / "README.md")))
    if p.end() is not None:
        wrong.append(("held", "an edit in another repository"))
    p.chat(*earlier, fix, ag.planner(edit(p.wt / "a.py")))
    if p.end() is None:
        wrong.append(("released", "an edit on sprint/s1 in this turn"))
    assert not wrong and not p.errors(), (wrong, p.errors())


NO_WORK = ("echo 'python D:/x/.harness-tools/ledger.py start T1'",
           "Write-Output 'git commit -m \"Task: T1\"'",
           'echo "git commit -m done"',
           "git status  # python ledger.py start T1",
           "cat > notes.md <<'EOF'\npython ledger.py start T1\ngit commit -m \"Task: T1\"\nEOF",
           'git log --grep="Task: T1"')


def test_f03_quoted_printed_and_commented_commands_are_no_work():
    work_of = gate().work_of
    wrong = [(c, work_of(c)) for c in NO_WORK if work_of(c)]
    assert not wrong, wrong


def test_f03_real_forms_are_work():
    work_of = gate().work_of
    led = "D:/x/.harness-tools/ledger.py"
    one = [("T1", "D:/x", False)]
    commit = [("T1", "D:/x", True)]
    cases = [(f"python {led} start T1", one),
             (f'& python "{led}" start T1', one),
             (f"env A=1 python {led} verify T1 --result pass", one),
             (f"timeout 60 python -X utf8 {led} review T1", one),
             ("cd D:/x && python .harness-tools/ledger.py start T1", one),
             ('git -C D:/x commit -m "Work." -m "Task: T1"', commit),
             ('cd D:/x; git commit -m "Work." -m "Task: T1"', commit),
             ("cd D:/x && git commit -F - <<'EOF'\nWork.\n\nTask: T1\nEOF", commit),
             ('cd D:/x && git commit -m "$(cat <<\'EOF\'\nWork.\n\nTask: T1\nEOF\n)"', commit),
             ('git -C D:/a commit -m "One." -m "Task: A-1" && git -C D:/b commit -m "Two." -m "Task: B-1"',
              [("A-1", "D:/a", True), ("B-1", "D:/b", True)])]
    wrong = []
    for command, want in cases:
        got = [(i, place.replace("\\", "/"), c) for i, place, c in work_of(command)]
        if got != want:
            wrong.append((command, got))
    assert not wrong, wrong


def test_f03_end_to_end():
    p = P("workof")
    p.talk(*[run(c) for c in NO_WORK])
    released(p)
    for command in (f'& python "{p.repo.as_posix()}/.harness-tools/ledger.py" start T1',
                    f"cd '{p.repo.as_posix()}' && git commit -F - <<'EOF'\nWork.\n\nTask: T1\nEOF"):
        p.talk(run(command))
        held(p, "T1")


SHIM = """import subprocess, sys
sys.path.insert(0, sys.argv[1])
import _agentio, antigravity_adapter
real = _agentio.run_git
def fake(args, cwd=None, timeout=None):
    if list(args)[-2:] == ["rev-parse", "HEAD"]:
        return subprocess.CompletedProcess(args, 128, "", "fatal: ambiguous argument 'HEAD': unknown revision")
    return real(args, cwd=cwd, timeout=timeout)
_agentio.run_git = fake
sys.exit(antigravity_adapter.main(["Stop"]))
"""


def test_f04_a_failed_head_or_branch_lookup_is_a_problem():
    def check(kind):
        p = P("head-" + kind)
        p.talk(start("T1") if kind == "id" else edit(p.wt / "a.py"))
        if kind == "fake":
            shim = p.side / "shim.py"
            shim.write_text(SHIM, encoding="utf-8")
            r = subprocess.run([ag.PY, "-I", "-X", "utf8", str(shim), str(ag.HOOKS)], input=json.dumps(p.payload()),
                               capture_output=True, text=True, encoding="utf-8", env=p.env, timeout=60)
            assert r.returncode == 0 and json.loads(r.stdout).get("decision") == "continue", (r.stdout, r.stderr)
        else:
            (p.repo / ".git" / "refs" / "heads" / "sprint" / "s1").write_text("junk\n", encoding="utf-8")
            assert bool(p.end()) == (kind == "id"), (kind, p.decisions())
        last = p.decisions()[-1]
        assert last["verdict"] == ("incomplete" if kind == "edit" else "hold"), (kind, last)
        assert any("git rev-parse" in x for x in last.get("problems") or []), (kind, last)

    ag.each(("edit", "id", "fake"), check)


def test_f04_a_folder_outside_git_is_no_problem():
    p = P("outside")
    p.talk(edit(p.side / "note.txt"))
    released(p)
    last = p.decisions()[-1]
    assert last["verdict"] == "pass" and not last.get("problems"), last


def test_f01_long_operator_messages_are_read_in_time():
    g = gate()
    slow = []
    for name, unit in (("blanks", " "), ("please", "please "), ("dash", "-")):
        for start_of in ("x", "stop "):
            began = time.perf_counter()
            g._let_go([g._request(start_of + unit * 20000 + "x")], True)
            took = time.perf_counter() - began
            if took >= 4:
                slow.append((start_of + " + 20000 x " + name, round(took, 1)))
    assert not slow, ("(input, seconds)", slow)


# ---------- reviews of dee3da9: wrapped commands, later orders, unread commands, damaged repositories, let-go lines ----------
def test_work_of_blocks_shells_substitutions_and_assignments():
    work_of = gate().work_of
    led = ".harness-tools/ledger.py"
    cases = [('git add -A; if ($?) { git commit -m "x" -m "Task: HK-1" }', [("HK-1", "", True)]),
             (f"if ($?) {{ python {led} verify S1-T1 }}", [("S1-T1", "", False)]),
             ('cmd /c "cd /d D:/repo && git commit -m x"', [("", "D:/repo", True)]),
             ('powershell -Command "cd D:/repo; git commit -m x"', [("", "D:/repo", True)]),
             (f'bash -lc "cd D:/repo && python {led} start HK-1"', [("HK-1", "D:/repo", False)]),
             (f"$out = python {led} verify HK-1 --by x", [("HK-1", "", False)]),
             (f'echo "$(python {led} start HK-1)"', [("HK-1", "", False)]),
             ("git commit -m 'don'\\''t' && python tools/ledger.py verify S1-T1",
              [("", "", True), ("S1-T1", "", False)]),
             ('bash -c "echo git commit"', []),
             ('if (Test-Path x) { echo "git commit -m y" }', [])]
    wrong = []
    for command, want in cases:
        got = sorted((i, place.replace("\\", "/"), c) for i, place, c in work_of(command))
        if got != sorted(want):
            wrong.append((command, got))
    assert not wrong, wrong


def test_orders_after_a_pause_and_reports_are_no_go_on():
    g = gate()
    assert g.orders("можешь продолжать") == ("order", True)
    assert not g._let_go(["стоп", "можешь продолжать"], True)
    for text in ("Доделай этот спринт, но не надо продолжать следующий",
                 "finish the sprint, do not go on to the next one"):
        assert g.orders(text) == ("order", True), (text, g.orders(text))
        assert not g._let_go([text], True), text
    for text in ("сделай краткую сводку по спринту", "do a summary of all tasks, don't change anything",
                 "закончи отчёт по спринту", "сделай отчёт по спринту, ничего не меняй"):
        assert not g.orders(text)[1], (text, g.orders(text))
    assert g._let_go(["сделай отчёт по спринту, ничего не меняй"], True) == "no-edit order"


RAISE_SHIM = """import sys
sys.path.insert(0, sys.argv[1])
import rules_gate, antigravity_adapter
def broken(*args, **kwargs):
    raise ValueError("boom")
rules_gate.shell_text = broken
sys.exit(antigravity_adapter.main(["Stop"]))
"""


def test_an_unread_command_is_a_problem_and_the_check_goes_on():
    def check(case):
        name, said, with_edit = case
        p = P("unread-" + name)
        p.talk(*([edit(p.wt / "a.py")] if with_edit else []), run("git commit -m x"))
        shim = p.side / "shim.py"
        shim.write_text(RAISE_SHIM, encoding="utf-8")
        r = subprocess.run([ag.PY, "-I", "-X", "utf8", str(shim), str(ag.HOOKS)],
                           input=json.dumps(p.payload(lastUserInput=said)), capture_output=True, text=True,
                           encoding="utf-8", env=p.env, timeout=60)
        assert r.returncode == 0, r.stderr
        last = p.decisions()[-1]
        assert (json.loads(r.stdout).get("decision") == "continue") == with_edit, (name, last)
        assert last["verdict"] == ("hold" if with_edit else "incomplete"), (name, said, last)
        assert any("was not read" in x for x in last.get("problems") or []), (name, last)

    ag.each((("edit", "продолжай", True), ("only-go-on", "продолжай", False), ("only-order", "do the task", False)), check)


def test_a_git_file_that_points_nowhere_is_a_problem():
    p = P("gone-gitdir")
    broken = p.side / "broken"
    broken.mkdir()
    (broken / ".git").write_text(f"gitdir: {(p.side / 'deleted').as_posix()}\n", encoding="utf-8")
    p.talk(edit(broken / "a.py"))
    assert p.end() is None
    last = p.decisions()[-1]
    assert last["verdict"] == "incomplete" and any("broken" in x for x in last.get("problems") or []), last


def test_an_unfinished_turn_writes_a_let_go_line_and_a_subagent_stays_silent():
    p = P("letgo-line")
    p.talk(edit(p.wt / "a.py"))
    payload = p.payload()
    del payload["fullyIdle"]
    assert p.hook("Stop", payload) == {}
    assert p.end(terminationReason="USER_CANCELED") is None
    assert p.verdicts() == ["let go", "let go"], p.decisions()
    assert p.end(rootConversationId=ag.OTHER) is None
    p.spawn(ag.CHILD, parent=CONV)
    p.talk(edit(p.wt / "a.py"), conv=ag.CHILD)
    assert p.end(ag.CHILD) is None and p.end(ag.CHILD, terminationReason="ERROR") is None
    assert p.verdicts() == ["let go", "let go"], ("a subagent wrote a line", p.decisions())


# ---------- last review: later pauses, go-on orders with report words, PowerShell forms, unreadable nesting ----------
def test_last_pauses_and_go_on_orders():
    g = gate()
    wrong = [("not a pause", t) for t in ("finish the task, then stop until next Monday",
                                           "доделай задачу и стоп до следующей недели",
                                           "finish this task, then stop before the next one",
                                           "закончи эту задачу и остановись перед следующей")
             if g._let_go([t], True) != "paused"]
    for text in ("исправь тест и продолжай другие задачи", "finish all open tasks from the backlog list",
                 "закончи спринт до итогового ревью", "не меняй тесты, закончи задачу по статусу сервера"):
        if g.orders(text) != ("order", True) or g._let_go([text], True):
            wrong.append(("not a go-on order", text, g.orders(text), g._let_go([text], True)))
    wrong += [("taken as go-on", t) for t in ("закончи отчёт по спринту", "finish the sprint report") if g.orders(t)[1]]
    assert not wrong, wrong


def test_last_powershell_blocks_and_quoted_text():
    work_of = gate().work_of
    led = ".harness-tools/ledger.py"
    cases = [('if ($?) {git commit -m "Do it" -m "Task: HK-1"}', [("HK-1", "", True)]),
             (f"try {{python {led} verify HK-1}} catch {{}}", [("HK-1", "", False)]),
             (f"$o=python {led} verify HK-2", [("HK-2", "", False)])]
    if os.name == "nt":  # in bash a backtick inside double quotes runs the command
        cases += [(f'Write-Output "then run `python {led} start HK-1` yourself"', []),
                  ("@'\nit's written down:\ngit commit -m \"Task: HK-1\"\n'@ | Set-Content notes.md", [])]
    wrong = [(c, got) for c, want in cases if (got := work_of(c)) != want]
    assert not wrong, wrong


NESTED = "echo $(echo $(echo $(echo $(echo $(echo $(git commit -m x))))))"


def test_last_six_nested_substitutions_are_incomplete():
    work_of = gate().work_of
    try:
        got = work_of(NESTED)
    except Exception:  # noqa: BLE001  which one is not part of the contract
        pass
    else:
        raise AssertionError(("work_of did not raise", got))
    wrong = []
    for said in ("продолжай", "do the task"):
        p = P("nested")
        p.talk(run(NESTED))
        assert p.end(lastUserInput=said) is None
        last = p.decisions()[-1]
        if last["verdict"] != "incomplete" or not any("was not read" in x for x in last.get("problems") or []):
            wrong.append((said, last))
    assert not wrong, wrong


def test_last_a_message_that_quotes_the_logged_order_is_a_new_turn():
    p = P("quoted-order")
    p.chat(user("продолжай"), ag.planner(edit(p.wt / "a.py")))
    held(p)
    released(p, lastUserInput="объясни, что значит продолжай")


# ---------- review of 4c6d5d4: "finish this one, not the next one", braces glued to a condition ----------
def test_4c6d5d4_finish_this_task_and_take_no_other_is_a_pause():
    g = gate()
    wrong = [(t, g.orders(t)) for t in ("закончи эту задачу, не начинай следующую задачу",
                                        "закончи задачу и не продолжай следующую",
                                        "закончи задачу HK-STOP-1, не продолжай другие задачи",
                                        "finish this task, then do not continue to the next task",
                                        "finish this task, don't start another one",
                                        "finish task 1. Do not continue with the other tasks")
             if g._let_go([t], True) != "paused"]
    assert not wrong, ("(message, orders): not a pause", wrong)


def test_4c6d5d4_finish_the_sprint_and_take_no_other_stays_a_go_on_order():
    g = gate()
    wrong = [(t, g.orders(t), g._let_go([t], True))
             for t in ("закончи этот спринт, не начинай следующий",
                       "finish the sprint, don't start the next sprint",
                       "finish this sprint, do not go on to the next one",
                       "закончи все задачи спринта, не начинай следующий спринт")
             if g.orders(t) != ("order", True) or g._let_go([t], True)]
    assert not wrong, ("(message, orders, let go): not a go-on order", wrong)
    wrong = [(t, g.orders(t)) for t in ("complete the status report for the sprint, change nothing",
                                        "заверши список открытых задач") if g.orders(t)[1]]
    assert not wrong, ("taken as a go-on order", wrong)


def test_4c6d5d4_a_brace_glued_to_its_condition():
    work_of = gate().work_of
    cases = [('if($?){git commit -m "x" -m "Task: A"}', [("A", "", True)]),
             ('if ($?){git commit -m "x" -m "Task: T-1"}', [("T-1", "", True)]),
             ('if ($?){ git commit -m "Task: B" }', [("B", "", True)])]
    wrong = [(c, got) for c, want in cases if (got := work_of(c)) != want]
    assert not wrong, wrong


# ---------- the rule for "do this, and a ban or a stop after it", as a matrix ----------
# A ban on a sprint leaves the order standing; a ban on a task is a stop; a ban with a bare "next one" is about what the
# order is about: after an order for a sprint it leaves the order, else it is a stop. A stop after an order is a pause.
ORDERS = {"ru": {"": ("продолжай", "доделай всё"),
                 "task": ("закончи эту задачу", "доделай задачу HK-STOP-1"),
                 "sprint": ("закончи этот спринт", "доведи спринт до конца", "закончи все задачи спринта")},
          "en": {"": ("continue", "finish all"),
                 "task": ("finish this task", "complete the task"),
                 "sprint": ("finish the sprint", "finish all tasks of the sprint")}}
JOINERS = {"ru": (", ", ". ", " и "), "en": (", ", ". ", " and ", ", then ")}
BANS = {"ru": ("не начинай", "не бери", "не продолжай", "не надо начинать", "не переходи на"),
        "en": ("do not start", "don't take", "do not continue to", "don't go on to")}
OBJECTS = {"ru": {"sprint": ("следующий спринт", "другой спринт"), "task": ("следующую задачу", "другие задачи"),
                  "bare": ("следующую", "следующий")},
           "en": {"sprint": ("the next sprint", "another sprint"), "task": ("the next task", "other tasks"),
                  "bare": ("the next one", "another one")}}
STOPS = {"ru": (" и остановись", ", потом стоп", ". На сегодня хватит"), "en": (", then stop", " and stop here")}


def matrix():
    """(message, expected orders()) of every combination; the parts of one message are of one language."""
    for lang, groups in ORDERS.items():
        for about, orders in groups.items():
            for order in orders:
                yield order, ("order", True)
                for stop in STOPS[lang]:
                    yield order + stop, ("pause", False)
                for joiner in JOINERS[lang]:
                    for ban in BANS[lang]:
                        for kind, objects in OBJECTS[lang].items():
                            stands = kind == "sprint" or (kind == "bare" and about == "sprint")
                            for obj in objects:
                                yield f"{order}{joiner}{ban} {obj}", ("order", True) if stands else ("pause", False)


def test_matrix_of_orders_bans_and_stops():
    g = gate()
    cases = list(matrix())
    wrong = [(text, got, want) for text, want in cases if (got := g.orders(g._request(text))) != want]
    if os.environ.get("HK_STOP_MATRIX"):
        Path(os.environ["HK_STOP_MATRIX"]).write_text(
            json.dumps({"total": len(cases), "wrong": wrong}, ensure_ascii=False), encoding="utf-8")
    assert not wrong, (f"{len(wrong)} of {len(cases)} combinations", wrong[:20])


if __name__ == "__main__":
    sys.exit(hv2.run_all(globals(), workers=10))
