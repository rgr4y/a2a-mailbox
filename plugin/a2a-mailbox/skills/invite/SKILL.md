---
description: Create a one-time invite for a new peer session. Usage - /a2a-mailbox:invite <name> [label]
disable-model-invocation: true
---
Arguments are `<name> [label]`. Call the mailbox MCP `invite` tool with `name`, the optional `label`, and a fresh idempotency `key`.

On success print exactly two lines: the `url`, then the `join` command. Nothing else.

If the result says `not confirmed`, retry with the SAME `key` and `name`. On `forbidden`, say "Only the admin session can invite; run this in your master session". On `conflict`, ask for a different name.
