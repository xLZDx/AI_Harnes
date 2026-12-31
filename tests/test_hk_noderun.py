"""HK-NODERUN: `node --run` and the option values of `node --test` in the gate harness/hooks/rules_gate.py.

Expected results come from the task's acceptance criteria. The gate's `decide` is called in process.
"""
import functools
import importlib.util
import json
import subprocess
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
                     ("--report-dir", "--report-directory", "--test-isolation", "--inspect-port", "--debug-port",
                      "--experimental-test-isolation"))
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


def decide(command, agent, cwd=CWD, tool="Bash"):
    return gate.decide({"tool_name": tool, "cwd": str(cwd), "tool_input": {"command": command},
                        "agent_type": agent})


def check(commands, agents, needle, cwd=CWD, tool="Bash"):
    """needle None = must be allowed; otherwise refused with that text in the reason ("" = any refusal)."""
    bad = []
    for command in commands:
        for agent in agents:
            reason = decide(command, agent, cwd, tool)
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


def variable_folders():
    """A fresh folder T (no repository) holding real folders named exactly like texts the shell would expand: `$DIR`
    (a git repository with `sub`), `~bob` and `$HOMEDIR`, beside an ordinary repository `plain`. `a.test.mjs` is in
    every one of them, so a gate that takes the text for the folder finds the file and sees nothing wrong."""
    t = h.fresh("hk_noderun_var")
    for name in (".", "$DIR", "$DIR/sub", "plain", "~bob", "$HOMEDIR"):
        (t / name).mkdir(exist_ok=True)
        (t / name / "a.test.mjs").write_text("", encoding="utf-8")
    for name in ("$DIR", "plain"):
        subprocess.run(["git", "init", "-q", str(t / name)], check=True, capture_output=True)
    assert subprocess.run(["git", "-C", str(t), "rev-parse", "--git-dir"], capture_output=True).returncode != 0, t
    return t


def test_c9_a_push_from_a_folder_named_like_a_variable_is_refused_for_everyone():
    t = variable_folders()
    root = t.as_posix()
    commands = (f"cd {root}/$DIR && {PUSH}", f"git -C {root}/$DIR push {PUSH_REST}",
                f"cd {root}/$DIR && cd sub && {PUSH}")
    bad = []
    for command in commands:
        for agent in EVERYONE:
            reason = decide(command, agent, t)
            if reason is None or UNRESOLVED not in reason or "$DIR" not in reason:
                bad.append((agent or "main", command, reason and reason[:240]))
    assert not bad, bad


def test_c9_control_a_push_from_an_ordinary_repository_is_resolved():
    t = variable_folders()
    command = f"cd {t.as_posix()}/plain && {PUSH}"
    bad = []
    for agent in EVERYONE:
        reason = decide(command, agent, t)
        if reason is not None and UNRESOLVED in reason:
            bad.append((agent or "main", command, reason[:240]))
    assert not bad, bad


def test_c10_node_test_after_a_folder_the_gate_cannot_read_is_refused_for_everyone():
    t = variable_folders()
    root = t.as_posix()
    check((f"cd {root}/$DIR && node --test a.test.mjs",
           f"cd {root}/$DIR && cd .. && node --test a.test.mjs",
           f"cd {root}/$DIR && cd $PWD && node --test a.test.mjs",
           "cd ~bob && node --test a.test.mjs",
           "cd $HOMEDIR && node --test a.test.mjs"), EVERYONE, SUITE, t)


def test_c11_an_absolute_folder_ends_the_unknown_state_for_each_test_agent():
    t = variable_folders()
    check((f"cd $X && cd {t.as_posix()} && node --test a.test.mjs",), TEST_AGENTS, None, t)


def test_c11_a_session_folder_named_like_a_variable_is_known_for_each_test_agent():
    real = h.fresh("hk_noderun_real") / "$real"
    (real / "sub").mkdir(parents=True)
    for folder in (real, real / "sub"):
        (folder / "a.test.mjs").write_text("", encoding="utf-8")
    check(("node --test a.test.mjs", "cd sub && node --test a.test.mjs", "cd $PWD/sub && node --test a.test.mjs"),
          TEST_AGENTS, None, real)


def test_c11_home_is_a_known_folder_for_each_test_agent():
    check(("cd $HOME && node --test a.test.mjs",), TEST_AGENTS, None, node_folder())


def test_c12_a_comma_in_the_one_word_value_beside_a_separate_value_is_allowed_for_each_test_agent():
    check(("node --test --test-name-pattern=a,b --test-name-pattern c a.test.mjs",), TEST_AGENTS, None, node_folder())


def test_c12_a_comma_in_a_separate_value_beside_a_one_word_value_is_refused_for_everyone():
    check(("node --test --test-name-pattern=a --test-name-pattern b,c a.test.mjs",), EVERYONE, "", node_folder())


# vitest and jest: a bare name is a path only when the file is in a folder the gate knows
RUNNERS = ("npx vitest run", "npx jest")
KNOWN_FOLDER = [command for run in RUNNERS for command in (f"{run} a.test.ts", f"cd sub && {run} s.test.ts")]


def runner_folder():
    """A session folder that holds `a.test.ts`; only its `sub` folder holds `s.test.ts`."""
    cwd = h.fresh("hk_noderun_runner")
    (cwd / "sub").mkdir()
    for name in ("a.test.ts", "sub/s.test.ts"):
        (cwd / name).write_text("", encoding="utf-8")
    return cwd


def test_c17_a_bare_name_after_an_unreadable_cd_is_not_a_named_file_for_everyone():
    check([f"{cd} && {run} a.test.ts" for cd in ("cd -", "cd $X", "cd $X/..", "cd - && cd ..") for run in RUNNERS], EVERYONE, SUITE,
          runner_folder())


def test_c17_control_a_bare_name_in_a_known_folder_is_allowed_for_each_test_agent():
    check(KNOWN_FOLDER, TEST_AGENTS, None, runner_folder())


def test_c17_control_the_same_commands_are_refused_for_main_session_and_code_reviewer():
    check(KNOWN_FOLDER, NOT_TEST_AGENTS, "may be run only by", runner_folder())


# a substitution inside a redirection target is part of a file name, its command is judged on its own
NAMED_WITH_SUBST_TARGET = tuple(f"node --test a.test.mjs {target}" for target in
                                ("> log_$(date +%F).txt", "2> log_$(date +%F).txt", "> log_`date +%F`.txt"))


def test_c18_a_substitution_in_a_redirection_target_keeps_a_named_run_for_each_test_agent():
    check(NAMED_WITH_SUBST_TARGET, TEST_AGENTS, None, node_folder())


def test_c18_the_same_commands_are_refused_for_main_session_and_code_reviewer():
    check(NAMED_WITH_SUBST_TARGET, NOT_TEST_AGENTS, "may be run only by", node_folder())


def test_c18_a_suite_inside_the_target_or_a_run_without_a_file_is_refused_for_everyone():
    check(("node --test a.test.mjs > log_$(npm test)",), EVERYONE, "", node_folder())
    check(("node --test > log_$(date +%F).txt",), EVERYONE, SUITE, node_folder())


# a cd / git -C target is known only when it can be read as written
@functools.lru_cache(maxsize=None)
def as_written_folders():
    """A fresh folder T (no repository) with real git repositories `x`, `plain`, `[H]` and `my git`; `a.test.mjs` is in
    T and in each of them, so a gate that guesses the folder from the text finds the file. Only read by the cases."""
    t = h.fresh("hk_noderun_written")
    for name in (".", "x", "plain", "[H]", "my git"):
        (t / name).mkdir(exist_ok=True)
        (t / name / "a.test.mjs").write_text("", encoding="utf-8")
        if name != ".":
            subprocess.run(["git", "init", "-q", str(t / name)], check=True, capture_output=True)
    assert subprocess.run(["git", "-C", str(t), "rev-parse", "--git-dir"], capture_output=True).returncode != 0, t
    return t


def not_refused_as_unresolved(command, agents, t):
    bad = []
    for agent in agents:
        reason = decide(command, agent, t)
        if reason is not None and UNRESOLVED in reason:
            bad.append((agent or "main", command, reason[:240]))
    assert not bad, bad


# T in a command stands for the fixture folder itself, {TNAME} for its name
UNREADABLE_PUSHES = {
    "subst_dollar": f"cd $(cat dir.txt) && {PUSH}",
    "subst_backtick": f"cd `cat dir.txt` && {PUSH}",
    "git_c_subst": f'git -C "$(cat dir.txt)" push {PUSH_REST}',
    "push_inside_subst_after_cd": "cd {T} && out=$(" + PUSH + ")",
    "pwd_with_operator": f"cd ${{PWD##*}}/../plain; {PUSH}",
    # a gate that puts the folder in place of `${PWD` lands on the real repository T/plain
    "pwd_with_operator_back_into_t": "cd ${PWD##*}/../{TNAME}/plain; " + PUSH,
    "home_with_default": f"cd ${{HOME:-x}}/../plain; {PUSH}",
    "two_targets": f"cd plain extra; {PUSH}",
    "bracket_glob": f"cd [H]; {PUSH}",
    "cmd_delayed_variable": f"cd !X!/../plain && {PUSH}",
    "no_target": f"cd && {PUSH}",
    "only_double_dash": f"cd -- ; {PUSH}",
    "popd": f"cd plain && popd && {PUSH}",
}
UNREADABLE_TESTS = {
    "subst_in_echo_after_cd": "cd $DIR && echo $(node --test a.test.mjs)",
    "subst_as_pattern": "node --test --test-name-pattern $(true) a.test.mjs",
    "subst_in_file_name": "node --test $(ls).test.mjs",
    "cd_star": "cd *; node --test a.test.mjs",
}
READABLE_PUSHES = {
    "plain": f"cd plain && {PUSH}",
    "quoted_space": f'cd "my git" && {PUSH}',
    "quoted_space_redirect": f'cd "my git" 2>/dev/null && {PUSH}',
    "git_c": f"git -C plain push {PUSH_REST}",
    "comment": f"cd plain # go\n{PUSH}",
    "braced_pwd": f"cd ${{PWD}}/plain && {PUSH}",
    "bare_pwd": f"cd $PWD/plain && {PUSH}",
    "cmd_slash_d": f"cd /d plain && {PUSH}",
    "set_location_path": f"Set-Location -Path plain; {PUSH}",
    "after_assignment_subst": f"X=$(date) && cd plain && {PUSH}",
}
TEST_AGENT_ALLOWED = {
    "echo_subst": "echo $(date) && node --test a.test.mjs",
    "braced_home": "cd ${HOME} && node --test a.test.mjs",
    "userprofile": "cd %USERPROFILE% && node --test a.test.mjs",
}
EVERYONE_ALLOWED = {"commit_message_subst": 'git commit -m "$(cat msg.txt)"', "ls_pwd": "ls $(pwd)"}


def _unreadable_push(command):
    t = as_written_folders()
    check((command.replace("{T}", t.as_posix()).replace("{TNAME}", t.name),), EVERYONE, UNRESOLVED, t)


for _prefix, _table, _case in (
        ("test_c13_push_refused_", UNREADABLE_PUSHES, _unreadable_push),
        ("test_c14_node_test_refused_", UNREADABLE_TESTS,
         lambda command: check((command,), EVERYONE, SUITE, as_written_folders())),
        ("test_c15_push_resolved_", READABLE_PUSHES,
         lambda command: not_refused_as_unresolved(command, EVERYONE, as_written_folders())),
        ("test_c16_allowed_for_test_agents_", TEST_AGENT_ALLOWED,
         lambda command: check((command,), TEST_AGENTS, None, as_written_folders())),
        ("test_c16_allowed_for_everyone_", EVERYONE_ALLOWED,
         lambda command: check((command,), EVERYONE, None, as_written_folders()))):
    for _name, _command in _table.items():
        globals()[_prefix + _name] = functools.partial(_case, _command)


# a pull request from a folder nobody can read: the session repository's approved ledger says nothing about it
PR = "gh pr create --title t --body b"
UNREADABLE_PRS = (f"cd $X && {PR}", f"cd ../red && popd && {PR}")


def approved_repo():
    """A repository whose own ledger allows the pull request: the approval is bound to HEAD and no sprint is open."""
    repo = h.mk_repo("hk_noderun_pr")
    (repo / ".harness").mkdir()
    approval = {"head": h.head(repo), "request_id": "r", "reply_id": "reply-1"}
    (repo / ".harness" / "ledger.json").write_text(json.dumps({"sprints": [], "approval": approval}), encoding="utf-8")
    return repo


def test_c19_a_pull_request_after_an_unreadable_cd_is_refused_for_everyone():
    check(UNREADABLE_PRS, EVERYONE, UNRESOLVED, approved_repo())


def test_c19_control_a_pull_request_without_the_cd_is_allowed():
    check((PR,), EVERYONE, None, approved_repo())


# PowerShell: the value of -ErrorAction is not a second folder
def sub_folder():
    """A session folder whose `sub` folder alone holds `a.test.mjs`."""
    cwd = h.fresh("hk_noderun_ps")
    (cwd / "sub").mkdir()
    (cwd / "sub" / "a.test.mjs").write_text("", encoding="utf-8")
    return cwd


def test_c20_set_location_with_error_action_is_allowed_for_each_test_agent():
    check(("Set-Location sub -ErrorAction Stop; node --test a.test.mjs",), TEST_AGENTS, None, sub_folder(),
          "PowerShell")


def test_c20_set_location_with_two_folders_is_refused_for_everyone():
    check(("Set-Location sub other; node --test a.test.mjs",), EVERYONE, SUITE, sub_folder(), "PowerShell")


# the mark of a substitution typed by the user is not a file name
TYPED_MARKS = tuple(command for mark in dict.fromkeys(("$_SUBST_", gate.SUBST))
                    for command in (f"node --test {mark}", f"node --test --test-name-pattern {mark} a.test.mjs"))


def test_c21_a_typed_substitution_mark_is_refused_for_everyone():
    check(TYPED_MARKS, EVERYONE, SUITE, node_folder())


# a substitution has two readings, an unreadable word or an ordinary one: either of them refuses
EITHER_READING = {
    "is lint": ("npm $(echo exec) eslint .", "np$(echo x) eslint ."),
    SUITE: ("npm $(echo exec) vitest", "pnpm $(echo exec) jest"),
    "is a verify script": ("python scripts/verify_$(echo db).py", "./verify-$(echo all).sh"),
}


def test_c22_either_reading_of_a_substitution_refuses_for_everyone():
    bad = []
    for needle, commands in EITHER_READING.items():
        for command in commands:
            try:
                check((command,), EVERYONE, needle)
            except AssertionError as error:
                bad.append(error.args[0])
    assert not bad, bad


# an option value the shell expands can hold more file names than the one the command shows
GLOB_VALUE_REFUSED = tuple(f"node --test {option} tests/* tests/a.test.mjs"
                           for option in ("--report-dir", "--test-isolation", "--inspect-port"))


def test_c23_a_glob_as_an_option_value_is_refused_for_everyone():
    check(GLOB_VALUE_REFUSED, EVERYONE, SUITE, project())


def test_c23_control_plain_and_quoted_values_are_allowed_for_each_test_agent():
    check(("node --test --test-isolation none tests/a.test.mjs",
           'node --test --test-name-pattern "foo*" tests/a.test.mjs'), TEST_AGENTS, None, project())


# popd and push-location with a word after them do not prove where the pull request is created
def two_repos():
    """An unapproved session repository `session` with an approved repository `approved` beside it."""
    parent = h.fresh("hk_noderun_two")
    for name in ("session", "approved"):
        repo = h.new_repo(parent / name)
        (repo / ".harness").mkdir()
        ledger = {"sprints": []}
        if name == "approved":
            ledger["approval"] = {"head": h.head(repo), "request_id": "r", "reply_id": "reply-1"}
        (repo / ".harness" / "ledger.json").write_text(json.dumps(ledger), encoding="utf-8")
    return parent / "session"


def test_c24_popd_or_push_location_to_the_approved_repository_is_refused_for_everyone():
    check((f"popd ../approved; {PR}", f"push-location ../approved; {PR}"), EVERYONE, "`gh pr create` is denied",
          two_repos())


def test_c24_control_cd_to_the_approved_repository_is_allowed():
    check((f"cd ../approved && {PR}",), EVERYONE, None, two_repos())


def test_c25_run_tests_of_an_unnamed_script_is_refused_for_main_session_and_code_reviewer():
    check(("python x run-tests t1",), NOT_TEST_AGENTS, "may be run only by")


# regressions of the reviews at 07afc8b: each command is refused for everyone
PR_DENIED = "`gh pr create` is denied"
REVIEW_REFUSED = {
    # name: (command, text the reason must hold, session folder, tool)
    "redirect_inside_npm": ("npm >git$(true) test", "", node_folder, "Bash"),
    "redirect_before_pull_request": (">git$(true) " + PR, PR_DENIED, two_repos, "Bash"),
    "variable_name_in_two_parts": ("cd $P${HOME}WD && node --test a.test.mjs", "", node_folder, "Bash"),
    "option_with_no_name": ("node --test --=1 --require=a.test.mjs", "", node_folder, "Bash"),
    "isolation_takes_the_next_option": ("node --test --test-isolation --require a.test.mjs", "", node_folder, "Bash"),
    "set_location_error_action_first": ("Set-Location -ErrorAction Stop ../approved; gh pr create", PR_DENIED,
                                        two_repos, "PowerShell"),
    "cd_with_a_bundled_option": ("cd -ev e ../approved; gh pr create", PR_DENIED, two_repos, "Bash"),
    "popd_with_words_before_npm": ("popd tools/teststand.py -- npm test", "", node_folder, "Bash"),
}


def _review_refused(command, needle, folder, tool):
    check((command,), EVERYONE, needle, folder(), tool)


for _name, _case in REVIEW_REFUSED.items():
    globals()["test_c26_refused_" + _name] = functools.partial(_review_refused, *_case)


def test_c26_control_named_runs_stay_allowed_for_each_test_agent():
    check(("node --test --test-isolation none a.test.mjs", "node --test a.test.mjs > log_$(date).txt"), TEST_AGENTS,
          None, node_folder())


# criterion 1: Node runs the last value of a repeated --run
def test_c1_the_last_value_of_a_repeated_node_run_is_refused_for_everyone():
    check(("node --run build --run test", "node --run=build --run=lint", "node --run build --run $S"), EVERYONE, "")


def test_c1_a_repeated_node_run_that_ends_in_an_allowed_script_stays_allowed():
    check(("node --run build --run start", "node --run build -- --run test"), EVERYONE, None)


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals()))
