#!/usr/bin/env bash
# fhc-scope.sh: sourced by the fhc-delegate hooks (fhc-nudge-counter.sh, fhc-nudge-stop.sh, fhc-delegate-guard.sh,
# fhc-delegate-reminder.sh). Defines fhc_guarded DIR: status 0 when DIR is in scope ("guarded"), 1 when not, and
# fhc_launch COMMAND: status 0 when a Bash command hands work to fhc, 1 when not, else "cannot tell" (below; the
# counter and the Stop hook share it).
#
# Guarded, checked in this order:
#   1. DIR's GitHub origin (owner/name) is listed in guarded-repos       (anywhere on disk)
#   2. DIR equals or lies below a prefix listed in guarded-paths         (anywhere on disk)
#   3. DIR equals or lies below $HOME, and NOT below a prefix in exempt-paths   (the default)
# Anything else (outside $HOME and not listed) is not guarded. The lists win over exempt-paths.
# List files (one entry per line, '#' starts a comment, blank lines ignored, a leading ~ means $HOME):
#   FHC_GUARDED_REPOS  default ~/.config/fhc-delegate/guarded-repos
#   FHC_GUARDED_PATHS  default ~/.config/fhc-delegate/guarded-paths
#   FHC_EXEMPT_PATHS   default ~/.config/fhc-delegate/exempt-paths; when that file is missing, the built-in
#                      default ~/.claude ~/.config ~/.cache ~/.local applies. Put ~ itself in it to turn the
#                      default off (only the two lists then guard).
# Both the path as given and its physical path (symlinks resolved) are compared; an exempt match on either wins.
# Relative path entries are ignored. Never exits; safe under set -u.

# shellcheck disable=SC2034  # read by the hook that sources this file
FHC_SCOPE_LOADED=1

_fhc_norm() { # $1 = list entry -> absolute prefix without trailing slash on stdout, or nothing
  local p="$1"
  p="${p%%#*}"                                                         # strip comment
  p="${p#"${p%%[![:space:]]*}"}"; p="${p%"${p##*[![:space:]]}"}"       # trim
  # shellcheck disable=SC2088  # a literal ~ in the list entry is matched on purpose
  case "$p" in "~") p="$HOME";; "~/"*) p="$HOME/${p#\~/}";; esac
  case "$p" in /*) ;; *) return 0;; esac                               # absolute only
  while [ "${p%/}" != "$p" ]; do p="${p%/}"; done                      # "/x/" -> "/x"; "/" -> "" (skipped)
  [ -n "$p" ] && printf '%s\n' "$p"
  return 0
}

_fhc_under() { # $1 = prefix (normalised), rest = candidate paths. 0 if any equals or lies below the prefix.
  local p="$1" x; shift
  for x in "$@"; do
    [ -n "$x" ] && { [ "$x" = "$p" ] || [[ "$x" == "$p"/* ]]; } && return 0
  done
  return 1
}

_fhc_under_list() { # $1 = list file, rest = candidates. 0 if any candidate lies under any entry.
  local f="$1" line p; shift
  [ -r "$f" ] || return 1
  while IFS= read -r line || [ -n "$line" ]; do
    p="$(_fhc_norm "$line")"
    [ -n "$p" ] && _fhc_under "$p" "$@" && return 0
  done <"$f"
  return 1
}

fhc_guarded() { # $1 = directory
  local c="${1:-}" phys slug entries home hphys list plist elist e
  [ -n "$c" ] || return 1
  list="${FHC_GUARDED_REPOS:-$HOME/.config/fhc-delegate/guarded-repos}"
  plist="${FHC_GUARDED_PATHS:-$HOME/.config/fhc-delegate/guarded-paths}"
  elist="${FHC_EXEMPT_PATHS:-$HOME/.config/fhc-delegate/exempt-paths}"
  while [ "${c%/}" != "$c" ] && [ "$c" != / ]; do c="${c%/}"; done
  phys="$(cd -P -- "$c" 2>/dev/null && pwd -P)"
  if [ -r "$list" ]; then
    slug="$(git -C "$c" remote get-url origin 2>/dev/null | sed -nE 's#^.*github\.com[:/]([^/]+/[^/]+)$#\1#p' | sed 's/\.git$//')"
    if [ -n "$slug" ]; then   # list read whole first: no grep -q at the end of a pipe (caller may set pipefail)
      entries="$(sed 's/#.*//; s/^[[:space:]]*//; s/[[:space:]]*$//' "$list" 2>/dev/null)"
      grep -qixF -- "$slug" <<<"$entries" && return 0
    fi
  fi
  _fhc_under_list "$plist" "$c" "$phys" && return 0
  home="$(_fhc_norm "${HOME:-}")"
  [ -n "$home" ] || return 1
  hphys="$(cd -P -- "$home" 2>/dev/null && pwd -P)"
  _fhc_under "$home" "$c" "$phys" || { [ -n "$hphys" ] && _fhc_under "$hphys" "$c" "$phys"; } || return 1
  if [ -r "$elist" ]; then
    _fhc_under_list "$elist" "$c" "$phys" && return 1
  else
    for e in "$home/.claude" "$home/.config" "$home/.cache" "$home/.local"; do
      _fhc_under "$e" "$c" "$phys" && return 1
    done
  fi
  return 0
}

# fhc_launch COMMAND: 0 when the shell command starts `fhc ... -p|--print` or calls fhc-sub at a command position,
# 1 when not, anything else when it cannot tell: awk could not run, or eval, sh -c and shell heredocs are nested more
# than 10 deep. Callers must neither block nor restart a count on "cannot tell".
# A small tokenizer, not a pattern: text inside quotes, comments and heredoc bodies is data (pgrep -f 'x|fhc|y', a brief
# that quotes `fhc -p`), while $(...), `...`, bash -c '...', eval and the body of a heredoc given to a shell that has no
# script argument (bash <<E, env X=1 sh -s <<E) are code. Before fhc it accepts assignments (also VAR=), shell keywords,
# and env, nohup, setsid, timeout and the like with their options; `command -v` and `command -V` only look a name up.
# fhc may carry a path. fhc-local is no launch here: the command does not show whether it was off or busy (_FHC_LOCAL_RAN).
# fhc_local_call COMMAND: the same statuses, for a call of fhc-local at a command position (not with --status or
# --help). What is listed under "Not seen" below holds for it too, and `python3 tools/fhc-local` is not seen either.
# Counted although no model may have worked (accepted, both contrived): an array assignment that names it
# (a=(fhc-local x); cat log), and `fhc-local ... || cat old/result.json`, where an old result counts for an off run.
# Not seen (status 1): a launch
#   - inside a script or a function defined elsewhere, or through an alias or a variable ($F -p x);
#   - behind another program (ssh host 'fhc -p x', xargs fhc -p, python3 -c);
#   - in text a shell reads from a pipe or a here-string (cat <<E | bash, bash <<<'fhc -p x');
#   - in a $(...) or `...` inside the heredoc of a command that is not a shell (cat <<E with an unquoted E runs it);
#   - spelled with escapes ($'\x66hc'; of the $'...' escapes only \n, \t, \\, \' and \" are decoded), or without the
#     letters fhc in a row (f""hc).
# shellcheck disable=SC2034  # read by fhc-nudge-counter.sh
# What fhc-local prints (its summary, or --json) when a local model did work on the task. fhc-audit.py has the same.
_FHC_LOCAL_RAN='^LOCAL: (fixed|not fixed|server lost|worktree changed|in the way) · |^ "outcome": "(fixed|not_fixed|server_lost|worktree_changed|in_the_way)"'
# shellcheck disable=SC2016  # awk code: nothing in it is meant for the shell
_FHC_LAUNCH_AWK='
function base(x) { sub(/^.*\//, "", x); return x }
function run(str,  s0, n0) {
  if (DEPTH > 10) { UNSURE = 1; return }
  DEPTH++; s0 = S; n0 = N; S = str; N = length(S); parse(1, ""); S = s0; N = n0; DEPTH--
}
function ansi(i,  c, e) {   # the text of $SQ...SQ from S[i] into TEXT; returns the index after the closing quote
  for (TEXT = ""; i <= N; i++) {
    c = substr(S, i, 1)
    if (c == SQ) return i + 1
    if (c == "\\") {
      e = substr(S, ++i, 1)
      c = e == "n" ? "\n" : e == "t" ? "\t" : (e == SQ || e == DQ || e == "\\") ? e : c e
    }
    TEXT = TEXT c
  }
  return i
}
function delim(i,  c, t, d) {   # the heredoc delimiter word at S[i], quotes removed, into TEXT; returns the index after it
  for (d = ""; i <= N; ) {
    c = substr(S, i, 1); t = substr(S, i + 1, 1)
    if (c ~ /[ \t\n;|&<>()]/) break
    if (c == "$" && t == SQ) { i = ansi(i + 2); d = d TEXT }
    else if (c == "$" && t == DQ) i++
    else if (c == "\\") { d = d t; i += 2 }
    else if (c == SQ) {
      t = index(substr(S, i + 1), SQ); if (!t) t = N - i + 1
      d = d substr(S, i + 1, t - 1); i += t + 1
    } else if (c == DQ) {
      for (i++; i <= N && (c = substr(S, i, 1)) != DQ; i++) {
        if (c == "\\" && substr(S, i + 1, 1) ~ /["\\$`]/) c = substr(S, ++i, 1)
        d = d c
      }
      i++
    } else { d = d c; i++ }
  }
  TEXT = d
  return i
}
function check(w, k,  i, j, b, o) {   # one simple command, as words; returns 1 when it is a shell that reads its commands from stdin
  for (i = 1; i <= k; ) {
    b = base(w[i])
    if (w[i] ~ /^[A-Za-z_][A-Za-z0-9_]*[+]?=/) i++
    else if (w[i] ~ /^[0-9&]*[<>]/) i += (w[i] ~ /[<>&]$/) ? 2 : 1
    else if (w[i] ~ /^(if|then|elif|else|while|until|do|coproc|!|[{])$/) i++
    else if (b == "poetry" && w[i+1] == "run") i += 2
    else if (b ~ /^(time|command|exec|nohup|setsid|env|nice|ionice|stdbuf|sudo|timeout)$/) {
      for (i++; i <= k && w[i] ~ /^-/; ) {
        if (b == "command" && w[i] ~ /^-[A-Za-z]*[vV]/) return 0
        o = " " b ":" w[i] " "; i += index(TAKES, o) ? 2 : 1
      }
      if (b == "timeout") i++
    } else break
  }
  if (i > k) return 0
  if (b ~ /^(ba|z|da|k)?sh$/) {
    for (j = i + 1; j <= k; j++) {
      if (w[j] ~ /^[0-9&]*[<>]/) { if (w[j] ~ /[<>&]$/) j++; continue }
      if (w[j] !~ /^[-+]/) { if (o == "c") run(w[j]); return 0 }   # the -c string, or a script
      if (w[j] ~ /^-[A-Za-z]*c[A-Za-z]*$/) o = "c"
      if (w[j] ~ /^[-+][A-Za-z]*[oO]$/ || w[j] == "--rcfile" || w[j] == "--init-file") j++
    }
    return o != "c"
  } else if (b == "eval") {
    o = ""; for (j = i + 1; j <= k; j++) o = o " " w[j]
    run(o)
  } else if (WANT == "local") {
    if (b == "fhc-local") {
      for (j = i + 1; j <= k; j++) if (w[j] == "--help" || w[j] == "-h" || w[j] == "--status") return 0
      FOUND = 1
    }
  } else if (b == "fhc" || b == "fhc-sub") {
    for (j = i + 1; j <= k; j++) {
      if (w[j] == "--help" || w[j] == "-h") return 0
      if (b == "fhc" && (w[j] == "-p" || w[j] == "--print")) { FOUND = 1; return 0 }
    }
    if (b == "fhc-sub") FOUND = 1
  }
  return 0
}
# hd[h], tabs[h], code[h]: delimiter of the h-th heredoc waiting for its body, whether it was <<-, whether a shell reads it;
# no = how many of the nh waiting ones already have their command
function parse(i, term,  c, t, r, cur, inw, dq, w, k, hd, tabs, code, nh, no, h, line, body) {   # from S[i] to the closing term; returns the index after it
  split("", w); split("", hd); split("", tabs); split("", code); k = nh = no = inw = dq = 0; cur = ""
  while (i <= N && !FOUND) {
    c = substr(S, i, 1)
    if (c == "\\") {
      if (substr(S, i+1, 1) != "\n") { cur = cur substr(S, i+1, 1); inw = 1 }
      i += 2
    } else if (c == "$" && !dq && substr(S, i+1, 1) == SQ) { i = ansi(i + 2); cur = cur TEXT; inw = 1 }
    else if (c == "$" && !dq && substr(S, i+1, 1) == DQ) i++
    else if (c == DQ) { dq = !dq; inw = 1; i++ }
    else if (c == "$" && substr(S, i+1, 1) == "(") { i = parse(i + 2, ")"); cur = cur "_"; inw = 1 }
    else if (c == "`" && term != "`") { i = parse(i + 1, "`"); cur = cur "_"; inw = 1 }
    else if (dq) {
      t = match(substr(S, i + 1), /["\\$`]/); if (!t) t = N - i + 1
      cur = cur substr(S, i, t); i += t
    } else if (c == SQ) {
      t = index(substr(S, i + 1), SQ); if (!t) t = N - i + 1
      cur = cur substr(S, i + 1, t - 1); inw = 1; i += t + 1
    } else if (c == "#" && !inw) { t = index(substr(S, i), "\n"); i = t ? i + t - 1 : N + 1 }
    else if (c ~ /[<>]/ && inw && cur !~ /^[0-9&]*[<>]*&?$/) { w[++k] = cur; cur = ""; inw = 0 }   # -p<file: two words
    else if (substr(S, i, 3) == "<<<") { cur = cur "<<<"; inw = 1; i += 3 }
    else if (substr(S, i, 2) == "<<") {
      if (cur ~ /^[0-9]+$/) { cur = ""; inw = 0 }   # 0<<E
      match(substr(S, i), /^<<-?[ \t]*/); tabs[++nh] = substr(S, i + 2, 1) == "-"
      i = delim(i + RLENGTH); hd[nh] = TEXT; code[nh] = 0
    } else if (c ~ /[ \t\n;|&()]/ && !(c == "&" && (substr(S, i-1, 1) ~ /[<>]/ || substr(S, i+1, 1) == ">")) || c == term) {
      if (inw) { w[++k] = cur; cur = ""; inw = 0 }
      i++
      if (c == " " || c == "\t") continue
      r = check(w, k); k = 0
      while (no < nh) code[++no] = r
      if (c == term) return i
      if (c == "(") i = parse(i, ")")
      if (c == "\n") {   # heredoc bodies start here: each goes up to its delimiter line, and is skipped unless a shell reads it
        for (h = 1; h <= nh; h++) {
          body = ""
          while (i <= N) {
            t = index(substr(S, i), "\n"); if (!t) t = N - i + 2
            line = substr(S, i, t - 1); if (tabs[h]) sub(/^\t+/, "", line)
            r = length(hd[h])
            if (line == hd[h]) { i += t; break }
            if (term == ")" && substr(line, 1, r + 1) == hd[h] ")") { i += r + length(substr(S, i, t - 1)) - length(line); break }
            if (code[h]) body = body line "\n"
            i += t
          }
          if (code[h]) run(body)
        }
        nh = no = 0
      }
    } else { cur = cur c; inw = 1; i++ }
  }
  if (!FOUND) { if (inw) w[++k] = cur; check(w, k) }
  return i
}
BEGIN {
  SQ = sprintf("%c", 39); DQ = "\""
  TAKES = " env:-u env:--unset env:-C env:--chdir timeout:-k timeout:--kill-after timeout:-s timeout:--signal nice:-n ionice:-c ionice:-n stdbuf:-o stdbuf:-e stdbuf:-i sudo:-u sudo:-g time:-o time:-f exec:-a "
}
{ text = text $0 "\n" }
END { run(text); exit FOUND ? 0 : UNSURE ? 2 : 1 }'

fhc_launch() { # $1 = command line. 0 launch, 1 none, anything else: cannot tell
  case "${1:-}" in *fhc*) ;; *) return 1;; esac
  LC_ALL=C awk "$_FHC_LAUNCH_AWK" <<<"$1" 2>/dev/null
}

fhc_local_call() { # $1 = command line. 0 it calls fhc-local, 1 not, anything else: cannot tell
  case "${1:-}" in *fhc-local*) ;; *) return 1;; esac
  LC_ALL=C awk -v WANT=local "$_FHC_LAUNCH_AWK" <<<"$1" 2>/dev/null
}
