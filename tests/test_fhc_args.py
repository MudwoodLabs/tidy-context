"""Tests for hooks/fhc_args.py: fhc's own flags out, claude's arguments through unchanged."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HOOKS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks")
sys.path.insert(0, HOOKS)
from fhc_args import OPTIONAL, VALUE, VARIADIC, ArgError, parse  # noqa: E402


def p(*argv, env=None):
    return parse(list(argv), env={} if env is None else env)


class ArgsTest(unittest.TestCase):
    def test_plain_passthrough(self):
        r = p("-p", "fix it", "--model", "haiku", "--permission-mode", "acceptEdits", "--effort", "low",
              "--output-format", "json")
        self.assertEqual(r["pass"], ["-p", "fix it", "--model", "haiku", "--permission-mode", "acceptEdits",
                                     "--effort", "low", "--output-format", "json"])
        self.assertEqual(r["base"], ["-p", "--model", "haiku", "--permission-mode", "acceptEdits", "--effort", "low",
                                     "--output-format", "json"])
        self.assertTrue(r["headless"])
        self.assertFalse(r["resuming"] or r["transcript"])
        self.assertEqual((r["done"], r["tries"]), ("", 3))

    def test_fhc_flags_removed_anywhere(self):
        r = p("--transcript", "-p", "task", "--done", "make test", "--model", "opus", "--done-tries=5")
        self.assertEqual(r["pass"], ["-p", "task", "--model", "opus"])
        self.assertEqual((r["transcript"], r["done"], r["tries"]), (True, "make test", 5))
        r = p("--done=test -f x", "-p", "t")
        self.assertEqual((r["done"], r["pass"]), ("test -f x", ["-p", "t"]))

    def test_flag_values_are_not_fhc_flags_or_prompt(self):
        r = p("-p", "--append-system-prompt", "--done", "the task")
        self.assertEqual(r["done"], "")
        self.assertEqual(r["base"], ["-p", "--append-system-prompt", "--done"])
        self.assertEqual(r["pass"][-1], "the task")

    def test_variadic_consumes_until_dash(self):
        r = p("-p", "task", "--allowedTools", "Bash", "Read", "--model", "haiku")
        self.assertEqual(r["base"], ["-p", "--allowedTools", "Bash", "Read", "--model", "haiku"])

    def test_max_turns_keeps_its_value(self):
        r = p("-p", "task", "--max-turns", "600", "--disallowedTools", "WebSearch,WebFetch")
        rest = ["--max-turns", "600", "--disallowedTools", "WebSearch,WebFetch"]
        self.assertEqual(r["pass"], ["-p", "task"] + rest)
        self.assertEqual(r["base"], ["-p"] + rest)        # "600" is not a prompt word

    def test_options_hidden_from_help_keep_their_values(self):
        rest = ["--max-thinking-tokens", "2000", "--task-budget", "50000", "--thinking", "adaptive",
                "--channels", "server:a", "server:b", "--rc", "name"]
        self.assertEqual(p("-p", *rest, "--verbose", "task")["base"], ["-p", *rest, "--verbose"])

    def test_metadata_keeps_its_value(self):
        rest = ["--environment", "e", "--metadata", "k=v", "--verbose"]
        self.assertEqual(p("-p", *rest, "task")["base"], ["-p", *rest])

    def test_flags_that_need_resume_leave_base(self):
        """A handoff runs base with --session-id NEW and no --resume, where claude refuses these flags."""
        for flag in ("--resume-session-at", "--resume-drops-turn", "--rewind-files"):
            for spelled in ([flag, "M"], [flag + "=M"]):
                r = p("-p", "x", "--resume", "S", *spelled, "--model", "m")
                self.assertEqual(r["base"], ["-p", "--model", "m"], spelled)
                self.assertEqual(r["pass"], ["-p", "x", "--resume", "S", *spelled, "--model", "m"])

    def test_session_flags(self):
        r = p("-c", "-p", "go on")
        self.assertTrue(r["resuming"])
        self.assertEqual(r["base"], ["-p"])
        r = p("--resume", "abc", "-p", "x", "--fork-session")
        self.assertTrue(r["resuming"])
        self.assertEqual(r["base"], ["-p"])
        self.assertEqual(r["pass"], ["--resume", "abc", "-p", "x", "--fork-session"])
        r = p("-r", "-p", "x")                       # optional value not taken when the next arg is a flag
        self.assertEqual(r["pass"], ["-r", "-p", "x"])
        r = p("--session-id", "u-1", "-p", "x")
        self.assertFalse(r["resuming"])
        self.assertEqual((r["session_id"], r["base"]), ("u-1", ["-p"]))
        self.assertEqual(p("--session-id=u-2")["session_id"], "u-2")

    def test_double_dash(self):
        r = p("-p", "--", "--done", "x")
        self.assertEqual(r["pass"], ["-p", "--", "--done", "x"])
        self.assertEqual((r["done"], r["base"]), ("", ["-p"]))

    def test_settings_taken_out(self):
        """Every --settings (both spellings, file or inline JSON) is returned in order and kept out of the
        pass-through, base and inherit lists; a --settings that is another flag's value stays where it is."""
        r = p("--settings", "a.json", "-p", "t", "--settings={\"x\": 1}", "--permission-mode", "plan",
              "--append-system-prompt", "--settings", "--delegate")
        self.assertEqual(r["settings"], ["a.json", '{"x": 1}'])
        self.assertEqual(r["pass"], ["-p", "t", "--permission-mode", "plan", "--append-system-prompt", "--settings"])
        self.assertEqual(r["base"], ["-p", "--permission-mode", "plan", "--append-system-prompt", "--settings"])
        self.assertEqual(r["inherit"], ["--permission-mode", "plan"])
        self.assertEqual(p("-p", "--", "--settings", "x")["settings"], [])

    def test_dashdash_index(self):
        self.assertEqual(p("-p", "x")["dashdash"], -1)
        r = p("--transcript", "-p", "--model", "haiku", "--", "--task")
        self.assertEqual(r["dashdash"], 3)
        self.assertEqual(r["pass"][r["dashdash"]], "--")
        self.assertEqual(p("--append-system-prompt", "--", "-p")["dashdash"], -1)   # a value, not the separator

    def test_env_transcript(self):
        self.assertTrue(p("-p", "x", env={"FHC_TRANSCRIPT": "1"})["transcript"])

    def test_see(self):
        r = parse(["-p", "--see", "task", "--allowedTools", "Read"], env={})
        self.assertTrue(r["see"])
        self.assertEqual(r["pass"], ["-p", "task", "--allowedTools", "Read"])
        self.assertNotIn("--see", r["inherit"] + r["base"])
        self.assertFalse(parse(["-p", "task"], env={})["see"])
        self.assertTrue(parse(["-p", "task"], env={"FHC_SEE": "1"})["see"])
        self.assertFalse(parse(["-p", "task"], env={"FHC_SEE": "0"})["see"])
        self.assertEqual(parse(["-p", "--", "--see"], env={})["pass"], ["-p", "--", "--see"])   # prompt text

    def test_errors(self):
        for argv in (["--done"], ["--done", ""], ["--done-tries", "x"], ["--done-tries", "0"], ["--done-tries", "1_0"],
                     ["--done-tries", "+2"], ["--done-tries= 3"], ["--done-tries", "3 "], ["--settings"]):
            with self.assertRaises(ArgError):
                p(*argv)

    def test_cli_output(self):
        out = subprocess.run([sys.executable, os.path.join(HOOKS, "fhc_args.py"), "--done", "true", "-p", "a b"],
                             capture_output=True, env={"PATH": os.environ["PATH"]}, check=True).stdout
        self.assertEqual(out.split(b"\0")[:-1],
                         [b"0", b"true", b"3", b"1", b"0", b"", b"0", b"[]", b"[]", b"", b"0", b"0", b"-1", b"", b"2", b"-p",
                          b"a b", b"1", b"-p"])
        bad = subprocess.run([sys.executable, os.path.join(HOOKS, "fhc_args.py"), "--done"], capture_output=True)
        self.assertEqual(bad.returncode, 2)


@unittest.skipUnless(shutil.which("claude"), "claude is not on PATH: its --help cannot be compared with the tables")
class HelpTest(unittest.TestCase):
    """Every option the installed `claude --help` lists is in the table its argument form calls for. Help leaves
    hidden options out (--max-turns is one), so passing does not show the tables are complete."""

    def test_tables_agree_with_help(self):
        with tempfile.TemporaryDirectory() as home:
            out = subprocess.run(["claude", "--help"], capture_output=True, text=True, check=True, timeout=60,
                                 stdin=subprocess.DEVNULL, env={"PATH": os.environ["PATH"], "HOME": home}).stdout
        options = out.partition("\nOptions:\n")[2].partition("\nCommands:\n")[0]
        found = re.findall(r"^  (?:-\w, )?(--[\w-]+(?:, --[\w-]+)*)(?: (<[^>\n]*>|\[[^\]\n]*\]))?", options, re.M)
        self.assertGreater(len(found), 30, "claude --help was not read")
        tables = {"VALUE": VALUE, "VARIADIC": VARIADIC, "OPTIONAL": OPTIONAL}
        wrong = []
        for names, arg in found:
            want = [] if not arg else ["OPTIONAL"] if arg[0] == "[" else \
                ["VARIADIC"] if arg.endswith("...>") else ["VALUE"]
            for name in names.split(", "):
                have = [t for t, members in tables.items() if name in members]
                if have != want:
                    wrong.append(f"{name} {arg}: in {have}, help says {want}")
        self.assertEqual(wrong, [])


if __name__ == "__main__":
    unittest.main()
