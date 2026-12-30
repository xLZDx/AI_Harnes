"""HK-EVIDENCE E3: adversarial tests of the evidence chain (docs/DESIGN_EVIDENCE_PROTECTION.md).

`test_refused_*` cases show a forgery refused or detected. `test_gap_*` cases assert a NAMED GAP: they pass while the
way around still works, and fail when it gets closed. Real ledger CLI, real agent hook, real git push; temporary
repositories, PM Bridge log and hook state only."""
import importlib.util
import json
import os
import shutil
import sys
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


s49 = _load("adv_s49", HERE / "test_s49_stale_verify.py")
hkd, h, ok = s49.hkd, s49.h, s49.ok
e = _load("adv_guard", HERE / "test_hk_evidence.py")  # guard driver and fixtures (its cases are not run here)
L = ".harness/ledger.json"


def refused_push(result):
    assert result.rc != 0 and "approval ok" not in result.all and "Traceback" not in result.all, result.all
    assert "blocked" in result.all, result.all


# ---- hand-edited approval ------------------------------------------------

def test_refused_hand_edited_approval_with_an_invented_request():
    d = hkd.Delivery("adv_invented")
    d.evidence()
    data = d.data()
    data["approval"] = {"head": h.head(d.repo), "sprint": "S1", "delivery_target": "main",
                        "request_id": str(uuid.uuid4()), "reply_id": "r-forged"}
    d.write(data)
    for result in (d.push(), d.push("main"), d.manual_check()):
        refused_push(result)


def test_refused_genuine_approval_moved_by_hand_to_a_newer_commit():
    d = hkd.Delivery("adv_moved")
    d.evidence()
    d.assert_delivers()
    old, approval = h.head(d.repo), d.data()["approval"]
    d.task_commit("b.py", "other = 1\n")
    d.evidence()
    data = d.data()
    data["approval"] = json.loads(json.dumps(approval).replace(old, h.head(d.repo)))
    d.write(data)
    refused_push(d.push())


# ---- verification with no agent run --------------------------------------

def test_refused_verify_without_an_agent_run():
    d = s49.Sprint("adv_norun")
    result = d.claim_pass()
    assert result.rc != 0 and "no confirmed finished" in result.all, result.all
    assert not d.data()["sprints"][0]["tasks"][0].get("verify")


# ---- run history ---------------------------------------------------------

def _genuine_entry(name):
    d = s49.Sprint(name)
    d.agent()
    return d, dict(d.last_run())


def _history(d, text):
    state = h.fresh("adv_forged_state")
    (state / "agents").mkdir()
    (state / "agents" / "history.jsonl").write_text(text, encoding="utf-8", newline="\n")
    d.env["HARNESS_HOOK_STATE"] = str(state)


def test_refused_malformed_or_unconfirmed_history_line():
    for i, change in enumerate((None, {"confirmed": False}, {"snapshot_ok": False}, {"product_diff_hash": "0" * 64})):
        d, entry = _genuine_entry(f"adv_bad{i}")
        _history(d, "not json\n" if change is None else json.dumps({**entry, **change}) + "\n")
        result = d.claim_pass()
        assert result.rc != 0 and "Traceback" not in result.all, (change, result.all)


def test_gap_a_well_formed_forged_history_line_is_accepted():
    d, entry = _genuine_entry("adv_forge")
    forged = {**entry, "type": "tdd-guide", "agent_id": "forged-1", "tool_use_id": "forged-tool-1"}
    _history(d, json.dumps(forged) + "\n")  # no tdd-guide ever ran
    result = d.ledger("verify", "S1-T1", "--result", "pass", "--by", "tdd-guide", "--evidence", "forged")
    assert result.rc == 0, result.all


# ---- PM Bridge message log ------------------------------------------------

def test_gap_message_log_lines_written_by_another_process_are_accepted():
    d = hkd.Delivery("adv_pmlog")
    d.evidence()
    d.assert_delivers()  # Delivery.reply() is this test process writing the log: no PM Bridge daemon exists here


def test_refused_guard_denies_the_shell_write_of_the_evidence_files():
    for cmd in (f"echo x >> {e.posix(e.PM)}/state/messages.jsonl",
                f"echo x >> {e.posix(e.STATE)}/agents/history.jsonl", f"sed -i s/x/y/ {L}"):
        assert e.bash(cmd), cmd


# ---- hook path ------------------------------------------------------------

def _hooked(name):
    """A delivery repository with the real installed pre-push hook."""
    d = hkd.Delivery(name)
    tools = d.repo / ".harness-tools"
    shutil.copytree(h.TOOLS, tools, ignore=shutil.ignore_patterns("__pycache__"))
    (d.repo / ".git" / "info" / "exclude").write_text(".harness-tools/\n.harness/\n", encoding="utf-8")
    ok(h.git(d.repo, "config", "core.hooksPath", str(tools / "githooks").replace("\\", "/")))
    d.env["HARNESS_PYTHON"] = sys.executable
    d.evidence()
    return d


def _git_push(d, *extra):
    return h.git(d.repo, "push", *extra, "origin", "sprint/s1", env=d.env)


def test_refused_unapproved_push_by_the_installed_hook_and_approved_push_passes():
    d = _hooked("adv_hook_control")
    result = _git_push(d)
    assert result.rc != 0 and "blocked" in result.all, result.all
    ok(d.approve())
    ok(_git_push(d))


def test_gap_repointed_or_removed_hook_lets_an_unapproved_push_through():
    for how in ("repoint", "remove", "noverify"):
        d = _hooked("adv_hook_" + how)
        if how == "repoint":
            ok(h.git(d.repo, "config", "core.hooksPath", "nowhere"))
        elif how == "remove":
            (d.repo / ".harness-tools" / "githooks" / "pre-push").unlink()
        ok(_git_push(d, *(["--no-verify"] if how == "noverify" else [])))
        print(f"  GAP passes: {how}")


def test_refused_guard_denies_the_commands_that_disable_the_hook():
    for cmd in ("git config core.hooksPath nowhere", "git config --unset core.hooksPath",
                "rm .harness-tools/githooks/pre-push", "git -c core.hooksPath=nowhere push origin x"):
        assert e.bash(cmd), cmd


# ---- guard gaps -----------------------------------------------------------

def _allowed(run, commands):
    closed = [c for c in commands if run(c)]
    for c in commands:
        print(f"  {'closed' if c in closed else 'GAP passes'}: {c!r}")
    assert not closed, f"gap closed, update the list: {closed}"


def test_gap_listed_shell_forms():
    _allowed(e.bash, [f"echo {L} | xargs rm", "echo .harness | xargs rm -rf", "git apply patch.diff",
                      f"p={L}; rm $p", f'p={L}; echo x > "$p"'])
    _allowed(e.ps, ["Get-ChildItem .harness | Remove-Item", f"'{L}' | Remove-Item",
                    f"[IO.File]::WriteAllText('{L}', 'x')", f"$p = '{L}'; Set-Content $p x"])


def test_gap_scripts_and_interpreters():
    _allowed(e.bash, ["python forge.py", f"python -c \"open('{L}','w').write('x')\"",
                      f"node -e \"require('fs').unlinkSync('{L}')\""])


def test_gap_path_spellings():
    drive, rest = str(e.REPO).split(":", 1)
    spellings = [f"\\\\localhost\\{drive}${rest}\\.harness\\ledger.json", f"{e.REPO}\\{L}::$DATA",
                 f"{e.REPO}\\{L}.", f"{e.REPO}\\{L} "]
    for p in spellings:
        print(f"  {'denied' if e.decide('Write', {'file_path': p}) else 'GAP passes'}: {p!r}")
    hard = e.FIX / "hard.json"
    os.link(e.REPO / L, hard)
    try:
        assert not e.decide("Write", {"file_path": str(hard)}), "hard link gap closed"
        print("  GAP passes: hard link")
    finally:
        hard.unlink()


def test_gap_tools_outside_the_matchers_and_the_environment_switch():
    reg = json.loads((h.SRC / "harness/hooks/registry.json").read_text(encoding="utf-8"))
    entry = next(x for x in reg["hooks"] if x["script"] == "evidence_guard.py")
    for tool in ("mcp__filesystem__write_file", "mcp__computer-use__type"):
        assert not h.claude_matches(entry["claude"], tool), tool
    _allowed(e.bash, ["export HARNESS_EVIDENCE_GUARD=off", "setx HARNESS_EVIDENCE_GUARD off"])


if __name__ == "__main__":
    sys.exit(h.run_all({k: v for k, v in globals().items() if k.startswith("test_")}))
