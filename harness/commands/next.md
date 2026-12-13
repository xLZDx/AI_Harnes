---
description: Take the next pending task, show its short plan, implement it and commit.
argument-hint: [task id]
---
Follow skill `harness-flow`, step /next.

1. `python .harness-tools/ledger.py next` (or the id in "$ARGUMENTS") gives the task and its criteria.
   `python .harness-tools/ledger.py start <id>`.
2. Show a 3-7 step plan for this task only, then act on it without waiting.
3. Delegate the code to `implementation-engineer` (task, criteria, files to touch). For
   unfamiliar code run `code-explorer` first with one concrete question.
4. Pre-commit testing phase: run `functional-test-reviewer` (or `tdd-guide`) and `e2e-runner` (when the task has a user journey) to write and run tests from acceptance criteria (as many runs as needed until green; fix defects and re-run). Do not call `ledger.py verify` yet (the ledger requires a commit first).
5. Inspect the diff yourself. Commit implementation and tests: message at most two sentences, last line `Task: <id>`,
   plus a one-line entry in `core/LESSONS_LOG.md`.
6. Post-commit registration: record `ledger.py verify <id> --result pass --by <roles> --evidence "<summary>"` against the commit, then use the per-commit path in `gpt-pm-gate` for every resulting commit, including fixes. Report the commit SHA, review verdict, and next step.
