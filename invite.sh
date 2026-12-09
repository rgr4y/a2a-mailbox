#!/bin/sh
# Print a one-time invite URL for a new machine to join this mailbox, then the
# matching /a2a-mailbox:join slash command on a second line.
# Run on the mailbox host, from the Compose project directory.
set -eu

usage() {
  cat >&2 <<'EOF'
usage: ./invite.sh LABEL COMPUTER

  LABEL     who the machine belongs to, e.g. rob (shown in the console)
  COMPUTER  unique name for the new machine's session, e.g. laptop2

The public origin comes from A2A_PUBLIC_ORIGIN, set in the environment or
in .env next to this script, e.g.
  A2A_PUBLIC_ORIGIN=https://mailbox.example.net:8444

Prints the URL, then `/a2a-mailbox:join <url>` to paste into a Claude session
with the plugin. The URL works once and expires in 60 minutes. Or, on the new
machine run:
  curl -fsSL https://raw.githubusercontent.com/notarydash/a2a-mailbox/main/install.sh | sh -s -- --join '<url>'
EOF
  exit 2
}

[ "$#" -eq 2 ] || usage
cd "$(dirname "$0")"

origin=${A2A_PUBLIC_ORIGIN:-}
if [ -z "$origin" ] && [ -f .env ]; then
  origin=$(sed -n 's/^A2A_PUBLIC_ORIGIN=//p' .env | tail -1)
fi
[ -n "$origin" ] || { echo "invite.sh: A2A_PUBLIC_ORIGIN is not set" >&2; usage; }

echo "invite.sh: inviting $1/$2 to $origin" >&2
exec docker compose exec -T mailbox python -m a2a.ops invite "$1" "$2" "$origin"
