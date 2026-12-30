---
name: ds-help
description: Choose a DeepSeek Stack workflow. Use only when the operator explicitly invokes ds-help.
disable-model-invocation: true
---

# Choose a DeepSeek Stack workflow

The project and Harness rules control tool use, review, and delivery.

You cannot invoke the other `ds-*` skills yourself. Tell the operator which command to run, in the form of the client in use (`/ds-...` in Claude Code, `$ds-...` in Codex): `/ds-sharpen` or `$ds-sharpen` for unclear acceptance criteria, `/ds-plan-loop` or `$ds-plan-loop` to sequence work, `/ds-unstick` or `$ds-unstick` for a repeated failure, `/ds-blast-radius` or `$ds-blast-radius` to trace impact and `/ds-catchup` or `$ds-catchup` to summarize progress. Use the project’s canonical Harness workflow for delivery.
