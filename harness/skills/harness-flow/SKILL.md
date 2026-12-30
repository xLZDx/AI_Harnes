---
name: harness-flow
description: The one development flow of this harness - sprint and tasks, /plan, /next, /verify, /ship, /close, with evidence rules and a status line after every action. Use when planning a sprint, picking up the next task, verifying, shipping, closing, or when asked for status or "continue".
---

# harness-flow

Two planning levels only: a sprint and the tasks inside it. Epics exist only as labels that group tasks; they are never a unit of work. One task at a time, in ledger order. State lives in `.harness/ledger.json`, changed only through `python .harness-tools/ledger.py`.

## /plan
1. Read the project manifest and existing documents; do not rewrite settled ones.
2. Write the sprint and its ordered tasks, each with acceptance criteria, into the ledger with `python .harness-tools/ledger.py`.
3. Show the plan to the operator once. After that, work without asking again; resolve ordinary technical questions yourself and put non-blocking items in the backlog.

## /next
1. Pick the next pending task from the ledger. Show a 3-7 step plan for it.
2. Implement with `implementation-engineer`: the whole task, no tests, no documentation.
3. No tests at this step: tests are written and run only when the sprint's stories are coded, before the push (CORE.md development rule 2).
4. Commit the implementation. The message is at most two sentences plus a last line `Task: <ID>`. Commit before any push.
5. Do not send the task commit to GPT-PM: GPT-PM reviews once per sprint, at `/ship` (`gpt-pm-gate`).

## /verify
The ledger requires a recorded, independently confirmed start and finish for the tester in the same
repository, bound to the exact tested tree (pre-commit) or after the relevant product-code commit.
Claude Code, Codex and Antigravity record these events through their hooks. In Antigravity spawn the
tester or reviewer with its agent type in `TypeName`; a role written only in `Role` is not evidence.
Cline has no such hooks, so run testers and reviewers in one of the other three clients.
Where the repository has `harness-runner.json`, the test agent runs `python .harness-tools/ledger.py run-tests <task> --by <role> -- <files>` while its run is open; then record verify.

1. `functional-test-reviewer` writes and runs tests from the task's acceptance criteria and run instructions, not from the diff. Expected values come only from spec examples or an independent formula.
2. `e2e-runner` adds one scenario per acceptance criterion when the task has a user journey.
3. `/verify` runs only when the sprint's stories are coded, before the push: all tests of the sprint's tasks, then the regression after every fix, round after round until green, before the overall sprint GPT-PM approval.
4. Testers run named test files only. Never run full test suites (`npm test`, bare `vitest`, `jest` or `pytest`), lint, typecheck, `verify` scripts, mutation runs and CI. Never weaken a test to get green; fix the code.
5. A bug found by a test gets a regression test and a fix, then the affected tests run again until green.

## /ship
1. Run `python .harness-tools/route.py --task <id>` to choose reviewers (0-4 by risk). Launch them as real agents with the diff file, the changed-file list and the acceptance criteria. Apply `agent-consensus`.
2. Fix every accepted BLOCKER/MAJOR in one batch and record `python .harness-tools/ledger.py review <id> --result accepted --findings <n> --by <reviewer roles>`. Use the same client handoff as verification if the current client does not record agent completion.
3. Steps 1-2 run once per sprint, at the final task, for every task of the sprint (one reviewer round over all task diffs, one `review` record per task); intermediate tasks go to `/next` without a push. Task commits get no GPT-PM review of their own.
4. After all sprint tasks finish, run the full sprint regression (`functional-test-reviewer`, plus `e2e-runner` for journey sprints) and record `python .harness-tools/ledger.py sprint-regression <sprint-id> --by <roles> --covered-tasks <task-ids> --evidence "<summary>"`, then run the separate full-sprint review in `gpt-pm-gate` against the target `main` or `master`.
5. Only after that APPROVE (recorded via `ledger.py approve`), push the sprint branch and open or update its single PR. Merge only the approved head. Every new commit needs a new full-sprint approval.

## /close
1. `technical-writer` updates existing documents to match the code.
2. Add a retrospective entry to `core/LESSONS_LOG.md`: kind (FAILURE / SHORTCOMING / SUCCESS), facts, root cause, which layer caught it, the rule for next time.
3. Run `python .harness-tools/report.py` to build the report (see `html-report`).

## Evidence rule
- Never say done, fixed or passes without a command run in this same run and its output.
- Record exact command, git head and result; keep implemented, reviewed, runtime-proven and `NOT_RUN` separate.
- Anything not run is `NOT_RUN` with the reason. Attempted is not succeeded; skipped is not passed.
- Evidence must be able to fail: a broken behavior has to turn it red. Never infer absence from truncated output; a reviewer's claim is not your measurement.
- Before declaring a task closed, check every acceptance criterion against the real diff, the test output and git state.

## Status line after each action
`Task <ID> | state | evidence (command, head, result) | what remains | next step`

## Continuing
- Classify open items: DONE, DOABLE-NOW, or BLOCKED. BLOCKED only for: the operator must decide or act, something external is unavailable (name the verified symptom), or the item itself needs a forbidden action. Uncertainty, size or "needs review" is DOABLE-NOW.
- While any DOABLE-NOW item exists, do it; do not stop to hand over recommendations. A blocked part is recorded and independent parts continue.
- Irreversible actions (unrecoverable deletion, real money) are the only operator-only gates.

## Do not
Start the next task or sprint in parallel; add extra phases, approval tokens or state machines; let an implementer approve its own change; simulate agents in chat.
