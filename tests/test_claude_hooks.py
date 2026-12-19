"""The fhc-delegate Claude Code hooks (hooks/claude-code/): their shell test suites, the audit script, and
install.py against a throwaway HOME (links, lists, settings.json registration, idempotence, backups)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
HOOKS = os.path.join(REPO, "hooks", "claude-code")
TESTS = os.path.join(REPO, "tests")
INSTALL = os.path.join(HOOKS, "install.py")
NEEDS = [t for t in ("bash", "jq", "git", "flock") if shutil.which(t) is None]


@unittest.skipIf(NEEDS, f"the hooks need {', '.join(NEEDS)} (not installed here)")
class ShellSuites(unittest.TestCase):
    def run_suite(self, name, **env):
        r = subprocess.run(["bash", os.path.join(TESTS, name)], capture_output=True, text=True,
                           env={**os.environ, **env}, timeout=600)
        self.assertEqual(r.returncode, 0, r.stdout[-4000:] + r.stderr[-2000:])
        self.assertIn(" 0 failed", r.stdout)

    def test_nudge_counter_and_stop(self):
        self.run_suite("claude_hooks_nudge.sh", SUT_DIR=HOOKS)

    def test_default_on_scope_all_four_hooks(self):
        self.run_suite("claude_hooks_scope.sh", SUT_DIR=HOOKS)

    def test_audit(self):
        self.run_suite("claude_hooks_audit.sh", AUDIT=os.path.join(HOOKS, "fhc-audit.py"))


class Install(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        self.env = {"HOME": self.home, "PATH": os.environ["PATH"]}
        self.claude = os.path.join(self.home, ".claude")
        self.settings = os.path.join(self.claude, "settings.json")

    def install(self):
        r = subprocess.run([sys.executable, INSTALL], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def load(self):
        with open(self.settings) as f:
            return json.load(f)

    def backups(self):
        return sorted(n for n in os.listdir(self.claude) if n.startswith("settings.json.bak-fhc-"))

    def commands(self, data):
        return [h["command"] for groups in data["hooks"].values() for g in groups for h in g["hooks"]]

    def test_fresh_home(self):
        out = self.install()
        for h in ("fhc-scope.sh", "fhc-nudge-counter.sh", "fhc-nudge-stop.sh", "fhc-delegate-guard.sh",
                  "fhc-delegate-reminder.sh"):
            p = os.path.join(self.claude, "hooks", h)
            self.assertTrue(os.path.islink(p), h)
            self.assertEqual(os.path.realpath(p), os.path.join(HOOKS, h))
        self.assertEqual(os.path.realpath(os.path.join(self.home, ".local", "bin", "fhc-audit")),
                         os.path.join(HOOKS, "fhc-audit.py"))
        for name in ("guarded-repos", "guarded-paths", "exempt-paths"):
            with open(os.path.join(self.home, ".config", "fhc-delegate", name)) as f, \
                 open(os.path.join(HOOKS, name + ".example")) as g:
                self.assertEqual(f.read(), g.read())
        data = self.load()
        self.assertEqual(sorted(data["hooks"]), ["PostToolUse", "PreToolUse", "SessionStart", "Stop"])
        self.assertEqual(len(self.commands(data)), 4)
        self.assertEqual(self.backups(), [])          # nothing to back up
        if sys.platform.startswith("linux"):
            self.assertTrue(os.path.isfile(os.path.join(self.home, ".config", "systemd", "user", "fhc-audit.timer")))
            self.assertIn("not enabled", out)
        again = self.install()                          # idempotent: nothing done, no backup
        self.assertEqual(again.strip(), "")
        self.assertEqual(self.load(), data)

    def test_existing_settings_kept_and_not_duplicated(self):
        os.makedirs(self.claude)
        mine = {"model": "x", "hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "/opt/other-guard.sh"}]}],
            "Stop": [{"hooks": [{"type": "command", "command": "/somewhere/else/fhc-nudge-stop.sh", "timeout": 5}]}]}}
        with open(self.settings, "w") as f:
            json.dump(mine, f)
        os.makedirs(os.path.join(self.home, ".config", "fhc-delegate"))
        with open(os.path.join(self.home, ".config", "fhc-delegate", "exempt-paths"), "w") as f:
            f.write("~\n")
        self.install()
        data = self.load()
        cmds = self.commands(data)
        self.assertEqual(data["model"], "x")
        self.assertIn("/opt/other-guard.sh", cmds)
        self.assertEqual(sum(c.endswith("fhc-nudge-stop.sh") for c in cmds), 1)       # already there: not added
        self.assertIn("/somewhere/else/fhc-nudge-stop.sh", cmds)
        self.assertEqual(len(cmds), 5)                                                  # 2 kept + 3 added
        self.assertEqual(len(self.backups()), 1)
        with open(os.path.join(self.claude, self.backups()[0])) as f:
            self.assertEqual(json.load(f), mine)
        with open(os.path.join(self.home, ".config", "fhc-delegate", "exempt-paths")) as f:
            self.assertEqual(f.read(), "~\n")                                             # existing list untouched
        self.install()
        self.assertEqual(len(self.commands(self.load())), 5)
        self.assertEqual(len(self.backups()), 1)

    def test_old_hook_file_moved_not_deleted(self):
        hooks = os.path.join(self.claude, "hooks")
        os.makedirs(hooks)
        with open(os.path.join(hooks, "fhc-nudge-stop.sh"), "w") as f:
            f.write("old hand copy\n")
        out = self.install()
        self.assertIn("moved the old", out)
        kept = [d for d in os.listdir(os.path.join(self.home, ".cache", "fhc")) if d.startswith("old-hooks-")]
        self.assertEqual(len(kept), 1)
        with open(os.path.join(self.home, ".cache", "fhc", kept[0], "fhc-nudge-stop.sh")) as f:
            self.assertEqual(f.read(), "old hand copy\n")

    def test_invalid_settings_left_alone(self):
        os.makedirs(self.claude)
        with open(self.settings, "w") as f:
            f.write("{not json")
        out = self.install()
        self.assertIn("not valid JSON", out)
        with open(self.settings) as f:
            self.assertEqual(f.read(), "{not json")
        self.assertEqual(self.backups(), [])

    @unittest.skipIf(NEEDS, f"the hooks need {', '.join(NEEDS)} (not installed here)")
    def test_linked_guard_finds_its_library(self):
        cfg = os.path.join(self.home, ".config", "fhc-delegate")   # the example exempts /tmp, and this HOME is in it
        os.makedirs(cfg)
        with open(os.path.join(cfg, "exempt-paths"), "w") as f:
            f.write("~/.claude\n")
        self.install()
        proj = os.path.join(self.home, "proj")
        os.makedirs(proj)
        guard = os.path.join(self.claude, "hooks", "fhc-delegate-guard.sh")
        run = lambda cwd, cmd: subprocess.run([guard], input=json.dumps(
            {"tool_name": "Bash", "cwd": cwd, "tool_input": {"command": cmd}}), capture_output=True, text=True,
            env=self.env).stdout
        self.assertIn('"deny"', run(proj, "pytest -q"))                                 # default-on under HOME
        self.assertEqual(run(proj, "FHC_ARM=stock pytest -q"), "")
        self.assertEqual(run(os.path.join(self.claude, "hooks"), "pytest"), "")         # ~/.claude exempt


if __name__ == "__main__":
    unittest.main()
