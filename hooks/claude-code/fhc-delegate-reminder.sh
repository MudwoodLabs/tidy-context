#!/usr/bin/env bash
# SessionStart reminder (non-blocking): in a guarded directory, tell the session the fhc-delegate skill applies
# to delegable work (searches, reviews, measurements), not only test runs. Never denies anything.
# Scope: fhc_guarded in fhc-scope.sh (as fhc-delegate-guard.sh). Fails open.
set -uo pipefail
# jq: Homebrew's directories go LAST on PATH, as in fhc-nudge-counter.sh (FHC_HOOK_EXTRA_PATH replaces them, empty: none).
extra="${FHC_HOOK_EXTRA_PATH-/opt/homebrew/bin:/usr/local/bin}"
[ -z "$extra" ] || PATH="${PATH:+$PATH:}$extra"
input="$(cat)"
[ -n "${FHC_RUN_DIR:-}" ] && exit 0
here="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
# shellcheck source=fhc-scope.sh
. "$here/fhc-scope.sh" 2>/dev/null; [ -n "${FHC_SCOPE_LOADED:-}" ] || exit 0   # scope library missing: fail open
cwd="$(jq -r '.cwd // ""' <<<"$input")"; [ -n "$cwd" ] || cwd="$PWD"
fhc_guarded "$cwd" || exit 0
jq -n '{hookSpecificOutput:{hookEventName:"SessionStart",additionalContext:"Reminder (not a block): in this directory delegable work goes through the fhc-delegate skill, not only test runs. A well-specified Bash-only task (a search, a review, a measurement, a fix plus test) goes to fhc; run the skill'"'"'s arm.sh to see the arm. If a task is not delegable, say so in the Ran on: line."}}'
