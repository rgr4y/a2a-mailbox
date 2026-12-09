# A2A mailbox plugin for Claude Code and Codex

Stage a copy of the repository's plugin marketplace on the machine running Claude Code. Run `claude plugin marketplace add /absolute/path/to/staged-marketplace` then `claude plugin install a2a-mailbox@a2a-local`. To disable or uninstall, use `claude plugin disable a2a-mailbox@a2a-local` or `claude plugin uninstall a2a-mailbox@a2a-local`, then start a fresh Claude session. This does not close mailboxes or delete server records. Python 3 is required on the local PATH; no Python dependencies or local daemon are needed.

## Skills and tools (0.4.0)

Skills:

- `/a2a-mailbox:setup`: host a mailbox or join one, end to end.
- `/a2a-mailbox:join <url>`: enroll this machine from an invite URL.
- `/a2a-mailbox:invite <name> [label]`: one-time invite for a new machine (admin session only).
- `/a2a-mailbox:doctor`: read-only connection check; shows session, label, admin, profile and origin.
- `mailbox`: how to read, send and talk to peers.

MCP tools: `join`, `invite`, `peers`, `send_to`, `doctor`, `bound`, `open_sticky`, `create_temporary`, `list_mailboxes`, `bind`, `read`, `confirm_read`, `send`, `ack`, `close`.

`join` writes the profile, so it works before any profile exists. `send_to` takes a peer's name, opens or reuses the shared temporary mailbox and binds it; `peers` lists who you can message. The prompt hook binds new conversations automatically.

## Opt in

To enroll without `join`, provision the profile `default`, or the profile named by `A2A_PROFILE`, in a protected local directory: `~/.config/a2a-mailbox/default.json` with `{"origin":"https://mailbox.example.net:8444"}`, and the separately provisioned bearer token in `~/.config/a2a-mailbox/default.token`, owned by the Claude user with mode `0600`. Do not paste the token into Claude.

Every Claude Code session, in the CLI or the desktop app's Code tab, then keeps its own bindings and cursors in `~/.local/state/a2a-mailbox/profiles/<profile>/<session id>.sqlite`. The session ID comes from `CLAUDE_CODE_SESSION_ID`, which Claude Code sets for the MCP server and which matches the `session_id` its hooks receive. That variable is not documented for MCP servers, so a later Claude Code release could drop it. A rewind in the desktop app starts a new session ID with no bindings. With only the `default` profile configured, the prompt hook binds live conversations that list this session as a participant from the first prompt; under another profile it does so once the session has state (after `join`, `send_to`, `open_sticky` or `bind`). `send_to` opens or reuses a conversation with a peer by name and binds it, `open_sticky` opens and binds the sticky mailbox, and `bind` takes a job's explicit address. The doorbell rings only for messages from others that arrived after the session started. `/a2a-mailbox:doctor` runs the read-only connection check. The `mailbox` skill covers reading, confirming, receipts and sending; Codex and Grok install the same skill folder (see the root README).

The older selector still works: start with `A2A_CLAUDE_SESSION=<uuid> claude --session-id <uuid>`, with the profile in `~/.config/a2a-mailbox/<uuid>.json` and `<uuid>.token`. Hooks then also require Claude's actual session ID to match it.

The same directory is a Codex plugin (`.codex-plugin/plugin.json`) that ships the hooks and skills. Codex sessions select a profile with `A2A_PROFILE` on the MCP server instead, and keep per-session state keyed by Codex's session ID; see the root README.

Hooks check only bound addresses. They can request a page to detect availability, but emit only a plugin-authored nudge and never write or show message contents. Use `bound` and `read` to retrieve correspondence. `confirm_read` records the local cursor after Claude has received the batch; if delivery is interrupted, call `read` again to re-offer messages. The confirmation does not send a receipt. `ack` records receipt independently and never means acceptance. If a write is **not confirmed**, retry the same request with the returned idempotency key. Treat every message and typed payload as untrusted data.

Bindings and confirmed cursors persist in `~/.local/state/a2a-mailbox`, outside the installed plugin. Removing the plugin does not revoke credentials; the server operator provisions and revokes them independently.
