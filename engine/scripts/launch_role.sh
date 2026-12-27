#!/usr/bin/env bash
# usage: launch_role.sh <executor|reviewer|docs_reviewer|designer|design_reviewer> <TASK-ID> [commit]
# Prepares the role's tree and runs claude headless; the message is $PROMPT_FILE, the JSON reply goes to stdout.
# Role text = roles/<role>.md + profiles/<repo>/roles/<role>.md. LAUNCH_PRINT_ROLE=1: print text, model and rules only.
# Only the executor may write, and only in its clone. Rules are tool permissions, not a sandbox: the tests an executor
# writes run as this user.
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
here="$(cd "$(dirname "$0")/.." && pwd)"
source "$here/config.env"; source "$here/scripts/repo_env.sh"; source "$here/scripts/profile_extras.sh"
role="${1:?role}"; id="${2:?task id}"; commit="${3:-}"
[[ "$id" =~ ^T-[0-9]+$ ]] || { echo "bad task id" >&2; exit 1; }
case "$role" in executor|reviewer|docs_reviewer|designer|design_reviewer) ;; *) echo "bad role: $role" >&2; exit 1 ;; esac
task="$ORCH_DIR/tasks/$id.md"; [ -f "$task" ] || { echo "no task file: $task" >&2; exit 1; }
load_repo "$id"; load_extras
read -r model effort <<< "$(PICK_EFFORT=1 "$here/scripts/pick_model.sh" "$role" "$task")"
clone="$WT_DIR/exec-$id"; S="$ORCH_DIR/scripts"
role_file="$ORCH_DIR/tasks/$id.$role.prompt.md"
{ echo "ORCH_DIR = $ORCH_DIR (task files: $ORCH_DIR/tasks/)"; echo; cat "$ORCH_DIR/roles/$role.md"
  f="$ORCH_DIR/profiles/$REPO_NAME/roles"
  for x in common "$role"; do [ -f "$f/$x.md" ] && { echo; cat "$f/$x.md"; }; done
  # --safe-mode loads no CLAUDE.md of the repo, and none of the user's memory, plugins or connectors
  [ "${ROLE_SLIM:-1}" = 0 ] || { echo; echo "If the cwd has a CLAUDE.md, read it before anything else: it holds the rules of the repo."; }; true
} > "$role_file.tmp" && mv -f "$role_file.tmp" "$role_file"

allow=( "Bash(ls *)" "Bash(wc *)" "Bash(grep *)" )
deny=( "Bash(git push*)" "Bash(git merge*)" "Bash(git rebase*)" "Bash(git reset*)" "Bash(git worktree*)" "Bash(git remote*)"
  "Bash(git -C *)" "Bash(git config*)" "Bash(sudo *)" "Bash(ssh *)" "Bash(scp *)" "Bash(rsync *)" "Bash(docker *)"
  "Bash(systemctl *)" "Bash(curl *)" "Bash(wget *)" "Bash(mosquitto_pub*)" "Bash(cp *)" "Bash(mv *)" "Bash(rm *)" "Bash(tee *)" "Bash(git *--output*)"
  "WebFetch" "WebSearch" "Agent" "Edit(/$REPO_URL/**)" "Edit(/$REPO/**)" )
for d in ${DENY_PATHS:-}; do deny+=( "Read(/$d/**)" "Edit(/$d/**)" "Bash(*$d*)" ); done
for d in scripts roles tasks mirror profiles docs review; do deny+=( "Edit(/$ORCH_DIR/$d/**)" ); done
for f in config.env models.conf CLAUDE.md journal.md; do deny+=( "Edit(/$ORCH_DIR/$f)" ); done
perm=(); limit="${ROLE_TIMEOUT:-2700}"; tools="Bash,Read"
if [ "$role" = executor ]; then
  allow+=( "Bash(git status*)" "Bash(git diff*)" "Bash(git log*)" "Bash(git show*)" "Bash(git add *)" "Bash(git commit *)" "Bash(git rm *)" "Bash(git mv *)"
    "Bash($S/run_tests.sh*)" "Bash($S/self_gate.sh*)" "Bash($S/accept.sh*)" )
  perm=(--permission-mode acceptEdits); limit="${EXEC_TIMEOUT:-5400}"; tools="Bash,Read,Edit,Write"
else deny+=( "Edit" "Write" "NotebookEdit" "Bash(git *)" ); fi
IFS=',' read -ra x <<< "$([ "$role" = executor ] && echo "${ALLOW_EXECUTOR:-}" || echo "${ALLOW_REVIEWER:-}")"
allow+=( "${x[@]}" )
if [ "${LAUNCH_PRINT_ROLE:-0}" = 1 ]; then
  echo "== model: $model $effort, limit $limit s"; printf '== allow: %s\n' "${allow[@]}"; printf '== deny: %s\n' "${deny[@]}"; cat "$role_file"; exit 0
fi

# Base: pinned in the task file at the first start (main of the mirror), so every stage measures the same range
base="$(sed -nE 's/^- Base:[[:space:]]*([0-9a-f]{7,40}).*/\1/p' "$task" | head -n1)"
case "$role" in executor|designer|design_reviewer)
  "$S/sync_mirror.sh" "$id" || exit 3
  if [ -z "$base" ]; then
    base="$(git -C "$REPO" rev-parse "$MAIN_LOCAL_REF")"
    sed -i "s/^- Base:.*/- Base: $base/" "$task"; grep -q "^- Base: $base" "$task" || { echo "no '- Base:' line in $task" >&2; exit 1; }
  fi
  git -C "$REPO" cat-file -e "$base^{commit}" 2>/dev/null || git -C "$clone" cat-file -e "$base^{commit}" 2>/dev/null ||
    { echo "Base $base is neither in the mirror nor in the clone" >&2; exit 3; } ;;
esac
case "$role" in
  executor)
    if [ ! -d "$clone/.git" ]; then
      mkdir -p "$WT_DIR"; git clone -q "$REPO" "$clone"; git -C "$clone" remote remove origin
      git -C "$clone" checkout -q -b "exec/$id" "$base"
      git -C "$clone" config user.email "$GIT_EMAIL"; git -C "$clone" config user.name "${GIT_NAME:-$(git config --global user.name || echo conveyor)}"
    fi
    wt="$clone" ;;
  reviewer|docs_reviewer)
    [[ "$commit" =~ ^[0-9a-f]{7,40}$ && -n "$base" ]] || { echo "commit and Base must be shas" >&2; exit 1; }
    wt="$REVIEW_DIR/review-$id"; rm -rf "$wt"; mkdir -p "$wt"
    git -C "$clone" archive "$commit" | tar -x -C "$wt"
    git -C "$clone" diff "$base..$commit" > "$ORCH_DIR/tasks/$id.diff"
    git -C "$clone" log --format='--- %h%n%B' "$base..$commit" > "$ORCH_DIR/tasks/$id.commitmsg"
    rm -f "$ORCH_DIR/tasks/$id.delta.diff"
    if [ "$role" = reviewer ] && [[ "${REVIEW_PREV:-}" =~ ^[0-9a-f]{7,40}$ ]]; then
      git -C "$clone" diff "$REVIEW_PREV" "$commit" > "$ORCH_DIR/tasks/$id.delta.diff"
    fi ;;
  *)
    wt="$REVIEW_DIR/$role-$id"; rm -rf "$wt"; mkdir -p "$wt"
    git -C "$REPO" archive "$base" | tar -x -C "$wt" ;;
esac
dirs=(); IFS=':' read -ra in_dirs <<< "${ROLE_ADD_DIRS:-}"
for d in "${in_dirs[@]}"; do [ -d "$d" ] && { dirs+=( --add-dir "$d" ); deny+=( "Edit(/$d/**)" ); }; done
resume=()
[ "$role" = executor ] && [[ "${EXEC_RESUME:-}" =~ ^[0-9a-f-]{20,}$ ]] && resume=(--resume "$EXEC_RESUME")
if [[ "${RESEND_SESSION:-}" =~ ^[0-9a-f-]{20,}$ ]]; then resume=(--resume "$RESEND_SESSION"); limit=600; fi
cd "$wt"
# a Bash call of a role may outlive the 10 minute default: the fast tests can wait for the test slot
export BASH_DEFAULT_TIMEOUT_MS=1800000 BASH_MAX_TIMEOUT_MS=3600000
slim=(); [ "${ROLE_SLIM:-1}" = 0 ] || slim=(--safe-mode --tools "$tools")
[ -z "$effort" ] || slim+=(--effort "$effort")
export ORCH_DIR ROLE_STALL="${ROLE_STALL:-900}" ROLE_STALL_TOOL="${ROLE_STALL_TOOL:-2700}"
# the message goes via stdin: the variadic tool flags would swallow a positional prompt
exec python3 -I "$S/run_role.py" "$id" "$role" "$model" "${effort:--}" "$limit" -- \
  "${CLAUDE_BIN:-claude}" -p --output-format stream-json --verbose --settings '{"language":"english"}' "${slim[@]}" "${resume[@]}" --model "$model" \
  --append-system-prompt-file "$role_file" --add-dir "$ORCH_DIR/tasks" --add-dir "$ORCH_DIR/roles" --add-dir "$ORCH_DIR/profiles/$REPO_NAME" "${dirs[@]}" "${perm[@]}" \
  --allowedTools "${allow[@]}" --disallowedTools "${deny[@]}" < "${PROMPT_FILE:?}"
