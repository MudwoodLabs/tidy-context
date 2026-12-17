#!/usr/bin/env python3
"""Which models run stock Claude Code instead of fhc's FreeHand setup (FHC_STOCK_MODELS).

FHC_STOCK_MODELS holds model names separated by spaces or commas. Unset means DEFAULT ("sonnet"); set to the empty
string it is off: no model is routed. Why the default: FreeHand's README (github.com/microsoft/FreeHand) reports
one benchmark, Terminal-Bench 4, where Claude Sonnet 5.5 scored 41.6% in Claude Code and 34.9% in FreeHand (Haiku
was not tested there). On an internal benchmark Sonnet passed more often under stock Claude Code, while Haiku showed
no significant difference and costs less under fhc, so Haiku stays on fhc.

An entry matches a model value, case-insensitively, if the two are equal, or if they are equal after one trailing
bracket suffix such as [1m] is taken off the model (sonnet[1m] matches "sonnet"), or if the entry is one of the
aliases haiku/sonnet/opus and the model (without the suffix) is a claude-* id of that family (claude-sonnet-5-5,
claude-3-5-sonnet-20241022). "opusplan" counts as the sonnet family: in a headless -p run Claude Code uses Sonnet
under opusplan outside plan mode. An entry "opusplan" matches only opusplan. A full claude-* id as an entry matches
only that id (with or without a suffix). Nothing else matches.

Used by fhc and by tools/fhc-sub (the "setup" field of sub-usage.jsonl; fhc-sub always passes --model). fhc decides
from the model Claude Code would run (resolve()): the last --model passed to claude; with none, ANTHROPIC_MODEL;
else the "model" key of the settings Claude Code reads, highest precedence first: managed settings, your last
--settings, .claude/settings.local.json and .claude/settings.json in the start directory, then
$CLAUDE_CONFIG_DIR (or ~/.claude)/settings.json, as --setting-sources and --restricted allow
(hooks/fhc_settings.file_settings). Not seen: /model during a session, and an ANTHROPIC_MODEL set in a settings
file's "env" block.

Usage: stock_models.py [--setup-file FILE] FHC_ARG...
  Prints the model if it is routed to stock Claude Code, else nothing. When the model did not come from --model,
  prints one line on stderr saying which model Claude Code would use, from where, and the outcome. With
  --setup-file (it must come first), writes one line to FILE: "stock MODEL" or "freehand MODEL" ("freehand" alone
  when no model is found). Exit 2 on a bad fhc flag.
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


SUFFIX = re.compile(r"\[[^\[\]]*\]$")


def strip_suffix(model):
    """model without one trailing [...] suffix (sonnet[1m] -> sonnet)."""
    return SUFFIX.sub("", model)


def matches(entry, model):
    e, m = entry.lower(), model.lower()
    if not e or not m:
        return False
    if e == m:
        return True
    m = strip_suffix(m)
    if not m:
        return False
    if e == m:
        return True
    fam = "sonnet" if m == "opusplan" else family(m)
    return e in ALIASES and fam == e


def is_stock(model, env=None):
    """True if model (a --model value; None or "" = none given) is listed in FHC_STOCK_MODELS."""
    env = os.environ if env is None else env
    if not model:
        return False
    return any(matches(e, model) for e in entries(env.get("FHC_STOCK_MODELS")))


def default_config_dir(env):
    return env.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def resolve(parsed, env, start_dir, config_dir, managed=None):
    """(model, source) Claude Code would start with: parsed is fhc_args.parse()'s result. source is "--model",
    "ANTHROPIC_MODEL", "--settings" (inline JSON), "--settings FILE" or a settings file's path; (None, None) when no
    model is set anywhere. managed: the managed settings paths (default fhc_settings.MANAGED)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import fhc_settings
    if parsed["model"] is not None:
        return parsed["model"], "--model"
    if env.get("ANTHROPIC_MODEL"):
        return env["ANTHROPIC_MODEL"], "ANTHROPIC_MODEL"
    managed = fhc_settings.MANAGED if managed is None else list(managed)
    files = fhc_settings.file_settings(parsed["inherit"], start_dir, config_dir, managed)
    ordered = [(p, d) for p, d in files if p in managed]
    if parsed["settings"]:
        value = parsed["settings"][-1]                 # Claude Code keeps only the last --settings
        try:
            ordered.append(("--settings" if value.lstrip().startswith("{") else "--settings " + value,
                            fhc_settings.load(value, start_dir)))
        except fhc_settings.SettingsError:
            pass                                       # fhc_settings.py reports it and stops fhc
    ordered += [(p, d) for p, d in files if p not in managed]
    for where, d in ordered:
        m = d.get("model")
        if isinstance(m, str) and m.strip():
            return m.strip(), where
    return None, None


def main(argv):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from fhc_args import ArgError, parse
    setup_file = None
    if argv[:1] == ["--setup-file"] and len(argv) > 1:
        setup_file, argv = argv[1], argv[2:]
    try:
        parsed = parse(argv)
    except ArgError:
        return 2
    model, source = resolve(parsed, os.environ, os.getcwd(), default_config_dir(os.environ))
    stock = is_stock(model)
    if model and source != "--model":
        outcome = "running stock Claude Code" if stock else "keeping the FreeHand setup"
        print(f"fhc: no --model; Claude Code would use {model} (from {source}): {outcome}", file=sys.stderr)
    if setup_file:
        with open(setup_file, "w", encoding="utf-8") as f:
            f.write(("stock " + model if stock else ("freehand " + model if model else "freehand")) + "\n")
    if stock:
        print(model)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
