#!/usr/bin/env python3
"""Fail-closed adapter for Antigravity workspace hooks.

The adapter translates Antigravity's documented run_command payload into the
existing local rules gate. It does not launch tools, agents, or model providers.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import sys
from pathlib import Path
from typing import Any


GENERIC_SUBAGENT_TYPES = frozenset({"self", "research", "browser", "image-generator", "general-purpose"})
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


def _record_subagent(event: str, payload: dict[str, Any]) -> None:
    call = payload.get("toolCall")
    if not isinstance(call, dict):
        return
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    specs = args.get("Subagents")
    if not isinstance(specs, list):
        print("[agent] Antigravity invoke_subagent has no Subagents array; lifecycle evidence not recorded",
              file=sys.stderr)
        return
    call_id = str(call.get("id") or "")
    if not call_id:
        print("[agent] Antigravity invoke_subagent has no tool-call ID; lifecycle evidence not recorded",
              file=sys.stderr)
        return
    session = str(payload.get("conversationId") or "")
    hooks_dir = str(Path(__file__).resolve().parent)
    if hooks_dir not in sys.path:
        sys.path.insert(0, hooks_dir)
    import agent_visibility

    for index, spec in enumerate(specs):
        if not isinstance(spec, dict):
            print(f"[agent] Antigravity subagent #{index + 1} has an invalid spec; lifecycle evidence not recorded",
                  file=sys.stderr)
            continue
        role = _subagent_role(spec)
        cwd = _subagent_cwd(payload, spec)
        # Antigravity exposes the parent tool-call ID for both hooks, not a child ID.
        # Derive one stable ID per entry so parallel subagents never collapse into one ledger run.
        tuid = "ag-" + hashlib.sha256(f"{call_id}:{index}".encode("utf-8")).hexdigest()[:40]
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
            # Antigravity only reports parent invoke_subagent PostToolUse without per-child exit status or
            # independently confirmed child role identity, so child execution is recorded as unconfirmed.
            raw_resp = payload.get("toolResponse") if isinstance(payload.get("toolResponse"), dict) else {}
            failed = bool(raw_resp.get("isError") or raw_resp.get("error"))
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


def _pre_tool_use(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("hookEventName") != "PreToolUse":
        return _tool_denial(MALFORMED_COMMAND)

    call = payload.get("toolCall")
    if not isinstance(call, dict):
        return _tool_denial(MALFORMED_COMMAND)
    if call.get("name") == "invoke_subagent":
        _record_subagent("PreToolUse", payload)
        return {"decision": "allow"}
    if call.get("name") != "run_command":
        return _tool_denial(MALFORMED_COMMAND)
    args = call.get("args")
    if not isinstance(args, dict):
        return _tool_denial(MALFORMED_COMMAND)

    command = args.get("CommandLine")
    cwd = payload.get("cwd")
    if (not isinstance(command, str) or not command.strip() or "\x00" in command
            or not isinstance(cwd, str) or not Path(cwd).is_absolute() or not Path(cwd).is_dir()):
        return _tool_denial(MALFORMED_COMMAND)

    # Antigravity does not supply the host tools' session or agent role. Only
    # map the actual shell executable exposed by this operating system.
    tool_name = "PowerShell" if os.name == "nt" else "Bash"
    gate_input = {
        "tool_name": tool_name,
        "tool_input": {"command": command},
        "cwd": cwd,
    }
    try:
        reason = _rules_gate_decision(gate_input)
    except Exception:
        return _tool_denial(GATE_UNAVAILABLE)
    if reason:
        return _tool_denial(str(reason))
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
    raise ValueError("unsupported Antigravity hook event")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] not in {"PreToolUse", "PostToolUse", "PreInvocation", "SessionStart"}:
        print("Expected PreToolUse, PostToolUse, PreInvocation, or SessionStart.", file=sys.stderr)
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
    except Exception:
        # Shell permission checks fail closed if the payload cannot be read.
        if event == "PreToolUse":
            result = _tool_denial(GATE_UNAVAILABLE)
        else:
            result = {}
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
