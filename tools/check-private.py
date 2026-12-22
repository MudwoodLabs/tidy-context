#!/usr/bin/env python3
"""check-private: refuse text that would leak private details into this (public) repo.

  check-private.py --diff BASE HEAD     lines added between BASE and HEAD, plus those commits' messages
  check-private.py --staged             lines staged for the next commit (pre-commit hook)
  check-private.py --file PATH [PATH ...]   every file given; an unreadable one stops the run with exit 2
  check-private.py --file PATH --name NAME  one file, shown as NAME (a commit message, a PR description)
  check-private.py --tree               every tracked file at HEAD

What it looks for:
  home    a real home folder: /home/NAME or /Users/NAME, unless NAME is a placeholder (YOU, user, runner, ...)
  ip      a private or tailnet IPv4 address (10/8, 172.16/12, 192.168/16, 100.64/10)
  email   an email address that is not a noreply or example address
  key     things shaped like credentials (Anthropic/OpenAI/GitHub/AWS/Slack tokens, private key blocks)
  A line containing 'check-private: allow' skips home, ip and email (for docs about them); never key or private.
  private an entry of the private list: names, machine names, project names, one per line, matched as whole
          words, case ignored, '#' starts a comment. Read from $PRIVATE_PATTERNS (the CI secret), else
          --patterns FILE, else ~/.config/tidy-context/private-patterns.

Output names where each hit is and its kind, and never the text it matched (CI logs of a public repo are public).
--show prints the matched text too; use it only on your own machine. Exit 1 on any hit, 2 when a --file cannot be
read or the private list is missing or empty (pass --no-private-list to accept that knowingly), 0 when clean. It always prints what it
scanned, so a run that scanned nothing is visible.
"""
import argparse
import ipaddress
import os
import re
import subprocess
import sys

PLACEHOLDERS = {"you", "user", "username", "me", "name", "runner", "someone", "example", "shared", "$user",
                "${user}", "<you>", "<user>", "<name>", "...", "x", "foo"}
HOME_RE = re.compile(r"(?:/home|/Users)/([^/\s'\"`)\],;:]+)")
IP_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9][A-Za-z0-9._%+-]*@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
EMAIL_OK = re.compile(r"noreply|no-reply|@example\.(com|org|net)$|\.(invalid|test|example|localhost)$", re.I)
KEY_RES = [
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
    re.compile(r"sk-(?:proj-)?[A-Za-z0-9]{32,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{40,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]
PRIVATE_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")]  # check-private: allow
ALLOW = "check-private: allow"   # on a line, skips the home/ip/email checks there (never keys or the private list)


def load_private(args):
    raw = os.environ.get("PRIVATE_PATTERNS")
    if raw is None:
        path = args.patterns or os.path.expanduser("~/.config/tidy-context/private-patterns")
        try:
            with open(path) as f:
                raw = f.read()
        except OSError:
            raw = ""
    entries = [l.strip() for l in raw.splitlines() if l.strip() and not l.strip().startswith("#")]
    return [(i + 1, re.compile(r"(?<![A-Za-z0-9])" + re.escape(e) + r"(?![A-Za-z0-9])", re.I))
            for i, e in enumerate(entries)]


def hits_in(line, private):
    out = []
    generic = ALLOW not in line
    for m in (HOME_RE.finditer(line) if generic else ()):
        if m.group(1).lower() not in PLACEHOLDERS:
            out.append(("home", m.group(0)))
    for m in (IP_RE.finditer(line) if generic else ()):
        try:
            ip = ipaddress.ip_address(m.group(1))
        except ValueError:
            continue
        if any(ip in n for n in PRIVATE_NETS):
            out.append(("ip", m.group(1)))
    for m in (EMAIL_RE.finditer(line) if generic else ()):
        if not EMAIL_OK.search(m.group(0)):
            out.append(("email", m.group(0)))
    for r in KEY_RES:
        for m in r.finditer(line):
            out.append(("key", m.group(0)))
    for n, r in private:
        for m in r.finditer(line):
            out.append(("private list entry %d" % n, m.group(0)))
    return out


def git(*a):
    return subprocess.run(["git", *a], capture_output=True, text=True, check=True).stdout


def added_lines(diff_text):
    """(label, text) for each added line of a unified diff."""
    path, ln = "?", 0
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else line[4:]
        elif line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            ln = int(m.group(1)) if m else 0
        elif line.startswith("+"):
            yield "%s:%d" % (path, ln), line[1:]
            ln += 1
        elif not line.startswith("-"):
            ln += 1


def numbered(label, text):
    for i, line in enumerate(text.splitlines(), 1):
        yield "%s:%d" % (label, i), line


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--diff", nargs=2, metavar=("BASE", "HEAD"))
    g.add_argument("--staged", action="store_true")
    g.add_argument("--file", nargs="+", action="extend", metavar="PATH")   # extend: --file A --file B scans both
    g.add_argument("--tree", action="store_true")
    ap.add_argument("--name", help="with --file and one PATH: the label to show instead of the path")
    ap.add_argument("--patterns", metavar="FILE", help="the private list, when $PRIVATE_PATTERNS is not set")
    ap.add_argument("--show", action="store_true", help="print the matched text too")
    ap.add_argument("--no-private-list", action="store_true", help="run without the private list")
    args = ap.parse_args()
    if args.name is not None and (not args.file or len(args.file) != 1):
        ap.error("--name needs --file with exactly one PATH")

    private = load_private(args)
    if not private and not args.no_private_list:
        print("check-private: the private list is missing or empty ($PRIVATE_PATTERNS or "
              "~/.config/tidy-context/private-patterns); refusing to call this clean", file=sys.stderr)
        return 2

    items, scanned = [], ""
    if args.diff:
        base, head = args.diff
        items += list(added_lines(git("diff", "--no-color", "-U0", "--no-ext-diff", base + "..." + head)))
        shas = git("rev-list", base + ".." + head).split()
        for s in shas:
            items += list(numbered("commit %s message" % s[:7], git("log", "-1", "--format=%B", s)))
        scanned = "%d added lines and %d commit messages (%s...%s)" % (
            sum(1 for l, _ in items if not l.startswith("commit ")), len(shas), base[:12], head[:12])
    elif args.staged:
        items += list(added_lines(git("diff", "--cached", "--no-color", "-U0", "--no-ext-diff")))
        scanned = "%d staged added lines" % len(items)
    elif args.file:
        parts = []
        for path in args.file:
            name = args.name or path
            try:
                with open(path, errors="replace") as f:
                    lines = list(numbered(name, f.read()))
            except OSError as e:
                print("check-private: cannot read %s (%s); nothing was checked" % (name, e.strerror), file=sys.stderr)
                return 2
            items += lines
            parts.append("%d lines of %s" % (len(lines), name))
        scanned = ", ".join(parts)
    else:
        files = git("ls-files", "-z").split("\0")
        for p in filter(None, files):
            try:
                with open(p, errors="replace") as f:
                    items += list(numbered(p, f.read()))
            except (OSError, IsADirectoryError):
                continue
        scanned = "%d lines in %d tracked files" % (len(items), len([p for p in files if p]))

    found = 0
    for label, text in items:
        for kind, match in hits_in(text, private):
            found += 1
            print("%s: %s%s" % (label, kind, (" [" + match + "]") if args.show else ""))
    print("check-private: scanned %s against %d private-list entries; %d hit%s"
          % (scanned, len(private), found, "" if found == 1 else "s"), file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
