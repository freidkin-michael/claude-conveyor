#!/usr/bin/env bash
# usage: router.sh assign <ID> [--live] | review <ID> <commit> [--live] | design|design_review <ID>
#        router.sh docreview <ID> <commit>     the docs-vs-code check (role docs_reviewer, roles/docs_reviewer.md)
#        (design, design_review: env DESIGN_ROUND = 1..DESIGN_ROUNDS, conveyor.py)
# Exit: 0 ok; 2 reply not valid JSON / wrong type, or not English and the one resend did not repair it (none
# possible, failed, timed out, still not English or changed fields); 3 role failed or stopped by a usage limit;
# 124 the role timed out (ROLE_TIMEOUT; the conveyor retries at once with the work kept).

# Sends one message to a fresh role session (plus at most one language resend to the same session), validates
# the JSON reply, logs it. An old result of the round is moved to <result>.prev before the role starts.
# ROUTER_EXTRA_JSON (a JSON object from the conveyor, e.g. {"inputs":[...],"note":"..."}) adds fields to the
# message; it never replaces one this script sets.
set -uo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
source "$here/config.env"
kind="${1:?assign|review}"; id="${2:?task id}"; shift 2
task="$ORCH_DIR/tasks/$id.md"
[ -f "$task" ] || { echo "no task file: $task" >&2; exit 1; }
journal() { printf '%s | %s | %s | %s\n' "$(date '+%Y-%m-%d %H:%M')" "$id" "$1" "$2" >> "$ORCH_DIR/journal.md"; }

round="$(grep -m1 '^- Round:' "$task" | awk '{print $3}')"; round="${round:-0}"
base="$(grep -m1 '^- Base:' "$task" | awk '{print $3}')"
mid="$(date +%s)-$id-$kind"
pf="$(mktemp)"; trap 'rm -f "$pf"' EXIT

case "$kind" in
  assign)
    role=executor; expect=report; round=$((round + 1))
    grep -q '^- Round:' "$task" || { echo "no '- Round:' line in $task" >&2; exit 1; }
    sed -i "s/^- Round:.*/- Round: $round/" "$task"
    printf '{"msg_id":"%s","type":"assign","task":"tasks/%s.md","branch":"exec/%s","round":%s}\n' \
      "$mid" "$id" "$id" "$round" > "$pf"
    extra=() ;;
  review)
    role=reviewer; expect=verdict; commit="${1:?commit}"; shift
    printf '{"msg_id":"%s","type":"review_request","task":"%s","base":"%s","commit":"%s"}\n' \
      "$mid" "$id" "$base" "$commit" > "$pf"
    extra=("$commit") ;;
  docreview)
    role=docs_reviewer; expect=verdict; commit="${1:?commit}"; shift
    printf '{"msg_id":"%s","type":"docs_check_request","task":"%s","base":"%s","commit":"%s"}\n' \
      "$mid" "$id" "$base" "$commit" > "$pf"
    extra=("$commit") ;;
  design)
    role=designer; expect=design; round="${DESIGN_ROUND:-1}"
    printf '{"msg_id":"%s","type":"design_request","task":"tasks/%s.md","round":%s,"previous_design":"tasks/%s.design.md","previous_review":"tasks/%s.design-review-%s.json"}\n' \
      "$mid" "$id" "$round" "$id" "$id" "$((round - 1))" > "$pf"
    extra=() ;;
  design_review)
    role=design_reviewer; expect=verdict; round="${DESIGN_ROUND:-1}"
    printf '{"msg_id":"%s","type":"design_review_request","task":"tasks/%s.md","design":"tasks/%s.design.md","round":%s}\n' \
      "$mid" "$id" "$id" "$round" > "$pf"
    extra=() ;;
  *) echo "bad kind" >&2; exit 1 ;;
esac

if [ -n "${ROUTER_EXTRA_JSON:-}" ]; then
  python3 -I - "$pf" <<'EOF' || { echo "bad ROUTER_EXTRA_JSON" >&2; exit 1; }
import json, os, sys
m = json.load(open(sys.argv[1]))
x = json.loads(os.environ["ROUTER_EXTRA_JSON"])
if not isinstance(x, dict):
    sys.exit(1)
for k, v in x.items():
    m.setdefault(k, v)
open(sys.argv[1], "w").write(json.dumps(m) + "\n")
EOF
fi

kname="${kind//_/-}"
raw="$ORCH_DIR/tasks/$id.$kname-$round.raw.json"
out="$ORCH_DIR/tasks/$id.$kname-$round.json"
journal "sent $kind to $role ($(PICK_EFFORT=1 "$here/scripts/pick_model.sh" "$role" "$task" 2>/dev/null || echo 'model ?'))" "msg_id=$mid"
# every run writes its own temp files and moves them over the result at the end: two runs of the same task/round
# (a retry while the first one still ends) must never write into one file
rawtmp="$raw.$$.tmp"; errtmp="$raw.err.$$.tmp"
trap 'rm -f "$pf" "$rawtmp" "$errtmp"' EXIT
# job_review and job_docreview only test that the result exists: an older one must not pass for this run
[ ! -e "$out" ] || mv -f "$out" "$out.prev"
PROMPT_FILE="$pf" "$ORCH_DIR/scripts/launch_role.sh" "$role" "$id" "${extra[@]}" "$@" > "$rawtmp" 2> "$errtmp"
rc=$?
# the persistent executor session (EXEC_RESUME from the conveyor) is gone or failed: never block, start a fresh
# session whose message points to the task summary (EXEC_SUMMARY)
if [ -n "${EXEC_RESUME:-}" ] && [ "$rc" != 124 ] && { [ "$rc" != 0 ] || ! python3 -I -c 'import json,sys; sys.exit(1 if json.load(open(sys.argv[1])).get("is_error") else 0)' "$rawtmp" 2>/dev/null; }; then
  journal "executor resume failed, fresh session" "rc=$rc session ${EXEC_RESUME:0:8}: $(tail -n 1 "$errtmp" 2>/dev/null | cut -c1-120)"
  python3 -I - "$pf" "${EXEC_SUMMARY:-}" <<'EOF'
import json, sys
m = json.load(open(sys.argv[1]))
if sys.argv[2]:
    m["summary_file"] = sys.argv[2]
open(sys.argv[1], "w").write(json.dumps(m) + "\n")
EOF
  EXEC_RESUME="" PROMPT_FILE="$pf" "$ORCH_DIR/scripts/launch_role.sh" "$role" "$id" "${extra[@]}" "$@" > "$rawtmp" 2> "$errtmp"
  rc=$?
fi
# a run refused by a usage limit or an overloaded API cost no work: wait and run again (ROLE_LIMIT_RETRIES, 2)
# instead of failing the role
# the account's usage limit (429 usage_limit_reached, "resets <time>") lasts hours: no sleep here, the conveyor
# parks the job until the reset (conveyor.py park_limit) and holds the other role jobs
usage_limit() { grep -qE '"api_error": ?"usage_limit_reached"|hit your [a-zA-Z0-9 -]{0,20}limit' "$rawtmp" "$errtmp" 2>/dev/null; }
lim_try=0
while [ "$rc" != 124 ] && [ "$lim_try" -lt "${ROLE_LIMIT_RETRIES:-2}" ] && ! usage_limit &&
      { [ "$rc" != 0 ] || ! python3 -I -c 'import json,sys; sys.exit(1 if json.load(open(sys.argv[1])).get("is_error") else 0)' "$rawtmp" 2>/dev/null; } &&
      cat "$rawtmp" "$errtmp" 2>/dev/null | grep -qiE 'usage limit|rate.limit|limit reached|hit your limit|overloaded|API Error: (429|5[0-9][0-9])'; do
  lim_try=$((lim_try + 1)); wait_s=$((lim_try * ${ROLE_LIMIT_WAIT:-600}))
  journal "$role hit a limit, retry $lim_try in ${wait_s}s" "rc=$rc: $(cat "$rawtmp" "$errtmp" 2>/dev/null | grep -oiE '.{0,60}(usage limit|rate.limit|limit reached|hit your limit|overloaded|API Error: [0-9]+).{0,40}' | head -n 1)"
  sleep "$wait_s"
  PROMPT_FILE="$pf" "$ORCH_DIR/scripts/launch_role.sh" "$role" "$id" "${extra[@]}" "$@" > "$rawtmp" 2> "$errtmp"
  rc=$?
done
mv -f "$rawtmp" "$raw"; mv -f "$errtmp" "$raw.err"
if [ "$rc" = 124 ]; then
  journal "$role timed out" "rc=124 (ROLE_TIMEOUT ${ROLE_TIMEOUT:-1800} s) see $(basename "$raw").err"
  echo "TIMEOUT role=$role rc=124: $raw.err"; exit 124
fi
if [ "$rc" != 0 ] || ! python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); sys.exit(1 if d.get("is_error") else 0)' "$raw" 2>/dev/null; then
  if rawtmp="$raw" errtmp="$raw.err" usage_limit; then   # not a failure of the role
    journal "$role stopped by the usage limit" "rc=$rc: $(grep -oE "hit your [^\"]{0,80}" "$raw" 2>/dev/null | head -n 1)"
    echo "LIMIT role=$role rc=$rc: $raw"; exit 3
  fi
  journal "$role failed" "rc=$rc see $(basename "$raw").err: $(tail -n 1 "$raw.err" 2>/dev/null | tr -d '\r' | cut -c1-160)"
  echo "FAILED role=$role rc=$rc (124=timeout): $raw.err"; exit 3
fi
# the reply: one JSON object, tolerant of a fence and of a tail in tool-call markup (scripts/parse_reply.py)
# the journal gets the LAST line: after a transcript fallback the first one is only the note about it
parse() { why="$(python3 -I "$here/scripts/parse_reply.py" "$@" 2>&1)"; prc=$?; reason="${why##*$'\n'}"; }
parse "$raw" "$out" "$expect"
# not plain English (exit 3): ask the SAME session once more for the same reply (RESEND_SESSION, launch_role.sh)
sid=""
[ "$prc" != 3 ] || sid="$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1])).get("session_id") or "")' "$raw" 2>/dev/null)"
if [[ "$sid" =~ ^[0-9a-f-]{20,}$ ]]; then
  journal "reply not plain English, asked once more" "${reason:0:160}"
  python3 -I - "$pf" "$mid-resend" "$id" "$reason" <<'EOF'
import json, sys
note = ("Your last reply was rejected, " + sys.argv[4] + ". Do no new work, run no command, change no file and "
        "no commit. Send the same JSON object with every string in plain English ASCII. Keep type, verdict, commit, "
        "the flags, self_review, each check's result, and each finding's file, line and severity.")
m = {"msg_id": sys.argv[2], "type": "language_resend", "task": sys.argv[3], "note": note}
open(sys.argv[1], "w").write(json.dumps(m) + "\n")
EOF
  resend="$ORCH_DIR/tasks/$id.$kname-$round.resend.raw.json"
  rawtmp="$resend.$$.tmp"; errtmp="$resend.err.$$.tmp"   # the EXIT trap removes these names too
  RESEND_SESSION="$sid" PROMPT_FILE="$pf" "$ORCH_DIR/scripts/launch_role.sh" "$role" "$id" "${extra[@]}" "$@" > "$rawtmp" 2> "$errtmp"
  rrc=$?
  mv -f "$rawtmp" "$resend"; mv -f "$errtmp" "$resend.err"
  if [ "$rrc" = 0 ] && python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); sys.exit(1 if d.get("is_error") else 0)' "$resend" 2>/dev/null; then
    parse "$resend" "$out" "$expect" --same-as "$out.rejected"
  elif [ "$rrc" != 124 ] && rawtmp="$resend" errtmp="$resend.err" usage_limit; then
    journal "$role stopped by the usage limit" "rc=$rrc in the language resend"
    echo "LIMIT role=$role rc=$rrc: $resend"; exit 3
  else   # exit 2 also for a timeout here: 124 means the role's work timed out
    reason="the resend failed (rc=$rrc), $reason"; why="$reason"
  fi
fi
[ "$prc" = 0 ] || { journal "bad reply" "$out: ${reason:0:160}"; echo "BAD REPLY: $raw ($why)"; exit 2; }
if [ "$kind" = design ]; then
  python3 -I - "$out" "$ORCH_DIR/tasks/$id.design.md" <<'EOF' || { journal "bad design reply" "$out"; echo "BAD DESIGN: $out"; exit 2; }
import json, sys
d = json.load(open(sys.argv[1]))
txt = d.get("design", "")
if d.get("type") != "design" or len(txt.strip()) < 200:
    sys.exit(1)
open(sys.argv[2], "w").write(txt.rstrip() + "\n")
EOF
fi
journal "$role replied" "$(basename "$out")"
echo "OK $out"
