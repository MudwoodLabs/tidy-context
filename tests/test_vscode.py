import importlib.machinery, importlib.util, os, sys, unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
loader = importlib.machinery.SourceFileLoader("fhc_vscode", os.path.join(HERE, "tools", "fhc-vscode"))
spec = importlib.util.spec_from_loader("fhc_vscode", loader)
vs = importlib.util.module_from_spec(spec)
loader.exec_module(vs)


class SplitTest(unittest.TestCase):
    def test_binary_taken_and_conflicts_dropped(self):
        b, keep, dropped = vs.split([sys.executable, "--output-format", "stream-json", "--system-prompt", "",
                                     "--tools", "Read", "Edit", "--model", "haiku", "--system-prompt-file=x",
                                     "--append-system-prompt", "ide ctx", "--tools=Bash"])
        self.assertEqual(b, sys.executable)
        self.assertEqual(keep, ["--output-format", "stream-json", "--model", "haiku",
                                "--append-system-prompt", "ide ctx"])
        self.assertEqual(dropped, ["--system-prompt", "", "--tools", "Read", "Edit", "--system-prompt-file=x",
                                   "--tools=Bash"])

    def test_no_binary(self):
        b, keep, _ = vs.split(["--print", "--model", "opus"])
        self.assertIsNone(b)
        self.assertEqual(keep, ["--print", "--model", "opus"])

    def test_not_an_executable_is_not_a_binary(self):
        b, keep, _ = vs.split(["/nonexistent/claude", "--print"])
        self.assertIsNone(b)
        self.assertEqual(keep, ["/nonexistent/claude", "--print"])

    def test_after_double_dash_untouched(self):
        _, keep, dropped = vs.split(["--print", "--", "--tools", "x"])
        self.assertEqual(keep, ["--print", "--", "--tools", "x"])
        self.assertEqual(dropped, [])


class PassthroughTest(unittest.TestCase):
    def test_subcommands_and_info_flags(self):
        self.assertTrue(vs.passthrough(["auth", "status", "--json"]))
        self.assertTrue(vs.passthrough(["mcp", "list"]))
        self.assertTrue(vs.passthrough(["--version"]))
        self.assertFalse(vs.passthrough(["--print", "--output-format", "stream-json"]))
        self.assertFalse(vs.passthrough([]))

    def test_auth_status_runs_the_real_binary(self):
        import json, subprocess, tempfile
        with tempfile.TemporaryDirectory() as d:
            fake = os.path.join(d, "claude")
            with open(fake, "w") as f:
                f.write("#!/bin/sh\necho \"REAL $*\"\n")
            os.chmod(fake, 0o755)
            env = dict(os.environ, XDG_CACHE_HOME=d)
            p = subprocess.run([os.path.join(HERE, "tools", "fhc-vscode"), fake, "auth", "status", "--json"],
                               capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(p.stdout.strip(), "REAL auth status --json")
            rec = json.loads(open(os.path.join(d, "fhc", "vscode", "launches.jsonl")).readline())
            self.assertEqual(rec["mode"], "passthrough")


if __name__ == "__main__":
    unittest.main()
