"""Tests for hooks/meter.py, the PostToolUse [harness] meter."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
HOOKS = os.path.join(os.path.dirname(HERE), "hooks")
sys.path.insert(0, HOOKS)
import meter  # noqa: E402
from harness_proxy import usage_cost  # noqa: E402

MODEL = "claude-opus-5-5"


def assistant(mid, req, usage, ts="2026-12-09T10:00:00.000Z", model=MODEL, sidechain=False, text="x"):
    return {"type": "assistant", "isSidechain": sidechain, "requestId": req, "timestamp": ts,
            "message": {"id": mid, "model": model, "role": "assistant", "usage": usage,
                        "content": [{"type": "text", "text": text}]}}


U1 = {"input_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 1000, "output_tokens": 5,
      "cache_creation": {"ephemeral_1h_input_tokens": 1000, "ephemeral_5m_input_tokens": 0}}
U1_FINAL = dict(U1, output_tokens=50)   # a later line of the same response
U2 = {"input_tokens": 3, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 200, "output_tokens": 40}


class MeterTest(unittest.TestCase):
    def setUp(self):
        # A deadline of the session running these tests (FHC_DEADLINE) would add "| N min left" to every line.
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("FHC_DEADLINE", None)

    def write(self, rows):
        fd, path = tempfile.mkstemp(suffix=".jsonl")
        with os.fdopen(fd, "w") as f:
            for r in rows:
                f.write((r if isinstance(r, str) else json.dumps(r)) + "\n")
        self.addCleanup(os.remove, path)
        return path

    def session(self):
        return self.write([
            {"type": "user", "timestamp": "2026-12-09T10:00:00.000Z", "message": {"role": "user", "content": "hi"}},
            assistant("msg_1", "req_1", U1, text="thinking"),
            assistant("msg_1", "req_1", U1_FINAL, text="tool call"),          # same response, second block
            "not json at all",
            assistant("msg_side", "req_s", U2, sidechain=True),                # subagent: not counted
            assistant("msg_syn", "req_x", U2, model="<synthetic>"),            # no API call: not counted
            assistant("msg_2", "req_2", U2, ts="2026-12-09T10:03:00.000Z"),
        ])

    def test_distinct_responses_and_format(self):
        path = self.session()
        t0 = meter.parse_ts("2026-12-09T10:00:00.000Z")
        line = meter.meter(path, now=t0 + 6 * 60)
        cost = usage_cost(MODEL, U1_FINAL) + usage_cost(MODEL, U2)
        self.assertEqual(line, "[harness] turn 2 | context 1,243 tokens | total in 2,213 (cached 1,000) out 90"
                               f" | ${cost:.2f} API-equivalent | 6.0 min elapsed")

    def test_unknown_model_has_no_cost(self):
        path = self.write([assistant("m", "r", U2, model="some-other-model")])
        line = meter.meter(path)
        self.assertNotIn("$", line)
        self.assertTrue(line.startswith("[harness] turn 1 | context 1,243 tokens"))

    def run_hook(self, stdin):
        return subprocess.run([sys.executable, os.path.join(HOOKS, "meter.py")], input=stdin,
                              capture_output=True, text=True, timeout=30)

    def test_hook_output(self):
        p = self.run_hook(json.dumps({"transcript_path": self.session(), "hook_event_name": "PostToolUse"}))
        self.assertEqual(p.returncode, 0)
        out = json.loads(p.stdout)
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertTrue(out["hookSpecificOutput"]["additionalContext"].startswith("[harness] turn 2 |"))

    def test_errors_print_nothing(self):
        for stdin in ["", "not json", json.dumps({"transcript_path": "/nonexistent/x.jsonl"}), json.dumps({})]:
            p = self.run_hook(stdin)
            self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""), stdin)

    def test_waits_for_the_calling_response(self):
        import threading
        import time
        path = self.write([assistant("msg_1", "req_1", U1)])
        row = assistant("msg_2", "req_2", U2)
        row["message"]["content"] = [{"type": "tool_use", "id": "toolu_late", "name": "Bash", "input": {}}]

        def late_write():
            time.sleep(0.3)
            with open(path, "a") as f:
                f.write(json.dumps(row) + "\n")
        threading.Thread(target=late_write).start()
        p = self.run_hook(json.dumps({"transcript_path": path, "tool_use_id": "toolu_late"}))
        self.assertIn("[harness] turn 2 |", p.stdout)

    def test_gives_up_waiting(self):
        import time
        t = time.time()
        meter.wait_for(self.write([assistant("m", "r", U2)]), "toolu_never", timeout=0.2)
        self.assertLess(time.time() - t, 1.0)

    def test_empty_session_prints_nothing(self):
        p = self.run_hook(json.dumps({"transcript_path": self.write([{"type": "user"}])}))
        self.assertEqual((p.returncode, p.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
