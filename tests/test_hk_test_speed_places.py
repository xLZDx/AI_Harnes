"""HK-TEST-SPEED task .1: `tools/teststand.py run <dir> --local --heavy`, the places for heavy runs of one machine.
Every case has its own temporary home (USERPROFILE) with its own .claude/teststand.json, so the real state is untouched.
HKT_TESTSTAND points the file at a changed copy (used only to show that the cases can fail).
Run: python -I tests/test_hk_test_speed_places.py"""
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

_s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_s)
sys.modules["hv2"] = h
_s.loader.exec_module(h)

TOOL = Path(os.environ.get("HKT_TESTSTAND") or h.TOOLS / "teststand.py")
WAIT = "120"  # seconds a run that must get a place may wait; never reached by a correct product

# The command every run starts. argv: folder name mode [args]
JOB = r'''
import os, subprocess, sys, time
from pathlib import Path
d, name, mode = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
def until(test, limit=60):
    end = time.time() + limit
    while not test() and time.time() < end:
        time.sleep(0.05)
    return test()
def mark(kind, text=""):
    (d / f"{name}.{kind}.part").write_text(text)
    os.replace(d / f"{name}.{kind}.part", d / f"{name}.{kind}")
if mode == "count":      # argv[4] = how many must be inside together before anybody leaves
    mark("in")
    begin = time.time()
    seen, end = 0, begin + 20
    while time.time() < end:
        seen = max(seen, len(list(d.glob("*.in"))) - len(list(d.glob("*.out"))))
        if seen >= int(sys.argv[4]) or len(list(d.glob("*.seen"))):
            break
        time.sleep(0.02)
    mark("seen")
    time.sleep(1.0)
    mark("times", f"{begin} {time.time()}")
    mark("out")
elif mode == "hold":
    mark("in")
    until(lambda: (d / "release").exists())
    mark("out")
elif mode == "orphan":   # outlives its killed run, then asks for new heavy work
    mark("in")
    until(lambda: (d / "go").exists())
    tool, proj = sys.argv[4], sys.argv[5]
    with open(d / "orphan.log", "wb") as log:
        rc = subprocess.run([sys.executable, "-I", tool, "run", proj, "--local", "--heavy", "--heavy-wait", "1",
                             "--", sys.executable, "-I", "-S", __file__, str(d), "grand", "hold"],
                            stdin=subprocess.DEVNULL, stdout=log, stderr=log, timeout=90).returncode
    mark("rc", str(rc))
elif mode == "nest":     # argv[4] = tool, argv[5] = project, argv[6] = number of nested heavy runs at once
    procs = []
    for i in range(int(sys.argv[6])):
        log = open(d / f"inner{i}.log", "wb")
        procs.append(subprocess.Popen([sys.executable, "-I", sys.argv[4], "run", sys.argv[5], "--local", "--heavy",
                                       "--heavy-wait", "8", "--", sys.executable, "-I", "-S", __file__, str(d),
                                       f"inner{i}", "touch"], stdin=subprocess.DEVNULL, stdout=log, stderr=log))
    mark("rcs", " ".join(str(p.wait(timeout=90)) for p in procs))
elif mode == "touch":
    mark("in")
elif mode == "exit":
    sys.exit(int(sys.argv[4]))
elif mode == "sleep":
    mark("in")
    time.sleep(float(sys.argv[4]))
'''


class Box:
    def __init__(self, name, slots="absent"):
        self.root = h.fresh(name)
        self.home, self.proj, self.d = self.root / "home", self.root / "proj", self.root / "marks"
        for p in (self.home / ".claude", self.proj, self.d):
            p.mkdir(parents=True)
        cfg = {"user": "u", "addresses": ["192.168.0.236"], "identity": str(self.root / "id"), "root": "D:\\none"}
        if slots != "absent":
            cfg["heavy_slots"] = slots
        (self.home / ".claude" / "teststand.json").write_text(json.dumps(cfg), encoding="utf-8")
        self.job = self.root / "job.py"
        self.job.write_text(JOB, encoding="utf-8")
        self.env = {k: v for k, v in h.base_env().items() if not k.upper().startswith("TESTSTAND")}
        self.env["USERPROFILE"] = str(self.home)
        self.procs, self.n = [], 0

    def cmd(self, name, mode, *args):
        return [h.PY, "-I", "-S", str(self.job), str(self.d), name, mode, *map(str, args)]

    def start(self, command, *flags, env=None):
        self.n += 1
        log = self.root / f"run{self.n}.log"
        with open(log, "wb") as f:
            p = subprocess.Popen([h.PY, "-I", str(TOOL), "run", str(self.proj), *flags, "--", *command],
                                 stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                                 env={**self.env, **(env or {})}, cwd=str(self.root))
        p.log = log
        self.procs.append(p)
        return p

    def heavy(self, command, wait=WAIT, **kw):
        return self.start(command, "--local", "--heavy", "--heavy-wait", str(wait), **kw)

    @staticmethod
    def done(p, limit=90):
        rc = p.wait(timeout=limit)
        return rc, p.log.read_text(encoding="utf-8", errors="replace")

    def until(self, file, limit=45):
        end = time.time() + limit
        while not (self.d / file).exists():
            assert time.time() < end, (f"{file} did not appear",
                                       [p.log.read_text(errors="replace") for p in self.procs])
            time.sleep(0.05)

    def text(self, file):
        self.until(file)
        return (self.d / file).read_text()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        for f in ("release", "go"):
            (self.d / f).write_text("")
        for p in self.procs:
            try:
                p.wait(timeout=30)
            except subprocess.TimeoutExpired:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True, timeout=30)


def _peak(box):
    spans = [tuple(map(float, f.read_text().split())) for f in box.d.glob("*.times")]
    return max(sum(1 for b, e in spans if b <= t < e) for t, _ in spans), len(spans)


def _places(slots, runs, want):
    with Box(f"places{want}", slots) as b:
        ps = [b.heavy(b.cmd(f"j{i}", "count", want)) for i in range(runs)]
        for p in ps:
            rc, out = b.done(p)
            assert rc == 0, out
        peak, ran = _peak(b)
        assert ran == runs, (ran, runs)
        assert peak == want, f"peak of runs at once {peak}, places {want}"


def test_one_place_never_two_at_once():
    _places(1, 3, 1)


def test_three_places_never_more_than_three():
    _places(3, 7, 3)


def test_default_is_six_places():
    _places("absent", 8, 6)


def _invalid(value):
    with Box("invalid", value) as b:
        rc, out = b.done(b.heavy(b.cmd("x", "touch"), wait=1))
        assert rc != 0 and "heavy_slots" in out, (value, rc, out)
        assert not list(b.d.iterdir()), "a command was started"


def test_invalid_places_zero_refuses():
    _invalid(0)


def test_invalid_places_true_refuses():
    _invalid(True)


def test_invalid_places_string_refuses():
    _invalid("2")


def test_waiting_run_says_so_then_exit_5_and_starts_nothing():
    with Box("wait", 1) as b:
        holder = b.heavy(b.cmd("h", "hold"))
        b.until("h.in")
        t0 = time.time()
        rc, out = b.done(b.heavy(b.cmd("late", "touch"), wait=3))
        assert rc == 5, (rc, out)
        assert time.time() - t0 >= 3, "gave up before --heavy-wait"
        assert "waiting for one of 1 places" in out and "nothing was started" in out, out
        assert not (b.d / "late.in").exists() and holder.poll() is None


def test_run_without_heavy_is_not_held_up():
    with Box("light", 1) as b:
        holder = b.heavy(b.cmd("h", "hold"))
        b.until("h.in")
        rc, out = b.done(b.start(b.cmd("light", "touch"), "--local"), 40)
        assert rc == 0 and (b.d / "light.in").exists(), out
        assert holder.poll() is None and not (b.d / "h.out").exists(), "the holder had already ended"


def test_killed_owner_frees_the_place():
    with Box("killed", 1) as b:
        owner = b.heavy(b.cmd("h", "hold"))
        b.until("h.in")
        owner.kill()  # only the run itself; its command lives on until released
        owner.wait(timeout=30)
        rc, out = b.done(b.heavy(b.cmd("next", "touch"), wait=10))
        assert rc == 0 and (b.d / "next.in").exists(), out


def test_orphan_of_a_dead_owner_takes_a_real_place():
    with Box("orphan", 1) as b:
        owner = b.heavy(b.cmd("o", "orphan", TOOL, b.proj))
        b.until("o.in")
        owner.kill()
        owner.wait(timeout=30)
        (b.d / "go").write_text("")
        b.until("grand.in")  # the place was free, so the orphan's new run starts ...
        rc, out = b.done(b.heavy(b.cmd("other", "touch"), wait=1))
        assert rc == 5 and not (b.d / "other.in").exists(), f"... and it holds that place: rc {rc} {out}"


def test_orphan_of_a_dead_owner_waits_when_the_place_is_taken():
    with Box("orphanwait", 1) as b:
        owner = b.heavy(b.cmd("o", "orphan", TOOL, b.proj))
        b.until("o.in")
        owner.kill()
        owner.wait(timeout=30)
        b.heavy(b.cmd("h", "hold"))
        b.until("h.in")
        (b.d / "go").write_text("")
        assert b.text("o.rc") == "5", (b.d / "orphan.log").read_text(errors="replace")
        assert not (b.d / "grand.in").exists()


def _nested(count):
    with Box(f"nest{count}", 1) as b:
        rc, out = b.done(b.heavy(b.cmd("outer", "nest", TOOL, b.proj, count)))
        assert rc == 0, out
        rcs = b.text("outer.rcs").split()
        assert rcs == ["0"] * count, (rcs, [(b.d / f"inner{i}.log").read_text(errors="replace") for i in range(count)])
        assert len(list(b.d.glob("inner*.in"))) == count


def test_nested_run_does_not_hang():
    _nested(1)


def test_several_nested_at_once_with_one_place_do_not_hang():
    _nested(3)


def _free(b):
    rc, out = b.done(b.heavy(b.cmd("after", "touch"), wait=1))
    assert rc == 0 and (b.d / "after.in").exists(), out


def test_exit_code_passes_through_and_place_is_free():
    with Box("exit", 1) as b:
        rc, out = b.done(b.heavy(b.cmd("e", "exit", 7)))
        assert rc == 7 and "exit=7" in out, (rc, out)
        _free(b)


def test_timeout_is_124_and_place_is_free():
    with Box("timeout", 1) as b:
        p = b.start(b.cmd("s", "sleep", 60), "--local", "--heavy", "--heavy-wait", WAIT, "--timeout", "3")
        rc, out = b.done(p)
        assert rc == 124 and "TIMEOUT" in out, (rc, out)
        _free(b)


def test_command_that_cannot_start_frees_the_place():
    with Box("nostart", 1) as b:
        rc, out = b.done(b.heavy(b.cmd("n", "touch"), env={"COMSPEC": str(b.root / "no-shell.exe")}))
        assert rc != 0 and not (b.d / "n.in").exists(), (rc, out)
        rc, out = b.done(b.heavy(["no-such-command-hkt"]))
        assert rc not in (0, 5), (rc, out)
        _free(b)


def test_heavy_without_local_is_refused():
    with Box("nolocal", 1) as b:
        rc, out = b.done(b.start(b.cmd("x", "touch"), "--heavy"), 40)
        assert rc == 2 and "--local" in out, (rc, out)
        assert not list(b.d.iterdir())


if __name__ == "__main__":
    sys.exit(h.run_all(globals(), workers=16))
