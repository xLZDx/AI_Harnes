"""HK-TEST-SPEED task .3: the hook code cache, the agent run lifecycle and the ledger's refusal of a waiting run.
Hooks are changed only in temporary copies. HKT_HOOKS points the file at a changed copy of harness/hooks (used only to
show that the cases can fail). Run: python -I tests/test_hk_test_speed_lifecycle.py"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import py_compile
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

_s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_s)
sys.modules["hv2"] = h
_s.loader.exec_module(h)

HOOKS = Path(os.environ.get("HKT_HOOKS") or h.HOOKS)
RUNNERS = ("run_hook.py", "run_hook_group.py")
ROLE = "functional-test-reviewer"


def copy_hooks(dst):
    return Path(shutil.copytree(HOOKS, dst, ignore=shutil.ignore_patterns("__pycache__")))


def ok(r):
    assert r.rc == 0, r.all
    return r


def repo_with_task(name):
    """A ledger repository on a sprint branch, one task with one product commit, nothing verified."""
    repo = h.mk_repo(name)
    h.commit(repo, ".gitignore", ".harness/\n", "ignore ledger state")
    ok(h.ledger_in(repo, "sprint-add", "--id", "S1", "--title", "one", "--branch", "main"))
    ok(h.ledger_in(repo, "task-add", "--sprint", "S1", "--id", "S1-T1", "--title", "t", "--risk", "local"))
    h.commit(repo, "a.py", "value = 1\n", "change", "Task: S1-T1")
    ok(h.ledger_in(repo, "commit-hook"))
    return repo


# ------------------------------------------------------------------------------------------------ B1: the code cache
def start(hooks, runner, hook, payload):
    p = subprocess.Popen([h.PY, "-s", "-X", "utf8", str(hooks / runner), hook, "--harness-client=claude"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         encoding="utf-8", errors="replace", env=h.base_env({"PYTHONDONTWRITEBYTECODE": "1"}))
    p.stdin.write(json.dumps(payload))
    p.stdin.close()
    return p


def finish(p):
    # stdin is closed already: read the streams directly
    out, err = p.stdout.read(), p.stderr.read()
    return p.wait(timeout=60), out, err


def fire(hooks, runner, hook, payload):
    return finish(start(hooks, runner, hook, payload))


def refused(res):
    rc, out, _ = res
    if rc == 2:
        return True
    try:
        return json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    except (ValueError, KeyError, TypeError):
        return False


def push_payload(repo):
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "session_id": "s", "cwd": str(repo),
            "tool_input": {"command": "git push --force origin main"}}


PROBE = "import sys\nimport probe_helper\nHOOK = 'HOOK-OLD'\nsys.stderr.write(HOOK + ' ' + probe_helper.V)\nsys.exit(2)\n"
PRE = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "x"}}


def probe_copy(name):
    hooks = copy_hooks(h.fresh(name) / "hooks")
    (hooks / "probe.py").write_text(PROBE, encoding="utf-8", newline="\n")
    (hooks / "probe_helper.py").write_text("V = 'HELP-OLD'\n", encoding="utf-8", newline="\n")
    return hooks


def same_size_and_time_change(path, old, new):
    before = path.stat()
    path.write_bytes(path.read_bytes().replace(old.encode(), new.encode()))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def said(hooks, runner, text):
    rc, out, err = fire(hooks, runner, "probe.py", PRE)
    assert text in out + err, (runner, text, rc, out, err)


def test_same_size_and_time_change_is_never_answered_by_old_code():
    for runner in RUNNERS:
        hooks = probe_copy("same")
        said(hooks, runner, "HOOK-OLD HELP-OLD")
        for name in ("probe.py", "probe_helper.py"):
            assert list((hooks / "__pycache__").glob(name + ".*.hkc")), f"no cache entry of {name}: nothing is proved"
        same_size_and_time_change(hooks / "probe_helper.py", "HELP-OLD", "HELP-NEW")
        said(hooks, runner, "HOOK-OLD HELP-NEW")
        same_size_and_time_change(hooks / "probe.py", "HOOK-OLD", "HOOK-NEW")
        said(hooks, runner, "HOOK-NEW HELP-NEW")


def test_without_the_cache_module_a_stale_pyc_is_not_used():
    for runner in RUNNERS:
        hooks = probe_copy("stalepyc")
        py_compile.compile(str(hooks / "probe_helper.py"), doraise=True)
        same_size_and_time_change(hooks / "probe_helper.py", "HELP-OLD", "HELP-NEW")
        control = h.run([h.PY, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import probe_helper; "
                         "print(probe_helper.V)", str(hooks)], hooks, {"PYTHONDONTWRITEBYTECODE": "1"})
        assert control.out.strip() == "HELP-OLD", ("the .pyc is not stale: nothing is proved", control.all)
        (hooks / "_hook_cache.py").unlink()
        said(hooks, runner, "HOOK-OLD HELP-NEW")


def _damaged(runner):
    repo = repo_with_task("gate")
    hooks = copy_hooks(h.fresh("damaged") / "hooks")
    payload = push_payload(repo)
    gate = hooks / "rules_gate.py"
    real = gate.read_bytes()
    gate.write_text("raise SystemExit(0)\n", encoding="utf-8")  # an older version that lets everything pass
    assert not refused(fire(hooks, runner, "rules_gate.py", payload))
    [entry] = (hooks / "__pycache__").glob("rules_gate.py.*.hkc")
    passing = entry.read_bytes()
    gate.write_bytes(real)
    first = fire(hooks, runner, "rules_gate.py", payload)
    assert refused(first), ("the gate does not refuse the forced push at all", first)
    good = entry.read_bytes()
    flip = bytearray(good)
    flip[len(flip) // 2] ^= 1
    for label, blob in (("cut", good[:len(good) // 2]), ("bit-flipped", bytes(flip)), ("empty", b""),
                        ("entry of older passing source", passing),
                        ("new header, passing body", good[:64] + passing[64:])):
        entry.write_bytes(blob)
        res = fire(hooks, runner, "rules_gate.py", payload)
        assert refused(res), (runner, label, res)


def test_damaged_cache_entry_never_passes_single_runner():
    _damaged("run_hook.py")


def test_damaged_cache_entry_never_passes_group_runner():
    _damaged("run_hook_group.py")


def test_parallel_first_starts_all_refuse():
    repo = repo_with_task("parallel")
    for runner in RUNNERS:
        hooks = copy_hooks(h.fresh("parallel") / "hooks")
        procs = [start(hooks, runner, "rules_gate.py", push_payload(repo)) for _ in range(6)]
        results = [finish(p) for p in procs]
        assert all(refused(r) for r in results), (runner, results)


def test_unusable_or_read_only_pycache_does_not_change_the_answer():
    for runner in RUNNERS:
        hooks = probe_copy("unusable")
        (hooks / "__pycache__").write_text("a file where the folder belongs", encoding="utf-8")
        said(hooks, runner, "HOOK-OLD HELP-OLD")

        hooks = probe_copy("readonly")
        said(hooks, runner, "HOOK-OLD HELP-OLD")
        entries = list((hooks / "__pycache__").glob("*.hkc"))
        assert entries
        for e in entries:
            os.chmod(e, stat.S_IREAD)
        try:
            same_size_and_time_change(hooks / "probe_helper.py", "HELP-OLD", "HELP-NEW")
            said(hooks, runner, "HOOK-OLD HELP-NEW")
        finally:
            for e in entries:
                os.chmod(e, stat.S_IREAD | stat.S_IWRITE)


# ------------------------------------------------------------------------------------------------ B2: run lifecycle
def visibility():
    """agent_visibility of the folder under test, in this case's process. The hook gives git about 7 s and records no
    evidence after that (fail closed); slow starts of a loaded machine are not the subject here, so the budget is raised."""
    sys.path.insert(0, str(HOOKS))
    import agent_visibility as av
    av.HOOK_BUDGET_S = 120.0
    if not hasattr(av, "real_project_root"):  # the same for its 3 s limit of the project lookup
        av.real_project_root = av.project_root
        av.project_root = lambda cwd, timeout=None: av.real_project_root(cwd, 60)
    return av


def tool_use(i, name, **inp):
    return {"message": {"content": [{"type": "tool_use", "id": i, "name": name, "input": inp}]}}


def tool_result(i, text):
    return {"message": {"content": [{"type": "tool_result", "tool_use_id": i, "content": text}]}}


class Run:
    """One agent run of a repository. `calls` = number of tool calls in its transcript."""

    def __init__(self, name, repo=None):
        self.repo = repo or h.mk_repo(name)
        self.state = h.fresh(name + "-state")
        self.env = {"HARNESS_HOOK_STATE": str(self.state)}
        self.transcript = self.state / "agent.jsonl"
        self.rows, self.n = [], 0
        self.write()

    def write(self):
        self.transcript.write_text("".join(json.dumps(r) + "\n" for r in self.rows), encoding="utf-8")

    def work(self, count=1):
        for _ in range(count):
            self.n += 1
            self.rows += [tool_use(f"r{self.n}", "Read", file_path="x"), tool_result(f"r{self.n}", "text")]
        self.write()

    def background(self, task, tool="Bash"):
        self.n += 1
        kw = {"run_in_background": True} if tool == "Bash" else {}
        self.rows += [tool_use(f"b{self.n}", tool, **kw),
                      tool_result(f"b{self.n}", f"Command running in background with ID: {task}" if kw else f"id {task}")]
        self.write()

    def base(self, event):
        return {"hook_event_name": event, "agent_type": ROLE, "agent_id": "ag1", "session_id": "s",
                "cwd": str(self.repo)}

    def payload(self, message, tasks=()):
        return {**self.base("SubagentStop"), "last_assistant_message": message,
                "background_tasks": [t if isinstance(t, dict) else {"id": t, "status": "running"} for t in tasks],
                "agent_transcript_path": str(self.transcript)}

    def hook(self, data):
        """The hook's own entry point with the event payload on stdin."""
        av = visibility()
        os.environ.update(self.env)
        saved, out = sys.stdin, io.StringIO()
        sys.stdin = io.TextIOWrapper(io.BytesIO(json.dumps(data).encode("utf-8")), encoding="utf-8")
        try:
            with contextlib.redirect_stdout(out):
                assert av.main() == 0
        finally:
            sys.stdin = saved
        return out.getvalue()

    def entry(self):
        [e] = json.loads((self.state / "agents" / "active.json").read_text(encoding="utf-8"))["agents"]
        return e

    def started(self):
        self.hook(self.base("SubagentStart"))
        e = self.entry()
        assert e.get("project") and e.get("head_at_start") and not e.get("stop"), e
        return self

    def stop(self, message, tasks=()):
        self.hook(self.payload(message, tasks))
        return self.entry()


def assert_waits(e):
    assert not e.get("stop") and e.get("waiting_since"), e


def assert_ended(e, evidence=True):
    assert e.get("stop") and not e.get("waiting_since") and e.get("snapshot_ok") is evidence, e


def test_own_background_work_is_not_the_end_then_the_real_end_is():
    r = Run("own").started()
    r.background("bg1")
    assert_waits(r.stop("waiting", ["bg1"]))
    assert_ended(r.stop("done"))


def test_foreign_task_does_not_hold_the_run():
    r = Run("foreign").started()
    r.work()
    assert_ended(r.stop("done", ["other7"]))


def test_task_named_by_a_call_that_did_not_start_it_is_no_evidence():
    r = Run("named").started()
    r.background("bg1", tool="Read")
    assert_ended(r.stop("done", ["bg1"]), evidence=False)


def test_unreadable_transcript_with_a_running_task_is_no_evidence():
    r = Run("unreadable").started()
    r.transcript = r.state / "missing.jsonl"
    assert_ended(r.stop("done", ["bg1"]), evidence=False)


def test_task_without_id_is_no_evidence():
    r = Run("noid").started()
    r.work()
    assert_ended(r.stop("done", [{"status": "running"}]), evidence=False)


def test_repeat_of_a_counted_stop_after_more_calls_changes_nothing():
    r = Run("repeat").started()
    r.work()
    first = r.stop("done")
    assert_ended(first)
    r.work(3)
    assert r.stop("done") == first


def test_repeat_of_the_end_does_not_end_a_waiting_run():
    r = Run("abwait").started()
    r.work()
    assert_ended(r.stop("A"))
    r.background("bg1")
    waiting = r.stop("B", ["bg1"])
    assert_waits(waiting)
    r.work()
    assert_waits(r.stop("A"))
    assert r.entry() == waiting


def test_repeat_of_the_wait_keeps_the_later_end():
    r = Run("waitend").started()
    r.background("bg1")
    assert_waits(r.stop("A", ["bg1"]))
    ended = r.stop("B")
    assert_ended(ended)
    r.work(2)
    assert r.stop("A", ["bg1"]) == ended


def test_new_stop_with_more_calls_moves_the_end():
    r = Run("moves").started()
    r.work()
    first = r.stop("A")
    r.work(2)
    second = r.stop("B")
    assert_ended(second)
    assert second["stop"] > first["stop"], (first, second)


def test_new_stop_without_more_calls_does_not_move_the_end():
    r = Run("stays").started()
    r.work()
    first = r.stop("A")
    assert r.stop("B") == first


def _late(newer_waits):
    """The older event's hook began first and was recorded last: the newer one runs while it still reads."""
    r = Run("late").started()
    av = visibility()
    r.work()
    if newer_waits:
        r.background("bg1")
    newer = r.payload("newer", ["bg1"] if newer_waits else [])
    older_log = r.state / "older.jsonl"
    older_log.write_text("".join(json.dumps(x) + "\n" for x in r.rows
                                 + [tool_use(f"z{i}", "Read") for i in range(5)]), encoding="utf-8")
    older = {**r.payload("older"), "agent_transcript_path": str(older_log)}
    real, seen = av.agent_progress, {}

    def slow(data):
        if data is older:
            av.announce_stop(newer, "claude")
            seen["after_newer"] = r.entry()
        return real(data)

    av.agent_progress = slow
    with contextlib.redirect_stdout(io.StringIO()):
        av.announce_stop(older, "claude")
    e = seen["after_newer"]
    (assert_waits if newer_waits else assert_ended)(e)
    assert r.entry() == e, (e, r.entry())


def test_older_end_delivered_late_cannot_finish_a_waiting_run():
    _late(True)


def test_older_end_delivered_late_cannot_move_a_newer_end():
    _late(False)


# ------------------------------------------------------------------------------------------------ B3: ledger
def test_verify_refuses_a_waiting_run_and_names_it():
    repo = repo_with_task("verify")
    r = Run("verify", repo).started()
    r.background("bg1")
    assert_waits(r.stop("waiting", ["bg1"]))

    def verify():
        return h.ledger_in(repo, "verify", "S1-T1", "--result", "pass", "--by", ROLE, "--evidence", "run",
                           env=r.env)

    res = verify()
    assert res.rc != 0 and "without a recorded end" in res.all and "ag1" in res.all, res.all
    assert h.task(repo, "S1-T1").get("verify") is None
    assert_ended(r.stop("done"))
    ok(verify())


def _parity(profile=None, product=("src/a.py",)):
    main = h.mk_repo("parity")
    shutil.copytree(h.TOOLS, main / ".harness-tools", ignore=shutil.ignore_patterns("__pycache__", "githooks"))
    (main / ".harness-tools" / "harness").mkdir()
    shutil.copy(h.SRC / "harness" / "routing.json", main / ".harness-tools" / "harness")
    (main / ".git" / "info" / "exclude").write_text(".harness-tools/\n", encoding="utf-8")
    if profile is not None:  # only in the main checkout, as an untracked file: the linked worktree has none
        (main / ".git" / "info" / "exclude").write_text(".harness-tools/\n.harness/\n", encoding="utf-8")
        (main / ".harness").mkdir(exist_ok=True)
        (main / ".harness" / "profile.json").write_text(json.dumps(profile), encoding="utf-8")
    wt = h.fresh("parity-wt") / "wt"
    ok(h.git(main, "worktree", "add", "-q", "-b", "side", str(wt)))
    base = ok(h.git(wt, "rev-parse", "HEAD")).out.strip()
    report = "reports/P_PROGRAM_STATUS_LIVE.ru.html"
    for rel, text in (("src/a.py", "value = 2\n"), ("docs/x.md", "doc\n"), ("tests/test_a.py", "pass\n"),
                      ("README.md", "changed\n"), (report, "<p>r</p>\n"), (report + ".docs/docs/x.html", "<p>x</p>\n")):
        (wt / rel).parent.mkdir(parents=True, exist_ok=True)
        (wt / rel).write_text(text, encoding="utf-8", newline="\n")
    assert not (wt / ".harness-tools").exists()
    installed = copy_hooks(h.fresh("parity-inst") / "home" / ".claude" / "hooks")  # no tools folder beside it
    snap = ok(h.run([h.PY, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import agent_visibility as a; "
                     "a.HOOK_BUDGET_S = 120; print(*a._product_diff_snapshot(sys.argv[2]))", str(installed), str(wt)], wt)).out.split()
    ok(h.git(wt, "add", "-A"))
    ok(h.git(wt, "commit", "-q", "-m", "change"))
    head = ok(h.git(wt, "rev-parse", "HEAD")).out.strip()
    led = ok(h.run([h.PY, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import ledger; "
                    "print(ledger._commit_product_diff_hash(sys.argv[2], sys.argv[3]))",
                    str(main / ".harness-tools"), base, head], wt)).out.strip()
    want = b"".join(rel.encode() + b"\x00100644:" + ok(h.git(wt, "rev-parse", "HEAD:" + rel)).out.strip().encode() + b"\x00"
                    for rel in sorted(product))
    only_product = hashlib.sha256(want).hexdigest()
    assert led == only_product, (led, only_product)
    assert snap == [base, led], (snap, base, led)


def test_snapshot_digest_equals_ledger_digest_in_a_linked_worktree():
    _parity()


def test_digests_are_equal_when_only_the_main_checkout_has_a_profile():
    _parity({"doc_exclude_patterns": ["^docs/x\\.md$"]}, ("docs/x.md", "src/a.py"))


def _set_event_time(r, shift):
    f = r.state / "agents" / "active.json"
    d = json.loads(f.read_text(encoding="utf-8"))
    assert len(d["agents"]) == 1 and d["agents"][0]["event_at"] > 0, d
    d["agents"][0]["event_at"] += shift
    f.write_text(json.dumps(d), encoding="utf-8")


def test_a_clock_set_back_by_an_hour_does_not_drop_the_real_end():
    r = Run("clock").started()
    r.background("bg1")
    assert_waits(r.stop("waiting", ["bg1"]))
    _set_event_time(r, 3600)
    assert_ended(r.stop("done", []))


def test_an_end_without_evidence_gives_way_to_a_later_readable_end():
    r = Run("recover").started()
    good, r.transcript = r.transcript, r.state / "missing.jsonl"
    assert_ended(r.stop("done", ["bg1"]), evidence=False)
    r.transcript = good
    r.work()
    assert_ended(r.stop("done again", []))


if __name__ == "__main__":
    sys.exit(h.run_all(globals(), workers=16))
