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
4. **Ledger registration (after the tests are green):** first commit the tests and every fix, naming every task the tests cover in the last line (`Tasks: <id>, <id>`), so the run counts for each of them (no GPT-PM review
   per commit); the green run that counts is the one on the committed head.
   Where the repository has `harness-runner.json`, the test agent runs `python .harness-tools/ledger.py run-tests <task> --by <role> -- <files>` while its run is open; then record verify.
   Record: `python .harness-tools/ledger.py verify <id> --result pass|fail --by <comma-separated roles> [--e2e-na] --evidence "<command and summary>"` (a pass requires a confirmed finished run of each listed role bound to the exact tested product diff or after the task commit; journey tasks require `e2e-runner` in `--by`).
   Anything not run is `NOT_RUN` with the reason.
5. Testers run named test files only. Prohibited: full test suites (`npm test`, bare `vitest`, `jest` or `pytest`), lint, typecheck, `verify` scripts, mutation runs and CI.
