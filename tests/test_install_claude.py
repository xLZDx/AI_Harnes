"""Tests for tools/install_claude.py. Expected values come from the module docstring / task criteria.
Only temp dirs are used; the real ~/.claude is never touched."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "install_claude", Path(__file__).resolve().parent.parent / "tools" / "install_claude.py")
ic = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ic)

NEW_HOOKS = {"PreToolUse": [{"matcher": "Bash", "hooks": [
    {"type": "command", "command": "python", "args": ["C:/h/hooks/keep.py"]},
    {"type": "command", "command": "python C:/h/hooks/fresh.py"}]}]}
OLD_HOOKS = {"PreToolUse": [{"hooks": [
    {"type": "command", "command": "python C:/old/hooks/keep.py"},
    {"type": "command", "command": "python C:/old/hooks/af_cli.py"}]}]}
OLD_SETTINGS = {"permissions": {"allow": ["Bash(ls)"]}, "env": {"A": "1"}, "model": "x", "hooks": OLD_HOOKS}
_TMPS = []


def env(home_name="home", settings=OLD_SETTINGS, with_home_settings=True):
    root = Path(tempfile.mkdtemp(prefix="icl_"))
    _TMPS.append(root)
    src = root / "src"
    (src / "hooks").mkdir(parents=True)
    (src / "settings.hooks.json").write_text(json.dumps({"hooks": NEW_HOOKS}), encoding="utf-8")
    (src / "hooks" / "keep.py").write_text("NEW keep", encoding="utf-8")
    (src / "hooks" / "fresh.py").write_text("NEW fresh", encoding="utf-8")
    (src / "hooks" / "cfg.json").write_text('{"new": 1}', encoding="utf-8")
    (src / "agents").mkdir()
    (src / "agents" / "reviewer.md").write_text("NEW agent", encoding="utf-8")
    (src / "skills" / "sample").mkdir(parents=True)
    (src / "skills" / "sample" / "SKILL.md").write_text("NEW skill", encoding="utf-8")
    (src / "skills" / "sample" / "reference.txt").write_text("NEW reference", encoding="utf-8")
    home = root / home_name
    (home / "hooks").mkdir(parents=True)
    (home / "hooks" / "keep.py").write_text("OLD keep", encoding="utf-8")
    (home / "hooks" / "af_cli.py").write_text("OLD af", encoding="utf-8")
    (home / "hooks" / "only_home.py").write_text("HOME ONLY", encoding="utf-8")
    if with_home_settings:
        (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    return root, src, home, root / "snap"


def run(home, snap, src):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = ic.install(home, snap, src)
    return rc, buf.getvalue()


def tree(p):
    return {str(f.relative_to(p)): f.read_bytes() for f in sorted(p.rglob("*")) if f.is_file()}


def t_happy():
    _, src, home, snap = env()
    rc, _ = run(home, snap, src)
    s = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert rc == 0
    expected_hooks = {**NEW_HOOKS, "PreToolUse": NEW_HOOKS["PreToolUse"] + OLD_HOOKS["PreToolUse"]}
    assert s["hooks"] == expected_hooks, s["hooks"]
    for k in ("permissions", "env", "model"):
        assert s[k] == OLD_SETTINGS[k], k
    assert set(s) == {"permissions", "env", "model", "hooks"}


def t_snapshot():
    _, src, home, snap = env(home_name="o'brien")
    assert run(home, snap, src)[0] == 0
    assert json.loads((snap / "settings.json").read_text(encoding="utf-8")) == OLD_SETTINGS
    assert (snap / "hooks" / "keep.py").read_text() == "OLD keep"
    ps = snap / "restore.ps1"
    raw = ps.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf"), "no BOM"
    text = raw.decode("utf-8-sig")
    assert "o''brien" in text, text
    assert "o'brien" not in text.replace("o''brien", "")


def t_copy():
    _, src, home, snap = env()
    assert run(home, snap, src)[0] == 0
    assert (home / "hooks" / "keep.py").read_text() == "NEW keep"
    assert (home / "hooks" / "fresh.py").read_text() == "NEW fresh"
    assert (home / "hooks" / "cfg.json").read_text() == '{"new": 1}'
    assert (home / "hooks" / "only_home.py").read_text() == "HOME ONLY"
    assert (home / "hooks" / "af_cli.py").read_text() == "OLD af"


def t_generated_payloads_refresh_and_preserve_custom():
    _, src, home, snap = env()
    (home / "agents").mkdir()
    (home / "agents" / "reviewer.md").write_text("OLD agent", encoding="utf-8")
    (home / "agents" / "custom.md").write_text("CUSTOM agent", encoding="utf-8")
    (home / "skills" / "sample").mkdir(parents=True)
    (home / "skills" / "sample" / "SKILL.md").write_text("OLD skill", encoding="utf-8")
    (home / "skills" / "sample" / "operator.txt").write_text("CUSTOM skill file", encoding="utf-8")
    settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    settings["hooks"]["PostToolUse"] = [{"hooks": [{"type": "command", "command": "foreign-tool"}]}]
    (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

    assert run(home, snap, src)[0] == 0
    assert (home / "agents" / "reviewer.md").read_text(encoding="utf-8") == "NEW agent"
    assert (home / "agents" / "custom.md").read_text(encoding="utf-8") == "CUSTOM agent"
    assert (home / "skills" / "sample" / "SKILL.md").read_text(encoding="utf-8") == "NEW skill"
    assert (home / "skills" / "sample" / "reference.txt").read_text(encoding="utf-8") == "NEW reference"
    assert (home / "skills" / "sample" / "operator.txt").read_text(encoding="utf-8") == "CUSTOM skill file"
    installed = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert installed["permissions"] == OLD_SETTINGS["permissions"]
    assert installed["env"] == OLD_SETTINGS["env"]
    assert installed["model"] == OLD_SETTINGS["model"]
    assert installed["hooks"]["PostToolUse"] == settings["hooks"]["PostToolUse"]
    assert (snap / "agents" / "reviewer.md").read_text(encoding="utf-8") == "OLD agent"
    assert (snap / "skills" / "sample" / "SKILL.md").read_text(encoding="utf-8") == "OLD skill"
    restore = (snap / "restore.ps1").read_text(encoding="utf-8-sig")
    assert "agents/reviewer.md" in restore and "skills/sample/SKILL.md" in restore
    assert "replaced-by-restore" in restore


def t_failure_after_partial_copy_keeps_restore_material():
    _, src, home, snap = env()
    old_keep = (home / "hooks" / "keep.py").read_text(encoding="utf-8")
    (home / "agents").mkdir()
    (home / "agents" / "reviewer.md").write_text("OLD agent", encoding="utf-8")
    (home / "skills" / "sample").mkdir(parents=True)
    (home / "skills" / "sample" / "SKILL.md").write_text("OLD skill", encoding="utf-8")
    old_fail_after, old_steps = ic._FAIL_AFTER, ic._STEPS
    os.environ["HARNESS_INSTALL_FAIL_AFTER"] = "6"
    try:
        rc, out = run(home, snap, src)
    finally:
        os.environ.pop("HARNESS_INSTALL_FAIL_AFTER", None)
        ic._FAIL_AFTER, ic._STEPS = old_fail_after, old_steps
    assert rc == 1 and "install FAILED half-way" in out, out
    assert (snap / "restore.ps1").is_file()
    assert (snap / "hooks" / "keep.py").read_text(encoding="utf-8") == old_keep
    assert (home / "agents" / "reviewer.md").read_text(encoding="utf-8") == "NEW agent"
    assert (home / "skills" / "sample" / "SKILL.md").read_text(encoding="utf-8") == "NEW skill"
    assert (home / "skills" / "sample" / "reference.txt").read_text(encoding="utf-8") == "NEW reference"
    restore = snap / "restore.ps1"
    script = restore.read_text(encoding="utf-8-sig")
    assert "agents/reviewer.md" in script and "skills/sample/SKILL.md" in script
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell:
        result = subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(restore)],
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stderr or result.stdout
        assert (home / "agents" / "reviewer.md").read_text(encoding="utf-8") == "OLD agent"
        assert (home / "skills" / "sample" / "SKILL.md").read_text(encoding="utf-8") == "OLD skill"
        assert list((home / "skills" / "sample").glob("reference.txt.replaced-by-restore-*"))
    else:
        print("NOT_RUN restore.ps1 execution: PowerShell executable unavailable")


def t_concurrent_installs_same_home_serialize():
    _, src, home, snap = env()
    original = ic._install_locked
    guard = threading.Lock()
    active = 0
    overlap = False

    def observed(*args):
        nonlocal active, overlap
        with guard:
            active += 1
            overlap = overlap or active > 1
        time.sleep(0.08)
        try:
            return original(*args)
        finally:
            with guard:
                active -= 1

    ic._install_locked = observed
    results = []
    try:
        threads = [threading.Thread(target=lambda n=n: results.append(ic.install(home, snap.parent / f"snap{n}", src)))
                   for n in (1, 2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
    finally:
        ic._install_locked = original
    assert all(not thread.is_alive() for thread in threads), "installer thread did not finish"
    assert results == [0, 0], results
    assert not overlap, "same-home installs entered the critical section concurrently"


def t_rerun():
    root, src, home, snap = env()
    assert run(home, snap, src)[0] == 0
    before = tree(root)
    before_home = tree(home)
    assert run(home, root / "snap-second", src)[0] == 0
    assert tree(home) == before_home
    before = tree(root)
    rc, out = run(home, snap, src)
    assert rc == 1, out
    assert tree(root) == before


def _unchanged_fail(root, src, home, snap):
    before = tree(home)
    rc, out = run(home, snap, src)
    assert rc == 1, out
    assert not snap.exists(), "snapshot created"
    assert tree(home) == before, "home changed"


def t_invalid_json():
    root, src, home, snap = env()
    (home / "settings.json").write_text("{not json", encoding="utf-8")
    _unchanged_fail(root, src, home, snap)


def t_hooks_list():
    root, src, home, snap = env(settings={"hooks": [], "env": {}})
    _unchanged_fail(root, src, home, snap)


def t_built_no_hooks():
    root, src, home, snap = env()
    (src / "settings.hooks.json").write_text(json.dumps({"model": "x"}), encoding="utf-8")
    _unchanged_fail(root, src, home, snap)
    (src / "settings.hooks.json").write_text(json.dumps({"hooks": {}}), encoding="utf-8")
    _unchanged_fail(root, src, home, snap)


def t_no_py():
    root, src, home, snap = env()
    for f in (src / "hooks").glob("*.py"):
        f.unlink()
    _unchanged_fail(root, src, home, snap)


def t_missing_hook_file():
    root, src, home, snap = env()
    cfg = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python ghost_hook.py"}]}]}}
    (src / "settings.hooks.json").write_text(json.dumps(cfg), encoding="utf-8")
    before = tree(home)
    rc, out = run(home, snap, src)
    assert rc == 1 and "ghost_hook.py" in out, out
    assert not snap.exists() and tree(home) == before
    # a file present only in the home satisfies the check
    cfg["hooks"]["Stop"][0]["hooks"][0]["command"] = "python only_home.py"
    (src / "settings.hooks.json").write_text(json.dumps(cfg), encoding="utf-8")
    assert run(home, snap, src)[0] == 0


def t_rejects_destination_junction_without_writing_outside_home():
    if os.name != "nt":
        print("NOT_RUN Windows junction regression: host is not Windows")
        return
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if not powershell:
        print("NOT_RUN Windows junction regression: PowerShell executable unavailable")
        return

    root, src, home, snap = env()
    outside = root / "outside"
    outside.mkdir()
    home_files_before = tree(home)
    outside_files_before = tree(outside)

    junction_parent = home / "skills"
    junction_parent.mkdir()
    junction = junction_parent / "sample"
    junction_env = os.environ.copy()
    junction_env["HARNESS_TEST_JUNCTION"] = str(junction)
    junction_env["HARNESS_TEST_OUTSIDE"] = str(outside)
    result = subprocess.run(
        [powershell, "-NoProfile", "-Command",
         "New-Item -ItemType Junction -Path $env:HARNESS_TEST_JUNCTION "
         "-Target $env:HARNESS_TEST_OUTSIDE | Out-Null"],
        env=junction_env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    if hasattr(junction, "is_junction"):
        assert junction.is_junction(), "fixture did not create a directory junction"
    else:
        attributes = getattr(junction.lstat(), "st_file_attributes", 0)
        reparse_point = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        assert attributes & reparse_point, "fixture did not create a Windows reparse point"

    rc, out = run(home, snap, src)
    assert rc == 1 and "junction" in out, out
    assert not snap.exists(), "snapshot was created before the unsafe destination was rejected"
    assert tree(home) == home_files_before, "home changed before the unsafe destination was rejected"
    assert tree(outside) == outside_files_before, "installer wrote payloads outside the configured home"


def t_no_home_settings():
    _, src, home, snap = env(with_home_settings=False)
    rc, out = run(home, snap, src)
    assert rc == 0, out
    s = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    assert s == {"hooks": NEW_HOOKS}


def t_retired():
    _, src, home, snap = env()
    rc, out = run(home, snap, src)
    assert rc == 0
    line = [l for l in out.splitlines() if "af_cli.py" in l]
    assert line, out
    assert "keep.py" not in line[0] and "fresh.py" not in line[0], line[0]


def t_readonly():
    _, src, home, snap = env()
    target = home / "hooks" / "keep.py"
    os.chmod(target, stat.S_IREAD)
    try:
        rc, out = run(home, snap, src)
        assert rc == 0, out
        assert target.read_text() == "NEW keep"
    finally:
        os.chmod(target, stat.S_IWRITE | stat.S_IREAD)


def t_no_tmp():
    _, src, home, snap = env()
    assert run(home, snap, src)[0] == 0
    assert not (home / "settings.json.tmp").exists()


def main():
    fails = 0
    for name, fn in sorted((n, f) for n, f in globals().items() if n.startswith("t_") and callable(f)):
        try:
            fn()
            print(f"PASS {name}")
        except BaseException as e:
            fails += 1
            print(f"FAIL {name}: {type(e).__name__}: {e}")
    for r in _TMPS:
        shutil.rmtree(r, ignore_errors=True)
    print("OK: 0 failing" if not fails else f"FAILED: {fails} failing")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
