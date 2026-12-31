#!/usr/bin/env python3
"""Fail-closed adapter for Antigravity workspace hooks.

The adapter translates Antigravity's documented run_command payload into the
existing local rules gate and records the start and end of its subagents. It does
not launch tools, agents, or model providers.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


GENERIC_SUBAGENT_TYPES = frozenset({"self", "research", "browser", "image-generator", "general-purpose"})
CHILD_ID_RE = re.compile(r'"conversationId"\s*:\s*"([0-9a-fA-F-]{8,64})"')
TASK_STARTED_RE = re.compile(
    r"^Tool is running as a background task with task id: ([0-9a-fA-F-]+/task-\d+)\s*$", re.M)
TASK_ENDED_RE = re.compile(r'Task id "([^"\s]+)" finished')
TALK_TOOLS = ("send_message", "update_steps", "manage_subagents")
CHILD_LOG_MAX = 32 * 1024 * 1024
MALFORMED_COMMAND = "Antigravity run_command was blocked because its command or absolute workspace path is missing or invalid."
GATE_UNAVAILABLE = "Antigravity run_command was blocked because the local harness rules gate could not evaluate it."
MALFORMED_WORKSPACE = "Antigravity hook was blocked because its workspace paths are malformed or ambiguous."
RULES_UNAVAILABLE = "Harness rules could not be loaded for this Antigravity workspace."


def _resolved_absolute(value: Any) -> Path | None:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return None
    path = Path(value)
    if not path.is_absolute():
        return None
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _workspace_scope(payload: Any, workspace_root: Path) -> bool | None:
    """Return True for any in-root workspace/cwd, False if all are outside, None if ambiguous."""
    if not isinstance(payload, dict):
        return None
    paths = payload.get("workspacePaths")
    cwd = payload.get("cwd")
    if paths == [] and cwd == "":
        return False
    candidates = list(paths) if isinstance(paths, list) else []
    if cwd != "":
        candidates.append(cwd)
    ambiguous = not isinstance(paths, list) or not isinstance(cwd, str) or not candidates
    for value in candidates:
        resolved = _resolved_absolute(value)
        if resolved is None:
            ambiguous = True
            continue
        try:
            # Path.is_relative_to uses the host's path semantics. On Windows this
            # is case-insensitive and component-aware, unlike string-prefix tests.
            if resolved.is_relative_to(workspace_root):
                return True
        except (OSError, RuntimeError, ValueError):
            ambiguous = True
    return None if ambiguous else False


def _session_start(rules_file: Path) -> dict[str, Any]:
    try:
        rules = rules_file.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return {"injectSteps": [{"errorMessage": {"userMessage": RULES_UNAVAILABLE}}]}
    return {"injectSteps": [{"systemMessage": {"systemMessage": rules}}]}


def _tool_denial(reason: str) -> dict[str, Any]:
    return {"decision": "deny", "reason": reason}


def _normalize_role(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = re.sub(r"[\s_]+", "-", value.strip().lower())
    return re.sub(r"-{2,}", "-", cleaned).strip("-")


def _subagent_role(spec: dict[str, Any]) -> str:
    type_name = _normalize_role(spec.get("TypeName"))
    role = _normalize_role(spec.get("Role"))
    if type_name and type_name not in GENERIC_SUBAGENT_TYPES:
        return type_name
    if role:
        return role
    return type_name or "agent"


def _subagent_cwd(payload: dict[str, Any], spec: dict[str, Any]) -> str:
    workspace = spec.get("Workspace")
    if isinstance(workspace, str) and workspace.strip():
        resolved = _resolved_absolute(workspace)
        if resolved is not None and resolved.is_dir():
            return str(resolved)
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        resolved = _resolved_absolute(cwd)
        if resolved is not None and resolved.is_dir():
            return str(resolved)
    return ""


def _normalize(payload: Any) -> dict[str, Any]:
    hooks_dir = str(Path(__file__).resolve().parent)
    if hooks_dir not in sys.path:
        sys.path.insert(0, hooks_dir)
    from _agentio import normalize

    return normalize(payload)


def _visibility():
    hooks_dir = str(Path(__file__).resolve().parent)
    if hooks_dir not in sys.path:
        sys.path.insert(0, hooks_dir)
    import agent_visibility

    return agent_visibility


def _child_conversation(payload: dict[str, Any]) -> str:
    """The conversation ID of the one subagent this call created, or '' when it is absent or not the only one."""
    call = payload["toolCall"]
    sources = [payload.get(k) for k in ("toolResponse", "toolResult", "response", "result", "output")]
    sources += [call.get(k) for k in ("response", "result", "output")]
    found: set[str] = set()
    for item in sources:
        if item:
            text = item if isinstance(item, str) else json.dumps(item)
            found.update(CHILD_ID_RE.findall(text.replace('\\"', '"')))
    found.discard(str(payload.get("conversationId") or ""))
    return found.pop() if len(found) == 1 else ""


def _record_subagent(event: str, payload: dict[str, Any]) -> None:
    if not isinstance(payload.get("toolCall"), dict):
        return
    data = _normalize(payload)
    args = data["tool_input"]
    specs = args.get("Subagents")
    if not isinstance(specs, list):
        specs = [args] if isinstance(args.get("TypeName"), str) or isinstance(args.get("Role"), str) else None
    if specs is None:
        print("[agent] Antigravity invoke_subagent names no TypeName, Role or Subagents; lifecycle evidence not recorded",
              file=sys.stderr)
        return
    call_id = data["tool_use_id"]
    if not call_id:
        print("[agent] Antigravity invoke_subagent has no tool-call ID; lifecycle evidence not recorded",
              file=sys.stderr)
        return
    session = data["session_id"]
    agent_visibility = _visibility()

    for index, spec in enumerate(specs):
        if not isinstance(spec, dict):
            print(f"[agent] Antigravity subagent #{index + 1} has an invalid spec; lifecycle evidence not recorded",
                  file=sys.stderr)
            continue
        role = _subagent_role(spec)
        cwd = _subagent_cwd(payload, spec)
        # Antigravity exposes the parent tool-call ID for both hooks.
        # Derive one stable ID per entry so parallel subagents never collapse into one ledger run.
        # The call ID is unique only inside its conversation.
        tuid = "ag-" + hashlib.sha256(f"{session}:{call_id}:{index}".encode("utf-8")).hexdigest()[:40]
        if event == "PreToolUse":
            agent_visibility.announce_start(
                {
                    "tool_input": {"subagent_type": role, "prompt": str(spec.get("Prompt") or "")},
                    "cwd": cwd,
                    "session_id": session,
                    "tool_use_id": tuid,
                },
                client="antigravity",
                model="policy",
                effort="policy",
                source="pre",
                confirmed=False,
            )
        elif event == "PostToolUse":
            # This event says that the child was created, not that it finished. With the child's conversation ID the
            # run stays open until the child's own end is seen; without it the run can never be confirmed.
            raw_resp = data["tool_response"] if isinstance(data["tool_response"], dict) else {}
            failed = bool(payload.get("error") or raw_resp.get("isError") or raw_resp.get("error"))
            child = _child_conversation(payload) if len(specs) == 1 and not failed else ""
            if child:
                state = agent_visibility.attach_child(tuid, child, _normalize_role(spec.get("TypeName")), cwd)
                if state == "attached":
                    continue
                _warn(f"{role}: the subagent was not tied to its run ({state}); its run cannot be confirmed "
                      "and its commands are judged as the main session's")
                if state == "busy":
                    continue  # nothing was written; an open run is not evidence either
            elif not failed:
                _warn(f"{role}: the call names no single subagent conversation; its run cannot be confirmed "
                      "and its commands are judged as the main session's")
            agent_visibility.announce_stop(
                {
                    "agent_type": role,
                    "session_id": session,
                    "tool_use_id": tuid,
                    "cwd": cwd,
                },
                client="antigravity",
                status="failed" if failed else "unconfirmed",
                confirmed=False,
            )


def _warn(text: str) -> None:
    print(f"[agent] Antigravity {text}", file=sys.stderr)


def _log_rows(log: Path, since: float) -> list[dict[str, Any]]:
    """The rows of a conversation log written since `since`: an earlier turn proves nothing about this run."""
    if log.stat().st_size > CHILD_LOG_MAX:
        raise ValueError("the log is too large")
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").split("\n") if line]
    # the log keeps whole seconds
    return [r for r in rows if datetime.fromisoformat(r["created_at"]).timestamp() >= int(since)]


def _worked(log: Path, since: float) -> bool:
    """The subagent used a tool for the work itself; an answer from memory to a follow-up question does not."""
    return any(call.get("name") not in TALK_TOOLS for r in _log_rows(log, since) for call in r.get("tool_calls") or [])


def _finish_child(entry: dict[str, Any], completed: bool, log: str) -> None:
    # Only a defined agent type proves the role: `Role` is free text the parent wrote.
    known = entry.get("spawn_type") == entry.get("type") and entry.get("type") not in GENERIC_SUBAGENT_TYPES
    if known and completed and entry.get("agent_id") != entry.get("child"):  # resumed by a message
        try:
            known = _worked(Path(log), entry["start"])
            why = "it used no tool for new work"
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            known, why = False, f"its log was not read ({type(exc).__name__})"
        if not known:
            _warn(f"{entry.get('type')}: the resumed run is not evidence, {why}")
    _visibility().announce_stop(
        {
            "agent_type": entry.get("type"),
            "agent_id": entry.get("agent_id"),
            "session_id": entry.get("session"),
            "tool_use_id": entry.get("tool_use_id"),
            "cwd": entry.get("cwd"),  # where the start was measured, not where the caller is now
        },
        client="antigravity",
        status=("completed" if known else "unconfirmed") if completed else "failed",
        confirmed=known,
    )


def _stop(payload: Any) -> dict[str, Any]:
    """The end of a conversation. Only that of a recorded subagent matters; the answer never holds the agent back."""
    if isinstance(payload, dict) and payload.get("hookEventName") == "Stop" and payload.get("fullyIdle") is True:
        entry = _visibility().child_entry(str(payload.get("conversationId") or ""))
        if entry and not entry.get("stop"):
            completed = payload.get("terminationReason") == "NO_TOOL_CALL" and not payload.get("error")
            _finish_child(entry, completed, str(payload.get("transcriptPath") or ""))
    return {}


def _resume_child(payload: dict[str, Any]) -> None:
    """A message to a subagent that had finished starts its next run: the work after it is no part of the old one."""
    data = _normalize(payload)
    child, call_id, session = str(data["tool_input"].get("Recipient") or "").strip('" '), data["tool_use_id"], data["session_id"]
    entry = _visibility().child_entry(child)
    if not entry or not entry.get("stop") or entry.get("session") != session or not call_id:
        return
    tuid = "ag-" + hashlib.sha256(f"{session}:{call_id}:resume".encode("utf-8")).hexdigest()[:40]
    cwd = str(entry.get("cwd") or "")
    _visibility().announce_start(
        {
            "tool_input": {"subagent_type": entry.get("type"), "prompt": str(data["tool_input"].get("Message") or "")},
            "cwd": cwd,
            "session_id": session,
            "tool_use_id": tuid,
        },
        client="antigravity", model="policy", effort="policy", source="pre", confirmed=False,
    )
    state = _visibility().attach_child(tuid, child, str(entry.get("spawn_type") or ""), cwd, f"{child}#{tuid[3:11]}")
    if state != "attached":
        _warn(f"{entry.get('type')}: the resumed subagent was not tied to its run ({state}); it cannot be confirmed")


def _reported_and_ended(log: Path, parent: str, since: float) -> bool:
    """The child's own log proves the end of the run begun at `since`: the last row is a final answer (no tool call),
    its report went to the parent in that same turn, and every background task it started has reported its end."""
    rows = _log_rows(log, since)
    if not any(r.get("type") in ("SYSTEM_MESSAGE", "USER_INPUT") for r in rows):
        return False  # the message that begins this run has not arrived yet
    last = rows[-1]
    if last.get("type") != "PLANNER_RESPONSE" or last.get("status") != "DONE" or last.get("tool_calls"):
        return False
    text = [str(r.get("content") or "") for r in rows]
    turn = max((i for i, r in enumerate(rows) if r.get("type") in ("SYSTEM_MESSAGE", "USER_INPUT")))
    sent = f'Message sent to "{parent}"'
    if not any(r.get("type") == "GENERIC" and r.get("status") == "DONE" and sent in t
               for r, t in zip(rows[turn:], text[turn:])):
        return False
    started = {m for r, t in zip(rows, text) if r.get("type") == "GENERIC" for m in TASK_STARTED_RE.findall(t)}
    ended = {m for r, t in zip(rows, text) if r.get("type") == "SYSTEM_MESSAGE" for m in TASK_ENDED_RE.findall(t)}
    return started <= ended


def _finish_reported_child(payload: dict[str, Any]) -> None:
    """Second source for a child's end when its Stop event was missed: read before the parent's next command runs, one
    child per command so that the hook stays inside its time. A product change made in between makes the run no evidence."""
    parent = str(payload.get("conversationId") or "")
    log = str(payload.get("transcriptPath") or "")
    if not parent or parent not in log:
        return
    for entry in _visibility().load()["agents"]:
        child = str(entry.get("child") or "")
        if entry.get("stop") or entry.get("session") != parent or not child:
            continue
        try:
            child_log = log.replace(parent, child)
            ended = _reported_and_ended(Path(child_log), parent, entry["start"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            _warn(f"{entry.get('type')}: the subagent's log was not read ({type(exc).__name__}: {exc})"[:200])
            continue
        if ended:
            _finish_child(entry, True, child_log)
            return


def _pre_tool_use(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("hookEventName") != "PreToolUse":
        return _tool_denial(MALFORMED_COMMAND)

    if not isinstance(payload.get("toolCall"), dict):
        return _tool_denial(MALFORMED_COMMAND)
    data = _normalize(payload)
    if data["source_tool"] == "invoke_subagent":
        _record_subagent("PreToolUse", payload)
        return {"decision": "allow"}
    if data["source_tool"] == "send_message":
        try:
            _resume_child(payload)
        except Exception as exc:
            _warn(f"a resumed subagent was not recorded ({type(exc).__name__})")
        return {"decision": "allow"}
    if data["source_tool"] != "run_command":
        return _tool_denial(MALFORMED_COMMAND)

    command = data["tool_input"]["command"]
    cwd = data["cwd"]
    if (not isinstance(command, str) or not command.strip() or "\x00" in command
            or not isinstance(cwd, str) or not Path(cwd).is_absolute() or not Path(cwd).is_dir()):
        return _tool_denial(MALFORMED_COMMAND)

    gate_input = {"tool_name": data["tool_name"], "tool_input": data["tool_input"], "cwd": cwd}
    entry = None
    try:
        # Antigravity does not name the agent; the conversation is a subagent's when its creation was recorded.
        entry = _visibility().child_entry(data["session_id"])
        if entry:
            gate_input["agent_type"] = str(entry.get("spawn_type") or "agent")
    except Exception as exc:  # not known who asks: neither the main session's rights nor a tester's
        gate_input["agent_type"] = "unknown"
        _warn(f"agent state not read ({type(exc).__name__}); test commands are refused until it can be")
    try:
        reason = _rules_gate_decision(gate_input)
    except Exception:
        return _tool_denial(GATE_UNAVAILABLE)
    if reason:
        return _tool_denial(str(reason))
    if entry is None:
        try:
            _finish_reported_child(payload)  # after the decision: it can never delay or change a refusal
        except Exception as exc:
            _warn(f"the end of a subagent was not checked ({type(exc).__name__})")
    return {"decision": "allow"}


def _post_tool_use(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict) and payload.get("hookEventName") == "PostToolUse":
        call = payload.get("toolCall")
        if isinstance(call, dict) and call.get("name") == "invoke_subagent":
            _record_subagent("PostToolUse", payload)
    return {}


def _rules_gate_decision(data: dict[str, Any]) -> str | None:
    # `python -I` excludes the script directory from sys.path. Add only this
    # adapter's sibling hook directory so the existing local gate can import.
    hooks_dir = str(Path(__file__).resolve().parent)
    if hooks_dir not in sys.path:
        sys.path.insert(0, hooks_dir)
    from rules_gate import decide

    return decide(data)


def adapt(event: str, payload: Any, workspace_root: Path | None = None,
          rules_file: Path | None = None) -> dict[str, Any]:
    if event == "PreInvocation":
        # Older clients can keep a previous hook registration in memory.
        return {}
    if workspace_root is not None:
        scope = _workspace_scope(payload, workspace_root)
        if scope is False:
            return {"decision": "allow"} if event == "PreToolUse" else {}
        if scope is None:
            if event == "PreToolUse":
                return _tool_denial(MALFORMED_WORKSPACE)
            return {}
        if event == "SessionStart":
            return _session_start(rules_file) if rules_file is not None else {}
    if event == "PreToolUse":
        return _pre_tool_use(payload)
    if event == "PostToolUse":
        return _post_tool_use(payload)
    if event == "Stop":
        return _stop(payload)
    raise ValueError("unsupported Antigravity hook event")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] not in {"PreToolUse", "PostToolUse", "PreInvocation", "SessionStart", "Stop"}:
        print("Expected PreToolUse, PostToolUse, PreInvocation, SessionStart, or Stop.", file=sys.stderr)
        return 2
    event = args[0]
    workspace_root = None
    rules_file = None
    options = args[1:]
    if options:
        if len(options) != 4 or options[0] != "--workspace-root" or options[2] != "--rules-file":
            print("Expected optional --workspace-root <path> --rules-file <path> after the event.",
                  file=sys.stderr)
            return 2
        workspace_root = _resolved_absolute(options[1])
        rules_file = _resolved_absolute(options[3])
        if workspace_root is None or rules_file is None:
            print("Workspace root and rules file must be absolute paths.", file=sys.stderr)
            return 2
    try:
        payload = json.load(sys.stdin.buffer)
        result = adapt(event, payload, workspace_root, rules_file)
    except Exception as exc:
        _warn(f"{event} hook failed ({type(exc).__name__})")
        # Shell permission checks fail closed if the payload cannot be read.
        if event == "PreToolUse":
            result = _tool_denial(GATE_UNAVAILABLE)
        else:
            result = {}
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
