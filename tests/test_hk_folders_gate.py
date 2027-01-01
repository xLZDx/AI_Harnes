"""HK-FOLDERS-1, withdrawn: harness/hooks/rules_gate.py follows neither `cd "$(git rev-parse --show-toplevel)"` nor a
quoted folder with [ ], { } or !x! in its name. Both forms are refused as an unreadable folder, whatever the approvals.
The long file with the cases of the withdrawn behaviour is in git at c1ddfc8.

The fixtures are those of tests/test_hk_tails_gate.py and tests/test_hk_push_remote.py; the gate's `decide` is called in
process and no real shell is started."""
import functools
import importlib.util
import json
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, TESTS / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


tails = _load("folders_tails", "test_hk_tails_gate.py")
h, gate, agentio, s46 = tails.h, tails.gate, tails.agentio, tails.s46

# no case here is about time, so a loaded machine must not fail one
gate.PUSH_BUDGET_S, agentio.GIT_TIMEOUT_S = 600.0, 600.0

AGENT = "tdd-guide"
SUITE = "would run a whole test suite"
NAMED = "npx vitest run a.test.ts"  # a bare name is a test file only in a folder the gate knows and that holds it
PR = "gh pr create --title t --body b"
TOP = 'cd "$(git rev-parse --show-toplevel)"'
SHELLS = ("bash", "powershell", "codex")
SPECIAL = ("a[id]", "b{x}", "c!x!")
NOT_APPROVED = "approval is bound to 000000000000"
UNAPPROVED_PUSH = "approval head does not equal the outgoing source commit"


def decide(command, cwd, shell="bash"):
    data = {"tool_name": "PowerShell" if shell == "powershell" else "Bash", "cwd": str(cwd), "agent_type": AGENT,
            "tool_input": {"command": command}}
    if shell == "codex":
        data["turn_id"] = "turn-1"  # Codex on Windows runs PowerShell under the tool name Bash
    return gate.decide(data)


def approve(repo, approved):
    (repo / ".harness").mkdir(exist_ok=True)
    approval = {"head": h.head(repo) if approved else "0" * 40, "request_id": "r", "reply_id": "reply-1"}
    (repo / ".harness" / "ledger.json").write_text(json.dumps({"sprints": [], "approval": approval}), encoding="utf-8")


def repository(path, approved, tests=True):
    path.mkdir(parents=True, exist_ok=True)
    h.new_repo(path)
    approve(path, approved)
    if tests:
        (path / "a.test.ts").write_text("", encoding="utf-8")
    return path


def allowed(commands, cwd, shells=SHELLS):
    bad = [(s, c, r) for c in commands for s in shells for r in [decide(c, cwd, s)] if r is not None]
    assert not bad, bad[:4]


def refused_with(commands, cwd, needle, shells=SHELLS):
    bad = [(s, c, r) for c in commands for s in shells for r in [decide(c, cwd, s)] if r is None or needle not in r]
    assert not bad, (len(bad), bad[:4])


def unread(prefixes, cwd, shells=SHELLS):
    """The named test and the pull request behind each prefix are refused because the folder cannot be read."""
    bad = []
    for prefix in prefixes:
        for shell in shells:
            for run, needles in ((NAMED, (SUITE, tails.FOLDER)), (PR, (tails.FOLDER,))):
                reason = decide(prefix + run, cwd, shell)
                if not (reason and all(n in reason for n in needles)):
                    bad.append((shell, prefix + run, reason and reason[-200:]))
    assert not bad, (len(bad), bad[:4])


@functools.lru_cache(maxsize=None)
def world(target_approved):
    """A session repository without test files; inside it the repositories of SPECIAL and `plain`, which hold them and
    carry the opposite approval."""
    session = repository(h.fresh("hk_withdrawn") / "session", not target_approved, tests=False)
    for name in (*SPECIAL, "plain"):
        repository(session / name, target_approved)
    return session


def quoted_cds(name):
    for approved in (True, False):
        session = world(approved)
        targets = (name, f"./{name}", (session / name).as_posix())
        unread([f"{cd} {q}{t}{q}{sep}" for cd in ("cd", "pushd") for t in targets for q, sep in (('"', " && "), ("'", "; "))],
               session)
        unread([f'cd "{t}"\n' for t in targets], session)


def test_withdrawn_a_quoted_folder_with_a_bracket_is_refused():
    quoted_cds("a[id]")


def test_withdrawn_a_quoted_folder_with_braces_is_refused():
    quoted_cds("b{x}")


def test_withdrawn_a_quoted_folder_with_delayed_marks_is_refused():
    quoted_cds("c!x!")


def push_world(name):
    """(push fixture in `name`, session folder around it)."""
    fx = s46.Fx("folders_withdrawn_push")
    parent = h.fresh("hk_withdrawn_push")
    fx.repo.rename(parent / name)
    fx.repo = parent / name
    fx.registry([{"projectId": "proj", "repoRoots": [str(fx.repo)]}])
    repository(parent, False, tests=False)
    return fx, parent


def push_reasons(fx, session, approved, targets):
    """((shell, command, reason), ...) of `git -C <target> push` with the pushed repository `approved` or not and the
    session saying the opposite."""
    fx.ledger["approval"]["head"] = fx.sha if approved else "0" * 40
    fx.save()
    approve(session, not approved)
    state = {"HARNESS_PM_BRIDGE_ROOT": str(fx.pm), "HARNESS_HOOK_STATE": str(fx.pm / "hookstate"),
             "HARNESS_PM_BRIDGE_MESSAGES": str(fx.pm / "state" / "messages.jsonl")}
    before = {key: tails.os.environ.get(key) for key in state}
    tails.os.environ.update(state)
    try:
        commands = [f"git -C {q}{t}{q} {fx.good()[4:]}" for t in targets for q in "\"'"]
        return [(s, c, decide(c, session, s)) for c in commands for s in SHELLS]
    finally:
        for key, value in before.items():
            tails.os.environ.pop(key, None) if value is None else tails.os.environ.update({key: value})


def test_withdrawn_git_c_push_to_a_quoted_special_folder_is_refused():
    for name in SPECIAL:
        fx, session = push_world(name)
        for approved in (True, False):
            rows = push_reasons(fx, session, approved, (name, f"./{name}", fx.repo.as_posix()))
            bad = [(s, c, r and r[-200:]) for s, c, r in rows if not (r and tails.FOLDER in r)]
            assert not bad, (approved, len(bad), bad[:4])


def test_control_git_c_push_to_a_plain_folder_is_judged_for_that_folder():
    fx, session = push_world("plain")
    targets = ("plain", "./plain", fx.repo.as_posix())
    bad = [(s, c, r) for s, c, r in push_reasons(fx, session, True, targets) if r is not None]
    assert not bad, bad[:3]
    bad = [(s, c, r) for s, c, r in push_reasons(fx, session, False, targets) if not (r and UNAPPROVED_PUSH in r)]
    assert not bad, bad[:3]


def top_world(approved):
    """(top, sub): the test files stand in the top folder only; `../other` from the top carries the opposite approval."""
    root = h.fresh("hk_withdrawn_top")
    top = repository(root / "repo", approved)
    (top / "sub").mkdir()
    (top / "x.sh").write_text("cd ../other\n", encoding="utf-8", newline="\n")
    repository(root / "other", not approved, tests=False)
    return top, top / "sub"


def test_withdrawn_the_cd_to_the_top_folder_is_refused():
    for approved in (True, False):
        top, sub = top_world(approved)
        prefixes = [TOP + sep for sep in (" && ", "; ", "\n")]
        unread(prefixes, sub)
        bad = [(s, p, r) for p in prefixes for s in SHELLS for r in [decide(p + PR, top, s)]
               if not (r and tails.FOLDER in r)]
        assert not bad, bad[:3]  # from the top folder itself too


def test_withdrawn_the_b258_moves_behind_the_top_cd_are_refused():
    moves = (". ./x.sh; ", ".(gcm -Verb Set -Noun Location) ../other; ", "command cd ../other; ")
    for approved in (True, False):
        _top, sub = top_world(approved)
        unread([f"{TOP}; {move}" for move in moves], sub)


def test_control_without_a_cd_and_after_a_plain_cd_the_folder_is_judged_as_before():
    for approved in (True, False):
        session = world(approved)
        refused_with((NAMED,), session, SUITE)  # the session folder holds no test file
        allowed((NAMED,), session / "plain")
        for cd in ("", "cd plain && ", "cd plain; ", "cd plain\n", 'cd "plain"; ', "cd ./plain; "):
            folder_ = session if cd else session / "plain"
            if cd:
                allowed((cd + NAMED,), folder_)
            if approved:
                allowed((cd + PR,), folder_)
            else:
                refused_with((cd + PR,), folder_, NOT_APPROVED)
        # without a cd the session folder itself is judged, and it says the opposite
        if approved:
            refused_with((PR,), session, NOT_APPROVED)
        else:
            allowed((PR,), session)


def test_kept_a_session_folder_with_a_percent_or_a_backtick_is_a_known_folder():
    for name in ("p%V%q", "p`v`q", "50%"):
        real = h.fresh("hk_withdrawn_kept") / name
        (real / "sub").mkdir(parents=True)
        for folder_ in (real, real / "sub"):
            (folder_ / "a.test.ts").write_text("", encoding="utf-8")
        allowed((NAMED, f"cd sub && {NAMED}"), real)


def test_kept_the_value_of_a_common_parameter_is_not_the_folder_of_cd():
    """Only `Stop` holds s.test.ts, only `sub` holds a.test.ts."""
    cwd = h.fresh("hk_withdrawn_common")
    (cwd / "sub").mkdir()
    (cwd / "Stop").mkdir()
    (cwd / "sub" / "a.test.ts").write_text("", encoding="utf-8")
    (cwd / "Stop" / "s.test.ts").write_text("", encoding="utf-8")
    after = ("cd sub -ErrorAction Stop", "Set-Location sub -ea Stop")
    allowed([f"{cd}; {NAMED}" for cd in after], cwd, ("powershell",))
    every = (*after, "Set-Location -ErrorAction Stop sub", "Set-Location -ErrorAction Stop -Path sub")
    refused_with([f"{cd}; npx vitest run s.test.ts" for cd in every], cwd, SUITE, ("powershell",))


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals(), workers=4))
