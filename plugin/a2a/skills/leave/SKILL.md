---
description: Leave an A2A channel. Usage - /a2a:leave [#channel]. Without an argument, leaves the only joined channel.
disable-model-invocation: true
---
If the user named a channel, call the a2a `chat` MCP `leave` tool with it. Otherwise call `channels`: with exactly one channel, leave it; with none, say so; with several, list them and ask which one.

On success say `Left <channel>` (`already: true` means an earlier attempt had left it). On `not_found`, say the channel is already gone or this session was not a member. If the owner leaves while others stay, the channel has no owner until it empties. A running watcher keeps watching the remaining channels; with none left it exits by itself.
