"""S40 tests: the push gate (rules_gate._ledger_problems) checks the sprint whose `branch` equals the checked-out
branch, and falls back to the first unclosed sprint when no sprint names the branch or HEAD is detached.
Written from the acceptance criteria. All state is temp (temp git repo, temp ledger file).
Run: C:\\Python314\\python.exe -I tests/test_s40_push_gate_branch.py"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import hv2  # noqa: E402

HOOKS = hv2.SRC / "harness" / "hooks"


def load(name, path):
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def g(cwd, *a):
    r = subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, (a, r.stderr)
    return r.stdout.strip()


def mk_repo(name):
    p = hv2.fresh(name)
    g(p, "init", "-q", "-b", "main")
    g(p, "config", "user.email", "t@t")
    g(p, "config", "user.name", "t")
    (p / "a.txt").write_text("x\n", encoding="utf-8", newline="\n")
    g(p, "add", ".")
    g(p, "commit", "-q", "-m", "init")
    return p


def task(tid, state):
    return {"id": tid, "title": "t " + tid, "criteria": [], "run": "", "risk": "local", "journey": False, "state": state,
            "commits": [], "verify": None, "review": None, "routing": None, "tokens": None}


def sprint(sid, branch, tasks, state="open"):
    return {"id": sid, "title": "s " + sid, "branch": branch, "state": state, "opened": "2026-11-12T00:00:00+02:00",
            "tasks": tasks}


def ledger_problems(repo, sprints, approval=None):
    led = repo / "ledger.json"
    led.write_text(json.dumps({"sprints": sprints, "approval": approval, "events": []}), encoding="utf-8", newline="\n")
    rg = load("rules_gate_mod", HOOKS / "rules_gate.py")
    return rg._ledger_problems(str(repo), led)


def outgoing_ledger_problems(repo, sprints):
    """Exercise the real outgoing-push authorization path with a valid local GPT-PM receipt."""
    head = g(repo, "rev-parse", "HEAD")
    project = "s40-outgoing-fixture"
    request_id = "11111111-2222-4333-8444-555555555555"
    reply_id = "s40-reply"
    harness_tools = repo / ".harness-tools"
    harness_tools.mkdir(exist_ok=True)
    shutil.copy2(hv2.TOOLS / "ledger.py", harness_tools / "ledger.py")
    harness_dir = repo / ".harness"
    harness_dir.mkdir(exist_ok=True)
    ledger_path = harness_dir / "ledger.json"
    ledger_path.write_text(json.dumps({
        "project": project,
        "approval": {"head": head, "request_id": request_id, "reply_id": reply_id},
        "sprints": sprints,
        "events": [],
    }), encoding="utf-8", newline="\n")
    # Temporary PM Bridge root (registry and message log), never the real one.
    pm = hv2.fresh(repo.name + "-pm")
    (pm / "config").mkdir()
    (pm / "state").mkdir()
    common = g(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    (pm / "config" / "projects.json").write_text(json.dumps(
        {"projects": [{"projectId": project, "repoRoots": [str(Path(common).parent)]}]}), encoding="utf-8")
    url = g(repo, "remote", "get-url", "origin")
    target = g(repo, "ls-remote", url, "refs/heads/main").split()[0]
    base = g(repo, "merge-base", head, target)
    sprint_id = next(s["id"] for s in sprints if s["branch"] == "feat/mine")
    messages_path = pm / "state" / "messages.jsonl"
    records = [
        {"direction": "outbound", "reviewRequestId": request_id, "project": project,
         "text": f"HEAD: {head}\nHARNESS_REVIEW_SCOPE: SPRINT {sprint_id}\nBASE: {base}\nTARGET: {target}"},
        {"direction": "inbound", "reviewRequestId": request_id, "project": project,
         "correlated": True, "replyId": reply_id, "text": f"APPROVE\nHEAD: {head}"},
    ]
    messages_path.write_text("".join(json.dumps(record) + "\n" for record in records),
                             encoding="utf-8", newline="\n")
    previous = {k: os.environ.pop(k, None) for k in ("HARNESS_PM_BRIDGE_ROOT", "HARNESS_LEDGER")}
    os.environ["HARNESS_PM_BRIDGE_ROOT"] = str(pm)
    try:
        rg = load("rules_gate_outgoing_mod", HOOKS / "rules_gate.py")
        problems = rg.push_problems(str(repo), args=(
            "--no-follow-tags", "--recurse-submodules=no", url, f"{head}:refs/heads/feat/mine"))
    finally:
        os.environ.pop("HARNESS_PM_BRIDGE_ROOT", None)
        os.environ.update({k: v for k, v in previous.items() if v is not None})
    assert problems is not None, "outgoing push path unexpectedly found no harness ledger"
    return problems


def setup_outgoing_repo(name):
    repo = mk_repo(name)
    g(repo, "checkout", "-q", "-b", "feat/mine")
    remote = hv2.fresh(name + "-remote")
    g(remote, "init", "-q", "--bare", "-b", "main")
    url = remote.resolve().as_uri()
    g(repo, "remote", "add", "origin", url)
    g(repo, "push", "-q", "origin", "main")
    return repo


def sprint_text(problems):
    return " | ".join(p for p in problems if "neither verified/done nor explicitly blocked" in p)


def test_branch_sprint_decides_not_first_unclosed():
    repo = mk_repo("s40a")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    sprints = [sprint("M2", "sprint/m2", [task("M2.03", "implemented")]),
               sprint("MINE", "feat/mine", [task("MINE.1", "verified")])]
    assert sprint_text(ledger_problems(repo, sprints)) == ""


def test_branch_sprint_with_open_task_blocks():
    repo = mk_repo("s40b")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    sprints = [sprint("M2", "sprint/m2", [task("M2.03", "verified")]),
               sprint("MINE", "feat/mine", [task("MINE.1", "implemented")])]
    t = sprint_text(ledger_problems(repo, sprints))
    assert "sprint MINE" in t and "MINE.1" in t and "M2" not in t.replace("MINE", "")


def test_same_named_tag_does_not_make_branch_sprint_fall_back():
    repo = mk_repo("s40n")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    g(repo, "tag", "feat/mine")
    head = g(repo, "rev-parse", "HEAD")
    sprints = [sprint("M2", "sprint/m2", [task("M2.03", "verified")]),
               sprint("MINE", "feat/mine", [task("MINE.1", "implemented")])]
    approval = {"head": head, "request_id": "r-tag"}

    problems = ledger_problems(repo, sprints, approval)

    assert "sprint MINE" in sprint_text(problems) and "MINE.1" in sprint_text(problems), problems


def test_unknown_branch_falls_back_to_first_unclosed():
    repo = mk_repo("s40c")
    g(repo, "checkout", "-q", "-b", "feat/other")
    sprints = [sprint("M2", "sprint/m2", [task("M2.03", "implemented")]),
               sprint("MINE", "feat/mine", [task("MINE.1", "verified")])]
    t = sprint_text(ledger_problems(repo, sprints))
    assert "sprint M2" in t and "M2.03" in t


def test_detached_head_falls_back_to_first_unclosed():
    repo = mk_repo("s40d")
    g(repo, "checkout", "-q", "--detach", "HEAD")
    sprints = [sprint("M2", "sprint/m2", [task("M2.03", "implemented")]),
               sprint("MINE", "feat/mine", [task("MINE.1", "verified")])]
    assert "sprint M2" in sprint_text(ledger_problems(repo, sprints))


def test_symbolic_ref_error_refuses_instead_of_falling_back():
    repo = mk_repo("s40l")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    sprints = [sprint("M2", "sprint/m2", [task("M2.03", "verified")]),
               sprint("MINE", "feat/mine", [task("MINE.1", "implemented")])]
    approval = {"head": g(repo, "rev-parse", "HEAD"), "request_id": "r1"}
    led = repo / "ledger.json"
    led.write_text(json.dumps({"sprints": sprints, "approval": approval, "events": []}),
                   encoding="utf-8", newline="\n")
    rg = load("rules_gate_mod", HOOKS / "rules_gate.py")
    agentio = importlib.import_module("_agentio")
    run_git = agentio.run_git

    def fail_symbolic_ref(args, *pos, **kwargs):
        if args == ["symbolic-ref", "-q", "HEAD"]:
            return subprocess.CompletedProcess(args, 128, "", "fatal: simulated Git failure")
        return run_git(args, *pos, **kwargs)

    agentio.run_git = fail_symbolic_ref
    try:
        problems = rg._ledger_problems(str(repo), led)
    finally:
        agentio.run_git = run_git

    assert any("cannot determine checked-out branch" in problem and "simulated Git failure" in problem
               for problem in problems), problems


def test_symbolic_ref_malformed_result_refuses_instead_of_falling_back():
    malformed_results = [
        (0, "", ""),
        (1, "feat/mine", ""),
        (0, "bad branch", ""),
        (0, " feat/mine ", ""),
        (0, "feat/mine\nother/branch\n", ""),
    ]
    for index, (returncode, stdout, stderr) in enumerate(malformed_results):
        repo = mk_repo(f"s40m{index}")
        g(repo, "checkout", "-q", "-b", "feat/mine")
        sprints = [sprint("M2", "sprint/m2", [task("M2.03", "verified")]),
                   sprint("MINE", "feat/mine", [task("MINE.1", "implemented")])]
        approval = {"head": g(repo, "rev-parse", "HEAD"), "request_id": "r1"}
        led = repo / "ledger.json"
        led.write_text(json.dumps({"sprints": sprints, "approval": approval, "events": []}),
                       encoding="utf-8", newline="\n")
        rg = load("rules_gate_mod", HOOKS / "rules_gate.py")
        agentio = importlib.import_module("_agentio")
        run_git = agentio.run_git
        result = subprocess.CompletedProcess(
            ["symbolic-ref", "-q", "HEAD"], returncode, stdout, stderr)

        def fail_symbolic_ref(args, *pos, **kwargs):
            if args == ["symbolic-ref", "-q", "HEAD"]:
                return result
            return run_git(args, *pos, **kwargs)

        agentio.run_git = fail_symbolic_ref
        try:
            problems = rg._ledger_problems(str(repo), led)
        finally:
            agentio.run_git = run_git

        assert any("cannot determine checked-out branch" in problem.lower() for problem in problems), problems


def test_checkout_shorthand_symbolic_ref_is_rejected_before_fallback():
    repo = mk_repo("s40o")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    g(repo, "checkout", "-q", "main")
    sprints = [sprint("M2", "sprint/m2", [task("M2.03", "verified")]),
               sprint("MINE", "feat/mine", [task("MINE.1", "implemented")])]
    approval = {"head": g(repo, "rev-parse", "HEAD"), "request_id": "r-shorthand"}
    led = repo / "ledger.json"
    led.write_text(json.dumps({"sprints": sprints, "approval": approval, "events": []}),
                   encoding="utf-8", newline="\n")
    rg = load("rules_gate_mod", HOOKS / "rules_gate.py")
    agentio = importlib.import_module("_agentio")
    run_git = agentio.run_git

    def symbolic_ref_returns_checkout_shorthand(args, *pos, **kwargs):
        if args == ["symbolic-ref", "-q", "HEAD"]:
            return subprocess.CompletedProcess(args, 0, "@{-1}\n", "")
        return run_git(args, *pos, **kwargs)

    agentio.run_git = symbolic_ref_returns_checkout_shorthand
    try:
        problems = rg._ledger_problems(str(repo), led)
    finally:
        agentio.run_git = run_git

    assert any("cannot determine checked-out branch" in problem.lower() for problem in problems), problems


def test_closed_branch_sprint_is_ignored():
    repo = mk_repo("s40e")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    sprints = [sprint("M2", "sprint/m2", [task("M2.03", "implemented")]),
               sprint("MINE", "feat/mine", [task("MINE.1", "verified")], state="closed")]
    assert "sprint M2" in sprint_text(ledger_problems(repo, sprints))


def test_non_dict_sprint_entries_do_not_crash():
    repo = mk_repo("s40f")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    sprints = ["junk", None, 7, sprint("M2", "sprint/m2", [task("M2.03", "implemented")]),
               sprint("MINE", "feat/mine", [task("MINE.1", "verified")])]
    assert sprint_text(ledger_problems(repo, sprints)) == ""
    sprints = ["junk", None]
    assert sprint_text(ledger_problems(repo, sprints)) == ""


def test_selected_sprint_with_non_list_tasks_fails_closed():
    repo = mk_repo("s40p")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    sprints = [sprint("MINE", "feat/mine", None)]
    approval = {"head": g(repo, "rev-parse", "HEAD"), "request_id": "r-tasks-none"}

    problems = ledger_problems(repo, sprints, approval)

    assert any("sprint MINE has invalid tasks: expected a list" in p for p in problems), problems


def test_selected_sprint_without_tasks_key_fails_closed():
    repo = mk_repo("s40r")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    selected = sprint("MINE", "feat/mine", [])
    selected.pop("tasks")
    approval = {"head": g(repo, "rev-parse", "HEAD"), "request_id": "r-tasks-missing"}

    problems = ledger_problems(repo, [selected], approval)

    assert any("sprint MINE has invalid tasks: expected a list" in p for p in problems), problems


def test_selected_sprint_with_scalar_task_fails_closed():
    repo = mk_repo("s40q")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    sprints = [sprint("MINE", "feat/mine", ["not-a-task-object"])]
    approval = {"head": g(repo, "rev-parse", "HEAD"), "request_id": "r-task-scalar"}

    problems = ledger_problems(repo, sprints, approval)

    assert any("expected each task to be an object" in p for p in problems), problems


def test_empty_branch_never_matches_empty_branch_name():
    repo = mk_repo("s40g")
    g(repo, "checkout", "-q", "--detach", "HEAD")
    sprints = [sprint("M2", "sprint/m2", [task("M2.03", "implemented")]),
               sprint("NOB", "", [task("NOB.1", "verified")])]
    t = sprint_text(ledger_problems(repo, sprints))
    assert "sprint M2" in t and "NOB" not in t
    sprints[1].pop("branch")
    assert "sprint M2" in sprint_text(ledger_problems(repo, sprints))


def approval_text(problems):
    return " | ".join(p for p in problems if "approval" in p.lower() or "HEAD" in p)


def test_approval_missing_is_still_a_problem_when_branch_sprint_clean():
    repo = mk_repo("s40h")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    sprints = [sprint("M2", "sprint/m2", [task("M2.03", "implemented")]),
               sprint("MINE", "feat/mine", [task("MINE.1", "verified")])]
    assert "no GPT-PM approval" in approval_text(ledger_problems(repo, sprints, None))


def test_approval_bound_to_other_sha_is_a_problem_when_branch_sprint_clean():
    repo = mk_repo("s40i")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    sprints = [sprint("MINE", "feat/mine", [task("MINE.1", "verified")])]
    other = "0123456789abcdef0123456789abcdef01234567"
    t = approval_text(ledger_problems(repo, sprints, {"head": other, "request_id": "r1"}))
    assert "bound to 0123456789ab" in t and "current HEAD" in t


def test_approval_bound_to_head_and_clean_branch_sprint_gives_no_problems():
    repo = mk_repo("s40j")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    head = g(repo, "rev-parse", "HEAD")
    sprints = [sprint("M2", "sprint/m2", [task("M2.03", "implemented")]),
               sprint("MINE", "feat/mine", [task("MINE.1", "done")])]
    assert ledger_problems(repo, sprints, {"head": head, "request_id": "r1"}) == []


def test_blocked_task_in_branch_sprint_is_not_open():
    repo = mk_repo("s40k")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    bt = task("MINE.1", "implemented")
    bt["blocked"] = {"class": "EXTERNAL", "cause": "upstream unavailable", "at": "2026-11-28T10:00:00+02:00"}
    sprints = [sprint("MINE", "feat/mine", [bt])]
    approval = {"head": g(repo, "rev-parse", "HEAD"), "request_id": "11111111-2222-4333-8444-555555555555"}
    assert ledger_problems(repo, sprints, approval) == []


def test_outgoing_push_accepts_canonical_block_with_valid_approval():
    repo = setup_outgoing_repo("s40t")
    blocked = task("MINE.1", "implemented")
    blocked["blocked"] = {"class": "EXTERNAL", "cause": "upstream unavailable",
                          "at": "2026-11-28T10:00:00+02:00"}

    assert outgoing_ledger_problems(repo, [sprint("MINE", "feat/mine", [blocked])]) == []


def test_malformed_block_marker_is_rejected_by_current_and_outgoing_paths():
    sprints = [sprint("MINE", "feat/mine", [task("MINE.1", "implemented")])]
    sprints[0]["tasks"][0]["blocked"] = "false"

    current_repo = mk_repo("s40u")
    g(current_repo, "checkout", "-q", "-b", "feat/mine")
    approval = {"head": g(current_repo, "rev-parse", "HEAD"),
                "request_id": "11111111-2222-4333-8444-555555555555"}
    current_problems = ledger_problems(current_repo, sprints, approval)
    assert any("invalid blocked marker for task MINE.1" in p for p in current_problems), current_problems

    outgoing_repo = setup_outgoing_repo("s40v")
    outgoing_problems = outgoing_ledger_problems(outgoing_repo, sprints)
    assert any("invalid blocked marker for task MINE.1" in p for p in outgoing_problems), outgoing_problems


def test_missing_task_collection_is_rejected_by_current_and_outgoing_paths():
    selected = sprint("MINE", "feat/mine", [task("MINE.1", "verified")])
    selected.pop("tasks")

    current_repo = mk_repo("s40w")
    g(current_repo, "checkout", "-q", "-b", "feat/mine")
    approval = {"head": g(current_repo, "rev-parse", "HEAD"),
                "request_id": "11111111-2222-4333-8444-555555555555"}
    current_problems = ledger_problems(current_repo, [selected], approval)
    assert any("sprint MINE has invalid tasks: expected a list" in p for p in current_problems), current_problems

    outgoing_repo = setup_outgoing_repo("s40x")
    outgoing_problems = outgoing_ledger_problems(outgoing_repo, [selected])
    assert any("sprint MINE has invalid tasks: expected a list" in p for p in outgoing_problems), outgoing_problems


def test_ordinary_open_task_is_rejected_by_current_and_outgoing_paths():
    sprints = [sprint("MINE", "feat/mine", [task("MINE.1", "implemented")])]

    current_repo = mk_repo("s40y")
    g(current_repo, "checkout", "-q", "-b", "feat/mine")
    approval = {"head": g(current_repo, "rev-parse", "HEAD"),
                "request_id": "11111111-2222-4333-8444-555555555555"}
    current_problems = ledger_problems(current_repo, sprints, approval)
    assert any("neither verified/done" in p and "MINE.1 (implemented)" in p for p in current_problems), current_problems

    outgoing_repo = setup_outgoing_repo("s40z")
    outgoing_problems = outgoing_ledger_problems(outgoing_repo, sprints)
    assert any("neither verified/done" in p and "MINE.1 (implemented)" in p for p in outgoing_problems), outgoing_problems


def test_string_false_blocked_marker_does_not_skip_open_task():
    repo = mk_repo("s40s")
    g(repo, "checkout", "-q", "-b", "feat/mine")
    open_task = task("MINE.1", "implemented")
    open_task["blocked"] = "false"
    sprints = [sprint("MINE", "feat/mine", [open_task])]
    approval = {"head": g(repo, "rev-parse", "HEAD"), "request_id": "r-blocked"}

    problems = ledger_problems(repo, sprints, approval)

    assert any("invalid blocked marker for task MINE.1" in p for p in problems), problems


def main():
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception:  # noqa: BLE001
                fails += 1
                print("FAIL", name)
                traceback.print_exc()
    print("failed:", fails)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
