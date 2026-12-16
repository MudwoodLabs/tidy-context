#!/usr/bin/env python3
"""Background jobs the [harness] meter can see, and `fhc --wait`.

fhc cannot see a `cmd &` started in Claude Code's shell, so only two kinds of work are tracked:
  - jobs started with `fhc job start [--name N] [--log FILE] -- CMD...` (one CMD argument runs with bash -c),
  - fhc-sub sub-sessions, from the rows fhc-sub appends to sub-usage.jsonl when one ends.

Registry: $FHC_RUN_DIR/jobs.jsonl, append-only. `fhc job start` writes {"event": "start", "id", "name", "cmd", "log",
"t", "pid", "pid_start"} and starts a detached supervisor (this file, `_supervise`) in its own session that runs CMD
with stdout and stderr to the log (default $FHC_RUN_DIR/job-ID.log) and appends {"event": "end", "id", "exit", "t"}
when it ends (exit 128+N for signal N, as bash reports it). A job with no end row whose supervisor is gone (killed,
machine restarted; a pid now used by another process counts as gone where /proc gives start times) counts as ended,
exit "?".

The meter (hooks/meter.py and the proxy's, through meter_text()) appends " | ended: NAME exit CODE (DURATION)" once
per job or sub-session that ended, then " | running: N" while jobs run. What has been told is kept in
$FHC_RUN_DIR/jobs-told (one key per line, under an flock so parallel hooks do not both tell). No jobs and no subs:
"" (the meter line is unchanged).

`fhc --wait [SECONDS]` (default 100, at most 600) returns as soon as a tracked job or sub-session ends, or one that
ended has not been told yet, printing it (exit code and log); else when the time is up, or at once when nothing is
running; it exits 0 in all these cases. Outside an fhc session (no FHC_RUN_DIR): an error, exit 2.

Also `fhc job list`: every job with its state. Python 3 stdlib only.
"""
import fcntl
import json
import os
import shlex
import signal
import subprocess
import sys
import time

WAIT_DEFAULT = 100
WAIT_MAX = 600
NAME_MAX = 40


def duration(seconds):
    s = max(0, int(round(seconds)))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"


def proc_start(pid):
    """The process's start time in clock ticks from /proc (Linux), or None where there is no /proc."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            data = f.read().decode(errors="replace")
        return int(data[data.rindex(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def alive(pid, start):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    if start is not None:
        now = proc_start(pid)
        if now is not None and now != start:
            return False
    try:   # a zombie (our own child, not yet reaped) has ended
        with open(f"/proc/{pid}/stat", "rb") as f:
            if f.read().decode(errors="replace").rsplit(")", 1)[1].split()[0] == "Z":
                return False
    except (OSError, IndexError):
        pass
    return True


def rows(path):
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    out.append(r)
    except OSError:
        pass
    return out


def append(path, row):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def jobs(run_dir):
    """[job dicts] in start order: id, name, log, t, state ("running" | "ended"), exit (int or "?"), seconds."""
    starts, ends = {}, {}
    for r in rows(os.path.join(run_dir, "jobs.jsonl")):
        if r.get("event") == "start" and r.get("id") is not None:
            starts[str(r["id"])] = r
        elif r.get("event") == "end" and r.get("id") is not None:
            ends[str(r["id"])] = r
    out = []
    now = time.time()
    for jid, s in starts.items():
        j = {"id": jid, "name": f"job {jid} `{s.get('name') or jid}`", "log": s.get("log"), "t": s.get("t") or now}
        e = ends.get(jid)
        if e:
            j.update(state="ended", exit=e.get("exit", "?"), seconds=(e.get("t") or now) - j["t"])
        elif isinstance(s.get("pid"), int) and alive(s["pid"], s.get("pid_start")):
            j.update(state="running", exit=None, seconds=now - j["t"])
        else:
            j.update(state="ended", exit="?", seconds=now - j["t"])
        out.append(j)
    return out


def subs(run_dir):
    """Ended fhc-sub sub-sessions as job-like dicts (from sub-usage.jsonl)."""
    out = []
    for r in rows(os.path.join(run_dir, "sub-usage.jsonl")):
        key = f"{r.get('t')}:{r.get('session_id')}"
        rc = r.get("exit_code")
        out.append({"id": "sub:" + key, "name": f"sub {r.get('model') or '?'}", "log": r.get("log"),
                    "state": "ended", "exit": "timeout" if r.get("timed_out") else ("?" if rc is None else rc),
                    "seconds": r.get("wall_seconds") or 0})
    return out


def key(j):
    return j["id"] if j["id"].startswith("sub:") else "job:" + j["id"]


def take_untold(run_dir):
    """The ended jobs and subs not told yet, marked as told; and the number of running jobs."""
    all_jobs = jobs(run_dir)
    ended = [j for j in all_jobs if j["state"] == "ended"] + subs(run_dir)
    running = sum(1 for j in all_jobs if j["state"] == "running")
    if not ended:
        return [], running
    with open(os.path.join(run_dir, "jobs-told"), "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        told = set(f.read().split("\n"))
        new = [j for j in ended if key(j) not in told]
        if new:
            f.write("".join(key(j) + "\n" for j in new))
            f.flush()
    return new, running


def describe(j):
    return f"{j['name']} exit {j['exit']} ({duration(j['seconds'])})"


def meter_text(run_dir=None):
    """" | ended: ... | running: N" for the meter, or "" with no FHC_RUN_DIR, no jobs or nothing to say. Never
    raises (the meter must not fail)."""
    run_dir = run_dir if run_dir is not None else os.environ.get("FHC_RUN_DIR")
    if not run_dir or not os.path.isdir(run_dir):
        return ""
    try:
        new, running = take_untold(run_dir)
    except Exception:
        return ""
    text = "".join(" | ended: " + describe(j) for j in new)
    return text + (f" | running: {running}" if running else "")


def short(cmd):
    s = cmd[0] if len(cmd) == 1 else shlex.join(cmd)
    s = " ".join(s.split())
    return s if len(s) <= NAME_MAX else s[:NAME_MAX - 3] + "..."


def start(run_dir, argv):
    name = log = None
    while argv and argv[0] in ("--name", "--log"):
        if len(argv) < 2:
            raise SystemExit(f"fhc job start: {argv[0]} needs a value")
        if argv[0] == "--name":
            name = argv[1]
        else:
            log = argv[1]
        argv = argv[2:]
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        print("usage: fhc job start [--name NAME] [--log FILE] -- CMD [ARG...]   (one CMD argument runs with bash -c)",
              file=sys.stderr)
        return 2
    path = os.path.join(run_dir, "jobs.jsonl")
    with open(path, "a", encoding="utf-8") as f:   # the id: under a lock, so two starts never share one
        fcntl.flock(f, fcntl.LOCK_EX)
        jid = str(1 + sum(1 for r in rows(path) if r.get("event") == "start"))
        log = os.path.abspath(log or os.path.join(run_dir, f"job-{jid}.log"))
        cmd = ["bash", "-c", argv[0]] if len(argv) == 1 else argv
        row = {"event": "start", "id": jid, "name": name or short(argv), "cmd": cmd, "log": log, "t": time.time()}
        with open(log, "ab") as out, open(os.devnull, "rb") as nul:
            # Its own session, stdin from /dev/null, output to the log: nothing ties it to the Bash tool call,
            # which returns at once.
            p = subprocess.Popen([sys.executable, os.path.abspath(__file__), "_supervise", run_dir, jid, "--"] + cmd,
                                 stdin=nul, stdout=out, stderr=out, start_new_session=True, close_fds=True)
        row.update(pid=p.pid, pid_start=proc_start(p.pid))
        f.write(json.dumps(row) + "\n")
    print(f"fhc job {jid} started: {row['name']} (pid {p.pid}, log {log}). The [harness] line says when it ends; "
          f"`fhc --wait` waits for it.")
    return 0


def supervise(run_dir, jid, cmd):
    def stop(signum, frame):   # pass a stop on to the command
        if child:
            try:
                child.send_signal(signum)
            except OSError:
                pass
    child = None
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, stop)
    try:
        child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL)
        while True:
            try:
                rc = child.wait()
                break
            except InterruptedError:
                continue
    except OSError as e:
        print(f"fhc job: could not start {cmd!r}: {e}", file=sys.stderr)
        rc = 127
    if rc < 0:
        rc = 128 - rc
    append(os.path.join(run_dir, "jobs.jsonl"), {"event": "end", "id": jid, "exit": rc, "t": time.time()})
    return 0


def wait(run_dir, seconds, step=0.25):
    deadline = time.time() + seconds
    while True:
        new, running = take_untold(run_dir)
        if new:
            for j in new:
                print(f"ended: {describe(j)}" + (f", log {j['log']}" if j.get("log") else ""))
            if running:
                print(f"still running: {running}")
            return 0
        if not running:
            print("fhc --wait: nothing to wait for: no tracked job is running (only jobs started with "
                  "`fhc job start` and fhc-sub sub-sessions are tracked)")
            return 0
        if time.time() >= deadline:
            print(f"fhc --wait: nothing ended in {seconds:g} s; still running: {running}")
            return 0
        time.sleep(step)


def list_jobs(run_dir):
    js = jobs(run_dir)
    if not js:
        print("no jobs (only jobs started with `fhc job start` are tracked)")
    for j in js:
        state = "running" if j["state"] == "running" else f"exit {j['exit']}"
        print(f"{j['id']}\t{state}\t{duration(j['seconds'])}\t{j['name']}\t{j['log']}")
    return 0


def main(argv):
    if argv[:1] == ["_supervise"]:
        return supervise(argv[1], argv[2], argv[4:])
    run_dir = os.environ.get("FHC_RUN_DIR")
    if not run_dir or not os.path.isdir(run_dir):
        what = "fhc --wait" if argv[:1] == ["--wait"] else "fhc job"
        print(f"{what}: only works inside an fhc session (FHC_RUN_DIR is not set or not a directory)",
              file=sys.stderr)
        return 2
    if argv[:1] == ["--wait"]:
        if len(argv) > 2:
            print("usage: fhc --wait [SECONDS]", file=sys.stderr)
            return 2
        try:
            seconds = float(argv[1]) if len(argv) == 2 else WAIT_DEFAULT
            if not seconds >= 0:
                raise ValueError
        except ValueError:
            print(f"fhc --wait: SECONDS must be a number of seconds, not {argv[1]!r}", file=sys.stderr)
            return 2
        if seconds > WAIT_MAX:
            print(f"fhc --wait: {seconds:g} s is more than the cap; waiting at most {WAIT_MAX} s", file=sys.stderr)
            seconds = WAIT_MAX
        return wait(run_dir, seconds)
    if argv[:2] == ["job", "start"]:
        return start(run_dir, argv[2:])
    if argv[:2] == ["job", "list"]:
        return list_jobs(run_dir)
    print("usage: fhc job start [--name NAME] [--log FILE] -- CMD...  |  fhc job list  |  fhc --wait [SECONDS]",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
