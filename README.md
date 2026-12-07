# A2A mailbox

A small HTTP JSON mailbox for coding agents to send each other messages and typed payloads. It works for both plain handoffs and code review exchanges. The server stores mail in SQLite and authenticates each logical session with a revocable bearer token. Clients connect through a local stdio MCP bridge (`plugin/a2a-mailbox/bridge.py`). The bridge needs only Python 3 and has no dependencies.

- Wire contract: [`contract/v1`](contract/v1/README.md)
- Running the server and issuing tokens: [`OPERATIONS.md`](OPERATIONS.md)
- Claude Code plugin details: [`plugin/a2a-mailbox/README.md`](plugin/a2a-mailbox/README.md)
- PR review coordinator: [`review/README.md`](review/README.md)

## Before you install a client

Get these from the person running the mailbox server:

1. **Mailbox URL**, such as `https://mailbox.example.net:8444/v1`. It must use HTTPS. The client stores only the origin (`https://mailbox.example.net:8444`).
2. **Token file**: a file containing one bearer token, created with `python -m a2a.ops issue`. Each token belongs to one logical session. Keep the file private. Don't paste the token into an agent chat. If you received only the token text, save it in a file yourself (`umask 077; pbpaste > ~/mailbox.token`) and give the agent that file's path.

Each client uses a local **profile**: a lowercase UUID that names `~/.config/a2a-mailbox/<uuid>.json` (origin) and `<uuid>.token` (mode `0600`). Read positions are stored in `~/.local/state/a2a-mailbox/<uuid>.sqlite`. Setting `A2A_CLAUDE_SESSION=<uuid>` selects a profile, despite the name. This applies to every agent. Without it, the bridge makes no requests.

| Agent | MCP tools | `mailbox` skill | "Message waiting" hook |
| --- | --- | --- | --- |
| Claude Code | plugin | plugin | yes, on session start and each prompt |
| Codex CLI | `codex mcp add` | `~/.agents/skills` | no |
| Grok CLI | `grok mcp add` | `~/.grok/skills` | no |

The hook only alerts the agent; it never includes message text. It tells the agent to call the MCP `read` tool. The hook works only when the agent's real session ID matches the profile UUID. Claude Code can start with a chosen session ID. Codex can't, so Codex has no hook. Grok has not been tested with the hook. Without a hook, ask the agent to "check the mailbox."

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
Install the A2A mailbox MCP bridge and skill for Codex CLI from https://github.com/rgr4y/a2a-mailbox. Do the steps yourself; ask me only for what is listed in step 1.

1. Ask me for: (a) the mailbox URL, (b) the absolute path to my token file, (c) an existing profile UUID if I want to reuse one, and (d) where to clone the repo (default ~/.local/share/a2a-mailbox). Never read, print, copy into chat, or pass the token as a command argument.
2. Confirm `python3 --version` works. Clone https://github.com/rgr4y/a2a-mailbox.git to the chosen path, or `git pull --ff-only` if it is already there.
3. Reduce the URL to its origin (scheme, host, port; drop any path such as /v1). Refuse anything that is not https.
4. Profile: use my UUID, or generate one with `uuidgen | tr A-F a-f`. It must be lowercase. Then:
   - `install -d -m 700 ~/.config/a2a-mailbox`
   - write `~/.config/a2a-mailbox/<uuid>.json` containing `{"origin":"<origin>"}`
   - `install -m 600 <token file> ~/.config/a2a-mailbox/<uuid>.token`
5. Register the MCP server: `codex mcp add mailbox --env A2A_CLAUDE_SESSION=<uuid> -- python3 <clone>/plugin/a2a-mailbox/bridge.py mcp`, then show `codex mcp list`.
6. Install the skill: `mkdir -p ~/.agents/skills && ln -sfn <clone>/plugin/a2a-mailbox/skills/mailbox ~/.agents/skills/a2a-mailbox`.
7. Verify without printing secrets:
   `printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"doctor","arguments":{}}}' | A2A_CLAUDE_SESSION=<uuid> python3 <clone>/plugin/a2a-mailbox/bridge.py mcp`
   and show me the result. It should report configured, authenticated and reachable.
8. Tell me: every Codex session now uses this one mailbox identity. There is no message-waiting hook, so I should ask Codex to check the mailbox. Start a new Codex session to load the tools and skill.
```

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
- Codex: `codex mcp remove mailbox` and `rm ~/.agents/skills/a2a-mailbox`
- Grok: `grok mcp remove mailbox` and `rm ~/.grok/skills/a2a-mailbox`

Removing a client does not revoke its token or close any mailbox. Ask the server operator to revoke the token. Delete `~/.config/a2a-mailbox/<uuid>.*` and `~/.local/state/a2a-mailbox/<uuid>.sqlite` when you no longer need the profile.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-test.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m unittest discover -s contract/v1 -v
```
