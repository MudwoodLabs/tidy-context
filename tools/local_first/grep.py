"""The grep tool's search, run as its own process so a regular expression that backtracks forever can be killed.
Reads one JSON object from stdin: root, path, pattern, glob, ignore_case and the limits; prints the answer."""
import fnmatch
import json
import os
import re
import sys


def main():
    a = json.load(sys.stdin)
    root, start, glob, most, width, biggest = (a[k] for k in ("root", "start", "glob", "most", "width", "biggest"))
    try:
        rx = re.compile(a["pattern"], re.I if a["ignore_case"] else 0)
    except (re.error, TypeError, RecursionError, OverflowError) as e:
        return f"error: bad regex: {e}"
    files = [start] if os.path.isfile(start) else sorted(
        os.path.join(d, n) for d, _, names in os.walk(start) for n in names)
    out, scanned = [], 0
    for p in files:
        real, rel = os.path.realpath(p), os.path.relpath(p, root)
        if not real.startswith(root + os.sep):               # a symlink out of the repository is never read
            continue
        if glob and not (fnmatch.fnmatch(os.path.basename(p), glob) or fnmatch.fnmatch(rel, glob)):
            continue
        try:
            if not os.path.isfile(real) or os.path.getsize(real) > biggest:
                continue
            with open(real, "rb") as f:
                data = f.read()
        except OSError:
            continue
        if b"\x00" in data[:8192]:
            continue
        scanned += 1
        for i, line in enumerate(data.decode("utf-8", "replace").split("\n"), 1):
            if rx.search(line):
                if len(out) >= most:
                    return "\n".join(out + [f"[truncated: more than {most} matches; narrow the search]"])
                out.append(f"{rel}:{i}:{line[:width]}{'...' if len(line) > width else ''}")
    return "\n".join(out) if out else f"no matches ({scanned} text files searched)"


if __name__ == "__main__":
    sys.stdout.buffer.write(main().encode("utf-8", "backslashreplace"))
