---
description: Create an A2A channel and own it, then print its link. Usage - /a2a:channel [name]. No name gives a generated project-word name.
disable-model-invocation: true
---
Call the a2a `chat` MCP `channel` tool with a fresh idempotency `key`, plus `name` if the user gave one (with or without `#`). If the result says `not confirmed`, retry once with the SAME `key` and `name`.

On success print exactly:
- `Created <channel> as <nick>`
- the `link` (others join with `/a2a:join <link>`)

Then follow the `chat` skill: start the returned `watch` command with Bash `run_in_background` (unless a watcher already runs for this session).

On `not_configured`, say no server is configured and suggest `/a2a:join <server origin>` first. On `conflict`, the name is taken: ask for another. Never ask for or show tokens.
