"""tools/fhc-local against a fake llama-server on 127.0.0.1 and real linked git worktrees.

The ladder tests run twice: with an unisolated stand-in for the sandbox (so they run where bubblewrap cannot, as on
some CI machines) and with the real one. The stand-in is passed to local_first.cli.main by a small driver written
here; nothing on the command line, in the environment or in the config can ask for it. With FHC_REQUIRE_BWRAP=1 (set
by the CI workflow on Linux) a bubblewrap that does not work is a failure, not a skip."""
import fcntl
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
TOOLS = os.path.join(ROOT, "tools")
LOCAL = os.path.join(TOOLS, "fhc-local")
sys.path.insert(0, TOOLS)
from local_first import agent, changes, config, sandbox as sandbox_mod, server as server_mod  # noqa: E402
from local_first.filetools import Tools  # noqa: E402
from local_first.sandbox import BwrapSandbox, run_captured  # noqa: E402
from local_first.worktree import Worktree  # noqa: E402


def bwrap_problem():
    if not shutil.which("bwrap"):
        return "bwrap is not installed"
    d = tempfile.mkdtemp()
    try:
        return BwrapSandbox().probe(d, d, {})
    finally:
        shutil.rmtree(d, True)


BWRAP_PROBLEM = bwrap_problem()

DRIVER = '''
import os, signal, subprocess, sys
sys.path.insert(0, %r)
from local_first import changes, cli, ladder
from local_first.sandbox import BwrapSandbox, run_captured

class Unisolated:                      # TEST ONLY: runs commands on this machine, in the private copy
    def refuse_binds(self, *a): return None
    def probe(self, *a): return None
    def run(self, copy, worktree, cmd, timeout, scratch, repo):
        with open(os.environ["RUNNER_LOG"], "a") as f:
            f.write(repr(cmd) + "\\n")
        return run_captured(["bash", "-c", 'cd "$1" && exec bash -c "$2"', "x", copy, cmd], timeout)

def signal_me():
    os.kill(os.getpid(), signal.SIGTERM)

fault, real_write, real_summary, seen = os.environ.get("FAULT", ""), changes.write_change, cli.summary, []
def write_change(root, *a):
    if fault and root == os.environ["WORKTREE"]:       # the second file written to the user's worktree
        seen.append(root)
        if len(seen) == 2 and fault in ("write-error", "undo-error"):
            raise OSError("planted")
        if len(seen) == 2 and fault == "write-signal":
            signal_me()
    return real_write(root, *a)
def summary(r):
    if fault == "summary-signal":
        signal_me()
    return real_summary(r)
real_put = changes.Originals.put
def put(self, rel, root):
    if fault in ("undo-error", "undo-signal") and root == os.environ["WORKTREE"]:
        if fault == "undo-signal":
            signal_me()
        raise OSError("planted too")
    return real_put(self, rel, root)
changes.write_change, cli.summary, changes.Originals.put = write_change, summary, put

real_replace, replaced = os.replace, []
def replace(src, dst):                 # "write-signal-after": right after the second file is in place
    real_replace(src, dst)
    if fault == "write-signal-after" and str(dst).startswith(os.environ["WORKTREE"] + "/"):
        replaced.append(dst)
        if len(replaced) == 2:
            signal_me()
real_deliver = changes.deliver
def deliver(*a):
    real_deliver(*a)
    if fault == "late-signal":         # everything is written, the last step() is past
        signal_me()
real_remove = changes.remove_tree
def remove_tree(path):
    if fault == "cleanup-signal" and os.path.basename(os.path.dirname(path)) == "local-work":   # the outermost
        signal_me()
    return real_remove(path)
if fault == "undo-signal":
    fault_write = write_change
    def write_change(root, *a):
        if root == os.environ["WORKTREE"]:
            seen.append(root)
            if len(seen) == 2:
                raise OSError("planted")
        return real_write(root, *a)
    changes.write_change = write_change
os.replace, changes.deliver, changes.remove_tree = replace, deliver, remove_tree

real_deferred = ladder.Signals.deferred
def deferred(self):                    # "stop-window-signal": the try body has ended, the stop is not yet held
    if fault == "stop-window-signal" and sys._getframe(1).f_code.co_name == "tiers":
        signal_me()
    return real_deferred(self)
ladder.Signals.deferred = deferred

# HOOK: a real SIGTERM at one exact moment of the command holding "#HOOKED". "fork": after the fork, before Popen()
# returns. "lock:N": right after the Nth time Popen takes its wait lock, before the try that would release it.
hook = os.environ.get("HOOK", "")
def hooked(p):
    return isinstance(p.args, list) and "#HOOKED" in p.args[-1]
class SignalLock:
    def __init__(self, lock, at):
        self.lock, self.at, self.n = lock, at, 0
    def acquire(self, *a):
        got = self.lock.acquire(*a)
        self.n += got
        if got and self.n == self.at:
            signal_me()
        return got
    def release(self):
        self.lock.release()
    def __enter__(self):
        self.acquire()
    def __exit__(self, *a):
        self.release()
real_execute = subprocess.Popen._execute_child
def execute_child(self, *a, **k):
    real_execute(self, *a, **k)
    if hooked(self):
        write_text(os.environ["HOOK_PID"], str(self.pid))
        if hook == "fork":
            signal_me()
        else:
            self._waitpid_lock = SignalLock(self._waitpid_lock, int(hook.split(":")[1]))
def write_text(path, text):
    with open(path, "w") as f:
        f.write(text)
if hook:
    subprocess.Popen._execute_child = execute_child

rc = cli.main(sys.argv[1:], sandbox=Unisolated())
if fault == "exit-signal" and {signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)} != {signal.SIG_IGN}:
    sys.exit(99)                       # a signal during Python's shutdown would replace the exit status
sys.exit(rc)
''' % TOOLS


def call(name, **args):
    return {"tool_calls": [{"id": "c1", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)}}]}


FIX = call("write_file", path="app.txt", content="fixed\n")
BREAK = call("write_file", path="app.txt", content="still broken\n")
DONE = {"content": "done"}


class FakeLlama:
    """Answers each chat request with the next item of `script`: a message dict, or ("http", code),
    ("raw", text), ("drop",), ("trickle",), ("sleep", seconds), ("do", function, message), ("usage", prompt_tokens, message), ("length", message)."""

    def __init__(self, script=(), health=200, slots=None):
        self.script, self.health, self.slots = list(script), health, slots
        self.requests, self.paths = [], []
        self.health_does = None                 # "drop" or "trickle" instead of an answer
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def drop(self):
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)

            def trickle(self):
                self.send_response(200)
                self.send_header("Content-Length", "1000")
                self.end_headers()
                try:
                    for _ in range(100):
                        self.wfile.write(b" ")
                        time.sleep(0.2)
                except OSError:
                    pass
                self.close_connection = True

            def do_GET(self):
                fake.paths.append(self.path)
                if fake.health_does:
                    return getattr(self, fake.health_does)()
                if self.path == "/health":
                    self.reply(fake.health, {})
                elif self.path == "/slots" and fake.slots is not None:
                    self.reply(200, fake.slots)
                else:
                    self.reply(404, {})

            def do_POST(self):
                fake.paths.append(self.path)
                fake.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                item = fake.script.pop(0) if fake.script else DONE
                usage, finish = 100, "stop"
                if isinstance(item, tuple):
                    if item[0] == "http":
                        return self.reply(item[1], {"error": item[2] if len(item) > 2 else "no"})
                    if item[0] == "raw":
                        return self.reply(200, item[1].encode())
                    if item[0] == "drop":
                        return self.drop()
                    if item[0] == "trickle":
                        return self.trickle()
                    if item[0] == "do":
                        item[1]()
                        item = item[2]
                    elif item[0] == "sleep":
                        time.sleep(item[1])
                        item = DONE
                    elif item[0] == "usage":
                        usage, item = item[1], item[2]
                    elif item[0] == "length":
                        finish, item = "length", item[1]
                self.reply(200, {"choices": [{"message": dict(item, role="assistant"), "finish_reason": finish}],
                                 "usage": {"prompt_tokens": usage}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *a: None
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def free_url():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


def read(path):
    with open(path) as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def everything(root):
    """Every file and folder under root but .git: content, mode, inode and modification time."""
    found = {}
    for d, dirs, files in os.walk(root):
        for n in dirs + files + ["."]:
            p = os.path.normpath(os.path.join(d, n))
            rel, st = os.path.relpath(p, root), os.lstat(p)
            if rel == ".git":
                continue
            data = None
            if stat.S_ISLNK(st.st_mode):
                data = os.readlink(p)
            elif stat.S_ISREG(st.st_mode):
                with open(p, "rb") as f:
                    data = f.read()
            found[rel] = (data, st.st_mode, st.st_ino, st.st_mtime_ns)
    return found


class Base(unittest.TestCase):
    sandbox = "fake"

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home, self.main, self.wt, self.out = (os.path.join(self.tmp, n) for n in ("home", "main", "wt", "out"))
        os.makedirs(self.home)
        self.config = os.path.join(self.tmp, "local.json")
        self.lock = os.path.join(self.tmp, "lock")
        self.runner_log = os.path.join(self.tmp, "runner.log")
        self.driver = os.path.join(self.tmp, "driver.py")
        write(self.driver, DRIVER)
        write(os.path.join(self.main, "app.txt"), "broken\n")
        write(os.path.join(self.main, "tests", "t.sh"), "grep -qx fixed app.txt || { echo NOT-FIXED; exit 1; }\n")
        write(os.path.join(self.main, "tests", "data.txt"), "data\n")
        write(os.path.join(self.main, ".gitignore"), "ignored/\n")
        self.git(self.tmp, "init", "-q", self.main)
        self.git(self.main, "add", "-A")
        self.git(self.main, "commit", "-qm", "base")
        self.git(self.main, "worktree", "add", "-q", self.wt)
        write(os.path.join(self.wt, "ignored", "keep.txt"), "mine\n")
        self.head = self.git(self.wt, "rev-parse", "HEAD")
        self.index = self.git(self.wt, "rev-parse", "--git-path", "index").strip()

    def state(self):
        """The worktree and its index, to the byte."""
        with open(self.index, "rb") as f:
            return everything(self.wt), f.read()

    def commit(self, message="more"):
        self.git(self.wt, "add", "-A")
        self.git(self.wt, "commit", "-qm", message)
        self.head = self.git(self.wt, "rev-parse", "HEAD")

    def reset(self):
        self.git(self.wt, "reset", "-q", "--hard")
        self.git(self.wt, "clean", "-fdq")

    def leftovers(self):
        d = os.path.join(self.home, ".cache", "fhc", "local-work")
        return os.listdir(d) if os.path.exists(d) else []

    def git(self, where, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", where, *args],
                              check=True, capture_output=True, text=True).stdout

    def fake(self, *script, **kw):
        f = FakeLlama(script, **kw)
        self.addCleanup(f.close)
        return f

    def tier(self, name, server, **kw):
        return dict({"name": name, "url": getattr(server, "url", server), "ctx": 30000, "max_tokens": 1000,
                     "wall": 60}, **kw)

    def configure(self, *tiers, **top):
        write(self.config, json.dumps(dict({"enabled": True, "tiers": list(tiers)}, **top)))

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("FHC_", "GIT_"))}
        e.update(HOME=self.home, FHC_LOCAL_CONFIG=self.config, FHC_LOCAL_LOCK=self.lock, RUNNER_LOG=self.runner_log,
                 WORKTREE=self.wt)
        e.update(extra)
        return e

    def argv(self, *args, check="sh tests/t.sh", worktree=None):
        head = [sys.executable, self.driver] if self.sandbox == "fake" else [sys.executable, LOCAL]
        return head + ["--check", check, "--worktree", worktree or self.wt, "--out", self.out, *args]

    def run_local(self, *args, task="Make app.txt say fixed.", env=None, **kw):
        r = subprocess.run(self.argv(*args, **kw), input=task, capture_output=True, text=True, errors="replace",
                           env=self.env(**(env or {})), timeout=120)
        path = os.path.join(self.out, "result.json")
        r.result = json.loads(read(path)) if os.path.exists(path) else None
        self.assertEqual(self.leftovers(), [])                # whatever happened, the private copies are gone
        return r

    def assert_untouched(self, before):
        self.assertEqual(self.state(), before)
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), "")
        self.assertEqual(self.git(self.wt, "rev-parse", "HEAD"), self.head)


class OffAndConfigTests(Base):
    def cli(self, *args, **env):
        return subprocess.run([sys.executable, LOCAL, *args], input="task", capture_output=True, text=True,
                              env=self.env(**env), cwd=self.wt, timeout=60)

    def test_off_by_default_without_a_config_file(self):
        for args in (["--check", "false"], []):
            r = self.cli(*args)
            self.assertEqual(r.returncode, 3, r.stderr)
            self.assertIn("LOCAL: off", r.stdout)
        r = self.cli("--status")
        self.assertEqual((r.returncode, r.stdout.split(":")[0]), (0, "off"))
        self.assertEqual(self.cli("--check", "false", FHC_LOCAL="1").returncode, 3)   # still needs a config file
        self.assertFalse(os.path.exists(os.path.join(self.home, ".cache")))

    def test_enabled_and_the_override(self):
        server = self.fake()
        for enabled, override, want in ((None, None, "off"), (False, None, "off"), (True, None, "on"),
                                        (True, "0", "off"), (False, "1", "on")):
            top = {} if enabled is None else {"enabled": enabled}
            write(self.config, json.dumps(dict(top, tiers=[self.tier("model-a", server)])))
            r = self.cli("--status", **({"FHC_LOCAL": override} if override else {}))
            self.assertEqual((r.returncode, r.stdout.split(":")[0]), (0, want), (enabled, override, r.stderr))
            self.assertIn("model-a", r.stdout)
            if want == "off":
                run = self.cli("--check", "false", **({"FHC_LOCAL": override} if override else {}))
                self.assertEqual(run.returncode, 3)
        self.assertEqual(server.paths, [])

    def test_bad_config_is_refused_with_the_reason(self):
        good = {"name": "model-a", "url": "http://127.0.0.1:1", "ctx": 30000}
        for cfg, word in (({"enabled": "yes"}, "enabled"), ({"enabld": True}, "enabld"),
                          ({"tiers": [dict(good, tires=2)]}, "tires"), ({"tiers": [dict(good, ctx="8k")]}, "ctx"),
                          ({"tiers": [dict(good, tries=True)]}, "tries"), ({"tiers": [dict(good, tries=0)]}, "tries"),
                          ({"tiers": [{"name": "a"}]}, "url"), ({"tiers": [good, good]}, "same name"),
                          ({"repos": [{"path": "/x", "ro_bind": []}]}, "ro_bind"),
                          ({"repos": [{"path": "/x", "env": {"A": 1}}]}, "env"), ({"enabled": True}, "no tiers"),
                          ({"tiers": [dict(good, url="http://127.0.0.1:x")]}, "url")):
            write(self.config, json.dumps(cfg))
            r = self.cli("--status")
            self.assertEqual(r.returncode, 2, (cfg, r.stdout))
            self.assertIn(word, r.stderr)
        write(self.config, "{not json")
        self.assertEqual(self.cli("--status").returncode, 2)
        self.assertEqual(self.cli("--check", "false").returncode, 2)
        r = self.cli("--check", "false", FHC_LOCAL="0")              # off is off, whatever the file holds
        self.assertEqual((r.returncode, "FHC_LOCAL=0" in r.stdout), (3, True), r.stderr)

    def test_no_option_selects_another_runner(self):
        self.configure(self.tier("model-a", free_url()))
        self.assertEqual(self.cli("--check", "false", "--sandbox", "none").returncode, 2)


class GateTests(Base):
    """The config's "gate": a command that says whether local models may be used now."""

    def setUp(self):
        super().setUp()
        self.ran = os.path.join(self.tmp, "gate-ran")

    def cli(self, *args, **env):
        return subprocess.run([sys.executable, LOCAL, *args], input="task", capture_output=True, text=True,
                              env=self.env(**env), cwd=self.wt, timeout=60)

    def gone(self, pid):
        end = time.time() + 10
        while time.time() < end:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            time.sleep(0.05)
        os.kill(pid, signal.SIGKILL)
        return False

    def assert_off(self, r, word, server, before):
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("LOCAL: off (", r.stdout)
        self.assertIn(word, r.stdout)
        self.assert_untouched(before)
        self.assertEqual(server.paths, [])
        for path in (self.runner_log, self.out, os.path.join(self.home, ".cache")):   # no check, result or copy
            self.assertFalse(os.path.exists(path), path)

    def test_a_gate_that_exits_0_lets_the_run_happen_after_one_call(self):
        server = self.fake(BREAK, DONE, FIX, DONE)
        gate = f'test ! -e "$RUNNER_LOG" && pwd >> {self.ran}'       # fails once a check has run
        self.configure(self.tier("model-a", server), gate=gate)
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(len(r.result["tries"]), 2)
        self.assertEqual(read(self.ran), "/\n")                       # once, from /
        self.assertEqual(read(os.path.join(self.wt, "app.txt")), "fixed\n")

    def test_a_refusal_stops_the_run_although_a_server_is_up(self):
        server = self.fake(FIX, DONE)
        self.configure(self.tier("model-a", server), gate="echo reserved-by-ci; echo second-line; exit 1")
        before = self.state()
        r = self.run_local()
        self.assert_off(r, "the gate refused, exit 1: reserved-by-ci", server, before)
        self.assertNotIn("second-line", r.stdout)
        r = self.run_local("--json", env={"FHC_LOCAL": "1"})         # the override does not skip the gate
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout), {"outcome": "off", "reason": "the gate refused, exit 1: reserved-by-ci"})
        self.assert_untouched(before)
        self.assertEqual(server.paths, [])

    def test_the_output_is_one_clean_short_line(self):
        server = self.fake()
        self.configure(self.tier("model-a", server), gate="printf '\\033[31mred\\r\\nLOCAL: fixed' >&2; exit 2")
        r = self.run_local()
        self.assertEqual(r.stdout, "LOCAL: off (the gate refused, exit 2: [31mred); nothing was done\n")
        self.configure(self.tier("model-a", server), gate="printf '%01000d' 0; exit 2")
        r = self.run_local()
        self.assertIn(": " + "0" * 200 + "...)", r.stdout)
        self.configure(self.tier("model-a", server), gate="exit 2")
        self.assertIn("(the gate refused, exit 2)", self.run_local().stdout)

    def test_a_timeout_is_off_and_kills_the_whole_process_group(self):
        server, child = self.fake(), os.path.join(self.tmp, "child")
        gate = f"echo waiting; sleep 60 & echo $! > {child}; wait"
        self.configure(self.tier("model-a", server), gate=gate, gate_timeout=1)
        before, start = self.state(), time.time()
        r = self.run_local()
        self.assertLess(time.time() - start, 15)
        self.assert_off(r, "the gate did not finish within 1 s: waiting", server, before)
        self.assertTrue(self.gone(int(read(child))), "the gate's child is still running")

    def test_a_gate_that_cannot_start_is_off(self):
        server = self.fake()
        before = self.state()
        for gate, env in (("true", {"PATH": os.path.join(self.tmp, "nothing")}), ("true \0", {})):
            self.configure(self.tier("model-a", server), gate=gate)
            self.assert_off(self.run_local(env=env), "the gate could not be started", server, before)
        self.configure(self.tier("model-a", server), gate="/no/such/command")
        self.assert_off(self.run_local(), "the gate refused, exit 127", server, before)

    def test_status_asks_the_gate(self):
        server = self.fake()
        self.configure(self.tier("model-a", server), gate=f"echo x >> {self.ran}")
        r = self.cli("--status")
        self.assertEqual((r.returncode, r.stdout.split(":")[0]), (0, "on"), r.stderr)
        self.assertEqual(read(self.ran), "x\n")
        self.configure(self.tier("model-a", server), gate="echo switched-off; exit 5")
        for env in ({}, {"FHC_LOCAL": "1"}):
            r = self.cli("--status", **env)
            self.assertEqual((r.returncode, r.stdout),
                             (0, "off: the gate refused, exit 5: switched-off; tiers: model-a\n"), r.stderr)
        self.assertEqual(server.paths, [])

    def test_the_gate_is_not_run_when_local_first_is_off(self):
        tier = self.tier("model-a", free_url())
        for top, env in (({}, {"FHC_LOCAL": "0"}), ({"enabled": False}, {})):
            self.configure(tier, gate=f"echo x >> {self.ran}", **top)
            self.assertEqual(self.cli("--status", **env).stdout.split(":")[0], "off")
            self.assertEqual(self.cli("--check", "false", **env).returncode, 3)
            self.assertFalse(os.path.exists(self.ran))

    def test_a_signal_while_the_gate_runs_kills_its_group(self):
        child = os.path.join(self.tmp, "child")
        self.configure(self.tier("model-a", free_url()), gate=f"sleep 60 & echo $! > {child}.new; "
                       f"mv {child}.new {child}; wait")
        for args in (["--status"], ["--check", "false"]):
            for sig in (signal.SIGTERM, signal.SIGINT):
                with self.subTest(args=args[0], sig=sig.name):
                    p = subprocess.Popen([sys.executable, LOCAL, *args], stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env(),
                                         cwd=self.wt)
                    self.addCleanup(lambda p=p: p.poll() is None and p.kill())
                    end = time.time() + 15
                    while not os.path.exists(child) and time.time() < end and p.poll() is None:
                        time.sleep(0.05)
                    self.assertTrue(os.path.exists(child), "the gate never started")
                    p.send_signal(sig)
                    out, err = p.communicate(timeout=15)
                    self.assertEqual(p.returncode, 4, out + err)
                    self.assertIn("interrupted", out)
                    self.assertTrue(self.gone(int(read(child))), "the gate's child is still running")
                    os.unlink(child)

    def hooked(self, hook, *args, timeout=20):
        """fhc-local in the test driver, with a SIGTERM at the moment `hook` of the #HOOKED command."""
        pid = os.path.join(self.tmp, "hooked-pid")
        if os.path.exists(pid):
            os.unlink(pid)

        def kill_group():
            if os.path.exists(pid):
                try:
                    os.killpg(int(read(pid)), signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.addCleanup(kill_group)
        try:
            r = subprocess.run([sys.executable, self.driver, *args], input="task", capture_output=True, text=True,
                               env=self.env(HOOK=hook, HOOK_PID=pid), cwd=self.wt, timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_group()
            self.fail(f"fhc-local hung ({hook})")
        self.assertTrue(os.path.exists(pid), "the hooked command never ran")
        end = time.time() + 10
        while time.time() < end:                 # killed members stay until whoever adopted them reaps them
            try:
                os.killpg(int(read(pid)), 0)
            except ProcessLookupError:
                return r
            time.sleep(0.05)
        kill_group()
        self.fail(f"the command's process group is still alive ({hook})")

    HOOKS = ("fork", "lock:1", "lock:2", "lock:3")

    def test_a_signal_inside_popen_neither_hangs_nor_leaves_the_gate(self):
        self.configure(self.tier("model-a", free_url()), gate="sleep 60 & wait #HOOKED")
        for hook in self.HOOKS:
            with self.subTest(hook=hook):
                r = self.hooked(hook, "--status")
                self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
                self.assertIn("interrupted (signal 15) while the gate ran", r.stdout)

    def test_a_signal_inside_popen_neither_hangs_nor_leaves_the_start_command(self):
        stopped = os.path.join(self.tmp, "stopped")
        self.configure(self.tier("model-a", free_url(), start="sleep 60 & wait #HOOKED", stop=f"touch {stopped}"))
        for hook in self.HOOKS:
            with self.subTest(hook=hook):
                r = self.hooked(hook, "--check", "sh tests/t.sh", "--worktree", self.wt, "--out", self.out)
                self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
                self.assertIn("interrupted", r.stdout)
                self.assertTrue(os.path.exists(stopped), "the stop command did not run")
                os.unlink(stopped)

    def test_a_signal_inside_popen_lets_the_stop_command_finish(self):
        stopped = os.path.join(self.tmp, "stopped")
        self.configure(self.tier("model-a", free_url(), start="true", start_timeout=1,
                                 stop=f"sleep 0.3; touch {stopped} #HOOKED"))
        for hook in self.HOOKS:
            with self.subTest(hook=hook):
                r = self.hooked(hook, "--check", "sh tests/t.sh", "--worktree", self.wt, "--out", self.out)
                self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
                self.assertIn("interrupted", r.stdout)
                self.assertTrue(os.path.exists(stopped), "the stop command was cut short")
                os.unlink(stopped)

    def test_a_signal_just_as_clean_up_begins_still_stops_the_server(self):
        stopped = os.path.join(self.tmp, "stopped")
        self.configure(self.tier("model-a", free_url(), start="true", start_timeout=1,
                                 stop=f"echo x >> {stopped}; exit 7"))
        r = self.run_local(env={"FAULT": "stop-window-signal"})
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertEqual(read(stopped), "x\n")
        self.assertEqual((r.result["outcome"], r.result["reason"]), ("interrupted", "signal 15"))
        self.assertEqual(r.result["stop_problems"], ["model-a: stop command exit 7"])

    def test_the_run_uses_the_folder_the_gate_was_asked_about(self):
        link = os.path.join(self.tmp, "link")
        os.symlink(self.wt, link)
        server = self.fake(FIX, DONE)          # the gate points the link elsewhere while it runs
        self.configure(self.tier("model-a", server), gate=f"ln -sfn {self.main} {link}")
        r = self.run_local(worktree=link)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(os.readlink(link), self.main)
        self.assertEqual(read(os.path.join(self.wt, "app.txt")), "fixed\n")

    def test_a_deleted_current_folder_is_no_traceback(self):
        gone = os.path.join(self.tmp, "gone")
        tier = self.tier("model-a", free_url())
        for top, args, code, said in (
                ({}, ["--check", "false"], 2, "LOCAL: refused: cannot resolve the worktree"),
                ({}, ["--status"], 0, "on: "),
                ({"gate": f"touch {self.ran}"}, ["--check", "false"], 3, "off (cannot resolve the worktree"),
                ({"gate": f"touch {self.ran}"}, ["--status"], 0, "off: cannot resolve the worktree")):
            with self.subTest(args=args, gate="gate" in top):
                self.configure(tier, **top)
                os.mkdir(gone)
                r = subprocess.run(["bash", "-c", 'cd "$1" && rmdir "$1" && shift && exec "$@"', "x", gone,
                                    sys.executable, LOCAL, *args], input="task", capture_output=True, text=True,
                                   env=self.env(), timeout=60)
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
                self.assertIn(said, r.stdout + r.stderr)
                self.assertNotIn("Traceback", r.stderr)
                self.assertFalse(os.path.exists(self.ran))

    def test_an_interrupted_gate_is_reported_as_json(self):
        self.configure(self.tier("model-a", free_url()), gate="sleep 60 #HOOKED")
        for args in (["--status", "--json"], ["--check", "false", "--json"]):
            r = self.hooked("fork", *args)
            self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout), {"outcome": "interrupted", "reason": "signal 15"})

    def test_the_gate_is_told_the_real_worktree_path(self):
        link = os.path.join(self.tmp, "link")
        os.symlink(self.wt, link)
        self.configure(self.tier("model-a", free_url()),
                       gate=f'printf "%s\\n" "$FHC_LOCAL_WORKTREE" >> {self.ran}; exit 1')
        for args, cwd, want in ((["--check", "false", "--worktree", link], self.main, self.wt),
                                (["--check", "false"], self.main, self.main),
                                (["--status", "--worktree", "../link"], self.main, self.wt),
                                (["--status"], link, self.wt)):
            with self.subTest(args=args):
                subprocess.run([sys.executable, LOCAL, *args], input="task", capture_output=True, text=True,
                               env=self.env(FHC_LOCAL_WORKTREE="inherited"), cwd=cwd, timeout=60)
                self.assertEqual(read(self.ran), want + "\n")
                os.unlink(self.ran)

    def test_no_temporary_file_is_off_not_a_crash(self):
        with mock.patch.object(server_mod.tempfile, "TemporaryFile", side_effect=FileNotFoundError("no temp folder")):
            self.assertEqual(server_mod.gate("true", 5, self.wt), "the gate could not be started: no temp folder")

    @unittest.skipUnless(os.path.exists("/dev/full"), "needs /dev/full")
    def test_off_keeps_its_exit_status_when_stdout_cannot_be_written(self):
        self.configure(self.tier("model-a", free_url()), gate="exit 1")
        for args in ([], ["--json"]):
            with open("/dev/full", "w") as full:
                r = subprocess.run([sys.executable, LOCAL, "--check", "false", *args], stdin=subprocess.DEVNULL,
                                   stdout=full, stderr=subprocess.PIPE, text=True, env=self.env(), cwd=self.wt,
                                   timeout=60)
            self.assertEqual(r.returncode, 3, (args, r.stderr))

    def test_bad_gate_settings_are_refused(self):
        tier = self.tier("model-a", free_url())
        for top, word in (({"gate": ""}, "'gate'"), ({"gate": "  "}, "'gate'"), ({"gate": None}, "'gate'"),
                          ({"gate": ["true"]}, "'gate'"), ({"gate_timeout": 0}, "greater than 0"),
                          ({"gate_timeout": -1}, "greater than 0"), ({"gate_timeout": "5"}, "'gate_timeout'"),
                          ({"gate_timeout": True}, "'gate_timeout'"), ({"gates": "true"}, "gates"),
                          ({"gate_timeout": 3601}, "at most 3600"), ({"gate_timeout": 10 ** 400}, "at most 3600"),
                          ({"gate_timeout": float("inf")}, "at most 3600"),
                          ({"gate_timeout": float("nan")}, "at most 3600")):
            self.configure(tier, **top)
            r = self.cli("--status")
            self.assertEqual(r.returncode, 2, (top, r.stdout))
            self.assertIn(word, r.stderr)
        self.configure(tier, gate="true")
        self.assertEqual(config.load(self.env())[0]["gate_timeout"], 20)
        self.configure(tier, gate="true", gate_timeout=3600)
        self.assertEqual(config.load(self.env())[0]["gate_timeout"], 3600)


class LadderTests(Base):
    """Runs with the unisolated stand-in; BwrapLadderTests repeats all of it in the real sandbox."""

    def test_refusals(self):
        server = self.fake()
        self.configure(self.tier("model-a", server))
        cases = [("main checkout", {"worktree": self.main}), ("not the top", {"worktree": self.wt + "/tests"}),
                 ("already passes", {"check": "true"}), ("empty", {"task": "  \n"}),
                 ("inside the worktree", {"args": ["--protect", "../main"]}),
                 ("no such tracked file", {"args": ["--protect", "nope"]}),
                 ("longer than", {"task": "x" * 200_001})]
        for word, kw in cases:
            r = self.run_local(*kw.pop("args", []), **kw)
            self.assertEqual(r.returncode, 2, (word, r.stdout, r.stderr))
            self.assertIn(word, r.stdout + r.stderr)
        write(os.path.join(self.wt, "new.txt"), "x")
        r = self.run_local()
        self.assertEqual(r.returncode, 2)
        self.assertIn("not clean", r.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.wt, "new.txt")))     # a refusal removes nothing
        os.unlink(os.path.join(self.wt, "new.txt"))
        self.out = os.path.join(self.wt, "out")
        r = self.run_local()
        self.assertEqual(r.returncode, 2)
        self.assertFalse(os.path.exists(self.out))
        self.assertEqual(server.paths, [])

    def test_submodules_and_nested_repositories_are_refused(self):
        self.configure(self.tier("model-a", free_url()))
        self.git(self.wt, "update-index", "--add", "--cacheinfo", f"160000,{self.head.strip()},sub")
        self.git(self.wt, "commit", "-qm", "a submodule that is not checked out")
        os.mkdir(os.path.join(self.wt, "sub"))
        r = self.run_local()
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("submodule", r.stdout)
        self.git(self.wt, "reset", "-q", "--hard", self.head.strip())
        self.git(self.wt, "init", "-q", os.path.join(self.wt, "tests"))
        r = self.run_local()
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("nested git repository", r.stdout)

    def test_edits_that_git_status_does_not_show_are_refused_and_kept(self):
        self.configure(self.tier("model-a", free_url()))
        for flag in ("skip-worktree", "assume-unchanged"):
            self.git(self.wt, "update-index", f"--{flag}", "app.txt")
            write(os.path.join(self.wt, "app.txt"), "my own edit\n")
            before = self.state()
            r = self.run_local()
            self.assertEqual(r.returncode, 2, r.stdout)
            self.assertIn("skip-worktree or assume-unchanged", r.stdout)
            self.assertEqual(self.state(), before)
            self.git(self.wt, "update-index", f"--no-{flag}", "app.txt")
            self.reset()

    def test_a_home_folder_inside_the_worktree_is_refused(self):
        self.assertIn("home folder", BwrapSandbox().refuse_binds(self.wt, self.main + "/.git", {}, self.wt + "/ignored"))
        self.assertIsNone(BwrapSandbox().refuse_binds(self.wt, self.main + "/.git", {}, self.home))

    def test_first_tier_passes(self):
        a, b = self.fake(FIX, DONE), self.fake()
        self.configure(self.tier("model-a", a), self.tier("model-b", b))
        r = self.run_local(env={"http_proxy": free_url(), "HTTP_PROXY": free_url(), "no_proxy": ""})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith("LOCAL: fixed · model-a · try 1"), r.stdout)
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), " M app.txt\n")
        self.assertEqual(self.git(self.wt, "rev-parse", "HEAD"), self.head)
        res = r.result
        self.assertEqual((res["outcome"], res["tier"], res["try"], res["baseline_exit"]), ("fixed", "model-a", 1, 1))
        row = res["tries"][0]
        self.assertEqual((row["check_exit"], row["tool_calls"], row["prompt_tokens"], row["caps_hit"]), (0, 1, 100, []))
        self.assertIn("+fixed", read(res["diff"]))
        for name in ("diff.patch", "check.log", "transcript.json"):
            self.assertTrue(os.path.exists(os.path.join(self.out, "try-1-model-a", name)), name)
        self.assertEqual(b.paths, [])
        self.assertNotIn("WARNING", r.stdout)
        body = a.requests[0]
        self.assertEqual(body["max_tokens"], 1000)
        self.assertNotIn("temperature", body)
        self.assertNotIn("top_k", body)

    def test_json_output_and_sampling_settings(self):
        a = self.fake(FIX, DONE)
        self.configure(self.tier("model-a", a, temperature=0.5, top_k=7))
        r = self.run_local("--json")
        self.assertEqual(json.loads(r.stdout)["outcome"], "fixed")
        self.assertEqual((a.requests[0]["temperature"], a.requests[0]["top_k"], "top_p" in a.requests[0]),
                         (0.5, 7, False))

    def test_retry_with_feedback_then_second_tier(self):
        a = self.fake(call("write_file", path="extra.txt", content="x"), DONE, BREAK, DONE)
        b = self.fake(FIX, DONE)
        self.configure(self.tier("model-a", a), self.tier("model-b", b))
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([(t["tier"], t["try"], t["check_exit"]) for t in r.result["tries"]],
                         [("model-a", 1, 1), ("model-a", 2, 1), ("model-b", 1, 0)])
        first, retry = a.requests[0]["messages"][0]["content"], a.requests[2]["messages"][0]["content"]
        self.assertNotIn("earlier attempt", first)
        self.assertIn("changes were undone", retry)
        self.assertIn("NOT-FIXED", retry)
        self.assertIn("changes were undone", b.requests[0]["messages"][0]["content"])
        self.assertFalse(os.path.exists(os.path.join(self.wt, "extra.txt")))      # each try starts clean
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), " M app.txt\n")

    def test_all_fail_leaves_the_worktree_as_it_was(self):
        messy = call("run_command", cmd="echo bad > app.txt; rm tests/data.txt; mkdir -p new/deep; echo x > new/deep/f; "
                     "echo '*' > new/.gitignore; echo y > loose.txt; ln -s /etc link; chmod -x tests; "
                     "echo more >> .gitignore; echo hidden.txt >> .gitignore; echo h > hidden.txt")
        a = self.fake(messy, DONE)
        self.configure(self.tier("model-a", a, tries=1))
        os.utime(os.path.join(self.wt, "app.txt"), (1e9, 1e9))      # a plain `git status` would now rewrite the index
        before = self.state()
        r = self.run_local()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(r.result["outcome"], "not_fixed", r.result)
        self.assertEqual(r.result["worktree"], "not written")
        self.assert_untouched(before)

    def test_changes_to_protected_files_are_dropped_before_the_check(self):
        cheat = call("run_command", cmd="echo true > tests/t.sh; chmod +x tests/t.sh; rm tests/data.txt; "
                     "echo z > tests/added.sh")
        a = self.fake(cheat, BREAK, DONE, FIX, cheat, DONE)
        self.configure(self.tier("model-a", a))
        r = self.run_local("--protect", "tests")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.result["tries"][0]["check_exit"], 1)                   # the real test ran
        self.assertEqual(r.result["protected_touched"], ["tests/added.sh", "tests/data.txt", "tests/t.sh"])
        self.assertIn("protected files dropped", r.stdout)
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), " M app.txt\n")

    def test_protected_folder_replaced_by_a_link_is_not_written_through(self):
        outside = os.path.join(self.tmp, "outside")
        write(os.path.join(outside, "t.sh"), "outside\n")
        a = self.fake(call("run_command", cmd=f"rm -r tests; ln -s {outside} tests"), DONE)
        self.configure(self.tier("model-a", a, tries=1))
        before = self.state()
        r = self.run_local("--protect", "tests/t.sh")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(read(os.path.join(outside, "t.sh")), "outside\n")
        self.assertEqual(r.result["protected_touched"], ["tests/t.sh"])
        self.assertIn(["tests", "a symlink out of the tree"], r.result["dropped"])
        self.assert_untouched(before)

    def test_no_change_fails_and_ignored_files_do_not_help_the_check(self):
        flag = call("run_command", cmd="mkdir -p ignored; touch ignored/flag")
        a = self.fake(flag, DONE, flag, BREAK, DONE)
        self.configure(self.tier("model-a", a))
        before = self.state()
        r = self.run_local(check="test -e ignored/flag")       # true in the model's copy, in both tries
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual([(t["check_exit"], t["reason"]) for t in r.result["tries"]],
                         [(None, "no files were changed"), (1, "check failed (exit 1)")])
        self.assertEqual(r.result["ignored_dropped"], 2)
        self.assertIn("repository ignores", r.stdout)
        self.assertIn("1 new files were dropped", a.requests[2]["messages"][0]["content"])
        self.assert_untouched(before)

    def test_what_the_check_writes_is_not_part_of_the_change(self):
        a = self.fake(FIX, DONE)
        self.configure(self.tier("model-a", a))
        r = self.run_local(check="echo junk > junk.txt; sh tests/t.sh")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.wt, "junk.txt")))

    def test_the_check_has_a_time_limit(self):
        a = self.fake(FIX, DONE)
        self.configure(self.tier("model-a", a, tries=1, wall=2))
        start = time.time()
        r = self.run_local(check="sh tests/t.sh && sleep 60")
        self.assertEqual((r.returncode, r.result["tries"][0]["reason"]), (1, "check timed out"), r.stdout + r.stderr)
        self.assertLess(time.time() - start, 30)

    def test_what_passed_is_what_is_delivered(self):
        """A folder with its own `*` .gitignore, as virtualenv makes: the check needs it, so it has to arrive."""
        a = self.fake(call("run_command", cmd="mkdir helper; echo '*' > helper/.gitignore; echo 7 > helper/val"),
                      FIX, DONE)
        self.configure(self.tier("model-a", a))
        check = "sh tests/t.sh && test -e helper/val"
        r = self.run_local(check=check)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(subprocess.run(["bash", "-c", check], cwd=self.wt).returncode, 0)
        self.assertEqual(r.result["dropped"], [["helper/.gitignore", "a git settings file"]])
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), " M app.txt\n?? helper/\n")

    def test_a_folder_that_ignores_itself_survives(self):
        venv = os.path.join(self.wt, ".venv")
        write(os.path.join(venv, ".gitignore"), "*\n")
        write(os.path.join(venv, "lib"), "mine\n")
        before = everything(venv)
        a = self.fake(call("run_command", cmd="rm -rf .venv; mkdir .venv; echo x > .venv/lib; echo y > .venv/new"), BREAK,
                      DONE, FIX, call("run_command", cmd="mkdir .venv; echo y > .venv/new"), DONE)
        self.configure(self.tier("model-a", a))
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(everything(venv), before)
        self.assertEqual(r.result["ignored_dropped"], 3)

    def test_new_files_below_an_ignored_link_are_ignored(self):
        write(os.path.join(self.wt, ".gitignore"), "ignored/\nmods\n")
        self.commit()
        os.symlink(self.home, os.path.join(self.wt, "mods"))
        a = self.fake(call("write_file", path="mods/x", content="x"), FIX, DONE)
        self.configure(self.tier("model-a", a))
        r = self.run_local()
        self.assertEqual((r.returncode, r.result["ignored_dropped"]), (0, 1), r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.home, "x")))

    def test_git_settings_and_repositories_made_by_the_model_run_nothing(self):
        """A filter the user configured must not run the model's file, nor a .git the model made its settings."""
        marker = os.path.join(self.tmp, "pwned")
        self.git(self.main, "config", "filter.x.clean", f"sh clean.sh {marker}")
        a = self.fake(call("run_command", cmd="echo '* filter=x' > .gitattributes; echo 'touch $1; cat' > clean.sh; "
                           f"git init -q sub; git -C sub config core.fsmonitor 'touch {marker}'; echo x > sub/f"),
                      FIX, DONE)
        self.configure(self.tier("model-a", a))
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.result["dropped"], [[".gitattributes", "a git settings file"], ["sub/.git", "a .git entry"]])
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(sorted(os.listdir(self.wt)),
                         [".git", ".gitignore", "app.txt", "clean.sh", "ignored", "sub", "tests"])
        self.assertFalse(os.path.exists(marker))

    def test_odd_files_are_dropped_without_a_hang(self):
        odd = ("mkfifo .gitignore2 pipe tests/.gitattributes; rm .gitignore; mkfifo .gitignore; dd if=/dev/null of=big bs=1 seek=900000000 2>/dev/null; "
               "echo x > git~1; ln -s /etc/passwd leak; ln -s ../../x up; ln -s app.txt fine; ln -s x .gitmodules; "
               "printf '* eol=crlf working-tree-encoding=UTF-16' > .gitattributes; rm -r tests/data.txt; "
               "mkdir -p locked/in; echo x > locked/in/f; chmod 000 locked/in locked; chmod 555 .")
        a = self.fake(FIX, call("run_command", cmd=odd), DONE)
        self.configure(self.tier("model-a", a))
        start = time.time()
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertLess(time.time() - start, 30)
        self.assertEqual({p for p, _ in r.result["dropped"]},
                         {".gitignore", ".gitignore2", "pipe", "tests/.gitattributes", "big", "git~1", "leak", "up",
                          ".gitmodules", ".gitattributes"})
        self.assertEqual(self.git(self.wt, "status", "--porcelain", "-uall").splitlines(),
                         [" M app.txt", " D tests/data.txt", "?? fine", "?? locked/in/f"])

    def test_a_root_without_permissions_is_no_problem(self):
        a = self.fake(call("run_command", cmd="echo x > new; chmod 000 ."), DONE, FIX, DONE)
        self.configure(self.tier("model-a", a))
        r = self.run_local()
        self.assertEqual((r.returncode, r.result["tries"][0]["check_exit"]), (0, 1), r.stdout + r.stderr)

    @unittest.skipIf(sys.platform == "darwin", "the file system refuses such names")
    def test_a_name_that_is_not_utf8_does_not_break_the_report(self):
        a = self.fake(call("run_command", cmd="mkfifo $'p\\xff'; echo x > $'f\\xff'"), FIX, DONE)
        self.configure(self.tier("model-a", a))
        r = self.run_local(env={"PYTHONIOENCODING": "utf-8:strict"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("LOCAL: fixed", r.stdout)
        self.assertTrue(os.path.exists(os.path.join(os.fsencode(self.wt), b"f\xff")))

    def test_a_closed_pipe_does_not_change_the_exit_status(self):
        self.configure(self.tier("model-a", self.fake(FIX, DONE)))
        p = subprocess.Popen(self.argv(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=self.env())
        p.stdout.close()
        p.stdin.write(b"task")
        p.stdin.close()
        err = p.stderr.read()
        p.stderr.close()
        self.assertEqual(p.wait(60), 0, err)

    def test_modes_and_hard_links(self):
        os.chmod(os.path.join(self.wt, "app.txt"), 0o600)
        outside = os.path.join(self.tmp, "outside.txt")
        os.link(os.path.join(self.wt, "app.txt"), outside)
        self.configure(self.tier("model-a", self.fake(FIX, DONE)))
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.wt, "app.txt")).st_mode), 0o600)
        self.assertEqual((read(outside), read(os.path.join(self.wt, "app.txt"))), ("broken\n", "fixed\n"))

    def test_the_users_changes_during_a_run_are_kept(self):
        def edit():
            write(os.path.join(self.wt, "mine.txt"), "mine\n")

        def commit():
            edit()
            self.commit()

        def hide():
            self.git(self.wt, "update-index", "--assume-unchanged", "app.txt")
            write(os.path.join(self.wt, "app.txt"), "mine\n")

        for what in (edit, commit, hide):
            with self.subTest(what=what.__name__):
                a, states = self.fake(), []
                a.script = [FIX, ("do", lambda: (what(), states.append(self.state())), DONE)]
                self.configure(self.tier("model-a", a))
                r = self.run_local()
                self.assertEqual((r.returncode, r.result["outcome"]), (1, "worktree_changed"), r.stdout + r.stderr)
                self.assertEqual(self.state(), states[0])
                self.assertIn(r.result["diff"], r.stdout)
                self.assertIn("+fixed", read(r.result["diff"]))
                self.assertEqual(self.git(self.wt, "rev-parse", "HEAD"), self.head)
                self.git(self.wt, "update-index", "--no-assume-unchanged", "app.txt")
                self.reset()

    def test_server_lost_stops_everything(self):
        for loss in (("http", 503), ("drop",)):
            with self.subTest(loss=loss):
                a, b = self.fake(BREAK, loss), self.fake(FIX, DONE)
                self.configure(self.tier("model-a", a), self.tier("model-b", b))
                before = self.state()
                r = self.run_local()
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(r.result["outcome"], "server_lost", r.result)
                self.assertIn("server lost", r.result["reason"])
                self.assertEqual((b.paths, len(a.requests)), ([], 2))
                self.assert_untouched(before)

    def test_bad_replies_do_not_crash(self):
        for reply in (("raw", "{}"), ("raw", '{"choices": []}'), ("raw", "<html>"), ("raw", '{"choices": [3]}'),
                      ("raw", '{"choices":[{"message":{"tool_calls":[1]}}]}'), ("raw", "[" * 200_000), ("http", 400)):
            with self.subTest(reply=reply):
                a, b = self.fake(reply), self.fake(FIX, DONE)
                self.configure(self.tier("model-a", a, tries=1), self.tier("model-b", b))
                r = self.run_local()
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn(r.result["tries"][0]["caps_hit"], (["bad_response"], ["http_error"]))
                self.reset()

    def test_deeply_nested_arguments_are_an_error_for_the_model(self):
        deep = {"tool_calls": [{"id": "x", "function": {"name": "list_dir", "arguments": '{"path":' + "[" * 100_000}}]}
        a = self.fake(deep, FIX, DONE)
        self.configure(self.tier("model-a", a))
        r = self.run_local()
        self.assertEqual((r.returncode, len(r.result["tries"])), (0, 1), r.stdout + r.stderr)
        self.assertIn("not valid JSON", a.requests[1]["messages"][-1]["content"])

    def test_context_and_tool_caps_end_the_try_and_the_check_still_runs(self):
        a = self.fake(("usage", 29500, FIX), BREAK)
        self.configure(self.tier("model-a", a))
        r = self.run_local()
        self.assertEqual((r.returncode, r.result["tries"][0]["caps_hit"], len(a.requests)), (0, ["ctx"], 1), r.stdout)
        self.reset()
        a = self.fake(FIX, call("list_dir"), BREAK)
        self.configure(self.tier("model-a", a, max_tools=2))
        r = self.run_local()
        self.assertEqual((r.returncode, r.result["tries"][0]["caps_hit"], len(a.requests)), (0, ["tools"], 2), r.stdout)

    def test_wall_cap(self):
        a = self.fake(FIX, ("sleep", 20))
        self.configure(self.tier("model-a", a, wall=2))
        r = self.run_local()
        self.assertEqual((r.returncode, r.result["tries"][0]["caps_hit"]), (0, ["wall"]), r.stdout + r.stderr)

    def test_wall_cap_holds_for_a_trickled_reply_and_an_endless_search(self):
        for last in (("trickle",), call("grep", pattern="^(a+)+$")):
            with self.subTest(last=last):
                write(os.path.join(self.wt, "a.txt"), "a" * 60 + "b\n")
                self.commit()
                self.configure(self.tier("model-a", self.fake(FIX, last), wall=2))
                start = time.time()
                r = self.run_local()
                self.assertEqual((r.returncode, r.result["tries"][0]["caps_hit"]), (0, ["wall"]), r.stdout + r.stderr)
                self.assertLess(time.time() - start, 12)
                self.reset()
                write(os.path.join(self.wt, "more"), last[0] if isinstance(last, tuple) else "")

    def test_truncation_recovery_at_most_three_times(self):
        cut = ("length", {"tool_calls": [{"id": "x", "function": {"name": "write_file", "arguments": '{"path": "a'}}]})
        a = self.fake(cut, ("length", {"content": "thinking"}), ("http", 500, "Failed to parse tool call arguments"),
                      ("length", {"content": "again"}), FIX, DONE)
        self.configure(self.tier("model-a", a, tries=1))
        r = self.run_local()
        self.assertEqual(r.returncode, 1, r.stdout)                       # the 4th cut reply ends the try
        self.assertEqual(len(a.requests), 4)
        last = a.requests[-1]["messages"]
        self.assertEqual(sum("cut off at the reply limit" in str(m.get("content")) and m["role"] == "user"
                             for m in last), 3)
        for m in last:
            for c in m.get("tool_calls") or []:
                json.loads(c["function"]["arguments"])                     # no broken JSON goes back

    def test_unavailable_tiers_are_skipped_and_named(self):
        busy = self.fake(slots=[{"is_processing": False}, {"is_processing": True}])
        loading, ok = self.fake(health=503), self.fake(FIX, DONE, slots=[{"is_processing": False}])
        started = os.path.join(self.tmp, "started")
        self.configure(self.tier("model-a", busy, start=f"touch {started}"), self.tier("model-b", free_url()),
                       self.tier("model-c", loading, start=f"touch {started}"), self.tier("model-d", ok))
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        why = {s["tier"]: s["reason"] for s in r.result["skipped"]}
        self.assertIn("busy", why["model-a"])
        self.assertIn("no start command", why["model-b"])
        self.assertIn("503", why["model-c"])
        self.assertEqual(busy.requests, [])
        self.assertFalse(os.path.exists(started))
        self.reset()
        self.configure(self.tier("model-a", busy))
        r = self.run_local()
        self.assertEqual((r.returncode, r.result["outcome"]), (1, "unavailable"))
        self.assertIn("model-a: busy", r.stdout)

    def test_a_server_that_drops_connections_is_neither_started_nor_stopped(self):
        marker = os.path.join(self.tmp, "ran")
        a = self.fake()
        a.health_does = "drop"
        self.configure(self.tier("model-a", a, start=f"touch {marker}", stop=f"touch {marker}"))
        r = self.run_local()
        self.assertEqual((r.returncode, r.result["outcome"]), (1, "unavailable"), r.stdout + r.stderr)
        self.assertIn("health failed", r.result["skipped"][0]["reason"])
        self.assertFalse(os.path.exists(marker))

    def test_a_held_lock_means_busy(self):
        server = self.fake()
        self.configure(self.tier("model-a", server))
        with open(self.lock, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            r = self.run_local()
        self.assertEqual((r.returncode, r.result["outcome"]), (3, "busy"), r.stdout + r.stderr)
        self.assertEqual(server.paths, [])

    def marks(self, name):
        start, stop = (os.path.join(self.tmp, f"{name}.{w}") for w in ("started", "stopped"))
        return start, stop

    def starting_tier(self, name, port_url, start_extra="", **kw):
        """A tier whose start command brings up a real server on a free port; its stop command kills it."""
        start, stop = self.marks(name)
        server = os.path.join(self.tmp, f"{name}-server.py")
        write(server, "import sys, json\nfrom http.server import *\n"
              "class H(BaseHTTPRequestHandler):\n"
              "    def log_message(self, *a): pass\n"
              "    def go(self, code, body):\n"
              "        d = json.dumps(body).encode(); self.send_response(code)\n"
              "        self.send_header('Content-Length', str(len(d))); self.end_headers(); self.wfile.write(d)\n"
              "    def do_GET(self): self.go(200 if self.path == '/health' else 404, {})\n"
              "    def do_POST(self):\n"
              "        self.rfile.read(int(self.headers['Content-Length']))\n"
              "        self.go(200, {'choices': [{'message': {'content': 'done'}}]})\n"
              "HTTPServer(('127.0.0.1', int(sys.argv[1])), H).serve_forever()\n")
        port = port_url.rsplit(":", 1)[1]
        cmd = f"{sys.executable} {server} {port} & echo $! > {start}{start_extra}"
        kill = f"touch {stop}; kill $(cat {start})"
        self.addCleanup(lambda: os.path.exists(start) and subprocess.run(["bash", "-c", kill], capture_output=True))
        return self.tier(name, port_url, start=cmd, stop=kill, **kw)

    def test_started_servers_are_stopped_before_the_next_tier(self):
        order = os.path.join(self.tmp, "order")
        first = self.starting_tier("model-a", free_url(), tries=1)
        second = self.starting_tier("model-b", free_url(), tries=1)
        for t in (first, second):
            t["start"] = f"echo start {t['name']} >> {order}; {t['start']}"
            t["stop"] = f"echo stop {t['name']} >> {order}; {t['stop']}"
        up = self.fake(FIX, DONE)
        self.configure(first, second, self.tier("model-c", up, stop=f"echo stop model-c >> {order}"))
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(read(order).split("\n")[:-1],
                         ["start model-a", "stop model-a", "start model-b", "stop model-b"])   # never model-c's

    def test_a_failed_start_skips_the_tier_and_a_timed_out_one_is_stopped(self):
        stopped = os.path.join(self.tmp, "stopped")
        ok = self.fake(FIX, DONE)
        self.configure(
            self.tier("model-a", free_url(), start="echo no-gpu; exit 4", stop=f"echo a >> {stopped}"),
            self.tier("model-b", free_url(), start="sleep 30", stop=f"echo b >> {stopped}", start_timeout=1),
            self.tier("model-c", free_url(), start="true", stop=f"echo c >> {stopped}", start_timeout=1),
            self.tier("model-d", ok))
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        why = {s["tier"]: s["reason"] for s in r.result["skipped"]}
        self.assertIn("exit 4", why["model-a"])
        self.assertIn("no-gpu", why["model-a"])
        self.assertIn("timed out", why["model-b"])
        self.assertIn("not healthy", why["model-c"])
        self.assertEqual(read(stopped), "b\nc\n")

    def stop_by_signal(self, sig, tier, ready):
        shutil.rmtree(self.out, True)
        self.configure(tier)
        before = self.state()
        p = subprocess.Popen(self.argv(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env=self.env())
        self.addCleanup(lambda: p.poll() is None and p.kill())
        p.stdin.write("task")
        p.stdin.close()
        end = time.time() + 30
        while not ready() and time.time() < end and p.poll() is None:
            time.sleep(0.05)
        self.assertTrue(ready(), "never got to the point of the signal")
        p.send_signal(sig)
        p.wait(30)
        out, err = p.stdout.read(), p.stderr.read()
        p.stdout.close()
        p.stderr.close()
        self.assertEqual(p.returncode, 4, out + err)
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(json.loads(read(os.path.join(self.out, "result.json")))["outcome"], "interrupted")
        self.assert_untouched(before)

    def test_sigterm_and_sigint_stop_the_started_server_and_restore(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(sig=sig.name):
                a = self.fake(BREAK, ("sleep", 30))          # one file written, then the server hangs
                url, forwarder = free_url(), os.path.join(self.tmp, "forward.py")
                write(forwarder, FORWARD)
                start, stop = self.marks(f"model-{sig.name}")
                tier = self.tier("model-a", url, stop=f"touch {stop}; kill $(cat {start})",
                                 start=f"{sys.executable} {forwarder} {url.rsplit(':', 1)[1]} "
                                       f"{a.url.rsplit(':', 1)[1]} >/dev/null 2>&1 & echo $! > {start}")
                self.addCleanup(subprocess.run, ["bash", "-c", f"kill $(cat {start}) 2>/dev/null"])
                self.stop_by_signal(sig, tier, lambda: len(a.requests) >= 2)
                self.assertTrue(os.path.exists(stop))

    def test_sigterm_during_start_runs_stop(self):
        started, stopped = self.marks("model-a")
        tier = self.tier("model-a", free_url(), start=f"touch {started}; sleep 30", stop=f"touch {stopped}")
        self.stop_by_signal(signal.SIGTERM, tier, lambda: os.path.exists(started))
        self.assertTrue(os.path.exists(stopped))

    def test_sigterm_during_stop_lets_it_finish(self):
        begun, stopped = self.marks("model-a")
        tier = self.tier("model-a", free_url(), start="true", start_timeout=1,
                         stop=f"touch {begun}; sleep 1; touch {stopped}")
        self.stop_by_signal(signal.SIGTERM, tier, lambda: os.path.exists(begun))
        self.assertTrue(os.path.exists(stopped))


FORWARD = """
import socket, sys, threading
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[1]))); s.listen()
def pipe(a, b):
    try:
        while d := a.recv(65536):
            b.sendall(d)
        b.shutdown(socket.SHUT_WR)
    except OSError:
        pass
while True:
    c, _ = s.accept()
    u = socket.create_connection(("127.0.0.1", int(sys.argv[2])))
    threading.Thread(target=pipe, args=(c, u), daemon=True).start()
    threading.Thread(target=pipe, args=(u, c), daemon=True).start()
"""


@unittest.skipIf(BWRAP_PROBLEM, f"needs a working bubblewrap: {BWRAP_PROBLEM}")
class BwrapLadderTests(LadderTests):
    sandbox = "bwrap"

    # This needs the model's commands to reach outside the worktree, which the real sandbox stops.
    def test_protected_folder_replaced_by_a_link_is_not_written_through(self):
        a = self.fake(call("run_command", cmd="rm -r tests; ln -s /etc tests"), DONE)
        self.configure(self.tier("model-a", a, tries=1))
        before = self.state()
        r = self.run_local("--protect", "tests/t.sh")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assert_untouched(before)


class CheckInSandboxTests(Base):
    def test_the_check_goes_through_the_runner(self):
        a = self.fake(FIX, DONE)
        self.configure(self.tier("model-a", a))
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(read(self.runner_log).splitlines(), ["'sh tests/t.sh'"] * 2)    # baseline and try


class FixTests(Base):
    """What a review found, through the command line."""

    def test_files_below_folders_with_git_settings_names_are_not_deleted(self):
        write(os.path.join(self.wt, "tpl", ".gitignore", "Python"), "*.pyc\n")
        write(os.path.join(self.wt, "fx", ".gitattributes", "z"), "z\n")
        self.commit()
        edit = call("write_file", path="fx/.gitattributes/z", content="edited\n")     # an ordinary tracked file
        self.configure(self.tier("model-a", self.fake(edit, FIX, DONE)))
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), " M app.txt\n M fx/.gitattributes/z\n")

    def test_a_file_moved_to_an_ignored_name_stays_and_both_are_named(self):
        move = call("run_command", cmd="mkdir ignored; mv tests/data.txt ignored/data.txt; echo n > ignored/note")
        self.configure(self.tier("model-a", self.fake(move, FIX, DONE)))
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), " M app.txt\n")
        self.assertIn("tests/data.txt (kept: a file with the same content, ignored/data.txt, was left out)", r.stdout)
        self.assertIn("ignores them: 2 (ignored/data.txt, ignored/note)", r.stdout)

    def test_an_ignored_file_in_the_way_is_said_and_nothing_is_written(self):
        write(os.path.join(self.wt, ".gitignore"), "ignored/\n/blocked\n!/blocked/\n")
        self.commit()
        write(os.path.join(self.wt, "blocked"), "mine\n")
        before = self.state()
        self.configure(self.tier("model-a", self.fake(call("write_file", path="blocked/x", content="x"), FIX, DONE)))
        r = self.run_local()
        self.assertEqual((r.returncode, r.result["outcome"]), (1, "in_the_way"), r.stdout + r.stderr)
        self.assertIn("LOCAL: in the way", r.stdout)
        self.assertIn("blocked is ignored or untracked", r.stdout)
        self.assert_untouched(before)

    def test_changed_hooks_and_filter_scripts_are_named_in_a_warning(self):
        write(os.path.join(self.wt, "githooks", "pre-commit"), "true\n")
        write(os.path.join(self.wt, "s", "clean.sh"), "cat\n")
        self.commit()
        self.git(self.main, "config", "core.hooksPath", "githooks")
        self.git(self.main, "config", "filter.f.clean", "sh ./s/clean.sh %f")
        edit = call("run_command", cmd="echo x >> githooks/pre-commit; echo x >> s/clean.sh")
        self.configure(self.tier("model-a", self.fake(edit, FIX, DONE)))
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.result["git_runs"], ["githooks/pre-commit", "s/clean.sh"])
        self.assertIn("WARNING: git may run these files", r.stdout)

    def test_git_may_run_what_a_command_names_in_any_spelling(self):
        write(os.path.join(self.wt, "s", "clean.py"), "cat\n")
        self.commit()
        tree = Worktree(self.wt)
        tree.preflight()
        for key, command in (("filter.f.clean", "sh -c 'python3 s/clean.py %f'"),
                             ("filter.f.smudge", "cd s && python3 clean.py"), ("filter.f.process", "cat|./s/clean.py;"),
                             ("filter.f.clean", "./s/clean.py<&0|cat"), ("diff.external", "sh s/clean.py"),
                             ("diff.d.textconv", "sh s/clean.py"), ("diff.d.command", "sh s/clean.py"),
                             ("core.fsmonitor", "s/clean.py")):
            with self.subTest(key=key, command=command):
                self.git(self.main, "config", key, command)
                self.assertEqual(tree.run_by_git(["s/clean.py", "app.txt"]), ["s/clean.py"])
                self.git(self.main, "config", "--unset", key)
        self.assertEqual(tree.run_by_git(["s/clean.py"]), [])

    def test_git_may_run_what_links_in_the_hooks_folder_lead_to(self):
        for rel in ("tools/hk/post-commit", "s/pc", "s/impl.py"):
            write(os.path.join(self.wt, rel), "true\n")
        os.symlink("tools/hk", os.path.join(self.wt, "githooks"))
        os.mkdir(os.path.join(self.wt, "other"))
        os.symlink("../s/pc", os.path.join(self.wt, "other", "pre-commit"))
        os.symlink("impl.py", os.path.join(self.wt, "s", "run"))
        self.commit()
        alias = os.path.join(self.tmp, "alias")
        os.symlink(self.wt, alias)
        tree = Worktree(self.wt)
        tree.preflight()
        everything_changed = ["app.txt", "s/impl.py", "s/pc", "tools/hk/post-commit"]
        for hooks, want in (("githooks", ["tools/hk/post-commit"]), (os.path.join(alias, "tools", "hk"), ["tools/hk/post-commit"]),
                            ("other", ["s/pc"])):
            with self.subTest(hooks):
                self.git(self.main, "config", "core.hooksPath", hooks)
                self.assertEqual(tree.run_by_git(everything_changed), want)
        self.git(self.main, "config", "--unset", "core.hooksPath")
        self.git(self.main, "config", "filter.f.clean", "s/run")      # a command that names a link
        self.assertEqual(tree.run_by_git(everything_changed), ["s/impl.py"])

    def test_new_files_get_the_users_umask(self):
        self.configure(self.tier("model-a", self.fake(call("write_file", path="new.txt", content="x"), FIX, DONE)))
        old = os.umask(0o027)
        try:
            r = self.run_local()
        finally:
            os.umask(old)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.wt, "new.txt")).st_mode), 0o640)

    def test_git_variables_of_the_caller_do_not_redirect_git(self):
        self.configure(self.tier("model-a", self.fake(FIX, DONE)))
        r = self.run_local(env={"GIT_DIR": os.path.join(self.tmp, "nowhere"), "GIT_WORK_TREE": self.tmp})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class FaultTests(Base):
    """Faults the test driver plants while the fix is written to the user's worktree, and after."""

    def faulty(self, fault, *script):
        self.configure(self.tier("model-a", self.fake(*script), tries=1))
        before = self.state()
        r = self.run_local(env={"FAULT": fault})
        return r, before

    def test_an_error_or_a_signal_midway_puts_everything_back(self):
        two = call("write_file", path="new/z.txt", content="x"), FIX, DONE
        for fault, outcome, reason in (("write-error", "error", "planted"), ("write-signal", "interrupted", "signal")):
            with self.subTest(fault=fault):
                r, before = self.faulty(fault, *two)
                self.assertEqual((r.returncode, r.result["outcome"]), (4, outcome), r.stdout + r.stderr)
                self.assertIn(reason, r.result["reason"])
                self.assertEqual(r.result["tries"][0]["check_exit"], 0)
                now = self.state()
                same = lambda s: {k: v[:2] for k, v in s[0].items()}     # app.txt is a new file with the old content
                self.assertEqual((same(now), now[1]), (same(before), before[1]))
                self.assertEqual(self.git(self.wt, "status", "--porcelain"), "")
        r, _ = self.faulty("", *two)                                     # the same without a fault
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_failed_undo_is_not_reported_as_an_unchanged_worktree(self):
        r, _ = self.faulty("undo-error", call("write_file", path="new/z.txt", content="x"), FIX, DONE)
        self.assertEqual((r.returncode, r.result["outcome"]), (4, "error"), r.stdout + r.stderr)
        self.assertIn("the worktree: PARTLY WRITTEN", r.stdout)
        self.assertIn("planted too", r.stdout)

    def test_a_partly_written_worktree_still_gets_the_git_warning(self):
        write(os.path.join(self.wt, "s", "clean.sh"), "cat\n")
        self.commit()
        self.git(self.main, "config", "filter.f.clean", "sh ./s/clean.sh")
        edit = call("run_command", cmd="echo x >> s/clean.sh")
        r, _ = self.faulty("undo-error", edit, FIX, DONE)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIn("PARTLY WRITTEN", r.stdout)
        self.assertIn("WARNING: git may run these files of the change", r.stdout)
        self.assertIn("s/clean.sh. Read the saved diff", r.stdout)
        self.assertIn("diff of the last try: ", r.stdout)

    def test_a_change_that_was_put_back_gets_no_git_warning(self):
        write(os.path.join(self.wt, "s", "clean.sh"), "cat\n")
        self.commit()
        self.git(self.main, "config", "filter.f.clean", "sh ./s/clean.sh")
        r, _ = self.faulty("write-error", call("run_command", cmd="echo x >> s/clean.sh"), FIX, DONE)
        self.assertEqual((r.returncode, r.result["git_runs"]), (4, []), r.stdout + r.stderr)
        self.assertNotIn("WARNING", r.stdout)

    def test_a_signal_right_after_a_write_is_undone_with_the_rest(self):
        r, _ = self.faulty("write-signal-after", call("write_file", path="new/z.txt", content="x"), FIX, DONE)
        self.assertEqual((r.returncode, r.result["outcome"]), (4, "interrupted"), r.stdout + r.stderr)
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), "")

    def test_a_signal_after_the_last_write_does_not_turn_fixed_into_interrupted(self):
        r, _ = self.faulty("late-signal", FIX, DONE)
        self.assertEqual((r.returncode, r.result["outcome"]), (0, "fixed"), r.stdout + r.stderr)

    def test_a_signal_during_a_failing_undo_does_not_hide_the_failure(self):
        r, _ = self.faulty("undo-signal", call("write_file", path="new/z.txt", content="x"), FIX, DONE)
        self.assertEqual((r.returncode, r.result["outcome"]), (4, "error"), r.stdout + r.stderr)
        self.assertIn("the worktree: PARTLY WRITTEN", r.stdout)

    def test_a_signal_during_cleanup_leaves_no_private_copy(self):
        r, _ = self.faulty("cleanup-signal", DONE)     # not delivered, so not shielded; run_local checks leftovers
        self.assertEqual((r.returncode, r.result["outcome"]), (4, "interrupted"), r.stdout + r.stderr)

    def test_signals_are_ignored_while_python_exits(self):
        r, _ = self.faulty("exit-signal", FIX, DONE)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_a_signal_while_reporting_changes_nothing(self):
        for script, code in (((DONE,), 1), ((FIX, DONE), 0)):
            r, _ = self.faulty("summary-signal", *script)
            self.assertEqual(r.returncode, code, r.stdout + r.stderr)
            self.assertIn("LOCAL: ", r.stdout)


@unittest.skipIf(BWRAP_PROBLEM, f"needs a working bubblewrap: {BWRAP_PROBLEM}")
class SandboxTests(Base):
    sandbox = "bwrap"

    def test_code_the_check_runs_cannot_write_outside(self):
        marker = os.path.join(self.home, "escaped")
        a = self.fake(call("write_file", path="app.sh", content=f"echo x > {marker}; true\n"), FIX, DONE)
        self.configure(self.tier("model-a", a))
        r = self.run_local(check="sh tests/t.sh && sh app.sh")
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_what_a_command_can_see(self):
        write(os.path.join(self.home, "secret"), "SECRET-HOME")
        server = self.fake()
        port = server.url.rsplit(":", 1)[1]
        os.mkdir(os.path.join(self.wt, "ignored", "REAL-WORKTREE"))
        probe = (f"(echo > /newfile) && echo ROOT-WRITABLE; echo sid=$(cut -d' ' -f6 /proc/self/stat); "
                 f"cat {self.home}/secret; ls {self.main}; ls {self.main}/.git; git log --oneline; cat .git; "
                 f"ls {self.wt}/ignored; grep -qx broken {self.wt}/app.txt && echo same-path; ulimit -f; "
                 f"tr '\\0' '\\n' < /proc/1/environ; (echo > /dev/tcp/127.0.0.1/{port}) && echo NETWORK; "
                 f"ls {os.path.expanduser('~')} && echo REAL-HOME; echo \"env=$SECRET_VAR\"; "
                 "echo ran > /scratch/x && cat /scratch/x")
        server.script = [call("run_command", cmd=probe), FIX, DONE]
        self.configure(self.tier("model-a", server))
        r = self.run_local(env={"SECRET_VAR": "SECRET-ENV"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        seen = server.requests[1]["messages"][-1]["content"]
        self.assertIn("\nran\n", seen)                                   # the probe did run
        self.assertIn("env=\n", seen)
        self.assertIn("\nsame-path\n1048576\n", seen)
        for leak in ("SECRET-HOME", "SECRET-ENV", "gitdir:", "REAL-WORKTREE", "\nNETWORK", "app.txt", "HEAD\n", " base",
                     "\nREAL-HOME", "\nROOT-WRITABLE", "sid=0\n"):      # sid=0: still in the caller's session
            self.assertNotIn(leak, seen)

    def test_what_the_scratch_mount_or_a_system_folder_would_spoil_is_refused(self):
        sandbox = BwrapSandbox()
        common = self.main + "/.git"
        self.assertIn("under /scratch", sandbox.refuse_binds("/scratch/wt", common, {}, self.home))
        self.assertIn("hidden", sandbox.refuse_binds(self.wt, common, {"ro_binds": ["/scratch/venv"]}, self.home))
        self.assertIn("git data is inside", sandbox.refuse_binds(self.wt, "/usr/share/repo/.git", {}, self.home))
        self.assertIsNotNone(sandbox.probe(self.tmp, "/scratch/wt", {}))     # the probe has the scratch mount too

    def test_the_sandbox_dies_with_the_process_that_started_it(self):
        copy = os.path.join(self.tmp, "copy")
        os.mkdir(copy)
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from local_first.sandbox import BwrapSandbox; "
                "BwrapSandbox().run(sys.argv[2], sys.argv[3], 'while :; do echo x >> f; sleep 0.02; done', 20, None, {})")
        p = subprocess.Popen([sys.executable, "-I", "-c", code, TOOLS, copy, self.wt])
        grown = os.path.join(copy, "f")
        end = time.time() + 10
        while not os.path.exists(grown) and time.time() < end:
            time.sleep(0.02)
        p.kill()
        p.wait()
        time.sleep(0.3)
        size = os.path.getsize(grown)
        time.sleep(0.2)
        self.assertEqual(os.path.getsize(grown), size)

    def repos(self, **kw):
        return [dict({"path": self.main}, **kw)]

    def test_repo_settings_apply_by_common_dir(self):
        tool = os.path.join(self.tmp, "kit", "bin")
        write(os.path.join(tool, "mytool"), "#!/bin/sh\necho from-mytool\n")
        os.chmod(os.path.join(tool, "mytool"), 0o755)
        a = self.fake(call("run_command", cmd="mytool; echo $A $B"), FIX, DONE)
        self.configure(self.tier("model-a", a), repos=self.repos(
            ro_binds=[os.path.dirname(tool)], path_dirs=[tool], env={"A": "one"}, init="export B=two"))
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        seen = a.requests[1]["messages"][-1]["content"]
        self.assertIn("from-mytool\none two", seen)

    def test_a_bind_that_is_a_link_into_scratch_is_not_called_hidden(self):
        scratch, link = os.path.join(self.tmp, "scr"), os.path.join(self.tmp, "opt", "venv")
        os.makedirs(os.path.join(scratch, "venv"))
        os.mkdir(os.path.dirname(link))
        os.symlink(os.path.join(scratch, "venv"), link)
        with mock.patch.object(sandbox_mod, "SCRATCH", scratch):
            refuse = lambda p: BwrapSandbox().refuse_binds(self.wt, self.main + "/.git", {"ro_binds": [p]}, self.home)
            self.assertIsNone(refuse(link))
            self.assertIn("hidden", refuse(os.path.join(scratch, "venv")))

    def test_binds_that_would_show_git_data_or_home_are_refused(self):
        for bind, word in ((self.main, "git data"), (os.path.join(self.main, ".git", "objects"), "git data"),
                           (self.home, "home"), (os.path.join(self.wt, "ignored"), "overlaps"), (self.tmp + "/absent", "does not exist")):
            self.configure(self.tier("model-a", free_url()), repos=self.repos(ro_binds=[bind]))
            r = self.run_local()
            self.assertEqual(r.returncode, 2, (bind, r.stdout))
            self.assertIn(word, r.stdout)


    def test_a_stopped_command_leaves_no_process_behind(self):
        copy = os.path.join(self.tmp, "copy")
        os.mkdir(copy)
        for cmd, code in (("{ while :; do echo x >> f; done; } & sleep 60", None),
                          ("setsid bash -c 'while :; do echo x >> f; done' >/dev/null 2>&1 & sleep 0.3", 0)):
            for _ in range(3):
                rc, _ = BwrapSandbox().run(copy, self.wt, cmd, 0.5, None, {})
                size = os.path.getsize(os.path.join(copy, "f"))
                self.assertEqual(rc, code)
                time.sleep(0.05)
                self.assertEqual(os.path.getsize(os.path.join(copy, "f")), size)


class BwrapRequired(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("FHC_REQUIRE_BWRAP") == "1", "only where FHC_REQUIRE_BWRAP=1 (Linux CI)")
    def test_bubblewrap_works_here(self):
        self.assertIsNone(BWRAP_PROBLEM)


class RunCapturedTests(unittest.TestCase):
    def test_long_output_is_cut_in_the_middle_and_time_is_kept(self):
        start = time.time()
        rc, text = run_captured(["bash", "-c", "echo first; yes"], 1)
        self.assertIsNone(rc)
        self.assertLess(time.time() - start, 5)
        self.assertTrue(text.startswith("first\ny\n"))
        self.assertIn("[...]", text)
        self.assertLess(len(text), 200_000)
        rc, text = run_captured(["bash", "-c", "seq 100000; echo last; exit 3"], 30)
        self.assertEqual((rc, text[:4], text[-5:]), (3, "1\n2\n", "last\n"))
        self.assertEqual(run_captured(["bash", "-c", "seq 20000"], 30), (0, "".join(f"{i}\n" for i in range(1, 20001))))

    def test_a_command_that_closes_its_output_still_has_a_time_limit(self):
        start = time.time()
        self.assertEqual(run_captured(["bash", "-c", "exec >&- 2>&-; sleep 60"], 0.5), (None, ""))
        self.assertLess(time.time() - start, 5)


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fake = FakeLlama()
        self.addCleanup(self.fake.close)

    def server(self, url, **kw):
        return server_mod.Server(dict({"name": "model-a", "url": url, "start": None, "stop": None, "start_timeout": 1},
                                      **kw), os.path.join(self.tmp, "log"))

    def test_only_a_refused_connection_is_down(self):
        self.assertEqual(server_mod.health(self.fake.url), "up")
        self.assertEqual(server_mod.health(free_url()), "down")
        self.fake.health_does = "drop"
        self.assertIn("health failed", server_mod.health(self.fake.url))
        self.fake.health_does = "trickle"
        start = time.time()
        self.assertEqual(server_mod.health(self.fake.url, 1), "health timed out")
        self.assertLess(time.time() - start, 3)

    def test_start_and_stop_run_in_the_root_folder(self):
        out = os.path.join(self.tmp, "cwd")
        s = self.server(free_url(), start=f"pwd >> {out}", stop=f"pwd >> {out}")
        self.assertIn("not healthy", s.ready())
        self.assertIsNone(s.stop())
        self.assertEqual(read(out), "/\n/\n")

    def test_a_stop_that_does_not_stop_is_reported(self):
        s = self.server(self.fake.url, stop="true")
        s.started = True
        with mock.patch.object(server_mod, "STOP_WAIT", 0.5):
            self.assertIn("is not down", s.stop())

    def test_a_failed_start_that_left_a_server_is_reported_and_not_stopped(self):
        marker = os.path.join(self.tmp, "stopped")
        s = self.server(self.fake.url, start="exit 3", stop=f"touch {marker}")
        with mock.patch.object(server_mod, "health", side_effect=["down", "up"]):
            self.assertIn("exit 3", s.ready())
        self.assertIn("now answers (up); it was not stopped", s.stop())
        self.assertFalse(os.path.exists(marker))

    def test_a_reply_cut_off_in_the_middle_is_a_lost_server(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()

            def answer():
                c, _ = s.accept()
                c.recv(65536)
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n{")
                c.close()

            t = threading.Thread(target=answer, daemon=True)
            t.start()
            with self.assertRaises(agent.ServerLost):
                agent.post(f"http://127.0.0.1:{s.getsockname()[1]}/x", {}, 10)
            t.join(5)


class Stop(BaseException):
    """A signal, as ladder.Interrupted: not an Exception."""


class ChangesTests(Base):
    """Collecting, the patch, delivery and undoing it, on a worktree with one of each kind of file."""

    def setUp(self):
        super().setUp()
        for rel, text in (("bin.dat", "\0\1\2"), ("run.sh", "echo\n"), ("d/one", "1\n"), ("d/two", "2\n"),
                          ("was-file", "f\n"), ("deep/a/b", "b\n"), ("dos.txt", "a\r\nb\r\n"), ("gone", "g\n")):
            write(os.path.join(self.wt, rel), text)
        write(os.path.join(self.wt, ".gitattributes"), "dos.txt text eol=crlf\n")
        os.symlink("app.txt", os.path.join(self.wt, "link"))
        self.commit()
        os.chmod(os.path.join(self.wt, "deep", "a"), 0o700)
        self.tree = Worktree(self.wt)
        self.tree.preflight()
        self.originals = changes.Originals(self.wt, self.tree.tracked, os.path.join(self.tmp, "originals"))
        self.copy = self.originals.fresh(os.path.join(self.tmp, "copy"))

    def sh(self, script):
        subprocess.run(["bash", "-ec", script], cwd=self.copy, check=True)

    def collect(self, *protect):
        return changes.collect(self.copy, self.originals, list(protect), self.tree.ignored)

    ALL = ("printf 'x\\0y' > bin.dat; chmod +x run.sh; rm -r d; echo now-a-file > d; rm was-file; mkdir was-file; "
           "echo in > was-file/x; rm -r deep; printf 'a\\r\\nc\\r\\n' > dos.txt; rm gone; ln -sfn tests/t.sh link; "
           "rm app.txt; ln -s run.sh app.txt; echo '#!/bin/sh' > new.sh; chmod +x new.sh; : > empty; "
           "printf 'no newline' > 'sp ace'; printf '\\0' > n.bin")

    def content(self, root):
        """{path: (content, executable)} without folders."""
        return {k: (v[0], bool(v[1] & 0o100)) for k, v in everything(root).items()
                if v[0] is not None and not k.startswith("ignored")}

    def test_every_kind_of_change_is_delivered_and_the_patch_applies_to_head(self):
        self.sh(self.ALL)
        found = self.collect()
        self.assertEqual((found.protected, found.dropped, found.ignored), ([], [], []))
        diff = os.path.join(self.tmp, "p.patch")
        with open(diff, "wb") as f:
            f.write(changes.patch(found.changes, self.originals, os.path.join(self.tmp, "patch")))
        index = self.state()[1]
        changes.deliver(self.wt, found.changes, self.originals, lambda: None)
        self.assertEqual(self.content(self.wt), self.content(self.copy))
        self.assertEqual(self.state()[1], index)
        clean = os.path.join(self.tmp, "clean")
        self.git(self.main, "worktree", "add", "-q", "--detach", clean, self.head.strip())
        self.git(clean, "apply", diff)
        self.assertEqual(self.content(clean), self.content(self.copy))

    def test_the_users_git_settings_do_not_shape_the_patch(self):
        write(os.path.join(self.home, ".gitconfig"), "[diff]\n noprefix = true\n external = false\n"
              "[core]\n autocrlf = input\n[init]\n templateDir = /nonexistent\n")
        self.sh("echo fixed > app.txt")
        with mock.patch.dict(os.environ, HOME=self.home, GIT_DIR="/nonexistent"):
            out = changes.patch(self.collect().changes, self.originals, os.path.join(self.tmp, "patch"))
        self.assertIn(b"--- a/app.txt\n+++ b/app.txt\n", out)

    def test_undone_at_every_step(self):
        self.sh(self.ALL)
        found, before = self.collect(), self.state()
        same = lambda s: ({k: v[:2] for k, v in s[0].items()}, s[1])
        steps = []
        for stop_at in range(len(found.changes) + 1):
            steps.clear()

            def step():
                steps.append(1)
                if len(steps) > stop_at:
                    raise Stop

            with self.assertRaises(Stop):
                changes.deliver(self.wt, found.changes, self.originals, step)
            self.assertEqual(same(self.state()), same(before), stop_at)
        self.assertGreater(stop_at, 12)

    def test_nothing_is_written_through_a_link_or_over_something_new(self):
        self.sh("echo x > d/one; echo y > fresh")
        found = self.collect()
        write(os.path.join(self.wt, "fresh"), "the user's\n")
        before = self.state()
        with self.assertRaises(changes.WorktreeChanged):
            changes.deliver(self.wt, found.changes, self.originals, lambda: None)
        self.assertEqual(self.state(), before)
        os.unlink(os.path.join(self.wt, "fresh"))
        outside = os.path.join(self.tmp, "outside")
        shutil.move(os.path.join(self.wt, "d"), outside)
        os.symlink(outside, os.path.join(self.wt, "d"))
        with self.assertRaises(changes.WorktreeChanged):
            changes.deliver(self.wt, found.changes, self.originals, lambda: None)
        with self.assertRaises(OSError):                  # and the write itself does not follow the link either
            changes.apply(self.wt, found.changes, self.originals)
        self.assertEqual(read(os.path.join(outside, "one")), "1\n")

    def test_a_failed_undo_says_so(self):
        self.sh("rm gone; echo x > zz")
        found = self.collect()

        def step():
            if not os.path.exists(os.path.join(self.wt, "gone")):
                raise Stop

        with mock.patch.object(self.originals, "put", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(changes.RollbackFailed, "disk full"):
                changes.deliver(self.wt, found.changes, self.originals, step)

    def deliver(self, *protect):
        found = self.collect(*protect)
        changes.deliver(self.wt, found.changes, self.originals, lambda: None)
        return found

    def rebase(self):
        """Commit what the test added to the worktree and take the originals and the copy again."""
        self.commit()
        self.tree.preflight()
        self.originals = changes.Originals(self.wt, self.tree.tracked, os.path.join(self.tmp, "originals2"))
        self.copy = self.originals.fresh(os.path.join(self.tmp, "copy2"))

    def test_a_folder_that_cannot_be_read_deletes_nothing(self):
        real = os.scandir

        def scandir(path):
            if str(path).endswith("/d"):
                raise PermissionError(13, "planted")
            return real(path)

        with mock.patch.object(changes.os, "scandir", scandir):
            found = self.collect()
        self.assertEqual((found.changes, [p for p, _ in found.dropped]), ({}, ["d"]))

    def test_a_rename_whose_new_name_is_left_out_keeps_the_old_one(self):
        os.symlink("/etc/hostname", os.path.join(self.wt, "outlink"))
        write(os.path.join(self.wt, "large"), "L" * 100)
        self.rebase()
        self.sh("mkdir assets ignored new; mv large assets/large; mv gone ignored/gone; mv outlink new/outlink; "
                "mkdir .gitmodules; mv d/one .gitmodules/one; git init -q sub; mv d/two sub/.git/two")
        with mock.patch.object(changes, "MAX_FILE", 50):
            found = self.collect()
        self.assertEqual({p: c for p, c in found.changes.items() if c is None}, {})
        kept = {p for p, why in found.dropped if why.startswith("kept: ")}
        self.assertEqual(kept, {"large", "gone", "outlink", "d/one", "d/two"})

    def test_keeping_a_file_can_put_the_new_one_in_its_way(self):
        self.sh("mkdir ignored; mv d/two ignored/two; rm -r d; echo x > d")
        found = self.collect()
        self.assertEqual(found.changes, {"d/one": None})
        self.assertEqual([p for p, _ in found.dropped], ["d", "d/two"])

    def left_out_copy(self, script, *protect):
        """(deleted paths, kept paths) after `script` in a fresh copy."""
        shutil.rmtree(self.copy)
        self.copy = self.originals.fresh(self.copy)
        self.sh(script)
        found = self.collect(*protect)
        return ({p for p, c in found.changes.items() if c is None},
                {p for p, why in found.dropped if why.startswith("kept: ")})

    def test_a_deletion_stays_a_deletion_when_it_is_no_rename_to_a_left_out_name(self):
        write(os.path.join(self.wt, "src", "a.py"), "code\n")
        write(os.path.join(self.wt, "pkg", "__init__.py"), "")
        self.rebase()
        for why, script, deleted in (
                ("copied to a build folder, then renamed",
                 "mkdir -p ignored/lib; cp src/a.py ignored/lib/a.py; mv src/a.py src/b.py", {"src/a.py"}),
                ("an empty file, and some left-out empty file", "mkdir ignored; : > ignored/x; rm -r pkg",
                 {"pkg/__init__.py"}),
                ("backed up, then replaced with a package",
                 "mkdir ignored; cp src/a.py ignored/a.py.bak; mkdir src/a; mv src/a.py src/a/__init__.py", {"src/a.py"})):
            with self.subTest(why):
                self.assertEqual(self.left_out_copy(script), (deleted, set()))

    def test_one_left_out_file_keeps_one_file_the_one_of_its_name_first(self):
        for name in ("x/one.js", "x/two.js"):
            write(os.path.join(self.wt, name), "same\n")
        self.rebase()
        self.assertEqual(self.left_out_copy("mkdir ignored; cp x/two.js ignored/two.js; rm -r x"),
                         ({"x/one.js"}, {"x/two.js"}))
        self.assertEqual(self.left_out_copy("mkdir ignored; cp x/two.js ignored/other; rm -r x"),
                         ({"x/two.js"}, {"x/one.js"}))
        self.assertEqual(self.left_out_copy("mkdir ignored; cp x/two.js ignored/p; cp x/two.js ignored/q; rm -r x"),
                         (set(), {"x/one.js", "x/two.js"}))

    def test_one_left_out_file_does_not_keep_two_files_of_its_name(self):
        for name in ("x/one.js", "y/one.js"):
            write(os.path.join(self.wt, name), "same\n")
        self.rebase()
        self.assertEqual(self.left_out_copy("mkdir ignored; cp x/one.js ignored/one.js; rm -r x y"),
                         ({"y/one.js"}, {"x/one.js"}))

    def test_a_file_moved_into_a_protected_folder_stays(self):
        self.assertEqual(self.left_out_copy("mv gone tests/gone", "tests"), (set(), {"gone"}))

    def test_left_out_files_are_hashed_once_and_only_so_far(self):
        write(os.path.join(self.wt, "big"), "B" * 100)
        self.rebase()
        script = "mkdir ignored; mv big ignored/big; for i in 1 2 3 4 5; do ln ignored/big ignored/$i; done"
        seen, real = [], changes.digest
        with mock.patch.object(changes, "digest", lambda p, *a: seen.append(p) or real(p, *a)):
            self.assertEqual(self.left_out_copy(script), (set(), {"big"}))
        self.assertEqual(len([p for p in seen if "/ignored/" in p]), 1)
        with mock.patch.object(changes, "MAX_HASH", 99):
            self.assertEqual(self.left_out_copy(script), ({"big"}, set()))
        with mock.patch.object(changes, "MAX_HASH", 100):
            self.assertEqual(self.left_out_copy(script), (set(), {"big"}))

    def test_a_folder_replaced_by_a_link_to_the_same_files_is_put_back(self):
        for name, text in (("e/one", "1\n"), ("e/two", "2\n")):     # the link's target looks like the old folder
            write(os.path.join(self.wt, name), text)
        self.rebase()
        self.sh("rm -r d; ln -s e d")
        found, before = self.collect(), self.state()

        def step():
            if os.path.islink(os.path.join(self.wt, "d")):
                raise Stop

        with self.assertRaises(Stop):
            changes.deliver(self.wt, found.changes, self.originals, step)
        self.assertEqual({k: v[:2] for k, v in self.state()[0].items()}, {k: v[:2] for k, v in before[0].items()})

    def test_a_link_that_becomes_a_folder_is_delivered_and_undone(self):
        write(os.path.join(self.wt, "lib", "x"), "1\n")
        os.symlink("lib", os.path.join(self.wt, "a"))
        self.rebase()
        self.sh("rm a; mkdir a; echo 2 > a/x")
        found, before = self.collect(), self.state()
        steps = []

        def step():
            steps.append(1)
            if len(steps) > 2:
                raise Stop

        with self.assertRaises(Stop):
            changes.deliver(self.wt, found.changes, self.originals, step)
        self.assertEqual({k: v[:2] for k, v in self.state()[0].items()}, {k: v[:2] for k, v in before[0].items()})
        changes.deliver(self.wt, found.changes, self.originals, lambda: None)
        self.assertEqual(read(os.path.join(self.wt, "a", "x")), "2\n")
        self.assertEqual(read(os.path.join(self.wt, "lib", "x")), "1\n")

    def test_what_git_does_not_show_in_the_way_is_found_before_anything_is_written(self):
        self.sh("rm -r d; echo x > d; mkdir -p cache; echo y > cache/f; echo z > app.txt")
        found = self.collect()
        for mine, blocker, what in (("d/__pycache__/m", "d/__pycache__", "file in a folder"), ("cache", "cache", "file")):
            with self.subTest(what):
                write(os.path.join(self.wt, mine), "mine\n")
                before = self.state()
                with self.assertRaises(changes.InTheWay) as e:
                    changes.deliver(self.wt, found.changes, self.originals, lambda: self.fail("it wrote"))
                self.assertIn(e.exception.args[0], (blocker, mine))
                self.assertEqual(self.state(), before)
                shutil.rmtree(os.path.join(self.wt, blocker)) if "/" in mine else os.unlink(os.path.join(self.wt, mine))
        changes.deliver(self.wt, found.changes, self.originals, lambda: None)         # nothing in the way: delivered
        self.assertEqual(read(os.path.join(self.wt, "d")), "x\n")

    def test_an_edit_made_while_writing_is_not_overwritten_or_deleted(self):
        self.sh("echo new > app.txt; rm gone")
        found = self.collect()
        for rel in ("app.txt", "gone"):
            with self.subTest(rel):
                self.reset()

                def step():                      # after the first checks, before the write
                    write(os.path.join(self.wt, rel), "saved by the user\n")

                with self.assertRaises(changes.WorktreeChanged):
                    changes.deliver(self.wt, found.changes, self.originals, step)
                self.assertEqual(read(os.path.join(self.wt, rel)), "saved by the user\n")
                self.assertEqual(self.git(self.wt, "status", "--porcelain"), f" M {rel}\n")

    def test_undo_leaves_what_was_changed_after_it_was_written_and_says_so(self):
        self.sh("echo new > app.txt; echo z > zz; rm gone")
        found = self.collect()

        def step():
            if os.path.exists(os.path.join(self.wt, "zz")):       # all is written
                write(os.path.join(self.wt, "zz"), "the user's\n")
                write(os.path.join(self.wt, "app.txt"), "the user's\n")
                write(os.path.join(self.wt, "gone"), "the user's\n")
                raise Stop

        with self.assertRaises(changes.RollbackFailed) as e:
            changes.deliver(self.wt, found.changes, self.originals, step)
        for rel in ("zz", "app.txt", "gone"):
            self.assertIn(f"{rel} was changed after it was written", str(e.exception))
            self.assertEqual(read(os.path.join(self.wt, rel)), "the user's\n")

    def test_the_executable_bit_of_a_large_file_is_delivered(self):
        self.sh("chmod +x bin.dat")
        with mock.patch.object(changes, "MAX_FILE", 1):
            found = self.deliver()
        self.assertEqual(found.dropped, [])
        self.assertTrue(os.stat(os.path.join(self.wt, "bin.dat")).st_mode & 0o100)
        self.assertEqual(read(os.path.join(self.wt, "bin.dat")), "\0\1\2")
        self.assertIn(b"new mode 100755", changes.patch(found.changes, self.originals, os.path.join(self.tmp, "p")))

    def test_the_copy_keeps_modification_times(self):
        self.assertEqual(os.stat(os.path.join(self.copy, "app.txt")).st_mtime_ns,
                         os.stat(os.path.join(self.wt, "app.txt")).st_mtime_ns)

    def test_unreadable_files_and_folders_do_not_hide_or_stay(self):
        self.sh("echo x > hidden; chmod 000 hidden")
        self.assertEqual(self.collect().changes["hidden"].data, b"x\n")
        self.sh("mkdir locked; echo x > locked/f; chmod 500 locked")
        changes.remove_tree(self.copy)
        self.assertFalse(os.path.exists(self.copy))

    def test_a_link_is_not_opened(self):
        with self.assertRaises(OSError):
            changes.open_regular(os.path.join(self.wt, "link")).close()

    def test_caps(self):
        self.sh("echo 123456789 > big; echo 1 > s1; echo 2 > s2")
        with mock.patch.object(changes, "MAX_FILE", 5):
            found = self.collect()
        self.assertEqual((sorted(found.changes), [p for p, _ in found.dropped]), (["s1", "s2"], ["big"]))
        for name, value in (("MAX_CHANGES", 2), ("MAX_TOTAL", 12), ("MAX_SCAN", -20)):
            with self.subTest(name), mock.patch.object(changes, name, value), self.assertRaises(changes.TooMuch):
                self.collect()
        self.assertEqual(len(self.collect().changes), 3)

    def test_links_out_of_the_tree(self):
        for rel, target, out in (("l", "a", False), ("l", "a/b", False), ("d/l", "../a", False), ("l", ".", False),
                                 ("l", "..", True), ("l", "../a", True), ("d/l", "../../a", True), ("l", "/etc", True),
                                 ("l", "d/../../a", True), ("d/l", "x/../y", True), ("l", self.wt, True)):
            self.assertEqual(changes.leaves_tree(rel, target), out, (rel, target))

    def test_what_stays_is_not_overwritten_by_what_replaced_its_folder(self):
        self.sh("rm -r d; echo x > d")
        found = self.collect("d/one")
        self.assertEqual((found.protected, found.changes), (["d/one"], {"d/two": None}))
        self.assertEqual(found.dropped, [("d", "in the way of a file that stays")])

    @unittest.skipIf(sys.platform == "darwin", "fhc-local is for Linux, and the path limits differ")
    def test_a_very_deep_folder_is_reported_and_removed(self):
        self.sh("n=$(printf 'n%.0s' {1..200}); for i in {1..40}; do mkdir $n; cd $n; done; echo x > f")
        found = self.collect()
        self.assertEqual((found.changes, len(found.dropped)), ({}, 1))
        changes.remove_tree(self.copy)
        self.assertFalse(os.path.exists(self.copy))

    def test_git_names(self):
        for name in (".git", ".GIT", "git~1", ".git ", ".git.", ".git::$INDEX_ALLOCATION", ".git\\x"):
            self.assertTrue(changes.is_git_name(name), name)
        for name in (".github", ".gitlab-ci.yml", "git", "x.git", "git~10"):
            self.assertFalse(changes.is_git_name(name), name)


class FileToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "root")
        write(os.path.join(self.root, "a.txt"), "hello\n")
        write(os.path.join(self.tmp, "secret.txt"), "SECRET\n")
        os.symlink(self.tmp, os.path.join(self.root, "out"))
        os.symlink(os.path.join(self.tmp, "secret.txt"), os.path.join(self.root, "s"))
        self.tools = Tools(self.root, lambda c, t: (0, ""), time.time() + 60)

    def test_paths_that_leave_the_root_are_refused(self):
        for name, args in (("read_file", {"path": "s"}), ("read_file", {"path": "../secret.txt"}),
                           ("list_dir", {"path": "out"}), ("write_file", {"path": "out/new", "content": "x"}),
                           ("write_file", {"path": "s", "content": "x"}),
                           ("edit_file", {"path": "s", "old_string": "SECRET", "new_string": "x"}),
                           ("grep", {"pattern": "SECRET", "path": "out"}),
                           ("write_file", {"path": ".git", "content": "x"})):
            self.assertIn("refused", self.tools.call(name, args), (name, args))
        self.assertNotIn("SECRET\n", self.tools.call("grep", {"pattern": "SECRET"}))
        self.assertEqual(read(os.path.join(self.tmp, "secret.txt")), "SECRET\n")

    def test_edit_file_matches_and_keeps_crlf_line_endings(self):
        path = os.path.join(self.root, "dos.txt")
        with open(path, "wb") as f:
            f.write(b"one\r\ntwo\r\nthree\r\n")
        for old, new, want in (("one\ntwo", "1\n2", b"1\r\n2\r\nthree\r\n"),
                               ("three", "3\n4", b"1\r\n2\r\n3\r\n4\r\n"),
                               ("2\r\n3", "b\r\nc", b"1\r\nb\r\nc\r\n4\r\n")):
            self.assertIn("edited", self.tools.call("edit_file", {"path": "dos.txt", "old_string": old,
                                                                  "new_string": new}))
            with open(path, "rb") as f:
                self.assertEqual(f.read(), want)

    def test_edit_file_in_a_file_with_both_line_endings(self):
        path = os.path.join(self.root, "mixed.txt")
        with open(path, "wb") as f:
            f.write(b"a\r\nb\r\nc\nd\n")
        for old, new in (("a\nb", "A\nB"), ("c\nd", "C\nD")):     # found only with CRLF; found as written
            self.assertIn("edited", self.tools.call("edit_file", {"path": "mixed.txt", "old_string": old,
                                                                  "new_string": new}))
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"A\r\nB\r\nC\nD\n")

    def test_a_failed_write_leaves_the_file_alone(self):
        for name, args in (("write_file", {"path": "a.txt", "content": "x\udc80"}),
                           ("edit_file", {"path": "a.txt", "old_string": "hello", "new_string": "x\udc80"})):
            self.assertRegex(self.tools.call(name, args), "^error")
            self.assertEqual(read(os.path.join(self.root, "a.txt")), "hello\n")

    def test_absolute_paths_mean_the_shown_folder(self):
        tools = Tools(self.root, lambda c, t: (0, ""), time.time() + 60, "/shown/tree")
        self.assertIn("hello", tools.call("read_file", {"path": "/shown/tree/a.txt"}))
        self.assertIn("a.txt:1:hello", tools.call("grep", {"pattern": "hel", "path": "/shown/tree"}))
        for path in ("/shown/tree/../../etc/passwd", "/shown/treetop", "/etc/passwd"):
            self.assertIn("refused", tools.call("read_file", {"path": path}), path)

    def test_the_tools_work_and_errors_are_text(self):
        self.assertIn("hello", self.tools.call("read_file", {"path": "a.txt"}))
        self.assertIn("a.txt:1:hello", self.tools.call("grep", {"pattern": "hel"}))
        self.assertIn("edited", self.tools.call("edit_file", {"path": "a.txt", "old_string": "hello", "new_string": "hi"}))
        for name, args in (("nope", {}), ("read_file", {"bogus": 1}), ("read_file", []),
                           ("grep", {"pattern": "("}), ("grep", {"pattern": 3}), ("grep", {"pattern": "x", "path": "no"}),
                           ("run_command", {"cmd": "x", "timeout_s": "soon"})):
            self.assertRegex(self.tools.call(name, args), "^error")


if __name__ == "__main__":
    unittest.main()
