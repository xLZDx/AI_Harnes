#!/usr/bin/env python3
"""PostToolUse: one line per successful edit or shell call of a session (stage 4 of docs/DESIGN_EVENT_FORMAT.md).

The log is a SECOND source next to the transcript, never a replacement. A reader may only use it to find MORE edits
than the transcript shows (union), so a missing, damaged, cut or forged log can never turn a refusal into a pass.
Never use it as proof that something was done, run or presented.

A line holds the time, the tool name, "edit"/"shell" and two flags; no command text, path, output or prompt.
<state>/event_log/<hash of the session id>.jsonl, at most MAX_BYTES per session and FILES_KEPT sessions.
A logging failure never blocks the tool: this hook prints nothing and always exits 0; the last failure is kept as one
line in <state>/event_log/error.txt when that folder can be written.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _agentio  # noqa: E402

MAX_BYTES = 256_000
FILES_KEPT = 64


def log_path(session_id: str) -> Path:
    name = hashlib.sha256(session_id.encode("utf-8", "replace")).hexdigest()[:32]
    return _agentio.state_dir("event_log") / f"{name}.jsonl"


def record(data: dict) -> None:
    session = str(data.get("session_id") or "")
    shell, edit = _agentio.is_shell(data), _agentio.is_edit(data)
    if not session or not (shell or edit) or _agentio.command_succeeded(data) is False:
        return
    from plan_first_gate import is_mutation  # the same test the reader applies to transcript calls
    line = json.dumps({"ts": time.time(), "tool": _agentio.tool_name(data), "kind": "shell" if shell else "edit",
                       "mutating": is_mutation(data), "agent": bool(data.get("agent_type") or data.get("agent_id"))})
    path = log_path(session)
    new = not path.exists()
    with _agentio.file_lock(path, wait=1.0, stale=10.0) as got:
        with path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n" + line + "\n")  # the leading break closes a line that an earlier crash left unfinished
        if got and path.stat().st_size > MAX_BYTES:
            kept = path.read_bytes()[-MAX_BYTES // 2:].split(b"\n")[1:]
            _agentio.atomic_write_text(path, b"\n".join(kept).decode("utf-8", "replace"))
    if new:
        for old in sorted(path.parent.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)[:-FILES_KEPT]:
            prune(old)


def prune(log: Path) -> None:
    """Remove a session's log with its lock and left-over temporary files; what is in use stays."""
    for item in (log, log.with_name(log.name + ".lock.os"), *log.parent.glob(f".{log.name}.*.tmp"),
                 log.with_name(log.name + ".lock")):
        try:
            item.rmdir() if item.is_dir() else item.unlink()
        except OSError:
            pass


def note_failure(error: Exception) -> None:
    """One line, overwritten each time: that logging fails and with what kind of error (no path, no content)."""
    try:
        when = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _agentio.atomic_write_text(_agentio.state_dir("event_log") / "error.txt",
                                   f"{when} {type(error).__name__} errno={getattr(error, 'errno', None)}\n")
    except Exception:
        pass


UNKNOWN_TURN_SECONDS = 3600


def turn_mutated(session_id, marker: str) -> bool:
    """True when the log holds a changing call of the main session at or after `marker` (the timestamp of the turn's
    human message). An empty marker (the transcript could not be read) looks at the last UNKNOWN_TURN_SECONDS. False
    means "the log adds nothing", never "nothing changed". Never raises."""
    try:
        if marker == "":
            since = time.time() - UNKNOWN_TURN_SECONDS
        else:
            start = datetime.fromisoformat(str(marker).replace("Z", "+00:00"))
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            since = start.timestamp()
        path = log_path(str(session_id or ""))
        if not session_id or not path.is_file():
            return False
        with path.open("rb") as fh:
            rows = _agentio.tail_rows(fh, MAX_BYTES)
    except Exception:
        return False
    return any(isinstance(r, dict) and r.get("mutating") is True and r.get("agent") is False
               and type(r.get("ts")) in (int, float) and r["ts"] >= since for r in rows)


def main() -> int:
    try:
        record(_agentio.read_stdin())
    except Exception as error:
        note_failure(error)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
