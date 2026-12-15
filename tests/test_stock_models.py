"""Tests for FHC_STOCK_MODELS (hooks/stock_models.py): the matcher, fhc's stock setup against the fake `claude`
(fake_claude.py) and fhc-sub's "setup" field. No API calls."""
import json
import os
import subprocess
import sys
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, os.path.join(ROOT, "hooks"))
sys.path.insert(0, TESTS)
from stock_models import DEFAULT, entries, family, is_stock, matches  # noqa: E402
import test_launcher  # noqa: E402
from test_delegate import Base, read_jsonl  # noqa: E402

FHC_SETUP_ONLY = ("--system-prompt", "--tools")


class MatcherTest(unittest.TestCase):
    def test_entries(self):
        self.assertEqual(entries(None), ["sonnet"])
        self.assertEqual(DEFAULT, "sonnet")
        self.assertEqual(entries(""), [])
        self.assertEqual(entries("  ,, "), [])
        self.assertEqual(entries("Opus, claude-sonnet-5-5  haiku"), ["opus", "claude-sonnet-5-5", "haiku"])

    def test_family(self):
        self.assertEqual(family("claude-sonnet-5-5"), "sonnet")
        self.assertEqual(family("claude-3-5-sonnet-20241022"), "sonnet")
        self.assertEqual(family("CLAUDE-HAIKU-5-5"), "haiku")
        self.assertIsNone(family("sonnet"))
        self.assertIsNone(family("claude-fable-5-1"))
        self.assertIsNone(family("gpt-sonnet"))

    def test_matches(self):
        self.assertTrue(matches("sonnet", "sonnet"))
        self.assertTrue(matches("sonnet", "Sonnet"))
        self.assertTrue(matches("SONNET", "claude-sonnet-5-5"))
        self.assertTrue(matches("sonnet", "claude-3-5-sonnet-20241022"))
        self.assertTrue(matches("haiku", "claude-haiku-5-5"))
        self.assertTrue(matches("claude-sonnet-5-5", "claude-sonnet-5-5"))
        self.assertFalse(matches("claude-sonnet-5-5", "sonnet"))        # a full id matches only that id
        self.assertFalse(matches("claude-sonnet-5-5", "claude-sonnet-4-5"))
        self.assertFalse(matches("sonnet", "claude-opus-5-5"))
        self.assertFalse(matches("sonnet", "my-sonnet"))
        self.assertFalse(matches("son", "claude-sonnet-5-5"))
        self.assertFalse(matches("", ""))

    def test_is_stock(self):
        unset = {}
        self.assertTrue(is_stock("sonnet", unset))
        self.assertTrue(is_stock("claude-sonnet-5-5", unset))
        self.assertFalse(is_stock("haiku", unset))
        self.assertFalse(is_stock("claude-haiku-5-5", unset))
        self.assertFalse(is_stock("opus", unset))
        self.assertFalse(is_stock("claude-opus-5-5", unset))
        self.assertFalse(is_stock(None, unset))
        self.assertFalse(is_stock("", unset))
        off = {"FHC_STOCK_MODELS": ""}
        self.assertFalse(is_stock("sonnet", off))
        self.assertFalse(is_stock("haiku", off))
        self.assertTrue(is_stock("claude-opus-5-5", {"FHC_STOCK_MODELS": "opus"}))
        self.assertFalse(is_stock("sonnet", {"FHC_STOCK_MODELS": "opus"}))
        self.assertTrue(is_stock("sonnet", {"FHC_STOCK_MODELS": "opus,sonnet"}))
        self.assertTrue(is_stock("haiku", {"FHC_STOCK_MODELS": "haiku"}))
        self.assertTrue(is_stock("claude-haiku-5-5", {"FHC_STOCK_MODELS": "haiku"}))
        self.assertFalse(is_stock("sonnet", {"FHC_STOCK_MODELS": "haiku"}))


class StockLauncherTest(unittest.TestCase):
    """fhc with and without a stock model, with test_launcher's setUp and fhc() helper."""
    setUp = test_launcher.LauncherTest.setUp
    fhc = test_launcher.LauncherTest.fhc

    def assert_fhc_setup(self, c):
        a = c["argv"]
        self.assertEqual(a[:2], ["--system-prompt", a[1]])
        self.assertEqual(a[2:4], ["--tools", "Bash"])
        self.assertNotIn("--append-system-prompt", a)
        self.assertIn("PostToolUse", c["settings"]["hooks"])
        self.assertIn("bashOutputMaxChars", c["settings"])
        self.assertEqual(c["env"].get("DISABLE_AUTO_COMPACT"), "1")
        self.assertIn("BASH_MAX_OUTPUT_LENGTH", c["env"])

    def assert_stock_setup(self, c):
        a = c["argv"]
        for flag in FHC_SETUP_ONLY:
            self.assertNotIn(flag, a)
        self.assertNotIn("PostToolUse", c["settings"]["hooks"])
        self.assertIn("SessionStart", c["settings"]["hooks"])
        self.assertNotIn("bashOutputMaxChars", c["settings"])
        self.assertNotIn("DISABLE_AUTO_COMPACT", c["env"])
        self.assertNotIn("BASH_MAX_OUTPUT_LENGTH", c["env"])
        self.assertIn("--strict-mcp-config", a)                       # MCP stripping kept

    def test_sonnet_headless_is_stock_with_handoff_paragraph(self):
        p, calls, run = self.fhc("-p", "task", "--model", "sonnet")
        self.assertEqual(p.returncode, 0, p.stderr)
        (c,) = calls
        self.assert_stock_setup(c)
        a = c["argv"]
        appended = a[a.index("--append-system-prompt") + 1]
        self.assertIn("FHC_HANDOFF", appended)
        self.assertNotIn("FreeHand", appended)
        self.assertNotIn("[harness]", appended)
        self.assertEqual(c["handoff_env"], os.path.join(run, "handoff.md"))
        sid = a[a.index("--session-id") + 1]
        self.assertEqual(test_launcher.read(os.path.join(run, "session_id")), sid)   # SessionStart hook ran
        lines = [line for line in p.stderr.splitlines() if "FHC_STOCK_MODELS" in line]
        self.assertEqual(len(lines), 1, p.stderr)
        self.assertIn("model sonnet", lines[0])
        self.assertIn("stock Claude Code", lines[0])
        self.assertIn("FHC_STOCK_MODELS= (empty) turns this off", lines[0])

    def test_sonnet_done_and_follow_ups_stay_stock(self):
        p, calls, _ = self.fhc("--done", "test -f done.txt", "-p", "task", "--model", "sonnet",
                               FAKE_CREATE_AT="3", FAKE_HANDOFFS="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(calls), 3)                                # first run, handoff, check resume
        for c in calls:
            self.assert_stock_setup(c)
            a = c["argv"]
            appended = a[a.index("--append-system-prompt") + 1]
            self.assertIn("test -f done.txt", appended)
            self.assertIn("# Finish check", appended)
            self.assertIn("FHC_HANDOFF", appended)
            self.assertEqual(a[a.index("--model") + 1], "sonnet")
        self.assertIn("--resume", calls[2]["argv"])
        self.assertEqual(calls[1]["stdin"], "note from call 1\n")
        self.assertEqual(len([x for x in p.stderr.splitlines() if "FHC_STOCK_MODELS" in x]), 1, p.stderr)

    def test_sonnet_interactive_without_done_appends_nothing(self):
        p, calls, _ = self.fhc("--model", "sonnet")
        self.assertEqual(p.returncode, 0, p.stderr)
        (c,) = calls
        self.assert_stock_setup(c)
        self.assertNotIn("--append-system-prompt", c["argv"])
        self.assertIsNone(c["handoff_env"])

    def test_equals_form_and_last_model_counts(self):
        p, calls, _ = self.fhc("-p", "task", "--model=haiku", FHC_STOCK_MODELS="haiku")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_stock_setup(calls[-1])
        self.assertIn("model haiku", p.stderr)
        p, calls, _ = self.fhc("-p", "task", "--model", "sonnet", "--model", "opus")
        self.assert_fhc_setup(calls[-1])
        p, calls, _ = self.fhc("-p", "task", "--model", "opus", "--model=claude-sonnet-5-5")
        self.assert_stock_setup(calls[-1])
        self.assertIn("model claude-sonnet-5-5", p.stderr)

    def test_opus_and_no_model_keep_fhc_setup(self):
        for args in (("--model", "opus"), ()):
            with self.subTest(args=args):
                p, calls, _ = self.fhc("-p", "task", *args)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assert_fhc_setup(calls[-1])
                self.assertNotIn("FHC_STOCK_MODELS", p.stderr)
                self.assertNotIn("stock", p.stderr)

    def test_default_routes_sonnet_only(self):
        # FHC_STOCK_MODELS unset (fhc() strips FHC_* from the environment): haiku runs the FreeHand setup
        for model in ("haiku", "claude-haiku-5-5"):
            with self.subTest(model=model):
                p, calls, _ = self.fhc("-p", "task", "--model", model)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assert_fhc_setup(calls[-1])
                self.assertNotIn("stock", p.stderr)
        for model in ("sonnet", "claude-sonnet-5-5"):
            with self.subTest(model=model):
                p, calls, _ = self.fhc("-p", "task", "--model", model)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assert_stock_setup(calls[-1])
                self.assertIn("model " + model, p.stderr)

    def test_model_inside_prompt_text_is_not_read(self):
        p, calls, _ = self.fhc("-p", "--model", "opus", "--", "--model", "sonnet")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_fhc_setup(calls[-1])

    def test_empty_turns_it_off(self):
        p, calls, _ = self.fhc("-p", "task", "--model", "sonnet", FHC_STOCK_MODELS="")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_fhc_setup(calls[-1])
        self.assertNotIn("FHC_STOCK_MODELS", p.stderr)
        p, calls, _ = self.fhc("-p", "task", "--model", "opus", FHC_STOCK_MODELS="opus")
        self.assert_stock_setup(calls[-1])

    def test_transcript_and_delegate_ignored(self):
        p, calls, _ = self.fhc("--transcript", "--delegate", "-p", "task", "--model", "sonnet",
                               "--allowedTools", "Bash")
        self.assertEqual(p.returncode, 0, p.stderr)
        (c,) = calls
        self.assert_stock_setup(c)
        self.assertFalse((c["base_url"] or "").startswith("http://127.0.0.1"))     # no proxy
        self.assertNotIn("FHC_DELEGATE_FILE", c["env"])
        notes = [line for line in p.stderr.splitlines() if "ignored" in line]
        self.assertEqual(len(notes), 1, p.stderr)
        self.assertIn("--transcript and --delegate", notes[0])

    def test_inherited_fhc_env_dropped_user_env_kept(self):
        # A stock session started inside an fhc session does not inherit what that session's fhc exported...
        p, calls, _ = self.fhc("-p", "task", "--model", "sonnet", DISABLE_AUTO_COMPACT="1",
                               BASH_MAX_OUTPUT_LENGTH="40000",
                               FHC_OWN_ENV="BASH_MAX_OUTPUT_LENGTH DISABLE_AUTO_COMPACT")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_stock_setup(calls[-1])
        self.assertNotIn("FHC_OWN_ENV", calls[-1]["env"])
        # ...but what the user set before fhc stays.
        p, calls, _ = self.fhc("-p", "task", "--model", "sonnet", DISABLE_AUTO_COMPACT="1")
        self.assertEqual(calls[-1]["env"].get("DISABLE_AUTO_COMPACT"), "1")
        p, calls, _ = self.fhc("-p", "task", "--model", "opus", DISABLE_AUTO_COMPACT="1")
        self.assertEqual(calls[-1]["env"]["FHC_OWN_ENV"], "BASH_MAX_OUTPUT_LENGTH")   # not the user's one
        p, calls, _ = self.fhc("-p", "task", "--model", "opus")
        self.assertEqual(calls[-1]["env"]["FHC_OWN_ENV"], "BASH_MAX_OUTPUT_LENGTH DISABLE_AUTO_COMPACT")

    def test_panel_exec_follows_the_rule(self):
        p, calls, _ = self.fhc("--print", "--model", "sonnet", "--done", "true", FHC_PANEL="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        (c,) = calls
        self.assert_stock_setup(c)
        a = c["argv"]
        appended = a[a.index("--append-system-prompt") + 1]
        self.assertIn("Make sure it passes before you finish", appended)   # panel: not headless
        self.assertNotIn("FHC_HANDOFF", appended)
        p, calls, _ = self.fhc("--print", "--model", "opus", FHC_PANEL="1")
        self.assert_fhc_setup(calls[-1])


class SubSetupTest(Base):
    def test_row_and_line_have_setup(self):
        for model, env, want in (("haiku", {}, "fhc"), ("haiku", {"FHC_STOCK_MODELS": "haiku"}, "stock"),
                                 ("sonnet", {}, "stock"), ("opus", {}, "fhc"), ("sonnet", {"FHC_STOCK_MODELS": ""}, "fhc"),
                                 ("claude-sonnet-5-5", {}, "stock")):
            with self.subTest(model=model, env=env):
                p = self.sub("--model", model, "t", **env)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(self.rows()[-1]["setup"], want)
                self.assertRegex(p.stderr, r"\[sub\] model \S+ cost \S+ turns 2 time \d+s setup %s\b" % want)
                c = self.calls()[-1]
                self.assertEqual("--system-prompt" in c["argv"], want == "fhc")

    def test_end_to_end_stock_sub_drops_parent_fhc_env(self):
        p = subprocess.run([os.path.join(ROOT, "fhc"), "--delegate", "-p", "task", "--model", "opus",
                            "--allowedTools", "Bash", "--permission-mode", "acceptEdits"],
                           cwd=self.work, env=self.env(FAKE_BASH="fhc-sub --model sonnet x"), capture_output=True,
                           text=True, stdin=subprocess.DEVNULL, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr)
        calls = self.calls()
        parent = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "0")
        sub = next(c for c in calls if c["env"].get("FHC_DELEGATE_DEPTH") == "1")
        self.assertEqual(parent["bash_rc"], 0, parent["bash_err"])
        self.assertEqual(parent["env"].get("DISABLE_AUTO_COMPACT"), "1")
        self.assertNotIn("DISABLE_AUTO_COMPACT", sub["env"])
        self.assertNotIn("BASH_MAX_OUTPUT_LENGTH", sub["env"])
        self.assertNotIn("--system-prompt", sub["argv"])
        self.assertIn("setup stock", parent["bash_err"])
        (row,) = read_jsonl(os.path.join(parent["env"]["FHC_RUN_DIR"], "sub-usage.jsonl"))
        self.assertEqual(row["setup"], "stock")


if __name__ == "__main__":
    unittest.main()
