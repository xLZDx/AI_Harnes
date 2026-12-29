# Harness review, 2026-12-29

Ordered by the operator: how the harness works, its performance, the quality of reviewers and testers, token use, and
what to improve so that it works with any agent (GPT, Claude, Google). Numbers were measured on the main machine on
this day. Token numbers cover Claude Code only.

## Measurements

| Subject | Value |
|---|---|
| Model calls, 7 days, all projects | 77,593, of them 45,491 by subagents |
| Tokens, 7 days | 16.6 billion read from cache, 606 million written, 88 million generated |
| Average context of one call | 222 thousand tokens |
| Tasks with tokens recorded in the ledger | 0 of 126 |
| Context of every session | skill list 46 k characters (79 skills), rules 24 k, agent list 16 k |
| Reminders added at each prompt | 1007 characters on average, 193 times in one session |
| Hook runs, 7 days | 108,988; 10 checks per shell command, 11 at each end of a turn |
| Checks that almost never refuse | go_gate 0 of 7883, worktree_policy 1 of 8648, repeat_work_gate 2 of 7634 |
| Blocks at the end of a turn | unverified_claim_gate 44 of 588, evidence_gate 38, session_close_gate 21 |
| functional-test-reviewer | 154 runs, median 654 s, 90 % below 2912 s, 39 hours in 7 days |
| e2e-runner | 51 runs, median 623 s, 16 hours in 7 days |
| Reviewers | median 60 to 90 s per run |
| GPT-PM commit verdicts | 173, of them 72 REVISE; median 4 reviews per task, at most 58 |
| Internal reviews with 0 findings recorded | 94 of 117 |
| Tests of the harness | 112 files, 2350 cases, about 23 of them fail permanently |
| ledger.py in the projects | 19 projects, 8 versions, 2 on the current one |
| Hooks that read the Claude transcript | 18 of 27 scripts |
| Rules file | 23,754 bytes; Antigravity cuts at 24,000 |

Clients: Claude Code 42 hook registrations, Codex 34, Antigravity one command gate and unconfirmed subagent records,
Cline rules and skills only.

Not measured: tokens of Codex and Antigravity; hook times after the Citrix driver was switched off; reviewer quality
on the seeded-defect set in `bench/` (NOT_RUN: paid model runs need the operator's consent).

## Findings

1. Evidence is tied to the client: a test or review counts only when a Claude Code or Codex agent with the right role
   ran. Other agents cannot produce evidence, and an agent spends minutes to run tests that a script runs in seconds.
2. GPT-PM is useful on code (it found both real defects of sprint HK-GIT-LOAD) but it never sees the repository, it is
   asked for every commit including documents, and its prose answer is parsed by patterns that broke on a table row.
3. Four internal reviewers overlap: in HK-GIT-LOAD three of four reported the same minor point and none found a major
   one. Their quality is not measured; `bench/` holds no stored result.
4. Token use is not recorded anywhere. Constant context and repeated reminders are paid at every call.
5. Many checks run at every command although they matter only for a commit or a push.
6. Documents grow with every commit (decision log 541 KB, lessons 260 KB, backlog 95 open rows of 189).

## Proposals, in the suggested order

1. Reminders once per session, split the rules file into a short core and sections on demand, prune the skill list.
2. Record tokens per task and role from the client logs and show them in the report.
3. A runner command that executes named test files and writes command, exit code, commit and hashes to the ledger as
   the test evidence, with a list of expected failures; the agent writes tests, the script runs them.
4. GPT-PM once per sprint and for risky tasks; documents-only commits pass by rule 8; the reviewer is called through
   an API with a JSON answer and receives the real commit; two internal reviewers by default, more by trigger; the
   seeded-defect set is run monthly and its result stored.
5. One event format and one decision program with a thin adapter per client; the checks for commit and push move to
   git hooks; hooks keep their own event log instead of reading a transcript; models are mapped to tiers in a config.
6. One installed version for all projects, with a command that shows drift.

Proposals 3 to 6 change the operator's rules and wait for the operator's decision (backlog B182).
