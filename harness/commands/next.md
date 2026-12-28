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
4. No tests at this step: tests are written and run only when the sprint's stories are coded, before the push (CORE.md development rule 2, `/verify`). Do not call `ledger.py verify` yet.
5. Inspect the diff yourself. Commit the implementation: message at most two sentences, last line `Task: <id>`,
   plus a one-line entry in `core/LESSONS_LOG.md`.
6. After the commit use the per-commit path in `gpt-pm-gate` for every resulting commit, including fixes; `ledger.py verify <id> --result pass --by <roles> --evidence "<summary>"` is recorded by `/verify` at sprint end. Report the commit SHA, review verdict, and next step.
