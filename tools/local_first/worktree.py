"""The user's worktree: the checks before a run, and the questions asked of its git. Nothing here writes to it, not
even to the index (GIT_OPTIONAL_LOCKS=0), and nothing a model wrote is in it while git runs."""
import os
import re
import shlex
import subprocess

GIT_TIMEOUT = 120


class Refuse(Exception):
    pass


def git(where, *args, env=None, stdin=b"", ok=(0,)):
    """git's output as bytes. Raises Refuse on an exit code not in `ok`, or after GIT_TIMEOUT."""
    if env is None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        p = subprocess.run(["git", "-C", where, *args], capture_output=True, env=env, input=stdin,
                           start_new_session=True, timeout=GIT_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refuse(f"git {args[0]} failed: {e}")
    if p.returncode not in ok:
        raise Refuse(f"git {args[0]} failed: {os.fsdecode(p.stderr).strip()}")
    return p.stdout


def items(data):
    return [os.fsdecode(x) for x in data.split(b"\0") if x]


class Worktree:
    def __init__(self, path):
        self.root = os.path.realpath(path)

    def git(self, *args, **kw):
        return git(self.root, *args, **kw)

    def preflight(self):
        """Refuse unless this is the root of a clean, linked worktree without anything `git status` cannot see."""
        if not os.path.isdir(self.root):
            raise Refuse(f"{self.root} is not a directory")
        try:
            top, git_dir, common = os.fsdecode(self.git("rev-parse", "--show-toplevel", "--absolute-git-dir",
                                                        "--git-common-dir")).splitlines()
        except (Refuse, ValueError):
            raise Refuse(f"{self.root} is not inside a git worktree")
        if os.path.realpath(top) != self.root:
            raise Refuse(f"{self.root} is not the top of its worktree ({top} is)")
        self.common_dir = os.path.realpath(os.path.join(self.root, common))
        if os.path.realpath(git_dir) == self.common_dir or not os.path.isfile(os.path.join(self.root, ".git")):
            raise Refuse(f"{self.root} is a main checkout; fhc-local only works in a linked worktree "
                         "(git worktree add)")
        self.head = self.git("rev-parse", "HEAD").strip()
        entries = [e.split("\t", 1) for e in items(self.git("ls-files", "-s", "-z"))]
        if any(info.startswith("160000 ") for info, _ in entries):
            raise Refuse("the worktree has a submodule, which is not supported")
        self.tracked = [path for _, path in entries]
        why = self.dirty()
        if why:
            raise Refuse(why)
        for folder in {os.path.dirname(p) for p in self.tracked} - {""}:
            if os.path.lexists(os.path.join(self.root, folder, ".git")):
                raise Refuse(f"{folder} is a nested git repository, which is not supported")

    def dirty(self):
        """None when the worktree is clean, else what is in the way. Edits to a file marked skip-worktree or
        assume-unchanged do not show in `git status`, so those marks are refused too."""
        hidden = [e[2:] for e in items(self.git("ls-files", "-v", "-z")) if not e.startswith("H ")]
        if hidden:
            return f"{hidden[0]} is marked skip-worktree or assume-unchanged in the index (or is unmerged)"
        if self.git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"):
            return "the worktree is not clean: commit or remove the changes first"
        return None

    def moved(self):
        """None when the worktree is clean and at the commit the run started from, else what changed."""
        if self.git("rev-parse", "HEAD").strip() != self.head:
            return "HEAD moved"
        return self.dirty()

    def run_by_git(self, paths):
        """Which of `paths` this repository's git may run by itself, outside the sandbox: those below core.hooksPath,
        and those that are a word of a configured filter, diff or fsmonitor command. A script that such a command or
        hook calls in turn is not seen."""
        def config(*args):
            return self.git("config", *args, ok=(0, 1))

        hooks = os.fsdecode(config("--type=path", "--get", "core.hooksPath")).rstrip("\n")
        hooks = hooks and os.path.normpath(os.path.join(self.root, hooks))
        named = set()
        for entry in items(config("-z", "--get-regexp", r"^(filter\..*\.(clean|smudge|process)|"
                                  r"diff\..*\.(command|textconv)|diff\.external|core\.fsmonitor)$")):
            command = entry.partition("\n")[2]
            try:
                words = shlex.split(command)
            except ValueError:
                words = command.split()
            named.update(os.path.normpath(os.path.join(self.root, w)) for w in words)
        full = {p: os.path.join(self.root, p) for p in sorted(paths)}
        return [p for p, f in full.items() if f in named or hooks and (f + "/").startswith(hooks + "/")]

    def ignored(self, paths):
        """Which of `paths` this repository's ignore rules (as they are in the user's worktree) ignore."""
        links, asked = {}, {}
        for p in paths:                 # git refuses a path below a link: ask about the link (e.g. to node_modules)
            parts = p.split("/")
            above = ["/".join(parts[:i]) for i in range(1, len(parts))]
            for a in above:
                if a not in links:
                    links[a] = os.path.islink(os.path.join(self.root, a))
            asked[p] = next((a for a in above if links[a]), p)
        if not asked:
            return set()
        data = b"".join(b"./" + os.fsencode(p) + b"\0" for p in set(asked.values()))
        out = self.git("check-ignore", "--no-index", "-z", "--stdin", stdin=data, ok=(0, 1))
        hit = {p[2:] for p in items(out)}
        return {p for p, a in asked.items() if a in hit}


def is_git_name(name):
    """A name git takes for a repository's .git folder on some file system, and refuses in a tree."""
    return re.match(r"(\.git|git~1)[ .]*([:\\]|$)", name, re.I) is not None
