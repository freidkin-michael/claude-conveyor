#!/usr/bin/env bash
# usage: sync_mirror.sh [-f] [repo-name | task-id]   refresh the local mirror of a repo (its profile_sync hook).
# Skips the fetch if it ran less than 120 s ago for that repo, unless -f is given.
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"; source "$here/config.env"; source "$here/scripts/repo_env.sh"
force=0; [ "${1:-}" = "-f" ] && { force=1; shift; }
load_repo "${1:-}" || exit 3
# an ssh remote must never wait for a password or hang on a dead link (the conveyor loop waits for this)
export GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=4}"
stamp="$ORCH_DIR/mirror.stamp.$REPO_NAME"
if [ "$force" = 0 ] && [ -f "$stamp" ] && [ $(( $(date +%s) - $(stat -c %Y "$stamp") )) -lt 120 ]; then
  exit 0
fi
# one fetch per repo at a time: two tasks syncing together race on the same ref ("cannot lock ref ... expected");
# a failed fetch is tried once more after a short pause before the task is failed
exec 9>"$ORCH_DIR/mirror.lock.$REPO_NAME"
flock -w 300 9 || { echo "mirror sync failed ($REPO_NAME): lock busy 300 s" >&2; exit 3; }
profile_sync || { sleep 5; profile_sync; } || { echo "mirror sync failed ($REPO_NAME)" >&2; exit 3; }
touch "$stamp"
