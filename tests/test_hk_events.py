"""Functional tests for sprint HK-EVENTS (docs/DESIGN_EVENT_FORMAT.md stages 1-3): one transcript reader with per-caller
tail limits (N1), one normalize() for Antigravity (N2), one model tier file that never weakens the gate (N3).
Run: python -I tests/test_hk_events.py"""
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import hv2  # noqa: E402

HOOKS = HERE.parent / "harness" / "hooks"
sys.path.insert(0, str(HOOKS))
import _agentio  # noqa: E402
import _turn  # noqa: E402

PY = sys.executable
PATCH = "*** Begin Patch\n*** Update File: src/app.py\n@@\n-a\n+b\n*** End Patch"
PLAN = "1. Edit the parser module in src/app.py\n2. Run the unit tests for the parser"


def clean_env(d, **extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HARNESS_", "CLAUDE_")) and k != "CODEX_HOME"}
    env.update(HARNESS_HOOK_STATE=str(d / "state"), HARNESS_METRICS_DIR=str(d / "metrics"),
               HARNESS_HOOK_CONFIG=str(d / "no-config.json"), CLAUDE_CONTROL_PLANE_HOME=str(d / "home"),
               CODEX_HOME=str(d / "codex"), PYTHONIOENCODING="utf-8")
    env.update(extra)
    return env


def run(script, payload, env, *args):
    return subprocess.run([PY, "-I", str(script), *args], input=json.dumps(payload), capture_output=True, text=True,
                          encoding="utf-8", env=env, timeout=60)


def jsonl(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8", newline="\n")
    return str(path)


def load_build():
    spec = importlib.util.spec_from_file_location("build_ev", HERE.parent / "tools" / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------- N1: tail reader ----------
def test_tail_rows_limit_cut_line_and_bad_lines():
    body = b'{"n":1}\n{"n":2}\nnot json\n\n{"n":3}\r\n'
    rows = lambda *a, **k: [r["n"] for r in _agentio.tail_rows(io.BytesIO(body), *a, **k)]
    assert rows() == [1, 2, 3]
    assert rows(len(body)) == [1, 2, 3], "a file of exactly the limit must keep its first line"
    assert rows(len(body) - 3) == [2, 3], "the line cut by the limit is skipped"
    assert rows(text=True, last_lines=1) == [3]


def test_each_caller_keeps_its_own_tail_limit():
    """A row just inside each caller's byte limit is read; a row pushed past it is not."""
    import question_policy
    import repeat_work_gate
    d = hv2.fresh("ev-limits")
    for name, reader, limit in (("turn", lambda p: _turn._rows(p), 8_000_000),
                                ("question", question_policy.tail_rows, 6_000_000),
                                ("repeat", repeat_work_gate.tail_rows, 40_000_000)):
        for keep, size in ((True, limit - 1000), (False, limit + 1000)):
            p = d / f"{name}-{keep}.jsonl"
            first, last = b'{"n":1}\n', b'{"n":2}\n'
            p.write_bytes(first + b" " * (size - len(first) - len(last) - 1) + b"\n" + last)
            got = [r["n"] for r in reader(str(p))]
            assert got == ([1, 2] if keep else [2]), f"{name} size={size}: {got}"
        assert reader(str(d / "missing.jsonl")) == [], name


def test_supervisor_last_assistant_text_keeps_its_limits():
    import session_supervisor_gate as s
    d = hv2.fresh("ev-supervisor")
    a = {"type": "assistant", "message": {"content": [{"type": "text", "text": "final words"}]}}
    other = {"type": "system"}
    assert s.last_assistant_text(jsonl(d / "a", [a] + [other] * 399)) == "final words"
    assert s.last_assistant_text(jsonl(d / "b", [a] + [other] * 400)) == "", "only the last 400 lines count"
    assert s.last_assistant_text(jsonl(d / "c", [a, {"type": "system", "x": "y" * 1_500_000}])) == ""


# ---------- N1: Codex turn ----------
def item(payload):
    return {"type": "response_item", "timestamp": "2026-12-30T10:00:00Z", "payload": payload}


def said(role, text):
    return item({"type": "message", "role": role,
                 "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}]})


def patch_call():
    return item({"type": "custom_tool_call", "name": "apply_patch", "call_id": "c1", "input": PATCH})


def shell_call(command):
    return item({"type": "local_shell_call", "call_id": "s1", "action": {"type": "exec", "command": command}})


def turn_of(d, *rows):
    return _turn.read_turn(jsonl(d / "t.jsonl", [said("user", "old request"), patch_call(),
                                                 said("user", "Fix the parser"), *rows]))


def test_codex_turn_reads_all_call_kinds_after_the_last_human_message():
    d = hv2.fresh("ev-turn")
    t = turn_of(d, said("assistant", "starting"),
                item({"type": "function_call", "name": "shell", "call_id": "f1", "arguments": '{"command":"git status"}'}),
                item({"type": "function_call_output", "call_id": "f1", "output": "clean"}),
                patch_call(), item({"type": "custom_tool_call_output", "call_id": "c1", "output": "patched"}),
                said("user", "<environment_context>x</environment_context>"),
                shell_call(["git", "commit", "-m", "x"]),
                item({"type": "local_shell_call_output", "call_id": "s1", "output": "committed"}))
    assert t["human_text"] == "Fix the parser"
    assert [(c["name"], c["id"], c["result"], c["texts_before"]) for c in t["calls"]] == [
        ("shell", "f1", "clean", 1), ("apply_patch", "c1", "patched", 1), ("shell", "s1", "committed", 1)]
    assert _agentio.edited_paths({"tool_name": "apply_patch", "tool_input": t["calls"][1]["input"]}) == ["src/app.py"]
    assert t["calls"][2]["input"]["command"] == "git commit -m x"


def stop_blocks(name, *rows):
    d = hv2.fresh(name)
    tp = jsonl(d / "t.jsonl", [said("user", "Fix the parser"), *rows, said("assistant", "Done.")])
    p = run(HOOKS / "plan_first_gate.py", {"hook_event_name": "Stop", "session_id": name, "transcript_path": tp},
            clean_env(d))
    assert p.returncode == 0, p.stderr
    return bool(p.stdout.strip()) and json.loads(p.stdout).get("decision") == "block"


def test_stop_check_sees_codex_patch_and_shell_calls():
    assert stop_blocks("ev-stop-patch", patch_call())
    assert stop_blocks("ev-stop-shell", shell_call(["git", "commit", "-m", "x"]))
    assert not stop_blocks("ev-stop-read", shell_call(["git", "status"]))
    assert not stop_blocks("ev-stop-plan", said("assistant", PLAN), patch_call())


def test_stop_check_sees_shell_call_wrapped_in_a_shell():
    """Codex records the argv it runs, usually a shell wrapper around the command line."""
    missed = [argv for argv in (["bash", "-lc", "git commit -m x"], ["powershell.exe", "-Command", "Remove-Item a.txt"])
              if not stop_blocks("ev-wrap-" + argv[0][:4], shell_call(argv))]
    assert not missed, f"mutating shell call not seen: {missed}"


# ---------- N2: normalize and the Antigravity adapter ----------
def ag(command="git status", cwd="", name="run_command", args=None):
    return {"hookEventName": "PreToolUse", "cwd": cwd, "conversationId": "conv",
            "toolCall": {"id": "1", "name": name, "args": {"CommandLine": command} if args is None else args}}


def test_normalize_shapes():
    n = _agentio.normalize(ag("git status", "X"))
    assert (n["tool_name"], n["source_tool"], n["tool_input"], n["cwd"], n["session_id"], n["tool_use_id"]) == (
        "PowerShell" if os.name == "nt" else "Bash", "run_command", {"command": "git status"}, "X", "conv", "1")
    plain = {"tool_name": "Bash", "tool_input": {"command": "ls"}}
    out = _agentio.normalize(plain)
    assert out == plain and out is not plain
    assert [_agentio.normalize(x) for x in (None, [], "x")] == [{}, {}, {}]


def test_antigravity_decisions_from_installed_module_set():
    """Only the modules build.py ships for Antigravity are next to the adapter."""
    build = load_build()
    d = hv2.fresh("ev-ag")
    for m in build.ANTIGRAVITY_MODULES:
        shutil.copy2(HOOKS / m, d / m)
    cwd = str(d)
    env = clean_env(d)

    def decide(payload):
        p = run(d / "antigravity_adapter.py", payload, env, "PreToolUse")
        assert p.returncode == 0, p.stderr
        return json.loads(p.stdout)["decision"]

    assert decide(ag("git status", cwd)) == "allow"
    assert decide(ag("npm test", cwd)) == "deny"
    assert decide(ag(name="invoke_subagent", cwd=cwd, args={})) == "allow"
    for bad in (ag("", cwd), ag(None, cwd), ag("a\x00b", cwd), ag("ls", "relative"), ag("ls", None),
                ag(cwd=cwd, args="git status"), ag(cwd=cwd, name="write_file"), ag(cwd=cwd, name=None),
                {"hookEventName": "PreToolUse", "toolCall": []}, {"toolCall": {}}, []):
        assert decide(bad) == "deny", bad


# ---------- N3: model tiers ----------
GOOD = {"claude": {"model": "sonnet", "min_version": [5, 5], "effort": "medium"},
        "codex": {"model": "gpt-6-luna", "effort": "medium"}}


def gate_dir(name, content):
    d = hv2.fresh(name)
    for f in ("agent_model_gate.py", "_agentio.py", "agent_visibility.py"):
        shutil.copy2(HOOKS / f, d / f)
    if content is not None:
        (d / "model_tiers.json").write_bytes(content)
    return d


def tiers_file(**over):
    t = json.loads(json.dumps(GOOD))
    for key, value in over.items():
        client, field = key.split("__")
        t[client][field] = value
    return json.dumps({"version": 1, "tiers": {"agent": t}}).encode()


def allowed_spawn(d, tool, **ti):
    p = run(d / "agent_model_gate.py", {"tool_name": tool, "tool_input": ti, "cwd": str(d)}, clean_env(d))
    assert p.returncode in (0, 2), p.stderr
    return p.returncode == 0 and '"deny"' not in p.stdout


def verdicts(d):
    c = lambda m: allowed_spawn(d, "Agent", model=m, subagent_type="x")
    x = lambda m, e: allowed_spawn(d, "spawn_agent", model=m, reasoning_effort=e, agent_type="x")
    return (c("sonnet"), c("claude-sonnet-5-5"), c("claude-sonnet-5-4"), c("claude-sonnet-4-9"), c("opus"), c("haiku"),
            x("gpt-6-luna", "medium"), x("gpt-5-luna", "medium"), x("gpt-6-sol", "medium"),
            x("gpt-6-luna", "high"), x("gpt-6-luna", "low"))


STRICT = (True, True, False, False, False, False, True, False, False, False, False)


def test_shipped_file_gives_todays_policy():
    assert verdicts(gate_dir("ev-tiers-ok", (HOOKS / "model_tiers.json").read_bytes())) == STRICT


def test_missing_or_malformed_tier_file_never_allows_more():
    cases = {
        "missing": None, "empty": b"", "garbage": b"{", "not-utf8": b"\xff\xfe\x00", "list": b"[]", "no-tiers": b"{}",
        "deep": b"[" * 100000, "floor-low": tiers_file(claude__min_version=[4, 0]),
        "floor-bool": tiers_file(claude__min_version=[True, True]), "floor-str": tiers_file(claude__min_version="55"),
        "floor-short": tiers_file(claude__min_version=[6]), "claude-opus": tiers_file(claude__model="opus"),
        "claude-effort-list": tiers_file(claude__effort=[]), "luna-old": tiers_file(codex__model="gpt-5-luna"),
        "not-luna": tiers_file(codex__model="gpt-6-sol"), "codex-effort-bad": tiers_file(codex__effort="max"),
        "codex-model-int": tiers_file(codex__model=6), "codex-effort-high": tiers_file(codex__effort="high"),
        "codex-effort-low": tiers_file(codex__effort="low"), "claude-effort-high": tiers_file(claude__effort="high"),
        "half-bad": tiers_file(codex__model="gpt-7-luna", claude__model="haiku"),
    }
    wrong = {k: v for k, c in cases.items() if (v := verdicts(gate_dir("ev-t-" + k, c))) != STRICT}
    assert not wrong, wrong


def test_stricter_valid_floor_is_applied():
    d = gate_dir("ev-tiers-strict", tiers_file(claude__min_version=[6, 0]))
    assert not allowed_spawn(d, "Agent", model="claude-sonnet-5-5", subagent_type="x")
    assert allowed_spawn(d, "Agent", model="claude-sonnet-6-0", subagent_type="x")


def test_build_ships_the_one_tier_file():
    build = load_build()
    assert (build.CODEX_MODEL, build.CODEX_EFFORT) == ("gpt-6-luna", "medium")
    d = hv2.fresh("ev-emit")
    for client in ("claude", "codex"):
        build.emit_hooks({}, d / client, client, d / "home", PY)
        assert (d / client / "hooks" / "model_tiers.json").read_bytes() == (HOOKS / "model_tiers.json").read_bytes()


if __name__ == "__main__":
    sys.exit(hv2.run_all(globals()))
