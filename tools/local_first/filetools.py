"""The model's tools. File tools are confined to the worktree (symlinks resolved); commands go to the sandbox.
Errors are returned as text, never raised."""
import fnmatch
import os
import re
import time

from .sandbox import cap_output

MAX_READ_LINES, MAX_READ_CHARS, MAX_GREP, MAX_LINE, MAX_LIST = 400, 30000, 60, 300, 300
MAX_FILE_BYTES = MAX_WRITE_CHARS = 1_000_000
MAX_TIMEOUT_S, DEFAULT_TIMEOUT_S = 900, 300


class Refused(Exception):
    pass


class Tools:
    def __init__(self, root, run_command, deadline):
        """run_command(cmd, timeout) -> (exit code or None, output)."""
        self.root, self.command, self.deadline = os.path.realpath(root), run_command, deadline

    def _resolve(self, path):
        if not isinstance(path, str) or path == "":
            path = "."
        if "\x00" in path:
            raise Refused("refused: invalid path")
        full = os.path.realpath(os.path.join(self.root, path))
        if full != self.root and not full.startswith(self.root + os.sep):
            raise Refused(f"refused: path {path!r} resolves outside the repository root")
        return full

    def _rel(self, full):
        return os.path.relpath(full, self.root)

    def _writable(self, path):
        full = self._resolve(path)
        if full == self.root:
            raise Refused(f"refused: {path!r} is the repository root")
        if ".git" in self._rel(full).lower().split(os.sep):
            raise Refused("refused: writing inside .git is not allowed")
        return full

    def read_file(self, path, start_line=1, end_line=None):
        full = self._resolve(path)
        if not os.path.isfile(full):
            return f"error: not a file: {path}"
        start = max(1, int(start_line or 1))
        end = None if end_line in (None, "") else int(end_line)
        if end is not None and end < start:
            return "error: end_line < start_line"
        with open(full, "rb") as f:
            data = f.read(20 * MAX_FILE_BYTES)
        if b"\x00" in data[:8192]:
            return "error: binary file, not shown"
        lines = data.decode("utf-8", "replace").split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        total = len(lines)
        if start > total:
            return f"error: start_line {start} is past the end of the file ({total} lines)"
        want = total if end is None else min(total, end)
        out, used, last = [], 0, start - 1
        for i in range(start, min(want, start + MAX_READ_LINES - 1) + 1):
            s = f"{i:6d}\t{lines[i - 1]}"
            if used + len(s) + 1 > MAX_READ_CHARS:
                if i == start:
                    out.append(s[:MAX_READ_CHARS])
                    last = i
                break
            out.append(s)
            used, last = used + len(s) + 1, i
        res = "\n".join(out)
        if last < want:
            res += f"\n[truncated: showed lines {start}-{last} of {total}; continue with start_line={last + 1}]"
        elif end is None:
            res += f"\n[end of file: {total} lines]"
        return res

    def grep(self, pattern, path=".", glob=None, ignore_case=False):
        full = self._resolve(path)
        try:
            rx = re.compile(pattern, re.I if ignore_case else 0)
        except (re.error, TypeError) as e:
            return f"error: bad regex: {e}"
        if not os.path.exists(full):
            return f"error: no such path: {path}"
        files = [full] if os.path.isfile(full) else sorted(
            os.path.join(d, n) for d, _, names in os.walk(full) for n in names)
        out, scanned = [], 0
        for p in files:
            if time.time() >= self.deadline:
                return "\n".join(out + ["[stopped: out of time]"])
            try:
                real = self._resolve(p)          # a symlink out of the repository is never read
            except Refused:
                continue
            rel = self._rel(p)
            if glob and not (fnmatch.fnmatch(os.path.basename(p), glob) or fnmatch.fnmatch(rel, glob)):
                continue
            if not os.path.isfile(real) or os.path.getsize(real) > MAX_FILE_BYTES:
                continue
            with open(real, "rb") as f:
                data = f.read()
            if b"\x00" in data[:8192]:
                continue
            scanned += 1
            for i, line in enumerate(data.decode("utf-8", "replace").split("\n"), 1):
                if rx.search(line):
                    if len(out) >= MAX_GREP:
                        return "\n".join(out + [f"[truncated: more than {MAX_GREP} matches; narrow the search]"])
                    out.append(f"{rel}:{i}:{line[:MAX_LINE]}{'...' if len(line) > MAX_LINE else ''}")
        return "\n".join(out) if out else f"no matches ({scanned} text files searched)"

    def list_dir(self, path="."):
        full = self._resolve(path)
        if not os.path.isdir(full):
            return f"error: not a directory: {path}"
        out = [n + ("/" if os.path.isdir(os.path.join(full, n)) else "") for n in sorted(os.listdir(full))]
        if len(out) > MAX_LIST:
            return "\n".join(out[:MAX_LIST]) + f"\n[truncated: showing {MAX_LIST} of {len(out)} entries]"
        return "\n".join(out) or "(empty directory)"

    def write_file(self, path, content):
        if not isinstance(content, str):
            return "error: content must be a string"
        if len(content) > MAX_WRITE_CHARS:
            return f"error: content is {len(content)} chars; the limit is {MAX_WRITE_CHARS} per write"
        full = self._writable(path)
        if os.path.lexists(full) and not os.path.isfile(full):
            return f"error: {path} is not a regular file"
        existed = os.path.exists(full)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        return f"{'overwrote' if existed else 'created'} {self._rel(full)} ({len(content)} chars)"

    def edit_file(self, path, old_string, new_string):
        if not isinstance(old_string, str) or not isinstance(new_string, str) or not old_string:
            return "error: old_string (not empty) and new_string must be strings"
        full = self._writable(path)
        if not os.path.isfile(full):
            return f"error: not a file: {path}"
        with open(full, "r", encoding="utf-8", newline="") as f:
            text = f.read()
        n = text.count(old_string)
        if n == 0:
            return f"error: old_string not found in {path} (it must match exactly); no change made"
        if n > 1:
            return f"error: old_string occurs {n} times in {path}; include more lines; no change made"
        if old_string == new_string:
            return "error: old_string and new_string are identical; no change made"
        with open(full, "w", encoding="utf-8", newline="") as f:
            f.write(text.replace(old_string, new_string, 1))
        return f"edited {self._rel(full)}: replaced 1 occurrence at line {text[:text.index(old_string)].count(chr(10)) + 1}"

    def run_command(self, cmd, timeout_s=None):
        if not isinstance(cmd, str) or not cmd.strip():
            return "error: cmd must be a non-empty string"
        t = DEFAULT_TIMEOUT_S if timeout_s in (None, "") else float(timeout_s)
        if not t > 0:
            return "error: timeout_s must be positive"
        left = self.deadline - time.time()
        if left <= 0:
            return "error: wall-clock budget exhausted; command not run"
        t = min(t, MAX_TIMEOUT_S, left)
        rc, text = self.command(cmd, t)
        head = f"exit code: {rc}\n" if rc is not None else f"TIMED OUT after {int(t)} s (killed)\n"
        return head + (cap_output(text) if text else "(no output)")

    def call(self, name, args):
        if name not in NAMES:
            return f"error: unknown tool {name!r} (available: {', '.join(NAMES)})"
        if not isinstance(args, dict):
            return "error: arguments must be a JSON object"
        try:
            return getattr(self, name)(**args)
        except Refused as e:
            return str(e)
        except Exception as e:           # bad arguments, unreadable files, ...: the model is told, the run goes on
            return f"error: {type(e).__name__}: {e}"


def _def(name, description, required, **props):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "required": required,
        "properties": {k: {"type": v[0], "description": v[1]} for k, v in props.items()}}}}


PATH = ("string", "Path relative to the repository root")
TOOL_DEFS = [
    _def("read_file", f"Read a text file with line numbers, at most {MAX_READ_LINES} lines per call.", ["path"],
         path=PATH, start_line=("integer", "First line, default 1"), end_line=("integer", "Last line, inclusive")),
    _def("grep", f"Regex search in text files; at most {MAX_GREP} matches as file:line:text.", ["pattern"],
         pattern=("string", "Python regular expression"), path=("string", "File or directory, default '.'"),
         glob=("string", "Only files whose name matches this glob"), ignore_case=("boolean", "Ignore case")),
    _def("list_dir", "List a directory; subdirectories end with /.", [], path=("string", "Directory, default '.'")),
    _def("write_file", "Create or overwrite a text file with the given full content.", ["path", "content"],
         path=PATH, content=("string", "The complete new file content")),
    _def("edit_file", "Replace the one exact occurrence of old_string in a file with new_string.",
         ["path", "old_string", "new_string"], path=PATH, old_string=("string", "Exact text, unique in the file"),
         new_string=("string", "Replacement text")),
    _def("run_command", "Run a bash command in a sandbox, in the repository root. No network; git does not work. "
         "/scratch is writable and kept between commands; /tmp is new for each command. Long output is cut in the "
         f"middle. timeout_s default {DEFAULT_TIMEOUT_S}, max {MAX_TIMEOUT_S}.", ["cmd"],
         cmd=("string", "Bash command line"), timeout_s=("integer", "Seconds before the command is killed")),
]
NAMES = tuple(t["function"]["name"] for t in TOOL_DEFS)
