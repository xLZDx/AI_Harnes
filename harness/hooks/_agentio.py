"""One reader for hook input from Claude Code and Codex, so every hook works in both.

Claude Code and Codex send almost the same hook JSON on stdin. They differ in four places:
  * shell tool name: Claude "Bash" or "PowerShell"; Codex "Bash" (also for exec_command);
  * file edits: Claude Edit/Write/MultiEdit/NotebookEdit with tool_input.file_path;
    Codex "apply_patch" with the patch text in tool_input.command (or tool_input.input);
  * subagent spawn: Claude "Agent" / "Task" with tool_input.subagent_type; Codex "spawn_agent" with agent_type;
  * transcript JSONL: Claude {"type": "user"|"assistant", "message": {...}};
    Codex {"type": "response_item", "payload": {"type": "message"|"function_call"|...}}.
Hooks call these helpers instead of reading the raw fields. Stdlib only; never raises on bad input.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections import deque
from pathlib import Path

def load_machine_config() -> None:
    """Machine-specific settings (paths, project lists) live outside git in ~/.harness-hooks/config.json
    (or HARNESS_HOOK_CONFIG): a flat {"ENV_NAME": "value"} map. Each value becomes an environment default, so a
    real environment variable still wins. See config.example.json for the keys."""
    path = Path(os.environ.get("HARNESS_HOOK_CONFIG") or Path.home() / ".harness-hooks" / "config.json")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return
    if isinstance(cfg, dict):
        for k, v in cfg.items():
            # a value still holding a template placeholder ("<...>") is ignored, never used as a literal path
            if isinstance(k, str) and k.isupper() and isinstance(v, str) and v.strip() and not v.lstrip().startswith("<"):
                os.environ.setdefault(k, os.path.expandvars(os.path.expanduser(v)))


load_machine_config()


def _client_from_argv() -> str:
    """build.py writes `--harness-client=claude|codex` into every hook command; it is removed from sys.argv so the
    hook's own argument handling never sees it."""
    import sys
    for i, a in enumerate(list(sys.argv[1:]), start=1):
        if a.startswith("--harness-client="):
            del sys.argv[i]
            return a.split("=", 1)[1].strip().lower()
    return ""


CLIENT = _client_from_argv()

SHELL_TOOLS = {"Bash", "PowerShell", "exec_command", "shell", "local_shell"}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch"}
AGENT_TOOLS = {"Agent", "Task", "spawn_agent"}
QUESTION_TOOLS = {"AskUserQuestion", "request_user_input"}
PATCH_PATH_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+?)\s*$|^\*\*\* Move to: (.+?)\s*$", re.M)


def read_stdin() -> dict:
    import sys
    try:
        raw = sys.stdin.buffer.read().decode("utf-8-sig", errors="replace")
        data = json.loads(raw) if raw.strip() else {}
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def client(data: dict) -> str:
    """'codex' or 'claude'. The installed command says which (--harness-client); without it only positive evidence
    in the payload counts (a Codex transcript path or a turn_id), never the environment."""
    if CLIENT in ("claude", "codex"):
        return CLIENT
    tp = str(data.get("transcript_path") or "").replace("\\", "/").lower()
    if "/.codex/" in tp or data.get("turn_id"):
        return "codex"
    return "claude"


def normalize(payload) -> dict:
    """One hook payload shape for every client. A Claude Code or Codex payload is returned as a copy; an Antigravity
    `toolCall` payload gets the same field names, with its own tool name kept under "source_tool". Values are not
    validated here: each caller keeps its own refusals."""
    if not isinstance(payload, dict):
        return {}
    call = payload.get("toolCall")
    if not isinstance(call, dict):
        return dict(payload)
    name = call.get("name")
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    shell = name == "run_command"  # map only the shell executable this operating system exposes
    return {
        "hook_event_name": payload.get("hookEventName"),
        "source_tool": name,
        "tool_name": ("PowerShell" if os.name == "nt" else "Bash") if shell else str(name or ""),
        "tool_input": {"command": args.get("CommandLine")} if shell else args,
        "tool_response": payload.get("toolResponse"),
        "cwd": payload.get("cwd"),
        "session_id": str(payload.get("conversationId") or ""),
        "tool_use_id": str(call.get("id") or ""),
    }


def tool_name(data: dict) -> str:
    return str(data.get("tool_name") or "")


def tool_input(data: dict) -> dict:
    ti = data.get("tool_input")
    return ti if isinstance(ti, dict) else {}


def is_shell(data: dict) -> bool:
    return tool_name(data) in SHELL_TOOLS


def shell_command(data: dict) -> str:
    """The shell command text, or '' when the call is not a shell call."""
    if not is_shell(data):
        return ""
    ti = tool_input(data)
    cmd = ti.get("command", ti.get("cmd", ""))
    if isinstance(cmd, list):
        cmd = " ".join(str(x) for x in cmd)
    return str(cmd or "")


def shell_kind(data: dict) -> str:
    """'powershell' or 'bash' (Codex on Windows runs PowerShell under the Bash tool name)."""
    if tool_name(data) == "PowerShell":
        return "powershell"
    if client(data) == "codex" and os.name == "nt":
        return "powershell"
    return "bash"


def is_edit(data: dict) -> bool:
    return tool_name(data) in EDIT_TOOLS


def edited_paths(data: dict) -> list[str]:
    """Files an edit call writes: Claude file_path / notebook_path, Codex patch headers."""
    if not is_edit(data):
        return []
    ti = tool_input(data)
    if tool_name(data) == "apply_patch":
        patch = str(ti.get("command") or ti.get("input") or ti.get("patch") or ti.get("raw") or "")
        return [a or b for a, b in PATCH_PATH_RE.findall(patch)]
    p = ti.get("file_path") or ti.get("notebook_path")
    return [str(p)] if p else []


def is_agent_spawn(data: dict) -> bool:
    return tool_name(data) in AGENT_TOOLS


def agent_type(data: dict) -> str:
    ti = tool_input(data)
    return str(ti.get("subagent_type") or ti.get("agent_type") or data.get("agent_type") or "")


def is_question(data: dict) -> bool:
    return tool_name(data) in QUESTION_TOOLS


def _text_of(content) -> str:
    """Text inside a message/tool-output content value of either client."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        for k in ("text", "content", "output"):
            if k in content:
                return _text_of(content[k])
        return ""
    if isinstance(content, list):
        return "\n".join(t for t in (_text_of(c) for c in content) if t)
    return ""


_AUTOMATED_STATUS_TEXT_RE = re.compile(r"^tools?\s+loaded\.?$", re.I)


def _untrusted_origin(source: dict) -> bool:
    """Reject explicitly supplied origins unless they identify a human operator."""
    if not isinstance(source, dict) or "origin" not in source:
        return False  # Older transcripts omit origin entirely.
    origin = source["origin"]
    if isinstance(origin, dict):
        kind = origin.get("kind")
    elif isinstance(origin, str):
        kind = origin
    else:
        return True
    return not isinstance(kind, str) or kind.casefold() not in ("human", "user")


def _transcript_row_ids(obj: dict, timestamp: str | None) -> tuple[str | None, list[str] | None]:
    """Return a stable primary ID plus identity aliases, including the prior full-row hash."""
    sources = [obj]
    message = obj.get("message")
    payload = obj.get("payload")
    if isinstance(message, dict):
        sources.append(message)
    if isinstance(payload, dict):
        sources.append(payload)
        nested_message = payload.get("message")
        if isinstance(nested_message, dict):
            sources.append(nested_message)

    def digest(value: object) -> str | None:
        try:
            return hashlib.sha256(json.dumps(
                value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")).hexdigest()
        except (TypeError, ValueError, UnicodeError, RecursionError):
            return None

    message_values = sorted({
        value.strip()
        for source in sources
        for key in ("uuid", "message_id", "messageId")
        if isinstance(source, dict)
        and isinstance(value := source.get(key), str)
        and value.strip()
    })
    timestamp_id = digest({"version": 1, "timestamp": timestamp}) \
        if isinstance(timestamp, str) and timestamp.strip() else None
    message_ids = [
        value_id for value in message_values
        if (value_id := digest({"version": 1, "message_identity": value})) is not None
    ]
    legacy_identity_ids = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("uuid", "message_id", "messageId"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                identity_id = digest({
                    "version": 1, "identity_key": key, "identity_value": value.strip(),
                })
                if identity_id:
                    legacy_identity_ids.append(identity_id)
    if timestamp_id:
        # Keep the timestamp as the primary identity even when richer identity metadata appears later.
        stable_id = timestamp_id
        aliases = [*message_ids, *legacy_identity_ids]
    elif message_ids:
        stable_id = message_ids[0]
        aliases = [*message_ids[1:], *legacy_identity_ids]
    else:
        return None, None

    legacy_id = digest(obj)
    if not legacy_id:
        return None, None
    if legacy_id != stable_id and legacy_id not in aliases:
        aliases.append(legacy_id)
    return stable_id, list(dict.fromkeys(alias for alias in aliases if alias != stable_id))


def _claude_records(obj: dict):
    t = obj.get("type")
    if t == "attachment":
        # Keep a turn boundary even when the attachment is not trusted as operator text.
        yield {"kind": "user_boundary", "text": ""}
        if obj.get("isCompactSummary") or obj.get("isMeta") or obj.get("isSidechain"):
            return
        attachment = obj.get("attachment") or {}
        origin = attachment.get("origin") if isinstance(attachment, dict) else None
        if (not isinstance(attachment, dict) or attachment.get("type") != "queued_command"
                or not isinstance(origin, dict) or origin.get("kind") != "human"):
            return
        prompt = attachment.get("prompt")
        if isinstance(prompt, list):
            text = "".join(b.get("text", "") for b in prompt
                           if isinstance(b, dict) and b.get("type") == "text")
            if text.strip():
                yield {"kind": "user", "text": text, "whole_user": True}
        return
    if t not in ("user", "assistant"):
        return
    msg = obj.get("message") or {}
    if not isinstance(msg, dict):
        if t == "user":
            yield {"kind": "user_boundary", "text": ""}
        return
    content = msg.get("content")
    if t == "user":
        tool_results_only = isinstance(content, list) and bool(content) and all(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        )
        status_text = content if isinstance(content, str) else (
            "\n".join(b.get("text", "") for b in content)
            if isinstance(content, list) and all(isinstance(b, dict) and b.get("type") == "text" for b in content)
            else ""
        )
        if not tool_results_only and not _AUTOMATED_STATUS_TEXT_RE.fullmatch(status_text.strip()):
            # A rejected or injected user row must invalidate stale authorization; tool outputs and
            # the exact automated status row do not begin a new operator turn.
            yield {"kind": "user_boundary", "text": ""}
    if obj.get("isCompactSummary") or obj.get("isMeta") or obj.get("isSidechain"):
        return
    if _untrusted_origin(obj):
        return
    if isinstance(content, str):
        yield {"kind": t, "text": content, "whole_user": t == "user"}
        return
    whole_user = t == "user" and isinstance(content, list) and all(
        isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) for b in content
    )
    if whole_user:
        yield {"kind": "user", "text": "\n".join(b["text"] for b in content), "whole_user": True}
        return
    for b in content or []:
        if not isinstance(b, dict):
            continue
        bt = b.get("type")
        if bt == "text":
            yield {"kind": t, "text": b.get("text") or ""}
        elif bt == "tool_use":
            yield {"kind": "tool_use", "name": b.get("name") or "", "input": b.get("input") or {}}
        elif bt == "tool_result":
            yield {"kind": "tool_result", "text": _text_of(b.get("content"))}


CODEX_INJECTED_RE = re.compile(r"^\s*<(environment_context|user_instructions|turn_aborted|subagent_notification"
                               r"|codex_internal_context|hook_prompt)\b"
                               r"|^\s*# AGENTS\.md instructions", re.I)


def _codex_records(obj: dict):
    if obj.get("type") != "response_item":
        return
    p = obj.get("payload") or {}
    pt = p.get("type")
    if pt == "message":
        role = p.get("role")
        text = _text_of(p.get("content"))
        automated_status = role == "user" and _AUTOMATED_STATUS_TEXT_RE.fullmatch(text.strip())
        if role == "user" and not automated_status:
            # A rejected/injected newest user row must prevent stale-message authorization.
            yield {"kind": "user_boundary", "text": ""}
        if any(source.get(flag) for source in (obj, p) for flag in ("isCompactSummary", "isMeta", "isSidechain")):
            return
        if any(_untrusted_origin(source) for source in (obj, p)):
            return
        valid_user = role == "user" and isinstance(p.get("content"), list) and all(
            isinstance(b, dict) and b.get("type") == "input_text" and isinstance(b.get("text"), str)
            for b in p["content"]
        )
        if valid_user:
            operator_text = _operator_instruction_text(text)
            if operator_text is None:
                yield {
                    "kind": "user",
                    "text": "",
                    "whole_user": True,
                    "authorization_invalid": True,
                }
            elif operator_text.strip():
                yield {"kind": "user", "text": operator_text, "whole_user": True}
        elif role == "assistant":
            yield {"kind": "assistant", "text": text}
    elif pt in ("function_call", "custom_tool_call", "local_shell_call"):
        args = p.get("arguments", p.get("input", p.get("action", {})))
        if isinstance(args, str):
            try:
                parsed = json.loads(args)
            except (ValueError, RecursionError):
                parsed = None
            # what cannot be read as an object is kept: a function call's arguments as "raw", free tool input as "input"
            args = parsed if isinstance(parsed, dict) else {"raw" if pt == "function_call" else "input": args}
        yield {"kind": "tool_use", "name": p.get("name") or pt, "input": args if isinstance(args, dict) else {}}
    elif pt in ("function_call_output", "custom_tool_call_output", "local_shell_call_output"):
        yield {"kind": "tool_result", "text": _text_of(p.get("output"))}


def _line_records(line: str, source_line: int) -> list[dict]:
    """The records of one transcript line: the single definition used by the full and the partial readers."""
    out: list[dict] = []
    if not line.strip():
        return out
    try:
        obj = json.loads(line)
    except ValueError:
        out.append({"kind": "user", "text": "", "whole_user": True,
                    "authorization_invalid": True, "source_line": source_line})
        return out
    if not isinstance(obj, dict):
        out.append({"kind": "user", "text": "", "whole_user": True,
                    "authorization_invalid": True, "source_line": source_line})
        return out
    source_timestamp = obj.get("timestamp")
    if not isinstance(source_timestamp, str):
        source_timestamp = None
    # Only an explicit top-level transcript-row field can correlate a
    # host prompt event with this row. Never infer it from row UUIDs.
    # Claude Code writes `promptId` in transcript rows and `prompt_id` in hook payloads. Two spellings that
    # disagree, or a present spelling that is not a string (null included), identify nothing.
    row_ids = [obj[key] for key in ("promptId", "prompt_id") if key in obj]
    transcript_prompt_id = (row_ids[0] if row_ids and all(isinstance(item, str) for item in row_ids)
                            and len({item.lower() for item in row_ids}) == 1 else None)
    payload = obj.get("payload") if obj.get("type") == "response_item" else None
    message = obj.get("message")
    user_like = (
        obj.get("type") == "user" or obj.get("role") == "user"
        or (isinstance(message, dict) and message.get("role") == "user")
        or (isinstance(payload, dict) and payload.get("role") == "user")
    )
    attachment = obj.get("attachment")
    origin_sources = (obj, payload, attachment)
    untrusted_origin = any(
        source.get(flag) for source in origin_sources if isinstance(source, dict)
        for flag in ("isCompactSummary", "isMeta", "isSidechain")
    ) or any(_untrusted_origin(source) for source in origin_sources)
    try:
        row_records = (_codex_records(obj) if obj.get("type") == "response_item"
                       else _claude_records(obj))
        emitted_user = False
        emitted_tool_result = False
        for record in row_records:
            if record.get("kind") == "user_boundary":
                # Preserve the turn boundary before any later adapter failure.
                out.append(record)
            elif record.get("kind") == "user" and record.get("whole_user"):
                emitted_user = True
                if untrusted_origin:
                    continue
                source_id, source_alias_ids = _transcript_row_ids(obj, source_timestamp)
                if source_id and source_alias_ids is not None:
                    out.append({**record, "source_id": source_id,
                                "source_alias_ids": source_alias_ids,
                                "source_line": source_line,
                                "source_timestamp": source_timestamp,
                                "prompt_id": transcript_prompt_id})
                else:
                    out.append({**record, "authorization_invalid": True})
            else:
                emitted_tool_result |= record.get("kind") == "tool_result"
                out.append(record)
    except Exception:
        if user_like and not untrusted_origin:
            out.append({"kind": "user", "text": "", "whole_user": True,
                        "authorization_invalid": True, "source_line": source_line})
        return out  # one malformed row must not hide the rest of the transcript
    if user_like and not untrusted_origin and not emitted_user and not emitted_tool_result:
        out.append({"kind": "user", "text": "", "whole_user": True,
                    "authorization_invalid": True, "source_line": source_line})
    return out


def records(transcript_path) -> list[dict]:
    """Transcript records with their source row identity for single-use authorization checks.
    A Claude user message that only carries tool results is not a 'user' record."""
    out: list[dict] = []
    try:
        path = Path(transcript_path)
        with path.open(encoding="utf-8", errors="replace") as fh:
            for source_line, line in enumerate(fh, start=1):
                out.extend(_line_records(line, source_line))
    except (OSError, TypeError, ValueError):
        return []
    return out


def iter_tail_rows(fh, max_bytes=None, *, text=False, last_lines=None):
    """Parsed JSON rows of the last `max_bytes` of an open binary transcript (all of it when None), oldest first, one
    at a time: the reader holds one line, not the file. The limit is the caller's own. A line cut by the limit and a
    line that does not parse are skipped. `text` decodes with errors replaced before splitting; `last_lines` keeps only
    that many lines before parsing."""
    fh.seek(0, 2)
    size = fh.tell()
    cut = max_bytes is not None and size > max_bytes
    fh.seek(size - max_bytes if cut else 0)

    def lines():
        left, first = size - fh.tell(), True
        while left > 0:
            raw = fh.readline(left)  # never past the size seen at the start: the log may still be growing
            if not raw:  # shorter than its own size: what was read is not the whole log
                raise OSError("transcript ended before its measured size")
            left -= len(raw)
            parts = raw.decode("utf-8", errors="replace").splitlines() if text else [raw]
            yield from parts[1:] if first and cut else parts
            first = False

    for line in (lines() if last_lines is None else deque(lines(), maxlen=last_lines)):
        line = line.strip()
        if line:
            try:
                yield json.loads(line)
            except (ValueError, RecursionError):
                pass


def tail_rows(fh, max_bytes=None, *, text=False, last_lines=None) -> list:
    """iter_tail_rows() as a list, for callers with a limit."""
    return list(iter_tail_rows(fh, max_bytes, text=text, last_lines=last_lines))


# ---- partial readers ----------------------------------------------------------------------------------------------
# Session logs reach hundreds of MB. These read them without building records() for the whole file, and give the same
# values. Lines are split like text mode splits them (\n, \r\n, \r), decoded utf-8 with errors replaced.


def _file_end(fh) -> int:
    fh.seek(0, 2)
    return fh.tell()


def _reverse_lines(fh, end: int, block: int = 1 << 16):
    """Lines of the first `end` bytes, last line first, terminators removed."""
    pos, held, size = end, b"", block
    while pos > 0:
        step = min(size, pos)
        pos -= step
        fh.seek(pos)
        parts = (fh.read(step) + held).splitlines(keepends=True)
        if pos > 0:
            held = parts.pop(0) if parts else b""  # its start may be in an earlier block
            size = block if parts else size * 2  # a very long line: grow instead of re-splitting it many times
        for part in reversed(parts):
            yield part.rstrip(b"\r\n")


def _forward_lines(fh, end: int):
    """Lines of the first `end` bytes in file order, terminators removed."""
    fh.seek(0)
    left, held = end, []
    while left > 0:
        block = fh.read(min(1 << 22, left))
        if not block:
            break
        left -= len(block)
        cut = block.rfind(b"\n") + 1
        if not cut:
            held.append(block)
            continue
        held.append(block[:cut])
        yield from b"".join(held).splitlines()
        held = [block[cut:]]
    yield from b"".join(held).splitlines()


def _check_time(deadline, left: int) -> None:
    if deadline is not None and left > 0 and time.monotonic() >= deadline:
        raise OutOfTime


def _count_lines(fh, end: int, deadline=None) -> int:
    fh.seek(0)
    left, count, last = end, 0, b""
    while left > 0:
        chunk = fh.read(min(1 << 20, left))
        if not chunk:
            break
        left -= len(chunk)
        if left > 3 << 20:  # like indexed_log: a log of one 4 MB block is always finished
            _check_time(deadline, left)
        count += chunk.count(b"\n")
        if b"\r" in chunk:
            count += chunk.count(b"\r") - chunk.count(b"\r\n")
        if last == b"\r" and chunk[:1] == b"\n":
            count -= 1  # one \r\n cut by the chunk border
        last = chunk[-1:]
    return count + (1 if last not in (b"", b"\n", b"\r") else 0)


def _turn_from(fh, end: int, deadline=None) -> list[dict]:
    """_current_turn_records(records(...)) read backwards from the end of the file."""
    total = _count_lines(fh, end, deadline)
    later: list[list[dict]] = []
    for back, raw in enumerate(_reverse_lines(fh, end)):
        if back and not back % 1000:
            _check_time(deadline, 1)
        recs = _line_records(raw.decode("utf-8", errors="replace"), total - back)
        boundary = next((i for i in range(len(recs) - 1, -1, -1) if recs[i]["kind"] == "user_boundary"), None)
        if boundary is not None:
            later.append(recs[boundary:])
            break
        later.append(recs)
    return [r for recs in reversed(later) for r in recs]


# A JSON writer never escapes ASCII letters, but JSON allows it: such a line is always parsed.
_ESCAPED_ASCII_RE = re.compile(rb"\\u00[4-7]")
# The exact start of a Claude row whose message begins with a tool result: it can never be a whole user message.
_TOOL_RESULT_ROW_RE = re.compile(
    rb'"message":\{"role":"user","content":\[\{(?:"tool_use_id":"[^"\\]*",)?"type":"tool_result"')


def _has_escaped_ascii(raw: bytes) -> bool:
    return b"\\u00" in raw and bool(_ESCAPED_ASCII_RE.search(raw))


def _may_hold_user_message(raw: bytes) -> bool:
    """False only when the line cannot give a `user` record that a whole-log scan uses.

    Used only for rows OUTSIDE the current turn (known source ids, earlier user rows) and for the pause/resume commands.
    The current turn, which holds the authorizing message and any "authorization invalid" record, is read without a
    filter (_turn_from), so skipping a line here can never grant or keep an authorization.

    Skipped: (1) a line that looks like one JSON object, names no user row and no escaped letters; (2) a Claude row
    whose message starts with a tool result and has no text part, second message, user marker or attachment after it.
    Anything else is parsed, including every line that does not start with "{" and end with "}". A line in braces that
    is not valid JSON gives only an invalid record without text or id, which these scans never use."""
    line = raw.strip()
    if not (line.startswith(b"{") and line.endswith(b"}")):
        return True
    if _has_escaped_ascii(raw):
        return True
    if b'"user"' not in raw and b"queued_command" not in raw:
        return False
    at = raw.find(b'"message":')
    start = _TOOL_RESULT_ROW_RE.match(raw, at) if at >= 0 else None
    if not start or b'"attachment"' in raw or b"queued_command" in raw:
        return True
    end = start.end()
    return any(raw.find(mark, end) >= 0 for mark in (b'"text"', b'"message"', b'"user"'))


def _may_hold_tool_use(raw: bytes) -> bool:
    """False only when the line cannot give a `tool_use` record (Claude "tool_use", Codex "..._call")."""
    return b'"tool_use"' in raw or b'_call"' in raw or _has_escaped_ascii(raw)


def user_and_turn_records(transcript_path) -> tuple[list[dict], list[dict]]:
    """(every whole user record of the log, the records of the current turn), both from one snapshot of the file."""
    try:
        with Path(transcript_path).open("rb", buffering=1 << 20) as fh:
            end = _file_end(fh)
            turn = _turn_from(fh, end)
            users: list[dict] = []
            for source_line, raw in enumerate(_forward_lines(fh, end), start=1):
                if _may_hold_user_message(raw):
                    users.extend(r for r in _line_records(raw.decode("utf-8", errors="replace"), source_line)
                                 if r.get("kind") == "user" and r.get("whole_user"))
    except (OSError, TypeError, ValueError):
        return [], []
    return users, turn


# ---- a derived state of the log, kept between runs -----------------------------------------------------------------
INDEX_FILES_KEPT = 64
INDEX_STATE_MAX = 2_000_000


class OutOfTime(Exception):
    """A hook's own time limit is reached before its check is complete."""


# The version of each saved state; a file of another version is never read and is pruned with the rest. Raise it when
# a rule that derives the state changes: "session_close" for MINE_RE, GIT_C_RE, COMMIT_DIR_RES or _feed_facts
# (session_close_gate.py) and _may_hold_tool_use or _line_records (here); "readable" for _check_rows or
# _is_human_turn_start (unverified_claim_gate.py).
INDEX_VERSIONS = {"session_close": 1, "readable": 1}
TMP_KEPT_S = 24 * 3600  # a temporary file left by a killed write is removed after this


def indexed_log(kind: str, transcript_path, fh, end: int, initial, feed, deadline=None):
    """(state over the whole lines of the first `end` bytes, the unfinished last line).

    `feed(state, chunk)` adds whole lines to a JSON state. The cache keeps the state with the length and sha256 of the
    bytes it covers, so a later run parses only the new bytes. The covered bytes are still read and hashed every run to
    prove them unchanged: cheap, but linear in the log. A state holds flags, texts and lists of texts. A shorter or
    rewritten log or a damaged cache means a full read. The unfinished last line is returned, never cached. At the `deadline` (time.monotonic) the progress is
    saved, so the next run continues, and OutOfTime is raised."""
    index = state_dir("transcript_index")
    name = hashlib.sha256(str(Path(transcript_path).absolute()).encode("utf-8", "replace")).hexdigest()[:32]
    path = index / f"{kind}-v{INDEX_VERSIONS.get(kind, 1)}-{name}.json"
    done, digest, state = 0, "", initial()
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        kept = saved["state"]
        if (type(saved["size"]) is int and 0 < saved["size"] <= end and set(kept) == set(state)
                and all(type(kept[k]) is type(state[k]) for k in state)
                and all(type(x) is str for v in kept.values() if isinstance(v, list) for x in v)):
            fh.seek(saved["size"] - 1)
            if fh.read(1) != b"\n":
                raise ValueError("the saved offset is not a line end")
            done, digest, state = saved["size"], str(saved["sha256"]), kept
    except (OSError, ValueError, KeyError, TypeError):
        pass
    hasher = hashlib.sha256()
    fh.seek(0)
    left = done
    while left > 0:
        chunk = fh.read(min(1 << 20, left))
        if not chunk:
            break
        hasher.update(chunk)
        left -= len(chunk)
    if done and (left or hasher.hexdigest() != digest):
        done, state, hasher = 0, initial(), hashlib.sha256()
    fh.seek(done)
    size, held, late = done, [], False
    while fh.tell() < end and not late:
        block = fh.read(min(1 << 22, end - fh.tell()))
        if not block:
            break
        cut = block.rfind(b"\n") + 1
        if not cut:
            held.append(block)
            continue
        held.append(block[:cut])
        chunk = b"".join(held)
        held = [block[cut:]]
        state = feed(state, chunk)
        hasher.update(chunk)
        size += len(chunk)
        late = deadline is not None and time.monotonic() >= deadline and fh.tell() < end
    if size != done:
        try:
            text = json.dumps({"size": size, "sha256": hasher.hexdigest(), "state": state})
            if len(text) <= INDEX_STATE_MAX:
                atomic_write_text(path, text)
                for old in sorted(index.glob("*.json"), key=lambda p: p.stat().st_mtime)[:-INDEX_FILES_KEPT]:
                    old.unlink()
                for old in index.glob(".*.tmp"):
                    if time.time() - old.stat().st_mtime > TMP_KEPT_S:
                        old.unlink()
        except OSError:
            pass  # another process pruned or replaced it
    if late:
        raise OutOfTime
    return state, b"".join(held)


# ---- git files ------------------------------------------------------------------------------------------------------
# HEAD and the refs read without starting git, only where that is exactly right; anything else raises GitUnusual and
# the caller asks git.
SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


class GitUnusual(Exception):
    """The git files are not in the plain layout: ask git."""


def read_git_file(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise GitUnusual from exc


def git_dirs(path):
    """(git dir, common git dir) of the work copy rooted at path; None when it is no longer a work copy."""
    dot = Path(path) / ".git"
    if not any((d / ".git").exists() for d in (Path(path), *Path(path).parents)) and "GIT_DIR" not in os.environ:
        return None  # a leftover folder outside every repository
    if dot.is_dir():
        gitdir = dot
    else:
        text = read_git_file(dot) if dot.is_file() else None
        if not text or not text.startswith("gitdir: "):
            raise GitUnusual
        gitdir = Path(path) / text[8:]
        if not gitdir.exists():
            return None  # the worktree's record is gone: git refuses such a folder too
    common = read_git_file(gitdir / "commondir")
    common = Path(os.path.normpath(gitdir / common)) if common else gitdir
    if not common.is_dir() or (common / "reftable").exists():
        raise GitUnusual
    return gitdir, common


def git_ref_sha(common, name, depth=0):
    """Commit id of a full ref name, or None when there is no such ref."""
    text = read_git_file(common / name) if (common / name).is_file() else None
    if text is None:
        for line in (read_git_file(common / "packed-refs") or "").splitlines():
            sha, _, ref = line.partition(" ")
            if ref == name:
                text = sha
                break
    if text is None:
        return None
    if text.startswith("ref: ") and depth < 5:
        return git_ref_sha(common, text[5:], depth + 1)
    if not SHA_RE.fullmatch(text):
        raise GitUnusual
    return text


# environment overrides under which the files of a folder are not what git would use
GIT_OVERRIDES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_NAMESPACE")


def current_branch(folder: Path) -> str | None:
    """`git -C folder symbolic-ref --short -q HEAD` from the files; None when there is no repository or HEAD is
    detached."""
    if any(k in os.environ for k in (*GIT_OVERRIDES, "GIT_CEILING_DIRECTORIES")) or ".git" in folder.parts:
        raise GitUnusual
    for root in (folder, *folder.parents):
        if (root / ".git").exists():
            break
        if (root / "HEAD").is_file() and (root / "objects").is_dir():
            raise GitUnusual  # a bare repository
    else:
        return None
    dirs = git_dirs(root)
    if not dirs:
        return None
    gitdir, common = dirs
    head = read_git_file(gitdir / "HEAD")
    if head and SHA_RE.fullmatch(head):
        return None
    if not head or not head.startswith("ref: refs/heads/"):
        raise GitUnusual
    ref, name = head[5:], head[len("ref: refs/heads/"):]
    if (common / ref).is_file() and (read_git_file(common / ref) or "").startswith("ref: "):
        raise GitUnusual
    # git prints a longer name when the short one is ambiguous
    if (gitdir / name).is_file() or (common / name).is_file() or any(
            git_ref_sha(common, full) for full in
            (f"refs/{name}", f"refs/tags/{name}", f"refs/remotes/{name}", f"refs/remotes/{name}/HEAD")):
        raise GitUnusual
    return name


_TOOL_USE_MEMO: dict = {}


def tool_use_records(transcript_path) -> list[dict]:
    """The `tool_use` records of the whole log, as records() gives them; kept for this process while the file is
    unchanged."""
    try:
        with Path(transcript_path).open("rb", buffering=1 << 20) as fh:
            st = os.fstat(fh.fileno())
            key = (str(transcript_path), st.st_size, st.st_mtime_ns)
            if key not in _TOOL_USE_MEMO:
                found: list[dict] = []
                for raw in _forward_lines(fh, st.st_size):
                    if _may_hold_tool_use(raw):
                        found.extend(r for r in _line_records(raw.decode("utf-8", errors="replace"), 0)
                                     if r.get("kind") == "tool_use")
                _TOOL_USE_MEMO[key] = found
    except (OSError, TypeError, ValueError):
        return []
    return _TOOL_USE_MEMO[key]


def _records_backwards(transcript_path, wanted=None):
    """records() from the last one to the first, parsing only as far as the caller reads. `wanted` is a byte test that
    drops lines which cannot hold the record the caller looks for."""
    try:
        fh = Path(transcript_path).open("rb")
    except (OSError, TypeError, ValueError):
        return
    with fh:
        try:
            for raw in _reverse_lines(fh, _file_end(fh)):
                if wanted is None or wanted(raw):
                    # no caller of this reader uses source_line, so lines are not counted
                    yield from reversed(_line_records(raw.decode("utf-8", errors="replace"), 0))
        except (OSError, ValueError):
            return


def _current_turn_records(recs: list[dict]) -> list[dict]:
    """Records after the latest user-row boundary, including rejected/injected rows."""
    for i in range(len(recs) - 1, -1, -1):
        if recs[i]["kind"] == "user_boundary":
            return recs[i:]
    return recs


def current_turn(transcript_path, deadline=None) -> list[dict]:
    """Raises OutOfTime when a `deadline` (time.monotonic) is given and reached."""
    try:
        with Path(transcript_path).open("rb") as fh:
            return _turn_from(fh, _file_end(fh), deadline)
    except (OSError, TypeError, ValueError):
        return []


_INJECTED_XML_TAG_RE = re.compile(
    r"<(\/)?(environment_context|user_instructions|turn_aborted|subagent_notification|"
    r"codex_internal_context|hook_prompt)\b[^>]*>", re.I,
)
_INJECTED_XML_PREFIX_RE = re.compile(
    r"<\s*\/?\s*(environment_context|user_instructions|turn_aborted|subagent_notification|"
    r"codex_internal_context|hook_prompt)\b[^>]*\Z",
    re.I | re.S,
)
_AGENTS_CONTEXT_RE = re.compile(r"^\s*#\s*AGENTS\.md instructions\b.*\Z", re.I | re.M | re.S)
_EDIT_VERBS_EN = r"fix|update|change|edit|add|implement|modify|write|create|configure"
_EDIT_VERBS_RU = r"редактир\w*|меня\w*|прав\w*|поправ\w*|измен\w*|добав\w*|внос\w*|исправ\w*|реализ\w*|пиш\w*|напиш\w*|созда\w*|настрой\w*|настраива\w*|обнов\w*|конфигур\w*"
_DIRECT_EDIT_VERBS_RU = (
    r"редактируй|редактируйте|меняй|меняйте|правь|правьте|поправь|поправьте|"
    r"изменяй|изменяйте|измени|измените|добавляй|добавляйте|добавь|добавьте|"
    r"вноси|вносите|внеси|внесите|исправляй|исправляйте|исправь|исправьте|"
    r"реализуй|реализуйте|пиши|пишите|напиши|напишите|создавай|создавайте|"
    r"создай|создайте|настраивай|настраивайте|настрой|настройте|"
    r"обновляй|обновляйте|обнови|обновите|конфигурируй|конфигурируйте"
)
_QUESTION_EDIT_VERBS_RU = (
    r"редактировать|менять|править|поправить|изменить|добавить|внести|исправить|"
    r"реализовать|писать|написать|создать|настроить|настраивать|обновить|обновлять|"
    r"конфигурировать"
)
_DIRECT_EDIT_VERBS = rf"(?:{_EDIT_VERBS_EN}|{_DIRECT_EDIT_VERBS_RU})"
_DIRECT_EDIT_RE = re.compile(
    rf"^(?:(?:please|kindly|пожалуйста)\s+)?{_DIRECT_EDIT_VERBS}\b"
    r"(?!\s+(?:is|was|means|refers\s+to|describes|names|labels|is\s+called)\b)",
    re.I,
)
_DESCRIPTIVE_EDIT_RE = re.compile(
    rf"^(?:{_EDIT_VERBS_EN})\s+(?:[\w'-]+\s+){{1,6}}(?:is|are|was|were|remain|remains|means|refers\s+to|describes|names|labels)\b",
    re.I,
)
_QUESTION_EDIT_RE = re.compile(
    rf"^(?:(?:can|could|would)\s+you\s+(?:please\s+)?(?:{_EDIT_VERBS_EN})|"
    rf"(?:можешь|можете|могли\s+бы)\s+(?:пожалуйста\s+)?(?:{_QUESTION_EDIT_VERBS_RU}))\b",
    re.I,
)
_INFORMATIONAL_EDIT_QUESTION_RE = re.compile(
    r"^(?:can|could|would)\s+you\s+(?:please\s+)?(?:update|change)\s+me\b|"
    r"^(?:can|could|would)\s+you\s+(?:please\s+)?(?:write|give|provide|summarize|explain|describe)\s+"
    r"(?:me\s+)?(?:a\s+)?(?:summary|overview|explanation|description|status|progress)\b",
    re.I,
)
_EDIT_CANCELLATION_RE = re.compile(
    rf"(?:\b(?:do\s+not|don't|never|must\s+not|mustn't|should\s+not|shouldn't)\s+(?:{_EDIT_VERBS_EN})\b|"
    rf"\b(?:do\s+not|don't|never)\s+(?:want|need|intend)\s+to\s+(?:{_EDIT_VERBS_EN})\b|"
    r"\b(?:do not|don't)\s+(?:make|apply)\s+(?:any\s+)?(?:code\s+)?(?:edits?|changes?|updates?|modifications?)\b|"
    r"\b(?:must not|mustn't|should not|shouldn't)\s+(?:make|apply)\s+(?:any\s+)?(?:code\s+)?(?:edits?|changes?|updates?|modifications?)\b|"
    r"\b(?:do not|don't|must not|mustn't|should not|shouldn't)\s+touch\s+(?:any\s+)?(?:code|files?|source)\b|"
    r"\b(?:do not|don't)\s+want\s+(?:any\s+)?(?:code\s+)?(?:edits?|changes?|updates?|modifications?)\b|"
    r"\bstop\s+(?:editing|changing|making changes)\b|"
    r"\bno\s+(?:(?:code|file|new|config(?:uration)?)\s+)*(?:edits?|editing|files?|changes?|updates?|modifications?|creations?|additions?)\b|"
    r"\bno\s+(?:new\s+)?files?\s+(?:(?:should|may|must)\s+not\s+be\s+|(?:should|may|must)\s+be\s+)(?:created|written|changed|updated|modified)\b|"
    r"\b(?:code|files?)\s+(?:should|may|must)\s+not\s+be\s+(?:edited|changed|modified|written|updated)\b|"
    r"\b(?:review|read)[ -]only\b|\b(?:only|just)\s+(?:review|read|inspect)\b|"
    rf"\bне\s+(?:надо|нужно)\s+(?:{_EDIT_VERBS_RU}|редактировать|менять|править|изменять|добавлять|вносить|исправлять|реализовывать|писать|создавать|настраивать|обновлять|конфигурировать)\b|"
    rf"\bне\s+(?:хочу|буду|стану)\s+(?:{_EDIT_VERBS_RU})\b|"
    rf"\bне\s+(?:(?:{_EDIT_VERBS_RU})|трогай|трогать)\b|"
    r"\bничего\s+не\s+(?:меняй|редактируй|правь|создавай|настраивай|трогай)\b|"
    r"\bникаких\s+(?:правок|изменений|добавлений|файлов)\b|"
    r"\bне\s+(?:надо|нужно)\s+никаких\s+(?:правок|изменений|добавлений|файлов)\b|"
    r"\bне\s+(?:надо|нужно)\s+ничего\s+(?:менять|править|редактировать|добавлять|создавать)\b|"
    r"\bтолько\s+(?:ревью|проверка|просмотр|посмотри|проверь)\b|\bбез\s+правок\b)",
    re.I,
)


def _operator_instruction_text(text: str) -> str | None:
    """Remove quoted examples, code blocks, block quotes, and embedded injected context."""
    lines = []
    fence = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            fence = None if fence == marker else (marker if fence is None else fence)
            continue
        if fence or stripped.startswith(">"):
            continue
        lines.append(line)
    clean = _strip_quoted_spans("\n".join(lines))
    if clean is None:
        return None
    clean = _strip_injected_xml(clean)
    if clean is None:
        return None
    clean = _AGENTS_CONTEXT_RE.sub(" ", clean)
    return clean


def _strip_quoted_spans(text: str) -> str | None:
    """Blank balanced quote spans while preserving line boundaries; reject unmatched delimiters."""
    pairs = {"`": "`", '"': '"', "'": "'", "“": "”", "‘": "’", "«": "»"}
    curly_closers = {closer: opener for opener, closer in pairs.items() if opener != closer}
    stack = []
    spans = []

    def escaped_at(index: int) -> bool:
        slashes = 0
        index -= 1
        while index >= 0 and text[index] == "\\":
            slashes += 1
            index -= 1
        return slashes % 2 == 1

    def word_char(char: str) -> bool:
        return bool(char) and (char.isalnum() or char == "_")

    for index, char in enumerate(text):
        if escaped_at(index):
            continue

        previous = text[index - 1] if index else ""
        following = text[index + 1] if index + 1 < len(text) else ""
        matching_ascii_single = bool(stack and stack[-1][1] == "'")
        matching_curly_single = bool(stack and stack[-1][1] == "’")
        if char == "'" and not matching_ascii_single and word_char(previous) and not word_char(following):
            continue  # trailing possessive apostrophe, such as developers' directory
        if char == "’" and not matching_curly_single and word_char(previous) and not word_char(following):
            continue  # trailing typographic possessive apostrophe
        if char in ("'", "’") and word_char(previous) and word_char(following):
            continue  # apostrophe inside a word, such as don't or operator’s

        if char in pairs:
            if char in ("'", '"', "`") and stack and stack[-1][1] == char:
                opener, closer, start = stack.pop()
                if not stack:
                    spans.append((start, index))
                continue
            if char == "’":
                return None  # unmatched closing typographic quote
            if not stack:
                start = index
            else:
                start = stack[0][2]
            stack.append((char, pairs[char], start))
            continue

        if char in curly_closers:
            if not stack or stack[-1][1] != char:
                return None  # unmatched or mismatched closing quotation mark
            opener, closer, start = stack.pop()
            if not stack:
                spans.append((start, index))

    if stack:
        return None

    chars = list(text)
    for start, end in spans:
        for index in range(start, end + 1):
            if chars[index] not in "\r\n":
                chars[index] = " "
    return "".join(chars)


def _strip_injected_xml(text: str) -> str | None:
    """Remove nested injected blocks; reject malformed or mismatched tag boundaries."""
    if _INJECTED_XML_PREFIX_RE.search(text):
        return None
    kept = []
    stack = []
    cursor = 0
    for match in _INJECTED_XML_TAG_RE.finditer(text):
        if not stack:
            kept.append(text[cursor:match.start()])
        closing, raw_name = match.groups()
        name = raw_name.casefold()
        if closing:
            if not stack or stack[-1] != name:
                return None
            stack.pop()
        elif not match.group(0).rstrip().endswith("/>"):
            stack.append(name)
        cursor = match.end()
    if stack:
        return None
    kept.append(text[cursor:])
    return "".join(kept)


def _current_operator_snapshot(data: dict) -> dict:
    """Read the transcript once and bind instruction text to its row IDs and aliases."""
    user_records, turn_records = user_and_turn_records(data.get("transcript_path") or "")
    text = None
    invalid = False
    source_id = None
    prompt_id = None
    source_line = None
    source_timestamp = None
    source_ids: list[str] = []
    known_source_ids: list[str] = []
    example_lead = False
    for record in user_records:
        if record.get("kind") != "user" or not record.get("whole_user"):
            continue
        record_id = record.get("source_id")
        if isinstance(record_id, str) and record_id not in known_source_ids:
            known_source_ids.append(record_id)
        aliases = record.get("source_alias_ids")
        if isinstance(aliases, list):
            known_source_ids.extend(
                item for item in aliases
                if isinstance(item, str) and item not in known_source_ids
            )
    for record in turn_records:
        if record["kind"] != "user" or not record.get("whole_user"):
            continue
        if record.get("authorization_invalid"):
            text = None
            invalid = True
            source_id = record.get("source_id")
            prompt_id = None
            source_line = record.get("source_line")
            source_timestamp = record.get("source_timestamp")
            source_ids = []
            continue
        candidate = str(record.get("text") or "").strip()
        if not candidate or _is_automated_operator_text(candidate):
            continue
        sanitized = _operator_instruction_text(candidate)
        if sanitized is None:
            text = None
            invalid = True
            source_id = record.get("source_id")
            prompt_id = None
            source_line = record.get("source_line")
            source_timestamp = record.get("source_timestamp")
            source_ids = []
            continue
        sanitized = sanitized.strip()
        if sanitized:
            text = sanitized
            raw_lines = [ln for ln in str(record.get("text") or "").splitlines() if ln.strip()]
            example_lead = bool(raw_lines and _EXAMPLE_LINE_RE.match(raw_lines[0]))
            invalid = False
            source_id = record.get("source_id")
            prompt_id = record.get("prompt_id")
            source_line = record.get("source_line")
            source_timestamp = record.get("source_timestamp")
            source_ids = [source_id] if isinstance(source_id, str) else []
            aliases = record.get("source_alias_ids")
            if isinstance(aliases, list):
                source_ids.extend(item for item in aliases
                                  if isinstance(item, str) and item not in source_ids)
    return {
        "text": text,
        "invalid": invalid,
        "source_id": source_id,
        "prompt_id": prompt_id,
        "source_line": source_line,
        "source_timestamp": source_timestamp,
        "source_ids": source_ids,
        "known_source_ids": known_source_ids,
        "example_lead": example_lead,
    }


def _current_operator_instruction(data: dict) -> tuple[str | None, bool, str | None, int | None, str | None]:
    """Return the latest sanitized user message and stable transcript-row identity."""
    snapshot = _current_operator_snapshot(data)
    return (snapshot["text"], snapshot["invalid"], snapshot["source_id"],
            snapshot["source_line"], snapshot["source_timestamp"])


def _is_automated_operator_text(text: str) -> bool:
    candidate = text.strip()
    return (candidate.casefold().startswith("stop hook feedback:")
            or bool(_AUTOMATED_STATUS_TEXT_RE.fullmatch(candidate)))


def operator_message_ids(data: dict) -> list[str]:
    """Return stable and legacy identities for the current operator message, if available."""
    snapshot = _current_operator_snapshot(data)
    return [] if snapshot["invalid"] else list(snapshot["source_ids"])


def current_operator_text(data: dict) -> str | None:
    """Return only the latest genuine, unambiguous user message in the current turn."""
    text, invalid, _, _, _ = _current_operator_instruction(data)
    return None if invalid else text


def operator_forbids_edit(data: dict) -> bool:
    """A current no-edit instruction or ambiguous operator text forbids file edits."""
    text, invalid, _, _, _ = _current_operator_instruction(data)
    return invalid or bool(text and _has_edit_cancellation(text))


def _has_edit_cancellation(text: str) -> bool:
    """Normalize typographic apostrophes only for matching negative edit instructions."""
    return bool(_EDIT_CANCELLATION_RE.search(text.replace("’", "'")))


def operator_directly_requests_edit(data: dict) -> bool:
    """Recognize an explicit edit command in the latest genuine operator message in this turn only."""
    snapshot = _current_operator_snapshot(data)
    text = snapshot["text"]
    if snapshot["invalid"] or not text or snapshot.get("example_lead") or _has_edit_cancellation(text):
        return False
    return _contains_direct_edit_request(text)


def operator_edit_authorization_id(data: dict) -> str | None:
    """Identity of the genuine transcript row that explicitly authorizes edits, if any."""
    source_id, _, _, _ = operator_edit_authorization(data)
    return source_id


def operator_edit_authorization(data: dict) -> tuple[str | None, int | None, str | None, str | None]:
    """Stable identity, row, timestamp, and text of one current direct edit request."""
    snapshot = operator_edit_authorization_snapshot(data)
    if snapshot is None:
        return None, None, None, None
    return (snapshot["source_id"], snapshot["source_line"],
            snapshot["source_timestamp"], snapshot["text"])


def operator_edit_authorization_snapshot(data: dict) -> dict | None:
    """One coherent transcript snapshot, including authorization text and row aliases."""
    snapshot = _current_operator_snapshot(data)
    text = snapshot["text"]
    if (snapshot["invalid"] or not snapshot["source_id"] or not text or snapshot.get("example_lead")
            or _has_edit_cancellation(text) or not _contains_direct_edit_request(text)):
        return None
    return snapshot


def operator_edit_authorization_line(data: dict) -> int | None:
    """Physical transcript row number used only to safely migrate old marker formats."""
    _, source_line, _, _ = operator_edit_authorization(data)
    return source_line


# Illustrative, conditional or hypothetical wording is never a direct edit request (GPT-PM review of 72cb86f,
# MAJOR-02): such a sentence is skipped, which can only cost an extra GO, never grant one.
_NON_DIRECT_EDIT_RE = re.compile(
    r"\b(?:if|unless|when|whether|suppose|supposing|hypothetical(?:ly)?|e\.g\.|for\s+example|example|"
    r"such\s+as|imagine|would\s+it|если|когда|например|допустим|предположим|пример|гипотетически|"
    r"представь|вроде)\b",
    re.I,
)
# Indented code (4 spaces or a tab) and shell or prompt prefixes mark an example, not an instruction.
_EXAMPLE_LINE_RE = re.compile(r"^(?:\t| {4,})|^\s*(?:\$|PS>|>>>|#\s|//)")


# A message that asks for an explanation, an example, a meaning or a translation is not an edit request as a whole:
# its imperative lines may be the thing being explained (GPT-PM round 2, MAJOR-02). Explicit GO still works.
_EXPLANATORY_MESSAGE_RE = re.compile(
    r"\b(?:explain|explanation|example|e\.g\.|what\s+does|what\s+do|what\s+is\s+meant|meaning|means|describe|"
    r"translate|hypothetical(?:ly)?|suppose|imagine|if|unless|when|whether|later|maybe|perhaps|"
    r"объясни|поясни|объяснение|пример|например|что\s+делает|что\s+значит|что\s+означает|означает|опиши|"
    r"переведи|гипотетически|допустим|предположим|представь|если|когда|позже|потом|может\s+быть|возможно)\b",
    re.I,
)


def _contains_direct_edit_request(text: str) -> bool:
    if _EXPLANATORY_MESSAGE_RE.search(text):
        return False
    for line in text.splitlines():
        if _EXAMPLE_LINE_RE.match(line):
            continue
        visible = line.strip()
        visible = re.sub(r"^[\\*_#-]+\s*", "", visible)
        for sentence in re.split(r"(?<=[.!?;])\s+", visible):
            if _NON_DIRECT_EDIT_RE.search(sentence):
                continue
            if _DESCRIPTIVE_EDIT_RE.match(sentence) or _INFORMATIONAL_EDIT_QUESTION_RE.match(sentence):
                continue
            if _DIRECT_EDIT_RE.match(sentence) or _QUESTION_EDIT_RE.match(sentence):
                return True
    return False


def turn_tool_output(transcript_path) -> str:
    return "\n".join(r.get("text", "") for r in current_turn(transcript_path) if r["kind"] == "tool_result")


def turn_tool_calls(transcript_path) -> list[dict]:
    return [r for r in current_turn(transcript_path) if r["kind"] == "tool_use"]


def last_user_text(transcript_path) -> str:
    for r in _records_backwards(transcript_path):
        if r["kind"] == "user" and r.get("text", "").strip():
            return r["text"]
    return ""



_PAUSE_COMMANDS = {"стоп", "пауза", "стоп хук", "stop", "pause"}
_RESUME_COMMANDS = {"продолжай", "возобнови", "возобновить", "сними паузу", "го", "go", "resume", "continue"}


def operator_paused(data: dict) -> bool:
    """Honor the latest complete genuine user control command; ignore mixed/injected records."""
    for record in _records_backwards(data.get("transcript_path") or "", _may_hold_user_message):
        if record["kind"] != "user" or not record.get("whole_user"):
            continue
        text = record.get("text", "")
        if CODEX_INJECTED_RE.search(text):
            continue
        command = " ".join(text.strip().rstrip(".!…").casefold().split())
        if command in _PAUSE_COMMANDS:
            return True
        if command in _RESUME_COMMANDS:
            return False
    return False


def last_assistant_text(data: dict) -> str:
    msg = data.get("last_assistant_message")
    if isinstance(msg, str) and msg:
        return msg
    for r in reversed(current_turn(data.get("transcript_path") or "")):
        if r["kind"] == "assistant":
            return r.get("text", "")
    return ""


def is_writer(data: dict) -> bool:
    """True for a subagent whose report the SubagentStop evidence hooks skip (names in evidence_skip.json next to
    this file, written by build.py from registry.json "subagent_evidence_skip"). A missing or broken file means
    'check it'."""
    name = str(data.get("agent_type") or "")
    try:
        names = json.loads((Path(__file__).resolve().parent / "evidence_skip.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(names, list) and name in names


BLOCK_CLASSES = ("OPERATOR", "EXTERNAL", "PROHIBITED")
DISPOSITION_STATES = ("superseded", "deferred")


def valid_blocked_marker(blocked) -> bool:
    """One contract for a ledger `blocked` marker, shared by the push gate and the session-close gate.
    Matches what `ledger.py block` writes: a known class, a cause of at least 10 characters and an ISO-8601
    timestamp with a time zone."""
    return (isinstance(blocked, dict)
            and blocked.get("class") in BLOCK_CLASSES
            and isinstance(blocked.get("cause"), str) and len(blocked["cause"].strip()) >= 10
            and _iso_timestamp(blocked.get("at")))


def _iso_timestamp(value) -> bool:
    """True for an ISO-8601 date-time with a time zone, as `ledger.py` now() writes (GPT-PM NB-02)."""
    import datetime as _dt
    if not isinstance(value, str) or "T" not in value:
        return False
    try:
        return _dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def valid_disposition(task: dict) -> bool:
    """A task taken out of the delivery sequence by `ledger.py disposition` (superseded or deferred) with a recorded
    reason. Such a task is closed for delivery and for the session-close check."""
    disp = task.get("disposition")
    return (task.get("state") in DISPOSITION_STATES and isinstance(disp, dict)
            and disp.get("state") == task.get("state")
            and isinstance(disp.get("reason"), str) and bool(disp["reason"].strip()))


class file_lock:
    """Cross-process lock for a read-modify-write of a shared state file (Claude and Codex sessions share state).
    The OS lock serializes upgraded writers. A directory at the legacy lock pathname
    reserves that name against older writers, even if they try to unlink a stale file. A legacy lock FILE is
    never taken over automatically (GPT-PM MINOR-05): legacy writers do not take part in the OS lock, so no check
    here can prove their quiescence. Recovery is manual: every installed hook uses this class, so once no hook
    process of the pre-72cb86f version is running, the operator removes the single `<state>.lock` file by hand.
    got=False means the lock was not obtained; the caller decides (hooks fail open and log it)."""

    def __init__(self, path: Path, wait: float = 3.0, stale: float = 30.0):
        self.lock = Path(str(path) + ".lock")
        self.wait, self.stale, self.got = wait, stale, False

    def __enter__(self) -> bool:
        import time
        self.fd = None
        end = time.monotonic() + self.wait
        while True:
            try:
                self.fd = os.open(self.lock.with_name(self.lock.name + ".os"), os.O_CREAT | os.O_RDWR, 0o600)
                if os.name == "nt":
                    import msvcrt
                    os.lseek(self.fd, 0, os.SEEK_SET)
                    msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    self.lock.mkdir(mode=0o700)
                except FileExistsError:
                    # A previous upgraded process may have crashed. The OS lock is
                    # ours now. A legacy file, by contrast, may still have an owner.
                    if (self.lock.is_symlink() or getattr(self.lock, "is_junction", lambda: False)()
                            or not self.lock.is_dir() or any(self.lock.iterdir())):
                        raise
                self.got = True
                return True
            except OSError:
                if self.fd is not None:
                    os.close(self.fd)
                    self.fd = None
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)

    def __exit__(self, *exc) -> None:
        if self.got:
            try:
                self.lock.rmdir()
            finally:
                os.close(self.fd)


_EXIT_TEXT_RE = re.compile(r"(?:exit(?:ed)?\s+code|exit\s+status|exited\s+with\s+code)\s*[:=]?\s*(-?\d+)", re.I)
_EXIT_KEYS = ("exit_code", "exitCode", "returncode", "return_code", "code", "status_code")


def _exit_from_text(text: str):
    """Last 'Exit code: N' / 'exited with code N' in shell output text as int, or None."""
    found = _EXIT_TEXT_RE.findall(text or "")
    return int(found[-1]) if found else None


def command_succeeded(data: dict):
    """Did the shell command of a PostToolUse payload succeed? True = proven success, False = failed or
    interrupted, None = cannot be determined. Callers must treat None as NOT succeeded (fail safe).
    Accepted shapes of data['tool_response']: Claude dict (is_error / interrupted / stdout+stderr), dict with
    exit_code (also under metadata), plain string or content-block list with 'Exit code: N' /
    'exited with code N', and a JSON string holding one of those."""
    try:
        return _succeeded(data.get("tool_response"), 0)
    except (AttributeError, TypeError, ValueError, RecursionError):
        return None


def _succeeded(resp, depth: int):
    if depth > 4 or resp is None:
        return None
    if isinstance(resp, str):
        s = resp.strip()
        if s[:1] in ("{", "["):
            try:
                inner = _succeeded(json.loads(s), depth + 1)
            except ValueError:
                inner = None
            if inner is not None:
                return inner
        code = _exit_from_text(resp)
        return None if code is None else code == 0
    if isinstance(resp, list):
        return _succeeded(_text_of(resp), depth + 1)
    if not isinstance(resp, dict):
        return None
    for k in ("is_error", "isError", "interrupted", "timed_out", "timedOut"):
        if resp.get(k):
            return False
    if resp.get("success") is False:
        return False
    for holder in (resp, resp.get("metadata"), resp.get("result")):
        if isinstance(holder, dict):
            for k in _EXIT_KEYS:
                v = holder.get(k)
                if isinstance(v, bool):
                    continue
                if isinstance(v, int):
                    return v == 0
                if isinstance(v, str) and re.fullmatch(r"-?\d+", v.strip()):
                    return int(v) == 0
    for k in ("output", "content", "text", "stdout"):
        if k in resp:
            code = _exit_from_text(_text_of(resp[k]))
            if code is not None:
                return code == 0
    if resp.get("success") is True:
        return True
    # Claude Bash shape: no exit code, but explicit stdout/stderr keys and no error/interrupt flag
    if "stdout" in resp and ("interrupted" in resp or "stderr" in resp):
        return True
    return None


GIT_TIMEOUT_S = 20  # one time budget for every git subprocess a hook starts


def run_git(args, cwd=None, timeout=None) -> "subprocess.CompletedProcess":
    """Run `git <args>` (in cwd when given) within GIT_TIMEOUT_S. Never raises: on timeout, a missing git or any
    OSError it returns a CompletedProcess with returncode 124 (timeout) / 127 (cannot start), empty stdout and a
    reason in stderr, so callers that check returncode treat it as a failed git call. The output goes to files, not
    pipes: after a timeout a network helper that git started could keep a pipe open and hold the hook past its limit."""
    import subprocess
    cmd = ["git", *[str(a) for a in args]]
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            r = subprocess.run(cmd, cwd=str(cwd) if cwd else None, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                               creationflags=flags, timeout=timeout or GIT_TIMEOUT_S)
            texts = []
            for f in (out, err):
                f.seek(0)
                texts.append(f.read().decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n"))
        return subprocess.CompletedProcess(cmd, r.returncode, *texts)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", "git timed out")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(cmd, 127, "", "git unavailable: " + str(exc)[:120])


_PATH_KEY_RE = re.compile(r"(_DIR|_STATE|_TOOL|_CLI|_ROOT|_ROOTS|_HINTS|_PATH|_FILE)$")
_CREATABLE_KEY_RE = re.compile(r"(_DIR|_STATE)$")


def config_path_problems() -> list:
    """'KEY: path does not exist' for each path-like key of the machine config whose target is missing.
    Empty values and '<placeholder>' values are ignored; a *_DIR / *_STATE target that does not exist yet is fine
    when its parent folder exists. Never raises."""
    path = Path(os.environ.get("HARNESS_HOOK_CONFIG") or Path.home() / ".harness-hooks" / "config.json")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    problems: list = []
    if not isinstance(cfg, dict):
        return problems
    for k, v in cfg.items():
        if not (isinstance(k, str) and k.isupper() and _PATH_KEY_RE.search(k) and isinstance(v, str)):
            continue
        if not v.strip() or v.lstrip().startswith("<"):
            continue
        val = os.path.expandvars(os.path.expanduser(v.strip()))
        parts = [p for p in val.split(os.pathsep) if p.strip()] if k.endswith("_ROOTS") else [val]
        for p in parts:
            try:
                pp = Path(p)
                if pp.exists() or (_CREATABLE_KEY_RE.search(k) and pp.parent.exists()):
                    continue
            except OSError:
                pass
            problems.append(f"{k}: {p} does not exist")
    return problems


def state_dir(name: str) -> Path:
    """Per-hook state folder; HARNESS_HOOK_STATE overrides the default under the user's home."""
    base = Path(os.environ.get("HARNESS_HOOK_STATE") or Path.home() / ".harness-hooks")
    d = base / name
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d


def _shown_file(session_id, kind: str) -> Path:
    """One file per session and reminder kind, so parallel sessions never write the same file."""
    sid = hashlib.sha256(str(session_id).encode("utf-8", "replace")).hexdigest()[:32]
    return state_dir("shown_reminders") / f"{sid}.{kind}"


def _forgotten_file(path: Path) -> Path:
    """Second place to mark a record that forget_shown could neither delete nor rewrite."""
    return state_dir("forgotten_reminders") / path.name


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def already_shown(kind: str, data: dict, text: str) -> bool:
    """True only when this Claude Code session is known to have been given exactly this text since its last compaction.
    Codex (nobody has verified that it runs PreCompact in a live session), no session id, a record marked as forgotten
    and a missing, damaged, unreadable or unwritable state file all mean "show it"."""
    session_id = data.get("session_id")
    if not session_id or client(data) == "codex":
        return False
    try:
        path = _shown_file(session_id, kind)
        if _forgotten_file(path).exists():
            return False
        with path.open("r+b") as fh:  # a record that cannot be rewritten could not be forgotten either
            return fh.read() == _digest(text).encode("ascii")
    except OSError:
        return False


def remember_shown(kind: str, data: dict, text: str) -> None:
    """Record a text after it was printed."""
    session_id = data.get("session_id")
    if not session_id:
        return
    try:
        path = _shown_file(session_id, kind)
        atomic_write_text(path, _digest(text))
        _forgotten_file(path).unlink(missing_ok=True)
    except OSError:
        pass


def forget_shown(session_id, kind: str = "*") -> None:
    """Show this session's reminders again (before a context compaction, or when one has nothing left to report)."""
    if not session_id:
        return
    prefix = _shown_file(session_id, "").name
    for path in state_dir("shown_reminders").glob(prefix + kind):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as e:
            try:
                path.write_bytes(b"")  # an empty record matches no text
            except OSError:
                try:
                    _forgotten_file(path).write_bytes(b"")
                except OSError:
                    pass
            sys.stderr.write(f"reminder record {path} could not be removed ({type(e).__name__})\n")


def atomic_write_text(path, text: str, retries: int = 5) -> None:
    """Write text to path atomically: temp file in the same folder, then os.replace.

    os.replace is retried briefly on PermissionError (Windows winerror 5/32). Raises OSError when it
    cannot finish; the temp file is removed on failure so no truncated or stray file is left behind.
    """
    import time
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        for attempt in range(retries):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == retries - 1:
                    raise
                time.sleep(0.05)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
