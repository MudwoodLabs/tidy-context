"""A tier's model server: is it up, is it busy, and start/stop when this run has to."""
import json
import os
import signal
import subprocess
import time
import urllib.error
import urllib.request

STOP_TIMEOUT = 300


def opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))     # proxy environment variables are ignored


def health(url):
    """"up", "down" (nothing answers), or what a server that is there answered instead."""
    try:
        with opener().open(url + "/health", timeout=5) as r:
            return "up" if r.status == 200 else f"health answered HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return f"health answered HTTP {e.code}"
    except urllib.error.URLError as e:
        return "health timed out" if isinstance(e.reason, TimeoutError) else "down"
    except TimeoutError:
        return "health timed out"
    except Exception:
        return "down"


def busy(url):
    """True when /slots lists a slot that is processing. A server without /slots counts as not busy."""
    try:
        with opener().open(url + "/slots", timeout=5) as r:
            slots = json.loads(r.read(5_000_000))
        return any(isinstance(s, dict) and s.get("is_processing") for s in slots)
    except Exception:
        return False


class Server:
    def __init__(self, tier, log):
        self.tier, self.log, self.started = tier, log, False

    def _tail(self):
        try:
            with open(self.log, "rb") as f:
                return f.read()[-2000:].decode("utf-8", "replace")
        except OSError:
            return ""

    def _shell(self, cmd, timeout):
        """Exit code of `cmd`, None on timeout. Output goes to the log, so a server it leaves running can hold it."""
        with open(self.log, "ab") as out:
            p = subprocess.Popen(["bash", "-c", cmd], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                 start_new_session=True)
            try:
                return p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                return None
            finally:
                if p.poll() is None:
                    try:
                        os.killpg(p.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    p.wait()

    def ready(self):
        """None when the server can be used, else why not."""
        state = health(self.tier["url"])
        if state == "up":
            return "busy (a slot is processing)" if busy(self.tier["url"]) else None
        if state != "down":
            return f"server not usable: {state}"
        if not self.tier["start"]:
            return "server down and no start command"
        end = time.time() + self.tier["start_timeout"]
        self.started = True          # from here on a signal or a timeout must stop what was begun
        rc = self._shell(self.tier["start"], self.tier["start_timeout"])
        if rc is None:
            return f"start command timed out: {self._tail()}"
        if rc != 0:
            self.started = False     # it says it did not start: whatever is there is not ours to stop
            return f"start command failed (exit {rc}): {self._tail()}"
        while time.time() < end:
            if health(self.tier["url"]) == "up":
                return None
            time.sleep(0.2)
        return f"server not healthy within {self.tier['start_timeout']} s of starting: {self._tail()}"

    def stop(self):
        """Stop the server if this run started it. None, or what went wrong."""
        if not self.started:
            return None
        self.started = False
        if not self.tier["stop"]:
            return f"{self.tier['name']}: started by this run, but there is no stop command"
        rc = self._shell(self.tier["stop"], STOP_TIMEOUT)
        return None if rc == 0 else f"{self.tier['name']}: stop command {'timed out' if rc is None else f'exit {rc}'}"
