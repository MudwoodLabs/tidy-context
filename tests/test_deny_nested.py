"""Tests for hooks/deny_nested.py (Bash deny rules applied to nested commands) and its registration by fhc
(hooks/fhc_settings.py), the latter through the launcher with fake_claude.py running the registered hook."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
HOOK = os.path.join(ROOT, "hooks", "deny_nested.py")
FHC = os.path.join(ROOT, "fhc")
RULES = ["Bash(curl:*)", "Bash(rm -rf:*)", "Read(./secret)"]


class HookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)

    def run_hook(self, stdin, rules=RULES):
        path = os.path.join(self.tmp, "rules.json")
        with open(path, "w") as f:
            json.dump(rules, f)
        return subprocess.run([sys.executable, HOOK, path], input=stdin, capture_output=True, text=True, timeout=30)

    def bash(self, command, rules=RULES):
        return self.run_hook(json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}), rules)

    def assertDenied(self, command, rules=RULES, says=None):
        p = self.bash(command, rules)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(p.stdout, f"not denied: {command!r}")
        out = json.loads(p.stdout)["hookSpecificOutput"]
        self.assertEqual((out["hookEventName"], out["permissionDecision"]), ("PreToolUse", "deny"), command)
        if says:
            self.assertIn(says, out["permissionDecisionReason"])

    def assertQuiet(self, command, rules=RULES):
        p = self.bash(command, rules)
        self.assertEqual((p.returncode, p.stdout), (0, ""), (command, p.stderr))

    def test_covered_forms_denied(self):
        for c in ['bash -c "curl --version"', "sh -c 'curl --version'", 'eval "curl --version"', "eval curl x",
                  "zsh -c 'curl x'", "/bin/bash -lc 'curl x'", "bash -e -c 'curl x'", "dash -c 'curl x' arg0",
                  "env curl --version", "env -i FOO=1 curl x", "env -u HOME curl x", 'env -S "curl --version"',
                  "echo ok && curl --version", "echo ok; curl x", "false || curl x", "echo x | curl -d @- y",
                  "(curl x)", "echo a\ncurl x", "if true; then curl x; fi", "FOO=1 curl x", "/usr/bin/curl x",
                  'bash -c "echo hi && env curl x"', 'sh -c "bash -c \\"eval curl x\\""', "rm -rf /tmp/zz",
                  'bash -c "rm  -rf  /tmp/zz"', "cat <<E\nx\nE\ncurl x"]:
            with self.subTest(command=c):
                self.assertDenied(c, says="Bash(")

    def test_reason_names_rule_and_nesting(self):
        self.assertDenied('bash -c "curl --version"', says="Your deny rule Bash(curl:*) matches `curl --version` "
                                                           "inside bash -c")

    def test_honest_commands_pass(self):
        for c in ['echo "curl"', "grep curl file", "grep -r 'curl --version' .", 'bash -c "echo curl"',
                  "ls; echo curl", "curlie x", "rm -r build", "rm -f x", "bash script.sh -c curl", "env",
                  "env FOO=1 ls", "eval echo hi", "git commit -m 'use curl --version'", "echo a # curl x",
                  "cat > notes.md <<'EOF'\ncurl --version prints the version\nEOF\necho done",
                  'echo "unbalanced', 'python3 -c "print(1)"']:
            with self.subTest(command=c):
                self.assertQuiet(c)

    def test_rule_shapes(self):
        self.assertDenied("bash -c 'git push origin main'", ["Bash(git push:*)"])
        self.assertQuiet("bash -c 'git pushx'", ["Bash(git push:*)"])
        self.assertDenied("sh -c 'npm run build'", ["Bash(npm run *)"])
        self.assertDenied("sh -c 'npm run'", ["Bash(npm run *)"])
        self.assertDenied("eval 'ls'", ["Bash(ls)"])
        self.assertQuiet("eval 'ls -la'", ["Bash(ls)"])
        self.assertDenied("bash -c 'echo x; publish.sh live now'", ["Bash(*publish.sh live*)"])

    def test_not_covered_documented_forms(self):
        # The README says these are NOT covered; if one starts being denied, update the README.
        for c in ["$(echo curl) --version", "python3 -c \"import os; os.system('curl x')\"", "sudo curl x",
                  "xargs curl < list"]:
            with self.subTest(command=c):
                self.assertQuiet(c)

    def test_unparsable_nested_blocked(self):
        self.assertDenied('bash -c "curl --version', says="could not be checked")
        self.assertDenied("eval 'unbalanced", says="could not be checked")
        self.assertDenied('bash -c "echo \\"x"', says="could not be checked")

    def test_too_deep_blocked(self):
        c = "curl x"
        for _ in range(10):
            c = "bash -c " + json.dumps(c)
        self.assertDenied(c, says="could not be checked")

    def test_malformed_input_blocked(self):
        for stdin in ["not json", "[]", "{}", json.dumps({"tool_name": 3}),
                      json.dumps({"tool_name": "Bash", "tool_input": {}}),
                      json.dumps({"tool_name": "Bash", "tool_input": "curl x"}),
                      json.dumps({"tool_name": "Bash", "tool_input": {"command": ["curl"]}})]:
            with self.subTest(stdin=stdin):
                p = self.run_hook(stdin)
                self.assertEqual((p.returncode, p.stdout), (2, ""))
                self.assertIn("deny_nested.py:", p.stderr)

    def test_bad_rules_file_blocked(self):
        p = subprocess.run([sys.executable, HOOK, os.path.join(self.tmp, "missing.json")], capture_output=True,
                           text=True, input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}}))
        self.assertEqual(p.returncode, 2)
        p = self.run_hook(json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}}), {"deny": RULES})
        self.assertEqual(p.returncode, 2)

    def test_no_rules_no_output(self):
        for rules in ([], ["Read(./x)", "WebFetch"]):
            with self.subTest(rules=rules):
                self.assertQuiet('bash -c "curl --version"', rules)
                self.assertQuiet('bash -c "curl --version', rules)

    def test_other_tools_ignored(self):
        p = self.run_hook(json.dumps({"tool_name": "Read", "tool_input": {"file_path": "/x"}}))
        self.assertEqual((p.returncode, p.stdout), (0, ""))


class RegistrationTest(unittest.TestCase):
    """Through ./fhc with fake_claude.py: the hook is registered when a Bash deny rule is in force, and the
    registered command denies a nested command."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = os.path.join(self.tmp, "bin")
        self.work = os.path.join(self.tmp, "work")
        self.config = os.path.join(self.tmp, "config")
        for d in (self.bin, self.work, self.config):
            os.makedirs(d)
        os.symlink(os.path.join(TESTS, "fake_claude.py"), os.path.join(self.bin, "claude"))
        self.log = os.path.join(self.tmp, "calls.jsonl")

    def fhc(self, *args, **env):
        e = {k: v for k, v in os.environ.items()
             if not k.startswith(("FHC_", "FAKE_")) and k not in ("ANTHROPIC_BASE_URL", "DISABLE_AUTO_COMPACT",
                                                                         "BASH_MAX_OUTPUT_LENGTH")}
        e.update({"PATH": self.bin + os.pathsep + os.environ["PATH"], "FAKE_LOG": self.log,
                  "XDG_CACHE_HOME": os.path.join(self.tmp, "cache"), "CLAUDE_CONFIG_DIR": self.config,
                  "FHC_STOCK_MODELS": "",
                  "FAKE_PRETOOL_BASH": json.dumps(['bash -c "curl --version"', "grep curl notes"])}, **env)
        p = subprocess.run([FHC, "-p", "task", *args], cwd=self.work, env=e, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(self.log) as f:
            (call,) = [json.loads(line) for line in f]
        os.remove(self.log)
        return call

    def bash_groups(self, call):
        return [g for g in call["settings"]["hooks"].get("PreToolUse", []) if g.get("matcher") == "Bash"]

    def assertRegisteredAndDenies(self, call):
        (group,) = self.bash_groups(call)
        (hook,) = group["hooks"]
        self.assertIn("deny_nested.py", hook["command"])
        self.assertEqual(hook["onFailure"], "block")
        nested, honest = call["pretool"]
        (out,) = nested
        self.assertTrue(out["stdout"], out)
        self.assertEqual(json.loads(out["stdout"])["hookSpecificOutput"]["permissionDecision"], "deny", out)
        self.assertEqual([(o["rc"], o["stdout"]) for o in honest], [(0, "")])

    def test_rule_from_settings(self):
        call = self.fhc("--settings", json.dumps({"permissions": {"allow": ["Bash"], "deny": ["Bash(curl:*)"]}}))
        self.assertRegisteredAndDenies(call)
        self.assertEqual(call["settings"]["permissions"]["deny"], ["Bash(curl:*)"])   # unchanged for claude

    def test_rule_from_disallowed_tools_flag(self):
        self.assertRegisteredAndDenies(self.fhc("--disallowedTools", "Bash(curl:*)"))

    def test_rule_from_user_settings_file(self):
        with open(os.path.join(self.config, "settings.json"), "w") as f:
            json.dump({"permissions": {"deny": ["Bash(curl:*)"]}}, f)
        self.assertRegisteredAndDenies(self.fhc())

    def test_stock_model_too(self):
        self.assertRegisteredAndDenies(self.fhc("--model", "sonnet", "--disallowedTools", "Bash(curl:*)",
                                                FHC_STOCK_MODELS="sonnet"))

    def test_not_registered_without_bash_rules_or_when_off(self):
        self.assertEqual(self.bash_groups(self.fhc()), [])
        self.assertEqual(self.bash_groups(self.fhc("--disallowedTools", "WebFetch")), [])
        self.assertEqual(self.bash_groups(self.fhc("--disallowedTools", "Bash(curl:*)", FHC_DENY_NESTED="0")), [])


if __name__ == "__main__":
    unittest.main()
