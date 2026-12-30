"""HK-R1 / HK-R2: `ledger.py run-tests` and the verify rule built on it (docs/DESIGN_TEST_RUNNER.md)."""
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

_s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_s)
sys.modules["hv2"] = h
_s.loader.exec_module(h)

TESTER = "functional-test-reviewer"
OTHER = "tdd-guide"

OK_FILE = "print('PASS t_a')\nprint('OK: 0 failing')\n"
FAIL_FILE = "import sys\nprint('PASS t_a')\nprint('FAIL t_b: boom')\nprint('FAILED: 1 failing')\nsys.exit(1)\n"
EXPECT_B = {"expected_failures": {"tests/test_x.py": ["t_b"]}}


def _add(r, files):
    for rel, text in files.items():
        f = r / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8", newline="\n")
        assert h.git(r, "add", "-f", rel).rc == 0


def _repo(name, files=None, config=None, base_config=None):
    """Sprint S1, task S1-T1 implemented by one commit holding a.py, the test files and (optionally) the config."""
    r = h.mk_repo(name)
    if base_config is not None:
        h.commit(r, "harness-runner.json", json.dumps(base_config), "config")
    h.setup_tasks(r, 2, "local", run=h.ledger_in)
    _add(r, files or {"tests/test_x.py": OK_FILE})
    if config is not None:
        _add(r, {"harness-runner.json": config if isinstance(config, str) else json.dumps(config)})
    h.commit(r, "a.py", "x = 1\n", "work", "Task: S1-T1")
    assert h.ledger_in(r, "commit-hook").rc == 0
    return r


def _env(r):
    return {"HARNESS_HOOK_STATE": str(r.parent / (r.name + "-state"))}


def _agent(r, role=TESTER, start=None, stop=None):
    """A confirmed finished agent run as the lifecycle hooks record it; by default open from now for ten minutes."""
    folder = Path(_env(r)["HARNESS_HOOK_STATE"]) / "agents"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "active.json"
    runs = json.loads(path.read_text(encoding="utf-8"))["agents"] if path.exists() else []
    start = time.time() if start is None else start
    runs.append({"type": role, "start": start, "stop": start + 600 if stop is None else stop,
                 "project": str(r.resolve()), "session": "s", "head_at_stop": h.head(r),
                 "product_diff_hash": hashlib.sha256(b"").hexdigest(), "snapshot_ok": True, "snapshot_version": 5})
    path.write_text(json.dumps({"agents": runs}), encoding="utf-8")


def _rt(r, *files, by=TESTER, extra=(), env=None):
    return h.ledger(r, "run-tests", "S1-T1", "--by", by, *extra, "--", *files, env={**_env(r), **(env or {})})


def _verify(r, by=TESTER):
    return h.ledger(r, "verify", "S1-T1", "--result", "pass", "--evidence", "e", "--by", by, env=_env(r))


def _records(r):
    return h.task(r, "S1-T1").get("test_runs") or []


def _refused(res, r, text):
    assert res.rc != 0 and text in res.all, res.all
    assert not _records(r), "a refused run left a record"


def _fails(r, res, why, name="tests/test_x.py"):
    assert res.rc == 1, res.all
    row = next(f for f in _records(r)[-1]["files"] if f["path"] == name)
    assert row["ok"] is False and why in row["why"], row
    return row


def _blocked(res, r, text):
    assert res.rc != 0 and text in res.all, res.all
    assert h.task(r, "S1-T1")["state"] == "implemented"


def _one(name, body, why, config=None, extra=()):
    r = _repo(name, {"tests/test_x.py": body}, config)
    return _fails(r, _rt(r, "tests/test_x.py", extra=extra), why)


# ---- HK-R1: the record ------------------------------------------------------------------------------------------

def test_record_holds_head_tree_role_command_exit_duration_hashes_and_names():
    body = "print('PASS t_a')\nprint('SKIPPED t_s: no gpu')\nprint('SKIP t_t:')\nprint('OK: 0 failing, 2 skipped')\n"
    r = _repo("run_rec", {"tests/test_x.py": body})
    res = _rt(r, "tests/test_x.py")
    assert res.rc == 0, res.all
    rec = _records(r)[0]
    assert rec["head"] == h.head(r)
    assert rec["tree"] == h.git(r, "rev-parse", "HEAD^{tree}").out.strip()
    assert rec["role"] == TESTER and rec["at"]
    f = rec["files"][0]
    assert f["path"] == "tests/test_x.py" and f["exit"] == 0 and f["ok"] is True
    assert f["command"][1:] == ["-E", "-s", "-B", "-X", "utf8", "tests/test_x.py"]
    assert f["sha256"] == hashlib.sha256(body.encode()).hexdigest()
    assert re.fullmatch(r"[0-9a-f]{64}", f["output_sha256"]) and f["seconds"] >= 0
    assert f["failed"] == [] and f["skipped"] == ["t_s", "t_t"]


def test_expected_failure_passes_and_is_recorded():
    r = _repo("run_exp", {"tests/test_x.py": FAIL_FILE}, EXPECT_B)
    res = _rt(r, "tests/test_x.py")
    assert res.rc == 0, res.all
    f = _records(r)[0]["files"][0]
    assert f["ok"] is True and f["exit"] == 1 and f["failed"] == ["t_b"]


def test_refusals_leave_no_record():
    r = _repo("run_ref", {"tests/test_x.py": OK_FILE, "tests/x_test.js": "x\n"})
    _refused(_rt(r), r, "never runs a whole suite")
    (r / "tests" / "test_new.py").write_text(OK_FILE, encoding="utf-8")
    _refused(_rt(r, "tests/test_x.py"), r, "clean tree")
    _refused(_rt(r, "tests/test_new.py"), r, "not a tracked file")
    (r / "tests" / "test_new.py").unlink()
    (r / "a.py").write_text("x = 2\n", encoding="utf-8")
    _refused(_rt(r, "tests/test_x.py"), r, "clean tree")
    assert h.git(r, "checkout", "--", "a.py").rc == 0
    _refused(_rt(r, "-x.py"), r, "not a test file")
    _refused(_rt(r, str(Path(__file__))), r, "not a test file")
    _refused(_rt(r, "tests/x_test.js"), r, "no runner")
    _refused(_rt(r, "tests/test_x.py", by="implementation-engineer"), r, "test agent role")


RUNNERS = {"runners": {".py": ["cmd", "/c", "exit", "0"]}}


def test_runners_key_is_refused_at_run_and_at_verify():
    for name, kw in (("run_runner", {"config": RUNNERS}), ("run_runner_base", {"base_config": RUNNERS})):
        r = _repo(name, **kw)
        _refused(_rt(r, "tests/test_x.py"), r, '"runners" is not supported')
        _agent(r)
        _blocked(_verify(r), r, '"runners" is not supported')


def test_working_tree_config_cannot_add_an_expected_failure():
    r = _repo("run_wt", {"tests/test_x.py": FAIL_FILE}, {"expected_failures": {}})
    assert h.git(r, "update-index", "--skip-worktree", "harness-runner.json").rc == 0
    (r / "harness-runner.json").write_text(json.dumps(EXPECT_B), encoding="utf-8")
    _refused(_rt(r, "tests/test_x.py"), r, "marked assume-unchanged or skip-worktree")


# ---- HK-R1: false passes ----------------------------------------------------------------------------------------

def test_failing_file_is_recorded_as_failure_with_names():
    row = _one("run_fail", FAIL_FILE, "unexpected failures: t_b")
    assert row["failed"] == ["t_b"] and row["exit"] == 1


def test_crash_after_expected_fail_is_a_failure():
    _one("run_crash", "print('FAIL t_b')\nraise RuntimeError('later')\n", "FAILED:", EXPECT_B)
    _one("run_crash3", "import os\nprint('FAIL t_b', flush=True)\nprint('FAILED: 1 failing', flush=True)\nos._exit(3)\n",
         "exit code 3", EXPECT_B)


def test_summary_count_must_match_and_all_names_be_expected():
    body = "import sys\nprint('FAIL: t_b')\nprint('FAILED: 2 failing')\nsys.exit(1)\n"
    _one("run_count", body, "does not match", EXPECT_B)
    body = "import sys\nprint('FAIL t_b:')\nprint('FAIL t_c')\nprint('FAILED: 2 failing')\nsys.exit(1)\n"
    _one("run_partial", body, "unexpected failures: t_c", EXPECT_B)


def test_noop_not_run_single_case_and_exit0_with_fail_are_failures():
    _one("run_noop", "pass\n", "no PASS line")
    _one("run_notrun", "print('PASS a')\nprint('NOT_RUN b')\nprint('OK: 0 failing')\n", "NOT_RUN")
    _one("run_single", "print('PASS a')\nprint('SINGLE CASE a: passed')\n", "SINGLE CASE")
    _one("run_lie", "print('PASS a')\nprint('FAIL b')\n", "exit 0 with a failure line")
    _one("run_stderr", "import sys\nprint('PASS a')\nprint('FAIL b', file=sys.stderr)\n", "exit 0 with a failure line")


def test_timeout_is_a_failure_and_ends_the_process_tree():
    marker = h.fresh("run_marker") / "alive.txt"
    child = f"import time; time.sleep(8); open({str(marker)!r}, 'w').write('x')"
    body = ("import subprocess, sys, time\nprint('PASS a', flush=True)\n"
            f"subprocess.Popen([sys.executable, '-c', {child!r}])\ntime.sleep(60)\n")
    r = _repo("run_to", {"tests/test_x.py": body})
    began = time.monotonic()
    _fails(r, _rt(r, "tests/test_x.py", extra=("--timeout", "3")), "timed out")
    assert time.monotonic() - began < 30
    time.sleep(9)
    assert not marker.exists(), "a grandchild survived the timeout"


def test_case_selection_and_python_variables_do_not_reach_the_file():
    body = ("import os\n"
            "bad = [k for k in os.environ if k in ('HV2_CASE', 'HV2_LIMIT') or (k.startswith('PYTHON') and "
            "k != 'PYTHONDONTWRITEBYTECODE')]\n"
            "print('PASS a' if not bad else 'FAIL ' + bad[0])\n")
    r = _repo("run_env", {"tests/test_x.py": body})
    res = _rt(r, "tests/test_x.py", env={"HV2_CASE": "t_a", "HV2_LIMIT": "1", "PYTHONOPTIMIZE": "2"})
    assert res.rc == 0, res.all


def test_hv2_case_cannot_narrow_a_real_hv2_file():
    body = ("import importlib.util, sys\n"
            f"s = importlib.util.spec_from_file_location('hv2', {str(h.SRC / 'tests' / 'hv2.py')!r})\n"
            "h = importlib.util.module_from_spec(s); sys.modules['hv2'] = h; s.loader.exec_module(h)\n"
            "def test_good():\n    pass\n"
            "def test_bad():\n    assert False\n"
            "sys.exit(h.run_all(globals()))\n")
    r = _repo("run_hv2", {"tests/test_x.py": body})
    row = _fails(r, _rt(r, "tests/test_x.py", env={"HV2_CASE": "test_good"}), "unexpected failures: test_bad")
    assert row["failed"] == ["test_bad"]


def test_head_or_tree_change_during_the_run_fails_every_file():
    commit = ("import subprocess\n"
              "subprocess.run(['git', 'commit', '-q', '--allow-empty', '-m', 'mid'], check=True)\nprint('PASS a')\n")
    _one("run_mid", commit, "changed during the run")
    _one("run_dirt", "open('left.txt', 'w').write('x')\nprint('PASS a')\n", "changed during the run")


def test_one_failing_file_of_two_gives_exit_1():
    r = _repo("run_two", {"tests/test_x.py": FAIL_FILE, "tests/test_y.py": OK_FILE})
    res = _rt(r, "tests/test_y.py", "tests/test_x.py")
    assert res.rc == 1, res.all
    assert [(f["path"], f["ok"]) for f in _records(r)[0]["files"]] == [("tests/test_y.py", True), ("tests/test_x.py", False)]


def test_tracked_file_with_non_ascii_name_is_run():
    r = _repo("run_uni", {"tests/test_\u00e9.py": OK_FILE})
    res = _rt(r, "tests/test_\u00e9.py")
    assert res.rc == 0, res.all


def test_assume_unchanged_edit_is_not_recorded_as_a_pass_of_the_commit():
    r = _repo("run_assume", {"tests/test_x.py": FAIL_FILE})
    assert h.git(r, "update-index", "--assume-unchanged", "tests/test_x.py").rc == 0
    (r / "tests" / "test_x.py").write_text(OK_FILE, encoding="utf-8", newline="\n")
    res = _rt(r, "tests/test_x.py")
    assert res.rc != 0, "the committed file fails, the hidden edit was recorded as a pass: " + res.all


# ---- HK-R2: verify ----------------------------------------------------------------------------------------------

def test_without_config_verify_needs_no_record():
    r = _repo("v_plain")
    _agent(r)
    res = _verify(r)
    assert res.rc == 0, res.all


def test_with_config_verify_needs_record_inside_the_named_run():
    r = _repo("v_need", config={})
    _agent(r)
    _blocked(_verify(r), r, "needs a passing")
    assert _rt(r, "tests/test_x.py").rc == 0
    res = _verify(r)
    assert res.rc == 0, res.all
    assert h.task(r, "S1-T1")["state"] == "verified"


def test_record_outside_the_agent_run_is_refused():
    r = _repo("v_outside", config={})
    assert _rt(r, "tests/test_x.py").rc == 0
    time.sleep(0.2)
    _agent(r)  # starts after the recorded run
    _blocked(_verify(r), r, "needs a passing")


def test_record_of_a_role_not_named_in_by_is_refused():
    r = _repo("v_role", config={})
    _agent(r, TESTER)
    _agent(r, OTHER)
    assert _rt(r, "tests/test_x.py", by=OTHER).rc == 0
    _blocked(_verify(r, TESTER), r, "needs a passing")


def test_fail_then_narrower_pass_is_still_blocked_until_that_file_passes():
    flaky = ("import os, sys\n"
             "if os.environ.get('MAKE_IT_PASS'):\n    print('PASS a')\nelse:\n"
             "    print('FAIL a'); print('FAILED: 1 failing'); sys.exit(1)\n")
    r = _repo("v_narrow", {"tests/test_x.py": flaky, "tests/test_y.py": OK_FILE}, {})
    _agent(r)
    assert _rt(r, "tests/test_x.py", "tests/test_y.py").rc == 1
    assert _rt(r, "tests/test_y.py").rc == 0
    _blocked(_verify(r), r, "latest recorded test run fails for tests/test_x.py")
    assert _rt(r, "tests/test_x.py", env={"MAKE_IT_PASS": "1"}).rc == 0
    res = _verify(r)
    assert res.rc == 0, res.all


def test_record_on_a_later_tests_only_commit_counts():
    r = _repo("v_later", config={})
    _agent(r)  # the run the existing rule needs: it ended on the task commit
    h.commit(r, "tests/test_z.py", OK_FILE, "tests")
    _agent(r)
    assert _rt(r, "tests/test_z.py").rc == 0
    res = _verify(r)
    assert res.rc == 0, res.all


def test_record_of_older_product_code_does_not_count():
    r = _repo("v_stale", config={})
    _agent(r)
    assert _rt(r, "tests/test_x.py").rc == 0
    h.commit(r, "a.py", "x = 2\n", "more", "Task: S1-T1")
    assert h.ledger_in(r, "commit-hook").rc == 0
    _agent(r)
    _blocked(_verify(r), r, "needs a passing")


def test_config_deleted_at_head_but_present_at_baseline_still_opts_in():
    r = _repo("v_del", base_config={})
    assert h.git(r, "rm", "-q", "harness-runner.json").rc == 0
    assert h.git(r, "commit", "-q", "-m", "drop", "-m", "Task: S1-T1").rc == 0
    assert h.ledger_in(r, "commit-hook").rc == 0
    _agent(r)
    _blocked(_verify(r), r, "needs a passing")


def test_edited_command_in_the_ledger_is_not_accepted():
    r = _repo("v_cmd", config={})
    _agent(r)
    assert _rt(r, "tests/test_x.py").rc == 0
    d = h.load_ledger(r)
    d["sprints"][0]["tasks"][0]["test_runs"][0]["files"][0]["command"] = ["cmd", "/c", "exit", "0"]
    (r / ".harness" / "ledger.json").write_text(json.dumps(d), encoding="utf-8")
    _blocked(_verify(r), r, "latest recorded test run fails")


def test_deleted_failing_test_file_does_not_block_forever():
    r = _repo("v_gone", {"tests/test_x.py": OK_FILE, "tests/test_old.py": FAIL_FILE}, {})
    _agent(r)
    assert _rt(r, "tests/test_old.py").rc == 1
    assert h.git(r, "rm", "-q", "tests/test_old.py").rc == 0
    assert h.git(r, "commit", "-q", "-m", "remove the obsolete test").rc == 0
    _agent(r)
    assert _rt(r, "tests/test_x.py").rc == 0
    res = _verify(r)
    assert res.rc == 0, res.all


def test_killed_run_leaves_a_blocking_record():
    marker = h.fresh("kill_marker") / "started.txt"
    body = ("import os, time\nm = os.environ.get('HANG_MARKER')\n"
            "if m:\n    open(m, 'w').write('x')\n    time.sleep(120)\n"
            "print('PASS a')\n")
    r = _repo("v_kill", {"tests/test_x.py": body}, {})
    _agent(r)
    assert _rt(r, "tests/test_x.py").rc == 0
    proc = subprocess.Popen([h.PY, "-I", str(h.TOOLS / "ledger.py"), "run-tests", "S1-T1", "--by", TESTER, "--",
                             "tests/test_x.py"], cwd=str(r), env=h.base_env({**_env(r), "HANG_MARKER": str(marker)}),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 60
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert marker.exists(), "the file never started"
    finally:
        proc.kill()
        proc.wait()
    assert len(_records(r)) == 2 and _records(r)[-1]["files"][0]["ok"] is False, _records(r)
    _blocked(_verify(r), r, "latest recorded test run fails for tests/test_x.py")


def test_skip_worktree_edit_is_refused():
    r = _repo("run_skipwt", {"tests/test_x.py": FAIL_FILE})
    assert h.git(r, "update-index", "--skip-worktree", "tests/test_x.py").rc == 0
    (r / "tests" / "test_x.py").write_text(OK_FILE, encoding="utf-8", newline="\n")
    _refused(_rt(r, "tests/test_x.py"), r, "differs from the committed file")


def test_whole_failed_case_names_are_matched():
    body = ("import sys\nprint('FAIL login rejects empty password: boom')\nprint('FAIL: login keeps session  (0.1 s)')\n"
            "print('FAILED: 2 failing')\nsys.exit(1)\n")
    both = ["login rejects empty password", "login keeps session"]
    r = _repo("name_ok", {"tests/test_x.py": body}, {"expected_failures": {"tests/test_x.py": both}})
    res = _rt(r, "tests/test_x.py")
    assert res.rc == 0, res.all
    assert _records(r)[0]["files"][0]["failed"] == sorted(both)
    row = _one("name_word", body, "unexpected failures", {"expected_failures": {"tests/test_x.py": ["login"]}})
    assert row["failed"] == sorted(both)


def test_deleted_failing_file_still_needs_a_passing_record():
    r = _repo("v_gone_only", {"tests/test_old.py": FAIL_FILE}, {})
    _agent(r)
    assert _rt(r, "tests/test_old.py").rc == 1
    assert h.git(r, "rm", "-q", "tests/test_old.py").rc == 0
    assert h.git(r, "commit", "-q", "-m", "remove the obsolete test").rc == 0
    _blocked(_verify(r), r, "ledger:")  # which refusal is printed is not part of the contract


# ---- rules added after the external review -----------------------------------------------------------------------

def _close(r):
    """End the open agent runs now."""
    path = Path(_env(r)["HARNESS_HOOK_STATE"]) / "agents" / "active.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for e in data["agents"]:
        e["stop"] = min(e["stop"], time.time())
    path.write_text(json.dumps(data), encoding="utf-8")
    time.sleep(0.2)


SWITCH = ("import os, sys\nif os.environ.get('BREAK_IT'):\n    print('FAIL a'); print('FAILED: 1 failing'); sys.exit(1)\n"
          "print('PASS a')\n")


def test_baseline_config_wins_over_the_tested_commit():
    r = _repo("base_exp", {"tests/test_x.py": FAIL_FILE}, EXPECT_B, base_config={})
    _fails(r, _rt(r, "tests/test_x.py"), "unexpected failures: t_b")


def test_a_file_that_is_not_a_test_file_is_refused():
    r = _repo("not_test", {"tools/helper.py": OK_FILE, "contest.py": OK_FILE, "tests/helper.py": OK_FILE})
    _refused(_rt(r, "tests/helper.py"), r, "is not a test file")
    _refused(_rt(r, "tools/helper.py"), r, "is not a test file")
    _refused(_rt(r, "contest.py"), r, "is not a test file")


def test_a_hidden_mark_on_any_tracked_file_is_refused():
    r = _repo("hidden_other")
    assert h.git(r, "update-index", "--assume-unchanged", "a.py").rc == 0
    _refused(_rt(r, "tests/test_x.py"), r, "marked assume-unchanged or skip-worktree")


def test_a_hidden_mark_set_during_the_run_fails_the_file():
    body = ("import subprocess\nsubprocess.run(['git', 'update-index', '--assume-unchanged', 'a.py'], check=True)\n"
            "print('PASS a')\n")
    _one("hidden_mid", body, "changed during the run")


def test_e2e_runner_record_does_not_qualify():
    r = _repo("v_e2e", config={})
    _agent(r, "e2e-runner")
    _agent(r, TESTER)
    assert _rt(r, "tests/test_x.py", by="e2e-runner").rc == 0
    _blocked(_verify(r, "e2e-runner," + TESTER), r, "needs a passing")


def test_a_pass_outside_an_agent_run_does_not_clear_a_failure():
    r = _repo("v_clear", {"tests/test_x.py": SWITCH, "tests/test_y.py": OK_FILE}, {})
    _agent(r)
    assert _rt(r, "tests/test_y.py").rc == 0
    assert _rt(r, "tests/test_x.py", env={"BREAK_IT": "1"}).rc == 1
    _close(r)
    assert _rt(r, "tests/test_x.py").rc == 0
    _blocked(_verify(r), r, "latest recorded test run fails for tests/test_x.py")


def test_a_failure_outside_an_agent_run_still_counts():
    r = _repo("v_anyfail", {"tests/test_x.py": SWITCH}, {})
    _agent(r)
    assert _rt(r, "tests/test_x.py").rc == 0
    _close(r)
    assert _rt(r, "tests/test_x.py", env={"BREAK_IT": "1"}).rc == 1
    _blocked(_verify(r), r, "latest recorded test run fails for tests/test_x.py")


def test_a_failing_file_removed_with_product_code_still_blocks():
    r = _repo("v_gone_code", {"tests/test_x.py": OK_FILE, "tests/test_old.py": FAIL_FILE}, {})
    _agent(r)
    assert _rt(r, "tests/test_x.py").rc == 0
    assert _rt(r, "tests/test_old.py").rc == 1
    assert h.git(r, "rm", "-q", "tests/test_old.py").rc == 0
    h.commit(r, "a.py", "x = 3\n", "drop the test with a code change")
    _blocked(_verify(r), r, "latest recorded test run fails for tests/test_old.py")


def test_sprint_regression_needs_its_own_passing_record():
    r = _repo("v_regr", config={})
    assert h.ledger(r, "block", "S1-T2", "--class", "EXTERNAL", "--cause", "not part of this case").rc == 0
    _agent(r)
    assert _rt(r, "tests/test_x.py").rc == 0
    _close(r)
    res = _verify(r)
    assert res.rc == 0, res.all
    time.sleep(1.1)
    _agent(r)
    args = ("sprint-regression", "S1", "--by", TESTER, "--covered-tasks", "S1-T1", "--evidence", "e")
    res = h.ledger(r, *args, env=_env(r))
    assert res.rc != 0 and "needs a passing" in res.all, res.all
    assert _rt(r, "tests/test_x.py").rc == 0
    res = h.ledger(r, *args, env=_env(r))
    assert res.rc == 0, res.all


def test_a_missing_job_object_fails_the_file():
    if os.name != "nt":
        raise h.Skip("Windows job objects only")
    spec = importlib.util.spec_from_file_location("hk_ledger", h.TOOLS / "ledger.py")
    led = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(led)

    def broken(proc):
        raise OSError("denied")

    for job_for in (lambda proc: None, broken):
        led._job_for = job_for
        code, timed_out, text = led._run_file([h.PY, "-c", "import time; time.sleep(30)"], str(h.SRC),
                                              dict(os.environ), 60)
        assert code is None and not timed_out and b"no job object" in text, (code, timed_out, text)
        assert led._judge(code, timed_out, text.decode(), [])[2], "judged as a pass"


def test_unreadable_baseline_refuses_run_verify_and_regression():
    r = _repo("base_gone", config={})
    assert h.ledger(r, "block", "S1-T2", "--class", "EXTERNAL", "--cause", "not part of this case").rc == 0
    _agent(r)
    path = r / ".harness" / "ledger.json"

    def set_base(value):
        d = h.load_ledger(r)
        old, d["sprints"][0]["base"] = d["sprints"][0]["base"], value
        path.write_text(json.dumps(d), encoding="utf-8")
        return old

    good = set_base("0" * 40)
    _refused(_rt(r, "tests/test_x.py"), r, "cannot read the baseline")
    _blocked(_verify(r), r, "cannot read the baseline")
    set_base(good)
    assert _rt(r, "tests/test_x.py").rc == 0
    _close(r)
    res = _verify(r)
    assert res.rc == 0, res.all
    time.sleep(1.1)
    _agent(r)
    set_base("0" * 40)
    res = h.ledger(r, "sprint-regression", "S1", "--by", TESTER, "--covered-tasks", "S1-T1", "--evidence", "e", env=_env(r))
    assert res.rc != 0 and "cannot read the baseline" in res.all, res.all


def test_a_record_inside_a_run_that_verify_does_not_accept_is_refused():
    r = _repo("v_unaccepted", config={})
    _agent(r)  # accepted: bound to the task commit, but over before the record
    _close(r)
    _agent(r)  # holds the record, but is bound to other product code
    path = Path(_env(r)["HARNESS_HOOK_STATE"]) / "agents" / "active.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["agents"][-1]["product_diff_hash"] = "1" * 64
    path.write_text(json.dumps(data), encoding="utf-8")
    assert _rt(r, "tests/test_x.py").rc == 0
    _blocked(_verify(r), r, "needs a passing")


# ---- rules gate -------------------------------------------------------------------------------------------------

def _gate(command, agent):
    data = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(h.SRC), "hook_event_name": "PreToolUse"}
    if agent:
        data["agent_type"] = agent
    res = h.run([h.PY, str(h.HOOKS / "rules_gate.py")], h.SRC, inp=json.dumps(data))
    assert res.rc == 0, res.all
    return '"deny"' in res.out


GATE_FORMS = [
    "python .harness-tools/ledger.py run-tests S1-T1 --by tdd-guide -- tests/test_x.py",
    "python -I tools/ledger.py run-tests S1-T1 --by tdd-guide -- tests/test_x.py",
    "py -3.14 tools/ledger.py run-tests S1-T1 --by tdd-guide -- tests/test_x.py",
    "python3.14 tools/ledger.py run-tests S1-T1 --by tdd-guide -- tests/test_x.py",
    "python -X utf8 -m tools.ledger run-tests S1-T1 --by tdd-guide -- tests/test_x.py",
    "tools/ledger.py run-tests S1-T1 --by tdd-guide -- tests/test_x.py",
    "cd . && env A=1 python tools/ledger.py run-tests S1-T1 --by tdd-guide -- tests/test_x.py",
    "bash -c 'python tools/ledger.py run-tests S1-T1 --by tdd-guide -- tests/test_x.py'",
    "uv run python tools/ledger.py run-tests S1-T1 --by tdd-guide -- tests/test_x.py",
]


def test_gate_denies_run_tests_outside_test_agents():
    let_through = [(c, a) for c in GATE_FORMS for a in ("", "implementation-engineer") if not _gate(c, a)]
    assert not let_through, let_through


def test_gate_treats_versioned_python_like_python():
    command = "python3.14 tools/ledger.py run-tests S1-T1 --by tdd-guide -- tests/test_x.py"
    assert _gate(command, "") and _gate(command, "implementation-engineer")
    assert not _gate(command, TESTER)


def test_gate_allows_test_agents_and_other_ledger_commands():
    assert not _gate(GATE_FORMS[0], TESTER)
    assert not _gate("python tools/ledger.py status", "")


if __name__ == "__main__":
    pick = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit(h.run_all({n: f for n, f in globals().items() if pick in n}, workers=8))
