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
requests are consumed atomically by transcript row identity; GO remains a one-way marker by
transcript timestamp. A single old authorization cannot silently reauthorize a later plan exit.

In every OTHER permission mode (default/plan/acceptEdits/anything else, including a missing or
unrecognized field), the dialog is real and a click on it is real consent -- this hook allows
unconditionally and does not touch normal interactive plan-mode UX at all.

Deliberately scoped to ExitPlanMode only, not to git commit/push or Edit/Write in general -- this
fixes the specific mechanism that failed (a UI-consent channel silently defeated by a permission
mode), not a general "was there ever a GO" audit, which is a much larger, separate question the
operator did not ask for here.

Fail-open on any missing field, unreadable transcript, or internal error -- a safety net that can
itself hang a session on every plan is worse than no net. This hook can only ever make plan-exit
*stricter* than default Claude Code behavior; it can never grant a permission the harness itself
would not have granted.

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

from _report_common import _non_human_origin, _operator_text, _tail_rows  # noqa: E402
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


def load_marker(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8")).get("timestamp")
    except (OSError, ValueError):
        pass
    return None


def _read_marker(path: Path) -> dict:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("plan approval marker is not an object")
    return value


def save_marker(path: Path | None, timestamp: str) -> bool:
    if path is None or not timestamp:
        return False
    try:
        with agentio.file_lock(path, wait=0.5) as got:
            if not got:
                return False
            value = _read_marker(path)
            value["timestamp"] = timestamp
            agentio.atomic_write_text(path, json.dumps(value))
        return True
    except (OSError, ValueError):
        return False


def consume_operator_message(path: Path | None, source_id: str | None, data: dict) -> bool:
    """Atomically consume the latest direct edit instruction, rejecting stale and reused rows."""
    if path is None or not source_id:
        return False
    try:
        source_line = int(source_id)
    except (TypeError, ValueError):
        return False
    try:
        with agentio.file_lock(path, wait=0.5) as got:
            if not got:
                return False
            # A later user message can arrive after this hook began waiting for the lock.
            # Re-read the transcript so an older snapshot cannot authorize the plan exit.
            if agentio.operator_edit_authorization_id(data) != source_id:
                return False
            value = _read_marker(path)
            consumed_line = value.get("operator_message_line")
            if consumed_line is None:
                legacy_id = value.get("operator_message_id")
                if legacy_id is None:
                    consumed_line = 0
                elif isinstance(legacy_id, str) and legacy_id.isdecimal():
                    consumed_line = int(legacy_id)
                else:
                    return False
            elif type(consumed_line) is not int or consumed_line < 0:
                return False
            if source_line <= consumed_line:
                return False
            value["operator_message_line"] = source_line
            value.pop("operator_message_id", None)
            agentio.atomic_write_text(path, json.dumps(value))
        return True
    except (OSError, ValueError):
        return False


def latest_genuine_go(transcript_path: str, after: str | None) -> str | None:
    """Timestamp of the most recent genuine operator GO/GO row strictly after `after`, else None."""
    best: str | None = None
    for row in _tail_rows(transcript_path, full=True):
        if row.get("type") != "user":
            continue
        if row.get("isCompactSummary") or row.get("isMeta") or row.get("isSidechain"):
            continue
        if _non_human_origin(row):
            continue
        ts = row.get("timestamp") or ""
        if after and ts <= after:
            continue
        text = _operator_text((row.get("message") or {}).get("content"))
        if text and GO_RE.search(text):
            if best is None or ts > best:
                best = ts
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

    if agentio.operator_forbids_edit(data):
        deny("The latest genuine operator message prohibits edits; the plan cannot proceed to implementation.")
        return
    transcript_path = data.get("transcript_path")
    if not transcript_path:
        allow()
        return

    mpath = marker_path(transcript_path)
    direct_id = agentio.operator_edit_authorization_id(data)
    if direct_id:
        if consume_operator_message(mpath, direct_id, data):
            allow()
            return
        deny("This direct operator authorization was already consumed or was superseded by a newer message.")
        return

    after = load_marker(mpath)

    hit = latest_genuine_go(transcript_path, after)
    if hit is None:
        deny(REASON)
        return

    save_marker(mpath, hit)
    allow()


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        # A safety hook must never be the thing that breaks a session.
        allow()
