"""HK-HOOK-GROUP.1 tests: run_hook_group.py, the grouped Claude settings and the installer. Every hook subprocess gets
temp state, metrics and home folders. Payload commands are only stdin text and are never executed.
Run: python -u tests/test_s54_hook_group.py [name filter]"""
import ctypes
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hv2  # noqa: E402

PY = hv2.PY
REG = json.loads((hv2.SRC / "harness" / "hooks" / "registry.json").read_text(encoding="utf-8"))["hooks"]
BASE_REF = "f2ec681"
PRE, POST, FAIL = "PreToolUse", "PostToolUse", "PostToolUseFailure"


# ------------------------------------------------------------------------------------------------ isolation helpers
def env_for(root: Path, extra=None) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("HARNESS_", "CLAUDE_", "CODEX_"))}
    home = root / "userhome"
    home.mkdir(parents=True, exist_ok=True)
    (root / "metrics").mkdir(exist_ok=True)
    (root / "metrics" / ".perm_done").write_text("1")  # as on a used machine: no icacls inside the 1 s bookkeeping
    env.update({"HARNESS_METRICS_DIR": str(root / "metrics"), "HARNESS_HOOK_STATE": str(root / "state"),
                "HARNESS_HOOK_CONFIG": str(root / "none.json"), "CLAUDE_HOOK_STATE_DIR": str(root / "dstate"),
                "CLAUDE_CONTROL_PLANE_HOME": str(root / "chome"), "CLAUDE_CODE_SUBAGENT_MODEL": "sonnet",
                "USERPROFILE": str(home), "HOME": str(home), "PYTHONIOENCODING": "utf-8", "GIT_TERMINAL_PROMPT": "0"})
    env.update(extra or {})
    return env


class P:
    def __init__(self, cp, secs):
        self.rc, self.secs = cp.returncode, secs
        self.out = cp.stdout.decode("utf-8", "replace")
        self.err = cp.stderr.decode("utf-8", "replace")

    def json(self):
        return json.loads(self.out) if self.out.strip() else {}

    def __repr__(self):
        return f"rc={self.rc} secs={self.secs:.1f}\nstdout={self.out[:1500]!r}\nstderr={self.err[:1500]!r}"


def sh(argv, root, stdin=b"", extra=None, timeout=90, cwd=None):
    t = time.monotonic()
    cp = subprocess.run(argv, input=stdin, capture_output=True, env=env_for(root, extra), cwd=str(cwd or root),
                        timeout=timeout)
    return P(cp, time.monotonic() - t)


def parallel(fns, workers=6):
    with ThreadPoolExecutor(workers) as ex:
        return [f.result() for f in [ex.submit(fn) for fn in fns]]


def rows_of(root):
    f = root / "metrics" / "events.jsonl"
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x.strip()] if f.exists() else []


def payload(event=PRE, tool="Bash", ti=None, **more) -> bytes:
    d = {"session_id": "sess-hk", "cwd": "D:/hkproj/demo", "hook_event_name": event, "tool_name": tool,
         "tool_input": ti if ti is not None else {"command": "ls"}, **more}
    return json.dumps(d).encode("utf-8")


# ------------------------------------------------------------------------------------------------ fake checks
def emit(obj):
    return f"import json,sys\nsys.stdout.write(json.dumps({obj!r}))\n"


def specific(event=PRE, **kw):
    return {"hookSpecificOutput": {"hookEventName": event, **kw}}


# one log per process: appends of parallel processes to one file lose lines on Windows
LOG = "import os\nopen(os.environ['HK_LOG']+'.'+str(os.getpid()),'a').write(os.path.basename(__file__)+'\\n')\n"
DENY_A = emit(specific(permissionDecision="deny", permissionDecisionReason="REASON-A"))
DENY_B = emit(specific(permissionDecision="deny", permissionDecisionReason="REASON-B"))
EXIT2 = "import sys\nsys.stderr.write('REASON-EXIT2\\n')\nsys.exit(2)\n"
ASK = emit(specific(permissionDecision="ask", permissionDecisionReason="ASK-ME"))
ALLOW = emit(specific(permissionDecision="allow", permissionDecisionReason="FINE"))
CTX1 = emit(specific(additionalContext="CONTEXT-ONE"))
CTX2 = emit(specific(additionalContext="CONTEXT-TWO"))
CRASH = "raise RuntimeError('BOOM-CRASH')\n"
SILENT = "pass\n"


@lru_cache(None)
def fake_dir() -> Path:
    d = hv2.fresh("hk-fake") / "hooks"
    shutil.copytree(hv2.SRC / "harness" / "hooks", d, ignore=shutil.ignore_patterns("__pycache__"))
    return d


class Group:
    """One temp folder with its own fake checks and state."""

    def __init__(self, name, **checks):
        self.root = hv2.fresh("hk-" + name)
        self.hooks = fake_dir()
        self.prefix = re.sub(r"\W", "_", self.root.name)
        self.names = {}
        for key, body in checks.items():
            self.add(key, body)
        self.log = self.root / "ran.log"

    def add(self, key, body, log=True):
        n = f"zz_{self.prefix}_{key}.py"
        (self.hooks / n).write_text((LOG if log else "") + body, encoding="utf-8", newline="\n")
        self.names[key] = n
        return n

    def run(self, keys, stdin=None, extra=None, args=("--harness-client=claude", "--budget=30"), timeout=90, raw_names=None):
        names = raw_names if raw_names is not None else [self.names.get(k, k) for k in keys]
        return sh([PY, "-s", "-X", "utf8", str(self.hooks / "run_hook_group.py"), *names, *args], self.root,
                  payload() if stdin is None else stdin, {"HK_LOG": str(self.log), **(extra or {})}, timeout)

    def ran(self):
        logs = sorted(self.root.glob(self.log.name + ".*"), key=lambda f: f.stat().st_mtime_ns)
        return [x[len(f"zz_{self.prefix}_"):-3] for f in logs for x in f.read_text().split()]


def spec_of(p):
    return p.json().get("hookSpecificOutput") or {}


# ================================================================================================ criterion 2
def test_c2_all_denial_reasons_and_contexts_in_one_deny():
    g = Group("merge", a=DENY_A, c1=CTX1, b=DENY_B, c2=CTX2, al=ALLOW, q=ASK)
    p = g.run(["al", "c1", "a", "q", "b", "c2"])
    h = spec_of(p)
    assert p.rc == 0 and h["permissionDecision"] == "deny" and h["hookEventName"] == PRE, p
    assert "REASON-A" in h["permissionDecisionReason"] and "REASON-B" in h["permissionDecisionReason"], p
    assert "FINE" not in h["permissionDecisionReason"] and "ASK-ME" not in h["permissionDecisionReason"], p
    assert "CONTEXT-ONE" in h["additionalContext"] and "CONTEXT-TWO" in h["additionalContext"], p
    assert g.ran() == ["al", "c1", "a", "q", "b", "c2"], g.ran()


def test_c2_precedence_deny_over_ask_over_allow_in_both_orders():
    g = Group("prec", a=DENY_A, q=ASK, al=ALLOW, s=SILENT, c=CTX1)
    cases = [(["al", "q"], "ask", "ASK-ME"), (["q", "al"], "ask", "ASK-ME"), (["al", "a"], "deny", "REASON-A"),
             (["a", "al"], "deny", "REASON-A"), (["q", "a"], "deny", "REASON-A"), (["a", "q"], "deny", "REASON-A"),
             (["s", "al"], "allow", "FINE"), (["al", "c"], "allow", "FINE")]
    for (keys, want, reason), p in zip(cases, parallel([lambda k=k: g.run(k) for k, _, _ in cases])):
        h = spec_of(p)
        assert p.rc == 0 and h.get("permissionDecision") == want and h.get("permissionDecisionReason") == reason, (keys, p)
    quiet = g.run(["s", "s"])
    assert quiet.rc == 0 and quiet.out == "" and quiet.err == "", quiet


def test_c2_exit_2_stays_exit_2_with_stderr_and_other_reasons_and_context():
    g = Group("exit2", e=EXIT2, b=DENY_B, c=CTX1, al=ALLOW)
    alone, mixed, rev, post = parallel([lambda: g.run(["al", "e"]), lambda: g.run(["e", "b", "c"]),
                                        lambda: g.run(["b", "c", "e"]),
                                        lambda: g.run(["e", "c"], payload(POST, tool_response={"stdout": "x"}))])
    assert alone.rc == 2 and alone.err.replace("\r", "") == "REASON-EXIT2\n" and alone.out == "", alone
    for p in (mixed, rev):
        assert p.rc == 2, p
        for word in ("REASON-EXIT2", "REASON-B", "CONTEXT-ONE"):
            assert p.err.count(word) == 1, (word, p)
    assert post.rc == 2 and "REASON-EXIT2" in post.err and "CONTEXT-ONE" in post.err, post


def test_c2_post_tool_block_and_top_level_fields_survive():
    g = Group("post", blk=emit({"decision": "block", "reason": "BLOCK-ONE"}), blk2=emit({"decision": "block", "reason": "BLOCK-TWO"}),
              c=emit(specific(POST, additionalContext="POST-CTX")), m=emit({"systemMessage": "SYS-ONE"}),
              m2=emit({"systemMessage": "SYS-TWO", "continue": False, "stopReason": "STOP-WHY"}))
    stdin = payload(POST, tool_response={"stdout": "x"})
    p = g.run(["c", "blk", "m", "blk2", "m2"], stdin)
    o = p.json()
    assert p.rc == 0 and o["decision"] == "block" and "BLOCK-ONE" in o["reason"] and "BLOCK-TWO" in o["reason"], p
    assert o["hookSpecificOutput"] == {"hookEventName": POST, "additionalContext": "POST-CTX"}, p
    assert "SYS-ONE" in o["systemMessage"] and "SYS-TWO" in o["systemMessage"], p
    assert o["continue"] is False and o["stopReason"] == "STOP-WHY", p
    pre = g.run(["blk"])
    h = spec_of(pre)
    assert pre.rc == 0 and h["permissionDecision"] == "deny" and h["permissionDecisionReason"] == "BLOCK-ONE", pre


# ================================================================================================ criterion 3
PROBE = r"""
import json, os, sys, warnings, signal
raw = sys.stdin.buffer.read()
argv0 = list(sys.argv)  # _agentio removes the client flag on import
import _agentio, secret_policy
snap = {"stdin": raw.hex(), "argv": argv0, "env": {k: v for k, v in os.environ.items() if k != "HK_OUT"},
        "cwd": os.getcwd(), "path": sys.path, "name": __name__, "file": __file__,
        "mark": [getattr(_agentio, "HK_MARK", None), getattr(secret_policy, "HK_MARK", None)],
        "leak": globals().get("HK_GLOBAL"), "main_attr": getattr(sys.modules["__main__"], "HK_GLOBAL", None),
        "filters": [str(f) for f in warnings.filters], "depth": sys.getrecursionlimit(),
        "sigint": getattr(signal.getsignal(signal.SIGINT), "__name__", str(signal.getsignal(signal.SIGINT))),
        "enc": sys.stdin.encoding}
open(os.environ["HK_OUT"], "w", encoding="utf-8").write(json.dumps(snap))
"""
MUTATE = r"""
import os, sys, warnings, signal
import _agentio, secret_policy
_agentio.HK_MARK = secret_policy.HK_MARK = "dirty"
HK_GLOBAL = "dirty"
sys.stdin.read()
os.environ["HK_ADDED"] = "1"
os.environ["HK_KEEP"] = "changed"
del os.environ["HK_DELETE"]
os.chdir(os.path.dirname(os.getcwd()))
sys.path.insert(0, "Z:/dirty"); sys.path.append("Z:/dirty2")
sys.argv.append("--dirty"); sys.argv[0] = "dirty"
warnings.simplefilter("error")
signal.signal(signal.SIGINT, signal.SIG_IGN)
sys.setrecursionlimit(5000)
sys.stdout.write(""); sys.stdout.close()
"""


def test_c3_check_sees_the_same_inputs_after_a_dirty_check():
    g = Group("iso", dirty=MUTATE, probe=PROBE, dirty_crash=MUTATE + "raise RuntimeError('x')\n",
              dirty_exit=MUTATE + "sys.exit(2)\n")
    stdin = b'\xef\xbb\xbf{"hook_event_name": "PreToolUse",\r\n "tool_input": {"command": "\xd0\xb6 \xff"}}\r\n'
    extra = {"HK_KEEP": "original", "HK_DELETE": "here"}
    ref_out = g.root / "ref.json"
    ref = sh([PY, "-s", "-X", "utf8", str(g.hooks / "run_hook.py"), g.names["probe"], "--harness-client=claude"], g.root,
             stdin, {**extra, "HK_OUT": str(ref_out), "HK_LOG": str(g.log)})
    assert ref.rc == 0, ref
    want = json.loads(ref_out.read_text(encoding="utf-8"))
    assert want["stdin"] == stdin.hex()
    for i, dirty in enumerate(("dirty", "dirty_crash", "dirty_exit")):
        out = g.root / f"g{i}.json"
        p = g.run([dirty, "probe"], stdin, {**extra, "HK_OUT": str(out)})
        assert p.rc == (2 if dirty == "dirty_exit" else 0 if dirty == "dirty" else 1), p
        got = json.loads(out.read_text(encoding="utf-8"))
        assert got["mark"] == [None, None] and got["leak"] is None and got["main_attr"] is None, got
        assert got["argv"] == [str(g.hooks / g.names["probe"]), "--harness-client=claude"], got["argv"]
        assert got["env"]["HK_KEEP"] == "original" and got["env"]["HK_DELETE"] == "here" and "HK_ADDED" not in got["env"]
        assert os.path.normcase(got["cwd"]) == os.path.normcase(str(g.root)), got["cwd"]
        for key in want:
            assert got[key] == want[key], (dirty, key, got[key], want[key])


def test_c3_same_check_twice_gets_fresh_module_state():
    body = ("import _agentio, json, sys\n_agentio.HK_N = getattr(_agentio, 'HK_N', 0) + 1\n"
            "sys.stderr.write('n=%d;' % _agentio.HK_N)\n")
    g = Group("fresh", one=body, two=body)
    p = g.run(["one", "two", "one"])
    assert p.rc == 0 and re.findall(r"n=\d+", p.err) == ["n=1", "n=1", "n=1"], p


# ================================================================================================ criterion 4
def test_c4_crash_hides_no_denial_before_or_after():
    g = Group("crash", x=CRASH, y=CRASH.replace("BOOM-CRASH", "BOOM-SECOND"), a=DENY_A, e=EXIT2, s=SILENT,
              one="import sys\nsys.exit(1)\n", k="raise KeyboardInterrupt\n")
    json_deny, exit_deny, alone, after = parallel([lambda: g.run(["x", "a", "y"]), lambda: g.run(["x", "e", "k"]),
                                                   lambda: g.run(["s", "x", "one"]), lambda: g.run(["a", "k", "s"])])
    for p in (json_deny, after):
        assert p.rc == 0 and spec_of(p)["permissionDecision"] == "deny" and "REASON-A" in p.out, p
    assert "BOOM-CRASH" in json_deny.err and "BOOM-SECOND" in json_deny.err, json_deny
    assert exit_deny.rc == 2 and "REASON-EXIT2" in exit_deny.err, exit_deny
    assert alone.rc == 1 and alone.out == "" and "BOOM-CRASH" in alone.err and g.names["one"] in alone.err, alone
    assert sorted(g.ran()) == sorted(["x", "a", "y", "x", "e", "k", "s", "x", "one", "a", "k", "s"]), g.ran()


def _exclusive(path):
    """Open a file with no sharing, so that another process cannot read it (Windows)."""
    k = ctypes.windll.kernel32
    k.CreateFileW.restype = ctypes.c_void_p
    h = k.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    assert h not in (None, ctypes.c_void_p(-1).value)
    return lambda: k.CloseHandle(ctypes.c_void_p(h))


def test_c4_missing_unreadable_uncompilable_check_refuses_pre_tool_use():
    g = Group("load", s=SILENT, t=SILENT)
    syntax = g.add("syntax", "def (:\n", log=False)
    nul = g.add("nul", "x = 1\0\n", log=False)
    locked = g.add("locked", SILENT)
    folder = f"zz_{g.prefix}_folder.py"
    (g.hooks / folder).mkdir()
    missing = f"zz_{g.prefix}_missing.py"
    close = _exclusive(g.hooks / locked) if os.name == "nt" else None
    try:
        bad = [syntax, nul, folder, missing] + ([locked] if close else [])
        res = parallel([lambda n=n: g.run(["s", n, "t"]) for n in bad])
        post = g.run(["s", missing, "t"], payload(POST, tool_response={"stdout": "x"}))
    finally:
        if close:
            close()
    for name, p in zip(bad, res):
        assert p.rc == 2 and name in p.err and p.out == "" and p.secs < 30, (name, p)
    assert post.rc == 1 and missing in post.err, post
    assert g.ran().count("s") == g.ran().count("t") == len(bad) + 1, g.ran()


def test_c4_bad_arguments_refuse_and_run_nothing():
    g = Group("args", s=SILENT)
    s = g.names["s"]
    cases = [([], ()), ([s], ("--nope",)), (["../" + s], ()), (["x.txt"], ()), (["run_hook.py"], ()),
             (["run_hook_group.py"], ()), ([s], ("--budget=abc",)), ([s], ("--budget=0",)), ([s], ("--budget=-1",)),
             ([s], ("--harness-client=other",))]
    res = parallel([lambda c=c: g.run(None, raw_names=c[0], args=c[1]) for c in cases])
    for (names, args), p in zip(cases, res):
        bad = args[0] if args else (names[0] if names else "no hook script")
        bad = "abc" if bad == "--budget=abc" else bad  # float() names only the value
        assert p.rc == 2 and bad in p.err and p.out == "" and p.secs < 30, (names, args, p)
    assert g.ran() == [], g.ran()
    post = g.run(None, payload(POST, tool_response={}), raw_names=[s], args=("--nope",))
    assert post.rc == 1 and "--nope" in post.err, post


def test_c4_expired_budget_refuses_and_names_the_check():
    g = Group("slow", a=DENY_A, slow="import time\ntime.sleep(40)\n", late=SILENT)
    args = ("--harness-client=claude", "--budget=2")
    pre, post = parallel([lambda: g.run(["a", "slow", "late"], args=args),
                          lambda: g.run(["slow"], payload(POST, tool_response={}), args=args)])
    assert pre.rc == 2 and g.names["slow"] in pre.err and g.names["late"] in pre.err and "REASON-A" in pre.err, pre
    assert post.rc == 1 and g.names["slow"] in post.err, post
    assert pre.secs < 20 and post.secs < 20, (pre.secs, post.secs)
    assert sorted(g.ran()) == ["a", "slow", "slow"], g.ran()


def _child(kwargs):
    return f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', 'import time; time.sleep(25)'], {kwargs})\n"


def test_c4_budget_also_ends_a_check_blocked_in_a_child_process():
    g = Group("child", captured=_child("capture_output=True, stdin=subprocess.DEVNULL"),
              err_inherited=_child("stdout=subprocess.PIPE, stdin=subprocess.DEVNULL"),
              all_inherited=_child("stdin=subprocess.DEVNULL"), a=DENY_A)
    args = ("--harness-client=claude", "--budget=2")
    keys = ["captured", "err_inherited", "all_inherited"]
    res = parallel([lambda k=k: g.run(["a", k], args=args) for k in keys])
    slow = []
    for key, p in zip(keys, res):
        assert p.rc == 2 and g.names[key] in p.err and "REASON-A" in p.err, (key, p)
        if p.secs >= 20:  # the client waits until the streams close; the child sleeps 25 s
            slow.append((key, round(p.secs, 1)))
    assert not slow, f"client kept waiting after the budget: {slow}"


def test_c4_budget_ends_a_check_that_never_releases_the_interpreter():
    g = Group("gil", a=DENY_A, spin="import re\nre.match(r'(a+)+$', 'a' * 64 + 'b')\n")
    args = ("--harness-client=claude", "--budget=2")
    try:
        pre, post = parallel([lambda: g.run(["a", "spin"], args=args, timeout=35),
                              lambda: g.run(["spin"], payload(POST, tool_response={}), args=args, timeout=35)])
    except subprocess.TimeoutExpired:
        raise AssertionError("budget 2 s: the process was still running after 35 s (runaway regular expression)")
    # the native fallback cannot write anything: only the exit code and the time are observable
    assert pre.rc == 2 and pre.out == "", pre
    assert post.rc == 1 and post.out == "", post
    for p in (pre, post):
        assert 2 + 8 <= p.secs <= 2 + 25, ("fallback about 10 s after the budget", p.secs)


# ================================================================================================ criterion 6 (rows)
def test_c6_one_metrics_row_per_check_with_run_hook_fields_and_codes():
    checks = {"al": SILENT, "dj": DENY_A, "e2": EXIT2, "bl": emit({"decision": "block", "reason": "r"}), "cr": CRASH,
              "one": "import sys\nsys.exit(1)\n"}
    want = {"al": ("allow", "exit0"), "dj": ("deny", "exit0"), "e2": ("deny", "exit2"), "bl": ("block", "exit0"),
            "cr": ("error", "exit1"), "one": ("error", "exit1")}
    g = Group("rows", **checks)
    missing = f"zz_{g.prefix}_gone.py"
    stdin = payload(session_id="sess-rows", cwd="D:/hkproj/demo", agent_type="tester")
    p = g.run(None, stdin, raw_names=[*g.names.values(), missing])
    assert p.rc == 2, p
    rows = rows_of(g.root)
    assert [r["hook"] for r in rows] == [*g.names.values(), missing], rows
    for key, r in zip([*checks, "missing"], rows):
        assert (r["decision"], r["reason"]) == want.get(key, ("deny", "exit2")), (key, r)
        assert (r["event"], r["client"], r["session"], r["project"], r["agent"], r["rid"]) == \
               (PRE, "claude", "sess-rows", "demo", "tester", ""), r
        assert isinstance(r["ms"], int) and 0 <= r["ms"] < 30000 and r["ts"], r
    ref = Group("rows-ref", **checks)
    for n in ref.names.values():
        sh([PY, "-s", "-X", "utf8", str(ref.hooks / "run_hook.py"), n, "--harness-client=claude"], ref.root, stdin,
           {"HK_LOG": str(ref.log)})
    old = rows_of(ref.root)
    assert len(old) == len(checks)
    drop = ("ts", "ms", "hook")
    for a, b in zip(rows, old):
        assert list(a) == list(b) and {k: v for k, v in a.items() if k not in drop} == \
               {k: v for k, v in b.items() if k not in drop}, (a, b)


# ================================================================================================ builds
@lru_cache(None)
def builds():
    """(home, new out/claude+codex, old out/claude+codex), both built with the same fake home."""
    root = hv2.fresh("b")
    new_src = hv2.copy_source("hk-new")
    old_src = hv2.fresh("hk-old") / "src"
    old_src.mkdir()
    tar = subprocess.run(["git", "-C", str(hv2.SRC), "archive", BASE_REF, "harness", "tools"], capture_output=True,
                         check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
        tf.extractall(old_src, filter="data")
    for p in parallel([lambda s=s: sh([PY, str(s / "tools" / "build.py"), "--python", PY], root, cwd=s, timeout=200)
                       for s in (new_src, old_src)]):
        assert p.rc == 0, p
    return root / "userhome", new_src / "out", old_src / "out"


def read_json(p):
    return json.loads(Path(p).read_text(encoding="utf-8"))


ALIAS = {"Task": "Agent", "KillShell": "TaskStop", "KillBash": "TaskStop"}


def matches(matcher, tool):
    if matcher in (None, "", "*"):
        return True
    if re.fullmatch(r"[A-Za-z0-9_|, -]+", matcher):
        return ALIAS.get(tool, tool) in {ALIAS.get(x.strip(), x.strip()) for x in re.split(r"[|,]", matcher)}
    new = ALIAS.get(tool, tool)
    names = {tool, new, *(o for o, c in ALIAS.items() if c == new)}
    return any(re.search(matcher, n) for n in names)


def expected_checks(event, tool):
    return [h["script"] for h in REG if h["event"] == event and "claude" in h and matches(h["claude"], tool)]


def scripts_of(entry):
    a = entry["args"]
    i = next(i for i, x in enumerate(a) if x.endswith(("run_hook.py", "run_hook_group.py")))
    return [x for x in a[i + 1:] if not x.startswith("--")]


def entries_for(cfg, event, tool):
    return [h for g in cfg["hooks"].get(event, []) if matches(g.get("matcher"), tool) for h in g["hooks"]]


TOOLS_UNDER_TEST = ["Bash", "PowerShell", "Read", "Grep", "Glob", "Edit", "Write", "MultiEdit", "NotebookEdit", "Agent",
                    "Task", "ExitPlanMode", "AskUserQuestion", "TodoWrite", "TaskCreate", "BashOutput", "WebFetch",
                    "mcp__pm-bridge__gpt_send", "mcp__pm-bridge__gpt_send_review", "mcp__pm-bridge__pm_bridge_health",
                    "mcp__other__lookup", "mcp__other__Edit", "NotebookRead", "AgentX", "Skill", "KillShell", "KillBash", "TaskStop"]


# Hooks added after BASE_REF: the only difference from that build the comparisons below allow.
ADDED_SINCE_BASE = {"evidence_guard.py": PRE,  # HK-EVIDENCE
                    "event_log.py": POST,  # HK-CLOSE, docs/DESIGN_EVENT_FORMAT.md stage 4
                    "gpt_request_form.py": PRE}  # HK-TAILS
_SHELL_AND_EDIT = {"Bash", "PowerShell", "Edit", "Write", "MultiEdit", "NotebookEdit"}
ADDED_CLAUDE_TOOLS = {"evidence_guard.py": _SHELL_AND_EDIT, "event_log.py": _SHELL_AND_EDIT,
                      "gpt_request_form.py": {"mcp__pm-bridge__gpt_send", "mcp__pm-bridge__gpt_send_review"}}


def without_added(cfg):
    """(cfg without the hooks of ADDED_SINCE_BASE, what was removed as (event, matcher) pairs) for a Codex hooks.json."""
    hooks, removed = {}, []
    for event, groups in cfg["hooks"].items():
        hooks[event] = []
        for g in groups:
            kept = [h for h in g["hooks"] if not any(n in json.dumps(h) for n in ADDED_SINCE_BASE)]
            removed += [(event, g.get("matcher"))] * (len(g["hooks"]) - len(kept))
            if kept:
                hooks[event].append({**g, "hooks": kept})
    return {**cfg, "hooks": hooks}, removed


# ================================================================================================ criterion 1
def test_c1_every_tool_runs_its_registry_checks_once():
    cfg = read_json(builds()[1] / "claude" / "settings.hooks.json")
    before = read_json(builds()[2] / "claude" / "settings.hooks.json")  # one process per check, built from BASE_REF
    for event in (PRE, POST, FAIL):
        for tool in TOOLS_UNDER_TEST:
            old = [s for e in entries_for(before, event, tool) for s in scripts_of(e)]
            new = [scripts_of(e) for e in entries_for(cfg, event, tool)]
            assert not set(ADDED_SINCE_BASE) & set(old), (event, tool, "old", old)
            added = [s for e in new for s in e if s in ADDED_SINCE_BASE]
            allowed = [n for n, ev in ADDED_SINCE_BASE.items() if ev == event and tool in ADDED_CLAUDE_TOOLS[n]]
            assert added == allowed, (event, tool, "added", added, "allowed", allowed)
            kept = [[s for s in e if s not in ADDED_SINCE_BASE] for e in new]
            assert sorted(s for e in kept for s in e) == sorted(old), (event, tool, "new", new, "old", old)
            for e in kept:
                assert e == [s for s in old if s in e], (event, tool, "order", e, "old", old)
    for event in (PRE, POST, FAIL):
        for tool in TOOLS_UNDER_TEST:
            got = entries_for(cfg, event, tool)
            ran = [s for e in got for s in scripts_of(e)]
            want = expected_checks(event, tool)
            assert sorted(ran) == sorted(want), (event, tool, "got", ran, "want", want)
            groups = [e for e in got if scripts_of(e) != ["agent_visibility.py"]]
            assert len(groups) <= 1, (event, tool, [scripts_of(e) for e in got])
            for e in got:
                s = scripts_of(e)
                order = [x for x in want if x in s]
                assert s == order, (event, tool, "not in registry order", s, order)
                if len(s) > 1:
                    budget = [a for a in e["args"] if a.startswith("--budget=")]
                    assert e["timeout"] == 300 and budget == ["--budget=240"], e
                    assert "--harness-client=claude" in e["args"], e
    for event in (PRE, POST, FAIL):
        assert len(entries_for(cfg, event, "Bash")) == 1, (event, entries_for(cfg, event, "Bash"))
    assert len(expected_checks(PRE, "Bash")) >= 10 and len(expected_checks(PRE, "mcp__other__lookup")) == 0


# ================================================================================================ criterion 6 (builds)
def test_c6_codex_and_ungrouped_claude_events_are_unchanged():
    _, new, old = builds()
    codex, removed = without_added(read_json(new / "codex" / "hooks.json"))
    assert sorted(removed) == [(POST, "Bash|apply_patch"), (PRE, "Bash|apply_patch")], removed
    assert codex == read_json(old / "codex" / "hooks.json")
    assert not (new / "codex" / "hooks" / "run_hook_group.py").exists()
    a, b = read_json(new / "claude" / "settings.hooks.json")["hooks"], read_json(old / "claude" / "settings.hooks.json")["hooks"]
    assert set(a) == set(b)
    rest = set(b) - {PRE, POST, FAIL}
    assert {"Stop", "SubagentStop", "UserPromptSubmit", "PreCompact", "PermissionRequest", "Notification"} <= rest, rest
    for event in rest:
        assert a[event] == b[event], event


# ================================================================================================ criterion 5
def install(src, claude_home, snap, root):
    return sh([PY, str(hv2.TOOLS / "install_claude.py"), "--home", str(claude_home), "--snapshot", str(snap),
               "--source", str(src)], root, timeout=200)


def _c5_home():
    """A home with the old build installed and foreign hooks beside it, plus what both C5 cases compare with."""
    userhome, new, old = builds()
    root = userhome.parent
    home = userhome / ".claude"
    shutil.rmtree(home, ignore_errors=True)
    shutil.copytree(old / "claude" / "hooks", home / "hooks")
    old_cfg = read_json(old / "claude" / "settings.hooks.json")["hooks"]
    new_cfg = read_json(new / "claude" / "settings.hooks.json")["hooks"]
    af = {"matcher": "Bash", "hooks": [{"type": "command", "command": "python D:/Repo/Agentic_Framework/tools/af_cli.py hook"}]}
    wrap = {"matcher": "Bash", "hooks": [{"type": "command", "command": PY, "args": [
        "-s", "-X", "utf8", str(home / "hooks" / "run_hook_group.py"), "go_gate.py", "my_own_check.py",
        "--harness-client=claude", "--budget=50"]}]}
    post = {"matcher": "Edit", "hooks": [{"type": "command", "command": "myaudit --all"}]}
    merged = {k: list(v) for k, v in old_cfg.items()}
    merged[PRE] = [af, *merged[PRE], wrap]
    merged[POST] = merged[POST] + [post]
    original = json.dumps({"permissions": {"allow": ["Bash(ls)"]}, "hooks": merged}, indent=4).encode("utf-8")
    (home / "settings.json").write_bytes(original)
    (home / "CLAUDE.md").write_text("mine")  # restore.ps1 fails without one, also on f2ec681
    return root, home, new, old, old_cfg, new_cfg, original, {PRE: [af, wrap], POST: [post]}


def test_c5_install_replaces_singles_keeps_foreign_is_idempotent_and_restores():
    root, home, new, old, old_cfg, new_cfg, original, extra = _c5_home()
    p = install(new / "claude", home, root / "snap1", root)
    assert p.rc == 0, p
    got = read_json(home / "settings.json")
    assert got["permissions"] == {"allow": ["Bash(ls)"]}
    for event in set(new_cfg) | set(got["hooks"]):
        assert got["hooks"].get(event) == new_cfg.get(event, []) + extra.get(event, []), (event, got["hooks"].get(event))
    for e in [h for ev in (PRE, POST, FAIL) for g in new_cfg[ev] for h in g["hooks"]]:
        assert all((home / "hooks" / s).is_file() for s in scripts_of(e)), e
    first = (home / "settings.json").read_bytes()
    p2 = install(new / "claude", home, root / "snap2", root)
    assert p2.rc == 0 and (home / "settings.json").read_bytes() == first, p2
    for snap in ("snap2", "snap1"):
        r = sh(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(root / snap / "restore.ps1")], root,
               timeout=200)
        assert r.rc == 0, r
        assert (home / "settings.json").read_bytes() == (first if snap == "snap2" else original), snap
    # rollback to the old build with the current installer, in the same home: the groups are recognised and replaced
    p3 = install(new / "claude", home, root / "snap3", root)
    p4 = install(old / "claude", home, root / "snap4", root)
    assert p3.rc == 0 and p4.rc == 0, (p3, p4)
    back = read_json(home / "settings.json")["hooks"]
    for event in set(old_cfg) | set(back):
        assert back.get(event) == old_cfg.get(event, []) + extra.get(event, []), (event, back.get(event))


# ================================================================================================ criterion 7
TOKEN = "ghp_" + "Ab1" * 12


def transcript(path, text):
    rows = [{"type": "user", "timestamp": "2026-12-28T10:00:00Z", "message": {"role": "user", "content": text}},
            {"type": "assistant", "timestamp": "2026-12-28T10:00:01Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "Looking at it now."}]}}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8", newline="\n")


# name: (event, tool, tool_input, checks that must deny)
CASES = {
    "ls": (PRE, "Bash", {"command": "ls"}, set()),
    "git_status": (PRE, "Bash", {"command": "git status"}, set()),
    "pytest_full": (PRE, "Bash", {"command": "python -m pytest"}, {"rules_gate.py"}),
    "npm_test": (PRE, "PowerShell", {"command": "npm test"}, {"rules_gate.py"}),
    "push_main": (PRE, "Bash", {"command": "git push origin main"}, None),
    "reset_hard": (PRE, "Bash", {"command": "git reset --hard HEAD~1"}, None),
    "print_secret": (PRE, "Bash", {"command": "echo $GITHUB_TOKEN"}, {"secret_guard.py"}),
    "read_env": (PRE, "Read", {"file_path": "D:/hkproj/demo/.env"}, {"secret_guard.py"}),
    "git_commit": (PRE, "Bash", {"command": "git commit -m change"}, None),
    "worktree_add": (PRE, "Bash", {"command": "git worktree add ../other -b other"}, {"worktree_policy.py"}),
    "agent_opus": (PRE, "Agent", {"subagent_type": "code-reviewer", "model": "opus", "prompt": "review",
                                  "description": "code-reviewer"}, {"agent_model_gate.py"}),
    "edit": (PRE, "Edit", {"file_path": "D:/hkproj/demo/src/a.py", "old_string": "1", "new_string": "2"},
             {"go_gate.py", "plan_first_gate.py"}),
    "post_token": (POST, "Bash", {"command": "ls"}, set()),
    "failure_token": (FAIL, "Bash", {"command": "ls"}, set()),
}


def reason_of(p):
    if p.rc == 2:
        return p.err.strip()
    if not p.out.strip():
        return ""
    o = p.json()
    h = o.get("hookSpecificOutput") or {}
    if h.get("permissionDecision") == "deny":
        return h.get("permissionDecisionReason", "")
    return o.get("reason", "") if o.get("decision") == "block" else ""


def context_of(p):
    if p.rc != 0 or not p.out.strip():
        return ""
    return (p.json().get("hookSpecificOutput") or {}).get("additionalContext", "")


@lru_cache(None)
def _case_repo_once():
    repo = hv2.fresh("hk-template") / "repo"
    (repo / "core").mkdir(parents=True)
    for args in (["init", "-q", "-b", "feature"], ["config", "user.name", "t"], ["config", "user.email", "t@t"]):
        assert hv2.git(repo, *args).rc == 0
    hv2.commit(repo, "core/DECISION_LOG.md", "# log\n", "init")
    return repo


_CASE_REPO_LOCK = threading.Lock()


def case_repo():
    """The repository every real-check case starts from, built once; run_case copies it."""
    with _CASE_REPO_LOCK:
        return _case_repo_once()


def run_case(name):
    userhome, new, _ = builds()
    event, tool, ti, must = CASES[name]
    hooks = new / "claude" / "hooks"
    cfg = read_json(new / "claude" / "settings.hooks.json")
    base = hv2.fresh("hk-real")
    sides = {}
    for side in ("g", "s"):
        root = base / side
        repo = root / "repo"
        shutil.copytree(case_repo(), repo)
        (repo / "a.py").write_text("a = 1\n")
        assert hv2.git(repo, "add", "a.py").rc == 0
        transcript(root / "t.jsonl", "Tell me what this project does.")
        d = {"session_id": "sess-real", "cwd": str(repo), "hook_event_name": event, "tool_name": tool,
             "tool_input": ti, "transcript_path": str(root / "t.jsonl")}
        if event == POST:
            d["tool_response"] = {"stdout": "token is " + TOKEN, "stderr": ""}
        if event == FAIL:
            d["error"] = "command failed: token is " + TOKEN
        sides[side] = (root, repo, json.dumps(d).encode("utf-8"))

    def built(entry, side):
        root, repo, stdin = sides[side]
        args = [str(hooks / Path(a).name) if a.endswith(("run_hook.py", "run_hook_group.py")) else a for a in entry["args"]]
        return sh([PY, *args], root, stdin, cwd=repo)

    entries = entries_for(cfg, event, tool)
    wanted = expected_checks(event, tool)
    group = [built(e, "g") for e in entries]
    root, repo, stdin = sides["s"]
    single = [sh([PY, "-s", "-X", "utf8", str(hooks / "run_hook.py"), s, "--harness-client=claude"], root, stdin, cwd=repo)
              for s in wanted]

    def norm(text, side):
        r = str(sides[side][0])
        for v in (r, r.replace("\\", "/"), r.replace("\\", "\\\\")):
            text = text.replace(v, "<SIDE>")
        return re.sub(r"\d{4}-\d\d-\d\dT[\d:.+Z-]+", "<TS>", text).replace("\r", "").strip()

    denied = {s: norm(reason_of(p), "s") for s, p in zip(wanted, single) if reason_of(p)}
    dump = f"\nsingle={list(zip(wanted, single))}\ngroup={group}"
    if must is None:
        assert denied, f"{name}: no separate check denied{dump}"
    else:
        assert must <= set(denied) and (must or not denied), (name, "denying", sorted(denied), "want", sorted(must), dump)
    reasons = "\n".join(norm(reason_of(p), "g") for p in group if reason_of(p))
    assert bool(reasons) == bool(denied), (name, "decision differs", dump)
    assert any(p.rc == 2 for p in group) == any(p.rc == 2 for p in single), (name, "exit 2 differs", dump)
    left = reasons
    for s, r in sorted(denied.items(), key=lambda x: -len(x[1])):
        assert r in left, (name, "missing reason of", s, r, "in", reasons)
        left = left.replace(f"{s}: {r}" if f"{s}: {r}" in left else r, "", 1)
    if denied and not any(p.rc == 2 for p in group):
        assert not left.strip(), (name, "extra reason text", left)
    contexts = [norm(context_of(p), "s") for p in single if context_of(p)]
    merged = "\n".join(norm(context_of(p) if p.rc != 2 else p.err, "g") for p in group)
    for c in contexts:
        assert c in merged, (name, "context lost", c, merged, dump)
    if name in ("post_token", "failure_token"):
        assert contexts or denied, (name, "the token was not reported", dump)
        assert all(TOKEN not in p.out + p.err for p in group), (name, "token echoed", dump)
    assert sorted((r["hook"], r["decision"]) for r in rows_of(sides["g"][0]) if r["reason"].startswith("exit")) == \
           sorted((r["hook"], r["decision"]) for r in rows_of(sides["s"][0]) if r["reason"].startswith("exit")), \
        (name, rows_of(sides["g"][0]), rows_of(sides["s"][0]))
    return sorted(denied)


def test_c7_real_checks_group_equals_separate_processes():
    builds()
    bad = []
    with ThreadPoolExecutor(8) as ex:
        jobs = {n: ex.submit(run_case, n) for n in CASES}
        for n, j in jobs.items():
            try:
                print(f"  case {n}: denied by {j.result()}")
            except Exception as e:
                bad.append(n)
                print(f"  case {n} FAILED: {type(e).__name__}: {str(e)[:3000]}")
    assert not bad, bad


# ================================================================================================ contract changes
def test_c4_expired_budget_writes_one_timeout_row_for_the_running_check():
    g = Group("trow", a=DENY_A, slow="import time\ntime.sleep(40)\n", late=SILENT)
    p = g.run(["a", "slow", "late"], payload(session_id="sess-to", cwd="D:/hkproj/demo"),
              args=("--harness-client=claude", "--budget=2"))
    assert p.rc == 2, p
    rows = rows_of(g.root)
    assert len(rows) == 1, rows
    r = rows[0]
    assert (r["hook"], r["event"], r["decision"], r["reason"], r["session"], r["client"], r["project"]) == \
           (g.names["slow"], PRE, "error", "timeout", "sess-to", "claude", "demo"), r
    assert 1000 <= r["ms"] < 20000, r


# fault injection at interpreter start: the runner's set-up calls fail as they would on a broken machine
FAULTS = {
    "tmpfile": "import tempfile\ndef f(*a, **k): raise OSError('HK-NO-TMPFILE')\ntempfile.TemporaryFile = f\n",
    "dup": "import os\ndef f(*a, **k): raise OSError('HK-NO-DUP')\nos.dup = f\n",
    "dup2": "import os\ndef f(*a, **k): raise OSError('HK-NO-DUP2')\nos.dup2 = f\n",
    "thread": ("import threading\n_s = threading.Thread.start\ndef f(self):\n"
               "    if getattr(self, '_target', None) and self._target.__name__ == '_watchdog':\n"
               "        raise RuntimeError('HK-NO-THREAD')\n    _s(self)\nthreading.Thread.start = f\n"),
    "native": "import ctypes\ndef f(*a, **k): raise OSError('HK-NO-DLL')\nctypes.WinDLL = f\n",
}


def _fault_env(root, fault):
    d = root / f"fault_{fault}"
    d.mkdir(exist_ok=True)
    (d / "sitecustomize.py").write_text(FAULTS[fault], encoding="utf-8")
    return {"PYTHONPATH": str(d)}


def test_c4_without_a_capture_file_the_checks_still_run_and_decide():
    direct = "import os\nos.write(1, b'DIRECT-OUT')\n"
    g = Group("notmp", d=direct, a=DENY_A, e=EXIT2, al=ALLOW)
    env = _fault_env(g.root, "tmpfile")
    deny, ex2, allow = parallel([lambda: g.run(["d", "a"], extra=env), lambda: g.run(["d", "e"], extra=env),
                                 lambda: g.run(["d", "al"], extra=env)])
    assert deny.rc == 0 and spec_of(deny)["permissionDecision"] == "deny" and "REASON-A" in deny.out, deny
    assert ex2.rc == 2 and "REASON-EXIT2" in ex2.err, ex2
    assert allow.rc == 0 and spec_of(allow)["permissionDecision"] == "allow", allow
    for p in (deny, ex2, allow):
        assert "HK-NO-TMPFILE" in p.err and "DIRECT-OUT" not in p.out + p.err, p
    assert sorted(g.ran()) == sorted(["d", "a", "d", "e", "d", "al"]), g.ran()


def test_c4_set_up_failure_keeps_the_decision_and_never_exits_2_after_a_tool():
    g = Group("setup", a=DENY_A, c=emit(specific(POST, additionalContext="POST-CTX")))
    post_in = payload(POST, tool_response={"stdout": "x"})
    envs = {k: _fault_env(g.root, k) for k in FAULTS}
    pres = parallel([lambda k=k: g.run(["a"], extra=envs[k]) for k in FAULTS])
    posts = parallel([lambda k=k: g.run(["c"], post_in, extra=envs[k]) for k in FAULTS])
    for key, pre, post in zip(FAULTS, pres, posts):
        word = {"tmpfile": "HK-NO-TMPFILE", "dup": "HK-NO-DUP", "dup2": "HK-NO-DUP2", "thread": "HK-NO-THREAD",
                "native": "HK-NO-DLL"}[key]
        assert word in pre.err + post.err, ("the fault was not injected", key, pre, post)
        assert pre.rc == 0 and spec_of(pre).get("permissionDecision") == "deny", (key, pre)
        assert post.rc != 2, (key, post)
        assert post.rc == 0 and spec_of(post).get("additionalContext") == "POST-CTX", (key, post)


def test_c4_failed_check_is_named_in_a_system_message_next_to_other_output():
    g = Group("named", x=CRASH, one="import sys\nsys.exit(1)\n", a=DENY_A, c=emit(specific(POST, additionalContext="CTX")),
              al=ALLOW, m=emit({"systemMessage": "SYS-ONE"}), s=SILENT)
    gone = f"zz_{g.prefix}_gone.py"
    post_in = payload(POST, tool_response={"stdout": "x"})
    deny, allow, post, clean, alone = parallel([
        lambda: g.run(["x", "a"]), lambda: g.run(["one", "al", "m"]),
        lambda: g.run(None, post_in, raw_names=[gone, g.names["c"]]), lambda: g.run(["a", "s"]),
        lambda: g.run(["x", "s"])])
    assert deny.rc == 0 and g.names["x"] in deny.json()["systemMessage"], deny
    assert spec_of(deny)["permissionDecision"] == "deny", deny
    msg = allow.json()["systemMessage"]
    assert allow.rc == 0 and g.names["one"] in msg and "SYS-ONE" in msg and g.names["al"] not in msg, allow
    assert post.rc == 0 and gone in post.json()["systemMessage"] and spec_of(post)["additionalContext"] == "CTX", post
    assert clean.rc == 0 and "systemMessage" not in clean.json(), clean
    assert alone.rc == 1 and alone.out == "", alone


def test_c1_group_entries_are_built_only_on_windows():
    spec = importlib.util.spec_from_file_location("hk_build_mod", hv2.TOOLS / "build.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hk_build_mod"] = mod
    spec.loader.exec_module(mod)

    class Os:
        def __init__(self, name):
            self.name = name

        def __getattr__(self, attr):
            return getattr(os, attr)

    built = {}
    for name in ("nt", "posix"):
        mod.os = Os(name)
        built[name] = mod.hook_config("claude", Path("C:/hk/hooks"), "python")
    mod.os = os
    assert "run_hook_group.py" in json.dumps(built["nt"])
    assert "run_hook_group.py" not in json.dumps(built["posix"])
    for event in (PRE, POST, FAIL):
        for tool in ("Bash", "Read", "Edit", "Agent", "mcp__pm-bridge__gpt_send"):
            ran = [s for e in entries_for({"hooks": built["posix"]}, event, tool) for s in scripts_of(e)]
            assert sorted(ran) == sorted(expected_checks(event, tool)), (event, tool, ran)


def test_c1_old_tool_names_select_the_same_checks():
    spec = importlib.util.spec_from_file_location("hk_build_alias", hv2.TOOLS / "build.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hk_build_alias"] = mod
    spec.loader.exec_module(mod)
    # no registered matcher names TaskStop today, so the alias rule is shown on a registry of its own
    hooks = [{"script": "stop.py", "claude": "TaskStop"}, {"script": "agent.py", "claude": "Agent"},
             {"script": "old.py", "claude": "KillBash"}]
    entries = mod.claude_tool_groups(hooks)
    want = {"TaskStop": ["stop.py", "old.py"], "KillShell": ["stop.py", "old.py"], "KillBash": ["stop.py", "old.py"],
            "Agent": ["agent.py"], "Task": ["agent.py"], "Bash": []}
    for tool, scripts in want.items():
        got = [h["script"] for m, checks in entries if matches(m, tool) for h in checks]
        assert got == scripts, (tool, got, entries)
        # old and new name share one entry, so one process
        assert sum(matches(m, tool) for m, _ in entries) == bool(scripts), (tool, entries)


# ------------------------------------------------------------------------------------------------ time limits
BIG = 4_000_000  # far more than a pipe buffer holds
BIG_DENY = ("import json,sys\nsys.stdout.write(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',"
            f" 'permissionDecision': 'deny', 'permissionDecisionReason': 'R' * {BIG}}}}}))\n")
BIG_EXIT2 = f"import sys\nsys.stderr.write('E' * {BIG})\nsys.exit(2)\n"
BIG_BLOCK = f"import json,sys\nsys.stdout.write(json.dumps({{'decision': 'block', 'reason': 'B' * {BIG}}}))\n"


def unread(g, key, stdin):
    """(exit code or None, seconds) of a group whose client never reads the output."""
    t = time.monotonic()
    proc = subprocess.Popen([PY, "-s", "-X", "utf8", str(g.hooks / "run_hook_group.py"), g.names[key],
                             "--harness-client=claude", "--budget=2"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env_for(g.root, {"HK_LOG": str(g.log)}), cwd=str(g.root))
    try:
        proc.stdin.write(stdin)
        proc.stdin.close()
        try:
            return proc.wait(35), time.monotonic() - t
        except subprocess.TimeoutExpired:
            return None, time.monotonic() - t
    finally:
        proc.kill()
        proc.wait()
        proc.stdout.close()
        proc.stderr.close()


def test_c4_time_limit_holds_while_the_client_does_not_read_the_result():
    g = Group("full", out=BIG_DENY, err=BIG_EXIT2, post=BIG_BLOCK)
    cases = {"out": (payload(), 2), "err": (payload(), 2), "post": (payload(POST, tool_response={}), 1)}
    res = parallel([lambda k=k: unread(g, k, cases[k][0]) for k in cases])
    for key, (rc, secs) in zip(cases, res):
        assert rc == cases[key][1] and 2 + 8 <= secs <= 2 + 25, (key, rc, secs)


def test_c4_without_any_time_limit_pre_tool_use_refuses_before_a_check_runs():
    g = Group("nolimit", a=ALLOW, c=emit(specific(POST, additionalContext="POST-CTX")))
    env = _fault_env(g.root, "thread")
    with open(Path(env["PYTHONPATH"]) / "sitecustomize.py", "a", encoding="utf-8") as f:
        f.write(FAULTS["native"])
    pre = g.run(["a"], extra=env)
    assert pre.rc == 2 and pre.out == "" and "no time limit" in pre.err, pre
    assert "HK-NO-THREAD" in pre.err and "HK-NO-DLL" in pre.err, pre
    assert g.ran() == [], g.ran()
    post = g.run(["c"], payload(POST, tool_response={}), extra=env)
    assert post.rc == 0 and spec_of(post)["additionalContext"] == "POST-CTX", post
    for fault in ("thread", "native"):  # one of the two limits is enough
        one = g.run(["a"], extra=_fault_env(g.root, fault))
        assert one.rc == 0 and spec_of(one)["permissionDecision"] == "allow", (fault, one)


def test_c4_new_runner_beside_the_older_files_an_undo_leaves():
    root, hooks = hooks_copy("undo")
    for name in ("run_hook.py", "hook_metrics.py"):
        old = subprocess.run(["git", "-C", str(hv2.SRC), "show", f"{BASE_REF}:harness/hooks/{name}"],
                             capture_output=True, check=True).stdout
        (hooks / name).write_bytes(old)
    for name, body in (("zz_deny.py", DENY_A), ("zz_crash.py", CRASH), ("zz_exit2.py", EXIT2), ("zz_ok.py", SILENT)):
        (hooks / name).write_text(body, encoding="utf-8")

    def group(tag, *names):
        state = root / tag
        state.mkdir()
        p = sh([PY, "-s", "-X", "utf8", str(hooks / "run_hook_group.py"), *names, "--harness-client=claude",
                "--budget=30"], state, payload(session_id="sess-undo"))
        return p, [(r["hook"], r["decision"], r["reason"], r["event"], r["session"], r["client"]) for r in rows_of(state)]

    def row(hook, decision, reason):
        return (hook, decision, reason, PRE, "sess-undo", "claude")

    p, rows = group("deny", "zz_crash.py", "zz_deny.py", "zz_ok.py")
    assert p.rc == 0 and spec_of(p)["permissionDecision"] == "deny" and "REASON-A" in p.out, p
    assert rows == [row("zz_crash.py", "error", "exit1"), row("zz_deny.py", "deny", "exit0"),
                    row("zz_ok.py", "allow", "exit0")], rows
    p, rows = group("crash", "zz_crash.py")
    assert p.rc == 1 and p.out == "" and "BOOM-CRASH" in p.err and "internal error" not in p.err, p
    assert rows == [row("zz_crash.py", "error", "exit1")], rows
    p, rows = group("exit2", "zz_exit2.py", "zz_crash.py")
    assert p.rc == 2 and "REASON-EXIT2" in p.err, p
    assert rows == [row("zz_exit2.py", "deny", "exit2"), row("zz_crash.py", "error", "exit1")], rows


# ------------------------------------------------------------------------------------------------ B154
def hooks_copy(tag):
    """A private copy of the hooks folder without a bytecode cache, so a damaged helper is really read."""
    root = hv2.fresh("hk-b154-" + tag)
    shutil.copytree(hv2.SRC / "harness" / "hooks", root / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    return root, root / "hooks"


# (gate, helper, a command for which the gate needs that helper)
GATES = (("rules_gate.py", "_agentio", "ls"), ("repeat_work_gate.py", "_commit_detect", "git commit -m x"))


def gate_payload(command, event=PRE, **more):
    return payload(event, ti={"command": command}, **more)


def damage(path, how):
    """Returns a function that releases what was taken."""
    if how == "missing":
        path.unlink()
    elif how == "syntax":
        path.write_text("def (:\n", encoding="utf-8")
    elif how == "nul":
        path.write_bytes(b"x = 1\0\n")
    elif how == "unreadable":
        return _exclusive(path)
    return lambda: None


def runner_call(root, hooks, runner, script, client, stdin):
    return sh([PY, "-B", "-s", "-X", "utf8", str(hooks / runner), script, f"--harness-client={client}"], root, stdin)


def test_b154_a_helper_that_cannot_be_loaded_refuses_the_call():
    hows = ["missing", "syntax", "nul"] + (["unreadable"] if os.name == "nt" else [])
    bad = []

    def one(script, module, command, how):
        root, hooks = hooks_copy(how)
        release = damage(hooks / f"{module}.py", how)
        try:
            calls = [(r, c, e) for r in ("run_hook.py", "run_hook_group.py") for c in ("claude", "codex")
                     for e in (PRE,)] + [("run_hook.py", c, "PermissionRequest") for c in ("claude", "codex")]
            res = parallel([lambda x=x: runner_call(root, hooks, x[0], script, x[1], gate_payload(command, x[2])) for x in calls])
        finally:
            release()
        for call, p in zip(calls, res):
            if not (p.rc == 2 and script in p.err and module in p.err and p.out == ""):
                bad.append((script, how, call, p))

    parallel([lambda g=g, how=how: one(*g, how) for g in GATES for how in hows], 4)
    assert not bad, bad[:4]


def test_b154_intact_gates_pass_the_same_call():
    root, hooks = hooks_copy("intact")
    for script, _, command in GATES:
        for runner in ("run_hook.py", "run_hook_group.py"):
            p = runner_call(root, hooks, runner, script, "claude", gate_payload(command))
            assert p.rc == 0 and p.out == "", (script, runner, p)


def test_b154_repeat_work_gate_needs_its_helper_only_for_commit_like_commands():
    hows = ["missing", "syntax", "nul"] + (["unreadable"] if os.name == "nt" else [])
    for how in hows:
        root, hooks = hooks_copy("ls-" + how)
        release = damage(hooks / "_commit_detect.py", how)
        try:
            calls = [(r, c) for r in ("run_hook.py", "run_hook_group.py") for c in ("claude", "codex")]
            res = parallel([lambda x=x: runner_call(root, hooks, x[0], "repeat_work_gate.py", x[1], gate_payload("ls"))
                            for x in calls])
        finally:
            release()
        for call, p in zip(calls, res):
            assert p.rc == 0 and p.out == "" and p.err == "", (how, call, p)


def test_b154_stop_and_post_tool_use_keep_exit_1():
    for script, module, command in GATES:
        root, hooks = hooks_copy("late")
        (hooks / f"{module}.py").unlink()
        stop = gate_payload(command, "Stop")
        for client in ("claude", "codex"):
            post = gate_payload(command, POST, tool_response={})
            calls = [("run_hook.py", post), ("run_hook.py", stop), ("run_hook_group.py", post)]
            for (runner, stdin), p in zip(calls, parallel(
                    [lambda x=x: runner_call(root, hooks, x[0], script, client, x[1]) for x in calls])):
                assert p.rc == 1 and module in p.err, (script, runner, client, stdin, p)


ORDINARY = {
    "oserror": "open('Z:/hk-no-such-folder/x')\n",
    "runtime": "raise RuntimeError('HK-ORDINARY')\n",
    "guarded": ("try:\n    import hk_optional_package_absent\nexcept ImportError as e:\n"
                "    raise ImportError('optional package is needed', name=e.name)\n"),
    "stdlib_name": "from json import hk_no_such_name\n",
    "third_party": ("import sys, os\nsys.path.insert(0, os.environ['HK_SITE'])\nimport hk_outside_pkg\n"),
}


def test_b154_an_ordinary_exception_of_a_check_keeps_exit_1():
    root, hooks = hooks_copy("ordinary")
    (root / "site").mkdir()
    (root / "site" / "hk_outside_pkg.py").write_text("import hk_its_own_missing_dependency\n", encoding="utf-8")
    for key, body in ORDINARY.items():
        (hooks / f"zz_{key}.py").write_text(body, encoding="utf-8")
    calls = [(r, c, k) for r in ("run_hook.py", "run_hook_group.py") for c in ("claude", "codex") for k in ORDINARY]
    res = parallel([lambda x=x: sh([PY, "-s", "-X", "utf8", str(hooks / x[0]), f"zz_{x[2]}.py",
                                    f"--harness-client={x[1]}"], root, payload(), {"HK_SITE": str(root / "site")})
                    for x in calls])
    bad = [(x, p) for x, p in zip(calls, res) if not (p.rc == 1 and p.out == "" and "Traceback" in p.err)]
    assert not bad, bad[:4]


if __name__ == "__main__":
    pick = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit(hv2.run_all({n: f for n, f in list(globals().items()) if n.startswith("test_") and pick in n}, workers=16))
