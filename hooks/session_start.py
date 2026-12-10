#!/usr/bin/env python3
"""SessionStart hook for fhc: write the session id Claude Code reports to the file named in argv[1].

This is how the launcher learns which session to resume after `fhc -c`, `--resume` or `--fork-session`, where it
did not choose the id itself. Never fails the session: any error is ignored.
"""
import json
import sys

try:
    sid = json.load(sys.stdin).get("session_id")
    if sid:
        with open(sys.argv[1], "w") as f:
            f.write(sid)
except Exception:
    pass
