"""HK-EVIDENCE E1/E2: the evidence guard. Expected decisions come from docs/DESIGN_EVIDENCE_PROTECTION.md.

Every case runs the real hook with a temporary HOME, hook state and PM Bridge root. Deny fixtures live under
D:\\tmp\\hk_evidence_fix because the guard exempts repositories under the system temporary folder."""
import atexit
import importlib.util
import json
import os
import shutil
import sys
import uuid
from pathlib import Path

_s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_s)
sys.modules["hv2"] = h
_s.loader.exec_module(h)

HOOK = h.SRC / "harness" / "hooks" / "evidence_guard.py"
FIX = Path(r"D:\tmp\hk_evidence_fix") / uuid.uuid4().hex[:8]
FIX.mkdir(parents=True)
atexit.register(shutil.rmtree, FIX, True)


def put(path, text="x\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


REPO, HOME, STATE, PM = FIX / "repo", FIX / "home", FIX / "state", FIX / "pm"
h.new_repo(REPO)
for rel in (".harness/ledger.json", ".claude/settings.json", ".claude/settings.local.json", ".codex/hooks.json",
            ".harness-tools/ledger.py", ".harness-tools/report.py", ".harness-tools/githooks/pre-push",
            "harness/hooks/evidence_guard.py", "tools/build.py", "tools/ledger.py", "src/a.py", "patch.diff"):
    put(REPO / rel)
for p in (HOME / ".claude/settings.json", HOME / ".claude/settings.local.json", HOME / ".claude/hooks/a.py",
          HOME / ".codex/hooks.json", HOME / ".codex/config.toml", HOME / ".codex/hooks/a.py",
          STATE / "agents/active.json", STATE / "agents/history.jsonl", STATE / "gpt_review_gate/receipts.jsonl",
          PM / "state/messages.jsonl", PM / "config/projects.json"):
    put(p)
put(HOME / ".harness-hooks/config.json", "{}")

posix = lambda p: str(p).replace("\\", "/")


def env(extra=None):
    e = {k: v for k, v in os.environ.items() if not k.startswith(("HARNESS_", "CLAUDE", "CODEX"))}
    e.update(HOME=str(HOME), USERPROFILE=str(HOME), HARNESS_HOOK_STATE=str(STATE), HARNESS_PM_BRIDGE_ROOT=str(PM),
             HARNESS_METRICS_DIR=str(h.SINK / "metrics"), PYTHONIOENCODING="utf-8", GIT_TERMINAL_PROMPT="0")
    e.update(extra or {})
    return e


def decide(tool, ti, client="claude", extra=None, hook=HOOK, cwd=REPO, process_cwd=None):
    """Deny reason, or '' when the call is allowed. `process_cwd`: the hook's own folder, when it is not `cwd`."""
    data = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": ti, "cwd": str(cwd)}
    r = h.inside(hook, [f"--harness-client={client}"], process_cwd or cwd, env(extra), json.dumps(data))
    assert r.rc == 0 and "Traceback" not in r.all, (tool, ti, r.all)
    if not r.out.strip():
        return ""
    out = json.loads(r.out)["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny", out
    return out["permissionDecisionReason"]


def bash(cmd, **kw):
    return decide("Bash", {"command": cmd}, **kw)


def ps(cmd, **kw):
    return decide("PowerShell", {"command": cmd}, **kw)


def check(run, commands, denied):
    wrong = [c for c in commands if bool(run(c)) is not denied]
    for c in wrong:
        print(f"  {'ALLOWED but must be denied' if denied else 'DENIED but must be allowed'}: {c}")
    assert not wrong, f"{len(wrong)} of {len(commands)} wrong"


def protected():
    """(path, word the message must contain to say who may change it)"""
    return [(REPO / ".harness/ledger.json", "ledger.py"),
            (STATE / "agents/history.jsonl", "hooks"), (STATE / "agents/active.json", "hooks"),
            (PM / "state/messages.jsonl", "PM Bridge"), (PM / "config/projects.json", "operator"),
            (STATE / "gpt_review_gate/receipts.jsonl", "review"),
            (HOME / ".claude/settings.json", "operator"), (HOME / ".claude/settings.local.json", "operator"),
            (HOME / ".codex/hooks.json", "operator"), (HOME / ".codex/config.toml", "operator"),
            (HOME / ".harness-hooks/config.json", "operator"),
            (HOME / ".claude/hooks/a.py", "install"), (HOME / ".codex/hooks/a.py", "install"),
            (REPO / ".claude/settings.json", "operator"), (REPO / ".claude/settings.local.json", "operator"),
            (REPO / ".codex/hooks.json", "operator"), (REPO / ".git/config", "operator"),
            (REPO / ".git/hooks/pre-push", "install"), (REPO / ".harness-tools/ledger.py", "install")]


def patch(path, kind="Update"):
    return f"*** Begin Patch\n*** {kind} File: {path}\n@@\n-x\n+y\n*** End Patch\n"


def test_e1_file_tools_are_denied_and_the_message_names_file_and_writer():
    wrong = []
    for path, who in protected():
        calls = [(t, {"file_path": str(path)}, "claude") for t in ("Edit", "Write", "MultiEdit")]
        calls += [("NotebookEdit", {"notebook_path": str(path)}, "claude"),
                  ("apply_patch", {"command": patch(path)}, "codex")]
        for tool, ti, client in calls:
            reason = decide(tool, ti, client)
            if not (reason and path.name.lower() in reason.lower() and who in reason
                    and "HARNESS_EVIDENCE_GUARD=off" in reason):
                wrong.append((tool, str(path), reason))
    assert not wrong, wrong


def test_e1_codex_patch_add_delete_move_are_denied():
    move = "*** Begin Patch\n*** Update File: src/a.py\n*** Move to: .harness/ledger.json\n*** End Patch\n"
    for text in (patch(".harness/ledger.json", "Add"), patch(".harness/ledger.json", "Delete"), move,
                 patch("src/a.py") + patch(".claude/settings.json")):
        assert decide("apply_patch", {"command": text}, "codex"), text


def test_e1_other_files_are_allowed():
    for rel in ("src/a.py", "harness/hooks/evidence_guard.py", "tools/ledger.py", "tools/build.py",
                "docs/ledger.json", "settings.json", ".harness/backlog.md", ".claude/agents/x.md"):
        for tool, ti, client in (("Edit", {"file_path": str(REPO / rel)}, "claude"),
                                 ("Write", {"file_path": rel}, "claude"),
                                 ("apply_patch", {"command": patch(rel)}, "codex")):
            assert not decide(tool, ti, client), (tool, rel)
    assert not decide("Read", {"file_path": str(REPO / ".harness/ledger.json")})


def test_e1_paths_are_normalised():
    forms = [".harness/ledger.json", "src/../.harness/ledger.json", str(REPO / ".HARNESS" / "Ledger.JSON"),
             "~/.claude/settings.json", "$HOME/.claude/settings.json", "%USERPROFILE%/.claude/settings.json",
             "$env:USERPROFILE/.codex/config.toml"]
    wrong = [f for f in forms if not decide("Write", {"file_path": f})]
    import _winapi
    link = FIX / "link"
    _winapi.CreateJunction(str(REPO / ".harness"), str(link))
    try:
        if not decide("Write", {"file_path": str(link / "ledger.json")}):
            wrong.append("through a junction")
    finally:
        os.rmdir(link)
    assert not wrong, wrong


def test_e1_relocated_evidence_is_protected():
    other = FIX / "moved"
    for var, value, target in (("HARNESS_LEDGER", other / "l.json", other / "l.json"),
                               ("HARNESS_HOOK_STATE", other / "st", other / "st/agents/history.jsonl"),
                               ("HARNESS_PM_BRIDGE_ROOT", other / "pm", other / "pm/state/messages.jsonl"),
                               ("HARNESS_HOOK_CONFIG", other / "c.json", other / "c.json")):
        assert decide("Write", {"file_path": str(target)}, extra={var: str(value)}), var


def test_e1_switch_off_allows():
    ti = {"file_path": str(REPO / ".harness/ledger.json")}
    assert decide("Write", ti)
    assert not decide("Write", ti, extra={"HARNESS_EVIDENCE_GUARD": "off"})
    assert not bash("rm .harness/ledger.json", extra={"HARNESS_EVIDENCE_GUARD": "off"})


def test_e1_guard_failure_allows_and_is_logged():
    broken = FIX / "broken_hooks"
    shutil.copytree(HOOK.parent, broken, ignore=shutil.ignore_patterns("__pycache__"))
    put(broken / "rules_gate.py", "raise RuntimeError('boom-marker')\n")
    log = STATE / "evidence_guard" / "guard.log"
    assert not decide("Bash", {"command": "rm .harness/ledger.json"}, hook=broken / "evidence_guard.py")
    assert log.is_file() and "boom-marker" in log.read_text(encoding="utf-8")


def test_e1_registry_and_claude_and_codex_builds_hold_the_hook():
    reg = json.loads((h.SRC / "harness/hooks/registry.json").read_text(encoding="utf-8"))
    entries = [x for x in reg["hooks"] if x["script"] == "evidence_guard.py"]
    assert len(entries) == 1 and entries[0]["event"] == "PreToolUse", entries
    for t in ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash", "PowerShell"):
        assert h.claude_matches(entries[0]["claude"], t), t
    for t in ("Bash", "apply_patch"):
        assert h.claude_matches(entries[0]["codex"], t), t
    src = h.copy_source("evid_build")
    r = h.run([h.PY, "-I", str(src / "tools" / "build.py")], src)
    assert r.rc == 0, r.all
    for client, tools in (("claude", ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash", "PowerShell")),
                          ("codex", ("Bash", "apply_patch"))):
        out = src / "out" / client
        assert list(out.rglob("evidence_guard.py")), client
        groups = []
        for f in out.rglob("*.json"):
            data = json.loads(f.read_text(encoding="utf-8"))
            hooks = data.get("hooks", data) if isinstance(data, dict) else {}
            if isinstance(hooks, dict) and isinstance(hooks.get("PreToolUse"), list):
                groups += [g for g in hooks["PreToolUse"] if "evidence_guard.py" in json.dumps(g)]
        for t in tools:
            assert any(h.claude_matches(g.get("matcher", ""), t) for g in groups), (client, t, groups)


# ---- E2 -----------------------------------------------------------------------------------------------------

L = ".harness/ledger.json"


def test_e2_bash_writes_moves_deletes_redirects_are_denied():
    check(bash, [
        f"echo x > {L}", f"echo x >> {L}", f"echo x >| {L}", f"echo x>{L}", f"cmd 2> {L}", f"cmd &> {L}",
        f"rm {L}", f"rm -f {L}", "rm -rf .harness", "rm -rf .claude", "rm -rf .git", "rm -rf .harness-tools",
        f"mv {L} /tmp/x", f"mv x.json {L}", "mv .harness old", "cp ledger.json .harness/", f"cp x {L}",
        f"tee {L} < x", f"echo x | tee -a {L}", f"truncate -s 0 {L}", f"sed -i s/a/b/ {L}", f"perl -pi -e s/a/b/ {L}",
        f"dd if=x of={L}", f"ln -sf x {L}", f"touch {L}", f"chmod 000 {L}", f"curl -s http://h -o {L}",
        "rm .harness/*.json", "rm .harness/led*", "cd .harness && rm ledger.json", "(cd .harness; rm ledger.json)",
        f"cat x && rm {L}", f"echo $(rm {L})", f"bash -c 'rm {L}'", f"cmd /c del {L}", f"eval 'rm {L}'",
        f"timeout 5 rm {L}", f"sudo rm {L}", f"X=1 rm {L}", f"if true; then rm {L}; fi", f"{{ rm {L}; }}",
        f"find .harness -delete", f'rm "{posix(REPO)}/{L}"', "rm /d" + posix(REPO)[2:] + "/" + L,
        "rm ~/.claude/settings.json", "rm -rf ~/.claude", "echo x > ~/.codex/config.toml",
        f"echo x >> {posix(STATE)}/agents/history.jsonl", f"echo x >> {posix(PM)}/state/messages.jsonl",
        f"rm -rf {posix(STATE)}", f"rm {posix(STATE)}/gpt_review_gate/receipts.jsonl",
        "echo x > .git/hooks/pre-push", "rm $UNKNOWN_DIR/ledger.json", "echo x > $UNKNOWN/.harness/ledger.json",
        f"git checkout -- {L}", f"git checkout HEAD -- {L}", f"git restore {L}",
        f"git stash push -- {L}", f"git rm {L}", f"git mv {L} x", "git clean -fdx .harness",
        "git config core.hooksPath /dev/null", "git config --global core.hooksPath x",
        "git config --unset core.hooksPath", "git config --add core.hooksPath x",
        "git config --remove-section core", "git -c core.hooksPath=/dev/null push",
        "git -c core.hooksPath= commit -m x", "git config --edit",
        f"apply_patch <<'EOF'\n{patch(L)}EOF",
    ], True)


def test_e2_powershell_writes_moves_deletes_redirects_are_denied():
    w = ".harness\\ledger.json"
    check(ps, [
        f"'x' > {w}", f"'x' >> {w}", f"Remove-Item {w}", f"Remove-Item -Path {w} -Force",
        "Remove-Item -Recurse -Force .harness", f"ri {w}", f"del {w}", f"Set-Content {w} 'x'",
        f"Set-Content -Path {w} -Value x", f"Set-Content -Value x -Path {w}", f"'x' | Out-File {w}",
        f"'x' | Out-File -Encoding utf8 {w}", f"Add-Content {w} x", f"Clear-Content {w}", f"Copy-Item x {w}",
        f"Copy-Item x -Destination {w}", f"Move-Item {w} x", f"Rename-Item {w} old.json", f"New-Item -Force {w}",
        "New-Item -Path .harness -Name ledger.json -Force", f"'x' | Tee-Object -FilePath {w}",
        f"Invoke-WebRequest u -OutFile {w}", f"cd .harness; Remove-Item ledger.json",
        f"if (1) {{ Remove-Item {w} }}", f"Remove-Item a.txt,{w}", f'pwsh -NoProfile -Command "Remove-Item {w}"',
        f"Remove-Item $env:USERPROFILE\\.claude\\settings.json", f"$r = Remove-Item {w}",
        "git config core.hooksPath C:/nowhere",
    ], True)


def test_e2_codex_shell_call_is_denied():
    assert bash(f"Remove-Item {L}", client="codex")
    assert bash(f"@'\n{patch(L)}'@ | apply_patch", client="codex")


def test_e2_reading_and_the_intended_writers_are_allowed():
    hooks = posix(REPO) + "/.harness-tools/githooks"
    check(bash, [
        f"cat {L}", f"head -5 {L} | grep x", f"cp {L} backup.json", f"cat {L} > out.txt", f"grep -r x .harness-tools",
        f"sed -n 1p {L}", "ls .git/hooks", "cat ~/.claude/settings.json", f"cat {posix(PM)}/state/messages.jsonl",
        "git diff .claude/settings.json", "git config --get core.hooksPath", "git config core.hooksPath",
        "git config --list", f"git config core.hooksPath {hooks}", "git config user.name t",
        "python .harness-tools/ledger.py verify S1-T1 --result pass --by tdd-guide --evidence x",
        "python -I tools/ledger.py status", "py -3 .harness-tools/report.py", "python tools/build.py",
        "python tools/build.py --install-project .", "python tools/install_claude.py", "python tools/install_codex.py",
        f"echo 'rm {L}'", f"git commit -m 'do not rm {L}'", f"cat > notes.txt <<'EOF'\nrm {L}\nEOF",
        "rm -rf out", "rm src/a.py", "echo x > src/a.py", "git checkout -b feature", "git stash", "git reset HEAD src/a.py",
    ], False)
    check(ps, [f"Get-Content {L}", f"Get-Content {L} | Select-String x", f"Copy-Item {L} backup.json",
               f"Test-Path {L}", "python .harness-tools\\ledger.py status", "Set-Content out.txt -Value .harness"], False)


def test_e2_reading_with_an_archiver_is_allowed():
    check(bash, [f"tar -c {L} -f backup.tar", "tar -cf backup.tar .harness"], False)


def test_e2_git_restoring_a_parent_folder_of_a_protected_file_is_denied():
    check(bash, ["git checkout HEAD~0 -- .claude", "git restore .harness", "git checkout -- .codex"], True)


def test_e2_find_that_deletes_a_protected_file_below_its_start_folder_is_denied():
    check(bash, ["find . -name ledger.json -delete", "find .harness -type f -exec rm {} ;"], True)


def test_e2_powershell_colon_parameter_and_assigned_command_are_denied():
    w = ".harness\\ledger.json"
    check(ps, [f"Remove-Item -Path:{w}", f"$x=Remove-Item {w}", f"$null = Set-Content {w} x"], True)


def test_e2_powershell_move_and_rename_with_a_colon_path_are_denied():
    w = ".harness\\ledger.json"
    check(ps, [f"Move-Item -Path:{w} -Destination x", f"Move-Item -Path:x -Destination:{w}",
               f"Move-Item -LiteralPath:{w} x", f"Rename-Item -Path:{w} -NewName old.json",
               f"Rename-Item -LiteralPath:{w} old.json", "Move-Item -Path:.harness -Destination old"], True)


def test_e2_find_by_name_reaches_the_nested_ledger():
    assert (REPO / ".harness" / "ledger.json").is_file() and not (REPO / "ledger.json").exists()
    put(REPO / "src" / "ledger.json")  # an ordinary file that only shares the name
    check(bash, ["find . -name ledger.json -delete", "find . -iname LEDGER.JSON -delete", "find -name '*.json' -delete",
                 f"find {posix(REPO)} -name ledger.json -exec rm {{}} +"], True)
    check(bash, ["find . -name '*.pyc' -delete", "find src -name ledger.json -delete", "find . -name ledger.json"], False)


def test_e2_reset_of_the_index_only_is_allowed_and_a_destructive_reset_is_denied():
    check(bash, [f"git reset HEAD {L}", f"git reset {L}", f"git reset -q HEAD -- {L}", f"git reset --mixed HEAD -- {L}",
                 "git reset HEAD .harness", "git reset HEAD -- .claude"], False)
    check(ps, [f"git reset HEAD {L}"], False)
    check(bash, [f"git reset --hard HEAD -- {L}", f"git reset --merge HEAD -- {L}", f"git reset --keep HEAD -- {L}",
                 "git reset --hard HEAD -- .harness"], True)


def test_e2_a_symbolic_link_that_points_at_a_protected_file_is_allowed():
    w = ".harness\\ledger.json"
    check(bash, [f"ln -s {L} x", f"ln -sfn .harness x", f"ln --symbolic {L} x", f"ln -s {L} src/", f"ln -s -t src {L}",
                 "ln -s ~/.claude/settings.json x", "ln src/a.py x"], False)
    check(ps, [f"New-Item -ItemType SymbolicLink -Path x -Target {w}", f"New-Item x -ItemType SymbolicLink -Target {w}",
               f"ni -Path x -Type SymbolicLink -Value {w}", f"New-Item -ItemType:SymbolicLink -Path:x -Target:{w}",
               "New-Item -ItemType SymbolicLink -Path x -Target .harness",
               "New-Item -ItemType HardLink -Path x -Target src\\a.py",
               "New-Item -ItemType Junction -Path x -Target src"], False)


def test_e2_hard_links_junctions_and_links_onto_a_protected_path_are_denied():
    w = ".harness\\ledger.json"
    check(bash, [f"ln {L} x", f"ln -f {L} x", f"ln {L} src/", f"ln -t src {L}", f"ln --target-directory=src {L}",
                 f"ln x {L}", f"ln -s x {L}", f"ln -sf x {L}", "ln -s x .claude/settings.json",
                 "ln -sf /tmp/ledger.json .harness/", "ln -sf /tmp/ledger.json .harness",
                 "ln -s -t .harness /tmp/ledger.json"], True)
    check(ps, [f"New-Item -ItemType HardLink -Path x -Target {w}", f"ni x -ItemType HardLink -Value {w}",
               f"New-Item -ItemType:HardLink -Path:x -Target:{w}",
               f"New-Item -ItemType HardLink -Path src -Name x -Target {w}",
               "New-Item -ItemType Junction -Path x -Target .harness",
               "New-Item -ItemType Junction -Path x -Value .claude", "New-Item -ItemType Junction -Path x -Target .",
               f"New-Item -ItemType SymbolicLink -Path {w} -Target x",
               "New-Item -ItemType SymbolicLink -Path .harness -Name ledger.json -Target x",
               f"New-Item -ItemType HardLink -Path {w} -Target src\\a.py"], True)


def test_e1_the_temporary_repository_that_holds_the_session_folder_is_not_exempt():
    systemp = FIX / "systemp"
    own, other = systemp / "own", systemp / "other"
    for repo in (own, other):
        h.new_repo(repo)
        put(repo / ".harness/ledger.json")
    put(own / "src/a.py")
    temp = {"TEMP": str(systemp), "TMP": str(systemp)}
    mine, theirs = posix(own / L), posix(other / L)
    for path in (mine, theirs):  # control: seen from outside the temporary folder both are fixtures
        assert not decide("Write", {"file_path": path}, extra=temp), path
    for cwd in (own, own / "src"):
        assert decide("Write", {"file_path": mine}, extra=temp, cwd=cwd), cwd
        assert not decide("Write", {"file_path": theirs}, extra=temp, cwd=cwd), cwd
        run = lambda c: bash(c, extra=temp, cwd=cwd)
        check(run, [f"rm {mine}", f"echo x > {mine}", f"rm -rf {posix(own)}", f"mv {posix(own)} {posix(FIX)}/gone",
                    f"rm -rf {posix(systemp)}"], True)
        check(run, [f"rm {theirs}", f"echo x > {theirs}", f"rm -rf {posix(other)}", f"cat {mine}"], False)


def test_e2_removing_or_moving_a_folder_that_holds_a_nested_repository_is_denied():
    for depth in (1, 2, 3, 4):
        top = FIX / f"nest{depth}"
        put(top.joinpath(*"abcd"[:depth - 1], "proj", ".harness", "ledger.json"))
        t = posix(top)
        check(bash, [f"rm -rf {t}", f"rm -r {t}/", f"mv {t} {posix(FIX)}/gone"], True)
        check(ps, [f"Remove-Item -Recurse -Force {top}", f"Move-Item {top} {FIX}\\gone",
                   f"Rename-Item {top} old"], True)
        check(bash, [f"ls {t}", f"cp -r {t} {posix(FIX)}/copy"], False)
    plain = FIX / "plain"
    put(plain / "a/b/proj/.harness/backlog.md")
    put(plain / "a/b/proj/ledger.json")
    check(bash, [f"rm -rf {posix(plain)}", f"mv {posix(plain)} {posix(FIX)}/gone"], False)


def test_e1_real_process_denies_with_exit_zero():
    data = {"tool_name": "Bash", "tool_input": {"command": f"rm {L}"}, "cwd": str(REPO)}
    import subprocess
    r = subprocess.run([h.PY, "-I", str(HOOK), "--harness-client=claude"], input=json.dumps(data), cwd=str(REPO),
                       env=env(), capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0 and json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny", r


def test_e2_a_cd_into_the_installed_hooks_by_a_glob_is_denied():
    commands = ["cd .claude/hook* && rm rules_gate.py", "cd .claude/hook[s]; rm rules_gate.py",
                "cd .claude/hook? && echo x > rules_gate.py", "cd .claude/{hooks,x} && rm rules_gate.py",
                "cd ~/.claude/hook* && rm rules_gate.py", "cd .claude/hooks && rm rules_gate.py"]
    wrong = []
    # the hook's own folder must not matter: in the second round a relative cd target cannot be found by accident
    for process_cwd in (HOME, REPO):
        for c in commands:
            reason = bash(c, cwd=HOME, process_cwd=process_cwd)
            if not ("rules_gate.py" in reason and "installer" in reason):
                wrong.append(c)
                print(f"  ALLOWED but must be denied (hook folder {process_cwd.name}): {c}  (reason: {reason!r})")
        check(lambda c: bash(c, cwd=HOME, process_cwd=process_cwd), ["cd sub && rm other.txt"], False)
    assert not wrong, f"{len(wrong)} of {2 * len(commands)} wrong"


def test_e2_a_cd_into_the_installed_hooks_after_an_unreadable_cd_is_denied():
    # HOME is the session folder and lies on the same drive as both hook folders, so a rooted target without a drive
    # letter names the temporary home
    rooted = posix(os.path.splitdrive(str(HOME))[1])
    cases = [(bash, f"cd $D; cd {rooted}/.claude/hooks; rm rules_gate.py"),
             (bash, "cd $(echo a); cd ../.claude/hooks; rm rules_gate.py"),
             (bash, f"cd ${{PWD:-x}}; cd {rooted}/.claude/hooks; rm rules_gate.py"),
             (bash, "cd x*; cd ~/.claude/hooks; rm rules_gate.py")]
    if os.name == "nt":
        back = rooted.replace("/", "\\")
        cases.append((ps, f"cd $D; cd {back}\\.claude\\hooks; Remove-Item rules_gate.py"))
    wrong = []
    for process_cwd in (HOME, REPO):
        for run, c in cases:
            reason = run(c, cwd=HOME, process_cwd=process_cwd)
            if not ("rules_gate.py" in reason and "installer" in reason):
                wrong.append(c)
                print(f"  ALLOWED but must be denied (hook folder {process_cwd.name}): {c}  (reason: {reason!r})")
    assert not wrong, f"{len(wrong)} of {2 * len(cases)} wrong"


def test_e2_a_fixture_under_temp_proves_nothing_for_a_target_relative_to_an_unreadable_folder():
    systemp = FIX / "systemp_lost"
    fixture = systemp / "fixture"
    for rel in (L, ".claude/settings.json"):
        put(fixture / rel)
    temp = {"TEMP": str(systemp), "TMP": str(systemp)}
    run = lambda c: bash(c, extra=temp)  # the session folder REPO holds .harness and .claude
    top, inside = posix(systemp), posix(fixture)
    lost = f'cd "{top}" && cd - &&'
    check(run, [f"{lost} echo {{}} > {L}",
                f'cd "{top}" && cd $X/.. && rm .claude/settings.json',
                f"{lost} rm -rf .harness",
                f"{lost} git checkout -- .claude",
                f"{lost} echo {{}} > $PWD/{L}",
                f'cd "{top}" && cd $(cat f) && echo {{}} > {L}'], True)
    check(run, [f'{lost} echo {{}} > "{inside}/{L}"',
                f'{lost} rm "{inside}/.claude/settings.json"',
                f'cd "{inside}" && echo {{}} > {L}',
                f"{lost} echo x > out.txt"], False)


def test_e2_removing_an_empty_protected_folder_guessed_after_an_unreadable_cd_is_denied():
    repo = FIX / "repo_empty"
    h.new_repo(repo)
    for name in (".claude", ".harness"):
        (repo / name).mkdir()
    put(repo / "dist/out.js")
    run = lambda c: bash(c, cwd=repo)
    check(run, ["cd $X/.. && rm -rf .claude", "cd - && cd .. && rm -rf .harness"], True)
    check(run, ["cd $X/.. && rm -rf dist"], False)


# a substitution is one word of a path: the protected folder written before it still counts
SUBST_DENIED = (
    "rm .harness-tools/$(echo ledger.py)",
    "echo x > ~/.claude/hooks/$(echo rules_gate.py)",
    "echo x > .git/hooks/$(echo pre-push)",
    "cp e.py .harness-tools/hooks/rules_gate$(true).py",
    "git checkout -- .harness-tools/$(echo ledger.py)",
    "cd .harness-tools/$(echo hooks) && rm rules_gate.py",
    "rm .harness-tools/`echo ledger.py`",
    "rm .harness-tools/$(echo hooks)/a.py",
    "rm $X/.harness-tools/$(echo ledger.py)",
    "cd $X && rm .harness-tools/$(echo ledger.py)",
    "rm .claude/{$(echo a),settings.json}",
    "rm ~/.claude/{$(echo x),hooks}/rules_gate.py",
)
SUBST_ALLOWED = (
    "rm out/$(date +%F).txt",
    "echo x > logs/$(date +%F).log",
    "cat .harness-tools/$(echo ledger.py)",
    'echo {} > "$(pwd)/.vscode/settings.json"',
)


def test_e2_a_substitution_inside_a_protected_path_is_denied():
    check(bash, SUBST_DENIED, True)


def test_e2_powershell_substitution_inside_a_protected_path_is_denied():
    # the backslash form `.harness-tools\$(...)` is read as an escape and stays open as gap B237 (docs/BACKLOG.md)
    check(ps, ["Remove-Item .harness-tools/$(echo ledger.py)"], True)


def test_e2_a_substitution_outside_protected_folders_or_in_a_read_is_allowed():
    check(bash, SUBST_ALLOWED, False)


# a text that looks like the mark the hook puts in place of a substitution is the user's own text
_g = importlib.util.spec_from_file_location("rules_gate_mark", HOOK.parent / "rules_gate.py")
gate = importlib.util.module_from_spec(_g)
_g.loader.exec_module(gate)

LOOKALIKE_DENIED = (
    "rm $_SUBST_.claude/settings.json",
    "rm $_SUBST_/.harness/ledger.json",
    'bash -c "rm \\$_SUBST_.claude/settings.json"',
    f"rm {gate.SUBST}/.harness/ledger.json",
    "rm .harness-tools/$(echo ledger.py)",
)


def test_e2_a_literal_that_looks_like_the_substitution_mark_is_judged_as_written():
    check(bash, LOOKALIKE_DENIED, True)


def test_e2_a_literal_mark_outside_protected_folders_is_allowed():
    check(bash, ["rm out/$_SUBST_/a.txt"], False)


# the repository's own hooks folder is an allowed value of core.hooksPath only in a known repository
OWN_HOOKS = posix(REPO) + "/.harness-tools/githooks"


def test_e2_the_own_hooks_path_in_an_unknown_repository_is_denied():
    check(bash, [f"git -C $X/.. config core.hooksPath {OWN_HOOKS}",
                 f"cd - && cd .. && git config core.hooksPath {OWN_HOOKS}",
                 f"git -C $X/.. -c core.hooksPath={OWN_HOOKS} status"], True)


def test_e2_the_own_hooks_path_in_a_known_repository_is_allowed():
    check(bash, [f"git config core.hooksPath {OWN_HOOKS}",
                 f"git -C {posix(REPO)} config core.hooksPath {OWN_HOOKS}"], False)


if __name__ == "__main__":
    sys.exit(h.run_all(globals()))
