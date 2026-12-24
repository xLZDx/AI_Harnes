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

# argv: cleanup source, temp scratch root, probe output file ("" = no probe), lock-probe source, race mode ("" = none), cleanup args
RUNNER = r"""
import importlib.util, json, os, subprocess, sys
src, root, probe_out, probe_src, mode = sys.argv[1:6]
spec = importlib.util.spec_from_file_location("scratch_cleanup_s48", src)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.SCRATCH_ROOT = root
if probe_out:
    real = m.git
    def wrapped(args, cwd):
        if args[:2] in (["worktree", "lock"], ["worktree", "unlock"], ["worktree", "move"],
                        ["worktree", "remove"]):
            r = subprocess.run([sys.executable, "-I", "-c", probe_src, cwd], capture_output=True, text=True)
            with open(probe_out, "a", encoding="utf-8") as fh:
                fh.write(json.dumps([args[1], r.stdout.strip()]) + "\n")
        return real(args, cwd)
    m.git = wrapped
def late(folder):
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "late.db"), "w", encoding="utf-8") as fh:
        fh.write("late\n")
if mode:
    inner, old = m.git, []
    def racing(args, cwd):
        if args[:2] == ["worktree", "unlock"]:
            old.append(args[2])
        if args[:2] == ["worktree", "remove"] and mode == "old-path":
            late(old[0])
        res = inner(args, cwd)
        if args[:2] == ["worktree", "unlock"] and mode == "before-move":
            late(args[2])
        if args[:2] == ["worktree", "move"] and mode == "no-way-back" and args[2] == old[0]:
            late(args[3])
            os.mkdir(old[0])
        return res
    m.git = racing
if mode.startswith("after-check:"):
    rel = mode.split(":", 1)[1]
    real_check = m.worktree_check
    def checked(folder):
        res = real_check(folder)
        if res[0] and os.path.basename(folder).startswith("removing-"):
            f = os.path.join(folder, *rel.split("/"))
            os.makedirs(os.path.dirname(f), exist_ok=True)
            with open(f, "w", encoding="utf-8") as fh:
                fh.write("written after the check\n")
        return res
    m.worktree_check = checked
sys.argv = [src, *sys.argv[6:]]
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

    def __init__(self, name, harness=False, tracked=()):
        self.main = h.mk_repo(name + "_main")
        h.commit(self.main, ".gitignore", "*.db\n.env*\nnode_modules/\n__pycache__/\n", "ignore rules")
        h.commit(self.main, "sub/deeper/keep.py", "x = 1\n", "nested folder")
        for rel in tracked:
            h.commit(self.main, rel, "tracked\n", "tracked file")
        (self.main / ".git" / "info" / "exclude").write_text(".harness/\nprivate.cfg\nnode_modules\n.dart_tool\n", encoding="utf-8")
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
                {"id": "S1", "state": "closed", "branch": "scratch/x", "tasks": []}]}), encoding="utf-8")

    def put(self, rel):
        f = self.wt / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("precious\n", encoding="utf-8")
        return f

    def clean(self, *extra, probe_out="", mode=""):
        r = h.run([h.PY, "-I", "-c", RUNNER, str(CLEANUP), str(self.root), str(probe_out), PROBE, mode, *extra,
                   str(self.wt)], self.main,
                  {"CLAUDE_CODE_SESSION_ID": SID, "USERPROFILE": str(self.home), "HOME": str(self.home),
                   "PYTHONDONTWRITEBYTECODE": "1"})
        assert r.out.strip(), r.all
        return r.rc, json.loads(r.out.strip().splitlines()[-1])

    def registration(self):
        """The porcelain block of the worktree, or None when it is no longer registered."""
        listing = h.git(self.main, "worktree", "list", "--porcelain").out
        for block in listing.split("\n\n"):
            if block.startswith("worktree ") and Path(block.splitlines()[0][9:]).resolve() == self.wt:
                return block
        return None


def probe_lock(main):
    return h.run([h.PY, "-I", "-c", PROBE, str(main)], main).out.strip()


# ---- F01: ignored files ---------------------------------------------------------------------------------------------

def test_f01_ignored_file_refuses_and_preserves_the_worktree():
    bad = []
    for rel in ("local.db", ".env.local", "private.cfg", "sub/deeper/local.db", "sub/new/private.cfg"):
        box = Box("s48_f01")
        kept = box.put(rel)
        assert h.git(box.wt, "status", "--porcelain", "--untracked-files=all").out == "", rel  # really ignored
        for extra in (("--dry-run",), ()):
            rc, res = box.clean(*extra)
            if not (rc == 1 and res["status"] == "refused" and "ignored file" in res["reason"]
                    and kept.is_file() and kept.read_text(encoding="utf-8") == "precious\n" and box.registration()):
                bad.append((rel, extra, rc, res, kept.is_file()))
                break
    assert not bad, bad


def test_f01_only_regenerable_ignored_content_does_not_block():
    box = Box("s48_f01_regen")
    for rel in ("__pycache__/a.cpython-314.pyc", "sub/deeper/__pycache__/local.db", "node_modules/p/index.js",
                "sub/node_modules/p/.env",
                ".dart_tool/cache.db", "sub/.dart_tool/x/local.db"):
        box.put(rel)
    rc, res = box.clean()
    assert (rc, res["status"]) == (0, "removed"), res
    assert not box.wt.exists() and box.registration() is None


def test_f01_one_valuable_file_beside_regenerable_content_still_blocks():
    box = Box("s48_f01_mixed")
    box.put("node_modules/p/index.js")
    kept = box.put("sub/local.db")
    rc, res = box.clean()
    assert (rc, res["status"]) == (1, "refused") and "sub/local.db" in res["reason"], res
    assert kept.is_file() and (box.wt / "node_modules" / "p" / "index.js").is_file()


def test_f01a_ignored_file_named_like_a_regenerable_folder_is_preserved():
    bad = []
    for rel in ("node_modules", ".dart_tool", "sub/deeper/node_modules", "sub/.dart_tool"):
        box = Box("s48_f01a")
        kept = box.put(rel)
        assert h.git(box.wt, "status", "--porcelain", "--untracked-files=all").out == "", rel
        rc, res = box.clean()
        if not (rc == 1 and "ignored file" in res["reason"] and kept.is_file() and box.registration()):
            bad.append((rel, rc, res, kept.is_file()))
    assert not bad, bad


def _leftovers(box):
    return sorted(p.name for p in box.root.iterdir() if p.name.startswith("removing-"))


def test_f01b_file_written_before_the_move_refuses_and_is_preserved_in_place():
    box = Box("s48_f01b_late")
    rc, res = box.clean(mode="before-move")
    assert (rc, res["status"]) == (1, "refused") and "late.db" in res["reason"], res
    assert (box.wt / "late.db").read_text(encoding="utf-8") == "late\n"
    assert (box.wt / "sub" / "deeper" / "keep.py").is_file() and box.registration() and not _leftovers(box)
    assert "\nlocked" not in box.registration()


def test_f01b_file_written_to_the_old_path_after_the_move_survives():
    box = Box("s48_f01b_old")
    rc, res = box.clean(mode="old-path")
    assert (rc, res["status"]) == (0, "removed"), res
    assert (box.wt / "late.db").read_text(encoding="utf-8") == "late\n"
    assert box.registration() is None and not _leftovers(box)


def test_f01b_failed_move_refuses_without_deleting():
    box = Box("s48_f01b_busy")
    busy = subprocess.Popen([h.PY, "-I", "-c", "import sys; print('in', flush=True); sys.stdin.readline()"],
                            cwd=str(box.wt), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert busy.stdout.readline().strip() == "in"  # a process standing in the folder blocks its rename
        rc, res = box.clean()
    finally:
        busy.communicate("\n", timeout=60)
    assert (rc, res["status"]) == (1, "refused") and "cannot move" in res["reason"], res
    assert (box.wt / "sub" / "deeper" / "keep.py").is_file() and (box.wt / ".git").is_file()
    assert box.registration() and not _leftovers(box)


def test_f01b_when_the_old_path_is_taken_the_folder_is_kept_and_named():
    box = Box("s48_f01b_stuck")
    rc, res = box.clean(mode="no-way-back")
    assert (rc, res["status"]) == (2, "partial"), res
    aside = Path(res["left"])
    assert aside.parent == box.root and aside.name.startswith("removing-"), res
    assert (aside / "late.db").is_file() and (aside / "sub" / "deeper" / "keep.py").is_file()


# ---- F01: changes made after the last check of the moved folder -----------------------------------------------------

def _written_after_check_survives(rel):
    box = Box("s48_after")
    box.put("node_modules/p/index.js")
    rc, res = box.clean(mode="after-check:" + rel)
    assert rc != 0 and res["status"] in ("refused", "partial"), res
    where = Path(res["left"]) if "left" in res else box.wt
    assert (where / rel).read_text(encoding="utf-8") == "written after the check\n", res
    assert (where / ".git").is_file(), res


def test_f01c_ignored_file_written_after_the_check_survives():
    _written_after_check_survives("late.db")


def test_f01c_untracked_file_written_after_the_check_survives():
    _written_after_check_survives("new.txt")


def test_f01c_file_in_a_new_folder_written_after_the_check_survives():
    _written_after_check_survives("fresh/dir/late.txt")


def test_f01c_new_file_in_node_modules_written_after_the_check_survives():
    _written_after_check_survives("node_modules/p/late.js")


def test_f01c_tracked_file_modified_after_the_check_keeps_its_new_content():
    _written_after_check_survives("sub/deeper/keep.py")


def test_f01c_full_removal_of_nested_non_ascii_and_regenerable_content():
    box = Box("s48_full", tracked=("a/b/c/d/leaf.txt", "a/b/donn\u00e9es-\u0444\u0430\u0439\u043b.txt"))
    for rel in ("__pycache__/m.cpython-314.pyc", "a/b/__pycache__/n.pyc", "node_modules/p/lib/index.js",
                "a/node_modules/\u00fc.js"):
        box.put(rel)
    assert (box.wt / "a" / "b" / "donn\u00e9es-\u0444\u0430\u0439\u043b.txt").is_file()
    rc, res = box.clean()
    assert (rc, res["status"]) == (0, "removed"), res
    assert not box.wt.exists() and list(box.root.iterdir()) == [], list(box.root.iterdir())
    listing = h.git(box.main, "worktree", "list", "--porcelain").out
    assert listing.count("worktree ") == 1 and box.registration() is None, listing


def test_f01c_junction_in_node_modules_leaves_the_outside_folder_untouched():
    box = Box("s48_junction")
    outside = h.fresh("s48_outside")
    (outside / "sub").mkdir()
    files = [outside / "a.txt", outside / "sub" / "b.db"]
    for f in files:
        f.write_text("outside\n", encoding="utf-8")
    box.put("node_modules/p/index.js")
    link = box.wt / "node_modules" / "linked"
    r = h.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], box.wt)
    assert r.rc == 0 and (link / "a.txt").is_file(), r.all
    rc, res = box.clean()
    assert all(f.is_file() and f.read_text(encoding="utf-8") == "outside\n" for f in files), res
    assert (rc, res["status"]) == (0, "removed") and not box.wt.exists(), res


# ---- F01: entries that cannot be unlinked are found before anything is deleted ---------------------------------------

def _snapshot(box):
    files = {p.relative_to(box.wt).as_posix(): p.read_bytes() for p in box.wt.rglob("*") if p.is_file()}
    status = h.git(box.wt, "status", "--porcelain", "--ignored", "--untracked-files=all")
    assert status.rc == 0, status.all
    return files, status.out


def _refused_with_nothing_removed(box):
    before = _snapshot(box)
    rc, res = box.clean()
    assert (rc, res["status"]) == (1, "refused") and "nothing removed" in res["reason"], res
    assert _snapshot(box) == before, res
    assert box.registration() and "\nlocked" not in box.registration() and not _leftovers(box), res


def _read_only_refuses_then_is_removed(rel, ignored):
    box = Box("s48_ro")
    box.put("node_modules/p/index.js")
    if ignored:
        box.put(rel)
    os.chmod(box.wt / rel, stat.S_IREAD)
    _refused_with_nothing_removed(box)
    assert not (box.wt / rel).stat().st_mode & stat.S_IWRITE, "cleanup must not change attributes"
    os.chmod(box.wt / rel, stat.S_IREAD | stat.S_IWRITE)
    rc, res = box.clean()
    assert (rc, res["status"]) == (0, "removed"), res
    assert not box.wt.exists() and box.registration() is None and not _leftovers(box)


def test_f01d_read_only_tracked_file_refuses_before_any_deletion():
    _read_only_refuses_then_is_removed("sub/deeper/keep.py", ignored=False)


def test_f01d_read_only_file_in_node_modules_refuses_before_any_deletion():
    _read_only_refuses_then_is_removed("node_modules/p/ro.js", ignored=True)


def test_f01d_nested_repository_in_node_modules_refuses_before_any_deletion():
    box = Box("s48_nested")
    box.put("node_modules/dep/index.js")
    box.put("node_modules/p/index.js")
    r = h.git(box.wt / "node_modules" / "dep", "init", "-q")
    assert r.rc == 0, r.all
    _refused_with_nothing_removed(box)


def test_f01d_read_only_folder_refuses_before_any_deletion():
    box = Box("s48_rodir")
    box.put("node_modules/p/index.js")
    folder = box.wt / "sub" / "deeper"
    os.chmod(folder, stat.S_IREAD)
    _refused_with_nothing_removed(box)
    assert not folder.stat().st_mode & stat.S_IWRITE, "cleanup must not change attributes"
    os.chmod(folder, stat.S_IREAD | stat.S_IWRITE)
    rc, res = box.clean()
    assert (rc, res["status"]) == (0, "removed"), res
    assert not box.wt.exists() and box.registration() is None and not _leftovers(box)


def test_f01d_read_only_top_folder_refuses_before_any_deletion():
    box = Box("s48_rootro")
    box.put("node_modules/p/index.js")
    os.chmod(box.wt, stat.S_IREAD)
    _refused_with_nothing_removed(box)
    assert not box.wt.stat().st_mode & stat.S_IWRITE, "cleanup must not change attributes"
    os.chmod(box.wt, stat.S_IREAD | stat.S_IWRITE)
    rc, res = box.clean()
    assert (rc, res["status"]) == (0, "removed"), res
    assert not box.wt.exists() and box.registration() is None and not _leftovers(box)


# ---- F02: ledger write lock -----------------------------------------------------------------------------------------

def test_f02_refuses_while_another_process_holds_the_ledger_lock():
    box = Box("s48_f02_held", harness=True)
    holder = subprocess.Popen([h.PY, "-I", "-c", HOLDER, str(h.TOOLS / "ledger.py"), str(box.ledger)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=h.base_env())
    try:
        assert holder.stdout.readline().strip() == "held"
        rc, res = box.clean()
        assert (rc, res["status"]) == (1, "refused") and "locked by a writer" in res["reason"], res
        block = box.registration()
        assert box.wt.is_dir() and block and "\nlocked" not in block, block
        assert holder.poll() is None, "the holder must still have held the lock during the cleanup"
    finally:
        holder.communicate("\n", timeout=60)
    assert holder.returncode == 0
    rc, res = box.clean()  # the same folder is removable once the writer is gone
    assert (rc, res["status"]) == (0, "removed"), res


def test_f02_writer_cannot_take_the_lock_until_removal_is_over():
    box = Box("s48_f02_probe", harness=True)
    seen = box.home / "probe.jsonl"
    assert probe_lock(box.main) == "free"  # the probe can succeed
    rc, res = box.clean(probe_out=seen)
    assert (rc, res["status"]) == (0, "removed"), res
    rows = [json.loads(x) for x in seen.read_text(encoding="utf-8").splitlines()]
    assert rows == [["lock", "held"], ["unlock", "held"], ["move", "held"], ["remove", "held"]], rows
    assert probe_lock(box.main) == "free"


def test_f02_lock_is_free_after_a_refusal_made_under_the_lock():
    box = Box("s48_f02_refusal", harness=True)
    r = h.git(box.main, "worktree", "lock", str(box.wt))  # refused after the ledger lock has been taken
    assert r.rc == 0, r.all
    rc, res = box.clean()
    assert (rc, res["status"]) == (1, "refused") and "already locked" in res["reason"], res
    assert box.wt.is_dir() and probe_lock(box.main) == "free"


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
