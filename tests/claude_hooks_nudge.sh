#!/usr/bin/env bash
# Offline tests for fhc-nudge-counter.sh + fhc-nudge-stop.sh (in $SUT_DIR, default the parent dir).
# HOME is a fake dir under the temp dir, so the default-on scope (everything under $HOME) does not cover the test
# dirs and only the two lists guard them. Each case drives the COUNTER N times (default 5) with Bash calls in a cwd,
# then the STOP hook with a synthetic transcript, and checks block/pass, the reason kind, and that "turn" was reset
# to 0. Exit status = number of failures; a run that executes too few cases fails.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SUT="${SUT_DIR:-$(dirname "$HERE")}"
STOP="$SUT/fhc-nudge-stop.sh"; COUNTER="$SUT/fhc-nudge-counter.sh"
W="$(mktemp -d)"; trap 'rm -rf "$W"' EXIT
unset FHC_RUN_DIR FHC_NUDGE_STOP_MIN FHC_NUDGE_WHY_MIN FHC_NUDGE_THRESHOLD FHC_EXEMPT_PATHS FHC_DELEGATE_MODE
export FHC_NUDGE_THRESHOLD=1000 FHC_NUDGE_CONFIG=/nonexistent
export FHC_GUARDED_REPOS="$W/repos" FHC_GUARDED_PATHS="$W/paths"
# Default-on scope: a fake HOME, so the dirs below ($W, under /tmp) are outside it and only the lists guard them.
export HOME="$W/home" FHC_EXEMPT_PATHS="$W/exempt"; mkdir -p "$HOME"; : >"$FHC_EXEMPT_PATHS"
printf '# comment\nexample-org/listed\n' >"$FHC_GUARDED_REPOS"
mkdir -p "$W/gp/sub/deeper" "$W/gps" "$W/orig" "$W/other" "$W/plain"
printf '# comment line\n  %s/gp/  \n\nrelative/ignored\n' "$W" >"$FHC_GUARDED_PATHS"
ln -s "$W/gp/sub" "$W/link-to-gp"
git -C "$W/orig" init -q && git -C "$W/orig" remote add origin git@github.com:example-org/listed.git   # SSH remote form (check-private: allow)
git -C "$W/other" init -q && git -C "$W/other" remote add origin https://github.com/example-org/unlisted.git
git -C "$W/gp/sub" init -q   # no remote: guarded only by path

pass=0; fail=0; n=0
# ---- transcript builders (one JSON object per line) ----
U()  { jq -nc --arg t "$1" '{type:"user",message:{role:"user",content:$t}}'; }
TR() { jq -nc '{type:"user",message:{role:"user",content:[{type:"tool_result",tool_use_id:"x",content:"ok"}]}}'; }
AT() { jq -nc --arg t "$1" '{type:"assistant",message:{content:[{type:"text",text:$t}]}}'; }
AB() { jq -nc '{type:"assistant",message:{content:[{type:"tool_use",name:"Bash",input:{command:"ls"}}]}}'; }
# SEND visibility message [live_status]
SEND() { jq -nc --arg v "$1" --arg m "$2" --arg l "${3:-}" '{type:"assistant",message:{content:[{type:"tool_use",
  name:"mcp__claude-code-remote__send_message",input:({session_id:"s",visibility:$v,message:$m} + (if $l=="" then {} else {live_status:$l} end))}]}}'; }
P=posted_to_shared_channel; A=sent_to_shared_agent
RAN=$'Done.\nRan on: stock (not delegable) · opus · why: test'

C()  { jq -nc --arg c "$1" '{type:"assistant",message:{content:[{type:"tool_use",name:"Bash",input:{command:$c}}]}}'; }
TOOL() { jq -nc --arg n "$1" '{type:"assistant",message:{content:[{type:"tool_use",name:$n,input:{}}]}}'; }
WHY() { AT $'Done.\nRan on: stock (not delegable) · opus · why: '"$1"; }

# case NAME EXPECT(block-posted|block-text|block-why|pass|unguarded)[/nostate] CWD TRANSCRIPT_FILE [ACTIVE] [CALLS] [PAYLOAD_MSG] [PRESTATE]
# CALLS=0 with no PRESTATE means no counter state file exists; "/nostate" asserts the Stop did not create one.
# PRESTATE = state file content written before the counter runs (e.g. "7 7 0 0": state exists, turn 0).
case_() {
  local name="$1" exp="$2" cwd="$3" tp="$4" active="${5:-false}" calls="${6:-5}" pay="${7:-}" pre="${8:-}" sd out got st i nost=0
  n=$((n+1)); sd="$W/state$n"
  case "$exp" in */nostate) nost=1; exp="${exp%/nostate}";; esac
  [ -n "$pre" ] && { mkdir -p "$sd/sess"; echo "$pre" >"$sd/sess/state"; }
  for ((i=0;i<calls;i++)); do
    jq -nc --arg c "$cwd" '{session_id:"sess",cwd:$c,tool_name:"Bash",tool_input:{command:"ls"}}' \
      | FHC_NUDGE_STATE_DIR="$sd" "$COUNTER" >/dev/null
  done
  out="$(jq -nc --arg c "$cwd" --arg t "$tp" --argjson a "$active" --arg p "$pay" \
      '{session_id:"sess",cwd:$c,transcript_path:$t,stop_hook_active:$a,last_assistant_message:$p}' \
      | FHC_NUDGE_STATE_DIR="$sd" "$STOP")"
  if [ -z "$out" ]; then got=pass
  elif jq -e '.decision=="block" and (.reason|test("last message you posted"))' <<<"$out" >/dev/null; then got=block-posted
  elif jq -e '.decision=="block" and (.reason|test("Name which of the skill.s checks the work failed, or hand the remaining delegable part to fhc"))' <<<"$out" >/dev/null; then got=block-why
  elif jq -e '.decision=="block"' <<<"$out" >/dev/null; then got=block-text
  else got="other:$out"; fi
  st="$(cat "$sd/sess/state" 2>/dev/null || echo none)"
  # after a Stop in a guarded session, turn must be 0; unguarded sessions must have no state
  local stok=1
  if [ "$nost" = 1 ]; then [ "$st" = none ] && [ ! -e "$sd/sess" ] || stok=0; [ "$exp" = unguarded ] && [ "$got" = pass ] && got=unguarded
  else case "$exp" in unguarded) [ "$st" = none ] || stok=0; [ "$got" = pass ] && got=unguarded ;;
                      *) [ "${st##* }" = 0 ] || stok=0 ;; esac; fi
  if [ "$got" = "$exp" ] && [ "$stok" = 1 ]; then pass=$((pass+1)); printf 'PASS %-62s %s\n' "$name" "$got"
  else fail=$((fail+1)); printf 'FAIL %-62s expected=%s got=%s state=[%s]\n' "$name" "$exp" "$got" "$st"; fi
}
t() { local f; f="$(mktemp "$W/t.XXXXXX")"; cat >"$f"; echo "$f"; }   # unique file per transcript (runs in a subshell)

# ---- scope ----
NOM=$(t < <(U "do it"; AB; TR; AT "finished, no marker"))
MRK=$(t < <(U "do it"; AB; TR; AT "$RAN"))
case_ "origin-guarded, no marker -> block"                block-text "$W/orig"     "$NOM"
case_ "origin-guarded, text marker -> pass"               pass       "$W/orig"     "$MRK"
case_ "path-guarded (no remote) subdir, no marker"        block-text "$W/gp/sub"   "$NOM"
case_ "path-guarded, cwd == prefix itself"                block-text "$W/gp"       "$NOM"
case_ "path-guarded via symlinked cwd"                    block-text "$W/link-to-gp" "$NOM"
case_ "path-guarded, text marker -> pass"                 pass       "$W/gp/sub/deeper" "$MRK"
case_ "unlisted origin -> unguarded, no state"            unguarded  "$W/other"    "$NOM"
case_ "sibling dir sharing prefix string (gps) unguarded" unguarded  "$W/gps"      "$NOM"
case_ "plain dir, no remote -> unguarded"                 unguarded  "$W/plain"    "$NOM"
# ---- posted-report rule ----
case_ "posted with marker -> pass"                        pass "$W/orig" "$(t < <(U go; AB; TR; SEND $P "$RAN"))"
case_ "posted bold **Ran on:** -> pass"                   pass "$W/orig" "$(t < <(U go; AB; TR; SEND $P $'Report\n**Ran on:** fhc · opus'))"
case_ "posted without marker -> block-posted"             block-posted "$W/orig" "$(t < <(U go; AB; TR; SEND $P "report only"))"
case_ "text marker but posted lacks it -> block-posted"   block-posted "$W/orig" "$(t < <(U go; AB; TR; SEND $P "report only"; AT "$RAN"))"
case_ "payload marker but posted lacks it -> block-posted" block-posted "$W/orig" "$(t < <(U go; AB; TR; SEND $P "report only"))" false 5 "$RAN"
case_ "posted marker mid-line only -> block-posted"       block-posted "$W/orig" "$(t < <(U go; AB; TR; SEND $P "see Ran on: below"))"
case_ "first posted has marker, last lacks -> block"      block-posted "$W/orig" "$(t < <(U go; SEND $P "$RAN"; AB; TR; SEND $P "addendum"))"
case_ "first posted lacks, last has -> pass"              pass "$W/orig" "$(t < <(U go; SEND $P "report"; AB; TR; SEND $P "$RAN"))"
case_ "posted marker then live_status update w/o -> pass" pass "$W/orig" "$(t < <(U go; AB; TR; SEND $P "$RAN"; SEND $P "checklist" update))"
case_ "checklist-only (live_status), text marker -> pass" pass "$W/orig" "$(t < <(U go; AB; TR; SEND $P "checklist" update; AT "$RAN"))"
case_ "checklist-only, no marker -> old text block"       block-text "$W/orig" "$(t < <(U go; AB; TR; SEND $P "checklist" update))"
case_ "agent-note-only, text marker -> pass"              pass "$W/orig" "$(t < <(U go; AB; TR; SEND $A "note to agent"; AT "$RAN"))"
case_ "agent-note-only, no marker -> old text block"      block-text "$W/orig" "$(t < <(U go; AB; TR; SEND $A "note"))"
case_ "previous turn posted marker, this turn lacks"      block-posted "$W/orig" "$(t < <(U one; SEND $P "$RAN"; U two; AB; TR; SEND $P "no line"))"
case_ "path-guarded + posted without marker"              block-posted "$W/gp/sub" "$(t < <(U go; AB; TR; SEND $P "report only"; AT "$RAN"))"
# ---- kept behaviour ----
case_ "stop_hook_active true -> pass, turn reset"         pass "$W/orig" "$(t < <(U go; AB; TR; SEND $P "report only"))" true
# ---- posted rule is independent of the hands-on threshold and of the state file ----
case_ "4 calls, posted w/o marker -> block-posted"        block-posted "$W/orig" "$(t < <(U go; AB; TR; SEND $P "report only"))" false 4
case_ "1 call, posted w/o marker -> block-posted"         block-posted "$W/orig" "$(t < <(U go; AB; TR; SEND $P "report only"))" false 1
case_ "0 calls (state, turn 0), posted w/o -> block"      block-posted "$W/orig" "$(t < <(U go; SEND $P "report only"))" false 0 "" "7 7 0 0"
case_ "0 calls (state, turn 0), posted with marker -> pass" pass       "$W/orig" "$(t < <(U go; SEND $P "$RAN"))" false 0 "" "7 7 0 0"
case_ "1 call, text marker, posted lacks -> block-posted" block-posted "$W/orig" "$(t < <(U go; AB; TR; SEND $P "report only"; AT "$RAN"))" false 1
case_ "no state file, posted w/o marker -> block"         block-posted/nostate "$W/orig" "$(t < <(U go; SEND $P "report only"))" false 0
case_ "no state file, posted with marker -> pass"         pass/nostate "$W/orig" "$(t < <(U go; SEND $P "$RAN"))" false 0
case_ "no state file, path-guarded, posted w/o -> block"  block-posted/nostate "$W/gp/sub" "$(t < <(U go; SEND $P "report only"))" false 0
case_ "no state file, unguarded cwd, posted w/o -> pass"  unguarded/nostate "$W/other" "$(t < <(U go; SEND $P "report only"))" false 0
case_ "unguarded cwd, 5 calls, posted w/o -> pass"        unguarded "$W/plain" "$(t < <(U go; AB; TR; SEND $P "report only"))"
case_ "no state file, active, posted w/o -> pass"         pass/nostate "$W/orig" "$(t < <(U go; SEND $P "report only"))" true 0
case_ "1 call, active, posted w/o -> pass"                pass "$W/orig" "$(t < <(U go; AB; TR; SEND $P "report only"))" true 1
FHC_RUN_DIR=/x case_ "FHC_RUN_DIR + posted w/o, no state -> exempt" pass/nostate "$W/orig" "$(t < <(U go; SEND $P "report only"))" false 0
# ---- text rule still needs the threshold ----
case_ "2 calls, nothing posted, no marker -> pass"        pass "$W/orig" "$NOM" false 2
case_ "3 calls (default min 3), no marker -> block"      block-text "$W/orig" "$NOM" false 3
case_ "0 calls (state), nothing posted, no marker -> pass" pass "$W/orig" "$NOM" false 0 "" "7 7 0 0"
case_ "no state file, nothing posted, no marker -> pass"  pass/nostate "$W/orig" "$NOM" false 0
case_ "2 calls, checklist-only (live_status) -> pass"     pass "$W/orig" "$(t < <(U go; AB; TR; SEND $P "checklist" update))" false 2
case_ "2 calls, prev turn posted w/o, this turn none -> pass" pass "$W/orig" "$(t < <(U one; SEND $P "no line"; U two; AB; TR; AT "done"))" false 2
case_ "malformed transcript (garbage) -> fail open"       pass "$W/orig" "$(printf 'not json\n{broken\n' | t)"
case_ "empty transcript file -> fail open"                pass "$W/orig" "$(: | t)"
case_ "missing transcript, payload marker -> pass"        pass "$W/orig" "$W/nope.jsonl" false 5 "$RAN"
case_ "missing transcript, no marker -> old text block"   block-text "$W/orig" "$W/nope.jsonl"
FHC_RUN_DIR=/x case_ "FHC_RUN_DIR set -> exempt (no state)" unguarded "$W/orig" "$NOM"
FHC_RUN_DIR=/x case_ "FHC_RUN_DIR set, posted w/o, 1 call -> exempt" unguarded "$W/orig" "$(t < <(U go; AB; TR; SEND $P "report only"))" false 1
# ---- why rule: 8+ calls, no launch, a stock reason that is not one of the checks ----
BAD="only read the logs"
WB=$(t < <(U go; AB; TR; WHY "$BAD"))
case_ "8 calls, reason not on the list -> block-why"      block-why "$W/orig" "$WB" false 8
case_ "7 calls, same reason -> pass"                      pass      "$W/orig" "$WB" false 7
case_ "20 calls, path-guarded -> block-why"               block-why "$W/gp/sub" "$WB" false 20
case_ "8 calls, unguarded -> pass"                        unguarded "$W/plain" "$WB" false 8
case_ "8 calls, stop_hook_active -> pass"                 pass      "$W/orig" "$WB" true 8
FHC_NUDGE_WHY_MIN=4 case_ "FHC_NUDGE_WHY_MIN=4, 4 calls -> block-why" block-why "$W/orig" "$WB" false 4
FHC_NUDGE_WHY_MIN=2 case_ "WHY_MIN below STOP_MIN, 2 calls -> block-why" block-why "$W/orig" "$WB" false 2
FHC_NUDGE_WHY_MIN=9 case_ "FHC_NUDGE_WHY_MIN=9, 8 calls -> pass" pass "$W/orig" "$WB" false 8
FHC_NUDGE_WHY_MIN=x case_ "FHC_NUDGE_WHY_MIN invalid -> default 8" block-why "$W/orig" "$WB" false 8
FHC_RUN_DIR=/x case_ "why rule: FHC_RUN_DIR -> exempt"    unguarded "$W/orig" "$WB" false 8
case_ "8 calls, garbage transcript, bad reason in payload -> pass" pass "$W/orig" "$(printf 'not json\n{broken\n' | t)" false 8 "Ran on: stock · opus · why: $BAD"
case_ "8 calls, missing transcript, bad reason in payload -> pass" pass "$W/orig" "$W/nope.jsonl" false 8 "Ran on: stock · opus · why: $BAD"
case_ "bad reason only in last_assistant_message -> block-why" block-why "$W/orig" "$(t < <(U go; AB; TR))" false 8 "Ran on: stock · opus · why: $BAD"
case_ "bad reason in the posted message -> block-why"     block-why "$W/orig" "$(t < <(U go; AB; TR; SEND $P "Ran on: stock · opus · why: $BAD"))" false 8
case_ "posted without marker still wins -> block-posted"  block-posted "$W/orig" "$(t < <(U go; AB; TR; SEND $P "report only"; WHY "$BAD"))" false 8
case_ "no marker at 8 calls still -> block-text"          block-text "$W/orig" "$NOM" false 8
case_ "only a Ran on: fhc line -> pass"                   pass "$W/orig" "$(t < <(U go; AB; TR; AT "Ran on: fhc (mode fhc) · opus"))" false 8
case_ "stock line without why: -> pass"                   pass "$W/orig" "$(t < <(U go; AB; TR; AT "Ran on: stock (mode fhc) · opus"))" false 8
case_ "last stock line decides: bad then good -> pass"    pass "$W/orig" "$(t < <(U go; WHY "$BAD"; AB; TR; WHY "needs MCP"))" false 8
case_ "last stock line decides: good then bad -> block"   block-why "$W/orig" "$(t < <(U go; WHY "needs MCP"; AB; TR; WHY "$BAD"))" false 8
case_ "good line only inside a Bash command -> block"     block-why "$W/orig" "$(t < <(U go; WHY "$BAD"; C $'cat >brief <<E\nRan on: stock · x · why: needs MCP\nE'; TR))" false 8
case_ "bold marker, bad reason -> block-why"              block-why "$W/orig" "$(t < <(U go; AB; TR; AT "**Ran on:** stock · opus · why: $BAD"))" false 8
# every accepted reason, then near misses that use the same words
for w in "needs a decision from the user" "your call" "needs MCP" "needs a skill" "web lookup" "not checkable by running something" \
         "user chose" "the user chose stock" "delegation off" "coin flip" "handles secret values" "uses credentials" "a Mythos run" \
         "security panel" "PR and merge" "production deploy" "cut the release" "delegated part done" "the skill's step 4 check" \
         "review of the delegate's diff" "re-ran the worker's tests" "plants after the hand-off" \
         "git push only" "pushed the fix to the branch" "publish to the store" "published the package" "prod check" "a production delete" \
         "writes to the staging database" "needs the sandbox host" "the A/B run the user approved" "waits for approval" \
         "needs a cross-project read" "memory writes" "writes memory and a handoff" "saved two memories" "NEEDS mcp" "needs the browser and MCP" "it can’t be checked"; do
  case_ "accepted: $w" pass "$W/orig" "$(t < <(U go; AB; TR; WHY "$w"))" false 8
done
for w in "short" "needs this session's context" "one-line fix" "I chose to do it here" "no fhc-delegate skill loaded" "my decision" \
         "not delegated" "fhc-delegate's arm.sh was not run" "prompt too long" "implants data" "quick review" \
         "a product page fix" "read the memory usage graph" "fixed a memory leak" "wrote it from memory" "read two projects" "stage the files"; do
  case_ "not accepted: $w" block-why "$W/orig" "$(t < <(U go; AB; TR; WHY "$w"))" false 8
done
case_ "browser reason, no browser call -> block-why"      block-why "$W/orig" "$(t < <(U go; AB; TR; WHY "needs the browser"))" false 8
for b in mcp__claude-in-chrome__navigate mcp__playwright__click mcp__x__Browser_open; do
  case_ "browser reason, $b -> pass"                      pass "$W/orig" "$(t < <(U go; AB; TOOL "$b"; TR; WHY "needs the browser"))" false 8
done
case_ "browser call in the previous turn only -> block"   block-why "$W/orig" "$(t < <(U one; TOOL mcp__playwright__click; U two; AB; TR; WHY "needs the browser"))" false 8
case_ "fhc launched this turn, bad reason -> pass"        pass "$W/orig" "$(t < <(U go; C 'cd x && fhc -p "$(cat b)" --model opus'; TR; WHY "$BAD"))" false 8
case_ "fhc launched in the previous turn only -> block"   block-why "$W/orig" "$(t < <(U one; C 'fhc -p x'; U two; AB; TR; WHY "$BAD"))" false 8
# mode, from arm.sh --show: stock never blocks, no valid mode fails open
FHC_DELEGATE_MODE=stock case_ "mode stock (env) -> pass"  pass "$W/orig" "$WB" false 8
FHC_DELEGATE_MODE=random case_ "mode random -> block-why" block-why "$W/orig" "$WB" false 8
FHC_DELEGATE_MODE=bogus case_ "mode invalid -> pass"      pass "$W/orig" "$WB" false 8
mkdir -p "$HOME/.config/fhc-delegate"; echo "stock # note" >"$HOME/.config/fhc-delegate/mode"
case_ "mode stock (file) -> pass"                         pass "$W/orig" "$WB" false 8
rm "$HOME/.config/fhc-delegate/mode"
# only the last 2 MB is read: a turn that starts before it might hide a launch
big() { head -c 2100000 /dev/zero | tr '\0' x | jq -Rc '{type:"user",message:{role:"user",content:[{type:"tool_result",content:.}]}}'; }
case_ "turn starts before the 2 MB tail -> pass"          pass "$W/orig" "$(t < <(U go; C 'fhc -p x'; big; WHY "$BAD"))" false 8
case_ "long transcript, turn starts in the tail -> block" block-why "$W/orig" "$(t < <(U one; big; U go; AB; TR; WHY "$BAD"))" false 8
mkdir -p "$W/bin"; printf '#!/bin/sh\nexit 2\n' >"$W/bin/awk"; chmod +x "$W/bin/awk"
PATH="$W/bin:$PATH" case_ "launch detection cannot run -> pass" pass "$W/orig" "$(t < <(U go; C 'pgrep fhc'; TR; WHY "$BAD"))" false 8

# ---- launch detection, seen by both hooks ----
# launch_case EXPECT(launch|mention) COMMAND: one counter call on state "5 5 0 5" (a launch zeroes "since" only), and a Stop on a
# turn whose transcript holds that command and a bad reason.
launch_case() {
  local sd="$W/l$n" st want; n=$((n+1))
  mkdir -p "$sd/sess"; echo "5 5 0 5" >"$sd/sess/state"
  jq -nc --arg c "$W/orig" --arg k "$2" '{session_id:"sess",cwd:$c,tool_name:"Bash",tool_input:{command:$k}}' | FHC_NUDGE_STATE_DIR="$sd" "$COUNTER" >/dev/null
  st="$(cat "$sd/sess/state")"; [ "$1" = launch ] && want="5 0 0 5" || want="6 6 0 6"
  if [ "$st" = "$want" ]; then pass=$((pass+1)); printf 'PASS counter %s: %q\n' "$1" "$2"
  else fail=$((fail+1)); printf 'FAIL counter %s: %q state=[%s]\n' "$1" "$2" "$st"; fi
  case_ "stop $1: $(tr '\n' ' ' <<<"${2:0:45}")" "$([ "$1" = launch ] && echo pass || echo block-why)" "$W/orig" "$(t < <(U go; C "$2"; TR; WHY "$BAD"))" false 8
}
# shellcheck disable=SC2016,SC2088  # the commands are literal text
for c in 'fhc -p x' 'fhc --model opus --print "a b"' 'fhc "a; b | c" -p' 'fhc-sub --model haiku "task"' 'echo task | fhc-sub' \
         '/opt/tc/fhc -p x' '~/tools/tc/fhc -p x' '"$HOME/bin/fhc" -p x' 'cd X && fhc -p x' 'cd X; fhc -p x' 'env -u VAR fhc -p x' \
         'env -u A -u B C=1 fhc -p x' 'VAR= fhc -p x' 'FHC_STOCK_MODELS= A="b c" timeout 1200 fhc -p x' 'nohup fhc -p x >o 2>&1 &' \
         'setsid nohup fhc -p x' 'timeout -k 10 5m fhc -p x' 'timeout --signal=TERM 60 fhc -p x' '(cd X && fhc -p x)' 'r="$(fhc -p x)"' \
         "bash -c 'cd X && fhc -p x'" 'for i in 1 2; do fhc -p $i; done' 'if true; then fhc -p x; fi' $'fhc --model opus \\\n  -p x' \
         $'cat >b <<\'E\'\ndon\'t stop\nE\nfhc -p "$(cat b)"' $'p="$(cat <<\'E\'\nit\'s (a\nE\n)"; fhc -p "$p"' $'# a note, don\'t\nfhc -p x'; do
  launch_case launch "$c"
done
# shellcheck disable=SC2016
for c in "pgrep -f 'x|fhc|y'" "pgrep -af 'fhc -p'" 'pgrep -f "a;fhc -p b"' 'fhc-audit --days 7' 'fhc --help' 'fhc --help -p' 'fhc-sub --help' 'fhc-update --links' \
         'fhc --wait' 'which fhc' 'which fhc; mkdir -p x' 'fhc --version | grep -p x' 'grep -r "fhc -p" .' 'cat fhc -p' "echo 'run; fhc -p x'" 'ls # fhc -p x' \
         $'cat >b <<\'E\'\nfhc -p x\nE' $'cat >b <<-E\n\tfhc -p x\n\tE\nls' 'git log --grep "$(echo fhc -p)"' 'ls /opt/fhc/ -p' "bash -c 'echo fhc -p'"; do
  launch_case mention "$c"
done
# the skill alone neither resets nor counts
sd="$W/skill"; mkdir -p "$sd/sess"; echo "5 5 0 5" >"$sd/sess/state"; n=$((n+1))
jq -nc --arg c "$W/orig" '{session_id:"sess",cwd:$c,tool_name:"Skill",tool_input:{skill:"fhc-delegate"}}' | FHC_NUDGE_STATE_DIR="$sd" "$COUNTER" >/dev/null
if [ "$(cat "$sd/sess/state")" = "5 5 0 5" ]; then pass=$((pass+1)); echo "PASS counter: loading the skill leaves the state alone"
else fail=$((fail+1)); echo "FAIL counter: loading the skill changed the state to [$(cat "$sd/sess/state")]"; fi
echo "---- $pass passed, $fail failed, $n cases"
[ "$n" -ge 200 ] || { echo "FAIL: only $n cases ran"; exit 99; }
exit "$fail"
