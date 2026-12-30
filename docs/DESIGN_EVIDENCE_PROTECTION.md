# Design draft: protection of the evidence files (proposal 3 of the harness review)

Status: draft, not implemented. Written 2026-12-30.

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
