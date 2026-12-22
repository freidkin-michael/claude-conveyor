#!/usr/bin/env bash
# usage: merged.sh <ID>                                  is the change of task <ID> (its clone's HEAD) in main?
#        merged.sh --repo <repo> [--clone <dir>] <sha>   the same for any commit of a clone of that repo
# The repo profile decides with its hook profile_merged <sha> (cwd = the clone). Without the hook the generic
# default named by MERGED_CHECK (profiles/<repo>/conveyor.env) applies:
#   ancestor (also when unset): <sha> is in main of the mirror, or its patch-id equals the patch-id of one
#            of the last 300 main commits (a cherry-pick or a rebase that kept the patch)
#   subject  (only if the profile says so): its commit subject is among the last 300 main subjects
# Exit 0 merged, 1 not merged, 3 cannot tell (unknown task, no clone, no mirror, the hook failed).
# Read-only for the clone and the mirror apart from the throttled mirror sync (scripts/sync_mirror.sh).
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
source "$here/config.env"; ORCH_DIR="$here"
source "$here/scripts/repo_env.sh"; source "$here/scripts/profile_extras.sh"
repo=""; clone=""
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) repo="${2:?repo}"; shift 2 ;;
    --clone) clone="${2:?clone dir}"; shift 2 ;;
    *) break ;;
  esac
done
arg="${1:?task id or sha}"
if [ -z "$repo" ]; then
  [[ "$arg" =~ ^[A-Za-z0-9_-]+$ ]] && [ -f "$ORCH_DIR/tasks/$arg.md" ] || { echo "unknown task $arg" >&2; exit 3; }
  export TASK_ID="$arg"; clone="${clone:-$WT_DIR/exec-$arg}"; sync_by="$arg"
  load_repo "$arg" >/dev/null || exit 3
  sha="$(git -C "$clone" rev-parse --verify -q HEAD 2>/dev/null)" || { echo "no clone of $arg ($clone)" >&2; exit 3; }
else
  load_repo "$repo" >/dev/null || exit 3
  [ -n "$clone" ] || { echo "--clone required with --repo" >&2; exit 3; }
  sha="$(git -C "$clone" rev-parse --verify -q "$arg^{commit}" 2>/dev/null)" || { echo "no commit $arg in $clone" >&2; exit 3; }
fi
load_extras
export CLONE="$clone" SHA="$sha" ORCH_DIR REPO_NAME CONVEYOR_DRY_RUN="${CONVEYOR_DRY_RUN:-0}"
# by task when there is one: the sync goes by its repo
"$here/scripts/sync_mirror.sh" "${sync_by:-$REPO_NAME}" >/dev/null 2>&1 || { echo "mirror sync failed ($REPO_NAME)" >&2; exit 3; }
cd "$clone" || exit 3
if declare -F profile_merged >/dev/null; then
  profile_merged "$sha"; rc=$?
  case "$rc" in 0|1) exit "$rc" ;; *) exit 3 ;; esac
fi
main="$(git -C "$REPO" rev-parse --verify -q "$MAIN_LOCAL_REF")" || { echo "no $MAIN_LOCAL_REF in the mirror" >&2; exit 3; }
case "${MERGED_CHECK:-ancestor}" in
  subject)
    subj="$(git log -1 --format=%s "$sha")" || exit 3
    git -C "$REPO" log -n 300 --format=%s "$main" | grep -qxF -- "$subj" && exit 0
    exit 1 ;;
  ancestor)
    if git -C "$REPO" cat-file -e "$sha^{commit}" 2>/dev/null; then
      git -C "$REPO" merge-base --is-ancestor "$sha" "$main" && exit 0
    fi
    pid="$(git diff-tree -p --no-color -r "$sha" 2>/dev/null | git patch-id --stable | awk '{print $1}')"
    [ -n "$pid" ] || exit 1   # an empty change is never "the same change"
    git -C "$REPO" log -n 300 -p --no-color --format='commit %H' "$main" | git patch-id --stable | awk '{print $1}' \
      | grep -qxF -- "$pid" && exit 0
    exit 1 ;;
  *) echo "MERGED_CHECK=${MERGED_CHECK} unknown (ancestor|subject)" >&2; exit 3 ;;
esac
