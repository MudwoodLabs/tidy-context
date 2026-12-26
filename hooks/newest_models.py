#!/usr/bin/env python3
"""Run only the newest model of each Claude family: an older model id is swapped for the newest one.

NEWEST maps each family to its newest Claude API model id. Source: Anthropic's models overview
(platform.claude.com/docs/en/about-claude/models/overview), read 2026-12-21. tools/fhc-model-check, when its daily timer
is on, records the ids that Claude Code's model names really ran as in models.json (state_dir()); where that file names
a newer model than NEWEST, it wins, so a release needs no edit here (except for mythos, which it does not call).

newest(model) takes a --model value and returns the id to run instead, or None to keep it. A claude-* id of a known
family that is not that family's newest id is swapped (claude-fable-5-1 -> claude-fable-5-2,
claude-3-5-sonnet-20241022 -> claude-sonnet-5-6), keeping a context suffix such as [1m]. Kept as given:
- aliases (fable, opus, sonnet, haiku, best, opusplan, default, ...): Claude Code resolves them itself, and on the
  Anthropic API opus, sonnet, haiku and fable resolve to the newest model that Claude Code version knows
  (code.claude.com/docs/en/model-config); Opus 5.6 and Sonnet 5.6 need Claude Code 2.1.354
- the newest ids themselves, in any case, and ids with a higher version than the newest one known here
- claude-* ids of no family listed here: Claude Code reports an unknown model on the first request
- provider ids that do not start with claude- (Bedrock's anthropic.claude-... and global.anthropic.claude-...):
  their newest form differs by model and endpoint, so they are not rewritten. Vertex's claude-...@date ids do start
  with claude- and are swapped to the bare newest id, which is the form Vertex uses for current models

Used by hooks/fhc_args.py (the --model values fhc passes to claude) and tools/fhc-sub (its --model). Only an explicit
--model is seen: a model from settings, ANTHROPIC_MODEL or --fallback-model is not swapped.

Usage: newest_models.py MODEL   prints the id that would run.
"""
import json
import os
import re
import sys

NEWEST = {
    "fable": "claude-fable-5-2",
    "mythos": "claude-mythos-5-2",       # verified organizations only
    "opus": "claude-opus-5-6",
    "sonnet": "claude-sonnet-5-6",
    "haiku": "claude-haiku-5-5",
}
_ID = re.compile(r"^(claude-[^\[\]]+)(\[[^\[\]]*\])?$", re.IGNORECASE)


def family(model):
    """The NEWEST family a claude-* id names (claude-fable-5-1 -> fable), else None."""
    m = _ID.match(model or "")
    if not m:
        return None
    for part in re.split(r"[-@.]", m.group(1).lower())[1:]:
        if part in NEWEST:
            return part
    return None


def version(model):
    """The version numbers in an id: claude-opus-5-6 -> (5, 6), claude-3-5-sonnet-20241022 -> (3, 5)."""
    return tuple(int(p) for p in re.split(r"[-@.\[]", model) if re.fullmatch(r"\d{1,3}", p))


def state_dir():
    """Where fhc-model-check keeps its files."""
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "fhc-models")


def known():
    """NEWEST, with each family's id replaced by a newer one from fhc-model-check's models.json, if there is one."""
    out = dict(NEWEST)
    try:
        with open(os.path.join(state_dir(), "models.json"), encoding="utf-8") as f:
            seen = json.load(f)["models"]
        for fam, model in seen.items():
            if fam in out and family(model) == fam and version(model) > version(out[fam]):
                out[fam] = model
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass                                     # no file, or a damaged one: the built-in table
    return out


def newest(model):
    """The id to run instead of model, or None when model is kept (see the module docstring)."""
    m = _ID.match(model or "")
    if not m:
        return None
    fam = family(model)
    if fam is None:
        return None
    best = known()[fam]
    if m.group(1).lower() == best or version(m.group(1)) > version(best):
        return None
    return best + (m.group(2) or "")


def note(prog, old, new):
    """The one-line stderr note for a swap."""
    return (f"{prog}: {old} is not the newest {family(old)} model; running {new} instead "
            "(only the newest model of each family runs; hooks/newest_models.py)")


def main(argv):
    if len(argv) != 1:
        print("usage: newest_models.py MODEL", file=sys.stderr)
        return 2
    print(newest(argv[0]) or argv[0])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
