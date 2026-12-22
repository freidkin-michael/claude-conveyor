#!/usr/bin/env bash
# usage: behind_main.sh <ID> [commit]   how far is live main ahead of the task commit, and would the rebase
# conflict? Prints "<behind> <conflicting files...>" (one line). Syncs the mirror (throttled) and fetches
# main into the task clone (objects and FETCH_HEAD only, the work tree is untouched). Exit 3 cannot tell.
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
source "$here/config.env"; source "$here/scripts/repo_env.sh"
id="${1:?task id}"; rev="${2:-HEAD}"
[[ "$id" =~ ^[A-Za-z0-9_-]+$ ]] || exit 3
clone="$WT_DIR/exec-$id"
load_repo "$id" >/dev/null || exit 3
"$here/scripts/sync_mirror.sh" "$id" >/dev/null 2>&1 || exit 3
git -C "$clone" fetch -q "$REPO" "$MAIN_BRANCH" 2>/dev/null || exit 3
behind="$(git -C "$clone" rev-list --count "$rev..FETCH_HEAD")" || exit 3
conflicts=""
if [ "$behind" != 0 ]; then
  conflicts="$(git -C "$clone" merge-tree --write-tree --name-only --no-messages "$rev" FETCH_HEAD 2>/dev/null | tail -n +2 | tr '\n' ' ')"
fi
echo "$behind $conflicts"
