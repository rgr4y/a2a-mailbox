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
trap 'rm -rf "$work"' EXIT HUP INT TERM

say "adding marketplace ${A2A_MARKETPLACE:-rgr4y/a2a-mailbox}"
command claude plugin marketplace add "${A2A_MARKETPLACE:-rgr4y/a2a-mailbox}" >/dev/null \
  || die "failed: claude plugin marketplace add"

say "installing plugin a2a-mailbox@a2a-local"
command claude plugin install a2a-mailbox@a2a-local -y >/dev/null \
  || die "failed: claude plugin install"

record="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/plugins/installed_plugins.json"
[ -f "$record" ] || die "install record not found: $record"
bridge=$(python3 -c 'import json,sys
try:
    e=json.load(open(sys.argv[1]))["plugins"]["a2a-mailbox@a2a-local"]
    e=[x for x in e if x.get("scope")=="user"] or e
    print(e[0]["installPath"]+"/bridge.py")
except Exception:
    pass' "$record")
[ -n "$bridge" ] || die "a2a-mailbox@a2a-local not found in $record"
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
  if [ "$code" = "profile_exists" ]; then
    printf '%s\n' "a2a-mailbox: already joined; remove ~/.config/a2a-mailbox/default.token to re-join" >&2
  fi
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
