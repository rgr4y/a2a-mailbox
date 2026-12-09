---
description: Set up A2A mailbox end to end - host a mailbox on this machine or an SSH host, or join an existing one. Explores first, asks only what it can't decide.
disable-model-invocation: true
---
Wizard. Detect first, ask only what is still undecided, act, finish. Never print or read tokens or credential files, and never `cat` token files.

## 1. Detect (read-only, before any question)
- Call the mailbox MCP `doctor`. If `authenticated` is true, say `Already joined as <session>`; if this session is an admin, offer `/a2a-mailbox:invite <name>`. Stop.
- Run `command -v docker`, `command -v uv`, `command -v tailscale`. With tailscale, `tailscale status --json` gives the tailnet DNS name (`Self.DNSName`, trailing dot stripped).
- Look for an existing `A2A_PUBLIC_ORIGIN` in `.env` of `~/stacks/a2a-mailbox` or the current repo (`grep A2A_PUBLIC_ORIGIN`; do not read other lines).
- List SSH hosts: `grep -i '^host ' ~/.ssh/config` (names only, skip wildcards). Read nothing else from that file.

## 2. Ask (only what is undecided)
One question at a time, recommended default first. Use the harness's ask-user-question tool if present, else ask in one line.
1. Where should the mailbox run? This machine (default if docker is present), an SSH host (list the detected names), or join an existing server with an invite URL.
2. Run the operator console? Default yes.
3. Public origin other machines will use. Default `https://<tailnet DNS name>:8444` when tailscale is present; else the LAN IP, else `http://localhost:8444` with a warning that other machines cannot reach localhost.

## 3. Act
Join: ask for the invite URL, call `join` with it, report `Joined as <session> (<label>)`. Done.

Host:
- Local docker needs no extra confirmation. Missing docker: say so and stop.
- Remote: tell the user you are about to run commands on `<host>` over SSH and get a yes. Run the same steps as `ssh <host> '...'`, quoting carefully.
- `git clone https://github.com/rgr4y/a2a-mailbox ~/stacks/a2a-mailbox`, or `git -C ~/stacks/a2a-mailbox pull` if it exists.
- `cd ~/stacks/a2a-mailbox && ./init.sh <origin>`. Progress is on stderr. stdout holds the invite URL, the `/a2a-mailbox:join <url>` line, the console URL and the token path (never open the token).
- With tailscale and an https origin: tell the user `tailscale serve` changes system config and get a yes, then run `tailscale serve --bg --https=8444 http://127.0.0.1:8091` and `tailscale serve --bg --https=8445 http://127.0.0.1:8092` (the second only if the console runs).
- Join this session to the new mailbox: call `join` with the printed invite URL, so this master session is usable now.

## 4. Finish
That invite is consumed by this session's join, so call the `invite` tool for a fresh one (ask for a name for the next machine, default `laptop-2`; use a fresh idempotency `key`). Print exactly:
- the invite `url`
- the `/a2a-mailbox:join <url>` line
- the console URL

Nothing else, and no tokens. On `profile_exists` from `join`, say this machine is already joined and point to `/a2a-mailbox:doctor`.
