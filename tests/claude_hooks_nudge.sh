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
unset FHC_RUN_DIR FHC_NUDGE_STOP_MIN FHC_NUDGE_THRESHOLD FHC_EXEMPT_PATHS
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

# case NAME EXPECT(block-posted|block-text|pass|unguarded)[/nostate] CWD TRANSCRIPT_FILE [ACTIVE] [CALLS] [PAYLOAD_MSG] [PRESTATE]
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
echo "---- $pass passed, $fail failed, $n cases"
[ "$n" -ge 45 ] || { echo "FAIL: only $n cases ran"; exit 99; }
exit "$fail"
