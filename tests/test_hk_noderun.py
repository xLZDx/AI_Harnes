"""HK-NODERUN: `node --run` and the option values of `node --test` in the gate harness/hooks/rules_gate.py.

Expected results come from the task's acceptance criteria. The gate's `decide` is called in process.
"""
import importlib.util
import sys
from pathlib import Path

_spec = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_spec)
sys.modules["hv2"] = h
_spec.loader.exec_module(h)

GATE = h.SRC / "harness" / "hooks" / "rules_gate.py"
_gate_spec = importlib.util.spec_from_file_location("rules_gate_noderun", GATE)
gate = importlib.util.module_from_spec(_gate_spec)
_gate_spec.loader.exec_module(gate)

TEST_AGENTS = ("functional-test-reviewer", "tdd-guide", "e2e-runner")
NOT_TEST_AGENTS = ("", "code-reviewer")
EVERYONE = TEST_AGENTS + NOT_TEST_AGENTS
CWD = h.fresh("hk_noderun_cwd")
SUITE = "would run a whole test suite"

# criterion 1
RUN_REFUSED = (
    "node --run test",
    "node --run=test",
    "node --run test:unit",
    "node --run test --test tests/a.test.mjs",
    "node --env-file .env --run test",
    "node --run $S",
    "node --run lint",
    "node --run typecheck",
    "node --run verify",
)
SCRIPTS = ("test", "lint", "typecheck", "verify")
# criterion 2
NOT_REFUSED = ("node --run build", "node app.mjs --run test", "node -e 1")
# criterion 3
ONLY_A_VALUE = tuple(f"node --test {option} x.test.mjs" for option in
                     ("--report-dir", "--report-directory", "--test-isolation", "--inspect-port", "--debug-port"))
ISOLATION_ALLOWED = ("node --test --test-isolation none tests/a.test.mjs",)
# criterion 4
PROJECT_ALLOWED = ("node --test tests/a.test.mjs", "cd tests && cd .. && node --test tests/a.test.mjs")
PROJECT_REFUSED = (
    "cd $DIR && cd .. && node --test tests/a.test.mjs",
    "cd - && node --test tests/a.test.mjs",
    "cd - && cd x && node --test a.test.mjs",
)
# criterion 5
PATTERN_REFUSED = (
    "node --test --test-name-pattern $p tests/a.test.mjs",
    "node --test --test-coverage-exclude x.mjs,tests/ tests/a.test.mjs",
)
PATTERN_ALLOWED = ('node --test --test-name-pattern "saves a, b$" tests/a.test.mjs',)


def decide(command, agent, cwd=CWD):
    return gate.decide({"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command},
                        "agent_type": agent})


def check(commands, agents, needle, cwd=CWD):
    """needle None = must be allowed; otherwise refused with that text in the reason ("" = any refusal)."""
    bad = []
    for command in commands:
        for agent in agents:
            reason = decide(command, agent, cwd)
            if (reason is not None) if needle is None else (reason is None or needle not in reason):
                bad.append((agent or "main", command, reason and reason[:160]))
    assert not bad, bad


def project():
    """A real project folder whose name holds a comma, spaces and a quote, with the test files the commands name."""
    cwd = h.fresh("hk_noderun_fs") / "Acme, Inc O'B"
    for name in ("tests/a.test.mjs", "x/a.test.mjs"):
        (cwd / name).parent.mkdir(parents=True, exist_ok=True)
        (cwd / name).write_text("", encoding="utf-8")
    return cwd


def test_c1_node_run_of_a_prohibited_script_is_refused_for_everyone():
    check(RUN_REFUSED, EVERYONE, "")


def test_c1_node_run_is_judged_like_npm_run():
    bad = []
    for script in SCRIPTS:
        for agent in EVERYONE:
            node = decide(f"node --run {script}", agent)
            npm = decide(f"npm run {script}", agent)
            if node is None or npm is None:
                bad.append((agent or "main", script, "node", node and node[:160], "npm", npm and npm[:160]))
    assert not bad, bad


def test_c2_other_node_commands_are_not_refused():
    check(NOT_REFUSED, EVERYONE, None)


def test_c3_an_option_that_takes_the_only_word_leaves_a_whole_suite():
    check(ONLY_A_VALUE, EVERYONE, SUITE)


def test_c3_test_isolation_with_its_value_and_a_file_is_allowed_for_each_test_agent():
    check(ISOLATION_ALLOWED, TEST_AGENTS, None)


def test_c3_the_same_command_is_refused_for_main_session_and_code_reviewer():
    check(ISOLATION_ALLOWED, NOT_TEST_AGENTS, "may be run only by")


def test_c4_a_project_folder_with_a_comma_and_a_quote_is_allowed_for_each_test_agent():
    check(PROJECT_ALLOWED, TEST_AGENTS, None, project())


def test_c4_the_same_commands_are_refused_for_main_session_and_code_reviewer():
    check(PROJECT_ALLOWED, NOT_TEST_AGENTS, "may be run only by", project())


def test_c4_an_unknown_folder_after_cd_is_refused_for_everyone():
    check(PROJECT_REFUSED, EVERYONE, "", project())


def test_c5_an_option_value_the_shell_changes_is_refused_for_everyone():
    check(PATTERN_REFUSED, EVERYONE, "")


def test_c5_a_quoted_name_pattern_is_allowed_for_each_test_agent():
    check(PATTERN_ALLOWED, TEST_AGENTS, None)


def test_c5_the_same_command_is_refused_for_main_session_and_code_reviewer():
    check(PATTERN_ALLOWED, NOT_TEST_AGENTS, "may be run only by")


# a push from a folder the gate cannot resolve
PUSH_REST = f"--no-follow-tags --recurse-submodules=no https://github.com/a/b.git {'a' * 40}:refs/heads/x"
PUSH = f"git push {PUSH_REST}"
UNRESOLVED_PUSHES = (
    f"cd $DIR && cd .. && {PUSH}",
    f"cd - && cd .. && {PUSH}",
    f"git -C $DIR -C .. push {PUSH_REST}",
    f"git -C $X/.. push {PUSH_REST}",
)
UNRESOLVED = "cannot be resolved to a git repository"


def node_folder():
    """A fresh folder, one level below another, where `a.test.mjs` exists in both: a gate that drops `$X/..` as text
    would find the file and see nothing wrong."""
    outer = h.fresh("hk_noderun_node")
    inner = outer / "work"
    inner.mkdir()
    for folder in (outer, inner):
        (folder / "a.test.mjs").write_text("", encoding="utf-8")
    return inner


def test_c6_a_push_from_an_unresolved_folder_is_refused_for_everyone():
    check(UNRESOLVED_PUSHES, EVERYONE, UNRESOLVED, h.fresh("hk_noderun_norepo"))


def test_c7_node_test_after_an_absolute_folder_and_an_unknown_one_is_refused_for_everyone():
    folder = node_folder()
    command = f'cd "{folder.as_posix()}" && cd $X && cd .. && node --test a.test.mjs'
    check((command,), EVERYONE, "", folder)


def test_c8_a_name_pattern_from_a_variable_in_one_word_is_refused_for_everyone():
    check(("node --test --test-name-pattern=$P a.test.mjs",), EVERYONE, "", node_folder())


def test_c8_a_name_pattern_with_a_comma_in_one_word_is_allowed_for_each_test_agent():
    check(("node --test --test-name-pattern=a,b a.test.mjs",), TEST_AGENTS, None, node_folder())


def test_c8_the_same_comma_command_is_refused_for_main_session_and_code_reviewer():
    check(("node --test --test-name-pattern=a,b a.test.mjs",), NOT_TEST_AGENTS, "may be run only by", node_folder())


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals()))
