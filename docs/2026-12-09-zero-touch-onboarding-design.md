# Zero-touch onboarding: design draft

Status: draft, written overnight by Claude on an hourly loop. Everything marked **Proposal** is Claude's call for Rob to accept or change. Nothing here has been built.

## Goal

A user who wants agents to message each other downloads the mailbox, runs one shell command, and has a working mailbox within seconds. The command installs the server locally, installs the Claude Code (and Codex) plugin, and creates the token and profile itself. Optionally it opens a tunnel so agents on other machines can reach the server. No Tailscale.

**Anti-goal:** any step where the user copies a token, edits JSON, or uses ssh.

## Scope for now (Rob, 2026-12-09)

All the agents that need to talk are on Rob's LAN, and the one mailbox server is on lenny. In practice:
- **One shared server** (answers open question 1). Host mode runs once, on lenny. Join mode is what every other machine runs.
- **No tunnels yet.** The tunnel section below is parked.
- **Transport: keep Tailscale Serve's HTTPS for now** (decided 2026-12-09). The origin stays `https://lenny.tail018dd0.ts.net:8444`, so every client machine must be on the tailnet. No bridge change is needed.
  - Later, when Tailscale goes away: HTTPS with a certificate lenny creates itself, trusted by each machine during the join step.
- **So the first build is join mode only:** the `invite` / `enroll` server feature, plus a client `install.sh --join <invite-url>`. Host mode on lenny is already in place.

## The one command

```bash
curl -fsSL https://<host>/install.sh | sh                 # host a mailbox here
curl -fsSL https://<host>/install.sh | sh -s -- --join <invite-url>   # join someone else's
```

### Host mode: what `install.sh` does

1. **Check prerequisites.** `python3` must exist, and `claude` and/or `codex` are detected on PATH.
2. **Install the server.** The repo has no `pyproject.toml`, so `uv tool install` and `pipx install` can't install it as-is. **Proposal:** shallow-clone into `~/.local/share/a2a-mailbox`, then run with `uv run --with-requirements requirements.txt` (`uv` installs itself in one curl if missing). Docker is optional and not the default, because "seconds" rules out an image build. Later, a minimal `pyproject.toml` with a console script would allow `uvx --from git+https://github.com/rgr4y/a2a-mailbox a2a-mailbox serve` with no clone.
   - Verified 2026-12-08: from this repo, `uv run --with-requirements requirements.txt` running `python -m a2a.ops init` then gunicorn (the Dockerfile's command, bound to `127.0.0.1`) answered `401` within about 1.5 s on a warm uv cache. It created `mail.sqlite`, `audit.sqlite` and `cursor.key` in `$A2A_STATE`.
   - The server reads its state directory from `A2A_STATE` (default `/state`, `a2a/ops.py:66`). The installer must set it, for example to `~/.local/share/a2a-mailbox/state`, with `umask 077` as the Dockerfile does.
   - `a2a/http.py:28` loads `contract/v1/schema.json` relative to the package, so a clone works as-is. A future wheel must include that file.
3. **Run it as a user service** on `127.0.0.1:8091`: a launchd agent on macOS, a `systemd --user` unit on Linux.
   - macOS (from `man launchctl` and `man launchd.plist` on this Mac):
     - write `~/Library/LaunchAgents/com.a2a-mailbox.server.plist` with `ProgramArguments` (the serve command), `EnvironmentVariables` (`A2A_STATE`), `KeepAlive` true (which implies `RunAtLoad`), and `StandardErrorPath` / `StandardOutPath` under `~/Library/Logs/a2a-mailbox/`;
     - then `launchctl bootstrap gui/$(id -u) <plist>`;
     - re-install: `launchctl bootout gui/$(id -u)/com.a2a-mailbox.server` first;
     - restart: `launchctl kickstart -k gui/$(id -u)/com.a2a-mailbox.server`.
     No admin password is needed for the per-user `gui/<uid>` domain. Not tested live: installing a real agent on Rob's Mac was out of scope for a design pass.
   - `ProgramArguments` needs absolute paths (the `uv` binary and the clone), because launchd doesn't load the user's shell PATH. **Proposal:** `install.sh` resolves `command -v uv` at install time and writes that path in.
   - Linux: `systemctl --user enable --now a2a-mailbox.service`. A server that should keep running after logout also needs `loginctl enable-linger` (not yet verified against docs).
4. **Act as local operator.** Run the existing `a2a.ops init`, `register` and `issue`, writing the token straight to `~/.config/a2a-mailbox/default.token` (0600). Then write `default.json` with the origin. The token never leaves the machine and is never printed.
5. **Install the plugin:**
   - `claude plugin marketplace add rgr4y/a2a-mailbox`, then `claude plugin install a2a-mailbox@a2a-local -y`. Both exit 0 when already done, so re-runs are safe.
   - For Codex: `codex mcp add` with `A2A_PROFILE=default`.
   - Verified 2026-12-08 with Claude Code 2.1.337, in a throwaway `CLAUDE_CONFIG_DIR`, stdin from `/dev/null` (no TTY): `claude plugin marketplace add rgr4y/a2a-mailbox` then `claude plugin install a2a-mailbox@a2a-local` both succeeded, exit 0, **without `-y`**. Re-running install reports "already installed", exit 0. It installed 0.2.1. Keep `-y` anyway: the docs say non-TTY installs can be refused when a marketplace declares a command.
   - `install.sh` must call the real binary (`command claude`). Some users wrap `claude` in a shell function, as Rob's shell snapshot does.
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
| ngrok | account and authtoken | yes, one free `*.ngrok-free.app` dev domain, used automatically by `ngrok http 8091` | free: 20,000 HTTP requests/month, 1 GB/month out, 4,000 requests/min. The browser warning page appears only for browser User-Agents, so the bridge (Python `http.client`) is unaffected |
| localhost.run / Pinggy | none | no, random on the free tier | ssh only, nothing to install |
| Tailscale Funnel | tailnet | yes | ruled out: Rob is dropping Tailscale |
| bore | none | random port | raw TCP, no HTTPS; ruled out |

**Proposal:**
- `install.sh --tunnel` uses a Cloudflare quick tunnel for "try it now". That's no account and one binary (`brew install cloudflared` or the release binary).
- The mailbox API polls and has no SSE, so the SSE limit doesn't matter.
- Problem: the URL changes on every restart, which breaks every joined peer's `default.json`. So the quick tunnel is for demos only. For anything lasting, `--tunnel ngrok` (free stable dev domain) or a named Cloudflare tunnel with the user's own domain.

## Changes this implies in the repo

- **The bridge must accept a production `http://127.0.0.1` origin.** Today plain HTTP is allowed only with `A2A_ALLOW_LOOPBACK_TEST=1`. Loopback plain HTTP is acceptable on a single-user machine.
- **Server:** an `enroll` endpoint, an invites table, an `invite` ops command, and a `serve` wrapper (`ops init` plus gunicorn on loopback) so launchd and systemd units have one command to run.
- **New files:** `install.sh` at the repo root, plus launchd and systemd templates.
- **Plugin:** optional `userConfig` (`origin`, sensitive `token`), so an installer could use `claude plugin install --config` or `claude plugin configure --values-stdin` instead of files. **Proposal:** keep the files. They work for Codex and Grok too, and need no restart.

**ngrok quota note:** hooks poll each bound mailbox on every prompt and session start. 20,000 requests/month is about 650/day across all peers. That's fine for a handful of agents, tight for a busy fleet. **Proposal:** document it, and make ngrok the stable-but-small option.

## Open questions for Rob

1. **One mailbox server per user, or one shared hub everyone joins?** This decides whether host mode is the common path or join mode is.
2. **Is a public tunnel URL acceptable as the security boundary?** That would mean bearer tokens over HTTPS, with no network-level restriction. Without Tailscale, that is the boundary.
3. **Where is `install.sh` served from?** A GitHub raw URL, or the mailbox server itself (`/install.sh`), so the join URL and the installer come from the same place?

## Research status

The loop stopped on 2026-12-08. No major question remains that research alone can answer. Small items for whoever builds this:
- Verify `loginctl enable-linger` for Linux servers that should outlive logout.
- Test the launchd plist live on a spare account.
- Settle invite-code details: length, TTL, rate limit on `/v1/enroll`. These are design calls rather than research.

The three open questions above are Rob's.
