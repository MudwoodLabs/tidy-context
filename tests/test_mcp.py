"""tools/fhc-mcp (`fhc mcp list|call`) against tests/fake_mcp_server.py (stdio) and an in-test streamable HTTP
server: handshake, list, call, isError, images, timeout kills the process group, deny/ask rules, config discovery
from each source, secrets never printed, the prompt sentence and fhc's dispatch."""
import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
TOOL = os.path.join(ROOT, "tools", "fhc-mcp")
SERVER = os.path.join(TESTS, "fake_mcp_server.py")
FHC = os.path.join(ROOT, "fhc")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:   # a zombie is dead for our purposes
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, "home")
        self.work = os.path.join(self.tmp, "work")
        os.makedirs(os.path.join(self.home, ".claude"))
        os.makedirs(self.work)
        self.log = os.path.join(self.tmp, "server.jsonl")
        self.pids = os.path.join(self.tmp, "pids")

    def spec(self, **extra):
        return dict({"command": sys.executable, "args": [SERVER]}, **extra)

    def write(self, path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(data, f)

    def user_servers(self, servers, **more):
        self.write(os.path.join(self.home, ".claude.json"), dict({"mcpServers": servers}, **more))

    def deny(self, *rules, kind="deny", path=None):
        self.write(path or os.path.join(self.home, ".claude", "settings.json"), {"permissions": {kind: list(rules)}})

    def run_tool(self, *args, timeout=30, **env):
        e = {k: v for k, v in os.environ.items() if not k.startswith(("FHC_", "FAKE_", "CLAUDE_CONFIG_DIR"))}
        e.update({"HOME": self.home, "FAKE_MCP_LOG": self.log, "FAKE_MCP_PIDS": self.pids,
                  "FHC_RUN_DIR": self.tmp}, **env)
        return subprocess.run([sys.executable, TOOL, *args], cwd=self.work, env=e, capture_output=True, text=True,
                              timeout=timeout)

    def server_log(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return [json.loads(line) for line in f]


class StdioTest(Base):
    def setUp(self):
        super().setUp()
        self.user_servers({"fake": self.spec()})

    def test_list_servers_starts_nothing(self):
        p = self.run_tool("list")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("fake  [stdio; user (~/.claude.json)]", p.stdout)
        self.assertEqual(self.server_log(), [])

    def test_list_tools_handshake_order(self):
        p = self.run_tool("list", "fake")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("fake: 4 tools", p.stdout)
        self.assertIn("- echo(text: string, env?: string)", p.stdout)
        methods = [m.get("method") for m in self.server_log()]
        self.assertEqual(methods, ["initialize", "notifications/initialized", "tools/list"])
        self.assertEqual(self.server_log()[0]["params"]["protocolVersion"], "2025-06-18")

    def test_call_echo(self):
        p = self.run_tool("call", "fake", "echo", '{"text": "hello there"}')
        self.assertEqual((p.returncode, p.stdout), (0, "hello there\n"), p.stderr)

    def test_call_is_error_exit_1(self):
        p = self.run_tool("call", "fake", "fail")
        self.assertEqual(p.returncode, 1)
        self.assertIn("it broke", p.stdout)
        self.assertIn("isError", p.stderr)

    def test_jsonrpc_error_exit_3(self):
        p = self.run_tool("call", "fake", "nosuch")
        self.assertEqual(p.returncode, 3)
        self.assertIn("unknown tool nosuch", p.stderr)

    def test_image_saved(self):
        p = self.run_tool("call", "fake", "image")
        self.assertEqual(p.returncode, 0, p.stderr)
        lines = p.stdout.splitlines()
        self.assertEqual(lines[0], "here:")
        self.assertTrue(lines[1].startswith("[image saved: "), lines)
        path = lines[1][len("[image saved: "):].split(" (")[0]
        self.assertTrue(path.startswith(os.path.join(self.tmp, "mcp")), path)
        with open(path, "rb") as f:
            self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")

    def test_timeout_kills_process_group(self):
        t0 = time.monotonic()
        p = self.run_tool("call", "fake", "hang", "--timeout", "2")
        took = time.monotonic() - t0
        self.assertEqual(p.returncode, 3)
        self.assertIn("timed out", p.stderr)
        self.assertLess(took, 15)
        with open(self.pids) as f:
            server, child = map(int, f.read().split())
        deadline = time.monotonic() + 5
        while (alive(server) or alive(child)) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(alive(server), "server still running")
        self.assertFalse(alive(child), "server's child still running")

    def test_server_ping_answered(self):
        p = self.run_tool("call", "fake", "echo", '{"text": "x"}', FAKE_MCP_PING="1")
        self.assertEqual(p.returncode, 0, p.stderr)
        answers = [m for m in self.server_log() if m.get("id") == "srv-1"]
        self.assertEqual(answers, [{"jsonrpc": "2.0", "id": "srv-1", "result": {}}])

    def test_output_cap(self):
        p = self.run_tool("call", "fake", "echo", json.dumps({"text": "a" * 500}), "--max-chars", "100")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("output cut at 100 of 500 chars", p.stdout)
        self.assertLess(len(p.stdout), 300)
        path = p.stdout.rsplit("all of it: ", 1)[1].rstrip("]\n")
        with open(path) as f:
            self.assertEqual(f.read(), "a" * 500)

    def test_bad_args(self):
        self.assertEqual(self.run_tool("call", "fake", "echo", "{not json").returncode, 2)
        self.assertEqual(self.run_tool("call", "nosuch", "echo").returncode, 2)
        self.assertEqual(self.run_tool("frobnicate").returncode, 2)
        self.assertEqual(self.server_log(), [])

    def test_server_exits_early(self):
        self.user_servers({"fake": self.spec(command="/nonexistent/server")})
        p = self.run_tool("list", "fake")
        self.assertEqual(p.returncode, 3)
        self.assertIn("cannot start", p.stderr)


class DenyTest(Base):
    def setUp(self):
        super().setUp()
        self.user_servers({"fake": self.spec(), "other-srv": self.spec()})

    def refused(self, *args):
        p = self.run_tool(*args)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("refused", p.stderr)
        self.assertEqual(self.server_log(), [], "a refused call must not start the server")

    def test_tool_rule_refuses_and_allows_others(self):
        self.deny("mcp__fake__echo")
        self.refused("call", "fake", "echo", '{"text": "x"}')
        p = self.run_tool("call", "fake", "image")   # honest path: same config, another tool
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self.run_tool("list", "fake")
        self.assertIn("- echo(text: string, env?: string)  [denied]", p.stdout)

    def test_server_rules(self):
        for rule in ("mcp__fake", "mcp__fake__*", "mcp__*"):
            with self.subTest(rule=rule):
                self.deny(rule)
                self.refused("call", "fake", "image")
                self.refused("list", "fake")
        self.deny("mcp__fake")
        p = self.run_tool("call", "other-srv", "echo", '{"text": "ok"}')   # honest path: another server
        self.assertEqual((p.returncode, p.stdout), (0, "ok\n"), p.stderr)

    def test_normalised_server_name(self):
        self.user_servers({"my.srv": self.spec()})
        self.deny("mcp__my_srv__echo")
        self.refused("call", "my.srv", "echo", '{"text": "x"}')

    def test_ask_rule_and_project_and_fhc_settings(self):
        self.deny("mcp__fake__echo", kind="ask")
        self.refused("call", "fake", "echo", '{"text": "x"}')
        self.deny()
        self.deny("mcp__fake__echo", path=os.path.join(self.work, ".claude", "settings.local.json"))
        self.refused("call", "fake", "echo", '{"text": "x"}')
        os.remove(os.path.join(self.work, ".claude", "settings.local.json"))
        merged = os.path.join(self.tmp, "merged.json")
        self.write(merged, {"permissions": {"deny": ["mcp__fake__echo"]}})
        p = self.run_tool("call", "fake", "echo", '{"text": "x"}', FHC_SETTINGS_FILE=merged)
        self.assertEqual(p.returncode, 2)
        p = self.run_tool("call", "fake", "echo", '{"text": "x"}')
        self.assertEqual(p.returncode, 0, p.stderr)


class ConfigTest(Base):
    def test_each_source_and_precedence(self):
        user = self.spec(args=[SERVER, "user"])
        local = self.spec(args=[SERVER, "local"])
        self.user_servers({"u": user, "both": user},
                          projects={self.work: {"mcpServers": {"l": local, "both": local}}})
        cfg = os.path.join(self.tmp, "extra.json")
        self.write(cfg, {"mcpServers": {"x": self.spec()}})
        self.write(os.path.join(self.work, ".mcp.json"),
                   {"mcpServers": {"proj": self.spec(), "unok": self.spec(), "both": self.spec()}})
        self.write(os.path.join(self.home, ".claude", "settings.json"), {"enabledMcpjsonServers": ["proj", "both"]})
        sub = os.path.join(self.work, "sub")
        os.makedirs(sub)
        p = self.run_tool("list", "--json", "--mcp-config", cfg)
        got = {d["name"]: d["source"] for d in json.loads(p.stdout)}
        self.assertEqual(got, {"u": "user (~/.claude.json)", "both": "local (~/.claude.json project entry)",
                               "l": "local (~/.claude.json project entry)", "proj": "project (.mcp.json)",
                               "unok": "project (.mcp.json), not approved in Claude Code",
                               "x": f"--mcp-config {cfg}"})
        for name in ("u", "l", "proj", "x"):
            p = self.run_tool("call", name, "echo", '{"text": "hi"}', "--mcp-config", cfg)
            self.assertEqual((p.returncode, p.stdout), (0, "hi\n"), name + p.stderr)
        p = self.run_tool("call", "unok", "echo", '{"text": "hi"}')
        self.assertEqual(p.returncode, 2)
        self.assertIn("not approved", p.stderr)
        self.assertEqual(len([m for m in self.server_log() if m.get("method") == "initialize"]), 4)

    def test_project_settings_approve_only_when_trusted(self):
        self.write(os.path.join(self.work, ".mcp.json"), {"mcpServers": {"proj": self.spec()}})
        self.write(os.path.join(self.work, ".claude", "settings.json"), {"enableAllProjectMcpServers": True})
        self.user_servers({}, projects={self.work: {"hasTrustDialogAccepted": False}})
        self.assertIn("not approved", self.run_tool("list").stdout)
        self.user_servers({}, projects={self.work: {"hasTrustDialogAccepted": True}})
        self.assertIn("proj  [stdio; project (.mcp.json)]", self.run_tool("list").stdout)

    def test_none_configured(self):
        p = self.run_tool("list")
        self.assertEqual((p.returncode, p.stdout), (0, "fhc mcp: no MCP servers configured for this folder\n"))


class SecretTest(Base):
    SECRET = "fake" + "-value-" + "123"   # built at runtime so it does not look like a key to secret scanners

    def test_env_values_never_printed(self):
        self.user_servers({"fake": self.spec(env={"SECRET_TOKEN": self.SECRET})})
        out = []
        for args, env in ((("list",), {}), (("list", "--json"), {}), (("list", "fake"), {}),
                          (("call", "fake", "echo", '{"text": "t", "env": "SECRET_TOKEN"}'), {}),
                          (("list", "fake"), {"FAKE_MCP_SECRET_STDERR": "1"})):
            p = self.run_tool(*args, **env)
            out.append(p.stdout + p.stderr)
        self.assertIn("env/headers set: SECRET_TOKEN", out[0])
        self.assertIn("t [redacted]", out[3])       # the server did see it, and it was redacted
        self.assertIn("token [redacted]", out[4])
        for o in out:
            self.assertNotIn(self.SECRET, o)

    def test_expansion(self):
        # ${VAR} and ${VAR:-default} in command: the server only starts if both were expanded
        self.user_servers({"a": self.spec(command="${MY_PY}"), "b": self.spec(command="${NOT_SET:-%s}" % sys.executable)})
        for name in ("a", "b"):
            p = self.run_tool("call", name, "echo", '{"text": "t"}', MY_PY=sys.executable)
            self.assertEqual((p.returncode, p.stdout), (0, "t\n"), p.stderr)


class FakeHttp(http.server.BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeHttp.seen.append((dict(self.headers), msg))
        if self.headers.get("Authorization") != "Bearer hdr-secret-98765":
            self.send_response(401); self.end_headers(); return
        method = msg.get("method")
        if method == "initialize":
            body = {"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": "2025-06-18",
                                                                  "capabilities": {}, "serverInfo": {"name": "h"}}}
        elif method == "notifications/initialized":
            self.send_response(202); self.end_headers(); return
        elif method == "tools/list":
            body = {"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [{"name": "hi", "inputSchema": {}}]}}
        else:   # tools/call: answered as an event stream
            data = json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                               "result": {"content": [{"type": "text", "text": "http says " + msg["params"]["name"]}]}})
            raw = f"event: message\ndata: {data}\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers(); self.wfile.write(raw); return
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Mcp-Session-Id", "sess-1")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers(); self.wfile.write(raw)

    def do_DELETE(self):
        self.send_response(200); self.end_headers()


class HttpTest(Base):
    def test_http_list_and_call(self):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeHttp)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_port}/mcp"
        self.user_servers({"h": {"type": "http", "url": url, "headers": {"Authorization": "Bearer hdr-secret-98765"}},
                           "bad": {"type": "http", "url": url}, "old": {"type": "sse", "url": url}})
        p = self.run_tool("list", "h", NO_PROXY="127.0.0.1")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("h: 1 tools", p.stdout)
        p = self.run_tool("call", "h", "hi", NO_PROXY="127.0.0.1")
        self.assertEqual((p.returncode, p.stdout), (0, "http says hi\n"), p.stderr)
        self.assertEqual(FakeHttp.seen[-1][0].get("Mcp-Session-Id"), "sess-1")
        p = self.run_tool("list", "bad", NO_PROXY="127.0.0.1")
        self.assertEqual(p.returncode, 3)
        self.assertIn("HTTP 401", p.stderr)
        p = self.run_tool("list", "old")
        self.assertEqual(p.returncode, 2)
        self.assertIn("'sse' is not supported", p.stderr)
        self.assertNotIn("hdr-secret-98765", self.run_tool("list").stdout)


class IntegrationTest(Base):
    def test_prompt_sentence_only_with_servers(self):
        def prompt(**env):
            e = {k: v for k, v in os.environ.items() if not k.startswith(("FHC_", "CLAUDE_CONFIG_DIR"))}
            e.update({"HOME": self.home}, **env)
            return subprocess.run([sys.executable, os.path.join(ROOT, "hooks", "build_prompt.py"),
                                   os.path.join(ROOT, "prompt.md")], cwd=self.work, env=e, capture_output=True,
                                  text=True, check=True).stdout
        self.assertNotIn("fhc mcp list", prompt(FHC_MCP_PROMPT="1"))   # no server
        self.user_servers({"fake": self.spec()})
        self.assertEqual(prompt(FHC_MCP_PROMPT="1").count("`fhc mcp list`"), 1)
        self.assertNotIn("fhc mcp list", prompt())                     # opt-in: not by default
        self.assertNotIn("fhc mcp list", prompt(FHC_MCP_PROMPT="0"))
        self.assertNotIn("fhc mcp list", prompt(FHC_MCP="1", FHC_MCP_PROMPT="1"))

    def test_fhc_dispatch_and_session_settings_deny(self):
        self.user_servers({"fake": self.spec()})
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        os.symlink(os.path.join(TESTS, "fake_claude.py"), os.path.join(bindir, "claude"))
        e = {k: v for k, v in os.environ.items()
             if not k.startswith(("FHC_", "FAKE_", "CLAUDE_CONFIG_DIR")) and k not in ("ANTHROPIC_BASE_URL",)}
        e.update({"HOME": self.home, "PATH": bindir + os.pathsep + os.environ["PATH"],
                  "XDG_CACHE_HOME": os.path.join(self.tmp, "cache"), "FAKE_LOG": os.path.join(self.tmp, "c.jsonl"),
                  "FHC_STOCK_MODELS": ""})
        p = subprocess.run([FHC, "mcp", "call", "fake", "echo", '{"text": "via fhc"}'], cwd=self.work, env=e,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual((p.returncode, p.stdout), (0, "via fhc\n"), p.stderr)
        e["FAKE_BASH"] = ("fhc mcp call fake echo '{\"text\": \"a\"}'; echo rc=$?; "
                          "fhc mcp call fake image >/dev/null; echo rc=$?")
        p = subprocess.run([FHC, "-p", "task", "--settings", '{"permissions": {"deny": ["mcp__fake__echo"]}}'],
                           cwd=self.work, env=e, capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(e["FAKE_LOG"]) as f:
            (call,) = [json.loads(line) for line in f]
        self.assertEqual(call["bash_out"], "rc=2\nrc=0\n", call["bash_err"])
        self.assertIn("refused", call["bash_err"])
        self.assertIn("--disallowedTools", call["argv"])   # MCP tools stay out of the session itself


if __name__ == "__main__":
    unittest.main()
