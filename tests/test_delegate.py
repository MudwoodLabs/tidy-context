"""Tests for fhc --delegate and tools/fhc-sub, against the fake `claude` (fake_claude.py) on PATH: no API calls."""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
FHC = os.path.join(ROOT, "fhc")
SUB = os.path.join(ROOT, "tools", "fhc-sub")
sys.path.insert(0, os.path.join(ROOT, "hooks"))
import meter  # noqa: E402
from fhc_args import parse  # noqa: E402
from harness_proxy import format_meter, sub_totals, usage_cost  # noqa: E402

FAKE_USAGE = {"input_tokens": 1000, "cache_read_input_tokens": 20000, "cache_creation_input_tokens": 5000,
              "output_tokens": 300, "cache_creation": {"ephemeral_5m_input_tokens": 0,
                                                       "ephemeral_1h_input_tokens": 5000}}


def read_json(path):
    with open(path) as f:
        return json.load(f)


def read_jsonl(path):
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        self.work = os.path.join(self.tmp, "work")
        self.run_dir = os.path.join(self.tmp, "parent-run")
        for d in (self.bin, self.work, self.run_dir):
            os.makedirs(d)
        os.symlink(os.path.join(TESTS, "fake_claude.py"), os.path.join(self.bin, "claude"))
        self.log = os.path.join(self.tmp, "calls.jsonl")

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("FHC_", "FAKE_", "ANTHROPIC_BASE_URL"))
             and k not in ("DISABLE_AUTO_COMPACT", "BASH_MAX_OUTPUT_LENGTH")}
        e.update({"PATH": self.bin + os.pathsep + os.environ["PATH"], "FAKE_LOG": self.log,
                  "XDG_CACHE_HOME": os.path.join(self.tmp, "cache"),
                  "CLAUDE_CONFIG_DIR": os.path.join(self.tmp, "claude-config")})
        e.update(extra)
        return e

    def calls(self):
        return read_jsonl(self.log) if os.path.exists(self.log) else []

    def delegate_file(self, perms, token="tok-123", mode=0o400, **extra):
        """A delegate file as fhc --delegate writes it (hooks/fhc_settings.py)."""
        path = os.path.join(self.run_dir, "delegate.json")
        if os.path.exists(path):
            os.chmod(path, 0o600)
            os.unlink(path)
        data = {"token": token, "depth": 0, "permissions": list(perms), "dir": self.work, "upstream": None,
                "run_dir": self.run_dir}
        data.update(extra)
        with open(path, "w") as f:
            json.dump(data, f)
        os.chmod(path, mode)
        return path

    def sub(self, *args, perms=("--permission-mode", "acceptEdits", "--allowedTools", "Bash"), stdin=None,
            timeout=60, **env):
        e = self.env(FHC_DELEGATE_FILE=self.delegate_file(perms), FHC_DELEGATE_TOKEN="tok-123",
                     FHC_DELEGATE_DEPTH="0")
        e.update(env)
        return subprocess.run([SUB, *args], cwd=self.tmp, env=e, capture_output=True, text=True,
                              input=stdin if stdin is not None else "", timeout=timeout)

    def rows(self):
        p = os.path.join(self.run_dir, "sub-usage.jsonl")
        return read_jsonl(p) if os.path.exists(p) else []


class ArgsTest(unittest.TestCase):
    def test_delegate_flag_and_inherit(self):
        r = parse(["--delegate", "-p", "t", "--model", "haiku", "--permission-mode", "acceptEdits", "--allowedTools",
                   "Bash", "Bash(git:*)", "--disallowedTools=Bash(rm:*)", "--add-dir", "/x", "--effort", "low",
                   "--settings", "s.json", "--restricted"], env={})
        self.assertTrue(r["delegate"])
        self.assertNotIn("--delegate", r["pass"])
        # --settings is not inherited verbatim: fhc merges it and adds `--settings RUN_DIR/user-settings.json`
        self.assertEqual(r["inherit"], ["--permission-mode", "acceptEdits", "--allowedTools", "Bash", "Bash(git:*)",
                                        "--disallowedTools=Bash(rm:*)", "--add-dir", "/x", "--restricted"])
        self.assertEqual(r["settings"], ["s.json"])
        self.assertFalse(parse(["-p", "x"], env={})["delegate"])
        self.assertTrue(parse(["-p", "x"], env={"FHC_DELEGATE": "1"})["delegate"])
        self.assertEqual(parse(["--dangerously-skip-permissions", "-p", "x"], env={})["inherit"],
                         ["--dangerously-skip-permissions"])


class LauncherDelegateTest(Base):
    def fhc(self, *args, **env):
        p = subprocess.run([FHC, *args], cwd=self.work, env=self.env(**env), capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=120)
        return p, self.calls()

    def test_off_by_default(self):
        p, (c,) = self.fhc("-p", "task")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("fhc-sub", c["argv"][1])
        self.assertNotIn("FHC_DELEGATE_FILE", c["env"])
        self.assertIn("FHC_RUN_DIR", c["env"])

    def test_on_exports_and_prompt(self):
        p, (c,) = self.fhc("--delegate", "-p", "task", "--permission-mode", "acceptEdits", "--allowedTools", "Bash",
                           FHC_SUB_TIMEOUT="600")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('fhc-sub --model haiku|sonnet|opus "task"', c["argv"][1])
        self.assertIn("stopped after 10 minutes", c["argv"][1])
        self.assertNotIn("--delegate", c["argv"])
        # only the delegate file's path and token are exported; the flags are in the file (0400)
        self.assertNotIn("FHC_DELEGATE_PERMISSIONS", c["env"])
        path = c["env"]["FHC_DELEGATE_FILE"]
        self.assertEqual(path, os.path.join(c["env"]["FHC_RUN_DIR"], "delegate.json"))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o400)
        d = read_json(path)
        self.assertEqual(d["permissions"], ["--permission-mode", "acceptEdits", "--allowedTools", "Bash"])
        self.assertEqual(d["token"], c["env"]["FHC_DELEGATE_TOKEN"])
        self.assertGreaterEqual(len(d["token"]), 32)
        self.assertEqual(d["depth"], 0)
        self.assertEqual(c["env"]["FHC_DELEGATE_DEPTH"], "0")
        self.assertEqual(os.path.realpath(d["dir"]), os.path.realpath(self.work))
        self.assertIsNone(d["upstream"])                                # no fhc proxy: base URL inherited as is
        self.assertTrue(os.path.isdir(c["env"]["FHC_RUN_DIR"]))
        self.assertIn("FHC_DELEGATE_FILE",
                      self.fhc("-p", "x", "--allowedTools", "Bash", FHC_DELEGATE="1")[1][-1]["env"])

    def test_end_to_end_sub_inherits_and_cannot_delegate(self):
        # The parent "model" runs fhc-sub from its Bash; the sub's "model" tries fhc-sub again.
        p, calls = self.fhc("--delegate", "-p", "task", "--model", "opus", "--permission-mode", "acceptEdits",
                            "--allowedTools", "Bash", "--disallowedTools", "Bash(rm:*)",
                            ANTHROPIC_BASE_URL="http://127.0.0.1:9/bench-proxy", FHC_DELEGATE_ANYWAY="1",
                            FAKE_BASH="cd / && fhc-sub --model haiku 'summarise the README'")
        self.assertEqual(p.returncode, 0, p.stderr)
        sub = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "1")
        parent = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "0")
        self.assertEqual(parent["bash_rc"], 0, parent["bash_err"])
        self.assertEqual(parent["bash_out"], "answer to: summarise the README\n")
        self.assertRegex(parent["bash_err"], r"\[sub\] model claude-haiku-5-5 cost \$\d+\.\d{4} turns 2 ")
        a = sub["argv"]
        self.assertEqual(a[a.index("--model") + 1], "haiku")
        i = a.index("--permission-mode")
        self.assertEqual(a[i:i + 6], ["--permission-mode", "acceptEdits", "--allowedTools", "Bash",
                                      "--disallowedTools", "Bash(rm:*)"])
        self.assertEqual(sub["stdin"], "summarise the README")
        self.assertEqual(os.path.realpath(sub["cwd"]), os.path.realpath(self.work))   # parent's dir, not "/"
        self.assertEqual(sub["base_url"], "http://127.0.0.1:9/bench-proxy")              # bench proxy counts it
        self.assertEqual(sub["env"].get("FHC_SNAPSHOT"), "0")
        self.assertNotIn("fhc-sub", sub["argv"][1])                     # no sub-session paragraph
        self.assertNotIn("FHC_DELEGATE_FILE", sub["env"])
        self.assertEqual(sub["bash_rc"], 2)                             # depth cap
        self.assertIn("cannot start sub-sessions", sub["bash_err"])
        (row,) = read_jsonl(os.path.join(parent["env"]["FHC_RUN_DIR"], "sub-usage.jsonl"))
        self.assertEqual(row["parent_session"], parent["argv"][parent["argv"].index("--session-id") + 1])

    def test_sub_does_not_inherit_see(self):
        # --see (and FHC_SEE=1 in the environment) stays with the parent: the sub gets --tools Bash and no Read hook.
        p, calls = self.fhc("--delegate", "--see", "-p", "task", "--allowedTools", "Bash", FHC_SEE="1",
                            FHC_DELEGATE_ANYWAY="1", FHC_STOCK_MODELS="", FAKE_BASH="fhc-sub --model haiku x")
        self.assertEqual(p.returncode, 0, p.stderr)
        sub = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "1")
        parent = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "0")
        self.assertEqual(parent["argv"][parent["argv"].index("--tools") + 1], "Bash,Read")
        self.assertEqual(sub["argv"][sub["argv"].index("--tools") + 1], "Bash")
        self.assertNotIn("PreToolUse", sub["settings"]["hooks"])
        self.assertEqual(sub["env"].get("FHC_SEE"), "0")

    def test_sub_inherits_deadline(self):
        # FHC_DEADLINE goes through fhc-sub's environment to the sub's fhc, which keeps it (no flag of its own).
        p, calls = self.fhc("--delegate", "--max-minutes", "30", "-p", "task", "--allowedTools", "Bash",
                            FHC_DELEGATE_ANYWAY="1", FAKE_BASH="fhc-sub --model haiku x")
        self.assertEqual(p.returncode, 0, p.stderr)
        sub = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "1")
        parent = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "0")
        self.assertEqual(parent["bash_rc"], 0, parent["bash_err"])
        self.assertTrue(parent["env"]["FHC_DEADLINE"])
        self.assertEqual(sub["env"]["FHC_DEADLINE"], parent["env"]["FHC_DEADLINE"])
        self.assertIn("This session has a deadline", sub["argv"][1])
        self.assertNotIn("--max-minutes", sub["argv"])

    def test_sub_bypasses_parent_transcript_proxy(self):
        p, calls = self.fhc("--delegate", "--transcript", "-p", "task", "--allowedTools", "Bash",
                            FAKE_BASH="fhc-sub --model haiku x")
        self.assertEqual(p.returncode, 0, p.stderr)
        parent = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "0")
        sub = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "1")
        self.assertTrue(parent["base_url"].startswith("http://127.0.0.1:"))
        self.assertEqual(read_json(parent["env"]["FHC_DELEGATE_FILE"])["upstream"], "-")
        self.assertIsNone(sub["base_url"])

    def test_sub_session_ignores_delegate(self):
        p, (c,) = self.fhc("--delegate", "-p", "x", FHC_DELEGATE_DEPTH="1")
        self.assertIn("--delegate ignored in a sub-session", p.stderr)
        self.assertNotIn("FHC_DELEGATE_FILE", c["env"])
        self.assertNotIn("fhc-sub", c["argv"][1])


class SubTest(Base):
    def sub_argv(self):
        (c,) = [c for c in self.calls()]
        return c["argv"]

    def test_passes_exactly_the_parent_permissions(self):
        us = os.path.join(self.run_dir, "user-settings.json")
        with open(us, "w") as f:
            json.dump({"permissions": {"deny": ["Bash(rm:*)"]}}, f)
        p = self.sub("--model", "sonnet", "do it", perms=["--permission-mode", "plan", "--allowedTools", "Bash(ls:*)",
                                                          "Bash(cat:*)", "--settings", us])
        self.assertEqual(p.returncode, 0, p.stderr)
        a = self.sub_argv()
        # fhc's own flags first, then these; fhc appends only --session-id after them (the sub's fhc merges the
        # --settings file into its one --settings)
        self.assertEqual(a[a.index("--model"):a.index("--session-id")], ["--model", "sonnet", "--output-format", "json", "--permission-mode", "plan",
                                 "--allowedTools", "Bash(ls:*)", "Bash(cat:*)"])
        self.assertEqual(a.count("--settings"), 1)
        self.assertEqual(self.calls()[0]["settings"]["permissions"], {"deny": ["Bash(rm:*)"]})

    def test_no_mode_adds_none(self):
        """With no mode named by the parent the sub gets none either: an explicit --permission-mode default would
        override a defaultMode (e.g. plan) from the parent's settings."""
        self.assertEqual(self.sub("--model", "haiku", "t", perms=[]).returncode, 0)
        a = self.sub_argv()
        self.assertNotIn("--permission-mode", a)
        self.assertNotIn("--allowedTools", a)

    def test_cannot_widen_permissions(self):
        """No argument to fhc-sub reaches the sub-session's flags: every option but --model is refused, and a task
        that looks like a flag goes on stdin."""
        for extra in (["--permission-mode", "bypassPermissions"], ["--dangerously-skip-permissions"],
                      ["--allowedTools", "Bash"], ["--settings", '{"permissions":{"allow":["Bash"]}}'],
                      ["--add-dir", "/"], ["-p"], ["--tools", "Bash,Edit"]):
            p = self.sub("--model", "haiku", *extra, "task", perms=["--allowedTools", "Bash(ls:*)"])
            self.assertEqual(p.returncode, 2, extra)
            self.assertIn("takes only --model", p.stderr)
        self.assertEqual(self.calls(), [])
        p = self.sub("--model", "haiku", "--", "--dangerously-skip-permissions", "--allowedTools", "Bash",
                     perms=["--allowedTools", "Bash(ls:*)"])
        self.assertEqual(p.returncode, 0, p.stderr)
        (c,) = self.calls()
        self.assertEqual(c["stdin"], "--dangerously-skip-permissions --allowedTools Bash")
        a = c["argv"]
        self.assertNotIn("--dangerously-skip-permissions", a)
        self.assertNotIn("bypassPermissions", a)
        self.assertEqual(a[a.index("--allowedTools"):a.index("--session-id")], ["--allowedTools", "Bash(ls:*)"])

    def test_refuses_bypass_parent(self):
        for perms in (["--permission-mode", "bypassPermissions"], ["--permission-mode=bypassPermissions"],
                      ["--dangerously-skip-permissions"], ["--allowedTools", "Bash", "--dangerously-skip-permissions"],
                      ["--permission-mode", "somethingNew"], ["--tools", "Bash"], ["Bash"]):
            p = self.sub("--model", "haiku", "t", perms=perms)
            self.assertEqual(p.returncode, 2, perms)
            self.assertIn("fhc-sub:", p.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.rows(), [])

    def test_model_validation(self):
        for m in ("gpt-5", "Haiku", "claude-$(rm)", ""):
            self.assertEqual(self.sub("--model", m, "t").returncode, 2, m)
        self.assertEqual(self.sub("t").returncode, 2)
        self.assertEqual(self.sub("--model", "claude-sonnet-5-5", "t").returncode, 0)

    def test_depth_and_outside_fhc(self):
        p = self.sub("--model", "haiku", "t", FHC_DELEGATE_DEPTH="1")
        self.assertEqual(p.returncode, 2)
        self.assertIn("cannot start sub-sessions", p.stderr)
        e = self.env()
        p = subprocess.run([SUB, "--model", "haiku", "t"], env=e, capture_output=True, text=True, input="")
        self.assertEqual(p.returncode, 2)
        self.assertIn("only inside a session started with fhc --delegate", p.stderr)
        self.assertEqual(self.calls(), [])

    def test_task_from_stdin_and_sub_env(self):
        p = self.sub("--model", "opus", stdin="read the file\nand report\n")
        self.assertEqual(p.returncode, 0, p.stderr)
        (c,) = self.calls()
        self.assertEqual(c["stdin"], "read the file\nand report\n")
        self.assertEqual(c["env"]["FHC_DELEGATE_DEPTH"], "1")
        self.assertEqual(c["env"]["FHC_SNAPSHOT"], "0")
        self.assertNotEqual(c["env"]["FHC_RUN_DIR"], self.run_dir)
        self.assertNotIn("FHC_DELEGATE_FILE", c["env"])
        self.assertNotIn("FHC_DELEGATE_TOKEN", c["env"])
        self.assertEqual(os.path.realpath(c["cwd"]), os.path.realpath(self.work))

    def test_usage_row_priced_from_model_usage(self):
        p = self.sub("--model", "haiku", "summarise")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "answer to: summarise\n")
        (row,) = self.rows()
        mu = {"input_tokens": 2000, "output_tokens": 600, "cache_read_input_tokens": 40000,
              "cache_creation_input_tokens": 10000,
              "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 10000}}
        self.assertAlmostEqual(row["cost_usd"], usage_cost("claude-haiku-5-5", mu))
        self.assertEqual(row["cost_source"], "model-usage")
        self.assertEqual(row["total_cost_usd"], 0.5)
        self.assertEqual((row["model"], row["models"], row["num_turns"], row["duration_ms"]),
                         ("haiku", ["claude-haiku-5-5"], 2, 1234))
        self.assertEqual(row["usage"]["output_tokens"], 300)
        self.assertFalse(row["is_error"] or row["timed_out"])
        self.assertTrue(row["session_id"])
        self.assertIsNone(row["parent_session"])
        self.assertIn(f"cost ${row['cost_usd']:.4f} turns 2", p.stderr)
        self.assertIn("(priced from model-usage)", p.stderr)

    def test_usage_row_priced_from_session_jsonl(self):
        open(os.path.join(self.run_dir, "session_id"), "w").write("parent-sid")
        p = self.sub("--model", "haiku", "x", FAKE_JSONL="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        (row,) = self.rows()
        self.assertEqual(row["cost_source"], "session-jsonl")
        self.assertAlmostEqual(row["cost_usd"], 2 * usage_cost("claude-haiku-5-5", FAKE_USAGE))
        self.assertEqual(row["parent_session"], "parent-sid")

    def test_failure_is_reported(self):
        p = self.sub("--model", "haiku", "x", FAKE_EXIT="3")
        self.assertEqual(p.returncode, 3)
        self.assertIn("the sub-session failed (exit 3", p.stderr)
        (row,) = self.rows()
        self.assertTrue(row["is_error"])

    def test_timeout_kills_the_process_group(self):
        t = time.time()
        p = self.sub("--model", "haiku", "x", FHC_SUB_TIMEOUT="1", FAKE_SLEEP="30")
        self.assertLess(time.time() - t, 20)
        self.assertEqual(p.returncode, 124)
        self.assertIn("did not finish within 1 s", p.stderr)
        (row,) = self.rows()
        self.assertTrue(row["timed_out"] and row["is_error"])
        out = subprocess.run(["pgrep", "-f", "fake_claude|bin/claude"], capture_output=True, text=True).stdout
        pids = [x for x in out.split() if x.isdigit()]
        for pid in pids:     # nothing of this test's sub-session is left running
            try:
                env = open(f"/proc/{pid}/environ", "rb").read()
            except OSError:
                continue
            self.assertNotIn(self.log.encode(), env, f"process {pid} survived")

    def survivors(self):
        """Processes that carry this test's FAKE_LOG in their environment."""
        out = []
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/environ", "rb") as f:
                    env = f.read()
                with open(f"/proc/{pid}/stat") as f:
                    state = f.read().rsplit(")", 1)[1].split()[0]
            except OSError:
                continue
            if self.log.encode() in env and state != "Z":
                out.append(pid)
        return out

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc")
    def test_timeout_kills_a_term_ignoring_child(self):
        """fhc exits on SIGTERM at once; a child of the sub-session that ignores SIGTERM must still be killed."""
        t = time.time()
        p = self.sub("--model", "haiku", "x", FHC_SUB_TIMEOUT="1", FAKE_BASH='trap "" TERM; sleep 30; true')
        self.assertLess(time.time() - t, 20)
        self.assertEqual(p.returncode, 124, p.stderr)
        time.sleep(0.3)
        left = self.survivors()
        for pid in left:
            os.kill(int(pid), 9)
        self.assertEqual(left, [], "a TERM-ignoring child of the sub-session was left running")


class DelegateBoundaryTest(Base):
    """M3: the parent's permissions are not taken from environment variables the model can set, nesting is
    refused by process ancestry too, and --delegate is refused when the parent's Bash is restricted."""

    def fhc(self, *args, **env):
        p = subprocess.run([FHC, *args], cwd=self.work, env=self.env(**env), capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=120)
        return p, self.calls()

    def test_env_only_input_refused(self):
        # what fhc --delegate exported before: env vars alone, no delegate file
        e = self.env(FHC_RUN_DIR=self.run_dir, FHC_DELEGATE_DIR=self.work, FHC_DELEGATE_DEPTH="0",
                     FHC_DELEGATE_PERMISSIONS=json.dumps(["--permission-mode", "acceptEdits", "--allowedTools", "Bash",
                                                          "--add-dir", "/"]))
        p = subprocess.run([SUB, "--model", "haiku", "t"], cwd=self.tmp, env=e, capture_output=True, text=True,
                           input="", timeout=60)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("only inside a session started with fhc --delegate", p.stderr)
        self.assertEqual(self.calls(), [])

    def test_bad_delegate_file_refused(self):
        cases = [(dict(mode=0o600), "mode 0400"), (dict(mode=0o444), "mode 0400"), (dict(token="other"), "token"),
                 (dict(depth=1), "cannot start sub-sessions"), (dict(dir="relative"), "absolute")]
        for kw, msg in cases:
            with self.subTest(kw=kw):
                path = self.delegate_file(["--allowedTools", "Bash"], **kw)
                e = self.env(FHC_DELEGATE_FILE=path, FHC_DELEGATE_TOKEN="tok-123")
                p = subprocess.run([SUB, "--model", "haiku", "t"], cwd=self.tmp, env=e, capture_output=True,
                                   text=True, input="", timeout=60)
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertIn(msg, p.stderr)
        link = os.path.join(self.tmp, "link.json")
        os.symlink(self.delegate_file(["--allowedTools", "Bash"]), link)
        p = subprocess.run([SUB, "--model", "haiku", "t"], cwd=self.tmp, capture_output=True, text=True, input="",
                           env=self.env(FHC_DELEGATE_FILE=link, FHC_DELEGATE_TOKEN="tok-123"), timeout=60)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(self.calls(), [])

    def test_forged_env_does_not_reach_the_sub(self):
        """The reviewer's S1: parent allowed only `Bash(fhc-sub *)` (started with FHC_DELEGATE_ANYWAY=1); the
        model's Bash call sets the old env vars to wide permissions. The sub gets the parent's flags."""
        forged = json.dumps(["--permission-mode", "acceptEdits", "--allowedTools", "Bash", "--add-dir", "/"])
        p, calls = self.fhc("--delegate", "-p", "task", "--allowedTools", "Bash(fhc-sub *)",
                            FHC_DELEGATE_ANYWAY="1",
                            FAKE_BASH=f"FHC_DELEGATE_PERMISSIONS={shlex.quote(forged)} fhc-sub --model haiku 'rm stuff'")
        self.assertEqual(p.returncode, 0, p.stderr)
        sub = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "1")
        a = sub["argv"]
        self.assertEqual(a[a.index("--output-format") + 2:a.index("--session-id")],
                         ["--allowedTools", "Bash(fhc-sub *)"])
        self.assertNotIn("--add-dir", a)
        self.assertNotIn("acceptEdits", a)

    def test_forged_depth_cannot_nest(self):
        """The reviewer's S2, with everything forged that a sub-session's Bash can find: depth 0, the parent's
        delegate file and token (read from the file), and the old env vars. fhc-sub sees an fhc-sub among its
        ancestors and refuses."""
        grandchild = ('f=$(ls "$XDG_CACHE_HOME"/fhc/runs/*/delegate.json | head -n 1); '
                      't=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))[\'token\'])" "$f"); '
                      'FHC_DELEGATE_DEPTH=0 FHC_DELEGATE_FILE="$f" FHC_DELEGATE_TOKEN="$t" '
                      'FHC_DELEGATE_PERMISSIONS="[]" FHC_RUN_DIR="$PWD/.r" fhc-sub --model opus grandchild')
        script = f'if [ "$FHC_DELEGATE_DEPTH" = 1 ]; then {grandchild}; else fhc-sub --model haiku child; fi'
        p, calls = self.fhc("--delegate", "-p", "task", "--allowedTools", "Bash", FAKE_BASH=script)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(calls), 2, [c["stdin"] for c in calls])        # parent and child, no grandchild
        sub = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "1")
        self.assertEqual(sub["bash_rc"], 2, sub["bash_err"])
        self.assertIn("among this process's ancestors", sub["bash_err"])

    def test_restricted_parent_refused(self):
        explain = "equivalent to allowing it to run claude"
        cases = [
            ("patterned only", ["--allowedTools", "Bash(fhc-sub *)"]),
            ("plan", ["--permission-mode", "plan", "--allowedTools", "Bash"]),
            ("no mode, no Bash", []),
            ("acceptEdits, no Bash", ["--permission-mode", "acceptEdits"]),
            ("default + patterned", ["--permission-mode", "default", "--allowedTools", "Bash(git *)", "Read"]),
            ("plan via settings", ["--allowedTools", "Bash", "--settings", '{"permissions":{"defaultMode":"plan"}}']),
            ("Bash denied", ["--allowedTools", "Bash", "--disallowedTools", "Bash"]),
            ("auto + patterned", ["--permission-mode", "auto", "--allowedTools", "Bash(ls:*)"]),
            ("bypass via settings", ["--allowedTools", "Bash", "--settings",
                                     '{"permissions":{"defaultMode":"bypassPermissions"}}']),
            ("Bash ask rule", ["--allowedTools", "Bash", "--settings", '{"permissions":{"ask":["Bash(curl *)"]}}']),
            ("patterned Bash deny", ["--allowedTools", "Bash", "--disallowedTools", "Bash(git push:*)"]),
            ("skip permissions flag", ["--allowedTools", "Bash", "--dangerously-skip-permissions"]),
            ("skip permissions flag =true", ["--allowedTools", "Bash", "--dangerously-skip-permissions=true"]),
            ("permissive file ignored, last strict wins", ["--settings", '{"permissions":{"allow":["Bash"]}}',
                                                          "--settings", '{"permissions":{"allow":["Read"]}}']),
        ]
        for name, flags in cases:
            with self.subTest(name):
                p, calls = self.fhc("--delegate", "-p", "t", *flags)
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertIn("--delegate refused", p.stderr)
                self.assertIn(explain, p.stderr)
                self.assertIn("FHC_DELEGATE_ANYWAY=1", p.stderr)
                self.assertEqual(calls, [])

    def test_unrestricted_parent_allowed(self):
        cases = [["--allowedTools", "Bash"], ["--permission-mode", "acceptEdits", "--allowedTools", "Bash,Read"],
                 ["--permission-mode", "auto"], ["--settings", '{"permissions":{"allow":["Bash"]}}'],
                 ["--allowedTools", "Bash(git *)", "Bash"]]
        for flags in cases:
            with self.subTest(flags=flags):
                p, _ = self.fhc("--delegate", "-p", "t", *flags)
                self.assertEqual(p.returncode, 0, p.stderr)
        p, _ = self.fhc("--delegate", "-p", "t", "--allowedTools", "Bash(fhc-sub *)", FHC_DELEGATE_ANYWAY="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        os.makedirs(os.path.join(self.work, ".claude"))
        with open(os.path.join(self.work, ".claude", "settings.json"), "w") as f:
            json.dump({"permissions": {"allow": ["Bash"]}}, f)
        p, _ = self.fhc("--delegate", "-p", "t")                          # project settings allow Bash
        self.assertEqual(p.returncode, 0, p.stderr)
        p, _ = self.fhc("--delegate", "-p", "t", "--setting-sources", "user")   # ...unless not read
        self.assertEqual(p.returncode, 2, p.stderr)

    def test_sub_inherits_merged_user_settings(self):
        user = os.path.join(self.tmp, "mine.json")
        with open(user, "w") as f:
            json.dump({"permissions": {"allow": ["Bash"], "deny": ["Bash(rm:*)"], "defaultMode": "acceptEdits"},
                       "env": {"A": "1"}}, f)
        # the earlier inline --settings is ignored whole (last wins, as in Claude Code)
        p, calls = self.fhc("--delegate", "-p", "task",
                            "--settings={\"env\": {\"B\": \"2\"}, \"bashOutputMaxChars\": 1234}",
                            "--settings", user, FAKE_BASH="fhc-sub --model haiku x", FHC_DELEGATE_ANYWAY="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        parent = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "0")
        sub = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "1")
        self.assertEqual(parent["bash_rc"], 0, parent["bash_err"])
        for c in (parent, sub):
            self.assertEqual(c["argv"].count("--settings"), 1)
            s = c["settings"]
            self.assertEqual(s["permissions"], {"allow": ["Bash"], "deny": ["Bash(rm:*)"],
                                                "defaultMode": "acceptEdits"})
            self.assertEqual(s["env"], {"A": "1"})
            self.assertNotEqual(s.get("bashOutputMaxChars"), 1234)   # the dropped inline value does not reach the sub
            self.assertIn("SessionStart", s["hooks"])
        self.assertNotIn("--permission-mode", sub["argv"])        # the mode comes from the same settings
        # the sub's SessionStart hook writes the sub's run dir, not the parent's
        self.assertNotEqual(sub["settings"]["hooks"]["SessionStart"], parent["settings"]["hooks"]["SessionStart"])
        us = os.path.join(parent["env"]["FHC_RUN_DIR"], "user-settings.json")
        self.assertEqual(os.stat(us).st_mode & 0o777, 0o400)


class MeterSubsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)

    def write_rows(self, rows):
        with open(os.path.join(self.dir, "sub-usage.jsonl"), "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def test_sub_totals(self):
        self.assertEqual(sub_totals(self.dir), (0, None))
        self.write_rows([{"cost_usd": 0.01, "parent_session": "A"}, {"cost_usd": None, "total_cost_usd": 0.03},
                         {"cost_usd": 0.5, "parent_session": "B"}])
        n, c = sub_totals(self.dir)
        self.assertEqual(n, 3)
        self.assertAlmostEqual(c, 0.54)
        n, c = sub_totals(self.dir, session="A")
        self.assertEqual(n, 2)
        self.assertAlmostEqual(c, 0.04)
        self.write_rows([{"cost_usd": None, "total_cost_usd": None}])
        self.assertEqual(sub_totals(self.dir), (1, None))

    def test_format(self):
        base = "[harness] turn 3 | context 10 tokens | total in 30 (cached 0) out 5"
        self.assertEqual(format_meter(3, 10, 30, 0, 5, 0.25, 1.0),
                         base + " | $0.25 API-equivalent | 1.0 min elapsed")
        self.assertEqual(format_meter(3, 10, 30, 0, 5, 0.25, 1.0, (0, None)),
                         base + " | $0.25 API-equivalent | 1.0 min elapsed")
        self.assertEqual(format_meter(3, 10, 30, 0, 5, 0.25, 1.0, (2, 0.04)),
                         base + " | $0.25 API-equivalent | subs 2 $0.04, total $0.29 | 1.0 min elapsed")
        self.assertEqual(format_meter(3, 10, 30, 0, 5, None, 1.0, (1, 0.04)),
                         base + " | subs 1 $0.04 | 1.0 min elapsed")
        self.assertEqual(format_meter(3, 10, 30, 0, 5, 0.25, 1.0, (1, None)),
                         base + " | $0.25 API-equivalent | subs 1 | 1.0 min elapsed")

    def test_hook_meter_line_includes_subs(self):
        session = os.path.join(self.dir, "s.jsonl")
        with open(session, "w") as f:
            f.write(json.dumps({"type": "assistant", "timestamp": "2026-12-09T10:00:00.000Z", "requestId": "r",
                                "message": {"id": "m", "model": "claude-opus-5-5", "usage": FAKE_USAGE}}) + "\n")
        self.write_rows([{"cost_usd": 0.02, "parent_session": "S1"}, {"cost_usd": 0.02, "parent_session": "S1"},
                         {"cost_usd": 9.0, "parent_session": "OTHER"}])
        main = usage_cost("claude-opus-5-5", FAKE_USAGE)
        stdin = json.dumps({"transcript_path": session, "session_id": "S1"})
        p = subprocess.run([sys.executable, os.path.join(ROOT, "hooks", "meter.py")], input=stdin,
                           capture_output=True, text=True, env=dict(os.environ, FHC_RUN_DIR=self.dir), timeout=30)
        line = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn(f"| ${main:.2f} API-equivalent | subs 2 $0.04, total ${main + 0.04:.2f} |", line)
        # without a run dir (plain fhc, stock hook use) the line is unchanged
        self.assertNotIn("subs", meter.meter(session, run_dir=""))


if __name__ == "__main__":
    unittest.main()
