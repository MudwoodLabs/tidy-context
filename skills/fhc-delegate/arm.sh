#!/usr/bin/env bash
# Prints the arm for the next delegable task: "fhc" or "stock", and how it was chosen.
# Mode: $FHC_DELEGATE_MODE, else the first word of ~/.config/fhc-delegate/mode, else "fhc".
#   fhc  always fhc (the default)    stock  never delegate    random  opt-in, for benchmarks: fair coin per task (/dev/urandom)
# Anything else exits 2 rather than guessing.  --show prints the mode and its source; --log prints the log path.
set -u
mode="${FHC_DELEGATE_MODE:-}"
if [ -z "$mode" ] && [ -r "$HOME/.config/fhc-delegate/mode" ]; then read -r mode _ < "$HOME/.config/fhc-delegate/mode"; fi
mode="${mode:-fhc}"
if [ "${1:-}" = "--log" ]; then
  # The delegation log for this machine: $FHC_DELEGATE_LOG, else bench/ in this repo's clone if that folder exists
  # (an older layout kept its log there), else ~/.local/share/fhc-delegate/. Prints the path; creates the folder.
  repo="$(cd "$(dirname "$0")/../.." && pwd -P)"
  if [ -n "${FHC_DELEGATE_LOG:-}" ]; then log="$FHC_DELEGATE_LOG"
  elif [ -d "$repo/bench" ]; then log="$repo/bench/delegations.jsonl"
  else log="$HOME/.local/share/fhc-delegate/delegations.jsonl"; fi
  mkdir -p "$(dirname "$log")" && echo "$log"; exit $?
fi
if [ "${1:-}" = "--show" ]; then
  case "$mode" in random|fhc|stock) ;; *) echo "mode=$mode INVALID" >&2; exit 2 ;; esac
  if [ -n "${FHC_DELEGATE_MODE:-}" ]; then src=env; elif [ -r "$HOME/.config/fhc-delegate/mode" ]; then src=file; else src=default; fi
  echo "mode=$mode (from $src)"; exit 0
fi
case "$mode" in
  fhc|stock) echo "$mode mode=$mode" ;;
  random) if [ $(( $(od -An -N1 -tu1 /dev/urandom | tr -d ' ') % 2 )) -eq 0 ]; then arm=fhc; else arm=stock; fi; echo "$arm mode=random" ;;
  *) echo "fhc-delegate: unknown mode '$mode' (use random, fhc or stock)" >&2; exit 2 ;;
esac
