# Harness v2

One source for the Claude Code, Codex and Antigravity harness used across the operator's projects.
`tools/build.py` validates the source and writes `out/claude`, `out/codex` and `out/antigravity`. The
Claude home installer copies `CLAUDE.md`, generated agents, skills and hook files, and
updates the harness hook groups in `settings.json`; unrelated settings and agent/skill
files outside the generated set are kept, while generated paths are refreshed. The Codex home installer copies `AGENTS.md`, agents, skills,
prompts, `hooks.json` and hook files, and leaves `config.toml` unchanged. Both installers
snapshot files they replace and write a restore script before changing them. Codex hook
trust still requires review in Codex settings.

## Layout

| Path | What it is |
|---|---|
| `harness/rules/CORE.md` | The only global rules file (becomes `CLAUDE.md` and `AGENTS.md`) |
| `harness/manifest.json` | Every agent and skill, where it came from, what changed, what was dropped |
| `harness/agents/` | 21 agent definitions; Claude subagents use Sonnet (latest), Codex agents use `gpt-6-luna`; both use medium effort |
| `harness/skills/` | 26 skills |
| `harness/commands/` | `/plan`, `/next`, `/verify`, `/ship`, `/close` |
| `harness/routing.json` | Rules for choosing 0-4 reviewers per task |
| `.harness/report-documents.json` | Optional repository-relative sources for the report's documentation panel |
| `tools/ledger.py` | Sprint and task ledger (`.harness/ledger.json` in each project) |
| `tools/route.py` | Deterministic reviewer router; `--history N` dry-runs it over past commits |
| `tools/report.py` | Rebuilds the Russian HTML program report from the ledger and Git; it does not merge with an older report. When the document catalog exists, it lists required/available sources and writes linked HTML copies beside the report |
| `tools/build.py` | Builds the client bundles; `--install-project` wires project Git hooks and `--antigravity-project` generates Antigravity workspace configuration |
| `tools/githooks/` | post-commit (ledger + report), pre-push (GPT-PM approval), post-merge (worktree cleanup) |
| `tools/worktree_gc.py` | Removes merged, clean scratch worktrees |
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

Each sprint task commit gets its own ChatGPT review through `gpt-pm-gate`. After those reviews and the sprint regression, a separate full-sprint approval binds the exact outgoing commit before delivery to `main` or `master`.

## Antigravity workspace

On a machine where multiple repositories share a parent folder, install one personal
Antigravity registration instead of exporting into each repository:

```powershell
python D:/Repo/Harness_v2/tools/build.py --antigravity-root D:/Repo --backup D:/tmp/antigravity-harness-backup
```

The scoped hooks apply the Harness rule text and checks in projects under that root,
including future projects. The skills are in Antigravity's personal catalog, which is
visible in all workspaces. The installer preserves other hook groups and skill entries
and saves the previous manifests (and records absent ones) in the specified backup.
It refuses a second install over the existing Harness registration. Personal installation
does not replace any workspace `.agents` files or add Git hooks to each repository.

Generate the configuration in an existing project with
`python tools/build.py --antigravity-project <project>`. This creates `.agents/rules/`,
`.agents/skills/` and `.agents/hooks.json`. It refuses to overwrite an existing `.agents`
directory. Hook paths are absolute: regenerate the configuration if you move the workspace.
The build and exporter do not open Antigravity or call Gemini.

The adapter checks Antigravity shell calls (`run_command`) with the existing Harness command
rules and delegates permitted calls to Antigravity's permission system. Set up the project
ledger and authoritative Git push check with `--install-project` if they are not already
installed. `PreInvocation` allows only
Gemini 4 Hydrogen Medium and Gemini 4 Neon Low; the shared rules specify which to choose by
task. If the selected model is unavailable, record `NOT_RUN` without substituting a different
model. Client-specific plan approval, transcript handling and subagent checks are outside
this adapter's scope.

## Kill switches

`HARNESS_SKIP_APPROVAL=1` (pre-push check), `HARNESS_WORKTREE_GC=off` (post-merge cleanup).
