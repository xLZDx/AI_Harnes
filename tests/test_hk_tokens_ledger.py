"""HK-TOKENS.2 (tools/ledger.py with tools/usage.py): session on events, attribution to tasks, repeat, loss, concurrency."""
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

_s = importlib.util.spec_from_file_location("hk_tokens_fixtures", Path(__file__).resolve().parent / "hk_tokens_fixtures.py")
f = importlib.util.module_from_spec(_s)
_s.loader.exec_module(f)
h = f.h


def _task_total(r, tid):
    return h.task(r, tid)["tokens"]["by_role"]


def _rest(r):
    return h.load_ledger(r)["tokens_unassigned"]["by_role"]


def _usage(r, cfg):
    res = h.ledger(r, "usage", env=cfg.env())
    assert res.rc == 0, res.all
    return res


def _events(r, kind):
    return [e for e in h.load_ledger(r)["events"] if e["kind"] == kind]


def _start_and_commit(env):
    r = h.mk_repo("hk_ev")
    h.setup_tasks(r, 1, run=h.ledger_in)
    assert h.ledger(r, "start", "S1-T1", env=env).rc == 0
    h.commit(r, "a.py", "x=1\n", "x", "Task: S1-T1")
    res = h.ledger(r, "commit-hook", env=env)
    assert res.rc == 0, res.all
    return _events(r, "start") + _events(r, "commit")


def test_start_and_commit_events_carry_session_and_client():
    events = _start_and_commit({"CLAUDE_CODE_SESSION_ID": "sess-1", "CLAUDECODE": "1"})
    assert [(e["kind"], e.get("session"), e.get("client")) for e in events] == [
        ("start", "sess-1", "claude-code"), ("commit", "sess-1", "claude-code")]


def test_events_omit_what_the_client_does_not_name():
    for env, client in (({}, None), ({"CLAUDECODE": "1"}, "claude-code"), ({"CODEX_THREAD_ID": "t1"}, "codex")):
        events = _start_and_commit(env)
        assert len(events) == 2
        for e in events:
            assert "session" not in e, (env, e)
            assert e.get("client") == client, (env, e)
            assert client or "client" not in e, e


def _two_tasks():
    """One session: T1 started 10:00, verified 11:00; T2 started 12:00, review accepted 13:00."""
    cfg = f.Cfg()
    r = f.mk_ledger("hk_two", [
        f.start("S1-T1", "10:00:00", "s1"),
        {"at": f.at("11:00:00"), "kind": "verify", "task": "S1-T1", "result": "pass", "session": "s1"},
        f.start("S1-T2", "12:00:00", "s1"),
        {"at": f.at("13:00:00"), "kind": "review", "task": "S1-T2", "result": "accepted", "session": "s1"},
    ])
    cfg.main("s1", [f.row("before", "09:00:00", 1), f.row("t1a", "10:00:00", 10), f.row("t1b", "10:59:59", 20),
                    f.row("between", "11:30:00", 100), f.row("t2", "12:30:00", 1000), f.row("after", "14:00:00", 10000)])
    return r, cfg


def test_two_tasks_of_one_session_get_only_their_own_requests():
    r, cfg = _two_tasks()
    _usage(r, cfg)
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(30, 0, 0, 0)}}
    assert _task_total(r, "S1-T2") == {"main": {"m-main": f.tok(1000, 0, 0, 0)}}
    assert _rest(r) == {"main": {"m-main": f.tok(10101, 0, 0, 0)}}  # 1 + 100 + 10000
    assert h.task(r, "S1-T1")["tokens"]["complete"] and h.task(r, "S1-T2")["tokens"]["complete"]


def test_next_start_ends_the_window_of_an_unfinished_task_and_subagent_follows_its_start():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_next", [f.start("S1-T1", "10:00:00", "s1"), f.start("S1-T2", "12:00:00", "s1")])
    cfg.main("s1", [f.row("a", "11:00:00", 1), f.row("b", "12:30:00", 2)])
    cfg.sub("s1", "x", [f.row("x1", "11:50:00", 40), f.row("x2", "12:40:00", 50)], role="e2e-runner")
    _usage(r, cfg)
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(1, 0, 0, 0)},
                                       "e2e-runner": {"m-main": f.tok(90, 0, 0, 0)}}
    assert _task_total(r, "S1-T2") == {"main": {"m-main": f.tok(2, 0, 0, 0)}}


def test_block_closes_the_window():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_block", [f.start("S1-T1", "10:00:00", "s1"),
                                 {"at": f.at("11:00:00"), "kind": "block", "task": "S1-T1", "session": "s1"}])
    cfg.main("s1", [f.row("a", "10:30:00", 1), f.row("b", "11:30:00", 2)])
    _usage(r, cfg)
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(1, 0, 0, 0)}}
    assert _rest(r) == {"main": {"m-main": f.tok(2, 0, 0, 0)}}


def test_collecting_twice_gives_the_same_totals():
    r, cfg = _two_tasks()
    _usage(r, cfg)
    first = h.load_ledger(r)
    _usage(r, cfg)
    second = h.load_ledger(r)
    for d in (first, second):
        d["tokens_unassigned"].pop("collected_at")
        for t in d["sprints"][0]["tasks"]:
            t["tokens"].pop("collected_at")
    assert first == second


def test_resumed_session_repeating_messages_is_counted_once():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_resume", [f.start("S1-T1", "10:00:00", "s1"), f.start("S1-T1", "11:00:00", "s2")])
    cfg.main("s1", [f.row("a", "10:30:00", 5)])
    cfg.main("s2", [f.row("a", "10:30:00", 5), f.row("b", "11:30:00", 7)])
    _usage(r, cfg)
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(12, 0, 0, 0)}}


def test_manual_counts_survive_collection_and_manual_record_keeps_collected():
    r, cfg = _two_tasks()
    assert h.ledger(r, "tokens", "S1-T1", "--code", "5", "--tests", "6", "--docs", "7").rc == 0
    _usage(r, cfg)
    t = h.task(r, "S1-T1")["tokens"]
    assert (t["code"], t["tests"], t["docs"]) == (5, 6, 7)
    assert h.ledger(r, "tokens", "S1-T1", "--code", "8", "--tests", "9", "--docs", "1").rc == 0
    t2 = h.task(r, "S1-T1")["tokens"]
    assert t2["by_role"] == t["by_role"] and t2["code"] == 8


def _verify_and_close(r, cfg):
    """`verify --result fail` and `sprint-close --force`: both collect usage and need no agent run."""
    d = h.load_ledger(r)
    for t in d["sprints"][0]["tasks"]:
        t["commits"] = [h.head(r)]
    f.save(r, d)
    out = []
    for args in (("verify", "S1-T1", "--result", "fail", "--evidence", "e"), ("sprint-close", "S1", "--force")):
        res = h.ledger(r, *args, env=cfg.env())
        assert res.rc == 0, res.all
        out.append(res)
    assert h.load_ledger(r)["sprints"][0]["state"] == "closed"
    return out


def test_verify_collects_usage_by_itself():
    r, cfg = _two_tasks()
    d = h.load_ledger(r)
    d["sprints"][0]["tasks"][0]["commits"] = [h.head(r)]
    f.save(r, d)
    res = h.ledger(r, "verify", "S1-T1", "--result", "fail", "--evidence", "e", env=cfg.env())
    assert res.rc == 0, res.all
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(30, 0, 0, 0)}}


def test_sprint_close_collects_usage_by_itself():
    r, cfg = _two_tasks()
    res = h.ledger(r, "sprint-close", "S1", "--force", env=cfg.env())
    assert res.rc == 0, res.all
    assert _task_total(r, "S1-T2") == {"main": {"m-main": f.tok(1000, 0, 0, 0)}}


def test_missing_logs_do_not_fail_commands_and_keep_stored_totals():
    r, cfg = _two_tasks()
    _usage(r, cfg)
    stored = _task_total(r, "S1-T1"), _task_total(r, "S1-T2"), _rest(r)
    shutil.rmtree(cfg.dir / "projects")
    _verify_and_close(r, cfg)
    assert (_task_total(r, "S1-T1"), _task_total(r, "S1-T2"), _rest(r)) == stored
    for tid in ("S1-T1", "S1-T2"):
        assert h.task(r, tid)["tokens"]["complete"] is False
    assert h.load_ledger(r)["tokens_unassigned"]["complete"] is False


def test_unreadable_log_does_not_fail_commands_and_keeps_stored_totals():
    r, cfg = _two_tasks()
    _usage(r, cfg)
    stored = _task_total(r, "S1-T1"), _rest(r)
    log = cfg.project / "s1.jsonl"
    log.unlink()
    log.mkdir()  # opening it is an OSError
    _verify_and_close(r, cfg)
    assert (_task_total(r, "S1-T1"), _rest(r)) == stored
    assert h.task(r, "S1-T1")["tokens"]["complete"] is False


def test_missing_logs_with_nothing_stored_add_no_empty_totals():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_nolog", [f.start("S1-T1", "10:00:00", "gone")])
    _verify_and_close(r, cfg)
    d = h.load_ledger(r)
    assert "tokens_unassigned" not in d
    assert all(not t.get("tokens") for t in d["sprints"][0]["tasks"])


def test_concurrent_collections_leave_a_valid_ledger():
    r, cfg = _two_tasks()
    env = h.base_env(cfg.env())
    for n in range(4):
        procs = [subprocess.Popen([h.PY, "-I", str(h.TOOLS / "ledger.py"), *args], cwd=str(r), env=env,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for args in (("usage",), ("usage",), ("task-add", "--title", f"extra {n}", "--risk", "local"))]
        for p in procs:
            _, err = p.communicate(timeout=60)
            assert p.returncode == 0, err
            assert b"not collected" not in err, err
    d = h.load_ledger(r)  # parses
    titles = [t["title"] for t in d["sprints"][0]["tasks"]]
    assert [x for x in titles if x.startswith("extra")] == [f"extra {n}" for n in range(4)]  # no lost write
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(30, 0, 0, 0)}}
    assert _rest(r) == {"main": {"m-main": f.tok(10101, 0, 0, 0)}}


def test_end_to_end_with_real_event_times():
    cfg = f.Cfg()
    r = h.mk_repo("hk_e2e")
    h.setup_tasks(r, 1, run=h.ledger_in)
    env = cfg.env(CLAUDE_CODE_SESSION_ID="live")
    assert h.ledger(r, "start", "S1-T1", env=env).rc == 0
    when = _events(r, "start")[0]["at"]
    early, late = dict(f.row("early", "00:00:00", 3), timestamp="2000-01-01T00:00:00Z"), dict(
        f.row("late", "00:00:00", 4), timestamp=when)
    cfg.main("live", [early, late])
    res = h.ledger(r, "usage", env=env)
    # Changed after the HK-TOKENS review: the window of S1-T1 is still open, so its figures are not final (was true).
    assert res.rc == 0 and "1 task(s) from 1 session(s), complete=false" in res.out, res.all
    assert h.task(r, "S1-T1")["tokens"]["complete"] is False
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(4, 0, 0, 0)}}
    assert _rest(r) == {"main": {"m-main": f.tok(3, 0, 0, 0)}}


def test_tool_files_installed_in_a_project_are_enough_to_collect():
    spec = importlib.util.spec_from_file_location("hk_build", h.TOOLS / "build.py")
    build = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(h.TOOLS))
    try:
        spec.loader.exec_module(build)
    finally:
        sys.path.remove(str(h.TOOLS))
    assert "usage.py" in build.TOOL_FILES
    r, cfg = _two_tasks()
    folder = h.fresh("hk_installed")
    for name in build.TOOL_FILES:
        shutil.copy(h.TOOLS / name, folder / name)
    res = h.run([h.PY, "-I", str(folder / "ledger.py"), "usage"], r, env=cfg.env())
    assert res.rc == 0 and "not collected" not in res.all, res.all
    assert _task_total(r, "S1-T2") == {"main": {"m-main": f.tok(1000, 0, 0, 0)}}


def test_deleted_subagent_log_keeps_its_figures_and_marks_the_task_incomplete():
    cfg = f.Cfg()
    # Changed after the HK-TOKENS review: an open window is incomplete by itself, so the window is ended here to keep
    # the complete=true -> false transition caused by the deleted log alone.
    r = f.mk_ledger("hk_subgone", [f.start("S1-T1", "10:00:00", "s1"), _block("S1-T1", "11:00:00", "s1")])
    cfg.main("s1", [f.row("a", "10:30:00", 5)])
    sub = cfg.sub("s1", "x", [f.row("x1", "10:40:00", 7)], role="e2e-runner")
    _usage(r, cfg)
    expected = {"main": {"m-main": f.tok(5, 0, 0, 0)}, "e2e-runner": {"m-main": f.tok(7, 0, 0, 0)}}
    assert _task_total(r, "S1-T1") == expected
    assert h.task(r, "S1-T1")["tokens"]["complete"] is True
    sub.unlink()
    sub.with_suffix(".meta.json").unlink()
    for _ in range(2):  # the kept figures survive later collections too
        _usage(r, cfg)
        assert _task_total(r, "S1-T1") == expected
        assert h.task(r, "S1-T1")["tokens"]["complete"] is False


def test_resumed_session_is_not_counted_again_after_the_first_log_is_gone():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_resume_gone", [f.start("S1-T1", "10:00:00", "s1"), f.start("S1-T2", "11:00:00", "s2")])
    first = cfg.main("s1", [f.row("a", "10:30:00", 5)])
    cfg.main("s2", [f.row("a", "10:30:00", 5), f.row("b", "11:30:00", 7)])
    _usage(r, cfg)
    first.unlink()
    _usage(r, cfg)
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(5, 0, 0, 0)}}
    assert _task_total(r, "S1-T2") == {"main": {"m-main": f.tok(7, 0, 0, 0)}}
    assert "tokens_unassigned" not in h.load_ledger(r)  # the repeated request is not filed a second time
    assert h.task(r, "S1-T1")["tokens"]["complete"] is False


def _block(task, when, sid):
    return {"at": f.at(when), "kind": "block", "task": task, "session": sid}


def _complete(r, tid):
    return h.task(r, tid)["tokens"]["complete"]


def test_open_window_is_incomplete_until_it_ends():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_open", [f.start("S1-T1", "10:00:00", "s1")])
    cfg.main("s1", [f.row("a", "10:30:00", 5)])
    assert "complete=false" in _usage(r, cfg).out
    assert _complete(r, "S1-T1") is False
    d = h.load_ledger(r)
    d["events"].append(_block("S1-T1", "11:00:00", "s1"))
    f.save(r, d)
    assert "complete=true" in _usage(r, cfg).out
    assert _complete(r, "S1-T1") is True


def test_session_without_a_window_makes_the_task_incomplete():
    # Changed at 4d5015d (window rule): a review recorded after the window closed is the sprint's shared review round.
    # It no longer marks the task; commit and verify still do. Its usage stays unassigned as before.
    for kind, complete in (("commit", False), ("verify", False), ("review", True)):
        cfg = f.Cfg()
        r = f.mk_ledger("hk_nowin", [f.start("S1-T1", "10:00:00", "s1"), _block("S1-T1", "11:00:00", "s1"),
                                     {"at": f.at("11:30:00"), "kind": kind, "task": "S1-T1", "session": "s2"}])
        cfg.main("s1", [f.row("a", "10:30:00", 5)])
        cfg.main("s2", [f.row("b", "11:20:00", 7)])
        _usage(r, cfg)
        assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(5, 0, 0, 0)}}, kind
        assert _rest(r) == {"main": {"m-main": f.tok(7, 0, 0, 0)}}, kind
        assert _complete(r, "S1-T1") is complete, kind


def test_overlapping_tasks_of_one_session_are_both_incomplete():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_overlap", [f.start("S1-T1", "10:00:00", "s1"), f.start("S1-T2", "11:00:00", "s1"),
                                   _block("S1-T1", "12:00:00", "s1"), _block("S1-T2", "13:00:00", "s1")])
    cfg.main("s1", [f.row("a", "10:30:00", 5), f.row("b", "11:30:00", 7)])
    _usage(r, cfg)
    assert (_complete(r, "S1-T1"), _complete(r, "S1-T2")) == (False, False)


def test_sprint_close_ends_the_open_window():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_closewin", [f.start("S1-T1", "10:00:00", "s1")])
    late = dict(f.row("late", "00:00:00", 7), timestamp="2099-01-01T00:00:00Z")
    cfg.main("s1", [f.row("a", "10:30:00", 5), late])
    res = h.ledger(r, "sprint-close", "S1", "--force", env=cfg.env())
    assert res.rc == 0, res.all
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(5, 0, 0, 0)}}
    assert _rest(r) == {"main": {"m-main": f.tok(7, 0, 0, 0)}}
    assert _complete(r, "S1-T1") is True


def test_failed_collection_is_recorded_exits_1_and_is_cleared_by_a_good_one():
    r, cfg = _two_tasks()
    d = h.load_ledger(r)
    d["tokens_unassigned"] = {"by_file": {"s1:broken": {}}}  # a stored entry without its fields: the recompute raises
    d["sprints"][0]["tasks"][0]["commits"] = [h.head(r)]
    f.save(r, d)
    res = h.ledger(r, "usage", env=cfg.env())
    assert res.rc == 1 and "not collected" in res.err, res.all
    error = h.load_ledger(r)["usage_error"]
    assert set(error) == {"at", "error"} and error["error"] == "KeyError", error
    res = h.ledger(r, "verify", "S1-T1", "--result", "fail", "--evidence", "e", env=cfg.env())
    assert res.rc == 0 and "not collected" in res.err, res.all  # the triggering command still succeeds
    d = h.load_ledger(r)
    assert _events(r, "verify")[-1]["result"] == "fail" and "usage_error" in d
    del d["tokens_unassigned"]
    f.save(r, d)
    _usage(r, cfg)
    assert "usage_error" not in h.load_ledger(r)


# A second collection that finishes while the first one is still reading the logs: it stores a time that is later than
# the first one's start and not later than the clock. argv: tools folder, what the other collection stored.
_CONCURRENT = """
import datetime as dt, json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import ledger, usage
real = usage.read_sessions

def read_while_another_collection_finishes(sids):
    reads = real(sids)
    time.sleep(0.2)
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")
    path = Path(".harness/ledger.json")
    d = json.loads(path.read_text(encoding="utf-8"))
    if sys.argv[2] == "figures":
        d["sprints"][0]["tasks"][0]["tokens"]["collected_at"] = now
    d["usage_error"] = {"at": now, "error": "OSError"}
    path.write_text(json.dumps(d), encoding="utf-8")
    Path("other.json").write_text(json.dumps(d), encoding="utf-8")
    time.sleep(0.2)
    return reads

usage.read_sessions = read_while_another_collection_finishes
sys.exit(0 if ledger.collect_usage(report=True) else 1)
"""


def _collect_beside_another(r, cfg, stored):
    script = h.fresh("hk_concurrent") / "collect.py"
    script.write_text(_CONCURRENT, encoding="utf-8")
    res = h.run([h.PY, "-I", str(script), str(h.TOOLS), stored], r, env=cfg.env())
    assert res.rc == 0, res.all
    return res, json.loads((r / "other.json").read_text(encoding="utf-8"))


def test_read_older_than_the_stored_one_changes_nothing():
    # Changed for HK-FIX.1: the stored time was the year 2099, which is now invalid on purpose (B197). It is now a past
    # time that is later than this collection's start, written by a second collection while this one reads the logs.
    r, cfg = _two_tasks()
    _usage(r, cfg)
    cfg.main("s1", [f.row("t1a", "10:00:00", 999)])
    res, other = _collect_beside_another(r, cfg, "figures")
    assert "later token usage collection" in res.out, res.all
    assert h.load_ledger(r) == other


def test_failure_recorded_by_a_later_collection_survives_an_older_good_one():
    r, cfg = _two_tasks()
    _usage(r, cfg)
    res, other = _collect_beside_another(r, cfg, "error")
    assert "token usage of" in res.out, res.all
    assert h.load_ledger(r)["usage_error"] == other["usage_error"]


FUTURE = "2099-01-01T00:00:00+00:00"


def test_stored_time_later_than_now_does_not_block_a_new_collection():
    for where in ("task", "unassigned"):
        r, cfg = _two_tasks()
        _usage(r, cfg)
        d = h.load_ledger(r)
        holder = d["tokens_unassigned"] if where == "unassigned" else d["sprints"][0]["tasks"][0]["tokens"]
        holder["collected_at"] = FUTURE
        d["usage_error"] = {"at": FUTURE, "error": "OSError"}
        f.save(r, d)
        with (cfg.project / "s1.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(f.row("more", "10:30:00", 7)) + "\n")
        res = _usage(r, cfg)
        assert "later token usage collection" not in res.out, (where, res.all)
        assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(37, 0, 0, 0)}}, where  # 10 + 20 + 7
        d = h.load_ledger(r)
        assert "usage_error" not in d, where
        stamps = [d["tokens_unassigned"]["collected_at"], d["sprints"][0]["tasks"][0]["tokens"]["collected_at"]]
        assert FUTURE not in stamps, (where, stamps)


def test_stored_time_later_than_now_does_not_hide_a_failed_collection():
    r, cfg = _two_tasks()
    _usage(r, cfg)
    d = h.load_ledger(r)
    d["sprints"][0]["tasks"][0]["tokens"]["collected_at"] = FUTURE
    d["tokens_unassigned"] = {"by_file": {"s1:broken": {}}}  # the recompute raises
    f.save(r, d)
    res = h.ledger(r, "usage", env=cfg.env())
    assert res.rc == 1 and "not collected" in res.err, res.all
    assert h.load_ledger(r).get("usage_error", {}).get("error") == "KeyError"


def test_request_repeated_in_a_second_file_does_not_mark_the_first_holder_lost():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_repeat", [f.start("S1-T1", "10:00:00", "s1"), _block("S1-T1", "11:00:00", "s1")])
    cfg.main("s1", [f.row("b", "10:20:00", 7)])
    cfg.sub("s1", "x", [f.row("a", "10:30:00", 5)], role="e2e-runner")
    _usage(r, cfg)
    cfg.main("s1", [f.row("b", "10:20:00", 7), f.row("a", "10:30:00", 5)])  # the main log now holds it too
    assert "complete=true" in _usage(r, cfg).out
    assert _complete(r, "S1-T1") is True
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(12, 0, 0, 0)}}  # 7 + 5, once


def test_unknown_task_id_goes_to_unassigned():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_unknown", [f.start("S9-T9", "10:00:00", "s1")])
    cfg.main("s1", [f.row("a", "10:30:00", 5)])
    _usage(r, cfg)
    assert _rest(r) == {"main": {"m-main": f.tok(5, 0, 0, 0)}}
    assert all(not t.get("tokens") for t in h.load_ledger(r)["sprints"][0]["tasks"])


def _event(kind, when, result=None, task="S1-T1"):
    return {"at": f.at(when), "kind": kind, "task": task, "session": "s1", **({"result": result} if result else {})}


def test_bad_record_makes_the_task_incomplete():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_badrec", [f.start("S1-T1", "10:00:00", "s1"), _block("S1-T1", "11:00:00", "s1")])
    cfg.main("s1", [f.row("a", "10:30:00", 5), f.row("n", "10:40:00", -3)])
    assert "complete=false" in _usage(r, cfg).out
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(5, 0, 0, 0)}}
    assert _complete(r, "S1-T1") is False


def test_work_recorded_outside_the_window_of_its_session_makes_the_task_incomplete():
    start, block = f.start("S1-T1", "10:00:00", "s1"), _block("S1-T1", "11:00:00", "s1")
    passed, other = _event("verify", "11:00:00", "pass"), f.start("S1-T2", "11:10:00", "s1")
    cases = {
        "commit before start": [_event("commit", "09:00:00"), start, block],
        "commit after block": [start, block, _event("commit", "11:30:00")],
        "commit after passing verify": [start, passed, _event("commit", "11:30:00")],
        "verify after block": [start, block, _event("verify", "11:30:00", "fail")],
    }
    for name, events in cases.items():
        cfg = f.Cfg()
        r = f.mk_ledger("hk_outside", events)
        cfg.main("s1", [f.row("a", "10:30:00", 5)])
        _usage(r, cfg)
        assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(5, 0, 0, 0)}}, name
        assert _complete(r, "S1-T1") is False, name


def test_review_recorded_after_the_window_closed_does_not_mark_the_task():
    # Changed at 4d5015d (window rule): these two cases were in the list above and expected complete=false.
    start, block = f.start("S1-T1", "10:00:00", "s1"), _block("S1-T1", "11:00:00", "s1")
    passed, other = _event("verify", "11:00:00", "pass"), f.start("S1-T2", "11:10:00", "s1")
    cases = {
        "rejected review after block": [start, block, _event("review", "11:30:00", "rejected")],
        "accepted review after another start": [start, passed, other, _event("review", "11:30:00", "accepted"),
                                                _block("S1-T2", "12:00:00", "s1")],
    }
    for name, events in cases.items():
        cfg = f.Cfg()
        r = f.mk_ledger("hk_latereview", events)
        cfg.main("s1", [f.row("a", "10:30:00", 5)])
        _usage(r, cfg)
        assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(5, 0, 0, 0)}}, name
        assert _complete(r, "S1-T1") is True, name


def test_review_recorded_before_the_start_makes_the_task_incomplete():
    # Kept from the list above unchanged: not a late review, so the 4d5015d window rule does not speak about it.
    cfg = f.Cfg()
    r = f.mk_ledger("hk_earlyreview", [_event("review", "09:00:00", "accepted"), f.start("S1-T1", "10:00:00", "s1"),
                                       _block("S1-T1", "11:00:00", "s1")])
    cfg.main("s1", [f.row("a", "10:30:00", 5)])
    _usage(r, cfg)
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(5, 0, 0, 0)}}
    assert _complete(r, "S1-T1") is False


def test_accepted_review_after_passing_verify_does_not_widen_the_window():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_reviewed", [f.start("S1-T1", "10:00:00", "s1"), _event("verify", "11:00:00", "pass"),
                                    _event("review", "12:00:00", "accepted")])
    cfg.main("s1", [f.row("a", "10:30:00", 5), f.row("b", "11:30:00", 7), f.row("c", "12:30:00", 100)])
    _usage(r, cfg)
    # Changed at 4d5015d (window rule): the figure covers start to verify; the 7 before the review is unassigned.
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(5, 0, 0, 0)}}
    assert _rest(r) == {"main": {"m-main": f.tok(107, 0, 0, 0)}}  # 7 + 100
    assert _complete(r, "S1-T1") is True


def test_log_with_smaller_values_keeps_the_stored_figures_and_marks_incomplete():
    stored = {"main": {"m-main": f.tok(50, 60, 70, 80)}}
    for position in range(4):
        cfg = f.Cfg()
        r = f.mk_ledger("hk_shrunk", [f.start("S1-T1", "10:00:00", "s1"), _block("S1-T1", "11:00:00", "s1")])
        cfg.main("s1", [f.row("a", "10:30:00", 50, 60, 70, 80)])
        _usage(r, cfg)
        assert _task_total(r, "S1-T1") == stored and _complete(r, "S1-T1") is True
        smaller = [500, 600, 700, 800]  # the other three fields grow: that must not hide the one that shrank
        smaller[position] = 1
        cfg.main("s1", [f.row("a", "10:30:00", *smaller)])
        for _ in range(2):
            assert "complete=false" in _usage(r, cfg).out, position
            assert _task_total(r, "S1-T1") == stored, position
            assert _complete(r, "S1-T1") is False, position
            assert "tokens_unassigned" not in h.load_ledger(r), position


def test_reviews_after_interleaved_verifies_do_not_stretch_the_last_window():
    cfg = f.Cfg()
    commit = lambda task, when: _event("commit", when, task=task)
    r = f.mk_ledger("hk_interleave", [
        f.start("S1-T1", "10:00:00", "s1"), commit("S1-T1", "10:30:00"),
        f.start("S1-T2", "11:00:00", "s1"), commit("S1-T2", "11:30:00"),
        _event("verify", "12:00:00", "pass", task="S1-T2"), _event("verify", "12:30:00", "pass"),
        _event("review", "13:00:00", "accepted"), _event("review", "13:30:00", "accepted", task="S1-T2")])
    cfg.main("s1", [f.row("t1", "10:15:00", 1), f.row("t2", "11:15:00", 10), f.row("v2", "12:15:00", 100),
                    f.row("v1", "12:45:00", 1000), f.row("rv", "13:15:00", 10000)])
    _usage(r, cfg)
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(1, 0, 0, 0)}}
    assert _task_total(r, "S1-T2") == {"main": {"m-main": f.tok(10, 0, 0, 0)}}  # nothing after its verify
    assert _rest(r) == {"main": {"m-main": f.tok(11100, 0, 0, 0)}}  # 100 + 1000 + 10000
    assert _complete(r, "S1-T2") is False


def test_accepted_review_does_not_extend_a_window_that_a_block_closed():
    cfg = f.Cfg()
    r = f.mk_ledger("hk_blocked_then_verified", [
        f.start("S1-T1", "10:00:00", "s1"), _block("S1-T1", "11:00:00", "s1"),
        f.start("S1-T1", "11:10:00", "s2"), dict(_event("verify", "11:40:00", "pass"), session="s2"),
        _event("review", "12:00:00", "accepted")])
    cfg.main("s1", [f.row("a", "10:30:00", 5), f.row("after-block", "11:30:00", 100)])
    cfg.main("s2", [f.row("b", "11:20:00", 7)])
    _usage(r, cfg)
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(12, 0, 0, 0)}}  # 5 + 7
    assert _rest(r) == {"main": {"m-main": f.tok(100, 0, 0, 0)}}
    # Changed at 4d5015d (window rule): the late review of s1 no longer marks the task (was False).
    assert _complete(r, "S1-T1") is True


def test_whole_sprint_review_round_stays_unassigned_and_no_task_absorbs_it():
    cfg = f.Cfg()
    ids = ("S1-T1", "S1-T2", "S1-T3", "S1-T4")
    events = []
    for n, tid in enumerate(ids):
        events += [f.start(tid, f"1{n}:00:00", "s1"), _event("verify", f"1{n}:30:00", "pass", task=tid)]
    round_order = ("S1-T4", "S1-T1", "S1-T2", "S1-T3")  # the task started last is reviewed first
    events += [_event("review", f"1{4 + n}:00:00", "accepted", task=tid) for n, tid in enumerate(round_order)]
    r = f.mk_ledger("hk_round", events, tasks=4)
    cfg.main("s1", [f.row("t1", "10:15:00", 1), f.row("t2", "11:15:00", 10), f.row("t3", "12:15:00", 100),
                    f.row("t4", "13:15:00", 1000), f.row("before-round", "13:45:00", 10000),
                    f.row("in-round", "15:30:00", 20000), f.row("after-round", "18:00:00", 40000)])
    cfg.sub("s1", "rev", [f.row("r1", "13:50:00", 300000), f.row("r2", "16:30:00", 400000)], role="code-reviewer")
    assert "complete=true" in _usage(r, cfg).out
    for tid, own in zip(ids, (1, 10, 100, 1000)):
        assert _task_total(r, tid) == {"main": {"m-main": f.tok(own, 0, 0, 0)}}, tid
        assert _complete(r, tid) is True, tid
    assert _rest(r) == {"main": {"m-main": f.tok(70000, 0, 0, 0)},  # 10000 + 20000 + 40000
                        "code-reviewer": {"m-main": f.tok(700000, 0, 0, 0)}}  # 300000 + 400000


def test_late_code_commit_from_outside_the_window_makes_the_task_incomplete():
    for code, complete in ((True, False), (False, True)):
        cfg = f.Cfg()
        late = {"at": f.at("11:30:00"), "kind": "commit-after-close", "task": "S1-T1", "session": "s2",
                "sha": "0" * 40, "sprint": "S1", "code": code}
        r = f.mk_ledger("hk_late", [f.start("S1-T1", "10:00:00", "s1"), _block("S1-T1", "11:00:00", "s1"), late])
        cfg.main("s1", [f.row("a", "10:30:00", 5)])
        cfg.main("s2", [f.row("b", "11:20:00", 7)])
        _usage(r, cfg)
        assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(5, 0, 0, 0)}}, code
        assert _rest(r) == {"main": {"m-main": f.tok(7, 0, 0, 0)}}, code
        assert _complete(r, "S1-T1") is complete, code


def _anonymous(kind, when, **more):
    """An event of a client that names no session (Codex, unidentified session)."""
    return {"at": f.at(when), "kind": kind, "task": "S1-T1", **more}


def _completeness(events):
    cfg = f.Cfg()
    r = f.mk_ledger("hk_fix", events)
    cfg.main("s1", [f.row("a", "10:30:00", 5)])
    cfg.main("s2", [f.user("12:30:00")])  # a session that started the task has a log, here without any usage
    _usage(r, cfg)
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(5, 0, 0, 0)}}, events
    return _complete(r, "S1-T1")


def test_commit_or_verify_without_a_session_makes_the_task_incomplete():
    start, block = f.start("S1-T1", "10:00:00", "s1"), _block("S1-T1", "11:00:00", "s1")
    for event in (_anonymous("commit", "10:40:00"), _anonymous("verify", "10:40:00", result="pass"),
                  _anonymous("verify", "11:30:00", result="fail"),
                  _anonymous("commit-after-close", "11:30:00", sha="0" * 40, sprint="S1", code=True)):
        assert _completeness([start, event, block]) is False, event


def test_events_without_a_session_that_are_not_task_work_do_not_mark_the_task():
    start, block = f.start("S1-T1", "10:00:00", "s1"), _block("S1-T1", "11:00:00", "s1")
    for event in (_anonymous("review", "11:30:00", result="accepted"),
                  _anonymous("commit-after-close", "11:30:00", sha="0" * 40, sprint="S1", code=False)):
        assert _completeness([start, block, event]) is True, event


def test_commit_recorded_by_a_client_without_a_session_id_end_to_end():
    cfg = f.Cfg()
    r = h.mk_repo("hk_anon")
    h.setup_tasks(r, 1, run=h.ledger_in)
    env = cfg.env(CLAUDE_CODE_SESSION_ID="s1", CLAUDECODE="1")
    assert h.ledger(r, "start", "S1-T1", env=env).rc == 0
    h.commit(r, "a.py", "x=1\n", "x", "Task: S1-T1")
    anon = cfg.env(CLAUDE_CODE_SESSION_ID="", CLAUDECODE="", CODEX_THREAD_ID="t1")
    res = h.ledger(r, "commit-hook", env=anon)
    assert res.rc == 0, res.all
    assert "session" not in _events(r, "commit")[0]
    res = h.ledger(r, "block", "S1-T1", "--class", "EXTERNAL", "--cause", "vendor API is down (HTTP 503)", env=env)
    assert res.rc == 0, res.all
    cfg.main("s1", [dict(f.row("a", "00:00:00", 5), timestamp=_events(r, "start")[0]["at"])])
    _usage(r, cfg)
    assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(5, 0, 0, 0)}}
    assert _complete(r, "S1-T1") is False


def test_accepted_review_before_any_session_started_the_task_makes_it_incomplete():
    start, block = f.start("S1-T1", "10:00:00", "s1"), _block("S1-T1", "11:00:00", "s1")
    cases = {"from another session": dict(_event("review", "09:00:00", "accepted"), session="s2"),
             "without a session": _anonymous("review", "09:00:00", result="accepted")}
    for name, review in cases.items():
        assert _completeness([review, start, block]) is False, name


def test_review_after_a_start_in_another_session_does_not_mark_the_task():
    start, block = f.start("S1-T1", "10:00:00", "s1"), _block("S1-T1", "11:00:00", "s1")
    second = [f.start("S1-T1", "12:00:00", "s2"), _block("S1-T1", "13:00:00", "s2")]
    # s2 records the review before its own start of the task, but after s1 had started it
    review = dict(_event("review", "11:30:00", "accepted"), session="s2")
    assert _completeness([start, block, review]) is True
    assert _completeness([start, block, review, *second]) is True


def test_task_without_a_passing_verify_counts_the_review_round():
    for events, own in (([], 1005), ([_event("verify", "11:00:00", "pass")], 5)):
        cfg = f.Cfg()
        r = f.mk_ledger("hk_round_own", [f.start("S1-T1", "10:00:00", "s1"), *events,
                                         _event("review", "12:00:00", "accepted")])
        cfg.main("s1", [f.row("a", "10:30:00", 5), f.row("round", "11:30:00", 1000)])
        _usage(r, cfg)
        assert _task_total(r, "S1-T1") == {"main": {"m-main": f.tok(own, 0, 0, 0)}}, events


if __name__ == "__main__":
    sys.exit(h.run_all(globals()))
