#!/usr/bin/env bash
# usage: pick_model.sh <role> [task-file]     prints the model for `claude --model <model>`; PICK_EFFORT=1: and the effort
# Roles: executor designer design_reviewer reviewer reviewer_interim reviewer_final.
# Everything model-specific is in models.conf (rows, allowed overrides, swaps, fallbacks, availability);
# this script only applies it:
#   role reviewer + REVIEW_STAGE=final|interim (set by the conveyor) -> reviewer_final|reviewer_interim
#   (unset = interim); a task override "- Model-<role>:" or "- <Role>-model:" (Executor-model,
#   Designer-model, Design-reviewer-model, Reviewer-model) unless the role is no_override;
#   then swap rows, then fallback for unavailable models (models.conf "unavailable", env
#   MODELS_UNAVAILABLE="m ...", or the older env form <M>_AVAILABLE=0).
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
conf="${MODELS_CONF:-$here/models.conf}"
role="${1:?role}"; task="${2:-}"
[ -f "$conf" ] || { echo "no $conf" >&2; exit 1; }
case "$role" in
  reviewer) case "${REVIEW_STAGE:-}" in final) role=reviewer_final ;; *) role=reviewer_interim ;; esac ;;
  executor) [ "${POLISH:-0}" = 1 ] && role=executor_polish   # the polish pass runs on the cheap model
    [ "${EXEC_STRONG:-0}" = 1 ] && grep -qE '^executor_strong[[:space:]]' "$conf" && role=executor_strong ;;   # a round that failed
esac

# the first word of the value, lower case, letters only: "High", "high (why)", "high," -> high
field() { [ -n "$task" ] && grep -m1 -i "^- $1:" "$task" 2>/dev/null | awk '{print tolower($3)}' | sed -E 's/[^a-z0-9.-].*$//' || true; }
rows() { grep -vE '^[[:space:]]*(#|$)' "$conf"; }

risk="$(field Risk)"
model="$(rows | awk -v r="$role" -v k="$risk" '$1 == r && ($2 == "*" || $2 == k) { print $3, $4; exit }')"
read -r model effort <<< "$model"
[ -n "$model" ] || { echo "unknown role: $role (no row in $conf)" >&2; exit 1; }

# task override: Model-<role> or <Role>-model (older names: role without the stage suffix)
if ! rows | awk -v r="$role" '$1 == "no_override" { for (i = 2; i <= NF; i++) if ($i == r) f = 1 } END { exit !f }'; then
  base="${role%_interim}"; base="${base%_final}"
  older="$(echo "${base:0:1}" | tr a-z A-Z)${base:1}"; older="${older//_/-}-model"
  ovr="$(field "Model-$role")"; [ -n "$ovr" ] || ovr="$(field "Model-$base")"; [ -n "$ovr" ] || ovr="$(field "$older")"
  if [ -n "$ovr" ] && rows | awk -v m="$ovr" '$1 == "allowed" { for (i = 2; i <= NF; i++) if ($i == m) f = 1 } END { exit !f }'; then
    model="$ovr"
  fi
fi

model="$(rows | awk -v r="$role" -v m="$model" '$1 == "swap" && $2 == r && $3 == m { m = $4 } END { print m }')"

unavailable() {   # model -> 0 if marked unavailable
  local m="$1" up
  rows | awk -v m="$m" '$1 == "unavailable" { for (i = 2; i <= NF; i++) if ($i == m) f = 1 } END { exit !f }' && return 0
  [[ " ${MODELS_UNAVAILABLE:-} " == *" $m "* ]] && return 0
  up="$(echo "$m" | tr 'a-z.-' 'A-Z__')_AVAILABLE"
  [ "${!up:-1}" = 0 ]
}
for _ in 1 2 3; do   # a fallback may itself be unavailable: follow at most 3 steps
  unavailable "$model" || break
  next="$(rows | awk -v m="$model" '$1 == "fallback" && $2 == m { print $3; exit }')"
  [ -n "$next" ] || break
  model="$next"
done
if [ "${PICK_EFFORT:-0}" = 1 ]; then echo "$model $effort"; else echo "$model"; fi
