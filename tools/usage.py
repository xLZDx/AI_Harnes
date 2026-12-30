"""Token usage per ledger task, read from the Claude Code session logs.

Only these fields of a log line are used: type, timestamp, requestId and message.{id, model, usage}. Message content is
never read out. One API response is written as several log lines, so usage is counted once per (message.id, requestId).
ledger.py calls session_ids(), read_sessions() (slow, no lock) and apply() (fast, under the ledger lock).
A task window runs from its `start` to a block, passing verify, accepted review, sprint close or the next `start` of that
session. An accepted review after the verify that closed the window reaches back into it only if that session did
nothing for another task in between. Other rework after a passing verify without a new `start` is unassigned, and a
commit, verify or review recorded outside the task's window marks the task incomplete.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from pathlib import Path

FIELDS = (("input", "input_tokens"), ("output", "output_tokens"),
          ("cache_write", "cache_creation_input_tokens"), ("cache_read", "cache_read_input_tokens"))
SESSION_ID = re.compile(r"[A-Za-z0-9_-]+")


def projects_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def _epoch(value) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _digest(value, size: int) -> str:
    return hashlib.sha1(json.dumps(value).encode("ascii")).hexdigest()[:size]


def _file_id(sid: str, path: Path) -> str:
    """Name of a transcript in the ledger: the session and a hash, so that no local folder name is stored."""
    return f"{sid}:{_digest(path.relative_to(projects_dir()).as_posix(), 12)}"


def _read_file(path: Path, records: dict) -> tuple[float | None, bool]:
    """Add the usage records of one transcript to `records` (a later line replaces an earlier one with the same key).
    Returns (first timestamp of the file, everything was readable and well formed)."""
    first, complete = None, True
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for n, line in enumerate(f):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError("not an object")
                    ts = _epoch(row.get("timestamp"))
                    if ts is not None and (first is None or ts < first):
                        first = ts
                    msg = row.get("message")
                    if row.get("type") != "assistant":
                        continue
                    if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
                        complete = False
                        continue
                    values = [msg["usage"].get(raw) for _, raw in FIELDS]
                    if any(v is not None and (type(v) is not int or v < 0) for v in values):
                        raise ValueError("not a token count")
                    counts = {name: v or 0 for (name, _), v in zip(FIELDS, values)}
                    mid, rid = msg.get("id"), row.get("requestId")
                    # Claude Code's synthetic lines have no requestId and count nothing: they alone may lack one
                    if None in values or ts is None or (any(counts.values()) and not (mid and rid)):
                        complete = False
                    key = (mid, rid) if mid or rid else (str(path), n)
                    records[key] = {"ts": ts, "model": str(msg.get("model") or "unknown"), "usage": counts, "path": path}
                except (ValueError, TypeError, OverflowError, RecursionError):
                    complete = False
    except OSError:
        complete = False
    return first, complete


def read_session(sid: str) -> dict:
    """{"found", "complete", "records": {key: {role, at, model, usage}}} for one session and its subagents. `at` is the
    time that places the record in a task window: its own time, or for a subagent the time the subagent started.
    A found session also has "held": {file: {request hash: (model, usage)}}, every request of each file before
    deduplication."""
    out = {"found": False, "complete": False, "records": {}}
    mains = sorted(projects_dir().glob(f"*/{sid}.jsonl")) if SESSION_ID.fullmatch(sid) else []
    if not mains:
        return out
    complete = True
    records: dict = {}
    held: dict[str, dict] = {}
    owners: dict[Path, tuple[str, float | None]] = {}  # transcript -> (role, subagent start)

    def take(path: Path) -> float | None:
        nonlocal complete
        own: dict = {}
        first, ok = _read_file(path, own)
        complete &= ok
        held[_file_id(sid, path)] = {_digest(key, 16): (r["model"], r["usage"]) for key, r in own.items()}
        for key, r in own.items():
            records.setdefault(key, r)  # the file read first owns a repeated request
        return first

    for main in mains:  # all main logs before any subagent log
        take(main)
        owners[main] = ("main", None)
    for main in mains:
        for path in sorted((main.parent / sid / "subagents").rglob("agent-*.jsonl")):
            start = take(path)
            try:
                role = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8")).get("agentType")
            except (OSError, ValueError, AttributeError):
                role = None
            complete &= bool(role)
            owners[path] = (str(role or "unknown"), start)
    for key, r in records.items():
        role, start = owners[r["path"]]
        out["records"][key] = {"role": role, "at": r["ts"] if role == "main" else start,
                               "model": r["model"], "usage": r["usage"], "file": _file_id(sid, r["path"])}
    out["found"], out["complete"], out["held"] = True, bool(complete), held
    return out


def session_ids(data: dict) -> list[str]:
    """Sessions named by ledger events, in the order first seen."""
    return list(dict.fromkeys(e["session"] for e in data.get("events", [])
                              if isinstance(e, dict) and isinstance(e.get("session"), str)))


def read_sessions(sids: list[str]) -> dict:
    return {sid: read_session(sid) for sid in sids}


def _windows(data: dict) -> tuple[dict, set]:
    """({session: [[task, start, end or None]]}, tasks whose figures cannot be certain): started without a session, worked
    on by a session outside their windows in it, sharing a session with an unfinished task, or with a window still open."""
    windows: dict[str, list] = {}
    doubtful: set[str] = set()
    unfinished: dict[str, set] = {}  # session -> started tasks not yet ended
    worked: list = []  # (session, task, time) of commit, verify and review events
    verified: set = set()  # ids of the windows a passing verify closed; a block or sprint close removes them
    sprints = {s.get("id"): {t.get("id") for t in s.get("tasks", [])} for s in data.get("sprints", [])}
    for e in data.get("events", []):
        kind, task, at, sid = e.get("kind"), e.get("task"), _epoch(e.get("at")), e.get("session")
        if task and sid and (kind in ("commit", "verify", "review") or (kind == "commit-after-close" and e.get("code"))):
            worked.append((sid, task, at))
        if at is None:
            continue
        if kind == "start" and task:
            if not sid:
                doubtful.add(task)
                continue
            others = unfinished.setdefault(sid, set())
            if others - {task}:
                doubtful |= others | {task}
            others.add(task)
            mine = windows.setdefault(sid, [])
            if mine and mine[-1][2] is None:
                mine[-1][2] = at
            mine.append([task, at, None])
            continue
        if kind == "sprint-close":
            ended = sprints.get(e.get("sprint"), set())
        elif task and (kind == "block" or (kind == "verify" and e.get("result") == "pass")
                       or (kind == "review" and e.get("result") == "accepted")):
            ended = {task}
        else:
            continue
        if kind == "verify":
            verified |= {id(w) for mine in windows.values() for w in mine if w[0] in ended and w[2] is None}
        elif kind != "review":
            verified -= {id(w) for mine in windows.values() for w in mine if w[0] in ended}
        for mine in windows.values():
            for w in mine:
                if w[0] in ended and w[2] is None:
                    w[2] = at
        # A review accepted after the verify that closed the window is still work on the task: until the next
        # start of that session its window reaches the review.
        if kind == "review" and e.get("result") == "accepted":
            mine = windows.get(sid) or []
            last = mine[-1] if mine else None
            if (last and last[0] == task and id(last) in verified and last[2] < at
                    and not any(s == sid and t != task and (when is None or last[2] <= when <= at)
                                for s, t, when in worked)):  # work on another task in between: not certainly this one
                last[2] = at
        for others in unfinished.values():
            others -= ended
    doubtful |= {task for sid, task, at in worked  # the end is inside: a verify or review closes its own window
                 if at is None or not any(w[0] == task and w[1] <= at and (w[2] is None or at <= w[2])
                                          for w in windows.get(sid, []))}
    doubtful |= {w[0] for mine in windows.values() for w in mine if w[2] is None}
    return windows, doubtful


def _add(by_role: dict, role: str, model: str, counts: dict) -> None:
    bucket = by_role.setdefault(role, {}).setdefault(model, dict.fromkeys((n for n, _ in FIELDS), 0))
    for name, n in counts.items():
        bucket[name] += n


def _merged(old, by_file: dict, lost: set, complete: bool, collected_at: str) -> dict | None:
    """The new stored value from the old one and {file: {"by_role", "keys"}}, or None to leave the old one alone."""
    old = old if isinstance(old, dict) else {}
    if not by_file and not old.get("by_file"):
        return None
    total: dict = {}
    for part in by_file.values():
        for role, models in part["by_role"].items():
            for model, counts in models.items():
                _add(total, role, model, counts)
    return {**old, "source": "auto", "by_role": total,
            "by_file": {f: {"by_role": p["by_role"], "keys": sorted(p["keys"])} for f, p in sorted(by_file.items())},
            "sessions": sorted({f.split(":")[0] for f in by_file}),
            "complete": complete and not lost.intersection(by_file), "collected_at": collected_at}


def _shrunk(entry: dict, now: dict) -> bool:
    """Whether the requests of a stored entry now add up to less than stored, in any field of any model."""
    old: dict = {}
    new: dict = {}
    for models in entry["by_role"].values():
        for model, counts in models.items():
            _add(old, "", model, counts)
    for key in set(entry["keys"]):
        _add(new, "", *now[key])
    return any(n > new.get("", {}).get(model, {}).get(name, 0)
               for model, counts in old.get("", {}).items() for name, n in counts.items())


def apply(data: dict, reads: dict, collected_at: str) -> tuple[int, bool] | None:
    """Recompute tokens of every task and the unassigned rest (data["tokens_unassigned"]) and overwrite the stored
    values. Figures are stored per source file with the hashes of the requests they cover. A file that no longer holds
    all of them (deleted, truncated, unreadable) or reports smaller values for them keeps what was stored, is marked
    incomplete, and those requests are not counted again from another log. `collected_at` is when the reading started.
    Returns (tasks with data, everything stored is complete), or None and changes nothing when figures of a later reading are already stored."""
    windows, doubtful = _windows(data)
    tasks = [t for sprint in data.get("sprints", []) for t in sprint.get("tasks", [])]
    known = {t.get("id") for t in tasks}
    started = _epoch(collected_at)
    values = [t.get("tokens") for t in tasks] + [data.get("tokens_unassigned")]
    if any((_epoch((v or {}).get("collected_at")) or started) > started for v in values):
        return None
    stored: dict = {}  # task id or None (unassigned) -> {file: entry}
    for tid, value in [(t.get("id"), t.get("tokens")) for t in tasks] + [(None, data.get("tokens_unassigned"))]:
        stored[tid] = (value or {}).get("by_file") or {}
    present: dict[str, dict] = {}  # file -> requests it holds now
    for read in reads.values():
        for f, requests in read.get("held", {}).items():
            present.setdefault(f, {}).update(requests)
    lost = {f for files in stored.values() for f, p in files.items()
            if set(p["keys"]) - set(present.get(f, {})) or _shrunk(p, present.get(f, {}))}
    parts: dict = {}  # task id or None -> {file: {"by_role", "keys"}}
    seen: set = set()  # a resumed session repeats earlier messages: count them once
    for tid, files in stored.items():
        for f, p in files.items():
            if f not in lost:
                continue
            entry = parts.setdefault(tid, {})[f] = {"by_role": {}, "keys": set(p["keys"])}
            seen |= entry["keys"]
            for role, models in p["by_role"].items():
                for model, counts in models.items():
                    _add(entry["by_role"], role, model, counts)
    for sid, read in reads.items():
        for key, r in read["records"].items():
            digest = _digest(key, 16)
            if digest in seen or not any(r["usage"].values()):
                continue
            seen.add(digest)
            task = None
            if r["at"] is not None:
                task = next((w[0] for w in windows.get(sid, []) if w[1] <= r["at"] and (w[2] is None or r["at"] < w[2])), None)
            if task not in known:
                task = None
            entry = parts.setdefault(task, {}).setdefault(r["file"], {"by_role": {}, "keys": set()})
            entry["keys"].add(digest)
            _add(entry["by_role"], r["role"], r["model"], r["usage"])
    count, certain = 0, True
    for t in tasks:
        tid = t.get("id")
        complete = tid not in doubtful and all(
            reads.get(sid, {}).get("complete") for sid, mine in windows.items() if any(w[0] == tid for w in mine))
        new = _merged(t.get("tokens"), parts.get(tid, {}), lost, complete, collected_at)
        if new:
            t["tokens"] = new
            count += 1
            certain &= new["complete"]
    everything = all(r["complete"] for r in reads.values())
    rest = _merged(data.get("tokens_unassigned"), parts.get(None, {}), lost, everything, collected_at)
    if rest:
        data["tokens_unassigned"] = rest
    return count, certain and everything and not lost
