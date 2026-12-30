#!/usr/bin/env python3
"""Worktree policy hook (operator 2026-10-21): NO LOCAL WORKTREES. One script, three events.

  PreToolUse (Bash|PowerShell): `git worktree add` is DENIED, except a temporary scratch worktree whose path is under
      SCRATCH_ROOT (default D:\\tmp\\scratch_worktrees). Allowed scratch worktrees are registered in a ledger with the
      creating session, path and starting HEAD. Commands that run on a remote host (ssh ...) are not covered.
  Stop: a registered scratch worktree created by THIS session whose branch has own commits and is already merged into
      the default branch must be removed before the turn ends (blocks once per message).
  UserPromptSubmit: non-blocking reminder about scratch worktrees (any session) that are merged or older than 24 h,
      in Claude Code given once per session, again after a context compaction, when its text changes and when it comes
      back after having nothing to report; in Codex given on every prompt.

Removal itself stays with the assistant, after the checks in CLAUDE.md section 9 (merged, clean incl. ignored, no process
in the folder, no junctions). This hook never deletes anything.
Claude Code and Codex (shell calls via _agentio; Codex has the same Stop / UserPromptSubmit events).
State lives under _agentio.state_dir("worktree_policy"); scratch root defaults to a sibling "scratch_worktrees"
folder there (override: CLAUDE_WORKTREE_SCRATCH_ROOT, CLAUDE_WORKTREE_POLICY_STATE).
Kill switch: CLAUDE_WORKTREE_POLICY=off. Stdlib only. Blocking only for `git worktree add` and the merged-but-present Stop check.
"""
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _agentio as agentio  # noqa: E402

STATE = Path(os.environ.get("CLAUDE_WORKTREE_POLICY_STATE") or agentio.state_dir("worktree_policy"))
# Set CLAUDE_WORKTREE_SCRATCH_ROOT to put scratch worktrees elsewhere (for example a short path on another drive).
SCRATCH_ROOT = os.environ.get("CLAUDE_WORKTREE_SCRATCH_ROOT") or str(STATE.parent / "scratch_worktrees")
LEDGER = STATE / "scratch.jsonl"
ADD_RE = re.compile(r"\bgit\b(?P<pre>[^;&|\n]*?)\bworktree\s+add\b(?P<rest>[^;&|\n]*)", re.I)
OPT_WITH_VALUE = {"-b", "-B", "--reason"}


def norm(p):
    p = str(p).strip().strip("\"'")
    m = re.match(r"^/([a-zA-Z])/(.*)$", p)          # git-bash style /d/tmp/x
    if m:
        p = f"{m.group(1).upper()}:/{m.group(2)}"
    return os.path.normcase(os.path.normpath(p))


def under(path, root):
    path, root = norm(path), norm(root)
    return path == root or path.startswith(root + os.sep)


def parse_add(cmd, cwd):
    """Return (target_path or None, found) for the first `git worktree add` in cmd."""
    m = ADD_RE.search(cmd)
    if not m:
        return None, False
    base = cwd or ""
    c = re.search(r"(?:^|\s)-C\s+(\"[^\"]+\"|'[^']+'|\S+)", m.group("pre"))
    if c:
        cdir = c.group(1).strip("\"'")
        base = cdir if os.path.isabs(cdir) or re.match(r"^/[a-zA-Z]/", cdir) else os.path.join(base, cdir)
    toks = re.findall(r"\"[^\"]+\"|'[^']+'|\S+", m.group("rest"))
    i = 0
    while i < len(toks):
        t = toks[i]
        if t in OPT_WITH_VALUE:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        target = t.strip("\"'")
        if os.path.isabs(target) or re.match(r"^/[a-zA-Z]/", target):
            return target, True
        return (os.path.join(base, target) if base else None), True
    return None, True


def git(args, cwd=None, timeout=20):
    try:
        r = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip()
    except Exception:
        return 127, ""  # never 1: for merge-base and rev-parse that would read as an answer


SKIPPED_LINES = 0  # corrupt ledger lines seen by the last ledger_rows() call


def ledger_rows():
    """Read the JSONL ledger; a corrupt line is skipped and counted, later entries are still read."""
    global SKIPPED_LINES
    rows = []
    skipped = 0
    try:
        for ln in LEDGER.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                row = json.loads(ln)
            except ValueError:
                skipped += 1
                continue
            if isinstance(row, dict):
                rows.append(row)
            else:
                skipped += 1
    except Exception:
        pass
    SKIPPED_LINES = skipped
    return rows


def ledger_add(row):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        row["ts"] = datetime.now(timezone.utc).isoformat()
        with LEDGER.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ---- which worktrees are merged ----------------------------------------------------------------------------------
# HEAD, the refs and the creation commit are read from the git files; anything unusual is asked from git. Whether one
# full commit sha is an ancestor of another never changes, so that answer is cached.
# Limit of the git steps of the check (state, merge, status), not of the whole hook; the hook is killed at 30 s.
TIME_BUDGET_S = 12.0
ANCESTOR_CACHE = STATE / "ancestor.json"
ANCESTOR_CACHE_KEPT = 1000
SHA_RE = agentio.SHA_RE
Unusual = agentio.GitUnusual
read_text, git_dirs, ref_sha = agentio.read_git_file, agentio.git_dirs, agentio.git_ref_sha


class OutOfTime(Exception):
    pass


class GitFailed(Exception):
    pass


NO_TIME, NO_GIT, NO_REFLOG = "time limit reached", "git failed", "its creation commit cannot be read"
NO_ACCESS = "the folder cannot be inspected"


def bounded_git(args, cwd, deadline):
    left = deadline - time.monotonic()
    if left < 0.2:
        raise OutOfTime
    rc, out = git(args, cwd=cwd, timeout=min(left, 20))
    if rc != 0 and time.monotonic() >= deadline:
        raise OutOfTime
    return rc, out


def created_at(gitdir):
    """The commit the worktree was created at: the first entry of its own HEAD reflog; None when that is unknown."""
    try:
        with (gitdir / "logs" / "HEAD").open("rb") as fh:
            parts = fh.readline().decode("ascii", "replace").split()
    except OSError:
        return None
    if len(parts) < 2 or parts[0].strip("0") or not SHA_RE.fullmatch(parts[1]):
        return None  # the creation entry has expired or the file is damaged
    return parts[1]


# full names: a short name such as origin/main could also be a tag
DEFAULT_REFS = ("refs/remotes/origin/main", "refs/remotes/origin/master", "refs/heads/main", "refs/heads/master")


def read_state(path):
    """(HEAD, creation commit or None, default branch commit, common git dir) from the files; None = nothing to merge."""
    if any(k in os.environ for k in agentio.GIT_OVERRIDES):
        raise Unusual
    dirs = git_dirs(path)
    if not dirs:
        return None
    gitdir, common = dirs
    head = read_text(gitdir / "HEAD")
    if head and head.startswith("ref: "):
        head = ref_sha(common, head[5:])
    elif not head or not SHA_RE.fullmatch(head):
        raise Unusual
    if not head:
        return None
    origin = read_text(common / "refs" / "remotes" / "origin" / "HEAD") or ""
    for full in ([origin[5:]] if origin.startswith("ref: ") else DEFAULT_REFS):
        sha = ref_sha(common, full)
        if sha:
            return head, created_at(gitdir), sha, str(common)
    return None


def git_state(path, deadline):
    """read_state() asked from git."""
    rc, head = bounded_git(["rev-parse", "HEAD"], path, deadline)
    if rc != 0 or not head:
        raise GitFailed
    rc, ref = bounded_git(["symbolic-ref", "-q", "refs/remotes/origin/HEAD"], path, deadline)
    if rc not in (0, 1):
        raise GitFailed
    sha = ""
    for full in ([ref] if rc == 0 and ref else DEFAULT_REFS):
        rc, sha = bounded_git(["rev-parse", "--verify", "-q", full + "^{commit}"], path, deadline)
        if rc not in (0, 1):
            raise GitFailed
        if rc == 0 and sha:
            break
        sha = ""
    rc, dirs = bounded_git(["rev-parse", "--absolute-git-dir", "--git-common-dir"], path, deadline)
    lines = dirs.splitlines()
    if rc != 0 or len(lines) != 2:
        raise GitFailed
    if not sha:
        return None
    common = os.path.normpath(os.path.join(path, lines[1]))
    return head, created_at(Path(lines[0])), sha, common


def load_ancestors():
    try:
        data = json.loads(ANCESTOR_CACHE.read_text(encoding="utf-8"))
        return {k: v for k, v in data.items() if isinstance(v, bool)}
    except Exception:
        return {}


def cacheable(common):
    """False when an ancestor answer can change for the same pair of commits: shallow clone, grafts, replace refs."""
    if any(k in os.environ for k in ("GIT_REPLACE_REF_BASE", "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE")):
        return False
    common = Path(common)
    try:
        for name in ("shallow", "info/grafts"):
            try:
                os.stat(common / name)
                return False
            except FileNotFoundError:
                pass
        try:
            if any(files for _, _, files in os.walk(common / "refs" / "replace")):
                return False
        except OSError:
            return False
        return " refs/replace/" not in (read_text(common / "packed-refs") or "")
    except (OSError, Unusual):
        return False


def ancestors(queries, deadline):
    """{(common, head, base): bool} for the queries answered in time; at most one git process per (common, base)."""
    cache = load_ancestors()
    result, missing, new = {}, {}, {}
    usable = {}
    for common, head, base in queries:
        if common not in usable:
            usable[common] = cacheable(common)
        hit = cache.get(f"{os.path.normcase(common)}|{head}|{base}") if usable[common] else None
        if hit is None:
            missing.setdefault((common, base), set()).add(head)
        else:
            result[(common, head, base)] = hit
    for (common, base), heads in missing.items():
        answers = {}
        try:
            heads = sorted(heads)
            rc, out = bounded_git(["rev-list", *heads, "^" + base, "--"], common, deadline)
            if rc == 0:
                unmerged = set(out.split())
                answers = {h: h not in unmerged for h in heads}
            else:  # one unknown commit fails the whole list: ask one by one
                for h in heads:
                    rc = bounded_git(["merge-base", "--is-ancestor", h, base], common, deadline)[0]
                    if rc in (0, 1) and time.monotonic() < deadline:
                        answers[h] = rc == 0
        except OutOfTime:
            pass
        for h, merged in answers.items():
            result[(common, h, base)] = merged
            if usable[common]:
                new[f"{os.path.normcase(common)}|{h}|{base}"] = merged
    if new:
        try:
            merged_cache = {**load_ancestors(), **new}
            agentio.atomic_write_text(ANCESTOR_CACHE, json.dumps(dict(list(merged_cache.items())[-ANCESTOR_CACHE_KEPT:])))
        except OSError:
            pass
    return result


def folder_state(path):
    """"present", "absent" or "denied": os.path.isdir() answers False also when access is refused."""
    try:
        if not stat.S_ISDIR(os.stat(path).st_mode):
            return "absent"
        os.stat(os.path.join(path, ".git"))
    except (FileNotFoundError, NotADirectoryError):
        return "present" if os.path.isdir(path) else "absent"
    except (OSError, ValueError):
        return "denied"
    return "present"


def merged_rows(rows, on_stop, deadline):
    """(rows whose worktree still exists, has own commits and is already in the default branch;
    {path: why} for those that could not be judged).
    Own commits: HEAD differs from the commit the worktree was created at. When that is unknown the Stop event does not
    call it merged, and the reminder compares with the HEAD recorded in the ledger."""
    states, unchecked, candidates, no_reflog = {}, {}, [], []
    for row in rows:
        path = row.get("path")
        found = folder_state(path) if path else "absent"
        if found == "denied":
            unchecked[path] = NO_ACCESS
        if found != "present":
            continue
        if path not in states:
            try:
                if time.monotonic() >= deadline:
                    raise OutOfTime
                try:
                    states[path] = read_state(path)
                except Unusual:
                    states[path] = git_state(path, deadline)
            except OutOfTime:
                states[path] = None
                unchecked[path] = NO_TIME
            except GitFailed:
                states[path] = None
                unchecked[path] = NO_GIT
        if not states[path]:
            continue
        head, created, base, common = states[path]
        if created is None:
            if on_stop:
                no_reflog.append((row, (common, head, base)))  # unknown, when it is in the default branch at all
                continue
            created = row.get("start_head")
        if head != created:
            candidates.append((row, (common, head, base)))
    answers = ancestors(dict.fromkeys(q for _, q in candidates + no_reflog), deadline)
    for r, q in candidates + no_reflog:
        if q not in answers:
            unchecked[r["path"]] = NO_TIME if time.monotonic() >= deadline - 0.2 else NO_GIT
    unchecked.update((r["path"], NO_REFLOG) for r, q in no_reflog if answers.get(q))
    return [r for r, q in candidates if answers.get(q)], unchecked


def tree_state(path, deadline):
    """("clean" | "dirty" | "unknown", why unknown): tracked or unignored changes in the worktree."""
    try:
        rc, out = bounded_git(["--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"],
                              path, deadline)
    except OutOfTime:
        return "unknown", NO_TIME
    if rc != 0:
        return "unknown", NO_GIT
    return ("dirty" if out else "clean"), ""


def deny(msg):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": msg}}, ensure_ascii=False))
    sys.exit(0)


DENY_MSG = """NO LOCAL WORKTREES (operator 2026-10-21, CLAUDE.md section 9): `git worktree add` is not allowed here.
Work in the project's own checkout on a branch. If a TEMPORARY scratch worktree is really needed, create it under
%s (e.g. %s\\<short-name>). It is registered, and after its branch is merged it MUST be removed (this session will be
stopped from finishing until it is). Remote hosts (ssh) are not covered by this rule.
Reason for this denial: %s"""


def pre(data):
    cmd = agentio.shell_command(data)
    if not cmd or not ADD_RE.search(cmd):
        return
    if re.match(r"^\s*ssh\b", cmd):
        return
    target, _ = parse_add(cmd, data.get("cwd"))
    if target is None:
        deny(DENY_MSG % (SCRATCH_ROOT, SCRATCH_ROOT, "the target path could not be determined; use an absolute path"))
    if not under(target, SCRATCH_ROOT):
        deny(DENY_MSG % (SCRATCH_ROOT, SCRATCH_ROOT, f"target {target} is outside the scratch root"))
    rc, head = git(["rev-parse", "HEAD"], cwd=data.get("cwd"))
    ledger_add({"sid": str(data.get("session_id")), "path": norm(target), "start_head": head if rc == 0 else "",
                "cmd": cmd[:200]})


STOP_MSG = """Scratch worktree already merged but still present (operator rule 2026-10-21: a temporary worktree MUST be
removed after its merge): %s
Remove it now without asking (operator 2026-11-15). This message is a snapshot: right before the removal check again
that the branch is merged and that no tracked or unignored change is left (ignored build output may stay), no running
process has that folder as cwd, no junctions point outside it. Prefer `python ~/.claude/hooks/scratch_cleanup.py <path>`
for each path: it checks again and moves the folder to the _quarantine subfolder, deleting nothing; run
`git branch -d <branch>` only when it answers branch_released true. Ask the operator only if a check fails. The main
branch (main/master) is never deleted."""


def warn_stop(data, note):
    """A visible, non-blocking message."""
    if not note:
        return
    if agentio.client(data) == "codex":
        sys.stderr.write(note + "\n")
    else:
        print(json.dumps({"systemMessage": note}, ensure_ascii=False))


def stop(data):
    if data.get("agent_type") or data.get("stop_hook_active"):
        return
    sid = str(data.get("session_id"))
    deadline = time.monotonic() + TIME_BUDGET_S
    merged, unknown = merged_rows([r for r in ledger_rows() if r.get("sid") == sid], True, deadline)
    states = {p: tree_state(p, deadline) for p in dict.fromkeys(r["path"] for r in merged)}
    due = [r["path"] for r in merged if states[r["path"]][0] == "clean"]  # never a removal order for unknown
    unknown.update((p, why) for p, (state, why) in states.items() if state == "unknown")
    note = ""
    if unknown:
        named = "; ".join(f"{p} ({why})" for p, why in list(unknown.items())[:10])
        more = f" (+{len(unknown) - 10} more)" if len(unknown) > 10 else ""
        note = f"[Worktree policy] Scratch worktrees NOT checked, do not remove them on this basis: {named}{more}"
    if not due:
        warn_stop(data, note)
        return
    key = hashlib.sha1(((data.get("last_assistant_message") or "") + "|".join(due)).encode("utf-8", "replace")).hexdigest()[:16]
    seen_file = STATE / "stop_seen.json"
    try:
        seen = json.loads(seen_file.read_text(encoding="utf-8"))
    except Exception:
        seen = []
    if key in seen:
        warn_stop(data, note)
        return
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        seen_file.write_text(json.dumps((seen + [key])[-50:]), encoding="utf-8")
    except Exception:
        pass
    out = {"decision": "block", "reason": STOP_MSG % ", ".join(due)}
    if note:
        if agentio.client(data) == "codex":  # Codex has no systemMessage output
            sys.stderr.write(note + "\n")
        else:
            out["systemMessage"] = note
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(0)


def prompt(data):
    notes = []
    now = datetime.now(timezone.utc)
    rows = ledger_rows()
    merged, unchecked = merged_rows(rows, False, time.monotonic() + TIME_BUDGET_S)
    merged_ids = {id(r) for r in merged}
    for r in rows:
        path = r.get("path")
        if not path or not os.path.isdir(path):
            continue
        try:
            age_h = (now - datetime.fromisoformat(r["ts"])).total_seconds() / 3600
        except Exception:
            age_h = 0
        if id(r) in merged_ids:
            notes.append(f"{path} (merged, still present)")
        elif age_h > 24:
            notes.append(f"{path} (scratch worktree older than 24 h)")
    if notes or unchecked:
        ctx = "[Worktree policy]"
        if notes:
            ctx += (" Scratch worktrees still present: " + "; ".join(notes[:10]) +
                    ". Before removing one, check that it is merged and has no tracked or unignored change (this reminder "
                    "does not check for changes); `python ~/.claude/hooks/scratch_cleanup.py <path>` checks both and moves "
                    "it to quarantine.")
        if unchecked:
            if set(unchecked.values()) == {NO_TIME}:
                ctx += (f" Note: the merge check stopped at its {TIME_BUDGET_S:.0f} s time limit; "
                        f"{len(unchecked)} folder(s) were not checked.")
            else:
                ctx += f" Note: the merge check failed for {len(unchecked)} folder(s); they were not checked."
        if SKIPPED_LINES:
            ctx += f" Note: {SKIPPED_LINES} corrupt ledger line(s) were skipped."
        if not agentio.already_shown("worktree_policy", data, ctx):
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": ctx}},
                             ensure_ascii=False), flush=True)
            agentio.remember_shown("worktree_policy", data, ctx)
        sys.exit(0)
    agentio.forget_shown(data.get("session_id"), "worktree_policy")  # the same text coming back is shown again


def main():
    if os.environ.get("CLAUDE_WORKTREE_POLICY", "").lower() == "off":
        return
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except Exception:
        return
    ev = data.get("hook_event_name") or ("PreToolUse" if "tool_input" in data else
                                         "UserPromptSubmit" if "prompt" in data else "Stop")
    if ev == "PreToolUse" and agentio.is_shell(data):
        pre(data)
    elif ev == "Stop":
        stop(data)
    elif ev == "UserPromptSubmit":
        prompt(data)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        pass  # fail open on internal errors
    sys.exit(0)
