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


def write(path, text, mode="w"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode) as f:
        f.write(text)


class SkillsTest(unittest.TestCase):
    """--tools Bash leaves out Claude Code's Skill tool, so fhc lists skills itself (not with --stock)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # realpath: the project paths come from the real cwd, and macOS's temp folder sits behind a symlink.
        t = self.root = os.path.realpath(self.tmp.name)
        self.home = os.path.join(t, "home")
        self.user = os.path.join(self.home, ".claude", "skills")
        self.proj = os.path.join(t, "proj")
        os.makedirs(os.path.join(self.proj, ".git"))
        self.cwd = os.path.join(self.proj, "sub")
        os.makedirs(self.cwd)

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, *args, env=None):
        e = dict(os.environ, HOME=self.home)
        e.pop("CLAUDE_CONFIG_DIR", None)
        e.pop("FHC_SKILLS", None)
        e.update(env or {})
        argv = [sys.executable, SCRIPT] + (list(args) or [os.path.join(ROOT, "prompt.md")])
        r = subprocess.run(argv, cwd=self.cwd, env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def skill(self, base, folder, text):
        path = os.path.join(base, folder, "SKILL.md")
        write(path, text)
        return path

    def test_user_skill_listed(self):
        path = self.skill(self.user, "alpha", "---\nname: alpha-skill\ndescription: Does alpha things.\n---\nbody\n")
        out = self.build()
        self.assertIn(f"- alpha-skill: Does alpha things. ({path})", out)
        self.assertNotIn("body", out.split("# Skills")[1])
        # The list sits after the handoff paragraph and before the project instructions.
        write(os.path.join(self.cwd, "AGENTS.md"), "AGENTS-MARKER")
        out = self.build(os.path.join(ROOT, "prompt.md"), "--handoff")
        self.assertLess(out.index("FHC_HANDOFF"), out.index("# Skills"))
        self.assertLess(out.index("# Skills"), out.index("# Project instructions"))

    def test_project_skill_listed(self):
        path = self.skill(os.path.join(self.proj, ".claude", "skills"), "beta",
                          "---\nname: beta\ndescription: 'Quoted beta.'\n---\n")
        self.assertIn(f"- beta: Quoted beta. ({path})", self.build())

    def test_symlinked_skill_dir_listed(self):
        real = os.path.join(self.root, "elsewhere", "gamma")
        write(os.path.join(real, "SKILL.md"), "---\nname: gamma\ndescription: Linked.\n---\n")
        os.makedirs(self.user)
        os.symlink(real, os.path.join(self.user, "gamma"))
        self.assertIn("- gamma: Linked. (", self.build())

    def test_name_clash_project_wins_once(self):
        self.skill(self.user, "dup", "---\nname: dup\ndescription: USER-VERSION\n---\n")
        path = self.skill(os.path.join(self.proj, ".claude", "skills"), "dup",
                          "---\nname: dup\ndescription: PROJECT-VERSION\n---\n")
        out = self.build()
        self.assertIn(f"- dup: PROJECT-VERSION ({path})", out)
        self.assertNotIn("USER-VERSION", out)
        self.assertEqual(out.count("- dup:"), 1)

    def test_folded_description(self):
        self.skill(self.user, "fold", "---\nname: fold\ndescription: >\n  First line\n  second line.\n"
                                      "other: x\n---\n")
        self.skill(self.user, "lit", "---\ndescription: |-\n  Literal one\n\n  literal two.\nname: lit\n---\n")
        out = self.build()
        self.assertIn("- fold: First line second line. (", out)
        self.assertIn("- lit: Literal one literal two. (", out)

    def test_long_description_truncated(self):
        self.skill(self.user, "long", "---\nname: long\ndescription: " + "word " * 200 + "\n---\n")
        line = [l for l in self.build().splitlines() if l.startswith("- long:")][0]
        self.assertIn("... (", line)
        self.assertLess(len(line), 300 + 200)

    def test_missing_frontmatter_uses_folder_name(self):
        path = self.skill(self.user, "plain", "# Just a heading\n\nname: not-this\n")
        self.skill(self.user, "unclosed", "---\nname: never-closed\n")
        out = self.build()
        self.assertIn(f"- plain ({path})", out)
        self.assertIn("- unclosed (", out)
        self.assertNotIn("not-this", out)
        self.assertNotIn("never-closed", out)

    def test_bad_files_skipped(self):
        self.skill(self.user, "good", "---\nname: good\ndescription: fine\n---\n")
        write(os.path.join(self.user, "binary", "SKILL.md"), b"---\nname: \xff\xfe\n---\n", "wb")
        os.makedirs(os.path.join(self.user, "dirnotfile", "SKILL.md"))
        os.symlink(os.path.join(self.root, "missing"), os.path.join(self.user, "dangling"))
        locked = os.path.join(self.user, "locked", "SKILL.md")
        write(locked, "---\nname: locked\n---\n")
        os.chmod(locked, 0)
        try:
            out = self.build()
        finally:
            os.chmod(locked, 0o644)
        self.assertIn("- good: fine (", out)
        for name in ("binary", "dirnotfile", "dangling"):
            self.assertNotIn(f"- {name}", out)
        if os.geteuid() != 0:  # root can read a mode-0 file
            self.assertNotIn("- locked", out)

    def test_opt_out(self):
        self.skill(self.user, "alpha", "---\nname: alpha\n---\n")
        out = self.build(env={"FHC_SKILLS": "0"})
        self.assertNotIn("# Skills", out)
        self.assertNotIn("alpha", out)

    def test_no_skills_no_section(self):
        os.makedirs(self.user)  # an empty folder is no skills too
        out = self.build()
        self.assertNotIn("# Skills", out)
        # Same bytes as with the feature switched off: nothing else in the prompt moved.
        self.assertEqual(out, self.build(env={"FHC_SKILLS": "0"}))

    def test_stock_no_section(self):
        self.skill(self.user, "alpha", "---\nname: alpha\n---\n")
        out = self.build("--stock", "--handoff", "--done", "true")
        self.assertNotIn("# Skills", out)
        self.assertNotIn("alpha", out)

    def test_sorted_and_deterministic(self):
        for name in ("zeta", "alpha", "mu"):
            self.skill(self.user, name, f"---\nname: {name}\ndescription: d\n---\n")
        self.skill(os.path.join(self.proj, ".claude", "skills"), "beta", "---\nname: beta\n---\n")
        out = self.build()
        names = [l[2:].split(":")[0].split(" (")[0] for l in out.split("# Skills")[1].splitlines()
                 if l.startswith("- ")]
        self.assertEqual(names, ["alpha", "beta", "mu", "zeta"])
        self.assertEqual(out, self.build())

    def test_config_dir_respected(self):
        cfg = os.path.join(self.root, "cfg")
        path = self.skill(os.path.join(cfg, "skills"), "cfgskill", "---\nname: cfgskill\n---\n")
        self.skill(self.user, "homeskill", "---\nname: homeskill\n---\n")
        out = self.build(env={"CLAUDE_CONFIG_DIR": cfg})
        self.assertIn(f"- cfgskill ({path})", out)
        self.assertNotIn("homeskill", out)

    def test_project_walk_stops_at_git_root(self):
        self.skill(os.path.join(self.root, ".claude", "skills"), "abovegit", "---\nname: abovegit\n---\n")
        self.skill(os.path.join(self.cwd, ".claude", "skills"), "insub", "---\nname: insub\n---\n")
        out = self.build()
        self.assertIn("- insub (", out)
        self.assertNotIn("abovegit", out)



class SeeTest(unittest.TestCase):
    """--see: one paragraph after prompt.md's "Tool: Bash." paragraph; without it the prompt is unchanged."""

    def build(self, *args):
        with tempfile.TemporaryDirectory() as t:
            env = dict(os.environ, HOME=t, FHC_SKILLS="0")
            env.pop("CLAUDE_CONFIG_DIR", None)
            return subprocess.run([sys.executable, SCRIPT, *args], cwd=t, env=env, capture_output=True, text=True,
                                  check=True).stdout

    def test_paragraph_only_with_see(self):
        sys.path.insert(0, os.path.join(ROOT, "hooks"))
        from build_prompt import SEE
        md = os.path.join(ROOT, "prompt.md")
        with open(md, encoding="utf-8") as f:
            source = f.read()
        for extra in ([], ["/x/transcript.json", "--delegate", "--handoff", "--done", "make test", "--headless",
                           "--deadline"]):
            with self.subTest(extra=extra):
                plain = self.build(md, *extra)
                seen = self.build(md, *extra, "--see")
                self.assertNotIn(SEE, plain)
                self.assertEqual(seen.count(SEE), 1)
                self.assertEqual(seen.replace("\n\n" + SEE, "", 1), plain)   # the only difference
                tool_par = next(par for par in source.split("\n\n") if par.startswith("Tool: Bash."))
                self.assertIn(tool_par + "\n\n" + SEE + "\n\n", seen)       # right after the Tool paragraph
        # Without --see (and without FHC_JOBS=1) the prompt is prompt.md with its slots filled: nothing else was added.
        expected = source.replace("{transcript_section}\n\n", "").replace("{meter_when}", "After each tool call")
        self.assertEqual(self.build(md), expected.rstrip() + "\n")

    def test_see_ignored_with_stock(self):
        self.assertEqual(self.build("--stock", "--handoff", "--see"), self.build("--stock", "--handoff"))

    def test_see_needs_the_tool_paragraph(self):
        with tempfile.TemporaryDirectory() as t:
            md = os.path.join(t, "prompt.md")
            with open(md, "w") as f:
                f.write("Intro.\n\nNo tool paragraph here.\n")
            r = subprocess.run([sys.executable, SCRIPT, md, "--see"], cwd=t, capture_output=True, text=True,
                               env=dict(os.environ, HOME=t, FHC_SKILLS="0"))
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("--see needs a paragraph", r.stderr)


if __name__ == "__main__":
    unittest.main()
