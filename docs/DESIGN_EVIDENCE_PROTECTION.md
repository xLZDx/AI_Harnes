# Design draft: protection of the evidence files (proposal 3 of the harness review)

Status: option 1 and the adversarial tests are accepted for sprint HK-EVIDENCE (operator 2026-12-30: "do all of
3-7", proposals of the harness review). Written 2026-12-30.

## What has to be protected

| File | Why it is evidence | Who writes it today |
|---|---|---|
| `.harness/ledger.json` | task states, verification, review, delivery approval | `ledger.py`, run by the working agent |
| agent run history under the hook state folder | proves a tester or reviewer really ran | lifecycle hooks |
| PM Bridge message log | proves the external verdict | the PM Bridge daemon |
| client hook settings | switch the checks on | installers, and anyone with file access |

The working agent runs as the same Windows user as all four writers, with a permission mode that asks nothing.
A rule inside a hook cannot stop a process that may edit the hook's own settings.

## Options

1. **Deny rules and a PreToolUse guard** for edits of these files by file and shell tools.
   Cheap. Stops mistakes and casual edits. A script started by the agent can still write the files, so it is a
   speed bump, not a boundary.
2. **Tamper evidence**: every ledger write appends a record with the hash of the previous one and a signature made
   with a key the agent cannot read. Forgery becomes visible at delivery. It needs a signer that runs under another
   account (a small local service), otherwise the key is readable.
3. **Separate Windows account for the writers**: the PM Bridge daemon and a ledger service own the files; the agent's
   account has read access only and asks the service for changes. A real boundary. Largest change, and the service
   must itself check what it is asked to record.

## Recommendation

Start with option 1 together with adversarial tests that try each known way around it, so the report states what is
and is not stopped. Decide on option 3 after those results; option 2 alone adds work without a boundary.

## Adversarial tests (independent of the option)

- hand-edited approval in the ledger is refused at push;
- a verification recorded with no agent run is refused;
- a forged run-history line is detected or the gap is listed;
- a message-log line written by another process is detected or the gap is listed;
- a push with the hook path changed or the hook disabled is detected or the gap is listed.

## Needs the operator

Option 3 creates a Windows account and a service: both are the operator's actions.

Option 3 exists as an operator script without a ledger service: what it does and does not protect is in
[SEPARATE_ACCOUNT.md](SEPARATE_ACCOUNT.md).

## Sprint HK-EVIDENCE: what option 1 is

A new PreToolUse hook `evidence_guard.py` for Claude Code and Codex.

Protected files (compared after expanding the user folder and environment variables, resolving `..` and links, and
ignoring letter case on Windows):

- `.harness/ledger.json` of any repository;
- the agent run history: `agents/` under the hook state folder;
- PM Bridge `state/messages.jsonl` and `config/projects.json`;
- client hook settings and installed hooks: `~/.claude/settings.json`, `~/.claude/settings.local.json`,
  `~/.claude/hooks/`, `~/.codex/hooks.json`, `~/.codex/hooks/`, `~/.harness-hooks/config.json`;
- a repository's `.git/hooks/` and `.harness-tools/`.

Behaviour:

1. A file tool (Edit, Write, MultiEdit, NotebookEdit, Codex patch) that targets a protected file is denied. The
   message names the file and the command that is allowed to change it.
2. A shell command that writes to, moves, deletes or redirects into a protected file is denied. Reading is allowed.
   Running `ledger.py`, the installers and the report builder is allowed: they are the intended writers.
3. `HARNESS_EVIDENCE_GUARD=off` in the client's environment switches it off. It is the operator's switch.
4. When the guard itself fails, the call is allowed and the failure is logged, as in the other rule gates.

Not stopped, and to be stated by the tests: a script the agent writes and runs; a shell form the parser does not
know; a change of the environment of a new session; a client without hooks (Cline extensions).

## Order of the other proposals

One sprint and one pull request each, in this order: HK-RUNNER (proposal 4, a command that runs named test files and
records the result), HK-MEASURE (proposal 5), HK-EVENTS (proposal 6), HK-VERSION (proposal 7). Each gets its design
section before its code. Paid calls to an external API (part of proposal 5) need the operator's separate consent.
Creating a Windows account (option 3 here) is the operator's action.

## Changes after the architect review of 2026-12-30 (all findings adopted; they extend the list above)

Protected in addition:

- a repository's `.claude/settings.json`, `.claude/settings.local.json`, `.codex/hooks.json`, and `.git/config`;
- `~/.codex/config.toml`;
- `gpt_review_gate/receipts.jsonl` under the hook state folder.

Locations are computed the way their readers compute them (`HARNESS_LEDGER`, `HARNESS_HOOK_STATE`,
`HARNESS_PM_BRIDGE_ROOT`, `HARNESS_HOOK_CONFIG`), and the active machine config file is protected.

Parsing rules:

- write targets of redirects (including `>|`) are taken from the raw segment before redirects are dropped;
- a patch passed to a shell (`apply_patch` heredoc) is matched before heredocs are stripped;
- changing or unsetting `core.hooksPath` is denied, also with `git -c`; reading it, and setting it to the main
  checkout's `.harness-tools/githooks`, is allowed;
- `git checkout`, `restore`, `reset`, `stash`, `merge` naming a protected path, removing or moving a parent folder
  of a protected file, and a wildcard that can match a protected file are writes;
- a write target that cannot be resolved (unknown variable) is denied when its tail matches a protected name;
- repositories under the system temporary folder are exempt, so tests can build fixtures; scratch worktrees are not.

Consequence for the operator: the `update-config` skill and a manual repair of hook settings are denied for the
agent too. There is no allowed command for these files; the deny message says that only the operator can change
them or switch the guard off.

Further gaps to be listed by the tests: MCP file tools and computer use are outside the matchers; hard links,
`\\localhost\C$` paths, `::$DATA` suffixes, and trailing dots or spaces may name a file the guard does not recognise.

## Gaps confirmed by the adversarial tests (HK-EVIDENCE)

Refused or detected: a hand-edited approval (invented request or moved to a newer commit) is refused at push; a
verification with no agent run is refused; a malformed or unconfirmed history line is refused; the guard denies
shell writes to the message log and the run history and commands that re-point or remove the push hook.

Not stopped:

- a well-formed run-history line copied from a real run with the role changed is accepted by `verify`;
- message-log lines written by another process are accepted as an approval;
- if a command gets past the guard, an unapproved push succeeds after re-pointing `core.hooksPath`, deleting
  `pre-push`, or using `--no-verify`;
- `xargs rm`, a PowerShell pipeline into `Remove-Item`, `[IO.File]` calls, `git apply`, a whole path held in a
  variable, `bash <<<`, `<>` redirects, `rsync --delete` with an empty source, `git restore .`, `git checkout -f`;
- scripts and inline programs (`python forge.py`, `python -c`, `node -e`);
- `::$DATA` suffixes and hard links; MCP file tools and computer use; setting `HARNESS_EVIDENCE_GUARD=off` for a
  later session with `export` or `setx`.

The hook has not been exercised inside a live Claude Code or Codex session.

## Changes after the external review of 2026-12-30 (GPT-PM, approve with four majors)

- `git reset` without `--hard`, `--merge` or `--keep` writes only the index and is allowed, also for a protected file.
- A symbolic link does not change its source and is allowed. Hard links, junctions to a protected folder and links
  written onto a protected path are denied.
- The temporary-folder exemption does not cover the repository that holds the session's working folder.
- Removing or moving a folder scans it for protected repository files: at most 5 levels and 20 000 entries,
  `node_modules` and links skipped. Beyond that the call is allowed and logged (a named gap).
- Recorded, not changed: the switch can be set for a later session with `setx` (the operator-only status is a rule,
  not a mechanism); if `_agentio` cannot be imported the hook runner refuses the call; the Windows path-spelling
  observations in the adversarial test are printed, not asserted.
- Named gap (accepted, delta review of `a901074`): a command that creates a symbolic link to a protected file or
  folder and writes through it in the same command (`ln -s .harness h && echo '{}' > h/ledger.json`) is not stopped,
  because the link does not exist when the command is checked.

## Limits of the folder scan (backlog B200)

Removing or moving a folder, the guard looks for protected repository files below it. These limits are kept on
purpose: refusing every removal of a large or deep folder would block ordinary clean-up. Past them the call is allowed.

- Depth `SCAN_DEPTH` = 5: a repository up to 5 levels below the removed folder is found, one at level 6 or deeper is
  not. The first cut of a scan is logged in `guard.log` as `scan-limit` with `limit: depth`.
- `SCAN_ENTRIES` = 20 000 directory entries, shared by all scans of one call; logged with `limit: entries`.
- `node_modules` and `.git` folders are not entered, and links and junctions are not followed; nothing is logged.
- Both constants are read at call time, so a test can lower them after importing the module.
- Other repositories under the system temporary folder stay exempt (test fixtures).
- `mklink /J` and `fsutil hardlink create` are parsed and covered by `tests/test_hk_close_guard_runner.py`.

HK-CLOSE also protects `agent_model_gate/` (remembered model tiers) and `event_log/` under the hook state folder.
