#!/usr/bin/env python3
"""One spend budget shared by a parent fhc session and its fhc-sub sub-sessions (the "family budget").

The budget comes from the parent's --max-budget-usd X (a claude flag fhc passes through) or FHC_BUDGET_USD=X; with
both, the smaller wins (hooks/fhc_args.py). fhc exports it as FHC_BUDGET_USD, and FHC_BUDGET_DIR as the run
directory whose ledger counts against it (the run's sessions.tsv, session_id and sub-usage.jsonl).

Spent so far = the run's own sessions (every session id in RUN_DIR/sessions.tsv plus the current one in
RUN_DIR/session_id), each priced from its session JSONL with harness_proxy.usage_cost() as hooks/meter.py does,
plus every row fhc-sub recorded in RUN_DIR/sub-usage.jsonl (its cost_usd, else total_cost_usd). A session file
that cannot be found, a model without a price and a row without a cost count as $0 and are reported in "unpriced".

tools/fhc-sub refuses to start a sub-session when nothing is left and otherwise passes `--max-budget-usd LEFT`
(rounded down to 4 decimal places) to it, so a sub-session never gets more than the family has left; the meter
appends "| budget $X, $R left". Claude Code itself enforces --max-budget-usd only in print mode (-p) and only on
the session's own calls; it does not know about sub-sessions. Two fhc-sub calls started at the same moment both see
the same amount left: the budget is checked before each sub-session starts, not reserved.
"""
import glob
import json
import math
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

NUMBER = re.compile(r"^[0-9]+(\.[0-9]+)?$")


class BudgetError(Exception):
    pass


def parse_usd(name, v):
    """A budget value: a non-negative decimal number of dollars."""
    v = (v or "").strip()
    if not NUMBER.match(v):
        raise BudgetError(f"{name} must be a number of US dollars such as 2.50, not {v!r}")
    return float(v)


def env_budget(env=None):
    """FHC_BUDGET_USD as a float, or None when unset or empty."""
    env = os.environ if env is None else env
    v = env.get("FHC_BUDGET_USD")
    if v is None or not v.strip():
        return None
    return parse_usd("FHC_BUDGET_USD", v)


def floor_usd(x):
    """Rounded down to 4 decimal places, so a passed-down amount never exceeds what is left."""
    return math.floor(x * 10000 + 1e-9) / 10000


def fmt_usd(x):
    """A dollar amount for a claude flag: at most 4 decimals, no trailing zeros ("0.5", "1.2345")."""
    s = f"{x:.4f}".rstrip("0").rstrip(".")
    return s or "0"


def session_file(sid):
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    hits = glob.glob(os.path.join(glob.escape(base), "projects", "*", glob.escape(sid) + ".jsonl"))
    return hits[0] if hits else None


def run_sessions(run_dir):
    """The session ids of a run, in order, without repeats: sessions.tsv (one per finished session, 2nd column)
    then session_id (the current one)."""
    sids = []
    try:
        with open(os.path.join(run_dir, "sessions.tsv"), encoding="utf-8") as f:
            for line in f:
                parts = line.rstrip("\n").split("\t")
                if len(parts) > 1 and parts[1] not in ("", "?"):
                    sids.append(parts[1])
    except OSError:
        pass
    try:
        with open(os.path.join(run_dir, "session_id"), encoding="utf-8") as f:
            s = f.read().strip()
            if s:
                sids.append(s)
    except OSError:
        pass
    out = []
    for s in sids:
        if s not in out:
            out.append(s)
    return out


def session_cost(path):
    """(cost of the main conversation's API responses in a session JSONL, unpriced response count)."""
    from harness_proxy import usage_cost
    from meter import responses
    cost, unpriced = 0.0, 0
    for model, u in responses(path)[0]:
        c = usage_cost(model, u)
        if c is None:
            unpriced += 1
        else:
            cost += c
    return cost, unpriced


def family_spent(run_dir):
    """{"sessions": $, "subs": $, "total": $, "unpriced": [what counted as $0]} for a run directory."""
    res = {"sessions": 0.0, "subs": 0.0, "total": 0.0, "unpriced": []}
    for sid in run_sessions(run_dir):
        path = session_file(sid)
        if not path:
            res["unpriced"].append(f"session {sid}: no JSONL found")
            continue
        try:
            c, n = session_cost(path)
        except OSError:
            res["unpriced"].append(f"session {sid}: JSONL unreadable")
            continue
        res["sessions"] += c
        if n:
            res["unpriced"].append(f"session {sid}: {n} responses from a model without a price")
    try:
        with open(os.path.join(run_dir, "sub-usage.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                c = r.get("cost_usd")
                if c is None:
                    c = r.get("total_cost_usd")
                if isinstance(c, (int, float)):
                    res["subs"] += c
                else:
                    res["unpriced"].append(f"sub-session {r.get('session_id')}: no cost recorded")
    except OSError:
        pass
    res["total"] = res["sessions"] + res["subs"]
    return res


def budget_left(env=None):
    """(budget, left) from FHC_BUDGET_USD and FHC_BUDGET_DIR (default FHC_RUN_DIR), or None when no budget is set."""
    env = os.environ if env is None else env
    budget = env_budget(env)
    if budget is None:
        return None
    run_dir = env.get("FHC_BUDGET_DIR") or env.get("FHC_RUN_DIR")
    spent = family_spent(run_dir)["total"] if run_dir else 0.0
    return budget, budget - spent
