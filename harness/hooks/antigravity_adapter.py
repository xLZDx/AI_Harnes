#!/usr/bin/env python3
"""Fail-closed adapter for Antigravity workspace hooks.

The adapter translates Antigravity's documented run_command payload into the
existing local rules gate. It does not launch tools, agents, or model providers.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any


ALLOWED_MODELS = frozenset({"gemini-4-hydrogen-medium", "gemini-4-neon-low"})
MODEL_POLICY = (
    "Select gemini-4-hydrogen-medium for typical code and UI, or "
    "gemini-4-neon-low for complex logic. Other or unspecified models are not allowed."
)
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


def _model_denial() -> dict[str, Any]:
    return {
        "terminationBehavior": "terminate",
        "injectSteps": [{"errorMessage": {"userMessage": MODEL_POLICY}}],
    }


def _tool_denial(reason: str) -> dict[str, Any]:
    return {"decision": "deny", "reason": reason}


def _pre_invocation(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("hookEventName") != "PreInvocation":
        return _model_denial()
    model = payload.get("modelName")
    if not isinstance(model, str) or model.strip().casefold() not in ALLOWED_MODELS:
        return _model_denial()
    return {}


def _pre_tool_use(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or payload.get("hookEventName") != "PreToolUse":
        return _tool_denial(MALFORMED_COMMAND)

    call = payload.get("toolCall")
    if not isinstance(call, dict) or call.get("name") != "run_command":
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
    if workspace_root is not None:
        scope = _workspace_scope(payload, workspace_root)
        if scope is False:
            return {"decision": "allow"} if event == "PreToolUse" else {}
        if scope is None:
            if event == "PreToolUse":
                return _tool_denial(MALFORMED_WORKSPACE)
            if event == "PreInvocation":
                return _model_denial()
            return {}
        if event == "SessionStart":
            return _session_start(rules_file) if rules_file is not None else {}
    if event == "PreInvocation":
        return _pre_invocation(payload)
    if event == "PreToolUse":
        return _pre_tool_use(payload)
    raise ValueError("unsupported Antigravity hook event")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] not in {"PreToolUse", "PreInvocation", "SessionStart"}:
        print("Expected PreToolUse, PreInvocation, or SessionStart.", file=sys.stderr)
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
        # Return the host-native blocking response; never fail open on bad JSON
        # or an unexpected adapter error.
        if event == "PreInvocation":
            result = _model_denial()
        elif event == "PreToolUse":
            result = _tool_denial(GATE_UNAVAILABLE)
        else:
            result = {}
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
