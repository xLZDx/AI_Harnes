"""HK-NODERUN-2: how the push gate reads main / master of the remote.

Expected results come from the task's acceptance criteria. The fixture (repository, local bare remote, ledger and PM
Bridge log) is `Fx` of tests/test_s46_source_rules_gate.py; the gate's `decide` is called in process so that its git
calls can be counted and replaced."""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


s46 = _load("push_remote_s46", Path(__file__).resolve().parent / "test_s46_source_rules_gate.py")
h = s46.h
for key in ("HARNESS_LEDGER", "HARNESS_SKIP_APPROVAL"):
    os.environ.pop(key, None)
HOOKS = s46.GATE.parent
sys.path.insert(0, str(HOOKS))
agentio = _load("_agentio", HOOKS / "_agentio.py")
gate = _load("push_remote_rules_gate", s46.GATE)

UNREADABLE = "cannot be read as exactly one ref"
NEITHER = "both main and master"
EXTRA = "refs/heads/x/refs/heads/main"


def decide(fx, answer=None):
    """(deny reason or None, git calls that asked the remote). `answer`: (code, text) given instead of the remote's."""
    asked, real = [], agentio.run_git

    def run_git(args, cwd=None, timeout=None):
        if "ls-remote" in args:
            asked.append(list(args))
            if answer is not None:
                return subprocess.CompletedProcess(["git", *args], answer[0], answer[1], "simulated")
        return real(args, cwd=cwd, timeout=timeout)

    state = {"HARNESS_PM_BRIDGE_ROOT": str(fx.pm), "HARNESS_HOOK_STATE": str(fx.pm / "hookstate"),
             "HARNESS_PM_BRIDGE_MESSAGES": str(fx.pm / "state" / "messages.jsonl")}
    before = {key: os.environ.get(key) for key in state}
    os.environ.update(state)
    agentio.run_git = run_git
    try:
        reason = gate.decide({"tool_name": "Bash", "cwd": str(fx.repo), "tool_input": {"command": fx.good()}})
    finally:
        agentio.run_git = real
        for key, value in before.items():
            os.environ.pop(key, None) if value is None else os.environ.update({key: value})
    return reason, asked


def publish(fx, sha, ref):
    s46._ok(h.git(fx.repo, "push", "-q", "--no-verify", fx.url, f"{sha}:{ref}"))


def default_branch(fx, ref):
    s46._ok(h.git(fx.bare, "symbolic-ref", "HEAD", ref))


def two_primaries(name):
    """master at the base (the sprint's start), main one commit of its own; the remote's HEAD is master."""
    fx = s46.Fx(name)
    s46._ok(h.git(fx.repo, "checkout", "-q", "master"))
    main_tip = h.commit(fx.repo, "m.py", "m = 1\n", "main only")
    publish(fx, main_tip, "refs/heads/main")
    s46._ok(h.git(fx.repo, "checkout", "-q", s46.BRANCH))
    return fx, main_tip


def allowed_with_one_question(fx):
    reason, asked = decide(fx)
    assert reason is None, reason
    assert len(asked) == 1, asked


def refused_with_one_question(fx, needle):
    reason, asked = decide(fx)
    assert reason and needle in reason, reason
    assert len(asked) == 1, asked


def test_c1_a_remote_with_only_master_is_asked_once():
    fx = s46.Fx("push_only_master")
    allowed_with_one_question(fx)


def test_c1_a_remote_with_only_main_is_asked_once():
    fx = s46.Fx("push_only_main")
    publish(fx, fx.base, "refs/heads/main")
    default_branch(fx, "refs/heads/main")
    s46._ok(h.git(fx.bare, "update-ref", "-d", "refs/heads/master"))
    allowed_with_one_question(fx)


def test_c1_with_main_and_master_the_default_branch_decides_in_one_question():
    fx, main_tip = two_primaries("push_two")
    allowed_with_one_question(fx)  # HEAD -> master, the request names the master tip
    default_branch(fx, "refs/heads/main")
    refused_with_one_question(fx, "is not the live refs/heads/main tip")
    fx.messages(request=fx.request_text(target=main_tip))
    allowed_with_one_question(fx)


def test_c1_a_default_branch_that_is_neither_is_refused():
    fx, _ = two_primaries("push_neither")
    publish(fx, fx.base, "refs/heads/dev")
    default_branch(fx, "refs/heads/dev")
    refused_with_one_question(fx, NEITHER)


def test_c1_a_default_branch_that_does_not_exist_is_refused():
    fx, _ = two_primaries("push_dangling")
    default_branch(fx, "refs/heads/gone")
    refused_with_one_question(fx, NEITHER)


def test_c1_an_extra_ref_ending_in_main_does_not_disturb_a_remote_with_only_master():
    fx = s46.Fx("push_extra_one")
    publish(fx, fx.sha, EXTRA)
    allowed_with_one_question(fx)


def test_c1_an_extra_ref_ending_in_main_does_not_disturb_main_and_master():
    fx, _ = two_primaries("push_extra_two")
    publish(fx, fx.sha, EXTRA)
    allowed_with_one_question(fx)


def test_c2_a_used_up_budget_at_the_remote_says_that_the_time_ran_out():
    fx = s46.Fx("push_late")
    reason, asked = decide(fx, (124, ""))
    assert asked and reason and "ran out of time" in reason, reason
    assert "default branch" not in reason and UNREADABLE not in reason, reason


def test_c3_every_other_failed_or_unreadable_answer_is_refused_as_before():
    fx = s46.Fx("push_bad")
    row = f"{fx.base}\trefs/heads/master\n"
    answers = {"code 128": (128, ""), "code 127": (127, ""), "code 1 with a good row": (1, row),
               "empty": (0, ""), "no main or master row": (0, f"{fx.base}\trefs/heads/dev\n"),
               "only the extra ref": (0, f"{fx.base}\t{EXTRA}\n"),
               "id that is not hexadecimal": (0, "z" * 40 + "\trefs/heads/master\n"),
               "short id": (0, fx.base[:12] + "\trefs/heads/master\n"),
               "row without a ref": (0, fx.base + "\n")}
    control, _ = decide(fx, (0, row))
    assert control is None, control  # the replaced answer is really what the gate reads
    bad = []
    for label, answer in answers.items():
        reason, _ = decide(fx, answer)
        if not (reason and UNREADABLE in reason):
            bad.append((label, reason))
    assert not bad, bad


def test_c3_the_push_budget_stays_below_the_client_limit_of_30_seconds():
    assert 0 < gate.PUSH_BUDGET_S < 30, gate.PUSH_BUDGET_S


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals()))
