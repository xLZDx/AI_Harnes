"""Shared helpers for the harness v2 functional tests (plain Python, no pytest)."""
from __future__ import annotations

import contextlib
import ctypes
import faulthandler
import functools
import hashlib
import importlib.util
import io
import json
import locale
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import types
import uuid
import warnings
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PY = sys.executable
SRC = Path(__file__).resolve().parent.parent
TOOLS = SRC / "tools"
TMP_ROOT = Path(r"D:\tmp\harness_v2_tests")
if os.environ.get("TESTSTAND") == "1":  # on the second laptop everything stays inside the folder of the stand
    TMP_ROOT = SRC.parent / "_tmp" / "harness_v2_tests"



def _low_priority() -> bool:
    """A test run uses every processor. Below normal priority the programs of the person at the machine come first;
    Windows gives the same class to every child. False when it cannot be set: the run goes on as before."""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.kernel32.SetPriorityClass(ctypes.c_void_p(-1), subprocess.BELOW_NORMAL_PRIORITY_CLASS))
    except (OSError, AttributeError):
        return False


_low_priority()


# One folder per run, with a short name (installer paths come close to the 260 characters of Windows). In one common folder with 100,000 entries every install took 5 s longer, because
# the installer lists each folder above its target. The parallel mode hands the folder on to its case processes.
def _run_folder() -> Path:
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    while True:
        folder = TMP_ROOT / uuid.uuid4().hex[:4]
        try:
            folder.mkdir()  # the short name can exist already: only a folder made here is ours
            return folder
        except FileExistsError:
            continue


TMP = Path(os.environ["HV2_TMP"]) if os.environ.get("HV2_TMP") else _run_folder()


class R:
    def __init__(self, cp):
        self.rc, self.out, self.err = cp.returncode, cp.stdout or "", cp.stderr or ""

    @property
    def all(self):
        return self.out + self.err


# Tests must never write into the operator's real metrics/state folders (S8-T1: test rows had polluted ~/.harness-hooks/metrics).
SINK = TMP / "sink"
# Packages of the user profile can run code at every start of Python (pip_system_certs: 1.1 s per process, 2026-12-29).
os.environ["PYTHONNOUSERSITE"] = "1"
# Temporary files of the tests and their children: in the run's folder, where a first read is not held up by the virus scan.
(TMP / "t").mkdir(parents=True, exist_ok=True)
os.environ["TEMP"] = os.environ["TMP"] = tempfile.tempdir = str(TMP / "t")
os.environ["HARNESS_METRICS_DIR"] = str(SINK / "metrics")  # in-process hook calls
os.environ.setdefault("HARNESS_HOOK_STATE", str(SINK / "state"))
# A run inside an agent session inherits its ids: ledger.py would record them on events and read that session's real
# logs after verify/review/sprint-close. A test that needs one passes it in `env`.
for _name in ("CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "CODEX_THREAD_ID"):
    os.environ.pop(_name, None)


def base_env(extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HARNESS_")}
    env["HARNESS_METRICS_DIR"] = str(SINK / "metrics")  # default for hook subprocesses; a test's own `extra` still wins
    env["HARNESS_HOOK_STATE"] = str(SINK / "state")
    env["PYTHONIOENCODING"] = "utf-8"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.update(extra or {})
    return env


def run(cmd, cwd, env=None, inp=None):
    kw = {"input": inp} if inp is not None else {"stdin": subprocess.DEVNULL}
    return R(subprocess.run(cmd, cwd=str(cwd), env=base_env(env), capture_output=True, text=True,
                            encoding="utf-8", errors="replace", **kw))


def git(repo, *args, env=None, inp=None):
    return run(["git", *args], repo, env, inp)


def fresh(name):
    p = TMP / f"{name}-{uuid.uuid4().hex[:8]}"
    p.mkdir(parents=True)
    return p


_TEMPLATES: dict = {}
_TEMPLATE_LOCK = threading.Lock()


def new_repo(p, with_commit=True, env=None):
    """Make `p` the same repository that `git init -b main`, three `git config` calls and one first commit give, by
    copying a template built once per run (per `env`, which fixes commit dates and so the commit id). Copies share
    nothing; their first commit has the same id."""
    key = (with_commit, tuple(sorted((env or {}).items())))
    with _TEMPLATE_LOCK:
        shared = TMP / ("tpl" + hashlib.sha256(repr(key).encode()).hexdigest()[:8])  # one for all processes of the run
        if key not in _TEMPLATES and shared.is_dir():
            _TEMPLATES[key] = shared
        if key not in _TEMPLATES:
            t = fresh("template")
            assert git(t, "init", "-q", "-b", "main", env=env).rc == 0
            git(t, "config", "user.name", "t", env=env)
            git(t, "config", "user.email", "t@t", env=env)
            git(t, "config", "core.autocrlf", "false", env=env)
            if with_commit:
                commit(t, "README.md", "hello\n", "init", env=env)
            try:
                t.rename(shared)  # whole or not at all; another process may have been first
                t = shared
            except OSError:
                pass
            _TEMPLATES[key] = t
    shutil.copytree(_TEMPLATES[key], p, dirs_exist_ok=True)
    return p


def mk_repo(name, with_commit=True):
    return new_repo(fresh(name), with_commit)


def commit(repo, rel, content, msg, *more_paras, env=None):
    f = repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(content, encoding="utf-8", newline="\n")
    assert git(repo, "add", rel).rc == 0
    args = ["-c", "maintenance.auto=false", "commit", "-q", "-m", msg]  # no clean-up process after each commit
    for m in more_paras:
        args += ["-m", m]
    r = git(repo, *args, env=env)
    assert r.rc == 0, r.all
    return head(repo)


def tool(repo, script, *args, env=None, inp=None):
    return run([PY, "-I", str(TOOLS / script), *args], repo, env, inp)


def ledger(repo, *args, env=None, inp=None):
    return tool(repo, "ledger.py", *args, env=env, inp=inp)


# ------------------------------------------------------------------------------------------------ inside calls
# A hook script or a tool run inside this process gives the exit code, stdout and stderr a new Python process would give.
# Use it only where the process itself is not the subject (no exit, stream, time limit, parallel, kill, cwd or
# environment behaviour under test). tests/test_hk_test_speed.py proves the equality for each script used this way.
HOOKS = SRC / "harness" / "hooks"
_CODE: dict = {}
_GROUP: list = []
_CLIENT_FLAGS = (["--harness-client=claude"], ["--harness-client=codex"])
_INSIDE_LOCK = threading.RLock()  # os.environ, cwd and sys.* belong to the whole process


def _group_runner():
    if not _GROUP:
        spec = importlib.util.spec_from_file_location("hv2_run_hook_group", HOOKS / "run_hook_group.py")
        mod = importlib.util.module_from_spec(spec)
        saved = sys.path[:], sys.pycache_prefix, sys.dont_write_bytecode
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.path[:], sys.pycache_prefix, sys.dont_write_bytecode = saved
        _GROUP.append(mod)
    return _GROUP[0]


def _under(module, folders) -> bool:
    file = getattr(module, "__file__", None)
    return isinstance(file, str) and os.path.normcase(os.path.abspath(file)).startswith(folders)


def _text(data: str) -> str:
    return data.replace("\r\n", "\n").replace("\r", "\n")  # what text=True does with a child's output


@contextlib.contextmanager
def _isolated(script: Path, cwd, env: dict):
    """The process state a new process would have for `script`; everything is put back afterwards."""
    folders = tuple(os.path.normcase(str(d)) + os.sep for d in {script.parent, TOOLS, HOOKS})
    modules = {n: m for n, m in list(sys.modules.items()) if n != "__main__" and _under(m, folders)}
    environ, argv, search, main_module = dict(os.environ), sys.argv, sys.path[:], sys.modules["__main__"]
    streams, old_cwd, tmp = (sys.stdin, sys.stdout, sys.stderr), os.getcwd(), tempfile.tempdir
    filters, depth = warnings.filters[:], sys.getrecursionlimit()
    handlers = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        for name in modules:
            del sys.modules[name]
        os.environ.clear()
        os.environ.update({k: str(v) for k, v in env.items()})
        os.chdir(str(cwd))
        tempfile.tempdir = None
        yield
    finally:
        for name, m in list(sys.modules.items()):
            if name != "__main__" and _under(m, folders):
                del sys.modules[name]
        sys.modules.update(modules)
        sys.modules["__main__"] = main_module
        sys.stdin, sys.stdout, sys.stderr = streams
        sys.argv, sys.path[:] = argv, search
        os.environ.clear()
        os.environ.update(environ)
        os.chdir(old_cwd)
        tempfile.tempdir = tmp
        warnings.filters[:] = filters
        getattr(warnings, "_filters_mutated", lambda: None)()
        for sig, handler in handlers.items():
            if handler is not None and signal.getsignal(sig) != handler:
                signal.signal(sig, handler)
        sys.setrecursionlimit(depth)


def inside(script, args, cwd, env: dict, inp=None) -> R:
    """`python <script> <args>` run inside this process with the complete environment `env`. The script is executed
    again for every call, so its module-level tables start empty. Hook scripts with a client flag go through
    run_hook_group._run_check."""
    with _INSIDE_LOCK:
        return _inside(Path(script), [str(a) for a in args], cwd, env, inp)


def _inside(script: Path, args: list, cwd, env: dict, inp) -> R:
    if script.parent != TOOLS and args in _CLIENT_FLAGS:
        runner = _group_runner()
        with _isolated(script, cwd, env):
            sys.path.insert(0, str(script.parent))
            res = runner._run_check(str(script), (inp or "").encode("utf-8"), args[0].split("=")[1])
        return R(types.SimpleNamespace(returncode=res.code, stdout=_text(res.out), stderr=_text(res.err)))
    source = script.read_bytes()
    key = (str(script), hashlib.sha256(source).digest())  # never size and time: a changed script must not run old code
    if key not in _CODE:
        _CODE[key] = compile(source, str(script), "exec", dont_inherit=True)
    out, err = io.BytesIO(), io.BytesIO()
    code = 0
    with _isolated(script, cwd, env):
        # a tool runs with -I (stdin in the locale encoding), a hook with -s and PYTHONIOENCODING=utf-8
        encoding = locale.getpreferredencoding(False) if script.parent == TOOLS else "utf-8"
        sys.stdin = io.TextIOWrapper(io.BytesIO((inp or "").encode("utf-8")), encoding=encoding, errors="replace")
        sys.stdout = out_w = io.TextIOWrapper(out, encoding="utf-8", write_through=True)
        sys.stderr = err_w = io.TextIOWrapper(err, encoding="utf-8", errors="backslashreplace", write_through=True)
        sys.argv = [str(script), *args]
        if script.parent != TOOLS:
            sys.path.insert(0, str(script.parent))
        module = types.ModuleType("__main__")
        module.__dict__.update(__file__=str(script), __cached__=None, __loader__=None, __package__="", __spec__=None)
        sys.modules["__main__"] = module
        try:
            exec(_CODE[key], module.__dict__)
        except SystemExit as e:
            if isinstance(e.code, int):
                code = e.code
            elif e.code is not None:
                sys.stderr.write(str(e.code) + "\n")
                code = 1
        except Exception:
            sys.stderr.write(traceback.format_exc())
            code = 1
        out_w.flush()
        err_w.flush()
        text = out.getvalue().decode("utf-8", "replace"), err.getvalue().decode("utf-8", "replace")
    return R(types.SimpleNamespace(returncode=code, stdout=_text(text[0]), stderr=_text(text[1])))


def tool_in(repo, script, *args, env=None, inp=None):
    return inside(TOOLS / script, args, repo, base_env(env), inp)


def ledger_in(repo, *args, env=None, inp=None):
    return tool_in(repo, "ledger.py", *args, env=env, inp=inp)


INSIDE = False  # True while a case given to inside_cases runs: the file's own runners may then call inside()


def inside_cases(g, real=()):
    """The same cases; in those not named in `real`, `ledger()` runs inside this process. A case named in `real` starts
    every process it asks for: it is where the process itself is tested, or the file's real-process case of a command."""
    unknown = [n for n in real if n not in g]
    assert not unknown, f"real-process cases that do not exist: {unknown}"

    def wrap(fn):
        @functools.wraps(fn)
        def case():
            global ledger, INSIDE
            saved = ledger
            ledger, INSIDE = ledger_in, True
            try:
                fn()
            finally:
                ledger, INSIDE = saved, False
        return case

    return {n: (wrap(f) if n.startswith("test_") and n not in real else f) for n, f in g.items()}


def head(repo):
    """The commit id of HEAD, read from the files of an ordinary repository; anything unusual is left to git."""
    try:
        text = (Path(repo) / ".git" / "HEAD").read_text(encoding="ascii").strip()
        if text.startswith("ref: refs/heads/"):
            text = (Path(repo) / ".git" / text[5:]).read_text(encoding="ascii").strip()
        if re.fullmatch(r"[0-9a-f]{40}", text):
            return text
    except (OSError, ValueError):
        pass
    return git(repo, "rev-parse", "HEAD").out.strip()


def shared_state(key, build):
    """A folder built once per run by `build(name) -> folder` and copied for each caller. Only for a state that holds no
    path of its own folder."""
    whole = TMP / f"st-{key}"
    if not whole.is_dir():
        made = build(f"mk-{key}")
        try:
            made.rename(whole)
        except OSError:
            if not whole.is_dir():
                whole = made
    def copy(name):
        return Path(shutil.copytree(whole, fresh(name), dirs_exist_ok=True))
    return copy


def load_ledger(repo):
    return json.loads((repo / ".harness" / "ledger.json").read_text(encoding="utf-8"))


def task(repo, tid):
    for s in load_ledger(repo)["sprints"]:
        for t in s["tasks"]:
            if t["id"] == tid:
                return t
    raise KeyError(tid)


def setup_tasks(repo, n=2, risk="local", run=None):
    """`run`: ledger (a process per command, the default) or ledger_in (inside this process)."""
    run = run or ledger
    assert run(repo, "sprint-add", "--id", "S1", "--title", "Sprint one").rc == 0
    for i in range(n):
        r = run(repo, "task-add", "--title", f"task {i + 1}", "--risk", risk)
        assert r.rc == 0, r.all


def diff_text(files, body="+x = 1"):
    out = []
    for f in files:
        out.append(f"diff --git a/{f} b/{f}\n--- a/{f}\n+++ b/{f}\n@@ -0,0 +1 @@\n{body}\n")
    return "".join(out)


def route(repo, files, body="+x = 1", *args, env=None):
    d = repo / "t.diff"
    d.write_text(diff_text(files, body), encoding="utf-8", newline="\n")
    r = tool(repo, "route.py", "--diff", str(d), *args, env=env)
    return r, (json.loads(r.out) if r.rc == 0 and r.out.strip().startswith("{") else None)


def agents(res):
    return [x["agent"] for x in res["reviewers"]]


GROUPED_CLAUDE_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")


def claude_matches(matcher, tool):
    """Claude Code matching: letters, digits, _ | , space - are exact alternatives, anything else is an unanchored
    regular expression, tried on the tool name and its old names. Task is the old name of Agent, KillShell and KillBash
    of TaskStop."""
    if matcher in (None, "", "*"):
        return True
    old = {"Task": "Agent", "KillShell": "TaskStop", "KillBash": "TaskStop"}
    if re.fullmatch(r"[A-Za-z0-9_|, -]+", matcher):
        return old.get(tool, tool) in {old.get(x.strip(), x.strip()) for x in re.split(r"[|,]", matcher)}
    new = old.get(tool, tool)
    return any(re.search(matcher, n) for n in {tool, new, *(o for o, c in old.items() if c == new)})


def check_grouped_claude_wiring(hooks_cfg, registry_hooks, runner_dir, python):
    """Every registry check of a grouped Claude tool event runs once for exactly the tools its matcher selects."""
    for event in GROUPED_CLAUDE_EVENTS:
        reg = [h for h in registry_hooks if h["event"] == event and "claude" in h]
        tools = {a for h in reg for a in h["claude"].split("|") if re.fullmatch(r"[A-Za-z0-9_]+", a)}
        tools |= {"Task", "Agent", "TaskStop", "KillShell", "KillBash", "Glob", "TodoWrite", "TaskCreate", "mcp__pm-bridge__gpt_send_x", "mcp__other__lookup"}
        wired = set()
        for tool in sorted(tools):
            ran = []
            for g in hooks_cfg.get(event, []):
                if not claude_matches(g.get("matcher"), tool):
                    continue
                for e in g["hooks"]:
                    assert e["type"] == "command" and e["command"] == python, e
                    a = e["args"]
                    assert a[:3] == ["-s", "-X", "utf8"], e
                    scripts = [x for x in a[4:] if not x.startswith("--")]
                    flags = a[4 + len(scripts):]
                    if len(scripts) == 1:
                        one = [h for h in reg if h["script"] == scripts[0]]
                        assert Path(a[3]) == Path(runner_dir) / "run_hook.py", e
                        assert flags == ["--harness-client=claude"], e
                        assert (e["timeout"], e["statusMessage"]) in [(h["timeout"], h["status"]) for h in one], e
                    else:
                        assert Path(a[3]) == Path(runner_dir) / "run_hook_group.py", e
                        assert flags == ["--harness-client=claude", "--budget=240"] and e["timeout"] == 300, e
                        assert e["statusMessage"], e
                    ran += scripts
            want = [h["script"] for h in reg if claude_matches(h["claude"], tool)]
            assert sorted(ran) == sorted(want), (event, tool, sorted(ran), sorted(want))
            wired |= set(ran)
        assert wired == {h["script"] for h in reg}, (event, wired)


# ------------------------------------------------------------------------------------------------ case time limit
CASE_LIMIT_S = 600.0  # per case; a function attribute `time_limit` sets another value
LIMIT_ENV = "HV2_CASE_LIMIT"  # seconds; can only lower a limit
_CHILDREN: "weakref.WeakSet[subprocess.Popen]" = weakref.WeakSet()


def _track_children():
    if getattr(subprocess.Popen, "_hv2_tracked", False):
        return
    original = subprocess.Popen.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        _CHILDREN.add(self)

    subprocess.Popen.__init__ = init
    subprocess.Popen._hv2_tracked = True


_track_children()


def _kill_children():
    """Ends the process trees started by this process, and nothing else (the open handle keeps each pid its own). Limit:
    a grandchild whose parent has already ended is not found."""
    for proc in list(_CHILDREN):
        try:
            if proc.poll() is not None:
                continue
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            proc.kill()
        except (OSError, subprocess.SubprocessError) as e:
            print(f"cleanup: process {proc.pid} was not ended: {type(e).__name__}", file=sys.__stdout__, flush=True)


def limit_of(fn) -> float:
    limit = float(getattr(fn, "time_limit", CASE_LIMIT_S))
    lower = os.environ.get(LIMIT_ENV)
    return min(limit, float(lower)) if lower else limit


class _Watch:
    """Watches one case from a thread. At the limit: FAIL is printed and the child trees are ended, again and again,
    until the case ends. A case that still has not ended after the grace time ends the file with exit code 3."""

    def __init__(self, name, limit, remaining, out):
        self.name, self.limit, self.remaining, self.out = name, limit, remaining, out
        self.grace = min(30.0, max(10.0, limit))  # ending a process tree takes seconds on a busy machine
        self.expired = False
        self.done = threading.Event()
        self.start = time.monotonic()

    def _say(self, text):
        self.out.write(text + "\n")
        self.out.flush()

    def _run(self):
        if self.done.wait(self.limit):
            return
        self.expired = True
        self._say(f"FAIL {self.name} (time limit of {self.limit:g} s)")
        end = time.monotonic() + self.grace
        while time.monotonic() < end:
            _kill_children()
            if self.done.wait(0.5):
                return
        for name in self.remaining:
            self._say(f"NOT_RUN {name} (the file was ended: {self.name} did not end after its time limit)")
        self._say(f"FAILED: {self.name} stuck past its time limit, {len(self.remaining)} not run")
        _kill_children()
        os._exit(3)

    def __enter__(self):
        try:  # last resort for a call that never releases the interpreter lock: dumps the stacks and exits with 1
            faulthandler.dump_traceback_later(self.limit + self.grace + 15, exit=True, file=sys.__stderr__)
        except (OSError, ValueError, AttributeError, RuntimeError):
            pass
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.done.set()
        self.thread.join()
        faulthandler.cancel_dump_traceback_later()
        if not self.expired and time.monotonic() - self.start > self.limit:  # ended late, before the watcher woke up
            self.expired = True
            self._say(f"FAIL {self.name} (time limit of {self.limit:g} s)")
        return False


class Skip(Exception):
    """Raised by a case that cannot run here. It is printed as SKIPPED and counted apart, never as passed."""


_SKIPPED: list = []  # the names of the cases that were skipped in this process


def run_case(name, fn, remaining=(), out=None) -> bool:
    """Run one case under its time limit and print PASS, SKIPPED or FAIL. True when it failed."""
    out = out or sys.stdout
    watch, failure, skipped = _Watch(name, limit_of(fn), list(remaining), out), None, None
    with watch:
        try:
            fn()
        except Skip as e:
            skipped = " ".join(str(e).split()) or "no reason given"
            _SKIPPED.append(name)
        except BaseException:
            failure = traceback.format_exc(limit=4)
    if not watch.expired:
        print(f"SKIPPED {name}: {skipped}" if skipped else f"{'FAIL' if failure else 'PASS'} {name}", file=out)
    if failure:
        print(failure, end="", file=out)
    out.flush()
    return bool(failure) or watch.expired


CASE_ENV = "HV2_CASE"  # set by the parallel mode: the child process runs this one case


def _kill_children_of(proc):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=30)
        proc.kill()
    except (OSError, subprocess.SubprocessError) as e:
        print(f"cleanup: process {proc.pid} was not ended: {type(e).__name__}", flush=True)


def _run_parallel(g, names, workers):
    """Each case in its own process of the same file, at most `workers` at a time. A case passes only when its process
    ends with 0 AND its one result line is PASS; with SKIPPED instead it is counted as skipped. Everything else is a failure with a name: a crash, no result, two
    results, a process that cannot be started, an error of this runner. The end result counts every case of the file."""
    passed, skipped, lock, started, took = [], [], threading.Lock(), time.monotonic(), {}
    main_file = Path(sys.modules["__main__"].__file__)
    new_repo(fresh("first"))  # the template exists before the cases start, so none of them builds it again
    notes = TMP_ROOT / "case_times" / (main_file.name + ".json")  # only the order of the starts: the longest case first
    try:
        last = json.loads(notes.read_text(encoding="utf-8"))
        names = sorted(names, key=lambda n: -float(last.get(n, 1e9)))
    except (OSError, ValueError, AttributeError, TypeError):
        last = {}

    def child(name):
        limit = limit_of(g[name]) + 60  # the child keeps the limit itself; this ends a child that cannot
        proc = subprocess.Popen([PY, "-I", str(main_file)], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                errors="replace", env={**os.environ, CASE_ENV: name, "HV2_TMP": str(TMP)})
        try:
            text = proc.communicate(timeout=limit)[0]
        except subprocess.TimeoutExpired:
            _kill_children_of(proc)
            return "FAIL", [f"FAIL {name} (its process did not end within {limit:g} s)"]
        lines = [l for l in text.splitlines() if not l.startswith("SINGLE CASE ")]
        results = [l for l in lines if re.match(rf"(PASS|FAIL|NOT_RUN|SKIPPED) {name}(\s|:|$)", l)]
        result = "FAIL"
        if proc.returncode == 0 and len(results) == 1:
            if results[0] == f"PASS {name}":
                result = "PASS"
            elif results[0].startswith(f"SKIPPED {name}: "):
                result = "SKIPPED"
        if result == "FAIL" and not any(l.startswith("FAIL ") for l in results):
            lines.insert(0, f"FAIL {name} (exit code {proc.returncode}, result lines: {results or 'none'})")
        return result, lines

    def one(name):
        begun = time.monotonic()
        try:
            result, lines = child(name)
        except Exception as e:  # the case did not run or its result is lost: that is a failure of the case
            result, lines = "FAIL", [f"FAIL {name} (the runner: {type(e).__name__}: {e})"]
        with lock:
            took[name] = round(time.monotonic() - begun, 1)
            print("\n".join(lines), flush=True)
            if result != "FAIL":
                (passed if result == "PASS" else skipped).append(name)

    with ThreadPoolExecutor(workers) as pool:
        for job in [pool.submit(one, n) for n in names]:
            job.exception()  # a case whose result was not recorded is in neither list and counts as failed
    fails = [n for n in names if n not in passed and n not in skipped]
    try:
        notes.parent.mkdir(parents=True, exist_ok=True)
        notes.write_text(json.dumps({**last, **took}), encoding="utf-8")
    except OSError:
        pass
    print("slowest: " + ", ".join(f"{n} {t} s" for n, t in sorted(took.items(), key=lambda x: -x[1])[:8]))
    print(f"{'FAILED' if fails else 'OK'}: {len(fails)} failing of {len(names)} in {time.monotonic() - started:.0f} s"
          + (f", {len(skipped)} skipped" if skipped else ""))
    return 1 if fails else 0


def run_all(g, workers=1):
    """`workers` above 1: the cases of this file share no state and may run at the same time (HV2_WORKERS overrides)."""
    fails = 0
    names = [n for n in g if n.startswith("test_")]
    os.environ.pop("HV2_TMP", None)
    if not names:
        print("FAILED: no case selected, nothing was run")
        return 1
    single = os.environ.pop(CASE_ENV, "")  # removed: a case that starts another test file must not pass it on
    if single:
        if single not in names:
            print(f"FAIL {single} (no such case in this file)")
            return 1
        failed = run_case(single, g[single])
        print(f"SINGLE CASE {single}: {'FAILED' if failed else 'skipped' if _SKIPPED else 'passed'}; the other cases of the file were not asked for")
        return 1 if failed else 0  # never the line "OK: 0 failing", which stands for the whole file
    elif (count := int(os.environ.get("HV2_WORKERS") or workers)) > 1 and len(names) > 1:
        return _run_parallel(g, names, count)
    for i, name in enumerate(names):
        fails += run_case(name, g[name], names[i + 1:])
    print(f"{'FAILED' if fails else 'OK'}: {fails} failing" + (f", {len(_SKIPPED)} skipped" if _SKIPPED else ""))
    return 1 if fails else 0


def copy_source(name):
    dst = fresh(name) / "src"
    shutil.copytree(SRC, dst, ignore=shutil.ignore_patterns(".git", "out", "tests", "__pycache__", ".harness"))
    return dst
