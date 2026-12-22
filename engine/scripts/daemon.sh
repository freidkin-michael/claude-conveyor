#!/usr/bin/env bash
# usage: daemon.sh pid | start | stop | status      the conveyor daemon of THIS orchestration dir
# The daemon is found by its lock file tasks/conveyor.lock, never by its command line (it may be started
# as `python3 scripts/conveyor.py run`, by an absolute path, or from another cwd): the pid it writes there
# while it holds the flock, or (a daemon of an older version writes no pid) the process holding that file
# open. A pid counts only if the lock is held and the process runs this dir's scripts/conveyor.py.
# start is the one start path (setsid, absolute path, log tasks/conveyor.daemon.log); a no-op if it runs.
# Exit: pid/status 0 running, 1 not running; start 0 running after it; stop 0 stopped, 1 still running.
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
lock="$here/tasks/conveyor.lock"
script="$here/scripts/conveyor.py"
unit="conveyor-$(basename "$here" | tr -c 'A-Za-z0-9_.\n' -).service"
unit_file="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$unit"

held() { [ -e "$lock" ] && ! flock -n "$lock" true 2>/dev/null; }

ours() {   # pid -> 0 if it runs "<python> .../conveyor.py run" resolving to this dir's script
  local p="$1" cwd a
  [ -r "/proc/$p/cmdline" ] || return 1
  cwd="$(readlink "/proc/$p/cwd" 2>/dev/null)" || return 1
  mapfile -d '' -t a < "/proc/$p/cmdline" 2>/dev/null || return 1
  [ "${#a[@]}" -ge 3 ] && [ "${a[-1]}" = run ] || return 1
  case "${a[-2]}" in
    /*) [ "$(realpath -m "${a[-2]}")" = "$(realpath -m "$script")" ] ;;
    *)  [ "$(realpath -m "$cwd/${a[-2]}")" = "$(realpath -m "$script")" ] ;;
  esac
}

daemon_pid() {
  local p fd
  held || return 1
  p="$(head -c 32 "$lock" 2>/dev/null | tr -dc '0-9')"
  if [ -n "$p" ] && ours "$p"; then echo "$p"; return 0; fi
  for fd in $(find /proc/[0-9]*/fd -maxdepth 1 -lname "$lock" 2>/dev/null); do
    p="${fd#/proc/}"; p="${p%%/*}"
    ours "$p" && { echo "$p"; return 0; }
  done
  return 1
}

case "${1:-}" in
  pid) daemon_pid ;;
  status)
    if p="$(daemon_pid)"; then echo "daemon running: pid $p"; python3 "$script" status; exit 0; fi
    echo "daemon NOT running"; exit 1 ;;
  start)
    # the owner always sees what the belt does
    [ "${BELT_STATUSLINE:-1}" = 0 ] || python3 "$here/scripts/statusline.py" --install || true
    if p="$(daemon_pid)"; then echo "already running: pid $p"; exit 0; fi
    cd "$here" || exit 1
    # a user service: comes back after a crash, a hang and a reboot. BELT_SERVICE=0: a plain background process
    if [ "${BELT_SERVICE:-1}" = 1 ] && systemctl --user show-environment >/dev/null 2>&1; then
      mkdir -p "$(dirname "$unit_file")"
      sed "s|@ORCH_DIR@|$here|g" "$here/conveyor.service" > "$unit_file"
      systemctl --user daemon-reload && systemctl --user enable -q "$unit" && systemctl --user restart "$unit"
      [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" = yes ] || echo "note: without 'loginctl enable-linger' it stops when you log out"
      for _ in $(seq 1 20); do
        if p="$(daemon_pid)"; then echo "started: pid $p, service $unit"; exit 0; fi
        sleep 0.5
      done
      echo "service $unit did not start: journalctl --user -u $unit" >&2; exit 1
    fi
    setsid python3 "$script" run >> "$here/tasks/conveyor.daemon.log" 2>&1 < /dev/null &
    for _ in $(seq 1 20); do
      sleep 0.5
      if p="$(daemon_pid)"; then echo "started: pid $p"; exit 0; fi
    done
    echo "daemon did not start (see tasks/conveyor.daemon.log)" >&2; exit 1 ;;
  stop)
    if [ -f "$unit_file" ]; then systemctl --user disable -q --now "$unit" 2>/dev/null; rm -f "$unit_file"; systemctl --user daemon-reload 2>/dev/null; fi
    p="$(daemon_pid)" || { echo "not running"; exit 0; }
    kill "$p" 2>/dev/null
    for _ in $(seq 1 60); do
      sleep 0.5
      held || { echo "stopped: pid $p"; exit 0; }
    done
    echo "pid $p still holds the lock after 30 s" >&2; exit 1 ;;
  *) sed -n '2,8p' "$0"; exit 2 ;;
esac
