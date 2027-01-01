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
direct operator request or literal GO/ГО as the latest genuine user transcript row. The receipt is
bound to Claude's prompt_id UUID and that transcript row, and must match the prompt_id on
ExitPlanMode. Repeated deliveries of the same prompt_id are idempotent; a bounded set of seen IDs
prevents a duplicate from resetting a consumed receipt, and the hook fails closed rather than
evicting IDs when the set reaches its limit. A transcript row already bound to one prompt ID cannot
be rebound by a delayed event with another ID, even when the prompt text is identical. Every
version-2 receipt must appear in a valid ID history at recording and consumption. The receipt is
one-shot and is consumed under the same lock as the transcript-row identity. Rewriting a transcript
row cannot manufacture a new prompt_id. "Genuine" transcript rows still use _report_common's definition -- not tool output, hook
feedback, sidechain/subagent messages, or compaction boundaries.

In every other recognized permission mode (default/plan/acceptEdits/auto/dontAsk), the dialog is
real and a click on it is real consent -- this hook allows the valid PreToolUse event and does not
touch normal interactive plan-mode UX at all. Missing or unrecognized event context and invalid
permission-mode values are blocked before any unconditional allowance.

Deliberately scoped to ExitPlanMode only, not to git commit/push or Edit/Write in general -- this
fixes the specific mechanism that failed (a UI-consent channel silently defeated by a permission
mode), not a general "was there ever a GO" audit, which is a much larger, separate question the
operator did not ask for here.

The hook validates the event name and required event fields before any unconditional allowance.
Once bypassPermissions is confirmed, a missing transcript path and authorization, marker-read, or
marker-write failures deny plan exit. This hook can only ever make plan-exit *stricter* than default
Claude Code behavior; it can never grant a permission the harness itself would not have granted.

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
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _agentio as agentio  # noqa: E402

GO_RE = re.compile(r"^(?:GO|ГО)[.!?]?$", re.IGNORECASE)
PROMPT_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
MAX_SEEN_PROMPT_IDS = 4096
# Prompt receipts: wait longer for the marker lock and retry, because subagents and the
# Stop hook write to the same session at the same time (a 0.5 s wait dropped operator prompts).
PROMPT_LOCK_WAIT_SECONDS = 5.0
PROMPT_RECORD_ATTEMPTS = 3
PROMPT_RECORD_RETRY_SECONDS = 0.5
PERMISSION_MODES = frozenset({"default", "plan", "acceptEdits", "auto", "dontAsk", "bypassPermissions"})


def _valid_prompt_id(value: object) -> bool:
    return isinstance(value, str) and bool(PROMPT_ID_RE.fullmatch(value))


def _utc_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    try:
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _valid_user_prompt_event(data: dict) -> bool:
    return (data.get("hook_event_name") == "UserPromptSubmit"
            and isinstance(data.get("session_id"), str) and bool(data["session_id"].strip())
            and isinstance(data.get("transcript_path"), str) and bool(data["transcript_path"].strip())
            and _valid_prompt_id(data.get("prompt_id"))
            and isinstance(data.get("prompt"), str))


def _valid_pretool_event(data: dict) -> bool:
    mode = data.get("permission_mode")
    return (data.get("hook_event_name") == "PreToolUse"
            and isinstance(data.get("session_id"), str) and bool(data["session_id"].strip())
            and isinstance(data.get("transcript_path"), str) and bool(data["transcript_path"].strip())
            and _valid_prompt_id(data.get("prompt_id"))
            and isinstance(mode, str) and mode in PERMISSION_MODES
            and isinstance(data.get("tool_name"), str) and bool(data["tool_name"].strip())
            and isinstance(data.get("tool_input"), dict)
            and isinstance(data.get("tool_use_id"), str) and bool(data["tool_use_id"].strip()))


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


def _prompt_event_history(value: dict) -> tuple[list[str], dict[str, str]] | None:
    """Validate legacy history and v3 prompt receipts/row bindings."""
    receipt = value.get("prompt_event")
    version = receipt.get("version") if isinstance(receipt, dict) else None
    raw_seen = value.get("prompt_event_ids")
    if receipt is None:
        raw_seen = [] if raw_seen is None else raw_seen
    elif (not isinstance(receipt, dict) or version not in {2, 3} or raw_seen is None):
        # Neither legacy nor current receipts may authorize without their ID history.
        return None
    if (not isinstance(raw_seen, list) or len(raw_seen) > MAX_SEEN_PROMPT_IDS
            or any(not _valid_prompt_id(item) for item in raw_seen)):
        return None
    seen = [item.lower() for item in raw_seen]
    if len(set(seen)) != len(seen):
        return None
    if isinstance(receipt, dict):
        receipt_id = receipt.get("prompt_id")
        if not _valid_prompt_id(receipt_id) or receipt_id.lower() not in seen:
            return None

    raw_rows = value.get("prompt_event_rows", {})
    if (version == 3 and "prompt_event_rows" not in value
            or not isinstance(raw_rows, dict) or len(raw_rows) > MAX_SEEN_PROMPT_IDS):
        return None
    rows: dict[str, str] = {}
    for source_id, prompt_id in raw_rows.items():
        normalized_source = source_id.lower() if isinstance(source_id, str) else None
        if (not isinstance(source_id, str) or not re.fullmatch(r"[0-9a-f]{64}", source_id, re.I)
                or not _valid_prompt_id(prompt_id) or prompt_id.lower() not in seen):
            return None
        if normalized_source in rows:
            # Different spellings of one identity must not silently overwrite each other.
            return None
        rows[normalized_source] = prompt_id.lower()
    if isinstance(receipt, dict) and version == 2:
        legacy_ids = receipt.get("source_ids")
        legacy_line = receipt.get("source_line")
        if legacy_ids is not None or legacy_line is not None:
            if (not isinstance(legacy_ids, list) or not legacy_ids
                    or any(not isinstance(item, str)
                           or not re.fullmatch(r"[0-9a-f]{64}", item, re.I)
                           for item in legacy_ids)
                    or type(legacy_line) is not int or legacy_line < 1
                    or any(rows.get(item.lower()) != receipt["prompt_id"].lower()
                           for item in legacy_ids)):
                return None
    if "prompt_event_receipts" in value:
        if not isinstance(receipt, dict) or version != 3:
            return None
        frontier = value.get("prompt_event_frontier")
        if not isinstance(frontier, dict):
            return None
        frontier_source = frontier.get("source_id")
        frontier_line = frontier.get("source_line")
        frontier_prompt = frontier.get("prompt_id")
        frontier_timestamp = frontier.get("source_timestamp")
        if frontier_source is None:
            if (frontier_line is not None or frontier_prompt is not None
                    or frontier_timestamp is not None):
                return None
        elif (not isinstance(frontier_source, str)
              or not re.fullmatch(r"[0-9a-f]{64}", frontier_source, re.I)
              or type(frontier_line) is not int or frontier_line < 1
              or (frontier_prompt is not None and not _valid_prompt_id(frontier_prompt))
              or (frontier_timestamp is not None and _utc_timestamp(frontier_timestamp) is None)):
            return None
        raw_receipts = value.get("prompt_event_receipts")
        if not isinstance(raw_receipts, dict) or len(raw_receipts) > MAX_SEEN_PROMPT_IDS:
            return None
        normalized_receipt_ids: set[str] = set()
        for event_id, event_receipt in raw_receipts.items():
            normalized_event_id = event_id.lower() if isinstance(event_id, str) else None
            if (not _valid_prompt_id(event_id) or normalized_event_id in normalized_receipt_ids
                    or normalized_event_id not in seen
                    or not isinstance(event_receipt, dict)
                    or event_receipt.get("version") != 3
                    or event_receipt.get("prompt_id") != normalized_event_id
                    or not isinstance(event_receipt.get("session_id"), str)
                    or not event_receipt["session_id"].strip()
                    or not isinstance(event_receipt.get("transcript_digest"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", event_receipt["transcript_digest"], re.I)
                    or (event_receipt.get("prompt_digest") is not None
                        and (not isinstance(event_receipt["prompt_digest"], str)
                             or not re.fullmatch(r"[0-9a-f]{64}", event_receipt["prompt_digest"], re.I)))
                    or (event_receipt.get("eligible") is True
                        and event_receipt.get("prompt_digest") is None)
                    or type(event_receipt.get("consumed")) is not bool
                    or type(event_receipt.get("eligible")) is not bool):
                return None
            normalized_receipt_ids.add(normalized_event_id)
            source_id = event_receipt.get("source_id")
            mapped_sources = [key for key, mapped_id in rows.items()
                              if mapped_id == normalized_event_id]
            if event_receipt["consumed"]:
                if (not isinstance(source_id, str)
                        or not re.fullmatch(r"[0-9a-f]{64}", source_id, re.I)
                        or rows.get(source_id.lower()) != normalized_event_id
                        or mapped_sources != [source_id.lower()]):
                    return None
            elif source_id is not None or mapped_sources:
                # Pending events have no row binding; the transcript may lag.
                return None
        receipt_id = receipt.get("prompt_id")
        if (not _valid_prompt_id(receipt_id) or receipt_id.lower() not in raw_receipts
                or receipt != raw_receipts[receipt_id.lower()]):
            return None
    elif version == 3:
        # A v3 top-level receipt without its bounded history/map is malformed.
        return None
    return seen, rows


def _prompt_receipt_matches(value: dict, data: dict, transcript_path: str,
                            authorization_text: str, source_id: str | None,
                            transcript_prompt_id: str | None) -> dict | None:
    receipt = value.get("prompt_event")
    session_id = data.get("session_id")
    prompt_id = data.get("prompt_id")
    history = _prompt_event_history(value)
    if history is None:
        return None
    seen, rows = history
    pointer = value.get("prompt_event")
    if (not isinstance(pointer, dict) or pointer.get("version") != 3
            or not _valid_prompt_id(prompt_id)
            or pointer.get("prompt_id") != prompt_id.lower()):
        return None
    receipts = value.get("prompt_event_receipts")
    if isinstance(receipts, dict) and _valid_prompt_id(prompt_id):
        receipt = receipts.get(prompt_id.lower())
    if (not isinstance(receipt, dict) or receipt.get("version") != 3
            or receipt.get("consumed") is not False or receipt.get("eligible") is not True
            or not isinstance(session_id, str) or not session_id.strip()
            or receipt.get("session_id") != session_id
            or not _valid_prompt_id(prompt_id)
            or receipt.get("prompt_id") != prompt_id.lower()
            or receipt.get("transcript_digest") != _transcript_digest(transcript_path)
            or receipt.get("prompt_digest") != _exact_text_digest(authorization_text)
            or not isinstance(source_id, str) or not re.fullmatch(r"[0-9a-f]{64}", source_id, re.I)
            or not _valid_prompt_id(transcript_prompt_id)
            or transcript_prompt_id.lower() != prompt_id.lower()
            or receipt.get("source_id") is not None
            or source_id.lower() in rows
            or receipt.get("prompt_id", "").lower() not in seen):
        return None
    event_receipt = value.get("prompt_event_receipts", {}).get(prompt_id.lower())
    if (not isinstance(event_receipt, dict) or event_receipt.get("consumed") is not False
            or event_receipt.get("eligible") is not True
            or event_receipt.get("session_id") != session_id
            or event_receipt.get("transcript_digest") != _transcript_digest(transcript_path)
            or event_receipt.get("prompt_digest") != _exact_text_digest(authorization_text)):
        return None
    return event_receipt


def _bind_prompt_receipt(value: dict, receipt: dict, source_id: str | None) -> bool:
    """Bind only after the current transcript row explicitly names this prompt UUID."""
    if (not isinstance(source_id, str)
            or not re.fullmatch(r"[0-9a-f]{64}", source_id, re.I)):
        return False
    source_id = source_id.lower()
    prompt_id = receipt.get("prompt_id")
    history = _prompt_event_history(value)
    if history is None or not _valid_prompt_id(prompt_id):
        return False
    _, rows = history
    if source_id in rows and rows[source_id] != prompt_id.lower():
        return False
    if any(mapped_id == prompt_id.lower() and mapped_source != source_id
           for mapped_source, mapped_id in rows.items()):
        return False
    next_rows = dict(rows)
    next_rows[source_id] = prompt_id.lower()
    if len(next_rows) > MAX_SEEN_PROMPT_IDS:
        return False
    receipt["source_id"] = source_id
    receipts = value.get("prompt_event_receipts")
    if not isinstance(receipts, dict):
        return False
    receipts[prompt_id.lower()] = receipt
    value["prompt_event_receipts"] = receipts
    value["prompt_event_rows"] = next_rows
    return True


def _initialize_consumed_frontier(value: dict) -> None:
    """Allow safe migration only when no receipt remains capable of authorization."""
    if "prompt_event_frontier" in value or "prompt_event_receipts" not in value:
        return
    receipts = value.get("prompt_event_receipts")
    pointer = value.get("prompt_event")
    if (not isinstance(receipts, dict)
            or any(not isinstance(item, dict) or item.get("consumed") is not True
                   for item in receipts.values())
            or not isinstance(pointer, dict)
            or pointer.get("version") != 3
            or not _valid_prompt_id(pointer.get("prompt_id"))
            or receipts.get(pointer["prompt_id"].lower()) != pointer):
        return
    value["prompt_event_frontier"] = {
        "source_id": None, "source_line": None, "prompt_id": None,
        "source_timestamp": None,
    }


def _observe_prompt_frontier(value: dict, transcript_path: str,
                             expected_row: tuple[str, int, str | None, str | None, str] | None = None,
                             fresh_prompt_id: str | None = None,
                             fresh_receipt: dict | None = None,
                             expected_session_id: str | None = None,
                             require_unseen_prompt_id: bool = False
                             ) -> tuple[bool, bool]:
    """Monotonically observe the latest user row using exact canonical identity and line."""
    try:
        all_records, current_records = agentio.user_and_turn_records(transcript_path)
    except Exception:
        return False, False
    user_rows = [record for record in all_records
                 if record.get("kind") == "user" and record.get("whole_user")]
    current_rows = [record for record in current_records
                    if record.get("kind") == "user" and record.get("whole_user")]
    if not current_rows:
        return False, False
    candidate = current_rows[-1]
    candidate_id = candidate.get("source_id")
    candidate_line = candidate.get("source_line")
    candidate_prompt = candidate.get("prompt_id")
    candidate_timestamp = candidate.get("source_timestamp")
    candidate_text = candidate.get("text")
    sanitized_candidate = (agentio._operator_instruction_text(candidate_text)
                           if isinstance(candidate_text, str) else None)
    if (candidate.get("authorization_invalid")
            or not isinstance(candidate_id, str)
            or not re.fullmatch(r"[0-9a-f]{64}", candidate_id, re.I)
            or type(candidate_line) is not int or candidate_line < 1
            or (candidate_prompt is not None and not _valid_prompt_id(candidate_prompt))):
        return False, False
    candidate_id = candidate_id.lower()
    candidate_prompt = candidate_prompt.lower() if isinstance(candidate_prompt, str) else None
    candidate_timestamp_utc = _utc_timestamp(candidate_timestamp)
    candidate_timestamp_saved = candidate_timestamp if candidate_timestamp_utc is not None else None
    candidate_row = (candidate_id, candidate_line, candidate_prompt)
    expected_prompt = (expected_row[2].lower()
                       if expected_row is not None and isinstance(expected_row[2], str)
                       else expected_row[2] if expected_row is not None else None)
    if (expected_row is not None
            and (candidate_row != (expected_row[0].lower(), expected_row[1], expected_prompt)
                 or candidate_timestamp != expected_row[3]
                 or not isinstance(sanitized_candidate, str)
                 or _exact_text_digest(sanitized_candidate.strip()) != expected_row[4])):
        # Do not advance on a second transcript read that differs from the
        # exact row snapshot whose text and authorization are being consumed.
        return False, False
    candidate_id_positions = [index for index, row in enumerate(user_rows)
                              if isinstance(row.get("source_id"), str)
                              and row["source_id"].lower() == candidate_id]
    candidate_positions = [index for index in candidate_id_positions
                           if user_rows[index].get("source_line") == candidate_line]
    if len(candidate_id_positions) != 1 or len(candidate_positions) != 1:
        return False, False

    frontier = value.get("prompt_event_frontier")
    has_receipts = "prompt_event_receipts" in value
    if frontier is None:
        if has_receipts:
            # An existing v3 marker without its observation history cannot be safely bootstrapped.
            return False, False
        frontier = {"source_id": None, "source_line": None, "prompt_id": None,
                    "source_timestamp": None}
    frontier_id = frontier.get("source_id") if isinstance(frontier, dict) else None
    frontier_line = frontier.get("source_line") if isinstance(frontier, dict) else None
    frontier_prompt = frontier.get("prompt_id") if isinstance(frontier, dict) else None
    frontier_timestamp = frontier.get("source_timestamp") if isinstance(frontier, dict) else None
    next_frontier = None
    if frontier_id is None:
        next_frontier = {"source_id": candidate_id, "source_line": candidate_line,
                         "prompt_id": candidate_prompt, "source_timestamp": candidate_timestamp_saved}
    else:
        frontier_id = frontier_id.lower()
        anchor_positions = [index for index, row in enumerate(user_rows)
                            if isinstance(row.get("source_id"), str)
                            and row["source_id"].lower() == frontier_id]
        exact_anchor_positions = [index for index in anchor_positions
                                  if user_rows[index].get("source_line") == frontier_line]
        anchor_prompt = (user_rows[anchor_positions[0]].get("prompt_id")
                         if len(anchor_positions) == 1 else None)
        anchor_prompt = anchor_prompt.lower() if isinstance(anchor_prompt, str) else None
        anchor_timestamp = (user_rows[anchor_positions[0]].get("source_timestamp")
                            if len(anchor_positions) == 1 else None)
        anchor_timestamp_utc = _utc_timestamp(anchor_timestamp)
        frontier_timestamp_utc = _utc_timestamp(frontier_timestamp)
        # A frontier saved without a prompt id (the reader did not know `promptId` before HK-DUAL) still names its row
        # by identity, line and timestamp; the row's id is then recorded.
        anchor_is_stable = (len(anchor_positions) == 1
                            and exact_anchor_positions == anchor_positions
                            and (frontier_prompt is None or anchor_prompt == frontier_prompt)
                            and (frontier_timestamp is None
                                 or anchor_timestamp_utc == frontier_timestamp_utc))
        if not anchor_is_stable:
            # A consumed same-line row may be replaced only by a later host-timestamped
            # row with a pending receipt whose session, path, and text match exactly.
            receipts = value.get("prompt_event_receipts")
            raw_seen = value.get("prompt_event_ids", [])
            old_receipt = receipts.get(frontier_prompt) if isinstance(receipts, dict) else None
            rows = value.get("prompt_event_rows", {})
            old_rows = [key for key, mapped in rows.items() if mapped == frontier_prompt]
            event_receipt = (fresh_receipt if isinstance(fresh_receipt, dict)
                             else receipts.get(fresh_prompt_id.lower())
                             if isinstance(receipts, dict) and _valid_prompt_id(fresh_prompt_id)
                             else None)
            receipt_text_matches = (
                isinstance(event_receipt, dict)
                and event_receipt.get("version") == 3
                and _valid_prompt_id(fresh_prompt_id)
                and event_receipt.get("prompt_id") == fresh_prompt_id.lower()
                and event_receipt.get("consumed") is False
                and event_receipt.get("eligible") is True
                and isinstance(expected_session_id, str)
                and event_receipt.get("session_id") == expected_session_id
                and event_receipt.get("transcript_digest") == _transcript_digest(transcript_path)
                and isinstance(sanitized_candidate, str)
                and event_receipt.get("prompt_digest") == _exact_text_digest(sanitized_candidate.strip())
            )
            if (anchor_positions or frontier_line != candidate_line or candidate_id == frontier_id
                    or not _valid_prompt_id(fresh_prompt_id)
                    or fresh_prompt_id.lower() != candidate_prompt
                    or (require_unseen_prompt_id
                        and fresh_prompt_id.lower() in {item.lower() for item in raw_seen
                                                        if isinstance(item, str)})
                    or _utc_timestamp(frontier_timestamp) is None
                    or candidate_timestamp_utc is None
                    or candidate_timestamp_utc <= frontier_timestamp_utc
                    or not receipt_text_matches
                    or not isinstance(old_receipt, dict)
                    or old_receipt.get("consumed") is not True
                    or old_receipt.get("source_id") != frontier_id
                    or old_rows != [frontier_id]):
                # A moved, duplicated, rewritten, or missing pending anchor cannot prove extension.
                return False, False
            next_frontier = {"source_id": candidate_id, "source_line": candidate_line,
                             "prompt_id": candidate_prompt, "source_timestamp": candidate_timestamp_saved}
        else:
            anchor_position = anchor_positions[0]
            candidate_position = candidate_positions[0]
            if candidate_position == anchor_position:
                if candidate_prompt != frontier_prompt:
                    if frontier_prompt is not None:
                        return False, False
                    next_frontier = {"source_id": candidate_id, "source_line": candidate_line,
                                     "prompt_id": candidate_prompt,
                                     "source_timestamp": candidate_timestamp_saved}
            elif candidate_position > anchor_position:
                next_frontier = {"source_id": candidate_id, "source_line": candidate_line,
                                 "prompt_id": candidate_prompt,
                                 "source_timestamp": candidate_timestamp_saved}
            else:
                return False, False

    changed = next_frontier is not None
    if changed:
        value["prompt_event_frontier"] = next_frontier
    receipts = value.get("prompt_event_receipts")
    if isinstance(receipts, dict) and candidate_prompt in receipts:
        # This pointer is compatibility state only; actual authorization still checks
        # the incoming event, current row, and the monotonic frontier independently.
        if value.get("prompt_event") != receipts[candidate_prompt]:
            value["prompt_event"] = receipts[candidate_prompt]
            changed = True
    return True, changed


def record_prompt_event(data: dict) -> bool:
    """Record an idempotent receipt by host prompt UUID for later explicit row binding."""
    transcript_path = data.get("transcript_path")
    session_id = data.get("session_id")
    prompt_id = data.get("prompt_id")
    if (not isinstance(transcript_path, str) or not transcript_path.strip()
            or not isinstance(session_id, str) or not session_id.strip()
            or not _valid_prompt_id(prompt_id)):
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
        "version": 3,
        "prompt_id": prompt_id.lower(),
        "session_id": session_id,
        "transcript_digest": _transcript_digest(transcript_path),
        "prompt_digest": prompt_digest,
        "eligible": eligible,
        "consumed": False,
        "source_id": None,
    }
    try:
        with agentio.file_lock(path, wait=PROMPT_LOCK_WAIT_SECONDS) as got:
            if not got:
                return False
            value = _read_marker(path)
            _initialize_consumed_frontier(value)
            history = _prompt_event_history(value)
            if history is None:
                return False
            normalized_id = prompt_id.lower()
            frontier_ok, frontier_changed = _observe_prompt_frontier(
                value, transcript_path,
                fresh_prompt_id=(normalized_id if data.get("hook_event_name") == "UserPromptSubmit"
                                 else None),
                fresh_receipt=(receipt if data.get("hook_event_name") == "UserPromptSubmit"
                               else None),
                expected_session_id=session_id,
                require_unseen_prompt_id=data.get("hook_event_name") == "UserPromptSubmit")
            seen, rows = history
            raw_receipts = value.get("prompt_event_receipts", {})
            if not isinstance(raw_receipts, dict) or len(raw_receipts) > MAX_SEEN_PROMPT_IDS:
                return False
            existing = raw_receipts.get(normalized_id)
            if normalized_id in seen:
                if isinstance(existing, dict) and existing.get("prompt_id") == normalized_id:
                    if any(existing.get(field) != receipt[field] for field in
                           ("version", "session_id", "transcript_digest", "prompt_digest", "eligible",
                            "prompt_id")):
                        return False
                    if type(existing.get("consumed")) is not bool:
                        return False
                # A duplicate or delayed delivery never overwrites the first receipt for this UUID.
                if frontier_changed:
                    agentio.atomic_write_text(path, json.dumps(value))
                return True
            if len(seen) >= MAX_SEEN_PROMPT_IDS:
                # Never evict an ID: forgetting one could make its replay look new.
                return False
            if len(raw_receipts) >= MAX_SEEN_PROMPT_IDS:
                return False
            seen.append(normalized_id)
            value.setdefault("prompt_event_frontier", {
                "source_id": None, "source_line": None, "prompt_id": None,
                "source_timestamp": None,
            })
            raw_receipts[normalized_id] = receipt
            value["prompt_event_ids"] = seen
            value["prompt_event_rows"] = rows
            value["prompt_event_receipts"] = raw_receipts
            # Prefer the receipt associated with the monotonic transcript frontier.
            # An out-of-order event must not move the compatibility pointer backward.
            frontier = value.get("prompt_event_frontier", {})
            frontier_id = frontier.get("prompt_id") if isinstance(frontier, dict) else None
            pointed = (raw_receipts.get(frontier_id.lower())
                       if _valid_prompt_id(frontier_id) else None)
            if not isinstance(pointed, dict):
                previous = value.get("prompt_event")
                previous_id = previous.get("prompt_id") if isinstance(previous, dict) else None
                pointed = (raw_receipts.get(previous_id.lower())
                           if _valid_prompt_id(previous_id) else None)
            if not isinstance(pointed, dict):
                pointed = next(iter(raw_receipts.values()), None)
            value["prompt_event"] = pointed if isinstance(pointed, dict) else receipt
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
                        session_id: str | None = None,
                        prompt_id: str | None = None) -> bool:
    """Atomically consume the latest genuine GO row; failures must deny plan exit."""
    if path is None or not transcript_path or not expected_hit:
        return False
    try:
        with agentio.file_lock(path, wait=0.5) as got:
            if not got:
                return False
            value = _read_marker(path)
            _initialize_consumed_frontier(value)
            if _prompt_event_history(value) is None:
                return False
            after = value.get("timestamp")
            if after is not None and (not isinstance(after, str) or not after):
                return False
            snapshot = _latest_genuine_go_snapshot(transcript_path, after)
            current_hit = snapshot["hit"] if snapshot else None
            if current_hit != expected_hit:
                return False
            if expected_text is not None and snapshot["text"] != expected_text:
                return False
            frontier_ok, frontier_changed = _observe_prompt_frontier(
                value, transcript_path,
                (snapshot["source_id"], snapshot["hit"][2], snapshot.get("prompt_id"),
                 snapshot["source_timestamp"], _exact_text_digest(snapshot["text"])),
                fresh_prompt_id=prompt_id,
                fresh_receipt=(value.get("prompt_event_receipts", {}).get(prompt_id.lower())
                               if _valid_prompt_id(prompt_id) else None),
                expected_session_id=session_id)
            if not frontier_ok:
                if frontier_changed:
                    agentio.atomic_write_text(path, json.dumps(value))
                return False
            receipt = _prompt_receipt_matches(value, {"session_id": session_id, "prompt_id": prompt_id},
                                              transcript_path, snapshot["text"], snapshot["source_id"],
                                              snapshot.get("prompt_id"))
            if receipt is None:
                if frontier_changed:
                    agentio.atomic_write_text(path, json.dumps(value))
                return False
            source_id, timestamp, _ = current_hit
            source_ids = snapshot["source_ids"]
            if not source_ids or source_ids[0] != source_id:
                return False
            next_ids = _next_consumed_ids(value, source_ids, snapshot["known_source_ids"],
                                          snapshot["text"], fresh_operator_event=True)
            if next_ids is None:
                return False
            if not _bind_prompt_receipt(value, receipt, snapshot["source_id"]):
                return False
            receipt["consumed"] = True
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
            _initialize_consumed_frontier(value)
            if _prompt_event_history(value) is None:
                return False
            frontier_ok, frontier_changed = _observe_prompt_frontier(
                value, transcript_path,
                (snapshot["source_id"], snapshot["source_line"], snapshot.get("prompt_id"),
                 snapshot["source_timestamp"], _exact_text_digest(snapshot["text"])),
                fresh_prompt_id=data.get("prompt_id"),
                fresh_receipt=(value.get("prompt_event_receipts", {}).get(data["prompt_id"].lower())
                               if _valid_prompt_id(data.get("prompt_id")) else None),
                expected_session_id=data.get("session_id"))
            if not frontier_ok:
                if frontier_changed:
                    agentio.atomic_write_text(path, json.dumps(value))
                return False
            receipt = _prompt_receipt_matches(value, data, transcript_path, current_text,
                                              snapshot["source_id"], snapshot.get("prompt_id"))
            if receipt is None:
                if frontier_changed:
                    agentio.atomic_write_text(path, json.dumps(value))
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
            if not _bind_prompt_receipt(value, receipt, snapshot["source_id"]):
                return False
            receipt["consumed"] = True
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
        "source_id": snapshot["source_id"],
        "source_timestamp": timestamp,
        "prompt_id": snapshot.get("prompt_id"),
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


def _log_prompt_record_failure(data: dict, error: str) -> None:
    """Best-effort, value-free line about a prompt whose receipt could not be written.

    Only validated identifiers and a fixed error code or exception class name are kept;
    raw exception messages may carry paths or input text and are never written."""
    try:
        session_id = data.get("session_id")
        if not (isinstance(session_id, str) and re.fullmatch(r"[0-9A-Za-z-]{1,64}", session_id)):
            session_id = None
        prompt_id = data.get("prompt_id")
        prompt_id = prompt_id.lower() if _valid_prompt_id(prompt_id) else None
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", error):
            error = "unknown"
        line = json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                           "session_id": session_id, "prompt_id": prompt_id, "error": error})
        with open(state_dir() / "prompt_record_failures.log", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:  # noqa: BLE001 - logging must never block the prompt
        pass


def deny(reason: str, event_name: str | None = None) -> None:
    if event_name == "PreToolUse":
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}, ensure_ascii=False))
        sys.exit(0)
    if event_name == "UserPromptSubmit":
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
        sys.exit(0)
    # Exit code 2 blocks either event when the input does not identify which event fired.
    print(reason, file=sys.stderr)
    sys.exit(2)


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

    event_name = data.get("hook_event_name")
    if event_name not in {"UserPromptSubmit", "PreToolUse"}:
        deny("The plan-approval hook input has no recognized event context.")
        return

    if event_name == "UserPromptSubmit":
        if not _valid_user_prompt_event(data):
            deny("The UserPromptSubmit event is missing required event context; the prompt is blocked.", event_name)
            return
        if os.environ.get("CLAUDE_PLAN_APPROVAL_GATE", "").lower() == "off":
            allow()
        error = "record_returned_false"
        for attempt in range(PROMPT_RECORD_ATTEMPTS):
            try:
                if record_prompt_event(data):
                    return
            except Exception as exc:  # noqa: BLE001 - logged below, never blocks the operator
                error = type(exc).__name__
            if attempt + 1 < PROMPT_RECORD_ATTEMPTS:
                time.sleep(PROMPT_RECORD_RETRY_SECONDS)
        # Fail open for the prompt itself: an unrecorded prompt has no receipt, so it can never
        # authorize a plan exit (that path still fails closed), but the operator's message is not lost.
        _log_prompt_record_failure(data, error)
        allow()
        return

    if not _valid_pretool_event(data):
        deny("The PreToolUse event is missing required event context; the tool call is denied.", event_name)
        return

    if os.environ.get("CLAUDE_PLAN_APPROVAL_GATE", "").lower() == "off":
        allow()

    if data["tool_name"] != "ExitPlanMode":  # this hook is registered only for ExitPlanMode
        allow()
        return

    if data.get("permission_mode") != "bypassPermissions":
        allow()
        return

    transcript_path = data.get("transcript_path")
    if not transcript_path:
        deny("The current operator transcript is unavailable; plan exit is denied.", event_name)
        return
    session_id = data.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        deny("The current operator session identity is unavailable; plan exit is denied.", event_name)
        return

    try:
        if agentio.operator_forbids_edit(data):
            deny("The latest genuine operator message prohibits edits; the plan cannot proceed to implementation.",
                 event_name)
            return

        mpath = marker_path(transcript_path)
        direct_id, _, _, direct_text = agentio.operator_edit_authorization(data)
        if direct_id:
            if consume_operator_message(mpath, direct_id, data, expected_text=direct_text):
                allow()
                return
            deny("This direct operator authorization was already consumed or was superseded by a newer message.",
                 event_name)
            return

        after = None
        if mpath is not None:
            try:
                marker_value = _read_marker(mpath)
                after = marker_value.get("timestamp")
            except (OSError, ValueError):
                deny("The saved plan approval state could not be read; plan exit is denied.", event_name)
                return

        go_snapshot = _latest_genuine_go_snapshot(transcript_path, after)
        if go_snapshot is None:
            deny(REASON, event_name)
            return

        if consume_operator_go(mpath, transcript_path, go_snapshot["hit"],
                               expected_text=go_snapshot["text"], session_id=session_id,
                               prompt_id=data["prompt_id"]):
            allow()
            return
        deny("The operator GO could not be consumed safely; plan exit is denied.", event_name)
    except Exception:
        deny("The operator authorization could not be verified; plan exit is denied.", event_name)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        deny("The operator authorization could not be verified; plan exit is denied.")
