#!/usr/bin/env bash
# usage: setup.sh <dir> <live repo> [name]    new conveyor dir for one repo
#        setup.sh --update <dir>              replace the engine (scripts, roles, tests) of an existing dir
# A new dir gets config.env, models.conf, CLAUDE.md, a task template and a profile to fill. An update touches none of
# those, and refuses while the daemon or a role runs. Nothing is started.
set -euo pipefail
src="$(cd "$(dirname "${BASH_SOURCE[0]}")/engine" && pwd)"
ver="$(sed -nE 's/.*"version": *"([^"]+)".*/\1/p' "$src/../.claude-plugin/plugin.json" | head -n1)"
engine() {   # each dir is swapped whole, so a removed script does not stay behind
  local d
  for d in scripts roles tests; do
    rm -rf "$1/.$d.new"; cp -r "$src/$d" "$1/.$d.new"; rm -rf "$1/$d"; mv "$1/.$d.new" "$1/$d"
  done
  sed "s|@ORCH_DIR@|$1|g" "$src/systemd/conveyor.service" > "$1/conveyor.service"
  echo "$ver" > "$1/.engine-version"
}
if [ "${1:-}" = --update ]; then
  dir="$(cd "${2:?dir}" && pwd -P)"; [ -f "$dir/config.env" ] && [ -f "$dir/scripts/conveyor.py" ] || { echo "$dir is not a conveyor dir" >&2; exit 1; }
  if bash "$dir/scripts/daemon.sh" pid >/dev/null; then echo "the daemon runs: belt stop first" >&2; exit 1; fi
  if pgrep -f "$dir/scripts/(router|launch_role|tester)\.sh" >/dev/null; then echo "a role or the tester still runs in $dir" >&2; exit 1; fi
  if [ -d "$dir/.git" ] && [ -n "$(git -C "$dir" status --porcelain -- scripts roles tests)" ]; then
    echo "local edits in scripts, roles or tests: commit them first" >&2; exit 1; fi
  engine "$dir"; echo "engine $ver installed in $dir"; exit 0
fi
dir="${1:?usage: setup.sh <dir> <live repo> [name]}"; live="$(git -C "${2:?live repo}" rev-parse --show-toplevel)"
name="${3:-$(basename "$live")}"
[[ "$name" =~ ^[A-Za-z0-9_.-]+$ ]] || { echo "bad repo name: $name" >&2; exit 1; }
[ ! -e "$dir" ] || [ -z "$(ls -A "$dir")" ] || { echo "$dir is not empty" >&2; exit 1; }
main="$(git -C "$live" symbolic-ref --short HEAD)"; mail="$(git -C "$live" config user.email)" || { echo "set git user.email first" >&2; exit 1; }
mkdir -p "$dir/tasks" "$dir/profiles"; dir="$(cd "$dir" && pwd -P)"
[[ "$dir$live$HOME" != *[[:space:]]* ]] || { echo "paths with spaces are not supported" >&2; exit 1; }
engine "$dir"
cp "$src/models.conf" "$src/CLAUDE.md" "$dir/"; cp "$src/gitignore" "$dir/.gitignore"; cp "$src/config.env.example" "$dir/config.env"
cp "$src/tasks/TEMPLATE.md" "$dir/tasks/"; cp -r "$src/profiles/_template" "$dir/profiles/$name"; cp "$src/profiles/_template.sh" "$dir/profiles/$name.sh"
sed -i "s|@ORCH_DIR@|$dir|g; s|@GIT_EMAIL@|$mail|g; s|@REPO_URL@|$live|g; s|@REPO@|$name|g; s|@MAIN@|$main|g; s|@HOME@|$HOME|g" \
  "$dir/config.env" "$dir/tasks/TEMPLATE.md" "$dir/profiles/$name.sh" "$dir/profiles/$name"/{conveyor.env,invariants.md,roles/common.md}
git -C "$dir" init -q -b main; git -C "$dir" add -A
git -C "$dir" -c user.email="$mail" -c user.name="$(git config user.name || echo conveyor)" commit -qm "Conveyor $ver for $name"
echo "conveyor $ver in $dir, repo $name ($live, $main)"
echo "next: fill profiles/$name.sh (tests) and profiles/$name/; then: belt use $dir"
