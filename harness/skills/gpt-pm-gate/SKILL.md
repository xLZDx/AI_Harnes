---
name: gpt-pm-gate
description: Obtain one GPT-PM review of the whole sprint diff through PM Bridge, at the exact outgoing head, before merging into main or master.
---

# gpt-pm-gate

Review code and contracts only. Never send documents, generated reports or logs as review material. In the separate ChatGPT review session, ask ChatGPT to inspect the actual local code and diff through its read-only Personal DC when the operator authorizes it. Claude, Codex and their subagents use ordinary workspace access.

## One review per sprint (operator 2026-12-29)

GPT-PM reviews code once per sprint: the full sprint diff at the exact outgoing head, round after round until APPROVE. A task commit is covered by the internal reviewers' consensus (`ledger.py review`) and gets no GPT-PM review of its own.

## Separate full-sprint review before merge

1. After functional regression and internal review are complete, resolve the exact `main` or `master` target and outgoing head. Prepare the full sprint code diff against that base, all task criteria, dispositions of findings, test results and internal-review evidence.
2. Fetch the target and run `python .harness-tools/ledger.py delivery-scope --target <main-or-master>`. Send a different request with `HARNESS_REVIEW_SCOPE: SPRINT <sprint-id>`, the printed `HARNESS_DELIVERY_BASE: <target> <base-sha> <remote-fingerprint>` line exactly once and unchanged, the lines `BASE: <base-sha>` and `TARGET: <base-sha>` with the sha from that printed line (the push gate requires both), and `HEAD: <outgoing-sha>`. Ask for one complete sweep across the integrated behavior and all tasks, including boundary interactions, concurrency and regressions. Verify findings against source and fix confirmed blockers or major defects. Commit the fixes, then resume the sprint review on the new head with the complete diff and fix evidence.
   Ask the reply to repeat the line `HEAD: <outgoing-sha>` (a reply that does not name the HEAD is not recorded), to write an empty severity line as `BLOCKER: none` with nothing after it, and to end with one line of its own, without decoration: `VERDICT: APPROVE`, `VERDICT: PARTIAL_APPROVE` (part accepted, the named findings remain), `VERDICT: REVISE` or `VERDICT: BLOCKED` (a blocker defect, or the review could not be done). Only APPROVE opens delivery; after any other verdict fix, commit and ask again.
3. Record the distinct correlated `VERDICT: APPROVE` with `python .harness-tools/ledger.py approve --target <main-or-master> --sprint <sprint-id> --head <outgoing-sha> --request-id <sprint-request-id>`. `--target` is required whenever `origin/main` or `origin/master` exists. The ledger checks that each task commit is in the outgoing history, that every non-blocked task still has a passing verify, that every outgoing code commit is recorded by a task of this sprint (a merge counts only for conflicted or hand-changed code), that origin still advertises the reviewed base, and revalidates the sprint reply before delivery.
4. To replace an older recorded candidate that is outside the release history with a commit already on the protected base, send a separate request with `HARNESS_REVIEW_SCOPE: SUPERSEDE <task-id> <full-old-sha> <full-replacement-sha>`, the same `HARNESS_DELIVERY_BASE:` line and the outgoing HEAD. Ask for the `HEAD:` line, a bare `VERDICT: APPROVE`, and exactly one reply line `SUPERSEDE: <full-old-sha> → <full-replacement-sha>`. Then run `ledger.py record-supersession` as described in `/ship`.
5. Follow `/ship` for the normal push, one sprint PR and exact-head merge into `main` or `master`. Keep the reviewed commit history intact. Direct delivery to either protected branch refuses unaccounted active sprint work, even when another active sprint is present in the outgoing history. Recheck the base and head immediately before merging. A changed head needs a new full-sprint approval. A changed base requires a refreshed sprint review of the actual integration.

## PM Bridge tool notes
- `gpt_send(text, transport?, open_tab?, project?)` then `gpt_await_reply(transport?, timeout_s?, poll_ms?)`. Omit `transport` to use the default automatic one. `"clipboard"` only copies the text and sends nothing; do not choose it yourself.
- `gpt_ingest_reply(text)` logs a reply the operator pasted into the chat.
- Sessions: `pm_bridge_session_start()` holds one browser open across several sends; `gpt_session_peek(project?)` checks a reply later without blocking; always call `pm_bridge_session_end()` when the block is done, or other browser users queue and time out. Only one shared session at a time.
- `pm_bridge_status(limit?)` shows recent message history. Use it, or peek, before re-sending after a cancelled or slow await.
- A reply read via await or peek returns whatever the last message is; fact-check content instead of trusting freshness.
- Use the registered project conversation, not UI titles as identity. Never test in a live project chat.
- If the tools are missing, the MCP server was registered after the session started; tell the operator to restart.
- Ask for a devil's-advocate stance: look for reasons the change is wrong; if none is real, say so plainly.

## When PM Bridge does not answer
1. `pm_bridge_health`. DAEMON_DOWN or "No compatible PM Bridge orchestrator": call `pm_bridge_mode_on` yourself (any session may) and send again once.
2. Still no answer: keep the commit local and return to the missing review when `pm_bridge_health` says OK. A missing reply is not a verdict.
3. A fail-open receipt (`ok=false`) does not count. The pre-push hook uses the recorded delivery approval for the outgoing head.

## Rules
- A GPT objection is a finding to verify, not a prohibition. A verified safety or legal constraint is reported to the operator.
- Never hand-edit the ledger approval; never claim approval without a bare APPROVE reply for the current HEAD.
- Do not run reviews under a model outside the allowed list.

## Required output
Scope, task or sprint ID, verdict, HEAD SHA, request and reply IDs, findings and their disposition, and any unverified behavior.

## Do not
Send documents, send task commits for separate review, resend a pending job, or push before the separate sprint approval is recorded.
