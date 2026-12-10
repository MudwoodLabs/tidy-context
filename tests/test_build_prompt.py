import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "hooks", "build_prompt.py")


class UserClaudeMdTest(unittest.TestCase):
    """Claude Code loads ~/.claude/CLAUDE.md itself under --system-prompt; fhc must not send it again."""

    def run_build(self, home, cwd, extra_env=None):
        env = dict(os.environ, HOME=home)
        env.pop("CLAUDE_CONFIG_DIR", None)
        env.update(extra_env or {})
        return subprocess.run([sys.executable, SCRIPT, os.path.join(ROOT, "prompt.md")], cwd=cwd, env=env,
                              capture_output=True, text=True, check=True).stdout

    def test_user_file_skipped_project_kept(self):
        with tempfile.TemporaryDirectory() as t:
            home = os.path.join(t, "home")
            os.makedirs(os.path.join(home, ".claude"))
            with open(os.path.join(home, ".claude", "CLAUDE.md"), "w") as f:
                f.write("USER-LEVEL-MARKER")
            proj = os.path.join(t, "proj")
            os.makedirs(proj)
            with open(os.path.join(proj, "CLAUDE.md"), "w") as f:
                f.write("PROJECT-MARKER")
            out = self.run_build(home, proj)
            self.assertIn("PROJECT-MARKER", out)
            self.assertNotIn("USER-LEVEL-MARKER", out)
            # Working in ~ itself: the walk reaches ~/.claude/CLAUDE.md as a directory file; still skipped.
            out = self.run_build(home, home)
            self.assertNotIn("USER-LEVEL-MARKER", out)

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
