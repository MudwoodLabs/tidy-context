#!/usr/bin/env bash
# fhc-scope.sh: sourced by the fhc-delegate hooks (fhc-nudge-counter.sh, fhc-nudge-stop.sh, fhc-delegate-guard.sh,
# fhc-delegate-reminder.sh). Defines fhc_guarded DIR: status 0 when DIR is in scope ("guarded"), 1 when not.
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
