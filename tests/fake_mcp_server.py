#!/usr/bin/env python3
"""A stdio MCP server for tests/test_mcp.py: newline-delimited JSON-RPC 2.0 on stdin/stdout.

Tools: echo (returns its "text" argument, and the value of the env variable named by "env", if any), fail (isError),
image (one 1x1 PNG image block), hang (never answers; writes its pid and its child's pid to $FAKE_MCP_PIDS first).
Every message received is appended to $FAKE_MCP_LOG (if set) as a JSON line.
  FAKE_MCP_NO_INIT_CHECK=1  answer tools/* even before notifications/initialized (default: refuse with an error)
  FAKE_MCP_SECRET_STDERR=1  write the value of $SECRET_TOKEN to stderr and exit 1 at start
  FAKE_MCP_PING=1           before answering tools/call, send the client a ping request and wait for its answer
"""
import base64
import json
import os
import subprocess
import sys
import time

PNG = base64.b64encode(bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")).decode()
TOOLS = [
    {"name": "echo", "description": "Echo the text back.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}, "env": {"type": "string"}},
                     "required": ["text"]}},
    {"name": "fail", "description": "Always fails.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "image", "description": "A tiny PNG.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "hang", "description": "Never answers.", "inputSchema": {"type": "object", "properties": {}}},
]


def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def main():
    if os.environ.get("FAKE_MCP_SECRET_STDERR") == "1":
        sys.stderr.write("starting with token " + os.environ.get("SECRET_TOKEN", "") + "\n")
        sys.exit(1)
    log = os.environ.get("FAKE_MCP_LOG")
    initialized = False
    for line in sys.stdin:
        msg = json.loads(line)
        if log:
            with open(log, "a") as f:
                f.write(json.dumps(msg) + "\n")
        method, mid = msg.get("method"), msg.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "0"}}})
        elif method == "notifications/initialized":
            initialized = True
        elif method and method.startswith("tools/") and not initialized and \
                os.environ.get("FAKE_MCP_NO_INIT_CHECK") != "1":
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32002, "message": "not initialized"}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info", "data": "x"}})
            send({"jsonrpc": "2.0", "id": 999, "result": {"tools": []}})   # a stray answer to an id nobody sent
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            name, args = msg["params"]["name"], msg["params"].get("arguments") or {}
            if os.environ.get("FAKE_MCP_PING") == "1":
                send({"jsonrpc": "2.0", "id": "srv-1", "method": "ping"})
                answer = json.loads(sys.stdin.readline())
                if log:
                    with open(log, "a") as f:
                        f.write(json.dumps(answer) + "\n")
            if name == "echo":
                text = str(args.get("text"))
                if args.get("env"):
                    text += " " + os.environ.get(args["env"], "")
                send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}]}})
            elif name == "fail":
                send({"jsonrpc": "2.0", "id": mid, "result": {"isError": True,
                                                             "content": [{"type": "text", "text": "it broke"}]}})
            elif name == "image":
                send({"jsonrpc": "2.0", "id": mid, "result": {"content": [
                    {"type": "text", "text": "here:"}, {"type": "image", "data": PNG, "mimeType": "image/png"}]}})
            elif name == "hang":
                child = subprocess.Popen(["sleep", "300"])
                with open(os.environ["FAKE_MCP_PIDS"], "w") as f:
                    f.write(f"{os.getpid()} {child.pid}\n")
                time.sleep(300)
            else:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool {name}"}})
        elif mid is not None and method:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no such method"}})


if __name__ == "__main__":
    main()
