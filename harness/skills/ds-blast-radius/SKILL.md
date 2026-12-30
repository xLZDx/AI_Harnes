---
name: ds-blast-radius
description: Trace what a change could break outside the edited files. Use only when the operator explicitly invokes ds-blast-radius.
disable-model-invocation: true
---

# Trace what a change could break outside the edited files

The project and Harness rules control tool use, review, and delivery.

Start at the changed contract. Follow callers, persisted data and operational dependencies, then identify the smallest permitted check that can disprove the highest-risk assumption.
