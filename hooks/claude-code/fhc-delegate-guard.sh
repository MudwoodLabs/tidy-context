#!/usr/bin/env bash
# PreToolUse guard: in a guarded directory, a test run goes to fhc (the fhc-delegate skill), not inline.
# Allowed: inside an fhc worker (fhc exports FHC_RUN_DIR), or a command that states it is not delegable
# with an FHC_ARM=stock prefix (e.g. `FHC_ARM=stock npm test`). Denied otherwise, with the steps.
# Scope: fhc_guarded in fhc-scope.sh, applied to the directory the command runs in (a leading `cd DIR &&`,
# else `git -C DIR`, else the session cwd): a listed repo or guarded-paths prefix, or by default any
# directory under $HOME that is not under a prefix in exempt-paths. Fails open.
set -uo pipefail
# jq: Homebrew's directories go LAST on PATH, as in fhc-nudge-counter.sh (FHC_HOOK_EXTRA_PATH replaces them, empty: none).
extra="${FHC_HOOK_EXTRA_PATH-/opt/homebrew/bin:/usr/local/bin}"
[ -z "$extra" ] || PATH="${PATH:+$PATH:}$extra"
input="$(cat)"
[ "$(jq -r '.tool_name // "Bash"' <<<"$input")" = "Bash" ] || exit 0
[ -n "${FHC_RUN_DIR:-}" ] && exit 0
here="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
# shellcheck source=fhc-scope.sh
. "$here/fhc-scope.sh" 2>/dev/null; [ -n "${FHC_SCOPE_LOADED:-}" ] || exit 0   # scope library missing: fail open
cmd="$(jq -r '.tool_input.command // ""' <<<"$input")"
cwd="$(jq -r '.cwd // ""' <<<"$input")"

# A test runner at a command position: start of the command, after ; & | ( $( or bash -c, behind
# env assignments, time/timeout/env/poetry run, and an optional path. `grep pytest` does not match.
lead='(^|[;&|(]|\$\(|-c ["'"'"'])[[:space:]]*'
prefix='((time|env|poetry run|timeout( -[a-z]+)* [0-9]+[smh]?|[A-Za-z_][A-Za-z0-9_]*=[^ ;&|]*)[[:space:]]+)*'
runners='pytest|task[[:space:]]+(ci|test[-a-z]*|coverage[-a-z]*)'
runners+='|(npm|pnpm|yarn)[[:space:]]+(t|test[-:a-z0-9]*|run[[:space:]]+(test|e2e|ci|verify)[-:a-z0-9]*)'
runners+='|(npx[[:space:]]+)?(vitest|jest|playwright[[:space:]]+test|stryker[[:space:]]+run)'
runners+='|node[[:space:]]+(--test|[^ ;&|]*test[^ ;&|]*\.m?js)'
runners+='|php[[:space:]]+[^ ;&|]*(run_tests|test_runner|test_[a-z_]+)\.php|[^ ;&|]*run_(security_)?tests\.sh'
runners+='|swift[[:space:]]+test|xcodebuild([[:space:]][^;&|]*)?[[:space:]]test'
runner="([^ ;&|]*/)?(${runners})([[:space:]]|$|[;)&|])"
# (A quoted `cd a && pytest` matches too. For `fhc-local --check 'cd a && pytest'`, start with FHC_ARM=stock.)
grep -qE "${lead}${prefix}${runner}" <<<"$cmd" || exit 0
grep -qE '(^|[^A-Za-z0-9_])FHC_ARM=stock([^A-Za-z0-9_]|$)' <<<"$cmd" && exit 0

# Quoted and unquoted are two expressions, without a backreference: in macOS sed -E patterns \1 is a literal 1.
dir="$(sed -nE -e 's/^[[:space:]]*cd[[:space:]]+"([^";&|]+)"[[:space:]]*(&&|;).*/\1/p' -e t \
  -e 's/^[[:space:]]*cd[[:space:]]+([^";&|]+)(&&|;).*/\1/p' <<<"$cmd" | sed 's/[[:space:]]*$//')"
[ -z "$dir" ] && dir="$(grep -oE 'git -C [^ ]+' <<<"$cmd" | head -1 | cut -d' ' -f3)"
[ -z "$dir" ] && dir="$cwd"
dir="${dir/#\~/$HOME}"; [ -z "$dir" ] && dir="."
case "$dir" in /*) ;; *) [ -n "$cwd" ] && dir="$cwd/$dir";; esac   # relative cd: from the session cwd
fhc_guarded "$dir" || exit 0
jq -n --arg r "Test runs in this directory go to fhc. Load the fhc-delegate skill and hand this run to an fhc worker as it describes. Only if the task cannot be delegated (needs a decision from the user, a skill, MCP or the browser), re-run this command prefixed with FHC_ARM=stock and end your report with 'Ran on: stock (not delegable) · <model> · why: <reason>'." \
  '{hookSpecificOutput:{hookEventName:"PreToolUse",permissionDecision:"deny",permissionDecisionReason:$r}}'
exit 0
