#!/usr/bin/env python3
"""Which models run stock Claude Code instead of fhc's FreeHand setup (FHC_STOCK_MODELS).

FHC_STOCK_MODELS holds model names separated by spaces or commas. Unset means DEFAULT ("sonnet"); set to the empty
string it is off: no model is routed. Why the default: FreeHand's README (github.com/microsoft/FreeHand) reports
one benchmark, Terminal-Bench 4, where Claude Sonnet 5.5 scored 41.6% in Claude Code and 34.9% in FreeHand (Haiku
was not tested there). On an internal benchmark Sonnet passed more often under stock Claude Code, while Haiku showed
no significant difference and costs less under fhc, so Haiku stays on fhc.

An entry matches a model value, case-insensitively, if the two are equal, or if the entry is one of the aliases
haiku/sonnet/opus and the model is a claude-* id of that family (claude-sonnet-5-5, claude-3-5-sonnet-20241022). A
full claude-* id as an entry matches only that id. Nothing else matches.

Used by fhc (from the --model among the arguments it passes to claude; with no --model nothing is routed) and by
tools/fhc-sub (the "setup" field of sub-usage.jsonl).

Usage: stock_models.py FHC_ARG...   prints the --model value if it is routed to stock Claude Code, else nothing.
"""
import os
import re
import sys

DEFAULT = "sonnet"
ALIASES = ("haiku", "sonnet", "opus")


def entries(value):
    """The FHC_STOCK_MODELS value (None = unset) as a list of lower-case names."""
    if value is None:
        value = DEFAULT
    return [e for e in re.split(r"[\s,]+", value.strip().lower()) if e]


def family(model):
    """haiku/sonnet/opus for a claude-* id that names one of them, else None."""
    m = model.lower()
    if not m.startswith("claude-"):
        return None
    for part in m.split("-")[1:]:
        if part in ALIASES:
            return part
    return None


def matches(entry, model):
    e, m = entry.lower(), model.lower()
    if not e or not m:
        return False
    if e == m:
        return True
    return e in ALIASES and family(m) == e


def is_stock(model, env=None):
    """True if model (a --model value; None or "" = none given) is listed in FHC_STOCK_MODELS."""
    env = os.environ if env is None else env
    if not model:
        return False
    return any(matches(e, model) for e in entries(env.get("FHC_STOCK_MODELS")))


def main(argv):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from fhc_args import ArgError, parse
    try:
        model = parse(argv)["model"]
    except ArgError:
        return 2
    if is_stock(model):
        print(model)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
