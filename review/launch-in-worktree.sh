#!/bin/sh
# Invoke inside a visible iTerm2 window/tab. This never pushes or merges.
set -eu
if [ "$#" -ne 4 ]; then
    printf '%s\n' 'usage: launch-in-worktree.sh WORKTREE EXPECTED_HEAD CLAUDE_UUID PROMPT_FILE' >&2
    exit 2
fi
worktree=$1 head=$2 session=$3 prompt_file=$4
case "$worktree:$prompt_file" in
    /*:/*) ;;
    *) printf '%s\n' 'Worktree and prompt file must be absolute paths.' >&2; exit 2;;
esac
cd "$worktree"
if [ "$(git rev-parse --show-toplevel)" != "$(pwd -P)" ] ||
   [ "$(git rev-parse --git-dir)" = "$(git rev-parse --git-common-dir)" ] ||
   [ "$(git rev-parse HEAD)" != "$head" ]; then
    printf '%s\n' 'Refusing launch: not in the separate worktree at the expected HEAD.' >&2
    exit 1
fi
prompt=$(cat "$prompt_file" && printf '.')
prompt=${prompt%.}
[ -n "$prompt" ]
export A2A_CLAUDE_SESSION="$session"
if [ -n "${A2A_PLUGIN_DIR:-}" ]; then
    exec "${CLAUDE_BIN:-claude}" --session-id "$session" --plugin-dir "$A2A_PLUGIN_DIR" -- "$prompt"
fi
exec "${CLAUDE_BIN:-claude}" --session-id "$session" -- "$prompt"
