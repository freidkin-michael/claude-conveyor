#!/usr/bin/env bash
# usage: run_tests.sh [test files...]   (in the task clone; for executors)
# With files: only those (while you work). Without: the fast stage of the repo (TEST_SOURCE), as the tester runs it.
# The full suite is the tester's job. Exit 0 green, 1 red, 3 environment problem (report blocked).
# A run ends by itself: chosen files after TEST_QUICK_TIMEOUT seconds (1200), the fast stage after TEST_SOURCE_TIMEOUT
# (1500). It is interrupted as with Ctrl-C, so pytest says where it stood; that is a red run, never one to wait for.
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
limited() {   # <seconds> <command string>: 0, 1, or 3 as the command said it
  # for the status line: the lock says that a run is on, the log how far it is (the self-gate keeps a log of its own)
  local r t log="$ORCH_DIR/tasks/$id.quick.tests.log"
  exec 8>"$ORCH_DIR/tasks/$id.testrun"; flock -w 5 8 || true
  if [ -n "${SELF_GATE:-}" ]; then CAP_SIGNAL=INT bash "$here/scripts/capped.sh" "$1" "$2" 8>&-; r=$?
  else
    exec 6> >(ulimit -f $(( ${TEST_LOG_MAX_MB:-200} * 1024 )); exec tee "$log" 8>&-); t=$!
    CAP_SIGNAL=INT bash "$here/scripts/capped.sh" "$1" "$2" >&6 2>&1 6>&- 8>&-; r=$?; exec 6>&-
    for _ in $(seq 50); do kill -0 "$t" 2>/dev/null || break; sleep 0.1; done   # its last lines; not for ever: a program left behind can hold the pipe
  fi
  exec 8>&-
  case "$r" in 124|137) echo "HUNG: a test did not end; the place it stood at is above. Fix the cause, then run again."; return 1 ;; esac
  return "$r"
}
if [ $# -gt 0 ]; then
  if [ "${RUN_TESTS_INNER:-}" = 1 ]; then profile_quick_tests "$@"; exit $?; fi
  # the profile's function needs this shell, so the script runs itself under the limit; the paths were checked above
  limited "${TEST_QUICK_TIMEOUT:-1200}" "RUN_TESTS_INNER=1 exec bash '$here/scripts/run_tests.sh' $*"; exit $?
fi
tree="$(git rev-parse 'HEAD^{tree}')"; mark="$ORCH_DIR/tasks/$id.fast-green"
ver="$(bash "$here/scripts/test_version.sh" "$id" --run)"
clean="$(git status --porcelain)"
if [ -z "$clean" ] && [ "$(cat "$mark" 2>/dev/null)" = "$tree $ver" ]; then echo "GREEN (this tree already passed)"; exit 0; fi
limited "${TEST_SOURCE_TIMEOUT:-1500}" "$TEST_SOURCE"; rc=$?
[ "$rc" = 0 ] || { echo "RED (rc $rc)"; exit 1; }
[ -n "$clean" ] || echo "$tree $ver" > "$mark"
echo "GREEN"
