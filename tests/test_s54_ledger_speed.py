"""HK-HOOK-GROUP.3: the fast ledger (bulk history reads kept for one command) decides exactly as main did before the sprint.

Plain Python, no pytest: `python -u tests/test_s54_ledger_speed.py [name-filter]`. The cases named in DAMAGE_AND_GAPS
(changed git output, changes before the lock) run in test_s54_ledger_damage.py, so that each file stays short. Independent tests run at the same
time in their own processes (hv2.run_all). Every repository, ledger, hook state,
PM Bridge log lives under the hv2 temp folder. The baseline tool is tests/data/ledger_f2ec681.tar.gz (`git archive` of that
commit), so the file also runs where the project has no history; where it has, the copy is compared with the commit.
"""
import contextlib
import copy
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_s = importlib.util.spec_from_file_location("hv2", Path(__file__).resolve().parent / "hv2.py")
h = importlib.util.module_from_spec(_s)
sys.modules["hv2"] = h
_s.loader.exec_module(h)

NEW = Path(os.environ.get("S54_LEDGER") or h.TOOLS / "ledger.py")  # S54_LEDGER: a mutated temp copy
BASELINE = "f2ec681"
BASELINE_FILES = ("harness/routing.json", "tools/ledger.py", "tools/route.py")
BASELINE_SHA256 = "695ced0c5740a65a4861e991657eb8ae947351cd89792c9512f6c97c5c566d3c"
TESTER, REVIEWER = "functional-test-reviewer", "code-reviewer"
EMPTY = hashlib.sha256(b"").hexdigest()
T0 = int(time.time()) - 3600
DATES = {"GIT_AUTHOR_DATE": f"@{T0} +0000", "GIT_COMMITTER_DATE": f"@{T0} +0000"}
_once, _once_lock = {}, threading.Lock()


def once(key, make):
    with _once_lock:
        if key not in _once:
            _once[key] = make()
        return _once[key]


def for_the_run(name, build):
    """A folder built once for all case processes of the run; `build(folder)` fills it. Read only afterwards."""
    whole = h.TMP / name
    if not whole.is_dir():
        made = h.fresh("s54_make")
        build(made)
        try:
            made.rename(whole)  # whole or not at all; another process may have been first
        except OSError:
            return whole if whole.is_dir() else made
    return whole


def baseline():
    def fill(dst):
        stored = Path(__file__).resolve().parent / "data" / f"ledger_{BASELINE}.tar.gz"
        assert hashlib.sha256(stored.read_bytes()).hexdigest() == BASELINE_SHA256, "the stored baseline was changed"
        with tarfile.open(stored) as tar:
            assert sorted(m.name for m in tar.getmembers() if m.isfile()) == sorted(BASELINE_FILES)
            tar.extractall(dst, filter="data")
        if (h.SRC / ".git").exists():
            for name in BASELINE_FILES:
                want = subprocess.run(["git", "show", f"{BASELINE}:{name}"], cwd=str(h.SRC), capture_output=True,
                                      check=True).stdout
                assert (dst / name).read_bytes().replace(b"\r\n", b"\n") == want.replace(b"\r\n", b"\n"), name
    return once("base", lambda: for_the_run("s54_base", fill) / "tools" / "ledger.py")


def git(repo, *args):
    r = h.git(repo, *args, env=DATES)
    assert r.rc == 0, (args, r.all)
    return r.out.strip()


def commit(repo, rel, content, msg, *paras):
    return h.commit(repo, rel, content, msg, *paras, env=DATES)


class Box:
    """One repository `<parent>/proj` with its own ledger, hook state, PM log and cache location."""

    def __init__(self, name, tool=NEW, own_ledger=True, parent=None):
        self.parent = parent or h.fresh(name)
        self.repo = self.parent / "proj"
        self.tool = tool
        self.state = self.parent / "state"
        (self.state / "agents").mkdir(parents=True, exist_ok=True)
        self.pm = self.parent / "pm.jsonl"
        self.pm.write_text("", encoding="utf-8")
        if not self.repo.exists():
            self.repo.mkdir()
            h.new_repo(self.repo, env=DATES)  # init -b main, user t, README.md "hello", commit "init" at the fixed time
        if own_ledger:
            self.ledger_file = self.parent / "ledger.json"
        else:
            self.ledger_file = self.repo / ".harness" / "ledger.json"
        self.own_ledger = own_ledger

    def twin(self, label):
        """The same repository with an own copy of the ledger and of the recorded runs, so that commands which write
        only the ledger can run at the same time."""
        assert self.own_ledger
        other = copy.copy(self)
        folder = self.parent / f"twin-{label}"
        shutil.copytree(self.state, folder / "state")
        other.state = folder / "state"
        other.ledger_file = folder / "ledger.json"
        shutil.copyfile(self.ledger_file, other.ledger_file)
        return other

    def env(self, extra=None):
        env = {"HARNESS_HOOK_STATE": str(self.state), "HARNESS_PM_BRIDGE_MESSAGES": str(self.pm), **DATES}
        if self.own_ledger:
            env["HARNESS_LEDGER"] = str(self.ledger_file)
        env.update(extra or {})
        return env

    def run(self, *args, env=None, inp=None, tool=None):
        return h.run([h.PY, "-I", str(tool or self.tool), *args], self.repo, self.env(env), inp)

    def ok(self, *args, **kw):
        r = self.run(*args, **kw)
        assert r.rc == 0, (args, r.rc, r.all)
        return r

    def data(self):
        return json.loads(self.ledger_file.read_text(encoding="utf-8"))

    def write(self, data):
        self.ledger_file.parent.mkdir(parents=True, exist_ok=True)
        self.ledger_file.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8", newline="\n")

    def task(self, tid):
        return next(t for s in self.data()["sprints"] for t in s["tasks"] if t["id"] == tid)

    def agents(self, runs):
        (self.state / "agents" / "active.json").write_text(json.dumps({"agents": runs}), encoding="utf-8")

    def entry(self, head, role=TESTER, start=None, digest=EMPTY, version=5, ok=True):
        start = time.time() if start is None else start
        return {"type": role, "start": start, "stop": start + 1, "project": str(self.repo.resolve()), "session": "s",
                "head_at_stop": head, "product_diff_hash": digest, "snapshot_ok": ok, "snapshot_version": version}

    def pm_rows(self, rid, sha, scope=None, marker="", verdict="APPROVE"):
        text = (f"HARNESS_REVIEW_SCOPE: {scope}\n" if scope else "Review this HEAD for delivery.\n") + marker + f"\nHEAD: {sha}\n"
        rows = [{"direction": "outbound", "reviewRequestId": rid, "project": "proj", "text": text},
                {"direction": "inbound", "reviewRequestId": rid, "project": "proj", "correlated": True,
                 "replyId": "reply-" + rid[-4:], "text": f"VERDICT: {verdict}\nHEAD: {sha}\n"}]
        with open(self.pm, "a", encoding="utf-8", newline="\n") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))

    def origin(self):
        bare = self.parent / "origin.git"
        git(self.repo, "init", "-q", "--bare", str(bare))
        git(self.repo, "remote", "add", "origin", "../origin.git")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "fetch", "-q", "origin")


def rid(n):
    return str(uuid.UUID(int=n))


def files(box):
    """Every file under the box except git objects: the common dir, .harness, beside the ledger."""
    found = []
    for root, dirs, names in os.walk(box.parent):
        if Path(root).name == ".git":
            dirs[:] = [d for d in dirs if d != "objects"]
        found += [Path(root, n).relative_to(box.parent).as_posix() for n in names]
    return sorted(found)


# ---- 1. same behaviour as main before the sprint ----------------------------------------------------------------

def scenario(box, mode):
    """Run one delivery life cycle; return [(label, rc, stdout, stderr, stored state, files)]. mode: base|bulk|off."""
    repo, seen = box.repo, []
    base = time.time()
    box.origin()
    git(repo, "checkout", "-q", "-b", "feat")

    def step(label, *args, inp=None):
        r = box.run(*args, inp=inp, env={"HARNESS_LEDGER_BULK": "off"} if mode == "off" else None)
        state = None
        if box.ledger_file.exists():
            state = box.data()
            for e in state.get("events", []):
                e.pop("at", None)
            for s in state["sprints"]:
                s.pop("opened", None)
                s.pop("closed", None)
                for part in [s.get("regression")] + [t.get(k) for t in s["tasks"] for k in ("verify", "review")]:
                    if part:
                        for k in ("at", "run_start", "run_stop", "run_starts", "oldest_run_start"):
                            part.pop(k, None)
                for t in s["tasks"]:
                    for rec in (t.get("commit_reviews") or {}).values():
                        rec.pop("at", None)
            (state.get("approval") or {}).pop("at", None)
        seen.append((label, r.rc, r.out.replace(str(box.parent), "<P>"), r.err.replace(str(box.parent), "<P>"),
                     json.dumps(state, sort_keys=True).replace(str(box.parent).replace("\\", "\\\\"), "<P>"),
                     files(box)))
        return r

    def runs(head, role, start):
        box.agents([box.entry(head, role, start)])

    step("sprint-add", "sprint-add", "--id", "S1", "--title", "One", "--branch", "feat")
    step("task-add1", "task-add", "--title", "one")
    step("task-add2", "task-add", "--title", "two")
    c1 = commit(repo, "a.py", "a = 1\n", "one", "Task: S1-T1")
    step("commit-hook", "commit-hook")
    c2 = commit(repo, "b.py", "b = 1\n", "two")
    step("link-commit", "link-commit", "S1-T2", "--head", c2)
    step("link-bad", "link-commit", "S1-T2", "--head", "deadbeef")
    step("status", "status")
    step("verify-refused", "verify", "S1-T2", "--result", "pass", "--evidence", "e", "--by", TESTER)
    step("verify-notrun", "verify", "S1-T2", "--result", "NOT_RUN", "--evidence", "e")
    step("verify-fail", "verify", "S1-T2", "--result", "fail", "--evidence", "e")
    runs(c1, TESTER, base + 1)
    step("verify-pass1", "verify", "S1-T1", "--result", "pass", "--evidence", "e", "--by", TESTER)
    runs(c2, TESTER, base + 1)
    step("verify-pass2", "verify", "S1-T2", "--result", "pass", "--evidence", "e", "--by", TESTER)
    for tid, c in (("S1-T1", c1), ("S1-T2", c2)):
        runs(c, REVIEWER, base + 1)
        step("review-" + tid, "review", tid, "--result", "accepted", "--by", REVIEWER)
    runs(c2, TESTER, base + 5)
    step("regression-refused", "sprint-regression", "S1", "--by", TESTER, "--evidence", "e")
    step("regression", "sprint-regression", "S1", "--by", TESTER, "--covered-tasks", "S1-T1,S1-T2", "--evidence", "e")
    step("approve-no-receipts", "approve", "--sprint", "S1", "--target", "main", "--request-id", rid(3))
    box.pm_rows(rid(1), c1, "COMMIT S1-T1")
    box.pm_rows(rid(2), c2, "COMMIT S1-T2")
    step("review-commit1", "review-commit", "S1-T1", "--head", c1, "--request-id", rid(1))
    step("review-commit2", "review-commit", "S1-T2", "--head", c2, "--request-id", rid(2))
    scope = step("delivery-scope", "delivery-scope", "--target", "main")
    box.pm_rows(rid(3), c2, "SPRINT S1", scope.out.strip())
    step("approve", "approve", "--sprint", "S1", "--target", "main", "--request-id", rid(3))
    push = lambda sha: f"refs/heads/feat {sha} refs/heads/feat {'0' * 40}\n"
    where = ("check-approval", "--remote", "origin", "--url", "../origin.git")
    step("check-ok", *where, inp=push(c2))
    c3 = commit(repo, "c.py", "c = 1\n", "three")
    step("check-refused", *where, inp=push(c3))
    step("approve-stray", "approve", "--sprint", "S1", "--target", "main", "--request-id", rid(3))
    step("link-third", "link-commit", "S1-T1", "--head", c3)
    step("close-refused", "sprint-close", "S1")
    step("close-forced", "sprint-close", "S1", "--force")
    step("status-end", "status")
    return seen, (c1, c2, c3)


def test_every_command_matches_the_baseline_and_writes_no_new_file():
    modes = ["base", "bulk", "off"]
    boxes = {m: Box("s54_eq_" + m, tool=baseline() if m == "base" else NEW, own_ledger=False) for m in modes}
    with ThreadPoolExecutor(3) as pool:
        got = dict(zip(modes, pool.map(lambda m: scenario(boxes[m], m), modes)))
    commits = {m: got[m][1] for m in modes}
    assert len(set(commits.values())) == 1, commits
    rows = {m: got[m][0] for m in modes}

    # absolute expectations (from the contract), checked on the baseline and on every new run
    zero = ["sprint-add", "task-add1", "task-add2", "commit-hook", "link-commit", "status", "verify-notrun",
            "verify-fail", "verify-pass1", "verify-pass2", "review-S1-T1", "review-S1-T2", "regression",
            "review-commit1", "review-commit2", "delivery-scope", "approve", "check-ok", "link-third", "close-forced",
            "status-end"]
    refusals = {"link-bad": "invalid commit", "verify-refused": "no confirmed finished",
                "regression-refused": "--covered-tasks", "approve-no-receipts": "approval refused",
                "check-refused": "push blocked", "approve-stray": "recorded by no task", "close-refused": "not done"}
    for m in modes:
        for label, rc, out, err, state, _ in rows[m]:
            if label in zero:
                assert rc == 0, (m, label, out, err)
            else:
                # the one intended difference from the stored baseline (operator 2026-12-29): it asks for a GPT-PM
                # receipt per task commit; now this step is refused only because the sprint request has no reply yet
                needle = "missing commit review receipt" if (m, label) == ("base", "approve-no-receipts") \
                    else refusals[label]
                assert rc != 0 and needle in out + err, (m, label, rc, out, err)
    final = json.loads(rows["bulk"][-1][4])
    assert [t["state"] for t in final["sprints"][0]["tasks"]] == ["implemented", "done"], final["sprints"][0]["tasks"]
    assert final["sprints"][0]["state"] == "closed" and final["approval"]["head"] == commits["bulk"][1]

    for m in modes[1:]:
        for want, have in zip(rows["base"], rows[m]):
            same = (0, 1, 4) if want[0] == "approve-no-receipts" else (0, 1, 2, 3, 4)  # not the refusal's wording
            assert [want[i] for i in same] == [have[i] for i in same], \
                f"{m} differs from {BASELINE} at {want[0]}:\nbase {want[1:5]}\nnew  {have[1:5]}"
            assert want[5] == have[5], (m, want[0], "files differ", sorted(set(have[5]) ^ set(want[5])))
        assert len(rows[m]) == len(rows["base"])


# ---- 3. answers live for one command -----------------------------------------------------------------------------

def _linear(name, **kw):
    b = Box(name, **kw)
    b.ok("sprint-add", "--id", "S1", "--title", "t")
    b.ok("task-add", "--title", "t")
    c = commit(b.repo, "a.py", "a = 1\n", "one")
    return b, c


def _link(b, sha, tool=None):
    return b.run("link-commit", "S1-T1", "--head", sha, tool=tool)


def fake_git():
    """A git.exe that logs every call, fails a chosen subcommand, and otherwise forwards to the real git."""
    def fill(d):
        (d / "git.cs").write_text(r'''
using System; using System.Diagnostics; using System.IO;
class P { static int Main(string[] args) {
  File.AppendAllText(Environment.GetEnvironmentVariable("FAKE_GIT_LOG"), string.Join(" ", args) + "\n");
  var fail = Environment.GetEnvironmentVariable("FAKE_GIT_FAIL");
  if (!string.IsNullOrEmpty(fail) && Array.IndexOf(args, fail) >= 0) return 128;
  var line = Environment.CommandLine;
  int i = line.StartsWith("\"") ? line.IndexOf('"', 1) + 1 : (line.IndexOf(' ') < 0 ? line.Length : line.IndexOf(' '));
  var s = new ProcessStartInfo(Environment.GetEnvironmentVariable("REAL_GIT"), line.Substring(i).TrimStart());
  s.UseShellExecute = false;
  var mode = Environment.GetEnvironmentVariable("FAKE_GIT_MANGLE");
  bool bulk = Array.IndexOf(args, "--stdin") >= 0 || Array.IndexOf(args, "--batch-check") >= 0;
  // the open process: "s-KIND" damages its answers line by line; "refused:MODE" makes it fail at once, so that the
  // single and bulk calls are used and MODE damages those
  if (mode != null && Array.IndexOf(args, "--batch-command") >= 0) {
    if (mode.StartsWith("refused:")) return 128;
    if (mode.StartsWith("s-")) return Session(s, mode.Substring(2)); }
  if (mode != null && mode.StartsWith("refused:")) mode = mode.Substring(8);
  if (mode != null && mode.Contains("@")) {  // "cut@subcommand": only that bulk call
    var at = mode.Split('@'); mode = at[0]; bulk = bulk && Array.IndexOf(args, at[1]) >= 0; }
  if (string.IsNullOrEmpty(mode) || !bulk) { var q = Process.Start(s); q.WaitForExit(); return q.ExitCode; }
  s.RedirectStandardOutput = true;
  var p = Process.Start(s); var ms = new MemoryStream(); p.StandardOutput.BaseStream.CopyTo(ms); p.WaitForExit();
  var latin = System.Text.Encoding.GetEncoding(28591); var t = latin.GetString(ms.ToArray()); var o = t;
  if (mode == "empty") o = "";
  else if (mode == "half") o = t.Substring(0, t.Length / 2);
  else if (mode == "nofirst") o = t.Substring(t.IndexOf('\n') + 1);
  else if (mode == "garbage") o = t + "garbage\n";
  else if (mode == "lastitem") o = Cut(t, 1);       // truncations at a clean boundary: what is left is well formed
  else if (mode == "lasttwo") o = Cut(Cut(t, 1), 1);
  else if (mode == "lastsection") {
    var m = System.Text.RegularExpressions.Regex.Matches(t, "\u0001|(?<![^\\0\\n])[0-9a-f]{40} [0-9a-f]{40}\\n");
    if (m.Count > 0) o = t.Substring(0, m[m.Count - 1].Index); }
  if (o != t) File.AppendAllText(Environment.GetEnvironmentVariable("FAKE_GIT_LOG"), "MANGLED " + string.Join(" ", args) + "\n");
  var b = latin.GetBytes(o); var so = Console.OpenStandardOutput(); so.Write(b, 0, b.Length); so.Flush();
  return p.ExitCode; }
  static byte[] Line(Stream f) {  // one line with its end; shorter or empty at the end of the stream
    var m = new MemoryStream(); int c;
    while ((c = f.ReadByte()) >= 0) { m.WriteByte((byte)c); if (c == '\n') break; }
    return m.ToArray(); }
  static void Note(string kind) {
    File.AppendAllText(Environment.GetEnvironmentVariable("FAKE_GIT_LOG"), "MANGLED session " + kind + "\n"); }
  static int Session(ProcessStartInfo s, string kind) {
    s.RedirectStandardInput = true; s.RedirectStandardOutput = true;
    var p = Process.Start(s); var latin = System.Text.Encoding.GetEncoding(28591);
    var me = Console.OpenStandardInput(); var so = Console.OpenStandardOutput();
    var to = p.StandardInput.BaseStream; var from = p.StandardOutput.BaseStream;
    int count = 0; bool noted = false;
    while (true) {
      var ask = Line(me); if (ask.Length == 0) break;
      to.Write(ask, 0, ask.Length); to.Flush();
      var request = latin.GetString(ask).TrimEnd('\n').Split(' ');
      // "silentN": N answers, then nothing for a long time
      if (kind.StartsWith("silent") && count == int.Parse(kind.Substring(6))) {
        // a child that keeps the pipe to the ledger open, as the real git behind a launcher would
        var q = new ProcessStartInfo("cmd.exe", "/c ping -n 40 127.0.0.1 >nul"); q.UseShellExecute = false; Process.Start(q);
        Note(kind); p.Kill(); p.WaitForExit(); System.Threading.Thread.Sleep(40000); return 1; }
      var head = latin.GetString(Line(from)); var body = "";
      var words = head.TrimEnd('\n').Split(' '); int size;
      if (request[0] == "contents" && words.Length == 3 && int.TryParse(words[2], out size)) {
        var buf = new byte[size + 1]; int got = 0, n;
        while (got < buf.Length && (n = from.Read(buf, got, buf.Length - got)) > 0) got += n;
        body = latin.GetString(buf, 0, got); }
      var answer = head + body; var was = answer; count++;
      if (kind == "wrongid") answer = (head[0] == '0' ? "1" : "0") + answer.Substring(1);
      else if (kind == "missing") answer = request[1] + " missing\n";
      else if (kind == "garbage") answer = "garbage\n";
      else if (kind == "cut") answer = answer.Substring(0, answer.Length / 2);
      else if (kind == "noparent" && body.Length > 0) {
        int at = body.IndexOf("\nparent ");
        if (at >= 0) {
          var less = body.Remove(at + 1, body.IndexOf('\n', at + 1) - at);
          answer = words[0] + " " + words[1] + " " + (less.Length - 1) + "\n" + less; } }
      if (answer != was && !noted) { Note(kind); noted = true; }
      var b = latin.GetBytes(answer); so.Write(b, 0, b.Length); so.Flush();
      bool die = kind == "cut" || (kind.StartsWith("die") && count == int.Parse(kind.Substring(3)));
      if (die) { if (!noted) Note(kind); p.Kill(); p.WaitForExit(); return 1; }
    }
    to.Close(); p.WaitForExit(); return p.ExitCode; }
  static string Cut(string t, int n) {  // drop the last path (raw -z) or the last line
    if (t.Contains("\0")) {
      var m = System.Text.RegularExpressions.Regex.Matches(t, "(?<![^\\0\\n]):[0-7]{6} ");
      return m.Count > 0 ? t.Substring(0, m[m.Count - 1].Index) : t; }
    return t.EndsWith("\n") && t.Length > 1 ? t.Substring(0, t.LastIndexOf('\n', t.Length - 2) + 1) : t; } }
''', encoding="utf-8")
        csc = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        subprocess.run([str(csc), "/nologo", f"/out:{d / 'git.exe'}", str(d / "git.cs")], check=True,
                       capture_output=True)
    return once("fakegit", lambda: for_the_run("s54_fakegit", fill))


def fake_env(log, fail="", mangle=""):
    return {"PATH": str(fake_git()) + os.pathsep + os.environ["PATH"], "REAL_GIT": shutil.which("git"),
            "FAKE_GIT_LOG": str(log), "FAKE_GIT_FAIL": fail,
            "FAKE_GIT_MANGLE": mangle}


HOLDER = """
import importlib.util, json, sys, time
from pathlib import Path
spec = importlib.util.spec_from_file_location('holder_ledger', sys.argv[1]); m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
with m.locked() as d:
    Path(sys.argv[2], 'held').write_text('x')
    while not Path(sys.argv[2], 'release').exists():
        time.sleep(0.05)
    change = Path(sys.argv[2], 'change.json')
    if change.exists():
        d.clear(); d.update(json.loads(change.read_text()))
"""


def in_the_gap(box, args, during, ledger_change=None):
    """Start `args` while a second process holds the ledger lock, wait until the read-ahead is over, run `during()`,
    optionally let the holder write another ledger, release. Returns the finished command."""
    sync = h.fresh("s54_gap")
    env = h.base_env(box.env())
    holder = subprocess.Popen([h.PY, "-c", HOLDER, str(NEW), str(sync)], cwd=str(box.repo), env=env)
    proc = None
    try:
        end = time.time() + 20
        while not (sync / "held").exists():
            assert time.time() < end and holder.poll() is None, "the holder never got the lock"
            time.sleep(0.05)
        log = sync / "git.log"
        log.write_text("")
        proc = subprocess.Popen([h.PY, "-I", str(NEW), *args], cwd=str(box.repo), env=h.base_env(box.env(fake_env(log))),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        size, since, end = -1, time.time(), time.time() + 25
        # the read-ahead must have started, then stay quiet: a slow gap between two git starts is not the lock
        while not ("--batch-command" in log.read_text() and time.time() - since > 2.0):
            assert proc.poll() is None, "the command did not wait for the lock"
            assert time.time() < end, "no read-ahead happened before the lock"
            if log.stat().st_size != size:
                size, since = log.stat().st_size, time.time()
            time.sleep(0.1)
        assert "--batch-command" in log.read_text(), "no read-ahead happened before the lock"
        during()
        if ledger_change is not None:
            (sync / "change.json").write_text(json.dumps(ledger_change))
        (sync / "release").write_text("x")
        out, err = proc.communicate(timeout=60)
        return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    finally:
        (sync / "release").write_text("x")
        holder.wait(timeout=30)
        if proc and proc.poll() is None:
            proc.kill()


def _verified(name):
    b, c1 = _linear(name)
    assert _link(b, c1).rc == 0
    b.agents([b.entry(c1)])
    b.ok("verify", "S1-T1", "--result", "pass", "--evidence", "e", "--by", TESTER)
    return b, c1


def test_a_commit_that_appears_between_read_ahead_and_lock_is_seen():
    b, c1 = _verified("s54_appears")
    twin = b.parent / "twin"
    git(b.repo, "clone", "-q", str(b.repo), str(twin))
    git(twin, "config", "user.name", "t")
    git(twin, "config", "user.email", "t@t")
    future = commit(twin, "N.md", "docs\n", "docs, exists only in the twin")
    data = b.data()
    data["sprints"][0]["tasks"][0]["commits"] = [c1, future]
    b.write(data)

    def appear():
        git(b.repo, "fetch", "-q", str(twin), "main")
        git(b.repo, "merge", "-q", "--ff-only", "FETCH_HEAD")
    rc, out, err = in_the_gap(b, ["review", "S1-T1", "--result", "changes"], appear)
    assert rc == 0 and b.task("S1-T1")["state"] == "verified", (rc, out, err, "the docs commit was taken for code")


def test_a_branch_that_moves_between_read_ahead_and_lock_is_seen():
    b, c1 = _linear("s54_moves")
    c2 = commit(b.repo, "b.py", "b = 1\n", "two")
    rc, out, err = in_the_gap(b, ["link-commit", "S1-T1", "--head", c2],
                              lambda: git(b.repo, "reset", "-q", "--hard", c1))
    assert rc != 0 and "not an ancestor of HEAD" in err, (rc, out, err)
    assert b.task("S1-T1")["commits"] == []
    rc, out, err = in_the_gap(b, ["link-commit", "S1-T1", "--head", c2],
                              lambda: git(b.repo, "merge", "-q", "--ff-only", c2))
    assert rc == 0 and b.task("S1-T1")["commits"] == [c2], (rc, out, err)


def test_a_ledger_record_written_between_read_ahead_and_lock_is_seen():
    b, c1 = _linear("s54_record")
    assert _link(b, c1).rc == 0
    c2 = commit(b.repo, "b.py", "b = 1\n", "two")
    b.agents([b.entry(c1)])
    other = b.data()
    other["sprints"][0]["tasks"][0]["commits"] = [c1, c2]
    other["sprints"][0]["title"] = "written by the other process"
    rc, out, err = in_the_gap(b, ["verify", "S1-T1", "--result", "pass", "--evidence", "e", "--by", TESTER],
                              lambda: None, ledger_change=other)
    assert rc != 0 and c2[:12] in err, (rc, out, err, "the verify was decided on the ledger read before the lock")
    assert b.data()["sprints"][0]["title"] == "written by the other process"
    assert b.task("S1-T1")["verify"] is None and b.task("S1-T1")["commits"] == [c1, c2]


def _altered(b, c1, c2):
    """A side commit that only altered history (replace ref, graft) makes an ancestor of HEAD."""
    side = git(b.repo, "commit-tree", "-p", c1 + "^", "-m", "side", c2 + "^{tree}")
    git(b.repo, "branch", "side", side)
    fake = git(b.repo, "commit-tree", "-p", c1, "-p", side, "-m", "replacement", c2 + "^{tree}")
    graft = b.repo / ".git" / "info" / "grafts"

    def add_graft():
        graft.parent.mkdir(exist_ok=True)
        graft.write_text(f"{c2} {c1} {side}\n", encoding="ascii", newline="\n")
    return side, {"replace": (lambda: git(b.repo, "replace", c2, fake), lambda: git(b.repo, "replace", "-d", c2)),
                  "graft": (add_graft, lambda: graft.unlink())}


def test_replace_refs_and_grafts_present_or_appearing_in_the_gap_give_gits_answer():
    for kind in ("replace", "graft"):
        b, c1 = _linear("s54_alt_" + kind)
        c2 = commit(b.repo, "b.py", "b = 1\n", "two")
        side, how = _altered(b, c1, c2)
        on, off = how[kind]
        args = ["link-commit", "S1-T1", "--head", side]
        data = b.data()
        data["sprints"][0]["tasks"][0]["commits"] = [c2]  # so the read-ahead holds c2's real parents
        b.write(data)
        assert "not an ancestor" in b.run(*args).err
        rc, out, err = in_the_gap(b, args, on)
        assert h.git(b.repo, "merge-base", "--is-ancestor", side, "HEAD").rc == 0
        assert rc == 0, (kind, "appeared between read-ahead and lock", rc, err)
        data = b.data()
        data["sprints"][0]["tasks"][0]["commits"] = []
        b.write(data)
        r = b.run(*args)
        assert r.rc == 0, (kind, "present from the start", r.all)
        off()
        b.write(data)
        assert "not an ancestor" in b.run(*args).err, kind


def test_shallow_repository_present_or_appearing_in_the_gap_answers_like_main():
    b, c1 = _linear("s54_shallow")
    c2 = commit(b.repo, "b.py", "b = 1\n", "two")
    args = ["link-commit", "S1-T1", "--head", c1]
    mark = b.repo / ".git" / "shallow"
    saved = b.ledger_file.read_bytes()

    def cut():
        mark.write_text(c2 + "\n", encoding="ascii", newline="\n")
    cut()
    want = b.run(*args, tool=baseline())
    b.ledger_file.write_bytes(saved)
    have = b.run(*args)
    assert (have.rc, have.err) == (want.rc, want.err), ("present", want.all, have.all)
    assert want.rc != 0, "the shallow cut changes nothing, this case cannot fail"
    mark.unlink()
    b.ledger_file.write_bytes(saved)
    rc, out, err = in_the_gap(b, args, cut)
    assert (rc, err.replace("\r\n", "\n")) == (want.rc, want.err), ("appeared in the gap", rc, err, want.all)


# ---- 3b. cut or changed bulk output of git ----------------------------------------------------------------------

def _producer_digest(box):
    probe = ("import importlib.util,os,sys;s=importlib.util.spec_from_file_location('av',sys.argv[1]);"
             "m=importlib.util.module_from_spec(s);sys.path.insert(0,os.path.dirname(sys.argv[1]));"
             "s.loader.exec_module(m);print(m._product_diff_snapshot(os.getcwd())[1])")
    r = h.run([h.PY, "-c", probe, str(h.SRC / "harness" / "hooks" / "agent_visibility.py")], box.repo, box.env())
    digest = r.out.strip()
    assert r.rc == 0 and re.fullmatch(r"[0-9a-f]{64}", digest) and digest != EMPTY, r.all
    return digest


def _write(box, rel, text):
    f = box.repo / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text, encoding="utf-8", newline="\n")


def _case_stale():
    # a: a later commit with a doc and a code file makes the recorded verify stale
    b, c1 = _verified("s54_bad_names")
    _write(b, "N.md", "n\n")
    _write(b, "z.py", "z = 1\n")
    git(b.repo, "add", "-A")
    git(b.repo, "commit", "-q", "-m", "doc and code")
    return (b, ["link-commit", "S1-T1", "--head", git(b.repo, "rev-parse", "HEAD")],
                             lambda b, r: b.task("S1-T1")["state"] != "implemented")


def _case_untested():
    # b: the run tested only a.py, the commit also carries z.py
    b, _ = _linear("s54_bad_digest")
    _write(b, "p.py", "p = 1\n")
    before = git(b.repo, "rev-parse", "HEAD")
    digest = _producer_digest(b)
    _write(b, "z.py", "z = 1\n")
    git(b.repo, "add", "-A")
    git(b.repo, "commit", "-q", "-m", "p and z")
    c = git(b.repo, "rev-parse", "HEAD")
    assert _link(b, c).rc == 0
    b.agents([b.entry(before, digest=digest)])
    return (b, ["verify", "S1-T1", "--result", "pass", "--evidence", "e", "--by", TESTER],
                              lambda b, r: r.rc == 0)


def _case_stray():
    # c: an outgoing commit with a doc and a code file that no task records
    b = Box("s54_bad_stray")
    b.origin()
    git(b.repo, "checkout", "-q", "-b", "feat")
    b.ok("sprint-add", "--id", "S1", "--title", "t", "--branch", "feat")
    b.ok("task-add", "--title", "t")
    commit(b.repo, "a.py", "a = 1\n", "one", "Task: S1-T1")
    b.ok("commit-hook")
    _write(b, "N.md", "n\n")
    _write(b, "z.py", "z = 1\n")
    git(b.repo, "add", "-A")
    git(b.repo, "commit", "-q", "-m", "stray")
    return (b, ["approve", "--sprint", "S1", "--target", "main", "--request-id", rid(1)],
                           lambda b, r: "recorded by no task" not in r.err)



SESSION_DAMAGE = ("s-cut", "s-wrongid", "s-noparent", "s-missing", "s-garbage", "s-die1", "s-die3")


def _cut_case(name, case):
    b, args, passed = case
    wrong, mangled, damaged = [], 0, set()
    refused = tuple("refused:" + m for m in ("empty", "half", "nofirst", "garbage", "lastitem", "lastitem@rev-list",
                                             "half@cat-file", "lastsection", "lasttwo"))
    delivery = args[0] == "approve"  # decides about a delivery: never uses the open process
    if delivery:
        refused = tuple(m.removeprefix("refused:") for m in refused)
    modes = ("", *refused, "half@diff-tree", "lastitem@diff-tree", "lastsection@diff-tree", "lasttwo@diff-tree",
             *(() if delivery else ("s-pass", *SESSION_DAMAGE)))
    twins = [b.twin(i) for i in range(len(modes))]  # every mode starts from the same ledger
    log = b.parent / "git.log"
    log.write_text("")
    r = b.run(*args, env={**fake_env(log), "HARNESS_LEDGER_BULK": "off"})
    assert not passed(b, r), (name, "single calls do not refuse, the case is empty", r.all)
    assert not [l for l in log.read_text().splitlines()
                if any(w in l for w in ("--stdin", "--batch-check", "--batch-command"))], "off used bulk"

    def one(twin, mode):
        log = twin.ledger_file.with_name("git.log")
        log.write_text("")
        return twin.run(*args, env=fake_env(log, mangle=mode)), log.read_text()

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(one, twins, modes))
    for twin, mode, (r, text) in zip(twins, modes, results):
        assert not delivery or "--batch-command" not in text, (name, mode, "used the open process")
        if not mode and delivery:
            assert "--batch-check" in text and "--stdin" in text, (name, "no bulk call at all")
        elif not mode:
            assert "--batch-command" in text, (name, "the open process was not used")
        elif mode == "s-pass":  # the control of the fake: forwarded unchanged, the open process still serves
            assert "--batch-command" in text and "--batch-check" not in text, (name, "the proxy broke the session", text)
        elif "MANGLED" in text:
            mangled += 1
            damaged.add(mode)
        if passed(twin, r) or "Traceback" in r.err:
            wrong.append((name, mode or "unchanged", r.rc, r.err.strip()[-120:]))
    assert mangled >= (8 if delivery else 12), (name, "the output was hardly ever changed", mangled, sorted(damaged))
    unused = [m for m in SESSION_DAMAGE if m not in damaged and not delivery]
    assert not unused, (name, "answers of the open process were never damaged in these modes", unused)
    assert not wrong, ("passed although single calls refuse", wrong)


def test_cut_bulk_output_never_keeps_a_stale_verify():
    _cut_case("stale verify", _case_stale())


def test_cut_bulk_output_never_passes_an_untested_file():
    _cut_case("untested file", _case_untested())


def test_cut_bulk_output_never_hides_a_stray_code_commit():
    _cut_case("stray code", _case_stray())


def _damage(out, kind):
    """The same kinds as the fake git, applied to captured bytes."""
    def cut(t):
        if b"\0" in t:
            at = [m.start() for m in re.finditer(rb"(?<![^\0\n]):[0-7]{6} ", t)]
            return t[:at[-1]] if at else t
        return t[:t.rfind(b"\n", 0, len(t) - 1) + 1] if t.endswith(b"\n") and len(t) > 1 else t
    if kind == "lastsection":
        at = [m.start() for m in re.finditer(rb"\x01|(?<![^\0\n])[0-9a-f]{40} [0-9a-f]{40}\n", out)]
        return out[:at[-1]] if at else out
    return {"empty": lambda: b"", "half": lambda: out[:len(out) // 2], "nofirst": lambda: out[out.find(b"\n") + 1:],
            "garbage": lambda: out + b"garbage\n", "lastitem": lambda: cut(out), "lasttwo": lambda: cut(cut(out))}[kind]()


def test_every_damage_of_list_and_raw_output_yields_no_answer_or_the_true_one():
    b = Box("s54_parsers")
    shas = []
    for n in (1, 2, 3):
        for rel in (f"N{n}.md", f"z{n}.py"):
            _write(b, rel, f"{n}\n")
        git(b.repo, "add", "-A")
        git(b.repo, "commit", "-q", "-m", f"c{n}")
        shas.append(git(b.repo, "rev-parse", "HEAD"))
    root = git(b.repo, "rev-parse", shas[0] + "^")
    pairs = list(zip([root] + shas, shas))
    mod = load_module(NEW, "s54_parse")
    real = mod._git_bytes
    with inside(b):
        for command in ("file_lists", "tree_diffs"):
            captured = []

            def read(kind):
                def fake(args, stdin=None):
                    out = real(args, stdin)
                    if "diff-tree" not in args or out is None:
                        return out
                    captured.append(out)
                    return out if kind is None else _damage(out, kind)
                mod._git_bytes = fake
                mod._reset_memo()
                try:
                    getattr(mod._repo(), command)(shas if command == "file_lists" else pairs)
                    return dict(mod._repo().answers)
                finally:
                    mod._git_bytes = real

            true = read(None)
            assert len(true) == 3, (command, "the undamaged output was not accepted", true)
            whole = captured[-1]
            for kind in ("empty", "half", "nofirst", "garbage", "lastitem", "lastsection", "lasttwo"):
                assert _damage(whole, kind) != whole, (command, kind, "nothing was damaged")
                got = read(kind)
                wrong = {k: v for k, v in got.items() if true.get(k) != v}
                assert not wrong, (command, kind, "a partial answer was accepted", wrong)
        mod._reset_memo()


# ---- 3c. unusual paths and configuration ------------------------------------------------------------------------

def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@contextlib.contextmanager
def inside(box):
    old_cwd, old_env = os.getcwd(), dict(os.environ)
    try:
        os.environ["HARNESS_LEDGER"] = str(box.ledger_file)
        os.environ.pop("HARNESS_LEDGER_BULK", None)
        os.chdir(box.repo)
        yield
    finally:
        os.chdir(old_cwd)
        os.environ.clear()
        os.environ.update(old_env)


def test_unusual_paths_and_config_give_the_same_file_answers_as_main():
    b = Box("s54_paths")
    repo = b.repo
    git(repo, "config", "core.protectNTFS", "false")
    blob = git(repo, "rev-parse", "HEAD:README.md")
    root = git(repo, "rev-parse", "HEAD")
    empty_tree = h.git(repo, "mktree", inp="").out.strip()

    def snap(msg, add=(), remove=(), parents=None):
        for mode, oid, path in add:
            git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}")
        for path in remove:
            git(repo, "update-index", "--force-remove", path)
        parents = [h.head(repo)] if parents is None else parents
        sha = git(repo, "commit-tree", *[x for p in parents for x in ("-p", p)], "-m", msg, git(repo, "write-tree"))
        git(repo, "update-ref", "refs/heads/main", sha)
        return sha

    f = lambda path, oid=blob: ("100644", oid, path)
    other = git(repo, "hash-object", "-w", "--stdin-paths") if False else h.git(repo, "hash-object", "-w", "--stdin",
                                                                                inp="x = 2\n").out.strip()
    c = {
        "cyrillic-doc": snap("1", [f("docs/описание.md")]),
        "cyrillic-code": snap("2", [f("модуль.py")]),
        "quote-space": snap("3", [f('a "b" c.py'), f("with space.md")]),
        "newline": snap("4", [f("line\nbreak.py")]),
        "newline-doc": snap("5", [f("line\nbreak.md")]),
        "submodule": snap("6", [("160000", root, "vendor/sub")]),
        "submodule-move": snap("7", [("160000", git(repo, "rev-parse", "HEAD"), "vendor/sub")]),
        "base-xy": snap("8", [f("x.py"), f("y.py")]),
        "rename-tests": snap("9", [f("tests/x.py")], ["x.py"]),
        "rename-docs": snap("10", [f("docs/y.py")], ["y.py"]),
        "docs-only": snap("11", [f("docs/a.md", other)]),
        "empty": snap("12"),
    }
    main = git(repo, "rev-parse", "HEAD")
    side = snap("side", [f("side.py")], parents=[c["docs-only"]])
    git(repo, "update-ref", "refs/heads/main", main)
    git(repo, "read-tree", main)
    c["merge"] = snap("merge", [f("side.py")], parents=[main, side])
    git(repo, "read-tree", "--empty")
    c["orphan-root"] = snap("orphan", [f("only.md")], parents=[])
    c["empty-root"] = git(repo, "commit-tree", "-m", "nothing", empty_tree)
    git(repo, "read-tree", main)

    order = b.parent / "order.txt"
    order.write_text("*.md\n*.py\n", encoding="utf-8")
    configs = {"default": [], "orderFile": [("diff.orderFile", str(order))],
               "ignoreSubmodules": [("diff.ignoreSubmodules", "all")], "quotepath-on": [("core.quotepath", "true")],
               "quotepath-off": [("core.quotepath", "false")]}
    new, old = load_module(NEW, "s54_new"), load_module(baseline(), "s54_old")
    wrong = []
    parents_of = {name: git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:] for name, sha in c.items()}
    line_of = {sha: " ".join([sha, *parents_of[name]]) for name, sha in c.items()}

    def answers(mod, name):
        sha, parents = c[name], parents_of[name]
        return (mod._docs_or_tests_only(sha), mod.commit_code_paths(sha),
                mod._commit_product_diff_hash(parents[0], sha) if parents else "")

    ask = old.git  # the parents of a commit depend on no setting of `configs`: asked once above, not for each setting
    old.git = lambda *a, **kw: line_of[a[4]] if a[:4] == ("rev-list", "--parents", "-n", "1") else ask(*a, **kw)
    with inside(b), ThreadPoolExecutor(6) as pool:
        for label, settings in configs.items():
            for k, v in settings:
                git(repo, "config", k, v)
            new._reset_memo()
            new._CLASSIFIED.clear()
            old._CLASSIFIED.clear()
            new._prefetch_parent_diffs(list(c.values()))
            new._repo().file_lists(list(c.values()))
            assert new._repo().answers, "nothing was read in bulk"
            wanted = dict(zip(c, pool.map(lambda n: answers(old, n), c)))  # one git question per process: side by side
            for name in c:
                want, have = wanted[name], answers(new, name)
                if want != have:
                    wrong.append((label, name, want, have))
                if label == "default":
                    if name in ("cyrillic-doc", "docs-only", "orphan-root"):
                        assert want[0] is True and want[1] == [], (name, want)
                    if name in ("cyrillic-code", "quote-space", "newline", "newline-doc", "submodule", "rename-tests", "rename-docs",
                                "empty-root"):
                        assert want[0] is False, (name, want)
            for k, _ in settings:
                git(repo, "config", "--unset", k)
        new._reset_memo()
    assert not wrong, wrong


# ---- 4. ancestry equals git merge-base --------------------------------------------------------------------------

def test_is_ancestor_equals_merge_base_on_merges_roots_unreachable_and_new_commits():
    b = Box("s54_anc")
    repo, tree = b.repo, None
    tree = git(repo, "rev-parse", "HEAD^{tree}")

    def node(msg, *parents):
        sha = git(repo, "commit-tree", *[x for p in parents for x in ("-p", p)], "-m", msg, tree)
        git(repo, "branch", "k-" + msg, sha)
        return sha

    r1 = git(repo, "rev-parse", "HEAD")
    a = node("a", r1)
    b1 = node("b1", a)
    b2 = node("b2", a)
    m = node("m", b1, b2)
    r2 = node("root2")
    x = node("x", r2)
    r3 = node("root3")
    octo = node("octo", m, x, r3)
    lost = git(repo, "commit-tree", "-p", b1, "-m", "unreachable", tree)
    nodes = [r1, a, b1, b2, m, r2, x, r3, octo, lost]

    mod = load_module(NEW, "s54_ledger")
    merge_bases, git_says = [], {}  # git's answer for two existing commits never changes, so each pair is asked once
    real_run = subprocess.run

    def counting(cmd, *args, **kw):
        if "merge-base" in cmd:
            merge_bases.append(cmd)
        return real_run(cmd, *args, **kw)

    def check(ids, first):
        pairs = [(p, q) for p in ids for q in ids if (p, q) not in git_says]
        with ThreadPoolExecutor(6) as pool:
            codes = list(pool.map(lambda x: real_run(["git", "merge-base", "--is-ancestor", *x], cwd=str(repo),
                                                     capture_output=True).returncode, pairs))
        assert set(codes) <= {0, 1}, codes
        git_says.update({x: code == 0 for x, code in zip(pairs, codes)})
        want = {(p, q): git_says[p, q] for p in ids for q in ids}
        assert any(want.values()) and not all(want.values())
        mod._reset_memo()
        merge_bases.clear()
        subprocess.run = counting
        try:
            got = {(p, q): mod.is_ancestor(p, q) for p, q in want}
        finally:
            subprocess.run = real_run
        wrong = [(ids.index(p), ids.index(q), want[p, q]) for p, q in want if got[p, q] != want[p, q]]
        assert not wrong, (first, "(i, j, git says)", wrong)
        assert not merge_bases, (first, "answered by the git fallback, the graph was not exercised", len(merge_bases))

    with inside(b):
        check(nodes[:5], "first part of the graph")
        check(nodes, "whole graph")
        late = node("late", octo, lost)
        later_root = node("root4")
        check(nodes + [late, later_root], "after new commits")
        mod._reset_memo()


# ---- 5. a write starts at most 20 git processes --------------------------------------------------------

def history(repo, changes):
    """Commits on main made by one git process; `changes` is [(file, content)]. Returns their ids, the oldest first."""
    before = git(repo, "rev-parse", "HEAD")
    parts = []
    for i, (rel, text) in enumerate(changes):
        msg = f"c{i}"
        parts.append(f"commit refs/heads/main\ncommitter t <t@t> {T0} +0000\ndata {len(msg)}\n{msg}\n"
                     + ("from refs/heads/main^0\n" if i == 0 else "")
                     + f"M 100644 inline {rel}\ndata {len(text)}\n{text}\n")
    subprocess.run(["git", "fast-import", "--quiet"], cwd=str(repo), input="".join(parts).encode("ascii"), check=True,
                   capture_output=True)
    git(repo, "reset", "-q", "--hard", "main")
    shas = git(repo, "rev-list", "--reverse", f"{before}..main").split()
    assert len(shas) == len(changes)
    return shas


def _big_sprint(name):
    """3 tasks, 30 task commits (code then docs), 200 recorded tester runs with heads all over the history."""
    b = Box(name)
    b.ok("sprint-add", "--id", "S1", "--title", "t")
    shas = history(b.repo, [(f"n{i}.md" if i % 3 == 2 else f"c{i}.py", f"v = {i}\n") for i in range(30)])
    data = b.data()
    data["sprints"][0]["tasks"] = [
        {"id": f"S1-T{k + 1}", "title": "t", "criteria": [], "run": "", "risk": "local", "journey": False,
         "state": "implemented", "commits": shas[k * 10:k * 10 + 10], "verify": None, "review": None, "routing": None,
         "tokens": None} for k in range(3)]
    b.write(data)
    return b, shas


def _count(b, label, *args, store=True):
    log = b.parent / f"count-{label}.log"
    log.write_text("")
    env = fake_env(log)
    if not store:
        env["HARNESS_LEDGER_BULK"] = "off"
    r = b.ok(*args, env=env)
    calls = log.read_text().splitlines()
    assert calls, "the fake git was not used"
    return len(calls), calls, r


def test_a_write_starts_at_most_20_git_processes_with_200_recorded_runs():
    b, shas = _big_sprint("s54_count")
    now = time.time()
    runs = [b.entry(shas[i % 29], start=now - 300 + i, digest=hashlib.sha256(str(i).encode()).hexdigest())
            for i in range(199)]
    runs.append(b.entry(shas[-1], start=now))
    verify = ["verify", "S1-T3", "--result", "pass", "--evidence", "e", "--by", TESTER]
    single = {}
    for size in (5, 15):  # single calls: a few runs are enough to show that they grow with the registry
        b.agents(runs[-size:])
        single[size], _, _ = _count(b, f"off{size}", *verify, store=False)
    off = single[15]
    assert off > single[5], ("single calls do not grow with the runs", single)
    b.agents(runs)
    n, calls, _ = _count(b, "verify", *verify)
    print(f"   git starts, 200 runs: bulk {n}; single calls by number of runs {single}")
    assert off > 20, "single calls are already under the limit, the test cannot see a regression"
    assert b.task("S1-T3")["verify"]["result"] == "pass"
    assert n <= 20, (n, calls)
    n2, calls, _ = _count(b, "link", "link-commit", "S1-T1", "--head", shas[0])
    print(f"   git starts: link-commit {n2}")
    assert n2 <= 20, (n2, calls)
    b.agents([b.entry(shas[-1], role=REVIEWER, start=now)]
             + [dict(r, type=REVIEWER) for r in runs])
    n4, calls, _ = _count(b, "review", "review", "S1-T3", "--result", "accepted", "--by", REVIEWER)
    print(f"   git starts: review {n4}")
    assert n4 <= 20, (n4, calls)
    data = b.data()
    for t in data["sprints"][0]["tasks"]:
        t["verify"] = {"result": "pass", "task_commit": t["commits"][-1], "run_stop": now - 1000}
    b.write(data)
    b.agents([b.entry(shas[-1], start=now + 10)] + runs)
    n3, calls, _ = _count(b, "regress", "sprint-regression", "S1", "--by", TESTER, "--covered-tasks",
                          "S1-T1,S1-T2,S1-T3", "--evidence", "e")
    print(f"   git starts: sprint-regression {n3}")
    assert n3 <= 20, (n3, calls)


def test_link_commit_in_a_history_of_600_commits_starts_at_most_20_git_processes():
    b = Box("s54_long")
    history(b.repo, [(f"f{i % 7}.py", f"{i}\n") for i in range(600)])
    shas = git(b.repo, "rev-list", "--reverse", "main").split()
    assert len(shas) == 601
    b.ok("sprint-add", "--id", "S1", "--title", "t")
    data = b.data()
    data["sprints"][0]["base"] = shas[0]
    b.write(data)
    b.ok("task-add", "--title", "t")
    data = b.data()
    data["sprints"][0]["tasks"][0]["commits"] = shas[100:600:10]
    b.write(data)
    n, calls, _ = _count(b, "long", "link-commit", "S1-T1", "--head", shas[-1])
    print(f"   git starts: link-commit, 600 commits, 50 recorded: {n}")
    assert b.task("S1-T1")["commits"][-1] == shas[-1] and len(b.task("S1-T1")["commits"]) == 51
    assert n <= 20, (n, calls)


# ---- 6. concurrent writers --------------------------------------------------------------------------------------

def test_two_writers_lose_no_record_in_12_rounds():
    b = Box("s54_two")
    clean = set(files(b))  # before the ledger tool has run at all
    b.ok("sprint-add", "--id", "S1", "--title", "t")
    b.ok("task-add", "--title", "linked")
    b.ok("task-add", "--title", "linked too")
    shas = history(b.repo, [(f"f{i}.py", f"x = {i}\n") for i in range(24)])
    for i in range(12):
        procs = [subprocess.Popen([h.PY, "-I", str(NEW), "link-commit", tid, "--head", shas[2 * i + k]],
                                  cwd=str(b.repo), env=h.base_env(b.env()), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for k, tid in enumerate(("S1-T1", "S1-T2"))]
        for p in procs:
            out, err = p.communicate(timeout=120)
            assert p.returncode == 0 and b"Traceback" not in err, (i, err.decode("utf-8", "replace"))
        assert b.task("S1-T1")["commits"] == shas[0:2 * i + 1:2], (i, "a record was lost")
        assert b.task("S1-T2")["commits"] == shas[1:2 * i + 2:2], (i, "a record was lost")
    assert len([e for e in b.data()["events"] if e["kind"] == "commit-link"]) == 24
    new = {f for f in set(files(b)) - clean if not f.startswith("proj/")}
    new |= {f for f in set(files(b)) - clean if f.startswith(("proj/.harness/", "proj/.git/")) and "/refs/" not in f
            and "/logs/" not in f and not f.endswith(("/index", "/COMMIT_EDITMSG", "/ORIG_HEAD"))}
    assert new <= {"ledger.json", "ledger.lock.os"}, ("new files beside the ledger or in the repository", new)


# ---- 7. evidence versions ---------------------------------------------------------------------------------------

def test_only_snapshot_version_5_counts():
    b = Box("s54_versions")
    b.ok("sprint-add", "--id", "S1", "--title", "t")
    b.ok("task-add", "--title", "t")
    before = commit(b.repo, "base.py", "z = 0\n", "before")
    _write(b, "a.py", "a = 1\n")
    dirty = _producer_digest(b)  # what a hook records for this uncommitted change
    c1 = commit(b.repo, "a.py", "a = 1\n", "work")
    docs = commit(b.repo, "N.md", "n\n", "docs")
    tests = commit(b.repo, "tests/test_a.py", "assert True\n", "tests")
    for sha in (c1, docs, tests):  # followers count when the task records them
        assert _link(b, sha).rc == 0
    now = time.time()
    cases = [("v4 clean on the tested commit", dict(head=c1, version=4), False),
             ("v4 clean on a docs-only follower", dict(head=docs, version=4), False),
             ("v4 clean on a tests-only follower", dict(head=tests, version=4), False),
             ("v5 clean on a docs-only follower", dict(head=docs), True),
             ("v5 clean on a tests-only follower", dict(head=tests), True),
             ("v4 with a product digest before the commit", dict(head=before, version=4, digest=dirty), False),
             ("v4 with a product digest on the commit", dict(head=c1, version=4, digest=dirty), False),
             ("v4 clean with a head before the commit", dict(head=before, version=4), False),
             ("v5 clean", dict(head=c1), True),
             ("v5 bound diff", dict(head=before, digest=dirty), True),
             ("v5 wrong diff", dict(head=before, digest="1" * 64), False),
             ("v3", dict(head=c1, version=3), False),
             ("snapshot_ok false", dict(head=c1, ok=False), False),
             ("snapshot_ok false v4", dict(head=c1, version=4, ok=False), False)]
    wrong = []
    twins = [b.twin(i) for i in range(len(cases))]  # every case starts from the same ledger
    for twin, (_, spec, _) in zip(twins, cases):
        twin.agents([b.entry(spec.pop("head"), start=now, **spec)])
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda t: t.run("verify", "S1-T1", "--result", "pass", "--evidence", "e", "--by",
                                                TESTER), twins))
    for twin, (name, _, accepted), r in zip(twins, cases, results):
        state = twin.task("S1-T1")["state"]
        good = (r.rc == 0 and state == "verified") if accepted else \
            (r.rc != 0 and state == "implemented" and "no confirmed finished" in r.err)
        if not good:
            wrong.append((name, r.rc, state, r.err.strip()[-200:]))
    assert not wrong, wrong


DAMAGE_AND_GAPS = ("test_cut_", "test_every_damage_", "test_replace_refs_", "test_shallow_", "test_a_commit_that_appears_",
                   "test_a_branch_that_moves_", "test_a_ledger_record_")


def main(damage):
    only = sys.argv[1:]
    return h.run_all({k: f for k, f in list(globals().items())
                      if k.startswith("test_") and k.startswith(DAMAGE_AND_GAPS) == damage
                      and (not only or any(o in k for o in only))}, workers=9)


if __name__ == "__main__":
    sys.exit(main(damage=False))
