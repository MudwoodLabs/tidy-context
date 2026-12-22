#!/usr/bin/env python3
"""fhc harness proxy: FreeHand's model-managed context for Claude Code.

fhc starts this on 127.0.0.1 and points Claude Code at it with ANTHROPIC_BASE_URL. Only the messages of the main
conversation (its system prompt contains MARK) are changed. The system prompt, tool definitions, every header
(your sign-in included), every other request and every response pass through unchanged. Content that Claude
Code injects (<system-reminder> text and system-role messages) is protected: an edit that removes or changes
any of it is refused as a whole, and the model is told why.

For the main conversation, as FreeHand does (src/freehand/runtime/agent.py):
- Editable context. The messages actually sent are written to $FHC_TRANSCRIPT after every turn. If the model
  edits that file, the edited list is sent from then on, with whatever Claude Code appended since. If the API
  rejects an edited list, the previous one is used and the model is told why.
- Meter. One "[harness]" line is appended to the newest user message: turn, context size, total tokens (with the
  cached share), API-equivalent cost and elapsed time.
- Image viewing. A block {"type": "image", "path": "/abs/file.png"} in the transcript is sent as that image.
- Optional budget trim (FHC_TRIM_BUDGET): past that many chars of tool output, old long results are shortened.

Not in FreeHand, because FreeHand owns its loop and Claude Code does not:
- Claude Code's prompt-suggestion request ("[SUGGESTION MODE: ...]" after the main history, same system prompt) is
  sent with the edited context but does not become the conversation's state.
- If Claude Code's history changes under the edited context (rewind, compaction, a fork this proxy does not
  recognise), the model's edits are carried onto the new history by message and tool_use_id; any edit that cannot
  be carried is named in the next meter line, so the model can redo it.
- Context nudge (FHC_TRIM_NUDGE_TOKENS): past that context size the meter line asks the model to shorten old
  tool output in the transcript.
- An edited or carried list is checked for tool pairing before it is sent and repaired if needed (repair()). A
  400 to a request this proxy changed is retried with Claude Code's own body (after an edit: edited, previous,
  then Claude Code's own: up to 3 sends). If Claude Code's own request succeeds, that session's edited context is
  reset to Claude Code's history. If it fails too, the edited context is kept. Known open case (design pending):
  when the edit causes a 400 AND Claude Code's untrimmed history is itself rejected (e.g. too long), the session
  stays on the bad edit and no note reaches the model; deleting the session file under sessions/ clears it.
- The transcript file is read as an edit only by the session that last wrote it (transcript.json.owner).
- With FHC_PROXY_TOKEN set, every request path must start with /fhc-TOKEN (fhc puts it in ANTHROPIC_BASE_URL).

Claude Code's own saved session is not changed. The edited context is kept per Claude Code session id in
$FHC_STATE_DIR/sessions/, so it survives --resume.

Usage: harness_proxy.py PORT_FILE
"""
import base64
import copy
import difflib
import hashlib
import hmac
import json
import mimetypes
import os
import socketserver
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = (os.environ.get("FHC_UPSTREAM") or "https://api.anthropic.com").rstrip("/")
TRANSCRIPT = os.environ.get("FHC_TRANSCRIPT") or "/tmp/fhc-transcript.json"
STATE_DIR = os.environ.get("FHC_STATE_DIR") or "/tmp/fhc-state"
LOG_FILE = os.environ.get("FHC_PROXY_LOG")
CAPTURE = os.environ.get("FHC_CAPTURE_DIR")
USAGE_LOG = os.environ.get("FHC_USAGE_LOG")                  # one JSON line per API call, for benchmarks
PASSTHROUGH = os.environ.get("FHC_PASSTHROUGH") == "1"       # change nothing; only log usage
CONFIG_ERRORS = []


def env_int(name, default):
    """A whole-number setting; a value that is not one (fhc refuses those with exit 2) falls back to the default
    and is logged, rather than stopping the proxy."""
    v = (os.environ.get(name) or "").strip()
    if not v:
        return default
    try:
        n = int(v)
        if n >= 0:
            return n
    except ValueError:
        pass
    CONFIG_ERRORS.append(f"{name}={v!r} is not a whole number; using {default}")
    return default


BUDGET = env_int("FHC_TRIM_BUDGET", 0)                       # 0 = off, as in FreeHand
KEEP = env_int("FHC_TRIM_KEEP", 10)
MIN_CHARS = env_int("FHC_TRIM_MIN_CHARS", 2000)
NUDGE = env_int("FHC_TRIM_NUDGE_TOKENS", 150000)              # 0 = off; not in FreeHand
# Required path prefix /fhc-TOKEN of every request (fhc puts it in ANTHROPIC_BASE_URL, which Claude Code 2.1.340
# keeps as a prefix of every path it requests). Unset: no check.
TOKEN = os.environ.get("FHC_PROXY_TOKEN") or ""
PREFIX = f"/fhc-{TOKEN}" if TOKEN else ""
MARK = "You run inside a minimal framework"
# Claude Code's prompt-suggestion fork of the main conversation: its last message is a user message whose text
# starts with this line (request captures, Claude Code 2.1.310).
SUGGESTION = "[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]"
NESTED = "x-fhc-proxied"           # set on requests an fhc proxy forwards, so an outer fhc proxy leaves them alone
LOCAL_UPSTREAM = urllib.parse.urlsplit(UPSTREAM).hostname in ("127.0.0.1", "localhost", "::1")
EXCERPT = 300
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
       "transfer-encoding", "upgrade", "host", "content-length", "accept-encoding"}


def _per_million(i, cache_read, out):
    """USD per token. Cache writes follow Anthropic's multipliers of the input price: 1.25x for the 5-minute
    cache, 2x for the 1-hour cache (Claude Code writes the 1-hour one)."""
    return {"input": i / 1e6, "cache_read": cache_read / 1e6, "cache_write_5m": 1.25 * i / 1e6,
            "cache_write_1h": 2 * i / 1e6, "output": out / 1e6}


# Anthropic list prices as FreeHand records them (src/freehand/runtime/agent.py, "read 2026-10-06"): input, cache
# read, output, USD per million tokens. Unknown models show no cost. Checked against Claude Code's own
# total_cost_usd (one stock run, 2.2155 both ways once 1-hour writes are priced at 2x). Older ids stay listed though
# fhc now runs only the newest model of each family (hooks/newest_models.py): logs and transcripts of past runs
# still name them.
PRICING = {
    "claude-fable-5-2": _per_million(8, 0.20, 40),
    "claude-fable-5-1": _per_million(10, 0.25, 50),
    "claude-fable-5": _per_million(10, 1, 50),
    "claude-opus-5-6": _per_million(4, 0.20, 20),
    "claude-opus-5-5": _per_million(4, 0.20, 20),
    "claude-opus-5": _per_million(5, 0.50, 25),
    "claude-sonnet-5-6": _per_million(2, 0.10, 10),
    "claude-sonnet-5-5": _per_million(2, 0.20, 10),
    "claude-sonnet-5": _per_million(2, 0.20, 10),
    "claude-haiku-5-5": {**_per_million(0.10, 0.01, 0.50),
                         "long": _per_million(0.50, 0.05, 2.50), "long_above": 100_000},
}

lock = threading.Lock()
S = {}  # state of the main conversation


def log(msg):
    if LOG_FILE:
        with os.fdopen(os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S ") + msg + "\n")


def write_private(path, data):
    """Write a file only its owner can read (the conversation is in it), atomically."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def strip_cc(obj):
    if isinstance(obj, dict):
        return {k: strip_cc(v) for k, v in obj.items() if k != "cache_control"}
    if isinstance(obj, list):
        return [strip_cc(v) for v in obj]
    return obj


def normal(msgs):
    """Claude Code sends the same message as a string or as text blocks from one request to the next."""
    out = []
    for m in strip_cc(msgs):
        if isinstance(m.get("content"), str):
            m = {**m, "content": [{"type": "text", "text": m["content"]}]}
        out.append(m)
    return out


def digest(msgs):
    return hashlib.sha256(json.dumps(normal(msgs), sort_keys=True).encode()).hexdigest()


def file_digest(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def fresh_state(sid):
    # E: messages last sent; src: for each, the index of the Claude Code message it came from (None: added by the
    # model); H: Claude Code's history (normalised) when E was sent, k = len(H), h = digest(H).
    return {"sid": sid, "E": None, "src": None, "H": None, "k": 0, "h": None, "written": None, "turn": 0,
            "t0": time.time(),
            "in": 0, "cached": 0, "out": 0, "cost": 0.0, "cost_known": True, "last_ctx": 0, "note": None}


def state_path(sid):
    return os.path.join(STATE_DIR, "sessions", f"{sid}.json")


def save_state():
    if not S.get("sid"):
        return
    os.makedirs(os.path.dirname(state_path(S["sid"])), mode=0o700, exist_ok=True)
    write_private(state_path(S["sid"]), json.dumps(S))


def load_state(sid):
    try:
        with open(state_path(sid)) as f:
            st = json.load(f)
        return st if isinstance(st, dict) and st.get("sid") == sid else fresh_state(sid)
    except (OSError, ValueError):
        return fresh_state(sid)


# Which session last wrote the transcript file, and the digest it wrote: the file is only ever read as an edit by
# that session. Another conversation can reach this proxy (an fhc started inside this session without its own
# proxy, before fhc restored its base URL); without this, its transcript was read as this session's edit.
OWNER = TRANSCRIPT + ".owner"


def write_transcript(msgs):
    write_private(TRANSCRIPT, json.dumps(msgs, ensure_ascii=False, indent=1))
    d = file_digest(TRANSCRIPT)
    write_private(OWNER, json.dumps({"sid": S.get("sid"), "digest": d}))
    return d


def transcript_owner():
    try:
        with open(OWNER) as f:
            return json.load(f).get("sid")
    except (OSError, ValueError, AttributeError):
        return None


def claim_transcript():
    """If the transcript file was last written for another session (or by no one this proxy knows), it is not this
    session's edit: write this session's context to it instead."""
    if S.get("E") is None:
        return
    owner = transcript_owner()
    if owner == S["sid"]:
        return
    if owner is not None or file_digest(TRANSCRIPT) is not None:
        log(f"transcript.json was last written for session {owner or '(unknown)'}, not {S['sid']}: not read as an "
            f"edit; rewritten with session {S['sid']}'s context")
    S["written"] = write_transcript(S["E"])


def protected(msgs):
    """Claude Code's injected content: system-role messages and <system-reminder> text, as a sorted list."""
    out = []
    for m in normal(msgs or []):
        if m.get("role") == "system":
            out.append(json.dumps(m, sort_keys=True))
            continue
        c = m.get("content")
        blocks = [{"type": "text", "text": c}] if isinstance(c, str) else c if isinstance(c, list) else []
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "text" and "<system-reminder" in (b.get("text") or ""):
                out.append(b["text"])
    return sorted(out)


def read_edit():
    """The model's edited transcript, if the file changed since it was written; else None."""
    if transcript_owner() != S.get("sid"):
        claim_transcript()
        return None
    d = file_digest(TRANSCRIPT)
    if d is None or d == S.get("written"):
        return None
    try:
        with open(TRANSCRIPT, encoding="utf-8") as f:
            msgs = json.load(f)
    except (OSError, ValueError) as exc:
        S["note"] = f"[harness] transcript.json was edited but could not be loaded ({exc}); the previous transcript is used."
        S["written"] = d
        return None
    if not isinstance(msgs, list) or not all(isinstance(m, dict) and m.get("role") for m in msgs):
        S["note"] = "[harness] transcript.json must be a list of messages with a role; the previous transcript is used."
        S["written"] = d
        return None
    if protected(msgs) != protected(S["E"]):
        S["note"] = ("[harness] your edit to transcript.json was not applied: it removed or changed content that "
                     "Claude Code adds (system-role messages or <system-reminder> text), which must stay as it is. "
                     "Edit anything else; the previous transcript is used.")
        S["written"] = d
        log("edit refused: protected content changed")
        return None
    return msgs


def content_text(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(b.get("text") or "" for b in c if isinstance(b, dict) and b.get("type") == "text")
    return ""


def budget_trim(msgs):
    if BUDGET <= 0:
        return
    results = [b for m in msgs if m.get("role") == "user" and isinstance(m.get("content"), list)
               for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_result"]
    live = sum(len(content_text(b.get("content"))) for b in results)
    if live <= BUDGET:
        return
    n = 0
    for b in (results[:-KEEP] if KEEP > 0 else results):
        text = content_text(b.get("content"))
        if len(text) >= MIN_CHARS and not text.startswith("[fhc-trimmed"):
            b["content"] = (f"[fhc-trimmed: {len(text)} chars removed by the context budget; start and end kept. "
                            f"Rerun the command if you need the rest.]\n{text[:EXCERPT]}\n…\n{text[-EXCERPT:]}")
            n += 1
    log(f"budget trim: {live} chars of tool output > {BUDGET}; {n} results trimmed")


def resolve_images(obj):
    """Copy for sending: {"type": "image", "path": ...} becomes a base64 image block."""
    if isinstance(obj, list):
        return [resolve_images(v) for v in obj]
    if isinstance(obj, dict):
        if obj.get("type") == "image" and isinstance(obj.get("path"), str) and "source" not in obj:
            path = obj["path"]
            try:
                data = base64.b64encode(open(path, "rb").read()).decode()
                media = mimetypes.guess_type(path)[0] or "image/png"
                return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}
            except OSError as exc:
                return {"type": "text", "text": f"[harness] could not read image {path}: {exc}"}
        return {k: resolve_images(v) for k, v in obj.items()}
    return obj


def env_deadline(env=None):
    """The run's deadline from FHC_DEADLINE (whole epoch seconds, exported by fhc for --deadline / --max-minutes),
    or None when it is unset or not a whole number."""
    v = ((os.environ if env is None else env).get("FHC_DEADLINE") or "").strip()
    return int(v) if v.isdigit() else None


def deadline_text(deadline, now):
    """The meter's deadline part: "12 min left" (minutes rounded up: 30 s left is "1 min left"), "deadline passed
    just now" in the first minute after it, then "deadline passed 3 min ago" (rounded down). Nothing enforces the
    deadline; the model only sees this."""
    left = deadline - now
    if left > 0:
        return f"{-int(-left // 60)} min left"
    ago = int(-left // 60)
    return f"deadline passed {ago} min ago" if ago else "deadline passed just now"


def jobs_meter_text():
    """hooks/jobs.py meter_text() for $FHC_RUN_DIR (" | ended: ... | running: N"), or "" on any error."""
    try:
        from jobs import meter_text
        return meter_text()
    except Exception:
        return ""


def env_budget_left():
    """(budget, left) of the family budget (hooks/budget.py budget_left()) or None: unset, or any error."""
    try:
        from budget import budget_left
        return budget_left()
    except Exception:
        return None


def format_meter(turn, ctx, total_in, cached, out, cost, minutes, subs=None, deadline=None, now=None, budget=None,
                 jobs=""):
    """The [harness] meter line, shared with hooks/meter.py. cost None = a model with no price: no cost shown.
    subs = (count, cost or None) of fhc-sub sessions (sub_totals()); shown when count > 0, with the total of this
    conversation and its sub-sessions when both costs are known. deadline = epoch seconds (env_deadline()) or None;
    when set, deadline_text() for `now` (default: the current time) is appended. budget = (budget, left) of the
    family budget (env_budget_left()) or None; when set, " | budget $X, $R left" is appended. jobs = the text of
    hooks/jobs.py meter_text() (" | ended: ... | running: N", or ""), appended last."""
    c = f" | ${cost:.2f} API-equivalent" if cost is not None else ""
    if subs and subs[0]:
        n, sc = subs
        c += f" | subs {n}" + (f" ${sc:.2f}" if sc is not None else "")
        if sc is not None and cost is not None:
            c += f", total ${cost + sc:.2f}"
    d = ""
    if deadline is not None:
        d = " | " + deadline_text(deadline, time.time() if now is None else now)
    return (f"[harness] turn {turn} | context {ctx:,} tokens | total in {total_in:,} "
            f"(cached {cached:,}) out {out:,}{c} | {minutes:.1f} min elapsed{d}{budget_text(budget)}{jobs}")


def budget_text(budget):
    """" | budget $X, $R left" for (budget, left), "" for None; a negative left shows as "$0.00 left (over by $Y)"."""
    if not budget:
        return ""
    b, left = budget
    if left < 0:
        return f" | budget ${b:.2f}, $0.00 left (over by ${-left:.2f})"
    return f" | budget ${b:.2f}, ${left:.2f} left"


def sub_totals(run_dir=None, session=None):
    """(count, cost) of the sub-sessions fhc-sub recorded in RUN_DIR/sub-usage.jsonl (default $FHC_RUN_DIR).
    With session, only rows whose parent_session is that id (or unknown). A row's cost is its cost_usd (priced with
    usage_cost) or else Claude Code's total_cost_usd; cost is None if a row has neither. (0, None) if no file."""
    run_dir = run_dir if run_dir is not None else os.environ.get("FHC_RUN_DIR")
    if not run_dir:
        return 0, None
    n, cost = 0, 0.0
    try:
        with open(os.path.join(run_dir, "sub-usage.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if session and r.get("parent_session") not in (None, "", session):
                    continue
                n += 1
                c = r.get("cost_usd")
                if c is None:
                    c = r.get("total_cost_usd")
                cost = None if c is None or cost is None else cost + c
    except OSError:
        return 0, None
    return n, (cost if n else None)


def blocks(m):
    c = m.get("content")
    return [{"type": "text", "text": c}] if isinstance(c, str) else [b for b in c or [] if isinstance(b, dict)] \
        if isinstance(c, list) else []


def bare(m):
    """A message normalised, without the [harness] lines this proxy appended: what the model or Claude Code wrote."""
    m = normal([m])[0]
    return {**m, "content": [b for b in blocks(m)
                             if not (b.get("type") == "text" and (b.get("text") or "").startswith("[harness]"))]}


def key(m):
    """A message's identity across edits: its tool ids if it has any, else its content."""
    ids = tuple(b.get("id") or b.get("tool_use_id") or "" for b in blocks(m)
                if b.get("type") in ("tool_use", "tool_result"))
    return ("tools",) + ids if ids else ("content", digest([bare(m)]))


def describe(m, n=60):
    bs = blocks(m)
    text = " ".join((b.get("text") or json.dumps(b.get("content") or b.get("input") or ""))[:n] for b in bs)[:n]
    return f"{m.get('role')} [{', '.join(b.get('type', '?') for b in bs)}] {text!r}"


def align(prev, prev_src, new):
    """Where each message of an edited list came from: the src of its counterpart in the list it was edited from."""
    src = [None] * len(new)
    if not prev or prev_src is None:
        return src
    sm = difflib.SequenceMatcher(None, [key(m) for m in prev], [key(m) for m in new], autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal" or (tag == "replace" and i2 - i1 == j2 - j1):
            src[j1:j2] = prev_src[i1:i2]
    return src


def first_diff(a, b):
    """Index of the first message that differs between two normalised histories."""
    return next((i for i in range(min(len(a), len(b))) if a[i] != b[i]), min(len(a), len(b)))


def tool_results(m):
    return {b.get("tool_use_id"): b for b in blocks(m) if b.get("type") == "tool_result"}


def carry(base, src, H_old, H_new):
    """Carry the model's edits (base, relative to Claude Code's history H_old) onto Claude Code's new history.

    Messages before the first change are kept exactly as sent. From there on, Claude Code's messages are used; a
    message the model edited or removed keeps that edit if Claude Code did not change it, and a trimmed or replaced
    tool_result keeps its edited content wherever its tool_use_id still is. Returns (messages, src, dropped), where
    dropped describes each edit that could not be carried."""
    new = normal(H_new)
    i = first_diff(H_old, new)
    j = next((x for x, s in enumerate(src) if s is not None and s >= i), len(base))
    out, out_src, dropped = list(base[:j]), list(src[:j]), []
    mine = {src[x]: base[x] for x in range(j, len(base)) if src[x] is not None and i <= src[x] < len(H_old)}
    dropped += [f"a message you moved ({describe(bare(base[x]))})" for x in range(j, len(base))
                if src[x] is not None and not i <= src[x] < len(H_old)]
    # Messages the model added (or wrote in place of several, e.g. a summary of three notes) have no source; each is
    # put back next to the message it followed (or else the one it preceded) in the list the model edited.
    added = []
    for x in range(j, len(base)):
        if src[x] is None:
            prev = next((src[y] for y in range(x - 1, -1, -1) if src[y] is not None), None)
            nxt = next((src[y] for y in range(x + 1, len(base)) if src[y] is not None), None)
            added.append((x, prev, nxt))
    pos = {src[x]: x for x in range(j) if src[x] is not None}  # Claude Code index -> index in out
    edited_results = {}
    for p, e in mine.items():
        old = tool_results(H_old[p])
        for tid, b in tool_results(bare(e)).items():
            if tid not in old or old[tid] != b:
                edited_results[tid] = (p, b.get("content"))
    removed_ids = {b.get("id") or b.get("tool_use_id") for p in range(i, len(H_old)) if p not in mine
                   for b in blocks(H_old[p]) if b.get("type") in ("tool_use", "tool_result")}
    candidates = {}
    for p in range(i, len(H_old)):
        candidates.setdefault(key(H_old[p]), []).append(p)
    used, applied = set(), set()

    def apply_results(m):
        m = strip_cc(copy.deepcopy(m))
        for b in blocks(m) if isinstance(m.get("content"), list) else []:
            if b.get("type") == "tool_result" and b.get("tool_use_id") in edited_results:
                b["content"] = copy.deepcopy(edited_results[b["tool_use_id"]][1])
                applied.add(b["tool_use_id"])
        return m

    for q in range(i, len(new)):
        p = next((p for p in candidates.get(key(new[q]), []) if p not in used), None)
        if p is not None:
            used.add(p)
        if p is not None and p not in mine:                     # the model removed this message
            if new[q] == H_old[p]:
                continue
            # Tool blocks of messages the model removed stay removed: put back alone, the other half of the pair
            # is missing and the API rejects the request (seen when Claude Code cleared an old tool output the
            # model had already removed). Anything else Claude Code changed in the message comes back.
            m = apply_results(H_new[q])
            if isinstance(m.get("content"), list):
                m["content"] = [b for b in m["content"] if not (isinstance(b, dict) and (b.get("id") or b.get(
                    "tool_use_id")) in removed_ids and b.get("type") in ("tool_use", "tool_result"))]
            if not blocks(m):
                log(f"message {p} ({describe(H_old[p])}), which you removed, was changed by Claude Code; "
                    f"it stays removed")
                continue
            dropped.append(f"removing message {p} ({describe(H_old[p])}): Claude Code changed it")
            out.append(m)
        elif p is not None and new[q] == H_old[p]:              # unchanged by Claude Code: keep the sent version
            pos[p] = len(out)
            out.append(copy.deepcopy(mine[p]))
            applied.update(t for t, (pp, _) in edited_results.items() if pp == p)
        else:                                                   # new or changed by Claude Code
            m = apply_results(H_new[q])
            if p is not None:
                e, want = bare(mine[p]), copy.deepcopy(H_old[p])
                for b in blocks(want):
                    if b.get("type") == "tool_result" and b.get("tool_use_id") in edited_results:
                        b["content"] = edited_results[b["tool_use_id"]][1]
                if e != want:
                    dropped.append(f"your edit to message {p} ({describe(e)}): Claude Code changed that message")
                pos[p] = len(out)
            out.append(m)
        out_src.append(q)
    inserts = {}
    for x, prev, nxt in added:
        at = pos[prev] + 1 if prev in pos else pos[nxt] if nxt in pos else None
        if at is None:
            dropped.append(f"a message you added ({describe(bare(base[x]))}): the messages around it are no "
                           f"longer in Claude Code's history")
        else:
            inserts.setdefault(at, []).append(x)
    if inserts:
        merged, merged_src = [], []
        for y in range(len(out) + 1):
            for x in inserts.get(y, []):
                merged.append(copy.deepcopy(base[x]))
                merged_src.append(None)
            if y < len(out):
                merged.append(out[y])
                merged_src.append(out_src[y])
        out, out_src = merged, merged_src
    for tid, (p, _) in edited_results.items():
        if tid not in applied:
            dropped.append(f"your edit to the tool_result of {tid}: it is no longer in Claude Code's history")
    for p, e in mine.items():
        if p not in used and not any(pp == p for pp, _ in edited_results.values()) and bare(e) != H_old[p]:
            dropped.append(f"your edit to message {p} ({describe(bare(e))}): it is no longer in Claude Code's history")
    return out, out_src, dropped


def tool_problems(msgs):
    """Where msgs break the API's tool pairing, as (index, kind, tool id) triples, kind "duplicate", "orphan_result"
    or "unanswered_use": a tool_result must answer a tool_use of
    the assistant turn just before it, each tool_use needs its tool_result in the user turn just after it, and a
    tool_use id is used once. Consecutive messages of one role count as one turn, as the API combines them."""
    turns = []  # [role, first index, tool ids, result ids]
    for n, m in enumerate(msgs):
        if not turns or turns[-1][0] != m.get("role"):
            turns.append([m.get("role"), n, [], []])
        for b in blocks(m):
            if b.get("type") == "tool_use":
                turns[-1][2].append((n, b.get("id")))
            elif b.get("type") == "tool_result":
                turns[-1][3].append((n, b.get("tool_use_id")))
    problems, seen = [], set()
    for t, (role, first, uses, results) in enumerate(turns):
        for n, tid in uses:
            if tid in seen:
                problems.append((n, "duplicate", tid))
            seen.add(tid)
        before = {tid for _, tid in turns[t - 1][2]} if t > 0 and turns[t - 1][0] == "assistant" else set()
        answered_here = set()
        for n, tid in results:
            if tid not in before or tid in answered_here:   # a second result for one tool_use is an orphan too
                problems.append((n, "orphan_result", tid))
            answered_here.add(tid)
        if role == "assistant" and uses and t + 1 < len(turns):
            answered = {tid for _, tid in turns[t + 1][3]}
            problems += [(n, "unanswered_use", tid) for n, tid in uses if tid not in answered]
    return sorted(problems, key=lambda x: x[0])


PROBLEM = {"duplicate": "tool_use {} appears twice", "orphan_result": "tool_result {} has no tool_use just before it",
           "unanswered_use": "tool_use {} has no tool_result just after it"}


def say(problem):
    return PROBLEM[problem[1]].format(problem[2])


def repair(sent, sent_src, H):
    """Make an edited or carried list well-formed for the API, conservatively: drop orphan tool_result blocks;
    if that is not enough, use Claude Code's own messages from the first problem on; if even that is not, Claude
    Code's whole history. Returns (sent, sent_src, note or None)."""
    problems = tool_problems(sent)
    if not problems:
        return sent, sent_src, None
    log("the context to send is not well-formed for the API: " + "; ".join(f"message {x[0]}: {say(x)}"
                                                                        for x in problems))
    fixed, fixed_src, gone = [], [], []
    for t, (m, s) in enumerate(zip(sent, sent_src)):
        if isinstance(m.get("content"), list):
            orphans = {tid for n, kind, tid in problems if n == t and kind == "orphan_result"}
            keep = [b for b in m["content"] if not (isinstance(b, dict) and b.get("type") == "tool_result"
                                                    and b.get("tool_use_id") in orphans)]
            gone += sorted(map(str, orphans))
            if not keep:
                continue
            m = {**m, "content": keep}
        fixed.append(m)
        fixed_src.append(s)
    how = f"removed the tool_result of {', '.join(gone)} (its tool_use is no longer in the transcript)" if gone \
        else ""
    left = tool_problems(fixed)
    if left:
        c = left[0][0]
        while c > 0 and fixed_src[c - 1] is None:
            c -= 1
        start = fixed_src[c - 1] + 1 if c > 0 else 0
        fixed, fixed_src = fixed[:c] + copy.deepcopy(H[start:]), fixed_src[:c] + list(range(start, len(H)))
        how = (how + "; " if how else "") + f"used Claude Code's own messages from message {c} on ({say(left[0])})"
        if tool_problems(fixed):
            fixed, fixed_src = copy.deepcopy(H), list(range(len(H)))
            how = "used Claude Code's own history: the edited one could not be made well-formed"
    log("repaired: " + how)
    return fixed, fixed_src, (f"[harness] your transcript was not well-formed for the API, so this proxy {how}. "
                              f"Check {TRANSCRIPT}.")


def meter_line():
    nudge = (f" | context is large: shorten or remove old tool output in {TRANSCRIPT} that you no longer need"
             if NUDGE > 0 and S["last_ctx"] >= NUDGE else "")
    now = time.time()
    return format_meter(S["turn"], S["last_ctx"], S["in"], S["cached"], S["out"],
                        S["cost"] if S["cost_known"] else None, (now - S["t0"]) / 60, sub_totals(),
                        deadline=env_deadline(), now=now, budget=env_budget_left(), jobs=jobs_meter_text()) + nudge


def add_meter(msgs, note):
    if not msgs or msgs[-1].get("role") != "user" or S["turn"] == 0:
        return
    last = msgs[-1]
    if isinstance(last.get("content"), str):
        last["content"] = [{"type": "text", "text": last["content"]}]
    last["content"].append({"type": "text", "text": meter_line() + (("\n" + note) if note else "")})


def dropped_note(dropped):
    if not dropped:
        return None
    shown = "; ".join(dropped[:5]) + (f"; and {len(dropped) - 5} more" if len(dropped) > 5 else "")
    return (f"[harness] {len(dropped)} of your transcript edits could not be carried over when Claude Code's "
            f"history changed: {shown}. Redo them in {TRANSCRIPT} if you still need them.")


def build(H, base, src, k, note=None):
    """The messages to send, and where each came from: the editable base (covering H[:k]) plus H[k:]."""
    if base is None:
        sent, sent_src = copy.deepcopy(H), list(range(len(H)))
    else:
        sent = strip_cc(copy.deepcopy(base)) + copy.deepcopy(H[k:])
        sent_src = list(src) + list(range(k, len(H)))
        sent, sent_src, fixed = repair(sent, sent_src, H)
        note = "\n".join(n for n in (note, fixed) if n)
    budget_trim(sent)
    add_meter(sent, note)
    return sent, sent_src


def prepare(H, edited, fork):
    """(base, src, k, dropped) for this request: the model's edit or the last sent list, carried onto Claude Code's
    history if that history no longer starts with the one the base was made from."""
    base = edited if edited is not None else S["E"]
    src = S.get("src")
    if src is None or len(src) != len(S["E"] or []):  # state saved by an older proxy
        src = list(range(len(S["E"]))) if S["E"] is not None and len(S["E"]) == S["k"] else [None] * len(S["E"] or [])
    if edited is not None:
        src = align(S["E"], src, edited)
    if base is None or (len(H) >= S["k"] and digest(H[:S["k"]]) == S["h"]):
        return base, src, S["k"], []
    if not S.get("H"):
        log("Claude Code's history no longer matches the edited context and this state has no saved history; "
            "starting again from Claude Code's history")
        return None, None, 0, ["all of them (no saved history to carry them onto)"]
    new = normal(H)
    i = first_diff(S["H"], new)
    old_m = describe(S["H"][i]) if i < len(S["H"]) else "(none)"
    new_m = describe(new[i]) if i < len(new) else "(none)"
    log(f"Claude Code's history changed{' (in a fork)' if fork else ''}: {S['k']} -> {len(H)} messages, first "
        f"difference at message {i}: was {old_m}, now {new_m}; carrying the edits over")
    base, src, dropped = carry(base, src, S["H"], H)
    if dropped:
        log(f"{len(dropped)} edits not carried: " + " | ".join(dropped))
    return base, src, len(H), dropped


def is_fork(H):
    """Claude Code's prompt-suggestion request: the main history plus one user message asking what to type next."""
    # Matched narrowly: the last message, from the user, only text, its first text starting with Claude Code's whole
    # marker line. A message you type that starts with that exact line is still taken for the fork (not counted as a
    # turn, not kept as state); Claude Code's request carries nothing else that tells them apart.
    last = H[-1] if H else {}
    bs = blocks(last)
    return last.get("role") == "user" and bool(bs) and all(b.get("type") == "text" for b in bs) \
        and (bs[0].get("text") or "").startswith(SUGGESTION)


def is_main(body):
    sysb = body.get("system")
    text = sysb if isinstance(sysb, str) else " ".join(
        b.get("text", "") for b in sysb or [] if isinstance(b, dict))
    return MARK in text and isinstance(body.get("messages"), list)


def price(model):
    for name, p in PRICING.items():
        if model and model.startswith(name):
            return p
    return None


def usage_cost(model, usage):
    """API-equivalent USD for one response's usage, or None for a model with no price. Cache writes are split
    by usage.cache_creation (5-minute vs 1-hour) when the API reports it; otherwise counted as 1-hour, which is
    what Claude Code requests."""
    p = price(model)
    if p is None:
        return None
    inp = usage.get("input_tokens") or 0
    cr = usage.get("cache_read_input_tokens") or 0
    cw = usage.get("cache_creation_input_tokens") or 0
    out = usage.get("output_tokens") or 0
    if "long" in p and inp + cr + cw > p.get("long_above", 0):
        p = p["long"]
    split = usage.get("cache_creation") or {}
    w5 = split.get("ephemeral_5m_input_tokens")
    w1 = split.get("ephemeral_1h_input_tokens")
    if w5 is None and w1 is None:
        w5, w1 = 0, cw
    else:
        w5, w1 = w5 or 0, w1 or 0
    return (inp * p["input"] + cr * p["cache_read"] + w5 * p["cache_write_5m"] + w1 * p["cache_write_1h"]
            + out * p["output"])


def account(model, usage, turn=True):
    inp = usage.get("input_tokens") or 0
    cr = usage.get("cache_read_input_tokens") or 0
    cw = usage.get("cache_creation_input_tokens") or 0
    out = usage.get("output_tokens") or 0
    with lock:
        if turn:  # a side request (the suggestion fork) is spent but is not a turn of the conversation
            S["turn"] += 1
            S["last_ctx"] = inp + cr + cw + out
        S["in"] += inp + cr + cw
        S["cached"] += cr
        S["out"] += out
        c = usage_cost(model, usage)
        if c is None:
            S["cost_known"] = False
        else:
            S["cost"] += c
        save_state()


def ssl_context():
    cafile = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE") \
        or os.environ.get("NODE_EXTRA_CA_CERTS")
    return ssl.create_default_context(cafile=cafile) if cafile and os.path.exists(cafile) else \
        ssl.create_default_context()


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler(),
                                     urllib.request.HTTPSHandler(context=ssl_context()))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send_upstream(self, method, data, headers):
        req = urllib.request.Request(UPSTREAM + self.upath, data=data, method=method, headers=headers)
        try:
            return OPENER.open(req, timeout=600)
        except urllib.error.HTTPError as e:
            return e

    def _refuse(self, code, why):
        log(f"refused {self.command} request ({code}): {why}")
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def _forward(self, method):
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length) if length else None
        # The per-run token: the first path segment must be /fhc-TOKEN; it is removed before forwarding.
        path = self.path
        if PREFIX:
            seg, _, rest = path.partition("/")[2].partition("/")
            if not hmac.compare_digest(("/" + seg).split("?")[0].encode(), PREFIX.encode()):
                return self._refuse(403, "missing or wrong fhc proxy token")
            path = "/" + rest
        if not path.startswith("/"):  # UPSTREAM + path must stay a path on UPSTREAM's host
            return self._refuse(400, "path does not start with /")
        self.upath = path
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP and k.lower() != NESTED}
        # Marked for an outer fhc proxy (localhost upstream only), on relayed requests too, so any depth works.
        if LOCAL_UPSTREAM:
            headers[NESTED] = "1"
        is_messages = method == "POST" and path.split("?")[0].endswith("/v1/messages")
        main = None
        # fhc started inside an fhc session: its own proxy manages that conversation; this one only relays it.
        if is_messages and data and not self.headers.get(NESTED):
            try:
                body = json.loads(data)
                if is_main(body):
                    main = body
            except ValueError:
                pass
        if main is None or PASSTHROUGH:
            model = None
            if is_messages and data:
                try:
                    model = json.loads(data).get("model")
                except ValueError:
                    pass
            return self._relay(self._send_upstream(method, data, headers), model, main=False)

        if CAPTURE:
            os.makedirs(CAPTURE, mode=0o700, exist_ok=True)
            write_private(os.path.join(CAPTURE, f"{time.time():.3f}.raw.json"), data)
        sid = self.headers.get("X-Claude-Code-Session-Id") or "default"
        with lock:
            global S
            if S.get("sid") != sid:
                S = load_state(sid)
                log(f"session {sid}: state {'loaded' if S.get('E') else 'new'}")
                claim_transcript()
            H = main["messages"]
            fork = is_fork(H)
            # A fork is sent with the edited context (so it shares its cache) but leaves the state alone.
            edited = read_edit() if S["E"] is not None and not fork else None
            if edited is not None:
                log(f"model edited transcript.json: {len(S['E'])} -> {len(edited)} messages")
            base, src, k, dropped = prepare(H, edited, fork)
            notes = [n for n in (None if fork else S.get("note"), dropped_note(dropped)) if n]
            sent, sent_src = build(H, base, src, k, "\n".join(notes))
        main["messages"] = resolve_images(sent)
        resp = self._send_upstream(method, json.dumps(main).encode(), headers)

        status = getattr(resp, "status", None) or resp.code
        if status == 400 and edited is not None:
            reason = resp.read().decode(errors="replace")[:300]
            log(f"API rejected the edited transcript: {reason}")
            with lock:
                S["note"] = f"[harness] the API rejected your edited transcript ({reason}); the previous transcript is used."
                S["written"] = file_digest(TRANSCRIPT)
                base, src, k, dropped = prepare(H, None, fork)
                sent, sent_src = build(H, base, src, k, "\n".join(n for n in (S["note"], dropped_note(dropped)) if n))
            main["messages"] = resolve_images(sent)
            resp = self._send_upstream(method, json.dumps(main).encode(), headers)
            status = getattr(resp, "status", None) or resp.code
        pending = None
        if status == 400 and main["messages"] != H:
            # The API refused what this proxy sent (an edit, carried edits, a repair, or just the meter line). Send
            # Claude Code's own request, byte for byte. Only if THAT succeeds was the proxy's change the cause: then
            # (never for a fork) this session starts again from Claude Code's history, so no saved state can make
            # every later request (and --resume) fail. If Claude Code's own request is refused too, the 400 is not
            # ours: it goes back to Claude Code as it is and the model's context is left alone.
            reason = resp.read().decode(errors="replace")[:300]
            resp = self._send_upstream(method, data, headers)
            status = getattr(resp, "status", None) or resp.code
            if status == 200 and not fork:
                log(f"API rejected the context this proxy sent ({reason}); Claude Code's own request succeeded, so "
                    f"session {sid}'s edited context is reset to Claude Code's history")
                pending = (f"[harness] the API rejected the context this proxy sent ({reason}). That request went out "
                           f"as Claude Code's own history, and the transcript starts again from it: earlier edits to "
                           f"{TRANSCRIPT} no longer apply.")
                with lock:
                    S["E"], S["src"], S["H"], S["k"], S["h"] = None, None, None, 0, None
                    S["note"] = pending
                    save_state()
                main["messages"] = H
                sent, sent_src = copy.deepcopy(H), list(range(len(H)))
            else:
                log(f"API rejected the context this proxy sent ({reason}); Claude Code's own request then got HTTP "
                    f"{status}{' (a suggestion fork: nothing reset)' if fork else ''}; the edited context is kept")
        if status == 200 and not fork:
            with lock:
                S["E"], S["src"], S["H"], S["k"], S["h"] = sent, sent_src, normal(H), len(H), digest(H)
                S["note"] = pending  # a note shown in this request is done; one from the fallback is still due
                S["written"] = write_transcript(sent)
                save_state()
        if CAPTURE:
            os.makedirs(CAPTURE, mode=0o700, exist_ok=True)
            write_private(os.path.join(CAPTURE, f"{time.time():.3f}.json"), json.dumps(main))
        self._relay(resp, main.get("model"), main=True, turn=not fork)

    def _relay(self, resp, model, main=False, turn=True):
        status = getattr(resp, "status", None) or resp.code
        self.send_response(status)
        for k, v in resp.headers.items():
            if k.lower() not in HOP:
                self.send_header(k, v)
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        usage, buf, done = {}, b"", False
        try:
            while True:
                chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                self.wfile.flush()
                if model:
                    buf += chunk
                    *lines, buf = buf.split(b"\n")
                    for line in lines:
                        if line.startswith(b"data: "):
                            try:
                                ev = json.loads(line[6:])
                            except ValueError:
                                continue
                            if ev.get("type") == "message_start":
                                usage.update((ev.get("message") or {}).get("usage") or {})
                            elif ev.get("type") == "message_delta" and ev.get("usage"):
                                usage.update({k: v for k, v in ev["usage"].items() if v is not None})
            self._account(model, status, usage, main, turn)
            done = True
            self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass
        if not done:
            self._account(model, status, usage, main, turn)
        self.close_connection = True

    def _account(self, model, status, usage, main, turn):
        # Before the stream's last chunk, so a next request (sent as soon as this one ends) sees the new counts.
        if model and status == 200 and usage:
            if main:
                account(model, usage, turn)
            if USAGE_LOG:
                with lock, open(USAGE_LOG, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"t": time.time(), "model": model, "main": main, "usage": usage}) + "\n")

    def do_POST(self):
        self._forward("POST")

    def do_GET(self):
        self._forward("GET")


class Server(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind calls socket.getfqdn(host), a reverse lookup of 127.0.0.1 that took 35 s on a macOS
        # runner (measured 2026-12-11) and made fhc give up waiting for the port file. Nothing here uses server_name.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def main():
    os.umask(0o077)  # transcript, state, log and captures hold the conversation: owner only
    for e in CONFIG_ERRORS:
        log(e)
    srv = Server(("127.0.0.1", 0), Handler)
    with open(sys.argv[1], "w") as f:
        f.write(str(srv.server_address[1]))
    srv.serve_forever()


if __name__ == "__main__":
    main()
