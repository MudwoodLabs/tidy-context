"""Tests for the family budget shared by fhc and its fhc-sub sub-sessions (hooks/budget.py), against the fake
`claude` (fake_claude.py) on PATH and fake session JSONL / sub-usage ledgers: no API calls."""
import json
import os
import sys
import unittest
from unittest import mock

from test_delegate import ROOT, Base

sys.path.insert(0, os.path.join(ROOT, "hooks"))
import budget  # noqa: E402
import meter  # noqa: E402
from fhc_args import ArgError, parse  # noqa: E402
from harness_proxy import format_meter, usage_cost  # noqa: E402

MODEL = "claude-haiku-5-5"
USAGE = {"input_tokens": 100000, "output_tokens": 20000, "cache_read_input_tokens": 0,
         "cache_creation_input_tokens": 0}
BASE_ARGV = ["--model", "haiku", "--output-format", "json", "--permission-mode", "acceptEdits",
             "--allowedTools", "Bash"]


class Ledger(Base):
    """A parent run with one priced session JSONL (PARENT_COST) and one recorded sub-session ($0.25)."""
    PARENT_COST = usage_cost(MODEL, USAGE)

    def setUp(self):
        super().setUp()
        self.assertIsNotNone(self.PARENT_COST)
        self.assertGreater(self.PARENT_COST, 0)
        proj = os.path.join(self.tmp, "claude-config", "projects", "-work")
        os.makedirs(proj)
        with open(os.path.join(self.run_dir, "session_id"), "w") as f:
            f.write("parent-sid")
        with open(os.path.join(proj, "parent-sid.jsonl"), "w") as f:
            for block in range(2):     # one response written as two lines: counted once
                f.write(json.dumps({"type": "assistant", "requestId": "req1", "timestamp": "2026-12-09T10:00:00Z",
                                    "message": {"id": "msg1", "model": MODEL, "usage": USAGE}}) + "\n")
        with open(os.path.join(self.run_dir, "sub-usage.jsonl"), "w") as f:
            f.write(json.dumps({"cost_usd": 0.25, "session_id": "old-sub"}) + "\n")
        self.spent = self.PARENT_COST + 0.25

    def sub_args(self):
        """The claude args the sub's fhc passes through (fhc's own flags before, its --session-id after)."""
        (c,) = self.calls()
        a = c["argv"]
        return a[a.index("--model"):a.index("--session-id")]


class FamilySpentTest(Ledger):
    def test_family_spent_counts_sessions_and_subs(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": os.path.join(self.tmp, "claude-config")}):
            s = budget.family_spent(self.run_dir)
            with open(os.path.join(self.run_dir, "sessions.tsv"), "w") as f:   # a handed-off earlier session
                f.write("2026-12-09T10:00\tparent-sid\t0\n2026-12-09T10:05\tmissing-sid\t0\n")
            s2 = budget.family_spent(self.run_dir)
        self.assertAlmostEqual(s["sessions"], self.PARENT_COST)
        self.assertAlmostEqual(s["subs"], 0.25)
        self.assertAlmostEqual(s["total"], self.spent)
        self.assertEqual(s["unpriced"], [])
        self.assertAlmostEqual(s2["total"], self.spent)                       # parent-sid not counted twice
        self.assertEqual(s2["unpriced"], ["session missing-sid: no JSONL found"])


class SubBudgetTest(Ledger):
    def test_refuses_when_spent(self):
        p = self.sub("--model", "haiku", "x", FHC_BUDGET_USD=f"{self.spent - 0.0001:.4f}")
        self.assertEqual(p.returncode, 2)
        for stream in (p.stdout, p.stderr):
            self.assertIn("family budget", stream)
            self.assertIn("is spent", stream)
            self.assertIn("no sub-session started", stream)
        self.assertEqual(self.calls(), [])                                    # nothing started
        self.assertEqual(len(self.rows()), 1)                                 # nothing recorded

    def test_refuses_when_exactly_spent(self):
        p = self.sub("--model", "haiku", "x", FHC_BUDGET_USD="0.25")         # subs alone use it up
        self.assertEqual(p.returncode, 2)
        self.assertEqual(self.calls(), [])

    def test_passes_down_what_is_left(self):
        p = self.sub("--model", "haiku", "x", FHC_BUDGET_USD="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        left = budget.floor_usd(1 - self.spent)
        self.assertEqual(self.sub_args(), BASE_ARGV + ["--max-budget-usd", budget.fmt_usd(left)])
        self.assertLessEqual(float(budget.fmt_usd(left)), 1 - self.spent)

    def test_own_smaller_budget_wins(self):
        p = self.sub("--model", "haiku", "--max-budget-usd", "0.05", "x", FHC_BUDGET_USD="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.sub_args(), BASE_ARGV + ["--max-budget-usd", "0.05"])

    def test_own_larger_budget_capped(self):
        p = self.sub("--model", "haiku", "--max-budget-usd=50", "x", FHC_BUDGET_USD="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.sub_args(), BASE_ARGV + ["--max-budget-usd", budget.fmt_usd(
            budget.floor_usd(1 - self.spent))])

    def test_unset_unchanged(self):
        p = self.sub("--model", "haiku", "x")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.sub_args(), BASE_ARGV)
        self.assertEqual(p.stdout, "answer to: x\n")
        self.assertNotIn("budget", p.stderr)

    def test_own_budget_without_family(self):
        p = self.sub("--model", "haiku", "--max-budget-usd", "0.3", "x")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.sub_args(), BASE_ARGV + ["--max-budget-usd", "0.3"])

    def test_bad_values_refused(self):
        for args, env in ((["--max-budget-usd", "lots"], {}), ([], {"FHC_BUDGET_USD": "-1"})):
            p = self.sub("--model", "haiku", *args, "x", **env)
            self.assertEqual(p.returncode, 2, args)
            self.assertIn("US dollars", p.stderr)
        self.assertEqual(self.calls(), [])


class LauncherBudgetTest(Base):
    def run_fhc(self, *args, **env):
        p = self.fhc_proc(*args, **env)
        self.assertEqual(p.returncode, 0, p.stderr)
        return self.calls()[-1]

    def fhc_proc(self, *args, **env):
        import subprocess
        from test_delegate import FHC
        return subprocess.run([FHC, *args], cwd=self.work, env=self.env(**env), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=120)

    def test_flag_exports_family_budget(self):
        c = self.run_fhc("-p", "task", "--max-budget-usd", "2")
        self.assertEqual(c["env"]["FHC_BUDGET_USD"], "2")
        self.assertEqual(c["env"]["FHC_BUDGET_DIR"], c["env"]["FHC_RUN_DIR"])
        a = c["argv"]
        self.assertEqual(a[a.index("task"):a.index("--session-id")], ["task", "--max-budget-usd", "2"])  # as given

    def test_env_and_flag_smaller_wins(self):
        self.assertEqual(self.run_fhc("-p", "t", FHC_BUDGET_USD="0.5")["env"]["FHC_BUDGET_USD"], "0.5")
        self.assertEqual(self.run_fhc("-p", "t", "--max-budget-usd=3", FHC_BUDGET_USD="0.5")["env"]
                         ["FHC_BUDGET_USD"], "0.5")
        self.assertEqual(self.run_fhc("-p", "t", "--max-budget-usd", "0.2", FHC_BUDGET_USD="0.5")["env"]
                         ["FHC_BUDGET_USD"], "0.2")

    def test_unset_exports_nothing(self):
        c = self.run_fhc("-p", "task")
        self.assertNotIn("FHC_BUDGET_USD", c["env"])
        self.assertNotIn("FHC_BUDGET_DIR", c["env"])
        self.assertNotIn("--max-budget-usd", c["argv"])

    def test_bad_budget_exits_2(self):
        p = self.fhc_proc("-p", "task", "--max-budget-usd", "abc")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(self.calls(), [])

    def test_parse(self):
        self.assertIsNone(parse(["-p", "x"], env={})["budget"])
        self.assertEqual(parse(["--max-budget-usd", "1.5", "-p"], env={})["budget"], 1.5)
        self.assertEqual(parse(["--max-budget-usd", "1", "--max-budget-usd", "4"], env={})["budget"], 4)
        self.assertEqual(parse(["--max-budget-usd", "4"], env={"FHC_BUDGET_USD": "0.7"})["budget"], 0.7)
        with self.assertRaises(ArgError):
            parse(["--max-budget-usd", "1e3"], env={})


class MeterBudgetTest(Ledger):
    def test_format(self):
        base = "[harness] turn 3 | context 10 tokens | total in 30 (cached 0) out 5 | $0.25 API-equivalent"
        self.assertEqual(format_meter(3, 10, 30, 0, 5, 0.25, 1.0), base + " | 1.0 min elapsed")
        self.assertEqual(format_meter(3, 10, 30, 0, 5, 0.25, 1.0, budget=None), base + " | 1.0 min elapsed")
        self.assertEqual(format_meter(3, 10, 30, 0, 5, 0.25, 1.0, (1, 0.04), budget=(2.0, 1.71)),
                         base + " | subs 1 $0.04, total $0.29 | 1.0 min elapsed | budget $2.00, $1.71 left")
        self.assertEqual(format_meter(3, 10, 30, 0, 5, 0.25, 1.0, budget=(1.0, -0.5)),
                         base + " | 1.0 min elapsed | budget $1.00, $0.00 left (over by $0.50)")

    def test_meter_hook_shows_left(self):
        path = os.path.join(self.tmp, "claude-config", "projects", "-work", "parent-sid.jsonl")
        env = {"CLAUDE_CONFIG_DIR": os.path.join(self.tmp, "claude-config"), "FHC_RUN_DIR": self.run_dir}
        clean = {k: v for k, v in os.environ.items() if not k.startswith("FHC_")}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True):
            meter.meter(path, now=0)   # the first line also says the ledger's sub-sessions ended (hooks/jobs.py)
            unset = meter.meter(path, now=0)
            with mock.patch.dict(os.environ, {"FHC_BUDGET_USD": "2", "FHC_BUDGET_DIR": self.run_dir}):
                line = meter.meter(path, now=0)
        self.assertNotIn("budget", unset)
        self.assertTrue(line.startswith(unset))
        self.assertEqual(line[len(unset):], f" | budget $2.00, ${2 - self.spent:.2f} left")


if __name__ == "__main__":
    unittest.main()
