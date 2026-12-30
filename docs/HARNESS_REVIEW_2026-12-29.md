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
| Tasks with tokens recorded in the ledger | 0 of 126 (the client logs hold them; the harness does not read them) |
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

Not measured: the cost in money (a token read from the cache costs a fraction of a new one, so the three token
numbers are not one sum); tokens of Codex and Antigravity; hook times after the Citrix driver was switched off; reviewer quality
on the seeded-defect set in `bench/` (NOT_RUN: paid model runs need the operator's consent).

## Installed state of each client, compared with a fresh build

| Client | Rules file | Hooks | Agents and skills |
|---|---|---|---|
| Claude Code | all sections, 15 lines differ | 44 of 47 equal; `rules_gate.py` is 12 commits behind | 45 agents for 21 in the source (16 are listed as dropped), 79 skills for 55 (7 dropped), a `.trash` folder |
| Codex | 21,438 bytes for 25,005; no "Test stand" section; 75 lines differ | 31 of 46 equal, 12 older (`rules_gate.py` 18 commits behind, some from November), 3 missing | the same 24 extra agents; files of the old completion watchdog |
| Antigravity | 20,739 bytes for 23,839; the sections "Operator development rules" and "Test stand" are missing | all five adapter files are older than the source | of 9 projects with `.agents` only Harness_v2 has rules and hooks, and they are old |
| Cline | 20,187 bytes for 23,754; no "Test stand" section | none (not supported) | 55 skills |

The commands `next` and `verify` of Claude and Codex equal the source of 2026-11-10; `ship` and the skill `gpt-pm-gate`
of Claude equal none of the last 60 source versions. Settings of Claude Code: the context is compacted only at
1,000,000 tokens; the permission mode is bypassPermissions; a hook of another project (`af_cli.py`) runs with plain
`python`, which starts in 1.1 s here (B170), at every shell command.

Projects below D:\Repo: 32 repositories, 19 with a ledger. The push gate is installed in 24; 7 repositories with a
remote have none. 7 project rule files say that a merge or push waits for the operator, 6 tell the agent to run whole
test suites, 2 name the abolished GO token; these were found by a search for key phrases, not by reading every file.

Limits of this comparison: it shows which files differ (build of the source at 54b180d, line ends normalised,
`__pycache__` and cache files left out), not which rules a client really loads and enforces at run time. The hook
registrations in the settings of Claude Code and Codex were compared too and equal the build, apart from hooks of
other tools. Why the clients drifted apart was not established. Of the 8 repositories without a push gate, one has
no remote.

## Facts that follow from the numbers

1. A test or a review counts only when a Claude Code or Codex agent with the right role ran. Antigravity and Cline
   cannot produce such evidence. In HK-GIT-LOAD 14 agent runs were bound to the wrong commit, because the session
   stood in another checkout.
2. The harness does not record token use; the size of the context (222 thousand tokens per call on average) is paid,
   in cache reads, at every call, and the reminders and lists above are part of it at every call.
3. GPT-PM answers are parsed from prose, and the pattern broke on a table row. In all its replies of this session it
   reported that it could not read the files of the repository, so it judged the attached diff and the author's words.
4. 10 checks run at every shell command and 11 at every end of a turn; several of them concern only a commit or a push.
5. About 23 test cases of the harness fail permanently and are sorted out again by an agent in every sprint.
6. ledger.py exists in 8 versions in 19 projects; the rules file is 246 bytes below the limit of Antigravity.

## Hypotheses, not proven

1. The four internal reviewers overlap. For it: in HK-GIT-LOAD three of four reported the same minor point and none a
   major one; 94 of 117 recorded reviews name 0 findings. Against it: zero findings can mean correct code. Only the
   seeded-defect set in `bench/` can decide, and it has no stored result.
2. Checks that never refuse are not needed. `go_gate` refused 0 of 7883 times, but the rule it guarded was relaxed by
   the operator, and zero refusals can also mean that the rule is kept. To decide: the time each check costs and
   whether it can be passed by.
3. Per-commit reviews by GPT-PM cost more than they find. 72 of 173 verdicts were REVISE, which speaks for the
   reviews; what the 72 were about (code defect, wording, missing evidence) is not classified.

## Not examined, and the most important gap

Whether an agent that implements a change can forge its evidence. Read in the code, not tried: the delivery approval
is checked again at the push against the PM Bridge message log, which is good; but the ledger, the agent registry and
that message log are plain files the agent can write, several gates have an off switch in the environment, and in
`rules_gate.py` and `go_gate.py` no rule was found that protects these files or the hook settings. There is no set of
adversarial tests (forged evidence, stale approval, wrong worktree, dirty tree, delivery without approval) apart from
single cases in test_s33_outgoing_ref and test_s49_stale_verify.

## Proposals, in the suggested order

No existing safeguard is removed before a comparison shows that its replacement is at least as good.

0. Bring the installed state in line with the source: reinstall for all four clients with backup and comparison,
   remove what the manifest lists as dropped, add a drift check that runs at every sprint close, remove the
   contradicting sentences from the project rule files, install the push gate where it is missing.

1. Less constant context: reminders once per session and again after a compaction; the rules file split into a short
   core and sections on demand; the skill list pruned by measured use.
2. Tokens and their cost recorded per task and role from the client logs, shown in the report.
3. Adversarial tests for the evidence chain, and protection of the ledger, the registry, the message log and the hook
   settings against writes by the working agent, enforced outside what that agent can write or switch off.
4. A runner command that executes named test files and writes command, exit code, the exact tree and hashes to the
   ledger. The run must stay independent of the implementer: started for the tester role or by the gate, never taken
   from the implementer's own report. A list of expected failures that only a reviewed commit can change.
5. Measure before changing the reviews: classify the 72 REVISE verdicts; run the seeded-defect set for each reviewer
   role and store the result. Independent of that: the external reviewer is called through an API with a JSON answer
   and receives the real commit. Only then decide how often it is asked and how many internal roles run. Candidates:
   per-commit review only for code, never an automatic pass for documents that hold rules, approval policy or
   acceptance criteria.
6. One event format and one decision program with a thin adapter per client; hooks keep their own event log instead
   of reading a transcript; models are mapped to tiers in a config. Git hooks can be passed by, so the delivery gate
   that checks the exact head stays where it is and is enforced independently.
7. One installed version for all projects, with a command that shows drift.

Proposals 3 to 7 change the operator's rules and wait for the operator's decision (backlog B182).
