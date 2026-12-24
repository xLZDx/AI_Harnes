#!/usr/bin/env python3
"""Trusted scratch-folder cleanup (operator 2026-12-11).

Scratch folders under SCRATCH_ROOT are removed at task or sprint close when no other task needs them. Shell gates
keep blocking every recursive force delete; this helper is the one sanctioned way to remove a scratch folder.

Usage:
  python scratch_cleanup.py [--dry-run] <path>                       registered git worktree
  Any other folder is refused and preserved (no exact ownership record); the operator removes it by hand.

Checks, all fail closed:
  1. Containment: the root is fixed in this file and is not a link; the path is literal (no `..`), a direct child of
     the root, not a reparse point, and its physical path equals its lexical path.
  2. Git worktree: `.git` must be a FILE and the folder must be listed by the main repository's `git worktree list`
     (a standalone repository is refused); status must be empty including all untracked files; HEAD must be merged
     into the default branch. No ignored file outside a regenerable cache directory may exist. Removal unlinks only
     the files listed and re-checked beforehand and drops directories with rmdir, so a file created meanwhile stays.
     Git runs with every GIT_* environment variable removed.
Ownership and release come from trusted data, never from arguments alone: a worktree needs a readable Harness
ledger (when the repository has .harness/) with its branch's sprint closed or creation by the calling session
(worktree-policy ledger, CLAUDE_CODE_SESSION_ID), and no open sprint or unfinished task naming it; a detached HEAD is
refused. Malformed or missing ledger data
refuses. The worktree is reserved with `git worktree lock` while everything is re-checked.
Containment: the scratch root and all its parents are held open without delete sharing for the whole run.
Prints one JSON line and appends it to the audit log; exit 0 removed / eligible, 1 refused, 2 partial.
"""
from __future__ import annotations

import atexit
import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _agentio  # noqa: E402 - Harness-owned, installed beside this script

SCRATCH_ROOT = r"D:\tmp\scratch_worktrees"
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}")
AUDIT = Path.home() / ".harness-hooks" / "state" / "scratch_cleanup.jsonl"


def out(status: str, code: int, **extra) -> None:
    line = json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "status": status, **extra}, ensure_ascii=False)
    try:
        AUDIT.parent.mkdir(parents=True, exist_ok=True)
        with open(AUDIT, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    print(line)
    sys.exit(code)


def lstat_or_none(p: str):
    try:
        return os.lstat(p)
    except OSError:
        return None


def is_link(p: str) -> bool:
    """True for a symlink, junction or any reparse point; True also when the entry cannot be inspected."""
    st = lstat_or_none(p)
    if st is None:
        return True
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0)
                                             & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def git(args: list[str], cwd: str) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, encoding="utf-8", errors="surrogateescape", timeout=120, env=env)
        return r.returncode, r.stdout.strip()
    except Exception as exc:  # noqa: BLE001
        return 1, type(exc).__name__


def same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


# Ignored content under these directory names is rebuilt by the tool that made it; any other ignored file is kept.
REGENERABLE_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".dart_tool", "node_modules"}


def valuable_ignored(target: str) -> tuple[bool, str]:
    """(True, path) for the first ignored file outside a regenerable directory; (True, reason) when git cannot say."""
    code, listing = git(["status", "--porcelain", "-z", "--ignored", "--untracked-files=all",
                         "--ignore-submodules=none"], target)
    if code != 0:
        return True, "git status --ignored failed"
    for entry in listing.split("\0"):
        if not entry.startswith("!! "):
            continue
        parts = entry[3:].split("/")  # a directory entry ends with "/", so its last part is empty
        if not REGENERABLE_DIRS & set(parts[:-1]):
            return True, entry[3:][:120]
    return False, ""


def worktree_check(target: str) -> tuple[bool, str, str | None]:
    if not os.path.isfile(os.path.join(target, ".git")):
        return False, "has a .git directory: standalone repository, not a scratch worktree", None
    code, common = git(["rev-parse", "--path-format=absolute", "--git-common-dir"], target)
    if code != 0 or not common:
        return False, "cannot find the main repository", None
    main = str(Path(common).parent)
    code, listing = git(["worktree", "list", "--porcelain"], main)
    paths = [ln[9:] for ln in listing.splitlines() if ln.startswith("worktree ")]
    if code != 0 or not any(same_path(p, target) for p in paths[1:]):
        return False, "not a registered secondary worktree of its repository", main
    code, porcelain = git(["status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"], target)
    if code != 0:
        return False, "git status failed", main
    if porcelain:
        return False, "worktree has tracked or untracked changes", main
    kept, what = valuable_ignored(target)
    if kept:
        return False, f"worktree holds an ignored file that removal would delete: {what}", main
    for ref in ("origin/HEAD", "origin/main", "origin/master", "main", "master"):
        if git(["rev-parse", "--verify", "--quiet", ref], main)[0] == 0:
            if git(["merge-base", "--is-ancestor", "HEAD", ref], target)[0] == 0:
                return True, f"registered, clean and merged into {ref}", main
            return False, f"HEAD is not merged into {ref}", main
    return False, "no default branch found", main


POLICY_LEDGER = Path.home() / ".harness-hooks" / "state" / "worktree_policy" / "scratch.jsonl"


def owner_sid(path: str) -> str | None:
    """Session that created this scratch path, from the worktree-policy ledger (read as data)."""
    sid = None
    try:
        for ln in POLICY_LEDGER.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(ln)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("path"), str) and same_path(row["path"], path):
                sid = str(row.get("sid") or "") or None
    except OSError:
        return None
    return sid


def project_ledger(repo: str) -> dict | None:
    try:
        d = json.loads((Path(repo) / ".harness" / "ledger.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and isinstance(d.get("sprints"), list) else None


class LedgerUnreadable(Exception):
    pass


def still_needed(ledger: dict, needle: str, except_task: str | None = None) -> str | None:
    """Name of an open sprint or unfinished task whose record mentions the folder, else None.
    A malformed sprint or task raises LedgerUnreadable: unknown dependency state never counts as none."""
    low = needle.lower()
    for sp in ledger["sprints"]:
        if not isinstance(sp, dict) or not isinstance(sp.get("tasks"), list) \
                or not isinstance(sp.get("id"), str) or not isinstance(sp.get("state"), str):
            raise LedgerUnreadable("malformed sprint record")
        if sp.get("state") != "closed":
            head = {k: v for k, v in sp.items() if k != "tasks"}
            if low in json.dumps(head, ensure_ascii=False).lower():
                return f"open sprint {sp.get('id')}"
        for t in sp["tasks"]:
            if not isinstance(t, dict) or not isinstance(t.get("id"), str) or not isinstance(t.get("state"), str):
                raise LedgerUnreadable("malformed task record")
            if t.get("id") != except_task and t.get("state") != "done" \
                    and low in json.dumps(t, ensure_ascii=False).lower():
                return f"unfinished task {t.get('id')}"
    return None


def worktree_released(target: str, main_repo: str) -> tuple[bool, str]:
    """Positive release for a registered worktree. Harness-managed repository (has .harness/): the ledger must be
    readable, no open sprint may use the branch, no open sprint or unfinished task may name the folder, and either
    the branch's sprint is closed or the calling session created the worktree. Repository without .harness/: only
    the creating session may remove it. A detached HEAD is refused (its commits may have no durable reference)."""
    code, branch = git(["rev-parse", "--abbrev-ref", "HEAD"], target)
    if code != 0 or not branch:
        return False, "cannot read the worktree branch"
    if branch == "HEAD":
        return False, "detached HEAD: commits may have no branch, remove it by hand after checking"
    name = os.path.basename(target)
    caller = os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
    owner = owner_sid(target)
    by_caller = bool(owner and caller and owner == caller)
    if not os.path.isdir(os.path.join(main_repo, ".harness")):
        return (True, "created by this session (repository has no Harness ledger)") if by_caller else \
            (False, "repository has no Harness ledger and the folder was not created by this session")
    ledger = project_ledger(main_repo)
    if ledger is None:
        return False, "Harness ledger missing or unreadable: dependency state unknown"
    try:
        sprints = [sp for sp in ledger["sprints"] if isinstance(sp, dict) and sp.get("branch") == branch]
        if any(sp.get("state") != "closed" for sp in sprints):
            return False, f"sprint on branch {branch} is still open"
        need = still_needed(ledger, name)
    except LedgerUnreadable as exc:
        return False, f"Harness ledger malformed ({exc}): dependency state unknown"
    if need:
        return False, f"{need} still names this folder"
    if sprints:
        return True, f"sprint on {branch} closed, no open work names it"
    if by_caller:
        return True, "created by this session, no open work names it"
    return False, "no closed sprint for this branch and the folder was not created by this session"


def reserve_ledger(main_repo: str):
    """Take the lock every ledger writer takes (`.harness/ledger.lock`) and keep it until this process exits, so no
    task can start depending on the folder between the last check and the removal. None when it cannot be taken;
    a repository without .harness/ has no such writers."""
    if not os.path.isdir(os.path.join(main_repo, ".harness")):
        return True
    lock = _agentio.file_lock(Path(main_repo) / ".harness" / "ledger", wait=30.0)
    if not lock.__enter__():
        return None
    atexit.register(lock.__exit__, None, None, None)  # out() ends the process with sys.exit
    return lock


def fingerprint(path: str):
    st = lstat_or_none(path)
    return None if st is None else (st.st_size, st.st_mtime_ns, st.st_mode)


def manifest(folder: str) -> dict | None:
    """Every file cleanup may delete, with its state now: tracked files and ignored files inside regenerable
    directories. None when git cannot list them."""
    code, tracked = git(["ls-files", "-z"], folder)
    code2, status = git(["status", "--porcelain", "-z", "--ignored", "--untracked-files=all"], folder)
    if code != 0 or code2 != 0:
        return None
    names = [n for n in tracked.split("\0") if n]
    names += [e[3:] for e in status.split("\0")
              if e.startswith("!! ") and REGENERABLE_DIRS & set(e[3:].split("/")[:-1])]
    return {n: fingerprint(os.path.join(folder, n)) for n in names}


def undeletable(folder: str, files: dict) -> str | None:
    """Something removal cannot take away: a read-only file or folder (attributes are never changed) or a nested
    repository git lists as a directory. Found before the first deletion, so nothing is left half removed."""
    for name, seen in files.items():
        if name.endswith("/") or (seen is not None and stat.S_ISREG(seen[2]) and not seen[2] & stat.S_IWRITE):
            return name[:120]
    if not os.stat(folder).st_mode & stat.S_IWRITE:
        return "the worktree folder itself"
    pending = [folder]
    while pending:
        try:
            entries = [e.path for e in os.scandir(pending.pop())]
        except OSError:
            return "a folder that cannot be listed"
        for path in entries:
            if is_link(path) or not os.path.isdir(path):
                continue
            if not os.stat(path).st_mode & stat.S_IWRITE:
                return os.path.relpath(path, folder)[:120]
            pending.append(path)
    return None


def remove_empty_dirs(folder: str) -> None:
    """rmdir bottom-up: it never removes a directory that still holds something, and a link or junction is removed
    as a link without entering it."""
    try:
        entries = [e.path for e in os.scandir(folder)]
    except OSError:
        return
    for path in entries:
        linked = is_link(path)
        if not linked and os.path.isdir(path):
            remove_empty_dirs(path)
        if linked or os.path.isdir(path):
            try:
                os.rmdir(path)
            except OSError:
                pass


def delete_inspected(folder: str, files: dict) -> list[str]:
    """Unlink each listed file that is still what it was and is not reached through a link, then the empty
    directories. Returns what is left besides the `.git` file; anything that appeared later is in it."""
    real_root = os.path.normcase(os.path.realpath(folder))
    for name, seen in files.items():
        path = os.path.join(folder, name)
        parent = os.path.relpath(os.path.dirname(path), folder)
        if os.path.normcase(os.path.realpath(os.path.dirname(path))) != os.path.normcase(
                os.path.normpath(os.path.join(real_root, parent))):
            continue  # reached through a link or junction: the real file lives elsewhere
        if seen is not None and fingerprint(path) == seen:
            try:
                os.unlink(path)
            except OSError:
                pass  # reported below as left behind
    remove_empty_dirs(folder)
    try:
        return sorted(e.name for e in os.scandir(folder) if e.name != ".git")
    except OSError:
        return ["<unreadable>"]


def restore(aside: str, target: str, main_repo: str, raw: str, reason: str) -> None:
    """Put a worktree that must be kept back where it was; report where it is when that is not possible."""
    if not os.path.exists(target) and git(["worktree", "move", aside, target], main_repo)[0] == 0:
        out("refused", 1, path=raw, reason=reason)
    out("partial", 2, path=raw, left=aside, reason=f"{reason}; kept under the temporary name")


def lock_ancestors(path: str) -> list | None:
    """Hold every ancestor of the scratch root and the root itself without delete sharing for the whole run, so the
    containment checked at the start cannot be changed by renaming or replacing a parent. None if any cannot be held."""
    held = []
    parts = Path(path)
    for p in list(reversed(parts.parents))[1:] + [parts]:  # skip the drive root
        lk = lock_dir(str(p))
        if lk is None or lk[2]:
            for h in held:
                _k32.CloseHandle(h)
            return None
        held.append(lk[0])
    return held


import ctypes  # noqa: E402
from ctypes import wintypes  # noqa: E402

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateFileW.restype = wintypes.HANDLE
_k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                             wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
_INVALID = wintypes.HANDLE(-1).value


class _Info(ctypes.Structure):
    _fields_ = [("attrs", wintypes.DWORD), ("c", wintypes.FILETIME), ("a", wintypes.FILETIME),
                ("w", wintypes.FILETIME), ("vol", wintypes.DWORD), ("size_hi", wintypes.DWORD),
                ("size_lo", wintypes.DWORD), ("links", wintypes.DWORD), ("idx_hi", wintypes.DWORD),
                ("idx_lo", wintypes.DWORD)]


def lock_dir(p: str):
    """Open the directory entry itself (never its reparse target) WITHOUT delete sharing, so no other process can
    rename, delete or replace it while the handle is held. Returns (handle, inode, is_reparse) or None."""
    h = _k32.CreateFileW(p, 0x0001 | 0x0080, 0x1 | 0x2, None, 3, 0x02000000 | 0x00200000, None)
    if h in (None, _INVALID):
        return None
    info = _Info()
    if not _k32.GetFileInformationByHandle(h, ctypes.byref(info)):
        _k32.CloseHandle(h)
        return None
    return h, (info.idx_hi << 32) | info.idx_lo, bool(info.attrs & 0x400)


def main() -> None:
    args = sys.argv[1:]
    dry = "--dry-run" in args
    args = [a for a in args if a != "--dry-run"]
    if len(args) != 1:
        out("refused", 1, reason="give exactly one path")
    raw = args[0]
    root = os.path.normcase(os.path.normpath(SCRATCH_ROOT))
    if is_link(SCRATCH_ROOT) or os.path.normcase(os.path.realpath(SCRATCH_ROOT)) != root:
        out("refused", 1, reason="scratch root is a link or redirected")
    if lock_ancestors(SCRATCH_ROOT) is None:  # handles stay open until the process exits
        out("refused", 1, reason="cannot hold the scratch root and its parents against change")
    if not os.path.isabs(raw) or re.search(r"(^|[\\/])\.\.?([\\/]|$)", raw):
        out("refused", 1, reason="path must be absolute and literal (no . or ..)")
    target = os.path.normcase(os.path.normpath(raw))
    parent, name = os.path.split(target)
    if parent != root or not NAME_RE.fullmatch(name):
        out("refused", 1, reason="path must be a direct child of the scratch root with a plain name")
    if not os.path.isdir(target):
        out("refused", 1, reason="folder does not exist")
    if is_link(target) or os.path.normcase(os.path.realpath(target)) != target:
        out("refused", 1, reason="folder is a link or resolves outside the scratch root")

    if os.path.exists(os.path.join(target, ".git")):
        ok, why, main_repo = worktree_check(target)
        if ok:
            rel, rel_why = worktree_released(target, main_repo)
            ok, why = rel, (f"{why}; {rel_why}" if rel else rel_why)
        if not ok:
            out("refused", 1, path=raw, reason=why)
        if dry:
            out("eligible", 0, path=raw, reason=why)
        reservation = reserve_ledger(main_repo)
        if reservation is None:
            out("refused", 1, path=raw, reason="the Harness ledger is locked by a writer; try again")
        if git(["worktree", "lock", "--reason", "scratch_cleanup", target], main_repo)[0] != 0:
            out("refused", 1, path=raw, reason="could not reserve the worktree (already locked by someone)")
        ok2, why2, _ = worktree_check(target)
        rel2, rel_why2 = worktree_released(target, main_repo) if ok2 else (False, why2)
        git(["worktree", "unlock", target], main_repo)
        if not (ok2 and rel2):
            out("refused", 1, path=raw, reason=f"changed while reserved: {rel_why2}")
        # `git worktree remove` deletes whatever is in the folder, including an ignored file created a moment ago,
        # so it never runs on a folder with content. Only the files listed here are unlinked; directories go with
        # rmdir. The list is taken before the last check, so a later change is either seen there or keeps the file.
        aside = os.path.join(root, f"removing-{uuid.uuid4().hex}")
        if git(["worktree", "move", target, aside], main_repo)[0] != 0:
            out("refused", 1, path=raw, reason="cannot move the worktree aside (in use or locked)")
        files = manifest(aside)
        ok3, why3, _ = worktree_check(aside)
        if files is None or not ok3:
            restore(aside, target, main_repo, raw, f"changed before removal: {why3}")
        stuck = undeletable(aside, files)
        if stuck:
            restore(aside, target, main_repo, raw, f"read-only file or nested repository, nothing removed: {stuck}")
        left = delete_inspected(aside, files)
        if left:
            restore(aside, target, main_repo, raw, "content appeared, changed or could not be deleted and is kept "
                    f"({', '.join(left)[:200]}); files already removed are committed on the branch")
        try:
            os.unlink(os.path.join(aside, ".git"))
            os.rmdir(aside)
        except OSError:
            out("partial", 2, path=raw, left=aside, reason="the emptied folder could not be removed")
        if git(["worktree", "remove", aside], main_repo)[0] != 0:  # the folder is gone: drops its registration
            out("partial", 2, path=raw, reason="folder removed but its worktree registration remains")
        out("removed", 0, path=raw, reason=why)

    # Safe fallback (GPT-PM round 5, 2026-12-11): no exact ownership registry exists for folders that are not git
    # worktrees, so they are preserved and reported; the operator removes them by hand.
    out("refused", 1, path=raw, reason="not a registered git worktree: no exact ownership record, folder preserved; "
        "the operator removes it by hand")

if __name__ == "__main__":
    main()
