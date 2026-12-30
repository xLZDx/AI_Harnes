# Separate Windows account for the evidence files

Option 3 of [DESIGN_EVIDENCE_PROTECTION.md](DESIGN_EVIDENCE_PROTECTION.md). The script
`tools/windows_account_setup.ps1` is run by the operator only. It has not been run with `-Apply`.

## What the script does

- Without `-Apply` it only prints the account and the `icacls` commands.
- With `-Apply`, in an elevated PowerShell 7: creates a local account (default `harness-writer`, password typed at a
  `Read-Host -AsSecureString` prompt), saves the rights and owners of each target, then makes Administrators the owner
  and grants SYSTEM and Administrators full control, the writer account modify, the agent account read only. Explicit
  entries that let any other principal write to the target (for example `BUILTIN\Users` Modify) are removed and listed;
  the dry run lists them too. Other principals' explicit read-only and deny entries stay.
- `-Undo -Apply` restores the saved rights and owners and disables (does not delete) an account it created. It goes on
  after a failure, lists what was not restored, keeps only that in the saved state and exits with 1. A file deleted
  since `-Apply` inside a protected folder can be reported this way on every run; the saved state then has to be
  set aside by hand.
- Targets, chosen with `-Protect`: `ledger` (the repository's `.harness` folder), `history` (`agents` under the hook
  state folder), `receipts` (`gpt_review_gate`), `pmlog` and `pmregistry` (the files PM Bridge `state/messages.jsonl`
  and `config/projects.json`), and
  `settings` (client hook settings, off by default). A target that does not exist is skipped, so it stays unprotected.
- `-AgentAccount` defaults to the account running the script. If you elevate with another administrator account, name
  the agent's account yourself.

## What stops working once rights are tightened

There is no ledger service. Nothing runs as the writer account, and nothing forwards a request to it. Every writer
below runs today as the same user as the agent, so it loses write access together with the agent:

| Target | What fails |
|---|---|
| `ledger` | every `ledger.py` command that writes (task and commit records, `run-tests`, `verify`, `review`, `approve`), the commit hook, and git operations that change tracked files under `.harness` |
| `history` | the lifecycle hooks cannot record agent runs, so `verify` and `review` find no run |
| `receipts` | the PM Bridge review command cannot write its receipt |
| `pmlog`, `pmregistry` | the PM Bridge daemon cannot log replies or update its registry |
| `settings` | the client cannot save its own settings (for example a permission choice), installers fail |

The loss applies to the operator too in an unelevated window, when the agent runs under the operator's own account.
To record anything you have to run the writer as `harness-writer` (for example `runas /user:harness-writer`), which
also needs that account to have access to Python, git and the repository; the script does not arrange this. In short:
use `-Apply` to freeze the evidence or to try the rights out, not for daily work, until a writer service exists.

## What it protects

While the rights are in place, a process running as the agent account without elevation cannot change the content of
the protected files in place, or create or replace files inside a protected folder, by any tool or script. A single
protected file (PM Bridge and settings targets) can still be deleted and recreated by whoever controls its folder.

## What it does not protect

This script does not close the finding it comes from (B182, evidence written by the agent that is judged by it).
The agent can still replace the PM Bridge files through their writable parent folders. An agent account that belongs
to Administrators keeps write access from an elevated process, so `-Apply` refuses a direct member without
`-AllowAdminAgent`. Membership through a nested group is not detected.

- **Renaming the folder away.** The agent account usually has full control of the folder above (the repository root,
  the hook state folder, the PM Bridge root, `~/.claude`). That lets it rename or move the protected folder or file
  aside and put its own in its place. This is visible only to someone who checks the owner. So this is not a boundary.
- An elevated process, or an agent account that can elevate without a prompt, ignores the rights.
- The code that reads and writes the evidence (`ledger.py`, the hooks, the installers), the environment variables
  that point at other files (`HARNESS_LEDGER`, `HARNESS_HOOK_STATE`, `HARNESS_PM_BRIDGE_ROOT`) and git hooks stay
  writable by the agent.
- A writer account that records whatever it is asked to record adds nothing. A future service has to check each
  request itself.

A real boundary needs the agent to run under its own account that owns none of the parent folders, plus a service
under the writer account that validates what it records. Neither exists yet.
