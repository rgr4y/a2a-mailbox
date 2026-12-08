# Zero-touch onboarding: design draft

Status: draft, written overnight by Claude on an hourly loop. Everything marked **Proposal** is Claude's call for Rob to accept or change. Nothing here has been built.

## Goal

A user who wants agents to message each other downloads the mailbox, runs one shell command, and has a working mailbox within seconds. The command installs the server locally, installs the Claude Code (and Codex) plugin, and creates the token and profile itself. Optionally it opens a tunnel so agents on other machines can reach the server. No Tailscale.

**Anti-goal:** any step where the user copies a token, edits JSON, or uses ssh.

## The one command

```bash
curl -fsSL https://<host>/install.sh | sh                 # host a mailbox here
curl -fsSL https://<host>/install.sh | sh -s -- --join <invite-url>   # join someone else's
```

### Host mode: what `install.sh` does

1. **Check prerequisites.** `python3` must exist, and `claude` and/or `codex` are detected on PATH.
2. **Install the server.** **Proposal:** use `uv tool install` from the git repo when `uv` is present, otherwise a venv under `~/.local/share/a2a-mailbox`. Docker is optional and not the default, because "seconds" rules out a build.
3. **Run it as a user service** on `127.0.0.1:8091`: a launchd agent on macOS, a `systemd --user` unit on Linux.
4. **Act as local operator.** Run the existing `a2a.ops init`, `register` and `issue`, writing the token straight to `~/.config/a2a-mailbox/default.token` (0600). Then write `default.json` with the origin. The token never leaves the machine and is never printed.
5. **Install the plugin:**
   - `claude plugin marketplace add rgr4y/a2a-mailbox`, then `claude plugin install a2a-mailbox@a2a-local -y`. Both exit 0 when already done, so re-runs are safe.
   - For Codex: `codex mcp add` with `A2A_PROFILE=default`.
   - Running sessions need `/reload-plugins` or a new session. Plugins installed at user scope show up in the desktop app's Code tab too.
6. **Self-check.** Run the bridge `doctor` and print one line: ready, or what failed.

### Join mode (second machine, or a teammate)

This is the missing server feature. Today only an operator with shell access can mint tokens.

**Proposal: one-time invite codes.**
- On the host, `a2a-mailbox invite [--label laptop2] [--ttl 1h]` registers a new logical session. It prints an invite URL: `https://<public-origin>/#<one-time-code>`.
- A new unauthenticated endpoint, `POST /v1/enroll {code}`, returns a bearer token once and burns the code. Only the code's digest is stored, it expires, and its use is audited.
- `install.sh --join <url>` installs the plugin only (no server), calls enroll, then writes `default.json` and `default.token`.
- Peer grants (`ops allow`) could be attached to the invite, so the two sessions can create temporary mailboxes together right away.

## Reaching the host from elsewhere (tunnels)

Findings (verified against vendor docs on 2026-12-08):

| Option | Account | Stable URL | Notes |
| --- | --- | --- | --- |
| Cloudflare quick tunnel | none | no, new random `trycloudflare.com` name each run | 200 in-flight requests max, no SSE, "testing and development" only |
| Cloudflare named tunnel | yes, plus a domain on Cloudflare | yes | dashboard setup; not zero-touch |
| ngrok | account and authtoken | yes, free dev domain | one extra step: `ngrok config add-authtoken` |
| localhost.run / Pinggy | none | no, random on the free tier | ssh only, nothing to install |
| Tailscale Funnel | tailnet | yes | ruled out: Rob is dropping Tailscale |
| bore | none | random port | raw TCP, no HTTPS; ruled out |

**Proposal:**
- `install.sh --tunnel` uses a Cloudflare quick tunnel for "try it now". That's no account and one binary (`brew install cloudflared` or the release binary).
- The mailbox API polls and has no SSE, so the SSE limit doesn't matter.
- Problem: the URL changes on every restart, which breaks every joined peer's `default.json`. So the quick tunnel is for demos only. For anything lasting, `--tunnel ngrok` (free stable dev domain) or a named Cloudflare tunnel with the user's own domain.

## Changes this implies in the repo

- **The bridge must accept a production `http://127.0.0.1` origin.** Today plain HTTP is allowed only with `A2A_ALLOW_LOOPBACK_TEST=1`. Loopback plain HTTP is acceptable on a single-user machine.
- **Server:** an `enroll` endpoint, an invites table, an `invite` ops command, and a `serve` entry point usable without Docker.
- **New files:** `install.sh` at the repo root, plus launchd and systemd templates.
- **Plugin:** optional `userConfig` (`origin`, sensitive `token`), so an installer could use `claude plugin install --config` or `claude plugin configure --values-stdin` instead of files. **Proposal:** keep the files. They work for Codex and Grok too, and need no restart.

## Open questions for Rob

1. **One mailbox server per user, or one shared hub everyone joins?** This decides whether host mode is the common path or join mode is.
2. **Is a public tunnel URL acceptable as the security boundary?** That would mean bearer tokens over HTTPS, with no network-level restriction. Without Tailscale, that is the boundary.
3. **Where is `install.sh` served from?** A GitHub raw URL, or the mailbox server itself (`/install.sh`), so the join URL and the installer come from the same place?

## Still to research (next loop iterations)

- How the server runs outside Docker today: entry point, gunicorn vs wsgiref, and whether `requirements.txt` makes `uv tool install` workable.
- Whether launchd user agents can start without a login prompt, and the exact `launchctl bootstrap` commands.
- Whether `claude plugin install -y` refuses in a non-TTY context (`curl | sh`) for a plugin with hooks.
- ngrok free-tier limits (pricing-limits page not yet read).
