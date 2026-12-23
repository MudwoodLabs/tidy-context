"""HTTP with a deadline for the whole exchange, and a tier's model server: is it up, is it busy, start and stop.
Also the gate, a command run the same way as start."""
import contextlib
import http.client
import json
import os
import signal
import socket
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit

STOP_TIMEOUT, STOP_WAIT = 300, 30


class NoReply(Exception):
    """No complete reply: "refused" (nothing listens there), "timeout", or "lost"."""

    def __init__(self, kind, text):
        super().__init__(text)
        self.kind = kind


def exchange(method, url, body=None, seconds=5, limit=5_000_000):
    """(status, body). `seconds` is for everything together: a peer that trickles bytes gets no extra time. Uses no
    proxy, whatever the environment says."""
    end = time.monotonic() + seconds
    u = urlsplit(url)
    kind = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn, timer, expired = kind(u.hostname, u.port, timeout=max(seconds, 0.001)), None, threading.Event()
    try:
        try:
            conn.connect()
        except ConnectionRefusedError as e:
            raise NoReply("refused", str(e))
        sock = conn.sock

        def cut():
            expired.set()
            try:
                sock.shutdown(socket.SHUT_RDWR)          # wakes the read below
            except OSError:
                pass

        timer = threading.Timer(max(end - time.monotonic(), 0), cut)
        timer.daemon = True
        timer.start()
        conn.request(method, u.path or "/", body, {"Content-Type": "application/json", "Connection": "close"})
        r = conn.getresponse()
        data = r.read(limit)
        if expired.is_set():
            raise NoReply("timeout", "no complete reply in time")
        if r.length and len(data) < limit:
            raise NoReply("lost", "the connection closed in the middle of the reply")
        return r.status, data
    except (OSError, http.client.HTTPException) as e:
        late = expired.is_set() or isinstance(e, TimeoutError)
        raise NoReply("timeout" if late else "lost", "no complete reply in time" if late else repr(e))
    finally:
        if timer:
            timer.cancel()
        conn.close()


def health(url, seconds=5):
    """"up"; "down" when the connection is refused; else what happened. Only "down" says that no server is there."""
    try:
        status, _ = exchange("GET", url + "/health", seconds=seconds)
        return "up" if status == 200 else f"health answered HTTP {status}"
    except NoReply as e:
        return {"refused": "down", "timeout": "health timed out"}.get(e.kind, f"health failed: {e}")


def busy(url):
    """True when /slots lists a slot that is processing. A server without /slots counts as not busy."""
    try:
        slots = json.loads(exchange("GET", url + "/slots")[1])
        return any(isinstance(s, dict) and s.get("is_processing") for s in slots)
    except (NoReply, ValueError, TypeError, RecursionError):
        return False


def shell(cmd, timeout, out, check=lambda: None, env=None):
    """Exit code of `cmd`, None on timeout, when its whole process group is killed. Output goes to the file `out`, so a
    server it leaves running can hold it. It runs outside the sandbox, so from / and not from a folder that may hold
    someone else's files.

    No signal handler may raise in here: one that does inside Popen() leaves the command running, and inside Popen's
    wait or poll it can leave Popen's lock held, so that the next wait() never returns. A caller with such handlers
    holds them back (ladder.Signals.deferred) and passes `check`, which raises a waiting signal between two polls."""
    p = subprocess.Popen(["bash", "-c", cmd], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                         start_new_session=True, cwd="/", env=env)
    try:
        end = time.monotonic() + timeout
        while p.poll() is None and time.monotonic() < end:
            check()
            time.sleep(0.02)
        return p.poll()
    finally:
        if p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait()


def gate(cmd, timeout, worktree, check=lambda: None):
    """None when the config's gate command allows the run (exit 0), else why not, on one line. The command finds
    `worktree`, a real path the caller has resolved, in FHC_LOCAL_WORKTREE. `check` as for shell()."""
    try:
        env = dict(os.environ, FHC_LOCAL_WORKTREE=worktree)
        with tempfile.TemporaryFile() as out:
            rc = shell(cmd, timeout, out, check, env)
            if rc == 0:
                return None
            out.seek(0)
            said = one_line(out.read(2000).decode("utf-8", "replace"))
    except (OSError, ValueError) as e:
        return f"the gate could not be started: {one_line(str(e))}"
    why = f"the gate did not finish within {timeout} s" if rc is None else f"the gate refused, exit {rc}"
    return f"{why}: {said}" if said else why


def one_line(text):
    """The first line of `text`, without control characters, at most 200 characters."""
    line = (text.strip().splitlines() or [""])[0]
    line = "".join(c if c.isprintable() else " " for c in line).strip()
    return line if len(line) <= 200 else line[:200] + "..."


class Server:
    def __init__(self, tier, log, signals=None):
        """`signals`: the run's ladder.Signals, which wait while the start or stop command runs."""
        self.tier, self.log, self.started, self.note, self.signals = tier, log, False, None, signals

    def _tail(self):
        try:
            with open(self.log, "rb") as f:
                f.seek(max(os.path.getsize(self.log) - 2000, 0))
                return f.read(2000).decode("utf-8", "replace")
        except OSError:
            return ""

    def _shell(self, cmd, timeout, interruptible):
        """shell() into the log. A signal that comes while it runs is raised after the command is dead: at once when
        `interruptible`, else when the command has ended by itself or timed out."""
        with open(self.log, "ab") as out, self.signals.deferred() if self.signals else contextlib.nullcontext():
            check = self.signals.check if interruptible and self.signals else lambda: None
            return shell(cmd, timeout, out, check)

    def ready(self):
        """None when the server can be used, else why not."""
        url = self.tier["url"]
        state = health(url)
        if state == "up":
            return "busy (a slot is processing)" if busy(url) else None
        if state != "down":
            return f"server not usable: {state}"
        if not self.tier["start"]:
            return "server down and no start command"
        end = time.time() + self.tier["start_timeout"]
        self.started = True          # from here on a signal or a timeout must stop what was begun
        rc = self._shell(self.tier["start"], self.tier["start_timeout"], True)
        if rc is None:
            return f"start command timed out: {self._tail()}"
        if rc != 0:
            self.started = False     # it says it did not start: whatever is there is not ours to stop
            state = health(url)
            if state != "down":
                self.note = (f"{self.tier['name']}: the start command failed, but {url} now answers ({state}); "
                             "it was not stopped")
            return f"start command failed (exit {rc}): {self._tail()}"
        while (left := end - time.time()) > 0:
            if health(url, min(left, 5)) == "up":
                return None
            time.sleep(0.2)
        return f"server not healthy within {self.tier['start_timeout']} s of starting: {self._tail()}"

    def stop(self):
        """Stop the server if this run started it. None, or what went wrong."""
        if not self.started:
            return self.note
        self.started = False
        name = self.tier["name"]
        if not self.tier["stop"]:
            return f"{name}: started by this run, but there is no stop command"
        rc = self._shell(self.tier["stop"], STOP_TIMEOUT, False)
        if rc != 0:
            return f"{name}: stop command {'timed out' if rc is None else f'exit {rc}'}"
        end = time.time() + STOP_WAIT
        while (state := health(self.tier["url"])) != "down":
            if time.time() >= end:
                return f"{name}: the stop command exited 0, but the server is not down after {STOP_WAIT} s: {state}"
            time.sleep(0.2)
        return None
