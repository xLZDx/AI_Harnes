"""S50: reviewer fixes to route.py, ledger.py delivery-scope, rules_gate.py, _agentio.run_git and _pm_approval.py.

Written from the six acceptance contracts. All repositories, PM Bridge roots and hook state are temporary.
S50_SRC, when set, points at another copy of the sources (used to show that a test fails on the HEAD version).
Run: python -I tests/test_s50_reviewer_fixes.py [test_name ...]"""
import contextlib
import errno
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


hkd = _load("s50_hkd", HERE / "test_hkd02_delivery_refusals.py")
h = hkd.h
if os.environ.get("S50_SRC"):
    h.SRC = Path(os.environ["S50_SRC"])
    h.TOOLS = h.SRC / "tools"
HOOKS = h.SRC / "harness" / "hooks"
for key in ("HARNESS_LEDGER", "HARNESS_SKIP_APPROVAL", "HARNESS_PM_BRIDGE_ROOT", "HARNESS_PM_BRIDGE_MESSAGES"):
    os.environ.pop(key, None)
sys.path.insert(0, str(HOOKS))
agentio = _load("_agentio", HOOKS / "_agentio.py")
pm_approval = _load("_pm_approval", HOOKS / "_pm_approval.py")
rules_gate = _load("s50_rules_gate", HOOKS / "rules_gate.py")

GIT_REASON = "git could not be run or timed out"
STALE = "sprint S1 has task(s) without a passing verify: S1-T1"
LESSONS = "core/LESSONS_LOG.md"
COPY = "reports/P_PROGRAM_STATUS_LIVE.ru.html.docs/core/LESSONS_LOG.md.html"
OUTSIDE = ("reports/x.py", "reports/sub/x.html", "src/reports/x.html.docs/y.html")


@contextlib.contextmanager
def chdir(path):
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


@contextlib.contextmanager
def patched(obj, name, value):
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


@contextlib.contextmanager
def env(**values):
    old = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def commit_files(repo, files, msg="change"):
    for rel in files:
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"<p>{uuid.uuid4()}</p>\n", encoding="utf-8", newline="\n")
        assert h.git(repo, "add", "-f", rel).rc == 0
    r = h.git(repo, "commit", "-q", "-m", msg)
    assert r.rc == 0, r.all
    return h.head(repo)


# ---- 1. generated report copies are docs-only -------------------------------

def _classify(files):
    """(docs-only answer, pending tasks) for one commit of `files` made after the task's verified commit."""
    repo = h.mk_repo("s50_route")
    verified = commit_files(repo, ["a.py"])
    later = commit_files(repo, files)
    task = {"id": "T1", "commits": [verified, later], "verify": {"result": "pass", "task_commit": verified}}
    with chdir(repo):
        sys.modules.pop("route", None)
        sys.modules.pop("ledger", None)
        sys.path.insert(0, str(h.TOOLS))
        led = _load("ledger", h.TOOLS / "ledger.py")
        try:
            return led._docs_or_tests_only(later), led.unverified_tasks({"tasks": [task]})
        finally:
            sys.path.remove(str(h.TOOLS))


def test_c1_lessons_log_and_its_report_copy_keep_verify_fresh():
    assert _classify([LESSONS, COPY]) == (True, [])


def test_c1_files_outside_the_report_pattern_are_product_code():
    for rel in OUTSIDE:
        got = _classify([LESSONS, rel])
        assert got == (False, ["T1"]), (rel, got)


def _approve_after(files):
    d = hkd.Delivery("s50c1")
    d.evidence()
    for rel in files:
        (d.repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (d.repo / rel).write_text("entry\n", encoding="utf-8", newline="\n")
        assert h.git(d.repo, "add", "-f", rel).rc == 0
    assert h.git(d.repo, "commit", "-q", "-m", "log", "-m", "Task: S1-T1").rc == 0
    hkd.ok(d.ledger("commit-hook"))
    sha = h.head(d.repo)
    assert sha in d.data()["sprints"][0]["tasks"][0]["commits"], d.data()["sprints"][0]["tasks"][0]
    hkd.ok(d.ledger("review-commit", "S1-T1", "--head", sha, "--request-id", d.reply("COMMIT S1-T1", sha)))
    data = d.data()
    data["sprints"][0]["regression"]["head"] = sha  # the earlier task verify is left as recorded
    d.write(data)
    return d, d.approve()


def test_c1_sprint_approval_accepts_the_verify_after_a_log_and_report_commit():
    d, result = _approve_after([LESSONS, COPY])
    hkd.ok(result)
    assert d.data()["approval"]["head"] == h.head(d.repo)


def test_c1_sprint_approval_refuses_the_verify_after_a_report_folder_script():
    d, result = _approve_after([LESSONS, "reports/x.py"])
    hkd.refused(result, STALE)
    d.assert_not_approved()


# ---- 2. delivery-scope and the sprint request ------------------------------

class Release:
    """A sprint ahead of origin/main, with a temporary PM Bridge root that both verifiers read."""

    def __init__(self):
        self.d = d = hkd.Delivery("s50rel")
        self.url = Path(d.bare).resolve().as_uri()
        hkd.ok(h.git(d.repo, "remote", "set-url", "origin", self.url))
        self.pm_root = h.fresh("s50_pmroot")
        (self.pm_root / "config").mkdir()
        (self.pm_root / "state").mkdir()
        (self.pm_root / "config" / "projects.json").write_text(json.dumps(
            {"projects": [{"projectId": d.repo.name, "repoRoots": [str(d.repo)]}]}), encoding="utf-8")
        d.pm = self.pm_root / "state" / "messages.jsonl"
        d.pm.write_text("", encoding="utf-8")
        d.env = {"HARNESS_PM_BRIDGE_MESSAGES": str(d.pm)}
        d.evidence()
        # evidence() writes the verify record directly; `ledger verify --result pass` also moves the task state
        data = d.data()
        data["sprints"][0]["tasks"][0]["state"] = "verified"
        d.write(data)
        self.sha = h.head(d.repo)
        self.tip = h.git(d.repo, "ls-remote", self.url, "refs/heads/main").out.split()[0]
        assert self.tip != self.sha
        self.printed = hkd.ok(d.ledger("delivery-scope", "--target", "main")).out.splitlines()
        self.rid = str(uuid.uuid4())

    def approve(self, base_target=True):
        """The request is what SKILL.md step 2 lists: scope line, the printed marker unchanged, BASE and TARGET
        with the sha from that marker, HEAD. base_target=False leaves the BASE and TARGET lines out."""
        d = self.d
        base = self.printed[0].split()[2]
        extra = [f"BASE: {base}", f"TARGET: {base}"] if base_target else []
        text = "\n".join(["HARNESS_REVIEW_SCOPE: SPRINT S1", *self.printed, *extra, f"HEAD: {self.sha}"])
        rows = [
            {"direction": "outbound", "reviewRequestId": self.rid, "project": d.repo.name, "text": text},
            {"direction": "inbound", "reviewRequestId": self.rid, "project": d.repo.name, "correlated": True,
             "replyId": "r-sprint", "text": f"VERDICT: APPROVE\nHEAD: {self.sha}\n"},
        ]
        with open(d.pm, "a", encoding="utf-8") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))
        return d.ledger("approve", "--sprint", "S1", "--target", "main", "--request-id", self.rid)

    def push_command(self):
        return (f"git push --no-follow-tags --recurse-submodules=no {self.url} "
                f"{self.sha}:refs/heads/sprint/s1")

    def decide(self):
        with env(HARNESS_PM_BRIDGE_ROOT=str(self.pm_root)):
            return rules_gate.decide({"tool_name": "Bash", "cwd": str(self.d.repo),
                                      "tool_input": {"command": self.push_command()}})


def test_c2_delivery_scope_prints_exactly_one_marker_line_at_the_main_tip():
    r = Release()
    assert len(r.tip) == 40
    assert len(r.printed) == 1, r.printed
    fields = r.printed[0].split()
    assert fields[:3] == ["HARNESS_DELIVERY_BASE:", "main", r.tip] and len(fields) == 4, r.printed


def test_c2_request_from_the_skill_is_accepted_by_approve_and_the_push_verifier():
    r = Release()
    hkd.ok(r.approve())
    assert r.d.data()["approval"]["head"] == r.sha
    with env(HARNESS_PM_BRIDGE_ROOT=str(r.pm_root)):
        reply, why, lines = pm_approval.find_pm_approve(r.rid, r.sha, r.d.repo.name, r.d.repo, sprint_id="S1")
    assert (reply, why) == ("r-sprint", ""), (reply, why)
    assert lines == {"base": r.tip, "target": r.tip}
    assert r.decide() is None, r.decide()


def test_c2_request_without_base_and_target_is_refused_by_the_push_verifier():
    r = Release()
    hkd.ok(r.approve(base_target=False))  # recorded, so the refusal below comes from the push verifier
    assert r.d.data()["approval"]["head"] == r.sha
    with env(HARNESS_PM_BRIDGE_ROOT=str(r.pm_root)):
        reply, why, lines = pm_approval.find_pm_approve(r.rid, r.sha, r.d.repo.name, r.d.repo, sprint_id="S1")
    assert reply is None and "`BASE:`" in why and "`TARGET:`" in why and lines == {}, (reply, why, lines)
    reason = r.decide()
    assert reason and "`BASE:`" in reason and "`TARGET:`" in reason, reason


# ---- 3. git timeout / cannot start -----------------------------------------

def _payload(cwd, command):
    return {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}}


PUSH = "git push origin HEAD:refs/heads/x"
PR = "gh pr create --title t --body b"


def _lookup_fails(code, only=None):
    real = agentio.run_git

    def fake(args, cwd=None, timeout=None):
        if only is None or args[:len(only)] == only:
            return subprocess.CompletedProcess(["git", *args], code, "", "simulated")
        return real(args, cwd=cwd, timeout=timeout)
    return patched(agentio, "run_git", fake)


def _harness_repo():
    repo = h.mk_repo("s50_harness")
    (repo / ".harness").mkdir()
    (repo / ".harness" / "ledger.json").write_text('{"sprints": []}', encoding="utf-8")
    return repo


def test_c3_git_timeout_or_missing_git_during_lookup_denies_push_and_pr():
    for repo in (_harness_repo(), h.mk_repo("s50_plain")):
        for code in (124, 127):
            for command in (PUSH, PR):
                with _lookup_fails(code):
                    reason = rules_gate.decide(_payload(repo, command))
                assert reason and GIT_REASON in reason, (repo.name, code, command, reason)


def test_c3_failure_of_only_the_hookspath_lookup_denies():
    repo = h.mk_repo("s50_plain")
    for code in (124, 127):
        with _lookup_fails(code, ["config", "--get", "core.hooksPath"]):
            reason = rules_gate.decide(_payload(repo, PR))
        assert reason and GIT_REASON in reason, (code, reason)


def test_c3_real_timeout_denies():
    repo = h.mk_repo("s50_plain")
    with patched(agentio, "GIT_TIMEOUT_S", 0.000001):
        reason = rules_gate.decide(_payload(repo, PR))
    assert reason and GIT_REASON in reason, reason


def test_c3_git_that_cannot_start_denies_in_the_real_hook_process():
    repo = h.mk_repo("s50_plain")
    environ = h.base_env()
    environ = {k: v for k, v in environ.items() if k.upper() != "PATH"}
    environ["PATH"] = str(h.fresh("s50_nopath"))
    p = subprocess.run([sys.executable, "-I", str(HOOKS / "rules_gate.py")], input=json.dumps(_payload(repo, PR)),
                       capture_output=True, text=True, encoding="utf-8", env=environ)
    assert p.returncode == 0 and GIT_REASON in p.stdout and '"deny"' in p.stdout, (p.returncode, p.stdout, p.stderr)


def test_c3_twin_non_repository_and_repository_without_harness_are_allowed():
    for folder in (h.fresh("s50_nonrepo"), h.mk_repo("s50_plain")):
        for command in (PUSH, PR):
            reason = rules_gate.decide(_payload(folder, command))
            assert reason is None, (folder.name, command, reason)


# ---- 4. shared time budget ---------------------------------------------------

BUDGET, DELAY, MARGIN = 1.5, 0.6, 1.0


def test_c4_slow_git_calls_share_one_budget_and_the_next_decision_starts_fresh():
    r = Release()
    hkd.ok(r.approve())
    real, answers = agentio.run_git, {}

    def record(args, cwd=None, timeout=None):
        answers[tuple(args)] = result = real(args, cwd=cwd, timeout=timeout)
        return result

    with patched(agentio, "run_git", record):
        assert r.decide() is None  # control: the same push is allowed when git is fast
    calls = []

    def slow(args, cwd=None, timeout=None):
        limit = timeout or agentio.GIT_TIMEOUT_S
        calls.append(limit)
        time.sleep(min(DELAY, limit))
        if DELAY >= limit:
            return subprocess.CompletedProcess(["git", *args], 124, "", "git timed out")
        return answers[tuple(args)]

    assert len(answers) * DELAY > BUDGET + MARGIN, "too few git calls for the budget to matter"
    with patched(rules_gate, "PUSH_BUDGET_S", BUDGET), patched(agentio, "run_git", slow):
        for attempt in (1, 2):
            calls.clear()
            start = time.monotonic()
            reason = r.decide()
            took = time.monotonic() - start
            assert reason and "is denied" in reason, (attempt, reason)
            assert took <= BUDGET + MARGIN, (attempt, took, calls)
            assert BUDGET - 0.3 <= calls[0] <= BUDGET, (attempt, "not a fresh budget", calls)
            assert all(b < a for a, b in zip(calls, calls[1:])), (attempt, calls)
    assert r.decide() is None, "a used-up budget leaked into the next decision"


# ---- 5. run_git --------------------------------------------------------------

def _emit(out=b"", err=b"", rc=0):
    """git arguments that make git itself run a child writing these exact bytes."""
    folder = h.fresh("s50_emit")
    (folder / "o").write_bytes(out)
    (folder / "e").write_bytes(err)
    (folder / "s.py").write_text(
        "import sys, pathlib\nd = pathlib.Path(__file__).parent\n"
        "sys.stdout.buffer.write((d / 'o').read_bytes())\nsys.stderr.buffer.write((d / 'e').read_bytes())\n"
        f"sys.exit({rc})\n", encoding="utf-8")
    script = f'!"{Path(sys.executable).as_posix()}" -I "{(folder / "s.py").as_posix()}"'
    return ["-c", "alias.s50=" + script, "s50"]


def _text_mode(data):
    """What a text-mode capture (the previous implementation's contract) makes of these bytes."""
    return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="replace", newline=None).read()


def _run(out=b"", err=b"", rc=0):
    r = agentio.run_git(_emit(out, err, rc), timeout=90)
    assert r.returncode == rc, (r.returncode, r.stderr[:300])
    return r


def test_c5_stdout_stderr_return_code_utf8_and_crlf():
    out = "первая\r\nвторая ✓\n".encode("utf-8") + b"bad \xff byte\r\n"
    r = _run(out, "ошибка\r\nline\n".encode("utf-8"), rc=3)
    assert r.stdout == "первая\nвторая ✓\nbad \ufffd byte\n", repr(r.stdout)
    assert r.stderr == "ошибка\nline\n", repr(r.stderr)


def test_c5_lone_carriage_return_is_read_as_before():
    data = b"10%\r50%\r100%\ndone\r\n"
    r = _run(data, data)
    assert (r.stdout, r.stderr) == (_text_mode(data), _text_mode(data)), (r.stdout, r.stderr)


def test_c5_output_over_one_megabyte_is_complete():
    out = b"".join(b"%07d\n" % i for i in range(200000))
    r = _run(out, out)
    assert len(out) == 1_600_000
    assert r.stdout == out.decode() and r.stderr == out.decode(), (len(r.stdout), len(r.stderr))


def test_c5_timeout_is_124_and_cannot_start_is_127():
    folder = h.fresh("s50_cannot")
    r = agentio.run_git(["version"], cwd=folder / "missing")
    assert (r.returncode, r.stdout) == (127, "") and r.stderr, r
    r = agentio.run_git(["version"], timeout=0.000001)
    assert (r.returncode, r.stdout) == (124, "") and "timed out" in r.stderr, r


def test_c5_timeout_returns_promptly_while_a_grandchild_holds_the_output():
    folder = h.fresh("s50_grand")
    marker, stop = folder / "started", folder / "stop"
    (folder / "w.py").write_text(  # waits up to 40 s, or until the stop file appears; says when it leaves
        "import sys, time, pathlib\n"
        "d = pathlib.Path(__file__).parent\nend = time.monotonic() + 40\n"
        "while time.monotonic() < end and not (d / 'stop').exists():\n    time.sleep(0.1)\n"
        "(d / ('left-' + sys.argv[1])).write_text('1')\n", encoding="utf-8")
    (folder / "s.py").write_text(
        "import subprocess, sys, pathlib, runpy\n"
        "w = str(pathlib.Path(__file__).parent / 'w.py')\n"
        "subprocess.Popen([sys.executable, '-I', w, 'grandchild'])\n"
        f"pathlib.Path({str(marker)!r}).write_text('1')\n"
        "sys.argv = [w, 'child']\nrunpy.run_path(w)\n", encoding="utf-8")
    script = f'!"{Path(sys.executable).as_posix()}" -I "{(folder / "s.py").as_posix()}"'
    try:
        start = time.monotonic()
        r = agentio.run_git(["-c", "alias.s50=" + script, "s50"], timeout=10)
        took = time.monotonic() - start
        assert marker.exists(), "the grandchild was not started within the timeout: the case was not exercised"
        assert r.returncode == 124, r
        assert took < 25, took
        assert not list(folder.glob("left-*")), "the processes did not outlive the call: nothing held the output"
    finally:
        stop.write_text("1")
        left = [folder / "left-child", folder / "left-grandchild"]
        until = time.monotonic() + 15
        while marker.exists() and time.monotonic() < until and not all(f.exists() for f in left):
            time.sleep(0.1)
    assert all(f.exists() for f in left), "a fixture process is still running"


# ---- 6. relative PM Bridge root ----------------------------------------------

def test_c6_relative_pm_bridge_root_is_refused():
    base, repo = h.fresh("s50_rel"), h.fresh("s50_rel_repo")
    root = base / "pmrel"
    (root / "config").mkdir(parents=True)
    (root / "state").mkdir()
    (root / "config" / "projects.json").write_text(json.dumps(
        {"projects": [{"projectId": "p", "repoRoots": [str(repo)]}]}), encoding="utf-8")
    rid, sha = str(uuid.uuid4()), "a" * 40
    rows = [{"direction": "outbound", "reviewRequestId": rid, "project": "p", "text": f"HEAD: {sha}"},
            {"direction": "inbound", "reviewRequestId": rid, "project": "p", "correlated": True, "replyId": "r1",
             "text": f"APPROVE\nHEAD: {sha}"}]
    (root / "state" / "messages.jsonl").write_text("".join(json.dumps(x) + "\n" for x in rows), encoding="utf-8")
    with chdir(base):
        with env(HARNESS_PM_BRIDGE_ROOT=str(root)):
            control = pm_approval.find_pm_approve(rid, sha, "p", repo)
        assert control[:2] == ("r1", ""), control
        for relative in ("pmrel", os.path.join(".", "pmrel")):
            with env(HARNESS_PM_BRIDGE_ROOT=relative):
                reply, why, lines = pm_approval.find_pm_approve(rid, sha, "p", repo)
            assert reply is None and "not an absolute path" in why and lines == {}, (relative, reply, why)


# ---- F01/F02/F05: review of 4661737 ------------------------------------------

COMMON_DIR = ["rev-parse", "--path-format=absolute", "--git-common-dir"]


def _assert_git_denied(folder, label):
    for command in (PUSH, PR):
        reason = rules_gate.decide(_payload(folder, command))
        assert reason and "is denied" in reason and GIT_REASON in reason, (label, command, reason)


def test_f01a_common_dir_failure_after_a_good_toplevel_denies_push_and_pr():
    for repo in (_harness_repo(), h.mk_repo("s50_plain")):
        with _lookup_fails(128, COMMON_DIR):
            _assert_git_denied(repo, repo.name)


def test_f01b_unreadable_repository_is_denied_not_taken_for_no_repository():
    damaged = _harness_repo()
    (damaged / ".git" / "HEAD").write_text("damaged\n", encoding="utf-8")
    pointer = h.fresh("s50_pointer")
    (pointer / ".git").write_text(f"gitdir: {(pointer / 'gone').as_posix()}\n", encoding="utf-8")
    for root in (damaged, pointer):
        below = root / "sub" / "dir"
        below.mkdir(parents=True)
        for folder in (root, below):
            got = agentio.run_git(["rev-parse", "--show-toplevel"], cwd=folder)
            assert got.returncode == 128, ("fixture: git still reads it", folder, got)
            _assert_git_denied(folder, str(folder))


def test_f01c_failed_hookspath_read_denies_and_an_absent_setting_is_allowed():
    repo = h.mk_repo("s50_plain")
    absent = agentio.run_git(["config", "--get", "core.hooksPath"], cwd=repo)
    assert absent.returncode == 1, absent
    for command in (PUSH, PR):
        assert rules_gate.decide(_payload(repo, command)) is None, command
    for code in (2, 3, 128):
        with _lookup_fails(code, ["config", "--get", "core.hooksPath"]):
            _assert_git_denied(repo, code)


def _two_remotes():
    r = Release()
    other = h.fresh("s50_other").as_uri()
    hkd.ok(h.git(r.d.repo, "remote", "add", "other", other))
    hkd.ok(r.approve())
    return r


def test_f02_an_unreadable_push_url_of_any_remote_denies_although_another_matches():
    r = _two_remotes()
    assert r.decide() is None, r.decide()  # control: two readable remotes, exactly one has the URL
    for code in (2, 128):
        with _lookup_fails(code, ["remote", "get-url", "--push", "--all", "other"]):
            reason = r.decide()
        assert reason and "is denied" in reason and "cannot be read" in reason, (code, reason)


def _late_last_answer(decide):
    """`decide` is allowed in time, is denied when only its last git answer comes after the budget, then allowed again."""
    real, answers = agentio.run_git, []

    def record(args, cwd=None, timeout=None):
        answers.append((list(args), real(args, cwd=cwd, timeout=timeout)))
        return answers[-1][1]

    with patched(agentio, "run_git", record):
        assert decide() is None  # control: allowed when in time
    budget, served = 5.0, []

    def replay(late):
        def fake(args, cwd=None, timeout=None):
            expected, result = answers[len(served)]
            assert list(args) == expected, (args, expected)
            served.append(time.monotonic())
            if late and len(served) == len(answers):
                time.sleep(max(0.0, served[0] + budget + 0.5 - time.monotonic()))
            return result
        return fake

    with patched(rules_gate, "PUSH_BUDGET_S", budget):
        with patched(agentio, "run_git", replay(late=False)):
            assert decide() is None  # the replayed answers alone are allowed
        served.clear()
        with patched(agentio, "run_git", replay(late=True)):
            reason = decide()
        assert len(served) == len(answers), ("a call was cut off, not merely late", len(served), len(answers))
        assert reason and "is denied" in reason, reason
        assert decide() is None, "the late decision leaked into the next one"


def test_f05_a_last_answer_after_the_deadline_denies_and_the_next_decision_is_normal():
    r = Release()
    hkd.ok(r.approve())
    _late_last_answer(r.decide)


# ---- F01-R1: "no repository" needs a confirmed absence of .git ---------------

@contextlib.contextmanager
def _inspect_raises(target, error):
    """Every way of reading `target` without following a link raises `error`, as the operating system would."""
    wanted, hits = os.path.normcase(str(target)), []

    def wrap(real, only_nofollow=False):
        def fake(path, *args, **kwargs):
            nofollow = not only_nofollow or kwargs.get("follow_symlinks") is False
            if nofollow and not isinstance(path, int) and os.path.normcase(os.fsdecode(path)) == wanted:
                hits.append(1)
                raise error
            return real(path, *args, **kwargs)
        return fake

    with patched(os, "lstat", wrap(os.lstat)), patched(os, "stat", wrap(os.stat, only_nofollow=True)), \
            patched(Path, "lstat", wrap(Path.lstat)):
        yield hits


def _folder_without_git():
    folder = (h.fresh("s50_nogit") / "sub").resolve()
    folder.mkdir()
    return folder


def _lookups_fail():
    return _lookup_fails(128, ["rev-parse"])


def _assert_uninspectable_denies(folder, target, error):
    with _lookups_fail(), _inspect_raises(target, error) as hits:
        _assert_git_denied(folder, repr(error))
    assert hits, "the simulated error was never raised"


def test_f01r1_permission_error_on_dot_git_in_the_folder_denies():
    folder = _folder_without_git()
    _assert_uninspectable_denies(folder, folder / ".git", PermissionError(errno.EACCES, "simulated"))


def test_f01r1_os_error_on_dot_git_of_an_ancestor_denies():
    folder = _folder_without_git()
    for ancestor in (folder.parent, folder.parent.parent):
        _assert_uninspectable_denies(folder, ancestor / ".git", OSError(errno.EIO, "simulated"))


def test_f01r1_dangling_dot_git_link_denies():
    folder = _folder_without_git()
    link, gone = folder / ".git", folder.parent / "gone"
    try:
        os.symlink(gone, link, target_is_directory=True)
        print("  dangling link: symbolic link")
    except OSError as error:  # no symlink privilege: a junction to a removed folder dangles the same way
        import _winapi
        gone.mkdir()
        _winapi.CreateJunction(str(gone), str(link))
        gone.rmdir()
        print(f"  dangling link: junction (symbolic link refused: {error})")
    try:
        assert link.lstat() and not link.exists(), "fixture: the link is not dangling"
        for where in (folder, folder / "below"):
            where.mkdir(exist_ok=True)
            with _lookups_fail():
                _assert_git_denied(where, str(where))
    finally:
        os.rmdir(link) if os.path.isjunction(link) else os.unlink(link)


def test_f01r1_control_confirmed_absence_of_dot_git_is_allowed():
    folder = _folder_without_git()
    assert not [f for f in (folder, *folder.parents) if os.path.lexists(f / ".git")], "fixture: .git above the box"
    with _lookups_fail():
        for command in (PUSH, PR):
            reason = rules_gate.decide(_payload(folder, command))
            assert reason is None, (command, reason)


def test_f01r1_git_dir_set_and_failed_lookups_deny():
    folder = _folder_without_git()
    with env(GIT_DIR=str(folder / "elsewhere")), _lookups_fail():
        _assert_git_denied(folder, "GIT_DIR")


def test_f01r1_a_successful_lookup_that_prints_nothing_denies():
    repo, real = _harness_repo(), agentio.run_git
    for silent in (["rev-parse", "--show-toplevel"], COMMON_DIR, ["rev-parse"]):
        def fake(args, cwd=None, timeout=None):
            if args[:len(silent)] == silent:
                return subprocess.CompletedProcess(["git", *args], 0, "", "")
            return real(args, cwd=cwd, timeout=timeout)
        with patched(agentio, "run_git", fake):
            _assert_git_denied(repo, silent)


def test_f05_a_last_answer_after_the_deadline_denies_pr_create():
    r = Release()
    hkd.ok(r.approve())

    def decide():
        with env(HARNESS_PM_BRIDGE_ROOT=str(r.pm_root)):
            return rules_gate.decide(_payload(r.d.repo, PR))

    _late_last_answer(decide)


# ---- F01-R1: a discovery file check that hides an access error must not allow -

@contextlib.contextmanager
def _raises_at(obj, name, target, error):
    """obj.name (os.stat or io.open) raises `error` for exactly `target`; yields the list of raised hits."""
    wanted, hits, real = os.path.normcase(str(target)), [], getattr(obj, name)

    def fake(path, *args, **kwargs):
        if not isinstance(path, int) and os.path.normcase(os.fsdecode(path)) == wanted:
            hits.append(1)
            raise error
        return real(path, *args, **kwargs)

    with patched(obj, name, fake):
        yield hits


def _plain_repo(tools_ledger=None):
    repo = h.mk_repo("s50_disc").resolve()
    if tools_ledger:
        (repo / "tools").mkdir()
        (repo / "tools" / "ledger.py").write_text(tools_ledger, encoding="utf-8")
    return repo


MARKER = '"""The single source of sprint and task state."""\n'


def test_f01r1_an_uninspectable_or_unreadable_discovery_path_denies_push_and_pr():
    plain, marked = _plain_repo(), _plain_repo(MARKER)
    cases = [(os, "stat", plain, rel) for rel in ("", ".harness-tools/ledger.py", ".harness", "tools/ledger.py")]
    cases.append((io, "open", marked, "tools/ledger.py"))  # inspectable, but its text cannot be read
    errors = (PermissionError(errno.EACCES, "simulated"), OSError(errno.EIO, "simulated"))
    failed = []
    for obj, name, repo, rel in cases:
        for error in errors:
            for command in (PUSH, PR):
                with _raises_at(obj, name, repo / rel, error) as hits:
                    reason = rules_gate.decide(_payload(repo, command))
                if not (hits and reason and "is denied" in reason and GIT_REASON in reason):
                    failed.append((name, rel or "<folder>", type(error).__name__, command[:6], len(hits), reason and reason[-90:]))
    assert not failed, "\n".join(map(str, failed))


def test_f01r1_control_confirmed_absence_and_unrelated_tools_ledger_stay_allowed():
    plain, other, marked = _plain_repo(), _plain_repo("print('unrelated')\n"), _plain_repo(MARKER)
    gone = h.fresh("s50_disc_gone").resolve() / "gone"
    for command in (PUSH, PR):
        for folder in (plain, other, gone):  # a missing session folder is allowed, as on 15fe43e
            assert rules_gate.decide(_payload(folder, command)) is None, (folder, command)
        for rel in (".harness-tools/ledger.py", ".harness", "tools/ledger.py"):
            for kind in (FileNotFoundError, NotADirectoryError):
                with _raises_at(os, "stat", plain / rel, kind("simulated")) as hits:
                    reason = rules_gate.decide(_payload(plain, command))
                assert hits and reason is None, (rel, kind.__name__, command, len(hits), reason)
        reason = rules_gate.decide(_payload(marked, command))  # the text of tools/ledger.py is really consulted
        assert reason and "ledger.json missing" in reason, (command, reason)
    explicit = f'git -C "{gone.as_posix()}" push origin HEAD:refs/heads/x'
    reason = rules_gate.decide(_payload(plain, explicit))
    assert reason and "cannot be resolved" in reason, reason


if __name__ == "__main__":
    wanted = sys.argv[1:]
    tests = {n: f for n, f in list(globals().items()) if n.startswith("test_") and (not wanted or n in wanted)}
    sys.exit(h.run_all(tests))
