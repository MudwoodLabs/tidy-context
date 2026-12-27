"""The fhc-delegate Claude Code hooks (hooks/claude-code/): their shell test suites, the audit script, and
install.py against a throwaway HOME (links, lists, settings.json registration, idempotence, backups)."""
import json
import os
import re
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


class ReadmeClaims(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(REPO, "README.md")) as f:
            self.text = f.read()
        self.flat = " ".join(self.text.split())

    def test_measurement_limits_match_the_table(self):
        table = self.text.split("### fhc vs stock Claude Code, by model")[1].split("What this supports")[0]
        rows = [l.split("|") for l in table.splitlines() if l.startswith("|")][2:]
        self.assertGreaterEqual(len(rows), 8)
        runs = [int(n) for r in rows for n in re.findall(r"\d+", r[3])]
        self.assertIn(f"With {min(runs)} to {max(runs)} runs per setup", self.flat)
        partial = [r for r in rows if "39/39" in r[4]]
        self.assertEqual(len(partial), 1)
        for cell in partial[0][4:6]:
            self.assertIn("of the defects that could be graded", cell)
        self.assertIn("rounds of 5, 4 and 5 planted defects, 3 runs each: 9 runs and 42 defects per setup", self.flat)

    def test_hook_requirements_are_stated(self):
        section = self.flat.split("### Delegation hooks for stock Claude Code")[1].split("## Use in any project")[0]
        self.assertIn("need `bash` (macOS's own 3.2 works), `jq` and, for the counter and the Stop hook, `flock`", section)
        self.assertIn("Without it the counter does nothing, silently, and the Stop hook only checks posted reports", section)

    @unittest.skipIf(NEEDS, f"the hooks need {', '.join(NEEDS)} (not installed here)")
    def test_without_flock_the_counter_does_nothing_stop_only_checks_posts_and_the_guard_works(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        proj, exempt, tp = (os.path.join(d, n) for n in ("proj", "exempt", "t.jsonl"))
        os.mkdir(proj)
        open(exempt, "w").close()
        with open(tp, "w") as f:
            f.write('{"type":"user","message":{"content":"go"}}\n'
                    '{"type":"assistant","message":{"content":[{"type":"text","text":"done"}]}}\n')
        tp_posted = os.path.join(d, "posted.jsonl")
        with open(tp_posted, "w") as f:
            f.write('{"type":"user","message":{"content":"go"}}\n' + json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "mcp__claude-code-remote__send_message",
                 "input": {"session_id": "s", "visibility": "posted_to_shared_channel", "message": "done"}}]}}) + "\n")
        tools = ("bash", "env", "jq", "git", "awk", "sed", "grep", "cat", "dirname", "readlink", "head", "tail", "mkdir",
                 "tr", "wc", "cut")
        for have_flock in (True, False):                       # True is the control: the same setup does block
            path = os.path.join(d, f"bin-{have_flock}")
            os.mkdir(path)
            for t in tools + (("flock",) if have_flock else ()):
                os.symlink(shutil.which(t), os.path.join(path, t))
            # empty FHC_HOOK_EXTRA_PATH: otherwise the hooks would find a Homebrew flock that PATH here leaves out
            env = {"HOME": d, "PATH": path, "FHC_HOOK_EXTRA_PATH": "", "FHC_EXEMPT_PATHS": exempt, "FHC_NUDGE_STATE_DIR": os.path.join(d, f"st-{have_flock}")}
            run = lambda hook, **kw: subprocess.run([os.path.join(HOOKS, hook)], input=json.dumps(
                {"session_id": "s", "cwd": proj, **kw}), capture_output=True, text=True, env=env)
            for _ in range(3):
                run("fhc-nudge-counter.sh", tool_name="Bash", tool_input={"command": "ls"})
            stop = run("fhc-nudge-stop.sh", transcript_path=tp)
            self.assertEqual(stop.returncode, 0, stop.stderr)
            self.assertEqual('"block"' in stop.stdout, have_flock)
            posted = run("fhc-nudge-stop.sh", transcript_path=tp_posted)       # needs no state file, so no flock
            self.assertIn('"block"', posted.stdout)
            self.assertIn('"deny"', run("fhc-delegate-guard.sh", tool_name="Bash", tool_input={"command": "pytest"}).stdout)


    @unittest.skipIf(NEEDS, f"the hooks need {', '.join(NEEDS)} (not installed here)")
    def test_flock_is_found_in_the_appended_directories_which_come_last(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        proj, exempt, tp, path, extra, bad = (os.path.join(d, n) for n in
                                              ("proj", "exempt", "t.jsonl", "bin", "extra", "bad"))
        for p in (proj, path, extra, bad):
            os.mkdir(p)
        open(exempt, "w").close()
        with open(tp, "w") as f:
            f.write('{"type":"user","message":{"content":"go"}}\n'
                    '{"type":"assistant","message":{"content":[{"type":"text","text":"done"}]}}\n')
        for t in ("bash", "env", "jq", "git", "awk", "sed", "grep", "cat", "dirname", "readlink", "head", "tail",
                  "mkdir", "tr", "wc", "cut"):
            os.symlink(shutil.which(t), os.path.join(path, t))
        os.symlink(shutil.which("flock"), os.path.join(extra, "flock"))
        with open(os.path.join(bad, "flock"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(os.path.join(bad, "flock"), 0o755)

        def blocks(name, path_value, **more):
            env = {"HOME": d, "PATH": path_value, "FHC_EXEMPT_PATHS": exempt,
                   "FHC_NUDGE_STATE_DIR": os.path.join(d, name), **more}
            run = lambda hook, **kw: subprocess.run([os.path.join(HOOKS, hook)], input=json.dumps(
                {"session_id": "s", "cwd": proj, **kw}), capture_output=True, text=True, env=env)
            for _ in range(3):
                run("fhc-nudge-counter.sh", tool_name="Bash", tool_input={"command": "ls"})
            return '"block"' in run("fhc-nudge-stop.sh", transcript_path=tp).stdout

        self.assertTrue(blocks("st-extra", path, FHC_HOOK_EXTRA_PATH=extra))     # flock only in the appended dir
        with_real = path + os.pathsep + extra
        self.assertTrue(blocks("st-order", with_real, FHC_HOOK_EXTRA_PATH=bad))  # appended: the broken one loses
        defaults = os.pathsep.join(("/opt/homebrew/bin", "/usr/local/bin"))
        if shutil.which("flock", path=defaults):                                 # e.g. a Mac with Homebrew flock
            self.assertTrue(blocks("st-default", path))

    @unittest.skipIf(NEEDS, f"the hooks need {', '.join(NEEDS)} (not installed here)")
    def test_guard_and_reminder_find_jq_in_the_appended_directories(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        proj, path, extra = (os.path.join(d, n) for n in ("proj", "bin", "extra"))
        for p in (proj, path, extra):
            os.mkdir(p)
        for t in ("bash", "env", "git", "awk", "sed", "grep", "cat", "dirname", "readlink", "head", "cut", "tr"):
            os.symlink(shutil.which(t), os.path.join(path, t))
        os.symlink(shutil.which("jq"), os.path.join(extra, "jq"))
        for hook, want in (("fhc-delegate-guard.sh", '"deny"'), ("fhc-delegate-reminder.sh", "additionalContext")):
            for extra_path, found in ((extra, True), ("", False)):
                r = subprocess.run([os.path.join(HOOKS, hook)], capture_output=True, text=True, input=json.dumps(
                    {"session_id": "s", "cwd": proj, "tool_name": "Bash", "tool_input": {"command": "pytest"}}),
                    env={"HOME": d, "PATH": path, "FHC_HOOK_EXTRA_PATH": extra_path})
                self.assertEqual(want in r.stdout, found, f"{hook} {extra_path!r}: {r.stdout}{r.stderr}")


class Separators(unittest.TestCase):
    """bash 3.2 (macOS) does not split on IFS=$'\\001', and bash 5 does, so only the source shows it on Linux."""

    @staticmethod
    def unsplittable(source):
        found = []
        for value in re.findall(r"""IFS=(\$'(?:\\.|[^'\\])*'|'[^']*'|"[^"]*"|[^\s;]*)""", source):
            text = value[2:-1].encode().decode("unicode_escape") if value.startswith("$'") else value
            if "\x01" in text or "\x7f" in text:          # the two bytes bash 3.2 uses internally
                found.append(value)
        return found

    def test_no_hook_splits_on_a_byte_bash_3_2_cannot(self):
        for bad in (r"IFS=$'\001' read a b", r"IFS=$'\x01' read a b", r"IFS=$'\177' read a", "IFS='\x01' read a"):
            self.assertTrue(self.unsplittable(bad), bad)                        # the check itself fires
        self.assertEqual(self.unsplittable(r"IFS=$'\037' read a b; IFS= read -r x; IFS='|' read y"), [])
        files = sorted(n for n in os.listdir(HOOKS) if n.endswith(".sh"))
        self.assertGreaterEqual(set(files), {"fhc-nudge-counter.sh", "fhc-nudge-stop.sh", "fhc-scope.sh",
                                             "fhc-delegate-guard.sh", "fhc-delegate-reminder.sh"}, files)
        for name in files:
            with open(os.path.join(HOOKS, name)) as f:
                self.assertEqual(self.unsplittable(f.read()), [], f"{name} (read: {', '.join(files)})")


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
            self.assertTrue(os.path.isfile(os.path.join(self.home, ".config", "systemd", "user", "fhc-model-check.timer")))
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
