"""tools/fhc-local against a fake llama-server on 127.0.0.1 and real linked git worktrees.

The ladder tests run twice: with an unisolated stand-in for the sandbox (so they run where bubblewrap cannot, as on
some CI machines) and with the real one. The stand-in is passed to local_first.cli.main by a small driver written
here; nothing on the command line, in the environment or in the config can ask for it."""
import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
TOOLS = os.path.join(ROOT, "tools")
LOCAL = os.path.join(TOOLS, "fhc-local")
sys.path.insert(0, TOOLS)
from local_first.filetools import Tools  # noqa: E402
from local_first.sandbox import BwrapSandbox  # noqa: E402


def bwrap_problem():
    if not shutil.which("bwrap"):
        return "bwrap is not installed"
    d = tempfile.mkdtemp()
    try:
        open(os.path.join(d, ".git"), "w").close()
        return BwrapSandbox().probe(d, {})
    finally:
        shutil.rmtree(d, True)


BWRAP_PROBLEM = bwrap_problem()

DRIVER = '''
import os, sys
sys.path.insert(0, %r)
from local_first import cli
from local_first.sandbox import run_captured

class Unisolated:                      # TEST ONLY: runs commands on this machine, in the test's temp worktree
    def refuse_binds(self, *a): return None
    def probe(self, *a): return None
    def run(self, worktree, cmd, timeout, scratch, repo):
        with open(os.environ["RUNNER_LOG"], "a") as f:
            f.write(repr(cmd) + "\\n")
        return run_captured(["bash", "-c", 'cd "$1" && exec bash -c "$2"', "x", worktree, cmd], timeout)

sys.exit(cli.main(sys.argv[1:], sandbox=Unisolated()))
''' % TOOLS


def call(name, **args):
    return {"tool_calls": [{"id": "c1", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)}}]}


FIX = call("write_file", path="app.txt", content="fixed\n")
BREAK = call("write_file", path="app.txt", content="still broken\n")
DONE = {"content": "done"}


class FakeLlama:
    """Answers each chat request with the next item of `script`: a message dict, or ("http", code),
    ("raw", text), ("drop",), ("sleep", seconds), ("usage", prompt_tokens, message), ("length", message)."""

    def __init__(self, script=(), health=200, slots=None):
        self.script, self.health, self.slots = list(script), health, slots
        self.requests, self.paths = [], []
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

            def do_GET(self):
                fake.paths.append(self.path)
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
                        self.close_connection = True
                        return self.connection.shutdown(socket.SHUT_RDWR)
                    if item[0] == "sleep":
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
    """Every file and folder under root but .git, with its content."""
    found = {}
    for d, dirs, files in os.walk(root):
        for n in dirs + files:
            p = os.path.join(d, n)
            rel = os.path.relpath(p, root)
            if rel != ".git":
                found[rel] = os.readlink(p) if os.path.islink(p) else None if os.path.isdir(p) else read(p)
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
        e.update(HOME=self.home, FHC_LOCAL_CONFIG=self.config, FHC_LOCAL_LOCK=self.lock, RUNNER_LOG=self.runner_log)
        e.update(extra)
        return e

    def argv(self, *args, check="sh tests/t.sh", worktree=None):
        head = [sys.executable, self.driver] if self.sandbox == "fake" else [sys.executable, LOCAL]
        return head + ["--check", check, "--worktree", worktree or self.wt, "--out", self.out, *args]

    def run_local(self, *args, task="Make app.txt say fixed.", env=None, **kw):
        r = subprocess.run(self.argv(*args, **kw), input=task, capture_output=True, text=True,
                           env=self.env(**(env or {})), timeout=120)
        path = os.path.join(self.out, "result.json")
        r.result = json.loads(read(path)) if os.path.exists(path) else None
        return r

    def assert_untouched(self, before):
        self.assertEqual(everything(self.wt), before)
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
                          ({"repos": [{"path": "/x", "env": {"A": 1}}]}, "env"), ({"enabled": True}, "no tiers")):
            write(self.config, json.dumps(cfg))
            r = self.cli("--status")
            self.assertEqual(r.returncode, 2, (cfg, r.stdout))
            self.assertIn(word, r.stderr)
        write(self.config, "{not json")
        self.assertEqual(self.cli("--status").returncode, 2)

    def test_no_option_selects_another_runner(self):
        self.configure(self.tier("model-a", free_url()))
        self.assertEqual(self.cli("--check", "false", "--sandbox", "none").returncode, 2)


class LadderTests(Base):
    """Runs with the unisolated stand-in; BwrapLadderTests repeats all of it in the real sandbox."""

    def test_refusals(self):
        server = self.fake()
        self.configure(self.tier("model-a", server))
        cases = [("main checkout", {"worktree": self.main}), ("not the top", {"worktree": self.wt + "/tests"}),
                 ("already passes", {"check": "true"}), ("empty", {"task": "  \n"}),
                 ("inside the worktree", {"args": ["--protect", "../main"]}),
                 ("no such file", {"args": ["--protect", "nope"]})]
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

    def test_a_filter_that_runs_a_relative_script_is_refused(self):
        self.git(self.main, "config", "filter.x.clean", "sh tools/clean.sh")
        self.configure(self.tier("model-a", free_url()))
        r = self.run_local()
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("relative path", r.stdout)

    def test_a_nested_repository_is_refused(self):
        self.git(self.wt, "init", "-q", os.path.join(self.wt, "ignored", "dep"))
        self.configure(self.tier("model-a", free_url()))
        r = self.run_local()
        self.assertEqual(r.returncode, 2)
        self.assertIn("nested git repository", r.stdout)

    def test_first_tier_passes(self):
        a, b = self.fake(FIX, DONE), self.fake()
        self.configure(self.tier("model-a", a), self.tier("model-b", b))
        r = self.run_local(env={"http_proxy": free_url(), "HTTP_PROXY": free_url(), "no_proxy": ""})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith("LOCAL: fixed · model-a · try 1"), r.stdout)
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), "M  app.txt\n")
        self.assertEqual(self.git(self.wt, "rev-parse", "HEAD"), self.head)
        res = r.result
        self.assertEqual((res["outcome"], res["tier"], res["try"], res["baseline_exit"]), ("fixed", "model-a", 1, 1))
        row = res["tries"][0]
        self.assertEqual((row["check_exit"], row["tool_calls"], row["prompt_tokens"], row["caps_hit"]), (0, 1, 100, []))
        self.assertIn("+fixed", read(res["diff"]))
        for name in ("diff.patch", "check.log", "transcript.json"):
            self.assertTrue(os.path.exists(os.path.join(self.out, "try-1-model-a", name)), name)
        self.assertEqual(b.paths, [])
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
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), "M  app.txt\n")

    def test_all_fail_restores_exactly(self):
        messy = call("run_command", cmd="echo bad > app.txt; rm tests/data.txt; mkdir -p new/deep; echo x > new/deep/f; "
                     "echo '*' > new/.gitignore; echo y > loose.txt; ln -s /etc link; chmod -x tests; "
                     "echo more >> .gitignore; echo hidden.txt >> .gitignore; echo h > hidden.txt")
        a = self.fake(messy, DONE)
        self.configure(self.tier("model-a", a, tries=1))
        before = everything(self.wt)
        r = self.run_local()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(r.result["outcome"], "not_fixed", r.result)
        self.assertTrue(r.result["restored"])
        self.assert_untouched(before)
        self.assertEqual(read(os.path.join(self.wt, "ignored", "keep.txt")), "mine\n")

    def test_protected_files_are_put_back_before_the_check(self):
        cheat = call("run_command", cmd="echo true > tests/t.sh; rm tests/data.txt; echo z > tests/added.sh")
        a = self.fake(cheat, BREAK, DONE, FIX, cheat, DONE)
        self.configure(self.tier("model-a", a))
        r = self.run_local("--protect", "tests")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.result["tries"][0]["check_exit"], 1)                   # the real test ran
        self.assertEqual(r.result["protected_touched"], ["tests/added.sh", "tests/data.txt", "tests/t.sh"])
        self.assertIn("protected files touched", r.stdout)
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), "M  app.txt\n")

    def test_protected_folder_replaced_by_a_link_is_not_written_through(self):
        outside = os.path.join(self.tmp, "outside")
        write(os.path.join(outside, "t.sh"), "outside\n")
        a = self.fake(call("run_command", cmd=f"rm -r tests; ln -s {outside} tests"), DONE)
        self.configure(self.tier("model-a", a, tries=1))
        before = everything(self.wt)
        r = self.run_local("--protect", "tests/t.sh")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(read(os.path.join(outside, "t.sh")), "outside\n")
        self.assert_untouched(before)

    def test_an_empty_diff_fails_even_when_the_check_passes(self):
        a = self.fake(call("run_command", cmd="mkdir -p ignored; touch ignored/flag"), DONE)
        self.configure(self.tier("model-a", a, tries=1))
        r = self.run_local(check="test -e ignored/flag")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        row = r.result["tries"][0]
        self.assertEqual((row["check_exit"], row["reason"]), (0, "no files were changed"))
        self.assertEqual(r.result["ignored_new"], ["ignored/flag"])

    def test_what_the_check_writes_is_not_part_of_the_change(self):
        a = self.fake(FIX, DONE)
        self.configure(self.tier("model-a", a))
        r = self.run_local(check="echo junk > junk.txt; sh tests/t.sh")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.wt, "junk.txt")))

    def test_a_nested_git_made_by_the_model_is_removed_unrun(self):
        a = self.fake(call("run_command", cmd="git init -q sub && git -C sub config core.fsmonitor 'touch ../../pwned'"),
                      FIX, DONE)
        self.configure(self.tier("model-a", a))
        r = self.run_local()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.result["nested_git_removed"], ["sub/.git"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "pwned")))

    def test_server_lost_stops_everything(self):
        for loss in (("http", 503), ("drop",)):
            with self.subTest(loss=loss):
                a, b = self.fake(BREAK, loss), self.fake(FIX, DONE)
                self.configure(self.tier("model-a", a), self.tier("model-b", b))
                before = everything(self.wt)
                r = self.run_local()
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertEqual(r.result["outcome"], "server_lost", r.result)
                self.assertIn("server lost", r.result["reason"])
                self.assertEqual((b.paths, len(a.requests)), ([], 2))
                self.assert_untouched(before)

    def test_bad_replies_do_not_crash(self):
        for reply in (("raw", "{}"), ("raw", '{"choices": []}'), ("raw", "<html>"), ("raw", '{"choices": [3]}'),
                      ("raw", '{"choices":[{"message":{"tool_calls":[1]}}]}'), ("http", 400)):
            with self.subTest(reply=reply):
                a, b = self.fake(reply), self.fake(FIX, DONE)
                self.configure(self.tier("model-a", a, tries=1), self.tier("model-b", b))
                r = self.run_local()
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn(r.result["tries"][0]["caps_hit"], (["bad_response"], ["http_error"]))
                self.git(self.wt, "reset", "-q", "--hard")

    def test_context_and_tool_caps_end_the_try_and_the_check_still_runs(self):
        a = self.fake(("usage", 29500, FIX), BREAK)
        self.configure(self.tier("model-a", a))
        r = self.run_local()
        self.assertEqual((r.returncode, r.result["tries"][0]["caps_hit"], len(a.requests)), (0, ["ctx"], 1), r.stdout)
        self.git(self.wt, "reset", "-q", "--hard")
        a = self.fake(FIX, call("list_dir"), BREAK)
        self.configure(self.tier("model-a", a, max_tools=2))
        r = self.run_local()
        self.assertEqual((r.returncode, r.result["tries"][0]["caps_hit"], len(a.requests)), (0, ["tools"], 2), r.stdout)

    def test_wall_cap(self):
        a = self.fake(FIX, ("sleep", 20))
        self.configure(self.tier("model-a", a, wall=3))
        r = self.run_local()
        self.assertEqual((r.returncode, r.result["tries"][0]["caps_hit"]), (0, ["wall"]), r.stdout + r.stderr)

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
        self.git(self.wt, "reset", "-q", "--hard")
        self.configure(self.tier("model-a", busy))
        r = self.run_local()
        self.assertEqual((r.returncode, r.result["outcome"]), (1, "unavailable"))
        self.assertIn("model-a: busy", r.stdout)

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
        self.configure(tier)
        before = everything(self.wt)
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
        self.assertEqual(p.returncode, 1, out + err)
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

    # These need the model's commands to reach outside the worktree, which the real sandbox stops.
    def test_protected_folder_replaced_by_a_link_is_not_written_through(self):
        a = self.fake(call("run_command", cmd="rm -r tests; ln -s /etc tests"), DONE)
        self.configure(self.tier("model-a", a, tries=1))
        before = everything(self.wt)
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
        probe = (f"cat {self.home}/secret; ls {self.main}; ls {self.main}/.git; git log --oneline; "
                 f"echo x > .git && echo WROTE-DOTGIT; (echo > /dev/tcp/127.0.0.1/{port}) && echo NETWORK; "
                 f"ls {os.path.expanduser('~')} && echo REAL-HOME; echo \"env=$SECRET_VAR\"; "
                 "echo ran > /scratch/x && cat /scratch/x")
        server.script = [call("run_command", cmd=probe), FIX, DONE]
        self.configure(self.tier("model-a", server))
        r = self.run_local(env={"SECRET_VAR": "SECRET-ENV"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        seen = server.requests[1]["messages"][-1]["content"]
        self.assertIn("\nran\n", seen)                                   # the probe did run
        self.assertIn("env=\n", seen)
        for leak in ("SECRET-HOME", "SECRET-ENV", "WROTE-DOTGIT", "\nNETWORK", "app.txt", "HEAD\n", " base",
                     "\nREAL-HOME"):
            self.assertNotIn(leak, seen)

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

    def test_binds_that_would_show_git_data_or_home_are_refused(self):
        for bind, word in ((self.main, "git data"), (os.path.join(self.main, ".git", "objects"), "git data"),
                           (self.home, "home"), (self.tmp + "/absent", "does not exist")):
            self.configure(self.tier("model-a", free_url()), repos=self.repos(ro_binds=[bind]))
            r = self.run_local()
            self.assertEqual(r.returncode, 2, (bind, r.stdout))
            self.assertIn(word, r.stdout)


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

    def test_the_tools_work_and_errors_are_text(self):
        self.assertIn("hello", self.tools.call("read_file", {"path": "a.txt"}))
        self.assertIn("a.txt:1:hello", self.tools.call("grep", {"pattern": "hel"}))
        self.assertIn("edited", self.tools.call("edit_file", {"path": "a.txt", "old_string": "hello", "new_string": "hi"}))
        for name, args in (("nope", {}), ("read_file", {"bogus": 1}), ("read_file", []),
                           ("run_command", {"cmd": "x", "timeout_s": "soon"})):
            self.assertRegex(self.tools.call(name, args), "^error")


if __name__ == "__main__":
    unittest.main()
