#!/usr/bin/env python3
"""Running-agent visibility (S7-T6). Prints one line per agent START and STOP and keeps the active-agents file that the
status line reads.

Contract (GPT-PM plan rounds 4-5):
  * The line carries only: agent type, model, effort, ledger task id (or "active"), duration on STOP. NEVER the prompt text,
    not even truncated, in the UI, the state file or the metrics.
  * States by proof level: START_OBSERVED (start seen, younger than UNKNOWN_AFTER_S), STATUS_UNKNOWN (no STOP for longer),
    FINISHED_CONFIRMED (STOP seen), ACTIVE_CONFIRMED (a later event of that agent was recorded in `activity`, younger than
    UNKNOWN_AFTER_S). Only a STOP finishes a run. Completed evictions are kept in history.jsonl; unfinished runs stay live
    up to MAX_ACTIVE_ENTRIES, after which a new start is reported as unrecorded rather than growing state without bound.
  * Claude shows hook output with {"systemMessage": ...}. Codex and Antigravity have no such field: the line goes to
    stderr, which is NOT claimed to be visible to the user.
  * The hook never blocks agent execution; persistence errors are reported in its START/STOP output.
Used by agent_model_gate.py and Claude/Codex lifecycle hooks; Antigravity calls it from its invoke_subagent pre/post hooks.
"""
from __future__ import annotations

import hashlib
import json
import math
import stat
import re
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

UNKNOWN_AFTER_S = 600
STALE_AFTER_S = 24 * 3600  # S28: an unfinished entry silent for a day is a dead run; archived by the next START
CAP = 400  # completed entries stay bounded; unfinished runs remain live until stopped or stale-archived
MAX_ACTIVE_ENTRIES = 2048  # hard bound for active.json and the lock-held read/write size


def _check_agent_directories(path: Path) -> None:
    """Reject a redirected agents directory beneath the configured state root."""
    directory = path.parent
    if directory.is_symlink() or getattr(directory, "is_junction", lambda: False)():
        raise OSError(f"unsafe agent archive directory: {directory}")
    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise OSError(f"unsafe agent archive directory: {directory}")
    except FileNotFoundError:
        pass


def _reject_link_or_nonfile(path: Path) -> None:
    """Check the archive leaf and its state-directory chain, below the configured state root."""
    path = Path(path)
    _check_agent_directories(path)
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise OSError(f"unsafe agent archive destination: {path}")
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise OSError(f"unsafe agent archive destination: {path}")


def _legacy_run_key(entry: dict) -> tuple:
    return tuple(entry.get(key) for key in ("type", "project", "session", "start"))


def _history_find(agent_id: str = "", tool_use_id: str = "", *,
                  legacy_key: tuple | None = None) -> tuple[dict | None, bool]:
    """Find a matching archived identity, validating the archive while the lock is held."""
    path = _state_file().with_name("history.jsonl")
    found = None
    try:
        _reject_link_or_nonfile(path)
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None, False
            for line in stream:
                if not line.endswith(b"\n"):
                    # A process can die mid-append. An incomplete final record cannot
                    # establish an ID, while complete records remain usable.
                    break
                try:
                    row = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeError):
                    return None, False
                start = row.get("start") if isinstance(row, dict) else None
                stop = row.get("stop") if isinstance(row, dict) else None
                try:
                    valid_times = (type(start) in (int, float) and math.isfinite(start)
                                   and (stop is None or (type(stop) in (int, float)
                                                        and math.isfinite(stop) and stop >= start)))
                except OverflowError:
                    valid_times = False
                if not isinstance(row, dict) or not isinstance(row.get("type"), str) or not valid_times:
                    return None, False
                archived_aid, archived_tuid = row.get("agent_id"), row.get("tool_use_id")
                if any(value is not None and not isinstance(value, str) for value in (archived_aid, archived_tuid)):
                    return None, False
                matches = ((agent_id and archived_aid == agent_id) or (tool_use_id and archived_tuid == tool_use_id)
                           or (legacy_key is not None and not (archived_aid or archived_tuid)
                               and _legacy_run_key(row) == legacy_key))
                if matches:
                    if found is not None and (_legacy_run_key(found) != _legacy_run_key(row)
                            or any(found.get(key) and row.get(key) and found[key] != row[key]
                                   for key in ("agent_id", "tool_use_id"))
                            or (found.get("stop") is not None and stop is not None and found["stop"] != stop)):
                        return None, False
                    if found is None or stop is not None:
                        found = row
            return found, True
    except FileNotFoundError:
        return None, True
    except (OSError, UnicodeError):
        return None, False


def _history_contains(agent_id: str, tool_use_id: str = "") -> tuple[bool, bool]:
    found, valid = _history_find(agent_id, tool_use_id)
    return found is not None, valid


def _state_file() -> Path:
    import _agentio
    return _agentio.state_dir("agents") / "active.json"


def load() -> dict:
    try:
        raw = _state_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"agents": []}
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("agents"), list):
        raise ValueError("active agent state has an invalid shape")
    return data

def save(d: dict) -> None:
    import _agentio

    agents = d.get("agents")
    if not isinstance(agents, list):
        raise ValueError("agent state has no agents list")
    if any(not isinstance(entry, dict) for entry in agents):
        raise ValueError("agent state contains a non-object entry")
    over_cap = agents[:-CAP]
    unfinished = [entry for entry in over_cap if not entry.get("stop")]
    evicted = [entry for entry in over_cap if entry.get("stop")]
    reduced = unfinished + agents[-CAP:]
    # Check the post-eviction size before touching history.jsonl. A rejected
    # oversized state must leave both files unchanged so retries cannot append
    # the same completed evidence repeatedly. Legacy oversized unfinished
    # state is deliberately retained for STOP/stale recovery, not discarded.
    if len(reduced) > MAX_ACTIVE_ENTRIES:
        raise ValueError(f"active agent state exceeds {MAX_ACTIVE_ENTRIES} entries")
    if evicted:
        # Archive before shrinking the live file. If the archive is unavailable, keep
        # the oversized live list so a later retry cannot lose review evidence.
        archive = _state_file().with_name("history.jsonl")
        payload = "".join(
            json.dumps({**entry, "archived": entry.get("stop")}, ensure_ascii=False) + "\n"
            for entry in evicted
        ).encode("utf-8")
        archived = False
        if payload:
            try:
                flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                _reject_link_or_nonfile(archive)
                fd = os.open(archive, flags, 0o600)
                with os.fdopen(fd, "r+b") as fh:
                    if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                        raise OSError("agent history is not a regular file")
                    fh.seek(0, 2)
                    end = fh.tell()
                    if end:
                        fh.seek(-1, 2)
                        if fh.read(1) != b"\n":
                            fh.seek(0)
                            data = fh.read()
                            fh.seek(data.rfind(b"\n") + 1)
                            fh.truncate()
                    fh.seek(0, 2)
                    end = fh.tell()
                    already_appended = False
                    if end >= len(payload):
                        fh.seek(end - len(payload))
                        already_appended = fh.read(len(payload)) == payload
                    if not already_appended:
                        fh.seek(0, 2)
                        written = fh.write(payload)
                        if written != len(payload):
                            raise OSError("short write while archiving agent evidence")
                    fh.flush()
                    os.fsync(fh.fileno())
                    end = fh.tell()
                archived = True
            except OSError:
                pass
        if archived:
            d["agents"] = reduced
        elif len(agents) > MAX_ACTIVE_ENTRIES:
            raise ValueError(f"active agent state exceeds {MAX_ACTIVE_ENTRIES} entries")
    _agentio.atomic_write_text(_state_file(), json.dumps(d, ensure_ascii=False))


def mutate(fn) -> bool:
    """load -> fn(d) -> save under one cross-process lock (parallel SubagentStop hooks and spawns would lose updates otherwise).
    fn returns False when it changed nothing. False result = lock timeout or nothing to save."""
    import _agentio
    state = _state_file()
    _check_agent_directories(state)
    with _agentio.file_lock(state, wait=1.0, stale=30.0) as got:
        if not got:
            return False
        d = load()
        if fn(d) is False:
            return False
        save(d)
        return True


def state_of(entry: dict, now: float | None = None) -> str:
    now = now or time.time()
    if entry.get("stop"):
        return "FINISHED_CONFIRMED"
    fresh = now - max(entry.get("start", 0), entry.get("activity", 0)) < UNKNOWN_AFTER_S
    if not fresh:
        return "STATUS_UNKNOWN"
    return "ACTIVE_CONFIRMED" if entry.get("activity") else "START_OBSERVED"


def project_root(cwd: str, timeout=None) -> str:
    """Main checkout of the git repo at cwd (same as ledger.py main_root), '' when not a repo. ledger.py counts a test or
    review run only for the project it ran in."""
    try:
        import _agentio
        r = _agentio.run_git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd or ".",
                         **({"timeout": timeout} if timeout else {}))
        if r.returncode != 0:
            return ""
        common = Path(r.stdout.strip())
        return str((common.parent if common.name == ".git" else common).resolve())
    except Exception:
        return ""


# a drive-letter path, or a POSIX path with one leading slash; never a URL tail (://host) or a UNC path (\\host, //host),
# whose exists() would make a network lookup with no timeout
ABS_PATH_RE = re.compile(r"(?<![\w/\\:])(?:[A-Za-z]:[\\/](?![\\/])|/(?![/\\]))[^\s\"'`<>|*?,;()\[\]]+")
# an absolute path in double or single quotes may hold spaces; same start and exclusions as ABS_PATH_RE
QUOTED_PATH_RE = re.compile(r"""(["'])((?:[A-Za-z]:[\\/](?![\\/])|/(?![/\\]))[^"'\r\n<>|*?]{1,260})\1""")
# B44: one git rev-parse costs about 0.5 s here, and a prompt naming 6 subdirectories of one repository took 3.1-3.6 s, so
# 3.0 s made the hook record ''. 5.0 s + one last git call (BIND_GIT_TIMEOUT_S) + the capped project_root call in
# announce_start (3 s) stays under the 10 s hook budget.
BIND_DEADLINE_S = 5.0
BIND_GIT_TIMEOUT_S = 2
# The hook has 10 s in total, and the interpreter start is not ours. announce_start works to one deadline at t0 + 8.0 s;
# the state lock (mutate waits up to 1 s) keeps LOCK_RESERVE_S of it, and no git call is started with less than
# MIN_GIT_S left (fail closed instead).
HOOK_BUDGET_S = 8.0
LOCK_RESERVE_S = 1.2
MIN_GIT_S = 0.2
BIND_TEXT_MAX = 65536  # regex cost: only the first 64 KB of the task text is scanned
BIND_SPACE_WORDS = 4  # B40: an unquoted path with spaces is rebuilt from at most this many following words
SPACE_WORD_RE = re.compile(r" ([^\s\"'`<>|*?,;()\[\]]+)")


def _extend_unquoted(raw: str, text: str, pos: int, deadline: float) -> str:
    """B40: an unquoted absolute path stops at its first space. Extend it through the following space-separated words
    and return the LONGEST candidate that exists (os.path.exists); the plain path when none of the extensions exists.
    `pos` is the index in `text` where the plain match ended (no slicing); extension stops once `deadline` has passed."""
    best, best_len, cand = raw, 0, raw
    for _ in range(BIND_SPACE_WORDS):
        if time.monotonic() > deadline:
            break
        m = SPACE_WORD_RE.match(text, pos)
        if not m:
            break
        cand += " " + m.group(1)
        pos = m.end()
        c = cand.rstrip(".:")
        if os.path.exists(c):
            best, best_len = c, len(c)
        else:
            # a file about to be created: the extension still counts when its directory exists and is deeper than
            # both the plain match and the best found so far (the main loop then walks up to that directory)
            dn = os.path.dirname(c)
            if len(dn) > max(len(raw), best_len) and os.path.isdir(dn):
                best, best_len = c, len(dn)
    return best


def _under_known_root(d: Path, roots: set) -> bool:
    """True when d lies inside one of the already found repository roots (normcase prefix with a separator) and no
    directory between d and that root has its own .git (a nested repository or a worktree needs its own git call)."""
    nd = os.path.normcase(str(d))
    for root in roots:
        nr = os.path.normcase(root)
        if nd == nr or nd.startswith(nr.rstrip("\\/") + os.sep):
            p = d
            while os.path.normcase(str(p)) != nr and p != p.parent:
                if (p / ".git").exists():
                    return False
                p = p.parent
            return True
    return False


def project_from_text(tool_input: dict, max_dirs: int = 5, max_matches: int = 50, hook_deadline=None) -> str:
    """B26: when the session cwd is not a repository (a Codex thread in Documents\\Codex, a Claude session reset to
    D:\\Repo), take the project from the absolute paths in the agent's own task text that lie inside a git repo (a
    worktree maps to its main checkout). The run is bound only when all such paths name ONE repository; paths in two
    different repositories, a git timeout or no repository at all give '' (the ledger then refuses the run, fail
    closed), so a run is never credited to a project it only mentioned.
    hook_deadline (time.monotonic value, optional): the caller's whole-hook deadline; the search ends LOCK_RESERVE_S before
    it and every git call is cut to the time left."""
    try:
        import _agentio
        deadline = time.monotonic() + BIND_DEADLINE_S
        hard = deadline + BIND_GIT_TIMEOUT_S  # no git call may run past this moment
        if hook_deadline is not None:
            deadline = min(deadline, hook_deadline - LOCK_RESERVE_S)
            hard = hook_deadline - LOCK_RESERVE_S
        text = " ".join(str(v) for v in (tool_input or {}).values() if isinstance(v, str))[:BIND_TEXT_MAX]
        tried = set()
        roots = set()
        # quoted paths first (they may hold spaces), then every unquoted hit of the FULL text as its own candidate (a
        # second path inside the same quotes must still be examined); all candidates that resolve must agree
        found = [(m.group(2).strip().rstrip(".:"), None) for m in QUOTED_PATH_RE.finditer(text)]
        found += [(m.group(0), m.end()) for m in ABS_PATH_RE.finditer(text)]  # end index: for B40 space extension
        extra = 0
        for i, (raw, end) in enumerate(found):
            if time.monotonic() > deadline or i >= max_matches:
                return ""
            if raw.startswith(("\\\\", "//")) or (os.name == "nt" and raw.startswith("/")):
                continue
            if end is not None:  # the match limit above is checked before any extension work
                raw = raw.rstrip(".:")
                if text[end:end + 1] == " ":
                    raw = _extend_unquoted(raw, text, end, deadline)
            p = Path(raw)
            while not p.exists() and p != p.parent:
                p = p.parent
            d = p if p.is_dir() else p.parent
            key = str(d).lower()
            if key in tried or d == d.parent:
                continue
            if roots and _under_known_root(d, roots):
                tried.add(key)  # B44: inside a repository root already found: no second git call, same root
                continue
            if len(tried) >= max_dirs:
                # after the cap only a new directory costs a git call; too many of them fail closed
                extra += 1
                if extra > max_dirs * 2:
                    return ""
            tried.add(key)
            git_s = min(BIND_GIT_TIMEOUT_S, hard - time.monotonic())
            if git_s < MIN_GIT_S:
                return ""  # no time left for another git call: fail closed
            r = _agentio.run_git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=str(d),
                                 timeout=git_s)
            if r.returncode in (124, 127):
                # git timed out or cannot start: stop rather than bind to a later, possibly unrelated path
                return ""
            if r.returncode == 0 and r.stdout.strip():
                common = Path(r.stdout.strip())
                roots.add(str((common.parent if common.name == ".git" else common).resolve()))
                if len(roots) > 1:
                    return ""
        return roots.pop() if len(roots) == 1 else ""
    except Exception:
        pass
    return ""


def task_id(cwd: str) -> str:
    """Id of the ledger task that is in progress for the project at cwd, else 'active'."""
    try:
        p = Path(cwd or ".").resolve()
        for d in [p, *p.parents]:
            f = d / ".harness" / "ledger.json"
            if f.is_file():
                led = json.loads(f.read_text(encoding="utf-8"))
                for sp in led.get("sprints", []):
                    for t in sp.get("tasks", []):
                        if t.get("state") in ("in_progress", "started", "active"):
                            return str(t.get("id"))
                return "active"
            if (d / ".git").exists():
                break
    except Exception:
        pass
    return "active"


def _emit(line: str, client: str) -> None:
    if client in ("codex", "antigravity"):
        sys.stderr.write(line + "\n")
    else:
        sys.stdout.write(json.dumps({"systemMessage": line}, ensure_ascii=False))


CLAIM_WINDOW_S = 120  # a SubagentStart event claims a start line the PreToolUse hook printed at most this long ago


def _archive_stale(d: dict, now: float) -> None:
    """S28: move unfinished entries with no event for STALE_AFTER_S out of the live list into agents/stale.jsonl (appended, never
    deleted). Finished entries (the ledger's evidence of a run) and fresh ones stay. When the archive cannot be written nothing is
    removed. Called under the state lock, so it never races another writer."""
    try:
        old = [e for e in d["agents"] if not e.get("stop")
               and now - max(float(e.get("start") or 0), float(e.get("activity") or 0)) > STALE_AFTER_S]
        if not old:
            return
        path = _state_file().with_name("stale.jsonl")
        _reject_link_or_nonfile(path)
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise OSError("stale agent archive is not a regular file")
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            for e in old:
                f.write(json.dumps({**e, "archived": now}, ensure_ascii=False) + "\n")
        d["agents"] = [e for e in d["agents"] if e not in old]
    except Exception:
        pass


FINGERPRINT_VERSION = 5  # path, mode and git blob id; must equal ledger.FINGERPRINT_VERSION


def _load_project_route(top_root: Path, main_root: Path | None = None):
    """Load the project's own route.py and rules (including .harness/profile.json), else None. A linked worktree has no
    .harness-tools of its own: main_root is the main checkout, whose route.py the ledger uses too (B164)."""
    for cand in (top_root / ".harness-tools", *([main_root / ".harness-tools"] if main_root else []), Path(__file__).resolve().parents[2] / "tools"):
        if (cand / "route.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            try:
                import route
                return route, route.load_rules(main_root or top_root)  # the root the ledger reads the rules from
            except Exception:
                return None, None
    return None, None


def _product_diff_snapshot(cwd: str, deadline: float | None = None) -> tuple[str, str]:
    """Read-only snapshot (HEAD sha, digest of non-doc/non-test working-tree changes) resolved at worktree root. Content
    is hashed as git would store it, so the digest equals ledger._commit_product_diff_hash of the later commit. Every
    git call is bounded by the hook deadline; any doubt or timeout gives an empty value (the run is not evidence)."""
    if not cwd:
        return "", ""
    if deadline is None:
        deadline = time.monotonic() + HOOK_BUDGET_S - LOCK_RESERVE_S
    head_sha = ""
    try:
        def run(root, *args, inp=None) -> str:
            left = deadline - time.monotonic()
            if left < MIN_GIT_S:
                raise TimeoutError("hook deadline")
            r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, input=inp, timeout=left)
            if r.returncode != 0:
                raise OSError("git failed")
            return r.stdout.decode("utf-8", errors="surrogateescape")  # paths keep their exact bytes

        top_root = Path(run(cwd, "rev-parse", "--show-toplevel").strip())
        head_sha = run(top_root, "rev-parse", "HEAD").strip()
        raw = run(top_root, "diff", "--raw", "--no-abbrev", "--no-renames", "--no-ext-diff", "-z", "HEAD").split("\0")
        untracked = run(top_root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
        before: dict[str, tuple[str, str]] = {}
        modes: dict[str, str] = {}
        for meta, rel in zip(raw[0::2], raw[1::2]):
            parts = meta.lstrip(":").split()
            before[rel] = (parts[0], parts[2])
            modes[rel] = parts[1]  # git's own view of the mode (the index mode when core.filemode is false)
        if any(untracked):
            r = subprocess.run(["git", "-C", str(top_root), "config", "--bool", "core.filemode"], capture_output=True,
                               text=True, timeout=max(MIN_GIT_S, deadline - time.monotonic()))
            if r.returncode not in (0, 1):  # 1 = not set, which means true
                raise OSError("git config core.filemode failed")
            file_mode = r.stdout.strip() != "false"
            for rel in filter(None, untracked):
                fp = top_root / rel
                if fp.is_symlink():
                    modes[rel] = "120000"
                else:
                    modes[rel] = "100755" if file_mode and fp.lstat().st_mode & 0o111 else "100644"

        main_root = None
        if not (top_root / ".harness-tools" / "route.py").is_file():
            common = Path(top_root, run(top_root, "rev-parse", "--git-common-dir").strip())
            main_root = common.resolve().parent if common.name == ".git" else None
        route, rules = _load_project_route(top_root, main_root)
        classify = getattr(route, "safe_non_code_path", None) if rules is not None else None
        after: dict[str, tuple[str, str]] = {}
        regular = []
        for rel, mode in modes.items():
            if classify and classify(rel, rules):
                continue
            fp = top_root / rel
            if mode == "000000":
                after[rel] = (mode, "")
            elif mode == "160000":
                after[rel] = (mode, run(fp, "rev-parse", "HEAD").strip())
            elif mode == "120000":  # a link is stored as its target text, never filtered
                if fp.is_symlink():
                    target = os.fsencode(os.readlink(fp))
                    if os.name == "nt":  # Git for Windows stores "/"; on POSIX a backslash is an ordinary character
                        target = target.replace(b"\\", b"/")
                else:
                    target = fp.read_bytes()
                after[rel] = (mode, run(top_root, "hash-object", "--no-filters", "--stdin", inp=target).strip())
            else:
                if "\n" in rel:
                    return head_sha, ""
                regular.append(rel)
        if regular:  # --stdin-paths applies each path's clean filters and line-ending rules, like --path
            oids = run(top_root, "hash-object", "--stdin-paths",
                       inp="".join(rel + "\n" for rel in regular).encode("utf-8", errors="surrogateescape")).split()
            if len(oids) != len(regular):
                return head_sha, ""
            after.update({rel: (modes[rel], oid) for rel, oid in zip(regular, oids)})

        h = hashlib.sha256()
        for rel in sorted(after):
            mode, oid = after[rel]
            old = before.get(rel)
            if old == (mode, oid) or (mode == "000000" and (old is None or old[0] == "000000")):
                continue  # stat or line-ending noise: a commit would not change this path
            h.update(rel.encode("utf-8", errors="surrogateescape") + b"\0")
            h.update(b"<deleted-or-nonfile>" if mode == "000000" else f"{mode}:{oid}".encode("ascii"))
            h.update(b"\0")
        return head_sha, h.hexdigest()
    except Exception:
        return head_sha, ""


def announce_start(data: dict, client: str, model: str = "", effort: str = "", source: str = "pre",
                   agent_id: str = "", confirmed: bool = True) -> None:
    """Print one START line per agent. Two hooks can report the same start (PreToolUse of the Agent/Task tool and the
    SubagentStart event); the line is printed once: the same tool_use_id is skipped, and a start of the other `source`
    claims an unclaimed recent entry of the same type and session instead of adding a second one."""
    try:
        ti = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
        name = str(ti.get("subagent_type") or ti.get("agent_type") or "agent").strip()[:60]
        model = (model or str(ti.get("model") or "") or "policy").strip()[:40]
        effort = (effort or str(ti.get("reasoning_effort") or ti.get("effort") or "") or "policy").strip()[:20]
        hook_deadline = time.monotonic() + HOOK_BUDGET_S
        task = task_id(str(data.get("cwd") or ""))
        session = str(data.get("session_id") or "")[:64]
        tuid = str(data.get("tool_use_id") or "")[:64]
        root_s = min(3.0, hook_deadline - LOCK_RESERVE_S - time.monotonic())
        project = project_root(str(data.get("cwd") or ""), timeout=root_s) if root_s >= MIN_GIT_S else ""
        work_cwd = str(data.get("cwd") or "")
        head_start, prod_start = _product_diff_snapshot(work_cwd or project, hook_deadline - LOCK_RESERVE_S)
        entry = {"type": name, "model": model, "effort": effort, "task": task, "start": time.time(),
                 "project": project or project_from_text(ti, hook_deadline=hook_deadline),
                 "session": session, "tool_use_id": tuid, "sources": [source],
                 "confirmed": bool(confirmed), "status": "started" if confirmed else "requested"}
        if head_start:
            entry["head_at_start"] = head_start
        if prod_start:
            entry["product_diff_hash_at_start"] = prod_start
        aid = str(agent_id or "")[:64]
        if aid:
            entry["agent_id"] = aid
        res = {"dup": False, "ran": False}

        def apply(d: dict):
            res["ran"] = True
            now = time.time()
            _archive_stale(d, now)
            if aid and any(e.get("agent_id") == aid for e in d["agents"]):
                res["dup"] = True  # the same agent reported twice, also after its stop: never a second entry
                return False
            if tuid:  # a retried PreToolUse first finds its own entry, before any claim of another run's entry
                for e in d["agents"]:
                    if e.get("type") == name and e.get("tool_use_id") == tuid:
                        res["dup"] = True
                        if e.get("stop"):
                            return False  # B33: a retry after the run stopped is the same run, never a new entry
                        if not e.get("project") and entry["project"]:
                            e["project"] = entry["project"]
                            return True
                        return False
            if aid or tuid:
                archived, history_ok = _history_contains(aid, tuid)
                if not history_ok:
                    res["dup"] = True
                    res["history_bad"] = True
                    return False
                if archived:
                    res["dup"] = True
                    return False
            for e in reversed(d["agents"]):  # newest first: a fresh start never claims a dead run's older entry
                if e.get("stop") or e.get("type") != name:
                    continue
                if aid and e.get("agent_id"):
                    continue  # that entry already belongs to another agent: never claim it
                if tuid and e.get("tool_use_id"):
                    continue  # a PreToolUse never claims another PreToolUse's entry
                if (source not in e.get("sources", ["pre"]) and now - e.get("start", 0) < CLAIM_WINDOW_S
                        and e.get("session") in ("", session)):
                    e.setdefault("sources", ["pre"]).append(source)
                    if aid:
                        e["agent_id"] = aid
                    if tuid and not e.get("tool_use_id"):
                        e["tool_use_id"] = tuid  # a retry of this PreToolUse must find this entry, not claim another
                    if not e.get("project") and entry["project"]:
                        e["project"] = entry["project"]
                    res["dup"] = True
                    return True
            d["agents"].append(entry)
        try:
            mutate(apply)
        except Exception as ex:
            _emit(f"[agent START] {name} | START not recorded: {type(ex).__name__}", client)
            return
        if not res["ran"]:
            _emit(f"[agent START] {name} | START not recorded: the state is busy", client)
        elif res.get("history_bad"):
            _emit(f"[agent START] {name} | START not recorded: agent history is invalid", client)
        elif not res["dup"]:
            # role named explicitly: the Agent description may not say which role runs
            _emit(f"[agent START] {name} | role {name} | model {model} | effort {effort} | task {task}", client)
    except Exception:
        pass


def child_entry(conversation: str) -> dict | None:
    """The newest recorded run of the subagent with this conversation ID, live or archived; None when there is none.
    Raises when the state cannot be read: the caller must not take that for "not a subagent"."""
    if not conversation:
        return None
    for attempt in range(3):
        try:
            entries = load()["agents"]
            break
        except OSError:  # Windows refuses a read while the file is being replaced
            if attempt == 2:
                raise
            time.sleep(0.05)
    for e in reversed(entries):
        if e.get("child") == conversation:
            return e
    found, valid = _history_find(conversation)
    if not valid:
        raise ValueError("agent history is invalid")
    # a resumed run has its own agent_id: take the newest archived run of this conversation
    key = conversation.encode("utf-8")
    try:
        history = _state_file().with_name("history.jsonl").read_bytes()
    except FileNotFoundError:
        return found
    # without the part after the last line end: an append in progress or one that a crash cut off
    for line in history.split(b"\n")[:-1] if key in history else []:
        if key in line:
            row = json.loads(line)
            if row.get("child") == conversation and (found is None or row["start"] >= found["start"]):
                found = row
    return found


def attach_child(tool_use_id: str, conversation: str, spawn_type: str, cwd: str, agent_id: str = "",
                 log_from: int | None = None) -> str:
    """Name the subagent an open start belongs to, for a client that reports the ID only after the spawn (Antigravity).
    `spawn_type` is the agent type the client was asked for; `cwd` is where the start was measured, so that the end is
    measured there too. `agent_id` names the run when the conversation already had one, `log_from` the last
    row of its log before this run (None: not known). Returns "attached" (also for a
    repeated event), "unknown" (no such open start, or the ID belongs to another run), "taken"
    (the conversation already has an open run) or "busy" (state not written)."""
    agent_id = agent_id or conversation
    res = {"state": "busy"}

    def apply(d: dict):
        res["state"] = "unknown"
        for e in d["agents"]:
            if e.get("agent_id") == agent_id:
                res["state"] = "attached" if e.get("tool_use_id") == tool_use_id else "unknown"
                return False
        if any(e.get("child") == conversation and not e.get("stop") for e in d["agents"]):
            res["state"] = "taken"
            return False
        for e in d["agents"]:
            if e.get("tool_use_id") == tool_use_id and not e.get("stop") and not e.get("agent_id"):
                e.update(agent_id=agent_id, child=conversation, spawn_type=spawn_type, cwd=cwd, log_from=log_from,
                         activity=time.time())
                res["state"] = "attached"
                return True
        return False
    for _ in range(3):
        try:
            mutate(apply)
        except Exception:
            res["state"] = "busy"
        if res["state"] != "busy":
            break
    return res["state"]


def touch(data: dict) -> None:
    """A hook ran for a tool call made BY a subagent (the payload carries its agent_type): that proves it is alive now.
    Sets `activity` on the oldest unfinished entry of that type, so the state becomes ACTIVE_CONFIRMED. Silent on any error."""
    try:
        name = str(data.get("agent_type") or "").strip()[:60]
        if not name:
            return
        for e in load()["agents"]:  # cheap unlocked pre-check: at most one write per 20 s per agent
            if e.get("type") == name and not e.get("stop"):
                if time.time() - e.get("activity", 0) < 20:
                    return
                break
        else:
            return

        def apply(d: dict):
            for e in d["agents"]:
                if e.get("type") == name and not e.get("stop"):
                    e["activity"] = time.time()
                    return True
            return False
        mutate(apply)
    except Exception:
        pass


LAUNCH_TOOLS = ("Agent", "Task", "Monitor", "Workflow")


def agent_progress(data: dict) -> tuple[int | None, list[str] | None]:
    """(number of tool calls in the agent's own transcript, ids of its background tasks that still run). None = not
    known: the caller must not take that for "no work left" or for "went on working".

    The payload lists the tasks in flight of the whole session, whatever their status is called; an empty list is the
    client's own answer that nothing runs, and then the transcript is not needed for the second value. A task is the agent's own when the result of a call that
    starts background work names it, or a result says "... background with ID: <id>" (a command moved to the background
    later). An id named in any other result has no certain owner."""
    tasks = data.get("background_tasks")
    if tasks is not None and not (isinstance(tasks, list) and all(
            isinstance(t, dict) and isinstance(t.get("id"), str) and t["id"] for t in tasks)):
        return None, None
    running = {t["id"] for t in tasks or []} - {str(data.get("agent_id") or "")}
    calls, starts, own, unclear = 0, set(), set(), False
    try:
        with open(str(data.get("agent_transcript_path") or ""), encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"tool_use"' not in line and '"tool_result"' not in line:
                    continue
                content = (json.loads(line).get("message") or {}).get("content")
                for block in content if isinstance(content, list) else []:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "tool_use":
                        calls += 1
                        if block.get("name") in LAUNCH_TOOLS or (block.get("input") or {}).get("run_in_background"):
                            starts.add(block.get("id"))
                    elif block.get("type") == "tool_result":
                        text = json.dumps(block.get("content"), ensure_ascii=False)
                        for i in running:
                            if not re.search(rf"\b{re.escape(i)}\b", text):
                                continue
                            if block.get("tool_use_id") in starts or re.search(rf"background with ID: {re.escape(i)}\b", text):
                                own.add(i)
                            else:
                                unclear = True
    except Exception:
        return None, None if running else []
    return calls, sorted(own) if own else None if unclear else []


def announce_stop(data: dict, client: str, status: str = "completed", confirmed: bool | None = None) -> None:
    began = time.time()  # this event is older than every event counted after this moment
    try:
        name = str(data.get("agent_type") or "agent").strip()[:60]
        res = {"secs": 0, "hit": False, "ran": False, "dup": False}

        aid = str(data.get("agent_id") or "")[:64]
        tuid = str(data.get("tool_use_id") or "")[:64]

        # the snapshot runs git over the working tree: take it before the state lock, inside the hook deadline
        hook_deadline = time.monotonic() + HOOK_BUDGET_S
        snap_cwd = str(data.get("cwd") or "")
        if not snap_cwd:
            try:
                projects = {str(e.get("project") or "") for e in load()["agents"] if not e.get("stop")
                            and ((tuid and e.get("tool_use_id") == tuid) or (aid and e.get("agent_id") == aid)
                                 or e.get("type") == name)}
                snap_cwd = projects.pop() if len(projects) == 1 else ""
            except Exception:
                snap_cwd = ""
        snapshot = _product_diff_snapshot(snap_cwd, hook_deadline - LOCK_RESERVE_S)

        calls, waiting = agent_progress(data)
        # the mark of this event: a repeat has the same closing message and the same tasks in flight
        mark = hashlib.sha256(json.dumps([data.get("last_assistant_message"), data.get("background_tasks")], sort_keys=True,
                                         default=str).encode("utf-8", "replace")).hexdigest()[:16]

        def finish(e: dict) -> bool:
            e["events"] = [*e.get("events", []), mark][-200:]  # counted stops and waits, also across a wait
            e["event_at"] = time.time()
            if calls is not None:
                e["tool_calls"] = calls
            if waiting:  # the agent goes on when its own background work ends: this is not the end of the run (B163)
                e["waiting_since"], e["activity"], e["status"] = time.time(), time.time(), "started"
                for key in ("stop", "snapshot_ok", "head_at_stop", "product_diff_hash"):  # an earlier stop was no end
                    e.pop(key, None)
                res["waiting"] = True
                return True
            e.pop("waiting_since", None)
            e["stop"] = time.time()
            e["status"] = status
            if confirmed is not None:
                e["confirmed"] = bool(confirmed)
            elif "confirmed" not in e:
                e["confirmed"] = True
            # without a cwd in the payload the snapshot counts only for an entry of the project it was taken in
            head_sha, prod_hash = snapshot if data.get("cwd") or str(e.get("project") or "") == snap_cwd else ("", "")
            if head_sha:
                e["head_at_stop"] = head_sha
            if prod_hash:
                e["product_diff_hash"] = prod_hash
            e["snapshot_version"] = FINGERPRINT_VERSION
            e["snapshot_ok"] = bool(
                e.get("head_at_start") and e.get("product_diff_hash_at_start") and head_sha and prod_hash
                and waiting is not None  # unknown background work: the end is recorded, but it is no evidence
            )
            if ((e.get("product_diff_hash_at_start") and prod_hash
                    and e.get("product_diff_hash_at_start") != prod_hash)
                    or (e.get("head_at_start") and head_sha and e.get("head_at_start") != head_sha)):
                e["product_changed_during_run"] = True
            res["secs"], res["hit"] = int(e["stop"] - e["start"]), True
            return True

        def apply(d: dict):
            res["ran"] = True  # the state lock was taken (mutate also returns False when apply changed nothing)
            session = str(data.get("session_id") or "")[:64]

            def same_run(active: dict, archived: dict) -> bool:
                if ((active.get("type"), active.get("start"), active.get("project") or "", active.get("session") or "")
                        != (archived.get("type"), archived.get("start"), archived.get("project") or "", archived.get("session") or "")):
                    return False
                for key in ("agent_id", "tool_use_id"):
                    if active.get(key) and archived.get(key) and active[key] != archived[key]:
                        return False
                return True

            def reconcile(active: dict, archived: dict | None) -> bool | None:
                """Return True when the archived completion replaces this active copy."""
                if archived is None or archived.get("stop") is None:
                    return None
                if not same_run(active, archived) or (active.get("stop") is not None
                                                       and active.get("stop") != archived.get("stop")):
                    res["history_bad"] = True
                    return False
                d["agents"] = [entry for entry in d["agents"] if entry is not active]
                res["dup"] = True
                return True

            if tuid:
                # This event names its run. Never fall back to a role/session peer.
                archived, history_ok = _history_find(aid, tuid)
                if not history_ok or (archived is not None and (
                        archived.get("tool_use_id") not in (None, "", tuid)
                        or (aid and archived.get("agent_id") not in (None, "", aid)))):
                    res["history_bad"] = True
                    return False
                matches = [e for e in d["agents"] if e.get("tool_use_id") == tuid
                           or (aid and e.get("agent_id") == aid)]
                if len(matches) != 1:
                    res["dup"] = not matches and archived is not None
                    res["ambiguous"] = len(matches) if len(matches) > 1 else 0
                    return False
                candidate = matches[0]
                if (candidate.get("tool_use_id") not in (None, "", tuid)
                        or (aid and candidate.get("agent_id") not in (None, "", aid))
                        or (session and candidate.get("session") not in (None, "", session))
                        or (data.get("agent_type") and candidate.get("type") != name)):
                    res["history_bad"] = True
                    return False
                reconciled = reconcile(candidate, archived)
                if reconciled is not None:
                    return reconciled
                if candidate.get("stop"):
                    res["dup"] = True
                    return False
                if aid:
                    candidate["agent_id"] = aid
                return finish(candidate)

            if aid:
                archived_run, history_ok = _history_find(aid)
                if not history_ok:
                    res["history_bad"] = True
                    return False
                if archived_run is not None and archived_run.get("stop") is not None:
                    archived_tuid = archived_run.get("tool_use_id") or ""
                    same = [e for e in d["agents"] if e.get("agent_id") == aid or
                            (archived_tuid and e.get("tool_use_id") == archived_tuid)]
                    # Legacy rows without either identity can be reconciled only by
                    # the ledger's legacy key: type, project, session and start.
                    if not same and not archived_tuid:
                        same = [e for e in d["agents"] if not e.get("agent_id") and not e.get("tool_use_id")
                                and _legacy_run_key(e) == _legacy_run_key(archived_run)]
                    if len(same) == 1:
                        return reconcile(same[0], archived_run)
                    if same:
                        res["history_bad"] = True
                        return False
                    res["dup"] = True
                    return False
                if archived_run is not None and not any(e.get("agent_id") == aid for e in d["agents"]):
                    # A known archived ID cannot borrow another unclaimed start.
                    res["dup"] = True
                    return False
                # a stop that names its agent finishes that agent's entry; a duplicate stop finishes nothing. It never
                # falls back to an entry a SubagentStart already reported (a run killed by an app restart would
                # otherwise take a later run's stop and the ledger would credit a run that never finished).
                for e in d["agents"]:
                    if e.get("agent_id") == aid:
                        # An event that was counted before changes nothing, whatever happened since: a late repeat
                        # must not end a run that waits or works again, nor bind old tests to newer code. A new event
                        # moves a recorded end only with more tool calls than at that end (the agent went on). Two
                        # ends with the same words and tasks count once: the earlier end stays.
                        # An event whose hook began before the last counted one was recorded is out of order: it says
                        # nothing about the state after that one.
                        # Only within a minute, far above the time a hook may take: a clock that was set back must not
                        # drop every later stop. An end recorded without evidence and without a known number of calls
                        # (the transcript could not be read) gives way to a later event that has one.
                        known = type(e.get("tool_calls")) is int
                        went_on = calls is not None and (calls > e["tool_calls"] if known else e.get("snapshot_ok") is False)
                        if (mark in e.get("events", []) or 0 <= e.get("event_at", 0) - began < 60
                                or e.get("stop") and not (e.get("status") == "completed" and went_on)):
                            res["dup"] = True
                            return False
                        archived, valid = _history_find(e.get("agent_id") or "", e.get("tool_use_id") or "")
                        if not valid:
                            res["history_bad"] = True
                            return False
                        reconciled = reconcile(e, archived)
                        if reconciled is not None:
                            return reconciled
                        return finish(e)
                # the id was never recorded (SubagentStart not delivered): only an entry that came from PreToolUse
                # alone, carries no id and has the same type and session can be this run; newest first
                # B37a: only when exactly one such entry exists; with two or more nothing is finished
                pre = [e for e in d["agents"]
                       if (e.get("type") == name and not e.get("stop") and not e.get("agent_id")
                           and "start" not in e.get("sources", ["pre"])
                           and (not data.get("session_id") or e.get("session") in ("", str(data.get("session_id"))[:64])))]
                if len(pre) == 1 and time.time() - pre[0].get("start", 0) < UNKNOWN_AFTER_S:  # old dead entry: nothing
                    candidate = pre[0]
                    tool_id = candidate.get("tool_use_id") or ""
                    archived, valid = _history_find(aid, tool_id,
                                                    legacy_key=None if tool_id else _legacy_run_key(candidate))
                    if not valid:
                        res["history_bad"] = True
                        return False
                    reconciled = reconcile(candidate, archived)
                    if reconciled is not None:
                        return reconciled
                    candidate["agent_id"] = aid
                    return finish(candidate)
                if len(pre) > 1:
                    res["ambiguous"] = len(pre)
                    res["unrecorded"] = True
                elif len(pre) == 1:
                    res["too_old"] = True  # B41: the only candidate is older than UNKNOWN_AFTER_S: refused, not "unobserved"
                return False
            # no agent id in the payload: finish the unfinished entry of the same type (and session when known) only
            # when it is the only candidate; with two or more, a dead run could take this run's stop, so nothing is
            # finished (fail closed: the ledger refuses the run instead of crediting a run that never finished)
            # B34: every unfinished entry of the type and session counts for ambiguity (a live id-bearing run next to a
            # dead id-less one must not let the dead one take this stop), and an id-bearing entry is never finished by
            # an id-less stop: only a single id-less candidate is finished
            cands = [e for e in d["agents"] if e.get("type") == name and not e.get("stop")
                     and (not session or e.get("session") in ("", session))]
            if len(cands) == 1 and not cands[0].get("agent_id"):
                candidate = cands[0]
                tool_id = candidate.get("tool_use_id") or ""
                archived, valid = _history_find(tool_use_id=tool_id,
                                                legacy_key=None if tool_id else _legacy_run_key(candidate))
                if not valid:
                    res["history_bad"] = True
                    return False
                reconciled = reconcile(candidate, archived)
                if reconciled is not None:
                    return reconciled
                return finish(candidate)
            res["ambiguous"] = len(cands)
            return False
        try:
            mutate(apply)
        except Exception as ex:
            _emit(f"[agent STOP] {name} | stop was not recorded: {type(ex).__name__}", client)
            return
        hit, secs = res["hit"], res["secs"]
        if res.get("ambiguous", 0) > 0:  # no duration: no run was finished (B34); 0 candidates = start not observed
            _emit(f"[agent STOP] {name} | not paired: {res['ambiguous']} unfinished {name} runs and "
                  + ("the agent id was never recorded" if res.get("unrecorded") else "no agent id"), client)
        elif not res["ran"]:  # B37b: the state lock was not taken, nothing was recorded
            _emit(f"[agent STOP] {name} | stop was not recorded: the state is busy", client)
        elif res.get("waiting"):
            _emit(f"[agent WAIT] {name} | waits for its own background work ({', '.join(waiting)[:80]}), not finished until it ends",
                  client)
        elif res["dup"]:
            _emit(f"[agent STOP] {name} | duplicate stop ignored", client)
        elif res.get("too_old"):
            _emit(f"[agent STOP] {name} | not paired: the only unrecorded {name} start was too old to pair", client)
        elif res.get("history_bad"):
            _emit(f"[agent STOP] {name} | stop was not recorded: agent history is invalid", client)
        else:
            _emit(f"[agent STOP] {name} | {secs} s" + ("" if hit else " | start was not observed"), client)
        if hit:
            try:
                import hook_metrics
                hook_metrics.record("agent_visibility.py", "SubagentStop", "allow", "agent-stop", secs * 1000,
                                    str(data.get("session_id") or ""), client, str(data.get("cwd") or ""), name)
            except Exception:
                pass
    except Exception:
        pass


def main() -> int:
    try:
        import _agentio
        data = _agentio.read_stdin()
        client = _agentio.client(data)
        event = data.get("hook_event_name") or ""
        if event == "SubagentStop":
            announce_stop(data, client)
        elif event == "SubagentStart":
            announce_start({"tool_input": {"subagent_type": data.get("agent_type")}, "cwd": data.get("cwd"),
                            "session_id": data.get("session_id")}, client, source="start",
                           agent_id=str(data.get("agent_id") or ""))
        elif event == "PreToolUse" and _agentio.is_agent_spawn(data):
            # fallback START line when SubagentStart is not delivered; deduped against it and against agent_model_gate
            announce_start(data, client)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
