"""usage: fhc-local --check 'CMD' [--worktree DIR] [--protect PATH]... [--out DIR] [--json] < task.md
       fhc-local --status

Local models first, for small fixes. A local OpenAI-compatible server (llama-server) works on the task on stdin in a
tool loop, on a private copy of the tracked files of DIR (default: here), a clean linked git worktree. The configured
tiers are tried in order, each up to its number of tries, until CMD exits 0 on a fresh copy with the try's changes.
Only then are the changes written to DIR, unstaged. Until then DIR is only read.

CMD must fail on the unchanged files. The model's commands and CMD run in a bubblewrap sandbox without network, which
shows the copy at DIR's path; ignored and untracked files are not in it. A --protect PATH is relative to DIR: changes
to it are dropped. It never calls Claude: when the local tries fail, the caller sends the task to Claude.

OFF by default. Config: $FHC_LOCAL_CONFIG, else ~/.config/fhc-delegate/local.json ("enabled": true and "tiers").
FHC_LOCAL=1 or 0 overrides "enabled" for one run. A "gate" command in the config is run once per run, and by --status,
when local-first is turned on: any result but exit 0 within "gate_timeout" seconds (default 20, at most 3600) means
off. It finds the real path of DIR in FHC_LOCAL_WORKTREE.

Exit status:
  0  fixed: the change is in DIR, unstaged, HEAD unmoved
  1  not fixed, or no tier available, or DIR was changed during the run, or something ignored in DIR is where the fix
     needs something else; nothing was written to DIR
  2  usage or setup error
  3  off, or another run is going on
  4  the run did not finish: an internal error or a signal. Nothing was written to DIR, or it was put back; if that
     failed, the output says so"""
import argparse
import json
import os
import signal
import sys
import time

from . import config, ladder, sandbox as sandbox_mod, server
from .changes import InTheWay, RollbackFailed, WorktreeChanged
from .worktree import Refuse

MAX_TASK_BYTES = 200_000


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
    for key, label in (("protected_touched", "changes to protected files dropped"), ("dropped", "also dropped"),
                       ("stop_problems", "server")):
        if r.get(key):
            found = [x if isinstance(x, str) else f"{x[0]} ({x[1]})" for x in r[key]]
            lines.append(f"  {label}: {', '.join(found[:10])}{', ...' if len(found) > 10 else ''}")
    if r.get("ignored_dropped"):
        names = r["ignored_files"]
        lines.append(f"  new files dropped because the repository ignores them: {r['ignored_dropped']} "
                     f"({', '.join(names[:10])}{', ...' if len(names) > 10 else ''})")
    if r["outcome"] == "fixed":
        lines.append("  the change is in the worktree, not staged")
    else:
        lines.append(f"  the worktree: {r['worktree']}")
    if r.get("git_runs"):
        lines.append(f"  WARNING: git may run these files of the change by itself, outside the sandbox (hooks, filters): "
                     f"{', '.join(r['git_runs'][:10])}. Read the saved diff before any git command here")
    if r.get("diff"):
        lines.append(f"  {'diff' if r['outcome'] == 'fixed' else 'diff of the last try'}: {r['diff']}")
    if r["outcome"] != "fixed" and r.get("last_check_log"):
        lines.append(f"  last check output: {r['last_check_log']}")
    if r.get("out"):
        lines.append(f"  result: {os.path.join(r['out'], 'result.json')}")
    return "\n".join(lines)


def show(text):
    """Print without failing: the exit status has to say what happened, whatever the terminal or the pipe does."""
    try:
        sys.stdout.reconfigure(errors="backslashreplace")
        print(text, flush=True)
    except (OSError, AttributeError):
        sys.stdout = open(os.devnull, "w")


def ask_gate(cfg, worktree):
    """None to go on, else why the gate says off. A signal while it runs raises ladder.Interrupted, after the gate's
    process group is killed."""
    if not cfg["gate"]:
        return None
    before = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        signals = ladder.Signals()
        with signals.deferred():
            return server.gate(cfg["gate"], cfg["gate_timeout"], worktree, signals.check)
    finally:
        for s, handler in before.items():
            signal.signal(s, handler)


def off(args, reason):
    if args.json:
        show(json.dumps({"outcome": "off", "reason": reason}))
    else:
        show(f"LOCAL: off ({reason}); nothing was done")
    return 3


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
    if not args.status:
        if not on:
            return off(args, reason)
        if not args.check or not args.check.strip():
            ap.error("--check 'CMD' is required")
    try:                  # resolved once, so that the gate is asked about the folder the run then uses
        directory, lost = os.path.realpath(args.worktree), None
    except OSError as e:  # a relative path, and the current folder has been deleted
        directory, lost = None, f"cannot resolve the worktree: {server.one_line(str(e))}"
    if on:
        try:
            refused = lost if cfg["gate"] and lost else ask_gate(cfg, directory)
        except ladder.Interrupted as e:
            if args.json:
                show(json.dumps({"outcome": "interrupted", "reason": f"signal {e.args[0]}"}))
            else:
                show(f"LOCAL: interrupted (signal {e.args[0]}) while the gate ran; nothing was done")
            return ladder.EXIT["interrupted"]
        if refused:
            on, reason = False, refused
    if args.status:
        names = ", ".join(t["name"] for t in cfg["tiers"]) if cfg else ""
        show(f"{'on' if on else 'off'}: {reason}" + (f"; tiers: {names}" if names else ""))
        return 0
    if not on:
        return off(args, reason)

    if lost:
        print(f"LOCAL: refused: {lost}", file=sys.stderr)
        return 2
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
              "protected_touched": [], "dropped": [], "ignored_dropped": 0, "ignored_files": [],
              "git_runs": [], "stop_problems": [], "diff": None,
              "worktree": "not written", "out": out}
    signals = ladder.Signals()
    start = time.time()
    lock_path = env.get("FHC_LOCAL_LOCK") or os.path.join(home, ".cache", "fhc", "local.lock")
    run = ladder.Run(cfg, sandbox or sandbox_mod.BwrapSandbox(), signals, home, lock_path, result, out)
    try:
        try:
            data = b"" if sys.stdin.isatty() else sys.stdin.buffer.read(MAX_TASK_BYTES + 1)
            if len(data) > MAX_TASK_BYTES:
                raise Refuse(f"the task on stdin is longer than {MAX_TASK_BYTES} bytes")
            run.run(data.decode("utf-8", "replace"), args.check, directory, args.protect)
        finally:
            signals.shield()
            signals.ignore()
    except ladder.Busy as e:
        result.update(outcome="busy", reason=str(e))
    except ladder.ServerLost as e:
        result.update(outcome="server_lost", reason=f"server lost: {e}")
    except WorktreeChanged as e:
        result.update(outcome="worktree_changed", reason=f"the check passed, but the worktree was changed during the "
                      f"run, so the fix was not written to it ({e})")
    except InTheWay as e:
        result.update(outcome="in_the_way", reason=f"the check passed, but the fix was not written: {e} is ignored or "
                      "untracked, or an empty folder, and the fix needs something else there")
    except RollbackFailed as e:
        result.update(outcome="error", worktree=f"PARTLY WRITTEN, compare it with HEAD: {e}",
                      reason="writing the fix was stopped, and not all of it could be undone")
    except ladder.Interrupted as e:
        result.update(outcome="interrupted", reason=f"signal {e.args[0]}")
    except Refuse as e:
        result.update(outcome="error" if result["tries"] else "refused", reason=str(e))
    except Exception as e:
        if result["outcome"] == "fixed":         # the fix is in the worktree; only tidying up failed
            result["reason"] = f"then: {type(e).__name__}: {e}"
        else:
            result.update(outcome="error", reason=f"internal error: {type(e).__name__}: {e}")
    result["seconds"] = round(time.time() - start, 1)
    try:
        with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
            json.dump(result, f, indent=1)
    except OSError as e:
        print(f"LOCAL: cannot write result.json: {e}", file=sys.stderr)
    show(json.dumps(result, indent=1) if args.json else summary(result))
    return ladder.EXIT[result["outcome"]]
