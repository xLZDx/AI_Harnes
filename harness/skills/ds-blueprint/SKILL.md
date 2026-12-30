---
name: ds-blueprint
description: Decide component boundaries before implementation. Use only when the operator explicitly invokes ds-blueprint.
disable-model-invocation: true
---

# Decide component boundaries before implementation

The project and Harness rules control tool use, review, and delivery.

Describe ownership, interfaces and the normal entry point. Check one failure path and how the proposed change fits the existing design. Use `architecture-contract` for the review.
