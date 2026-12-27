"""The code each Claude hook command starts with (`python -c <LAUNCHER> <seconds> <runner> <hook> ...`).

Why: at times a new process is refused when it reads a file under the user profile (Windows error 5, for up to about
12 s, cause outside the harness, backlog B119). `python <runner>` then exits with code 2, which Claude Code reads as "the
hook blocked this", so prompts and tool calls were blocked before any hook had run. The refusal can stay with one process
for a long time, so waiting inside it does not help: a fresh process is needed.

The current folder is taken off sys.path before the first import, so a file planted in a project is never loaded.
The code is passed inline because a launcher file in the profile would be refused in the same way. It must stay free of
double quotes and of file names with a Python suffix (tools read the hook name from the command line).

Behaviour
- Runner and hook script readable: the runner runs in this process through runpy, with the arguments of a direct start
  (tracebacks show extra frames and `__loader__` is None; no hook reads that).
- Refused: the same command is started in a fresh process, again and again, until one gets access. The child inherits
  stdin, stdout and stderr, so nothing is copied, cut or lost on the way; a refused child reads nothing and leaves with a
  random exit code that only this parent knows; a hook that did run is started again only if it happens to end with that
  very number (one of 16 million on Windows), which no harness hook uses.
- A watchdog starts first and ends everything after <seconds> with exit code 2. Whoever takes the `answer` lock first
  gives the only answer. A child also checks the deadline itself before it runs the hook.
- To leave after a timeout Windows is told to terminate this process with code 2 (os.kill with 2 does that there), which
  does not wait for a thread that is blocked in a write or a process start, as a normal exit can.
- A missing file and any error of the launcher itself give exit code 2 as well: the call stays blocked, because a hook
  that the client cancels at its own time limit, or that ends with code 1, would let the call through unchecked.
- Before the first repeated start Windows puts this process in a job object of its own. Everything it starts belongs to
  that job from its first moment, so ending the job after a timeout ends the hook and all its descendants at once. A
  normal end leaves the job alone, so a process a hook leaves behind on purpose goes on, as with a direct start.

From the moment the runner starts in this process it is a direct start again: the hook keeps the client's own time limit
and no watchdog.
Not covered: a machine so stalled that no Python code runs for the whole margin; a refused helper module that a hook
imports; Windows refusing to end the job (the call stays blocked, but the hook could go on).
"""
from __future__ import annotations

MARGIN_S = 10  # the launcher answers this much before the client's own time limit
MARK = "# harness hook launcher"  # first line; an installer recognises every version of the launcher by it

LAUNCHER = MARK + r"""
import os, sys
if sys.path[:1] == ['']:
    del sys.path[0]
def leave():
    if os.name == 'nt':
        os.kill(os.getpid(), 2)
    os._exit(2)
def stop(text):
    def say():
        sys.stderr.write('hook launcher: ' + text + '\n')
        sys.stderr.flush()
    try:
        t = threading.Thread(target=say, daemon=True)
        t.start()
        t.join(2)
    finally:
        try:
            for end_all in tree:
                end_all()
        finally:
            leave()
def refused():
    for f in (r, home + '/' + os.path.basename(sys.argv[3])):
        try:
            with open(f, 'rb') as h:
                h.read(1)
        except PermissionError:
            return True
    return False
def own_job():
    import ctypes
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.CreateJobObjectW.restype = k.GetCurrentProcess.restype = ctypes.c_void_p
    job = ctypes.c_void_p(k.CreateJobObjectW(None, None))
    if not job or not k.AssignProcessToJobObject(job, ctypes.c_void_p(k.GetCurrentProcess())):
        raise ctypes.WinError(ctypes.get_last_error())
    tree.append(lambda: k.TerminateJobObject(job, 2))
def take_answer():
    while not answer.acquire(blocking=False):
        time.sleep(1)
def give_up():
    if answer.acquire(blocking=False):
        stop('no answer from the hook within the time limit; blocked, try again')
def retry():
    code = sys.orig_argv[sys.orig_argv.index('-c') + 1]
    secret = 1000 + int.from_bytes(os.urandom(3), 'big') if os.name == 'nt' else 100 + os.urandom(1)[0] % 100
    if os.name == 'nt':
        own_job()
    while True:
        p = subprocess.Popen([sys.executable, '-s', '-X', 'utf8', '-c', code, str(end) + ':' + str(secret)] + sys.argv[2:],
                             stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr)
        if os.name != 'nt':
            tree[:] = [p.kill]
        result = p.wait()
        if result != secret:
            break
        time.sleep(0.5)
    take_answer()
    os._exit(result)
try:
    import subprocess, threading, time
    answer, tree = threading.Lock(), []
    first, _, secret = sys.argv[1].partition(':')
    end = float(first) if secret else time.time() + float(first)
    watch = threading.Timer(max(0, end - time.time()), give_up)
    watch.daemon = True
    watch.start()
    r = sys.argv[2]
    home = r.replace('\\', '/').rpartition('/')[0]
    sys.path.insert(0, home)
    if refused():
        if secret:
            os._exit(int(secret))
        retry()
    import runpy
    if time.time() >= end:
        give_up()
    take_answer()
    watch.cancel()
except BaseException as e:
    stop('failed (' + type(e).__name__ + ': ' + str(e) + '); blocked')
sys.argv = sys.argv[2:]
sys.orig_argv = [sys.executable, '-s', '-X', 'utf8'] + sys.argv
runpy.run_path(r, run_name='__main__')
""".rstrip()


def launcher_args(timeout: int) -> list[str]:
    """Interpreter arguments that go before the runner path, for a hook with this client time limit."""
    return ["-c", LAUNCHER, str(max(1, timeout - MARGIN_S))]
