#!/usr/bin/env bash
# usage: preflight.sh <ID> <sha>   scripts/preflight.py with the rules of the task's repo profile. Exit 0 / 1 / 3.
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"; source "$here/config.env"; source "$here/scripts/repo_env.sh"
id="${1:?task id}"; sha="${2:?commit}"; load_repo "$id" || exit 3
clone="$WT_DIR/exec-$id"; [ -d "$clone/.git" ] || { echo "no clone for $id" >&2; exit 3; }
base="$(sed -nE 's/^- Base:[[:space:]]*([0-9a-f]{7,40}).*/\1/p' "$ORCH_DIR/tasks/$id.md" | head -n1)"
[ -n "$base" ] || { echo "task $id has no Base" >&2; exit 3; }
export GIT_EMAIL TRAILER_POLICY TRAILER_REGEX
exec python3 -I "$here/scripts/preflight.py" "$id" "$sha" "$clone" "$base"
