#!/usr/bin/env bash
# usage: accept.sh   (in the task clone) run the acceptance commands of the task file: the first `command` of each "- "
# line under "## Acceptance"; each must exit 0. The human writes that section and no role can edit it, so a role needs
# no free shell for it. Exit 0 all passed, 1 one failed, 3 no command or no task file.
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"; source "$here/config.env"; source "$here/scripts/repo_env.sh"
clone="$(git rev-parse --show-toplevel)" || exit 3
id="$(basename "$clone")"; id="${id#exec-}"; task="$ORCH_DIR/tasks/$id.md"; [ -f "$task" ] || exit 3
load_repo "$id" || exit 3
mapfile -t cmds < <(awk '/^## /{on=($0 ~ /^## Acceptance/)} on && /^- /' "$task" | sed -nE 's/^- [^`]*`([^`]+)`.*/\1/p')
[ "${#cmds[@]}" -gt 0 ] || { echo "no acceptance command in $task"; exit 3; }
cd "$clone" || exit 3; profile_accept_env; rc=0
for c in "${cmds[@]}"; do
  out="$(timeout "${ACCEPT_TIMEOUT:-600}" bash -c "$c" 2>&1 < /dev/null)"; r=$?
  echo "acceptance rc $r: $c"; [ "$r" = 0 ] || { rc=1; tail -n 20 <<< "$out"; }
done
exit $rc
