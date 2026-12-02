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
provably not shown), ExitPlanMode is denied unless a fresh UserPromptSubmit event recorded the same
direct operator request or literal GO/ГО as the latest genuine user transcript row. The event
receipt is one-shot and is consumed under the same lock as the transcript-row identity. Rewriting a
transcript row, even with different wording or metadata, cannot manufacture a new UserPromptSubmit
event. "Genuine" transcript rows still use _report_common's definition -- not tool output, hook
feedback, sidechain/subagent messages, or compaction boundaries.

In every OTHER permission mode (default/plan/acceptEdits/anything else, including a missing or
unrecognized field), the dialog is real and a click on it is real consent -- this hook allows
unconditionally and does not touch normal interactive plan-mode UX at all.

Deliberately scoped to ExitPlanMode only, not to git commit/push or Edit/Write in general -- this
fixes the specific mechanism that failed (a UI-consent channel silently defeated by a permission
mode), not a general "was there ever a GO" audit, which is a much larger, separate question the
operator did not ask for here.

Missing or unrecognized hook input and permission modes other than bypassPermissions remain
fail-open so this hook does not break sessions outside its proven target. Once bypassPermissions is
confirmed, a missing transcript path and authorization, marker-read, or marker-write failures deny
plan exit. This hook can only ever make plan-exit *stricter* than default Claude Code behavior; it
can never grant a permission the harness itself would not have granted.

Kill switch: CLAUDE_PLAN_APPROVAL_GATE=off (session/process-level, set before this Claude Code
process starts -- same convention as every other kill switch in this hook set).

Claude Code only: Codex has no ExitPlanMode tool, so this hook never fires there (matcher ExitPlanMode)
and, if registered by mistake, allows everything because the payload has no permission_mode=bypassPermissions
ExitPlanMode call. The marker folder now comes from _agentio.state_dir (HARNESS_HOOK_STATE override) instead
of a hard-coded drive path; CLAUDE_HOOK_STATE_DIR still wins when set.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _agentio as agentio  # noqa: E402

GO_RE = re.compile(r"^(?:GO|ГО)[.!?]?$", re.IGNORECASE)


def state_dir() -> Path:
    override = os.environ.get("CLAUDE_HOOK_STATE_DIR")
    if override:
        target = Path(override) / "claude_plan_approval"
        target.mkdir(parents=True, exist_ok=True)
        return target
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


def _authorization_text_digest(text: str) -> str:
    normalized = " ".join(text.split()).casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _exact_text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _transcript_digest(transcript_path: str) -> str:
    canonical = os.path.normcase(os.path.abspath(os.path.expanduser(transcript_path)))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _prompt_receipt_matches(value: dict, data: dict, transcript_path: str,
                            authorization_text: str) -> dict | None:
    receipt = value.get("prompt_event")
    session_id = data.get("session_id")
    if (not isinstance(receipt, dict) or receipt.get("version") != 1
            or receipt.get("consumed") is not False or receipt.get("eligible") is not True
            or not isinstance(session_id, str) or not session_id.strip()
            or receipt.get("session_id") != session_id
            or receipt.get("transcript_digest") != _transcript_digest(transcript_path)
            or receipt.get("prompt_digest") != _exact_text_digest(authorization_text)
            or not isinstance(receipt.get("event_id"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", receipt["event_id"])):
        return None
    return receipt


def record_prompt_event(data: dict) -> bool:
    """Replace the pending one-shot receipt for every real UserPromptSubmit event."""
    transcript_path = data.get("transcript_path")
    session_id = data.get("session_id")
    if (not isinstance(transcript_path, str) or not transcript_path.strip()
            or not isinstance(session_id, str) or not session_id.strip()):
        return False
    path = marker_path(transcript_path)
    if path is None:
        return False
    prompt = data.get("prompt")
    if not isinstance(prompt, str):
        prompt_digest = None
        eligible = False
    else:
        try:
            authorization_text = agentio._operator_instruction_text(prompt)
            if authorization_text is None:
                prompt_digest = None
                eligible = False
            else:
                authorization_text = authorization_text.strip()
                prompt_digest = _exact_text_digest(authorization_text)
                eligible = bool(authorization_text and not agentio._has_edit_cancellation(authorization_text)
                                and (agentio._contains_direct_edit_request(authorization_text)
                                     or _is_explicit_go(authorization_text)))
        except (UnicodeError, RecursionError):
            prompt_digest = None
            eligible = False
    receipt = {
        "version": 1,
        "event_id": secrets.token_hex(16),
        "session_id": session_id,
        "transcript_digest": _transcript_digest(transcript_path),
        "prompt_digest": prompt_digest,
        "eligible": eligible,
        "consumed": False,
    }
    try:
        with agentio.file_lock(path, wait=0.5) as got:
            if not got:
                return False
            value = _read_marker(path)
            value["prompt_event"] = receipt
            agentio.atomic_write_text(path, json.dumps(value))
        return True
    except Exception:
        return False


def _next_consumed_ids(value: dict, source_ids: list[str], known_source_ids: list[str],
                       authorization_text: str, *, fresh_operator_event: bool = False
                       ) -> tuple[list[str], list[str], dict[str, str]] | None:
    if (not isinstance(source_ids, list) or not source_ids
            or any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item, re.I)
                   for item in source_ids)):
        return None
    if not isinstance(authorization_text, str) or not authorization_text.strip():
        return None
    requested = {item.casefold() for item in source_ids}
    known = {item.casefold() for item in known_source_ids}
    if not requested.issubset(known):
        return None
    consumed_ids = value.get("operator_message_ids", [])
    if (not isinstance(consumed_ids, list)
            or any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item, re.I)
                   for item in consumed_ids)):
        return None
    legacy_consumed_ids = value.get("operator_message_legacy_ids", [])
    if (not isinstance(legacy_consumed_ids, list)
            or any(not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item, re.I)
                   for item in legacy_consumed_ids)):
        return None
    if value.get("operator_message_line") is not None:
        # A line-only marker has no content identity, so transcript rewrites cannot be
        # distinguished from a new request. Preserve it and fail closed for this session.
        return None
    identity_version = value.get("identity_version")
    if identity_version is not None and (type(identity_version) is not int or identity_version != 2):
        return None
    raw_text_digests = value.get("operator_message_text_digests", {})
    if not isinstance(raw_text_digests, dict):
        return None
    text_digests = {}
    for item, digest in raw_text_digests.items():
        if (not isinstance(item, str) or not re.fullmatch(r"[0-9a-f]{64}", item, re.I)
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest, re.I)):
            return None
        text_digests[item.casefold()] = digest.casefold()
    legacy_id = value.get("operator_message_id")
    if legacy_id is not None:
        if identity_version == 2:
            return None
        if not isinstance(legacy_id, str):
            return None
        if legacy_id.isdecimal():
            # The numeric legacy format has the same transcript-rewrite ambiguity.
            return None
        elif re.fullmatch(r"[0-9a-f]{64}", legacy_id, re.I):
            legacy_id = legacy_id.casefold()
            if legacy_id.casefold() in requested:
                return None
            if not any(item.casefold() == legacy_id for item in consumed_ids):
                consumed_ids.append(legacy_id)
        else:
            return None
    recorded_ids = {item.casefold() for item in (*consumed_ids, *legacy_consumed_ids)}
    if any(item not in recorded_ids for item in text_digests):
        return None
    if identity_version is None:
        old_ids = [*consumed_ids, *legacy_consumed_ids]
        if legacy_id is not None:
            old_ids.append(legacy_id.casefold())
        if any(item.casefold() not in known for item in old_ids):
            # An unversioned full-row hash can only migrate if it still names a row
            # in the transcript; otherwise metadata changes could turn a replay into a new ID.
            return None
    else:
        missing = [item.casefold() for item in (*consumed_ids, *legacy_consumed_ids)
                   if item.casefold() not in known]
        if missing and not fresh_operator_event:
            return None
        for item in missing:
            if not text_digests.get(item):
                # A missing legacy identity without text provenance stays fail-closed.
                # Version 2 may reuse identical text only after a fresh prompt receipt.
                return None
    if any(item.casefold() in requested for item in (*consumed_ids, *legacy_consumed_ids)):
        return None
    existing = {item.casefold() for item in legacy_consumed_ids}
    next_ids = [*consumed_ids, source_ids[0]]
    next_legacy_ids = [*legacy_consumed_ids,
                       *(item for item in source_ids[1:] if item.casefold() not in existing)]
    current_text_digest = _authorization_text_digest(authorization_text)
    for item in source_ids:
        text_digests[item.casefold()] = current_text_digest
    return next_ids, next_legacy_ids, text_digests


def consume_operator_go(path: Path | None, transcript_path: str,
                        expected_hit: tuple[str, str, int] | None,
                        expected_text: str | None = None,
                        session_id: str | None = None) -> bool:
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
            snapshot = _latest_genuine_go_snapshot(transcript_path, after)
            current_hit = snapshot["hit"] if snapshot else None
            if current_hit != expected_hit:
                return False
            if expected_text is not None and snapshot["text"] != expected_text:
                return False
            receipt = _prompt_receipt_matches(value, {"session_id": session_id}, transcript_path,
                                              snapshot["text"])
            if receipt is None:
                return False
            source_id, timestamp, _ = current_hit
            source_ids = snapshot["source_ids"]
            if not source_ids or source_ids[0] != source_id:
                return False
            next_ids = _next_consumed_ids(value, source_ids, snapshot["known_source_ids"],
                                          snapshot["text"], fresh_operator_event=True)
            if next_ids is None:
                return False
            (value["operator_message_ids"], value["operator_message_legacy_ids"],
             value["operator_message_text_digests"]) = next_ids
            value["identity_version"] = 2
            value["timestamp"] = timestamp
            value["prompt_event"] = {**receipt, "consumed": True}
            value.pop("operator_message_line", None)
            value.pop("operator_message_id", None)
            agentio.atomic_write_text(path, json.dumps(value))
        return True
    except Exception:
        return False


def consume_operator_message(path: Path | None, source_id: str | None, data: dict,
                             expected_text: str | None = None) -> bool:
    """Atomically consume the latest direct edit instruction, rejecting stale and reused rows."""
    if path is None or not source_id:
        return False
    try:
        if expected_text is None:
            initial = agentio.operator_edit_authorization(data)
            if initial[0] != source_id or not initial[3]:
                return False
            expected_text = initial[3]
        with agentio.file_lock(path, wait=0.5) as got:
            if not got:
                return False
            # A later user message can arrive after this hook began waiting for the lock.
            # Re-read the transcript so an older snapshot cannot authorize the plan exit.
            snapshot = agentio.operator_edit_authorization_snapshot(data)
            if (snapshot is None or snapshot["source_id"] != source_id
                    or snapshot["source_line"] is None or snapshot["text"] != expected_text):
                return False
            source_line = snapshot["source_line"]
            source_timestamp = snapshot["source_timestamp"]
            current_text = snapshot["text"]
            value = _read_marker(path)
            transcript_path = data.get("transcript_path")
            if not isinstance(transcript_path, str) or not transcript_path:
                return False
            receipt = _prompt_receipt_matches(value, data, transcript_path, current_text)
            if receipt is None:
                return False
            last_go = value.get("timestamp")
            if last_go is not None:
                if not isinstance(last_go, str) or not last_go or not source_timestamp \
                        or source_timestamp <= last_go:
                    return False
            source_ids = snapshot["source_ids"]
            if not source_ids or source_ids[0] != source_id:
                return False
            next_ids = _next_consumed_ids(value, source_ids, snapshot["known_source_ids"],
                                          snapshot["text"], fresh_operator_event=True)
            if next_ids is None:
                return False
            (value["operator_message_ids"], value["operator_message_legacy_ids"],
             value["operator_message_text_digests"]) = next_ids
            value["identity_version"] = 2
            value["prompt_event"] = {**receipt, "consumed": True}
            if _is_explicit_go(current_text):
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


def _is_explicit_go(text: str) -> bool:
    candidate = text.strip()
    if GO_RE.fullmatch(candidate):
        return True
    if (re.match(r"^(?:GO|ГО)[.!?](?:\s+|\r?\n)", candidate, re.IGNORECASE)
            and not agentio._has_edit_cancellation(candidate)
            and agentio._contains_direct_edit_request(candidate)):
        return True
    return False


def _latest_genuine_go_snapshot(transcript_path: str, after: str | None) -> dict | None:
    """One parsed transcript snapshot for GO semantics, IDs, and aliases."""
    snapshot = agentio._current_operator_snapshot({"transcript_path": transcript_path})
    text = snapshot["text"]
    source_id = snapshot["source_id"]
    source_line = snapshot["source_line"]
    timestamp = snapshot["source_timestamp"]
    if (snapshot["invalid"] or not text or not isinstance(source_id, str) or not isinstance(source_line, int)
            or not isinstance(timestamp, str) or not timestamp or (after and timestamp <= after)
            or agentio._has_edit_cancellation(text) or not _is_explicit_go(text)):
        return None
    return {
        "hit": (source_id, timestamp, source_line),
        "text": text,
        "source_ids": snapshot["source_ids"],
        "known_source_ids": snapshot["known_source_ids"],
    }


def latest_genuine_go(transcript_path: str, after: str | None) -> tuple[str, str, int] | None:
    """Identity, timestamp and line of the current genuine literal GO/ГО, else None."""
    snapshot = _latest_genuine_go_snapshot(transcript_path, after)
    return snapshot["hit"] if snapshot else None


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
        "decision": "block",
        "reason": reason,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }, ensure_ascii=False))
    sys.exit(0)


def main():
    raw_input = sys.stdin.read()
    if not raw_input.strip():
        deny("The plan-exit hook input is empty; plan exit is denied.")
        return
    try:
        data = json.loads(raw_input)
    except ValueError:
        deny("The plan-exit hook input is malformed; plan exit is denied.")
        return

    if not isinstance(data, dict):
        deny("The plan-exit hook input must be a JSON object; plan exit is denied.")
        return

    if os.environ.get("CLAUDE_PLAN_APPROVAL_GATE", "").lower() == "off":
        allow()

    if data.get("hook_event_name") == "UserPromptSubmit":
        try:
            recorded = record_prompt_event(data)
        except Exception:
            recorded = False
        if recorded:
            return
        print(json.dumps({"decision": "block",
                          "reason": "The operator prompt could not be recorded safely; it was not processed."},
                         ensure_ascii=False))
        return

    if data.get("tool_name", "ExitPlanMode") != "ExitPlanMode":  # Codex has no ExitPlanMode; never registered there
        allow()
        return

    if data.get("permission_mode") != "bypassPermissions":
        allow()
        return

    transcript_path = data.get("transcript_path")
    if not transcript_path:
        deny("The current operator transcript is unavailable; plan exit is denied.")
        return
    session_id = data.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        deny("The current operator session identity is unavailable; plan exit is denied.")
        return

    try:
        if agentio.operator_forbids_edit(data):
            deny("The latest genuine operator message prohibits edits; the plan cannot proceed to implementation.")
            return

        mpath = marker_path(transcript_path)
        direct_id, _, _, direct_text = agentio.operator_edit_authorization(data)
        if direct_id:
            if consume_operator_message(mpath, direct_id, data, expected_text=direct_text):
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

        go_snapshot = _latest_genuine_go_snapshot(transcript_path, after)
        if go_snapshot is None:
            deny(REASON)
            return

        if consume_operator_go(mpath, transcript_path, go_snapshot["hit"],
                               expected_text=go_snapshot["text"], session_id=session_id):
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
        deny("The operator authorization could not be verified; plan exit is denied.")
