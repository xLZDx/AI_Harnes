#!/usr/bin/env python3
"""Fail-closed adapter for Antigravity PreToolUse and PreInvocation hooks.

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


def adapt(event: str, payload: Any) -> dict[str, Any]:
    if event == "PreInvocation":
        return _pre_invocation(payload)
    if event == "PreToolUse":
        return _pre_tool_use(payload)
    raise ValueError("unsupported Antigravity hook event")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or args[0] not in {"PreToolUse", "PreInvocation"}:
        print("Expected PreToolUse or PreInvocation.", file=sys.stderr)
        return 2

    event = args[0]
    try:
        payload = json.load(sys.stdin.buffer)
        result = adapt(event, payload)
    except Exception:
        # Return the host-native blocking response; never fail open on bad JSON
        # or an unexpected adapter error.
        result = _model_denial() if event == "PreInvocation" else _tool_denial(GATE_UNAVAILABLE)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
