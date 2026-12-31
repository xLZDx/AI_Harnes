# Harness v2

One source for the Claude Code, Codex, Antigravity and Cline harness used across the operator's projects.
`tools/build.py` validates the source and writes `out/claude`, `out/codex`, `out/antigravity` and `out/cline`. The
Claude home installer copies `CLAUDE.md`, generated agents, skills and hook files, and
updates the harness hook groups in `settings.json`; unrelated settings and agent/skill
files outside the generated set are kept, while generated paths are refreshed. The Codex home installer copies `AGENTS.md`, agents, skills,
prompts, `hooks.json` and hook files, and leaves `config.toml` unchanged. Both installers
snapshot files they replace and write a restore script before changing them. Codex hook
trust still requires review in Codex settings.

## How hooks are started

Every hook command runs through a runner that records metrics. `harness/hooks/run_hook.py` runs one check.
`harness/hooks/run_hook_group.py` runs several checks one after another in one process and returns one result; only the
Claude build uses it, for the tool events `PreToolUse`, `PostToolUse` and `PostToolUseFailure`. For every tool the same
checks run as `harness/hooks/registry.json` selects, once each, in registry order. A group entry has a 300 s client limit
and ends itself after 240 s (250 s if a check never lets the watchdog run) with a refusal (`PreToolUse`) or an error
(other events). A check file that is missing or does not compile refuses the tool call. Group entries are written only
by a build made on Windows; a build made elsewhere keeps one process per check, because the build takes its own system
as the target. `agent_visibility.py`, `Stop`, `UserPromptSubmit` and all other events, and the Codex,
Antigravity and Cline builds, still start one process per check. `run_hook.py` is unchanged, so settings written by an
older build keep working.

Undo and off switch: run the `restore.ps1` of the install's snapshot folder. It puts `settings.json` back first, then
the other files, and leaves `run_hook_group.py` in place for sessions that still name it. After any undo, close or
restart the running sessions. The undo overwrites every change made to `settings.json` after the snapshot, so look at the
snapshot's date first. When hooks refuse the tool
calls that would run it, type this one command in a PowerShell window of your own (not through a client tool call; no
hook is involved):

```
Copy-Item -LiteralPath "<snapshot-folder>\settings.json" -Destination "$HOME\.claude\settings.json" -Force
```

Installing an older build with the current `install_claude.py` also removes the group entries; an installer from before
the groups does not recognise a group entry and would keep it.

## Layout

| Path | What it is |
|---|---|
| `harness/rules/CORE.md` | The only global rules file (becomes `CLAUDE.md` and `AGENTS.md`) |
| `harness/manifest.json` | Every agent and skill, where it came from, what changed, what was dropped |
| `harness/agents/` | 21 agent definitions; Claude subagents use Sonnet (latest), Codex agents use `gpt-6-luna`; both use medium effort |
| `harness/skills/` | Shared skill catalog, including optional DeepSeek Stack workflows |
| `harness/commands/` | `/plan`, `/next`, `/verify`, `/ship`, `/close` |
| `harness/routing.json` | Rules for choosing 0-4 reviewers per task |
| `.harness/report-documents.json` | Optional repository-relative sources for the report's documentation panel |
| `tools/ledger.py` | Sprint and task ledger (`.harness/ledger.json` in each project) |
| `tools/route.py` | Deterministic reviewer router; `--history N` dry-runs it over past commits |
| `tools/report.py` | Rebuilds the Russian HTML program report from the ledger and Git; it does not merge with an older report. When the document catalog exists, it lists required/available sources and writes linked HTML copies beside the report |
| `tools/build.py` | Builds the client bundles; `--install-project` wires project Git hooks and `--antigravity-project` generates Antigravity workspace configuration |
| `tools/githooks/` | post-commit (ledger + report), pre-push (GPT-PM approval), post-merge (worktree cleanup) |
| `tools/worktree_gc.py` | Removes merged, clean scratch worktrees |
| `tools/teststand.py`, `tools/teststand_erp_mcp.ps1` | Source of record for the shared test-stand runner named in the `CORE.md` section "Test stand". Limits until the backlog items are done: one run per project folder and one GPU run per machine at a time (the GPU lock and the project folder on the stand are not safe against two callers at the same moment or a run whose session died; a result obtained while two runs overlapped is not evidence); the time limit of a run is kept by the calling machine only; `--local --heavy` limits the number of heavy CPU runs on the main machine (key `heavy_slots`, default 6), children of a run whose runner was killed go on without a place, runs started inside a heavy run share its place, a changed `heavy_slots` counts fully only when no heavy run is active, and a run that holds the GPU must not start a `--heavy` or `--gpu` run inside itself (both would wait until their limit), and a run with both `--heavy` and `--gpu` keeps its place while it waits for the GPU; characters that cmd.exe treats specially are not escaped in a command for the stand. No installer copies them: `install_claude.py` does not manage `<home>/tools`, so a reinstall leaves `~/.claude/tools/teststand.py` as it is, and a new machine gets both files by a hand copy into `~/.claude/tools/`. Machine settings (keys `user`, `addresses`, `identity`, `root`, optional `heavy_slots`) stay in `~/.claude/teststand.json`, outside git |
| `bench/` | Agent quality benchmarks: seeded defects, real pre-fix bugs, tester mutants, domain cases |

## Use in a project

```
python tools/build.py --install-project D:\Repo\<project>
python .harness-tools/ledger.py sprint-add --id S1 --title "..."
```

To install a built client harness, run the corresponding installer with its home and a
new snapshot directory, for example `python tools/install_claude.py --home ~/.claude
--snapshot <new-folder>` or `python tools/install_codex.py --home ~/.codex
--snapshot <new-folder>`. Each installer requires a new snapshot location and writes a
restore script there. Codex may display a hook review prompt after installation.

Project-specific reviewers and triggers go into `<project>/.harness/profile.json`
(same keys as `harness/routing.json`, plus `domain_specialists`).

Task commits are covered by the internal reviewers' consensus. After the sprint regression, one full-sprint ChatGPT review through `gpt-pm-gate` binds the exact outgoing commit before delivery to `main` or `master`.

## Client capabilities and agent evidence

All four clients use the same core rules and skill sources. Their adapters are
client-specific because each client exposes different lifecycle events:

| Client | Shared rules and skills | Native Harness hooks | Agent-run evidence |
| --- | --- | --- | --- |
| Claude Code | Yes | Full generated hook set | Start/stop hooks |
| Codex | Yes | Full generated hook set | Start/stop hooks; hooks must be trusted in Codex settings |
| Antigravity | Yes | Session rules, shell policy, subagent and stop hooks | Start at `invoke_subagent`, end at the subagent's own `Stop` event (or its log); confirmed only for an agent type in `TypeName`. Depends on the child ID that the client version of 2026-12 puts into the result of `invoke_subagent`, which its documentation does not promise; a live check is open (backlog B219) |
| Cline VS Code/JetBrains extension | Yes | Project Git hooks and Cline rules/skills; Cline plugins are not supported by these extensions | No Harness lifecycle hook in this adapter; use Claude Code, Codex or Antigravity to run required testers/reviewers and record their evidence |

The Cline CLI, SDK and Kanban support plugins, but the current Harness Cline
installer only installs shared rules and skills; it does not install a Cline
plugin. Do not treat the Cline extension's conversation as recorded agent
evidence.

The commit record is independent of agent evidence. A task without a commit
linked in the ledger cannot be verified. Use the real commit for that task
and the project's normal commit attribution workflow.

## Cline

Install the shared rules and skills once for the current Windows user:

```powershell
python D:/Repo/Harness_v2/tools/build.py --cline-home "$env:USERPROFILE/.cline"
```

Cline reads the installed rule in `~/.cline/rules/` and skills in `~/.cline/skills/`
across workspaces. It also reads a workspace's own `AGENTS.md`. Identical files are
left in place. Replacing a different Harness-owned file requires a new `--backup`
directory; unrelated files are preserved. The project Git hooks installed by
`--install-project` apply to Git commands from Cline too. The Cline bundle provides
instructions and skills and leaves Cline's native tool permissions alone. VS Code
and JetBrains extensions do not load Cline plugins, so agent lifecycle evidence
must come from Claude Code, Codex or Antigravity hooks.

## DeepSeek Stack skills

The `ds-*` skills in the shared catalog are opt-in Harness adaptations of
[DeepSeek Stack at d4f1ebe](https://github.com/aicodeking/deepseek-stack/tree/d4f1ebe72e8314c3a0c6135bb82f623c650f7218).
Invoke a skill by its exact name. The shared Harness workflow governs test
permission, agent routing, ChatGPT reviews and delivery. The `ds-watch-pr`
adaptation uses the client's normal pull request status tools. The bundle
contains skill instructions and requires no DeepSeek provider configuration.

## Antigravity workspace

On a machine where multiple repositories share a parent folder, install one personal
Antigravity registration instead of exporting into each repository:

```powershell
python D:/Repo/Harness_v2/tools/build.py --antigravity-root D:/Repo --backup D:/tmp/antigravity-harness-backup
```

The scoped hooks apply the Harness rule text and checks in projects under that root,
including future projects. The skills are in Antigravity's personal catalog, which is
visible in all workspaces. The installer preserves other hook groups and skill entries
and saves the previous manifests and bundle (and records absent manifests) in the
specified backup. A later install updates only the identifiable Harness registration
and bundle; it preserves other hook groups and skill entries. Personal installation
does not replace any workspace `.agents` files or add Git hooks to each repository.

Generate the configuration in an existing project with
`python tools/build.py --antigravity-project <project>`. This creates `.agents/rules/`,
`.agents/skills/` and `.agents/hooks.json`. It refuses to overwrite an existing `.agents`
directory. Hook paths are absolute: regenerate the configuration if you move the workspace.
The build and exporter do not open Antigravity or call Gemini.

The adapter checks Antigravity shell calls (`run_command`) with the existing Harness command
rules (a command of a subagent is judged by that subagent's role), records subagent starts and ends, and delegates permitted
calls to Antigravity's permission system. Set up the project
ledger and authoritative Git push check with `--install-project` if they are not already
installed. The shared rules set Gemini Helium Medium for all work, with a step down to Gemini 4 Hydrogen Medium and up to Gemini 4 Neon Low.
Antigravity's model selector remains usable without a Harness pre-invocation check.
If the selected model is unavailable, record `NOT_RUN` without substituting a different
model. The build and exporter do not open Antigravity or call Gemini; live hook execution has
not been verified in this session.

## Kill switches

`HARNESS_SKIP_APPROVAL=1` (pre-push check), `HARNESS_WORKTREE_GC=off` (post-merge cleanup).
