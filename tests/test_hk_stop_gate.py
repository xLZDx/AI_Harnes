"""HK-STOP-1: harness/hooks/rules_gate.py reads quotes, escapes and comments as bash and PowerShell do.

Expected results come from the task's acceptance criteria. Each hiding form is also started in the real Git Bash or
pwsh with a harmless marker command in place of the refused one, which proves that the shell does run it. The gate's
`decide` is called in process. `HK_STOP_GATE=main` judges the same cases with the gate of the sprint's base commit BASE (to
show that they can fail); "main" in a name below means that base. The cases named `test_more_*` go beyond the forms the criteria list."""
import functools
import importlib.util
import os
import random
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


folders = _load("stop_folders", TESTS / "test_hk_folders_gate.py")
h = folders.h
BRANCH_GATE = folders.gate
BASH, PWSH = shutil.which("bash"), shutil.which("pwsh")
PR = "gh pr create --title t --body b"
# pinned: origin/main is this sprint itself after the merge, and the gate would be compared with itself
BASE = "4451da5b8da1aef8dea590112f4185832efc4e81"


@functools.lru_cache(maxsize=None)
def main_gate():
    """The gate of BASE beside its own _agentio.py and _pm_approval.py, in a temp folder."""
    place = h.fresh("hk_stop_main")
    for name in ("rules_gate", "_agentio", "_pm_approval"):
        done = subprocess.run(["git", "-C", str(TESTS.parent), "show", f"{BASE}:harness/hooks/{name}.py"],
                              capture_output=True)
        assert done.returncode == 0, (f"the base commit {BASE} cannot be read, so nothing can be compared: "
                                      + done.stderr.decode("utf-8", "replace").strip())
        (place / f"{name}.py").write_bytes(done.stdout)
    # the two helpers are the branch's own unless main's differ
    for name in ("_agentio", "_pm_approval"):
        branch = (TESTS.parent / "harness" / "hooks" / f"{name}.py").read_bytes()
        assert (place / f"{name}.py").read_bytes().replace(b"\r\n", b"\n") == branch.replace(b"\r\n", b"\n"), name
    return _load("stop_main_rules_gate", place / "rules_gate.py")


def judged():
    return main_gate() if os.environ.get("HK_STOP_GATE") == "main" else BRANCH_GATE


@functools.lru_cache(maxsize=None)
def repo(approved):
    return folders.repository(h.fresh(f"hk_stop_{int(approved)}") / "repo", approved)


def decide(command, shell, approved=False, gate=None):
    data = {"tool_name": "PowerShell" if shell == "powershell" else "Bash", "cwd": str(repo(approved)),
            "tool_input": {"command": command}}
    if shell == "codex":
        data["turn_id"] = "turn-1"
    return (gate or judged()).decide(data)


def runs_marker(forms, shell):
    """For each form, whether the real shell runs the command put at {C}."""
    place = h.fresh(f"hk_stop_real_{shell}")

    def one(item):
        number, form = item
        text = form.replace("{C}", f"echo RAN >m{number}")
        if shell == "powershell":
            (place / f"s{number}.ps1").write_text(text, encoding="utf-8-sig", newline="")
            argv = [PWSH, "-NoProfile", "-NonInteractive", "-File", str(place / f"s{number}.ps1")]
        else:
            argv = [BASH, "--noprofile", "--norc", "-c", text]
        subprocess.run(argv, cwd=place, capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
        return (place / f"m{number}").exists()

    with ThreadPoolExecutor(8) as pool:
        return list(pool.map(one, enumerate(forms)))


def hidden_is_refused(forms, shell, commands=("npm test",), prove=True):
    ran = runs_marker(forms, shell) if prove else [True] * len(forms)  # the same forms are proven by the sibling case
    assert all(ran), ("the real shell does not run the command", [f for f, r in zip(forms, ran) if not r])
    bad = []
    for command in commands:
        for gate_shell in (shell, "codex"):
            alone = decide(command, gate_shell)
            assert alone, ("control: the command alone is refused", command, gate_shell)
            needle = "whole test suite" if command == "npm test" else "gh pr create"
            for form in forms:
                reason = decide(form.replace("{C}", command), gate_shell)
                if not (reason and needle in reason):
                    bad.append((gate_shell, form.replace("{C}", command)))
    assert not bad, f"{len(bad)} not refused: {bad}"


# ---- criterion 1: bash ------------------------------------------------------------------------------------------------

BASH_FORMS = (
    'echo \\" & {C}',
    "echo \\' & {C}",
    "echo \\\" ; {C}",
    "echo $'a\\'b\\'' \\' ; {C}",
    "echo $'\\'' ; {C}",
    "echo a # it's a comment\n{C}",
    "# don't\n{C}",
    'echo "\\" <<E"\n{C}',
    'echo "one\ntwo <<E"\n{C}',
    'echo \\" \\\n&& {C}',
    'echo a\\\nb \\" ; {C}',
)


def test_c1_bash_the_command_behind_a_quote_that_is_only_text_is_refused():
    hidden_is_refused(BASH_FORMS, "bash")


def test_c1_bash_an_unapproved_pull_request_behind_such_a_quote_is_refused():
    hidden_is_refused(BASH_FORMS, "bash", (PR,), prove=False)


# ---- criterion 2: PowerShell ------------------------------------------------------------------------------------------

PS_FORMS = (
    'echo `" ; {C}',
    "echo `' ; {C}",
    "$a = @'\nit's a lone \" quote\n'@\n{C}",
    "$a = @'\nit's\n'@ ; {C}",
    '$a = @"\na " lone quote\n"@\n{C}',
    '$a = @"\nit\'s\n"@ ; {C}',
    "echo a # it's\n{C}",
    "# don't\n{C}",
    "<# it's #>\n{C}",
    "<#\nit's\n#> {C}",
    'echo "C:\\dir\\" ; {C}',
    'echo \\" ; {C}"\n{C}',
    "echo \u2018a\"b\u2019 ; {C}",
    "echo \u201cit's\u201d ; {C}",
    'echo `"a `\n b ; {C}',
    'echo a `\n `" ; {C}',
)


def test_c2_powershell_the_command_behind_a_quote_that_is_only_text_is_refused():
    hidden_is_refused(PS_FORMS, "powershell")


def test_c2_powershell_an_unapproved_pull_request_behind_such_a_quote_is_refused():
    hidden_is_refused(PS_FORMS, "powershell", (PR,), prove=False)


# ---- criterion 3: only more refusals than main ------------------------------------------------------------------------

PIECES = ('"', "'", '\\"', "\\'", '`"', "`'", "$'", "@'\n", "\n'@", '@"\n', '\n"@', "<<E\n", "\nE\n", "<<'E'\n", " # ",
          "<# ", " #>", "\n", " ; ", " & ", " | ", " && ", "$(", ")", "`", "\\", "\\\n", " ", "echo ", "x", "\u201d",
          "\u2019", "bash -c ", "npm test", "npx vitest run", "eslint .", "npm run verify", "git commit -m ",
          "gh pr create ", "git push", " origin main", "npm run lint", "npm run typecheck", "npx tsc --noEmit", "mypy .")

# what a refusal of each family says
FAMILIES = {"suite": "whole test suite", "lint": "is lint,", "typecheck": "is typecheck,", "push": "`git push` is denied",
            "pr": "`gh pr create` is denied"}


def test_c3_everything_main_refuses_is_still_refused():
    rng = random.Random(20270102)
    old, new = main_gate(), judged()
    for gate in (old, new):  # control with the real ledger check: an unapproved push and pull request are refused
        for command, family in (("git push origin main", "push"), (PR, "pr")):
            assert FAMILIES[family] in (decide(command, "bash", gate=gate) or ""), (family, gate.__name__)
    forced = ("npm test", " ; npm test", "\nnpm test", "eslint .", " ; gh pr create ", "\ngit push", " ; npm run typecheck",
              "\nnpx tsc --noEmit")
    commands = []
    for _ in range(1500):
        parts = [rng.choice(PIECES) for _ in range(rng.randint(2, 9))]
        parts.insert(rng.randrange(len(parts) + 1), rng.choice(forced))
        commands.append("".join(parts))
    refused, lost, seen = 0, [], dict.fromkeys(FAMILIES, 0)
    # the ledger check costs several git calls for each push; here every push and pull request counts as unapproved
    real = [(gate, gate.push_problems) for gate in {old, new}]
    for gate, _ in real:
        gate.push_problems = lambda *_args: ["no approval (stub)"]
    try:
        for command in commands:
            for shell in ("bash", "powershell", "codex"):
                reason = decide(command, shell, gate=old)
                if reason:
                    refused += 1
                    for family, text in FAMILIES.items():
                        seen[family] += text in reason
                    if not decide(command, shell, gate=new):
                        lost.append((shell, command))
    finally:
        for gate, problems in real:
            gate.push_problems = problems
    print(f"  base refuses {refused} of {3 * len(commands)}: {seen}")
    assert refused > 1000 and min(seen.values()) > 50, (refused, seen)  # the set is not vacuous in any family
    assert not lost, (len(lost), lost[:5])


# ---- criterion 4: ordinary commands stay allowed ----------------------------------------------------------------------

def allowed(commands, shells):
    bad = [(s, c, r[:200]) for c in commands for s in shells for r in [decide(c, s, approved=True)] if r]
    assert not bad, (len(bad), bad)


def test_c4_bash_messages_and_here_documents_stay_allowed():
    allowed((
        'git commit -m "say \\"npm test\\" is banned"',
        'git commit -m "it\'s \\"quoted\\", then npm run lint"',
        "git commit -m 'eslint and \"vitest\" are banned'",
        'gh pr create --title "drop \\"npm test\\"" --body "no verify"',
        "git commit -m \"$(cat <<'EOF'\nDon't run:\nnpm test\nvitest \"x\nEOF\n)\"",
        "echo ok # don't run npm test",
    ), ("bash", "codex"))
    allowed((
        "git commit -F - <<'EOF'\nDo not run:\nnpm test\nEOF",
        "cat > notes.md <<EOF\nit's\nnpm run lint\nEOF",
    ), ("bash",))


def test_c4_powershell_messages_comments_and_windows_paths_stay_allowed():
    allowed((
        'git commit -m "say `"no`" to npm test"',
        "git commit -m 'it''s about npm test'",
        "echo ok # don't run npm test",
        "echo ok <# it's\nnpm test #>",
        'ls "C:\\Program Files\\x\\" ; ls',
    ), ("powershell",))


def test_c4_named_test_scripts_and_windows_paths_stay_allowed():
    allowed((
        "python -I tests\\test_a.py",
        "python -I tests\\test_a.py > D:\\\\tmp\\\\out.log",
        'python -I tests\\test_a.py > "D:\\\\tmp\\\\out.log" 2>&1',
        "python -I tests\\test_a.py 2>&1 >D:\\\\tmp\\\\out.log",
        'ls "D:\\\\tmp\\\\x" && ls D:\\tmp',
    ), ("bash", "powershell", "codex"))


def test_c4_codex_a_bash_here_document_stays_allowed():
    allowed(("git commit -F - <<'EOF'\nDo not run:\nnpm test\nEOF",
             "cat > notes.md <<EOF\nit's\nnpm run lint\nEOF"), ("codex",))


# ---- criterion 5: time ------------------------------------------------------------------------------------------------

def seconds(gate, command, shell):
    """Processor time of this process, the best of two: other work on the machine does not count."""
    took = []
    for _ in range(2):
        start = time.process_time()
        decide(command, shell, gate=gate)
        took.append(time.process_time() - start)
    return min(took)


def test_c5_one_long_text_is_judged_in_under_two_seconds():
    command = 'git commit -m "' + "a b " * 50000 + '"'
    for shell in ("bash", "powershell", "codex"):
        took = seconds(judged(), command, shell)
        assert took < 2.0, (shell, took)


def adds_little(commands, shells):
    """The new version adds under 2 s of processor time to main's own."""
    bad = []
    for name, command in commands:
        for shell in shells:
            old = seconds(main_gate(), command, shell)
            new = seconds(judged(), command, shell)
            print(f"  {name} {shell}: main {old:.2f} s, new {new:.2f} s, added {new - old:.2f} s")
            if new - old >= 2.0:
                bad.append((name, shell, "main", round(old, 2), "new", round(new, 2)))
    assert not bad, bad


def test_c5_many_quotes_add_little_time():
    adds_little((("double", '"' * 100000), ("single", "'" * 100000), ("escaped", '\\"' * 100000)),
                ("bash", "powershell", "codex"))


def test_c5_many_short_lines_add_little_time():
    adds_little((("a", "a\n" * 100000),), ("bash",))


# ---- after review: here-documents and a failure inside the new reading ------------------------------------------------

def message(body, tag="'EOF'", command="git commit -m"):
    return f'{command} "$(cat <<{tag}\n{body}\nEOF\n)"'


def test_review_codex_a_message_from_a_quoted_here_document_stays_allowed():
    body = 'Don\'t drop rows (the operator\'s rule). Before, "x; npm test; y" passed.'
    allowed((message(body), message(body, command="gh pr create --title t --body")), ("bash", "codex"))


def test_review_a_message_line_that_starts_with_a_forbidden_command_stays_allowed():
    body = "Summary:\nnpm test\nnpm run lint\nvitest is (not) run\neslint . isn't either"
    allowed((message(body), message(body, command="gh pr create --title t --body")), ("bash", "codex"))
    # a quoted delimiter: a substitution in the body is text, the real shell does not run it
    quoted = message("don't $({C}) or `{C}`", command="echo -m")
    assert runs_marker((quoted,), "bash") == [False]
    allowed((quoted.replace("{C}", "npm test"),), ("bash", "codex"))


def test_review_a_substitution_in_an_unquoted_here_document_is_refused():
    hidden_is_refused(("cat <<EOF\n$({C})\nEOF", "cat <<EOF\nit's `{C}`\nEOF",
                       message("don't $({C})", "EOF", "echo -m"), message("it's (`{C}`)", "EOF", "echo -m")), "bash")


def test_review_several_here_documents_tabs_and_one_inside_a_substitution():
    hidden_is_refused((
        'cat <<A <<B\nit\'s\nA\n"\nB\n{C}',
        'cat <<A <<\'B\'\nit\'s\nA\n)\nB\necho \\" ; {C}',
        "cat <<A; cat <<B\nit's\nA\n\"\nB\necho \\\" ; {C}",
        'cat <<-EOF\n\tit\'s "\n\tEOF\necho \\" ; {C}',
        'cat <<-A <<-B\n\t\'\n\tA\n\t"\n\t\tB\n{C}',
        'x=$(cat <<EOF\nit\'s (\nEOF\n); echo \\" ; {C}',
        'x="$(cat <<\'EOF\'\n) it\'s "\nEOF\n)"; echo \\" ; {C}',
        'x=$(cat <<-A <<\'B\'\n\t)\n\tA\n\'\nB\n)\necho \\" ; {C}',
    ), "bash")
    allowed(("cat <<A <<B\nnpm test\nA\nnpm run lint\nB", "cat <<-EOF\n\tnpm test\n\tEOF"), ("bash", "codex"))


def test_review_an_exception_inside_the_new_reading_refuses_and_leaves_no_state():
    gate = judged()
    harmless, forbidden = 'echo "hello"', 'echo "hello"; npm test'
    assert decide(harmless, "bash", True) is None and decide(harmless, "codex", True) is None  # control

    def boom(*_args):
        raise RuntimeError("injected")

    real, answers = gate.shell_text, []
    gate.shell_text = boom
    try:
        for shell in ("bash", "powershell", "codex"):
            for command in (harmless, forbidden):
                try:
                    answers.append((shell, command, decide(command, shell, True)))
                except Exception as error:  # noqa: BLE001 - the hook's main() turns this into "allowed"
                    answers.append((shell, command, f"RAISED {type(error).__name__}"))
    finally:
        gate.shell_text = real
    bad = [(s, c, r and r[:80]) for s, c, r in answers
           if not r or r.startswith("RAISED") or (c == forbidden and "whole test suite" not in r)]
    assert not bad, bad
    for shell in ("bash", "powershell", "codex"):
        assert decide(harmless, shell, True) is None, shell
        assert "whole test suite" in (decide(forbidden, shell, True) or ""), shell


# ---- beyond the listed forms: the real shell runs a second command the gate does not see ------------------------------

def test_more_bash_a_hash_after_an_escaped_character_or_a_substitution_is_no_comment():
    hidden_is_refused(('echo a\\ #\\" ; {C}', 'echo a\\;#\\" ; {C}', 'echo $(echo a)#\\" ; {C}'), "bash")


def test_more_bash_a_dollar_pair_before_a_quote_and_a_parenthesis_quoted_in_a_substitution():
    hidden_is_refused(("echo $$'\\' \\\" ; {C}", "echo $(echo ')') \\\" ; {C}"), "bash")


def test_more_bash_where_a_here_document_ends():
    hidden_is_refused(('cat <<EOF\nEOF \n"\nEOF\n{C}', 'cat <<EOF\n EOF\n"\nEOF\n{C}', 'cat <<E"O"F\nx\nEOF\n{C}'), "bash")


def test_more_bash_a_shift_in_arithmetic_is_no_here_document():
    hidden_is_refused(("((a=1<<b))\n{C}", "echo $((1<<b))\n{C}"), "bash")


def test_more_powershell_a_comment_that_starts_after_other_characters():
    hidden_is_refused(("$x =#'\n{C}", "echo 1,#'\n{C}", "echo a\xa0#'\n{C}", "echo a\x0c#'\n{C}", "echo ''#'\n{C}",
                       "echo a <##>#'\n{C}", "$a = @'\n'@#'\n{C}"), "powershell")


def test_more_powershell_a_hash_after_an_escaped_character_is_no_comment():
    hidden_is_refused(('echo a` #`" ; {C}', 'echo a`;#`" ; {C}'), "powershell")


def test_more_powershell_a_lone_carriage_return_ends_a_comment():
    hidden_is_refused(("echo a #x\r{C}",), "powershell")


def test_more_powershell_stop_parsing_a_braced_name_and_a_quoted_parenthesis():
    hidden_is_refused(("echo --% '\n{C}", 'echo --% "\n{C}', "${a'b} = 1; {C}", "echo $(')') `\" ; {C}"), "powershell")


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals(), workers=8))
