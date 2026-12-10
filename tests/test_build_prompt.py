import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "hooks", "build_prompt.py")


class UserClaudeMdTest(unittest.TestCase):
    """Claude Code loads ~/.claude/CLAUDE.md and the project's CLAUDE.md files itself under --system-prompt
    (measured on 2.1.310); fhc must not send them again. It adds only AGENTS.md, which Claude Code leaves out."""

    def run_build(self, home, cwd, extra_env=None):
        env = dict(os.environ, HOME=home)
        env.pop("CLAUDE_CONFIG_DIR", None)
        env.update(extra_env or {})
        return subprocess.run([sys.executable, SCRIPT, os.path.join(ROOT, "prompt.md")], cwd=cwd, env=env,
                              capture_output=True, text=True, check=True).stdout

    def test_user_file_skipped(self):
        with tempfile.TemporaryDirectory() as t:
            home = os.path.join(t, "home")
            os.makedirs(os.path.join(home, ".claude"))
            with open(os.path.join(home, ".claude", "CLAUDE.md"), "w") as f:
                f.write("USER-LEVEL-MARKER")
            proj = os.path.join(t, "proj")
            os.makedirs(proj)
            out = self.run_build(home, proj)
            self.assertNotIn("USER-LEVEL-MARKER", out)
            # Working in ~ itself: the walk reaches ~/.claude; still skipped.
            out = self.run_build(home, home)
            self.assertNotIn("USER-LEVEL-MARKER", out)

    def test_project_claude_md_not_sent_twice(self):
        with tempfile.TemporaryDirectory() as t:
            parent = os.path.join(t, "parent")
            proj = os.path.join(parent, "proj")
            os.makedirs(os.path.join(proj, ".claude"))
            files = {os.path.join(parent, "CLAUDE.md"): "PARENT-CLAUDE-MARKER",
                     os.path.join(proj, "CLAUDE.md"): "PROJECT-CLAUDE-MARKER",
                     os.path.join(proj, ".claude", "CLAUDE.md"): "DOT-CLAUDE-MARKER",
                     os.path.join(parent, "AGENTS.md"): "PARENT-AGENTS-MARKER"}
            for path, text in files.items():
                with open(path, "w") as f:
                    f.write(text)
            out = self.run_build(os.path.join(t, "nohome"), proj)
            for marker in ("PARENT-CLAUDE-MARKER", "PROJECT-CLAUDE-MARKER", "DOT-CLAUDE-MARKER"):
                self.assertNotIn(marker, out)
            # Honest path: the file Claude Code does not load still reaches the prompt.
            self.assertIn("PARENT-AGENTS-MARKER", out)
            self.assertEqual(out.count("Instructions from "), 1)

    def test_config_dir_file_skipped(self):
        with tempfile.TemporaryDirectory() as t:
            cfg = os.path.join(t, "cfg")
            os.makedirs(cfg)
            with open(os.path.join(cfg, "CLAUDE.md"), "w") as f:
                f.write("CONFIG-DIR-MARKER")
            out = self.run_build(os.path.join(t, "nohome"), cfg, {"CLAUDE_CONFIG_DIR": cfg})
            self.assertNotIn("CONFIG-DIR-MARKER", out)


if __name__ == "__main__":
    unittest.main()
