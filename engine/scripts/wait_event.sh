#!/usr/bin/env bash
# Block until a new READY / ESCALATE / HOLD line appears in tasks/conveyor.events (bounded: 2 h), print it.
# Usage: scripts/wait_event.sh [task-id-regex]   (default: any task id)
here="$(cd "$(dirname "$0")/.." && pwd)"
ev="$here/tasks/conveyor.events"
pat="${1:-T-[0-9]+}"
start=$(wc -l < "$ev" 2>/dev/null || echo 0)
for _ in $(seq 1 240); do
  now=$(wc -l < "$ev" 2>/dev/null || echo 0)
  if [ "$now" -gt "$start" ]; then
    new=$(tail -n +$((start + 1)) "$ev" | grep -E " ($pat) (READY|ESCALATE|HOLD)" | head -3)
    if [ -n "$new" ]; then echo "$new"; exit 0; fi
    start=$now
  fi
  sleep 30
done
echo "no READY/ESCALATE in 2 h"
exit 1
