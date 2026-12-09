#!/bin/sh
# Install the a2a-mailbox Claude Code plugin and enroll this machine.
# Usage: sh install.sh --join <invite-url>
set -eu

say() { printf 'a2a-mailbox: %s\n' "$*"; }
die() { printf 'a2a-mailbox: %s\n' "$*" >&2; exit 1; }

[ "$#" -eq 2 ] && [ "$1" = "--join" ] || die "usage: sh install.sh --join <invite-url>"
url=$2
case $url in
  *'#'?*) ;;
  *) die "invite URL must look like https://host:port/#code" ;;
esac
origin=${url%%#*}

command -v python3 >/dev/null 2>&1 || die "python3 not found; install python3 first"
command -v claude >/dev/null 2>&1 || die "claude not found; install Claude Code first"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
trap 'exit 130' HUP INT TERM

say "adding marketplace ${A2A_MARKETPLACE:-notarydash/a2a-mailbox}"
command claude plugin marketplace add "${A2A_MARKETPLACE:-notarydash/a2a-mailbox}" >/dev/null </dev/null \
  || die "failed: claude plugin marketplace add"

say "installing plugin a2a-mailbox@a2a-local"
command claude plugin install a2a-mailbox@a2a-local -y >/dev/null </dev/null \
  || die "failed: claude plugin install"

say "updating to the latest version"
command claude plugin marketplace update a2a-local >/dev/null </dev/null \
  || die "failed: claude plugin marketplace update"
command claude plugin update a2a-mailbox@a2a-local -y >/dev/null </dev/null \
  || die "failed: claude plugin update"

record="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/plugins/installed_plugins.json"
[ -f "$record" ] || die "install record not found: $record"
bridge=$(python3 -c 'import json,sys
try:
    e=json.load(open(sys.argv[1]))["plugins"]["a2a-mailbox@a2a-local"]
    e=[x for x in e if x.get("scope")=="user"] or e
    print(e[0]["installPath"]+"/bridge.py")
    print(e[0].get("version",""))
except Exception:
    pass' "$record")
[ -n "$bridge" ] || die "a2a-mailbox@a2a-local not found in $record"
version=$(printf '%s\n' "$bridge" | sed -n 2p)
bridge=$(printf '%s\n' "$bridge" | sed -n 1p)
python3 -c 'import sys
v=tuple(int(p) for p in sys.argv[1].split(".")[:3])
sys.exit(0 if v>=(0,4,0) else 1)' "$version" 2>/dev/null \
  || die "a2a-mailbox plugin is older than 0.4.0; run: claude plugin update a2a-mailbox@a2a-local"
[ -f "$bridge" ] || die "bridge.py missing at $bridge"

say "enrolling with $origin"
set +e
result=$(printf '%s\n' "$url" | python3 "$bridge" enroll)
status=$?
set -e
if [ "$status" -ne 0 ]; then
  code=$(printf '%s' "$result" | python3 -c 'import json,sys
try: print(json.load(sys.stdin).get("code","unknown"))
except Exception: print("unknown")')
  printf 'a2a-mailbox: enroll failed: %s\n' "$code" >&2
  case $code in
    profile_exists) printf 'a2a-mailbox: already joined; remove %s to re-join\n' \
      "${A2A_CONFIG_DIR:-$HOME/.config/a2a-mailbox}/${A2A_PROFILE:-default}.token" >&2 ;;
    not_found) printf '%s\n' "a2a-mailbox: invite unknown, used or expired; ask for a new invite" >&2 ;;
    unavailable) printf '%s\n' "a2a-mailbox: mailbox server unreachable; check the URL and that this machine is on the tailnet" >&2 ;;
  esac
  exit 1
fi

say "checking connection"
session=$(python3 -c 'import uuid;print(uuid.uuid4())')
req='{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"doctor","arguments":{}}}'
reply=$(printf '%s\n' "$req" | CLAUDE_CODE_SESSION_ID=$session A2A_STATE_DIR=$work python3 "$bridge" mcp) \
  || die "doctor failed to run"
printf '%s' "$reply" | python3 -c 'import json,sys
r=json.load(sys.stdin)
sys.exit(0 if json.loads(r["result"]["content"][0]["text"]).get("ok") else 1)' \
  || die "doctor reported a problem; start a new Claude Code session and run /a2a-mailbox:doctor"

say "ready. Start a new Claude Code session and run /a2a-mailbox:doctor."
