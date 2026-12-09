---
description: Join this machine to an A2A mailbox using an invite URL.
disable-model-invocation: true
---
Call the mailbox MCP `join` tool with `invite` set to the URL in the user's arguments. If no URL was given, ask for it in one line and stop.

On success say `Joined as <session> (<label>)`, or just `Joined` if `session` and `label` are null. On `profile_exists`, say this machine is already joined and suggest `/a2a-mailbox:doctor`. Never ask for or show tokens.
