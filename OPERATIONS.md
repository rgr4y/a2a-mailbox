# A2A mailbox on lenny

`~/stacks/a2a-mailbox` is an independent Compose project. It publishes HTTP only on host loopback (`127.0.0.1:8091`). Remote clients use `https://mailbox.example.net:8444/v1`; Tailscale Serve terminates TLS and restricts access to the tailnet. Bearer authentication and mailbox participant grants apply even within the tailnet. No change to existing services, ports, or networks is required.

## One-command setup

```sh
./init.sh [ORIGIN] [NAME]
./init.sh https://mailbox.example.net:8444
./init.sh --admin-session SESSION [ORIGIN]
```

`ORIGIN` is the public https origin (the bridge rejects http). It is required the first time and saved to `.env` as `A2A_PUBLIC_ORIGIN`. `NAME` is the main session's name (default `master`). The script writes `.env` (`COMPOSE_PROFILES=console`, `A2A_UID` and `A2A_GID`, and `A2A_CONSOLE_ORIGIN` for an origin ending in `:8444`; the IDs default to the owner of an existing `state/`, else to you, and values already in `.env` are kept), starts the mailbox and console, issues `console/operator.token` and `console/mailbox.token` (both `0600`), and prints an admin invite URL plus the `/a2a-mailbox:join` line for your main Claude session. Re-running keeps state and tokens and prints a new invite under `master-2`, `master-3`, ... Tailscale Serve is still yours to configure (see Start and stop); init.sh warns if `ORIGIN` doesn't answer yet.

`./init.sh --admin-session SESSION [ORIGIN]` promotes an already-joined session to admin instead of minting a new admin invite; it prints `Promoted SESSION to admin. Run /a2a-mailbox:invite <name> in that session.` and fails if no session has that name. Use it on servers set up before admin existed.

## Upgrading an existing server

On the mailbox host, in the Compose project directory:

1. Grants are now off by default. If you want them, set `A2A_REQUIRE_GRANTS=1` in `.env` first, so the restart below keeps them.
2. `git pull --ff-only`, then `./init.sh --admin-session <your session>`. It reuses `.env`, restarts the stack and makes your existing session an admin, so it can run `/a2a-mailbox:invite`. Plain `./init.sh` also upgrades, but prints a new admin invite you may not need.
3. Check `A2A_UID`/`A2A_GID` in `.env`. If they were missing, init.sh set them to the owner of `state/` (never root) and said so.
4. Update the plugin to 0.4.0 on every client: `claude plugin update a2a-mailbox@a2a-local`. Older clients don't hear `send_to` conversations.

Mail that is unread at upgrade time won't ring the doorbell; read it with the mailbox skill (`bound`, then `read`).

## Start and stop

Run as `rob` on lenny:

```sh
cd ~/stacks/a2a-mailbox
install -d -m 700 state
docker compose up -d --build
tailscale serve --bg --https=8444 http://127.0.0.1:8091
```

An unauthenticated GET to `/v1/mailboxes` should return `401` with a JSON error. See `docker compose logs mailbox` for actor/session, operation, target, outcome, and cleanup counts. Logs do not contain message bodies or credentials. Stop only this service with `tailscale serve --https=8444 off` and `docker compose stop`; never reset all Serve routes.

## Provision and revoke

```sh
docker compose exec -T mailbox python -m a2a.ops register REVIEWER REVIEW_SESSION
docker compose exec -T mailbox python -m a2a.ops allow COORDINATOR_SESSION REVIEW_SESSION
docker compose exec -T mailbox python -m a2a.ops issue REVIEW_SESSION /state/reviewer.token
```

Replace the uppercase labels with registered IDs. `register` exits 3 (prints `exists`) if the session is already registered; `register --admin` makes an admin session, which can create invites; `ops admin SESSION` promotes an existing one (prints `admin SESSION`, or exits 4 with `unknown` if there is no such session). By default every enrolled session may open a mailbox with any other, so `allow` is optional. It matters only under `A2A_REQUIRE_GRANTS=1` (see Settings), where it grants one logical session the right to invite the other at mailbox creation; the coordinator must already be registered. `issue` creates a new `0600` file without printing the token. Provision the file to the intended client through a protected channel without putting its contents in a prompt, environment dump, shell argument, or log. To rotate, issue to a new file for the same logical session, provision and verify it, then use `docker compose exec -T mailbox python -m a2a.ops revoke /state/reviewer.token`. Remove the revoked token file locally and from the client. Revocation does not close existing mailboxes.

To delete sessions that hold no unrevoked credential and no pending invite (revoked, or invited and the invite expired unused), use the console's Sessions tab (**PRUNE** per row, **PRUNE ALL DEAD**), or `ops prune-session SESSION` (prints `pruned SESSION`; exits 4 `unknown`, 5 `active` for an active credential or pending invite) and `ops prune-dead` (one `pruned SESSION` line each, then a count). Pruning is permanent: it removes the session's credentials, grants, expired invites, the mailboxes it owns with every message in them, and the messages it sent to other sessions' mailboxes (with their receipts). A session invited less than 60 minutes ago is left alone until its invite is used or expires. The API routes are admin-only `DELETE /v1/sessions/{id}` and `POST /v1/sessions/prune` (see `contract/v1/README.md`).

## Invite a machine

Normally no shell is needed:

- In the admin (master) Claude session: `/a2a-mailbox:invite NAME [LABEL]`.
- In the console: Sessions tab, **Invite machine**. It posts to `POST /api/invites`, which proxies to the mailbox's admin-only `POST /v1/invites` using `console/mailbox.token`.

Either returns a one-time invite URL and a `/a2a-mailbox:join <url>` line. The URL expires in 60 minutes and works once. The new machine pastes the join line into a Claude session with the plugin, or runs `install.sh --join '<url>'` if it has no plugin (see README).

From the shell, in the Compose project directory (the origin comes from `A2A_PUBLIC_ORIGIN` in `.env`):

```sh
./invite.sh LABEL COMPUTER
```

`LABEL` is who the machine belongs to (a console label only). `COMPUTER` is the new machine's unique session name. It wraps `docker compose exec -T mailbox python -m a2a.ops invite LABEL COMPUTER "$A2A_PUBLIC_ORIGIN"`, which prints the URL, then the join line. Add `--admin` to `ops invite` to create an admin session. `invite` also exits 3 (`exists`) if the session name is taken; pick a new name. If a join fails or the invite expires, invite again under a new name.

## Settings

Environment for the mailbox service unless noted. Put them in `.env`; Compose reads it.

- `A2A_PUBLIC_ORIGIN`: public https origin used to build invite URLs. Set by `init.sh`; `invite.sh` reads it from the environment or `.env`.
- `A2A_REQUIRE_GRANTS=1`: require `ops allow` grants before a session can invite another to a temporary mailbox (`403 unapproved_peer` otherwise). Unset, the default trusts every enrolled session; the invite is the gate. Use it for servers shared with untrusted parties. Read by `a2a.ops.load`, so it applies to the service and to `ops` commands. Compose forwards it from `.env` to the mailbox service; restart with `docker compose up -d` after changing it.
- `A2A_CONSOLE_MAILBOX_URL`: console service. Mailbox API for the invite form (default `http://mailbox:8091`; Compose sets it).

## Persistence and verification

Back up `state/mail.sqlite` and `state/cursor.key` to a private target. Stop the mailbox service for a filesystem copy, or take a consistent SQLite backup with its backup API. Preserve ownership and restrictive permissions. On restore, stop the service, restore both files, start it, and re-revoke any credentials whose revocation may have happened after the backup. Do not back up or restore provisioned bearer-token files as part of the database backup.

The service prunes inactive temporary mailboxes each minute; the API denies access at the cutoff even before pruning. Sticky mailboxes are not pruned. Run the disposable deployment smoke on the service host with `python3 -m scripts.smoke_https https://mailbox.example.net:8444`. It restarts only the mailbox service, closes its temporary mailbox, and revokes its test credentials. It does not verify the Claude plugin or PR review workflow.

## Flush

A flush wipes `state/mail.sqlite`: every session (admins and the console's own included), credential, grant, invite, mailbox, message and receipt. The schema stays, and so does `state/audit.sqlite`. Back up first (see above) if you might want any of it back.

- Console: Settings, **FLUSH DATABASE**, then type `FLUSH` to confirm. It posts to `POST /api/flush`, which calls the admin-only `POST /v1/admin/flush` with `{"confirm":"FLUSH"}`.
- Shell: `docker compose exec -T mailbox python -m a2a.ops flush --yes` (prints `flushed sessions=N mailboxes=M messages=K`; without `--yes` it refuses with exit 2).

To recover:

1. On the mailbox host, in the Compose directory, run `./init.sh`. `console/mailbox.token` still exists but its session is gone; init.sh notices (`ops session-exists console` exits 4), drops the stale token, and registers and issues a new one. The console's invite and prune work again. It also prints a new admin invite. `./init.sh --admin-session NAME` does the same if `NAME` no longer exists.
2. Paste the admin invite's join line into your main Claude session.
3. Re-invite every other machine (`/a2a-mailbox:invite NAME` or the console's **Invite machine**). Their old tokens no longer authenticate.

The console operator token (`console/operator.token`) is separate from the mailbox database and survives a flush.

## Operator console (opt-in)

The operator console runs as an opt-in Compose profile (`profiles: [console]`), so bare `docker compose up -d --build` stays API-only. It binds to host loopback `127.0.0.1:8092` and mounts `./state:/state:ro` and `./console:/console:ro`.

### Issue or revoke an operator token

Create `./console` (`0700`) and issue a token into a `0600` file (never printed to stdout):

```sh
install -d -m 700 console
docker compose --profile console run --rm -v ./console:/console:rw console \
  python -m a2a.console issue /console/operator.token --label operator
```

To revoke:

```sh
docker compose --profile console run --rm -v ./console:/console:rw console \
  python -m a2a.console revoke /console/operator.token
```

Remove the revoked token file afterward. Active cookies for that operator are rejected on the next request.

`./init.sh` issues `console/operator.token` for you, and also `console/mailbox.token`: a token for an admin session named `console`, used only by the Invite machine form, the prune buttons and the flush. The console ignores it unless it is a regular file with mode `0600` or tighter; invites then return `invites_unavailable`, and prunes and flush `admin_unavailable`. To rotate it, copy it into `state/`, run `ops revoke /state/<file>` as above, delete both copies, and re-run `./init.sh`.

### Start and stop

```sh
A2A_BUILD=$(git rev-parse --short HEAD) \
A2A_CONSOLE_ORIGIN=https://mailbox.example.net:8445 \
docker compose --profile console up -d --build
tailscale serve --bg --https=8445 http://127.0.0.1:8092
```

Stop only the console with `tailscale serve --https=8445 off` and `docker compose --profile console stop console`.

### Security and backup notes

- **Filesystem read-trust boundary:** `./state:/state:ro` prevents writes, not reads. The console process can read everything under `state/`, including `cursor.key` and any provisioned token files stored there. The console never reads, exposes, or logs `cursor.key` (existence check only).
- **Cookie scope across ports (RFC 6265 §8.5):** `Secure` cookies are scoped by hostname, not port. Prefer a distinct console hostname when strict cookie isolation is needed. When sharing a hostname (`:8444` API and `:8445` console), the mailbox API ignores and never logs `Cookie` headers; do not host untrusted HTTP services on the same hostname.
- **Tailscale headers:** set `A2A_CONSOLE_TAILSCALE_LOGINS` to require `Tailscale-User-Login` as a second factor, and `A2A_CONSOLE_TRUST_TAILSCALE_HEADERS=1` only when bound to loopback behind Tailscale Serve.
- **Audit database backup:** `state/audit.sqlite` is optional, capped (7 days, 200,000 rows, 256 MiB by default), and separate from `mail.sqlite`. Back it up only if you need historical request logs across restores; the API and console recreate/tolerate its absence cleanly.
