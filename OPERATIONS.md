# A2A mailbox on lenny

`~/stacks/a2a-mailbox` is an independent Compose project. It publishes HTTP only on host loopback (`127.0.0.1:8091`). Remote clients use `https://mailbox.example.net:8444/v1`; Tailscale Serve terminates TLS and restricts access to the tailnet. Bearer authentication and mailbox participant grants apply even within the tailnet. No change to existing services, ports, or networks is required.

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

Replace the uppercase labels with registered IDs; the coordinator must already be registered. `allow` grants one logical session the right to invite the other at mailbox creation. `issue` creates a new `0600` file without printing the token. Provision the file to the intended client through a protected channel without putting its contents in a prompt, environment dump, shell argument, or log. To rotate, issue to a new file for the same logical session, provision and verify it, then use `docker compose exec -T mailbox python -m a2a.ops revoke /state/reviewer.token`. Remove the revoked token file locally and from the client. Revocation does not close existing mailboxes.

## Persistence and verification

Back up `state/mail.sqlite` and `state/cursor.key` to a private target. Stop the mailbox service for a filesystem copy, or take a consistent SQLite backup with its backup API. Preserve ownership and restrictive permissions. On restore, stop the service, restore both files, start it, and re-revoke any credentials whose revocation may have happened after the backup. Do not back up or restore provisioned bearer-token files as part of the database backup.

The service prunes inactive temporary mailboxes each minute; the API denies access at the cutoff even before pruning. Sticky mailboxes are not pruned. Run the disposable deployment smoke on the service host with `python3 -m scripts.smoke_https https://mailbox.example.net:8444`. It restarts only the mailbox service, closes its temporary mailbox, and revokes its test credentials. It does not verify the Claude plugin or PR review workflow.
