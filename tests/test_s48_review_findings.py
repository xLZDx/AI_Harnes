"""S48: regressions for four review findings on the safety hooks (F01-F04).

Plain script: `python -I tests/test_s48_review_findings.py`. The cleanup runs main() for real from the source file,
in a subprocess whose SCRATCH_ROOT, home folder and session id are temporary; the real scratch root is never used.
The push gate is the source rules_gate, driven through the S46 fixture.
"""
import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

_here = Path(__file__).resolve().parent


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, _here / file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


h = _load("hv2", "hv2.py")
s46 = _load("s46_fixtures", "test_s46_source_rules_gate.py")
Fx = s46.Fx

CLEANUP = h.SRC / "harness" / "hooks" / "scratch_cleanup.py"
SID = "s48-session"

# argv: cleanup source, temp scratch root, probe output file ("" = no probe), lock-probe source, cleanup args
RUNNER = r"""
import importlib.util, json, subprocess, sys
src, root, probe_out, probe_src = sys.argv[1:5]
spec = importlib.util.spec_from_file_location("scratch_cleanup_s48", src)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.SCRATCH_ROOT = root
if probe_out:
    real = m.git
    def wrapped(args, cwd):
        if args[:2] in (["worktree", "lock"], ["worktree", "unlock"], ["worktree", "move"], ["switch", "--detach"]):
            r = subprocess.run([sys.executable, "-I", "-c", probe_src, probe_main], capture_output=True, text=True)
            with open(probe_out, "a", encoding="utf-8") as fh:
                fh.write(json.dumps([args[0] if args[0] != "worktree" else args[1], r.stdout.strip()]) + "\n")
        return real(args, cwd)
    import os
    probe_main = os.getcwd()
    m.git = wrapped
sys.argv = [src, *sys.argv[5:]]
m.main()
"""

# Another process trying to become the ledger writer: the OS lock step of tools/ledger.py locked(), non-blocking.
PROBE = r"""
import msvcrt, os, sys
from pathlib import Path
lock = Path(sys.argv[1]) / ".harness" / "ledger.lock"
fd = os.open(str(lock) + ".os", os.O_CREAT | os.O_RDWR, 0o600)
try:
    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
except OSError:
    print("held")
else:
    print("free" if not lock.exists() else "free-but-directory-left")
"""

# Holds the lock through the real writer, tools/ledger.py locked(), until stdin gets a line.
HOLDER = r"""
import importlib.util, os, sys
src, ledger = sys.argv[1:3]
os.environ["HARNESS_LEDGER"] = ledger
sys.path.insert(0, os.path.dirname(src))
spec = importlib.util.spec_from_file_location("ledger_s48", src)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
with m.locked():
    print("held", flush=True)
    sys.stdin.readline()
"""


class Box:
    """A main repository with one registered, clean, merged worktree directly under a temporary scratch root."""

    def __init__(self, name, harness=False, tracked=(), sprint=None):
        self.main = h.mk_repo(name + "_main")
        h.commit(self.main, ".gitignore", "*.db\n.env*\nnode_modules/\n__pycache__/\n", "ignore rules")
        h.commit(self.main, "sub/deeper/keep.py", "x = 1\n", "nested folder")
        for rel in tracked:
            h.commit(self.main, rel, "tracked\n", "tracked file")
        (self.main / ".git" / "info" / "exclude").write_text(".harness/\nprivate.cfg\n", encoding="utf-8")
        self.root = h.fresh(name + "_root").resolve()
        self.wt = self.root / "wt"
        r = h.git(self.main, "worktree", "add", "-q", "-b", "scratch/x", str(self.wt))
        assert r.rc == 0, r.all
        self.home = h.fresh(name + "_home")
        state = self.home / ".harness-hooks" / "state" / "worktree_policy"
        state.mkdir(parents=True)
        (state / "scratch.jsonl").write_text(json.dumps({"path": str(self.wt), "sid": SID}) + "\n", encoding="utf-8")
        if harness:
            (self.main / ".harness").mkdir()
            self.ledger = self.main / ".harness" / "ledger.json"
            self.ledger.write_text(json.dumps({"project": "p", "sprints": [
                sprint or {"id": "S1", "state": "closed", "branch": "scratch/x", "tasks": []}]}), encoding="utf-8")

    def put(self, rel):
        f = self.wt / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("precious\n", encoding="utf-8")
        return f

    def clean(self, *extra, probe_out="", path=None, sid=SID):
        r = h.run([h.PY, "-I", "-c", RUNNER, str(CLEANUP), str(self.root), str(probe_out), PROBE, *extra,
                   str(path or self.wt)], self.main,
                  {"CLAUDE_CODE_SESSION_ID": sid, "USERPROFILE": str(self.home), "HOME": str(self.home),
                   "PYTHONDONTWRITEBYTECODE": "1"})
        assert r.out.strip(), r.all
        return r.rc, json.loads(r.out.strip().splitlines()[-1])

    def registration(self, at=None):
        """The porcelain block of the worktree at `at`, or None when nothing is registered there."""
        listing = h.git(self.main, "worktree", "list", "--porcelain").out
        for block in listing.split("\n\n"):
            if block.startswith("worktree ") and Path(block.splitlines()[0][9:]).resolve() == (at or self.wt):
                return block
        return None

    def quarantined(self):
        q = self.root / "_quarantine"
        return sorted(q.iterdir()) if q.is_dir() else []


def probe_lock(main):
    return h.run([h.PY, "-I", "-c", PROBE, str(main)], main).out.strip()


def snapshot(folder):
    """Content and write permission of every file under `folder`."""
    return {p.relative_to(folder).as_posix(): (p.read_bytes(), bool(p.stat().st_mode & stat.S_IWRITE))
            for p in folder.rglob("*") if p.is_file()}


def quarantine(box):
    """Run the cleanup, require success, return (moved folder, result, snapshot taken before)."""
    before = snapshot(box.wt)
    rc, res = box.clean()
    assert (rc, res["status"]) == (0, "quarantined"), res
    moved = Path(res["moved_to"])
    assert moved.parent == box.root / "_quarantine" and moved.name.startswith("wt-"), res
    assert not box.wt.exists() and box.quarantined() == [moved], res
    assert box.registration(moved) and box.registration() is None
    return moved, res, before


def refused_unmoved(box, needle, **kw):
    before = snapshot(box.wt)
    block = box.registration()
    rc, res = box.clean(**kw)
    assert (rc, res["status"]) == (1, "refused") and needle in res["reason"], (needle, res)
    assert snapshot(box.wt) == before and box.registration() == block and not box.quarantined(), res


def listed(rel, ignored):
    return any(rel == e or (e.endswith("/") and rel.startswith(e)) for e in ignored)


# ---- F01: a released worktree is moved, never deleted ---------------------------------------------------------------

IGNORED = ("local.db", ".env.local", "private.cfg", "sub/deeper/local.db", "sub/new/private.cfg",
           "node_modules/p/index.js", "sub/__pycache__/m.pyc")


def test_f01_every_file_is_intact_in_quarantine_and_ignored_files_are_listed():
    box = Box("s48_q_all", tracked=("a/b/c/leaf.txt", "a/donn\u00e9es.txt"))
    for rel in IGNORED:
        box.put(rel)
    moved, res, before = quarantine(box)
    assert snapshot(moved) == before
    assert set(IGNORED) <= set(before) and "a/donn\u00e9es.txt" in before
    missing = [rel for rel in IGNORED if not listed(rel, res["ignored"])]
    assert not missing, (missing, res["ignored"])


def test_f01_all_ignored_files_are_listed_beyond_twenty():
    box = Box("s48_q_many")
    names = [f"f{i:02}.db" for i in range(25)]
    for rel in names:
        box.put(rel)
    moved, res, before = quarantine(box)
    assert sorted(res["ignored"]) == names, res["ignored"]
    assert snapshot(moved) == before


def test_f01_read_only_files_and_folders_and_nested_repository_are_kept():
    box = Box("s48_q_ro")
    box.put("node_modules/p/ro.js")
    box.put("node_modules/dep/index.js")
    assert h.git(box.wt / "node_modules" / "dep", "init", "-q").rc == 0
    for rel in ("sub/deeper/keep.py", "node_modules/p/ro.js", "sub/deeper", ""):
        os.chmod(box.wt / rel, stat.S_IREAD)
    moved, res, before = quarantine(box)
    assert snapshot(moved) == before
    assert not before["sub/deeper/keep.py"][1] and not before["node_modules/p/ro.js"][1]


def test_f01_junction_target_is_untouched():
    box = Box("s48_q_junction")
    outside = h.fresh("s48_outside")
    (outside / "sub").mkdir()
    for f in (outside / "a.txt", outside / "sub" / "b.db"):
        f.write_text("outside\n", encoding="utf-8")
    kept = snapshot(outside)
    box.put("node_modules/p/index.js")
    r = h.run(["cmd", "/c", "mklink", "/J", str(box.wt / "node_modules" / "linked"), str(outside)], box.wt)
    assert r.rc == 0, r.all
    moved, res, before = quarantine(box)
    assert snapshot(outside) == kept
    assert (moved / "node_modules" / "linked" / "a.txt").read_text(encoding="utf-8") == "outside\n"


def test_f01_merged_branch_can_be_deleted_after_quarantine():
    box = Box("s48_q_branch")
    assert h.git(box.main, "branch", "-d", "scratch/x").rc != 0  # held by the worktree before
    moved, res, before = quarantine(box)
    assert res["branch_released"] is True, res
    r = h.git(box.main, "branch", "-d", "scratch/x")
    assert r.rc == 0, r.all
    assert snapshot(moved) == before


def test_f01_dirty_and_unmerged_are_refused_unmoved():
    box = Box("s48_q_dirty")
    (box.wt / "sub" / "deeper" / "keep.py").write_text("x = 2\n", encoding="utf-8")
    refused_unmoved(box, "tracked or untracked changes")
    box = Box("s48_q_untracked")
    box.put("new.txt")
    refused_unmoved(box, "tracked or untracked changes")
    box = Box("s48_q_unmerged")
    h.commit(box.wt, "only_here.py", "y = 1\n", "not merged")
    refused_unmoved(box, "not merged")


def test_f01_unreleased_is_refused_unmoved():
    refused_unmoved(Box("s48_q_owner"), "not created by this session", sid="someone-else")
    refused_unmoved(Box("s48_q_open", harness=True, sprint={
        "id": "S1", "state": "active", "branch": "scratch/x", "tasks": []}), "still open")
    refused_unmoved(Box("s48_q_task", harness=True, sprint={
        "id": "S1", "state": "active", "branch": "other", "tasks": [
            {"id": "T1", "state": "pending", "note": "uses wt"}]}), "still names this folder")
    box = Box("s48_q_detached")
    assert h.git(box.wt, "switch", "-q", "--detach").rc == 0
    refused_unmoved(box, "detached HEAD")


def test_f01_dry_run_moves_nothing():
    box = Box("s48_q_dry", harness=True)
    box.put("local.db")
    before, block = snapshot(box.wt), box.registration()
    rc, res = box.clean("--dry-run")
    assert (rc, res["status"]) == (0, "eligible"), res
    assert snapshot(box.wt) == before and box.registration() == block
    assert not (box.root / "_quarantine").exists()


def test_f01_failed_move_refuses():
    box = Box("s48_q_busy")
    box.put("local.db")
    busy = subprocess.Popen([h.PY, "-I", "-c", "import sys; print('in', flush=True); sys.stdin.readline()"],
                            cwd=str(box.wt), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert busy.stdout.readline().strip() == "in"  # a process standing in the folder blocks its rename
        refused_unmoved(box, "cannot move")
    finally:
        busy.communicate("\n", timeout=60)


def test_f01_quarantine_and_its_children_cannot_be_passed_back():
    box = Box("s48_q_back")
    box.put("local.db")
    moved, res, before = quarantine(box)
    for path in (box.root / "_quarantine", moved):
        for extra in (("--dry-run",), ()):
            rc, again = box.clean(*extra, path=path)
            assert (rc, again["status"]) == (1, "refused") and "direct child" in again["reason"], (path, again)
    assert snapshot(moved) == before and box.quarantined() == [moved]


def test_f01_source_contains_no_deletion_call():
    text = CLEANUP.read_text(encoding="utf-8")
    found = [w for w in ("unlink", "rmdir", "rmtree", "os.remove", "removedirs", "worktree remove",
                         '"worktree", "remove"', "--force") if w in text]
    assert not found, found


# ---- F02: ledger write lock -----------------------------------------------------------------------------------------

def test_f02_refuses_while_another_process_holds_the_ledger_lock():
    box = Box("s48_f02_held", harness=True)
    holder = subprocess.Popen([h.PY, "-I", "-c", HOLDER, str(h.TOOLS / "ledger.py"), str(box.ledger)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=h.base_env())
    try:
        assert holder.stdout.readline().strip() == "held"
        refused_unmoved(box, "locked by a writer")
        assert "\nlocked" not in box.registration()
        assert holder.poll() is None, "the holder must still have held the lock during the cleanup"
    finally:
        holder.communicate("\n", timeout=60)
    assert holder.returncode == 0
    quarantine(box)


def test_f02_writer_cannot_take_the_lock_until_the_move_is_over():
    box = Box("s48_f02_probe", harness=True)
    seen = box.home / "probe.jsonl"
    assert probe_lock(box.main) == "free"  # the probe can succeed
    rc, res = box.clean(probe_out=seen)
    assert (rc, res["status"]) == (0, "quarantined"), res
    rows = [json.loads(x) for x in seen.read_text(encoding="utf-8").splitlines()]
    assert rows == [["lock", "held"], ["unlock", "held"], ["move", "held"], ["switch", "held"]], rows
    assert probe_lock(box.main) == "free"


def test_f02_lock_is_free_after_a_refusal_made_under_the_lock():
    box = Box("s48_f02_refusal", harness=True)
    assert h.git(box.main, "worktree", "lock", str(box.wt)).rc == 0  # refused after the ledger lock has been taken
    refused_unmoved(box, "already locked")
    assert probe_lock(box.main) == "free"


# ---- F03: primary-branch synchronization ----------------------------------------------------------------------------

def test_f03_primary_sync_accepts_only_unscoped_or_full_sprint_requests():
    fx = Fx("s48_f03")
    s46._ok(h.git(fx.repo, "checkout", "-q", "master"))
    tip = h.commit(fx.repo, "m.py", "m = 1\n", "merged on main")
    s46._ok(h.git(fx.repo, "push", "-q", "--no-verify", fx.url, f"{tip}:refs/heads/main"))
    fx.sha = tip
    fx.ledger["approval"]["head"] = tip
    fx.save()
    push = fx.good(branch="master")
    head, base, target = f"HEAD: {tip}\n", f"BASE: {fx.base}\n", f"TARGET: {fx.base}\n"
    sprint = "HARNESS_REVIEW_SCOPE: SPRINT S1\n"
    commit_scope = "HARNESS_REVIEW_SCOPE: COMMIT x\n"
    bad = []
    for label, request in (("unscoped", head), ("full sprint", sprint + head + base + target),
                           ("prose naming the marker", "The HARNESS_REVIEW_SCOPE marker is in the docs.\n" + head)):
        fx.messages(request=request)
        reason = fx.decide(push)
        if reason is not None:
            bad.append((label, reason))
    for label, request in (
            ("commit", commit_scope + head),
            ("bulleted commit", "- " + commit_scope + head),
            ("numbered commit", "1. " + commit_scope + head),
            ("quoted commit", "> " + commit_scope + head),
            ("link commit", "[Review](#review) HARNESS_REVIEW_SCOPE: COMMIT T1\n" + head),
            ("escaped commit", "HARNESS\\_REVIEW\\_SCOPE: COMMIT T1\n" + head),
            ("bold marker commit", "**HARNESS_REVIEW_SCOPE**: COMMIT T1\n" + head),
            ("commit with base and target", commit_scope + head + base + target),
            ("supersede", "HARNESS_REVIEW_SCOPE: SUPERSEDE x\n" + head + base + target),
            ("two sprint scopes", sprint + sprint + head + base + target),
            ("sprint then commit", sprint + commit_scope + head + base + target),
            ("sprint without base and target", sprint + head),
            ("sprint without base", sprint + head + target),
            ("sprint without target", sprint + head + base)):
        fx.messages(request=request)
        reason = fx.decide(push)
        if not reason or "is scoped" not in reason:
            bad.append((label, reason))
    assert not bad, bad


def test_f03_sprint_push_refuses_a_bulleted_commit_scope_beside_the_sprint_scope():
    fx = Fx("s48_f03_sprint")
    fx.allowed()  # the same request without the extra line is accepted
    fx.messages(request=fx.request_text() + "- HARNESS_REVIEW_SCOPE: COMMIT x\n")
    fx.refused("not a full-sprint review of S1")
    fx.messages(request=fx.request_text() + "[Review](#review) HARNESS_REVIEW_SCOPE: COMMIT T1\n")
    fx.refused("not a full-sprint review of S1")


# ---- F04: decorated refusals ----------------------------------------------------------------------------------------

def test_f04_decorated_refusal_beside_a_bare_approve_refuses():
    fx = Fx("s48_f04")
    head = f"HEAD: {fx.sha}\n"
    bad = []
    for line in ("**VERDICT:** REQUEST_CHANGES", "VERDICT: **REVISE**", "- VERDICT: REJECT",
                 "__VERDICT:__ BLOCKED", "VERDICT: NEEDS_WORK", "- REJECT", "- **REJECT**", "1. BLOCKED", "> - VERDICT: REQUEST_CHANGES",
                 "- - VERDICT: REVISE", "> 1. VERDICT: REJECT", "> - REJECT"):
        for reply in (f"APPROVE\n{line}\n{head}", f"{line}\nVERDICT: APPROVE\n{head}"):
            fx.messages(reply=reply)
            reason = fx.decide()
            if not reason or "not a bare APPROVE" not in reason:
                bad.append((reply, reason))
    assert not bad, bad


def test_f04_normal_approve_and_findings_prose_still_allow():
    fx = Fx("s48_f04_ok")
    head = f"HEAD: {fx.sha}\n"
    for reply in (f"VERDICT: APPROVE\n{head}", f"VERDICT: APPROVE\n{head}Findings:\n- Modify the helper later\n"):
        fx.messages(reply=reply)
        fx.allowed()


if __name__ == "__main__":
    raise SystemExit(h.run_all(globals()))
