#!/usr/bin/env python3
"""fhc-audit: weekly report of hands-on work vs fhc delegation, from Claude Code transcripts.

Reads ~/.claude/projects/*/*.jsonl modified in the last DAYS days (default 7; subagent files in deeper folders are
not read) and the fhc-delegate log (path from `~/.claude/skills/fhc-delegate/arm.sh --log`), and writes a markdown
report, default ~/.local/share/fhc-delegate/audit-YYYY-MM-DD.md.

Per session (one transcript file), main chain only (lines with isSidechain are skipped):
  hands-on   tool_use blocks named Bash, Read, Grep, Glob, Edit or Write
  fhc runs   Bash commands that start fhc with -p (`fhc ... -p`, any path to fhc) or call fhc-sub, and those that call
             fhc-local (fhc_local_call in fhc-scope.sh) and whose output says that a local model worked on the task (not when it was off or busy)
  agents     tool_use blocks named Agent or Task
  ran-on     lines starting "Ran on:" (optionally bold) in assistant text and in the message of send_message /
             post_message tool inputs
  kind       "human" if a user line has turnOrigin "human", "headless" if one has "sdk" and none has "human" or
             "peer" (fhc workers, benches, claude -p; other origins such as "task_notification" do not matter), else
             "unknown" (older transcripts, sessions another session wrote to). A heuristic, not a fact.
Each real file is read once (project folders may be symlinks to others). Sorted by hands-on - 10 * fhc runs, highest first. Flagged: kind is not headless, >= 30 hands-on, 0 fhc runs.
The report states what was read. Exit 1 when no transcript was read (a vacuous run fails), 2 on a usage error.

usage: fhc-audit.py [--days N] [--projects DIR] [--log FILE] [--out FILE] [--stdout]
"""
import argparse, collections, datetime as dt, glob, json, os, re, subprocess, sys

HANDS = {"Bash", "Read", "Grep", "Glob", "Edit", "Write"}
AGENTS = {"Agent", "Task"}
FHC_RE = re.compile(r"(?:^|[\s;&|(`])(?:[^\s;&|()`]*/)?fhc(?![\w.-])[^;&|\n]*?\s-p(?![\w-])|(?<![\w-])fhc-sub(?![\w-])")
LOCAL_RAN = re.compile(r'^LOCAL: (?:fixed|not fixed|server lost|worktree changed|in the way) · '      # as in fhc-scope.sh
                       r'|^ "outcome": "(?:fixed|not_fixed|server_lost|worktree_changed|in_the_way)"', re.M)
SCOPE = os.path.join(os.path.dirname(os.path.realpath(__file__)), "fhc-scope.sh")
RAN_RE = re.compile(r"^[ \t]*(?:\*\*)?Ran on:", re.M)


def log_path(arg):
    if arg:
        return arg
    arm = os.path.expanduser("~/.claude/skills/fhc-delegate/arm.sh")
    try:
        r = subprocess.run([arm, "--log"], capture_output=True, text=True, timeout=20)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return os.path.expanduser("~/.local/share/fhc-delegate/delegations.jsonl")


def result_text(block):
    c = block.get("content")
    return c if isinstance(c, str) else "\n".join(str(x.get("text", "")) for x in c or [] if isinstance(x, dict))


def calls_local(command):
    """The same tokenizer as the hooks: fhc-local at a command position, not a mention."""
    try:
        return subprocess.run(["bash", "-c", '. "$1" && fhc_local_call "$2"', "x", SCOPE, command],
                              capture_output=True, timeout=20).returncode == 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def scan(path):
    local = {}                        # Bash calls that name fhc-local: id -> command
    s = dict(path=path, project=os.path.basename(os.path.dirname(path)), first=None, last=None, lines=0, bad=0,
             hands=0, fhc=0, agents=0, ranon=0, origins=collections.Counter())
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            s["lines"] += 1
            try:
                o = json.loads(line)
            except ValueError:
                s["bad"] += 1
                continue
            if not isinstance(o, dict) or o.get("isSidechain"):
                continue
            ts = o.get("timestamp")
            if isinstance(ts, str):
                s["first"] = ts if s["first"] is None or ts < s["first"] else s["first"]
                s["last"] = ts if s["last"] is None or ts > s["last"] else s["last"]
            if o.get("type") == "user" and o.get("turnOrigin"):
                s["origins"][o["turnOrigin"]] += 1
            content = (o.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            if o.get("type") == "user":
                s["fhc"] += sum(isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id") in local
                                and bool(LOCAL_RAN.search(result_text(b))) and calls_local(local[b["tool_use_id"]])
                                for b in content)
            if o.get("type") != "assistant":
                continue
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    s["ranon"] += len(RAN_RE.findall(str(b.get("text", ""))))
                if b.get("type") != "tool_use":
                    continue
                name, inp = str(b.get("name", "")), b.get("input") or {}
                if name in HANDS:
                    s["hands"] += 1
                if name in AGENTS:
                    s["agents"] += 1
                if name == "Bash" and isinstance(inp, dict):
                    if FHC_RE.search(str(inp.get("command", ""))):
                        s["fhc"] += 1
                    elif "fhc-local" in str(inp.get("command", "")):
                        local[b.get("id")] = str(inp["command"])
                if (name.endswith("send_message") or name.endswith("post_message")) and isinstance(inp, dict):
                    msg = inp.get("message", inp.get("text", ""))
                    s["ranon"] += len(RAN_RE.findall(str(msg).replace("\\n", "\n")))
    o = s["origins"]
    s["kind"] = "human" if o.get("human") else ("headless" if o.get("sdk") and not o.get("peer") else "unknown")
    return s


def read_log(path, since):
    info = dict(path=path, exists=os.path.isfile(path), lines=0, bad=0, recent=0, arms=collections.Counter(), cost=0.0)
    if not info["exists"]:
        return info
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            info["lines"] += 1
            try:
                e = json.loads(line)
            except ValueError:
                info["bad"] += 1
                continue
            if not isinstance(e, dict) or str(e.get("date", "")) < since:
                continue
            info["recent"] += 1
            info["arms"][f"{e.get('arm', '?')}/{e.get('model', '?')}"] += 1
            c = e.get("fhc_cost_usd")
            if isinstance(c, (int, float)):
                info["cost"] += c
    return info


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--projects", default=os.path.expanduser("~/.claude/projects"))
    ap.add_argument("--log")
    ap.add_argument("--out")
    ap.add_argument("--stdout", action="store_true", help="print the report instead of writing a file")
    a = ap.parse_args()
    if a.days < 1:
        ap.error("--days must be >= 1")
    now = dt.datetime.now()
    cutoff = now.timestamp() - a.days * 86400
    found = sorted(p for p in glob.glob(os.path.join(glob.escape(a.projects), "*", "*.jsonl"))
                   if os.path.isfile(p) and os.path.getmtime(p) >= cutoff)
    files, seen = [], set()   # a project folder may be a symlink to another: read each real file once
    for p in found:
        r = os.path.realpath(p)
        if r not in seen:
            seen.add(r)
            files.append(r)
    sessions, errors = [], []
    for p in files:
        try:
            sessions.append(scan(p))
        except OSError as e:
            errors.append(f"{p}: {e}")
    lp = log_path(a.log)
    log = read_log(lp, (now - dt.timedelta(days=a.days)).strftime("%Y-%m-%d"))
    nlines = sum(s["lines"] for s in sessions)
    sessions.sort(key=lambda s: (-(s["hands"] - 10 * s["fhc"]), s["path"]))
    flagged = [s for s in sessions if s["kind"] != "headless" and s["hands"] >= 30 and s["fhc"] == 0]
    kinds = collections.Counter(s["kind"] for s in sessions)
    out = []
    w = out.append
    w(f"# fhc audit {now:%Y-%m-%d}\n")
    w(f"Window: transcripts modified in the last {a.days} days (since {dt.datetime.fromtimestamp(cutoff):%Y-%m-%d %H:%M} local).\n")
    w("## What was read\n")
    w(f"- transcripts: {len(sessions)} files ({len(errors)} unreadable), {nlines} lines "
      f"({sum(s['bad'] for s in sessions)} not JSON), under `{a.projects}/*/*.jsonl`; "
      f"{len(found) - len(files)} more paths were the same file through a symlinked project folder")
    w(f"- session kinds (heuristic, from turnOrigin): human {kinds['human']}, headless {kinds['headless']}, unknown {kinds['unknown']}")
    if log["exists"]:
        w(f"- delegation log `{lp}`: {log['lines']} entries ({log['bad']} not JSON), {log['recent']} dated in the window; "
          f"by arm/model: {', '.join(f'{k} {v}' for k, v in log['arms'].most_common()) or 'none'}; "
          f"fhc cost in the window ${log['cost']:.2f}")
    else:
        w(f"- delegation log `{lp}`: NOT FOUND")
    for e in errors:
        w(f"- unreadable: {e}")
    tot = lambda k, ss: sum(s[k] for s in ss)
    nh = [s for s in sessions if s["kind"] != "headless"]
    w(f"\nTotals over non-headless sessions ({len(nh)}): hands-on {tot('hands', nh)}, fhc runs {tot('fhc', nh)}, "
      f"Agent calls {tot('agents', nh)}, Ran on lines {tot('ranon', nh)}.\n")
    w(f"## Flagged: >= 30 hands-on calls and 0 fhc runs, not headless ({len(flagged)})\n")
    hdr = "| score | kind | project | first | last | hands-on | fhc | agents | ran-on | file |\n|---:|---|---|---|---|---:|---:|---:|---:|---|"
    row = lambda s: (f"| {s['hands'] - 10 * s['fhc']} | {s['kind']} | {s['project']} | {(s['first'] or '-')[:16]} | "
                     f"{(s['last'] or '-')[:16]} | {s['hands']} | {s['fhc']} | {s['agents']} | {s['ranon']} | "
                     f"{os.path.basename(s['path'])[:8]} |")
    w(hdr)
    out.extend(row(s) for s in flagged)
    w(f"\n## All sessions, by hands-on - 10 x fhc runs ({len(sessions)})\n")
    w(hdr)
    out.extend(row(s) for s in sessions)
    text = "\n".join(out) + "\n"
    if a.stdout:
        sys.stdout.write(text)
    else:
        dest = a.out or os.path.expanduser(f"~/.local/share/fhc-delegate/audit-{now:%Y-%m-%d}.md")
        os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"fhc-audit: read {len(sessions)} transcripts ({nlines} lines), log {log['lines']} entries; "
              f"{len(flagged)} flagged; wrote {dest}")
    if not sessions:
        print(f"fhc-audit: FAIL: read 0 transcripts under {a.projects} (last {a.days} days)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
