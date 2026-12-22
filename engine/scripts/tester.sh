#!/usr/bin/env bash
# usage: tester.sh <ID> [commit]
# Fast stage (TEST_SOURCE), then the full suite (TEST_COMPILED) when the fast one is green, in one test slot. A red
# case is judged by scripts/test_cases.py: quarantined, flaky-listed and passed alone, or red on the base commit too
# do not count. Writes tasks/<ID>.test-<sha>.json. Exit 0 green, 1 red, 3 environment or an untestable clone.
set -uo pipefail
unset INVOCATION_ID JOURNAL_STREAM
here="$(cd "$(dirname "$0")/.." && pwd)"
source "$here/config.env"; source "$here/scripts/repo_env.sh"; source "$here/scripts/test_slot.sh"
id="${1:?task id}"; want="${2:-}"
[[ "$id" =~ ^T-[0-9]+$ ]] || { echo "bad task id" >&2; exit 3; }
clone="$WT_DIR/exec-$id"; task="$ORCH_DIR/tasks/$id.md"
load_repo "$id" || exit 3
[ -n "$TEST_SOURCE" ] && [ -n "$TEST_COMPILED" ] || { echo "repo $REPO_NAME: no tests configured"; exit 3; }
[ -d "$clone/.git" ] || { echo "no clone for $id"; exit 3; }
g() { git -C "$clone" "$@"; }
sha="$(g rev-parse --short=7 HEAD)"
[ -z "$want" ] || [ "$(g rev-parse --short=7 "$want" 2>/dev/null)" = "$sha" ] || { echo "clone HEAD $sha is not $want"; exit 3; }
[ -z "$(g status --porcelain)" ] || { echo "clone is dirty or mid-rebase"; exit 3; }
tbase="$(sed -nE 's/^- Base:[[:space:]]*([0-9a-f]{7,40}).*/\1/p' "$task" | head -n1)"
[ -n "$tbase" ] && [ "$(g rev-parse "$tbase^{commit}" 2>/dev/null)" != "$(g rev-parse HEAD)" ] && g merge-base --is-ancestor "$tbase" HEAD 2>/dev/null ||
  { echo "task Base '$tbase' is not a strict ancestor of HEAD $sha"; exit 3; }
tree="$(g rev-parse 'HEAD^{tree}')"; TEST_VERSION="$("$here/scripts/test_version.sh" "$id")"; export TEST_VERSION
out="$ORCH_DIR/tasks/$id.test-$sha"
journal() { printf '%s | %s | %s | %s\n' "$(date '+%Y-%m-%d %H:%M')" "$id" "$1" "$2" >> "$ORCH_DIR/journal.md"; }
if ! msg="$(profile_env_check 2>&1)"; then
  python3 -I - "$out.json" "$id" "$sha" "$tree" "${msg:-profile_env_check failed}" <<'PY'
import json, os, sys
p, i, sha, tree, msg = sys.argv[1:]
none = {"rc": -1, "failed": [], "unexplained": []}
json.dump({"type": "test_report", "task": i, "commit": sha, "tree": tree, "green": False, "env_error": msg,
           "source": none, "compiled": none}, open(p + ".tmp", "w"), indent=1)
os.replace(p + ".tmp", p)
PY
  journal "tester: environment not ready (not the task)" "$sha ${msg:0:200}"; exit 3
fi
exec 7>"$clone/.git/belt-run.lock"; flock -w 3600 7 || { echo "another run holds $clone for an hour"; exit 3; }
take_test_slot
journal "tester started" "$sha"
cd "$clone" || exit 3
t0=$(date +%s); rm -f "$out".*.cases.json; : > "$out.compiled.log"
cases() { python3 -I "$here/scripts/test_cases.py" classify "$id" "$1" "$2" "$out" "$clone" "$tbase" > /dev/null 9>&- 7>&-; }
"$here/scripts/capped.sh" "${TEST_SOURCE_TIMEOUT:-1500}" "$TEST_SOURCE" > "$out.source.log" 2>&1 9>&- 7>&-; src=$?
ok=1; [ "$src" = 0 ] || { cases source "$src" || ok=0; }
t1=$(date +%s); full=-1
if [ "$ok" = 1 ]; then
  "$here/scripts/capped.sh" "${TEST_COMPILED_TIMEOUT:-2400}" "$TEST_COMPILED" > "$out.compiled.log" 2>&1 9>&- 7>&-; full=$?
  [ "$full" = 0 ] || cases compiled "$full"
fi
t2=$(date +%s); behind=0; conflicts=""
if bm="$("$here/scripts/behind_main.sh" "$id" "$sha")"; then behind="${bm%% *}"; conflicts="${bm#* }"; fi
trailer=0; [ -n "${TRAILER_REGEX:-}" ] && g log --format=%B "$tbase..HEAD" | grep -qiE -e "$TRAILER_REGEX" && trailer=1
export TEST_TREE="$tree" TEST_FULL_RUN=1 TEST_SHARDS_RUN="" TEST_COMPILED_SKIPPED=0 TEST_STAGE_SECONDS="{\"source\": $((t1-t0)), \"compiled\": $((t2-t1))}"
if python3 -I "$here/scripts/test_cases.py" report "$id" "$sha" "$src" "$full" "$out" "$behind" "$conflicts" "$((t2-t0))" "$trailer" "${TRAILER_POLICY:-allow}"; then
  journal "tester green" "$sha $((t2-t0))s behind=$behind"; exit 0
fi
journal "tester RED" "$sha $((t2-t0))s $(basename "$out").json"; exit 1
