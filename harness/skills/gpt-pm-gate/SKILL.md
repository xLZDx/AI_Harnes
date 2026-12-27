---
name: gpt-pm-gate
description: Send each task commit to GPT-PM through PM Bridge, then obtain a distinct full-sprint approval before merging into main or master.
---

# gpt-pm-gate

Review code and contracts only. Never send documents, generated reports or logs as review material. In the separate ChatGPT review session, ask ChatGPT to inspect the actual local code and diff through its read-only Personal DC when the operator authorizes it. Claude, Codex and their subagents use ordinary workspace access.

## Every commit of every sprint task

1. After committing, send one request for the exact SHA and task. Include the project, sprint, task, acceptance criteria and the commit's code diff. Inspect merge commits against the sprint parent. Include relevant evidence already available. If a commit has no code changes, send the SHA and say so without attaching its documents.
2. Include the literal line `HARNESS_REVIEW_SCOPE: COMMIT <task-id>` and ask for a `HEAD: <commit-sha>` line and a bare `VERDICT: APPROVE` or `VERDICT: REVISE` line. Use a unique request for each commit and wait for the correlated reply.
3. Record the actual verdict with `python .harness-tools/ledger.py review-commit <task-id> --head <commit-sha> --request-id <request-id>`. A REVISE records that the commit was reviewed, and its findings still need resolution. Review each fix commit separately and retain the original findings and their disposition in the sprint packet. The latest commit of each task must be approved before recording full-sprint approval.

## Separate full-sprint review before merge

1. After the task commit reviews, functional regression and internal review are complete, resolve the exact `main` or `master` target and outgoing head. Prepare the full sprint code diff against that base, all task criteria, commit verdicts, dispositions, test results and internal-review evidence.
2. Fetch the target and run `python .harness-tools/ledger.py delivery-scope --target <main-or-master>`. Send a different request with `HARNESS_REVIEW_SCOPE: SPRINT <sprint-id>`, the printed `HARNESS_DELIVERY_BASE: <target> <base-sha> <remote-fingerprint>` line exactly once and unchanged, the lines `BASE: <base-sha>` and `TARGET: <base-sha>` with the sha from that printed line (the push gate requires both), and `HEAD: <outgoing-sha>`. Ask for one complete sweep across the integrated behavior and all tasks, including boundary interactions, concurrency and regressions. Verify findings against source and fix confirmed blockers or major defects. Review every new fix commit, then resume the sprint review on the new head with the complete diff and fix evidence.
3. Record the distinct correlated `VERDICT: APPROVE` with `python .harness-tools/ledger.py approve --target <main-or-master> --sprint <sprint-id> --head <outgoing-sha> --request-id <sprint-request-id>`. `--target` is required whenever `origin/main` or `origin/master` exists. The ledger checks that each task commit is in the outgoing history, that every non-blocked task still has a passing verify, that every outgoing code commit is recorded by a task of this sprint (a merge counts only for conflicted or hand-changed code), that origin still advertises the reviewed base, and revalidates the commit verdicts and sprint reply before delivery.
4. To replace an older recorded candidate that is outside the release history with a commit already on the protected base, send a separate request with `HARNESS_REVIEW_SCOPE: SUPERSEDE <task-id> <full-old-sha> <full-replacement-sha>`, the same `HARNESS_DELIVERY_BASE:` line and the outgoing HEAD. Ask for the `HEAD:` line, a bare `VERDICT: APPROVE`, and exactly one reply line `SUPERSEDE: <full-old-sha> → <full-replacement-sha>`. Then run `ledger.py record-supersession` as described in `/ship`.
5. Follow `/ship` for the normal push, one sprint PR and exact-head merge into `main` or `master`. Keep the reviewed commit history intact. Direct delivery to either protected branch refuses unaccounted active sprint work, even when another active sprint is present in the outgoing history. Recheck the base and head immediately before merging. A changed head needs its own commit review and new sprint approval. A changed base requires a refreshed sprint review of the actual integration.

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
Send documents, collapse multiple commit reviews into one request, reuse a commit reply as a sprint approval, resend a pending job, or push before the separate sprint approval is recorded.
