#!/usr/bin/env bash
# Offline tests for the default-on scope (fhc-scope.sh) through all four hooks, the Stop threshold (3) and the
# counter's reminder threshold (9). Runs the hooks in the parent dir, or $SUT_DIR, against a fake HOME in a temp
# dir. Exit status = number of failures; a run with fewer cases than expected fails.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SUT="${SUT_DIR:-$(dirname "$HERE")}"
STOP="$SUT/fhc-nudge-stop.sh"; COUNTER="$SUT/fhc-nudge-counter.sh"
GUARD="$SUT/fhc-delegate-guard.sh"; REMIND="$SUT/fhc-delegate-reminder.sh"
W="$(mktemp -d)"; trap 'rm -rf "$W"' EXIT
W="$(cd -P "$W" && pwd -P)"
unset FHC_RUN_DIR FHC_NUDGE_STOP_MIN FHC_NUDGE_THRESHOLD FHC_ARM
export FHC_NUDGE_CONFIG=/nonexistent HOME="$W/home"
export FHC_GUARDED_REPOS="$W/repos" FHC_GUARDED_PATHS="$W/paths" FHC_EXEMPT_PATHS="$W/exempt"
printf 'example-org/listed\n' >"$FHC_GUARDED_REPOS"
printf '%s/out/gp\n' "$W" >"$FHC_GUARDED_PATHS"
# (no /tmp entry: this fake HOME is itself under the temp dir)
printf '# exempt\n%s/.claude\n~/.cache/\n  %s/.local  \nrelative/ignored\n%s/out/gp\n' "$HOME" "$HOME" "$W" >"$FHC_EXEMPT_PATHS"
mkdir -p "$HOME/proj/sub" "$HOME/plain" "$HOME/.claude/x" "$HOME/.claudex" "$HOME/.cache/c" "$HOME/.local/l" \
         "$HOME/.config/cfg" "$W/out/plain" "$W/out/gp/sub" "$HOME/.claude/lrepo"
git -C "$HOME/proj" init -q                                                      # under HOME, no remote
mkdir -p "$W/out/listed"; git -C "$W/out/listed" init -q
git -C "$W/out/listed" remote add origin git@github.com:example-org/listed.git  # listed repo outside HOME   # SSH remote form (check-private: allow)
git -C "$HOME/.claude/lrepo" init -q
git -C "$HOME/.claude/lrepo" remote add origin https://github.com/example-org/listed.git   # listed, in an exempt prefix
ln -s "$HOME/.claude/x" "$HOME/link-to-exempt"; ln -s "$HOME/proj" "$W/out/link-to-proj"

pass=0; fail=0; n=0
ok()  { n=$((n+1)); pass=$((pass+1)); printf 'PASS %-66s %s\n' "$1" "$2"; }
bad() { n=$((n+1)); fail=$((fail+1)); printf 'FAIL %-66s expected=%s got=%s\n' "$1" "$2" "$3"; }
chk() { if [ "$3" = "$2" ]; then ok "$1" "$3"; else bad "$1" "$2" "$3"; fi; }
TP="$W/t.jsonl"; printf '%s\n' '{"type":"user","message":{"role":"user","content":"go"}}' \
  '{"type":"assistant","message":{"content":[{"type":"text","text":"done, no marker"}]}}' >"$TP"

# stop_case NAME EXPECT(block|pass|unguarded) CWD CALLS: CALLS counter calls, then one Stop.
stop_case() {
  local name="$1" exp="$2" cwd="$3" calls="${4:-3}" sd out got i
  sd="$(mktemp -d "$W/st.XXXX")"
  for ((i=0;i<calls;i++)); do
    jq -nc --arg c "$cwd" '{session_id:"sess",cwd:$c,tool_name:"Bash",tool_input:{command:"ls"}}' \
      | FHC_NUDGE_STATE_DIR="$sd" "$COUNTER" >/dev/null
  done
  out="$(jq -nc --arg c "$cwd" --arg t "$TP" '{session_id:"sess",cwd:$c,transcript_path:$t,stop_hook_active:false,last_assistant_message:""}' \
      | FHC_NUDGE_STATE_DIR="$sd" "$STOP")"
  if [ -n "$out" ]; then jq -e '.decision=="block"' <<<"$out" >/dev/null && got=block || got="other:$out"
  elif [ -e "$sd/sess/state" ]; then got=pass
  else got=unguarded; fi
  chk "stop: $name" "$exp" "$got"
}
# guard_case NAME EXPECT(deny|allow) CWD COMMAND
guard_case() {
  local out got
  out="$(jq -nc --arg c "$3" --arg k "$4" '{tool_name:"Bash",cwd:$c,tool_input:{command:$k}}' | "$GUARD")"
  if [ -z "$out" ]; then got=allow
  elif jq -e '.hookSpecificOutput.permissionDecision=="deny"' <<<"$out" >/dev/null; then got=deny
  else got="other:$out"; fi
  chk "guard: $1" "$2" "$got"
}
# remind_case NAME EXPECT(remind|none) CWD
remind_case() {
  local out got
  out="$(jq -nc --arg c "$3" '{session_id:"s",cwd:$c}' | "$REMIND")"
  if [ -z "$out" ]; then got=none
  elif jq -e '.hookSpecificOutput.hookEventName=="SessionStart"' <<<"$out" >/dev/null; then got=remind
  else got="other:$out"; fi
  chk "remind: $1" "$2" "$got"
}

# ---- scope through the Stop hook (3 calls = the new default threshold) ----
stop_case "HOME git repo, no remote -> guarded"                  block     "$HOME/proj"
stop_case "HOME subdir of a repo -> guarded"                     block     "$HOME/proj/sub"
stop_case "HOME plain dir (no git) -> guarded"                   block     "$HOME/plain"
stop_case "HOME itself -> guarded"                               block     "$HOME"
stop_case "HOME with trailing slash cwd -> guarded"              block     "$HOME/proj/"
stop_case "exempt prefix (absolute entry) -> not guarded"        unguarded "$HOME/.claude/x"
stop_case "exempt prefix itself -> not guarded"                  unguarded "$HOME/.claude"
stop_case "exempt prefix (~/ entry, trailing /) -> not guarded"  unguarded "$HOME/.cache/c"
stop_case "exempt prefix (entry with spaces) -> not guarded"     unguarded "$HOME/.local/l"
stop_case "sibling sharing prefix string (.claudex) -> guarded"  block     "$HOME/.claudex"
# shellcheck disable=SC2088  # the ~ is in a case name
stop_case "~/.config not in this exempt list -> guarded"         block     "$HOME/.config/cfg"
stop_case "symlink in HOME to exempt dir -> not guarded"         unguarded "$HOME/link-to-exempt"
stop_case "symlink outside HOME to HOME repo -> guarded"         block     "$W/out/link-to-proj"
stop_case "outside HOME, plain -> not guarded"                   unguarded "$W/out/plain"
stop_case "outside HOME, listed repo -> guarded"                 block     "$W/out/listed"
stop_case "outside HOME, guarded-paths prefix -> guarded"        block     "$W/out/gp/sub"
stop_case "listed repo inside exempt prefix -> guarded (list wins)" block  "$HOME/.claude/lrepo"
printf '%s\n' "$HOME/.claude/x" >"$W/p2"
FHC_GUARDED_PATHS="$W/p2" stop_case "guarded-paths inside exempt prefix -> guarded" block "$HOME/.claude/x"
# ---- threshold ----
stop_case "2 calls, no Ran on -> pass"                           pass      "$HOME/proj" 2
stop_case "3 calls, no Ran on -> block"                          block     "$HOME/proj" 3
FHC_NUDGE_STOP_MIN=5 stop_case "FHC_NUDGE_STOP_MIN=5, 3 calls -> pass" pass "$HOME/proj" 3
FHC_RUN_DIR=/x stop_case "FHC_RUN_DIR in default-guarded dir -> exempt" unguarded "$HOME/proj" 5
# ---- missing / special exempt lists ----
FHC_EXEMPT_PATHS="$W/none" stop_case "no exempt file: built-in ~/.config exempt"  unguarded "$HOME/.config/cfg"
FHC_EXEMPT_PATHS="$W/none" stop_case "no exempt file: ~/proj still guarded"       block     "$HOME/proj"
echo "~" >"$W/ex-home"
FHC_EXEMPT_PATHS="$W/ex-home" stop_case "exempt '~': HOME dir not guarded"        unguarded "$HOME/proj"
FHC_EXEMPT_PATHS="$W/ex-home" stop_case "exempt '~': listed repo still guarded"   block     "$W/out/listed"
FHC_EXEMPT_PATHS="$W/ex-home" FHC_GUARDED_PATHS="$W/p2" stop_case "exempt '~': guarded-paths in HOME still guarded" block "$HOME/.claude/x"
line="$(unset HOME; stop_case "HOME unset: no default scope, no crash" unguarded "$W/out/plain")"; echo "$line"
n=$((n+1)); case "$line" in PASS*) pass=$((pass+1));; *) fail=$((fail+1));; esac
# ---- counter reminder threshold (default 9) ----
sd="$(mktemp -d "$W/c.XXXX")"; first=""
for i in $(seq 1 20); do
  out="$(jq -nc --arg c "$HOME/proj" '{session_id:"cnt",cwd:$c,tool_name:"Bash",tool_input:{command:"ls"}}' \
    | FHC_NUDGE_STATE_DIR="$sd" "$COUNTER")"
  [ -n "$out" ] && [ -z "$first" ] && first=$i
done
chk "counter: first reminder at call 9 (default) in HOME repo" 9 "${first:-none}"
sd="$(mktemp -d "$W/c.XXXX")"; cnt=0
for i in $(seq 1 20); do
  out="$(jq -nc --arg c "$HOME/.claude/x" '{session_id:"cnt",cwd:$c,tool_name:"Bash",tool_input:{command:"ls"}}' \
    | FHC_NUDGE_STATE_DIR="$sd" "$COUNTER")"; [ -n "$out" ] && cnt=$((cnt+1))
done
chk "counter: exempt dir, 20 calls -> no reminder, no state" "0:none" "$cnt:$([ -e "$sd/cnt" ] && echo state || echo none)"
# ---- guard (test runner refusal) ----
guard_case "pytest in default-guarded HOME repo -> deny"          deny  "$HOME/proj" "pytest -q"
guard_case "pytest in HOME plain dir -> deny"                     deny  "$HOME/plain" "python -m x; pytest"
guard_case "pytest under exempt prefix -> allow"                  allow "$HOME/.claude/x" "pytest -q"
guard_case "FHC_ARM=stock pytest in HOME repo -> allow"           allow "$HOME/proj" "FHC_ARM=stock pytest -q"
guard_case "pytest outside HOME -> allow"                         allow "$W/out/plain" "pytest"
guard_case "pytest in listed repo outside HOME -> deny"           deny  "$W/out/listed" "pytest"
guard_case "cd into HOME repo from outside -> deny"               deny  "$W/out/plain" "cd $HOME/proj && pytest"
guard_case "cd into exempt from HOME repo -> allow"               allow "$HOME/proj" "cd $HOME/.claude/x && pytest"
guard_case "quoted cd into HOME repo from outside -> deny"        deny  "$W/out/plain" "cd \"$HOME/proj\" && pytest"
guard_case "quoted cd into exempt from HOME repo -> allow"        allow "$HOME/proj" "cd \"$HOME/.claude/x\" && pytest"
guard_case "relative cd into HOME subdir -> deny"                 deny  "$HOME/proj" "cd sub && npm test"
guard_case "grep pytest (not a runner) -> allow"                  allow "$HOME/proj" "grep -r pytest ."
guard_case "fhc-local --check 'pytest t' -> allow"                  allow "$HOME/proj" "fhc-local --check 'pytest t' < task.md"
guard_case "fhc-local --check 'cd a && pytest t' -> deny"           deny  "$HOME/proj" "fhc-local --check 'cd a && pytest t' < task.md"
guard_case "the same with FHC_ARM=stock -> allow"                   allow "$HOME/proj" "FHC_ARM=stock fhc-local --check 'cd a && pytest t' < task.md"
guard_case "a test run between quotes that only look like a check -> deny" deny "$HOME/proj" "echo \"--check '\"; pytest; echo \"' fhc-local\""
guard_case "a test run after fhc-local -> deny"                     deny  "$HOME/proj" "fhc-local --check 'true' < t; pytest"
guard_case "\$(pytest) inside a double-quoted --check -> deny"       deny  "$HOME/proj" "fhc-local --check \"\$(pytest)\" < t"
guard_case "--check of another program -> deny"                     deny  "$HOME/proj" "foo --check 'x; pytest -q'"
FHC_RUN_DIR=/x guard_case "FHC_RUN_DIR set -> allow"              allow "$HOME/proj" "pytest"
# ---- reminder ----
remind_case "HOME repo -> remind"        remind "$HOME/proj"
remind_case "exempt -> none"             none   "$HOME/.claude/x"
remind_case "outside HOME -> none"       none   "$W/out/plain"
remind_case "listed outside HOME -> remind" remind "$W/out/listed"
FHC_EXEMPT_PATHS="$W/ex-home" remind_case "exempt '~': HOME repo -> none" none "$HOME/proj"
FHC_EXEMPT_PATHS="$W/ex-home" guard_case "exempt '~': pytest in HOME repo -> allow" allow "$HOME/proj" "pytest"
guard_case "pytest in listed repo inside exempt prefix -> deny"  deny  "$HOME/.claude/lrepo" "pytest"
guard_case "npm test under ~/ exempt entry -> allow"              allow "$HOME/.cache/c" "npm test"
stop_case "exempt entry outside HOME, guarded-paths wins -> guarded" block "$W/out/gp"
# ---- library missing: every hook fails open ----
mkdir -p "$W/nolib"; cp "$STOP" "$COUNTER" "$GUARD" "$REMIND" "$W/nolib/"
o1="$(jq -nc --arg c "$HOME/proj" '{tool_name:"Bash",cwd:$c,tool_input:{command:"pytest"}}' | "$W/nolib/fhc-delegate-guard.sh")"; r1=$?
o2="$(jq -nc --arg c "$HOME/proj" --arg t "$TP" '{session_id:"s",cwd:$c,transcript_path:$t}' | "$W/nolib/fhc-nudge-stop.sh")"; r2=$?
o3="$(jq -nc --arg c "$HOME/proj" '{session_id:"s",cwd:$c}' | "$W/nolib/fhc-delegate-reminder.sh")"; r3=$?
o4="$(jq -nc --arg c "$HOME/proj" '{session_id:"s",cwd:$c,tool_name:"Bash",tool_input:{command:"ls"}}' | FHC_NUDGE_STATE_DIR="$W/nolibst" "$W/nolib/fhc-nudge-counter.sh")"; r4=$?
chk "no fhc-scope.sh next to hooks -> all four silent, exit 0" "0000:" "$r1$r2$r3$r4:$o1$o2$o3$o4"
echo "---- $pass passed, $fail failed, $n cases"
[ "$n" -ge 50 ] || { echo "FAIL: only $n cases ran"; exit 99; }
exit "$fail"
