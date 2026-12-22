#!/usr/bin/env bash
# Source after config.env. load_repo <task-id | repo-name> loads profiles/<name>.sh and sets REPO_NAME REPO_URL REPO
# MAIN_BRANCH MAIN_REF MAIN_LOCAL_REF TEST_SOURCE TEST_COMPILED PREFLIGHT_* and the profile_* hooks.
# A task id reads "- Repo:" of tasks/<ID>.md (no such line: DEFAULT_REPO).
# Test stages: TEST_SOURCE = the fast stage (the executor and the tester), TEST_COMPILED = the full suite (tester only).
_default_hooks() {
  profile_sync() {   # fetch main of the live repo into the bare mirror; the live tree is only read
    [ -d "$REPO" ] || { mkdir -p "$(dirname "$REPO")" && git init -q --bare "$REPO" &&
      git -C "$REPO" symbolic-ref HEAD "refs/heads/$MAIN_BRANCH"; } || return 3
    git -C "$REPO" fetch -q "$REPO_URL" "+$MAIN_REF:refs/heads/$MAIN_BRANCH"
  }
  profile_failed_cases() { grep -oE '^(FAILED|ERROR) [^ ]+' "$2" | awk '{print $2}'; return 0; }
  profile_run_case() { return 3; }
  profile_base_ref() { echo "$1"; }
  profile_env_check() { return 0; }
  profile_flaky_cases() {
    [ -n "${TEST_FLAKY_FILE:-}" ] && [ -f "$TEST_FLAKY_FILE" ] && grep -vE '^[[:space:]]*(#|$)' "$TEST_FLAKY_FILE"
    return 0
  }
  profile_test_version() { return 0; }
  profile_accept_env() { :; }   # environment of the acceptance commands
}
load_repo() {
  local arg="${1:-}" name="" task v
  [ -f "$ORCH_DIR/profiles/$arg.sh" ] && name="$arg"
  if [ -z "$name" ]; then
    task="$ORCH_DIR/tasks/$arg.md"
    [ -n "$arg" ] && [ -f "$task" ] && name="$(sed -nE 's/^- Repo:[[:space:]]*([^[:space:]]+).*/\1/p' "$task" | head -n1)"
    name="${name:-$DEFAULT_REPO}"
  fi
  [ -f "$ORCH_DIR/profiles/$name.sh" ] || { echo "unknown repo: $name" >&2; return 1; }
  unset -f profile_land profile_merged 2>/dev/null
  for v in ${!PREFLIGHT_@}; do case "$v" in PREFLIGHT_CLONE) ;; *) unset "$v" ;; esac; done
  unset TEST_FLAKY_FILE TEST_SOURCE TEST_COMPILED MAIN_REF
  _default_hooks
  export REPO_NAME="$name"
  # shellcheck disable=SC1090
  source "$ORCH_DIR/profiles/$name.sh"
  [ -n "${REPO_URL:-}" ] && [ -n "${REPO:-}" ] && [ -n "${MAIN_BRANCH:-}" ] && declare -F profile_land >/dev/null ||
    { echo "repo $name: incomplete profile" >&2; return 1; }
  MAIN_REF="${MAIN_REF:-refs/heads/$MAIN_BRANCH}"; MAIN_LOCAL_REF="refs/heads/$MAIN_BRANCH"
  TEST_SOURCE="${TEST_SOURCE:-}"; TEST_COMPILED="${TEST_COMPILED:-}"
  export MAIN_LOCAL_REF
  for v in ${!PREFLIGHT_@}; do export "${v?}"; done
}
