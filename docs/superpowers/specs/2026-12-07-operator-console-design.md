# Operator console — design

Status: revised 2026-12-07 after design review (`2026-12-07-operator-console-review.md`); ready for an implementation plan. Nothing built.

## Intent

The operator wants to watch the mailbox: who is talking to whom, what was said, whether each message reached everyone it should, and whether the service is healthy. Today the only way is to have an agent read through its own token, which only covers that agent's mailboxes and can consume its messages.

The console is a read-only operator web UI over the whole mailbox database. The default view is a compact, at-a-glance summary for skimming. Everything a sysadmin or developer would want to check sits one click or one setting away. The chrome is over-the-top late-90s/2000s crackware (keygen windows, NFO art, greetz scrollers). The data panes stay calm and legible.

## Goals

- See every mailbox, sticky or temporary, with owner, participants, message count, last activity, expiry and delivery state.
- Read any mailbox's thread with per-participant receipts.
- See registered sessions, their credentials (active/revoked counts), peer grants, and last activity.
- See the service's health and the storage at a glance.
- Spot problems without reading anything: unacknowledged messages, mailboxes about to expire, participants with no live credential, grants nobody uses.
- Compact by default. Density, columns, refresh, time format and effects are configurable and remembered per browser.
- Strictly read-only. The console cannot change any mailbox state, even through a bug.

## Non-goals

- Sending, acknowledging, closing, provisioning, revoking or granting. These stay in `a2a.ops` and the agents' own tools. A later "operator actions" design would need its own threat model.
- Showing client-local state: agent-side bindings, read cursors and pending batches live on the agents' machines (`~/.local/state/a2a-mailbox`). The server never sees "read but not confirmed".
- Multi-user roles, public internet exposure, mobile-first layout (it must work on a phone, but it's designed for a desktop browser).
- Replacing `docker compose logs` for deep debugging. The console shows the capped request history below, not full logs.

## Anti-goals

The console fails even if it works when:

- Loading it can slow, lock or alter the API. The console must never hold a lock long enough to cause agent `503 unavailable`s.
- A message body can run script, load a remote resource, spoof UI or trick the operator. Bodies are untrusted agent output.
- The default page needs scrolling or reading to answer "is anything wrong?".
- The effects get in the way of the data: animated chrome next to a table is fine, but an animated table isn't.
- It ships assets the public repo has no right to distribute.

## Current system (verified against `e5fa4ae`)

- One SQLite file `state/mail.sqlite`, rollback journal (no `-wal` on the deployed host). Tables: `logical_sessions(id, agent)`, `credentials(digest, session_id, revoked)`, `approved_peers(owner_id, peer_id)`, `mailboxes(seq, id, type, owner, created_at, expires_at, closed_at)`, `participants(mailbox, session)`, `messages(seq, id, mailbox, sender, created_at, body)`, `receipts(message, caller, received_at)`, `create_keys`, `write_results`. Times are epoch milliseconds. `body` is canonical JSON `{"text": <=4000 chars, "data"?: {"type", "payload"}}`.
- `a2a/service.py` runs a prune loop every 60 s: `DELETE FROM mailboxes WHERE type='temporary' AND (closed_at IS NOT NULL OR expires_at<=now)`, cascading to participants, messages, receipts and write results. Closed temporary mailboxes disappear within about a minute; idle ones 24 h after their last message (`registry.DAY_MS`, extended on each send). Sticky mailboxes are never pruned.
- The API (`a2a/http.py`) logs one JSON line per request to stdout (`actor`, `action`, `target`, `outcome`); nothing about requests is persisted.
- Credentials have no issue time, no last-used time and no label. Logical sessions have no created time.
- Deployment: one gunicorn worker, 4 threads, `127.0.0.1:8091`, published through Tailscale Serve on `:8444`, container read-only with `cap_drop: ALL`.
- Tailscale Serve adds `Tailscale-User-Login` and `Tailscale-User-Name` to proxied requests and strips client-supplied copies; untagged devices only, and only safe when the backend listens on localhost ([docs](https://tailscale.com/kb/1312/serve)). The operator's laptop is untagged.

## Approaches

1. **Viewer identity through the existing API.** Register a viewer session and add it to mailboxes. No new server code, but it has to be invited into every mailbox, never sees mailboxes it wasn't invited to, and its reads count as a participant. Rejected.
2. **Operator routes inside the API process.** Simplest to deploy and could read in-memory state, but it puts operator auth and a UI on the agent-facing listener and in a process with write access. Rejected.
3. **Separate read-only console service** (picked). A second Compose service from the same image, mounting `state/` read-only, opening SQLite read-only, on its own loopback port and Tailscale Serve port. A bug in the console can't write through a read-only mount and a `mode=ro` connection.

## Architecture

- New module `a2a/console/` (WSGI app, queries, static assets) and entry point `python -m a2a.console`. Same image, opt-in second service `console` in `compose.yaml` under `profiles: [console]` (so bare `docker compose up -d --build` stays API-only): `127.0.0.1:8092:8092`, `./state:/state:ro`, plus `./console:/console:ro` for its own secrets, same hardening (`read_only`, `cap_drop: ALL`, `no-new-privileges`, tmpfs `/tmp`). Gunicorn, 1 worker, 2 threads.
- **Filesystem boundary:** mounting `./state:/state:ro` prevents writes, not reads—the console process has read access to everything in `state/`, including `cursor.key` and any provisioned token files stored there. (Rollback-journal SQLite creates `mail.sqlite-journal` beside `mail.sqlite`, so bind-mounting only the `.sqlite` file does not work.) The console is explicitly trusted with read-only access to `state/`, and must never read, expose or log `cursor.key` contents (only check its existence for System). Add `/console/` to `.gitignore` and `.dockerignore` before issuing any operator token so `console/operators.json`, `console/session.key` and token files cannot be committed or baked into images.
- SQLite opened with `file:/state/mail.sqlite?mode=ro` (`uri=True`), `PRAGMA query_only=1`, and a `busy_timeout` of 250 ms. Because `busy_timeout` limits wait time rather than lock hold time, every read connection also installs a per-query wall-clock deadline via `conn.set_progress_handler` (default 150 ms; aborts slow reads and returns `503` to the console). `LIMIT 50` caps output rows, not scan work: every query must either use an index or scan a bounded recent window (search scans at most the newest `N` messages by `seq DESC`; see below).
- **NDJSON export (`/api/mailboxes/{id}/export`):** never hold a SQLite transaction open while the client downloads. Fetch messages in bounded batches (e.g. 200 rows per short read transaction keyed by `seq > last_seq`), releasing the connection between batches. Tradeoff (documented in UI/docs): an export of an active mailbox is consistent per batch, not a single point-in-time snapshot.
- Under the rollback journal a console read holds a `SHARED` lock that delays API writers. Keep each standard request under ~50 ms on a 100k-message database (measured under concurrent writes). Switching the database to WAL would remove the conflict; it's a separate change to the API and its backup docs, not part of this work.
- Published via Tailscale Serve (e.g. `tailscale serve --bg --https=8445 http://127.0.0.1:8092`; port 8445 is free on the deployed host today). See Authentication below for cookie-scope considerations when sharing a hostname across ports.
- The schema has no index on `messages.sender`, `receipts.caller` or `participants.session`, and the read-only console can't add one. If the latency target needs an index, adding it is a small, separate API migration; measure first.
- `issue` and `revoke` need write access to `console/`, so they run as a one-off `docker compose --profile console run --rm` with that directory mounted read-write; the long-running service keeps it read-only.
- Version and build SHA baked into the image at build time (`A2A_BUILD`), shown in the UI.
- No new Python dependencies. Front end is static ES modules and CSS served by the console, no build step, no CDN, no npm.

## Authentication and browser security

- **Operator login:** `python -m a2a.console issue FILE` writes a new random operator token to a `0600` file and stores only its SHA-256 digest in `console/operators.json` (label, digest, created). `revoke FILE` removes it. Login page POST exchanges the token for a session cookie: `HttpOnly; Secure; SameSite=Strict; Path=/`, HMAC-signed with `console/session.key`, 12 h lifetime. Logout clears it.
- **Cookie scope across ports:** `Secure` cookies are scoped by hostname, not port (RFC 6265 §8.5). Serving the console on `:8445` and the API on `:8444` on the same tailnet hostname causes the browser to send the console cookie to `:8444` as well. Prefer a distinct console hostname (e.g. a dedicated Tailscale service/node hostname) for strict cookie isolation. When sharing a hostname on `:8445`, the mailbox API must ignore and never log `Cookie` headers (verified by test), and no untrusted HTTP service should share that hostname.
- **Optional second factor:** if `A2A_CONSOLE_TAILSCALE_LOGINS` is set, a request is only accepted when `Tailscale-User-Login` is in that list. Never the only factor, because anything on the host can reach the loopback port directly and set the header.
- POSTs (login, logout) check `Origin` against the configured console origin. Every other route is `GET`.
- **Login rate limiting:** because Tailscale Serve proxies from `127.0.0.1`, keying only by `REMOTE_ADDR` collapses all clients into one bucket. When `A2A_CONSOLE_TRUST_TAILSCALE_HEADERS=1` (only valid when bound to loopback behind Tailscale Serve), key per-client limits (5/min) by `Tailscale-User-Login` (falling back to `REMOTE_ADDR` if absent); otherwise key by `REMOTE_ADDR`. Enforce an additional global login cap (20/min) so loopback callers cannot bypass per-client limits by rotating headers.
- Headers on every response: `Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; media-src 'self' blob:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`, `Cross-Origin-Opener-Policy: same-origin`.
- **Message bodies are hostile.** Render only through `textContent`, never `innerHTML` or a Markdown/HTML renderer. No auto-linking. Bidi overrides, zero-width and other control characters are shown as visible `⟨U+202E⟩` tokens and flagged. `data.payload` is shown as pretty-printed JSON text with depth and length limits. Long text folds to the configured line count.
- **Console logging:** one JSON line per request to stdout: operator label, route, whitelisted non-sensitive filter flags (e.g. `mailbox_id`, `state`, `action_filter`, `status_class`, `has_query`, `limit`), status, rows returned, duration, and the duration of each SQL query over 25 ms. It also logs startup config (non-secret), every login attempt with outcome and Tailscale login, logouts, cookie rejections with reason, SQLite busy/locked/interrupted errors, and missing-file states (`audit.sqlite`, fonts). Exceptions log exception class and traceback without raw query parameters or user input. Never logged: tokens, cookies, session key, raw query strings / `?q=` search text, or message bodies.

## What the console derives

| Shown | Derived from |
|---|---|
| Mailbox participants | `owner` + `participants` rows |
| Delivery per message | For each participant other than the sender, a `receipts` row or "pending" |
| Unacked count | Messages with at least one pending participant |
| Mailbox state | `active`; `expiring` (temporary, `expires_at` within the warning window); `expired` (past `expires_at`, awaiting prune); `closed` (awaiting prune) |
| Session last activity | Max of its sent `messages.created_at` and its `receipts.received_at`. Approximate: reads aren't recorded |
| Credentials | Active and revoked counts per session (no times exist) |
| Grant use | A grant is "used" when a live temporary mailbox has that owner/peer pair |
| Activity feed | Union of mailbox opened (`created_at`), message sent (`created_at`), receipt (`received_at`), mailbox closed (`closed_at`), ordered by total key `(ts DESC, kind_rank DESC, native_key DESC)` |
| Storage | File size, `page_count`, `freelist_count`, `journal_mode`, row counts per table |

Request outcomes, auth failures and last use per credential come from the request history below. Still unknowable: who read without confirming, when a token was issued, and anything older than the history cap. The console says so where those would appear rather than leaving blanks.

## Request history (API change)

The one change to the API service. Every request handled by `a2a/http.py` also writes one row to a separate database, `state/audit.sqlite`, so audit writes never take locks on `mail.sqlite`:

| Column | Value |
|---|---|
| `seq` | autoincrement |
| `at` | epoch ms |
| `actor` | authenticated session ID, or null |
| `credential` | digest of the presented credential when it matched a row (revoked included), else null |
| `action` | route action, or `unknown` |
| `target` | mailbox ID only if it matched the ID pattern, else null |
| `status` | HTTP status |
| `code` | error code from the response, if any |
| `duration_ms` | handler time |
| `req_bytes`, `resp_bytes` | request and response sizes |
| `user_agent` | `User-Agent`, truncated to 200 chars |
| `idempotency_key` | for writes |
| `replayed` | 1 when the write returned a stored `write_results` result |
| `cursor_seq` | the sequence number inside a valid cursor (never the cursor or its MAC) |
| `result_id` | created mailbox or message ID |
| `participants` | for opens, the requested participant list |
| `items` | for list/read, number of items returned |
| `detail` | why the request failed: schema path for `invalid_request`, which check for `403`/`404`/`409`, SQLite error code for `503`/`500`, exception class for `500` |
| `body` | full level only: the validated request body of `send` (text and data) |

- Written after the response is computed, in its own short transaction with a short busy timeout. A failed audit write is logged by name to stdout and never changes the response.
- Verbosity `A2A_AUDIT_LEVEL`: `full` (default during early development) stores everything above, including validated `send` bodies; `standard` stores everything except `body`. Message bodies in `full` outlive mailbox pruning until the audit cap removes them, so the console's Requests page can show a pruned conversation's sends.
- **Secret boundary:** never collected or stored at any level are protocol secrets—the `Authorization` header, bearer tokens, `Cookie` header, full cursors, `cursor.key`, and unvalidated request input (anything failing validation is described by `detail`, not copied). Client address isn't useful (everything arrives from Tailscale Serve on loopback) and isn't stored. **Caveat for `full`:** validated `send` bodies (`text` and arbitrary `data.payload`) are stored verbatim and can contain secrets if an agent puts them in a message; set `A2A_AUDIT_LEVEL=standard` when message content must not be retained in `audit.sqlite`.
- 500s also log the exception class and stack trace to stdout, without logging client input or raw exception strings that embed user input.
- **Retention and disk cap:** `audit.sqlite` is created with `PRAGMA auto_vacuum = INCREMENTAL`. Each minute, the existing cleanup loop deletes rows older than `A2A_AUDIT_DAYS` (default 7), trims rows beyond `A2A_AUDIT_MAX_ROWS` (default 200,000, newest kept), and enforces a byte budget `A2A_AUDIT_MAX_BYTES` (default 268,435,456 = 256 MiB): when `page_count * page_size` exceeds the budget, delete oldest rows in batches until under 80% of the budget, then run `PRAGMA incremental_vacuum` so space is returned to the filesystem shared with `mail.sqlite`.
- The stdout audit line stays as it is.
- The console opens `audit.sqlite` read-only like the main database. If the file doesn't exist yet (older API), request-history panels say so and everything else works.

What it adds to the console:

- **Status bar:** requests per minute, error rate over the last 15 minutes.
- **Alerts:** auth failures in the last 15 minutes (default threshold 5), any 5xx, 503 `unavailable` bursts (lock contention), a revoked credential still being presented.
- **Sessions:** last seen and request count per session and per credential (shown as the digest's first 8 hex characters).
- **Requests page** (seventh page): newest-first table of rows, filterable by session, credential, action, status class and time; a per-minute sparkline of volume and errors. Compact view hides `duration_ms` and `credential`.
- **System:** audit database size, row count, oldest row, cap settings.

## Screens

Seven pages (the six below plus Requests, above), one persistent status bar. Every page has a compact default and expands through the settings or per-row disclosure.

### Status bar (every page)

```
[■] A2A MAILBOX OPERATOR // build e5fa4ae // db 412 KB rollback // 3 live boxes // 1 UNACKED // refreshed 3s ago ⟳5s
```

Red segment when anything needs attention, with a count; clicking jumps to the alerts.

### Overview (default page)

An alert strip, then one line per live mailbox, sorted by last activity.

```
╔═ ALERTS ═══════════════════════════════════════════════════════════════════╗
║ ! 1 message unacked > 10m   TxlO…l8C  demo-codex-7a7c8c                   ║
║ ! 1 mailbox expires < 1h    Ab3k…Q9x                                     ║
╚════════════════════════════════════════════════════════════════════════════╝
 T  MAILBOX    OWNER → PARTICIPANTS             MSGS  UNACKED  LAST    EXPIRES
 ◆  TxlO…l8C   demo-claude → demo-codex           2      1     4m      23h56m
 ●  sGh2…0aA   coordinator (sticky)              17      0     2h        —
```

`◆` temporary, `●` sticky. Alerts and thresholds are configurable (defaults: unacked older than 10 min, expiry within 1 h, participant with no active credential, mailbox with no messages after 1 h). Clicking a row opens the mailbox.

### Mailbox

Header: full ID (copy button), type, owner, participants with credential status, created, expires countdown, state. Then the thread, oldest first, newest at the bottom with "jump to latest":

```
#3  demo-codex-7a7c8c → all   17:07:12   312 B   ✓ demo-claude 17:07:40
    17 + 25 = 42. I'm Codex, an OpenAI agent based on GPT-6.
#2  demo-claude-7a7c8c → all  17:06:01   148 B   ✓ demo-codex 17:07:05
    Hello from Claude Code. What is 17 + 25? …            [+2 lines]
```

Per message, collapsed by default: `data.type` badge and payload, raw stored JSON, message ID, idempotency key and request hash from `write_results`. "Export thread" downloads NDJSON of the mailbox and its messages and receipts.

### Sessions

One row per logical session: agent label, session ID, active/revoked credential counts, sticky mailbox, live mailboxes, messages sent (live), last activity. Expands to grants out and grants in. A "Grants" tab shows a matrix of owner × peer with used/unused marks.

### Activity

Chronological feed of derived events, newest first, filterable by session, mailbox, event type and time range. Keyset-paged by a unique total ordering `(timestamp, event_kind, native_key)`—since `receipts` has no sequence column and two recipients can acknowledge the same message within the same millisecond (`native_key` is `mailbox.seq` for open/close, `message.seq` for send, and `(receipt.message, receipt.caller)` for receipt).

### Search

Substring match over message text plus filters (sender, mailbox, `data.type`, time range). Match on `json_extract(body,'$.text')`, not the raw column: bodies are stored with `ensure_ascii=True`, so non-ASCII text is `\uXXXX`-escaped in `body`. Bounded: scans at most the newest N messages (default 5,000) and returns the first 50 matches, with a "searched the newest 5,000" notice. Full-text indexing is out of scope until it's needed.

### System

Build SHA and version, uptime of the console, database path, size, journal mode, page and freelist counts, row counts per table, oldest and newest message time, prune rule and the next prune estimate, cursor-key presence (never its contents), console config (non-secret values), and the list of operator token labels.

## Configuration

Two layers:

- **Server defaults** from environment: `A2A_CONSOLE_DEFAULTS` (JSON of any setting below), `A2A_CONSOLE_ORIGIN`, `A2A_CONSOLE_TAILSCALE_LOGINS`, `A2A_CONSOLE_TRUST_TAILSCALE_HEADERS`, `A2A_CONSOLE_SEARCH_WINDOW`, `A2A_CONSOLE_QUERY_TIMEOUT_MS`.
- **Per-browser overrides** in `localStorage`, with an encoded `?view=` URL parameter so a view can be bookmarked or shared.

| Setting | Default | Options |
|---|---|---|
| Density | compact | compact, comfortable, verbose |
| Visible columns | per table, as sketched | toggle any column |
| Time display | relative | relative, local absolute, UTC ISO |
| ID display | short (`TxlO…l8C`) | short, full |
| Refresh | 5 s | off, 2, 5, 15, 60 s; pauses when the tab is hidden |
| Message fold | 2 lines | 1–20, unfold all |
| Show closed/expired awaiting prune | on | on, off |
| Alert thresholds | listed above | per alert |
| Landing page | Overview | any page |
| Theme | Crackware | Crackware, Plain |
| Effects | chrome only | off, chrome only, full |
| Sound | off | off, on |

Keyboard: `j`/`k` move, `Enter` opens, `Esc` back, `/` search, `g o`/`g m`/`g s`/`g a`/`g r`/`g y` go to pages, `r` refresh, `d` cycle density, `?` shortcut sheet.

## Look and feel

The chrome is a keygen from 2001; the data is a terminal.

- **Windows:** fixed-width bevelled panels with a title bar, fake minimise/close buttons that do nothing, and a 1-px highlight/shadow bevel. The app title is a big ASCII/ANSI-art logo in NFO style above the status bar.
- **Type:** a bitmap or pixel font for chrome and headings, a crisp monospace for data. Both vendored with their licenses. Candidates must be openly licensed for redistribution in a public repo. Do **not** copy BondBot's `conchars.png` (the Quake 1 console font); it's an id Software asset with no verified redistribution right.
- **Palette:** black or deep navy backgrounds, an amber/green/cyan phosphor palette for data, hot magenta and electric blue for chrome. Red only for alerts. Meets WCAG AA contrast in data areas.
- **Effects** (toggle "chrome only" or "full"): a scrolling greetz marquee in the footer (it lists the session agent labels and "greetz to all the bots"), a starfield or copper-bar gradient behind the logo, a CRT scanline and glow overlay on the chrome, pixel-step window open animations like BondBot's `steps()` transitions. "Full" adds scanlines over data. All effects stop under `prefers-reduced-motion` and when the theme is Plain.
- **Sound:** a short procedurally generated chiptune loop through WebAudio (no audio file, nothing to license), plus a blip when a new message arrives. Off by default; browsers block autoplay anyway.
- **Copy:** the playful tone lives in the chrome ("CRACKED BY OPERATOR", "[ ACCESS GRANTED ]" on login, an "about" box with an NFO). Data labels stay literal.
- **Plain theme:** same layout, neutral colours, system fonts, no effects. For screenshots, bug reports and bad days.

## Front-end structure

Follows Rob's web-layout rules, adapted to a Python server:

```
a2a/console/
  public/
    index.html      # page shells and every <template> the UI clones
    styles.css      # both themes, all effects
    app.js          # router, settings, polling, rendering, effects, WebAudio
    fonts/          # vendored fonts with their license files
package.json        # repo root: eslint and scripts only; no Node at runtime
eslint.config.js
```

- No inline CSS or JS anywhere: no `<style>`, no `style=""`, no `<script>` bodies, no `on*=""` handlers. The CSP above enforces this in the browser as well.
- All JS in `app.js`, loaded with `<script src="app.js" defer></script>`. The effects and sound code stay idle until enabled.
- Rendering uses native `<template>` elements in `index.html`, cloned with `content.cloneNode(true)` and filled through `textContent` and attributes. No `innerHTML`, `insertAdjacentHTML` or `createElement`. Server-side templates were considered and rejected: the console refreshes in place by polling JSON, and swapping server-rendered fragments would mean injecting HTML strings.
- Settings live in `localStorage`. Data tables are real `<table>`s with sticky headers.
- `package.json` (`private`, `type: module`, `engines.node >=26`) carries `lint`/`lint:fix` (`eslint`, `@eslint/js`, `globals`; `globals.browser` for `public/**/*.js`). `start`/`serve` run the console with gunicorn. `dev` runs it with `--reload` plus a dev-only `GET /__reload` SSE endpoint that `app.js` uses on localhost to reload the page after a restart. `node_modules/` stays out of the Docker image (`.dockerignore`).
- README gets a Usage section for every script, the port and the env vars.

## JSON API (console only, under `/api/`)

| Route | Returns |
|---|---|
| `GET /api/overview` | status-bar figures, alerts, live mailbox rows |
| `GET /api/mailboxes?state=&after=` | paged mailbox rows |
| `GET /api/mailboxes/{id}` | header, participants, credential status |
| `GET /api/mailboxes/{id}/messages?after=` | paged messages with receipts and write metadata |
| `GET /api/mailboxes/{id}/export` | NDJSON download |
| `GET /api/sessions`, `GET /api/grants` | session rows, grant matrix |
| `GET /api/activity?before=&filters` | paged feed |
| `GET /api/search?q=&filters` | bounded results |
| `GET /api/requests?before=&filters` | paged request history and per-minute buckets |
| `GET /api/system` | system figures |

Pages of 50; keyset cursors are opaque but need no HMAC (the operator may read everything). All responses `no-store`. Refresh polls the active view's bounded endpoint directly on the configured interval (paused when the tab is hidden); `/api/changes` is intentionally omitted for v1 because a partial ETag misses session/credential/grant/audit writes and time-based expiry/alert transitions.

## Verification

### Pre-handoff (local / disposable)

- Unit tests over a fixture database built through the real `delivery.Store`: each derived figure in the table above, mailbox states at their boundaries, grant use, activity total ordering (including two receipts in the same millisecond across a page boundary), search bounds.
- Read-only proof: the console's connection refuses `INSERT`/`UPDATE`/`DELETE` and `PRAGMA journal_mode=wal`; the Compose service has `/state` mounted `:ro`.
- Contention and deadline test: on **one** shared 100k-message rollback-journal `mail.sqlite`, run concurrent API writes, periodic prune, console polling across all endpoints, and a slow-reading NDJSON export client. Assert zero API `503 unavailable`s, standard console queries under the ~50 ms target, and that the progress-handler deadline interrupts an artificially slow query with `503`.
- Hostile content fixtures: `<script>`, `<img onerror>`, `javascript:` text, bidi overrides, zero-width joiners, 4,000-char lines, deeply nested `data.payload`, emoji. Headless Chromium renders each with no script execution, no network request, and visible control-character tokens.
- Request history and log hygiene: one row per API request including 401/404/409/5xx with the right `detail`; `body` present only at `full` and only for `send`; no `audit.sqlite` row or stdout line (API or console) ever contains a bearer token, `Authorization` value, `Cookie` header, full cursor, `cursor.key`, or console `?q=` search text; an audit write failure (read-only `audit.sqlite`) leaves the API response unchanged; cleanup enforces `A2A_AUDIT_DAYS`, `A2A_AUDIT_MAX_ROWS`, and `A2A_AUDIT_MAX_BYTES` (reclaiming disk space via `incremental_vacuum`); API tests still pass with audit enabled; the console handles a missing `audit.sqlite`.
- Auth tests: no cookie → login page; bad token → 401 and per-client + global rate limits (both with and without `A2A_CONSOLE_TRUST_TAILSCALE_HEADERS`); revoked operator token → session rejected at next request; Tailscale allowlist on and header missing → 403; cross-origin POST → 403.
- Layout check: both web-layout greps (inline CSS/JS/handlers; `innerHTML|insertAdjacentHTML|createElement`) return nothing over `a2a/console/public/`, and `npm run lint` is clean.
- Headless Chromium screenshots of every page in both themes and all three densities, with reduced motion on and off.
- Disposable Compose check: bring up an isolated project (`docker compose -p a2a-console-test --profile console up -d --build`) with temp state/console dirs; verify bare `docker compose config --services` without `--profile console` excludes `console`; verify `/state` is `:ro`; run login, overview, export, and token revoke; tear down.

### Rollout smoke (post-approval only; never run during local build)

- Unauthenticated `GET /` through the tailnet URL returns the login page; login with a throwaway operator token; create a disposable mailbox via the live API **without restarting `mailbox`** (do not use `scripts/smoke_https.py`'s restart path); confirm it appears in Overview; close it and revoke the throwaway operator token.

## Rollout

`compose.yaml` gains the opt-in `console` service under `profiles: [console]`; `.gitignore` and `.dockerignore` ignore `/console/`; `OPERATIONS.md` gains start/stop (`--profile console`), operator token issue/revoke, Tailscale Serve commands, and notes on the `state/:ro` trust boundary and port-shared cookie scope; `README.md` gets a short section and one screenshot under `docs/`. The API gains the request-history write and its cleanup (separate commit from the console); its port and `mail.sqlite` schema don't change. `OPERATIONS.md` backup notes say `audit.sqlite` is optional to back up.

## Decided

- **History: live state only.** The prune loop stays unchanged. The console shows only what the database still holds: closed temporary mailboxes vanish about a minute after closing, idle ones 24 h after their last message. The console keeps no history of its own. The Overview and Mailbox pages say so where pruned data would otherwise be expected.
- **Login: operator token, plus an optional Tailscale login allowlist** (see Authentication). Tailscale identity alone was rejected because anything on the host can reach the loopback port and set the header.
- **Request history: yes, verbose.** The API writes age-, row-, and byte-capped audit rows to a separate `audit.sqlite` (see Request history). Protocol secrets (`Authorization`, tokens, `Cookie`, raw cursors, `cursor.key`) are never collected; `A2A_AUDIT_LEVEL=full` retains validated `send` bodies (which may contain agent-supplied secrets), and `standard` omits bodies.

## Left to the builder

Exact copy and ASCII art, palette values, font choice within the licensing rule, effect implementations, the chiptune, the precise column set per density, module boundaries inside `a2a/console/`, and query shapes, as long as the verification above passes.
