# Design: one event format and client adapters (proposal 6 of the harness review)

Status: stages 1 to 3 accepted on 2026-12-30 (sprint HK-EVENTS); stage 4 implemented in a narrow form (task
HK-CLOSE-3, tested by `tests/test_hk_close_events.py`; its sprint review is not yet accepted). The analysis below was written read-only, before the implementation.

## What is already common

`_agentio.py` normalizes tool names, shell and edit access, spawn types, transcript records and success detection.
`registry.json` is one hook list with per-client matchers; `run_hook.py` serves Claude Code and Codex. What differs:
command form (grouped checks for Claude, command strings for Codex), the Antigravity adapter (a command gate only,
unconfirmed subagent records), Cline (rules and skills only). Several modules still parse transcripts on their own:
`_turn.py`, `_report_common.py`, `session_supervisor_gate.py`, `question_policy.py`, `repeat_work_gate.py`,
`unverified_claim_gate.py`.

A real divergence, checked in the code: `_turn.py` reads only Codex `function_call`, while `_agentio.py` also reads
`custom_tool_call` and `local_shell_call`. Whether a Codex patch is recorded that way was not checked on a real log.
HK-EVENTS closed this difference: `_turn.py` now reads all three kinds through `_agentio`.

## Stages (each can ship alone; no safeguard is removed before its replacement is shown to decide the same)

| Stage | Content | Size | Recommendation |
|---|---|---|---|
| 1 | Recorded sample rows per client as fixtures; move the private parsers onto `_agentio` | medium | do |
| 2 | `normalize(payload)` in `_agentio`, used by the Antigravity adapter too | small | do, as far as the existing clients need |
| 3 | Model tiers in one file, used by the build and the model gate; a bad file never weakens the policy | small | do |
| 4 | A hook-written event log beside the transcript (union only) | small | done in the narrow form below |

## Stage 4: the event log

Replacing the transcript stays rejected: a gap in a log would be a silent pass, and an authorization log would be one
more file the agent can write. `event_log.py` (PostToolUse, Claude Code and Codex) instead adds a second source.

- One line per successful edit or shell call: time, tool name, kind, "changes something", "from a subagent". No command
  text, path or output. `<state>/event_log/<session hash>.jsonl`, bounded per session and in number of sessions.
- A reader may only take the union "transcript or log" to find more edits. A log that is missing, damaged, cut or
  forged then changes nothing or adds a refusal.
- The only reader is the Stop check of `plan_first_gate.py`. It scopes events by the time of the turn's human message;
  without that time it ignores the log.
- Left on the transcript: whether a plan was presented, the first-change position, authorization, command results and
  "which folders did the session work in" (`session_close_gate.py`, `closing_claim_gate.py`). These either grant a pass
  or are not a "did this turn edit" question.

## Not worth doing

A full replacement of transcript reading; a new single decision program (grouped checks already combine decisions
for Claude); adapters for Cline or parity work for Antigravity before those clients show a hook for it; any change to
the delivery gate under this proposal.

## Limits of the clients

Codex: no notification or tool-failure events in this harness. Antigravity: no edit, stop or prompt hook registered
and no child identity, so it cannot produce tester or reviewer evidence. Cline: no hooks. A common format does not
change these.
