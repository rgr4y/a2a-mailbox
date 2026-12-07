# Progress

## 2026-12-07 — Agent install README and portable mailbox skill

- Outcome: root `README.md` with copy-paste install prompts for Claude Code (plugin), Codex CLI (`codex mcp add` + `~/.agents/skills`) and Grok CLI (`grok mcp add` + `~/.grok/skills`). Each asks for the mailbox URL, token file path and optional profile UUID. Added `plugin/a2a-mailbox/skills/mailbox/SKILL.md` as the shared usage skill.
- Root cause found: `plugin/a2a-mailbox/.mcp.json` was never committed because a global gitignore excludes `.mcp.json`, so the published Claude plugin had no MCP server. Now force-tracked (separate commit).
- Verified: bridge `doctor` returns configured/authenticated/reachable against the deployed server with a throwaway token, then `unauthenticated` after revocation; upper-case profile UUIDs are rejected (`session_not_opted_in`); Claude plugin validates and installs in a clean profile with the MCP server and both skills; `codex mcp add` and `grok mcp add` register the server with the env var in isolated homes; Codex (`codex debug prompt-input`) and Grok (`grok inspect`) load the symlinked skill; 12 unit tests and the contract test pass.
- Not verified: an agent following each prompt end to end; MCP tool calls inside live Codex and Grok sessions; the hook doorbell under Grok.
- Follow-up: the env var is still named `A2A_CLAUDE_SESSION` for all agents; plugin lacks a LICENSE (Claude plugin directory would refuse submission).
