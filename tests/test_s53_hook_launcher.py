"""S53: tools/hook_launcher.py, the inline `python -c` code every Claude hook command starts with (backlog B119), its use
in tools/build.py hook_config and its recognition by tools/install_claude.py.

A refused read is simulated with `icacls <file> /deny <user>:(RD)` on fake runner files in a temporary folder; the deny
is always removed again. Windows only. S53_TMP overrides the temporary folder.

After a timeout the launcher ends its own Windows job object, so the hook and every descendant go, also one whose
parent has already ended. A normal end leaves a process the hook started alone.

Time bound of an answer at the time limit: the contract is that it comes before the client's own limit, and the launcher
is given that limit minus MARGIN_S. So every such bound here is `limit + MARGIN_S` (imported from the product). A tighter
number is no requirement and failed on a busy machine, where a process start alone can take seconds.

Usage: python tests/test_s53_hook_launcher.py [prefix ...]   (prefixes select tests, e.g. test_a test_b)"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HERE = Path(__file__).resolve().parent
h = _load("s53_hv2", HERE / "hv2.py")
if os.environ.get("S53_TMP"):
    h.TMP = Path(os.environ["S53_TMP"])
hl = _load("s53_launcher", h.TOOLS / "hook_launcher.py")
build = _load("s53_build", h.TOOLS / "build.py")
ic = _load("s53_install", h.TOOLS / "install_claude.py")

BASE_REV = "76e3653"  # the base of the launcher change, without the launcher
USER = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".lstrip("\\")
PLANTED = ("runpy", "json", "subprocess", "time", "signal", "threading", "contextlib")
STDIN = ('{"prompt": "Привет, мир – ünïcode ✓"}\n' + "x" * 200_000).encode("utf-8")

ECHO = '''import json, os, runpy, subprocess, sys
data = sys.stdin.buffer.read()
with open(__file__ + ".starts", "a") as f:
    f.write(str(os.getpid()) + "\\n")
print(json.dumps({"argv": sys.argv, "name": __name__, "cwd": os.getcwd(), "len": len(data),
                  "tail": data.decode("utf-8")[:60], "sum": sum(data)}, ensure_ascii=False))
print("причина отказа ✓", file=sys.stderr)
sys.exit(int(sys.argv[2]))
'''


# ---------- helpers ----------

def icacls(*args):
    cp = subprocess.run(["icacls", *map(str, args)], capture_output=True)
    assert cp.returncode == 0, (args, cp.stdout, cp.stderr)


class Deny:
    """Refuse reading `path` until lift() (safe to call twice and from a timer)."""

    def __init__(self, path):
        self.path, self.lock, self.on = path, threading.Lock(), False

    def __enter__(self):
        icacls(self.path, "/deny", f"{USER}:(RD)")
        self.on = True
        try:
            self.path.read_bytes()
        except PermissionError:
            return self
        self.lift()
        raise AssertionError("simulation failed: the file is still readable after icacls /deny")

    def lift(self):
        with self.lock:
            if self.on:
                icacls(self.path, "/remove:d", USER)
                self.on = False

    def __exit__(self, *exc):
        self.lift()
        self.path.read_bytes()


def box(name, text=ECHO, file="run_fake.py"):
    """(runner, cwd): runner in a folder with non-ASCII characters; cwd holds modules that must never be imported."""
    root = h.fresh("s53_" + name)
    (root / "хуки ü").mkdir()
    runner = root / "хуки ü" / file
    runner.write_text(text, encoding="utf-8")
    (runner.parent / "gate.py").write_text("", encoding="utf-8")
    cwd = root / "cwd"
    cwd.mkdir()
    for mod in PLANTED:
        (cwd / f"{mod}.py").write_text(
            f"open(r'{root / ('planted_' + mod)}', 'w').close()\nraise SystemExit(99)\n", encoding="utf-8")
    return runner, cwd


def no_planted(cwd):
    hit = [p.name for p in cwd.parent.glob("planted_*")]
    assert not hit, f"modules from the current directory were imported: {hit}"


def direct_cmd(runner, *args):
    return [h.PY, "-s", "-X", "utf8", str(runner), *args]


def launch_cmd(seconds, runner, *args):
    return [h.PY, "-s", "-X", "utf8", "-c", hl.LAUNCHER, str(seconds), str(runner), *args]


ANSWERS = []  # (seconds past the limit, limit) of every answer given at the time limit


def go(cmd, cwd, inp=STDIN, timeout=90):
    t0 = time.monotonic()
    with subprocess.Popen(cmd, cwd=str(cwd), env=h.base_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as p:
        out, err = p.communicate(inp, timeout=timeout)
    cp = subprocess.CompletedProcess(cmd, p.returncode, out, err)
    cp.pid = p.pid
    if b"hook launcher: no answer" in err:
        first = str(cmd[cmd.index("-c") + 2])
        if ":" not in first and float(first) > 0:
            ANSWERS.append((time.monotonic() - t0 - float(first), float(first)))
    return cp, time.monotonic() - t0


ROOM = 12  # limit for the tests that need the hook or its child to have started before it

# runs in the fresh processes only: notes that one of them was refused (the event the lift waits for)
NOTE_REFUSED = ("import builtins\nif not PARENT:\n    _open = builtins.open\n    def _seen(f, *a, **k):\n"
                "        try:\n            return _open(f, *a, **k)\n        except PermissionError:\n"
                "            _open(sys.argv[2] + '.refused', 'w').close()\n            raise\n"
                "    builtins.open = _seen")


def need(ok, what):
    assert ok, "precondition not met: " + what


@contextlib.contextmanager
def lifting(deny, runner, delay):
    """Give access back `delay` seconds after the first fresh process was refused; fail if none ever was."""
    seen, over = Path(str(runner) + ".refused"), threading.Event()

    def watch():
        while not seen.exists():
            if over.wait(0.05):
                return
        over.wait(delay)
        deny.lift()

    t = threading.Thread(target=watch, daemon=True)
    t.start()
    try:
        yield
    finally:
        over.set()
        t.join()
    need(seen.exists(), "no fresh process was ever refused, so the refused path was not exercised")


def go_refused(seconds, runner, cwd, args, lift_after=None, inp=STDIN):
    """Start the launcher while the runner is refused; optionally give access back `lift_after` seconds after the first
    fresh process was refused."""
    with Deny(runner) as d:
        sanity = subprocess.run(direct_cmd(runner, *args), cwd=str(cwd), input=b"", capture_output=True, timeout=30)
        assert sanity.returncode == 2 and b"Errno 13" in sanity.stderr, (sanity.returncode, sanity.stderr)
        if lift_after is None:
            return go(launch_cmd(seconds, runner, *args), cwd, inp)
        with lifting(d, runner, lift_after):
            return go(patched(NOTE_REFUSED, seconds, runner, *args), cwd, inp)


def starts(runner):
    p = Path(str(runner) + ".starts")
    return p.read_text().split() if p.exists() else []


def parallel(fn, items):
    out, errs = {}, []

    def one(i):
        try:
            out[i] = fn(i)
        except BaseException as e:  # re-raised below
            errs.append(e)

    ts = [threading.Thread(target=one, args=(i,)) for i in items]
    [t.start() for t in ts]
    [t.join() for t in ts]
    if errs:
        raise errs[0]
    return out


def same(a, b):
    assert (a.returncode, a.stdout, a.stderr) == (b.returncode, b.stdout, b.stderr), \
        (a.returncode, a.stdout[:300], a.stderr[:600], b.returncode, b.stdout[:300], b.stderr[:600])


# ---------- A: readable runner ----------

def test_a_readable_runner_behaves_like_a_direct_start():
    runner, cwd = box("a")
    for code in (0, 1, 2):
        args = ["gate.py", str(code), "--harness-client=claude", "аргумент ü", "two words"]
        d, _ = go(direct_cmd(runner, *args), cwd)
        launched, _ = go(launch_cmd(25, runner, *args), cwd)
        assert d.returncode == code, (d.returncode, d.stderr)
        same(d, launched)
        seen = json.loads(launched.stdout.decode("utf-8"))
        assert seen["argv"] == [str(runner), *args] and seen["name"] == "__main__", seen
        assert seen["len"] == len(STDIN) and seen["sum"] == sum(STDIN), seen
    no_planted(cwd)


def test_a_uncaught_exception_exits_1_like_a_direct_start():
    runner, cwd = box("a_exc", "raise ValueError('boom ✓')\n")
    d, _ = go(direct_cmd(runner, "gate.py"), cwd)
    launched, _ = go(launch_cmd(25, runner, "gate.py"), cwd)
    assert d.returncode == launched.returncode == 1
    assert "ValueError: boom ✓" in launched.stderr.decode("utf-8"), launched.stderr


# ---------- B: refused for a while ----------

def test_b_refused_for_3s_runs_in_a_fresh_process_with_the_same_stdin():
    def one(code):
        runner, cwd = box(f"b{code}")
        args = ["gate.py", str(code), "--harness-client=claude", "ü"]
        cp, took = go_refused(25, runner, cwd, args, lift_after=3)
        return runner, cwd, args, cp, took

    for code, (runner, cwd, args, cp, took) in parallel(one, (0, 1, 2)).items():
        assert len(starts(runner)) == 1 and int(starts(runner)[0]) != cp.pid, (starts(runner), cp.pid)
        assert cp.returncode == code, (code, cp.returncode, cp.stderr)
        assert 2.5 <= took < 15, took
        d, _ = go(direct_cmd(runner, *args), cwd)
        same(d, cp)
        seen = json.loads(cp.stdout.decode("utf-8"))
        assert seen["sum"] == sum(STDIN) and seen["cwd"] == str(cwd) and seen["name"] == "__main__", seen
        no_planted(cwd)


def test_b_real_run_hook_refused_for_3s_passes_the_hook_result_on():
    root = h.fresh("s53_b_real")
    for f in ("run_hook.py", "hook_metrics.py"):
        shutil.copy2(h.SRC / "harness" / "hooks" / f, root / f)
    (root / "fake_gate.py").write_text(
        "import sys\ndata = sys.stdin.buffer.read()\nsys.stderr.write('gate says no: %d' % len(data))\nsys.exit(2)\n",
        encoding="utf-8")
    cp, _ = go_refused(25, root / "run_hook.py", root, ["fake_gate.py", "--harness-client=claude"],
                       lift_after=3, inp=b'{"tool_input": {}}')
    assert cp.returncode == 2 and cp.stderr == b"gate says no: 18", (cp.returncode, cp.stderr)


# ---------- C: refused for good ----------

def test_c_refused_for_good_exits_2_in_time():
    runner, cwd = box("c")
    for seconds in (1, 6):
        cp, took = go_refused(seconds, runner, cwd, ["gate.py", "0"])
        assert cp.returncode == 2 and cp.stdout == b"", (cp.returncode, cp.stdout, cp.stderr)
        msg = cp.stderr.decode("utf-8", "replace")
        assert "hook launcher: no answer from the hook within the time limit; blocked" in msg, msg
        assert seconds - 0.5 <= took <= seconds + hl.MARGIN_S, (seconds, took)
    assert starts(runner) == []
    no_planted(cwd)


def test_c_launcher_args_leave_a_margin_for_every_registry_timeout():
    reg = json.loads((h.SRC / "harness" / "hooks" / "registry.json").read_text(encoding="utf-8"))
    timeouts = sorted({x["timeout"] for x in reg["hooks"]})
    assert timeouts
    for t in timeouts:
        a = hl.launcher_args(t)
        assert a[:2] == ["-c", hl.LAUNCHER] and len(a) == 3, a
        assert int(a[2]) >= 1 and t - int(a[2]) >= hl.MARGIN_S - 1, (t, a[2])


# ---------- D: hang after access came back ----------

def test_d_hook_that_hangs_after_access_returns_exits_2_in_time():
    runner, cwd = box("d", "import sys, time\nopen(__file__ + '.starts', 'a').write('1\\n')\n"
                           "print('{\"decision\": \"allow\"}', flush=True)\ntime.sleep(60)\n")
    cp, took = go_refused(ROOM, runner, cwd, ["gate.py"], lift_after=1)
    need(starts(runner), "the hook never started, so this did not test a hang")
    assert cp.returncode == 2 and b"hook launcher: no answer from the hook within the time limit; blocked" in cp.stderr, (cp.returncode, cp.stdout, cp.stderr)
    assert took <= ROOM + hl.MARGIN_S, took


# ---------- E: no repeat of a real answer ----------

def _count_once(name, body, want_rc):
    for refused in (False, True):
        runner, cwd = box(f"e_{name}_{int(refused)}",
                          "import sys\nopen(__file__ + '.starts', 'a').write('1\\n')\n" + body)
        if refused:
            cp, took = go_refused(20, runner, cwd, ["gate.py"], lift_after=2)
        else:
            cp, took = go(launch_cmd(20, runner, "gate.py"), cwd)
        assert cp.returncode == want_rc, (refused, cp.returncode, cp.stderr)
        assert len(starts(runner)) == 1, (refused, "hook started", len(starts(runner)), "times")
        assert took < 12, (refused, took)


def test_e_hook_exit_2_with_other_text_is_not_repeated():
    _count_once("deny", "sys.stderr.write('denied by policy')\nsys.exit(2)\n", 2)


def test_e_errno_13_for_another_file_with_exit_1_is_not_repeated():
    _count_once("errno", "sys.stderr.write(\"can't open file 'C:/x/other.txt': [Errno 13] Permission denied\")\n"
                         "sys.exit(1)\n", 1)


def test_e_uncaught_permission_error_is_not_repeated():
    _count_once("perm", "raise PermissionError(13, 'Permission denied', 'C:/x/other.txt')\n", 1)


# ---------- F: missing runner or hook script ----------

def _missing(cmd, cwd, needle):
    cp, took = go(cmd, cwd)
    msg = cp.stderr.decode("utf-8")
    assert cp.returncode == 2 and cp.stdout == b"", (cp.returncode, cp.stdout, msg)
    assert msg.startswith("hook launcher: failed (FileNotFoundError") and needle in msg and "blocked" in msg, msg
    assert "Traceback" not in msg, msg
    assert took < 3, took


def test_f_missing_runner_exits_2_at_once_and_names_it():
    runner, cwd = box("f")
    gone = runner.parent / "no_such_runner.py"
    _missing(launch_cmd(25, gone, "gate.py"), cwd, gone.name)
    no_planted(cwd)


def test_f_missing_hook_script_exits_2_at_once_and_names_it():
    runner, cwd = box("f_hook")
    _missing(launch_cmd(25, runner, "no_such_gate.py", "0"), cwd, "no_such_gate.py")
    assert starts(runner) == []


def test_f_missing_hook_script_after_a_refused_runner_exits_2():
    runner, cwd = box("f_late")
    cp, took = go_refused(20, runner, cwd, ["no_such_gate.py", "0"], lift_after=2)
    msg = cp.stderr.decode("utf-8")
    assert cp.returncode == 2 and cp.stdout == b"", (cp.returncode, msg)
    assert "hook launcher: failed (FileNotFoundError" in msg and "no_such_gate.py" in msg, msg
    assert took < 10 and starts(runner) == [], took


# ---------- only the hook script refused ----------

GATE = ("import os, sys\n"
        "data = sys.stdin.buffer.read()\n"
        "open(__file__ + '.starts', 'a').write(str(os.getpid()) + '\\n')\n"
        "sys.stdout.write('ответ %d %d' % (len(data), sum(data)))\n"
        "sys.stderr.write('gate ✓')\n"
        "sys.exit(CODE)\n")


def _real(name, code):
    """The real run_hook.py with a fake gate next to it."""
    root = h.fresh("s53_" + name)
    for f in ("run_hook.py", "hook_metrics.py"):
        shutil.copy2(h.SRC / "harness" / "hooks" / f, root / f)
    (root / "gate.py").write_text(GATE.replace("CODE", str(code)), encoding="utf-8")
    return root


def _gate_refused(seconds, root, hook_arg, lift_after):
    args = (hook_arg, "--harness-client=claude")
    with Deny(root / "gate.py") as d:
        if lift_after is None:
            return go(launch_cmd(seconds, root / "run_hook.py", *args), root)
        with lifting(d, root / "run_hook.py", lift_after):
            return go(patched(NOTE_REFUSED, seconds, root / "run_hook.py", *args), root)


def test_i_refused_hook_script_runs_in_a_fresh_process_with_its_own_result():
    def one(code):
        root = _real(f"i{code}", code)
        cp, took = _gate_refused(25, root, "gate.py", 3)
        return root, cp, took

    for code, (root, cp, took) in parallel(one, (0, 1, 2)).items():
        assert cp.returncode == code, (code, cp.returncode, cp.stderr)
        assert cp.stdout.decode("utf-8") == f"ответ {len(STDIN)} {sum(STDIN)}", cp.stdout[:200]
        assert cp.stderr.decode("utf-8") == "gate ✓", cp.stderr
        pids = starts(root / "gate.py")
        assert len(pids) == 1 and int(pids[0]) != cp.pid, (pids, cp.pid)
        assert 2.5 <= took < 15, took


def test_i_hook_script_refused_for_good_exits_2_in_time():
    root = _real("i_good", 0)
    cp, took = _gate_refused(6, root, "gate.py", None)
    assert cp.returncode == 2 and cp.stdout == b"", (cp.returncode, cp.stdout, cp.stderr)
    assert b"hook launcher: no answer from the hook within the time limit; blocked" in cp.stderr, cp.stderr
    assert 5.5 <= took <= 6 + hl.MARGIN_S, took
    assert starts(root / "gate.py") == []


def test_i_hook_given_with_a_path_is_looked_up_by_base_name():
    root = _real("i_path", 2)
    cp, took = _gate_refused(25, root, "C:/somewhere/else/gate.py", 3)
    assert cp.returncode == 2 and cp.stderr.decode("utf-8") == "gate ✓", (cp.returncode, cp.stderr)
    assert took >= 2.5 and len(starts(root / "gate.py")) == 1, took


# ---------- a child process that holds the hook's pipes ----------

LEAK = ("import subprocess, sys, time\n"
        "open(__file__ + '.starts', 'a').write('1\\n')\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], stdin=subprocess.DEVNULL)\n")


def test_j_hung_hook_with_a_child_holding_its_pipes_answers_in_time():
    runner, cwd = box("j_hang", LEAK + "time.sleep(60)\n")
    cp, took = go_refused(ROOM, runner, cwd, ["gate.py"], lift_after=1)
    need(starts(runner), "the hook never started")
    assert cp.returncode == 2 and b"hook launcher: no answer from the hook within the time limit; blocked" in cp.stderr, (cp.returncode, cp.stdout, cp.stderr)
    assert took <= ROOM + hl.MARGIN_S, took


def test_j_finished_hook_with_a_grandchild_on_the_streams_ends_the_launcher_at_once():
    def one(code):
        runner, cwd = box(f"j_done{code}", LEAK.replace("sleep(20)", "sleep(9)")
                          + "sys.stdout.write('out ✓')\nsys.stderr.write('err ✓')\n"
                            "open(__file__ + '.end', 'w').write(repr(time.time()))\n" + f"sys.exit({code})\n")
        with Deny(runner) as d, lifting(d, runner, 1):
            p = subprocess.Popen(patched(NOTE_REFUSED, 20, runner, "gate.py"), cwd=str(cwd), env=h.base_env(),
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                p.stdin.close()
                p.stdin = None
                p.wait(timeout=30)  # the launcher process, not the reader of its streams
                done = time.time()
                out, err = p.communicate(timeout=30)
            finally:
                p.kill()
        need(Path(str(runner) + ".end").exists(), "the hook never reached its end")
        ended = float(Path(str(runner) + ".end").read_text())
        print(f"INFO exit {code}: launcher ended {done - ended:.2f}s after the hook; "
              f"streams reached end-of-file {time.time() - ended:.1f}s after it")
        return p.returncode, out, err, done - ended

    for code, (rc, out, err, after) in parallel(one, (0, 2)).items():
        assert (rc, out.decode("utf-8"), err.decode("utf-8")) == (code, "out ✓", "err ✓"), (rc, out, err)
        assert after < 1.5, after


# ---------- exit 75 is also a hook's own right ----------

def test_k_hook_exit_75_with_other_text_is_not_repeated():
    _count_once("e75", "sys.stderr.write('temporary failure of my own')\nsys.exit(75)\n", 75)


# ---------- G: build.py ----------

def _baseline_build():
    root = h.fresh("s53_base")
    (root / "tools").mkdir()
    cp = subprocess.run(["git", "-C", str(h.SRC), "show", f"{BASE_REV}:tools/build.py"], capture_output=True)
    assert cp.returncode == 0, cp.stderr
    (root / "tools" / "build.py").write_bytes(cp.stdout)
    mod = _load("s53_build_base", root / "tools" / "build.py")
    mod.SRC = h.SRC / "harness"  # same registry as the new builder
    return mod


def _flat(cfg):
    return [(ev, g.get("matcher", ""), e) for ev, groups in cfg.items() for g in groups for e in g["hooks"]]


def test_g_claude_config_only_adds_the_launcher():
    hooks_dir = h.fresh("s53_g") / "hooks"
    new, old = build.hook_config("claude", hooks_dir, h.PY), _baseline_build().hook_config("claude", hooks_dir, h.PY)
    reg = json.loads((h.SRC / "harness" / "hooks" / "registry.json").read_text(encoding="utf-8"))
    want = [x for x in reg["hooks"] if "claude" in x]
    assert len(_flat(new)) == len(want) > 0
    assert sorted((ev, m, e["args"][-2], e["timeout"]) for ev, m, e in _flat(new)) == \
        sorted((x["event"], x["claude"], x["script"], x["timeout"]) for x in want)
    assert list(new) == list(old)
    stripped = json.loads(json.dumps(new))
    for _, _, e in _flat(stripped):
        a = e["args"]
        assert a[:4] == ["-s", "-X", "utf8", "-c"] and a[4] == hl.LAUNCHER, a[:4]
        assert int(a[5]) == max(1, e["timeout"] - hl.MARGIN_S), (a[5], e["timeout"])
        assert a[6] == str(hooks_dir / "run_hook.py") and a[-1] == "--harness-client=claude", a[6:]
        del a[3:6]
    assert stripped == old


def test_g_codex_config_is_unchanged():
    hooks_dir = h.fresh("s53_gx") / "hooks"
    assert build.hook_config("codex", hooks_dir, h.PY) == _baseline_build().hook_config("codex", hooks_dir, h.PY)


def test_g_launcher_text_is_safe_on_a_command_line():
    import re
    assert '"' not in hl.LAUNCHER
    assert hl.LAUNCHER.startswith(hl.MARK + "\n") and ic.LAUNCHER_MARK == hl.MARK
    assert not re.search(r"[\w.-]+\.py\b", hl.LAUNCHER)


def test_g_a_built_command_runs():
    root = h.fresh("s53_g_run")
    shutil.copytree(h.SRC / "harness" / "hooks", root / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    (root / "hooks" / "fake_gate.py").write_text("import sys\nsys.stderr.write('no')\nsys.exit(2)\n", encoding="utf-8")
    entry = _flat(build.hook_config("claude", root / "hooks", h.PY))[0][2]
    args = list(entry["args"])
    args[-2] = "fake_gate.py"
    cp, _ = go([entry["command"], *args], root, inp=b"{}")
    assert (cp.returncode, cp.stderr) == (2, b"no"), (cp.returncode, cp.stderr)


# ---------- H: install ----------

class Home:
    def __init__(self, name):
        self.root = h.fresh("s53_h_" + name)
        self.home, self.src = self.root / "home", self.root / "src"
        (self.home / "hooks").mkdir(parents=True)
        shutil.copytree(h.SRC / "harness" / "hooks", self.src / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
        self.new = build.hook_config("claude", self.home / "hooks", h.PY)
        (self.src / "agents").mkdir()
        (self.src / "agents" / "reviewer.md").write_text("agent", encoding="utf-8")
        (self.src / "skills" / "sample").mkdir(parents=True)
        (self.src / "skills" / "sample" / "SKILL.md").write_text("skill", encoding="utf-8")
        (self.src / "settings.hooks.json").write_text(json.dumps({"hooks": self.new}), encoding="utf-8")
        self.old = _baseline_build().hook_config("claude", self.home / "hooks", h.PY)

    def foreign(self):
        runner = str(self.home / "hooks" / "run_hook.py")
        return [
            {"type": "command", "command": h.PY, "args": ["-c", "print('run_hook.py')"]},
            {"type": "command", "command": h.PY, "args": ["-s", "-c", "print(1)", "25", runner, "go_gate.py",
                                                          "--harness-client=claude"]},
            {"type": "command", "command": f'python -c "print(2)" {runner} go_gate.py'},
            {"type": "command", "command": "python C:/mine/notify.py"},
        ]

    def settings(self, hooks):
        (self.home / "settings.json").write_text(json.dumps({"model": "x", "hooks": hooks}), encoding="utf-8")

    def install(self, n):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = ic.install(self.home, self.root / f"snap{n}", self.src)
        assert rc == 0, out.getvalue()[-2000:]
        return json.loads((self.home / "settings.json").read_text(encoding="utf-8"))


def _with_foreign(hooks, foreign):
    hooks = json.loads(json.dumps(hooks))
    hooks.setdefault("PreToolUse", []).append({"matcher": "Bash", "hooks": foreign})
    return hooks


def _key(entries):
    return sorted(json.dumps([ev, m, e], sort_keys=True) for ev, m, e in entries)


def _expected(home):
    return _key(_flat(home.new) + [("PreToolUse", "Bash", e) for e in home.foreign()])


def test_h_old_direct_commands_are_upgraded_and_foreign_hooks_kept():
    x = Home("upgrade")
    x.settings(_with_foreign(x.old, x.foreign()))
    first = x.install(1)
    assert first["model"] == "x"
    assert _key(_flat(first["hooks"])) == _expected(x)
    second = x.install(2)
    assert second["hooks"] == first["hooks"]


def test_h_launcher_commands_with_another_limit_are_replaced_not_duplicated():
    x = Home("limit")
    stale = json.loads(json.dumps(x.new))
    for _, _, e in _flat(stale):
        e["args"][5] = str(int(e["args"][5]) + 7)
        e["timeout"] += 7
    x.settings(_with_foreign(stale, x.foreign()))
    assert _key(_flat(x.install(1)["hooks"])) == _expected(x)


def test_h_earlier_launcher_text_with_the_mark_is_replaced_not_duplicated():
    x = Home("earlier")
    stale = json.loads(json.dumps(x.new))
    for _, _, e in _flat(stale):
        e["args"][4] = hl.MARK + "\nprint('an earlier launcher')"
    x.settings(_with_foreign(stale, x.foreign()))
    first = x.install(1)
    assert _key(_flat(first["hooks"])) == _expected(x), (len(_flat(first["hooks"])), len(_expected(x)))
    assert x.install(2)["hooks"] == first["hooks"]


def test_h_marked_command_with_a_runner_outside_the_home_is_kept():
    x = Home("outside")
    other = [{"type": "command", "command": h.PY,
              "args": ["-s", "-c", text, "25", runner, "go_gate.py", "--harness-client=claude"]}
             for text in (hl.LAUNCHER, hl.MARK + "\nprint(1)")
             for runner in ("C:/mine/run_hook.py", str(x.root / "elsewhere" / "hooks" / "run_hook.py"))]
    other.append({"type": "command", "command": h.PY,  # the mark is not the whole first line
                  "args": ["-c", hl.MARK + " of mine\nprint(1)", "25", str(x.home / "hooks" / "run_hook.py"),
                           "go_gate.py", "--harness-client=claude"]})
    x.settings(_with_foreign(x.old, other))
    assert _key(_flat(x.install(1)["hooks"])) == _key(_flat(x.new) + [("PreToolUse", "Bash", e) for e in other])


# ---------- L: errors of the launcher itself ----------

def patched(prelude, seconds, runner, *args):
    """The launcher text behind a prelude. The prelude is inherited by the fresh processes (the launcher repeats its own
    -c code); `PARENT` is true in the first process only."""
    code = "import sys\nPARENT = ':' not in (sys.argv[1:] or [''])[0]\n" + prelude + "\n" + hl.LAUNCHER
    return [h.PY, "-s", "-X", "utf8", "-c", code, *([str(seconds)] if seconds is not None else []),
            *([str(runner)] if runner is not None else []), *args]


def closed(cp, what):
    assert cp.returncode == 2 and cp.stdout == b"", (what, cp.returncode, cp.stdout[:200], cp.stderr[-400:])


FAILURES = {
    "popen": "import subprocess\ndef boom(*a, **k): raise OSError('boom')\nsubprocess.Popen = boom",
    "thread": "import threading\ndef boom(self): raise RuntimeError(\"can't start new thread\")\n"
              "threading.Thread.start = boom",
    "import_subprocess": "sys.modules['subprocess'] = None",
    "import_runpy": "sys.modules['runpy'] = None",
}


def test_l_launcher_failures_on_the_refused_path_exit_2():
    runner, _ = box("l_refused")
    with Deny(runner):
        for name, prelude in FAILURES.items():
            if name == "import_runpy":
                continue
            cp, _t = go(patched(prelude, 6, runner, "gate.py", "0"), runner.parent)
            closed(cp, name)
            if name == "popen":
                assert b"hook launcher: failed (OSError: boom" in cp.stderr, (name, cp.stderr)
            else:
                print(f"INFO {name}: stderr {cp.stderr[:80]!r}")


def test_l_failing_runpy_import_exits_2():
    runner, _ = box("l_runpy")
    cp, _t = go(patched(FAILURES["import_runpy"], 6, runner, "gate.py", "0"), runner.parent)
    closed(cp, "runpy")
    assert starts(runner) == []


def test_l_bad_seconds_on_the_refused_path_exits_2():
    runner, _ = box("l_sec")
    with Deny(runner):
        cp, _t = go(launch_cmd("abc", runner, "gate.py"), runner.parent)
    closed(cp, "seconds")


def test_l_missing_hook_argument_exits_2():
    runner, _ = box("l_nohook")
    cp, _t = go(launch_cmd(6, runner), runner.parent)
    closed(cp, "no hook")


def test_l_missing_runner_and_seconds_arguments_exit_2():
    runner, _ = box("l_noargs")
    base = [h.PY, "-s", "-X", "utf8", "-c", hl.LAUNCHER]
    got = {}
    for name, extra in (("no arguments", []), ("seconds only", ["6"])):
        cp, _t = go([*base, *extra], runner.parent)
        got[name] = (cp.returncode, cp.stdout, cp.stderr.decode("utf-8", "replace").strip().splitlines()[-1:])
    assert all(v[0] == 2 and v[1] == b"" for v in got.values()), got


def test_l_failing_clean_up_thread_still_answers_2_by_the_deadline():
    fired = h.fresh("s53_l_fired") / "fired"
    prelude = ("import threading\nif PARENT:\n    real = threading.Thread.start\n    def boom(self):\n"
               "        if getattr(self._target, '__name__', '') == 'say':\n"
               f"            open(r'{fired}', 'w').close()\n            raise RuntimeError('no thread')\n"
               "        real(self)\n    threading.Thread.start = boom")
    rc, took, pid, left = hung(prelude, "l_helper_say")
    assert fired.exists(), "the patched thread start never fired"
    assert rc == 2 and took <= ROOM + hl.MARGIN_S, (rc, took)
    assert not left, "the hook process survived although the launcher answered"


# ---------- M: the deadline ----------

def test_m_stdin_never_closed_exits_2_by_the_deadline():
    for seconds in (1, 5):
        runner, cwd = box(f"m_stdin{seconds}")
        with Deny(runner):
            t0 = time.monotonic()
            p = subprocess.Popen(launch_cmd(seconds, runner, "gate.py", "0"), cwd=str(cwd), env=h.base_env(),
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                p.wait(timeout=seconds + 10)
                took = time.monotonic() - t0
                out, err = p.stdout.read(), p.stderr.read()
            finally:
                p.kill()
                p.communicate()
        assert p.returncode == 2 and out == b"" and b"blocked" in err, (p.returncode, out, err)
        assert took <= seconds + hl.MARGIN_S, (seconds, took)


def test_m_slow_process_start_exits_2_by_the_deadline():
    prelude = ("import subprocess, time\nif PARENT:\n    real = subprocess.Popen\n"
               "    def slow(*a, **k):\n        time.sleep(30)\n        return real(*a, **k)\n"
               "    subprocess.Popen = slow")
    runner, _ = box("m_slow")
    with Deny(runner):
        cp, took = go(patched(prelude, 4, runner, "gate.py", "0"), runner.parent)
    closed(cp, "slow start")
    assert b"hook launcher: no answer" in cp.stderr, cp.stderr
    assert took <= 4 + hl.MARGIN_S, took


# ---------- N: a hook that did run is never started again ----------

def test_n_hook_exit_75_that_imitates_the_launcher_is_not_repeated():
    for i, text in enumerate(("hook launcher: refused", "hook launcher: 0123456789abcdef")):
        _count_once(f"imit{i}", f"sys.stderr.write('{text}\\n')\nsys.exit(75)\n", 75)


# ---------- O: nothing of the hook survives a timeout ----------

def _spawn(script, *args):
    return (f"subprocess.Popen([sys.executable, '-c', {script!r}, {', '.join(args)}], stdin=subprocess.DEVNULL, "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)")


WRITER = ("import os, sys, time\nm = sys.argv[1]\nopen(m + '.alive', 'w').close()\n"
          "for i in range(3000):\n    if os.path.exists(m + '.go'):\n        open(m + '.late', 'w').close()\n        break\n"
          "    time.sleep(0.05)")


def _survived(runner):
    """After the answer: tell the descendant to write; True when it still could."""
    mark = str(runner) + ".w"
    need(Path(mark + ".alive").exists(), "the descendant never started, so nothing was tested")
    Path(mark + ".go").write_text("")
    time.sleep(5)
    return Path(mark + ".late").exists()


def _survivors(name, hook_body, limit=ROOM):
    runner, cwd = box(name, "import subprocess, sys, time\nmark = __file__ + '.w'\n" + hook_body + "\ntime.sleep(60)\n")
    cp, took = go_refused(limit, runner, cwd, ["gate.py"], lift_after=1)
    assert took <= limit + hl.MARGIN_S, took
    assert not _survived(runner), "a descendant of the hook was still alive after the timeout"
    assert cp.returncode == 2 and b"hook launcher: no answer from the hook within the time limit; blocked" in cp.stderr, (cp.returncode, cp.stderr)


def test_o_child_is_ended_on_timeout():
    _survivors("o_child", _spawn(WRITER, "mark"))


def test_o_grandchild_is_ended_on_timeout():
    mid = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {WRITER!r}, sys.argv[1]]); time.sleep(60)"
    _survivors("o_grand", _spawn(mid, "mark"), limit=25)  # three process starts in a row


def _orphaning(mark):
    """An intermediate that starts the writer and ends at once."""
    mid = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {WRITER!r}, sys.argv[1]])"
    return _spawn(mid, mark) + ".wait()"


def test_o_grandchild_whose_parent_already_ended_is_ended_on_timeout():
    _survivors("o_orphan", _orphaning("mark"), limit=25)


# a hook that starts a child, a grandchild and a grandchild whose parent ends at once
_MID = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {WRITER!r}, sys.argv[1]]); time.sleep(60)"
THREE = ("import os, subprocess, sys, time\n" + _spawn(WRITER, "__file__ + '.c'") + "\n" + _spawn(_MID, "__file__ + '.g'")
         + "\n" + _orphaning("__file__ + '.o'") + "\n"
         "while not all(os.path.exists(__file__ + x + '.alive') for x in ('.c', '.g', '.o')):\n    time.sleep(0.05)\n")


def _three_survivors(runner):
    marks = {x: str(runner) + x for x in (".c", ".g", ".o")}
    for x, m in marks.items():
        need(Path(m + ".alive").exists(), f"descendant {x} never started")
        Path(m + ".go").write_text("")
    time.sleep(5)
    return [x for x, m in marks.items() if Path(m + ".late").exists()]


# ---------- J2: the job object ----------

def test_v_job_that_cannot_be_made_or_joined_blocks_and_the_hook_never_runs():
    for name in ("CreateJobObjectW", "AssignProcessToJobObject"):
        prelude = (FIRST_REFUSED + "\nif PARENT:\n    import ctypes\n    real_dll = ctypes.WinDLL\n    def dll(*a, **k):\n"
                   f"        lib = real_dll(*a, **k)\n        lib.{name} = lambda *x: 0\n        return lib\n"
                   "    ctypes.WinDLL = dll")
        runner, _ = box("v_" + name)
        cp, took = go(patched(prelude, 20, runner, "gate.py", "0"), runner.parent)
        closed(cp, name)
        assert b"hook launcher: failed (OSError" in cp.stderr, (name, cp.stderr)
        assert starts(runner) == [] and took < 20, (name, starts(runner), took)


def test_v_normal_end_passes_the_code_on_and_leaves_the_process_it_started():
    for code in (0, 2):
        runner, cwd = box(f"v_keep{code}", "import subprocess, sys\n" + _spawn(WRITER, "__file__ + '.w'")
                                            + f"\nsys.exit({code})\n")
        cp, _ = go_refused(25, runner, cwd, ["gate.py"], lift_after=1)
        assert cp.returncode == code, (code, cp.returncode, cp.stderr)
        for _i in range(600):
            if Path(str(runner) + ".w.alive").exists():
                break
            time.sleep(0.05)
        assert _survived(runner), (code, "the process the hook left behind was ended by a normal end")  # and it ends now


OUTER_JOB = ("import ctypes, subprocess, sys\n"
             "k = ctypes.WinDLL('kernel32', use_last_error=True)\n"
             "k.CreateJobObjectW.restype = k.GetCurrentProcess.restype = ctypes.c_void_p\n"
             "job = ctypes.c_void_p(k.CreateJobObjectW(None, None))\n"
             "assert k.AssignProcessToJobObject(job, ctypes.c_void_p(k.GetCurrentProcess()))\n"
             "rc = subprocess.run(sys.argv[1:]).returncode\n"
             "sys.stdout.write('|outer alive')\n"
             "sys.exit(rc)\n")


def test_v_launcher_inside_another_job_still_serves_and_still_ends_its_tree():
    def inside(limit, runner):
        with Deny(runner) as d, lifting(d, runner, 1):
            return go([h.PY, "-s", "-X", "utf8", "-c", OUTER_JOB, *patched(NOTE_REFUSED, limit, runner, "gate.py")],
                      runner.parent)[0]

    runner, _ = box("v_nest_ok", "import sys\nsys.stdout.write('served')\nsys.stdout.flush()\nsys.exit(3)\n")
    cp = inside(25, runner)
    assert (cp.returncode, cp.stdout, cp.stderr) == (3, b"served|outer alive", b""), (cp.returncode, cp.stdout, cp.stderr)
    runner, _ = box("v_nest_hang", THREE + "time.sleep(60)\n")
    cp = inside(25, runner)
    assert cp.returncode == 2 and cp.stdout == b"|outer alive" and b"hook launcher: no answer" in cp.stderr, \
        (cp.returncode, cp.stdout, cp.stderr)
    assert _three_survivors(runner) == []


# ---------- P: like a direct start ----------

ARGV = ("import json, sys\nprint(json.dumps([sys.argv, sys.orig_argv, __name__], ensure_ascii=False))\n")


def test_p_argv_and_orig_argv_are_those_of_a_direct_start():
    runner, cwd = box("p_argv", ARGV)
    args = ["gate.py", "--harness-client=claude", "ü two"]
    d, _ = go(direct_cmd(runner, *args), cwd)
    same(d, go(launch_cmd(25, runner, *args), cwd)[0])
    same(d, go_refused(25, runner, cwd, args, lift_after=2)[0])


def test_p_unhandled_hook_exception_through_run_hook_matches_a_direct_start():
    root = _real("p_exc", 0)
    (root / "gate.py").write_text("raise ValueError('boom ✓')\n", encoding="utf-8")
    args = ["gate.py", "--harness-client=claude"]
    d, _ = go(direct_cmd(root / "run_hook.py", *args), root)
    assert d.returncode == 1 and b"Traceback" in d.stderr and "ValueError: boom ✓" in d.stderr.decode("utf-8"), d.stderr
    same(d, go(launch_cmd(25, root / "run_hook.py", *args), root)[0])
    same(d, _gate_refused(25, root, "gate.py", 2)[0])


# ---------- Q: only the first process is refused ----------

def test_q_first_process_refused_for_good_fresh_child_serves_the_hook_once():
    prelude = ("import builtins\nif PARENT:\n    real = builtins.open\n    def refuse(f, *a, **k):\n"
               "        if str(f).endswith('run_fake.py'): raise PermissionError(13, 'Permission denied', str(f))\n"
               "        return real(f, *a, **k)\n    builtins.open = refuse")
    runner, cwd = box("q")
    args = ["gate.py", "2", "ü"]
    cp, took = go(patched(prelude, 20, runner, *args), runner.parent)
    assert len(starts(runner)) == 1 and int(starts(runner)[0]) != cp.pid, (starts(runner), cp.pid)
    assert took < 8, took
    same(go(direct_cmd(runner, *args), runner.parent)[0], cp)


def test_q_large_output_of_the_fresh_process_is_complete():
    runner, cwd = box("q_big", "import sys\nsys.stdout.buffer.write(b'o' * 3_000_000)\n"
                               "sys.stderr.buffer.write(b'e' * 1_000_000)\nsys.exit(2)\n")
    cp, _ = go_refused(25, runner, cwd, ["gate.py"], lift_after=1)
    assert cp.returncode == 2 and cp.stdout == b"o" * 3_000_000 and cp.stderr == b"e" * 1_000_000, \
        (cp.returncode, len(cp.stdout), len(cp.stderr))


# ---------- R: installer and CRLF ----------

def test_r_earlier_launcher_with_crlf_line_ends_is_recognised():
    x = Home("crlf")
    stale = json.loads(json.dumps(x.new))
    for _, _, e in _flat(stale):
        e["args"][4] = (hl.MARK + "\nprint('an earlier launcher')\n").replace("\n", "\r\n")
    x.settings(_with_foreign(stale, x.foreign()))
    got = x.install(1)
    assert _key(_flat(got["hooks"])) == _expected(x), (len(_flat(got["hooks"])), len(_expected(x)))


# ---------- S: a hook that finishes about at the limit ----------

FIRST_REFUSED = ("import builtins\nif PARENT:\n    real = builtins.open\n    def refuse(f, *a, **k):\n"
                 "        if str(f).endswith('run_fake.py'): raise PermissionError(13, 'Permission denied', str(f))\n"
                 "        return real(f, *a, **k)\n    builtins.open = refuse")
# the first process notes when its watchdog is armed; the hook sleeps to an offset from that moment plus the limit
ARMED = ("if PARENT:\n    import os, threading, time\n    class Armed(threading.Timer):\n        def start(self):\n"
         "            with real(sys.argv[4] + '.tmp', 'w') as f: f.write(repr(time.time()))\n"
         "            os.replace(sys.argv[4] + '.tmp', sys.argv[4])\n            super().start()\n"
         "    threading.Timer = Armed")
RACE = ("import subprocess, sys, time\n"
        "sys.stdout.write('begin|'); sys.stdout.flush(); sys.stderr.write('begin|'); sys.stderr.flush()\n"
        "if sys.argv[4] == 'leak':\n"
        "    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(7)'], stdin=subprocess.DEVNULL)\n"
        "time.sleep(max(0, float(open(sys.argv[2]).read()) + 3 + float(sys.argv[5]) - time.time()))\n"
        "sys.stdout.write('o' * 300_000 + '|end'); sys.stderr.write('|end')\n"
        "sys.exit(int(sys.argv[3]))\n")


def test_s_finishing_at_the_limit_gives_its_whole_result_or_exit_2():
    limit = 3  # the same 3 as in RACE
    whole = b"begin|" + b"o" * 300_000 + b"|end"
    runner, cwd = box("s_race", RACE)

    def one(case):
        offset, code, mode = case
        args = ["gate.py", str(runner) + f".armed{mode}{offset}", str(code), mode, str(offset)]
        return go(patched(FIRST_REFUSED + "\n" + ARMED, limit, runner, *args), runner.parent)

    # no elapsed-time check: the subject is the exit code around the limit; go() has a hang bound
    cases = [(n / 10, (0, 2)[i % 2], mode) for mode in ("plain", "leak") for i, n in enumerate(range(-16, 12, 2))]
    seen = {"own": [], "blocked": []}
    for i in range(0, len(cases), 4):
        for case, (cp, took) in parallel(one, cases[i:i + 4]).items():
            what = (case, cp.returncode, len(cp.stdout), cp.stdout[:20], cp.stderr[-200:], took)
            if cp.returncode == 2 and b"hook launcher: no answer" in cp.stderr:
                seen["blocked"].append(case)
            else:
                assert (cp.returncode, cp.stdout, cp.stderr) == (case[1], whole, b"begin||end"), what
                seen["own"].append(case)
    for mode in ("plain", "leak"):
        got = {k: sum(c[2] == mode for c in v) for k, v in seen.items()}
        got["own exit 2"] = sum(c[2] == mode and c[1] == 2 for c in seen["own"])
        print(f"INFO race ({mode}): {got}")
        need(got["own"] and got["blocked"], f"the {mode} runs did not straddle the limit: {got}")


# ---------- T: the inherited-stream design ----------

def alive(pid):
    import ctypes
    k = ctypes.windll.kernel32
    hnd = k.OpenProcess(0x1000, False, int(pid))
    if not hnd:
        return False
    code = ctypes.c_ulong()
    k.GetExitCodeProcess(hnd, ctypes.byref(code))
    k.CloseHandle(hnd)
    return code.value == 259


def hung(prelude, name, body="import time\ntime.sleep(40)\n", limit=ROOM):
    """Start a hung hook through the refused path with stdout and stderr never drained: (exit code, seconds, hook pid, hook alive 1 s later while the pipes are still open)."""
    runner, _ = box(name, "import os\nopen(__file__ + '.pid', 'w').write(str(os.getpid()))\n" + body)
    with Deny(runner) as d, lifting(d, runner, 1):
        t0 = time.monotonic()
        p = subprocess.Popen(patched(NOTE_REFUSED + "\n" + prelude, limit, runner, "gate.py"), cwd=str(runner.parent), env=h.base_env(),
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            try:
                p.wait(timeout=limit + hl.MARGIN_S + 5)
            except subprocess.TimeoutExpired:
                raise AssertionError(f"no answer {limit + hl.MARGIN_S + 5} s after the start with a limit of {limit} s")
            took = time.monotonic() - t0
            ANSWERS.append((took - limit, limit))
            need(Path(str(runner) + ".pid").exists(), "the hook never started")
            pid = Path(str(runner) + ".pid").read_text()
            time.sleep(1)
            return p.returncode, took, pid, alive(pid)
        finally:
            p.kill()


def test_t_blocked_stderr_exits_2_and_the_hook_is_dead():
    rc, took, pid, left = hung("", "t_block", "import sys, time\nsys.stderr.write('e' * 1_000_000)\ntime.sleep(40)\n")
    assert rc == 2 and took <= ROOM + hl.MARGIN_S, (rc, took)
    assert not left, "the hook process is still alive after the timeout (its stderr is still not drained)"


def test_t_full_stderr_pipe_exits_2_and_the_whole_tree_is_gone():
    runner, _ = box("t_full", THREE + "open(__file__ + '.pid', 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    r, w = os.pipe()
    limit = 25
    try:
        assert os.write(w, b"x" * 4096) == 4096  # the capacity of the pipe: no write is left pending
        with Deny(runner) as d, lifting(d, runner, 1):
            t0 = time.monotonic()
            p = subprocess.Popen(patched(NOTE_REFUSED, limit, runner, "gate.py"), cwd=str(runner.parent), env=h.base_env(),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=w)
            try:
                try:
                    p.wait(timeout=limit + hl.MARGIN_S + 5)
                except subprocess.TimeoutExpired:
                    raise AssertionError("no answer long after the limit")
                took = time.monotonic() - t0
                ANSWERS.append((took - limit, limit))
                time.sleep(1)
                pid_file = Path(str(runner) + ".pid")
                need(pid_file.exists(), "the hook never started")
                left = alive(pid_file.read_text())
            finally:
                p.kill()
    finally:
        os.close(r)
        os.close(w)
    gone = _three_survivors(runner)
    assert p.returncode == 2 and took <= limit + hl.MARGIN_S and not left and gone == [], (p.returncode, took, left, gone)


def test_t_slow_readability_check_exits_2_by_the_deadline():
    prelude = ("import builtins, time\nif PARENT:\n    real = builtins.open\n    def slow(f, *a, **k):\n"
               "        if str(f).endswith('run_fake.py'): time.sleep(30)\n        return real(f, *a, **k)\n"
               "    builtins.open = slow")
    runner, _ = box("t_slowopen")
    cp, took = go(patched(prelude, 4, runner, "gate.py", "0"), runner.parent)
    closed(cp, "slow open")
    assert b"no answer" in cp.stderr and took <= 4 + hl.MARGIN_S and starts(runner) == [], (cp.stderr, took)


def test_t_process_created_after_the_deadline_does_not_run_the_hook():
    prelude = ("import subprocess, time\nif PARENT:\n    real = subprocess.Popen\n"
               "    def late(*a, **k):\n        if a[0][0] != 'taskkill': time.sleep(4)\n        return real(*a, **k)\n"
               "    subprocess.Popen = late")
    runner, _ = box("t_late")
    with Deny(runner) as d:
        timer = threading.Timer(1, d.lift)
        timer.start()
        try:
            cp, took = go(patched(prelude, 3, runner, "gate.py", "0"), runner.parent)
        finally:
            timer.cancel()
    closed(cp, "late process")
    time.sleep(1)
    assert starts(runner) == [] and took <= 3 + hl.MARGIN_S, (starts(runner), took)


def test_t_child_started_with_a_passed_deadline_never_runs_the_hook():
    runner, cwd = box("t_past")

    def one(i):
        return go(launch_cmd(f"{time.time() - 1}:123456", runner, "gate.py", "0"), cwd)[0]

    bad = []
    for _ in range(10):
        bad += [cp.returncode for cp in parallel(one, range(6)).values() if cp.returncode != 2 or cp.stdout]
    assert not bad and starts(runner) == [], (f"hook ran in {len(starts(runner))} of 60 starts", bad[:5])


NO_TIMER = ("import threading\nclass Never:\n    def __init__(self, *a, **k): pass\n    def start(self): pass\n"
            "    def cancel(self): pass\nthreading.Timer = Never")


def test_t_passed_deadline_without_the_timer_thread_still_never_runs_the_hook():
    runner, cwd = box("t_past_notimer")
    for seconds in (f"{time.time() - 1}:123456", "-1"):  # a fresh child, and a first process already out of time
        cp, took = go(patched(NO_TIMER, seconds, runner, "gate.py", "0"), runner.parent)
        closed(cp, seconds)
        assert b"no answer" in cp.stderr and took < 0 + hl.MARGIN_S, (seconds, cp.stderr, took)
    assert starts(runner) == []
    # the patch itself does not stop a hook that is in time
    cp, _ = go(patched(NO_TIMER, f"{time.time() + 60}:123456", runner, "gate.py", "0"), runner.parent)
    assert cp.returncode == 0 and len(starts(runner)) == 1, (cp.returncode, cp.stderr)


DENIAL = ('{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", '
          '"permissionDecisionReason": "ні ✓"}}')


def test_t_denial_json_and_megabyte_streams_arrive_complete_through_the_refused_path():
    blob = bytes(range(256)) * 4096  # 1 MiB of every byte value
    body = ("import sys\nd = sys.stdin.buffer.read()\nif sys.argv[2] == 'deny':\n"
            f"    sys.stdout.buffer.write({DENIAL!r}.encode('utf-8'))\nelse:\n"
            "    sys.stdout.buffer.write(d)\n    sys.stderr.buffer.write(d[::-1])\n")
    for mode, want_out, want_err in (("deny", DENIAL.encode("utf-8"), b""), ("echo", blob, blob[::-1])):
        runner, cwd = box("t_big_" + mode, body)
        cp, _ = go_refused(25, runner, cwd, ["gate.py", mode], lift_after=2, inp=blob)
        assert cp.returncode == 0 and cp.stdout == want_out and cp.stderr == want_err, \
            (mode, cp.returncode, len(cp.stdout), len(cp.stderr), cp.stderr[:200])


def test_t_refused_path_keeps_the_streams_under_every_client_start_flag():
    flags = {"none": 0, "no window": subprocess.CREATE_NO_WINDOW, "detached": subprocess.DETACHED_PROCESS,
             "new group": subprocess.CREATE_NEW_PROCESS_GROUP,
             "new console": subprocess.CREATE_NEW_CONSOLE}
    body = "import sys\nd = sys.stdin.buffer.read()\nsys.stdout.buffer.write(b'got ' + d)\nsys.stderr.write('err')\nsys.exit(3)\n"

    def one(name):
        runner, cwd = box("t_flag_" + name.replace(" ", ""), body)
        with Deny(runner) as d, lifting(d, runner, 1):
            cp = subprocess.run(patched(NOTE_REFUSED, 20, runner, "gate.py"), cwd=str(cwd), env=h.base_env(),
                                input=b"in", capture_output=True, timeout=40, creationflags=flags[name])
        return cp.returncode, cp.stdout, cp.stderr

    got = parallel(one, list(flags))
    assert all(v == (3, b"got in", b"err") for v in got.values()), got


def test_t_planted_modules_are_not_imported_on_either_path():
    runner, cwd = box("t_plant", "import json, runpy, subprocess, threading, time, sys\nsys.exit(0)\n")
    assert {"subprocess", "threading", "time", "runpy", "json"} <= set(PLANTED)
    cp, _ = go(launch_cmd(20, runner, "gate.py"), cwd)
    assert cp.returncode == 0, cp.stderr
    cp, _ = go_refused(20, runner, cwd, ["gate.py"], lift_after=2)
    assert cp.returncode == 0, cp.stderr
    no_planted(cwd)


def test_t_planted_taskkill_in_the_project_folder_is_not_run():
    def one(kind):
        runner, cwd = box("t_taskkill_" + kind, "import subprocess, sys, time\nmark = __file__ + '.w'\n"
                          + _spawn(WRITER, "mark") + "\ntime.sleep(60)\n")
        ran = cwd.parent / "planted_taskkill_ran"
        if kind == "exe":
            shutil.copy2(Path(os.environ["SystemRoot"]) / "System32" / "hostname.exe", cwd / "taskkill.exe")
        else:
            (cwd / "taskkill.cmd").write_text(f'@echo off\r\necho x > "{ran}"\r\n', encoding="utf-8")
        cp, _ = go_refused(ROOM, runner, cwd, ["gate.py"], lift_after=1)
        assert cp.returncode == 2, (kind, cp.returncode, cp.stderr)
        survived = _survived(runner)
        return ran.exists(), survived

    saved = os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)  # a client may not set it
    try:
        assert "NoDefaultCurrentDirectoryInExePath" not in h.base_env()
        got = parallel(one, ("exe", "cmd"))
    finally:
        if saved is not None:
            os.environ["NoDefaultCurrentDirectoryInExePath"] = saved
    assert got == {"exe": (False, False), "cmd": (False, False)}, ("(planted file ran, child survived)", got)


def test_t_detached_start_serves_the_refused_path_and_ends_a_hung_hook():
    def start(name, body, limit, inp):
        runner, cwd = box(name, "import os, sys, time\nopen(__file__ + '.pid', 'w').write(str(os.getpid()))\n" + body)
        with Deny(runner) as d, lifting(d, runner, 1):
            t0 = time.monotonic()
            cp = subprocess.run(patched(NOTE_REFUSED, limit, runner, "gate.py"), cwd=str(cwd), env=h.base_env(), input=inp,
                                capture_output=True, timeout=limit + 20, creationflags=subprocess.DETACHED_PROCESS)
            took = time.monotonic() - t0
        need(Path(str(runner) + ".pid").exists(), "the hook never started")
        return cp, took, Path(str(runner) + ".pid").read_text()

    blob = bytes(range(256)) * 4096
    cp, took, _ = start("t_det_ok", "sys.stdout.buffer.write(sys.stdin.buffer.read())\nsys.stderr.write('e')\nsys.exit(2)\n",
                        20, blob)
    assert (cp.returncode, cp.stdout, cp.stderr) == (2, blob, b"e") and took < 10, (cp.returncode, len(cp.stdout), cp.stderr[:200], took)
    cp, took, pid = start("t_det_hang", "time.sleep(40)\n", ROOM, b"")
    time.sleep(0.5)
    assert cp.returncode == 2 and b"no answer" in cp.stderr and took <= ROOM + hl.MARGIN_S, (cp.returncode, cp.stderr, took)
    assert not alive(pid), "the hung hook survived the timeout"


# ---------- U: the timing contract ----------

def test_u_answer_comes_before_the_limit_plus_margin():
    """The contract: for a client limit T the launcher gets T - MARGIN_S and answers before T. Measured once, from the
    start of the process, with a hung hook behind a refused runner; never retried."""
    timeout = 12 + hl.MARGIN_S
    limit = int(hl.launcher_args(timeout)[2])
    runner, cwd = box("u_time", "import time\ntime.sleep(60)\n")
    cp, took = go_refused(limit, runner, cwd, ["gate.py"], lift_after=1)
    print(f"INFO timing contract: limit {limit} s, MARGIN_S {hl.MARGIN_S} s, answered after {took:.2f} s "
          f"({took - limit:.2f} s past the limit)")
    assert cp.returncode == 2 and b"hook launcher: no answer" in cp.stderr, (cp.returncode, cp.stderr)
    assert took < limit + hl.MARGIN_S, (took, limit, hl.MARGIN_S)


if __name__ == "__main__":
    assert os.name == "nt", "Windows only (icacls)"
    picked = sys.argv[1:]
    g = {k: v for k, v in globals().items() if not picked or any(k.startswith(p) for p in picked)}
    code = h.run_all(g)
    if ANSWERS:
        worst = max(ANSWERS)
        print(f"ANSWERS at the time limit: {len(ANSWERS)}, slowest {worst[0]:.2f} s past a limit of {worst[1]:g} s, "
              f"over 2.5 s past: {sum(a[0] > 2.5 for a in ANSWERS)}")
    raise SystemExit(code)
