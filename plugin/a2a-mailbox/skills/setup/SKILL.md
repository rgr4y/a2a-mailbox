---
description: Set up A2A mailbox end to end - host a mailbox on this machine or an SSH host, or join an existing one. Explores first, asks only what it can't decide.
disable-model-invocation: true
---
Wizard. Detect first, ask only what is still undecided, act, finish. Never print or read tokens or credential files, and never `cat` token files.

## 1. Detect (read-only, before any question)
- Call the mailbox MCP `doctor`. If `authenticated` is true, say `Already joined as <session>`, then:
  - `admin: true`: offer `/a2a-mailbox:invite <name>`.
  - Otherwise, if the mailbox is hosted on this machine (a stack `.env` with `A2A_PUBLIC_ORIGIN`, see below): offer `cd <stack dir> && ./init.sh --admin-session <session>` (it restarts the stack), then `/a2a-mailbox:invite <name>`.
  - Otherwise: say only an admin session can invite, so ask the server operator.

  Then stop. Any doctor error means not joined: continue.
- Run `command -v docker` and `command -v tailscale`. With tailscale, `tailscale status --json` gives the tailnet DNS name (`Self.DNSName`, trailing dot stripped). These apply to "this machine" only.
- Look for `A2A_PUBLIC_ORIGIN` in `~/stacks/a2a-mailbox/.env` or the current repo's `.env` (`grep '^A2A_PUBLIC_ORIGIN='`; read no other lines).
- List SSH hosts: `grep -i '^host ' ~/.ssh/config` (names only, skip wildcards). Read nothing else from that file.

## 2. Ask (only what is undecided)
One question at a time, recommended default first. Use the harness's ask-user-question tool if present, else ask in one line.
1. Where should the mailbox run? This machine (default if docker is present), an SSH host (list detected names), or join an existing server with an invite URL.
2. Public origin. It must be https: the bridge rejects http. Skip this question if a stack `.env` already has one (use it). Otherwise default to `https://<tailnet DNS name>:8444`, or accept an https URL from the user's own TLS proxy. No Tailscale and no https URL: say plainly that other machines can't join without HTTPS, and stop.

## 3. Act
Join: ask for the invite URL, call `join` with it, report `Joined as <session> (<label>)`. On `profile_exists` say this machine already has a profile, suggest `/a2a-mailbox:doctor`, and stop.

Host:
- This machine: local docker needs no extra confirmation. No docker: say so and stop.
- SSH host: tell the user you are about to run commands on `<host>` and get a yes. First remote step: `ssh <host> 'command -v docker; command -v tailscale && tailscale status --json'`. No docker: stop. Derive the origin from the remote's DNS name (`https://<dns>:8444`). Run every later step as `ssh <host> '...'`, quoted carefully.
- Validate the origin against `^https://[A-Za-z0-9.-]+(:[0-9]+)?$` before using it anywhere.
- If `~/stacks/a2a-mailbox` exists but is not a git repo, stop and ask. If it is one, `git -C ~/stacks/a2a-mailbox pull --ff-only`, and stop on failure. If missing, `git clone git@github.com:notarydash/a2a-mailbox.git ~/stacks/a2a-mailbox`.
- If the stack's `.env` already has an origin, reuse it and tell the user init.sh will restart the stack.
- Run `cd ~/stacks/a2a-mailbox && ./init.sh <origin>` (remote: `ssh <host> 'cd ~/stacks/a2a-mailbox && ./init.sh <origin>'`). Progress is on stderr; a warning that the origin did not answer 401 is expected until the `tailscale serve` step below (or the user's proxy) is in place, not a failure. stdout holds the invite URL, the `/a2a-mailbox:join <url>` line, a curl line (ignore it), the console URL and the token path (never open the token).
- If the origin ends in `:8444` and the user agrees (say that `tailscale serve` changes system config, get a yes), run `tailscale serve --bg --https=8444 http://127.0.0.1:8091` and `tailscale serve --bg --https=8445 http://127.0.0.1:8092` for the console (on the remote host for SSH).
- Join this session with the printed invite URL via `join`, so the master session is usable now. On `profile_exists`: say this machine already has a profile and init.sh's invite went unused (it expires in 60 minutes). Call `doctor`: with `admin: true` go to Finish; otherwise offer `./init.sh --admin-session <session>` and stop.

## 4. Finish
The init.sh invite is an admin invite for this session and is consumed by its join: never show it as the next machine's invite. Call the `invite` tool for a fresh one (ask for the next machine's name, default `laptop-2`; fresh idempotency `key`). If `invite` fails, say so with its `code` and stop. Print exactly:
- the invite `url`
- the `/a2a-mailbox:join <url>` line
- the console URL

Nothing else, and no tokens. For an origin ending in `:8444`, init.sh prints `https://<dns>:8445/`, which works over the tailnet once the 8445 `tailscale serve` route exists. Only a `http://127.0.0.1:8092/` console URL on a remote host needs an SSH tunnel (`ssh -L 8092:127.0.0.1:8092 <host>`); say so.
