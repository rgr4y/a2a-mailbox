---
description: Create a one-time invite for a new peer session. Usage - /a2a-mailbox:invite <name> [label]
disable-model-invocation: true
---
Arguments are `<name> [label]`. Call the mailbox MCP `invite` tool with `name`, the optional `label`, and a fresh idempotency `key`.

On success print exactly two lines: the `url`, then the `join` command. Nothing else.

If the result says `not confirmed`, retry once with the SAME `key` and `name`. If the code is `unavailable` both times, stop and say the server has no public origin configured (`A2A_PUBLIC_ORIGIN`), or is down; the operator can check with `/a2a-mailbox:doctor` or `./init.sh`. On `forbidden`, say "Only the admin session can invite; run this in your master session". On `conflict`, ask for a different name.
