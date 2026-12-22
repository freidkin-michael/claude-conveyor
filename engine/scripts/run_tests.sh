#!/usr/bin/env bash
# usage: run_tests.sh [test files...]   (in the task clone; for executors)
# With files: only those (while you work). Without: the fast stage of the repo (TEST_SOURCE), as the tester runs it.
# The full suite is the tester's job. Exit 0 green, 1 red, 3 environment problem (report blocked).
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"; source "$here/config.env"; source "$here/scripts/repo_env.sh"
clone="$(git rev-parse --show-toplevel)" || exit 3
id="$(basename "$clone")"; id="${id#exec-}"
load_repo "$id" || exit 3
msg="$(profile_env_check 2>&1)" || { echo "ENVIRONMENT problem on this host, not your change: $msg"; exit 3; }
cd "$clone" || exit 3
for a in "$@"; do   # test files only: no pytest options (-p loads code, -c reads another config)
  [[ "$a" =~ ^tests/[A-Za-z0-9_./:-]+$ ]] && [[ "$a" != *..* ]] || { echo "not a test path: $a"; exit 3; }
done
if [ $# -gt 0 ]; then profile_quick_tests "$@"; exit $?; fi
tree="$(git rev-parse 'HEAD^{tree}')"; mark="$ORCH_DIR/tasks/$id.fast-green"
ver="$(bash "$here/scripts/test_version.sh" "$id" --run)"
clean="$(git status --porcelain)"
if [ -z "$clean" ] && [ "$(cat "$mark" 2>/dev/null)" = "$tree $ver" ]; then echo "GREEN (this tree already passed)"; exit 0; fi
bash -c "$TEST_SOURCE"; rc=$?
[ "$rc" = 0 ] || { echo "RED (rc $rc)"; exit 1; }
[ -n "$clean" ] || echo "$tree $ver" > "$mark"
echo "GREEN"
