import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "tools", "fhc-history")


def enc(p):
    return "".join(c if c.isalnum() else "-" for c in p)


def user(text, ts, uuid, cwd):
    return {"type": "user", "uuid": uuid, "timestamp": ts, "cwd": cwd,
            "message": {"role": "user", "content": text}}


def asst(blocks, ts, uuid):
    return {"type": "assistant", "uuid": uuid, "timestamp": ts,
            "message": {"role": "assistant", "content": blocks}}


class HistoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        t = os.path.realpath(self.tmp.name)
        self.home = os.path.join(t, "home")
        self.proj = os.path.join(t, "proj")
        self.wt = os.path.join(t, "proj-wt")
        self.other = os.path.join(t, "other")
        for d in (self.home, self.proj, self.other):
            os.makedirs(d)
        self.env = dict(os.environ, HOME=self.home, CLAUDE_CONFIG_DIR=os.path.join(self.home, ".claude"),
                        XDG_CACHE_HOME=os.path.join(self.home, ".cache"), GIT_CONFIG_GLOBAL=os.devnull)
        g = lambda *a, cwd=self.proj: subprocess.run(["git", *a], cwd=cwd, env=self.env,
                                                    capture_output=True, text=True, check=True)
        g("init", "-q", "-b", "main")
        g("-c", "user.email=a@b", "-c", "user.name=x", "commit", "-q", "--allow-empty", "-m", "i")
        g("worktree", "add", "-q", self.wt)
        self.pdir = lambda cwd: os.path.join(self.home, ".claude", "projects", enc(cwd))

    def session(self, cwd, sid, lines, sub=None):
        d = self.pdir(cwd)
        if sub:
            d = os.path.join(d, sid, "subagents")
            sid = sub
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, sid + ".jsonl")
        with open(p, "w") as f:
            for l in lines:
                f.write((l if isinstance(l, str) else json.dumps(l)) + "\n")
        return p

    def run_tool(self, *args, cwd=None):
        r = subprocess.run([sys.executable, TOOL, *args], cwd=cwd or self.proj, env=self.env,
                           capture_output=True, text=True)
        return r

    def mark_fhc(self, sid):
        d = os.path.join(self.home, ".cache", "fhc", "sessions")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, sid + ".json"), "w") as f:
            f.write("{}")

    def populate(self):
        c = self.proj
        self.f1 = self.session(c, "sess-aaa", [
            user("please fix the zebra bug", "2026-12-01T10:00:00.000Z", "u1", c),
            asst([{"type": "text", "text": "Looking at the zebra handler now"},
                  {"type": "tool_use", "name": "Bash", "input": {"command": "grep -rn zebra src/"}}],
                 "2026-12-01T10:00:05.000Z", "a1"),
            {"type": "user", "uuid": "u2", "timestamp": "2026-12-01T10:00:06.000Z", "message": {
                "role": "user", "content": [{"type": "tool_result", "tool_use_id": "t",
                                             "content": [{"type": "text", "text": "src/zebra.py:3: def zebra_stripes()"}]}]}},
            user("duplicate prompt", "2026-12-01T10:01:00.000Z", "u3", c),
            user("duplicate prompt", "2026-12-01T10:01:00.000Z", "u3", c),     # duplicate line
            "{not json",
            {"type": "summary", "summary": "zebra"},
        ])
        self.f2 = self.session(self.wt, "sess-bbb", [
            user("worktree prompt mentions zebra too", "2026-12-05T09:00:00.000Z", "w1", self.wt)])
        self.f3 = self.session(self.other, "sess-ccc", [
            user("zebra in another project", "2026-12-06T09:00:00.000Z", "o1", self.other)])
        self.f4 = self.session(self.proj, "sess-aaa", [
            asst([{"type": "text", "text": "subagent says zebra"}], "2026-12-01T10:00:30.000Z", "s1")],
            sub="agent-1")
        self.mark_fhc("sess-bbb")

    def test_search_scope_order_and_excerpt(self):
        self.populate()
        r = self.run_tool("zebra")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = r.stdout
        self.assertNotIn("sess-ccc", out)                       # other project excluded
        self.assertIn("sess-bbb", out)                          # worktree folder included
        self.assertLess(out.index("sess-bbb"), out.index("sess-aaa"))   # newest first
        self.assertIn("%s:1" % self.f1, out)                    # file:line
        self.assertIn("tool_use:Bash", out)
        self.assertIn("tool_result", out)
        self.assertIn("zebra_stripes", out)                     # list-valued tool_result content
        self.assertIn("agent-1.jsonl", out)                     # subagent transcript

    def test_all_projects(self):
        self.populate()
        self.assertIn("sess-ccc", self.run_tool("--all-projects", "zebra").stdout)

    def test_and_semantics_and_no_match(self):
        self.populate()
        self.assertIn("zebra_stripes", self.run_tool("def", "zebra").stdout)
        r = self.run_tool("zebra", "giraffe")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "")

    def test_duplicates_collapsed(self):
        self.populate()
        out = self.run_tool("duplicate", "prompt").stdout
        self.assertEqual(out.count("duplicate prompt"), 1)

    def test_fhc_only_and_marker(self):
        self.populate()
        out = self.run_tool("--fhc-only", "zebra").stdout
        self.assertIn("sess-bbb", out)
        self.assertNotIn("sess-aaa", out)
        self.assertIn("[fhc]", out)

    def test_days(self):
        self.populate()
        old = 946684800
        os.utime(self.f1, (old, old))
        os.utime(self.f2, None)
        # The fixture timestamps are fixed dates, so choose a window that holds the 12-05 one (sess-bbb)
        # and not the 12-01 one (sess-aaa) whatever day the test runs on.
        import datetime
        age = (datetime.datetime.now(datetime.timezone.utc) - datetime.datetime(2026, 12, 5, 9, tzinfo=datetime.timezone.utc)).days
        out = self.run_tool("--days", str(age + 2), "zebra").stdout
        self.assertIn("sess-bbb", out)
        self.assertNotIn("sess-aaa", out)

    def test_unicode_and_quote_words(self):
        c = self.proj
        self.session(c, "sess-u", [user('say "héllo wörld" please', "2026-12-02T10:00:00Z", "x1", c)])
        self.assertIn("héllo", self.run_tool("wörld", '"héllo').stdout)

    def test_list(self):
        self.populate()
        out = self.run_tool("--list").stdout
        lines = out.splitlines()
        self.assertIn("SESSION", lines[0])
        row_b = [l for l in lines if l.startswith("sess-bbb")][0]
        row_a = [l for l in lines if l.startswith("sess-aaa")][0]
        self.assertNotIn("sess-ccc", out)
        self.assertNotIn("agent-1", out)
        self.assertLess(out.index("sess-bbb"), out.index("sess-aaa"))
        self.assertIn("yes", row_b)
        self.assertIn("no", row_a)
        # sess-aaa: prompts = u1 + u3 (deduped); tool_result user line is not a prompt
        self.assertRegex(row_a, r"\s2\s+no\s+please fix the zebra bug")
        self.assertIn("2026-12-01 ", row_a)
        self.assertEqual(len(self.run_tool("--list", "--fhc-only").stdout.splitlines()), 2)
        self.assertIn("sess-ccc", self.run_tool("--list", "--all-projects").stdout)

    def test_from_subdirectory_and_project_flag(self):
        self.populate()
        sub = os.path.join(self.proj, "sub")
        os.makedirs(sub)
        self.assertIn("sess-aaa", self.run_tool("zebra", cwd=sub).stdout)
        self.assertIn("sess-ccc", self.run_tool("--project", self.other, "zebra", cwd=sub).stdout)

    def test_read_only(self):
        self.populate()
        before = {p: os.stat(p).st_mtime_ns for p in (self.f1, self.f2)}
        self.run_tool("zebra")
        self.run_tool("--list")
        self.assertEqual(before, {p: os.stat(p).st_mtime_ns for p in (self.f1, self.f2)})

    def test_no_sessions_dir(self):
        r = self.run_tool("--list", cwd=self.other)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.run_tool("anything", cwd=self.other).returncode, 1)


if __name__ == "__main__":
    unittest.main()
