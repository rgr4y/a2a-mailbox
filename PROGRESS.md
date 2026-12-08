# Progress

## 2026-12-07 — Agent install README and portable mailbox skill

- Outcome: root `README.md` with copy-paste install prompts for Claude Code (plugin), Codex CLI (`codex mcp add` + `~/.agents/skills`) and Grok CLI (`grok mcp add` + `~/.grok/skills`). Each asks for the mailbox URL, token file path and optional profile UUID. Added `plugin/a2a-mailbox/skills/mailbox/SKILL.md` as the shared usage skill.
- Root cause found: `plugin/a2a-mailbox/.mcp.json` was never committed because a global gitignore excludes `.mcp.json`, so the published Claude plugin had no MCP server. Now force-tracked (separate commit).
- Verified: bridge `doctor` returns configured/authenticated/reachable against the deployed server with a throwaway token, then `unauthenticated` after revocation; upper-case profile UUIDs are rejected (`session_not_opted_in`); Claude plugin validates and installs in a clean profile with the MCP server and both skills; `codex mcp add` and `grok mcp add` register the server with the env var in isolated homes; Codex (`codex debug prompt-input`) and Grok (`grok inspect`) load the symlinked skill; 12 unit tests and the contract test pass.
- Not verified: an agent following each prompt end to end; MCP tool calls inside live Codex and Grok sessions; the hook doorbell under Grok.
- Follow-up: the env var is still named `A2A_CLAUDE_SESSION` for all agents; plugin lacks a LICENSE (Claude plugin directory would refuse submission).

## 2026-12-07 — Codex per-session state and message-waiting hook

- Outcome: the bridge now separates the profile (origin + token) from per-session state. `A2A_PROFILE` selects a profile for Codex; each Codex session's bindings, cursors and pending batches live in `~/.local/state/a2a-mailbox/profiles/<profile>/<session id>.sqlite`, keyed by `params._meta["x-codex-turn-metadata"].session_id` on every MCP tool call. A missing or non-canonical session ID returns `session_not_opted_in`; setting both `A2A_PROFILE` and `A2A_CLAUDE_SESSION` also opts out. Claude Code (`A2A_CLAUDE_SESSION`) behavior is unchanged. The plugin directory is also a Codex plugin (`.codex-plugin/plugin.json`: hooks + skills); hook handlers carry a `statusMessage` so they are labelled in Codex `/hooks`. Plugin version 0.2.0. README corrected: Codex has hooks, and `A2A_CLAUDE_SESSION` is a Claude session selector, not a general profile.
- Design notes: Codex starts plugin hooks without the MCP server's environment, so the hook finds a Codex session's state by the hook input's `session_id` under each profile directory. The hook only reads local state read-only and emits the fixed nudge; it never returns bodies, advances cursors or acknowledges. No server credentials are minted; Codex sessions sharing a profile share one server identity (documented). Codex registers the plugin's `.mcp.json` server without env; a user-level `codex mcp add mailbox --env A2A_PROFILE=...` overrides it by name.
- Verified (Codex CLI 0.174.0, isolated `CODEX_HOME`, loopback test server): tool-call metadata and hook stdin both carry the same `session_id`; `codex exec` opened and sent to a sticky mailbox, creating one state file named by the session ID; `codex exec resume --last` (new MCP process) injected the fixed nudge as developer context at SessionStart (resume) and UserPromptSubmit; a further resume read and `confirm_read` from the same state file; the next resume got no nudge; a new session saw no bindings and created no state. Both unittest suites pass (13 + 1); `claude plugin validate` passes; gitleaks clean.
- Not verified: Codex hook trust via `/hooks` without `--dangerously-bypass-hook-trust`; a live Claude Code session with the `statusMessage` field; Grok; the `x-codex-turn-metadata` key is undocumented and may change (the bridge fails closed if it does). Older state written by Codex installs that used `A2A_CLAUDE_SESSION` is not migrated.

## 2026-12-07 — Operator console design

- Outcome: design for a read-only operator web console in `docs/superpowers/specs/2026-12-07-operator-console-design.md`. A separate Compose service mounts `state/` read-only, opens SQLite with `mode=ro` and `query_only`, and is served on its own loopback port behind Tailscale Serve. Operator token login with an optional Tailscale login allowlist. Six pages (overview, mailbox, sessions, activity, search, system), compact by default and configurable per browser. Crackware-styled chrome around plain data panes.
- Grounded in: the schema in `a2a/identity.py`, `a2a/registry.py` and `a2a/delivery.py`; the prune loop in `a2a/service.py`; the stdout-only audit log in `a2a/http.py`; the rollback journal on the deployed database; and Tailscale Serve's identity headers (documented, and the operator laptop is untagged).
- Not built and not verified: everything in the design. Decided: live state only, prune loop unchanged; capped, verbose request history (full level includes send bodies, never secrets) in a separate `audit.sqlite` written by the API. Login: operator token plus optional Tailscale allowlist.

## 2026-12-07 — Operator console design review and spec revision

- Outcome: reviewed `6656401` (`docs/superpowers/specs/2026-12-07-operator-console-design.md`) against `e5fa4ae`, recorded six findings in `docs/superpowers/specs/2026-12-07-operator-console-review.md`, and revised the spec before implementation.
- Key spec updates: per-query wall-clock deadline (`set_progress_handler`, 150 ms) and bounded-batch NDJSON export; clarified `audit.sqlite` secret boundary (`full` retains validated `send` bodies which may contain agent-supplied secrets), removed raw `?q=` from console logs, and added `A2A_AUDIT_MAX_BYTES` (256 MiB) with `auto_vacuum=INCREMENTAL`; dropped `/api/changes` for v1 in favor of polling the active view; specified login rate-limit keying behind Tailscale Serve plus a global cap, port-shared cookie scope, `./state:/state:ro` read-trust boundary, and `/console/` in `.gitignore`/`.dockerignore`; made `console` opt-in under `profiles: [console]`; split pre-handoff verification (single shared 100k-message DB contention test + disposable Compose check) from post-approval rollout smoke; defined total ordering `(timestamp, event_kind, native_key)` for Activity keyset pagination.
- Not built and not verified: implementation has not started; nothing pushed or deployed.

## 2026-12-07 — Operator console implementation (`operator-console` branch)

- **Outcome:** Implemented the read-only A2A mailbox operator console and capped request audit store in worktree `~/workspace/a2a-operator-console` (branch `operator-console`, off `operator-console-spec` `51078f0`). Not pushed, not merged, lenny untouched.
- **Commits:**
  - `21ba8e4` — frontend tooling (`package.json`, `eslint.config.js`), vendored SIL OFL fonts (`PressStart2P`, `VT323`), and template-only `a2a/console/public/index.html`.
  - `f93a678` — capped request audit store (`a2a/audit.py`, `state/audit.sqlite`, `A2A_AUDIT_LEVEL=full` default, day/row/byte caps, `a2a/http.py` + `a2a/service.py` hooks, `tests/test_audit.py`).
  - `10cfc6f` — operator token CLI (`python -m a2a.console issue/revoke`), HMAC session cookies, Tailscale allowlist, sliding-window login rate limits, and secret-safe JSON logger (`a2a/console/auth.py`, `a2a/console/log.py`, `a2a/console/__main__.py`, `tests/test_console_auth.py`).
  - `43af19c` — Crackware & Plain themes, 3 densities, hostile badges, sparkline bar levels, and reduced-motion-safe effects (`a2a/console/public/styles.css`).
  - `c71d81a` — read-only SQLite layer (`mode=ro`, `PRAGMA query_only=1`, 150 ms progress-handler deadline), derived queries with bounded scans, batched NDJSON export, and 100k-message contention tests (`a2a/console/db.py`, `a2a/console/queries.py`, `tests/test_console_queries.py`).
  - `3bf8f6f` — console WSGI app, all `/api/*` endpoints (no `/api/changes`), security headers, static serving, and HTTP tests (`a2a/console/app.py`, `tests/test_console_http.py`).
  - `a897e69` — template-cloning frontend (`a2a/console/public/app.js`) with hostile-text `⟨U+XXXX⟩` escaping, depth/length payload bounds, active-view polling, keyboard shortcuts, and opt-in procedural WebAudio chiptune.
  - `d2369ab` — `Dockerfile` `A2A_BUILD` arg, opt-in `compose.yaml` `profiles: [console]`, `.gitignore`/`.dockerignore` updates, and `OPERATIONS.md` + `README.md` docs.
  - Final commit — `tests/test_console_browser.py` (headless Chromium hostile-content E2E + theme/density/reduced-motion screenshots), `docs/operator-console-overview.png`, `README.md` screenshot link, and this `PROGRESS.md` entry.
- **Verification run:**
  - `uv run --with playwright --with-requirements requirements.txt --with-requirements requirements-test.txt python3 -m unittest discover -s tests` (all tests including audit, auth, 100k-msg contention, HTTP, and Chromium hostile-content E2E).
  - `uv run --with-requirements requirements.txt --with-requirements requirements-test.txt python3 -m unittest discover -s contract/v1`.
  - `npm run lint` (0 errors, 0 warnings).
  - Layout greps (`<style|style=|\son[a-z]+=` and `innerHTML|insertAdjacentHTML|createElement` on `a2a/console/public/`) — clean.
  - `docker compose config --services` (API-only `mailbox`) and `docker compose --profile console config --services` (`mailbox` + `console`).
  - Disposable Compose smoke (`a2a-console-test`): verified `/state` is `:ro` inside `console`, `issue`, `POST /login`, `GET /api/overview`, `GET /api/system`, `revoke` → `401`, and full teardown.
  - `gitleaks` scan on commits and working tree.
- **Deferred / human review:**
  - Visual review of `docs/operator-console-overview.png`, Crackware/Plain themes, and fonts (Rob noted he may swap fonts later).
  - Interactive keyboard shortcuts and WebAudio chiptune in a live browser.
  - Review of `OPERATIONS.md` and live deploy/rollout smoke on lenny (deferred until Rob approves).

## 2026-12-07 — Terminal Noir / Phosphor as the only console theme

- **Outcome:** The operator console now has a single theme, Terminal Noir / Phosphor, built from the approved gallery mockup (`a2a-console-gallery/noir/_base.css` + `N2-phosphor.css`) and folded into `:root` tokens without `data-theme` selectors. Crackware and Plain are gone, along with the keygen title bars, the greetz marquee, the ASCII masthead, the theme select and the marquee toggle. The wordmark is now real markup (`h1.wordmark` + `.cursor`). Request status cells carry `data-code` (first digit of `req.status`). Mailbox state cells carry `data-state` (`box.state`), and session status cells carry `data-state` (`active`/`revoked`/`none` from `active_credentials`/`revoked_credentials`). Not pushed.
- **Effects setting kept** as `data-effects="on|off"`. Off stops the cursor blink and hides the scanlines; `prefers-reduced-motion` does the same and also drops transitions. The old `effectsMode` values are gone. Saved prefs and `?view=` overlays are filtered down to known keys, so a stored `theme: "crackware"` is ignored.
- **Fonts:** JetBrains Mono 2.304 Regular/Medium/SemiBold are vendored. They are byte-identical to the v2.304 release zip, and their name tables were checked with fontTools. `OFL-JetBrainsMono.txt` comes from upstream `OFL.txt`. Press Start 2P and its OFL were removed, VT323 was kept, and no external requests are made.
- **Deviations from the mockup:** `--ink-muted` changed from `#46604b` (2.8:1) to `#688e6f` (≥4.5:1 on `--bg-hover`). `h3` uses `--ink-dim` instead of amber. Receipt pills have radius 0. Under reduced motion the cursor shows as a static block (the old CSS hid it).
- **Files:** `a2a/console/public/{styles.css,index.html,app.js,fonts/}`, `a2a/console/app.py` (dropped the `theme`/`marquee` defaults), `README.md`, `tests/test_console_browser.py` (3 densities × 2 motion matrix, JetBrains Mono computed and loaded, 403 row `data-code="4"`, `data-state` matches the state text), `tests/test_console_http.py` (retired default keys are dropped), `docs/operator-console-overview.png`.
- **Verified:** full `tests` discover (86 OK, Chromium E2E included), `contract/v1` (OK), `npm run lint`, both layout greps clean, and `gitleaks detect`. For visuals, the gallery seed was rendered with the old branch + injected mockup and with this branch against the same server data at 1440×900. Login was pixel-identical, and the other pages differed in at most 0.08% of pixels (only the intentional deviations above). A computed-style and box probe showed no layout differences. Shots are in `~/workspace/a2a-console-gallery/phosphor-branch-shots/`.
- **Not verified / follow-up:** no human eyeball review of the new screenshots yet. Interactive hover and keyboard paths, and Safari/Firefox rendering (`-webkit-font-smoothing: none` is macOS Chromium only), were not checked.
