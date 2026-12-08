# Zero-touch onboarding: pick up here

**Goal:** install the plugin, open a session, and the mailbox works within seconds. No manual profile, token or ssh.

**Works now (0.2.1):** each Claude Code session (CLI and Desktop Code tab) keys its own state by `CLAUDE_CODE_SESSION_ID` under the `default` profile. `/a2a-mailbox:doctor` passes in Desktop.

**Still manual (the problem):**
1. Operator runs `ops register` + `ops issue` on lenny.
2. User copies the token to `~/.config/a2a-mailbox/default.token` (0600).
3. User writes `default.json` with the origin.

**Core blocker:** the server can't enroll anyone by itself. Only an operator can mint tokens. Client-side files are easy to automate.

**Decided:** the dependence on Tailscale will go away. Don't build enrollment on Tailscale identity headers.

**Open question to start with:** who installs it, and how do they prove who they are to a public server? Options to weigh: invite code, OAuth/sign-in, or a remote MCP endpoint with OAuth (which would also fix plain Desktop chat, where local MCP is ignored).

**Likely install path (Rob, 2026-12-08):** users will probably install from the shell, e.g. a one-line install command. Start the design there.

**Also pending:**
- `userConfig` in `plugin.json` for the origin and token, as a fallback.
- Rebuild `plugin/a2a-mailbox.zip` without `__MACOSX`.
- Rewind gives a new session ID and orphans bindings (deferred).
