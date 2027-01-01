"""HK-TAILS-2: the hook harness/hooks/gpt_request_form.py refuses a full-sprint request that could not be recorded.

Expected results come from the task's acceptance criteria. The hook runs as a real process with a PreToolUse payload.
Agreement is checked against both verifiers: harness/hooks/_pm_approval.py and tools/ledger.py."""
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


s46 = _load("tails_request_s46", Path(__file__).resolve().parent / "test_s46_source_rules_gate.py")
h = s46.h
HOOKS = h.SRC / "harness" / "hooks"
HOOK = HOOKS / "gpt_request_form.py"
SEND = ("mcp__pm-bridge__gpt_send", "mcp__pm-bridge__gpt_send_and_await")
HEAD, BASE, TARGET, MARK = "a" * 40, "b" * 40, "c" * 40, "d" * 64
SCOPE = "HARNESS_REVIEW_SCOPE: SPRINT S1"


def lines(head=HEAD, base=BASE, target=TARGET):
    """The delivery line has the form `HARNESS_DELIVERY_BASE: main|master <commit id> <64 hex>`."""
    return {"scope": SCOPE, "delivery": f"HARNESS_DELIVERY_BASE: master {base} {MARK}", "target": f"TARGET: {target}",
            "base": f"BASE: {base}", "head": f"HEAD: {head}"}


def request(**changed):
    """A full-sprint request; a changed line is replaced by the given text (None = left out)."""
    parts = {**lines(), **changed}
    return "Please review the sprint.\n" + "".join(v + "\n" for v in parts.values() if v is not None)


def hook(stdin, script=HOOK, env=None):
    done = h.run([h.PY, "-I", str(script)], h.SRC, {"HARNESS_GPT_REQUEST_FORM": "", **(env or {})}, inp=stdin)
    assert done.rc == 0, done.all
    if not done.out.strip():
        return None
    out = json.loads(done.out)["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "deny", out
    return out["permissionDecisionReason"]


def send(text, tool=SEND[0], **kw):
    return hook(json.dumps({"tool_name": tool, "tool_input": {"text": text}}), **kw)


def found(reason):
    """Only the part that says what was found: the advice after it lists every line name and would prove nothing."""
    assert reason and "Found: " in reason, reason
    return reason.split("Found: ", 1)[1].split(". Each of", 1)[0]


NAMED = {"head": "`HEAD:", "base": "`BASE:", "target": "`TARGET:", "delivery": "`HARNESS_DELIVERY_BASE:"}


def test_c1_a_missing_line_is_refused_and_named_for_both_send_tools():
    for tool in SEND:
        for key, name in NAMED.items():
            said = found(send(request(**{key: None}), tool))
            assert name in said and said.startswith("0 lines"), (tool, key, said)
            assert not [n for k, n in NAMED.items() if k != key and n in said], (key, said)


def test_c1_a_repeated_line_is_refused_and_named():
    for key, name in {**NAMED, "scope": "HARNESS_REVIEW_SCOPE"}.items():
        twice = lines()[key]
        said = found(send(request(**{key: f"{twice}\n{twice}"})))
        assert name in said and "2" in said, (key, said)


def test_c1_a_sample_head_line_of_the_wanted_answer_is_refused():
    text = request() + f"Answer with:\nVERDICT: APPROVE\nHEAD: {HEAD}\n"
    assert "`HEAD:" in found(send(text, SEND[1]))


def test_c1_an_id_that_is_not_full_is_refused_and_named():
    bad = []
    for key, name in (("head", "HEAD:"), ("base", "BASE:"), ("target", "TARGET:")):
        for value in ("a" * 12, "a" * 39, "a" * 41, "a" * 63):
            reason = send(request(**{key: f"{key.upper()}: {value}"}))
            if not (reason and name in found(reason)):
                bad.append((key, len(value), reason))
    assert not bad, bad


BAD_SCOPES = {"bold": f"**{SCOPE}**", "quoted": f"> {SCOPE}", "backticks": f"`{SCOPE}`",
              "no space after the colon": "HARNESS_REVIEW_SCOPE:SPRINT S1",
              "two spaces": "HARNESS_REVIEW_SCOPE:  SPRINT S1", "lower-case sprint": "HARNESS_REVIEW_SCOPE: sprint S1",
              "text after the id": f"{SCOPE} (full review)", "no id": "HARNESS_REVIEW_SCOPE: SPRINT",
              "list": f"- {SCOPE}", "numbered list": f"1. {SCOPE}", "table": f"| {SCOPE} |",
              "underscores": "__HARNESS_REVIEW_SCOPE__: SPRINT S1"}


def bad_deliveries(base):
    return {"empty": "HARNESS_DELIVERY_BASE:", "short id": f"HARNESS_DELIVERY_BASE: main {base[:12]} {MARK}",
            "no fingerprint": f"HARNESS_DELIVERY_BASE: main {base}",
            "short fingerprint": f"HARNESS_DELIVERY_BASE: main {base} {MARK[:40]}",
            "other branch": f"HARNESS_DELIVERY_BASE: develop {base} {MARK}"}


def test_c1_a_scope_line_that_the_ledger_would_not_read_is_refused():
    bad = [label for label, form in BAD_SCOPES.items()
           if "HARNESS_REVIEW_SCOPE" not in (send(request(scope=form)) or "")]
    assert not bad, f"passed although the ledger would refuse the approval: {bad}"


def test_c1_a_delivery_line_that_is_not_the_printed_one_is_refused():
    bad = []
    for label, form in bad_deliveries(BASE).items():
        reason = send(request(delivery=form))
        if not (reason and "HARNESS_DELIVERY_BASE:" in found(reason)):
            bad.append((label, reason))
    assert not bad, bad


def test_c2_a_delivery_line_for_main_or_master_passes():
    for branch in ("main", "master"):
        assert send(request(delivery=f"HARNESS_DELIVERY_BASE: {branch} {BASE} {MARK}")) is None, branch


def test_c2_prose_that_mentions_the_scope_in_the_middle_of_a_line_passes():
    for text in ("The hook reads HARNESS_REVIEW_SCOPE: SPRINT lines. Is that right?",
                 f"Explain what {SCOPE} means.\nHEAD: {HEAD}\nHEAD: {HEAD}\n"):
        assert send(text) is None, text


def test_c2_a_commit_scoped_request_that_shows_the_sprint_form_passes():
    """HK-FOLDERS-2: an exact SPRINT line beside a COMMIT line is refused (per-commit reviews no longer exist); the
    sprint form mentioned inside a sentence still passes."""
    text = f"HARNESS_REVIEW_SCOPE: COMMIT T1\nHEAD: {HEAD}\nThe full review line looks like this:\n{SCOPE}\n"
    assert "HARNESS_REVIEW_SCOPE" in found(send(text))
    assert send(text.replace("this:\n", "this: ")) is None
    assert send(text.replace("HARNESS_REVIEW_SCOPE: COMMIT T1\n", "")) is not None  # control


EXTRA_HEADERS = {"BASE: invalid": "`BASE:", "HEAD: soon": "`HEAD:", "**TARGET**: abc": "`TARGET:"}
PLACEHOLDER = "HEAD: <the full reviewed sha>"


def test_c1_a_second_header_line_with_any_value_is_refused_and_named():
    for extra, name in EXTRA_HEADERS.items():
        for tool in SEND:
            said = found(send(request() + extra + "\n", tool))
            assert said.startswith("2 lines") and name in said, (extra, said)
            assert not [other for other in EXTRA_HEADERS.values() if other != name and other in said], (extra, said)


def test_c2_an_additional_placeholder_line_passes_and_both_verifiers_accept_the_request():
    assert send(request() + PLACEHOLDER + "\n") is None
    fx = s46.Fx("tails_request_placeholder")
    text = "".join(v + "\n" for v in lines(fx.sha, fx.base, fx.base).values()) + PLACEHOLDER + "\n"
    assert send(text) is None
    assert _verifiers(fx, text) == ("reply-1", "reply-1")


def test_c2_a_well_formed_request_passes():
    for tool in SEND:
        assert send(request(), tool) is None
        assert send("".join(v + "\r\n" for v in lines().values()), tool) is None
        assert send("".join(v + "\n" for v in lines("1" * 64, "2" * 64, "3" * 64).values()), tool) is None


def test_c2_a_request_without_a_sprint_scope_passes():
    for text in ("What do you think of this design?", "", f"HEAD: {HEAD}\nHEAD: {HEAD}\n",
                 f"HARNESS_REVIEW_SCOPE: COMMIT {HEAD}\nHEAD: {HEAD}\nHEAD: {HEAD}\n"):
        assert send(text) is None, text


def test_c2_any_other_tool_passes():
    text = request(head=None)
    assert send(text) is not None  # control: the text itself is refused on a send tool
    for tool in ("mcp__pm-bridge__gpt_wait", "mcp__pm-bridge__gpt_read_all", "mcp__other__gpt_send", "Bash", ""):
        assert send(text, tool) is None, tool


def test_c3_an_error_inside_the_hook_lets_the_message_pass():
    name = SEND[0]
    cases = {"tool_input is a string": json.dumps({"tool_name": name, "tool_input": request(head=None)}),
             "tool_input is a list": json.dumps({"tool_name": name, "tool_input": [1]}),
             "text is a number": json.dumps({"tool_name": name, "tool_input": {"text": 5}}),
             "no tool_input": json.dumps({"tool_name": name}), "broken stdin": "{not json", "empty stdin": "",
             "a list instead of an object": "[1, 2]"}
    for label, stdin in cases.items():
        assert hook(stdin) is None, label


def test_c3_a_missing_verifier_module_lets_the_message_pass():
    folder = h.fresh("tails_request_broken")
    for name in ("gpt_request_form.py", "_agentio.py"):
        shutil.copy2(HOOKS / name, folder / name)
    assert send(request(head=None), script=folder / "gpt_request_form.py") is None
    shutil.copy2(HOOKS / "_pm_approval.py", folder / "_pm_approval.py")
    assert send(request(head=None), script=folder / "gpt_request_form.py") is not None  # control


def test_c3_the_kill_switch_turns_the_check_off():
    assert send(request(head=None), env={"HARNESS_GPT_REQUEST_FORM": "off"}) is None


def _verifiers(fx, text):
    """(reply id by the push gate's verifier, reply id by the ledger's verifier) for `text` answered with APPROVE."""
    fx.messages(request=text)
    state = {"HARNESS_PM_BRIDGE_ROOT": str(fx.pm),
             "HARNESS_PM_BRIDGE_MESSAGES": str(fx.pm / "state" / "messages.jsonl")}
    before = {key: os.environ.get(key) for key in state}
    os.environ.update(state)
    try:
        pm = _load("tails_pm_approval", HOOKS / "_pm_approval.py")
        ledger = _load("tails_ledger", h.SRC / "tools" / "ledger.py")
        gate_reply, _why, _lines = pm.find_pm_approve(s46.RID, fx.sha, "proj", fx.repo, sprint_id="S1")
        ledger_reply = ledger.find_pm_review(s46.RID, fx.sha, "proj", "SPRINT S1",
                                             delivery_scope=("master", fx.base, MARK), full_request_head=True)[0]
    finally:
        for key, value in before.items():
            os.environ.pop(key, None) if value is None else os.environ.update({key: value})
    return gate_reply, ledger_reply


def test_c2_the_verifiers_accept_what_the_hook_lets_through_and_not_what_it_refuses():
    fx = s46.Fx("tails_request_agree")
    good = lines(fx.sha, fx.base, fx.base)
    text = "".join(v + "\n" for v in good.values())
    assert send(text) is None
    assert _verifiers(fx, text) == ("reply-1", "reply-1")
    broken = {"no delivery line": {**good, "delivery": ""}, "two head lines": {**good, "head": f"{good['head']}\n" * 2},
              "no base": {**good, "base": ""}, "short target": {**good, "target": f"TARGET: {fx.base[:12]}"}}
    broken.update({f"scope {k}": {**good, "scope": v} for k, v in BAD_SCOPES.items()})
    broken.update({f"delivery {k}": {**good, "delivery": v} for k, v in bad_deliveries(fx.base).items()})
    for label, parts in broken.items():
        text = "".join(v.rstrip("\n") + "\n" for v in parts.values() if v)
        assert send(text) is not None, label
        assert None in _verifiers(fx, text), label


def test_c3_the_registry_wires_the_hook_to_the_send_tools_of_claude_code_only():
    reg = json.loads((HOOKS / "registry.json").read_text(encoding="utf-8"))["hooks"]
    entry = [e for e in reg if e["script"] == "gpt_request_form.py"]
    assert len(entry) == 1 and entry[0]["event"] == "PreToolUse" and "codex" not in entry[0], entry
    for tool in SEND:
        assert h.claude_matches(entry[0]["claude"], tool), tool
    for tool in ("mcp__pm-bridge__gpt_wait", "mcp__pm-bridge__pm_bridge_health", "Bash"):
        assert not h.claude_matches(entry[0]["claude"], tool), tool


def test_c3_the_build_holds_the_hook_and_its_built_copy_refuses():
    src = h.copy_source("tails_request_build")
    done = h.run([h.PY, str(src / "tools" / "build.py")], src)
    assert done.rc == 0, done.all[-1500:]
    built = src / "out" / "claude" / "hooks" / "gpt_request_form.py"
    assert built.is_file()
    settings = json.loads((src / "out" / "claude" / "settings.hooks.json").read_text(encoding="utf-8"))
    groups = settings.get("hooks", settings)["PreToolUse"]
    for tool in SEND:
        wired = [g for g in groups if h.claude_matches(g.get("matcher"), tool) and "gpt_request_form.py" in json.dumps(g)]
        assert len(wired) == 1, (tool, wired)
    assert "`HEAD:" in found(send(request(head=None), script=built))


def test_c3_the_build_starts_one_process_for_a_send_tool_with_both_checks_in_registry_order():
    src = h.copy_source("tails_request_group")
    done = h.run([h.PY, str(src / "tools" / "build.py"), "--python", h.PY], src)
    assert done.rc == 0, done.all[-1500:]
    settings = json.loads((src / "out" / "claude" / "settings.hooks.json").read_text(encoding="utf-8"))
    groups = settings.get("hooks", settings)["PreToolUse"]

    def processes(tool):
        return [e for g in groups if h.claude_matches(g.get("matcher"), tool) for e in g["hooks"]]

    def scripts(entry):
        return [a for a in entry["args"] if a.endswith(".py") and Path(a).name not in ("run_hook.py",
                                                                                     "run_hook_group.py")]

    for tool in SEND:
        got = processes(tool)
        assert len(got) == 1, (tool, got)
        assert [Path(s).name for s in scripts(got[0])] == ["gpt_request_form.py", "lessons_recall.py"], (tool, got)
    assert [[Path(s).name for s in scripts(e)] for e in processes("mcp__other__Edit")] == [["lessons_recall.py"]]
    assert processes("mcp__pm-bridge__pm_bridge_health") == []
    entry = processes(SEND[0])[0]
    state = h.fresh("tails_request_group_state")
    built = src / "out" / "claude" / "hooks"  # the settings name the install folder; run the built copy instead
    args = [str(built / Path(a).name) if Path(a).name == "run_hook_group.py" else a for a in entry["args"]]
    ran = h.run([entry["command"], *args], src,
                {"HARNESS_GPT_REQUEST_FORM": "", "HARNESS_HOOK_STATE": str(state)},
                inp=json.dumps({"hook_event_name": "PreToolUse", "tool_name": SEND[0],
                                "tool_input": {"text": request(head=None)}}))
    assert ran.rc == 0, ran.all
    out = json.loads(ran.out)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "`HEAD:" in out["permissionDecisionReason"], out


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals()))
