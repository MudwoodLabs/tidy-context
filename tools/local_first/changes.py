"""Private copies of the worktree's tracked files, and the changes a try made to one.

A try works on a copy. What it changed is found by comparing the copy with the manifest, in Python: git never looks
at a tree a model wrote. The change set (kept in memory, so it is capped) is then applied to a fresh copy for the
check, and after a pass, to the user's worktree: the same change by the same code."""
import errno
import hashlib
import os
import re
import stat
import subprocess
from collections import namedtuple

from .worktree import Refuse, git, is_git_name

MAX_FILE, MAX_TOTAL, MAX_CHANGES, MAX_SCAN = 10_000_000, 50_000_000, 2000, 200_000
MAX_HASH = 500_000_000                    # bytes read to find where a deleted file went
SPECIAL = (".gitattributes", ".gitmodules", ".gitignore")     # they change what git does with other files
UMASK = os.umask(0o077)
os.umask(UMASK)

Original = namedtuple("Original", "kind mode size mtime digest")   # kind "file" or "link"; digest: a link's target
Change = namedtuple("Change", "kind exec data")                    # data: bytes, or a link's target; None = deleted
Found = namedtuple("Found", "changes protected dropped ignored")


class TooMuch(Exception):
    pass


class WorktreeChanged(Exception):
    pass


class InTheWay(Exception):
    """Something git does not show (ignored, or an empty folder) stands where the change needs something else."""


class RollbackFailed(Exception):
    pass


def open_regular(path):
    """A regular file for reading. Never follows a link and never waits for a FIFO's writer."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(errno.EINVAL, "not a regular file", path)
    return os.fdopen(fd, "rb")


def digest(path, out=None):
    h = hashlib.sha256()
    with open_regular(path) as f:
        while block := f.read(1 << 20):
            h.update(block)
            if out:
                out.write(block)
    return h.hexdigest()


def ancestors(rel):
    parts = rel.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def remove_tree(path):
    """rm, not shutil.rmtree: it copes with any depth. A model can leave folders without permissions behind."""
    if subprocess.run(["rm", "-rf", "--", path], capture_output=True, cwd="/").returncode:
        subprocess.run(["chmod", "-R", "u+rwx", "--", path], capture_output=True, cwd="/")
        subprocess.run(["rm", "-rf", "--", path], capture_output=True, cwd="/")


class Originals:
    """The tracked files as they are in the user's checkout (no filters run), copied once to `store`."""

    def __init__(self, root, tracked, store):
        self.store, self.manifest = store, {}
        os.mkdir(store)
        try:
            for rel in tracked:
                self.manifest[rel] = self._export(os.path.join(root, rel), rel)
        except OSError as e:
            raise Refuse(f"a tracked file cannot be copied: {e}")

    def _export(self, src, rel):
        dst = os.path.join(self.store, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        st = os.lstat(src)
        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(src)
            os.symlink(target, dst)
            return Original("link", 0, 0, st.st_mtime_ns, target)
        with open(dst, "xb") as f:
            os.chmod(dst, 0o600)
            return Original("file", stat.S_IMODE(st.st_mode), st.st_size, st.st_mtime_ns, digest(src, f))

    def put(self, rel, root):
        """Write one original file below `root`, whose folders exist."""
        o, src, dst = self.manifest[rel], os.path.join(self.store, rel), os.path.join(root, rel)
        if o.kind == "link":
            os.symlink(o.digest, dst)
        else:
            with open(src, "rb") as f, open(dst, "xb") as out:
                while block := f.read(1 << 20):
                    out.write(block)
            os.chmod(dst, o.mode)
        os.utime(dst, ns=(o.mtime, o.mtime), follow_symlinks=False)

    def fresh(self, root, only=None):
        """A new copy at `root` of every original file, or of those in `only`."""
        os.mkdir(root)
        for rel in self.manifest if only is None else only:
            os.makedirs(os.path.join(root, os.path.dirname(rel)), exist_ok=True)
            self.put(rel, root)
        return root

    def same(self, rel, root):
        """Whether root/rel is still the original: kind, executable bit, content."""
        o, full = self.manifest[rel], os.path.join(root, rel)
        try:
            st = os.lstat(full)
            if o.kind == "link":
                return stat.S_ISLNK(st.st_mode) and os.readlink(full) == o.digest
            return (stat.S_ISREG(st.st_mode) and not (st.st_mode ^ o.mode) & 0o100 and st.st_size == o.size
                    and digest(full) == o.digest)
        except OSError:
            return False


def protected_paths(root, paths, manifest):
    """--protect values as paths relative to root; each must name something tracked."""
    out = []
    for p in paths:
        rel = os.path.relpath(os.path.normpath(os.path.join(root, p)), root)
        if rel == "." or rel.split("/")[0] == "..":
            raise Refuse(f"--protect {p}: it must name a file or folder inside the worktree")
        if rel in manifest and manifest[rel].kind == "link":
            raise Refuse(f"--protect {p}: symlinks cannot be protected, name the real path")
        if rel not in manifest and not any(m.startswith(rel + "/") for m in manifest):
            raise Refuse(f"--protect {p}: no such tracked file or folder")
        out.append(rel)
    return out


def scan(root, limit, tracked_folders):
    """(found, hidden, [(path, why it is left out)], unseen). found: {path: lstat} of everything but folders; hidden:
    the same for what lies in a left out place; unseen: folders that could not be read to the end, so nothing below
    them counts as deleted. Never follows a link. Gives the owner permissions back where a command took them away, so
    nothing hides."""
    found, hidden, left_out, unseen, stack, seen = {}, {}, [], set(), [("", False)], 0
    while stack:
        rel, out = stack.pop()
        full = os.path.join(root, rel)
        try:
            mode = stat.S_IMODE(os.lstat(full).st_mode)
            if mode & 0o700 != 0o700:
                os.chmod(full, mode | 0o700)
            with os.scandir(full) as entries:
                for e in entries:
                    seen += 1
                    if seen > limit:
                        raise TooMuch(f"the try left more than {limit} files and folders")
                    child = f"{rel}/{e.name}" if rel else e.name
                    folder = e.is_dir(follow_symlinks=False)
                    why = ("a .git entry" if is_git_name(e.name) else "a git settings file"
                           if folder and e.name.lower() in SPECIAL and child not in tracked_folders else None)
                    if why and not out:
                        left_out.append((child, why))
                    if folder:
                        stack.append((child, out or bool(why)))
                        continue
                    st = (hidden if out or why else found)[child] = e.stat(follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode) and not st.st_mode & 0o400:
                        os.chmod(os.path.join(root, child), stat.S_IMODE(st.st_mode) | 0o400)
        except OSError as e:                      # e.g. a path longer than the system accepts
            unseen.add(rel)
            left_out.append((rel[:200], f"cannot be read ({e.strerror})"))
    return found, hidden, left_out, unseen


def leaves_tree(rel, target):
    """Whether a link at rel may lead out of the tree. '..' is only accepted at the start of the target, where it
    climbs real folders: after a name it would depend on what that name is."""
    parts = [p for p in target.split("/") if p not in ("", ".")]
    up = next((i for i, p in enumerate(parts) if p != ".."), len(parts))
    return target.startswith("/") or ".." in parts[up:] or up > rel.count("/")


def by_content(root, files, sizes, names, cache):
    """{(kind, content): [paths]} of the links, and of the regular files that have one of these sizes. An inode is
    hashed once, and at most MAX_HASH bytes are hashed in all (`cache` holds both across calls), files with one of
    `names` first: what lies past that matches nothing."""
    index = {}
    for rel, st in sorted(files.items(), key=lambda x: (os.path.basename(x[0]) not in names, x[0])):
        full = os.path.join(root, rel)
        try:
            if stat.S_ISLNK(st.st_mode):
                index.setdefault(("link", os.readlink(full)), []).append(rel)
            elif stat.S_ISREG(st.st_mode) and st.st_size in sizes:
                inode = (st.st_dev, st.st_ino)
                if inode not in cache:
                    if cache.get("bytes", 0) + st.st_size > MAX_HASH:
                        continue
                    cache["bytes"] = cache.get("bytes", 0) + st.st_size
                    cache[inode] = digest(full)
                index.setdefault(("file", cache[inode]), []).append(rel)
        except OSError:
            pass
    return index


def pair(gone, index):
    """[(deleted path, left-out path)] of the same content, `gone` being {deleted path: (kind, content)}. A left-out
    path is used once; first those with the deleted file's name."""
    named = {}
    for key, paths in index.items():
        for p in paths:
            named.setdefault((key, os.path.basename(p)), []).append(p)
    out, used = {}, set()
    for rel, key in gone.items():
        same = named.get((key, os.path.basename(rel)))
        if same:
            out[rel] = same.pop(0)
            used.add(out[rel])
    rest = {key: iter(paths) for key, paths in index.items()}
    for rel, key in gone.items():
        if rel not in out:
            other = next((p for p in rest.get(key, ()) if p not in used), None)
            if other:
                out[rel] = other
    return sorted(out.items())


def collect(root, originals, protect, ignored):
    """The changes between the originals and the copy at `root`. ignored(paths) -> those the repository ignores; it is
    asked about new files only, because a tracked file is never ignored.

    A tracked file is deleted only when it is gone from a folder that could be read, and not taken for a rename to a
    name that is left out. It is taken for one, and kept, when it is not empty, no new file of the change set has its
    content, and a new file that was left out does; each of those keeps one file at most."""
    manifest = originals.manifest
    found, hidden, dropped, unseen = scan(root, MAX_SCAN + 2 * len(manifest), {a for r in manifest for a in ancestors(r)})
    new = [rel for rel in found if rel not in manifest]
    skip = ignored(new)
    changed = [rel for rel in manifest if (not originals.same(rel, root) if rel in found
                                           else unseen.isdisjoint(["", rel, *ancestors(rel)]))]
    changed += [rel for rel in new if rel not in skip]
    changes, touched, total = {}, [], 0
    for rel in sorted(changed):
        if any(rel == p or rel.startswith(p + "/") for p in protect):
            touched.append(rel)
            continue
        if os.path.basename(rel).lower() in SPECIAL:
            dropped.append((rel, "a git settings file"))
            continue
        if len(changes) >= MAX_CHANGES:
            raise TooMuch(f"the try changed more than {MAX_CHANGES} files")
        if rel not in found:
            changes[rel] = None
            continue
        st, full, o = found[rel], os.path.join(root, rel), manifest.get(rel)
        if stat.S_ISLNK(st.st_mode):
            target = os.readlink(full)
            if leaves_tree(rel, target):
                dropped.append((rel, "a symlink out of the tree"))
            else:
                changes[rel] = Change("link", False, target)
        elif not stat.S_ISREG(st.st_mode):
            dropped.append((rel, "not a file, folder or symlink"))
        elif o and o.kind == "file" and st.st_size == o.size and digest(full) == o.digest:
            changes[rel] = Change("file", bool(st.st_mode & 0o100), None)       # only the executable bit
        elif st.st_size > MAX_FILE:
            dropped.append((rel, f"larger than {MAX_FILE} bytes"))
        else:
            total += st.st_size
            if total > MAX_TOTAL:
                raise TooMuch(f"the changed files hold more than {MAX_TOTAL} bytes")
            with open_regular(full) as f:
                changes[rel] = Change("file", bool(st.st_mode & 0o100), f.read(MAX_FILE))
    arrives = {rel: (c.kind, c.data if c.kind == "link" else hashlib.sha256(c.data).hexdigest())
               for rel, c in changes.items() if c and rel not in manifest}
    used, cache = set(), {}         # left-out files that already keep one; hashes
    while True:                     # keeping a file can put it in the way of another, which is then left out
        # A file cannot stand where a folder still holds files, e.g. protected ones whose deletion was dropped.
        final = (set(manifest) | set(changes)) - {rel for rel, c in changes.items() if c is None}
        folders = {a for rel in final for a in ancestors(rel)}
        for rel in [r for r, c in changes.items() if c and (r in folders or final.intersection(ancestors(r)))]:
            del changes[rel]
            dropped.append((rel, "in the way of a file that stays"))
        delivered = {arrives[rel] for rel in changes if rel in arrives}
        gone = {rel: (manifest[rel].kind, manifest[rel].digest) for rel, c in changes.items()
                if c is None and (manifest[rel].kind == "link" or manifest[rel].size)
                and (manifest[rel].kind, manifest[rel].digest) not in delivered}
        if not gone:
            break
        left = dict(hidden)
        left.update((r, found[r]) for r in [*skip, *touched, *(p for p, _ in dropped)] if r in found)
        left = {r: st for r, st in left.items() if r not in manifest and r not in used}
        kept = pair(gone, by_content(root, left, {manifest[r].size for r in gone},
                                     {os.path.basename(r) for r in gone}, cache))
        if not kept:
            break
        used.update(other for _, other in kept)
        for rel, other in kept:
            del changes[rel]
            dropped.append((rel, f"kept: a file with the same content, {other}, was left out"))
    return Found(changes, touched, sorted(dropped), sorted(skip))


def write_change(root, rel, change, original, keep, made, removed, before=lambda rel: None, wrote=lambda rel: None):
    """Apply one change below root, never through a symlinked folder. Folders made and removed are added to the two
    lists; a folder left empty is removed unless it is in `keep`. before(rel) runs just before the file is unlinked or
    replaced, and wrote(rel) just after."""
    full = os.path.join(root, rel)
    for a in ancestors(rel):
        folder = os.path.join(root, a)
        if change and not os.path.lexists(folder):
            os.mkdir(folder)
            made.append(a)
        elif not stat.S_ISDIR(os.lstat(folder).st_mode):
            raise OSError(errno.ENOTDIR, "not a folder", folder)
    if change is None:
        before(rel)
        os.unlink(full)
        wrote(rel)
        for a in reversed(ancestors(rel)):
            folder = os.path.join(root, a)
            if a in keep or os.listdir(folder):
                break
            removed.append((a, stat.S_IMODE(os.lstat(folder).st_mode)))
            os.rmdir(folder)
        return
    temp = os.path.join(os.path.dirname(full), f".fhc-local-{os.getpid()}.tmp")
    try:
        if change.kind == "link":
            os.symlink(change.data, temp)
        else:
            mode = original.mode if original and original.kind == "file" else 0o666 & ~UMASK
            if bool(mode & 0o100) != change.exec:
                mode = mode | (mode & 0o444) >> 2 if change.exec else mode & ~0o111
            with open(temp, "xb") as f:
                if change.data is None:          # the content stays
                    with open_regular(full) as old:
                        while block := old.read(1 << 20):
                            f.write(block)
                else:
                    f.write(change.data)
            os.chmod(temp, mode)
        before(rel)
        os.replace(temp, full)               # a new file: a hard link of the old one elsewhere keeps its content
        wrote(rel)
    finally:
        if os.path.lexists(temp):
            os.unlink(temp)


def apply(root, changes, originals, step=lambda: None, made=None, removed=None, before=lambda rel: None,
          wrote=lambda rel: None):
    """Write a change set below root: deletions first, then the rest. step() runs before each file and at the end."""
    made, removed = (x if x is not None else [] for x in (made, removed))
    keep = {a for rel, c in changes.items() if c for a in ancestors(rel)}
    for rel in sorted(changes, key=lambda r: (changes[r] is not None, r)):
        step()
        write_change(root, rel, changes[rel], originals.manifest.get(rel), keep, made, removed, before, wrote)
    step()


def deliver(root, changes, originals, step):
    """Apply the change set to the user's worktree, or leave it as it was: any error, and any exception from step(),
    puts back what was written and is raised again. WorktreeChanged and InTheWay from the checks that come first:
    nothing was written."""
    check_places(root, changes, originals)

    def untouched(rel):                          # again, just before the write: the user may be saving
        if not (originals.same(rel, root) if rel in originals.manifest
                else not os.path.lexists(os.path.join(root, rel))):
            raise WorktreeChanged(f"{rel} changed during the run")

    done, made, removed = [], [], []
    try:
        apply(root, changes, originals, step, made, removed, untouched, done.append)
    except BaseException:
        undo(root, changes, done, made, removed, originals)
        raise


def check_places(root, changes, originals):
    """Raise unless every path of the change set is as it was, or free."""
    gone = {rel for rel, c in changes.items() if c is None}
    emptied = {a for rel in gone for a in ancestors(rel)}
    for rel in changes:
        full = os.path.join(root, rel)
        if rel in originals.manifest:
            if not (all(is_folder(os.path.join(root, a)) for a in ancestors(rel)) and originals.same(rel, root)):
                raise WorktreeChanged(f"{rel} changed during the run")
            continue
        for a in ancestors(rel):
            if a in gone:                        # a link or file that the change replaces: nothing is below it yet
                break
            above = os.path.join(root, a)
            if os.path.lexists(above) and not is_folder(above):
                raise InTheWay(a)
        else:
            if is_folder(full):                  # a new file or link where a folder is: it has to empty
                other = obstacle(root, rel, gone, emptied)
                if other:
                    raise InTheWay(other)
            elif os.path.lexists(full):
                raise WorktreeChanged(f"{rel} changed during the run")


def obstacle(root, rel, gone, emptied):
    """What keeps the folder `rel` from being removed by the deletions, or None."""
    if rel not in emptied:
        return rel
    for name in sorted(os.listdir(os.path.join(root, rel))):
        child = f"{rel}/{name}"
        if is_folder(os.path.join(root, child)):
            other = obstacle(root, child, gone, emptied)
            if other:
                return other
        elif child not in gone:
            return child
    return None


def is_folder(full):
    return os.path.isdir(full) and not os.path.islink(full)


def holds(full, change, original):
    """Whether `full` is still what writing `change` left there."""
    if change is None:
        return not os.path.lexists(full) or is_folder(full)
    try:
        st = os.lstat(full)
        if change.kind == "link":
            return stat.S_ISLNK(st.st_mode) and os.readlink(full) == change.data
        if not stat.S_ISREG(st.st_mode) or bool(st.st_mode & 0o100) != change.exec:
            return False
        return digest(full) == (original.digest if change.data is None else hashlib.sha256(change.data).hexdigest())
    except OSError:
        return False


def undo(root, changes, done, made, removed, originals):
    """Put back the originals of the paths in `done`, unless someone changed one since it was written: that one is
    left alone and reported."""
    problems, back = [], []

    def attempt(f, *args, **kw):
        try:
            f(*args, **kw)
        except OSError as e:
            problems.append(str(e))

    for rel in reversed(done):                   # what was written last goes first: a new link before what is below it
        full, o = os.path.join(root, rel), originals.manifest.get(rel)
        if o and originals.same(rel, root) or not o and not os.path.lexists(full):
            continue
        if not holds(full, changes[rel], o):
            problems.append(f"{rel} was changed after it was written, and is left as it is")
            continue
        if changes[rel] is not None:
            attempt(os.unlink, full)
        if o:
            back.append(rel)
    for a in reversed(made):
        attempt(os.rmdir, os.path.join(root, a))
    for a, mode in reversed(removed):
        attempt(os.mkdir, os.path.join(root, a))
        attempt(os.chmod, os.path.join(root, a), mode)
    for rel in back:
        attempt(originals.put, rel, root)
    if problems:
        raise RollbackFailed("; ".join(problems[:5]))


def patch(changes, originals, folder):
    """The change set as a patch for `git apply`, made in a throwaway repository that holds only the changed files and
    no settings of the user's: no filters, hooks or attributes."""
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1", "LC_ALL": "C"}
    originals.fresh(folder, [rel for rel in changes if rel in originals.manifest])
    trees = []
    git(folder, "init", "-q", "--template=", env=env)
    for after in (False, True):
        if after:
            apply(folder, changes, originals)
        git(folder, "add", "-A", "-f", env=env)
        trees.append(os.fsdecode(git(folder, "write-tree", env=env)).strip())
    return git(folder, "diff", "--binary", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", *trees,
               env=env)
