"""S49: rule 4 (R1) of the SOURCE gate harness/hooks/rules_gate.py.

Test agents may run NAMED test files; full suites are refused for everyone; lint, typecheck, verify and CI stay refused;
a build is not refused; the main session may run a plain `python <test script>`, another subagent may not.
The gate runs as a real PreToolUse subprocess.
"""
import importlib.util
import json
import os
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_spec)
sys.modules["hv2"] = h
_spec.loader.exec_module(h)

GATE = h.SRC / "harness" / "hooks" / "rules_gate.py"
TEST_AGENTS = ("functional-test-reviewer", "tdd-guide", "e2e-runner")
OTHER = "code-reviewer"
MAIN = ""
EVERYONE = (*TEST_AGENTS, OTHER, MAIN)
CWD = h.fresh("s49_cwd")


def decide(command, agent):
    """Deny reason, or None when allowed. A hook crash is not an allow."""
    state = h.fresh("s49_state")
    payload = {"tool_name": "Bash", "cwd": str(CWD), "tool_input": {"command": command}, "agent_type": agent}
    r = h.run([h.PY, "-I", str(GATE)], CWD, {"HARNESS_HOOK_STATE": str(state), "PYTHONDONTWRITEBYTECODE": "1"},
              inp=json.dumps(payload))
    assert r.rc == 0, r.all
    log = state / "rules_gate" / "gate.log"
    assert not log.is_file() or "hook-error" not in log.read_text(encoding="utf-8"), log.read_text(encoding="utf-8")
    if not r.out.strip():
        return None
    return json.loads(r.out)["hookSpecificOutput"]["permissionDecisionReason"]


def check(commands, agents, needle):
    """needle None = must be allowed; otherwise denied with that text in the reason."""
    bad = []
    for command in commands:
        for agent in agents:
            reason = decide(command, agent)
            if (reason is not None) if needle is None else (not reason or needle not in reason):
                bad.append((agent or "main", command, needle, reason and reason[-220:]))
    assert not bad, bad


NAMED = ("pytest tests/test_a.py", "python -m pytest tests/test_a.py::test_one", "npx vitest run src/a.test.ts",
         "python -m unittest tests.test_a",
         "pytest tests/test_a.py::T::t", "deno test tests/a.test.ts", "node tests/test_a.mjs", "bun test tests/a.test.ts",
         "pytest -k x tests/test_a.py")
FULL = ("pytest", "pytest -q", "python -m pytest", "npm test", "npm run test", "pnpm test", "yarn test", "npx vitest",
        "vitest run", "jest", "python -m unittest", "python -m unittest discover")
SCRIPT = ("python -I tests/test_x.py", "python tests/functional_x.py")


def test_named_test_files_are_allowed_for_each_test_agent():
    check(NAMED, TEST_AGENTS, None)


def test_named_test_files_are_refused_for_main_session_and_other_subagent():
    check(NAMED, (MAIN, OTHER), "may be run only by")


def test_full_suites_are_refused_for_everyone():
    check(FULL, EVERYONE, "would run a whole test suite")


# review findings: a run that is not bounded to named test files is a whole suite, whoever asks
WIDENED = ("pytest tests/ tests/test_a.py", "pytest tests/test_a.py tests/", "python -m pytest tests/ tests/test_a.py",
           "pytest tests/test_*.py", "pytest tests/*.py tests/test_a.py", "pytest -k x", "pytest -k x tests/")
PACKAGE_SCRIPTS = ("npm test -- tests/a.test.ts", "npm run test -- tests/a.test.ts", "npm t -- tests/a.test.ts",
                   "yarn test:unit x.test.ts", "yarn test tests/a.test.ts", "pnpm test tests/a.test.ts",
                   "pnpm run test tests/a.test.ts", "npm run test:unit -- tests/a.test.ts", "bun run test tests/a.test.ts")
BARE_FILTER = ("npx vitest run a.test.ts", "vitest a.test.ts", "jest a.test.ts", "npx vitest run auth", "jest auth",
               "npx vitest run auth src/a.test.ts", "jest src/a.test.ts auth", "npx vitest run src/ src/a.test.ts")
MIXED = ("flutter test test/x_test.dart test/", "flutter test test/ test/x_test.dart",
         "go test ./... x_test.go", "go test x_test.go ./pkg", "playwright test tests/x.spec.ts tests/",
         "playwright test auth tests/x.spec.ts")
RUNTIME_DIR = ("node --test", "node --test tests/", "node --test tests/a.test.mjs tests/", "deno test", "deno test tests/",
               "deno test tests/a.test.ts tests/", "bun test", "bun test tests/", "bun test tests/a.test.ts tests/")
VERIFY_SCRIPTS = ("node scripts/verify_all.js", "tsx scripts/verify.ts", "deno run scripts/verify.ts")


def test_directory_or_glob_beside_a_file_is_a_whole_suite():
    check(WIDENED, EVERYONE, "would run a whole test suite")


def test_package_scripts_with_a_file_name_are_a_whole_suite():
    check(PACKAGE_SCRIPTS, EVERYONE, "would run a whole test suite")


def test_vitest_jest_filter_that_is_not_a_path_is_a_whole_suite():
    check(BARE_FILTER, EVERYONE, "would run a whole test suite")


def test_mixed_target_lists_for_flutter_go_playwright_are_a_whole_suite():
    check(MIXED, EVERYONE, "would run a whole test suite")


def test_runtime_test_runner_without_a_file_or_with_a_directory_is_a_whole_suite():
    check(RUNTIME_DIR, EVERYONE, "would run a whole test suite")


def test_javascript_and_typescript_verify_scripts_are_refused_for_everyone():
    check(VERIFY_SCRIPTS, EVERYONE, "is a verify script, which is prohibited")


def test_plain_python_test_script_is_allowed_for_main_session_and_test_agents():
    check(SCRIPT, (*TEST_AGENTS, MAIN), None)


def test_plain_python_test_script_is_refused_for_another_subagent():
    check(SCRIPT, (OTHER,), "only for the main session or a test agent")


def test_lint_typecheck_verify_and_ci_are_refused_for_everyone():
    check(("npm run lint", "eslint .", "ruff check ."), EVERYONE, "is lint, which is prohibited")
    check(("tsc --noEmit", "npm run typecheck", "mypy src"), EVERYONE, "is typecheck, which is prohibited")
    check(("npm run verify", "python scripts/verify_all.py"), EVERYONE, "is a verify script, which is prohibited")
    check(("gh workflow run ci.yml", "gh run rerun 5", "gh pr checks 12"), EVERYONE, "starts or reads CI")


def test_builds_are_not_refused():
    check(("npm run build", "vite build", "tsc -p tsconfig.json", "flutter build apk"), EVERYONE, None)


# a shell redirection is not a test target
NAMED_REDIRECTED = ("pytest tests/test_a.py 2>&1", "pytest tests/test_a.py > out.log", "pytest tests/test_a.py 2>$null",
                    "pytest tests/test_a.py 2>&1 | tail -20", "npx playwright test tests/e2e_x.spec.ts 2>&1", "pytest tests/test_a.py 2> err.log",
                    r"pytest tests/test_a.py > D:\out\run.log",
                    "pytest tests/test_a.py >&2", "pytest tests/test_a.py > /dev/null", "pytest tests/test_a.py 2>$NULL",
                    "pytest tests/test_a.py>out.log")
FULL_REDIRECTED = ("pytest 2>&1", "pytest > out.log", "npm test 2>&1", "pytest tests/ 2>&1",
                   "pytest tests/test_a.py tests/ > out.log",
                   "pytest>out.log", "npm test>out.log", "pytest>>out.log", "pytest<in.txt", "pytest>out.log 2>&1",
                   "pytest tests/>x.py")
# neither a redirect target nor a comment names a test; a target written after a redirection still counts
FULL_DISGUISED = ("pytest > tests/test_a.py", "pytest 2> tests/test_a.py", "pytest # tests/test_a.py",
                  "pytest tests/test_a.py > out.log tests/", "pytest tests/test_a.py 2>&1 tests/")


def test_a1_named_run_with_a_redirection_is_allowed_for_test_agents():
    check(NAMED_REDIRECTED, TEST_AGENTS, None)


def test_a1_named_run_with_a_redirection_stays_refused_for_main_session_and_others():
    check(NAMED_REDIRECTED, (MAIN, OTHER), "may be run only by")


def test_a1_named_run_with_a_trailing_comment_is_refused():
    # contract change: a trailing shell comment is no longer supported, the gate fails closed on it
    check(("pytest tests/test_a.py # AC1",), EVERYONE, "would run a whole test suite")


def test_a2_process_substitution_is_not_dropped_as_a_redirection():
    check(("pytest tests/test_a.py <(npm test)", "pytest tests/test_a.py >(tee x)"), EVERYONE,
          "would run a whole test suite")


def test_a2_force_overwrite_redirection_does_not_hide_a_directory():
    check(("pytest tests/test_a.py >| f tests/",), EVERYONE, "would run a whole test suite")


def test_a2_ordinary_pipe_still_splits_the_command():
    check(("pytest tests/test_a.py | npm test",), TEST_AGENTS, "would run a whole test suite")


def test_d1_redirection_with_a_target_that_is_not_plain_is_refused():
    check(("pytest tests/test_a.py > $(npm test)", "pytest tests/test_a.py > `npm test`",
           'pytest tests/test_a.py > "out file.log" tests/', "pytest tests/test_a.py > x(y) tests/",
           "pytest tests/test_a.py >", "pytest tests/test_a.py > <(npm test)"), EVERYONE,
          "would run a whole test suite")


def test_d1_quoted_plain_target_is_refused_fail_closed():
    check(('pytest tests/test_a.py > "out.log"',), EVERYONE, "would run a whole test suite")


def test_d1_line_continuation_after_a_redirection_operator_does_not_hide_a_directory():
    # bash joins the lines: the next word is the target and tests/ is still an argument of pytest
    check(("pytest tests/test_a.py > \\\nlog tests/", "pytest tests/test_a.py 2> \\\nerr.log tests/"), EVERYONE,
          "would run a whole test suite")


def test_d1_target_that_the_shell_would_expand_is_refused():
    check(("pytest tests/test_a.py > {a,tests/}", "pytest tests/test_a.py >{a,tests/}",
           "pytest tests/test_a.py > *.log tests/"), EVERYONE, "would run a whole test suite")


def test_e1_force_overwrite_form_is_refused_fail_closed():
    # contract change: the special handling of `>|` is removed, so `|` always splits and the run is refused
    check(("pytest tests/test_a.py >| out.log",), EVERYONE, "would run a whole test suite")


def test_e1_an_escaped_angle_before_a_pipe_does_not_hide_the_second_command():
    check((r"echo \>| npm test", r"echo x \>|pytest"), EVERYONE, "would run a whole test suite")


def test_e2_target_with_a_cmd_separator_is_refused():
    check(("pytest tests/test_a.py >nul,tests", "pytest tests/test_a.py >a=b tests/"), EVERYONE,
          "would run a whole test suite")


def test_e2_target_with_a_variable_substitution_or_a_directory_after_the_ampersand_is_refused():
    check(("pytest tests/test_a.py > f$IFS", "pytest tests/test_a.py > $X tests/", "pytest tests/test_a.py >&tests/"),
          EVERYONE, "would run a whole test suite")


def test_e2_substitution_in_a_redirection_target_is_judged_by_its_inner_command():
    # `$(...)` and backtick substitutions are cut out by extract_subst before segments are judged, and the inner command
    # is analysed on its own. In a redirection target the output is a file name, never an argument of the test runner,
    # so the run is not widened.
    harmless = ("pytest tests/test_a.py > a$(echo tests/)",)
    check(harmless, TEST_AGENTS, None)
    check(harmless, (MAIN, OTHER), "may be run only by")
    check(("pytest tests/test_a.py > a$(npm test)", "pytest tests/test_a.py > $(pytest)"), EVERYONE,
          "would run a whole test suite")


def test_e3_drop_redirects_leaves_a_segment_that_names_git_unchanged():
    spec = importlib.util.spec_from_file_location("s49_gate", GATE)
    gate = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(GATE.parent))
    try:
        spec.loader.exec_module(gate)
    finally:
        sys.path.remove(str(GATE.parent))
    for seg in ("git push u a:refs/heads/main > out.txt", "git push u a:refs/heads/main 2>&1",
                "GIT.EXE log > .git/config", r'"C:\Git\cmd\git.exe" push u a:b >x'):
        assert gate.drop_redirects(seg) == seg, (seg, gate.drop_redirects(seg))
    assert gate.drop_redirects("pytest tests/test_a.py > out.txt 2>&1") == "pytest tests/test_a.py"


def test_e3_an_accepted_push_with_a_redirection_is_refused():
    spec = importlib.util.spec_from_file_location("s33", Path(__file__).resolve().parent / "test_s33_outgoing_ref.py")
    s33 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(s33)
    saved = {k: os.environ.get(k) for k in ("PYTHON", "HARNESS_HOOK_STATE")}
    os.environ.update(PYTHON=h.PY, HARNESS_HOOK_STATE=str(h.fresh("s49_push_state")))
    try:
        fx = s33.Fixture(h.fresh("s49_push"))
        sha = s33.git("rev-parse", "main", cwd=fx.repo).stdout.strip()
        fx.journal(sha)
        fx.ledger(sha)
        good = fx.push(sha)
        fx.expect(good, True)  # control: without a redirection this exact command is accepted
        for tail in (" > out.txt", " 2>&1", " >out.txt", " 2> err.log"):
            out = (fx.hook(good + tail) or {}).get("hookSpecificOutput", {})
            assert out.get("permissionDecision") == "deny", (tail, out)
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def test_a2_redirection_does_not_allow_a_full_suite():
    check(FULL_REDIRECTED, EVERYONE, "would run a whole test suite")


def test_a2_redirect_target_or_comment_is_not_a_named_test():
    check(FULL_DISGUISED, EVERYONE, "would run a whole test suite")


def test_a2_quoted_hash_or_angle_argument_does_not_hide_a_directory():
    check(('pytest tests/test_a.py "#" tests/', "pytest tests/test_a.py '>' tests/"), TEST_AGENTS,
          "would run a whole test suite")


def test_a2_apostrophe_in_a_comment_does_not_hide_the_next_command():
    check(("pytest tests/test_a.py # don't stop\nnpm test",), TEST_AGENTS, "would run a whole test suite")


# the command after `--` of the test-stand runner is judged like the same command typed directly
RUNNERS = ("python tools/teststand.py run D:/proj --timeout 60 -- ",
           "python C:/Users/x/.claude/tools/teststand.py run D:/proj --local --gpu --timeout 60 -- ")


def through_runner(*payloads):
    return tuple(runner + payload for runner in RUNNERS for payload in payloads)


def test_g1_runner_payload_whole_suite_is_refused_for_everyone():
    check(through_runner("python -m pytest", "pytest", "npm test", "npm test -m x", "pytest tests/",
                         '"cd sub && npm test"'), EVERYONE, "would run a whole test suite")


def test_g1_runner_payload_lint_is_refused_for_everyone():
    check(through_runner("npm run lint"), EVERYONE, "is lint, which is prohibited")


def test_g1_runner_payload_named_test_file_follows_the_direct_rule():
    named = through_runner("pytest tests/test_a.py", "python -m pytest tests/test_a.py")
    check(named, TEST_AGENTS, None)
    check(named, (MAIN, OTHER), "may be run only by")
    module = ("python -m teststand run D:/p -- pytest tests/test_a.py",)
    check(module, TEST_AGENTS, None)
    check(module, (MAIN, OTHER), "may be run only by")


def test_g1_runner_payload_that_is_no_check_and_runner_without_payload_are_allowed():
    check((*through_runner("python train.py --epochs 1", "nvidia-smi"), "python tools/teststand.py status",
           "python tools/teststand.py sync D:/proj"), EVERYONE, None)


def test_g1_runner_name_as_an_argument_of_another_program_does_not_open_the_rule():
    check(("python -m pytest teststand.py -- tests/", "pytest teststand.py -- tests/test_a.py"), EVERYONE, "would run a whole test suite")


def test_g1_other_spellings_of_the_runner_call_do_not_hide_a_whole_suite():
    tail = " run D:/proj --timeout 60 -- npm test"
    check(tuple(head + tail for head in ("python -X utf8 tools/teststand.py", "python -W ignore tools/teststand.py",
                                         "tools/teststand.py", "./tools/teststand.py",
                                         "python -- tools/teststand.py", "bash tools/teststand.py",
                                         "sh tools/teststand.py", "start /b tools/teststand.py")),
          EVERYONE, "would run a whole test suite")
    check(("python -m tools.teststand run D:/p -- npm test", "python -m teststand run D:/p -- npm test"),
          EVERYONE, "would run a whole test suite")


def test_h4_runner_payload_with_a_shell_operator_is_judged_as_a_command_line():
    head = "python tools/teststand.py run D:/p -- "
    check((head + "nvidia-smi",), EVERYONE, None)
    check((head + "pytest tests/test_a.py",), TEST_AGENTS, None)
    check(tuple(head + tail for tail in ('"echo.&pytest"', '"pytest>out.log"', 'echo x "&&" pytest',
                                         'echo x "|" npm test')), EVERYONE, "would run a whole test suite")


def test_h4_one_word_payload_with_escaped_quotes_is_judged_as_a_command_line():
    # bash hands the runner the line `"npm" test`, which typed directly is refused
    check(('"npm" test', r'python tools/teststand.py run D:/p -- "\"npm\" test"',
           r'python tools/teststand.py run D:/p -- "cmd /c \"npm test\""',
           r'python tools/teststand.py run D:/p -- "bash -c \"pytest\""'), EVERYONE, "would run a whole test suite")


def test_k1_runner_named_run_with_a_spaced_option_value_stays_a_named_run():
    named = through_runner('pytest tests/test_a.py -k "not slow"', 'pytest tests/test_a.py -m "not integration"')
    check(named, TEST_AGENTS, None)
    check(named, (MAIN, OTHER), "may be run only by")


def test_k2_runner_empty_quoted_word_does_not_hide_a_directory():
    check(through_runner('pytest -k "" tests/ tests/test_a.py'), EVERYONE, "would run a whole test suite")


def test_k2_runner_empty_quoted_option_value_is_a_named_run():
    named = through_runner('pytest -m "" tests/test_a.py')
    check(named, TEST_AGENTS, None)
    check(named, (MAIN, OTHER), "may be run only by")


def test_k3_escaped_redirection_character_is_an_argument():
    check((r"pytest tests/test_a.py --ignore \> tests/",), EVERYONE, "would run a whole test suite")


def test_k4_runner_payload_with_cmd_and_a_quoted_command_is_refused():
    check(through_runner('cmd /c "npm test"'), EVERYONE, "would run a whole test suite")


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals()))
