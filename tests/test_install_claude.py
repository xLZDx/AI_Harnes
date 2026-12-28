"""Tests for tools/install_claude.py. Expected values come from the module docstring / task criteria.
Only temp dirs are used; the real ~/.claude is never touched."""
import contextlib
import hashlib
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
import unittest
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


def create_junction(path, target):
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if os.name != "nt" or not powershell:
        raise unittest.SkipTest("Windows PowerShell unavailable for junction fixture")
    envp = os.environ.copy()
    envp.update({"HARNESS_TEST_JUNCTION_PATH": str(path), "HARNESS_TEST_JUNCTION_TARGET": str(target)})
    result = subprocess.run(
        [powershell, "-NoProfile", "-Command",
         "New-Item -ItemType Junction -Path $env:HARNESS_TEST_JUNCTION_PATH "
         "-Target $env:HARNESS_TEST_JUNCTION_TARGET | Out-Null"],
        env=envp, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
    if result.returncode != 0:
        detail = result.stdout + result.stderr
        if "access is denied" in detail.lower() or "privilege" in detail.lower() or "1314" in detail:
            raise unittest.SkipTest(f"junction privilege unavailable: {detail.strip()}")
        raise AssertionError(detail)
    if hasattr(path, "is_junction"):
        assert path.is_junction(), "fixture did not create a Windows junction"
    else:
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
        assert attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400), "fixture is not a reparse point"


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


def t_restore_restores_settings_before_the_other_files():
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if os.name != "nt" or not powershell:
        raise unittest.SkipTest("Windows PowerShell unavailable")
    _, src, home, snap = env()
    (home / "CLAUDE.md").write_text("OLD CLAUDE", encoding="utf-8")
    (src / "CLAUDE.md").write_text("NEW CLAUDE", encoding="utf-8")
    (home / "agents").mkdir()
    (home / "agents" / "reviewer.md").write_text("OLD agent", encoding="utf-8")
    (home / "skills" / "sample").mkdir(parents=True)
    (home / "skills" / "sample" / "SKILL.md").write_text("OLD skill", encoding="utf-8")
    before = {
        "settings": (home / "settings.json").read_bytes(),
        "claude": (home / "CLAUDE.md").read_bytes(),
        "hook": (home / "hooks" / "keep.py").read_bytes(),
        "agent": (home / "agents" / "reviewer.md").read_bytes(),
        "skill": (home / "skills" / "sample" / "SKILL.md").read_bytes(),
    }
    rc, output = run(home, snap, src)
    assert rc == 0, output
    restore_script = (snap / "restore.ps1").read_text(encoding="utf-8-sig")
    non_settings_restore = "foreach ($x in $plan | Where-Object { $_.Rel -ne 'settings.json' })"
    settings_restore = "$x = $plan | Where-Object { $_.Rel -eq 'settings.json' }"
    assert restore_script.index(settings_restore) < restore_script.index(non_settings_restore), restore_script

    restored = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(snap / "restore.ps1")],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    assert restored.returncode == 0, restored.stdout + restored.stderr
    assert (home / "settings.json").read_bytes() == before["settings"]
    assert (home / "CLAUDE.md").read_bytes() == before["claude"]
    assert (home / "hooks" / "keep.py").read_bytes() == before["hook"]
    assert (home / "agents" / "reviewer.md").read_bytes() == before["agent"]
    assert (home / "skills" / "sample" / "SKILL.md").read_bytes() == before["skill"]


def t_restore_that_fails_on_a_hook_file_has_already_restored_settings():
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if os.name != "nt" or not powershell:
        raise unittest.SkipTest("Windows PowerShell unavailable")
    import ctypes
    _, src, home, snap = env()
    before = (home / "settings.json").read_bytes()
    rc, output = run(home, snap, src)
    assert rc == 0, output
    assert (home / "settings.json").read_bytes() != before
    kernel = ctypes.windll.kernel32
    kernel.CreateFileW.restype = ctypes.c_void_p
    handle = kernel.CreateFileW(str(home / "hooks" / "keep.py"), 0x80000000, 0, None, 3, 0x80, None)  # no sharing
    assert handle not in (None, ctypes.c_void_p(-1).value)
    try:
        restored = subprocess.run(
            [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(snap / "restore.ps1")],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))
    assert restored.returncode != 0, restored.stdout + restored.stderr
    assert (home / "settings.json").read_bytes() == before, restored.stdout + restored.stderr


def t_restore_never_removes_the_group_runner_the_install_added():
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if os.name != "nt" or not powershell:
        raise unittest.SkipTest("Windows PowerShell unavailable")
    _, src, home, snap = env()
    (src / "hooks" / "run_hook_group.py").write_text("NEW group runner", encoding="utf-8")
    rc, output = run(home, snap, src)
    assert rc == 0, output
    restored = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(snap / "restore.ps1")],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    assert restored.returncode == 0, restored.stdout + restored.stderr
    assert (home / "hooks" / "run_hook_group.py").read_text(encoding="utf-8") == "NEW group runner"
    assert not (home / "hooks" / "fresh.py").exists()  # every other added file is still taken away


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
        raise unittest.SkipTest("PowerShell executable unavailable for restore.ps1 execution")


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


def t_lock_waits_for_windows_byte_range_lock_from_another_process():
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if os.name != "nt" or not powershell:
        raise unittest.SkipTest("Windows PowerShell unavailable")
    with tempfile.TemporaryDirectory(prefix="claude-lock-sharing-") as tmp:
        root = Path(tmp)
        profile = root / "profile"
        profile.mkdir()
        target_home = root / "claude"
        target_home.mkdir()
        real_home_descriptor = ic.Path.__dict__["home"]
        child = None
        ic.Path.home = classmethod(lambda cls: profile)
        try:
            key = ic._install_home_key(target_home)
            lock_path = profile / ".harness-v2-claude-install" / f"{key}.lock"
            lock_path.parent.mkdir(parents=True)
            lock_path.touch()
            ready = root / "lock-held.ready"
            envp = os.environ.copy()
            envp.update({"HARNESS_TEST_LOCK": str(lock_path), "HARNESS_TEST_READY": str(ready)})
            script = (
                "$ErrorActionPreference='Stop'; "
                "$lock=[IO.File]::Open($env:HARNESS_TEST_LOCK,[IO.FileMode]::OpenOrCreate,"
                "[IO.FileAccess]::ReadWrite,[IO.FileShare]::ReadWrite); "
                "$deadline=[DateTime]::UtcNow.AddSeconds(5); "
                "while ($true) { try { $lock.Lock(0,1); break } catch [IO.IOException] { "
                "if ([DateTime]::UtcNow -ge $deadline) { throw }; Start-Sleep -Milliseconds 25 } }; "
                "try { [IO.File]::WriteAllText($env:HARNESS_TEST_READY,'ready'); "
                "Start-Sleep -Milliseconds 1200 } finally { $lock.Unlock(0,1); $lock.Dispose() }"
            )
            child = subprocess.Popen(
                [powershell, "-NoProfile", "-Command", script], env=envp,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            deadline = time.monotonic() + 5
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), f"PowerShell did not acquire the stable lock: {child.poll()}"

            started = time.monotonic()
            lock_error = None
            try:
                with ic._install_lock(target_home):
                    acquired = time.monotonic()
            except OSError as error:
                lock_error = error
            if lock_error is not None:
                details = (f"errno={getattr(lock_error, 'errno', None)}, "
                           f"winerror={getattr(lock_error, 'winerror', None)}, "
                           f"strerror={getattr(lock_error, 'strerror', None)}")
                raise AssertionError(f"opening the stable lock failed while held by PowerShell: {details}") from lock_error
            assert acquired - started >= 0.35, f"lock acquisition did not wait for the sharing lock: {acquired - started:.3f}s"
            stdout, stderr = child.communicate(timeout=5)
            assert child.returncode == 0, stdout + stderr
        finally:
            if child is not None and child.poll() is None:
                child.communicate(timeout=5)
            ic.Path.home = real_home_descriptor


def t_distinct_temp_directories_share_target_home_lock():
    root, src, home, _ = env()
    log = root / "lock-events.txt"
    module = Path(ic.__file__)
    child = """
import importlib.util, pathlib, sys, time
spec = importlib.util.spec_from_file_location("ic", sys.argv[1])
ic = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ic)
original = ic._install_locked
log = pathlib.Path(sys.argv[4])
tag = sys.argv[5]
def wrapped(home, snap, source, home_key=None):
    with log.open("a") as stream:
        stream.write(tag + " enter\\n")
    time.sleep(0.2)
    try:
        return original(home, snap, source, home_key)
    finally:
        with log.open("a") as stream:
            stream.write(tag + " leave\\n")
ic._install_locked = wrapped
sys.exit(ic.install(pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3]), pathlib.Path(sys.argv[6])))
"""
    processes = []
    for index, temp_name in enumerate(("temp-one", "temp-two")):
        temp = root / temp_name
        temp.mkdir()
        envp = os.environ.copy()
        envp.update({"TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp)})
        processes.append(subprocess.Popen(
            [sys.executable, "-I", "-c", child, str(module), str(home), str(root / f"snap-{index}"), str(log), str(index), str(src)],
            env=envp, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
    results = [p.communicate(timeout=20) + (p.returncode,) for p in processes]
    assert all(result[2] == 0 for result in results), results
    events = log.read_text(encoding="utf-8").splitlines()
    assert len(events) == 4, events
    assert events[0].endswith("enter") and events[1].endswith("leave")
    assert events[2].endswith("enter") and events[3].endswith("leave"), events


def t_source_change_during_freeze_fails_before_home_writes():
    _, src, home, snap = env()
    before = tree(home)
    original_copy_source = ic._copy_source_tree_without_reparse

    def copy_then_replace(source, destination):
        result = original_copy_source(source, destination)
        (src / "hooks" / "keep.py").write_text("REPLACED DURING FREEZE", encoding="utf-8")
        return result

    ic._copy_source_tree_without_reparse = copy_then_replace
    try:
        rc, out = run(home, snap, src)
    finally:
        ic._copy_source_tree_without_reparse = original_copy_source
    assert rc == 1 and "changed while it was being snapshotted" in out, out
    assert not snap.exists()
    assert tree(home) == before
    assert (home / "hooks" / "keep.py").read_text(encoding="utf-8") == "OLD keep"


def t_readonly_generated_source_freeze_is_cleaned_after_install():
    root, src, home, snap = env()
    profile = Path(tempfile.mkdtemp(prefix="h", dir=Path.home()))
    _TMPS.append(profile)
    old_home_descriptor = ic.Path.__dict__["home"]
    source_file = src / "skills" / "sample" / "SKILL.md"
    original_mode = stat.S_IMODE(source_file.stat().st_mode)
    ic.Path.home = classmethod(lambda cls: profile)
    try:
        os.chmod(source_file, stat.S_IREAD)
        rc, output = run(home, snap, src)

        assert rc == 0, output
        assert (home / "skills" / "sample" / "SKILL.md").read_text(encoding="utf-8") == "NEW skill"
        freeze_root = ic._source_freeze_root(home)
        assert list(freeze_root.glob("freeze-*")) == [], "successful install left a read-only source freeze"
    finally:
        ic.Path.home = old_home_descriptor
        if source_file.exists():
            os.chmod(source_file, original_mode | stat.S_IWRITE)
        installed = home / "skills" / "sample" / "SKILL.md"
        if installed.exists():
            os.chmod(installed, stat.S_IWRITE | stat.S_IREAD)


def t_readonly_stale_freeze_cleanup_retries_after_interruption():
    _, src, home, snap = env()
    profile = Path(tempfile.mkdtemp(prefix="h", dir=Path.home()))
    _TMPS.append(profile)
    old_home_descriptor = ic.Path.__dict__["home"]
    original_remove = ic._remove_freeze_entry
    readonly_second = None
    ic.Path.home = classmethod(lambda cls: profile)
    try:
        key = ic._install_home_key(home)
        freeze_root = ic._source_freeze_root(home)
        stale = freeze_root / f"freeze-{key}-r"
        payload_dir = stale / "claude" / "hooks"
        payload_dir.mkdir(parents=True)
        removed_first = payload_dir / "first.bin"
        readonly_second = payload_dir / "readonly.bin"
        removed_first.write_bytes(b"FIRST")
        readonly_second.write_bytes(b"READONLY SECOND")
        (stale / ic.SOURCE_FREEZE_OWNER_FILE).write_text(key + "\n", encoding="ascii")
        os.chmod(readonly_second, stat.S_IREAD)
        home_before = tree(home)

        def interrupt_once(path):
            if Path(path) == payload_dir:
                original_remove(removed_first)
                raise OSError("simulated interruption before removing read-only payload")
            return original_remove(path)

        ic._remove_freeze_entry = interrupt_once
        try:
            rc, output = run(home, snap, src)
        finally:
            ic._remove_freeze_entry = original_remove

        assert rc == 1 and "simulated interruption" in output, output
        assert tree(home) == home_before, "interrupted stale cleanup changed the Claude home"
        assert not snap.exists(), "interrupted stale cleanup created a snapshot"
        assert not removed_first.exists(), "interruption did not occur after the first deletion"
        assert readonly_second.read_bytes() == b"READONLY SECOND"
        owner = stale / ic.SOURCE_FREEZE_OWNER_FILE
        assert owner.read_text(encoding="ascii").strip() == key, "owner marker was removed before cleanup completed"

        rc, output = run(home, snap, src)

        assert rc == 0, output
        assert not stale.exists(), "retry left the interrupted read-only source freeze"
        assert list(freeze_root.glob(f"freeze-{key}-*")) == [], "retry left a keyed freeze directory"
    finally:
        ic._remove_freeze_entry = original_remove
        ic.Path.home = old_home_descriptor
        if readonly_second is not None and readonly_second.exists():
            os.chmod(readonly_second, stat.S_IWRITE | stat.S_IREAD)


def t_source_mismatch_cleanup_failure_keeps_marker_and_retry_succeeds():
    root, src, home, snap = env()
    profile = Path(tempfile.mkdtemp(prefix="h2-profile-", dir=Path.home()))
    _TMPS.append(profile)
    old_home_descriptor = ic.Path.__dict__["home"]
    original_copy_source = ic._copy_source_tree_without_reparse
    original_remove = ic._remove_freeze_entry
    frozen_paths = []
    cleanup_interrupted = False
    ic.Path.home = classmethod(lambda cls: profile)
    try:
        custom_hook = home / "hooks" / "operator_custom.py"
        custom_hook.write_bytes(b"OPERATOR HOOK")
        settings_path = home / "settings.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        custom_entry = {"type": "command", "command": f"python {custom_hook.as_posix()}"}
        settings["hooks"]["PreToolUse"].append({"hooks": [custom_entry]})
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        home_before = tree(home)

        def copy_then_replace(source, destination):
            result = original_copy_source(source, destination)
            frozen_paths.append(Path(destination))
            (src / "hooks" / "keep.py").write_text("REPLACED DURING FREEZE", encoding="utf-8")
            return result

        def interrupt_cleanup(path):
            nonlocal cleanup_interrupted
            path = Path(path)
            if (path.name == "claude"
                    and (path.parent / ic.SOURCE_FREEZE_OWNER_FILE).is_file()
                    and not cleanup_interrupted):
                cleanup_interrupted = True
                original_remove(path / "hooks" / "keep.py")
                raise OSError("simulated interruption while cleaning fingerprint mismatch")
            return original_remove(path)

        ic._copy_source_tree_without_reparse = copy_then_replace
        ic._remove_freeze_entry = interrupt_cleanup
        try:
            rc, output = run(home, snap, src)
        finally:
            ic._copy_source_tree_without_reparse = original_copy_source
            ic._remove_freeze_entry = original_remove

        assert rc == 1, output
        assert "changed while it was being snapshotted" in output, output
        assert "keyed cleanup is deferred" in output, output
        assert cleanup_interrupted, "mismatch cleanup did not reach the injected interruption"
        assert tree(home) == home_before, "fingerprint mismatch changed the Claude home"
        assert not snap.exists(), "fingerprint mismatch created a snapshot"
        assert len(frozen_paths) == 1, frozen_paths
        frozen_root = frozen_paths[0].parent
        owner = frozen_root / ic.SOURCE_FREEZE_OWNER_FILE
        frozen = frozen_root / "claude"
        assert owner.read_text(encoding="ascii").strip() == ic._install_home_key(home), (
            "owner marker was removed before mismatch cleanup finished")
        assert not (frozen / "hooks" / "keep.py").exists(), "injected cleanup did not remove its first payload"
        assert (frozen / "hooks" / "fresh.py").read_text(encoding="utf-8") == "NEW fresh", (
            "remaining payload was not preserved after partial cleanup")

        rc, output = run(home, snap, src)

        assert rc == 0, output
        assert not frozen_root.exists(), "retry left the marked mismatched freeze directory"
        assert list(ic._source_freeze_root(home).glob("freeze-*")) == [], (
            "retry left stale or active freeze directories")
        installed = json.loads(settings_path.read_text(encoding="utf-8"))
        for key in ("permissions", "env", "model"):
            assert installed[key] == OLD_SETTINGS[key], f"existing settings field was not preserved: {key}"
        installed_hooks = [hook for group in installed["hooks"]["PreToolUse"]
                           for hook in group.get("hooks", [])]
        assert custom_entry in installed_hooks, "operator hook was removed from settings"
        assert custom_hook.read_bytes() == b"OPERATOR HOOK", "operator hook file was modified"
        assert (home / "hooks" / "keep.py").read_text(encoding="utf-8") == "REPLACED DURING FREEZE"
    finally:
        ic._copy_source_tree_without_reparse = original_copy_source
        ic._remove_freeze_entry = original_remove
        ic.Path.home = old_home_descriptor


def t_source_fingerprint_distinguishes_path_and_content_boundaries():
    with tempfile.TemporaryDirectory(prefix="source-fingerprint-boundary-") as tmp:
        root = Path(tmp)
        left, right = root / "left", root / "right"
        left.mkdir()
        right.mkdir()
        (left / "a").write_bytes(b"bc")
        (right / "ab").write_bytes(b"c")
        assert ic._source_fingerprint(left) != ic._source_fingerprint(right), (
            "different path/content boundaries must produce different source fingerprints")


def _assert_settings_temp_collision_is_preflighted(collision):
    root, src, home, snap = env()
    outside = root / "outside-settings.json"
    outside.write_text("OUTSIDE SENTINEL", encoding="utf-8")
    if collision == "symlink":
        probe = home / "symlink-capability-probe"
        try:
            probe.symlink_to(outside)
        except OSError as e:
            raise unittest.SkipTest(f"symlink privilege unavailable: {e}") from e
        probe.unlink()
    before = tree(home)
    original_preflight = ic._path_preflight
    injected_destinations = []

    def inject_collision(target_home, relatives):
        temp_rel = next(rel for rel in relatives if rel.name.startswith(".settings.json.harness-") and rel.suffix == ".tmp")
        destination = target_home / temp_rel
        injected_destinations.append(destination)
        if collision == "file":
            destination.write_text("OPERATOR TEMP FILE", encoding="utf-8")
        else:
            destination.symlink_to(outside)
        return original_preflight(target_home, relatives)

    ic._path_preflight = inject_collision
    try:
        rc, out = run(home, snap, src)
    finally:
        ic._path_preflight = original_preflight
    assert rc == 1, out
    assert not snap.exists(), "snapshot must not be created after a settings temp collision"
    after = tree(home)
    assert all(after.get(path) == content for path, content in before.items()), "an existing home file changed"
    assert len([path for path in after if path not in before]) == 1, after
    collision_path = injected_destinations[0]
    if collision == "file":
        assert collision_path.read_text(encoding="utf-8") == "OPERATOR TEMP FILE"
    elif collision_path.is_symlink():
        assert collision_path.resolve() == outside.resolve()
    else:
        assert collision_path.read_text(encoding="utf-8") == "OPERATOR TEMP FILE"
    assert (home / "settings.json").read_text(encoding="utf-8") == json.dumps(OLD_SETTINGS)
    assert outside.read_text(encoding="utf-8") == "OUTSIDE SENTINEL"


def t_settings_temp_regular_file_collision_is_preflighted():
    _assert_settings_temp_collision_is_preflighted("file")


def t_settings_temp_symlink_collision_is_preflighted():
    _assert_settings_temp_collision_is_preflighted("symlink")


def t_restore_rejects_link_added_after_install_before_any_restore_write():
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if os.name != "nt" or not powershell:
        raise unittest.SkipTest("Windows PowerShell unavailable for restore junction regression")
    root, src, home, snap = env()
    (home / "agents").mkdir()
    (home / "agents" / "reviewer.md").write_text("OLD agent", encoding="utf-8")
    (home / "skills" / "sample").mkdir(parents=True)
    (home / "skills" / "sample" / "SKILL.md").write_text("OLD skill", encoding="utf-8")
    assert run(home, snap, src)[0] == 0
    installed_settings = (home / "settings.json").read_bytes()
    installed_hook = (home / "hooks" / "keep.py").read_bytes()
    snap_settings = (snap / "settings.json").read_bytes()
    outside = root / "restore-outside"
    outside.mkdir()
    sentinel = outside / "SKILL.md"
    sentinel.write_text("OUTSIDE SENTINEL", encoding="utf-8")
    old_dir = home / "skills" / "sample-before-junction"
    junction = home / "skills" / "sample"
    envp = os.environ.copy()
    envp.update({"HARNESS_TEST_OLD_SKILL_DIR": str(junction), "HARNESS_TEST_MOVED_SKILL_DIR": str(old_dir),
                 "HARNESS_TEST_RESTORE_TARGET": str(outside)})
    fixture = subprocess.run(
        [powershell, "-NoProfile", "-Command",
         "Move-Item -LiteralPath $env:HARNESS_TEST_OLD_SKILL_DIR -Destination $env:HARNESS_TEST_MOVED_SKILL_DIR; "
         "New-Item -ItemType Junction -Path $env:HARNESS_TEST_OLD_SKILL_DIR -Target $env:HARNESS_TEST_RESTORE_TARGET | Out-Null"],
        env=envp, capture_output=True, text=True, timeout=15)
    assert fixture.returncode == 0, fixture.stdout + fixture.stderr
    restore = subprocess.run([powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(snap / "restore.ps1")],
                             capture_output=True, text=True, timeout=20)
    assert restore.returncode != 0, restore.stdout + restore.stderr
    assert "reparse point" in (restore.stdout + restore.stderr).lower(), restore.stdout + restore.stderr
    assert (home / "settings.json").read_bytes() == installed_settings
    assert (home / "hooks" / "keep.py").read_bytes() == installed_hook
    assert (snap / "settings.json").read_bytes() == snap_settings
    assert sentinel.read_text(encoding="utf-8") == "OUTSIDE SENTINEL"


def t_restore_refuses_replaced_home_without_waiting_on_replacement_lock():
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if os.name != "nt" or not powershell:
        raise unittest.SkipTest("Windows PowerShell unavailable for replaced-home restore regression")
    root, src, home, snap = env()
    profile = Path(tempfile.mkdtemp(prefix="h", dir=Path.home()))
    _TMPS.append(profile)
    home_descriptor = ic.Path.__dict__["home"]
    ic.Path.home = classmethod(lambda cls: profile)
    try:
        rc, output = run(home, snap, src)
        assert rc == 0 and (snap / "restore.ps1").is_file(), output

        original_home = root / "original-home"
        home.rename(original_home)
        home.mkdir()
        (home / "sentinel.txt").write_bytes(b"replacement home sentinel")
        replacement_before = tree(home)
        replacement_key = ic._install_home_key(home)

        with ic._install_lock(home, replacement_key):
            started = time.monotonic()
            restore = subprocess.run(
                [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(snap / "restore.ps1")],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
            elapsed = time.monotonic() - started

        restore_output = restore.stdout + restore.stderr
        assert restore.returncode != 0, restore_output
        assert tree(home) == replacement_before, "restore wrote into the replacement Claude home"
        assert elapsed < 5, f"restore waited on the replacement-home lock for {elapsed:.2f}s"
    finally:
        ic.Path.home = home_descriptor


def t_restore_holds_claude_home_directory_until_restore_finishes():
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if os.name != "nt" or not powershell:
        raise unittest.SkipTest("Windows PowerShell unavailable for restore directory-handle regression")
    root, src, home, snap = env()
    profile = Path(tempfile.mkdtemp(prefix="h", dir=Path.home()))
    _TMPS.append(profile)
    home_descriptor = ic.Path.__dict__["home"]
    ic.Path.home = classmethod(lambda cls: profile)
    proceed = root / "restore-proceed.txt"
    restore = None
    try:
        rc, output = run(home, snap, src)
        assert rc == 0, output

        ready = root / "restore-ready.txt"
        restore_path = snap / "restore.ps1"
        restore_text = restore_path.read_text(encoding="utf-8-sig")
        plan_start = "$plan = @()"
        assert restore_text.count(plan_start) == 1, "expected one restore plan boundary"

        def ps_literal(value):
            return "'" + str(value).replace("'", "''") + "'"

        pause = ("[System.IO.File]::WriteAllText(" + ps_literal(ready) + ", 'ready'); "
                 "while (-not (Test-Path -LiteralPath " + ps_literal(proceed) + ")) "
                 "{ Start-Sleep -Milliseconds 20 }\n" + plan_start)
        restore_path.write_text(restore_text.replace(plan_start, pause, 1), encoding="utf-8-sig")

        restore = subprocess.Popen(
            [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(restore_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            errors="replace")
        deadline = time.monotonic() + 10
        while not ready.is_file() and restore.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.is_file(), "restore did not reach the paused post-identity/pre-plan boundary"

        moved_home = root / "home-after-restore"
        try:
            home.rename(moved_home)
        except OSError:
            rename_blocked = True
        else:
            moved_home.rename(home)
            rename_blocked = False
        assert rename_blocked, "Claude home was renamed while restore held its verified directory handle"

        proceed.write_text("continue", encoding="ascii")
        stdout, stderr = restore.communicate(timeout=20)
        output = stdout + stderr
        assert restore.returncode == 0, output
        assert "restored" in output.lower(), output
        assert json.loads((home / "settings.json").read_text(encoding="utf-8")) == OLD_SETTINGS
        assert (home / "hooks" / "keep.py").read_text(encoding="utf-8") == "OLD keep"

        # Once the restore process exits, its directory handle must be released.
        home.rename(moved_home)
        moved_home.rename(home)
    finally:
        proceed.write_text("continue", encoding="ascii")
        if restore is not None and restore.poll() is None:
            try:
                restore.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                restore.kill()
                restore.communicate()
        ic.Path.home = home_descriptor


def t_restore_rejects_reparse_point_above_home_and_snapshot_roots():
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if os.name != "nt" or not powershell:
        raise unittest.SkipTest("Windows PowerShell unavailable for restore root-ancestor test")
    root, src, home, _default_snap = env()
    parent = root / "restore-root"
    parent.mkdir()
    moved_home = parent / "home"
    home.rename(moved_home)
    snap = parent / "snapshot"
    assert run(moved_home, snap, src)[0] == 0

    backup_parent = root / "restore-root-original"
    outside = root / "restore-root-target"
    outside.mkdir()
    outside_home = outside / "home"
    outside_snap = outside / "snapshot"
    shutil.copytree(moved_home, outside_home)
    shutil.copytree(snap, outside_snap)
    home_before = tree(outside_home)
    snap_before = tree(outside_snap)

    parent.rename(backup_parent)
    create_junction(parent, outside)
    restore = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
         str(backup_parent / "snapshot" / "restore.ps1")],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25)
    output = restore.stdout + restore.stderr
    assert restore.returncode != 0, output
    assert "reparse point" in output.lower(), output
    assert tree(outside_home) == home_before, "restore wrote through the redirected root ancestor"
    assert tree(outside_snap) == snap_before, "restore changed snapshot files through the redirected ancestor"


def t_snapshot_junction_is_rejected_before_home_or_target_writes():
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if os.name != "nt" or not powershell:
        raise unittest.SkipTest("Windows PowerShell unavailable")
    root, src, home, snap = env()
    target = root / "snapshot-target"
    target.mkdir()
    sentinel = target / "sentinel.txt"
    sentinel.write_text("OUTSIDE SENTINEL", encoding="utf-8")
    home_before = tree(home)
    target_before = tree(target)
    envp = os.environ.copy()
    envp.update({"HARNESS_TEST_SNAPSHOT": str(snap), "HARNESS_TEST_TARGET": str(target)})
    fixture = subprocess.run(
        [powershell, "-NoProfile", "-Command",
         "New-Item -ItemType Junction -Path $env:HARNESS_TEST_SNAPSHOT -Target $env:HARNESS_TEST_TARGET | Out-Null"],
        env=envp, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
    if fixture.returncode != 0:
        detail = fixture.stdout + fixture.stderr
        if "access is denied" in detail.lower() or "privilege" in detail.lower():
            raise unittest.SkipTest(f"junction privilege unavailable: {detail.strip()}")
        assert fixture.returncode == 0, detail
    assert snap.is_junction(), "fixture did not create a Windows junction"

    rc, output = run(home, snap, src)
    assert rc == 1 and "snapshot path contains a junction" in output, output
    assert tree(home) == home_before, "Claude home changed before snapshot path rejection"
    assert tree(target) == target_before, "snapshot junction target was modified"
    assert sentinel.read_text(encoding="utf-8") == "OUTSIDE SENTINEL"


def t_unknown_home_hook_survives_reinstall_and_harness_hooks_are_managed():
    _, src, home, snap = env()
    custom = home / "hooks" / "operator_custom.py"
    custom.write_text("OPERATOR HOOK", encoding="utf-8")
    settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    settings["hooks"] = {
        "PreToolUse": [
            *NEW_HOOKS["PreToolUse"],
            {"hooks": [{"type": "command", "command": f"python {home / 'hooks' / 'af_cli.py'}"}]},
            {"hooks": [{"type": "command", "command": f"python {custom}"}]},
        ]
    }
    (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    assert run(home, snap, src)[0] == 0
    installed = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    commands = [h.get("command", "") for group in installed["hooks"]["PreToolUse"] for h in group.get("hooks", [])]
    assert any("operator_custom.py" in command for command in commands), commands
    assert not any("af_cli.py" in command for command in commands), commands
    assert (home / "hooks" / "af_cli.py").read_text(encoding="utf-8") == "OLD af"
    assert custom.read_text(encoding="utf-8") == "OPERATOR HOOK"
    assert run(home, snap.parent / "snap-again", src)[0] == 0
    rerun = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    rerun_commands = [h.get("command", "") for group in rerun["hooks"]["PreToolUse"] for h in group.get("hooks", [])]
    assert sum("operator_custom.py" in command for command in rerun_commands) == 1, rerun_commands
    assert not any("af_cli.py" in command for command in rerun_commands), rerun_commands
    assert custom.read_text(encoding="utf-8") == "OPERATOR HOOK"


def t_generated_hook_upgrade_replaces_old_config_and_keeps_retired_name_in_foreign_args():
    _, src, home, snap = env(settings={"permissions": {"allow": ["Bash(ls)"]}, "hooks": {}})
    runner = (home / "hooks" / "run_hook.py").as_posix()
    managed_script = (home / "hooks" / "guard.py").as_posix()
    old_hook = {
        "type": "command",
        "command": f'"C:/old/python.exe" -s -X utf8 "{runner}" "{managed_script}" --harness-client=claude',
        "timeout": 10,
        "statusMessage": "old generated guard",
    }
    foreign_script = home / "hooks" / "operator_custom.py"
    foreign_script.write_text("OPERATOR CUSTOM", encoding="utf-8")
    foreign_hook = {
        "type": "command",
        "command": "python",
        "args": [foreign_script.as_posix(), "--note", "report.py"],
        "timeout": 5,
    }
    (src / "hooks" / "run_hook.py").write_text("runner", encoding="utf-8")
    (src / "hooks" / "guard.py").write_text("guard", encoding="utf-8")
    first_config = {"hooks": {"PreToolUse": [{"hooks": [old_hook]}]}}
    (src / "settings.hooks.json").write_text(json.dumps(first_config), encoding="utf-8")
    settings = {"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"PreToolUse": [{"hooks": [foreign_hook]}]}}
    (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

    rc, output = run(home, snap, src)
    assert rc == 0, output
    first = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    first_hooks = [hook for groups in first["hooks"].values() for group in groups for hook in group["hooks"]]
    assert old_hook in first_hooks, first_hooks
    assert foreign_hook in first_hooks, first_hooks

    upgraded_hook = {
        **old_hook,
        "command": old_hook["command"].replace("C:/old/python.exe", "C:/new/python.exe"),
        "timeout": 45,
        "statusMessage": "new generated guard",
    }
    (src / "settings.hooks.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"hooks": [upgraded_hook]}]}}), encoding="utf-8")
    rc, output = run(home, snap.parent / "snap-upgraded", src)
    assert rc == 0, output
    installed = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    installed_hooks = [hook for groups in installed["hooks"].values() for group in groups for hook in group["hooks"]]
    managed = [hook for hook in installed_hooks if runner in hook.get("command", "")]
    assert managed == [upgraded_hook], managed
    assert old_hook not in installed_hooks, installed_hooks
    assert foreign_hook in installed_hooks, installed_hooks
    assert foreign_script.read_text(encoding="utf-8") == "OPERATOR CUSTOM"


def t_foreign_hook_executing_custom_script_survives_harness_paths_in_trailing_args():
    _, src, home, snap = env()
    hooks_dir = home / "hooks"
    custom_script = hooks_dir / "operator_custom.py"
    custom_bytes = b"# operator-owned hook\nraise SystemExit(0)\n"
    custom_script.write_bytes(custom_bytes)
    runner_arg = (hooks_dir / "run_hook.py").as_posix()
    push_gate_arg = (hooks_dir / "push_gate.py").as_posix()
    foreign_hook = {
        "type": "command",
        "command": "python",
        "args": [custom_script.as_posix(), "--note", runner_arg, push_gate_arg],
    }
    settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    settings["hooks"] = {"PreToolUse": [{"hooks": [foreign_hook]}]}
    (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

    rc, output = run(home, snap, src)
    assert rc == 0, output
    installed = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    installed_hooks = [hook for groups in installed["hooks"].values()
                       for group in groups for hook in group["hooks"]]
    assert foreign_hook in installed_hooks, installed_hooks
    assert custom_script.read_bytes() == custom_bytes


def t_foreign_wrapped_script_with_same_basename_survives():
    root, src, home, snap = env(settings={"permissions": {}, "hooks": {}})
    runner = (home / "hooks" / "run_hook.py").as_posix()
    managed_target = (home / "hooks" / "guard.py").as_posix()
    operator_dir = root / "operator-hooks"
    operator_dir.mkdir()
    foreign_target = operator_dir / "guard.py"
    foreign_target.write_text("OPERATOR GUARD", encoding="utf-8")
    (src / "hooks" / "run_hook.py").write_text("generated runner", encoding="utf-8")
    (src / "hooks" / "guard.py").write_text("generated guard", encoding="utf-8")
    generated_hook = {
        "type": "command",
        "command": f'"{Path(sys.executable).as_posix()}" "{runner}" "{managed_target}"',
    }
    foreign_hook = {
        "type": "command",
        "command": f'"{Path(sys.executable).as_posix()}" "{runner}" "{foreign_target.as_posix()}"',
    }
    (src / "settings.hooks.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"hooks": [generated_hook]}]}}), encoding="utf-8")
    (home / "settings.json").write_text(
        json.dumps({"permissions": {}, "hooks": {"PreToolUse": [{"hooks": [foreign_hook]}]}}),
        encoding="utf-8")

    rc, output = run(home, snap, src)

    assert rc == 0, output
    installed = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    hooks = [hook for groups in installed["hooks"].values() for group in groups for hook in group["hooks"]]
    assert generated_hook in hooks, hooks
    assert hooks.count(foreign_hook) == 1, hooks
    assert foreign_target.read_text(encoding="utf-8") == "OPERATOR GUARD"


def t_foreign_operator_report_wrapped_hook_survives_while_root_retired_report_is_removed():
    _, src, home, snap = env(settings={"permissions": {}, "hooks": {}})
    hooks_dir = home / "hooks"
    runner = hooks_dir / "run_hook.py"
    runner.write_text("operator runner", encoding="utf-8")
    operator_report = hooks_dir / "operator" / "report.py"
    operator_report.parent.mkdir()
    operator_report.write_text("OPERATOR REPORT", encoding="utf-8")
    retired_report = hooks_dir / "report.py"
    retired_report.write_text("RETIRED HARNESS REPORT", encoding="utf-8")

    foreign_hook = {
        "type": "command",
        "command": f'"{Path(sys.executable).as_posix()}" "{runner.as_posix()}" "{operator_report.as_posix()}"',
    }
    retired_hook = {"type": "command", "command": f'python "{retired_report.as_posix()}"'}
    settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    settings["hooks"] = {"PreToolUse": [{"hooks": [foreign_hook, retired_hook]}]}
    (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

    rc, output = run(home, snap, src)

    assert rc == 0, output
    installed = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    hooks = [hook for groups in installed["hooks"].values()
             for group in groups for hook in group["hooks"]]
    assert hooks.count(foreign_hook) == 1, hooks
    assert retired_hook not in hooks, hooks
    assert operator_report.read_text(encoding="utf-8") == "OPERATOR REPORT"


def t_previously_managed_wrapped_hook_is_retired_when_target_leaves_generated_set():
    _, src, home, snap = env(settings={"permissions": {}, "hooks": {}})
    runner = (home / "hooks" / "run_hook.py").as_posix()
    target = (home / "hooks" / "guard.py").as_posix()
    (src / "hooks" / "run_hook.py").write_text("generated runner", encoding="utf-8")
    (src / "hooks" / "guard.py").write_text("generated guard", encoding="utf-8")
    generated_hook = {
        "type": "command",
        "command": f'"{Path(sys.executable).as_posix()}" "{runner}" "{target}"',
    }
    (src / "settings.hooks.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"hooks": [generated_hook]}]}}), encoding="utf-8")

    rc, output = run(home, snap, src)

    assert rc == 0, output
    first = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    first_hooks = [hook for groups in first["hooks"].values() for group in groups for hook in group["hooks"]]
    assert generated_hook in first_hooks, first_hooks

    (src / "settings.hooks.json").write_text(json.dumps({"hooks": NEW_HOOKS}), encoding="utf-8")
    rc, output = run(home, snap.parent / "snap-retired-wrapper", src)

    assert rc == 0, output
    installed = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    hooks = [hook for groups in installed["hooks"].values() for group in groups for hook in group["hooks"]]
    assert generated_hook not in hooks, hooks


def _wrapped_hook(home, target_name):
    runner = (home / "hooks" / "run_hook.py").as_posix()
    target = (home / "hooks" / target_name).as_posix()
    return {
        "type": "command",
        "command": f'"{Path(sys.executable).as_posix()}" "{runner}" "{target}"',
    }


def _configure_wrapped_source(src, home, target_names):
    hooks_dir = src / "hooks"
    (hooks_dir / "run_hook.py").write_text("generated runner", encoding="utf-8")
    hooks = []
    for name in target_names:
        if not (home / "hooks" / name).exists():
            (hooks_dir / name).write_text(f"generated {name}", encoding="utf-8")
        hooks.append(_wrapped_hook(home, name))
    (src / "settings.hooks.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [{"hooks": hooks}]}}), encoding="utf-8")
    return hooks


def t_uncommitted_manifest_pending_target_does_not_claim_operator_hook_on_retry():
    root, src, home, snap = env(settings={"permissions": {}, "hooks": {}})
    (home / "hooks" / "run_hook.py").write_text("operator runner", encoding="utf-8")
    operator_file = home / "hooks" / "operator.py"
    operator_file.write_bytes(b"OPERATOR HOOK")
    operator_hook = _wrapped_hook(home, "operator.py")
    settings_path = home / "settings.json"
    settings_path.write_text(json.dumps({"permissions": {}, "hooks": {
        "PreToolUse": [{"hooks": [operator_hook]}]}}), encoding="utf-8")
    _configure_wrapped_source(src, home, ["operator.py", "first.py"])

    original_write = ic._write_managed_hook_manifest
    failed = False

    def fail_after_prepare(*args, **kwargs):
        nonlocal failed
        original_write(*args, **kwargs)
        transaction = kwargs.get("transaction", args[2] if len(args) > 2 else None)
        if transaction is not None and not failed:
            failed = True
            raise OSError("simulated stop after pending manifest write")

    ic._write_managed_hook_manifest = fail_after_prepare
    try:
        rc, output = run(home, snap, src)
    finally:
        ic._write_managed_hook_manifest = original_write

    assert rc == 1 and "simulated stop after pending manifest write" in output, output
    manifest = json.loads(ic._managed_hook_manifest_path(home).read_text(encoding="utf-8"))
    assert manifest["transaction"]["pending_targets"] == ["hooks/first.py", "hooks/operator.py"], manifest
    assert manifest["transaction"]["before_settings_sha256"] == ic._settings_digest(home), manifest

    _configure_wrapped_source(src, home, ["retry.py"])
    retry_snap = snap.parent / "snap-after-prepare"
    rc, output = run(home, retry_snap, src)

    assert rc == 0, output
    installed = json.loads(settings_path.read_text(encoding="utf-8"))
    installed_hooks = [hook for group in installed["hooks"]["PreToolUse"] for hook in group["hooks"]]
    assert installed_hooks.count(operator_hook) == 1, installed_hooks
    assert operator_file.read_bytes() == b"OPERATOR HOOK"
    finalized = json.loads(ic._managed_hook_manifest_path(home).read_text(encoding="utf-8"))
    assert finalized["active_targets"] == ["hooks/retry.py"], finalized
    assert finalized["transaction"] is None, finalized


def _fail_after_settings_replace(home, snap, src):
    original_write = ic._write_managed_hook_manifest
    calls = 0

    def fail_finalize(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated stop after settings replacement")
        return original_write(*args, **kwargs)

    ic._write_managed_hook_manifest = fail_finalize
    try:
        return run(home, snap, src)
    finally:
        ic._write_managed_hook_manifest = original_write


def t_manifest_recovery_finalizes_pending_only_when_settings_match_after_hash():
    _, src, home, snap = env(settings={"permissions": {}, "hooks": {}})
    first_hook = _configure_wrapped_source(src, home, ["first.py"])[0]
    rc, output = _fail_after_settings_replace(home, snap, src)
    assert rc == 1 and "simulated stop after settings replacement" in output, output
    pending = json.loads(ic._managed_hook_manifest_path(home).read_text(encoding="utf-8"))
    assert pending["transaction"]["pending_targets"] == ["hooks/first.py"], pending

    second_hook = _configure_wrapped_source(src, home, ["second.py"])[0]
    rc, output = run(home, snap.parent / "snap-after-recovery", src)

    assert rc == 0, output
    installed = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    installed_hooks = [hook for group in installed["hooks"]["PreToolUse"] for hook in group["hooks"]]
    assert first_hook not in installed_hooks, installed_hooks
    assert second_hook in installed_hooks, installed_hooks
    finalized = json.loads(ic._managed_hook_manifest_path(home).read_text(encoding="utf-8"))
    assert finalized["active_targets"] == ["hooks/second.py"], finalized
    assert finalized["transaction"] is None, finalized


def t_manifest_recovery_fails_closed_after_manual_settings_edit():
    _, src, home, snap = env(settings={"permissions": {}, "hooks": {}})
    _configure_wrapped_source(src, home, ["first.py"])
    rc, output = _fail_after_settings_replace(home, snap, src)
    assert rc == 1 and "simulated stop after settings replacement" in output, output

    settings_path = home / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["operator_note"] = "keep this manual edit"
    settings_path.write_text(json.dumps(settings), encoding="utf-8")
    _configure_wrapped_source(src, home, ["retry.py"])
    before_retry = tree(home)
    retry_snap = snap.parent / "snap-after-manual-edit"

    rc, output = run(home, retry_snap, src)

    assert rc == 1 and "changed outside the managed-hook transaction" in output, output
    assert tree(home) == before_retry, "ambiguous manifest recovery changed the operator's files"
    assert not retry_snap.exists(), "installer created a snapshot before failing closed"


def t_v1_manifest_is_not_migrated_before_snapshot_creation():
    _, src, home, snap = env(settings={"permissions": {}, "hooks": {}})
    manifest = ic._managed_hook_manifest_path(home)
    original_manifest = json.dumps({
        "version": 1,
        "active_targets": ["hooks/old.py"],
        "pending_targets": [],
    }, indent=2).encode("utf-8") + b"\n"
    manifest.write_bytes(original_manifest)
    snap.mkdir()
    home_before = tree(home)
    snapshot_before = tree(snap)

    rc, output = run(home, snap, src)

    assert rc == 1 and "snapshot folder" in output, output
    assert manifest.read_bytes() == original_manifest, "installer migrated the live manifest before creating its snapshot"
    assert tree(home) == home_before, "installer changed the Claude home before creating its snapshot"
    assert tree(snap) == snapshot_before, "installer changed the pre-existing snapshot path"


def t_v1_manifest_snapshot_preserves_original_bytes_and_live_manifest_finalizes_v2():
    _, src, home, snap = env(settings={"permissions": {}, "hooks": {}})
    manifest = ic._managed_hook_manifest_path(home)
    original_manifest = json.dumps({
        "version": 1,
        "active_targets": [],
        "pending_targets": ["hooks/legacy.py"],
    }, indent=2).encode("utf-8") + b"\n"
    manifest.write_bytes(original_manifest)
    _configure_wrapped_source(src, home, ["first.py"])

    rc, output = run(home, snap, src)

    assert rc == 0, output
    snapshot_manifest = snap / "hooks" / ic.MANAGED_HOOKS_MANIFEST
    assert snapshot_manifest.read_bytes() == original_manifest, "snapshot did not preserve the original v1 manifest bytes"
    finalized = json.loads(manifest.read_text(encoding="utf-8"))
    assert finalized["version"] == 2, finalized
    assert finalized["active_targets"] == ["hooks/first.py"], finalized
    assert finalized["transaction"] is None, finalized


def t_v2_before_settings_recovery_does_not_change_manifest_before_snapshot():
    _, src, home, snap = env(settings={"permissions": {}, "hooks": {}})
    settings_path = home / "settings.json"
    before_settings = settings_path.read_bytes()
    manifest = ic._managed_hook_manifest_path(home)
    original_manifest = json.dumps({
        "version": 2,
        "active_targets": ["hooks/active.py"],
        "transaction": {
            "before_settings_sha256": hashlib.sha256(before_settings).hexdigest(),
            "after_settings_sha256": hashlib.sha256(b"different settings").hexdigest(),
            "pending_targets": ["hooks/pending.py"],
        },
    }, indent=2).encode("utf-8") + b"\n"
    manifest.write_bytes(original_manifest)
    snap.mkdir()
    home_before = tree(home)

    rc, output = run(home, snap, src)

    assert rc == 1 and "snapshot folder" in output, output
    assert manifest.read_bytes() == original_manifest, "before-hash recovery changed the live manifest before snapshotting"
    assert tree(home) == home_before, "installer changed the Claude home before creating its snapshot"


def t_v2_after_settings_recovery_does_not_change_manifest_before_snapshot():
    after_settings = json.dumps({"permissions": {}, "hooks": {}, "operator_note": "after"}).encode("utf-8")
    _, src, home, snap = env(settings=json.loads(after_settings))
    settings_path = home / "settings.json"
    settings_path.write_bytes(after_settings)
    manifest = ic._managed_hook_manifest_path(home)
    original_manifest = json.dumps({
        "version": 2,
        "active_targets": ["hooks/old.py"],
        "transaction": {
            "before_settings_sha256": hashlib.sha256(b"before settings").hexdigest(),
            "after_settings_sha256": hashlib.sha256(after_settings).hexdigest(),
            "pending_targets": ["hooks/pending.py"],
        },
    }, indent=2).encode("utf-8") + b"\n"
    manifest.write_bytes(original_manifest)
    snap.mkdir()
    home_before = tree(home)

    rc, output = run(home, snap, src)

    assert rc == 1 and "snapshot folder" in output, output
    assert manifest.read_bytes() == original_manifest, "after-hash recovery changed the live manifest before snapshotting"
    assert tree(home) == home_before, "installer changed the Claude home before creating its snapshot"


def t_missing_claude_home_with_nested_snapshot_fails_before_creating_either():
    root, src, _, _ = env()
    home = root / "not-created-home"
    snap = home / "snapshot"

    rc, output = run(home, snap, src)

    assert rc == 1, output
    assert not home.exists(), "installer created the configured Claude home"
    assert not snap.exists(), "installer created a snapshot beneath a missing Claude home"


def t_settings_edit_during_replace_retry_is_preserved_before_second_replace():
    _, src, home, snap = env(settings={"permissions": {}, "hooks": {}})
    settings_path = home / "settings.json"
    operator_bytes = json.dumps({"permissions": {}, "hooks": {}, "operator_note": "edited during retry"}).encode("utf-8")
    original_replace = ic.os.replace
    original_sleep = ic.time.sleep
    settings_replace_attempts = 0
    operator_edit_written = False

    def fail_first_settings_replace(source, destination):
        nonlocal settings_replace_attempts
        if Path(destination) == settings_path:
            settings_replace_attempts += 1
            if settings_replace_attempts == 1:
                raise PermissionError("simulated temporary settings-file contention")
        return original_replace(source, destination)

    def edit_settings_during_retry(_delay):
        nonlocal operator_edit_written
        settings_path.write_bytes(operator_bytes)
        operator_edit_written = True

    ic.os.replace = fail_first_settings_replace
    ic.time.sleep = edit_settings_during_retry
    try:
        rc, output = run(home, snap, src)
    finally:
        ic.os.replace = original_replace
        ic.time.sleep = original_sleep

    manifest = json.loads(ic._managed_hook_manifest_path(home).read_text(encoding="utf-8"))
    problems = []
    if settings_replace_attempts != 1:
        problems.append(f"expected one settings replace attempt, got {settings_replace_attempts}")
    if rc != 1:
        problems.append(f"expected install failure, got rc={rc}: {output}")
    if not operator_edit_written:
        problems.append("retry delay did not write the operator edit")
    if settings_path.read_bytes() != operator_bytes:
        problems.append("installer replaced the operator's settings edit")
    if manifest["transaction"] is None:
        problems.append("installer finalized the managed manifest after the operator edit")
    assert not problems, "\n".join(problems)


def t_install_home_key_collapses_windows_short_name_alias():
    if os.name != "nt":
        raise unittest.SkipTest("Windows 8.3 aliases are platform-specific")
    import ctypes
    from ctypes import wintypes

    _, _, home, _ = env()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetShortPathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel32.GetShortPathNameW.restype = wintypes.DWORD
    required = kernel32.GetShortPathNameW(str(home), None, 0)
    if not required:
        raise unittest.SkipTest(f"Windows short path unavailable: {ctypes.get_last_error()}")
    buffer = ctypes.create_unicode_buffer(required + 1)
    written = kernel32.GetShortPathNameW(str(home), buffer, len(buffer))
    if not written:
        raise unittest.SkipTest(f"Windows short path unavailable: {ctypes.get_last_error()}")
    short_home = Path(buffer.value)
    if os.path.normcase(os.path.abspath(short_home)) == os.path.normcase(os.path.abspath(home)):
        raise unittest.SkipTest("8.3 short-name aliases are disabled for this volume")
    assert short_home.is_dir(), short_home
    assert ic._install_home_key(short_home) == ic._install_home_key(home), (
        f"short and long names produced different lock keys: {short_home} / {home}")


def t_source_directory_replaced_by_junction_after_enumeration_is_not_read():
    root, src, home, snap = env()
    external_skills = root / "external-skills"
    shutil.copytree(src / "skills", external_skills)
    external_file = external_skills / "sample" / "SKILL.md"
    external_sentinel = b"EXTERNAL QUEUED DIRECTORY SENTINEL"
    external_file.write_bytes(external_sentinel)
    external_before = tree(external_skills)
    skills = src / "skills"
    moved_skills = src / "skills-original"
    original_scandir = ic.os.scandir
    original_os_open = ic.os.open
    original_path_open = ic.Path.open
    original_inspect_child = ic._CheckedSourceTree._inspect_child
    original_windows_entries = ic._CheckedSourceTree._windows_directory_entries
    original_windows_open = ic._CheckedSourceTree._open_windows_handle
    original_read_file = ic._CheckedSourceTree.read_file
    replaced = False
    moved = False
    replacement_blocked = False
    captured_windows_handle = None
    captured_windows_identity = None
    enumerated_windows_handles = []
    identity_mismatches = []
    pinned_posix_fd = None
    enumerated_posix_fds = []
    path_scans = []
    path_reads = []
    consumed_chunks = []
    home_before = tree(home)

    def observe_path_scandir(path):
        if isinstance(path, int):
            if replaced and pinned_posix_fd is not None and path == pinned_posix_fd:
                enumerated_posix_fds.append(path)
            return original_scandir(path)
        candidate = Path(path)
        if replaced and (candidate == src or src in candidate.parents
                         or candidate == skills or skills in candidate.parents):
            path_scans.append(candidate)
        return original_scandir(path)

    def observe_os_open(path, *args, **kwargs):
        if replaced and isinstance(path, (str, bytes, os.PathLike)):
            candidate = Path(path)
            if (candidate == skills or skills in candidate.parents
                    or candidate == external_skills or external_skills in candidate.parents):
                path_reads.append(candidate)
                raise AssertionError(f"source file was reopened by path after queued redirect: {candidate}")
        return original_os_open(path, *args, **kwargs)

    def replace_skills_after_open(tree_reader, path, directory, expected_identity=None):
        nonlocal replaced, moved, replacement_blocked, captured_windows_handle
        nonlocal captured_windows_identity, pinned_posix_fd
        info = original_inspect_child(tree_reader, path, directory, expected_identity)
        if Path(path) != skills or not directory or replaced or replacement_blocked:
            return info
        if os.name == "nt":
            captured_windows_handle = tree_reader._dir_handles.get(skills)
            captured_windows_identity = tree_reader._dir_identities.get(skills)
        else:
            pinned_posix_fd = tree_reader._dir_fds.get(skills)
        try:
            skills.rename(moved_skills)
        except OSError as error:
            if os.name == "nt" and getattr(error, "winerror", None) in (5, 32, 33):
                replacement_blocked = True
                return info
            raise AssertionError(f"unexpected failure renaming queued source directory: {error}") from error
        moved = True
        if os.name == "nt":
            create_junction(skills, external_skills)
        else:
            skills.symlink_to(external_skills, target_is_directory=True)
        replaced = True
        return info

    def observe_windows_entries(tree_reader, directory):
        candidate = Path(directory)
        if replaced and candidate == skills:
            handle = tree_reader._dir_handles.get(skills)
            identity = tree_reader._dir_identities.get(skills)
            if handle == captured_windows_handle and identity == captured_windows_identity:
                enumerated_windows_handles.append((handle, identity))
        return original_windows_entries(tree_reader, directory)

    def observe_windows_open(tree_reader, path, want_dir, read=False, enumerate_dir=False,
                             expected_identity=None):
        try:
            return original_windows_open(tree_reader, path, want_dir, read, enumerate_dir, expected_identity)
        except ValueError as error:
            if (replaced and expected_identity is not None
                    and "identity changed after enumeration" in str(error)):
                identity_mismatches.append((Path(path), expected_identity))
            raise

    def observe_path_open(path, *args, **kwargs):
        candidate = Path(path)
        if replaced and (candidate == skills or skills in candidate.parents
                         or candidate == external_skills or external_skills in candidate.parents):
            path_reads.append(candidate)
            raise AssertionError(f"source contents were reopened by path after queued redirect: {candidate}")
        return original_path_open(path, *args, **kwargs)

    def observe_source_read(tree_reader, path, consume):
        def capture(chunk):
            consumed_chunks.append(bytes(chunk))
            consume(chunk)

        return original_read_file(tree_reader, path, capture)

    ic.os.scandir = observe_path_scandir
    ic.os.open = observe_os_open
    ic.Path.open = observe_path_open
    ic._CheckedSourceTree._inspect_child = replace_skills_after_open
    ic._CheckedSourceTree._windows_directory_entries = observe_windows_entries
    ic._CheckedSourceTree._open_windows_handle = observe_windows_open
    ic._CheckedSourceTree.read_file = observe_source_read
    try:
        rc, output = run(home, snap, src)
    finally:
        ic.os.scandir = original_scandir
        ic.os.open = original_os_open
        ic.Path.open = original_path_open
        ic._CheckedSourceTree._inspect_child = original_inspect_child
        ic._CheckedSourceTree._windows_directory_entries = original_windows_entries
        ic._CheckedSourceTree._open_windows_handle = original_windows_open
        ic._CheckedSourceTree.read_file = original_read_file
        if replaced and skills.is_junction():
            skills.rmdir()
        elif replaced and skills.is_symlink():
            skills.unlink()
        if moved and moved_skills.exists():
            moved_skills.rename(skills)

    assert replaced or replacement_blocked, "test did not exercise the queued source handle race"
    assert path_scans == [], path_scans
    assert path_reads == [], path_reads
    assert external_sentinel not in b"".join(consumed_chunks), "source reader consumed bytes from the external junction target"
    assert tree(external_skills) == external_before, "installer changed the junction target"
    if replaced:
        assert rc == 1, output
        assert any(term in output.lower() for term in ("junction", "reparse", "link", "changed")), output
        assert tree(home) == home_before, "replaced queued directory changed the Claude home"
        assert not snap.exists(), "installer created a snapshot after rejecting the changed queued identity"
        if os.name == "nt":
            assert enumerated_windows_handles == [(captured_windows_handle, captured_windows_identity)], (
                enumerated_windows_handles)
            assert identity_mismatches, "queued external child identity was not rejected before content reads"
        else:
            assert pinned_posix_fd in enumerated_posix_fds, enumerated_posix_fds
    else:
        assert rc == 0, output
        assert tree(home) != home_before, "installer did not proceed after the pinned handle rejected rename"


def t_source_parent_is_pinned_before_fingerprint_reads_file():
    root, src, home, snap = env()
    skill_dir = src / "skills" / "sample"
    source_file = skill_dir / "SKILL.md"
    external_dir = root / "external-skill"
    external_dir.mkdir()
    external_file = external_dir / "SKILL.md"
    external_sentinel = b"EXTERNAL CONTENT MUST NOT ENTER THE FINGERPRINT"
    external_file.write_bytes(external_sentinel)
    external_before = tree(external_dir)
    moved_dir = skill_dir.with_name("sample-moved")
    original_read_file = ic._CheckedSourceTree.read_file
    original_path_open = ic.Path.open
    attempted = False
    replacement_blocked = False
    replaced = False
    content_chunks = []
    unsafe_path_reads = []
    home_before = tree(home)

    def replace_parent_before_read(tree_reader, path, consume):
        nonlocal attempted, replacement_blocked, replaced
        if Path(path) == source_file and not attempted:
            attempted = True
            try:
                skill_dir.rename(moved_dir)
            except OSError as error:
                if os.name != "nt" or getattr(error, "winerror", None) not in (5, 32, 33):
                    raise AssertionError(f"unexpected failure replacing the fingerprint parent: {error}") from error
                replacement_blocked = True
            else:
                if os.name == "nt":
                    create_junction(skill_dir, external_dir)
                else:
                    skill_dir.symlink_to(external_dir, target_is_directory=True)
                replaced = True

        def capture(chunk):
            content_chunks.append(bytes(chunk))
            consume(chunk)

        return original_read_file(tree_reader, path, capture)

    def reject_path_based_source_read(path, *args, **kwargs):
        candidate = Path(path)
        if replaced and (candidate == source_file or source_file in candidate.parents
                         or candidate == external_file or external_file in candidate.parents):
            unsafe_path_reads.append(candidate)
            raise AssertionError(f"fingerprint reopened a source path after parent replacement: {candidate}")
        return original_path_open(path, *args, **kwargs)

    ic._CheckedSourceTree.read_file = replace_parent_before_read
    ic.Path.open = reject_path_based_source_read
    try:
        rc, output = run(home, snap, src)
    finally:
        ic._CheckedSourceTree.read_file = original_read_file
        ic.Path.open = original_path_open
        if replaced:
            if skill_dir.is_junction():
                skill_dir.rmdir()
            elif skill_dir.is_symlink():
                skill_dir.unlink()
            if moved_dir.exists():
                moved_dir.rename(skill_dir)

    assert attempted, "fingerprint did not reach the source file read boundary"
    assert replacement_blocked or replaced, "test did not exercise a pinned or replaced source parent"
    assert external_sentinel not in b"".join(content_chunks), "fingerprint consumed bytes from the external target"
    assert unsafe_path_reads == [], unsafe_path_reads
    assert tree(external_dir) == external_before, "installer changed the external target"
    if os.name == "nt":
        if replacement_blocked:
            assert rc == 0, output
            assert tree(home) != home_before, "successful install did not use the checked source tree"
        else:
            assert replaced, "Windows source parent was neither pinned nor replaced"
            assert rc == 1, output
            assert any(term in output.lower() for term in ("link", "reparse", "changed")), output
            assert tree(home) == home_before, "unsafe source replacement changed the Claude home"
            assert not snap.exists(), "installer created a snapshot after rejecting a changed file identity"
    else:
        assert replaced, "POSIX test did not replace the source directory"
        assert rc == 1, output
        assert any(term in output.lower() for term in ("link", "reparse", "changed")), output
        assert tree(home) == home_before, "unsafe source replacement changed the Claude home"
        assert not snap.exists(), "installer created a snapshot after detecting a replaced source parent"


def t_source_ancestor_junction_is_rejected_before_source_reads():
    root, src, home, snap = env()
    safe_parent = root / "source-parent"
    safe_parent.mkdir()
    safe_source = safe_parent / "src"
    src.rename(safe_source)
    external_parent = root / "external-source-parent"
    external_parent.mkdir()
    external_source = external_parent / "src"
    shutil.copytree(safe_source, external_source)
    moved_parent = root / "moved-source-parent"
    safe_parent.rename(moved_parent)
    home_before = tree(home)
    external_before = tree(external_source)
    original_fingerprint = ic._source_fingerprint
    original_read_bytes = ic.Path.read_bytes
    fingerprint_calls = []
    forbidden_reads = []
    junction_created = False

    try:
        create_junction(safe_parent, external_parent)
        junction_created = True
        source = safe_parent / "src"

        def observe_fingerprint(path):
            fingerprint_calls.append(Path(path))
            return original_fingerprint(path)

        def reject_source_read(path, *args, **kwargs):
            candidate = Path(path)
            if candidate == source or source in candidate.parents or candidate == external_source or external_source in candidate.parents:
                forbidden_reads.append(candidate)
                raise AssertionError(f"installer attempted to read through source ancestor junction: {candidate}")
            return original_read_bytes(path, *args, **kwargs)

        ic._source_fingerprint = observe_fingerprint
        ic.Path.read_bytes = reject_source_read
        try:
            rc, output = run(home, snap, source)
        finally:
            ic._source_fingerprint = original_fingerprint
            ic.Path.read_bytes = original_read_bytes
    finally:
        if junction_created and safe_parent.is_junction():
            safe_parent.rmdir()
        if moved_parent.exists():
            moved_parent.rename(safe_parent)

    assert rc == 1, output
    assert any(term in output.lower() for term in ("junction", "reparse", "link")), output
    assert fingerprint_calls == [], f"source fingerprint ran through an unsafe ancestor: {fingerprint_calls}"
    assert forbidden_reads == [], forbidden_reads
    assert tree(home) == home_before, "ancestor junction changed the Claude home"
    assert not snap.exists(), "installer created a snapshot before rejecting the source ancestor"
    assert tree(external_source) == external_before, "installer changed the ancestor junction target"


def t_retired_hook_executed_through_managed_runner_is_removed():
    _, src, home, snap = env()
    retired_target = (home / "hooks" / "af_cli.py").as_posix()
    runner = (home / "hooks" / "run_hook.py").as_posix()
    retired_hook = {
        "type": "command",
        "command": f'"{Path(sys.executable).as_posix()}" "{runner}" "{retired_target}"',
    }
    settings = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    settings["hooks"] = {"PreToolUse": [{"hooks": [retired_hook]}]}
    (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

    rc, output = run(home, snap, src)

    assert rc == 0, output
    installed = json.loads((home / "settings.json").read_text(encoding="utf-8"))
    hooks = [hook for groups in installed["hooks"].values() for group in groups for hook in group["hooks"]]
    assert retired_hook not in hooks, hooks
    assert (home / "hooks" / "af_cli.py").read_text(encoding="utf-8") == "OLD af"


def t_source_skill_junction_is_rejected_before_freeze_copytree():
    root, src, home, snap = env()
    external_skills = root / "external-skills"
    (external_skills / "external-skill").mkdir(parents=True)
    external_file = external_skills / "external-skill" / "SKILL.md"
    external_file.write_bytes(b"EXTERNAL SKILL SENTINEL")
    external_before = tree(external_skills)
    skills = src / "skills"
    shutil.rmtree(skills)
    create_junction(skills, external_skills)
    home_before = tree(home)
    snap_before = tree(snap) if snap.exists() else None

    original_copytree = ic.shutil.copytree
    copytree_calls = []

    def observed_copytree(*args, **kwargs):
        copytree_calls.append((args, kwargs))
        return original_copytree(*args, **kwargs)

    ic.shutil.copytree = observed_copytree
    try:
        rc, output = run(home, snap, src)
    finally:
        ic.shutil.copytree = original_copytree

    assert copytree_calls == [], f"generated-source freeze copied before junction refusal: {copytree_calls!r}"
    assert rc == 1, output
    assert tree(home) == home_before, "Claude home changed before generated-source junction refusal"
    assert (tree(snap) if snap.exists() else None) == snap_before, "snapshot changed before junction refusal"
    assert tree(external_skills) == external_before, "external skill target was modified"
    assert external_file.read_bytes() == b"EXTERNAL SKILL SENTINEL"


def t_source_junction_introduced_after_fingerprint_is_not_followed():
    root, src, home, snap = env()
    external_skills = root / "external-skills"
    external_file = external_skills / "external-skill" / "SKILL.md"
    external_file.parent.mkdir(parents=True)
    external_file.write_bytes(b"EXTERNAL RACE SENTINEL")
    external_before = tree(external_skills)
    source_skills = src / "skills"
    original_fingerprint = ic._source_fingerprint
    old_home_descriptor = ic.Path.__dict__["home"]
    profile = Path(tempfile.mkdtemp(prefix="h2-profile-"))
    _TMPS.append(profile)
    fingerprints = 0
    junction_created = False
    home_before = tree(home)
    ic.Path.home = classmethod(lambda cls: profile)

    def fingerprint_then_replace_skills(source_path):
        nonlocal fingerprints, junction_created
        result = original_fingerprint(source_path)
        fingerprints += 1
        if fingerprints == 1:
            shutil.rmtree(source_skills)
            create_junction(source_skills, external_skills)
            junction_created = True
        return result

    ic._source_fingerprint = fingerprint_then_replace_skills
    try:
        rc, output = run(home, snap, src)
    finally:
        ic._source_fingerprint = original_fingerprint
        ic.Path.home = old_home_descriptor
        if junction_created and source_skills.is_junction():
            source_skills.rmdir()

    assert fingerprints == 1, f"source fingerprint did not precede the injected junction as expected: {fingerprints}"
    assert rc == 1, output
    assert any(term in output.lower() for term in ("junction", "reparse", "link")), output
    assert tree(home) == home_before, "source junction race changed the Claude home"
    assert not snap.exists(), "source junction race created a snapshot"
    assert tree(external_skills) == external_before, "source copier followed the injected junction"
    assert external_file.read_bytes() == b"EXTERNAL RACE SENTINEL"


def t_home_ancestor_junction_added_after_lock_is_rejected_before_writes():
    root, src, original_home, snap = env()
    home_parent = root / "managed-home-parent"
    home_parent.mkdir()
    home = home_parent / "home"
    original_home.rename(home)
    redirect_parent = root / "redirect-parent"
    redirect_parent.mkdir()
    redirect_home = redirect_parent / "home"
    shutil.copytree(home, redirect_home)
    moved_parent = root / "saved-home-parent"
    profile = Path(tempfile.mkdtemp(prefix="h2-profile-"))
    _TMPS.append(profile)
    old_home_descriptor = ic.Path.__dict__["home"]
    original_lock = ic._install_lock
    junction_created = False
    home_before = tree(home)
    redirect_before = tree(redirect_home)
    ic.Path.home = classmethod(lambda cls: profile)

    @contextlib.contextmanager
    def replace_ancestor_after_lock(lock_home, home_key=None):
        nonlocal junction_created
        with original_lock(lock_home, home_key):
            home_parent.rename(moved_parent)
            try:
                create_junction(home_parent, redirect_parent)
                junction_created = True
            except BaseException:
                moved_parent.rename(home_parent)
                raise
            yield

    ic._install_lock = replace_ancestor_after_lock
    try:
        rc, output = run(home, snap, src)
    finally:
        ic._install_lock = original_lock
        if junction_created and home_parent.is_junction():
            home_parent.rmdir()
        if moved_parent.exists():
            moved_parent.rename(home_parent)
        ic.Path.home = old_home_descriptor

    assert rc == 1, output
    assert "junction" in output.lower() or "reparse" in output.lower(), output
    assert tree(home) == home_before, "original Claude home changed while lock acquisition redirected an ancestor"
    assert tree(redirect_home) == redirect_before, "installer wrote through an ancestor junction after locking"
    assert not snap.exists(), "installer created a snapshot after ancestor revalidation failed"


def t_interrupted_source_freeze_is_removed_before_install():
    root, src, home, snap = env()
    profile = Path(tempfile.mkdtemp(prefix="h2-profile-", dir=Path.home()))
    _TMPS.append(profile)
    old_home_descriptor = ic.Path.__dict__["home"]
    ic.Path.home = classmethod(lambda cls: profile)
    try:
        key = ic._install_home_key(home)
        freeze_root = ic._source_freeze_root(home)
        stale = freeze_root / f"freeze-{key}-x"
        partial = stale / "claude" / "hooks" / "partial.py"
        partial.parent.mkdir(parents=True)
        (stale / ic.SOURCE_FREEZE_OWNER_FILE).write_text(key + "\n", encoding="ascii")
        partial.write_text("PARTIAL FREEZE", encoding="utf-8")

        custom_hook = home / "hooks" / "operator_custom.py"
        custom_hook.write_bytes(b"OPERATOR HOOK")
        settings_path = home / "settings.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        custom_entry = {"type": "command", "command": f"python {custom_hook.as_posix()}"}
        settings["hooks"]["PreToolUse"].append({"hooks": [custom_entry]})
        settings_path.write_text(json.dumps(settings), encoding="utf-8")

        rc, output = run(home, snap, src)

        assert rc == 0, output
        assert not stale.exists(), "installer left the owned interrupted freeze directory"
        assert list(freeze_root.glob("freeze-*")) == [], "successful install left a source freeze directory"
        installed = json.loads(settings_path.read_text(encoding="utf-8"))
        for key in ("permissions", "env", "model"):
            assert installed[key] == OLD_SETTINGS[key], f"existing settings field was not preserved: {key}"
        installed_hooks = [hook for group in installed["hooks"]["PreToolUse"]
                           for hook in group.get("hooks", [])]
        assert custom_entry in installed_hooks, "operator hook was removed from settings"
        assert custom_hook.read_bytes() == b"OPERATOR HOOK", "operator hook file was modified"
    finally:
        ic.Path.home = old_home_descriptor


def t_partial_stale_freeze_cleanup_can_retry_without_home_mutation():
    root, src, home, snap = env()
    profile = Path(tempfile.mkdtemp(prefix="h2-profile-", dir=Path.home()))
    _TMPS.append(profile)
    old_home_descriptor = ic.Path.__dict__["home"]
    original_remove = ic._remove_freeze_entry
    ic.Path.home = classmethod(lambda cls: profile)
    try:
        key = ic._install_home_key(home)
        freeze_root = ic._source_freeze_root(home)
        stale = freeze_root / f"freeze-{key}-x"
        payload_dir = stale / "claude"
        payload_dir.mkdir(parents=True)
        first_payload = payload_dir / "first.bin"
        second_payload = payload_dir / "second.bin"
        first_payload.write_bytes(b"FIRST PAYLOAD")
        second_payload.write_bytes(b"SECOND PAYLOAD")
        owner = stale / ic.SOURCE_FREEZE_OWNER_FILE
        owner.write_text(ic._install_home_key(home) + "\n", encoding="ascii")

        custom_hook = home / "hooks" / "operator_custom.py"
        custom_hook.write_bytes(b"OPERATOR HOOK")
        settings_path = home / "settings.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        custom_entry = {"type": "command", "command": f"python {custom_hook.as_posix()}"}
        settings["hooks"]["PreToolUse"].append({"hooks": [custom_entry]})
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        home_before = tree(home)

        def interrupt_cleanup(path):
            if Path(path) == payload_dir:
                original_remove(first_payload)
                raise OSError("simulated interruption during stale freeze cleanup")
            return original_remove(path)

        ic._remove_freeze_entry = interrupt_cleanup
        try:
            rc, output = run(home, snap, src)
        finally:
            ic._remove_freeze_entry = original_remove

        assert rc == 1 and "simulated interruption during stale freeze cleanup" in output, output
        assert tree(home) == home_before, "failed stale cleanup changed the Claude home"
        assert not snap.exists(), "failed stale cleanup created a snapshot"
        assert not first_payload.exists(), "cleanup did not remove the first payload before interruption"
        assert second_payload.read_bytes() == b"SECOND PAYLOAD", "cleanup removed more than the first payload"
        assert owner.read_text(encoding="ascii").strip() == ic._install_home_key(home), (
            "owner marker was removed before cleanup finished")

        invalid_marker_dir = freeze_root / f"freeze-{key}-bad"
        invalid_marker_dir.mkdir()
        invalid_payload = invalid_marker_dir / "claude" / "hooks" / "partial.py"
        invalid_payload.parent.mkdir(parents=True)
        (invalid_marker_dir / ic.SOURCE_FREEZE_OWNER_FILE).write_text("invalid-owner-key\n", encoding="ascii")
        invalid_payload.write_text("PARTIAL UNMARKED FREEZE", encoding="utf-8")

        other_key = "0" * 64 if key != "0" * 64 else "1" * 64
        foreign = freeze_root / f"freeze-{other_key}-preserve"
        foreign_payload = foreign / "claude" / "sentinel.txt"
        foreign_payload.parent.mkdir(parents=True)
        (foreign / ic.SOURCE_FREEZE_OWNER_FILE).write_text(other_key + "\n", encoding="ascii")
        foreign_payload.write_text("OTHER HOME SENTINEL", encoding="utf-8")

        empty_unmarked = freeze_root / f"freeze-{key}-empty"
        empty_unmarked.mkdir()
        rc, output = run(home, snap, src)

        assert rc == 0, output
        assert not stale.exists(), "retry left the partially cleaned owned freeze directory"
        assert not invalid_marker_dir.exists(), "retry left a keyed freeze with an invalid owner marker"
        assert not empty_unmarked.exists(), "retry left an empty unmarked freeze directory"
        assert list(freeze_root.glob(f"freeze-{key}-*")) == [], "retry left this home's stale or active freeze directories"
        assert foreign.is_dir(), "cleanup removed a freeze directory owned by another home"
        assert (foreign / ic.SOURCE_FREEZE_OWNER_FILE).read_text(encoding="ascii").strip() == other_key
        assert foreign_payload.read_text(encoding="utf-8") == "OTHER HOME SENTINEL"
        installed = json.loads(settings_path.read_text(encoding="utf-8"))
        for key in ("permissions", "env", "model"):
            assert installed[key] == OLD_SETTINGS[key], f"existing settings field was not preserved: {key}"
        installed_hooks = [hook for group in installed["hooks"]["PreToolUse"]
                           for hook in group.get("hooks", [])]
        assert custom_entry in installed_hooks, "operator hook was removed from settings"
        assert custom_hook.read_bytes() == b"OPERATOR HOOK", "operator hook file was modified"
    finally:
        ic._remove_freeze_entry = original_remove
        ic.Path.home = old_home_descriptor


def t_settings_temp_late_exclusive_create_collision_preserves_operator_file():
    _, src, home, snap = env()
    original_open = ic.os.open
    collisions = []

    def create_operator_file_before_exclusive_open(path, flags, *args, **kwargs):
        candidate = Path(path)
        if candidate.name.startswith(".settings.json.harness-") and flags & os.O_EXCL:
            candidate.write_text("OPERATOR TEMP FILE", encoding="utf-8")
            collisions.append(candidate)
        return original_open(path, flags, *args, **kwargs)

    ic.os.open = create_operator_file_before_exclusive_open
    try:
        rc, output = run(home, snap, src)
    finally:
        ic.os.open = original_open
    assert rc == 1, output
    assert len(collisions) == 1, collisions
    assert collisions[0].is_file(), "installer deleted a temp file it did not create"
    assert collisions[0].read_text(encoding="utf-8") == "OPERATOR TEMP FILE"
    assert (home / "settings.json").read_text(encoding="utf-8") == json.dumps(OLD_SETTINGS)
    assert (snap / "restore.ps1").is_file(), "partial install lost its restore material"


def t_cli_rejects_junction_home_and_snapshot_before_following_paths():
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if os.name != "nt" or not powershell:
        raise unittest.SkipTest("Windows PowerShell unavailable for CLI junction test")
    script = Path(ic.__file__).resolve()

    root, src, home, snap = env()
    home_link = root / "home-junction"
    create_junction(home_link, home)
    home_before = tree(home)
    result = subprocess.run(
        [sys.executable, "-I", str(script), "--home", str(home_link), "--snapshot", str(snap), "--source", str(src)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert any(kind in output.lower() for kind in ("junction", "reparse point", "symlink")), output
    assert tree(home) == home_before, "CLI followed a junction Claude home and wrote into its target"
    assert not snap.exists(), "CLI created a snapshot after rejecting the Claude home"

    root, src, home, _snap = env(home_name="snapshot-home")
    target = root / "snapshot-target"
    target.mkdir()
    (target / "sentinel.txt").write_text("OUTSIDE SNAPSHOT TARGET", encoding="utf-8")
    target_before = tree(target)
    snap_link = root / "snapshot-junction"
    create_junction(snap_link, target)
    home_before = tree(home)
    result = subprocess.run(
        [sys.executable, "-I", str(script), "--home", str(home), "--snapshot", str(snap_link), "--source", str(src)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert any(kind in output.lower() for kind in ("junction", "reparse point", "symlink")), output
    assert tree(home) == home_before, "CLI changed the Claude home after rejecting a snapshot junction"
    assert tree(target) == target_before, "CLI wrote the snapshot through a junction"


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
        raise unittest.SkipTest("Windows required for destination junction regression")
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if not powershell:
        raise unittest.SkipTest("PowerShell executable unavailable for destination junction regression")

    root, src, home, snap = env()
    outside = root / "outside"
    outside.mkdir()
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

    home_files_before = tree(home)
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


def t_retired_hooks_are_removed_through_default_home_aliases():
    with tempfile.TemporaryDirectory(prefix="claude-home-aliases-") as tmp:
        profile = Path(tmp) / "user-profile"
        profile.mkdir()
        home_descriptor = ic.Path.__dict__["home"]
        ic.Path.home = classmethod(lambda cls: profile)
        try:
            home = ic.Path.home() / ".claude"
            retired_names = ("af_cli.py", "rosetta.py", "report.py")
            retired_commands = [f"python ~/.claude/hooks/{name}" for name in retired_names]
            retired_commands.extend(rf"python %USERPROFILE%\.claude\hooks\{name}" for name in retired_names)
            operator_commands = [
                "python ~/.claude/hooks/operator_custom.py",
                r"python %USERPROFILE%\.claude\hooks\operator_custom.py",
            ]
            old_commands = retired_commands + operator_commands
            old_hooks = {"PreToolUse": [
                {"hooks": [{"type": "command", "command": command}]}
                for command in old_commands
            ]}
            merged, _kept, _dropped = ic._merge_hooks(NEW_HOOKS, old_hooks, home)
            installed_commands = [
                hook.get("command", "")
                for groups in merged.values()
                for group in groups
                for hook in group.get("hooks", [])
            ]
            assert not any(name in command for name in retired_names for command in installed_commands), installed_commands
            assert all(command in installed_commands for command in operator_commands), installed_commands
        finally:
            ic.Path.home = home_descriptor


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
        except unittest.SkipTest as e:
            print(f"SKIP {name}: {e}")
        except BaseException as e:
            fails += 1
            print(f"FAIL {name}: {type(e).__name__}: {e}")
    for r in _TMPS:
        shutil.rmtree(r, ignore_errors=True)
    print("OK: 0 failing" if not fails else f"FAILED: {fails} failing")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
