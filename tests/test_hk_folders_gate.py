"""HK-FOLDERS-1: `cd "$(git rev-parse --show-toplevel)"` and quoted folders with [ ], { } or !x! in the gate
harness/hooks/rules_gate.py.

Expected results come from the task's acceptance criteria. The fixtures are those of tests/test_hk_tails_gate.py,
tests/test_hk_push_remote.py and tests/test_hk_noderun.py; the gate's `decide` is called in process."""
import contextlib
import functools
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, TESTS / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


tails = _load("folders_tails", "test_hk_tails_gate.py")
push, node = tails.push, tails.node
h, gate, agentio, s46 = tails.h, tails.gate, tails.agentio, tails.s46

AGENT = "tdd-guide"
SUITE = "would run a whole test suite"
ONLY = "may be run only by"
TOP = 'cd "$(git rev-parse --show-toplevel)"'
NAMED = "npx vitest run a.test.ts"  # a bare name is a test file only in a folder the gate knows and that holds it
NODE = "node --test a.test.mjs"
PR = "gh pr create --title t --body b"
SHELLS = ("bash", "powershell", "codex")

# The product's time limits, read before this file raises them: a case that is not about time must not fail because the
# machine is loaded. The cases about time run inside `real_limits`.
REAL_LIMITS = {(gate, "TOP_TIMEOUT_S"): gate.TOP_TIMEOUT_S, (gate, "PUSH_BUDGET_S"): gate.PUSH_BUDGET_S,
               (agentio, "GIT_TIMEOUT_S"): agentio.GIT_TIMEOUT_S}
for (_module, _name) in REAL_LIMITS:
    setattr(_module, _name, 600.0)

# Most of the time of a decision is its git processes. Outside `real_limits`, an identical git call of this process gets
# the answer git gave before: every decision is still made by the gate, and no case changes a repository between two
# decisions (the ledgers and test files it does change are read from disk each time).
_real_run_git, _answers, _reuse = agentio.run_git, {}, [True]


def _run_git_once(args, cwd=None, timeout=None):
    if not _reuse[-1]:
        return _real_run_git(args, cwd=cwd, timeout=timeout)
    key = (tuple(args), str(cwd), tuple(sorted((k, v) for k, v in os.environ.items() if k.startswith("GIT_"))))
    done = _answers.get(key)
    if done is None:
        done = _real_run_git(args, cwd=cwd, timeout=timeout)
        if done.returncode not in (124, 127):  # a late or unstarted git is asked again
            _answers[key] = done
    return done


agentio.run_git = _run_git_once


@contextlib.contextmanager
def real_limits():
    """The product's own time limits and a real git process for every call."""
    raised = {(module, name): getattr(module, name) for module, name in REAL_LIMITS}
    for (module, name), value in REAL_LIMITS.items():
        setattr(module, name, value)
    _reuse.append(False)
    try:
        yield
    finally:
        _reuse.pop()
        for (module, name), value in raised.items():
            setattr(module, name, value)


def real_git(case):
    """A real git process for every call, with the raised time limits."""
    @functools.wraps(case)
    def run():
        _reuse.append(False)
        try:
            case()
        finally:
            _reuse.pop()
    return run


def about_time(case):
    @functools.wraps(case)
    def run():
        with real_limits():
            case()
    return run


def payload(command, cwd, agent=AGENT, shell="bash"):
    data = {"tool_name": "PowerShell" if shell == "powershell" else "Bash", "cwd": str(cwd), "agent_type": agent,
            "tool_input": {"command": command}}
    if shell == "codex":
        data["turn_id"] = "turn-1"  # Codex on Windows runs PowerShell under the tool name Bash
    return data


def decide(command, cwd, agent=AGENT, shell="bash"):
    return gate.decide(payload(command, cwd, agent, shell))


def allowed(commands, cwd, agent=AGENT, shells=("bash",)):
    bad = [(s, c, r) for c in commands for s in shells for r in [decide(c, cwd, agent, s)] if r is not None]
    assert not bad, bad


def refused(commands, cwd, needle="", agent=AGENT, shells=("bash",)):
    bad = [(s, c, r) for c in commands for s in shells for r in [decide(c, cwd, agent, s)]
           if r is None or needle not in r]
    assert not bad, bad


def approve(repo, approved):
    (repo / ".harness").mkdir(exist_ok=True)
    approval = {"head": h.head(repo) if approved else "0" * 40, "request_id": "r", "reply_id": "reply-1"}
    (repo / ".harness" / "ledger.json").write_text(json.dumps({"sprints": [], "approval": approval}), encoding="utf-8")


def repository(path, approved, tests=True):
    path.mkdir(parents=True, exist_ok=True)
    h.new_repo(path)
    approve(path, approved)
    if tests:
        for name in ("a.test.ts", "a.test.mjs"):
            (path / name).write_text("", encoding="utf-8")
    return path


def refused_for_the_approval(command, cwd, shell="bash"):
    """The pull request was judged for a readable folder whose ledger holds no approval of its HEAD."""
    reason = decide(command, cwd, AGENT, shell)
    assert reason and "Missing: " in reason and "approval is bound to 000000000000" in reason, (shell, command, reason)


def unreadable_pr(commands, cwd, shells=("bash",)):
    bad = []
    for command in commands:
        for shell in shells:
            reason = decide(command, cwd, AGENT, shell)
            if not (reason and (tails.FOLDER in reason or "cannot be resolved to a git repository" in reason)):
                bad.append((shell, command, reason and reason[-300:]))
    assert not bad, bad


# ---- the top folder of the session repository ------------------------------------------------------------------------

SEPARATORS = (" && ", "; ", "\n", "\r\n", " ;", "&&")
BASH_SEPARATORS = tuple(s for s in SEPARATORS if "\r" not in s)  # bash does not follow a top cd ended by CR LF


@functools.lru_cache(maxsize=None)
def top(approved):
    """A repository whose test files stand in its top folder only, with the session folder `sub` below it."""
    repo = repository(h.fresh("hk_folders_top") / "repo", approved)
    (repo / "sub").mkdir()
    return repo, repo / "sub"


def test_top_control_without_the_cd_the_file_is_not_in_the_session_folder():
    _repo, sub = top(True)
    refused((NAMED,), sub, SUITE)


def test_top_a_named_test_by_a_test_agent_is_allowed_after_each_separator():
    _repo, sub = top(True)
    allowed([TOP + sep + NAMED for sep in BASH_SEPARATORS], sub)
    allowed([TOP + sep + NAMED for sep in SEPARATORS], sub, shells=("powershell", "codex"))
    allowed((f"{TOP} && {NODE}", f"  {TOP} && {NAMED}"), sub)


def test_top_the_same_named_test_is_refused_for_the_main_session_and_a_reviewer():
    _repo, sub = top(True)
    for agent in ("", "code-reviewer"):
        refused([TOP + sep + NAMED for sep in SEPARATORS[:3]], sub, ONLY, agent)


def test_top_a_whole_suite_is_refused_for_everyone():
    _repo, sub = top(True)
    for agent in ("", AGENT, "code-reviewer"):
        refused([TOP + sep + suite for sep in SEPARATORS[:3] for suite in ("npm test", "npx vitest run", "node --test",
                                                                            "pytest")], sub, "", agent, SHELLS)


def test_top_a_pull_request_is_judged_for_that_repository():
    _repo, sub = top(True)
    allowed([TOP + sep + PR for sep in BASH_SEPARATORS], sub)
    allowed([TOP + sep + PR for sep in SEPARATORS], sub, shells=("powershell", "codex"))
    _repo, sub = top(False)
    for sep in SEPARATORS[:3]:
        refused_for_the_approval(TOP + sep + PR, sub)


def test_top_of_a_repository_whose_name_holds_a_bracket():
    repo = repository(h.fresh("hk_folders_topb") / "a[id]", True)
    (repo / "sub").mkdir()
    allowed((f"{TOP} && {NAMED}", f"{TOP} && {PR}"), repo / "sub")


def test_top_every_other_form_stays_unreadable():
    """The session folder is the approved top folder with the test file: any guess at the folder would allow."""
    repo, _sub = top(True)
    sub = "$(git rev-parse --show-toplevel)"
    prefixes = (
        f"echo a && {TOP} && ", f"true; {TOP}; ", f"true\n{TOP}\n",
        'cd "$(pwd)" && ', 'cd "$(git rev-parse --show-superproject-working-tree)" && ',
        'cd "$(git rev-parse --show-toplevel --quiet)" && ', 'cd "$(git rev-parse --quiet --show-toplevel)" && ',
        'cd "$(git -C . rev-parse --show-toplevel)" && ', f'cd "{sub}/." && ', f'cd -P "{sub}" && ',
        f"cd {sub} && ", "cd `git rev-parse --show-toplevel` && ", 'cd "`git rev-parse --show-toplevel`" && ',
        f"cd '{sub}' && ", f"{TOP} extra && ", f"{TOP} || ", f"{TOP} | ", f"{TOP} & ",
    )
    refused([p + NAMED for p in prefixes], repo, SUITE)
    unreadable_pr([p + PR for p in prefixes], repo)


def test_top_a_pull_request_after_popd_is_refused():
    repo, sub = top(True)
    unreadable_pr((f"{TOP} && popd && {PR}", f"{TOP}; popd; {PR}", f"popd && {TOP} && {PR}"), sub)


def test_top_a_session_folder_outside_a_repository_is_refused():
    outside = h.fresh("hk_folders_norepo")
    for name in ("a.test.ts", "a.test.mjs"):
        (outside / name).write_text("", encoding="utf-8")
    assert subprocess.run(["git", "-C", str(outside), "rev-parse", "--git-dir"], capture_output=True).returncode != 0
    allowed((NAMED,), outside)  # control: the file is there
    refused((f"{TOP} && {NAMED}", f"{TOP}; {NAMED}"), outside, SUITE)
    unreadable_pr((f"{TOP} && {PR}",), outside)


def test_top_a_failed_or_late_git_call_is_refused():
    repo, _sub = top(True)
    answers = {"code 128": (128, ""), "timed out": (124, ""), "no git": (127, ""),
               "failed with a good path": (1, str(repo) + "\n"), "empty": (0, ""),
               "a folder that does not exist": (0, str(repo / "gone") + "\n")}
    bad = []
    for label, (code, text) in answers.items():
        for command in (f"{TOP} && {NAMED}", f"{TOP} && {PR}"):
            hit = []

            def run_git(real, args, cwd, timeout):
                if list(args) == ["rev-parse", "--show-toplevel"] and not hit:  # the first call only
                    hit.append(timeout)
                    return subprocess.CompletedProcess(["git", *args], code, text, "simulated")
                return real(args, cwd=cwd, timeout=timeout)

            with tails.patched_git(run_git):
                reason = decide(command, repo)
            if not (hit and reason and (SUITE in reason or "cannot be resolved" in reason)):
                bad.append((label, command, bool(hit), reason and reason[-250:]))
    assert not bad, bad
    allowed((f"{TOP} && {NAMED}", f"{TOP} && {PR}"), repo)  # the next decision is not affected


# ---- a wholly quoted folder that exists ------------------------------------------------------------------------------

LITERAL = ("a[id]", "b{x}", "c!x!")
DECOY = {"a[id]": "ai", "b{x}": "b{x", "c!x!": "c"}  # what a pattern or a cut reading of the name would reach


@functools.lru_cache(maxsize=None)
def folders():
    """One root with the repositories of LITERAL, approved under `good` and not under `bad`, each beside its decoy that
    says the opposite. `session` is a repository without test files, approved or not."""
    root = h.fresh("hk_folders")
    for kind, approved in (("good", True), ("bad", False)):
        for name in LITERAL:
            repository(root / kind / name, approved)
            repository(root / kind / DECOY[name], not approved, tests=False)
    repository(root / "yes", True, tests=False)
    repository(root / "no", False, tests=False)
    return root


def at(kind, name):
    return (folders() / kind / name).as_posix()


def forms(path):
    return (f'cd "{path}" && ', f"cd '{path}' && ", f'cd "{path}"; ', f'cd "{path}"\n', f'pushd "{path}" && ')


def unread_git_c(commands, cwd):
    bad = []
    for command in commands:
        reason = decide(command, cwd)
        if not (reason and (tails.FOLDER in reason or "cannot be resolved to a git repository" in reason)):
            bad.append((command, reason and reason[-250:]))
    assert not bad, bad


def test_quoted_a_named_test_by_a_test_agent_is_allowed():
    for name in LITERAL:
        allowed([p + run for p in forms(at("good", name)) for run in (NAMED, NODE)], folders() / "no")


def test_quoted_the_same_named_test_is_refused_for_the_main_session_and_a_reviewer():
    for name in LITERAL:
        for agent in ("", "code-reviewer"):
            refused([p + NAMED for p in forms(at("good", name))[:2]], folders() / "no", ONLY, agent)


def test_quoted_a_whole_suite_there_stays_refused():
    for name in LITERAL:
        refused([f'cd "{at("good", name)}" && {suite}' for suite in ("npm test", "npx vitest run", "node --test")],
                folders() / "yes", SUITE)


def test_quoted_a_pull_request_is_judged_for_the_named_folder_not_the_session_or_a_decoy():
    root = folders()
    for name in LITERAL:
        allowed([p + PR for p in forms(at("good", name))], root / "no")
        for prefix in forms(at("bad", name)):
            refused_for_the_approval(prefix + PR, root / "yes")


def test_quoted_braces_and_delayed_marks_are_literal_for_powershell_and_codex_too():
    root = folders()
    for name in ("b{x}", "c!x!"):
        allowed((f'cd "{at("good", name)}"; {PR}', f'cd "{at("good", name)}"; {NAMED}'), root / "no", shells=SHELLS)
        allowed((f"Set-Location '{at('good', name)}'; {PR}",), root / "no", shells=("powershell", "codex"))
        unreadable_pr((f"Set-Location '{at('good', name)}'; {PR}",), root / "no")  # bash has no such command
        for shell in SHELLS:
            refused_for_the_approval(f'cd "{at("bad", name)}"; {PR}', root / "yes", shell)


def test_quoted_a_bracket_cd_target_stays_refused_for_powershell_and_codex_on_windows():
    root = folders()
    assert os.name == "nt" and agentio.shell_kind(payload(PR, root, shell="codex")) == "powershell"
    path = at("good", "a[id]")
    prefixes = (f'cd "{path}"; ', f"cd '{path}' && ", f'Set-Location "{path}"; ', f"sl '{path}'; ",
                f'pushd "{path}"; ', f'Set-Location -Path "{path}"; ')
    unreadable_pr([p + PR for p in prefixes], root / "yes", ("powershell", "codex"))
    refused([p + NAMED for p in prefixes], root / "yes", SUITE, shells=("powershell", "codex"))


UNAPPROVED_PUSH = "approval head does not equal the outgoing source commit"
DECOY_OF_PUSH = {"p[id]": "pi", "a[id]": "ai", "p{x}": "p{x", "c!x!": "c"}


@functools.lru_cache(maxsize=None)
def pushable(name):
    """The push fixture of tests/test_hk_push_remote.py with its repository moved into a folder with that name, beside
    a decoy repository with its own ledger."""
    fx = s46.Fx("folders_push")
    parent = h.fresh("hk_folders_pushdir")
    moved = parent / name
    fx.repo.rename(moved)
    fx.repo = moved
    fx.registry([{"projectId": "proj", "repoRoots": [str(moved)]}])
    repository(parent / DECOY_OF_PUSH[name], False, tests=False)
    return fx


@contextlib.contextmanager
def head_approval(fx, approved):
    """The ledger of the named folder says `approved`, the ledger of its decoy says the opposite."""
    decoy = fx.repo.parent / DECOY_OF_PUSH[fx.repo.name]
    fx.ledger["approval"]["head"] = fx.sha if approved else "0" * 40
    fx.save()
    approve(decoy, not approved)
    try:
        yield
    finally:
        fx.ledger["approval"]["head"] = fx.sha
        fx.save()


def push_decide(fx, command, shell="bash", cwd=None):
    state = {"HARNESS_PM_BRIDGE_ROOT": str(fx.pm), "HARNESS_HOOK_STATE": str(fx.pm / "hookstate"),
             "HARNESS_PM_BRIDGE_MESSAGES": str(fx.pm / "state" / "messages.jsonl")}
    before = {key: os.environ.get(key) for key in state}
    os.environ.update(state)
    try:
        return decide(command, cwd or folders() / "no", AGENT, shell)
    finally:
        for key, value in before.items():
            os.environ.pop(key, None) if value is None else os.environ.update({key: value})


def test_quoted_git_c_push_is_judged_for_the_named_folder():
    for name in DECOY_OF_PUSH:
        fx = pushable(name)
        path, rest = fx.repo.as_posix(), fx.good()[4:]
        commands = [(f'git -C "{path}" {rest}', s) for s in SHELLS]
        commands += [(f'git -C "{fx.repo}" {rest}', "powershell"), (f"git -C '{path}' {rest}", "bash")]
        with head_approval(fx, True):  # the session folder `no` holds no approval
            for command, shell in commands:
                reason = push_decide(fx, command, shell)
                assert reason is None, (name, shell, command, reason)
        with head_approval(fx, False):  # the session folder `yes` does
            for command, shell in commands:
                reason = push_decide(fx, command, shell, folders() / "yes")
                assert reason and UNAPPROVED_PUSH in reason, (name, shell, command, reason)


def test_quoted_a_push_after_cd_is_read_and_refused_only_as_a_compound_command():
    """A push after cd is a compound command, which the gate never accepts, whatever the folder."""
    for name in ("p[id]", "p{x}"):
        fx = pushable(name)
        with head_approval(fx, True):
            reason = push_decide(fx, f'cd "{fx.repo.as_posix()}" && {fx.good()}')
        assert reason and "compound push" in reason, (name, reason)
        assert "cannot be resolved" not in reason and tails.FOLDER not in reason, (name, reason)


def test_quoted_a_closing_brace_at_the_end_of_a_target_inside_parentheses():
    root = folders()
    good, bad = at("good", "b{x}"), at("bad", "b{x}")
    for shape in ('(cd "{p}" && {c})', '( cd "{p}"; {c} )', "(cd '{p}' && {c})", '{{ cd "{p}"; {c}; }}',
                  '(cd "{p}"\n{c}\n)'):
        allowed((shape.format(p=good, c=NAMED), shape.format(p=good, c=PR)), root / "no")
        refused_for_the_approval(shape.format(p=bad, c=PR), root / "yes")


def test_quoted_a_folder_that_does_not_exist_is_refused():
    root = folders()
    for name in ("z[id]", "z{x}", "z!x!"):
        path = (root / "good" / name).as_posix()
        refused((f'cd "{path}" && {NAMED}',), root / "good" / "a[id]", SUITE)
        unreadable_pr((f'cd "{path}" && {PR}',), root / "yes")
        unread_git_c((f'git -C "{path}" push',), root / "yes")


def test_quoted_an_unquoted_or_partly_quoted_word_is_refused():
    root = folders()
    base = (root / "good").as_posix()
    words = []
    for name in LITERAL:
        words += [f"{base}/{name}", f'{base}/"{name}"', f'"{base}"/{name}', f'"{base}/"{name}',
                  f'"{base}/{name[0]}"{name[1:]}', f"'{base}/'{name}"]
    refused([f"cd {w} && {NAMED}" for w in words], root / "good" / "a[id]", SUITE)
    unreadable_pr([f"cd {w} && {PR}" for w in words], root / "yes")
    unread_git_c([f"git -C {w} push" for w in words], root / "yes")


def test_quoted_a_command_nested_in_another_shell_or_a_substitution_is_refused():
    root = folders()
    for name in LITERAL:
        path = at("good", name)

        def nested(c):
            return (f"bash -c 'cd \"{path}\" && {c}'", f"bash -c \"cd '{path}' && {c}\"",
                    f"sh -c 'cd \"{path}\" && {c}'",
                    f"bash -c \"bash -c 'cd \\\"{path}\\\" && {c}'\"",
                    f'echo $(cd "{path}" && {c})', f'x=$(cd "{path}" && {c})', f'echo `cd "{path}" && {c}`')

        refused(nested(NAMED), root / "good" / name)
        refused(nested(PR), root / "yes")
        unread_git_c((f"bash -c 'git -C \"{path}\" push'", f'bash -c "git -C \'{path}\' push"',
                      f'echo $(git -C "{path}" push)'), root / "yes")


# two nested shells with escaped quotes: not read by the gate before this sprint either, B250


def test_quoted_a_target_that_also_holds_an_expansion_or_glob_is_refused():
    root = h.fresh("hk_folders_mixed")
    real = ("a[id]$V", "a[id]%V%", "a[id]`v`", "b{x}$V", "b{x}%V%", "b{x}`v`", "c!x!$V", "c!x!%V%")
    for name in real:  # the folders exist, so only the rule about the other character can refuse
        repository(root / name, True)
    repository(root / "a[id]", True)
    targets = [f"{root.as_posix()}/{name}" for name in real]
    targets += [f"{root.as_posix()}/{name}" for name in ("a[id]*", "a[id]?", "a[id]/$V", "a[id]/$(pwd)", "*/a[id]")]
    session = folders() / "yes"
    refused([f'cd "{t}" && {NAMED}' for t in targets], root / "a[id]", SUITE)
    unreadable_pr([f'cd "{t}" && {PR}' for t in targets], session)
    unread_git_c([f'git -C "{t}" push' for t in targets], session)


# ---- a quoted target that holds a home or PWD form and also [ ], { } or !x! ------------------------------------------

HOME_FORMS = ("$HOME", "${HOME}", "$env:USERPROFILE", "%USERPROFILE%", "~")  # expanded from the home folder
PWD_FORMS = ("$PWD", "${PWD}")  # expanded from the session folder


@contextlib.contextmanager
def home_at(path):
    before = {key: os.environ.get(key) for key in ("HOME", "USERPROFILE")}
    os.environ.update({key: str(path) for key in before})
    try:
        assert os.path.samefile(os.path.expanduser("~"), path)
        yield
    finally:
        for key, value in before.items():
            os.environ.pop(key, None) if value is None else os.environ.update({key: value})


def special_world(name):
    """(home, session): `name` is an approved repository with the test files in both, so the folder the gate would expand
    to exists and would allow. The session repository has neither an approval nor a test file."""
    root = h.fresh("hk_folders_forms")
    session = repository(root / "session", False, tests=False)
    for parent in (root / "home", session):
        repository(parent / name, True)
    return root / "home", session


def not_refused_as_unread(command, cwd, shell, *needles):
    """[] when the command is refused with the unreadable folder text and `needles`, else one entry for the report."""
    reason = decide(command, cwd, AGENT, shell)
    if reason and all(n in reason for n in (tails.FOLDER, *needles)):
        return []
    return [(shell, command, reason and reason[-200:])]


def unread_forms(name):
    home, session = special_world(name)
    bad = []
    with home_at(home):
        for form in HOME_FORMS + PWD_FORMS:
            t = f"{form}/{name}"
            for prefix in (f'cd "{t}" && ', f"cd '{t}'; ", f"pushd '{t}' && ", f'Set-Location "{t}"; '):
                for shell in SHELLS:
                    bad += not_refused_as_unread(prefix + NAMED, session, shell, SUITE)
                    bad += not_refused_as_unread(prefix + PR, session, shell)
    assert not bad, (len(bad), bad[:12])


def test_form_with_braces_is_an_unreadable_folder_for_a_named_test_and_a_pull_request():
    unread_forms("b{x}")


def test_form_with_a_bracket_is_an_unreadable_folder_for_a_named_test_and_a_pull_request():
    unread_forms("a[id]")


def test_form_with_delayed_marks_is_an_unreadable_folder_for_a_named_test_and_a_pull_request():
    unread_forms("c!x!")


def test_form_left_as_written_by_the_shell_does_not_pass_on_the_approval_of_the_expanded_folder():
    """`cd '%USERPROFILE%/b{x}'; gh pr create` stays in the unapproved session folder."""
    home, session = special_world("b{x}")
    with home_at(home):
        refused_for_the_approval(PR, session)  # control: the session repository is not approved
        for parent in (home, session):  # control: the repository the forms expand to is approved
            allowed((f'cd "{(parent / "b{x}").as_posix()}"; {PR}',), session)
        bad = []
        for form in HOME_FORMS + PWD_FORMS:
            for command in (f"cd '{form}/b{{x}}'; {PR}", f'cd "{form}/b{{x}}"; {PR}'):
                bad += not_refused_as_unread(command, session, "bash")
        assert not bad, bad


def home_push(name):
    """A push fixture of its own (`pushable` is shared): the folder above the repository is the home folder and, as an
    unapproved repository, the session folder, so every form expands to the pushed repository."""
    fx = pushable.__wrapped__(name)
    repository(fx.repo.parent, False, tests=False)
    return fx


def test_form_git_c_and_cd_push_are_refused_as_an_unreadable_folder():
    for name in ("p{x}", "a[id]", "c!x!"):
        fx = home_push(name)
        parent, rest = fx.repo.parent, fx.good()[4:]
        bad = []
        with home_at(parent), head_approval(fx, True):
            literal = f'git -C "{fx.repo.as_posix()}" {rest}'  # control: the expanded folder may be pushed
            assert push_decide(fx, literal, cwd=parent) is None, (name, push_decide(fx, literal, cwd=parent))
            for form in HOME_FORMS + PWD_FORMS:
                t = f"{form}/{name}"
                for command in (f'git -C "{t}" {rest}', f"git -C '{t}' {rest}", f'cd "{t}" && {fx.good()}',
                                f"pushd '{t}'; git push", f"Set-Location '{t}'; {fx.good()}"):
                    for shell in SHELLS:
                        reason = push_decide(fx, command, shell, parent)
                        if not (reason and tails.FOLDER in reason):
                            bad.append((shell, command, reason and reason[-200:]))
        assert not bad, (name, len(bad), bad[:12])


def test_form_without_special_characters_is_still_read():
    home = repository(h.fresh("hk_folders_plainhome") / "home", True)
    session = repository(h.fresh("hk_folders_plainsession") / "session", False, tests=False)
    repository(session / "sub", True)
    targets = ("$HOME", "${HOME}", "$env:USERPROFILE", "$PWD/sub", "${PWD}/sub")
    with home_at(home):
        allowed([f'cd "{t}"{sep}{run}' for t in targets for sep in (" && ", "; ") for run in (NAMED, PR)], session,
                shells=SHELLS)


def test_form_a_quoted_literal_name_without_a_variable_is_still_read_in_bash():
    root = h.fresh("hk_folders_plainlit")
    session = repository(root / "session", False, tests=False)
    for name in ("b{x}", "r~{x}"):  # a `~` that does not lead is part of the name
        repository(session / name, True)
        allowed([f"{cd} {q}{t}{q} && {run}" for cd in ("cd", "pushd") for q in "\"'" for run in (NAMED, PR)
                 for t in (f"./{name}", (session / name).as_posix())], session)


def test_heredoc_git_c_with_braces_fed_to_powershell_or_cmd_is_unreadable():
    fx = pushable("p{x}")
    parent, rest = fx.repo.parent, fx.good()[4:]
    plain = f'git -C "p{{x}}" {rest}'
    with head_approval(fx, True):
        assert push_decide(fx, plain, cwd=parent) is None, push_decide(fx, plain, cwd=parent)
        bad = []
        for start in ("pwsh -Command -", "pwsh", "powershell -Command -", "powershell.exe -Command -", "cmd", "cmd.exe"):
            for mark in ("'EOF'", "EOF", '"EOF"'):
                command = f"{start} <<{mark}\n{plain}\nEOF"
                reason = push_decide(fx, command, cwd=parent)
                if not (reason and tails.FOLDER in reason):
                    bad.append((command, reason and reason[-200:]))
        assert not bad, (len(bad), bad[:6])
    with head_approval(fx, False):
        reason = push_decide(fx, plain, cwd=parent)
        assert reason and UNAPPROVED_PUSH in reason, reason


# ---- a quoted target that the shell does not take to the folder Windows would find ------------------------------------

def literal_names(name):
    """Quoted targets near the existing folder `name` (it holds `in`) that not every shell takes there. Python's strip and
    Windows, which ignores trailing dots, would find the folder all the same."""
    return (f" {name}", f"{name} ", f"{name}.", f"{name}..", f"{name}. ", f"{name}\t", f"{name}/in.", f"{name}./in",
            f"{name} /in")


def other_roots(path):
    """The folder `path` written from a root that does not lead there for every shell: the WSL and Cygwin forms, the root
    of the current drive (which is also how a Git Bash mount such as /tmp/x looks) and a network path."""
    drive, tail = os.path.splitdrive(path.as_posix())
    letter = drive[0].lower()
    return (f"/mnt/{letter}{tail}", f"/cygdrive/{letter}{tail}", tail.replace("/", "\\"), tail, f"//localhost{tail}")


def unread_targets(base, name):
    """`literal_names`, the drive-relative and device forms and `other_roots` of the folder `base / name`."""
    folder_path = (base / name).as_posix()
    drive = os.path.splitdrive(folder_path)[0]
    assert len(drive) == 2, folder_path
    # behind ./ too: bash refuses a bare name for CDPATH alone, which would hide the rule these names are about
    return (*literal_names(name), *(f"./{t}" for t in literal_names(name)), f"{drive}{name}", f"//./{folder_path}", *other_roots(base / name))


def git_bash_path(path):
    drive, rest = os.path.splitdrive(path.as_posix())
    return f"/{drive[0].lower()}{rest}"


def upper_git_bash_path(path):
    t = git_bash_path(path)
    return f"/{t[1].upper()}{t[2:]}"


def read_targets(base, name):
    """Controls: forms every shell takes to `base / name` or to its `in`."""
    return (name, f"{name}/", f"{name}/.", f"./{name}", f"{name}/in", (base / name).as_posix(), str(base / name),
            f"../{base.name}/{name}")


@functools.lru_cache(maxsize=None)
def literal_world():
    """The dangerous layout: `a{x}`, `a[1]`, `c!x!` and `v1.2 {x}` are approved repositories with the test files, in them and in
    their `in`; the session repository around them has neither an approval nor a test file."""
    session = repository(h.fresh("hk_folders_literal") / "session", False, tests=False)
    for name in ("a{x}", "a[1]", "c!x!", "v1.2 {x}"):
        repository(session / name, True)
        (session / name / "in").mkdir()
        for file in ("a.test.ts", "a.test.mjs"):
            (session / name / "in" / file).write_text("", encoding="utf-8")
    return session


def for_bash(targets):
    """The same folders as a bash cd reads them: a bare relative name goes behind ./, out of the reach of CDPATH."""
    return [t if t.startswith(("./", "../")) or os.path.isabs(t) else f"./{t}" for t in targets]


def refused_as_unread(targets, session, shell):
    bad = []
    for t in targets:
        for q in "\"'":
            for sep in ("; ", "\n"):
                prefix = f"cd {q}{t}{q}{sep}"
                bad += not_refused_as_unread(prefix + NAMED, session, shell, SUITE)
                bad += not_refused_as_unread(prefix + PR, session, shell)
    return bad


def test_literal_a_target_the_shell_may_not_follow_is_unread_for_a_named_test_and_a_pull_request():
    session = literal_world()
    refused_for_the_approval(PR, session)  # control: the session repository is not approved
    allowed((f'cd "./a{{x}}"; {PR}', f'cd "./a[1]"; {PR}', f'cd "./c!x!"; {PR}'), session)  # control: the neighbours are
    bad = []
    for shell in SHELLS:
        bad += refused_as_unread(unread_targets(session, "a{x}"), session, shell)
    for name in ("a[1]", "c!x!"):
        bad += refused_as_unread(unread_targets(session, name), session, "bash")
    assert not bad, (len(bad), bad)


def literal_push(name):
    """The push fixture with its approved repository in `name`, inside an unapproved session repository."""
    fx = s46.Fx("folders_literal_push")
    parent = h.fresh("hk_folders_literalpush")
    moved = parent / name
    fx.repo.rename(moved)
    fx.repo = moved
    (moved / "in").mkdir()
    fx.registry([{"projectId": "proj", "repoRoots": [str(moved)]}])
    repository(parent, False, tests=False)
    fx.ledger["approval"]["head"] = fx.sha
    fx.save()
    return fx


def test_literal_git_c_push_to_a_target_the_shell_may_not_follow_is_refused_as_unread():
    bad = []
    for name, shells in (("a{x}", SHELLS), ("a[1]", ("bash",)), ("c!x!", ("bash",))):
        fx = literal_push(name)
        parent, rest = fx.repo.parent, fx.good()[4:]
        for shell in shells:  # control: the folder itself may be pushed
            reason = push_decide(fx, f'git -C "{name}" {rest}', shell, parent)
            assert reason is None, (name, shell, reason)
        for t in unread_targets(parent, name):
            for q in "\"'":
                command = f"git -C {q}{t}{q} {rest}"
                for shell in shells:
                    reason = push_decide(fx, command, shell, parent)
                    if not (reason and tails.FOLDER in reason):
                        bad.append((shell, command, reason and reason[-200:]))
    assert not bad, (len(bad), bad)


def test_literal_a_git_bash_path_is_read_in_bash_only():
    session = literal_world()
    fx = literal_push("a{x}")
    parent = fx.repo.parent
    bad = []
    for spell in (git_bash_path, upper_git_bash_path):
        t = spell(session / "a{x}")
        push_command = f'git -C "{spell(fx.repo)}" {fx.good()[4:]}'
        allowed([f"cd {q}{t}{q}{sep}{run}" for q in "\"'" for sep in ("; ", "\n") for run in (NAMED, PR)], session)
        reason = push_decide(fx, push_command, "bash", parent)
        assert reason is None, (push_command, reason)
        for shell in ("powershell", "codex"):
            bad += refused_as_unread((t,), session, shell)
            reason = push_decide(fx, push_command, shell, parent)
            if not (reason and tails.FOLDER in reason):
                bad.append((shell, push_command, reason and reason[-200:]))
    assert not bad, (len(bad), bad)


def test_literal_controls_are_still_read_for_every_shell():
    session = literal_world()
    targets = (*read_targets(session, "a{x}"), *read_targets(session, "v1.2 {x}"))
    allowed([f"cd {q}{t}{q}; {run}" for t in targets for q in "\"'" for run in (NAMED, PR)], session,
            shells=("powershell", "codex"))
    allowed([f"cd {q}{t}{q}; {run}" for t in for_bash(targets) for q in "\"'" for run in (NAMED, PR)], session,
            shells=SHELLS)
    fx = literal_push("v1.2 {x}")
    parent, rest = fx.repo.parent, fx.good()[4:]
    bad = []
    for t in read_targets(parent, "v1.2 {x}"):
        for shell in SHELLS:
            reason = push_decide(fx, f'git -C "{t}" {rest}', shell, parent)
            if reason is not None:
                bad.append((shell, t, reason[-200:]))
    assert not bad, (len(bad), bad)


def test_literal_a_target_that_ends_in_a_unicode_space_is_unread():
    """Git Bash and PowerShell 7 keep such a character in the name and find no folder; Python's strip drops it."""
    session = literal_world()
    fx = literal_push("a{x}")
    rest = fx.good()[4:]
    targets = tuple(f"{lead}a{{x}}{mark}" for lead in ("", "./") for mark in ("\xa0", "\u2003", "\u3000", "\u2028", "\x85"))
    bad = []
    for shell in SHELLS:
        bad += refused_as_unread(targets, session, shell)
        for t in targets:
            command = f'git -C "{t}" {rest}'
            reason = push_decide(fx, command, shell, fx.repo.parent)
            if not (reason and tails.FOLDER in reason):
                bad.append((shell, command, reason and reason[-200:]))
    assert not bad, (len(bad), ascii(bad[:6]))


def git_for_windows_bash():
    """bash.exe beside the git on PATH; the `bash` on PATH may be the one of WSL."""
    git = shutil.which("git")
    roots = Path(git).resolve().parents if git else ()
    return next((root / "bin" / "bash.exe" for root in roots if (root / "bin" / "bash.exe").is_file()), None)


def compared_targets(session):
    """(controls, all targets) of the comparisons with a real shell."""
    controls = [t for name in ("a{x}", "v1.2 {x}") for t in read_targets(session, name)]
    targets = controls + [t for name in ("a{x}", "a[1]", "c!x!") for t in unread_targets(session, name)]
    assert not any("'" in t for t in targets)
    return controls, targets


def same_folder_where_known(session, posix, controls, targets, done):
    """`done` is the run of a shell that printed, for each target, the folder `cd` ended in or FAILED. Where the gate
    says it knows the folder, the shell ended there; the gate knows every control."""
    ended = done.stdout.splitlines()
    assert done.returncode == 0 and len(ended) == len(targets), (done.returncode, done.stdout, done.stderr)

    def real(path):
        return os.path.normcase(os.path.realpath(path))

    known, bad = set(), []
    for t, shell_folder in zip(targets, ended):
        cur = gate.mk_cwd(str(session), False)
        cur.posix = posix
        found = gate.analyze(f"cd '{t}'; {NAMED}", cur)
        assert len(found) == 1, (t, found)
        where = found[0][2]
        if getattr(where, "unknown", False):
            continue
        known.add(t)
        if shell_folder == "FAILED" or real(shell_folder) != real(str(where)):
            bad.append((t, "gate: " + str(where), "shell: " + shell_folder))
    assert not bad, (len(bad), bad)
    assert set(controls) <= known, set(controls) - known  # the comparison is not empty


def test_literal_when_the_gate_knows_the_folder_git_bash_ends_in_it():
    bash = git_for_windows_bash()
    if os.name != "nt" or bash is None:
        raise h.Skip("no bash.exe of Git for Windows here")
    session = literal_world()
    controls, targets = compared_targets(session)
    controls = for_bash(controls)
    targets += controls
    for spell in (git_bash_path, upper_git_bash_path):
        controls.append(spell(session / "a{x}"))
        targets.append(controls[-1])
    script = session.parent / "cd.sh"
    lines = ["unset CDPATH", f"start='{session.as_posix()}'"]
    lines += [f"cd \"$start\" && if cd '{t}' 2>/dev/null; then pwd -W; else echo FAILED; fi" for t in targets]
    script.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    done = subprocess.run([str(bash), "--noprofile", "--norc", script.as_posix()], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    same_folder_where_known(session, True, controls, targets, done)


def test_literal_when_the_gate_knows_the_folder_pwsh_ends_in_it():
    pwsh = shutil.which("pwsh")
    if os.name != "nt" or pwsh is None:
        raise h.Skip("no pwsh here")
    session = literal_world()
    controls, targets = compared_targets(session)
    script = session.parent / "cd.ps1"
    lines = ["[Console]::OutputEncoding = [Text.Encoding]::UTF8"]
    for t in targets:
        lines.append(f"Set-Location -LiteralPath '{session}'; "
                     f"try {{ cd '{t}' -ErrorAction Stop; (Get-Location).ProviderPath }} catch {{ 'FAILED' }}")
    script.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    done = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-File", str(script)], capture_output=True, text=True,
                          encoding="utf-8", timeout=120)
    same_folder_where_known(session, False, controls, targets, done)


# ---- recorded decision: behaviour unchanged ---------------------------------------------------------------------------

def test_kept_a_session_folder_with_a_percent_or_a_backtick_is_a_known_folder():
    for name in ("p%V%q", "p`v`q", "50%"):
        real = h.fresh("hk_folders_kept") / name
        (real / "sub").mkdir(parents=True)
        for folder in (real, real / "sub"):
            (folder / "a.test.ts").write_text("", encoding="utf-8")
        allowed((NAMED, f"cd sub && {NAMED}"), real, shells=SHELLS)


def test_kept_the_value_of_a_common_parameter_is_not_the_folder_of_cd():
    """Only `Stop` holds s.test.ts, only `sub` holds a.test.ts."""
    cwd = h.fresh("hk_folders_common")
    (cwd / "sub").mkdir()
    (cwd / "Stop").mkdir()
    (cwd / "sub" / "a.test.ts").write_text("", encoding="utf-8")
    (cwd / "Stop" / "s.test.ts").write_text("", encoding="utf-8")
    after = ("cd sub -ErrorAction Stop", "Set-Location sub -ea Stop")
    allowed([f"{cd}; {NAMED}" for cd in after], cwd, shells=("powershell",))
    every = (*after, "Set-Location -ErrorAction Stop sub", "Set-Location -ErrorAction Stop -Path sub")
    refused([f"{cd}; npx vitest run s.test.ts" for cd in every], cwd, SUITE, shells=("powershell",))


# ---- a special name that steps back over a named segment -------------------------------------------------------------

def test_back_a_quoted_target_that_steps_back_over_a_named_segment_is_refused():
    root = folders()
    base = (root / "good").as_posix()
    targets = [f"{base}/nope{{x}}/../b{{x}}", f"{base}/a[id]/..", f"{base}/a[id]/../b{{x}}", f"{base}/b{{x}}/../a[id]",
               f"{base}/nope/../c!x!", "nope{x}/../b{x}", "a[id]/..", "a[id]\\..\\a[id]",
               "./nope{x}/../b{x}", "./a[id]/..", "./a[id]\\..\\a[id]"]
    refused([f'cd "{t}" && {run}' for t in targets for run in (NAMED, NODE)], root / "good", SUITE)
    unreadable_pr([f'cd "{t}" && {PR}' for t in targets], root / "good" / "a[id]")
    unread_git_c([f'git -C "{t}" push' for t in targets], root / "good")


def test_back_a_leading_step_back_still_works():
    root = folders()
    session = root / "no"
    for name in LITERAL:
        allowed((f'cd "../good/{name}" && {NAMED}', f'cd "../good/{name}" && {PR}'), session)
        refused_for_the_approval(f'cd "../bad/{name}" && {PR}', root / "yes")
    allowed((f'cd "../../good/a[id]" && {NAMED}',), root / "bad" / "a[id]")


# ---- PowerShell and a top folder with `[` ----------------------------------------------------------------------------

def top_named(name):
    repo = repository(h.fresh("hk_folders_topn") / name, True)
    (repo / "sub").mkdir()
    return repo / "sub"


def test_top_with_a_bracket_is_refused_for_powershell_and_codex_and_judged_for_bash():
    sub = top_named("a[id]")
    allowed((f"{TOP}; {NAMED}", f"{TOP}; {PR}"), sub)
    refused((f"{TOP}; {NAMED}", f"{TOP} && {NAMED}", f"{TOP}\n{NAMED}"), sub, SUITE, shells=("powershell", "codex"))
    unreadable_pr((f"{TOP}; {PR}", f"{TOP} && {PR}"), sub, ("powershell", "codex"))


def test_top_with_braces_is_judged_for_every_shell():
    allowed((f"{TOP}; {NAMED}", f"{TOP}; {PR}"), top_named("b{x}"), shells=SHELLS)


# ---- a single `&` in the rest of the line ----------------------------------------------------------------------------

def test_amp_a_background_command_after_the_top_cd_is_not_followed():
    repo = repository(h.fresh("hk_folders_amp") / "outer" / "repo", True)
    (repo.parent / "a.test.mjs").write_text("", encoding="utf-8")  # where `cd ..` from the top would lead
    sub = repo / "sub"
    sub.mkdir()
    allowed((f"{TOP} && {NODE}", f"{TOP} && {NAMED}"), repo)
    refused((f"{TOP} && true & cd .. && {NODE}",), sub, SUITE)
    for agent in (AGENT, ""):
        refused((f"{TOP} && true & {NAMED}", f"{TOP} && {NAMED} & true", f"{TOP}; {NAMED} &"), sub,
                "", agent, SHELLS)
    unreadable_pr((f"{TOP} && true & {PR}", f"{TOP} && {PR} &"), sub)


def test_amp_redirections_and_double_ampersand_do_not_matter():
    _repo, sub = top(True)
    allowed([f"{TOP} && {NAMED} {redirect}" for redirect in ("2>&1", ">&2", "> out.log 2>&1")], sub)
    allowed((f"{TOP} && {NAMED} && echo done", f"{TOP}; {PR} 2>&1"), sub)


def test_amp_inside_quotes_or_a_comment_stops_the_top_folder_form():
    """An accepted price: quotes and comments are not told apart, so any single `&` after that cd leaves the folder
    unread, approved or not."""
    rests = ('gh pr create --title "R&D"', "gh pr create --title 'R&D'", 'gh pr create --title "a & b" --body "x&y"',
             f"{PR} # a & b")
    for approved in (True, False):
        _repo, sub = top(approved)
        commands = [f"{TOP}{sep}{rest}" for sep in (" && ", "; ") for rest in rests]
        unreadable_pr(commands, sub, SHELLS)
    _repo, sub = top(True)  # approved: following the cd would allow
    allowed((f'{TOP} && gh pr create --title "RandD"', f"{TOP}; {PR} # a and b"), sub, shells=SHELLS)  # control
    unreadable_pr([f"{TOP} && {rest}{tail}" for rest in rests for tail in (" &", " & true")], sub)


# `@` is the later command; in bash each of these runs it in the folder the shell was in before the cd
AMP_HIDDEN = (f"{TOP} && # '\ntrue & # '\n@", f'{TOP} && # "\ntrue & # "\n@', f"{TOP} && echo \\&& @",
              f"{TOP} && echo \\>&2\n@")


def test_amp_a_background_sign_hidden_by_quotes_or_an_escape_is_not_followed():
    """The test files stand in the top folder only, so judging there would allow them while bash stays in `sub`."""
    repo, sub = top(True)
    allowed((f"{TOP} && {NAMED}", f"{TOP} && {NODE}", f"{TOP} && {PR}"), sub)  # control: the top folder allows
    ran = in_real_bash(sub, AMP_HIDDEN)
    assert all(r == [os.path.normcase(os.path.realpath(sub))] for r in ran), ran  # real bash runs `@` in `sub`
    for form in AMP_HIDDEN:
        refused((form.replace("@", NAMED), form.replace("@", NODE)), sub, SUITE)
        unreadable_pr((form.replace("@", PR),), sub)


# ---- CDPATH: bash searches its folders before the session folder for a bare name -------------------------------------

def cdpath_world(target_approved):
    """(session, cdpath). `session/<name>` is a repository with the test files whose approval is `target_approved`; the
    session repository and `cdpath/<name>`, where bash goes with CDPATH set, say the opposite."""
    root = h.fresh("hk_folders_cdpath")
    session = repository(root / "session", not target_approved, tests=False)
    for name in LITERAL:
        repository(session / name, target_approved)
        (session / name / "in").mkdir()
        repository(root / "cdpath" / name, not target_approved, tests=False)
        (root / "cdpath" / name / "in").mkdir()
    return session, root / "cdpath"


def test_cdpath_a_bare_special_name_is_unread_in_bash_under_both_approval_states():
    for approved in (True, False):
        session, _cdpath = cdpath_world(approved)
        prefixes = [p for name in LITERAL for t in (name, f"{name}/in", f"{name}/") for p in forms(t)]
        unreadable_pr([p + PR for p in prefixes], session)
        refused([p + NAMED for p in prefixes], session, SUITE)
        for name in LITERAL:  # control: behind ./ the folder is read and judged by its own ledger
            for cd in (f'cd "./{name}"; ', f"pushd './{name}' && "):
                if approved:
                    allowed((cd + PR, cd + NAMED), session)
                else:
                    refused_for_the_approval(cd + PR, session)
        for name in ("b{x}", "c!x!"):  # PowerShell and Codex have no CDPATH
            for shell in ("powershell", "codex"):
                if approved:
                    allowed((f'cd "{name}"; {PR}', f'cd "{name}"; {NAMED}'), session, shells=(shell,))
                else:
                    refused_for_the_approval(f'cd "{name}"; {PR}', session, shell)


def test_cdpath_when_the_gate_knows_the_folder_git_bash_with_cdpath_ends_in_it():
    bash = git_for_windows_bash()
    if os.name != "nt" or bash is None:
        raise h.Skip("no bash.exe of Git for Windows here")
    session, cdpath = cdpath_world(True)
    bare = [t for name in LITERAL for t in (name, f"{name}/in", f"{name}/")]
    controls = [t for name in LITERAL for t in (f"./{name}", f"./{name}/in", f"../session/{name}",
                                                (session / name).as_posix(), git_bash_path(session / name))]
    targets = bare + controls
    script = session.parent / "cdpath.sh"
    lines = [f"export CDPATH='{git_bash_path(cdpath)}'", f"start='{session.as_posix()}'"]
    lines += [f"cd \"$start\" && if cd '{t}' >/dev/null 2>&1; then pwd -W; else echo FAILED; fi" for t in targets]
    script.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    done = subprocess.run([str(bash), "--noprofile", "--norc", script.as_posix()], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    ended = done.stdout.splitlines()
    assert len(ended) == len(targets), (done.stdout, done.stderr)
    for t, folder_ in zip(bare, ended):  # the danger is real: bash goes to the folder of CDPATH
        assert os.path.normcase(os.path.realpath(folder_)) == os.path.normcase(os.path.realpath(cdpath / t)), (t, folder_)
    same_folder_where_known(session, True, controls, targets, done)


# ---- an existing folder that refuses entry ---------------------------------------------------------------------------

def can_enter(path):
    was = os.getcwd()
    try:
        os.chdir(path)
    except OSError:
        return False
    os.chdir(was)
    return True


@contextlib.contextmanager
def no_entry(path):
    """Take away the right to enter `path` (Windows, icacls), and give it back whatever happens."""
    if os.name != "nt":
        raise h.Skip("the denied right is made with icacls")
    who = f"{os.environ['USERDOMAIN']}\\{os.environ['USERNAME']}"
    try:
        subprocess.run(["icacls", str(path), "/deny", f"{who}:(X)"], check=True, capture_output=True)
        assert not can_enter(path), path  # control: the right is really gone
        yield
    finally:
        subprocess.run(["icacls", str(path), "/remove:d", who], check=True, capture_output=True)
    assert can_enter(path), path


def entry_world(name, target_approved):
    """(session, target): opposite approvals, the test files in the target only."""
    session = repository(h.fresh("hk_folders_entry") / "session", not target_approved, tests=False)
    return session, repository(session / name, target_approved)


@real_git
def test_enter_a_literal_folder_that_refuses_entry_is_unread_under_both_approval_states():
    for name in LITERAL:
        for approved in (True, False):
            session, target = entry_world(name, approved)
            good = f'cd "./{name}"; {PR}'
            if approved:  # control: with the right the folder is read and judged
                allowed((good, f'cd "./{name}"; {NAMED}'), session)
            else:
                refused_for_the_approval(good, session)
            targets = (f"./{name}", target.as_posix(), git_bash_path(target))
            with no_entry(target):
                ran = in_real_bash(session, [f"cd '{t}'{sep}@" for t in targets for sep in ("; ", "\n")])
                stayed = os.path.normcase(os.path.realpath(session))
                assert all(r == [stayed] for r in ran), ran  # bash stays and runs the next command
                bad = []
                for t in targets:
                    for prefix in (f'cd "{t}"; ', f"cd '{t}'\n", f'pushd "{t}" && '):
                        bad += not_refused_as_unread(prefix + PR, session, "bash")
                        bad += not_refused_as_unread(prefix + NAMED, session, "bash", SUITE)
                if name != "a[id]":  # a bracket is never read for PowerShell
                    for shell in ("powershell", "codex"):
                        bad += not_refused_as_unread(f'cd "{name}"; {PR}', session, shell)
                        bad += not_refused_as_unread(f'cd "{name}"; {NAMED}', session, shell, SUITE)
                bad += not_refused_as_unread(f'git -C "{target.as_posix()}" push', session, "bash")
                assert not bad, (approved, len(bad), bad[:6])


@real_git
def test_enter_a_top_folder_that_refuses_entry_is_not_followed():
    """With the right taken away git itself fails from `sub`, so the second part hands the gate the folder as an answer
    of git: the gate must not take a folder it cannot enter."""
    for approved in (True, False):
        repo = repository(h.fresh("hk_folders_entrytop") / "repo", approved)
        (repo / "sub").mkdir()
        other = repository(h.fresh("hk_folders_entryother") / "other", not approved, tests=False)
        named = repository(h.fresh("hk_folders_entrynamed") / "named", approved)

        def answer(real, args, cwd, timeout):
            if list(args) == ["rev-parse", "--show-toplevel"]:
                return subprocess.CompletedProcess(["git", *args], 0, named.as_posix() + "\n", "")
            return real(args, cwd=cwd, timeout=timeout)

        with no_entry(repo):
            ran = in_real_bash(repo / "sub", (f"{TOP}; @", f"{TOP}\n@"))
            assert all(r == [os.path.normcase(os.path.realpath(repo / "sub"))] for r in ran), ran
            refused((f"{TOP}; {NAMED}", f"{TOP}\n{NAMED}"), repo / "sub", SUITE)
            unreadable_pr((f"{TOP}; {PR}",), repo / "sub")
        with tails.patched_git(answer):
            allowed((f"{TOP}; {NAMED}",), other)  # control: the answered folder holds the file
            with no_entry(named):
                bad = []
                for sep in ("; ", "\n", " && "):
                    bad += not_refused_as_unread(f"{TOP}{sep}{PR}", other, "bash")
                    bad += not_refused_as_unread(f"{TOP}{sep}{NAMED}", other, "bash", SUITE)
                assert not bad, (approved, bad)


# ---- the blanks and line ends around the top cd -----------------------------------------------------------------------

def test_top_a_cd_ended_by_cr_lf_is_unread_in_bash_and_followed_for_powershell_and_codex():
    """Some builds of bash keep the CR in the folder name. Git Bash here drops it, so no real shell is asked."""
    _repo, sub = top(True)
    command = f"{TOP}\r\n"
    refused((command + NAMED, command + NODE), sub, SUITE)
    unreadable_pr((command + PR,), sub)
    allowed((command + NAMED, command + PR), sub, shells=("powershell", "codex"))
    allowed((f"{TOP}\n{NAMED}", f"{TOP}\n{PR}"), sub, shells=SHELLS)  # control: a plain new line is read


def test_top_a_blank_bash_does_not_know_before_the_cd_leaves_the_folder_unread():
    """For bash such a character is a part of the command name, so there is no cd and `@` runs in `sub`."""
    _repo, sub = top(True)
    forms_ = [f"{blank}{TOP}{sep}@" for blank in ("\xa0", "\u2003", "\f", "\v") for sep in ("; ", "\n")]
    ran = in_real_bash(sub, forms_)
    assert all(r == [os.path.normcase(os.path.realpath(sub))] for r in ran), ran
    for form in (*forms_, *(f.replace("; @", " && @") for f in forms_[::2])):
        refused((form.replace("@", NAMED), form.replace("@", NODE)), sub, SUITE)
        unreadable_pr((form.replace("@", PR),), sub)


def test_top_ordinary_blanks_and_new_lines_before_the_cd_still_work():
    repo, sub = top(True)
    leads = ("  ", "\t", "\n", " \n\t ")
    ran = in_real_bash(sub, [f"{lead}{TOP}; @" for lead in leads])
    assert all(r == [os.path.normcase(os.path.realpath(repo))] for r in ran), ran
    allowed([f"{lead}{TOP}{sep}{run}" for lead in leads for sep in ("; ", " && ") for run in (NAMED, PR)], sub,
            shells=SHELLS)


# ---- a NUL character in a target -------------------------------------------------------------------------------------

def test_nul_a_target_or_session_step_with_a_nul_character_is_refused_without_an_error():
    """An error in the gate would be turned into an allow by the hook."""
    _repo, sub = top(True)
    commands = ('cd "x\0"; git -C "./a{y}" push', f'cd "x\0"; {PR}', f'cd "x\0" && {NAMED}',
                'git -C "./a\0{y}" push', f'cd "./a\0{{y}}"; {PR}', f'cd "x\0"; cd "./a{{y}}"; {PR}')
    bad = []
    for command in commands:
        for shell in SHELLS:
            try:
                reason = decide(command, sub, AGENT, shell)
            except Exception as error:  # reported per command
                reason = None
                bad.append((shell, command, repr(error)))
                continue
            if reason is None:
                bad.append((shell, command, "allowed"))
    assert not bad, (len(bad), bad)


# ---- a later cd word anywhere after a followed cd ---------------------------------------------------------------------

FOLLOWED = (TOP, 'cd "./a{x}"')  # both followed forms; `../other` is the unapproved repository beside either folder
# `@` is the later command. In every form the shell named runs it in another folder than the first cd went to
LATER_BASH = ("command cd ../other && @", "echo \\<<X\ncd ../other\nX\n@", "true # '\ncd ../other\n# '\n@",
              "c\\d ../other; @", 'c""d ../other; @', "'cd' ../other; @", "c\\\nd ../other; @")
LATER_PS = ("Push-Location ../other; @", "Set-Location ../other; @", "sl ../other; @", "chdir ../other; @",
            "c`d ../other; @", 'c""d ../other; @', "push`d ../other; @")
PS_SHELLS_ = ("powershell", "codex")


def later_worlds():
    """((session, folder of the first cd, its `other`, the first cd), ...). The folder of the first cd is approved and
    holds the test files, `../other` is an unapproved repository without them."""
    root = h.fresh("hk_folders_later")
    repo = repository(root / "top" / "repo", True)
    (repo / "sub").mkdir()
    other = repository(root / "top" / "other", False, tests=False)
    session = repository(root / "literal" / "session", False, tests=False)
    folder_ = repository(session / "a{x}", True)
    beside = repository(session / "other", False, tests=False)
    return (repo / "sub", repo, other, FOLLOWED[0]), (session, folder_, beside, FOLLOWED[1])


def unread_later(session, commands, shells):
    bad = []
    for form in commands:
        for shell in shells:
            bad += not_refused_as_unread(form.replace("@", PR), session, shell)
            bad += not_refused_as_unread(form.replace("@", NAMED), session, shell, SUITE)
    assert not bad, (len(bad), bad[:6])


def real_path(path):
    return os.path.normcase(os.path.realpath(path))


def in_real_pwsh(session, forms_):
    """For each form, the folders its `@` printed in pwsh started in `session`."""
    pwsh = shutil.which("pwsh")
    if os.name != "nt" or pwsh is None:
        raise h.Skip("no pwsh here")
    lines = ["[Console]::OutputEncoding = [Text.Encoding]::UTF8",
             "function Here { 'END ' + (Get-Location).ProviderPath }"]
    for number, form in enumerate(forms_):
        lines.append(f"'FORM {number}'\nSet-Location -LiteralPath '{session}'\n"
                     f"try {{ Invoke-Expression @'\n{form.replace('@', 'Here')}\n'@ }} catch {{ }}")
    script = h.fresh("hk_folders_laterps") / "flows.ps1"
    script.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    done = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-File", str(script)], capture_output=True, text=True,
                          encoding="utf-8", timeout=120)
    ended = []
    for line in done.stdout.splitlines():
        if line.startswith("FORM "):
            ended.append([])
        elif line.startswith("END "):
            ended[-1].append(real_path(line[4:]))
    assert len(ended) == len(forms_), (done.stdout, done.stderr)
    return ended


def test_later_control_without_a_later_cd_both_followed_forms_are_judged_for_their_folder():
    for session, _folder, _other, first in later_worlds():
        allowed((f"{first}; {NAMED}", f"{first}; {PR}", f"{first} && {PR}"), session, shells=SHELLS)


def test_later_a_cd_word_of_bash_after_a_followed_cd_leaves_the_folder_unread():
    for session, _folder, other, first in later_worlds():
        commands = [f"{first}; {later}" for later in LATER_BASH]
        ran = in_real_bash(session, commands)
        assert all(r == [real_path(other)] for r in ran), ran  # real bash runs `@` in the unapproved ../other
        unread_later(session, commands, ("bash",))


def test_later_a_cd_word_of_powershell_after_a_followed_cd_leaves_the_folder_unread():
    for session, _folder, other, first in later_worlds():
        commands = [f"{first}; {later}" for later in LATER_PS]
        ran = in_real_pwsh(session, commands)
        assert all(r == [real_path(other)] for r in ran), ran  # real pwsh runs `@` in the unapproved ../other
        unread_later(session, commands, PS_SHELLS_)


def test_later_a_cd_in_a_subshell_after_the_top_cd_is_not_followed():
    """Only `sub` holds s.test.ts. Bash stays in the top folder, so judging in `sub` would allow what is not there."""
    (session, repo, _other, _first), _literal_world = later_worlds()
    (session / "s.test.ts").write_text("", encoding="utf-8")
    command = f"{TOP}; (cd sub); @"
    assert in_real_bash(session, (command,)) == [[real_path(repo)]]
    refused((command.replace("@", "npx vitest run s.test.ts"),), session, SUITE)
    unreadable_pr((command.replace("@", PR),), session)


def test_later_a_plain_cd_or_the_word_cd_after_a_followed_cd_is_refused_as_the_accepted_price():
    for session, folder_, _other, first in later_worlds():
        (folder_ / "in").mkdir()
        unread_later(session, [f"{first} && cd in && @"], SHELLS)
        unreadable_pr((f'{first} && gh pr create --title "the cd fix"', f"{first}; {PR} # then cd back"), session, SHELLS)


# ---- a move without a cd word after a followed cd --------------------------------------------------------------------

SET_LOCATION = "$ExecutionContext.SessionState.Path.SetLocation('../other'); @"


def test_move_env_and_a_cd_written_in_ansi_quotes_after_a_followed_cd_are_unread_in_bash():
    for session, _folder, other, first in later_worlds():
        ansi = f"{first}; $'\\143d' ../other; @"
        env = [f'{first}; echo "END $(env {option} git rev-parse --show-toplevel)"'
               for option in ("-C ../other", "--chdir=../other")]
        ran = in_real_bash(session, (ansi, *env))
        assert all(r == [real_path(other)] for r in ran), ran  # real bash runs the later command in ../other
        commands = [ansi] + [f"{first}; {move} @" for move in ("env -C ../other", "env --chdir=../other",
                                                               "sudo -D ../other")]
        unread_later(session, commands, ("bash",))


def test_move_a_drive_or_set_location_without_a_cd_word_is_unread_for_powershell_and_codex():
    for session, folder_, other, first in later_worlds():
        assert not str(folder_).upper().startswith("C:"), folder_  # control: `C:` is another drive here
        moved, drive = in_real_pwsh(session, (f"{first}; {SET_LOCATION}", f"{first}; C:; @"))
        assert moved == [real_path(other)], moved
        assert len(drive) == 1 and drive[0].startswith(os.path.normcase("C:")), drive
        drives = [f"{first}{sep}{drive_}{sep}@" for drive_ in ("D:", "C:", "z:") for sep in ("; ", "\n", "\r\n")]
        unread_later(session, [f"{first}; {SET_LOCATION}", f"{first}; . {{ D: }}; @", f"{first}; if (1) {{ D: }}; @", *drives], PS_SHELLS_)


def test_move_controls_env_assignments_and_a_drive_path_argument_are_still_followed():
    for session, _folder, _other, first in later_worlds():
        allowed((f"{first} && env A=1 {NODE}", f"{first} && NODE_ENV=test {NAMED}", f"{first} && echo D:/x/y && {NAMED}",
                 f"{first} && gh pr create --title t --body-file D:/x/y"), session)
        allowed((f"{first}; echo D:/x/y; {NAMED}", f"{first}; gh pr create --title t --body-file D:/x/y"), session,
                shells=PS_SHELLS_)


def test_time_the_check_of_the_text_after_a_cd_is_quick_on_long_input():
    for piece in ("env ", "\n", " ", "a: ", "{", ". ", ";", "(", "a"):
        text = (piece * 40000)[:40000]
        for posix in (True, False):
            start = time.process_time()  # the time of this process, not of the loaded machine
            gate._stays(text, "&&", posix)
            used = time.process_time() - start
            assert used < 1.0, (piece, posix, used)


# ---- only plain text after a followed cd ------------------------------------------------------------------------------

# bash runs `@` in ../other after each of these; x.sh in the folder of the first cd holds `cd ../other`
HIDDEN_MOVES = ("c$*d ../other; @", "c$()d ../other; @", "${x:-c}d ../other; @", "{cd,../other}; @", ". ./x.sh; @",
                "source ./x.sh; @", "eval '. ./x.sh'; @", "if true; then . ./x.sh; fi; @", "! . ./x.sh; @",
                "command . ./x.sh; @", "builtin . ./x.sh; @",
                "time . ./x.sh; @", "A=1 . ./x.sh; @", "if . ./x.sh; then :; fi; @", ">log . ./x.sh; @")
# refused the same way, no real shell asked: {c,}d fails in Git Bash, the others are PowerShell or plain variables
REFUSED_TEXT = ("{c,}d ../other; @", "echo $(pwd); @", "echo $var; @", "echo $null; @", "echo `pwd`; @",
                "echo x{a,b}; @", "alias z=c; @", "iex 'x'; @", "Invoke-Expression 'x'; @", ". ./x.ps1; @",
                "for i in 1; do . ./x.sh; done; @", "if false; then :; else . ./x.sh; fi; @", "env.exe -C ../other @",
                "sudo.exe -D ../other @", "D: >out; @", "D: # note\n@", ". D:; @", "x.ps1; @", "echo x.ps1; @")
PS_DRIVES = ("C: # note\n@", ". C:; @", ". { C: }; @", "if (1) { C: }; @")
# x.ps1 in the folder of the first cd holds `Set-Location ../other`
PS_SCRIPTS = (".\\x.ps1; @", ". .\\x.ps1; @", ".'.\\x.ps1'; @", "time . ./x.ps1; @", "if (1) { .\\x.ps1 }; @")


def with_script(worlds):
    for _session, folder_, _other, _first in worlds:
        (folder_ / "x.sh").write_text("cd ../other\n", encoding="utf-8", newline="\n")
    return worlds


def test_plain_a_move_built_or_hidden_after_a_followed_cd_is_unread():
    for session, _folder, other, first in with_script(later_worlds()):
        commands = [f"{first}; {move}" for move in HIDDEN_MOVES]
        env = f'{first}; echo "END $(env.exe -C ../other git rev-parse --show-toplevel)"'
        ran = in_real_bash(session, (*commands, env))
        assert all(r == [real_path(other)] for r in ran), ran  # real bash runs `@` in the unapproved ../other
        unread_later(session, [*commands, *(f"{first}; {text}" for text in REFUSED_TEXT)], ("bash",))


def test_plain_a_script_of_powershell_after_a_followed_cd_is_unread():
    worlds = later_worlds()
    for session, folder_, other, first in worlds:
        (folder_ / "x.ps1").write_text("Set-Location ../other\n", encoding="utf-8")
        commands = [f"{first}; {script}" for script in PS_SCRIPTS if not script.startswith("time")]
        ran = in_real_pwsh(session, commands)
        assert all(r == [real_path(other)] for r in ran), ran  # real pwsh runs `@` in the unapproved ../other
        unread_later(session, [f"{first}; {script}" for script in PS_SCRIPTS], PS_SHELLS_)
        unread_later(session, [f"{first}; .\\x.ps1; @", f"{first}; x.ps1; @"], ("bash",))


def test_plain_a_drive_behind_a_comment_a_dot_or_a_block_is_unread_for_powershell_and_codex():
    for session, folder_, _other, first in later_worlds():
        assert not str(folder_).upper().startswith("C:"), folder_  # control: `C:` is another drive here
        commands = [f"{first}; {drive}" for drive in PS_DRIVES]
        ran = in_real_pwsh(session, commands)
        assert all(len(r) == 1 and r[0].startswith(os.path.normcase("C:")) for r in ran), ran
        unread_later(session, [*commands, f"{first}; D: >out; @", f"{first}; iex 'x'; @"], PS_SHELLS_)


# needed uses that stay allowed after a followed cd
PLAIN_ALL = ("python tests/test_x.py", NODE, NAMED, PR, f"{PR} --body-file D:/x/y.md", f"{NAMED} 2>&1",
             f"{NAMED} 2>/dev/null", f"{NAMED} | tail", "git add .", f"git add . && {NAMED}", f"git add .; {NAMED}",
             f"git add .\n{NAMED}")
PLAIN_BASH = (f"NODE_ENV=test {NAMED}", f"env A=1 {NODE}", "git commit -F - <<'EOF'\nA plain body.\nEOF",
              "git add . && git commit -F - <<'EOF'\nA plain body.\nEOF")


def test_plain_the_needed_uses_after_a_followed_cd_are_still_allowed():
    for session, folder_, _other, first in later_worlds():
        (folder_ / "tests").mkdir()
        (folder_ / "tests" / "test_x.py").write_text("", encoding="utf-8")
        allowed([f"{first}{sep}{run}" for sep in (" && ", "; ") for run in (*PLAIN_ALL, *PLAIN_BASH)], session)
        allowed([f"{first}; {run}" for run in PLAIN_ALL], session, shells=PS_SHELLS_)


def test_top_only_the_line_end_is_taken_off_the_answer_of_git():
    """A no-break space belongs to a folder name: the answer must not be judged as the folder without it."""
    session = repository(h.fresh("hk_folders_strip") / "session", False, tests=False)
    named = repository(h.fresh("hk_folders_stripnamed") / "named", True)
    for tail, followed in (("\n", True), ("\r\n", True), ("\xa0\n", False), ("\u2003\n", False)):
        def answer(real, args, cwd, timeout, text=named.as_posix() + tail):
            if list(args) == ["rev-parse", "--show-toplevel"]:
                return subprocess.CompletedProcess(["git", *args], 0, text, "")
            return real(args, cwd=cwd, timeout=timeout)

        with tails.patched_git(answer):
            if followed:  # control: the folder itself is judged
                allowed((f"{TOP}; {NAMED}",), session)
            else:
                refused((f"{TOP}; {NAMED}", f"{TOP} && {NAMED}"), session, SUITE)
                unreadable_pr((f"{TOP}; {PR}",), session)


# ---- a heredoc fed to another shell ----------------------------------------------------------------------------------

def test_heredoc_a_bracket_cd_fed_to_powershell_or_cmd_is_not_read_literally():
    session = h.fresh("hk_folders_heredoc")
    for folder in (session, session / "a[id]"):
        folder.mkdir(exist_ok=True)
        (folder / "a.test.mjs").write_text("", encoding="utf-8")
    allowed((f'cd "./a[id]" && {NODE}',), session)  # control: the same lines in the session's bash are read
    commands = [f"{start} <<{mark}\ncd \"./a[id]\"\n{NODE}\nEOF"
                for start in ("pwsh -Command -", "pwsh", "powershell -Command -", "powershell.exe -Command -", "cmd",
                              "cmd.exe")
                for mark in ("'EOF'", "EOF", '"EOF"')]
    for agent in (AGENT, ""):
        refused(commands, session, "", agent)
    refused(commands, session, SUITE)


# ---- the git call of the top-folder form counts against the push budget ----------------------------------------------

def test_budget_the_product_limits_are_15_s_and_25_s_inside_the_30_s_of_the_client():
    top_limit, budget = REAL_LIMITS[(gate, "TOP_TIMEOUT_S")], REAL_LIMITS[(gate, "PUSH_BUDGET_S")]
    hooks = json.loads((TESTS.parent / "harness" / "hooks" / "registry.json").read_text(encoding="utf-8"))["hooks"]
    client = [hook["timeout"] for hook in hooks if hook["script"] == "rules_gate.py"]
    assert (top_limit, budget, client) == (15.0, 25.0, [30]), (top_limit, budget, client)
    assert top_limit < budget < client[0]


def pr_with_a_clock(used):
    """(reason, time limits of the git calls after the top-folder call) of a pull request whose top-folder call takes
    `used` seconds of a faked clock."""
    _repo, sub = top(True)
    now, limits, calls, real_time = [1000.0], [], [], gate.time

    def run_git(real, args, cwd, timeout):
        first = not calls
        calls.append(list(args))
        done = real(args, cwd=cwd, timeout=None)
        if first:
            assert list(args) == ["rev-parse", "--show-toplevel"], args
            now[0] += used
        else:
            limits.append(timeout)
        return done

    gate.time = types.SimpleNamespace(monotonic=lambda: now[0], strftime=real_time.strftime)
    try:
        with tails.patched_git(run_git):
            reason = decide(f"{TOP} && {PR}", sub)
    finally:
        gate.time = real_time
    return reason, limits


@about_time
def test_budget_later_git_calls_get_only_what_the_top_folder_call_left():
    budget = 25.0
    for used in (0.0, 2.0, 15.0, 22.0, 24.0):
        reason, limits = pr_with_a_clock(used)
        assert reason is None and limits, (used, reason, limits)
        assert all(t is not None and 0 < t <= budget - used for t in limits), (used, limits)


@about_time
def test_budget_used_up_by_the_top_folder_call_refuses_the_pull_request():
    reason, limits = pr_with_a_clock(26.0)
    assert reason and "ran out of time" in reason and not limits, (reason, limits)


# ---- a top-folder call that is slow or late ---------------------------------------------------------------------------

LATE_TOP = (" The folder is unread because `git rev-parse --show-toplevel` gave no answer within 15 s: if nothing else in "
            "this refusal applies, repeat the command.")
NO_ANSWER = "gave no answer"


def top_decide(command, cwd, seconds=0.0, answer=None, shell="bash"):
    """(reason, time limit of the top-folder call). That call, the first of the decision, takes `seconds` of simulated
    time and ends with code 124 when its limit is shorter; `answer`: (code, text) it gives instead of git's."""
    limit = []

    def run_git(real, args, where, timeout):
        if limit or list(args) != ["rev-parse", "--show-toplevel"]:
            return real(args, cwd=where, timeout=timeout)
        limit.append(timeout)
        if timeout is not None and seconds > timeout:
            return subprocess.CompletedProcess(["git", *args], 124, "", "simulated")
        if answer is not None:
            return subprocess.CompletedProcess(["git", *args], answer[0], answer[1], "simulated")
        return real(args, cwd=where, timeout=None)

    with tails.patched_git(run_git):
        reason = decide(command, cwd, AGENT, shell)
    assert limit, ("the top-folder call was not made", command, reason)
    return reason, limit[0]


@about_time
def test_late_an_answer_that_takes_up_to_15_seconds_is_used():
    _repo, sub = top(True)
    for seconds in (3.1, 10.7, 15.0):
        for command in (f"{TOP} && {NAMED}", f"{TOP} && {PR}"):
            reason, limit = top_decide(command, sub, seconds)
            assert reason is None, (seconds, command, reason)
            assert limit is not None and 15.0 <= limit < 25.0, limit


@about_time
def test_late_every_refusal_that_says_the_folder_is_unread_stays_whole_and_ends_with_the_sentence():
    repo, _sub = top(True)
    cases = ((NAMED, SUITE), (NODE, SUITE), ("npm test", SUITE), (PR, tails.FOLDER), ("git push", tails.FOLDER),
             ("git push origin main", tails.FOLDER))
    bad = []
    for rest, original in cases:
        for shell in SHELLS:
            command = f"{TOP} && {rest}"
            failed, _limit = top_decide(command, repo, answer=(128, ""), shell=shell)
            late, _limit = top_decide(command, repo, 15.1, shell=shell)
            if not (failed and original in failed and tails.FOLDER in failed and late == failed + LATE_TOP):
                bad.append((shell, command, failed, late))
    assert not bad, bad


@about_time
def test_late_the_sentence_is_absent_when_git_failed_or_answered():
    repo, sub = top(True)
    unapproved, unapproved_sub = top(False)
    bad = []
    for command in (f"{TOP} && {NAMED}", f"{TOP} && {PR}"):
        for answer in ((128, ""), (127, ""), (0, "")):
            reason, _limit = top_decide(command, repo, answer=answer)
            if not (reason and tails.FOLDER in reason and NO_ANSWER not in reason):
                bad.append((answer, command, reason))
    for command, cwd, old in ((f"{TOP} && {PR}", unapproved_sub, "Missing: "),
                              (f'{TOP} && git -C "else*" push', sub, tails.FOLDER)):
        reason, _limit = top_decide(command, cwd, 10.7)
        if not (reason and old in reason and NO_ANSWER not in reason):
            bad.append(("answered", command, reason))
    asked = []

    def count(real, args, cwd, timeout):
        if list(args) == ["rev-parse", "--show-toplevel"]:
            asked.append(cwd)
        return real(args, cwd=cwd, timeout=timeout)

    with tails.patched_git(count):
        decide(f"{TOP} && {PR}", sub)
        assert asked, "control: the count sees the top-folder call"
        asked.clear()
        reason = decide(f"{TOP} && popd && {PR}", sub)  # a later cd word: the top folder is not asked for at all
    if asked or not (reason and tails.FOLDER in reason and NO_ANSWER not in reason):
        bad.append(("not asked", asked, reason))
    assert not bad, bad


@about_time
def test_late_the_sentence_is_absent_from_a_lint_refusal():
    repo, _sub = top(True)
    reason, _limit = top_decide(f"{TOP} && npm run lint", repo, 15.1)
    assert reason and "is lint" in reason and NO_ANSWER not in reason, reason


@about_time
def test_late_the_next_decision_and_an_unrelated_unreadable_folder_keep_the_old_text():
    repo, _sub = top(True)
    late, _limit = top_decide(f"{TOP} && {PR}", repo, 15.1)
    assert late and late.endswith(LATE_TOP), late  # control: the decision before was late
    for command in (f"popd; {PR}", f"popd && {NAMED}"):
        reason = decide(command, repo)
        assert reason and tails.FOLDER in reason and NO_ANSWER not in reason, (command, reason)


# ---- a cd to a literal folder that does not surely run in the shell of the later command -------------------------------

CD = 'cd "./a{x}"'  # `@` below is the later command
ELSEWHERE = (
    *(f"{start} <<{mark}\n{CD}\nEOF\n@" for start in ("bash", "sh -s", "zsh") for mark in ("'EOF'", "EOF")),
    f"({CD}; true); @", f"(true; {CD}; true); @", f"{CD} | true; @", f"true | {CD}; @", f"{CD} & @",
    f"{CD} 2>&1 | true; @", f"{CD} |& cat; @", f"false && {CD}; @", f"true || {CD}; @", f"if false; then {CD}; fi; @",
    f"for i in; do {CD}; done; @", f"while false; do {CD}; done; @")
SAME_SHELL = (
    f"{CD}; @", f"{CD} && @", f"{CD}\n@", 'pushd "./a{x}"; @', f"{CD} && echo a >&2; @",
    f"{CD} && @ | cat", f"{CD} && @ 2>&1 | cat", f"{CD} && git commit -F - <<'EOF'\nA text body.\nEOF\n@",
    f"( {CD} && @ )", f"({CD} && @)", f"{{ {CD}; @; }}",  # one pair of brackets around the whole text
    f"{CD}; true # (note)\n@", f"{CD} && git commit -F - <<EOF\nrun it with bash\nEOF\n@",
    f"{CD} && cat <<EOF > x.sh\ntext\nEOF\n@")
# the cd runs in a subshell, not at all, or in a list that goes to the background or into a pipe
ELSEWHERE_MORE = (
    f"{{ {CD}; }} | true; @", f"{{ {CD}; }} 2>&1 | cat; @", f"{{ {CD}; true; }} | cat; @", f"{{ {CD}; }} & @",
    f"{CD} && true & @", f"{CD} && echo ok & wait; @", f"case x in y) {CD};; esac; @", f"{CD} \\\n| true; @",
    f"cd . | {CD}; @", f"cd . || {CD}; @", f"{CD} && true || true & @")
# Bash does run `@` in a{x} here, and the gate refuses all the same: accepted prices of the rule "a literal folder is
# read only in the first command, `cd "folder"` ended by `;`, `&&` or a new line, with no single `&` in the rest". A group
# before other commands, `||` (backlog B254), a second cd, a `&` inside quotes, a line continuation, and an option or a
# redirection on the cd are such prices, and so are another cd word anywhere after the first cd and a `&` in a heredoc body.
REFUSED_THOUGH_IT_MOVES = (
    f"{{ {CD}; }}; @", f"{CD} || exit 1\n@", f"cd . && {CD} && @", f'{CD} && gh x --title "R&D"; @', f"{CD} \\\n&& @",
    'cd -- "./a{x}"; @', 'cd -P "./a{x}" && @', f"{CD} 2>/dev/null; @", f"{CD} >/dev/null 2>&1; @",
    f"{CD} && cd in && @", f"{CD} && pushd in && @", f"{CD} && cat <<EOF\nfish & chips\nEOF\n@")
# bash does not move for these: a redirection that fails, an option or a word that is not its cd, `{` glued to the word,
# and a `&` that an escape or a redirection does not take
BASH_STAYS = (
    f"{CD} 2>&3; @", 'pushd -n "./a{x}"; @', 'cd -x "./a{x}"; @', 'chdir "./a{x}"; @', 'sl "./a{x}"; @', 'CD "./a{x}"; @',
    '{cd "./a{x}"\n@\n}', '{cd "./a{x}"; @ # }', f"{CD} && echo \\>&\n@", f"{CD} && echo \\&& @", f"{CD} && echo 2>&1& @")
# in bash the CR belongs to the command line, so a cd ended by CR LF is not read; whether it moves depends on the bash
CR_LF = f"{CD}\r\n@"


def must_refuse(session):
    """Forms in which bash runs `@` outside a{x} although a{x} is written in them; `session` gives the absolute path."""
    absolute = (session / "a{x}").as_posix()
    return (f'cd missing && cd "{absolute}"; @', f"cd . >/nonexistent/f && {CD}; @", f"{CD} >/nonexistent/f; @",
            f"{CD} && # don't\ntrue & # can't\n@", f"{CD} && # don't\ntrue &\n: # '\n@",
            f'cd \\`"; cd \\`"; cd \\"; cd \\"; cd "{absolute}" | true; @')


# the text that sends the cd to the background or moves the shell back is hidden from a reading that knows quotes,
# comments, substitutions or heredocs; and a no-break space or a form feed is not a blank for bash
HIDDEN = (
    f"{CD} && # <<EOF\ntrue &\nEOF\n@", f"{CD} && # `\ntrue & # `\n@", f"{CD} && # $(\ntrue & # )\n@",
    f"({CD}; # <<X\n)\nX\n@ # )", f"{CD}; # <<X\ncd ..\nX\n@", f"{CD}; command cd ..; @", f"{CD}; eval 'cd ..'; @",
    f"{CD}; true # '\ncd ..\n# '\n@", f"{CD}; echo \\<<X\ncd ..\nX\n@", f"\xa0{CD}; @", f"\f{CD}; @")


# the gate does not see these cd commands at all, so the later command is judged in the session folder
CD_NOT_SEEN = (f"cat <<EOF | bash\n{CD}\nEOF\n@", f"coproc {CD}; @")
# a command hidden behind an escaped quote (`echo \" & gh pr create`) is not read by the gate, with or without a cd: B255


def in_real_bash(session, forms_):
    """For each form, the folders its `@` printed in one run of Git Bash, each form in a subshell of its own."""
    bash = git_for_windows_bash()
    if os.name != "nt" or bash is None:
        raise h.Skip("no bash.exe of Git for Windows here")
    lines = ["unset CDPATH"]
    for number, form in enumerate(forms_):
        command = form.replace("git commit -F -", "cat >/dev/null")
        command = command.replace("gh x ", "true ")  # no program of the network runs here
        command = command.replace("@", 'echo "END $(pwd -W)"')
        # `eval` of the text: a form that is a syntax error must not stop the forms after it
        text = f'eval "$(cat <<\'FORM_TEXT\'\n{command}\nFORM_TEXT\n)"'
        lines.append(f"echo 'FORM {number}'\n(\ncd '{session.as_posix()}' || exit 9\n{text}\n)\nwait")
    script = h.fresh("hk_folders_flows") / "flows.sh"  # cases may run at the same time
    script.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    done = subprocess.run([str(bash), "--noprofile", "--norc", script.as_posix()], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=600)
    ended = []
    for line in done.stdout.splitlines():
        if line.startswith("FORM "):
            ended.append([])
        elif line.startswith("END "):
            ended[-1].append(os.path.normcase(os.path.realpath(line[4:])))
    assert len(ended) == len(forms_), (done.stdout, done.stderr)
    return ended


def gate_knows_the_cd_folder(session, form):
    """The gate, in its strict reading of a bash session, says the named test after the cd runs in a{x}."""
    cur = gate.mk_cwd(str(session), False)
    cur.posix = True
    found = [f for f in gate.analyze(form.replace("@", NAMED), cur) if f[1] == "vitest"]
    return bool(found) and not getattr(found[-1][2], "unknown", False) and Path(str(found[-1][2])).name == "a{x}"


def unread_after(forms_, session):
    bad = []
    for form in forms_:
        bad += not_refused_as_unread(form.replace("@", PR), session, "bash")
        bad += not_refused_as_unread(form.replace("@", NAMED), session, "bash", SUITE)
    assert not bad, (len(bad), bad)


def test_flow_a_cd_that_runs_elsewhere_or_not_at_all_leaves_the_folder_unread():
    session = literal_world()
    refused_for_the_approval(PR, session)  # control: the session repository is not approved
    allowed((f"{CD} && {PR}", f"{CD} && {NAMED}"), session)  # control: a{x} is approved and holds the file
    unread_after(ELSEWHERE, session)


def test_flow_a_cd_that_surely_runs_in_the_same_shell_is_still_judged_for_that_folder():
    session = literal_world()
    allowed([form.replace("@", run) for form in SAME_SHELL for run in (PR, NAMED)], session)
    allowed((f"{CD} && node --test x.test.mjs",), session)
    own = literal_world.__wrapped__()  # its approval changes, and `literal_world` is shared
    approve(own / "a{x}", False)  # the same forms are judged for a{x}, not waved through
    for form in SAME_SHELL:
        refused_for_the_approval(form.replace("@", PR), own)


def test_flow_when_the_gate_knows_a_literal_folder_the_later_command_really_runs_there():
    session = literal_world()
    inside = os.path.normcase(os.path.realpath(session / "a{x}"))
    every = (*ELSEWHERE, *ELSEWHERE_MORE, *REFUSED_THOUGH_IT_MOVES, CR_LF, *BASH_STAYS, *HIDDEN, *must_refuse(session),
             *CD_NOT_SEEN, *SAME_SHELL)
    ended = in_real_bash(session, every)
    known = [form for form in every if gate_knows_the_cd_folder(session, form)]
    bad = [(form, ran) for form, ran in zip(every, ended) if form in known and (not ran or set(ran) != {inside})]
    assert not bad, bad
    assert set(SAME_SHELL) <= set(known), set(SAME_SHELL) - set(known)  # the comparison is not empty


def test_flow_group_pipe_background_list_and_case_forms_leave_the_folder_unread():
    session = literal_world()
    inside = os.path.normcase(os.path.realpath(session / "a{x}"))
    ran = in_real_bash(session, ELSEWHERE_MORE)
    assert all(r and inside not in r for r in ran), ran  # real bash runs `@` outside a{x} in every form
    unread_after(ELSEWHERE_MORE, session)


def test_flow_forms_refused_as_the_accepted_price_of_reading_only_a_first_plain_cd():
    session = literal_world()
    inside = os.path.normcase(os.path.realpath(session / "a{x}"))
    ran = in_real_bash(session, REFUSED_THOUGH_IT_MOVES)
    # the price is real: bash does move, into a{x} or into its `in`
    assert all(r in ([inside], [os.path.join(inside, "in")]) for r in ran), ran
    unread_after((*REFUSED_THOUGH_IT_MOVES, CR_LF), session)


def test_flow_a_cd_the_gate_does_not_see_is_judged_in_the_unapproved_session_folder():
    session = literal_world()
    for form in CD_NOT_SEEN:
        refused_for_the_approval(form.replace("@", PR), session)
        refused((form.replace("@", NAMED),), session, SUITE)


def test_flow_a_failed_cd_or_redirection_a_comment_or_an_escaped_quote_before_a_later_cd_is_refused():
    session = literal_world()
    inside = os.path.normcase(os.path.realpath(session / "a{x}"))
    forms_ = must_refuse(session)
    ran = in_real_bash(session, forms_)
    assert all(inside not in r for r in ran), ran
    bad = [(form, run) for form in forms_ for run in (PR, NAMED)
           if decide(form.replace("@", run), session) is None]
    assert not bad, (len(bad), bad)


def test_flow_bash_forms_that_do_not_move_the_shell_leave_the_folder_unread():
    session = literal_world()
    inside = os.path.normcase(os.path.realpath(session / "a{x}"))
    ran = in_real_bash(session, BASH_STAYS)
    assert all(r and inside not in r for r in ran), ran  # real bash runs `@` outside a{x} in every form
    unread_after(BASH_STAYS, session)


def test_flow_text_hidden_in_a_comment_a_heredoc_or_an_odd_blank_does_not_carry_the_folder():
    session = literal_world()
    inside = os.path.normcase(os.path.realpath(session / "a{x}"))
    ran = in_real_bash(session, HIDDEN)
    assert all(r and inside not in r for r in ran), ran  # real bash runs `@` outside a{x} in every form
    bad = [(form, run) for form in HIDDEN for run in (PR, NAMED) if decide(form.replace("@", run), session) is None]
    assert not bad, (len(bad), bad)


PS_SHELLS = ("powershell", "codex")
PS_CD = 'cd "a{x}"'  # PowerShell has no CDPATH: the bare name is read
PS_READ = (f"{PS_CD}; @", f"{PS_CD} && @", f"{PS_CD}\r\n@",  # a CR LF is a plain new line for PowerShell
           'pushd "a{x}"; @', 'chdir "a{x}"; @', 'sl "a{x}"; @', 'Set-Location "a{x}"; @')
PS_UNREAD = (f"{PS_CD} | Out-Null; @", f"if ($false) {{ {PS_CD} }}; @", f"{PS_CD}; & @", 'cd -P "a{x}"; @',
             'cd -StackName "a{x}"; @', 'pushd -StackName "a{x}"; @', f"{PS_CD} >/dev/null; @", 'popd "a{x}"; @',
             f"{PS_CD}; echo `a; cd ..; echo `b; @",
             f"{PS_CD} && echo `&&\necho `a; @")


def test_flow_powershell_and_codex_read_a_first_plain_cd_by_each_of_their_words():
    session = literal_world()
    allowed([form.replace("@", run) for form in PS_READ for run in (PR, NAMED)], session, shells=PS_SHELLS)
    allowed((f'pushd "./a{{x}}"; {PR}', f'pushd "./a{{x}}"; {NAMED}'), session)  # bash has `pushd` too
    own = literal_world.__wrapped__()
    approve(own / "a{x}", False)
    for form in PS_READ:
        for shell in PS_SHELLS:
            refused_for_the_approval(form.replace("@", PR), own, shell)


def test_flow_powershell_and_codex_leave_the_folder_unread_for_other_forms():
    session = literal_world()
    bad = []
    for form in PS_UNREAD:
        for shell in PS_SHELLS:
            bad += not_refused_as_unread(form.replace("@", PR), session, shell)
            bad += not_refused_as_unread(form.replace("@", NAMED), session, shell, SUITE)
    assert not bad, (len(bad), bad)


def test_flow_when_the_gate_knows_a_literal_folder_pwsh_really_runs_the_later_command_there():
    pwsh = shutil.which("pwsh")
    if os.name != "nt" or pwsh is None:
        raise h.Skip("no pwsh here")
    session = literal_world()
    every = (*PS_READ, *PS_UNREAD)
    lines = ["[Console]::OutputEncoding = [Text.Encoding]::UTF8",
             "function Here { 'END ' + (Get-Location).ProviderPath }"]
    for number, form in enumerate(every):
        text = form.replace("\r\n", "\n").replace("@", "Here")
        lines.append(f"'FORM {number}'\nSet-Location -LiteralPath '{session}'\n"
                     f"try {{ Invoke-Expression @'\n{text}\n'@ }} catch {{ }}")
    script = h.fresh("hk_folders_psflows") / "flows.ps1"
    script.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    done = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-File", str(script)], capture_output=True, text=True,
                          encoding="utf-8", timeout=600)
    ended = []
    for line in done.stdout.splitlines():
        if line.startswith("FORM "):
            ended.append([])
        elif line.startswith("END "):
            ended[-1].append(os.path.normcase(os.path.realpath(line[4:])))
    assert len(ended) == len(every), (done.stdout, done.stderr)
    inside = os.path.normcase(os.path.realpath(session / "a{x}"))
    known = []
    for form, ran in zip(every, ended):
        cur = gate.mk_cwd(str(session), False)
        cur.posix = False
        found = [f for f in gate.analyze(form.replace("@", NAMED), cur) if f[1] == "vitest"]
        if found and not getattr(found[-1][2], "unknown", False) and Path(str(found[-1][2])).name == "a{x}":
            known.append((form, ran))
    bad = [(form, ran) for form, ran in known if not ran or set(ran) != {inside}]
    assert not bad, bad
    assert set(PS_READ) <= {form for form, _ran in known}, known  # the comparison is not empty


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals(), workers=4))
