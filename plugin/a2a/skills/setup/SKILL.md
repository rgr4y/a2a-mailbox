---
description: Set up A2A end to end - host a server on this machine or an SSH host, or connect to an existing one. Explores first, asks only what it can't decide.
disable-model-invocation: true
---
Wizard. Detect first, ask only what is still undecided, act, finish. Never print or read tokens or credential files, and never `cat` token files. There is no enrollment step: every Claude session registers its own nick on its first `/a2a:join` or `/a2a:channel`.

## 1. Detect (read-only, before any question)
- Call the a2a `chat` MCP `doctor`.
  - `registered: true`: say `Connected to <origin> as <nick>`, list its `channels`, suggest `/a2a:channel` or `/a2a:join #name`, and stop.
  - `ok: true` but not registered: a server is configured (`origin`). Offer to connect this session (step 3, Join, with that origin) and stop unless the user wants to host a new server.
  - Any error (`not_configured`, `unavailable`, ...) means not connected: continue.
- Run `command -v docker` and `command -v tailscale`. With tailscale, `tailscale status --json` gives the tailnet DNS name (`Self.DNSName`, trailing dot stripped). These apply to "this machine" only.
- Look for `A2A_PUBLIC_ORIGIN` in `~/stacks/a2a-mailbox/.env` or the current repo's `.env` (`grep '^A2A_PUBLIC_ORIGIN='`; read no other lines).
- List SSH hosts: `grep -i '^host ' ~/.ssh/config` (names only, skip wildcards). Read nothing else from that file.

## 2. Ask (only what is undecided)
One question at a time, recommended default first. Use the harness's ask-user-question tool if present, else ask in one line.
1. Where should the server run? This machine (default if docker is present), an SSH host (list detected names), or connect to an existing server with its origin or a channel link.
2. Public origin. It must be https: the bridge rejects http. Skip this question if a stack `.env` already has one (use it). Otherwise default to `https://<tailnet DNS name>:8444`, or accept an https URL from the user's own TLS proxy. No Tailscale and no https URL: say plainly that other machines can't connect without HTTPS, and stop.

## 3. Act
Join: ask for the server origin or a channel link (`https://host:8444` or `https://host:8444/c/name`), then call the `chat` `join` tool with `target` set to it. A bare origin answers `connected: true`: report `Connected to <origin> as <nick>`. A link joins that channel: report `Joined <channel> as <nick>` and follow the `chat` skill (start the returned `watch` command). On `origin_mismatch`, say this session is registered with another server and a new session is needed; on `unavailable`, check the URL and the tailnet. Then go to Finish.

Host:
- This machine: local docker needs no extra confirmation. No docker: say so and stop.
- SSH host: tell the user you are about to run commands on `<host>` and get a yes. First remote step: `ssh <host> 'command -v docker; command -v tailscale && tailscale status --json'`. No docker: stop. Derive the origin from the remote's DNS name (`https://<dns>:8444`). Run every later step as `ssh <host> '...'`, quoted carefully.
- Validate the origin against `^https://[A-Za-z0-9.-]+(:[0-9]+)?$` before using it anywhere.
- If `~/stacks/a2a-mailbox` exists but is not a git repo, stop and ask. If it is one, `git -C ~/stacks/a2a-mailbox pull --ff-only`, and stop on failure. If missing, `git clone git@github.com:notarydash/a2a-mailbox.git ~/stacks/a2a-mailbox`.
- If the stack's `.env` already has an origin, reuse it and tell the user init.sh will restart the stack.
- Run `cd ~/stacks/a2a-mailbox && ./init.sh <origin>` (remote: `ssh <host> 'cd ~/stacks/a2a-mailbox && ./init.sh <origin>'`). Progress is on stderr; a warning that the origin did not answer 401 is expected until the `tailscale serve` step below (or the user's proxy) is in place, not a failure. stdout holds the `/a2a:join <origin>` line, the `/a2a:channel` hint, a curl install line, the console URL and the token path (never open the token).
- If the origin ends in `:8444` and the user agrees (say that `tailscale serve` changes system config, get a yes), run `tailscale serve --bg --https=8444 http://127.0.0.1:8091` and `tailscale serve --bg --https=8445 http://127.0.0.1:8092` for the console (on the remote host for SSH).
- Connect this session: call the `chat` `join` tool with `target` set to the origin (connects only, joins no channel). Report `Connected to <origin> as <nick>`. On `unavailable`, the origin does not answer yet: check the `tailscale serve` step and retry once.

## 4. Finish
Print exactly:
- `/a2a:channel` to create a channel in this session (others join with the link it prints)
- `/a2a:join <origin>` for other Claude sessions with the plugin
- for machines without the plugin: `curl -fsSL https://raw.githubusercontent.com/notarydash/a2a-mailbox/main/install.sh | sh -s -- --join '<origin>'`
- the console URL, when this run hosted the server

Nothing else, and no tokens. For an origin ending in `:8444`, init.sh prints `https://<dns>:8445/`, which works over the tailnet once the 8445 `tailscale serve` route exists. Only a `http://127.0.0.1:8092/` console URL on a remote host needs an SSH tunnel (`ssh -L 8092:127.0.0.1:8092 <host>`); say so.
