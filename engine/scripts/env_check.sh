#!/usr/bin/env bash
# usage: env_check.sh <ID | repo>   can the tests of the task's repo run on this host? (hook profile_env_check)
# Exit 0 ok, 1 environment problem (stdout: what is missing), 3 cannot load the repo profile.
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
source "$here/config.env"; source "$here/scripts/repo_env.sh"
load_repo "${1:?task id or repo}" || exit 3
msg="$(profile_env_check 2>&1)" && exit 0
echo "${msg:-profile_env_check of $REPO_NAME failed}"; exit 1
