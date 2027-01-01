#!/usr/bin/env python3
"""PreToolUse hook on the PM Bridge send tools (every tool whose name starts with gpt_send): refuses a full-sprint review
request that could never be recorded, or that holds a second line of the same header with a broken value.

The ledger and the push gate accept an approval only when its request holds exactly one line each of the scope, HEAD, BASE,
TARGET and HARNESS_DELIVERY_BASE. Without this check a second HEAD line (usually a sample of the wanted answer) shows up only
after the review, and the whole review has to be asked for again. Other messages pass, and so does everything when this
hook fails: it saves a wasted review, the approval itself is still checked by the ledger and by the push gate.
Kill switch: HARNESS_GPT_REQUEST_FORM=off. Stdlib only.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def decide(data: dict) -> str | None:
    """Deny reason, or None to allow."""
    if not str(data.get("tool_name") or "").startswith("mcp__pm-bridge__gpt_send"):
        return None
    text = (data.get("tool_input") or {}).get("text")
    if not isinstance(text, str):
        return None
    from _pm_approval import request_form_problems
    problems = request_form_problems(text)
    if not problems:
        return None
    return ("GPT-PM request form: an approval of this full-sprint request could not be recorded. Found: " + "; ".join(problems)
            + ". Each of HARNESS_REVIEW_SCOPE, HARNESS_DELIVERY_BASE, TARGET, BASE and HEAD must stand on exactly one line. "
              "Describe the wanted answer in words instead of showing a sample line, then send again.")


def main() -> int:
    if os.environ.get("HARNESS_GPT_REQUEST_FORM", "").lower() in {"off", "0", "false"}:
        return 0
    try:
        import _agentio
        reason = decide(_agentio.read_stdin())
    except Exception as exc:  # noqa: BLE001 - see the docstring
        sys.stderr.write(f"gpt_request_form: {type(exc).__name__}: {exc}\n")
        return 0
    if reason:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                  "permissionDecisionReason": reason}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
