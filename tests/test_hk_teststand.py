"""HK-TESTSTAND.1: the test-stand rule lives in CORE.md, reaches the build output, and no installer touches the runner.
Run: C:\\Python314\\python.exe -I tests/test_hk_teststand.py

No test contacts a machine: every teststand.py call runs under a guard that blocks and records sockets and child
processes, with USERPROFILE/HOME and TESTSTAND_CONFIG pointed at temp folders."""
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import hv2  # noqa: E402

CORE = hv2.SRC / "harness" / "rules" / "CORE.md"
RUNNER = hv2.TOOLS / "teststand.py"
INSTALLED = Path(r"C:\Users\koros\.claude\CLAUDE.md")  # read only
HEADING = "## Test stand (operator 2026-12-26, every project)"
NEXT = "## Review and delivery"

# Runs teststand.py with every way out of the process replaced: an attempt is written to the log and refused.
GUARD = """import os, runpy, socket, subprocess, sys
log, script = sys.argv[1], sys.argv[2]
def block(name):
    def f(*a, **k):
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(name + " " + repr(a[:1]) + "\\n")
        raise SystemExit(97)
    return f
socket.create_connection = block("create_connection")
socket.getaddrinfo = block("getaddrinfo")
socket.socket.connect = block("connect")
subprocess.Popen = block("Popen")
subprocess.run = block("run")
os.system = block("system")
sys.argv = [script, *sys.argv[3:]]
runpy.run_path(script, run_name="__main__")
"""

SKIPPED = []
_BUILT = []


def lines_of(path):
    return path.read_text(encoding="utf-8-sig").split("\n")  # universal newlines: CRLF already folded to LF


def span(path):
    """Text from the test-stand heading up to (not including) the review heading; None when the heading is absent."""
    lines = lines_of(path)
    if HEADING not in lines:
        return None
    start = lines.index(HEADING)
    end = lines.index(NEXT, start)
    return "\n".join(lines[start:end]) + "\n"


def built():
    """Build a throwaway copy of the source once; the real worktree's out/ is not touched."""
    if not _BUILT:
        src = hv2.copy_source("hk_ts_build")
        res = hv2.run([hv2.PY, "-I", str(src / "tools" / "build.py")], src)
        assert res.rc == 0, res.all
        _BUILT.append(src)
    return _BUILT[0]


def runner(*args):
    """Run teststand.py under the guard. Returns (result, attempted outside calls, missing config path)."""
    d = hv2.fresh("hk_ts_run")
    (d / "guard.py").write_text(GUARD, encoding="utf-8")
    log, missing = d / "attempts.log", d / "no-such-teststand.json"
    env = {"TESTSTAND_CONFIG": str(missing), "USERPROFILE": str(d), "HOME": str(d), "TESTSTAND_ADDR": ""}
    res = hv2.run([hv2.PY, "-I", str(d / "guard.py"), str(log), str(RUNNER), *args], d, env)
    return res, (log.read_text(encoding="utf-8") if log.exists() else ""), missing


# ---- criterion 1: the section in CORE.md

def test_c1_heading_exactly_once():
    n = lines_of(CORE).count(HEADING)
    assert n == 1, f"heading found {n} times"
    assert lines_of(CORE).count(NEXT) == 1


def test_c1_section_is_directly_before_review_and_delivery():
    headings = [ln for ln in lines_of(CORE) if ln.startswith("## ")]
    i = headings.index(HEADING)
    assert headings[i + 1:i + 2] == [NEXT], headings[i:i + 3]


def test_c1_section_equals_installed_rules():
    want = span(INSTALLED) if INSTALLED.is_file() else None
    if want is None:
        SKIPPED.append(f"installed {INSTALLED} lacks the section; equality not checked")
        return
    got = span(CORE)
    assert got == want, f"CORE.md span differs from installed:\n{got!r}\n!=\n{want!r}"


# ---- criterion 2: the build output carries it

def _assert_carries(rel):
    want = span(CORE)
    assert want and len(want.strip().split("\n")) > 1, "CORE.md section is missing or empty"
    out = built() / "out" / rel
    text = out.read_text(encoding="utf-8")
    assert text.count(want) == 1, f"{rel}: section text found {text.count(want)} times"
    assert span(out) == want, f"{rel}: section is not directly before the review heading"


def test_c2_claude_build_carries_section():
    _assert_carries(Path("claude") / "CLAUDE.md")


def test_c2_codex_build_carries_section():
    _assert_carries(Path("codex") / "AGENTS.md")


# ---- criterion 3: subcommands parse without any network

def test_c3_help_exits_0_and_offers_subcommands():
    res, attempts, _ = runner("--help")
    assert res.rc == 0 and attempts == "", (res.rc, attempts, res.all)
    choices = res.out[res.out.index("{") + 1:res.out.index("}")].split(",")
    assert {"status", "sync", "venv", "run"} <= set(choices), choices


def test_c3_each_subcommand_has_help():
    for name in ("status", "sync", "venv", "run"):
        res, attempts, _ = runner(name, "--help")
        assert res.rc == 0 and attempts == "" and name in res.out, (name, res.rc, attempts, res.all)


def test_c3_missing_config_exits_2_without_connecting():
    target = str(hv2.fresh("hk_ts_project"))
    for args in (("run", target, "--", "echo", "x"), ("status",), ("sync", target), ("venv", target)):
        res, attempts, missing = runner(*args)
        assert res.rc == 2, (args[0], res.rc, res.all)
        assert "config not found" in res.err and str(missing) in res.err, (args[0], res.all)
        assert attempts == "", f"{args[0]} tried to reach outside: {attempts}"


def test_c3_control_guard_records_a_connection_attempt():
    """Proves the guard can fail the test above: with a complete fake config, status does try to connect."""
    d = hv2.fresh("hk_ts_control")
    cfg = d / "fake.json"
    cfg.write_text(json.dumps({"user": "u", "addresses": ["10.255.255.1"], "identity": str(d / "id"),
                               "root": "D:\\none"}), encoding="utf-8")
    (d / "guard.py").write_text(GUARD, encoding="utf-8")
    log = d / "attempts.log"
    res = hv2.run([hv2.PY, "-I", str(d / "guard.py"), str(log), str(RUNNER), "status"], d,
                  {"TESTSTAND_CONFIG": str(cfg), "USERPROFILE": str(d), "HOME": str(d), "TESTSTAND_ADDR": ""})
    assert res.rc == 97 and "create_connection" in log.read_text(encoding="utf-8"), (res.rc, res.all)


# ---- criterion 4: no installer copies or removes the runner

def test_c4_installer_sources_do_not_reference_runner():
    for name in ("install_claude.py", "install_codex.py"):
        text = (hv2.TOOLS / name).read_text(encoding="utf-8").lower()
        assert "teststand" not in text, f"{name} references teststand"


def test_c4_real_claude_install_leaves_home_tools_untouched():
    src = built()
    root = hv2.fresh("hk_ts_install")
    home, snap, profile = root / "home", root / "snap", root / "profile"
    (home / "tools").mkdir(parents=True)
    profile.mkdir()
    seeded = {"teststand.py": b"# operator copy\r\nprint('old')\r\n", "teststand_erp_mcp.ps1": b"# old ps1\r\n"}
    for name, data in seeded.items():
        (home / "tools" / name).write_bytes(data)
    res = hv2.run([hv2.PY, "-I", str(src / "tools" / "install_claude.py"), "--home", str(home),
                   "--snapshot", str(snap), "--source", str(src / "out" / "claude")], root,
                  {"USERPROFILE": str(profile), "HOME": str(profile)})  # the install lock stays in the temp profile
    assert res.rc == 0, res.all
    assert span(home / "CLAUDE.md") == span(CORE), "install did not happen: rules not copied into the fake home"
    left = {p.name: p.read_bytes() for p in (home / "tools").iterdir()}
    assert left == seeded, f"<home>/tools changed: {sorted(left)}"
    assert "teststand" not in (snap / "restore.ps1").read_text(encoding="utf-8-sig").lower(), \
        "restore script would move or overwrite the runner"


def test_c4_readme_states_the_runner_is_not_installed():
    assert RUNNER.is_file() and (hv2.TOOLS / "teststand_erp_mcp.ps1").is_file()
    rows = [ln for ln in lines_of(hv2.SRC / "README.md") if "tools/teststand.py" in ln]
    assert rows, "README does not mention tools/teststand.py"
    assert any("does not manage `<home>/tools`" in ln for ln in rows), rows


# ---- ERP_MCP resume reports a failed start (text level only; the script is never run)

def resume_branch():
    text = (hv2.TOOLS / "teststand_erp_mcp.ps1").read_text(encoding="utf-8-sig")
    code = "\n".join(ln for ln in text.split("\n") if not ln.lstrip().startswith("#"))
    start = code.index("elseif ($Action -eq 'Resume')")
    return code[start:code.index("\n}", start)]


def test_erp_resume_starts_each_task_with_erroraction_stop():
    starts = re.findall(r"Start-ScheduledTask\b[^;}\n|]*", resume_branch())
    assert starts and all(re.search(r"-ErrorAction\s+Stop\b", s) for s in starts), starts


def test_erp_resume_exits_1_with_resume_failed_when_port_21090_stays_closed():
    branch = resume_branch()
    guard = re.search(r"\n    if \(-not \(Get-NetTCPConnection -State Listen -LocalPort 21090\b[^\n]*\{\n(.*?)\n    \}",
                      branch, re.S)
    assert guard, branch
    assert branch.index("while (") < guard.start(), "the port is judged after the wait"
    body = guard.group(1)
    assert "RESUME FAILED" in body and re.search(r"^\s*exit 1\s*$", body, re.M), body
    assert branch.index("RESUME requested") > guard.end(), "success is reported only after the failure exit"


# ---- README states the limits of the runner

def test_g4_readme_states_the_limits_of_the_runner():
    row = " ".join(ln for ln in lines_of(hv2.SRC / "README.md") if "tools/teststand.py" in ln).lower()
    for limit in ("one run per project folder and one gpu run per machine at a time",
                  "time limit of a run is kept by the calling machine only",
                  "cmd.exe treats specially are not escaped"):
        assert limit in row, limit


# ---- ERP_MCP stack membership: the real function, on temp folders and processes started here

def stack_function():
    text = (hv2.TOOLS / "teststand_erp_mcp.ps1").read_text(encoding="utf-8-sig")
    start = text.index("function Get-StackProcesses {")
    return text[start:text.index("\n}\n", start) + 3]


def test_g3_stack_selects_own_processes_and_not_those_that_only_mention_it():
    base = hv2.fresh("hk_ts_erp")
    root, apache, other = base / "stack", base / "apache", base / "other"
    for folder in (root, apache, other):
        folder.mkdir()
    pidfile = root / "child.pid"
    (root / "sleep.ps1").write_text(
        "$c = Start-Process powershell -ArgumentList '-NoProfile','-Command','Start-Sleep 90' -PassThru "
        f"-WindowStyle Hidden\nSet-Content -LiteralPath '{pidfile}' $c.Id\nStart-Sleep 90\n", encoding="utf-8-sig")
    (other / "view.ps1").write_text("param($File)\nStart-Sleep 90\n", encoding="utf-8-sig")
    (root / "view.ps1").write_text("Start-Sleep 90\n", encoding="utf-8-sig")
    driver = other / "driver.ps1"
    driver.write_text(f"$Root = '{root}'\n$Apache = '{apache}'\n{stack_function()}"
                      "Get-StackProcesses | ForEach-Object { \"PID $($_.ProcessId) $($_.ParentProcessId) $($_.Name)\" }\n", encoding="utf-8-sig")
    shell = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass"]
    sleep = "import time; time.sleep(90)"
    fwd = str(root).replace("\\", "/")
    (root / "bin").mkdir()
    shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "PING.EXE", root / "bin" / "tool.exe")
    (root / "wait.cmd").write_text("@ping -n 90 127.0.0.1 > nul\n", encoding="ascii")
    quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    procs, child = {}, None
    try:
        procs["mention"] = subprocess.Popen(shell + ["-Command", f"Start-Sleep 90 # {root}\\x"])
        procs["python-mention"] = subprocess.Popen([sys.executable, "-I", "-c", sleep, f"{root}\\x"])
        procs["file-argument"] = subprocess.Popen(shell + ["-File", str(other / "view.ps1"), "-File",
                                                           f"{root}\\app.log"])
        procs["script"] = subprocess.Popen(shell + ["-File", str(root / "sleep.ps1")])
        # like a virtual environment: the program token is under the stack, the running image is the base python
        procs["program-token"] = subprocess.Popen([f"{root}\\venv\\python.exe", "-I", "-c", sleep],
                                                  executable=getattr(sys, "_base_executable", sys.executable))
        # -File only inside the text of a command is not the -File option
        procs["command-text"] = subprocess.Popen(shell + ["-Command", f"Start-Sleep 90 # powershell -File {root}\\x.ps1 -a"])
        procs["options"] = subprocess.Popen(["powershell", "-NoLogo", "-NoProfile", "-NonInteractive", "-WindowStyle",
                                             "Hidden", "-ExecutionPolicy", "Bypass", "-File",
                                             str(root / "view.ps1")])
        # cmd.exe command lines are given as raw strings: the quoting is what is under test
        procs["cmd-script"] = subprocess.Popen(f'cmd /c "{root}\\wait.cmd"', **quiet)
        # the way the real stack starts its database: options first, doubled quotes, forward slashes
        procs["cmd-database"] = subprocess.Popen(f'cmd /D /C ""{fwd}/bin/tool.exe" -n 90 127.0.0.1"', **quiet)
        procs["cmd-mention"] = subprocess.Popen(
            f'cmd /c "ping -n 90 127.0.0.1 > {other}\\out.txt & rem {root}\\x"', **quiet)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not (pidfile.is_file() and pidfile.read_text().strip()):
            time.sleep(0.2)
        child = int(pidfile.read_text().strip())
        done = subprocess.run(shell + ["-File", str(driver)], capture_output=True, text=True, timeout=90)
        assert done.returncode == 0, done.stdout + done.stderr
        assert all(p.poll() is None for p in procs.values()), {n: p.poll() for n, p in procs.items()}
        rows = [ln.split() for ln in done.stdout.split("\n") if ln.startswith("PID ")]
        found = {int(r[1]): (int(r[2]), r[3]) for r in rows}
        want = {"script", "program-token", "child", "options", "cmd-script", "cmd-database"}
        names = {p.pid: n for n, p in procs.items()}
        names[child] = "child"
        # a child of a selected process (its console host) belongs as well
        got = {names.get(pid, f"foreign {pid} {name}") for pid, (parent, name) in found.items()
               if pid in names or parent not in found}
        assert got == want, f"selected {sorted(got)}, expected {sorted(want)}; stderr {done.stderr}"
    finally:
        if child:
            with contextlib.suppress(OSError):
                os.kill(child, signal.SIGTERM)
        for p in procs.values():
            # /T: the waiting programs a cmd.exe of this test started end with it
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
            p.kill()
            p.wait()


if __name__ == "__main__":
    rc = hv2.run_all(globals())
    total = len([n for n in globals() if n.startswith("test_")])
    for why in SKIPPED:
        print(f"SKIP {why}")
    print(f"{total} tests, {len(SKIPPED)} skipped check(s)")
    sys.exit(rc)
