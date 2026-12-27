#!/usr/bin/env bash
# Stop hook, three rules, in a guarded repo, checked in this order:
# (1) Posted rule, at EVERY Stop (any hands-on count, with or without a counter state file): if the turn posted
#     to a shared channel (send_message with visibility "posted_to_shared_channel" and no live_status), the LAST
#     such posted message must have a "Ran on:" line, else block.
# (2) Text rule, only when the turn posted nothing: if THIS TURN did >= FHC_NUDGE_STOP_MIN hands-on calls (state
#     field 4 "turn", written by fhc-nudge-counter.sh) and no line of the whole turn says "Ran on:", block.
# (3) Why rule, when neither of the above blocked: if this turn did >= FHC_NUDGE_WHY_MIN hands-on calls (default 8),
#     no launch of fhc was seen, and the LAST "Ran on:" line (of any kind) says stock and gives a "why:" in which none of
#     ACCEPTED (below) is recognised, block. The line is looked for in the assistant text, the messages sent and
#     last_assistant_message, not in other tool inputs. A line without "why:" passes.
#     Launches (fhc_launch in fhc-scope.sh) are looked for in two places, because each misses some. State field 5
#     "launched", written by the counter, covers everything since the last Stop, as the hands-on count does; a user
#     message, an interrupt or a task notification in between does not hide a launch. The Bash commands of the turn in
#     the transcript add launches the counter was not run for (PostToolUse does not run for a command that failed) or did
#     not record (out of scope with no state file yet, a state file from before field 5). A command fhc_launch could not
#     judge counts as a launch in both.
#     Skipped when arm.sh --show says mode stock or gives no valid mode, and when the transcript is missing or the
#     turn starts before the part of it that is read (a launch there would be missed).
# Turn = transcript lines after the last real user message (sidechains skipped). "Ran on:" is looked for in
# last_assistant_message, every assistant text block of the turn, and every tool_use input of the turn
# (e.g. a send_message "message" argument).
# Guarded = fhc_guarded in fhc-scope.sh: a listed repo or guarded-paths prefix, or by default any cwd under $HOME
# that is not under a prefix in exempt-paths. FHC_NUDGE_STOP_MIN defaults to 3. Every Stop for a guarded
# session with state resets "turn" and "launched" to 0, after the block JSON is printed. With no state file, turn counts as 0.
# Transcript parse cost is bounded: only the last 2 MB is read, and when rules 2 and 3 cannot apply (turn < min)
# the jq parse is skipped unless that tail contains the string "posted_to_shared_channel".
# Never blocks when stop_hook_active is true. Fails open.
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
IFS=$'\037' read -r sid cwd active tp < <(jq -r '[(.session_id//""),(.cwd//""),(.stop_hook_active//false|tostring),(.transcript_path//"")]|join("\u001f")' <<<"$input" 2>/dev/null)
sid="${sid//[^A-Za-z0-9_-]/}"
[ -n "$sid" ] || exit 0
[ -n "$cwd" ] || cwd="$PWD"
fhc_guarded "$cwd" || exit 0

# Reasons the why rule accepts, one per line, "name: regex" (jq/Oniguruma, case ignored, any match on the why text).
# "browser" counts only when the turn made a browser tool call. The names are shown in the block message as wording to
# use, so each name must itself be accepted. Every bullet of the skill's "Delegate when" and "Keep in the delegating
# session" sections has a reason in tests/claude_hooks_nudge.sh: add the bullet's words here when one is added there.
IFS= read -r -d '' ACCEPTED <<'EOF'
decision from the user: \b(needs?|requires?) [^.;]{0,20}\bdecision|\b(needs?|requires?|wait(s|ing)? (for|on)) (your|user|(the |a )?user's) (input|answer|reply|go-ahead)\b|\bneeds? (the user|you) to (decide|choose|answer|approve)\b|\binput from (the user|you)\b|\bdecisions? (from|by|for) (the user|you)\b|\b(your|user's) (decision|call|approval)\b
not specified well enough: (\bnot|n't) ((well|fully|clearly) specified|specified (well|fully|clearly))\b|\bunder-?specified\b|\bno ([a-z]+ )?finish line\b
not one prompt: (\bnot|\bcannot|n't|\bno way)\b[^.;]{0,30}\b(one|a single) prompt\b
needs MCP: \bMCP\b
needs a skill: \b(needs?|uses?|used|using|requires?|runs?|ran)\b[^.;]{0,40}(?<!fhc-delegate )\bskills?\b
needs subagents: (?<!\bnot )(?<!n't )(?<!\bno )\b(needs?|uses?|used|using|requires?|runs?|ran|spawn(s|ed|ing)?)\b[^.;]{0,30}(?<!\bno )\bsub-?agents?\b
needs the Read or Edit tools: \b(needs?|requires?)\b[^.;]{0,20}\b(Read|Edit)((/| or | and |, )(the )?(Read|Edit|Write))? tools?\b|\bneeds? (the )?(Read/Edit|Edit/Read)\b
needs more than Bash: \bmore than (just |only )?(Bash|a shell)\b|\bBash( alone)? (is not|isn't) enough\b|\b(not|isn't) Bash[- ]only\b
browser: \bbrowsers?\b
web lookup: \bweb ?(look-?ups?|search|fetch)|\bneeds? (the )?web\b
not checkable by running something: (\bnot |n't |\bun)(checkable|verifiable)\b|\b(can ?not|can't|could not|couldn't) be (checked|verified)\b|\b(can ?not|can't|could not|couldn't|no way to) ([a-z]+ ){0,2}(check|verify|test)\b[^.;]{0,30}\bby running\b|\brunning\b[^.;]{0,30}\b(can ?not|can't|won't|does not|doesn't) (check|verify|prove)\b|\b(can only be (checked|verified)|only (checkable|verifiable)) by (reading|eye|looking)\b
user chose: (?<!\bI )(?<!\bwe )\bchose\b|\b(user|you) (named|picked|wanted|requested|said|asked for|(asked|told) (me |us )?to (use|run (it |this )?on)) stock\b(?=\s*($|[.,;)]|for (this|it)\b|here\b))|\bstock\b[^.;]{0,20}\b(named|picked|chosen|requested) by (the user|you)\b
delegation off or coin flip: \bdelegation (is |was |turned )?off\b|\bcoin[- ]?flip\b
secrets or credentials: \b(secrets?|credentials?)\b
Mythos or security panel: \bmythos\b|\bsecurity[- ](review )?panel
extra review of a high-risk path: \bextra review\b|\b(review(s|ed|ing)?|diff)\b[^.;]{0,40}(?<!\bnothing )(?<!\bnot )(?<!\bno )\bhigh[- ]risk\b|(?<!\bnot )(?<!\bno )\bhigh[- ]risk\b[^.;]{0,40}\b(review(s|ed|ing)?|diff)\b
the final report: \bfinal report\b
PR, merge, deploy, release: \bPRs?\b|\bpull requests?\b|\bmerg(e|es|ed|ing)\b|\bdeploy|\breleas(e|es|ed|ing)\b
push or publish: \bpush(es|ed|ing)?\b|\bpublish(es|ed|ing)?\b
production: \bprod(uction)?\b
staging: \bstaging\b
sandbox: \bsandbox(es|ed)?\b
approval: \bapprov(ed|als?)\b
cross-project read: \bcross-project\b
memory writes: \bmemory writes?\b|\b(writ(e|es|ing|ten)|wrote|sav(e|es|ed|ing)|updat(e|es|ed|ing)) [^.;]{0,20}(?<!from )\bmemor(y|ies)\b(?![- ](leak|usage|use|limit))
delegated part done: \bstep 4\b|\bplant(s|ed|ing)?\b|\bdelegated part\b|(?<!fhc-)\b(delegate|worker|fhc)'s [^.;]{0,30}\b(diff|work|tests?|changes?|result|report)\b|\b(review|check|verif|re-?r[au]n)[^.;]{0,40}\b(delegate|worker)\b(?! skill)
EOF

min="${FHC_NUDGE_STOP_MIN:-3}"; [[ "$min" =~ ^[0-9]+$ ]] || min=3
whymin="${FHC_NUDGE_WHY_MIN:-8}"; [[ "$whymin" =~ ^[0-9]+$ ]] || whymin=8
dir="${FHC_NUDGE_STATE_DIR:-${XDG_RUNTIME_DIR:-/tmp}/fhc-nudge}/$sid"
total=0; since=0; last=0; turn=0; launched=0; hasstate=0
if [ -r "$dir/state" ]; then   # no state file: turn stays 0, nothing is created, only the posted rule can fire
  exec 9>"$dir/lock" 2>/dev/null || exit 0
  if flock -w 2 9 2>/dev/null; then
    read -r total since last turn launched <"$dir/state"
    flock -u 9 2>/dev/null
  else
    exit 0
  fi
  [ -n "$turn" ] || turn=0           # state files from before these fields
  [ -n "$launched" ] || launched=0
  [[ "$total" =~ ^[0-9]+$ && "$since" =~ ^[0-9]+$ && "$last" =~ ^[0-9]+$ && "$turn" =~ ^[0-9]+$ && "$launched" =~ ^[0-9]+$ ]] || exit 0
  hasstate=1
fi

reset_turn() { # re-read under the lock (A may have written meanwhile), keep the other fields, zero turn and launched
  [ "$hasstate" = 1 ] || return 0
  flock -w 2 9 2>/dev/null || return 0
  local t=0 s=0 l=0 u=0
  # shellcheck disable=SC2034  # u: the old turn and launched fields, read and dropped
  read -r t s l u <"$dir/state" 2>/dev/null
  [[ "$t" =~ ^[0-9]+$ && "$s" =~ ^[0-9]+$ && "$l" =~ ^[0-9]+$ ]] && echo "$t $s $l 0 0" >"$dir/state" 2>/dev/null
  return 0
}

why_rule() { # rule 3; prints the block JSON or nothing. Every doubt (mode, launches, jq) ends in no block.
  [ "$whyrule" = 1 ] && [ "$launched" = 0 ] && [ -n "$tj" ] || return 0
  case "$("$here/../../skills/fhc-delegate/arm.sh" --show 2>/dev/null)" in "mode=fhc "*|"mode=random "*) ;; *) return 0;; esac
  local whole=false why c rc
  [ "$(wc -c <"$tp" 2>/dev/null)" -le 2000000 ] 2>/dev/null && whole=true
  jq -e --argjson whole "$whole" '.start or $whole' <<<"$tj" >/dev/null 2>&1 || return 0
  while IFS= read -r -d $'\001' c; do
    fhc_launch "$c"; rc=$?
    [ "$rc" = 1 ] || return 0   # 0 = launched, anything else = could not tell
  done < <(jq -j '.cmds[] + "\u0001"' <<<"$tj" 2>/dev/null)
  why="$(printf '%s\n%s\n' "$(jq -r '.says[]' <<<"$tj" 2>/dev/null)" "$plines" | sed 's/\\n/\n/g' \
    | grep -iE '^[[:space:]]*(\*\*)?Ran on:' | tail -n 1)"
  grep -qiE 'Ran on:(\*\*)?[[:space:]]*(\*\*)?stock' <<<"${why:0:60}" || return 0   # the last line of any kind decides
  jq -n --arg line "$why" --arg accepted "$ACCEPTED" --argjson n "$turn" --argjson browser "$(jq '.browser' <<<"$tj")" '
    ($line | gsub("\u2019"; "\u0027") | capture("why:[*]*\\s*(?<w>.*)"; "i").w) as $w
    | [$accepted | split("\n")[] | select(. != "") | capture("^(?<name>[^:]+): (?<re>.*)$")] as $a
    | if ($a | length) == 0 or any($a[]; .re as $re | (.name != "browser" or $browser) and ($w | test($re; "i"))) then empty
      else {decision:"block",reason:("This turn made \($n) hands-on tool calls, this hook saw no launch of fhc, and it recognised no known reason in the last \"Ran on: stock\" line (\"why: \($w[:160])\"). It only looks for known wording, so the reason may still be a good one. If delegable work is left, hand it to fhc now. If not, repeat the line and say which of the fhc-delegate skill\u0027s checks the work failed, or your own reason in full if none fits; the next stop is not blocked. Known reasons: \([$a[].name] | join("; ")). \"browser\" counts only when the turn made a browser tool call.")} end' 2>/dev/null
  return 0
}

[ "$active" = "true" ] && { reset_turn; exit 0; }
textrule=0; [ "$turn" -ge "$min" ] && textrule=1
whyrule=0; [ "$turn" -ge "$whymin" ] && whyrule=1

# Lines of text that could carry the Ran on: line: payload message + the turn's assistant text + tool inputs.
# posted = input.message of the turn's LAST send_message call with visibility "posted_to_shared_channel" and no
# live_status (null when the turn has none). Live-status updates and "sent_to_shared_agent" notes are exempt.
re='^[[:space:]]*(\*\*)?Ran on:'
plines="$(jq -r '.last_assistant_message // empty | strings' <<<"$input" 2>/dev/null)"
tj=""; tlines=""; hasposted=false; posted=""
if [ -n "$tp" ] && [ -r "$tp" ] \
   && { [ "$textrule" = 1 ] || [ "$whyrule" = 1 ] || tail -c 2000000 "$tp" 2>/dev/null | grep -qF posted_to_shared_channel; }; then
  tj="$(tail -c 2000000 "$tp" 2>/dev/null | jq -cRn '
    [inputs | fromjson? | select(type=="object" and ((.isSidechain // false) | not))] as $l
    | if ($l | length) == 0 then error("no transcript lines") else . end
    | ([$l | to_entries[] | select(.value.type=="user" and ((.value.isMeta // false) | not)
          and (.value.message.content | (type=="string") or (type=="array" and any(.[]; type=="object" and .type=="text"))))
          | .key] | last // -1) as $i
    | [$l[$i+1:][] | select(.type=="assistant") | .message.content] as $c
    | [$c[] | select(type=="array") | .[] | select(type=="object" and .type=="tool_use")] as $u
    | {start: ($i >= 0),
       cmds: [$u[] | select(.name=="Bash") | .input.command? // empty | strings | select(contains("fhc"))],
       browser: any($u[]; (.name // "") | tostring | test("chrome|browser|playwright"; "i")),
       says: [$c[] | if type=="string" then . elif type=="array" then
          .[] | select(type=="object")
          | if .type=="text" then .text
            elif .type=="tool_use" and ((.name // "") | tostring | test("(send|post)_message$")) then (.input.message? // .input.text?)
            else empty end | strings
        else empty end],
       lines: [$c[] | if type=="string" then . elif type=="array" then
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
  IFS=$'\037' read -r -d '' hasposted posted < <(jq -j '[(.posted != null | tostring), (.posted // "")] | join("\u001f")' <<<"$tj" 2>/dev/null)
  tlines="$(jq -r '.lines[]' <<<"$tj" 2>/dev/null)" || { reset_turn; exit 0; }
  case "$hasposted" in true|false) ;; *) reset_turn; exit 0;; esac
fi
if [ "$hasposted" = "true" ]; then
  # Posted-report rule (any hands-on count): the user reads the posted message, so the Ran on: line has to be in the last one.
  grep -qE "$re" <<<"$(printf '%s\n' "$posted" | sed 's/\\n/\n/g')" && { why_rule; reset_turn; exit 0; }
  out="$(jq -n '{decision:"block",reason:("This turn is in a directory where delegable work goes through the fhc-delegate skill, and the last message you posted to the shared channel (send_message, posted_to_shared_channel) has no \"Ran on:\" line. The user reads the posted message, not your session text. Post a short follow-up message (send_message, visibility posted_to_shared_channel, no live_status) carrying the Ran on: line(s), e.g. \"Ran on: fhc (mode ...) · model · $cost · time\" or \"Ran on: stock (not delegable) · model · why: reason\".")}' 2>/dev/null)" || out=""
  [ -n "$out" ] && printf '%s\n' "$out"
  reset_turn
  exit 0
fi
[ "$textrule" = 1 ] || { why_rule; reset_turn; exit 0; }   # text rule only at or above the hands-on threshold
lines="$(printf '%s\n%s\n' "$plines" "$tlines" | sed 's/\\n/\n/g')"
grep -qE "$re" <<<"$lines" && { why_rule; reset_turn; exit 0; }

out="$(jq -n --argjson n "$turn" '{decision:"block",reason:("This turn made \($n) hands-on tool calls in a directory where delegable work goes through the fhc-delegate skill, and nothing in the turn has a \"Ran on:\" line. Add one to your final message, e.g. \"Ran on: fhc (mode ...) · model · $cost · time\" or \"Ran on: stock (not delegable) · model · why: reason\", or a short note on why the work was not delegated.")}' 2>/dev/null)" || out=""
[ -n "$out" ] && printf '%s\n' "$out"
reset_turn
exit 0
