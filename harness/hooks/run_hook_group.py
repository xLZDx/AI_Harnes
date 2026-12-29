#!/usr/bin/env python3
"""Group hook runner (HK-HOOK-GROUP.1): `python run_hook_group.py <script> <script> ... --harness-client=claude
--budget=240`.

One process runs several tool checks one after another, in the given order, and gives the client ONE result. Claude
tool events only (PreToolUse, PostToolUse, PostToolUseFailure); run_hook.py still runs a single check and is unchanged.

Isolation: every check gets the same stdin bytes, its own stdout/stderr buffers, its own `sys.argv`, a fresh
`__main__` module and fresh copies of every module of this folder; environment, working directory, sys.path, warning
filters, signal handlers and the recursion limit are put back after each check.

Result: every check runs even when an earlier one denied. A check that cannot load a module of this folder counts as a
check that cannot be loaded (see load_failure in run_hook.py). PreToolUse: one JSON deny with all reasons, or exit code 2
with all reasons on stderr when any check denied that way; otherwise ask > allow > nothing. A check that crashes does
not deny by itself, also when it printed a deny before it crashed: the client ignores the JSON of exit code 1 too. The
other fields of the decisions are merged, the last check winning; no registered check writes `continue` or
`stopReason`, and only question_policy.py writes `updatedInput`, so these cannot conflict today. A check whose file is missing or cannot be compiled DENIES in PreToolUse, and so does an internal
error of this runner or bad arguments. When a crashed or unloadable check does not decide the exit code and other output
is delivered, a systemMessage names it, because the client shows nothing else of a crash at exit code 0.

Time limits: `--budget` is the number of seconds after which a watchdog ends the process (exit code 2 for PreToolUse,
1 otherwise) before the client's own limit, which would be a silent allow. The build sets 300 s for the client, 240 s
for the budget and 250 s for the fallback below. The limits are wide on purpose: the checks used to run side by side,
now their times add up. Over 4,670 real Bash calls the sum of the ten checks had a median of 2.2 s, a 99th percentile of
6.9 s and a maximum of 44.9 s, and machine load multiplies it; a limit near the real sums would refuse ordinary calls.
On an expired budget the watchdog tries to write one metrics row (the running check, decision "error", reason
"timeout"); it waits for that at most TIMEOUT_ROW_WAIT_S, so the row can be missing.

The watchdog is a thread and writes the reasons collected so far. It needs the interpreter lock, which one long C call
(a runaway regular expression) never releases, so a native fallback fires NATIVE_MARGIN_S later. The fallback CANNOT
write the reasons, a metrics row or anything else: the process just ends. On Windows it is a timer-queue timer whose callback is
ExitProcess (exit code 2 for PreToolUse, 1 otherwise). Elsewhere it is faulthandler.dump_traceback_later, which can only
end with exit code 1: there, such a runaway check is reported as an error and does NOT refuse the call. For that reason
tools/build.py writes group entries only when it builds on Windows. The fallback stays armed until the result is written
to stdout and stderr. If neither the watchdog thread nor the fallback can be started, only the client limit is left,
which is a silent allow, so PreToolUse refuses before any check runs.

While checks run, neither fd 1 nor fd 2 is the client's pipe: both point to a temporary file, and the result goes to
private non-inheritable duplicates. So a child process left behind cannot keep the client waiting. What was written to
fd 1 or 2 directly (children included) is added to the notes on stderr. A set-up step that no decision needs (that
file, one of the two time limits) never stops the checks: without a temporary file fd 1 and 2 point to os.devnull, the
notes say so, and direct output is lost.

Limits of what this file does:
- ExitProcess, which the fallback calls, can in theory wait for a lock that another thread holds; then the process stays
  until the client limit.
- The checks share one process. A background thread a check started, or a file descriptor it changed, is not undone.
- The capture file has no size limit; only the report of it is cut to CAPTURE_LIMIT bytes.

After an undo a session can still hold group settings while older files are on disk. With a run_hook.py that has no
load_failure and refusal a crash is just a crash; with a hook_metrics.py that has no record_many the rows go through
record().

After the result is delivered one metrics row per check is written, as run_hook.py does.
"""
from __future__ import annotations

import faulthandler
import io
import json
import os
import signal
import sys
import tempfile
import threading
import time
import traceback
import types
import warnings
from importlib.machinery import SourceFileLoader
from pathlib import Path

HERE = Path(__file__).resolve().parent
try:  # from its source, never through an ordinary .pyc file, which can be older than the source
    _cache = types.ModuleType("_hook_cache")
    exec(compile((HERE / "_hook_cache.py").read_bytes(), str(HERE / "_hook_cache.py"), "exec"), _cache.__dict__)
    _cache.install(HERE)
    HookLoader = _cache.CachedLoader
except Exception:  # without the cache every file is compiled again: slower, same result
    HookLoader = SourceFileLoader
    sys.pycache_prefix = str(HERE / "__pycache__" / f"none-{os.getpid()}")  # no such folder: no .pyc file is found
    sys.dont_write_bytecode = True  # and none is written there
HERE_KEY = os.path.normcase(str(HERE)) + os.sep
RUNNERS = ("run_hook.py", "run_hook_group.py")
DEFAULT_BUDGET_S = 240.0
NATIVE_MARGIN_S = 10.0  # the native fallback fires this long after the budget, still inside the client's limit of 300 s
TIMEOUT_ROW_WAIT_S = 0.5
CAPTURE_LIMIT = 64 * 1024  # of the text written straight to fd 1 or 2
BOOKKEEPING_S = 1.0
PRE = "PreToolUse"


class State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.claimed = False  # set by whoever writes the result: the main thread or the watchdog, never both
        self.done = threading.Event()
        self.event = PRE  # until the payload says otherwise: an unknown event is treated as the strict one
        self.running = ""
        self.waiting: list[str] = []
        self.denials: list[str] = []
        self.out_fd, self.err_fd = 1, 2  # the client's pipes; private duplicates once _take_streams ran
        self.spill = None  # temporary file that fd 1 and 2 point to while checks run
        self.native_deadline = 0.0
        self.native_cancel = None
        self.watchdog_started = False
        self.notes: list[str] = []  # set-up steps that failed
        self.raw: bytes | None = None  # stdin, once read
        self.data: dict = {}
        self.client = "claude"
        self.check_started = 0.0


class Result:
    def __init__(self, name: str) -> None:
        self.name = name
        self.code = 0
        self.crashed = False
        self.broken = False  # the file is missing, unreadable or does not compile
        self.out = ""
        self.err = ""
        self.ms = 0


class _Buffer(io.BytesIO):
    def close(self) -> None:  # a check that closes its stream must not destroy what it wrote
        pass


def _write_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _encode(text: str) -> bytes:
    return text.encode("utf-8", "backslashreplace")


def _say(state: State, text: str) -> None:
    _write_fd(state.err_fd, _encode(text))


def _note(state: State, step: str, exc: BaseException) -> None:
    state.notes.append(f"run_hook_group: {step}: {type(exc).__name__}: {exc}")


def _captured(state: State) -> str:
    """The set-up notes and what was written straight to fd 1 or 2 so far (the last CAPTURE_LIMIT bytes)."""
    notes = "".join(n + "\n" for n in state.notes)
    try:
        return notes + _spilled(state)
    except Exception as exc:
        return f"{notes}run_hook_group: direct output could not be read: {type(exc).__name__}: {exc}\n"


def _spilled(state: State) -> str:
    if state.spill is None:
        return ""
    fd = state.spill.fileno()
    size = os.fstat(fd).st_size
    skipped = max(0, size - CAPTURE_LIMIT)
    os.lseek(fd, skipped, os.SEEK_SET)
    data = os.read(fd, size - skipped)
    os.lseek(fd, 0, os.SEEK_END)  # a child still writing must go on at the end
    text = data.decode("utf-8", "replace")
    if skipped:
        text = f"run_hook_group: {skipped} earlier bytes of direct output left out\n{text}"
    return text


def _take_streams(state: State) -> None:
    """Never raises: none of this is needed for a decision."""
    moved = []
    for fd, field in ((1, "out_fd"), (2, "err_fd")):
        try:
            setattr(state, field, os.dup(fd))  # os.dup gives non-inheritable descriptors
            moved.append(fd)  # only a stream with a private duplicate may be pointed elsewhere
        except OSError as exc:
            _note(state, f"fd {fd} could not be duplicated and stays the client's pipe", exc)
    try:
        state.spill = tempfile.TemporaryFile()  # deleted when the last handle is closed
        target = state.spill.fileno()
    except Exception as exc:
        _note(state, "no capture file, direct output goes to os.devnull and is lost", exc)
        try:
            target = os.open(os.devnull, os.O_RDWR)
        except OSError as again:
            _note(state, "os.devnull cannot be opened", again)
            return
    for fd in moved:
        try:
            os.dup2(target, fd)  # on Windows this also moves the standard handles that children get
        except OSError as exc:
            _note(state, f"fd {fd} could not be redirected", exc)


def _watchdog(state: State, budget: float) -> None:
    if state.done.wait(budget):
        return
    with state.lock:  # held until the process ends
        if state.claimed:
            return
        state.claimed = True  # the native fallback stays armed in case the writes below block
        try:
            lines = [f"run_hook_group: time budget of {budget:g} s used up while running {state.running or 'no check yet'}; "
                     f"not run: {', '.join(state.waiting) or 'none'}", *state.denials]
            _say(state, "\n".join(lines) + "\n")
            _say(state, _captured(state))
            row = threading.Thread(target=_timeout_row, args=(state,), daemon=True)
            row.start()
            row.join(TIMEOUT_ROW_WAIT_S)
        finally:
            os._exit(2 if state.event == PRE else 1)


def _timeout_row(state: State) -> None:
    try:
        sys.path.insert(0, str(HERE))
        import hook_metrics
        data = state.data
        hook = state.running if state.running.endswith(".py") else "run_hook_group.py"
        ms = int((time.monotonic() - state.check_started) * 1000) if state.check_started else 0
        hook_metrics.record(hook, state.event, "error", "timeout", ms, str(data.get("session_id") or ""), state.client,
                            str(data.get("cwd") or ""), str(data.get("agent_type") or ""))
    except Exception:
        pass


def _arm_native(state: State) -> None:
    """(Re-)arm the fallback that needs no interpreter lock, for the exit code of the current event."""
    try:
        _cancel_native(state)
        delay = max(0.001, state.native_deadline - time.monotonic())
        if os.name != "nt":
            faulthandler.dump_traceback_later(delay, file=state.err_fd, exit=True)
            state.native_cancel = faulthandler.cancel_dump_traceback_later
            return
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create, delete = kernel32.CreateTimerQueueTimer, kernel32.DeleteTimerQueueTimer
        create.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                           wintypes.DWORD, wintypes.DWORD, wintypes.ULONG]
        create.restype = wintypes.BOOL
        delete.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE]
        delete.restype = wintypes.BOOL
        timer = wintypes.HANDLE()
        # ExitProcess as the callback: the timer's parameter arrives as its exit code. WT_EXECUTEONLYONCE = 8.
        if not create(ctypes.byref(timer), None, ctypes.cast(kernel32.ExitProcess, ctypes.c_void_p),
                      ctypes.c_void_p(2 if state.event == PRE else 1), int(delay * 1000), 0, 8):
            raise ctypes.WinError(ctypes.get_last_error())
        # INVALID_HANDLE_VALUE: return only when no callback can run any more
        state.native_cancel = lambda: delete(None, timer, wintypes.HANDLE(-1))
    except Exception as exc:
        _note(state, "native time limit not armed", exc)


def _cancel_native(state: State) -> None:
    cancel, state.native_cancel = state.native_cancel, None
    if cancel:
        try:
            cancel()
        except Exception as exc:
            _note(state, "native time limit not cancelled", exc)


def _start_watchdog(state: State, argv: list[str]) -> None:
    budget = DEFAULT_BUDGET_S
    for a in argv:
        if a.startswith("--budget="):
            try:
                value = float(a.split("=", 1)[1])
            except ValueError:
                continue  # reported by _parse
            if 0 < value <= 3600:
                budget = value
    state.native_deadline = time.monotonic() + budget + NATIVE_MARGIN_S
    try:
        threading.Thread(target=_watchdog, args=(state, budget), daemon=True).start()
        state.watchdog_started = True
    except Exception as exc:
        _note(state, "watchdog thread not started", exc)
    _arm_native(state)


def _parse(argv: list[str]) -> tuple[list[str], str]:
    names, client = [], "claude"
    for a in argv:
        if a in ("--harness-client=claude", "--harness-client=codex"):
            client = a.split("=", 1)[1]
        elif a.startswith("--budget="):
            try:
                value = float(a.split("=", 1)[1])
            except ValueError:
                value = 0.0
            if not 0 < value <= 3600:
                raise ValueError(f"bad argument {a}")
        elif a.startswith("-") or a != os.path.basename(a) or not a.endswith(".py") or a.lower() in RUNNERS:
            raise ValueError(f"bad argument {a}")
        else:
            names.append(a)
    if not names:
        raise ValueError("no hook script named")
    return names, client


def _payload(raw: bytes) -> dict:
    try:
        data = json.loads(raw.decode("utf-8-sig", "replace") or "{}")
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _event_of(data: dict) -> str:
    return str(data.get("hook_event_name") or ("PostToolUse" if "tool_response" in data else PRE))


def _load_code(path: Path) -> types.CodeType:
    loader = HookLoader("__main__", str(path))
    try:
        return loader.get_code("__main__")  # through the cache of _hook_cache.py
    except Exception:  # a damaged cache file must not matter; a real source error is raised again below
        return compile(loader.get_data(str(path)), str(path), "exec", dont_inherit=True)


def _signals() -> dict:
    found = {}
    for n in ("SIGINT", "SIGTERM", "SIGBREAK"):
        s = getattr(signal, n, None)
        if s is not None:
            found[s] = signal.getsignal(s)
    return found


def _drop_hook_modules() -> None:
    for name, module in list(sys.modules.items()):
        if name in ("__main__", __name__):
            continue
        file = getattr(module, "__file__", None)
        if isinstance(file, str) and os.path.normcase(os.path.abspath(file)).startswith(HERE_KEY):
            del sys.modules[name]


def _run_check(name: str, raw: bytes, client: str) -> Result:
    res = Result(name)
    path = HERE / name
    started = time.monotonic()
    try:
        if not path.is_file():
            raise FileNotFoundError("no such file")
        code = _load_code(path)
    except BaseException as exc:
        res.broken, res.code = True, 1
        res.err = f"run_hook_group: cannot load hook script {path}: {type(exc).__name__}: {exc}"
        return res
    environ, argv, search = dict(os.environ), sys.argv, sys.path[:]
    filters, handlers, depth = warnings.filters[:], _signals(), sys.getrecursionlimit()
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = None
    streams = sys.stdin, sys.stdout, sys.stderr
    out, err = _Buffer(), _Buffer()
    out_w = io.TextIOWrapper(out, encoding="utf-8", write_through=True)
    err_w = io.TextIOWrapper(err, encoding="utf-8", write_through=True)
    main_module = sys.modules["__main__"]
    module = types.ModuleType("__main__")
    module.__dict__.update(__file__=str(path), __cached__=None, __loader__=None, __package__="", __spec__=None)
    try:
        _drop_hook_modules()
        sys.stdin = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8", errors="replace")
        sys.stdout, sys.stderr = out_w, err_w
        sys.argv = [str(path), f"--harness-client={client}"]
        sys.modules["__main__"] = module
        try:
            exec(code, module.__dict__)
        except SystemExit as e:
            if e.code is None:
                res.code = 0
            elif isinstance(e.code, int):
                res.code = e.code
            else:
                err_w.write(str(e.code) + "\n")
                res.code = 1
        except BaseException as exc:
            res.crashed, res.code = True, 1
            sys.path.insert(0, str(HERE))  # sys.path is put back below
            try:
                from run_hook import load_failure, refusal
            except ImportError:  # an older run_hook.py after an undo: a crash is just a crash
                missing = ""
            else:
                missing = load_failure(exc)
            if missing:
                res.broken, res.crashed = True, False
                err.write(_encode(refusal(name, missing, exc) + "\n"))
            else:
                err.write(_encode(traceback.format_exc()))
        for stream in (sys.stdout, sys.stderr, sys.__stdout__, sys.__stderr__):
            try:
                stream.flush()
            except Exception:
                pass
    finally:
        sys.modules["__main__"] = main_module
        sys.stdin, sys.stdout, sys.stderr = streams
        sys.argv, sys.path[:] = argv, search
        for key in list(os.environ):
            if key not in environ:
                del os.environ[key]
        for key, value in environ.items():
            if os.environ.get(key) != value:
                os.environ[key] = value
        if cwd is not None:
            try:
                if os.getcwd() != cwd:
                    os.chdir(cwd)
            except OSError:
                pass
        if warnings.filters != filters:
            warnings.filters[:] = filters
            getattr(warnings, "_filters_mutated", lambda: None)()
        for sig, handler in handlers.items():
            if handler is not None and signal.getsignal(sig) != handler:
                signal.signal(sig, handler)
        sys.setrecursionlimit(depth)
        _drop_hook_modules()
        res.out = out.getvalue().decode("utf-8", "replace")
        res.err = err.getvalue().decode("utf-8", "replace")
        res.ms = int((time.monotonic() - started) * 1000)
    return res


def _json_of(res: Result) -> dict | None:
    """The check's decision object. As in the client, only a check that ended with exit code 0 has one."""
    if res.code != 0 or not res.out.strip():
        return None
    try:
        obj = json.loads(res.out.strip())
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _specific(obj: dict) -> dict:
    h = obj.get("hookSpecificOutput")
    return h if isinstance(h, dict) else {}


def _denial(res: Result, event: str) -> tuple[str, str] | None:
    """(kind, reason) when this check refuses: kind "exit" (exit code 2 or an unloadable file) or "json"."""
    if res.broken:
        return ("exit", res.err) if event == PRE else None
    if res.code == 2:
        return "exit", res.err.strip() or f"{res.name} refused the call (exit code 2) without a message"
    obj = _json_of(res)
    if obj is None:
        return None
    h = _specific(obj)
    if event == PRE and h.get("permissionDecision") == "deny":
        return "json", str(h.get("permissionDecisionReason") or f"{res.name} denied the call")
    if obj.get("decision") == "block":
        return "json", str(obj.get("reason") or f"{res.name} blocked the call")
    return None


def _combine(results: list[Result], event: str) -> tuple[int, str, str]:
    """(exit code, stdout, stderr) of the whole group."""
    notes, denials, contexts, messages, asks, allows = [], [], [], [], [], []
    extra_top, extra_specific = {}, {}
    failed = []
    for res in results:
        denial = _denial(res, event)
        obj = _json_of(res)
        if denial:
            denials.append((denial[0], res.name, denial[1]))
        if res.broken:
            failed.append(f"{res.name} could not be loaded")
        elif res.crashed or res.code not in (0, 2):
            failed.append(f"{res.name} crashed (exit code {res.code})")
        if res.code not in (0, 2):
            if not res.crashed and not res.broken:
                notes.append(f"run_hook_group: {res.name} ended with exit code {res.code}")
        # stderr of an exit-2 or unloadable check is its denial reason and is written once, with the reasons
        if res.err.strip() and not (denial and denial[0] == "exit"):
            notes.append(res.err.rstrip())
        if obj is None:
            if res.out.strip():
                notes.append(res.out.rstrip())  # text that is not a decision is never dropped silently
            continue
        h = dict(_specific(obj))
        h.pop("hookEventName", None)
        context = h.pop("additionalContext", None)
        if context:
            contexts.append(str(context))
        decision, reason = h.pop("permissionDecision", None), h.pop("permissionDecisionReason", None)
        if decision == "ask":
            asks.append((reason, h))
        elif decision == "allow":
            allows.append((reason, h))
        else:
            extra_specific.update(h)
        if obj.get("systemMessage"):
            messages.append(str(obj["systemMessage"]))
        extra_top.update({k: v for k, v in obj.items()
                          if k not in ("hookSpecificOutput", "systemMessage", "decision", "reason")})

    reasons = [f"{name}: {reason}" if len(denials) > 1 else reason for _, name, reason in denials]
    if any(kind == "exit" for kind, _, _ in denials):
        return 2, "", "\n".join([*reasons, *contexts, *messages, *notes]) + "\n"

    specific: dict = {}
    body: dict = dict(extra_top)
    if denials:
        if event == PRE:
            specific.update(permissionDecision="deny", permissionDecisionReason="\n".join(reasons))
        else:
            body.update(decision="block", reason="\n".join(reasons))
    else:
        chosen = ("ask", asks) if asks else ("allow", allows)
        specific.update(extra_specific)
        if chosen[1]:
            for _, h in chosen[1]:
                specific.update(h)
            specific["permissionDecision"] = chosen[0]
            text = "\n".join(str(r) for r, _ in chosen[1] if r)
            if text:
                specific["permissionDecisionReason"] = text
    if contexts:
        specific["additionalContext"] = "\n\n".join(contexts)
    if specific:
        body["hookSpecificOutput"] = {"hookEventName": event, **specific}
    if messages:
        body["systemMessage"] = "\n".join(messages)
    if body and failed:  # exit code 0 hides stderr, so the crash is named where the client shows it
        messages.append("harness check failed and was not counted: " + "; ".join(failed))
        body["systemMessage"] = "\n".join(messages)
    out = json.dumps(body) + "\n" if body else ""
    err = "\n".join(notes) + "\n" if notes else ""
    return (1 if failed and not body else 0), out, err


def _bookkeeping(results: list[Result], data: dict, event: str, client: str) -> None:
    try:
        sys.path.insert(0, str(HERE))
        import hook_metrics
        from run_hook import classify
        agent = str(data.get("agent_type") or "")
        if agent and all(r.name != "agent_visibility.py" for r in results):
            try:
                import agent_visibility
                agent_visibility.touch(data)  # a subagent's own tool call: proof the agent is active
            except Exception:
                pass
        rows = []
        for r in results:
            code = 2 if r.broken and event == PRE else r.code
            rows.append({"hook": r.name, "event": event, "decision": classify(code, r.out, r.crashed),
                         "reason": "exit" + str(code), "ms": r.ms, "session": str(data.get("session_id") or ""),
                         "client": client, "project": str(data.get("cwd") or ""), "agent": agent})
        if hasattr(hook_metrics, "record_many"):
            hook_metrics.record_many(rows)
        else:  # an older hook_metrics.py after an undo
            for row in rows:
                hook_metrics.record(**row)
    except Exception:
        pass


def _run(state: State, argv: list[str]) -> int:
    state.raw = raw = sys.stdin.buffer.read()
    state.data = data = _payload(raw)
    state.event = _event_of(data)
    if state.event != PRE:
        _arm_native(state)  # another exit code
    if state.event == PRE and not state.watchdog_started and state.native_cancel is None:
        _say(state, _captured(state) + "run_hook_group: no time limit could be started; call refused\n")
        return 2
    names, client = _parse(argv)
    state.client = client
    results = []
    state.waiting = list(names)
    for name in names:
        state.running = state.waiting.pop(0)
        state.check_started = time.monotonic()
        res = _run_check(name, raw, client)
        results.append(res)
        denial = _denial(res, state.event)
        if denial:
            state.denials.append(f"{name}: {denial[1]}")
    state.running = "result delivery"
    code, out, err = _combine(results, state.event)
    direct = _captured(state)
    with state.lock:
        state.claimed = True  # from here on only this thread writes
    state.done.set()
    _write_fd(state.out_fd, _encode(out))  # a failure here is an internal error: the decision did not arrive
    try:
        _say(state, err + direct)
    except Exception:
        pass  # the decision is delivered; nothing after it may change the exit code
    _cancel_native(state)  # only now: the deadline holds until the result is written, and must not cut the bookkeeping
    try:
        os.close(state.out_fd)  # the client sees the end of the result before the bookkeeping
        thread = threading.Thread(target=_bookkeeping, args=(results, data, state.event, client), daemon=True)
        thread.start()
        thread.join(BOOKKEEPING_S)
    except Exception:
        pass  # the decision is delivered; nothing after it may change the exit code
    return code


def main() -> int:
    state = State()
    try:
        argv = sys.argv[1:]
        _take_streams(state)
        _start_watchdog(state, argv)
        return _run(state, argv)
    except BaseException:
        text = traceback.format_exc()
        try:
            if state.raw is None:  # failed before stdin was read: only PreToolUse may end with exit code 2
                state.event = _event_of(_payload(sys.stdin.buffer.read()))
        except Exception:
            pass
        try:
            _say(state, "run_hook_group: internal error\n" + text)
            _say(state, _captured(state))
        except Exception:
            pass
        return 2 if state.event == PRE else 1


if __name__ == "__main__":
    raise SystemExit(main())
