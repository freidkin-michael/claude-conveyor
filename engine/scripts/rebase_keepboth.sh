#!/usr/bin/env bash
# usage: rebase_keepboth.sh <clone> <onto>   rebase the clone's branch onto <onto> (diff3 conflict style); hunks where
# both sides only added lines keep both (scripts/resolve_keepboth.py). Any other conflict: rebase --abort, the
# clone stays as it was, exit 2. After a resolved rebase a file that now holds two identical non-blank lines in
# a row, one of them added (git diff <onto>..HEAD), restores the pre-rebase head and exits 2. The resolved files
# are listed in <git dir>/keepboth.files (empty: no conflict). Used by rebase_task.sh.
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
c="$1"; g() { git -C "$c" -c merge.conflictStyle=diff3 "$@"; }
gd="$(git -C "$c" rev-parse --absolute-git-dir)" || exit 3
pre="$(git -C "$c" rev-parse HEAD)" && onto="$(git -C "$c" rev-parse "$2^{commit}")" || exit 3
list="$gd/keepboth.files"; : > "$list"
in_rebase() { [ -d "$gd/rebase-merge" ] || [ -d "$gd/rebase-apply" ]; }
refuse() { g rebase --abort >/dev/null 2>&1; : > "$list"; exit 2; }
if ! g rebase "$onto" >/dev/null 2>&1; then
  in_rebase || { echo "REBASE FAILED before any commit was applied (dirty clone?): $c"; exit 2; }
  while in_rebase; do
    if [ -z "$(git -C "$c" diff --name-only --diff-filter=U)" ]; then
      echo "REBASE FAILED: stopped without a conflict in $c (rebase aborted)"; refuse
    fi
    python3 "$here/scripts/resolve_keepboth.py" "$c" || refuse
    git -C "$c" diff --name-only --diff-filter=U >> "$list"
    git -C "$c" diff -z --name-only --diff-filter=U | xargs -0 git -C "$c" add -- || refuse
    GIT_EDITOR=true g rebase --continue >/dev/null 2>&1 || in_rebase || { echo "REBASE FAILED: rebase --continue in $c"; exit 2; }
  done
fi
[ -s "$list" ] || exit 0
# a keep-both of lines both sides changed shows as a line twice in a row
dups="$(sort -u "$list" | while IFS= read -r f; do git -C "$c" diff -U1 "$onto" HEAD -- "$f" | python3 -I -c '
import sys
f, prev, out = sys.argv[1], None, []
for l in sys.stdin.read().splitlines():
    if l.startswith(("@@", "+++", "---", "diff ", "index ")):
        prev = None; continue
    if l.startswith("-"):
        continue
    cur = (l[1:], l.startswith("+"))
    if prev and cur[0].strip() and cur[0] == prev[0] and (cur[1] or prev[1]):
        out.append(cur[0].strip()[:60])
    prev = cur
if out:
    print(f"REBASE CONFLICT (needs a hand resolve): {f}: line twice in a row after keep-both: {out[0]}")
' "$f"; done)"
if [ -n "$dups" ]; then
  echo "$dups"
  git -C "$c" reset -q --hard "$pre"; : > "$list"
  echo "restored $c to its pre-rebase head ${pre:0:9}"
  exit 2
fi
sort -u "$list" | sed 's/^/kept both: /'
