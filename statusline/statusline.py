#!/usr/bin/env python3
"""Claude Code status line: one short line from the JSON on stdin."""
import json
import sys
from datetime import datetime


def num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v


def fmt_tokens(n):
    if n >= 1_000_000:
        return "%.1fM" % (n / 1_000_000)
    if n >= 1000:
        return "%dK" % round(n / 1000)
    return str(n)


def parse_reset(v):
    try:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return datetime.fromtimestamp(v).strftime("%H:%M")
        if isinstance(v, str):
            s = v.strip()
            try:
                return datetime.fromtimestamp(float(s)).strftime("%H:%M")
            except ValueError:
                pass
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if d.tzinfo is not None:
                d = d.astimezone()
            return d.strftime("%H:%M")
    except Exception:
        pass
    return None


def get(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def build(data):
    segs = []
    m = get(data, "model")
    name = get(m, "display_name") or get(m, "id")
    if name:
        segs.append(str(name))

    pct = num(get(data, "context_window", "used_percentage"))
    if pct is not None:
        s = "ctx %d%%" % round(pct)
        cu = get(data, "context_window", "current_usage")
        if isinstance(cu, dict):
            tot = sum(v for v in map(num, cu.values()) if v is not None)
            if tot > 0:
                s += " (%s)" % fmt_tokens(int(tot))
        segs.append(s)

    ms = num(get(data, "cost", "total_duration_ms"))
    if ms is not None:
        secs = int(ms // 1000)
        segs.append("%dm%02ds" % (secs // 60, secs % 60))

    cost = num(get(data, "cost", "total_cost_usd"))
    if cost is not None:
        segs.append("$%.2f API-equiv" % cost)

    rl = []
    five = get(data, "rate_limits", "five_hour")
    p5 = num(get(five, "used_percentage"))
    if p5 is not None:
        s = "5h %d%%" % round(p5)
        r = parse_reset(get(five, "resets_at"))
        if r:
            s += " (resets %s)" % r
        rl.append(s)
    p7 = num(get(data, "rate_limits", "seven_day", "used_percentage"))
    if p7 is not None:
        rl.append("7d %d%%" % round(p7))
    segs.extend(rl)
    return " · ".join(segs)


def main():
    try:
        data = json.loads(sys.stdin.read())
        out = build(data if isinstance(data, dict) else {})
        print(out.replace("\n", " ") if out else "fhc")
    except Exception:
        print("fhc")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("fhc")
    sys.exit(0)
