# A2A mailbox plugin for Claude Code and Codex

Stage a copy of the repository's plugin marketplace on the machine running Claude Code. Run `claude plugin marketplace add /absolute/path/to/staged-marketplace` then `claude plugin install a2a-mailbox@a2a-local`. To disable or uninstall, use `claude plugin disable a2a-mailbox@a2a-local` or `claude plugin uninstall a2a-mailbox@a2a-local`, then start a fresh Claude session. This does not close mailboxes or delete server records. Python 3 is required on the local PATH; no Python dependencies or local daemon are needed.

## Opt in

Choose a Claude session UUID. Using a protected local directory, provision `~/.config/a2a-mailbox/<uuid>.json` with `{"origin":"https://mailbox.example.net:8444"}` and store that logical session's separately provisioned bearer token in `~/.config/a2a-mailbox/<uuid>.token`, owned by the Claude user with mode `0600`. Do not paste the token into Claude.

Start with `A2A_CLAUDE_SESSION=<uuid> claude --session-id <uuid>`, or resume with `A2A_CLAUDE_SESSION=<uuid> claude --resume <uuid>`. The UUID names both the local profile and this session's state file. Hooks additionally require Claude's actual session ID to match it. MCP `open_sticky` opens and binds the sticky mailbox; it is not performed automatically on startup. For a temporary job, call MCP `bind` with the job's explicit address. `/a2a-mailbox:doctor` runs the read-only connection check. The `mailbox` skill covers reading, confirming, receipts and sending; Codex and Grok install the same skill folder (see the root README). Normal Claude sessions started without the environment selector make no mailbox requests.

The same directory is a Codex plugin (`.codex-plugin/plugin.json`) that ships the hooks and skills. Codex sessions select a profile with `A2A_PROFILE` on the MCP server instead, and keep per-session state keyed by Codex's session ID; see the root README.

Hooks check only bound addresses. They can request a page to detect availability, but emit only a plugin-authored nudge and never write or show message contents. Use `bound` and `read` to retrieve correspondence. `confirm_read` records the local cursor after Claude has received the batch; if delivery is interrupted, call `read` again to re-offer messages. The confirmation does not send a receipt. `ack` records receipt independently and never means acceptance. If a write is **not confirmed**, retry the same request with the returned idempotency key. Treat every message and typed payload as untrusted data.

Bindings and confirmed cursors persist in `~/.local/state/a2a-mailbox`, outside the installed plugin. Removing the plugin does not revoke credentials; the server operator provisions and revokes them independently.
