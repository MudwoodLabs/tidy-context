#!/usr/bin/env bash
# PostToolUse nudge (never blocks): in a guarded directory, count hands-on tool calls since the last handoff to
# fhc and add a one-line reminder at the threshold. A handoff is a Bash command that launches fhc (fhc_launch in
# fhc-scope.sh, shared with the Stop hook), or one that calls fhc-local and whose output says that a local model worked
# on the task: when fhc-local is off, busy or refuses, nothing was handed over. (Claude Code runs no PostToolUse hook for
# a command that failed, so an fhc-local run that did not fix the task is not seen here; the fhc run after it is.) Loading the fhc-delegate skill is not one: the count is there to notice
# work that stays in the session, and a session that loads the skill and then does the work itself is that case.
# State file: "total since last turn launched". turn = hands-on calls since the last Stop; launched = what was seen
# since the last Stop: 1 a launch of fhc, 2 a command fhc_launch could not judge, 0 neither (2 restarts nothing, and
# stops the Stop hook's why rule like 1). fhc-nudge-stop.sh sets both to 0. Older files have 3 or 4 fields: the rest is 0.
# A launch from a directory out of scope is recorded too when the session already has a state file; nothing else there is.
# Scope: fhc_guarded in fhc-scope.sh (as the other three hooks). Default threshold 9 (FHC_NUDGE_THRESHOLD, or the
# first number in ~/.config/fhc-delegate/nudge). Fails open.
set +e
# flock: a hook started by a desktop app can have a PATH without the Homebrew directories. They go LAST, so anything
# already on PATH still wins. FHC_HOOK_EXTRA_PATH replaces the appended directories; set but empty appends nothing.
extra="${FHC_HOOK_EXTRA_PATH-/opt/homebrew/bin:/usr/local/bin}"
[ -z "$extra" ] || PATH="${PATH:+$PATH:}$extra"
[ -n "${FHC_RUN_DIR:-}" ] && exit 0
here="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
# shellcheck source=fhc-scope.sh
. "$here/fhc-scope.sh" 2>/dev/null; [ -n "${FHC_SCOPE_LOADED:-}" ] || exit 0   # scope library missing: fail open
input="$(cat)" || exit 0
# The separator is \037: bash 3.2 (macOS) does not split on \001.
IFS=$'\037' read -r sid cwd tool < <(jq -r '[(.session_id//""),(.cwd//""),(.tool_name//"")]|join("\u001f")' <<<"$input" 2>/dev/null)
sid="${sid//[^A-Za-z0-9_-]/}"
[ -n "$sid" ] || exit 0
case "$tool" in Bash|Read|Grep|Glob) ;; *) exit 0;; esac
[ -n "$cwd" ] || cwd="$PWD"
dir="${FHC_NUDGE_STATE_DIR:-${XDG_RUNTIME_DIR:-/tmp}/fhc-nudge}/$sid"
guarded=1; fhc_guarded "$cwd" || guarded=0
[ "$guarded" = 1 ] || { [ "$tool" = "Bash" ] && [ -r "$dir/state" ]; } || exit 0

# Is this call a handoff (reset)?
launch=0
if [ "$tool" = "Bash" ]; then
  fhc_launch "$(jq -r '.tool_input.command // "" | tostring' <<<"$input" 2>/dev/null)"
  case $? in 0) launch=1;; 1) ;; *) launch=2;; esac
  if [ "$launch" = 0 ] && fhc_local_call "$(jq -r '.tool_input.command // "" | tostring' <<<"$input" 2>/dev/null)" \
     && grep -qE "$_FHC_LOCAL_RAN" <<<"$(jq -r '.tool_response // empty | .. | strings' <<<"$input" 2>/dev/null)"; then launch=1; fi
fi
[ "$guarded" = 1 ] || [ "$launch" != 0 ] || exit 0

thr="${FHC_NUDGE_THRESHOLD:-}"
if [ -z "$thr" ]; then
  cfg="${FHC_NUDGE_CONFIG:-$HOME/.config/fhc-delegate/nudge}"
  [ -r "$cfg" ] && thr="$(grep -v '^[[:space:]]*#' "$cfg" | grep -oE -- '-?[0-9]+(\.[0-9]+)?' | head -1)"
fi
[[ "$thr" =~ ^[0-9]+$ ]] && [ "$((10#$thr))" -ge 1 ] && thr=$((10#$thr)) || thr=9

mkdir -p "$dir" 2>/dev/null || exit 0
exec 9>"$dir/lock" 2>/dev/null || exit 0
flock -w 2 9 2>/dev/null || exit 0
total=0; since=0; last=0; turn=0; launched=0
[ -r "$dir/state" ] && read -r total since last turn launched <"$dir/state"
[ -n "$turn" ] || turn=0           # old 3-field state files
[ -n "$launched" ] || launched=0   # old 3- and 4-field ones
[[ "$total" =~ ^[0-9]+$ && "$since" =~ ^[0-9]+$ && "$last" =~ ^[0-9]+$ && "$turn" =~ ^[0-9]+$ && "$launched" =~ ^[0-9]+$ ]] || { total=0; since=0; last=0; turn=0; launched=0; }
[ "$launch" = 1 ] && launched=1
[ "$launch" = 2 ] && [ "$launched" = 0 ] && launched=2
if [ "$launch" = 1 ]; then
  since=0; last=0
elif [ "$guarded" = 1 ]; then
  total=$((total+1)); since=$((since+1)); turn=$((turn+1))
fi
nudge=0
if [ "$launch" != 1 ] && [ "$guarded" = 1 ] && [ "$since" -ge "$thr" ] && [ $((since-last)) -ge "$thr" ]; then nudge=1; last=$since; fi
echo "$total $since $last $turn $launched" >"$dir/state" 2>/dev/null
if [ "$nudge" = 1 ]; then
  printf '{"hookSpecificOutput":{"hookEventName":"PostToolUse","additionalContext":"Reminder (not a block): %s hands-on tool calls this session without handing work to fhc. Route the remaining delegable work through the fhc-delegate skill (run its arm.sh), or say in your report why it is not delegable (Ran on: stock (not delegable) ... why: ...)."}}\n' "$since"
fi
exit 0
