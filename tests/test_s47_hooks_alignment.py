"""S47: behavioral tests for the alignment of the source hooks with the installed ones (AC1-AC7).

Plain script: `python -I tests/test_s47_hooks_alignment.py`. All hook state, HOME and USERPROFILE point into one
temp folder (set BEFORE any hook module is imported). Nothing is created under the real scratch root.
"""
from __future__ import annotations

import atexit
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import traceback
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOKS = ROOT / "harness" / "hooks"
BOX = Path(tempfile.mkdtemp(prefix="s47t_")).resolve()


def _rm(path: Path) -> None:
    def ro(fn, p, _):
        try:
            os.chmod(p, stat.S_IWRITE)
            fn(p)
        except OSError:
            pass
    shutil.rmtree(path, onexc=ro)


atexit.register(_rm, BOX)

for _k in [k for k in os.environ if k.startswith(("CLAUDE", "CODEX", "HARNESS", "PM_BRIDGE", "SESSION_", "GIT_"))]:
    del os.environ[_k]
for _d in ("home", "hs", "chs", "pm", "gpt", "metrics", "qp"):
    (BOX / _d).mkdir()
os.environ.update({
    "HOME": str(BOX / "home"), "USERPROFILE": str(BOX / "home"), "PYTHONIOENCODING": "utf-8",
    "HARNESS_HOOK_STATE": str(BOX / "hs"), "CLAUDE_HOOK_STATE_DIR": str(BOX / "chs"),
    "PM_BRIDGE_STATE_DIR": str(BOX / "pm"), "CLAUDE_GPT_REVIEW_STATE": str(BOX / "gpt"),
    "CLAUDE_ROSETTA_MODE_FILE": str(BOX / "no_rosetta.json"), "HARNESS_METRICS_DIR": str(BOX / "metrics"),
    "CLAUDE_QUESTION_POLICY_STATE": str(BOX / "qp"),
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
})
sys.path.insert(0, str(HOOKS))


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, HOOKS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


agentio = load("_agentio")
_n = [0]


def fresh(name="d") -> Path:
    _n[0] += 1
    p = BOX / f"{name}{_n[0]}"
    p.mkdir()
    return p


def git(cwd, *args):
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


def repo() -> Path:
    p = fresh("repo")
    git(p, "init", "-q", "-b", "main")
    (p / "app.py").write_text("x = 1\n")
    git(p, "add", "app.py")
    git(p, "commit", "-q", "-m", "init")
    return p


def user_row(text: str, i: int = 0, **extra) -> dict:
    return {"type": "user", "uuid": str(uuid.uuid4()), "timestamp": f"2026-11-14T10:00:0{i}Z",
            "message": {"role": "user", "content": text}, **extra}


def transcript(*rows) -> str:
    p = fresh("tx") / f"{uuid.uuid4()}.jsonl"
    p.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return str(p)


def hook(script: str, payload: dict, *args, env=None, timeout=90):
    cp = subprocess.run([sys.executable, "-s", str(HOOKS / script), *args], input=json.dumps(payload),
                        capture_output=True, text=True, encoding="utf-8", errors="replace",
                        env={**os.environ, **(env or {})}, cwd=str(BOX), timeout=timeout)
    return cp


# ------------------------------------------------------------------------------------------------ AC1: go_gate
EDIT_REQUEST = "Please fix the bug in app.py"


def go_decision(tool: str, tool_input: dict, text: str, cwd: Path) -> tuple[str, str]:
    cp = hook("go_gate.py", {"session_id": "s47", "hook_event_name": "PreToolUse", "tool_name": tool,
                             "tool_input": tool_input, "cwd": str(cwd),
                             "transcript_path": transcript(user_row(text))}, "--harness-client=claude")
    assert cp.returncode == 0, (cp.returncode, cp.stderr[-500:])
    if not cp.stdout.strip():
        return "allow", ""
    hso = json.loads(cp.stdout)["hookSpecificOutput"]
    return hso["permissionDecision"], hso.get("permissionDecisionReason", "")


def edit_calls(r: Path) -> list:
    f = str(r / "app.py")
    return [("Edit", {"file_path": f, "old_string": "x = 1", "new_string": "x = 2"}),
            ("Write", {"file_path": f, "content": "x = 2\n"}),
            ("MultiEdit", {"file_path": f, "edits": [{"old_string": "x = 1", "new_string": "x = 2"}]}),
            ("NotebookEdit", {"notebook_path": str(r / "n.ipynb"), "new_source": "x"})]


def test_ac1_file_edit_tools_are_authorized_by_a_direct_request_only():
    r = repo()
    for tool, ti in edit_calls(r):
        got, why = go_decision(tool, ti, EDIT_REQUEST, r)
        assert got == "allow", f"{tool} with direct request: {got} {why[:200]}"
        got, _ = go_decision(tool, ti, "please look at the logs and tell me what you see", r)
        assert got == "deny", f"{tool} without request or GO must be denied, got {got}"


def test_ac1_shell_tools_still_need_go():
    r = repo()
    # go_gate does not gate MCP tools (not registered, not classified): backlog item B99 in docs/BACKLOG.md.
    calls = [("Bash", {"command": "echo x > app.py"}),
             ("PowerShell", {"command": "Remove-Item app.py"})]
    for tool, ti in calls:
        got, why = go_decision(tool, ti, EDIT_REQUEST, r)
        assert got == "deny", f"{tool} must still require GO, got {got} {why[:200]}"
        got, why = go_decision(tool, ti, "GO", r)  # control: the denial is the GO rule, not a broken sandbox
        assert got == "allow", f"{tool} with GO: {got} {why[:200]}"


def test_ac1_cancelled_edit_request_is_denied():
    r = repo()
    tool, ti = edit_calls(r)[0]
    got, _ = go_decision(tool, ti, "Fix the bug in app.py. Do not edit any files yet.", r)
    assert got == "deny", got


# ------------------------------------------------------------------------------------------------ AC2: detection
def requests_edit(text: str) -> bool:
    return agentio.operator_directly_requests_edit({"transcript_path": transcript(user_row(text))})


POSITIVE = ["Fix the bug in app.py", "Please update README.md", "Can you fix app.py?",
            "Add a retry to the upload. Thanks.", "The build is red.\nFix app.py",
            "Исправь баг в app.py", "Пожалуйста обнови README.md", "Можешь исправить app.py?",
            "Добавь проверку в app.py"]
NEGATIVE = [
    # explanatory
    "Explain what this does:\nfix the bug in app.py",
    "What does this line mean?\nFix the bug in app.py",
    "Translate this.\nFix the bug in app.py",
    "Объясни эту команду.\nИсправь баг в app.py",
    "Что значит эта строка?\nИсправь баг в app.py",
    "Переведи:\nОбнови README.md",
    # conditional / hypothetical
    "Fix app.py if the tests fail.",
    "Update README.md when the release is out.",
    "Suppose the build breaks.\nFix app.py.",
    "Imagine a user says this.\nDelete nothing.\nFix app.py.",
    "Исправь app.py, если тесты упадут.",
    "Когда тесты упадут, исправь app.py.",
    "Допустим, сборка сломана.\nИсправь app.py.",
    # indented or prompt-prefixed example lines
    "    Fix app.py", "\tFix app.py", "\n    Fix app.py",
    "The log says:\n    Fix app.py", "The log says:\n\tFix app.py",
    "$ fix app.py", "PS> update config.json", ">>> fix app.py", "// fix app.py", "# fix app.py",
    "The docs show:\n$ configure the server", "Вот вывод:\nPS> update config.json",
    "```\nFix app.py\n```", "> Fix app.py",
]


def test_ac2_plain_imperatives_are_edit_requests():
    missed = [t for t in POSITIVE if not requests_edit(t)]
    assert not missed, missed


def test_ac2_explanatory_conditional_and_example_text_is_not():
    wrong = [t for t in NEGATIVE if requests_edit(t)]
    assert not wrong, wrong


def test_ac2_authorization_snapshot_agrees_with_detection():
    data = {"transcript_path": transcript(user_row("    Fix app.py"))}
    assert agentio.operator_edit_authorization_snapshot(data) is None
    data = {"transcript_path": transcript(user_row("Fix app.py"))}
    assert agentio.operator_edit_authorization_snapshot(data)["text"] == "Fix app.py"


def test_ac2_later_plain_message_replaces_an_earlier_example():
    path = transcript(user_row("    Fix app.py", 1), user_row("Fix app.py", 2))
    assert agentio.operator_directly_requests_edit({"transcript_path": path}) is True
    path = transcript(user_row("Fix app.py", 1), user_row("    Fix app.py", 2))
    assert agentio.operator_directly_requests_edit({"transcript_path": path}) is False


# ------------------------------------------------------------------------------------------------ AC3: session close
AT = "2026-11-14T10:00:00+02:00"


def open_ids(*tasks) -> list:
    sc = sys.modules.get("session_close_gate") or load("session_close_gate")
    root = fresh("led")
    (root / ".harness").mkdir()
    (root / ".harness" / "ledger.json").write_text(json.dumps(
        {"sprints": [{"id": "S1", "state": "active", "tasks": list(tasks)}]}), encoding="utf-8")
    got = sc.ledger_open_tasks(root, set(), [])
    assert got is not None, "ledger unreadable"
    return [i for i, _ in got]


def task(tid="T1", state="todo", **extra):
    return {"id": tid, "state": state, **extra}


def marker(**over):
    m = {"class": "EXTERNAL", "cause": "0123456789", "at": AT}
    m.update(over)
    return {k: v for k, v in m.items() if v is not None}


def test_ac3_valid_blocked_marker_releases_the_task():
    for m in (marker(), marker(**{"class": "OPERATOR"}), marker(**{"class": "PROHIBITED"}),
              marker(at="2026-11-14T10:00:00Z")):
        assert open_ids(task(blocked=m)) == [], m


def test_ac3_invalid_blocked_marker_keeps_the_task_open():
    bad = [marker(**{"class": "OTHER"}), marker(**{"class": None}), marker(cause="123456789"),
           marker(cause="   short      "), marker(cause=None), marker(cause=1234567890123),
           marker(at=None), marker(at="2026-11-14T10:00:00"), marker(at="2026-11-14"),
           marker(at="yesterdayT10:00"), marker(at=1700000000), "EXTERNAL", True]
    wrong = [m for m in bad if open_ids(task(blocked=m)) != ["T1"]]
    assert not wrong, wrong


def test_ac3_disposition_recorded_closes_and_missing_stays_open():
    for st in ("superseded", "deferred"):
        good = {"state": st, "reason": "replaced by T9"}
        assert open_ids(task(state=st, disposition=good)) == [], st
        for bad in (None, {}, {"state": st}, {"state": st, "reason": "  "}, {"reason": "x"},
                    {"state": "deferred" if st == "superseded" else "superseded", "reason": "why"}, "why"):
            extra = {} if bad is None else {"disposition": bad}
            assert open_ids(task(state=st, **extra)) == ["T1"], (st, bad)
        # a valid block does not rescue a disposition state that has no recorded disposition
        assert open_ids(task(state=st, blocked=marker())) == ["T1"], st


def test_ac3_disposition_on_a_live_state_does_not_close_and_done_does():
    disp = {"state": "todo", "reason": "why"}
    assert open_ids(task(disposition=disp), task("T2", "done")) == ["T1"]


def test_ac3_marker_written_by_ledger_block_is_accepted():
    r = repo()
    (r / ".harness").mkdir()
    path = r / ".harness" / "ledger.json"

    def led(*args):
        cp = subprocess.run([sys.executable, str(ROOT / "tools" / "ledger.py"), *args], cwd=str(r),
                            capture_output=True, text=True, env={**os.environ, "HARNESS_LEDGER": str(path)}, timeout=60)
        assert cp.returncode == 0, (args, cp.stdout, cp.stderr)

    path.write_text(json.dumps({"sprints": [], "events": []}), encoding="utf-8")
    led("sprint-add", "--id", "S1", "--title", "t")
    led("task-add", "--sprint", "S1", "--id", "S1-T1", "--title", "t", "--criterion", "c")
    led("block", "S1-T1", "--class", "EXTERNAL", "--cause", "vendor API returns 503")
    written = json.loads(path.read_text(encoding="utf-8"))["sprints"][0]["tasks"][0]["blocked"]
    assert agentio.valid_blocked_marker(written), written


# ------------------------------------------------------------------------------------------------ AC4: plan gate
def prompt_payload(text: str, tx: str, pid: str, sid: str) -> dict:
    return {"hook_event_name": "UserPromptSubmit", "session_id": sid, "transcript_path": tx,
            "prompt_id": pid, "prompt": text, "cwd": str(BOX)}


def exit_payload(tx: str, pid: str, sid: str) -> dict:
    return {"hook_event_name": "PreToolUse", "session_id": sid, "transcript_path": tx, "prompt_id": pid,
            "permission_mode": "bypassPermissions", "tool_name": "ExitPlanMode", "tool_input": {},
            "tool_use_id": "tu1", "cwd": str(BOX)}


def plan_exit_allowed(cp) -> bool:
    assert cp.returncode == 0, (cp.returncode, cp.stderr[-500:])
    out = cp.stdout.strip()
    return not out or json.loads(out).get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


def append_row(tx: str, row: dict) -> None:
    # Real client order: UserPromptSubmit fires first, the transcript row is written afterwards.
    with open(tx, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def marker_of(tx: str) -> Path:
    return BOX / "chs" / "claude_plan_approval" / f"{Path(tx).stem}.json"


def test_ac4_recordable_prompt_records_and_can_authorize_once():
    for text in ("Fix the bug in app.py", "GO"):
        sid, pid = str(uuid.uuid4()), str(uuid.uuid4())
        tx = transcript()
        cp = hook("plan_approval_gate.py", prompt_payload(text, tx, pid, sid))
        assert (cp.returncode, cp.stdout.strip()) == (0, ""), (cp.returncode, cp.stdout, cp.stderr)
        append_row(tx, user_row(text, prompt_id=pid))
        receipt = json.loads(marker_of(tx).read_text(encoding="utf-8"))["prompt_event_receipts"][pid]
        assert receipt["eligible"] is True and receipt["consumed"] is False, receipt
        # positive control for the unrecorded-prompt test below
        assert plan_exit_allowed(hook("plan_approval_gate.py", exit_payload(tx, pid, sid))), text
        assert not plan_exit_allowed(hook("plan_approval_gate.py", exit_payload(tx, pid, sid))), "replayed"


def test_ac4_unrecordable_prompt_passes_logs_value_free_and_never_authorizes():
    log = BOX / "chs" / "claude_plan_approval" / "prompt_record_failures.log"
    for text in ("Fix the bug in app.py SENTINELVALUE42", "GO"):
        sid, pid = str(uuid.uuid4()), str(uuid.uuid4())
        tx = transcript()
        marker_of(tx).parent.mkdir(parents=True, exist_ok=True)
        before = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        with agentio.file_lock(marker_of(tx), wait=2.0) as got:
            assert got, "test could not take the lock"
            cp = hook("plan_approval_gate.py", prompt_payload(text, tx, pid, sid))
        assert (cp.returncode, cp.stdout.strip()) == (0, ""), ("prompt was blocked", cp.returncode, cp.stdout,
                                                               cp.stderr)
        append_row(tx, user_row(text, prompt_id=pid))
        new = log.read_text(encoding="utf-8").splitlines()[len(before):]
        assert len(new) == 1, new
        row = json.loads(new[0])
        assert set(row) == {"ts", "session_id", "prompt_id", "error"}, row
        assert (row["session_id"], row["prompt_id"], row["error"]) == (sid, pid, "record_returned_false"), row
        assert "SENTINELVALUE42" not in new[0] and Path(tx).stem not in new[0], new[0]
        assert not plan_exit_allowed(hook("plan_approval_gate.py", exit_payload(tx, pid, sid))), \
            f"unrecorded prompt authorized a plan exit: {text}"


def test_ac4_unrecorded_prompt_cannot_ride_on_an_earlier_receipt():
    sid, p1, p2 = (str(uuid.uuid4()) for _ in range(3))
    tx = transcript()
    assert hook("plan_approval_gate.py", prompt_payload("Fix app.py", tx, p1, sid)).stdout.strip() == ""
    append_row(tx, user_row("Fix app.py", 1, prompt_id=p1))
    with agentio.file_lock(marker_of(tx), wait=2.0) as got:
        assert got
        assert hook("plan_approval_gate.py", prompt_payload("Fix other.py", tx, p2, sid)).stdout.strip() == ""
    append_row(tx, user_row("Fix other.py", 2, prompt_id=p2))
    for pid in (p2, p1):
        assert not plan_exit_allowed(hook("plan_approval_gate.py", exit_payload(tx, pid, sid))), pid


def test_ac4_exception_while_recording_logs_only_the_class_name():
    pg = load("plan_approval_gate")
    sid, pid = str(uuid.uuid4()), str(uuid.uuid4())
    log = BOX / "chs" / "claude_plan_approval" / "prompt_record_failures.log"
    pg._log_prompt_record_failure({"session_id": "C:\\secret\\path", "prompt_id": "not-a-uuid"},
                                  "boom at C:\\secret\\path SENTINELVALUE43")
    last = log.read_text(encoding="utf-8").splitlines()[-1]
    row = json.loads(last)
    assert (row["session_id"], row["prompt_id"], row["error"]) == (None, None, "unknown"), row
    assert "SENTINELVALUE43" not in last and "secret" not in last
    pg._log_prompt_record_failure({"session_id": sid, "prompt_id": pid}, "PermissionError")
    assert json.loads(log.read_text(encoding="utf-8").splitlines()[-1])["error"] == "PermissionError"


# ------------------------------------------------------------------------------------------------ AC5: question policy
WIDE_ONLY = ["Run the database migration now?", "Publish the package now?", "Overwrite the config file?",
             "Revert the last commit?", "Rollback the release?", "Truncate the table?"]


def test_ac5_wide_list_is_imported_from_the_source_gate():
    qp = load("question_policy")
    import ask_routing_gate
    assert Path(ask_routing_gate.__file__).resolve() == HOOKS / "ask_routing_gate.py", ask_routing_gate.__file__
    assert qp.DESTRUCTIVE_RE is ask_routing_gate.DESTRUCTIVE_RE
    assert qp.collect_text is ask_routing_gate.collect_text
    for q in WIDE_ONLY:
        assert qp.risk_class([{"question": q, "header": "h", "options": [
            {"label": "Yes (Recommended)", "description": "do it"}]}]), q


def test_ac5_wide_list_question_is_not_auto_answered():
    (BOX / "qp" / "config.json").write_text(json.dumps({"pending_mode": "probe", "idle_minutes": 10}),
                                            encoding="utf-8")
    tx = transcript(user_row("hello", timestamp="2020-01-01T00:00:00Z") | {"timestamp": "2020-01-01T00:00:00Z"})

    def ask(question):
        cp = hook("question_policy.py", {"session_id": "s47", "hook_event_name": "PreToolUse",
                                         "tool_name": "AskUserQuestion", "transcript_path": tx,
                                         "tool_input": {"questions": [{"question": question, "header": "Next", "options": [
                                             {"label": "Yes (Recommended)", "description": "go on"},
                                             {"label": "No", "description": "wait"}]}]}})
        assert cp.returncode == 0, cp.stderr[-400:]
        return cp.stdout.strip()

    control = ask("Use the blue theme?")
    assert json.loads(control)["hookSpecificOutput"]["permissionDecision"] == "allow", control
    for q in WIDE_ONLY + ["Запустить миграцию базы сейчас?"]:
        assert ask(q) == "", f"auto-answered a destructive question: {q}"


# ------------------------------------------------------------------------------------------------ AC6: scratch cleanup
def test_ac6_real_script_refuses_paths_outside_the_fixed_root():
    r = fresh("outside")
    root = r"D:\tmp\scratch_worktrees"
    for arg in (str(r), str(HOOKS), root, root + r"\a\b", root + r"\..\x", "relative",
                root + r"\s47-does-not-exist"):
        cp = hook("scratch_cleanup.py", {}, "--dry-run", arg)
        row = json.loads(cp.stdout)
        assert (cp.returncode, row["status"]) == (1, "refused"), (arg, cp.stdout, cp.stderr)
    assert r.is_dir()


def cleanup_in(root: Path, target: Path, sid="s47-owner"):
    """Run the source script with --dry-run; only the fixed root and state files are redirected to temp."""
    policy = BOX / "policy.jsonl"
    code = ("import importlib.util,sys,pathlib\n"
            "s=importlib.util.spec_from_file_location('sc',sys.argv[1]);m=importlib.util.module_from_spec(s)\n"
            "s.loader.exec_module(m)\n"
            "m.SCRATCH_ROOT=sys.argv[2];m.POLICY_LEDGER=pathlib.Path(sys.argv[3]);m.AUDIT=pathlib.Path(sys.argv[4])\n"
            "sys.argv=['sc','--dry-run',sys.argv[5]];m.main()\n")
    cp = subprocess.run([sys.executable, "-c", code, str(HOOKS / "scratch_cleanup.py"), str(root), str(policy),
                         str(BOX / "audit.jsonl"), str(target)], capture_output=True, text=True, timeout=90,
                        env={**os.environ, "CLAUDE_CODE_SESSION_ID": sid})
    assert cp.stdout.strip(), cp.stderr[-800:]
    return cp.returncode, json.loads(cp.stdout)


def test_ac6_non_worktree_dirty_and_unmerged_are_refused_and_preserved():
    main = repo()
    root = fresh("root")

    def worktree(name):
        p = root / name
        git(main, "worktree", "add", "-q", "-b", name, str(p))
        with open(BOX / "policy.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"path": str(p), "sid": "s47-owner"}) + "\n")
        return p

    clean = worktree("clean")
    code, row = cleanup_in(root, clean)
    assert (code, row["status"]) == (0, "eligible"), row  # positive control
    assert clean.is_dir()

    plain = root / "plain"
    plain.mkdir()
    (plain / "f").write_text("x")
    standalone = root / "standalone"
    standalone.mkdir()
    git(standalone, "init", "-q")
    dirty = worktree("dirty")
    (dirty / "app.py").write_text("changed\n")
    untracked = worktree("untracked")
    (untracked / "new.txt").write_text("x")
    unmerged = worktree("unmerged")
    (unmerged / "u.txt").write_text("x")
    git(unmerged, "add", "u.txt")
    git(unmerged, "commit", "-q", "-m", "u")
    detached = worktree("detached")
    git(detached, "checkout", "-q", "--detach")
    cases = [(plain, "not a registered git worktree"), (standalone, "standalone"), (dirty, "changes"),
             (untracked, "changes"), (unmerged, "not merged"), (detached, "detached")]
    for target, why in cases:
        code, row = cleanup_in(root, target)
        assert (code, row["status"]) == (1, "refused"), (target.name, row)
        assert why in row["reason"], (target.name, row)
        assert target.is_dir(), target.name
    code, row = cleanup_in(root, clean, sid="someone-else")
    assert (code, row["status"]) == (1, "refused"), row


# ------------------------------------------------------------------------------------------------ AC7: build
def test_ac7_build_ships_both_new_hooks_for_claude_and_codex():
    clone = fresh("clone") / "src"
    shutil.copytree(ROOT, clone, ignore=shutil.ignore_patterns(".git", "out", "__pycache__"))
    cp = subprocess.run([sys.executable, "tools/build.py", "--python", sys.executable.replace("\\", "/")],
                        cwd=str(clone), capture_output=True, text=True, timeout=180)
    assert cp.returncode == 0, (cp.stdout[-800:], cp.stderr[-800:])
    for client in ("claude", "codex"):
        for name in ("ask_routing_gate.py", "scratch_cleanup.py"):
            built = clone / "out" / client / "hooks" / name
            assert built.is_file(), f"{client}: {name} missing"
            assert built.read_bytes() == (HOOKS / name).read_bytes(), f"{client}: {name} differs from source"


if __name__ == "__main__":
    failed = 0
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)
             and (len(sys.argv) < 2 or any(a in n for a in sys.argv[1:]))]
    for n, f in tests:
        try:
            f()
            print(f"PASS {n}")
        except Exception:  # noqa: BLE001
            failed += 1
            print(f"FAIL {n}\n{traceback.format_exc()}")
    print(f"{len(tests) - failed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
