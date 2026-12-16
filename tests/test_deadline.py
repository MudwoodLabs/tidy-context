"""Tests for the optional deadline (fhc --deadline HH:MM / --max-minutes N): flag parsing and the HH:MM rollover in
hooks/fhc_args.py, the meter text in both meters (hooks/meter.py and the proxy's meter_line, through the shared
harness_proxy.format_meter), and the prompt sentence from hooks/build_prompt.py. The launcher side (FHC_DEADLINE
exported, flags not passed to claude) is in test_launcher.py; sub-sessions in test_delegate.py."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
HOOKS = os.path.join(ROOT, "hooks")
sys.path.insert(0, HOOKS)
sys.path.insert(0, TESTS)
import meter  # noqa: E402
from fhc_args import ArgError, parse  # noqa: E402
from harness_proxy import deadline_text, format_meter  # noqa: E402
from build_prompt import DEADLINE  # noqa: E402
from test_meter import U2, assistant  # noqa: E402

NOW = datetime(2026, 12, 15, 14, 30, 20)   # a naive local time, as fhc_args reads the clock


def p(*argv, env=None, now=NOW):
    return parse(list(argv), env={} if env is None else env, now=now)


def at(y, mo, d, h, mi):
    return int(datetime(y, mo, d, h, mi).timestamp())


class FlagTest(unittest.TestCase):
    def test_both_forms_removed_and_converted(self):
        for argv in (["--deadline", "15:00"], ["--deadline=15:00"]):
            with self.subTest(argv=argv):
                r = p("-p", "task", *argv, "--model", "haiku")
                self.assertEqual(r["pass"], ["-p", "task", "--model", "haiku"])
                self.assertEqual(r["base"], ["-p", "--model", "haiku"])
                self.assertEqual(r["deadline"], at(2026, 12, 15, 15, 0))
                self.assertTrue(r["deadline_flag"])
        for argv in (["--max-minutes", "45"], ["--max-minutes=45"]):
            with self.subTest(argv=argv):
                r = p(*argv, "-p", "task")
                self.assertEqual(r["pass"], ["-p", "task"])
                self.assertEqual(r["deadline"], int(NOW.timestamp()) + 45 * 60)

    def test_hhmm_rolls_to_tomorrow(self):
        self.assertEqual(p("--deadline", "09:05")["deadline"], at(2026, 12, 16, 9, 5))
        self.assertEqual(p("--deadline", "14:30")["deadline"], at(2026, 12, 16, 14, 30))   # 20 s ago: tomorrow
        self.assertEqual(p("--deadline", "14:31")["deadline"], at(2026, 12, 15, 14, 31))
        self.assertEqual(p("--deadline", "0:00", now=datetime(2026, 12, 31, 23, 0))["deadline"],
                         at(2027, 1, 1, 0, 0))                                             # across a year end

    def test_none_without_flag(self):
        r = p("-p", "task")
        self.assertIsNone(r["deadline"])
        self.assertFalse(r["deadline_flag"])

    def test_bad_values(self):
        for argv in (["--deadline"], ["--deadline", "24:00"], ["--deadline", "12:60"], ["--deadline", "12"],
                     ["--deadline", "noon"], ["--deadline=12:5"], ["--deadline", "-1:00"], ["--max-minutes"],
                     ["--max-minutes", "0"], ["--max-minutes", "1.5"], ["--max-minutes", "-5"],
                     ["--max-minutes=x"], ["--max-minutes", "99999"]):
            with self.subTest(argv=argv), self.assertRaises(ArgError):
                p(*argv, "-p", "x")
        with self.assertRaises(ArgError):
            p("-p", "x", env={"FHC_DEADLINE": "soon"})

    def test_both_given_is_an_error(self):
        for argv in (["--deadline", "15:00", "--max-minutes", "10"], ["--max-minutes=10", "--deadline=15:00"]):
            with self.subTest(argv=argv), self.assertRaisesRegex(ArgError, "cannot both be given"):
                p(*argv)

    def test_inherited_and_earlier_wins(self):
        parent = at(2026, 12, 15, 15, 0)
        env = {"FHC_DEADLINE": str(parent)}
        r = p("-p", "x", env=env)
        self.assertEqual((r["deadline"], r["deadline_flag"]), (parent, False))
        self.assertEqual(p("--max-minutes", "10", env=env)["deadline"], int(NOW.timestamp()) + 600)   # own earlier
        self.assertEqual(p("--max-minutes", "60", env=env)["deadline"], parent)                     # parent earlier

    def test_cli_exit_2(self):
        for argv in (["--deadline", "25:00"], ["--max-minutes", "5", "--deadline", "10:00"]):
            with self.subTest(argv=argv):
                r = subprocess.run([sys.executable, os.path.join(HOOKS, "fhc_args.py"), *argv, "-p", "x"],
                                   capture_output=True, text=True, env={"PATH": os.environ["PATH"]})
                self.assertEqual(r.returncode, 2)
                self.assertIn("fhc: --", r.stderr)


class MeterTextTest(unittest.TestCase):
    def test_text(self):
        self.assertEqual(deadline_text(1000 + 12 * 60, 1000), "12 min left")
        self.assertEqual(deadline_text(1000 + 11 * 60 + 1, 1000), "12 min left")   # rounded up
        self.assertEqual(deadline_text(1030, 1000), "1 min left")
        self.assertEqual(deadline_text(1000, 1000), "deadline passed just now")
        self.assertEqual(deadline_text(1000, 1000 + 3 * 60 + 59), "deadline passed 3 min ago")

    def test_format_meter(self):
        plain = format_meter(3, 10, 30, 0, 5, 0.25, 1.0)
        self.assertEqual(format_meter(3, 10, 30, 0, 5, 0.25, 1.0, deadline=None, now=0), plain)
        self.assertEqual(format_meter(3, 10, 30, 0, 5, 0.25, 1.0, deadline=1000 + 600, now=1000),
                         plain + " | 10 min left")

    def hook_line(self, env):
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(assistant("m1", "r1", U2, ts="2026-12-09T10:00:00.000Z")) + "\n")
        self.addCleanup(os.remove, path)
        t0 = meter.parse_ts("2026-12-09T10:00:00.000Z")
        with mock.patch.dict(os.environ, env):
            if "FHC_DEADLINE" not in env:
                os.environ.pop("FHC_DEADLINE", None)
            return meter.meter(path, now=t0 + 120, run_dir=tempfile.gettempdir() + "/no-such-fhc-run"), t0

    def test_hook_meter(self):
        plain, t0 = self.hook_line({})
        self.assertTrue(plain.endswith("| 2.0 min elapsed"), plain)
        left, _ = self.hook_line({"FHC_DEADLINE": str(int(t0) + 120 + 12 * 60)})
        self.assertEqual(left, plain + " | 12 min left")
        passed, _ = self.hook_line({"FHC_DEADLINE": str(int(t0) + 120 - 3 * 60)})
        self.assertEqual(passed, plain + " | deadline passed 3 min ago")
        bad, _ = self.hook_line({"FHC_DEADLINE": "garbage"})
        self.assertEqual(bad, plain)


class ProxyMeterTest(unittest.TestCase):
    """The proxy's meter_line (what it appends to the request) carries the same text as the hook meter."""

    def load(self):
        with mock.patch.dict(os.environ, {"FHC_TRANSCRIPT": os.path.join(tempfile.gettempdir(), "no-fhc.json")}):
            spec = importlib.util.spec_from_file_location("harness_proxy_deadline", os.path.join(HOOKS,
                                                                                                 "harness_proxy.py"))
            hp = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(hp)
        hp.S.update(turn=2, last_ctx=100, **{"in": 300}, cached=0, out=20, cost=0.5, cost_known=True,
                    t0=time.time() - 60)
        hp.NUDGE = 0
        return hp

    def line(self, hp, deadline):
        env = {"FHC_RUN_DIR": tempfile.gettempdir() + "/no-such-fhc-run"}
        if deadline is not None:
            env["FHC_DEADLINE"] = str(deadline)
        with mock.patch.dict(os.environ, env):
            if deadline is None:
                os.environ.pop("FHC_DEADLINE", None)
            return hp.meter_line()

    def test_proxy_meter_line(self):
        hp = self.load()
        plain = self.line(hp, None)
        self.assertRegex(plain, r"^\[harness\] turn 2 \| .* min elapsed$")
        left = self.line(hp, int(time.time()) + 12 * 60 - 30)
        self.assertTrue(left.endswith(" min elapsed | 12 min left"), left)
        passed = self.line(hp, int(time.time()) - 3 * 60 - 10)
        self.assertTrue(passed.endswith(" min elapsed | deadline passed 3 min ago"), passed)


class PromptTest(unittest.TestCase):
    def build(self, *args):
        with tempfile.TemporaryDirectory() as t:
            env = dict(os.environ, HOME=t, FHC_SKILLS="0")
            env.pop("CLAUDE_CONFIG_DIR", None)
            return subprocess.run([sys.executable, os.path.join(HOOKS, "build_prompt.py"), *args], cwd=t, env=env,
                                  capture_output=True, text=True, check=True).stdout

    def test_sentence_only_with_deadline_and_last(self):
        md = os.path.join(ROOT, "prompt.md")
        for extra in ([], ["--handoff", "--done", "make test", "--headless"], ["--delegate"]):
            with self.subTest(extra=extra):
                without = self.build(md, *extra)
                self.assertNotIn(DEADLINE, without)
                with_d = self.build(md, *extra, "--deadline")
                self.assertTrue(with_d.endswith("\n\n" + DEADLINE + "\n"), with_d[-300:])
                self.assertEqual(with_d, without[:-1] + "\n\n" + DEADLINE + "\n")   # only appended
        self.assertIn("make test", self.build(md, "--done", "make test", "--deadline").split(DEADLINE)[0])

    def test_stock_ignores_it(self):
        self.assertEqual(self.build("--stock", "--handoff", "--deadline"), self.build("--stock", "--handoff"))


if __name__ == "__main__":
    unittest.main()
