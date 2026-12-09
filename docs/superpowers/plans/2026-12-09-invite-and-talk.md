# Invite and Talk Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:**
- `./init.sh <origin>` on the host prints an invite URL and a `/a2a-mailbox:join <url>` command.
- Admin sessions and the console can invite more machines.
- Agents talk by peer name (`send_to`) with no operator commands.

**Architecture:**
- Server:
  - trust-by-default for temporary mailboxes;
  - an admin flag on sessions;
  - `POST /v1/invites`;
  - `GET /v1/peers`;
  - `participants` on temporary mailbox objects.
- Bridge: new MCP tools (`join`, `invite`, `peers`, `send_to`) and hook auto-binding of new conversations.
- Host scripts: `init.sh` plus the updated `invite.sh`.
- Console: an invite button that calls the mailbox API with its own admin token.

**Tech Stack:** Python 3 stdlib + `jsonschema` on the server, stdlib-only bridge, SQLite, POSIX `sh`, vanilla JS console (template-based), `unittest`.

**Spec:** `docs/2026-12-09-invite-and-talk-design.md`

## Global Constraints

- **Never print, log, audit or put in argv:** bearer tokens, plus invite codes and URLs in the audit store. The invite URL may be printed to the human who asked for it (stdout of `ops invite`, `init.sh`, `invite.sh`; the MCP `invite` tool result; the console response).
- **Codes:** `secrets.token_urlsafe(32)` (43 characters). Only `sha256` digests are stored.
- **Origins:** `A2A_PUBLIC_ORIGIN` is the server's public origin, e.g. `https://lenny.tail018dd0.ts.net:8444`. Invite URL format: `<origin>/#<code>`. Join command format: `/a2a-mailbox:join <url>`.
- **Grants:** `A2A_REQUIRE_GRANTS=1` restores `approved_peers` checks. The default is off (trust by default).
- **Schema migrations:** additive only (`CREATE TABLE IF NOT EXISTS`, `ALTER TABLE … ADD COLUMN` guarded by a `PRAGMA table_info` check). They run from `install_identity` / `Store.install`, which `ops init` runs on container start.
- **Contract:** every new route and field goes into `contract/v1/schema.json` and `contract/v1/README.md`.
- **Version:** plugin and bridge `serverInfo` go to `0.4.0`. `install.sh`'s minimum version gate stays at `0.3.0`.
- **Style:** match the existing compact style. Tests use `unittest`. Run them with `PYTHONPATH=.:tests python3 -m unittest <module>`. Full suite: `uv run --with-requirements requirements.txt --with-requirements requirements-test.txt python3 -m unittest discover -s tests`, plus `-s contract/v1`.
- **Console layout rules:** markup in `index.html` templates, CSS in `styles.css`, JS in `app.js`. No inline CSS/JS, and no HTML built from strings in JS.
- **No operator-container commands on the normal path:** docs must not tell users to `docker compose exec` for invite, grant or join.

## Review Focus

1. **A non-admin session calls `POST /v1/invites`.** Expect `403 forbidden`, and no session or invite created. Pinned in Task 2.
2. **`send_to` when an old conversation with the peer has expired.** A new mailbox is created and the expired one is not reused. Pinned in Task 4.
3. **The hook auto-binds only temporary mailboxes the session is a participant in,** never sticky mailboxes of others, and stays within the 2 s budget when the list call fails. Pinned in Task 5.
4. **`init.sh` run twice.** It doesn't reset state or the console token, and the second run prints a new invite under a new name. Pinned in Task 7.
5. **The console invite route without an operator cookie, or with a wrong Origin.** Expect `401`/`403`, and the mailbox API is not called. Pinned in Task 8.

---

### Task 1: Trust by default and participants on mailboxes

**Files:** `a2a/registry.py`, `a2a/delivery.py` (Store config), `a2a/ops.py` (`load` reads env), `contract/v1/schema.json`, `contract/v1/README.md`, `tests/test_registry.py`, `tests/test_http.py`

**Interfaces:**
- Produces: `delivery.Store(path, cursor_key, *, require_grants=False)`. `ops.load(root)` passes `require_grants=os.environ.get('A2A_REQUIRE_GRANTS') == '1'`. `registry.open_temporary(db, caller, peers, now, *, require_grants=False)` checks `approved_peer` only when `require_grants` is true.
- Produces: temporary `Mailbox` JSON gains `"participants": [<owner>, <peers…>]`, sorted with the owner first, on every route that returns mailbox objects (open, list). Sticky mailboxes are unchanged.

- [ ] Tests:
  - `test_registry`: `test_open_temporary_without_grant_when_not_required` succeeds without `allow_peer`. With `require_grants=True` the existing `UnapprovedPeer` still raises.
  - `test_http`: `test_temporary_mailbox_lists_participants`: `a` opens a temporary mailbox with `['c']` (c is not approved in the fixture) and gets `201`. Both the open response and `GET /v1/mailboxes` as `c` contain `"participants": ["a", "c"]`.
- [ ] Run (RED), implement, run (GREEN), full suite, commit: "Trust peers by default; list participants on temporary mailboxes".

### Task 2: Admin role, `POST /v1/invites`, `GET /v1/peers`

**Files:** `a2a/identity.py`, `a2a/http.py`, `a2a/ops.py`, `contract/v1/schema.json`, `contract/v1/README.md`, `tests/test_identity.py`, `tests/test_http.py`, `tests/test_ops.py`, `compose.yaml` (pass `A2A_PUBLIC_ORIGIN` to the `mailbox` service environment)

**Interfaces:**
- Consumes: `identity.create_invite`, `redeem_invite`.
- Produces, in identity:
  - `logical_sessions.admin INTEGER NOT NULL DEFAULT 0`, via a guarded `ALTER TABLE`.
  - `register(db, identity, admin=False)`.
  - `is_admin(db, session) -> bool`.
  - `list_peers(db, session) -> list[tuple[str,str]]`: (session, agent) pairs for other sessions with at least one unrevoked credential, ordered by session.
- Produces, in ops:
  - `invite(store, agent, session, origin, ttl_minutes=60, now_ms=None, admin=False)`.
  - CLI flag `--admin`. The CLI prints two lines: the URL, then `/a2a-mailbox:join <url>`.
- Produces, over HTTP:
  - `POST /v1/invites`, schema `InviteRequest`: `{name: IDENTIFIER, label?: IDENTIFIER, admin?: boolean}`, additionalProperties false. It requires `Idempotency-Key`. Responses:
    - `201 {"session","url","join","expires_at"}`;
    - `403 {"code":"forbidden"}` for a non-admin caller;
    - `409 {"code":"conflict"}` for an existing name;
    - `503 {"code":"unavailable"}` when `A2A_PUBLIC_ORIGIN` is unset.
    The origin is read from the environment at request time through an `application(..., public_origin=None)` parameter that `service.py` fills from the env.
  - `GET /v1/peers` returns `200 {"items":[{"session","agent"}]}`.
  - Audit: the invites action is `'invite'`, and `result_id` is None. The response's url/code never reach audit fields or logs.
  - Idempotent replay returns the same 201 body; reuse the existing `write_results` mechanism if possible, or else return `409` on replay and document it.

- [ ] Tests:
  - `test_identity_admin_and_peers`.
  - `test_ops`: `--admin` creates an admin session, and the second CLI line is the join command.
  - `test_http`:
    - `test_admin_can_invite_and_url_redeems`;
    - `test_non_admin_invite_forbidden_and_creates_nothing`;
    - `test_invite_conflict_on_existing_name`;
    - `test_invite_unavailable_without_public_origin`;
    - `test_peers_lists_other_sessions_with_credentials`;
    - `test_invite_audit_has_no_code`.
- [ ] RED, implement, GREEN, full suite and contract suite, commit: "Add admin sessions, POST /v1/invites and GET /v1/peers".

### Task 3: Bridge `join` and `invite` tools

**Files:** `plugin/a2a-mailbox/bridge.py`, `tests/test_plugin.py`

**Interfaces:**
- Consumes: the existing `enroll` logic, which is refactored into `enroll_url(url) -> dict` and used by both the CLI and the tool; `POST /v1/invites`.
- Produces these MCP tools:
  - `join({invite})`: works before any profile exists. It needs no session opt-in, but still requires a canonical session ID (Codex `_meta` or `CLAUDE_CODE_SESSION_ID`). Returns `{"ok":true,"profile","session","label"}`, calling `GET /v1/session` after enrolling. Errors use the enroll codes.
  - `invite({name, key, label?, admin?})` returns the server's `{"session","url","join","expires_at"}`.

- [ ] Tests:
  - `test_join_tool_enrolls_and_reports_identity`.
  - `test_join_tool_refuses_existing_profile`.
  - `test_invite_tool_returns_url_and_join_command`: the fixture session is made an admin through `identity.register(..., admin=True)`.
  - `test_invite_tool_forbidden_for_non_admin`.
- [ ] RED, implement, GREEN, full suite, commit: "Bridge: join and invite MCP tools".

### Task 4: Bridge `peers` and `send_to`

**Files:** `plugin/a2a-mailbox/bridge.py`, `tests/test_plugin.py`

**Interfaces:**
- Consumes: `GET /v1/peers`, `GET /v1/session`, and the `participants` field on mailbox objects.
- Produces these MCP tools:
  - `peers({})` returns `{"items":[{"session","agent"}]}`.
  - `send_to({peer, key, text, data?})`:
    1. Get its own session ID.
    2. Page through `GET /v1/mailboxes` for an active temporary mailbox with `set(participants) == {me, peer}` and `expires_at > now`.
    3. If none is found, create one with `participants=[peer]`, using idempotency key `key + '-open'`.
    4. Bind it, send with `key`, and return `{"mailbox","message"}`.

    An unknown peer gives `not_found`.

- [ ] Tests:
  - `test_send_to_creates_then_reuses_conversation`: two sends go to the same mailbox.
  - `test_send_to_skips_expired_conversation`: use a direct SQL update in the test DB to expire the first mailbox; a new one is created.
  - `test_peers_lists_others`.
- [ ] RED, implement, GREEN, full suite, commit: "Bridge: peers and send_to by session name".

### Task 5: Hook auto-binds new conversations

**Files:** `plugin/a2a-mailbox/bridge.py` (the `hook` function), `tests/test_plugin.py`

**Interfaces:**
- Consumes: `GET /v1/mailboxes` and `participants`.
- Produces: the opt-in rule. A session counts as opted in once its state file exists, i.e. after any bind, open or send.
  - For an opted-in session, the hook first lists mailboxes (one call, `timeout=min(0.65, remaining)`) and binds every active temporary mailbox whose `participants` include the session's own ID.
  - It learns its own ID from `GET /v1/session` once and caches it in the state DB, in a table `meta(key TEXT PRIMARY KEY, value TEXT)`.
  - Then it does the existing per-binding doorbell check.
  - On any list failure, it skips discovery silently. Total time stays within the existing 2 s deadline.

- [ ] Tests:
  - `test_hook_auto_binds_conversation_started_by_peer`: session A `send_to` B; B's state was created by an earlier `doctor`/`bind`. B's next hook output contains the doorbell, and `bound` for B lists the mailbox.
  - `test_hook_never_binds_sticky_of_others`.
  - `test_hook_discovery_failure_is_silent`.
- [ ] RED, implement, GREEN, full suite, commit: "Hook: discover and bind new conversations".

### Task 6: Skills and version

**Files:** `plugin/a2a-mailbox/skills/join/SKILL.md` (new), `plugin/a2a-mailbox/skills/invite/SKILL.md` (new), `plugin/a2a-mailbox/skills/mailbox/SKILL.md`, both `plugin.json` files, bridge `serverInfo`, `tests/test_plugin.py` (a version-consistency test)

**Interfaces:**
- Produces: `/a2a-mailbox:join <url>` calls the `join` tool with its argument and reports the session and label. `/a2a-mailbox:invite <name> [label]` calls `invite` and prints the URL and join command exactly as returned. The mailbox skill documents `peers` and `send_to` as the normal way to talk, with `create_temporary`/`bind` as advanced use.
- Skill front-matter matches `doctor/SKILL.md` style. Use `disable-model-invocation: true` for join and invite, so they only run when the user types them.

- [ ] Test `test_plugin_versions_match`: both `plugin.json` versions and `serverInfo` are equal to `0.4.0`. Then implement, run `claude plugin validate plugin/a2a-mailbox`, full suite, commit: "Plugin 0.4.0: join and invite skills, talk by name".

### Task 7: `init.sh` and updated `invite.sh`

**Files:** `init.sh` (new, repo root, 0755), `invite.sh`, `a2a/console/__main__.py` only if the console issue CLI needs a non-interactive flag, `tests/test_host_scripts.py` (new; stub `docker` on PATH, as in the `invite.sh` manual check)

**Interfaces:**
- `./init.sh [ORIGIN] [NAME]`:
  - ORIGIN is required on the first run and saved to `.env` as `A2A_PUBLIC_ORIGIN`. Later runs read it.
  - NAME defaults to `master`. If that session already exists, use `master-<n>` with the next free n. Determine this by trying and handling the conflict exit code.
  - Steps, each echoing one line:
    1. Write `COMPOSE_PROFILES=console` to `.env` if missing.
    2. Create `console/` (0700).
    3. `docker compose up -d --build`, then wait for `127.0.0.1:8091` to answer 401, up to 30 s.
    4. If `console/operator.token` is missing, issue it with the console's documented issue command via `docker compose --profile console run --rm`.
    5. If `console/mailbox.token` is missing, register admin session `console` and issue its token to that file, both via `docker compose exec -T mailbox python -m a2a.ops …` with the file path under the `/state`-mounted dir, then move it into `console/`. If the mount layout makes this awkward, issue into `state/` and `mv` it, 0600 preserved.
    6. `ops invite --admin <label=$USER> <NAME> <ORIGIN>`.
  - Prints the block from the design doc: URL, slash command, curl fallback, console URL, and the token path. Exits non-zero with a clear message if docker is missing or the API never comes up.
- `invite.sh` now also prints the `/a2a-mailbox:join <url>` line by passing through both lines of `ops invite` output.

- [ ] Tests, with a stub `docker` that records calls and emits canned `ops invite` output:
  - `test_init_first_run_writes_env_and_prints_block`.
  - `test_init_requires_origin_first_time`.
  - `test_init_rerun_keeps_tokens_and_picks_new_name`.
  - `test_invite_prints_join_command`.
- [ ] Also `sh -n` and shellcheck.
- [ ] Commit: "Add init.sh one-command host setup; invite.sh prints join command".

### Task 8: Console "Invite machine"

**Files:** `a2a/console/app.py`, `a2a/console/public/index.html`, `a2a/console/public/app.js`, `a2a/console/public/styles.css`, `compose.yaml` (console env `A2A_CONSOLE_MAILBOX_URL=http://mailbox:8091`), `tests/test_console_http.py`, `tests/test_console_browser.py`

**Interfaces:**
- Consumes: `POST /v1/invites`, and the `console/mailbox.token` created by `init.sh`, read at request time from the console dir with the same file checks as other console secrets.
- Produces:
  - `POST /api/invites` with a JSON `{name, label?}` body. Checks run in this order: Tailscale, operator cookie, origin, body schema. It then calls the mailbox API with a 5 s timeout and returns the mailbox's JSON and status. Missing `mailbox.token` gives `503 {"code":"invites_unavailable"}`.
  - `/api/*` stays GET-only except for this one route. The audit/log path never records the response body.
  - UI: on the Sessions tab, an "Invite machine" form (name, optional label, submit) built from an `index.html` template. On success it shows the URL and the join command, each with a copy button. Errors show the `code`.

- [ ] Tests:
  - `test_console_http`:
    - `test_invite_requires_cookie_and_origin`;
    - `test_invite_proxies_to_mailbox_api` (stub mailbox server);
    - `test_invite_without_mailbox_token_is_503`.
  - `test_console_browser`: `test_invite_form_shows_url_and_command` (Playwright, against the stub).
- [ ] RED, implement, GREEN, full suite, `npm run lint` (run `npm ci` first if `node_modules` is missing), commit: "Console: invite a machine from the Sessions tab".

### Task 9: Docs and live check

**Files:** `README.md`, `OPERATIONS.md`, `plugin/a2a-mailbox/README.md`, `PROGRESS.md`

- [ ] README "Get started": `./init.sh <origin>` on the host, then paste the join command. Inviting more machines goes through the master session or the console. The curl fallback is for machines without the plugin. Remove every `docker compose exec` from the normal path. Keep the manual ops commands under "Advanced / recovery".
- [ ] OPERATIONS: `init.sh`, console invites, `A2A_REQUIRE_GRANTS`, `A2A_PUBLIC_ORIGIN`.
- [ ] Live check on lenny, with Rob present: `git pull && ./init.sh`; join from the master session; `/a2a-mailbox:invite laptop2`; join elsewhere; `send_to`. Record the results in PROGRESS.md in the final commit.

### Task 10: `/a2a-mailbox:setup` wizard (added by Rob, 2026-12-09)

**Files:** `plugin/a2a-mailbox/skills/setup/SKILL.md` (new); `plugin/a2a-mailbox/bridge.py` only if a read-only `probe` tool is needed; `tests/test_plugin.py`; `README.md` (lead with this)

**Interfaces:**
- Consumes: `init.sh` (Task 7), the `join` tool (Task 3), the `doctor` tool.
- Produces: the skill `/a2a-mailbox:setup`. Run in any Claude session with the plugin, the agent:
  1. **Explores before asking anything.**
     - Runs `doctor`. If it's already joined, it says so and offers `/a2a-mailbox:invite` instead.
     - Checks `command -v docker`, `command -v uv` and `command -v tailscale`, and `tailscale status --json` for the tailnet DNS name.
     - Checks whether an `A2A_PUBLIC_ORIGIN` is already known in a nearby stack `.env`.
     - Lists the SSH hosts in `~/.ssh/config` (names only).
  2. **Asks only what it couldn't decide,** one question at a time, each with a recommended default:
     - Where should the mailbox run? Options: this machine, an SSH host, or join an existing server via an invite.
     - Should the operator console run? Default yes.
     - Which public origin should other machines use? Default the Tailscale HTTPS name when present; otherwise LAN or localhost, with a warning that other machines can't reach localhost.
  3. **Acts.**
     - Hosting: clone or pull the repo into `~/stacks/a2a-mailbox` on the chosen machine (over SSH if remote), then run `./init.sh <origin>`. If Tailscale is present and the user agrees, run `tailscale serve --bg --https=8444 http://127.0.0.1:8091` and the same with 8445 → 8092.
     - Joining: ask for the invite URL and call `join`.
  4. **Finishes with exactly:** the invite URL, the `/a2a-mailbox:join <url>` line, and the console URL. The skill never prints tokens.
- Front-matter: `disable-model-invocation: true`. The skill text must be short, imperative, and say what to detect before asking.

- [ ] Test: `test_setup_skill_present_and_user_only` checks the front-matter flags and that the skill mentions `init.sh`, `join` and `tailscale serve`.
- [ ] Manual check: run `/a2a-mailbox:setup` in a scratch session against a throwaway host directory (Rob present).
- [ ] Commit: "Add /a2a-mailbox:setup wizard".
