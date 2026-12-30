"""HK-CLOSE-1: folder-scan limits and link commands of the evidence guard (B200), clearing and revoking runner
evidence (B203), the rules gate with a variable ledger.py path (B204), and the dry run of the account script.

Expected decisions come from the task criteria, docs/BACKLOG.md and the "Limits of the folder scan" / B203 / B204
sections of the design documents. The account script is only ever run WITHOUT -Apply, against temporary folders."""
import importlib.util
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path


def _load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).resolve().parent / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rn = _load("test_hk_runner")  # repository, agent-run and run-tests helpers
ev = _load("test_hk_evidence")  # the real guard hook with a temporary HOME, state and PM root
h = rn.h


# ---- B200: limits of the folder scan ----------------------------------------------------------------------------

def _tree(levels):
    """A removed folder `top` holding a repository ledger `levels` folder levels below it."""
    top = ev.FIX / f"scan-{uuid.uuid4().hex[:8]}"
    repo = top
    for i in range(levels):
        repo = repo / f"l{i + 1}"
    ev.put(repo / ".harness" / "ledger.json")
    return top


def _scan_log():
    path = ev.STATE / "evidence_guard" / "guard.log"
    return path.read_text(encoding="utf-8").splitlines() if path.is_file() else []


def _cut(top, limit):
    return [ln for ln in _scan_log() if "scan-limit" in ln and top.name in ln and f'"{limit}"' in ln]


def test_b200_repository_five_levels_down_is_found():
    top = _tree(5)
    assert ev.bash(f"rm -rf {ev.posix(top)}")
    assert ev.ps(f"Remove-Item -Recurse -Force '{top}'")


def test_b200_repository_six_levels_down_is_past_the_limit_and_logged():
    top = _tree(6)
    assert not ev.bash(f"rm -rf {ev.posix(top)}")
    assert _cut(top, "depth"), _scan_log()[-3:]


def _crowd(files):
    """`top` with `files` entries that are read before the folder holding the repository (NTFS lists by name)."""
    top = ev.FIX / f"crowd-{uuid.uuid4().hex[:8]}"
    top.mkdir()
    for i in range(files):
        os.close(os.open(top / f"a{i:05d}", os.O_CREAT | os.O_WRONLY))
    ev.put(top / "zz" / ".harness" / "ledger.json")
    return top


def test_b200_repository_within_the_entry_limit_is_found():
    top = _crowd(19_000)
    assert ev.bash(f"rm -rf {ev.posix(top)}")


def test_b200_past_20000_entries_the_call_is_allowed_and_logged():
    top = _crowd(20_100)
    assert not ev.bash(f"rm -rf {ev.posix(top)}")
    assert _cut(top, "entries"), _scan_log()[-3:]


def test_b200_node_modules_git_and_junctions_are_not_entered():
    import _winapi
    for skipped in ("node_modules", ".git"):
        top = ev.FIX / f"skip-{uuid.uuid4().hex[:8]}"
        ev.put(top / skipped / "p" / ".harness" / "ledger.json")
        assert not ev.bash(f"rm -rf {ev.posix(top)}"), skipped
    top = ev.FIX / f"junc-{uuid.uuid4().hex[:8]}"
    top.mkdir()
    target = _tree(1)
    _winapi.CreateJunction(str(target), str(top / "alias"))
    try:
        assert not ev.bash(f"rm -rf {ev.posix(top)}")
        assert ev.bash(f"rm -rf {ev.posix(target)}"), "control: the target itself holds a repository"
    finally:
        os.rmdir(top / "alias")


def test_b200_repositories_under_the_system_temp_folder_stay_exempt():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        ledger = ev.put(Path(tmp) / "r" / ".harness" / "ledger.json")
        assert not ev.decide("Write", {"file_path": str(ledger)})
        assert not ev.bash(f"rm -rf {ev.posix(Path(tmp) / 'r')}")


def test_b200_mklink_junction_and_hard_link_to_protected_files_are_denied():
    commands = ["cmd /c mklink /J alias .harness",
                "cmd /c mklink /j alias .harness",
                'cmd /c "mklink /J alias .harness"',
                "cmd /c mklink /H copy.json .harness\\ledger.json",
                f'cmd /c mklink /J alias "{ev.STATE / "agents"}"']
    ev.check(ev.bash, commands, True)
    ev.check(ev.ps, commands, True)


def test_b200_mklink_between_ordinary_files_is_allowed():
    commands = ["cmd /c mklink /J alias src", "cmd /c mklink /H copy.py src\\a.py"]
    ev.check(ev.bash, commands, False)
    ev.check(ev.ps, commands, False)


def test_b200_fsutil_hardlink_create_of_a_protected_file_is_denied():
    commands = ["fsutil hardlink create copy.json .harness\\ledger.json",
                "fsutil.exe hardlink create copy.json .claude\\settings.json",
                "fsutil hardlink create .harness\\ledger.json src\\a.py",
                "FSUTIL HARDLINK CREATE copy.json .harness\\ledger.json"]
    ev.check(ev.bash, commands, True)
    ev.check(ev.ps, commands, True)


def test_b200_other_fsutil_calls_are_allowed():
    commands = ["fsutil hardlink create copy.py src\\a.py", "fsutil hardlink list .harness\\ledger.json",
                "fsutil file queryfileid .harness\\ledger.json"]
    ev.check(ev.bash, commands, False)
    ev.check(ev.ps, commands, False)


# ---- B203: what clears a failure --------------------------------------------------------------------------------

X, Y = "tests/test_x.py", "tests/test_y.py"
BLOCK_X = f"latest recorded test run fails for {X}"
OK_OR_BREAK_Y = rn.SWITCH.replace("BREAK_IT", "BREAK_Y")


def _failed_once(name, files=None):
    """S1-T1 with a failure of tests/test_x.py on record, made outside any agent run."""
    r = rn._repo(name, files or {X: rn.SWITCH, Y: OK_OR_BREAK_Y}, {})
    assert rn._rt(r, X, env={"BREAK_IT": "1"}).rc == 1
    return r


def _bound_record(r, *files, role=rn.TESTER, env=None, rc=0):
    rn._agent(r, role)
    res = rn._rt(r, *files, by=role, env=env)
    assert res.rc == rc, res.all
    rn._close(r)


def _qualifying_other_file(r):
    """A record that satisfies verify by itself and does not touch test_x."""
    _bound_record(r, Y)


def test_b203_a_pass_inside_a_bound_run_of_a_test_role_clears_the_failure():
    for role in (rn.TESTER, rn.OTHER):
        r = _failed_once("b203_ok_" + role[:3])
        _bound_record(r, X, role=role)
        res = rn._verify(r, role)
        assert res.rc == 0, (role, res.all)


def test_b203_a_record_with_a_failed_file_does_not_clear_another_file():
    r = _failed_once("b203_mixed")
    _bound_record(r, X, Y, env={"BREAK_Y": "1"}, rc=1)  # x passes, y fails
    _qualifying_other_file(r)  # y is green again, x was only ever green in the mixed record
    rn._blocked(rn._verify(r), r, BLOCK_X)


def test_b203_a_pass_in_a_run_bound_to_other_product_code_does_not_clear():
    r = _failed_once("b203_unbound")
    rn._agent(r)
    path = Path(rn._env(r)["HARNESS_HOOK_STATE"]) / "agents" / "active.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["agents"][-1]["product_diff_hash"] = "1" * 64
    path.write_text(json.dumps(data), encoding="utf-8")
    assert rn._rt(r, X).rc == 0
    rn._close(r)
    time.sleep(1.1)
    _qualifying_other_file(r)
    rn._blocked(rn._verify(r), r, BLOCK_X)


def test_b203_a_pass_by_a_non_qualifying_role_does_not_clear():
    r = _failed_once("b203_role")
    _bound_record(r, X, role="e2e-runner")
    _qualifying_other_file(r)
    rn._blocked(rn._verify(r), r, BLOCK_X)


def test_b203_a_record_naming_a_file_that_is_not_a_test_file_does_not_clear():
    r = _failed_once("b203_name", {X: rn.SWITCH, Y: OK_OR_BREAK_Y, "tests/helper.py": rn.OK_FILE})
    _bound_record(r, X)
    path = r / ".harness" / "ledger.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    record = data["sprints"][0]["tasks"][0]["test_runs"][-1]
    extra = json.loads(json.dumps(record["files"][0]))  # run-tests refuses such a file, so the row is written by hand
    extra["path"] = "tests/helper.py"
    extra["command"] = [*extra["command"][:-1], "tests/helper.py"]
    record["files"].append(extra)
    path.write_text(json.dumps(data), encoding="utf-8")
    _qualifying_other_file(r)
    res = rn._verify(r)
    assert res.rc != 0 and h.task(r, "S1-T1")["state"] == "implemented", res.all
    # both stay failing: the hand-written row itself, and test_x, which that record therefore did not clear
    assert "latest recorded test run fails for tests/helper.py, tests/test_x.py" in res.all, res.all


# ---- B203: a failing run after a verify pass --------------------------------------------------------------------

def _verified(name, both=False):
    """S1-T1 verified on its commit; with `both`, S1-T2 is then committed on top and verified on its own commit."""
    r = rn._repo(name, {X: rn.SWITCH}, {})
    if not both:
        assert h.ledger(r, "block", "S1-T2", "--class", "EXTERNAL", "--cause", "not part of this case").rc == 0
    _bound_record(r, X)
    res = rn._verify(r)
    assert res.rc == 0, res.all
    if both:
        time.sleep(1.1)
        h.commit(r, "b.py", "y = 1\n", "work two", "Task: S1-T2")
        assert h.ledger_in(r, "commit-hook").rc == 0
        rn._agent(r)
        assert h.ledger(r, "run-tests", "S1-T2", "--by", rn.TESTER, "--", X, env=rn._env(r)).rc == 0
        rn._close(r)
        res = h.ledger(r, "verify", "S1-T2", "--result", "pass", "--evidence", "e", "--by", rn.TESTER, env=rn._env(r))
        assert res.rc == 0, res.all
    return r


def _regress(r, covered="S1-T1"):
    return h.ledger(r, "sprint-regression", "S1", "--by", rn.TESTER, "--covered-tasks", covered, "--evidence", "e",
                    env=rn._env(r))


def _verdict(r, tid="S1-T1"):
    return h.task(r, tid)["verify"]["result"]


def test_b203_a_failing_run_revokes_the_verify_pass_regression_and_approval():
    r = _verified("b203_revoke")
    time.sleep(1.1)
    _bound_record(r, X)
    res = _regress(r)
    assert res.rc == 0, res.all
    path = r / ".harness" / "ledger.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["approval"] = {"sprint": "S1", "head": h.head(r)}
    path.write_text(json.dumps(data), encoding="utf-8")
    assert _verdict(r) == "pass" and data["sprints"][0].get("regression")
    res = rn._rt(r, X, env={"BREAK_IT": "1"})  # outside any agent run: a failure always counts
    assert res.rc == 1 and "S1-T1" in res.out and "revoked" in res.out, res.all
    data = h.load_ledger(r)
    assert _verdict(r) == "fail"
    assert not data["sprints"][0].get("regression") and not data.get("approval"), data.get("approval")
    res = _regress(r)
    assert res.rc != 0, res.all


def test_b203_a_passing_run_does_not_restore_the_revoked_verify():
    r = _verified("b203_restore")
    assert rn._rt(r, X, env={"BREAK_IT": "1"}).rc == 1
    time.sleep(1.1)
    _bound_record(r, X)
    assert _verdict(r) == "fail"
    res = rn._verify(r)
    assert res.rc == 0 and _verdict(r) == "pass", res.all


def test_b203_a_passing_run_after_verify_revokes_nothing():
    r = _verified("b203_keep")
    res = rn._rt(r, X)
    assert res.rc == 0 and "revoked" not in res.out and _verdict(r) == "pass", res.all


def test_b203_a_failure_revokes_every_task_whose_code_it_ran_on():
    r = _verified("b203_sprint", both=True)
    assert (_verdict(r), _verdict(r, "S1-T2")) == ("pass", "pass")
    res = h.ledger(r, "run-tests", "S1-T2", "--by", rn.TESTER, "--", X, env={**rn._env(r), "BREAK_IT": "1"})
    assert res.rc == 1, res.all
    assert (_verdict(r), _verdict(r, "S1-T2")) == ("fail", "fail"), res.all


def test_b203_an_interrupted_run_after_verify_blocks_the_regression():
    body = ("import os, signal, sys, time\nif os.environ.get('KILL_LEDGER'):\n"
            "    os.kill(os.getppid(), signal.SIGTERM)\n    time.sleep(5)\nprint('PASS a')\n")
    r = rn._repo("b203_interrupted", {X: body}, {})
    assert h.ledger(r, "block", "S1-T2", "--class", "EXTERNAL", "--cause", "not part of this case").rc == 0
    _bound_record(r, X)
    res = rn._verify(r)
    assert res.rc == 0, res.all
    time.sleep(1.1)
    res = rn._rt(r, X, env={"KILL_LEDGER": "1"})
    assert res.rc != 0, res.all
    last = rn._records(r)[-1]
    assert [f["why"] for f in last["files"]] == ["started, no result"], last
    time.sleep(1.1)
    rn._agent(r)
    res = _regress(r)
    rn._close(r)
    assert res.rc != 0 and "S1-T1" in res.all, res.all


# ---- B204: the path of ledger.py held in a variable -------------------------------------------------------------

def _gate(command, agent="", tool="Bash"):
    data = {"tool_name": tool, "tool_input": {"command": command}, "cwd": str(h.SRC), "hook_event_name": "PreToolUse"}
    if agent:
        data["agent_type"] = agent
    res = h.run([h.PY, str(h.HOOKS / "rules_gate.py")], h.SRC, inp=json.dumps(data))
    assert res.rc == 0, res.all
    return '"deny"' in res.out


ARGS = "run-tests S1-T1 --by tdd-guide -- tests/test_x.py"
BASH_FORMS = [f"L=.harness-tools/ledger.py; python $L {ARGS}",
              f"L=tools/ledger.py && python \"$L\" {ARGS}",
              f"python ${{LEDGER}} {ARGS}",
              f"python -I \"$LEDGER\" {ARGS}",
              f"py -3.14 $LEDGER {ARGS}",
              f"uv run python $LEDGER {ARGS}",
              f"\"$PY\" tools/ledger.py {ARGS}",
              f"\"$PY\" \"$L\" {ARGS}",
              f"$LEDGER {ARGS}",
              f"python \"$ROOT/ledger.py\" {ARGS}",
              f"python $(echo tools/ledger.py) {ARGS}",
              f"python `echo tools/ledger.py` {ARGS}",
              f"bash -c 'python \"$L\" {ARGS}'"]
PS_FORMS = [f"$l = 'tools/ledger.py'; python $l {ARGS}",
            f"python $env:LEDGER {ARGS}",
            f"& python $ledger {ARGS}",
            f"& $py $ledger {ARGS}"]


def test_b204_variable_ledger_path_is_refused_for_the_main_session_in_bash():
    through = [(c, a) for c in BASH_FORMS for a in ("", "implementation-engineer") if not _gate(c, a)]
    assert not through, through


def test_b204_variable_ledger_path_is_refused_for_the_main_session_in_powershell_and_cmd():
    through = [c for c in PS_FORMS if not _gate(c, tool="PowerShell")]
    through += [c for c in [f"cmd /c python %LEDGER% {ARGS}"] if not _gate(c)]
    assert not through, through


def test_b204_the_same_variable_forms_are_allowed_to_a_test_agent():
    denied = [c for c in BASH_FORMS if _gate(c, rn.TESTER)]
    denied += [c for c in PS_FORMS if _gate(c, rn.TESTER, "PowerShell")]
    assert not denied, denied


def test_b204_other_commands_with_variables_are_allowed():
    commands = ["python $L status", "python \"$LEDGER\" next", "git log --oneline $BASE..HEAD",
                "python tools/ledger.py status # run-tests", "echo \"$L run-tests\""]
    denied = [c for c in commands if _gate(c)]
    assert not denied, denied


# ---- proposal 3 option 3: the account script, dry run only ------------------------------------------------------

SCRIPT = h.SRC / "tools" / "windows_account_setup.ps1"


def _pwsh(command, env=None):
    assert "-Apply" not in command, "these tests never apply anything"
    return subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-Command", command], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=180,
                          env={**os.environ, **(env or {})})


def _rights(root):
    r = subprocess.run(["icacls", str(root), "/t"], capture_output=True, text=True, errors="replace", timeout=60)
    assert r.returncode == 0, r.stderr
    return r.stdout


def _files_of(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None for p in sorted(root.rglob("*"))}


def _account_world():
    base = h.fresh("acct")
    home = h.fresh("acct-profile")  # pwsh writes its own caches into the profile: kept outside the protected world
    for rel in ("repo/.harness/ledger.json", "state/agents/active.json", "state/gpt_review_gate/receipts.jsonl",
                "pm/state/messages.jsonl", "pm/config/projects.json"):
        ev.put(base / rel)
    name = "hkt-" + uuid.uuid4().hex[:10]
    quoted = lambda p: "'" + str(p).replace("'", "''") + "'"
    command = (f"& {quoted(SCRIPT)} -RepoPath {quoted(base / 'repo')} -HookStateDir {quoted(base / 'state')} "
               f"-PmBridgeRoot {quoted(base / 'pm')} -BackupDir {quoted(base / 'backup')} -AccountName {name}")
    return base, name, command, {"USERPROFILE": str(home)}


def _no_account(name):
    r = _pwsh(f"if (Get-LocalUser -Name {name} -ErrorAction SilentlyContinue) {{ 'EXISTS' }} else {{ 'ABSENT' }}")
    assert r.stdout.strip() == "ABSENT", r.stdout + r.stderr


def test_account_script_without_apply_changes_nothing_and_prints_the_plan():
    base, name, command, env = _account_world()
    before = _files_of(base), _rights(base)
    r = _pwsh(command + " -Protect ledger,history,receipts,pmlog,pmregistry", env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "DRY RUN" in r.stdout and f"would create local account {name}" in r.stdout, r.stdout
    for target in ("repo\\.harness", "state\\agents", "state\\gpt_review_gate", "messages.jsonl", "projects.json"):
        assert f"protect: {base}" in r.stdout and target in r.stdout, (target, r.stdout)
    assert "would run: icacls" in r.stdout and "/inheritance:r" in r.stdout, r.stdout
    assert f"{name}:(OI)(CI)(M)" in r.stdout, r.stdout
    assert (_files_of(base), _rights(base)) == before
    assert not (base / "backup").exists()
    _no_account(name)


def test_account_script_undo_without_apply_changes_nothing():
    base, name, command, env = _account_world()
    ledger_dir = base / "repo" / ".harness"
    ev.put(base / "backup" / "manifest.json", json.dumps({
        "account": name, "createdAccount": True,
        "targets": [{"path": str(ledger_dir), "saved": str(base / "backup" / "rights.txt"),
                     "owners": [{"path": str(ledger_dir), "owner": "BUILTIN\\Users"}]}]}))
    before = _files_of(base), _rights(base)
    r = _pwsh(command + " -Undo", env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "DRY RUN" in r.stdout and "would run: icacls" in r.stdout, r.stdout
    assert f"account {name} does not exist; nothing to disable" in r.stdout, r.stdout
    assert (_files_of(base), _rights(base)) == before
    _no_account(name)


def test_account_script_has_an_operator_document():
    text = (h.SRC / "docs" / "SEPARATE_ACCOUNT.md").read_text(encoding="utf-8")
    assert "tools/windows_account_setup.ps1" in text and "-Apply" in text and "-Undo" in text


def _admin_member():
    r = _pwsh("@(Get-LocalGroupMember -SID 'S-1-5-32-544')[0].Name")
    assert r.returncode == 0 and r.stdout.strip(), "cannot list Administrators: " + r.stdout + r.stderr
    return r.stdout.strip()


def test_account_script_dry_run_warns_about_an_administrator_agent_account():
    admin = _admin_member().replace("'", "''")
    for extra in ("", " -AllowAdminAgent"):
        base, name, command, env = _account_world()
        before = _files_of(base), _rights(base)
        r = _pwsh(f"{command} -AgentAccount '{admin}'{extra}", env)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "DRY RUN" in r.stdout and "WARNING:" in r.stdout and "is in Administrators" in r.stdout, r.stdout
        assert "-AllowAdminAgent" in r.stdout, r.stdout
        assert "would run: icacls" in r.stdout, "the dry run must still print the plan"
        assert (_files_of(base), _rights(base)) == before
        _no_account(name)


def test_account_script_dry_run_does_not_warn_for_a_non_administrator_agent_account():
    base, name, command, env = _account_world()
    r = _pwsh(command + " -AgentAccount 'NT AUTHORITY\\LOCAL SERVICE'", env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "would run: icacls" in r.stdout and "is in Administrators" not in r.stdout, r.stdout
    _no_account(name)


# ---- sprint review findings (HK-CLOSE-1 fix batch) --------------------------------------------------------------

def _take_ledger_lock(r):
    """Hold the OS lock of the ledger as another writer would; returns the release function."""
    import msvcrt
    fd = os.open(r / ".harness" / "ledger.lock.os", os.O_CREAT | os.O_RDWR, 0o600)
    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def release():
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        os.close(fd)

    return release


def test_review_run_start_is_taken_under_the_ledger_lock():
    """A verify recorded while run-tests waits for the lock is older than the run."""
    r = rn._repo("rv_lock", {X: rn.SWITCH}, {})
    release = _take_ledger_lock(r)
    try:
        p = subprocess.Popen([h.PY, "-I", str(h.TOOLS / "ledger.py"), "run-tests", "S1-T1", "--by", rn.TESTER, "--", X],
                             cwd=r, env=h.base_env(rn._env(r)), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        time.sleep(8)
        assert p.poll() is None and not rn._records(r), "the run did not wait for the lock"
        released = time.time()
    finally:
        release()
    out = p.communicate(timeout=120)[0]
    assert p.returncode == 0, out
    (record,) = rn._records(r)
    assert record["start"] >= released, (record["start"], released)


KILLABLE = ("import os, signal, sys, time\nif os.environ.get('KILL_LEDGER'):\n"
            "    os.kill(os.getppid(), signal.SIGTERM)\n    time.sleep(5)\nprint('PASS a')\n")


def _interrupt(r, tid="S1-T1"):
    time.sleep(1.1)
    res = h.ledger(r, "run-tests", tid, "--by", rn.TESTER, "--", X, env={**rn._env(r), "KILL_LEDGER": "1"})
    last = h.task(r, tid)["test_runs"][-1]
    assert res.rc != 0 and [f["why"] for f in last["files"]] == ["started, no result"], (res.all, last)
    return last["id"]


def _edit_ledger(r, change):
    path = r / ".harness" / "ledger.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data), encoding="utf-8")


def _verified_one(name, body=None):
    r = rn._repo(name, {X: body or KILLABLE}, {})
    assert h.ledger(r, "block", "S1-T2", "--class", "EXTERNAL", "--cause", "not part of this case").rc == 0
    _bound_record(r, X)
    res = rn._verify(r)
    assert res.rc == 0, res.all
    return r


def test_review_an_old_verify_without_recorded_still_sees_an_interrupted_run():
    for name, drop in (("rv_old1", ("recorded",)), ("rv_old2", ("recorded", "run_stop", "run_start"))):
        r = _verified_one(name)

        def old(data):
            verify = data["sprints"][0]["tasks"][0]["verify"]
            for key in drop:
                del verify[key]

        _edit_ledger(r, old)
        run = _interrupt(r)
        time.sleep(1.1)
        rn._agent(r)
        res = _regress(r)
        rn._close(r)
        assert res.rc != 0 and run in res.all and "without a result" in res.all, (drop, res.all)


def test_review_an_old_verify_without_recorded_alone_blocks_nothing():
    r = _verified_one("rv_old_ok")
    _edit_ledger(r, lambda d: d["sprints"][0]["tasks"][0]["verify"].pop("recorded"))
    time.sleep(1.1)
    _bound_record(r, X)  # a finished run after the verify: it has a result
    rn._agent(r)
    res = _regress(r)
    rn._close(r)
    assert "without a result" not in res.all and "requires all non-blocked tasks" not in res.all, res.all


def _sprint_state(r):
    return h.load_ledger(r)["sprints"][0].get("state")


def test_review_sprint_close_refuses_an_interrupted_run_and_accepts_after_a_rerun():
    r = rn._repo("rv_close", {X: KILLABLE}, {})
    for tid in ("S1-T1", "S1-T2"):
        if tid == "S1-T2":  # committed only after S1-T1 is verified on its own commit
            time.sleep(1.1)
            h.commit(r, "b.py", "y = 1\n", "work two", "Task: S1-T2")
            assert h.ledger_in(r, "commit-hook").rc == 0
        rn._agent(r)
        rn._agent(r, "code-reviewer")
        res = h.ledger(r, "run-tests", tid, "--by", rn.TESTER, "--", X, env=rn._env(r))
        assert res.rc == 0, res.all
        rn._close(r)
        res = h.ledger(r, "verify", tid, "--result", "pass", "--evidence", "e", "--by", rn.TESTER, env=rn._env(r))
        assert res.rc == 0, res.all
        res = h.ledger(r, "review", tid, "--result", "accepted", "--findings", "0", "--by", "code-reviewer",
                       env=rn._env(r))
        assert res.rc == 0 and h.task(r, tid)["state"] == "done", res.all
    run = _interrupt(r, "S1-T2")
    res = h.ledger(r, "sprint-close", "S1", env=rn._env(r))
    assert res.rc != 0 and run in res.all and "S1-T2" in res.all, res.all
    assert _sprint_state(r) != "closed"
    time.sleep(1.1)
    rn._agent(r)
    assert h.ledger(r, "run-tests", "S1-T2", "--by", rn.TESTER, "--", X, env=rn._env(r)).rc == 0
    rn._close(r)
    for tid in ("S1-T1", "S1-T2"):
        res = h.ledger(r, "verify", tid, "--result", "pass", "--evidence", "e", "--by", rn.TESTER, env=rn._env(r))
        assert res.rc == 0, res.all
    res = h.ledger(r, "sprint-close", "S1", env=rn._env(r))
    assert res.rc == 0 and _sprint_state(r) == "closed", res.all


def test_review_a_failing_own_run_on_a_head_with_the_task_commit_revokes():
    """The later product commit is not recorded for any task; it still contains the task commit."""
    r = _verified("rv_with")
    h.commit(r, "c.py", "z = 1\n", "unrecorded work")
    res = rn._rt(r, X, env={"BREAK_IT": "1"})
    assert res.rc == 1 and _verdict(r) == "fail", res.all


def test_review_a_failing_own_run_on_a_head_without_the_task_commit_does_not_revoke():
    r = _verified("rv_without")
    assert h.git(r, "checkout", "-q", "-b", "side", "HEAD~1").rc == 0
    assert not (r / "a.py").exists(), "control: this head must not hold the task's code"
    rn._add(r, {X: rn.SWITCH})
    assert h.git(r, "commit", "-q", "-m", "tests only here").rc == 0
    res = rn._rt(r, X, env={"BREAK_IT": "1"})
    assert res.rc == 1 and "revoked" not in res.out and _verdict(r) == "pass", res.all


def test_review_run_tests_refuses_a_task_of_a_closed_sprint():
    r = _verified_one("rv_closed", rn.SWITCH)
    res = h.ledger(r, "sprint-close", "S1", "--force", env=rn._env(r))
    assert res.rc == 0, res.all
    before = h.load_ledger(r)["sprints"][0]
    res = rn._rt(r, X, env={"BREAK_IT": "1"})
    assert res.rc != 0 and "closed sprint" in res.all and "RUN " not in res.out, res.all
    assert h.load_ledger(r)["sprints"][0] == before, "a refused run changed the closed sprint"


def test_review_a_history_entry_with_a_pruned_head_is_skipped_not_fatal():
    r = rn._repo("rv_pruned", {X: rn.SWITCH}, {})
    assert h.ledger(r, "block", "S1-T2", "--class", "EXTERNAL", "--cause", "not part of this case").rc == 0
    _bound_record(r, X)
    path = Path(rn._env(r)["HARNESS_HOOK_STATE"]) / "agents" / "active.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    pruned = {**data["agents"][-1], "head_at_stop": "0123456789" * 4, "product_diff_hash": "1" * 64}
    data["agents"].insert(0, pruned)
    path.write_text(json.dumps(data), encoding="utf-8")
    res = rn._verify(r)
    assert res.rc == 0 and "Traceback" not in res.all and _verdict(r) == "pass", res.all
    data["agents"] = [pruned]  # alone it proves nothing: refused with a message, not a crash
    path.write_text(json.dumps(data), encoding="utf-8")
    res = rn._verify(r)
    assert res.rc != 0 and "no confirmed finished" in res.all and "Traceback" not in res.all, res.all


SUBST_FORMS = [f"$(which python) tools/ledger.py {ARGS}",
               f"\"$(command -v python3)\" tools/ledger.py {ARGS}",
               f"`which python` tools/ledger.py {ARGS}",
               f"$(which python) .harness-tools/ledger.py {ARGS}",
               f"$(which python) $L {ARGS}",
               f"$(which python) -I tools/ledger.py {ARGS}",
               f"true && $(which python) tools/ledger.py {ARGS}"]


def test_review_an_interpreter_given_by_a_substitution_is_judged_as_run_tests():
    through = [c for c in SUBST_FORMS if not _gate(c)]
    denied = [c for c in SUBST_FORMS if _gate(c, rn.TESTER)]
    assert not through and not denied, (through, denied)


def test_review_a_substitution_interpreter_with_another_command_is_allowed():
    commands = ["$(which python) tools/ledger.py status", "`which python` tools/ledger.py next",
                "$(which git) log --oneline -3"]
    denied = [c for c in commands if _gate(c)]
    assert not denied, denied


if __name__ == "__main__":
    pick = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit(h.run_all({n: f for n, f in globals().items() if pick in n}, workers=6))
