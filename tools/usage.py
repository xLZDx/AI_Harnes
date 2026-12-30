"""Token usage per ledger task, read from the Claude Code session logs.

Only these fields of a log line are used: type, timestamp, requestId and message.{id, model, usage}. Message content is
never read out. One API response is written as several log lines, so usage is counted once per (message.id, requestId).
ledger.py calls session_ids(), read_sessions() (slow, no lock) and apply() (fast, under the ledger lock).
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
    Returns (first timestamp of the file, everything was readable)."""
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
                    if row.get("type") != "assistant" or not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
                        continue
                    counts = {name: int(msg["usage"].get(raw) or 0) for name, raw in FIELDS}
                    mid, rid = msg.get("id"), row.get("requestId")
                    key = (mid, rid) if mid or rid else (str(path), n)
                    records[key] = {"ts": ts, "model": str(msg.get("model") or "unknown"), "usage": counts, "path": path}
                except (ValueError, TypeError, OverflowError, RecursionError):
                    complete = False
    except OSError:
        complete = False
    return first, complete


def read_session(sid: str) -> dict:
    """{"found", "complete", "records": {key: {role, at, model, usage}}} for one session and its subagents. `at` is the
    time that places the record in a task window: its own time, or for a subagent the time the subagent started."""
    out = {"found": False, "complete": False, "records": {}}
    mains = sorted(projects_dir().glob(f"*/{sid}.jsonl")) if SESSION_ID.fullmatch(sid) else []
    if not mains:
        return out
    complete = True
    records: dict = {}
    owners: dict[Path, tuple[str, float | None]] = {}  # transcript -> (role, subagent start)
    for main in mains:
        _, ok = _read_file(main, records)
        complete &= ok
        owners[main] = ("main", None)
        for path in sorted((main.parent / sid / "subagents").rglob("agent-*.jsonl")):
            start, ok = _read_file(path, records)
            complete &= ok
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
    out["found"], out["complete"] = True, bool(complete)
    return out


def session_ids(data: dict) -> list[str]:
    """Sessions named by ledger events, in the order first seen."""
    return list(dict.fromkeys(e["session"] for e in data.get("events", [])
                              if isinstance(e, dict) and isinstance(e.get("session"), str)))


def read_sessions(sids: list[str]) -> dict:
    return {sid: read_session(sid) for sid in sids}


def _windows(data: dict) -> tuple[dict, set]:
    """({session: [[task, start, end or None]]}, tasks started by a client that recorded no session)."""
    windows: dict[str, list] = {}
    unknown: set[str] = set()
    for e in data.get("events", []):
        kind, task, at = e.get("kind"), e.get("task"), _epoch(e.get("at"))
        if not task or at is None:
            continue
        if kind == "start":
            sid = e.get("session")
            if not sid:
                unknown.add(task)
                continue
            mine = windows.setdefault(sid, [])
            if mine and mine[-1][2] is None:
                mine[-1][2] = at
            mine.append([task, at, None])
        elif (kind == "block" or (kind == "verify" and e.get("result") == "pass")
              or (kind == "review" and e.get("result") == "accepted")):
            for mine in windows.values():
                for w in mine:
                    if w[0] == task and w[2] is None:
                        w[2] = at
    return windows, unknown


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


def apply(data: dict, reads: dict, collected_at: str) -> tuple[int, bool]:
    """Recompute tokens of every task and the unassigned rest (data["tokens_unassigned"]) and overwrite the stored
    values. Figures are stored per source file with the hashes of the requests they cover. A file that no longer holds
    all of them (deleted, truncated, unreadable) keeps what was stored, is marked incomplete, and those requests are not
    counted again from another log. Returns (tasks with data, nothing was missing)."""
    windows, unknown = _windows(data)
    tasks = [t for sprint in data.get("sprints", []) for t in sprint.get("tasks", [])]
    stored: dict = {}  # task id or None (unassigned) -> {file: entry}
    for tid, value in [(t.get("id"), t.get("tokens")) for t in tasks] + [(None, data.get("tokens_unassigned"))]:
        stored[tid] = (value or {}).get("by_file") or {}
    present: dict[str, set] = {}  # file -> requests it holds now
    for read in reads.values():
        for key, r in read["records"].items():
            present.setdefault(r["file"], set()).add(_digest(key, 16))
    lost = {f for files in stored.values() for f, p in files.items() if set(p["keys"]) - present.get(f, set())}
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
            entry = parts.setdefault(task, {}).setdefault(r["file"], {"by_role": {}, "keys": set()})
            entry["keys"].add(digest)
            _add(entry["by_role"], r["role"], r["model"], r["usage"])
    count = 0
    for t in tasks:
        tid = t.get("id")
        complete = tid not in unknown and all(
            reads.get(sid, {}).get("complete") for sid, mine in windows.items() if any(w[0] == tid for w in mine))
        new = _merged(t.get("tokens"), parts.get(tid, {}), lost, complete, collected_at)
        if new:
            t["tokens"] = new
            count += 1
    everything = all(r["complete"] for r in reads.values())
    rest = _merged(data.get("tokens_unassigned"), parts.get(None, {}), lost, everything, collected_at)
    if rest:
        data["tokens_unassigned"] = rest
    return count, everything and not lost
