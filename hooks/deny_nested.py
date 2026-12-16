#!/usr/bin/env python3
"""PreToolUse hook for Bash: apply your Bash(...) deny rules to commands nested inside another command.

Claude Code 2.1.310 applies a deny rule such as Bash(curl:*) to `curl --version`, `echo ok && curl --version` and
`env curl --version`, but runs `bash -c "curl --version"`, `sh -c '...'` and `eval "curl --version"` (probe table
in README, "Nested commands and deny rules"). This hook re-applies the same rules to the commands it can see in
the text of a Bash command, recursively (at most 8 levels):

- each simple command of a list or pipeline: split at ; & && | || and new lines, ( ) and leading shell keywords
  (if then else elif do while until ! { ) dropped, leading NAME=value assignments dropped;
- the command string of a shell run with -c (bash, sh, zsh, dash, ksh; also -c inside a cluster such as -lc);
- the arguments of eval, joined with spaces;
- the command after env (its NAME=value words and options skipped; -u/-C take a value; the string of -S/--split-string
  is read as a command).

A command word is matched both as written and by its basename (/usr/bin/curl matches Bash(curl:*)). Rules are matched
as Claude Code describes them: Bash(PREFIX:*) the prefix at a word boundary; a pattern with * where * is any text
(and "PREFIX *" also matches PREFIX alone); otherwise the whole command; a plain Bash rule matches every command.

A speed bump, not a sandbox. Not covered: command substitution $(...) and backticks, inline interpreter code
(python3 -c, node -e, ...), scripts written to a file and run, wrappers other than env (sudo, xargs, nohup, timeout,
...), variables, aliases and functions.

The hook can only deny: it never returns "allow" and never rewrites the command. With no rules it prints nothing.
A command that cannot be split into words (an unbalanced quote) is denied only when its text contains one of the
nested forms above (bash, sh, zsh, dash, ksh, eval, env as a word); otherwise it prints nothing and Claude Code's own
check decides. Hook input that is not what Claude Code sends (not a JSON object, no string command), or a rules file
that cannot be read, exits 2 (a blocking error). hooks/fhc_settings.py registers it with "onFailure": "block".

Usage (as a hook command): deny_nested.py RULES_FILE    RULES_FILE: a JSON list of rule strings, written by
hooks/fhc_settings.py from your --settings, --disallowedTools and the settings files Claude Code reads.
"""
# matches(), split() and check_words() follow claude-freehand share/deny.py lines 64-76, 99-123 and 157-185
# (commit b3bd99c; MIT, Copyright (c) 2026 Vlad Shumlin; LICENSE-claude-freehand).

import fnmatch
import json
import os
import re
import shlex
import sys

SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "fi", "done"}
SEPARATORS = set(";&|()\n")
NESTED_WORD = re.compile(r"(?<![\w./-])(?:[\w./-]*/)?(?:bash|sh|zsh|dash|ksh|eval|env)(?![\w.-])")
MAX_DEPTH = 8


class Unparsable(Exception):
    pass


def bash_rules(values):
    """The Bash rules among values: (None for a plain Bash, else the text inside Bash(...))."""
    out = []
    for r in values:
        if not isinstance(r, str):
            continue
        m = re.fullmatch(r"\s*Bash(?:\((.*)\))?\s*", r, re.S)
        if m:
            out.append((r.strip(), m.group(1)))
    return out


def matches(inner, command):
    """Does the content of one Bash(...) rule match a command (words joined by single spaces)?"""
    if inner is None or inner.strip() in ("", "*", ":*"):
        return True
    inner = " ".join(inner.split())
    if inner.endswith(":*"):
        head = inner[:-2].rstrip()
        return command == head or command.startswith(head + " ")
    if "*" in inner:
        if inner.endswith(" *") and command == inner[:-2]:
            return True
        return fnmatch.fnmatchcase(command, inner.replace("[", "[[]").replace("?", "[?]"))
    return command == inner


HEREDOC = re.compile(r"<<(?!<)-?\s*(['\"]?)([A-Za-z_][\w.-]*)\1")


def drop_heredoc_bodies(text):
    """text without the bodies of its heredocs (data, not commands). A heredoc whose end line is missing is kept."""
    lines = text.split("\n")
    out, i = [], 0
    while i < len(lines):
        out.append(lines[i])
        ends = [m.group(2) for m in HEREDOC.finditer(lines[i])]
        j = i + 1
        for end in ends:
            k = j
            while k < len(lines) and lines[k].strip() != end:
                k += 1
            if k == len(lines):
                break
            j = k + 1
        else:
            i = j
            continue
        i += 1
    return "\n".join(out)


def split(text):
    """The words of each simple command in text. Raises Unparsable on an unbalanced quote."""
    text = drop_heredoc_bodies(text)
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=";&|()<>\n")
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except ValueError as e:
        raise Unparsable(str(e))
    out, words, skip_next = [], [], False
    for t in tokens:
        if t and set(t) <= SEPARATORS:
            out.append(words)
            words = []
        elif t and set(t) <= set("<>&|"):           # a redirection: drop it and its target
            skip_next = True
        elif skip_next:
            skip_next = False
        else:
            words.append(t)
    out.append(words)
    return [w for w in out if w]


def env_rest(rest):
    """(the command words after env's options and assignments, or the -S string as text)."""
    i = 0
    while i < len(rest):
        w = rest[i]
        if w in ("-u", "--unset", "-C", "--chdir"):
            i += 2
        elif w in ("-S", "--split-string") and i + 1 < len(rest):
            return None, " ".join(rest[i + 1:])
        elif w.startswith("--split-string="):
            return None, " ".join([w.partition("=")[2]] + rest[i + 1:])
        elif w.startswith("-S") and len(w) > 2:
            return None, " ".join([w[2:]] + rest[i + 1:])
        elif w == "--":
            i += 1
            break
        elif w.startswith("-") or re.fullmatch(r"[A-Za-z_]\w*=.*", w, re.S):
            i += 1
        else:
            break
    return rest[i:], None


def check_words(words, rules, depth, via):
    while words and (words[0] in KEYWORDS or re.fullmatch(r"[A-Za-z_]\w*=.*", words[0], re.S)):
        words = words[1:]
    if not words:
        return None
    first = os.path.basename(words[0])
    for line in {" ".join(words), " ".join([first] + words[1:])}:
        for rule, inner in rules:
            if matches(inner, line):
                return rule, line, via
    rest = words[1:]
    if first == "env":
        cmd, text = env_rest(rest)
        if text is not None:
            return check_text(text, rules, depth + 1, "env -S")
        return check_words(cmd, rules, depth + 1, via or "env")
    if first == "eval":
        return check_text(" ".join(rest), rules, depth + 1, "eval")
    if first in SHELLS:
        for i, w in enumerate(rest):
            if not w.startswith("-") or w in ("-", "--"):
                break                                   # a script file or the end of options: no -c string
            if not w.startswith("--") and "c" in w[1:] and i + 1 < len(rest):
                return check_text(rest[i + 1], rules, depth + 1, f"{first} {w}")
    return None


def check_text(text, rules, depth=0, via=""):
    """(rule, matched command, how it was nested) for the first denied command in text, else None."""
    if depth > MAX_DEPTH:
        raise Unparsable("nested more than %d levels deep" % MAX_DEPTH)
    for words in split(text):
        hit = check_words(words, rules, depth, via)
        if hit:
            return hit
    return None


def deny(reason):
    json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                      "permissionDecisionReason": reason}}, sys.stdout)
    sys.stdout.write("\n")
    return 0


def main(argv):
    if len(argv) != 1:
        print("deny_nested.py: usage: deny_nested.py RULES_FILE", file=sys.stderr)
        return 2
    try:
        with open(argv[0], encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, list):
            raise ValueError("not a JSON list")
    except (OSError, ValueError) as e:
        print(f"deny_nested.py: cannot read the deny rules in {argv[0]}: {e}", file=sys.stderr)
        return 2
    try:
        data = json.loads(sys.stdin.read())
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("tool_name"), str):
        print("deny_nested.py: hook input is not a PreToolUse JSON object", file=sys.stderr)
        return 2
    if data["tool_name"] != "Bash":
        return 0
    tool_input = data.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        print("deny_nested.py: Bash hook input has no string command", file=sys.stderr)
        return 2
    rules = bash_rules(loaded)
    if not rules:
        return 0
    try:
        hit = check_text(command, rules)
    except Unparsable as e:
        if NESTED_WORD.search(command):
            return deny("This command contains a nested command (bash/sh -c, eval or env) that could not be "
                        f"checked against your Bash deny rules ({e}). Write it without the nesting.")
        return 0
    if hit:
        rule, line, via = hit
        where = f" inside {via}" if via else ""
        return deny(f"Your deny rule {rule} matches `{line[:200]}`{where}. "
                    "Nested commands follow the same deny rules as top-level ones.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
