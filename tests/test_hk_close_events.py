"""Functional tests for HK-CLOSE-3 (backlog B206, B208, B209 and stage 4 of docs/DESIGN_EVENT_FORMAT.md).

Every hook under test runs as a real process with its state, homes and config inside a temporary folder.
Run: python -I tests/test_hk_close_events.py"""
import hashlib
import importlib.util
import inspect
import io
import json
import os
import shutil
import subprocess
import sys
import time
import tracemalloc
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import hv2  # noqa: E402

HOOKS = HERE.parent / "harness" / "hooks"
sys.path.insert(0, str(HOOKS))
import _agentio  # noqa: E402
import _report_common  # noqa: E402

PY = sys.executable
PATCH = "*** Begin Patch\n*** Update File: src/app.py\n@@\n-a\n+b\n*** End Patch"
PLAN = "1. Edit the parser module in src/app.py\n2. Run the unit tests for the parser"
ASKED = "2026-12-30T10:00:00Z"
ASKED_TS = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc).timestamp()


def clean_env(d, **extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HARNESS_", "CLAUDE_", "ANTHROPIC_")) and k != "CODEX_HOME"}
    env.update(HARNESS_HOOK_STATE=str(d / "state"), HARNESS_METRICS_DIR=str(d / "metrics"),
               HARNESS_HOOK_CONFIG=str(d / "no-config.json"), CLAUDE_CONTROL_PLANE_HOME=str(d / "home"),
               CODEX_HOME=str(d / "codex"), USERPROFILE=str(d / "user"), HOME=str(d / "user"),
               PYTHONIOENCODING="utf-8")
    env.update(extra)
    return env


def run(script, payload, env, *args):
    return subprocess.run([PY, "-I", str(script), *args], input=json.dumps(payload), capture_output=True, text=True,
                          encoding="utf-8", env=env, timeout=60)


def jsonl(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8", newline="\n")
    return str(path)


def item(payload):
    return {"type": "response_item", "timestamp": ASKED, "payload": payload}


def said(role, text):
    return item({"type": "message", "role": role,
                 "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}]})


def local_shell(argv):
    return item({"type": "local_shell_call", "call_id": "s1", "action": {"type": "exec", "command": argv}})


def fn_shell(argv):
    return item({"type": "function_call", "name": "shell", "call_id": "f1",
                 "arguments": json.dumps({"command": argv})})


def custom_patch():
    return item({"type": "custom_tool_call", "name": "apply_patch", "call_id": "c1", "input": PATCH})


def stop(d, *rows, session="sess", env=None, raw_path=None):
    """True when the Stop check of the plan gate blocks the turn made of `rows`."""
    tp = raw_path or jsonl(d / "t.jsonl", [said("user", "Fix the parser"), *rows, said("assistant", "Done.")])
    p = run(HOOKS / "plan_first_gate.py", {"hook_event_name": "Stop", "session_id": session, "transcript_path": tp},
            env or clean_env(d))
    assert p.returncode == 0, p.stderr
    assert "Traceback" not in p.stderr, p.stderr
    return bool(p.stdout.strip()) and json.loads(p.stdout).get("decision") == "block"


# ---------- B206 ----------
def test_b206_custom_tool_patch_is_seen():
    assert stop(hv2.fresh("cl-custom"), custom_patch())


def test_b206_patch_run_through_local_shell_call_is_seen():
    """A patch recorded as local_shell_call: the argv runs the apply_patch program."""
    missed = []
    for argv in (["apply_patch", PATCH], ["bash", "-lc", "apply_patch <<'EOF'\n" + PATCH + "\nEOF"]):
        if not stop(hv2.fresh("cl-lspatch"), local_shell(argv)):
            missed.append(argv[0])
    assert not missed, f"patch recorded as local_shell_call not seen by the stop check: {missed}"


# ---------- B209 ----------
def test_b209_combined_shell_flags_are_unwrapped():
    forms = [["bash", "-ilc"], ["bash", "-cl"], ["sh", "-ec"], ["zsh", "-ic"], ["/usr/bin/bash", "--login", "-c"],
             ["C:\\Program Files\\Git\\bin\\bash.exe", "-lic"], ["bash", "-e", "-o", "pipefail", "-c"]]
    missed, false_blocks = [], []
    for n, flags in enumerate(forms):
        for make in (local_shell, fn_shell):
            if not stop(hv2.fresh(f"cl-flag{n}"), make([*flags, "git commit -m x"])):
                missed.append((flags, make.__name__))
        if stop(hv2.fresh(f"cl-flagro{n}"), local_shell([*flags, "git status"])):
            false_blocks.append(flags)
    assert not missed and not false_blocks, (missed, false_blocks)


def test_b209_malformed_arguments_keep_their_keys():
    def inputs(payload):
        d = hv2.fresh("cl-raw")
        return [r["input"] for r in _agentio.records(jsonl(d / "t.jsonl", [item(payload)])) if r["kind"] == "tool_use"]

    for bad in ("not json {", "[1, 2]", '"text"', "[" * 100000):
        assert inputs({"type": "function_call", "name": "shell", "arguments": bad}) == [{"raw": bad}], bad[:20]
    assert inputs({"type": "custom_tool_call", "name": "apply_patch", "input": PATCH}) == [{"input": PATCH}]
    assert inputs({"type": "function_call", "name": "shell", "arguments": '{"command":"ls"}'}) == [{"command": "ls"}]


def test_b209_full_tail_read_does_not_hold_every_row():
    d = hv2.fresh("cl-big")
    path = d / "big.jsonl"
    row = json.dumps({"type": "system", "n": 0, "pad": "x" * 1000})
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for _ in range(30_000):  # about 30 MB
            fh.write(row + "\n")
    tracemalloc.start()
    seen = sum(1 for _ in _report_common._tail_rows(path, full=True))
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert seen == 30_000
    assert peak < 5_000_000, f"peak {peak} bytes for a {path.stat().st_size} byte log"


def test_b209_tiers_file_version_is_checked():
    for version in (2, 0, "1", True, 1.0, None):
        d = gate_dir("cl-ver", tiers(version=version, codex_model="gpt-7-luna"))
        p = spawn(d, "spawn_agent", model="gpt-7-luna", reasoning_effort="medium", agent_type="x")
        assert denied(p), f"version {version!r} was applied"
        assert "model_tiers.json" in p.stderr, f"version {version!r} not reported: {p.stderr!r}"
    d = gate_dir("cl-ver1", tiers(codex_model="gpt-7-luna"))
    assert not denied(spawn(d, "spawn_agent", model="gpt-7-luna", reasoning_effort="medium", agent_type="x"))


# ---------- B208 ----------
def tiers(floor=(5, 5), codex_model="gpt-6-luna", version=1):
    return json.dumps({"version": version, "tiers": {"agent": {
        "claude": {"model": "sonnet", "min_version": list(floor), "effort": "medium"},
        "codex": {"model": codex_model, "effort": "medium"}}}}).encode()


def gate_dir(name, content):
    d = hv2.fresh(name)
    for f in ("agent_model_gate.py", "_agentio.py", "agent_visibility.py"):
        shutil.copy2(HOOKS / f, d / f)
    if content is not None:
        (d / "model_tiers.json").write_bytes(content)
    return d


def spawn(d, tool, env=None, **ti):
    p = run(d / "agent_model_gate.py", {"tool_name": tool, "tool_input": ti, "cwd": str(d)}, env or clean_env(d))
    assert p.returncode in (0, 2), p.stderr
    return p


def denied(p):
    return p.returncode != 0 or '"deny"' in p.stdout


def alias_denied(d, pinned, via="env"):
    env = clean_env(d)
    if via == "env" and pinned is not None:
        env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = pinned
    elif pinned is not None:
        (d / "home").mkdir(exist_ok=True)
        (d / "home" / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": pinned}}),
                                                  encoding="utf-8")
    return denied(spawn(d, "Agent", env=env, model="sonnet", subagent_type="x"))


OLD_PINS = ("claude-sonnet-4-5-20250929", "claude-sonnet-4-20250514", "claude-sonnet-5-4", "claude-3-5-sonnet-20241022",
            "claude-3-7-sonnet-latest", "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            "claude-sonnet-4-5@20250929", "claude-opus-4-1-20250805", "claude-haiku-4-5")
NEW_PINS = (None, "claude-sonnet-5-5", "claude-sonnet-5-6-20261001", "claude-sonnet-6",
            "us.anthropic.claude-sonnet-5-5-v1:0")


def test_b208_floor_applies_to_the_alias_pinned_to_an_old_version():
    for via in ("env", "settings"):
        d = gate_dir("cl-alias", tiers())
        wrong = [p for p in OLD_PINS if not alias_denied(d, p, via)]
        assert not wrong, (via, "allowed below the floor", wrong)
        wrong = [p for p in NEW_PINS if alias_denied(gate_dir("cl-alias-ok", tiers()), p, via)]
        assert not wrong, (via, "denied at or above the floor", wrong)


def test_b208_floor_applies_to_a_claude_3_sonnet_pin():
    assert alias_denied(gate_dir("cl-alias3", tiers()), "claude-3-sonnet-20240229"), \
        "the alias pinned to Claude 3 Sonnet is allowed although the floor is 5.5"


def test_b208_floor_applies_to_an_agent_definition_and_to_inheritance():
    for case in ("frontmatter", "inherit"):
        d = gate_dir("cl-path-" + case, tiers())
        env = clean_env(d, ANTHROPIC_DEFAULT_SONNET_MODEL="claude-sonnet-4-5")
        if case == "frontmatter":
            (d / "home" / "agents").mkdir(parents=True)
            (d / "home" / "agents" / "x.md").write_text("---\nname: x\nmodel: sonnet\n---\n", encoding="utf-8")
        else:
            env["CLAUDE_CODE_SUBAGENT_MODEL"] = "sonnet"
        assert denied(spawn(d, "Agent", env=env, subagent_type="x")), case
        env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = "claude-sonnet-5-5"
        assert not denied(spawn(d, "Agent", env=env, subagent_type="x")), case


def test_b208_bad_file_is_reported_on_allow_and_on_deny():
    d = gate_dir("cl-report", b"{")
    for model, expect_deny in (("claude-sonnet-5-5", False), ("claude-sonnet-4-5", True)):
        p = spawn(d, "Agent", model=model, subagent_type="x")
        assert denied(p) is expect_deny, model
        assert "model_tiers.json" in p.stderr
        assert "model_tiers.json" in json.loads(p.stdout)["systemMessage"], p.stdout
    good = spawn(gate_dir("cl-noreport", tiers()), "Agent", model="sonnet", subagent_type="x")
    assert "model_tiers" not in good.stdout + good.stderr


def test_b208_bad_file_keeps_a_raised_floor_seen_before():
    d = gate_dir("cl-keep", tiers(floor=(6, 0), codex_model="gpt-7-luna"))
    assert denied(spawn(d, "Agent", model="claude-sonnet-5-5", subagent_type="x"))
    for bad in (b"{", None, b"[]", tiers(floor=(5, 5), version=9)):
        if bad is None:
            (d / "model_tiers.json").unlink()
        else:
            (d / "model_tiers.json").write_bytes(bad)
        assert denied(spawn(d, "Agent", model="claude-sonnet-5-5", subagent_type="x")), f"floor lost on {bad!r}"
        assert not denied(spawn(d, "Agent", model="claude-sonnet-6-0", subagent_type="x"))
        assert denied(spawn(d, "spawn_agent", model="gpt-6-luna", reasoning_effort="medium", agent_type="x")), bad


def test_b208_forged_saved_tiers_never_weaken_the_floor():
    d = gate_dir("cl-forge", tiers())
    spawn(d, "Agent", model="sonnet", subagent_type="x")
    saved = list((d / "state").rglob("*last_tiers.json"))
    assert len(saved) == 1, saved
    (d / "model_tiers.json").write_bytes(b"{")
    weak = {"claude": {"model": "sonnet", "min_version": [1, 0], "effort": "medium"},
            "codex": {"model": "gpt-5-sol", "effort": "low"}}
    for content in (json.dumps(weak).encode(), b"{", b"[" * 100000):
        saved[0].write_bytes(content)
        assert denied(spawn(d, "Agent", model="claude-sonnet-5-4", subagent_type="x"))
        assert denied(spawn(d, "spawn_agent", model="gpt-5-sol", reasoning_effort="low", agent_type="x"))
    saved[0].unlink()
    saved[0].mkdir()  # the saved file cannot be read at all
    assert denied(spawn(d, "Agent", model="claude-sonnet-5-4", subagent_type="x"))


# ---------- stage 4: the hook that writes ----------
def post(tool="Edit", session="sess", **over):
    ti = {"file_path": "src/app.py", "old_string": "SECRET-OLD", "new_string": "SECRET-NEW"}
    data = {"hook_event_name": "PostToolUse", "session_id": session, "tool_name": tool, "tool_input": ti,
            "tool_response": {"success": True}, "cwd": "SECRET-CWD"}
    data.update(over)
    return data


def log_event(d, payload, env=None):
    p = run(HOOKS / "event_log.py", payload, env or clean_env(d))
    assert p.returncode == 0 and p.stdout == "", (p.returncode, p.stdout, p.stderr)


def log_files(d):
    return sorted((d / "state").rglob("event_log/*.jsonl"))


def lines(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_stage4_one_line_per_edit_without_content():
    d = hv2.fresh("cl-log")
    log_event(d, post())
    log_event(d, post("Bash", tool_input={"command": "git commit -m SECRET-MSG"}))
    log_event(d, post("Bash", tool_input={"command": "git status"}))
    log_event(d, post("apply_patch", tool_input={"command": PATCH}, turn_id="t"))
    log_event(d, post("Read"))
    log_event(d, post(session=""))
    log_event(d, post(tool_response={"success": False}))
    log_event(d, post(agent_type="reviewer"))
    (path,) = log_files(d)
    got = [(r["tool"], r["kind"], r["mutating"], r["agent"]) for r in lines(path)]
    assert got == [("Edit", "edit", True, False), ("Bash", "shell", True, False), ("Bash", "shell", False, False),
                   ("apply_patch", "edit", True, False), ("Edit", "edit", True, True)], got
    assert all(set(r) == {"ts", "tool", "kind", "mutating", "agent"} for r in lines(path))
    assert "SECRET" not in path.read_text(encoding="utf-8") and "src/app" not in path.read_text(encoding="utf-8")


def test_stage4_the_session_id_never_becomes_a_path():
    d = hv2.fresh("cl-trav")
    log_event(d, post(session="..\\..\\..\\evil/../x"))
    (path,) = log_files(d)
    assert path.parent == d / "state" / "event_log"
    assert not list(d.rglob("evil*"))


def test_stage4_bad_payload_or_unwritable_state_never_blocks_the_tool():
    d = hv2.fresh("cl-nowrite")
    p = subprocess.run([PY, "-I", str(HOOKS / "event_log.py")], input="{not json", capture_output=True, text=True,
                       env=clean_env(d), timeout=60)
    assert (p.returncode, p.stdout) == (0, "")
    (d / "state").write_text("a file where the state folder should be", encoding="utf-8")
    log_event(d, post())


def test_stage4_parallel_writers_lose_no_line():
    d = hv2.fresh("cl-par")
    env = clean_env(d)
    procs = [subprocess.Popen([PY, "-I", str(HOOKS / "event_log.py")], stdin=subprocess.PIPE, env=env, text=True)
             for _ in range(16)]
    for p in procs:
        p.stdin.write(json.dumps(post()))
        p.stdin.close()
    assert [p.wait(timeout=60) for p in procs] == [0] * 16
    (path,) = log_files(d)
    assert len(lines(path)) == 16


def test_stage4_log_is_bounded_and_keeps_the_newest_line():
    d = hv2.fresh("cl-bound")
    log_event(d, post())
    (path,) = log_files(d)
    old = json.dumps({"ts": 1, "tool": "Edit", "kind": "edit", "mutating": True, "agent": False, "pad": "x" * 100})
    path.write_text((old + "\n") * 3000, encoding="utf-8", newline="\n")  # over 256 000 bytes
    log_event(d, post("Write"))
    assert path.stat().st_size <= 256_000
    assert lines(path)[-1]["tool"] == "Write"
    for n in range(80):
        other = path.parent / f"old{n:03}.jsonl"
        other.write_text("{}\n", encoding="utf-8")
        os.utime(other, (1000 + n, 1000 + n))
    log_event(d, post(session="another"))
    assert len(log_files(d)) == 64
    assert path in log_files(d)


# ---------- stage 4: union only ----------
def event_line(ts=ASKED_TS + 5, mutating=True, agent=False):
    return json.dumps({"ts": ts, "tool": "Edit", "kind": "edit", "mutating": mutating, "agent": agent}) + "\n"


def with_log(name, content, *rows):
    """Stop verdict for a turn whose event log holds `content` (bytes, str, or a callable that creates it)."""
    d = hv2.fresh(name)
    log_event(d, post())
    (path,) = log_files(d)
    if callable(content):
        path.unlink()
        content(path)
    else:
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return stop(d, *rows)


READ_ONLY = local_shell(["git", "status"])


def test_stage4_log_adds_an_edit_the_transcript_does_not_show():
    assert with_log("cl-union", event_line(), READ_ONLY)
    assert not with_log("cl-union-plan", event_line(), said("assistant", PLAN), READ_ONLY)
    for name, content in (("earlier", event_line(ts=ASKED_TS - 5)), ("subagent", event_line(agent=True)),
                          ("readonly", event_line(mutating=False))):
        assert not with_log("cl-union-" + name, content, READ_ONLY), name


def test_stage4_end_to_end_hook_line_is_read_by_the_stop_check():
    d = hv2.fresh("cl-e2e")
    log_event(d, post())  # written now, after the human message of 2026-12-30 only if the clock is later
    (path,) = log_files(d)
    past = "2020-01-01T00:00:00Z"
    ask = said("user", "Fix the parser")
    ask["timestamp"] = past
    tp = jsonl(d / "t.jsonl", [ask, said("assistant", "Done.")])
    assert stop(d, raw_path=tp)


DAMAGE = {
    "missing": lambda p: None,
    "directory": lambda p: p.mkdir(),
    "empty": b"",
    "binary": b"\x00\xff\xfe" * 1000,
    "garbage": b"{{{{\n}}}\n",
    "deep": b"[" * 100_000 + b"\n",
    "not-objects": b"[1]\n2\n\"x\"\nnull\n",
    "wrong-types": b'{"ts":"9999999999","mutating":"false","agent":0}\n{"ts":null}\n',
    "huge-number": b'{"ts":' + b"9" * 10000 + b',"mutating":false,"agent":false}\n',
    "forged-no-change": event_line(mutating=False).encode() * 100,
    "forged-subagent": event_line(agent=True).encode() * 100,
    "forged-plan": (json.dumps({"ts": ASKED_TS + 1, "tool": "update_plan", "kind": "plan", "mutating": False,
                                "agent": False, "plan": PLAN, "presented": True}) + "\n").encode(),
    "cut": event_line().encode()[:20],
}


def test_stage4_a_damaged_or_forged_log_never_turns_a_refusal_into_a_pass():
    passed = [name for name, content in DAMAGE.items() if not with_log("cl-dmg-" + name, content, custom_patch())]
    assert not passed, f"the refusal from the transcript was lost: {passed}"


def test_stage4_a_damaged_line_does_not_hide_a_later_good_line():
    body = b"{cut\n" + b"[" * 1000 + b"\n" + event_line().encode()
    assert with_log("cl-later", body, READ_ONLY)


def test_stage4_forged_log_never_releases_the_pretool_deny():
    d = hv2.fresh("cl-pre")
    log_event(d, post())
    (path,) = log_files(d)
    path.write_bytes(DAMAGE["forged-plan"] + event_line(mutating=False).encode())
    tp = jsonl(d / "t.jsonl", [said("user", "Fix the parser")])
    p = run(HOOKS / "plan_first_gate.py", {"hook_event_name": "PreToolUse", "session_id": "sess", "transcript_path": tp,
                                           "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}, clean_env(d))
    assert json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_stage4_built_clients_run_the_event_log():
    """The hooks as build.py installs them: the configured PostToolUse commands write one line."""
    spec = importlib.util.spec_from_file_location("build_cl", HERE.parent / "tools" / "build.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    for client, name, tool, ti in (("claude", "settings.hooks.json", "Edit", {"file_path": "src/app.py"}),
                                   ("codex", "hooks.json", "apply_patch", {"command": PATCH})):
        d = hv2.fresh("cl-built-" + client)
        build.emit_hooks({}, d / "out", client, d / "out", PY)
        cfg = json.loads((d / "out" / name).read_text(encoding="utf-8"))["hooks"]["PostToolUse"]
        import re
        commands = [h for g in cfg if not g.get("matcher") or re.fullmatch(g["matcher"], tool) for h in g["hooks"]]
        assert commands, client
        payload = json.dumps(post(tool, tool_input=ti, transcript_path=str(d / "none.jsonl")))
        for h in commands:
            argv = [h["command"], *h["args"]] if "args" in h else h["command"]
            p = subprocess.run(argv, input=payload, capture_output=True, text=True, encoding="utf-8",
                               shell="args" not in h, env=clean_env(d), cwd=str(d), timeout=120)
            assert p.returncode == 0, (client, h, p.stderr)
        (path,) = log_files(d)
        assert [(r["tool"], r["mutating"]) for r in lines(path)] == [(tool, True)], client


# ---------- sprint review findings ----------
class _FailingReads:
    """A real open transcript whose reads start to fail after `good` lines."""

    def __init__(self, fh, good):
        self.fh, self.good = fh, good

    def seek(self, *a):
        return self.fh.seek(*a)

    def tell(self):
        return self.fh.tell()

    def readline(self, *a):
        if self.good <= 0:
            raise OSError("the device went away")
        self.good -= 1
        return self.fh.readline(*a)


def _cut_after(good, call):
    agentio = _report_common.agentio
    real = agentio.iter_tail_rows
    agentio.iter_tail_rows = lambda fh, *a, **k: real(_FailingReads(fh, good), *a, **k)
    old = {k: os.environ.pop(k, None) for k in ("HARNESS_HOOK_STATE", "CLAUDE_HOOK_STATE_DIR")}
    os.environ["HARNESS_HOOK_STATE"] = str(hv2.fresh("cl-cut-state"))
    try:
        return call()
    finally:
        agentio.iter_tail_rows = real
        os.environ.pop("HARNESS_HOOK_STATE", None)
        os.environ.update({k: v for k, v in old.items() if v is not None})


HANDOVER = "Report: reports/x.ru.html https://claude.ai/code/artifact/12345678-1234-1234-1234-123456789abc"


def _claude_row(role, text):
    return {"type": role, "message": {"role": role, "content": [{"type": "text", "text": text}]}}


def test_review_a_read_that_fails_part_way_is_not_taken_for_the_whole_transcript():
    d = hv2.fresh("cl-cut")
    tp = jsonl(d / "handover.jsonl", [_claude_row("assistant", HANDOVER), _claude_row("user", "thanks, go on")])
    assert _cut_after(99, lambda: _report_common.unanswered_handover(tp)) is None, "control: answered"
    only = jsonl(d / "open.jsonl", [_claude_row("assistant", HANDOVER)])
    assert _cut_after(99, lambda: _report_common.unanswered_handover(only)) == "reports/x.ru.html", "control: open"
    assert _cut_after(1, lambda: _report_common.unanswered_handover(tp)) is None, \
        "the handover before the failed read was taken for the last state"
    assert _cut_after(0, lambda: list(_report_common._tail_rows(tp))) == []
    try:
        _cut_after(1, lambda: list(_report_common._tail_rows(tp)))
    except OSError:
        pass
    else:
        raise AssertionError("a cut read looks like a complete one")


def test_review_program_mode_uses_only_what_was_read_before_a_cut():
    d = hv2.fresh("cl-cut-mode")
    say = [_claude_row("user", "hello"), _claude_row("user", "AUTONOMOUS PROGRAM AUTHORIZED")]
    a, b, c = (jsonl(d / f"cut-mode-{n}-{os.getpid()}.jsonl", say) for n in "abc")
    assert _cut_after(1, lambda: _report_common.program_mode_declared(a)) is False
    assert _cut_after(2, lambda: _report_common.program_mode_declared(b)) is True, "declared before the cut"
    assert _cut_after(99, lambda: _report_common.program_mode_declared(c)) is True


def test_review_go_gate_denies_a_shell_change_when_the_transcript_read_fails_part_way():
    """The real hook process; only the transcript reads are made to fail after `good` lines."""
    d = hv2.fresh("cl-cut-go")
    (d / "src").mkdir()
    (d / "src" / "app.py").write_text("x", encoding="utf-8")  # a delete that needs a GO; never executed
    launcher = d / "cut_go_gate.py"
    launcher.write_text("\n".join([
        "import os, runpy, sys",
        f"sys.path.insert(0, {str(HOOKS)!r})",
        "import _agentio",
        inspect.getsource(_FailingReads),
        "real = _agentio.iter_tail_rows",
        "good = int(os.environ['CUT_AFTER'])",
        "_agentio.iter_tail_rows = lambda fh, *a, **k: real(_FailingReads(fh, good), *a, **k)",
        f"runpy.run_path({str(HOOKS / 'go_gate.py')!r}, run_name='__main__')",
    ]), encoding="utf-8")

    def decide(good, said_by_operator):
        tp = jsonl(d / "t.jsonl", [_claude_row("user", said_by_operator), _claude_row("assistant", "Reading."),
                                   _claude_row("assistant", "Still reading.")])
        env = clean_env(d, CUT_AFTER=str(good), PM_BRIDGE_STATE_DIR=str(d / "pm"),
                        CLAUDE_GPT_REVIEW_STATE=str(d / "gpt"), CLAUDE_HOOK_STATE_DIR=str(d / "chs"),
                        CLAUDE_ROSETTA_MODE_FILE=str(d / "no-rosetta.json"))
        p = run(launcher, {"hook_event_name": "PreToolUse", "session_id": "sess", "transcript_path": tp,
                           "tool_name": "Bash", "tool_input": {"command": "rm -rf src"}, "cwd": str(d)},
                env, "--harness-client=claude")
        assert p.returncode == 0 and "Traceback" not in p.stderr, (p.returncode, p.stderr)
        return json.loads(p.stdout)["hookSpecificOutput"] if p.stdout.strip() else {"permissionDecision": "allow"}

    assert decide(99, "GO")["permissionDecision"] == "allow", "control: a whole read with a GO passes"
    assert decide(99, "look at the logs")["permissionDecision"] == "deny", "control: the command needs a GO"
    got = decide(2, "look at the logs and tell me what you see")
    assert got["permissionDecision"] == "deny", "a cut read switched the gate off"
    assert "Rosetta" in got["permissionDecisionReason"], "the receipt and plan checks did not run"
    assert decide(1, "GO")["permissionDecision"] == "deny", "control: the cut happens; a half-read log grants nothing"


def _session_log(d, session):
    return d / "state" / "event_log" / (hashlib.sha256(session.encode()).hexdigest()[:32] + ".jsonl")


def test_review_pruning_a_session_log_removes_its_lock_and_temporary_files():
    d = hv2.fresh("cl-prune")
    log_event(d, post(session="first"))
    folder = _session_log(d, "first").parent
    for n in range(70):
        log = folder / f"old{n:03}.jsonl"
        for f in (log, folder / f"{log.name}.lock.os", folder / f".{log.name}.ab12.tmp"):
            f.write_text("{}\n", encoding="utf-8")
        (folder / f"{log.name}.lock").mkdir()
        os.utime(log, (1000 + n, 1000 + n))
    log_event(d, post(session="second"))
    logs = {p.name for p in folder.glob("*.jsonl")}
    assert len(logs) == 64 and _session_log(d, "second").name in logs and "old069.jsonl" in logs
    orphans = sorted(p.name for p in folder.iterdir()
                     if p.name.lstrip(".").startswith("old") and p.name.lstrip(".").split(".")[0] + ".jsonl" not in logs)
    assert not orphans, orphans[:8]
    kept = {p.name for p in folder.iterdir() if "old069" in p.name}
    assert kept == {"old069.jsonl", "old069.jsonl.lock.os", ".old069.jsonl.ab12.tmp", "old069.jsonl.lock"}, kept


def test_review_a_logging_failure_leaves_one_line_without_content():
    d = hv2.fresh("cl-errline")
    session = "SECRET-SESSION"
    _session_log(d, session).mkdir(parents=True)  # the log cannot be opened for writing
    error = d / "state" / "event_log" / "error.txt"
    for _ in range(2):
        log_event(d, post(session=session))  # asserts exit 0 and no output
        text = error.read_text(encoding="utf-8")
        assert len(text.splitlines()) == 1 and "Error" in text, text
        assert "SECRET" not in text and str(d) not in text and _session_log(d, session).stem not in text, text


def test_review_a_successful_write_leaves_no_error_line():
    d = hv2.fresh("cl-noerr")
    log_event(d, post())
    assert not (d / "state" / "event_log" / "error.txt").exists()


def test_review_a_dotted_pin_is_read_as_its_version():
    old = ("claude-sonnet-4.5", "claude-sonnet-5.4", "claude-3.5-sonnet", "claude-3.7-sonnet-latest")
    new = ("claude-sonnet-5.5", "claude-sonnet-5.6", "claude-sonnet-6.0")
    d = gate_dir("cl-dotted", tiers())
    wrong = [p for p in old if not alias_denied(d, p)]
    assert not wrong, ("allowed below the floor", wrong)
    wrong = [p for p in new if alias_denied(d, p)]
    assert not wrong, ("denied at or above the floor", wrong)


def test_review_edited_paths_reads_a_patch_kept_as_raw():
    """Codex arguments that are not JSON are kept as {"raw": text}; the patch in them still names its files."""
    d = hv2.fresh("cl-rawpatch")
    tp = jsonl(d / "t.jsonl", [item({"type": "function_call", "name": "apply_patch", "call_id": "p1",
                                     "arguments": PATCH})])
    (call,) = [r for r in _agentio.records(tp) if r["kind"] == "tool_use"]
    assert call["input"] == {"raw": PATCH}
    got = _agentio.edited_paths({"tool_name": "apply_patch", "tool_input": call["input"]})
    assert got == ["src/app.py"], got
    assert _agentio.edited_paths({"tool_name": "apply_patch", "tool_input": {"raw": "no patch here"}}) == []


# ---------- sprint review majors: unjudged alias, short transcript ----------
UNJUDGED = (None, "claude-sonnet-latest", "my-proxy/team-default", "sonnet")


def test_major_an_unjudged_alias_passes_at_the_built_in_floor_only():
    for via in ("env", "settings"):
        at_default = gate_dir("cl-unj-def", tiers())
        refused = [p for p in UNJUDGED if alias_denied(at_default, p, via)]
        assert not refused, (via, "refused at the built-in floor 5.5", refused)
        for floor in ((5, 6), (6, 0)):
            raised = gate_dir("cl-unj-up", tiers(floor=floor))
            allowed = [p for p in UNJUDGED if not alias_denied(raised, p, via)]
            assert not allowed, (via, floor, "allowed although the floor is raised", allowed)


def test_major_a_readable_pin_at_a_raised_floor_still_passes():
    d = gate_dir("cl-unj-ctl", tiers(floor=(6, 0)))
    assert not alias_denied(d, "claude-sonnet-6-0")
    assert alias_denied(d, "claude-sonnet-5-5")


def test_major_a_raised_floor_kept_from_a_bad_file_also_refuses_an_unjudged_alias():
    d = gate_dir("cl-unj-bad", tiers(floor=(6, 0)))
    assert alias_denied(d, None)
    (d / "model_tiers.json").write_bytes(b"{")
    assert alias_denied(d, None), "the saved raised floor was not applied to the alias"


class _ShortReads(_FailingReads):
    """A transcript that ends (empty read, no error) after `good` lines although its measured size is larger."""

    def readline(self, *a):
        if self.good <= 0:
            return b""
        self.good -= 1
        return self.fh.readline(*a)


def _short_after(good, call):
    agentio = _report_common.agentio
    real = agentio.iter_tail_rows
    agentio.iter_tail_rows = lambda fh, *a, **k: real(_ShortReads(fh, good), *a, **k)
    try:
        return call()
    finally:
        agentio.iter_tail_rows = real


def _raises(exc, call):
    try:
        call()
    except exc as e:
        return e
    raise AssertionError(f"{exc.__name__} not raised: a short transcript looks like a complete one")


def test_major_a_transcript_shorter_than_its_size_raises_through_the_report_reader():
    d = hv2.fresh("cl-short")
    tp = jsonl(d / "t.jsonl", [_claude_row("assistant", HANDOVER), _claude_row("user", "thanks, go on")])
    for full in (False, True):
        assert len(_short_after(99, lambda: list(_report_common._tail_rows(tp, full=full)))) == 2, "control"
        _raises(_report_common.TranscriptCut, lambda: _short_after(1, lambda: list(
            _report_common._tail_rows(tp, full=full))))
    assert _short_after(0, lambda: list(_report_common._tail_rows(tp))) == []
    assert _short_after(1, lambda: _report_common.unanswered_handover(tp)) is None, "a stale handover was reported"


def test_major_a_log_truncated_while_it_is_read_raises():
    """No stand-in reader: the real file is cut on disk after the first row was given out."""
    d = hv2.fresh("cl-trunc")
    tp = d / "t.jsonl"
    jsonl(tp, [{**_claude_row("user", f"row {n}"), "pad": "x" * 200_000} for n in range(5)])
    rows = _report_common._tail_rows(tp, full=True)
    next(rows)
    os.truncate(tp, 250_000)
    _raises(_report_common.TranscriptCut, lambda: list(rows))


def _claude_stamped(role, text, ts="2020-01-01T00:00:00Z"):
    return {**_claude_row(role, text), "timestamp": ts}


def _short_launcher(d, hook):
    """The real hook process; only the transcript reads end after CUT_AFTER lines. The event log is read whole."""
    launcher = d / ("short_" + hook)
    launcher.write_text("\n".join([
        "import os, runpy, sys",
        f"sys.path.insert(0, {str(HOOKS)!r})",
        "import _agentio",
        inspect.getsource(_FailingReads),
        inspect.getsource(_ShortReads),
        "real = _agentio.iter_tail_rows",
        "good = int(os.environ['CUT_AFTER'])",
        "def short(fh, *a, **k):",
        "    if 'event_log' not in str(getattr(fh, 'name', '')):",
        "        fh = _ShortReads(fh, good)",
        "    return real(fh, *a, **k)",
        "_agentio.iter_tail_rows = short",
        f"runpy.run_path({str(HOOKS / hook)!r}, run_name='__main__')",
    ]), encoding="utf-8")
    return launcher


def test_major_the_turn_reader_returns_nothing_on_a_short_read():
    import _turn
    d = hv2.fresh("cl-short-turn")
    empty = {"human_text": "", "marker": "", "calls": [], "assistant_texts": []}
    edit = {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": "src/app.py"}}]}}
    for client, rows in (("codex", [said("user", "Fix the parser"), custom_patch(), said("assistant", "Done.")]),
                         ("claude", [_claude_row("user", "Fix the parser"), edit, _claude_row("assistant", "Done.")])):
        tp = jsonl(d / f"{client}.jsonl", rows)
        for good in (0, 1, 2):  # the cut reads come first: a whole read would be remembered for this file
            assert _short_after(good, lambda: _turn._rows(tp)) == [], (client, good)
            assert _short_after(good, lambda: _turn.read_turn(tp)) == empty, (client, good)
        whole = _turn.read_turn(tp)
        assert whole["human_text"] == "Fix the parser" and len(whole["calls"]) == 1 \
            and whole["assistant_texts"] == ["Done."], ("the cut read was remembered as the file", client, whole)


def test_major_secret_guard_does_not_take_an_older_order_for_the_current_one_when_the_read_is_cut():
    d = hv2.fresh("cl-short-secret")
    launcher = _short_launcher(d, "secret_guard.py")
    order, later = "Run terraform destroy on the sandbox stack.", "Now only show me the logs."
    for client, make in (("claude", _claude_row), ("codex", said)):
        older = jsonl(d / f"{client}-older.jsonl", [make("user", order), make("assistant", "Ok."),
                                                    make("user", later), make("assistant", "Reading.")])
        current = jsonl(d / f"{client}-current.jsonl", [make("user", order), make("assistant", "Ok.")])

        def denied_for(tp, good):
            p = run(launcher, {"hook_event_name": "PreToolUse", "session_id": "sess", "transcript_path": tp,
                               "tool_name": "Bash", "tool_input": {"command": "terraform destroy"}},
                    clean_env(d, CUT_AFTER=str(good)))
            assert p.returncode == 0 and "Traceback" not in p.stderr, (p.returncode, p.stderr)
            return bool(p.stdout.strip()) and json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"

        assert not denied_for(current, 99), (client, "control: an order in the current message passes")
        assert denied_for(older, 99), (client, "control: the order belongs to an older turn")
        for good in (1, 2):  # the read ends before the newer operator message
            assert denied_for(older, good), (client, good, "the older order was taken for the current one")
        assert denied_for(current, 1), (client, "a half-read log grants nothing")


def _stop_with_logged_edit(name, client, good, logged=True):
    """Stop verdict when the transcript shows no edit and only the event log hook recorded one."""
    d = hv2.fresh(name)
    if logged:
        log_event(d, post())
    if client == "codex":
        ask = said("user", "Fix the parser")
        ask["timestamp"] = "2020-01-01T00:00:00Z"
        rows = [ask, said("assistant", "Done.")]
    else:
        rows = [_claude_stamped("user", "Fix the parser"), _claude_stamped("assistant", "Done.")]
    p = run(_short_launcher(d, "plan_first_gate.py"),
            {"hook_event_name": "Stop", "session_id": "sess", "transcript_path": jsonl(d / "t.jsonl", rows)},
            clean_env(d, CUT_AFTER=str(good)))
    assert p.returncode == 0 and "Traceback" not in p.stderr, (p.returncode, p.stderr)
    return bool(p.stdout.strip()) and json.loads(p.stdout).get("decision") == "block"


def test_major_the_stop_check_sees_a_logged_edit_on_a_whole_read():
    for client in ("claude", "codex"):
        assert _stop_with_logged_edit("cl-log-whole", client, 99), (client, "the logged edit was not seen")
        assert not _stop_with_logged_edit("cl-log-none", client, 99, logged=False), (client, "control: no edit")


def test_major_the_stop_check_still_sees_a_logged_edit_when_the_read_is_cut():
    missed = [(client, good) for client in ("claude", "codex") for good in (0, 1)
              if not _stop_with_logged_edit("cl-log-cut", client, good)]
    assert not missed, f"the edit recorded by the event log hook was not seen on a cut read (client, lines read): {missed}"


if __name__ == "__main__":
    sys.exit(hv2.run_all(globals()))
