#!/usr/bin/env bash
# usage: self_gate.sh   (in the task clone, after the LAST amend)
# The executor's gate: preflight, the fast tests, then the acceptance commands of the task, on HEAD. Writes tasks/<ID>.selfgate-<sha7>.json; the conveyor
# refuses a report without a green one for that commit. Exit 0 green, 1 red, 3 cannot check.
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"; source "$here/config.env"
clone="$(git rev-parse --show-toplevel 2>/dev/null)" || { echo "run it in the task clone"; exit 3; }
id="$(basename "$clone")"; id="${id#exec-}"
[ "$clone" = "$(cd "$WT_DIR" && pwd -P)/exec-$id" ] && [[ "$id" =~ ^T-[0-9]+$ ]] || { echo "not a task clone: $clone"; exit 3; }
[ -z "$(git status --porcelain)" ] || { echo "clone is dirty: commit (amend) first"; exit 3; }
sha="$(git rev-parse HEAD)"; s7="${sha:0:7}"; out="$ORCH_DIR/tasks/$id.selfgate-$s7.json"; log="$ORCH_DIR/tasks/$id.selfgate-$s7.tests.log"
exec 7>"$clone/.git/belt-run.lock"; flock -w 3600 7 || { echo "another run holds $clone for an hour"; exit 3; }
echo "== preflight $s7"; bash "$here/scripts/preflight.sh" "$id" "$s7"; pre=$?
if [ "$pre" = 0 ]; then echo "== fast tests"; SELF_GATE=1 bash "$here/scripts/run_tests.sh" > "$log" 2>&1 7>&-; t=$?; tail -n 25 "$log"
else t=1; echo "== tests not run: fix the preflight findings first"; fi
a=1; if [ "$pre" = 0 ] && [ "$t" = 0 ]; then echo "== acceptance"; bash "$here/scripts/accept.sh" 7>&-; a=$?; fi
[ "$(git rev-parse HEAD)" = "$sha" ] && [ -z "$(git status --porcelain)" ] || { echo "the clone changed during the gate: run it again"; exit 3; }
python3 -I - "$out" "$id" "$sha" "$pre" "$t" "$a" "$ORCH_DIR/tasks/$id.preflight-$s7.json" <<'PY'
import json, os, sys, time
out, i, sha, pre, t, a, pj = sys.argv[1:]
try:
    pf = json.load(open(pj)).get("findings", [])
except (OSError, ValueError):
    pf = []
g = {"type": "self_gate", "task": i, "commit": sha, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
     "preflight": {"rc": int(pre), "findings": pf}, "tests": {"rc": int(t)},
     "accept": {"rc": int(a)}, "green": pre == t == a == "0"}
json.dump(g, open(out + ".tmp", "w"), indent=1); os.replace(out + ".tmp", out)
PY
[ "$pre$t$a" = 000 ] && { echo "SELF-GATE GREEN on $s7"; exit 0; }
echo "SELF-GATE RED on $s7 (preflight rc $pre, tests rc $t, acceptance rc $a)"; [[ "$pre$t$a" == *3* ]] && exit 3; exit 1
