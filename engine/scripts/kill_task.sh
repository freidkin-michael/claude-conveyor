#!/usr/bin/env bash
# usage: kill_task.sh <ID>   stop everything a task runs: each router/launch_role/tester tree of that id and every
# process that names wt/exec-<ID>, children first. Never touches containers.
set -u
id="${1:?task id}"
kill_tree() { local c; for c in $(pgrep -P "$1"); do kill_tree "$c"; done; kill "$1" 2>/dev/null; }
pids() {
  pgrep -f "[r]outer\.sh [a-z_]+ ${id}( |$)"
  pgrep -f "[l]aunch_role\.sh [a-z_]+ ${id}( |$)"
  pgrep -f "[t]ester\.sh ${id}( |$)"
  pgrep -f "[w]t/exec-${id}(/| |$)"
}
for p in $(pids | sort -u); do
  [ "$p" = "$$" ] || kill_tree "$p"
done
sleep 1
left="$(pids | sort -u | grep -vx "$$")"
if [ -z "$left" ]; then echo "kill_task $id: nothing left"; else echo "kill_task $id: still running: $left"; exit 1; fi
