#!/usr/bin/env bash
# Stop hook, two rules, in a guarded repo:
# (1) Posted rule, at EVERY Stop (any hands-on count, with or without a counter state file): if the turn posted
#     to a shared channel (send_message with visibility "posted_to_shared_channel" and no live_status), the LAST
#     such posted message must have a "Ran on:" line, else block.
# (2) Text rule, only when the turn posted nothing: if THIS TURN did >= FHC_NUDGE_STOP_MIN hands-on calls (state
#     field 4 "turn", written by fhc-nudge-counter.sh) and no line of the whole turn says "Ran on:", block.
# Turn = transcript lines after the last real user message (sidechains skipped). "Ran on:" is looked for in
# last_assistant_message, every assistant text block of the turn, and every tool_use input of the turn
# (e.g. a send_message "message" argument).
# Guarded = fhc_guarded in fhc-scope.sh: a listed repo or guarded-paths prefix, or by default any cwd under $HOME
# that is not under a prefix in exempt-paths. FHC_NUDGE_STOP_MIN defaults to 3. Every Stop for a guarded
# session with state resets "turn" to 0, after the block JSON is printed. With no state file, turn counts as 0.
# Transcript parse cost is bounded: only the last 2 MB is read, and when the text rule cannot apply (turn < min)
# the jq parse is skipped unless that tail contains the string "posted_to_shared_channel".
# Never blocks when stop_hook_active is true. Fails open.
set +e
[ -n "${FHC_RUN_DIR:-}" ] && exit 0
here="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
# shellcheck source=fhc-scope.sh
. "$here/fhc-scope.sh" 2>/dev/null; [ -n "${FHC_SCOPE_LOADED:-}" ] || exit 0   # scope library missing: fail open
input="$(cat)" || exit 0
IFS=$'\001' read -r sid cwd active tp < <(jq -r '[(.session_id//""),(.cwd//""),(.stop_hook_active//false|tostring),(.transcript_path//"")]|join("\u0001")' <<<"$input" 2>/dev/null)
sid="${sid//[^A-Za-z0-9_-]/}"
[ -n "$sid" ] || exit 0
[ -n "$cwd" ] || cwd="$PWD"
fhc_guarded "$cwd" || exit 0

min="${FHC_NUDGE_STOP_MIN:-3}"; [[ "$min" =~ ^[0-9]+$ ]] || min=3
dir="${FHC_NUDGE_STATE_DIR:-${XDG_RUNTIME_DIR:-/tmp}/fhc-nudge}/$sid"
total=0; since=0; last=0; turn=0; hasstate=0
if [ -r "$dir/state" ]; then   # no state file: turn stays 0, nothing is created, only the posted rule can fire
  exec 9>"$dir/lock" 2>/dev/null || exit 0
  if flock -w 2 9 2>/dev/null; then
    read -r total since last turn <"$dir/state"
    flock -u 9 2>/dev/null
  else
    exit 0
  fi
  [ -n "$turn" ] || turn=0
  [[ "$total" =~ ^[0-9]+$ && "$since" =~ ^[0-9]+$ && "$last" =~ ^[0-9]+$ && "$turn" =~ ^[0-9]+$ ]] || exit 0
  hasstate=1
fi

reset_turn() { # re-read under the lock (A may have written meanwhile), keep the other fields, zero turn
  [ "$hasstate" = 1 ] || return 0
  flock -w 2 9 2>/dev/null || return 0
  local t=0 s=0 l=0 u=0
  # shellcheck disable=SC2034  # u: the old turn field, read and dropped
  read -r t s l u <"$dir/state" 2>/dev/null
  [[ "$t" =~ ^[0-9]+$ && "$s" =~ ^[0-9]+$ && "$l" =~ ^[0-9]+$ ]] && echo "$t $s $l 0" >"$dir/state" 2>/dev/null
  return 0
}

[ "$active" = "true" ] && { reset_turn; exit 0; }
textrule=0; [ "$turn" -ge "$min" ] && textrule=1

# Lines of text that could carry the Ran on: line: payload message + the turn's assistant text + tool inputs.
# posted = input.message of the turn's LAST send_message call with visibility "posted_to_shared_channel" and no
# live_status (null when the turn has none). Live-status updates and "sent_to_shared_agent" notes are exempt.
re='^[[:space:]]*(\*\*)?Ran on:'
plines="$(jq -r '.last_assistant_message // empty | strings' <<<"$input" 2>/dev/null)"
tlines=""; hasposted=false; posted=""
if [ -n "$tp" ] && [ -r "$tp" ] \
   && { [ "$textrule" = 1 ] || tail -c 2000000 "$tp" 2>/dev/null | grep -qF posted_to_shared_channel; }; then
  tj="$(tail -c 2000000 "$tp" 2>/dev/null | jq -cRn '
    [inputs | fromjson? | select(type=="object" and ((.isSidechain // false) | not))] as $l
    | if ($l | length) == 0 then error("no transcript lines") else . end
    | ([$l | to_entries[] | select(.value.type=="user" and ((.value.isMeta // false) | not)
          and (.value.message.content | (type=="string") or (type=="array" and any(.[]; type=="object" and .type=="text"))))
          | .key] | last // -1) as $i
    | [$l[$i+1:][] | select(.type=="assistant") | .message.content] as $c
    | {lines: [$c[] | if type=="string" then . elif type=="array" then
          .[] | select(type=="object")
          | if .type=="text" then (.text // empty | strings)
            elif .type=="tool_use" then ((.input // empty | tostring), (.input // empty | .. | strings))
            else empty end
        else empty end],
       posted: ([$c[] | select(type=="array") | .[]
          | select(type=="object" and .type=="tool_use" and ((.name // "") | tostring | endswith("send_message"))
                   and (.input | type=="object") and .input.visibility == "posted_to_shared_channel"
                   and ((.input.live_status // "") == ""))
          | (.input.message // "" | if type=="string" then . else tostring end)] | last)}' 2>/dev/null)" \
    || { reset_turn; exit 0; }   # transcript unparseable or empty: fail open
  IFS=$'\001' read -r -d '' hasposted posted < <(jq -j '[(.posted != null | tostring), (.posted // "")] | join("\u0001")' <<<"$tj" 2>/dev/null)
  tlines="$(jq -r '.lines[]' <<<"$tj" 2>/dev/null)" || { reset_turn; exit 0; }
  case "$hasposted" in true|false) ;; *) reset_turn; exit 0;; esac
fi
if [ "$hasposted" = "true" ]; then
  # Posted-report rule (any hands-on count): the user reads the posted message, so the Ran on: line has to be in the last one.
  grep -qE "$re" <<<"$(printf '%s\n' "$posted" | sed 's/\\n/\n/g')" && { reset_turn; exit 0; }
  out="$(jq -n '{decision:"block",reason:("This turn is in a directory where delegable work goes through the fhc-delegate skill, and the last message you posted to the shared channel (send_message, posted_to_shared_channel) has no \"Ran on:\" line. The user reads the posted message, not your session text. Post a short follow-up message (send_message, visibility posted_to_shared_channel, no live_status) carrying the Ran on: line(s), e.g. \"Ran on: fhc (mode ...) · model · $cost · time\" or \"Ran on: stock (not delegable) · model · why: reason\".")}' 2>/dev/null)" || out=""
  [ -n "$out" ] && printf '%s\n' "$out"
  reset_turn
  exit 0
fi
[ "$textrule" = 1 ] || { reset_turn; exit 0; }   # text rule only at or above the hands-on threshold
lines="$(printf '%s\n%s\n' "$plines" "$tlines" | sed 's/\\n/\n/g')"
grep -qE "$re" <<<"$lines" && { reset_turn; exit 0; }

out="$(jq -n --argjson n "$turn" '{decision:"block",reason:("This turn made \($n) hands-on tool calls in a directory where delegable work goes through the fhc-delegate skill, and nothing in the turn has a \"Ran on:\" line. Add one to your final message, e.g. \"Ran on: fhc (mode ...) · model · $cost · time\" or \"Ran on: stock (not delegable) · model · why: reason\", or a short note on why the work was not delegated.")}' 2>/dev/null)" || out=""
[ -n "$out" ] && printf '%s\n' "$out"
reset_turn
exit 0
