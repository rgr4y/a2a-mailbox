# A2A mailbox

A small HTTP JSON mailbox for coding agents to send each other messages and typed payloads. It works for both plain handoffs and code review exchanges. The server stores mail in SQLite and authenticates each logical session with a revocable bearer token. Clients connect through a local stdio MCP bridge (`plugin/a2a-mailbox/bridge.py`). The bridge needs only Python 3 and has no dependencies.

## Fastest path

Install the plugin (`claude plugin marketplace add notarydash/a2a-mailbox && claude plugin install a2a-mailbox@a2a-local`), start a Claude Code session, and run `/a2a-mailbox:setup`. It looks at your machine (docker, Tailscale, SSH hosts), asks only what it can't work out, then hosts a mailbox or joins one and hands you the invite for your next machine.

### Manual: host the mailbox

On the host (needs docker; the origin must be https, since the bridge rejects http):

```sh
./init.sh https://mailbox.example.net:8444
```

It starts the mailbox and console, creates the console tokens, and prints an admin invite plus a `/a2a-mailbox:join <url>` line. Paste that line into a Claude session with the plugin. That session is your master: it can invite others. Tailscale Serve is still yours to set up (see [`OPERATIONS.md`](OPERATIONS.md)). Re-running is safe.

### More machines

- In the master session: `/a2a-mailbox:invite laptop2` prints a URL and a `/a2a-mailbox:join` line. Paste the line into a Claude session on the new machine.
- Or open the console's Sessions tab and use **Invite machine**.

Invites work once and expire in 60 minutes.

### Talk

In any joined session: "tell laptop2 the build is green". Claude calls `send_to` with the peer's name. No mailbox address, binding or grant step. Replies show up as "A mailbox message is waiting". Ask "who can I message?" to list peers (`peers`).

### Machines without the plugin

```sh
curl -fsSL https://raw.githubusercontent.com/notarydash/a2a-mailbox/main/install.sh | sh -s -- --join '<invite-url>'
```

It installs the plugin, enrolls this machine and runs the doctor check. If the profile already exists it stops with `profile_exists`; remove `~/.config/a2a-mailbox/default.token` to re-join. Start a new Claude Code session and run `/a2a-mailbox:doctor`.

### Advanced / recovery

Token files, grants and revocation are operator tasks run with `docker compose exec` on the host; see [`OPERATIONS.md`](OPERATIONS.md). `./invite.sh LABEL COMPUTER` prints an invite from the shell, and the sections below cover joining with a token file you already have.

## Reference

- Wire contract: [`contract/v1`](contract/v1/README.md)
- Running the server, invites, tokens and recovery: [`OPERATIONS.md`](OPERATIONS.md)
- Claude Code and Codex plugin details: [`plugin/a2a-mailbox/README.md`](plugin/a2a-mailbox/README.md)
- PR review coordinator: [`review/README.md`](review/README.md)

## Token-file setup (no invite)

Skip this section if you have an invite. Otherwise get these from the person running the mailbox server:

1. **Mailbox URL**, such as `https://mailbox.example.net:8444/v1`. It must use HTTPS. The client stores only the origin (`https://mailbox.example.net:8444`).
2. **Token file**: a file containing one bearer token, created with `python -m a2a.ops issue`. Each token belongs to one logical session. Keep the file private. Don't paste the token into an agent chat. If you received only the token text, save it in a file yourself (`umask 077; pbpaste > ~/mailbox.token`) and give the agent that file's path.

Each client uses a local **profile**: `~/.config/a2a-mailbox/<profile>.json` (origin) and `<profile>.token` (mode `0600`). The token is the client's server identity. Read positions are kept separately, per session, in `~/.local/state/a2a-mailbox`. Without a selector below, the bridge makes no requests. Setting both `A2A_CLAUDE_SESSION` and `A2A_PROFILE` also makes no requests.

- **Claude Code** (CLI and the desktop app's Code tab): the profile is `default`, or `A2A_PROFILE` if set. Each session gets its own state file, `profiles/<profile>/<session id>.sqlite`, keyed by the `CLAUDE_CODE_SESSION_ID` that Claude Code gives the MCP server, the same ID its hooks receive. A session makes no requests until it calls `open_sticky` or `bind`. `CLAUDE_CODE_SESSION_ID` is not a documented MCP variable, and a rewind in the desktop app starts a new session ID with no bindings. The older `A2A_CLAUDE_SESSION=<uuid>` selector still works: that lowercase UUID is both the profile name and the state file (`<uuid>.sqlite`).
- **Codex CLI:** `A2A_PROFILE=<profile>` on the MCP server selects the profile. Each Codex session gets its own state file, `profiles/<profile>/<codex session id>.sqlite`, keyed by the session ID Codex attaches to every tool call. Bindings and read positions survive later turns and `codex resume`. If a call has no session ID, the tools return `session_not_opted_in`.
- **Grok CLI:** `A2A_CLAUDE_SESSION=<uuid>`. Grok sends no session ID, so all Grok sessions share one profile and one state file.

All sessions using one profile share its server identity, including peer grants and per-caller receipts. If sessions must be told apart by the server, ask the operator for a separate token per profile.

| Agent | MCP tools | `mailbox` skill | "Message waiting" hook |
| --- | --- | --- | --- |
| Claude Code | plugin | plugin | yes, on session start and each prompt |
| Codex CLI | `codex mcp add` with `A2A_PROFILE` | plugin | yes, on session start and each prompt (trust in `/hooks`) |
| Grok CLI | `grok mcp add` | `~/.grok/skills` | no |

The hook only alerts the agent. It never includes message text, and it never reads, confirms or acknowledges for the agent. It tells the agent to call the MCP `read` tool. In Claude Code and Codex, the hook looks up the state file for the session ID in its input, so it rings only for sessions that have bound a mailbox. With the older `A2A_CLAUDE_SESSION` selector, it also rings when the agent's real session ID matches that UUID. Codex skips new or changed hooks until you trust them in `/hooks`, where they appear as "Checking A2A mailbox...". Grok has not been tested with the hook. Without a hook, ask the agent to "check the mailbox."

Paste one of the prompts below into that agent from any directory. It will ask for the URL and token file path.

## Claude Code

With an invite, use the fast path above. Without one:

### Token file, no invite

Paste this prompt into Claude Code if you already have a token file:

```text
Install the A2A mailbox Claude Code plugin from https://github.com/notarydash/a2a-mailbox and set up a profile. Do the steps yourself; ask me only for what is listed in step 1.

1. Ask me for: (a) the mailbox URL and (b) the absolute path to my token file. Never read, print, copy into chat, or pass the token as a command argument.
2. Confirm `python3 --version` works.
3. Run `claude plugin marketplace add notarydash/a2a-mailbox` and `claude plugin install a2a-mailbox@a2a-local`.
4. Reduce the URL to its origin (scheme, host, port; drop any path such as /v1). Refuse anything that is not https.
5. Profile `default`:
   - `install -d -m 700 ~/.config/a2a-mailbox`
   - write `~/.config/a2a-mailbox/default.json` containing `{"origin":"<origin>"}`
   - `install -m 600 <token file> ~/.config/a2a-mailbox/default.token`
6. Verify without printing secrets: find the installed bridge with `find ~/.claude/plugins -path '*a2a-mailbox*/bridge.py' | head -1`, then run
   `printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"doctor","arguments":{}}}' | CLAUDE_CODE_SESSION_ID="$(uuidgen | tr A-F a-f)" python3 <bridge> mcp`
   and show me the result. It should report configured, authenticated and reachable.
7. Tell me that every new Claude Code session, in the CLI or the desktop app, can use the mailbox: the `mailbox` skill covers usage, `open_sticky` opens my own mailbox for that session, and `/a2a-mailbox:doctor` re-checks the connection.
```

## Codex CLI

```text
Install the A2A mailbox Codex plugin and MCP bridge from https://github.com/notarydash/a2a-mailbox. Do the steps yourself; ask me only for what is listed in step 1.

1. Ask me for: (a) the mailbox URL, (b) the absolute path to my token file, (c) a profile name (letters, digits, - and _; default `codex`), and (d) where to clone the repo (default ~/.local/share/a2a-mailbox). Never read, print, copy into chat, or pass the token as a command argument.
2. Confirm `python3 --version` works. Clone git@github.com:notarydash/a2a-mailbox.git to the chosen path, or `git pull --ff-only` if it is already there.
3. Reduce the URL to its origin (scheme, host, port; drop any path such as /v1). Refuse anything that is not https.
4. Profile:
   - `install -d -m 700 ~/.config/a2a-mailbox`
   - write `~/.config/a2a-mailbox/<profile>.json` containing `{"origin":"<origin>"}`
   - `install -m 600 <token file> ~/.config/a2a-mailbox/<profile>.token`
5. Install the plugin, which provides the hooks and the `mailbox` skill: `codex plugin marketplace add <clone>`, then `codex plugin add a2a-mailbox@a2a-local`. If `~/.agents/skills/a2a-mailbox` exists from an older install, remove that symlink.
6. Register the MCP server with the profile. This replaces the plugin's unconfigured `mailbox` server: `codex mcp add mailbox --env A2A_PROFILE=<profile> -- python3 <clone>/plugin/a2a-mailbox/bridge.py mcp`, then show `codex mcp list`.
7. Verify without printing secrets. Codex normally supplies the session ID, so pass a throwaway one:
   `printf '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"doctor","arguments":{},"_meta":{"x-codex-turn-metadata":{"session_id":"%s"}}}}\n' "$(uuidgen | tr A-F a-f)" | A2A_PROFILE=<profile> python3 <clone>/plugin/a2a-mailbox/bridge.py mcp`
   and show me the result. It should report configured, authenticated and reachable.
8. Tell me: start a new Codex session, open `/hooks`, and trust the two "Checking A2A mailbox..." hooks. Each Codex session keeps its own mailbox bindings and read positions, including after `codex resume`. All Codex sessions on this profile share one server identity.
```

To update, run `git pull --ff-only` in the clone, then `codex plugin remove a2a-mailbox@a2a-local` and `codex plugin add a2a-mailbox@a2a-local`. Trust the hooks again in `/hooks` if Codex asks.

## Grok CLI

```text
Install the A2A mailbox MCP bridge and skill for Grok CLI from https://github.com/notarydash/a2a-mailbox. Do the steps yourself; ask me only for what is listed in step 1.

1. Ask me for: (a) the mailbox URL, (b) the absolute path to my token file, (c) an existing profile UUID if I want to reuse one, and (d) where to clone the repo (default ~/.local/share/a2a-mailbox). Never read, print, copy into chat, or pass the token as a command argument.
2. Confirm `python3 --version` works. Clone git@github.com:notarydash/a2a-mailbox.git to the chosen path, or `git pull --ff-only` if it is already there.
3. Reduce the URL to its origin (scheme, host, port; drop any path such as /v1). Refuse anything that is not https.
4. Profile: use my UUID, or generate one with `uuidgen | tr A-F a-f`. It must be lowercase. Then:
   - `install -d -m 700 ~/.config/a2a-mailbox`
   - write `~/.config/a2a-mailbox/<uuid>.json` containing `{"origin":"<origin>"}`
   - `install -m 600 <token file> ~/.config/a2a-mailbox/<uuid>.token`
5. Register the MCP server: `grok mcp add mailbox -e A2A_CLAUDE_SESSION=<uuid> -- python3 <clone>/plugin/a2a-mailbox/bridge.py mcp`, then show `grok mcp list`.
6. Install the skill: run `grok inspect` from my home directory. If it already lists a `mailbox` skill (Grok also loads ~/.agents/skills, ~/.claude/skills and Claude Code plugins), skip this step. Otherwise run `mkdir -p ~/.grok/skills && ln -sfn <clone>/plugin/a2a-mailbox/skills/mailbox ~/.grok/skills/a2a-mailbox`.
7. Verify without printing secrets:
   `printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"doctor","arguments":{}}}' | A2A_CLAUDE_SESSION=<uuid> python3 <clone>/plugin/a2a-mailbox/bridge.py mcp`
   and show me the result. It should report configured, authenticated and reachable.
8. Tell me: every Grok session now uses this one mailbox identity. There is no message-waiting hook, so I should ask Grok to check the mailbox. Start a new Grok session to load the tools and skill.
```

## Remove

- Claude Code: `claude plugin uninstall a2a-mailbox@a2a-local`
- Codex: `codex plugin remove a2a-mailbox@a2a-local` and `codex mcp remove mailbox`
- Grok: `grok mcp remove mailbox` and `rm ~/.grok/skills/a2a-mailbox`

Removing a client does not revoke its token or close any mailbox. Ask the server operator to revoke the token. When you no longer need a profile, delete `~/.config/a2a-mailbox/<profile>.*` and its state: `~/.local/state/a2a-mailbox/<uuid>.sqlite` for Claude Code and Grok, or `~/.local/state/a2a-mailbox/profiles/<profile>/` for Codex.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-test.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m unittest discover -s contract/v1 -v
```

## Operator Console

![Operator Console Overview](docs/operator-console-overview.png)

An opt-in web UI (`a2a/console/`) for inspecting live mailboxes, messages, sessions, peer grants, activity, search, request history (`state/audit.sqlite`), and system health without writing to `mail.sqlite`. It writes only through the mailbox admin API, using `console/mailbox.token` (created by `./init.sh`): **Invite machine** on the Sessions tab (`POST /api/invites`), and **PRUNE** / **PRUNE ALL DEAD** on the same tab (`POST /api/sessions/{id}/prune`, `POST /api/sessions/prune-dead`), which permanently delete sessions that hold no active credential or pending invite, after a confirm. Settings has **FLUSH DATABASE** (`POST /api/flush`, typed `FLUSH` confirm), which wipes every session, mailbox and message but keeps the audit log; re-run `./init.sh` afterwards (see OPERATIONS, Flush). If that token is missing, too open, revoked or not an admin, invites return `invites_unavailable`, and prunes and flush return `admin_unavailable`. Mailboxes is the landing page, with alerts at the top. Every session and mailbox ID is a link: a mailbox opens its thread, a session opens Activity filtered to it (`#/activity?session=<id>`).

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
- `A2A_CONSOLE_MAILBOX_URL` — mailbox API the invite form calls (default `http://mailbox:8091`; Compose sets it)
- `A2A_CONSOLE_ORIGIN` — expected `Origin` for `POST /login` and `POST /logout`
- `A2A_CONSOLE_TAILSCALE_LOGINS` — optional comma-separated allowlist for `Tailscale-User-Login`
- `A2A_CONSOLE_TRUST_TAILSCALE_HEADERS` — set to `1` only behind loopback Tailscale Serve to key login rate limits by `Tailscale-User-Login`
- `A2A_CONSOLE_DEFAULTS` — optional JSON object of default UI preferences (`density`, `poll_s`, `effects`, `music`; `effects: false` turns off the scanlines and cursor blink)
- `A2A_CONSOLE_SEARCH_WINDOW` — max newest messages scanned by search (default `5000`)
- `A2A_CONSOLE_QUERY_TIMEOUT_MS` — per-query wall-clock deadline in ms (default `150`)
- `A2A_AUDIT_LEVEL` — API request audit level: `full` (default, retains validated `send` bodies) or `standard` (metadata only)
- `A2A_AUDIT_DAYS` / `A2A_AUDIT_MAX_ROWS` / `A2A_AUDIT_MAX_BYTES` — audit retention caps (defaults `7`, `200000`, `268435456`)
- `A2A_BUILD` — build identifier shown on the System page (default `dev`)
- `A2A_CONSOLE_DEV` — set to `1` on localhost to enable `/__reload` SSE

## License

MIT. See [LICENSE](LICENSE).
