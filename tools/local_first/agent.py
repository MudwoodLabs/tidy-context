"""One try: a tool loop against an OpenAI-compatible chat endpoint (llama-server)."""
import http.client
import json
import socket
import time
import urllib.error
import urllib.request

from .filetools import TOOL_DEFS
from .server import opener

MAX_RECOVERIES = 3
MAX_REPLY_BYTES = 20_000_000
PARSE_MARK = "Failed to parse tool call arguments"
CUT_MSG = ("Your last reply or tool call was cut off at the reply limit (about {n} tokens). Keep reasoning short and "
           "write files in parts: create the file with the first part, then append the rest with run_command "
           "`cat >> FILE <<'EOF'` in pieces of at most 150 lines.")
CUT_RESULT = "error: this tool call was cut off at the reply limit (arguments are not valid JSON); nothing was run."
CUT_ARGS = json.dumps({"cut_off": "arguments cut off at the reply limit; not run"})


class ServerLost(Exception):
    pass


class WallTimeout(Exception):
    pass


class HttpError(Exception):
    pass


class BadResponse(Exception):
    pass


def post(url, body, timeout):
    if timeout <= 0:
        raise WallTimeout()
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with opener().open(req, timeout=timeout) as r:
            raw = r.read(MAX_REPLY_BYTES)
    except urllib.error.HTTPError as e:
        try:
            msg = f"HTTP {e.code}: {e.read(500).decode('utf-8', 'replace')}"
        except (OSError, http.client.HTTPException):
            msg = f"HTTP {e.code}"
        raise (ServerLost if e.code in (502, 503, 504) else HttpError)(msg)
    except (socket.timeout, TimeoutError):
        raise WallTimeout()
    except urllib.error.URLError as e:
        if isinstance(e.reason, (socket.timeout, TimeoutError)):
            raise WallTimeout()
        raise ServerLost(str(e.reason))
    except (OSError, http.client.HTTPException) as e:
        raise ServerLost(repr(e))
    try:
        return json.loads(raw)
    except ValueError:
        raise BadResponse("the reply is not JSON")


def parse_reply(d):
    """(message, finish_reason, prompt tokens) from a chat completion, whatever its shape."""
    try:
        choice = d["choices"][0]
        message = choice["message"]
        calls = message.get("tool_calls") or []
        if not isinstance(calls, list) or not all(isinstance(c, dict) and isinstance(c.get("function"), dict)
                                                  for c in calls):
            raise BadResponse("tool_calls has an unexpected shape")
        usage = d.get("usage") if isinstance(d.get("usage"), dict) else {}
        tokens = usage.get("prompt_tokens")
        return message, choice.get("finish_reason"), tokens if isinstance(tokens, int) else 0
    except (KeyError, IndexError, TypeError, AttributeError):
        raise BadResponse("the reply has no choices[0].message")


def bad_args(raw):
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        json.loads(raw)
        return False
    except ValueError:
        return True


def run_agent(tier, prompt, tools, deadline, record):
    """Fill `record` (messages, tool_calls, prompt_tokens, caps, error) as the try goes, so it can be saved however
    the try ends. Ends on a final answer or a cap; raises ServerLost."""
    messages = record["messages"] = [{"role": "user", "content": prompt}]
    record.update(tool_calls=0, prompt_tokens=0, caps=[], error=None, recoveries=0)
    settings = {k: tier[k] for k in ("temperature", "top_p", "top_k") if tier[k] is not None}
    cut_msg = CUT_MSG.format(n=tier["max_tokens"])

    def recover():
        record["recoveries"] += 1
        record["tool_calls"] += 1

    while True:
        if time.time() >= deadline:
            record["caps"].append("wall")
            return
        body = dict(settings, messages=messages, tools=TOOL_DEFS, max_tokens=tier["max_tokens"])
        try:
            message, finish, tokens = parse_reply(post(tier["url"] + "/v1/chat/completions", body,
                                                       deadline - time.time()))
        except WallTimeout:
            record["caps"].append("wall")
            return
        except BadResponse as e:
            record["caps"].append("bad_response")
            record["error"] = str(e)
            return
        except HttpError as e:
            # llama-server answers 500 to a history that holds a cut-off tool call.
            if PARSE_MARK in str(e) and record["recoveries"] < MAX_RECOVERIES and record["tool_calls"] < tier["max_tools"]:
                for m in messages:
                    for call in m.get("tool_calls") or []:
                        if bad_args(call["function"].get("arguments")):
                            call["function"]["arguments"] = CUT_ARGS
                recover()
                messages.append({"role": "user", "content": cut_msg})
                continue
            record["caps"].append("http_error")
            record["error"] = str(e)
            return
        record["prompt_tokens"] = max(record["prompt_tokens"], tokens)
        can_recover = finish == "length" and record["recoveries"] < MAX_RECOVERIES
        calls = message.get("tool_calls") or []
        content = message.get("content") if isinstance(message.get("content"), str) else ""
        cut = set()
        if not calls:
            messages.append({"role": "assistant", "content": content})
            if not can_recover:
                return
            recover()
            messages.append({"role": "user", "content": cut_msg})
        else:
            history = {"role": "assistant", "content": content, "tool_calls": []}
            for i, call in enumerate(calls):
                call = dict(call, type="function", function=dict(call["function"]))
                call["id"] = str(call.get("id") or f"call_{len(messages)}_{i}")
                if can_recover and bad_args(call["function"].get("arguments")):
                    call["function"]["arguments"] = CUT_ARGS
                    cut.add(call["id"])
                history["tool_calls"].append(call)
            messages.append(history)
            for call in history["tool_calls"]:
                raw, name = call["function"].get("arguments"), str(call["function"].get("name", ""))
                if record["tool_calls"] >= tier["max_tools"]:
                    break
                record["tool_calls"] += 1
                if call["id"] in cut:
                    result = CUT_RESULT
                elif bad_args(raw):
                    result = "error: tool arguments are not valid JSON"
                else:
                    args = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or {})
                    result = tools.call(name, args)
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
                if time.time() >= deadline:
                    break
        if record["tool_calls"] >= tier["max_tools"]:
            record["caps"].append("tools")
            return
        if tokens + tier["max_tokens"] > tier["ctx"]:
            record["caps"].append("ctx")
            return
        if cut:
            record["recoveries"] += 1
            messages.append({"role": "user", "content": cut_msg})
