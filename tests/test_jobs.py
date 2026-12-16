"""Tests for hooks/jobs.py (background jobs, the meter's "ended"/"running" parts, fhc --wait), through the fhc
command the model runs, and for the meter and prompt that use it."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
FHC = os.path.join(ROOT, "fhc")
sys.path.insert(0, os.path.join(ROOT, "hooks"))
import jobs  # noqa: E402
import meter  # noqa: E402
from build_prompt import JOBS  # noqa: E402
from harness_proxy import format_meter, usage_cost  # noqa: E402


def read(path):
    with open(path) as f:
        return f.read()


class JobsTest(unittest.TestCase):
    def setUp(self):
        self.run_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.run_dir, True)

    def fhc(self, *args, run_dir=True, timeout=30):
        env = {k: v for k, v in os.environ.items() if not k.startswith("FHC_")}
        if run_dir:
            env["FHC_RUN_DIR"] = self.run_dir
        t0 = time.time()
        p = subprocess.run([FHC, *args], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                           timeout=timeout)
        return p, time.time() - t0

    def start(self, *cmd):
        p, took = self.fhc("job", "start", "--", *cmd)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertLess(took, 5, "job start must return at once")
        return p

    def until_ended(self, n=1, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if sum(1 for j in jobs.jobs(self.run_dir) if j["state"] == "ended") >= n:
                return
            time.sleep(0.05)
        self.fail("job did not end")

    def test_registry_written_and_read(self):
        p = self.start("echo out; echo err >&2; exit 3")
        self.assertIn("fhc job 1 started", p.stdout)
        self.until_ended()
        rows = [json.loads(x) for x in read(os.path.join(self.run_dir, "jobs.jsonl")).splitlines()]
        start = next(r for r in rows if r["event"] == "start")
        self.assertEqual(start["cmd"], ["bash", "-c", "echo out; echo err >&2; exit 3"])
        self.assertIsInstance(start["pid"], int)
        self.assertEqual(start["log"], os.path.join(self.run_dir, "job-1.log"))
        self.assertEqual(read(start["log"]), "out\nerr\n")
        (j,) = jobs.jobs(self.run_dir)
        self.assertEqual((j["state"], j["exit"], j["name"]), ("ended", 3, "job 1 `echo out; echo err >&2; exit 3`"))
        # several arguments: run as they are, no shell; a second job gets the next id
        self.start("sh", "-c", "exit 0")
        self.until_ended(2)
        self.assertEqual([j["exit"] for j in jobs.jobs(self.run_dir)], [3, 0])
        listing, _ = self.fhc("job", "list")
        self.assertIn("exit 3", listing.stdout)

    def test_ended_shown_once_and_running_count(self):
        self.start("sleep 30")
        self.start("exit 4")
        self.until_ended()
        first = jobs.meter_text(self.run_dir)
        self.assertRegex(first, r"^ \| ended: job 2 `exit 4` exit 4 \(\d+s\) \| running: 1$")
        self.assertEqual(jobs.meter_text(self.run_dir), " | running: 1")   # told once only
        pid = json.loads(read(os.path.join(self.run_dir, "jobs.jsonl")).splitlines()[0])["pid"]
        os.kill(pid, 15)   # the supervisor passes the stop on: exit 128 + 15
        self.until_ended(2)
        self.assertRegex(jobs.meter_text(self.run_dir), r"^ \| ended: job 1 `sleep 30` exit 143 \(\d+s\)$")
        self.assertEqual(jobs.meter_text(self.run_dir), "")

    def test_lost_supervisor_counts_as_ended(self):
        with open(os.path.join(self.run_dir, "jobs.jsonl"), "w") as f:   # a pid that is not running
            f.write(json.dumps({"event": "start", "id": "1", "name": "gone", "log": "x", "t": time.time(),
                                "pid": 2 ** 22 + 12345, "pid_start": 1}) + "\n")
        self.assertRegex(jobs.meter_text(self.run_dir), r"ended: job 1 `gone` exit \? ")
        with open(os.path.join(self.run_dir, "jobs.jsonl"), "w") as f:   # our own live pid, wrong start time
            f.write(json.dumps({"event": "start", "id": "1", "name": "reused", "log": "x", "t": time.time(),
                                "pid": os.getpid(), "pid_start": -1}) + "\n")
        if jobs.proc_start(os.getpid()) is not None:
            self.assertEqual(jobs.jobs(self.run_dir)[0]["state"], "ended")

    def test_sub_session_end_shown_once(self):
        with open(os.path.join(self.run_dir, "sub-usage.jsonl"), "w") as f:
            f.write(json.dumps({"t": 1.0, "session_id": "s1", "model": "haiku", "exit_code": 0, "wall_seconds": 75,
                                "log": "/l"}) + "\n")
        self.assertEqual(jobs.meter_text(self.run_dir), " | ended: sub haiku exit 0 (1m 15s)")
        self.assertEqual(jobs.meter_text(self.run_dir), "")

    def test_wait_returns_early_on_job_end(self):
        self.start("sleep 0.5; exit 3")
        p, took = self.fhc("--wait", "20")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertLess(took, 8)
        self.assertRegex(p.stdout, r"ended: job 1 `sleep 0.5; exit 3` exit 3 \(\d+s\), log .*job-1\.log")
        self.assertEqual(jobs.meter_text(self.run_dir), "")   # --wait told it: the meter does not repeat it

    def test_wait_times_out(self):
        self.start("sleep 30")
        p, took = self.fhc("--wait", "1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertGreaterEqual(took, 1)
        self.assertLess(took, 6)
        self.assertIn("nothing ended in 1 s; still running: 1", p.stdout)
        self.assertNotIn("ended:", p.stdout)

    def test_wait_nothing_running_returns_at_once(self):
        p, took = self.fhc("--wait", "20")
        self.assertEqual(p.returncode, 0)
        self.assertLess(took, 5)
        self.assertIn("nothing to wait for", p.stdout)

    def test_outside_session_exit_2(self):
        for args in (("--wait",), ("--wait", "1"), ("job", "start", "--", "true")):
            p, _ = self.fhc(*args, run_dir=False)
            self.assertEqual(p.returncode, 2, args)
            self.assertIn("only works inside an fhc session", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, "jobs.jsonl")))

    def test_wait_bad_and_capped_seconds(self):
        p, _ = self.fhc("--wait", "soon")
        self.assertEqual(p.returncode, 2)
        p, _ = self.fhc("--wait", "9999")
        self.assertEqual(p.returncode, 0)
        self.assertIn("waiting at most 600 s", p.stderr)


class MeterWithJobsTest(unittest.TestCase):
    def setUp(self):
        self.run_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.run_dir, True)
        fd, self.path = tempfile.mkstemp(suffix=".jsonl")
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps({"type": "assistant", "timestamp": "2026-12-09T10:00:00.000Z", "requestId": "r",
                                "message": {"id": "m", "model": "claude-opus-5-5", "usage": {
                                    "input_tokens": 10, "output_tokens": 5}}}) + "\n")
        self.addCleanup(os.remove, self.path)
        self.env = {k: os.environ.pop(k) for k in ("FHC_DEADLINE", "FHC_BUDGET_USD", "FHC_RUN_DIR") if k in os.environ}
        self.addCleanup(os.environ.update, self.env)

    def test_unchanged_without_jobs(self):
        line = meter.meter(self.path, now=0, run_dir=self.run_dir)
        self.assertTrue(line.startswith("[harness] turn 1 | context 15 tokens"), line)
        self.assertTrue(line.endswith("min elapsed"), line)
        cost = usage_cost("claude-opus-5-5", {"input_tokens": 10, "output_tokens": 5})
        self.assertEqual(line, format_meter(1, 15, 10, 0, 5, cost, 0.0, (0, None)))   # as before jobs existed
        self.assertEqual(os.listdir(self.run_dir), [])

    def test_ended_job_on_meter_line_once(self):
        with open(os.path.join(self.run_dir, "jobs.jsonl"), "w") as f:
            f.write(json.dumps({"event": "start", "id": "1", "name": "build", "t": 100.0, "pid": 1}) + "\n")
            f.write(json.dumps({"event": "end", "id": "1", "exit": 0, "t": 105.0}) + "\n")
        line = meter.meter(self.path, now=0, run_dir=self.run_dir)
        self.assertTrue(line.endswith("min elapsed | ended: job 1 `build` exit 0 (5s)"), line)
        self.assertTrue(meter.meter(self.path, now=0, run_dir=self.run_dir).endswith("min elapsed"))


class InSessionTest(unittest.TestCase):
    """The model's Bash inside an fhc session (fake claude runs FAKE_BASH with the session's environment): `fhc`
    is on PATH, FHC_RUN_DIR is set, and --wait returns when the job ends."""

    def test_job_and_wait_from_session(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        bindir, log = os.path.join(tmp, "bin"), os.path.join(tmp, "calls.jsonl")
        os.makedirs(bindir)
        os.symlink(os.path.join(TESTS, "fake_claude.py"), os.path.join(bindir, "claude"))
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("FHC_", "FAKE_")) and k not in ("ANTHROPIC_BASE_URL",)}
        env.update(PATH=bindir + os.pathsep + "/usr/bin:/bin", FAKE_LOG=log, XDG_CACHE_HOME=os.path.join(tmp, "c"),
                   FHC_JOBS="1",
                   FAKE_BASH="command -v fhc >/dev/null && fhc job start -- 'sleep 0.3; exit 3' && fhc --wait 20")
        p = subprocess.run([FHC, "-p", "task"], cwd=tmp, env=env, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        (call,) = [json.loads(x) for x in read(log).splitlines()]
        self.assertEqual(call["bash_rc"], 0, call["bash_err"])
        self.assertRegex(call["bash_out"], r"ended: job 1 `sleep 0.3; exit 3` exit 3 \(\d+s\), log ")
        self.assertIn(JOBS, call["argv"][1])


class PromptTest(unittest.TestCase):
    def test_jobs_sentence_in_freehand_prompt_only(self):
        def build(env_jobs):
            env = {k: v for k, v in os.environ.items() if k != "FHC_JOBS"}
            if env_jobs:
                env["FHC_JOBS"] = env_jobs
            return subprocess.run([sys.executable, os.path.join(ROOT, "hooks", "build_prompt.py"),
                                   os.path.join(ROOT, "prompt.md")], capture_output=True, text=True, check=True,
                                  env=env).stdout
        self.assertIn(JOBS, build("1"))
        self.assertNotIn(JOBS, build(None))   # opt-in: not added by default
        self.assertNotIn(JOBS, build("0"))
        out = build("1")
        stock = subprocess.run([sys.executable, os.path.join(ROOT, "hooks", "build_prompt.py"), "--stock",
                                "--handoff"], capture_output=True, text=True, check=True).stdout
        self.assertNotIn("fhc --wait", stock)


if __name__ == "__main__":
    unittest.main()
