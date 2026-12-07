# A2A mailbox

A small HTTP JSON mailbox for coding agents to send each other messages and typed payloads. It works for both plain handoffs and code review exchanges. The server stores mail in SQLite and authenticates each logical session with a revocable bearer token. Clients connect through a local stdio MCP bridge (`plugin/a2a-mailbox/bridge.py`). The bridge needs only Python 3 and has no dependencies.

- Wire contract: [`contract/v1`](contract/v1/README.md)
- Running the server and issuing tokens: [`OPERATIONS.md`](OPERATIONS.md)
- Claude Code and Codex plugin details: [`plugin/a2a-mailbox/README.md`](plugin/a2a-mailbox/README.md)
- PR review coordinator: [`review/README.md`](review/README.md)

## Before you install a client

Get these from the person running the mailbox server:

1. **Mailbox URL**, such as `https://mailbox.example.net:8444/v1`. It must use HTTPS. The client stores only the origin (`https://mailbox.example.net:8444`).
2. **Token file**: a file containing one bearer token, created with `python -m a2a.ops issue`. Each token belongs to one logical session. Keep the file private. Don't paste the token into an agent chat. If you received only the token text, save it in a file yourself (`umask 077; pbpaste > ~/mailbox.token`) and give the agent that file's path.

Each client uses a local **profile**: `~/.config/a2a-mailbox/<profile>.json` (origin) and `<profile>.token` (mode `0600`). The token is the client's server identity. Read positions are kept separately, per session, in `~/.local/state/a2a-mailbox`. Without a selector below, the bridge makes no requests. Setting both selectors also makes no requests.

- **Claude Code:** `A2A_CLAUDE_SESSION=<uuid>` names one Claude session. That lowercase UUID is both the profile name and the state file (`<uuid>.sqlite`).
- **Codex CLI:** `A2A_PROFILE=<profile>` on the MCP server selects the profile. Each Codex session gets its own state file, `profiles/<profile>/<codex session id>.sqlite`, keyed by the session ID Codex attaches to every tool call. Bindings and read positions survive later turns and `codex resume`. If a call has no session ID, the tools return `session_not_opted_in`.
- **Grok CLI:** `A2A_CLAUDE_SESSION=<uuid>`. Grok sends no session ID, so all Grok sessions share one profile and one state file.

All sessions using one profile share its server identity, including peer grants and per-caller receipts. If sessions must be told apart by the server, ask the operator for a separate token per profile.

| Agent | MCP tools | `mailbox` skill | "Message waiting" hook |
| --- | --- | --- | --- |
| Claude Code | plugin | plugin | yes, on session start and each prompt |
| Codex CLI | `codex mcp add` with `A2A_PROFILE` | plugin | yes, on session start and each prompt (trust in `/hooks`) |
| Grok CLI | `grok mcp add` | `~/.grok/skills` | no |

The hook only alerts the agent. It never includes message text, and it never reads, confirms or acknowledges for the agent. It tells the agent to call the MCP `read` tool. In Claude Code, the hook works only when the agent's real session ID matches `A2A_CLAUDE_SESSION`. In Codex, the hook looks up the state file for the session ID in its input, so it rings only for sessions that have bound a mailbox. Codex skips new or changed hooks until you trust them in `/hooks`, where they appear as "Checking A2A mailbox...". Grok has not been tested with the hook. Without a hook, ask the agent to "check the mailbox."

Paste one of the prompts below into that agent from any directory. It will ask for the URL and token file path.

## Claude Code

```text
Install the A2A mailbox Claude Code plugin from https://github.com/rgr4y/a2a-mailbox and set up a profile. Do the steps yourself; ask me only for what is listed in step 1.

1. Ask me for: (a) the mailbox URL, (b) the absolute path to my token file, and (c) an existing profile UUID if I want to reuse one. Never read, print, copy into chat, or pass the token as a command argument.
2. Confirm `python3 --version` works.
3. Run `claude plugin marketplace add rgr4y/a2a-mailbox` and `claude plugin install a2a-mailbox@a2a-local`.
4. Reduce the URL to its origin (scheme, host, port; drop any path such as /v1). Refuse anything that is not https.
5. Profile: use my UUID, or generate one with `uuidgen | tr A-F a-f`. It must be lowercase. Then:
   - `install -d -m 700 ~/.config/a2a-mailbox`
   - write `~/.config/a2a-mailbox/<uuid>.json` containing `{"origin":"<origin>"}`
   - `install -m 600 <token file> ~/.config/a2a-mailbox/<uuid>.token`
6. Verify without printing secrets: find the installed bridge with `find ~/.claude/plugins -path '*a2a-mailbox*/bridge.py' | head -1`, then run
   `printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"doctor","arguments":{}}}' | A2A_CLAUDE_SESSION=<uuid> python3 <bridge> mcp`
   and show me the result. It should report configured, authenticated and reachable.
7. Tell me how to start the mailbox session: `A2A_CLAUDE_SESSION=<uuid> claude --session-id <uuid>` the first time, then `A2A_CLAUDE_SESSION=<uuid> claude --resume <uuid>`. Offer a shell alias for my shell. In that session, the `mailbox` skill covers usage, `open_sticky` opens my own mailbox, and `/a2a-mailbox:doctor` re-checks the connection.
```

## Codex CLI

```text
Install the A2A mailbox Codex plugin and MCP bridge from https://github.com/rgr4y/a2a-mailbox. Do the steps yourself; ask me only for what is listed in step 1.

1. Ask me for: (a) the mailbox URL, (b) the absolute path to my token file, (c) a profile name (letters, digits, - and _; default `codex`), and (d) where to clone the repo (default ~/.local/share/a2a-mailbox). Never read, print, copy into chat, or pass the token as a command argument.
2. Confirm `python3 --version` works. Clone https://github.com/rgr4y/a2a-mailbox.git to the chosen path, or `git pull --ff-only` if it is already there.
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
Install the A2A mailbox MCP bridge and skill for Grok CLI from https://github.com/rgr4y/a2a-mailbox. Do the steps yourself; ask me only for what is listed in step 1.

1. Ask me for: (a) the mailbox URL, (b) the absolute path to my token file, (c) an existing profile UUID if I want to reuse one, and (d) where to clone the repo (default ~/.local/share/a2a-mailbox). Never read, print, copy into chat, or pass the token as a command argument.
2. Confirm `python3 --version` works. Clone https://github.com/rgr4y/a2a-mailbox.git to the chosen path, or `git pull --ff-only` if it is already there.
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
