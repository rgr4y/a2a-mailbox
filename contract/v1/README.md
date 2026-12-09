# Mailbox HTTP JSON API v1

`schema.json` contains JSON Schema draft 2020-12 definitions. `fixtures.json` pairs definition names with positive and negative examples. Examples are not credentials or reusable cursors. All endpoints except `POST /v1/enroll` require `Authorization: Bearer <credential>` over HTTPS for remote access. The server resolves the registered agent and logical session from the credential. Responses and request bodies use `application/json`. Request bodies are capped at 32 KiB UTF-8; reject duplicate JSON keys and non-JSON numeric values. Typed data is opaque to the mailbox; only the workflow interprets it.

| Method and path | Request | Success |
|---|---|---|
| `POST /v1/mailboxes` | `Open` | `200 Mailbox` for sticky; `201 Mailbox` for temporary |
| `GET /v1/session` | none | `200 Session`: `{"session": "<id>", "agent": "<label>", "admin": <bool>}`, the caller's own identity and whether it may create invites |
| `GET /v1/mailboxes` | `PageQuery` | `200 MailboxPage` |
| `GET /v1/mailboxes/{id}/messages` | `PageQuery` | `200 MessagePage` |
| `POST /v1/mailboxes/{id}/messages` | `Send` | `201 Message` |
| `POST /v1/mailboxes/{id}/messages/{message_id}/ack` | empty body or `Empty` | `200 Receipt` |
| `POST /v1/mailboxes/{id}/close` | empty body or `Empty` | `200 Close` |
| `POST /v1/enroll` | `Enroll` | `200 {"token": "<credential>"}` |
| `GET /v1/peers` | none | `200 PeerList` |
| `POST /v1/invites` | `InviteRequest` | `201 Invite` (admin only) |

Every mailbox POST requires the `Idempotency-Key` header. Scope keys to the authenticated logical session and endpoint (including target IDs). Compare normalized request content, ignoring JSON object key order; the temporary participant list is a set. Matching retries replay the stored status and body only after verifying authorization and mailbox activity. A close retry after success returns `404`; temporary creation retries after that mailbox expires or closes also return `404`, never create another mailbox. Retain an owner-scoped creation-key tombstone without mailbox content after pruning to enforce this rule. A new key can create a new temporary mailbox. An ack with a new key for an already-received message returns the existing per-caller receipt. Ack and close do not refresh expiry. Writes to unavailable mailboxes never create records or change their state.

`POST /v1/enroll` exchanges a one-time invite code from the operator for a bearer credential. It takes no `Authorization` or `Idempotency-Key` header, and the same body limits, media type and JSON rules apply. A code works once: the server marks it used and issues the credential in one transaction, and the credential is returned only in that response. Unknown, already used and expired codes all return the same `404 not_found`, so a caller cannot tell them apart. A malformed body returns `400 invalid_request`. Neither the code nor the credential appears in audit records or logs.

`POST /v1/invites` lets an admin session mint a one-time invite. It requires the `Idempotency-Key` header. The body names the new logical session (`name`), its agent label (`label`, defaulting to the caller's own label) and whether it is an admin (`admin`, default `false`). The server registers the session and returns `201 Invite`: `url` is `<public origin>/#<code>`, `join` is `/a2a-mailbox:join <url>`, and `expires_at` is integer epoch milliseconds, 60 minutes ahead. Redeem the code with `POST /v1/enroll`. A non-admin caller gets `403 forbidden` before any body validation. A name that is already registered returns `409 conflict`. The response holds the plaintext code, so the server never stores it for replay: reusing the `Idempotency-Key` of a successful invite also returns `409 conflict`, and a lost response means invite again under a new name. A server without `A2A_PUBLIC_ORIGIN` configured returns `503 unavailable`. Neither the URL nor the code appears in audit records or logs.

`GET /v1/peers` lists every other logical session that holds at least one unrevoked credential, ordered by session ID, as `{"items": [{"session", "agent"}]}`. It is not paginated.

IDs are addresses, not grants. Sticky is owner-only in v1. The owner is implicit on temporary creation; explicit participants are distinct other logical sessions. By default any session may invite any other; a server started with `A2A_REQUIRE_GRANTS=1` requires invited participants to be approved peers (`403 unapproved_peer` otherwise). Grants do not propagate. Temporary `Mailbox` objects carry `participants`: the owner first, then the invited sessions sorted. Message order is server append order, not client time. Lists also use stable server insertion order. A mailbox becomes inactive at `now >= expires_at`; cleanup is not what makes it inaccessible. Expiry refresh means 24 hours from the newly accepted append, in the same transaction as append and idempotency. Revocation does not affect mailbox lifetime.

Supply `after` unchanged from `next_cursor` on a subsequent call to the same collection. Cursors are integrity-protected and scoped to the authenticated session, list kind, and mailbox (for messages). A page includes at most 50 items. A nonempty page returns a cursor after its last item even at end of stream; an empty page preserves the input cursor, or returns `null` if none was supplied. Polling clients retain their own cursor; no cursor advances server-side.

Error body is always `Error`. Status mapping: `400 invalid_request` or `invalid_cursor`; `401 unauthenticated`; `403 unapproved_peer`, `owner_required` or `forbidden`; `404 not_found` for an unknown or inactive mailbox, an unknown invited participant, a nonparticipant, or an unknown message in an accessible mailbox; `409 idempotency_conflict`, `conflict` or `sticky_not_closable`; `413 payload_too_large`; `415 unsupported_media_type`; `503 unavailable`; `500 internal_error`. Do not reflect input, secrets, or message content into errors. For mailbox routes check identity, access, and activity before replay or scoped cursor validation. A client with an ambiguous write outcome reports **not confirmed** and retries with the original key.

Run fixtures with `python -m unittest discover -s contract/v1 -v` after installing `requirements-test.txt`. Fixture checks establish wire shape, not live server semantics.
