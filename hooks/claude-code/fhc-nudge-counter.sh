#!/usr/bin/env bash
# PostToolUse nudge (never blocks): in a guarded directory, count hands-on tool calls since the last handoff to
# fhc (fhc / fhc-sub command, or the fhc-delegate skill) and add a one-line reminder at the threshold.
# State file: "total since last turn" (turn = hands-on calls since the last Stop; reset by fhc-nudge-stop.sh).
# Scope: fhc_guarded in fhc-scope.sh (as the other three hooks). Default threshold 9 (FHC_NUDGE_THRESHOLD, or the
# first number in ~/.config/fhc-delegate/nudge). Fails open.
set +e
[ -n "${FHC_RUN_DIR:-}" ] && exit 0
here="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
# shellcheck source=fhc-scope.sh
. "$here/fhc-scope.sh" 2>/dev/null; [ -n "${FHC_SCOPE_LOADED:-}" ] || exit 0   # scope library missing: fail open
input="$(cat)" || exit 0
IFS=$'\001' read -r sid cwd tool key < <(jq -r '[(.session_id//""),(.cwd//""),(.tool_name//""),((.tool_input.command // .tool_input.skill // "")|tostring|gsub("\n";";"))]|join("\u0001")' <<<"$input" 2>/dev/null)
sid="${sid//[^A-Za-z0-9_-]/}"
[ -n "$sid" ] || exit 0
case "$tool" in Bash|Read|Grep|Glob) ;; Skill) case "$key" in fhc-delegate|*:fhc-delegate) ;; *) exit 0;; esac;; *) exit 0;; esac
[ -n "$cwd" ] || cwd="$PWD"
fhc_guarded "$cwd" || exit 0

# Is this call a handoff (reset)?
reset=0
if [ "$tool" = "Skill" ]; then
  case "$key" in fhc-delegate|*:fhc-delegate) reset=1;; esac
elif [ "$tool" = "Bash" ]; then
  lead='(^|[;&|(]|\$\(|((ba|z)?sh)[[:space:]]+-l?c[[:space:]]+["'"'"'])[[:space:]]*'
  prefix='((time|nohup|env|poetry run|timeout( -[a-z]+)* [0-9]+[smh]?|[A-Za-z_][A-Za-z0-9_]*=[^ ;&|]*)[[:space:]]+)*'
  grep -qE "${lead}${prefix}([^ ;&|]*/)?(fhc|fhc-sub)([[:space:]]|\$|[;)&|])" <<<"$key" && reset=1
fi

thr="${FHC_NUDGE_THRESHOLD:-}"
if [ -z "$thr" ]; then
  cfg="${FHC_NUDGE_CONFIG:-$HOME/.config/fhc-delegate/nudge}"
  [ -r "$cfg" ] && thr="$(grep -v '^[[:space:]]*#' "$cfg" | grep -oE -- '-?[0-9]+(\.[0-9]+)?' | head -1)"
fi
[[ "$thr" =~ ^[0-9]+$ ]] && [ "$((10#$thr))" -ge 1 ] && thr=$((10#$thr)) || thr=9

dir="${FHC_NUDGE_STATE_DIR:-${XDG_RUNTIME_DIR:-/tmp}/fhc-nudge}/$sid"
mkdir -p "$dir" 2>/dev/null || exit 0
exec 9>"$dir/lock" 2>/dev/null || exit 0
flock -w 2 9 2>/dev/null || exit 0
total=0; since=0; last=0; turn=0
[ -r "$dir/state" ] && read -r total since last turn <"$dir/state"
[ -n "$turn" ] || turn=0   # old 3-field state files
[[ "$total" =~ ^[0-9]+$ && "$since" =~ ^[0-9]+$ && "$last" =~ ^[0-9]+$ && "$turn" =~ ^[0-9]+$ ]] || { total=0; since=0; last=0; turn=0; }
if [ "$reset" = 1 ]; then
  since=0; last=0
else
  total=$((total+1)); since=$((since+1)); turn=$((turn+1))
fi
nudge=0
if [ "$reset" = 0 ] && [ "$since" -ge "$thr" ] && [ $((since-last)) -ge "$thr" ]; then nudge=1; last=$since; fi
echo "$total $since $last $turn" >"$dir/state" 2>/dev/null
if [ "$nudge" = 1 ]; then
  printf '{"hookSpecificOutput":{"hookEventName":"PostToolUse","additionalContext":"Reminder (not a block): %s hands-on tool calls this session without handing work to fhc. Route the remaining delegable work through the fhc-delegate skill (run its arm.sh), or say in your report why it is not delegable (Ran on: stock (not delegable) ... why: ...)."}}\n' "$since"
fi
exit 0
