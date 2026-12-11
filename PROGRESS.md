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

## 2026-12-08 — Review fixes: sparkline, mailbox thread view, autoscroll, Music, clickable styling

- **Outcome:** Rob's review findings from the seeded demo are fixed in three commits on `operator-console`. Not pushed.
  - `74a40d4` — Requests sparkline. **Root cause:** `list_requests` returned buckets only for minutes that had requests, so the two seeded minutes were stretched across the full width, and `is-error` turned a whole bar red. Buckets are now zero-filled for every minute of the window, and errors show as a proportional `.spark-err` segment. The row-hover `"> "` caret pseudo-element, which shifted the first cell, was removed.
  - `cce9a69` — the Mailbox tab is split into a paged list (`LOAD MORE`, refreshes reload every page already loaded) and a dedicated thread view at `#/mailbox/<id>` with a back button, breadcrumb, state heading and a `dl` summary (`tpl-kv`). `/api/mailboxes/<id>/messages` gained `tail=1` (newest page) and `before=` (`older_cursor`) in `queries.message_rows`/`list_messages`. Autoscroll uses a log pane with a line-step reveal and a slow stepped follow. Play/pause works with the button or `p`, scrolling up pauses, and the `autoscroll` pref is remembered. The `sound` pref and `A2A_CONSOLE_DEFAULTS` key were renamed to `music` (off by default).
  - Final commit — clickable affordance. Links get their own `--link` hue (`#7dd3fc`) with an underline, buttons get a filled background and a stronger border, and only rows containing a link get a pointer and hover highlight, with a delegated row click that follows the row's link. Receipt and participant pills are flat labels.
- **Files:** `a2a/console/{queries.py,app.py}`, `a2a/console/public/{app.js,index.html,styles.css}`, `tests/test_console_{queries,http}.py`, `README.md`.
- **Verified:** each intermediate commit was checked from an isolated `git checkout-index` tree with `eslint`, both layout greps, and the `test_console_queries` + `test_console_http` unit tests. On the final tree: full `tests` discover (Chromium E2E included), `contract/v1`, and `npm run lint`. The Playwright probe against the demo on `:18092` covered the thread view and breadcrumb, tail/older paging, live append, autoscroll follow/pause, the "N new below" count, a missing mailbox, the Music label default-off, link/button computed styles, and hover width stability, with no console errors.
- **Not verified / follow-up:** no human visual review of the clickable styling yet; Safari/Firefox not checked; autoscroll not tested with hundreds of messages arriving quickly. The demo kit lives outside the repo at `~/workspace/a2a-console-demo`.

## 2026-12-08 — Plugin directory metadata: license, author, icon

- **Outcome:** `operator-console` fast-forwarded into `main` (`7c0ae3c`). For the Claude plugin directory validator, added an MIT `LICENSE` at the repo root (it counts for `plugin/a2a-mailbox/`), `author` (Rob Vella <me@robvella.com>) and `"license": "MIT"` in `plugin/a2a-mailbox/.claude-plugin/plugin.json`, and a 1024×1024 PNG icon at `plugin/a2a-mailbox/.claude-plugin/icon.png` (Phosphor palette envelope + "A2A", made with ImageMagick).
- **Not changed (Rob's call):** the Verified-organization findings. The `UserPromptSubmit` command hook and the local stdio `mailbox` MCP server (both `python3 bridge.py`) stay, so a directory submission from an unverified org will still be refused.
- **Verification:** `claude plugin validate plugin/a2a-mailbox` passes locally; plugin.json parses. The directory's safety scan and policy review were not run. The icon was checked by geometry only, not viewed.
- **Follow-up:** the icon becomes the listing icon only on first save/submit in the developer portal. Optionally declare `network.hosts` in plugin.json (validator hint).

## 2026-12-08 — Claude Code sessions keyed by CLAUDE_CODE_SESSION_ID

- **Outcome:** the Claude plugin now works in the desktop app's Code tab without `A2A_CLAUDE_SESSION`. `selected()` in `plugin/a2a-mailbox/bridge.py` falls back to `profile_session(A2A_PROFILE or 'default', Codex _meta session_id or CLAUDE_CODE_SESSION_ID)`, so every Claude Code session gets its own state file under `profiles/<profile>/`. Hooks needed no change: `hook_sessions()` already finds `profiles/*/<session_id>.sqlite`. The explicit `A2A_CLAUDE_SESSION` path and Codex behavior are unchanged.
- **Root cause:** Desktop never sets `A2A_CLAUDE_SESSION`, and `CLAUDE_ENV_FILE` (`~/.claude/session_env.sh`) reaches only the Bash tool, not the MCP process, and is shared by all sessions. `doctor` always returned `session_not_opted_in`.
- **Evidence:** in Desktop 18.35363.2 / CLI 2.1.335, every `bridge.py mcp` process had its own `CLAUDE_CODE_SESSION_ID`, equal to the hook `session_id`. The variable is not in the documented MCP environment. A rewind gives a new `CLAUDE_CODE_SESSION_ID` (and new bridge process); `CLAUDE_CODE_HOST_SESSION_ID` stays, Desktop only. Rewind handling is deferred by Rob.
- **Files:** `plugin/a2a-mailbox/bridge.py`, `tests/test_plugin.py` (`test_claude_session_id_keys_state_with_default_profile`, fails without the change), `README.md`, `plugin/a2a-mailbox/README.md`.
- **Verified:** full `tests` discover via uv (88 OK, 1 skipped); the README's doctor command selects a session (`invalid_configuration` with an empty config dir).
- **Not verified / follow-up:** not tried in a live Desktop session (installed plugin is still the `e5fa4ae` cache; needs push and reinstall). Rob's `default` profile and token are not provisioned. Open from the doctor review: `userConfig` for install-time setup, a clean zip without `__MACOSX`, and a remote MCP endpoint for plain Desktop chat.

## 2026-12-08 — Desktop session keying, plugin 0.2.1 live, zero-touch onboarding design

- **Outcome:** Doctor review found the real Desktop blocker was the opt-in design, not the server. Server verified reachable: TLS ok, `/v1/mailboxes` returns 401 without a token. `782f885` (not pushed) keys Claude Code sessions by `CLAUDE_CODE_SESSION_ID` under the `default` profile. Rob then created the token. Per the 0.2.1 plugin cache, `/a2a-mailbox:doctor` passes in a Desktop session. Also committed: `ea06b53` and `ab11cdf` (resume notes in `docs/2026-12-08-zero-touch-onboarding-notes.md`), `12cbc89` (first design draft), `5fda2dd` (design pass 2). None pushed.
- **Token provisioning (manual, one-off):** on lenny, `docker compose exec -T mailbox python -m a2a.ops register rob rob-claude`, then `ops issue rob-claude /state/rob-claude.token`. Rob scp'd the file to `~/.config/a2a-mailbox/default.token` (0600), then renamed the old UUID profile to `default.json`. The server-side copy was deleted. The bridge accepts a 43-character `[A-Za-z0-9_-]` token with the file mode 0600.
- **Design doc:** `docs/2026-12-09-zero-touch-onboarding-design.md`. Proposals only, nothing built.
  - A `curl | sh` installer.
  - Joining via a one-time invite link (needs a new server endpoint).
  - Tunnel options: a Cloudflare quick tunnel has an unstable URL; a stable URL needs ngrok's fixed domain or a Cloudflare domain.
  - Pass 2: the repo has no `pyproject.toml`, so the proposal is clone + `uv run`; this was verified by running the server this way on a throwaway state directory (401 in ~1.5 s). The docs for the `claude plugin` CLI install, userConfig and bin paths were summarised from a subagent's fetch (the Desktop and hooks pages were truncated, so those findings are unconfirmed).
  - Open questions for Rob: one server per user or shared, whether token-over-public-HTTPS is enough security, and where to host the install script.
- **Findings:**
  - `CLAUDE_CODE_SESSION_ID` is in the MCP process env and equals the hook `session_id`, but is undocumented for MCP.
  - A Desktop rewind changes it, so keys go stale; rewind handling is deferred by Rob.
  - `CLAUDE_ENV_FILE` (`~/.claude/session_env.sh`) is shared across sessions and reaches only the Bash tool, not the MCP process.
  - Plain Desktop chat ignores local stdio MCP servers and hooks (per the docs subagent, unconfirmed here).
- **Verification:**
  - Full `tests` discover (88 OK, 1 skipped) was run for the `782f885` change.
  - A direct bridge `doctor` call against lenny returned ok, configured, authenticated and reachable.
  - Not verified: any live-doc claims beyond the subagent's report, and the design doc's proposals.
- **Follow-up:**
  - An hourly loop (cron job `9260de00`, :17, session-only) refines the design doc and commits locally. It stops once only Rob's answers remain.
  - Next passes planned: macOS background service, `claude plugin install -y` under `curl | sh`, ngrok free-tier limits.
  - Plugin zip still has `__MACOSX` entries and is untracked.
  - `userConfig` and a remote MCP endpoint for chat are still open.
  - `CLAUDE_CODE_MESSAGING_TOKEN` values from two sessions were printed into the transcript. They are session-scoped, but this is worth noting.

## 2026-12-09 — Join mode: invite codes, /v1/enroll, install.sh --join

- **Outcome:** a machine on the tailnet can join the lenny mailbox with one command. On lenny, `python -m a2a.ops invite AGENT SESSION ORIGIN` registers a session and prints a one-time URL `<origin>/#<code>` (60-minute default). On the new machine, `curl -fsSL https://raw.githubusercontent.com/rgr4y/a2a-mailbox/main/install.sh | sh -s -- --join '<url>'` installs or updates the Claude plugin (requires 0.3.0+), enrolls, writes `default.json` + `default.token` (0600) and runs doctor. Transport stays Tailscale Serve HTTPS.
- **Pieces:**
  - `identity.create_invite` / `redeem_invite`: sha256 digests only; atomic single-use redeem in one `BEGIN IMMEDIATE` transaction.
  - Unauthenticated `POST /v1/enroll {code}` returns `{token}` once. Unknown, used and expired codes all give the same 404. The code and token never reach audit or logs.
  - `bridge.py enroll` reads the URL from stdin and claims the token file with `O_EXCL` before any network call, so a re-run never burns a code.
  - `install.sh` resolves the bridge from `installed_plugins.json`.
  - Plugin version 0.3.0.
- **Process:** design `docs/2026-12-09-zero-touch-onboarding-design.md`, plan `docs/superpowers/plans/2026-12-09-join-mode.md`, built task by task with subagents, per-task reviews plus a whole-branch review.
- **Rulings that changed the plan:**
  - The token file is claimed before redeeming (the plan said to write JSON first).
  - The bridge path comes from the install record, not `find | sort`.
  - `install.sh` runs `plugin update` and gates on version 0.3.0 or newer.
- **Verified:** full `tests` discover (107 OK, 1 skipped); `contract/v1` OK; `sh -n` and shellcheck on install.sh. The final reviewer ran the real `install.sh` through `sh -s` against the real `claude` 2.1.337 and a loopback server. The real CLI's `marketplace update` and `plugin update` exit 0 when already current.
- **Not verified:** live join against lenny (needs push, a container rebuild, then `ops invite`); Linux `dash` under `curl | sh`.
- **Follow-up:**
  - `ops revoke-session SESSION`: today a joined machine's token can only be revoked with SQL. Needed before inviting anyone outside the trusted LAN.
  - Allow re-inviting a session that has no live credential (today an expired invite forces a new session name).
  - Validate ORIGIN in `ops invite`.

## 2026-12-09 — invite.sh wrapper

- **Outcome:** `./invite.sh LABEL COMPUTER` replaces the long `docker compose exec … a2a.ops invite` command. It prints usage (exit 2) when arguments are missing, and reads the origin from `A2A_PUBLIC_ORIGIN` in the environment or in `.env` next to the script. `.env` is now git-ignored. OPERATIONS.md updated.
- **Verified:** `sh -n`, shellcheck, and a stub `docker` covering no args, no origin, origin from the environment, and origin from `.env`. Not run on lenny.
- **Follow-up:** on lenny, `git pull` in `~/stacks/a2a-mailbox`, then add `A2A_PUBLIC_ORIGIN=https://lenny.tail018dd0.ts.net:8444` to `.env`.

## 2026-12-09 — doctor reports identity; console Sessions fixes

- **Outcome:**
  - New authenticated `GET /v1/session` returns `{"session","agent"}` for the caller.
  - The bridge `doctor` now also returns `session`, `label`, `profile` and `origin`, so you can find the session in the console. Against a server without the endpoint it reports `null` for session and label.
  - Plugin is now 0.3.1.
  - Console Sessions tab: the "Created" column was really showing the sticky mailbox ID, so it is renamed "Sticky mailbox" (sessions have no creation time). "Last seen" was empty for any session that only made requests, because it counted only sends and receipts. It now takes the newest of those and the session's last audited request.
- **Verified:** full suite via uv (108 OK, 1 skipped), contract OK, `node --check` on app.js. eslint isn't installed locally (no node_modules), so lint was not run.
- **Note:** `test_console_queries.ContentionTest` fails under plain pyenv `python3` with "disk I/O error" even without these changes. It passes under the uv interpreter. Pre-existing and environment-specific.
- **Deploy:** on lenny, `git pull`, then `docker compose up -d --build` in both `stacks/a2a-mailbox` and `stacks/a2a-console`. Clients run `claude plugin update a2a-mailbox@a2a-local`.

## 2026-12-09 — Invite-and-talk: one-command setup, invites, talk by name

- **Outcome:** branch `invite-and-talk` was merged to main. It was built with subagent-driven development: 10 tasks plus a final whole-branch review and fixes, 43 commits.
  - **Server:**
    - sessions can message each other by default; `A2A_REQUIRE_GRANTS=1` restores grants;
    - temporary mailboxes list their `participants`;
    - an unknown invited peer now returns 404, not 500;
    - sessions can be admins (additive migration), via `ops register --admin` and `ops admin SESSION`;
    - new endpoints: admin-only `POST /v1/invites` (returns the URL and the join command, never stored), `GET /v1/peers`, and `GET /v1/session` now includes `admin`.
  - **Plugin 0.4.0:**
    - MCP tools `join`, `invite`, `peers` and `send_to` (send by peer name);
    - skills `/a2a-mailbox:setup` (wizard), `/a2a-mailbox:join`, `/a2a-mailbox:invite`;
    - the hook auto-binds conversations this session is part of. It notifies only for mail from others that arrived after the session started, with a per-binding `seen` cursor so the 2 s budget holds;
    - the install.sh gate now requires 0.4.0.
  - **Host:**
    - `./init.sh [--admin-session NAME] <https-origin>` brings up the mailbox and console, issues the console tokens, and prints an invite URL plus the `/a2a-mailbox:join` line;
    - `init.sh` defaults the UID to the owner of `state/`;
    - compose forwards `A2A_PUBLIC_ORIGIN` and `A2A_REQUIRE_GRANTS`.
  - **Console:** an "Invite machine" form on the Sessions tab. It calls `POST /api/invites`, which proxies to the mailbox with `console/mailbox.token` and never mints admin sessions.
  - **Docs:** README fastest path; OPERATIONS settings and an "Upgrading an existing server" section.
- **Decisions (Rob):** keep sessions able to message each other by default.
- **Verification:**
  - full suite via uv exits 0 (175 tests, 2 skipped, playwright);
  - contract OK; shellcheck and `sh -n` clean; `claude plugin validate` passes;
  - every task got a spec and quality review, and the whole branch got a final review plus re-reviews of its fixes;
  - `init.sh` has only been tested against stub docker and curl. The lenny live check is still pending.
- **Follow-up:**
  - Live check on lenny: `git pull && ./init.sh --admin-session rob-claude`, `claude plugin update a2a-mailbox@a2a-local` on each client, `/a2a-mailbox:invite laptop2`, join, then `send_to`.
  - Deferred minors: the plugin's per-session state files are never pruned; the client/server clock difference affects only a session's first notice window; `seen` is dropped on any error, not just 4xx; the migration's ALTER can race between two processes; the remaining skill and docs polish.
  - Earlier items still open: delete `~/stacks/.a2a-console.old`; smoke-test leftover sessions; `ops revoke-session` and renaming sessions.

## 2026-12-09 — Console cleanup: prune, flush, clickable IDs

- **Outcome:** branch `console-cleanup` merged (17 commits).
  - **Server:**
    - Admin-only `DELETE /v1/sessions/{id}` and `POST /v1/sessions/prune`. A session is "dead" when it has no unrevoked credential and no unused, unexpired invite.
    - The delete cascade covers every table that references a session. A pruned session's messages in other sessions' mailboxes are deleted too, because of foreign keys.
    - Admin-only `POST /v1/admin/flush` with body `{"confirm":"FLUSH"}`. It wipes every table in mail.sqlite; `sqlite_*` tables are kept so seq is never reused. audit.sqlite is kept.
  - **ops:** `prune-session`, `prune-dead`, `flush --yes`, `session-exists`.
  - **init.sh:** recovers after a flush: a stale `console/mailbox.token` is re-issued. `--admin-session` with a missing session falls back to a master invite.
  - **Console:**
    - Prune buttons on the Sessions tab, per row and "all dead", with a confirm.
    - `[ FLUSH DATABASE ]` in Settings with a typed confirm.
    - Every session and mailbox ID is a link.
    - Overview merged into Mailboxes, with alerts shown as a strip; 6 tabs.
    - All writes go through the mailbox admin API using `console/mailbox.token`.
- **Verification:**
  - Full suite 196 OK (6 browser tests skipped without playwright); with playwright, 6 OK.
  - Contract OK; lint and shellcheck clean.
  - Reviews: branch review approved; flush review approved; minors fixed.
- **Follow-up:**
  - The lenny live check is still pending for both branches.
  - `ops` prune and flush write no audit rows.
  - Bulk prune audits a count, not IDs.
  - The bulk confirm lists the dead sessions from the last poll.

## 2026-12-09 — Plugin metadata, repo move, zip build

- **Outcome:**
  - Plugin author is Rob Vella and the marketplace owner is set; `displayName` "A2A Mailbox" is set in `plugin.json` and the marketplace entry (nothing set it before, so the UI title-cased `name`). `homepage` and `repository` are added to `plugin.json`. The Codex manifest has no author field and was left alone.
  - Invite skill description no longer contains `<name>`, because claude.ai rejects XML tags. New test `test_skill_descriptions_have_no_angle_brackets` fails on the old text.
  - Plugin bumped to 0.4.1 in both manifests, in `bridge.py`'s server info, and in the version test.
  - `.gitignore` now covers `.DS_Store` and `*.zip`, with `!plugin/a2a-mailbox.zip` re-allowing the built zip. Stray `.DS_Store` files were removed from `plugin/` because the plugin directory rejects them.
  - `npm run build:zip` runs `scripts/build_plugin_zip.py`. It runs `claude plugin validate`, then writes `plugin/a2a-mailbox.zip` with the plugin folder as the single top-level entry. It leaves out `.DS_Store` and `__pycache__`, and uses fixed timestamps (3 builds came out byte-identical). The 0.4.1 zip is committed.
  - `test_plugin_zip_is_current` fails when the zip is stale, which forces a rebuild on every bump. Bump workflow: change the version, `npm run build:zip`, commit, push.
  - `origin` fetches from `git@github.com:notarydash/a2a-mailbox.git` (private, was empty) and pushes to both `notarydash` and `rgr4y`. Repo references were repointed to `notarydash` (install.sh, init.sh, invite.sh, setup skill, README, a test). Clone URLs are now SSH.
- **Findings (subagent, from official docs):**
  - The org copy can auto-sync only from a private or internal GitHub or GitLab marketplace repo, via "Sync from GitHub" under organization plugin settings. It syncs on a push to the default branch, not on a schedule.
  - No documented API or CI route exists for uploading org plugin zips.
  - A zip with either the folder or its contents at the root is accepted. A top-level `bin/` is rejected.
  - Not verified: platform size limits, whether org sync needs a `version` bump, and whether the claude.ai org page reads `displayName`.
- **Commits:** `c9ebe47` (homepage/repository), `061ad75` (gitignore), `9d0e7c4` (0.4.1), `7e13c01` (zip build), plus the earlier author, `displayName`, repoint and skill-fix commits. Everything is pushed to both repos; the last push left both at `7e13c01`.
- **Verification:**
  - `claude plugin validate` is clean on the plugin and the marketplace.
  - Plugin tests pass, and `test_plugin_zip_is_current` was seen failing before the first build and passing after. The zip's 12 files match the tracked plugin files.
  - The host-scripts and plugin tests were run after the repoint. shellcheck was run on the scripts.
  - The org sync was not set up or tested.
- **Follow-up:**
  - Connect `notarydash/a2a-mailbox` under "Sync from GitHub" in the org plugin settings.
  - The lenny checkout and this Mac's `a2a-local` marketplace still track `rgr4y`.
  - The public `rgr4y` copy now carries `notarydash` URLs, so its `curl` install one-liner needs GitHub access to the private repo.
  - The lenny live check is still pending: `git pull && ./init.sh --admin-session rob-claude`, then `claude plugin update a2a-mailbox@a2a-local` on each client.

## 2026-12-09 — Channels (branch `channels`)

- **Outcome:** implemented `docs/channels-handoff.md` per `docs/superpowers/plans/2026-12-09-channels.md` (18 rulings on top of the spec).
  - Server (v1, additive): `mailboxes` rebuilt to allow `type='channel'` (nullable owner, `name`, `emptied_at`, `pruned_at`; FK-safe migration, seq preserved, rollback tested). Unauthenticated `POST /v1/register` with a client-generated token (idempotent; `A2A_SELF_REGISTER=0` disables; `console` nick reserved). `POST/GET /v1/channels`, `/v1/channels/{name}/join|leave|close`, `POST /v1/wait` long poll (no write lock held). 24 h empty channels prune to history-only. gunicorn threads via `A2A_THREADS` (64).
  - Plugin renamed `a2a` 0.5.0 (`plugin/a2a`, `plugin/a2a.zip`, MCP server `chat`): per-session nicks and credentials in `~/.local/state/a2a/sessions/`, origin-only config `~/.config/a2a/config.json`, links `<origin>/c/<name>`, bare origin = connect only, watcher `bridge.py watch --session <uuid>`, skills channel/join/leave/doctor/chat/setup. Machine profiles, invites and send_to removed from the plugin.
  - init.sh prints `/a2a:join <origin>`; install.sh saves the origin; `invite.sh` removed. Console: Channels view (#name, owner, members, pruned history), Invite machine removed. PR review tooling (`review/`, its smokes and tests) deleted per Rob.
  - Kept on the server for lenny's existing state: invites/enroll, sticky/temporary mailboxes, peers.
- **Verification:** 226/227 tests pass, incl. new end-to-end test (two bridge sessions, link join, watcher wakes with `1 new in #x`). Contract tests pass. `claude plugin validate plugin/a2a` passes; zip current; `npm run lint` clean (eslint borrowed from the console-themes worktree's node_modules); `sh -n` and shellcheck clean on init.sh/install.sh.
  - Reviews: per-task review + fix loops, three whole-branch reviews (correctness, security, spec), then a close-out review of the last fix and open edge cases. Fixed: watcher misreading a locked state as "no channels"; `console` nick squatting (reserved; `ops admin`/`session-exists --agent`, new `ops revoke-session`); sessions stuck after a server flush (bridge re-registers the same token+nick, else `server_reset`/`session_reset`; doctor reports instead of raising); retried leave/close after a lost response; watcher on corrupt state, dropped channels, `--state-dir`; contract README replay wording.
  - Not tested live on lenny or in a real Claude/tmux session; the watcher's wake-up of an idle CLI session is unverified (docs silent; seen only in the desktop app).
  - `ContentionTest` (console queries) fails with SQLite "disk I/O error" on `main` too, in and out of the sandbox (SQLite 3.54.0, Python 3.13.11); it passed earlier today, so suspect the environment. Not investigated; it is the only write-contention test.
- **Follow-up:**
  - Before deploying to lenny, copy `state/mail.sqlite` and run `PRAGMA foreign_key_check` on the copy: the mailboxes rebuild has only run on synthetic DBs and rolls back (server won't start) on any pre-existing FK violation.
  - Rename on clients: `claude plugin uninstall a2a-mailbox@a2a-local && claude plugin install a2a@a2a-local`.
  - Known gaps: open self-registration (tailnet is the gate); ghost members; nick sessions never prune; after `/clear` the doorbell is silent (watcher fine); `--continue` may yield a new nick; `ops invite` still prints the old `/a2a-mailbox:join` command.
  - Merge with branch `console-themes` will conflict in PROGRESS.md and console files.

## 2026-12-09 — Console themes: tool-timerd look as default, Phosphor kept as "classic"

- **Outcome:** branch `console-themes` (from `main`). The console now has two themes, set by `data-theme` on `<html>`, chosen in Settings (`#set-theme`) and stored in the existing localStorage prefs (`theme`).
  - **timerd (default):** the `~/workspace/tool-timerd` dashboard look: flat `#0b0e14` / `#11151e` panels, `#7dd3fc` accent, `ui-monospace` stack, lowercase chrome, toggle-button tabs, chip-style status line. The block cursor becomes a pulsing live dot. The timerd densities are tighter.
  - **classic:** the previous Terminal Noir / Phosphor look, unchanged. Every existing rule was left as it was.
  - **CSS:** the timerd look is one block appended to `styles.css`, scoped `:root:not([data-theme="classic"])`. So it applies before app.js runs (the login view included), and the diff against existing rules is append-only to merge cleanly with `channels`.
  - **JS:** `theme` in `DEFAULT_PREFS`. An unknown value (e.g. the retired `crackware`, or one from `?view=`) falls back to timerd. The theme stays client-only: server `defaults` still drop `theme`.
  - **Behaviour:** no other change; same views, routes and API calls. Button labels keep their `[ BRACKET ]` text in both themes (timerd lowercases them via CSS). Form labels keep their case, so "Type FLUSH to confirm" stays readable.
- **Changed files:** `a2a/console/public/{styles.css,app.js,index.html}`, `tests/test_console_browser.py` (asserts the default theme, then switches to classic and checks persistence and the JetBrains Mono load), `README.md`.
- **Verification:**
  - `npm run lint` clean.
  - `python3 -m unittest discover -s tests -p 'test_console*.py'`: 74 tests, browser tests ran with playwright and passed. One failure: `ContentionTest` ("disk I/O error"). It also fails on a clean `main` checkout in this environment, so it predates this change.
  - Screenshots of every view, the drawer and the dialogs in both themes. Classic pixel-diffed against `main`: differences only in random IDs, timestamps, input focus timing and the new Theme select.
  - Also checked compact density in timerd, and that a stale `crackware` theme falls back to timerd. With effects off, the `.cursor` animation is `none` (on: `timerd-pulse`, classic `cursor-blink`). The prune row and prune dialog (with a dead session seeded) and the thread head (hostile badges, participant pills) were rendered in both themes.
  - `ContentionTest` still fails with `TMPDIR` set to a scratch dir, so the temp location is not the cause.
- **Follow-up:**
  - `docs/operator-console-overview.png` (in README) still shows the classic look. Regenerate it with `A2A_SAVE_OVERVIEW_PNG` after `channels` renames the view.
  - `[ BRACKET ]` button text and ASCII frames (login, About) are markup/JS strings, so they show in both themes. Theming them would mean touching strings the `channels` branch edits.

## 2026-12-11 — Console: delete one channel/mailbox; Music removed; themes live on lenny

- **Outcome:**
  - Console themes (`console-themes`, see the entry above) merged to `main`, pushed, and live on lenny. The console image was rebuilt from lenny's checkout plus the themed files; the old image is tagged `a2a-mailbox-console:pre-theme` for rollback.
  - **Delete one mailbox or channel:** new admin-only `DELETE /v1/mailboxes/{id}` (`delivery.delete_mailbox`). It deletes any type or state, channels included, with messages, receipts, participant/member rows and write results (all FK cascades); create keys go NULL; a channel's name frees up; sessions are kept. The console proxies it through `POST /api/mailboxes/{id}/delete` behind the usual admin-write gate. The history page has **DELETE** with a confirm dialog and returns to the list afterwards.
  - **Music removed** from the console: the WebAudio chiptune, the new-message blip, the Settings checkbox and the `music` UI default. A stored `music` pref or server default is ignored.
- **Root cause of the ghosts on lenny:** two sticky mailboxes owned by `smoke-a-*` sessions, whose credentials are all revoked. Those sessions are dead, so **PRUNE ALL DEAD** on Sessions would also remove them, with 9 other dead test sessions.
- **Changed files:** `a2a/{delivery,http}.py`, `a2a/console/app.py`, `a2a/console/public/{app.js,index.html}`, `contract/v1/README.md`, `README.md`, `OPERATIONS.md`, `tests/test_{http,console_http,console_browser}.py`.
- **Verification:** full suite, 230 tests: only `ContentionTest` fails (known; it fails on clean `main` here too). Contract OK; `npm run lint` clean. New tests: the server delete (any type, cascades, admin-only, the name frees up), the console proxy and gate, and a browser flow against the real mailbox app. Screenshots of the DELETE button and dialog checked.
- **Follow-up:** deploying the delete needs both images rebuilt on lenny (server route plus console).
