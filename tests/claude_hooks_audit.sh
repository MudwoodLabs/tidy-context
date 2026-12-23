#!/usr/bin/env bash
# fhc-audit.py on synthetic transcripts: counts, dedupe through a symlinked project folder, flagging, and the
# vacuous run (no transcripts -> exit 1). Exit status = failures.
set -u
A="${AUDIT:-$(cd "$(dirname "$0")" && pwd)/fhc-audit.py}"
W="$(mktemp -d)"; trap 'rm -rf "$W"' EXIT
fail=0; chk() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1: expected [$2] got [$3]"; fail=$((fail+1)); fi; }
mkdir -p "$W/p/projA" "$W/empty"; ln -s "$W/p/projA" "$W/p/projB"
tu() { jq -nc --arg n "$1" --argjson i "$2" '{type:"assistant",timestamp:"2026-01-01T00:00:00Z",message:{content:[{type:"tool_use",name:$n,input:$i}]}}'; }
{ jq -nc '{type:"user",turnOrigin:"human",timestamp:"2026-01-01T00:00:00Z",message:{content:"go"}}'
  for _ in $(seq 1 31); do tu Read '{"file_path":"/x"}'; done
  tu Bash '{"command":"fhc-update"}'; tu Agent '{"prompt":"x"}'
  tu Bash '{"command":"grep -r pattern ."}'
  jq -nc '{type:"assistant",isSidechain:true,message:{content:[{type:"tool_use",name:"Bash",input:{command:"fhc -p x"}}]}}'
  tu mcp__x__send_message '{"message":"report\nRan on: stock · why: x","visibility":"posted_to_shared_channel"}'
  jq -nc '{type:"assistant",timestamp:"2026-01-02T00:00:00Z",message:{content:[{type:"text",text:"done\n**Ran on:** fhc"}]}}'
  echo 'not json'
} >"$W/p/projA/s1.jsonl"
{ jq -nc '{type:"user",turnOrigin:"human",message:{content:"go"}}'
  for _ in $(seq 1 40); do tu Edit '{}'; done
  tu Bash '{"command":"cd x && ~/tools/tc/fhc --model opus -p \"task\""}'; tu Bash '{"command":"fhc-sub -p y"}'
} >"$W/p/projA/s2.jsonl"
{ jq -nc '{type:"user",turnOrigin:"sdk",message:{content:"go"}}'; for _ in $(seq 1 50); do tu Bash '{"command":"ls"}'; done; } >"$W/p/projA/s3.jsonl"
echo '{"date":"2099-01-01","arm":"fhc","model":"opus","fhc_cost_usd":1.5}' >"$W/log.jsonl"
out="$("$A" --projects "$W/p" --log "$W/log.jsonl" --stdout)"; rc=$?
chk "exit 0 with transcripts" 0 "$rc"
chk "read line: 3 files, 133 lines, 3 symlink duplicates" 1 "$(grep -c '3 files (0 unreadable), 133 lines (1 not JSON).*3 more paths were the same file' <<<"$out")"
chk "s1 row (flagged + all): 33 hands-on, 0 fhc, 1 agent, 2 ran-on" 2 "$(grep -cE '^\| 33 \| human \| projA \|.*\| 33 \| 0 \| 1 \| 2 \| s1' <<<"$out")"
chk "s2 row: score 42-20=22, 2 fhc runs" 1 "$(grep -cE '^\| 22 \| human \| projA \|.*\| 42 \| 2 \| 0 \| 0 \| s2' <<<"$out")"
chk "s3 headless, not flagged" 1 "$(grep -c '^| 50 | headless' <<<"$out")"
flag="$(sed -n '/^## Flagged/,/^## All/p' <<<"$out")"
chk "flagged section has s1 only" "s1.jsonl" "$(grep -oE 's[0-9]\.jsonl' <<<"$flag" | tr '\n' ' ' | xargs)"
# shellcheck disable=SC2016  # a literal $ in the expected text
chk "log summary" 1 "$(grep -c '1 entries (0 not JSON), 1 dated in the window; by arm/model: fhc/opus 1; fhc cost in the window \$1.50' <<<"$out")"
# kinds: a worker with a background-task line is headless; a session another session talks to is not
mkdir -p "$W/k/proj"
kind() { local f="$W/k/proj/$1.jsonl" o; shift; for o in "$@"; do jq -nc --arg o "$o" '{type:"user",turnOrigin:$o,message:{content:"go"}}'; done >"$f"
         for _ in $(seq 1 40); do tu Bash '{"command":"ls"}'; done >>"$f"; }
mkdir -p "$W/lc/proj"
# lcall ID COMMAND OUTPUT [SHAPE]: a Bash call and its result
lcall() { jq -nc --arg i "$1" --arg c "$2" '{type:"assistant",message:{content:[{type:"tool_use",id:$i,name:"Bash",input:{command:$c}}]}}'
          jq -nc --arg i "$1" --arg o "$3" '{type:"user",message:{content:[{type:"tool_result",tool_use_id:$i,content:'"${4:-\$o}"'}]}}'; }
{ lcall a 'fhc-local --check x <t.md' $'LOCAL: fixed · model-a · try 1 · 3 s\n  x'
  lcall b 'cd x && ~/bin/fhc-local --check x' $'Exit code 1\nLOCAL: not fixed · model-a · try 2 · 3 s' '[{type:"text",text:$o}]'
  lcall c 'fhc-local --check x <t.md' 'LOCAL: off (no config file at /x); nothing was done'
  lcall d 'cat notes' 'LOCAL: fixed · model-a · try 1 · 3 s'
  lcall e 'cat /tmp/fhc-local.log' 'LOCAL: fixed · model-a · try 1 · 3 s'; } >"$W/lc/proj/l.jsonl"
out="$("$A" --projects "$W/lc" --log "$W/log.jsonl" --stdout)"
chk "fhc-local runs count when a model worked, not when off" 1 "$(grep -c '^Totals over non-headless sessions (1): hands-on 5, fhc runs 2,' <<<"$out")"
kind w1 sdk task_notification; kind w2 sdk peer; kind w3 peer; kind w4 human sdk task_notification; kind w5 task_notification
out="$("$A" --projects "$W/k" --log "$W/log.jsonl" --stdout)"
chk "kinds by turnOrigin" "headless unknown unknown human unknown" \
  "$(sed -n '/^## All/,$p' <<<"$out" | grep -E 'w[0-9]\.jsonl' | awk -F'|' '{gsub(/ /,""); print $11, $3}' | sort | cut -d' ' -f2 | xargs)"
chk "worker with a task_notification not flagged, the others are" "w2.jsonl w3.jsonl w4.jsonl w5.jsonl" \
  "$(sed -n '/^## Flagged/,/^## All/p' <<<"$out" | grep -oE 'w[0-9]\.jsonl' | sort | xargs)"
"$A" --projects "$W/empty" --log "$W/log.jsonl" --stdout >/dev/null 2>"$W/err"; rc=$?
chk "vacuous run exits 1" 1 "$rc"
chk "vacuous run says so" 1 "$(grep -c 'read 0 transcripts' "$W/err")"
"$A" --projects "$W/p" --log "$W/log.jsonl" --out "$W/r/out.md" >/dev/null; chk "writes --out file" 1 "$([ -s "$W/r/out.md" ] && echo 1)"
echo "---- $fail failed"; exit "$fail"
