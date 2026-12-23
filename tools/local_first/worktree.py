"""The worktree's state: preflight checks, snapshot, restore, and the protected files.

Everything here runs outside the sandbox on files a model wrote, so git is run with hooks and fsmonitor off, nested
.git entries are removed before git looks at the tree, and no write follows a symlink."""
import os
import shutil
import stat
import subprocess


class Refuse(Exception):
    pass


def git_env():
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(where, *args, check=True):
    p = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", where, *args],
                       capture_output=True, env=git_env(), stdin=subprocess.DEVNULL, start_new_session=True)
    if check and p.returncode != 0:
        raise Refuse(f"git {' '.join(args)} failed: {os.fsdecode(p.stderr).strip()}")
    return os.fsdecode(p.stdout)


def walk(root):
    """(relative path, lstat) for everything under root except root/.git; symlinks are not followed. Gives the owner
    read and search permission back where a command took it away, so nothing can hide from the walk or from git."""
    stack = [""]
    while stack:
        rel = stack.pop()
        with os.scandir(os.path.join(root, rel)) as entries:
            names = sorted(e.name for e in entries)
        for name in names:
            child = f"{rel}/{name}" if rel else name
            if child == ".git":
                continue
            full = os.path.join(root, child)
            st = os.lstat(full)
            need = stat.S_IRWXU if stat.S_ISDIR(st.st_mode) else stat.S_IRUSR if stat.S_ISREG(st.st_mode) else 0
            if st.st_mode & need != need:
                os.chmod(full, stat.S_IMODE(st.st_mode) | need)
                st = os.lstat(full)
            yield child, st
            if stat.S_ISDIR(st.st_mode):
                stack.append(child)


def remove_path(full):
    if os.path.isdir(full) and not os.path.islink(full):
        shutil.rmtree(full)
    elif os.path.lexists(full):
        os.unlink(full)


class Worktree:
    def __init__(self, path):
        self.root = os.path.realpath(path)

    def git(self, *args, check=True):
        return git(self.root, *args, check=check)

    def preflight(self):
        """Refuse unless this is the root of a clean, linked worktree."""
        if not os.path.isdir(self.root):
            raise Refuse(f"{self.root} is not a directory")
        try:
            top, git_dir, common = self.git("rev-parse", "--show-toplevel", "--absolute-git-dir",
                                            "--git-common-dir").splitlines()
        except (Refuse, ValueError):
            raise Refuse(f"{self.root} is not inside a git worktree")
        if os.path.realpath(top) != self.root:
            raise Refuse(f"{self.root} is not the top of its worktree ({top} is)")
        self.common_dir = os.path.realpath(os.path.join(self.root, common))
        if os.path.realpath(git_dir) == self.common_dir or not os.path.isfile(os.path.join(self.root, ".git")):
            raise Refuse(f"{self.root} is a main checkout; fhc-local only works in a linked worktree "
                         "(git worktree add)")
        for line in self.git("config", "--get-regexp", r"^filter\..*\.(clean|smudge|process)$",
                             check=False).splitlines():
            words = line.split()[1:]
            if any("/" in w and not w.startswith(("/", "-", "%")) for w in words):
                raise Refuse("a git filter in this repository runs a relative path, which a model could rewrite")
        if self.git("status", "--porcelain", "--untracked-files=all"):
            raise Refuse("the worktree is not clean: commit or remove the changes first")
        if self.nested_git():
            raise Refuse("the worktree holds a nested git repository or submodule, which is not supported")

    def nested_git(self):
        return [rel for rel, _ in walk(self.root) if os.path.basename(rel).lower() == ".git"]

    def remove_nested_git(self):
        found = self.nested_git()
        for rel in found:
            remove_path(os.path.join(self.root, rel))
        return found

    def ignored(self):
        return set(filter(None, self.git("ls-files", "-z", "-o", "-i", "--exclude-standard").split("\0")))

    def snapshot(self):
        self.head = self.git("rev-parse", "HEAD").strip()
        self.tree = self.git("write-tree").strip()
        self.orig_ignored = self.ignored()
        self.orig_dirs = [rel for rel, st in walk(self.root) if stat.S_ISDIR(st.st_mode)]

    def capture(self):
        """Stage what a try left behind; returns (tree, nested .git entries removed first)."""
        removed = self.remove_nested_git()
        self.git("add", "-A")
        return self.git("write-tree").strip(), removed

    def diff(self, tree):
        return self.git("diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-color", self.tree, tree)

    def restore(self, tree=None):
        """Put the worktree and index at `tree` (default: the snapshot). HEAD goes back to where it was. Files the
        original ignore rules ignore are left alone."""
        tree = tree or self.tree
        self.remove_nested_git()
        # A new .gitignore could hide new files (and itself) from `git clean`.
        wanted = set(self.git("ls-tree", "-r", "-z", "--name-only", tree).split("\0"))
        for rel, _ in list(walk(self.root)):
            if os.path.basename(rel) == ".gitignore" and rel not in wanted and rel not in self.orig_ignored:
                remove_path(os.path.join(self.root, rel))
        if self.git("rev-parse", "HEAD").strip() != self.head:
            self.git("reset", "-q", "--soft", self.head)
        self.git("add", "-A")
        self.git("read-tree", tree)
        self.git("checkout-index", "-a", "-f")
        self.git("clean", "-ffdq")
        for rel in sorted(self.orig_dirs):
            full = os.path.join(self.root, rel)
            if tree == self.tree and not os.path.lexists(full):
                os.makedirs(full, exist_ok=True)
        # Verified by a separate route: staged == tree, nothing unstaged or untracked.
        staged = self.git("write-tree").strip()
        unstaged = self.git("diff", "--name-only", "--no-ext-diff") + self.git("ls-files", "-o", "--exclude-standard")
        if staged != tree or unstaged.strip():
            raise Refuse(f"the worktree could not be restored; check it by hand: {unstaged.strip()[:500]}")


class Protected:
    """The files under the --protect paths, with their content at the start."""

    def __init__(self, root, paths):
        self.root, self.roots = root, []
        for p in paths:
            rel = os.path.relpath(os.path.normpath(os.path.join(root, p)), root)
            if rel == "." or rel.split(os.sep)[0] in ("..", ".git"):
                raise Refuse(f"--protect {p}: it must name a file or folder inside the worktree")
            full = os.path.join(root, rel)
            if not os.path.lexists(full):
                raise Refuse(f"--protect {p}: no such file or folder")
            if os.path.realpath(full) != full:
                raise Refuse(f"--protect {p}: symlinks cannot be protected, name the real path")
            self.roots.append(rel)
        self.original = self._scan()
        if any(kind == "other" for kind, _, _ in self.original.values()):
            raise Refuse("--protect: only files, folders and symlinks can be protected")

    def _real_parents(self, rel):
        parts = rel.split("/")[:-1]
        for i in range(len(parts)):
            full = os.path.join(self.root, *parts[:i + 1])
            if os.path.islink(full) or not os.path.isdir(full):
                return False
        return True

    def _entry(self, rel):
        full = os.path.join(self.root, rel)
        st = os.lstat(full)
        if stat.S_ISDIR(st.st_mode):
            return ("dir", None, None)
        if stat.S_ISLNK(st.st_mode):
            return ("link", os.readlink(full), None)
        if stat.S_ISREG(st.st_mode):
            with open(full, "rb") as f:
                return ("file", f.read(), stat.S_IMODE(st.st_mode))
        return ("other", None, None)

    def _scan(self):
        found = {}
        for top in self.roots:
            full = os.path.join(self.root, top)
            if not (self._real_parents(top) and os.path.lexists(full)):
                continue
            found[top] = self._entry(top)
            if found[top][0] == "dir":
                for rel, _ in walk(full):
                    found[f"{top}/{rel}"] = self._entry(f"{top}/{rel}")
        return found

    def enforce(self):
        """Put the protected paths back as they were; returns the paths that had been changed, added or deleted."""
        now = self._scan()
        touched = sorted(k for k in set(now) | set(self.original) if now.get(k) != self.original.get(k))
        for rel in reversed(touched):     # deepest first
            if rel in now and self._real_parents(rel):
                old = self.original.get(rel)
                if not (old and old[0] == "dir" and now[rel][0] == "dir"):
                    remove_path(os.path.join(self.root, rel))
        for rel in touched:               # sorted, so parents come first
            if rel not in self.original:
                continue
            parts = rel.split("/")
            for i in range(len(parts) - 1):
                parent = os.path.join(self.root, *parts[:i + 1])
                if os.path.islink(parent) or (os.path.lexists(parent) and not os.path.isdir(parent)):
                    os.unlink(parent)
                if not os.path.lexists(parent):
                    os.mkdir(parent)
            full = os.path.join(self.root, rel)
            kind, data, mode = self.original[rel]
            remove_path(full)
            if kind == "dir":
                os.mkdir(full)
            elif kind == "link":
                os.symlink(data, full)
            elif kind == "file":
                with open(full, "xb") as f:
                    f.write(data)
                os.chmod(full, mode)
        if touched and self._scan() != self.original:
            raise Refuse("the protected files could not be put back; check them by hand")
        return touched
