#!/usr/bin/env python3
"""Stand-in for `claude` in the launcher tests. Records each call (argv, stdin, env, cwd) as a JSON line in
$FAKE_LOG, runs the SessionStart hook from --settings the way Claude Code does (like Claude Code 2.1.340, it
uses only the last --settings, a file path or inline JSON), and plays a scripted model:
  FAKE_HANDOFFS=N      write a note to $FHC_HANDOFF in the first N calls
  FAKE_CREATE_AT=K     create done.txt in the cwd on call K (1-based)
  FAKE_EXIT=N          exit with N
  FAKE_BASH=CMD        run CMD with bash -c, as the model's Bash tool would (inherits this process's env); its
                       exit code, stdout and stderr are recorded in the log line, which is written after it
  FAKE_SLEEP=S         sleep S seconds before answering
  FAKE_PRETOOL_BASH=J  J a JSON list of commands: for each, run the PreToolUse hooks whose matcher is Bash (or *)
                       with a Bash tool input, and record their exit code, stdout and stderr under "pretool"
  FAKE_JSONL=1         write a session JSONL under $CLAUDE_CONFIG_DIR/projects/ (as Claude Code does)
With --output-format json it prints a result object like Claude Code's (model aliases resolved to ids).
"""
import json
import os
import subprocess
import sys
import time
import uuid

argv = sys.argv[1:]
log = os.environ["FAKE_LOG"]
calls = sum(1 for _ in open(log)) + 1 if os.path.exists(log) else 1
stdin = "" if sys.stdin.isatty() else sys.stdin.read()
MODELS = {"haiku": "claude-haiku-5-5", "sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}
USAGE = {"input_tokens": 1000, "cache_read_input_tokens": 20000, "cache_creation_input_tokens": 5000,
         "output_tokens": 300, "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 5000}}


FLAGS = argv[:argv.index("--")] if "--" in argv else argv     # after "--" everything is prompt text


def val(flag):
    return FLAGS[FLAGS.index(flag) + 1] if flag in FLAGS else None


def last_settings():
    """The last --settings value (`--settings X` or `--settings=X`); Claude Code ignores earlier ones."""
    v = None
    for i, a in enumerate(argv):
        if a == "--":
            break
        if a == "--settings" and i + 1 < len(argv):
            v = argv[i + 1]
        elif a.startswith("--settings="):
            v = a.partition("=")[2]
    if v is None:
        return {}
    if v.lstrip().startswith("{"):
        return json.loads(v)
    with open(v) as f:
        return json.load(f)


settings = last_settings()
sid = val("--session-id") or val("--resume") or ("continued-session" if "-c" in argv else None)
for group in settings.get("hooks", {}).get("SessionStart", []):
    for h in group["hooks"]:
        subprocess.run(h["command"], shell=True, input=json.dumps({"session_id": sid}), text=True)
rec = {"argv": argv, "stdin": stdin, "handoff_env": os.environ.get("FHC_HANDOFF"),
       "base_url": os.environ.get("ANTHROPIC_BASE_URL"), "settings": settings, "cwd": os.getcwd(),
       "env": {k: v for k, v in os.environ.items()
               if k.startswith("FHC_") or k in ("DISABLE_AUTO_COMPACT", "BASH_MAX_OUTPUT_LENGTH")}}
if os.environ.get("FAKE_PRETOOL_BASH"):   # a JSON list of Bash commands: run the PreToolUse hooks matching Bash
    rec["pretool"] = []
    for command in json.loads(os.environ["FAKE_PRETOOL_BASH"]):
        outs = []
        for group in settings.get("hooks", {}).get("PreToolUse", []):
            if group.get("matcher") in ("Bash", "*"):
                for h in group["hooks"]:
                    p = subprocess.run(h["command"], shell=True, capture_output=True, text=True,
                                       input=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}))
                    outs.append({"rc": p.returncode, "stdout": p.stdout, "stderr": p.stderr})
        rec["pretool"].append(outs)
if os.environ.get("FAKE_SLEEP"):
    time.sleep(float(os.environ["FAKE_SLEEP"]))
if os.environ.get("FAKE_BASH"):
    p = subprocess.run(["bash", "-c", os.environ["FAKE_BASH"]], capture_output=True, text=True)
    rec.update(bash_rc=p.returncode, bash_out=p.stdout, bash_err=p.stderr)
with open(log, "a") as f:
    f.write(json.dumps(rec) + "\n")
if calls <= int(os.environ.get("FAKE_HANDOFFS", "0")) and os.environ.get("FHC_HANDOFF"):
    open(os.environ["FHC_HANDOFF"], "w").write(f"note from call {calls}\n")
if calls == int(os.environ.get("FAKE_CREATE_AT", "0")):
    open("done.txt", "w").write("x")
model = MODELS.get(val("--model") or "", val("--model") or "claude-opus-5-5")
if os.environ.get("FAKE_JSONL") == "1" and sid:
    d = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-fake")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, sid + ".jsonl"), "w") as f:
        for i in range(2):
            f.write(json.dumps({"type": "assistant", "timestamp": "2026-12-09T10:00:00.000Z", "requestId": f"r{i}",
                                "message": {"id": f"m{i}", "model": model, "usage": USAGE}}) + "\n")
if val("--output-format") == "json":
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 2,
                      "duration_ms": 1234, "session_id": sid or str(uuid.uuid4()), "total_cost_usd": 0.5,
                      "result": "answer to: " + stdin.strip()[:60], "usage": USAGE,
                      "modelUsage": {model: {"inputTokens": 2000, "outputTokens": 600, "cacheReadInputTokens": 40000,
                                             "cacheCreationInputTokens": 10000,
                                             "cacheCreationEphemeral5mInputTokens": 0,
                                             "cacheCreationEphemeral1hInputTokens": 10000, "costUSD": 0.5}}}))
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
