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
  random exit code that only this parent knows, so a hook that did run is never started again.
- A watchdog starts first and ends everything after <seconds> with exit code 2. Whoever takes the `answer` lock first
  gives the only answer. A child also checks the deadline itself before it runs the hook.
- To leave after a timeout Windows is told to terminate this process with code 2 (os.kill with 2 does that there), which
  does not wait for a thread that is blocked in a write or a process start, as a normal exit can.
- A missing file and any error of the launcher itself give exit code 2 as well: the call stays blocked, because a hook
  that the client cancels at its own time limit, or that ends with code 1, would let the call through unchecked.

From the moment the runner starts in this process it is a direct start again: the hook keeps the client's own time limit
and no watchdog. If the process tree of a timed-out hook cannot be ended within 5 s, at least the hook itself is; its own children
may go on, and a child that keeps the output open can keep the client reading, both as with a direct start.
Not covered: a machine so stalled that no Python code runs for the whole margin; a refused helper module that a hook
imports; a process left behind by a child of the hook that has already ended (a direct start leaves it running too).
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
def stop(text, before=None):
    def say():
        sys.stderr.write('hook launcher: ' + text + '\n')
        sys.stderr.flush()
    try:
        began = time.monotonic()
        work = [(threading.Thread(target=f, daemon=True), s) for f, s in ((before, 5), (say, 2)) if f]
        for t, s in work:
            t.start()
        for t, s in work:
            t.join(max(0, began + s - time.monotonic()))
    finally:
        try:
            for p in child:
                p.kill()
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
def end_tree():
    with starting:
        for p in child:
            try:
                if os.name == 'nt':
                    subprocess.run([os.path.join(os.environ.get('SystemRoot', 'C:/Windows'), 'System32', 'taskkill.exe'), '/F', '/T', '/PID', str(p.pid)], stdin=subprocess.DEVNULL, capture_output=True)
            finally:
                p.kill()
def take_answer():
    while not answer.acquire(blocking=False):
        time.sleep(1)
def give_up():
    if answer.acquire(blocking=False):
        stop('no answer from the hook within the time limit; blocked, try again', end_tree)
def retry():
    code = sys.orig_argv[sys.orig_argv.index('-c') + 1]
    secret = 1000 + int.from_bytes(os.urandom(3), 'big') if os.name == 'nt' else 100 + os.urandom(1)[0] % 100
    while True:
        with starting:
            p = subprocess.Popen([sys.executable, '-s', '-X', 'utf8', '-c', code, str(end) + ':' + str(secret)] + sys.argv[2:],
                                 stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr)
            child[:] = [p]
        result = p.wait()
        if result != secret:
            break
        time.sleep(0.5)
    take_answer()
    os._exit(result)
try:
    import subprocess, threading, time
    answer, starting, child = threading.Lock(), threading.Lock(), []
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
