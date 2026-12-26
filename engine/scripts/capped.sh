#!/usr/bin/env bash
# usage: capped.sh <seconds> <bash command string>      (cwd = the clone; stdout/stderr = the log)
# Runs the command with a wall-clock timeout and a cap on the size of anything it writes (the log):
# a hung or spinning test must
# end as a red stage with a short log, not as a full disk. Cap: TEST_LOG_MAX_MB of config.env (200).
# CAP_SIGNAL: the first signal at the timeout (TERM); 30 s later KILL.
secs="${1:?seconds}"; cmd="${2:?command}"
mb="${TEST_LOG_MAX_MB:-200}"
( ulimit -f $(( mb * 1024 )); exec python3 -I "$(dirname "${BASH_SOURCE[0]}")/limited.py" "$secs" "${CAP_SIGNAL:-TERM}" "${CAP_KILL_S:-30}" "$cmd" )
rc=$?
case "$rc" in
  124|137|153)
    why="timeout ${secs}s"; [ "$rc" = 153 ] && why="output over ${mb} MB"
    echo; echo "!!! conveyor: stage killed ($why, rc $rc); the log above is cut here"
    ;;
esac
exit "$rc"
