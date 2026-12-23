"""usage: fhc-local --check 'CMD' [--worktree DIR] [--protect PATH]... [--out DIR] [--json] < task.md
       fhc-local --status

Local models first, for small fixes. A local OpenAI-compatible server (llama-server) works on the task on stdin in a
tool loop in DIR (default: here), a clean linked git worktree. The configured tiers are tried in order, each up to
its number of tries, until CMD exits 0 and at least one file changed. A --protect PATH is relative to the worktree. CMD must fail before anything is done. The
model's commands and CMD run in a bubblewrap sandbox without network. It never calls Claude: when the local tries
fail, the worktree is put back and the caller sends the task to Claude.

OFF by default. Config: $FHC_LOCAL_CONFIG, else ~/.config/fhc-delegate/local.json ("enabled": true and "tiers").
FHC_LOCAL=1 or 0 overrides "enabled" for one run.

Exit status: 0 fixed (the change is left staged, HEAD unmoved); 1 tried and not fixed, or no tier available (worktree
as before); 2 usage or setup error; 3 off, or another run is going on."""
import argparse
import json
import os
import sys
import time

from . import config, ladder, sandbox as sandbox_mod
from .worktree import Refuse

MAX_TASK_CHARS = 200_000


def parser():
    ap = argparse.ArgumentParser(prog="fhc-local", add_help=False, allow_abbrev=False)
    ap.add_argument("-h", "--help", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--check")
    ap.add_argument("--worktree", default=".")
    ap.add_argument("--protect", action="append", default=[])
    ap.add_argument("--out")
    ap.add_argument("--json", action="store_true")
    return ap


def summary(r):
    head = f"LOCAL: {r['outcome'].replace('_', ' ')}"
    if r.get("tier"):
        head += f" · {r['tier']} · try {r['try']} · {r['seconds']:.0f} s"
    lines = [head + (f" · {r['reason']}" if r.get("reason") else "")]
    lines += [f"  {t['tier']} try {t['try']}: {t['reason'] or 'stopped'}" +
              (f" (hit: {', '.join(t['caps_hit'])})" if t["caps_hit"] else "") for t in r.get("tries", [])]
    lines += [f"  skipped {s['tier']}: {s['reason'].splitlines()[0]}" for s in r.get("skipped", [])]
    for key, label in (("protected_touched", "protected files touched (put back)"),
                       ("nested_git_removed", "nested .git removed"),
                       ("ignored_new", "new ignored files left in the worktree"), ("stop_problems", "stop")):
        if r.get(key):
            lines.append(f"  {label}: {', '.join(r[key][:10])}")
    if r["outcome"] == "fixed":
        lines.append(f"  the change is staged; diff: {r['diff']}")
    elif r.get("restored"):
        lines.append("  the worktree is as it was before")
    if r["outcome"] != "fixed" and r.get("last_check_log"):
        lines.append(f"  last check output: {r['last_check_log']}")
    if r.get("out"):
        lines.append(f"  result: {os.path.join(r['out'], 'result.json')}")
    return "\n".join(lines)


def main(argv, sandbox=None):
    """`sandbox` is for the tests, which import this: no argument, variable or config key can set it."""
    ap = parser()
    args = ap.parse_args(argv)
    if args.help:
        print(__doc__)
        return 0
    env = os.environ
    home = env.get("HOME") or os.path.expanduser("~")
    try:
        on, reason, cfg = config.state(env)
    except config.ConfigError as e:
        print(f"LOCAL: bad config: {e}", file=sys.stderr)
        return 2
    if args.status:
        names = ", ".join(t["name"] for t in cfg["tiers"]) if cfg else ""
        print(f"{'on' if on else 'off'}: {reason}" + (f"; tiers: {names}" if names else ""))
        return 0
    if not on:
        if args.json:
            print(json.dumps({"outcome": "off", "reason": reason}))
        else:
            print(f"LOCAL: off ({reason}); nothing was done")
        return 3
    if not args.check or not args.check.strip():
        ap.error("--check 'CMD' is required")

    directory = os.path.realpath(args.worktree)
    out = os.path.realpath(args.out or os.path.join(home, ".cache", "fhc", "local-runs",
                                                    f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"))
    if out == directory or out.startswith(directory + os.sep):
        print("LOCAL: refused: the output folder must not be inside the worktree", file=sys.stderr)
        return 2
    try:
        os.makedirs(out, exist_ok=True)
    except OSError as e:
        print(f"LOCAL: refused: cannot make {out}: {e}", file=sys.stderr)
        return 2

    result = {"outcome": "error", "reason": None, "tier": None, "try": None, "seconds": 0, "tries": [], "skipped": [],
              "protected_touched": [], "nested_git_removed": [], "ignored_new": [], "stop_problems": [],
              "diff": None, "restored": False, "out": out}
    signals = ladder.Signals()
    start = time.time()
    lock_path = env.get("FHC_LOCAL_LOCK") or os.path.join(home, ".cache", "fhc", "local.lock")
    run = ladder.Run(cfg, sandbox or sandbox_mod.BwrapSandbox(), signals, home, lock_path, result, out)
    try:
        try:
            task = "" if sys.stdin.isatty() else sys.stdin.buffer.read(MAX_TASK_CHARS).decode("utf-8", "replace")
            run.run(task, args.check, directory, args.protect)
        finally:
            signals.shield()
    except ladder.Busy as e:
        result.update(outcome="busy", reason=str(e))
    except ladder.ServerLost as e:
        result.update(outcome="server_lost", reason=f"server lost: {e}")
    except ladder.Interrupted as e:
        result.update(outcome="interrupted", reason=f"signal {e.args[0]}")
    except Refuse as e:
        # A refusal after a try began is not a usage error: say so, and do not claim the worktree was put back.
        result.update(outcome="error" if result["tries"] else "refused", reason=str(e))
        if result["tries"]:
            result["restored"] = False
    except Exception as e:
        result.update(outcome="error", reason=f"internal error: {type(e).__name__}: {e}")
    result["seconds"] = round(time.time() - start, 1)
    with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, indent=1)
    print(json.dumps(result, indent=1) if args.json else summary(result))
    return ladder.EXIT[result["outcome"]]
