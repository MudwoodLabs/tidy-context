"""The proof lines check runs exactly this command, on every PR, and can fail.
A stray flag such as --docs-glob '**', a filter on the trigger, or continue-on-error would
pass or skip PRs without a word. To change the check on purpose, change this copy too.
"""
import pathlib
import re
import unittest

WORKFLOW = pathlib.Path(__file__).resolve().parent.parent / ".github" / "workflows" / "proof-lines.yml"
TRIGGER = """\
on:
  pull_request:
    types: [opened, synchronize, reopened, edited]
"""
STEP = """\
      - name: Check the proof lines
        env:
          PR_BODY: ${{ github.event.pull_request.body }}
          PR_AUTHOR: ${{ github.event.pull_request.user.login }}
          BASE_SHA: ${{ github.event.pull_request.base.sha }}
          HEAD_SHA: ${{ github.event.pull_request.head.sha }}
        run: |
          set -o pipefail
          python scripts/check_proof_lines.py --base "$BASE_SHA" --head "$HEAD_SHA" \\
            --app-label 'Running-app proof' --docs-glob README.md --docs-glob SECURITY.md \\
            --docs-glob 'LICENSE*' --docs-glob 'docs/**.md' \\
            | tee -a "$GITHUB_STEP_SUMMARY"
"""


class ProofLinesWorkflow(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_it_runs_on_every_pr(self):
        between = self.text[self.text.index("\non:\n") + 1:self.text.index("\npermissions:\n")]
        self.assertEqual(between, TRIGGER)

    def test_the_last_step_is_exact(self):
        self.assertEqual(self.text[self.text.index("      - name: Check the proof lines\n"):], STEP)

    def test_a_failure_fails_the_job(self):
        self.assertEqual(re.findall(r"^[ -]*(?:continue-on-error|if):.*", self.text, re.M), [])


if __name__ == "__main__":
    unittest.main()
