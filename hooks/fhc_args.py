#!/usr/bin/env python3
"""Split fhc's command line into fhc's own flags and the arguments passed to claude.

fhc's flags: --transcript, --delegate, --see, --done CMD (or --done=CMD), --done-tries N (or --done-tries=N), --deadline
HH:MM (or --deadline=HH:MM), --max-minutes N (or --max-minutes=N). They are removed; every other argument goes to
claude unchanged and in order. To tell a flag's value from the prompt, claude's flags are walked the way its parser
(commander) reads them: a flag listed in VALUE takes the next argument, one in VARIADIC takes every following
argument up to the next one that starts with "-", one in OPTIONAL takes the next argument unless it starts with "-".
Tables from the argument parsers of Claude Code 2.1.170, 2.1.241 and 2.1.354, hidden options included
(`claude --help` leaves many out, --max-turns for one); an unknown flag is taken to have no value. Nothing after "--"
is read as a flag.

Besides the pass-through list it gives the "base" arguments for a follow-up headless run of the same setup (a
--done resume or a handoff): the pass-through list without prompt words and without the flags that pick a
session (-c, -r, --session-id, --fork-session, --from-pr, --teleport) or need --resume (--resume-session-at,
--resume-drops-turn, --rewind-files); the launcher adds --resume ID or
--session-id NEW and sends the message on stdin.

It also gives the "inherit" arguments for --delegate: the permission-related flags among the pass-through list,
with their values, verbatim and in order (INHERIT). fhc adds one --settings (the user's last --settings) and writes
the list to the run's delegate file; tools/fhc-sub passes exactly these to a sub-session, so a sub-session gets the
parent's permission flags and nothing wider.

Every --settings (`--settings X` or `--settings=X`, a file path or inline JSON) is taken out of the pass-through,
base and inherit lists and returned in order in "settings": Claude Code keeps only the last --settings, so fhc merges
them with its own into the one --settings it passes (hooks/fhc_settings.py).

Only the newest model of each family runs (hooks/newest_models.py): a --model value that is an older claude-* id
of a known family is replaced by the newest id in the pass-through and base lists, and main() prints a one-line note
for it on stderr. parse() lists the swaps in "swapped" as (old, new) pairs.

parse() also returns "model": the value of the last --model passed to claude, after any swap (None = none), which
hooks/stock_models.py reads; it is not in the output below.

--deadline HH:MM is a local time today, or tomorrow if it has already passed; --max-minutes N counts from now.
Giving both is an error. parse() returns the deadline as an epoch time in "deadline" (None = none): the earlier of
the flag's and FHC_DEADLINE's (a parent fhc session exports FHC_DEADLINE, so a sub-session started inside it keeps
the parent's deadline unless its own is earlier); "deadline_flag" is True when a flag gave one. Nothing enforces the
deadline: the [harness] meter shows the time left (harness_proxy.deadline_text).

parse() returns the family budget in "budget" (None = none; hooks/budget.py): the smaller of the last
--max-budget-usd passed to claude and FHC_BUDGET_USD (a parent fhc session exports it, so a sub-session never gets
more than its parent's family has left). The flag itself still goes to claude unchanged; a value that is not a
plain non-negative number is an error (exit 2).

--see (or FHC_SEE=1) gives the model the Read tool limited to images (hooks/read_images_only.py); parse() returns it
in "see". It is not in INHERIT: a --delegate sub-session never gets it (tools/fhc-sub also sets FHC_SEE=0).

Usage: fhc_args.py ARG...   Output, NUL-separated: transcript, done command ("" = none), done tries, headless,
resuming, user's --session-id ("" = none), delegate, inherit args as a JSON list, user settings values as a JSON
list, the deadline as whole epoch seconds ("" = none), whether a deadline flag was given ("1"/"0"), see ("1"/"0"), the index of
"--" in the pass-through list (-1 = none), the family budget in dollars ("" = none), then a count and that many pass-through args, then a count and that many
base args. Exit 2 with a message on a bad fhc flag.
"""
import json
import os
import re
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from newest_models import newest, note  # noqa: E402
from budget import BudgetError, env_budget, floor_usd, fmt_usd, parse_usd  # noqa: E402

VALUE = {"--advisor", "--agent", "--agent-color", "--agent-id", "--agent-name", "--agent-type", "--agents",
         "--append-subagent-system-prompt", "--append-subagent-system-prompt-file", "--append-system-prompt",
         "--append-system-prompt-file", "--attach-serve", "--autocompact", "--client-data-url", "--correlation-id",
         "--debug-file", "--deep-link-cwd-b64", "--deep-link-last-fetch", "--deep-link-repo", "--effort",
         "--environment", "--fallback-model", "--fast-mode", "--forward-home-settings", "--inherit-permission-mode",
         "--initialize-fields", "--input-format", "--instruction-dirs", "--json-schema", "--launch-model-request",
         "--lead-shell-folder", "--lead-verify-key", "--managed-settings", "--max-budget-usd",
         "--max-thinking-tokens", "--max-turns", "--messaging-socket-path", "--metadata", "--model", "-n", "--name",
         "--on-branch", "--output-format", "--parent-session-id", "--permission-mode", "--permission-prompt-tool",
         "--permission-prompts", "--plan-mode-instructions", "--plugin-dir", "--plugin-dir-no-mcp", "--plugin-url",
         "--pool", "--prefill", "--prefill-b64", "--proactivity", "--project-config-root", "--ref",
         "--remote-control-session-name-prefix", "--resume-drops-turn", "--resume-session-at", "--rewind-files",
         "--runner-declares", "--sdk-url", "--session-began-as-copy", "--session-id", "--setting-sources",
         "--settings", "--system-prompt", "--system-prompt-file", "--system-prompt-snapshot", "--task-budget",
         "--team-name", "--teammate-mode", "--thinking", "--thinking-display", "--tree-ready-file",
         "--watch-artifact", "--watch-artifact-no-autoreact", "--workload"}
VARIADIC = {"--add-dir", "--allowed-tools", "--allowedTools", "--betas", "--channels", "--checkout-stand-in",
            "--dangerously-load-development-channels", "--disallowed-tools", "--disallowedTools", "--file",
            "--mcp-config", "--tools"}
OPTIONAL = {"--cloud", "-d", "--debug", "--from-pr", "--prompt-suggestions", "-r", "--rc", "--remote",
            "--remote-control", "--resume", "--teleport", "-w", "--worktree"}
# Flags that choose which session runs: dropped from the base args of a follow-up run.
SESSION = {"-c", "--continue", "-r", "--resume", "--session-id", "--fork-session", "--from-pr", "--teleport",
           "--resume-session-at", "--resume-drops-turn", "--rewind-files"}    # these three need --resume
RESUMING = {"-c", "--continue", "-r", "--resume", "--from-pr", "--teleport"}
# Flags that decide what a session may do: passed verbatim to a --delegate sub-session. --setting-sources is
# included because a settings file can hold deny rules (leaving it out could widen the sub); --restricted because it
# drops settings files; --dangerously-skip-permissions so that fhc-sub sees it and refuses.
# --allow-dangerously-skip-permissions and --permission-prompt-tool are not passed (narrower without). --settings is
# not in this list: fhc keeps the last --settings (as claude does), merges it with its own into one file and adds `--settings FILE` for the sub itself.
INHERIT = {"--permission-mode", "--allowedTools", "--allowed-tools", "--disallowedTools", "--disallowed-tools",
           "--add-dir", "--setting-sources", "--restricted", "--dangerously-skip-permissions"}
WHOLE = re.compile(r"^[0-9]+$")
CLOCK = re.compile(r"^([0-9]{1,2}):([0-9]{2})$")
MAX_MINUTES = 7 * 24 * 60   # a week: larger values are taken for a typo


class ArgError(Exception):
    pass


def deadline_at(clock, now):
    """Epoch seconds of the local time HH:MM today, or tomorrow if that is not after `now` (a naive local datetime)."""
    m = CLOCK.match(clock)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ArgError(f"--deadline needs a local time HH:MM (00:00 to 23:59), not {clock!r}")
    day = now.date()
    t = datetime(day.year, day.month, day.day, int(m.group(1)), int(m.group(2)))
    if t <= now:
        tomorrow = day + timedelta(days=1)
        t = datetime(tomorrow.year, tomorrow.month, tomorrow.day, t.hour, t.minute)
    return int(t.timestamp())


def inherited_deadline(env):
    v = (env.get("FHC_DEADLINE") or "").strip()
    if not v:
        return None
    if not WHOLE.match(v):
        raise ArgError(f"FHC_DEADLINE must be whole epoch seconds, not {v!r}")
    return int(v)


def parse(argv, env=None, now=None):
    """now: a naive local datetime, for --deadline and --max-minutes (default: the current time)."""
    env = os.environ if env is None else env
    now = datetime.now() if now is None else now
    own = None                                     # ("--deadline" | "--max-minutes", epoch)
    res = {"deadline": None, "deadline_flag": False,
           "transcript": env.get("FHC_TRANSCRIPT") == "1", "delegate": env.get("FHC_DELEGATE") == "1",
           "see": env.get("FHC_SEE") == "1",
           "inherit": [], "settings": [], "dashdash": -1, "done": "", "tries": 3, "headless": False,
           "resuming": False, "session_id": "", "model": None, "swapped": [], "pass": [], "base": [], "budget": None}
    passthrough, base = res["pass"], res["base"]
    i, n = 0, len(argv)
    flag_budget = None

    def fhc_value(name, a, i):
        if a.startswith(name + "="):
            return a[len(name) + 1:], i + 1
        if i + 1 >= n:
            raise ArgError(f"{name} needs a value")
        return argv[i + 1], i + 2

    while i < n:
        a = argv[i]
        if a == "--":
            res["dashdash"] = len(passthrough)
            passthrough.extend(argv[i:])           # prompt words after "--" are dropped from base
            break
        if a == "--transcript":
            res["transcript"] = True
            i += 1
            continue
        if a == "--delegate":
            res["delegate"] = True
            i += 1
            continue
        if a == "--see":
            res["see"] = True
            i += 1
            continue
        if a == "--done" or a.startswith("--done="):
            res["done"], i = fhc_value("--done", a, i)
            if not res["done"].strip():
                raise ArgError("--done needs a shell command")
            continue
        if a == "--done-tries" or a.startswith("--done-tries="):
            v, i = fhc_value("--done-tries", a, i)
            if not WHOLE.match(v):
                raise ArgError(f"--done-tries needs a whole number, not {v!r}")
            res["tries"] = int(v)
            if res["tries"] < 1:
                raise ArgError("--done-tries must be at least 1")
            continue
        if a in ("--deadline", "--max-minutes") or a.startswith(("--deadline=", "--max-minutes=")):
            name = a.partition("=")[0]
            v, i = fhc_value(name, a, i)
            if own and own[0] != name:
                raise ArgError("--deadline and --max-minutes cannot both be given; pick one")
            if name == "--deadline":
                own = (name, deadline_at(v.strip(), now))
            else:
                if not WHOLE.match(v) or not 1 <= int(v) <= MAX_MINUTES:
                    raise ArgError(f"--max-minutes needs a whole number of minutes from 1 to {MAX_MINUTES}, "
                                   f"not {v!r}")
                own = (name, int(now.timestamp()) + int(v) * 60)
            continue
        if a == "--settings" or a.startswith("--settings="):
            v, i = fhc_value("--settings", a, i)
            res["settings"].append(v)
            continue
        if not a.startswith("-") or a == "-":
            passthrough.append(a)                  # a prompt word: not in base
            i += 1
            continue
        name, has_eq, _ = a.partition("=")
        group = [a]
        j = i + 1
        if not has_eq:
            if name in VALUE:
                if j < n:
                    group.append(argv[j])
                    j += 1
            elif name in VARIADIC:
                while j < n and not argv[j].startswith("-"):
                    group.append(argv[j])
                    j += 1
            elif name in OPTIONAL:
                if j < n and not argv[j].startswith("-"):
                    group.append(argv[j])
                    j += 1
        if name in ("-p", "--print"):
            res["headless"] = True
        if name in RESUMING:
            res["resuming"] = True
        if name == "--model":                      # the last one counts, as in claude
            res["model"] = a.partition("=")[2] if has_eq else (group[1] if len(group) > 1 else "")
            new = newest(res["model"])
            if new:                                # an older id: run the newest of its family
                res["swapped"].append((res["model"], new))
                if has_eq:
                    group[0] = "--model=" + new
                else:
                    group[1] = new
                res["model"] = new
        if name == "--max-budget-usd":            # the last one counts, as in claude
            flag_budget = a.partition("=")[2] if has_eq else (group[1] if len(group) > 1 else "")
        if name == "--session-id":
            res["session_id"] = a.partition("=")[2] if has_eq else (group[1] if len(group) > 1 else "")
        passthrough.extend(group)
        if name in INHERIT:
            res["inherit"].extend(group)
        if name not in SESSION:
            base.extend(group)
        i = j
    try:
        budgets = [b for b in (env_budget(env), None if flag_budget is None else
                               parse_usd("--max-budget-usd", flag_budget)) if b is not None]
    except BudgetError as e:
        raise ArgError(str(e))
    res["budget"] = min(budgets) if budgets else None
    parent = inherited_deadline(env)
    if own:
        res["deadline_flag"] = True
        res["deadline"] = own[1] if parent is None else min(own[1], parent)
    else:
        res["deadline"] = parent
    return res


def main():
    try:
        r = parse(sys.argv[1:])
    except ArgError as e:
        print(f"fhc: {e}", file=sys.stderr)
        return 2
    for old, new in r["swapped"]:
        print(note("fhc", old, new), file=sys.stderr)
    fields = ["1" if r["transcript"] else "0", r["done"], str(r["tries"]), "1" if r["headless"] else "0",
              "1" if r["resuming"] else "0", r["session_id"], "1" if r["delegate"] else "0",
              json.dumps(r["inherit"]), json.dumps(r["settings"]),
              "" if r["deadline"] is None else str(r["deadline"]), "1" if r["deadline_flag"] else "0",
              "1" if r["see"] else "0", str(r["dashdash"]), "" if r["budget"] is None else fmt_usd(floor_usd(r["budget"])),
              str(len(r["pass"]))] + r["pass"] \
        + [str(len(r["base"]))] + r["base"]
    sys.stdout.write("".join(f + "\0" for f in fields))
    return 0


if __name__ == "__main__":
    sys.exit(main())
