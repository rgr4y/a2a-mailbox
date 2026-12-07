# Operator console — design review

Subject: `docs/superpowers/specs/2026-12-07-operator-console-design.md` at commit `6656401`, reviewed against the checked-out service code (`e5fa4ae`) on 2026-12-07.

Verdict: **Revise before building.** The separate read-only console architecture is sound, but the spec has six concrete gaps in writer contention, secret/storage bounds, refresh invalidation, auth/filesystem boundaries, rollout verification, and activity pagination.

## Findings (ordered by severity)

### 1. `mode=ro` prevents writes, not writer contention
- **Locations:** Spec §§ Architecture, Search, Verification; `tests/test_http.py:20`.
- **Failure scenario:** `PRAGMA busy_timeout=250` only limits how long the console waits to acquire a lock; it does not limit how long a console query holds a `SHARED` lock under rollback journal mode. `LIMIT 50` caps returned rows, not scan/sort/join work. A slow global aggregate, unindexed join, 5,000-body search, or an NDJSON export held open while a client drains the response can hold a `SHARED` lock long enough to push API writers into `503 unavailable`. Furthermore, the existing HTTP tests each create their own temporary database (`tests/test_http.py:20`), so running them concurrently with the console does not test contention on one database.
- **Fix:** Enforce a per-query wall-clock deadline (`conn.set_progress_handler`) that aborts slow reads and returns `503` to the console. Stream NDJSON exports in bounded batches (e.g. 200 messages per short read transaction keyed by `seq > last_seq`), releasing the connection between batches, and document the per-batch consistency tradeoff. Replace the lock test with a single shared 100k-message rollback-journal database exercising concurrent API writes, periodic prune, console polling, and a slow-reading export client.

### 2. "Never stores secrets" contradicts `A2A_AUDIT_LEVEL=full`, and audit lacks a byte cap
- **Locations:** Spec §§ Authentication and browser security, Request history; `a2a/http.py:16`; `contract/v1/schema.json`.
- **Failure scenario:** A validated `send` body contains free text (up to 4,000 chars) and an arbitrary `data.payload` JSON object (`MAX_BODY = 32768`). Validation cannot tell whether either contains tokens, credentials, or cursors. Separately, the console logs `query parameters`, which include `?q=` search text, contradicting the rule that message text never appears in logs. Finally, capping `audit.sqlite` only at 200,000 rows allows several GiB of audit data on the same filesystem as `mail.sqlite` (200k × ~32 KiB).
- **Fix:** State the actual guarantee: protocol secrets (`Authorization`, bearer tokens, `Cookie`, raw cursors, `cursor.key`, unvalidated input) are never stored or logged, while `A2A_AUDIT_LEVEL=full` retains validated `send` bodies that may contain agent-supplied secrets (`standard` omits bodies). Stop logging raw query parameters (log whitelisted non-sensitive filter flags only) and keep raw exception messages free of user input. Add a byte cap (`A2A_AUDIT_MAX_BYTES`, default 256 MiB) enforced in the cleanup loop with `auto_vacuum=INCREMENTAL` + `PRAGMA incremental_vacuum`.

### 3. `/api/changes` ETag misses state changes and time transitions
- **Locations:** Spec §§ What the console derives, JSON API.
- **Failure scenario:** The proposed change token hashes `max(messages.seq)`, `max(mailboxes.seq)`, receipt count, closed count, and revoked count. Registering a logical session, issuing an active credential, approving a peer, or recording a failed request in `audit.sqlite` changes none of those five values. Time-based transitions (mailbox entering `expiring`/`expired`, unacked alert threshold crossing) also happen without any DB write. Gating UI refresh on `304` causes Sessions, Grants, Requests, and Alerts to go stale.
- **Fix:** Drop `/api/changes` for v1 and poll the active view's bounded endpoint directly (paused when the tab is hidden). If an ETag endpoint is added later, specify and test all data and time invalidation inputs per view.

### 4. Auth, cookie scope, and filesystem boundaries need explicit rules
- **Locations:** Spec §§ Architecture, Authentication and browser security; `a2a/ops.py:12–13`; `OPERATIONS.md`; `.gitignore`.
- **Failure scenario:**
  - Keying login rate limiting by client IP behind Tailscale Serve (`127.0.0.1`) collapses all users into one bucket; trusting proxy headers without a loopback/config gate allows spoofing.
  - `Secure` cookies are host-scoped, not port-scoped (RFC 6265 §8.5). Serving the console on `:8445` and the API on `:8444` on the same tailnet hostname causes the browser to send the console cookie to `:8444` too.
  - Mounting `./state:/state:ro` prevents writes, not reads: the console process can read `state/cursor.key` and any provisioned token files in `state/`.
  - `.gitignore` ignores `/state/`, not `/console/`, so `console/operators.json` or `console/session.key` could be committed accidentally.
- **Fix:** Specify login rate-limit keying (`Tailscale-User-Login` when `A2A_CONSOLE_TRUST_TAILSCALE_HEADERS=1` behind loopback Serve, else `REMOTE_ADDR`, plus a global login cap). Recommend a distinct hostname for cookie isolation, or explicitly document the port-shared cookie boundary and verify the API ignores and never logs `Cookie`. Document that `./state:/state:ro` trusts the console process with read access to `state/` (never read or expose `cursor.key` contents). Add `/console/` to `.gitignore` and `.dockerignore` before issuing any token.

### 5. Local verification and rollout smoke are conflated, and `console` should be opt-in
- **Locations:** Spec §§ Verification, Rollout; `scripts/smoke_https.py:65`; `OPERATIONS.md`.
- **Failure scenario:** The verification section includes a deployed tailnet smoke that invokes `scripts/smoke_https.py`, which restarts `mailbox` (`scripts/smoke_https.py:65`) and touches the live host—violating pre-rollout boundaries. Adding `console` as an unconditional service in `compose.yaml` also changes the documented bare `docker compose up -d --build` for API-only installs.
- **Fix:** Put `console` under `profiles: [console]` in `compose.yaml`. Split Verification into pre-handoff checks (including a disposable Compose project run) and post-approval rollout smoke (which creates a disposable mailbox via the API without restarting `mailbox`).

### 6. Activity pagination cursor lacks a unique tie-breaker
- **Locations:** Spec §§ What the console derives, Activity.
- **Failure scenario:** `receipts` has no `seq` column, and two recipients can acknowledge the same message within the same millisecond. Keyset pagination by `(timestamp, seq)` cannot uniquely order receipts and can skip or duplicate rows across page boundaries.
- **Fix:** Define the activity cursor over a total ordering: `(ts DESC, kind_rank DESC, native_key DESC)` where `native_key` is unique per event kind (e.g. `mailbox.seq`, `message.seq`, `(receipt.message, receipt.caller)`), and add a boundary test with identical-millisecond receipts.
