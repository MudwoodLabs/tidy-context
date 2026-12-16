#!/usr/bin/env python3
"""fhc's [harness] meter without the proxy: a PostToolUse hook.

Claude Code gives the hook the session's JSONL path on stdin. The hook sums the usage of the main conversation's
API responses in it and returns one line, in the proxy's format, as additionalContext, which Claude Code shows the
model after the tool result:

  [harness] turn N | context X tokens | total in Y (cached Z) out W | $C API-equivalent | M min elapsed

One API response is written as several JSONL lines (one per content block) with the same message id and request
id; each response is counted once, from its last line. "turn" is the number of distinct responses, "context" the
last response's input + cache read + cache write + output, cost API-equivalent from harness_proxy.usage_cost(),
elapsed time since the session file's first timestamp. With fhc --delegate, the sub-sessions fhc-sub
recorded for this session in $FHC_RUN_DIR/sub-usage.jsonl are added: "| subs N $S, total $T". With a deadline
(FHC_DEADLINE, from fhc --deadline / --max-minutes) the time left is appended: "| 12 min left" or "| deadline passed
3 min ago" (harness_proxy.deadline_text, shared with the proxy's meter). With a family budget (FHC_BUDGET_USD,
hooks/budget.py) "| budget $X, $R left" follows: R = X minus this run's sessions and all its sub-sessions. Last, from
hooks/jobs.py: "| ended: NAME exit CODE (DURATION)" once for each job started with `fhc job start` or fhc-sub
sub-session that ended since the last line, and "| running: N" while such jobs run (nothing when there are none).
The hook waits (up to 2 s) for the
response that called the tool to reach the file, so it is counted. Any error: no output, exit 0, so the tool call never fails.
"""
import json
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def responses(path):
    """(responses in order of first appearance: [(model, usage)], first timestamp) from a session JSONL."""
    order, last, t0 = [], {}, None
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if t0 is None and '"timestamp"' in line:
                try:
                    t0 = parse_ts(json.loads(line).get("timestamp") or "")
                except Exception:
                    pass
            if '"assistant"' not in line or '"usage"' not in line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("type") != "assistant" or d.get("isSidechain"):
                continue
            m = d.get("message")
            if not isinstance(m, dict) or not isinstance(m.get("usage"), dict):
                continue
            model = m.get("model") or ""
            if model == "<synthetic>":          # Claude Code's own error/placeholder messages: no API call
                continue
            key = m.get("id") or d.get("requestId") or d.get("uuid")
            if key not in last:
                order.append(key)
            last[key] = (model, m["usage"])
    return [last[k] for k in order], t0


def meter(path, now=None, run_dir=None, session=None):
    from harness_proxy import env_budget_left, env_deadline, format_meter, sub_totals, usage_cost
    from jobs import meter_text
    resp, t0 = responses(path)
    if not resp:
        return None
    total_in = cached = out = 0
    cost = 0.0
    for model, u in resp:
        inp = u.get("input_tokens") or 0
        cr = u.get("cache_read_input_tokens") or 0
        cw = u.get("cache_creation_input_tokens") or 0
        total_in += inp + cr + cw
        cached += cr
        out += u.get("output_tokens") or 0
        c = usage_cost(model, u)
        cost = None if c is None or cost is None else cost + c
    u = resp[-1][1]
    ctx = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens",
                                      "output_tokens"))
    now = time.time() if now is None else now
    minutes = max(0.0, (now - t0) / 60) if t0 else 0.0
    return format_meter(len(resp), ctx, total_in, cached, out, cost, minutes, sub_totals(run_dir, session),
                        deadline=env_deadline(), now=now, budget=env_budget_left(), jobs=meter_text(run_dir))


def wait_for(path, needle, timeout=2.0, step=0.05, tail=262144):
    """Claude Code writes the response that called the tool to the JSONL shortly after the hook starts (about
    0.1-0.2 s in a test). Wait until the tool_use id shows up near the end of the file, at most `timeout` s."""
    if not needle:
        return
    deadline = time.time() + timeout
    while True:
        try:
            with open(path, "rb") as f:
                f.seek(max(0, os.path.getsize(path) - tail))
                if needle.encode() in f.read():
                    return
        except OSError:
            pass
        if time.time() >= deadline:
            return
        time.sleep(step)


def main():
    try:
        data = json.load(sys.stdin)
        wait_for(data["transcript_path"], data.get("tool_use_id"))
        line = meter(data["transcript_path"], session=data.get("session_id"))
        if line:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": line}}))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
