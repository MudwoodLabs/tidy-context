import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import prove_fixture  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROVE = os.path.join(ROOT, "tools", "fhc-prove")
HOOK = os.path.join(ROOT, "hooks", "read_images_only.py")


def have_playwright():
    if not shutil.which("node"):
        return False
    r = subprocess.run(["node", "-e", "require('playwright')"], capture_output=True)
    return r.returncode == 0


PLAYWRIGHT = have_playwright()


def readf(path):
    with open(path) as f:
        return f.read()


def writef(path, text):
    with open(path, "w") as f:
        f.write(text)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def port_answers(port):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        opener.open("http://127.0.0.1:%d/" % port, timeout=1)
        return True
    except Exception:
        return False


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie is dead for our purposes
    try:
        with open("/proc/%d/stat" % pid) as f:
            return f.read().split(") ")[1][0] != "Z"
    except OSError:
        return True


# A sitecustomize.py for fhc-prove: Popen returns only once GO exists, so a signal sent before that arrives after the
# child has started and before fhc-prove has recorded it. GAP gets the command, proof that the shim was active.
GAP_SHIM = """import os, subprocess, time
CMD, GAP, GO = %r
init = subprocess.Popen.__init__

def slow_init(self, args, *a, **kw):
    init(self, args, *a, **kw)
    if args == CMD and kw.get("shell") and kw.get("start_new_session"):
        with open(GAP, "a") as f:
            f.write(args)
        deadline = time.time() + 60
        while not os.path.exists(GO):
            if time.time() > deadline:
                with open(GAP, "a") as f:
                    f.write(" (gap ended without the test)")
                break
            time.sleep(0.05)

subprocess.Popen.__init__ = slow_init
"""


class ProveBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = os.path.realpath(self.tmp.name)
        self.repo = os.path.join(t, "repo")
        self.out = os.path.join(t, "out")
        self.port = free_port()
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

    def make(self, variant, commit_change=True):
        self.base, self.change = prove_fixture.make(self.repo, self.port, variant, commit_change, env=self.env)

    def prove(self, *extra, change=True, out=True):
        if not out:   # default output dir inside the repo
            self.out = os.path.join(self.repo, ".fhc", "proof", "only")
            os.makedirs(os.path.dirname(self.out), exist_ok=True)
            with open(os.path.join(self.out + ".txt"), "w") as f:
                f.write("an earlier proof: must not end up in the change\n")
        args = [sys.executable, PROVE, "--repo", self.repo, "--base", self.base, *extra]
        args += ["--out", self.out] if out else []
        if change and self.change:
            args += ["--change", self.change]
        r = subprocess.run(args, capture_output=True, text=True, env=self.env, timeout=240)
        summary = None
        if not out:
            made = [d for d in os.listdir(os.path.dirname(self.out)) if not d.endswith(".txt")]
            self.out = os.path.join(os.path.dirname(self.out), made[0]) if made else self.out
        p = os.path.join(self.out, "proof.json")
        if os.path.exists(p):
            with open(p) as f:
                summary = json.load(f)
        return r, summary

    def checks(self, summary):
        return {c["name"]: c["ok"] for c in summary["checks"]}

    def git(self, *a):
        return subprocess.run(["git", *a], cwd=self.repo, capture_output=True, text=True, env=self.env).stdout

    def assert_clean_after(self):
        self.assertEqual(len(self.git("worktree", "list").strip().splitlines()), 1)
        self.assertFalse(port_answers(self.port), "app still serving after fhc-prove exited")


class TestsOnly(ProveBase):
    def test_tests_only_happy(self):
        self.make("no-demo")
        r, s = self.prove()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(s["verdict"], "pass")
        self.assertIsNone(s["visual"])
        self.assertIn("seeded or fake data", r.stdout)
        page = readf(os.path.join(self.out, "index.html"))
        self.assertIn("PROOF PASSED", page)
        self.assertIn("seeded or fake data", page)
        self.assert_clean_after()

    def test_targeted_passes_on_base_fails_proof(self):
        self.make("already-passing")   # base already has the fix; the change only edits the heading
        r, s = self.prove("--no-visual")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(s["verdict"], "fail")
        c = self.checks(s)
        self.assertFalse(c["targeted test fails before the change"])
        self.assertTrue(c["targeted test passes after the change"])
        self.assertIn("PASSED on base", r.stdout)
        self.assertIn("PROOF FAILED", readf(os.path.join(self.out, "index.html")))
        self.assert_clean_after()

    def test_working_tree_change_leaves_checkout_untouched(self):
        self.make("no-demo", commit_change=False)
        with open(os.path.join(self.repo, "scratch.txt"), "w") as f:
            f.write("untracked\n")
        writef(os.path.join(self.repo, ".gitignore"), "__pycache__/\n")   # .fhc/proof/ NOT ignored
        status = lambda: "\n".join(l for l in self.git("status", "--porcelain=v2", "--branch",
                                                        "--untracked-files=all").splitlines()
                                   if ".fhc/proof/" not in l)
        before = (status(),
                  self.git("stash", "list"), self.git("ls-files", "-s"), self.git("for-each-ref"),
                  self.git("worktree", "list"), self.git("diff"))
        r, s = self.prove(change=False, out=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(s["change"]["ref"], "working tree")
        self.assertTrue(s["repo"] in self.out and "/.fhc/proof/" in self.out)
        tree = subprocess.run(["git", "ls-tree", "-r", "--name-only", s["change"]["sha"]], cwd=self.repo,
                              capture_output=True, text=True).stdout.split()
        self.assertIn(".fhc/proof.json", tree)
        self.assertIn("scratch.txt", tree)
        self.assertFalse([p for p in tree if p.startswith(".fhc/proof/")], tree)
        after = (status(),
                 self.git("stash", "list"), self.git("ls-files", "-s"), self.git("for-each-ref"),
                 self.git("worktree", "list"), self.git("diff"))
        self.assertEqual(before, after)

    def test_tests_files_copied_into_base(self):
        self.make("no-demo")
        # the change adds a new test file; without tests.files base fails only because it is missing
        with open(os.path.join(self.repo, "test_new.py"), "w") as f:
            f.write("import unittest, app\n\nclass N(unittest.TestCase):\n"
                    "    def test_total(self):\n        self.assertEqual(app.total(app.load_seed()), 4250)\n")
        spec_path = os.path.join(self.repo, ".fhc", "proof.json")
        spec = json.loads(readf(spec_path))
        spec["tests"]["targeted"] = "python3 -m unittest test_new.N.test_total"
        writef(spec_path, json.dumps(spec))
        self.change = None
        r, s = self.prove(change=False)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(any("missing on base" in n for n in s["notes"]), s["notes"])
        shutil.rmtree(self.out)
        spec["tests"]["files"] = ["test_new.py"]
        writef(spec_path, json.dumps(spec))
        r, s = self.prove(change=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(s["notes"], [])
        log = readf(os.path.join(self.out, "logs", "base-targeted.log"))
        self.assertIn("AssertionError: 3000 != 4250", log)

    def test_spec_errors_exit_2(self):
        self.make("no-demo")
        os.remove(os.path.join(self.repo, ".fhc", "proof.json"))
        r, _ = self.prove()
        self.assertEqual(r.returncode, 2)
        self.assertIn("cannot read spec", r.stderr)
        with open(os.path.join(self.repo, ".fhc", "proof.json"), "w") as f:
            json.dump({"tests": {"full": "true"}}, f)
        r, _ = self.prove()
        self.assertEqual(r.returncode, 2)
        self.assertIn("targeted", r.stderr)


@unittest.skipUnless(PLAYWRIGHT, "node with playwright not available")
class Visual(ProveBase):
    def test_happy_path(self):
        self.make("happy")
        r, s = self.prove()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(s["verdict"], "pass")
        self.assertTrue(all(self.checks(s).values()))
        for side in ("base", "change"):
            v = s["visual"][side]
            self.assertEqual([x["name"] for x in v["shots"]], ["order-summary", "after-details"])
            for x in v["shots"]:
                with open(os.path.join(self.out, x["file"]), "rb") as f:
                    self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
            self.assertTrue(v["video"].endswith(".webm"))
            size = os.path.getsize(os.path.join(self.out, v["video"]))
            self.assertTrue(0 < size < 32 * 1024 * 1024, size)
        self.assertNotIn("identical", " ".join(s["notes"]))
        page = readf(os.path.join(self.out, "index.html"))
        for needle in ('src="base/order-summary.png"', 'src="change/order-summary.png"',
                       'src="change/video.webm"', "<details>", "seeded or fake data"):
            self.assertIn(needle, page)
        self.assertNotIn('src="/', page)       # images and videos are referenced relatively
        self.assert_clean_after()

    def test_demo_crash_fails_proof(self):
        self.make("demo-crash")
        r, s = self.prove()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        c = self.checks(s)
        self.assertTrue(c["targeted test fails before the change"])
        self.assertFalse(c["demo ran on base"])
        self.assertFalse(c["demo ran on change"])
        v = s["visual"]["change"]
        self.assertIn("demo blew up on purpose", v["error"])
        self.assertEqual([x["name"] for x in v["shots"]], ["loaded", "at-error"])
        self.assertTrue(v["video"])
        self.assert_clean_after()

    def test_app_never_ready(self):
        self.make("never-ready")
        r, s = self.prove()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        for side in ("base", "change"):
            v = s["visual"][side]
            self.assertFalse(v["ready"])
            self.assertIn("never answered", v["error"])
            pid = int(readf(os.path.join(self.out, side + ".pid")))
            self.assertFalse(pid_alive(pid), "setup process %d left running" % pid)
        self.assert_clean_after()

    def test_refuses_when_port_already_taken(self):
        self.make("happy")
        squatter = subprocess.Popen([sys.executable, "-m", "http.server", str(self.port), "--bind", "127.0.0.1"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(squatter.wait)
        self.addCleanup(squatter.kill)
        for _ in range(50):
            if port_answers(self.port):
                break
            time.sleep(0.1)
        r, s = self.prove()
        self.assertEqual(r.returncode, 1)
        self.assertIn("already answering", s["visual"]["base"]["error"])


class Robustness(ProveBase):
    def test_repo_hooks_do_not_run(self):
        """The throwaway worktrees are created and removed with the repository's git hooks off."""
        self.make("no-demo")
        marker = os.path.join(os.path.realpath(self.tmp.name), "hook-ran")
        hook = os.path.join(self.repo, ".git", "hooks", "post-checkout")
        writef(hook, "#!/bin/sh\necho \"$PWD\" >> '%s'\n" % marker)
        os.chmod(hook, 0o755)
        r, s = self.prove("--no-visual")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(os.path.exists(marker), "post-checkout ran: " + (readf(marker) if os.path.exists(marker)
                                                                           else ""))
        self.assert_clean_after()

    def interrupt(self, sig, ignore_at_start=False, stage="targeted", in_gap=False):
        """Start fhc-prove with a targeted test (or, with stage="setup", an app) that hangs, send sig once it runs,
        and check that fhc-prove exits and leaves no worktree, temp dir or started process behind. With in_gap, sig
        arrives before fhc-prove has recorded the process (see GAP_SHIM)."""
        self.make("no-demo")
        t = os.path.realpath(self.tmp.name)
        pidfile = os.path.join(t, "test.pid")
        tmpdir = os.path.join(t, "tmp")
        os.makedirs(tmpdir)
        spec = os.path.join(t, "spec.json")
        hang = "echo $$ > '%s'; exec sleep 60" % pidfile
        if stage == "setup":        # never answers, so the demo (and playwright) is never reached
            demo = os.path.join(t, "demo.js")
            writef(demo, "")
            writef(spec, json.dumps({"tests": {"targeted": "true"}, "setup": hang, "demo": demo,
                                     "url": "http://127.0.0.1:%d/" % self.port}))
        else:
            writef(spec, json.dumps({"tests": {"targeted": hang, "timeout": 120}}))
        env = dict(self.env, TMPDIR=tmpdir)
        gap, go = os.path.join(t, "gap"), os.path.join(t, "go")
        if in_gap:
            shim = os.path.join(t, "shim")
            os.makedirs(shim)
            writef(os.path.join(shim, "sitecustomize.py"), GAP_SHIM % ((hang, gap, go),))
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [shim, env.get("PYTHONPATH")]))
        args = [sys.executable, PROVE, "--repo", self.repo, "--base", self.base, "--change", self.change,
                "--spec", spec, "--out", self.out]

        def pre():
            if ignore_at_start:     # what a non-interactive shell does for a background job
                signal.signal(signal.SIGINT, signal.SIG_IGN)

        def kill_started():         # however the test ends
            if os.path.exists(pidfile) and readf(pidfile).strip() and pid_alive(int(readf(pidfile))):
                os.kill(int(readf(pidfile)), signal.SIGKILL)
        self.addCleanup(kill_started)
        p = subprocess.Popen(args, env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, preexec_fn=pre)
        try:
            deadline = time.time() + 60
            while not (os.path.exists(pidfile) and readf(pidfile).strip()) and time.time() < deadline:
                time.sleep(0.1)
            test_pid = int(readf(pidfile))
            while in_gap and not (os.path.exists(gap) and readf(gap)) and time.time() < deadline:
                time.sleep(0.1)
            p.send_signal(sig)
            writef(go, "")
            try:
                out, err = p.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()
                out, err = p.communicate()
                self.fail("fhc-prove still running 20 s after signal %d" % sig)
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate()
        if in_gap:
            self.assertEqual(readf(gap) if os.path.exists(gap) else None, hang, "the shim did not widen the gap")
        self.assertFalse(pid_alive(test_pid), "the %s command was left running" % stage)
        self.assertEqual(os.listdir(tmpdir), [], "temp dir left behind")
        self.assertEqual(len(self.git("worktree", "list").strip().splitlines()), 1, "worktrees left registered")
        self.assertIn("interrupted", err)
        self.assertEqual(p.returncode, 130)

    def test_sighup_cleans_up(self):
        self.interrupt(signal.SIGHUP)

    def test_sigint_cleans_up_even_if_ignored_at_start(self):
        self.interrupt(signal.SIGINT, ignore_at_start=True)

    def test_sigterm_cleans_up(self):
        self.interrupt(signal.SIGTERM)

    def test_signal_before_test_command_is_recorded(self):
        self.interrupt(signal.SIGTERM, in_gap=True)

    def test_signal_before_app_is_recorded(self):
        self.interrupt(signal.SIGTERM, stage="setup", in_gap=True)


class ReadImagesOnlyHook(unittest.TestCase):
    PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    FILES = {
        "a.png": PNG,
        "b.JPG": b"\xff\xd8\xff\xe0" + b"\x00" * 32,
        "c.jpeg": b"\xff\xd8\xff\xdb" + b"\x00" * 32,
        "d.gif": b"GIF89a" + b"\x00" * 32,
        "e.webp": b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32,
        "notes.txt": b"secret\n",
        "fake.png": b"just text pretending\n",
        "real-png.txt": PNG,
        "doc.pdf": b"%PDF-1.4\n",
        "jpeg-as.png": b"\xff\xd8\xff\xe0" + b"\x00" * 32,
        "empty.png": b"",
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = os.path.realpath(self.tmp.name)
        for name, data in self.FILES.items():
            with open(os.path.join(self.d, name), "wb") as f:
                f.write(data)
        os.makedirs(os.path.join(self.d, "dir.png"))
        os.symlink(os.path.join(self.d, "notes.txt"), os.path.join(self.d, "link.png"))
        os.symlink(os.path.join(self.d, "a.png"), os.path.join(self.d, "link-to-png.png"))

    def run_hook(self, payload, raw=None):
        data = raw if raw is not None else json.dumps(payload)
        return subprocess.run([sys.executable, HOOK], input=data, capture_output=True, text=True)

    def read(self, path, cwd=None):
        return self.run_hook({"hook_event_name": "PreToolUse", "tool_name": "Read", "cwd": cwd or self.d,
                              "tool_input": {"file_path": path}})

    def assert_allowed(self, r):
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stdout + r.stderr)

    def assert_denied(self, r):
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse")
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertTrue(out["permissionDecisionReason"])
        self.assertNotIn("updatedInput", out)
        return out["permissionDecisionReason"]

    def test_images_allowed(self):
        for name in ("a.png", "b.JPG", "c.jpeg", "d.gif", "e.webp", "link-to-png.png"):
            with self.subTest(name=name):
                self.assert_allowed(self.read(os.path.join(self.d, name)))

    def test_relative_path_uses_cwd(self):
        self.assert_allowed(self.read("a.png"))
        self.assert_denied(self.read("notes.txt"))

    def test_non_images_denied(self):
        for name in ("notes.txt", "fake.png", "real-png.txt", "doc.pdf", "jpeg-as.png", "empty.png",
                     "dir.png", "link.png", "missing.png", "missing.txt"):
            with self.subTest(name=name):
                self.assert_denied(self.read(os.path.join(self.d, name)))
        self.assertIn("contents are not PNG", self.assert_denied(self.read(os.path.join(self.d, "fake.png"))))
        self.assertIn("Bash", self.assert_denied(self.read(os.path.join(self.d, "notes.txt"))))

    def test_missing_file_path_denied(self):
        self.assert_denied(self.run_hook({"tool_name": "Read", "tool_input": {}}))

    def test_other_tools_untouched(self):
        r = self.run_hook({"tool_name": "Bash", "tool_input": {"command": "cat notes.txt"}})
        self.assert_allowed(r)

    def test_bad_input_blocks(self):
        r = self.run_hook(None, raw="not json")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout, "")

    def test_unexpected_input_blocks(self):
        """Every unexpected input denies (exit 2), never fails open with exit 1 or 0."""
        payloads = [
            {"tool_name": "Read", "cwd": 5, "tool_input": {"file_path": "a.png"}},
            {"tool_name": "Read", "cwd": None, "tool_input": {"file_path": "a.png"}},
            {"tool_name": "Read", "cwd": "relative/dir", "tool_input": {"file_path": "a.png"}},
            {"tool_name": "Read", "tool_input": {"file_path": "a.png"}},
            {"tool_name": ["Read"], "tool_input": {"file_path": os.path.join(self.d, "a.png")}},
            {"tool_input": {"file_path": os.path.join(self.d, "notes.txt")}},
            {"tool_name": "Read", "cwd": self.d, "tool_input": {"file_path": "a\u0000.png"}},
            [1, 2],
            "Read",
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                r = self.run_hook(payload)
                if r.returncode == 0:      # a deny decision on stdout is also a deny
                    self.assert_denied(r)
                else:
                    self.assertEqual(r.returncode, 2, r.stderr)
                    self.assertEqual(r.stdout, "")


if __name__ == "__main__":
    unittest.main()
