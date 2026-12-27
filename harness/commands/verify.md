---
description: Verify the current task with independent tests written from its acceptance criteria.
argument-hint: [task id]
---
Follow skill `harness-flow`, step /verify.

1. Take the task's acceptance criteria and run instructions from the ledger. Do not give the
   tester the diff.
2. **Sprint-end test execution:** only when the sprint's stories are coded, before the push (CORE.md development rule 2),
   `functional-test-reviewer` (or `tdd-guide` for logic and calculations) writes and runs each task's tests. If the task
   has a user journey, `e2e-runner` adds one scenario per criterion and runs them. You never run tests yourself.
3. A failing test that is a product bug goes back to `implementation-engineer`; a wrong test
   goes back to the tester. Fix, then run the regression again, round after round until green, before the push.
4. **Ledger registration (after the tests are green):**
   Record: `python .harness-tools/ledger.py verify <id> --result pass|fail --by <comma-separated roles> [--e2e-na] --evidence "<command and summary>"` (a pass requires a confirmed finished run of each listed role bound to the exact tested product diff or after the task commit; journey tasks require `e2e-runner` in `--by`).
   Anything not run is `NOT_RUN` with the reason.
5. Prohibited: auto-generated Python test suites, `vitest`, `npm test`, `pytest`, `lint`, `typecheck`, `build`, `verify` scripts, mutation runs, and CI.
