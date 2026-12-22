#!/usr/bin/env bash
# usage: rebase_task.sh <ID>   (run by the human) rebase the task clone onto live main; a conflict hunk where both
# sides only added lines keeps both (scripts/resolve_keepboth.py), any other conflict aborts the rebase, leaves the
# clone as it was and exits 2 ("REBASE CONFLICT (needs a hand resolve): <file>: ..."). Then queue a re-test (no new
# review only when the patch is proven unchanged AND no conflict was resolved; a resolved rebase gets a full review).
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"; source "$here/config.env"; source "$here/scripts/repo_env.sh"
id="$1"; c="$WT_DIR/exec-$id"; task="$here/tasks/$id.md"
load_repo "$id" || exit 3
"$here/scripts/sync_mirror.sh" -f "$id" || exit 3
git -C "$c" fetch -q "$REPO" "$MAIN_BRANCH" || exit 3
"$here/scripts/rebase_keepboth.sh" "$c" FETCH_HEAD || exit $?
resolved=""; [ -s "$c/.git/keepboth.files" ] && resolved=--resolved
git -C "$c" log --oneline -1 | cut -c1-100
if [ "${2:-}" = "--refix" ]; then python3 "$here/scripts/conveyor.py" refix "$id"; else python3 "$here/scripts/conveyor.py" rebased "$id" $resolved; fi
