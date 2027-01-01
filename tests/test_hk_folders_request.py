"""HK-FOLDERS-2: a request with two scopes (harness/hooks/_pm_approval.py, gpt_request_form.py), the matchers of
`registered_handlers` (tools/audit_projects.py) and the refusal text about an unreadable folder (rules_gate.py).

Expected results come from the task's acceptance criteria. Which registry checks Claude Code would run for a tool is
computed with `claude_matches` of tests/hv2.py, which states Claude Code's matching rule on its own."""
import functools
import importlib.util
import json
import re
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_spec)
sys.modules["hv2"] = h
_spec.loader.exec_module(h)

HOOKS = h.SRC / "harness" / "hooks"
sys.path.insert(0, str(HOOKS))
sys.path.insert(0, str(h.TOOLS))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


pm = _load("folders_pm_approval", HOOKS / "_pm_approval.py")
form = _load("folders_request_form", HOOKS / "gpt_request_form.py")
gate = _load("folders_text_gate", HOOKS / "rules_gate.py")
audit = _load("folders_audit", h.TOOLS / "audit_projects.py")
build = audit.installer

SEND = ("mcp__pm-bridge__gpt_send", "mcp__pm-bridge__gpt_send_and_await")
HEAD, BASE, TARGET, MARK = "a" * 40, "b" * 40, "c" * 40, "d" * 64
SPRINT = "HARNESS_REVIEW_SCOPE: SPRINT S1"
HEADERS = f"HARNESS_DELIVERY_BASE: master {BASE} {MARK}\nTARGET: {TARGET}\nBASE: {BASE}\nHEAD: {HEAD}\n"
OTHERS = ("HARNESS_REVIEW_SCOPE: COMMIT T1", f"HARNESS_REVIEW_SCOPE: COMMIT {HEAD}",
          "HARNESS_REVIEW_SCOPE: SUPERSEDE T1", f"HARNESS_REVIEW_SCOPE: SUPERSEDE {HEAD}")


def send(text, tool=SEND[0]):
    return form.decide({"tool_name": tool, "tool_input": {"text": text}})


def two_scopes():
    """An exact sprint line and a second scope line, in both orders, with and without the other header lines."""
    for other in OTHERS:
        for first, second in ((SPRINT, other), (other, SPRINT)):
            for newline in ("\n", "\r\n"):
                yield f"{first}\n{second}\n{HEADERS}".replace("\n", newline)
        yield f"{other}\nPlease review.\n\n{SPRINT}\n"
        yield f"{HEADERS}{other}\n  {SPRINT}  \n"


def test_c1_control_a_sprint_request_alone_passes_and_headers_are_complete():
    assert pm.request_form_problems(f"{SPRINT}\n{HEADERS}") == []
    assert send(f"{SPRINT}\n{HEADERS}") is None


def test_c1_an_exact_sprint_line_beside_a_commit_or_supersede_line_has_a_problem():
    bad = [text for text in two_scopes() if not any("HARNESS_REVIEW_SCOPE" in p for p in pm.request_form_problems(text))]
    assert not bad, bad[:3]


def test_c1_the_hook_refuses_it_before_it_is_sent_for_both_send_tools():
    bad = []
    for text in two_scopes():
        for tool in SEND:
            reason = send(text, tool)
            if not (reason and "GPT-PM request form" in reason and "HARNESS_REVIEW_SCOPE" in reason.split("Found: ")[1]):
                bad.append((tool, text, reason))
    assert not bad, bad[:3]


def test_c1_the_hook_as_a_process_denies_it():
    payload = {"tool_name": SEND[1], "tool_input": {"text": f"{OTHERS[0]}\n{SPRINT}\n{HEADERS}"}}
    done = h.run([h.PY, "-I", str(HOOKS / "gpt_request_form.py")], h.SRC, {"HARNESS_GPT_REQUEST_FORM": ""},
                 inp=json.dumps(payload))
    assert done.rc == 0, done.all
    assert json.loads(done.out)["hookSpecificOutput"]["permissionDecision"] == "deny", done.out


def test_c1_a_request_with_only_a_commit_or_supersede_scope_passes():
    mentions = ("", f"The full review uses {SPRINT} instead.\n", f"Is `{SPRINT}` the right line?\n",
                f"> {SPRINT}\n", f"{SPRINT} is the form of the full review.\n",
                "We do not review sprint scope here: HARNESS_REVIEW_SCOPE: SPRINT.\n")
    bad = []
    for other in OTHERS:
        for mention in mentions:
            for text in (f"{other}\n{HEADERS}{mention}", f"{mention}{other}\nHEAD: {HEAD}\nHEAD: {HEAD}\n"):
                if pm.request_form_problems(text) or send(text) is not None:
                    bad.append((text, pm.request_form_problems(text)))
    assert not bad, bad[:3]


# ---- registered_handlers ---------------------------------------------------------------------------------------------

def config(groups):
    """A settings dict with one handler per matcher, named after it; None = no matcher key."""
    return {"hooks": {"PreToolUse": [{**({} if m is None else {"matcher": m}),
                                      "hooks": [{"type": "command", "command": f"h{i}"}]}
                                     for i, m in enumerate(groups)]}}


def picked(matcher, tool):
    return bool(audit.registered_handlers(config([matcher]), "PreToolUse", tool))


def check_matches(table):
    bad = [(m, tool, want) for m, tool, want in table if picked(m, tool) is not want]
    assert not bad, f"(matcher, tool, expected): {bad}"


def test_c2_a_name_or_a_list_of_names_matches_whole_names_only():
    check_matches([
        ("Bash", "Bash", True), ("Bash", "BashOutput", False), ("Bash", "PowerShell", False), ("Bas", "Bash", False),
        ("Edit|Write", "Edit", True), ("Edit|Write", "Write", True), ("Edit|Write", "MultiEdit", False),
        ("Edit|Write", "NotebookEdit", False), (SEND[0], SEND[0], True), (SEND[0], SEND[1], False),
        (f"{SEND[0]}|{SEND[1]}", SEND[1], True), ("Task", "Agent", True), ("Agent|Task", "Agent", True),
        ("Read", "Bash", False),
    ])


def test_c2_any_other_matcher_is_an_unanchored_regular_expression():
    check_matches([
        ("mcp__.*", SEND[1], True), ("gpt_send.*", SEND[1], True), ("Bas.", "BashOutput", True),
        ("^Bash$", "Bash", True), ("^Bash$", "BashOutput", False), ("^mcp__", "Bash", False),
        ("^(?!(?:Bash)$).*(?:mcp__)", SEND[0], True), ("^(?!(?:Bash)$).*(?:mcp__)", "Bash", False),
    ])


def test_c2_a_broken_expression_matches_nothing_and_no_matcher_matches_all():
    check_matches([("(", "Bash", False), ("[", "Bash", False), ("Bash(", "Bash", False), ("*Bash", "Bash", False),
                   (None, "Bash", True), ("", SEND[0], True), ("*", "Agent", True)])
    got = audit.registered_handlers(config(["(", "Bash"]), "PreToolUse", "Bash")
    assert [cmd for cmd, _timeout in got] == ["h1"], got  # the broken group does not hide the next one


TOOLS_ASKED = ("Bash", SEND[1], "Agent")


@functools.lru_cache(maxsize=None)
def registry():
    hooks = json.loads((HOOKS / "registry.json").read_text(encoding="utf-8"))["hooks"]
    return [x for x in hooks if x["event"] == "PreToolUse" and "claude" in x]


def expected(tool):
    return sorted(x["script"] for x in registry() if h.claude_matches(x["claude"], tool))


def test_c2_the_combined_matchers_of_claude_tool_groups_are_found():
    grouped = [x for x in registry() if x["script"] not in build.SEPARATE_HOOKS]
    entries = build.claude_tool_groups(grouped)
    entries += [(x["claude"], [x]) for x in registry() if x["script"] in build.SEPARATE_HOOKS]
    cfg = {"hooks": {"PreToolUse": [{"matcher": m, "hooks": [{"command": x["script"]} for x in checks]}
                                    for m, checks in entries]}}
    assert any("|" in m for m, _ in entries) and any(m.startswith("^(?!") for m, _ in entries), [m for m, _ in entries]
    for tool in TOOLS_ASKED:
        got = sorted(cmd for cmd, _timeout in audit.registered_handlers(cfg, "PreToolUse", tool))
        assert expected(tool), tool
        assert got == expected(tool), (tool, got, expected(tool))


def test_c2_the_built_claude_configuration_gives_the_checks_of_the_registry():
    cfg = {"hooks": build.hook_config("claude", Path("D:/tmp/hk_folders_hooks"), h.PY)}
    names = {x["script"] for x in registry()}
    for tool in TOOLS_ASKED:
        handlers = audit.registered_handlers(cfg, "PreToolUse", tool)
        got = sorted(n for cmd, _timeout in handlers for n in re.findall(r"[\w-]+\.py", cmd) if n in names)
        assert got == expected(tool), (tool, got, expected(tool))


# ---- the refusal about an unreadable folder --------------------------------------------------------------------------

def refusal(command, cwd, agent=""):
    return gate.decide({"tool_name": "Bash", "cwd": str(cwd), "agent_type": agent, "tool_input": {"command": command}})


def check_text(reason):
    assert reason and "cannot be read from the command" in reason, reason
    text = reason.split("cannot be read from the command", 1)[1]
    assert re.search(r"for example|for instance|such as|e\.g\.", text), text
    assert re.search(r"\bcd -(?![\w-])", text), text
    assert re.search(r"\bcd ~user\b", text), text
    assert re.search(r"\bcd\b[^.]*\b(two|2)\b", text), text


FOLDER_NOT_READ = ("cd -", "cd ~user", "cd one two")


def test_c3_a_pull_request_refusal_names_the_examples():
    repo = h.mk_repo("hk_folders_text")
    for cd in FOLDER_NOT_READ:
        check_text(refusal(f"{cd} && gh pr create", repo))


def test_c3_a_test_refusal_names_the_examples():
    folder = h.fresh("hk_folders_text_node")
    (folder / "a.test.mjs").write_text("", encoding="utf-8")
    for cd in FOLDER_NOT_READ:
        check_text(refusal(f"{cd} && npx vitest run a.test.mjs", folder, "tdd-guide"))


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals(), workers=4))
