#!/bin/sh
# One-command host setup: start the mailbox and console and create the console
# tokens, then print how Claude sessions connect.
# Safe to re-run: restarts the stack, keeps state and tokens.
# After a database flush, re-running it re-issues the console mailbox token.
set -eu

usage() {
  cat >&2 <<'USAGE'
usage: ./init.sh [ORIGIN]

  ORIGIN  public https:// origin of the mailbox (http is rejected), e.g. https://mailbox.example.net:8444
          Required the first time (saved to .env as A2A_PUBLIC_ORIGIN).

Run on the mailbox host, from the Compose project directory. Needs docker.
Prints the /a2a:join line for Claude sessions, the install one-liner for
machines without the plugin, and the console URL. Sessions register their own
nicks: there are no invites.
USAGE
  exit 2
}

say() { echo "init.sh: $*" >&2; }
die() { echo "init.sh: $*" >&2; exit 1; }

case "${1:-}" in
  -h|--help) usage ;;
  --admin-session) echo "init.sh: --admin-session is gone: sessions register themselves, no admin invite is needed" >&2; usage ;;
esac
[ "$#" -le 1 ] || usage
cd "$(dirname "$0")"
command -v docker >/dev/null 2>&1 || die "docker not found on PATH"
command -v curl >/dev/null 2>&1 || die "curl not found on PATH"

owner_of() { # "UID GID" of a path, or nothing: GNU stat -c, else BSD stat -f
  o=$(stat -c '%u %g' "$1" 2>/dev/null || stat -f '%u %g' "$1" 2>/dev/null || true)
  case $o in *[!0-9\ ]*|'') ;; *) printf '%s\n' "$o" ;; esac
}
env_get() { [ -f .env ] && sed -n "s/^$1=//p" .env | tail -1 || true; }
env_set() { # KEY VALUE: replace or append in .env, keeping mode
  touch .env
  { grep -v "^$1=" .env || true; printf '%s\n' "$1=$2"; } > .env.tmp && cat .env.tmp > .env && rm -f .env.tmp
}

origin=${1:-}
[ -n "$origin" ] || origin=$(env_get A2A_PUBLIC_ORIGIN)
[ -n "$origin" ] || { echo "init.sh: first run needs the public origin" >&2; usage; }
origin=${origin%/}
case $origin in
  https://?*) ;;
  *) echo "init.sh: ORIGIN must start with https:// (the bridge rejects http; got: $origin)" >&2; usage ;;
esac
say "[1/5] configuring .env (origin $origin)"
env_set A2A_PUBLIC_ORIGIN "$origin"
[ -n "$(env_get COMPOSE_PROFILES)" ] || env_set COMPOSE_PROFILES console
uid=$(id -u) gid=$(id -g)
if [ -d state ] && { [ -z "$(env_get A2A_UID)" ] || [ -z "$(env_get A2A_GID)" ]; }; then
  # An existing server: keep running as whoever owns its data, but never default to root.
  owner=$(owner_of state)
  case $owner in
    '') ;;
    '0 '*) say "      warning: state/ is owned by root; A2A_UID/A2A_GID stay $uid:$gid (chown state/ or set them in .env)" ;;
    *) uid=${owner% *} gid=${owner#* }; say "      A2A_UID/A2A_GID default to the owner of state/ ($uid:$gid)" ;;
  esac
fi
[ -n "$(env_get A2A_UID)" ] || env_set A2A_UID "$uid"
[ -n "$(env_get A2A_GID)" ] || env_set A2A_GID "$gid"
console_url=http://127.0.0.1:8092/
case $origin in
  *:8444) console_url="${origin%:8444}:8445/"; [ -n "$(env_get A2A_CONSOLE_ORIGIN)" ] || env_set A2A_CONSOLE_ORIGIN "${console_url%/}" ;;
esac

say "[2/5] creating state/ and console/ (0700)"
mkdir -p state console
chmod 700 state console 2>/dev/null || {
  owner=$(owner_of state)
  [ -n "$owner" ] || owner=unknown
  die "cannot chmod 700 state/ console/: state/ is owned by uid ${owner% *}, you are uid $(id -u); run init.sh as that user or chown state/ console/"
}

say "[3/5] starting the stack (docker compose up -d --build)"
log=$(mktemp "${TMPDIR:-/tmp}/a2a-init.XXXXXX")
trap 'rm -f "$log"' EXIT
docker compose up -d --build >"$log" 2>&1 || { cat "$log" >&2; die "docker compose up failed"; }
wait_s=${A2A_INIT_WAIT:-30}
i=0
until [ "$(curl -s -m 2 -o /dev/null -w '%{http_code}' http://127.0.0.1:8091/v1/session 2>/dev/null || true)" = 401 ]; do
  i=$((i + 1))
  [ "$i" -le "$wait_s" ] || die "mailbox API on 127.0.0.1:8091 did not answer 401 within ${wait_s}s (docker compose logs mailbox)"
  sleep 1
done
# Other machines come in through the public origin: warn, don't fail, if it isn't wired up yet.
public=$(curl -s -m 3 -o /dev/null -w '%{http_code}' "$origin/v1/session" 2>/dev/null || true)
[ "$public" = 401 ] || echo "init.sh: warning: $origin/v1/session did not answer 401 (got ${public:-nothing}); other machines can't reach the mailbox until tailscale serve or your proxy forwards $origin to http://127.0.0.1:8091" >&2

say "[4/5] console operator token"
if [ -f console/operator.token ]; then
  say "      kept existing console/operator.token"
else
  docker compose --profile console run --rm -v ./console:/console-init:rw console \
    python -m a2a.console issue /console-init/operator.token --dir /console-init --label operator >"$log" 2>&1 \
    || { cat "$log" >&2; die "could not issue operator token"; }
  chmod 600 console/operator.token
fi

say "[5/5] console mailbox token"
# A session named console that init.sh did not make (a self-registered nick from before it was reserved).
squatter() {
  cat "$log" >&2
  die "a session named console exists that init.sh did not create; refusing to use it. Remove it with: docker compose exec -T mailbox python -m a2a.ops revoke-session console && docker compose exec -T mailbox python -m a2a.ops prune-session console, then rerun"
}
if [ -f console/mailbox.token ]; then
  # The token outlives a database flush; the console session does not.
  rc=0
  docker compose exec -T mailbox python -m a2a.ops session-exists --agent console console >"$log" 2>&1 || rc=$?
  case $rc in
    0) say "      kept existing console/mailbox.token" ;;
    4) say "      console session is gone (database flushed?): issuing a new console/mailbox.token"
       rm -f console/mailbox.token ;;
    5) squatter ;;
    *) cat "$log" >&2; die "could not check the console session" ;;
  esac
fi
if [ ! -f console/mailbox.token ]; then
  rc=0
  docker compose exec -T mailbox python -m a2a.ops register --admin console console >"$log" 2>&1 || rc=$?
  [ "$rc" -eq 0 ] || [ "$rc" -eq 3 ] || { cat "$log" >&2; die "could not register console session"; }
  if [ "$rc" -eq 3 ]; then  # registered by an earlier run, maybe before admin existed
    # Only a session init.sh made (agent label console); a self-registered `console` is never promoted.
    rc=0
    docker compose exec -T mailbox python -m a2a.ops admin --agent console console >"$log" 2>&1 || rc=$?
    case $rc in
      0) ;;
      5) squatter ;;
      *) cat "$log" >&2; die "could not make the console session an admin" ;;
    esac
  fi
  rm -f state/console.mailbox.token
  docker compose exec -T mailbox python -m a2a.ops issue console /state/console.mailbox.token >"$log" 2>&1 \
    || { cat "$log" >&2; die "could not issue console mailbox token"; }
  mv state/console.mailbox.token console/mailbox.token
  chmod 600 console/mailbox.token
fi

cat <<OUT
Connect a Claude session (plugin a2a) to this mailbox:
  /a2a:join $origin
then in any session:
  /a2a:channel
No plugin yet? On that machine run:
  curl -fsSL https://raw.githubusercontent.com/notarydash/a2a-mailbox/main/install.sh | sh -s -- --join '$origin'
Console: $console_url  (token: ./console/operator.token)
OUT
