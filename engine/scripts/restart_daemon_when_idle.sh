#!/usr/bin/env bash
# Restart the conveyor daemon at the first moment no job that a restart would lose is in flight.
# A restart resets running jobs to pending; only an executor is adopted again (the daemon waits for its
# still-running router), so any other running job (a test run, a review, a design) makes the moment busy.
# The daemon is found and started by scripts/daemon.sh (lock file + pid, not the command line).
# Bounded: gives up after 2 h. Usage: scripts/restart_daemon_when_idle.sh
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
busy() {
  # a tester of this dir still running (e.g. adopted by the daemon after an earlier restart)
  local p c
  for p in $(pgrep -f '[t]ester\.sh ' 2>/dev/null); do
    c="$(tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null)"
    case "$c" in
      "bash $here/scripts/tester.sh "*) return 0 ;;
      "bash scripts/tester.sh "*) [ "$(readlink -f "/proc/$p/cwd" 2>/dev/null)" = "$here" ] && return 0 ;;
    esac
  done
  python3 -I - "$here" <<'PY' && return 0
import glob, json, sys
for f in glob.glob(sys.argv[1] + "/tasks/*.flow.json"):
    try:
        j = json.load(open(f)).get("jobs", {})
    except (OSError, ValueError):
        continue
    if any(s == "running" and k != "exec" for k, s in j.items()):
        sys.exit(0)
sys.exit(1)
PY
  return 1
}
for _ in $(seq 1 240); do
  if ! busy; then
    old="$("$here/scripts/daemon.sh" pid)"
    "$here/scripts/daemon.sh" stop || { echo "could not stop the daemon (pid ${old:-?}); not restarted"; exit 1; }
    "$here/scripts/daemon.sh" start || exit 1
    printf '%s | - | daemon restarted (idle moment) | old pid %s\n' "$(date '+%Y-%m-%d %H:%M')" "${old:-none}" >> "$here/journal.md"
    echo "restarted at $(date +%H:%M): old pid ${old:-none}"
    python3 "$here/scripts/conveyor.py" status
    exit 0
  fi
  sleep 30
done
echo "gave up after 2 h: a job that a restart would lose was always running"
exit 1
