"""HK-NAMED-1: a test agent may run named `*-acceptance` scripts with `node --test` (gate harness/hooks/rules_gate.py).

Expected results come from the task's acceptance criteria. The gate's `decide` is called in process.
"""
import importlib.util
import os
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_spec)
sys.modules["hv2"] = h
_spec.loader.exec_module(h)

GATE = h.SRC / "harness" / "hooks" / "rules_gate.py"
_gate_spec = importlib.util.spec_from_file_location("rules_gate_hk", GATE)
gate = importlib.util.module_from_spec(_gate_spec)
_gate_spec.loader.exec_module(gate)

TEST_AGENTS = ("functional-test-reviewer", "tdd-guide", "e2e-runner")
NOT_TEST_AGENTS = ("", "code-reviewer", "implementation-engineer")
EVERYONE = TEST_AGENTS + NOT_TEST_AGENTS
CWD = h.fresh("hk_named_cwd")
SUITE = "would run a whole test suite"

NAMED = (
    "node --test scripts/e2e/x-acceptance.mjs",
    "node --test scripts/e2e/x-acceptance.js",
    "node --test scripts/e2e/x-acceptance.cjs",
    "node --test scripts/e2e/x-acceptance.ts",
    "node --test x-acceptance.mjs",
    'node --test "scripts\\e2e\\x-acceptance.mjs"',
    "node --test scripts\\e2e\\x-acceptance.mjs",
    "node --test --test-reporter=spec scripts/e2e/x-acceptance.mjs",
    "node --test scripts/e2e/x-acceptance.mjs scripts/e2e/y-acceptance.cjs",
    "node --test tests/a.test.mjs scripts/e2e/x-acceptance.mjs",
)
# not a named test file: each alone, and each beside a named acceptance file
UNBOUNDED = ("scripts/e2e", "scripts/e2e/", "scripts/e2e/*-acceptance.mjs", '"scripts/**/*-acceptance.mjs"',
             "scripts/my-acceptance-helper.mjs", "scripts/unacceptance.mjs", "scripts/acceptance/run.mjs",
             "scripts/verify.mjs", "scripts/verify-all.js")


# refused for everyone, test agents included: verify scripts, globs, a reporter module named like a test, near-miss names
REFUSED_EVERYONE = (
    "node --test verify-acceptance.mjs",
    "node verify-acceptance.mjs --test",
    "node --test a.test.mjs verify-acceptance.mjs",
    'node --test "**/*{,::}-acceptance.mjs"',
    "node --test --test-reporter ./json-acceptance.mjs",
    "node --test --test-reporter ./json.test.mjs",
    "node --test acceptance.js",
    "node --test x_acceptance.mjs",
    "node --test x.acceptance.mjs",
    "node --test x-acceptance.mts",
)
# an option's separate value is not a file to run, and a test file named verify-*.test.mjs is still a test file
ALLOWED_WITH_VALUES = (
    "node --test --test-reporter spec scripts/e2e/x-acceptance.cjs",
    "node --test --test-name-pattern saves scripts/e2e/x-acceptance.mjs",
    "node --test tests/verify-login.test.mjs",
)


# Node reads options only up to the first file; every later word is one more file or glob, so these widen the run
WIDENING = (
    'node --test a.test.js --test-name-pattern "**/*.js"',
    "node --test a.test.js --test-reporter src",
    'node --test a.test.js -t "**/*.js"',
    'node --test a.test.js "--x=**/*.js"',
    'node --test "tests/{..,::}/**/*.js"',
    'node --test "tests/{,::}**/*.js"',
    "node --test --test-reporter a.test.js",  # the file is the reporter's value: no file is left
    "node --test --test-reporter",
    "node --test tests/ tests/a.test.mjs",
    # after the first file every word is a file for Node, a word that looks like an option included
    "node --test scripts/e2e/x-acceptance.mjs --test-reporter=spec",
    "node --test a.test.mjs --test-reporter=spec",
    "node --test a.test.mjs -x",
    "node --test -- --x",
)
ALLOWED_OPTION_PLACES = (
    "node --test --test-reporter spec a.test.js",
    "node --import tsx --test tests/a.test.ts",
    "node --test tests/a.test.mjs scripts/e2e/x-acceptance.cjs",
)


# third round: words after `--`, value options that leave no file, and extended globs
WIDENING_AFTER_END = (
    'node --test -- -C "tests/**/*.test.js" a.test.js',
    "node --test --test-coverage-exclude tests/a.test.js",
    'node --test "tests/!(zzz).test.mjs"',
    "node --test --",
    "node --test --title",
)
ALLOWED_AFTER_END = (
    "node --test -- tests/a.test.mjs",
    "node --test --title x tests/a.test.mjs",
    "node --test --test-reporter spec -- scripts/e2e/x-acceptance.mjs",
)


def check(commands, agents, needle, cwd=CWD):
    """needle None = must be allowed; otherwise refused with that text in the reason ("" = any refusal)."""
    bad = []
    for command in commands:
        for agent in agents:
            reason = gate.decide({"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command},
                                  "agent_type": agent})
            if (reason is not None) if needle is None else (reason is None or needle not in reason):
                bad.append((agent or "main", command, reason and reason[:160]))
    assert not bad, bad


def in_fresh_folder():
    """A new cwd holding one regular acceptance script and two folders whose names have an allowed form."""
    cwd = h.fresh("hk_named_fs")
    (cwd / "real-acceptance.mjs").write_text("", encoding="utf-8")
    for name in ("dir-acceptance.mjs", "dir.test.mjs"):
        (cwd / name).mkdir()
    return cwd


def spellings(path):
    """The absolute forms of a path: with forward slashes and, on Windows, as Git Bash writes it (/d/...)."""
    full = path.resolve().as_posix()
    forms = [full]
    if os.name == "nt":
        assert full[1:3] == ":/", full
        forms.append("/" + full[0].lower() + full[2:])
    return forms


def folder_commands(cwd):
    real = "real-acceptance.mjs"
    commands = []
    for name in ("dir-acceptance.mjs", "dir.test.mjs"):
        for target in [name] + spellings(cwd / name):
            for t in (target, target + "/"):
                commands += [f'node --test "{t}"', f'node --test {real} "{t}"', f'node --test "{t}" {real}']
    return tuple(commands)


def regular_commands(cwd):
    return tuple(f'node --test "{t}"' for t in ["real-acceptance.mjs"] + spellings(cwd / "real-acceptance.mjs"))


MISSING = ("node --test missing-acceptance.mjs", "node --test missing.test.mjs",
           "node --test nowhere/missing-acceptance.mjs",
           "node --test real-acceptance.mjs missing-acceptance.mjs")


def test_c1_named_acceptance_files_are_allowed_for_each_test_agent():
    check(NAMED, TEST_AGENTS, None)


def test_c2_the_same_commands_are_refused_for_main_session_and_other_agents():
    check(NAMED, NOT_TEST_AGENTS, "")


def test_c3_bare_node_test_is_refused_for_everyone():
    check(("node --test", "node --test --test-reporter=spec"), EVERYONE, "")


def test_c3_unbounded_target_alone_is_refused_for_everyone():
    check(tuple(f"node --test {t}" for t in UNBOUNDED), EVERYONE, "")


def test_c3_unbounded_target_beside_a_named_file_is_refused_for_everyone():
    named = "scripts/e2e/x-acceptance.mjs"
    check(tuple(f"node --test {named} {t}" for t in UNBOUNDED), EVERYONE, "")
    check(tuple(f"node --test {t} {named}" for t in UNBOUNDED), EVERYONE, "")


def test_c3_verify_script_whose_name_ends_in_acceptance_is_refused_for_everyone():
    check(("node --test scripts/verify-acceptance.mjs",
           "node --test scripts/e2e/x-acceptance.mjs scripts/verify-acceptance.mjs"), EVERYONE, "")


def test_c4_other_runners_still_judge_such_a_file_as_a_whole_suite():
    check(("npx vitest run scripts/e2e/x-acceptance.ts", "vitest run scripts/e2e/x-acceptance.ts",
           "jest scripts/e2e/x-acceptance.ts", "npx jest scripts/e2e/x-acceptance.js",
           "deno test scripts/e2e/x-acceptance.ts"), EVERYONE, SUITE)


def test_c5_refused_forms_are_refused_for_everyone():
    check(REFUSED_EVERYONE, EVERYONE, "")


def test_c6_option_values_and_verify_named_test_files_are_allowed_for_each_test_agent():
    check(ALLOWED_WITH_VALUES, TEST_AGENTS, None)


def test_c6_the_same_commands_are_refused_for_main_session_and_other_agents():
    check(ALLOWED_WITH_VALUES, NOT_TEST_AGENTS, "")


def test_c7_words_after_the_first_file_that_widen_the_run_are_refused_as_a_whole_suite():
    check(WIDENING, EVERYONE, SUITE)


def test_c8_options_before_the_file_and_self_contained_options_are_allowed_for_each_test_agent():
    check(ALLOWED_OPTION_PLACES, TEST_AGENTS, None)


def test_c8_the_same_commands_are_refused_for_main_session_and_other_agents():
    check(ALLOWED_OPTION_PLACES, NOT_TEST_AGENTS, "may be run only by")


def test_c9_end_of_options_missing_files_and_extended_globs_are_refused_for_everyone():
    check(WIDENING_AFTER_END, EVERYONE, SUITE)


def test_c10_named_files_after_options_and_end_of_options_are_allowed_for_each_test_agent():
    check(ALLOWED_AFTER_END, TEST_AGENTS, None)


def test_c10_the_same_commands_are_refused_for_main_session_and_other_agents():
    check(ALLOWED_AFTER_END, NOT_TEST_AGENTS, "may be run only by")


def test_c11_a_regular_acceptance_file_on_disk_is_allowed_for_each_test_agent():
    cwd = in_fresh_folder()
    check(regular_commands(cwd), TEST_AGENTS, None, cwd)


def test_c11_the_regular_file_is_refused_for_main_session_and_other_agents():
    cwd = in_fresh_folder()
    check(regular_commands(cwd), NOT_TEST_AGENTS, "may be run only by", cwd)


def test_c12_a_folder_with_an_allowed_name_is_refused_for_everyone_as_a_whole_suite():
    cwd = in_fresh_folder()
    check(folder_commands(cwd), EVERYONE, SUITE, cwd)


def test_c13_a_missing_name_of_an_allowed_form_is_allowed_for_each_test_agent():
    cwd = in_fresh_folder()
    check(MISSING, TEST_AGENTS, None, cwd)


# the gate cannot read these names as written: commas, variables, a home folder, an unknown folder after cd
UNREADABLE = (
    "node --test tests,a.test.mjs",
    "node --test a.test.mjs,tests/b.test.mjs",
    'node --test "$PWD/dir.test.mjs"',
    "node --test ~/proj/x-acceptance.mjs",
    'node --test "%CD%/x.test.mjs"',
    'cd "$DIR" && node --test x.test.mjs',
) + (("node --test /tmp/x.test.mjs",) if os.name == "nt" else ())  # Windows: Node reads /tmp unlike Git Bash
# spaces and parentheses are read as written
READABLE_IN_FOLDERS = (
    'node --test "my dir/a.test.mjs"',
    'node --test "app/(group)/a.test.ts"',
    "cd app && node --test x.test.mjs",
)


def in_folders_with_test_files():
    """A new cwd holding the test files that READABLE_IN_FOLDERS names."""
    cwd = h.fresh("hk_named_folders")
    for name in ("my dir/a.test.mjs", "app/(group)/a.test.ts", "app/x.test.mjs"):
        (cwd / name).parent.mkdir(parents=True, exist_ok=True)
        (cwd / name).write_text("", encoding="utf-8")
    return cwd


def test_c14_a_name_the_gate_cannot_read_as_written_is_refused_for_everyone_as_a_whole_suite():
    check(UNREADABLE, EVERYONE, SUITE)


def test_c15_files_in_folders_with_spaces_parentheses_or_after_cd_are_allowed_for_each_test_agent():
    check(READABLE_IN_FOLDERS, TEST_AGENTS, None, in_folders_with_test_files())


def test_c15_the_same_commands_are_refused_for_main_session_and_other_agents():
    check(READABLE_IN_FOLDERS, NOT_TEST_AGENTS, "may be run only by", in_folders_with_test_files())


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals()))
