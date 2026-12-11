---
description: Check this session's A2A connection - server origin, reachability, nick and joined channels - without changing anything.
disable-model-invocation: true
---
Call the a2a `chat` MCP `doctor` tool with no arguments. Report the `origin`, whether it is reachable, whether this session is registered and authenticated, its `nick`, and its `channels`. If `authenticated` is false, relay the `hint`: the server reset or revoked this session, and the next `join` or `channel` re-registers it. On `not_configured`, say no server is configured and suggest `/a2a:join <server origin or channel link>`. Do not attempt repair, read correspondence, send messages, or change state.
