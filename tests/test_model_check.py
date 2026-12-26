"""tools/fhc-model-check against a fake npm registry and fake claude binaries in a throwaway HOME; no network, no API."""
import datetime as dt
import json
import os
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
TOOL = os.path.join(REPO, "tools", "fhc-model-check")
REMINDER = os.path.join(REPO, "hooks", "claude-code", "fhc-delegate-reminder.sh")
OLD = {"haiku": ["claude-haiku-5-5", 0.1], "sonnet": ["claude-sonnet-5-6", 2], "opus": ["claude-opus-5-6", 4],
       "fable": ["claude-fable-5-2", 8]}

# registry.json: {"latest": V, "versions": {V: {name: [id, price] or null (fails)}}, "broken_global": [V, ...]}
NPM = r'''#!/usr/bin/env python3
import json, os, sys
H = os.environ["HOME"]; R = json.load(open(H + "/registry.json")); a = sys.argv[1:]
open(H + "/npm.log", "a").write(" ".join(a) + "\n")
if a[0] == "prefix": print(H + "/global")
elif a[0] == "view": print(R["latest"])
elif a[0] == "install":
    v = a[-1].rsplit("@", 1)[1]
    glob = "-g" in a
    root = H + "/global/lib" if glob else a[a.index("--prefix") + 1]
    if glob and v in R.get("npm_fails", []): sys.exit("npm ERR! disk full")
    d = root + "/node_modules/@anthropic-ai/claude-code"; os.makedirs(d, exist_ok=True)
    json.dump({"version": v, "bin": {"claude": "claude.py"}}, open(d + "/package.json", "w"))
    models = dict(R["versions"][v])
    if glob and v in R.get("broken_global", []): models["opus"] = None
    src = open(H + "/claude.tmpl").read().replace("@V@", v).replace("@M@", repr(models))
    if os.path.exists(d + "/claude.py"): os.unlink(d + "/claude.py")
    open(d + "/claude.py", "w").write(src); os.chmod(d + "/claude.py", 0o755)
else: sys.exit("unexpected npm " + a[0])
'''
CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
if a == ["--version"]: print("@V@ (Claude Code)"); sys.exit()
assert not [k for k in os.environ if k.startswith("ANTHROPIC_")], "the caller's ANTHROPIC_ variables leaked in"
m = @M@[a[a.index("--model") + 1]]
if m is None: print(json.dumps({"is_error": True, "result": "model not available"})); sys.exit(1)
u = {"inputTokens": 2, "outputTokens": 4, "cacheReadInputTokens": 100, "cacheCreationInputTokens": 700,
     "cacheCreationEphemeral1hInputTokens": 600}
u["costUSD"] = m[1] * (2 + 20 + 10 + 1200 + 125) / 1e6
print(json.dumps({"is_error": False, "result": "OK", "modelUsage": {m[0]: u}}))
'''


class ModelCheckTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = t.name
        os.makedirs(self.path("bin"))
        for name, text in (("bin/npm", NPM), ("claude.tmpl", CLAUDE)):
            with open(self.path(name), "w") as f:
                f.write(text)
            os.chmod(self.path(name), 0o755)
        self.env = {"HOME": self.home, "PATH": self.path("bin") + os.pathsep + os.environ["PATH"],
                    "ANTHROPIC_MODEL": "claude-opus-4-8"}
        self.registry("2.1.1", {"2.1.1": OLD})
        subprocess.run(["npm", "install", "-g", "x@2.1.1"], env=self.env, check=True)

    def path(self, *p):
        return os.path.join(self.home, *p)

    def registry(self, latest, versions, **more):
        with open(self.path("registry.json"), "w") as f:
            json.dump({"latest": latest, "versions": versions, **more}, f)

    def offer(self, change, **more):
        self.registry("2.1.10", {"2.1.1": OLD, "2.1.10": {**OLD, **change}}, **more)    # 10 > 1 only as a number

    def run_tool(self, *a, code=0):
        p = subprocess.run([TOOL, *a], env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        return p.stdout

    def version(self):
        with open(self.path("global/lib/node_modules/@anthropic-ai/claude-code/package.json")) as f:
            return json.load(f)["version"]

    def state(self, name):
        with open(self.path(".local/state/fhc-models", name)) as f:
            return json.load(f)

    def global_installs(self):
        with open(self.path("npm.log")) as f:
            return [x for x in f.read().splitlines() if x.startswith("install -g")][1:]      # less setUp's

    def test_updates_when_every_name_works(self):
        self.offer({"opus": ["claude-opus-5-7", 4], "sonnet": ["claude-sonnet-6", 1.5]})
        out = self.run_tool()
        self.assertEqual(self.version(), "2.1.10")
        self.assertIn("opus claude-opus-5-6 -> claude-opus-5-7", out)
        self.assertEqual(self.state("models.json")["models"]["opus"], "claude-opus-5-7")
        self.assertEqual(self.state("models.json")["price_per_mtok_in"]["fable"], 8)
        self.assertEqual(self.run_tool("--notice"), "")

    def test_recorded_models_reach_fhc(self):
        ask = [os.path.join(REPO, "hooks", "newest_models.py")]
        swap = lambda m: subprocess.run(["python3", *ask, m], env=self.env, capture_output=True, text=True).stdout.strip()  # noqa: E731
        self.assertEqual(swap("claude-opus-5-5"), "claude-opus-5-6")
        self.assertEqual(swap("claude-opus-5-7"), "claude-opus-5-7")       # newer than known: kept, not taken back
        self.offer({"opus": ["claude-opus-5-7", 4]})
        self.run_tool()
        self.assertEqual(swap("claude-opus-5-6[1m]"), "claude-opus-5-7[1m]")
        self.assertEqual(swap("claude-sonnet-5"), "claude-sonnet-5-6")
        for bad in ("{", "[]", '{"models": []}', '{"models": {"opus": 7, "sonnet": "claude-opus-9"}}'):
            with open(self.path(".local/state/fhc-models/models.json"), "w") as f:
                f.write(bad)
            self.assertEqual(swap("claude-opus-5-5"), "claude-opus-5-6", bad)
            self.assertEqual(swap("claude-sonnet-5"), "claude-sonnet-5-6", bad)

    def test_nothing_newer(self):
        self.assertIn("2.1.1 is the latest", self.run_tool())
        self.assertEqual(self.global_installs(), [])
        self.assertEqual(self.state("models.json")["models"]["opus"], "claude-opus-5-6")

    def test_failing_name_blocks_the_update(self):
        self.offer({"fable": None})
        self.assertIn("fable", self.run_tool(code=1))
        self.assertEqual((self.version(), self.global_installs()), ("2.1.1", []))
        self.assertIn("2.1.10 was not installed", self.run_tool("--notice"))

    def test_older_or_wrong_model_blocks_the_update(self):
        for model, words in ((["claude-opus-5-5", 4], "would go back"), (["claude-sonnet-5-6", 2], "ran as")):
            self.offer({"opus": model})
            self.assertIn(words, self.run_tool(code=1))
            self.assertEqual(self.global_installs(), [])

    def test_dearer_model_waits_for_approval(self):
        self.offer({"sonnet": ["claude-sonnet-6", 3]})
        self.run_tool(code=1)
        self.assertEqual(self.global_installs(), [])
        n = self.run_tool("--notice")
        self.assertIn("claude-sonnet-6 at $3", n)
        self.assertIn("--approve 2.1.10", n)
        self.run_tool("--approve", "2.1.9", code=2)
        self.assertEqual(self.version(), "2.1.1")
        self.run_tool("--approve", "2.1.10")
        self.assertEqual(self.version(), "2.1.10")
        self.assertEqual(self.run_tool("--notice"), "")

    def test_goes_back_when_the_installed_copy_fails(self):
        self.offer({}, broken_global=["2.1.10"])
        self.assertIn("2.1.1 was put back", self.run_tool(code=1))
        self.assertEqual(self.version(), "2.1.1")
        self.assertEqual(len(self.global_installs()), 2)               # it was installed, then taken back

    def test_going_back_fails_loudly(self):
        self.offer({}, broken_global=["2.1.10"], npm_fails=["2.1.1"])
        self.run_tool(code=1)
        self.assertIn("Fix by hand: npm install -g @anthropic-ai/claude-code@2.1.1", self.run_tool("--notice"))

    def test_outage_is_not_blamed_on_the_new_version(self):
        dead = {**OLD, "opus": None}
        self.registry("2.1.1", {"2.1.1": dead})
        subprocess.run(["npm", "install", "-g", "x@2.1.1"], env=self.env, check=True)
        self.registry("2.1.10", {"2.1.1": dead, "2.1.10": dead})
        self.assertIn("could not test", self.run_tool(code=1))
        self.assertEqual(self.version(), "2.1.1")

    def test_dry_run_changes_nothing(self):
        self.offer({"opus": ["claude-opus-5-7", 4]})
        self.assertIn("would replace 2.1.1", self.run_tool("--dry-run"))
        self.assertEqual(self.global_installs(), [])
        self.assertEqual(os.listdir(self.path(".local/state/fhc-models")), ["lock"])

    def test_hold_pauses_until_its_date(self):
        self.offer({})
        os.makedirs(self.path(".config/fhc-delegate"))
        for days, want in ((1, "2.1.1"), (0, "2.1.10")):
            with open(self.path(".config/fhc-delegate/model-check-hold"), "w") as f:
                f.write(f"{dt.date.today() + dt.timedelta(days=days)} benchmark running\n")
            self.run_tool()
            self.assertEqual(self.version(), want)

    def test_session_start_hook_passes_the_notice_on(self):
        def hook():
            p = subprocess.run([REMINDER], input=json.dumps({"cwd": self.home}), env=self.env, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            return p.stdout
        self.run_tool()
        self.assertNotIn("model-check", hook())
        self.offer({"sonnet": ["claude-sonnet-6", 3]})
        self.run_tool(code=1)
        text = json.loads(hook())["hookSpecificOutput"]["additionalContext"]
        self.assertIn("--approve 2.1.10", text)
        with open(self.path(".local/state/fhc-models/status.json"), "w") as f:
            json.dump({"time": (dt.datetime.now() - dt.timedelta(days=5)).isoformat(), "alert": False, "message": "ok"}, f)
        self.assertIn("last ran 5 days ago", hook())


if __name__ == "__main__":
    unittest.main()
