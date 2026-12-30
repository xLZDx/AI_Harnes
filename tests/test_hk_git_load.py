"""Git load of the ledger and priority of test runs: what the speed files do not cover.

Plain Python, no pytest: `python -u tests/test_hk_git_load.py`. Cases run at the same time, each in its own process.
"""
import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

_s = importlib.util.spec_from_file_location("s54_cases", Path(__file__).resolve().parent / "test_s54_ledger_speed.py")
c = importlib.util.module_from_spec(_s)
_s.loader.exec_module(c)
h, Box, git, commit = c.h, c.Box, c.git, c.commit

BELOW, NORMAL = 0x4000, 0x20
CLASS = ("import ctypes;k=ctypes.windll.kernel32;k.GetPriorityClass.argtypes=[ctypes.c_void_p];"
         "print(k.GetPriorityClass(-1))")


# ---- .1 priority -------------------------------------------------------------------------------------------------

def test_a_test_file_and_its_children_run_below_normal():
    probe = ("import importlib.util,subprocess,sys\n" + CLASS + "\n"
             "s=importlib.util.spec_from_file_location('hv2',sys.argv[1]);m=importlib.util.module_from_spec(s)\n"
             "sys.modules['hv2']=m;s.loader.exec_module(m)\n" + CLASS + "\n"
             "sys.stdout.flush();subprocess.run([sys.executable,'-c',sys.argv[2]]);sys.exit(7)")
    r = subprocess.run([h.PY, "-c", probe, str(h.SRC / "tests" / "hv2.py"), CLASS], capture_output=True, text=True,
                       creationflags=subprocess.NORMAL_PRIORITY_CLASS)
    assert (r.returncode, r.stdout.split()) == (7, [str(NORMAL), str(BELOW), str(BELOW)]), (r.returncode, r.stdout,
                                                                                          r.stderr)


def test_the_run_goes_on_when_the_priority_cannot_be_set():
    class Broken:
        @property
        def kernel32(self):
            raise OSError("denied")
    real = h.ctypes.windll
    h.ctypes.windll = Broken()
    try:
        assert h._low_priority() is False
    finally:
        h.ctypes.windll = real


def test_a_local_run_and_its_child_are_below_normal_with_the_same_exit_code():
    d = h.fresh("gl_local")
    (d / "cfg.json").write_text(json.dumps({"user": "u", "addresses": ["127.0.0.1"], "identity": "k",
                                            "root": "D:\\none"}), encoding="utf-8")
    (d / "p.py").write_text("import subprocess,sys\n" + CLASS + "\nsys.stdout.flush()\n"
                            f"subprocess.run([sys.executable,'-c',{CLASS!r}])\nsys.exit(7)\n", encoding="utf-8")
    env = h.base_env({"TESTSTAND_CONFIG": str(d / "cfg.json"), "USERPROFILE": str(d), "HOME": str(d)})
    r = subprocess.run([h.PY, "-I", str(h.TOOLS / "teststand.py"), "run", str(d), "--local", "--", f"{h.PY} p.py"],
                       env=env, capture_output=True, text=True, creationflags=subprocess.NORMAL_PRIORITY_CLASS)
    assert r.returncode == 7 and r.stdout.split()[:2] == [str(BELOW)] * 2 and "exit=7" in r.stdout, (r.returncode,
                                                                                                    r.stdout, r.stderr)


# ---- .2 run_path, quoting, baseline ------------------------------------------------------------------------------

def stand_run(extra, root="D:\\stand"):
    """run_remote with every way out replaced. Returns (script lines, last argument of ssh) of one run."""
    mod = c.load_module(h.TOOLS / "teststand.py", "gl_teststand")
    pushed, started = [], []

    class Done:
        stdout = io.BytesIO(b"")

        def __init__(self, args, **kw):
            started.append(args)

        def wait(self):
            return 0
    mod.check_dest = lambda *a: None
    mod.push_tar = lambda cfg, addr, dest, files: pushed.extend(files)
    mod.ssh_base = lambda cfg, addr: ["ssh"]
    real = mod.subprocess.Popen
    mod.subprocess.Popen = Done
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            assert mod.run_remote({"root": root, **extra}, "a", "slot", ["echo body"], "D:\\v", False, 0, 30) == 0
    finally:
        mod.subprocess.Popen = real
    return pushed[0][1].decode("utf-8").split("\r\n"), started[0][-1]


def test_run_path_folders_go_on_path_before_the_environment_and_nothing_changes_without_the_key():
    plain, _ = stand_run({})
    empty, _ = stand_run({"run_path": []})
    with_, _ = stand_run({"run_path": ["D:\\stand\\git\\cmd", "D:\\with space\\x"]})
    added = ['set "PATH=D:\\stand\\git\\cmd;D:\\with space\\x;%PATH%"']  # in the order of the config
    keep = lambda lines: [x for x in lines if "TESTSTAND_RUN" not in x]
    assert keep(with_) != keep(plain)
    assert [x for x in keep(with_) if x not in added] == keep(plain) == keep(empty), (plain, with_)
    at = [with_.index(x) for x in added]
    assert at == sorted(at) and at[-1] < min(i for i, x in enumerate(with_) if "Scripts" in x), with_


def test_a_bad_run_path_is_refused_before_anything_is_sent():
    mod = c.load_module(h.TOOLS / "teststand.py", "gl_teststand_bad")
    bad = ["D:\\x", ["git\\cmd"], ["D:\\a;b"], ['D:\\a"b'], ["D:\\a%X%"], ["D:\\a&calc"], ["D:\\a\nb"], [5],
           ["\\\\host\\share"], None]
    sent = []
    mod.check_dest = lambda *a: None
    mod.push_tar = lambda *a: sent.append(a)
    for value in bad:
        try:
            with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                mod.run_remote({"root": "D:\\s", "run_path": value}, "a", "slot", [], "", False, 0, 30)
        except SystemExit as e:
            assert e.code not in (0, None), (value, e.code)
        else:
            raise AssertionError(f"accepted: {value!r}")
    assert not sent, sent


def test_a_bad_run_path_is_refused_before_the_project_is_copied():
    mod, did = c.load_module(h.TOOLS / "teststand.py", "gl_teststand_early"), []
    mod.load_config = lambda: {"root": "D:\\s", "run_path": ["D:\\a%X%"], "name": "n"}
    mod.resolve = lambda cfg: did.append("resolve") or "a"
    mod.sync = lambda *a: did.append("sync") or "slot"
    old, sys.argv = sys.argv, ["teststand.py", "run", str(h.fresh("gl_early")), "--plain", "--", "x"]
    try:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            mod.main()
    except SystemExit as e:
        assert e.code not in (0, None) and not did, (e.code, did)
    else:
        raise AssertionError("accepted")
    finally:
        sys.argv = old


def test_the_remote_command_is_quoted_only_when_its_path_needs_it():
    _, bare = stand_run({})
    _, spaced = stand_run({}, root="D:\\my stand")
    _, joined = stand_run({}, root="D:\\R&D")
    assert joined[0] == joined[-1] == '"', joined
    assert '"' not in bare and bare.startswith("D:\\stand\\_runs\\") and bare.endswith(".cmd"), bare
    assert spaced[0] == spaced[-1] == '"' and spaced[1:-1].startswith("D:\\my stand\\_runs\\"), spaced


def test_the_stored_baseline_equals_its_commit():
    if not (h.SRC / ".git").exists():
        raise h.Skip("no git history here")
    with tarfile.open(h.SRC / "tests" / "data" / f"ledger_{c.BASELINE}.tar.gz") as tar:
        members = [m for m in tar.getmembers() if m.isfile()]
        assert members
        for m in members:
            want = subprocess.run(["git", "show", f"{c.BASELINE}:{m.name}"], cwd=str(h.SRC), capture_output=True,
                                  check=True).stdout
            have = tar.extractfile(m).read()
            assert have.replace(b"\r\n", b"\n") == want.replace(b"\r\n", b"\n"), m.name


# ---- .3 one open git process -------------------------------------------------------------------------------------

def both(box, *args):
    """Run the command with single git calls and with the open process on the same ledger; they must agree."""
    saved = box.ledger_file.read_bytes()

    def state(r):
        data = json.loads(box.ledger_file.read_text(encoding="utf-8"),
                          object_hook=lambda d: {k: v for k, v in d.items() if k not in ("at", "recorded")})  # record times
        return r.rc, r.out, r.err, json.dumps(data, sort_keys=True)
    want = state(box.run(*args, env={"HARNESS_LEDGER_BULK": "off"}))
    box.ledger_file.write_bytes(saved)
    have = state(box.run(*args))
    assert have == want, ("differs from single git calls", args, want[:3], have[:3])
    box.ledger_file.write_bytes(saved)
    return have


def chain(repo, count, parent="HEAD"):
    """`count` commits on top of `parent`, without a work tree; ids, oldest first."""
    tree, ids, last = git(repo, "rev-parse", parent + "^{tree}"), [], git(repo, "rev-parse", parent)
    for n in range(count):
        last = git(repo, "commit-tree", "-p", last, "-m", f"n{n}", tree)
        ids.append(last)
    return ids


@contextlib.contextmanager
def running(box, name):
    """The ledger imported in this process as if main() were running."""
    mod = c.load_module(c.NEW, name)
    with c.inside(box):
        mod._COMMAND.append("test")
        try:
            yield mod
        finally:
            mod._reset_memo()
            mod._COMMAND.clear()


def test_histories_longer_than_the_walk_limit_and_merges_answer_like_git():
    b, first = c._linear("gl_long")
    long = chain(b.repo, 140)
    git(b.repo, "update-ref", "refs/heads/main", long[-1])
    side = chain(b.repo, 3, long[10])
    merge = git(b.repo, "commit-tree", "-p", long[-1], "-p", side[-1], "-m", "merge", long[-1] + "^{tree}")
    git(b.repo, "update-ref", "refs/heads/main", merge)
    stray = chain(b.repo, 1, long[5])[0]
    pairs = [(merge, long[-1]), (merge, side[-1]), (side[-1], long[20]), (long[63], first), (long[64], long[0]),
             (long[-1], first), (stray, merge)]
    for n, (tip, base) in enumerate(pairs):
        with running(b, f"gl_long_{n}") as mod:
            want = set(git(b.repo, "rev-list", f"{base}..{tip}").split())
            assert mod.outgoing_commits(tip, base) == want, ("outgoing", n)
            assert mod.is_ancestor(base, tip) is (h.git(b.repo, "merge-base", "--is-ancestor", base, tip).rc == 0), n
    for sha, ok in ((first, True), (side[0], True), (merge, True), (stray, False)):
        rc = both(b, "link-commit", "S1-T1", "--head", sha)[0]
        assert (rc == 0) is ok, (sha, rc)


def test_a_commit_that_does_not_exist_is_refused_like_single_calls_and_later_questions_still_work():
    b, c1 = c._linear("gl_none")
    for sha in ("0" * 40, "1234abcd" * 5, "deadbeef", "HEAD~9", "nosuchbranch"):
        assert both(b, "link-commit", "S1-T1", "--head", sha)[0] != 0, sha
    with running(b, "gl_none_mod") as mod:
        try:
            mod.resolve("nosuchbranch")
        except mod.GitError:
            pass
        else:
            raise AssertionError("resolved a name that does not exist")
        assert mod.resolve("main") == mod.head() == c1


def test_a_replace_ref_packed_or_loose_gives_gits_answer():
    for kind in ("loose", "packed", "packed-in-gap"):
        b, c1 = c._linear("gl_replace_" + kind)
        c2 = commit(b.repo, "b.py", "b = 1\n", "two")
        side, how = c._altered(b, c1, c2)
        data = b.data()
        data["sprints"][0]["tasks"][0]["commits"] = [c2]
        b.write(data)

        def on():
            how["replace"][0]()
            if kind != "loose":
                git(b.repo, "pack-refs", "--all")
                assert not any(p.is_file() for p in (b.repo / ".git" / "refs" / "replace").rglob("*"))
        args = ["link-commit", "S1-T1", "--head", side]
        if kind == "packed-in-gap":
            rc, out, err = c.in_the_gap(b, args, on)
            assert rc == 0, (kind, rc, out, err)
        else:
            on()
            assert both(b, *args)[0] == 0, kind


def test_a_linked_worktree_answers_for_its_own_head():
    b, c1 = c._linear("gl_worktree")
    other = b.parent / "wt"
    git(b.repo, "worktree", "add", "-q", "-b", "other", str(other))
    only = commit(other, "w.py", "w = 1\n", "in the worktree")
    there = Box.__new__(Box)
    there.__dict__.update(b.__dict__, repo=other)
    assert both(b, "link-commit", "S1-T1", "--head", only)[0] != 0
    assert both(there, "link-commit", "S1-T1", "--head", only)[0] == 0
    for box, want in ((b, c1), (there, only), (b, c1)):
        with running(box, "gl_wt_mod") as mod:
            assert mod.head() == want == mod.resolve("HEAD"), (box.repo, want)


def test_damaged_answers_of_the_open_process_leave_a_good_command_unchanged():
    b, c1 = c._linear("gl_good")
    commit(b.repo, "b.py", "b = 1\n", "two")
    commit(b.repo, "c.py", "c = 1\n", "three")
    saved = b.ledger_file.read_bytes()
    args = ["link-commit", "S1-T1", "--head", c1]
    want = b.run(*args, env={"HARNESS_LEDGER_BULK": "off"})
    assert want.rc == 0, want.all
    for mode in c.SESSION_DAMAGE:
        b.ledger_file.write_bytes(saved)
        log = b.parent / f"{mode}.log"
        log.write_text("")
        r = b.run(*args, env=c.fake_env(log, mangle=mode))
        assert "MANGLED" in log.read_text(), (mode, "nothing was damaged", log.read_text())
        assert (r.rc, r.out, r.err) == (want.rc, want.out, want.err), (mode, want.all, r.all)


SHORT = ("import importlib.util,sys\n"
         "s=importlib.util.spec_from_file_location('short_ledger',sys.argv[1]);m=importlib.util.module_from_spec(s)\n"
         "s.loader.exec_module(m);m._Session.SILENCE_S=1.0;sys.exit(m.main(sys.argv[2:]))")


def test_a_git_that_does_not_answer_is_ended_and_single_calls_decide():
    b, c1 = c._linear("gl_silent")
    c2 = commit(b.repo, "b.py", "b = 1\n", "two")
    stray = git(b.repo, "commit-tree", "-p", c1, "-m", "stray", c2 + "^{tree}")
    saved = b.ledger_file.read_bytes()
    for sha in (c1, stray):
        args = ["link-commit", "S1-T1", "--head", sha]
        b.ledger_file.write_bytes(saved)
        want = b.run(*args, env={"HARNESS_LEDGER_BULK": "off"})
        assert (want.rc == 0) is (sha == c1), want.all
        stored = b.task("S1-T1")["commits"]
        for mode in ("s-silent0", "s-silent1"):
            b.ledger_file.write_bytes(saved)
            log = b.parent / f"{mode}-{sha[:6]}.log"
            log.write_text("")
            began = c.time.time()
            r = h.run([h.PY, "-I", "-c", SHORT, str(c.NEW), *args], b.repo, b.env(c.fake_env(log, mangle=mode)))
            took = c.time.time() - began
            assert "MANGLED" in log.read_text(), (mode, "git answered everything", log.read_text())
            assert (r.rc, r.out, r.err) == (want.rc, want.out, want.err), (mode, want.all, r.all)
            assert b.task("S1-T1")["commits"] == stored and took < 25, (mode, took)


def other_format(name, *init):
    """A box whose repository was made with `git init <init>`; skipped when this git cannot make one."""
    parent = h.fresh(name)
    (parent / "proj").mkdir()
    r = h.git(parent / "proj", "init", "-q", "-b", "main", *init)
    if r.rc != 0:
        raise h.Skip(f"this git cannot init {init}: {r.err.strip()[:80]}")
    for key, value in (("user.name", "t"), ("user.email", "t@t"), ("core.autocrlf", "false")):
        git(parent / "proj", "config", key, value)
    commit(parent / "proj", "README.md", "hello\n", "init")
    b = Box(name, parent=parent)
    b.ok("sprint-add", "--id", "S1", "--title", "t")
    b.ok("task-add", "--title", "t")
    return b, commit(b.repo, "a.py", "a = 1\n", "one")


def test_a_sha256_repository_answers_like_single_calls_through_the_open_process():
    b, c1 = other_format("gl_sha256", "--object-format=sha256")
    c2 = commit(b.repo, "b.py", "b = 1\n", "two")
    assert len(c1) == 64
    stray = git(b.repo, "commit-tree", "-p", c1, "-m", "stray", c2 + "^{tree}")
    assert both(b, "link-commit", "S1-T1", "--head", stray)[0] != 0
    assert both(b, "link-commit", "S1-T1", "--head", "0" * 64)[0] != 0
    log = b.parent / "sha.log"
    log.write_text("")
    b.ok("link-commit", "S1-T1", "--head", c2, env=c.fake_env(log))
    text = log.read_text()
    assert "--batch-command" in text and "merge-base" not in text and "--batch-check" not in text, ("fell back", text)
    b.agents([b.entry(c2)])
    assert both(b, "verify", "S1-T1", "--result", "pass", "--evidence", "e", "--by", c.TESTER)[0] == 0


def test_a_reftable_repository_with_a_replace_ref_gives_gits_answer():
    b, c1 = other_format("gl_reftable", "--ref-format=reftable")
    c2 = commit(b.repo, "b.py", "b = 1\n", "two")
    side = git(b.repo, "commit-tree", "-p", c1 + "^", "-m", "side", c2 + "^{tree}")
    git(b.repo, "branch", "side", side)
    fake = git(b.repo, "commit-tree", "-p", c1, "-p", side, "-m", "replacement", c2 + "^{tree}")
    assert both(b, "link-commit", "S1-T1", "--head", side)[0] != 0
    git(b.repo, "replace", c2, fake)
    assert both(b, "link-commit", "S1-T1", "--head", side)[0] == 0
    git(b.repo, "replace", "-d", c2)
    assert both(b, "link-commit", "S1-T1", "--head", side)[0] != 0


def starts(box, *args, off=False):
    """git processes one command starts."""
    log = box.parent / "starts.log"
    log.write_text("")
    env = c.fake_env(log)
    if off:
        env["HARNESS_LEDGER_BULK"] = "off"
    box.ok(*args, env=env)
    return len(log.read_text().splitlines())


def test_verify_link_commit_and_approve_start_few_git_processes():
    b = Box("gl_starts")
    b.origin()
    git(b.repo, "checkout", "-q", "-b", "feat")
    b.ok("sprint-add", "--id", "S1", "--title", "t", "--branch", "feat")
    b.ok("task-add", "--title", "t")
    c1 = commit(b.repo, "a.py", "a = 1\n", "one")
    got = {}

    def measure(name, *args):
        saved = b.ledger_file.read_bytes()
        off = starts(b, *args, off=True)
        b.ledger_file.write_bytes(saved)
        got[name] = (starts(b, *args), off)
    measure("link-commit", "link-commit", "S1-T1", "--head", c1)
    b.agents([b.entry(c1)])
    measure("verify", "verify", "S1-T1", "--result", "pass", "--evidence", "e", "--by", c.TESTER)
    b.agents([b.entry(c1, c.REVIEWER)])
    b.ok("review", "S1-T1", "--result", "accepted", "--by", c.REVIEWER)
    b.agents([b.entry(c1, c.TESTER, c.time.time() + 5)])
    b.ok("sprint-regression", "S1", "--by", c.TESTER, "--covered-tasks", "S1-T1", "--evidence", "e")
    b.pm_rows(c.rid(1), c1, "COMMIT S1-T1")
    b.ok("review-commit", "S1-T1", "--head", c1, "--request-id", c.rid(1))
    scope = b.ok("delivery-scope", "--target", "main").out.strip()
    b.pm_rows(c.rid(3), c1, "SPRINT S1", scope)
    measure("approve", "approve", "--sprint", "S1", "--target", "main", "--request-id", c.rid(3))
    print("git starts (open process, single calls):", got)
    limits = {"verify": 4, "link-commit": 5, "approve": 14}  # approve asks everything afresh by design
    assert all(got[k][0] <= v for k, v in limits.items()), (got, limits)
    log = b.parent / "delivery.log"
    where = ("check-approval", "--remote", "origin", "--url", "../origin.git")
    for args, inp in ((("approve", "--sprint", "S1", "--target", "main", "--request-id", c.rid(3)), None),
                      (("review-commit", "S1-T1", "--head", c1, "--request-id", c.rid(1)), None),
                      (("delivery-scope", "--target", "main"), None),
                      (where, f"refs/heads/feat {c1} refs/heads/feat {'0' * 40}\n")):
        log.write_text("")
        b.ok(*args, inp=inp, env=c.fake_env(log))
        assert log.read_text() and "--batch-command" not in log.read_text(), (args[0], "used the open process")
    for args, rc in ((("record-supersession", "S1-T1", "--old", c1, "--replacement", c1, "--target", "main",
                       "--request-id", c.rid(9)), 1), (("sprint-close", "S1"), 0)):
        log.write_text("")
        r = b.run(*args, env=c.fake_env(log))
        assert (r.rc != 0) is (rc != 0) and "Traceback" not in r.err, (args[0], r.all)
        assert "--batch-command" not in log.read_text(), (args[0], "used the open process")


@contextlib.contextmanager
def recorded():
    """Every process this process starts."""
    real, made = subprocess.Popen, []

    class Spy(real):
        def __init__(self, args, *a, **kw):
            super().__init__(args, *a, **kw)
            made.append((list(args), self))
    subprocess.Popen = Spy
    try:
        yield made
    finally:
        subprocess.Popen = real


def test_no_git_process_is_left_after_a_command_also_after_a_refused_one():
    b, c1 = c._linear("gl_left")
    mod = c.load_module(c.NEW, "gl_left_mod")
    commands = [(["link-commit", "S1-T1", "--head", c1], True),
                (["link-commit", "S1-T1", "--head", "0" * 40], False),
                (["verify", "S1-T1", "--result", "pass", "--evidence", "e", "--by", c.TESTER], False),
                (["status"], True)]
    used = 0
    with c.inside(b):
        for args, ok in commands:
            with recorded() as made, contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(io.StringIO()):
                try:
                    rc = mod.main(args)
                except SystemExit as e:
                    rc = e.code
            assert (rc == 0) is ok, (args, rc)
            alive = [a for a, p in made if p.poll() is None]
            assert not alive, (args, alive)
            used += sum("--batch-command" in a for a, _ in made)
    assert used >= 2, ("the open process was never used, this case cannot fail", used)


def test_a_program_that_imports_the_ledger_opens_no_git_process_that_stays():
    b, c1 = c._linear("gl_import")
    c2 = commit(b.repo, "b.py", "b = 1\n", "two")
    mod = c.load_module(c.NEW, "gl_import_mod")
    with c.inside(b), recorded() as made:
        assert mod.is_ancestor(c1, c2) is True and mod.is_ancestor(c2, c1) is False
        assert mod.head() == c2 == mod.resolve("main")
    assert made and not [a for a, _ in made if "--batch-command" in a], made
    assert not [a for a, p in made if p.poll() is None], made


if __name__ == "__main__":
    sys.exit(h.run_all({k: v for k, v in globals().items()
                        if k.startswith("test_") and (not sys.argv[1:] or sys.argv[1] in k)}, workers=8))
