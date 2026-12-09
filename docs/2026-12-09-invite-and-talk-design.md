# Invite and talk: design

Status: approved direction from Rob, 2026-12-09 ("add everything, break it up into atomic work for bots"). Calls marked **(Claude's call)** are open to veto.

## Goal

One command on the host initialises the mailbox. It prints an invite URL and a slash command to paste into any a2a-enabled Claude session. After that, every invite and every conversation happens from an agent session or the operator console. Nobody runs `docker compose exec`.

**Anti-goal:** any normal-path step that needs the operator to run a command inside the container, edit a database, or copy a mailbox ID between agents.

## User flow

**Fastest path:** in any Claude session with the plugin, run `/a2a-mailbox:setup`. The agent detects Docker, uv, Tailscale, SSH hosts and any existing server. It asks only what it can't decide (where to host, console yes or no, public address), runs the steps below for you, and ends with the invite URL and the join command (plan Task 10).


1. **On the host, once:** `./init.sh https://lenny.tail018dd0.ts.net:8444`. It starts the stack (mailbox + console), creates the admin invite and prints:
   ```
   Invite (expires in 60 min, works once):
     https://lenny…:8444/#<code>
   Paste into your main Claude session:
     /a2a-mailbox:join https://lenny…:8444/#<code>
   No plugin yet? On that machine run:
     curl -fsSL …/install.sh | sh -s -- --join 'https://lenny…:8444/#<code>'
   Console: https://lenny…:8445/  (token: ./console/operator.token)
   ```
   Running it again on a host that is already set up restarts the stack, prints a fresh admin-capable invite under a new name, and never resets state.
2. **In the master session:** `/a2a-mailbox:join <url>`. That session is now the admin.
3. **Inviting another machine:** tell the master session "invite laptop2". It runs `/a2a-mailbox:invite laptop2` (or the `invite` tool) and prints the same URL + slash-command pair. Alternatively, use **Invite machine** on the console's Sessions tab.
4. **Talking:** "tell laptop2 the build is green". The agent calls `send_to(peer="laptop2", text=…)`. The receiving session's hook finds the new conversation, binds it and nudges its agent to read.

## Component flow

Solid lines exist today. Dashed lines and nodes marked **NEW** are proposed.

```mermaid
flowchart LR
  subgraph Host["Host (lenny) — ~/stacks/a2a-mailbox"]
    INIT["init.sh NEW<br/>start stack, admin invite,<br/>console token"]
    INV["invite.sh<br/>(kept, prints slash cmd NEW)"]
    OPS["a2a.ops CLI<br/>init / register / issue / invite"]
    subgraph Stack["docker compose (one stack)"]
      API["mailbox API :8091<br/>/v1/mailboxes, /v1/session,<br/>/v1/enroll,<br/>/v1/invites NEW, /v1/peers NEW"]
      CON["operator console :8092<br/>read-only views,<br/>Invite machine NEW"]
      DB[("state/mail.sqlite<br/>sessions(+admin NEW), credentials,<br/>invites, mailboxes(+participants out NEW)")]
      AUD[("state/audit.sqlite")]
    end
    TS["Tailscale Serve<br/>:8444 → 8091, :8445 → 8092"]
  end

  subgraph Client["Each Claude Code / Codex machine"]
    INS["install.sh --join<br/>(curl one-liner)"]
    subgraph Plugin["a2a-mailbox plugin"]
      SK["skills: mailbox, doctor,<br/>join NEW, invite NEW"]
      MCP["bridge.py mcp<br/>doctor, open_sticky, bind, read, send…<br/>join NEW, invite NEW, peers NEW, send_to NEW"]
      HK["bridge.py hook<br/>SessionStart / UserPromptSubmit<br/>auto-bind new conversations NEW"]
    end
    CFG[("~/.config/a2a-mailbox<br/>default.json + default.token")]
    ST[("~/.local/state/a2a-mailbox<br/>per-session bindings/cursors")]
  end

  OPER(["Rob in browser"]) --> TS
  TS --> CON
  TS --> API
  INIT --> OPS --> DB
  INIT -.-> CON
  INV --> OPS
  API --> DB
  API --> AUD
  CON --> DB
  CON --> AUD
  CON -. "POST /v1/invites<br/>(console admin token) NEW" .-> API
  INS --> SK
  INS --> MCP
  SK --> MCP
  MCP -- "HTTPS + bearer" --> TS
  HK -- "HTTPS + bearer" --> TS
  MCP --> CFG
  MCP --> ST
  HK --> ST
  MCP -. "join: POST /v1/enroll NEW in-session" .-> TS
```

How an invite flows, end to end:

```mermaid
sequenceDiagram
  participant R as Rob
  participant M as Master session (admin)
  participant A as Mailbox API
  participant N as New session
  R->>M: "invite laptop2"
  M->>A: POST /v1/invites {name: laptop2}
  A-->>M: url + "/a2a-mailbox:join url"
  M-->>R: prints both
  R->>N: pastes /a2a-mailbox:join url
  N->>A: POST /v1/enroll {code}
  A-->>N: token (written to 0600 file, never shown)
  R->>M: "tell laptop2 hello"
  M->>A: GET /v1/peers, POST /v1/mailboxes {temporary, [laptop2]}, POST …/messages
  N->>A: hook: GET /v1/mailboxes → new conversation → auto-bind
  N-->>R: "A mailbox message is waiting" → read
```

## Decisions

- **Trust by default** (Claude's call, matching Rob's "no operator steps"). Any session on a server may open a temporary mailbox with any other session. `A2A_REQUIRE_GRANTS=1` restores the `approved_peers` check for servers shared with untrusted parties. The invite is the security gate.
- **Admin role.** New column `logical_sessions.admin` (0/1). Admins can create invites over the API. Sessions joined from the `init.sh` invite are admins. Invites made by an admin create non-admin sessions unless `admin: true` is requested.
- **Invite API.** `POST /v1/invites`: authenticated, admin only, `Idempotency-Key` like the other POSTs. Body `{"name": "<session id>", "label": "<agent label>"?, "admin": false?}`. `label` defaults to the caller's own label.
  - Responses:
    - `201 {"session","url","join","expires_at"}`, where `join` is the slash command line.
    - `403 forbidden` if the caller is not an admin.
    - `409 conflict` if the name is taken.
    - `503 unavailable` if `A2A_PUBLIC_ORIGIN` is not configured on the server.
  - Neither the URL nor the code is ever audited or logged.
- **Peer discovery.** `GET /v1/peers`, authenticated, returns `{"items":[{"session","agent"}]}`: every other registered session that has an active credential.
- **Conversations.** Temporary `Mailbox` objects gain a `participants` array (every session in the mailbox, owner included), so both sides can find their shared conversation. `send_to` reuses an active temporary mailbox whose participant set is exactly {me, peer}, and creates one otherwise.
- **Receiving.** Once a session holds a token and has bound at least one mailbox or called a mailbox tool (Claude's call: being joined counts as opted in), its hooks also list accessible mailboxes. Temporary mailboxes it is a participant in are auto-bound, so new conversations ring the doorbell. Still one or two GETs per prompt, within the existing 2 s hook budget.
- **Join from inside a session.** The MCP `join(invite)` tool runs the same enroll logic as `bridge.py enroll`: claim the token file first, then redeem, then write the profile. The invite code passes through the model context. That is acceptable for a one-time, 60-minute code the user pasted anyway. The bearer token never does.
- **Console invite button.** The console keeps its read-only database mount. It calls the mailbox API internally (`http://mailbox:8091/v1/invites`) with its own admin bearer token from `console/mailbox.token`, which `init.sh` issues. The new console write route is `POST /api/invites`, protected by operator cookie, origin check and the Tailscale check, the same as `/login`.

## Non-goals (later)

Revoking or renaming sessions from the console or tools, tunnels, Codex auto-install, rate limiting.

## Plan

`docs/superpowers/plans/2026-12-09-invite-and-talk.md`
