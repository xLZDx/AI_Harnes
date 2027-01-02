#!/usr/bin/env python3
"""Stop + PostToolUse hook: close a session only when the project plan has no open tasks; owe a program report after every PR.

Source of truth is PROJECT_PLAN.md in the project folder (see tools/project_plan.py). Two jobs:

  Stop:
    * Find PROJECT_PLAN.md by walking up from the session cwd. No plan -> log "no-plan" and allow.
    * Active sprint has OPEN tasks (NOT_STARTED / IN_PROGRESS / IN_REVIEW / PARTIAL) -> block (approved plans, live mode)
      or log "would-block" (everything else). Tasks blocked by the operator / an external party / a prohibition must be
      BLOCKED_* in the plan, so they never count. A plan that cannot be trusted (parse problems, empty active sprint,
      unknown status) is reported, never treated as "closed".
    * Enforcement is progress-based, NOT the old "8 blocks then silent release": the no-progress counter resets whenever
      the number of open tasks or git HEAD changes. After MAX_NO_PROGRESS blocks without progress the hook ESCALATEs
      (logged + systemMessage, allowed). It does not treat stop_hook_active as permission to stop.
    * Active sprint closed -> for an approved plan the plan document and its HTML must be committed and pushed
      (operator 2026-11-01: all documents live in the project folder, committed and pushed); the same counter/ESCALATE
      applies so a push that is impossible can never trap the session. The next sprint needs the operator's approval.
    * After `gh pr create|merge` (PostToolUse) a whole-program report is owed: Stop wants a fresh
      reports/*PROJECT_PLAN*.ru.html (or *PROGRAM_STATUS*.ru.html) newer than the PR event; blocks once per PR
      (approved plans, live mode).

Modes (env SESSION_CLOSE_GATE_MODE): live (default), dry-run (log only), off.
Blocking applies only to plans whose front matter says `operator_approved: true` (the operator confirmed the plan);
every other plan is only logged. Fails open on any error, but never silently: state-write failures, unverifiable git
state and ESCALATE are logged and shown with a systemMessage. Stdlib only.
Log and state: _agentio.state_dir("session_close") (session_close_gate.jsonl, session_close_state.json).
Plan tool: tools/project_plan.py next to the hooks folder, or the path in SESSION_CLOSE_PLAN_TOOL; a missing tool is
logged ("no-tool") and the session is not gated.
One file for Claude Code and Codex: shell commands are read through _agentio.shell_command (the Codex shell is the
"Bash" tool name too); where Claude shows a systemMessage, Codex gets the same text on stderr (Codex rejects
unsupported output fields); the Stop block form is identical in both.
"""
from __future__ import annotations

import calendar
import importlib.util
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _agentio  # noqa: E402  shared Claude Code / Codex adapter

_STATE_DIR = _agentio.state_dir("session_close")
LOG = _STATE_DIR / "session_close_gate.jsonl"
STATE = _STATE_DIR / "session_close_state.json"
FINISHED = _STATE_DIR / "finished_agents.json"  # {agent id: unix time it was seen finished}; its own file, never the shared STATE
FINISHED_MAX = 500
TOOL = Path(os.environ.get("SESSION_CLOSE_PLAN_TOOL") or (Path(__file__).resolve().parent.parent / "tools" / "project_plan.py"))
_CODEX = False  # set in main() from the hook payload
MAX_NO_PROGRESS = 5
GIT_TIMEOUT = 5
# The hook is killed at 30 s, which would end the turn unchecked and unsaid. The limit covers the named steps (reading
# the tool-call index, the git calls, the branch list), not every step of the hook.
TIME_LIMIT_S = 20.0
DEADLINE = None  # time.monotonic() by which the Stop check has to be complete
BRANCHES_CUT = False  # the last work_branches() ran out of time
NOTES: list = []  # to be shown at the end of the Stop check
PR_RE = re.compile(r"(?:^|[;&|(]\s*|&&\s*)(?:\w+=\S+\s+)*gh\s+pr\s+(?:create|merge)\b", re.M)


def mode() -> str:
    return os.environ.get("SESSION_CLOSE_GATE_MODE", "live").strip().lower()


def log(rec: dict) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "mode": mode(), **rec}
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass


def warn(text: str) -> None:
    """Visible (non-blocking) message for the operator (Codex: stderr, it has no systemMessage output)."""
    if _CODEX:
        sys.stderr.write("session_close_gate: " + text + "\n")
        return
    print(json.dumps({"systemMessage": "session_close_gate: " + text}, ensure_ascii=False))


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as exc:  # only a file that was read but is not valid JSON is "corrupt"
        log({"event": "state-corrupt", "error": str(exc)[:200]})
        try:  # keep the broken file for diagnosis instead of overwriting it silently
            if STATE.is_file():
                os.replace(STATE, STATE.with_suffix(".corrupt"))
        except OSError:
            pass
        return {}
    except OSError as exc:  # unreadable (permissions, a directory in the way): report, never rename
        log({"event": "state-unreadable", "error": str(exc)[:200]})
        return {}


def save_state(state: dict) -> bool:
    """Atomic write (temp file + replace). Returns False when the state could not be saved."""
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(f".tmp{os.getpid()}")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, STATE)
        return True
    except OSError as exc:
        log({"event": "state-unwritable", "error": str(exc)[:200]})
        return False


def find_plan_dir(cwd: str) -> Path | None:
    p = Path(cwd or ".").resolve()
    for _ in range(8):
        if (p / "PROJECT_PLAN.md").is_file():
            return p
        if p.parent == p:
            break
        p = p.parent
    return None


def load_tool():
    spec = importlib.util.spec_from_file_location("project_plan_tool", TOOL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git_timeout() -> float:
    """The timeout of the next git call; raises OutOfTime when the whole check has no time left."""
    if DEADLINE is None:
        return GIT_TIMEOUT
    left = DEADLINE - time.monotonic()
    if left <= 0:
        raise _agentio.OutOfTime
    return min(GIT_TIMEOUT, max(left, 1.0))


def git(project: Path, *args: str) -> subprocess.CompletedProcess:
    return _agentio.run_git(["-C", str(project), *args], timeout=_git_timeout())  # never raises: failure = returncode != 0


def git_head(project: Path) -> str:
    try:
        return git(project, "rev-parse", "HEAD").stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


PLAN_PATHS = ["PROJECT_PLAN.md", "reports/*PROJECT_PLAN*"]


def docs_unsynced(project: Path) -> str:
    """'' = synced; 'uncommitted: ...' / 'committed but not pushed ...' = not synced; '?reason' = cannot be verified."""
    try:
        st = git(project, "status", "--porcelain", "-uall", "--", *PLAN_PATHS)
        if st.returncode != 0:
            return "?git status failed: " + (st.stderr.strip()[:120] or str(st.returncode))
        dirty = [ln for ln in st.stdout.splitlines() if ln.strip()]
        if dirty:
            return "uncommitted: " + ", ".join(ln[3:] for ln in dirty[:4])
        up = git(project, "rev-parse", "--abbrev-ref", "@{upstream}")
        if up.returncode != 0:
            return "?no upstream branch, push state unverifiable"
        ahead = git(project, "log", "--oneline", "@{upstream}..HEAD", "--", *PLAN_PATHS)
        if ahead.returncode != 0:
            return "?git log failed: " + ahead.stderr.strip()[:120]
        if ahead.stdout.strip():
            return f"committed but not pushed ({len(ahead.stdout.splitlines())} commit(s))"
    except (OSError, subprocess.SubprocessError) as exc:
        return "?git unavailable: " + str(exc)[:120]
    return ""


def block(reason: str) -> None:
    print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))


def on_post_tool_use(data: dict) -> None:
    cmd = _agentio.shell_command(data)
    if not cmd or not PR_RE.search(cmd):
        return
    if _agentio.command_succeeded(data) is not True:  # failed or unprovable (unknown Codex shape): record nothing
        log({"event": "pr-event", "verdict": "not-succeeded", "cmd": cmd[:120]})
        return
    plan_dir = find_plan_dir(data.get("cwd") or "")
    if not plan_dir:
        log({"event": "pr-event", "verdict": "no-plan", "cmd": cmd[:120]})
        return
    state = load_state()
    state.setdefault("pr", {})[str(plan_dir)] = {"ts": time.time(), "cmd": cmd[:160], "blocked": False}
    if save_state(state):
        log({"event": "pr-event", "verdict": "recorded", "project": str(plan_dir), "cmd": cmd[:120]})
    else:
        warn("could not record the PR event (state file not writable); the program report will not be enforced for this PR")


def fresh_report(plan_dir: Path, since: float) -> bool:
    rep = plan_dir / "reports"
    if not rep.is_dir():
        return False
    for pattern in ("*PROJECT_PLAN*.ru.html", "*PROGRAM_STATUS*.ru.html"):
        for f in rep.glob(pattern):
            if f.stat().st_mtime > since:
                return True
    return False


def no_progress(state: dict, key: str, sig: str) -> int:
    """Consecutive blocks with an unchanged signature (1 on the first block / after progress)."""
    rec = state.setdefault("tasks", {}).get(key, {})
    count = rec.get("n", 0) + 1 if rec.get("sig") == sig else 1
    state["tasks"][key] = {"sig": sig, "n": count}
    return count


LEDGER_MAX_BLOCKS = 5          # no-progress blocks before the release
LEDGER_MAX_SECONDS = 30 * 60   # or this long since the first block of the streak
LEDGER_GAP_SECONDS = 5 * 60    # a pause longer than this between two stops starts a new streak
MINE_RE = re.compile(r"ledger\.py\s+(?:start|verify|review|tokens|block)\s+['\"]?([A-Za-z0-9_.-]+)|Task:\s*([A-Za-z0-9_.-]+)")
OPEN_STATES_SKIP = ("done",)


def _ledger_root_of(path: str) -> Path | None:
    try:
        p = Path(path)
        if not p.is_absolute():
            return None
        p = p.resolve()
        for d in [p, *p.parents][:12]:
            if (d / ".harness" / "ledger.json").is_file():
                return d
    except (OSError, ValueError):
        pass
    return None


def _start_cwd(tp: str) -> str:
    """The cwd the session started in (first transcript row that carries one); '' when unknown."""
    try:
        from _turn import _rows
        for r in _rows(tp) if tp else []:
            if isinstance(r.get("cwd"), str) and r["cwd"]:
                return r["cwd"]
    except Exception:  # noqa: BLE001
        pass
    return ""


# ---- what the gate needs from the tool calls of the whole log -------------------------------------------------------
# Only derived facts are kept between runs: paths and task ids, never command or message text.
_FACTS: dict = {}
EDIT_TOOL_NAMES = ("Edit", "Write", "NotebookEdit", "MultiEdit")
RECENT = 60  # work_branches looks at this many of the latest paths


def _new_facts() -> dict:
    return {"edits": [], "last_edits": [], "last_gitc": [], "commit_dirs": [], "mine": []}


def _feed_facts(facts: dict, chunk: bytes) -> dict:
    once = {key: dict.fromkeys(facts[key]) for key in ("edits", "commit_dirs", "mine")}  # ordered sets
    for raw in chunk.splitlines():
        if not _agentio._may_hold_tool_use(raw):
            continue
        for r in _agentio._line_records(raw.decode("utf-8", errors="replace"), 0):
            if r.get("kind") != "tool_use":
                continue
            inp = r.get("input") if isinstance(r.get("input"), dict) else {}
            if r.get("name") in EDIT_TOOL_NAMES:
                for key in ("file_path", "notebook_path"):
                    if inp.get(key):
                        once["edits"][str(inp[key])] = None
                        facts["last_edits"].append(str(inp[key]))
            command = str(inp.get("command") or "")
            for m in MINE_RE.finditer(command):
                once["mine"][m.group(1) or m.group(2)] = None
            for m in GIT_C_RE.finditer(command):
                facts["last_gitc"].append(m.group(1) or m.group(2) or m.group(3))
            cmd = str(inp.get("command") or inp.get("cmd") or "")
            if "commit" in cmd:
                for rx in COMMIT_DIR_RES:
                    for m in rx.finditer(cmd):
                        once["commit_dirs"][_msys_path(m.group(1))] = None
    for key, values in once.items():
        facts[key] = list(values)
    for key in ("last_edits", "last_gitc"):
        facts[key] = facts[key][-RECENT:]
    return facts


def tool_facts(tp: str) -> dict:
    """The facts of the whole log: from the saved index plus the bytes added since (empty when unreadable)."""
    if tp not in _FACTS:
        facts = _new_facts()
        try:
            with Path(tp).open("rb") as fh:
                facts, tail = _agentio.indexed_log("session_close", tp, fh, _agentio._file_end(fh), _new_facts,
                                                   _feed_facts, DEADLINE)
                if tail:
                    facts = _feed_facts(facts, tail)
        except (OSError, TypeError, ValueError):
            facts = _new_facts()
        _FACTS[tp] = facts
    return _FACTS[tp]


def ledger_projects(data: dict) -> tuple[dict, set]:
    """({root: worked}, my task ids). Priority (GPT-PM plan round 1, MAJOR-05): the git/ledger root of the session cwd, then the
    ledger roots of ABSOLUTE paths in this session's Edit/Write/NotebookEdit calls. Shell text is used only to find task ids
    this session started or reported (ledger.py start|verify|review <ID>, `Task: <ID>` trailers), never to pick a project."""
    roots: dict[Path, bool] = {}
    mine: set[str] = set()
    cwd_root = _ledger_root_of(_start_cwd(data.get("transcript_path") or "") or data.get("cwd") or "")  # start cwd, not a cwd the session moved to
    if cwd_root:
        roots[cwd_root] = True
    tp = data.get("transcript_path") or ""
    if tp:
        facts = tool_facts(tp)
        for path in facts["edits"]:  # reading a file does not tie the session to its project: only edits count
            root = _ledger_root_of(path)
            if root:
                roots[root] = True
        mine.update(facts["mine"])
    return roots, mine


GIT_C_RE = re.compile(r"\bgit(?:\.exe)?\s+-C\s+(?:\"([^\"]+)\"|'([^']+)'|([^\s;&|)]+))")


def _branch_of(path: str) -> str | None:
    """Branch checked out in the work copy that holds path (a file or folder); None when unknown or detached."""
    try:
        p = Path(path)
        if not p.is_absolute():
            return None
        p = p.resolve()
        while not p.is_dir() and p.parent != p:
            p = p.parent
        try:
            return _agentio.current_branch(p)
        except _agentio.GitUnusual:
            pass
        r = _agentio.run_git(["-C", str(p), "symbolic-ref", "--short", "-q", "HEAD"], timeout=_git_timeout())
        out = r.stdout.strip() if r.returncode == 0 else ""
        return out or None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def work_branches(data: dict) -> list[str]:
    """B71: branches of the work copies this session works in: folders of Edit/Write paths and of `git -C <dir>` commands
    (most recent first), then the cwd, then the session start folder. The ledger sits in the main checkout, whose own branch says nothing about
    which sprint this session belongs to."""
    tp = data.get("transcript_path") or ""
    facts = tool_facts(tp) if tp else _new_facts()
    edits, gitc = facts["last_edits"], facts["last_gitc"]
    activity = gitc + edits  # reversed below: edits (real work) outrank `git -C` folders, which may only be read
    # Precedence (S27 GPT-PM round 1): what the session actually worked in, most recent first, then the cwd, then the start
    # folder. A session that starts in the main checkout (whose branch may name another open sprint) and then works in a
    # worktree belongs to the worktree's sprint.
    paths = list(reversed(activity))[:60] + [data.get("cwd") or "", _start_cwd(tp)]
    out: list[str] = []
    seen: set[str] = set()
    global BRANCHES_CUT
    BRANCHES_CUT = False
    for i, p in enumerate(paths):
        if not p:
            continue
        key = p if os.path.isdir(p) else os.path.dirname(p)  # one git call per folder, not per file
        if key in seen:
            continue
        if len(seen) >= 24 and i < len(paths) - 2:  # a bounded number of git calls at Stop; cwd and start folder are always read
            continue
        seen.add(key)
        try:
            _git_timeout()  # the check has a time limit
            b = _branch_of(p)
        except _agentio.OutOfTime:
            BRANCHES_CUT = True  # the task check still runs with the branches found so far
            break
        if b and b not in out:
            out.append(b)
    return out


def pick_sprint(led: dict, branches: list[str]) -> dict | None:
    """The unclosed sprint of the first work-copy branch that names one, else the first unclosed sprint."""
    unclosed = [s for s in led["sprints"] if s.get("state") != "closed"]
    for b in branches:
        hit = next((s for s in unclosed if s.get("branch") == b), None)
        if hit:
            return hit
    return unclosed[0] if unclosed else None


def open_tasks_of(sprint: dict, mine: set, quiet: bool = False) -> list[tuple[str, str]]:
    """Tasks of this sprint that are neither done, nor validly blocked or disposed of."""
    out = []
    for t in sprint["tasks"]:
        blocked = t.get("blocked")
        valid_block = _agentio.valid_blocked_marker(blocked)  # same contract as the push gate
        bad_disposition = (t.get("state") in _agentio.DISPOSITION_STATES
                           and not _agentio.valid_disposition(t))  # NB-01: open, as the push gate refuses it
        if not bad_disposition and (t.get("state") in OPEN_STATES_SKIP or valid_block
                                    or _agentio.valid_disposition(t)):
            continue
        if mine and t["id"] not in mine:
            continue  # attribution does not depend on the state: with own ids, only own tasks hold this session
        if not mine and not quiet:
            log({"event": "stop", "verdict": "ownership-unknown", "task": str(t["id"]), "state": str(t["state"])})  # kept, bounded release
        out.append((str(t["id"]), str(t["state"])))
    return out


def ledger_open_tasks(root: Path, mine: set, branches: list[str] | None = None) -> list[tuple[str, str]] | None:
    """Open tasks of the sprint that this session should finish (the unclosed sprint of its work-copy branch, else the
    first unclosed one); None = ledger unreadable."""
    try:
        led = json.loads((root / ".harness" / "ledger.json").read_text(encoding="utf-8"))
        sprint = pick_sprint(led, branches or [])
        return [] if sprint is None else open_tasks_of(sprint, mine)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration):
        return None


def ledger_stop(data: dict, msg: str, waiting: list | None = None) -> bool:
    """Tasks-left check on the Harness v2 ledger (S7-T2). True = handled (blocked or released), caller stops."""
    roots, mine = ledger_projects(data)
    if not roots:
        log({"event": "stop", "verdict": "no-ledger-project", "cwd": data.get("cwd")})
        return False
    state = load_state()
    streaks = state.setdefault("ledger", {})
    branches = work_branches(data)
    note = ""
    if BRANCHES_CUT:
        note = (f"the {TIME_LIMIT_S:.0f} s time limit was reached while reading branches, so the list of work branches "
                "may be incomplete and the sprint checked may not be this session's")
        log({"event": "stop", "verdict": "branches-incomplete", "found": branches})
        NOTES.append(note)
    for root in roots:
        tasks = ledger_open_tasks(root, mine, branches)
        key = str(root)
        if tasks is None:
            log({"event": "stop", "verdict": "ledger-unreadable", "project": key})
            warn(f"the ledger of {root} cannot be read; the tasks-left check is skipped (fix .harness/ledger.json)")
            continue
        key = f"{data.get('session_id') or 'nosession'}|{key}"  # a streak belongs to ONE session in ONE project
        for k in [k for k, v in streaks.items() if time.time() - float((v or {}).get("last", 0)) > 24 * 3600]:
            streaks.pop(k, None)  # old streaks of other sessions do not pile up
        if not tasks:
            streaks.pop(key, None)
            continue
        if msg.endswith("?"):
            log({"event": "stop", "verdict": "allow-question", "project": key, "open": len(tasks)})
            continue
        if waiting:  # an own FRESH agent is running: ending the turn is valid, so the open tasks are logged, not blocked
            for aid, age in waiting[:6]:
                log({"event": "stop", "verdict": "allow-waiting-for-agent", "project": key, "open": len(tasks),
                     "detail": f"waiting for agent {aid}, age {age}s"})
            continue
        sig = "|".join(f"{i}:{s}" for i, s in sorted(tasks))
        rec = streaks.get(key) or {}
        now_ts = time.time()
        if rec.get("sig") == sig and now_ts - float(rec.get("last", now_ts)) <= LEDGER_GAP_SECONDS:
            rec["n"] = rec.get("n", 0) + 1
        else:  # progress (signature changed) or a long pause (the operator came back): a fresh streak
            rec = {"sig": sig, "n": 1, "first": now_ts}
        rec["last"] = now_ts
        streaks[key] = rec
        if not save_state(state):
            warn("state file not writable; not blocking on open ledger tasks")
            continue
        listing = ", ".join(f"{i} ({s})" for i, s in tasks)
        if rec["n"] > LEDGER_MAX_BLOCKS or now_ts - rec["first"] > LEDGER_MAX_SECONDS:
            reason = "no-progress-blocks" if rec["n"] > LEDGER_MAX_BLOCKS else "30-minutes"
            log({"event": "stop", "verdict": "ESCALATE", "why": "ledger-release", "release_reason": reason, "project": key, "open": listing})
            if not rec.get("metric_ok"):  # the release happened; its metrics row is retried until it is in the file (rid = no double count)
                rec["released"] = True
                try:
                    import hashlib
                    import hook_metrics
                    rid = hashlib.sha1(f"{key}|{rec.get('first')}".encode("utf-8")).hexdigest()[:16]
                    if hook_metrics.record("session_close_gate.py", "Stop", "release", "ledger-" + reason, 0, str(data.get("session_id") or ""),
                                           _agentio.client(data), str(root), rid=rid):
                        rec["metric_ok"] = True
                except Exception:
                    pass
                save_state(state)
            warn(f"{len(tasks)} open task(s) in {root} and no progress ({reason}); releasing the session: {listing}")
            continue
        log({"event": "stop", "verdict": "block" if mode() == "live" else "would-block", "why": "ledger-open-tasks",
             "project": key, "open": listing, "no_progress": rec["n"]})
        if mode() == "live":
            if note:
                NOTES.remove(note)  # said inside the block: the output stays one JSON object
            block((f"Note: {note}. " if note else "") + f"TASKS LEFT in {root.name}: {listing}. Continue with the next open task now. A task that cannot proceed is marked with "
                  f"`ledger.py block <ID> --class OPERATOR|EXTERNAL|PROHIBITED --cause \"<verified cause>\"` (a cause you checked), never by "
                  f"stopping. (Release after {LEDGER_MAX_BLOCKS} blocks without progress or 30 minutes.)")
            return True
    return False


ASYNC_LAUNCH_RE = re.compile(r"Async agent launched successfully", re.I)
AGENT_ID_RE = re.compile(r"agentId:\s*([A-Za-z0-9_-]+)")
NOTIF_ID_RE = re.compile(r"<task-id>\s*([A-Za-z0-9_-]+)\s*</task-id>")
STILL_RUNNING_RE = re.compile(r"waiting on its own background work|background work of its own still running", re.I)
RESUMED_RE = re.compile(r'"resumedAgentId"\s*:\s*"([A-Za-z0-9_-]+)"')
NOTIF_HEAD_RE = re.compile(r"<(?:summary|status)>(.*?)</(?:summary|status)>", re.I | re.S)
PENDING_MAX_AGE = 30 * 60  # a launch older than this without a notification is treated as dead, not as "still running"


def _row_texts(row: dict) -> list[tuple[str, str]]:
    """[(role, text)] of one transcript row; role 'result' for tool results, 'text' for everything else."""
    msg = row.get("message") if isinstance(row.get("message"), dict) else {}
    content = msg.get("content")
    out: list[tuple[str, str]] = []
    if isinstance(content, str):
        return [("text", content)]
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "tool_result":
            c = b.get("content")
            out.append(("result", c if isinstance(c, str) else " ".join(str(x.get("text", "")) for x in c or [] if isinstance(x, dict))))
        elif b.get("type") == "text":
            out.append(("text", str(b.get("text") or "")))
    if isinstance(row.get("toolUseResult"), (dict, str)):
        out.append(("result", json.dumps(row["toolUseResult"], ensure_ascii=False)[:2000] if isinstance(row["toolUseResult"], dict) else row["toolUseResult"]))
    return out


_RUN_LOGGED: set = set()  # keys already logged in this run (reset at the start of pending_agents_aged)


def _log_once(key: tuple, rec: dict) -> None:
    if key in _RUN_LOGGED:
        return
    _RUN_LOGGED.add(key)
    log(rec)


def _read_finished() -> tuple[dict[str, float], str]:
    """(cache, status). status: ok | missing | corrupt (invalid UTF-8, unparsable JSON, too deep, wrong shape; logged once per run,
    cache = empty) | unreadable (OS error other than a missing file, logged, cache = empty). Never raises."""
    try:
        for attempt in range(4):  # a read overlapping another process's os.replace can raise PermissionError on Windows
            try:
                text = FINISHED.read_text(encoding="utf-8")
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.05)
        raw = json.loads(text)
        if not isinstance(raw, dict):
            raise TypeError("finished cache is " + type(raw).__name__ + ", not an object")
        return {str(k): float(v) for k, v in raw.items()}, "ok"
    except FileNotFoundError:
        return {}, "missing"
    except OSError as exc:
        _log_once(("unreadable",), {"event": "finished-cache", "verdict": "unreadable", "error": str(exc)[:200]})
        return {}, "unreadable"
    except Exception as exc:  # noqa: BLE001  UnicodeDecodeError/ValueError, RecursionError, TypeError, ...: fail closed, corrupt = empty
        _log_once(("corrupt",), {"event": "finished-cache", "verdict": "corrupt", "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
        return {}, "corrupt"


def _load_finished() -> dict[str, float]:
    """{id: unix time}. Any read or shape error = empty (fail-safe: the transcript replay still decides)."""
    return _read_finished()[0]


def _save_finished(done: dict[str, float], removed=()) -> bool:
    """B40: merge into the file under its own lock: read the current file, union with `done` (ids in `removed`, i.e. explicitly
    resumed agents, are dropped), keep the FINISHED_MAX newest by time, atomic write. A corrupt file is always rewritten.
    Lock not taken in time or file unreadable = nothing written, logged, False. The file is only a cache: the replay of the
    transcript's resume rows decides which ids are finished. A merge can re-add an id that another process still had on disk
    and this run removed; the next replay discards it again."""
    try:
        with _agentio.file_lock(FINISHED, wait=1.0, stale=10.0) as got:
            if not got:
                log({"event": "finished-cache", "verdict": "lock-timeout", "ids": len(done)})
                return False
            disk, status = _read_finished()
            if status == "unreadable":
                log({"event": "finished-cache", "verdict": "write-skipped-unreadable"})
                return False
            merged = dict(disk)
            for k, v in done.items():
                merged[k] = max(v, merged.get(k, v))
            for k in removed:
                merged.pop(k, None)
            if status == "ok" and merged == disk:
                return True  # nothing new on disk (a corrupt or missing file is still written)
            keep = dict(sorted(merged.items(), key=lambda kv: kv[1])[-FINISHED_MAX:])
            _agentio.atomic_write_text(FINISHED, json.dumps(keep))  # temp file + os.replace, retried on winerror 5/32
            return True
    except OSError as exc:
        log({"event": "finished-cache", "verdict": "write-failed", "error": str(exc)[:200]})
        return False


def pending_agents_aged(transcript_path: str) -> list[tuple[str, int]]:
    """[(id, age in seconds)] of background agents launched in this transcript (tool result 'Async agent launched successfully' + agentId) that have no
    later <task-notification> with the same <task-id>. Transcript only; [] when unreadable or on any error."""
    try:
        _RUN_LOGGED.clear()
        from _turn import _rows
        rows = _rows(transcript_path) if transcript_path else []
        pending: dict[str, float] = {}
        finished_before = _load_finished()
        finished_map = dict(finished_before)
        finished = set(finished_map)
        now = time.time()
        for r in rows:
            if r.get("isSidechain"):
                continue
            for role, text in _row_texts(r):
                if role == "result" and ASYNC_LAUNCH_RE.search(text):
                    m = AGENT_ID_RE.search(text)
                    if m:
                        try:
                            ts = calendar.timegm(time.strptime(str(r.get("timestamp"))[:19], "%Y-%m-%dT%H:%M:%S"))  # stamps are UTC
                            pending.setdefault(m.group(1), ts)
                        except (ValueError, TypeError, OverflowError):
                            # no usable launch time on THIS row: it proves nothing, so it is not added; a row that
                            # repeats an earlier timed launch (Claude writes the launch result twice, the copy has no
                            # timestamp) must not remove that launch, or the gate forces work while agents run
                            pass
                if role == "result":
                    for m in RESUMED_RE.finditer(text):  # SendMessage resumed a finished agent: running again from now
                        try:
                            pending[m.group(1)] = calendar.timegm(time.strptime(str(r.get("timestamp"))[:19], "%Y-%m-%dT%H:%M:%S"))
                            finished.discard(m.group(1))
                            finished_map.pop(m.group(1), None)  # an explicit SendMessage resume is the only way back
                        except (ValueError, TypeError, OverflowError):
                            pass
                if "<task-notification>" in text:
                    for block in text.split("<task-notification>")[1:]:
                        inner = block.split("</task-notification>")[0]
                        m = NOTIF_ID_RE.search(block)
                        if not NOTIF_HEAD_RE.search(inner):  # B41: no <summary>/<status> at all = malformed block, changes nothing, but is logged
                            _log_once(("notif", m.group(1) if m else ""),
                                      {"event": "task-notification", "verdict": "ignored-no-summary-or-status", "id": m.group(1) if m else ""})
                            continue
                        if not m:
                            continue
                        aid = m.group(1)
                        # B14/B15: the interim phrase counts only inside <summary> (or <status>), never in the result text
                        head = " ".join(x.group(1) for x in NOTIF_HEAD_RE.finditer(inner))
                        if STILL_RUNNING_RE.search(head) and aid not in finished:
                            # an interim notice: the agent stopped a turn but its own background work still runs
                            try:
                                pending[aid] = calendar.timegm(time.strptime(str(r.get("timestamp"))[:19], "%Y-%m-%dT%H:%M:%S"))
                            except (ValueError, TypeError, OverflowError):
                                pass
                        else:
                            pending.pop(aid, None)
                            finished.add(aid)  # an id that finished never counts as running again
                            finished_map.setdefault(aid, now)
        if finished_map != finished_before:
            removed_ids = set(finished_before) - set(finished_map)
            try:
                removed = removed_ids  # explicit SendMessage resumes
                saved = _save_finished(finished_map, removed) if removed else _save_finished(finished_map)
                if not saved and removed:  # the file may still list resumed ids: this run's decision must not use them
                    finished.difference_update(removed)
                    for a in removed:
                        finished_map.pop(a, None)
                    log({"event": "finished-cache", "verdict": "resume-not-persisted", "ids": sorted(removed)[:6]})
            except Exception as exc:  # noqa: BLE001  a failed write only loses the cache; the replay still applies
                _log_once(("save-error",), {"event": "finished-cache", "verdict": "save-error", "error": f"{type(exc).__name__}: {str(exc)[:160]}"})
                if removed_ids:
                    finished.difference_update(removed_ids)
        return [(a, max(0, int(now - ts))) for a, ts in pending.items() if now - ts <= PENDING_MAX_AGE and a not in finished]
    except Exception:  # noqa: BLE001  detection must never break a gate
        return []


def pending_agents(transcript_path: str) -> list[str]:
    """Ids only of pending_agents_aged()."""
    return [a for a, _ in pending_agents_aged(transcript_path)]


def _norm(p) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _msys_path(s: str) -> str:
    s = s.strip().strip("\"'")
    m = re.match(r"^/([A-Za-z])/(.*)$", s)  # Git Bash path /d/Repo -> D:/Repo
    return f"{m.group(1).upper()}:/{m.group(2)}" if m else s


COMMIT_DIR_RES = (
    re.compile(r"git\s+-C\s+(\"[^\"]+\"|'[^']+'|\S+)[^;&|\n]*?\bcommit\b"),
    re.compile(r"\bcd\s+(\"[^\"]+\"|'[^']+'|[^\s;&|]+)\s*(?:&&|;)[^\n]*?\bgit\s+commit\b"),
)


def session_scope(data: dict) -> tuple[set, str]:
    """(normalized plan-dir paths of this session's own work, description). Own work = the session start cwd, repos of files this
    session Edit/Write-ed, repos where it ran `git commit` (git -C <dir> / cd <dir> && git commit). Repos only read never count."""
    dirs: list[str] = []
    tp = data.get("transcript_path") or ""
    start = ""
    if tp:
        try:
            from _turn import _rows
            for r in _rows(tp):
                if isinstance(r.get("cwd"), str) and r["cwd"]:
                    start = r["cwd"]
                    break
        except Exception:  # noqa: BLE001
            pass
        facts = tool_facts(tp)
        dirs += [str(Path(p).parent) for p in facts["edits"] if Path(p).is_absolute()]
        dirs += [d for d in facts["commit_dirs"] if Path(d).is_absolute()]
    dirs.append(start or str(data.get("cwd") or ""))
    out = set()
    for d in dirs:
        if not d:
            continue
        pd = find_plan_dir(d)
        if pd:
            out.add(_norm(pd))
    return out, ("start=" + (start or "payload-cwd"))


def agents_running(data: dict) -> list[str]:
    return pending_agents(data.get("transcript_path") or "")


def on_stop(data: dict) -> None:
    if _agentio.operator_paused(data):
        log({"event": "stop", "verdict": "operator-paused"})
        return
    aged = pending_agents_aged(data.get("transcript_path") or "")
    running = [a for a, _ in aged]
    if running:  # waiting for an own fresh background agent is not a stall: a short status line is a valid end of turn
        log({"event": "stop", "verdict": "waiting-for-own-agents", "agents": running[:6],
             "ages_s": {a: age for a, age in aged[:6]}})
    msg0 = data.get("last_assistant_message") or ""
    if not msg0 and _CODEX:
        msg0 = _agentio.last_assistant_text(data)
    if ledger_stop(data, msg0.rstrip(), waiting=aged):
        return
    if running:  # stall/ask verdicts are skipped while an own agent runs
        return
    plan_dir = find_plan_dir(data.get("cwd") or "")
    if not plan_dir:
        log({"event": "stop", "verdict": "no-plan", "cwd": data.get("cwd")})
        return
    scope, how = session_scope(data)
    if not scope:
        log({"event": "stop", "verdict": "plan-scope-unknown", "project": str(plan_dir), "how": how})
        return
    if _norm(plan_dir) not in scope:  # cwd moved to a repo this session only read or visited: its plan is not this session's business
        log({"event": "stop", "verdict": "plan-out-of-scope", "project": str(plan_dir), "own": sorted(scope)[:4], "how": how})
        return
    if not TOOL.is_file():
        log({"event": "stop", "verdict": "no-tool", "tool": str(TOOL)})
        warn(f"plan tool {TOOL} not found, so the project plan in {plan_dir} is NOT checked; "
             "set SESSION_CLOSE_PLAN_TOOL in ~/.harness-hooks/config.json")
        return
    tool = load_tool()
    plan = tool.load(plan_dir)
    meta = plan["meta"]
    approval = str(meta.get("operator_approved", "")).strip().lower()
    approved = approval == "true"
    live = mode() == "live"
    enforce = live and approved
    state = load_state()
    msg = data.get("last_assistant_message") or ""
    if not msg and _CODEX:  # Codex may send null here; read the transcript instead
        msg = _agentio.last_assistant_text(data)
    msg = msg.rstrip()
    base = {"event": "stop", "project": str(plan_dir), "approved": approved}
    if approval not in ("", "true", "false"):
        log({**base, "verdict": "approval-invalid", "value": approval[:40]})
        warn(f"operator_approved has an unrecognised value {approval[:40]!r} in {plan_dir}\\PROJECT_PLAN.md (use true or false); treated as false")

    # 1. report owed after a PR
    pr = (state.get("pr") or {}).get(str(plan_dir))
    if pr and not pr.get("done"):
        if fresh_report(plan_dir, pr["ts"]):
            pr["done"] = True
            save_state(state)
        elif not pr.get("blocked"):
            pr["blocked"] = True
            if not save_state(state):
                warn("could not persist the PR report debt; not blocking")
            else:
                log({**base, "verdict": "block" if enforce else "would-block", "why": "report-after-pr"})
                if enforce:
                    block("PROGRAM REPORT OWED after the PR: run `python .harness-tools/report.py` (or tools/report.py in Harness_v2) and hand over "
                          "reports/<PROJECT>_PROGRAM_STATUS_LIVE.ru.html, the ONE global report format (operator order 2026-11-11/12). "
                          "Do not use project_plan.py render or any other layout.")
                    return

    # 2. open tasks in the active sprint
    n_open, text = tool.check(plan_dir)
    if n_open < 0:
        log({**base, "verdict": "plan-unreadable", "detail": text})
        if approved:
            warn(f"the approved plan in {plan_dir} cannot be trusted ({text}); the session close is NOT gated until it is fixed")
        return
    if n_open == 0:
        why = docs_unsynced(plan_dir) if approved else ""
        if why.startswith("?"):
            log({**base, "verdict": "docs-unverifiable", "detail": why})
            warn(f"plan documents could not be verified as committed and pushed ({why[1:]})")
            return
        if not why:
            log({**base, "verdict": "sprint-closed", "active": meta.get("active_sprint"), "approved_sprints": meta.get("approved_sprints")})
            return
        count = no_progress(state, f"docs|{plan_dir}", f"{why}|{git_head(plan_dir)}")
        if not save_state(state):
            warn("state file not writable; not blocking on unsynced plan documents")
            return
        if count > MAX_NO_PROGRESS:
            log({**base, "verdict": "ESCALATE", "why": "docs-unsynced", "detail": why})
            warn(f"plan documents in {plan_dir} still not synced after {count - 1} blocks ({why}); releasing the session")
            return
        log({**base, "verdict": "block" if enforce else "would-block", "why": "docs-unsynced", "docs": why, "no_progress": count})
        if enforce:
            block(f"PROJECT PLAN DOCUMENTS NOT SYNCED ({why}). Commit PROJECT_PLAN.md and reports/*PROJECT_PLAN*.html in the project folder and push them. "
                  f"Sprint {meta.get('active_sprint')} is closed: ask the operator before starting the next sprint.")
        return
    if msg.endswith("?"):
        log({**base, "verdict": "allow-question", "open": n_open})
        return
    key = f"{data.get('session_id') or 'default'}|{plan_dir}"
    count = no_progress(state, key, f"{n_open}|{git_head(plan_dir)}")
    if not save_state(state):
        warn("state file not writable; not blocking on open tasks (the no-progress counter cannot be kept)")
        return
    if count > MAX_NO_PROGRESS:
        log({**base, "verdict": "ESCALATE", "open": n_open, "no_progress_blocks": count - 1, "detail": text})
        warn(f"{n_open} open task(s) in {plan_dir} and no progress after {count - 1} blocks; releasing the session ({text})")
        return
    log({**base, "verdict": "block" if enforce else "would-block", "open": n_open, "no_progress": count, "detail": text})
    if enforce:
        block(f"PROJECT PLAN HAS OPEN TASKS ({text}). Continue the next open task of the active sprint now; mark a task BLOCKED_OPERATOR / "
              f"BLOCKED_EXTERNAL in PROJECT_PLAN.md only with a verified cause. Do not start another sprint without operator approval.")


def warn_config_once() -> None:
    """One stderr warning line when the machine config names missing paths; repeated only when the set changes.
    Informational: never blocks and never raises."""
    try:
        problems = _agentio.config_path_problems()
        sig = "|".join(problems)
        state = load_state()
        if state.get("config_warned", "") == sig:
            return
        if problems:
            sys.stderr.write("session_close_gate: config path problems: " + "; ".join(problems) + "\n")
        state["config_warned"] = sig
        save_state(state)
    except Exception:  # noqa: BLE001  a self-check must never break the gate
        pass


def emit(printed: str) -> None:
    """Print everything the handlers said as at most one JSON object: the block, with all messages in it."""
    objects = []
    for line in printed.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            value = None
        if isinstance(value, dict):
            objects.append(value)
        elif line.strip():
            sys.stderr.write(line + "\n")
    if not objects:
        return
    out = dict(next((o for o in objects if "decision" in o), {}))
    messages = [o["systemMessage"] for o in objects if o.get("systemMessage")]
    if messages:
        out["systemMessage"] = "; ".join(messages)
    print(json.dumps(out or objects[0], ensure_ascii=False))


def main() -> int:
    """Run the hook and print its one answer, also when the check fails half way."""
    printed = io.StringIO()
    try:
        with contextlib.redirect_stdout(printed):
            return _main()
    finally:
        emit(printed.getvalue())


def _main() -> int:
    global _CODEX, DEADLINE
    if mode() == "off":
        return 0
    data = json.loads(sys.stdin.read() or "{}")
    _CODEX = _agentio.client(data) == "codex"
    if data.get("agent_type"):
        return 0
    event = data.get("hook_event_name") or ("PostToolUse" if "tool_name" in data else "Stop")
    # Claude and Codex sessions share one state file: serialize the load-change-save cycle
    with _agentio.file_lock(STATE) as got:
        DEADLINE = time.monotonic() + TIME_LIMIT_S  # waiting for the lock is not part of the check
        if not got:
            log({"event": event, "verdict": "lock-timeout"})
        if event == "PostToolUse":
            on_post_tool_use(data)
        elif event == "Stop":
            warn_config_once()
            try:
                on_stop(data)
            except _agentio.OutOfTime:  # reported, never a block: the next stop continues from the saved index
                log({"event": event, "verdict": "check-timeout", "limit_s": TIME_LIMIT_S})
                NOTES.append(f"the check did not finish within {TIME_LIMIT_S:.0f} s, so this turn's open tasks and "
                             "project plan were NOT fully checked")
            if NOTES:
                warn("; ".join(NOTES))
                NOTES.clear()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        log({"event": "error", "traceback": traceback.format_exc()[-1500:]})
        raise SystemExit(0)
