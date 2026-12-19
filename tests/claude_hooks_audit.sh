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
"$A" --projects "$W/empty" --log "$W/log.jsonl" --stdout >/dev/null 2>"$W/err"; rc=$?
chk "vacuous run exits 1" 1 "$rc"
chk "vacuous run says so" 1 "$(grep -c 'read 0 transcripts' "$W/err")"
"$A" --projects "$W/p" --log "$W/log.jsonl" --out "$W/r/out.md" >/dev/null; chk "writes --out file" 1 "$([ -s "$W/r/out.md" ] && echo 1)"
echo "---- $fail failed"; exit "$fail"
