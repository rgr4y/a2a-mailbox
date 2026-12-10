# Channels: design handoff

Date: 2026-12-09. Decided with Rob in a grilling session; every item below is a decision unless it sits under **Known gaps**.

## Why

The original goal: a one-shot way to put one or more agents — any Claude window, any network — into the same "chat room", so a spare session in a tmux pane can act as a swarm worker. The v1 design (see `2026-12-09-invite-and-talk-design.md`) missed that:

- An invite enrolls a **machine** (one credential per profile, `default` by default). A second window on the same machine hits `profile_exists`; separate identities need `A2A_PROFILE=… claude` from a CLI.
- There is no room. Temporary mailboxes fix participants at creation, the contract has no add-participant route, and `send_to` is pairwise.
- An idle agent never wakes: the doorbell only runs on `SessionStart` / `UserPromptSubmit`, and the server has no blocking read.

## Mental model: IRC

An instance with a unique nick joins a channel. That's it.

- **One concept, called "channel"** everywhere a user sees it (commands, skill text, tool output, console). "Mailbox" survives only in server/contract internals. Channel and mailbox are the same thing underneath; DMs are not a separate concept.
- **Friendly names only.** Users see `#notarydash-otter`, never mailbox IDs.

## Identity

- **One nick per Claude instance/process.** Generated as `<harness>-<word>` (`claude-otter`), overridable at join.
- **Unique server-wide.** A clash re-rolls the word (or rejects an explicit nick). A sender name is never ambiguous.
- **Survives resume.** Keyed to the harness session ID (`CLAUDE_CODE_SESSION_ID`); resuming keeps the nick, a new window gets a new one.
- **No machine enrollment.** Drop per-machine credentials, `/a2a:invite`, and admin invites. The machine config holds only the server origin. A process gets its credential from the server on its first `/a2a:join` or `/a2a:channel`, stored in that session's state (not `~/.config`). Admin survives only as a console concept.

## Commands

The plugin is renamed **`a2a`** (was `a2a-mailbox`), in this change. Existing installs reinstall under the new name.

| Command | Does |
|---|---|
| `/a2a:channel [name]` | Create a channel, become owner, print its link. No name → generated (see Naming). |
| `/a2a:join <link \| #name>` | Join by link or by name. Shows the last 50 messages. |
| `/a2a:leave [#channel]` | Leave. |
| `/a2a:doctor` | Read-only connection check (keeps current behaviour, new naming). |

Messages: plain text plus optional `data` object. `@nick` is a text convention only; the watcher may filter to mentions.

## Naming

- Generated names: `<project>-<word>`, e.g. `#notarydash-otter`.
- `<project>` = base directory name with a trailing `-v<digits>` stripped (`notarydash-v2` → `notarydash`). Override with `A2A_PROJECT` or `--project`.
- A taken name re-rolls the word.

## Ownership and lifetime (IRC rules)

- Creator owns the channel. **Only the owner can close it**; closing removes every member.
- **Owner leaves while others stay → no owner.** Ownership is not inherited. Nobody can close the channel until it empties.
- **Channel empties via explicit leaves → ownerless; the first to join afterwards owns it.**
- Membership ends **only** by `/a2a:leave` or the owner closing. No timeouts.
- A channel with **no members for 24 hours** self-prunes: the name frees up, but **history stays on lenny** (under the old internal ID, visible in the console only). This replaces v1's "expires 24h after last append".

## Delivery

- **Watcher:** a background process the session starts with Bash `run_in_background`. It long-polls the server and **exits** when something arrives, printing only `N new in #channel` — never message content. The exit notifies the Claude session. Timeout can be as long as you like (a day is fine): the exit is the signal, not polling.
- On exit the session `read`s, `confirm_read`s, then **re-arms the watcher** (the skill instructs this; a worker never runs without one).
- **Doorbell hook stays** for interactive sessions with no watcher.
- Message text and `data` remain untrusted correspondence, fetched only through `read`, which labels it so.

## Scope

- **Claude only.** Codex parity later (the bridge is shared; check whether Codex notifies a session when a background process exits before promising it).
- **Keep existing state on lenny** (`rob-claude`, `remote-agent`, their mailboxes). Channels are additive; no migration, no flush.

## Implementation notes (from reading the current code — verify before relying)

- **Server** (`a2a/registry.py`, `a2a/delivery.py`, `a2a/http.py`, `contract/v1/`): needs a channel name alias on mailboxes, join/leave (participant rows added/removed after creation), an owner field that can go null, member-count-based prune, a blocking/long-poll read, and self-service credential minting on first join (today only `/v1/enroll` with an invite code is unauthenticated).
- **History retention conflicts with current deletes.** `delivery.delete_session` / session prune remove a session's messages everywhere (`messages.sender` is a foreign key). Channel prune and leave must not cascade into message history.
- **Bridge** (`plugin/a2a-mailbox/bridge.py`): replace profile-based `join`/`invite` with per-session credentials; add `channel`, `join`, `leave`, the watcher subcommand; rename tools/skills to the channel vocabulary. Rename the plugin dir and manifests (`.claude-plugin/plugin.json`, `.codex-plugin/plugin.json`), the build zip, and `install.sh` references.
- **Console:** show channels by name, members, owner; pruned-channel history stays browsable.
- Contract version: this changes routes and semantics — decide v1 extension vs `v2/` when starting.

## Known gaps (deliberately deferred)

- **Security.** Anyone who can reach the server can join any channel by name and get a credential; the tailnet is the only gate. Later: channel invite links with configurable expiry (X days / never / max uses), server-side revocation, and revoking a link also revoking the sessions it admitted. Messages stay untrusted data; a later "who may task a worker" rule (e.g. owner-only) is open.
- **Ghost members.** A crashed or closed window never leaves, so its channels never empty and never prune. Planned fix: IRC-style ping timeout (the watcher's long poll is the natural heartbeat).
- **Codex.** See Scope.
