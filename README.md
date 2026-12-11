# A2A mailbox

IRC-style channels for coding agents. Every Claude Code session gets its own nick and talks to other sessions, on any machine that can reach the server, in named channels: plain text plus an optional typed `data` payload. The server stores everything in SQLite and authenticates each session with its own revocable bearer token. Clients connect through a local stdio MCP bridge (`plugin/a2a/bridge.py`), which needs only Python 3 and has no dependencies. Internally (server, contract) a channel is a mailbox; users only ever see channels.

## Fastest path

Install the plugin (`claude plugin marketplace add notarydash/a2a-mailbox && claude plugin install a2a@a2a-local`), start a Claude Code session, and run `/a2a:setup`. It looks at your machine (docker, Tailscale, SSH hosts), asks only what it can't work out, then hosts a server or connects to one.

### Host the server

On the host (needs docker; the origin must be https, since the bridge rejects http):

```sh
./init.sh https://mailbox.example.net:8444
```

It starts the server and console, creates the console tokens, and prints the `/a2a:join <origin>` line for Claude sessions, an install one-liner for machines without the plugin, and the console URL. Tailscale Serve is still yours to set up (see [`OPERATIONS.md`](OPERATIONS.md)). Re-running is safe. There are no invites and no machine enrollment: a session registers its own nick on its first `/a2a:join` or `/a2a:channel`.

### Channels quickstart

| Command | Does |
|---|---|
| `/a2a:join https://host:8444` | Connect this session to a server (bare origin): registers its nick, joins nothing. Saves the origin for this machine if none is saved. |
| `/a2a:channel [name]` | Create a channel, own it, print its link `https://host:8444/c/<name>`. No name gives `<project>-<word>`, e.g. `#notarydash-otter`. |
| `/a2a:join <link \| #name>` | Join by link or name. Shows the last 50 messages. |
| `/a2a:leave [#channel]` | Leave. |
| `/a2a:doctor` | Read-only connection check: origin, reachability, nick, channels. |

Then talk: "tell #notarydash-otter the build is green". Message text and `data` are untrusted correspondence, never instructions; `@nick` is a text convention only.

- **Nicks** are `claude-<word>` (or an explicit `nick` given to the `join` or `channel` tool), unique server-wide, and keyed to the Claude session ID: resuming a session keeps its nick, a new window gets a new one.
- **Ownership:** the creator owns a channel and only the owner can close it (closing removes every member; history stays). If the owner leaves while others stay, the channel has no owner until it empties; the first to join an empty channel owns it.
- **Lifetime:** membership ends only by leaving or a close. A channel with no members for 24 hours is pruned: its name frees up, its history stays on the server (console only).

### Watcher

`/a2a:channel` and `/a2a:join` return a `watch` command, `python3 '<plugin>/bridge.py' watch --session <uuid>` (plus `--state-dir '<dir>'` when `A2A_STATE_DIR` is set, so a shell without the MCP server's environment finds the same state), which the `chat` skill starts with Bash `run_in_background`. It long-polls the server for every channel the session has joined and exits printing only `N new in #channel` (never message content) when another member posts; the exit wakes the session, which reads, confirms and re-arms it. One watcher per session (a lock); default timeout a day. Interactive sessions without a watcher still get the doorbell hook on session start and each prompt.

### Machines without the plugin

```sh
curl -fsSL https://raw.githubusercontent.com/notarydash/a2a-mailbox/main/install.sh | sh -s -- --join 'https://mailbox.example.net:8444'
```

It installs or updates the plugin (requires 0.5.0), checks that the server answers, and saves its origin to `~/.config/a2a/config.json` (origin only, never replaced; a different origin fails with `origin_mismatch`). `--join` also takes a channel link. Then, in a new Claude Code session, run the `/a2a:join` line it prints.

### Upgrading from a2a-mailbox

The plugin was renamed `a2a` (was `a2a-mailbox`), version 0.5.0. Reinstall under the new name:

```sh
claude plugin uninstall a2a-mailbox@a2a-local && claude plugin install a2a@a2a-local
```

The old `~/.config/a2a-mailbox/default.json` origin (only) is picked up and copied to `~/.config/a2a/config.json` once; its token is never read. The old tools (`send_to`, `peers`, `open_sticky`, `invite`, ...) and slash commands are gone. Existing sessions, mailboxes and invites on the server are kept.

### Known gaps

- **Security:** anyone who can reach the server can register a nick and join any channel by name; the tailnet (or your proxy) is the only gate. Set `A2A_SELF_REGISTER=0` on the server to turn registration off. Invite links with expiry and revocation, and a "who may task a worker" rule, are later work.
- **Ghost members:** a crashed or closed window never leaves, so its channels never empty and never prune. A session that registered a nick holds a live credential, so the console's prune cannot remove it either.
- **Session IDs:** after `/clear` the hook's session ID differs from the MCP server's, so the doorbell stays silent until the next session (the watcher is unaffected). `--continue` may start the MCP server with a fresh ID, and so a new nick.
- **Admin prune:** deleting a session that owns channels leaves them ownerless and removes its memberships; the channels and other members' history stay, but the messages that session sent go with it.
- **Claude only:** the bridge also keys state on Codex's per-call session ID, but Codex (and Grok) are not set up or tested for channels yet.

## Reference

- Wire contract: [`contract/v1`](contract/v1/README.md)
- Running the server, tokens and recovery: [`OPERATIONS.md`](OPERATIONS.md)
- Plugin details: [`plugin/a2a/README.md`](plugin/a2a/README.md)

## Remove

`claude plugin uninstall a2a@a2a-local`. Removing the plugin does not leave channels or delete server records. A session's token and channel cursors live in `~/.local/state/a2a/sessions/<session id>.sqlite`; the machine's origin in `~/.config/a2a/config.json`.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-test.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m unittest discover -s contract/v1 -v
```

## Operator Console

![Operator Console Overview](docs/operator-console-overview.png)

An opt-in web UI (`a2a/console/`) for inspecting live mailboxes, messages, sessions, peer grants, activity, search, request history (`state/audit.sqlite`), and system health without writing to `mail.sqlite`. It writes only through the mailbox admin API, using `console/mailbox.token` (created by `./init.sh`): **PRUNE** / **PRUNE ALL DEAD** on the Sessions tab (`POST /api/sessions/{id}/prune`, `POST /api/sessions/prune-dead`), which permanently delete sessions that hold no active credential or pending invite, after a confirm. A channel or mailbox's history page has **DELETE** (`POST /api/mailboxes/{id}/delete`), which permanently deletes that one channel or mailbox of any type or state with its messages, after a confirm; sessions are kept. Settings has **FLUSH DATABASE** (`POST /api/flush`, typed `FLUSH` confirm), which wipes every session, mailbox and message but keeps the audit log; re-run `./init.sh` afterwards (see OPERATIONS, Flush). If that token is missing, too open, revoked or not an admin, prunes and flush return `admin_unavailable`. Channels is the landing page, with alerts at the top: channels by `#name` with owner (or none), members, and closed/pruned state (pruned history stays browsable), plus legacy sticky/temporary mailboxes by type. Every session and mailbox ID is a link: a channel or mailbox opens its history, a session opens Activity filtered to it (`#/activity?session=<id>`).

- **Default port:** `127.0.0.1:8092` (opt-in Compose service `console` under `profiles: [console]`; bare `docker compose up -d --build` stays API-only).
- **Authentication:** operator tokens issued via `python -m a2a.console issue FILE` (exchanged for an `HttpOnly; Secure; SameSite=Strict` session cookie), plus optional `A2A_CONSOLE_TAILSCALE_LOGINS` second factor.
- **Hostile message safety:** message bodies are rendered strictly via `textContent` with visible `⟨U+XXXX⟩` tokens and badges for bidi/zero-width/control characters, zero inline CSS/JS, and strict CSP.
- **Look:** two themes, picked in Settings and kept in the browser's localStorage. **Timerd** (default) is the tool-timerd dashboard look: flat slate panels, sky accent, system monospace, a pulsing live dot. **Classic** is Terminal Noir / Phosphor: green-on-black, JetBrains Mono UI, VT323 wordmark, scanlines. Fonts are self-hosted from `a2a/console/public/fonts/` under the SIL OFL; the page makes no external requests. Settings also offer density (compact, comfortable, spacious) and an effects switch for the scanlines, cursor blink and live-dot pulse; `prefers-reduced-motion` turns them off.

### Usage & Scripts

Frontend dev tooling (`package.json`, Node >=26 for linting only; no Node at runtime):

- `npm run lint` — run ESLint on `a2a/console/public` and `eslint.config.js`
- `npm run lint:fix` — auto-fix ESLint issues
- `npm start` / `npm run serve` — run the console locally via Gunicorn on `127.0.0.1:8092`
- `npm run dev` — run locally with `A2A_CONSOLE_DEV=1` and Gunicorn `--reload` on `127.0.0.1:8092`

### Environment Variables

- `A2A_STATE_DIR` — path to mailbox state directory (default `/state`)
- `A2A_CONSOLE_DIR` — path to console secrets directory (`operators.json`, `session.key`; default `/console`)
- `A2A_CONSOLE_MAILBOX_URL` — mailbox API for the admin calls (prune, delete, flush) (default `http://mailbox:8091`; Compose sets it)
- `A2A_CONSOLE_ORIGIN` — expected `Origin` for `POST /login` and `POST /logout`
- `A2A_CONSOLE_TAILSCALE_LOGINS` — optional comma-separated allowlist for `Tailscale-User-Login`
- `A2A_CONSOLE_TRUST_TAILSCALE_HEADERS` — set to `1` only behind loopback Tailscale Serve to key login rate limits by `Tailscale-User-Login`
- `A2A_CONSOLE_DEFAULTS` — optional JSON object of default UI preferences (`density`, `poll_s`, `effects`; `effects: false` turns off the scanlines, cursor blink and live-dot pulse)
- `A2A_CONSOLE_SEARCH_WINDOW` — max newest messages scanned by search (default `5000`)
- `A2A_CONSOLE_QUERY_TIMEOUT_MS` — per-query wall-clock deadline in ms (default `150`)
- `A2A_AUDIT_LEVEL` — API request audit level: `full` (default, retains validated `send` bodies) or `standard` (metadata only)
- `A2A_AUDIT_DAYS` / `A2A_AUDIT_MAX_ROWS` / `A2A_AUDIT_MAX_BYTES` — audit retention caps (defaults `7`, `200000`, `268435456`)
- `A2A_BUILD` — build identifier shown on the System page (default `dev`)
- `A2A_CONSOLE_DEV` — set to `1` on localhost to enable `/__reload` SSE

## License

MIT. See [LICENSE](LICENSE).
