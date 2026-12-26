"""Tests for hooks/newest_models.py and the swap of older model ids in fhc (hooks/fhc_args.py) and fhc-sub. Run
against the fake `claude` (fake_claude.py); no API calls."""
import os
import sys
import unittest

os.environ["XDG_STATE_HOME"] = os.devnull      # this machine's own models.json must not decide these tests
TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, os.path.join(ROOT, "hooks"))
sys.path.insert(0, TESTS)
from fhc_args import parse  # noqa: E402
from newest_models import NEWEST, family, newest, note  # noqa: E402
import test_launcher  # noqa: E402
from test_delegate import Base  # noqa: E402


class TableTest(unittest.TestCase):
    def test_table(self):
        self.assertEqual(NEWEST, {"fable": "claude-fable-5-2", "mythos": "claude-mythos-5-2",
                                  "opus": "claude-opus-5-6", "sonnet": "claude-sonnet-5-6",
                                  "haiku": "claude-haiku-5-5"})

    def test_family(self):
        self.assertEqual(family("claude-fable-5-1"), "fable")
        self.assertEqual(family("claude-mythos-5"), "mythos")
        self.assertEqual(family("claude-3-5-sonnet-20241022"), "sonnet")
        self.assertEqual(family("CLAUDE-OPUS-4-8[1m]"), "opus")
        self.assertIsNone(family("claude-instant-1"))
        self.assertIsNone(family("opus"))
        self.assertIsNone(family("anthropic.claude-opus-4-8"))


class SwapTest(unittest.TestCase):
    def test_older_ids_swapped(self):
        for old, new in (("claude-fable-5-1", "claude-fable-5-2"), ("claude-fable-5", "claude-fable-5-2"),
                         ("claude-mythos-5-1", "claude-mythos-5-2"), ("claude-opus-5", "claude-opus-5-6"),
                         ("claude-opus-4-8", "claude-opus-5-6"), ("claude-sonnet-5", "claude-sonnet-5-6"),
                         ("claude-sonnet-4-6", "claude-sonnet-5-6"), ("claude-haiku-4-5", "claude-haiku-5-5"),
                         ("claude-3-5-sonnet-20241022", "claude-sonnet-5-6"), ("Claude-Opus-4-6", "claude-opus-5-6"),
                         ("claude-opus-4-6[1m]", "claude-opus-5-6[1m]"),
                         ("claude-opus-4-5@20251101", "claude-opus-5-6")):
            with self.subTest(old=old):
                self.assertEqual(newest(old), new)

    def test_kept(self):
        for model in ("fable", "opus", "sonnet", "haiku", "best", "opusplan", "default", "sonnet[1m]",
                      "claude-fable-5-2", "claude-mythos-5-2", "claude-opus-5-6", "claude-sonnet-5-6",
                      "claude-haiku-5-5", "CLAUDE-OPUS-5-6", "claude-opus-5-6[1m]", "claude-instant-1",
                      "anthropic.claude-opus-4-8", "global.anthropic.claude-fable-5-1",
                      "", None):
            with self.subTest(model=model):
                self.assertIsNone(newest(model))

    def test_note(self):
        n = note("fhc", "claude-fable-5-1", "claude-fable-5-2")
        self.assertTrue(n.startswith("fhc: claude-fable-5-1 is not the newest fable model; running claude-fable-5-2"))
        self.assertNotIn("\n", n)


class ArgsTest(unittest.TestCase):
    def test_parse_swaps_pass_and_base(self):
        r = parse(["-p", "task", "--model", "claude-fable-5-1", "--effort", "high"], env={})
        self.assertEqual(r["model"], "claude-fable-5-2")
        self.assertEqual(r["swapped"], [("claude-fable-5-1", "claude-fable-5-2")])
        self.assertEqual(r["pass"], ["-p", "task", "--model", "claude-fable-5-2", "--effort", "high"])
        self.assertEqual(r["base"], ["-p", "--model", "claude-fable-5-2", "--effort", "high"])

    def test_equals_form(self):
        r = parse(["--model=claude-opus-4-8", "-p", "t"], env={})
        self.assertEqual(r["pass"][0], "--model=claude-opus-5-6")
        self.assertEqual(r["model"], "claude-opus-5-6")

    def test_aliases_and_newest_untouched(self):
        for m in ("opus", "fable", "claude-sonnet-5-6"):
            r = parse(["--model", m], env={})
            self.assertEqual(r["pass"], ["--model", m])
            self.assertEqual(r["swapped"], [])

    def test_prompt_words_not_swapped(self):
        r = parse(["-p", "claude-opus-4-8", "--", "--model", "claude-opus-4-8"], env={})
        self.assertEqual(r["pass"], ["-p", "claude-opus-4-8", "--", "--model", "claude-opus-4-8"])
        self.assertIsNone(r["model"])


class LauncherSwapTest(unittest.TestCase):
    setUp = test_launcher.LauncherTest.setUp      # borrowed, not subclassed: LauncherTest's tests run once
    fhc = test_launcher.LauncherTest.fhc

    def test_fhc_runs_newest(self):
        p, calls, _ = self.fhc("-p", "task", "--model", "claude-fable-5-1")
        self.assertEqual(p.returncode, 0, p.stderr)
        (c,) = calls
        a = c["argv"]
        self.assertEqual(a[a.index("--model") + 1], "claude-fable-5-2")
        self.assertNotIn("claude-fable-5-1", a)
        lines = [x for x in p.stderr.splitlines() if "is not the newest" in x]
        self.assertEqual(lines, [note("fhc", "claude-fable-5-1", "claude-fable-5-2")])

    def test_follow_up_runs_keep_newest(self):
        p, calls, _ = self.fhc("--done", "test -f done.txt", "-p", "task", "--model", "claude-haiku-4-5",
                               FAKE_CREATE_AT="2")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertGreaterEqual(len(calls), 2)
        for c in calls:
            a = c["argv"]
            self.assertEqual(a[a.index("--model") + 1], "claude-haiku-5-5")
        self.assertEqual(len([x for x in p.stderr.splitlines() if "is not the newest" in x]), 1, p.stderr)

    def test_older_sonnet_swapped_then_routed_stock(self):
        p, calls, _ = self.fhc("-p", "task", "--model", "claude-sonnet-5", FHC_STOCK_MODELS="sonnet")
        self.assertEqual(p.returncode, 0, p.stderr)
        a = calls[-1]["argv"]
        self.assertEqual(a[a.index("--model") + 1], "claude-sonnet-5-6")
        self.assertNotIn("--system-prompt", a)                        # stock Claude Code (FHC_STOCK_MODELS)
        self.assertIn("model claude-sonnet-5-6 is in FHC_STOCK_MODELS", p.stderr)

    def test_alias_passes_through(self):
        p, calls, _ = self.fhc("-p", "task", "--model", "opus")
        self.assertEqual(p.returncode, 0, p.stderr)
        a = calls[-1]["argv"]
        self.assertEqual(a[a.index("--model") + 1], "opus")
        self.assertNotIn("is not the newest", p.stderr)


class SubSwapTest(Base):
    def test_sub_runs_newest_and_logs_it(self):
        p = self.sub("--model", "claude-opus-4-8", "t")
        self.assertEqual(p.returncode, 0, p.stderr)
        (c,) = self.calls()
        a = c["argv"]
        self.assertEqual(a[a.index("--model") + 1], "claude-opus-5-6")
        lines = [x for x in p.stderr.splitlines() if "is not the newest" in x]
        self.assertEqual(lines, [note("fhc-sub", "claude-opus-4-8", "claude-opus-5-6")])   # fhc adds none
        (row,) = self.rows()
        self.assertEqual(row["model"], "claude-opus-5-6")

    def test_sub_alias_untouched(self):
        p = self.sub("--model", "haiku", "t")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("is not the newest", p.stderr)


if __name__ == "__main__":
    unittest.main()
