#!/bin/sh
# Install the a2a Claude Code plugin and point this machine at an A2A server.
# Usage: sh install.sh --join <origin-or-link>
# Writes only the server origin to ~/.config/a2a/config.json; each Claude
# session registers its own nick on its first /a2a:join or /a2a:channel.
set -eu

say() { printf 'a2a: %s\n' "$*"; }
die() { printf 'a2a: %s\n' "$*" >&2; exit 1; }

[ "$#" -eq 2 ] && [ "$1" = "--join" ] || die "usage: sh install.sh --join <origin-or-link>  (e.g. https://host:8444 or https://host:8444/c/name)"
url=$2
case $url in
  http://*|https://*) ;;
  *) die "--join needs a server origin or channel link, e.g. https://host:8444 or https://host:8444/c/name" ;;
esac

command -v python3 >/dev/null 2>&1 || die "python3 not found; install python3 first"
command -v claude >/dev/null 2>&1 || die "claude not found; install Claude Code first"

trap 'exit 130' HUP INT TERM

say "adding marketplace ${A2A_MARKETPLACE:-notarydash/a2a-mailbox}"
command claude plugin marketplace add "${A2A_MARKETPLACE:-notarydash/a2a-mailbox}" >/dev/null </dev/null \
  || die "failed: claude plugin marketplace add"

say "installing plugin a2a@a2a-local"
command claude plugin install a2a@a2a-local -y >/dev/null </dev/null \
  || die "failed: claude plugin install"

say "updating to the latest version"
command claude plugin marketplace update a2a-local >/dev/null </dev/null \
  || die "failed: claude plugin marketplace update"
command claude plugin update a2a@a2a-local -y >/dev/null </dev/null \
  || die "failed: claude plugin update"

record="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/plugins/installed_plugins.json"
[ -f "$record" ] || die "install record not found: $record"
found=$(python3 -c 'import json,sys
try:
    plugins=json.load(open(sys.argv[1]))["plugins"]
    e=plugins["a2a@a2a-local"]
    e=[x for x in e if x.get("scope")=="user"] or e
    print(e[0]["installPath"]+"/bridge.py")
    print(e[0].get("version",""))
    print("old" if "a2a-mailbox@a2a-local" in plugins else "")
except Exception:
    pass' "$record")
[ -n "$found" ] || die "a2a@a2a-local not found in $record"
bridge=$(printf '%s\n' "$found" | sed -n 1p)
version=$(printf '%s\n' "$found" | sed -n 2p)
old=$(printf '%s\n' "$found" | sed -n 3p)
python3 -c 'import sys
v=tuple(int(p) for p in sys.argv[1].split(".")[:3])
sys.exit(0 if v>=(0,5,0) else 1)' "$version" 2>/dev/null \
  || die "a2a plugin is older than 0.5.0; run: claude plugin update a2a@a2a-local"
[ -f "$bridge" ] || die "bridge.py missing at $bridge"

say "checking $url and saving its origin"
set +e
result=$(printf '%s\n' "$url" | python3 "$bridge" configure)
status=$?
set -e
if [ "$status" -ne 0 ]; then
  code=$(printf '%s' "$result" | python3 -c 'import json,sys
try: print(json.load(sys.stdin).get("code","unknown"))
except Exception: print("unknown")')
  printf 'a2a: configure failed: %s\n' "$code" >&2
  case $code in
    invalid_link) printf '%s\n' "a2a: not a usable origin or link; it must be https (e.g. https://host:8444 or https://host:8444/c/name)" >&2 ;;
    origin_mismatch) printf 'a2a: this machine already uses another server; remove %s to switch\n' \
      "${A2A_CONFIG_DIR:-$HOME/.config/a2a}/config.json" >&2 ;;
    invalid_configuration) printf 'a2a: %s is unreadable; fix or remove it\n' \
      "${A2A_CONFIG_DIR:-$HOME/.config/a2a}/config.json" >&2 ;;
    unavailable) printf '%s\n' "a2a: server unreachable or not an A2A server; check the URL and that this machine is on the tailnet" >&2 ;;
  esac
  exit 1
fi

[ -z "$old" ] || say "the old plugin is still installed; remove it: claude plugin uninstall a2a-mailbox@a2a-local"
say "ready. In a new Claude Code session run: /a2a:join $url"
