"""Current-turn reader shared by the S7 gates (plan_first_gate, ask_last_gate, secret_guard).

Unlike _agentio.records(), it pairs each tool call with its RESULT by id (Claude transcripts) so a gate can judge what a command
actually returned: {name, input, id, result_text, is_error, text_before} per call, plus the assistant text written in the turn.
Claude format is parsed exactly; for Codex (`response_item` rows) calls are paired in order, is_error is None (unknown).
Pure stdlib, never raises (an unreadable transcript yields an empty turn).
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _agentio  # noqa: E402  shared Claude Code / Codex adapter

AUTOMATED = ("<task-notification>", "<system-reminder>", "[SYSTEM NOTIFICATION", "[Request interrupted", "Caveat:")
TAIL_BYTES = 8_000_000


_ROWS_MEMO: dict = {}


def _rows(path: str) -> list[dict]:
    """Rows of the tail of the log; one hook asks several times, so they are kept while the file is unchanged."""
    out: list[dict] = []
    key = None
    try:
        with open(path, "rb") as fh:
            st = os.fstat(fh.fileno())
            key = (str(path), st.st_size, st.st_mtime_ns)
            if key in _ROWS_MEMO:
                return _ROWS_MEMO[key]
            for row in _agentio.iter_tail_rows(fh, TAIL_BYTES):
                out.append(row)  # kept when the read fails part way: an edit already seen still counts
            _ROWS_MEMO.clear()  # one snapshot is kept, not one per size the growing log had
    except (OSError, TypeError):
        return out
    _ROWS_MEMO[key] = out
    return out


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _is_human_claude(row: dict) -> bool:
    if row.get("type") != "user" or row.get("isMeta") or row.get("isSidechain") or row.get("isCompactSummary"):
        return False
    if "toolUseResult" in row or row.get("turnOrigin") not in (None, "human"):
        return False
    c = (row.get("message") or {}).get("content")
    if isinstance(c, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in c):
        return False
    t = _text(c).strip()
    return bool(t) and not t.startswith(AUTOMATED)


def _script_of(command) -> str:
    """The command text of a `local_shell_call` argv: the script itself when a shell wrapper carries it, else the
    words joined."""
    if not isinstance(command, list):
        return str(command)
    words = [str(w) for w in command]
    shell = words[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe") if words else ""
    if shell in ("bash", "sh", "zsh"):
        command_flag, i = False, 1
        while i < len(words) and len(words[i]) > 1 and words[i][0] in "-+":
            if words[i] == "--":
                i += 1
                break
            command_flag |= bool(re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", words[i]))  # -c, -lc, -ilc, -cl
            i += 2 if re.fullmatch(r"[-+][A-Za-z]*[oO]", words[i]) else 1  # -o takes the next word
        if command_flag and i < len(words):
            return words[i]
        return " ".join(words)  # a script file: what follows are its own arguments
    flags = {"powershell": ("-command", "-c"), "pwsh": ("-command", "-c"), "cmd": ("/c",)}.get(shell, ())
    for i, word in enumerate(words[1:-1], start=1):
        if word.lower() in flags:
            return " ".join(words[i + 1:])
    return " ".join(words)


def read_turn(path: str) -> dict:
    """{'human_text','marker','calls','assistant_texts'} for the turn after the last genuine human message."""
    rows = _rows(path)
    # the last conversation row tells the client: a Codex rollout may end in many event rows
    last = next((r.get("type") for r in reversed(rows) if r.get("type") in ("response_item", "user", "assistant")), None)
    if last == "response_item":
        return _read_codex(rows)
    start = 0
    human, marker = "", ""
    for i in range(len(rows) - 1, -1, -1):
        if _is_human_claude(rows[i]):
            start, human, marker = i, _text((rows[i].get("message") or {}).get("content")), str(rows[i].get("timestamp") or "")
            break
    else:
        # no genuine human row in the tail (a very long turn pushed it out, or the file is unreadable): the turn start is unknown,
        # so return an EMPTY turn - a gate then fails open visibly instead of judging a made-up turn
        return {"human_text": "", "marker": "", "calls": [], "assistant_texts": []}
    calls: list[dict] = []
    by_id: dict[str, dict] = {}
    texts: list[str] = []
    for r in rows[start + 1:]:
        if r.get("isSidechain"):
            continue
        content = (r.get("message") or {}).get("content")
        if r.get("type") == "assistant" and isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and b.get("text"):
                    texts.append(str(b["text"]))
                    if calls:
                        calls[-1]["_after_text"] = True
                elif b.get("type") == "tool_use":
                    c = {"name": b.get("name") or "", "input": b.get("input") or {}, "id": b.get("id") or "",
                         "result": "", "is_error": None, "texts_before": len(texts)}
                    calls.append(c)
                    by_id[c["id"]] = c
        elif r.get("type") == "user" and isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in by_id:
                    c = by_id[b["tool_use_id"]]
                    c["result"] = _text(b.get("content")) if not isinstance(b.get("content"), str) else b["content"]
                    c["is_error"] = bool(b.get("is_error"))
    return {"human_text": human, "marker": marker, "calls": calls, "assistant_texts": texts}


def _read_codex(rows: list[dict]) -> dict:
    start = 0
    human, marker = "", ""
    for i in range(len(rows) - 1, -1, -1):
        p = rows[i].get("payload") or {}
        if rows[i].get("type") == "response_item" and p.get("type") == "message" and p.get("role") == "user":
            t = _text(p.get("content") if isinstance(p.get("content"), list) else [])
            t = " ".join(str(b.get("text", "")) for b in p.get("content") or [] if isinstance(b, dict))
            if t.strip() and not t.lstrip().startswith("<"):
                start, human, marker = i, t, str(rows[i].get("timestamp") or "")
                break
    else:
        return {"human_text": "", "marker": "", "calls": [], "assistant_texts": []}
    calls, texts = [], []
    for r in rows[start + 1:]:
        p = r.get("payload") or {}
        if r.get("type") != "response_item":
            continue
        if p.get("type") in ("function_call", "custom_tool_call", "local_shell_call"):
            for rec in _agentio._codex_records(r):
                name, args = rec["name"], rec["input"]
                if p.get("type") == "local_shell_call":  # no tool name: present it as a shell call
                    name = "shell"
                if isinstance(args.get("command"), list):  # an argv, of any call kind: judge the script it carries
                    args = {**args, "command": _script_of(args["command"])}
                calls.append({"name": name, "input": args, "id": p.get("call_id") or "",
                              "result": "", "is_error": None, "texts_before": len(texts)})
        elif p.get("type") in ("function_call_output", "custom_tool_call_output", "local_shell_call_output") and calls:
            output = str(p.get("output") or "")
            if p.get("type") != "function_call_output":
                output = "\n".join(rec.get("text", "") for rec in _agentio._codex_records(r))
            for c in calls:
                if c["id"] == p.get("call_id"):
                    c["result"] = output
        elif p.get("type") == "message" and p.get("role") == "assistant":
            t = " ".join(str(b.get("text", "")) for b in p.get("content") or [] if isinstance(b, dict))
            if t:
                texts.append(t)
    return {"human_text": human, "marker": marker, "calls": calls, "assistant_texts": texts}
