"""tools/check-private.py: each kind of leak is caught, placeholders pass, matched text stays out of the output."""
import os
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
TOOL = os.path.join(REPO, "tools", "check-private.py")
LIST = "# comment line\nAcmeperson\nbox-7\n"
H, U, J = "/ho" + "me/", "/Use" + "rs/", "jsm" + "ith"      # built here so this file passes the check itself


class CheckPrivateTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.env = {"PATH": os.environ["PATH"], "HOME": self.dir, "PRIVATE_PATTERNS": LIST}

    def check(self, text, *extra, env=None):
        p = os.path.join(self.dir, "msg.txt")
        with open(p, "w") as f:
            f.write(text)
        return subprocess.run([sys.executable, TOOL, "--file", p, "pr-body", *extra], env=env or self.env,
                              capture_output=True, text=True)

    def assertHit(self, text, kind):
        r = self.check(text)
        self.assertEqual(r.returncode, 1, (text, r.stdout, r.stderr))
        self.assertIn(kind, r.stdout)

    def assertClean(self, text):
        r = self.check(text)
        self.assertEqual(r.returncode, 0, (text, r.stdout, r.stderr))
        self.assertIn("0 hits", r.stderr)

    def test_each_kind_is_caught(self):
        self.assertHit("logs in " + H + J + "/tools", "home")
        self.assertHit("open " + U + J + "/Desktop", "home")
        self.assertHit("ssh 192.168." + "1.20", "ip")
        self.assertHit("tailnet 100.101." + "102.103", "ip")
        self.assertHit("on 10.0." + "0.5 too", "ip")
        self.assertHit("mail " + J + "@" + "company.com", "email")
        self.assertHit("token ghp_" + "a" * 36, "key")
        self.assertHit("sk-ant-" + "b" * 30, "key")
        self.assertHit("-----BEGIN OPENSSH " + "PRIVATE KEY-----", "key")
        self.assertHit("Requested by **Acmeperson**", "private list entry 1")
        self.assertHit("ran on the BOX-7 machine", "private list entry 2")

    def test_placeholders_and_public_things_pass(self):
        self.assertClean("/Users/YOU/tools/tidy-context and /home/user/x and $HOME/.local")
        self.assertClean("public 8.8.8.8 and version 1.2.3.4.5 and 100.200.1.1")
        self.assertClean("Co-Authored-By: Claude <noreply@anthropic.com>, x@example.com, f@example.invalid")
        self.assertClean("@pytest.fixture and +@unittest.skipIf")
        self.assertClean("acmepersons and box-77 are other words")         # whole words only

    def test_allow_marker_skips_only_generic_checks(self):
        self.assertClean("networks 10.0." + "0.0/8 here  # check-private: allow")
        self.assertHit("Acmeperson  # check-private: allow", "private list entry 1")
        self.assertHit("ghp_" + "c" * 36 + "  # check-private: allow", "key")

    def test_matched_text_is_not_printed_unless_show(self):
        r = self.check("Acmeperson at " + H + J)
        self.assertNotIn("Acmeperson", r.stdout + r.stderr)
        self.assertNotIn(J, r.stdout + r.stderr)
        self.assertIn("pr-body:1", r.stdout)
        r = self.check("Acmeperson", "--show")
        self.assertIn("[Acmeperson]", r.stdout)

    def test_missing_list_refuses(self):
        env = {"PATH": os.environ["PATH"], "HOME": self.dir}
        r = self.check("nothing here", env=env)
        self.assertEqual(r.returncode, 2)
        r = self.check("nothing here", "--no-private-list", env=env)
        self.assertEqual(r.returncode, 0)
        os.makedirs(os.path.join(self.dir, ".config", "tidy-context"))
        with open(os.path.join(self.dir, ".config", "tidy-context", "private-patterns"), "w") as f:
            f.write("Acmeperson\n")
        self.assertEqual(self.check("hi Acmeperson", env=env).returncode, 1)   # file used when no env

    def test_diff_scans_added_lines_and_commit_messages(self):
        g = os.path.join(self.dir, "g")
        run = lambda *a: subprocess.run(a, cwd=g, check=True, capture_output=True, text=True,
                                        env={**self.env, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                                             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})
        os.makedirs(g)
        run("git", "init", "-q")
        with open(os.path.join(g, "a.txt"), "w") as f:
            f.write("Acmeperson was here before\n")                      # already in base: not reported
        run("git", "add", "a.txt")
        run("git", "commit", "-qm", "base")
        base = run("git", "rev-parse", "HEAD").stdout.strip()
        with open(os.path.join(g, "a.txt"), "a") as f:
            f.write("clean line\nnew " + H + J + " line\n")
        run("git", "commit", "-qam", "built on box-7")
        r = subprocess.run([sys.executable, TOOL, "--diff", base, "HEAD"], cwd=g, env=self.env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("a.txt:3: home", r.stdout)
        self.assertRegex(r.stdout, r"commit [0-9a-f]{7} message:1: private list entry 2")
        self.assertNotIn("a.txt:1", r.stdout)
        self.assertIn("2 added lines and 1 commit messages", r.stderr)

    def test_this_repo_is_clean_of_generic_leaks(self):
        r = subprocess.run([sys.executable, TOOL, "--tree", "--no-private-list"], cwd=REPO,
                           env={"PATH": os.environ["PATH"], "HOME": self.dir}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout)


if __name__ == "__main__":
    unittest.main()
