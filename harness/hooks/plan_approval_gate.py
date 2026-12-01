#!/usr/bin/env python3
"""PreToolUse hook on ExitPlanMode -- closes the silent-auto-approve gap under bypassPermissions.

Found 2026-08-22 (pm-bridge, Gate 8 -> Gate 9): the global settings.json has
`permissions.defaultMode = "bypassPermissions"`. In that mode the ExitPlanMode approval dialog is
never shown to the operator -- the harness auto-approves it -- but the tool call still returns the
same text it would after a real click: "User has approved your plan. You can now start coding." A
session cannot distinguish a genuine approval from a silent auto-approve by that text alone, and one
session did not: it treated the auto-approved return as equivalent to the operator's own literal
GO/GO under CLAUDE.md Sec4, wrote Gate 8 (commit a831af9), and started Gate 9 before anyone had
actually said yes. No PreToolUse hook covered ExitPlanMode at all until this one -- the whole
registered fleet (shell_policy_gate, decision_log_gate, codex_review_gate, gpt_review_gate,
report_gate) matches only Bash|PowerShell.

What this hook does: when permission_mode is bypassPermissions (the one mode where the dialog is
provably not shown), ExitPlanMode is denied unless the current genuine operator message directly
requests implementation of the proposed work and has not already authorized an exit, or a genuine
operator-typed message containing a literal GO or ГО has arrived since the last time this same check
consumed one. "Genuine" reuses _report_common's own definition -- a real user-typed row, not a
tool_result, not hook feedback, not a sidechain/subagent message, not a compaction boundary. Direct
requests and GO share one consumed-row identity list under the marker lock; GO also advances a
timestamp cursor. A single old authorization cannot silently reauthorize a later plan exit.

In every OTHER permission mode (default/plan/acceptEdits/anything else, including a missing or
unrecognized field), the dialog is real and a click on it is real consent -- this hook allows
unconditionally and does not touch normal interactive plan-mode UX at all.

Deliberately scoped to ExitPlanMode only, not to git commit/push or Edit/Write in general -- this
fixes the specific mechanism that failed (a UI-consent channel silently defeated by a permission
mode), not a general "was there ever a GO" audit, which is a much larger, separate question the
operator did not ask for here.

Missing or unrecognized hook input and a missing transcript path remain fail-open so this hook
does not break sessions outside its proven target. Once bypassPermissions and a transcript are
present, authorization, marker-read, or marker-write failures deny plan exit. This hook can only
ever make plan-exit *stricter* than default Claude Code behavior; it can never grant a permission
the harness itself would not have granted.

Kill switch: CLAUDE_PLAN_APPROVAL_GATE=off (session/process-level, set before this Claude Code
process starts -- same convention as every other kill switch in this hook set).

Claude Code only: Codex has no ExitPlanMode tool, so this hook never fires there (matcher ExitPlanMode)
and, if registered by mistake, allows everything because the payload has no permission_mode=bypassPermissions
ExitPlanMode call. The marker folder now comes from _agentio.state_dir (HARNESS_HOOK_STATE override) instead
of a hard-coded drive path; CLAUDE_HOOK_STATE_DIR still wins when set.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _agentio as agentio  # noqa: E402

GO_RE = re.compile(r"\bGO\b|\bГО\b", re.IGNORECASE)


def state_dir() -> Path:
    override = os.environ.get("CLAUDE_HOOK_STATE_DIR")
    if override:
        try:
            target = Path(override) / "claude_plan_approval"
            target.mkdir(parents=True, exist_ok=True)
            return target
        except OSError:
            pass
    return agentio.state_dir("plan_approval")


def marker_path(transcript_path: str) -> Path | None:
    try:
        return state_dir() / f"{Path(transcript_path).stem}.json"
    except OSError:
        return None


def _read_marker(path: Path) -> dict:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("plan approval marker is not an object")
    return value


def _next_consumed_ids(value: dict, source_id: str) -> list[str] | None:
    consumed_ids = value.get("operator_message_ids", [])
    if not isinstance(consumed_ids, list) or any(not isinstance(item, str) for item in consumed_ids):
        return None
    if value.get("operator_message_line") is not None:
        # A line-only marker has no content identity, so transcript rewrites cannot be
        # distinguished from a new request. Preserve it and fail closed for this session.
        return None
    legacy_id = value.get("operator_message_id")
    if legacy_id is not None:
        if not isinstance(legacy_id, str):
            return None
        if legacy_id.isdecimal():
            # The numeric legacy format has the same transcript-rewrite ambiguity.
            return None
        elif re.fullmatch(r"[0-9a-f]{64}", legacy_id, re.I):
            legacy_id = legacy_id.casefold()
            if legacy_id.casefold() == source_id.casefold():
                return None
            if not any(item.casefold() == legacy_id for item in consumed_ids):
                consumed_ids.append(legacy_id)
        else:
            return None
    if any(item.casefold() == source_id.casefold() for item in consumed_ids):
        return None
    return [*consumed_ids, source_id]


def consume_operator_go(path: Path | None, transcript_path: str,
                        expected_hit: tuple[str, str, int] | None) -> bool:
    """Atomically consume the latest genuine GO row; failures must deny plan exit."""
    if path is None or not transcript_path or not expected_hit:
        return False
    try:
        with agentio.file_lock(path, wait=0.5) as got:
            if not got:
                return False
            value = _read_marker(path)
            after = value.get("timestamp")
            if after is not None and (not isinstance(after, str) or not after):
                return False
            current_hit = latest_genuine_go(transcript_path, after)
            if current_hit != expected_hit:
                return False
            source_id, timestamp, _ = current_hit
            consumed_ids = _next_consumed_ids(value, source_id)
            if consumed_ids is None:
                return False
            value["operator_message_ids"] = consumed_ids
            value["timestamp"] = timestamp
            value.pop("operator_message_line", None)
            value.pop("operator_message_id", None)
            agentio.atomic_write_text(path, json.dumps(value))
        return True
    except Exception:
        return False


def consume_operator_message(path: Path | None, source_id: str | None, data: dict) -> bool:
    """Atomically consume the latest direct edit instruction, rejecting stale and reused rows."""
    if path is None or not source_id:
        return False
    try:
        with agentio.file_lock(path, wait=0.5) as got:
            if not got:
                return False
            # A later user message can arrive after this hook began waiting for the lock.
            # Re-read the transcript so an older snapshot cannot authorize the plan exit.
            current_id, source_line, source_timestamp, current_text = agentio.operator_edit_authorization(data)
            if current_id != source_id or source_line is None:
                return False
            value = _read_marker(path)
            transcript_path = data.get("transcript_path")
            if not isinstance(transcript_path, str) or not transcript_path:
                return False
            last_go = value.get("timestamp")
            if last_go is not None:
                if not isinstance(last_go, str) or not last_go or not source_timestamp \
                        or source_timestamp <= last_go:
                    return False
            consumed_ids = _next_consumed_ids(value, source_id)
            if consumed_ids is None:
                return False
            value["operator_message_ids"] = consumed_ids
            if GO_RE.search(current_text):
                if not source_timestamp:
                    return False
                if last_go is None or source_timestamp > last_go:
                    value["timestamp"] = source_timestamp
            value.pop("operator_message_line", None)
            value.pop("operator_message_id", None)
            agentio.atomic_write_text(path, json.dumps(value))
        return True
    except Exception:
        return False


def latest_genuine_go(transcript_path: str, after: str | None) -> tuple[str, str, int] | None:
    """Identity, timestamp and line of the latest genuine GO row after `after`, else None."""
    best: tuple[str, str, int] | None = None
    for row in agentio.records(transcript_path):
        if row.get("authorization_invalid"):
            best = None
            continue
        if row.get("kind") != "user" or not row.get("whole_user"):
            continue
        # A newer genuine operator row supersedes an older unconsumed GO.
        best = None
        source_id = row.get("source_id")
        source_line = row.get("source_line")
        timestamp = row.get("source_timestamp")
        if not isinstance(source_id, str) or not isinstance(source_line, int) or not isinstance(timestamp, str):
            continue
        if after and timestamp <= after:
            continue
        text = agentio._operator_instruction_text(row.get("text") or "")
        if text is None:
            continue
        if text and GO_RE.search(text):
            candidate = (source_id, timestamp, source_line)
            if best is None or (timestamp, source_line) > (best[1], best[2]):
                best = candidate
    return best


REASON = (
    "PLAN-MODE АВТО-ОДОБРЕНИЕ БЕЗ ПОДТВЕРЖДЕНИЯ: сессия работает в permission_mode=bypassPermissions, "
    "поэтому диалог одобрения плана физически не показывается оператору -- ExitPlanMode вернул бы "
    "\"approved\" без того, чтобы кто-либо это видел (см. инцидент pm-bridge Gate 8->Gate 9, "
    "2026-08-22: план был закоммичен, а реального согласия на переход plan->build не было).\n\n"
    "Не полагайся на возврат этого инструмента как на GO. Вместо этого:\n"
    "  1. Покажи план текстом здесь, в чате (если ещё не показан).\n"
    "  2. Дождись, пока оператор ответит буквально GO или ГО.\n"
    "  3. После этого либо повтори ExitPlanMode, либо просто продолжай реализацию -- сам текстовый "
    "GO/ГО уже достаточен как авторизация (CLAUDE.md §4).\n\n"
    "Kill switch, если это ложное срабатывание: CLAUDE_PLAN_APPROVAL_GATE=off "
    "(process-level, до старта сессии)."
)


def allow():
    sys.exit(0)


def deny(reason: str) -> None:
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }, ensure_ascii=False))
    sys.exit(0)


def main():
    if os.environ.get("CLAUDE_PLAN_APPROVAL_GATE", "").lower() == "off":
        allow()

    try:
        data = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        allow()
        return

    if data.get("tool_name", "ExitPlanMode") != "ExitPlanMode":  # Codex has no ExitPlanMode; never registered there
        allow()
        return

    if data.get("permission_mode") != "bypassPermissions":
        allow()
        return

    transcript_path = data.get("transcript_path")
    if not transcript_path:
        allow()
        return

    try:
        if agentio.operator_forbids_edit(data):
            deny("The latest genuine operator message prohibits edits; the plan cannot proceed to implementation.")
            return

        mpath = marker_path(transcript_path)
        direct_id = agentio.operator_edit_authorization_id(data)
        if direct_id:
            if consume_operator_message(mpath, direct_id, data):
                allow()
                return
            deny("This direct operator authorization was already consumed or was superseded by a newer message.")
            return

        after = None
        if mpath is not None:
            try:
                marker_value = _read_marker(mpath)
                after = marker_value.get("timestamp")
            except (OSError, ValueError):
                deny("The saved plan approval state could not be read; plan exit is denied.")
                return

        hit = latest_genuine_go(transcript_path, after)
        if hit is None:
            deny(REASON)
            return

        if consume_operator_go(mpath, transcript_path, hit):
            allow()
            return
        deny("The operator GO could not be consumed safely; plan exit is denied.")
    except Exception:
        deny("The operator authorization could not be verified; plan exit is denied.")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        # A safety hook must never be the thing that breaks a session.
        allow()
