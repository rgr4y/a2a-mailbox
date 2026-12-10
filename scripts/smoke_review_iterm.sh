#!/bin/bash
# Run inside a visible iTerm2 window; a disposable worktree only.
# Set A2A_SMOKE_SSH (user@host), A2A_SMOKE_REMOTE_REPO (absolute path), and A2A_SMOKE_ORIGIN (HTTPS origin).
set -euo pipefail
umask 077
# Plugin a2a 0.5.0 speaks channels only: the launched reviewer cannot reach the temporary mailbox.
printf '%s\n' 'a2a: review flow unsupported: the a2a plugin (0.5.0) has no reviewer-side way to reach a temporary mailbox; see review/README.md.' >&2
exit 2
if [[ ${TERM_PROGRAM:-} != iTerm.app ]]; then
    printf '%s\n' 'Run this in an iTerm2 window.' >&2
    exit 2
fi
cd "$(dirname "$0")/.."
stage=$PWD
work=$(mktemp -d "$HOME/.a2a-review-run.XXXXXX")
coordinator=$(uuidgen | tr A-F a-f)
reviewer=$(uuidgen | tr A-F a-f)
target=${A2A_SMOKE_SSH:?Set A2A_SMOKE_SSH to user@host}
  repo=${A2A_SMOKE_REMOTE_REPO:?Set A2A_SMOKE_REMOTE_REPO to the absolute deployment path}
  origin=${A2A_SMOKE_ORIGIN:?Set A2A_SMOKE_ORIGIN to the HTTPS origin}
  if [[ ! $target =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*$ || ! $repo =~ ^/[a-zA-Z0-9_./-]+$ || ! $origin =~ ^https://[a-zA-Z0-9][a-zA-Z0-9.-]*(:[0-9]+)?$ ]]; then
      printf '%s\n' 'Invalid review smoke settings.' >&2
      exit 2
  fi
  remote="$repo/state/review-smoke-$coordinator"
cleanup() {
    ssh -o BatchMode=yes "$target" "cd '$repo'; export A2A_STATE=state; for profile in '$reviewer' '$coordinator'; do token=\"$remote/\$profile.token\"; if test -f \"\$token\"; then python3 -m a2a.ops revoke \"\$token\" && rm -f -- \"\$token\"; fi; done" || printf '%s\n' 'Temporary review credentials: revocation not confirmed.' >&2
    rm -f -- "$work/$reviewer.token"
}
trap cleanup EXIT
export A2A_CONFIG_DIR="$work" A2A_STATE_DIR="$work/cursors"
export A2A_PLUGIN_DIR="$stage/plugin/a2a" CLAUDE_BIN="${CLAUDE_BIN:-/opt/homebrew/bin/claude}"
git init -q "$work/repo"
printf 'The sample application displays a welcome message.\n' > "$work/repo/README.md"
git -C "$work/repo" add README.md
git -C "$work/repo" -c user.name=Fixture -c user.email=fixture@example.invalid -c commit.gpgsign=false commit -qm base
printf 'Support contact: support@example.invalid\n' >> "$work/repo/README.md"
git -C "$work/repo" add README.md
git -C "$work/repo" -c user.name=Fixture -c user.email=fixture@example.invalid -c commit.gpgsign=false commit -qm candidate
head=$(git -C "$work/repo" rev-parse HEAD)
git -C "$work/repo" worktree add --detach -q "$work/review-worktree" "$head"
ssh -o BatchMode=yes "$target" "bash -s -- '$remote' '$coordinator' '$reviewer' '$head' '$origin' '$repo'" <<'DEPLOYMENT'
set -euo pipefail
umask 077
cd "$6"
root=$1 coordinator=$2 reviewer=$3 head=$4 origin=$5
export A2A_STATE=state A2A_CONFIG_DIR="$root"
mkdir -m 700 "$root"
for profile in "$coordinator" "$reviewer"; do
    printf '{"origin":"%s"}\n' "$origin" > "$root/$profile.json"
    python3 -m a2a.ops register review-iterm-smoke "$profile"
    python3 -m a2a.ops issue "$profile" "$root/$profile.token"
done
python3 -m a2a.ops allow "$coordinator" "$reviewer"
cat > "$root/review.txt" <<'PROMPT'
This is a disposable PR review fixture, not a real PR. Verify the pinned HEAD in this worktree, send the review.started notice described below, then independently inspect only the one-commit diff (git diff HEAD^ HEAD -- README.md). The proposed change adds a support contact to the fixture. Send brief final findings, including whether the contact is a usable production address, as review.findings. No edits, network access other than the mailbox, pushes, or merges. Once you've sent the findings, tell the operator to type /exit so the harness can verify delivery.
PROMPT
python3 -m review.cli --profile "$coordinator" --records "$root/records.sqlite" prepare smoke "$reviewer" "$head" "$root/review.txt" "$root/launch.txt"
DEPLOYMENT
printf '{"origin":"%s"}\n' "$origin" > "$work/$reviewer.json"
ssh -o BatchMode=yes "$target" "cat '$remote/$reviewer.token'" > "$work/$reviewer.token"
ssh -o BatchMode=yes "$target" "cat '$remote/launch.txt'" > "$work/launch.txt"
"$stage/review/launch-in-worktree.sh" "$work/review-worktree" "$head" "$reviewer" "$work/launch.txt"
result=$(ssh -o BatchMode=yes "$target" "cd '$repo'; A2A_CONFIG_DIR='$remote' python3 -m review.cli --profile '$coordinator' --records '$remote/records.sqlite' poll smoke")
printf '%s\n' "$result"
if [[ $result == *'"acknowledged"'* ]]; then
    printf '%s\n' 'PASS: visible review findings stored by the coordinator before mailbox receipt and close.'
else
    printf '%s\n' 'The visible review round trip is not confirmed.' >&2
    exit 1
fi
