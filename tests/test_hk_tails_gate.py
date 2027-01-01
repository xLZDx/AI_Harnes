"""HK-TAILS-1: the refusal texts of harness/hooks/rules_gate.py and the comma form of a script name.

Expected results come from the task's acceptance criteria. The fixtures are those of tests/test_hk_push_remote.py
(repository, local bare remote, ledger, PM Bridge log, `gate.decide` in process) and tests/test_hk_noderun.py."""
import contextlib
import importlib.util
import itertools
import json
import os
import subprocess
import sys
import types
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, TESTS / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


node = _load("tails_noderun", "test_hk_noderun.py")
push = _load("tails_push_remote", "test_hk_push_remote.py")
h, gate, agentio, s46 = push.h, push.gate, push.agentio, push.s46

LATE = "ran out of time"
FOLDER = "cannot be read from the command"
SHARED = []


def fx():
    """One repository for the cases that only read it."""
    if not SHARED:
        SHARED.append(s46.Fx("tails_shared"))
    return SHARED[0]


@contextlib.contextmanager
def patched_git(run_git):
    real = agentio.run_git
    agentio.run_git = lambda args, cwd=None, timeout=None: run_git(real, args, cwd, timeout)
    try:
        yield
    finally:
        agentio.run_git = real


def only(call, args):
    """Whether the git call `args` is the one named by `call`. ("remote",) is the plain listing alone, not
    `remote get-url`; every other name is the first words of the call."""
    return list(args) == ["remote"] if list(call) == ["remote"] else list(args[:len(call)]) == list(call)


def decide(command=None, agent="", cwd=None, fail=None):
    """`fail` = (first words of the git call, result code): that call answers with the code instead of running."""
    repo = fx()
    state = {"HARNESS_PM_BRIDGE_ROOT": str(repo.pm), "HARNESS_HOOK_STATE": str(repo.pm / "hookstate"),
             "HARNESS_PM_BRIDGE_MESSAGES": str(repo.pm / "state" / "messages.jsonl")}
    before = {key: os.environ.get(key) for key in state}
    hit = []

    def run_git(real, args, where, timeout):
        if fail and only(fail[0], args):
            hit.append(list(args))
            return subprocess.CompletedProcess(["git", *args], fail[1], "", "simulated")
        return real(args, cwd=where, timeout=timeout)

    os.environ.update(state)
    try:
        with patched_git(run_git):
            reason = gate.decide({"tool_name": "Bash", "cwd": str(cwd or repo.repo), "agent_type": agent,
                                  "tool_input": {"command": command or repo.good()}})
    finally:
        for key, value in before.items():
            os.environ.pop(key, None) if value is None else os.environ.update({key: value})
    assert not fail or hit, f"the replaced git call never happened: {fail[0]}"
    return reason


def missing(reason):
    assert reason and "Missing: " in reason, reason
    return reason.split("Missing: ", 1)[1].rstrip(".")


# ---- criterion 1: a git call that ran out of time ------------------------------------------------------------------

PUSH_CALLS = (("rev-parse", "--show-toplevel"), ("remote",), ("remote", "get-url"), ("config", "--get-regexp"),
              ("rev-parse", "--verify"), ("merge-base",))
PR_CALLS = (("rev-parse", "--show-toplevel"), ("rev-parse", "--verify"), ("symbolic-ref",), ("check-ref-format",))


def _late_matches_code_128(command, calls):
    assert decide(command) is None, decide(command)  # control: without a failing call the command is allowed
    bad = []
    for call in calls:
        failed, late = decide(command, fail=(call, 128)), decide(command, fail=(call, 124))
        found = missing(failed).replace("exited 128", "exited 124")
        ok = (LATE not in failed and late and LATE in late and late.count(LATE) == 1 and f"git {call[0]}" in late
              and found in late)
        if not ok:
            bad.append((call, "code 128:", failed[-200:], "code 124:", late and late[-300:]))
    assert not bad, bad


def test_c1_a_late_git_call_of_a_push_says_so_and_still_names_what_was_found():
    _late_matches_code_128(fx().good(), PUSH_CALLS)


def test_c1_a_late_git_call_of_a_pull_request_says_so_and_still_names_what_was_found():
    _late_matches_code_128("gh pr create", PR_CALLS)


def test_c1_the_helper_for_the_plain_remote_listing_does_not_select_get_url():
    assert only(("remote",), ["remote"])
    assert not only(("remote",), ["remote", "get-url", "--push", "--all", "origin"])
    assert only(("remote", "get-url"), ["remote", "get-url", "--push", "--all", "origin"])


def test_c1_a_late_answer_of_the_remote_is_said_once():
    late = decide(fail=(("ls-remote",), 124))
    assert late and late.count(LATE) == 1 and "main/master tip" in late, late


def test_c1_a_budget_used_up_between_two_calls_names_the_first_call_that_got_no_time():
    now, real_time = [1000.0], gate.time

    def run_git(real, args, cwd, timeout):
        done = real(args, cwd=cwd, timeout=timeout)
        if list(args) == ["remote"]:
            now[0] += gate.PUSH_BUDGET_S + 1  # this call answers, but nothing is left for the next one
        return done

    command = fx().good()
    gate.time = types.SimpleNamespace(monotonic=lambda: now[0], strftime=real_time.strftime)
    try:
        with patched_git(run_git):
            state = str(fx().pm)
            os.environ["HARNESS_PM_BRIDGE_ROOT"] = state
            try:
                reason = gate.decide({"tool_name": "Bash", "cwd": str(fx().repo), "tool_input": {"command": command}})
            finally:
                os.environ.pop("HARNESS_PM_BRIDGE_ROOT", None)
    finally:
        gate.time = real_time
    assert reason and LATE in reason and "`git remote`" in reason and "push URL of remote origin" in reason, reason


def test_c1_the_next_decision_is_not_affected():
    assert LATE in decide(fail=(("merge-base",), 124))
    other = decide(fx().good(branch="sprint/other"))
    assert other and "does not match an active sprint branch" in other and LATE not in other, other
    assert LATE in decide(fail=(("remote",), 124))
    assert decide() is None
    assert LATE in decide("gh pr create", fail=(("symbolic-ref",), 124))
    again = decide(fail=(("remote",), 128))
    assert again and LATE not in again, again


# ---- criterion 2: a folder that cannot be read ----------------------------------------------------------------------

UNREAD = ("popd && ", "popd; ", "pushd x; popd; ", "cd && ", "cd; ", "cd $D && ", "cd ${D} && ", "cd $(cat d) && ",
          "cd `cat d` && ", "cd \"$(cat d)\" && ")


def test_c2_a_push_or_pull_request_from_an_unreadable_folder_says_so():
    bad = []
    for prefix in UNREAD:
        for command in (prefix + fx().good(), prefix + "git push", prefix + "gh pr create"):
            reason = decide(command)
            if not (reason and FOLDER in reason):
                bad.append((command, reason and reason[-250:]))
    for command in ("git -C $D push", "git -C $(cat d) push"):
        reason = decide(command)
        if not (reason and FOLDER in reason):
            bad.append((command, reason and reason[-250:]))
    assert not bad, bad


def test_c2_a_named_test_in_an_unreadable_folder_is_refused_and_says_so():
    cwd = node.project()
    assert node.decide("node --test tests/a.test.mjs", "tdd-guide", cwd) is None  # control
    bad = []
    for prefix in UNREAD:
        for agent in ("", "tdd-guide"):
            reason = node.decide(prefix + "node --test tests/a.test.mjs", agent, cwd)
            if not (reason and FOLDER in reason):
                bad.append((agent or "main", prefix, reason and reason[:250]))
    assert not bad, bad


def test_c2_a_readable_folder_is_not_called_unreadable():
    suite = node.decide("node --test", "tdd-guide")
    assert suite and FOLDER not in suite, suite
    absent = decide("cd /no/such/folder && git push", cwd=h.fresh("tails_plain_folder"))
    assert absent and "cannot be resolved to a git repository" in absent and FOLDER not in absent, absent


def test_c2_the_refusal_shows_the_folder_as_far_as_it_was_read():
    top = h.fresh("tails_read_as_far").as_posix()
    for target, shown in (("$DIR", "/$DIR"), ("$(cat d)", "/$(...)")):
        for command in (f"cd {top}/{target} && " + fx().good(), f"cd {top}/{target} && gh pr create"):
            reason = decide(command)
            assert reason and FOLDER in reason and "read as far as" in reason, (command, reason)
            assert shown in reason.replace("\\", "/"), (command, reason)


def test_c2_the_causes_name_a_command_inside_a_substitution_after_a_cd():
    reason = decide(f"cd {h.fresh('tails_inner').as_posix()} && echo $(git push)")
    assert reason and FOLDER in reason and "inside $(...) after a cd" in reason, reason


def test_c3_a_delayed_expansion_script_name_is_named_as_unreadable():
    for agent in ("", "tdd-guide"):
        reason = node.decide("node --run !S!", agent)
        assert reason and "the script of" in reason and FOLDER in reason, (agent, reason)


# ---- criterion 3: no internal mark ----------------------------------------------------------------------------------

WITH_SUBSTITUTION = (
    "node --run $(cat s)", "node --run `cat s`", "npm run lint $(cat s)", "npx eslint $(ls)", "pytest $(ls)",
    "npx vitest run $(cat f)", "node --test $(ls tests)", "git -C $(cat d) push", "git -C /no/$(cat d) push",
    "cd $(cat d) && git push", "git push $(cat r) HEAD", "gh workflow run $(cat w)", "npm run $(cat s)lint",
    "python -m pytest $(ls)", "tsc $(ls)",
)


def test_c3_no_refusal_shows_the_internal_mark():
    refused, bad = 0, []
    for command in WITH_SUBSTITUTION:
        for agent in ("", "tdd-guide", "code-reviewer"):
            reason = decide(command, agent)
            if reason is None:
                continue
            refused += 1
            if "\x01" in reason or "SUBST_" in reason:
                bad.append((command, reason[:250]))
    assert refused > 20, refused  # the check above must have something to check
    assert not bad, bad


def test_c3_the_hook_output_shows_a_substitution_as_dollar_parentheses():
    payload = {"tool_name": "Bash", "cwd": str(fx().repo), "tool_input": {"command": "node --run $(cat s)"}}
    done = h.run([h.PY, "-I", str(s46.GATE)], fx().repo, {"HARNESS_HOOK_STATE": str(fx().pm / "hookstate")},
                 inp=json.dumps(payload))
    reason = json.loads(done.out)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "node --run $(...)" in reason and "\x01" not in reason and "SUBST_" not in reason, reason


def test_c3_an_unreadable_script_name_is_named_as_unreadable():
    for command in ("node --run $S", "node --run $(cat s)", "node --run=$S"):
        reason = node.decide(command, "tdd-guide")
        assert reason and "the script of" in reason and FOLDER in reason, (command, reason)


def test_c3_the_mark_is_hidden_when_the_script_name_is_shown_in_lower_case():
    for command in ("npm lint:$(echo x)", "npm test:$(echo x)"):
        for agent in ("", "tdd-guide"):
            reason = node.decide(command, agent)
            assert reason and "$(...)" in reason, (command, reason)
            assert "\x01" not in reason and "subst_" not in reason.lower(), (command, reason[:250])


def test_c1_a_pull_request_whose_rev_parse_used_up_the_budget_starts_with_the_time_message():
    now, real_time = [1000.0], gate.time

    def run_git(real, args, cwd, timeout):
        done = real(args, cwd=cwd, timeout=timeout)
        if list(args[:2]) == ["rev-parse", "--verify"]:
            now[0] += gate.PUSH_BUDGET_S + 1
        return done

    gate.time = types.SimpleNamespace(monotonic=lambda: now[0], strftime=real_time.strftime)
    os.environ["HARNESS_PM_BRIDGE_ROOT"] = str(fx().pm)
    try:
        with patched_git(run_git):
            reason = gate.decide({"tool_name": "Bash", "cwd": str(fx().repo),
                                  "tool_input": {"command": "gh pr create"}})
    finally:
        gate.time = real_time
        os.environ.pop("HARNESS_PM_BRIDGE_ROOT", None)
    assert missing(reason).startswith("the push decision ran out of time in `git "), reason


def test_c2_an_unreadable_git_c_target_still_denies_the_session_repository_fallback():
    for command in ("git -C $OTHER " + fx().good()[4:], "git -C $OTHER push"):
        reason = decide(command)
        assert reason and "session-repository fallback is denied" in reason and FOLDER in reason, (command, reason)


# ---- criterion 4: PowerShell's comma --------------------------------------------------------------------------------

SUITE = "would run a whole test suite"


def test_c4_a_prohibited_first_script_of_a_comma_list_is_refused():
    bad = []
    for script, needle in (("test", SUITE), ("lint", "is lint"), ("typecheck", "is typecheck"),
                           ("verify", "is a verify script")):
        for name in (f"{script},x", f",{script},x", f"{script},"):
            for command in (f"npm run {name}", f"node --run {name}"):
                for agent, tool in (("", "PowerShell"), ("tdd-guide", "PowerShell"), ("tdd-guide", "Bash")):
                    reason = node.decide(command, agent, tool=tool)
                    if not (reason and needle in reason):
                        bad.append((command, agent or "main", tool, reason and reason[:200]))
    assert not bad, bad


def test_c4_a_list_that_starts_with_an_ordinary_script_is_judged_as_that_script():
    node.check(("npm run build,test", "node --run build,test"), ("", "tdd-guide"), None, tool="PowerShell")


def test_c4_a_script_whose_own_name_holds_a_comma_and_ends_in_lint_stays_refused():
    node.check(("npm run a,b:lint", "node --run a,b:lint"), ("", "tdd-guide"), "is lint")


def test_c4_a_comma_list_is_never_allowed_by_naming_a_file():
    node.check(("npm run test,a:lint -- tests/a.test.ts", "node --run test,a:lint -- tests/a.test.ts",
                "npm run typecheck,a:lint -- tests/a.test.ts", "npm run verify,a:lint -- tests/a.test.ts"),
               ("", "tdd-guide"), "")


# ---- a name that had a prohibited kind keeps it ---------------------------------------------------------------------

MAIN_REF = "9dada28"  # main before HK-TAILS
WORDS = ("test", "lint", "verify", "typecheck", "tsc", "build", "x", "")


def main_gate():
    """harness/hooks/rules_gate.py of main, read from git so that it does not depend on a copy on this machine."""
    if "tails_main_gate" not in sys.modules:
        shown = subprocess.run(["git", "-C", str(h.SRC), "show", f"{MAIN_REF}:harness/hooks/rules_gate.py"],
                               capture_output=True, check=True)
        path = h.fresh("tails_main_gate") / "rules_gate.py"
        path.write_bytes(shown.stdout)
        spec = importlib.util.spec_from_file_location("tails_main_gate", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["tails_main_gate"] = module
        spec.loader.exec_module(module)
    return sys.modules["tails_main_gate"]


def test_c5_a_name_with_a_prohibited_kind_on_main_has_exactly_the_same_kind():
    names = set(WORDS)
    for a, b in itertools.product(WORDS, repeat=2):
        for first in ",:-_.":
            names.add(a + first + b)
            names.update(a + first + b + second + c for c in WORDS for second in ",:-_.")
    old = main_gate().script_kind
    had = {n: old(n) for n in names if old(n)}
    assert set(had.values()) == {"test", "lint", "verify", "typecheck"} and len(had) > 1000, (len(had), set(had.values()))
    bad = sorted((n, kind, node.gate.script_kind(n)) for n, kind in had.items() if node.gate.script_kind(n) != kind)
    assert not bad, f"{len(bad)} of {len(had)} changed (name, main, now): {bad[:12]}"


def test_c5_a_list_that_main_called_lint_is_refused_with_the_text_of_main():
    command = "npm run test,a:lint -- tests/a.test.ts"
    for agent in ("",) + node.TEST_AGENTS + ("code-reviewer",):
        for tool in ("Bash", "PowerShell"):
            data = {"tool_name": tool, "cwd": str(node.CWD), "agent_type": agent, "tool_input": {"command": command}}
            before, now = main_gate().decide(data), node.gate.decide(data)
            assert before and "is lint" in before, (agent, before)
            assert now == before, (agent, tool, now, before)


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals()))
