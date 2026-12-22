#!/usr/bin/env bash
# Source after repo_env.sh; call load_extras after load_repo. Reads profiles/$REPO_NAME/conveyor.env: the
# settings of a repo profile that no test verdict depends on, so they stay outside scripts/test_version.sh
# (an edit here does not void the test memos of tasks in flight): role permissions
# (ALLOW_EXECUTOR, ALLOW_REVIEWER, DENY_PATHS), MERGED_CHECK.
load_extras() {
  local f="$ORCH_DIR/profiles/${REPO_NAME:?load_repo first}/conveyor.env"
  unset ALLOW_EXECUTOR ALLOW_REVIEWER DENY_PATHS MERGED_CHECK
  # shellcheck disable=SC1090
  [ -f "$f" ] && source "$f"
  return 0
}
