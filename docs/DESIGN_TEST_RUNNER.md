# Design: test evidence from a runner command (proposal 4 of the harness review)

Status: accepted for sprint HK-RUNNER (operator 2026-12-30: "do all of 3-7"). Written 2026-12-30.

## Problem

`ledger.py verify --result pass` takes its evidence as free text. The ledger knows that a tester agent ran, not what
it ran or what came out. Old failing cases are sorted out again by an agent in every sprint.

## The command

`ledger.py run-tests <task-id> --by <test role> [--cmd "<prefix>"] -- <test file> [<test file> ...]`

- Runs each named file once, itself, as `<prefix> <file>`; the default prefix for `.py` is the running Python.
  Other extensions need `--cmd`. No file named means refusal: it never runs a whole suite.
- Refuses a dirty tracked tree, so the run belongs to one commit.
- Appends to the task a record: head, tree id, role, time, and per file the command, exit code, duration, sha256 of
  the file and of the output, and the names of failed and skipped cases (lines `FAIL <name>` and `SKIPPED <name>`).
- Exit status 0 only when every file passed or failed only in expected cases.

## Expected failures

A tracked file `harness-runner.json` at the repository root:

    {"expected_failures": {"tests/test_install_claude.py": ["t_partial_stale_freeze_cleanup_can_retry_without_home_mutation"]}}

It is read from the commit under test, never from the working tree, so only a committed (and therefore reviewed)
change can add a case. A file that exits non-zero is accepted only when it printed at least one `FAIL` line and every
failed case is listed; a crash with no `FAIL` line is a failure.

## Effect on verify

A repository opts in by having `harness-runner.json` in the commit under test. Then `verify <task> --result pass`
also needs a passing run record for the task's last product commit, made by a role named in `--by` while that agent's
recorded run was open (between its start and stop). A repository without the file works as before.

## Not covered

A tester can name too few files; the record shows which files ran, and reviewers judge that. A runner record is a
ledger entry, with the limits named in DESIGN_EVIDENCE_PROTECTION.md. Sprint regression records stay as they are.

## Changes after the architect review of 2026-12-30 (all adopted; where they differ, they replace the text above)

1. No free command. `.py` files run as `[python, -I, file]`. Another extension runs only with an argv list from
   `harness-runner.json` (`"runners": {".dart": ["flutter", "test"]}`), and verify checks the recorded command.
2. `HV2_CASE`, `HV2_LIMIT` and `PYTHON*` variables are removed from the child environment.
3. A file passes with exit 0, no `FAIL` line, and at least one `PASS` line or `OK:` summary, and no `NOT_RUN` or
   `SINGLE CASE` line. A failing file is accepted only with exit 1, a final `FAILED:` summary whose count equals the
   number of parsed failed names, no `NOT_RUN`, and every name listed as expected. `FAIL name`, `FAIL name:` and
   `FAIL: name` all give the name; `SKIP x:` counts as skipped.
4. `--timeout` (default 600 s per file) ends the whole process tree; a timeout or crash is recorded as a failure.
5. Each file is tracked, inside the repository and does not start with `-`. The tree must be clean, with no
   non-ignored untracked file, before and after the run, and HEAD unchanged.
6. The files run without the ledger lock; the lock is taken only to append the record.
7. At verify the latest result of every file over all records for the same product code counts: one failing file
   blocks, a later narrower run does not hide it. A record head counts when it descends from the task's last commit
   and every commit after it is documentation or tests only, or a recorded commit of the same sprint.
8. A repository is opted in when `harness-runner.json` exists at the sprint baseline or at the tested head.
9. The rules gate treats `ledger.py run-tests` like a direct run of named test files: test roles only.

## Changes after testing and review of `5c09027` (they replace the text above where they differ)

- A failing "started" record is written before the first file and replaced by the results, so an interrupted run blocks.
- Python files run as `[python, -E, -s, -B, -X, utf8, file]`: `-I` would drop the test file's folder from the path.
- A file whose content differs from the committed blob is refused, also when git was told to ignore the change.
- A failing file that documentation- or tests-only commits removed does not block; a qualified passing record is still needed.
- A failed case is matched by its whole name, up to two spaces or `: `.
- The process tree of every file is ended after it, `--timeout` is at most 3600 s, and sprint-regression applies the
  same latest-result check as verify.

## Changes after the external review of `28fbd09` (changes requested; they replace the text above where they differ)

- `expected_failures` and `runners` come from the sprint baseline commit when the file exists there; only a baseline
  without the file falls back to the tested commit. A case therefore becomes expected only through a merged change.
- Only test files run (`test_*`, `*_test`, or under `tests/` or `test/`); no tracked file may carry assume-unchanged
  or skip-worktree, so a sparse checkout cannot use `run-tests`.
- The qualifying record comes from `functional-test-reviewer` or `tdd-guide`; a pass clears an earlier failure only
  inside a recorded agent run; failures count from every record; removed files are judged against the current HEAD.
- Sprint regression in an opted-in repository needs a passing record inside one of its accepted runs.
- On Windows a file is recorded as failed when its job object cannot be set up. A short window between process start
  and assignment remains: a child started in it can escape the clean-up.

## Changes after the external review of `dd3b868` (changes requested; they replace the text above where they differ)

- There are no configurable commands. A `runners` key in `harness-runner.json` is refused. `.py` runs with the current
  Python, `.dart` with `flutter test <file>`; every other extension is refused.
- A test file is `test_*.py`, `*_test.py` or `*_test.dart` by its name; being under `tests/` is not enough.
- An unreadable sprint baseline refuses the run, the verify and the regression.
- The record used by verify lies inside a run that the verify itself accepts.

## Changes for backlog B203 and B204 (they replace the text above where they differ)

- A pass clears an earlier failure only from a record that could qualify as evidence: every file in it passed, each
  is a test file by name with the built-in command, the role is `functional-test-reviewer` or `tdd-guide`, and it lies
  inside an agent run bound to this product code by the same snapshot check that `verify` applies.
- A recorded file that is not a test file by name counts as failed.
- A failing run turns a recorded verify pass into a fail, for its task and for every task of the sprint whose product
  code it ran on; the sprint regression and an approval of that sprint are dropped. An interrupted run made after a
  verify leaves that task unverified for regression, approval and push until the verify is recorded again.
- The rules gate also treats `run-tests` as a test run when the word before it is held in a variable or a command
  substitution, or the command itself is a variable. Not recognised: `run-tests` or the whole command held in a
  variable, `eval`, and a script that calls `ledger.py`.
