#!/usr/bin/env python3
"""Worktree policy hook (operator 2026-10-21): NO LOCAL WORKTREES. One script, three events.

  PreToolUse (Bash|PowerShell): `git worktree add` is DENIED, except a temporary scratch worktree whose path is under
      SCRATCH_ROOT (default D:\\tmp\\scratch_worktrees). Allowed scratch worktrees are registered in a ledger with the
      creating session, path and starting HEAD. Commands that run on a remote host (ssh ...) are not covered.
  Stop: a registered scratch worktree created by THIS session whose branch has own commits and is already merged into
      the default branch must be removed before the turn ends (blocks once per message).
  UserPromptSubmit: non-blocking reminder about scratch worktrees (any session) that are merged or older than 24 h.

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
        return 1, ""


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
TIME_BUDGET_S = 12.0  # well under the hook's 30 s limit, so the reminder is not lost
ANCESTOR_CACHE = STATE / "ancestor.json"
ANCESTOR_CACHE_KEPT = 1000
SHA_RE = agentio.SHA_RE
Unusual = agentio.GitUnusual
read_text, git_dirs, ref_sha = agentio.read_git_file, agentio.git_dirs, agentio.git_ref_sha


class OutOfTime(Exception):
    pass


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


def read_state(path):
    """(HEAD, creation commit or None, default branch commit, common git dir) from the files; None = nothing to merge."""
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
    name = None
    origin = read_text(common / "refs" / "remotes" / "origin" / "HEAD") or ""
    if origin.startswith("ref: "):
        name = origin[5:].replace("refs/remotes/", "")
    for short in ([name] if name else ["origin/main", "origin/master", "main", "master"]):
        if (gitdir / short).is_file() or (common / short).is_file():
            raise Unusual
        for prefix in ("refs/", "refs/tags/", "refs/heads/", "refs/remotes/"):
            sha = ref_sha(common, prefix + short)
            if sha:
                return head, created_at(gitdir), sha, str(common)
    return None


def git_state(path, deadline):
    """read_state() asked from git."""
    rc, head = bounded_git(["rev-parse", "HEAD"], path, deadline)
    if rc != 0 or not head:
        return None
    rc, ref = bounded_git(["symbolic-ref", "-q", "refs/remotes/origin/HEAD"], path, deadline)
    names = [ref.replace("refs/remotes/", "")] if rc == 0 and ref else ["origin/main", "origin/master", "main", "master"]
    sha = ""
    for name in names:
        rc, sha = bounded_git(["rev-parse", "--verify", "-q", name + "^{commit}"], path, deadline)
        if rc == 0 and sha:
            break
        sha = ""
    rc, dirs = bounded_git(["rev-parse", "--absolute-git-dir", "--git-common-dir"], path, deadline)
    lines = dirs.splitlines()
    if not sha or rc != 0 or len(lines) != 2:
        return None
    common = os.path.normpath(os.path.join(path, lines[1]))
    return head, created_at(Path(lines[0])), sha, common


def load_ancestors():
    try:
        data = json.loads(ANCESTOR_CACHE.read_text(encoding="utf-8"))
        return {k: v for k, v in data.items() if isinstance(v, bool)}
    except Exception:
        return {}


def ancestors(queries, deadline):
    """{(common, head, base): bool} for the queries answered in time; at most one git process per (common, base)."""
    cache = load_ancestors()
    result, missing, new = {}, {}, {}
    for common, head, base in queries:
        hit = cache.get(f"{os.path.normcase(common)}|{head}|{base}")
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
                    else:
                        result[(common, h, base)] = False
        except OutOfTime:
            pass
        for h, merged in answers.items():
            result[(common, h, base)] = merged
            if not os.path.exists(os.path.join(common, "shallow")):  # deepening a shallow clone changes answers
                new[f"{os.path.normcase(common)}|{h}|{base}"] = merged
    if new:
        try:
            merged_cache = {**load_ancestors(), **new}
            agentio.atomic_write_text(ANCESTOR_CACHE, json.dumps(dict(list(merged_cache.items())[-ANCESTOR_CACHE_KEPT:])))
        except OSError:
            pass
    return result


def merged_rows(rows, on_stop, deadline):
    """(rows whose worktree still exists, has own commits and is already in the default branch; paths left unchecked).
    Own commits: HEAD differs from the commit the worktree was created at. When that is unknown the Stop event does not
    call it merged, and the reminder compares with the HEAD recorded in the ledger."""
    states, unchecked, candidates = {}, set(), []
    for row in rows:
        path = row.get("path")
        if not path or not os.path.isdir(path):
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
                unchecked.add(path)
        if not states[path]:
            continue
        head, created, base, common = states[path]
        if created is None:
            if on_stop:
                continue
            created = row.get("start_head")
        if head != created:
            candidates.append((row, (common, head, base)))
    answers = ancestors(dict.fromkeys(q for _, q in candidates), deadline)
    unchecked.update(r["path"] for r, q in candidates if q not in answers)
    return [r for r, q in candidates if answers.get(q)], unchecked


def has_changes(path, deadline):
    """Tracked or unignored changes in the worktree; True also when git cannot tell."""
    try:
        rc, out = bounded_git(["--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"],
                              path, deadline)
    except OutOfTime:
        return True
    return rc != 0 or bool(out)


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
Remove it now without asking (operator 2026-11-15): `git worktree remove --force <path>` then `git branch -d <branch>`.
Checks first: branch merged (verified), no tracked or unignored change left (ignored build output may stay), no running
process with that folder as cwd, no junctions pointing outside it. Ask the operator only if a check fails. The main
branch (main/master) is never deleted."""


def stop(data):
    if data.get("agent_type") or data.get("stop_hook_active"):
        return
    sid = str(data.get("session_id"))
    deadline = time.monotonic() + TIME_BUDGET_S
    merged, _ = merged_rows([r for r in ledger_rows() if r.get("sid") == sid], True, deadline)
    dirty = {p: has_changes(p, deadline) for p in dict.fromkeys(r["path"] for r in merged)}
    due = [r["path"] for r in merged if not dirty[r["path"]]]
    if not due:
        return
    key = hashlib.sha1(((data.get("last_assistant_message") or "") + "|".join(due)).encode("utf-8", "replace")).hexdigest()[:16]
    seen_file = STATE / "stop_seen.json"
    try:
        seen = json.loads(seen_file.read_text(encoding="utf-8"))
    except Exception:
        seen = []
    if key in seen:
        return
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        seen_file.write_text(json.dumps((seen + [key])[-50:]), encoding="utf-8")
    except Exception:
        pass
    print(json.dumps({"decision": "block", "reason": STOP_MSG % ", ".join(due)}, ensure_ascii=False))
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
            ctx += (" Scratch worktrees that must be removed after their merge: " + "; ".join(notes[:10]) +
                    ". Remove them after the CLAUDE.md section 9 checks.")
        if unchecked:
            ctx += (f" Note: the merge check stopped at its {TIME_BUDGET_S:.0f} s time limit; "
                    f"{len(unchecked)} folder(s) were not checked.")
        if SKIPPED_LINES:
            ctx += f" Note: {SKIPPED_LINES} corrupt ledger line(s) were skipped."
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": ctx}},
                         ensure_ascii=False))
        sys.exit(0)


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
