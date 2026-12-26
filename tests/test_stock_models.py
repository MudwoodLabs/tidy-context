"""Tests for FHC_STOCK_MODELS (hooks/stock_models.py): the matcher, fhc's stock setup against the fake `claude`
(fake_claude.py) and fhc-sub's "setup" field. No API calls."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

os.environ["XDG_STATE_HOME"] = os.devnull      # not this machine's own models.json (fhc-model-check)
TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, os.path.join(ROOT, "hooks"))
sys.path.insert(0, TESTS)
from stock_models import DEFAULT, entries, family, is_stock, matches, resolve  # noqa: E402
from fhc_args import parse  # noqa: E402
import test_launcher  # noqa: E402
from test_delegate import Base, read_jsonl  # noqa: E402

FHC_SETUP_ONLY = ("--system-prompt", "--tools")


class MatcherTest(unittest.TestCase):
    def test_entries(self):
        self.assertEqual(entries(None), [])
        self.assertEqual(DEFAULT, "")
        self.assertEqual(entries(""), [])
        self.assertEqual(entries("  ,, "), [])
        self.assertEqual(entries("Opus, claude-sonnet-5-6  haiku"), ["opus", "claude-sonnet-5-6", "haiku"])

    def test_family(self):
        self.assertEqual(family("claude-sonnet-5-6"), "sonnet")
        self.assertEqual(family("claude-3-5-sonnet-20241022"), "sonnet")
        self.assertEqual(family("CLAUDE-HAIKU-5-5"), "haiku")
        self.assertIsNone(family("sonnet"))
        self.assertIsNone(family("claude-fable-5-1"))
        self.assertIsNone(family("gpt-sonnet"))

    def test_matches(self):
        self.assertTrue(matches("sonnet", "sonnet"))
        self.assertTrue(matches("sonnet", "Sonnet"))
        self.assertTrue(matches("SONNET", "claude-sonnet-5-6"))
        self.assertTrue(matches("sonnet", "claude-3-5-sonnet-20241022"))
        self.assertTrue(matches("haiku", "claude-haiku-5-5"))
        self.assertTrue(matches("claude-sonnet-5-6", "claude-sonnet-5-6"))
        self.assertFalse(matches("claude-sonnet-5-6", "sonnet"))        # a full id matches only that id
        self.assertFalse(matches("claude-sonnet-5-6", "claude-sonnet-4-5"))
        self.assertFalse(matches("sonnet", "claude-opus-5-5"))
        self.assertFalse(matches("sonnet", "my-sonnet"))
        self.assertFalse(matches("son", "claude-sonnet-5-6"))
        self.assertFalse(matches("", ""))

    def test_is_stock(self):
        routed = {"FHC_STOCK_MODELS": "sonnet"}
        self.assertTrue(is_stock("sonnet", routed))
        self.assertTrue(is_stock("claude-sonnet-5-6", routed))
        self.assertFalse(is_stock("haiku", routed))
        self.assertFalse(is_stock("claude-haiku-5-5", routed))
        self.assertFalse(is_stock("opus", routed))
        self.assertFalse(is_stock("claude-opus-5-5", routed))
        self.assertFalse(is_stock(None, routed))
        self.assertFalse(is_stock("", routed))
        off = {"FHC_STOCK_MODELS": ""}
        self.assertFalse(is_stock("sonnet", off))
        self.assertFalse(is_stock("haiku", off))
        self.assertTrue(is_stock("claude-opus-5-5", {"FHC_STOCK_MODELS": "opus"}))
        self.assertFalse(is_stock("sonnet", {"FHC_STOCK_MODELS": "opus"}))
        self.assertTrue(is_stock("sonnet", {"FHC_STOCK_MODELS": "opus,sonnet"}))
        self.assertTrue(is_stock("haiku", {"FHC_STOCK_MODELS": "haiku"}))
        self.assertTrue(is_stock("claude-haiku-5-5", {"FHC_STOCK_MODELS": "haiku"}))
        self.assertFalse(is_stock("sonnet", {"FHC_STOCK_MODELS": "haiku"}))


    def test_bracket_suffix(self):
        routed = {"FHC_STOCK_MODELS": "sonnet"}
        for model in ("sonnet[1m]", "claude-sonnet-5-6[1m]", "Sonnet[1M]"):
            with self.subTest(model=model):
                self.assertTrue(is_stock(model, routed))
        for model in ("opus[1m]", "haiku[1m]", "claude-opus-5-5[1m]", "[1m]"):
            with self.subTest(model=model):
                self.assertFalse(is_stock(model, routed))
        self.assertTrue(matches("claude-sonnet-5-6", "claude-sonnet-5-6[1m]"))   # a full id, with a suffix
        self.assertTrue(matches("sonnet[1m]", "sonnet[1m]"))                     # exact entry still matches
        self.assertFalse(matches("sonnet", "sonnet[1m][2m]"))                    # only one suffix comes off
        self.assertFalse(is_stock("sonnet[1m]", {"FHC_STOCK_MODELS": ""}))

    def test_opusplan(self):
        self.assertTrue(is_stock("opusplan", {"FHC_STOCK_MODELS": "sonnet"}))
        self.assertTrue(is_stock("OpusPlan", {"FHC_STOCK_MODELS": "sonnet"}))
        self.assertTrue(is_stock("opusplan[1m]", {"FHC_STOCK_MODELS": "sonnet"}))
        self.assertFalse(is_stock("opusplan", {"FHC_STOCK_MODELS": "opus"}))
        self.assertTrue(is_stock("opusplan", {"FHC_STOCK_MODELS": "opusplan"}))
        self.assertFalse(is_stock("sonnet", {"FHC_STOCK_MODELS": "opusplan"}))   # opusplan entry: only opusplan
        self.assertFalse(is_stock("opusplan", {"FHC_STOCK_MODELS": ""}))

    def test_unset_or_empty_list_routes_nothing(self):
        for env in ({}, {"FHC_STOCK_MODELS": ""}):
            for model in ("sonnet", "sonnet[1m]", "opusplan", "claude-sonnet-5-6", "haiku", "opus"):
                self.assertFalse(is_stock(model, env), (model, env))


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f)


class ResolveTest(unittest.TestCase):
    """stock_models.resolve(): the model Claude Code would start with, with temp dirs only (no real ~/.claude,
    managed paths injected)."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.start = os.path.join(self.tmp, "work")
        self.config = os.path.join(self.tmp, "config")
        self.managed = [os.path.join(self.tmp, "managed", "managed-settings.json")]
        os.makedirs(self.start)
        os.makedirs(self.config)

    def resolve(self, *args, env=None):
        return resolve(parse(list(args), env={}), env or {}, self.start, self.config, managed=self.managed)

    def user(self, model):
        write_json(os.path.join(self.config, "settings.json"), {"model": model})

    def project(self, model):
        write_json(os.path.join(self.start, ".claude", "settings.json"), {"model": model})

    def local(self, model):
        write_json(os.path.join(self.start, ".claude", "settings.local.json"), {"model": model})

    def test_nothing_anywhere(self):
        self.assertEqual(self.resolve("-p", "task"), (None, None))
        self.assertFalse(is_stock(self.resolve("-p", "task")[0], {"FHC_STOCK_MODELS": "sonnet"}))

    def test_model_flag_wins(self):
        self.user("sonnet")
        self.assertEqual(self.resolve("-p", "task", "--model", "opus", env={"ANTHROPIC_MODEL": "sonnet"}),
                         ("opus", "--model"))

    def test_env_beats_settings(self):
        self.user("opus[1m]")
        self.local("opus")
        write_json(self.managed[0], {"model": "haiku"})
        self.assertEqual(self.resolve("-p", "task", env={"ANTHROPIC_MODEL": "sonnet"}),
                         ("sonnet", "ANTHROPIC_MODEL"))

    def test_settings_flag_beats_files(self):
        self.user("opus")
        self.project("opus")
        self.local("opus")
        write_json(os.path.join(self.start, "mine.json"), {"model": "sonnet[1m]"})
        self.assertEqual(self.resolve("-p", "task", "--settings", "mine.json"),
                         ("sonnet[1m]", "--settings mine.json"))
        # only the last --settings counts, as in Claude Code
        self.assertEqual(self.resolve("--settings", "mine.json", "--settings", '{"model": "haiku"}', "-p", "t"),
                         ("haiku", "--settings"))
        # a --settings without a model falls through to the files
        self.assertEqual(self.resolve("--settings", '{"x": 1}', "-p", "t"),
                         ("opus", os.path.join(self.start, ".claude", "settings.local.json")))

    def test_managed_beats_settings_flag(self):
        write_json(self.managed[0], {"model": "haiku"})
        self.assertEqual(self.resolve("--settings", '{"model": "sonnet"}', "-p", "t"), ("haiku", self.managed[0]))

    def test_local_project_user_order(self):
        self.user("haiku")
        self.assertEqual(self.resolve("-p", "t"), ("haiku", os.path.join(self.config, "settings.json")))
        self.project("opus")
        self.assertEqual(self.resolve("-p", "t"), ("opus", os.path.join(self.start, ".claude", "settings.json")))
        self.local("sonnet")
        self.assertEqual(self.resolve("-p", "t"),
                         ("sonnet", os.path.join(self.start, ".claude", "settings.local.json")))

    def test_setting_sources(self):
        self.user("haiku")
        self.project("sonnet")
        self.local("sonnet")
        self.assertEqual(self.resolve("--setting-sources", "user", "-p", "t"),
                         ("haiku", os.path.join(self.config, "settings.json")))
        self.assertEqual(self.resolve("--setting-sources", "project", "-p", "t"),
                         ("sonnet", os.path.join(self.start, ".claude", "settings.json")))
        self.assertEqual(self.resolve("--restricted", "-p", "t"), (None, None))

    def test_empty_or_bad_model_value_skipped(self):
        self.local("")
        self.project(5)
        self.user("haiku")
        self.assertEqual(self.resolve("-p", "t"), ("haiku", os.path.join(self.config, "settings.json")))


class StockLauncherTest(unittest.TestCase):
    """fhc with and without a stock model, with test_launcher's setUp and fhc() helper. CLAUDE_CONFIG_DIR is an
    empty temp folder and ANTHROPIC_MODEL is unset unless a test sets them, so the real ~/.claude/settings.json and
    the caller's environment do not decide the setup."""
    setUp = test_launcher.LauncherTest.setUp

    def fhc(self, *args, **env):
        env.setdefault("CLAUDE_CONFIG_DIR", os.path.join(self.tmp, "config"))
        saved = os.environ.pop("ANTHROPIC_MODEL", None)
        try:
            return test_launcher.LauncherTest.fhc(self, *args, **env)
        finally:
            if saved is not None:
                os.environ["ANTHROPIC_MODEL"] = saved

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
        p, calls, run = self.fhc("-p", "task", "--model", "sonnet", FHC_STOCK_MODELS="sonnet")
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
                               FAKE_CREATE_AT="3", FAKE_HANDOFFS="1", FHC_STOCK_MODELS="sonnet")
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
        p, calls, _ = self.fhc("--model", "sonnet", FHC_STOCK_MODELS="sonnet")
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
        p, calls, _ = self.fhc("-p", "task", "--model", "sonnet", "--model", "opus", FHC_STOCK_MODELS="sonnet")
        self.assert_fhc_setup(calls[-1])
        p, calls, _ = self.fhc("-p", "task", "--model", "opus", "--model=claude-sonnet-5-6",
                               FHC_STOCK_MODELS="sonnet")
        self.assert_stock_setup(calls[-1])
        self.assertIn("model claude-sonnet-5-6", p.stderr)

    def test_opus_and_no_model_keep_fhc_setup(self):
        for args in (("--model", "opus"), ()):
            with self.subTest(args=args):
                p, calls, _ = self.fhc("-p", "task", *args, FHC_STOCK_MODELS="sonnet")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assert_fhc_setup(calls[-1])
                self.assertNotIn("FHC_STOCK_MODELS", p.stderr)
                self.assertNotIn("stock", p.stderr)

    def test_default_routes_nothing(self):
        # FHC_STOCK_MODELS unset (fhc() strips FHC_* from the environment)
        for model in ("haiku", "opus", "sonnet", "sonnet[1m]", "opusplan"):
            with self.subTest(model=model):
                p, calls, _ = self.fhc("-p", "task", "--model", model)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assert_fhc_setup(calls[-1])
                self.assertNotIn("stock", p.stderr)

    def test_default_sonnet_id_runs_freehand_and_setup_file_says_so(self):
        p, (c,), run = self.fhc("-p", "task", "--model", "claude-sonnet-5-6")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("FHC_STOCK_MODELS", c["env"])                 # really unset
        self.assertEqual(test_launcher.read(os.path.join(run, "setup")), "freehand claude-sonnet-5-6\n")
        self.assert_fhc_setup(c)
        self.assertEqual(c["argv"][c["argv"].index("--model") + 1], "claude-sonnet-5-6")
        self.assertNotIn("stock", p.stderr)

    def test_sonnet_entry_routes_sonnet_only(self):
        for model in ("haiku", "claude-haiku-5-5"):
            with self.subTest(model=model):
                p, calls, _ = self.fhc("-p", "task", "--model", model, FHC_STOCK_MODELS="sonnet")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assert_fhc_setup(calls[-1])
                self.assertNotIn("stock", p.stderr)
        for model in ("sonnet", "claude-sonnet-5-6"):
            with self.subTest(model=model):
                p, calls, _ = self.fhc("-p", "task", "--model", model, FHC_STOCK_MODELS="sonnet")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assert_stock_setup(calls[-1])
                self.assertIn("model " + model, p.stderr)

    def test_model_inside_prompt_text_is_not_read(self):
        p, calls, _ = self.fhc("-p", "--model", "opus", "--", "--model", "sonnet", FHC_STOCK_MODELS="sonnet")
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
                               "--allowedTools", "Bash", FHC_STOCK_MODELS="sonnet")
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
                               FHC_OWN_ENV="BASH_MAX_OUTPUT_LENGTH DISABLE_AUTO_COMPACT",
                               FHC_STOCK_MODELS="sonnet")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_stock_setup(calls[-1])
        self.assertNotIn("FHC_OWN_ENV", calls[-1]["env"])
        # ...but what the user set before fhc stays.
        p, calls, _ = self.fhc("-p", "task", "--model", "sonnet", DISABLE_AUTO_COMPACT="1",
                               FHC_STOCK_MODELS="sonnet")
        self.assertEqual(calls[-1]["env"].get("DISABLE_AUTO_COMPACT"), "1")
        p, calls, _ = self.fhc("-p", "task", "--model", "opus", DISABLE_AUTO_COMPACT="1",
                               FHC_STOCK_MODELS="sonnet")
        self.assertEqual(calls[-1]["env"]["FHC_OWN_ENV"], "BASH_MAX_OUTPUT_LENGTH")   # not the user's one
        p, calls, _ = self.fhc("-p", "task", "--model", "opus", FHC_STOCK_MODELS="sonnet")
        self.assertEqual(calls[-1]["env"]["FHC_OWN_ENV"], "BASH_MAX_OUTPUT_LENGTH DISABLE_AUTO_COMPACT")

    def test_panel_exec_follows_the_rule(self):
        p, calls, _ = self.fhc("--print", "--model", "sonnet", "--done", "true", FHC_PANEL="1",
                               FHC_STOCK_MODELS="sonnet")
        self.assertEqual(p.returncode, 0, p.stderr)
        (c,) = calls
        self.assert_stock_setup(c)
        a = c["argv"]
        appended = a[a.index("--append-system-prompt") + 1]
        self.assertIn("Make sure it passes before you finish", appended)   # panel: not headless
        self.assertNotIn("FHC_HANDOFF", appended)
        p, calls, _ = self.fhc("--print", "--model", "opus", FHC_PANEL="1", FHC_STOCK_MODELS="sonnet")
        self.assert_fhc_setup(calls[-1])

    def resolved_lines(self, p):
        return [line for line in p.stderr.splitlines() if line.startswith("fhc: no --model;")]

    def test_bracket_suffix_runs_stock(self):
        for model in ("sonnet[1m]", "claude-sonnet-5-6[1m]", "opusplan"):
            with self.subTest(model=model):
                shutil.rmtree(os.path.join(self.tmp, "cache", "fhc", "runs"), ignore_errors=True)  # one run dir
                p, calls, run = self.fhc("-p", "task", "--model", model, FHC_STOCK_MODELS="sonnet")
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assert_stock_setup(calls[-1])
                self.assertIn("model " + model, p.stderr)
                self.assertEqual(self.resolved_lines(p), [])          # an explicit --model: no resolution line
                self.assertEqual(test_launcher.read(os.path.join(run, "setup")), "stock %s\n" % model)

    def test_no_model_anthropic_model_env_runs_stock(self):
        p, calls, run = self.fhc("-p", "task", ANTHROPIC_MODEL="sonnet", FHC_STOCK_MODELS="sonnet")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_stock_setup(calls[-1])
        self.assertNotIn("--model", calls[-1]["argv"])
        self.assertEqual(self.resolved_lines(p), ["fhc: no --model; Claude Code would use sonnet "
                                                  "(from ANTHROPIC_MODEL): running stock Claude Code"])
        self.assertEqual(test_launcher.read(os.path.join(run, "setup")), "stock sonnet\n")

    def test_no_model_user_settings_opus_keeps_fhc(self):
        cfg = os.path.join(self.tmp, "cfg")
        write_json(os.path.join(cfg, "settings.json"), {"model": "opus[1m]"})
        p, calls, run = self.fhc("-p", "task", CLAUDE_CONFIG_DIR=cfg, FHC_STOCK_MODELS="sonnet")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_fhc_setup(calls[-1])
        self.assertEqual(self.resolved_lines(p), ["fhc: no --model; Claude Code would use opus[1m] (from %s): "
                                                  "keeping the FreeHand setup" % os.path.join(cfg, "settings.json")])
        self.assertNotIn("FHC_STOCK_MODELS", p.stderr)
        self.assertEqual(test_launcher.read(os.path.join(run, "setup")), "freehand opus[1m]\n")

    def test_no_model_project_settings_sonnet_runs_stock(self):
        write_json(os.path.join(self.work, ".claude", "settings.json"), {"model": "sonnet[1m]"})
        p, calls, _ = self.fhc("-p", "task", FHC_STOCK_MODELS="sonnet")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_stock_setup(calls[-1])
        (line,) = self.resolved_lines(p)
        self.assertIn("sonnet[1m] (from %s)" % os.path.join(os.path.realpath(self.work), ".claude", "settings.json"), line)

    def test_no_model_nothing_set_prints_nothing(self):
        p, calls, run = self.fhc("-p", "task", FHC_STOCK_MODELS="sonnet")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assert_fhc_setup(calls[-1])
        self.assertEqual(self.resolved_lines(p), [])
        self.assertNotIn("Claude Code would use", p.stderr)
        self.assertEqual(test_launcher.read(os.path.join(run, "setup")), "freehand\n")

    def test_setup_file_for_explicit_fhc_model(self):
        p, calls, run = self.fhc("-p", "task", "--model", "haiku", FHC_STOCK_MODELS="sonnet")
        self.assert_fhc_setup(calls[-1])
        self.assertEqual(test_launcher.read(os.path.join(run, "setup")), "freehand haiku\n")


class SubSetupTest(Base):
    def test_row_and_line_have_setup(self):
        for model, env, want in (("haiku", {}, "fhc"), ("haiku", {"FHC_STOCK_MODELS": "haiku"}, "stock"),
                                 ("sonnet", {}, "fhc"), ("opus", {}, "fhc"), ("claude-sonnet-5-6", {}, "fhc"),
                                 ("sonnet", {"FHC_STOCK_MODELS": "sonnet"}, "stock"),
                                 ("opus", {"FHC_STOCK_MODELS": "sonnet"}, "fhc"),
                                 ("claude-sonnet-5-6", {"FHC_STOCK_MODELS": "sonnet"}, "stock")):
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
                           cwd=self.work, env=self.env(FAKE_BASH="fhc-sub --model sonnet x", FHC_STOCK_MODELS="sonnet"),
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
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
