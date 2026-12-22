#!/usr/bin/env bash
# usage: ff.sh <ID>   (on the owner's word only) fast-forward the LIVE tree to the approved commit of a READY task.
# conveyor.py landable names the one sha that was tested in full and approved; profile_land lands exactly that sha.
# Nothing is restarted here. Exit: 0 landed, 1 not landable or main moved (rebase_task.sh), 3 cannot check.
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"; source "$here/config.env"; source "$here/scripts/repo_env.sh"
id="${1:?task id}"
[[ "$id" =~ ^T-[0-9]+$ ]] || { echo "bad task id" >&2; exit 3; }
sha="$(python3 "$here/scripts/conveyor.py" landable "$id")" || exit 1
[[ "$sha" =~ ^[0-9a-f]{40}$ ]] || { echo "no sha to land" >&2; exit 3; }
load_repo "$id" || exit 3
profile_land "$id" "$WT_DIR/exec-$id" "$sha" || exit $?
echo "landed ${sha:0:9}"
"$here/scripts/sync_mirror.sh" -f "$id" || true   # the clean-up looks for the commit in the mirror's main
python3 "$here/scripts/conveyor.py" merged "$id"
