#!/usr/bin/env bash
# usage: capped.sh <seconds> <bash command string>      (cwd = the clone; stdout/stderr = the log)
# Runs the command with a wall-clock timeout and a cap on the size of anything it writes (the log):
# a hung or spinning test must
# end as a red stage with a short log, not as a full disk. Cap: TEST_LOG_MAX_MB of config.env (200).
secs="${1:?seconds}"; cmd="${2:?command}"
mb="${TEST_LOG_MAX_MB:-200}"
( ulimit -f $(( mb * 1024 )); exec timeout -k 30 "$secs" bash -c "$cmd" )
rc=$?
case "$rc" in
  124|137|153)
    why="timeout ${secs}s"; [ "$rc" = 153 ] && why="output over ${mb} MB"
    echo; echo "!!! conveyor: stage killed ($why, rc $rc); the log above is cut here"
    ;;
esac
exit "$rc"
