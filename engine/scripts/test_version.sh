#!/usr/bin/env bash
# usage: test_version.sh <ID | repo> [--run]   version of everything outside the task tree that decides a test verdict:
# the tester code, the repo profile, tasks/quarantine.json, the profile's flaky list and the
# TEST_/TRAILER_ lines of config.env, plus whatever the profile's hook profile_test_version prints (e.g. the
# digest of a test image). A memoised test report and a baseline are reused only for the same tree AND version.
# --run: only what decides how the suites RUN (no test_cases.py, quarantine, flaky list: they only judge red cases);
# every full version is mapped to its run version in tasks/test_versions.map, so a clean green report survives them.
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
source "$here/config.env"; source "$here/scripts/repo_env.sh"
load_repo "${1:?task id or repo}" >/dev/null || exit 3
full="$({
  cat "$here/scripts/tester.sh" "$here/scripts/test_cases.py" "$here/scripts/repo_env.sh" "$here/scripts/test_slot.sh" \
      "$ORCH_DIR/profiles/$REPO_NAME.sh" 2>/dev/null
  echo "== quarantine"; cat "$ORCH_DIR/tasks/quarantine.json" 2>/dev/null
  echo "== flaky"; profile_flaky_cases
  echo "== config"; grep -E '^(TEST_|TRAILER_)' "$ORCH_DIR/config.env"
  echo "== profile"; profile_test_version 2>/dev/null
} | sha1sum | cut -c1-16)"
run="$({
  cat "$here/scripts/tester.sh" "$here/scripts/repo_env.sh" "$here/scripts/test_slot.sh" \
      "$ORCH_DIR/profiles/$REPO_NAME.sh" 2>/dev/null
  echo "== config"; grep -E '^(TEST_|TRAILER_)' "$ORCH_DIR/config.env"
  echo "== profile"; profile_test_version 2>/dev/null
} | sha1sum | cut -c1-16)"
map="$ORCH_DIR/tasks/test_versions.map"
grep -qs "^$full " "$map" || echo "$full $run" >> "$map"
if [ "${2:-}" = --run ]; then echo "$run"; else echo "$full"; fi
