# Profile of repo @REPO@: the only place with facts about it (sourced by scripts/repo_env.sh).
# REPO_URL: the live repo. The belt only fetches from it; profile_land is the one writer.
REPO_URL=@REPO_URL@
REPO="$ORCH_DIR/mirror/@REPO@.git"
MAIN_BRANCH=@MAIN@
# FILL both, with commands that run in a clone. SOURCE = fast (executor and tester), COMPILED = everything (tester only).
TEST_SOURCE="echo 'FILL TEST_SOURCE in the profile'; false"
TEST_COMPILED="echo 'FILL TEST_COMPILED in the profile'; false"
PREFLIGHT_SUBJECT_MAX=120
PREFLIGHT_ASCII=0
PREFLIGHT_COMMENT_MAX=6
PREFLIGHT_FORBID_REGEX='\bT-[0-9]+\b'
# the test files an executor names while it works
profile_quick_tests() { python3 -m pytest -q "$@"; }
# optional: tools missing on this host -> print why, return 3
# profile_env_check() { command -v node >/dev/null || { echo "node is missing"; return 3; }; }
# optional: one failed case again: 0 passed, 1 failed, 3 cannot tell (a skip is no pass)
# profile_run_case() { python3 -m pytest -q "$1"; }
profile_land() {   # <ID> <clone> <full sha>: exactly the approved commit, fast-forward only
  [ "$(git -C "$REPO_URL" symbolic-ref --short HEAD)" = "$MAIN_BRANCH" ] || { echo "the live tree is not on $MAIN_BRANCH" >&2; return 3; }
  [ -z "$(git -C "$REPO_URL" status --porcelain --untracked-files=no)" ] || { echo "the live tree has local edits" >&2; return 3; }
  git -C "$REPO_URL" fetch -q "$2" "$3" || return 3
  git -C "$REPO_URL" merge -q --ff-only "$3" || { echo "main moved: rebase first" >&2; return 1; }
}
