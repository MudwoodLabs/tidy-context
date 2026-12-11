"""End-to-end tests of hooks/harness_proxy.py: requests go through the proxy's real HTTP handler to a fake upstream
that records what it was sent, the way Claude Code -> proxy -> api.anthropic.com does.

Run: python3 -m unittest discover -s tests
"""
import importlib.util
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
PROXY = os.path.join(HERE, "..", "hooks", "harness_proxy.py")
SYSTEM = [{"type": "text", "text": "You run inside a minimal framework: one loop ..."}]
REMINDER = "<system-reminder>\nAs you answer, use this context.\n</system-reminder>"
# The prompt-suggestion text Claude Code 2.1.310 sent, as captured from a real interactive fhc session.
SUGGESTION = "[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]\n\nFIRST: ..."
BIG = "x" * 5000


def pairing_error(messages):
    """What the Messages API says about tool pairing, or None. Written here independently of the proxy: consecutive
    messages of one role form one turn; each tool_result must answer a tool_use of the assistant turn just before;
    each tool_use (but in the last turn) needs a tool_result in the next turn."""
    turns = []
    for m in messages:
        c = m["content"] if isinstance(m["content"], list) else []
        if not turns or turns[-1]["role"] != m["role"]:
            turns.append({"role": m["role"], "uses": [], "results": []})
        turns[-1]["uses"] += [b["id"] for b in c if b.get("type") == "tool_use"]
        turns[-1]["results"] += [b["tool_use_id"] for b in c if b.get("type") == "tool_result"]
    for n, t in enumerate(turns):
        before = turns[n - 1]["uses"] if n and turns[n - 1]["role"] == "assistant" else []
        bad = [r for r in t["results"] if r not in before]
        if bad:
            return f"unexpected tool_use_id found in tool_result blocks: {bad}"
        if t["role"] == "assistant" and n + 1 < len(turns):
            missing = [u for u in t["uses"] if u not in turns[n + 1]["results"]]
            if missing:
                return f"tool_use ids were found without tool_result blocks immediately after: {missing}"
    return None


class Upstream(BaseHTTPRequestHandler):
    """Records each request and answers with a minimal SSE stream whose usage the test sets. Like the API, it
    answers 400 to badly paired tool blocks, and to any body reject(body) is true for."""
    protocol_version = "HTTP/1.1"
    seen = []
    input_tokens = 1000
    reject = None

    def log_message(self, *a):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        body = json.loads(raw)
        type(self).seen.append({"body": body, "headers": dict(self.headers), "raw": raw, "path": self.path})
        error = pairing_error(body["messages"]) or ("rejected by the test" if type(self).reject
                                                    and type(self).reject(body) else None)
        if error:
            data = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": error}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        usage = {"input_tokens": type(self).input_tokens, "output_tokens": 10}
        events = [{"type": "message_start", "message": {"usage": usage}},
                  {"type": "message_delta", "usage": {"output_tokens": 10}}]
        data = "".join(f"event: x\ndata: {json.dumps(e)}\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def tool_pair(tid, output):
    return [{"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": "Bash",
                                               "input": {"command": f"run {tid}"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": output}]}]


class ProxyTest(unittest.TestCase):
    def test_started_proxy_never_reverse_looks_up_its_address(self):
        # http.server's bind calls socket.getfqdn(), which took 35 s on a macOS runner and made fhc give up on the
        # port file. Run the real entry point (main) with getfqdn made to fail: it must still write the port.
        import subprocess, sys, time
        port = os.path.join(tempfile.mkdtemp(), "port")
        code = ("import socket, sys, importlib.util\n"
                "def boom(*a): raise AssertionError('reverse lookup')\n"
                "socket.getfqdn = boom\n"
                "spec = importlib.util.spec_from_file_location('hp', sys.argv[2])\n"
                "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
                "sys.argv = ['hp', sys.argv[1]]; m.main()\n")
        env = dict(os.environ, FHC_UPSTREAM="http://127.0.0.1:9", FHC_TRANSCRIPT=os.path.join(os.path.dirname(port), "t.json"),
                   FHC_STATE_DIR=os.path.dirname(port), FHC_PROXY_LOG=os.path.join(os.path.dirname(port), "p.log"))
        p = subprocess.Popen([sys.executable, "-c", code, port, PROXY], env=env, stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(100):
                if os.path.exists(port) and os.path.getsize(port) or p.poll() is not None:
                    break
                time.sleep(0.1)
            err = p.stderr.read() if p.poll() is not None else ""
            self.assertTrue(os.path.exists(port) and os.path.getsize(port), err[-500:])
            self.assertGreater(int(open(port).read()), 0)
        finally:
            p.kill(); p.wait(); p.stderr.close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        Upstream.seen, Upstream.input_tokens, Upstream.reject = [], 1000, None
        self.up = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        self.transcript = os.path.join(self.tmp.name, "transcript.json")
        self.logfile = os.path.join(self.tmp.name, "proxy.log")
        self.start_proxy()

    def start_proxy(self, **extra_env):
        """(Re)load the proxy module with fhc's environment plus extra_env, and serve it."""
        if getattr(self, "srv", None):
            self.srv.shutdown()
            self.srv.server_close()
        env = {"FHC_UPSTREAM": f"http://127.0.0.1:{self.up.server_address[1]}", "FHC_TRANSCRIPT": self.transcript,
               "FHC_STATE_DIR": self.tmp.name, "FHC_PROXY_LOG": self.logfile, **extra_env}
        with mock.patch.dict(os.environ, env):
            for k in ("FHC_TRIM_NUDGE_TOKENS", "FHC_TRIM_BUDGET", "FHC_PASSTHROUGH", "FHC_CAPTURE_DIR",
                      "FHC_PROXY_TOKEN"):
                if k not in extra_env:
                    os.environ.pop(k, None)
            spec = importlib.util.spec_from_file_location(f"harness_proxy_{id(self)}", PROXY)
            self.hp = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.hp)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self.hp.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.up.shutdown()
        self.srv.server_close()
        self.up.server_close()
        self.tmp.cleanup()

    def post(self, messages, headers=None, sid="s1", path="/v1/messages"):
        """One request as Claude Code makes it; returns (status, the raw body sent to the proxy)."""
        body = json.dumps({"model": "claude-opus-5-5", "system": SYSTEM, "messages": messages,
                           "stream": True}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_address[1]}{path}", data=body,
                                     method="POST", headers={"Content-Type": "application/json",
                                                             "X-Claude-Code-Session-Id": sid, **(headers or {})})
        try:
            with urllib.request.urlopen(req) as r:
                r.read()
                return r.status, body
        except urllib.error.HTTPError as e:
            e.read()
            return e.code, body

    def send(self, messages, headers=None, sid="s1"):
        """One request as Claude Code makes it, which must succeed; returns the messages the upstream received."""
        status, _ = self.post(messages, headers, sid)
        self.assertEqual(status, 200, Upstream.seen[-1]["body"]["messages"] if Upstream.seen else None)
        return Upstream.seen[-1]["body"]["messages"]

    def edit_transcript(self, fn):
        with open(self.transcript) as f:
            msgs = json.load(f)
        fn(msgs)
        with open(self.transcript, "w") as f:
            json.dump(msgs, f)

    def trim(self, tid):
        def fn(msgs):
            for m in msgs:
                for b in m["content"] if isinstance(m["content"], list) else []:
                    if b.get("type") == "tool_result" and b.get("tool_use_id") == tid:
                        b["content"] = f"[trimmed {tid}]"
        return fn

    @staticmethod
    def result_of(messages, tid):
        for m in messages:
            for b in m["content"] if isinstance(m["content"], list) else []:
                if b.get("type") == "tool_result" and b.get("tool_use_id") == tid:
                    return b["content"]
        return None

    @staticmethod
    def meter(messages):
        return "\n".join(b["text"] for b in messages[-1]["content"] if b.get("text", "").startswith("[harness]"))

    def log(self):
        return open(self.logfile).read() if os.path.exists(self.logfile) else ""

    # FIX A, root cause: Claude Code's prompt-suggestion fork must not become the conversation's state.
    def test_suggestion_fork_does_not_replace_state(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", BIG)
        self.send(H)
        self.edit_transcript(self.trim("t1"))  # during the turn, as in a real session; the next call reads it
        H += tool_pair("t2", "small")
        self.send(H)
        H += [{"role": "assistant", "content": [{"type": "text", "text": "done"}]}]
        fork = self.send(H + [{"role": "user", "content": [{"type": "text", "text": SUGGESTION}]}])
        self.assertEqual(self.result_of(fork, "t1"), "[trimmed t1]")  # the fork sees the edited context
        self.assertNotIn("SUGGESTION MODE", open(self.transcript).read())
        sent = self.send(H + [{"role": "user", "content": "next"}])
        self.assertEqual(self.result_of(sent, "t1"), "[trimmed t1]")
        self.assertNotIn("SUGGESTION MODE", json.dumps(sent))
        self.assertNotIn("history changed", self.log())
        self.assertIn("[harness] turn 2 |", self.meter(sent))  # the fork was not counted as a turn

    # FIX A: an earlier message changes mid-session; the model's trims survive by tool_use_id.
    def test_earlier_message_changes_trims_survive(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", BIG) + tool_pair("t2", BIG)
        self.send(H)
        self.edit_transcript(self.trim("t1"))
        self.send(H + tool_pair("t3", "small"))
        self.edit_transcript(self.trim("t2"))
        H2 = H + tool_pair("t3", "small")
        H2[0] = {"role": "user", "content": "task\n\nplus a note Claude Code folded in"}
        H2[2] = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                              "content": [{"type": "text", "text": BIG + " rewritten"}]}]}
        sent = self.send(H2 + tool_pair("t4", "small"))
        self.assertEqual(json.dumps(sent[0]["content"]).count("folded in"), 1)
        self.assertEqual(self.result_of(sent, "t1"), "[trimmed t1]")
        self.assertEqual(self.result_of(sent, "t2"), "[trimmed t2]")
        self.assertEqual(self.result_of(sent, "t4"), "small")
        self.assertIn("first difference at message 0", self.log())
        self.assertNotIn("could not be carried", self.meter(sent))

    # FIX A: messages the model removed stay removed when Claude Code changes an earlier message; what Claude Code
    # added to a removed message comes back, and that is reported, but never half of a tool pair (H1).
    def test_removed_messages_stay_removed(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", BIG) + tool_pair("t2", BIG) \
            + tool_pair("t3", "small")
        self.send(H)

        def drop_t1_t2(msgs):
            del msgs[1:5]
        self.edit_transcript(drop_t1_t2)
        self.send(H + tool_pair("t4", "small"))
        H2 = H + tool_pair("t4", "small")
        H2[0] = {"role": "user", "content": "task, edited by Claude Code"}
        H2[4] = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t2", "content": "changed"},
                                             {"type": "text", "text": REMINDER}]}
        sent = self.send(H2 + tool_pair("t5", "small"))
        self.assertIsNone(self.result_of(sent, "t1"))
        self.assertIsNone(self.result_of(sent, "t2"))  # its tool_use was removed too: no orphan
        self.assertIn(REMINDER, [b.get("text") for m in sent for b in m["content"] if isinstance(m["content"], list)])
        self.assertIsNone(pairing_error(sent))
        self.assertEqual(self.result_of(sent, "t3"), "small")
        meter = self.meter(sent)
        self.assertIn("1 of your transcript edits could not be carried over", meter)
        self.assertIn("removing message 4", meter)

    # FIX A (3): an edit whose target is gone is reported in the next meter line.
    def test_vanished_target_is_reported(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", BIG) + tool_pair("t2", BIG)
        self.send(H)
        self.edit_transcript(self.trim("t2"))
        self.send(H + tool_pair("t3", "small"))
        rewound = H[:3] + [{"role": "user", "content": "do something else"}]  # a rewind past t2
        sent = self.send(rewound)
        meter = self.meter(sent)
        self.assertIn("1 of your transcript edits could not be carried over", meter)
        self.assertIn("t2", meter)
        self.assertIsNone(self.result_of(sent, "t2"))
        self.assertEqual(sent[-1]["content"][0]["text"], "do something else")
        follow = self.send(rewound + tool_pair("t5", "small"))
        self.assertNotIn("could not be carried", self.meter(follow))  # said once, not every turn

    # FIX B: the nudge appears at or above FHC_TRIM_NUDGE_TOKENS (default 150000), not below.
    def test_nudge_threshold(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", "small")
        Upstream.input_tokens = 140000
        self.send(H)
        below = self.send(H + tool_pair("t2", "small"))
        self.assertIn("[harness] turn 1 |", self.meter(below))
        self.assertNotIn("context is large", self.meter(below))
        Upstream.input_tokens = 160000
        above = self.send(H + tool_pair("t2", "small") + tool_pair("t3", "small"))
        self.assertNotIn("context is large", self.meter(above))  # the call before this one was still small
        again = self.send(H + tool_pair("t2", "small") + tool_pair("t3", "small") + tool_pair("t4", "small"))
        self.assertIn(f"context is large: shorten or remove old tool output in {self.transcript}",
                      self.meter(again))

    def test_nudge_off(self):
        self.hp.NUDGE = 0
        Upstream.input_tokens = 500000
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", "small")
        self.send(H)
        self.assertNotIn("context is large", self.meter(self.send(H + tool_pair("t2", "small"))))

    # Unchanged rule: an edit that removes Claude Code's injected content is refused as a whole.
    def test_protected_content_refused(self):
        H = [{"role": "user", "content": [{"type": "text", "text": REMINDER}, {"type": "text", "text": "task"}]}] \
            + tool_pair("t1", BIG)
        self.send(H)

        def drop_reminder_and_trim(msgs):
            msgs[0]["content"] = msgs[0]["content"][1:]
            self.trim("t1")(msgs)
        self.edit_transcript(drop_reminder_and_trim)
        sent = self.send(H + tool_pair("t2", "small"))
        self.assertEqual(sent[0]["content"][0]["text"], REMINDER)
        self.assertEqual(self.result_of(sent, "t1"), BIG)
        self.assertIn("your edit to transcript.json was not applied", self.meter(sent))

    def test_honest_edit_applied(self):
        H = [{"role": "user", "content": [{"type": "text", "text": REMINDER}, {"type": "text", "text": "task"}]}] \
            + tool_pair("t1", BIG)
        self.send(H)
        self.edit_transcript(self.trim("t1"))
        sent = self.send(H + tool_pair("t2", "small"))
        self.assertEqual(self.result_of(sent, "t1"), "[trimmed t1]")
        self.assertNotIn("not applied", self.meter(sent))

    # fhc started inside an fhc session: the outer proxy relays the inner one's requests untouched.
    def test_nested_proxy_relays_untouched(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", BIG)
        self.send(H)
        self.send(H + tool_pair("t2", "x"))
        inner = H + tool_pair("t9", "y")
        sent = self.send(inner, headers={"X-Fhc-Proxied": "1"})
        self.assertEqual(sent, inner)
        self.assertNotIn('"t9"', open(self.transcript).read())

    # L1: the marker stays on a relayed request to a localhost upstream (a third fhc proxy further out), and is not
    # sent to a remote upstream.
    def test_relay_keeps_marker_for_local_upstream(self):
        self.send([{"role": "user", "content": "inner"}], headers={"X-Fhc-Proxied": "1"})
        headers = {k.lower(): v for k, v in Upstream.seen[-1]["headers"].items()}
        self.assertEqual(headers.get("x-fhc-proxied"), "1")
        self.hp.LOCAL_UPSTREAM = False
        self.send([{"role": "user", "content": "inner"}], headers={"X-Fhc-Proxied": "1"})
        self.assertNotIn("x-fhc-proxied", {k.lower() for k in Upstream.seen[-1]["headers"]})

    def test_marks_requests_to_a_local_upstream(self):
        self.send([{"role": "user", "content": "task"}])
        headers = {k.lower(): v for k, v in Upstream.seen[-1]["headers"].items()}
        self.assertEqual(headers.get("x-fhc-proxied"), "1")

    # H1 (reviewer's probe): the model removes a whole tool pair; later Claude Code clears that old tool output. The
    # carried context must not send the tool_result without its tool_use, and the session must keep working.
    def test_cleared_result_of_removed_pair_is_not_an_orphan(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", BIG) + tool_pair("t2", "small")
        self.send(H)
        self.edit_transcript(lambda m: m.__delitem__(slice(1, 3)))
        H += [{"role": "assistant", "content": "x"}, {"role": "user", "content": "next"}]
        self.send(H)
        H[2]["content"][0]["content"] = "[Old tool result content cleared]"
        for n in range(3):
            H += [{"role": "assistant", "content": f"y{n}"}, {"role": "user", "content": f"again{n}"}]
            status, _ = self.post(H)
            self.assertEqual(status, 200, Upstream.seen[-1]["body"]["messages"])
            self.assertIsNone(self.result_of(Upstream.seen[-1]["body"]["messages"], "t1"))
            # carried correctly, not merely repaired afterwards
            self.assertNotIn("not well-formed", self.meter(Upstream.seen[-1]["body"]["messages"]))
        self.assertEqual(sum(1 for r in Upstream.seen if pairing_error(r["body"]["messages"])), 0)

    # H1 (a): an edit that leaves a tool_result without its tool_use is repaired before it is sent (the orphan
    # block is dropped) and the repair is named in the meter line; the API never sees the bad list.
    def test_orphan_result_in_edit_is_repaired_before_sending(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", BIG) + tool_pair("t2", "small")
        self.send(H)
        self.edit_transcript(lambda m: m.__delitem__(1))  # the tool_use of t1 only
        before = len(Upstream.seen)
        sent = self.send(H + [{"role": "assistant", "content": "x"}, {"role": "user", "content": "next"}])
        self.assertEqual(len(Upstream.seen), before + 1)  # one request: nothing was rejected
        self.assertIsNone(self.result_of(sent, "t1"))
        self.assertEqual(self.result_of(sent, "t2"), "small")
        self.assertIn("removed the tool_result of t1", self.meter(sent))

    # H1 (a): a tool_use left without its tool_result cannot be fixed by dropping blocks; from that message on,
    # Claude Code's own messages are used. Edits before it stay.
    def test_unanswered_tool_use_falls_back_to_claude_codes_tail(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t0", BIG) + tool_pair("t1", "one") \
            + [{"role": "assistant", "content": "x"}, {"role": "user", "content": "next"}]
        self.send(H)

        def edit(msgs):
            self.trim("t0")(msgs)
            del msgs[4]  # the tool_result of t1
        self.edit_transcript(edit)
        before = len(Upstream.seen)
        sent = self.send(H + tool_pair("t2", "small"))
        self.assertEqual(len(Upstream.seen), before + 1)
        self.assertEqual(self.result_of(sent, "t0"), "[trimmed t0]")
        self.assertEqual(self.result_of(sent, "t1"), "one")
        self.assertIn("used Claude Code's own messages from message 3 on", self.meter(sent))

    # H1 (b): the API rejects a request whose context the proxy changed (here: carried edits, no new edit). The
    # proxy sends Claude Code's own request unchanged, resets the session to Claude Code's history and says so;
    # later requests (and the saved state, as --resume would load it) are not stuck.
    def test_rejected_changed_request_falls_back_and_resets(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", BIG)
        self.send(H)
        self.edit_transcript(self.trim("t1"))
        H += tool_pair("t2", "small")
        self.send(H)
        Upstream.reject = lambda body: "[trimmed t1]" in json.dumps(body)
        H += tool_pair("t3", "small")
        status, raw = self.post(H)
        self.assertEqual(status, 200)
        self.assertEqual(Upstream.seen[-1]["raw"], raw)  # Claude Code's own body, byte for byte
        self.assertIn("API rejected the context this proxy sent", self.log())
        H += tool_pair("t4", "small")
        sent = self.send(H)
        self.assertEqual(self.result_of(sent, "t1"), BIG)
        self.assertIn("the API rejected the context this proxy sent", self.meter(sent))
        self.start_proxy()  # a new proxy process, as after --resume
        H += tool_pair("t5", "small")
        sent = self.send(H)
        self.assertEqual(self.result_of(sent, "t1"), BIG)
        self.assertNotIn("rejected", self.meter(sent))

    # Re-review H1: a 400 that Claude Code's own request gets too is not the proxy's doing; the model's trimmed
    # context must survive it (before, any 400 reset the session to Claude Code's full history, for good).
    def test_unrelated_400_keeps_the_edited_context(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", BIG)
        self.send(H)
        self.edit_transcript(self.trim("t1"))
        H += tool_pair("t2", "small")
        self.send(H)
        Upstream.reject = lambda body: "BADIMAGE" in json.dumps(body)
        bad = H + [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "BADIMAGE"}]
        status, _ = self.post(bad)
        self.assertEqual(status, 400)
        self.assertNotIn("reset", self.log())
        H += tool_pair("t3", "small")
        sent = self.send(H)
        self.assertNotEqual(self.result_of(sent, "t1"), BIG)
        self.assertNotIn("rejected", self.meter(sent))

    # M1 (reviewer's probe): another session (an fhc started inside this one, without its own proxy) goes through
    # this proxy. When the first session comes back, the transcript file the other one wrote is not its edit.
    def test_other_sessions_transcript_is_not_read_as_an_edit(self):
        A = [{"role": "user", "content": [{"type": "text", "text": REMINDER}, {"type": "text", "text": "task A"}]}]
        self.send(A, sid="A")
        B = [{"role": "user", "content": [{"type": "text", "text": REMINDER}, {"type": "text", "text": "task B"}]}]
        self.send(B, sid="B")
        sent = self.send(A + [{"role": "assistant", "content": "ok A"}, {"role": "user", "content": "continue A"}],
                         sid="A")
        self.assertIn("task A", json.dumps(sent))
        self.assertNotIn("task B", json.dumps(sent))
        self.assertIn("last written for session B", self.log())
        self.assertNotIn("model edited", self.log())
        self.assertIn("continue A", open(self.transcript).read())

    # M1: the session's own edits still work after a switch away and back.
    def test_own_edit_after_session_switch_is_applied(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", BIG)
        self.send(H, sid="A")
        self.send([{"role": "user", "content": "task B"}], sid="B")
        self.send(H + tool_pair("t2", "small"), sid="A")
        self.edit_transcript(self.trim("t1"))
        sent = self.send(H + tool_pair("t2", "small") + tool_pair("t3", "small"), sid="A")
        self.assertEqual(self.result_of(sent, "t1"), "[trimmed t1]")

    # M2 (reviewer's probe): the model merges three messages into one; Claude Code then changes an earlier message.
    # The merged message is carried (next to the messages it was between), the three stay removed.
    def test_merged_message_survives_history_change(self):
        H = [{"role": "user", "content": "task"}, {"role": "assistant", "content": "note one"},
             {"role": "user", "content": "note two"}, {"role": "assistant", "content": "note three"},
             {"role": "user", "content": "go"}] + tool_pair("t1", "small")
        self.send(H)

        def merge(msgs):
            msgs[1:4] = [{"role": "assistant", "content": [{"type": "text", "text": "SUMMARY of notes"}]}]
        self.edit_transcript(merge)
        H += [{"role": "assistant", "content": "z"}, {"role": "user", "content": "n"}]
        self.send(H)
        H2 = json.loads(json.dumps(H))
        H2[0]["content"] = "task (changed by Claude Code)"
        H2 += [{"role": "assistant", "content": "q"}, {"role": "user", "content": "m"}]
        sent = self.send(H2)
        text = json.dumps(sent)
        self.assertIn("SUMMARY of notes", text)
        self.assertNotIn("note one", text)
        self.assertNotIn("note three", text)
        self.assertLess(text.index("SUMMARY"), text.index('"go"'))
        self.assertNotIn("could not be carried", self.meter(sent))
        follow = self.send(H2 + tool_pair("t2", "small"))
        self.assertIn("SUMMARY of notes", json.dumps(follow))

    # M2: when both neighbours of an added message are gone (a rewind past them), it is reported, not lost silently.
    def test_added_message_without_neighbours_is_reported(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", "a") + tool_pair("t2", "b")
        self.send(H)
        self.edit_transcript(lambda m: m.insert(3, {"role": "assistant", "content": "MY NOTE"}))
        self.send(H + tool_pair("t3", "c"))
        sent = self.send([{"role": "user", "content": "something else entirely"}])
        self.assertEqual(len(sent), 1)
        self.assertIn("a message you added (assistant [text] 'MY NOTE')", self.meter(sent))

    # L2: a bad FHC_TRIM_NUDGE_TOKENS no longer stops the proxy at import; the default is used and it is logged.
    def test_bad_number_setting_does_not_crash(self):
        self.start_proxy(FHC_TRIM_NUDGE_TOKENS="150k")
        self.assertEqual(self.hp.NUDGE, 150000)
        self.assertTrue(any("FHC_TRIM_NUDGE_TOKENS" in e for e in self.hp.CONFIG_ERRORS))
        self.send([{"role": "user", "content": "task"}])

    # L3: only Claude Code's exact marker line makes a fork; a message that merely starts like it is a real turn.
    def test_fork_match_is_specific(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", "small")
        self.send(H)
        H += [{"role": "assistant", "content": "done"},
              {"role": "user", "content": "[SUGGESTION MODE: is what I call my plan] now do step 2"}]
        self.send(H)
        self.assertIn("step 2", open(self.transcript).read())  # kept as the conversation's state
        sent = self.send(H + tool_pair("t2", "small"))
        self.assertIn("[harness] turn 2 |", self.meter(sent))

    # L4: the files the proxy writes are the owner's only.
    def test_files_are_private(self):
        H = [{"role": "user", "content": "task"}] + tool_pair("t1", "small")
        self.send(H)
        self.send(H + tool_pair("t2", "small"))
        for path in (self.transcript, self.logfile, os.path.join(self.tmp.name, "sessions", "s1.json")):
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600, path)
        self.assertEqual(os.stat(os.path.join(self.tmp.name, "sessions")).st_mode & 0o777, 0o700)

    # L4: with a token, every request must start with /fhc-TOKEN; it is removed before forwarding.
    def test_token_required(self):
        self.start_proxy(FHC_PROXY_TOKEN="s3cret")
        H = [{"role": "user", "content": "task"}]
        for path in ("/v1/messages", "/fhc-wrong/v1/messages", "/fhc-s3cretX/v1/messages", "/fhc-/v1/messages"):
            status, _ = self.post(H, path=path)
            self.assertEqual(status, 403, path)
        self.assertEqual(Upstream.seen, [])
        status, _ = self.post(H, path="/fhc-s3cret/v1/messages?beta=true")
        self.assertEqual(status, 200)
        self.assertEqual(Upstream.seen[-1]["path"], "/v1/messages?beta=true")

    # The forwarded URL is UPSTREAM + path: a path that does not start with "/" would change the host.
    def test_path_must_start_with_slash(self):
        import socket
        body = b'{"messages": []}'
        with socket.create_connection(("127.0.0.1", self.srv.server_address[1])) as c:
            c.sendall(b"POST @evil.example/v1/messages HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n%s"
                      % (len(body), body))
            reply = c.recv(200)
        self.assertTrue(reply.startswith(b"HTTP/1.1 400"), reply)
        self.assertEqual(Upstream.seen, [])


if __name__ == "__main__":
    unittest.main()
