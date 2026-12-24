"""Tests for the fhc launcher's loop (finish check, handoff, session ids, argument pass-through), run against a
fake `claude` (fake_claude.py) on PATH, so no API calls are made."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
FHC = os.path.join(os.path.dirname(TESTS), "fhc")
sys.path.insert(0, os.path.join(os.path.dirname(TESTS), "hooks"))
from build_prompt import DEADLINE, SEE  # noqa: E402


def read(path):
    with open(path) as f:
        return f.read()


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = os.path.join(self.tmp, "bin")
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(self.bin)
        os.makedirs(self.work)
        os.symlink(os.path.join(TESTS, "fake_claude.py"), os.path.join(self.bin, "claude"))
        self.log = os.path.join(self.tmp, "calls.jsonl")

    def fhc(self, *args, script=FHC, **env):
        # Clean env: a test run from inside an fhc session inherits ANTHROPIC_BASE_URL (the outer proxy) etc.
        e = {k: v for k, v in os.environ.items()
             if not k.startswith(("FHC_", "FAKE_")) and k not in ("ANTHROPIC_BASE_URL", "DISABLE_AUTO_COMPACT",
                                                                         "BASH_MAX_OUTPUT_LENGTH")}
        e.update({"PATH": self.bin + os.pathsep + os.environ["PATH"], "FAKE_LOG": self.log,
                  "XDG_CACHE_HOME": os.path.join(self.tmp, "cache")}, **env)
        p = subprocess.run([script, *args], cwd=self.work, env=e, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=60)
        calls = [json.loads(line) for line in read(self.log).splitlines()] if os.path.exists(self.log) else []
        runs = os.listdir(os.path.join(self.tmp, "cache", "fhc", "runs"))
        return p, calls, os.path.join(self.tmp, "cache", "fhc", "runs", runs[0])

    def test_default_no_proxy_hook_meter(self):
        p, calls, _ = self.fhc("-p", "task", "--model", "haiku", "--allowedTools", "Bash", FHC_STOCK_MODELS="")
        self.assertEqual(p.returncode, 0, p.stderr)
        (c,) = calls
        self.assertFalse((c["base_url"] or "").startswith("http://127.0.0.1"))
        self.assertIn("PostToolUse", c["settings"]["hooks"])
        self.assertIn("SessionStart", c["settings"]["hooks"])
        argv = c["argv"]
        self.assertEqual(argv[:2], ["--system-prompt", argv[1]])
        self.assertNotIn("editable context", argv[1])
        self.assertIn("After each tool call", argv[1])
        self.assertIn("FHC_HANDOFF", argv[1])
        self.assertIn("--session-id", argv)
        self.assertEqual(argv[10:16], ["-p", "task", "--model", "haiku", "--allowedTools", "Bash"])
        self.assertEqual(argv[4:8], ["--strict-mcp-config", "--no-chrome", "--disallowedTools", "mcp__*"])

    def test_interactive_has_no_handoff(self):
        _, calls, _ = self.fhc("--model", "haiku", FHC_STOCK_MODELS="")
        self.assertEqual(calls[0]["argv"][0], "--system-prompt")
        self.assertNotIn("FHC_HANDOFF", calls[0]["argv"][1])
        self.assertIsNone(calls[0]["handoff_env"])

    def test_transcript_flag_starts_proxy_without_hook_meter(self):
        p, calls, run = self.fhc("--transcript", "-p", "task")
        self.assertEqual(p.returncode, 0, p.stderr)
        (c,) = calls
        self.assertTrue(c["base_url"].startswith("http://127.0.0.1:"))
        self.assertNotIn("PostToolUse", c["settings"]["hooks"])
        self.assertIn("editable context is stored in " + os.path.join(run, "transcript.json"), c["argv"][1])
        self.assertNotIn("--transcript", c["argv"])

    def test_done_resumes_same_session_until_pass(self):
        p, calls, run = self.fhc("--done", "test -f done.txt", "-p", "just reply", "--model", "haiku",
                                 FAKE_CREATE_AT="2")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(calls), 2)
        sid = calls[0]["argv"][calls[0]["argv"].index("--session-id") + 1]
        second = calls[1]["argv"]
        self.assertEqual(second[second.index("--resume") + 1], sid)
        self.assertNotIn("just reply", second)
        self.assertIn("attempt 1 of 3", calls[1]["stdin"])
        self.assertIn("Command: test -f done.txt", calls[1]["stdin"])
        self.assertIn("Exit code: 1", calls[1]["stdin"])
        self.assertIn("test -f done.txt", calls[0]["argv"][1])          # prompt paragraph
        rows = [line.split("\t") for line in read(os.path.join(run, "checks.tsv")).splitlines()]
        self.assertEqual([r[3] for r in rows], ["1", "0"])

    def test_done_gives_up_after_tries(self):
        p, calls, run = self.fhc("--done", "exit 7", "--done-tries", "2", "-p", "x")
        self.assertEqual(p.returncode, 7)
        self.assertEqual(len(calls), 2)
        self.assertIn("giving up", p.stderr)

    def test_done_interactive_does_not_resume(self):
        p, calls, _ = self.fhc("--done", "false")
        self.assertEqual(p.returncode, 1)
        self.assertEqual(len(calls), 1)
        self.assertIn("not resumed automatically", p.stderr)

    def test_continue_resumes_the_recorded_session(self):
        p, calls, _ = self.fhc("-c", "-p", "more", "--done", "test -f done.txt", FAKE_CREATE_AT="2")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("--session-id", calls[0]["argv"])
        self.assertIn("-c", calls[0]["argv"])
        second = calls[1]["argv"]
        self.assertEqual(second[second.index("--resume") + 1], "continued-session")
        self.assertNotIn("-c", second)

    def test_handoff_starts_new_session_with_note(self):
        p, calls, run = self.fhc("-p", "task", "--model", "haiku", "--allowedTools", "Bash", FAKE_HANDOFFS="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(calls), 2)
        a, b = calls[0]["argv"], calls[1]["argv"]
        self.assertNotEqual(a[a.index("--session-id") + 1], b[b.index("--session-id") + 1])
        self.assertEqual(calls[1]["stdin"], "note from call 1\n")
        self.assertNotIn("task", b)
        self.assertIn("--allowedTools", b)
        (row,) = read(os.path.join(run, "handoffs.tsv")).splitlines()
        self.assertEqual(row.split("\t")[3], "17")

    def test_handoff_keeps_flag_values(self):
        p, calls, _ = self.fhc("-p", "task", "--max-turns", "600", "--disallowedTools", "WebSearch,WebFetch",
                               "--output-format", "json", FAKE_HANDOFFS="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(calls), 2)
        second = calls[1]["argv"]
        i = second.index("--max-turns")
        self.assertEqual(second[i:i + 4], ["--max-turns", "600", "--disallowedTools", "WebSearch,WebFetch"])

    def test_handoff_cap(self):
        p, calls, _ = self.fhc("-p", "task", FAKE_HANDOFFS="10", FHC_MAX_HANDOFFS="2")
        self.assertEqual(len(calls), 3)
        self.assertIn("handoff limit", p.stderr)

    def test_claude_failure_stops_loop(self):
        p, calls, _ = self.fhc("-p", "x", "--done", "false", FAKE_EXIT="3")
        self.assertEqual((p.returncode, len(calls)), (3, 1))

    def test_user_settings_merged_into_one(self):
        """M2: Claude Code keeps only the last --settings, so a user's own would drop fhc's hooks. fhc passes one
        --settings: the user's (file, inline, `=` form, in order) merged with fhc's."""
        user_file = os.path.join(self.tmp, "user.json")
        marker = os.path.join(self.tmp, "user-hook-ran")
        with open(user_file, "w") as f:
            json.dump({"permissions": {"allow": ["Bash(git *)"], "deny": ["Bash(rm:*)"], "ask": ["Bash(curl *)"],
                                       "defaultMode": "acceptEdits"},
                       "hooks": {"SessionStart": [{"hooks": [{"type": "command",
                                                              "command": "touch " + marker}]}]},
                       "model": "haiku", "bashOutputMaxChars": 5000}, f)
        # An earlier --settings is ignored whole, as Claude Code ignores it (combining could widen permissions).
        inline = json.dumps({"permissions": {"allow": ["Read", "Bash"], "defaultMode": "bypassPermissions"},
                             "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "true"}]}]}})
        p, calls, run = self.fhc("-p", "task", "--settings=" + inline, "--model", "haiku", "--settings", user_file,
                                 FHC_SNAPSHOT="1", FHC_STOCK_MODELS="")
        self.assertEqual(p.returncode, 0, p.stderr)
        (c,) = calls
        self.assertEqual(c["argv"].count("--settings"), 1)
        self.assertFalse(any(a.startswith("--settings=") for a in c["argv"]))
        self.assertNotIn(user_file, c["argv"])
        s = c["settings"]
        self.assertEqual(s["permissions"], {"allow": ["Bash(git *)"], "deny": ["Bash(rm:*)"],
                                            "ask": ["Bash(curl *)"], "defaultMode": "acceptEdits"})
        self.assertEqual(s["bashOutputMaxChars"], 5000)                     # the user's value wins
        self.assertEqual(s["model"], "haiku")
        self.assertEqual(len(s["hooks"]["SessionStart"]), 2)              # the user's and fhc's
        self.assertEqual(len(s["hooks"]["Stop"]), 1)                      # fhc's snapshot; the ignored one's gone
        self.assertIn("PostToolUse", s["hooks"])
        self.assertIn("statusLine", s)
        self.assertTrue(os.path.exists(marker), "the user's SessionStart hook did not run")
        sid = c["argv"][c["argv"].index("--session-id") + 1]
        self.assertEqual(read(os.path.join(run, "session_id")), sid)     # fhc's SessionStart hook ran too

    def test_no_mcp_unless_asked(self):
        p, calls, _ = self.fhc("-p", "task")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("--strict-mcp-config", calls[0]["argv"])
        self.assertIn("--no-chrome", calls[0]["argv"])
        p, calls, _ = self.fhc("-p", "task", "--chrome")       # the user's --chrome wins; no conflicting pair
        self.assertNotIn("--no-chrome", calls[-1]["argv"])
        self.assertNotIn("--disallowedTools", calls[-1]["argv"])
        self.assertIn("--chrome", calls[-1]["argv"])
        p, calls, _ = self.fhc("--no-chrome", "-p", "task")    # the VS Code panel passes it; not doubled
        self.assertEqual(calls[-1]["argv"].count("--no-chrome"), 1)
        self.assertIn("mcp__*", calls[-1]["argv"])
        p, calls, _ = self.fhc("-p", "task", "--mcp-config", "x.json")   # named servers load; only Chrome denied
        self.assertNotIn("mcp__*", calls[-1]["argv"])
        self.assertIn("mcp__claude-in-chrome", calls[-1]["argv"])
        p, calls, _ = self.fhc("-p", "task", FHC_MCP="1")
        self.assertNotIn("--strict-mcp-config", calls[-1]["argv"])
        self.assertNotIn("--no-chrome", calls[-1]["argv"])
        self.assertNotIn("mcp__claude-in-chrome", calls[-1]["argv"])
        self.assertNotIn("mcp__*", calls[-1]["argv"])

    def test_snapshots_off_unless_asked(self):
        p, calls, _ = self.fhc("-p", "task")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("Stop", calls[0]["settings"]["hooks"])
        self.assertNotIn("UserPromptSubmit", calls[0]["settings"]["hooks"])

    def test_disable_all_hooks_warns(self):
        p, calls, _ = self.fhc("-p", "task", "--settings", '{"disableAllHooks": true}')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("disableAllHooks", p.stderr)

    def test_earlier_settings_not_read(self):
        missing = os.path.join(self.tmp, "nope.json")
        p, calls, _ = self.fhc("-p", "task", "--settings", missing, "--settings", '{"model": "haiku"}')
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_user_settings_kept_in_follow_up_runs(self):
        p, calls, _ = self.fhc("-p", "task", "--settings", '{"permissions": {"deny": ["Bash(rm:*)"]}}',
                               "--done", "test -f done.txt", FAKE_CREATE_AT="2")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(calls), 2)
        for c in calls:
            self.assertEqual(c["argv"].count("--settings"), 1)
            self.assertEqual(c["settings"]["permissions"], {"deny": ["Bash(rm:*)"]})
            self.assertIn("SessionStart", c["settings"]["hooks"])

    def test_bad_user_settings(self):
        for value in ("missing.json", "{not json", "[1, 2]", '{"hooks": []}'):
            with self.subTest(value=value):
                p, calls, _ = self.fhc("-p", "x", "--settings", value)
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertIn("--settings", p.stderr)
                self.assertEqual(calls, [])
        p, calls, _ = self.fhc("-p", "x", "--settings")
        self.assertEqual(p.returncode, 2, p.stderr)

    def test_session_id_before_double_dash(self):
        p, calls, _ = self.fhc("-p", "--model", "haiku", "--", "--task-that-looks-like-a-flag")
        self.assertEqual(p.returncode, 0, p.stderr)
        a = calls[0]["argv"]
        dd = a.index("--")
        self.assertLess(a.index("--session-id"), dd)
        self.assertEqual(a[dd:], ["--", "--task-that-looks-like-a-flag"])
        sid = a[a.index("--session-id") + 1]
        self.assertRegex(sid, r"^[0-9a-f-]{36}$")

    def test_bad_numbers_exit_2(self):
        for name, value in (("FHC_MAX_HANDOFFS", "abc"), ("FHC_MAX_HANDOFFS", "-1"), ("FHC_MAX_HANDOFFS", "2x"),
                            ("FHC_OUTPUT_MAX_CHARS", "40k"), ("FHC_OUTPUT_MAX_CHARS", "0"),
                            ("FHC_OUTPUT_MAX_CHARS", "99999999999999999999"), ("FHC_TRIM_NUDGE_TOKENS", "150k"),
                            ("FHC_TRIM_NUDGE_TOKENS", "-1"), ("FHC_TRIM_BUDGET", "1e5")):
            with self.subTest(name=name, value=value):
                p, calls, _ = self.fhc("-p", "x", FAKE_HANDOFFS="10", **{name: value})
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertIn(name, p.stderr)
                self.assertEqual(calls, [])
        for tries in ("x", "1_0", "+2", " 3", "0"):
            with self.subTest(tries=tries):
                p, calls, _ = self.fhc("-p", "x", "--done", "false", "--done-tries", tries)
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertIn("--done-tries", p.stderr)
                self.assertEqual(calls, [])
        p, calls, _ = self.fhc("-p", "x", FAKE_HANDOFFS="10", FHC_MAX_HANDOFFS="0")
        self.assertEqual((p.returncode, len(calls)), (0, 1))

    # L4: the run directory is the owner's only; the proxy needs the run's token (in ANTHROPIC_BASE_URL's path)
    # and writes its files owner-only; the token is not handed to claude in any other variable.
    def test_proxy_token_and_private_files(self):
        probe = ('python3 -c "import os, urllib.request, urllib.error\n'
                 'u = os.environ[\'ANTHROPIC_BASE_URL\']\n'
                 'root = u.split(\'/fhc-\')[0]\n'
                 'try:\n urllib.request.urlopen(root + \'/v1/models\')\n'
                 'except urllib.error.HTTPError as e:\n print(e.code)"')
        p, calls, run = self.fhc("--transcript", "-p", "task", ANTHROPIC_BASE_URL="http://127.0.0.1:9",
                                 NO_PROXY="127.0.0.1", FAKE_BASH=probe)
        self.assertEqual(p.returncode, 0, p.stderr)
        (c,) = calls
        self.assertRegex(c["base_url"], r"^http://127\.0\.0\.1:\d+/fhc-[0-9a-f]{32}$")
        self.assertEqual(c["bash_out"].strip(), "403", c["bash_err"])
        self.assertNotIn("FHC_PROXY_TOKEN", c["env"])
        self.assertEqual(c["env"]["FHC_PROXY_URL"], c["base_url"])
        self.assertEqual(c["env"]["FHC_PROXY_UPSTREAM"], "http://127.0.0.1:9")
        self.assertEqual(os.stat(run).st_mode & 0o777, 0o700)
        log = os.path.join(run, "proxy.log")
        self.assertIn("missing or wrong fhc proxy token", read(log))
        self.assertEqual(os.stat(log).st_mode & 0o777, 0o600)

    # M1: an fhc started inside an fhc --transcript session goes to the outer proxy's upstream, not through the
    # outer proxy (which would take its requests for its own conversation).
    def test_nested_fhc_bypasses_outer_proxy(self):
        outer = "http://127.0.0.1:5555/fhc-" + "a" * 32
        for upstream, want in (("https://up.example", "https://up.example"), ("-", None)):
            with self.subTest(upstream=upstream):
                os.path.exists(self.log) and os.remove(self.log)
                p, calls, _ = self.fhc("-p", "task", ANTHROPIC_BASE_URL=outer, FHC_PROXY_URL=outer,
                                       FHC_PROXY_UPSTREAM=upstream)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(calls[0]["base_url"], want)
                self.assertNotIn("FHC_PROXY_URL", calls[0]["env"])
        os.remove(self.log)
        p, calls, _ = self.fhc("-p", "task", ANTHROPIC_BASE_URL="http://elsewhere", FHC_PROXY_URL=outer,
                               FHC_PROXY_UPSTREAM="https://up.example")
        self.assertEqual(calls[0]["base_url"], "http://elsewhere")  # set to something else on purpose: kept

    def test_rewriting_fhc_during_a_run(self):
        # Rewriting the script in place while claude runs (same inode, as an editor or cp does) must not change what
        # the running fhc does after claude exits: it once parsed the new bytes at the old offset and exited 2 with a
        # syntax error.
        repo = os.path.join(self.tmp, "repo")
        shutil.copytree(os.path.dirname(TESTS), repo, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        script = os.path.join(repo, "fhc")
        junk = os.path.join(self.tmp, "junk")
        with open(junk, "w") as f:
            f.write("echo REWRITTEN >&2; exit 9\n" * (2 * os.path.getsize(script) // 26 + 1))
        p, calls, _ = self.fhc("-p", "x", "--model", "haiku", script=script, FHC_STOCK_MODELS="",
                               FAKE_BASH=f"cat {junk} > {script}")
        self.assertEqual(calls[0]["bash_rc"], 0, calls[0]["bash_err"])
        with open(script) as f:
            self.assertTrue(f.read().startswith("echo REWRITTEN"))      # the rewrite happened mid-run
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("REWRITTEN", p.stderr)
        self.assertNotIn("syntax error", p.stderr)

    def test_deadline_exported_not_passed(self):
        from_ = int(time.time())
        p, (c,), _ = self.fhc("-p", "task", "--max-minutes", "30", "--model", "haiku", FHC_STOCK_MODELS="")
        to = int(time.time())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(from_ + 1800 <= int(c["env"]["FHC_DEADLINE"]) <= to + 1800, c["env"])
        for flag in ("--max-minutes", "30", "--deadline"):
            self.assertNotIn(flag, c["argv"])
        self.assertTrue(c["argv"][1].endswith("\n\n" + DEADLINE), c["argv"][1][-200:])   # the prompt's last part
        os.remove(self.log)
        p, (c,), _ = self.fhc("--deadline=23:59", "-p", "task", "--model", "haiku", FHC_STOCK_MODELS="")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("--deadline=23:59", c["argv"])
        self.assertTrue(0 < int(c["env"]["FHC_DEADLINE"]) - time.time() <= 24 * 3600)

    def test_no_deadline_unchanged(self):
        p, (c,), _ = self.fhc("-p", "task", "--model", "haiku", FHC_STOCK_MODELS="")
        self.assertNotIn("FHC_DEADLINE", c["env"])
        self.assertNotIn(DEADLINE, c["argv"][1])

    def test_inherited_deadline_earlier_wins(self):
        soon = str(int(time.time()) + 300)
        p, (c,), _ = self.fhc("-p", "task", "--max-minutes", "60", FHC_DEADLINE=soon, FHC_STOCK_MODELS="")
        self.assertEqual(c["env"]["FHC_DEADLINE"], soon)
        self.assertIn(DEADLINE, c["argv"][1])
        os.remove(self.log)
        p, (c,), _ = self.fhc("-p", "task", "--max-minutes", "1", FHC_DEADLINE=soon, FHC_STOCK_MODELS="")
        self.assertLess(int(c["env"]["FHC_DEADLINE"]), int(soon))

    def test_bad_deadline_exit_2(self):
        for args in (["--deadline", "7pm"], ["--max-minutes", "0"], ["--deadline", "10:00", "--max-minutes", "5"]):
            with self.subTest(args=args):
                p, calls, _ = self.fhc(*args, "-p", "x")
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertRegex(p.stderr, r"fhc: .*(--deadline|--max-minutes)")
                self.assertEqual(calls, [])

    def test_stock_deadline_warns_and_adds_nothing(self):
        p, (c,), _ = self.fhc("-p", "task", "--model", "sonnet", "--max-minutes", "30", FHC_STOCK_MODELS="sonnet")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("no effect with stock Claude Code", p.stderr)
        self.assertNotIn("--max-minutes", c["argv"])
        self.assertNotIn(DEADLINE, json.dumps(c["argv"]))

    # --see: Read limited to images by hooks/read_images_only.py. CLAUDE_CONFIG_DIR points at an empty folder so
    # the user's own settings.json cannot decide the outcome.
    def see(self, *args, **env):
        env.setdefault("CLAUDE_CONFIG_DIR", os.path.join(self.tmp, "config"))
        env.setdefault("FHC_STOCK_MODELS", "")
        return self.fhc(*args, **env)

    def run_hook(self, command, path):
        """Run a hook command as Claude Code does (shell, JSON on stdin) for a Read of path."""
        return subprocess.run(command, shell=True, capture_output=True, text=True, timeout=30,
                              input=json.dumps({"tool_name": "Read", "tool_input": {"file_path": path},
                                                "cwd": self.work}))

    def test_see_adds_read_and_its_hook(self):
        png = os.path.join(self.work, "shot.png")
        with open(png, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"\0" * 16)
        text = os.path.join(self.work, "notes.txt")
        with open(text, "w") as f:
            f.write("hello\n")
        for args, env in ((("--see", "-p", "task"), {}), (("-p", "task"), {"FHC_SEE": "1"})):
            with self.subTest(args=args, env=env):
                if os.path.exists(self.log):
                    os.remove(self.log)
                p, (c,), _ = self.see(*args, **env)
                self.assertEqual(p.returncode, 0, p.stderr)
                argv = c["argv"]
                self.assertNotIn("--see", argv)
                self.assertEqual(argv[argv.index("--tools") + 1], "Bash,Read")
                self.assertIn(SEE, argv[1])
                (group,) = c["settings"]["hooks"]["PreToolUse"]
                self.assertEqual(group["matcher"], "Read")
                (hook,) = group["hooks"]
                self.assertIn("read_images_only.py", hook["command"])
                self.assertEqual(hook["onFailure"], "block")
                # The registered command itself: allows the image (no output, exit 0), denies the text file.
                ok = self.run_hook(hook["command"], png)
                self.assertEqual((ok.returncode, ok.stdout), (0, ""), ok.stderr)
                no = self.run_hook(hook["command"], text)
                self.assertEqual(no.returncode, 0, no.stderr)
                self.assertEqual(json.loads(no.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_without_see_bash_only(self):
        p, (c,), _ = self.see("-p", "task")
        self.assertEqual(p.returncode, 0, p.stderr)
        argv = c["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "Bash")
        self.assertEqual(argv.count("--tools"), 1)
        self.assertNotIn("PreToolUse", c["settings"]["hooks"])
        self.assertNotIn("read_images_only", json.dumps(c["settings"]))
        self.assertNotIn(SEE, argv[1])

    def test_see_refused_when_hooks_are_off(self):
        p, calls, _ = self.see("--see", "-p", "task", "--settings", '{"disableAllHooks": true}')
        self.assertEqual(p.returncode, 2)
        self.assertEqual(calls, [])
        self.assertIn("--see refused: disableAllHooks is set in your --settings", p.stderr)
        # The same from a settings file Claude Code reads by itself (the project's), not just --settings.
        os.makedirs(os.path.join(self.work, ".claude"))
        with open(os.path.join(self.work, ".claude", "settings.json"), "w") as f:
            json.dump({"disableAllHooks": True}, f)
        p, calls, _ = self.see("-p", "task", FHC_SEE="1")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(calls, [])
        self.assertIn(os.path.join(".claude", "settings.json"), p.stderr)

    def test_see_starts_with_hooks_on(self):
        # The honest path next to the refusal: disableAllHooks false, or only in a source --setting-sources drops.
        os.makedirs(os.path.join(self.work, ".claude"))
        with open(os.path.join(self.work, ".claude", "settings.json"), "w") as f:
            json.dump({"disableAllHooks": True}, f)
        p, (c,), _ = self.see("--see", "-p", "task", "--setting-sources", "user",
                              "--settings", '{"disableAllHooks": false}')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("PreToolUse", c["settings"]["hooks"])

    def test_stock_see_warns_and_changes_nothing(self):
        cfg = os.path.join(self.tmp, "config")   # an empty config: no Bash deny rules, so no deny_nested hook either
        p, (plain,), _ = self.fhc("-p", "task", "--model", "sonnet", FHC_STOCK_MODELS="sonnet", CLAUDE_CONFIG_DIR=cfg)
        os.remove(self.log)
        p2, (c,), _ = self.fhc("-p", "task", "--see", "--model", "sonnet", FHC_STOCK_MODELS="sonnet",
                               CLAUDE_CONFIG_DIR=cfg)
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertIn("--see has no effect with stock Claude Code", p2.stderr)
        self.assertNotIn("--see has no effect", p.stderr)
        def same(call):   # the per-run parts (session id, run folder, settings folder) masked
            sid = call["argv"][call["argv"].index("--session-id") + 1]
            text = json.dumps([call["argv"], call["settings"]]).replace(sid, "SID")
            return re.sub(r"fhc-settings\.[A-Za-z0-9]+|runs/[^/\"]+", "X", text)
        self.assertEqual(same(c), same(plain))
        self.assertNotIn("--tools", c["argv"])
        self.assertNotIn("PreToolUse", c["settings"]["hooks"])

    def test_bad_flag(self):
        p = subprocess.run([FHC, "--done"], capture_output=True, text=True, cwd=self.work,
                           env=dict(os.environ, PATH=self.bin + os.pathsep + os.environ["PATH"],
                                    XDG_CACHE_HOME=os.path.join(self.tmp, "cache"), FAKE_LOG=self.log))
        self.assertEqual(p.returncode, 2)
        self.assertFalse(os.path.exists(self.log))


if __name__ == "__main__":
    unittest.main()
