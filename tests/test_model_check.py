"""tools/fhc-model-check against a fake npm registry and fake claude binaries in a throwaway HOME; no network, no API."""
import datetime as dt
import json
import os
import signal
import subprocess
import tempfile
import time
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
    if glob and v in R.get("slow", []):
        import subprocess, time
        subprocess.Popen(["sh", "-c", "sleep 2; touch $HOME/late-write"]); open(H + "/started", "w").close(); time.sleep(30)
    d = root + "/node_modules/@anthropic-ai/claude-code"; os.makedirs(d, exist_ok=True)
    json.dump({"version": R.get("delivers", v) if not glob else v, "bin": {"claude": "claude.py"}}, open(d + "/package.json", "w"))
    models = dict(R["versions"][v])
    if glob and v in R.get("broken_global", []): models["opus"] = None
    src = open(H + "/claude.tmpl").read().replace("@V@", v).replace("@M@", repr(models))
    if os.path.exists(d + "/claude.py"): os.unlink(d + "/claude.py")
    open(d + "/claude.py", "w").write(src); os.chmod(d + "/claude.py", 0o755)
    if glob:
        os.makedirs(H + "/global/bin", exist_ok=True); link = H + "/global/bin/claude"
        if os.path.lexists(link): os.unlink(link)
        if v not in R.get("no_command", []): os.symlink(d + "/claude.py", link)
        if v in R.get("killed", []): import signal; os.kill(os.getppid(), signal.SIGKILL)
else: sys.exit("unexpected npm " + a[0])
'''
CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
if a == ["--version"]: print("@V@ (Claude Code)"); sys.exit()
assert not [k for k in os.environ if k.startswith(("ANTHROPIC_", "CLAUDE", "FHC_"))], "the caller's variables leaked in"
assert a[a.index("--setting-sources") + 1] == "" and os.environ["DISABLE_AUTOUPDATER"] == "1"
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
        for name, text in (("bin/notify-send", "#!/bin/sh\necho \"$@\" >> \"$HOME/desktop.log\"\n"), ("bin/npm", NPM), ("claude.tmpl", CLAUDE)):
            with open(self.path(name), "w") as f:
                f.write(text)
            os.chmod(self.path(name), 0o755)
        self.env = {"HOME": self.home, "PATH": self.path("bin") + os.pathsep + os.environ["PATH"],
                    "ANTHROPIC_MODEL": "claude-opus-4-8", "CLAUDECODE": "1", "FHC_RUN": "x"}
        self.registry("2.1.9", {"2.1.9": OLD})
        subprocess.run(["npm", "install", "-g", "x@2.1.9"], env=self.env, check=True)

    def path(self, *p):
        return os.path.join(self.home, *p)

    def registry(self, latest, versions, **more):
        with open(self.path("registry.json"), "w") as f:
            json.dump({"latest": latest, "versions": versions, **more}, f)

    def offer(self, change, **more):
        self.registry("2.1.10", {"2.1.9": OLD, "2.1.10": {**OLD, **change}}, **more)    # 10 > 9 only as a number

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
        self.assertIn("2.1.9 is the latest", self.run_tool())
        self.assertEqual(self.global_installs(), [])
        self.assertEqual(self.state("models.json")["models"]["opus"], "claude-opus-5-6")

    def test_failing_name_blocks_the_update(self):
        self.offer({"fable": None})
        self.assertIn("fable", self.run_tool(code=1))
        self.assertEqual((self.version(), self.global_installs()), ("2.1.9", []))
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
        self.run_tool("--approve", "2.1.8", code=2)
        self.assertEqual(self.version(), "2.1.9")
        self.run_tool("--approve", "2.1.10")
        self.assertEqual(self.version(), "2.1.10")
        self.assertEqual(self.run_tool("--notice"), "")

    def test_goes_back_when_the_installed_copy_fails(self):
        self.offer({}, broken_global=["2.1.10"])
        self.assertIn("2.1.9 is in place and starts", self.run_tool(code=1))
        self.assertEqual(self.version(), "2.1.9")
        self.assertEqual(len(self.global_installs()), 2)               # it was installed, then taken back

    def test_going_back_fails_loudly(self):
        self.offer({}, broken_global=["2.1.10"], npm_fails=["2.1.9"])
        self.run_tool(code=1)
        self.assertIn("Fix by hand: npm install -g @anthropic-ai/claude-code@2.1.9", self.run_tool("--notice"))
        with open(self.path("desktop.log")) as f:                          # said outside Claude Code too
            self.assertIn("Fix by hand", f.read())

    def test_outage_is_not_blamed_on_the_new_version(self):
        dead = {**OLD, "opus": None}
        self.registry("2.1.9", {"2.1.9": dead})
        subprocess.run(["npm", "install", "-g", "x@2.1.9"], env=self.env, check=True)
        self.registry("2.1.10", {"2.1.9": dead, "2.1.10": dead})
        self.assertIn("could not compare", self.run_tool(code=1))
        self.assertEqual(self.version(), "2.1.9")

    def break_opus(self, latest_opus):
        self.registry("2.1.9", {"2.1.9": {**OLD, "opus": None}})
        subprocess.run(["npm", "install", "-g", "x@2.1.9"], env=self.env, check=True)
        self.registry("2.1.10", {"2.1.9": OLD, "2.1.10": {**OLD, "opus": latest_opus}})

    def test_failed_call_on_the_old_version_does_not_skip_the_price_check(self):
        self.break_opus(["claude-opus-6", 40])
        self.assertIn("could not compare", self.run_tool(code=1))          # no recorded price either
        self.registry("2.1.9", {"2.1.9": OLD})
        subprocess.run(["npm", "install", "-g", "x@2.1.9"], env=self.env, check=True)
        self.run_tool()                                                    # records $4
        self.break_opus(["claude-opus-6", 40])
        self.assertIn("claude-opus-6 at $40", self.run_tool(code=1))
        self.assertEqual(self.version(), "2.1.9")
        self.break_opus(["claude-opus-5-7", 4])
        self.assertIn("opus claude-opus-5-6 -> claude-opus-5-7", self.run_tool())

    def test_killed_after_install_is_undone_by_the_next_run(self):
        self.offer({}, killed=["2.1.10"], broken_global=["2.1.10"])
        self.run_tool(code=-9)
        self.assertEqual(self.version(), "2.1.10")
        self.offer({})
        self.assertIn("cut short", self.run_tool(code=1))
        self.assertEqual(self.version(), "2.1.9")
        self.run_tool()                                                    # and the run after that can update
        self.assertEqual(self.version(), "2.1.10")

    def kill_mid_update(self, **more):
        self.offer({}, killed=["2.1.10"], broken_global=["2.1.10"])
        self.run_tool(code=-9)
        self.offer({}, **more)

    def pending(self):
        return self.path(".local/state/fhc-models/pending.json")

    def test_interrupt_stops_npm_and_its_children(self):
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            self.offer({}, slow=["2.1.10"])
            p = subprocess.Popen([TOOL], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(200):
                if os.path.exists(self.path("started")):
                    break
                time.sleep(0.05)
            self.assertIn("another check is running", subprocess.run([TOOL], env=self.env, capture_output=True, text=True).stderr)
            p.send_signal(sig)
            self.assertNotEqual(p.wait(20), 0)
            time.sleep(2.5)
            self.assertFalse(os.path.exists(self.path("late-write")), sig)
            os.unlink(self.path("started"))

    def test_a_version_put_there_by_hand_is_not_undone(self):
        self.kill_mid_update()
        self.registry("2.1.11", {"2.1.9": OLD, "2.1.11": OLD})
        subprocess.run(["npm", "install", "-g", "x@2.1.11"], env=self.env, check=True)
        self.run_tool()
        self.assertEqual(self.version(), "2.1.11")
        self.assertFalse(os.path.exists(self.pending()))

    def test_pause_does_not_hold_up_the_undo(self):
        self.kill_mid_update()
        os.makedirs(self.path(".config/fhc-delegate"))
        with open(self.path(".config/fhc-delegate/model-check-hold"), "w") as f:
            f.write(f"{dt.date.today() + dt.timedelta(days=3)} benchmark\n")
        self.assertEqual(self.run_tool("--notice"), "")                    # might still be running
        old = dt.datetime.now().timestamp() - 3 * 3600
        os.utime(self.pending(), (old, old))
        with open(self.path(".local/state/fhc-models/status.json"), "w") as f:
            json.dump({"time": "2026-01-01T00:00:00", "alert": True, "message": "an older alert"}, f)
        self.assertIn("cut short", self.run_tool("--notice"))
        self.assertIn("cut short", self.run_tool("--dry-run", code=1))
        self.run_tool(code=1)
        self.assertEqual(self.version(), "2.1.9")

    def pause(self):
        os.makedirs(self.path(".config/fhc-delegate"), exist_ok=True)
        with open(self.path(".config/fhc-delegate/model-check-hold"), "w") as f:
            f.write(f"{dt.date.today() + dt.timedelta(days=3)} benchmark\n")

    def test_leftover_pending_file_does_not_end_a_pause(self):
        self.offer({})
        os.makedirs(self.path(".local/state/fhc-models"))
        with open(self.pending(), "w") as f:
            f.write('{"from": "2.1.9", "to": "2.1.10"}')
        self.pause()
        self.assertIn("paused", self.run_tool())
        self.assertEqual(self.version(), "2.1.9")

    def test_interrupted_version_that_passes_is_kept(self):
        self.kill_mid_update()
        subprocess.run(["npm", "install", "-g", "x@2.1.10"], env=self.env, check=True)
        self.pause()
        self.run_tool()
        self.assertEqual(self.version(), "2.1.10")
        self.kill_mid_update_to_dearer()

    def test_outage_does_not_undo_an_interrupted_update(self):
        dead = {n: None for n in OLD}
        self.registry("2.1.10", {"2.1.10": dead})
        subprocess.run(["npm", "install", "-g", "x@2.1.10"], env=self.env, check=True)
        os.makedirs(self.path(".local/state/fhc-models"))
        with open(self.pending(), "w") as f:
            f.write('{"from": "2.1.9", "to": "2.1.10"}')
        out = self.run_tool(code=1)
        self.assertIn("could not be judged", out)
        self.assertIn("npm install -g @anthropic-ai/claude-code@2.1.9", out)
        self.assertEqual(self.version(), "2.1.10")
        self.assertTrue(os.path.exists(self.pending()))

    def test_approved_update_that_was_killed_stays_approved(self):
        self.run_tool()                                                    # records $4
        self.offer({"opus": ["claude-opus-6", 40]}, killed=["2.1.10"])
        self.run_tool(code=1)
        self.run_tool("--approve", "2.1.10", code=-9)
        self.pause()
        self.run_tool()
        self.assertEqual(self.version(), "2.1.10")
        self.assertEqual(self.run_tool("--notice"), "")                    # the question is answered
        os.unlink(self.path(".config/fhc-delegate/model-check-hold"))
        self.run_tool()                                                    # and the approval is remembered

    def test_settled_alert_is_cleared_during_a_pause(self):
        self.offer({}, broken_global=["2.1.10"], npm_fails=["2.1.9"])
        self.run_tool(code=1)
        self.assertIn("Fix by hand", self.run_tool("--notice"))
        self.offer({})
        subprocess.run(["npm", "install", "-g", "x@2.1.9"], env=self.env, check=True)
        self.pause()
        self.run_tool()
        self.assertEqual(self.run_tool("--notice"), "")

    def test_pause_after_an_interrupted_approval_keeps_the_question(self):
        self.offer({"sonnet": ["claude-sonnet-6", 3]})
        self.run_tool(code=1)
        with open(self.pending(), "w") as f:
            f.write('{"from": "2.1.9", "to": "2.1.10"}')
        self.pause()
        self.run_tool()
        self.assertIn("--approve 2.1.10", self.run_tool("--notice"))

    def test_nohup_is_respected(self):
        self.offer({}, slow=["2.1.10"])
        p = subprocess.Popen(["nohup", TOOL], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(200):
            if os.path.exists(self.path("started")):
                break
            time.sleep(0.05)
        p.send_signal(signal.SIGHUP)
        time.sleep(1)
        self.assertIsNone(p.poll())
        p.terminate()
        p.wait(20)

    def kill_mid_update_to_dearer(self):
        with open(self.path(".local/state/fhc-models/models.json"), "w") as f:
            json.dump({"models": {"opus": "claude-opus-5-6"}, "price_per_mtok_in": {"opus": 1}}, f)
        with open(self.pending(), "w") as f:
            f.write('{"from": "2.1.9", "to": "2.1.10"}')
        self.run_tool(code=1)
        self.assertEqual(self.version(), "2.1.9")

    def test_no_check_runs_beside_a_leftover_npm(self):
        self.offer({}, slow=["2.1.10"])
        p = subprocess.Popen([TOOL], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(200):
            if os.path.exists(self.path("started")):
                break
            time.sleep(0.05)
        p.kill()
        p.wait()
        r = subprocess.run([TOOL], env=self.env, capture_output=True, text=True)
        subprocess.run(["pkill", "-KILL", "-f", self.path("bin/npm")])
        self.assertIn("another check is running", r.stderr)

    def test_fix_by_hand_stays_visible(self):
        self.offer({}, broken_global=["2.1.10"], npm_fails=["2.1.9"])
        self.run_tool(code=1)
        old = dt.datetime.now().timestamp() - 3 * 3600
        os.utime(self.pending(), (old, old))
        self.assertIn("Fix by hand", self.run_tool("--notice"))

    def test_approve_after_a_kill_says_it_was_not_acted_on(self):
        self.kill_mid_update()
        self.assertIn("approval was not acted on", self.run_tool("--approve", "2.1.10", code=1))

    def test_damaged_pending_file(self):
        for text in ("", "{}"):
            self.kill_mid_update()
            with open(self.pending(), "w") as f:
                f.write(text)
            os.unlink(self.path("global/bin/claude"))
            self.assertIn("does not start", self.run_tool(code=1))
            subprocess.run(["npm", "install", "-g", "x@2.1.9"], env=self.env, check=True)
            self.run_tool()                                                # a working claude clears it
            self.assertEqual(self.version(), "2.1.10")
            subprocess.run(["npm", "install", "-g", "x@2.1.9"], env=self.env, check=True)

    def test_unapproved_price_is_not_accepted_by_the_next_release(self):
        self.run_tool()
        dear = {**OLD, "opus": ["claude-opus-6", 40]}
        self.registry("2.1.10", {"2.1.10": dear})
        subprocess.run(["npm", "install", "-g", "x@2.1.10"], env=self.env, check=True)
        self.run_tool(code=1)
        self.registry("2.1.11", {"2.1.10": dear, "2.1.11": dear})
        self.assertIn("--approve 2.1.11", self.run_tool(code=1))
        self.assertEqual(self.version(), "2.1.10")

    def test_wrong_delivery_and_crash_are_reported(self):
        self.offer({}, delivers="2.1.7")
        self.assertIn("npm delivered Claude Code 2.1.7", self.run_tool(code=1))
        self.offer({})
        with open(self.path(".local/state/fhc-models/models.json"), "w") as f:
            f.write('{"models": 5, "price_per_mtok_in": {"opus": "x"}}')
        self.run_tool()                                                    # damaged record: measured prices are used
        with open(self.path("global/lib/node_modules/@anthropic-ai/claude-code/package.json"), "w") as f:
            f.write('{"version": 5, "bin": {"claude": "claude.py"}}')
        self.assertIn("the check crashed", self.run_tool(code=1))
        self.assertIn("the check crashed", self.run_tool("--notice"))

    def test_missing_claude_command_is_a_failed_install(self):
        self.offer({}, no_command=["2.1.10"])
        self.assertIn("claude command did not run", self.run_tool(code=1))
        self.assertEqual(self.version(), "2.1.9")

    def test_failed_npm_that_changed_nothing_is_not_called_broken(self):
        self.offer({}, npm_fails=["2.1.10", "2.1.9"])
        out = self.run_tool(code=1)
        self.assertIn("disk full", out)
        self.assertIn("2.1.9 is in place and starts", out)

    def test_dearer_model_installed_by_hand_is_reported(self):
        self.run_tool()
        self.offer({"opus": ["claude-opus-6", 40]})
        subprocess.run(["npm", "install", "-g", "x@2.1.10"], env=self.env, check=True)
        self.assertIn("claude-opus-6 at $40", self.run_tool(code=1))
        self.run_tool(code=1)                                              # still open the next day
        self.run_tool("--approve", "2.1.10")
        self.assertEqual(self.run_tool("--notice"), "")

    def test_failing_calls_on_the_latest_version_are_reported(self):
        self.break_opus(None)
        self.registry("2.1.9", {"2.1.9": OLD})
        self.assertIn("a test call failed", self.run_tool(code=1))

    def test_pause_keeps_an_open_alert_and_approve_overrides_it(self):
        self.offer({"sonnet": ["claude-sonnet-6", 3]})
        self.run_tool(code=1)
        os.makedirs(self.path(".config/fhc-delegate"))
        with open(self.path(".config/fhc-delegate/model-check-hold"), "w") as f:
            f.write(f"{dt.date.today() + dt.timedelta(days=3)} benchmark\n")
        self.run_tool()
        self.assertIn("--approve 2.1.10", self.run_tool("--notice"))
        self.run_tool("--approve", "2.1.10")
        self.assertEqual(self.version(), "2.1.10")

    def test_small_price_rise_and_missing_cost(self):
        self.offer({"sonnet": ["claude-sonnet-6", 2.1]})
        self.assertIn("at $2.1", self.run_tool(code=1))
        self.offer({"sonnet": ["claude-sonnet-6", 0]})
        self.assertIn("price is unknown", self.run_tool(code=1))

    def test_never_finished_or_damaged_status_is_reported(self):
        self.assertEqual(self.run_tool("--notice"), "")                    # timer not turned on
        wants = self.path(".config/systemd/user/timers.target.wants")
        os.makedirs(wants)
        os.symlink("/nowhere", os.path.join(wants, "fhc-model-check.timer"))
        self.assertEqual(self.run_tool("--notice"), "")                    # turned on just now
        old = dt.datetime.now().timestamp() - 5 * 86400
        os.utime(os.path.join(wants, "fhc-model-check.timer"), (old, old), follow_symlinks=False)
        self.assertIn("never finished", self.run_tool("--notice"))
        os.makedirs(self.path(".local/state/fhc-models"))
        with open(self.path(".local/state/fhc-models/status.json"), "w") as f:
            f.write("{")
        self.assertIn("damaged", self.run_tool("--notice"))

    def test_dry_run_changes_nothing(self):
        self.offer({"opus": ["claude-opus-5-7", 4]})
        self.assertIn("would replace 2.1.9", self.run_tool("--dry-run"))
        self.assertEqual(self.global_installs(), [])
        self.assertEqual(os.listdir(self.path(".local/state/fhc-models")), ["lock"])

    def test_hold_pauses_until_its_date(self):
        self.offer({})
        os.makedirs(self.path(".config/fhc-delegate"))
        for days, want in ((1, "2.1.9"), (0, "2.1.10")):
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
